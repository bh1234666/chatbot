"""Maintenance assignments over the original native task admission and Runtime.

Standard owns scheduling, checkpoints and maintenance settlement. This adapter
has no worker, model loop, replacement policy, resource registry or task table.
"""
from datetime import datetime
import hashlib
import json

from .domain import DomainFault, Principal, future, utc_now


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def assignment_definition(payload):
    """Return an explicit semantic assignment; ordinary catalog tasks stay pure."""
    if not any(payload.get(key) for key in ("contract_template", "step_graph", "work_role")):
        return None
    contract, graph = payload.get("contract_template"), payload.get("step_graph")
    steps = graph.get("steps") if isinstance(graph, dict) else None
    if (not isinstance(contract, dict) or not isinstance(contract.get("objective"), str)
            or not contract["objective"].strip() or not isinstance(steps, list) or not steps
            or len(steps) > 64 or not isinstance(payload.get("permissions"), list)):
        raise DomainFault(422, "MAINTENANCE_ASSIGNMENT_INVALID", "validation",
                          "Semantic maintenance needs a contract, bounded steps and explicit permissions")
    if not isinstance(contract.get("acceptance", {}), dict) or not isinstance(payload.get("resources", {}), dict):
        raise DomainFault(422, "MAINTENANCE_ASSIGNMENT_INVALID", "validation", "Acceptance and resources must be objects")
    seen = set()
    for step in steps:
        if (not isinstance(step, dict) or not isinstance(step.get("step_id"), str)
                or not step["step_id"] or step["step_id"] in seen or step.get("kind") != "agent"
                or step.get("work_role", payload.get("work_role")) != "maintenance_worker"
                or not isinstance(step.get("input_refs", []), list)
                or not all(isinstance(ref, str) and ref for ref in step.get("input_refs", []))
                or not isinstance(step.get("dependencies", []), list)
                or not all(isinstance(ref, str) for ref in step.get("dependencies", []))
                or not set(step.get("dependencies", [])) <= seen):
            raise DomainFault(422, "MAINTENANCE_STEP_INVALID", "validation",
                              "Agent steps require unique ordered IDs, maintenance role and prior dependencies")
        seen.add(step["step_id"])
    if not all(isinstance(cap, str) and cap for cap in payload["permissions"]):
        raise DomainFault(422, "MAINTENANCE_ASSIGNMENT_INVALID", "validation", "Invalid capability ceiling")
    resources = payload.get("resources") or {}
    for key, default in (("max_model_turns", 8), ("max_tool_calls", 32), ("max_cost_units", 10000)):
        if type(resources.get(key, default)) is not int or resources.get(key, default) < 1:
            raise DomainFault(422, "MAINTENANCE_ASSIGNMENT_INVALID", "validation", "Assignment budget must be positive")
    return {"contract": contract, "steps": steps, "permissions": payload["permissions"], "resources": resources}


class DreamRuntimeAssignmentBridge:
    def __init__(self, standard, runtime):
        self.standard, self.runtime, self.store = standard, runtime, standard.store

    def binding(self, connection, handle):
        # advance() owns this namespace before it persists the assignment or
        # admits a native task. Ordinary QQ/local operations cannot be bound,
        # so do not scan every historical maintenance progress JSON for them.
        # The prefix is only an exclusion: matching IDs still need the original
        # persisted binding and duplicate-owner checks below.
        if not isinstance(handle, str) or not handle.startswith("maintenance-task-"):
            return None
        rows = connection.execute(
            "SELECT w.*,j.value assignment_json FROM maintenance_work w, "
            "json_each(w.progress_json,'$.runtime_assignments') j "
            "WHERE json_extract(j.value,'$.task_id')=?", (handle,)).fetchall()
        if len(rows) > 1:
            raise DomainFault(409, "MAINTENANCE_ASSIGNMENT_CONFLICT", "concurrency", "Assignment has multiple owners")
        if not rows:
            return None
        return dict(rows[0]), json.loads(rows[0]["assignment_json"])

    def internal(self, connection, handle):
        return self.binding(connection, handle) is not None

    def ready_to_claim(self, work):
        """Original Maintenance waits for the original execution lease to end."""
        from . import runtime_ownership
        assignments = json.loads(work["progress_json"] or "{}").get("runtime_assignments") or []
        if not assignments or assignments[-1].get("state") == "COMPLETED":
            return True
        with self.store.connect() as connection:
            owner = runtime_ownership.read(self.store, connection, assignments[-1]["task_id"])
            return not runtime_ownership.live(owner)

    def prepare_recovery(self, handle):
        """Authorize only a claimed maintenance assignment at Runtime recovery.

        This does not claim execution, copy a token or start a worker. Runtime
        and Continuation retain their original recovery and compare-and-swap.
        """
        from . import runtime_ownership
        work = None
        try:
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                bound = self.binding(connection, handle)
                if bound is None:
                    return True
                work, assignment = bound
                if work["status"] != "RUNNING" or runtime_ownership.live(runtime_ownership.read(self.store, connection, handle)):
                    return False
                operation = connection.execute("SELECT status FROM operations WHERE handle_id=?", (handle,)).fetchone()
                if operation is None or operation["status"] == "unknown":
                    return False
                checkpoint = connection.execute("SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=?", (handle,)).fetchone()
                if checkpoint is None:
                    return False
                progress = json.loads(work["progress_json"])
                for item in progress["runtime_assignments"]:
                    if item["task_id"] == handle:
                        item["maintenance_epoch"] = work["activation_epoch"]
                value = json.loads(checkpoint[0])
                value["body"]["_assignment_epoch"] = work["activation_epoch"]
                connection.execute("UPDATE maintenance_work SET progress_json=? WHERE maintenance_id=?", (_json(progress), work["maintenance_id"]))
                connection.execute("UPDATE runtime_checkpoints SET checkpoint_json=? WHERE handle_id=?", (_json(value), handle))
                self.validate(connection, handle)
                self.runtime.execution_policy_resolver(work["owner_scope"], handle).validate_inputs(handle, connection=connection)
            return True
        except DomainFault as exc:
            if work is not None:
                self._wait_for_review(work, exc.code)
            return False

    def validate(self, connection, handle):
        bound = self.binding(connection, handle)
        if bound is None:
            return None
        work, assignment = bound
        lease = connection.execute("SELECT status,fencing_token,expires_at FROM resource_leases WHERE lease_id=?",
                                   (work["lease_id"],)).fetchone()
        checkpoint = connection.execute("SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=?",
                                        (handle,)).fetchone()
        body = (json.loads(checkpoint[0]).get("body") or {}) if checkpoint else {}
        if (work["status"] != "RUNNING" or lease is None or lease["status"] != "ACTIVE"
                or lease["expires_at"] <= utc_now()
                or lease["fencing_token"] != work["fencing_token"]
                or assignment["maintenance_epoch"] != work["activation_epoch"]
                or (checkpoint and body.get("_assignment_epoch") != work["activation_epoch"])):
            raise DomainFault(409, "MAINTENANCE_ASSIGNMENT_FENCED", "concurrency",
                              "Maintenance assignment or its resource lease is no longer current")
        definition = connection.execute("SELECT version,payload_json,status FROM maintenance_definitions WHERE definition_id=?",
                                        (work["definition_id"],)).fetchone()
        if (definition is None or definition["version"] != work["definition_version"]
                or definition["status"] not in {"PUBLISHED", "ENABLED"}
                or hashlib.sha256(definition["payload_json"].encode()).hexdigest() != assignment["definition_hash"]):
            raise DomainFault(409, "MAINTENANCE_ASSIGNMENT_FENCED", "concurrency", "Maintenance definition changed")
        actor = connection.execute("SELECT * FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",
                                   (assignment["principal_id"], work["owner_scope"])).fetchone()
        if actor is None:
            raise DomainFault(403, "MAINTENANCE_AUTHORITY_REVOKED", "authorization", "Original maintenance actor is unavailable")
        current = set(json.loads(actor["capabilities_json"]))
        if "system.operator" not in current and not set(assignment["permissions"]) <= current:
            raise DomainFault(403, "MAINTENANCE_AUTHORITY_REVOKED", "authorization", "Assignment permissions were revoked")
        return bound

    def before_result(self, connection, handle, output, completed_tools):
        bound = self.validate(connection, handle)
        if bound is None:
            return
        work, assignment = bound
        lifecycle = self.runtime.execution_policy_resolver(work["owner_scope"], handle)
        lifecycle.validate_inputs(handle, connection=connection)
        # Use native durable receipts, never an output's self-reported tool call.
        facts = [fact for fact in completed_tools if fact.get("status") == "ok"
                 and lifecycle.graph_evidence.durable_fact(connection, handle, work["owner_scope"], fact)]
        if assignment["acceptance"].get("requires_source_content_read") is True:
            successful = {fact["call_id"] for fact in facts if fact.get("tool_id") == "artifact.read"}
            read = set()
            plans = connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? AND event_type='agent_runtime.native_plan_committed'", (handle,)).fetchall()
            for row in plans:
                for call in json.loads(row[0]).get("tool_calls", []):
                    if call.get("id") in successful:
                        args = call.get("function", {}).get("arguments") or {}
                        args = json.loads(args) if isinstance(args, str) else args
                        read.add(args.get("artifact_ref"))
            if not set(assignment["input_refs"]) <= read:
                raise DomainFault(409, "MAINTENANCE_EVIDENCE_INCOMPLETE", "runtime", "Admitted sources were not read")

    def advance(self, work, definition):
        """Admit or resume one ordinary task; terminal observer advances steps."""
        payload = json.loads(definition["payload_json"])
        specification = assignment_definition(payload)
        if specification is None:
            return False
        assignments = json.loads(work["progress_json"] or "{}").get("runtime_assignments", [])
        if assignments and assignments[-1].get("state") not in {"COMPLETED"}:
            current = assignments[-1]
            with self.store.connect() as connection:
                operation = connection.execute("SELECT status FROM operations WHERE handle_id=?", (current["task_id"],)).fetchone()
            if operation is not None and operation["status"] == "unknown":
                self._wait_for_review(work, "SIDE_EFFECT_UNKNOWN")
                return True
            if operation is not None and operation["status"] in {"running", "queued"}:
                self.runtime.recover(current["task_id"])
                return True
            if operation is None or operation["status"] == "accepted":
                self._rebind_resume(work, current, checkpoint_required=False)
                current["maintenance_epoch"] = work["activation_epoch"]
                self._activate(work, specification, current)
                return True
            if operation is not None and operation["status"] == "partial":
                self._rebind_resume(work, current)
                lifecycle = self.runtime.execution_policy_resolver(work["owner_scope"], current["task_id"])
                context = lifecycle.adapter._operation_context_for_task(current["task_id"])
                lifecycle.local.continue_operation(context.principal, current["task_id"], {
                    "message": "Resume the remaining maintenance step under its unchanged contract; preserve all prior effects.",
                    "client_message_id": "maintenance-resume:" + work["maintenance_id"] + ":" + str(work["activation_epoch"])})
                return True
            if operation is not None:
                self._rebind_resume(work, current, checkpoint_required=False)
                self.settle(current["task_id"])
                return True
        index = len(assignments)
        if index == len(specification["steps"]):
            self._complete(work, assignments)
            return True
        step = specification["steps"][index]
        task_id = "maintenance-task-" + hashlib.sha256((work["maintenance_id"] + "|" + step["step_id"]).encode()).hexdigest()[:32]
        lifecycle = self.runtime.execution_policy_resolver(work["owner_scope"], task_id)
        with self.store.connect() as connection:
            event = connection.execute("SELECT actor_id FROM domain_events WHERE stream_id=? AND event_type='maintenance.scheduled' ORDER BY stream_seq LIMIT 1",
                                       ("maintenance:" + work["maintenance_id"],)).fetchone()
            actor = connection.execute("SELECT * FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",
                                       (event[0] if event else None, work["owner_scope"])).fetchone()
        if actor is None or work["owner_scope"] != work["target_scope"]:
            self._wait_for_review(work, "MAINTENANCE_SCOPED_ACTOR_UNAVAILABLE")
            return True
        caps = set(json.loads(actor["capabilities_json"]))
        permissions = tuple(cap for cap in specification["permissions"] if cap in caps or "system.operator" in caps)
        if set(permissions) != set(specification["permissions"]):
            self._wait_for_review(work, "MAINTENANCE_PERMISSION_UNAVAILABLE")
            return True
        principal = Principal("maintenance:" + work["maintenance_id"], actor["principal_id"], actor["principal_type"],
                              work["owner_scope"], tuple(json.loads(actor["capabilities_json"])), "", future(5))
        refs = list(step.get("input_refs") or [])
        lifecycle.inputs.resolve(refs, work["owner_scope"])
        conversation = self.store.create_conversation(principal, {"title": "Maintenance assignment"})["id"]
        objective = _json({"task_contract": specification["contract"], "step": step,
                           "prior_step_results": [{"step_id": a["step_id"], "task_id": a["task_id"],
                               "completion_proof_ref": a.get("completion_proof_ref"),
                               "output": (a.get("result") or {}).get("output")} for a in assignments
                               if a["step_id"] in step.get("dependencies", [])],
                           "output_policy": "Return the internal maintenance result. Do not send messages or deliver to a user.",
                           "source_retention": "Original sources and contradictory observations remain authoritative; do not promote an interpretation to committed memory."})
        if len(objective) > 4096:
            self._wait_for_review(work, "MAINTENANCE_CONTRACT_TOO_LARGE")
            return True
        assignment = {"task_id": task_id, "step_id": step["step_id"], "state": "ADMITTED",
            "maintenance_epoch": work["activation_epoch"], "definition_hash": hashlib.sha256(definition["payload_json"].encode()).hexdigest(),
            "principal_id": principal.principal_id, "principal_type": principal.principal_type,
            "principal_capabilities": list(principal.capabilities), "permissions": list(permissions), "input_refs": refs,
            "acceptance": specification["contract"].get("acceptance") or {}, "conversation_id": conversation,
            "objective": objective, "admitted_at": utc_now()}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            fresh = connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=?", (work["maintenance_id"],)).fetchone()
            if (fresh["status"] != "RUNNING" or fresh["activation_epoch"] != work["activation_epoch"] or fresh["lease_id"] != work["lease_id"]):
                return True
            progress = json.loads(fresh["progress_json"])
            if len(progress.get("runtime_assignments", [])) != index:
                return True
            progress.setdefault("runtime_assignments", []).append(assignment)
            connection.execute("UPDATE maintenance_work SET progress_json=? WHERE maintenance_id=?", (_json(progress), work["maintenance_id"]))
        self._activate(work, specification, assignment)
        return True

    def _activate(self, work, specification, assignment):
        """Replay the original persisted admission after a crash, with the same IDs."""
        task_id = assignment["task_id"]
        principal = Principal("maintenance:" + work["maintenance_id"], assignment["principal_id"],
            assignment["principal_type"], work["owner_scope"], tuple(assignment["principal_capabilities"]), "", future(5))
        lifecycle = self.runtime.execution_policy_resolver(work["owner_scope"], task_id)
        workspace = {}
        if any(cap.startswith("workspace.") for cap in assignment["permissions"]):
            # The original LocalAgent owner creates and scopes its own managed
            # conversation workspace; task admission independently reads it.
            project = lifecycle.local.ensure_conversation_project(principal, assignment["conversation_id"])
            workspace = {"project_id": project["id"], "workspace_scope": project["id"]}
        command = self._command(work, specification, assignment, principal)
        lifecycle.adapter.accept_start(command, execution_owner="native")
        self.runtime.submit_existing(principal, task_id, {"message": assignment["objective"], "conversation_id": assignment["conversation_id"],
            "channel": "maintenance", "corpus_mode": "none", "attachments": assignment["input_refs"],
            "_assignment_epoch": work["activation_epoch"], **workspace})

    def _command(self, work, specification, assignment, principal):
        from src.domain.agent_runtime import (AgentTask, Budget, CriterionSpec, DialogueTurn, RuntimeMode,
            StartAgentRuntimeCommand, TaskStartAdmission, TaskState, canonical_hash)
        now = datetime.fromisoformat(assignment["admitted_at"].replace("Z", "+00:00"))
        identity = assignment["task_id"]
        resources = specification["resources"]
        budget = Budget(resources.get("max_model_turns", 8), resources.get("max_tool_calls", 32), 0, resources.get("max_cost_units", 10000))
        task = AgentTask(identity, self.store.deployment_id, work["owner_scope"], None, 0, "TASK", TaskState.ACCEPTED,
                         0, 0, 0, 0, 0, budget, None, frozenset(assignment["permissions"]))
        kinds = ("interpretation", "tool_or_helper") if assignment["input_refs"] or assignment["permissions"] else ("interpretation",)
        if specification["contract"].get("deliverable") == "artifact":
            kinds = (*kinds, "artifact")
        criterion = CriterionSpec("maintenance-result", 0, "TASK", "sqlite-evidence-v1", "1", kinds, "current", True, "all", "repair")
        turn = DialogueTurn("turn:" + identity, assignment["conversation_id"], principal.principal_id, "maintenance",
            "maintenance-contract:" + work["maintenance_id"], tuple(assignment["input_refs"]), "client:" + identity,
            identity, now, identity)
        admission = TaskStartAdmission(principal.principal_id, principal.principal_type, principal.owner_scope,
            tuple(principal.capabilities), identity, identity,
            canonical_hash({key: value for key, value in assignment.items()
                            if key not in {"state", "maintenance_epoch", "result", "completion_proof_ref"}}), assignment["objective"])
        return StartAgentRuntimeCommand(turn, task, RuntimeMode.TASK, autonomous_work_required=True,
                                        criteria=(criterion,), admission=admission)

    def _rebind_resume(self, work, assignment, *, checkpoint_required=True):
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT progress_json FROM maintenance_work WHERE maintenance_id=? AND status='RUNNING' AND activation_epoch=?",
                                     (work["maintenance_id"], work["activation_epoch"])).fetchone()
            if row is None:
                raise DomainFault(409, "MAINTENANCE_ASSIGNMENT_FENCED", "concurrency", "Maintenance resume is stale")
            progress = json.loads(row[0])
            for item in progress["runtime_assignments"]:
                if item["task_id"] == assignment["task_id"]:
                    item["maintenance_epoch"] = work["activation_epoch"]
            checkpoint = connection.execute("SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=?", (assignment["task_id"],)).fetchone()
            if checkpoint is None and checkpoint_required:
                raise DomainFault(409, "CHECKPOINT_NOT_AVAILABLE", "runtime", "Maintenance checkpoint is unavailable")
            if checkpoint:
                value = json.loads(checkpoint[0]); value["body"]["_assignment_epoch"] = work["activation_epoch"]
                connection.execute("UPDATE runtime_checkpoints SET checkpoint_json=? WHERE handle_id=?", (_json(value), assignment["task_id"]))
            connection.execute("UPDATE maintenance_work SET progress_json=? WHERE maintenance_id=?", (_json(progress), work["maintenance_id"]))

    def settle(self, handle):
        try:
            self._settle(handle)
        except DomainFault as exc:
            # A source/authority can change after native result commit but
            # before Maintenance settlement. The original owner must retain
            # an actionable state instead of losing an observer exception.
            with self.store.connect() as connection:
                bound = self.binding(connection, handle)
            if bound is not None and bound[0]["status"] == "RUNNING":
                self._wait_for_review(bound[0], exc.code)

    def _settle(self, handle):
        with self.store.connect() as connection:
            bound = self.binding(connection, handle)
            if bound is None:
                return
            work, assignment = bound
            operation = connection.execute("SELECT * FROM operations WHERE handle_id=?", (handle,)).fetchone()
        if work["status"] != "RUNNING" or assignment["maintenance_epoch"] != work["activation_epoch"]:
            return
        if operation is None or operation["status"] in {"accepted", "running", "queued"}:
            return
        result = json.loads(operation["result_json"] or "{}")
        outcome = result.get("task_outcome") or {}
        if operation["status"] != "completed" or outcome.get("state") != "COMPLETED":
            self._wait_for_review(work, "SIDE_EFFECT_UNKNOWN" if operation["status"] == "unknown" else "MAINTENANCE_TASK_PARTIAL")
            return
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.validate(connection, handle)
            progress = json.loads(connection.execute("SELECT progress_json FROM maintenance_work WHERE maintenance_id=?", (work["maintenance_id"],)).fetchone()[0])
            for item in progress["runtime_assignments"]:
                if item["task_id"] == handle:
                    item.update(state="COMPLETED", result=result, completion_proof_ref=outcome["completion_proof_ref"])
            connection.execute("UPDATE maintenance_work SET progress_json=? WHERE maintenance_id=?", (_json(progress), work["maintenance_id"]))
            work["progress_json"] = _json(progress)
        definition = self.standard.maintenance_definition_get(
            Principal("m", assignment["principal_id"], "service", work["owner_scope"], (), "", future(5)), work["definition_id"])
        specification = assignment_definition(definition["data"]["definition"])
        if len(progress["runtime_assignments"]) == len(specification["steps"]):
            self._complete(work, progress["runtime_assignments"])
        else:
            self.standard._commit_dream_result(work, work["lease_id"], work["fencing_token"],
                {"status": "WAITING", "checkpoint": {"completed_steps": len(progress["runtime_assignments"])}, "sqlite_facts": [], "events": []})
            self.standard._dream_wake.set()

    def verify_completion(self, connection, work):
        progress = json.loads(work["progress_json"] or "{}")
        assignments = progress.get("runtime_assignments") or []
        row = connection.execute("SELECT payload_json,version,status FROM maintenance_definitions WHERE definition_id=?", (work["definition_id"],)).fetchone()
        if row is None or row["version"] != work["definition_version"] or row["status"] not in {"PUBLISHED", "ENABLED"}:
            raise DomainFault(409, "MAINTENANCE_ASSIGNMENT_FENCED", "concurrency", "Definition is no longer current")
        specification = assignment_definition(json.loads(row[0]))
        if not assignments or len(assignments) != len(specification["steps"]):
            raise DomainFault(409, "MAINTENANCE_EVIDENCE_INCOMPLETE", "runtime", "Not all admitted steps are complete")
        for assignment, step in zip(assignments, specification["steps"]):
            if assignment["definition_hash"] != hashlib.sha256(row["payload_json"].encode()).hexdigest():
                raise DomainFault(409, "MAINTENANCE_ASSIGNMENT_FENCED", "concurrency", "Definition payload changed")
            child = connection.execute("SELECT status,result_json FROM operations WHERE handle_id=? AND owner_scope=?", (assignment["task_id"], work["owner_scope"])).fetchone()
            result = json.loads(child["result_json"] or "{}") if child else {}
            outcome = result.get("task_outcome") or {}
            proof = connection.execute("SELECT proof_id FROM agent_completion_proofs WHERE task_id=? AND owner_scope=? AND proof_id=?", (assignment["task_id"], work["owner_scope"], assignment.get("completion_proof_ref"))).fetchone()
            if (assignment["state"] != "COMPLETED" or assignment["step_id"] != step["step_id"] or child is None
                    or child["status"] != "completed" or outcome.get("state") != "COMPLETED"
                    or proof is None or outcome.get("completion_proof_ref") != proof[0]):
                raise DomainFault(409, "MAINTENANCE_EVIDENCE_INCOMPLETE", "runtime", "Original task proof is missing")
            self.runtime.execution_policy_resolver(work["owner_scope"], assignment["task_id"]).validate_inputs(assignment["task_id"], connection=connection)

    def _complete(self, work, assignments):
        self.standard._commit_dream_result(work, work["lease_id"], work["fencing_token"], {
            "status": "COMPLETED", "checkpoint": {"completed_steps": len(assignments),
                "runtime_proof_refs": [a["completion_proof_ref"] for a in assignments]}, "sqlite_facts": [], "events": []})

    def _wait_for_review(self, work, reason):
        self.standard._commit_dream_result(work, work["lease_id"], work["fencing_token"], {
            "status": "WAITING", "checkpoint": {"resume_required": True, "reason": reason}, "sqlite_facts": [], "events": []}, pause_reason=reason)

    def interrupt(self, maintenance_ids, mode):
        with self.store.connect() as connection:
            selected = []
            for identity in maintenance_ids:
                row = connection.execute("SELECT owner_scope,progress_json FROM maintenance_work WHERE maintenance_id=?", (identity,)).fetchone()
                if row:
                    selected.extend((row["owner_scope"], item) for item in json.loads(row["progress_json"]).get("runtime_assignments", []) if item.get("state") != "COMPLETED")
        for scope, item in selected:
            lifecycle = self.runtime.execution_policy_resolver(scope, item["task_id"])
            with self.store.connect() as connection:
                operation = connection.execute("SELECT status FROM operations WHERE handle_id=?", (item["task_id"],)).fetchone()
            if operation is None or operation["status"] not in {"accepted", "running", "queued", "waiting"}:
                continue  # A bound but unadmitted child is fenced in Store admission.
            context = lifecycle.adapter._operation_context_for_task(item["task_id"])
            operation = self.store.operation(context.principal, item["task_id"])
            if operation["status"] not in {"accepted", "running", "queued", "waiting"}:
                continue
            if mode == "cancel":
                lifecycle.local.abort_operation(context.principal, item["task_id"], "maintenance_cancel")
            else:
                try:
                    lifecycle.local.stop_operation(context.principal, item["task_id"], "maintenance_pause")
                except DomainFault as exc:
                    if exc.code != "CHECKPOINT_NOT_AVAILABLE":
                        raise
                    lifecycle.local.abort_operation(context.principal, item["task_id"], "maintenance_before_start")
