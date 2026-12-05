"""Generic helper facade over original Runtime/Helper/Continuation owners.

Native helper_id and activation_id are the identities. There is no secondary
invocation queue, helper state machine, nested-budget table or background loop.
"""
from __future__ import annotations
from typing import Any
from .domain import DomainFault, Principal, Store


class GenericHelperAdapter:
    def __init__(self, store: Store, helper_port=None, runtime=None):
        self.store = store
        self.helper_port = helper_port
        self.runtime = runtime
        if runtime is not None and runtime.store is not store:
            raise ValueError("Helper adapter must share the original Store")

    def invoke_helper(self, principal: Principal, parent_task_id: str,
                      helper_config: dict[str, Any], arguments: dict[str, Any], *,
                      call_id=None, failure_counts=None, dispatch_deadline=None,
                      helper_resume=None) -> dict[str, Any]:
        """Admit, execute and consume through the original Runtime boundary."""
        if self.helper_port is None or self.runtime is None:
            raise DomainFault(503, "HELPER_OWNER_UNBOUND", "dependency",
                              "Original Runtime and helper owner are required")
        if self.runtime.store is not self.store or self.runtime.dispatcher.helpers is not self.helper_port:
            raise ValueError("Helper adapter must use the bound original Runtime owner")
        if type(helper_config) is not dict or type(arguments) is not dict:
            raise DomainFault(422, "HELPER_CONFIG_INVALID", "validation", "Helper config and arguments are required")
        contract = helper_config.get("contract_slice") or arguments
        branch = {"branch_key": call_id, "work_role": helper_config.get("work_role", "general"),
                  "contract_slice": contract,
                  "capabilities": helper_config.get("capabilities", list(principal.capabilities))}
        payload = {"branches": [branch]}
        for source, target in (("parent_chain_id", "chain_id"), ("parent_node_id", "parent_node_id")):
            if helper_config.get(source):
                payload[target] = helper_config[source]
        from .generic_runtime_owner import NativeRuntimeInvocations
        result, _ = NativeRuntimeInvocations(self.runtime).execute(
            principal, parent_task_id, "agent.delegate", payload, call_id=call_id,
            failure_counts=failure_counts, dispatch_deadline=dispatch_deadline,
            helper_resume=helper_resume)
        return result

    def read_native_helper(self, principal, helper_id):
        if self.helper_port is None:
            raise DomainFault(503, "HELPER_OWNER_UNBOUND", "dependency", "Original helper owner is required")
        return self.helper_port.get(principal, helper_id)

    def collect_native_result(self, principal, helper_id):
        view = self.read_native_helper(principal, helper_id)
        if view["status"] not in ("SUCCEEDED", "FAILED", "PARTIAL", "CANCELED"):
            raise DomainFault(409, "HELPER_NOT_COMPLETE", "validation", "Original helper has not completed")
        return view

    def cancel_native_helper(self, principal, helper_id, expected_version, reason="generic_parent_cancel"):
        if self.helper_port is None:
            raise DomainFault(503, "HELPER_OWNER_UNBOUND", "dependency", "Original helper owner is required")
        return self.helper_port.cancel(principal, helper_id, expected_version, reason)

    def collect_helper_result(self, principal, invocation_id):
        """Compatibility name; invocation_id is the actual original helper_id."""
        return self.collect_native_result(principal, invocation_id)
