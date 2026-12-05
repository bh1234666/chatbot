"""JSON stdin/stdout worker for the existing local SenseVoice installation."""
import contextlib,hashlib,json,os,re,subprocess,sys,tempfile,wave
from pathlib import Path

def transcribe(request):
    model=Path(request['model_path']).resolve();source=Path(request['input_path']).resolve()
    ffmpeg=Path(request['ffmpeg']).resolve()
    if not (model/'model.pt').is_file() or not source.is_file() or not ffmpeg.is_file():
        raise ValueError('LOCAL_ASR_FILES_MISSING')
    maximum=max(1,min(300,int(request.get('max_seconds',120))))
    with tempfile.TemporaryDirectory(prefix='afv2-asr-decode-') as directory:
        decoded=Path(directory)/'audio.wav'
        result=subprocess.run([str(ffmpeg),'-nostdin','-v','error','-i',str(source),'-map','0:a:0',
            '-t',str(maximum+1),'-ac','1','-ar','16000','-c:a','pcm_s16le',str(decoded)],
            stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=30,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode or not decoded.is_file():raise ValueError('LOCAL_ASR_AUDIO_DECODE_FAILED')
        with wave.open(str(decoded),'rb') as stream:duration=stream.getnframes()/stream.getframerate()
        if duration<=0 or duration>maximum:raise ValueError('LOCAL_ASR_AUDIO_DURATION_LIMIT')
        import torch
        torch.set_num_threads(2)
        from funasr import AutoModel
        engine=AutoModel(model=str(model),trust_remote_code=False,device='cpu',disable_update=True,
                         offline=True,disable_pbar=True,ncpu=2)
        observations=engine.generate(input=str(decoded),cache={},language='auto',use_itn=True,
                                     disable_pbar=True,batch_size=1)
        raw=' '.join(str(item.get('text') or '') for item in observations)
        text=re.sub(r'<\|.*?\|>','',raw).strip()
        if not text:raise ValueError('LOCAL_ASR_NO_SPEECH')
        return {'status':'ok','text':text,'raw_text':raw,'duration_seconds':duration,
                'model':'SenseVoiceSmall','provider':'local_sensevoice','device':'cpu',
                'audio_sha256':hashlib.sha256(source.read_bytes()).hexdigest()}

if __name__=='__main__':
    os.environ.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',CUDA_VISIBLE_DEVICES='')
    try:
        request=json.load(sys.stdin)
        with contextlib.redirect_stdout(sys.stderr):result=transcribe(request)
    except Exception as exc:
        import traceback
        traceback.print_exc(file=sys.stderr)
        result={'status':'failed','reason':str(exc) if isinstance(exc,ValueError) else type(exc).__name__}
    print(json.dumps(result,ensure_ascii=True))
    raise SystemExit(0 if result['status']=='ok' else 1)
