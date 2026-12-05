"""Observe original cancellation targets without signaling or dispatching work."""
import json
from .native_completion import NativeCompletionOwner
from .native_inventory import NativeCancellationInventory


class NativeCancellationObservation:
    def __init__(self, runtime, principal, cancellations):
        self.runtime, self.principal = runtime, principal
        self.inventory = NativeCancellationInventory(runtime, principal)
        self.completion = NativeCompletionOwner(runtime, principal, cancellations)

    def read(self, tx, scope, current):
        handles, helpers = self.inventory.handles(tx, scope.fence.task_id)
        inventory = self.inventory(tx, scope.fence.task_id, scope.cause, current)
        inventory = tuple(sorted(set(inventory) | set(scope.targets)))
        effects = self.completion._effects(tx, scope.fence.task_id, current)
        if any(state == 'UNKNOWN' for _, state in effects):
            return {'ready': False, 'reason': 'original_effect_outcome_unknown', 'effects': effects}
        leases = self.completion._leases(tx, handles)
        if any(row['status'] == 'ACTIVE' for row in leases):
            return {'ready': False, 'reason': 'original_resource_lease_active',
                    'lease_ids': sorted(row['lease_id'] for row in leases if row['status'] == 'ACTIVE')}
        for helper in helpers:
            pending = tx.execute("SELECT activation_id,status FROM helper_activations WHERE helper_id=? "
                "AND status NOT IN ('SUCCEEDED','FAILED','CANCELED')", (helper,)).fetchall()
            if pending:
                return {'ready': False, 'reason': 'original_helper_activation_unsettled',
                        'activations': [dict(row) for row in pending]}
        resources = {handle: self.runtime.dispatcher.handle_resource_state(self.principal, handle)
                     for handle in sorted(handles)}
        if any(not state['quiescent'] for state in resources.values()):
            return {'ready': False, 'reason': 'original_live_resources_remain',
                    'active_handles': [handle for handle, state in resources.items() if not state['quiescent']]}
        targets = []
        # Observe the complete current inventory as well as every original
        # target. A later admitted effect can never disappear behind an old ack.
        for kind, ref in inventory:
            outcome, facts = self._target(tx, kind, ref, handles)
            targets.append({'target_owner': kind, 'target_ref': ref, 'outcome': outcome, 'facts': facts})
        if any(target['outcome'] == 'UNKNOWN' for target in targets):
            return {'ready': False, 'reason': 'original_target_not_settled', 'targets': targets}
        return {'ready': True, 'reason': 'all_original_owners_settled', 'targets': targets,
                'effects': effects, 'operation_ids': sorted(handles),
                'leases': [dict(row) for row in leases]}

    def _target(self, tx, kind, ref, handles):
        scope = self.principal.owner_scope
        if kind == 'MODEL':
            handle = ref.removeprefix('model:')
            return ('ACKNOWLEDGED' if handle in handles else 'UNKNOWN',
                    {'handle_id': handle, 'active_provider_requests': 0 if handle in handles else None})
        if kind == 'MAILBOX':
            handle, sequence = ref.removeprefix('mailbox:').rsplit(':', 1)
            if handle not in handles:
                return 'UNKNOWN', {'handle_id': handle, 'reason': 'original_mailbox_owner_missing'}
            if int(sequence) == 0:
                return 'CONFIRMED_NOT_APPLIED', {'control_sequence': 0}
            row = tx.execute('SELECT interrupt_id,status,classification FROM interrupt_queue WHERE owner_scope=? '
                'AND handle_id=? AND queue_seq=?', (scope, handle, int(sequence))).fetchone()
            return ('ACKNOWLEDGED' if row and row['status'] == 'APPLIED' else 'UNKNOWN',
                    dict(row) if row else {'control_sequence': int(sequence)})
        if kind == 'HELPER':
            row = tx.execute('SELECT helper_id,status,current_activation_id FROM helpers WHERE helper_id=? '
                'AND owner_scope=?', (ref.removeprefix('helper:'), scope)).fetchone()
            return ('APPLIED' if row and row['status'] == 'SUCCEEDED' else 'ACKNOWLEDGED'
                if row and row['status'] in {'FAILED', 'PARTIAL', 'CANCELED'} else 'UNKNOWN', dict(row) if row else {})
        if kind == 'PROVIDER':
            from backend.native_external_evidence import external_fact_verified
            from backend.generic_provider_owner import _hash
            admission_id = ref.removeprefix('provider-admission:')
            for handle in handles:
                for event_id, attempts in self.inventory.provider_attempts(tx, handle):
                    if event_id != admission_id:
                        continue
                    if not attempts:
                        return 'UNKNOWN', {'admission_event_id': event_id}
                    admission = tx.execute('SELECT payload_json FROM domain_events WHERE event_id=?',
                                           (event_id,)).fetchone()
                    admitted = json.loads(admission['payload_json'])
                    epoch = admitted['activation_epoch']
                    pin = admitted['provider_pin']
                    facts = [{'attempt_id': row['attempt_id'], 'status': row['status']} for row in attempts]
                    if (pin.get('fingerprint') != _hash({key:value for key,value in pin.items() if key != 'fingerprint'})
                            or pin.get('principal_scope') != scope
                            or not all(row['payload_hash'] == admitted.get('payload_hash')
                                and _hash(row['idempotency_key']) == admitted['idempotency_key_hash']
                                and row['endpoint_id'] == pin['endpoint_id']
                                and row['capability'] == pin['capability'] for row in attempts)):
                        return 'UNKNOWN', {'admission_event_id': event_id, 'reason': 'original_provider_binding_not_verified'}
                    if all(row['status'] == 'COMPLETED' and external_fact_verified(tx, handle, scope,
                            {'tool_id': row['capability'], 'receipts': [json.loads(row['receipt_json'] or '{}')]},
                            admitted_activation_epoch=epoch)
                           for row in attempts):
                        return 'APPLIED', {'admission_event_id': event_id, 'attempts': facts}
                    if all(row['status'] == 'FAILED' and json.loads(row['error_json'] or '{}').get('confirmed') is True
                           for row in attempts):
                        return 'CONFIRMED_NOT_APPLIED', {'admission_event_id': event_id, 'attempts': facts}
                    return 'UNKNOWN', {'admission_event_id': event_id, 'attempts': facts}
            return 'UNKNOWN', {'admission_event_id': admission_id}
        if ref.startswith('invocation:'):
            row = tx.execute('SELECT invocation_id,task_id,state,result_hash FROM native_generic_invocations '
                'WHERE owner_scope=? AND invocation_id=?', (scope, ref.removeprefix('invocation:'))).fetchone()
            return ('APPLIED' if row and row['task_id'] in handles and row['state'] == 'SUCCEEDED' else 'UNKNOWN',
                    dict(row) if row else {})
        row = tx.execute('SELECT execution_id,handle_id,status,receipt_json FROM tool_executions '
            'WHERE owner_scope=? AND execution_id=?', (scope, ref.removeprefix('execution:'))).fetchone()
        known = row and row['handle_id'] in handles and row['status'] == 'COMPLETED'
        receipt = json.loads(row['receipt_json'] or '{}') if row else {}
        return ('APPLIED' if known and receipt.get('receipts') else 'UNKNOWN',
            {'execution_id': row['execution_id'], 'status': row['status']} if row else {})
