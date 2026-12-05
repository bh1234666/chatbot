"""Generic facade over the original process owner; no secondary process ledger."""
from __future__ import annotations
from contextlib import closing
import json
from .domain import DomainFault
from . import runtime_ownership


class GenericProcessAdapter:
    def __init__(self, store, dispatcher=None, runtime=None):
        self.store = store
        self.dispatcher = dispatcher
        self.runtime = runtime
        if dispatcher is not None and dispatcher.store is not store:
            raise ValueError("Process owner must share the original Store")
        if runtime is not None and (runtime.store is not store or runtime.dispatcher is not dispatcher):
            raise ValueError("Process adapter must use the bound original Runtime dispatcher")

    def _owner(self):
        if self.dispatcher is None:
            raise DomainFault(503, "GENERIC_PROCESS_OWNER_UNBOUND", "dependency",
                              "Original process owner is unavailable")
        return self.dispatcher

    def execute_process(self, principal, parent_task_id, command, env=None,
                        limits=None, *, call_id=None, arguments=None,
                        failure_counts=None, dispatch_deadline=None):
        owner = self._owner()
        if type(command) is not list or not command or any(type(x) is not str for x in command):
            raise DomainFault(422, "COMMAND_INVALID", "validation", "Command argv is required")
        if type(call_id) is not str or not call_id:
            raise DomainFault(422, "GENERIC_CALL_ID_REQUIRED", "validation", "Original call id is required")
        if env or limits:
            raise DomainFault(422, "PROCESS_POLICY_OWNER_REQUIRED", "validation",
                              "Environment and limits must be configured through the original resource owner")
        claim = runtime_ownership.current(self.store, parent_task_id)
        if claim is None or claim["owner_scope"] != principal.owner_scope:
            raise DomainFault(409, "GENERIC_RUNTIME_REQUIRED", "concurrency", "Original runtime claim is required")
        with closing(self.store.connect()) as connection:
            runtime_ownership.assert_current(self.store, connection, parent_task_id)
        payload = dict(arguments or {})
        if any(key.startswith("_") for key in payload):
            raise DomainFault(422, "PROCESS_ARGUMENT_INVALID", "validation", "Internal fields are not accepted")
        if "argv" in payload and payload["argv"] != command:
            raise DomainFault(422, "PROCESS_ARGUMENT_INVALID", "validation", "Command argv differs")
        payload["argv"] = command
        payload.setdefault("idempotency_key", f"generic:{parent_task_id}:{claim['activation_epoch']}:{call_id}")
        # The dispatcher retains grant, lease, executable identity, Job limits,
        # cancellation, artifact persistence and UNKNOWN-side-effect handling.
        if self.runtime is None:
            raise DomainFault(503, "GENERIC_RUNTIME_OWNER_UNBOUND", "dependency",
                              "Original Runtime budget and completion boundary is required")
        from .generic_runtime_owner import NativeRuntimeInvocations
        result, _ = NativeRuntimeInvocations(self.runtime).execute(
            principal, parent_task_id, "process.run", payload, call_id=call_id,
            failure_counts=failure_counts, dispatch_deadline=dispatch_deadline)
        return result

    def monitor_execution(self, principal, invocation_id):
        self._owner()
        with closing(self.store.connect()) as connection:
            row = connection.execute(
                "SELECT execution_id,handle_id,status,intent_at,dispatched_at,receipt_json "
                "FROM tool_executions WHERE owner_scope=? AND execution_id=? AND tool_id='process.run'",
                (principal.owner_scope, invocation_id)).fetchone()
        if row is None:
            raise DomainFault(404, "INVOCATION_NOT_FOUND", "validation", "Process execution not found")
        self.store.operation(principal, row["handle_id"])
        value = dict(row)
        value["invocation_id"] = value["execution_id"]
        value["result"] = json.loads(value.pop("receipt_json")) if row["receipt_json"] else None
        return value

    def collect_completion_evidence(self, principal, invocation_id):
        value = self.monitor_execution(principal, invocation_id)
        if value["status"] != "COMPLETED" or value["result"] is None:
            raise DomainFault(409, "INVOCATION_NOT_COMPLETE", "validation",
                              "Original process owner has not committed a result")
        return value

    def propagate_cancellation(self, principal, parent_task_id):
        self.store.operation(principal, parent_task_id)
        return self._owner().interrupt_handle_resources(
            principal, parent_task_id, mode="cancel", reason="generic_parent_cancel")
