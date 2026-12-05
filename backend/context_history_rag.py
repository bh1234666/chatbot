"""Task-scoped context recall on the original Artifact and RAG owners.

Archive content is untrusted historical material, never an auto-committed Memory
or an invented trusted tool fact. Vectors, jobs, generations and citations stay
inside the existing retrieval tables and semantic provider contracts.
"""
from __future__ import annotations
import hashlib,json,threading,time,uuid,sqlite3
from pathlib import Path
from .domain import DomainFault,Principal

class ContextHistoryRAGBridge:
    DOMAIN='tool_log'
    KINDS=('context-history:','context-prefix-plan:')
    def __init__(self,store,control,retrieval,query_adapter,*,auto_start=True):
        self.store,self.control,self.retrieval,self.query_adapter=store,control,retrieval,query_adapter
        self.auto_start=auto_start;self._lock=threading.Lock();self._wake=threading.Event();self._thread=None
        with store.connect() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS context_history_rag_bindings(owner_scope TEXT NOT NULL,handle_id TEXT NOT NULL,source_ref TEXT NOT NULL,sha256 TEXT NOT NULL,text TEXT NOT NULL,artifact_id TEXT,source_id TEXT,status TEXT NOT NULL,last_error TEXT,created_at REAL NOT NULL,last_used_at REAL NOT NULL,next_retry_at REAL NOT NULL DEFAULT 0,PRIMARY KEY(owner_scope,handle_id,source_ref))''')
        with store.connect() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS context_history_rag_searches(owner_scope TEXT NOT NULL,handle_id TEXT NOT NULL,search_id TEXT NOT NULL,query TEXT NOT NULL,source_ids_json TEXT NOT NULL,result_limit INTEGER NOT NULL,created_at REAL NOT NULL,PRIMARY KEY(owner_scope,handle_id,search_id))''')
    def _original_actor(self,c,scope,handle):
        checkpoint=c.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=?',(handle,)).fetchone()
        if checkpoint:
            p=json.loads(checkpoint[0]).get('principal') or {}
            if p.get('owner_scope')!=scope or not p.get('principal_id'):
                raise DomainFault(403,'CONTEXT_HISTORY_WRITE_DENIED','authorization','Original task principal binding is unavailable')
            return p['principal_id'],set(p.get('capabilities') or ())
        event=c.execute("SELECT actor_id FROM domain_events WHERE correlation_id=? AND event_type IN ('inbound.received','chain.created') ORDER BY rowid LIMIT 1",(handle,)).fetchone()
        if event is None:raise DomainFault(403,'CONTEXT_HISTORY_WRITE_DENIED','authorization','Original task actor evidence is unavailable')
        return event[0],None
    def _actor(self,scope,handle):
        needed={'retrieval.write','retrieval.domain.select','retrieval.domain:'+self.DOMAIN}
        with self.store.connect() as c:
            if c.execute('SELECT 1 FROM operations WHERE owner_scope=? AND handle_id=?',(scope,handle)).fetchone() is None:
                raise DomainFault(404,'CONTEXT_HISTORY_NOT_FOUND','not_found','Context archive is outside this task')
            actor_id,ceiling=self._original_actor(c,scope,handle)
            row=c.execute("SELECT * FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",(actor_id,scope)).fetchone()
        if row:
            caps=set(json.loads(row['capabilities_json']))
            if ceiling is not None:caps.intersection_update(ceiling)
            if needed<=caps:return Principal('',row['principal_id'],row['principal_type'],scope,tuple(sorted(caps)),'','9999-12-31T23:59:59Z')
        raise DomainFault(403,'CONTEXT_HISTORY_WRITE_DENIED','authorization','Original task principal cannot index historical context')
    @staticmethod
    def public_text(text):
        # Private owner metadata can select/pin evidence but is never model text.
        # The archive reference may identify private original bytes; the RAG
        # content hash identifies this independent public projection only.
        try: value=json.loads(text)
        except (TypeError,ValueError): return text
        def public(v):
            if isinstance(v,dict):return {k:public(x) for k,x in v.items() if not str(k).startswith('_')}
            if isinstance(v,list):return [public(x) for x in v]
            return v
        return json.dumps(public(value),ensure_ascii=False,separators=(',',':'))
    def archive(self,owner_scope,handle_id,source_ref,text):
        if not isinstance(source_ref,str) or not source_ref.startswith(self.KINDS) or not isinstance(text,str):raise ValueError('invalid context archive')
        self._actor(owner_scope,handle_id)
        text=self.public_text(text)
        sha=hashlib.sha256(text.encode()).hexdigest();now=time.time()
        with self.store.connect() as c:
            old=c.execute('SELECT sha256 FROM context_history_rag_bindings WHERE owner_scope=? AND handle_id=? AND source_ref=?',(owner_scope,handle_id,source_ref)).fetchone()
            if old and old[0]!=sha:raise ValueError('immutable context archive changed')
            c.execute('INSERT OR IGNORE INTO context_history_rag_bindings VALUES(?,?,?,?,?,NULL,NULL,\'PENDING\',NULL,?,?,0)',(owner_scope,handle_id,source_ref,sha,text,now,now))
        if self.auto_start:self.start()
        self._wake.set()
        return {'source_ref':source_ref,'source_sha256':sha,'index_state':'queued'}
    index_archive=archive
    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():return
            self._thread=threading.Thread(target=self._run,name='context-history-rag',daemon=True);self._thread.start()
    def backfill_selected(self,root,*,max_sources=24,max_bytes=2*1024*1024):
        """Bounded cold-only catch-up; never scrape live full checkpoints."""
        root=Path(root);used=0;queued=0
        with self.store.connect() as c:
            tasks=c.execute("SELECT owner_scope,handle_id FROM operations WHERE status='running' ORDER BY created_at DESC LIMIT 4").fetchall()
        for name,query,prefix in [
            ('context-history.sqlite','SELECT a.archive_sha256,a.batch_json FROM context_history_archives a JOIN context_history_selections s USING(owner_scope,handle_id,archive_sha256) WHERE a.owner_scope=? AND a.handle_id=? LIMIT ?', 'context-history:'),
            ('context-prefix-plan.sqlite','SELECT unit_sha256,unit_json FROM context_prefix_decisions WHERE owner_scope=? AND handle_id=? LIMIT ?', 'context-prefix-plan:')]:
            path=root/'data'/name
            if not path.is_file() or path.is_symlink():continue
            c=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
            try:
                for task in tasks:
                    for digest,text in c.execute(query.replace(' LIMIT ?',''),tuple(task)):
                        if queued>=max_sources:return {'queued':queued,'source_bytes':used,'bounded':True}
                        with self.store.connect() as main:
                            known=main.execute('SELECT 1 FROM context_history_rag_bindings WHERE owner_scope=? AND handle_id=? AND source_ref=?',(*task,prefix+digest)).fetchone()
                        if known:continue
                        if used+len(text.encode())>max_bytes:continue
                        self.archive(task['owner_scope'],task['handle_id'],prefix+digest,text)
                        used+=len(text.encode());queued+=1
            finally:c.close()
        return {'queued':queued,'source_bytes':used,'bounded':False}
    def _run(self):
        next_backfill=0
        while True:
            try:
                if time.monotonic()>=next_backfill:
                    next_backfill=time.monotonic()+300
                    self.backfill_selected(Path(self.store.data_dir).parent)
                if not self.drain_one():self._wake.wait(30);self._wake.clear()
            except Exception:self._wake.wait(30);self._wake.clear()
    def drain_one(self):
        with self.store.connect() as c:
            r=c.execute("SELECT * FROM context_history_rag_bindings WHERE status='PENDING' AND next_retry_at<=? ORDER BY created_at LIMIT 1",(time.time(),)).fetchone()
        if r is None:return False
        key=(r['owner_scope'],r['handle_id'],r['source_ref'])
        try:
            actor=self._actor(r['owner_scope'],r['handle_id'])
            artifact_id=r['artifact_id']
            if not artifact_id:
                artifact=self.control.put_artifact(actor,r['text'].encode(),'context-history-'+r['sha256']+'.txt','text/plain',producer='context-history-rag',transform='historical-context:'+r['sha256'])
                artifact_id=artifact['artifact_ref'].split(':',1)[1]
                with self.store.connect() as c:c.execute('UPDATE context_history_rag_bindings SET artifact_id=? WHERE owner_scope=? AND handle_id=? AND source_ref=?',(artifact_id,*key))
            source_id=r['source_id']
            if not source_id:
                source=self.retrieval.register_source(actor,{'request_id':'context-history-'+hashlib.sha256(('|'.join(key)).encode()).hexdigest(),'source_kind':'knowledge_artifact','source_ref':artifact_id,'source_version':1,'domain_id':self.DOMAIN,'content_hash':r['sha256'],'byte_count':len(r['text'].encode()),'mime':'text/plain','estimated_tokens':max(1,len(r['text'].encode())//3),'pages':0,'estimated_chunks':max(1,len(r['text'])//1000),'expected_version':0})
                source_id=source['resource_id']
                with self.store.connect() as c:c.execute('UPDATE context_history_rag_bindings SET source_id=? WHERE owner_scope=? AND handle_id=? AND source_ref=?',(source_id,*key))
            with self.store.connect() as c:
                ready=c.execute("SELECT 1 FROM retrieval_sources WHERE owner_scope=? AND source_id=? AND status='active'",(r['owner_scope'],source_id)).fetchone()
                job=c.execute("SELECT * FROM retrieval_jobs WHERE owner_scope=? AND source_id=? ORDER BY created_at DESC LIMIT 1",(r['owner_scope'],source_id)).fetchone()
            if not ready:
                if job is None:raise RuntimeError('original RAG job binding is absent')
                if job['status']=='failed':
                    job_id=self._admit_parser_upgrade(actor,source_id,job)
                elif job['status']=='queued':job_id=job['job_id']
                else:raise RuntimeError('original RAG maintenance requires explicit retry or reconciliation')
                self.retrieval.run_local_job(actor,job_id)
            with self.store.connect() as c:c.execute("UPDATE context_history_rag_bindings SET status='READY',last_error=NULL WHERE owner_scope=? AND handle_id=? AND source_ref=?",key)
        except Exception as e:
            with self.store.connect() as c:c.execute('UPDATE context_history_rag_bindings SET last_error=?,next_retry_at=? WHERE owner_scope=? AND handle_id=? AND source_ref=?',(type(e).__name__,time.time()+60,*key))
            raise
        return True
    def _admit_parser_upgrade(self,actor,source_id,job):
        """New source maintenance through the original owner; old failure stays.

        Only legacy one-block pure CPU embedding failures of our own immutable
        artifacts qualify. Never retry vector/FTS/unknown external side effects.
        The fixed parser produces bounded full-coverage blocks before provider IO.
        """
        cp=json.loads(job['checkpoint_json'] or '{}');identity=cp.get('_job_identity') or {}
        intents=cp.get('provider_effect_intents') or []
        if (str(identity.get('operation_id','')).startswith('context-history-parser-v2-')
                or cp.get('chunk_progress')!=1 or cp.get('embedding_batch')!=0
                or cp.get('vector_receipt') or cp.get('verification_progress')
                or cp.get('provider_receipts') or len(intents)!=1 or intents[0][0]!='embedding'):
            raise RuntimeError('original failed RAG job needs explicit reconciliation')
        observed=self.retrieval.maintenance_service.probe_embedding()
        if observed.get('semantic') is not True or observed.get('model_id')!='BAAI/bge-m3' or observed.get('state')!='ready':
            raise RuntimeError('managed original CPU semantic provider is unavailable')
        from src.adapters.sqlite.rag_maintenance_dependencies import SQLiteRetrievalMaintenanceTransaction
        from src.application.retrieval.commands import MutationContext,SourceMaintenanceCommand
        from src.domain.retrieval import Principal as RetrievalPrincipal,OwnerScope
        with self.store.connect() as c:
            source=SQLiteRetrievalMaintenanceTransaction(c,self.store.deployment_id).source(source_id)
            producer=c.execute("SELECT 1 FROM artifacts a JOIN artifact_metadata m ON a.artifact_id=m.artifact_id WHERE a.artifact_id=? AND a.owner_scope=? AND a.status='COMMITTED' AND m.producer='context-history-rag'",(source.source_ref,actor.owner_scope)).fetchone() if source else None
        if source is None or producer is None or str(getattr(source.kind,'value',source.kind))!='knowledge_artifact':
            raise RuntimeError('legacy failure has no original context artifact authority')
        typed=RetrievalPrincipal(actor.principal_id,self.store.deployment_id,OwnerScope(actor.owner_scope),frozenset(actor.capabilities),frozenset({self.DOMAIN}))
        key='context-history-parser-v2-'+job['job_id']
        admitted=self.retrieval.maintenance_service.admit_source_maintenance(SourceMaintenanceCommand(
            MutationContext(typed,key,key,source.source_id,source.guard),source.source_id,source.kind,
            source.source_version,source.visible_watermark,source.content_hash,'incremental'))
        return admitted.resource_id
    def _source_rows(self,principal,handle_id):
        if not {'retrieval.domain_query','retrieval.domain:'+self.DOMAIN}<=set(principal.capabilities):
            raise DomainFault(403,'CONTEXT_HISTORY_READ_DENIED','authorization','Context history retrieval permission is unavailable')
        with self.store.connect() as c:
            registered=c.execute("SELECT principal_type,capabilities_json FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",(principal.principal_id,principal.owner_scope)).fetchone()
            if registered is None or registered['principal_type']!=principal.principal_type or not {'retrieval.domain_query','retrieval.domain:'+self.DOMAIN}<=set(json.loads(registered['capabilities_json'])):
                raise DomainFault(403,'CONTEXT_HISTORY_READ_DENIED','authorization','Current source authority was revoked')
            if c.execute('SELECT 1 FROM operations WHERE owner_scope=? AND handle_id=?',(principal.owner_scope,handle_id)).fetchone() is None:
                raise DomainFault(404,'CONTEXT_HISTORY_NOT_FOUND','not_found','Context archive is outside this task')
            original_id,ceiling=self._original_actor(c,principal.owner_scope,handle_id)
            if original_id!=principal.principal_id:
                raise DomainFault(403,'CONTEXT_HISTORY_READ_DENIED','authorization','Context archive is bound to the original task principal')
            return c.execute("SELECT owner_scope,handle_id,source_ref,sha256,artifact_id,source_id,status,created_at FROM context_history_rag_bindings WHERE owner_scope=? AND handle_id=?",(principal.owner_scope,handle_id)).fetchall()
    def known_source_refs(self,principal,handle_id):
        # Validate original task/registered authority, then return only references.
        return {r['source_ref'] for r in self._source_rows(principal,handle_id)}
    def search(self,principal,handle_id,query,limit=6):
        rows=self._source_rows(principal,handle_id)
        ready=[r for r in rows if r['status']=='READY' and r['source_id']]
        if not ready:return {'source_kind':'context_history_archive','matching':'semantic_vector','state':'index_pending' if rows else 'empty','items':[],'historical_data':True,'factual_authority':False}
        search_id=uuid.uuid4().hex
        ids=list(dict.fromkeys(r['source_id'] for r in sorted(ready,key=lambda r:r['created_at'],reverse=True)))
        with self.store.connect() as c:
            c.execute('INSERT INTO context_history_rag_searches VALUES(?,?,?,?,?,?,?)',(principal.owner_scope,handle_id,search_id,query,json.dumps(ids),max(1,min(12,limit)),time.time()))
        return self.search_page(principal,handle_id,'context-history-search:'+search_id,0)
    def search_page(self,principal,handle_id,source_ref,offset=0):
        # Persist the authorized task's finite source snapshot; existing source
        # paging arguments carry a cursor without changing any tool schema.
        rows=self._source_rows(principal,handle_id)
        with self.store.connect() as c:
            search=c.execute('SELECT * FROM context_history_rag_searches WHERE owner_scope=? AND handle_id=? AND search_id=?',(principal.owner_scope,handle_id,source_ref.removeprefix('context-history-search:'))).fetchone()
        if search is None:raise DomainFault(404,'CONTEXT_HISTORY_NOT_FOUND','not_found','Context search cursor is outside this task')
        ids=json.loads(search['source_ids_json'])
        if type(offset)is not int or offset<0 or offset>=len(ids) or offset%100:
            raise DomainFault(422,'MEMORY_QUERY_INVALID','validation','Invalid context search cursor')
        page_ids=ids[offset:offset+100];key='context-recall-'+uuid.uuid4().hex
        body={'request_id':key,'query_text':search['query'],'query_intent':'semantic','domains':[self.DOMAIN],'top_k':search['result_limit'],'per_domain_limit':100,'metadata_filter':{'operation_id':None,'event_type':None,'correlation_id':None,'tool_id':None,'source_ids':page_ids,'source_kinds':['knowledge_artifact']},'tree_selector':{'root_node_id':None,'parent_node_id':None,'max_depth':0,'include_ancestors':False,'include_children':False},'generation_policy':'active_ready','exact_generations':[],'retrieval_mode':'vector','allow_degraded_full_text':False,'minimum_score':0.5,'context_budget_tokens':5000,'deadline_ms':10000}
        response=self.query_adapter.handle(principal_id=principal.principal_id,owner_scope=principal.owner_scope,headers={'X-Contract-Version':'1.0','X-CSRF-Token':principal.csrf_token or 'context-history-recall','Idempotency-Key':key},body=body)
        allowed={r['source_id']:r for r in self._source_rows(principal,handle_id) if r['status']=='READY' and r['source_id'] in page_ids}
        items=[];seen=set()
        for hit in response['data']['hits']:
            r=allowed.get(hit['source_id'])
            if r is None:raise DomainFault(403,'CONTEXT_HISTORY_READ_DENIED','authorization','RAG hit escaped task archive source selection')
            if hit['source_hash']!=r['sha256']:raise DomainFault(409,'CONTEXT_HISTORY_SOURCE_CHANGED','concurrency','Historical source hash changed')
            if r['source_ref'] in seen:continue
            seen.add(r['source_ref']);preview=str(hit.get('redacted_preview') or '')[:1500]
            items.append({'source_ref':r['source_ref'],'source_sha256':r['sha256'],'text':preview,'score':hit.get('vector_score'),'historical_data':True,'factual_authority':False,'next_call':{'tool_id':'memory.retrieve','arguments':{'source_ref':r['source_ref'],'part':'memory','offset':0,'max_chars':6000}}})
        end=min(len(ids),offset+100);more=end<len(ids)
        next_call={'tool_id':'memory.retrieve','arguments':{'source_ref':source_ref,'part':'memory','offset':end,'max_chars':6000}} if more else None
        return {'source_kind':'context_history_archive','matching':'semantic_vector','state':'partial' if more else 'ready','items':items,'source_offset':offset,'searched_sources':len(page_ids),'total_ready_sources':len(ids),'has_more':more,'next_call':next_call,'coverage_note':'This page only; zero hits do not mean older archive pages are empty.' if more else 'Last page of this finite task archive search snapshot.','historical_data':True,'factual_authority':False}
    def read(self,principal,handle_id,source_ref,offset=0,max_chars=1500):
        rows=self._source_rows(principal,handle_id);r=next((r for r in rows if r['source_ref']==source_ref),None)
        if r is None:raise DomainFault(404,'CONTEXT_HISTORY_NOT_FOUND','not_found','Context archive is outside this task')
        if type(offset)is not int or offset<0 or type(max_chars)is not int or not 1<=max_chars<=6000:raise DomainFault(422,'MEMORY_QUERY_INVALID','validation','Invalid archive page')
        with self.store.connect() as c:
            text=c.execute('SELECT text FROM context_history_rag_bindings WHERE owner_scope=? AND handle_id=? AND source_ref=?',(principal.owner_scope,handle_id,source_ref)).fetchone()[0]
        if offset>len(text):raise DomainFault(422,'MEMORY_QUERY_INVALID','validation','Invalid archive page')
        end=min(len(text),offset+max_chars)
        with self.store.connect() as c:c.execute('UPDATE context_history_rag_bindings SET last_used_at=? WHERE owner_scope=? AND handle_id=? AND source_ref=?',(time.time(),principal.owner_scope,handle_id,source_ref))
        return {'source_kind':'context_history_archive_source','source_ref':source_ref,'source_sha256':r['sha256'],'part':'memory','text':text[offset:end],'offset':offset,'total_chars':len(text),'text_truncated':end<len(text),'historical_data':True,'factual_authority':False,'next_call':{'tool_id':'memory.retrieve','arguments':{'source_ref':source_ref,'part':'memory','offset':end,'max_chars':max_chars}} if end<len(text) else None}
    def assert_current(self,principal,handle_id,content):
        items=content.get('items',[]) if content.get('source_kind')=='context_history_archive' else [content]
        for item in items:
            current=self.read(principal,handle_id,item['source_ref'],0,1)
            if current['source_sha256']!=item.get('source_sha256'):raise DomainFault(409,'MEMORY_SOURCE_REVOKED','concurrency','Historical context source changed')
