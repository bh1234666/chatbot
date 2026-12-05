"""Validate original wake events as internal controls, never QQ participant input."""
import hashlib
import json
from datetime import datetime,timezone
from .domain import DomainFault
from . import runtime_ownership


def observed_now():
    return datetime.now(timezone.utc)


def validate_wake_control(store,db,principal,handle_id,event_id):
    def denied():
        raise DomainFault(409,'CONTINUATION_WAKE_RECEIPT_INVALID','concurrency',
            'Original wake control is expired, consumed, or no longer bound')
    event=db.execute("SELECT * FROM domain_events WHERE event_id=? AND event_type='wake.fired'",(event_id,)).fetchone()
    binding=db.execute('SELECT * FROM continuation_runtime_bindings WHERE handle_id=? AND owner_scope=? AND deployment_id=?',
        (handle_id,principal.owner_scope,store.deployment_id)).fetchone()
    if event is None or binding is None:denied()
    payload=json.loads(event['payload_json']);receipt=payload.get('runtime_control') or {}
    node=db.execute('SELECT * FROM continuation_nodes WHERE node_id=? AND owner_scope=?',
        (binding['node_id'],principal.owner_scope)).fetchone()
    wake=db.execute('SELECT * FROM continuation_wakes WHERE wake_id=?',(payload.get('wake_id'),)).fetchone()
    checkpoint=db.execute('SELECT activation_epoch FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
        (handle_id,principal.owner_scope)).fetchone()
    lease=runtime_ownership.read(store,db,handle_id)
    if (node is None or wake is None or checkpoint is None or lease is None
            or principal.principal_id!=binding['principal_id'] or principal.principal_type!=binding['principal_type']
            or event['stream_id']!='chain:'+binding['chain_id']
            or node['state']!='READY' or binding['status'] not in ('READY','CONSUMING')
            or wake['status']!='FIRED' or wake['wake_id']!=binding['wake_id'] or wake['node_id']!=binding['node_id']
            or payload.get('node_id')!=binding['node_id'] or receipt.get('operation_id')!=handle_id
            or receipt.get('owner_scope')!=principal.owner_scope
            or receipt.get('node_activation_epoch')!=node['activation_epoch']
            or receipt.get('runtime_activation_epoch')!=checkpoint['activation_epoch']
            or receipt.get('execution_token_sha256')!=hashlib.sha256(binding['execution_token'].encode()).hexdigest()
            or lease['execution_token']!=binding['execution_token'] or runtime_ownership.live(lease)
            or lease['status']=='REVOKED'):denied()
    try:
        if datetime.fromisoformat(receipt['expires_at'].replace('Z','+00:00'))<=observed_now():denied()
    except (KeyError,TypeError,ValueError):denied()
    if db.execute("SELECT 1 FROM domain_events WHERE correlation_id=? AND event_type='continuation.runtime_wake_control_admitted' "
            "AND json_extract(payload_json,'$.wake_event_id')=? LIMIT 1",(handle_id,event_id)).fetchone():denied()
    return {'wake_event_id':event_id,'wake_id':wake['wake_id'],'waker_id':event['actor_id'],
        'waker_type':receipt['waker_type'],'execution_actor_id':principal.principal_id,
        'source':'continuation_wake','participant_input':False}
