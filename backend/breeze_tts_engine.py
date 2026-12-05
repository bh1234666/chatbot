"""One owner, reusable Breeze models, GPU graphs and recoverable RAM residency."""
from __future__ import annotations

import contextlib
import gc
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import traceback


def _watch_parent(pid: int) -> None:
    # The worker also inherits the original Windows Job. This handle covers a
    # backend crash/restart while the outer supervisor and its Job stay alive.
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            os._exit(0)
        kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
        kernel.CloseHandle(handle)
        os._exit(0)
    while os.getppid() == pid:
        time.sleep(1)
    os._exit(0)


class BreezeSession:
    def __init__(self, configuration, notify=lambda value: None):
        self.configuration = configuration
        self.notify = notify
        self.state = 'loading'
        self.model_loads = 0
        self.cuda_restores = 0
        self.runtime = None
        self.model = self.audio_tokenizer = self.tokenizer = None
        self.last_error = None
        self.last_used = time.monotonic()
        self.cooled = False
        self.warmed = False
        self.minimum_free = float(configuration.get('gpu_min_free_mib', 8704)) * 2**20
        self.pressure_reserve = float(configuration.get('gpu_pressure_reserve_mib', 768)) * 2**20
        sys.path.insert(0, str(Path(configuration['vendor_root']).resolve(strict=True)))
        import torch
        self.torch = torch
        self._state('loading')
        from breeze_infer.runtime import load_runtime, update_generation_config_for_breeze
        if not torch.cuda.is_available():
            raise RuntimeError('CUDA is unavailable for this local deployment')
        self.tokenizer, self.model, self.audio_tokenizer = load_runtime(
            Path(configuration['model_dir']).resolve(strict=True), device='cpu', attn_implementation='eager')
        update_generation_config_for_breeze(self.model)
        self.model_loads += 1
        self._state('cpu_ready')

    def status(self):
        cuda = self.torch.cuda
        initialized = cuda.is_initialized()
        return {'pid': os.getpid(), 'state': self.state, 'model_loads': self.model_loads,
            'cuda_restores': self.cuda_restores, 'warmed': self.warmed,
            'graph_batches': sorted(getattr(getattr(self.runtime, '_depth_decoder_graph', None), '_bucket_graphs', {})),
            'allocated_mib': round(cuda.memory_allocated()/2**20, 1) if initialized else 0,
            'reserved_mib': round(cuda.memory_reserved()/2**20, 1) if initialized else 0,
            'last_error': self.last_error}

    def _state(self, value):
        self.state = value
        self.notify(self.status())

    def park(self):
        if self.state == 'cpu_ready' and self.runtime is None:
            return self.status()
        self._state('offloading')
        self.runtime = None
        gc.collect()
        self.model.to('cpu')
        self.audio_tokenizer.model.to('cpu')
        self.audio_tokenizer.device = self.torch.device('cpu')
        gc.collect()
        self.torch.cuda.empty_cache()
        self.cooled = True
        self.warmed = False
        self._state('cpu_ready')
        return self.status()

    def _build_runtime(self):
        torch = self.torch
        from models.fast_streaming import FastBreezeStreamingRuntime, FastStreamingConfig
        class ResidentRuntime(FastBreezeStreamingRuntime):
            @torch.inference_mode()
            def _ensure_graphs(self, branch_batch_size, guidance_scale, **kwargs):
                super()._ensure_graphs(branch_batch_size, guidance_scale, **kwargs)
                depth = self._depth_decoder_graph
                if branch_batch_size not in depth._bucket_graphs:
                    # Capture exactly the requested CFG shape, without compile
                    # or the much larger all-stage fast configuration.
                    depth._capture_single_bucket(branch_batch_size, num_warmup=3)
                    depth.bucket_sizes = sorted(depth._bucket_graphs)
                    depth.captured = True
                depth.no_graph = False
        self.runtime = ResidentRuntime(self.model, self.audio_tokenizer, FastStreamingConfig(
            max_new_tokens=1500, max_seq_len=2048, fast_all=False,
            repetition_penalty=1.1), tokenizer=self.tokenizer)

    def ensure_gpu(self, wait):
        if self.runtime is not None:
            return True
        while True:
            free, _ = self.torch.cuda.mem_get_info()
            if free >= self.minimum_free:
                self._state('warming')
                try:
                    self.model.to('cuda:0').eval()
                    self.audio_tokenizer.model.to('cuda:0').eval()
                    self.audio_tokenizer.device = self.torch.device('cuda:0')
                    self._build_runtime()
                    self.cuda_restores += 1
                    self.cooled = False
                    self._state('gpu_ready')
                    return True
                except self.torch.cuda.OutOfMemoryError:
                    self.last_error = 'GPU_MEMORY_PRESSURE'
                self.park()
            if not wait:
                self._state('cpu_ready')
                return False
            # Resource waiting is temporary. Parent receives a heartbeat so it
            # does not count this wait against a synthesis I/O timeout.
            self._state('waiting_for_gpu')
            time.sleep(2)

    def prewarm(self):
        if self.cooled or self.warmed or not self.ensure_gpu(wait=False):
            return self.status()
        from breeze_tts_cli import synthesize
        self._state('warming')
        try:
            with tempfile.TemporaryDirectory(prefix='breeze-warm-') as folder:
                request = {**self.configuration, 'text': '你好。', 'instruct': '自然清晰的声音。',
                           'seed': 42, 'output': str(Path(folder)/'warm.wav')}
                # Warm both guidance shapes and the actual streaming decoder;
                # request seeds are reset afterward by the normal adapter.
                for cfg in (1.0, 4.0):
                    synthesize({**request, 'cfg_scale': cfg}, session=self)
            self.warmed = True
            self.last_used = time.monotonic()
            self.last_error = None
            self._state('gpu_ready')
        except self.torch.cuda.OutOfMemoryError:
            self.last_error = 'GPU_MEMORY_PRESSURE'
            self.park()
        return self.status()

    def maintain(self):
        if self.runtime is not None:
            free, _ = self.torch.cuda.mem_get_info()
            if free < self.pressure_reserve and time.monotonic()-self.last_used >= 10:
                return self.park()
        if not self.cooled and not self.warmed:
            return self.prewarm()
        return self.status()

    def synthesize(self, request):
        from breeze_tts_cli import synthesize
        while True:
            self.ensure_gpu(wait=True)
            self._state('synthesizing')
            try:
                result = synthesize(request, session=self)
                self.last_used = time.monotonic()
                self.last_error = None
                self._state('gpu_ready')
                return result
            except self.torch.cuda.OutOfMemoryError:
                self.last_error = 'GPU_MEMORY_PRESSURE'
            except Exception:
                self._state('gpu_ready')
                raise
            # The partial WAV is local and overwritten on retry. No external
            # message is sent here. Release request frames before offloading.
            self.park()
            self._state('waiting_for_gpu')
            time.sleep(2)


def worker_main():
    parent = int(sys.argv[sys.argv.index('--parent-pid')+1])
    threading.Thread(target=_watch_parent, args=(parent,), daemon=True).start()
    protocol = sys.stdout
    def send(value):
        protocol.write(json.dumps(value, ensure_ascii=False)+'\n')
        protocol.flush()
    session = None
    for line in sys.stdin:
        message = json.loads(line)
        started = time.monotonic()
        try:
            with contextlib.redirect_stdout(sys.stderr):
                operation = message['op']
                if operation == 'initialize':
                    if session is None:
                        session = BreezeSession(message['configuration'], lambda state: send({'event': 'state', 'runtime': state}))
                    result = {'ok': True, 'runtime': session.prewarm()}
                elif operation == 'shutdown':
                    send({'id': message['id'], 'ok': True})
                    return 0
                elif session is None:
                    raise RuntimeError('Breeze worker has not been initialized')
                elif operation == 'synthesize':
                    result = session.synthesize(message['request'])
                elif operation == 'park':
                    result = {'ok': True, 'runtime': session.park()}
                elif operation == 'maintain':
                    result = {'ok': True, 'runtime': session.maintain()}
                else:
                    raise ValueError('Unknown worker operation')
            result.update(id=message['id'], runtime=session.status(), latency_ms=int((time.monotonic()-started)*1000))
            send(result)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            send({'id': message['id'], 'ok': False, 'error': f'{type(exc).__name__}: {exc}',
                  'runtime': session.status() if session else {'pid': os.getpid(), 'state': 'error'}})
    return 0
