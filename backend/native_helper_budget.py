"""Opt-in supplemental helper accounting through the original parent budget."""
from datetime import datetime, timezone
import json

from backend.native_cancellation import NativeCancellationRepository
from src.adapters.generic_capabilities.control.native_inventory import NativeCancellationInventory
from src.adapters.generic_capabilities.control.native_budget import NativeBudgetControlPort
from src.domain.generic_capabilities.control.model import NestedReservationBinding, ResourceUsageDelta


def _port(runtime, principal):
    return NativeBudgetControlPort(runtime, principal, NativeCancellationRepository(
        runtime, principal, inventory=NativeCancellationInventory(runtime, principal)))


def reserve_helper(runtime, principal, helper, lineage):
    if lineage is None:
        return
    policy = runtime.dispatcher.control.policy()['data'].get('generic_budget_limits', {})
    if 'helper' not in policy:
        return  # Original normal budget remains active; supplemental mode is disabled.
    port = _port(runtime, principal)
    parent_ref = port.reference(helper['parent_operation_id'])
    activation = helper['current_activation_id']
    with runtime.store.connect() as tx:
        created = tx.execute('SELECT created_at FROM helper_activations WHERE activation_id=?',
                             (activation,)).fetchone()[0]
    nested = NestedReservationBinding('native-helper-reservation:' + activation, parent_ref,
        lineage['child_budget_grant_ref'], helper['parent_operation_id'], activation,
        'helper', (('helper', 1),), datetime.fromisoformat(created.replace('Z', '+00:00')))
    # Parallel children serialize only the brief original budget transaction.
    with runtime.store._write_lock:
        port.reserve_nested(expected=port.current_binding(parent_ref), reservation=nested)


def settle_helper(runtime, principal, helper):
    with runtime.store.connect() as tx:
        checkpoint = tx.execute('SELECT checkpoint_json FROM helper_activations WHERE activation_id=?',
                               (helper['current_activation_id'],)).fetchone()
    if not checkpoint or not json.loads(checkpoint[0] or '{}').get('native_budget_lineage'):
        return
    port = _port(runtime, principal)
    ref = port.reference(helper['parent_operation_id'])
    owner, task, state = port._read(ref)
    activation = helper['current_activation_id']
    matches = [r for r in state['reservations'].values() if r.get('nested') and
               r['nested']['binding']['child_work_ref'] == activation]
    if not matches or helper['status'] not in {'SUCCEEDED', 'FAILED', 'CANCELED'}:
        return
    receipt, nested = port._nested(state, matches[0]['receipt'])
    with runtime.store.connect() as tx:
        row = tx.execute('SELECT checkpoint_json,completed_at FROM helper_activations WHERE activation_id=?',
                         (activation,)).fetchone()
    checkpoint = json.loads(row['checkpoint_json'] or '{}')
    with runtime.store._write_lock:
        current = port.current_binding(ref)
        if 'native_usage' not in checkpoint:
            port.release_nested(expected=current, reservation_ref=receipt)
        else:
            actual = ResourceUsageDelta('native-helper-actual:' + activation, task.task_id,
                task.owner_scope, activation, 'helper', (('helper', 1),),
                datetime.fromisoformat(row['completed_at'].replace('Z', '+00:00')))
            port.consume_nested_and_rollup(expected=current, reservation=nested, actual_usage=actual)
