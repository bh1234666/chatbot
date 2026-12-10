"""Re-admit current, owner-readable history omitted solely for the prefill target."""
from collections import Counter
from contextvars import ContextVar
from contextlib import closing
import json
from contextlib import contextmanager
from threading import Lock
from hashlib import sha256
from secrets import token_hex

baseline_only=ContextVar('provider_baseline_only',default=False)
_pending={}
_lock=Lock()

@contextmanager
def dispatch_ticket(call,rows,request,expected,canceled):
    """Live attestations exist only for the lifetime of one local HTTP attempt."""
    token=token_hex(24)
    proof=(expected,sha256(request.data).hexdigest(),lambda:not canceled.is_set() and call.current(rows))
    with _lock:_pending[token]=proof
    request.add_header('X-009-Live-Dispatch',token)
    try:yield
    finally:
        with _lock:_pending.pop(token,None)

def confirm_dispatch(token,expected,digest):
    with _lock:proof=_pending.get(token)
    if proof is None or proof[:2]!=(expected,digest):return False
    try:return proof[2]() is True
    except Exception:return False

from .provider_prefix_match import _block,PrefixMatcher
from src.application.context_sources import source_from_message
from src.application.context_wire_projection import project_message

active=ContextVar('provider_history_fill',default=None)

def attributed(message):
    src=source_from_message(message)
    if (src.kind!='conversation_history' or src.required or src.source_type!='untrusted_data'
            or message.get('role')!='user' or not isinstance(message.get('content'),str)):
        return False
    try:
        h,body=message['content'].split('\n',1)
        header=json.loads(h)['qq_message']
        return bool(body and header['group_id'] and header['message_id'] and header['sender_qq'])
    except (KeyError,ValueError,TypeError):
        return False

def web_row(message):
    src=source_from_message(message)
    role=message.get('role')
    if (set(message) != {'role','content','_context_source'} or role not in ('user','assistant')
            or src.kind!='conversation_history' or src.required
            or src.native_role!=role or src.source_type!='untrusted_data'
            or not isinstance(message.get('content'),str)
            or not src.source_ref.startswith('operation:') or not src.source_ref.endswith(':history:'+role)):
        return None
    origin=src.attribution.get('input_origin')
    if origin not in ('user','owner','self','handoff'):return None
    return src.source_ref,role,origin,message['content']

def web_pair(left,right):
    a,b=web_row(left),web_row(right)
    return bool(a and b and a[1]=='user' and b[1]=='assistant'
        and a[2]==b[2] and a[0].rsplit(':',1)[0]==b[0].rsplit(':',1)[0])

class Call:
    def __init__(self,owner,audit,matcher,endpoint,model,tools,options,bound):
        self.store,self.actor,self.handle=owner.reader.store,owner.principal,owner.handle_id
        self.conv=audit['conversation_id']; self.bound=bound; self.matcher=matcher
        self.web=audit.get('channel')=='web-local-agent'
        self.scope=self.identity()
        self.context=audit
        self.paths={};self.sent_rows={};self.used=set()
        if self.scope is None:return
        if self.web:
            archive=self.scope
            if audit.get('account_id')!=archive:return self._unbound()
            self.context={**audit,'archive_id':archive}
        else:
            self._qq_context(audit)
        if self.scope is None:return
        self.key=matcher.scope_key(endpoint,model,tools,options,self.context)
        self.binding,self.paths=matcher.paths(self.key)

    def _unbound(self):
        self.scope=None

    def _qq_context(self,audit):
        group,archive=self.scope
        if any(audit.get(k) not in (None,v) for k,v in [('group_id',group),('archive_id',archive)]):
            self.scope=None;return
        self.context={**audit,'group_id':group,'archive_id':archive,'account_id':self.actor.principal_id}

    def identity(self):
        with closing(self.store.connect()) as db:
            db.execute('begin')
            if self.web:
                tables=('local_workspace_selection','local_workspace_identities','local_conversation_accounts')
                if db.execute("select count(*) from sqlite_master where type='table' and name in (?,?,?)",tables).fetchone()[0]!=3:return None
                row=db.execute("""select i.identity_id from operations o
                    join local_conversation_accounts a on a.owner_scope=o.owner_scope and a.conversation_id=o.conversation_id
                    join local_workspace_selection s on s.owner_scope=a.owner_scope and s.identity_id=a.identity_id
                    join local_workspace_identities i on i.identity_id=s.identity_id and i.owner_scope=s.owner_scope
                    join conversations c on c.conversation_id=o.conversation_id and c.owner_scope=o.owner_scope
                    where o.handle_id=? and o.owner_scope=? and o.conversation_id=? and s.principal_id=?
                    and i.status='ACTIVE' and c.status='OPEN' and json_extract(c.data_json,'$.channel_binding')='web-local-agent'
                    and o.kind in ('chat','agent_runtime_task')""",
                    (self.handle,self.actor.owner_scope,self.conv,self.actor.principal_id)).fetchone()
                return row[0] if row else None
            scope=self.store._conversation_history_scope(db,self.actor,self.conv,self.handle,require_qq=True)
            if scope.get('status')!='bounded' or not scope.get('group'):return None
            rows=db.execute("""select a.archive_id from qq_conversations c join qq_archives a
                on c.conversation_key='group:'||?||':archive:'||a.archive_id
                where c.owner_scope=? and c.conversation_id=? and c.endpoint_id=? and c.bot_identity=?
                and a.status='ACTIVE'""",(scope['group'],self.actor.owner_scope,self.conv,scope['endpoint_id'],scope['bot_identity'])).fetchall()
            if len(rows)!=1:return None
            return scope['group'],rows[0][0]

    def live(self):
        if self.scope is None or self.scope!=self.identity():return Counter()
        if self.web:
            raw=self.store.conversation_history(self.actor,self.conv,self.handle,limit=1024,byte_budget=self.bound,bind_web_history=True)
            rows=Counter()
            for a,b in zip(raw,raw[1:]):
                if web_pair(a,b):rows.update([web_row(a),web_row(b)])
            return rows if self.identity()==self.scope else Counter()
        rows=self.store.conversation_history(self.actor,self.conv,self.handle,limit=1024,
            byte_budget=self.bound,require_qq=True)
        return Counter(m['content'] for m in rows if m.get('role')=='user')

    def filter_sources(self,messages):
        if self.web:
            # The ordinary reader owns the admitted history. Only complete, freshly
            # authenticated pairs can be restored from an optional budget omission.
            return messages
        if not any(attributed(m) for m in messages):return messages
        visible=self.live(); result=[]
        for m in messages:
            if attributed(m):
                if visible[m['content']]<=0:continue
                visible[m['content']]-=1
            result.append(m)
        return result

    def current(self,rows):
        binding,paths=self.matcher.paths(self.key)
        if binding is not self.binding or not self.used.intersection(paths):return False
        return not (Counter(rows)-self.live())

    def choose(self,units,gaps,selected,project,trial,estimate,cap):
        if not self.paths:return ()
        eligible=({i for i in gaps if len(units[i])==2 and web_pair(*units[i])} if self.web else
            {i for i in gaps if len(units[i])==1 and attributed(units[i][0])})
        recent=self.matcher.recent(self.key,self.binding)
        if recent is None:return ()
        eligible={i for i in eligible if all(self.matcher.source_digest(web_row(m) if self.web else m['content'])
            not in recent for m in units[i])}
        cap=min(cap,self.output_preserving_cap)
        if not eligible:return ()
        # Walk each witnessed path in original order, skipping only optional omissions.
        # No text is read from the witness and no current unit is displaced.
        parts=[tuple(_block(m) for m in project(u)) for u in units]
        shared=PrefixMatcher._shared
        base=tuple(map(_block,trial(selected)))
        best=(max(shared(p,base)[1] for p in self.paths),0)
        choices={}
        for path in self.paths:
            pos=0;wanted=[]
            for i,chunk in enumerate(parts):
                if i not in eligible and i not in selected:continue
                if path[pos:pos+len(chunk)]!=chunk:
                    if i in selected:break
                    continue
                pos+=len(chunk)
                if i in eligible:
                    if sum(len(units[n]) for n in wanted)+len(chunk)>8:break
                    wanted.append(i)
                elif wanted:
                    # Stop at a previously admitted block. A longer prefix made
                    # exclusively of added bytes cannot pay for those bytes.
                    choices.setdefault(tuple(wanted),set()).add(path)
        # A matching prefix can be shorter than the full proposal after the omission notice
        # is inserted; rank by actual full wire bytes, then check the request estimator.
        winner=();witness=None
        for wanted,paths in sorted(choices.items(),key=lambda item:-len(item[0]))[:32]:
            w=trial(selected.union(wanted));blocks=tuple(map(_block,w))
            score,path=max(((shared(p,blocks)[1],p) for p in paths),key=lambda v:v[0])
            added=sum(size+1 for i in wanted for _,_,size in parts[i])
            rank=(score-added,-len(wanted))
            if rank<=best or estimate(w).estimated_input_tokens>cap:continue
            best,winner,witness=rank,wanted,path
        if winner:
            self.used.add(witness)
            rows=[web_row(m) if self.web else m['content'] for i in winner for m in units[i]]
            if not self.current(rows):return ()
            for i in winner:
                for block,m in zip(parts[i],units[i]):
                    key=(block,web_row(m)[0]) if self.web else block
                    self.sent_rows[key]=web_row(m) if self.web else m['content']
        return winner

    def outbound(self,messages):
        found=[]
        for m in messages:
            if self.web and not hasattr(m,'source'):continue
            key=(_block(m),m.source.source_ref) if self.web else _block(m)
            if key in self.sent_rows:found.append(self.sent_rows[key])
        return found
