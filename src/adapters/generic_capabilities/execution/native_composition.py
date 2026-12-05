"""Task-scoped F3 assembly over the six original production owners."""
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import json

from src.application.generic_capabilities.execution.service import GenericExecutionCoordinator
from src.domain.generic_capabilities.execution import (ExecutionContractError, HelperExecutionCeiling,
    HelperCapabilityBinding, canonical_hash)
from .native_process_ports import (NativeProcessLifecyclePort, NativeHelperLifecyclePort,
                                   NativeHelperBudgetCeilingPort, _encode)
from .native_provider_ports import NativeConfigurationSnapshotPort, NativeProviderBindingPort
from .native_secret_port import NativeSecretPurposeAuthorizationPort
from .readiness import (ExecutionOwnerPorts, OwnerPortBinding, EXPECTED_OWNER_PORTS,
                        ExecutionOwnerReadinessGate)


@dataclass(frozen=True)
class NativeExecutionBinding:
    ports: ExecutionOwnerPorts
    coordinator: GenericExecutionCoordinator


class NativeExecutionComposition:
    def __init__(self, runtime):
        self.runtime = runtime
        self.control = runtime.dispatcher.control
        if self.control is None or self.control.store is not runtime.store:
            raise ExecutionContractError("F3 requires the original shared ControlServices owner")
        if runtime.dispatcher.helpers.store is not runtime.store:
            raise ExecutionContractError("F3 helper owner must share the original Store")

    def for_call(self, principal, *, task_id, call_id, failure_counts,
                 authority_arguments=None, dispatch_deadline=None):
        self.runtime.store.operation(principal, task_id)
        instances = {
            "process": NativeProcessLifecyclePort(self.runtime, principal, task_id=task_id,
                call_id=call_id, failure_counts=failure_counts,
                authority_arguments=authority_arguments or {}, dispatch_deadline=dispatch_deadline),
            "helper": NativeHelperLifecyclePort(self.runtime, principal),
            "helper_budget": NativeHelperBudgetCeilingPort(self.runtime, principal),
            "configuration": NativeConfigurationSnapshotPort(self.control, owner_scope=principal.owner_scope),
            "provider": NativeProviderBindingPort(self.control, owner_scope=principal.owner_scope),
            "secret": NativeSecretPurposeAuthorizationPort(self.control, owner_scope=principal.owner_scope,
                                                            principal_id=principal.principal_id),
        }
        bindings = {}
        for slot, instance in instances.items():
            port_id, component, schema_hash, methods = EXPECTED_OWNER_PORTS[slot]
            ready = all(callable(getattr(instance, name, None)) for name in methods)
            bindings[slot] = OwnerPortBinding(slot, port_id, component, "5.1.0", schema_hash,
                type(instance).__module__ + "." + type(instance).__qualname__, True, ready, instance)
        ports = ExecutionOwnerPorts(**bindings)
        readiness = ExecutionOwnerReadinessGate().evaluate(ports)
        if not readiness.ready:
            raise ExecutionContractError("original F3 owner bindings are incomplete: " + str(readiness.rejected_slots))
        coordinator = GenericExecutionCoordinator(processes=instances["process"], helpers=instances["helper"],
            helper_budgets=instances["helper_budget"], configurations=instances["configuration"],
            providers=instances["provider"], secrets=instances["secret"])
        return NativeExecutionBinding(ports, coordinator)

    def bind_helper_activation(self, principal, helper, lineage):
        binding = self.for_call(principal, task_id=helper["parent_operation_id"],
                                call_id=helper["current_activation_id"], failure_counts={})
        helper_port = binding.ports.helper.instance
        binding_id = "native-helper-binding:" + helper["current_activation_id"]
        previous = helper_port.read_binding(binding_id)
        if previous is not None:
            return previous
        now = datetime.now(timezone.utc)
        contract = helper["contract_slice"]
        deadlines = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in (
            lineage.get("parent_deadline"), contract.get("deadline"),
            (contract.get("budget") or {}).get("deadline")) if value]
        # A bounded native helper slice receives its own enforced deadline when
        # the parent is open-ended. This narrows authority and is persisted below.
        deadline = min(deadlines) if deadlines else now + timedelta(seconds=300)
        parent_ids = frozenset(lineage["parent_capability_ids"])
        child_ids = parent_ids.intersection(contract.get("capability_ceiling", parent_ids)) - {
            "agent.delegate", "continuation.resume"}
        common = dict(parent_task_id=helper["parent_operation_id"], owner_scope=principal.owner_scope,
            workspace_scope=lineage["workspace_scope"],
            contract_slice_ref="native-helper-contract:" + lineage["contract_hash"],
            context_refs=tuple(contract.get("context_refs") or ()),
            snapshot_hash=lineage["parent_view_fingerprint"], deadline=deadline)
        parent = HelperExecutionCeiling(**common, capability_ids=parent_ids,
            permissions=frozenset(lineage["parent_permissions"]),
            effect_classes=frozenset(lineage["parent_effect_classes"]),
            budget_grant_ref=lineage["parent_budget_grant_ref"])
        child = HelperExecutionCeiling(**common, capability_ids=child_ids,
            permissions=frozenset(helper["effective_capabilities"]),
            effect_classes=frozenset(lineage["capability_effect_classes"][name] for name in child_ids),
            budget_grant_ref=lineage["child_budget_grant_ref"])
        typed = HelperCapabilityBinding(binding_id, helper["helper_id"], helper["current_activation_id"],
            lineage["parent_view_fingerprint"], canonical_hash({"parent": lineage["parent_view_fingerprint"],
                                                              "ceiling": json.loads(_encode(child))}),
            parent, child, now)
        return binding.coordinator.bind_helper(typed)

    def helper_result(self, principal, view):
        bound = self.for_call(principal, task_id=view["parent_operation_id"],
                              call_id=view["current_activation_id"], failure_counts={})
        port = bound.ports.helper.instance
        binding_id = "native-helper-binding:" + view["current_activation_id"]
        binding = port.read_binding(binding_id)
        if binding is None:
            return view  # Legacy unbudgeted operations have no typed authority.
        handoff = port.project_handoff(binding)
        ref = bound.coordinator.admit_helper_handoff(binding_id=binding_id, handoff=handoff)
        return {**view, "generic_handoff_ref": ref, "generic_handoff": json.loads(_encode(handoff))}


def install_native_execution(runtime):
    existing = getattr(runtime, "generic_execution_composition", None)
    if existing is not None:
        if existing.runtime is not runtime:
            raise ExecutionContractError("F3 is already bound to another Runtime")
        return existing
    composition = NativeExecutionComposition(runtime)
    runtime.generic_execution_composition = composition
    return composition
