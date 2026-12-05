"""Application adapter over the existing operation, interrupt and QQ owners.

It has no queue, scheduler or mutable task state of its own. Native ingress
without a runtime checkpoint resumes through QQ preparation, never the model
execution recovery path.
"""
from __future__ import annotations

import json
from contextlib import nullcontext

from src.application.agent_runtime.input_control import PreparationControlResult
from .domain import DomainFault, utc_now


class OperationInputControlAdapter:
    def __init__(self, store, interrupts, dispatcher=None, *, execution_control=None):
        self.store = store
        self.interrupts = interrupts
        self.dispatcher = dispatcher
        self.execution_control = execution_control

    def abandon_balance_reply(self, principal, handle_id, fault, *, activation_epoch=None, delivery_failure=False):
        """Permanently settle one reply on its original input/operation transaction.

        Keep every tool/delivery receipt, including UNKNOWN, and close only this
        operation's input and continuation. Native task state is projected by
        the existing operation trigger in this same transaction.
        """
        from . import runtime_ownership
        from .model_balance import CODE, ABANDONED_PREFIX, confirmed, is_abandoned
        details = fault.details or {}
        if fault.code != CODE:
            raise ValueError('Balance fault is required')
        with self.store._write_lock, self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM operations WHERE handle_id=? AND owner_scope=?',
                (handle_id, principal.owner_scope)).fetchone()
            if row is None:
                raise DomainFault(404, 'OPERATION_NOT_FOUND', 'not_found', 'Original reply is unavailable')
            if is_abandoned(db, handle_id):
                return True
            if not confirmed(details.get('http_status'), details.get('provider_error')):
                raise ValueError('Explicit provider balance evidence is required')
            completed_delivery = delivery_failure and row['status'] == 'completed' and db.execute(
                "SELECT 1 FROM qq_runtime_deliveries WHERE handle_id=? AND owner_scope=? AND status='DISPATCHING'",
                (handle_id, principal.owner_scope)).fetchone()
            if row['status'] in {'completed', 'failed', 'canceled', 'unknown'} and not completed_delivery:
                return False
            claim = runtime_ownership.read(self.store, db, handle_id)
            if runtime_ownership.live(claim) and runtime_ownership.current(self.store, handle_id) is None:
                return False  # Its active Runtime must settle with its captured token.
            checkpoint = db.execute('SELECT * FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                (handle_id, principal.owner_scope)).fetchone()
            if activation_epoch is not None and (checkpoint is None or checkpoint['activation_epoch'] != activation_epoch):
                return False
            error = {'code': CODE, 'category': 'dependency', 'message': str(fault),
                'retryable': False, 'details': {**details, 'automatic_recovery': False}}
            result = {'classification': 'reply_abandoned_balance', 'reply_abandoned': True,
                'task_completed': False, 'response_finished': False,
                'delivery': {'status': 'skipped', 'reason': CODE, 'blind_retry': False}}
            if completed_delivery:
                runtime_ownership.assert_current(self.store, db, handle_id, epoch=activation_epoch)
                db.execute("UPDATE operations SET status='failed',error_json=?,result_json=?,updated_at=? "
                    "WHERE handle_id=? AND owner_scope=? AND status='completed'",
                    (json.dumps(error), json.dumps(result), utc_now(), handle_id, principal.owner_scope))
            elif not self.store.set_operation(handle_id, 'failed', error=error, result=result,
                    expected_activation_epoch=activation_epoch, connection=db):
                return False
            now = utc_now()
            receipt = {'handle_id': handle_id, 'owner_scope': principal.owner_scope,
                'activation_epoch': checkpoint['activation_epoch'] if checkpoint else None,
                'reason': CODE, 'abandoned_at': now, 'evidence': details}
            db.execute('INSERT INTO metadata(key,value) VALUES(?,?)',
                (ABANDONED_PREFIX + handle_id, json.dumps(receipt)))
            if checkpoint:
                saved = json.loads(checkpoint['checkpoint_json'])
                saved['retry'] = {'allowed': False, 'automatic': False, 'reason': CODE}
                saved['reply_abandoned'] = receipt
                saved.pop('automatic_recovery_not_before', None)
                db.execute("UPDATE runtime_checkpoints SET stage='reply_abandoned_balance',checkpoint_json=?,updated_at=? "
                    'WHERE handle_id=? AND owner_scope=?', (json.dumps(saved), now, handle_id, principal.owner_scope))
            if self.dispatcher is not None:
                self.dispatcher.continuation.abandon_runtime_reply(principal, handle_id, connection=db)
            if self.interrupts is not None:
                window = self.interrupts.input_window(principal, handle_id, connection=db)
                if window and window['phase'] != 'CLOSED':
                    self.interrupts.transition_input_window(principal, handle_id,
                        expected_version=window['version'], phase='CLOSED', connection=db)
            db.execute("UPDATE qq_inbox SET status='TERMINAL',updated_at=? WHERE handle_id=? AND owner_scope=?",
                (now, handle_id, principal.owner_scope))
            db.execute("UPDATE qq_turn_leases SET status='RELEASED',released_at=? "
                "WHERE handle_id=? AND owner_scope=? AND status='ACTIVE'", (now, handle_id, principal.owner_scope))
            self.store._append_public_event(db, handle_id, 'failed', {**result, 'error': error}, principal.principal_id)
            self.store._append_event(db, 'chain:' + handle_id, 'runtime.reply_abandoned', principal.principal_id,
                {**receipt, 'prior_status': row['status'], 'prior_error_json': row['error_json'],
                    'prior_result_json': row['result_json'], 'effects_preserved': True}, correlation_id=handle_id)
            db.commit()
            return True

    def revoke_suspended_message(self, principal, endpoint_id, handle_id, body):
        """Close only quiescent historical QQ message sources; never replay an effect."""
        import hashlib
        from dataclasses import replace
        from .domain import scope_contains
        if not principal.is_operator:
            raise DomainFault(403, 'FORBIDDEN', 'authorization', 'QQ administration requires an operator')
        fields = {'command_id', 'expected_input_version', 'expected_activation_epoch', 'reason'}
        if (not isinstance(body, dict) or set(body) != fields
                or not isinstance(body['command_id'], str) or not 8 <= len(body['command_id']) <= 200
                or not isinstance(body['reason'], str) or not 1 <= len(body['reason'].strip()) <= 1000
                or any(type(body[key]) is not int or body[key] < 1
                       for key in ('expected_input_version', 'expected_activation_epoch'))):
            raise DomainFault(422, 'REVOCATION_INVALID', 'validation', 'Revocation identity, reason and input fences are required')
        key = 'qq-message-revoke:' + hashlib.sha256(json.dumps(
            [principal.owner_scope, endpoint_id, body['command_id']]).encode()).hexdigest()
        request_hash = hashlib.sha256(json.dumps([endpoint_id, handle_id, body], sort_keys=True,
            ensure_ascii=False).encode()).hexdigest()
        with self.store._write_lock, self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            endpoint = db.execute('SELECT owner_scope,kind FROM endpoints WHERE endpoint_id=?', (endpoint_id,)).fetchone()
            row = db.execute('SELECT * FROM operations WHERE handle_id=?', (handle_id,)).fetchone()
            source = db.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND endpoint_id=?', (handle_id,endpoint_id)).fetchone()
            if (endpoint is None or endpoint['kind'] != 'qq' or row is None or source is None
                    or not scope_contains(principal.owner_scope, endpoint['owner_scope'])
                    or not scope_contains(endpoint['owner_scope'], row['owner_scope'])
                    or source['owner_scope'] != row['owner_scope']):
                raise DomainFault(403, 'REVOCATION_SCOPE_DENIED', 'authorization', 'QQ source is outside the authorized endpoint scope')
            prior = db.execute('SELECT request_hash,handle_id FROM idempotency WHERE principal_id=? AND key=?',
                (principal.principal_id,key)).fetchone()
            if prior is not None:
                if prior['request_hash'] != request_hash or prior['handle_id'] != handle_id:
                    raise DomainFault(409, 'IDEMPOTENCY_CONFLICT', 'conflict', 'Revocation command changed')
                event = db.execute("SELECT payload_json FROM domain_events WHERE stream_id=? AND event_type='qq.message_revoked' "
                    "AND json_extract(payload_json,'$.idempotency_key')=? AND actor_id=?",
                    ('chain:'+handle_id,key,principal.principal_id)).fetchone()
                if event is None:
                    raise DomainFault(409, 'REVOCATION_RECEIPT_MISSING', 'conflict', 'Original revocation receipt is unavailable')
                return json.loads(event[0])['receipt']
            # This is an explicitly authorized administrative scope, not an invented QQ sender.
            scoped_admin = replace(principal, owner_scope=row['owner_scope'])
            window = self.interrupts.input_window(scoped_admin, handle_id, connection=db)
            binding = (window or {}).get('binding') or {}
            archive = db.execute('SELECT owner_scope,group_id FROM qq_archive_assignments WHERE archive_id=?',
                (binding.get('archive_id'),)).fetchone()
            if (binding.get('endpoint_id') != endpoint_id or binding.get('owner_scope') != row['owner_scope']
                    or binding.get('channel') != 'qq' or binding.get('bot_identity') != source['bot_identity']
                    or binding.get('conversation_id') != row['conversation_id'] or archive is None
                    or archive['owner_scope'] != endpoint['owner_scope'] or archive['group_id'] != binding.get('group_id')):
                raise DomainFault(403, 'REVOCATION_SCOPE_DENIED', 'authorization', 'Original QQ input binding differs')
            if (window['version'] != body['expected_input_version']
                    or window['activation_epoch'] != body['expected_activation_epoch']):
                raise DomainFault(409, 'REVOCATION_FENCE_STALE', 'conflict', 'Input version or epoch changed')
            waiting = row['status'] == 'waiting' and source['status'] in {'PROCESSING', 'RUNNING'}
            historical = row['status'] == 'partial' and source['status'] == 'TERMINAL'
            if (row['kind'] != 'qq.inbound' or not (waiting or historical)
                    or window.get('phase') != 'SUSPENDED' or window.get('communication_role') != 'message'):
                raise DomainFault(409, 'REVOCATION_NOT_SUSPENDED', 'conflict', 'Only quiescent suspended QQ messages can be revoked')
            active = db.execute("SELECT 1 FROM runtime_execution_ownership WHERE handle_id=? AND status='ACTIVE'", (handle_id,)).fetchone()
            continuation = db.execute("SELECT 1 FROM continuation_runtime_bindings WHERE handle_id=? AND status IN ('READY','CONSUMING')", (handle_id,)).fetchone()
            leases = db.execute("SELECT * FROM qq_turn_leases WHERE handle_id=? AND status='ACTIVE'", (handle_id,)).fetchall()
            retained_lease = None
            if waiting:
                resource = self.interrupts.input_resource_key(window, handle_id)
                fence = db.execute('SELECT current_fencing FROM qq_turn_fences WHERE resource_key=?', (resource,)).fetchone()
                if (len(leases) != 1 or leases[0]['resource_key'] != resource
                        or leases[0]['owner_scope'] != row['owner_scope']
                        or source['turn_resource'] != resource or fence is None
                        or leases[0]['fencing_token'] != source['turn_fencing']
                        or leases[0]['fencing_token'] != fence['current_fencing']):
                    raise DomainFault(409, 'REVOCATION_LEASE_CHANGED', 'conflict', 'Original retained message lease changed')
                retained_lease = leases[0]
                # A waiting source with an existing native emission needs its effect owner reviewed first.
                for table in ('qq_runtime_deliveries', 'qq_runtime_feedback'):
                    if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                            and db.execute('SELECT 1 FROM '+table+' WHERE handle_id=? AND owner_scope=?',
                                (handle_id, row['owner_scope'])).fetchone()):
                        raise DomainFault(409, 'REVOCATION_ACTIVE_WORK', 'conflict', 'Native emission requires original owner review')
            deliveries = db.execute('SELECT * FROM qq_deliveries WHERE owner_scope=? AND (source_ref=? OR correlation_id=?) ORDER BY delivery_id',
                (row['owner_scope'],handle_id,handle_id)).fetchall()
            pending = False
            for delivery in deliveries:
                if delivery['status'] not in {'UNKNOWN','DELIVERED','FAILED','CANCELLED'}:
                    pending = True
                if db.execute("SELECT 1 FROM qq_outbox WHERE delivery_id=? AND status IN ('READY','CLAIMED','DISPATCHED')", (delivery['delivery_id'],)).fetchone():
                    pending = True
            if active or continuation or (leases and not waiting) or pending:
                raise DomainFault(409, 'REVOCATION_ACTIVE_WORK', 'conflict', 'Runtime, continuation or delivery work remains active')
            if self.dispatcher is None or self.dispatcher.continuation.store is not self.store:
                raise DomainFault(409, 'REVOCATION_OWNER_UNAVAILABLE', 'conflict', 'Original continuation owner is required')
            continuation_receipt = self.dispatcher.continuation.revoke_suspended_runtime(
                scoped_admin, handle_id, body['reason'], connection=db)
            receipt = {'handle_id':handle_id, 'endpoint_id':endpoint_id, 'status':'canceled',
                'revoked':True, 'reason':body['reason'], 'command_id':body['command_id'],
                'activation_epoch':window['activation_epoch'], 'input_version':window['version']+1,
                'deliveries':[{'delivery_id':d['delivery_id'],'status':d['status']} for d in deliveries],
                'original_work_completed':False, 'qq_send_attempted':False, 'continuation':continuation_receipt}
            self.store.cancel_operation(scoped_admin, handle_id, body['reason'], connection=db, preserve_error=True)
            if retained_lease is not None:
                now = utc_now()
                db.execute("UPDATE qq_turn_leases SET status='RELEASED',released_at=? WHERE resource_key=? "
                    "AND owner_scope=? AND handle_id=? AND fencing_token=? AND status='ACTIVE'",
                    (now, retained_lease['resource_key'], row['owner_scope'], handle_id, retained_lease['fencing_token']))
                db.execute("UPDATE qq_inbox SET status='TERMINAL',updated_at=? WHERE endpoint_id=? AND handle_id=? AND owner_scope=?",
                    (now, endpoint_id, handle_id, row['owner_scope']))
                receipt['source_settlement'] = {'prior_status': source['status'], 'status': 'TERMINAL',
                    'resource_key': retained_lease['resource_key'], 'fencing_token': retained_lease['fencing_token'],
                    'lease_status': 'RELEASED'}
            self.interrupts.transition_input_window(scoped_admin, handle_id, expected_version=window['version'],
                phase='CLOSED', activation_epoch=window['activation_epoch'], connection=db)
            self.store._append_event(db, 'chain:'+handle_id, 'qq.message_revoked', principal.principal_id,
                {'receipt':receipt, 'idempotency_key':key, 'operator_scope':principal.owner_scope,
                 'source_owner_scope':row['owner_scope'], 'prior_status':row['status'],
                 'prior_error_json':row['error_json'], 'prior_result_json':row['result_json']}, correlation_id=handle_id)
            db.execute('INSERT INTO idempotency(principal_id,key,request_hash,handle_id) VALUES(?,?,?,?)',
                (principal.principal_id,key,request_hash,handle_id))
            db.commit()
            return receipt

    def reject_waiting_preparation(self, principal, handle_id, *, expected_window, fault, connection):
        """Settle a proven permanent NEW_WORK admission refusal on its owner txn.

        A waiting message has no active preparation lease to finalize. Keep its
        durable source and committed route, close only this operation, and leave
        controls, Runtime-owned work and any effect records to their owners.
        """
        if not connection.in_transaction:
            raise ValueError('Waiting rejection must join the admission transaction')
        if fault.retryable or fault.code not in {
                'COMMUNICATION_SOURCE_INVALID', 'COMMUNICATION_NEW_WORK_NOT_AUTHORIZED'}:
            return False
        db = connection
        row = db.execute('SELECT i.*,o.status operation_status,o.kind FROM qq_inbox i '
            'JOIN operations o ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope '
            'WHERE i.handle_id=? AND i.owner_scope=?', (handle_id, principal.owner_scope)).fetchone()
        window = self.interrupts.input_window(principal, handle_id, connection=db)
        route = (window or {}).get('communication_route') or {}
        if (row is None or row['kind'] != 'qq.inbound' or row['operation_status'] != 'accepted'
                or row['status'] not in {'ACCEPTED', 'PROCESSING'} or window != expected_window
                or not window or window['phase'] != 'SUSPENDED'
                or window.get('communication_role') != 'message'
                or window['binding']['channel'] != 'qq' or window['binding']['owner_scope'] != principal.owner_scope
                or (window.get('admitted_principal') or {}).get('principal_id') != principal.principal_id
                or route.get('kind') != 'MAILBOX' or route.get('intent') != 'NEW_WORK'
                or route.get('state') != 'WAITING' or not route.get('request_hash')
                or self.interrupts._effective_state(db, principal.owner_scope, handle_id) != 'RUNNING'):
            return False
        for table, field, predicate in (
                ('runtime_checkpoints', 'handle_id', ''),
                ('runtime_execution_ownership', 'handle_id', " AND status='ACTIVE'"),
                ('qq_turn_leases', 'handle_id', " AND status='ACTIVE'"),
                ('qq_followups', 'followup_handle_id', ''),
                ('tool_executions', 'handle_id', ''),
                ('qq_runtime_deliveries', 'handle_id', ''),
                ('qq_runtime_feedback', 'handle_id', '')):
            if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                    and db.execute('SELECT 1 FROM ' + table + ' WHERE ' + field + '=?' + predicate,
                                   (handle_id,)).fetchone()):
                return False
        if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_deliveries'").fetchone()
                and db.execute('SELECT 1 FROM qq_deliveries WHERE owner_scope=? AND (source_ref=? OR correlation_id=?)',
                               (principal.owner_scope, handle_id, handle_id)).fetchone()):
            return False
        now = utc_now()
        error = {'code': fault.code, 'category': fault.category, 'message': str(fault), 'retryable': False}
        result = {'classification': 'preparation_failed', 'task_input_applied': False,
                  'new_task_created': False, 'delivery': {'status': 'skipped', 'reason': fault.code}}
        db.execute("UPDATE operations SET status='failed',result_json=?,error_json=?,updated_at=? "
            'WHERE owner_scope=? AND handle_id=?', (json.dumps(result, ensure_ascii=False),
            json.dumps(error, ensure_ascii=False), now, principal.owner_scope, handle_id))
        db.execute("UPDATE qq_inbox SET status='TERMINAL',updated_at=? WHERE owner_scope=? AND handle_id=?",
                   (now, principal.owner_scope, handle_id))
        self.interrupts.transition_input_window(principal, handle_id, expected_version=window['version'],
                                               phase='CLOSED', connection=db)
        self.store._append_public_event(db, handle_id, 'failed', {**result, 'error': error}, principal.principal_id)
        self.store._append_event(db, 'chain:' + handle_id, 'input_control.preparation_failed', principal.principal_id,
            {'activation_epoch': window['activation_epoch'], 'classification': result['classification'],
             'reason': fault.code, 'waiting_route_request_hash': route['request_hash']}, correlation_id=handle_id)
        return True

    def finalize_preparation(self, principal, handle_id: str, *, activation_epoch: int, result: dict, error: dict | None = None, connection=None) -> bool:
        """Fence preparation completion or rejection against concurrent controls."""
        if connection is not None and not connection.in_transaction:
            raise ValueError("Preparation settlement must join an owner transaction")
        with (self.store._write_lock if connection is None else nullcontext()), \
                (self.store.connect() if connection is None else nullcontext(connection)) as db:
            if connection is None:
                db.execute("BEGIN IMMEDIATE")
            operation = db.execute("SELECT o.status,o.kind FROM operations o "
                                   "LEFT JOIN runtime_checkpoints c ON c.handle_id=o.handle_id "
                                   "WHERE o.owner_scope=? AND o.handle_id=? AND c.handle_id IS NULL",
                                   (principal.owner_scope, handle_id)).fetchone()
            if operation is None or operation["kind"] != "qq.inbound" or operation["status"] != "accepted":
                if connection is None:
                    db.rollback()
                return False
            window = self.interrupts.input_window(principal, handle_id, connection=db)
            if (window is None or window["phase"] != "FINALIZING"
                    or not self.interrupts.input_dispatch_allowed(principal, handle_id, activation_epoch, connection=db)):
                if connection is None:
                    db.rollback()
                return False
            now = utc_now()
            status = 'failed' if error is not None else 'completed'
            db.execute("UPDATE operations SET status=?,result_json=?,error_json=?,updated_at=? "
                       "WHERE owner_scope=? AND handle_id=?", (status, json.dumps(result, ensure_ascii=False),
                           json.dumps(error, ensure_ascii=False) if error is not None else None, now,
                           principal.owner_scope, handle_id))
            db.execute("UPDATE qq_inbox SET status='TERMINAL',updated_at=? WHERE owner_scope=? AND handle_id=?",
                       (now, principal.owner_scope, handle_id))
            db.execute("UPDATE qq_turn_leases SET status='RELEASED',released_at=? "
                       "WHERE owner_scope=? AND handle_id=? AND status='ACTIVE'",
                       (now, principal.owner_scope, handle_id))
            self.interrupts.transition_input_window(principal, handle_id, expected_version=window["version"],
                                                    phase="CLOSED", connection=db)
            self.store._append_public_event(db, handle_id, 'failed' if error is not None else 'done',
                {**result, 'error': error} if error is not None else result, principal.principal_id)
            self.store._append_event(db, f"chain:{handle_id}", 'input_control.preparation_failed' if error is not None else 'input_control.preparation_completed',
                principal.principal_id, {"activation_epoch": activation_epoch, "classification": result.get("classification")},
                correlation_id=handle_id)
            if connection is None:
                db.commit()
        return True

    def _preparation_control_probe(self, principal, handle_id, db):
        """Observe control intent on one snapshot; never serialize ordinary polls."""
        row = db.execute("SELECT o.status,o.kind FROM operations o "
                         "LEFT JOIN runtime_checkpoints c ON c.handle_id=o.handle_id "
                         "WHERE o.handle_id=? AND o.owner_scope=? AND c.handle_id IS NULL",
                         (handle_id, principal.owner_scope)).fetchone()
        if row is None or row["kind"] != "qq.inbound":
            return PreparationControlResult("NO_CONTROL", handle_id)
        # Most input polls have no control at all. Avoid decoding the much
        # larger preparation document (and scanning the inbox) on that path.
        if not db.execute("SELECT 1 FROM interrupt_queue WHERE owner_scope=? AND handle_id=? "
                          "AND classification IN ('stop','abort','continue') LIMIT 1",
                          (principal.owner_scope, handle_id)).fetchone():
            return PreparationControlResult("NO_CONTROL", handle_id)
        if not db.execute("SELECT 1 FROM qq_inbox WHERE handle_id=? AND owner_scope=?",
                          (handle_id, principal.owner_scope)).fetchone():
            return PreparationControlResult("NO_CONTROL", handle_id)
        control = self.interrupts.input_control_state(principal, handle_id, connection=db)
        latest = control["latest_control"]
        if latest is None:
            return PreparationControlResult("NO_CONTROL", handle_id)
        epoch = int((control["window"] or {}).get("activation_epoch", 0))
        sequence = int(latest["queue_seq"])
        if control["settled_control_seq"] >= sequence:
            status = {"STOPPED": "STOPPED", "ABORTED": "ABORTED"}.get(control["state"], "NO_CONTROL")
            return PreparationControlResult(status, handle_id, epoch, sequence,
                                             "qq_ingress" if status == "STOPPED" else None)
        if row["status"] in {"completed", "failed", "unknown"}:
            return PreparationControlResult("NO_CONTROL", handle_id, epoch)
        return None  # A pending control requires the original atomic reducer.

    def apply_preparation_control(self, principal, handle_id: str, *, stop_event=None) -> PreparationControlResult:
        if stop_event is not None and stop_event.is_set():
            return PreparationControlResult("NO_CONTROL", handle_id)
        # WAL readers neither wait for nor occupy the process-wide writer.
        # A newly arriving control is observed by the next poll or by the
        # original dispatch/finalization fence; this read grants no permission.
        with self.store.connect() as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            try:
                observed = self._preparation_control_probe(principal, handle_id, db)
            finally:
                db.rollback()
        if stop_event is not None and stop_event.is_set():
            return PreparationControlResult("NO_CONTROL", handle_id)
        if observed is not None:
            return observed
        with self.store.write_admission(stop_event) as admitted:
            if not admitted:
                return PreparationControlResult("NO_CONTROL", handle_id)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                # The input may have been controlled, finalized, or handed to
                # Runtime since the read snapshot. Revalidate under its owner.
                observed = self._preparation_control_probe(principal, handle_id, db)
                if observed is not None:
                    db.rollback()
                    return observed
                control = self.interrupts.input_control_state(principal, handle_id, connection=db)
                latest = control["latest_control"]
                sequence = int(latest["queue_seq"])
                reduced = self.interrupts.merge_pending_into_checkpoint(principal, handle_id, limit=100, connection=db)
                while reduced["pending_count"]:
                    reduced = self.interrupts.merge_pending_into_checkpoint(principal, handle_id, limit=100, connection=db)
                runtime = reduced["checkpoint"]["interrupt_runtime"]
                state = runtime["state"]
                window = runtime.get("input_lifecycle") or {}
                epoch = int(window.get("activation_epoch", runtime.get("activation_epoch", 0)))
                status = {"STOPPED": "STOPPED", "ABORTED": "ABORTED"}.get(state, "RESUMED")
                now = utc_now()
                operation_status = {"STOPPED": "partial", "ABORTED": "canceled", "RESUMED": "accepted"}[status]
                error = (None if status == "RESUMED" else json.dumps({
                    "code": "USER_STOPPED" if status == "STOPPED" else "USER_ABORTED",
                    "category": "interrupt", "message": "Preparation controlled by an accepted input",
                    "retryable": status == "STOPPED"}))
                db.execute("UPDATE operations SET status=?,error_json=?,updated_at=? WHERE owner_scope=? AND handle_id=?",
                           (operation_status, error, now, principal.owner_scope, handle_id))
                # A stopped observation remains durable, but only explicit continue
                # returns it to the normal accepted-ingress scheduler.
                db.execute("UPDATE qq_inbox SET status=?,updated_at=? WHERE owner_scope=? AND handle_id=?",
                           ("ACCEPTED" if status == "RESUMED" else "TERMINAL", now, principal.owner_scope, handle_id))
                if status != "RESUMED":
                    db.execute("UPDATE qq_turn_leases SET status='RELEASED',released_at=? "
                               "WHERE owner_scope=? AND handle_id=? AND status='ACTIVE'",
                               (now, principal.owner_scope, handle_id))
                self.interrupts.acknowledge_input_control(principal, handle_id, sequence, connection=db)
                self.store._append_public_event(db, handle_id,
                    "waiting" if status == "STOPPED" else "canceled" if status == "ABORTED" else "accepted",
                    {"stage": "qq_preparation_control", "control": status, "queue_seq": sequence,
                     "activation_epoch": epoch}, principal.principal_id)
                self.store._append_event(db, f"chain:{handle_id}", "input_control.preparation_settled",
                    principal.principal_id, {"control": status, "queue_seq": sequence, "activation_epoch": epoch},
                    correlation_id=handle_id)
                db.commit()
        if status != "RESUMED" and self.dispatcher is not None:
            self.dispatcher.interrupt_handle_resources(principal, handle_id,
                mode="pause" if status == "STOPPED" else "cancel", reason="qq_preparation_control")
        return PreparationControlResult(status, handle_id, epoch, sequence,
                                         "qq_ingress" if status in {"STOPPED", "RESUMED"} else None)

    def apply_communication_cancel(self, principal, handle_id):
        """Consume an accepted stop/abort through the original execution owners."""
        prepared = self.apply_preparation_control(principal, handle_id)
        if prepared.status != 'NO_CONTROL':
            return prepared
        control = self.interrupts.input_control_state(principal, handle_id)
        latest = control.get('latest_control') or {}
        if latest.get('classification') not in {'stop', 'abort'}:
            raise DomainFault(409, 'COMMUNICATION_CONTROL_STALE', 'concurrency', 'No accepted abort command remains')
        with self.store.connect() as db:
            checkpoint = db.execute('SELECT 1 FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                                    (handle_id, principal.owner_scope)).fetchone()
        if checkpoint is None:
            return prepared
        reduced = self.interrupts.merge_pending_into_checkpoint(principal, handle_id, limit=100)
        while reduced['pending_count']:
            reduced = self.interrupts.merge_pending_into_checkpoint(principal, handle_id, limit=100)
        expected_state = 'STOPPED' if latest['classification'] == 'stop' else 'ABORTED'
        if reduced['checkpoint']['interrupt_runtime']['state'] != expected_state:
            raise DomainFault(409, 'COMMUNICATION_CONTROL_STALE', 'concurrency', 'Accepted abort is no longer current')
        if expected_state == 'STOPPED':
            if self.store.operation(principal, handle_id)['status'] == 'partial':
                return PreparationControlResult('STOPPED', handle_id)
            if self.execution_control is None:
                raise DomainFault(503, 'COMMUNICATION_CONTROL_UNAVAILABLE', 'dependency', 'Original execution stop owner is unavailable', retryable=True)
            self.execution_control.stop_operation(principal, handle_id, 'native_communication_stop')
            return PreparationControlResult('STOPPED', handle_id)
        self.store.cancel_operation(principal, handle_id, 'native_communication_abort')
        if self.dispatcher is not None:
            self.dispatcher.interrupt_handle_resources(principal, handle_id, mode='cancel', reason='native_communication_abort')
        return PreparationControlResult('ABORTED', handle_id)

    def resume_execution(self, principal, handle_id, body, runtime, *, source=None, continuation_wake_receipt=None,
                         _connection=None, _communication_source=None):
        """Atomically admit explicit QQ checkpoint continuation through existing owners."""
        from .qq_input_admission import claim_execution_continuation, settle_followup_source, advance_response_delivery
        if (_connection is None) != (_communication_source is None):
            raise DomainFault(409,'COMMUNICATION_SOURCE_INVALID','authorization','QQ continuation source and original transaction are required together')
        if _connection is not None:
            if not _connection.in_transaction or source is None or source['handle_id'] != _communication_source:
                raise DomainFault(409,'COMMUNICATION_SOURCE_INVALID','authorization','Original QQ continuation transaction is required')
            window=self.interrupts.input_window(principal,_communication_source,connection=_connection)
            route=(window or {}).get('communication_route') or {}
            raw=_connection.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                (_communication_source,principal.owner_scope)).fetchone()
            from .corpus_query import qq_corpus_query_text
            expected_client=f"qq:{raw['endpoint_id']}:{raw['bot_identity']}:{raw['message_key']}" if raw else None
            if (raw is None or window.get('communication_role')!='message' or route.get('kind')!='CONTINUE'
                    or route.get('target_handle_id')!=handle_id or expected_client!=body.get('client_message_id')
                    or qq_corpus_query_text(json.loads(raw['payload_json']),'').strip()!=body.get('message')):
                raise DomainFault(409,'COMMUNICATION_SOURCE_INVALID','authorization','QQ continuation differs from original admitted source')
        client_id = body.get('client_message_id') or body.get('client_command_id')
        expected = body.get('expected_activation_epoch')
        if type(expected) is not int:
            raise DomainFault(422, 'EXPECTED_ACTIVATION_EPOCH_REQUIRED', 'validation', 'Expected epoch is required')
        command = {'message': body.get('message') or 'continue', 'client_message_id': client_id,
                   'classification': 'continue', 'mode': 'steer', 'expected_activation_epoch': expected}
        if body.get('envelope') is not None:
            command['envelope'] = body['envelope']
        with self.store._write_lock, (nullcontext(_connection) if _connection is not None else self.store.connect()) as db:
            if _connection is None:db.execute('BEGIN IMMEDIATE')
            from .model_balance import is_abandoned, CODE
            if is_abandoned(db, handle_id):
                raise DomainFault(409, CODE, 'conflict', 'This reply was permanently abandoned; submit a new request')
            original_control=self.interrupts.input_control_state(principal,handle_id,connection=db)
            wake_control=None
            if continuation_wake_receipt is not None:
                from .continuation_control import validate_wake_control
                wake_control=validate_wake_control(self.store,db,principal,handle_id,continuation_wake_receipt)
                if source is not None:
                    raise DomainFault(409,'CONTINUATION_WAKE_RECEIPT_INVALID','authorization','Wake control is not participant input')
                command={'message':'Resume the existing checkpoint.','client_message_id':
                    'continuation-wake:'+wake_control['wake_id'],'classification':'continue','mode':'steer',
                    'expected_activation_epoch':expected,'continuation_wake_control':wake_control}
            row = db.execute("SELECT o.status,o.kind,o.error_json,c.stage,c.activation_epoch,c.checkpoint_json FROM operations o "
                "JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope "
                "WHERE o.handle_id=? AND o.owner_scope=?", (handle_id, principal.owner_scope)).fetchone()
            if row is None or row['kind'] != 'qq.inbound':
                raise DomainFault(409, 'CONTINUE_KIND_UNSUPPORTED', 'conflict', 'Native QQ checkpoint is required')
            accepted = self.interrupts.enqueue(principal, handle_id, command, connection=db,
                continuation_wake_receipt=continuation_wake_receipt)
            if accepted.get('deduplicated'):
                if _connection is None:db.rollback()
                return {**self.store.operation(principal, handle_id), 'interrupt': accepted}
            finished_response = self.store.committed_nonfulfillment(handle_id, principal.owner_scope, connection=db)
            prior_result = db.execute('SELECT result_json FROM operations WHERE handle_id=?', (handle_id,)).fetchone()
            prior_result = json.loads(prior_result[0] or '{}')
            awaiting_input = finished_response and (prior_result.get('nonfulfillment') or {}).get('disposition') == 'needs_input'
            # Resource/authorization cleanup may advance the same checkpoint's
            # stage after STOPPED. Resume authority comes from the original
            # input control and epoch, not the last resource checkpoint label.
            stopped_waiting = (row['status']=='waiting' and original_control['state']=='STOPPED'
                and json.loads(row['error_json'] or '{}').get('code')=='RUNTIME_INPUT_STOPPED')
            from .runtime_liveness import retired_budget_failure
            retired_failure = retired_budget_failure(self.store, db, principal, handle_id, row)
            if (row['status'] != 'partial' and not stopped_waiting and not retired_failure) or finished_response and not awaiting_input:
                raise DomainFault(409, 'OPERATION_NOT_SUSPENDED', 'conflict', 'This response is not awaiting checkpoint continuation')
            if row['activation_epoch'] != expected:
                raise DomainFault(409, 'ACTIVATION_EPOCH_CONFLICT', 'concurrency', 'Expected epoch is stale')
            from . import runtime_ownership
            execution_owner = runtime_ownership.read(self.store, db, handle_id)
            if runtime_ownership.live(execution_owner):
                raise DomainFault(409, 'OPERATION_EXECUTION_ACTIVE', 'concurrency', 'Original execution has not released ownership')
            window = self.interrupts.input_window(principal, handle_id, connection=db)
            if window is None:
                window = self._restore_native_input_window(principal, handle_id, row, connection=db)
            if window['phase'] != 'SUSPENDED' and not (retired_failure and window['phase'] == 'CLOSED'):
                raise DomainFault(409, 'INPUT_WINDOW_CLOSED', 'concurrency', 'Native execution input is not suspended')
            if stopped_waiting:
                if original_control['state']!='STOPPED':
                    raise DomainFault(409,'OPERATION_NOT_SUSPENDED','conflict','Original input owner is not stopped')
            if db.execute("SELECT 1 FROM tool_executions WHERE handle_id=? AND owner_scope=? "
                "AND status IN ('INTENT','DISPATCHED','LOST','UNKNOWN') LIMIT 1", (handle_id, principal.owner_scope)).fetchone():
                raise DomainFault(409, 'UNKNOWN_REQUIRES_RECONCILIATION', 'conflict', 'Unresolved tool effects cannot be replayed')
            advance_response_delivery(self.store, principal, handle_id, awaiting_input=awaiting_input, connection=db)
            checkpoint = json.loads(row['checkpoint_json'])
            execution_principal = checkpoint.get('principal') or {}
            if (execution_principal.get('owner_scope') != principal.owner_scope
                    or not execution_principal.get('principal_id') or not isinstance(checkpoint.get('body'), dict)):
                raise DomainFault(409, 'CONTINUATION_CONTEXT_INVALID', 'runtime', 'Original execution authority is missing')
            reduced = self.interrupts.merge_pending_into_checkpoint(principal, handle_id, limit=100, connection=db)
            while reduced['pending_count']:
                reduced = self.interrupts.merge_pending_into_checkpoint(principal, handle_id, limit=100, connection=db)
            checkpoint['interrupt_runtime'] = reduced['checkpoint']['interrupt_runtime']
            marker = checkpoint['interrupt_runtime']['input_lifecycle']
            epoch = max(expected + 1, marker['activation_epoch'])
            checkpoint['activation_epoch'] = epoch
            checkpoint['iteration'] = 0
            checkpoint['progress_state'] = {**checkpoint.get('progress_state', {}), 'changed': False, 'stalled_iterations': 0}
            # Known receipts and repair history survive; no failed call is automatically retried.
            for field in ('resolved_reply', 'pending_tool_call', 'pending_authorization'):
                checkpoint.pop(field, None)
            checkpoint['tool_batch'] = {}
            checkpoint['messages'], _ = trim_incomplete_provider_tail(checkpoint.get('messages') or [])
            if awaiting_input:
                checkpoint['messages'].append({'role': 'assistant', 'content': prior_result['output']})
            if wake_control is None and (source is not None or body.get('message')):
                checkpoint['messages'].append({'role': 'user', 'content': command['message']})
            if awaiting_input:
                self.store._append_event(db, f'chain:{handle_id}', 'input_control.answer_admitted', principal.principal_id,
                    {'question_output_hash': prior_result['nonfulfillment']['output_hash'], 'question_epoch': expected,
                     'answer_queue_seq': accepted['queue_seq'], 'answer': command['message']}, correlation_id=handle_id)
            from .qq_input_admission import continuation_input_bindings
            continuation_bindings=continuation_input_bindings(self.store,principal,source,db)
            if continuation_bindings:
                references=[item['source_ref'] for item in continuation_bindings]
                checkpoint['body']['attachments']=list(dict.fromkeys(list(checkpoint['body'].get('attachments') or [])+references))
                existing=checkpoint['body'].setdefault('_native_input_bindings',[])
                for binding in continuation_bindings:
                    if binding not in existing:existing.append(binding)
                checkpoint['messages'].append(runtime.attachment_context_message(references,role='user'))
            checkpoint['messages'].append({'role': 'system', 'content': json.dumps({'runtime_continuation': {
                'requested_by': principal.principal_id, 'required_action': 'Continue the existing objective using known receipts. Reassess the concrete limitation before choosing another action; do not repeat uncertain effects.'}}, ensure_ascii=False)})
            claim = claim_execution_continuation(self.store, principal, handle_id, marker['binding'],
                connection=db, communication_role=window.get('communication_role', 'work'))
            checkpoint['body']['_qq_input_claim'] = {**claim, 'activation_epoch': epoch}
            checkpoint['continuation_request'] = {'client_message_id': client_id, 'requested_at': utc_now(), 'source_handle_id': handle_id}
            if retired_failure:
                self.store._append_event(db, f'chain:{handle_id}', 'runtime.retired_budget_failure_resumed',
                    principal.principal_id, {'original_error': json.loads(row['error_json']),
                        'original_epoch': expected, 'usage_preserved': True,
                        'default_task_quota': None}, correlation_id=handle_id)
            db.execute("UPDATE operations SET status='accepted',result_json=NULL,error_json=NULL,updated_at=? "
                "WHERE handle_id=? AND owner_scope=? AND (status='partial' OR (status='waiting' "
                "AND json_extract(error_json,'$.code')='RUNTIME_INPUT_STOPPED') OR (status='failed' AND ?))",
                (utc_now(), handle_id, principal.owner_scope, int(retired_failure)))
            db.execute("UPDATE runtime_checkpoints SET activation_epoch=?,stage='continuation_requested',checkpoint_json=?,updated_at=? "
                "WHERE handle_id=? AND owner_scope=?", (epoch, json.dumps(checkpoint, ensure_ascii=False), utc_now(), handle_id, principal.owner_scope))
            self.interrupts.acknowledge_input_control(principal, handle_id, accepted['queue_seq'], connection=db)
            if wake_control is not None:
                self.store._append_event(db,'chain:'+handle_id,'continuation.runtime_wake_control_admitted',
                    wake_control['waker_id'],wake_control,correlation_id=handle_id)
            if source is not None:
                settle_followup_source(self.store, principal, source, handle_id, command['message'], command['envelope'],
                    marker['binding']['conversation_id'], db, interrupts=self.interrupts if _connection is not None else None)
            self.store._append_event(db, f'chain:{handle_id}', 'continuation.requested', principal.principal_id,
                {'activation_epoch': epoch, 'execution_principal_id': execution_principal['principal_id'],
                 'client_message_id': client_id, 'owner_scope': principal.owner_scope,
                 'action': 'resume_checkpoint', 'input_bindings': continuation_bindings}, correlation_id=handle_id)
            self.store._append_public_event(db, handle_id, 'recovery', {'stage': 'continuation_requested', 'activation_epoch': epoch}, principal.principal_id)
            if _connection is None:db.commit()
        if _connection is not None:return {'interrupt':accepted,'activation_epoch':epoch}
        recovery = runtime.recover(handle_id)
        return {**self.store.operation(principal, handle_id), 'interrupt': accepted, 'recovery': recovery}

    def _restore_native_input_window(self, principal, handle_id, checkpoint_row, *, connection):
        """Admit legacy native checkpoints only from their exact durable ingress provenance."""
        from .domain import Principal, future
        checkpoint = json.loads(checkpoint_row['checkpoint_json'])
        original = checkpoint.get('principal') or {}
        body = checkpoint.get('body') or {}
        envelope = body.get('envelope') or {}
        row = connection.execute("SELECT i.endpoint_id,i.bot_identity,i.payload_json,o.conversation_id FROM qq_inbox i "
            "JOIN operations o ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope "
            "WHERE i.handle_id=? AND i.owner_scope=?", (handle_id, principal.owner_scope)).fetchone()
        if row is None or original.get('owner_scope') != principal.owner_scope or not original.get('principal_id'):
            raise DomainFault(409, 'CONTINUATION_CONTEXT_INVALID', 'runtime', 'Original native input provenance is missing')
        payload = json.loads(row['payload_json'] or '{}')
        sender = str(payload.get('user_id') or (payload.get('sender') or {}).get('user_id') or '')
        group = str(payload.get('group_id') or '')
        archive = str(envelope.get('archive_id') or '')
        if (not sender or not row['conversation_id'] or not archive
                or str(envelope.get('endpoint_id') or '') != row['endpoint_id']
                or str(envelope.get('bot_identity') or '') != row['bot_identity']
                or str(envelope.get('sender_qq') or envelope.get('sender') or '') != sender
                or str(envelope.get('group') or '') != group
                or body.get('conversation_id') != row['conversation_id']
                or '/archive:' + archive not in principal.owner_scope):
            raise DomainFault(409, 'CONTINUATION_CONTEXT_INVALID', 'runtime', 'Legacy checkpoint and native source bindings differ')
        execution_actor = Principal('native-continuation', original['principal_id'], original['principal_type'],
            original['owner_scope'], tuple(original.get('capabilities') or []), '', future(60))
        binding = {'owner_scope': principal.owner_scope, 'channel': 'qq', 'conversation_id': row['conversation_id'],
            'participant_id': sender, 'group_id': group, 'archive_id': archive,
            'endpoint_id': row['endpoint_id'], 'bot_identity': row['bot_identity']}
        window = self.interrupts.admit_input_window(execution_actor, handle_id, binding=binding,
            phase='EXECUTING', activation_epoch=checkpoint_row['activation_epoch'], connection=connection)
        window = self.interrupts.transition_input_window(execution_actor, handle_id,
            expected_version=window['version'], phase='SUSPENDED', connection=connection)
        self.store._append_event(connection, f'chain:{handle_id}', 'input_control.legacy_window_restored', principal.principal_id,
            {'activation_epoch': checkpoint_row['activation_epoch'], 'binding': binding,
             'execution_principal_id': original['principal_id']}, correlation_id=handle_id)
        return window


def trim_incomplete_provider_tail(messages):
    """Keep complete provider units; discard only an incomplete trailing unit."""
    index = 0
    while index < len(messages):
        calls = messages[index].get('tool_calls') if messages[index].get('role') == 'assistant' else None
        if not calls:
            index += 1
            continue
        call_ids = [str(item.get('id') or '') for item in calls]
        cursor, observed = index + 1, []
        while cursor < len(messages) and messages[cursor].get('role') == 'tool':
            observed.append(str(messages[cursor].get('tool_call_id') or ''))
            cursor += 1
        if observed != call_ids and cursor == len(messages):
            # A stopped sequential batch can already contain durable tool results.
            # Keep those exact call/result pairs; omit only the unexecuted suffix.
            # Do not invent results or guess identities for malformed units.
            if (observed and all(call_ids) and len(set(call_ids)) == len(call_ids)
                    and len(observed) < len(call_ids)
                    and observed == call_ids[:len(observed)]):
                assistant = dict(messages[index])
                assistant['tool_calls'] = calls[:len(observed)]
                return messages[:index] + [assistant] + messages[index + 1:cursor], len(call_ids) - len(observed)
            return messages[:index], len(messages) - index
        index = cursor
    return messages, 0
