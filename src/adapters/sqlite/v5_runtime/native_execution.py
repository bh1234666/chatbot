"""V5 entry/control compatibility over the existing native operation owner.

No scheduler, task state machine, tool loop or effect storage lives here.
agent_tasks is a transactionally maintained read projection for these handles.
"""
from pathlib import Path
from dataclasses import replace
import json
import hashlib
import time
from contextlib import nullcontext
from datetime import datetime, timezone

from src.domain.agent_runtime import BudgetUsage, CompletionLevel, RuntimeExecutionResult, RuntimeMode, TaskMailboxItem, canonical_hash
from src.domain.agent_runtime.errors import ContractMismatch, PolicyDenied, ResourceLimit, StaleFence
from ._base import dumps, parse_time


def install_projection(store):
    """The formal migration owner installs the binding and projection schema."""
    with store.connect() as connection:
        installed = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='agent_task_execution_bindings'").fetchone()
        if installed is None:
            raise ContractMismatch("native task binding migration has not been applied")


class NativeExecutionLifecycle:
    def __init__(self, adapter, native_runtime, local_port):
        self.adapter, self.native, self.local = adapter, native_runtime, local_port
        self.store = native_runtime.store
        if Path(self.store.db_path).resolve() != Path(adapter.database_path).resolve():
            raise ContractMismatch('native execution must use the existing operation database')
        install_projection(self.store)
        from .native_workgraph import NativeWorkGraphPort
        self.graph_evidence = NativeWorkGraphPort(self)
        from .native_outcomes import NativeTaskOutcomePort
        self.outcomes = NativeTaskOutcomePort(self.store,adapter.deployment_id,self.graph_evidence,adapter.runtime)
        from .native_inputs import NativeInputReferencePort
        self.inputs=NativeInputReferencePort(self.store)
        adapter.native_input_resolver=self.inputs.resolve

    def owns(self, task_id, *, connection=None):
        return self.store.native_task_owned(task_id, self.adapter.owner_scope, connection=connection)

    def validate_inputs(self,task_id,*,connection=None):
        self.inputs.validate(self.inputs.admitted(task_id,self.adapter.owner_scope,connection=connection),
            self.adapter.owner_scope,connection=connection)

    def external_reconciliation_context(self, command, principal, request_id, *, connection=None):
        """Read-only management authority, never a lease for renewed execution."""
        from backend.domain import DomainFault, utc_now
        from backend.generic_provider_owner import NativeExternalProviderOwner
        if (principal is None or principal.owner_scope != self.adapter.owner_scope
                or not isinstance(request_id, str) or not request_id or principal.expires_at <= utc_now()):
            raise DomainFault(403, 'FORBIDDEN', 'authorization', 'Current scoped authentication is required')
        with (self.store.connect() if connection is None else nullcontext(connection)) as tx:
            if not self.owns(command.task_id, connection=tx):
                raise ContractMismatch('original native task binding is missing')
            actor = tx.execute('SELECT * FROM principals WHERE principal_id=?', (principal.principal_id,)).fetchone()
            if (actor is None or actor['status'] != 'ACTIVE' or actor['owner_scope'] != principal.owner_scope
                    or actor['principal_type'] != principal.principal_type):
                raise DomainFault(403, 'FORBIDDEN', 'authorization', 'Principal authority is no longer active')
            effective = replace(principal, capabilities=tuple(c for c in principal.capabilities
                if c in json.loads(actor['capabilities_json'])))
            original = self.store.operation_execution_context(principal.owner_scope, command.task_id, connection=tx)
            if original is None or original.principal is None or not effective.is_operator:
                raise DomainFault(403, 'FORBIDDEN', 'authorization', 'API-274 requires current operator authority')
            original_actor = tx.execute('SELECT status FROM principals WHERE principal_id=?',
                                       (original.principal.principal_id,)).fetchone()
            if original_actor is None or original_actor[0] != 'ACTIVE':
                raise DomainFault(403, 'FORBIDDEN', 'authorization', 'Original task authority was revoked')
            task = tx.execute('SELECT * FROM agent_tasks WHERE task_id=? AND owner_scope=?',
                              (command.task_id, principal.owner_scope)).fetchone()
            if (task is None or task['activation_epoch'] != command.attempt_revision
                    or task['state'] not in {'UNKNOWN', 'PARTIAL', 'REPAIR_PENDING', 'CANCELED', 'FAILED', 'COMPLETED'}):
                raise StaleFence('reconciliation is limited to the exact finished task activation')
            self.validate_inputs(command.task_id, connection=tx)
            attempt = tx.execute('SELECT * FROM external_attempts WHERE attempt_id=? AND owner_scope=?',
                                 (command.intent_id, principal.owner_scope)).fetchone()
            if attempt is None or attempt['status'] not in {'UNKNOWN', 'COMPLETED', 'FAILED'}:
                raise ContractMismatch('original external attempt is unavailable')
            prior_receipt = json.loads(attempt['receipt_json'] or '{}')
            source_hash = ((prior_receipt.get('reconciliation') or {}).get('prior_error_sha256')
                           or hashlib.sha256((attempt['error_json'] or '').encode()).hexdigest())
            if (command.reconciliation_evidence_ref != 'external:' + command.intent_id
                    or command.evidence_hash != source_hash):
                raise ContractMismatch('original UNKNOWN evidence identity differs')
            intent = tx.execute("SELECT payload_json FROM domain_events WHERE stream_id=? "
                "AND event_type='external.intent_committed' ORDER BY occurred_at LIMIT 1",
                ('external:' + command.intent_id,)).fetchone()
            intent = json.loads(intent[0]) if intent else {}
            binding = intent.get('receipt_query_binding')
            admissions = tx.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type='generic.external_provider_admitted'", (command.task_id,)).fetchall()
            key_hash = hashlib.sha256(json.dumps(attempt['idempotency_key'], ensure_ascii=False,
                sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            admissions = [json.loads(row[0]) for row in admissions]
            admission = next((a for a in admissions if a.get('idempotency_key_hash') == key_hash
                and a.get('payload_hash') == attempt['payload_hash']
                and a.get('activation_epoch') == command.attempt_revision), None)
            if admission is None:
                raise ContractMismatch('effect has no admission in this original task activation')
            pin = admission['provider_pin']
            endpoint, configuration = NativeExternalProviderOwner(self.native.dispatcher.external)._resolve(
                tx, original.principal, attempt['capability'], pin)
            if endpoint['endpoint_id'] != attempt['endpoint_id']:
                raise ContractMismatch('original provider differs')
            if binding is not None:
                expected = {'attempt_id':command.intent_id, 'task_id':command.task_id,
                    'owner_scope':principal.owner_scope, 'deployment_id':self.store.deployment_id,
                    'capability':attempt['capability'], 'endpoint_id':attempt['endpoint_id'],
                    'endpoint_version':endpoint['version'], 'payload_hash':attempt['payload_hash'],
                    'provider_fingerprint':pin['fingerprint'],
                    'idempotency_key_sha256':hashlib.sha256(attempt['idempotency_key'].encode()).hexdigest()}
                if any(binding.get(k) != v for k,v in expected.items()):
                    raise ContractMismatch('provider query identity differs from original admission')
                purpose = configuration.get('auth_secret_purpose')
                if purpose:
                    secret = tx.execute('SELECT version,secret_ref,secret_hash FROM secret_status WHERE purpose=?',
                                        (purpose,)).fetchone()
                    if secret is None or dict(secret) != intent.get('receipt_query_secret_pin'):
                        raise DomainFault(403, 'FORBIDDEN', 'authorization', 'Original query secret pin changed or is absent')
            observation = self.graph_evidence.external_attempt_observation(tx, command.task_id, attempt)
            return {'attempt':dict(attempt), 'binding':binding, 'endpoint':endpoint,
                    'configuration':configuration, 'task':dict(task), 'observation':observation,
                    'prior_error_sha256':source_hash}

    def reconcile_unknown(self, command, *, principal, request_id, idempotency_key):
        from backend.domain import DomainFault
        from src.domain.agent_runtime import EffectOutcome, ToolObservation
        if not isinstance(idempotency_key, str) or not 16 <= len(idempotency_key) <= 200:
            raise DomainFault(422, 'VALIDATION_ERROR', 'validation', 'Original management idempotency key is required')
        key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest()
        command_hash = canonical_hash(command)
        replay = False
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            self.external_reconciliation_context(command, principal, request_id, connection=tx)
            rows = tx.execute("SELECT event_type,payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type IN ('agent_runtime.external_reconciliation_requested','agent_runtime.external_reconciliation_result') "
                "AND json_extract(payload_json,'$.key_hash')=? ORDER BY rowid",(command.task_id,key_hash)).fetchall()
            if rows:
                first=json.loads(rows[0]['payload_json'])
                if first['command_hash'] != command_hash or first['principal_id'] != principal.principal_id:
                    raise DomainFault(409,'IDEMPOTENCY_CONFLICT','conflict','Reconciliation key was used with another command')
                replay=True
                result={'status':'unknown','attempt_id':command.intent_id}
                for row in rows:
                    if row['event_type']=='agent_runtime.external_reconciliation_result':
                        result=json.loads(row['payload_json'])['result']
            else:
                self.store._append_event(tx,'chain:'+command.task_id,'agent_runtime.external_reconciliation_requested',
                    principal.principal_id,{'request_id':request_id,'key_hash':key_hash,'command_hash':command_hash,
                        'principal_id':principal.principal_id,'attempt_id':command.intent_id},correlation_id=command.task_id)
            tx.commit()
        if not replay:
            result = self.native.dispatcher.external.reconcile_unknown(principal, command,
                lifecycle=self, request_id=request_id)
            if result.get('status')=='ok':
                self.materialize_external_reconciliation(command,principal,request_id)
            with self.store._write_lock,self.store.connect() as tx:
                self.store._append_event(tx,'chain:'+command.task_id,'agent_runtime.external_reconciliation_result',
                    principal.principal_id,{'request_id':request_id,'key_hash':key_hash,'command_hash':command_hash,
                        'result':{'status':result.get('status'),'attempt_id':command.intent_id,
                            'reconciliation':{'receipt_sha256':(result.get('reconciliation') or {}).get('receipt_sha256')}}},
                    correlation_id=command.task_id)
                tx.commit()
        outcome = (EffectOutcome.APPLIED if result.get('status') == 'ok' else
                   EffectOutcome.CONFIRMED_NOT_APPLIED if result.get('status') == 'failed' else EffectOutcome.UNKNOWN)
        receipt_hash = (result.get('reconciliation') or {}).get('receipt_sha256')
        return ToolObservation(observation_id='external-reconciliation:' + command.intent_id,
            intent_id=command.intent_id, attempt_id=command.intent_id, outcome=outcome,
            output_refs=(), evidence_refs=('external:' + command.intent_id,) if receipt_hash else (),
            usage={}, error=result.get('error'), receipt_hash=receipt_hash)

    def materialize_external_reconciliation(self,command,principal,request_id):
        """Only convert already confirmed output; original completion owner decides."""
        from backend.domain import Runtime,utc_now
        # The original Store lock also serializes Artifact WAL conversion with
        # another management request in this backend; no business dispatch runs.
        with self.store._write_lock:
            context=self.external_reconciliation_context(command,principal,request_id)
            if context['task']['state'] not in {'PARTIAL','REPAIR_PENDING'}:
                return
            with self.store.connect() as tx:
                if self.native.interrupt_service._effective_state(tx,principal.owner_scope,command.task_id) in {'ABORTED','STOPPED'}:return
                prior=tx.execute("SELECT 1 FROM domain_events WHERE correlation_id=? "
                    "AND event_type='agent_runtime.external_output_published' AND json_extract(payload_json,'$.attempt_id')=?",
                    (command.task_id,command.intent_id)).fetchone()
                if prior:return
                plan=json.loads(tx.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
                    "AND event_type='agent_runtime.native_plan_committed' AND json_extract(payload_json,'$.graph_id')=? "
                    "AND json_extract(payload_json,'$.graph_version')=?",
                    (command.task_id,context['observation']['graph_id'],context['observation']['graph_version'])).fetchone()[0])
                call=plan['tool_calls'][int(context['observation']['node_id'].removeprefix('call-'))]
                original=self.store.operation_execution_context(principal.owner_scope,command.task_id,connection=tx)
            arguments=json.loads(call['function']['arguments'])
            output_result=self.native.dispatcher.external.materialize_reconciled_output(
                original.principal,context,arguments,command.task_id)
            if output_result is None or output_result.get('status')!='ok':return
            old_fact=context['observation']['fact']
            output_result={**output_result,**{key:old_fact.get(key) for key in
                ('attempt_id','owner_scope','contract_step','contract_revision')},
                'canonical_tool_id':old_fact['tool_id'],'side_effect_state':'RECEIPT_PRESENT'}
            artifacts=Runtime._public_artifacts(output_result)
            output_result['evidence_refs']=[a['artifact_ref'] for a in artifacts]
            fact=Runtime._tool_fact(call,output_result)
            with self.store.connect() as tx:
                tx.execute('BEGIN IMMEDIATE')
                current=self.external_reconciliation_context(command,principal,request_id,connection=tx)
                if (current['task']['state'] not in {'PARTIAL','REPAIR_PENDING'}
                        or self.native.interrupt_service._effective_state(tx,principal.owner_scope,command.task_id) in {'ABORTED','STOPPED'}):
                    return
                observed=self.graph_evidence.publish_reconciled_output(tx,command.task_id,
                    current['attempt'],current['observation'],fact,principal.principal_id)
                checkpoint_row=tx.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                    (command.task_id,principal.owner_scope)).fetchone()
                checkpoint=json.loads(checkpoint_row[0])
                tools=[f for f in checkpoint.get('completed_tools',[]) if f.get('attempt_id')!=fact['attempt_id']]
                tools.append(fact)
                operation=tx.execute('SELECT result_json FROM operations WHERE handle_id=? AND owner_scope=?',
                    (command.task_id,principal.owner_scope)).fetchone()
                previous=json.loads(operation[0] or '{}')
                content=output_result.get('content') or {}
                if fact['tool_id']=='media.ocr':
                    output=(json.loads(current['attempt']['receipt_json']).get('response') or {}).get('text','')
                    if not output.strip() and content.get('reason')=='no_text_detected':
                        output='No readable text was detected.'
                else:
                    output='\n'.join(a.get('display_name',a['artifact_ref'])+': '+a['artifact_ref'] for a in artifacts)
                result={**previous,'output':output,'artifacts':artifacts,'evidence':tools}
                evaluation=self.store.evaluate_completion(command.task_id,output,tools,proof_connection=tx)
                outcome=self.outcomes.publish(tx,handle_id=command.task_id,owner_scope=principal.owner_scope,
                    actor_id=principal.principal_id,activation_epoch=current['task']['activation_epoch'],
                    output=output,completed_tools=tools,result=result,evaluation=evaluation)
                completed=bool(outcome and outcome['state']=='COMPLETED')
                target='COMPLETED' if completed else 'PARTIAL'
                result.update(task_completed=completed,completion_evaluation=evaluation,validation=evaluation,task_outcome=outcome)
                result['effect_reconciliation']={**result.get('effect_reconciliation',{}),
                    'task_state':target,'completion_claimed':completed,'completion_evaluation':evaluation,
                    'continuation_required':[] if completed else list((outcome or {}).get('reasons') or ['original_completion_criteria']),
                    'automatic_continuation_available':False}
                checkpoint['completed_tools']=tools
                tx.execute('UPDATE runtime_checkpoints SET checkpoint_json=? WHERE handle_id=? AND owner_scope=?',
                    (json.dumps(checkpoint),command.task_id,principal.owner_scope))
                graph_updated=tx.execute('SELECT version FROM agent_tasks WHERE task_id=? AND owner_scope=? AND activation_epoch=?',
                    (command.task_id,principal.owner_scope,current['task']['activation_epoch'])).fetchone()
                changed=tx.execute('UPDATE agent_tasks SET state=?,version=version+1,updated_at=? WHERE task_id=? AND owner_scope=? AND version=?',
                    (target,utc_now(),command.task_id,principal.owner_scope,graph_updated['version'])).rowcount
                if changed!=1:raise StaleFence('Original task publication fence changed')
                row=tx.execute('SELECT * FROM agent_tasks WHERE task_id=? AND owner_scope=?',
                    (command.task_id,principal.owner_scope)).fetchone()
                self.store.project_agent_task_operation(tx,self.adapter.runtime._task_from(row))
                projected=json.loads(tx.execute('SELECT result_json FROM operations WHERE handle_id=?',(command.task_id,)).fetchone()[0])
                result.update(projected)
                self.store._append_event(tx,'chain:'+command.task_id,'agent_runtime.external_output_published',
                    principal.principal_id,{'task_id':command.task_id,'attempt_id':command.intent_id,
                        'original_observation_id':current['observation']['event_id'],
                        'resolved_observation_id':observed,'result':output_result,'task_outcome':outcome,
                        'execution_reopened':False},correlation_id=command.task_id)
                tx.execute('UPDATE operations SET result_json=? WHERE handle_id=? AND owner_scope=?',
                    (json.dumps(result),command.task_id,principal.owner_scope))
                tx.commit()

    def apply_external_reconciliation(self, command, principal, request_id, result, deadline):
        """Same original effect/task/graph transaction; no model or tool admission."""
        from backend.domain import utc_now
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            context = self.external_reconciliation_context(command, principal, request_id, connection=tx)
            prior = tx.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type='agent_runtime.external_reconciliation_applied' "
                "AND json_extract(payload_json,'$.attempt_id')=?", (command.task_id,command.intent_id)).fetchone()
            if prior:
                return json.loads(context['attempt']['receipt_json'])
            if time.monotonic() >= deadline:
                return {'status':'unknown','attempt_id':command.intent_id}
            result = {**result, 'reconciliation':{**result['reconciliation'],
                'prior_error_sha256':context['prior_error_sha256']}}
            applied = result['status'] == 'ok'
            self.native.dispatcher.external.commit_management_receipt(tx, command, principal,
                request_id, result)
            graph = self.graph_evidence.reconcile_external_receipt(tx, command.task_id, context['attempt'],
                result, context['observation'], principal.principal_id)
            task = context['task']
            # Cancellation and old obligations never become executable just
            # because the remote provider finally answered a receipt query.
            current_control = self.native.interrupt_service._effective_state(tx, principal.owner_scope, command.task_id)
            admissions = [json.loads(row[0]) for row in tx.execute(
                "SELECT payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type='generic.external_provider_admitted'", (command.task_id,))]
            remaining = any(any(admission.get('idempotency_key_hash') == canonical_hash(row['idempotency_key'])
                and admission.get('payload_hash') == row['payload_hash']
                and (admission.get('provider_pin') or {}).get('endpoint_id') == row['endpoint_id']
                for admission in admissions) for row in tx.execute(
                    "SELECT idempotency_key,payload_hash,endpoint_id FROM external_attempts WHERE owner_scope=? "
                    "AND status IN ('DISPATCHED','UNKNOWN')", (principal.owner_scope,)))
            other = self.store.response_effect_snapshot(command.task_id,principal.owner_scope,
                connection=tx)['unresolved']
            target = task['state']
            if target == 'UNKNOWN' and not remaining and not other:
                target = ('CANCELED' if current_control == 'ABORTED' else
                          'PARTIAL' if applied else 'REPAIR_PENDING')
            old_operation = tx.execute('SELECT result_json,error_json FROM operations WHERE handle_id=? AND owner_scope=?',
                                       (command.task_id,principal.owner_scope)).fetchone()
            previous_result = json.loads(old_operation['result_json'] or '{}')
            evaluation = self.store.evaluate_completion(command.task_id, previous_result.get('output',''),
                previous_result.get('evidence') or [], proof_connection=tx)
            evidence = {'task_id':command.task_id,'attempt_id':command.intent_id,'request_id':request_id,
                'activation_epoch':task['activation_epoch'],'prior_task_state':task['state'],'task_state':target,
                'effect_outcome':'applied' if applied else 'confirmed_not_applied','graph':graph,
                'prior_operation_result':json.loads(old_operation['result_json'] or '{}'),
                'prior_operation_error':json.loads(old_operation['error_json'] or '{}'),
                'execution_reopened':False,'completion_claimed':False,
                'completion_evaluation':evaluation,
                'continuation_required':['materialize_original_provider_output','verify_original_workgraph'],
                'continuation_owner':'NativeExecutionLifecycle',
                'automatic_continuation_available':False}
            self.store._append_event(tx,'chain:'+command.task_id,'agent_runtime.external_reconciliation_applied',
                principal.principal_id,evidence,correlation_id=command.task_id)
            tx.execute('UPDATE agent_tasks SET state=?,version=version+1,updated_at=? WHERE task_id=? AND owner_scope=? AND version=?',
                (target,utc_now(),command.task_id,principal.owner_scope,task['version']))
            projected = {**json.loads(old_operation['result_json'] or '{}'),
                'effect_reconciliation':{k:v for k,v in evidence.items() if not k.startswith('prior_operation')},
                'task_completed':False,'state':target}
            current_row=tx.execute('SELECT * FROM agent_tasks WHERE task_id=? AND owner_scope=?',
                (command.task_id,principal.owner_scope)).fetchone()
            self.store.project_agent_task_operation(tx,self.adapter.runtime._task_from(current_row))
            # Retain immutable original response/history while replacing only current projection fields.
            owner_projection=json.loads(tx.execute('SELECT result_json FROM operations WHERE handle_id=?',
                (command.task_id,)).fetchone()[0])
            projected.update(owner_projection)
            tx.execute('UPDATE operations SET result_json=?,error_json=? WHERE handle_id=? AND owner_scope=?',
                (json.dumps(projected), old_operation['error_json'] if target=='UNKNOWN' else None,
                 command.task_id,principal.owner_scope))
            tx.commit()
            return result

    def revise_contract(self, connection, *, task_id, owner_scope, actor_id, source_input_id,
                        message, replaces_goal, native_contract_revision):
        """Called by the original input owner in its contract-revision transaction."""
        if owner_scope!=self.adapter.owner_scope or not self.owns(task_id,connection=connection):
            raise ContractMismatch('native contract revision is outside the owner binding')
        task=connection.execute('SELECT * FROM agent_tasks WHERE task_id=? AND owner_scope=?',(task_id,owner_scope)).fetchone()
        rows=connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? AND event_type IN "
            "('agent_runtime.task_admitted','agent_runtime.execution_contract_revised') ORDER BY stream_seq DESC",(task_id,)).fetchall()
        contract=next((json.loads(row[0]).get('execution_contract') for row in rows if json.loads(row[0]).get('execution_contract')),None)
        if contract is None:raise ContractMismatch('immutable task execution contract is missing')
        revision=task['goal_revision']+1
        if task['goal_id']:
            row=connection.execute('SELECT r.*,g.state FROM persistent_goal_revisions r JOIN persistent_goals g '
                'ON g.goal_id=r.goal_id AND g.deployment_id=r.deployment_id AND g.owner_scope=r.owner_scope '
                'WHERE g.goal_id=? AND g.owner_scope=? AND r.revision=g.current_revision',
                (task['goal_id'],owner_scope)).fetchone()
            if row is None:raise ContractMismatch('goal revision disappeared')
            goal=self.adapter.runtime._goal_from(row,row['state'])
            if goal.revision!=task['goal_revision']:raise StaleFence('task goal revision is stale')
            goal=replace(goal,revision=revision,objective=message if replaces_goal else goal.objective,
                input_refs=(*goal.input_refs,'native-input:'+source_input_id),updated_at=datetime.now(timezone.utc))
            self.adapter.runtime.revise_goal(revision-1,goal,connection=connection)
        connection.execute('UPDATE agent_tasks SET goal_revision=?,version=version+1 WHERE task_id=? AND owner_scope=? AND goal_revision=?',
            (revision,task_id,owner_scope,task['goal_revision']))
        contract={**contract,'goal_revision':revision,'native_contract_revision':native_contract_revision,
            'criteria':[{**item,'goal_revision':revision} for item in contract['criteria']]}
        if contract.get('human_acceptance_required'):contract['human_acceptance_ref']=None
        self.store._append_event(connection,f'chain:{task_id}','agent_runtime.execution_contract_revised',actor_id,
            {'task_id':task_id,'owner_scope':owner_scope,'source_input_ref':'native-input:'+source_input_id,
                'prior_goal_revision':task['goal_revision'],'execution_contract':contract},correlation_id=task_id)

    def start(self, command):
        if command.admission is None:
            raise PolicyDenied('native task entry requires original authenticated admission')
        replay = self.adapter.accept_start(command, execution_owner='native')
        if replay is not None:
            if not self.owns(command.task.task_id):
                # Admission has authenticated and replayed the original owner's persisted result.
                # Historical tasks must not acquire native bindings or execute either loop.
                return replay
            return self.result(command.task.task_id)
        context = self.adapter._operation_context_for_task(command.task.task_id)
        body = {'message': command.admission.objective, 'conversation_id': context.conversation_id,
            'channel': 'web-local-agent', 'client_message_id': command.dialogue_turn.client_message_id,
            'project_id': context.project_id, 'workspace_scope': context.workspace_scope}
        bindings=self.inputs.admitted(command.task.task_id,self.adapter.owner_scope)
        if bindings:
            body.update(attachments=[item['source_ref'] for item in bindings],_native_input_bindings=bindings)
        # This is the same admission->checkpoint->thread->loop used by QQ.
        self.native.submit_existing(context.principal, command.task.task_id, body)
        return self.result(command.task.task_id)

    def admit_web(self, principal, handle_id, body, *, connection):
        """Join the original accepted Web input transaction; never start a worker here."""
        from .composition import authenticated_start_command
        from backend.domain import DomainFault
        raw_mode = str(body.get('agent_mode') or 'dialogue').upper()
        mode = {'DIALOGUE': 'DIRECT', 'AGENT': 'TASK'}.get(raw_mode, raw_mode)
        if mode not in {'DIRECT', 'TASK', 'GOAL', 'AUTO'}:
            raise DomainFault(422, 'INVALID_AGENT_MODE', 'validation', 'Unsupported agent mode')
        refs = body.get('attachments')
        if refs is None:
            refs = []
        if not isinstance(refs, list) or any(not isinstance(ref, str) or not ref for ref in refs):
            raise DomainFault(422, 'INPUT_REFS_INVALID', 'validation', 'Attachments must be Artifact references')
        refs = [ref if isinstance(ref, str) and ref.startswith('artifact:') else 'artifact:' + ref
                for ref in refs]
        typed = {'conversation_id': body['conversation_id'], 'objective': body['message'],
                 'mode': mode, 'input_refs': refs}
        command = authenticated_start_command(deployment_id=self.adapter.deployment_id,
            owner_scope=principal.owner_scope, principal_id=principal.principal_id,
            authenticated_principal=principal, body=typed,
            request_id=body['client_message_id'], idempotency_key=body['client_message_id'],
            task_identity=handle_id, client_message_id=body['client_message_id'])
        checkpoint = connection.execute('SELECT activation_epoch FROM runtime_checkpoints WHERE owner_scope=? AND handle_id=?',
            (principal.owner_scope, handle_id)).fetchone()
        if checkpoint is not None:
            # A waiting message already has an original execution generation.
            # Keep that generation until Continuation claims the promoted work.
            command = replace(command, task=replace(command.task, activation_epoch=checkpoint['activation_epoch']))
        replay = self.adapter.accept_start(command, execution_owner='native',
            connection=connection, web_admission=body)
        if checkpoint is None and replay is None:
            admitted_body = dict(body)
            admitted_body['_native_input_bindings'] = self.inputs.admitted(handle_id, principal.owner_scope, connection=connection)
            if not self.native.dispatcher.checkpoint(principal, handle_id, 1, 'ready', {
                    'body': admitted_body, 'messages': [], 'iteration': 0,
                    'principal': {'principal_id': principal.principal_id, 'principal_type': principal.principal_type,
                                  'owner_scope': principal.owner_scope, 'capabilities': list(principal.capabilities)}},
                    connection=connection):
                raise ContractMismatch('Original Web admission checkpoint changed')
        return replay

    def admit_qq(self, principal, handle_id, body, *, connection):
        """Bind an accepted R2 work proposal inside the original QQ handoff transaction."""
        if self.owns(handle_id,connection=connection):return
        from backend.qq_native_admission import validate
        from .composition import authenticated_start_command
        source=validate(self.store,connection,principal,handle_id,body)
        refs=body.get('attachments')
        if refs is None:refs=[]
        refs=list(refs)
        typed={'conversation_id':body['conversation_id'],'objective':source['objective'],
            'mode':source['mode'],'input_refs':refs}
        command=authenticated_start_command(deployment_id=self.adapter.deployment_id,
            owner_scope=principal.owner_scope,principal_id=principal.principal_id,
            authenticated_principal=principal,body=typed,request_id=source['client_message_id'],
            idempotency_key=source['client_message_id'],task_identity=handle_id,client_message_id=source['client_message_id'])
        command=replace(command,dialogue_turn=replace(command.dialogue_turn,channel='qq'),
            task=replace(command.task,activation_epoch=source['activation_epoch']-1))
        self.adapter.accept_start(command,execution_owner='native',connection=connection,qq_admission=body)
        body['_native_input_bindings']=self.inputs.admitted(handle_id,principal.owner_scope,connection=connection)

    def activate_web(self, principal, handle_id, body):
        """Use the original Runtime activation with the complete accepted Web body."""
        if not self.owns(handle_id):
            raise ContractMismatch('Web work admission has no original native owner')
        context = self.adapter._operation_context_for_task(handle_id)
        if (context.principal.principal_id != principal.principal_id
                or context.conversation_id != body['conversation_id']):
            raise PolicyDenied('Web activation participant differs')
        body = dict(body)
        bindings = self.inputs.admitted(handle_id, principal.owner_scope)
        body['_native_input_bindings'] = bindings
        self.native.submit_existing(context.principal, handle_id, body)
        if body.get('await_stage') in {'model_responded', 'output_validated'}:
            self.store.wait_runtime_event(handle_id, 'model.responded' if body['await_stage'] == 'model_responded'
                else 'output.validated', 5.0 if body['await_stage'] == 'model_responded' else 60.0)
        return self.store.operation(principal, handle_id)

    def read_public_result(self, task_id):
        if not self.owns(task_id):
            raise ContractMismatch("task is not owned by the native execution runtime")
        context = self.adapter._operation_context_for_task(task_id)
        operation = self.store.operation(context.principal, task_id)
        result = operation.get("result") or {}
        text = result.get("output") or result.get("reply") or ""
        execution = self.result(task_id)
        return {"operation_id": task_id, "status": operation["status"], "response_text": text,
                "mode": execution.mode.value,
                "completion_level": execution.completion_level.value if execution.completion_level is not None else None,
                "response_ref": None,
                "artifacts": result.get("artifacts") or []}

    def result(self, task_id):
        task = self.adapter.runtime.read_task(task_id)
        context = self.adapter._operation_context_for_task(task_id)
        operation = self.store.operation(context.principal, task_id)
        status = operation['status']
        with self.store.connect() as connection:
            row = connection.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                (task_id, self.adapter.owner_scope)).fetchone()
            mode=RuntimeMode(connection.execute('SELECT mode FROM agent_task_execution_bindings WHERE task_id=? AND owner_scope=?',
                (task_id,self.adapter.owner_scope)).fetchone()[0])
            plan=connection.execute("SELECT event_id FROM domain_events WHERE correlation_id=? AND event_type='agent_runtime.native_plan_committed' "
                'ORDER BY stream_seq DESC LIMIT 1',(task_id,)).fetchone()
            handoffs=connection.execute('SELECT r.result_id FROM helper_result_ingestions r JOIN helpers h ON h.helper_id=r.helper_id '
                "WHERE h.parent_operation_id=? AND h.owner_scope=? AND h.status='SUCCEEDED'",(task_id,self.adapter.owner_scope)).fetchall()
        checkpoint = json.loads(row[0]) if row else {}
        output = operation.get('result') or {}
        text = output.get('output') or output.get('reply') or ''
        response_ref = None
        completed=status=='completed'
        level=(CompletionLevel.TURN_COMPLETE if mode is RuntimeMode.DIRECT else
            CompletionLevel.GOAL_COMPLETE if task.state.value=='COMPLETED' and mode is RuntimeMode.GOAL else
            CompletionLevel.TASK_COMPLETE if task.state.value=='COMPLETED' else CompletionLevel.TASK_PARTIAL) if completed else None
        return RuntimeExecutionResult(task_id=task_id, mode=mode,
            state='TURN_COMPLETE' if completed and mode is RuntimeMode.DIRECT else task.state.value,
            response_ref=response_ref, checkpoint_ref=task.checkpoint_ref,
            completion_level=level,
            model_turn_count=int(checkpoint.get('iteration') or 0),
            tool_observation_refs=tuple(f"native-attempt:{item['attempt_id']}" for item in checkpoint.get('completed_tools', []) if item.get('attempt_id')),
            helper_handoff_refs=tuple(row[0] for row in handoffs), plan_proposal_ref='native-plan-event:'+plan[0] if plan else None,
            reasons=('shared native operation execution owner',))

    def _mailbox_item(self, entry):
        binding = entry["payload"].get("_native_task")
        if binding is not None:
            item = {key: binding[key] for key in ("task_id", "goal_revision", "task_revision",
                "activation_epoch", "lease_epoch", "fencing_token", "participant_scope")}
            item.update(action=entry["classification"], mode=entry["mode"], client_message_id=entry["client_message_id"],
                observation_id=None, payload_hash=canonical_hash({"message": entry["message"], "payload": entry["payload"]}))
        else:
            item = dict(entry["payload"]["_typed_input"]["mailbox"])
        item.update(mailbox_item_id=entry["interrupt_id"], queue_sequence=entry["queue_seq"],
            content_ref="native-input:" + entry["interrupt_id"], status=entry["status"],
            created_at=parse_time(entry["created_at"]), applied_at=parse_time(entry["applied_at"]))
        return TaskMailboxItem(**item)

    def append_input(self, task_id, body, principal):
        entry, command, admitted = self._admit_input(task_id, body, principal)
        self._apply_accepted_input(admitted, task_id, command, entry["classification"])
        return self._mailbox_item(entry)

    def _admit_input(self, task_id, body, principal):
        """Admit actual user content into the sole durable native input journal."""
        from backend.domain import DomainFault
        context = self.adapter._operation_context_for_task(task_id)
        if (principal is None or principal.principal_id != context.principal.principal_id
                or principal.owner_scope != context.principal.owner_scope):
            raise DomainFault(403, "FORBIDDEN", "authorization", "task input must retain its authenticated participant")
        if ("message" in body) == ("content_ref" in body):
            raise DomainFault(422, "VALIDATION_ERROR", "validation", "provide exactly one message or content_ref")
        client_id = body["client_message_id"]
        request_hash = canonical_hash({key: body.get(key) for key in
            ("action", "mode", "message", "content_ref")})
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute("SELECT * FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND client_message_id=?",
                (self.adapter.owner_scope, task_id, client_id)).fetchone()
            if prior is not None:
                entry = self.native.interrupt_service._queue_view(prior)
                binding = entry["payload"].get("_typed_input") or {}
                if binding.get("request_hash") != request_hash or binding.get("principal_id") != principal.principal_id:
                    raise DomainFault(409, "IDEMPOTENCY_CONFLICT", "conflict", "task input idempotency identity was reused")
                command = {"message": entry["message"], "client_message_id": entry["client_message_id"],
                    "classification": entry["classification"], "mode": entry["mode"],
                    **{key: value for key, value in entry["payload"].items() if key != "_native_task"}}
                return entry, command, principal
            row = connection.execute("SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?",
                (self.adapter.deployment_id, self.adapter.owner_scope, task_id)).fetchone()
            task = self.adapter.runtime._task_from(row) if row is not None else None
            if task is None or task.version != body["expected_task_revision"] or not self.owns(task_id, connection=connection):
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "task input revision is stale")
            message = body.get("message")
            if "content_ref" in body:
                ref = body["content_ref"]
                if not isinstance(ref, str) or not ref.startswith("native-input:"):
                    raise DomainFault(403, "FORBIDDEN", "authorization", "input reference must point to this task's authenticated user input")
                source = connection.execute("SELECT * FROM interrupt_queue WHERE interrupt_id=? AND owner_scope=? AND handle_id=?",
                    (ref.removeprefix("native-input:"), self.adapter.owner_scope, task_id)).fetchone()
                metadata = (json.loads(source["payload_json"]).get("_native_task") or json.loads(source["payload_json"]).get("_typed_input")) if source is not None else None
                if (not metadata or metadata.get("principal_id") != principal.principal_id
                        or source["classification"] not in {"supplement", "change_goal"}):
                    raise DomainFault(403, "FORBIDDEN", "authorization", "input reference is not this participant's task instruction")
                message = source["message"]
            classification = self.native.interrupt_service.classify(message, mode=body["mode"], requested=body["action"])
            if classification == "observation":
                raise DomainFault(403, "FORBIDDEN", "authorization", "user task input cannot manufacture a native observation")
            item = TaskMailboxItem(mailbox_item_id="pending", task_id=task_id,
                goal_revision=task.goal_revision, task_revision=task.version, activation_epoch=task.activation_epoch,
                lease_epoch=task.lease_epoch, fencing_token=task.fencing_token, queue_sequence=0,
                action=body["action"], mode=body["mode"], client_message_id=client_id,
                observation_id=None, participant_scope=principal.owner_scope,
                content_ref="pending", payload_hash=request_hash)
            command = {"message": message, "client_message_id": client_id, "classification": classification,
                "mode": body["mode"], "_typed_input": {"principal_id": principal.principal_id,
                    "request_hash": request_hash, "mailbox": json.loads(dumps(item))}}
            entry = self.native.interrupt_service.enqueue(principal, task_id, command, connection=connection)
        return entry, command, principal

    def _apply_accepted_input(self, principal, task_id, command, classification):
        operation = self.store.operation(principal, task_id)
        if operation["status"] in {"completed", "canceled", "failed", "unknown"} and classification != "continue":
            return
        if classification == "continue" and operation["status"] in {"accepted", "running", "completed"}:
            return
        if classification == "stop" and (operation.get("error") or {}).get("code") in {"USER_STOPPED", "RUNTIME_INPUT_STOPPED"}:
            return
        if classification in {"supplement", "change_goal"}:
            self.local.interrupt_operation(principal, task_id, command)
        else:
            self.native.interrupt_service.merge_pending_into_checkpoint(principal, task_id)
            if classification == "stop":
                self.local.stop_operation(principal, task_id, command["message"])
            elif classification == "abort":
                self.local.abort_operation(principal, task_id, command["message"])
            else:
                self.local.continue_operation(principal, task_id, command)

    def read_mailbox_after(self, task_id, watermark, limit):
        if watermark < 0 or not 1 <= limit <= 256:
            raise ContractMismatch("mailbox cursor or limit is invalid")
        context = self.adapter._operation_context_for_task(task_id)
        self.store.operation(context.principal, task_id)
        with self.store.connect() as connection:
            rows = connection.execute("SELECT * FROM interrupt_queue WHERE owner_scope=? AND handle_id=? "
                "AND queue_seq>? AND (json_type(payload_json,'$._native_task')='object' OR json_type(payload_json,'$._typed_input')='object') ORDER BY queue_seq LIMIT ?",
                (self.adapter.owner_scope, task_id, watermark, limit)).fetchall()
        return tuple(self._mailbox_item(self.native.interrupt_service._queue_view(row)) for row in rows)

    def project_task_progress(self, task_id, after_cursor, limit):
        if after_cursor < 0 or not 1 <= limit <= 256:
            raise ContractMismatch("progress cursor or limit is invalid")
        context = self.adapter._operation_context_for_task(task_id)
        events = self.store.operation_events(context.principal, task_id, after_cursor, limit)
        return tuple({"cursor": item["seq"], "fact_id": f"native-operation:{task_id}:{item['seq']}",
            "task_id": task_id, "activation_epoch": None, "state": None, "kind": item["event"], "public": item["data"],
            "source_event_ref": f"native-operation:{task_id}:{item['seq']}",
            "occurred_at": item["created_at"]} for item in events)

    def admit_boundary(self, task_id, *, tools=None, tool_id=None, helper_count=0):
        """Reuse the existing budget/authority owners at native dispatch boundaries."""
        from backend.domain import DomainFault
        task = self.adapter.runtime.read_task(task_id)
        try:
            if task is None or not self.owns(task_id):
                raise PolicyDenied("native task execution binding disappeared")
            if task.deadline is not None and datetime.now(timezone.utc) >= task.deadline:
                raise PolicyDenied("admitted task deadline reached")
            if task.state.value != "RUNNING":
                raise PolicyDenied("task is no longer running")
            try:
                self.adapter.generic_budget_assert_measured_capacity(task, tool_id=tool_id)
            except PolicyDenied as exc:
                raise DomainFault(409, 'RESOURCE_BUDGET_PAUSED', 'resource', str(exc),
                    retryable=True, details={'task_id': task_id, 'resume_requires':
                        'automatic_capacity_recheck'}) from exc
            self.validate_inputs(task_id)
            if task.goal_id:
                goal=self.adapter.runtime.read_goal(task.goal_id)
                if goal is None or goal.revision!=task.goal_revision or goal.state.value!='ACTIVE':
                    raise PolicyDenied("the original goal owner paused, canceled or superseded this task")
            if tool_id is not None:
                view = self.adapter.build_capability_view(task)
                descriptor = next((item for item in view.descriptors if item.capability_id==tool_id), None)
                if descriptor is None:
                    raise DomainFault(403, "TOOL_NOT_IN_CAPABILITY_VIEW", "authorization",
                        "tool is outside the admitted task capability ceiling",
                        details={"available_tool_ids": sorted(item.capability_id for item in view.descriptors)})
                self.adapter.consume(task, BudgetUsage(tool_calls=1, helpers=helper_count))
                return None
            self.adapter.consume(task, BudgetUsage(model_turns=1))
            if tools is not None:
                allowed = {item.capability_id for item in self.adapter.build_capability_view(task).descriptors}
                return [schema for schema in tools if (
                    self.native.dispatcher.resolve_tool_identity(schema["function"]["name"]).get("canonical_tool_id")
                    or schema["function"]["name"]) in allowed]
            return tools
        except (PolicyDenied, ResourceLimit) as exc:
            raise DomainFault(409, "TASK_CONSTRAINT_REACHED", "authorization", str(exc)) from exc

    def reject_historical_recovery(self, task_id, expected_version):
        """A legacy reference checkpoint is not a replay-safe native execution image."""
        from backend.domain import DomainFault
        task = self.adapter.runtime.read_task(task_id)
        if task is None:
            raise DomainFault(404, "NOT_FOUND", "not_found", "Task was not found")
        if task.version != expected_version:
            raise DomainFault(409, "VERSION_CONFLICT", "concurrency", "Task revision is stale")
        # The legacy owner persisted summary refs, not native messages/pending-call state.
        # Refuse before changing epochs, budgets, effects, mailboxes or owner bindings.
        raise DomainFault(422, "POLICY_DENIED", "validation",
            "Historical recovery conditions are missing: no replay-safe native checkpoint. "
            "The original task and results are preserved. Review prior effects and reconcile UNKNOWN "
            "outcomes before explicitly creating a new task for remaining work.",
            details={"reason_code": "legacy_native_checkpoint_unavailable",
                "field": "checkpoint_ref"})

    def control(self, task_id, expected_version, action):
        context = self.adapter._operation_context_for_task(task_id)
        principal = context.principal
        command = {'message': action, 'client_message_id': f'native-api:{action}:{task_id}:{expected_version}',
            'classification': {'pause':'stop','cancel':'abort','resume':'continue'}[action], 'mode':'steer'}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT version FROM agent_tasks WHERE task_id=? AND owner_scope=?',
                (task_id, self.adapter.owner_scope)).fetchone()
            if row is None or row[0] != expected_version or not self.owns(task_id, connection=connection):
                raise StaleFence('native task control lost its compatibility revision')
            accepted = self.native.interrupt_service.enqueue(principal, task_id, command, connection=connection)
        self._apply_accepted_input(principal, task_id, command, command["classification"])
        return self.adapter.runtime.read_task(task_id)


def bind_native_execution(bundle, native_runtime, local_port):
    composition = bundle.production_runtime
    lifecycle = NativeExecutionLifecycle(composition.adapter, native_runtime, local_port)
    # Lifecycle reads/control remain available when new execution is dependency-blocked.
    # The existing blocked typed start handler must remain blocked, never fall back.
    if composition.coordinator is not None:
        composition.coordinator.native_execution = lifecycle
    bundle.runtime.native_execution = lifecycle
    return lifecycle

