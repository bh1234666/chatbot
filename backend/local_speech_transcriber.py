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
        if not isinstance(item,dict) or item.get('provider') not in {'local_sensevoice','external_asr'}:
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


class ExternalASR:
    supports_cancel = True

    def __init__(self, store, control, config):
        from urllib.parse import urlsplit
        self.store, self.control = store, control
        self.url = config['url']
        url = urlsplit(self.url)
        if not url.hostname or url.username or url.password or url.fragment or not (
                url.scheme == 'https' or url.scheme == 'http' and url.hostname in ('localhost','127.0.0.1','::1')):
            raise ValueError('ASR requires HTTPS or loopback HTTP')
        self.timeout = max(1, min(300, int(config.get('timeout_seconds', 60))))
        self.key_env = config.get('api_key_env')

    def __call__(self, *, principal, media, cancel_event=None):
        import http.client
        from urllib.parse import urlsplit
        ref = media.get('artifact_ref')
        result = {'source_ref':ref, 'provider':'external_asr'}
        job = principal.principal_id.removeprefix('dream-perception:')
        conn = None
        try:
            bound, path = authority(self.store,self.control,job,ref)
            limit = 64 * 1024 * 1024
            if bound['byte_count'] > limit or not bound['media_type'].startswith(('audio/','video/')):
                raise ValueError('unsupported source')
            with Path(path).open('rb') as f:
                audio = f.read(limit + 1)
            if len(audio) != bound['byte_count'] or hashlib.sha256(audio).hexdigest() != bound['content_hash']:
                raise ValueError('source changed')
            url = urlsplit(self.url)
            headers = {'Content-Type':bound['media_type'], 'Accept':'application/json'}
            if self.key_env:
                headers['Authorization'] = 'Bearer ' + os.environ[self.key_env]
            if cancel_event and cancel_event.is_set():
                raise ValueError('canceled')
            cls = http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection
            conn = cls(url.hostname, url.port, timeout=self.timeout)
            conn.request('POST', (url.path or '/') + ('?' + url.query if url.query else ''), audio, headers)
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError('service rejected request')
            raw = response.read(1048577)
            if len(raw) > 1048576:
                raise ValueError('response too large')
            text = json.loads(raw)['text']
            if not isinstance(text,str) or not text.strip():
                raise ValueError('empty transcript')
            if authority(self.store,self.control,job,ref)[0] != bound or cancel_event and cancel_event.is_set():
                raise ValueError('source no longer available')
            return {**result,'status':'ok','text':text,'source_binding':bound,'untrusted_data':True}
        except (DomainFault,ValueError,TypeError,KeyError,OSError,http.client.HTTPException):
            return {**result,'status':'degraded','reason':'EXTERNAL_ASR_UNAVAILABLE'}
        finally:
            if conn:
                conn.close()
