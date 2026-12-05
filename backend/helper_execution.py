"""Native helper lifecycle adapter over the common Runtime execution entry.

HelperApplicationPort retains claim/result ownership. No model or tool loop is here.
"""
from dataclasses import dataclass
import json
from datetime import datetime, timezone


@dataclass
class NativeHelperPolicy:
    runtime: object
    helper_id: str
    child_handle: str

    def validate_inputs(self,task_id):
        from src.adapters.sqlite.v5_runtime.native_inputs import NativeInputReferencePort
        with self.runtime.store.connect() as tx:
            row=tx.execute('SELECT owner_scope,checkpoint_json FROM runtime_checkpoints WHERE handle_id=?',(self.child_handle,)).fetchone()
        if row:
            body=json.loads(row['checkpoint_json']).get('body') or {}
            NativeInputReferencePort(self.runtime.store).validate(body.get('_native_input_bindings') or [],row['owner_scope'])

    def admit_boundary(self, task_id, *, tools=None, tool_id=None, helper_count=0):
        from .domain import DomainFault
        self.validate_inputs(task_id)
        with self.runtime.store._write_lock, self.runtime.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            row = tx.execute("SELECT h.*,a.checkpoint_json activation_checkpoint FROM helpers h "
                "JOIN helper_activations a ON a.activation_id=h.current_activation_id WHERE h.helper_id=?",
                (self.helper_id,)).fetchone()
            checkpoint = tx.execute("SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=?",
                (self.child_handle,)).fetchone()
            body = (json.loads(checkpoint[0]).get("body") or {}) if checkpoint else {}
            parent = tx.execute("SELECT o.status,c.activation_epoch FROM operations o LEFT JOIN runtime_checkpoints c "
                "ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope WHERE o.handle_id=? AND o.owner_scope=?",
                (row["parent_operation_id"], row["owner_scope"])).fetchone() if row else None
            if (row is None or row["status"] != "RUNNING" or row["current_activation_id"] != body.get("_helper_activation_id")
                    or parent is None or parent["status"] != "running"
                    or parent["activation_epoch"] != body.get("_helper_parent_epoch")):
                raise DomainFault(409,"HELPER_PARENT_FENCED","concurrency","Helper activation or parent was superseded")
            contract = json.loads(row["contract_slice_json"])
            deadline = contract.get("deadline") or (contract.get("budget") or {}).get("deadline")
            if deadline and datetime.now(timezone.utc) >= datetime.fromisoformat(deadline.replace("Z","+00:00")):
                raise DomainFault(409,"HELPER_DEADLINE_REACHED","runtime","Helper contract deadline is exhausted")
            ceiling = contract.get("capability_ceiling")
            if tool_id in {"agent.delegate", "continuation.resume"} or (tool_id is not None and ceiling is not None and tool_id not in ceiling):
                raise DomainFault(403,"HELPER_CAPABILITY_DENIED","authorization","Tool is outside the helper contract")
            snapshot = json.loads(row["activation_checkpoint"] or "{}")
            typed_binding = snapshot.get("native_f3_binding")
            if typed_binding:
                from src.adapters.generic_capabilities.execution.native_process_ports import _decode_helper
                typed_ceiling = _decode_helper(typed_binding).child_ceiling
                if datetime.now(timezone.utc) >= typed_ceiling.deadline:
                    raise DomainFault(409,"HELPER_DEADLINE_REACHED","runtime","Typed helper deadline is exhausted")
                if tool_id is not None and tool_id not in typed_ceiling.capability_ids:
                    raise DomainFault(403,"HELPER_CAPABILITY_DENIED","authorization","Tool exceeds the typed helper ceiling")
                if tools is not None:
                    tools = [s for s in tools if s["function"]["name"] in typed_ceiling.capability_ids]
            usage = snapshot.setdefault("native_usage", {"model_turns":0,"tool_calls":0})
            field = "tool_calls" if tool_id is not None else "model_turns"
            limit = int((contract.get("budget") or {}).get("max_"+field, 256 if tool_id is not None else 4))
            if usage[field] >= limit:
                raise DomainFault(409,"HELPER_BUDGET_REACHED","runtime","Helper contract budget is exhausted")
            usage[field] += 1
            tx.execute("UPDATE helper_activations SET checkpoint_json=? WHERE activation_id=? AND status='RUNNING'",
                (json.dumps(snapshot),row["current_activation_id"]))
            parent_id = row["parent_operation_id"]
        parent_policy = self.runtime._execution_policy(parent_id)
        if parent_policy is not None:
            tools = parent_policy.admit_boundary(parent_id, tools=tools, tool_id=tool_id)
        if tools is not None:
            def allowed(schema):
                canonical = (self.runtime.dispatcher.resolve_tool_identity(schema["function"]["name"]).get("canonical_tool_id")
                    or schema["function"]["name"])
                return canonical not in {"agent.delegate","continuation.resume"} and (ceiling is None or canonical in ceiling)
            tools = [schema for schema in tools if allowed(schema)]
        return tools


def run_delegated_helpers(runtime, principal, parent_handle_id, delegation_result):
    from .domain import DomainFault, Principal, future, utc_now, digest
    content = delegation_result.get("content") or {}
    views = content.get("helpers") or []
    if len(views)>1:
        from concurrent.futures import ThreadPoolExecutor
        from . import runtime_ownership
        parent_claim=runtime_ownership.current(runtime.store,parent_handle_id)
        def run_one(view):
            token=runtime_ownership.activate(parent_claim)
            try:
                result=run_delegated_helpers(runtime,principal,parent_handle_id,
                    {**delegation_result,"content":{**content,"helpers":[view]}})
                return result["content"]["helper_results"]
            finally:
                runtime_ownership.deactivate(token)
        with ThreadPoolExecutor(max_workers=len(views),thread_name_prefix="native-helper") as pool:
            completed=[item for batch in pool.map(run_one,views) for item in batch]
        return {**delegation_result,"content":{**content,"helper_results":completed}}
    completed=[]
    for created in views:
        helper_id=created["helper_id"]
        latest=runtime.dispatcher.helpers.get(principal,helper_id)
        if latest["status"] in {"SUCCEEDED","FAILED","CANCELED","PARTIAL","WAITING"}:
            completed.append(latest);continue
        recovering_native = latest["status"] in {"RUNNING", "RECOVERABLE"}
        started=(runtime.dispatcher.helpers.resume_native_attempt(principal,helper_id,latest["version"])
            if recovering_native else runtime.dispatcher.helpers.start(principal,helper_id,latest["version"]))
        activation=started["activation"]
        child_handle=runtime.dispatcher.helpers.child_operation_id(helper_id,activation["activation_id"])
        with runtime.store.connect() as tx:
            parent=tx.execute("SELECT o.conversation_id,c.activation_epoch,c.checkpoint_json FROM operations o "
                "JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope "
                "WHERE o.handle_id=? AND o.owner_scope=?",(parent_handle_id,principal.owner_scope)).fetchone()
        if parent is None:raise DomainFault(403,"OPERATION_CONTEXT_INVALID","authorization","Helper parent is unavailable")
        parent_body=json.loads(parent["checkpoint_json"]).get("body") or {}
        contract=started["contract_slice"]
        from src.adapters.generic_capabilities.execution.native_process_ports import pin_helper_budget_lineage
        typed_lineage = pin_helper_budget_lineage(runtime, principal, started, parent_body)
        typed_composition = getattr(runtime, "generic_execution_composition", None)
        if typed_lineage is not None and typed_composition is not None:
            typed_composition.bind_helper_activation(principal, started, typed_lineage)
        from src.adapters.sqlite.v5_runtime.native_inputs import NativeInputReferencePort
        try:
            bindings=NativeInputReferencePort(runtime.store).resolve(contract.get('context_refs') or [],principal.owner_scope)
        except DomainFault as exc:
            runtime.dispatcher.helpers.ingest_result(principal,helper_id,{
                'result_id':'result:'+activation['activation_id'],'idempotency_key':'native:'+activation['activation_id'],
                'activation_id':activation['activation_id'],'expected_version':started['version'],'outcome':'FAILED',
                'error':{'code':exc.code,'category':exc.category,'message':exc.message},
                'tool_result':{'kind':'ToolResult','tool_call_id':activation['tool_call']['tool_call_id'],
                    'status':'error','output':{'error_code':exc.code}}})
            completed.append(runtime.dispatcher.helpers.get(principal,helper_id));continue
        result_kind=contract.get("result_kind","tool_fact")
        if result_kind not in {"tool_fact","interpretation"}:
            raise DomainFault(422,"HELPER_CONTRACT_INVALID","validation","Unknown helper result kind")
        from .native_helper_budget import reserve_helper
        try:
            reserve_helper(runtime, principal, started, typed_lineage)
        except Exception as exc:
            # The original helper owner closes its claim when budget admission
            # fails before any child operation is dispatched.
            runtime.dispatcher.helpers.ingest_result(principal, helper_id, {
                'result_id': 'result:' + activation['activation_id'],
                'idempotency_key': 'native:' + activation['activation_id'],
                'activation_id': activation['activation_id'], 'expected_version': started['version'],
                'outcome': 'FAILED', 'error': {'code': 'HELPER_BUDGET_ADMISSION_FAILED',
                    'category': 'runtime', 'message': str(exc)},
                'tool_result': {'kind': 'ToolResult', 'tool_call_id': activation['tool_call']['tool_call_id'],
                    'status': 'error', 'output': {'error_code': 'HELPER_BUDGET_ADMISSION_FAILED'}}})
            completed.append(runtime.dispatcher.helpers.get(principal, helper_id))
            continue
        child_body={key:parent_body[key] for key in ("project_id","workspace_scope") if key in parent_body}
        child_body.update(message=contract.get("objective") or json.dumps(contract,ensure_ascii=False),
            channel="helper",conversation_id=parent["conversation_id"],parent_operation_id=parent_handle_id,
            helper_id=helper_id,_helper_activation_id=activation["activation_id"],
            _helper_parent_epoch=parent["activation_epoch"],corpus_mode="none")
        if bindings:
            child_body.update(attachments=[item['source_ref'] for item in bindings],_native_input_bindings=bindings)
        child_principal=Principal("helper:"+helper_id,"helper:"+helper_id,"service",principal.owner_scope,
            tuple(started.get("effective_capabilities") or []),"",future(300))
        now=utc_now()
        with runtime.store._write_lock,runtime.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            current = tx.execute("SELECT h.status,h.current_activation_id,p.status parent_status,c.activation_epoch "
                "FROM helpers h JOIN operations p ON p.handle_id=h.parent_operation_id AND p.owner_scope=h.owner_scope "
                "JOIN runtime_checkpoints c ON c.handle_id=p.handle_id AND c.owner_scope=p.owner_scope "
                "WHERE h.helper_id=? AND h.owner_scope=?", (helper_id, principal.owner_scope)).fetchone()
            admitted = (current is not None and current["status"] == "RUNNING"
                and current["current_activation_id"] == activation["activation_id"]
                and current["parent_status"] == "running" and current["activation_epoch"] == parent["activation_epoch"])
            if admitted:
                tx.execute("INSERT OR IGNORE INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (child_handle,principal.owner_scope,"helper","accepted","/api/operations/"+child_handle,
                     None,None,parent["conversation_id"],now,now))
                runtime.store._append_event(tx,"helper:"+helper_id,"helper.worker_claimed",child_principal.principal_id,
                    {"helper_id":helper_id,"activation_id":activation["activation_id"],"child_operation_id":child_handle},
                    correlation_id=parent_handle_id)
        if not admitted:
            completed.append(runtime.dispatcher.helpers.get(principal, helper_id));continue
        if recovering_native and not started.get("initialization_pending"):
            runtime.recover(child_handle, inline=True)
        else:
            runtime.submit_existing(child_principal,child_handle,child_body,inline=True)
        operation=runtime.store.operation(child_principal,child_handle)
        result=operation.get("result") or {}
        facts=result.get("evidence") or []
        from src.adapters.sqlite.v5_runtime.native_workgraph import NativeWorkGraphPort
        with runtime.store.connect() as tx:
            successful=[fact for fact in facts if NativeWorkGraphPort.durable_fact(tx,child_handle,principal.owner_scope,fact)]
        succeeded=(operation["status"]=="completed" and bool(result.get("output"))
            and (result_kind=="interpretation" or bool(successful)))
        latest=runtime.dispatcher.helpers.get(principal,helper_id)
        if (latest["status"] in {"CANCELED", "PARTIAL", "WAITING", "RECOVERABLE"}
                or latest["current_activation_id"] != activation["activation_id"]):
            completed.append(latest);continue
        outcome="SUCCEEDED" if succeeded else "WAITING" if operation["status"]=="waiting" else "FAILED" if operation["status"]=="failed" else "PARTIAL"
        request={"result_id":"result:"+activation["activation_id"],"idempotency_key":"native:"+activation["activation_id"],
            "activation_id":activation["activation_id"],"expected_version":started["version"],"outcome":outcome,
            "tool_result":{"kind":"ToolResult","tool_call_id":activation["tool_call"]["tool_call_id"],
                "status":"ok" if succeeded else "error" if outcome=="FAILED" else "partial","output":{"child_operation_id":child_handle}}}
        if succeeded:
            provenance={"kind":"native_model_execution","child_operation_id":child_handle,
                "activation_id":activation["activation_id"],"output_sha256":digest(result["output"]),
                "evidence_scope":"generation_provenance_only"}
            request["handoff"]={"facts":{"output":result["output"],"child_operation_id":child_handle,
                "result_kind":result_kind,"external_work_verified":bool(successful),"tool_count":len(facts)},
                "artifacts":result.get("artifacts") or [],"evidence":[provenance,*[{"kind":"native_tool_fact","attempt_id":fact.get("attempt_id"),
                    "tool_id":fact.get("canonical_tool_id"),"evidence_refs":fact.get("evidence_refs") or []} for fact in successful]]}
        else:
            request["checkpoint"]={"child_operation_id":child_handle,"status":operation["status"],"error":operation.get("error")}
            if outcome=="FAILED":
                request["error"]=operation.get("error") or {"code":"HELPER_EXECUTION_FAILED","category":"runtime","message":"Native helper failed"}
        runtime.dispatcher.helpers.ingest_result(principal,helper_id,request)
        completed.append(runtime.dispatcher.helpers.get(principal,helper_id))
    from .native_helper_budget import settle_helper
    for view in completed:
        settle_helper(runtime, principal, view)
    typed_composition = getattr(runtime, "generic_execution_composition", None)
    if typed_composition is not None:
        completed = [typed_composition.helper_result(principal, view) for view in completed]
    return {**delegation_result,"content":{**content,"helper_results":completed}}


def checkpoint_delegation(runtime, principal, handle, call, result, attempt_id, *, connection=None):
    """Retain the admitted fork receipt in the original pending-call checkpoint."""
    from . import runtime_ownership
    from .domain import DomainFault
    from contextlib import nullcontext
    owns_transaction=connection is None
    if not owns_transaction and not connection.in_transaction:
        raise ValueError("Delegation receipt requires the original owner transaction")
    with runtime.store._write_lock, (runtime.store.connect() if owns_transaction else nullcontext(connection)) as tx:
        if owns_transaction:tx.execute('BEGIN IMMEDIATE')
        context=runtime_ownership.current(runtime.store,handle)
        if context is None or not runtime_ownership.matches(runtime.store,tx,context):
            raise DomainFault(409,'HELPER_PARENT_FENCED','concurrency','Delegation checkpoint requires its current parent executor')
        row=tx.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=?',(handle,)).fetchone()
        value=json.loads(row[0])
        contract=tx.execute('SELECT revision FROM task_contracts WHERE handle_id=?',(handle,)).fetchone()
        binding={'tool_call':call,'result':result,'attempt_id':attempt_id,
                 'owner_scope':principal.owner_scope,'contract_revision':int(contract[0]) if contract else 1,
                 'dispatch_contract':'atomic_owner_transaction_v1'}
        event=runtime.store._append_event(tx,'chain:'+handle,
            'helper.delegation_receipt_committed' if result is not None else 'helper.delegation_dispatch_pending',principal.principal_id,
            binding,correlation_id=handle)
        value.update(pending_tool_call=call,pending_helper_delegation={'receipt_event_id':event})
        runtime.dispatcher.checkpoint(principal,handle,context['activation_epoch'],'helper_waiting',value,connection=tx)


def restore_delegation(runtime, principal, handle, call, reference):
    """Validate the original Helper receipt before reconnecting an in-flight call."""
    from . import runtime_ownership
    from .domain import DomainFault
    with runtime.store._write_lock, runtime.store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        context=runtime_ownership.current(runtime.store,handle)
        event=tx.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
            "AND event_type IN ('helper.delegation_receipt_committed','helper.delegation_dispatch_pending')",(reference.get('receipt_event_id'),handle)).fetchone()
        binding=json.loads(event[0]) if event else {}
        contract=tx.execute('SELECT revision FROM task_contracts WHERE handle_id=?',(handle,)).fetchone()
        if (context is None or not runtime_ownership.matches(runtime.store,tx,context)
                or binding.get('tool_call')!=call or binding.get('owner_scope')!=principal.owner_scope
                or binding.get('contract_revision')!=(int(contract[0]) if contract else 1)):
            raise DomainFault(409,'HELPER_DELEGATION_UNBOUND','concurrency','Original delegation authority or contract changed')
        if binding.get('result') is None:
            if binding.get('dispatch_contract')!='atomic_owner_transaction_v1':
                raise DomainFault(409,'HELPER_DELEGATION_UNBOUND','concurrency','Legacy partial delegation has no atomic rollback proof')
            committed=tx.execute("SELECT 1 FROM domain_events WHERE correlation_id=? AND event_type='helper.delegation_receipt_committed' "
                "AND json_extract(payload_json,'$.attempt_id')=?",(handle,binding['attempt_id'])).fetchone()
            if committed:
                raise DomainFault(409,'HELPER_DELEGATION_UNBOUND','concurrency','Original committed receipt must be reattached rather than redispatched')
        for view in ((binding.get('result') or {}).get('content') or {}).get('helpers') or []:
            row=tx.execute('SELECT * FROM helpers WHERE helper_id=? AND owner_scope=?',
                (view.get('helper_id'),principal.owner_scope)).fetchone()
            if (row is None or row['parent_operation_id']!=handle
                    or row['current_activation_id']!=view.get('current_activation_id')
                    or row['attempt']!=view.get('attempt')
                    or json.loads(row['contract_slice_json'])!=view.get('contract_slice')):
                raise DomainFault(409,'HELPER_DELEGATION_UNBOUND','concurrency','Original helper receipt no longer binds the same attempt')
            child=runtime.dispatcher.helpers.child_operation_id(row['helper_id'],row['current_activation_id'])
            if runtime.store.uncertainty_response_facts(child,principal.owner_scope,connection=tx)['renderer']['unknown_actions']:
                raise DomainFault(409,'HELPER_EFFECT_UNKNOWN','execution','Original helper effect requires reconciliation before recovery')
        plans=tx.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? AND event_type='agent_runtime.native_plan_committed'",(handle,)).fetchall()
        matching=[]
        for row in plans:
            plan=json.loads(row[0])
            for index,original in enumerate(plan.get('tool_calls') or []):
                if original==call:matching.append((plan,index))
        if len(matching)>1:
            raise DomainFault(409,'HELPER_DELEGATION_UNBOUND','concurrency','Original delegation graph reference is ambiguous')
        binding['graph']=matching[0] if matching else None
    policy=runtime._execution_policy(handle)
    if policy is not None and hasattr(policy,'validate_inputs'):
        policy.validate_inputs(handle)
    return binding
