"""Additional dimensions on the original CMP-08 task budget row.

This owner extension does not dispatch work or create a second ledger. Existing
model/tool counters remain authoritative and are charged by their original paths.
"""
from dataclasses import asdict
from contextlib import nullcontext
from datetime import datetime
import json

from src.domain.agent_runtime import utc_now
from src.domain.agent_runtime.errors import PolicyDenied
from src.domain.generic_capabilities.control.model import USAGE_DIMENSIONS, LogicalModelInputUsage
from .generic_metering import GenericMeteringMixin


class GenericBudgetOwnerMixin(GenericMeteringMixin):
    def _generic_budget_migrate(self, connection):
        # Scope adapters can be resolved from an existing Store transaction.
        # An already migrated ledger needs no write lock on a second connection.
        columns = {row[1] for row in connection.execute(
            'PRAGMA table_info(agent_runtime_budget_usage)')}
        if 'generic_json' in columns:
            return
        connection.execute('BEGIN IMMEDIATE')
        columns = {row[1] for row in connection.execute(
            'PRAGMA table_info(agent_runtime_budget_usage)')}
        if 'generic_json' not in columns:
            connection.execute("ALTER TABLE agent_runtime_budget_usage ADD COLUMN "
                               "generic_json TEXT NOT NULL DEFAULT '{}'")
        connection.commit()

    def _generic_budget_snapshot(self, connection, task):
        if (task.deployment_id, task.owner_scope) != (self.deployment_id, self.owner_scope):
            raise PolicyDenied('generic budget task scope differs')
        row = connection.execute('SELECT * FROM agent_tasks WHERE deployment_id=? '
            'AND owner_scope=? AND task_id=?',
            (self.deployment_id, self.owner_scope, task.task_id)).fetchone()
        if row is None or self.runtime._task_from(row) != task:
            raise PolicyDenied('generic budget task binding is stale')
        policy = connection.execute('SELECT version,data_json FROM resource_policy '
            'WHERE deployment_id=?', (self.deployment_id,)).fetchone()
        if policy is None:
            raise PolicyDenied('original resource policy is unavailable')
        policy_data = json.loads(policy['data_json'])
        limits = policy_data.get('generic_budget_limits', {})
        if (type(limits) is not dict or any(key not in USAGE_DIMENSIONS or
                type(value) is not int or not 0 <= value <= 2**63 - 1
                for key, value in limits.items())):
            raise PolicyDenied('generic budget policy is invalid')
        quota = {key: limits.get(key) for key in sorted(USAGE_DIMENSIONS)}
        for key in ('validation', 'invocation', 'retry', 'background_process', 'provider_job'):
            ceilings = [value for value in (limits.get(key), task.budget.max_tool_calls) if value is not None]
            quota[key] = min(ceilings) if ceilings else None
        ceilings = [value for value in (limits.get('helper'), task.budget.max_helpers) if value is not None]
        quota['helper'] = min(ceilings) if ceilings else None
        usage = connection.execute('SELECT * FROM agent_runtime_budget_usage '
            'WHERE deployment_id=? AND owner_scope=? AND task_id=?',
            (self.deployment_id, self.owner_scope, task.task_id)).fetchone()
        ledger = json.loads(usage['generic_json']) if usage else {}
        ownership = connection.execute('SELECT status,expires_at,version FROM runtime_execution_ownership '
            'WHERE deployment_id=? AND owner_scope=? AND handle_id=?',
            (self.deployment_id, self.owner_scope, task.task_id)).fetchone()
        sequence = connection.execute("SELECT COALESCE(MAX(queue_seq),0) FROM interrupt_queue "
            "WHERE owner_scope=? AND handle_id=? AND classification IN "
            "('stop','abort','change_goal','continue')",
            (self.owner_scope, task.task_id)).fetchone()[0]
        return {'revision': int(usage['revision']) if usage else 0,
                'policy_revision': int(policy['version']), 'cancellation_watermark': sequence,
                'task_fence': {key: row[key] for key in ('version', 'goal_revision',
                    'activation_epoch', 'lease_epoch', 'fencing_token')},
                'concurrency_limit': policy_data.get('max_concurrency', 1),
                'execution_ownership': dict(ownership) if ownership else None,
                'measurement_receipts': ledger.get('measurement_receipts', {}),
                'metered_totals': ledger.get('metered_totals', {}),
                'measurement_charged_totals': ledger.get('measurement_charged_totals', {}),
                'quota': quota, 'consumed': ledger.get('consumed', {}),
                'reservations': ledger.get('reservations', {})}

    def generic_budget_snapshot(self, task):
        with self.connect() as connection:
            connection.execute('BEGIN')
            return self._generic_budget_snapshot(connection, task)

    def _generic_budget_commit(self, connection, task, expected, state):
        payload = json.dumps({'consumed': state['consumed'],
                              'measurement_receipts': state.get('measurement_receipts', {}),
                              'metered_totals': state.get('metered_totals', {}),
                              'measurement_charged_totals': state.get('measurement_charged_totals', {}),
                              'reservations': state['reservations']},
                             sort_keys=True, separators=(',', ':'))
        if expected['revision'] == 0:
            connection.execute('INSERT INTO agent_runtime_budget_usage '
                '(deployment_id,owner_scope,task_id,model_turns,tool_calls,helpers,cost_units,revision,generic_json) '
                'VALUES(?,?,?,0,0,0,0,1,?)',
                (self.deployment_id, self.owner_scope, task.task_id, payload))
        else:
            changed = connection.execute('UPDATE agent_runtime_budget_usage SET '
                'generic_json=?,revision=revision+1 WHERE deployment_id=? AND owner_scope=? '
                'AND task_id=? AND revision=?', (payload, self.deployment_id,
                self.owner_scope, task.task_id, expected['revision'])).rowcount
            if changed != 1:
                raise PolicyDenied('generic budget lost original ledger revision')

    def _generic_budget_current(self, connection, task, expected, *, dispatch):
        current = self._generic_budget_snapshot(connection, task)
        if current != expected:
            raise PolicyDenied('generic budget ledger or policy binding is stale')
        if dispatch:
            if task.state.value not in {'RUNNING', 'VERIFYING'}:
                raise PolicyDenied('generic budget task is not active')
            if task.deadline is not None and utc_now() >= task.deadline:
                raise PolicyDenied('generic budget task deadline reached')
            lease = current['execution_ownership']
            if (lease is None or lease['status'] != 'ACTIVE' or
                    utc_now() >= datetime.fromisoformat(lease['expires_at'].replace('Z', '+00:00'))):
                raise PolicyDenied('generic budget original execution lease is inactive')
        return current

    def generic_budget_reserve(self, task, *, expected, usage, nested=None, connection=None, count_only=False,
                               model_input_binding=None):
        """Reserve all dimensions atomically before the original owner dispatch."""
        if usage.task_id != task.task_id or usage.owner_scope != self.owner_scope:
            raise PolicyDenied('generic usage task or scope differs')
        model_input = type(usage) is LogicalModelInputUsage
        if model_input:
            if nested is not None or count_only or connection is None or type(model_input_binding) is not dict:
                raise PolicyDenied('model input requires its original admission transaction')
            from backend import runtime_ownership
            lifecycle = getattr(self.runtime, 'native_execution', None)
            native_store = getattr(lifecycle, 'store', None)
            claim = runtime_ownership.current(native_store, model_input_binding.get('handle')) if native_store else None
            if (claim is None or claim['owner_scope'] != self.owner_scope or
                    claim['activation_epoch'] != model_input_binding.get('epoch') or
                    not runtime_ownership.matches(native_store, connection, claim)):
                raise PolicyDenied('model input lacks original Runtime execution context')
            parent, visited = claim['handle_id'], set()
            while parent != task.task_id and parent not in visited:
                visited.add(parent)
                ancestor = connection.execute("SELECT h.parent_operation_id FROM helpers h JOIN helper_activations a "
                    "ON a.helper_id=h.helper_id WHERE h.owner_scope=? AND "
                    "(?='helper-operation-'||h.helper_id||'-'||a.activation_id OR "
                    "?='helper-operation-'||h.helper_id) LIMIT 1", (self.owner_scope, parent, parent)).fetchone()
                if ancestor is None:
                    break
                parent = ancestor[0]
            if parent != task.task_id:
                raise PolicyDenied('model input is outside the original task/helper lineage')
        elif model_input_binding is not None:
            raise PolicyDenied('model input binding requires its closed usage type')
        if count_only and (nested is not None or usage.workload_class not in {
                'validation', 'invocation', 'retry', 'provider_job', 'background_process'}):
            raise PolicyDenied('count-only reservation requires an original bounded work entry')
        identity = 'generic-budget-reservation:' + usage.fingerprint
        owns = connection is None
        with self.connect() if owns else nullcontext(connection) as connection:
            if owns:
                connection.execute('BEGIN IMMEDIATE')
            state = self._generic_budget_current(connection, task, expected, dispatch=True)
            nested_material = self._generic_nested_binding(connection, task, nested) if nested else None
            prior = state['reservations'].get(usage.usage_id)
            material = json.loads(json.dumps(asdict(usage), default=lambda value: value.isoformat()))
            if prior is not None:
                if (prior['usage'] != material or prior['task_fence'] != state['task_fence'] or
                        prior['cancellation_watermark'] != state['cancellation_watermark'] or
                        prior.get('nested') != nested_material or
                        prior.get('count_only', False) != count_only or
                        prior.get('model_input_binding') != model_input_binding):
                    raise PolicyDenied('generic budget usage id was reused')
                if prior['state'] == 'RELEASED':
                    raise PolicyDenied('released generic reservation cannot redispatch')
                return prior['receipt']
            held = {}
            if nested is not None and any(item.get('nested') and
                    item['nested']['binding']['child_work_ref'] == nested.child_work_ref
                    for item in state['reservations'].values()):
                raise PolicyDenied('helper activation already has a parent reservation')
            if not count_only and not model_input and sum(item['state'] == 'RESERVED' and not item.get('count_only', False) and not item.get('model_input_binding')
                    for item in state['reservations'].values()) >= state['concurrency_limit']:
                raise PolicyDenied('generic budget concurrency exhausted')
            for reservation in state['reservations'].values():
                if reservation['state'] == 'RESERVED':
                    for key, amount in reservation['usage']['charged_units']:
                        held[key] = held.get(key, 0) + amount
            for key, amount in usage.charged_units:
                if (state['quota'][key] is not None and
                        state['consumed'].get(key, 0) + held.get(key, 0) + amount > state['quota'][key]):
                    raise PolicyDenied('generic budget quota exhausted: ' + key)
            state['reservations'][usage.usage_id] = {
                'state': 'RESERVED', 'receipt': identity, 'usage': material,
                'task_fence': state['task_fence'],
                'cancellation_watermark': state['cancellation_watermark'], 'nested': nested_material,
                **({'count_only': True} if count_only else {}),
                **({'model_input_binding': model_input_binding} if model_input else {})}
            self._generic_budget_commit(connection, task, expected, state)
            if owns:
                connection.commit()
        return identity

    def generic_budget_settle(self, task, *, expected, reservation_ref, actual_usage=None, nested=None, connection=None):
        """Consume a held reservation or release unused work, without dispatch."""
        owns = connection is None
        with self.connect() if owns else nullcontext(connection) as connection:
            if owns:
                connection.execute('BEGIN IMMEDIATE')
            state = self._generic_budget_current(connection, task, expected, dispatch=False)
            matches = [item for item in state['reservations'].values()
                       if item['receipt'] == reservation_ref]
            if len(matches) != 1:
                raise PolicyDenied('generic budget reservation is missing')
            reservation = matches[0]
            measurement = None
            if reservation.get('nested') is not None:
                if nested is None or self._generic_nested_binding(connection, task, nested) != reservation['nested']:
                    raise PolicyDenied('nested budget lineage differs')
                child = connection.execute('SELECT status,checkpoint_json,started_at FROM helper_activations '
                    'WHERE activation_id=?', (nested.child_work_ref,)).fetchone()
                if child['status'] not in {'SUCCEEDED', 'FAILED', 'CANCELED'}:
                    raise PolicyDenied('nested helper resources remain open')
                native = json.loads(child['checkpoint_json'] or '{}').get('native_usage')
                if actual_usage is None:
                    child_operation = connection.execute('SELECT 1 FROM operations WHERE owner_scope=? '
                        "AND handle_id IN (?,?)", (self.owner_scope,
                        'helper-operation-' + reservation['nested']['helper_id'] + '-' + nested.child_work_ref,
                        'helper-operation-' + reservation['nested']['helper_id'])).fetchone()
                    if child_operation is not None or native:
                        raise PolicyDenied('executed helper cannot be released as unused')
                else:
                    # These counters were already charged by parent_policy at each
                    # boundary. Preserve the proof, never charge them a second time.
                    if (type(native) is not dict or any(type(native.get(k)) is not int or native[k] < 0
                            for k in ('model_turns', 'tool_calls'))):
                        raise PolicyDenied('helper native usage measurement is incomplete')
                    if dict(actual_usage.charged_units) != {'helper': 1}:
                        raise PolicyDenied('helper supplemental dimensions are not measured')
                    measurement = {'native_usage': native, 'status': child['status'],
                                   'normal_counters_already_charged': True}
            elif nested is not None:
                raise PolicyDenied('reservation is not nested')
            if (reservation['task_fence'] != state['task_fence'] or
                    reservation['cancellation_watermark'] != state['cancellation_watermark']):
                raise PolicyDenied('generic reservation belongs to a superseded task binding')
            actual = None if actual_usage is None else json.loads(json.dumps(
                asdict(actual_usage), default=lambda value: value.isoformat()))
            target = 'RELEASED' if actual is None else 'CONSUMED'
            if reservation['state'] != 'RESERVED':
                if reservation['state'] == target and reservation.get('actual') == actual:
                    return reservation_ref + ':' + target.lower()
                raise PolicyDenied('generic budget reservation already settled differently')
            if actual is not None:
                original = reservation['usage']
                for key in ('task_id', 'owner_scope', 'operation_ref', 'workload_class'):
                    if actual[key] != original[key]:
                        raise PolicyDenied('generic budget settlement binding differs')
                held = dict(original['charged_units'])
                for key, amount in actual_usage.charged_units:
                    if amount > held.get(key, 0):
                        raise PolicyDenied('generic budget settlement exceeds reservation')
                for key, amount in actual_usage.charged_units:
                    state['consumed'][key] = state['consumed'].get(key, 0) + amount
            reservation.update(state=target, actual=actual, measurement=measurement)
            if measurement is not None:
                state['metered_totals']['helper'] = state['metered_totals'].get('helper', 0) + 1
            self._generic_budget_commit(connection, task, expected, state)
            if owns:
                connection.commit()
        return reservation_ref + ':' + target.lower()

    def _generic_nested_binding(self, connection, task, nested):
        from src.domain.generic_capabilities.execution import canonical_hash
        if nested.parent_task_id != task.task_id or nested.workload_class != 'helper':
            raise PolicyDenied('only original helper activations support nested accounting')
        if dict(nested.reserved_units) != {'helper': 1}:
            raise PolicyDenied('nested helper supplemental dimensions are not measured')
        row = connection.execute('SELECT h.owner_scope,h.parent_operation_id,h.helper_id,'
            'h.current_activation_id,h.contract_slice_json,a.checkpoint_json FROM helpers h '
            'JOIN helper_activations a ON a.helper_id=h.helper_id WHERE a.activation_id=?',
            (nested.child_work_ref,)).fetchone()
        if (row is None or row['owner_scope'] != self.owner_scope or
                row['parent_operation_id'] != task.task_id or
                row['current_activation_id'] != nested.child_work_ref):
            raise PolicyDenied('nested helper original parent or activation differs')
        contract = json.loads(row['contract_slice_json'])
        lineage = json.loads(row['checkpoint_json'] or '{}').get('native_budget_lineage')
        if type(lineage) is not dict or any(lineage.get(key) != value for key, value in {
                'helper_id': row['helper_id'], 'activation_id': nested.child_work_ref,
                'parent_task_id': task.task_id, 'owner_scope': self.owner_scope,
                'parent_activation_epoch': task.activation_epoch,
                'parent_budget': asdict(task.budget), 'contract_hash': canonical_hash(contract)}.items()):
            raise PolicyDenied('nested helper original budget lineage is missing or stale')
        parent_ref = 'native-task-budget:' + task.task_id + ':' + canonical_hash(
            {'budget': asdict(task.budget), 'activation_epoch': task.activation_epoch})
        preimage = {key: value for key, value in lineage.items() if key != 'child_budget_grant_ref'}
        if (nested.child_budget_binding_ref != lineage.get('child_budget_grant_ref') or
                lineage.get('parent_budget_grant_ref') != parent_ref or
                lineage.get('child_budget_grant_ref') != 'native-helper-budget:' + nested.child_work_ref + ':' + canonical_hash(preimage)):
            raise PolicyDenied('nested helper budget grant fingerprint differs')
        return {'binding': json.loads(json.dumps(asdict(nested), default=lambda v: v.isoformat())),
                'helper_id': row['helper_id'], 'contract': contract, 'native_budget_lineage': lineage}
