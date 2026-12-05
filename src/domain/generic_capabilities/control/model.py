"""F4 budget, cancellation and completion contracts.

Values in this module are immutable owner bindings. They do not own a budget
ledger, cancellation repository, task state, effects, artifacts or completion.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
import re
from typing import Any, Mapping


class ControlContractError(ValueError):
    """A closed F4 contract was malformed, stale or widened."""


def _text(value: Any, name: str, maximum: int = 500) -> str:
    if type(value) is not str or not value or len(value) > maximum:
        raise ControlContractError(f"{name} is outside bounds")
    return value


def _integer(value: Any, name: str, minimum: int = 0,
             maximum: int = 2**63 - 1) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ControlContractError(f"{name} is outside bounds")
    return value


def _time(value: Any, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise ControlContractError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _hash(value: Any, name: str) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
        raise ControlContractError(f"{name} must be SHA-256")
    return value.lower()


def _refs(values: Any, name: str, maximum: int = 128) -> tuple[str, ...]:
    if (type(values) is not tuple or len(values) > maximum or
            len(values) != len(set(values))):
        raise ControlContractError(f"{name} is outside bounds")
    for value in values:
        _text(value, name)
    return values


def _pairs(values: Any, name: str, allowed: frozenset[str], *,
           require_positive: bool = False) -> tuple[tuple[str, int], ...]:
    if (type(values) is not tuple or len(values) > len(allowed) or
            tuple(sorted(values)) != values or
            len({item[0] for item in values if type(item) is tuple and len(item) == 2}) != len(values)):
        raise ControlContractError(f"{name} must be unique and canonically ordered")
    positive = False
    for item in values:
        if type(item) is not tuple or len(item) != 2 or item[0] not in allowed:
            raise ControlContractError(f"{name} contains an undeclared dimension")
        _integer(item[1], f"{name}.{item[0]}")
        positive = positive or item[1] > 0
    if require_positive and not positive:
        raise ControlContractError(f"{name} requires positive charged work")
    return values


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
        default=lambda item: item.value if isinstance(item, StrEnum) else
        item.isoformat() if isinstance(item, datetime) else str(item),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


USAGE_DIMENSIONS = frozenset({
    "validation", "invocation", "retry", "background_process",
    "provider_job", "helper", "input_bytes", "output_bytes", "tokens",
    "accelerator_ms", "artifact_retention_bytes_seconds",
})
WORKLOAD_CLASSES = frozenset({
    "validation", "invocation", "retry", "background_process",
    "provider_job", "helper",
})


@dataclass(frozen=True, slots=True)
class LogicalModelInputUsage:
    """Known input admitted into an already owned Runtime model call.

    This is a subdimension, not a new invocation or a network byte claim.
    CMP-08 additionally verifies its original Runtime binding at reservation.
    """
    usage_id: str
    task_id: str
    owner_scope: str
    operation_ref: str
    workload_class: str
    charged_units: tuple[tuple[str, int], ...]
    observed_at: datetime

    def __post_init__(self) -> None:
        for name in ('usage_id', 'task_id', 'owner_scope', 'operation_ref'):
            _text(getattr(self, name), name)
        if self.workload_class != 'model_input':
            raise ControlContractError('logical model input workload is closed')
        _pairs(self.charged_units, 'charged_units', frozenset({'input_bytes'}), require_positive=True)
        if len(self.charged_units) != 1:
            raise ControlContractError('logical model input requires exact input bytes')
        _time(self.observed_at, 'observed_at')

    @property
    def fingerprint(self) -> str:
        return canonical_hash(self)


@dataclass(frozen=True, slots=True)
class ResourceUsageDelta:
    usage_id: str
    task_id: str
    owner_scope: str
    operation_ref: str
    workload_class: str
    charged_units: tuple[tuple[str, int], ...]
    observed_at: datetime

    def __post_init__(self) -> None:
        for name in ("usage_id", "task_id", "owner_scope", "operation_ref"):
            _text(getattr(self, name), name)
        if self.workload_class not in WORKLOAD_CLASSES:
            raise ControlContractError("workload_class is not closed")
        _pairs(self.charged_units, "charged_units", USAGE_DIMENSIONS,
               require_positive=True)
        if dict(self.charged_units).get(self.workload_class, 0) < 1:
            raise ControlContractError("workload class base charge is required")
        _time(self.observed_at, "observed_at")

    @property
    def fingerprint(self) -> str:
        return canonical_hash(self)


@dataclass(frozen=True, slots=True)
class CancellationWatermark:
    task_id: str
    task_revision: int
    goal_revision: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    cancellation_watermark: int

    def __post_init__(self) -> None:
        _text(self.task_id, "task_id")
        # The original Runtime represents a task without a persistent Goal by
        # goal_revision=0. Preserve that identity rather than inventing a Goal.
        _integer(self.goal_revision, "goal_revision")
        for name in ("task_revision", "activation_epoch",
                     "lease_epoch", "fencing_token"):
            _integer(getattr(self, name), name, 1)
        _integer(self.cancellation_watermark, "cancellation_watermark")

    def assert_exact(self, current: "CancellationWatermark") -> None:
        if type(current) is not CancellationWatermark or self != current:
            raise ControlContractError("stale task/goal/activation/lease/fence/watermark")

    def next_cancellation(self, value: int) -> "CancellationWatermark":
        _integer(value, "cancellation_watermark")
        if value <= self.cancellation_watermark:
            raise ControlContractError("cancellation watermark must increase")
        return replace(self, cancellation_watermark=value)


@dataclass(frozen=True, slots=True)
class CumulativeBudgetBinding:
    budget_binding_ref: str
    budget_revision: int
    owner_scope: str
    fence: CancellationWatermark
    quota_units: tuple[tuple[str, int], ...]
    consumed_units: tuple[tuple[str, int], ...]
    deadline: datetime
    concurrency_limit: int
    active_concurrency: int
    lease_expires_at: datetime
    revoked: bool
    unlimited_dimensions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("budget_binding_ref", "owner_scope"):
            _text(getattr(self, name), name)
        _integer(self.budget_revision, "budget_revision", 1)
        if type(self.fence) is not CancellationWatermark:
            raise ControlContractError("budget fence is not closed")
        if self.owner_scope == "":
            raise ControlContractError("owner_scope is empty")
        quotas = dict(_pairs(self.quota_units, "quota_units", USAGE_DIMENSIONS))
        consumed = dict(_pairs(self.consumed_units, "consumed_units", USAGE_DIMENSIONS))
        if (type(self.unlimited_dimensions) is not tuple
                or len(set(self.unlimited_dimensions)) != len(self.unlimited_dimensions)
                or any(key not in USAGE_DIMENSIONS or key in quotas for key in self.unlimited_dimensions)):
            raise ControlContractError('unlimited dimensions must be explicit and disjoint from quotas')
        if any(key not in self.unlimited_dimensions and value > quotas.get(key, 0)
               for key, value in consumed.items()) and self.revoked is not True:
            raise ControlContractError("consumed budget exceeds quota")
        deadline = _time(self.deadline, "deadline")
        lease = _time(self.lease_expires_at, "lease_expires_at")
        if lease > deadline:
            raise ControlContractError("budget lease exceeds deadline")
        _integer(self.concurrency_limit, "concurrency_limit", 1)
        _integer(self.active_concurrency, "active_concurrency")
        if self.active_concurrency > self.concurrency_limit and self.revoked is not True:
            raise ControlContractError("active concurrency exceeds limit")
        if type(self.revoked) is not bool:
            raise ControlContractError("revoked must be boolean")

    def assert_dispatchable(self, *, current: CancellationWatermark,
                            now: datetime, delta: ResourceUsageDelta) -> None:
        self.fence.assert_exact(current)
        if delta.task_id != self.fence.task_id or delta.owner_scope != self.owner_scope:
            raise ControlContractError("usage is outside budget owner scope")
        owner_now = _time(now, "now")
        if self.revoked or owner_now >= _time(self.deadline, "deadline") or owner_now >= _time(self.lease_expires_at, "lease_expires_at"):
            raise ControlContractError("budget is revoked or expired")
        if self.active_concurrency >= self.concurrency_limit:
            raise ControlContractError("budget concurrency is exhausted")
        quota, consumed = dict(self.quota_units), dict(self.consumed_units)
        for key, value in delta.charged_units:
            if key not in self.unlimited_dimensions and consumed.get(key, 0) + value > quota.get(key, 0):
                raise ControlContractError(f"budget quota exhausted for {key}")


@dataclass(frozen=True, slots=True)
class NestedReservationBinding:
    reservation_ref: str
    parent_budget_binding_ref: str
    child_budget_binding_ref: str
    parent_task_id: str
    child_work_ref: str
    workload_class: str
    reserved_units: tuple[tuple[str, int], ...]
    created_at: datetime

    def __post_init__(self) -> None:
        for name in ("reservation_ref", "parent_budget_binding_ref",
                     "child_budget_binding_ref", "parent_task_id",
                     "child_work_ref"):
            _text(getattr(self, name), name)
        if self.workload_class not in WORKLOAD_CLASSES:
            raise ControlContractError("nested workload_class is not closed")
        _pairs(self.reserved_units, "reserved_units", USAGE_DIMENSIONS,
               require_positive=True)
        if dict(self.reserved_units).get(self.workload_class, 0) < 1:
            raise ControlContractError("nested workload base charge is required")
        _time(self.created_at, "created_at")

    def assert_within(self, parent: CumulativeBudgetBinding) -> None:
        if (self.parent_budget_binding_ref != parent.budget_binding_ref or
                self.parent_task_id != parent.fence.task_id):
            raise ControlContractError("nested reservation parent differs")
        quota, consumed = dict(parent.quota_units), dict(parent.consumed_units)
        for key, value in self.reserved_units:
            if key not in parent.unlimited_dimensions and value > quota.get(key, 0) - consumed.get(key, 0):
                raise ControlContractError("nested reservation widened parent")


class CancelScopeState(StrEnum):
    REQUESTED = "REQUESTED"
    PROPAGATING = "PROPAGATING"
    PARTIALLY_ACKNOWLEDGED = "PARTIALLY_ACKNOWLEDGED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    UNKNOWN_RECONCILIATION_REQUIRED = "UNKNOWN_RECONCILIATION_REQUIRED"
    CLOSED = "CLOSED"


CANCEL_SCOPE_TRANSITIONS: Mapping[CancelScopeState, frozenset[CancelScopeState]] = {
    CancelScopeState.REQUESTED: frozenset({CancelScopeState.PROPAGATING}),
    CancelScopeState.PROPAGATING: frozenset({
        CancelScopeState.PARTIALLY_ACKNOWLEDGED,
        CancelScopeState.ACKNOWLEDGED,
        CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED,
    }),
    CancelScopeState.PARTIALLY_ACKNOWLEDGED: frozenset({
        CancelScopeState.ACKNOWLEDGED,
        CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED,
    }),
    CancelScopeState.ACKNOWLEDGED: frozenset({CancelScopeState.CLOSED}),
    CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED: frozenset({CancelScopeState.CLOSED}),
    CancelScopeState.CLOSED: frozenset(),
}


class CancelAcknowledgementOutcome(StrEnum):
    ACKNOWLEDGED = "ACKNOWLEDGED"
    CONFIRMED_NOT_APPLIED = "CONFIRMED_NOT_APPLIED"
    APPLIED = "APPLIED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class CancelScope:
    cancel_scope_id: str
    owner_scope: str
    cause: str
    fence: CancellationWatermark
    targets: tuple[tuple[str, str], ...]
    state: CancelScopeState
    revision: int
    requested_at: datetime
    reconciliation_ref: str | None = None

    def __post_init__(self) -> None:
        for name in ("cancel_scope_id", "owner_scope", "cause"):
            _text(getattr(self, name), name)
        if self.cause not in {
            "TASK_CANCEL", "TASK_PAUSE", "MAILBOX_REPLACE", "MAILBOX_STEER",
            "BUDGET_REVOCATION", "AUTHORITY_REVOCATION",
        }:
            raise ControlContractError("cancellation cause is not closed")
        if type(self.fence) is not CancellationWatermark:
            raise ControlContractError("cancel scope fence is not closed")
        if (type(self.targets) is not tuple or not self.targets or
                len(self.targets) > 128 or tuple(sorted(self.targets)) != self.targets or
                len(set(self.targets)) != len(self.targets)):
            raise ControlContractError("cancellation targets are outside bounds")
        for owner_kind, target_ref in self.targets:
            if owner_kind not in {"MAILBOX", "MODEL", "CAPABILITY", "HELPER", "PROCESS", "PROVIDER"}:
                raise ControlContractError("cancellation target owner is undeclared")
            _text(target_ref, "target_ref")
        if type(self.state) is not CancelScopeState:
            raise ControlContractError("cancel scope state is not closed")
        _integer(self.revision, "revision", 1)
        _time(self.requested_at, "requested_at")
        if self.reconciliation_ref is not None:
            _text(self.reconciliation_ref, "reconciliation_ref")
        if (self.state is CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED and
                self.reconciliation_ref is None):
            raise ControlContractError("UNKNOWN cancellation requires reconciliation")

    def transition(self, target: CancelScopeState, *, expected_revision: int,
                   reconciliation_ref: str | None = None) -> "CancelScope":
        if expected_revision != self.revision:
            raise ControlContractError("cancel scope revision is stale")
        if target not in CANCEL_SCOPE_TRANSITIONS[self.state]:
            raise ControlContractError("cancel scope transition is undeclared")
        next_ref = reconciliation_ref or self.reconciliation_ref
        if (target is CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED or
                (self.state is CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED and
                 target is CancelScopeState.CLOSED)) and next_ref is None:
            raise ControlContractError("reconciliation obligation is not durable")
        return replace(self, state=target, revision=self.revision + 1,
                       reconciliation_ref=next_ref)


@dataclass(frozen=True, slots=True)
class CancelRequest:
    request_id: str
    cancel_scope_id: str
    idempotency_key: str
    expected_invocation_revision: int
    reason_code: str
    fence: CancellationWatermark
    requested_at: datetime

    def __post_init__(self) -> None:
        for name in ("request_id", "cancel_scope_id", "idempotency_key",
                     "reason_code"):
            _text(getattr(self, name), name, 200)
        _integer(self.expected_invocation_revision,
                 "expected_invocation_revision")
        if type(self.fence) is not CancellationWatermark:
            raise ControlContractError("cancel request fence is not closed")
        _time(self.requested_at, "requested_at")


@dataclass(frozen=True, slots=True)
class CancelAcknowledgement:
    cancel_scope_id: str
    target_owner: str
    target_ref: str
    outcome: CancelAcknowledgementOutcome
    receipt_ref: str
    fence: CancellationWatermark
    observed_at: datetime

    def __post_init__(self) -> None:
        for name in ("cancel_scope_id", "target_owner", "target_ref", "receipt_ref"):
            _text(getattr(self, name), name)
        if type(self.outcome) is not CancelAcknowledgementOutcome:
            raise ControlContractError("cancellation outcome is not closed")
        if type(self.fence) is not CancellationWatermark:
            raise ControlContractError("acknowledgement fence is not closed")
        _time(self.observed_at, "observed_at")

    def assert_binds(self, scope: CancelScope) -> None:
        if ((self.target_owner, self.target_ref) not in scope.targets or
                self.cancel_scope_id != scope.cancel_scope_id):
            raise ControlContractError("cancellation acknowledgement target differs")
        scope.fence.assert_exact(self.fence)


@dataclass(frozen=True, slots=True)
class CapabilityCompletionEvidenceMap:
    task_id: str
    owner_scope: str
    fence: CancellationWatermark
    evidence_refs: tuple[str, ...]
    known_effect_receipt_refs: tuple[str, ...]
    unknown_effect_refs: tuple[str, ...]
    closed_resource_refs: tuple[str, ...]
    open_resource_refs: tuple[str, ...]
    validated_output_refs: tuple[str, ...]
    invalid_output_refs: tuple[str, ...]
    tool_success_refs: tuple[str, ...]
    completion_proof_ref: str | None
    completion_proof_hash: str | None
    proof_binding_hash: str | None

    def __post_init__(self) -> None:
        for name in ("task_id", "owner_scope"):
            _text(getattr(self, name), name)
        if type(self.fence) is not CancellationWatermark or self.fence.task_id != self.task_id:
            raise ControlContractError("completion fence differs from task")
        for name in ("evidence_refs", "known_effect_receipt_refs",
                     "unknown_effect_refs", "closed_resource_refs",
                     "open_resource_refs", "validated_output_refs",
                     "invalid_output_refs", "tool_success_refs"):
            _refs(getattr(self, name), name)
        proof_values = (self.completion_proof_ref, self.completion_proof_hash,
                        self.proof_binding_hash)
        if any(value is None for value in proof_values) != all(value is None for value in proof_values):
            raise ControlContractError("completion proof fields must be all present or absent")
        if self.completion_proof_ref is not None:
            _text(self.completion_proof_ref, "completion_proof_ref")
            _hash(self.completion_proof_hash, "completion_proof_hash")
            _hash(self.proof_binding_hash, "proof_binding_hash")

    @property
    def binding_hash(self) -> str:
        return canonical_hash({
            "task_id": self.task_id, "owner_scope": self.owner_scope,
            "fence": self.fence, "evidence_refs": self.evidence_refs,
            "known_effect_receipt_refs": self.known_effect_receipt_refs,
            "unknown_effect_refs": self.unknown_effect_refs,
            "closed_resource_refs": self.closed_resource_refs,
            "open_resource_refs": self.open_resource_refs,
            "validated_output_refs": self.validated_output_refs,
            "invalid_output_refs": self.invalid_output_refs,
        })


class CompletionAdmissionState(StrEnum):
    COLLECTING = "COLLECTING"
    EVALUATING = "EVALUATING"
    INCOMPLETE = "INCOMPLETE"
    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
    PROOF_READY = "PROOF_READY"
    SUPERSEDED = "SUPERSEDED"


@dataclass(frozen=True, slots=True)
class CompletionAdmissionDecision:
    task_id: str
    state: CompletionAdmissionState
    admitted: bool
    reason_codes: tuple[str, ...]
    fence: CancellationWatermark
    evidence_binding_hash: str
    completion_proof_ref: str | None
    evaluated_at: datetime

    def __post_init__(self) -> None:
        _text(self.task_id, "task_id")
        if type(self.state) is not CompletionAdmissionState:
            raise ControlContractError("completion state is not closed")
        if type(self.admitted) is not bool:
            raise ControlContractError("admitted must be boolean")
        _refs(self.reason_codes, "reason_codes", maximum=32)
        if type(self.fence) is not CancellationWatermark:
            raise ControlContractError("completion decision fence is not closed")
        _hash(self.evidence_binding_hash, "evidence_binding_hash")
        if self.completion_proof_ref is not None:
            _text(self.completion_proof_ref, "completion_proof_ref")
        _time(self.evaluated_at, "evaluated_at")
        if self.admitted != (self.state is CompletionAdmissionState.PROOF_READY):
            raise ControlContractError("only PROOF_READY may be admitted")
        if self.admitted and (self.reason_codes or self.completion_proof_ref is None):
            raise ControlContractError("admitted completion must have only a proof")
        if not self.admitted and not self.reason_codes:
            raise ControlContractError("rejected completion requires reasons")


CONDITIONAL_EXTENSIONS_ACTIVATED: tuple[str, ...] = ()
