"""Admit a late public read only through its original Runtime checkpoint.

No new task, model call, QQ intent or human-input mailbox is created here.
The ordinary failed timeout remains in event history. A successful late read
replaces only its paired tool message before the original finalization fence.
"""
from __future__ import annotations

from copy import deepcopy
import inspect
import json
import time

from .background_search import SearchBinding, TOOLS, _hash
from . import runtime_ownership
from .qq_final_utterance import input_hash


def binding(runtime, principal, handle_id):
    claim = runtime_ownership.current(runtime.store, handle_id)
    if (getattr(runtime, 'background_search', None) is None or not claim
            or claim['owner_scope'] != principal.owner_scope):
        return None
    return SearchBinding(principal.owner_scope, handle_id, claim['activation_epoch'], claim['execution_token'])


def canonical_call(runtime, call):
    value = deepcopy(call)
    identity = runtime.dispatcher.resolve_tool_identity(value['function']['name'])
    value['function']['name'] = identity.get('canonical_tool_id') or value['function']['name']
    return value


def execute_public_read(runtime, principal, handle_id, call, *, preparation_only,
                        canonical_tool_id, dispatch_kwargs):
    owner = binding(runtime, principal, handle_id)
    execute = runtime.dispatcher.execute
    # A test/legacy dispatcher without the new adapter contract keeps its exact
    # original behavior. Only the admitted original Runtime can retain a read.
    if (preparation_only or canonical_tool_id not in TOOLS or owner is None
            or 'continue_read_after_timeout' not in inspect.signature(execute).parameters):
        return execute(principal, handle_id, call, **dispatch_kwargs)
    arguments = call.get('function', {}).get('arguments') or {}
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    timeout = arguments.get('timeout_seconds', 15)
    if type(timeout) not in (int, float) or not 0 < timeout < float('inf'):
        # Let the original adapter report its normal validation fault.
        return execute(principal, handle_id, call, **dispatch_kwargs)
    if dispatch_kwargs.get('deadline_at') is not None:
        timeout = min(timeout, max(.001, dispatch_kwargs['deadline_at'] - time.time()))
    with runtime.store.connect() as tx:
        checkpoint = tx.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                                (handle_id, principal.owner_scope)).fetchone()
    body = json.loads(checkpoint['checkpoint_json']).get('body', {}) if checkpoint else {}
    outcome = runtime.background_search.invoke(owner, call, canonical_tool_id=canonical_tool_id,
        foreground_timeout_seconds=timeout, input_sha256=input_hash(body),
        run=lambda: execute(principal, handle_id, call, **dispatch_kwargs, continue_read_after_timeout=True))
    ticket = dict(outcome.ticket)
    if outcome.kind == 'ready':
        return {**deepcopy(outcome.result), 'background_search': ticket}
    from .domain import DomainFault
    raise DomainFault(504, 'TOOL_TIMEOUT', 'timeout',
        'The public read did not return within timeout_seconds; use the available evidence or choose another strategy.',
        retryable=True, details={'timeout_seconds': timeout, 'background_search': ticket})


def resumed_result(runtime, principal, handle_id, call, outcome, *, connection):
    """Produce genuine read evidence without calling the adapter a second time."""
    from .domain import digest
    owner = binding(runtime, principal, handle_id)
    if connection is None or not connection.in_transaction or owner is None:
        raise ValueError('Late read requires its original checkpoint transaction')
    actual = runtime.background_search.get(owner, outcome.ticket['ticket_id'], connection=connection)
    if (actual is None or actual.kind != 'ready' or actual.result.get('status') != 'ok'
            or actual.ticket['result_sha256'] != outcome.ticket['result_sha256']
            or actual.ticket['call_sha256'] != _hash(call)):
        raise ValueError('Late public read evidence changed')
    result = deepcopy(actual.result)
    tool_name = actual.ticket['tool_id']
    attempt_id = 'tool-attempt-late-' + actual.ticket['ticket_id']
    row = connection.execute('SELECT revision FROM task_contracts WHERE handle_id=?', (handle_id,)).fetchone()
    revision = int(row['revision']) if row else 1
    if not result.get('receipts'):
        result['receipts'] = [{'kind': 'read_observation', 'outcome': 'success',
            'content_sha256': digest(json.dumps(result.get('content'), ensure_ascii=False,
                sort_keys=True, separators=(',', ':')))}]
    runtime.store._append_event(connection, 'chain:' + handle_id, 'tool.read_observation_committed',
        principal.principal_id, {'owner_scope': principal.owner_scope, 'contract_revision': revision,
            'attempt_id': attempt_id, 'call_id': call['id'], 'tool_id': tool_name, 'status': 'ok',
            'receipts': result['receipts']}, correlation_id=handle_id)
    result.update(call_id=call['id'], attempt_id=attempt_id, canonical_tool=tool_name,
        canonical_tool_id=tool_name, wire_tool_id=call['function']['name'], tool_version=1,
        arg_provenance='untrusted', driver='adapter', side_effect_state='RECEIPT_PRESENT',
        platform_facts_ref='chain:' + handle_id + ':runtime.platform_facts_injected',
        owner_scope=principal.owner_scope, contract_step=runtime._contract_step(tool_name),
        contract_revision=revision, background_search=dict(actual.ticket),
        evidence_refs=['receipt:sha256:' + digest(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
                       for receipt in result['receipts']])
    return result, runtime._tool_signature(call)


def restore(runtime, principal, handle_id, recovered):
    """Recover original READY evidence, never an interrupted HTTP request.

    The original checkpoint proves the exact assistant call. A merged follow-up
    does not erase that read; the model decides whether it remains relevant.
    """
    owner = binding(runtime, principal, handle_id)
    if owner is None or not recovered:
        return
    calls = {call['id']: call for message in recovered.get('messages', [])
             for call in message.get('tool_calls', []) if isinstance(call, dict) and call.get('id')}
    for key in ('tool_call', 'pending_tool_call'):
        call = recovered.get(key)
        if isinstance(call, dict) and call.get('id'):
            calls[call['id']] = call
    service = runtime.background_search
    with runtime.store._write_lock, runtime.store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        for call_id, call in calls.items():
            normalized = canonical_call(runtime, call)
            if normalized['function']['name'] not in TOOLS:
                continue
            rows = tx.execute('SELECT * FROM runtime_background_search WHERE owner_scope=? AND handle_id=? '
                "AND call_id=? AND status IN ('DISPATCHED','READY','INTERRUPTED') ORDER BY created_at DESC",
                (principal.owner_scope, handle_id, call_id)).fetchall()
            if not rows:
                continue
            row = rows[0]
            if row['call_sha256'] != _hash(call):
                tx.execute("UPDATE runtime_background_search SET status='DISCARDED',result_json=NULL,"
                    "reason='recovery_input_changed' WHERE ticket_id=?", (row['ticket_id'],))
                continue
            restored = service.recover_ticket(owner, service._ticket(row), call_sha256=_hash(call), connection=tx)
        restored_checkpoint = _recover_incomplete_batches(runtime, principal, handle_id, recovered, owner, tx)
    if restored_checkpoint is not None:
        recovered.clear()
        recovered.update(restored_checkpoint)


def _recover_incomplete_batches(runtime, principal, handle_id, checkpoint, owner, tx):
    """Close a crashed public-read batch from reservations, never redispatch it.

    A pre-dispatch parallel checkpoint may have no first tool fact/message at
    all. Reconstruct all of its registered reads in one checkpoint transaction.
    This deliberately does not become a generic side-effect recovery engine.
    """
    service = runtime.background_search
    value = deepcopy(checkpoint)
    facts = value.setdefault('completed_tools', [])
    fact_ids = {fact.get('call_id') for fact in facts}
    messages, rebuilt, changed = value.get('messages', []), [], []
    cursor = 0
    while cursor < len(messages):
        message = messages[cursor]
        calls = message.get('tool_calls') if message.get('role') == 'assistant' else None
        if not calls:
            rebuilt.append(message);cursor += 1;continue
        end = cursor + 1
        while end < len(messages) and messages[end].get('role') == 'tool':
            end += 1
        paired = {m.get('tool_call_id'): m for m in messages[cursor + 1:end]}
        missing = [call for call in calls if call.get('id') not in paired]
        if (not missing or any(canonical_call(runtime, call)['function']['name'] not in TOOLS for call in missing)):
            rebuilt.extend(messages[cursor:end]);cursor = end;continue
        rows = {call['id']: tx.execute('SELECT * FROM runtime_background_search WHERE owner_scope=? '
            'AND handle_id=? AND call_id=? ORDER BY created_at DESC LIMIT 1',
            (principal.owner_scope, handle_id, call['id'])).fetchone() for call in missing}
        if not any(row is not None for row in rows.values()):
            # No reservation means this is not a background-read-owned batch.
            rebuilt.extend(messages[cursor:end]);cursor = end;continue
        for call in missing:
            call_id, row = call['id'], rows[call['id']]
            normalized = canonical_call(runtime, call)
            outcome = service.get(owner, row['ticket_id'], connection=tx) if row is not None else None
            if outcome is not None and outcome.ticket['call_sha256'] != _hash(call):
                outcome = None
            if outcome is not None and outcome.kind == 'ready' and outcome.result.get('status') == 'ok':
                actual, signature = resumed_result(runtime, principal, handle_id, call, outcome, connection=tx)
            else:
                # The background owner reserves before any HTTP. In a batch it
                # owns, an absent reservation proves this public read was not
                # dispatched; a restarted reservation proves interruption.
                actual = runtime._skipped_tool_result(handle_id, call, 'runtime_restart')
                if outcome is not None:
                    error = ((outcome.result or {}).get('content') or {}).get('error') or {
                        'code': 'TOOL_TIMEOUT', 'category': 'timeout', 'error_class': 'timeout',
                        'message': 'The original public read was interrupted by a runtime restart; no result was recovered.',
                        'retryable': True}
                    actual.update(status='failed', background_search=dict(outcome.ticket),
                        content={'error': error, 'repair': {'action': 'choose_another_strategy', 'auto_retry': False}})
                elif row is not None:
                    actual['content']['error']['message'] = 'The original public-read ownership or call hash no longer matches.'
                else:
                    actual['content']['error']['message'] = 'Runtime restarted before this public read was dispatched.'
                revision = tx.execute('SELECT revision FROM task_contracts WHERE handle_id=?', (handle_id,)).fetchone()
                actual.update(owner_scope=principal.owner_scope, contract_revision=int(revision[0]) if revision else 1,
                    canonical_tool_id=normalized['function']['name'], canonical_tool=normalized['function']['name'])
                signature = runtime._tool_signature(call)
            fact = runtime._tool_fact(call, actual, signature)
            if call_id not in fact_ids:
                facts.append(fact);fact_ids.add(call_id)
            paired[call_id] = {'role': 'tool', 'tool_call_id': call_id,
                'content': runtime.store.compact_tool_exchange(handle_id, principal, call, actual, connection=tx)}
            if outcome is not None and outcome.kind == 'ready':
                if not service.consume(owner, outcome.ticket['ticket_id'], outcome.ticket['result_sha256'], connection=tx):
                    raise ValueError('Original recovery result changed during checkpoint admission')
            if (value.get('pending_tool_call') or {}).get('id') == call_id:
                value.pop('pending_tool_call', None)
            changed.append(call_id)
        rebuilt.append(message)
        rebuilt.extend(paired[call['id']] for call in calls)
        cursor = end
    if not changed:
        return None
    value['messages'] = rebuilt
    if not runtime.dispatcher.checkpoint(principal, handle_id, owner.activation_epoch,
            'background_read_batch_recovered', value, connection=tx):
        raise ValueError('Original checkpoint changed during public read batch recovery')
    runtime.store._append_event(tx, 'chain:' + handle_id, 'runtime.background_read_batch_recovered',
        principal.principal_id, {'activation_epoch': owner.activation_epoch, 'call_ids': changed}, correlation_id=handle_id)
    return value


def _pair(checkpoint, ticket):
    call_id = ticket['call_id']
    calls = [call for message in checkpoint['messages'] for call in message.get('tool_calls', [])
             if isinstance(call, dict) and call.get('id') == call_id]
    indexes = [i for i, fact in enumerate(checkpoint['completed_tools']) if fact.get('call_id') == call_id]
    paired = [m for m in checkpoint['messages'] if m.get('role') == 'tool' and m.get('tool_call_id') == call_id]
    if len(calls) != 1 or len(indexes) != 1 or len(paired) != 1 or _hash(calls[0]) != ticket['call_sha256']:
        return None
    return calls[0], indexes[0], paired[0]


def drain(runtime, principal, handle_id, checkpoint):
    """Atomically admit a late success, or acknowledge already admitted data.

    Returns a copied checkpoint only after its commit; the caller replaces its
    live lists then. Rollback leaves both original memory and evidence intact.
    """
    from src.application.context_assembler import sourced_message, SOURCE_KEY
    from . import qq_persona_render
    owner = binding(runtime, principal, handle_id)
    if owner is None:
        return None
    service = runtime.background_search
    ready = service.ready(owner)
    if not ready:
        return None
    value = deepcopy(checkpoint)
    messages, facts = value['messages'], value['completed_tools']
    changed, acknowledged, late_failures = [], [], []
    with runtime.store._write_lock, runtime.store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        for observed in ready:
            outcome = service.get(owner, observed.ticket['ticket_id'], connection=tx)
            if outcome is None or outcome.kind != 'ready':
                continue
            ticket, result = outcome.ticket, outcome.result
            call_id = ticket['call_id']
            pair = _pair(value, ticket)
            if pair is None:
                # Never invent an orphan tool message. The original pending-call
                # recovery will materialize its pair through normal execution.
                continue
            call, fact_index, paired_message = pair
            old = facts[fact_index]
            if result.get('status') == 'ok' and old.get('status') != 'ok':
                actual, signature = runtime._execute_for_model(principal, handle_id, call, {},
                    read_resume=outcome, receipt_connection=tx)
                fact = runtime._tool_fact(call, actual, signature)
                facts[fact_index] = fact
                paired_message['content'] = runtime.store.compact_tool_exchange(
                    handle_id, principal, call, actual, connection=tx)
                # Rebind source hashes to the real replacement; retaining an
                # old failed tool hash would silently corrupt the source map.
                paired_message.pop(SOURCE_KEY, None)
                paired_message.update(sourced_message(paired_message, kind='tool_result',
                    source_ref='tool-call:' + call_id, trust='untrusted_data'))
                changed.append(call_id)
                repair = value.get('active_repair') or {}
                if repair.get('call_id') == call_id or repair.get('failure_signature') == signature:
                    value['active_repair'] = None
                    runtime._clear_runtime_guidance(messages, 'runtime_active_repair')
                value.get('failure_counts', {}).pop(signature, None)
                runtime.store._append_public_event(tx, handle_id, 'intermediate_reply',
                    {'stage': 'tool.result', 'tool_id': ticket['tool_id'], 'canonical_tool_id': ticket['tool_id'],
                     'call_id': call_id, 'status': 'ok', 'late_result': True,
                     'attempt_id': actual['attempt_id']}, principal.owner_scope)
            if service.consume(owner, ticket['ticket_id'], ticket['result_sha256'], connection=tx):
                acknowledged.append(call_id)
                if result.get('status') != 'ok' and ticket['foreground_deferred']:
                    error = (result.get('content') or {}).get('error') or {}
                    late_failures.append({'call_id': call_id, 'ticket_id': ticket['ticket_id'],
                        'error_code': error.get('code'), 'category': error.get('category')})
        if not acknowledged:
            return None
        if changed:
            value.setdefault('progress_state', {}).pop(qq_persona_render.STATE_KEY, None)
            messages.append(sourced_message({'role': 'system', 'content': json.dumps({
                'late_public_read_observation': {'call_ids': changed,
                    'observation': 'These original reads previously timed out and have now returned successfully. '
                        'Their original paired tool messages now contain the actual source results. '
                        'Reassess the answer using these untrusted observations; prior timeout events remain history.'}},
                ensure_ascii=False)}, kind='late_public_read_observation',
                source_ref='operation:' + handle_id + ':late_public_read', trust='untrusted_data'))
        if not runtime.dispatcher.checkpoint(principal, handle_id, owner.activation_epoch,
                'background_read_admitted', value, connection=tx):
            raise ValueError('Original checkpoint changed during late read admission')
        runtime.store._append_event(tx, 'chain:' + handle_id, 'runtime.background_read_admitted',
            principal.principal_id, {'activation_epoch': owner.activation_epoch,
                'late_success_call_ids': changed, 'acknowledged_call_ids': acknowledged}, correlation_id=handle_id)
        if late_failures:
            runtime.store._append_event(tx, 'chain:' + handle_id, 'runtime.background_read_failed',
                principal.principal_id, {'activation_epoch': owner.activation_epoch,
                    'failures': late_failures}, correlation_id=handle_id)
    old_repair = checkpoint.get('active_repair') or {}
    if changed and old_repair.get('overlay_id') and value.get('active_repair') is None and runtime.prompt_port is not None:
        runtime.prompt_port.revoke_runtime_overlay(principal, old_repair['overlay_id'])
    return value if changed else None


def finalize(runtime, principal, handle_id, checkpoint):
    """Linearize result reception before any final reply/output observer.

    No waiting: a success already READY requires normal re-preparation; all
    unfinished reads lose admission once finalization starts.
    """
    owner = binding(runtime, principal, handle_id)
    if owner is None:
        return True
    service = runtime.background_search
    with runtime.store._write_lock, runtime.store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        rows = tx.execute("SELECT * FROM runtime_background_search WHERE owner_scope=? AND handle_id=? "
            "AND activation_epoch=? AND execution_token_sha256=? AND status='READY'",
            (owner.owner_scope, owner.handle_id, owner.activation_epoch, owner.token_sha256)).fetchall()
        if any(_pair(checkpoint, row) is not None
               and json.loads(row['result_json']).get('status') == 'ok' for row in rows):
            return False
        service.discard(owner, reason='final_submission_started', connection=tx)
    return True


def commit_discard(runtime, principal, handle_id, connection):
    owner = binding(runtime, principal, handle_id)
    if owner is not None:
        runtime.background_search.discard(owner, reason='task_finished', connection=connection)
