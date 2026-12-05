"""Closed durable operation, event, continuation and raw-fact values for CMP-02."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping

from .errors import PermissionDenied, ReceiptConflict, StateConflict, ValidationError, VersionConflict


def exact_string(value: object, name: str, maximum: int = 200, *, allow_empty: bool = False) -> str:
    if type(value) is not str or len(value) > maximum or (not allow_empty and not value):
        raise ValidationError(f"{name} is not an exact bounded string")
    return value


def exact_int(value: object, name: str, minimum: int = 0, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValidationError(f"{name} is outside its integer bounds")
    return value


def exact_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ValidationError(f"{name} is not boolean")
    return value


def exact_time(value: object, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError(f"{name} must be timezone-aware")
    return value


def exact_hash(value: object, name: str) -> str:
    if type(value) is not str or len(value) != 64:
        raise ValidationError(f"{name} must be a SHA-256 hex digest")
    try:
        int(value, 16)
    except ValueError as exc:
        raise ValidationError(f"{name} must be a SHA-256 hex digest") from exc
    return value.lower()


def _json_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, OwnerScope):
        return value.value
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    return value


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(_json_value(value), ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class OwnerScope:
    value: str

    def __post_init__(self) -> None:
        exact_string(self.value, "owner_scope", 500)
        if self.value.startswith("/") or self.value.endswith("/") or "//" in self.value:
            raise ValidationError("owner_scope must be canonical")


@dataclass(frozen=True, slots=True)
class OperationPrincipal:
    principal_id: str
    deployment_id: str
    owner_scope: OwnerScope
    permissions: frozenset[str]
    domains: frozenset[str]

    def __post_init__(self) -> None:
        exact_string(self.principal_id, "principal_id")
        exact_string(self.deployment_id, "deployment_id", 64)
        if type(self.owner_scope) is not OwnerScope or type(self.permissions) is not frozenset or type(self.domains) is not frozenset:
            raise ValidationError("principal fields are not closed")
        for value in self.permissions:
            exact_string(value, "permission", 100)
        for value in self.domains:
            exact_string(value, "domain_id", 80)

    def require(self, *, deployment_id: str, owner_scope: OwnerScope,
                permission: str, domain_id: str) -> None:
        if (deployment_id != self.deployment_id or owner_scope != self.owner_scope
                or permission not in self.permissions or domain_id not in self.domains):
            raise PermissionDenied("operation principal is outside deployment, owner, permission, or domain")


class OperationState(str, Enum):
    ACCEPTED = "accepted"
    RUNNING = "running"
    WAITING = "waiting"
    PARTIAL = "partial"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"
    UNKNOWN = "unknown"


TERMINAL_STATES = frozenset({OperationState.COMPLETED, OperationState.FAILED,
                             OperationState.CANCELED, OperationState.UNKNOWN})


class ProducerKind(str, Enum):
    MODEL = "model"
    HELPER = "helper"
    TOOL = "tool"
    OPERATION = "operation"


class EvidenceKind(str, Enum):
    PROVIDER = "provider"
    CONTROL = "control"
    RESTART_RECOVERY = "restart_recovery"


class EffectOutcome(str, Enum):
    APPLIED = "applied"
    CONFIRMED_NOT_APPLIED = "confirmed_not_applied"
    UNKNOWN = "unknown"


class InterruptKind(str, Enum):
    SUPPLEMENT = "supplement"
    CHANGE_GOAL = "change_goal"
    STOP = "stop"
    ABORT = "abort"
    CONTINUE = "continue"


class EventScope(str, Enum):
    OPERATION = "operation"
    TOOL = "tool"
    DOMAIN = "domain"


@dataclass(frozen=True, slots=True)
class ForkBranch:
    operation_id: str
    request_id: str
    idempotency_key: str
    branch_id: str
    operation_kind: str
    producer_kind: ProducerKind
    producer_id: str
    action: str
    request_hash: str

    def __post_init__(self) -> None:
        for name, maximum in (("operation_id", 200), ("request_id", 128),
                              ("idempotency_key", 200), ("branch_id", 200),
                              ("operation_kind", 80), ("producer_id", 200), ("action", 200)):
            exact_string(getattr(self, name), name, maximum)
        if len(self.idempotency_key) < 8 or type(self.producer_kind) is not ProducerKind:
            raise ValidationError("fork branch producer or idempotency identity is invalid")
        exact_hash(self.request_hash, "request_hash")


@dataclass(frozen=True, slots=True)
class OperationGuard:
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int

    def __post_init__(self) -> None:
        exact_int(self.version, "version")
        exact_int(self.activation_epoch, "activation_epoch")
        exact_int(self.lease_epoch, "lease_epoch")
        exact_int(self.fencing_token, "fencing_token")


@dataclass(frozen=True, slots=True)
class OperationReceipt:
    receipt_id: str
    evidence_kind: EvidenceKind
    producer_kind: ProducerKind
    producer_id: str
    action: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    operation_id: str
    request_id: str
    correlation_id: str
    request_hash: str
    attempt: int
    effect_version: int
    effect_event_sequence: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    lease_holder: str | None
    outcome: EffectOutcome
    response_hash: str
    recorded_at: datetime

    def __post_init__(self) -> None:
        for name, maximum in (("receipt_id", 200), ("producer_id", 200), ("action", 200),
                              ("deployment_id", 64), ("domain_id", 80), ("operation_id", 200),
                              ("request_id", 128), ("correlation_id", 200)):
            exact_string(getattr(self, name), name, maximum)
        if (type(self.evidence_kind) is not EvidenceKind or type(self.producer_kind) is not ProducerKind
                or type(self.owner_scope) is not OwnerScope or type(self.outcome) is not EffectOutcome):
            raise ValidationError("receipt contains an open enum or owner value")
        exact_hash(self.request_hash, "request_hash")
        exact_hash(self.response_hash, "response_hash")
        if self.lease_holder is not None:
            exact_string(self.lease_holder, "lease_holder")
        for name, minimum in (("attempt", 0), ("effect_version", 0), ("effect_event_sequence", 0),
                              ("activation_epoch", 0), ("lease_epoch", 0), ("fencing_token", 0)):
            exact_int(getattr(self, name), name, minimum)
        if (self.evidence_kind is EvidenceKind.PROVIDER
                and (self.attempt < 1 or self.effect_event_sequence < 1
                     or self.activation_epoch < 1 or self.lease_epoch < 1
                     or self.fencing_token < 1 or self.lease_holder is None)):
            raise ValidationError("provider receipt lacks the complete active attempt identity")
        exact_time(self.recorded_at, "recorded_at")

    def matches(self, operation: "OperationAggregate") -> bool:
        return type(operation) is OperationAggregate and (
            self.producer_kind, self.producer_id, self.action,
            self.deployment_id, self.owner_scope, self.domain_id,
            self.operation_id, self.request_id, self.correlation_id,
            self.request_hash, self.attempt, self.effect_version,
            self.effect_event_sequence, self.activation_epoch,
            self.lease_epoch, self.fencing_token, self.lease_holder) == (
            operation.producer_kind, operation.producer_id, operation.action,
            operation.deployment_id, operation.owner_scope, operation.domain_id,
            operation.operation_id, operation.request_id, operation.correlation_id,
            operation.request_hash, operation.attempt, operation.effect_version,
            operation.effect_event_sequence, operation.activation_epoch,
            operation.lease_epoch, operation.fencing_token, operation.lease_holder)

    @property
    def fingerprint(self) -> str:
        return canonical_hash({
            "receipt_id": self.receipt_id, "evidence_kind": self.evidence_kind.value,
            "producer_kind": self.producer_kind.value, "producer_id": self.producer_id,
            "action": self.action, "deployment_id": self.deployment_id,
            "owner_scope": self.owner_scope.value, "domain_id": self.domain_id,
            "operation_id": self.operation_id, "request_id": self.request_id,
            "correlation_id": self.correlation_id, "request_hash": self.request_hash,
            "attempt": self.attempt, "effect_version": self.effect_version,
            "effect_event_sequence": self.effect_event_sequence,
            "activation_epoch": self.activation_epoch, "lease_epoch": self.lease_epoch,
            "fencing_token": self.fencing_token, "lease_holder": self.lease_holder,
            "outcome": self.outcome.value, "response_hash": self.response_hash,
            "recorded_at": self.recorded_at,
        })


_TRANSITIONS = {
    OperationState.ACCEPTED: frozenset({OperationState.RUNNING, OperationState.CANCELED}),
    OperationState.RUNNING: frozenset({OperationState.WAITING, OperationState.PARTIAL,
                                       OperationState.COMPLETED, OperationState.FAILED,
                                       OperationState.CANCELED, OperationState.UNKNOWN}),
    OperationState.WAITING: frozenset({OperationState.RUNNING, OperationState.CANCELED,
                                       OperationState.UNKNOWN}),
    OperationState.PARTIAL: frozenset({OperationState.RUNNING, OperationState.COMPLETED,
                                       OperationState.FAILED, OperationState.CANCELED,
                                       OperationState.UNKNOWN}),
    OperationState.UNKNOWN: frozenset({OperationState.COMPLETED, OperationState.FAILED,
                                       OperationState.CANCELED, OperationState.UNKNOWN}),
}


@dataclass(frozen=True, slots=True)
class OperationAggregate:
    operation_id: str
    request_id: str
    idempotency_key: str
    operation_kind: str
    producer_kind: ProducerKind
    producer_id: str
    action: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    correlation_id: str
    request_hash: str
    root_operation_id: str
    parent_operation_id: str | None
    branch_id: str | None
    state: OperationState
    version: int
    event_sequence: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    attempt: int
    effect_version: int
    effect_event_sequence: int
    lease_holder: str | None
    lease_expires_at: datetime | None
    checkpoint_hash: str | None
    interrupt_revision: int
    terminal_receipt: OperationReceipt | None
    accepted_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        for name, maximum in (("operation_id", 200), ("request_id", 128), ("idempotency_key", 200),
                              ("operation_kind", 80), ("producer_id", 200), ("action", 200),
                              ("deployment_id", 64), ("domain_id", 80), ("correlation_id", 200),
                              ("root_operation_id", 200)):
            exact_string(getattr(self, name), name, maximum)
        if len(self.idempotency_key) < 8 or type(self.producer_kind) is not ProducerKind:
            raise ValidationError("operation producer or idempotency key is invalid")
        if type(self.owner_scope) is not OwnerScope or type(self.state) is not OperationState:
            raise ValidationError("operation owner or state is invalid")
        for name in ("parent_operation_id", "branch_id", "lease_holder"):
            if getattr(self, name) is not None:
                exact_string(getattr(self, name), name)
        exact_hash(self.request_hash, "request_hash")
        for name in ("version", "event_sequence", "activation_epoch", "lease_epoch", "fencing_token",
                     "attempt", "effect_version", "effect_event_sequence", "interrupt_revision"):
            exact_int(getattr(self, name), name)
        if self.lease_expires_at is not None:
            exact_time(self.lease_expires_at, "lease_expires_at")
        if self.checkpoint_hash is not None:
            exact_hash(self.checkpoint_hash, "checkpoint_hash")
        exact_time(self.accepted_at, "accepted_at")
        exact_time(self.updated_at, "updated_at")
        if self.updated_at < self.accepted_at:
            raise ValidationError("operation timestamps are reversed")
        if self.event_sequence < 1:
            raise ValidationError("durable operation must have an accepted stream event")
        if self.parent_operation_id is None:
            if self.root_operation_id != self.operation_id or self.branch_id is not None:
                raise ValidationError("root operation continuation identity is inconsistent")
        elif self.branch_id is None:
            raise ValidationError("child operation requires a branch identity")
        if self.state in (OperationState.RUNNING, OperationState.WAITING,
                          OperationState.PARTIAL, OperationState.UNKNOWN) and self.attempt:
            if (self.activation_epoch < 1 or self.lease_epoch < 1 or self.fencing_token < 1
                    or self.lease_holder is None or self.effect_event_sequence < 1):
                raise ValidationError("active or uncertain attempt lacks lease and effect identity")
        if self.state in TERMINAL_STATES:
            if self.terminal_receipt is None or not self.terminal_receipt.matches(self):
                raise ReceiptConflict("terminal operation lacks an exact receipt")
        elif self.terminal_receipt is not None:
            raise ReceiptConflict("nonterminal operation carries a terminal receipt")

    @property
    def guard(self) -> OperationGuard:
        return OperationGuard(self.version, self.activation_epoch, self.lease_epoch, self.fencing_token)

    def require_guard(self, expected: OperationGuard) -> None:
        if expected != self.guard:
            raise VersionConflict("operation version, activation epoch, lease epoch, or fence changed")

    def claim(self, expected: OperationGuard, *, holder: str, expires_at: datetime,
              activation_epoch: int, lease_epoch: int, fencing_token: int,
              now: datetime) -> "OperationAggregate":
        self.require_guard(expected)
        if self.state is not OperationState.ACCEPTED:
            raise StateConflict("only accepted work is claimable")
        if (activation_epoch <= self.activation_epoch or lease_epoch <= self.lease_epoch
                or fencing_token <= self.fencing_token or exact_time(expires_at, "expires_at") <= exact_time(now, "now")):
            raise VersionConflict("claim lease or fence is stale")
        version, sequence = self.version + 1, self.event_sequence + 1
        return replace(self, state=OperationState.RUNNING, version=version,
                       event_sequence=sequence, activation_epoch=activation_epoch,
                       lease_epoch=lease_epoch, fencing_token=fencing_token,
                       attempt=self.attempt + 1, effect_version=version,
                       effect_event_sequence=sequence, lease_holder=exact_string(holder, "holder"),
                       lease_expires_at=expires_at, updated_at=now)

    def advance(self, expected: OperationGuard, target: OperationState, *, now: datetime,
                receipt: OperationReceipt | None = None,
                checkpoint_hash: str | None = None) -> "OperationAggregate":
        self.require_guard(expected)
        if target not in _TRANSITIONS.get(self.state, frozenset()):
            raise StateConflict(f"transition {self.state.value}->{target.value} is not allowed")
        if target in TERMINAL_STATES:
            if type(receipt) is not OperationReceipt or not receipt.matches(self):
                raise ReceiptConflict("terminal transition receipt changed exact effect identity")
        elif receipt is not None:
            raise ReceiptConflict("nonterminal transition cannot attach a terminal receipt")
        if checkpoint_hash is not None:
            exact_hash(checkpoint_hash, "checkpoint_hash")
        return replace(self, state=target, version=self.version + 1,
                       event_sequence=self.event_sequence + 1,
                       checkpoint_hash=checkpoint_hash if checkpoint_hash is not None else self.checkpoint_hash,
                       terminal_receipt=receipt, updated_at=exact_time(now, "now"))

    def resume(self, expected: OperationGuard, *, holder: str, expires_at: datetime,
               activation_epoch: int, lease_epoch: int, fencing_token: int,
               now: datetime) -> "OperationAggregate":
        self.require_guard(expected)
        if self.state not in (OperationState.WAITING, OperationState.PARTIAL):
            raise StateConflict("only waiting or partial work may continue")
        if (activation_epoch <= self.activation_epoch or lease_epoch <= self.lease_epoch
                or fencing_token <= self.fencing_token or exact_time(expires_at, "expires_at") <= exact_time(now, "now")):
            raise VersionConflict("continuation lease or fence is stale")
        version, sequence = self.version + 1, self.event_sequence + 1
        return replace(self, state=OperationState.RUNNING, version=version,
                       event_sequence=sequence, activation_epoch=activation_epoch,
                       lease_epoch=lease_epoch, fencing_token=fencing_token,
                       attempt=self.attempt + 1, effect_version=version,
                       effect_event_sequence=sequence, lease_holder=exact_string(holder, "holder"),
                       lease_expires_at=expires_at, terminal_receipt=None, updated_at=now)

    def touch(self, expected: OperationGuard, *, now: datetime,
              checkpoint_hash: str | None = None,
              interrupt: bool = False) -> "OperationAggregate":
        self.require_guard(expected)
        if self.state in TERMINAL_STATES:
            raise StateConflict("terminal work cannot be changed")
        if checkpoint_hash is not None:
            exact_hash(checkpoint_hash, "checkpoint_hash")
        return replace(self, version=self.version + 1, event_sequence=self.event_sequence + 1,
                       checkpoint_hash=checkpoint_hash if checkpoint_hash is not None else self.checkpoint_hash,
                       interrupt_revision=self.interrupt_revision + (1 if interrupt else 0),
                       updated_at=exact_time(now, "now"))


@dataclass(frozen=True, slots=True)
class OperationSnapshot:
    operation_id: str
    version: int
    state: OperationState
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    event_sequence: int
    affected_operation_ids: tuple[str, ...]
    receipt_hash: str | None
    fingerprint: str

    def __post_init__(self) -> None:
        exact_string(self.operation_id, "operation_id")
        for name in ("version", "activation_epoch", "lease_epoch", "fencing_token", "event_sequence"):
            exact_int(getattr(self, name), name)
        if type(self.state) is not OperationState or type(self.affected_operation_ids) is not tuple:
            raise ValidationError("operation snapshot is open")
        for operation_id in self.affected_operation_ids:
            exact_string(operation_id, "affected_operation_id")
        if len(set(self.affected_operation_ids)) != len(self.affected_operation_ids):
            raise ValidationError("affected operation ids are duplicated")
        if self.receipt_hash is not None:
            exact_hash(self.receipt_hash, "receipt_hash")
        exact_hash(self.fingerprint, "fingerprint")
        if self.fingerprint != self.expected_fingerprint():
            raise ValidationError("operation snapshot fingerprint changed")

    def expected_fingerprint(self) -> str:
        return canonical_hash({"operation_id": self.operation_id, "version": self.version,
            "state": self.state.value, "activation_epoch": self.activation_epoch,
            "lease_epoch": self.lease_epoch, "fencing_token": self.fencing_token,
            "event_sequence": self.event_sequence,
            "affected_operation_ids": self.affected_operation_ids,
            "receipt_hash": self.receipt_hash})

    @classmethod
    def from_operations(cls, primary: OperationAggregate,
                        affected: tuple[OperationAggregate, ...]) -> "OperationSnapshot":
        receipt_hash = (primary.terminal_receipt.fingerprint
                        if primary.terminal_receipt is not None else None)
        values = {"operation_id": primary.operation_id, "version": primary.version,
            "state": primary.state.value, "activation_epoch": primary.activation_epoch,
            "lease_epoch": primary.lease_epoch, "fencing_token": primary.fencing_token,
            "event_sequence": primary.event_sequence,
            "affected_operation_ids": tuple(item.operation_id for item in affected),
            "receipt_hash": receipt_hash}
        return cls(primary.operation_id, primary.version, primary.state,
                   primary.activation_epoch, primary.lease_epoch, primary.fencing_token,
                   primary.event_sequence, values["affected_operation_ids"], receipt_hash,
                   canonical_hash(values))


@dataclass(frozen=True, slots=True)
class OperationIdempotencyDecision:
    principal_id: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    idempotency_key: str
    command_name: str
    request_hash: str
    response: OperationSnapshot

    def __post_init__(self) -> None:
        for name, maximum in (("principal_id", 200), ("deployment_id", 64), ("domain_id", 80),
                              ("idempotency_key", 200), ("command_name", 80)):
            exact_string(getattr(self, name), name, maximum)
        if len(self.idempotency_key) < 8 or type(self.owner_scope) is not OwnerScope:
            raise ValidationError("idempotency identity is invalid")
        exact_hash(self.request_hash, "request_hash")
        if type(self.response) is not OperationSnapshot:
            raise ValidationError("idempotency response is not closed")


@dataclass(frozen=True, slots=True)
class OperationEventDraft:
    stream_id: str
    expected_stream_seq: int
    stream_seq: int
    event_type: str
    schema_version: int
    correlation_id: str
    causation_id: str | None
    actor_id: str | None
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    operation_id: str
    occurred_at: datetime
    payload: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        for name, maximum in (("stream_id", 300), ("event_type", 200), ("correlation_id", 200),
                              ("deployment_id", 64), ("domain_id", 80), ("operation_id", 200)):
            exact_string(getattr(self, name), name, maximum)
        for name in ("causation_id", "actor_id"):
            if getattr(self, name) is not None:
                exact_string(getattr(self, name), name)
        exact_int(self.expected_stream_seq, "expected_stream_seq")
        exact_int(self.stream_seq, "stream_seq", 1)
        exact_int(self.schema_version, "schema_version", 1)
        if self.stream_seq != self.expected_stream_seq + 1:
            raise ValidationError("stream sequence must increase exactly once")
        if type(self.owner_scope) is not OwnerScope or type(self.payload) is not tuple or len(self.payload) > 32:
            raise ValidationError("event owner or payload is not closed and bounded")
        for item in self.payload:
            if type(item) is not tuple or len(item) != 2:
                raise ValidationError("event payload must be exact string pairs")
            exact_string(item[0], "payload key", 80)
            exact_string(item[1], "payload value", 1000, allow_empty=True)
        if len({key for key, _ in self.payload}) != len(self.payload):
            raise ValidationError("event payload keys are duplicated")
        exact_time(self.occurred_at, "occurred_at")
        if self.occurred_at.utcoffset().total_seconds() != 0:
            raise ValidationError("CTR-EVENT occurred_at must be UTC")


@dataclass(frozen=True, slots=True)
class OperationEvent:
    event_id: int
    draft: OperationEventDraft

    def __post_init__(self) -> None:
        exact_int(self.event_id, "event_id", 1)
        if type(self.draft) is not OperationEventDraft:
            raise ValidationError("committed event has no closed draft")


@dataclass(frozen=True, slots=True)
class TrustedProducerAttestation:
    issuer_id: str
    producer_id: str
    key_id: str
    assertion_hash: str
    issued_at: datetime

    def __post_init__(self) -> None:
        for name in ("issuer_id", "producer_id", "key_id"):
            exact_string(getattr(self, name), name)
        exact_hash(self.assertion_hash, "assertion_hash")
        exact_time(self.issued_at, "issued_at")


@dataclass(frozen=True, slots=True)
class RawEventFact:
    event_scope: EventScope
    source_id: str
    source_version: int
    watermark: int
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    operation_id: str
    tool_id: str | None
    event_type: str
    correlation_id: str
    event_sequence: int
    retention_state: str
    producer: TrustedProducerAttestation
    receipt_hash: str | None
    record_hash: str

    def __post_init__(self) -> None:
        if type(self.event_scope) is not EventScope or type(self.owner_scope) is not OwnerScope:
            raise ValidationError("raw fact scope or owner is invalid")
        for name, maximum in (("source_id", 300), ("deployment_id", 64), ("domain_id", 80),
                              ("operation_id", 200), ("event_type", 200), ("correlation_id", 200),
                              ("retention_state", 80)):
            exact_string(getattr(self, name), name, maximum)
        if self.tool_id is not None:
            exact_string(self.tool_id, "tool_id")
        if self.event_scope is EventScope.TOOL and self.tool_id is None:
            raise ValidationError("tool raw fact requires tool_id")
        exact_int(self.source_version, "source_version", 1)
        exact_int(self.watermark, "watermark", 1)
        exact_int(self.event_sequence, "event_sequence", 1)
        if type(self.producer) is not TrustedProducerAttestation:
            raise ValidationError("raw fact lacks a trusted-origin attestation value")
        if self.receipt_hash is not None:
            exact_hash(self.receipt_hash, "receipt_hash")
        exact_hash(self.record_hash, "record_hash")
        if self.record_hash != self.expected_record_hash():
            raise ValidationError("raw fact record hash changed")

    def expected_record_hash(self) -> str:
        return canonical_hash({"event_scope": self.event_scope.value, "source_id": self.source_id,
            "source_version": self.source_version, "watermark": self.watermark,
            "deployment_id": self.deployment_id, "owner_scope": self.owner_scope.value,
            "domain_id": self.domain_id, "operation_id": self.operation_id,
            "tool_id": self.tool_id, "event_type": self.event_type,
            "correlation_id": self.correlation_id, "event_sequence": self.event_sequence,
            "retention_state": self.retention_state,
            "producer_assertion_hash": self.producer.assertion_hash,
            "receipt_hash": self.receipt_hash})


@dataclass(frozen=True, slots=True)
class OperationReadPrecondition:
    operation_id: str
    guard: OperationGuard
    state: OperationState

    def __post_init__(self) -> None:
        exact_string(self.operation_id, "operation_id")
        if type(self.guard) is not OperationGuard or type(self.state) is not OperationState:
            raise ValidationError("operation read precondition is open")


@dataclass(frozen=True, slots=True)
class OperationAtomicCommit:
    expected: tuple[OperationAggregate | None, ...]
    replacements: tuple[OperationAggregate, ...]
    read_preconditions: tuple[OperationReadPrecondition, ...]
    idempotency: OperationIdempotencyDecision
    audit_event_type: str
    audit_attributes: tuple[tuple[str, str], ...]
    events: tuple[OperationEventDraft, ...]
    raw_fact_outbox: tuple[RawEventFact, ...]

    def __post_init__(self) -> None:
        if (type(self.expected) is not tuple or type(self.replacements) is not tuple
                or not self.replacements or len(self.expected) != len(self.replacements)
                or type(self.read_preconditions) is not tuple or type(self.events) is not tuple
                or type(self.raw_fact_outbox) is not tuple):
            raise ValidationError("atomic operation commit shape is invalid")
        if type(self.idempotency) is not OperationIdempotencyDecision:
            raise ValidationError("atomic operation commit lacks exact idempotency response")
        exact_string(self.audit_event_type, "audit_event_type")
        if (type(self.audit_attributes) is not tuple or len(self.audit_attributes) > 32
                or any(type(item) is not tuple or len(item) != 2
                       or any(type(value) is not str for value in item)
                       for item in self.audit_attributes)):
            raise ValidationError("atomic audit attributes are not closed and bounded")
        operation_ids: set[str] = set()
        for prior, replacement in zip(self.expected, self.replacements):
            if type(replacement) is not OperationAggregate:
                raise ValidationError("atomic replacement is invalid")
            if replacement.operation_id in operation_ids:
                raise ValidationError("atomic replacement operation is duplicated")
            operation_ids.add(replacement.operation_id)
            if prior is not None and (type(prior) is not OperationAggregate
                                      or prior.operation_id != replacement.operation_id):
                raise ValidationError("atomic CAS pair changed operation identity")
        if any(type(item) is not OperationReadPrecondition for item in self.read_preconditions):
            raise ValidationError("atomic read precondition is invalid")
        if any(type(item) is not OperationEventDraft for item in self.events):
            raise ValidationError("atomic event is invalid")
        if any(type(item) is not RawEventFact for item in self.raw_fact_outbox):
            raise ValidationError("atomic raw-fact outbox is invalid")
        if not self.events or len(self.events) < len(self.replacements):
            raise ValidationError("every accepted operation change requires an ordered event")


@dataclass(frozen=True, slots=True)
class OperationCommitResult:
    response: OperationSnapshot
    events: tuple[OperationEvent, ...]

    def __post_init__(self) -> None:
        if type(self.response) is not OperationSnapshot or type(self.events) is not tuple or not self.events:
            raise ValidationError("operation commit result is invalid")
        if any(type(item) is not OperationEvent for item in self.events):
            raise ValidationError("operation commit returned an invalid event")


@dataclass(frozen=True, slots=True)
class SseFrame:
    event_id: int
    event: str
    contract_version: str
    stream_id: str
    stream_seq: int
    payload: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        exact_int(self.event_id, "event_id", 1)
        exact_string(self.event, "event")
        if self.contract_version != "1.0":
            raise ValidationError("unsupported SSE contract version")
        exact_string(self.stream_id, "stream_id", 300)
        exact_int(self.stream_seq, "stream_seq", 1)
        if type(self.payload) is not tuple:
            raise ValidationError("SSE payload is not closed")


@dataclass(frozen=True, slots=True)
class SsePage:
    frames: tuple[SseFrame, ...]
    next_cursor: int
    terminal: bool
    cache_control: str = "no-store"
    accel_buffering: str = "no"

    def __post_init__(self) -> None:
        if type(self.frames) is not tuple or any(type(item) is not SseFrame for item in self.frames):
            raise ValidationError("SSE page frames are invalid")
        exact_int(self.next_cursor, "next_cursor")
        exact_bool(self.terminal, "terminal")
        if self.cache_control != "no-store" or self.accel_buffering != "no":
            raise ValidationError("SSE safety headers changed")
