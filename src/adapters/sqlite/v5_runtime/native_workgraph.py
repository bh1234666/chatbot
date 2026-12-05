"""Native model tool proposals projected through the existing WorkGraph owner.

The common Runtime remains the only executor. This port records the actual
pre-dispatch call plan and binds graph nodes to durable native observations.
"""
from dataclasses import asdict
import json
import hashlib
from src.domain.agent_runtime import AgentWorkPlanProposal, EffectOutcome, ToolObservation, canonical_hash
from src.domain.agent_runtime.errors import ContractMismatch


class NativeWorkGraphPort:
    def __init__(self, lifecycle):
        self.lifecycle=lifecycle
        self.adapter=lifecycle.adapter
        self.store=lifecycle.store

    def external_attempt_observation(self, tx, task_id, attempt):
        """Locate the exact original graph observation containing this effect."""
        rows = tx.execute("SELECT event_id,payload_json FROM domain_events WHERE correlation_id=? "
                          "AND event_type='agent_runtime.native_tool_observed'", (task_id,)).fetchall()
        found = []
        for row in rows:
            observed = json.loads(row['payload_json']); fact = observed.get('fact') or {}
            if (not observed.get('reconciled_from_observation')
                    and observed.get('owner_scope') == self.adapter.owner_scope
                    and fact.get('tool_id') == attempt['capability']
                    and any(r.get('attempt_id') == attempt['attempt_id'] for r in fact.get('receipts') or [])):
                found.append({**observed, 'event_id':row['event_id']})
        if len(found) != 1:
            raise ContractMismatch('effect does not identify one original graph observation')
        observed = found[0]
        plan_row = tx.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type='agent_runtime.native_plan_committed' AND json_extract(payload_json,'$.graph_id')=? "
            "AND json_extract(payload_json,'$.graph_version')=?",(task_id,observed['graph_id'],observed['graph_version'])).fetchone()
        plan = json.loads(plan_row[0]) if plan_row else {}
        index = int(observed['node_id'].removeprefix('call-'))
        call = (plan.get('tool_calls') or [])[index]
        contract = tx.execute('SELECT revision FROM task_contracts WHERE handle_id=? AND owner_scope=?',
                              (task_id,self.adapter.owner_scope)).fetchone()
        if (plan.get('activation_epoch') != observed['activation_epoch']
                or call.get('id') != observed['fact'].get('call_id')
                or contract is None or contract[0] != observed['fact'].get('contract_revision')):
            raise ContractMismatch('effect observation no longer matches its original call/contract')
        return observed

    def publish_reconciled_output(self,tx,task_id,attempt,observed,fact,actor_id):
        """Original graph owner records a real converted receipt, preserving history."""
        if self.external_attempt_observation(tx,task_id,attempt)!=observed:
            raise ContractMismatch('Original external observation differs')
        if (fact.get('attempt_id')!=observed['fact']['attempt_id']
                or fact.get('call_id')!=observed['fact']['call_id']
                or fact.get('status')!='ok' or not self.durable_fact(tx,task_id,self.adapter.owner_scope,fact)):
            raise ContractMismatch('Converted external output has no original durable proof')
        for ref in fact.get('evidence_refs') or []:
            if not isinstance(ref,str) or not ref.startswith('artifact:'):
                raise ContractMismatch('Converted output is not an Artifact')
            row=tx.execute("SELECT 1 FROM artifacts WHERE artifact_id=? AND owner_scope=? AND status='COMMITTED'",
                (ref[9:],self.adapter.owner_scope)).fetchone()
            if row is None:raise ContractMismatch('Converted Artifact is not committed')
        payload={key:observed[key] for key in ('task_id','owner_scope','activation_epoch','graph_id','graph_version','node_id')}
        payload.update(fact=fact,reconciled_from_observation=observed['event_id'],external_attempt_id=attempt['attempt_id'])
        event=self.store._append_event(tx,'chain:'+task_id,'agent_runtime.native_tool_observed',actor_id,
            payload,correlation_id=task_id)
        observation=ToolObservation(observation_id='native-tool-event:'+event,intent_id=fact['call_id'],
            attempt_id=fact['attempt_id'],outcome=EffectOutcome.APPLIED,output_refs=(),
            evidence_refs=tuple(fact['evidence_refs']),usage=fact.get('usage') or {},error=None,
            receipt_hash=canonical_hash(fact))
        self.adapter.apply_observation(observed['graph_id'],observed['graph_version'],observed['node_id'],
            observation,connection=tx)
        return event

    def reconcile_external_receipt(self, tx, task_id, attempt, receipt, observed, actor_id):
        """Settle effect uncertainty, retaining unfinished output/Artifact obligations."""
        current = self.external_attempt_observation(tx,task_id,attempt)
        if current != observed:
            raise ContractMismatch('original effect observation changed')
        row = tx.execute('SELECT status,receipt_json FROM external_attempts WHERE attempt_id=? AND owner_scope=?',
                         (attempt['attempt_id'],self.adapter.owner_scope)).fetchone()
        if row is None or json.loads(row['receipt_json'] or '{}') != receipt or row['status'] not in {'COMPLETED','FAILED'}:
            raise ContractMismatch('effect has no authoritative committed receipt')
        keys=(self.adapter.deployment_id,self.adapter.owner_scope,observed['graph_id'],observed['graph_version'],observed['node_id'])
        node=tx.execute('SELECT state,result_ref FROM agent_work_nodes WHERE deployment_id=? AND owner_scope=? '
                        'AND graph_id=? AND graph_version=? AND node_id=?',keys).fetchone()
        if node is None or node['state'] not in {'WAITING','PARTIAL','FAILED'}:
            raise ContractMismatch('original graph node is not awaiting an effect result')
        # A provider receipt is not a reconstructed tool output: even applied
        # effects leave this node PARTIAL until the original output owner proves
        # all requested Artifact/result obligations. Never fabricate a fact=ok.
        target='PARTIAL' if receipt['status']=='ok' else 'FAILED'
        for original in observed['fact'].get('receipts') or []:
            if original.get('attempt_id') == attempt['attempt_id']:continue
            other=tx.execute('SELECT status FROM external_attempts WHERE attempt_id=? AND owner_scope=?',
                             (original.get('attempt_id'),self.adapter.owner_scope)).fetchone()
            if other is None or other[0] not in {'COMPLETED','FAILED'}:target='WAITING'
        payload={'task_id':task_id,'owner_scope':self.adapter.owner_scope,'attempt_id':attempt['attempt_id'],
            'graph_id':observed['graph_id'],'graph_version':observed['graph_version'],'node_id':observed['node_id'],
            'original_observation_id':observed['event_id'],'prior_node_state':node['state'],'node_state':target,
            'receipt_sha256':canonical_hash(receipt),'output_obligations_verified':False}
        event=self.store._append_event(tx,'chain:'+task_id,'agent_runtime.native_external_reconciled',actor_id,
                                      payload,correlation_id=task_id)
        tx.execute('UPDATE agent_work_nodes SET state=?,version=version+1,result_ref=? WHERE deployment_id=? '
                   'AND owner_scope=? AND graph_id=? AND graph_version=? AND node_id=?',
                   (target,'native-external-reconciled:'+event,*keys))
        return payload

    def prepare(self, task_id, activation_epoch, iteration, tool_calls, model_turn_id):
        task=self.adapter.runtime.read_task(task_id)
        context=self.adapter._operation_context_for_task(task_id)
        token=canonical_hash({'task':task_id,'epoch':activation_epoch,'iteration':iteration,'calls':tool_calls})
        nodes=[]
        for index,call in enumerate(tool_calls):
            wire=call.get('function',{}).get('name','unknown')
            identity=self.lifecycle.native.dispatcher.resolve_tool_identity(wire)
            nodes.append({'node_id':f'call-{index}','purpose':'Execute the model-proposed tool call',
                'kind':'native_tool_call','capability_id':identity.get('canonical_tool_id') or wire,
                'input_refs':(f'native-call:{token}:{index}',),'expected_observations':('native_tool_observed',)})
        proposal=AgentWorkPlanProposal(proposal_id='native-batch-'+token,task_id=task_id,
            goal_revision=task.goal_revision,base_graph_version=0,plan_kind='native-model-tool-batch',
            summary='Tool calls proposed by the current native model turn',node_proposals=tuple(nodes),
            assumptions=(),requested_capabilities=tuple(node['capability_id'] for node in nodes),
            model_turn_id=model_turn_id or f'native-model:{task_id}:{activation_epoch}:{iteration}')
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            current=tx.execute('SELECT o.status,c.activation_epoch FROM operations o JOIN runtime_checkpoints c '
                'ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope WHERE o.handle_id=? AND o.owner_scope=?',
                (task_id,self.adapter.owner_scope)).fetchone()
            if current is None or current['status']!='running' or current['activation_epoch']!=activation_epoch:
                raise ContractMismatch('native graph proposal activation is stale')
            prior=tx.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? AND event_type='agent_runtime.native_plan_committed' "
                "AND json_extract(payload_json,'$.proposal.proposal_id')=?",(task_id,proposal.proposal_id)).fetchone()
            if prior:return json.loads(prior[0])
            graph=self.adapter.validate_and_commit(proposal,connection=tx)
            tx.execute('UPDATE agent_tasks SET graph_id=?,version=version+1 WHERE deployment_id=? AND owner_scope=? AND task_id=?',
                (graph.graph_id,self.adapter.deployment_id,self.adapter.owner_scope,task_id))
            payload={'task_id':task_id,'owner_scope':self.adapter.owner_scope,'activation_epoch':activation_epoch,
                'graph_id':graph.graph_id,'graph_version':graph.version,'goal_revision':task.goal_revision,
                'proposal':asdict(proposal),'tool_calls':tool_calls,
                'input_watermark':tx.execute('SELECT COALESCE(MAX(queue_seq),0) FROM interrupt_queue WHERE handle_id=? AND owner_scope=?',
                    (task_id,self.adapter.owner_scope)).fetchone()[0]}
            self.store._append_event(tx,f'chain:{task_id}','agent_runtime.native_plan_committed',
                context.principal.principal_id,payload,correlation_id=task_id)
        return payload

    def supersede(self,task_id,calls,reason):
        """Project only the common input owner's confirmed undispatched suffix."""
        context=self.adapter._operation_context_for_task(task_id)
        ids={call.get('id') for call in calls}
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            plans=tx.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? AND event_type='agent_runtime.native_plan_committed'",
                (task_id,)).fetchall()
            for row in plans:
                binding=json.loads(row[0])
                inputs=tx.execute('SELECT interrupt_id FROM interrupt_queue WHERE handle_id=? AND owner_scope=? AND queue_seq>?',
                    (task_id,self.adapter.owner_scope,binding['input_watermark'])).fetchall()
                if not inputs:continue
                for index,call in enumerate(binding['tool_calls']):
                    if call.get('id') not in ids:continue
                    node=tx.execute('SELECT state,result_ref FROM agent_work_nodes WHERE deployment_id=? AND owner_scope=? '
                        'AND graph_id=? AND graph_version=? AND node_id=?',(self.adapter.deployment_id,self.adapter.owner_scope,
                        binding['graph_id'],binding['graph_version'],f'call-{index}')).fetchone()
                    if node is None or node['state']!='PENDING' or node['result_ref'] is not None:continue
                    event=self.store._append_event(tx,f'chain:{task_id}','agent_runtime.native_plan_superseded',context.principal.principal_id,
                        {'task_id':task_id,'graph_id':binding['graph_id'],'node_id':f'call-{index}',
                            'source_input_ids':[item[0] for item in inputs],'call_id':call.get('id'),'reason':reason,
                            'not_dispatched':True},correlation_id=task_id)
                    tx.execute("UPDATE agent_work_nodes SET state='SKIPPED',version=version+1,result_ref=? "
                        'WHERE deployment_id=? AND owner_scope=? AND graph_id=? AND graph_version=? AND node_id=?',
                        ('native-plan-superseded:'+event,self.adapter.deployment_id,self.adapter.owner_scope,
                         binding['graph_id'],binding['graph_version'],f'call-{index}'))

    def _recovered_helper_observation(self, tx, binding, index, fact, reference, current):
        """Admit an old plan's result only through the current recovery owner."""
        from backend import runtime_ownership
        task_id = binding['task_id']
        claim = runtime_ownership.current(self.store, task_id)
        if (current is None or current['status'] != 'running' or claim is None or
                claim['activation_epoch'] != current['activation_epoch'] or
                not runtime_ownership.matches(self.store, tx, claim) or
                current['activation_epoch'] <= binding['activation_epoch'] or
                fact.get('tool_id') != 'agent.delegate'):
            return False
        original = tx.execute("SELECT payload_json FROM domain_events WHERE event_id=? "
            "AND correlation_id=? AND event_type IN "
            "('helper.delegation_dispatch_pending','helper.delegation_receipt_committed')",
            (reference, task_id)).fetchone()
        plan = tx.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type='agent_runtime.native_plan_committed' "
            "AND json_extract(payload_json,'$.graph_id')=? "
            "AND json_extract(payload_json,'$.graph_version')=?",
            (task_id, binding['graph_id'], binding['graph_version'])).fetchone()
        task = tx.execute('SELECT goal_revision FROM agent_tasks WHERE deployment_id=? '
            'AND owner_scope=? AND task_id=?',
            (self.adapter.deployment_id, self.adapter.owner_scope, task_id)).fetchone()
        if original is None or plan is None or task is None or json.loads(plan[0]) != binding:
            return False
        receipt = json.loads(original[0])
        calls = binding.get('tool_calls') or []
        return bool(0 <= index < len(calls) and
            receipt.get('owner_scope') == self.adapter.owner_scope and
            receipt.get('tool_call') == calls[index] and
            receipt.get('attempt_id') == fact.get('attempt_id') and
            receipt.get('contract_revision') == fact.get('contract_revision') and
            calls[index].get('id') == fact.get('call_id') and
            task['goal_revision'] == binding['goal_revision'] and
            self.durable_fact(tx, task_id, self.adapter.owner_scope, fact))

    def observe(self, binding, index, fact, *, recovered_delegation_ref=None):
        task_id=binding['task_id'];context=self.adapter._operation_context_for_task(task_id)
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            current=tx.execute('SELECT o.status,c.activation_epoch FROM operations o JOIN runtime_checkpoints c '
                'ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope WHERE o.handle_id=? AND o.owner_scope=?',
                (task_id,self.adapter.owner_scope)).fetchone()
            recovered = False
            if current is None or current['status']!='running' or current['activation_epoch']!=binding['activation_epoch']:
                recovered = bool(recovered_delegation_ref and self._recovered_helper_observation(
                    tx, binding, index, fact, recovered_delegation_ref, current))
                if not recovered:
                    raise ContractMismatch('native graph observation activation is stale')
            event_id=self.store._append_event(tx,f'chain:{task_id}','agent_runtime.native_tool_observed',
                context.principal.principal_id,{'task_id':task_id,'owner_scope':self.adapter.owner_scope,
                    'activation_epoch':binding['activation_epoch'],'graph_id':binding['graph_id'],
                    'graph_version':binding['graph_version'],'node_id':f'call-{index}','fact':fact,
                    **({'recovered_delegation_ref': recovered_delegation_ref,
                        'observed_activation_epoch': current['activation_epoch']} if recovered else {})},correlation_id=task_id)
            outcome=EffectOutcome.APPLIED if fact.get('status')=='ok' else EffectOutcome.UNKNOWN if (
                fact.get('side_effect_state')=='UNKNOWN' or fact.get('status') in {'unknown','waiting'}) else EffectOutcome.CONFIRMED_NOT_APPLIED
            observation=ToolObservation(observation_id='native-tool-event:'+event_id,
                intent_id=str(fact.get('call_id') or ''),attempt_id=str(fact.get('attempt_id') or ''),
                outcome=outcome,output_refs=(),evidence_refs=tuple(fact.get('evidence_refs') or []),
                usage=fact.get('usage') or {},error=fact.get('error'),receipt_hash=canonical_hash(fact))
            self.adapter.apply_observation(binding['graph_id'],binding['graph_version'],f'call-{index}',observation,connection=tx)
            # Reuse the common Runtime's existing no-effect/implicit-obligation
            # rule. The failed call remains durable; only its graph obligation
            # is skipped, and settlement revalidates the original observation.
            from backend.domain import nonblocking_predispatch_tool_failure
            if nonblocking_predispatch_tool_failure(fact):
                tx.execute("UPDATE agent_work_nodes SET state='SKIPPED',version=version+1,result_ref=? "
                    'WHERE deployment_id=? AND owner_scope=? AND graph_id=? AND graph_version=? AND node_id=?',
                    ('native-tool-advisory:'+event_id,self.adapter.deployment_id,self.adapter.owner_scope,
                     binding['graph_id'],binding['graph_version'],f'call-{index}'))

    def _verified_stopped(self, connection, task_id, binding, index, stop_event_id):
        row=connection.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
            "AND event_type='runtime.tool_result_skipped'",(stop_event_id,task_id)).fetchone()
        if row is None or not 0<=index<len(binding.get('tool_calls') or []):return False
        stop=json.loads(row[0]);fact=stop.get('fact') or {};call=binding['tool_calls'][index]
        expected={'owner_scope':self.adapter.owner_scope,'activation_epoch':binding['activation_epoch'],
            'graph_id':binding['graph_id'],'graph_version':binding['graph_version'],
            'call_id':call.get('id'),'status':'skipped','side_effect_state':'NOT_DISPATCHED'}
        if any(stop.get(key)!=value for key,value in expected.items()):return False
        if (fact.get('call_id')!=call.get('id') or fact.get('status')!='skipped'
                or fact.get('side_effect_state')!='NOT_DISPATCHED'
                or fact.get('error_code')!='TOOL_CALL_NOT_DISPATCHED'
                or fact.get('execution_id') or fact.get('receipts') or fact.get('evidence_refs')
                or fact.get('contract_requirement')=='explicit' or call.get('contract_required') is True):return False
        blockers={item.get('id') for item in binding['tool_calls'][:index]}
        if stop.get('blocked_by_call_id') not in blockers:return False
        blocker=connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type='agent_runtime.native_tool_observed' AND json_extract(payload_json,'$.graph_id')=? "
            "AND json_extract(payload_json,'$.fact.call_id')=?",
            (task_id,binding['graph_id'],stop['blocked_by_call_id'])).fetchone()
        if blocker is None:return False
        blocked=json.loads(blocker[0])
        if (blocked.get('owner_scope')!=self.adapter.owner_scope
                or blocked.get('activation_epoch')!=binding['activation_epoch']
                or blocked.get('graph_version')!=binding['graph_version']
                or (blocked.get('fact') or {}).get('status') not in {'failed','waiting','unknown','canceled'}):return False
        evidence=connection.execute("SELECT 1 FROM domain_events WHERE correlation_id=? AND "
            "((event_type='agent_runtime.native_tool_observed' AND json_extract(payload_json,'$.fact.call_id')=?) "
            "OR (event_type='tool.read_observation_committed' AND json_extract(payload_json,'$.call_id')=?)) LIMIT 1",
            (task_id,call.get('id'),call.get('id'))).fetchone()
        return evidence is None

    def _recovery_dispatch_absent(self, tx, task_id, call, allowed_result=None):
        """Recheck the original dispatch intent and atomic evidence, including at settlement."""
        ledger = tx.execute('SELECT generic_json FROM agent_runtime_budget_usage '
            'WHERE deployment_id=? AND owner_scope=? AND task_id=?',
            (self.adapter.deployment_id, self.adapter.owner_scope, task_id)).fetchone()
        entries = [item.get('entry_binding') or {} for item in
                   (json.loads(ledger[0]).get('reservations', {}).values() if ledger else [])]
        if not any(item.get('handle') == task_id and item.get('dimension') == 'invocation' for item in entries):
            return False
        if any(item.get('handle') == task_id and item.get('dimension') == 'invocation'
               and item.get('key') == call['id'] for item in entries):
            return False
        evidence = tx.execute("SELECT 1 FROM domain_events WHERE correlation_id=? AND "
            "((event_type IN ('tool.read_observation_committed','runtime.tool_metered') "
            "AND json_extract(payload_json,'$.call_id')=?) OR (event_type='agent_runtime.native_tool_observed' "
            "AND json_extract(payload_json,'$.fact.call_id')=?)) LIMIT 1", (task_id, call['id'], call['id'])).fetchone()
        if evidence:
            return False
        rows = tx.execute('SELECT call_json,result_json FROM context_compactions WHERE handle_id=? AND owner_scope=? '
            "AND json_extract(call_json,'$.id')=?", (task_id, self.adapter.owner_scope, call['id'])).fetchall()
        if not rows:
            return True
        if allowed_result is None:
            return False
        from backend.domain import Runtime
        from .native_tool_evidence import verified_tool_exchange
        fact = Runtime._tool_fact(call, allowed_result, None)
        exchange = verified_tool_exchange(tx, task_id, self.adapter.owner_scope, fact)
        return bool(exchange and exchange['call'] == call and exchange['result'] == allowed_result
                    and all(json.loads(row['call_json']) == call
                            and json.loads(row['result_json']) == allowed_result for row in rows))

    def _verified_recovery_retirement(self, tx, task_id, binding, index, event_id):
        row = tx.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
            "AND event_type='agent_runtime.native_unexecuted_recovery_retired'", (event_id, task_id)).fetchone()
        if row is None or not 0 <= index < len(binding.get('tool_calls') or []):
            return False
        value = json.loads(row[0]); result = value.get('result') or {}
        call = binding['tool_calls'][index]
        canonical = binding['proposal']['node_proposals'][index]['capability_id']
        return (value.get('owner_scope') == self.adapter.owner_scope and value.get('task_id') == task_id
            and value.get('graph_id') == binding['graph_id'] and value.get('graph_version') == binding['graph_version']
            and value.get('original_activation_epoch') == binding['activation_epoch']
            and value.get('tool_call') == binding['tool_calls'][index]
            and value.get('dispatch_ledger_checked') is True
            and type(value.get('observed_activation_epoch')) is int
            and value['observed_activation_epoch'] > binding['activation_epoch']
            and result.get('status') == 'skipped' and result.get('side_effect_state') == 'NOT_DISPATCHED'
            and result.get('call_id') == call.get('id')
            and result.get('canonical_tool_id') == canonical
            and result.get('wire_tool_id') == call['function']['name']
            and (result.get('content', {}).get('error') or {}).get('code') == 'TOOL_CALL_NOT_DISPATCHED'
            and not result.get('receipts') and not result.get('execution_id') and not result.get('evidence_refs')
            and self._recovery_dispatch_absent(tx, task_id, call, result))

    def recover_interrupted_batch(self, task_id, calls, completed_tools, missing_ids):
        """The original graph retires only proposals with proven absent dispatch entries."""
        from backend import runtime_ownership
        from backend.domain import DomainFault, new_id
        context = self.adapter._operation_context_for_task(task_id)
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            claim = runtime_ownership.current(self.store, task_id)
            if claim is None or not runtime_ownership.matches(self.store, tx, claim):
                raise ContractMismatch('Recovered batch requires its current original Runtime owner')
            rows = tx.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type='agent_runtime.native_plan_committed'", (task_id,)).fetchall()
            plans = [json.loads(row[0]) for row in rows]
            plans = [plan for plan in plans if plan.get('owner_scope') == self.adapter.owner_scope
                and any(call.get('id') in {item.get('id') for item in calls} for call in plan.get('tool_calls') or [])]
            if len(plans) != 1 or plans[0].get('tool_calls') != calls:
                raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                                  'Original tool batch does not identify one exact native plan')
            binding = plans[0]
            contract = tx.execute('SELECT revision FROM task_contracts WHERE handle_id=? AND owner_scope=?',
                (task_id, self.adapter.owner_scope)).fetchone()
            if contract is None:
                raise ContractMismatch('Original interrupted batch contract is unavailable')
            if claim['activation_epoch'] <= binding['activation_epoch']:
                raise ContractMismatch('Interrupted batch must be recovered by a newer original execution')
            ledger = tx.execute('SELECT generic_json FROM agent_runtime_budget_usage '
                'WHERE deployment_id=? AND owner_scope=? AND task_id=?',
                (self.adapter.deployment_id, self.adapter.owner_scope, task_id)).fetchone()
            reservations = json.loads(ledger[0]).get('reservations', {}) if ledger else {}
            entries = [value.get('entry_binding') or {} for value in reservations.values()]
            if missing_ids and not any(entry.get('handle') == task_id and entry.get('dimension') == 'invocation'
                                       for entry in entries):
                raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                                  'The original invocation dispatch ledger is unavailable')
            retired = {}
            by_call = {fact.get('call_id'): fact for fact in completed_tools}
            for index, call in enumerate(calls):
                keys = (self.adapter.deployment_id, self.adapter.owner_scope,
                        binding['graph_id'], binding['graph_version'], f'call-{index}')
                node = tx.execute('SELECT state,result_ref FROM agent_work_nodes WHERE deployment_id=? '
                    'AND owner_scope=? AND graph_id=? AND graph_version=? AND node_id=?', keys).fetchone()
                if node is None:
                    raise ContractMismatch('Original interrupted graph node is unavailable')
                fact = by_call.get(call.get('id'))
                if fact and (fact.get('side_effect_state') == 'UNKNOWN' or fact.get('status') == 'unknown'):
                    raise DomainFault(409, 'SIDE_EFFECT_UNKNOWN', 'execution',
                        'The latest original attempt remains uncertain and cannot be replayed or retired', retryable=False)
                if call.get('id') not in missing_ids:
                    if fact and node['state'] == 'PENDING':
                        if not self.durable_fact(tx, task_id, self.adapter.owner_scope, fact):
                            raise DomainFault(409, 'MODEL_TOOL_BATCH_RECOVERY_UNPROVEN', 'recovery',
                                              'Recovered original tool fact has no durable receipt')
                        event = self.store._append_event(tx, 'chain:' + task_id, 'agent_runtime.native_tool_observed',
                            context.principal.principal_id, {'task_id': task_id, 'owner_scope': self.adapter.owner_scope,
                                'activation_epoch': binding['activation_epoch'], 'observed_activation_epoch': claim['activation_epoch'],
                                'graph_id': binding['graph_id'], 'graph_version': binding['graph_version'],
                                'node_id': f'call-{index}', 'fact': fact, 'recovered_batch_observation': True}, correlation_id=task_id)
                        observation = ToolObservation(observation_id='native-tool-event:' + event,
                            intent_id=call['id'], attempt_id=fact['attempt_id'], outcome=EffectOutcome.APPLIED,
                            output_refs=(), evidence_refs=tuple(fact.get('evidence_refs') or []),
                            usage=fact.get('usage') or {}, error=None, receipt_hash=canonical_hash(fact))
                        self.adapter.apply_observation(binding['graph_id'], binding['graph_version'],
                                                       f'call-{index}', observation, connection=tx)
                    continue
                prior_ref = str(node['result_ref'] or '')
                if node['state'] == 'SKIPPED' and prior_ref.startswith('native-recovery-retired:'):
                    event_id = prior_ref.removeprefix('native-recovery-retired:')
                    if not self._verified_recovery_retirement(tx, task_id, binding, index, event_id):
                        raise ContractMismatch('Original recovery retirement proof differs')
                    prior = tx.execute('SELECT payload_json FROM domain_events WHERE event_id=?', (event_id,)).fetchone()
                    retired[call['id']] = {'result': json.loads(prior[0])['result'], 'proof': event_id}
                    continue
                if (not self._recovery_dispatch_absent(tx, task_id, call)
                        or node['state'] != 'PENDING' or node['result_ref'] is not None):
                    raise DomainFault(409, 'SIDE_EFFECT_UNKNOWN', 'execution',
                        'A missing tool result has dispatch or effect evidence and cannot be retired or replayed', retryable=False)
                canonical = binding['proposal']['node_proposals'][index]['capability_id']
                result = {'status': 'skipped', 'call_id': call['id'], 'attempt_id': new_id('tool-attempt'),
                    'canonical_tool_id': canonical, 'wire_tool_id': call['function']['name'],
                    'owner_scope': self.adapter.owner_scope,
                    'contract_revision': contract['revision'],
                    'side_effect_state': 'NOT_DISPATCHED', 'receipts': [], 'evidence_refs': [],
                    'content': {'error': {'code': 'TOOL_CALL_NOT_DISPATCHED', 'category': 'runtime',
                        'message': 'Deployment interrupted this original tool batch before this proposal was dispatched.',
                        'retryable': True}, 'repair': {'action': 'replan_unfinished_task',
                            'instruction': 'Keep completed results. This proposal performed no effect and did not fulfill the remaining user request.'}},
                    'usage': {'producer': 'runtime', 'side_effect': 'none'}}
                event = self.store._append_event(tx, 'chain:' + task_id, 'agent_runtime.native_unexecuted_recovery_retired',
                    context.principal.principal_id, {'task_id': task_id, 'owner_scope': self.adapter.owner_scope,
                        'graph_id': binding['graph_id'], 'graph_version': binding['graph_version'],
                        'original_activation_epoch': binding['activation_epoch'],
                        'observed_activation_epoch': claim['activation_epoch'], 'tool_call': call,
                        'dispatch_ledger_checked': True, 'result': result}, correlation_id=task_id)
                tx.execute("UPDATE agent_work_nodes SET state='SKIPPED',version=version+1,result_ref=? "
                    'WHERE deployment_id=? AND owner_scope=? AND graph_id=? AND graph_version=? AND node_id=?',
                    ('native-recovery-retired:' + event, *keys))
                retired[call['id']] = {'result': result, 'proof': event}
            tx.commit()
            return {'retired': retired}

    def record_stopped(self, binding, index):
        """Close an implicit unexecuted proposal only against the Runtime's durable stop decision."""
        task_id=binding['task_id'];context=self.adapter._operation_context_for_task(task_id)
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            current=tx.execute('SELECT o.status,c.activation_epoch FROM operations o JOIN runtime_checkpoints c '
                'ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope WHERE o.handle_id=? AND o.owner_scope=?',
                (task_id,self.adapter.owner_scope)).fetchone()
            if current is None or current['status']!='running' or current['activation_epoch']!=binding['activation_epoch']:
                raise ContractMismatch('native stopped proposal activation is stale')
            plan=tx.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? AND event_type='agent_runtime.native_plan_committed' "
                "AND json_extract(payload_json,'$.graph_id')=? AND json_extract(payload_json,'$.graph_version')=?",
                (task_id,binding['graph_id'],binding['graph_version'])).fetchone()
            if plan is None or canonical_hash(json.loads(plan[0]))!=canonical_hash(binding):
                raise ContractMismatch('native stopped proposal binding differs')
            call=binding['tool_calls'][index]
            stop=tx.execute("SELECT event_id FROM domain_events WHERE correlation_id=? AND event_type='runtime.tool_result_skipped' "
                "AND json_extract(payload_json,'$.graph_id')=? AND json_extract(payload_json,'$.call_id')=? ORDER BY stream_seq DESC LIMIT 1",
                (task_id,binding['graph_id'],call.get('id'))).fetchone()
            if stop is None or not self._verified_stopped(tx,task_id,binding,index,stop['event_id']):return
            keys=(self.adapter.deployment_id,self.adapter.owner_scope,binding['graph_id'],binding['graph_version'],f'call-{index}')
            node=tx.execute('SELECT state,result_ref FROM agent_work_nodes WHERE deployment_id=? AND owner_scope=? '
                'AND graph_id=? AND graph_version=? AND node_id=?',keys).fetchone()
            if node is None or node['state']!='PENDING' or node['result_ref'] is not None:return
            tx.execute("UPDATE agent_work_nodes SET state='SKIPPED',version=version+1,result_ref=? WHERE deployment_id=? "
                'AND owner_scope=? AND graph_id=? AND graph_version=? AND node_id=?',('native-runtime-stopped:'+stop['event_id'],*keys))

    def _verified_repair(self, connection, task_id, payload):
        """Read the original runtime recovery decision and both immutable observations."""
        owner_scope=self.adapter.owner_scope
        recovery=connection.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
            "AND event_type='tool.attempt_recovered'",(payload.get('recovery_event_id'),task_id)).fetchone()
        relation=payload.get('relation') or {}
        if recovery is None or relation not in (json.loads(recovery[0]).get('relations') or []):return None
        observed=[]
        for key in ('failed_observation_id','resolved_observation_id'):
            row=connection.execute("SELECT payload_json,stream_seq FROM domain_events WHERE event_id=? AND correlation_id=? "
                "AND event_type='agent_runtime.native_tool_observed'",(payload.get(key),task_id)).fetchone()
            if row is None:return None
            item=json.loads(row[0])
            if item.get('owner_scope')!=owner_scope or item.get('task_id')!=task_id:return None
            item['_observation_seq']=row['stream_seq']
            observed.append(item)
        failed,resolved=observed;source=failed.get('fact') or {};target=resolved.get('fact') or {}
        if (source.get('status')!='failed' or source.get('owner_scope')!=owner_scope
                or failed['_observation_seq'] >= resolved['_observation_seq']
                or source.get('contract_revision')!=target.get('contract_revision')
                or not self.durable_fact(connection,task_id,owner_scope,target)):return None
        no_dispatch=(source.get('side_effect_state')=='NOT_DISPATCHED'
                     and not source.get('execution_id') and not source.get('receipts'))
        known_execution=(source.get('tool_id')=='python.execute'
            and source.get('side_effect_state')=='RECEIPT_PRESENT'
            and source.get('error_code')=='PROCESS_EXIT_NONZERO'
            and bool(source.get('execution_id')) and bool(source.get('receipts'))
            and all(r.get('outcome')=='failed' and r.get('termination_reason')=='exited'
                    and type(r.get('exit_code')) is int and r['exit_code']!=0 for r in source['receipts'])
            and self.durable_fact(connection,task_id,owner_scope,source,allow_failed_execution=True))
        from backend.generic_provider_owner import KINDS
        known_external = (source.get('tool_id') in KINDS
            and source.get('side_effect_state') == 'RECEIPT_PRESENT'
            and self.durable_fact(connection, task_id, owner_scope, source, allow_failed_execution=True))
        if not no_dispatch and not known_execution and not known_external:return None
        reviewed=relation.get('strategy')=='reviewed_alternative_task_evidence'
        if reviewed:
            from backend.execution_recovery import alternatives
            if target.get('attempt_id') not in alternatives([source,target],owner_scope).get(source.get('attempt_id'),[]):return None
            reviews=connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type='runtime.execution_recovery_reviewed'",(task_id,)).fetchall()
            if not any((decision:=json.loads(row[0])).get('valid_review') is True
                    and decision.get('basis')==relation.get('review_basis')
                    and relation in (decision.get('relations') or []) for row in reviews):return None
        elif known_execution or known_external:
            from backend.domain import _execution_recovery_matches
            if not _execution_recovery_matches(source,target):return None
        expected={'failed_attempt_id':source.get('attempt_id'),'resolved_by_attempt_id':target.get('attempt_id'),
            'failed_canonical_tool_id':source.get('tool_id'),'resolved_canonical_tool_id':target.get('tool_id'),
            'scope':owner_scope,'contract_step':source.get('contract_step'),'evidence_refs':target.get('evidence_refs')}
        if (any(relation.get(key)!=value for key,value in expected.items())
                or (not reviewed and source.get('contract_step')!=target.get('contract_step'))
                or not relation.get('evidence_refs')):return None
        # Both observations must belong to original plans for the current goal revision.
        task=connection.execute('SELECT goal_revision FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?',
            (self.adapter.deployment_id,owner_scope,task_id)).fetchone()
        if task is None:return None
        for item in observed:
            row=connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type='agent_runtime.native_plan_committed' AND json_extract(payload_json,'$.graph_id')=? "
                "AND json_extract(payload_json,'$.graph_version')=?",(task_id,item['graph_id'],item['graph_version'])).fetchone()
            if row is None:return None
            plan=json.loads(row[0])
            if plan.get('owner_scope')!=owner_scope or plan.get('goal_revision')!=task['goal_revision']:return None
            indices={f'call-{i}':call for i,call in enumerate(plan.get('tool_calls') or [])}
            if indices.get(item['node_id'],{}).get('id')!=(item.get('fact') or {}).get('call_id'):return None
        return failed

    def reconcile(self, task_id):
        """Repair only the graph projection; the native runtime owns retry decisions."""
        context=self.adapter._operation_context_for_task(task_id)
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            events=tx.execute("SELECT event_id,payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type='tool.attempt_recovered'",(task_id,)).fetchall()
            observations=tx.execute("SELECT event_id,payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type='agent_runtime.native_tool_observed'",(task_id,)).fetchall()
            from .native_tool_evidence import diagnostic_failure_verified
            from .native_settlement_evidence import authorization_terminal_verified
            for row in observations:
                observed = json.loads(row['payload_json'])
                if authorization_terminal_verified(tx, task_id, self.adapter.owner_scope, observed):
                    # The existing authorization owner has already expired or
                    # rejected the unexecuted call. Preserve its waiting fact;
                    # only close the derived graph projection, never execute it.
                    tx.execute("UPDATE agent_work_nodes SET state='SKIPPED',version=version+1,result_ref=? "
                        "WHERE deployment_id=? AND owner_scope=? AND graph_id=? AND graph_version=? AND node_id=? "
                        "AND state IN ('WAITING','BLOCKED','PARTIAL') AND result_ref=?",
                        ('native-authorization-terminal:' + row['event_id'], self.adapter.deployment_id,
                         self.adapter.owner_scope, observed['graph_id'], observed['graph_version'], observed['node_id'],
                         'native-tool-event:' + row['event_id']))
                if not diagnostic_failure_verified(tx, task_id, self.adapter.owner_scope, observed):
                    continue
                keys = (self.adapter.deployment_id, self.adapter.owner_scope,
                        observed['graph_id'], observed['graph_version'], observed['node_id'])
                changed = tx.execute("UPDATE agent_work_nodes SET state='SKIPPED',version=version+1,result_ref=? "
                    "WHERE deployment_id=? AND owner_scope=? AND graph_id=? AND graph_version=? AND node_id=? "
                    "AND state='FAILED' AND result_ref=?",
                    ('native-tool-diagnostic:' + row['event_id'], *keys,
                     'native-tool-event:' + row['event_id'])).rowcount
                if changed:
                    self.store._append_event(tx, 'chain:' + task_id, 'agent_runtime.native_diagnostic_settled',
                        context.principal.principal_id, {'task_id': task_id, 'owner_scope': self.adapter.owner_scope,
                            'graph_id': observed['graph_id'], 'node_id': observed['node_id'],
                            'failed_observation_id': row['event_id'], 'fact_sha256': canonical_hash(observed['fact']),
                            'reason': 'original_optional_diagnostic_receipt_verified'}, correlation_id=task_id)
            by_attempt={json.loads(row['payload_json']).get('fact',{}).get('attempt_id'):row['event_id'] for row in observations}
            for event in events:
                for relation in json.loads(event['payload_json']).get('relations') or []:
                    payload={'task_id':task_id,'owner_scope':self.adapter.owner_scope,'recovery_event_id':event['event_id'],
                        'relation':relation,'failed_observation_id':by_attempt.get(relation.get('failed_attempt_id')),
                        'resolved_observation_id':by_attempt.get(relation.get('resolved_by_attempt_id'))}
                    failed=self._verified_repair(tx,task_id,payload)
                    if failed is None:continue
                    keys=(self.adapter.deployment_id,self.adapter.owner_scope,failed['graph_id'],failed['graph_version'],failed['node_id'])
                    node=tx.execute('SELECT state FROM agent_work_nodes WHERE deployment_id=? AND owner_scope=? AND graph_id=? '
                        'AND graph_version=? AND node_id=?',keys).fetchone()
                    if node is None or node['state']!='FAILED':continue
                    event_id=self.store._append_event(tx,f'chain:{task_id}','agent_runtime.native_plan_repaired',
                        context.principal.principal_id,payload,correlation_id=task_id)
                    tx.execute("UPDATE agent_work_nodes SET state='SKIPPED',version=version+1,result_ref=? WHERE deployment_id=? "
                        'AND owner_scope=? AND graph_id=? AND graph_version=? AND node_id=?',('native-plan-repaired:'+event_id,*keys))

    def verify_settled(self, connection, *, deployment_id, owner_scope, task_id, goal_revision,
                       graph_id, graph_version, activation_epoch):
        if deployment_id!=self.adapter.deployment_id or owner_scope!=self.adapter.owner_scope:return False
        plan=connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type='agent_runtime.native_plan_committed' AND json_extract(payload_json,'$.graph_id')=? "
            "AND json_extract(payload_json,'$.graph_version')=?",(task_id,graph_id,graph_version)).fetchone()
        if plan is None:return False
        plan=json.loads(plan[0])
        if (plan.get('task_id')!=task_id or plan.get('owner_scope')!=owner_scope
                or plan.get('graph_id')!=graph_id or plan.get('graph_version')!=graph_version
                or plan.get('goal_revision')!=goal_revision
                or not isinstance(plan.get('activation_epoch'),int) or plan['activation_epoch']>activation_epoch):return False
        nodes=connection.execute('SELECT * FROM agent_work_nodes WHERE deployment_id=? AND owner_scope=? AND graph_id=? AND graph_version=?',
            (deployment_id,owner_scope,graph_id,graph_version)).fetchall()
        if len(nodes)!=len(plan['tool_calls']):return False
        for node in nodes:
            if node['state'] in {'FAILED', 'SKIPPED'} and str(node['result_ref']).startswith((
                    'native-tool-event:', 'native-tool-diagnostic:')):
                row = connection.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
                    "AND event_type='agent_runtime.native_tool_observed'",
                    (node['result_ref'].split(':', 1)[1], task_id)).fetchone()
                if row is not None:
                    observed = json.loads(row[0])
                    from .native_tool_evidence import diagnostic_failure_verified
                    if (all(observed.get(key) == value for key, value in {
                            'graph_id': graph_id, 'graph_version': graph_version, 'node_id': node['node_id']}.items())
                            and diagnostic_failure_verified(connection, task_id, owner_scope, observed)):
                        continue
            if node['state']=='SKIPPED' and str(node['result_ref']).startswith('native-runtime-stopped:'):
                try:index=int(node['node_id'].removeprefix('call-'))
                except (TypeError,ValueError):return False
                if not self._verified_stopped(connection,task_id,plan,index,
                        node['result_ref'].removeprefix('native-runtime-stopped:')):return False
                continue
            if node['state']=='SKIPPED' and str(node['result_ref']).startswith('native-recovery-retired:'):
                try:index=int(node['node_id'].removeprefix('call-'))
                except (TypeError,ValueError):return False
                if not self._verified_recovery_retirement(connection,task_id,plan,index,
                        node['result_ref'].removeprefix('native-recovery-retired:')):
                    return False
                continue
            if node['state']=='SKIPPED' and str(node['result_ref']).startswith('native-plan-superseded:'):
                row=connection.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
                    "AND event_type='agent_runtime.native_plan_superseded'",(node['result_ref'].removeprefix('native-plan-superseded:'),task_id)).fetchone()
                if row is None:return False
                superseded=json.loads(row[0]);sources=superseded.get('source_input_ids') or []
                if (superseded.get('not_dispatched') is not True or superseded.get('graph_id')!=graph_id
                        or superseded.get('node_id')!=node['node_id'] or not sources):return False
                for source in sources:
                    if connection.execute('SELECT 1 FROM interrupt_queue WHERE interrupt_id=? AND handle_id=? AND owner_scope=? AND queue_seq>?',
                        (source,task_id,owner_scope,plan['input_watermark'])).fetchone() is None:return False
                continue
            if node['state']=='SKIPPED' and str(node['result_ref']).startswith('native-plan-repaired:'):
                row=connection.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
                    "AND event_type='agent_runtime.native_plan_repaired'",(node['result_ref'].removeprefix('native-plan-repaired:'),task_id)).fetchone()
                failed=self._verified_repair(connection,task_id,json.loads(row[0])) if row else None
                if failed is None or any(failed.get(key)!=value for key,value in {
                    'graph_id':graph_id,'graph_version':graph_version,'node_id':node['node_id']}.items()):return False
                continue
            advisory=node['state']=='SKIPPED' and str(node['result_ref']).startswith('native-tool-advisory:')
            authorization=node['state']=='SKIPPED' and str(node['result_ref']).startswith('native-authorization-terminal:')
            if not advisory and not authorization and (node['state'] not in {'SUCCEEDED','FAILED','WAITING','BLOCKED','PARTIAL'}
                    or not str(node['result_ref']).startswith('native-tool-event:')):return False
            row=connection.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
                "AND event_type='agent_runtime.native_tool_observed'",(node['result_ref'].removeprefix(
                    'native-tool-advisory:' if advisory else 'native-authorization-terminal:' if authorization
                    else 'native-tool-event:'),task_id)).fetchone()
            if row is None:return False
            observed=json.loads(row[0]);fact=observed.get('fact') or {}
            if any(observed.get(key)!=value for key,value in {'task_id':task_id,'owner_scope':owner_scope,
                'activation_epoch':plan['activation_epoch'],'graph_id':graph_id,'graph_version':graph_version,'node_id':node['node_id']}.items()):return False
            call=plan['tool_calls'][int(node['node_id'].removeprefix('call-'))]
            identity=self.lifecycle.native.dispatcher.resolve_tool_identity(call.get('function',{}).get('name','unknown'))
            canonical=identity.get('canonical_tool_id') or call.get('function',{}).get('name')
            if fact.get('call_id')!=call.get('id') or fact.get('tool_id')!=canonical:return False
            if advisory:
                from backend.domain import nonblocking_predispatch_tool_failure
                contract=connection.execute('SELECT revision FROM task_contracts WHERE handle_id=? AND owner_scope=?',
                    (task_id,owner_scope)).fetchone()
                if (contract is None or fact.get('owner_scope')!=owner_scope
                        or fact.get('contract_revision')!=contract['revision']
                        or not nonblocking_predispatch_tool_failure(fact)):return False
                continue
            # A WorkGraph records attempts, not extra user objectives. Failed
            # but authenticated/known attempts are settled history; requested
            # successful effects remain separate completion criteria. Waiting
            # and UNKNOWN only settle through their original effect owner.
            if fact.get('status') == 'waiting':
                from .native_settlement_evidence import authorization_terminal_verified
                if not authorization_terminal_verified(connection,task_id,owner_scope,observed):return False
            elif not self.settled_fact(connection,task_id,owner_scope,fact):return False
        return True

    @staticmethod
    def settled_fact(connection,handle_id,owner_scope,fact):
        """Truth of a completed attempt, distinct from proof of success."""
        if fact.get('status') == 'ok':
            return NativeWorkGraphPort.durable_fact(connection,handle_id,owner_scope,fact)
        if (fact.get('status') not in {'failed','canceled'}
                or fact.get('side_effect_state') not in {'NOT_DISPATCHED','RECEIPT_PRESENT'}):
            return False
        from .native_tool_evidence import verified_tool_exchange
        if verified_tool_exchange(connection,handle_id,owner_scope,fact) is None:return False
        if fact.get('side_effect_state') == 'NOT_DISPATCHED':
            return not fact.get('execution_id') and not fact.get('receipts')
        if fact.get('tool_id') in {'qq.poke', 'qq.forward', 'qq.share'}:
            from backend.qq_action_tools import durable_action_verified
            return durable_action_verified(connection, handle_id, owner_scope, fact, allow_confirmed_failure=True)
        if NativeWorkGraphPort.durable_fact(connection,handle_id,owner_scope,fact,allow_failed_execution=True):
            return True
        from .native_settlement_evidence import paired_read_result_verified
        return paired_read_result_verified(connection,handle_id,owner_scope,fact)

    def settlement_diagnostics(self, connection, *, deployment_id, owner_scope, task_id,
                               goal_revision, graph_id, graph_version, activation_epoch):
        """Bound identifiers explain pending work; no status or proof is changed."""
        if deployment_id != self.adapter.deployment_id or owner_scope != self.adapter.owner_scope:
            return []
        graph = connection.execute('SELECT 1 FROM agent_work_graphs WHERE deployment_id=? AND owner_scope=? '
            'AND task_id=? AND goal_revision=? AND graph_id=? AND version=?',
            (deployment_id, owner_scope, task_id, goal_revision, graph_id, graph_version)).fetchone()
        if graph is None:
            return [{'graph_id': graph_id, 'reason': 'original_graph_binding_missing'}]
        details = []
        for node in connection.execute('SELECT node_id,state,result_ref FROM agent_work_nodes '
                'WHERE deployment_id=? AND owner_scope=? AND graph_id=? AND graph_version=?',
                (deployment_id, owner_scope, graph_id, graph_version)):
            ref = str(node['result_ref'] or '')
            row = connection.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
                "AND event_type='agent_runtime.native_tool_observed'",
                (ref.split(':', 1)[1] if ':' in ref else '', task_id)).fetchone()
            observed = json.loads(row[0]) if row else {}
            if any(observed.get(key) != value for key, value in {
                    'task_id': task_id, 'owner_scope': owner_scope, 'graph_id': graph_id,
                    'graph_version': graph_version, 'node_id': node['node_id']}.items()):
                observed = {}
            fact = observed.get('fact') or {}
            details.append({'graph_id': graph_id, 'node_id': node['node_id'], 'state': node['state'],
                **{key: fact.get(key) for key in ('tool_id', 'attempt_id', 'status', 'error_code',
                    'side_effect_state', 'contract_required', 'contract_role')},
                'obligation': ('declared_optional_diagnostic' if fact.get('contract_required') is False
                    and fact.get('contract_role') == 'post_criteria_diagnostic' else 'required_or_unclassified'),
                'reason': 'node_not_settled' if node['state'] not in {'SUCCEEDED', 'SKIPPED'} else 'graph_evidence_requires_verification'})
        return details

    @staticmethod
    def durable_helper_work(connection,handle_id,owner_scope,fact):
        if fact.get('tool_id')!='agent.delegate' or not NativeWorkGraphPort.durable_fact(connection,handle_id,owner_scope,fact):return False
        return any((helper.get('result') or {}).get('facts',{}).get('external_work_verified') is True
            for helper in NativeWorkGraphPort._helper_handoffs(connection,handle_id,owner_scope,fact))

    @staticmethod
    def _helper_handoffs(connection,handle_id,owner_scope,fact):
        rows=connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type='tool.helper_observation_committed'",(handle_id,)).fetchall()
        expected={'owner_scope':owner_scope,'contract_revision':fact.get('contract_revision'),
            'attempt_id':fact.get('attempt_id'),'call_id':fact.get('call_id'),'tool_id':'agent.delegate','status':'ok'}
        for row in rows:
            event=json.loads(row[0])
            if all(event.get(key)==value for key,value in expected.items()):return event.get('helper_results') or []
        return []

    @staticmethod
    def durable_fact(connection,handle_id,owner_scope,fact,*,allow_failed_execution=False):
        """Provenance follows original effects/read owners; unknown references fail closed."""
        if fact.get('tool_id') in {'qq.poke', 'qq.forward', 'qq.share'}:
            from backend.qq_action_tools import durable_action_verified
            return durable_action_verified(connection, handle_id, owner_scope, fact,
                                           allow_confirmed_failure=allow_failed_execution)
        contract=connection.execute('SELECT revision FROM task_contracts WHERE handle_id=? AND owner_scope=?',
            (handle_id,owner_scope)).fetchone()
        from backend.generic_provider_owner import KINDS
        failed_execution=(allow_failed_execution and fact.get('status')=='failed'
                          and (fact.get('tool_id') in KINDS or
                               (fact.get('tool_id') in {'process.run','python.execute'} and fact.get('execution_id')))
                          and fact.get('side_effect_state')=='RECEIPT_PRESENT')
        if (contract is None or (fact.get('status')!='ok' and not failed_execution) or fact.get('owner_scope')!=owner_scope
                or fact.get('contract_revision')!=contract['revision']):return False
        execution_id=fact.get('execution_id')
        if execution_id:
            row=connection.execute('SELECT * FROM tool_executions WHERE execution_id=? AND handle_id=? AND owner_scope=?',
                (execution_id,handle_id,owner_scope)).fetchone()
            if row is None or row['status']!='COMPLETED':return False
            result=json.loads(row['receipt_json'] or '{}')
            receipts=result.get('receipts') or [];fact_receipts=fact.get('receipts') or []
            if fact.get('tool_id')=='python.execute' and row['tool_id']=='process.run':
                if len(receipts)!=len(fact_receipts):return False
                normalized=[]
                for given,durable in zip(fact_receipts,receipts):
                    item=dict(given)
                    if item.pop('capability',None)!='python.execute' or not isinstance(item.pop('script',None),str):return False
                    item['intent']=durable.get('intent');normalized.append(item)
                fact_receipts=normalized
            elif row['tool_id']!=fact.get('tool_id'):return False
            return result.get('status')==fact.get('status') and receipts==fact_receipts
        receipts=fact.get('receipts') or []
        if fact.get('tool_id') == 'image.describe':
            from .native_image_evidence import image_fact_verified
            return image_fact_verified(connection, handle_id, owner_scope, fact)
        if fact.get('tool_id') in KINDS:
            from backend.native_external_evidence import external_fact_verified
            if failed_execution:
                from .native_tool_evidence import verified_tool_exchange
                if verified_tool_exchange(connection, handle_id, owner_scope, fact) is None:
                    return False
            epoch = NativeWorkGraphPort._external_observation_epoch(connection, handle_id, owner_scope, fact)
            return epoch is not None and external_fact_verified(connection,handle_id,owner_scope,fact,
                admitted_activation_epoch=epoch, allow_confirmed_failure=bool(failed_execution))
        if fact.get('tool_id') == 'workspace.write':
            key_hash = (fact.get('workspace_cas') or {}).get('idempotency_key_sha256')
            if not key_hash or not receipts:
                return False
            rows = connection.execute(
                'SELECT i.*,r.payload_hash receipt_payload_hash,r.result_json FROM workspace_write_intents i '
                'JOIN workspace_tool_receipts r ON r.owner_scope=i.owner_scope AND r.idempotency_key=i.idempotency_key '
                "WHERE i.handle_id=? AND i.owner_scope=? AND i.status='COMPLETED'", (handle_id, owner_scope)).fetchall()
            for row in rows:
                if (hashlib.sha256(row['idempotency_key'].encode()).hexdigest() != key_hash
                        or row['payload_hash'] != row['receipt_payload_hash']):
                    continue
                result = json.loads(row['result_json'] or '{}')
                if (result.get('status') != 'ok' or result.get('receipts') != receipts
                        or result.get('workspace_cas') != fact.get('workspace_cas')):
                    continue
                cas = result.get('workspace_cas') or {}
                if cas.get('operation') == 'delete':
                    if (row['file_sha256'] == 'DELETED' and cas.get('new_sha256') is None
                            and all(receipt.get('intent') == 'workspace.delete'
                                and receipt.get('outcome') == 'completed' and receipt.get('deleted') is True
                                and receipt.get('path') == row['path']
                                and receipt.get('before_sha256') == cas.get('observed_sha256')
                                for receipt in receipts)):
                        return True
                elif all(receipt.get('intent') == 'workspace.write' and receipt.get('outcome') == 'completed'
                         and receipt.get('path') == row['path'] and receipt.get('sha256') == row['file_sha256']
                         for receipt in receipts):
                    return True
            return False
        if (fact.get('tool_id') in {'environment.initialize', 'environment.provision', 'environment.release'}
                and receipts and all(item.get('kind') == 'environment_observation' for item in receipts)):
            rows = connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type='tool.environment_observation_committed'", (handle_id,)).fetchall()
            expected = {'owner_scope': owner_scope, 'contract_revision': contract['revision'],
                'attempt_id': fact.get('attempt_id'), 'call_id': fact.get('call_id'),
                'tool_id': fact.get('tool_id'), 'status': 'ok', 'receipts': receipts}
            return any(json.loads(row[0]) == expected for row in rows)
        if receipts and all(item.get('kind')=='read_observation' for item in receipts):
            rows=connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? AND event_type='tool.read_observation_committed'",
                (handle_id,)).fetchall()
            return any(all(json.loads(row[0]).get(key)==value for key,value in {'owner_scope':owner_scope,
                'contract_revision':contract['revision'],'attempt_id':fact.get('attempt_id'),'call_id':fact.get('call_id'),'tool_id':fact.get('tool_id'),
                'status':'ok','receipts':receipts}.items()) for row in rows)
        if fact.get('tool_id')=='agent.delegate':
            handoffs=NativeWorkGraphPort._helper_handoffs(connection,handle_id,owner_scope,fact)
            if not handoffs:return False
            for handoff in handoffs:
                helper=connection.execute('SELECT status,result_json,current_activation_id FROM helpers WHERE helper_id=? AND owner_scope=? AND parent_operation_id=?',
                    (handoff.get('helper_id'),owner_scope,handle_id)).fetchone()
                if helper is None or helper['status']!='SUCCEEDED' or json.loads(helper['result_json'] or '{}')!=handoff.get('result'):return False
                native=[item for item in handoff['result'].get('evidence') or [] if item.get('kind')=='native_model_execution']
                if len(native)!=1 or native[0].get('activation_id')!=helper['current_activation_id']:return False
                child=connection.execute("SELECT status,result_json FROM operations WHERE handle_id=? AND owner_scope=? AND kind='helper'",
                    (native[0].get('child_operation_id'),owner_scope)).fetchone()
                if child is None or child['status']!='completed':return False
                output=json.loads(child['result_json'] or '{}').get('output')
                if not isinstance(output,str) or hashlib.sha256(output.encode()).hexdigest()!=native[0].get('output_sha256'):return False
            return True
        from .native_settlement_evidence import paired_read_result_verified
        return paired_read_result_verified(connection,handle_id,owner_scope,fact)

    @staticmethod
    def _external_observation_epoch(connection, handle_id, owner_scope, fact):
        """A successful effect retains its original plan admission after resume."""
        current = connection.execute('SELECT activation_epoch FROM runtime_checkpoints '
            'WHERE handle_id=? AND owner_scope=?', (handle_id, owner_scope)).fetchone()
        task = connection.execute('SELECT goal_revision FROM agent_tasks WHERE task_id=? AND owner_scope=?',
            (handle_id, owner_scope)).fetchone()
        if current is None or task is None:
            return None
        rows = connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type='agent_runtime.native_tool_observed' "
            "AND json_extract(payload_json,'$.fact.attempt_id')=? "
            "AND json_extract(payload_json,'$.fact.call_id')=?",
            (handle_id, fact.get('attempt_id'), fact.get('call_id'))).fetchall()
        epochs = set()
        for row in rows:
            observed = json.loads(row[0])
            original = observed.get('fact') or {}
            epoch = observed.get('activation_epoch')
            if (observed.get('task_id') != handle_id or observed.get('owner_scope') != owner_scope
                    or type(epoch) is not int or not 1 <= epoch <= current['activation_epoch']
                    or any(original.get(key) != fact.get(key) for key in
                        ('tool_id','owner_scope','contract_revision','call_id','attempt_id'))):
                continue
            # Reconciliation can replace an UNKNOWN result with the original
            # provider's committed result. This binds admission, not status;
            # external_fact_verified still authenticates every current receipt.
            plans = connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type='agent_runtime.native_plan_committed' "
                "AND json_extract(payload_json,'$.graph_id')=? "
                "AND json_extract(payload_json,'$.graph_version')=?",
                (handle_id, observed.get('graph_id'), observed.get('graph_version'))).fetchall()
            if len(plans) != 1:
                continue
            plan = json.loads(plans[0][0])
            try:
                index = int(str(observed.get('node_id')).removeprefix('call-'))
                calls = plan.get('tool_calls') or []
                call = calls[index] if 0 <= index < len(calls) else {}
            except (ValueError, TypeError):
                continue
            if (plan.get('task_id') == handle_id and plan.get('owner_scope') == owner_scope
                    and plan.get('goal_revision') == task['goal_revision']
                    and plan.get('activation_epoch') == epoch and call.get('id') == fact.get('call_id')
                    and (call.get('function') or {}).get('name') == original.get('wire_tool_id', original.get('tool_id'))):
                epochs.add(epoch)
        return next(iter(epochs)) if len(epochs) == 1 else None
