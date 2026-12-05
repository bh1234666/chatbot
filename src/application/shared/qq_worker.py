"""One QQ effect owner with explicit-supervision and native-conversation policy adapters."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib, json, math, time, urllib.parse, urllib.request, uuid
from typing import Any, Mapping, Protocol
from .qq_delivery import QQDeliveryError

def _now(): return datetime.now(timezone.utc).isoformat().replace("+00:00","Z")
def _hash(value):
    raw=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()

@dataclass(frozen=True,slots=True)
class SupervisedProviderCommand:
    claim_id:str; operation:str; endpoint_id:str; endpoint_version:int
    delivery_id:str; part_id:str; attempt_id:str; attempt_no:int; business_key:str
    provider_action:str; recipient_kind:str; recipient_ref:str
    protected_payload:Mapping[str,Any]; request_hash:str; fencing_token:int

def _command_binding(c):
    return _hash([c.operation,c.endpoint_id,c.endpoint_version,c.delivery_id,c.part_id,
        c.attempt_id,c.attempt_no,c.business_key,c.provider_action,c.recipient_kind,
        c.recipient_ref,c.protected_payload,c.request_hash,c.fencing_token])

class QQProviderPort(Protocol):
    def dispatch_part(self,command:SupervisedProviderCommand)->Mapping[str,Any]: ...
    def query_receipt(self,command:SupervisedProviderCommand)->Mapping[str,Any]: ...

def qq_provider_authorized(principal:Any,operation:str)->bool:
    if operation=="dispatch": return "risk.external_write.qq" in tuple(principal.capabilities)
    if operation=="query_receipt": return bool(principal.is_operator)
    return False

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl): return None

class SupervisedOneBotProvider:
    """Real adapter reachable only from a consumed explicit supervised claim."""
    automatic_real_provider_calls=0
    def __init__(self,control,principal,opener_factory=None):
        self.control,self.principal=control,principal
        self._opener_factory=opener_factory or urllib.request.build_opener
    def dispatch_part(self,c):
        payload=dict(c.protected_payload); kind=payload.get("kind")
        recipient_key="group_id" if c.recipient_kind=="group" else "user_id"
        recipient={recipient_key:c.recipient_ref}
        if kind=="message":
            if c.recipient_kind != "group" or set(payload) != {"kind", "parts"}:
                raise QQDeliveryError("POLICY_DENIED","protected combined message is invalid")
            parts=payload.get("parts")
            if (type(parts) is not list or len(parts)<2
                    or {part.get("kind") for part in parts if type(part) is dict}!={"text","image"}
                    or any(type(part) is not dict or part.get("kind") not in {"text","image"} for part in parts)):
                raise QQDeliveryError("POLICY_DENIED","protected combined message parts are invalid")
            text_parts=[part for part in parts if part["kind"]=="text"]
            addressing={(json.dumps(part.get("mentions",[]),separators=(",",":")),part.get("reply_to"))
                        for part in text_parts}
            if len(addressing)!=1:
                raise QQDeliveryError("POLICY_DENIED","protected combined addressing is inconsistent")
            mentions=text_parts[0].get("mentions",[]); reply_to=text_parts[0].get("reply_to")
            if (type(mentions) is not list or len(mentions)>64 or len(set(mentions))!=len(mentions)
                    or any(type(value) is not str or not value.isdigit() or len(value)>32 for value in mentions)
                    or (reply_to is not None and (type(reply_to) is not str or not reply_to.isdigit() or len(reply_to)>32))):
                raise QQDeliveryError("POLICY_DENIED","protected QQ addressing is invalid")
            message=[]
            if reply_to is not None: message.append({"type":"reply","data":{"id":reply_to}})
            message.extend({"type":"at","data":{"qq":value}} for value in mentions)
            for part in parts:
                if part["kind"]=="text":
                    if (not {"kind","text"}<=set(part) or set(part)-{"kind","text","mentions","reply_to"}
                            or type(part.get("text")) is not str):
                        raise QQDeliveryError("POLICY_DENIED","protected text payload is invalid")
                    message.append({"type":"text","data":{"text":part["text"]}})
                else:
                    staged=part.get("provider_safe_ref")
                    if (set(part)-{"kind","artifact_id","artifact_hash","alt_text","provider_safe_ref"}
                            or type(staged) is not str or not staged or "://" in staged):
                        raise QQDeliveryError("POLICY_DENIED","verified provider staging is absent")
                    message.append({"type":"image","data":{"file":staged}})
            action="send_group_msg"; params={**recipient,"message":message}
        elif kind=="text":
            if (not {"kind","text"}<=set(payload) or set(payload)-{"kind","text","mentions","reply_to"}
                    or type(payload.get("text")) is not str):
                raise QQDeliveryError("POLICY_DENIED","protected text payload is invalid")
            mentions=payload.get("mentions",[]); reply_to=payload.get("reply_to")
            if (type(mentions) is not list or len(mentions)>64 or len(set(mentions))!=len(mentions)
                    or any(type(value) is not str or not value.isdigit() or len(value)>32 for value in mentions)
                    or (reply_to is not None and (type(reply_to) is not str or not reply_to.isdigit() or len(reply_to)>32))):
                raise QQDeliveryError("POLICY_DENIED","protected QQ addressing is invalid")
            action="send_group_msg" if c.recipient_kind=="group" else "send_private_msg"
            message=[]
            if reply_to is not None: message.append({"type":"reply","data":{"id":reply_to}})
            message.extend({"type":"at","data":{"qq":value}} for value in mentions)
            message.append({"type":"text","data":{"text":payload["text"]}})
            params={**recipient,"message":message}
        elif kind in {"image","voice"}:
            staged=payload.get("provider_safe_ref")
            if type(staged) is not str or not staged or "://" in staged: raise QQDeliveryError("POLICY_DENIED","verified provider staging is absent")
            action="send_group_msg" if c.recipient_kind=="group" else "send_private_msg"
            params={**recipient,"message":[{"type":"image" if kind=="image" else "record","data":{"file":staged}}]}
        elif kind=="file":
            staged=payload.get("provider_safe_ref")
            if type(staged) is not str or not staged or "://" in staged: raise QQDeliveryError("POLICY_DENIED","verified provider staging is absent")
            action="upload_group_file" if c.recipient_kind=="group" else "upload_private_file"
            params={**recipient,"file":staged,"name":str(payload.get("display_name") or payload["artifact_id"])}
        else: raise QQDeliveryError("POLICY_DENIED","QQ provider part kind is not allowlisted")
        return self._call(c,action,params)
    def query_receipt(self,c):
        endpoint=self.control.get_endpoint(self.principal,c.endpoint_id)
        action=(endpoint["data"].get("configuration") or {}).get("query_delivery_action")
        if type(action) is not str or not action: raise QQDeliveryError("PROVIDER_UNAVAILABLE","provider receipt query is unavailable",503)
        return self._call(c,action,{"business_key":c.business_key,"request_hash":c.request_hash})
    def _call(self,c,action,params):
        endpoint=self.control.get_endpoint(self.principal,c.endpoint_id)
        if endpoint["version"]!=c.endpoint_version or endpoint["status"]!="PUBLISHED": raise QQDeliveryError("VERSION_CONFLICT","QQ endpoint version changed",409)
        cfg=endpoint["data"].get("configuration") or {}; base=str(cfg.get("http_api_url") or endpoint["data"].get("address") or "").rstrip("/")
        if (getattr(self.control, "qq_observation_only", False)
                or (c.operation == "dispatch" and cfg.get("outbound_enabled") is not True)):
            raise QQDeliveryError("QQ_OUTBOUND_DISABLED", "QQ outbound is disabled", 403)
        if action in {'send_group_msg', 'send_private_msg'}:
            from backend.qq_reply_policy import text_limit, text_size
            if text_size(params.get('message', '')) > text_limit(cfg):
                return {'outcome': 'confirmed_not_applied', 'attempt_id': c.attempt_id,
                    'delivery_id': c.delivery_id, 'part_id': c.part_id,
                    'request_hash': c.request_hash, 'fencing_token': c.fencing_token,
                    'provider_action': action, 'error_code': 'QQ_REPLY_TEXT_TOO_LONG',
                    'raw_response_hash': _hash(['QQ_REPLY_TEXT_TOO_LONG', c.request_hash]),
                    'observed_at': _now()}
        parsed=urllib.parse.urlsplit(base)
        if parsed.scheme not in {"http","https"} or not parsed.hostname or parsed.username or parsed.password: raise QQDeliveryError("POLICY_DENIED","QQ provider endpoint is not an operator-published HTTP origin")
        if type(action) is not str or not action or "://" in action or "?" in action or "#" in action: raise QQDeliveryError("POLICY_DENIED","QQ provider action path is invalid")
        headers={"Content-Type":"application/json","Accept":"application/json"}; purpose=cfg.get("outbound_secret_purpose")
        if purpose: headers["Authorization"]="Bearer "+self.control.resolve_secret(str(purpose))
        body=json.dumps(dict(params),ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()
        request=urllib.request.Request(base+"/"+action.lstrip("/"),data=body,headers=headers,method="POST")
        is_voice=(c.operation=="dispatch" and c.protected_payload.get("kind")=="voice"
                  and any(type(item) is dict and item.get("type")=="record"
                          for item in params.get("message",[])))
        timeout=(min(120.0,max(1.0,float(cfg.get("voice_request_timeout_seconds",60))))
                 if is_voice else min(30.0,max(.2,float(cfg.get("request_timeout_seconds",10)))))
        with self._opener_factory(_NoRedirect()).open(request,timeout=timeout) as response:
            if int(response.status)!=200: raise OSError(f"HTTP {response.status}")
            raw=response.read(256*1024+1)
        if len(raw)>256*1024: raise OSError("QQ provider response exceeded bound")
        decoded=json.loads(raw.decode()); data=decoded.get("data") if type(decoded) is dict and type(decoded.get("data")) is dict else {}
        if type(decoded) is not dict: raise ValueError("QQ provider response is not an object")
        if c.operation=="query_receipt":
            query_outcome=data.get("outcome")
            exact=(data.get("business_key")==c.business_key
                   and data.get("request_hash")==c.request_hash
                   and query_outcome in {"applied","confirmed_not_applied","unknown"})
            outcome=query_outcome if exact else "unknown"
        else:
            outcome="applied" if decoded.get("status") in {None,"ok"} and decoded.get("retcode") in {None,0} else "confirmed_not_applied"
        segment_types=([str(item.get("type")) for item in params.get("message",[])
                       if type(item) is dict and type(item.get("type")) is str]
                       if type(params.get("message")) is list else ["file"] if action.startswith("upload_") else [])
        return {"outcome":outcome,"attempt_id":c.attempt_id,"delivery_id":c.delivery_id,"part_id":c.part_id,
            "request_hash":c.request_hash,"fencing_token":c.fencing_token,"provider_action":action,
            "raw_response_hash":hashlib.sha256(raw).hexdigest(),"external_message_id":str(data["message_id"]) if data.get("message_id") is not None else None,
            "external_file_id":str(data["file_id"]) if data.get("file_id") is not None else None,
            "segment_types":segment_types,"target_group":c.recipient_ref if c.recipient_kind=="group" else None,
            "observed_at":_now()}

class SupervisedQQProviderWorker:
    automatic_real_provider_calls=0; max_attempts_per_part=3
    def __init__(self,store,control,*,authorization=None):
        self.store,self.control=store,control
        if authorization is not None:
            from .qq_native_delivery import NativeQQAuthorization
            if type(authorization) is not NativeQQAuthorization:
                raise QQDeliveryError('FORBIDDEN','typed QQ authorization adapter required',403)
        self.authorization=authorization
    def _authorized(self,principal,operation):
        return (self.authorization.authorized(principal,operation) if self.authorization is not None
                else qq_provider_authorized(principal,operation))
    def _endpoint(self,principal,endpoint_id):
        return (self.authorization.endpoint(principal,endpoint_id) if self.authorization is not None
                else self.control.get_endpoint(principal,endpoint_id))
    def _validate_explicit_dispatch_authority(self,tx,principal,row,endpoint_id,expires_at):
        """Recheck existing explicit owners before claim and transport commitment."""
        if row['authorization_source']!='explicit_supervision':
            raise QQDeliveryError('FORBIDDEN','explicit dispatch authority source differs',403)
        approval=tx.execute('SELECT * FROM approvals WHERE approval_id=? AND owner_scope=?',
            (row['approval_ref'],principal.owner_scope)).fetchone()
        consent=json.loads(approval['data_json']) if approval else {}
        lease=tx.execute('SELECT l.*,g.status grant_status,g.capability FROM resource_leases l '
            'JOIN resource_grants g ON g.grant_id=l.grant_id WHERE l.lease_id=? AND l.owner_scope=?',
            (row['outbox_lease'],principal.owner_scope)).fetchone()
        if (approval is None or approval['status']!='CONSUMED' or int(approval['version'])!=1
                or consent.get('supervisor_principal_id')!=principal.principal_id
                or consent.get('endpoint_id')!=endpoint_id or consent.get('payload_hash')!=row['payload_hash']
                or consent.get('one_shot') is not True or consent.get('expires_at','')<expires_at
                or consent.get('lease_id')!=row['outbox_lease']
                or consent.get('fencing_token')!=int(row['outbox_fence'])
                or lease is None or lease['status']!='ACTIVE' or lease['grant_status']!='ACTIVE'
                or lease['capability']!='risk.external_write.qq'
                or int(lease['fencing_token'])!=int(row['outbox_fence']) or lease['expires_at']<expires_at):
            raise QQDeliveryError('POLICY_DENIED','supervised dispatch authority is stale or mismatched')
        grant=tx.execute('SELECT * FROM qq_recipient_grants WHERE grant_id=? AND owner_scope=? '
            'AND endpoint_id=? AND recipient_kind=? AND recipient_ref=?',
            (row['policy_decision_ref'],principal.owner_scope,endpoint_id,
             row['recipient_kind'],row['recipient_ref'])).fetchone()
        parts=[json.loads(p['payload_ref']) for p in tx.execute(
            'SELECT payload_ref FROM qq_delivery_parts WHERE delivery_id=? ORDER BY part_index',
            (row['delivery_id'],))]
        if (grant is None or grant['status']!='ACTIVE' or not grant['expires_at']
                or grant['expires_at']<=_now() or len(parts)>int(grant['max_parts'])
                or sum(len(json.dumps(p,ensure_ascii=False).encode('utf-8')) for p in parts)>int(grant['max_bytes'])
                or not {p['kind'] for p in parts}<=set(json.loads(grant['allowed_part_kinds_json']))
                or (any('all' in p.get('mentions',[]) for p in parts) and not grant['mentions_all_allowed'])
                or (row['source_kind']=='agent_output' and not grant['auto_reply_allowed'])):
            raise QQDeliveryError('POLICY_DENIED','active recipient grant is absent or changed')

    def claim(self,principal,*,delivery_id,part_id,expected_delivery_version,expected_endpoint_version,operation,claim_epoch,expires_at):
        if operation not in {"dispatch","query_receipt"} or not self._authorized(principal,operation): raise QQDeliveryError("FORBIDDEN","supervised QQ worker capability is absent",403)
        if type(claim_epoch) is not int or claim_epoch<1 or type(expires_at) is not str or expires_at<=_now(): raise QQDeliveryError("VALIDATION_ERROR","supervised claim identity is invalid")
        endpoint_id=self._endpoint_id(delivery_id,principal.owner_scope); endpoint=self._endpoint(principal,endpoint_id)
        if endpoint["version"]!=expected_endpoint_version or (self.authorization is None and endpoint["status"]!="PUBLISHED"): raise QQDeliveryError("VERSION_CONFLICT","QQ endpoint version changed",409)
        now=_now()
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            row=tx.execute("SELECT d.*,p.part_index,p.payload_ref,a.attempt_id,a.attempt_no,a.business_key,a.provider_action,a.request_hash,a.status attempt_status,o.outbox_id,o.status outbox_status,o.available_at,o.lease_id outbox_lease,o.fencing_token outbox_fence,o.claim_epoch outbox_claim_epoch FROM qq_deliveries d JOIN qq_delivery_parts p ON p.delivery_id=d.delivery_id JOIN qq_delivery_attempts a ON a.part_id=p.part_id JOIN qq_outbox o ON o.part_id=p.part_id AND o.attempt_no=a.attempt_no WHERE d.delivery_id=? AND p.part_id=? AND d.owner_scope=?",(delivery_id,part_id,principal.owner_scope)).fetchone()
            if row is None: raise QQDeliveryError("NOT_FOUND","QQ delivery part was not found",404)
            if self.authorization is None and row['authorization_source']!='explicit_supervision':
                raise QQDeliveryError('FORBIDDEN','explicit worker cannot consume native authorization',403)
            if int(row["version"])!=expected_delivery_version: raise QQDeliveryError("VERSION_CONFLICT","QQ delivery version changed",409)
            if operation=="dispatch":
                if row["outbox_status"]!="READY" or row["attempt_status"]!="INTENT":
                    raise QQDeliveryError("VERSION_CONFLICT","QQ part is not dispatchable",409)
                if tx.execute("SELECT 1 FROM qq_delivery_receipts WHERE attempt_id=?",(row["attempt_id"],)).fetchone():
                    raise QQDeliveryError("VERSION_CONFLICT","authoritative QQ receipt already exists",409)
                if self.authorization is not None:
                    self.authorization.validate(tx,principal,row)
                    if self._native_not_before(tx, row) > datetime.now(timezone.utc):
                        raise QQDeliveryError('QQ_PART_NOT_DUE', 'Native QQ part is not due', 409)
                else:
                    self._validate_explicit_dispatch_authority(tx,principal,row,endpoint_id,expires_at)
                expected_epoch=int(row["outbox_claim_epoch"])+1
                reconciliation=None
            else:
                if row["attempt_status"] not in {"DISPATCHED","UNKNOWN"}:
                    raise QQDeliveryError("VERSION_CONFLICT","QQ part does not require receipt query",409)
                reconciliation=tx.execute("SELECT * FROM qq_delivery_reconciliation_jobs WHERE attempt_id=? AND attempt_no=? AND owner_scope=?",(row["attempt_id"],row["attempt_no"],principal.owner_scope)).fetchone()
                if reconciliation is None or reconciliation["status"]!="PENDING" or reconciliation["available_at"]>now:
                    raise QQDeliveryError("OUTCOME_UNKNOWN","exact QQ receipt query is not pending",409)
                if reconciliation["query_capability_version"] is None or int(reconciliation["query_capability_version"])!=expected_endpoint_version:
                    raise QQDeliveryError("VERSION_CONFLICT","QQ receipt query capability changed",409)
                expected_epoch=int(reconciliation["claim_epoch"])+1
            if claim_epoch!=expected_epoch:
                raise QQDeliveryError("VERSION_CONFLICT","supervised claim epoch changed",409)
            payload=json.loads(row["payload_ref"])
            if operation == 'dispatch':
                from .qq_delivery import _validate_artifact_content
                for protected_row in tx.execute('SELECT payload_ref FROM qq_delivery_parts WHERE delivery_id=?', (delivery_id,)):
                    _validate_artifact_content(tx, self.store.deployment_id, principal.owner_scope, json.loads(protected_row['payload_ref']))
            if self.authorization is not None:
                self.authorization.validate_material(payload)
            elif row["provider_action"]=="send_group_msg":
                bundle=[]
                for bundled in tx.execute(
                        "SELECT part_id,payload_ref FROM qq_delivery_parts WHERE delivery_id=? ORDER BY part_index",
                        (delivery_id,)).fetchall():
                    protected=json.loads(bundled["payload_ref"])
                    if protected.get("kind") not in {"text","image"}:
                        raise QQDeliveryError("POLICY_DENIED","combined QQ message contains an unsupported part")
                    if operation=="dispatch" and protected["kind"]=="image":
                        staged=tx.execute("SELECT provider_safe_ref,content_hash,status FROM qq_delivery_staging "
                                          "WHERE part_id=?",(bundled["part_id"],)).fetchone()
                        if (staged is None or staged["status"]!="READY"
                                or staged["content_hash"]!=protected.get("artifact_hash")):
                            raise QQDeliveryError("POLICY_DENIED","verified provider staging is absent")
                        protected["provider_safe_ref"]=staged["provider_safe_ref"]
                    bundle.append(protected)
                if len(bundle)<2 or {item["kind"] for item in bundle}!={"text","image"}:
                    raise QQDeliveryError("POLICY_DENIED","combined QQ message identity is invalid")
                payload={"kind":"message","parts":bundle}
            elif operation=="dispatch" and payload.get("kind")!="text":
                staged=tx.execute("SELECT provider_safe_ref,content_hash,status FROM qq_delivery_staging WHERE part_id=?",(part_id,)).fetchone()
                if staged is None or staged["status"]!="READY" or staged["content_hash"]!=payload.get("artifact_hash"): raise QQDeliveryError("POLICY_DENIED","verified provider staging is absent")
                payload["provider_safe_ref"]=staged["provider_safe_ref"]
            claim_id="qq-claim-"+_hash([delivery_id,part_id,row["attempt_id"],int(row["attempt_no"]),operation,claim_epoch])[:40]
            dispatch_fence_id=(reconciliation["dispatch_fence_id"] if reconciliation is not None else
                "qq-dispatch-fence-"+_hash([row["attempt_id"],int(row["attempt_no"]),row["business_key"],row["request_hash"],int(row["outbox_fence"])])[:32])
            facts={"claim_id":claim_id,"outbox_id":row["outbox_id"],"endpoint_id":endpoint_id,"endpoint_version":expected_endpoint_version,"delivery_id":delivery_id,"part_id":part_id,"attempt_id":row["attempt_id"],"attempt_no":int(row["attempt_no"]),"operation":operation,"claim_epoch":claim_epoch,"supervisor_principal_id":principal.principal_id,"lease_id":row["outbox_lease"],"fencing_token":int(row["outbox_fence"]),"expires_at":expires_at,"request_hash":row["request_hash"],"dispatch_fence_id":dispatch_fence_id,"reconciliation_id":reconciliation["reconciliation_id"] if reconciliation is not None else None}
            frozen_command=SupervisedProviderCommand(claim_id,operation,endpoint_id,expected_endpoint_version,
                delivery_id,part_id,row['attempt_id'],int(row['attempt_no']),row['business_key'],
                row['provider_action'],row['recipient_kind'],row['recipient_ref'],payload,
                row['request_hash'],int(row['outbox_fence']))
            facts['command_binding']=_command_binding(frozen_command)
            facts['authorization_source']='native_conversation' if self.authorization is not None else 'explicit_supervision'
            facts['executor_principal_id']=principal.principal_id
            if self.authorization is not None:
                facts.pop('supervisor_principal_id',None)
            tx.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)",(claim_id,principal.owner_scope,f"qq.{'native' if self.authorization is not None else 'supervised'}.{operation}","claimed",f"/api/qq/{endpoint_id}/deliveries/{delivery_id}",json.dumps(facts,separators=(",",":")),None,None,now,now))
            tx.execute("INSERT INTO operation_events VALUES(?,?,?,?,?)",(claim_id,1,"supervised.claimed",json.dumps(facts,separators=(",",":")),now))
            tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),principal.owner_scope,delivery_id,part_id,row["attempt_id"],"delivery.supervised.claimed",json.dumps(facts,separators=(",",":")),now,claim_id,None))
            if operation=="dispatch":
                target_hash=_hash([row["recipient_kind"],row["recipient_ref"]])
                existing_fence=tx.execute("SELECT * FROM qq_delivery_transport_fences WHERE attempt_id=? AND attempt_no=?",(row["attempt_id"],row["attempt_no"])).fetchone()
                if existing_fence is None:
                    tx.execute("INSERT INTO qq_delivery_transport_fences VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (row["attempt_id"],int(row["attempt_no"]),principal.owner_scope,endpoint_id,delivery_id,part_id,row["business_key"],row["request_hash"],dispatch_fence_id,claim_id,int(row["outbox_fence"]),target_hash,row["provider_action"],"PREPARED",None,None,None,now,now))
                elif (existing_fence["state"]!="PREPARED" or existing_fence["transport_started_at"] is not None
                        or existing_fence["acknowledged_at"] is not None or existing_fence["proof_hash"] is not None
                        or existing_fence["request_hash"]!=row["request_hash"]
                        or int(existing_fence["fencing_token"])!=int(row["outbox_fence"])):
                    raise QQDeliveryError("OUTCOME_UNKNOWN","dispatch fence cannot prove the provider was not reached",409)
                else:
                    tx.execute("UPDATE qq_delivery_transport_fences SET claim_id=?,updated_at=? WHERE attempt_id=? AND attempt_no=? AND state='PREPARED' AND transport_started_at IS NULL",
                        (claim_id,now,row["attempt_id"],row["attempt_no"]))
                if tx.execute("UPDATE qq_outbox SET status='CLAIMED',claimed_at=?,claim_id=?,claim_epoch=?,claim_owner=?,claim_expires_at=? WHERE outbox_id=? AND status='READY' AND claim_epoch=?",
                    (now,claim_id,claim_epoch,principal.principal_id,expires_at,row["outbox_id"],claim_epoch-1)).rowcount!=1:
                    raise QQDeliveryError("VERSION_CONFLICT","QQ outbox was claimed concurrently",409)
            elif tx.execute("UPDATE qq_delivery_reconciliation_jobs SET status='CLAIMED',claim_id=?,claim_epoch=?,claim_expires_at=?,attempt_count=attempt_count+1,updated_at=? WHERE reconciliation_id=? AND status='PENDING' AND claim_epoch=?",
                (claim_id,claim_epoch,expires_at,now,reconciliation["reconciliation_id"],claim_epoch-1)).rowcount!=1:
                raise QQDeliveryError("VERSION_CONFLICT","QQ reconciliation job was claimed concurrently",409)
            tx.commit()
        return SupervisedProviderCommand(claim_id,operation,endpoint_id,expected_endpoint_version,delivery_id,part_id,row["attempt_id"],int(row["attempt_no"]),row["business_key"],row["provider_action"],row["recipient_kind"],row["recipient_ref"],payload,row["request_hash"],int(row["outbox_fence"]))
    def execute(self,principal,command,provider):
        if type(command) is not SupervisedProviderCommand or not self._authorized(principal,command.operation): raise QQDeliveryError("FORBIDDEN","typed supervised command capability is absent",403)
        now=_now()
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE"); claim=tx.execute("SELECT * FROM operations WHERE handle_id=? AND owner_scope=?",(command.claim_id,principal.owner_scope)).fetchone(); facts=json.loads(claim["result_json"]) if claim else {}
            if claim is None or claim["status"]!="claimed" or facts.get("expires_at","")<=now or facts.get("executor_principal_id",facts.get("supervisor_principal_id"))!=principal.principal_id or facts.get("request_hash")!=command.request_hash or int(facts.get("fencing_token",-1))!=command.fencing_token: raise QQDeliveryError("POLICY_DENIED","supervised provider claim is absent or stale")
            expected_source='native_conversation' if self.authorization is not None else 'explicit_supervision'
            if facts.get('authorization_source')!=expected_source:
                raise QQDeliveryError('FORBIDDEN','QQ command authorization source differs',403)
            if facts.get('command_binding')!=_command_binding(command):
                raise QQDeliveryError('POLICY_DENIED','claimed QQ command material or identity changed')
            endpoint=self._endpoint(principal,command.endpoint_id)
            if endpoint["version"]!=command.endpoint_version or (self.authorization is None and endpoint["status"]!="PUBLISHED"): raise QQDeliveryError("VERSION_CONFLICT","QQ endpoint version changed",409)
            if self.authorization is not None:
                delivery=tx.execute('SELECT * FROM qq_deliveries WHERE delivery_id=?',(command.delivery_id,)).fetchone()
                if delivery is None:
                    raise QQDeliveryError('NOT_FOUND','native delivery disappeared',404)
                self.authorization.validate(tx,principal,delivery)
                self.authorization.validate_material(command.protected_payload)
            elif command.operation=='dispatch':
                delivery=tx.execute('SELECT d.*,o.lease_id outbox_lease,o.fencing_token outbox_fence '
                    'FROM qq_deliveries d JOIN qq_outbox o ON o.delivery_id=d.delivery_id '
                    'WHERE d.delivery_id=? AND d.owner_scope=? AND o.outbox_id=?',
                    (command.delivery_id,principal.owner_scope,facts['outbox_id'])).fetchone()
                if delivery is None:
                    raise QQDeliveryError('POLICY_DENIED','explicit delivery authority disappeared')
                self._validate_explicit_dispatch_authority(tx,principal,delivery,
                    command.endpoint_id,facts['expires_at'])
            if command.operation == 'dispatch':
                from .qq_delivery import _validate_artifact_content
                _validate_artifact_content(tx, self.store.deployment_id, principal.owner_scope, command.protected_payload)
            if tx.execute("UPDATE operations SET status='consumed',updated_at=? WHERE handle_id=? AND status='claimed'",(now,command.claim_id)).rowcount!=1:
                raise QQDeliveryError("VERSION_CONFLICT","supervised provider claim was consumed concurrently",409)
            tx.execute("INSERT INTO operation_events VALUES(?,?,?,?,?)",(command.claim_id,2,"supervised.consumed",json.dumps({"attempt_id":command.attempt_id,"attempt_no":command.attempt_no},separators=(",",":")),now))
            if command.operation=="dispatch":
                if tx.execute("SELECT 1 FROM qq_delivery_receipts WHERE attempt_id=?",(command.attempt_id,)).fetchone():
                    raise QQDeliveryError("VERSION_CONFLICT","authoritative QQ receipt already exists",409)
                changed=(tx.execute("UPDATE qq_outbox SET status='DISPATCHED',dispatched_at=? WHERE outbox_id=? AND status='CLAIMED' AND claim_id=? AND claim_epoch=? AND claim_expires_at>?",(now,facts["outbox_id"],command.claim_id,int(facts["claim_epoch"]),now)).rowcount
                    +tx.execute("UPDATE qq_delivery_attempts SET status='DISPATCHED',dispatched_at=? WHERE attempt_id=? AND attempt_no=? AND status='INTENT' AND dispatched_at IS NULL",(now,command.attempt_id,command.attempt_no)).rowcount
                    +tx.execute("UPDATE qq_delivery_transport_fences SET state='TRANSPORT_STARTED',transport_started_at=?,updated_at=? WHERE attempt_id=? AND attempt_no=? AND dispatch_fence_id=? AND claim_id=? AND state='PREPARED' AND transport_started_at IS NULL",(now,now,command.attempt_id,command.attempt_no,facts["dispatch_fence_id"],command.claim_id)).rowcount)
                if changed!=3: raise QQDeliveryError("VERSION_CONFLICT","supervised dispatch fence changed",409)
                if self.authorization is not None:
                    pass
                elif command.protected_payload.get("kind")=="message":
                    expected=sum(1 for part in command.protected_payload["parts"] if part["kind"]=="image")
                    changed_staging=tx.execute(
                        "UPDATE qq_delivery_staging SET status='RESERVED',updated_at=? "
                        "WHERE delivery_id=? AND owner_scope=? AND status='READY'",
                        (now,command.delivery_id,principal.owner_scope)).rowcount
                    if changed_staging!=expected:
                        raise QQDeliveryError("VERSION_CONFLICT","QQ combined staging state changed",409)
                elif command.protected_payload.get("kind")!="text" and tx.execute(
                            "UPDATE qq_delivery_staging SET status='RESERVED',updated_at=? "
                            "WHERE part_id=? AND owner_scope=? AND status='READY'",
                            (now,command.part_id,principal.owner_scope)).rowcount!=1:
                        raise QQDeliveryError("VERSION_CONFLICT","QQ file staging state changed",409)
            else:
                if tx.execute("UPDATE qq_delivery_reconciliation_jobs SET status='QUERYING',updated_at=? WHERE reconciliation_id=? AND status='CLAIMED' AND claim_id=? AND claim_epoch=? AND claim_expires_at>?",
                    (now,facts["reconciliation_id"],command.claim_id,int(facts["claim_epoch"]),now)).rowcount!=1:
                    raise QQDeliveryError("VERSION_CONFLICT","QQ reconciliation claim changed",409)
            tx.commit()
        try:
            supplied=provider.dispatch_part(command) if command.operation=="dispatch" else provider.query_receipt(command); receipt=self._normalize(command,supplied)
        except Exception as exc: receipt={"outcome":"unknown","provider_action":command.provider_action,"external_message_id":None,"external_file_id":None,"raw_response_hash":_hash([type(exc).__name__,command.attempt_id,command.attempt_no]),"request_hash":command.request_hash,"observed_at":_now(),"provider_error_code":getattr(exc,"code",type(exc).__name__),"manual_review":command.operation=="query_receipt" and isinstance(exc,QQDeliveryError) and exc.code=="PROVIDER_UNAVAILABLE"}
        return self._record(principal,command,receipt,"provider_query" if command.operation=="query_receipt" else "provider_dispatch",True)
    @staticmethod
    def _native_not_before(tx, row):
        from datetime import timedelta
        due = datetime.fromisoformat(row['available_at'].replace('Z', '+00:00'))
        payload = json.loads(row['payload_ref'])
        delay = payload.get('delay_before_seconds', 0.0)
        if type(delay) not in {int, float} or not math.isfinite(delay) or not 0 <= delay <= 10:
            raise QQDeliveryError('POLICY_DENIED', 'Invalid native message interval')
        earlier = tx.execute('SELECT status,updated_at FROM qq_delivery_parts WHERE delivery_id=? AND part_index<? '
                             'ORDER BY part_index', (row['delivery_id'], row['part_index'])).fetchall()
        if any(p['status'] != 'APPLIED' for p in earlier):
            raise QQDeliveryError('QQ_PREVIOUS_PART_UNRESOLVED', 'Earlier native part has no confirmed application', 409)
        if earlier and delay:
            due = max(due, datetime.fromisoformat(earlier[-1]['updated_at'].replace('Z', '+00:00')) + timedelta(seconds=delay))
        return due

    def _wait_native_part(self, principal, delivery_id, part_id):
        """Pace within the one existing send loop, never re-dispatch a prior part."""
        deadline = time.monotonic() + 11
        while True:
            with self.store._write_lock, self.store.connect() as tx:
                tx.execute('BEGIN IMMEDIATE')
                row = tx.execute('SELECT d.*,p.part_index,p.payload_ref,o.available_at,o.outbox_id '
                    'FROM qq_deliveries d JOIN qq_delivery_parts p USING(delivery_id) '
                    'JOIN qq_outbox o USING(part_id) WHERE d.delivery_id=? AND p.part_id=? AND d.owner_scope=? '
                    'ORDER BY o.attempt_no DESC LIMIT 1', (delivery_id, part_id, principal.owner_scope)).fetchone()
                if row is None:
                    raise QQDeliveryError('NOT_FOUND', 'Native QQ part is absent', 404)
                self.authorization.validate(tx, principal, row)
                due = self._native_not_before(tx, row)
                tx.execute('UPDATE qq_outbox SET available_at=? WHERE outbox_id=?',
                           (due.isoformat().replace('+00:00', 'Z'), row['outbox_id']))
            remaining = (due - datetime.now(timezone.utc)).total_seconds()
            if remaining <= 0:
                return
            if time.monotonic() >= deadline:
                raise QQDeliveryError('QQ_PART_NOT_DUE', 'Native interval exceeds bounded dispatch wait', 409)
            time.sleep(min(remaining, .1))

    def run_delivery(self,principal,delivery_id,operation,provider,*,stop_on_unresolved=False):
        """The single bounded part-selection and dispatch loop for QQ outputs."""
        if not self._authorized(principal,operation):
            raise QQDeliveryError('FORBIDDEN','QQ delivery worker authority absent',403)
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            delivery=tx.execute('SELECT * FROM qq_deliveries WHERE delivery_id=? AND owner_scope=?',(delivery_id,principal.owner_scope)).fetchone()
            if delivery is None:
                raise QQDeliveryError('NOT_FOUND','QQ delivery is absent',404)
            if self.authorization is not None:
                self.authorization.validate(tx,principal,delivery)
            elif delivery['authorization_source']!='explicit_supervision':
                raise QQDeliveryError('FORBIDDEN','explicit entry cannot consume native authorization',403)
            claimed=tx.execute("UPDATE qq_deliveries SET status='DISPATCHING',updated_at=? WHERE delivery_id=? AND owner_scope=? AND status IN ('QUEUED','RECOVERING')",
                (_now(),delivery_id,principal.owner_scope)).rowcount
            tx.commit()
        if not claimed:
            return self.delivery_observation(delivery_id,principal.owner_scope)
        with self.store.connect() as tx:
            if operation=='dispatch':
                rows=tx.execute("SELECT a.part_id,o.claim_epoch,NULL query_capability_version FROM qq_delivery_attempts a JOIN qq_outbox o ON o.part_id=a.part_id AND o.attempt_no=a.attempt_no JOIN qq_delivery_parts p ON p.part_id=a.part_id WHERE a.delivery_id=? AND a.owner_scope=? AND a.status='INTENT' AND o.status='READY' ORDER BY p.part_index",
                    (delivery_id,principal.owner_scope)).fetchall()
            else:
                rows=tx.execute("SELECT a.part_id,j.claim_epoch,j.query_capability_version FROM qq_delivery_attempts a JOIN qq_delivery_reconciliation_jobs j ON j.attempt_id=a.attempt_id AND j.attempt_no=a.attempt_no WHERE a.delivery_id=? AND a.owner_scope=? AND a.status IN ('DISPATCHED','UNKNOWN') AND j.owner_scope=? AND j.delivery_id=a.delivery_id AND j.part_id=a.part_id AND j.business_key=a.business_key AND j.request_hash=a.request_hash AND j.status='PENDING' AND j.available_at<=? AND j.query_capability_version IS NOT NULL",
                    (delivery_id,principal.owner_scope,principal.owner_scope,_now())).fetchall()
        failure=None
        for item in rows:
            with self.store.connect() as tx:
                current=tx.execute('SELECT * FROM qq_deliveries WHERE delivery_id=? AND owner_scope=?',(delivery_id,principal.owner_scope)).fetchone()
                approval=(tx.execute('SELECT data_json FROM approvals WHERE approval_id=? AND owner_scope=?',(current['approval_ref'],principal.owner_scope)).fetchone()
                    if current is not None and operation=='dispatch' and self.authorization is None else None)
            if current is None or (operation=='dispatch' and self.authorization is None and approval is None):
                continue
            consent=json.loads(approval['data_json']) if approval is not None else {}
            try:
                from datetime import timedelta
                if self.authorization is not None:
                    if operation == 'dispatch':
                        self._wait_native_part(principal, delivery_id, item['part_id'])
                    endpoint_version=self._endpoint(principal,current['endpoint_id'])['version']
                    expires=(datetime.now(timezone.utc)+timedelta(minutes=1)).isoformat().replace('+00:00','Z')
                else:
                    endpoint_version=int(consent['endpoint_version']) if operation=='dispatch' else int(item['query_capability_version'])
                    expires=str(consent['expires_at']) if operation=='dispatch' else (datetime.now(timezone.utc)+timedelta(minutes=1)).isoformat().replace('+00:00','Z')
                command=self.claim(principal,delivery_id=delivery_id,part_id=item['part_id'],
                    expected_delivery_version=int(current['version']),expected_endpoint_version=endpoint_version,
                    operation=operation,claim_epoch=int(item['claim_epoch'])+1,expires_at=expires)
                observed=self.execute(principal,command,provider)
            except QQDeliveryError as exc:
                if not stop_on_unresolved:
                    raise
                failure=exc.code
                break
            if stop_on_unresolved and observed['outcome']!='applied':
                failure='QQ_SEND_CONFIRMED_NOT_APPLIED' if observed['outcome']=='confirmed_not_applied' else 'QQ_SEND_OUTCOME_UNKNOWN'
                break
        if failure and stop_on_unresolved:
            with self.store._write_lock,self.store.connect() as tx:
                tx.execute('BEGIN IMMEDIATE')
                tx.execute("UPDATE qq_delivery_attempts SET status='PRE_DISPATCH_FAILED',error_code=?,retry_class='never' WHERE delivery_id=? AND status='INTENT'",(failure,delivery_id))
                tx.execute("UPDATE qq_delivery_parts SET status='PRE_DISPATCH_FAILED',updated_at=? WHERE delivery_id=? AND status='QUEUED'",(_now(),delivery_id))
                tx.execute("UPDATE qq_outbox SET status='CANCELLED',completed_at=? WHERE delivery_id=? AND status IN ('READY','CLAIMED')",(_now(),delivery_id))
                states={r[0] for r in tx.execute('SELECT status FROM qq_delivery_parts WHERE delivery_id=?',(delivery_id,))}
                aggregate='UNKNOWN' if 'UNKNOWN' in states else 'PARTIALLY_APPLIED' if 'APPLIED' in states else 'FAILED'
                tx.execute('UPDATE qq_deliveries SET status=?,updated_at=? WHERE delivery_id=?',(aggregate,_now(),delivery_id))
                tx.commit()
        return self.delivery_observation(delivery_id,principal.owner_scope,error_code=failure)

    def delivery_observation(self,delivery_id,owner_scope,*,error_code=None,connection=None):
        if connection is None:
            with self.store.connect() as tx:
                return self.delivery_observation(delivery_id,owner_scope,error_code=error_code,connection=tx)
        records=[dict(r) for r in connection.execute(
            "SELECT p.*,a.attempt_id,a.attempt_no,a.status attempt_status,r.outcome,r.public_json receipt_json "
            "FROM qq_delivery_parts p JOIN qq_delivery_attempts a ON a.part_id=p.part_id "
            "AND a.attempt_no=(SELECT MAX(current.attempt_no) FROM qq_delivery_attempts current WHERE current.part_id=p.part_id) "
            "JOIN qq_deliveries d ON d.delivery_id=p.delivery_id LEFT JOIN qq_delivery_receipts r "
            "ON r.attempt_id=a.attempt_id AND (json_extract(r.public_json,'$.attempt_no')=a.attempt_no "
            "OR (a.attempt_no=1 AND json_type(r.public_json,'$.attempt_no') IS NULL)) "
            "WHERE p.delivery_id=? AND d.owner_scope=? ORDER BY p.part_index",(delivery_id,owner_scope))]
        return {'delivery_id':delivery_id,'parts':records,'error_code':error_code}

    def recover_dispatched(self):
        """Startup recovery owned by the same ledger as normal dispatch/receipt."""
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            rows=tx.execute("SELECT a.* FROM qq_delivery_attempts a WHERE a.status='DISPATCHED' AND NOT EXISTS(SELECT 1 FROM qq_delivery_receipts r WHERE r.attempt_id=a.attempt_id)").fetchall()
            now=_now()
            for row in rows:
                tx.execute("UPDATE qq_delivery_attempts SET status='UNKNOWN',observed_at=?,error_code='DELIVERY_OUTCOME_UNKNOWN',retry_class='unknown_side_effect' WHERE attempt_id=? AND attempt_no=?",(now,row['attempt_id'],row['attempt_no']))
                tx.execute("UPDATE qq_delivery_parts SET status='UNKNOWN',updated_at=? WHERE part_id=?",(now,row['part_id']))
                tx.execute("UPDATE qq_deliveries SET status='UNKNOWN',updated_at=? WHERE delivery_id=?",(now,row['delivery_id']))
                tx.execute("UPDATE qq_delivery_transport_fences SET state='UNKNOWN',updated_at=? WHERE attempt_id=? AND attempt_no=? AND state='TRANSPORT_STARTED'",(now,row['attempt_id'],row['attempt_no']))
                tx.execute("UPDATE qq_outbox SET status='DONE',completed_at=? WHERE part_id=? AND attempt_no=? AND status='DISPATCHED'",(now,row['part_id'],row['attempt_no']))
                tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,'delivery.attempt.unknown',?,?,?,NULL)",
                    (str(uuid.uuid4()),row['owner_scope'],row['delivery_id'],row['part_id'],row['attempt_id'],
                     json.dumps({'outcome':'unknown','reason':'DELIVERY_OUTCOME_UNKNOWN','blind_resend':False}),now,'qq-delivery-recovery'))
                self.store._append_event(tx,f"delivery:{row['delivery_id']}",'delivery.unknown','qq-delivery-recovery',
                    {'attempt_id':row['attempt_id'],'blind_resend':False})
            # Native lost emissions end here. Explicit clean claims retain their
            # existing supervised recovery semantics and may be requeued.
            pending=tx.execute("SELECT a.owner_scope,a.delivery_id,a.part_id,a.attempt_id FROM qq_delivery_attempts a JOIN qq_deliveries d ON d.delivery_id=a.delivery_id WHERE a.status='INTENT' AND d.authorization_source='native_conversation'").fetchall()
            for row in pending:
                tx.execute("UPDATE qq_delivery_attempts SET status='PRE_DISPATCH_FAILED',error_code='NATIVE_EMISSION_PROCESS_LOST',retry_class='never' WHERE attempt_id=? AND status='INTENT'",(row['attempt_id'],))
                tx.execute("UPDATE qq_delivery_parts SET status='PRE_DISPATCH_FAILED',updated_at=? WHERE part_id=? AND status='QUEUED'",(now,row['part_id']))
                tx.execute("UPDATE qq_outbox SET status='CANCELLED',completed_at=? WHERE part_id=? AND status IN ('READY','CLAIMED')",(now,row['part_id']))
                tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,'delivery.attempt.pre_dispatch_failed',?,?,?,NULL)",
                    (str(uuid.uuid4()),row['owner_scope'],row['delivery_id'],row['part_id'],row['attempt_id'],
                     json.dumps({'reason':'NATIVE_EMISSION_PROCESS_LOST','blind_resend':False}),now,'qq-delivery-recovery'))
            for delivery_id in {row['delivery_id'] for row in [*rows,*pending]}:
                states={r[0] for r in tx.execute('SELECT status FROM qq_delivery_parts WHERE delivery_id=?',(delivery_id,))}
                aggregate='DELIVERED' if states=={'APPLIED'} else 'UNKNOWN' if 'UNKNOWN' in states else 'PARTIALLY_APPLIED' if 'APPLIED' in states else 'FAILED' if states<={'CONFIRMED_NOT_APPLIED','PRE_DISPATCH_FAILED'} else 'DISPATCHING'
                tx.execute('UPDATE qq_deliveries SET status=?,version=version+1,updated_at=? WHERE delivery_id=?',(aggregate,now,delivery_id))
            tx.commit()
        return len(rows)

    def recover_expired_claims(self,principal,*,observed_at=None,limit=100):
        """Recover expired dispatch claims without ever inferring non-dispatch from silence."""
        if not principal.is_operator:
            raise QQDeliveryError("FORBIDDEN","QQ claim recovery requires an operator",403)
        now=observed_at or _now()
        if type(now) is not str or type(limit) is not int or not 1<=limit<=1000:
            raise QQDeliveryError("VALIDATION_ERROR","QQ claim recovery bound is invalid")
        result={"requeued":0,"unknown":0,"receipt_authoritative":0,"examined":0}
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            rows=tx.execute("SELECT o.*,d.authorization_source,a.attempt_id,a.status attempt_status,a.dispatched_at attempt_dispatched_at,a.request_hash,a.business_key,a.provider_action "
                "FROM qq_outbox o JOIN qq_delivery_attempts a ON a.part_id=o.part_id AND a.attempt_no=o.attempt_no JOIN qq_deliveries d ON d.delivery_id=o.delivery_id "
                "WHERE o.owner_scope=? AND o.status='CLAIMED' AND o.claim_expires_at IS NOT NULL AND o.claim_expires_at<=? "
                "ORDER BY o.claim_expires_at,o.outbox_id LIMIT ?",(principal.owner_scope,now,limit)).fetchall()
            for row in rows:
                result["examined"]+=1
                claim=tx.execute("SELECT status,result_json FROM operations WHERE handle_id=? AND owner_scope=?",(row["claim_id"],principal.owner_scope)).fetchone() if row["claim_id"] else None
                try: claim_facts=json.loads(claim["result_json"]) if claim is not None else {}
                except (TypeError,ValueError,json.JSONDecodeError): claim_facts={}
                fence=tx.execute("SELECT * FROM qq_delivery_transport_fences WHERE attempt_id=? AND attempt_no=?",(row["attempt_id"],row["attempt_no"])).fetchone()
                receipt=tx.execute("SELECT * FROM qq_delivery_receipts WHERE attempt_id=?",(row["attempt_id"],)).fetchone()
                if receipt is not None:
                    state={"applied":"APPLIED","confirmed_not_applied":"CONFIRMED_NOT_APPLIED","unknown":"UNKNOWN"}.get(receipt["outcome"],"UNKNOWN")
                    retry="safe" if state=="CONFIRMED_NOT_APPLIED" else "never" if state=="APPLIED" else "unknown_side_effect"
                    tx.execute("UPDATE qq_delivery_attempts SET status=?,observed_at=?,retry_class=? WHERE attempt_id=? AND attempt_no=?",
                        (state,receipt["observed_at"],retry,row["attempt_id"],row["attempt_no"]))
                    if row["provider_action"]=="send_group_msg":
                        tx.execute("UPDATE qq_delivery_parts SET status=?,external_message_id=?,external_file_id=?,updated_at=? WHERE delivery_id=?",
                            (state,receipt["external_message_id"],receipt["external_file_id"],now,row["delivery_id"]))
                    else:
                        tx.execute("UPDATE qq_delivery_parts SET status=?,external_message_id=?,external_file_id=?,updated_at=? WHERE part_id=?",
                            (state,receipt["external_message_id"],receipt["external_file_id"],now,row["part_id"]))
                    tx.execute("UPDATE qq_outbox SET status='DONE',completed_at=? WHERE outbox_id=? AND status='CLAIMED'",(now,row["outbox_id"]))
                    if claim is not None and claim["status"]=="claimed":
                        tx.execute("UPDATE operations SET status='receipt_authoritative',updated_at=? WHERE handle_id=? AND status='claimed'",(now,row["claim_id"]))
                    result["receipt_authoritative"]+=1
                    event_type="delivery.claim.receipt_authoritative"
                else:
                    clean=(row["claim_id"] is not None and claim is not None and claim["status"]=="claimed"
                        and claim_facts.get("claim_id")==row["claim_id"]
                        and claim_facts.get("outbox_id")==row["outbox_id"]
                        and claim_facts.get("attempt_id")==row["attempt_id"]
                        and int(claim_facts.get("attempt_no",-1))==int(row["attempt_no"])
                        and claim_facts.get("request_hash")==row["request_hash"]
                        and int(claim_facts.get("fencing_token",-1))==int(row["fencing_token"])
                        and claim_facts.get("expires_at")==row["claim_expires_at"]
                        and row["attempt_status"]=="INTENT" and row["attempt_dispatched_at"] is None
                        and fence is not None and fence["state"]=="PREPARED"
                        and fence["claim_id"]==row["claim_id"] and fence["transport_started_at"] is None
                        and fence["acknowledged_at"] is None and fence["proof_hash"] is None
                        and fence["request_hash"]==row["request_hash"]
                        and int(fence["fencing_token"])==int(row["fencing_token"]))
                    if clean and row['authorization_source']=='native_conversation':
                        tx.execute("UPDATE qq_outbox SET status='CANCELLED',completed_at=? WHERE outbox_id=? AND status='CLAIMED'",(now,row['outbox_id']))
                        tx.execute("UPDATE qq_delivery_attempts SET status='PRE_DISPATCH_FAILED',error_code='NATIVE_EMISSION_CLAIM_EXPIRED',retry_class='never' WHERE attempt_id=? AND attempt_no=?",(row['attempt_id'],row['attempt_no']))
                        tx.execute("UPDATE qq_delivery_parts SET status='PRE_DISPATCH_FAILED',updated_at=? WHERE part_id=?",(now,row['part_id']))
                        tx.execute("UPDATE operations SET status='expired_cancelled',updated_at=? WHERE handle_id=? AND status='claimed'",(now,row['claim_id']))
                        result['cancelled_native']=result.get('cancelled_native',0)+1
                        event_type='delivery.claim.native_expired_cancelled'
                    elif clean:
                        changed=tx.execute("UPDATE qq_outbox SET status='READY',claimed_at=NULL,claim_id=NULL,claim_owner=NULL,claim_expires_at=NULL "
                            "WHERE outbox_id=? AND status='CLAIMED' AND claim_id=? AND claim_epoch=? AND claim_expires_at<=?",
                            (row["outbox_id"],row["claim_id"],row["claim_epoch"],now)).rowcount
                        if changed!=1:
                            raise QQDeliveryError("VERSION_CONFLICT","expired QQ claim changed concurrently",409)
                        tx.execute("UPDATE operations SET status='expired_requeued',updated_at=? WHERE handle_id=? AND status='claimed'",(now,row["claim_id"]))
                        result["requeued"]+=1; event_type="delivery.claim.expired_requeued"
                    else:
                        tx.execute("UPDATE qq_outbox SET status='DONE',completed_at=? WHERE outbox_id=? AND status='CLAIMED'",(now,row["outbox_id"]))
                        tx.execute("UPDATE qq_delivery_attempts SET status='UNKNOWN',observed_at=?,retry_class='unknown_side_effect' WHERE attempt_id=? AND attempt_no=?",(now,row["attempt_id"],row["attempt_no"]))
                        tx.execute("UPDATE qq_delivery_parts SET status='UNKNOWN',updated_at=? WHERE part_id=?",(now,row["part_id"]))
                        tx.execute("UPDATE qq_delivery_transport_fences SET state='UNKNOWN',updated_at=? WHERE attempt_id=? AND attempt_no=? AND state IN ('PREPARED','TRANSPORT_STARTED')",(now,row["attempt_id"],row["attempt_no"]))
                        if row["claim_id"]:
                            tx.execute("UPDATE operations SET status='unknown',updated_at=? WHERE handle_id=? AND status='claimed'",(now,row["claim_id"]))
                        result["unknown"]+=1; event_type="delivery.claim.expired_unknown"
                states={item[0] for item in tx.execute("SELECT status FROM qq_delivery_parts WHERE delivery_id=?",(row["delivery_id"],))}
                aggregate="DELIVERED" if states=={"APPLIED"} else "UNKNOWN" if "UNKNOWN" in states else "PARTIALLY_APPLIED" if "APPLIED" in states else "FAILED" if states<={"CONFIRMED_NOT_APPLIED","PRE_DISPATCH_FAILED"} else "DISPATCHING"
                tx.execute("UPDATE qq_deliveries SET status=?,version=version+1,updated_at=?,terminal_at=? WHERE delivery_id=?",
                    (aggregate,now,now if aggregate in {"DELIVERED","FAILED"} else None,row["delivery_id"]))
                tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()),principal.owner_scope,row["delivery_id"],row["part_id"],row["attempt_id"],event_type,
                     json.dumps({"claim_id":row["claim_id"],"claim_epoch":int(row["claim_epoch"]),"outbox_id":row["outbox_id"]},separators=(",",":")),now,row["claim_id"],row["claim_id"]))
            tx.commit()
        return result
    def record_human_reconciliation(self,principal,command,*,outcome,proof_hash,external_message_id=None,external_file_id=None):
        if not principal.is_operator or type(command) is not SupervisedProviderCommand or command.operation!="query_receipt" or outcome not in {"applied","confirmed_not_applied"} or type(proof_hash) is not str or len(proof_hash)!=64 or any(c not in "0123456789abcdefABCDEF" for c in proof_hash): raise QQDeliveryError("VALIDATION_ERROR","human reconciliation evidence is invalid")
        with self.store.connect() as tx: current=tx.execute("SELECT status,attempt_no,request_hash FROM qq_delivery_attempts WHERE attempt_id=? AND owner_scope=?",(command.attempt_id,principal.owner_scope)).fetchone(); claim=tx.execute("SELECT status FROM operations WHERE handle_id=? AND owner_scope=?",(command.claim_id,principal.owner_scope)).fetchone()
        if current is None or current["status"]!="UNKNOWN" or int(current["attempt_no"])!=command.attempt_no or current["request_hash"]!=command.request_hash or claim is None or claim["status"]!="consumed": raise QQDeliveryError("OUTCOME_UNKNOWN","only the exact UNKNOWN query may be reconciled",409)
        return self._record(principal,command,{"outcome":outcome,"provider_action":command.provider_action,"external_message_id":external_message_id,"external_file_id":external_file_id,"raw_response_hash":proof_hash.lower(),"request_hash":command.request_hash,"observed_at":_now()},"human_reconciliation",False)
    def _record(self,principal,c,r,source,apply):
        outcome=r["outcome"]; state={"applied":"APPLIED","confirmed_not_applied":"CONFIRMED_NOT_APPLIED","unknown":"UNKNOWN"}[outcome]; retry="safe" if state=="CONFIRMED_NOT_APPLIED" else "never" if state=="APPLIED" else "unknown_side_effect"
        public={"attempt_no":c.attempt_no,"business_key":c.business_key,"provider_action":r["provider_action"],"request_hash":r["request_hash"],"fencing_token":c.fencing_token,"outcome":outcome,"source":source,"raw_response_hash":r["raw_response_hash"],"observed_at":r["observed_at"],"external_message_id":r.get("external_message_id"),"external_file_id":r.get("external_file_id"),"segment_types":r.get("segment_types") or [],"target_group":r.get("target_group"),"provider_error_code":r.get("provider_error_code")}; now=_now(); receipt_id="qq-receipt-"+_hash([c.attempt_id,c.attempt_no,r["raw_response_hash"]])[:40]; event_id=str(uuid.uuid4())
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE"); tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",(event_id,principal.owner_scope,c.delivery_id,c.part_id,c.attempt_id,"delivery.receipt.observed" if apply else "delivery.reconciliation.evidence",json.dumps(public,separators=(",",":")),now,c.claim_id,c.claim_id))
            if apply:
                current=tx.execute("SELECT * FROM qq_delivery_attempts WHERE attempt_id=? AND owner_scope=?",(c.attempt_id,principal.owner_scope)).fetchone()
                if (current is None or int(current['attempt_no'])!=c.attempt_no
                        or current['delivery_id']!=c.delivery_id or current['part_id']!=c.part_id
                        or current['request_hash']!=c.request_hash or current['business_key']!=c.business_key):
                    raise QQDeliveryError('VERSION_CONFLICT','QQ receipt belongs to a stale attempt',409)
                if c.operation=='query_receipt':
                    query=tx.execute("SELECT * FROM qq_delivery_reconciliation_jobs WHERE attempt_id=? AND attempt_no=?",(c.attempt_id,c.attempt_no)).fetchone()
                    if (query is None or query['status']!='QUERYING' or query['claim_id']!=c.claim_id
                            or query['request_hash']!=c.request_hash or query['business_key']!=c.business_key):
                        raise QQDeliveryError('VERSION_CONFLICT','QQ receipt query was superseded',409)
                prior=tx.execute("SELECT outcome,raw_response_hash FROM qq_delivery_receipts WHERE attempt_id=?",(c.attempt_id,)).fetchone()
                resolving_unknown=(prior is not None and prior['outcome']=='unknown' and c.operation=='query_receipt')
                if prior is not None and not resolving_unknown and (prior["outcome"]!=outcome or prior["raw_response_hash"]!=r["raw_response_hash"]):
                    raise QQDeliveryError("VERSION_CONFLICT","authoritative QQ receipt changed concurrently",409)
                if resolving_unknown:
                    tx.execute("DELETE FROM qq_delivery_receipts WHERE attempt_id=? AND outcome='unknown'",(c.attempt_id,))
                tx.execute("INSERT INTO qq_delivery_receipts VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(attempt_id) DO NOTHING",(receipt_id,c.attempt_id,principal.owner_scope,outcome,r.get("external_message_id"),r.get("external_file_id"),state,r["raw_response_hash"],json.dumps(public,separators=(",",":")),r["observed_at"]))
                tx.execute("UPDATE qq_delivery_attempts SET status=?,observed_at=?,retry_class=? WHERE attempt_id=? AND attempt_no=?",(state,r["observed_at"],retry,c.attempt_id,c.attempt_no))
                fence_state={"APPLIED":"ACKNOWLEDGED","CONFIRMED_NOT_APPLIED":"CONFIRMED_NOT_APPLIED","UNKNOWN":"UNKNOWN"}[state]
                tx.execute("UPDATE qq_delivery_transport_fences SET state=?,acknowledged_at=?,proof_hash=?,updated_at=? WHERE attempt_id=? AND attempt_no=? AND request_hash=? AND fencing_token=?",
                    (fence_state,r["observed_at"] if state!="UNKNOWN" else None,r["raw_response_hash"],now,c.attempt_id,c.attempt_no,c.request_hash,c.fencing_token))
                if c.operation=="query_receipt":
                    job_state=("MANUAL_REVIEW" if r.get("manual_review") else "UNKNOWN"
                               if state=="UNKNOWN" else "RESOLVED")
                    tx.execute("UPDATE qq_delivery_reconciliation_jobs SET status=?,last_error=?,updated_at=? WHERE attempt_id=? AND attempt_no=? AND status='QUERYING' AND claim_id=?",
                        (job_state,"exact_query_unsupported" if job_state=="MANUAL_REVIEW" else None,now,c.attempt_id,c.attempt_no,c.claim_id))
                if c.protected_payload.get("kind")=="message":
                    tx.execute("UPDATE qq_delivery_parts SET status=?,external_message_id=?,external_file_id=?,"
                               "updated_at=? WHERE delivery_id=?",
                               (state,r.get("external_message_id"),r.get("external_file_id"),now,c.delivery_id))
                else:
                    tx.execute("UPDATE qq_delivery_parts SET status=?,external_message_id=?,external_file_id=?,updated_at=? WHERE part_id=?",(state,r.get("external_message_id"),r.get("external_file_id"),now,c.part_id))
                tx.execute("UPDATE qq_outbox SET status='DONE',completed_at=? WHERE part_id=? AND attempt_no=?",(now,c.part_id,c.attempt_no))
                if c.protected_payload.get("kind")=="message":
                    stage_state={"APPLIED":"RELEASED","CONFIRMED_NOT_APPLIED":"READY","UNKNOWN":"QUARANTINED"}[state]
                    tx.execute("UPDATE qq_delivery_staging SET status=?,updated_at=? WHERE delivery_id=? "
                               "AND owner_scope=? AND (status='RESERVED' OR (status='QUARANTINED' AND ?='query_receipt'))",
                               (stage_state,now,c.delivery_id,principal.owner_scope,c.operation))
                elif c.protected_payload.get("kind") not in {"text","native_message","native_file"}:
                    stage_state={"APPLIED":"RELEASED","CONFIRMED_NOT_APPLIED":"READY","UNKNOWN":"QUARANTINED"}[state]
                    tx.execute("UPDATE qq_delivery_staging SET status=?,updated_at=? WHERE part_id=? "
                               "AND owner_scope=? AND (status='RESERVED' OR (status='QUARANTINED' AND ?='query_receipt'))",
                               (stage_state,now,c.part_id,principal.owner_scope,c.operation))
                states={x[0] for x in tx.execute("SELECT status FROM qq_delivery_parts WHERE delivery_id=?",(c.delivery_id,))}; aggregate="DELIVERED" if states=={"APPLIED"} else "UNKNOWN" if "UNKNOWN" in states else "PARTIALLY_APPLIED" if "APPLIED" in states else "FAILED" if states<={"CONFIRMED_NOT_APPLIED","PRE_DISPATCH_FAILED"} else "DISPATCHING"; tx.execute("UPDATE qq_deliveries SET status=?,version=version+1,updated_at=?,terminal_at=? WHERE delivery_id=?",(aggregate,now,now if aggregate in {"DELIVERED","FAILED"} else None,c.delivery_id))
            tx.commit()
        return {"evidence_event_id":event_id,"attempt_id":c.attempt_id,"outcome":outcome,"automatic_real_provider_calls":0}
    @staticmethod
    def _normalize(c,s):
        if not isinstance(s,Mapping) or s.get("outcome") not in {"applied","confirmed_not_applied","unknown"}: raise QQDeliveryError("PROVIDER_UNAVAILABLE","provider receipt outcome is invalid",503)
        if s.get("attempt_id")!=c.attempt_id or s.get("delivery_id")!=c.delivery_id or s.get("part_id")!=c.part_id or s.get("request_hash")!=c.request_hash or s.get("fencing_token")!=c.fencing_token: raise QQDeliveryError("VERSION_CONFLICT","provider receipt identity is stale",409)
        raw=s.get("raw_response_hash")
        if type(raw) is not str or len(raw)!=64: raise QQDeliveryError("PROVIDER_UNAVAILABLE","provider receipt hash is invalid",503)
        segment_types=s.get("segment_types") or []
        if (type(segment_types) is not list or len(segment_types)>max(66,len(c.protected_payload.get("segments",[])))
                or any(type(value) is not str or value not in {"reply","at","text","image","record","file","face","poke","forward","share"}
                       for value in segment_types)):
            raise QQDeliveryError("PROVIDER_UNAVAILABLE","provider segment evidence is invalid",503)
        target_group=s.get("target_group")
        if target_group is not None and target_group!=c.recipient_ref:
            raise QQDeliveryError("VERSION_CONFLICT","provider recipient evidence is stale",409)
        return {"outcome":s["outcome"],"provider_action":str(s.get("provider_action") or c.provider_action),"external_message_id":s.get("external_message_id"),"external_file_id":s.get("external_file_id"),"segment_types":segment_types,"target_group":target_group,"raw_response_hash":raw,"request_hash":c.request_hash,"observed_at":str(s.get("observed_at") or _now())}
    def _endpoint_id(self,delivery_id,owner_scope):
        with self.store.connect() as tx: row=tx.execute("SELECT endpoint_id FROM qq_deliveries WHERE delivery_id=? AND owner_scope=?",(delivery_id,owner_scope)).fetchone()
        if row is None: raise QQDeliveryError("NOT_FOUND","QQ delivery was not found",404)
        return str(row["endpoint_id"])

__all__=["QQProviderPort","SupervisedOneBotProvider","SupervisedProviderCommand","SupervisedQQProviderWorker",
         "qq_provider_authorized"]
