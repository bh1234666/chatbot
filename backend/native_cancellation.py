"""F4 cancellation records in the original Store event journal.

This adapter records owner acknowledgements; original resource owners still
perform cancellation. Composition must supply their complete target inventory.
"""
from contextlib import closing, contextmanager
from datetime import datetime
import json

from src.adapters.sqlite.v5_runtime._base import json_value
from src.domain.generic_capabilities.control.model import (
    CancellationWatermark, CancelScope, CancelScopeState,
    CancelAcknowledgementOutcome, ControlContractError,
)


def _scope(value):
    value = dict(value)
    value['fence'] = CancellationWatermark(**value['fence'])
    value['state'] = CancelScopeState(value['state'])
    value['targets'] = tuple(tuple(pair) for pair in value['targets'])
    value['requested_at'] = datetime.fromisoformat(value['requested_at'])
    return CancelScope(**value)


class NativeCancellationRepository:
    def __init__(self, runtime, principal, *, inventory):
        if not callable(inventory):
            raise ControlContractError('original owner target inventory is required')
        self.runtime, self.store, self.principal = runtime, runtime.store, principal
        self.inventory = inventory

    @contextmanager
    def _transaction(self):
        with self.store._write_lock, closing(self.store.connect()) as tx:
            tx.execute('BEGIN IMMEDIATE')
            try:
                yield tx
                tx.commit()
            except BaseException:
                tx.rollback()
                raise

    def _watermark(self, tx, task_id):
        self.runtime.interrupt_service._assert_owned_operation(tx, self.principal, task_id)
        task = tx.execute('SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?',
            (self.store.deployment_id, self.principal.owner_scope, task_id)).fetchone()
        if task is None:
            return None
        sequence = tx.execute("SELECT COALESCE(MAX(queue_seq),0) FROM interrupt_queue "
            "WHERE owner_scope=? AND handle_id=? AND classification IN ('stop','abort','change_goal','continue')",
            (self.principal.owner_scope, task_id)).fetchone()[0]
        return CancellationWatermark(task_id, task['version'], task['goal_revision'] or 0,
            task['activation_epoch'], task['lease_epoch'], task['fencing_token'], sequence)

    def current_watermark(self, task_id):
        with closing(self.store.connect()) as tx:
            return self._watermark(tx, task_id)

    def _events(self, tx, event_type, scope_id=None):
        rows = tx.execute("SELECT event_id,payload_json FROM domain_events WHERE event_type=? "
            "AND json_extract(payload_json,'$.owner_scope')=? ORDER BY rowid",
            (event_type, self.principal.owner_scope)).fetchall()
        values = [(row['event_id'], json.loads(row['payload_json'])) for row in rows]
        return [(ref, value) for ref, value in values
                if scope_id is None or value.get('cancel_scope_id') == scope_id]

    def _record(self, tx, event_type, binding, **fields):
        return self.store._append_event(tx, 'chain:' + binding.fence.task_id, event_type,
            self.principal.principal_id, {'owner_scope': self.principal.owner_scope,
            'cancel_scope_id': binding.cancel_scope_id, **json_value(fields)},
            correlation_id=binding.fence.task_id)

    def _current(self, tx, expected):
        if expected.owner_scope != self.principal.owner_scope:
            raise ControlContractError('cancellation scope differs')
        expected.fence.assert_exact(self._watermark(tx, expected.fence.task_id))
        rows = self._events(tx, 'generic.cancel_scope_committed', expected.cancel_scope_id)
        if not rows or _scope(rows[-1][1]['scope']) != expected:
            raise ControlContractError('cancellation scope revision is stale')

    def _targets(self, tx, task_id, cause, fence):
        fence.assert_exact(self._watermark(tx, task_id))
        values = tuple(self.inventory(tx, task_id, cause, fence))
        if not values or len(values) != len(set(values)):
            raise ControlContractError('original cancellation target inventory is empty or ambiguous')
        return tuple(sorted(values))

    def active_targets(self, *, task_id, cause, fence):
        with closing(self.store.connect()) as tx:
            return self._targets(tx, task_id, cause, fence)

    def claim_request(self, request, scope):
        with self._transaction() as tx:
            request.fence.assert_exact(scope.fence)
            scope.fence.assert_exact(self._watermark(tx, scope.fence.task_id))
            if (scope.owner_scope != self.principal.owner_scope or
                    request.cancel_scope_id != scope.cancel_scope_id or
                    scope.state is not CancelScopeState.REQUESTED or scope.revision != 1):
                raise ControlContractError('initial cancellation request differs')
            claims = self._events(tx, 'generic.cancel_request_claimed')
            for _, prior in claims:
                if (prior['request']['idempotency_key'] == request.idempotency_key or
                        prior['cancel_scope_id'] == scope.cancel_scope_id):
                    if prior['request'] != json_value(request) or prior['scope'] != json_value(scope):
                        raise ControlContractError('cancellation idempotency conflict')
                    return _scope(prior['scope'])
            if self._targets(tx, scope.fence.task_id, scope.cause, scope.fence) != scope.targets:
                raise ControlContractError('cancellation target inventory changed')
            self._record(tx, 'generic.cancel_request_claimed', scope, request=request, scope=scope)
            self._record(tx, 'generic.cancel_scope_committed', scope, scope=scope)
            return scope

    def append_acknowledgement(self, *, expected, acknowledgement):
        with self._transaction() as tx:
            self._current(tx, expected)
            acknowledgement.assert_binds(expected)
            if expected.state not in {CancelScopeState.PROPAGATING, CancelScopeState.PARTIALLY_ACKNOWLEDGED}:
                raise ControlContractError('cancellation is not propagating')
            # Only an original target owner's committed event may attest an outcome.
            ref = acknowledgement.receipt_ref.removeprefix('event:')
            receipt = tx.execute("SELECT payload_json FROM domain_events WHERE event_id=? "
                "AND event_type='generic.target_cancelled'", (ref,)).fetchone()
            fact = json.loads(receipt[0]) if receipt else {}
            expected_fact = {'cancel_scope_id': expected.cancel_scope_id,
                'target_owner': acknowledgement.target_owner, 'target_ref': acknowledgement.target_ref,
                'outcome': acknowledgement.outcome.value, 'fence': json_value(expected.fence)}
            if any(fact.get(key) != value for key, value in expected_fact.items()):
                raise ControlContractError('cancellation receipt does not prove this acknowledgement')
            for _, prior in self._events(tx, 'generic.cancel_acknowledged', expected.cancel_scope_id):
                ack = prior['acknowledgement']
                if (ack['target_owner'], ack['target_ref']) == (acknowledgement.target_owner, acknowledgement.target_ref):
                    if ack != json_value(acknowledgement):
                        raise ControlContractError('cancellation acknowledgement conflict')
                    return acknowledgement
            self._record(tx, 'generic.cancel_acknowledged', expected, acknowledgement=acknowledgement)
            return acknowledgement

    def bind_reconciliation(self, *, expected, acknowledgements):
        with self._transaction() as tx:
            self._current(tx, expected)
            persisted = [value['acknowledgement'] for _, value in
                self._events(tx, 'generic.cancel_acknowledged', expected.cancel_scope_id)]
            unknown = [value for value in persisted if value['outcome'] == 'UNKNOWN']
            canonical = lambda value: json.dumps(json_value(value), sort_keys=True, separators=(',', ':'), allow_nan=False)
            if not unknown or sorted(map(canonical, unknown)) != sorted(map(canonical, acknowledgements)):
                raise ControlContractError('reconciliation must bind all committed UNKNOWN acknowledgements')
            return 'event:' + self._record(tx, 'generic.cancel_reconciliation_required', expected,
                                           acknowledgements=acknowledgements)

    def transition(self, *, expected, target, reconciliation_ref=None):
        with self._transaction() as tx:
            self._current(tx, expected)
            acks = [value['acknowledgement'] for _, value in
                    self._events(tx, 'generic.cancel_acknowledged', expected.cancel_scope_id)]
            if target in {CancelScopeState.ACKNOWLEDGED, CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED}:
                if {(a['target_owner'], a['target_ref']) for a in acks} != set(expected.targets):
                    raise ControlContractError('cancellation is missing target acknowledgements')
                if target is CancelScopeState.ACKNOWLEDGED and any(a['outcome'] == 'UNKNOWN' for a in acks):
                    raise ControlContractError('UNKNOWN cancellation cannot be acknowledged')
            if target is CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED:
                refs = {'event:' + ref for ref, _ in self._events(tx,
                    'generic.cancel_reconciliation_required', expected.cancel_scope_id)}
                if reconciliation_ref not in refs:
                    raise ControlContractError('reconciliation reference is not committed')
            if expected.state is CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED and target is CancelScopeState.CLOSED:
                raise ControlContractError('original effect owner reconciliation is still required')
            updated = expected.transition(target, expected_revision=expected.revision,
                                          reconciliation_ref=reconciliation_ref)
            self._record(tx, 'generic.cancel_scope_committed', expected, scope=updated)
            return updated

    def has_open_scope(self, task_id, fence):
        with closing(self.store.connect()) as tx:
            fence.assert_exact(self._watermark(tx, task_id))
            latest = {}
            for _, value in self._events(tx, 'generic.cancel_scope_committed'):
                scope = _scope(value['scope'])
                if scope.fence.task_id == task_id:
                    latest[scope.cancel_scope_id] = scope
            return any(scope.state is not CancelScopeState.CLOSED for scope in latest.values())

    def read_scope(self, cancel_scope_id):
        with closing(self.store.connect()) as tx:
            rows = self._events(tx, 'generic.cancel_scope_committed', cancel_scope_id)
            return None if not rows else _scope(rows[-1][1]['scope'])

    def reconcile(self, cancel_scope_id):
        """Close only after re-reading real owner outcomes, never re-dispatch."""
        from src.adapters.generic_capabilities.control.native_reconciliation import NativeCancellationObservation
        from src.domain.generic_capabilities.control.model import canonical_hash
        observer = NativeCancellationObservation(self.runtime, self.principal, self)
        with self._transaction() as tx:
            rows = self._events(tx, 'generic.cancel_scope_committed', cancel_scope_id)
            if not rows:
                raise ControlContractError('original cancellation scope is unavailable')
            scope = _scope(rows[-1][1]['scope'])
            if scope.state is CancelScopeState.CLOSED:
                return {'state': 'CLOSED', 'cancel_scope_id': cancel_scope_id, 'duplicate': True}
            if scope.state is not CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED:
                return {'state': scope.state.value, 'cancel_scope_id': cancel_scope_id,
                        'reason': 'original_propagation_not_complete'}
            current = self._watermark(tx, scope.fence.task_id)
            old, now = json_value(scope.fence), json_value(current) if current is not None else {}
            same_execution = all(now.get(key) == value for key, value in old.items() if key != 'task_revision')
            if current is None or current.task_revision < scope.fence.task_revision:
                observation = {'ready': False, 'reason': 'original_task_fence_unavailable'}
            elif not same_execution:
                terminal = tx.execute('SELECT t.state,c.activation_epoch checkpoint_epoch,o.status operation_status '
                    'FROM agent_tasks t JOIN runtime_checkpoints c ON c.handle_id=t.task_id AND c.owner_scope=t.owner_scope '
                    'JOIN operations o ON o.handle_id=t.task_id AND o.owner_scope=t.owner_scope '
                    'WHERE t.deployment_id=? AND t.owner_scope=? AND t.task_id=?',
                    (self.store.deployment_id, self.principal.owner_scope, scope.fence.task_id)).fetchone()
                monotone = all(now.get(key, -1) >= value for key, value in old.items() if key != 'task_id')
                if (terminal and terminal['state'] in {'COMPLETED', 'FAILED', 'CANCELED'} and monotone
                        and terminal['checkpoint_epoch'] == current.activation_epoch
                        and terminal['operation_status'] in {'completed', 'failed', 'canceled'}):
                    observation = observer.read(tx, scope, current)
                    observation['successor_terminal_state'] = terminal['state']
                else:
                    observation = {'ready': False, 'reason': 'successor_activation_requires_original_owner_resolution',
                        'required_action': 'original_continuation_rechecks_after_successor_terminal_and_all_resources_settle'}
            else:
                observation = observer.read(tx, scope, current)
            binding = {'original_fence': old, 'observed_fence': now, 'observation': observation}
            previous = self._events(tx, 'generic.cancel_reconciliation_observed', cancel_scope_id)
            material_hash = canonical_hash(binding)
            if not previous or previous[-1][1].get('material_hash') != material_hash:
                self._record(tx, 'generic.cancel_reconciliation_observed', scope,
                    **binding, material_hash=material_hash)
            if not observation['ready']:
                return {'state': scope.state.value, 'cancel_scope_id': cancel_scope_id,
                        'reason': observation['reason'], 'observed_fence': now}
            # Preserve original UNKNOWN acknowledgements. New immutable owner
            # observations resolve them without rewriting their historical truth.
            for target in observation['targets']:
                self._record(tx, 'generic.cancel_target_reconciled', scope,
                    original_fence=old, observed_fence=now, **target)
            receipt = 'event:' + self._record(tx, 'generic.cancel_reconciled', scope,
                original_reconciliation_ref=scope.reconciliation_ref,
                original_fence=old, observed_fence=now, observation=observation)
            closed = scope.transition(CancelScopeState.CLOSED, expected_revision=scope.revision,
                                      reconciliation_ref=receipt)
            self._record(tx, 'generic.cancel_scope_committed', scope, scope=closed)
            return {'state': 'CLOSED', 'cancel_scope_id': cancel_scope_id,
                    'reconciliation_ref': receipt, 'duplicate': False}

    def current_scopes(self, task_id):
        """Read original latest scope/observation state for the existing HTTP view."""
        with closing(self.store.connect()) as tx:
            if tx.execute('SELECT 1 FROM operations WHERE owner_scope=? AND handle_id=?',
                          (self.principal.owner_scope, task_id)).fetchone() is None:
                return []
            latest = {}
            for _, value in self._events(tx, 'generic.cancel_scope_committed'):
                scope = _scope(value['scope'])
                if scope.fence.task_id == task_id:
                    latest[scope.cancel_scope_id] = scope
            result = []
            for scope_id, scope in sorted(latest.items()):
                observed = self._events(tx, 'generic.cancel_reconciliation_observed', scope_id)
                result.append({'scope': json_value(scope), 'observation':
                    observed[-1][1]['observation'] if observed else None})
            return result
