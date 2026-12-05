"""Closed V5.1 generic capability invocation, result, artifact and effect values."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import re
from typing import Any, Mapping

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
_HASH = re.compile(r"^[a-f0-9]{64}$")


class InvocationContractError(ValueError): pass


def _id(value: object, name: str) -> str:
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise InvocationContractError(f"{name} must be a bounded identifier")
    return value


def _hash(value: object, name: str) -> str:
    if type(value) is not str or _HASH.fullmatch(value.lower()) is None:
        raise InvocationContractError(f"{name} must be a SHA-256 hex digest")
    return value.lower()


def _time(value: object, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise InvocationContractError(f"{name} must be timezone-aware")
    return value


def _refs(value: object, name: str, *, limit: int = 256) -> tuple[str, ...]:
    if type(value) is not tuple or len(value) > limit or any(type(x) is not str or not x for x in value):
        raise InvocationContractError(f"{name} must be a bounded tuple")
    return value


def canonical_hash(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                     allow_nan=False, default=str).encode()
    return hashlib.sha256(raw).hexdigest()


class ValidationDecision(str, Enum):
    VALID = "VALID"; INVALID = "INVALID"; STALE_SCHEMA = "STALE_SCHEMA"


class AuthorityDecision(str, Enum):
    AUTHORIZED = "AUTHORIZED"; DENIED = "DENIED"; EXPIRED = "EXPIRED"


class InvocationState(str, Enum):
    PROPOSED = "PROPOSED"; VALIDATED = "VALIDATED"; AUTHORIZED = "AUTHORIZED"
    INTENT_COMMITTED = "INTENT_COMMITTED"; DISPATCHED = "DISPATCHED"; RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"; PARTIAL = "PARTIAL"; FAILED = "FAILED"
    CANCELLED = "CANCELLED"; UNKNOWN = "UNKNOWN"; RECONCILING = "RECONCILING"


class CapabilityResultOutcome(str, Enum):
    SUCCEEDED = "SUCCEEDED"; PARTIAL = "PARTIAL"; FAILED = "FAILED"
    CANCELLED = "CANCELLED"; UNKNOWN = "UNKNOWN"


class EffectClass(str, Enum):
    NONE = "NONE"; LOCAL_DERIVATION = "LOCAL_DERIVATION"
    EXTERNAL_READ = "EXTERNAL_READ"; EXTERNAL_WRITE = "EXTERNAL_WRITE"
    PROCESS = "PROCESS"; UNKNOWN = "UNKNOWN"


class EffectReceiptOutcome(str, Enum):
    APPLIED = "APPLIED"; CONFIRMED_NOT_APPLIED = "CONFIRMED_NOT_APPLIED"; UNKNOWN = "UNKNOWN"


class ArtifactCompleteness(str, Enum):
    COMPLETE = "COMPLETE"; PARTIAL = "PARTIAL"; FAILED = "FAILED"
    QUARANTINED = "QUARANTINED"


@dataclass(frozen=True, slots=True)
class CatalogInvocationBinding:
    snapshot_hash: str; view_fingerprint: str; capability_id: str; capability_version: str
    plugin_fingerprint: str; input_schema_hash: str; output_schema_hash: str
    effect_class: EffectClass; owner_scope: str; task_id: str; task_revision: int
    goal_revision: int; activation_epoch: int; expires_at: datetime

    def __post_init__(self) -> None:
        for n in ("snapshot_hash", "view_fingerprint", "plugin_fingerprint",
                  "input_schema_hash", "output_schema_hash"): _hash(getattr(self, n), n)
        for n in ("capability_id", "capability_version", "owner_scope", "task_id"): _id(getattr(self, n), n)
        if type(self.effect_class) is not EffectClass: raise InvocationContractError("effect_class is closed")
        for n in ("task_revision", "goal_revision", "activation_epoch"):
            if type(getattr(self, n)) is not int or getattr(self, n) < 0: raise InvocationContractError(f"{n} is invalid")
        _time(self.expires_at, "expires_at")


@dataclass(frozen=True, slots=True)
class ArtifactInputBinding:
    name: str; ordinal: int; role: str; artifact_ref: str; revision: int
    content_hash: str; required: bool
    def __post_init__(self) -> None:
        for n in ("name", "role", "artifact_ref"): _id(getattr(self, n), n)
        if type(self.ordinal) is not int or self.ordinal < 0 or type(self.revision) is not int or self.revision < 1:
            raise InvocationContractError("artifact input ordinal/revision is invalid")
        _hash(self.content_hash, "content_hash")
        if type(self.required) is not bool: raise InvocationContractError("required must be boolean")


@dataclass(frozen=True, slots=True)
class ArtifactOutputBinding:
    name: str; ordinal: int; role: str; artifact_ref: str; revision: int; content_hash: str
    state: str; output_contract: str; provenance_ref: str; retention_policy_ref: str
    preview_ref: str | None = None; verification_ref: str | None = None
    def __post_init__(self) -> None:
        for n in ("name", "role", "artifact_ref", "state", "output_contract",
                  "provenance_ref", "retention_policy_ref"): _id(getattr(self, n), n)
        if type(self.ordinal) is not int or self.ordinal < 0 or type(self.revision) is not int or self.revision < 1:
            raise InvocationContractError("artifact output ordinal/revision is invalid")
        _hash(self.content_hash, "content_hash")
        if self.state not in {state.value for state in ArtifactCompleteness}:
            raise InvocationContractError("artifact output state is closed")


@dataclass(frozen=True, slots=True)
class CapabilityInvocationProposal:
    proposal_id: str; binding: CatalogInvocationBinding; arguments_ref: str; arguments_hash: str
    artifact_inputs: tuple[ArtifactInputBinding, ...] = ()
    def __post_init__(self) -> None:
        _id(self.proposal_id, "proposal_id"); _id(self.arguments_ref, "arguments_ref")
        _hash(self.arguments_hash, "arguments_hash")
        if type(self.binding) is not CatalogInvocationBinding: raise InvocationContractError("catalog binding required")
        if (type(self.artifact_inputs) is not tuple or len(self.artifact_inputs) > 256
                or any(type(x) is not ArtifactInputBinding for x in self.artifact_inputs)
                or tuple(x.ordinal for x in self.artifact_inputs) != tuple(range(len(self.artifact_inputs)))):
            raise InvocationContractError("artifact inputs must be ordered and bounded")
    @property
    def proposal_hash(self) -> str: return canonical_hash(self)


@dataclass(frozen=True, slots=True)
class CapabilityValidationDecision:
    validation_id: str; proposal_hash: str; schema_hash: str; normalized_arguments_ref: str
    normalized_arguments_hash: str; decision: ValidationDecision; failures: tuple[str, ...]
    snapshot_hash: str; view_fingerprint: str; task_id: str; task_revision: int
    goal_revision: int; validated_at: datetime
    def __post_init__(self) -> None:
        for n in ("validation_id", "normalized_arguments_ref", "task_id"): _id(getattr(self, n), n)
        for n in ("proposal_hash", "schema_hash", "normalized_arguments_hash", "snapshot_hash", "view_fingerprint"):
            _hash(getattr(self, n), n)
        if type(self.decision) is not ValidationDecision: raise InvocationContractError("validation decision is closed")
        _refs(self.failures, "failures", limit=64); _time(self.validated_at, "validated_at")
        if self.decision is ValidationDecision.VALID and self.failures: raise InvocationContractError("VALID has no failures")


@dataclass(frozen=True, slots=True)
class CapabilityAuthorityBinding:
    authority_decision_ref: str; validation_id: str; decision: AuthorityDecision
    principal_ref: str; policy_snapshot_ref: str; budget_snapshot_ref: str
    requested_effect_hash: str; reservation_ref: str | None; decided_at: datetime
    def __post_init__(self) -> None:
        for n in ("authority_decision_ref", "validation_id", "principal_ref",
                  "policy_snapshot_ref", "budget_snapshot_ref"): _id(getattr(self, n), n)
        _hash(self.requested_effect_hash, "requested_effect_hash")
        if type(self.decision) is not AuthorityDecision: raise InvocationContractError("authority decision is closed")
        if self.decision is AuthorityDecision.AUTHORIZED and not self.reservation_ref:
            raise InvocationContractError("authorized decision requires reservation")
        _time(self.decided_at, "decided_at")


@dataclass(frozen=True, slots=True)
class EffectIntentBinding:
    effect_id: str; effect_class: EffectClass; business_effect_key: str; idempotency_scope: str
    authority_ref: str; budget_reservation_ref: str; task_revision: int; goal_revision: int
    activation_epoch: int; lease_epoch: int; fencing_token: int; cancellation_epoch: int
    snapshot_hash: str; view_fingerprint: str; validation_id: str
    def __post_init__(self) -> None:
        for n in ("effect_id", "business_effect_key", "idempotency_scope", "authority_ref",
                  "budget_reservation_ref", "validation_id"): _id(getattr(self, n), n)
        if type(self.effect_class) is not EffectClass: raise InvocationContractError("effect class is closed")
        for n in ("task_revision", "goal_revision", "activation_epoch", "lease_epoch", "fencing_token", "cancellation_epoch"):
            if type(getattr(self, n)) is not int or getattr(self, n) < 0: raise InvocationContractError(f"{n} invalid")
        _hash(self.snapshot_hash, "snapshot_hash"); _hash(self.view_fingerprint, "view_fingerprint")


@dataclass(frozen=True, slots=True)
class CapabilityDispatchIntent:
    invocation_id: str; intent_id: str; validation_id: str; authority_decision_ref: str
    attempt_id: str; idempotency_key: str; normalized_arguments_ref: str
    normalized_arguments_hash: str; snapshot_hash: str; view_fingerprint: str
    plugin_fingerprint: str; capability_id: str; capability_version: str
    output_schema_hash: str
    task_revision: int; goal_revision: int; activation_epoch: int; lease_epoch: int
    fencing_token: int; cancellation_watermark: int; effect: EffectIntentBinding | None
    state: InvocationState = InvocationState.INTENT_COMMITTED
    def __post_init__(self) -> None:
        for n in ("invocation_id", "intent_id", "validation_id", "authority_decision_ref",
                  "attempt_id", "idempotency_key", "normalized_arguments_ref", "capability_id", "capability_version"):
            _id(getattr(self, n), n)
        for n in ("normalized_arguments_hash", "snapshot_hash", "view_fingerprint", "plugin_fingerprint",
                  "output_schema_hash"):
            _hash(getattr(self, n), n)
        if self.state is not InvocationState.INTENT_COMMITTED: raise InvocationContractError("dispatch intent must be committed")


@dataclass(frozen=True, slots=True)
class CapabilityAttempt:
    invocation_id: str; attempt_no: int; attempt_id: str; plugin_fingerprint: str
    capability_id: str; capability_version: str; input_hash: str; dispatch_intent_hash: str
    state: InvocationState; retry_class: str; started_at: datetime
    process_ref: str | None = None; effect_receipt_ref: str | None = None; finished_at: datetime | None = None
    def __post_init__(self) -> None:
        for n in ("invocation_id", "attempt_id", "capability_id", "capability_version", "retry_class"):
            _id(getattr(self, n), n)
        if type(self.attempt_no) is not int or self.attempt_no < 1: raise InvocationContractError("attempt_no invalid")
        _hash(self.plugin_fingerprint, "plugin_fingerprint"); _hash(self.input_hash, "input_hash")
        _hash(self.dispatch_intent_hash, "dispatch_intent_hash"); _time(self.started_at, "started_at")


@dataclass(frozen=True, slots=True)
class ArtifactResultSetBinding:
    result_set_id: str; capability_result_ref: str; completeness: ArtifactCompleteness
    primary_ordinal: int | None; member_count: int; members: tuple[ArtifactOutputBinding, ...]
    validation_ref: str | None; retention_policy_ref: str; limitations: tuple[str, ...] = ()
    def __post_init__(self) -> None:
        _id(self.result_set_id, "result_set_id"); _id(self.capability_result_ref, "capability_result_ref")
        _id(self.retention_policy_ref, "retention_policy_ref"); _refs(self.limitations, "limitations")
        if type(self.completeness) is not ArtifactCompleteness: raise InvocationContractError("completeness closed")
        if (type(self.members) is not tuple or len(self.members) > 256
                or any(type(x) is not ArtifactOutputBinding for x in self.members)
                or tuple(x.ordinal for x in self.members) != tuple(range(len(self.members)))):
            raise InvocationContractError("artifact members invalid")
        if type(self.member_count) is not int or self.member_count != len(self.members):
            raise InvocationContractError("artifact member_count differs")
        if self.primary_ordinal is not None and (
                type(self.primary_ordinal) is not int
                or not 0 <= self.primary_ordinal < self.member_count):
            raise InvocationContractError("artifact primary_ordinal differs")
        if self.member_count and self.primary_ordinal is None:
            raise InvocationContractError("non-empty artifact result set requires a primary ordinal")


@dataclass(frozen=True, slots=True)
class EffectReceiptBinding:
    receipt_ref: str; effect_id: str; outcome: EffectReceiptOutcome; evidence_refs: tuple[str, ...]
    receipt_hash: str; observed_at: datetime
    def __post_init__(self) -> None:
        _id(self.receipt_ref, "receipt_ref"); _id(self.effect_id, "effect_id")
        if type(self.outcome) is not EffectReceiptOutcome: raise InvocationContractError("effect outcome closed")
        _refs(self.evidence_refs, "evidence_refs"); _hash(self.receipt_hash, "receipt_hash")
        _time(self.observed_at, "observed_at")


@dataclass(frozen=True, slots=True)
class EffectReconciliationBinding:
    reconciliation_id: str; invocation_id: str; effect_id: str; receipt_ref: str
    prior_outcome: EffectReceiptOutcome
    outcome: EffectReceiptOutcome; authoritative_evidence_ref: str; evidence_hash: str
    reconciled_at: datetime
    def __post_init__(self) -> None:
        for n in ("reconciliation_id", "invocation_id", "effect_id", "receipt_ref",
                  "authoritative_evidence_ref"): _id(getattr(self, n), n)
        if self.prior_outcome is not EffectReceiptOutcome.UNKNOWN:
            raise InvocationContractError("only UNKNOWN may reconcile")
        if type(self.outcome) is not EffectReceiptOutcome: raise InvocationContractError("outcome closed")
        _hash(self.evidence_hash, "evidence_hash"); _time(self.reconciled_at, "reconciled_at")


@dataclass(frozen=True, slots=True)
class CapabilityResult:
    result_id: str; invocation_id: str; attempt_id: str; snapshot_hash: str
    plugin_fingerprint: str; capability_id: str; capability_version: str
    output_schema_hash: str; outcome: CapabilityResultOutcome; typed_value_ref: str | None
    typed_value_hash: str | None; structured_facts: tuple[tuple[str, Any], ...]
    artifact_result_set_ref: str | None; effect_receipt_refs: tuple[str, ...]
    evidence_refs: tuple[str, ...]; warnings: tuple[str, ...]; limitations: tuple[str, ...]
    resource_usage: tuple[tuple[str, int], ...]; error_ref: str | None
    process_ref: str | None; continuation_ref: str | None; started_at: datetime; finished_at: datetime
    def __post_init__(self) -> None:
        for n in ("result_id", "invocation_id", "attempt_id", "capability_id", "capability_version"):
            _id(getattr(self, n), n)
        for n in ("snapshot_hash", "plugin_fingerprint", "output_schema_hash"): _hash(getattr(self, n), n)
        if type(self.outcome) is not CapabilityResultOutcome: raise InvocationContractError("result outcome closed")
        for n in ("effect_receipt_refs", "evidence_refs", "warnings", "limitations"): _refs(getattr(self, n), n)
        if self.typed_value_hash is not None: _hash(self.typed_value_hash, "typed_value_hash")
        if _time(self.finished_at, "finished_at") < _time(self.started_at, "started_at"):
            raise InvocationContractError("result time order invalid")
        if self.outcome is CapabilityResultOutcome.UNKNOWN and not self.effect_receipt_refs:
            raise InvocationContractError("UNKNOWN requires a receipt reference")
    @property
    def result_hash(self) -> str: return canonical_hash(self)


@dataclass(frozen=True, slots=True)
class ToolObservationV2:
    observation_id: str; task_id: str; invocation_id: str; intent_id: str; attempt_id: str
    result_id: str; validation_id: str; authority_decision_ref: str
    snapshot_hash: str; view_fingerprint: str; outcome: CapabilityResultOutcome
    result_ref: str; result_hash: str; evidence_refs: tuple[str, ...]; observed_at: datetime
    def __post_init__(self) -> None:
        for n in ("observation_id", "task_id", "invocation_id", "intent_id", "attempt_id",
                  "result_id", "validation_id", "authority_decision_ref", "result_ref"): _id(getattr(self, n), n)
        for n in ("snapshot_hash", "view_fingerprint", "result_hash"): _hash(getattr(self, n), n)
        if type(self.outcome) is not CapabilityResultOutcome: raise InvocationContractError("observation outcome closed")
        _refs(self.evidence_refs, "evidence_refs"); _time(self.observed_at, "observed_at")


@dataclass(frozen=True, slots=True)
class CapabilityInvocation:
    invocation_id: str; revision: int; proposal: CapabilityInvocationProposal
    validation_id: str | None; authority_decision_ref: str | None; intent_id: str | None
    attempt_id: str | None; state: InvocationState; result_id: str | None
    error_refs: tuple[str, ...]; created_at: datetime; updated_at: datetime
    def transition(self, target: InvocationState, now: datetime) -> "CapabilityInvocation":
        allowed = {
            InvocationState.PROPOSED:{InvocationState.VALIDATED,InvocationState.FAILED},
            InvocationState.VALIDATED:{InvocationState.AUTHORIZED,InvocationState.FAILED},
            InvocationState.AUTHORIZED:{InvocationState.INTENT_COMMITTED,InvocationState.CANCELLED},
            InvocationState.INTENT_COMMITTED:{InvocationState.DISPATCHED,InvocationState.UNKNOWN},
            InvocationState.DISPATCHED:{InvocationState.RUNNING,InvocationState.SUCCEEDED,InvocationState.PARTIAL,InvocationState.FAILED,InvocationState.CANCELLED,InvocationState.UNKNOWN},
            InvocationState.RUNNING:{InvocationState.SUCCEEDED,InvocationState.PARTIAL,InvocationState.FAILED,InvocationState.CANCELLED,InvocationState.UNKNOWN},
            InvocationState.UNKNOWN:{InvocationState.RECONCILING},
            InvocationState.RECONCILING:{InvocationState.SUCCEEDED,InvocationState.FAILED,InvocationState.UNKNOWN},
        }
        if target not in allowed.get(self.state, set()): raise InvocationContractError("invalid invocation transition")
        return replace(self, state=target, revision=self.revision+1, updated_at=_time(now,"now"))


TERMINAL_INVOCATION_STATES = frozenset({InvocationState.SUCCEEDED, InvocationState.PARTIAL,
                                        InvocationState.FAILED, InvocationState.CANCELLED})
