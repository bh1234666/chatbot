"""One bounded deterministic F3 module conformance routine."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from src.application.generic_capabilities.execution import GenericExecutionCoordinator
from src.domain.generic_capabilities.execution import (
    CONDITIONAL_EXTENSIONS_ACTIVATED, ConfigurationSnapshotRef,
    DataEgressClass, ExecutionContractError, HelperCapabilityBinding,
    HelperExecutionCeiling, HelperHandoffAdmission, HelperHandoffOutcome,
    ProcessCleanupEvidence, ProcessHandle, ProcessLease, ProcessObservation,
    ProcessState, ProviderBinding, ProviderReadiness,
    ProviderReadinessProjection, ProviderRetryClass, SecretPurposeRequirement,
    SecretPurposeAuthorization, SecretAuthorizationDecision, canonical_hash,
)

from .ddl import DDL_OBJECTS
from .readiness import (
    EXPECTED_OWNER_PORTS, ExecutionOwnerPorts, ExecutionOwnerReadinessGate,
    OwnerPortBinding,
)


class ConformanceProcessOwner:
    def __init__(self) -> None:
        self.value = None
        self.observations = []

    def create(self, handle, lease): self.value = handle; return handle
    def read(self, **identity): return self.value
    def transition(self, *, expected, target, lease, owner_now,
                   checkpoint_ref=None, expected_checkpoint_ref=None,
                   cleanup_evidence=None, cancellation_epoch=None):
        if self.value != expected: raise ExecutionContractError("process CAS stale")
        self.value = expected.transition(
            target, lease=lease, now=owner_now,
            checkpoint_ref=checkpoint_ref,
            expected_checkpoint_ref=expected_checkpoint_ref,
            cleanup_evidence=cleanup_evidence,
            cancellation_epoch=cancellation_epoch)
        return self.value
    def append_observation(self, *, expected, observation):
        if self.value != expected: raise ExecutionContractError("process CAS stale")
        self.observations.append(observation); return observation
    def cancel_owned_tree(self, *, expected, lease, cancellation_epoch, owner_now):
        return self.transition(expected=expected, target=ProcessState.STOPPING,
                               lease=lease, owner_now=owner_now,
                               cancellation_epoch=cancellation_epoch)
    def cleanup_owned_tree(self, *, expected, lease, owner_now):
        evidence = ProcessCleanupEvidence(
            expected.process_handle_id, "receipt:tree-clean", "receipt:stdout-clean",
            "receipt:stderr-clean", "receipt:checkpoint-clean",
            lease.lease_epoch, lease.fencing_token, owner_now)
        value = self.transition(expected=expected, target=ProcessState.CLEANING,
                                lease=lease, owner_now=owner_now,
                                cleanup_evidence=evidence)
        return value, evidence
    def resume_from_checkpoint(self, *, expected, checkpoint_ref, lease, owner_now):
        return self.transition(expected=expected, target=ProcessState.RUNNING,
                               lease=lease, owner_now=owner_now,
                               expected_checkpoint_ref=checkpoint_ref)


class ConformanceHelperOwner:
    def __init__(self): self.value = None; self.handoff = None
    def bind_ceiling(self, binding): self.value = binding; return binding
    def read_binding(self, binding_id):
        return self.value if self.value and self.value.binding_id == binding_id else None
    def admit_handoff(self, binding, handoff):
        if binding != self.value: raise ExecutionContractError("helper binding stale")
        self.handoff = handoff; return "helper-handoff-admission:1"


class ConformanceBudgetOwner:
    def allows_child(self, *, parent_budget_grant_ref, child_budget_grant_ref):
        return (parent_budget_grant_ref, child_budget_grant_ref) == (
            "budget-parent", "budget-child")


class ConformanceConfigurationOwner:
    def __init__(self, value): self.value = value
    def read(self, configuration_snapshot_ref):
        return self.value if self.value.configuration_snapshot_ref == configuration_snapshot_ref else None


class ConformanceProviderOwner:
    def __init__(self, binding, readiness): self.binding, self.value = binding, readiness
    def read_binding(self, provider_binding_ref):
        return self.binding if self.binding.provider_binding_ref == provider_binding_ref else None
    def readiness(self, provider_binding_ref): return self.value


class ConformanceSecretOwner:
    def authorize(self, requirement, *, binding, owner_now):
        return SecretPurposeAuthorization(
            "secret-authority:1", requirement.requirement_ref, requirement.purpose_id,
            requirement.owner_scope, binding.provider_binding_ref, binding.provider_id,
            binding.provider_version, binding.configuration.configuration_snapshot_ref,
            binding.configuration.configuration_revision,
            binding.configuration.configuration_fingerprint,
            requirement.allowed_operation, requirement.data_egress_ceiling,
            requirement.secret_reference_type, "secret-reference:1",
            SecretAuthorizationDecision.AUTHORIZED, "redacted-secret-receipt:1",
            owner_now, owner_now + timedelta(minutes=2))


class ConformanceObservationOwner:
    def __init__(self): self.events = []
    def emit(self, event_type, attributes): self.events.append((event_type, attributes))


def _binding(slot, instance):
    port_id, owner, schema_hash, _ = EXPECTED_OWNER_PORTS[slot]
    return OwnerPortBinding(slot, port_id, owner, "5.1.0",
                            schema_hash, f"conformance-{slot}", True, True, instance)


def bounded_module_conformance() -> dict[str, object]:
    now = datetime.now(timezone.utc)
    lease = ProcessLease("process-lease:1", "deployment-1", "owner-1",
                         "process-owner:1", 1, 1, 1,
                         now + timedelta(minutes=5))
    environment_refs = ("env-ref:LANG", "secret-purpose-ref:provider-token")
    argv = ("synthetic-executor", "--bounded")
    handle = ProcessHandle(
        process_handle_id="process:1", deployment_id="deployment-1",
        owner_scope="owner-1", process_lease_ref=lease.process_lease_ref,
        process_identity_hash=canonical_hash(("pid", 101, "image", "synthetic")),
        argv=argv, argv_hash=canonical_hash(argv), cwd_ref="workspace:cwd:1",
        environment_refs=environment_refs,
        environment_ref_set_hash=canonical_hash(environment_refs),
        shell_interpolation=False, shell_authority_ref=None, stdin_mode="NONE",
        stdout_artifact_ref="artifact:stdout:1", stderr_artifact_ref="artifact:stderr:1",
        timeout_ms=30_000, process_tree_policy="OWNED_TREE",
        checkpoint_policy="OPTIONAL", cleanup_policy="ALWAYS",
        state=ProcessState.PENDING, activation_epoch=1, lease_epoch=1,
        fencing_token=1, cancellation_epoch=0, checkpoint_ref=None,
        cleanup_evidence=None, created_at=now, updated_at=now)

    parent = HelperExecutionCeiling(
        "task-1", "owner-1", "workspace-1", "contract-slice:1",
        ("context:1", "context:2"), frozenset({"cap.query", "cap.exec"}),
        frozenset({"read", "execute"}), frozenset({"NONE", "PROCESS"}),
        canonical_hash(("snapshot", 1)), "budget-parent",
        now + timedelta(minutes=10))
    child = replace(parent, context_refs=("context:1",),
                    capability_ids=frozenset({"cap.query"}),
                    permissions=frozenset({"read"}),
                    effect_classes=frozenset({"NONE"}),
                    budget_grant_ref="budget-child",
                    deadline=now + timedelta(minutes=5))
    helper_binding = HelperCapabilityBinding(
        "helper-binding:1", "helper:1", "assignment:1",
        canonical_hash(("parent-view", 1)), canonical_hash(("child-view", 1)),
        parent, child, now)

    configuration = ConfigurationSnapshotRef(
        "configuration:1", "deployment-1", "owner-1", "plugin-1", "1.0.0", 1,
        canonical_hash(("configuration-schema", 1)),
        canonical_hash(("redacted-configuration", 1)),
        canonical_hash(("configuration-fingerprint", 1)),
        canonical_hash(("secret-reference-set", 1)), "redacted-view:1")
    secret = SecretPurposeRequirement(
        "secret-requirement:1", "provider-invoke", "owner-1", "provider-1",
        "invoke", DataEgressClass.NONE, "OS_KEYRING")
    provider = ProviderBinding(
        "provider-binding:1", "deployment-1", "owner-1", "endpoint:1",
        configuration, (secret,), "provider-1", "1.0.0",
        canonical_hash(("negotiation", 1)), configuration.configuration_fingerprint,
        DataEgressClass.NONE, 30_000, ProviderRetryClass.RECONCILIATION_ONLY,
        ProviderReadiness.READY, 1, canonical_hash(("readiness-schema", 1)),
        now + timedelta(minutes=3), (), True)
    readiness = ProviderReadinessProjection(
        provider.provider_binding_ref, provider.fingerprint, 1,
        provider.readiness_schema_hash, ProviderReadiness.READY, (), now,
        provider.readiness_fresh_until)

    processes = ConformanceProcessOwner()
    helpers = ConformanceHelperOwner()
    budgets = ConformanceBudgetOwner()
    configurations = ConformanceConfigurationOwner(configuration)
    providers = ConformanceProviderOwner(provider, readiness)
    secrets = ConformanceSecretOwner()
    observations = ConformanceObservationOwner()
    coordinator = GenericExecutionCoordinator(
        processes=processes, helpers=helpers, helper_budgets=budgets,
        configurations=configurations, providers=providers, secrets=secrets,
        observations=observations)

    current = coordinator.create_process(handle, lease, owner_now=now)
    current = coordinator.transition_process(
        expected=current, target=ProcessState.STARTING,
        lease=lease, owner_now=now)
    current = coordinator.transition_process(
        expected=current, target=ProcessState.RUNNING,
        lease=lease, owner_now=now)
    running_observation = ProcessObservation(
        "deployment-1", "owner-1", current.process_handle_id, 1, "STATE",
        ProcessState.RUNNING, 1, 1, 1, 0, None, "evidence:running", None, now)
    coordinator.observe_process(expected=current, observation=running_observation)
    current = coordinator.cancel_process(
        expected=current, lease=lease, cancellation_epoch=1, owner_now=now)
    current = coordinator.transition_process(
        expected=current, target=ProcessState.CANCELLED,
        lease=lease, owner_now=now, cancellation_epoch=2)
    current = coordinator.cleanup_process(expected=current, lease=lease, owner_now=now)
    current = coordinator.close_process(expected=current, lease=lease, owner_now=now)

    coordinator.bind_helper(helper_binding)
    handoff = HelperHandoffAdmission(
        "handoff:1", helper_binding.binding_id, helper_binding.helper_id,
        helper_binding.assignment_ref, child.parent_task_id, child.owner_scope,
        child.workspace_scope, child.contract_slice_ref, child.context_refs,
        child.budget_grant_ref, child.permissions, child.effect_classes,
        child.snapshot_hash, ("invocation:1",), ("result:1",),
        ("artifact-result-set:1",), ("evidence:1",),
        (("effect:1", "CONFIRMED_NOT_APPLIED"),), (), (("cpu_ms", 1),),
        HelperHandoffOutcome.SUCCEEDED, (), now)
    coordinator.admit_helper_handoff(binding_id=helper_binding.binding_id,
                                     handoff=handoff)
    provider_projection, secret_authorities = coordinator.validate_provider(
        provider, owner_now=now)

    rejected = 0
    try:
        coordinator.create_process(handle, replace(lease, fencing_token=2), owner_now=now)
    except ExecutionContractError:
        rejected += 1
    try:
        HelperCapabilityBinding(
            "bad-binding", "helper:bad", "assignment:bad",
            canonical_hash(("parent", 1)), canonical_hash(("child", 1)), parent,
            replace(child, permissions=frozenset({"read", "admin"})), now)
    except ExecutionContractError:
        rejected += 1
    try:
        replace(provider, configuration_fingerprint=canonical_hash(("substitute", 1)))
    except ExecutionContractError:
        rejected += 1

    owner_ports = ExecutionOwnerPorts(
        process=_binding("process", processes), helper=_binding("helper", helpers),
        helper_budget=_binding("helper_budget", budgets),
        configuration=_binding("configuration", configurations),
        provider=_binding("provider", providers), secret=_binding("secret", secrets))
    owner_readiness = ExecutionOwnerReadinessGate().evaluate(owner_ports)
    if (current.state is not ProcessState.CLOSED or
            helpers.value != helper_binding or helpers.handoff != handoff or
            not provider_projection.validates(provider, now=now) or
            len(secret_authorities) != 1 or rejected != 3 or
            not owner_readiness.ready or len(DDL_OBJECTS) != 2 or
            CONDITIONAL_EXTENSIONS_ACTIVATED):
        raise AssertionError("F3 bounded conformance failed")
    return {
        "checks": 12, "rejections": rejected,
        "process_state": current.state.value,
        "process_observations": len(processes.observations),
        "helper_binding": helper_binding.binding_id,
        "provider_readiness": provider_projection.readiness.value,
        "secret_authority_ref_count": len(secret_authorities),
        "owner_port_slots": len(owner_readiness.states),
        "owner_port_fingerprint": owner_readiness.fingerprint,
        "ddl_objects": tuple(DDL_OBJECTS),
        "conditional_extensions_activated": 0,
        "provider_effects": 0, "network_effects": 0,
        "qq_effects": 0, "attack_effects": 0,
    }
