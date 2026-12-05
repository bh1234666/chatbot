"""Immutable artifact understanding, planning, authorization and execution values."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping

from src.domain.capabilities import canonical_hash


class ArtifactValidationError(ValueError):
    pass


def _text(value: object, name: str, maximum: int = 500) -> str:
    if type(value) is not str or not value or len(value) > maximum:
        raise ArtifactValidationError(f"{name} must be nonempty and bounded")
    return value


def _time(value: object, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise ArtifactValidationError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _string_tuple(value: object, name: str, *, canonical: bool = False) -> tuple[str, ...]:
    if type(value) is not tuple or any(type(item) is not str or not item for item in value):
        raise ArtifactValidationError(f"{name} must be an exact tuple of nonempty strings")
    if canonical and tuple(sorted(set(value))) != value:
        raise ArtifactValidationError(f"{name} must be sorted and unique")
    return value


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    artifact_id: str
    revision: int
    content_hash: str
    media_claims: tuple[str, ...]
    owner_scope: str
    size_bytes: int | None = None
    parent_refs: tuple[ArtifactRef, ...] = ()
    labels: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        _text(self.artifact_id, "artifact_id", 200)
        if type(self.revision) is not int or self.revision < 0:
            raise ArtifactValidationError("revision must be nonnegative")
        if type(self.content_hash) is not str or not self.content_hash.startswith("sha256:") or len(self.content_hash) != 71:
            raise ArtifactValidationError("content_hash must be sha256-prefixed")
        _string_tuple(self.media_claims, "media_claims")
        _text(self.owner_scope, "owner_scope", 200)
        if self.size_bytes is not None and (type(self.size_bytes) is not int or self.size_bytes < 0):
            raise ArtifactValidationError("size_bytes is invalid")
        if type(self.parent_refs) is not tuple or any(type(item) is not ArtifactRef for item in self.parent_refs):
            raise ArtifactValidationError("parent_refs must contain exact ArtifactRef values")
        if type(self.labels) is not tuple or tuple(sorted(self.labels)) != self.labels:
            raise ArtifactValidationError("labels must be canonical")

    def canonical_value(self) -> dict[str, object]:
        return {"artifact_id": self.artifact_id, "revision": self.revision,
                "content_hash": self.content_hash, "media_claims": list(self.media_claims),
                "owner_scope": self.owner_scope, "size_bytes": self.size_bytes,
                "parent_refs": [item.canonical_value() for item in self.parent_refs],
                "labels": dict(self.labels)}


@dataclass(frozen=True, slots=True)
class ArtifactSignal:
    """Closed signal value. Warnings is required even when empty."""
    signal_id: str
    signal_type: str
    value: Any
    confidence: float
    evidence_ref: str
    producer: str
    warnings: tuple[str, ...]
    observed_at: datetime | None = None

    def __post_init__(self) -> None:
        _text(self.signal_id, "signal_id", 200)
        _text(self.signal_type, "signal_type", 200)
        if type(self.confidence) is not float or not 0.0 <= self.confidence <= 1.0:
            raise ArtifactValidationError("confidence must be an exact float in [0,1]")
        _text(self.evidence_ref, "evidence_ref", 500)
        _text(self.producer, "producer", 300)
        _string_tuple(self.warnings, "warnings")
        if self.observed_at is not None:
            _time(self.observed_at, "observed_at")


@dataclass(frozen=True, slots=True)
class InspectionRecord:
    inspection_id: str
    artifact_ref: ArtifactRef
    catalog_revision: str
    signals: tuple[ArtifactSignal, ...]
    warnings: tuple[str, ...]
    state: str
    created_at: datetime

    def __post_init__(self) -> None:
        _text(self.inspection_id, "inspection_id", 200)
        if type(self.artifact_ref) is not ArtifactRef:
            raise ArtifactValidationError("artifact_ref is required")
        _text(self.catalog_revision, "catalog_revision", 200)
        if type(self.signals) is not tuple or any(type(item) is not ArtifactSignal for item in self.signals):
            raise ArtifactValidationError("signals must be closed ArtifactSignal values")
        if len({item.signal_id for item in self.signals}) != len(self.signals):
            raise ArtifactValidationError("signal ids must be unique")
        _string_tuple(self.warnings, "warnings")
        if self.state not in {"INSPECTED", "PARTIAL", "FAILED"}:
            raise ArtifactValidationError("inspection state is closed")
        _time(self.created_at, "created_at")


@dataclass(frozen=True, slots=True)
class GoalSpec:
    goal_id: str
    desired_effects: tuple[str, ...]
    quality_floor: tuple[tuple[str, float], ...]
    constraints: tuple[tuple[str, object], ...] = ()
    preferred_outputs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _text(self.goal_id, "goal_id", 200)
        _string_tuple(self.desired_effects, "desired_effects", canonical=True)
        if not self.desired_effects:
            raise ArtifactValidationError("desired effects are required")
        if type(self.quality_floor) is not tuple or tuple(sorted(self.quality_floor)) != self.quality_floor:
            raise ArtifactValidationError("quality_floor must be canonical")
        for name, value in self.quality_floor:
            _text(name, "quality dimension", 200)
            if type(value) is not float or not 0.0 <= value <= 1.0:
                raise ArtifactValidationError("quality threshold must be an exact float")
        if type(self.constraints) is not tuple or tuple(sorted(self.constraints)) != self.constraints:
            raise ArtifactValidationError("constraints must be canonical")
        _string_tuple(self.preferred_outputs, "preferred_outputs")

    def canonical_value(self) -> dict[str, object]:
        return {"goal_id": self.goal_id, "desired_effects": list(self.desired_effects),
                "quality_floor": dict(self.quality_floor), "constraints": dict(self.constraints),
                "preferred_outputs": list(self.preferred_outputs)}


@dataclass(frozen=True, slots=True)
class TransformationStep:
    step_id: str
    capability_id: str
    capability_version: str
    dependency_ids: tuple[str, ...]
    input_refs: tuple[ArtifactRef, ...]
    expected_effects: tuple[str, ...]
    parameters: tuple[tuple[str, object], ...] = ()
    expected_quality_improvement: float = 0.0

    def __post_init__(self) -> None:
        for name in ("step_id", "capability_id", "capability_version"):
            _text(getattr(self, name), name, 200)
        _string_tuple(self.dependency_ids, "dependency_ids", canonical=True)
        if self.step_id in self.dependency_ids:
            raise ArtifactValidationError("step cannot depend on itself")
        if type(self.input_refs) is not tuple or any(type(item) is not ArtifactRef for item in self.input_refs):
            raise ArtifactValidationError("input_refs are invalid")
        _string_tuple(self.expected_effects, "expected_effects", canonical=True)
        if type(self.parameters) is not tuple or tuple(sorted(self.parameters)) != self.parameters:
            raise ArtifactValidationError("parameters must be canonical")
        if type(self.expected_quality_improvement) is not float or not 0.0 <= self.expected_quality_improvement <= 1.0:
            raise ArtifactValidationError("expected improvement is invalid")

    def canonical_value(self) -> dict[str, object]:
        return {"step_id": self.step_id, "capability_id": self.capability_id,
                "capability_version": self.capability_version,
                "dependency_ids": list(self.dependency_ids),
                "input_refs": [item.canonical_value() for item in self.input_refs],
                "expected_effects": list(self.expected_effects),
                "parameters": dict(self.parameters),
                "expected_quality_improvement": self.expected_quality_improvement}


@dataclass(frozen=True, slots=True)
class PlanBounds:
    max_plan_attempts: int
    max_step_executions: int
    max_alternative_transitions: int
    max_no_improvement_transitions: int
    minimum_quality_improvement: float
    deadline_at: datetime
    cost_ceiling: int

    def __post_init__(self) -> None:
        for name in ("max_plan_attempts", "max_step_executions", "max_alternative_transitions",
                     "max_no_improvement_transitions"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ArtifactValidationError(f"{name} is invalid")
        if type(self.minimum_quality_improvement) is not float or not 0.0 <= self.minimum_quality_improvement <= 1.0:
            raise ArtifactValidationError("minimum quality improvement is invalid")
        _time(self.deadline_at, "deadline_at")
        if type(self.cost_ceiling) is not int or self.cost_ceiling < 0:
            raise ArtifactValidationError("cost ceiling is invalid")

    def canonical_value(self) -> dict[str, object]:
        return {name: (getattr(self, name).astimezone(timezone.utc).isoformat()
                       if name == "deadline_at" else getattr(self, name))
                for name in self.__dataclass_fields__}


@dataclass(frozen=True, slots=True)
class CapabilityTransformationPlanProposal:
    proposal_id: str
    goal: GoalSpec
    catalog_snapshot: str
    catalog_hash: str
    steps: tuple[TransformationStep, ...]
    bounds: PlanBounds
    expected_quality: tuple[tuple[str, float], ...]
    alternatives: tuple[TransformationStep, ...]
    authorization_requests: tuple[str, ...]
    known_limitations: tuple[str, ...]
    status: str = "PROPOSED"
    proposal_revision: int = 0

    def __post_init__(self) -> None:
        _text(self.proposal_id, "proposal_id", 200)
        if type(self.goal) is not GoalSpec or type(self.bounds) is not PlanBounds:
            raise ArtifactValidationError("proposal goal and bounds are required")
        _text(self.catalog_snapshot, "catalog_snapshot", 200)
        _text(self.catalog_hash, "catalog_hash", 100)
        if self.status != "PROPOSED":
            raise ArtifactValidationError("artifact planner can only propose")
        if type(self.proposal_revision) is not int or self.proposal_revision < 0:
            raise ArtifactValidationError("proposal_revision must be nonnegative")
        if type(self.steps) is not tuple or any(type(item) is not TransformationStep for item in self.steps):
            raise ArtifactValidationError("steps are invalid")
        ids = tuple(item.step_id for item in self.steps)
        if len(set(ids)) != len(ids):
            raise ArtifactValidationError("step ids must be unique")
        seen: set[str] = set()
        for step in self.steps:
            if any(dep not in seen for dep in step.dependency_ids):
                raise ArtifactValidationError("step graph must be ordered and acyclic")
            seen.add(step.step_id)
        if len(self.steps) > self.bounds.max_step_executions:
            raise ArtifactValidationError("step count exceeds bound")
        if type(self.alternatives) is not tuple or any(type(item) is not TransformationStep for item in self.alternatives):
            raise ArtifactValidationError("alternatives are invalid")
        if len(self.alternatives) > self.bounds.max_alternative_transitions:
            raise ArtifactValidationError("alternative count exceeds bound")
        _string_tuple(self.authorization_requests, "authorization_requests", canonical=True)
        _string_tuple(self.known_limitations, "known_limitations")

    def canonical_value(self) -> dict[str, object]:
        return {"proposal_id": self.proposal_id, "goal": self.goal.canonical_value(),
                "catalog_snapshot": self.catalog_snapshot, "catalog_hash": self.catalog_hash,
                "steps": [item.canonical_value() for item in self.steps],
                "bounds": self.bounds.canonical_value(),
                "expected_quality": dict(self.expected_quality),
                "alternatives": [item.canonical_value() for item in self.alternatives],
                "authorization_requests": list(self.authorization_requests),
                "known_limitations": list(self.known_limitations), "status": self.status,
                "proposal_revision": self.proposal_revision}

    @property
    def proposal_hash(self) -> str:
        return canonical_hash(self.canonical_value())

    def embed_agent_work_plan(self, *, runtime_proposal_id: str) -> dict[str, object]:
        payload = self.canonical_value()
        return {"plan_kind": "artifact-capability-transformation",
                "runtime_proposal_id": _text(runtime_proposal_id, "runtime_proposal_id", 200),
                "domain_proposal_id": self.proposal_id, "domain_payload": payload,
                "domain_payload_hash": canonical_hash(payload),
                "catalog_revision": self.catalog_snapshot,
                "authorization_requests": list(self.authorization_requests),
                "runtime_status": "PROPOSED"}


class AuthorizationState(str, Enum):
    AUTHORIZED = "AUTHORIZED"
    DENIED = "DENIED"
    EXPIRED = "EXPIRED"


@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    authorization_id: str
    proposal_id: str
    proposal_hash: str
    catalog_revision: str
    catalog_hash: str
    principal: str
    owner_scope: str
    decision: AuthorizationState
    grants: tuple[str, ...]
    denial_reasons: tuple[str, ...]
    decided_at: datetime
    expires_at: datetime | None = None
    runtime_envelope_hash: str | None = None
    authorization_revision: int = 0

    def __post_init__(self) -> None:
        for name in ("authorization_id", "proposal_id", "proposal_hash", "catalog_revision",
                     "catalog_hash", "principal", "owner_scope"):
            _text(getattr(self, name), name, 500)
        if type(self.decision) is not AuthorizationState:
            raise ArtifactValidationError("authorization decision is closed")
        _string_tuple(self.grants, "grants", canonical=True)
        _string_tuple(self.denial_reasons, "denial_reasons")
        decided = _time(self.decided_at, "decided_at")
        if self.expires_at is not None and _time(self.expires_at, "expires_at") <= decided:
            raise ArtifactValidationError("authorization expiry must follow decision")
        if type(self.authorization_revision) is not int or self.authorization_revision < 0:
            raise ArtifactValidationError("authorization_revision must be nonnegative")

    def canonical_value(self) -> dict[str, object]:
        return {"authorization_id": self.authorization_id, "proposal_id": self.proposal_id,
                "proposal_hash": self.proposal_hash, "catalog_revision": self.catalog_revision,
                "catalog_hash": self.catalog_hash, "principal": self.principal,
                "owner_scope": self.owner_scope, "decision": self.decision.value,
                "grants": list(self.grants), "denial_reasons": list(self.denial_reasons),
                "decided_at": self.decided_at.astimezone(timezone.utc).isoformat(),
                "expires_at": (None if self.expires_at is None else
                               self.expires_at.astimezone(timezone.utc).isoformat()),
                "runtime_envelope_hash": self.runtime_envelope_hash,
                "authorization_revision": self.authorization_revision}

    @property
    def authorization_hash(self) -> str:
        return canonical_hash(self.canonical_value())


class ExecutionState(str, Enum):
    AUTHORIZED = "AUTHORIZED"
    EXECUTING = "EXECUTING"
    VERIFYING = "VERIFYING"
    SUCCEEDED = "SUCCEEDED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class StepState(str, Enum):
    PENDING = "PENDING"
    READY = "READY"
    RUNNING = "RUNNING"
    VERIFYING = "VERIFYING"
    SUCCEEDED = "SUCCEEDED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True, slots=True)
class ArtifactExecutionStep:
    execution_id: str
    step_id: str
    state: StepState
    attempt: int
    updated_at: datetime
    receipt_ref: str | None = None
    quality_report_ref: str | None = None
    failure_reason: str | None = None
    provenance_ref: str | None = None
    verification_decision: QualityDecision | None = None

    def __post_init__(self) -> None:
        _text(self.execution_id, "execution_id", 200)
        _text(self.step_id, "step_id", 200)
        if type(self.state) is not StepState or type(self.attempt) is not int or self.attempt < 0:
            raise ArtifactValidationError("execution step state or attempt is invalid")
        _time(self.updated_at, "updated_at")
        if self.verification_decision is not None and type(self.verification_decision) is not QualityDecision:
            raise ArtifactValidationError("verification_decision is invalid")


@dataclass(frozen=True, slots=True)
class ArtifactExecution:
    execution_id: str
    authorization_id: str
    proposal_id: str
    proposal_hash: str
    catalog_hash: str
    owner_scope: str
    state: ExecutionState
    steps: tuple[ArtifactExecutionStep, ...]
    progress_sequence: int
    result_refs: tuple[ArtifactRef, ...]
    created_at: datetime
    updated_at: datetime
    terminal_reason: str | None = None
    plan_bounds: PlanBounds | None = None
    cumulative_cost: int = 0
    alternative_count: int = 0
    no_improvement_count: int = 0
    partial_result: PartialArtifactResult | None = None
    active_alternative_id: str | None = None
    resource_ceiling_ref: str | None = None
    resource_principal_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("execution_id", "authorization_id", "proposal_id", "proposal_hash", "catalog_hash", "owner_scope"):
            _text(getattr(self, name), name, 500)
        if type(self.state) is not ExecutionState:
            raise ArtifactValidationError("execution state is closed")
        if type(self.steps) is not tuple or any(type(item) is not ArtifactExecutionStep for item in self.steps):
            raise ArtifactValidationError("steps are invalid")
        if any(item.execution_id != self.execution_id for item in self.steps):
            raise ArtifactValidationError("step aggregate mismatch")
        if type(self.progress_sequence) is not int or self.progress_sequence < 0:
            raise ArtifactValidationError("progress_sequence is invalid")
        if type(self.result_refs) is not tuple or any(type(item) is not ArtifactRef for item in self.result_refs):
            raise ArtifactValidationError("result_refs are invalid")
        _time(self.created_at, "created_at"); _time(self.updated_at, "updated_at")
        for name in ("cumulative_cost", "alternative_count", "no_improvement_count"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ArtifactValidationError(f"{name} is invalid")
        if self.plan_bounds is not None and type(self.plan_bounds) is not PlanBounds:
            raise ArtifactValidationError("plan_bounds is invalid")
        if self.partial_result is not None and type(self.partial_result) is not PartialArtifactResult:
            raise ArtifactValidationError("partial_result is invalid")
        if self.active_alternative_id is not None:
            _text(self.active_alternative_id, "active_alternative_id", 200)
        for field in ('resource_ceiling_ref', 'resource_principal_id'):
            if getattr(self, field) is not None:
                _text(getattr(self, field), field, 500)


@dataclass(frozen=True, slots=True)
class ExecutionProgressEvent:
    execution_id: str
    sequence: int
    event_type: str
    state: str
    occurred_at: datetime
    step_id: str | None = None
    payload: tuple[tuple[str, object], ...] = ()

    def __post_init__(self) -> None:
        _text(self.execution_id, "execution_id", 200)
        if type(self.sequence) is not int or self.sequence <= 0:
            raise ArtifactValidationError("progress sequence must be positive")
        _text(self.event_type, "event_type", 200); _text(self.state, "state", 100)
        _time(self.occurred_at, "occurred_at")


@dataclass(frozen=True, slots=True)
class ExecutionProgressCursor:
    execution_id: str
    consumer_id: str
    last_sequence: int
    updated_at: datetime

    def __post_init__(self) -> None:
        _text(self.execution_id, "execution_id", 200); _text(self.consumer_id, "consumer_id", 200)
        if type(self.last_sequence) is not int or self.last_sequence < 0:
            raise ArtifactValidationError("last_sequence is invalid")
        _time(self.updated_at, "updated_at")


@dataclass(frozen=True, slots=True)
class ExecutionReceipt:
    receipt_id: str
    execution_id: str
    step_id: str
    capability_id: str
    capability_version: str
    parameters_hash: str
    input_hashes: tuple[str, ...]
    output_refs: tuple[ArtifactRef, ...]
    outcome: str
    started_at: datetime
    finished_at: datetime

    def __post_init__(self) -> None:
        for name in ("receipt_id", "execution_id", "step_id", "capability_id", "capability_version", "parameters_hash"):
            _text(getattr(self, name), name, 500)
        _string_tuple(self.input_hashes, "input_hashes")
        if type(self.output_refs) is not tuple or any(type(item) is not ArtifactRef for item in self.output_refs):
            raise ArtifactValidationError("receipt output refs are invalid")
        if self.outcome not in {"APPLIED", "PARTIAL", "FAILED", "UNKNOWN"}:
            raise ArtifactValidationError("receipt outcome is closed")
        if _time(self.finished_at, "finished_at") < _time(self.started_at, "started_at"):
            raise ArtifactValidationError("receipt time order is invalid")


class QualityDecision(str, Enum):
    ACCEPT = "ACCEPT"
    REJECT = "REJECT"
    PARTIAL = "PARTIAL"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True, slots=True)
class QualityReport:
    """Closed report identifying exact artifact revision and verifier version."""
    artifact_ref: ArtifactRef
    verifier: str
    dimensions: tuple[tuple[str, float], ...]
    decision: QualityDecision
    evidence_refs: tuple[str, ...]
    missing_effects: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.artifact_ref) is not ArtifactRef:
            raise ArtifactValidationError("artifact_ref is required")
        _text(self.verifier, "verifier", 300)
        if "@" not in self.verifier:
            raise ArtifactValidationError("verifier must identify exact id and version")
        if type(self.dimensions) is not tuple or tuple(sorted(self.dimensions)) != self.dimensions:
            raise ArtifactValidationError("dimensions must be canonical")
        for name, value in self.dimensions:
            if type(value) is not float or not 0.0 <= value <= 1.0:
                raise ArtifactValidationError("quality dimension is invalid")
        if type(self.decision) is not QualityDecision:
            raise ArtifactValidationError("quality decision is closed")
        _string_tuple(self.evidence_refs, "evidence_refs")
        _string_tuple(self.missing_effects, "missing_effects", canonical=True)
        _string_tuple(self.limitations, "limitations")


@dataclass(frozen=True, slots=True)
class ArtifactProvenanceEdge:
    edge_id: str
    inputs: tuple[ArtifactRef, ...]
    output: ArtifactRef
    capability: str
    parameters_hash: str
    receipt_ref: str
    loss_declaration: str
    region_map_ref: str | None = None

    def __post_init__(self) -> None:
        for name in ("edge_id", "capability", "parameters_hash", "receipt_ref", "loss_declaration"):
            _text(getattr(self, name), name, 500)
        if type(self.inputs) is not tuple or not self.inputs or any(type(item) is not ArtifactRef for item in self.inputs):
            raise ArtifactValidationError("provenance inputs are invalid")
        if type(self.output) is not ArtifactRef or self.output in self.inputs:
            raise ArtifactValidationError("provenance output must be a distinct artifact")
        if tuple(self.output.parent_refs) != self.inputs:
            raise ArtifactValidationError("derived artifact parent refs must equal provenance inputs")


@dataclass(frozen=True, slots=True)
class PartialArtifactResult:
    satisfied_effects: tuple[str, ...]
    missing_effects: tuple[str, ...]
    quality_scores: tuple[tuple[str, float], ...]
    limitations: tuple[str, ...]
    artifact_refs: tuple[ArtifactRef, ...]

    def __post_init__(self) -> None:
        _string_tuple(self.satisfied_effects, "satisfied_effects", canonical=True)
        _string_tuple(self.missing_effects, "missing_effects", canonical=True)
        _string_tuple(self.limitations, "limitations")
        if type(self.quality_scores) is not tuple or tuple(sorted(self.quality_scores)) != self.quality_scores:
            raise ArtifactValidationError("partial quality_scores must be canonical")
        for name, value in self.quality_scores:
            _text(name, "partial quality dimension", 200)
            if type(value) is not float or not 0.0 <= value <= 1.0:
                raise ArtifactValidationError("partial quality score is invalid")
        if type(self.artifact_refs) is not tuple or any(type(item) is not ArtifactRef for item in self.artifact_refs):
            raise ArtifactValidationError("partial artifact refs are invalid")


class TransformIntentState(str, Enum):
    PERSISTED = "PERSISTED"
    APPLIED = "APPLIED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class TransformIntent:
    intent_id: str
    execution_id: str
    step_id: str
    owner_scope: str
    capability_id: str
    capability_version: str
    parameters_hash: str
    input_refs: tuple[ArtifactRef, ...]
    attempt: int
    state: TransformIntentState
    created_at: datetime
    updated_at: datetime
    output_refs: tuple[ArtifactRef, ...] = ()
    error_code: str | None = None

    def __post_init__(self) -> None:
        for name in ("intent_id", "execution_id", "step_id", "owner_scope",
                     "capability_id", "capability_version", "parameters_hash"):
            _text(getattr(self, name), name, 500)
        if type(self.input_refs) is not tuple or not self.input_refs or any(type(item) is not ArtifactRef for item in self.input_refs):
            raise ArtifactValidationError("transform intent inputs are invalid")
        if type(self.attempt) is not int or self.attempt <= 0 or type(self.state) is not TransformIntentState:
            raise ArtifactValidationError("transform intent attempt/state is invalid")
        if type(self.output_refs) is not tuple or any(type(item) is not ArtifactRef for item in self.output_refs):
            raise ArtifactValidationError("transform intent outputs are invalid")
        _time(self.created_at, "created_at"); _time(self.updated_at, "updated_at")


@dataclass(frozen=True, slots=True)
class TransformEffectResult:
    content: bytes
    output_contracts: tuple[str, ...]
    region_map_ref: str | None = None

    def __post_init__(self) -> None:
        if type(self.content) is not bytes:
            raise ArtifactValidationError("transform content must be immutable bytes")
        _string_tuple(self.output_contracts, "output_contracts", canonical=True)
        if self.region_map_ref is not None:
            _text(self.region_map_ref, "region_map_ref", 500)


class WorkerCheckpointState(str, Enum):
    CLAIMED = "CLAIMED"
    RUNNING = "RUNNING"
    WAITING = "WAITING"
    RECONCILING = "RECONCILING"
    TERMINAL = "TERMINAL"


@dataclass(frozen=True, slots=True)
class ArtifactExecutionClaim:
    claim_id: str
    execution_id: str
    owner_scope: str
    worker_id: str
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    attempt: int
    claimed_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        for name in ("claim_id", "execution_id", "owner_scope", "worker_id"):
            _text(getattr(self, name), name, 200)
        for name in ("activation_epoch", "lease_epoch", "fencing_token", "attempt"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ArtifactValidationError(f"{name} must be positive")
        if _time(self.expires_at, "expires_at") <= _time(self.claimed_at, "claimed_at"):
            raise ArtifactValidationError("claim expiry must follow claim time")

    def active(self, now: datetime) -> bool:
        return _time(now, "now") < _time(self.expires_at, "expires_at")


@dataclass(frozen=True, slots=True)
class ArtifactWorkerCheckpoint:
    checkpoint_id: str
    execution_id: str
    owner_scope: str
    claim_id: str
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    execution_progress_sequence: int
    state: WorkerCheckpointState
    completed_step_ids: tuple[str, ...]
    receipt_refs: tuple[str, ...]
    provenance_refs: tuple[str, ...]
    quality_report_refs: tuple[str, ...]
    unknown_receipt_refs: tuple[str, ...]
    retry_count: int
    alternative_count: int
    no_improvement_count: int
    wait_reason: str | None
    checkpoint_hash: str
    updated_at: datetime

    def __post_init__(self) -> None:
        for name in ("checkpoint_id", "execution_id", "owner_scope", "claim_id"):
            _text(getattr(self, name), name, 200)
        for name in ("activation_epoch", "lease_epoch", "fencing_token"):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise ArtifactValidationError(f"{name} must be positive")
        for name in ("execution_progress_sequence", "retry_count", "alternative_count",
                     "no_improvement_count"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ArtifactValidationError(f"{name} is invalid")
        if type(self.state) is not WorkerCheckpointState:
            raise ArtifactValidationError("checkpoint state is closed")
        for name in ("completed_step_ids", "receipt_refs", "provenance_refs",
                     "quality_report_refs", "unknown_receipt_refs"):
            _string_tuple(getattr(self, name), name, canonical=True)
        _time(self.updated_at, "updated_at")
        if self.checkpoint_hash != canonical_hash(self.hash_material()):
            raise ArtifactValidationError("worker checkpoint hash mismatch")

    def hash_material(self) -> dict[str, object]:
        return {"checkpoint_id": self.checkpoint_id, "execution_id": self.execution_id,
                "owner_scope": self.owner_scope, "claim_id": self.claim_id,
                "activation_epoch": self.activation_epoch, "lease_epoch": self.lease_epoch,
                "fencing_token": self.fencing_token,
                "execution_progress_sequence": self.execution_progress_sequence,
                "state": self.state.value, "completed_step_ids": list(self.completed_step_ids),
                "receipt_refs": list(self.receipt_refs),
                "provenance_refs": list(self.provenance_refs),
                "quality_report_refs": list(self.quality_report_refs),
                "unknown_receipt_refs": list(self.unknown_receipt_refs),
                "retry_count": self.retry_count, "alternative_count": self.alternative_count,
                "no_improvement_count": self.no_improvement_count,
                "wait_reason": self.wait_reason,
                "updated_at": self.updated_at.astimezone(timezone.utc).isoformat()}

    @classmethod
    def create(cls, **values: object) -> ArtifactWorkerCheckpoint:
        material = dict(values)
        material.pop("checkpoint_hash", None)
        probe = {"checkpoint_id": material["checkpoint_id"],
                 "execution_id": material["execution_id"], "owner_scope": material["owner_scope"],
                 "claim_id": material["claim_id"], "activation_epoch": material["activation_epoch"],
                 "lease_epoch": material["lease_epoch"], "fencing_token": material["fencing_token"],
                 "execution_progress_sequence": material["execution_progress_sequence"],
                 "state": material["state"].value, "completed_step_ids": list(material["completed_step_ids"]),
                 "receipt_refs": list(material["receipt_refs"]),
                 "provenance_refs": list(material["provenance_refs"]),
                 "quality_report_refs": list(material["quality_report_refs"]),
                 "unknown_receipt_refs": list(material["unknown_receipt_refs"]),
                 "retry_count": material["retry_count"], "alternative_count": material["alternative_count"],
                 "no_improvement_count": material["no_improvement_count"],
                 "wait_reason": material["wait_reason"],
                 "updated_at": material["updated_at"].astimezone(timezone.utc).isoformat()}
        return cls(**material, checkpoint_hash=canonical_hash(probe))  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class UnknownEffectReconciliation:
    receipt_ref: str
    execution_id: str
    step_id: str
    outcome: str
    authoritative_evidence_ref: str
    evidence_hash: str
    reconciled_at: datetime

    def __post_init__(self) -> None:
        for name in ("receipt_ref", "execution_id", "step_id", "authoritative_evidence_ref", "evidence_hash"):
            _text(getattr(self, name), name, 500)
        if self.outcome not in {"APPLIED", "CONFIRMED_NOT_APPLIED", "UNKNOWN"}:
            raise ArtifactValidationError("reconciliation outcome is closed")
        _time(self.reconciled_at, "reconciled_at")
