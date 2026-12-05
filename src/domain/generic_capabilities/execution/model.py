"""V5.1 F3 immutable process, helper and provider contracts.

This module owns no process, helper, provider, configuration or secret state.
It contains references and validation rules only.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
import re
from typing import Any, Mapping


class ExecutionContractError(ValueError):
    pass


def _text(value: Any, name: str, maximum: int = 500) -> str:
    if type(value) is not str or not value or len(value) > maximum:
        raise ExecutionContractError(f"{name} is outside bounds")
    return value


def _integer(value: Any, name: str, minimum: int = 0,
             maximum: int = 2**63 - 1) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ExecutionContractError(f"{name} is outside bounds")
    return value


def _time(value: Any, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise ExecutionContractError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _hash(value: Any, name: str) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
        raise ExecutionContractError(f"{name} must be SHA-256")
    return value.lower()


def _refs(values: Any, name: str, *, minimum: int = 0,
          maximum: int = 128) -> tuple[str, ...]:
    if (type(values) is not tuple or not minimum <= len(values) <= maximum or
            len(set(values)) != len(values)):
        raise ExecutionContractError(f"{name} is outside bounds")
    for value in values:
        _text(value, name)
    return values


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
        default=lambda item: item.value if isinstance(item, StrEnum) else
        item.isoformat() if isinstance(item, datetime) else str(item),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ProcessState(StrEnum):
    PENDING = "PENDING"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    CHECKPOINTED = "CHECKPOINTED"
    STOPPING = "STOPPING"
    EXITED = "EXITED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"
    CLEANING = "CLEANING"
    CLOSED = "CLOSED"


PROCESS_TRANSITIONS: Mapping[ProcessState, frozenset[ProcessState]] = {
    ProcessState.PENDING: frozenset({ProcessState.STARTING, ProcessState.CANCELLED}),
    ProcessState.STARTING: frozenset({ProcessState.RUNNING, ProcessState.FAILED,
                                      ProcessState.CANCELLED, ProcessState.UNKNOWN}),
    ProcessState.RUNNING: frozenset({ProcessState.CHECKPOINTED, ProcessState.STOPPING,
                                     ProcessState.EXITED, ProcessState.FAILED,
                                     ProcessState.CANCELLED, ProcessState.UNKNOWN}),
    ProcessState.CHECKPOINTED: frozenset({ProcessState.RUNNING, ProcessState.STOPPING,
                                         ProcessState.EXITED, ProcessState.FAILED,
                                         ProcessState.CANCELLED, ProcessState.UNKNOWN}),
    ProcessState.STOPPING: frozenset({ProcessState.CANCELLED, ProcessState.EXITED,
                                      ProcessState.FAILED, ProcessState.UNKNOWN}),
    ProcessState.EXITED: frozenset({ProcessState.CLEANING}),
    ProcessState.FAILED: frozenset({ProcessState.CLEANING}),
    ProcessState.CANCELLED: frozenset({ProcessState.CLEANING}),
    ProcessState.UNKNOWN: frozenset({ProcessState.CLEANING}),
    ProcessState.CLEANING: frozenset({ProcessState.CLOSED, ProcessState.UNKNOWN}),
    ProcessState.CLOSED: frozenset(),
}


class ProviderRetryClass(StrEnum):
    NEVER = "NEVER"
    SAFE_BEFORE_DISPATCH = "SAFE_BEFORE_DISPATCH"
    AFTER_CONDITION = "AFTER_CONDITION"
    RECONCILIATION_ONLY = "RECONCILIATION_ONLY"


class ProviderReadiness(StrEnum):
    READY = "READY"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"


class DataEgressClass(StrEnum):
    NONE = "NONE"
    METADATA = "METADATA"
    CONTENT = "CONTENT"
    DECLARED_FIELDS = "DECLARED_FIELDS"


class HelperHandoffOutcome(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


class SecretAuthorizationDecision(StrEnum):
    AUTHORIZED = "AUTHORIZED"
    DENIED = "DENIED"


@dataclass(frozen=True, slots=True)
class ProcessLease:
    process_lease_ref: str
    deployment_id: str
    owner_scope: str
    holder_ref: str
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    expires_at: datetime

    def __post_init__(self) -> None:
        for name in ("process_lease_ref", "deployment_id", "owner_scope", "holder_ref"):
            _text(getattr(self, name), name)
        for name in ("activation_epoch", "lease_epoch", "fencing_token"):
            _integer(getattr(self, name), name, 1)
        _time(self.expires_at, "expires_at")

    def current(self, now: datetime) -> bool:
        return _time(now, "now") < _time(self.expires_at, "expires_at")


@dataclass(frozen=True, slots=True)
class ProcessCleanupEvidence:
    process_handle_id: str
    process_tree_receipt_ref: str
    stdout_cleanup_ref: str
    stderr_cleanup_ref: str
    checkpoint_cleanup_ref: str
    lease_epoch: int
    fencing_token: int
    observed_at: datetime

    def __post_init__(self) -> None:
        for name in ("process_handle_id", "process_tree_receipt_ref",
                     "stdout_cleanup_ref", "stderr_cleanup_ref",
                     "checkpoint_cleanup_ref"):
            _text(getattr(self, name), name)
        _integer(self.lease_epoch, "lease_epoch", 1)
        _integer(self.fencing_token, "fencing_token", 1)
        _time(self.observed_at, "observed_at")


@dataclass(frozen=True, slots=True)
class ProcessHandle:
    process_handle_id: str
    deployment_id: str
    owner_scope: str
    process_lease_ref: str
    process_identity_hash: str
    argv: tuple[str, ...]
    argv_hash: str
    cwd_ref: str
    environment_refs: tuple[str, ...]
    environment_ref_set_hash: str
    shell_interpolation: bool
    shell_authority_ref: str | None
    stdin_mode: str
    stdout_artifact_ref: str | None
    stderr_artifact_ref: str | None
    timeout_ms: int
    process_tree_policy: str
    checkpoint_policy: str
    cleanup_policy: str
    state: ProcessState
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    cancellation_epoch: int
    checkpoint_ref: str | None
    cleanup_evidence: ProcessCleanupEvidence | None
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        for name in ("process_handle_id", "deployment_id", "owner_scope",
                     "process_lease_ref", "cwd_ref"):
            _text(getattr(self, name), name)
        for name in ("process_identity_hash", "argv_hash", "environment_ref_set_hash"):
            _hash(getattr(self, name), name)
        # argv contains values, not opaque references: repeated flags/values and
        # empty arguments are meaningful to native programs and must survive.
        if (type(self.argv) is not tuple or not 1 <= len(self.argv) <= 128 or
                any(type(value) is not str or len(value) > 32767 for value in self.argv) or
                not self.argv[0] or sum(len(value) + 1 for value in self.argv) > 131072):
            raise ExecutionContractError("argv is outside bounds")
        if canonical_hash(self.argv) != self.argv_hash:
            raise ExecutionContractError("argv declaration changed")
        _refs(self.environment_refs, "environment_refs", maximum=64)
        if canonical_hash(self.environment_refs) != self.environment_ref_set_hash:
            raise ExecutionContractError("environment references changed")
        if type(self.shell_interpolation) is not bool:
            raise ExecutionContractError("shell_interpolation must be boolean")
        if self.shell_interpolation:
            _text(self.shell_authority_ref, "shell_authority_ref")
        elif self.shell_authority_ref is not None:
            raise ExecutionContractError("shell authority without declared shell mode")
        if self.stdin_mode not in {"NONE", "ARTIFACT_REF", "BOUNDED_BYTES_REF"}:
            raise ExecutionContractError("stdin_mode is not closed")
        for name in ("process_tree_policy", "checkpoint_policy", "cleanup_policy"):
            _text(getattr(self, name), name, 100)
        if self.process_tree_policy not in {"OWNED_TREE", "SINGLE_PROCESS"}:
            raise ExecutionContractError("process_tree_policy is not closed")
        if self.checkpoint_policy not in {"NONE", "OPTIONAL", "REQUIRED"}:
            raise ExecutionContractError("checkpoint_policy is not closed")
        if self.cleanup_policy not in {"ALWAYS", "ON_TERMINAL", "OWNER_DIRECTED"}:
            raise ExecutionContractError("cleanup_policy is not closed")
        for ref_name in ("stdout_artifact_ref", "stderr_artifact_ref", "checkpoint_ref"):
            value = getattr(self, ref_name)
            if value is not None:
                _text(value, ref_name)
        _integer(self.timeout_ms, "timeout_ms", 1, 86_400_000)
        if type(self.state) is not ProcessState:
            raise ExecutionContractError("process state is not closed")
        for name in ("activation_epoch", "lease_epoch", "fencing_token"):
            _integer(getattr(self, name), name, 1)
        _integer(self.cancellation_epoch, "cancellation_epoch")
        created, updated = _time(self.created_at, "created_at"), _time(self.updated_at, "updated_at")
        if updated < created:
            raise ExecutionContractError("process time regressed")
        if self.state is ProcessState.CHECKPOINTED and self.checkpoint_ref is None:
            raise ExecutionContractError("CHECKPOINTED requires checkpoint_ref")
        if self.state is ProcessState.CLOSED:
            if (type(self.cleanup_evidence) is not ProcessCleanupEvidence or
                    self.cleanup_evidence.process_handle_id != self.process_handle_id or
                    self.cleanup_evidence.lease_epoch != self.lease_epoch or
                    self.cleanup_evidence.fencing_token != self.fencing_token):
                raise ExecutionContractError("CLOSED requires exact process-tree and stream cleanup evidence")

    def assert_lease(self, lease: ProcessLease, now: datetime) -> None:
        if ((lease.deployment_id, lease.owner_scope, lease.process_lease_ref,
             lease.activation_epoch, lease.lease_epoch, lease.fencing_token) !=
                (self.deployment_id, self.owner_scope, self.process_lease_ref,
                 self.activation_epoch, self.lease_epoch, self.fencing_token) or
                not lease.current(now)):
            raise ExecutionContractError("process lease or fence is stale")

    def transition(self, target: ProcessState, *, lease: ProcessLease,
                   now: datetime, checkpoint_ref: str | None = None,
                   expected_checkpoint_ref: str | None = None,
                   cleanup_evidence: ProcessCleanupEvidence | None = None,
                   cancellation_epoch: int | None = None) -> "ProcessHandle":
        self.assert_lease(lease, now)
        if target not in PROCESS_TRANSITIONS[self.state]:
            raise ExecutionContractError("process transition is not declared")
        next_cancel = self.cancellation_epoch if cancellation_epoch is None else cancellation_epoch
        _integer(next_cancel, "cancellation_epoch")
        if next_cancel < self.cancellation_epoch:
            raise ExecutionContractError("cancellation epoch regressed")
        if target in {ProcessState.STOPPING, ProcessState.CANCELLED} and next_cancel <= self.cancellation_epoch:
            raise ExecutionContractError("cancellation requires a fresh epoch")
        next_checkpoint = self.checkpoint_ref
        if target is ProcessState.CHECKPOINTED:
            _text(checkpoint_ref, "checkpoint_ref")
            next_checkpoint = checkpoint_ref
        elif self.state is ProcessState.CHECKPOINTED and target is ProcessState.RUNNING:
            if expected_checkpoint_ref != self.checkpoint_ref:
                raise ExecutionContractError("restart checkpoint identity differs")
        elif checkpoint_ref is not None and checkpoint_ref != self.checkpoint_ref:
            raise ExecutionContractError("checkpoint substitution is forbidden")
        next_cleanup = self.cleanup_evidence if cleanup_evidence is None else cleanup_evidence
        if target is ProcessState.CLOSED and next_cleanup is None:
            raise ExecutionContractError("CLOSED requires cleanup evidence")
        return replace(self, state=target, checkpoint_ref=next_checkpoint,
                       cleanup_evidence=next_cleanup,
                       cancellation_epoch=next_cancel,
                       updated_at=_time(now, "now"))


@dataclass(frozen=True, slots=True)
class ProcessObservation:
    deployment_id: str
    owner_scope: str
    process_handle_id: str
    sequence: int
    observation_type: str
    state: ProcessState
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    cancellation_epoch: int
    receipt_ref: str | None
    evidence_ref: str | None
    exit_code: int | None
    occurred_at: datetime

    def __post_init__(self) -> None:
        for name in ("deployment_id", "owner_scope", "process_handle_id",
                     "observation_type"):
            _text(getattr(self, name), name)
        _integer(self.sequence, "sequence", 1)
        if type(self.state) is not ProcessState:
            raise ExecutionContractError("observation state is not closed")
        for name in ("activation_epoch", "lease_epoch", "fencing_token"):
            _integer(getattr(self, name), name, 1)
        _integer(self.cancellation_epoch, "cancellation_epoch")
        for name in ("receipt_ref", "evidence_ref"):
            value = getattr(self, name)
            if value is not None:
                _text(value, name)
        if self.exit_code is not None:
            _integer(self.exit_code, "exit_code", 0, 2**31 - 1)
        _time(self.occurred_at, "occurred_at")
        if self.state in {ProcessState.EXITED, ProcessState.FAILED,
                          ProcessState.CANCELLED, ProcessState.UNKNOWN,
                          ProcessState.CLOSED} and self.receipt_ref is None:
            raise ExecutionContractError("terminal process observation requires receipt")

    def binds(self, handle: ProcessHandle) -> bool:
        return (self.deployment_id, self.owner_scope, self.process_handle_id,
                self.activation_epoch, self.lease_epoch, self.fencing_token,
                self.cancellation_epoch, self.state) == (
                    handle.deployment_id, handle.owner_scope,
                    handle.process_handle_id, handle.activation_epoch,
                    handle.lease_epoch, handle.fencing_token,
                    handle.cancellation_epoch, handle.state)


@dataclass(frozen=True, slots=True)
class HelperExecutionCeiling:
    parent_task_id: str
    owner_scope: str
    workspace_scope: str
    contract_slice_ref: str
    context_refs: tuple[str, ...]
    capability_ids: frozenset[str]
    permissions: frozenset[str]
    effect_classes: frozenset[str]
    snapshot_hash: str
    budget_grant_ref: str
    deadline: datetime

    def __post_init__(self) -> None:
        for name in ("parent_task_id", "owner_scope", "workspace_scope",
                     "contract_slice_ref", "budget_grant_ref"):
            _text(getattr(self, name), name)
        _refs(self.context_refs, "context_refs", maximum=64)
        for name in ("capability_ids", "permissions", "effect_classes"):
            values = getattr(self, name)
            if type(values) is not frozenset or len(values) > 128:
                raise ExecutionContractError(f"{name} is outside bounds")
            for value in values:
                _text(value, name)
        _hash(self.snapshot_hash, "snapshot_hash")
        _time(self.deadline, "deadline")

    def contains(self, child: "HelperExecutionCeiling") -> bool:
        return (type(child) is HelperExecutionCeiling and
                child.parent_task_id == self.parent_task_id and
                child.owner_scope == self.owner_scope and
                child.workspace_scope == self.workspace_scope and
                child.contract_slice_ref == self.contract_slice_ref and
                set(child.context_refs).issubset(self.context_refs) and
                child.capability_ids <= self.capability_ids and
                child.permissions <= self.permissions and
                child.effect_classes <= self.effect_classes and
                child.snapshot_hash == self.snapshot_hash and
                child.deadline <= self.deadline)


@dataclass(frozen=True, slots=True)
class HelperCapabilityBinding:
    binding_id: str
    helper_id: str
    assignment_ref: str
    parent_view_fingerprint: str
    child_view_fingerprint: str
    parent_ceiling: HelperExecutionCeiling
    child_ceiling: HelperExecutionCeiling
    created_at: datetime

    def __post_init__(self) -> None:
        for name in ("binding_id", "helper_id", "assignment_ref"):
            _text(getattr(self, name), name)
        for name in ("parent_view_fingerprint", "child_view_fingerprint"):
            _hash(getattr(self, name), name)
        if not self.parent_ceiling.contains(self.child_ceiling):
            raise ExecutionContractError("helper ceiling widened parent authority")
        _time(self.created_at, "created_at")


@dataclass(frozen=True, slots=True)
class HelperHandoffAdmission:
    handoff_ref: str
    binding_id: str
    helper_id: str
    assignment_ref: str
    parent_task_id: str
    owner_scope: str
    workspace_scope: str
    contract_slice_ref: str
    context_refs: tuple[str, ...]
    budget_grant_ref: str
    permissions: frozenset[str]
    effect_ceiling: frozenset[str]
    snapshot_hash: str
    invocation_refs: tuple[str, ...]
    result_refs: tuple[str, ...]
    artifact_result_set_refs: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    effect_outcomes: tuple[tuple[str, str], ...]
    limitations: tuple[str, ...]
    resource_usage: tuple[tuple[str, int], ...]
    outcome: HelperHandoffOutcome
    unresolved_unknown_refs: tuple[str, ...]
    admitted_at: datetime

    def __post_init__(self) -> None:
        for name in ("handoff_ref", "binding_id", "helper_id", "assignment_ref",
                     "parent_task_id", "owner_scope", "workspace_scope",
                     "contract_slice_ref", "budget_grant_ref"):
            _text(getattr(self, name), name)
        _refs(self.context_refs, "context_refs", maximum=64)
        _refs(self.invocation_refs, "invocation_refs", minimum=1, maximum=128)
        _refs(self.result_refs, "result_refs", minimum=1, maximum=128)
        _refs(self.artifact_result_set_refs, "artifact_result_set_refs", maximum=128)
        _refs(self.evidence_refs, "evidence_refs", minimum=1, maximum=128)
        _refs(self.limitations, "limitations", maximum=128)
        _refs(self.unresolved_unknown_refs, "unresolved_unknown_refs", maximum=128)
        for name in ("permissions", "effect_ceiling"):
            values = getattr(self, name)
            if type(values) is not frozenset or len(values) > 128:
                raise ExecutionContractError(f"{name} is outside bounds")
            for value in values:
                _text(value, name)
        _hash(self.snapshot_hash, "snapshot_hash")
        if type(self.effect_outcomes) is not tuple or len(self.effect_outcomes) > 128:
            raise ExecutionContractError("effect_outcomes is outside bounds")
        unknown_effects: set[str] = set()
        for effect_ref, outcome in self.effect_outcomes:
            _text(effect_ref, "effect_ref")
            if outcome not in {"APPLIED", "CONFIRMED_NOT_APPLIED", "UNKNOWN"}:
                raise ExecutionContractError("effect outcome is not closed")
            if outcome == "UNKNOWN":
                unknown_effects.add(effect_ref)
        if type(self.resource_usage) is not tuple or len(self.resource_usage) > 64:
            raise ExecutionContractError("resource_usage is outside bounds")
        for dimension, amount in self.resource_usage:
            _text(dimension, "resource dimension")
            _integer(amount, "resource amount")
        if type(self.outcome) is not HelperHandoffOutcome:
            raise ExecutionContractError("helper handoff outcome is not closed")
        unresolved = set(self.unresolved_unknown_refs)
        if self.outcome is HelperHandoffOutcome.UNKNOWN and not unresolved:
            raise ExecutionContractError("UNKNOWN handoff requires unresolved obligations")
        if self.outcome is not HelperHandoffOutcome.UNKNOWN and unresolved:
            raise ExecutionContractError("known handoff cannot carry unresolved UNKNOWN")
        if not unknown_effects.issubset(unresolved):
            raise ExecutionContractError("UNKNOWN effect is missing reconciliation obligation")
        _time(self.admitted_at, "admitted_at")

    def validates(self, binding: HelperCapabilityBinding) -> bool:
        ceiling = binding.child_ceiling
        return (
            self.binding_id == binding.binding_id and
            self.helper_id == binding.helper_id and
            self.assignment_ref == binding.assignment_ref and
            self.parent_task_id == ceiling.parent_task_id and
            self.owner_scope == ceiling.owner_scope and
            self.workspace_scope == ceiling.workspace_scope and
            self.contract_slice_ref == ceiling.contract_slice_ref and
            self.context_refs == ceiling.context_refs and
            self.budget_grant_ref == ceiling.budget_grant_ref and
            self.permissions == ceiling.permissions and
            self.effect_ceiling == ceiling.effect_classes and
            self.snapshot_hash == ceiling.snapshot_hash)


@dataclass(frozen=True, slots=True)
class ConfigurationSnapshotRef:
    configuration_snapshot_ref: str
    deployment_id: str
    owner_scope: str
    plugin_id: str
    plugin_version: str
    configuration_revision: int
    configuration_schema_hash: str
    configuration_hash: str
    configuration_fingerprint: str
    secret_reference_set_hash: str
    public_redacted_ref: str

    def __post_init__(self) -> None:
        for name in ("configuration_snapshot_ref", "deployment_id", "owner_scope",
                     "plugin_id", "plugin_version", "public_redacted_ref"):
            _text(getattr(self, name), name)
        _integer(self.configuration_revision, "configuration_revision", 1)
        for name in ("configuration_schema_hash", "configuration_hash",
                     "configuration_fingerprint", "secret_reference_set_hash"):
            _hash(getattr(self, name), name)


@dataclass(frozen=True, slots=True)
class SecretPurposeRequirement:
    requirement_ref: str
    purpose_id: str
    owner_scope: str
    provider_id: str
    allowed_operation: str
    data_egress_ceiling: DataEgressClass
    secret_reference_type: str

    def __post_init__(self) -> None:
        for name in ("requirement_ref", "purpose_id", "owner_scope", "provider_id",
                     "allowed_operation"):
            _text(getattr(self, name), name)
        if type(self.data_egress_ceiling) is not DataEgressClass:
            raise ExecutionContractError("secret egress ceiling is not closed")
        if self.secret_reference_type not in {"OS_KEYRING", "ENVIRONMENT_REFERENCE", "DPAPI_SECRET_REF"}:
            raise ExecutionContractError("secret reference type is not closed")


@dataclass(frozen=True, slots=True)
class ProviderBinding:
    provider_binding_ref: str
    deployment_id: str
    owner_scope: str
    endpoint_ref: str
    configuration: ConfigurationSnapshotRef
    secret_requirements: tuple[SecretPurposeRequirement, ...]
    provider_id: str
    provider_version: str
    negotiation_hash: str
    configuration_fingerprint: str
    data_egress: DataEgressClass
    timeout_ms: int
    retry_class: ProviderRetryClass
    readiness: ProviderReadiness
    readiness_revision: int
    readiness_schema_hash: str
    readiness_fresh_until: datetime
    degraded_modes: tuple[str, ...]
    cancellation_support: bool

    def __post_init__(self) -> None:
        for name in ("provider_binding_ref", "deployment_id", "owner_scope",
                     "endpoint_ref", "provider_id", "provider_version"):
            _text(getattr(self, name), name)
        if (self.configuration.deployment_id != self.deployment_id or
                self.configuration.owner_scope != self.owner_scope or
                self.configuration_fingerprint != self.configuration.configuration_fingerprint):
            raise ExecutionContractError("provider configuration binding differs")
        if (type(self.secret_requirements) is not tuple or
                len(self.secret_requirements) > 32 or
                len({item.requirement_ref for item in self.secret_requirements}) !=
                len(self.secret_requirements)):
            raise ExecutionContractError("secret requirements are outside bounds")
        for requirement in self.secret_requirements:
            if (type(requirement) is not SecretPurposeRequirement or
                    requirement.owner_scope != self.owner_scope or
                    requirement.provider_id != self.provider_id or
                    list(DataEgressClass).index(requirement.data_egress_ceiling) <
                    list(DataEgressClass).index(self.data_egress)):
                raise ExecutionContractError("secret purpose widens provider binding")
        _hash(self.negotiation_hash, "negotiation_hash")
        _hash(self.configuration_fingerprint, "configuration_fingerprint")
        _integer(self.timeout_ms, "timeout_ms", 1, 86_400_000)
        _integer(self.readiness_revision, "readiness_revision", 1)
        _hash(self.readiness_schema_hash, "readiness_schema_hash")
        _time(self.readiness_fresh_until, "readiness_fresh_until")
        if (type(self.data_egress) is not DataEgressClass or
                type(self.retry_class) is not ProviderRetryClass or
                type(self.readiness) is not ProviderReadiness or
                type(self.cancellation_support) is not bool):
            raise ExecutionContractError("provider policy has undeclared values")
        _refs(self.degraded_modes, "degraded_modes", maximum=32)
        if self.readiness is ProviderReadiness.DEGRADED and not self.degraded_modes:
            raise ExecutionContractError("DEGRADED provider requires declared modes")

    @property
    def fingerprint(self) -> str:
        return canonical_hash({
            "provider_binding_ref": self.provider_binding_ref,
            "deployment_id": self.deployment_id,
            "owner_scope": self.owner_scope,
            "endpoint_ref": self.endpoint_ref,
            "configuration_fingerprint": self.configuration_fingerprint,
            "secret_requirement_refs": tuple(item.requirement_ref for item in self.secret_requirements),
            "provider_id": self.provider_id,
            "provider_version": self.provider_version,
            "negotiation_hash": self.negotiation_hash,
            "data_egress": self.data_egress.value,
            "timeout_ms": self.timeout_ms,
            "retry_class": self.retry_class.value,
            "readiness": self.readiness.value,
            "readiness_revision": self.readiness_revision,
            "readiness_schema_hash": self.readiness_schema_hash,
            "readiness_fresh_until": self.readiness_fresh_until,
            "degraded_modes": self.degraded_modes,
            "cancellation_support": self.cancellation_support,
        })


@dataclass(frozen=True, slots=True)
class ProviderReadinessProjection:
    provider_binding_ref: str
    provider_binding_fingerprint: str
    readiness_revision: int
    readiness_schema_hash: str
    readiness: ProviderReadiness
    reasons: tuple[str, ...]
    checked_at: datetime
    fresh_until: datetime

    def __post_init__(self) -> None:
        _text(self.provider_binding_ref, "provider_binding_ref")
        _hash(self.provider_binding_fingerprint, "provider_binding_fingerprint")
        _integer(self.readiness_revision, "readiness_revision", 1)
        _hash(self.readiness_schema_hash, "readiness_schema_hash")
        if type(self.readiness) is not ProviderReadiness:
            raise ExecutionContractError("provider readiness is not closed")
        _refs(self.reasons, "readiness reasons", maximum=32)
        checked = _time(self.checked_at, "checked_at")
        fresh_until = _time(self.fresh_until, "fresh_until")
        if fresh_until <= checked:
            raise ExecutionContractError("provider readiness freshness window is invalid")
        if self.readiness is not ProviderReadiness.READY and not self.reasons:
            raise ExecutionContractError("non-ready provider requires reasons")

    def validates(self, binding: ProviderBinding, *, now: datetime) -> bool:
        current = _time(now, "now")
        return (self.provider_binding_ref == binding.provider_binding_ref and
                self.provider_binding_fingerprint == binding.fingerprint and
                self.readiness_revision == binding.readiness_revision and
                self.readiness_schema_hash == binding.readiness_schema_hash and
                self.readiness == binding.readiness and
                self.fresh_until == binding.readiness_fresh_until and
                self.checked_at <= current < self.fresh_until)


@dataclass(frozen=True, slots=True)
class SecretPurposeAuthorization:
    authority_ref: str
    requirement_ref: str
    purpose_id: str
    owner_scope: str
    provider_binding_ref: str
    provider_id: str
    provider_version: str
    configuration_snapshot_ref: str
    configuration_revision: int
    configuration_fingerprint: str
    allowed_operation: str
    data_egress_ceiling: DataEgressClass
    secret_reference_type: str
    secret_reference_ref: str | None
    decision: SecretAuthorizationDecision
    redacted_receipt_ref: str
    authorized_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        for name in ("authority_ref", "requirement_ref", "purpose_id", "owner_scope",
                     "provider_binding_ref", "provider_id", "provider_version",
                     "configuration_snapshot_ref", "allowed_operation",
                     "secret_reference_type", "redacted_receipt_ref"):
            _text(getattr(self, name), name)
        _integer(self.configuration_revision, "configuration_revision", 1)
        _hash(self.configuration_fingerprint, "configuration_fingerprint")
        if type(self.data_egress_ceiling) is not DataEgressClass:
            raise ExecutionContractError("secret authorization egress is not closed")
        if type(self.decision) is not SecretAuthorizationDecision:
            raise ExecutionContractError("secret authorization decision is not closed")
        if self.decision is SecretAuthorizationDecision.AUTHORIZED:
            _text(self.secret_reference_ref, "secret_reference_ref")
        elif self.secret_reference_ref is not None:
            raise ExecutionContractError("denied authorization exposes a secret reference")
        authorized = _time(self.authorized_at, "authorized_at")
        if _time(self.expires_at, "expires_at") <= authorized:
            raise ExecutionContractError("secret authorization expiry is invalid")

    def validates(self, requirement: SecretPurposeRequirement,
                  binding: ProviderBinding, *, now: datetime) -> bool:
        configuration = binding.configuration
        return (
            self.decision is SecretAuthorizationDecision.AUTHORIZED and
            _time(self.authorized_at, "authorized_at") <= _time(now, "now") <
            _time(self.expires_at, "expires_at") and
            self.requirement_ref == requirement.requirement_ref and
            self.purpose_id == requirement.purpose_id and
            self.owner_scope == requirement.owner_scope == binding.owner_scope and
            self.provider_binding_ref == binding.provider_binding_ref and
            self.provider_id == requirement.provider_id == binding.provider_id and
            self.provider_version == binding.provider_version and
            self.configuration_snapshot_ref == configuration.configuration_snapshot_ref and
            self.configuration_revision == configuration.configuration_revision and
            self.configuration_fingerprint == configuration.configuration_fingerprint and
            self.allowed_operation == requirement.allowed_operation and
            self.data_egress_ceiling is requirement.data_egress_ceiling and
            self.secret_reference_type == requirement.secret_reference_type)


CONDITIONAL_EXTENSIONS_ACTIVATED: tuple[str, ...] = ()
