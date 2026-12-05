"""F3 bridge to the existing Runtime and Windows Job owner.

The declaration is attached to tool_executions by that owner's intent transaction.
No second queue, execution loop or process state ledger is introduced. A resource
lease's fencing token is its authoritative lease generation (lease_epoch).
"""
from contextvars import ContextVar
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from backend import runtime_ownership
from backend.generic_runtime_owner import NativeRuntimeInvocations
from src.domain.generic_capabilities.execution import (
    ExecutionContractError, ProcessHandle, ProcessLease, ProcessState,
    ProcessCleanupEvidence, HelperCapabilityBinding, HelperExecutionCeiling, HelperHandoffAdmission,
    HelperHandoffOutcome, canonical_hash,
)

_DECLARATION = ContextVar("native_f3_process_declaration", default=None)


def _encode(value):
    return json.dumps(asdict(value), default=lambda v: sorted(v) if isinstance(v, (set, frozenset))
                      else v.isoformat(), sort_keys=True)


def _decode(raw):
    body = json.loads(raw)
    for key in ("created_at", "updated_at"):
        body[key] = datetime.fromisoformat(body[key])
    for key in ("argv", "environment_refs"):
        body[key] = tuple(body[key])
    body["state"] = ProcessState(body["state"])
    if body["cleanup_evidence"]:
        evidence = body["cleanup_evidence"]
        evidence["observed_at"] = datetime.fromisoformat(evidence["observed_at"])
        body["cleanup_evidence"] = ProcessCleanupEvidence(**evidence)
    return ProcessHandle(**body)


def admitted_declaration(store, principal, task_id, argv, cwd, lease):
    """Called only by the original process owner after executable authorization."""
    entry = _DECLARATION.get()
    if entry is None:
        return None
    handle, supplied_lease = entry
    claim = runtime_ownership.current(store, task_id)
    now = datetime.now(timezone.utc)
    handle.assert_lease(supplied_lease, now)
    if (claim is None or claim["owner_scope"] != principal.owner_scope or
            handle.deployment_id != store.deployment_id or
            handle.owner_scope != principal.owner_scope or
            supplied_lease.holder_ref != task_id or
            handle.activation_epoch != claim["activation_epoch"] or
            handle.process_lease_ref != lease["lease_id"] or
            handle.fencing_token != lease["fencing_token"] or
            handle.lease_epoch != lease["fencing_token"] or
            supplied_lease.expires_at != datetime.fromisoformat(lease["expires_at"].replace("Z", "+00:00")) or
            handle.argv != tuple(argv) or
            handle.cwd_ref != str(Path(cwd or Path.cwd()).resolve()) or
            handle.process_identity_hash != hashlib.sha256(Path(argv[0]).read_bytes()).hexdigest() or
            handle.timeout_ms != int(lease["policy"]["max_duration_seconds"] * 1000)):
        raise ExecutionContractError("process declaration differs from original admitted owner facts")
    with store.connect() as tx:
        runtime_ownership.assert_current(store, tx, task_id)
    if (handle.state is not ProcessState.PENDING or handle.environment_refs or
            handle.shell_interpolation or handle.stdin_mode != "NONE" or
            handle.checkpoint_policy != "NONE" or handle.process_tree_policy != "OWNED_TREE" or
            handle.cancellation_epoch != 0 or handle.cleanup_evidence is not None or
            handle.stdout_artifact_ref is not None or handle.stderr_artifact_ref is not None):
        raise ExecutionContractError("declaration requires unsupported native process mode")
    return _encode(handle)


class NativeProcessLifecyclePort:
    """Synchronous create uses the caller's original admitted Runtime context."""
    def __init__(self, runtime, principal, *, task_id, call_id,
                 failure_counts, authority_arguments, dispatch_deadline=None):
        self.runtime, self.store = runtime, runtime.store
        self.principal, self.task_id, self.call_id = principal, task_id, call_id
        self.failure_counts = failure_counts
        self.authority_arguments = dict(authority_arguments)
        self.dispatch_deadline = dispatch_deadline

    def create(self, handle: ProcessHandle, lease: ProcessLease) -> ProcessHandle:
        if handle.owner_scope != self.principal.owner_scope or lease.holder_ref != self.task_id:
            raise ExecutionContractError("process scope or parent differs")
        if (handle.state is not ProcessState.PENDING or handle.cancellation_epoch != 0 or
                handle.cleanup_evidence is not None or handle.checkpoint_ref is not None or
                handle.stdout_artifact_ref is not None or handle.stderr_artifact_ref is not None):
            raise ExecutionContractError("process create must carry an unexecuted declaration")
        previous = self.read(deployment_id=handle.deployment_id, owner_scope=handle.owner_scope,
                             process_handle_id=handle.process_handle_id)
        if previous is not None:
            requested = replace(previous, state=handle.state, updated_at=handle.updated_at,
                                stdout_artifact_ref=handle.stdout_artifact_ref,
                                stderr_artifact_ref=handle.stderr_artifact_ref,
                                cleanup_evidence=handle.cleanup_evidence,
                                cancellation_epoch=handle.cancellation_epoch)
            if requested != handle or handle.state is not ProcessState.PENDING:
                raise ExecutionContractError("process immutable declaration replay differs")
            return handle
        arguments = dict(self.authority_arguments)
        arguments.update(argv=list(handle.argv), cwd=handle.cwd_ref,
                         idempotency_key="f3:" + handle.process_handle_id)
        token = _DECLARATION.set((handle, lease))
        try:
            NativeRuntimeInvocations(self.runtime).execute(
                self.principal, self.task_id, "process.run", arguments,
                call_id=self.call_id, failure_counts=self.failure_counts,
                dispatch_deadline=self.dispatch_deadline)
        finally:
            _DECLARATION.reset(token)
        result = self.read(deployment_id=handle.deployment_id, owner_scope=handle.owner_scope,
                           process_handle_id=handle.process_handle_id)
        if result is None:
            raise ExecutionContractError("original process owner has not admitted this declaration")
        # Return the exact committed creation snapshot. Execution may already
        # have advanced; callers use read() for its latest owner projection.
        return handle

    def _row(self, tx, process_handle_id):
        return tx.execute("SELECT * FROM tool_executions WHERE owner_scope=? "
                          "AND tool_id='process.run' AND json_extract(f3_projection_json,'$.process_handle_id')=?",
                          (self.principal.owner_scope, process_handle_id)).fetchone()

    def read(self, *, deployment_id, owner_scope, process_handle_id):
        if deployment_id != self.store.deployment_id or owner_scope != self.principal.owner_scope:
            return None
        with self.store.connect() as tx:
            row = self._row(tx, process_handle_id)
        if row is None or not row["f3_projection_json"]:
            return None
        handle = _decode(row["f3_projection_json"])
        # The original durable execution status always wins over its projection.
        if row["status"] in {"FENCED", "UNKNOWN"}:
            return replace(handle, state=ProcessState.UNKNOWN, cleanup_evidence=None)
        if row["status"] == "FAILED" and handle.state not in {ProcessState.CLOSED, ProcessState.CLEANING}:
            return replace(handle, state=ProcessState.FAILED, cleanup_evidence=None)
        return handle

    def _assert(self, tx, expected, lease, owner_now, *, active=True):
        row = self._row(tx, expected.process_handle_id)
        if row is None or row["f3_projection_json"] is None or _decode(row["f3_projection_json"]) != expected:
            raise ExecutionContractError("process compare-and-swap rejected")
        expected.assert_lease(lease, owner_now)
        if owner_now < expected.updated_at:
            raise ExecutionContractError("process owner time regressed")
        if (lease.lease_epoch != row["fencing_token"] or
                lease.fencing_token != row["fencing_token"] or
                lease.holder_ref != row["handle_id"]):
            raise ExecutionContractError("original process authority differs")
        if active:
            self.runtime.dispatcher._assert_fence(tx, self.principal.owner_scope,
                                                  row["lease_id"], row["fencing_token"])
        return row

    def cancel_owned_tree(self, *, expected, lease, cancellation_epoch, owner_now):
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            row = self._assert(tx, expected, lease, owner_now)
            target = expected.transition(ProcessState.STOPPING, lease=lease,
                                         now=owner_now, cancellation_epoch=cancellation_epoch)
            tx.execute("UPDATE tool_executions SET f3_projection_json=? WHERE execution_id=?",
                       (_encode(target), row["execution_id"]))
            tx.commit()
        result = self.runtime.dispatcher.interrupt_handle_resources(
            self.principal, row["handle_id"], mode="cancel", reason="generic_f3_cancel")
        # A request is never a cancellation acknowledgment. The original Job
        # owner records the final disposal evidence in its execution finally.
        return target

    def transition(self, *, expected, target, lease, owner_now, **kwargs):
        if target is ProcessState.STOPPING:
            return self.cancel_owned_tree(expected=expected, lease=lease, owner_now=owner_now,
                                           cancellation_epoch=kwargs.get("cancellation_epoch"))
        if target is ProcessState.CLOSED:
            with self.store._write_lock, self.store.connect() as tx:
                tx.execute("BEGIN IMMEDIATE")
                row = self._assert(tx, expected, lease, owner_now, active=False)
                if expected.state is not ProcessState.CLEANING or expected.cleanup_evidence is None:
                    raise ExecutionContractError("close requires the owner cleanup acknowledgment")
                closed = expected.transition(ProcessState.CLOSED, lease=lease, now=owner_now,
                                             cleanup_evidence=expected.cleanup_evidence)
                tx.execute("UPDATE tool_executions SET f3_projection_json=? WHERE execution_id=?",
                           (_encode(closed), row["execution_id"]))
            return closed
        raise ExecutionContractError("native process transitions are emitted by the execution owner")

    def resume_from_checkpoint(self, *, expected, checkpoint_ref, lease, owner_now):
        raise ExecutionContractError("native Windows Job does not support process checkpoint resume")

    def append_observation(self, *, expected, observation):
        if not observation.binds(expected):
            raise ExecutionContractError("observation process binding differs")
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            row = self._row(tx, expected.process_handle_id)
            if row is None or _decode(row["f3_projection_json"]) != expected:
                raise ExecutionContractError("observation process changed")
            if observation.receipt_ref is not None and observation.receipt_ref != "execution:" + row["execution_id"]:
                raise ExecutionContractError("observation receipt is not the original execution")
            if observation.evidence_ref is not None and observation.evidence_ref not in {
                    expected.stdout_artifact_ref, expected.stderr_artifact_ref}:
                raise ExecutionContractError("observation evidence is not an original output artifact")
            if observation.exit_code is not None:
                receipt = json.loads(row["receipt_json"] or "{}")
                receipts = receipt.get("receipts") or []
                if not receipts or receipts[0].get("exit_code") != observation.exit_code:
                    raise ExecutionContractError("observation exit code differs from original receipt")
            sequence = tx.execute("SELECT COALESCE(MAX(json_extract(payload_json,'$.sequence')),0) "
                                  "FROM domain_events WHERE stream_id=? "
                                  "AND event_type='generic.process.observed'",
                                  ("execution:" + row["execution_id"],)).fetchone()[0]
            if observation.sequence != sequence + 1:
                raise ExecutionContractError("process observation sequence differs")
            self.store._append_event(tx, "execution:" + row["execution_id"],
                "generic.process.observed", self.principal.principal_id,
                json.loads(_encode(observation)), correlation_id=row["handle_id"])
        return observation

    def cleanup_owned_tree(self, *, expected, lease, owner_now):
        current = self.read(deployment_id=expected.deployment_id, owner_scope=expected.owner_scope,
                            process_handle_id=expected.process_handle_id)
        if current is None or current.cleanup_evidence is None:
            raise ExecutionContractError("original Job/stream cleanup has not been acknowledged")
        if ((current.lease_epoch, current.fencing_token, current.process_lease_ref,
             current.owner_scope, current.deployment_id) !=
                (lease.lease_epoch, lease.fencing_token, lease.process_lease_ref,
                 lease.owner_scope, lease.deployment_id)):
            raise ExecutionContractError("cleanup lease generation differs")
        if current != expected:
            raise ExecutionContractError("cleanup process compare-and-swap differs")
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            row = self._assert(tx, expected, lease, owner_now, active=False)
            if row["status"] not in {"COMPLETED", "FAILED"}:
                raise ExecutionContractError("cleanup cannot resolve an UNKNOWN process effect")
            cleaning = current.transition(ProcessState.CLEANING, lease=lease, now=owner_now,
                                          cleanup_evidence=current.cleanup_evidence)
            tx.execute("UPDATE tool_executions SET f3_projection_json=? WHERE execution_id=?",
                       (_encode(cleaning), row["execution_id"]))
        return cleaning, cleaning.cleanup_evidence


def owner_update(tx, execution_id, state, *, result=None, cleaned=False):
    """Original owner calls this inside the same intent/result/cleanup transaction."""
    row = tx.execute("SELECT * FROM tool_executions WHERE execution_id=?", (execution_id,)).fetchone()
    if row is None or not row["f3_projection_json"]:
        return
    handle = _decode(row["f3_projection_json"])
    now = datetime.now(timezone.utc)
    streams = ((result or {}).get("content") or {}).get("output_streams") or {}
    changes = {"updated_at": now}
    if state is not None:
        changes["state"] = (ProcessState.CANCELLED if handle.state is ProcessState.STOPPING
                            and state in {ProcessState.EXITED, ProcessState.FAILED} else state)
    for name in ("stdout", "stderr"):
        if streams.get(name, {}).get("artifact_ref"):
            changes[name + "_artifact_ref"] = streams[name]["artifact_ref"]
    if cleaned:
        # This acknowledgment is emitted only after communicate/wait, stream
        # closure and Job.close; retained Artifacts are not deleted.
        ref = "execution:" + execution_id + ":native-cleanup"
        changes["cleanup_evidence"] = ProcessCleanupEvidence(
            handle.process_handle_id, ref, ref + ":stdout", ref + ":stderr",
            ref + ":checkpoint-none", handle.lease_epoch, handle.fencing_token, now)
        if handle.state is ProcessState.STOPPING:
            changes["state"] = ProcessState.CANCELLED
    tx.execute("UPDATE tool_executions SET f3_projection_json=? WHERE execution_id=?",
               (_encode(replace(handle, **changes)), execution_id))


def pin_helper_budget_lineage(runtime, principal, helper, parent_body):
    """Original helper owner captures a typed task's budget before child execution.

Legacy operations with no budget owner remain legacy; no quota grant is invented.
The child continues consuming its parent's original policy at every boundary.
"""
    policy = runtime._execution_policy(helper["parent_operation_id"])
    adapter = getattr(policy, "adapter", None)
    if adapter is None:
        return None
    task = adapter.runtime.read_task(helper["parent_operation_id"])
    if task is None or task.owner_scope != principal.owner_scope:
        raise ExecutionContractError("helper parent task budget disappeared")
    contract = helper["contract_slice"]
    child_budget = contract.get("budget") or {}
    parent_budget = asdict(task.budget)
    for dimension, default in (("max_model_turns", 4), ("max_tool_calls", 256)):
        limit = child_budget.get(dimension, default)
        if type(limit) is not int or limit < 0:
            raise ExecutionContractError("helper budget declaration is invalid")
    effective_budget = {dimension: min(child_budget.get(dimension, default), parent_budget[dimension])
                        for dimension, default in (("max_model_turns", 4), ("max_tool_calls", 256))}
    view = adapter.build_capability_view(task)
    activation = helper["current_activation_id"]
    material = {"helper_id": helper["helper_id"], "activation_id": activation,
                "parent_task_id": task.task_id, "owner_scope": principal.owner_scope,
                "parent_activation_epoch": task.activation_epoch,
                "parent_budget": parent_budget, "child_budget": child_budget,
                "effective_child_budget": effective_budget,
                "contract_hash": canonical_hash(contract),
                "parent_view_fingerprint": view.fingerprint,
                "parent_capability_ids": sorted(x.capability_id for x in view.descriptors),
                "parent_permissions": sorted(principal.capabilities),
                "parent_effect_classes": sorted({x.effect_class for x in view.descriptors}),
                "capability_effect_classes": {x.capability_id: x.effect_class for x in view.descriptors},
                "workspace_scope": parent_body.get("workspace_scope") or parent_body.get("project_id") or
                    str(runtime.dispatcher._project_root_for_handle(principal, task.task_id) or Path.cwd()),
                "parent_deadline": task.deadline.isoformat() if task.deadline else None}
    material["parent_budget_grant_ref"] = "native-task-budget:" + task.task_id + ":" + canonical_hash(
        {"budget": parent_budget, "activation_epoch": task.activation_epoch})
    material["child_budget_grant_ref"] = "native-helper-budget:" + activation + ":" + canonical_hash(material)
    with runtime.store._write_lock, runtime.store.connect() as tx:
        tx.execute("BEGIN IMMEDIATE")
        claim = runtime_ownership.current(runtime.store, task.task_id)
        if claim is None or not runtime_ownership.matches(runtime.store, tx, claim):
            raise ExecutionContractError("helper lineage requires the original current parent executor")
        current_task = tx.execute("SELECT state,activation_epoch,budget_json FROM agent_tasks "
                                  "WHERE task_id=? AND deployment_id=? AND owner_scope=?",
                                  (task.task_id, runtime.store.deployment_id, principal.owner_scope)).fetchone()
        if (current_task is None or current_task["state"] != "RUNNING" or
                current_task["activation_epoch"] != task.activation_epoch or
                json.loads(current_task["budget_json"])["budget"] != parent_budget):
            raise ExecutionContractError("parent budget changed before helper lineage commit")
        row = tx.execute("SELECT a.checkpoint_json,h.current_activation_id,h.status "
                         "FROM helpers h JOIN helper_activations a ON a.activation_id=h.current_activation_id "
                         "WHERE h.helper_id=? AND h.owner_scope=?",
                         (helper["helper_id"], principal.owner_scope)).fetchone()
        if row is None or row["current_activation_id"] != activation or row["status"] != "RUNNING":
            raise ExecutionContractError("helper activation changed before budget pin")
        checkpoint = json.loads(row["checkpoint_json"] or "{}")
        previous = checkpoint.get("native_budget_lineage")
        if previous is not None and previous != material:
            raise ExecutionContractError("helper immutable budget lineage changed")
        checkpoint["native_budget_lineage"] = material
        tx.execute("UPDATE helper_activations SET checkpoint_json=? WHERE activation_id=?",
                   (json.dumps(checkpoint), activation))
    return material


class NativeHelperBudgetCeilingPort:
    def __init__(self, runtime, principal):
        self.runtime, self.principal = runtime, principal

    def allows_child(self, *, parent_budget_grant_ref, child_budget_grant_ref):
        with self.runtime.store.connect() as tx:
            rows = tx.execute("SELECT a.checkpoint_json,h.parent_operation_id,h.current_activation_id,"
                              "h.contract_slice_json FROM helpers h JOIN helper_activations a "
                              "ON a.activation_id=h.current_activation_id WHERE h.owner_scope=?",
                              (self.principal.owner_scope,)).fetchall()
        for row in rows:
            lineage = json.loads(row["checkpoint_json"] or "{}").get("native_budget_lineage")
            if not lineage or (lineage["parent_budget_grant_ref"], lineage["child_budget_grant_ref"]) != (
                    parent_budget_grant_ref, child_budget_grant_ref):
                continue
            policy = self.runtime._execution_policy(row["parent_operation_id"])
            adapter = getattr(policy, "adapter", None)
            task = adapter.runtime.read_task(row["parent_operation_id"]) if adapter else None
            return bool(task and task.owner_scope == self.principal.owner_scope and
                        task.state.value == "RUNNING" and
                        task.activation_epoch == lineage["parent_activation_epoch"] and
                        asdict(task.budget) == lineage["parent_budget"] and
                        row["current_activation_id"] == lineage["activation_id"] and
                        canonical_hash(json.loads(row["contract_slice_json"])) == lineage["contract_hash"])
        return False


def _decode_helper(raw):
    body = json.loads(raw) if isinstance(raw, str) else dict(raw)
    for name in ("parent_ceiling", "child_ceiling"):
        ceiling = dict(body[name])
        ceiling["context_refs"] = tuple(ceiling["context_refs"])
        for field in ("capability_ids", "permissions", "effect_classes"):
            ceiling[field] = frozenset(ceiling[field])
        ceiling["deadline"] = datetime.fromisoformat(ceiling["deadline"])
        body[name] = HelperExecutionCeiling(**ceiling)
    body["created_at"] = datetime.fromisoformat(body["created_at"])
    return HelperCapabilityBinding(**body)


class NativeHelperLifecyclePort:
    """Narrow and persist ceilings on original helper activations, never a new helper."""
    def __init__(self, runtime, principal):
        self.runtime, self.store, self.principal = runtime, runtime.store, principal
        self.budget = NativeHelperBudgetCeilingPort(runtime, principal)

    def _activation(self, tx, helper_id):
        return tx.execute("SELECT h.*,a.checkpoint_json activation_checkpoint FROM helpers h "
                          "JOIN helper_activations a ON a.activation_id=h.current_activation_id "
                          "WHERE h.helper_id=? AND h.owner_scope=?",
                          (helper_id, self.principal.owner_scope)).fetchone()

    def bind_ceiling(self, binding):
        parent, child = binding.parent_ceiling, binding.child_ceiling
        if not self.budget.allows_child(parent_budget_grant_ref=parent.budget_grant_ref,
                                       child_budget_grant_ref=child.budget_grant_ref):
            raise ExecutionContractError("helper budget lineage is not owned by its parent")
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            row = self._activation(tx, binding.helper_id)
            if row is None or row["status"] != "RUNNING":
                raise ExecutionContractError("helper activation is not running")
            checkpoint = json.loads(row["activation_checkpoint"] or "{}")
            if any(checkpoint.get("native_usage", {}).values()):
                raise ExecutionContractError("helper ceiling must bind before its first model/tool boundary")
            lineage = checkpoint.get("native_budget_lineage") or {}
            current_task = tx.execute("SELECT state,activation_epoch,budget_json FROM agent_tasks "
                                     "WHERE task_id=? AND deployment_id=? AND owner_scope=?",
                                     (row["parent_operation_id"], self.store.deployment_id,
                                      self.principal.owner_scope)).fetchone()
            if (current_task is None or current_task["state"] != "RUNNING" or
                    current_task["activation_epoch"] != lineage.get("parent_activation_epoch") or
                    json.loads(current_task["budget_json"])["budget"] != lineage.get("parent_budget")):
                raise ExecutionContractError("parent budget changed before helper ceiling commit")
            contract = json.loads(row["contract_slice_json"])
            allowed = set(lineage.get("parent_capability_ids", ()))
            child_allowed = allowed.intersection(contract.get("capability_ceiling", allowed))
            deadline = lineage.get("parent_deadline")
            if (binding.assignment_ref != row["current_activation_id"] or
                    binding.binding_id != "native-helper-binding:" + row["current_activation_id"] or
                    parent.parent_task_id != row["parent_operation_id"] or
                    parent.owner_scope != self.principal.owner_scope or
                    parent.workspace_scope != lineage.get("workspace_scope") or
                    parent.contract_slice_ref != "native-helper-contract:" + lineage.get("contract_hash", "") or
                    parent.snapshot_hash != lineage.get("parent_view_fingerprint") or
                    binding.parent_view_fingerprint != lineage.get("parent_view_fingerprint") or
                    binding.child_view_fingerprint != canonical_hash({"parent": binding.parent_view_fingerprint,
                                                                     "ceiling": json.loads(_encode(child))}) or
                    not parent.capability_ids <= allowed or not child.capability_ids <= child_allowed or
                    not parent.permissions <= set(lineage.get("parent_permissions", ())) or
                    child.permissions != set(json.loads(row["effective_capabilities_json"])) or
                    not parent.effect_classes <= set(lineage.get("parent_effect_classes", ())) or
                    child.effect_classes != {lineage["capability_effect_classes"][x] for x in child.capability_ids} or
                    set(parent.context_refs) != set(contract.get("context_refs", ())) or
                    child.context_refs != parent.context_refs or
                    (deadline and parent.deadline > datetime.fromisoformat(deadline))):
                raise ExecutionContractError("helper ceiling differs from original parent/assignment facts")
            if child.deadline <= datetime.now(timezone.utc):
                raise ExecutionContractError("helper ceiling is already expired")
            encoded = json.loads(_encode(binding))
            previous = checkpoint.get("native_f3_binding")
            if previous is not None and previous != encoded:
                raise ExecutionContractError("helper immutable ceiling binding changed")
            checkpoint["native_f3_binding"] = encoded
            tx.execute("UPDATE helper_activations SET checkpoint_json=? WHERE activation_id=?",
                       (json.dumps(checkpoint), row["current_activation_id"]))
        return binding

    def read_binding(self, binding_id):
        prefix = "native-helper-binding:"
        if not isinstance(binding_id, str) or not binding_id.startswith(prefix):
            return None
        with self.store.connect() as tx:
            row = tx.execute("SELECT a.checkpoint_json FROM helpers h JOIN helper_activations a "
                             "ON a.activation_id=h.current_activation_id WHERE h.owner_scope=? AND a.activation_id=?",
                             (self.principal.owner_scope, binding_id[len(prefix):])).fetchone()
        body = json.loads(row[0] or "{}").get("native_f3_binding") if row else None
        return _decode_helper(body) if body else None

    def project_handoff(self, binding):
        if self.read_binding(binding.binding_id) != binding:
            raise ExecutionContractError("helper binding is not current")
        with self.store.connect() as tx:
            view = self.runtime.dispatcher.helpers.get(self.principal, binding.helper_id, connection=tx)
            row = self._activation(tx, binding.helper_id)
            usage = json.loads(row["activation_checkpoint"] or "{}").get("native_usage", {})
            child_id = self.runtime.dispatcher.helpers.child_operation_id(binding.helper_id, binding.assignment_ref)
            uncertainty = self.store.uncertainty_response_facts(child_id, self.principal.owner_scope, connection=tx)
            executions = tx.execute("SELECT execution_id,status,receipt_json FROM tool_executions "
                                    "WHERE handle_id=? AND owner_scope=?",
                                    (child_id, self.principal.owner_scope)).fetchall()
        if view["status"] not in {"SUCCEEDED", "FAILED", "PARTIAL", "CANCELED", "WAITING", "RECOVERABLE"}:
            raise ExecutionContractError("original helper has no settled result or recovery checkpoint")
        activation = view.get("activation") or {}
        effects = {item["evidence_ref"]: "APPLIED" for item in
                   uncertainty["actions_with_evidence"]["confirmed_completed_actions"]}
        effects.update({item["evidence_ref"]: "UNKNOWN" for item in
                        uncertainty["actions_with_evidence"]["unknown_actions"]})
        for fact in uncertainty["evidence"]["tool_facts"]:
            if fact.get("side_effect_state") == "UNKNOWN" or fact.get("status") == "unknown":
                ref = ("native-attempt:" + fact["attempt_id"] if fact.get("attempt_id") else
                       "native-tool-fact:" + child_id + ":" + canonical_hash(fact))
                effects[ref] = "UNKNOWN"
        for execution in executions:
            ref = "execution:" + execution["execution_id"]
            if execution["status"] in {"INTENT", "DISPATCHED", "FENCED", "LOST", "UNKNOWN"}:
                effects[ref] = "UNKNOWN"
            elif execution["status"] == "COMPLETED" and execution["receipt_json"]:
                # APPLIED means that the process ran; a failed exit is not proof
                # that its writes did not happen and is never task success.
                effects[ref] = "APPLIED"
        unknown = tuple(sorted(ref for ref, outcome in effects.items() if outcome == "UNKNOWN"))
        outcome = (HelperHandoffOutcome.UNKNOWN if unknown else
                   {"SUCCEEDED": HelperHandoffOutcome.SUCCEEDED, "FAILED": HelperHandoffOutcome.FAILED,
                    "CANCELED": HelperHandoffOutcome.CANCELLED}.get(view["status"], HelperHandoffOutcome.PARTIAL))
        milestones = [x for x in view.get("milestones", ())
                      if x["activation_id"] == binding.assignment_ref and x["status"] == "COMMITTED"]
        if outcome is HelperHandoffOutcome.SUCCEEDED and not milestones:
            raise ExecutionContractError("success has no original committed milestone")
        ref = ("native-helper-milestone:" + milestones[-1]["milestone_id"] if milestones else
               "native-helper-activation:" + binding.assignment_ref)
        result = view.get("result") if isinstance(view.get("result"), dict) else {}
        artifacts = result.get("artifacts") or []
        artifact_refs = (("native-helper-artifact-set:" + binding.assignment_ref + ":" + canonical_hash(artifacts),)
                         if artifacts else ())
        ceiling = binding.child_ceiling
        observed = datetime.fromisoformat((activation.get("completed_at") or view["updated_at"]).replace("Z", "+00:00"))
        return HelperHandoffAdmission(ref, binding.binding_id, binding.helper_id, binding.assignment_ref,
            ceiling.parent_task_id, ceiling.owner_scope, ceiling.workspace_scope, ceiling.contract_slice_ref,
            ceiling.context_refs, ceiling.budget_grant_ref, ceiling.permissions, ceiling.effect_classes,
            ceiling.snapshot_hash, (activation["tool_call"]["tool_call_id"],),
            ("native-helper-result:" + binding.assignment_ref,), artifact_refs, (ref,),
            tuple(sorted(effects.items())), (() if outcome is HelperHandoffOutcome.SUCCEEDED else
                                           ("native-helper-state:" + view["status"],)),
            tuple(sorted(usage.items())), outcome, unknown, observed)

    def read_artifact_result_set(self, binding_id, result_set_ref):
        binding = self.read_binding(binding_id)
        if binding is None or result_set_ref not in self.project_handoff(binding).artifact_result_set_refs:
            return None
        view = self.runtime.dispatcher.helpers.get(self.principal, binding.helper_id)
        result = view.get("result") if isinstance(view.get("result"), dict) else {}
        return tuple(result.get("artifacts") or ())

    def admit_handoff(self, binding, handoff):
        if not handoff.validates(binding) or self.project_handoff(binding) != handoff:
            raise ExecutionContractError("handoff differs from original result, effects, artifacts or usage")
        return handoff.handoff_ref
