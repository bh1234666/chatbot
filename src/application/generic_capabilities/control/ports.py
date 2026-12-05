"""Typed existing-owner ports consumed by F4; no owner implementation lives here."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from src.domain.generic_capabilities.control import (
    CapabilityCompletionEvidenceMap, CancelAcknowledgement, CancelRequest,
    CancelScope, CancellationWatermark, CumulativeBudgetBinding,
    NestedReservationBinding, ResourceUsageDelta,
)
from src.domain.generic_capabilities.control.model import CancelScopeState


class BudgetControlPort(Protocol):
    """CMP-08 remains the sole cumulative budget ledger owner."""

    def current_binding(self, budget_binding_ref: str) -> CumulativeBudgetBinding | None: ...
    def reserve(self, *, expected: CumulativeBudgetBinding,
                usage: ResourceUsageDelta) -> str: ...
    def consume(self, *, expected: CumulativeBudgetBinding,
                reservation_ref: str, usage: ResourceUsageDelta) -> str: ...
    def reserve_nested(self, *, expected: CumulativeBudgetBinding,
                       reservation: NestedReservationBinding) -> str: ...
    def release_nested(self, *, expected: CumulativeBudgetBinding,
                       reservation_ref: str) -> str: ...
    def consume_nested_and_rollup(self, *, expected: CumulativeBudgetBinding,
                                  reservation: NestedReservationBinding,
                                  actual_usage: ResourceUsageDelta) -> str: ...
    def task_resources_closed(self, task_id: str,
                              fence: CancellationWatermark) -> bool: ...


class CancellationRepositoryPort(Protocol):
    """CMP-02 owns CancelScope, watermarks and acknowledgement records."""

    def current_watermark(self, task_id: str) -> CancellationWatermark | None: ...
    def active_targets(self, *, task_id: str, cause: str,
                       fence: CancellationWatermark
                       ) -> tuple[tuple[str, str], ...]: ...
    def claim_request(self, request: CancelRequest, scope: CancelScope) -> CancelScope: ...
    def transition(self, *, expected: CancelScope,
                   target: CancelScopeState,
                   reconciliation_ref: str | None = None) -> CancelScope: ...
    def append_acknowledgement(self, *, expected: CancelScope,
                               acknowledgement: CancelAcknowledgement
                               ) -> CancelAcknowledgement: ...
    def bind_reconciliation(self, *, expected: CancelScope,
                            acknowledgements: tuple[CancelAcknowledgement, ...]) -> str: ...
    def has_open_scope(self, task_id: str,
                       fence: CancellationWatermark) -> bool: ...


class TargetCancellationPort(Protocol):
    def cancel(self, *, target_ref: str,
               request: CancelRequest) -> CancelAcknowledgement: ...


class MailboxCancellationPort(TargetCancellationPort, Protocol):
    """RUNTIME-V5-PORT-MAILBOX / CMP-02."""


class ModelCancellationPort(TargetCancellationPort, Protocol):
    """RUNTIME-V5-PORT-MODEL-TURN / CMP-05."""


@dataclass(frozen=True, slots=True)
class InvocationCancellationContext:
    invocation_id: str
    owner_scope: str
    invocation_revision: int
    fence: CancellationWatermark
    targets: tuple[tuple[str, str], ...]


class CapabilityCancellationPort(TargetCancellationPort, Protocol):
    """API-307 invocation owner / CMP-04."""

    def read_cancel_context(self, invocation_id: str
                            ) -> InvocationCancellationContext | None: ...


class HelperCancellationPort(TargetCancellationPort, Protocol):
    """RUNTIME-V5-PORT-HELPER / CMP-03."""


class ProcessCancellationPort(TargetCancellationPort, Protocol):
    """GENCAP-PROCESS-001 / CMP-06."""


class ProviderCancellationPort(TargetCancellationPort, Protocol):
    """GENCAP-PROVIDER-001 / CMP-05."""


class CompletionEvaluationPort(Protocol):
    """RUNTIME-V5-PORT-EVALUATOR / CMP-02 validates, but never fabricates, proof."""

    def validate_completion_proof(self, evidence: CapabilityCompletionEvidenceMap,
                                  fence: CancellationWatermark) -> bool: ...


class EvidenceOutputOwnerPort(Protocol):
    """CMP-11 resolves current evidence and validated outputs under the exact fence."""
    def current_evidence_refs(self, *, task_id: str, owner_scope: str,
                              fence: CancellationWatermark) -> tuple[str, ...]: ...
    def current_validated_output_refs(self, *, task_id: str, owner_scope: str,
                                      fence: CancellationWatermark) -> tuple[str, ...]: ...


class EffectInventoryOwnerPort(Protocol):
    """CMP-04 returns the complete current effect inventory and closed outcomes."""
    def current_effect_outcomes(self, *, task_id: str,
                                fence: CancellationWatermark
                                ) -> tuple[tuple[str, str], ...]: ...


class Api307AuthorityPort(Protocol):
    """CMP-10 authority decision; F4 stores no policy."""

    def authorize_cancel(self, *, principal_ref: str, csrf_token: str,
                         invocation_id: str, idempotency_key: str) -> bool: ...


class ControlObservationPort(Protocol):
    def emit(self, event_type: str,
             attributes: tuple[tuple[str, str], ...]) -> None: ...
