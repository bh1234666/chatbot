"""Evidence helpers invoked only by original Runtime and Continuation owners.

No scheduler, provider call, tool replay, table, or independent transaction owner.
"""
import hashlib
import json
from datetime import datetime, timezone


ERRORS = frozenset({'PROCESS_EXECUTION_FAILED','FETCH_ENDPOINT_UNAVAILABLE','FETCH_FAILED',
    'OCR_ENDPOINT_UNAVAILABLE','TTS_ENDPOINT_UNAVAILABLE','COMPILER_ENDPOINT_UNAVAILABLE',
    'TOOL_TIMEOUT','TOOL_BACKOFF_ACTIVE','TOOL_HEALTH_CIRCUIT_OPEN'})
UNRESOLVED = frozenset({'UNKNOWN','DISPATCHED','LOST','INTENT'})


def _hash(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _scope(connection, handle_id, owner_scope, principal_id, *, recovering=False):
    task = connection.execute('SELECT t.* FROM agent_tasks t JOIN agent_task_execution_bindings b '
        'ON b.deployment_id=t.deployment_id AND b.owner_scope=t.owner_scope AND b.task_id=t.task_id '
        "WHERE t.task_id=? AND t.owner_scope=? AND b.execution_owner='native'",(handle_id,owner_scope)).fetchone()
    contract = connection.execute('SELECT * FROM task_contracts WHERE handle_id=? AND owner_scope=?',
        (handle_id,owner_scope)).fetchone()
    actor = connection.execute('SELECT status,capabilities_json FROM principals WHERE principal_id=? AND owner_scope=?',
        (principal_id,owner_scope)).fetchone()
    if task is None or task['state'] not in ({'RUNNING','WAITING_EVENT'} if recovering else {'RUNNING'}) or contract is None or actor is None or actor['status'] != 'ACTIVE':
        return None
    if task['deadline'] and task['deadline'] <= datetime.now(timezone.utc).isoformat().replace('+00:00','Z'):
        return None
    goal = None
    if task['goal_id']:
        goal = connection.execute('SELECT g.state,g.current_revision,r.objective_json FROM persistent_goals g '
            'JOIN persistent_goal_revisions r ON r.deployment_id=g.deployment_id AND r.owner_scope=g.owner_scope '
            'AND r.goal_id=g.goal_id AND r.revision=g.current_revision WHERE g.goal_id=? AND g.owner_scope=?',
            (task['goal_id'],owner_scope)).fetchone()
        if goal is None or goal['state'] != 'ACTIVE' or goal['current_revision'] != task['goal_revision']:
            return None
    return {'contract_sha256':_hash(dict(contract)), 'actor_capabilities_sha256':_hash(actor['capabilities_json']),
        'goal_revision':task['goal_revision'], 'goal_source_sha256':_hash(dict(goal)) if goal is not None else None,
        'capability_ceiling_sha256':_hash(task['capability_ceiling_json'])}


def _safe_effects(connection, handle_id, owner_scope, facts):
    if any(f.get('side_effect_state') in UNRESOLVED or f.get('status') == 'unknown' for f in facts):
        return False
    return connection.execute("SELECT 1 FROM tool_executions WHERE handle_id=? AND owner_scope=? "
        "AND status IN ('INTENT','DISPATCHED','LOST','UNKNOWN') LIMIT 1",(handle_id,owner_scope)).fetchone() is None


def _failure_events(connection, handle_id, owner_scope, batch, messages):
    selected = []
    for fact in batch:
        if fact.get('status') != 'failed' or fact.get('error_code') not in ERRORS:
            continue
        if (fact.get('side_effect_state') != 'NOT_DISPATCHED' or fact.get('execution_id')
                or fact.get('receipts') or (fact.get('usage') or {}).get('side_effect') != 'none'):
            continue
        rows = connection.execute("SELECT event_id,payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type='agent_runtime.native_tool_observed' AND json_extract(payload_json,'$.fact.attempt_id')=?",
            (handle_id,fact.get('attempt_id'))).fetchall()
        if len(rows) != 1:
            continue
        value = json.loads(rows[0]['payload_json'])
        observed = [m for m in messages if m.get('role') == 'tool' and m.get('tool_call_id') == fact.get('call_id')]
        if len(observed) != 1:continue
        try:
            content=json.loads(observed[0]['content']);error=(content.get('content') or {}).get('error') or {}
        except (ValueError,TypeError):continue
        if (value.get('owner_scope') != owner_scope or value.get('fact') != fact
                or error.get('retryable') is not True or error.get('code') != fact['error_code']):
            continue
        health = connection.execute('SELECT * FROM tool_health WHERE tool_id=? AND owner_scope=?',
            (fact['tool_id'],owner_scope)).fetchone()
        if health is None or health['state'] not in {'DEGRADED','OPEN_CIRCUIT'} or not health['backoff_until']:
            continue
        try:
            deadline = datetime.fromisoformat(health['backoff_until'].replace('Z','+00:00'))
            if deadline <= datetime.now(timezone.utc):continue
        except (ValueError,TypeError):continue
        selected.append({'event_id':rows[0]['event_id'],'event_sha256':_hash(value),
            'attempt_id':fact['attempt_id'],'tool_id':fact['tool_id'],'until':health['backoff_until'],
            'call_id':fact['call_id'],'message_sha256':_hash(observed[0])})
    return selected


def suspend_native_batch(runtime, principal, handle_id, epoch, checkpoint, batch):
    from .domain import DomainFault, utc_now
    from .runtime_ownership import assert_current
    store=runtime.store
    with store._write_lock, store.connect() as connection:
        connection.execute('BEGIN IMMEDIATE');assert_current(store,connection,handle_id,epoch=epoch)
        scope=_scope(connection,handle_id,principal.owner_scope,principal.principal_id)
        if scope is None or not _safe_effects(connection,handle_id,principal.owner_scope,checkpoint['completed_tools']):
            return None
        failures=_failure_events(connection,handle_id,principal.owner_scope,batch,checkpoint['messages'])
        if not failures:return None
        count=connection.execute("SELECT COUNT(*) FROM domain_events WHERE correlation_id=? "
            "AND event_type='runtime.tool_health_backoff_waiting' AND json_extract(payload_json,'$.owner_scope')=?",
            (handle_id,principal.owner_scope)).fetchone()[0]
        if count >= 2:
            raise DomainFault(409,'TOOL_HEALTH_BACKOFF_EXHAUSTED','availability',
                'Two original automatic tool-health waits were already consumed',retryable=True)
        marker={'version':1,'owner_scope':principal.owner_scope,'principal_id':principal.principal_id,
            'activation_epoch':epoch,'wait_number':count+1,'until':max(f['until'] for f in failures),
            'failures':failures,'source_binding':scope,'completed_tools_sha256':_hash(checkpoint['completed_tools'])}
        guidance={'role':'system','content':json.dumps({'tool_health_backoff':{
            'until':marker['until'],'wait_number':marker['wait_number'],
            'instruction':'The original owner paused until this tool health deadline. The failed producer did not dispatch. '
                'On this resumed turn inspect the original error and choose the next call or a different strategy; '
                'no tool call was automatically replayed. Do not claim a successful result without original evidence.'}},ensure_ascii=False)}
        checkpoint={**checkpoint,'tool_health_backoff':marker,'messages':[*checkpoint['messages'],guidance]}
        # The saved failed call is evidence only; no pending_tool_call is admitted.
        if not runtime.dispatcher.checkpoint(principal,handle_id,epoch,'tool_health_backoff',checkpoint,connection=connection):
            raise DomainFault(409,'OPERATION_COMMIT_FENCE_STALE','concurrency','Backoff checkpoint changed')
        error={'code':'TOOL_HEALTH_BACKOFF_WAIT','category':'availability','message':'Waiting for original tool health backoff before the next model turn',
            'retryable':True,'details':{'until':marker['until'],'wait_number':marker['wait_number'],'tool_replay':False}}
        if not store.set_operation(handle_id,'waiting',error=error,expected_activation_epoch=epoch,connection=connection):
            raise DomainFault(409,'OPERATION_COMMIT_FENCE_STALE','concurrency','Backoff operation changed')
        store._append_event(connection,'chain:'+handle_id,'runtime.tool_health_backoff_waiting',principal.principal_id,marker,correlation_id=handle_id)
    store.append_operation_event(handle_id,'waiting',{'reason':'TOOL_HEALTH_BACKOFF_WAIT','until':marker['until'],'retryable':True})
    return marker['until']


def recovery_state(store, connection, handle_id):
    blocked={'state':'blocked'}
    row=connection.execute('SELECT o.owner_scope,o.status,o.error_json,c.activation_epoch,c.stage,c.checkpoint_json '
        'FROM operations o JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope '
        'WHERE o.handle_id=?',(handle_id,)).fetchone()
    if row is None or row['stage'] != 'tool_health_backoff':return {'state':'not_applicable'}
    if row['status'] != 'waiting' or json.loads(row['error_json'] or '{}').get('code') != 'TOOL_HEALTH_BACKOFF_WAIT':return blocked
    try:
        checkpoint=json.loads(row['checkpoint_json']);marker=checkpoint['tool_health_backoff']
        if (marker['owner_scope'] != row['owner_scope'] or marker['activation_epoch'] != row['activation_epoch']
                or not 1 <= marker['wait_number'] <= 2
                or marker['completed_tools_sha256'] != _hash(checkpoint['completed_tools'])):return blocked
        event=connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type='runtime.tool_health_backoff_waiting' ORDER BY stream_seq DESC LIMIT 1",(handle_id,)).fetchone()
        if event is None or json.loads(event[0]) != marker:return blocked
        if _scope(connection,handle_id,row['owner_scope'],marker['principal_id'],recovering=True) != marker['source_binding']:return blocked
        if not _safe_effects(connection,handle_id,row['owner_scope'],checkpoint['completed_tools']):return blocked
        until=marker['until']
        for failure in marker['failures']:
            observed=[m for m in checkpoint['messages'] if m.get('role') == 'tool' and m.get('tool_call_id') == failure['call_id']]
            if len(observed) != 1 or _hash(observed[0]) != failure['message_sha256']:return blocked
            fact=connection.execute('SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=?',
                (failure['event_id'],handle_id)).fetchone()
            if fact is None or _hash(json.loads(fact[0])) != failure['event_sha256']:return blocked
            health=connection.execute('SELECT state,backoff_until FROM tool_health WHERE tool_id=? AND owner_scope=?',
                (failure['tool_id'],row['owner_scope'])).fetchone()
            if health is None:return blocked
            if health['state'] in {'DEGRADED','OPEN_CIRCUIT'} and health['backoff_until']:
                until=max(until,health['backoff_until'])
        deadline=datetime.fromisoformat(until.replace('Z','+00:00'))
        if deadline > datetime.now(timezone.utc):return {'state':'waiting','until':until}
        return {'state':'ready','until':until}
    except (ValueError,TypeError,KeyError):return blocked
