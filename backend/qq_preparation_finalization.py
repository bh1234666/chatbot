"""Join no-send preparation settlement to its input fence; never replay effects."""
from __future__ import annotations

import json

from .domain import DomainFault


def _stale():
    return DomainFault(409, 'INPUT_WINDOW_STALE', 'concurrency',
                       'Preparation settlement no longer owns the decision snapshot')


def _lease(db, interrupts, principal, handle_id, window):
    """Resolve the original native lease, including its current fencing owner."""
    source = db.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                        (handle_id, principal.owner_scope)).fetchone()
    binding = window['binding']
    admitted = window.get('admitted_principal') or {}
    if (source is None or admitted.get('principal_id') != principal.principal_id
            or admitted.get('owner_scope') != principal.owner_scope
            or binding.get('channel') != 'qq' or binding.get('owner_scope') != principal.owner_scope):
        return None
    payload = json.loads(source['payload_json'])
    sender = str(payload.get('user_id') or (payload.get('sender') or {}).get('user_id') or 'unknown')
    if (payload.get('recalled') or source['status'] not in {'ACCEPTED', 'PROCESSING'}
            or binding['endpoint_id'] != source['endpoint_id']
            or binding['bot_identity'] != source['bot_identity']
            or binding['participant_id'] != sender
            or binding['group_id'] != str(payload.get('group_id') or '')):
        return None
    operation = db.execute('SELECT conversation_id FROM operations WHERE handle_id=? AND owner_scope=?',
                           (handle_id, principal.owner_scope)).fetchone()
    if operation is None or operation['conversation_id'] != binding['conversation_id']:
        return None
    resource = interrupts.input_resource_key(window, handle_id)
    lease = db.execute("SELECT l.fencing_token FROM qq_turn_leases l JOIN qq_turn_fences f "
                       "ON f.resource_key=l.resource_key AND f.current_fencing=l.fencing_token "
                       "WHERE l.resource_key=? AND l.handle_id=? AND l.owner_scope=? AND l.status='ACTIVE'",
                       (resource, handle_id, principal.owner_scope)).fetchone()
    if (lease is None or source['turn_resource'] != resource
            or source['turn_fencing'] != lease['fencing_token']):
        return None
    return {'resource_key': resource, 'fencing_token': lease['fencing_token']}


def finish_preparation(controls, principal, handle_id, result, claim, *, error=None):
    """Fence and settle with one commit, using the existing terminal-state owner.

    A rollback leaves the original open input window. REPEAT_PLUS_ONE can enter
    with an already frozen window; this function never dispatches its effect.
    """
    store, interrupts = controls.store, controls.interrupts
    with store._write_lock, store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        operation = db.execute('SELECT status,kind FROM operations WHERE handle_id=? AND owner_scope=?',
                               (handle_id, principal.owner_scope)).fetchone()
        if (operation is None or operation['kind'] != 'qq.inbound' or operation['status'] != 'accepted'
                or db.execute('SELECT 1 FROM runtime_checkpoints WHERE handle_id=?', (handle_id,)).fetchone()
                or db.execute("SELECT 1 FROM runtime_execution_ownership WHERE handle_id=? AND status='ACTIVE'",
                              (handle_id,)).fetchone()):
            return False
        window = interrupts.input_window(principal, handle_id, connection=db)
        expected = claim.get('window') or {}
        if window is None or window['phase'] not in {'PREPARING', 'DECIDING', 'FINALIZING'}:
            return False
        if (any(window.get(key) != expected.get(key) for key in
                ('version', 'activation_epoch', 'model_input_seq', 'binding'))
                or _lease(db, interrupts, principal, handle_id, window) != {
                    key: claim.get(key) for key in ('resource_key', 'fencing_token')}):
            raise _stale()
        if window['phase'] != 'FINALIZING':
            finalized = interrupts.try_finalize_input_window(principal, handle_id,
                expected_version=window['version'], model_input_seq=window['model_input_seq'],
                activation_epoch=window['activation_epoch'], connection=db)
            if finalized['status'] != 'FINALIZING':
                raise _stale()
        committed = controls.finalize_preparation(principal, handle_id,
            activation_epoch=window['activation_epoch'], result=result, error=error, connection=db)
        if not committed:
            db.rollback()
            return False
        db.commit()
        return True


def recover_silent_preparation(controls, principal, handle_id):
    """Settle a historical orphan only from original SILENT/source/fence proof.

    There is deliberately no reopening, model, provider, delivery, tool or
    background-job retry here. Existing delivery receipts remain untouched.
    """
    store, interrupts = controls.store, controls.interrupts
    with store._write_lock, store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        operation = db.execute('SELECT status,kind FROM operations WHERE handle_id=? AND owner_scope=?',
                               (handle_id, principal.owner_scope)).fetchone()
        if operation is None or operation['kind'] != 'qq.inbound' or operation['status'] != 'accepted':
            return False
        window = interrupts.input_window(principal, handle_id, connection=db)
        if (window is None or window['phase'] != 'FINALIZING'
                or _lease(db, interrupts, principal, handle_id, window) is None
                or not interrupts.input_dispatch_allowed(principal, handle_id, window['activation_epoch'], connection=db)
                or not interrupts.preparation_queue_matches_snapshot(db, principal, handle_id, window['model_input_seq'])):
            return False
        # No effect is retried or inferred from an absent runtime checkpoint.
        for table in ('runtime_checkpoints', 'runtime_execution_ownership', 'qq_runtime_deliveries',
                      'qq_runtime_feedback', 'tool_executions'):
            if db.execute('SELECT 1 FROM ' + table + ' WHERE handle_id=?', (handle_id,)).fetchone():
                return False
        if (db.execute('SELECT 1 FROM qq_deliveries WHERE owner_scope=? AND (source_ref=? OR correlation_id=?)',
                       (principal.owner_scope, handle_id, handle_id)).fetchone()
                or db.execute('SELECT 1 FROM qq_followups WHERE followup_handle_id=?', (handle_id,)).fetchone()):
            return False
        document = json.loads(db.execute('SELECT checkpoint_json FROM interrupt_handle_state '
            'WHERE owner_scope=? AND handle_id=?', (principal.owner_scope, handle_id)).fetchone()[0])
        advisory = document.get('_preparation_advisory') or {}
        catalog = document.get('_r2_handoff_catalog') or {}
        snapshot = {key: window[key] for key in ('version', 'activation_epoch', 'model_input_seq')}
        snapshot['version'] -= 1
        if (advisory.get('snapshot') != snapshot or catalog.get('snapshot') != snapshot
                or catalog.get('binding') != window['binding'] or not catalog.get('catalog_id')
                or catalog.get('principal_id') != principal.principal_id
                or not isinstance(catalog.get('source_scope'), list)
                or not advisory.get('source_proofs')
                or advisory['source_proofs'] != catalog.get('source_proofs')):
            return False
        from .preparation_advisory import source_proofs
        try:
            current_proofs = source_proofs(store, principal, handle_id, connection=db,
                                           source_scope=catalog['source_scope'])
        except DomainFault:
            return False
        if current_proofs != advisory['source_proofs']:
            return False
        decision = db.execute('SELECT * FROM qq_patrol_decisions WHERE handle_id=? AND owner_scope=?',
                              (handle_id, principal.owner_scope)).fetchone()
        binding = window['binding']
        if (decision is None or decision['action'] != 'SILENT'
                or any(decision[column] != binding[key] for column, key in (
                    ('endpoint_id', 'endpoint_id'), ('archive_id', 'archive_id'),
                    ('group_id', 'group_id'), ('sender_qq', 'participant_id')))
                or (json.loads(decision['context_json']).get('delivery_guidance') or {}).get('action') != 'SILENT'
                or decision['created_at'] > window['updated_at']):
            return False
        # The decision must fall inside this exact DECIDING -> FINALIZING epoch,
        # not an older decision with the same handle or an unrelated SILENT gate.
        deciding = db.execute("SELECT created_at FROM interrupt_audit WHERE owner_scope=? AND handle_id=? "
            "AND event_type='input_window.transitioned' AND json_extract(payload_json,'$.phase')='DECIDING' "
            "AND json_extract(payload_json,'$.version')=? AND json_extract(payload_json,'$.activation_epoch')=? "
            "AND json_extract(payload_json,'$.model_input_seq')=?",
            (principal.owner_scope, handle_id, snapshot['version'], snapshot['activation_epoch'], snapshot['model_input_seq'])).fetchone()
        if deciding is None or decision['created_at'] < deciding['created_at']:
            return False
        result = {'classification': 'observed_no_reply', 'conversation_id': binding['conversation_id'],
                  'patrol_action': 'SILENT', 'reply_gate': 'r2_decision_no_reply',
                  'automatic_reply_provider_calls': 0,
                  'delivery': {'status': 'skipped', 'reason': 'persisted_silent_decision'},
                  'recovery': {'kind': 'preparation_terminal_settlement', 'decision_id': decision['decision_id'],
                               'input_version': window['version'], 'model_replayed': False}}
        job = (db.execute('SELECT job_id,status FROM qq_background_perception_jobs WHERE owner_scope=? '
            'AND handle_id=? AND endpoint_id=? AND bot_identity=? AND group_id=? AND archive_id=?',
            (principal.owner_scope, handle_id, binding['endpoint_id'], binding['bot_identity'],
             binding['group_id'], binding['archive_id'])).fetchone() if db.execute(
                 "SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_background_perception_jobs'").fetchone() else None)
        if job is not None:
            result['background_perception'] = {'job_id': job['job_id'], 'status': job['status'], 'deduplicated': True}
            result['background_provider_state'] = job['status']
        if not controls.finalize_preparation(principal, handle_id, activation_epoch=window['activation_epoch'],
                                             result=result, connection=db):
            db.rollback()
            return False
        store._append_event(db, 'chain:' + handle_id, 'input_control.preparation_recovered', principal.principal_id,
            {'decision_id': decision['decision_id'], 'snapshot': snapshot, 'source_proofs': current_proofs,
             'qq_send_attempted': False, 'model_replayed': False}, correlation_id=handle_id)
        db.commit()
        return True
