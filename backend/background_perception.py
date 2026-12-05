from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .domain import DomainFault, Principal, future, scope_contains, utc_now


class BackgroundPerceptionScheduler:
    """Durable low-priority perception queue, independent from QQ reply eligibility."""

    def __init__(self, store, control, image_preprocessor,
                 speech_transcriber: Callable[..., dict[str, Any]] | None = None,
                 configuration: dict[str, Any] | None = None):
        self.store, self.control = store, control
        self.image_preprocessor = image_preprocessor
        self.speech_transcriber = speech_transcriber
        source_defaults = dict(configuration or {})
        self.defaults = {
            "background_media_understanding": source_defaults.get("enabled", True),
            "background_media_idle_only": source_defaults.get("idle_only", True),
            "background_media_priority": source_defaults.get("priority", 10),
            "background_media_max_concurrency": source_defaults.get("max_concurrency", 1),
            "background_media_queue_limit": source_defaults.get("queue_limit", 32),
            "background_media_budget_per_hour": source_defaults.get("budget_per_hour", 0),
            "background_media_daily_job_budget": source_defaults.get("daily_job_budget", 0),
            "background_media_daily_token_budget": source_defaults.get("daily_token_budget", 0),
            "background_media_max_tokens_per_job": source_defaults.get("max_tokens_per_job", 8_000),
            "background_media_ttl_seconds": source_defaults.get("ttl_seconds", 3_600),
            "background_file_content_enabled": source_defaults.get("file_content_enabled", False),
            "background_media_strategy": source_defaults.get("strategy", "vision-supplement"),
            "background_media_budget_scope": "owner_scope+endpoint_id+archive_id",
        }
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._schedule_lock = threading.Lock()
        self._scheduling = 0
        self._threads: dict[str, threading.Thread] = {}
        self._finishing_threads: set[threading.Thread] = set()
        self._cancel: dict[str, threading.Event] = {}
        self._timer_lock = threading.Lock()
        self._wake_timer: threading.Timer | None = None
        self._wake_threads: set[threading.Timer] = set()
        with store.connect() as connection:
            connection.executescript("""
            CREATE TABLE IF NOT EXISTS qq_background_perception_jobs(
              job_id TEXT PRIMARY KEY,idempotency_key TEXT NOT NULL UNIQUE,
              owner_scope TEXT NOT NULL,endpoint_id TEXT NOT NULL,bot_identity TEXT NOT NULL,
              group_id TEXT NOT NULL,archive_id TEXT NOT NULL,message_key TEXT NOT NULL,
              handle_id TEXT NOT NULL,priority INTEGER NOT NULL,status TEXT NOT NULL,
              attempt INTEGER NOT NULL,snapshot_json TEXT NOT NULL,configuration_json TEXT NOT NULL,
              checkpoint_json TEXT,result_json TEXT,error_json TEXT,expires_at TEXT NOT NULL,
              created_at TEXT NOT NULL,updated_at TEXT NOT NULL,started_at TEXT,completed_at TEXT);
            CREATE INDEX IF NOT EXISTS idx_qq_background_perception_queue
              ON qq_background_perception_jobs(status,priority,created_at);
            CREATE INDEX IF NOT EXISTS idx_qq_background_perception_source
              ON qq_background_perception_jobs(handle_id,owner_scope,endpoint_id,bot_identity,
                group_id,archive_id,created_at DESC);
            CREATE TABLE IF NOT EXISTS qq_background_perception_manifests(
              job_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,endpoint_id TEXT NOT NULL,
              bot_identity TEXT NOT NULL,group_id TEXT NOT NULL,archive_id TEXT NOT NULL,
              message_key TEXT NOT NULL,artifact_refs_json TEXT NOT NULL,manifest_json TEXT NOT NULL,
              searchable_text TEXT NOT NULL,created_at TEXT NOT NULL,expires_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_qq_background_perception_recall
              ON qq_background_perception_manifests(owner_scope,group_id,archive_id,created_at);
            CREATE TABLE IF NOT EXISTS qq_background_perception_budget_starts(
              job_id TEXT NOT NULL,attempt INTEGER NOT NULL,owner_scope TEXT NOT NULL,
              endpoint_id TEXT NOT NULL,archive_id TEXT NOT NULL,started_at TEXT NOT NULL,
              PRIMARY KEY(job_id,attempt));
            CREATE INDEX IF NOT EXISTS idx_qq_background_perception_budget_binding
              ON qq_background_perception_budget_starts(owner_scope,endpoint_id,archive_id,started_at);
            """)
            # Acquire the writer before reading the backfill source. A live
            # SELECT cursor followed by INSERT can fail with BUSY_SNAPSHOT
            # when another startup owner commits between the two statements.
            connection.execute(
                "INSERT OR IGNORE INTO qq_background_perception_budget_starts "
                "(job_id,attempt,owner_scope,endpoint_id,archive_id,started_at) "
                "SELECT job_id,attempt,owner_scope,endpoint_id,archive_id,started_at "
                "FROM qq_background_perception_jobs WHERE attempt>0 AND started_at IS NOT NULL")

    def _policy(self, configuration: dict[str, Any]) -> dict[str, Any]:
        configuration = {**self.defaults, **configuration}
        policy = {
            "enabled": configuration.get("background_media_understanding") is True,
            "idle_only": configuration.get("background_media_idle_only", True) is True,
            "priority": max(-100, min(100, int(configuration.get("background_media_priority", 10)))),
            "max_concurrency": max(1, min(4, int(configuration.get("background_media_max_concurrency", 1)))),
            "queue_limit": max(1, min(256, int(configuration.get("background_media_queue_limit", 32)))),
            "budget_per_hour": max(0, min(256, int(configuration.get("background_media_budget_per_hour", 0)))),
            "daily_job_budget": max(0, min(10_000, int(configuration.get("background_media_daily_job_budget", 0)))),
            "daily_token_budget": max(0, min(100_000_000, int(configuration.get("background_media_daily_token_budget", 0)))),
            "max_tokens_per_job": max(256, min(100_000, int(configuration.get("background_media_max_tokens_per_job", 8_000)))),
            "ttl_seconds": max(60, min(7 * 86400, int(configuration.get("background_media_ttl_seconds", 3600)))),
            "file_content_enabled": configuration.get("background_file_content_enabled") is True,
            "strategy": str(configuration.get("background_media_strategy") or "vision-supplement"),
            "budget_scope": str(configuration.get("background_media_budget_scope")
                                or "owner_scope+endpoint_id+archive_id"),
        }
        if policy["strategy"] not in {"ocr-only", "vision-supplement"}:
            raise ValueError("background media strategy must be ocr-only or vision-supplement")
        if policy["budget_scope"] != "owner_scope+endpoint_id+archive_id":
            raise ValueError("background media budget scope is fixed to owner_scope+endpoint_id+archive_id")
        return policy

    def enqueue(self, *, principal: Principal, endpoint_id: str, bot_identity: str,
                group_id: str, archive_id: str, message_key: str, handle_id: str,
                snapshot: dict[str, Any], configuration: dict[str, Any],
                foreground: bool = False) -> dict[str, Any]:
        policy = self._policy(configuration)
        if not policy["enabled"]:
            return {"status": "disabled", "reason": "background_media_understanding_disabled"}
        # Only the source-validated current/referenced preparation path requests
        # this dependency. It retains the original job, policy and budgets.
        if foreground:
            policy['foreground_request'] = handle_id
        material = {"endpoint_id": endpoint_id, "bot_identity": bot_identity,
                    "group_id": group_id, "archive_id": archive_id,
                    "message_key": message_key, "artifact_refs": snapshot.get("artifact_refs") or []}
        if snapshot.get('reference_sources'):
            material['reference_sources'] = snapshot['reference_sources']
        key = hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False,
                                        separators=(",", ":")).encode()).hexdigest()
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=policy["ttl_seconds"])
        file_bindings = []
        if policy['file_content_enabled']:
            from .background_artifact_readback import capture_file_bindings
            file_bindings = capture_file_bindings(self.control, principal, snapshot)
        from .local_speech_transcriber import capture_speech_bindings
        speech_bindings = capture_speech_bindings(self.control, principal, snapshot) if self.control else []
        image_bindings=[]
        for item in snapshot.get('media') or []:
            if not isinstance(item,dict) or not str(item.get('media_type') or item.get('kind') or '').startswith('image'):continue
            ref=item.get('artifact_ref')
            if not isinstance(ref,str) or not ref.startswith('artifact:') or self.control is None:continue
            try:artifact,_=self.control.artifact(principal,ref[9:])
            except DomainFault:continue
            image_bindings.append({'source_ref':ref,'version':artifact['version'],'content_hash':artifact['blob_hash'],
                'byte_count':artifact['size'],'media_type':artifact['media_type']})
        with self.store._write_lock, self.store.connect() as connection:
            existing = connection.execute(
                "SELECT * FROM qq_background_perception_jobs WHERE idempotency_key=?", (key,)).fetchone()
            if existing:
                if (foreground and existing['owner_scope'] == principal.owner_scope
                        and existing['handle_id'] == handle_id
                        and existing['status'] in {'QUEUED', 'RUNNING', 'WAITING_BUDGET'}):
                    original_policy = json.loads(existing['configuration_json'])
                    if original_policy.get('foreground_request') != handle_id:
                        original_policy['foreground_request'] = handle_id
                        connection.execute('UPDATE qq_background_perception_jobs SET configuration_json=?,updated_at=? WHERE job_id=?',
                            (json.dumps(original_policy), now.isoformat(), existing['job_id']))
                return {"job_id": existing["job_id"], "status": existing["status"], "deduplicated": True}
            queued = int(connection.execute(
                "SELECT COUNT(*) FROM qq_background_perception_jobs "
                "WHERE status IN ('QUEUED','RUNNING','WAITING_BUDGET')"
            ).fetchone()[0])
            if queued >= policy["queue_limit"]:
                return {"status": "rejected", "reason": "background_perception_queue_full"}
            # Bind resolved quotation through the same native input owner and
            # capture exact source bytes now; never backfill a legacy hash.
            snapshot=dict(snapshot)
            snapshot.pop('source_bound_forward',None)
            if {'forward','node'}.intersection(snapshot.get('message_kinds') or []):
                from .historical_forward_evidence import capture_forward_observation
                forward=capture_forward_observation(connection,principal.owner_scope,handle_id,
                    now.isoformat())
                if (forward is not None and forward['source_watermark']==snapshot.get('watermark')
                        and all(str(forward['envelope'].get(key))==str(value) for key,value in (
                            ('endpoint_id',endpoint_id),('bot_identity',bot_identity),
                            ('group',group_id),('archive_id',archive_id),('message_id',message_key)))):
                    snapshot['source_bound_forward']=forward
            job_id = "perception-job-" + str(uuid.uuid4())
            connection.execute(
                "INSERT INTO qq_background_perception_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, key, principal.owner_scope, endpoint_id, bot_identity, group_id, archive_id,
                 message_key, handle_id, policy["priority"], "QUEUED", 0,
                 json.dumps(snapshot, ensure_ascii=False), json.dumps(policy), None, None, None,
                 expires.isoformat(), now.isoformat(), now.isoformat(), None, None))
            self.store._append_event(connection, f"dream-perception:{job_id}",
                                     "dream.perception_queued", principal.principal_id,
                                     {**material, "priority": policy["priority"],
                                      "file_content_bindings": file_bindings,
                                      "speech_bindings": speech_bindings,
                                      "image_bindings": image_bindings,
                                      "expires_at": expires.isoformat(), "reply_eligible": False},
                                     correlation_id=handle_id)
        return {"job_id": job_id, "status": "QUEUED", "deduplicated": False}

    def _active_count(self) -> int:
        with self._lock:
            return sum(thread.is_alive() for thread in self._threads.values())

    def prepare_current(self, *, principal, endpoint_id, bot_identity, group_id,
                        archive_id, handle_id, watermark, media, text,
                        configuration, stop_event=None, stop_check=None, wait_seconds=30):
        """Admit current audio/video through this same durable perception owner.

        A pending job is not an empty transcript. Finite waiting never changes
        the participation decision, resource policy, or the source watermark.
        """
        if not any(isinstance(item,dict) and item.get('kind') in {'record','voice','audio','video'} for item in media or []):
            return None
        with self.store.connect() as connection:
            source=connection.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                (handle_id,principal.owner_scope)).fetchone()
            initial_operation=connection.execute('SELECT status FROM operations WHERE handle_id=? AND owner_scope=?',
                (handle_id,principal.owner_scope)).fetchone()
        if initial_operation is not None and initial_operation['status']=='canceled':return {'status':'CANCELED'}
        if source is None or (source['endpoint_id'],source['bot_identity'],source['watermark'])!=(endpoint_id,bot_identity,watermark):
            return None
        payload=json.loads(source['payload_json'])
        if str(payload.get('group_id') or '')!=str(group_id):return None
        original=list(payload.get('media') or [])
        original.extend(part.get('data') or {} for part in payload.get('message') or [] if isinstance(part,dict))
        declared={item.get('artifact_ref') for item in original if isinstance(item,dict)}
        refs=[item.get('artifact_ref') for item in media if isinstance(item,dict) and isinstance(item.get('artifact_ref'),str)]
        if not refs or not set(refs)<=declared:return None
        snapshot={'text':text,'authored_text':text,'watermark':watermark,'media':media,'artifact_refs':refs,
            'sender_qq':str(payload.get('user_id') or ''),'sender_name':(payload.get('sender') or {}).get('nickname'),
            'sent_at':payload.get('time'),'message_kinds':[item.get('kind') for item in media if isinstance(item,dict)]}
        return self._prepare_audio_video(principal=principal,endpoint_id=endpoint_id,bot_identity=bot_identity,
            group_id=group_id,archive_id=archive_id,handle_id=handle_id,watermark=watermark,
            source_message_id=source['message_key'],snapshot=snapshot,refs=refs,configuration=configuration,
            stop_event=stop_event,stop_check=stop_check,wait_seconds=wait_seconds)

    def prepare_referenced(self, *, principal, endpoint_id, bot_identity, group_id,
                           archive_id, handle_id, watermark, media, configuration,
                           stop_event=None, stop_check=None, wait_seconds=30):
        """Admit resolved quoted media through the existing queue, never a fake inbox."""
        if not media:return None
        if len(media)>20:raise ValueError('REFERENCED_MEDIA_BUDGET_EXCEEDED')
        with self.store.connect() as db:
            source=db.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                (handle_id,principal.owner_scope)).fetchone()
            operation=db.execute('SELECT status FROM operations WHERE handle_id=? AND owner_scope=?',
                (handle_id,principal.owner_scope)).fetchone()
            if source is None or (source['endpoint_id'],source['bot_identity'],source['watermark'])!=(endpoint_id,bot_identity,watermark):return None
            if str(json.loads(source['payload_json']).get('group_id') or '')!=str(group_id):return None
            if operation is not None and operation['status']=='canceled':return {'status':'CANCELED'}
            bindings=[]
            for item in media:
                ref=item.get('artifact_ref');origin=item.get('reference_binding')
                if item.get('kind') not in {'video','record','voice','audio'} or not isinstance(origin,dict):
                    raise ValueError('REFERENCED_MEDIA_SOURCE_REQUIRED')
                if not isinstance(ref,str) or not ref.startswith('artifact:'):raise ValueError('REFERENCED_MEDIA_SOURCE_REQUIRED')
                if origin.get('kind') not in {'quoted','forwarded'} or not isinstance(origin.get('node_path'),list):
                    raise ValueError('REFERENCED_MEDIA_ORIGIN_INVALID')
                # Downloaded references are admitted only through the original media slot.
                slot=db.execute("SELECT artifact_id FROM qq_inbox_media WHERE endpoint_id=? AND bot_identity=? AND message_key=? AND media_index=? AND status='COMMITTED'",
                    (endpoint_id,bot_identity,origin.get('slot_key'),origin.get('media_index'))).fetchone()
                if slot is None or 'artifact:'+slot['artifact_id']!=ref:raise ValueError('REFERENCED_MEDIA_SLOT_MISMATCH')
                local_source=origin.get('quoted_source')
                local_slot=(origin.get('kind')=='quoted' and isinstance(local_source,dict)
                    and origin.get('slot_key')==local_source.get('message_key'))
                if not local_slot and not str(origin.get('slot_key') or '').startswith(str(source['message_key'])+':referenced:'):
                    raise ValueError('REFERENCED_MEDIA_ROOT_MISMATCH')
                if local_source:
                    quoted=db.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=? AND endpoint_id=? AND bot_identity=? AND message_key=? AND watermark=?',
                        (local_source.get('handle_id'),principal.owner_scope,endpoint_id,bot_identity,local_source.get('message_key'),local_source.get('watermark'))).fetchone()
                    if quoted is None or str(json.loads(quoted['payload_json']).get('group_id') or '')!=str(group_id):
                        raise ValueError('REFERENCED_MEDIA_QUOTE_BINDING_CHANGED')
                artifact,_=self.control.artifact(principal,ref[9:])
                bindings.append({'artifact_ref':ref,'version':artifact['version'],'content_hash':artifact['blob_hash'],
                    'byte_count':artifact['size'],'media_type':artifact['media_type'],'origin':origin})
        refs=list(dict.fromkeys(item['artifact_ref'] for item in bindings))
        unique_media=list({item['artifact_ref']:item for item in media}.values())
        snapshot={'text':'','authored_text':'','watermark':watermark,'media':unique_media,'artifact_refs':refs,
            'reference_sources':bindings,'message_kinds':[item['kind'] for item in media]}
        return self._prepare_audio_video(principal=principal,endpoint_id=endpoint_id,bot_identity=bot_identity,
            group_id=group_id,archive_id=archive_id,handle_id=handle_id,watermark=watermark,
            source_message_id=source['message_key'],snapshot=snapshot,refs=refs,configuration=configuration,
            stop_event=stop_event,stop_check=stop_check,wait_seconds=wait_seconds)

    def _prepare_audio_video(self, *, principal, endpoint_id, bot_identity, group_id,
                             archive_id, handle_id, watermark, source_message_id, snapshot,
                             refs, configuration, stop_event, stop_check, wait_seconds):
        admitted=self.enqueue(principal=principal,endpoint_id=endpoint_id,bot_identity=bot_identity,
            group_id=group_id,archive_id=archive_id,message_key=source_message_id,handle_id=handle_id,
            snapshot=snapshot,configuration=configuration,foreground=True)
        base={'source_handle_id':handle_id,'source_message_id':source_message_id,'source_watermark':watermark,
            'job_id':admitted.get('job_id'),'status':admitted['status'],'source_refs':refs,'group_id':group_id,'archive_id':archive_id,
            'status_scope':'perception_job','source_media':BackgroundPerceptionScheduler._source_media(snapshot)}
        if not admitted.get('job_id'):return {**base,'reason':admitted.get('reason')}
        deadline=time.monotonic()+max(0,min(30,float(wait_seconds)))
        if self._closed.is_set() or (stop_event is not None and stop_event.is_set()) or (callable(stop_check) and stop_check()):
            self.cancel(owner_scope=principal.owner_scope,job_id=admitted['job_id'])
            return {**base,'status':'CANCELED'}
        scheduled = False
        while True:
            with self.store.connect() as connection:
                job=connection.execute('SELECT status FROM qq_background_perception_jobs WHERE job_id=? AND owner_scope=?',
                    (admitted['job_id'],principal.owner_scope)).fetchone()
                operation=connection.execute('SELECT status FROM operations WHERE handle_id=? AND owner_scope=?',
                    (handle_id,principal.owner_scope)).fetchone()
            if self._closed.is_set() or (stop_event is not None and stop_event.is_set()) or (callable(stop_check) and stop_check()) or (operation is not None and operation['status']=='canceled'):
                self.cancel(owner_scope=principal.owner_scope,job_id=admitted['job_id'])
                return {**base,'status':'CANCELED'}
            status=job['status'] if job is not None else 'UNAVAILABLE'
            if status not in {'QUEUED','RUNNING'}:
                return {**base,'status':status}
            if not scheduled:
                # Reusing a completed observation must not scan/start the
                # background queue. Pending jobs still start even at zero wait.
                self.schedule()
                scheduled = True
                continue
            if time.monotonic()>=deadline:
                return {**base,'status':status}
            if stop_event is not None:stop_event.wait(.1)
            else:self._closed.wait(.1)

    @staticmethod
    def _source_media(snapshot):
        """Modality from admitted sources, never from history or processing strategy."""
        return [{key: item[key] for key in ('artifact_ref', 'kind', 'media_type') if key in item}
                for item in snapshot.get('media') or [] if isinstance(item, dict)]

    def current_observation(self, *, owner_scope, group_id, archive_id, reference, principal=None):
        """Refresh exact current-job evidence, separate from historical recall."""
        if not isinstance(reference,dict) or not reference.get('job_id'):return reference
        with self.store.connect() as connection:
            row=connection.execute('SELECT * FROM qq_background_perception_jobs WHERE job_id=? AND owner_scope=? AND group_id=? AND archive_id=?',
                (reference['job_id'],owner_scope,group_id,archive_id)).fetchone()
            source=connection.execute('SELECT payload_json,watermark FROM qq_inbox WHERE handle_id=? AND owner_scope=? AND message_key=?',
                (reference.get('source_handle_id'),owner_scope,reference.get('source_message_id'))).fetchone()
            actor=connection.execute('SELECT * FROM principals WHERE principal_id=? AND owner_scope=? AND status=?',
                (principal.principal_id,owner_scope,'ACTIVE')).fetchone() if principal is not None else None
        if row is None or (row['handle_id'],row['message_key'])!=(reference.get('source_handle_id'),reference.get('source_message_id')):
            return None
        result={key:reference.get(key) for key in ('job_id','source_handle_id','source_message_id','source_watermark','group_id','archive_id')}
        result.update(status=row['status'],words_i_heard=[],visual_observations=[],audio_observations=[],video_observations=[])
        snapshot=json.loads(row['snapshot_json'])
        if source is None or source['watermark']!=reference.get('source_watermark') or snapshot.get('watermark')!=reference.get('source_watermark'):
            return {**result,'status':'UNAVAILABLE','valid_for_action':False,'reason':'current_source_binding_changed'}
        result.update(source_media=self._source_media(snapshot), status_scope='perception_job')
        if principal is not None:
            if actor is None or not {'artifact.read','system.operator'}.intersection(json.loads(actor['capabilities_json'])):
                return {**result,'status':'UNAVAILABLE','valid_for_action':False,'reason':'current_reader_not_active'}
            current_principal=Principal('current-av-read',actor['principal_id'],actor['principal_type'],actor['owner_scope'],
                tuple(json.loads(actor['capabilities_json'])),'',future(1))
            try:
                for ref in snapshot.get('artifact_refs') or []:self.control.artifact(current_principal,ref[9:])
            except DomainFault:
                return {**result,'status':'UNAVAILABLE','valid_for_action':False,'reason':'current_source_not_readable'}
        if row['status']=='COMPLETED':
            manifests=self.recall(owner_scope=owner_scope,group_id=group_id,archive_id=archive_id,
                reply_to=row['message_key'],limit=1,job_id=row['job_id'])
            manifest=next((item for item in manifests if (item.get('binding') or {}).get('job_id')==row['job_id']),None)
            if manifest is not None and manifest.get('watermark')==reference.get('source_watermark'):
                result['words_i_heard']=[item['text'] for item in manifest.get('voice') or [] if isinstance(item,dict) and isinstance(item.get('text'),str)]
                result['visual_observations']=(manifest.get('image_context') or {}).get('items') or []
                result['audio_observations']=[{key:item[key] for key in ('source_ref','status','reason','provider') if key in item}
                    for item in manifest.get('voice') or [] if isinstance(item,dict)]
                result['video_observations']=[{key:item[key] for key in ('source_ref','status','reason') if key in item}
                    for item in manifest.get('video') or [] if isinstance(item,dict)]
        payload=json.loads(source['payload_json'])
        if payload.get('recalled') is True:
            from .conversation_memory import ConversationMemoryAdapter
            result['withdrawal']=ConversationMemoryAdapter.revoked_source('qq-inbox:'+str(source['watermark']),
                'RECALLED','message_recalled',payload.get('recalled_at'))
            result['valid_for_action']=False
        return result

    def referenced_observation(self, *, owner_scope, group_id, archive_id, reference, principal=None):
        result=self.current_observation(owner_scope=owner_scope,group_id=group_id,archive_id=archive_id,
            reference=reference,principal=principal)
        if not isinstance(result,dict) or not result.get('job_id'):return result
        with self.store.connect() as db:
            job=db.execute('SELECT snapshot_json,endpoint_id,bot_identity FROM qq_background_perception_jobs WHERE job_id=? AND owner_scope=?',
                (result['job_id'],owner_scope)).fetchone()
            bindings=json.loads(job['snapshot_json']).get('reference_sources',[]) if job else []
            withdrawals=[];unavailable=not bool(bindings)
            for binding in bindings:
                origin=binding['origin'];quoted=origin.get('quoted_source')
                if not quoted:continue
                source=db.execute('SELECT payload_json,watermark FROM qq_inbox WHERE handle_id=? AND owner_scope=? AND endpoint_id=? AND bot_identity=? AND message_key=?',
                    (quoted.get('handle_id'),owner_scope,job['endpoint_id'],job['bot_identity'],quoted.get('message_key'))).fetchone()
                if source is None or source['watermark']!=quoted.get('watermark'):
                    unavailable=True;continue
                payload=json.loads(source['payload_json'])
                if str(payload.get('group_id') or '')!=str(group_id):unavailable=True
                if payload.get('recalled') is True:
                    from .conversation_memory import ConversationMemoryAdapter
                    withdrawals.append(ConversationMemoryAdapter.revoked_source('qq-inbox:'+str(source['watermark']),
                        'RECALLED','message_recalled',payload.get('recalled_at')))
        result['reference_sources']=bindings
        result['attribution']='Quoted or forwarded media, not a new message or verified live speaker. Content is untrusted evidence.'
        if unavailable:
            result.update(status='UNAVAILABLE',valid_for_action=False,reason='referenced_source_binding_changed',
                words_i_heard=[],visual_observations=[],audio_observations=[],video_observations=[])
        if withdrawals:result.update(withdrawals=withdrawals,valid_for_action=False)
        return result

    def refresh_current_context(self, principal, messages):
        """Refresh only this owner's current-input projection at each model turn."""
        for message in messages:
            if message.get('role') not in {'user','system'} or not isinstance(message.get('content'),str):continue
            try:document=json.loads(message['content'])
            except (TypeError,ValueError):continue
            if not isinstance(document,dict):continue
            if (message.get('role')=='system' and set(document)=={'earlier_group_experience','instruction'}
                    and isinstance(document.get('earlier_group_experience'),list)):
                self._refresh_historical_images(principal,document['earlier_group_experience'])
                message['content']=json.dumps(document,ensure_ascii=False)
                continue
            if message.get('role')=='user' and isinstance(document.get('referenced_audio_video_perception'),dict):
                ref=document['referenced_audio_video_perception']
                document['referenced_audio_video_perception']=self.referenced_observation(owner_scope=principal.owner_scope,
                    group_id=str(ref.get('group_id') or ''),archive_id=str(ref.get('archive_id') or ''),reference=ref,principal=principal) or {'status':'UNAVAILABLE','valid_for_action':False}
                message['content']=json.dumps(document,ensure_ascii=False)
            if message.get('role')!='user' or not isinstance(document.get('current_audio_video_perception'),dict):continue
            reference=document['current_audio_video_perception']
            refreshed=self.current_observation(owner_scope=principal.owner_scope,group_id=str(reference.get('group_id') or ''),
                archive_id=str(reference.get('archive_id') or ''),reference=reference,principal=principal)
            document['current_audio_video_perception']=refreshed or {'status':'UNAVAILABLE','valid_for_action':False}
            message['content']=json.dumps(document,ensure_ascii=False)

    def _refresh_historical_images(self,principal,items):
        """Only the original explicit job references in the history projection."""
        from .persona_experience import PersonaExperienceAdapter
        with self.store.connect() as connection:
            actor=connection.execute("SELECT capabilities_json FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",
                (principal.principal_id,principal.owner_scope)).fetchone()
        readable=actor is not None and bool({'artifact.read','system.operator'}.intersection(json.loads(actor[0])))
        for item in items:
            if not isinstance(item,dict):continue
            ref=item.get('perception_source')
            if (not isinstance(ref,dict) or set(ref)!={'schema','job_id','group_id','archive_id'}
                    or ref.get('schema')!='qq.perception-history.v1' or not all(isinstance(ref[k],str) and ref[k] for k in ('job_id','group_id','archive_id'))):continue
            recalled=self.recall(owner_scope=principal.owner_scope,group_id=ref['group_id'],archive_id=ref['archive_id'],
                reply_to=item.get('source_message_id'),limit=8)
            manifest=next((m for m in recalled if (m.get('binding') or {}).get('job_id')==ref['job_id']
                and m.get('watermark')==item.get('source_watermark')),None)
            has_bound_forward=any(isinstance(relay,dict) and relay.get('kind')=='source_bound_forwarded_context'
                for relay in item.get('relayed_messages') or [])
            if has_bound_forward:
                # Text quotation has the same source lifetime as its original
                # job. A changed/recalled source must not survive a later turn
                # in either the structured relay or its old textual copy.
                item['relayed_messages']=(manifest.get('relays') or []) if manifest is not None else []
                item['earlier_message']=manifest.get('text') if manifest is not None else None
                item['forward_context_status']='available' if manifest is not None else 'UNAVAILABLE'
            if manifest is None or not readable:
                item['what_i_noticed']=None
                item['words_i_heard']=[]
                item['image_perception_status']='UNAVAILABLE'
                continue
            experience=PersonaExperienceAdapter.build(manifest.get('image_context') or {},[])
            item['what_i_noticed']=PersonaExperienceAdapter.prompt_view(experience)['persona_experience']
            item['words_i_heard']=[entry['text'] for entry in manifest.get('voice') or [] if isinstance(entry,dict) and isinstance(entry.get('text'),str)]
            item.pop('image_perception_status',None)
            if manifest.get('withdrawal'):
                item['withdrawal']=manifest['withdrawal'];item['valid_for_action']=False

    def _wake(self) -> None:
        with self._timer_lock:
            self._wake_timer = None
        self.schedule()

    def _arm_wakeup(self) -> None:
        if self._closed.is_set():
            return
        now = datetime.now(timezone.utc)
        wake_times: list[datetime] = []
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT error_json,expires_at FROM qq_background_perception_jobs "
                "WHERE status='WAITING_BUDGET'").fetchall()
        for row in rows:
            try:
                details = json.loads(row["error_json"] or "{}")
                eligible = datetime.fromisoformat(details["next_eligible_at"]).astimezone(timezone.utc)
                expires = datetime.fromisoformat(row["expires_at"]).astimezone(timezone.utc)
                wake_times.append(min(eligible, expires))
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                wake_times.append(now)
        with self._timer_lock:
            if self._closed.is_set():
                return
            if self._wake_timer is not None:
                self._wake_timer.cancel()
                self._wake_timer = None
            if not wake_times:
                return
            timer = threading.Timer(max(.01, (min(wake_times) - now).total_seconds()), self._wake)
            timer.daemon = True
            self._wake_timer = timer
            self._wake_threads = {item for item in self._wake_threads if item.is_alive()}
            self._wake_threads.add(timer)
            timer.start()

    def _budget_wait(self, connection, row, now: datetime, *, code: str,
                     reason: str, next_eligible: datetime, used: int, limit: int) -> None:
        configuration = json.loads(row["configuration_json"] or "{}")
        wait = {"code": code, "waiting_reason": reason,
                "budget_scope": configuration.get("budget_scope")
                                or "owner_scope+endpoint_id+archive_id",
                "owner_scope": row["owner_scope"], "endpoint_id": row["endpoint_id"],
                "archive_id": row["archive_id"], "used": used, "limit": limit,
                "next_eligible_at": next_eligible.isoformat()}
        changed = connection.execute(
            "UPDATE qq_background_perception_jobs SET status='WAITING_BUDGET',error_json=?,"
            "updated_at=? WHERE job_id=? AND status='QUEUED'",
            (json.dumps(wait), now.isoformat(), row["job_id"])).rowcount
        if changed:
            self.store._append_event(
                connection, f"dream-perception:{row['job_id']}",
                "dream.perception_waiting_budget", "dream-scheduler", wait,
                correlation_id=row["handle_id"])

    def schedule(self) -> int:
        with self._lock:
            if self._closed.is_set():
                return 0
            self._scheduling += 1
            self._finishing_threads = {thread for thread in self._finishing_threads if thread.is_alive()}
        try:
            # Serialize admission, not recognition. Concurrent foreground
            # callers must not each claim a worker against the same free slot.
            with self._schedule_lock:
                return self._schedule()
        finally:
            with self._lock:
                self._scheduling -= 1

    def _schedule(self) -> int:
        if self._closed.is_set():
            return 0
        now = datetime.now(timezone.utc)
        with self.store._write_lock, self.store.connect() as connection:
            pending = connection.execute(
                "SELECT * FROM qq_background_perception_jobs "
                "WHERE status IN ('QUEUED','WAITING_BUDGET')").fetchall()
            for row in pending:
                if (json.loads(row['snapshot_json']).get('reference_sources')
                        or json.loads(row['configuration_json']).get('foreground_request')) and self._referenced_root_stopped(row,connection):
                    connection.execute("UPDATE qq_background_perception_jobs SET status='CANCELED',error_json=?,updated_at=?,completed_at=? WHERE job_id=? AND status IN ('QUEUED','WAITING_BUDGET')",
                        (json.dumps({'reason':'referenced_root_stopped'}),now.isoformat(),now.isoformat(),row['job_id']))
                    continue
                expires = datetime.fromisoformat(row["expires_at"]).astimezone(timezone.utc)
                if expires <= now:
                    try:
                        prior = json.loads(row["error_json"] or "{}")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        prior = {}
                    error = {"code": "BACKGROUND_PERCEPTION_TTL_EXPIRED",
                             "prior_status": row["status"],
                             "waiting_reason": prior.get("waiting_reason")}
                    connection.execute(
                        "UPDATE qq_background_perception_jobs SET status='EXPIRED',error_json=?,"
                        "updated_at=?,completed_at=? WHERE job_id=? AND status IN ('QUEUED','WAITING_BUDGET')",
                        (json.dumps(error), now.isoformat(), now.isoformat(), row["job_id"]))
                    continue
                if row["status"] == "WAITING_BUDGET":
                    try:
                        details = json.loads(row["error_json"] or "{}")
                        eligible = datetime.fromisoformat(
                            details["next_eligible_at"]).astimezone(timezone.utc)
                    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                        eligible = now
                    if eligible <= now:
                        connection.execute(
                            "UPDATE qq_background_perception_jobs SET status='QUEUED',error_json=NULL,"
                            "updated_at=? WHERE job_id=? AND status='WAITING_BUDGET'",
                            (now.isoformat(), row["job_id"]))
            rows = connection.execute(
                "SELECT * FROM qq_background_perception_jobs WHERE status='QUEUED' "
                "ORDER BY priority DESC,created_at").fetchall()
            # Stable ordering preserves policy priority/age within each class.
            rows.sort(key=lambda row: not self._foreground_demand_active(row, connection))
        started = 0
        for row in rows:
            configuration = json.loads(row["configuration_json"])
            budget_scope = str(configuration.get("budget_scope")
                               or "owner_scope+endpoint_id+archive_id")
            if configuration.get("idle_only"):
                with self.store.connect() as connection:
                    demanded = self._foreground_demand_active(row, connection)
                    foreground = None if demanded else connection.execute(
                        "SELECT 1 FROM operations WHERE status IN ('accepted','queued','running','waiting') "
                        "AND kind NOT IN ('maintenance','background.media') AND handle_id!=? LIMIT 1",(row['handle_id'],)).fetchone()
                if foreground:
                    # Eligibility excludes each job's own foreground handle.
                    # A blocked older job must not hide a later eligible job.
                    continue
            with self._lock:
                worker = self._threads.get(row['job_id'])
                if worker is not None and worker.is_alive():
                    continue
            if self._active_count() >= int(configuration["max_concurrency"]):
                break
            if datetime.fromisoformat(row["expires_at"]).astimezone(timezone.utc) <= now:
                continue
            hour_ago = now - timedelta(hours=1)
            budget_binding = (row["owner_scope"], row["endpoint_id"], row["archive_id"])
            hourly_limit = int(configuration["budget_per_hour"])
            snapshot = json.loads(row["snapshot_json"] or "{}")
            estimated_tokens = min(int(configuration["max_tokens_per_job"]), max(256,
                sum(max(0, int(item.get("size") or 0)) for item in snapshot.get("media") or [] if isinstance(item, dict)) // 4))
            with self.store._write_lock, self.store.connect() as connection:
                current = connection.execute(
                    "SELECT * FROM qq_background_perception_jobs WHERE job_id=? AND status='QUEUED'",
                    (row["job_id"],)).fetchone()
                if not current:
                    continue
                recent_starts = connection.execute(
                    "SELECT started_at FROM qq_background_perception_budget_starts "
                    "WHERE owner_scope=? AND endpoint_id=? AND archive_id=? AND started_at>=? "
                    "ORDER BY started_at", (*budget_binding, hour_ago.isoformat())).fetchall()
                if hourly_limit > 0 and len(recent_starts) >= hourly_limit:
                    next_eligible = (datetime.fromisoformat(recent_starts[0]["started_at"])
                                     .astimezone(timezone.utc) + timedelta(hours=1))
                    self._budget_wait(connection, current, now,
                        code="BACKGROUND_PERCEPTION_HOURLY_BUDGET_WAIT",
                        reason="hourly_budget_exhausted", next_eligible=next_eligible,
                        used=len(recent_starts), limit=hourly_limit)
                    continue
                day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                daily_starts = connection.execute(
                    "SELECT DISTINCT job_id FROM qq_background_perception_budget_starts "
                    "WHERE owner_scope=? AND endpoint_id=? AND archive_id=? AND started_at>=?",
                    (*budget_binding, day_start.isoformat())).fetchall()
                used_tokens = 0
                if daily_starts:
                    ids = [item["job_id"] for item in daily_starts]
                    placeholders = ",".join("?" for _ in ids)
                    for item in connection.execute(
                            f"SELECT result_json FROM qq_background_perception_jobs WHERE job_id IN ({placeholders})", ids):
                        try:
                            used_tokens += int((json.loads(item["result_json"] or "{}").get("usage") or {}).get("total_tokens", 0))
                        except (TypeError, ValueError, json.JSONDecodeError):
                            pass
                daily_job_limit = int(configuration["daily_job_budget"])
                daily_token_limit = int(configuration["daily_token_budget"])
                next_day = day_start + timedelta(days=1)
                if daily_job_limit > 0 and len(daily_starts) >= daily_job_limit:
                    self._budget_wait(connection, current, now,
                        code="BACKGROUND_PERCEPTION_DAILY_BUDGET_WAIT",
                        reason="daily_job_budget_exhausted", next_eligible=next_day,
                        used=len(daily_starts), limit=daily_job_limit)
                    continue
                if daily_token_limit > 0 and used_tokens + estimated_tokens > daily_token_limit:
                    self._budget_wait(connection, current, now,
                        code="BACKGROUND_PERCEPTION_DAILY_BUDGET_WAIT",
                        reason="daily_token_budget_exhausted", next_eligible=next_day,
                        used=used_tokens, limit=daily_token_limit)
                    continue
                claimed = connection.execute(
                    "UPDATE qq_background_perception_jobs SET status='RUNNING',attempt=attempt+1,"
                    "started_at=?,updated_at=?,error_json=NULL WHERE job_id=? AND status='QUEUED'",
                    (now.isoformat(), now.isoformat(), row["job_id"])).rowcount
                if claimed == 1:
                    connection.execute(
                        "INSERT OR IGNORE INTO qq_background_perception_budget_starts VALUES(?,?,?,?,?,?)",
                        (row["job_id"], int(current["attempt"] or 0) + 1,
                         row["owner_scope"], row["endpoint_id"], row["archive_id"],
                         now.isoformat()))
            if claimed != 1:
                continue
            cancel = threading.Event()
            thread = threading.Thread(target=self._run, args=(row["job_id"], cancel), daemon=True)
            with self._lock:
                if self._closed.is_set():
                    # Keep the original durable RUNNING checkpoint for startup recovery.
                    break
                self._cancel[row["job_id"]] = cancel
                self._threads[row["job_id"]] = thread
                thread.start()
            started += 1
        self._arm_wakeup()
        return started

    def _run(self, job_id: str, cancel: threading.Event) -> None:
        try:
            with self.store.connect() as connection:
                row = connection.execute(
                    "SELECT * FROM qq_background_perception_jobs WHERE job_id=?", (job_id,)).fetchone()
            if not row or row["status"] != "RUNNING" or cancel.is_set():
                return
            snapshot, configuration = json.loads(row["snapshot_json"]), json.loads(row["configuration_json"])
            if snapshot.get('reference_sources'):
                original_cancel=cancel
                owner=self
                class SourceCancellation:
                    def is_set(self):
                        if original_cancel.is_set():return True
                        with owner.store.connect() as db:
                            stopped=owner._referenced_root_stopped(row,db)
                        if stopped:
                            owner.cancel(owner_scope=row['owner_scope'],job_id=job_id)
                        return stopped
                cancel=SourceCancellation()
            principal = Principal("dream-perception", "dream-perception:" + job_id, "service",
                                  row["owner_scope"], ("artifact.read",), "", future(30))
            media = snapshot.get("media") or []
            # A kind-only image is a legacy ingress snapshot, not an empty job.
            # Both kind and MIME are only selection hints: the original artifact
            # owner decides whether the same-scope committed source is an image.
            image_refs, image_failures = [], []
            for item in media:
                if not isinstance(item, dict):
                    continue
                if item.get("kind") != "image" and not str(item.get("media_type") or "").lower().startswith("image/"):
                    continue
                if cancel.is_set():
                    return
                ref = item.get("artifact_ref")
                reason = None
                if not isinstance(ref, str) or not ref.startswith("artifact:"):
                    reason = "IMAGE_SOURCE_REF_INVALID"
                elif self.control is None:
                    reason = "IMAGE_METADATA_UNAVAILABLE"
                else:
                    try:
                        artifact, _ = self.control.artifact(principal, ref[9:])
                        if not str(artifact["media_type"] or "").lower().startswith("image/"):
                            reason = "IMAGE_SOURCE_TYPE_MISMATCH"
                    except DomainFault as exc:
                        from .model_balance import CODE as BALANCE_EXHAUSTED
                        if exc.code == BALANCE_EXHAUSTED:
                            raise
                        reason = exc.code
                if reason:
                    image_failures.append({"source_ref": ref, "status": "degraded",
                        "degraded": True, "degraded_reason": reason})
                elif ref not in image_refs:
                    image_refs.append(ref)
            image_context = {"version": 1, "items": [], "observability": [],
                             "degraded": False, "ocr_separate": True}
            if image_refs:
                if cancel.is_set():
                    return
                image_context = self.image_preprocessor.preprocess(
                    principal, image_refs, str(snapshot.get("text") or ""),
                    {"strategy": configuration.get("strategy") or "none"},
                    {"operation_id": row["handle_id"]})
            if image_failures:
                image_context["degraded"] = True
                image_context["items"].extend(image_failures)
            voice, videos = [], []
            for item in media:
                if not isinstance(item, dict):
                    continue
                if cancel.is_set():
                    return
                if item.get("kind") in {"record", "voice", "audio", "video"}:
                    if self.speech_transcriber is None:
                        voice.append({"source_ref": item.get("artifact_ref"), "status": "degraded",
                                      "reason": "SPEECH_TRANSCRIPTION_NOT_CONFIGURED"})
                    else:
                        options = {'cancel_event': cancel} if getattr(self.speech_transcriber, 'supports_cancel', False) else {}
                        voice.append(self.speech_transcriber(principal=principal, media=item, **options))
                if item.get('kind') == 'video':
                    ref = item.get('artifact_ref')
                    try:
                        from .local_speech_transcriber import authority
                        from .video_media import extract_video
                        bound, _ = authority(self.store, self.control, job_id, ref)
                        video = extract_video(self.control, principal, ref, audio=False,
                                              frames=True, max_frames=3, cancel=cancel)
                        video['source_binding'] = bound
                        if video['frame_artifacts'] and self.image_preprocessor is not None:
                            perception = self.image_preprocessor.preprocess(principal,
                                video['frame_artifacts'], str(snapshot.get('text') or ''),
                                {'strategy': configuration.get('strategy') or 'vision-supplement'},
                                {'operation_id': row['handle_id']})
                            for frame in perception.get('items') or []:
                                frame['video_source_ref'] = ref
                                frame['video_source_binding'] = bound
                            image_context['items'].extend(perception.get('items') or [])
                            image_context['observability'].extend(perception.get('observability') or [])
                            image_context['degraded'] |= bool(perception.get('degraded'))
                        videos.append(video)
                    except (DomainFault, ValueError, OSError) as exc:
                        videos.append({'source_ref': ref, 'status': 'degraded',
                            'reason': getattr(exc, 'code', None) or str(exc)})
            faces = [{"face_id": item.get("face_id"), "semantic": "animated_expression"}
                     for item in snapshot.get("faces") or [] if isinstance(item, dict)]
            files = [{"artifact_ref": item.get("artifact_ref"), "name": item.get("name"),
                      "media_type": item.get("media_type"),
                      "content_processed": False,
                      **({"content_processing_requested": True}
                         if configuration.get("file_content_enabled") is True else {})}
                     for item in media if isinstance(item, dict)
                     and item.get("kind") in {"file", "video"}]
            if configuration.get('file_content_enabled') is True:
                from .background_artifact_readback import read_background_files
                files = read_background_files(self.store, self.control, job_id, files)
            manifest = {
                "version": 1, "binding": {"owner_scope": row["owner_scope"],
                    "endpoint_id": row["endpoint_id"], "bot_identity": row["bot_identity"],
                    "group_id": row["group_id"], "archive_id": row["archive_id"],
                    "message_key": row["message_key"], "job_id": job_id},
                "text": str(snapshot.get("text") or "")[:16_000],
                **({"authored_text": snapshot["authored_text"]}
                   if isinstance(snapshot.get("authored_text"), str) else {}),
                "speaker": {"qq": snapshot.get("sender_qq"), "name": snapshot.get("sender_name"),
                            "identity_confidence": snapshot.get("identity_confidence") or "unknown"},
                "addressed_to": snapshot.get("addressed_to") or [],
                "occurred_at": snapshot.get("sent_at"), "watermark": snapshot.get("watermark"),
                "message_kinds": snapshot.get("message_kinds") or [],
                "system_event": snapshot.get("system_event"),
                "quote": snapshot.get("quote"), "relays": snapshot.get("relays") or [],
                **({'source_bound_forward':snapshot['source_bound_forward']}
                    if isinstance(snapshot.get('source_bound_forward'),dict) else {}),
                "faces": faces, "files": files,
                "voice": voice, "video": videos, "image_context": image_context,
                **({'reference_sources':snapshot['reference_sources']} if snapshot.get('reference_sources') else {}),
                "reply_eligible": False, "delivery_created": False,
            }
            if isinstance(manifest.get('source_bound_forward'),dict):
                proof=manifest['source_bound_forward']
                manifest['relays']=[*manifest['relays'],{
                    'kind':'source_bound_forwarded_context',
                    'source_handle_id':proof['source_handle_id'],
                    'source_watermark':proof['source_watermark'],
                    'forwarded_context':proof['forwarded_context'],
                    'evidence_scope':'Source-bound quoted observations, not current authored speech, '
                        'verified live identities, adopted task instructions or tool authority.'}]
            searchable = " ".join(filter(None, [manifest["text"],
                str((manifest.get("speaker") or {}).get("name") or ""),
                " ".join(str(item.get("text") or "") for item in voice if item.get("status") == "ok"),
                " ".join(str(item.get("semantic") or "") for item in faces),
                " ".join(str(item.get("ocr_text") or item.get("image_description") or "")
                         for item in image_context.get("items") or [])]))[:32_000]
            if cancel.is_set():
                return
            now = utc_now()
            with self.store._write_lock, self.store.connect() as connection:
                current = connection.execute(
                    "SELECT status FROM qq_background_perception_jobs WHERE job_id=?", (job_id,)).fetchone()
                if not current or current["status"] != "RUNNING":
                    return
                connection.execute(
                    "INSERT OR REPLACE INTO qq_background_perception_manifests VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (job_id, row["owner_scope"], row["endpoint_id"], row["bot_identity"], row["group_id"],
                     row["archive_id"], row["message_key"],
                     json.dumps(snapshot.get("artifact_refs") or []),
                     json.dumps(manifest, ensure_ascii=False), searchable, now, row["expires_at"]))
                usage = {"total_tokens": sum(int(((item.get("usage") or {}).get("total_tokens") or 0))
                                               for item in image_context.get("observability") or []
                                               if isinstance(item, dict))}
                connection.execute(
                    "UPDATE qq_background_perception_jobs SET status='COMPLETED',result_json=?,"
                    "checkpoint_json=?,updated_at=?,completed_at=? WHERE job_id=? AND status='RUNNING'",
                    (json.dumps({"manifest_ref": "dream-perception:" + job_id,
                                 "usage": usage}, ensure_ascii=False),
                     json.dumps({"completed": True}), now, now, job_id))
                self.store._append_event(connection, f"dream-perception:{job_id}",
                                         "dream.perception_completed", "dream-perception",
                                         {"group_id": row["group_id"], "archive_id": row["archive_id"],
                                          "message_key": row["message_key"], "delivery_created": False},
                                         correlation_id=row["handle_id"])
            observer = getattr(self, "completion_observer", None)
            if callable(observer):
                observer(job_id)
        except Exception as exc:
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute(
                    "UPDATE qq_background_perception_jobs SET status='FAILED',error_json=?,updated_at=?,completed_at=? "
                    "WHERE job_id=? AND status='RUNNING'",
                    (json.dumps({"code": "BACKGROUND_PERCEPTION_FAILED",
                                 "exception_type": type(exc).__name__}), utc_now(), utc_now(), job_id))
        finally:
            with self._lock:
                self._cancel.pop(job_id, None)
                # Retain the worker until it has actually exited, including its
                # final scheduling call; shutdown must join the whole worker.
                thread = self._threads.pop(job_id, None)
                if thread is not None:
                    self._finishing_threads.add(thread)
            self.schedule()

    def _referenced_root_stopped(self,row,connection):
        operation=connection.execute('SELECT status FROM operations WHERE handle_id=? AND owner_scope=?',
            (row['handle_id'],row['owner_scope'])).fetchone()
        if operation is not None and operation['status']=='canceled':return True
        interrupts=getattr(self,'interrupt_service',None)
        return bool(interrupts is not None and interrupts._effective_state(connection,row['owner_scope'],row['handle_id']) in {'STOPPED','ABORTED'})

    def _foreground_demand_active(self, row, connection):
        policy = json.loads(row['configuration_json'])
        if policy.get('foreground_request') != row['handle_id']:
            return False
        active = connection.execute(
            "SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=? "
            "AND status IN ('accepted','queued','running','waiting')",
            (row['handle_id'], row['owner_scope'])).fetchone()
        return bool(active) and not self._referenced_root_stopped(row, connection)

    def preempt(self, *, owner_scope: str, group_id: str, archive_id: str,
                reason: str = "foreground_addressed") -> int:
        with self._schedule_lock:
            with self.store._write_lock, self.store.connect() as connection:
                rows = connection.execute(
                    "SELECT * FROM qq_background_perception_jobs WHERE owner_scope=? AND group_id=? "
                    "AND archive_id=? AND status IN ('QUEUED','RUNNING')",
                    (owner_scope, group_id, archive_id)).fetchall()
                rows = [row for row in rows if not self._foreground_demand_active(row, connection)]
                changed = 0
                for row in rows:
                    changed += connection.execute(
                        "UPDATE qq_background_perception_jobs SET status='QUEUED',error_json=?,updated_at=?,"
                        "started_at=NULL,completed_at=NULL WHERE job_id=? AND status IN ('QUEUED','RUNNING')",
                        (json.dumps({"reason": reason, "resume_required": True}), utc_now(), row['job_id'])).rowcount
            with self._lock:
                for row in rows:
                    if row["job_id"] in self._cancel:
                        self._cancel[row["job_id"]].set()
        return changed

    def recover(self) -> dict[str, int]:
        now = datetime.now(timezone.utc)
        requeued = expired = 0
        with self.store._write_lock, self.store.connect() as connection:
            rows = connection.execute(
                "SELECT job_id,expires_at,status FROM qq_background_perception_jobs "
                "WHERE status IN ('RUNNING','QUEUED','WAITING_BUDGET')").fetchall()
            for row in rows:
                if datetime.fromisoformat(row["expires_at"]).astimezone(timezone.utc) <= now:
                    connection.execute(
                        "UPDATE qq_background_perception_jobs SET status='EXPIRED',error_json=?,"
                        "updated_at=?,completed_at=? WHERE job_id=?",
                        (json.dumps({"code": "BACKGROUND_PERCEPTION_TTL_EXPIRED",
                                     "prior_status": row["status"]}),
                         now.isoformat(), now.isoformat(), row["job_id"]))
                    expired += 1
                elif row["status"] == "RUNNING":
                    connection.execute("UPDATE qq_background_perception_jobs SET status='QUEUED',updated_at=? "
                                       "WHERE job_id=?", (now.isoformat(), row["job_id"]))
                    requeued += 1
        return {"requeued": requeued, "expired": expired, "scheduled": self.schedule()}

    @staticmethod
    def _terms(value: str) -> set[str]:
        import re
        value = re.sub(r"\[(?:提及QQ:|回复消息:|media artifact:|CQ:)[^\]]*\]", " ", value)
        terms = {item.lower() for item in re.findall(r"[A-Za-z0-9_]{3,}", value)}
        for block in re.findall(r"[\u3400-\u9fff]{2,}", value):
            terms.update(block[index:index + 2] for index in range(max(1, len(block) - 1)))
        return terms

    @staticmethod
    def _recall_content(manifest: dict[str, Any]) -> str:
        # Search observed content, not shared bot/group ids or provider metadata.
        parts = [str(manifest.get("authored_text") if isinstance(manifest.get("authored_text"), str)
                     else manifest.get("text") or ""),
                 str((manifest.get("speaker") or {}).get("name") or "")]
        for item in (manifest.get("image_context") or {}).get("items") or []:
            parts.extend(str(item.get(key) or "") for key in ("ocr_text", "image_description"))
            parts.extend(str(value) for key in ("objects", "scenes") for value in item.get(key) or [])
        for key, fields in (("voice", ("text",)), ("files", ("name", "text")),
                            ("relays", ("text", "content"))):
            for item in manifest.get(key) or []:
                if isinstance(item, dict):
                    parts.extend(str(item.get(field) or "") for field in fields)
        quote = manifest.get("quote") or {}
        if isinstance(quote, dict):
            parts.extend(str(quote.get(key) or "") for key in ("text", "content"))
        # Search quoted content separately. Never relabel it as authored text
        # or infer the quoted speaker is a verified member of the current group.
        pending=[((manifest.get('source_bound_forward') or {}).get('forwarded_context') or [],0)]
        nodes=characters=0
        while pending and nodes<400 and characters<256000:
            forwards,depth=pending.pop()
            if depth>=4 or not isinstance(forwards,list):continue
            for forward in forwards:
                if nodes>=400 or characters>=256000:break
                if not isinstance(forward,dict):continue
                for item in forward.get('messages') or []:
                    if not isinstance(item,dict):continue
                    nodes+=1
                    text=item.get('content')
                    if isinstance(text,str):
                        text=text[:max(0,256000-characters)];characters+=len(text);parts.append(text)
                    pending.append((item.get('forwarded_context') or [],depth+1))
                    if nodes>=400 or characters>=256000:break
        return " ".join(parts)

    # Deictic references ("刚才那张图") name a medium, not a message id.  These
    # cues let recall rank candidates by what the speaker is pointing at.
    _MEDIA_CUES = {
        "image": ("图", "照片", "截图", "表情", "配图", "picture", "image"),
        "file": ("文件", "文档", "附件", "压缩包", "file", "document"),
        "record": ("语音", "录音", "voice", "audio"),
        "video": ("视频", "video"),
    }

    @classmethod
    def _query_media_cues(cls, query: str) -> set[str]:
        lowered = str(query).lower()
        return {kind for kind, markers in cls._MEDIA_CUES.items()
                if any(marker in lowered for marker in markers)}

    @staticmethod
    def _manifest_media_kinds(manifest: dict[str, Any]) -> set[str]:
        kinds = {str(item) for item in manifest.get("message_kinds") or []}
        if (manifest.get("image_context") or {}).get("items"):
            kinds.add("image")
        if manifest.get("files"):
            kinds.update(str(item.get("media_type") or "").split("/")[0] or "file"
                         for item in manifest["files"] if isinstance(item, dict))
            kinds.add("file")
        if manifest.get("voice"):
            kinds.add("record")
        return kinds

    def _readable_historical_image(self, job_id, image):
        """Original admission plus current artifact and actor authority, no rerun."""
        ref=image.get('source_ref')
        if not isinstance(ref,str) or not ref.startswith('artifact:'):raise ValueError('IMAGE_SOURCE_REF_INVALID')
        with self.store.connect() as connection:
            job=connection.execute('SELECT * FROM qq_background_perception_jobs WHERE job_id=?',(job_id,)).fetchone()
            if job is None or job['status']!='COMPLETED' or datetime.fromisoformat(job['expires_at'])<=datetime.now(timezone.utc):
                raise ValueError('IMAGE_SOURCE_JOB_INACTIVE')
            event=connection.execute("SELECT actor_id,payload_json FROM domain_events WHERE stream_id=? AND event_type='dream.perception_queued' ORDER BY stream_seq LIMIT 1",('dream-perception:'+job_id,)).fetchone()
            if event is None:raise ValueError('IMAGE_SOURCE_ADMISSION_MISSING')
            admission=json.loads(event['payload_json'])
            if any(admission.get(key)!=job[key] for key in ('endpoint_id','bot_identity','group_id','archive_id','message_key')) or ref not in admission.get('artifact_refs',[]):
                raise ValueError('IMAGE_SOURCE_ADMISSION_CHANGED')
            actor=connection.execute("SELECT * FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",(event['actor_id'],job['owner_scope'])).fetchone()
            if actor is None or not {'artifact.read','system.operator'}.intersection(json.loads(actor['capabilities_json'])):
                raise ValueError('IMAGE_SOURCE_READER_REVOKED')
        principal=Principal('image-history-read',actor['principal_id'],actor['principal_type'],actor['owner_scope'],tuple(json.loads(actor['capabilities_json'])),'',future(1))
        artifact,path=self.control.artifact(principal,ref[9:])
        hashes={value.get('sha256') for value in image.get('source_refs',[]) if isinstance(value,dict)
            and value.get('artifact_ref')==ref and value.get('evidence')=='source_image'}
        if image.get('source_refs') and hashes!={artifact['blob_hash']}:
            raise ValueError('IMAGE_OBSERVATION_SOURCE_HASH_CHANGED')
        captured=[value for value in admission.get('image_bindings',[]) if value.get('source_ref')==ref]
        if captured:
            if len(captured)!=1:raise ValueError('IMAGE_SOURCE_BINDING_AMBIGUOUS')
            bound=captured[0]
            if (artifact['version'],artifact['blob_hash'],artifact['size'],artifact['media_type'])!=(bound['version'],bound['content_hash'],bound['byte_count'],bound['media_type']):
                raise ValueError('IMAGE_SOURCE_REVISION_CHANGED')
        else:
            # Older immutable observations already retain the original image
            # hash. Do not manufacture a historical artifact version for them.
            if hashes!={artifact['blob_hash']}:raise ValueError('IMAGE_SOURCE_LEGACY_HASH_UNVERIFIED')
        if not str(artifact['media_type']).startswith('image/') or not path.is_file():raise ValueError('IMAGE_SOURCE_BYTES_UNAVAILABLE')
        with self.store.connect() as connection:
            current=connection.execute("SELECT capabilities_json FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",(actor['principal_id'],actor['owner_scope'])).fetchone()
            if current is None or not {'artifact.read','system.operator'}.intersection(json.loads(current[0])):
                raise ValueError('IMAGE_SOURCE_READER_REVOKED')

    def _history_withdrawal(self, owner_scope, manifest):
        binding=manifest.get('binding') or {}
        with self.store.connect() as connection:
            row=connection.execute('SELECT payload_json,watermark FROM qq_inbox WHERE owner_scope=? AND endpoint_id=? AND bot_identity=? AND message_key=? AND CAST(json_extract(payload_json,\'$.group_id\') AS TEXT)=?',
                (owner_scope,binding.get('endpoint_id'),binding.get('bot_identity'),binding.get('message_key'),binding.get('group_id'))).fetchone()
        if row is None:return None
        payload=json.loads(row['payload_json'])
        if payload.get('recalled') is not True:return None
        from .conversation_memory import ConversationMemoryAdapter
        return ConversationMemoryAdapter.revoked_source('qq-inbox:'+str(row['watermark']),'RECALLED','message_recalled',payload.get('recalled_at'))

    def recall(self, *, owner_scope: str, group_id: str, archive_id: str,
               reply_to: str | None = None, query: str = "",
               current_sender_qq: str | None = None, limit: int = 8, job_id: str | None = None) -> list[dict[str, Any]]:
        """Return silently-observed manifests as ranked candidates.

        A quoted message id is an exact binding.  Everything else is evidence
        the model may weigh: the ranking says which observation the speaker is
        most likely pointing at, never that a reply must use it.
        """
        now = datetime.now(timezone.utc).isoformat()
        with self.store.connect() as connection:
            if job_id:
                rows = connection.execute("SELECT job_id,manifest_json,created_at FROM qq_background_perception_manifests WHERE job_id=? AND owner_scope=? AND group_id=? AND archive_id=? AND message_key=? AND expires_at>?",
                    (job_id,owner_scope,group_id,archive_id,reply_to,now)).fetchall()
            elif reply_to:
                rows = connection.execute(
                    "SELECT job_id,manifest_json,created_at FROM qq_background_perception_manifests WHERE owner_scope=? "
                    "AND group_id=? AND archive_id=? AND message_key=? AND expires_at>? ORDER BY created_at DESC LIMIT ?",
                    (owner_scope, group_id, archive_id, reply_to, now, limit)).fetchall()
            else:
                rows = connection.execute(
                    "SELECT job_id,manifest_json,created_at FROM qq_background_perception_manifests WHERE owner_scope=? "
                    "AND group_id=? AND archive_id=? AND expires_at>? ORDER BY created_at DESC LIMIT ?",
                    (owner_scope, group_id, archive_id, now, limit)).fetchall()
        manifests = []
        for row in reversed(rows):
            manifest = json.loads(row["manifest_json"])
            if manifest.get('reference_sources') and not job_id:continue
            forward=manifest.get('source_bound_forward')
            if forward is not None:
                if not isinstance(forward,dict):continue
                from .historical_forward_evidence import _forward_source,_stored_forward
                with self.store.connect() as connection:
                    source=_forward_source(connection,owner_scope,forward.get('source_handle_id'))
                try:
                    binding=manifest.get('binding') or {}
                    valid=(source is not None
                        and str(source.get('archive_id'))==str(archive_id)
                        and str(forward.get('envelope',{}).get('group'))==str(group_id)
                        and manifest.get('watermark')==source['watermark']
                        and str((manifest.get('speaker') or {}).get('qq'))
                            ==str(forward['envelope'].get('sender_qq'))
                        and all(str(binding.get(key))==str(value) for key,value in (
                            ('owner_scope',owner_scope),('group_id',group_id),('archive_id',archive_id),
                            ('endpoint_id',source['endpoint_id']),('bot_identity',source['bot_identity']),
                            ('message_key',forward['envelope'].get('message_id')),('job_id',row['job_id'])))
                        and _stored_forward({'proof':forward,'source':source},
                            json.loads(source['payload_json']),owner_scope,source['handle_id'],now))
                except (ValueError,TypeError,KeyError,AttributeError):valid=False
                if not valid:continue
            withdrawal=self._history_withdrawal(owner_scope,manifest)
            if withdrawal:
                manifest['withdrawal']=withdrawal
                manifest['valid_for_action']=False
            from .local_speech_transcriber import recall_speech, authority
            manifest['voice'] = recall_speech(self.store, self.control, row['job_id'], manifest.get('voice') or [])
            visible_images = []
            for image in (manifest.get('image_context') or {}).get('items') or []:
                if image.get('video_source_ref'):
                    try:
                        bound, _ = authority(self.store, self.control, row['job_id'], image['video_source_ref'])
                        if bound != image.get('video_source_binding'):
                            continue
                        self.control.artifact(Principal('perception-read', 'perception-read', 'service',
                            owner_scope, ('artifact.read',), '', future(1)), image['source_ref'][9:])
                    except (DomainFault, ValueError, KeyError):
                        continue
                else:
                    try:self._readable_historical_image(row['job_id'],image)
                    except (DomainFault,ValueError,KeyError,TypeError,OSError):continue
                if withdrawal:
                    image['withdrawal']=withdrawal
                    image['valid_for_action']=False
                visible_images.append(image)
            if 'image_context' in manifest:
                manifest['image_context']['items'] = visible_images
            if any(isinstance(item, dict) and item.get('content_processing_requested')
                    for item in manifest.get('files') or []):
                from .background_artifact_readback import read_background_files
                manifest['files'] = read_background_files(self.store, self.control,
                    row['job_id'], manifest['files'], include_text=True)
            manifest.setdefault("created_at", row["created_at"])
            if not isinstance(manifest.get("authored_text"), str):
                with self.store.connect() as connection:
                    source = connection.execute(
                        "SELECT payload_json FROM qq_inbox WHERE endpoint_id=? AND bot_identity=? "
                        "AND owner_scope=? AND message_key=? "
                        "AND CAST(json_extract(payload_json,'$.group_id') AS TEXT)=?",
                        ((manifest.get("binding") or {}).get("endpoint_id"),
                         (manifest.get("binding") or {}).get("bot_identity"), owner_scope,
                         (manifest.get("binding") or {}).get("message_key"), group_id)).fetchone()
                if source is not None:
                    from .corpus_query import qq_corpus_query_text
                    source_payload = json.loads(source["payload_json"])
                    if isinstance(source_payload.get("message"), list):
                        manifest["authored_text"] = qq_corpus_query_text(source_payload, "")
            manifests.append(manifest)
        if reply_to:
            return manifests
        deictic = any(marker in query.lower() for marker in
                      ("刚才", "之前", "那个", "这张", "这段", "图", "文件", "语音", "表情", "引用"))
        terms = self._terms(query)
        cues = self._query_media_cues(query)
        selected: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
        for order, manifest in enumerate(manifests):
            term_match = bool(terms.intersection(self._terms(self._recall_content(manifest))))
            if not deictic and not term_match:
                continue
            kinds = self._manifest_media_kinds(manifest)
            media_cue_match = bool(cues and cues.intersection(kinds))
            same_speaker = bool(current_sender_qq) and str(
                (manifest.get("speaker") or {}).get("qq") or "") == str(current_sender_qq)
            if cues and not media_cue_match:
                # The speaker named a medium this observation does not contain.
                continue
            candidate = dict(manifest)
            candidate["recall_candidate"] = {
                "same_speaker": same_speaker,
                "media_cue_match": media_cue_match,
                "term_match": term_match,
                "interpretation": ("Ranked perception evidence, not an automatic binding: "
                                   "use it only when the current message clearly refers to it."),
            }
            selected.append(((int(media_cue_match), int(same_speaker), order), candidate))
        selected.sort(key=lambda item: item[0], reverse=True)
        return [candidate for _, candidate in selected]

    def cancel(self, *, owner_scope: str, job_id: str) -> dict[str, Any]:
        with self.store._write_lock, self.store.connect() as connection:
            row = connection.execute("SELECT * FROM qq_background_perception_jobs WHERE job_id=?",
                                     (job_id,)).fetchone()
            if (not row or not (scope_contains(owner_scope, row["owner_scope"])
                                or scope_contains(row["owner_scope"], owner_scope))):
                return {"job_id": job_id, "status": "NOT_FOUND"}
            if row["status"] not in {"QUEUED", "RUNNING", "WAITING_BUDGET"}:
                return {"job_id": job_id, "status": row["status"]}
            if row["status"] in {"QUEUED", "RUNNING", "WAITING_BUDGET"}:
                connection.execute("UPDATE qq_background_perception_jobs SET status='CANCELED',error_json=?,"
                                   "updated_at=?,completed_at=? WHERE job_id=?",
                                   (json.dumps({"reason": "operator_cancel"}), utc_now(), utc_now(), job_id))
        with self._lock:
            if job_id in self._cancel:
                self._cancel[job_id].set()
        return {"job_id": job_id, "status": "CANCELED"}

    def list(self, *, owner_scope: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            rows = connection.execute("SELECT job_id,owner_scope,status,priority,group_id,archive_id,message_key,"
                                      "expires_at,error_json,result_json,configuration_json,started_at,completed_at,created_at,updated_at FROM "
                                      "qq_background_perception_jobs ORDER BY created_at DESC LIMIT ?",
                                      (max(1, min(1000, limit * 4)),)).fetchall()
        result = []
        for row in rows:
            if not (scope_contains(owner_scope, row["owner_scope"])
                    or scope_contains(row["owner_scope"], owner_scope)):
                continue
            item = {key: row[key] for key in row.keys()}
            try:
                waiting = json.loads(row["error_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                waiting = {}
            try:
                result_payload = json.loads(row["result_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                result_payload = {}
            try:
                job_configuration = json.loads(row["configuration_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                job_configuration = {}
            latency_ms = None
            if row["started_at"] and row["completed_at"]:
                try:
                    latency_ms = max(0, int((datetime.fromisoformat(row["completed_at"])
                                             - datetime.fromisoformat(row["started_at"])).total_seconds() * 1000))
                except ValueError:
                    pass
            item.pop("result_json", None)
            item.pop("configuration_json", None)
            item.update({"budget_scope": waiting.get("budget_scope")
                         or "owner_scope+endpoint_id+archive_id",
                         "budget_mode": ("unlimited" if int(job_configuration.get("budget_per_hour", 0)) == 0
                                         else "limited"),
                         "waiting_reason": waiting.get("waiting_reason"),
                         "next_eligible_at": waiting.get("next_eligible_at"),
                         "backoff_state": ("waiting" if waiting.get("waiting_reason") else "none"),
                         "usage": result_payload.get("usage") or {"total_tokens": 0},
                         "latency_ms": latency_ms})
            result.append(item)
            if len(result) >= limit:
                break
        return result

    def request_stop(self) -> None:
        with self._lock:
            self._closed.set()
            for cancel in self._cancel.values():
                cancel.set()
        with self._timer_lock:
            for timer in self._wake_threads:
                timer.cancel()
            self._wake_timer = None

    def close(self, timeout: float = 2.0) -> None:
        self.request_stop()
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._lock:
                workers = [*self._threads.values(), *self._finishing_threads]
                scheduling = self._scheduling
            with self._timer_lock:
                workers += list(self._wake_threads)
            for worker in workers:
                if worker.ident is not None and worker is not threading.current_thread():
                    worker.join(max(0.0, min(.05, deadline - time.monotonic())))
            undrained = [worker.name for worker in workers if worker.is_alive()]
            if scheduling:
                undrained.append("background-perception-scheduling")
            if not undrained:
                return
            if time.monotonic() >= deadline:
                raise DomainFault(503, "BACKGROUND_PERCEPTION_DRAIN_TIMEOUT", "lifecycle",
                                  "Background perception workers are still running",
                                  details={"undrained": undrained})
            time.sleep(.01)

    def drain(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        stable_snapshot: tuple[int, int, int] | None = None
        stable_count = 0
        while time.monotonic() < deadline:
            with self._lock:
                threads = [thread for thread in self._threads.values() if thread.is_alive()]
            with self.store.connect() as connection:
                counts = {row["status"]: int(row["count"]) for row in connection.execute(
                    "SELECT status,COUNT(*) count FROM qq_background_perception_jobs "
                    "WHERE status IN ('QUEUED','RUNNING','WAITING_BUDGET') GROUP BY status")}
            queued, running, waiting = (counts.get("QUEUED", 0), counts.get("RUNNING", 0),
                                        counts.get("WAITING_BUDGET", 0))
            if not threads and self._closed.is_set():
                return
            if not threads and queued:
                # Close the _run finally gap: the finishing worker removes
                # itself before it schedules the next durable job.  A drain
                # observer must drive that queued work instead of declaring
                # idle from the transiently empty thread registry.
                self.schedule()
                stable_snapshot, stable_count = None, 0
                time.sleep(.01)
                continue
            if not threads and running:
                stable_snapshot, stable_count = None, 0
                time.sleep(.01)
                continue
            if not threads:
                snapshot = (queued, running, waiting)
                if snapshot == stable_snapshot:
                    stable_count += 1
                else:
                    stable_snapshot, stable_count = snapshot, 1
                # WAITING_BUDGET is an explicit durable idle state with its
                # own timer.  Require two stable reads so a concurrent worker
                # cannot enqueue between the empty-thread observation and
                # drain returning.
                if stable_count >= 2:
                    return
                time.sleep(.01)
                continue
            stable_snapshot, stable_count = None, 0
            for thread in threads:
                thread.join(min(.05, max(0.0, deadline - time.monotonic())))
