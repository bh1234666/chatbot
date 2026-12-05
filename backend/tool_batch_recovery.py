"""Restore original tool pairings without replaying completed or uncertain effects."""
import json


def _saved_result(runtime, db, principal, handle_id, call, completed_tools):
    from .domain import DomainFault
    from src.adapters.sqlite.v5_runtime.native_tool_evidence import verified_tool_exchange
    facts = [fact for fact in completed_tools if fact.get('call_id') == call['id']]
    latest = facts[-1] if facts else None
    if latest and (latest.get('side_effect_state') == 'UNKNOWN' or latest.get('status') == 'unknown'):
        raise DomainFault(409, 'SIDE_EFFECT_UNKNOWN', 'execution',
                          'The latest original tool attempt remains uncertain', retryable=False)
    rows = db.execute('SELECT call_json,result_json FROM context_compactions '
        "WHERE handle_id=? AND owner_scope=? AND json_extract(call_json,'$.id')=? ORDER BY created_at",
        (handle_id, principal.owner_scope, call['id'])).fetchall()
    candidates = {}
    latest_saved = None
    for row in rows:
        saved_call, result = json.loads(row['call_json']), json.loads(row['result_json'])
        if saved_call != call or result.get('call_id') != call['id']:
            continue
        original = verified_tool_exchange(db, handle_id, principal.owner_scope,
                                         runtime._tool_fact(call, result, None))
        if original and original['call'] == call and original['result'] == result:
            latest_saved = result
        if latest and result.get('attempt_id') != latest.get('attempt_id'):
            continue
        fact = latest or runtime._tool_fact(call, result, None)
        exchange = verified_tool_exchange(db, handle_id, principal.owner_scope, fact)
        if exchange and exchange['call'] == call and exchange['result'] == result:
            candidates[json.dumps(result, sort_keys=True)] = result
    if latest_saved and (latest_saved.get('side_effect_state') == 'UNKNOWN' or latest_saved.get('status') == 'unknown'):
        raise DomainFault(409, 'SIDE_EFFECT_UNKNOWN', 'execution',
                          'The latest durable original attempt remains uncertain', retryable=False)
    if len(candidates) > 1:
        raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                          'Multiple original tool results require their result owner')
    return next(iter(candidates.values())) if candidates else None


def pending_result_complete(runtime, principal, handle_id, call, messages, completed_tools):
    """A stale pending pointer never authorizes replay of an existing attempt."""
    from .domain import DomainFault
    facts = [fact for fact in completed_tools if fact.get('call_id') == call['id']]
    latest = facts[-1] if facts else None
    graph = getattr(runtime._execution_policy(handle_id), 'graph_evidence', None)
    if latest and (latest.get('side_effect_state') == 'UNKNOWN' or latest.get('status') == 'unknown'):
        raise DomainFault(409, 'SIDE_EFFECT_UNKNOWN', 'execution',
                          'The latest original tool attempt remains uncertain', retryable=False)
    if graph is None:
        if latest and latest.get('status') != 'waiting':
            raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                              'An existing completed attempt needs its original result owner')
        return False  # Non-native pending authorization keeps its existing owner path.
    with runtime.store.connect() as db:
        result = _saved_result(runtime, db, principal, handle_id, call, completed_tools)
        if latest and latest.get('status') == 'waiting':
            return False  # Original authorization/effect owner retains this proposal.
        if result is not None:
            if result.get('side_effect_state') == 'UNKNOWN' or result.get('status') in {'waiting', 'unknown'}:
                raise DomainFault(409, 'SIDE_EFFECT_UNKNOWN', 'execution',
                                  'An unresolved original tool attempt cannot be replayed', retryable=False)
            fact = latest or runtime._tool_fact(call, result, None)
            if graph is None or not graph.durable_fact(db, handle_id, principal.owner_scope, fact):
                raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                                  'The original pending result has no durable receipt')
            if latest is None:
                completed_tools.append(fact)
            if not any(item.get('role') == 'tool' and item.get('tool_call_id') == call['id'] for item in messages):
                runtime._replace_or_append_tool_message(messages, call['id'],
                    runtime.store.compact_tool_exchange(handle_id, principal, call, result))
            return True
        if latest or any(item.get('role') == 'tool' and item.get('tool_call_id') == call['id'] for item in messages):
            raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                              'Existing original attempt evidence cannot authorize another dispatch')
        ledgers = db.execute('SELECT generic_json FROM agent_runtime_budget_usage '
            'WHERE owner_scope=? AND task_id=?', (principal.owner_scope, handle_id)).fetchall()
        dispatched = any((entry.get('entry_binding') or {}).get('handle') == handle_id
            and (entry.get('entry_binding') or {}).get('key') == call['id']
            and (entry.get('entry_binding') or {}).get('dimension') == 'invocation'
            for row in ledgers for entry in json.loads(row[0]).get('reservations', {}).values())
        evidence = db.execute("SELECT 1 FROM domain_events WHERE correlation_id=? AND "
            "((event_type IN ('tool.read_observation_committed','runtime.tool_metered') AND json_extract(payload_json,'$.call_id')=?) "
            "OR (event_type='agent_runtime.native_tool_observed' AND json_extract(payload_json,'$.fact.call_id')=?)) LIMIT 1",
            (handle_id, call['id'], call['id'])).fetchone()
        if dispatched or evidence:
            raise DomainFault(409, 'SIDE_EFFECT_UNKNOWN', 'execution',
                              'Original dispatch evidence has no recoverable result; replay is forbidden', retryable=False)
    return False


def recover_unpaired_batch(runtime, principal, handle_id, messages, completed_tools, *, pending_call_id=None):
    from .domain import DomainFault
    for start, message in enumerate(messages):
        calls = message.get('tool_calls') if message.get('role') == 'assistant' else None
        if not calls:
            continue
        ids = [call.get('id') for call in calls]
        if any(not isinstance(value, str) or not value for value in ids) or len(set(ids)) != len(ids):
            raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                              'Original tool batch identities are ambiguous')
        end = start + 1
        results = {}
        while end < len(messages) and messages[end].get('role') == 'tool':
            result = messages[end]
            if result.get('tool_call_id') not in ids or result['tool_call_id'] in results:
                raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                                  'Original tool results contain duplicate or foreign identities')
            results[result['tool_call_id']] = result
            end += 1
        missing = [call for call in calls if call['id'] not in results]
        if not missing and (pending_call_id not in ids
                or any(item.get('role') == 'assistant' for item in messages[end:])):
            continue
        if (list(results) != ids[:len(results)]
                or any(item.get('role') == 'assistant' for item in messages[end:])
                or any(item.get('role') == 'tool' and item.get('tool_call_id') in ids for item in messages[end:])):
            raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                              'Only the original incomplete tail suffix can be restored')
        if pending_call_id and any(call['id'] == pending_call_id for call in missing):
            return None  # The original pending authorization/effect owner still owns this call.
        policy = runtime._execution_policy(handle_id)
        graph = getattr(policy, 'graph_evidence', None)
        if graph is None:
            if not missing:
                continue
            raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                              'The original work graph owner is required to restore this batch')
        restored = {}
        with runtime.store.connect() as db:
            for call in missing:
                result = _saved_result(runtime, db, principal, handle_id, call, completed_tools)
                if result is not None:
                    if result.get('side_effect_state') == 'UNKNOWN' or result.get('status') in {'unknown', 'waiting'}:
                        raise DomainFault(409, 'SIDE_EFFECT_UNKNOWN', 'execution',
                                          'An unresolved original tool result cannot be replayed')
                    restored[call['id']] = result
        for call in missing:
            result = restored.get(call['id'])
            if result is not None and not any(fact.get('call_id') == call['id'] for fact in completed_tools):
                completed_tools.append(runtime._tool_fact(call, result, None))
        unresolved = [call['id'] for call in missing if call['id'] not in restored]
        proof = graph.recover_interrupted_batch(handle_id, calls, completed_tools, unresolved)
        for call in missing:
            result = restored.get(call['id']) or proof['retired'][call['id']]['result']
            if call['id'] not in restored:
                fact = runtime._tool_fact(call, result, None)
                # A retired proposal is not fulfilled work or a successful effect.
                if call.get('contract_required') is True or call.get('contract_requirement') == 'explicit':
                    fact.update(contract_required=True, contract_requirement='explicit')
                completed_tools.append(fact)
            results[call['id']] = {'role': 'tool', 'tool_call_id': call['id'],
                'content': runtime.store.compact_tool_exchange(handle_id, principal, call, result)}
        messages[start + 1:end] = [results[call['id']] for call in calls]
        runtime.store.runtime_event(handle_id, 'runtime.tool_batch_pairing_restored', principal.principal_id,
            {'call_ids': ids, 'restored_result_ids': sorted(restored),
             'retired_undispatched_ids': unresolved, 'existing_results_preserved': sorted(set(ids) - {c['id'] for c in missing}),
             'tool_effect_replayed': False})
        return {'tool_batch': runtime._tool_batch_state(calls, completed_tools, None, 'RECOVERED_PAIRED'),
                'recovered_call_ids': ids}
    return None
