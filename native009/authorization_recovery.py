"""Versioned bug fix in the original graph recovery owner, not a completion bypass.

The vendor snapshot is immutable. This installation replaces only its hash-pinned
recover_interrupted_batch method with the same body plus an authenticated WAITING
process-result branch. Original admission, dispatch, graph apply and proof remain.
"""
import hashlib
import inspect
import json
from pathlib import Path
import textwrap

SOURCE_SHA256 = '4b744288f790e59df6ac6c22d4c297d8c20d196c38723e4fd504e61ab1ed31a0'


def verified_authorization_resume(port, tx, task_id, binding, index, node, fact, claim):
    from src.adapters.sqlite.v5_runtime.native_tool_evidence import verified_tool_exchange
    scope = port.adapter.owner_scope
    if (node['state'] != 'WAITING' or fact.get('tool_id') != 'process.run'
            or fact.get('status') != 'ok' or fact.get('side_effect_state') != 'RECEIPT_PRESENT'
            or not fact.get('execution_id') or claim['activation_epoch'] <= binding['activation_epoch']):
        return None
    # The original recovery method has already authenticated the current claim,
    # exact batch and contract. Rebind the old waiting observation to that plan.
    ref = str(node['result_ref'] or '')
    if not ref.startswith('native-tool-event:'):
        return None
    waiting_id = ref.split(':', 1)[1]
    rows = tx.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
        "AND event_type='agent_runtime.native_tool_observed'", (waiting_id, task_id)).fetchall()
    if len(rows) != 1:
        return None
    observed = json.loads(rows[0][0]); prior = observed.get('fact') or {}
    expected = {'task_id': task_id, 'owner_scope': scope, 'activation_epoch': binding['activation_epoch'],
        'graph_id': binding['graph_id'], 'graph_version': binding['graph_version'], 'node_id': f'call-{index}'}
    if (any(observed.get(k) != v for k, v in expected.items())
            or prior.get('status') != 'waiting' or prior.get('tool_id') != 'process.run'
            or prior.get('error_code') != 'PROCESS_AUTHORIZATION_PENDING'
            or prior.get('side_effect_state') != 'NOT_DISPATCHED'
            or prior.get('execution_id') or prior.get('receipts')
            or prior.get('call_id') != fact.get('call_id')):
        return None
    task = tx.execute('SELECT goal_revision FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?',
        (port.adapter.deployment_id, scope, task_id)).fetchone()
    if task is None or task[0] != binding['goal_revision']:
        return None
    before = verified_tool_exchange(tx, task_id, scope, prior)
    after = verified_tool_exchange(tx, task_id, scope, fact)
    if (before is None or after is None or before['call'] != binding['tool_calls'][index]
            or not port.durable_fact(tx, task_id, scope, fact)):
        return None
    requests = tx.execute('SELECT * FROM process_authorization_requests WHERE handle_id=? AND owner_scope=? '
        'AND tool_call_id=?', (task_id, scope, fact['call_id'])).fetchall()
    if len(requests) != 1 or requests[0]['status'] != 'APPROVED':
        return None
    auth = requests[0]; authorized_call = json.loads(auth['tool_call_json'])
    if after['call'] != authorized_call:
        return None
    args = json.loads(authorized_call['function']['arguments'])
    original_args = json.loads(before['call']['function']['arguments'])
    selector = json.loads(auth['selector_json'])
    if (authorized_call['id'] != before['call']['id']
            or authorized_call['function']['name'] != before['call']['function']['name']
            or args != json.loads(auth['arguments_json']) or not original_args.get('argv')):
        return None
    # Only fields supplied by the original authorization owner may differ.
    expected_args = {**original_args, 'target': auth['target'], 'cwd': auth['cwd'],
        'argv': [auth['target'], *original_args['argv'][1:]], 'approval_id': auth['approval_id'],
        'resource_grant_id': auth['grant_id'], 'lease_id': auth['lease_id'], 'fencing_token': auth['fencing_token']}
    if (args != expected_args or selector.get('target') != auth['target']
            or selector.get('cwd') != auth['cwd'] or selector.get('argv') != args['argv']
            or str(Path(original_args['argv'][0]).resolve()) != auth['target']
            or hashlib.sha256(args['idempotency_key'].encode()).hexdigest()
                != (prior.get('argument_manifest') or {}).get('idempotency_key_sha256')):
        return None
    for kind in ['requested', 'approved']:
        # Original Auth events use their own correlation UUID. The exact stream
        # and immutable payload bind them to this task, not correlation_id.
        events = tx.execute('SELECT payload_json FROM domain_events WHERE stream_id=? '
            'AND event_type=?', ('authorization:' + auth['request_id'], 'process.authorization_' + kind)).fetchall()
        if len(events) != 1:
            return None
        event = json.loads(events[0][0])
        fields = {'request_id': auth['request_id'], 'handle_id': task_id}
        fields.update({'selector': selector, 'scope': scope, 'capability': 'process.run'} if kind == 'requested'
            else {'approval_id': auth['approval_id'], 'grant_id': auth['grant_id'], 'lease_id': auth['lease_id']})
        if any(event.get(k) != v for k, v in fields.items()):
            return None
    execution = tx.execute('SELECT * FROM tool_executions WHERE execution_id=? AND handle_id=? AND owner_scope=?',
        (fact['execution_id'], task_id, scope)).fetchone()
    payload_hash = hashlib.sha256(json.dumps({'argv': args['argv'], 'cwd': args['cwd'],
        'expected_exit_codes': sorted(set(args.get('expected_exit_codes', [0])))}, separators=(',', ':')).encode()).hexdigest()
    if (execution is None or execution['status'] != 'COMPLETED' or execution['tool_id'] != 'process.run'
            or not execution['dispatched_at'] or execution['target'] != auth['target']
            or execution['idempotency_key'] != args['idempotency_key'] or execution['payload_hash'] != payload_hash
            or execution['lease_id'] != auth['lease_id'] or execution['fencing_token'] != auth['fencing_token']):
        return None
    grant = tx.execute('SELECT * FROM resource_grants WHERE grant_id=? AND owner_scope=?', (auth['grant_id'], scope)).fetchone()
    lease = tx.execute('SELECT * FROM resource_leases WHERE lease_id=? AND owner_scope=?', (auth['lease_id'], scope)).fetchone()
    approval = tx.execute('SELECT * FROM approvals WHERE approval_id=? AND owner_scope=?', (auth['approval_id'], scope)).fetchone()
    if (grant is None or lease is None or approval is None or grant['capability'] != 'process.run'
            or json.loads(grant['selector_json']) != selector or json.loads(grant['amount_json']) != json.loads(auth['amount_json'])
            or lease['grant_id'] != auth['grant_id'] or lease['fencing_token'] != auth['fencing_token']):
        return None
    approved = json.loads(approval['data_json'])
    if any(approved.get(k) != v for k, v in {'capability': 'process.run', 'subject_ref': auth['target'], 'scope': scope}.items()):
        return None
    return {'waiting_observation_id': waiting_id, 'authorization_request_id': auth['request_id'],
        'execution_id': fact['execution_id'], 'lease_id': auth['lease_id'], 'fencing_token': auth['fencing_token']}


def install():
    from src.adapters.sqlite.v5_runtime import native_workgraph as owner
    if hashlib.sha256(Path(owner.__file__).read_bytes()).hexdigest() != SOURCE_SHA256:
        raise RuntimeError('Original graph owner source differs from reviewed authorization fix')
    klass = owner.NativeWorkGraphPort
    if not getattr(klass.recover_interrupted_batch, '_authorization_recovery_v1', False):
        original = textwrap.dedent(inspect.getsource(klass.recover_interrupted_batch))
        target = "                if fact and node['state'] == 'PENDING':"
        replacement = ("                authorization_resume = (_native009_verified_authorization_resume(\n"
            "                    self, tx, task_id, binding, index, node, fact, claim)\n"
            "                    if fact and node['state'] == 'WAITING' else None)\n"
            "                if fact and (node['state'] == 'PENDING' or authorization_resume):")
        tail = "'fact': fact, 'recovered_batch_observation': True}"
        if original.count(target) != 1 or original.count(tail) != 1:
            raise RuntimeError('Original recovery method shape differs')
        patched = original.replace(target, replacement).replace(tail,
            "'fact': fact, 'recovered_batch_observation': True,\n"
            "                            **({'authorization_resume': authorization_resume} if authorization_resume else {})}")
        namespace = {**owner.__dict__, '_native009_verified_authorization_resume': verified_authorization_resume}
        exec(compile(patched, __file__ + ':original-owner-recovery', 'exec'), namespace)
        method = namespace['recover_interrupted_batch']; method._authorization_recovery_v1 = True
        klass.recover_interrupted_batch = method
    return {'name': 'original-owner-approved-process-recovery-v1', 'original_source_sha256': SOURCE_SHA256,
        'scope': 'WAITING process.run with original approved authority and verified completed success only',
        'original_vendor_unchanged': True, 'completion_evaluator_unchanged': True}
