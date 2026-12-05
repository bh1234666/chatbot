"""F2 owner and dependency ports. Concrete CMP/F1/F3/F4 composition is deferred."""
from __future__ import annotations
from datetime import datetime
from typing import Mapping, Protocol
from src.domain.generic_capabilities.invocation import (
    ArtifactResultSetBinding, CapabilityAttempt, CapabilityAuthorityBinding,
    CapabilityDispatchIntent, CapabilityInvocation, CapabilityInvocationProposal,
    CapabilityResult, CapabilityValidationDecision, CatalogInvocationBinding,
    EffectIntentBinding, EffectReceiptBinding, EffectReconciliationBinding, ToolObservationV2,
)

DDL_OBJECTS = (
    "generic_capability_validations", "generic_capability_invocations",
    "generic_capability_attempts", "generic_capability_results",
    "idx_generic_capability_invocations_claim", "generic_artifact_result_sets",
    "generic_artifact_result_set_members",
)


class CatalogViewPort(Protocol):
    """Typed F1 input; F2 never constructs a catalog or CapabilityView."""
    def resolve_invocation_binding(self, *, view_fingerprint: str, capability_id: str,
                                   capability_version: str,
                                   input_schema_hash: str) -> CatalogInvocationBinding | None: ...


class CanonicalSchemaValidationPort(Protocol):
    def validate_and_default(self, *, schema_hash: str, arguments_ref: str,
                             arguments_hash: str) -> tuple[str, str, tuple[str, ...]]: ...
    def validate_result(self, *, schema_hash: str, result: CapabilityResult) -> tuple[str, ...]: ...


class AuthorityBudgetPort(Protocol):
    def authorize(self, *, validation: CapabilityValidationDecision, principal_ref: str,
                  policy_snapshot_ref: str, budget_snapshot_ref: str,
                  requested_effect_hash: str, idempotency_key: str,
                  now: datetime) -> CapabilityAuthorityBinding: ...


class DispatchSchedulePort(Protocol):
    """F3 scheduling only; this F2 call does not invoke a plugin or provider."""
    def schedule(self, intent: CapabilityDispatchIntent) -> str: ...


class ArtifactResultSetOwnerPort(Protocol):
    def validate_and_publish(self, value: ArtifactResultSetBinding) -> str: ...


class EffectOwnerPort(Protocol):
    def reconcile(self, value: EffectReconciliationBinding) -> EffectReceiptBinding: ...


class ToolObservationAdmissionPort(Protocol):
    def admit(self, value: ToolObservationV2) -> str: ...


class InvocationRepositoryPort(Protocol):
    """Interface for the seven declared DDL objects; F2 supplies no SQLite implementation."""
    ddl_objects: tuple[str, ...]
    def save_validation(self, proposal: CapabilityInvocationProposal,
                        decision: CapabilityValidationDecision) -> None: ...
    def validation(self, validation_id: str) -> tuple[CapabilityInvocationProposal,
                                                       CapabilityValidationDecision] | None: ...
    def save_authority(self, value: CapabilityAuthorityBinding) -> None: ...
    def authority(self, authority_ref: str) -> CapabilityAuthorityBinding | None: ...
    def claim_dispatch_idempotency(self, *, owner_scope: str, validation_id: str,
                                   authority_decision_ref: str, idempotency_key: str,
                                   request_hash: str, invocation_id: str
                                   ) -> CapabilityDispatchIntent | None: ...
    def bind_dispatch_idempotency(self, *, owner_scope: str, validation_id: str,
                                  authority_decision_ref: str, idempotency_key: str,
                                  request_hash: str,
                                  intent: CapabilityDispatchIntent) -> None: ...
    def commit_dispatch(self, invocation: CapabilityInvocation, intent: CapabilityDispatchIntent,
                        attempt: CapabilityAttempt, effect: EffectIntentBinding | None) -> None: ...
    def invocation(self, invocation_id: str) -> CapabilityInvocation | None: ...
    def intent(self, invocation_id: str) -> CapabilityDispatchIntent | None: ...
    def save_invocation(self, value: CapabilityInvocation) -> None: ...
    def save_result(self, value: CapabilityResult,
                    artifact_set: ArtifactResultSetBinding | None,
                    artifact_publication_ref: str | None) -> None: ...
    def result(self, result_id: str) -> CapabilityResult | None: ...
    def receipt(self, invocation_id: str, receipt_id: str) -> Mapping[str, object] | None: ...
    def effect_receipt(self, invocation_id: str,
                       receipt_ref: str) -> EffectReceiptBinding | None: ...
    def progress(self, invocation_id: str) -> tuple[tuple[Mapping[str, object], ...], str | None]: ...
    def errors(self, invocation_id: str) -> tuple[Mapping[str, object], ...]: ...
    def save_observation(self, value: ToolObservationV2) -> None: ...
    def save_reconciliation(self, value: EffectReconciliationBinding,
                            receipt: EffectReceiptBinding,
                            invocation: CapabilityInvocation) -> None: ...


class CapabilityInvocationPort(Protocol):
    def validate(self, proposal: CapabilityInvocationProposal, *, now: datetime) -> CapabilityValidationDecision: ...
    def authorize(self, *, validation_id: str, principal_ref: str, policy_snapshot_ref: str,
                  budget_snapshot_ref: str, requested_effect_hash: str,
                  now: datetime) -> CapabilityAuthorityBinding: ...
    def commit_dispatch(self, *, validation_id: str, authority_decision_ref: str,
                        invocation_id: str, intent_id: str, attempt_id: str,
                        idempotency_key: str, task_revision: int, activation_epoch: int,
                        lease_epoch: int, fencing_token: int, cancellation_watermark: int,
                        now: datetime) -> CapabilityDispatchIntent: ...
    def admit_result(self, *, invocation_id: str, result: CapabilityResult,
                     artifact_set: ArtifactResultSetBinding | None,
                     now: datetime) -> ToolObservationV2: ...
    def reconcile_effect(self, value: EffectReconciliationBinding, *,
                         invocation_id: str, now: datetime) -> EffectReceiptBinding: ...


class InvocationReadinessPort(Protocol):
    def readiness(self) -> Mapping[str, object]: ...
