"""Read-only authentication of the Runtime's original paired tool evidence."""
import hashlib
import json

from src.domain.agent_runtime import canonical_hash


def _hash(value, *, compact=False, sort=False):
    options = {'ensure_ascii': False, 'sort_keys': sort}
    if compact:
        options['separators'] = (',', ':')
    return hashlib.sha256(json.dumps(value, **options).encode('utf-8')).hexdigest()


def verified_tool_exchange(connection, handle_id, owner_scope, fact):
    """A saved fact is not proof without its original atomic call/result owner."""
    from backend.domain import Runtime
    contract = connection.execute('SELECT revision FROM task_contracts WHERE handle_id=? AND owner_scope=?',
                                  (handle_id, owner_scope)).fetchone()
    if (contract is None or fact.get('owner_scope') != owner_scope
            or fact.get('contract_revision') != contract['revision']
            or not fact.get('call_id') or not fact.get('attempt_id')):
        return None
    rows = connection.execute('SELECT * FROM context_compactions WHERE handle_id=? AND owner_scope=? '
        "AND json_extract(result_json,'$.attempt_id')=? AND json_extract(result_json,'$.call_id')=?",
        (handle_id, owner_scope, fact['attempt_id'], fact['call_id'])).fetchall()
    matches = []
    for row in rows:
        try:
            call, result, projection = (json.loads(row[key]) for key in
                                       ('call_json', 'result_json', 'projection_json'))
            if not all(isinstance(value, dict) for value in (call, result, projection)):
                continue
            if (call.get('id') != fact['call_id'] or projection.get('preparation_only') is not None
                    or projection.get('call_result_atomic') is not True
                    or projection.get('canonical_tool_id') != fact.get('tool_id')
                    or result.get('canonical_tool_id') != fact.get('tool_id')):
                continue
            rebuilt = Runtime._tool_fact(call, result, fact.get('failure_signature'))
            # Requirement/role is assigned by the batch owner after _tool_fact;
            # its independent authority is checked below, never trusted here.
            if any(fact.get(key) != value for key, value in rebuilt.items()
                   if key != 'contract_required'):
                continue
            pair_hash = _hash({'call': call, 'result': result}, compact=True)
            if (row['source_pair_hash'] != pair_hash or projection.get('source_pair_hash') != pair_hash
                    or projection.get('call_sha256') != _hash(call, sort=True)
                    or projection.get('result_sha256') != _hash(result, sort=True)):
                continue
            milestone = connection.execute("SELECT 1 FROM domain_events WHERE stream_id=? AND correlation_id=? "
                "AND event_type='milestone.context_compaction' AND json_extract(payload_json,'$.compaction_id')=? "
                "AND json_extract(payload_json,'$.source_pair_hash')=? "
                "AND json_extract(payload_json,'$.call_result_atomic')=1 LIMIT 1",
                ('chain:' + handle_id, handle_id, row['compaction_id'], pair_hash)).fetchone()
            if milestone is not None:
                matches.append({'call': call, 'result': result, 'projection': projection, 'rebuilt_fact': rebuilt})
        except (TypeError, ValueError, AttributeError, IndexError):
            continue
    return matches[0] if len(matches) == 1 else None


def diagnostic_failure_verified(connection, handle_id, owner_scope, observed):
    """Verify an advisory failed probe without asserting that the probe worked.

    The original completion criteria remain obligations. Only the Runtime's
    dispatcher classifies implicit read/derivation failures as advisory. Any
    post-criteria override additionally requires the original batch decision;
    mutations, explicit requirements and uncertain effects stay open.
    """
    from backend.domain import advisory_tool_attempt
    fact = observed.get('fact') or {}
    if (observed.get('task_id') != handle_id or observed.get('owner_scope') != owner_scope
            or not advisory_tool_attempt(fact) or not fact.get('receipts')):
        return False
    exchange = verified_tool_exchange(connection, handle_id, owner_scope, fact)
    if exchange is None:
        return False
    plans = connection.execute("SELECT stream_seq,payload_json FROM domain_events WHERE stream_id=? "
        "AND correlation_id=? AND event_type='agent_runtime.native_plan_committed' "
        "AND json_extract(payload_json,'$.graph_id')=? AND json_extract(payload_json,'$.graph_version')=?",
        ('chain:' + handle_id, handle_id, observed.get('graph_id'), observed.get('graph_version'))).fetchall()
    task = connection.execute('SELECT goal_revision FROM agent_tasks WHERE task_id=? AND owner_scope=?',
                              (handle_id, owner_scope)).fetchone()
    checkpoint = connection.execute('SELECT activation_epoch FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                                    (handle_id, owner_scope)).fetchone()
    if len(plans) != 1 or task is None or checkpoint is None:
        return False
    plan = json.loads(plans[0]['payload_json'])
    epoch = plan.get('activation_epoch')
    calls = plan.get('tool_calls') or []
    try:
        index = int(str(observed.get('node_id')).removeprefix('call-'))
        call = calls[index] if 0 <= index < len(calls) else None
    except (TypeError, ValueError):
        return False
    if (plan.get('task_id') != handle_id or plan.get('owner_scope') != owner_scope
            or plan.get('goal_revision') != task['goal_revision']
            or type(epoch) is not int or not 1 <= epoch <= checkpoint['activation_epoch']
            or observed.get('activation_epoch') != epoch or call != exchange['call']):
        return False
    if fact.get('contract_role') is None and fact.get('contract_required') == exchange['rebuilt_fact']['contract_required']:
        # The common completion owner already treats these implicit probes as
        # advisory. Their failure remains false evidence for requested success.
        return fact.get('contract_requirement') == 'implicit'
    if fact.get('contract_required') is not False or fact.get('contract_role') != 'post_criteria_diagnostic':
        return False
    # Legacy markers did not include an epoch/call hash. They must be the
    # immediately preceding batch boundary: an older turn/plan cannot donate
    # its satisfied-criteria decision after recovery repeats an iteration.
    rows = connection.execute("SELECT event_type,payload_json FROM domain_events WHERE stream_id=? AND correlation_id=? "
        "AND event_type IN ('runtime.post_criteria_batch','agent_runtime.native_plan_committed','model.responded') "
        "AND stream_seq<? ORDER BY stream_seq DESC LIMIT 1",
        ('chain:' + handle_id, handle_id, plans[0]['stream_seq'])).fetchall()
    for row in rows:
        if row['event_type'] != 'runtime.post_criteria_batch':
            return False
        batch = json.loads(row['payload_json'])
        criteria = batch.get('criteria') or []
        if (type(batch.get('iteration')) is not int or batch.get('tool_call_count') != len(calls)
                or not criteria or not all(item.get('satisfied') is True for item in criteria
                                            if item.get('advisory') is not True)
                or ('activation_epoch' in batch and batch['activation_epoch'] != epoch)
                or ('tool_calls_sha256' in batch and batch['tool_calls_sha256'] != canonical_hash(calls))):
            continue
        token = canonical_hash({'task': handle_id, 'epoch': epoch, 'iteration': batch['iteration'], 'calls': calls})
        if (plan.get('graph_id') == 'graph:native-batch-' + token
                and (plan.get('proposal') or {}).get('proposal_id') == 'native-batch-' + token):
            return True
    return False
