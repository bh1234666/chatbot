"""Independent Breeze speech-module implementation; no legacy provider inheritance."""
import base64
import hashlib
import io
from pathlib import Path
import re
import tempfile
import time
import wave

from .contracts import CONTRACT_VERSION, SpeechError
from .expression import instruction, validate
from .process import ResidentProcess


class BreezeModule:
    contract_version = CONTRACT_VERSION
    provider_id = 'local_breeze'
    capabilities = {'languages':['zh','en'],'output_formats':['wav'],'sample_rate':24000,
        'voice_design':True,'voice_clone':True,'voice_direction':True,'persona_voice_binding':True,
        'expression_controls':True,'sampling_controls':True,'streaming_transport':False,
        'resident':True,'reference_transcript_required':True}

    def __init__(self):
        self.process = ResidentProcess()

    def readiness(self, configuration):
        root = Path(str(configuration.get('model_dir') or ''))
        vendor = Path(str(configuration.get('vendor_root') or ''))
        present = (Path(str(configuration.get('interpreter') or '')).is_file()
            and (root/'config.json').is_file() and bool(list(root.glob('*.safetensors')))
            and (root/'audio_tokenizer/config.json').is_file()
            and bool(list((root/'audio_tokenizer').glob('*.safetensors')))
            and (vendor/'breeze_infer/runtime.py').is_file())
        state = self.status()
        available = bool(present and state.get('state') not in {'error','stopped'})
        ready = bool(available and state.get('state') in {'cpu_ready','gpu_ready','synthesizing','waiting_for_gpu'})
        return {'ready':ready,'available':available,'provider':self.provider_id,'contract':self.contract_version,
            'model':'BreezeBlue/Breeze-TTS-2','network_required':False,'features':self.capabilities,
            'runtime':state,'reason':None if ready else 'SPEECH_MODULE_NOT_READY'}

    def synthesize(self, payload, configuration):
        text = payload.get('transcript')
        if not isinstance(text,str) or not text.strip():
            raise SpeechError('transcript is required')
        if len(text) > int(configuration.get('max_transcript_characters',50000)):
            raise SpeechError('Split the script into synthesis requests up to max_transcript_characters')
        if re.search(r'<\|[^>]+\|>|<ins_(?:bos|eos)>|\[S\d+\]',text):
            raise SpeechError('Transcript cannot contain model control or speaker tokens')
        if str(payload.get('format') or 'wav').lower() != 'wav':
            raise SpeechError('This module outputs WAV')
        language = str(payload.get('language') or 'auto').lower()
        if language not in {'zh','en','auto','zh-cn','zh-tw','chinese','english'}:
            raise SpeechError('Breeze supports Chinese and English')
        voice = configuration.get('resolved_voice')
        if not isinstance(voice,dict) or not voice.get('voice_identity') or not voice.get('fingerprint'):
            raise SpeechError('Application must bind an authoritative voice before synthesis')
        choices = validate(payload.get('prosody'),local=False)
        ref = voice.get('ref_audio')
        if bool(ref) != bool(voice.get('ref_text')):
            raise SpeechError('Reference audio and exact transcript are required together')
        if ref and (not Path(ref).is_file() or hashlib.sha256(Path(ref).read_bytes()).hexdigest()!=voice.get('reference_hash')):
            raise SpeechError('Reference audio identity changed before synthesis')
        base = str(voice.get('instruct') or '')
        if not ref and not base.strip():
            raise SpeechError('Bound voice has no design description or reference')
        direction = instruction(choices,text)
        instruct = '\n'.join(x for x in (base,direction) if x)
        if len(instruct)>4000:
            raise SpeechError('Combined voice/expression instruction exceeds 4000 characters')
        cfg = choices.get('cfg_scale',4.0 if instruct else 1.0)
        if not instruct and cfg != 1:
            raise SpeechError('Pure cloning requires cfg_scale=1; add expression controls for voice direction')
        seed = voice.get('seed',42)
        if type(seed) is not int or not 0<=seed<=0xffffffff:
            raise SpeechError('Bound voice seed must be uint32')
        request = {'text':text,'instruct':instruct,'ref_audio':ref,'ref_text':voice.get('ref_text'),
            'reference_hash':voice.get('reference_hash'),'seed':seed,'cfg_scale':cfg,'prosody':choices}
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix='speech-module-') as folder:
            target = Path(folder)/'speech.wav'
            result = self.process.perform(configuration,'synthesize',request={**request,'output':str(target)})
            if result.get('path') != str(target) or not target.is_file():
                raise SpeechError('Worker output path differs')
            audio = target.read_bytes()
            with wave.open(io.BytesIO(audio),'rb') as stream:
                if (stream.getframerate(),stream.getnchannels(),stream.getsampwidth()) != (24000,1,2) or not stream.getnframes():
                    raise SpeechError('Invalid speech output format')
                duration = stream.getnframes()/24000
            if len(audio)>int(configuration.get('max_output_bytes',64*1024*1024)):
                raise SpeechError('Split the requested audio into smaller files')
        if ref and hashlib.sha256(Path(ref).read_bytes()).hexdigest()!=voice['reference_hash']:
            raise SpeechError('Reference audio changed during synthesis')
        return {'audio_base64':base64.b64encode(audio).decode(),'codec':'wav','sample_rate':24000,
            'duration_seconds':round(duration,3),'engine':'breeze_tts_2','model':'BreezeBlue/Breeze-TTS-2',
            'module_contract':self.contract_version,'latency_ms':int((time.monotonic()-started)*1000),
            'voice_identity':voice['voice_identity'],'voice_version':voice.get('voice_version'),
            'voice_fingerprint':voice['fingerprint'],'reference_hash':voice.get('reference_hash'),
            'prosody':choices,'sampling':result.get('sampling'),'runtime':result.get('runtime'),
            'usage':{'input_characters':len(text),'output_bytes':len(audio)}}

    def maintain(self, configuration):
        return self.process.maintain(configuration)

    def park(self):
        return self.process.park()

    def status(self):
        return self.process.status()

    def close(self):
        return self.process.close()
