"""Artifact workflow ports; persistence is supplied by shared composition."""

from __future__ import annotations

from datetime import datetime
from typing import Mapping, Protocol

from src.domain.artifacts import (
    ArtifactExecution, ArtifactExecutionClaim, ArtifactProvenanceEdge, ArtifactRef,
    ArtifactWorkerCheckpoint, AuthorizationDecision,
    CapabilityTransformationPlanProposal, ExecutionProgressCursor, ExecutionProgressEvent,
    ExecutionReceipt, GoalSpec, InspectionRecord, QualityReport, TransformationStep,
    TransformIntent, UnknownEffectReconciliation,
)
from src.domain.capabilities import CapabilityCatalogSnapshot, CapabilityManifest


class LocalDerivationNotApplied(RuntimeError):
    """Local-only transformer failed before returning bytes to the Artifact owner.

    This is not evidence about network or other externally visible effects.
    The owner may accept it only before put_derived for LOCAL_DERIVATION/NONE.
    """


class LocalDerivationNoText(LocalDerivationNotApplied):
    """A completed local OCR observation found no text, without a derived output."""


class ExternalReadDerivationNoText(RuntimeError):
    """A completed external read returned typed empty text, before derived writes.

    Content disclosure did occur. This proves only that no derived Artifact
    was produced; it does not claim that no external request was applied.
    """


class ArtifactContentPort(Protocol):
    """Artifact owner boundary; derived writes are idempotently owned by persisted intent."""
    def read_immutable(self, artifact: ArtifactRef, *, byte_limit: int,
                       deadline: datetime) -> bytes: ...
    def put_derived(self, *, owner_scope: str, parents: tuple[ArtifactRef, ...],
                    content: bytes, media_claims: tuple[str, ...], labels: tuple[tuple[str, str], ...],
                    expected_hash: str) -> ArtifactRef: ...
    def find_derived_by_intent(self, *, owner_scope: str,
                               intent_id: str) -> ArtifactRef | None: ...


class ArtifactInspectionPort(Protocol):
    def inspect(self, *, artifact: ArtifactRef, requested_signals: tuple[str, ...],
                catalog: CapabilityCatalogSnapshot, byte_limit: int,
                deadline: datetime) -> InspectionRecord: ...


class InspectionBudgetPort(Protocol):
    """Consumes a durable named budget before any artifact bytes are inspected."""
    def consume(self, *, budget_ref: str, owner_scope: str, requested_bytes: int,
                deadline: datetime) -> int: ...


class TransformationPlannerPort(Protocol):
    def propose(self, *, artifact: ArtifactRef, goal: GoalSpec, inspection: InspectionRecord,
                catalog: CapabilityCatalogSnapshot,
                proposal_id: str, deadline: datetime,
                cost_ceiling: int) -> CapabilityTransformationPlanProposal: ...


class PolicyAuthorizationPort(Protocol):
    """Security-owner implementation; capability manifests never implement this port."""
    def authorize_artifact_plan(self, *, proposal: CapabilityTransformationPlanProposal,
                                principal_id: str, owner_scope: str,
                                policy_context_ref: str, now: datetime) -> AuthorizationDecision: ...


class ResourceLeasePort(Protocol):
    """Resource-owner implementation; values remain opaque to V5-B."""
    def validate_artifact_ceiling(self, *, resource_ceiling_ref: str,
                                  authorization: AuthorizationDecision,
                                  proposal: CapabilityTransformationPlanProposal) -> None: ...
    def acquire_artifact_step(self, *, execution_id: str, step: TransformationStep,
                              owner_scope: str, capability: CapabilityManifest,
                              deadline: datetime) -> object: ...
    def release_artifact_step(self, lease: object) -> None: ...
    def revalidate_artifact_step(self, lease: object, *, deadline: datetime) -> datetime: ...
    def close_artifact_execution(self, *, execution_id: str, owner_scope: str) -> None: ...
    def validate_artifact_commit(self, transaction: object, *, execution_id: str, owner_scope: str) -> None: ...


class ArtifactWorkflowTransactionPort(Protocol):
    """Shared persistence owner supplies atomic storage; V5-B creates no private schema."""
    def inspection(self, inspection_id: str, *, owner_scope: str) -> InspectionRecord | None: ...
    def save_inspection(self, inspection: InspectionRecord) -> None: ...
    def proposal(self, proposal_id: str, *, owner_scope: str) -> CapabilityTransformationPlanProposal | None: ...
    def save_proposal(self, proposal: CapabilityTransformationPlanProposal, *, owner_scope: str) -> None: ...
    def authorization(self, authorization_id: str, *, owner_scope: str) -> AuthorizationDecision | None: ...
    def save_authorization(self, decision: AuthorizationDecision) -> None: ...
    def compare_and_save_authorization(self, *, proposal_id: str, owner_scope: str,
                                       expected_revision: int, expected_hash: str,
                                       decision: AuthorizationDecision) -> bool: ...
    def execution(self, execution_id: str, *, owner_scope: str) -> ArtifactExecution | None: ...
    def save_execution(self, execution: ArtifactExecution) -> None: ...
    def compare_and_start_execution(self, *, authorization_id: str, owner_scope: str,
                                    expected_revision: int, expected_hash: str,
                                    execution: ArtifactExecution,
                                    event: ExecutionProgressEvent,
                                    cursor: ExecutionProgressCursor) -> bool: ...
    def append_progress(self, event: ExecutionProgressEvent) -> None: ...
    def save_cursor(self, cursor: ExecutionProgressCursor) -> None: ...
    def append_receipt(self, receipt: ExecutionReceipt) -> None: ...
    def append_quality(self, report: QualityReport, *, execution_id: str) -> str: ...
    def append_provenance(self, edge: ArtifactProvenanceEdge) -> None: ...
    def transform_intent(self, intent_id: str, *, owner_scope: str) -> TransformIntent | None: ...
    def has_transform_intents(self, execution_id: str, *, owner_scope: str) -> bool: ...
    def save_transform_intent(self, intent: TransformIntent) -> None: ...
    def commit(self) -> None: ...


class ArtifactWorkflowUnitOfWorkPort(Protocol):
    def __enter__(self) -> ArtifactWorkflowTransactionPort: ...
    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool | None: ...


class ArtifactExecutionPort(Protocol):
    def start(self, *, authorization: AuthorizationDecision,
              proposal: CapabilityTransformationPlanProposal,
              resource_ceiling_ref: str, execution_id: str,
              consumer_id: str, now: datetime) -> tuple[ArtifactExecution, ExecutionProgressCursor]: ...
    def execute_next(self, *, execution_id: str, owner_scope: str,
                     now: datetime) -> ArtifactExecution: ...
    def terminate(self, *, execution_id: str, owner_scope: str,
                  state: object, reason: str, now: datetime,
                  require_undispatched: bool = False) -> ArtifactExecution: ...
    def record_no_improvement(self, *, execution_id: str, owner_scope: str,
                              now: datetime) -> ArtifactExecution: ...


class QualityVerificationPort(Protocol):
    def verify(self, *, artifact: ArtifactRef, goal: GoalSpec,
               verifier: TransformationStep, deadline: datetime) -> QualityReport: ...


class ArtifactProvenancePort(Protocol):
    def record(self, edge: ArtifactProvenanceEdge) -> None: ...


class ProgressObservationPort(Protocol):
    def publish(self, event: ExecutionProgressEvent) -> None: ...
    def read(self, *, execution_id: str, owner_scope: str,
             cursor: ExecutionProgressCursor, limit: int) -> tuple[ExecutionProgressEvent, ...]: ...


class ArtifactObservationPort(Protocol):
    def emit(self, fields: Mapping[str, str | int | bool]) -> None: ...


class ArtifactWorkerStatePort(Protocol):
    """Durable owner-scoped claim/checkpoint boundary supplied by shared persistence."""
    def claim_authorized(self, *, owner_scope: str, worker_id: str, now: datetime,
                         lease_seconds: int) -> tuple[ArtifactExecutionClaim, ArtifactExecution] | None: ...
    def renew_claim(self, claim: ArtifactExecutionClaim, *, expected_fencing_token: int,
                    now: datetime, lease_seconds: int) -> ArtifactExecutionClaim: ...
    def checkpoint(self, *, execution_id: str, owner_scope: str) -> ArtifactWorkerCheckpoint | None: ...
    def commit_checkpoint(self, checkpoint: ArtifactWorkerCheckpoint,
                          *, expected_fencing_token: int) -> None: ...
    def release_claim(self, claim: ArtifactExecutionClaim,
                      *, expected_fencing_token: int) -> None: ...
    def recoverable(self, *, owner_scope: str, now: datetime,
                    limit: int) -> tuple[ArtifactExecution, ...]: ...
    def unknown_receipts(self, *, execution_id: str,
                         owner_scope: str) -> tuple[ExecutionReceipt, ...]: ...
    def commit_reconciliation(self, reconciliation: UnknownEffectReconciliation,
                              *, expected_fencing_token: int) -> None: ...


class ArtifactUnknownReconciliationPort(Protocol):
    """Read-only authoritative observation; it never retries or applies an effect."""
    def reconcile(self, receipt: ExecutionReceipt, *, owner_scope: str,
                  deadline: datetime) -> UnknownEffectReconciliation: ...


class ArtifactWorkerReadinessPort(Protocol):
    def readiness(self) -> Mapping[str, object]: ...
