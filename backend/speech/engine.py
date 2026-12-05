"""Breeze engine session owned exclusively by the speech worker."""
from collections import OrderedDict
from dataclasses import replace
import gc
import hashlib
import os
from pathlib import Path
import re
import sys
import tempfile
import time


def segments(text, maximum=160):
    parts, current = [], ''
    for unit in re.findall(r'\[[^\]\n]*\]|\([^\)\n]*\)|.',text,re.DOTALL):
        if current and len(current)+len(unit)>maximum:
            parts.append(current)
            current = ''
        current += unit
        if len(current)>=maximum//2 and unit in '。！？.!?\n':
            parts.append(current)
            current = ''
    if current:
        parts.append(current)
    return parts


def context_exhausted(generated, prefill, maximum=1500, context=2048):
    return generated>=maximum or prefill+generated>=context-1


class Engine:
    def __init__(self, configuration, notify):
        self.configuration = configuration
        self.notify = notify
        self.state = 'loading'
        self.runtime = None
        self.loads = 0
        self.restores = 0
        self.warmed = False
        self.parked_for_pressure = False
        self.last_used = time.monotonic()
        self.last_error = None
        self.reference_cache = OrderedDict()
        self.reference_encodes = 0
        sys.path.insert(0,str(Path(configuration['vendor_root']).resolve(strict=True)))
        import torch
        self.torch = torch
        if not torch.cuda.is_available():
            raise RuntimeError('This Breeze module requires CUDA for synthesis')
        from breeze_infer.runtime import load_runtime, update_generation_config_for_breeze
        self.publish('loading')
        self.tokenizer,self.model,self.audio = load_runtime(Path(configuration['model_dir']).resolve(strict=True),
            device='cpu',attn_implementation='eager')
        update_generation_config_for_breeze(self.model)
        self.loads += 1
        # Vendor input templates have no cache port; the worker has one serialized
        # owner, so inject its cached encoder once, without modifying vendor files.
        from breeze_infer import templates
        from breeze_infer.audio import encode_prompt_audio
        self.encode_audio = encode_prompt_audio
        templates._encode_prompt_audio = self.cached_reference
        self.publish('cpu_ready')

    def status(self):
        cuda = self.torch.cuda
        return {'pid':os.getpid(),'state':self.state,'model_loads':self.loads,'cuda_restores':self.restores,
            'warmed':self.warmed,'graph_batches':sorted(getattr(getattr(self.runtime,'_depth_decoder_graph',None),'_bucket_graphs',{})),
            'allocated_mib':round(cuda.memory_allocated()/2**20,1) if cuda.is_initialized() else 0,
            'reserved_mib':round(cuda.memory_reserved()/2**20,1) if cuda.is_initialized() else 0,
            'reference_encodes':self.reference_encodes,'reference_cache_entries':len(self.reference_cache),
            'last_error':self.last_error}

    def publish(self, state):
        self.state = state
        self.notify(self.status())

    def cached_reference(self, tokenizer, path):
        key = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        if key not in self.reference_cache:
            self.reference_cache[key] = self.encode_audio(tokenizer,path).cpu().contiguous()
            self.reference_encodes += 1
            if len(self.reference_cache)>16:
                self.reference_cache.popitem(last=False)
        self.reference_cache.move_to_end(key)
        return self.reference_cache[key]

    def park(self):
        if self.runtime is not None:
            self.publish('offloading')
            self.runtime = None
            gc.collect()
            self.model.to('cpu')
            self.audio.model.to('cpu')
            self.audio.device = self.torch.device('cpu')
            gc.collect()
            self.torch.cuda.empty_cache()
        self.parked_for_pressure = True
        self.warmed = False
        self.publish('cpu_ready')
        return self.status()

    def promote(self, wait):
        if self.runtime is not None:
            return True
        from models.fast_streaming import FastBreezeStreamingRuntime, FastStreamingConfig
        torch = self.torch
        class GraphRuntime(FastBreezeStreamingRuntime):
            @torch.inference_mode()
            def _ensure_graphs(self, branch_batch_size, guidance_scale, **kwargs):
                super()._ensure_graphs(branch_batch_size,guidance_scale,**kwargs)
                depth = self._depth_decoder_graph
                if branch_batch_size not in depth._bucket_graphs:
                    depth._capture_single_bucket(branch_batch_size,num_warmup=3)
                    depth.bucket_sizes = sorted(depth._bucket_graphs)
                    depth.captured = True
                depth.no_graph = False
        while True:
            free,_ = torch.cuda.mem_get_info()
            if free>=float(self.configuration.get('gpu_min_free_mib',8704))*2**20:
                try:
                    self.publish('warming')
                    self.model.to('cuda:0').eval()
                    self.audio.model.to('cuda:0').eval()
                    self.audio.device = torch.device('cuda:0')
                    self.runtime = GraphRuntime(self.model,self.audio,FastStreamingConfig(
                        max_new_tokens=1500,max_seq_len=2048,fast_all=False,repetition_penalty=1.1),tokenizer=self.tokenizer)
                    self.restores += 1
                    self.parked_for_pressure = False
                    self.publish('gpu_ready')
                    return True
                except torch.cuda.OutOfMemoryError:
                    self.last_error = 'GPU_MEMORY_PRESSURE'
                    # Promotion can fail before the runtime exists.
                    self.model.to('cpu')
                    self.audio.model.to('cpu')
                    self.audio.device = torch.device('cpu')
                    self.runtime = None
                    gc.collect()
                    torch.cuda.empty_cache()
            if not wait:
                self.publish('cpu_ready')
                return False
            self.publish('waiting_for_gpu')
            time.sleep(2)

    def configure_sampling(self, choices):
        defaults = {'temperature':.9,'top_k':50,'top_p':1.0,'do_sample':True}
        main = {k:choices.get(k,v) for k,v in defaults.items()}
        depth = {k:choices.get('depth_'+k,v) for k,v in defaults.items()}
        for key,value in main.items():
            setattr(self.model.generation_config,key,value)
        for key,value in depth.items():
            setattr(self.model.depth_decoder.generation_config,key,value)
        penalty = choices.get('repetition_penalty',1.1)
        self.runtime.config = replace(self.runtime.config,repetition_penalty=penalty)
        return {'backbone':main,'depth':depth,'repetition_penalty':penalty}

    def render(self, request):
        import numpy as np
        import soundfile as sf
        from breeze_infer.runtime import set_all_seeds
        from breeze_infer.templates import prepare_inputs,get_template,select_template_name
        choices = request.get('prosody') or {}
        sampling = self.configure_sampling(choices)
        pending = segments(request['text'])
        generated_segments,frames = 0,0
        target = Path(request['output'])
        target.parent.mkdir(parents=True,exist_ok=True)
        with sf.SoundFile(target,mode='w',samplerate=24000,channels=1,subtype='PCM_16') as output:
            while pending:
                part = pending.pop(0)
                if not part.strip():
                    continue
                item = {'id':'speech-segment','text':part,'speaker':'S0'}
                if request.get('instruct'):
                    item['instruction'] = request['instruct']
                if request.get('ref_audio'):
                    item.update(ref_audio_path=request['ref_audio'],ref_text=request['ref_text'])
                set_all_seeds(request['seed'])
                inputs = prepare_inputs(self.tokenizer,self.audio,self.model,[item],
                    get_template(select_template_name(item)),guidance_scale=request['cfg_scale'],
                    guidance_scale_ref=None,guidance_scale_ins=None)
                count = 0
                def observe(frame):
                    nonlocal count
                    count += 1
                audio_parts = [np.asarray(chunk.audio,dtype=np.float32) for chunk in self.runtime.iter_audio_chunks(
                    inputs,request_id='speech-segment',seed=request['seed'],token_observer=observe)]
                prefill = int(self.runtime._backbone_graph._prefill_len)
                if context_exhausted(count,prefill,self.runtime.config.max_new_tokens,self.runtime.config.max_seq_len):
                    split = segments(part,max(1,len(part)//2))
                    if len(split)<2 or max(map(len,split))>=len(part):
                        raise ValueError('Reference/instruction leaves too little context; provide a shorter accurate reference')
                    pending = split+pending
                    continue
                if not audio_parts:
                    raise ValueError('Model generated empty audio')
                pcm = np.concatenate(audio_parts)
                if not pcm.size or not np.isfinite(pcm).all():
                    raise ValueError('Model generated invalid audio')
                if generated_segments and choices.get('pause_ms',0):
                    silence = np.zeros(int(24000*choices['pause_ms']/1000),dtype=np.float32)
                    output.write(silence)
                    frames += silence.size
                gain = 10**(choices.get('volume_db',0)/20)
                output.write(np.clip(pcm*gain,-1,1))
                generated_segments += 1
                frames += pcm.size
        if frames<=0:
            raise ValueError('No audible segments')
        return {'ok':True,'path':str(target),'segments':generated_segments,'duration_seconds':frames/24000,'sampling':sampling}

    def synthesize(self, request):
        while True:
            self.promote(wait=True)
            self.publish('synthesizing')
            try:
                result = self.render(request)
                self.last_used = time.monotonic()
                self.last_error = None
                self.publish('gpu_ready')
                return result
            except self.torch.cuda.OutOfMemoryError:
                self.last_error = 'GPU_MEMORY_PRESSURE'
            except Exception:
                self.publish('gpu_ready')
                raise
            self.park()
            self.publish('waiting_for_gpu')
            time.sleep(2)

    def maintain(self):
        if self.runtime is not None:
            free,_ = self.torch.cuda.mem_get_info()
            if free<float(self.configuration.get('gpu_pressure_reserve_mib',768))*2**20 and time.monotonic()-self.last_used>=10:
                return self.park()
        if self.parked_for_pressure or self.warmed or not self.promote(wait=False):
            return self.status()
        self.publish('warming')
        try:
            with tempfile.TemporaryDirectory(prefix='speech-prewarm-') as folder:
                for cfg in (1.0,4.0):
                    self.render({'text':'你好。','instruct':'自然清晰的声音。','seed':42,'cfg_scale':cfg,
                                 'output':str(Path(folder)/'warm.wav'),'prosody':{}})
            self.warmed = True
            self.last_used = time.monotonic()
            self.last_error = None
            self.publish('gpu_ready')
        except self.torch.cuda.OutOfMemoryError:
            self.last_error = 'GPU_MEMORY_PRESSURE'
            self.park()
        return self.status()
