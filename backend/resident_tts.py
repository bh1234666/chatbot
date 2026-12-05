"""Backend-owned persistent TTS transport and background prewarming."""
from __future__ import annotations

import atexit
import json
import logging
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import uuid

LOG = logging.getLogger(__name__)


class WorkerLost(RuntimeError):
    pass


class WorkerClient:
    def __init__(self, configuration, environment):
        self.responses = queue.Queue()
        self.runtime = {'state': 'starting'}
        self.last_resource_wait = 0.0
        self.closed = False
        self.close_lock = threading.Lock()
        self.process = subprocess.Popen([str(configuration['interpreter']), str(configuration['entrypoint']),
            '--worker', '--parent-pid', str(os.getpid())], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace', bufsize=1,
            cwd=str(Path(configuration['entrypoint']).parent), env=environment,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.runtime['pid'] = self.process.pid
        self.reader = threading.Thread(target=self._read, name='tts-worker-output', daemon=True)
        self.stderr_reader = threading.Thread(target=self._stderr, name='tts-worker-log', daemon=True)
        self.reader.start()
        self.stderr_reader.start()

    def _state(self, value):
        if value.get('state') == 'waiting_for_gpu':
            self.last_resource_wait = time.monotonic()
        if value.get('state') != self.runtime.get('state'):
            LOG.info('Breeze worker %s: %s', self.process.pid, value.get('state'))
        self.runtime = dict(value)

    def _read(self):
        try:
            for line in self.process.stdout:
                value = json.loads(line)
                if isinstance(value.get('runtime'), dict):
                    self._state(value['runtime'])
                if value.get('event') != 'state':
                    self.responses.put(value)
        except (OSError, ValueError) as exc:
            self.responses.put(WorkerLost(f'TTS worker protocol failed: {exc}'))
        finally:
            self.responses.put(WorkerLost('TTS worker exited'))

    def _stderr(self):
        try:
            for line in self.process.stderr:
                LOG.debug('Breeze worker %s: %s', self.process.pid, line.rstrip())
        except (OSError, ValueError):
            pass

    def request(self, operation, timeout=900, **body):
        if self.closed or self.process.poll() is not None:
            raise WorkerLost('TTS worker is not running')
        identity = uuid.uuid4().hex
        deadline = time.monotonic() + timeout
        try:
            self.process.stdin.write(json.dumps({'id': identity, 'op': operation, **body}, ensure_ascii=False)+'\n')
            self.process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise WorkerLost('TTS worker input pipe closed') from exc
        while True:
            # Only observed resource-wait heartbeats extend the deadline; an
            # unresponsive GPU kernel still has a transport timeout.
            deadline = max(deadline, self.last_resource_wait + timeout)
            if time.monotonic() >= deadline:
                raise WorkerLost('TTS worker did not respond before the I/O timeout')
            try:
                response = self.responses.get(timeout=min(.5, max(.01, deadline-time.monotonic())))
            except queue.Empty:
                if self.closed:
                    raise WorkerLost('TTS worker stopped with backend')
                continue
            if isinstance(response, Exception):
                raise response
            if response.get('id') != identity:
                raise WorkerLost('TTS worker response identity mismatch')
            return response

    def close(self):
        with self.close_lock:
            if self.closed:
                return
            self.closed = True
            if self.process.poll() is None:
                # Wake even inside a GPU/resource wait; do not wait for the
                # synthesis lock during backend shutdown.
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            self.reader.join(timeout=2)
            self.stderr_reader.join(timeout=2)
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                stream.close()


class ResidentTTS:
    def __init__(self):
        self.lock = threading.RLock()
        self.client = None
        self.key = None
        self.closed = False
        self.stop_event = threading.Event()
        self.monitor = None
        self.last_error = None

    @staticmethod
    def identity(configuration):
        keys = ('interpreter', 'entrypoint', 'vendor_root', 'model_dir',
                'gpu_min_free_mib', 'gpu_pressure_reserve_mib')
        return tuple(str(configuration.get(key, '')) for key in keys)

    def status(self):
        client = self.client
        state = dict(client.runtime) if client else {'state': 'stopped' if self.closed else 'not_started'}
        if client and client.process.poll() is not None:
            state['state'] = 'restarting' if not self.closed else 'stopped'
        return {**state, 'mode': 'resident', 'last_transport_error': self.last_error}

    def _ensure(self, configuration, environment):
        if self.closed:
            raise WorkerLost('Backend TTS owner is stopping')
        key = self.identity(configuration)
        if self.client and (key != self.key or self.client.process.poll() is not None):
            self.client.close()
            self.client = None
        if self.client is None:
            self.key = key
            self.client = WorkerClient(configuration, environment)
            if self.closed:
                self.client.close()
                raise WorkerLost('Backend stopped while creating TTS worker')
            response = self.client.request('initialize', configuration=configuration)
            if not response.get('ok'):
                raise WorkerLost(response.get('error') or 'TTS initialization failed')
        return self.client

    def perform(self, configuration, environment, operation, **body):
        with self.lock:
            # A lost process may be recreated for a local, unsent synthesis.
            # Application/model errors are returned to the original caller.
            for attempt in range(2):
                try:
                    client = self._ensure(configuration, environment)
                    response = client.request(operation,
                        timeout=float(configuration.get('timeout_seconds', 900)), **body)
                    self.last_error = None
                    return response
                except (WorkerLost, OSError) as exc:
                    self.last_error = str(exc)
                    if self.client:
                        self.client.close()
                        self.client = None
                    if self.closed or attempt:
                        raise
                    LOG.warning('Recreating lost Breeze worker: %s', exc)

    def park(self):
        with self.lock:
            if self.client and self.client.process.poll() is None:
                return self.client.request('park')
        return self.status()

    def start(self, store):
        if self.monitor and self.monitor.is_alive():
            return
        self.closed = False
        self.stop_event.clear()
        def monitor():
            from .breeze_tts_provider import LocalBreezeTTSProvider
            from .local_tts_provider import LocalOmniVoiceTTSProvider
            while not self.stop_event.is_set():
                try:
                    with store.connect() as connection:
                        rows = connection.execute("SELECT address,configuration_json FROM endpoints "
                            "WHERE kind='tts' AND status='PUBLISHED' AND launch_mode!='disabled' "
                            "ORDER BY updated_at DESC").fetchall()
                    configuration = json.loads(rows[0]['configuration_json'] or '{}') if rows else None
                    use_breeze = bool(rows and LocalBreezeTTSProvider.supports(rows[0], configuration)
                                      and configuration.get('resident', True))
                    if LocalOmniVoiceTTSProvider._synthesis_lock.acquire(blocking=False):
                        try:
                            if self.stop_event.is_set():
                                return
                            if use_breeze:
                                result = self.perform(configuration, LocalBreezeTTSProvider._environment(configuration), 'maintain')
                                if not result.get('ok'):
                                    LOG.warning('Breeze prewarm will retry: %s', result.get('error'))
                            elif self.client:
                                self.park()
                        finally:
                            LocalOmniVoiceTTSProvider._synthesis_lock.release()
                except Exception as exc:
                    if not self.stop_event.is_set():
                        self.last_error = str(exc)
                        LOG.warning('Breeze prewarm will retry: %s', exc)
                self.stop_event.wait(5)
        self.monitor = threading.Thread(target=monitor, name='breeze-residency', daemon=True)
        self.monitor.start()

    def close(self):
        self.closed = True
        self.stop_event.set()
        client = self.client
        if client:
            client.close()
        if self.monitor and self.monitor is not threading.current_thread():
            self.monitor.join(timeout=8)


resident_tts = ResidentTTS()
atexit.register(resident_tts.close)
