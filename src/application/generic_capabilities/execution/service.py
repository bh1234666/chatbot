"""Owner-port-only coordination for F3 contracts."""

from __future__ import annotations

from datetime import datetime, timezone

from src.domain.generic_capabilities.execution import (
    ExecutionContractError, HelperCapabilityBinding, HelperHandoffAdmission,
    ProcessCleanupEvidence, ProcessHandle, ProcessLease, ProcessObservation,
    ProcessState, ProviderBinding, ProviderReadiness,
    ProviderReadinessProjection, SecretPurposeAuthorization,
)

from .ports import (
    ConfigurationSnapshotPort, ExecutionObservationPort, HelperBudgetCeilingPort,
    HelperLifecyclePort, ProcessLifecyclePort, ProviderBindingPort,
    SecretPurposeAuthorizationPort,
)


class GenericExecutionCoordinator:
    def __init__(self, *, processes: ProcessLifecyclePort,
                 helpers: HelperLifecyclePort,
                 helper_budgets: HelperBudgetCeilingPort,
                 configurations: ConfigurationSnapshotPort,
                 providers: ProviderBindingPort,
                 secrets: SecretPurposeAuthorizationPort,
                 observations: ExecutionObservationPort | None = None) -> None:
        self.processes = processes
        self.helpers = helpers
        self.helper_budgets = helper_budgets
        self.configurations = configurations
        self.providers = providers
        self.secrets = secrets
        self.observations = observations

    def create_process(self, handle: ProcessHandle,
                       lease: ProcessLease, *, owner_now: datetime) -> ProcessHandle:
        handle.assert_lease(lease, owner_now)
        if handle.state is not ProcessState.PENDING:
            raise ExecutionContractError("new process handle must be PENDING")
        stored = self.processes.create(handle, lease)
        if stored != handle:
            raise ExecutionContractError("process owner substituted handle")
        self._emit("generic.process.created", handle)
        return stored

    def transition_process(self, *, expected: ProcessHandle, target: ProcessState,
                           lease: ProcessLease, owner_now: datetime,
                           checkpoint_ref: str | None = None,
                           expected_checkpoint_ref: str | None = None,
                           cleanup_evidence: ProcessCleanupEvidence | None = None,
                           cancellation_epoch: int | None = None) -> ProcessHandle:
        if (target in {ProcessState.CLEANING, ProcessState.CLOSED} or
                (expected.state is ProcessState.CHECKPOINTED and target is ProcessState.RUNNING)):
            raise ExecutionContractError("dedicated recovery or cleanup operation is required")
        proposed = expected.transition(
            target, lease=lease, now=owner_now, checkpoint_ref=checkpoint_ref,
            expected_checkpoint_ref=expected_checkpoint_ref,
            cleanup_evidence=cleanup_evidence,
            cancellation_epoch=cancellation_epoch)
        stored = self.processes.transition(
            expected=expected, target=target, lease=lease, owner_now=owner_now,
            checkpoint_ref=checkpoint_ref,
            expected_checkpoint_ref=expected_checkpoint_ref,
            cleanup_evidence=cleanup_evidence,
            cancellation_epoch=cancellation_epoch)
        if stored != proposed:
            raise ExecutionContractError("process owner transition differs")
        self._emit("generic.process.transition", stored)
        return stored

    def resume_process(self, *, expected: ProcessHandle, checkpoint_ref: str,
                       lease: ProcessLease, owner_now: datetime) -> ProcessHandle:
        if expected.state is not ProcessState.CHECKPOINTED or expected.checkpoint_ref != checkpoint_ref:
            raise ExecutionContractError("exact checkpoint is required for restart")
        proposed = expected.transition(
            ProcessState.RUNNING, lease=lease, now=owner_now,
            expected_checkpoint_ref=checkpoint_ref)
        stored = self.processes.resume_from_checkpoint(
            expected=expected, checkpoint_ref=checkpoint_ref,
            lease=lease, owner_now=owner_now)
        if stored != proposed:
            raise ExecutionContractError("process owner restart differs")
        return stored

    def cleanup_process(self, *, expected: ProcessHandle, lease: ProcessLease,
                        owner_now: datetime) -> ProcessHandle:
        if expected.state not in {ProcessState.EXITED, ProcessState.FAILED,
                                  ProcessState.CANCELLED, ProcessState.UNKNOWN}:
            raise ExecutionContractError("cleanup requires terminal process scope")
        stored, evidence = self.processes.cleanup_owned_tree(
            expected=expected, lease=lease, owner_now=owner_now)
        proposed = expected.transition(
            ProcessState.CLEANING, lease=lease, now=owner_now,
            cleanup_evidence=evidence)
        if stored != proposed:
            raise ExecutionContractError("process owner cleanup differs")
        return stored

    def close_process(self, *, expected: ProcessHandle, lease: ProcessLease,
                      owner_now: datetime) -> ProcessHandle:
        if expected.state is not ProcessState.CLEANING or expected.cleanup_evidence is None:
            raise ExecutionContractError("close requires authoritative cleanup evidence")
        proposed = expected.transition(
            ProcessState.CLOSED, lease=lease, now=owner_now,
            cleanup_evidence=expected.cleanup_evidence)
        stored = self.processes.transition(
            expected=expected, target=ProcessState.CLOSED,
            lease=lease, owner_now=owner_now,
            cleanup_evidence=expected.cleanup_evidence)
        if stored != proposed:
            raise ExecutionContractError("process owner close differs")
        return stored

    def observe_process(self, *, expected: ProcessHandle,
                        observation: ProcessObservation) -> ProcessObservation:
        if not observation.binds(expected):
            raise ExecutionContractError("process observation is stale")
        stored = self.processes.append_observation(
            expected=expected, observation=observation)
        if stored != observation:
            raise ExecutionContractError("process owner substituted observation")
        return stored

    def cancel_process(self, *, expected: ProcessHandle, lease: ProcessLease,
                       cancellation_epoch: int,
                       owner_now: datetime) -> ProcessHandle:
        proposed = expected.transition(
            ProcessState.STOPPING, lease=lease, now=owner_now,
            cancellation_epoch=cancellation_epoch)
        stored = self.processes.cancel_owned_tree(
            expected=expected, lease=lease,
            cancellation_epoch=cancellation_epoch, owner_now=owner_now)
        if stored != proposed:
            raise ExecutionContractError("process cancellation differs")
        return stored

    def bind_helper(self, binding: HelperCapabilityBinding) -> HelperCapabilityBinding:
        if not self.helper_budgets.allows_child(
                parent_budget_grant_ref=binding.parent_ceiling.budget_grant_ref,
                child_budget_grant_ref=binding.child_ceiling.budget_grant_ref):
            raise ExecutionContractError("helper budget grant widened parent")
        stored = self.helpers.bind_ceiling(binding)
        if stored != binding:
            raise ExecutionContractError("helper owner substituted ceiling")
        return stored

    def admit_helper_handoff(self, *, binding_id: str,
                             handoff: HelperHandoffAdmission) -> str:
        binding = self.helpers.read_binding(binding_id)
        if binding is None or not handoff.validates(binding):
            raise ExecutionContractError("helper handoff widened or changed its assignment")
        admission_ref = self.helpers.admit_handoff(binding, handoff)
        if type(admission_ref) is not str or not admission_ref:
            raise ExecutionContractError("helper owner did not admit typed handoff")
        return admission_ref

    def validate_provider(self, binding: ProviderBinding, *, owner_now: datetime
                          ) -> tuple[ProviderReadinessProjection,
                                     tuple[SecretPurposeAuthorization, ...]]:
        owner_binding = self.providers.read_binding(binding.provider_binding_ref)
        if owner_binding != binding:
            raise ExecutionContractError("provider owner binding differs")
        configuration = self.configurations.read(
            binding.configuration.configuration_snapshot_ref)
        if configuration != binding.configuration:
            raise ExecutionContractError("configuration owner snapshot differs")
        readiness = self.providers.readiness(binding.provider_binding_ref)
        if not readiness.validates(binding, now=owner_now):
            raise ExecutionContractError("provider readiness is stale")
        if readiness.readiness is ProviderReadiness.UNAVAILABLE:
            raise ExecutionContractError("provider is unavailable")
        authorizations = tuple(self.secrets.authorize(
            requirement, binding=binding, owner_now=owner_now)
            for requirement in binding.secret_requirements)
        # Native secret probes complete after the initial readiness boundary.
        # Validate the issued grant at consumption time, not at a timestamp
        # preceding its creation; do not backdate the grant or extend expiry.
        consumed_at = datetime.now(timezone.utc)
        if (len({item.authority_ref for item in authorizations}) != len(authorizations) or
                not readiness.validates(binding, now=consumed_at) or
                any(type(item) is not SecretPurposeAuthorization or
                    not item.validates(requirement, binding, now=consumed_at)
                    for item, requirement in zip(authorizations, binding.secret_requirements))):
            raise ExecutionContractError("secret purpose authorization identity differs")
        return readiness, authorizations

    def _emit(self, event_type: str, handle: ProcessHandle) -> None:
        if self.observations is not None:
            self.observations.emit(event_type, (
                ("process_handle_id", handle.process_handle_id),
                ("state", handle.state.value),
                ("owner_scope", handle.owner_scope),
            ))
