"""Durable retry of unfinished work through the existing execution owner."""
from datetime import datetime, timedelta, timezone
import json


def defer(runtime, principal, handle_id, epoch, error, *, body, messages,
          iteration, completed_tools, failure_counts, active_repair, tool_batch,
          progress_state, principal_snapshot, recovered, pending_calls=()):
    """Save before releasing ownership; errors are observations, not stop input."""
    from .model_balance import CODE, is_abandoned, retry_delay
    from . import runtime_backedges as backedges
    from . import runtime_autonomous_repair as autonomous
    with runtime.store._write_lock, runtime.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if is_abandoned(db, handle_id):
            return None
        saved = db.execute('SELECT checkpoint_json FROM runtime_checkpoints '
            'WHERE handle_id=? AND owner_scope=?', (handle_id, principal.owner_scope)).fetchone()
        checkpoint = json.loads(saved[0]) if saved else dict(recovered or {})
        attempts = max(int(checkpoint.get('automatic_recovery_attempts', 0)),
                       int((recovered or {}).get('automatic_recovery_attempts', 0))) + 1
        # Durable errors and source/contract defects cannot get a new repair
        # budget merely by restarting a worker or entering automatic recovery.
        # Real availability waits retain their independent backoff owner.
        backedge = None
        if not backedges.dependency_retry(error) and error.get('code') != autonomous.CODE:
            backedge = backedges.observe(progress_state, body, completed_tools, error,
                owner='runtime_recovery')
            runtime.store._append_event(db, 'chain:' + handle_id,
                'runtime.recovery_backedge_observed', principal.principal_id,
                backedge, correlation_id=handle_id)
        delay = min(30.0, .25 * 2 ** min(7, attempts - 1))
        if error.get('code') == CODE:
            delay = retry_delay(error.get('details'))
        elif error.get('code') == 'SUPERVISOR_CONTROL_UNAVAILABLE':
            delay = 2.0  # Recovery probes the local permit before admitting work.
        transcript = list(messages or checkpoint.get('messages') or [])
        runtime._clear_runtime_guidance(transcript, 'runtime_model_transport_recovery')
        transcript.append({'role': 'system', 'content': json.dumps({
            'runtime_model_transport_recovery': {
                'error_code': error['code'], 'completed_tool_count': len(completed_tools),
                'instruction': 'Continue the same unfinished user task from this checkpoint. '
                    'An internal execution error is not a user stop. Repeated deterministic defects '
                    'must be reconciled by their owner rather than retried without new evidence. '
                    'Use the preserved successful results and exact receipts. Diagnose the remaining '
                    'issue and change the failing method when needed. Never replay an uncertain effect, '
                    'invent success, or expose this internal diagnostic as the final reply.'}})})
        if backedge and backedge['action'] == 'reconcile':
            runtime._clear_runtime_guidance(transcript, 'runtime_contract_reconciliation')
            transcript.append({'role': 'system', 'content': json.dumps({
                'runtime_contract_reconciliation': backedges.reconciliation_instruction(backedge)})})
        checkpoint.update(body=body, messages=transcript, iteration=iteration,
            principal=principal_snapshot, completed_tools=completed_tools,
            failure_counts=failure_counts, active_repair=active_repair,
            tool_batch=tool_batch, progress_state=progress_state,
            automatic_recovery_attempts=attempts,
            automatic_recovery_not_before=(datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(),
            retry={'allowed': True, 'reason': error['code'], 'automatic': True})
        if error.get('code') == autonomous.CODE or (backedge and backedge['action'] == 'hold'):
            error = autonomous.advance(checkpoint, progress_state, error)
            runtime.store._append_event(db, 'chain:' + handle_id,
                'runtime.autonomous_repair_scheduled', principal.principal_id,
                progress_state[autonomous.KEY], correlation_id=handle_id)
        if error['code'] == 'RESOURCE_BUDGET_PAUSED':
            checkpoint.pop('pending_tool_call', None)
            pending = (error.get('details') or {}).get('tool_call')
            if pending:
                checkpoint['pending_tool_call'] = pending
            checkpoint['budget_pending_calls'] = [call for call in pending_calls
                if not any(f.get('call_id') == call.get('id') for f in completed_tools)]
        error = {**error, 'retryable': True, 'details': {**(error.get('details') or {}),
            'automatic_recovery': True, 'automatic_recovery_attempts': attempts,
            'next_retry_at': checkpoint['automatic_recovery_not_before']}}
        if not runtime.dispatcher.checkpoint(principal, handle_id, epoch,
                'automatic_recovery', checkpoint, connection=db):
            db.rollback()
            return None
        if not runtime.store.set_operation(handle_id, 'waiting', error=error,
                expected_activation_epoch=epoch, connection=db):
            db.rollback()
            return None
        runtime.store._append_public_event(db, handle_id, 'waiting', {
            'reason': error['code'], 'automatic_recovery': True,
            'next_retry_at': checkpoint['automatic_recovery_not_before']}, principal.principal_id)
        return checkpoint


def retired_budget_failure(store, db, principal, handle_id, operation):
    """Only an explicit scoped operator continuation repairs this retired bug."""
    if (operation['status'] != 'failed' or 'system.operator' not in principal.capabilities):
        return False
    error = json.loads(operation['error_json'] or '{}')
    if error.get('code') != 'TASK_CONSTRAINT_REACHED' or error.get('message') != 'task resource budget exceeded':
        return False
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_task_execution_bindings'").fetchone()
    if not exists:
        return False
    task = db.execute('SELECT t.budget_json FROM agent_tasks t JOIN agent_task_execution_bindings b '
        'ON b.deployment_id=t.deployment_id AND b.owner_scope=t.owner_scope AND b.task_id=t.task_id '
        "WHERE t.task_id=? AND t.owner_scope=? AND b.execution_owner='native'",
        (handle_id, principal.owner_scope)).fetchone()
    if task is None:
        return False
    from src.domain.agent_runtime import Budget
    envelope = json.loads(task['budget_json'])
    prior = Budget(**envelope['budget'])
    return prior.retire_automatic_default(envelope['task_kind']) != prior
