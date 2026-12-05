"""Nonterminal output owned by the current Runtime and automatic QQ delivery.

This module has no worker, provider, scheduler or alternate conversation state.
The registered intent tool commits a choice; the common delivery owner sends it.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json

from .domain import DomainFault, Principal, future, utc_now


TOOL_ID = 'conversation.progress_intent'


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def descriptor():
    return {'type':'function','function':{'name':TOOL_ID,
        'description':'Optionally commit an explicit public QQ utterance while the current task continues. Use only a current owner-provided opportunity. This records an intent, not successful delivery or task completion. Silence and continued work are valid. Do not report planned tools as already executed.',
        'parameters':{'type':'object','required':['opportunity_id','text'],'properties':{
            'opportunity_id':{'type':'string'},'text':{'type':'string','minLength':1}},'additionalProperties':False}}}


def ensure_schema(connection):
    columns={row[1] for row in connection.execute('PRAGMA table_info(qq_runtime_feedback)')}
    for name,kind in [
        ('owner_scope','TEXT'),('endpoint_id','TEXT'),('group_id','TEXT'),('archive_id','TEXT'),
        ('emission_key','TEXT'),('activation_epoch','INTEGER'),('fence_json','TEXT'),
        ('plan_json',"TEXT NOT NULL DEFAULT '{}'"),('result_json',"TEXT NOT NULL DEFAULT '{}'"),
        ('receipt_json',"TEXT NOT NULL DEFAULT '{}'"),('mention_json',"TEXT NOT NULL DEFAULT '[]'"),
        ('updated_at','TEXT')]:
        if name not in columns:
            connection.execute(f'ALTER TABLE qq_runtime_feedback ADD COLUMN {name} {kind}')
    connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS qq_feedback_emission_identity ON qq_runtime_feedback(owner_scope,handle_id,activation_epoch,emission_key)')


def checkpoint(connection,principal,handle_id):
    row=connection.execute('SELECT activation_epoch,checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
        (handle_id,principal.owner_scope)).fetchone()
    if row is None:
        return None,None
    return row,json.loads(row['checkpoint_json'])


def policy(surface,connection,principal,handle_id):
    row=connection.execute('SELECT i.*,e.configuration_json,e.owner_scope endpoint_owner FROM qq_inbox i JOIN endpoints e ON e.endpoint_id=i.endpoint_id WHERE i.handle_id=? AND i.owner_scope=?',
        (handle_id,principal.owner_scope)).fetchone()
    if not row:
        return None
    payload=json.loads(row['payload_json'] or '{}')
    group=str(payload.get('group_id') or '')
    config=json.loads(row['configuration_json'])
    binding=surface._participation_binding(row['endpoint_id'],group,row['endpoint_owner'])
    if not binding or config.get('outbound_enabled') is not True or payload.get('recalled') is True:
        return None
    group_policy=surface._group_policy(group)
    mode=group_policy.get('feedback_mode')
    if mode not in {'social','task'}:
        return None
    archive=connection.execute('SELECT persona_id,persona_version FROM qq_archives WHERE archive_id=?',(binding['active_archive_id'],)).fetchone()
    if archive is None or not principal.owner_scope.endswith('/archive:'+str(binding['active_archive_id'])):
        return None
    persona=connection.execute('SELECT parameters_json FROM persona_records_v2 WHERE persona_id=? AND version=? UNION ALL SELECT parameters_json FROM persona_published_versions_v2 WHERE persona_id=? AND version=? LIMIT 1',
        (archive['persona_id'],archive['persona_version'],archive['persona_id'],archive['persona_version'])).fetchone()
    params=json.loads(persona['parameters_json'] or '{}') if persona else {}
    if params.get('intermediate_feedback') is not True or params.get('intermediate_feedback_dispatch') != 'main_model':
        return None
    return {'mode':mode,'received_at':row['received_at'],'endpoint_id':row['endpoint_id'],
            'group_id':group,'archive_id':binding['active_archive_id'],
            'persona_id':archive['persona_id'],'persona_version':archive['persona_version'],
            'persona_parameters_sha256':digest(params)}


def source_fence(surface,connection,principal,handle_id,body,epoch):
    interrupts=getattr(surface.runtime,'interrupt_service',None)
    if interrupts is None:
        return None
    window=interrupts.input_window(principal,handle_id,connection=connection)
    if not window or window['phase']!='EXECUTING' or not interrupts.input_dispatch_allowed(principal,handle_id,epoch,connection=connection):
        return None
    operation=connection.execute('SELECT status FROM operations WHERE handle_id=? AND owner_scope=?',(handle_id,principal.owner_scope)).fetchone()
    if not operation or operation['status']!='running':
        return None
    projection=body.get('_qq_effective_input')
    if not isinstance(projection,dict) or not projection.get('projection_sha256'):
        return None
    return {'activation_epoch':epoch,'input_version':window['version'],'model_input_seq':window['model_input_seq'],
            'projection_sha256':projection['projection_sha256']}


def opportunity(surface,principal,handle_id,body,epoch,iteration,completed_tools):
    if body.get('channel')!='qq' or (body.get('envelope') or {}).get('patrol_action')=='REPEAT_PLUS_ONE':
        return None
    evidence=[{k:v for k,v in fact.items() if k in {'call_id','tool_id','canonical_tool_id','status','receipt_count','receipts','evidence_refs','side_effect_state'}}
              for fact in completed_tools if fact.get('tool_id')!=TOOL_ID and fact.get('status')=='ok']
    if not evidence:
        return None
    with surface.store.connect() as connection:
        connection.execute('BEGIN')
        current=policy(surface,connection,principal,handle_id)
        fence=source_fence(surface,connection,principal,handle_id,body,epoch)
        if not current or not fence:
            return None
        previous=connection.execute('SELECT created_at,plan_json FROM qq_runtime_feedback WHERE handle_id=? ORDER BY created_at DESC',(handle_id,)).fetchall()
        if any(json.loads(r['plan_json'] or '{}').get('progress_evidence_sha256')==digest(evidence) for r in previous):
            return None
        now=datetime.now(timezone.utc)
        try:
            age=(now-datetime.fromisoformat(current['received_at'].replace('Z','+00:00'))).total_seconds()
            gap=(now-datetime.fromisoformat(previous[0]['created_at'].replace('Z','+00:00'))).total_seconds() if previous else None
        except (ValueError,TypeError):
            return None
        if len(previous)>=3 or age<(20 if current['mode']=='social' else 45) or gap is not None and gap<(45 if current['mode']=='social' else 90):
            return None
    material={'handle_id':handle_id,'owner_scope':principal.owner_scope,'fence':fence,'iteration':iteration,'evidence_sha256':digest(evidence),'binding':current}
    return {**material,'opportunity_id':'qq-progress-opportunity-'+digest(material)[:32],
            'observed_tool_facts':evidence,'instruction':'可选择自然地向群友说一句有用的进展，也可不说并继续工作。只有显式调用当前 progress_intent 才是公开发言；工具选择不是执行成功，历史语料不是本次完成证据。不要解释自己在播报进度。'}


def offered(dispatcher,principal,handle_id):
    surface=getattr(dispatcher,'qq_progress_surface',None)
    if surface is None:
        return None
    with dispatcher.store.connect() as connection:
        row,document=checkpoint(connection,principal,handle_id)
        if row is None:
            return None
        body=document.get('body') or {}
        offer=body.get('_qq_progress_opportunity')
        if not isinstance(offer,dict) or offer.get('handle_id')!=handle_id or offer.get('owner_scope')!=principal.owner_scope:
            return None
        if policy(surface,connection,principal,handle_id)!=offer.get('binding'):
            return None
        if source_fence(surface,connection,principal,handle_id,body,row['activation_epoch'])!=offer.get('fence'):
            return None
        return offer


def persist_intent(surface,connection,principal,handle_id,body,result,plan,emission,row,binding,status):
    offer=body.get('_qq_progress_opportunity') or {}
    if emission['opportunity_id']!=offer.get('opportunity_id'):
        raise DomainFault(409,'QQ_PROGRESS_OPPORTUNITY_STALE','concurrency','Progress opportunity changed')
    if source_fence(surface,connection,principal,handle_id,body,offer['fence']['activation_epoch'])!=offer['fence']:
        raise DomainFault(409,'QQ_PROGRESS_FENCE_STALE','concurrency','Progress source changed')
    if policy(surface,connection,principal,handle_id)!=offer.get('binding'):
        raise DomainFault(409,'QQ_PROGRESS_POLICY_STALE','concurrency','Progress policy changed')
    if plan.get('input_target') is None or not surface._qq_delivery_target_valid(connection,principal,handle_id,body,plan['input_target']):
        raise DomainFault(409,'QQ_EFFECTIVE_INPUT_TARGET_STALE','concurrency','Progress target changed')
    emission_key=emission['opportunity_id']
    emission_id='qq-emission-'+digest([principal.owner_scope,handle_id,offer['fence']['activation_epoch'],emission_key])[:40]
    plan={**plan,'progress_evidence_sha256':offer['evidence_sha256'],'progress_policy_binding':offer['binding']}
    output=result['output'];output_hash=hashlib.sha256(output.encode()).hexdigest()
    prior=connection.execute('SELECT message_hash FROM qq_runtime_feedback WHERE feedback_id=?',(emission_id,)).fetchone()
    if prior:
        if prior['message_hash']!=output_hash:
            raise DomainFault(409,'QQ_PROGRESS_INTENT_CONFLICT','conflict','Emission identity has a different utterance')
        return True
    now=utc_now()
    connection.execute('INSERT INTO qq_runtime_feedback(feedback_id,handle_id,stage,status,message_hash,message_text,provider_message_id,error_code,created_at,owner_scope,endpoint_id,group_id,archive_id,emission_key,activation_epoch,fence_json,plan_json,result_json,receipt_json,mention_json,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (emission_id,handle_id,'r3.public_emission',status,output_hash,output,None,None,now,principal.owner_scope,row['endpoint_id'],str(row['group_id']) if 'group_id' in row else str(json.loads(row['payload_json'])['group_id']),binding['active_archive_id'],emission_key,offer['fence']['activation_epoch'],json.dumps(offer['fence']),json.dumps(plan,ensure_ascii=False),json.dumps(result,ensure_ascii=False),'{}',json.dumps(plan['mention_targets']),now))
    surface.store._append_event(connection,f'chain:{handle_id}','qq.progress_emission_committed',principal.principal_id,
        {'emission_id':emission_id,'opportunity_id':emission_key,'output_hash':output_hash,'fence':offer['fence']},correlation_id=handle_id)
    return True


def commit(dispatcher,principal,handle_id,arguments,tool_call):
    if not isinstance(arguments,dict) or set(arguments)!={'opportunity_id','text'} or not isinstance(arguments['opportunity_id'],str) or not isinstance(arguments['text'],str) or not arguments['text'].strip():
        raise DomainFault(422,'QQ_PROGRESS_ARGUMENTS_INVALID','validation','Progress intent requires an opportunity and nonempty text')
    # Replay reads the immutable intent even after the model opportunity expires.
    # It cannot create another send or revive a cancelled/unknown emission.
    with dispatcher.store.connect() as connection:
        prior=connection.execute('SELECT feedback_id,message_hash,status FROM qq_runtime_feedback WHERE owner_scope=? AND handle_id=? AND emission_key=?',
            (principal.owner_scope,handle_id,arguments['opportunity_id'])).fetchone()
    if prior is not None:
        if prior['message_hash']!=hashlib.sha256(arguments['text'].encode()).hexdigest():
            raise DomainFault(409,'QQ_PROGRESS_INTENT_CONFLICT','conflict','Emission identity has a different utterance')
        return intent_receipt(prior['feedback_id'],prior['status'])
    offer=offered(dispatcher,principal,handle_id)
    if offer is None or arguments['opportunity_id']!=offer['opportunity_id']:
        raise DomainFault(409,'QQ_PROGRESS_OPPORTUNITY_STALE','concurrency','No current progress opportunity')
    surface=dispatcher.qq_progress_surface
    with dispatcher.store.connect() as connection:
        _,document=checkpoint(connection,principal,handle_id)
    body=document['body']
    from .qq_runtime_delivery import prepare_runtime_output
    prepared=prepare_runtime_output(surface,handle_id,principal,body,{'output':arguments['text'],'progress_emission':True},emission={'opportunity_id':offer['opportunity_id']})
    if prepared.get('delivery',{}).get('status') not in {'QUEUED','DISABLED'}:
        return {'status':'ok','canonical_tool_id':TOOL_ID,'content':{'intent_status':'not_committed','delivery':prepared.get('delivery'),'task_completed':False}}
    emission_id='qq-emission-'+digest([principal.owner_scope,handle_id,offer['fence']['activation_epoch'],offer['opportunity_id']])[:40]
    return intent_receipt(emission_id,prepared['delivery']['status'])


def intent_receipt(emission_id,status):
    return {'status':'ok','canonical_tool_id':TOOL_ID,'content':{'intent_status':'committed','emission_id':emission_id,
        'delivery_status':status,'task_completed':False},'evidence_refs':[],'receipts':[]}



def valid_emission(surface,connection,row):
    principal=Principal('qq-progress','service','qq-progress',row['owner_scope'],(),'',future(60))
    checkpoint_row,document=checkpoint(connection,principal,row['handle_id'])
    if not checkpoint_row:
        return False
    fence=json.loads(row['fence_json'] or '{}')
    return bool(fence and policy(surface,connection,principal,row['handle_id'])==json.loads(row['plan_json'] or '{}').get('progress_policy_binding') and
                source_fence(surface,connection,principal,row['handle_id'],document.get('body') or {},row['activation_epoch'])==fence)


def drain(surface,principal,handle_id):
    from .qq_runtime_delivery import deliver_emission
    with surface.store.connect() as connection:
        pending=connection.execute("SELECT feedback_id FROM qq_runtime_feedback WHERE handle_id=? AND owner_scope=? AND status='QUEUED' ORDER BY created_at,feedback_id",(handle_id,principal.owner_scope)).fetchall()
    for row in pending:
        deliver_emission(surface,handle_id,emission_id=row['feedback_id'])
    with surface.store.connect() as connection:
        rows=connection.execute("SELECT feedback_id,status,receipt_json FROM qq_runtime_feedback WHERE handle_id=? AND owner_scope=? AND emission_key IS NOT NULL ORDER BY created_at,feedback_id",(handle_id,principal.owner_scope)).fetchall()
    return [{'emission_id':r['feedback_id'],'delivery_status':r['status'],'observed_delivery':json.loads(r['receipt_json'] or '{}').get('delivery'),
             'task_completion_evidence':False,'blind_retry':False} for r in rows]


def recover(surface):
    with surface.store._write_lock,surface.store.connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        rows=connection.execute("SELECT * FROM qq_runtime_feedback WHERE status IN ('INTENT','DISPATCHING')").fetchall()
        for row in rows:
            from .qq_runtime_delivery import recover_native_projection
            if recover_native_projection(surface,connection,row,progress=True):
                continue
            connection.execute("UPDATE qq_runtime_feedback SET status='UNKNOWN',error_code='PROCESS_LOST_AFTER_DISPATCH_START',updated_at=? WHERE feedback_id=?",(utc_now(),row['feedback_id']))
        return len(rows)
