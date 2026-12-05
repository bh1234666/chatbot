"""F3 owner ports. Existing owners remain authoritative behind these surfaces."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from src.domain.generic_capabilities.execution import (
    ConfigurationSnapshotRef, HelperCapabilityBinding, HelperExecutionCeiling,
    HelperHandoffAdmission, ProcessCleanupEvidence, ProcessHandle, ProcessLease,
    ProcessObservation, ProcessState,
    ProviderBinding, ProviderReadinessProjection, SecretPurposeRequirement,
    SecretPurposeAuthorization,
)


class ProcessLifecyclePort(Protocol):
    """CMP-06 process owner; callers store refs only."""

    def create(self, handle: ProcessHandle, lease: ProcessLease) -> ProcessHandle: ...
    def read(self, *, deployment_id: str, owner_scope: str,
             process_handle_id: str) -> ProcessHandle | None: ...
    def transition(self, *, expected: ProcessHandle, target: ProcessState,
                   lease: ProcessLease, owner_now: datetime,
                   checkpoint_ref: str | None = None,
                   expected_checkpoint_ref: str | None = None,
                   cleanup_evidence: ProcessCleanupEvidence | None = None,
                   cancellation_epoch: int | None = None) -> ProcessHandle: ...
    def resume_from_checkpoint(self, *, expected: ProcessHandle,
                               checkpoint_ref: str, lease: ProcessLease,
                               owner_now: datetime) -> ProcessHandle: ...
    def append_observation(self, *, expected: ProcessHandle,
                           observation: ProcessObservation) -> ProcessObservation: ...
    def cancel_owned_tree(self, *, expected: ProcessHandle, lease: ProcessLease,
                          cancellation_epoch: int,
                          owner_now: datetime) -> ProcessHandle: ...
    def cleanup_owned_tree(self, *, expected: ProcessHandle, lease: ProcessLease,
                           owner_now: datetime) -> tuple[ProcessHandle, ProcessCleanupEvidence]: ...


class HelperLifecyclePort(Protocol):
    """CMP-03 helper owner; F3 validates but never persists helper state."""

    def bind_ceiling(self, binding: HelperCapabilityBinding) -> HelperCapabilityBinding: ...
    def read_binding(self, binding_id: str) -> HelperCapabilityBinding | None: ...
    def admit_handoff(self, binding: HelperCapabilityBinding,
                      handoff: HelperHandoffAdmission) -> str: ...


class HelperBudgetCeilingPort(Protocol):
    """CMP-08 decision over grant references; no budget totals are copied here."""

    def allows_child(self, *, parent_budget_grant_ref: str,
                     child_budget_grant_ref: str) -> bool: ...


class ConfigurationSnapshotPort(Protocol):
    """CMP-11 immutable redacted configuration owner."""

    def read(self, configuration_snapshot_ref: str) -> ConfigurationSnapshotRef | None: ...


class ProviderBindingPort(Protocol):
    """CMP-05 provider identity/readiness owner."""

    def read_binding(self, provider_binding_ref: str) -> ProviderBinding | None: ...
    def readiness(self, provider_binding_ref: str) -> ProviderReadinessProjection: ...


class SecretPurposeAuthorizationPort(Protocol):
    """CMP-10 authorizes opaque purposes and returns authority refs only."""

    def authorize(self, requirement: SecretPurposeRequirement, *,
                  binding: ProviderBinding,
                  owner_now: datetime) -> SecretPurposeAuthorization: ...


class ExecutionObservationPort(Protocol):
    def emit(self, event_type: str, attributes: tuple[tuple[str, str], ...]) -> None: ...
