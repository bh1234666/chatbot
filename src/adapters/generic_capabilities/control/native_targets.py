"""F4 helper/process cancellation through the existing native owners."""
from dataclasses import asdict
from datetime import datetime, timezone
import json

from src.domain.generic_capabilities.control.model import (
    CancelAcknowledgement, CancelAcknowledgementOutcome, ControlContractError, canonical_hash,
)


class _NativeTarget:
    kind = ""

    def __init__(self, runtime, principal, cancellations):
        self.runtime, self.store = runtime, runtime.store
        self.principal, self.cancellations = principal, cancellations

    def _current(self, request):
        self.store.operation(self.principal, request.fence.task_id)
        request.fence.assert_exact(self.cancellations.current_watermark(request.fence.task_id))

    def _prior(self, target_ref, request, tx=None):
        if tx is None:
            with self.store.connect() as connection:
                return self._prior(target_ref, request, connection)
        row = tx.execute("SELECT event_id,occurred_at,payload_json FROM domain_events WHERE stream_id=? "
                         "AND event_type='generic.target_cancelled' AND json_extract(payload_json,'$.request_id')=? "
                         "AND json_extract(payload_json,'$.target_owner')=? "
                         "AND json_extract(payload_json,'$.target_ref')=? ORDER BY stream_seq LIMIT 1",
                         ("chain:" + request.fence.task_id, request.request_id, self.kind, target_ref)).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        if payload["cancel_scope_id"] != request.cancel_scope_id or payload["fence"] != asdict(request.fence):
            raise ControlContractError("cancellation request identity was reused with another fence")
        return CancelAcknowledgement(request.cancel_scope_id, self.kind, target_ref,
            CancelAcknowledgementOutcome(payload["outcome"]), "event:" + row["event_id"], request.fence,
            datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00")))

    def _record(self, target_ref, request, outcome, facts):
        self._current(request)
        now = datetime.now(timezone.utc)
        payload = {"request_id": request.request_id, "cancel_scope_id": request.cancel_scope_id,
                   "target_owner": self.kind, "target_ref": target_ref,
                   "fence": asdict(request.fence), "outcome": outcome.value, "facts": facts}
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            request.fence.assert_exact(self.cancellations._watermark(tx, request.fence.task_id))
            prior = self._prior(target_ref, request, tx)
            if prior is not None:
                return prior
            event = self.store._append_event(tx, "chain:" + request.fence.task_id,
                "generic.target_cancelled", self.principal.principal_id, payload,
                correlation_id=request.fence.task_id)
        return self._prior(target_ref, request)

    def _unknown(self, operation_id):
        with self.store.connect() as tx:
            facts = self.store.uncertainty_response_facts(operation_id, self.principal.owner_scope, connection=tx)
            unresolved = bool(facts["actions_with_evidence"]["unknown_actions"])
            fenced = tx.execute("SELECT 1 FROM tool_executions WHERE handle_id=? AND owner_scope=? "
                                "AND status IN ('INTENT','DISPATCHED','FENCED','LOST','UNKNOWN') LIMIT 1",
                                (operation_id, self.principal.owner_scope)).fetchone()
        return unresolved or fenced is not None


class NativeProcessCancellationPort(_NativeTarget):
    kind = "PROCESS"

    def cancel(self, *, target_ref, request):
        self._current(request)
        prior = self._prior(target_ref, request)
        if prior is not None:
            return prior
        execution_id = target_ref.removeprefix("execution:")
        with self.store.connect() as tx:
            row = tx.execute("SELECT * FROM tool_executions WHERE execution_id=? AND owner_scope=? "
                             "AND tool_id='process.run'", (execution_id, self.principal.owner_scope)).fetchone()
            from .native_inventory import NativeCancellationInventory
            handles, _ = NativeCancellationInventory(self.runtime, self.principal).handles(tx, request.fence.task_id)
        if row is None or row["handle_id"] not in handles:
            raise ControlContractError("process cancellation target is not owned by this task")
        if row["status"] == "COMPLETED":
            return self._record(target_ref, request, CancelAcknowledgementOutcome.APPLIED,
                                {"execution_id": execution_id, "original_status": row["status"]})
        facts = self.runtime.dispatcher.interrupt_handle_resources(self.principal, row["handle_id"],
            mode="cancel", reason=request.reason_code)
        active = self.runtime.dispatcher.handle_resource_state(self.principal, row["handle_id"])
        unknown = bool(active["active_process_count"]) or self._unknown(row["handle_id"])
        return self._record(target_ref, request,
            CancelAcknowledgementOutcome.UNKNOWN if unknown else CancelAcknowledgementOutcome.ACKNOWLEDGED,
            {"execution_id": execution_id, "quiescent": not active["active_process_count"],
             "owner_receipt": facts})


class NativeHelperCancellationPort(_NativeTarget):
    kind = "HELPER"

    def cancel(self, *, target_ref, request):
        self._current(request)
        prior = self._prior(target_ref, request)
        if prior is not None:
            return prior
        helper_id = target_ref.removeprefix("helper:")
        view = self.runtime.dispatcher.helpers.get(self.principal, helper_id)
        from .native_inventory import NativeCancellationInventory
        with self.store.connect() as tx:
            handles, _ = NativeCancellationInventory(self.runtime, self.principal).handles(tx, request.fence.task_id)
        if view["parent_operation_id"] not in handles:
            raise ControlContractError("helper cancellation target is not owned by this task")
        was_successful = view["status"] == "SUCCEEDED"
        if view["status"] not in {"SUCCEEDED", "FAILED", "PARTIAL", "CANCELED"}:
            view = self.runtime.dispatcher.helpers.cancel(self.principal, helper_id, view["version"], request.reason_code)
        child = self.runtime.dispatcher.helpers.child_operation_id(helper_id, view["current_activation_id"])
        with self.store.connect() as tx:
            exists = tx.execute("SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?",
                                (child, self.principal.owner_scope)).fetchone()
        active = self.runtime.dispatcher.handle_resource_state(self.principal, child) if exists else {"quiescent": True}
        unknown = not active["quiescent"] or (exists is not None and self._unknown(child))
        outcome = (CancelAcknowledgementOutcome.UNKNOWN if unknown else
                   CancelAcknowledgementOutcome.APPLIED if was_successful else CancelAcknowledgementOutcome.ACKNOWLEDGED)
        return self._record(target_ref, request, outcome,
                            {"helper_id": helper_id, "activation_id": view["current_activation_id"],
                             "status": view["status"], "quiescent": active["quiescent"]})
