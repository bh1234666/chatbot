"""Typed F4 view of the original CMP-08 row; no independent budget ledger."""
from datetime import datetime
import base64
import hashlib
import json

from src.domain.generic_capabilities.control.model import (
    CancellationWatermark, CumulativeBudgetBinding, ResourceUsageDelta,
    ControlContractError,
)


class NativeBudgetControlPort:
    def __init__(self, runtime, principal, cancellations):
        self.runtime, self.principal, self.cancellations = runtime, principal, cancellations

    def _owner(self):
        router = getattr(self.runtime.store, 'native_runtime_router', None)
        if router is None:
            router = getattr(self.runtime, 'native_runtime_router', None)
        if router is None:
            raise ControlContractError('original runtime budget owner unavailable')
        return router.for_scope(self.principal.owner_scope).production_runtime.adapter

    def reference(self, task_id):
        value = json.dumps([self.principal.owner_scope, task_id], separators=(',', ':'))
        return 'native-budget:' + base64.urlsafe_b64encode(value.encode()).decode()

    def readiness(self):
        limits = self.runtime.dispatcher.control.policy()['data'].get('generic_budget_limits', {})
        return {'supplemental_helper_enabled': 'helper' in limits,
                'supplemental_helper_limit': limits.get('helper'),
                'measured_nested_dimensions': ['helper'],
                'unmeasured_nested_dimensions': ['tokens', 'input_bytes', 'output_bytes',
                    'accelerator_ms', 'artifact_retention_bytes_seconds'],
                'bound_measurement_dimensions': ['invocation', 'retry', 'tokens', 'input_bytes',
                    'output_bytes', 'background_process', 'provider_job', 'helper', 'validation'],
                'measurement_semantics': {'tokens': 'provider-reported only; absent usage is unknown',
                    'input_bytes': 'canonical logical JSON at Runtime model/tool boundary',
                    'output_bytes': 'canonical logical JSON at Runtime model/tool boundary',
                    'retry': 'actual repeated dispatch after same signature failure',
                    'validation': 'original calculator input validator attempts; other validators not yet bound'},
                'unsupported_dimensions': ['accelerator_ms', 'artifact_retention_bytes_seconds'],
                'enforcement': 'bounded original work-entry counts reserve before admission; process count reserves before Popen; helper reserves before dispatch; variable usage observes then gates subsequent admission',
                'bounded_entry_dimensions': ['invocation', 'retry', 'validation', 'provider_job', 'background_process'],
                'bounded_entry_default': 'no task quota by default; explicit configured limits and zero remain enforced; physical concurrency is independent',
                'bounded_entry_limits': 'calculator input validation only; native Runtime task/helper lineage only; count admission is not effect success',
                'all_supported_measurement_dimensions_bound': True,
                'all_dimensions_complete': False}

    def _read(self, reference):
        try:
            if not reference.startswith('native-budget:'):
                raise ValueError()
            scope, task_id = json.loads(base64.urlsafe_b64decode(reference[14:]).decode())
            if scope != self.principal.owner_scope or self.reference(task_id) != reference:
                raise ValueError()
        except (ValueError, TypeError, UnicodeError) as exc:
            raise ControlContractError('budget reference scope or encoding differs') from exc
        owner = self._owner()
        task = owner.runtime.read_task(task_id)
        if task is None:
            raise ControlContractError('original budget task unavailable')
        state = owner.generic_budget_snapshot(task)
        return owner, task, state

    def _binding(self, reference, task, state):
        lease = state['execution_ownership']
        if lease is None:
            raise ControlContractError('original execution lease unavailable')
        lease_until = datetime.fromisoformat(lease['expires_at'].replace('Z', '+00:00'))
        deadline = task.deadline or lease_until
        fence = CancellationWatermark(task.task_id, task.version, task.goal_revision,
            task.activation_epoch, task.lease_epoch, task.fencing_token,
            state['cancellation_watermark'])
        fence.assert_exact(self.cancellations.current_watermark(task.task_id))
        revision = int(hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()[:15], 16) + 1
        active = sum(item['state'] == 'RESERVED' and not item.get('count_only', False)
                     for item in state['reservations'].values())
        overdrawn = (active > state['concurrency_limit'] or any(
            state['quota'].get(key) is not None and value > state['quota'][key]
            for key, value in state['consumed'].items()))
        return CumulativeBudgetBinding(reference, revision, task.owner_scope, fence,
            tuple(sorted((key, value) for key, value in state['quota'].items() if value is not None)),
            tuple(sorted(state['consumed'].items())),
            deadline, state['concurrency_limit'],
            active,
            min(deadline, lease_until),
            task.state.value not in {'RUNNING', 'VERIFYING'} or lease['status'] != 'ACTIVE' or overdrawn,
            tuple(sorted(key for key, value in state['quota'].items() if value is None)))

    def current_binding(self, budget_binding_ref):
        _, task, state = self._read(budget_binding_ref)
        return self._binding(budget_binding_ref, task, state)

    def _expected(self, expected):
        owner, task, state = self._read(expected.budget_binding_ref)
        if self._binding(expected.budget_binding_ref, task, state) != expected:
            raise ControlContractError('original cumulative budget binding is stale')
        return owner, task, state

    def reserve(self, *, expected, usage):
        owner, task, state = self._expected(expected)
        expected.assert_dispatchable(current=expected.fence, now=datetime.now(expected.deadline.tzinfo), delta=usage)
        return owner.generic_budget_reserve(task, expected=state, usage=usage)

    def consume(self, *, expected, reservation_ref, usage):
        owner, task, state = self._expected(expected)
        return owner.generic_budget_settle(task, expected=state, reservation_ref=reservation_ref, actual_usage=usage)

    def reserve_nested(self, *, expected, reservation):
        owner, task, state = self._expected(expected)
        reservation.assert_within(expected)
        usage = ResourceUsageDelta('nested:' + reservation.reservation_ref, task.task_id,
            task.owner_scope, reservation.child_work_ref, reservation.workload_class,
            reservation.reserved_units, reservation.created_at)
        expected.assert_dispatchable(current=expected.fence, now=datetime.now(expected.deadline.tzinfo), delta=usage)
        return owner.generic_budget_reserve(task, expected=state, usage=usage, nested=reservation)

    def _nested(self, state, reference):
        from src.domain.generic_capabilities.control.model import NestedReservationBinding
        matches = [r for r in state['reservations'].values() if r.get('nested') and
            (r['receipt'] == reference or r['nested']['binding']['reservation_ref'] == reference)]
        if len(matches) != 1:
            raise ControlContractError('original nested reservation unavailable')
        row = matches[0]
        data = dict(row['nested']['binding'])
        data['created_at'] = datetime.fromisoformat(data['created_at'])
        data['reserved_units'] = tuple(tuple(p) for p in data['reserved_units'])
        return row['receipt'], NestedReservationBinding(**data)

    def release_nested(self, *, expected, reservation_ref):
        owner, task, state = self._expected(expected)
        receipt, nested = self._nested(state, reservation_ref)
        return owner.generic_budget_settle(task, expected=state, reservation_ref=receipt, nested=nested)

    def consume_nested_and_rollup(self, *, expected, reservation, actual_usage):
        owner, task, state = self._expected(expected)
        receipt, stored = self._nested(state, reservation.reservation_ref)
        if stored != reservation:
            raise ControlContractError('nested binding differs')
        return owner.generic_budget_settle(task, expected=state, reservation_ref=receipt,
            actual_usage=actual_usage, nested=reservation)

    def task_resources_closed(self, task_id, fence):
        _, task, state = self._read(self.reference(task_id))
        fence.assert_exact(self.cancellations.current_watermark(task_id))
        actual = state['task_fence']
        if (fence.task_revision, fence.activation_epoch, fence.lease_epoch, fence.fencing_token,
                fence.goal_revision, fence.cancellation_watermark) != (
                actual['version'], actual['activation_epoch'], actual['lease_epoch'], actual['fencing_token'],
                actual['goal_revision'], state['cancellation_watermark']):
            raise ControlContractError('budget closure fence differs')
        if any(r['state'] == 'RESERVED' for r in state['reservations'].values()):
            return False
        from contextlib import closing
        from .native_inventory import NativeCancellationInventory
        from .native_completion import NativeCompletionOwner
        inventory = NativeCancellationInventory(self.runtime, self.principal)
        completion = NativeCompletionOwner(self.runtime, self.principal, self.cancellations)
        with closing(self.runtime.store.connect()) as tx:
            handles, helpers = inventory.handles(tx, task_id)
            if any(row['status'] == 'ACTIVE' for row in completion._leases(tx, handles)):
                return False
            for helper_id in helpers:
                if tx.execute("SELECT 1 FROM helper_activations WHERE helper_id=? AND status NOT IN "
                        "('SUCCEEDED','FAILED','CANCELED')", (helper_id,)).fetchone():
                    return False
            if any(outcome == 'UNKNOWN' for _, outcome in completion._effects(tx, task_id, fence)):
                return False
        if not all(self.runtime.dispatcher.handle_resource_state(self.principal, handle)['quiescent']
                   for handle in handles):
            return False
        # Revalidate after the non-transactional process/provider owner snapshots.
        fence.assert_exact(self.cancellations.current_watermark(task_id))
        return self._read(self.reference(task_id))[2] == state
