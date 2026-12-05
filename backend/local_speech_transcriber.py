"""Bounded local ASR adapter; execution remains the original perception worker."""
from datetime import datetime,timezone
import hashlib,json,os,subprocess,tempfile,time
from pathlib import Path
from .domain import DomainFault,Principal,future

KINDS={'record','voice','audio','video'}

def capture_speech_bindings(control,principal,snapshot):
    result=[]
    for media in snapshot.get('media') or []:
        if not isinstance(media,dict) or media.get('kind') not in KINDS:continue
        ref=media.get('artifact_ref')
        if not isinstance(ref,str) or not ref.startswith('artifact:'):continue
        try:row,_=control.artifact(principal,ref[9:])
        except DomainFault:continue
        result.append({'source_ref':ref,'version':row['version'],'content_hash':row['blob_hash'],
                       'byte_count':row['size'],'media_type':row['media_type']})
    return result

def authority(store,control,job_id,source_ref):
    with store.connect() as db:
        job=db.execute('SELECT * FROM qq_background_perception_jobs WHERE job_id=?',(job_id,)).fetchone()
        if job is None or job['status'] not in {'RUNNING','COMPLETED'} or datetime.fromisoformat(job['expires_at'])<=datetime.now(timezone.utc):
            raise ValueError('SPEECH_SOURCE_JOB_INACTIVE')
        event=db.execute("SELECT actor_id,payload_json FROM domain_events WHERE stream_id=? AND event_type='dream.perception_queued' ORDER BY stream_seq LIMIT 1",('dream-perception:'+job_id,)).fetchone()
        if event is None:raise ValueError('SPEECH_SOURCE_ADMISSION_MISSING')
        value=json.loads(event['payload_json'])
        if any(value.get(k)!=job[k] for k in ['endpoint_id','bot_identity','group_id','archive_id','message_key']):raise ValueError('SPEECH_SOURCE_BINDING_CHANGED')
        actor=db.execute("SELECT * FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",(event['actor_id'],job['owner_scope'])).fetchone()
        if actor is None:raise ValueError('SPEECH_SOURCE_ACTOR_INACTIVE')
        capabilities=tuple(json.loads(actor['capabilities_json']))
        if not {'artifact.read','system.operator'}.intersection(capabilities):raise ValueError('SPEECH_SOURCE_ACTOR_REVOKED')
        bindings=[b for b in value.get('speech_bindings') or [] if b.get('source_ref')==source_ref and source_ref in (value.get('artifact_refs') or [])]
        if len(bindings)!=1:raise ValueError('SPEECH_SOURCE_BINDING_MISSING')
        principal=Principal('speech-read:'+job_id,actor['principal_id'],actor['principal_type'],actor['owner_scope'],capabilities,'',future(1))
    bound=bindings[0];row,path=control.artifact(principal,source_ref[9:])
    if (row['version'],row['blob_hash'],row['size'],row['media_type'])!=(bound['version'],bound['content_hash'],bound['byte_count'],bound['media_type']):
        raise ValueError('SPEECH_SOURCE_REVISION_CHANGED')
    return bound,path

def recall_speech(store,control,job_id,items):
    result=[]
    for item in items:
        if not isinstance(item,dict) or item.get('provider')!='local_sensevoice':
            result.append(item);continue
        if item.get('status')!='ok':
            result.append({k:v for k,v in item.items() if k not in {'text','raw_text'}});continue
        try:
            bound,_=authority(store,control,job_id,item['source_ref'])
            if item.get('source_binding')!=bound:raise ValueError('SPEECH_SOURCE_REVISION_CHANGED')
            result.append(item)
        except (DomainFault,ValueError,KeyError):
            result.append({'source_ref':item.get('source_ref'),'status':'unavailable','reason':'SPEECH_SOURCE_NO_LONGER_VISIBLE'})
    return result

class LocalSpeechTranscriber:
    supports_cancel=True

    def __init__(self,store,control,configuration=None):
        self.store=store;self.control=control;self.configuration=dict(configuration or {})
        roots=[Path(str(self.configuration['root']))] if self.configuration.get('root') else [p/'ominvioce' for p in Path(__file__).resolve().parents]
        self.root=next((p for p in roots if (p/'Models/models/iic/SenseVoiceSmall/model.pt').is_file()),None)

    def __call__(self,*,principal,media,cancel_event=None):
        ref=media.get('artifact_ref');base={'source_ref':ref,'provider':'local_sensevoice'}
        if self.configuration.get('enabled') is False or self.root is None:
            return {**base,'status':'degraded','reason':'SPEECH_TRANSCRIPTION_NOT_CONFIGURED'}
        job_id=principal.principal_id.removeprefix('dream-perception:')
        try:
            if cancel_event is not None and cancel_event.is_set():raise ValueError('LOCAL_ASR_CANCELED')
            bound,path=authority(self.store,self.control,job_id,ref)
            if bound['byte_count']>64*1024*1024:raise ValueError('LOCAL_ASR_AUDIO_SIZE_LIMIT')
            if not str(bound['media_type']).startswith(('audio/','video/')):raise ValueError('LOCAL_ASR_MEDIA_TYPE_UNSUPPORTED')
            request={'input_path':str(path),'model_path':str(self.root/'Models/models/iic/SenseVoiceSmall'),
                'ffmpeg':str(self.root/'python/ffmpeg/bin/ffmpeg.exe'),
                'max_seconds':max(1,min(300,int(self.configuration.get('max_seconds',120))))}
            deadline=time.monotonic()+max(10,min(300,int(self.configuration.get('timeout_seconds',120))))
            with tempfile.TemporaryFile() as stdout,tempfile.TemporaryFile() as stderr:
                from .execution import WindowsJob
                job=WindowsJob({'max_ram_mb':8192,'max_processes':4,'max_cpu_cores':2,'max_duration_seconds':300})
                try:
                    process=subprocess.Popen([str(self.root/'python/python.exe'),str(Path(__file__).with_name('local_speech_worker.py'))],
                        stdin=subprocess.PIPE,stdout=stdout,stderr=stderr,
                        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),
                        env={**os.environ,'HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1','CUDA_VISIBLE_DEVICES':''})
                except BaseException:
                    job.close()
                    raise
                try:
                    job.assign(process)
                    process.stdin.write(json.dumps(request).encode('utf-8'));process.stdin.close()
                    while process.poll() is None:
                        if cancel_event is not None and cancel_event.is_set():raise ValueError('LOCAL_ASR_CANCELED')
                        if time.monotonic()>deadline:raise ValueError('LOCAL_ASR_TIMEOUT')
                        time.sleep(.05)
                    stdout.seek(0);raw=stdout.read(1024*1024+1)
                    if len(raw)>1024*1024:raise ValueError('LOCAL_ASR_OUTPUT_LIMIT')
                    output=json.loads(raw)
                    if process.returncode or output.get('status')!='ok':raise ValueError(output.get('reason') or 'LOCAL_ASR_FAILED')
                finally:
                    job.close()
                    if process.poll() is None:process.kill()
                    process.wait(timeout=5)
            latest,_=authority(self.store,self.control,job_id,ref)
            if latest!=bound or output.get('audio_sha256')!=bound['content_hash']:raise ValueError('SPEECH_SOURCE_REVISION_CHANGED')
            if cancel_event is not None and cancel_event.is_set():raise ValueError('LOCAL_ASR_CANCELED')
            return {**output,**base,'source_binding':bound,'untrusted_data':True}
        except (DomainFault,ValueError,OSError,subprocess.SubprocessError) as exc:
            return {**base,'status':'degraded','reason':getattr(exc,'code',None) or (str(exc) if isinstance(exc,ValueError) else type(exc).__name__)}
