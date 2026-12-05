"""Incremental original-event measurements in the single original budget row."""
import json
from contextlib import nullcontext


class GenericMeteringMixin:
    def generic_budget_measure(self, task, *, connection=None):
        owns = connection is None
        with self.connect() if owns else nullcontext(connection) as tx:
            if owns:
                tx.execute('BEGIN IMMEDIATE')
            state = self._generic_budget_snapshot(tx, task)
            expected = dict(state)
            receipts = state['measurement_receipts']
            policy = tx.execute('SELECT data_json FROM resource_policy WHERE deployment_id=?',
                                (self.deployment_id,)).fetchone()
            configured = json.loads(policy[0]).get('generic_budget_limits', {})
            enabled = {key: task.budget.max_tool_calls for key in
                ('validation', 'invocation', 'retry', 'background_process', 'provider_job')}
            enabled.update(configured)
            def reserved_count(dimension, handle, key, epoch=None):
                # Original entry receipt already consumed this exact unit.
                # Keep its later event/bytes, without charging the same work twice.
                return any(item['state'] == 'CONSUMED' and
                    (binding := item.get('entry_binding')) and
                    binding['dimension'] == dimension and binding['handle'] == handle and
                    binding['key'] == key and (epoch is None or binding['epoch'] == epoch)
                    for item in state['reservations'].values())
            handles, pending = {task.task_id}, [task.task_id]
            while pending:
                parent = pending.pop()
                rows = tx.execute("SELECT DISTINCT o.handle_id FROM helpers h JOIN helper_activations a "
                    "ON a.helper_id=h.helper_id JOIN operations o ON o.owner_scope=h.owner_scope AND "
                    "(o.handle_id='helper-operation-'||h.helper_id||'-'||a.activation_id OR "
                    "o.handle_id='helper-operation-'||h.helper_id) WHERE h.owner_scope=? "
                    'AND h.parent_operation_id=?', (self.owner_scope, parent)).fetchall()
                for row in rows:
                    if row['handle_id'] not in handles:
                        handles.add(row['handle_id']);pending.append(row['handle_id'])
            changed = False
            for handle in sorted(handles):
                for process in tx.execute("SELECT execution_id FROM tool_executions WHERE owner_scope=? "
                        "AND handle_id=? AND tool_id='process.run' AND dispatched_at IS NOT NULL",
                        (self.owner_scope, handle)):
                    ref = 'process-dispatch:' + process['execution_id']
                    if ref not in receipts:
                        receipts[ref] = {'handle_id': handle, 'source_type': 'original_process_dispatch',
                            'units': {} if reserved_count('background_process', handle, process['execution_id']) else {'background_process': 1}, 'unmeasured': [],
                            'charged_units': {}}
                        if receipts[ref]['units']:
                            receipts[ref]['charged_units'] = {'background_process': 1} if 'background_process' in enabled else {}
                            state['metered_totals']['background_process'] = state['metered_totals'].get('background_process', 0) + 1
                        changed = True
                rows = tx.execute("SELECT event_id,event_type,payload_json FROM domain_events WHERE stream_id=? "
                    "AND event_type IN ('model.responded','runtime.tool_metered','generic.external_provider_admitted','generic.validation_observed') "
                    'ORDER BY stream_seq', ('chain:' + handle,)).fetchall()
                for row in rows:
                    ref = 'event:' + row['event_id']
                    if ref in receipts:
                        continue
                    payload = json.loads(row['payload_json'])
                    units, missing = {}, []
                    kind = row['event_type']
                    if kind == 'generic.external_provider_admitted':
                        pin = payload.get('provider_pin') or {}
                        if pin.get('principal_scope') != self.owner_scope:
                            missing.append('provider_job:owner_scope_unverified')
                        else:
                            if not reserved_count('provider_job', handle, payload.get('idempotency_key_hash'), payload.get('activation_epoch')):
                                units['provider_job'] = 1
                    else:
                        meter = payload.get('native_metering') if kind == 'model.responded' else payload
                        if (type(meter) is not dict or meter.get('owner_scope') != self.owner_scope or
                                meter.get('handle_id') != handle or type(meter.get('activation_epoch')) is not int):
                            missing.append('measurement:original_scope_epoch_missing')
                        else:
                            # Logical boundary bytes are not network traffic or
                            # provider token estimates. Their serialization is pinned.
                            if meter.get('serialization') == 'logical-json-utf8:ensure_ascii=false,sort_keys=true,separators=comma-colon:v1':
                                for dimension in ('input_bytes', 'output_bytes'):
                                    value = meter.get(dimension)
                                    if type(value) is int and value >= 0:
                                        tool_entry = None
                                        if kind == 'runtime.tool_metered' and dimension == 'input_bytes':
                                            tool_entry = next((item for item in state['reservations'].values()
                                                if item['state'] == 'CONSUMED' and
                                                (binding := item.get('entry_binding')) and
                                                binding['dimension'] == 'invocation' and binding['handle'] == handle and
                                                binding['epoch'] == meter['activation_epoch'] and binding['key'] == meter.get('call_id')), None)
                                            if tool_entry and 'input_bytes' in dict(tool_entry['usage']['charged_units']):
                                                if (dict(tool_entry['usage']['charged_units'])['input_bytes'] != value or
                                                        tool_entry.get('entry_payload_hash') != meter.get('input_payload_hash')):
                                                    missing.append('input_bytes:tool_admission_binding_unverified')
                                                continue  # Original invocation already admitted these bytes.
                                            if tool_entry is None and meter.get('budget_entry_rejected'):
                                                continue  # Refusal without admission consumed no tool input.
                                        admission = meter.get('input_admission') if dimension == 'input_bytes' else None
                                        if admission:
                                            reservation = state['reservations'].get(admission.get('usage_id')) if type(admission) is dict else None
                                            binding = reservation.get('model_input_binding') if reservation else None
                                            if (binding and reservation['state'] == 'CONSUMED' and
                                                    reservation['receipt'] == admission.get('receipt') and
                                                    binding['handle'] == handle and binding['epoch'] == meter['activation_epoch'] and
                                                    all(admission.get(k) == v for k, v in binding.items()) and
                                                    dict(reservation['usage']['charged_units']) == {'input_bytes': value} and
                                                    admission.get('input_bytes') == value):
                                                pass  # Original admission already measured and consumed this input.
                                            else:
                                                missing.append('input_bytes:admission_binding_unverified')
                                        else:
                                            units[dimension] = value
                                    else:
                                        missing.append(dimension + ':not_observed')
                            if kind == 'generic.validation_observed':
                                if meter.get('validator') == 'native_calculator_input_schema' and type(meter.get('succeeded')) is bool:
                                    if not reserved_count('validation', handle, meter.get('call_id'), meter.get('activation_epoch')):
                                        units['validation'] = 1
                                else:
                                    missing.append('validation:validator_identity_unverified')
                            elif kind == 'runtime.tool_metered':
                                if not reserved_count('invocation', handle, meter.get('call_id'), meter.get('activation_epoch')) and not meter.get('budget_entry_rejected'):
                                    units['invocation'] = 1
                                if meter.get('retry_after_failure') is True:
                                    if not reserved_count('retry', handle, meter.get('call_id'), meter.get('activation_epoch')) and not meter.get('budget_entry_rejected'):
                                        units['retry'] = 1
                            else:
                                usage = payload.get('usage')
                                total = usage.get('total_tokens') if type(usage) is dict else None
                                if type(total) is not int or total < 0:
                                    total = None
                                    for left, right in (('input_tokens','output_tokens'), ('prompt_tokens','completion_tokens')):
                                        if type(usage) is dict and all(type(usage.get(k)) is int and usage[k] >= 0 for k in (left,right)):
                                            total = usage[left] + usage[right];break
                                if total is None:
                                    missing.append('tokens:provider_usage_missing')
                                else:
                                    units['tokens'] = total
                    receipts[ref] = {'handle_id': handle, 'source_type': kind,
                        'units': units, 'unmeasured': missing,
                        'charged_units': {key: value for key, value in units.items() if key in enabled}}
                    for dimension, amount in units.items():
                        state['metered_totals'][dimension] = state['metered_totals'].get(dimension, 0) + amount
                    changed = True
            # Enabling a dimension later must include its already observed
            # cumulative usage, not silently grant another fresh task budget.
            for dimension, total in state['metered_totals'].items():
                if dimension == 'helper' or dimension not in enabled:
                    continue  # Helper is charged by its atomic reservation owner.
                charged = state['measurement_charged_totals'].get(dimension, 0)
                if total > charged:
                    state['consumed'][dimension] = state['consumed'].get(dimension, 0) + total - charged
                    state['measurement_charged_totals'][dimension] = total
                    changed = True
            if changed:
                self._generic_budget_commit(tx, task, expected, state)
            if owns:
                tx.commit()
            return state

    def generic_budget_assert_measured_capacity(self, task, *, tool_id=None):
        from src.domain.agent_runtime.errors import PolicyDenied
        state = self.generic_budget_measure(task)
        with self.connect() as tx:
            policy = tx.execute('SELECT data_json FROM resource_policy WHERE deployment_id=?',
                                (self.deployment_id,)).fetchone()
        limits = json.loads(policy[0]).get('generic_budget_limits', {})
        dimensions = {'tokens', 'input_bytes', 'output_bytes'}
        if tool_id is not None:
            dimensions.add('invocation')
        if tool_id == 'python.calculate':
            dimensions.add('validation')
        for dimension in dimensions.intersection(limits):
            if any(any(reason.startswith(dimension + ':') or reason.startswith('measurement:')
                       for reason in receipt['unmeasured']) for receipt in state['measurement_receipts'].values()):
                raise PolicyDenied('supplemental budget measurement incomplete: ' + dimension)
            if state['consumed'].get(dimension, 0) >= state['quota'][dimension]:
                raise PolicyDenied('observed supplemental budget exhausted: ' + dimension)
