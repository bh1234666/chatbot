"""Cancellation inventory projected from original Runtime owners, without a ledger."""
import json
from backend.generic_provider_owner import _hash
from src.domain.generic_capabilities.control.model import ControlContractError


class NativeCancellationInventory:
    def __init__(self, runtime, principal):
        self.runtime, self.principal = runtime, principal

    def handles(self, tx, task_id):
        handles, helpers, pending = {task_id}, [], [task_id]
        while pending:
            parent = pending.pop()
            for row in tx.execute("SELECT helper_id,current_activation_id FROM helpers "
                    "WHERE owner_scope=? AND parent_operation_id=?",
                    (self.principal.owner_scope, parent)):
                helpers.append(row['helper_id'])
                # Preserve old admitted activations: a canceled old worker can
                # still own provider IO after a replacement activation starts.
                children = tx.execute("SELECT DISTINCT o.handle_id FROM helper_activations a "
                    "JOIN operations o ON o.owner_scope=? AND o.kind='helper' AND "
                    "(o.handle_id='helper-operation-'||a.helper_id||'-'||a.activation_id OR "
                    "o.handle_id='helper-operation-'||a.helper_id) WHERE a.helper_id=?",
                    (self.principal.owner_scope, row['helper_id'])).fetchall()
                for child_row in children:
                    child = child_row['handle_id']
                    if child in handles:
                        raise ControlContractError('helper cancellation lineage contains a cycle')
                    handles.add(child)
                    pending.append(child)
        return handles, helpers

    def provider_attempts(self, tx, handle_id):
        events = tx.execute("SELECT event_id,payload_json FROM domain_events WHERE stream_id=? "
            "AND event_type='generic.external_provider_admitted'", ('chain:' + handle_id,)).fetchall()
        attempts = tx.execute('SELECT * FROM external_attempts WHERE owner_scope=?',
                             (self.principal.owner_scope,)).fetchall()
        for event in events:
            payload = json.loads(event['payload_json'])
            pin = payload['provider_pin']
            if pin['principal_scope'] != self.principal.owner_scope:
                raise ControlContractError('provider admission scope differs')
            matches = [row for row in attempts if row['capability'] == pin['capability']
                       and row['endpoint_id'] == pin['endpoint_id']
                       and _hash(row['idempotency_key']) == payload['idempotency_key_hash']]
            yield event['event_id'], matches

    def __call__(self, tx, task_id, cause, fence):
        handles, helpers = self.handles(tx, task_id)
        targets = {('HELPER', 'helper:' + helper) for helper in helpers}
        for handle in handles:
            targets.add(('MODEL', 'model:' + handle))
            seq = fence.cancellation_watermark if handle == task_id else tx.execute(
                "SELECT COALESCE(MAX(queue_seq),0) FROM interrupt_queue WHERE owner_scope=? "
                "AND handle_id=? AND classification IN ('stop','abort','change_goal','continue')",
                (self.principal.owner_scope, handle)).fetchone()[0]
            targets.add(('MAILBOX', 'mailbox:' + handle + ':' + str(seq)))
            for row in tx.execute('SELECT execution_id,tool_id FROM tool_executions '
                    'WHERE owner_scope=? AND handle_id=?', (self.principal.owner_scope, handle)):
                targets.add(('PROCESS' if row['tool_id'] == 'process.run' else 'CAPABILITY',
                             'execution:' + row['execution_id']))
            for event_id, _ in self.provider_attempts(tx, handle):
                targets.add(('PROVIDER', 'provider-admission:' + event_id))
            if tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_generic_invocations'").fetchone():
                for row in tx.execute('SELECT invocation_id FROM native_generic_invocations '
                        'WHERE deployment_id=? AND owner_scope=? AND task_id=?',
                        (self.runtime.store.deployment_id, self.principal.owner_scope, handle)):
                    targets.add(('CAPABILITY', 'invocation:' + row['invocation_id']))
        return tuple(sorted(targets))
