"""CMP-02 dependency contracts; persistence and shared integration are external."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from src.domain.operations import (
    OperationAggregate, OperationAtomicCommit, OperationCommitResult,
    OperationEvent, OperationEventDraft, OperationIdempotencyDecision,
    OperationPrincipal, OperationReceipt, TrustedProducerAttestation,
)


class OperationUnitOfWorkPort(Protocol):
    """Authoritative rollback-on-failure operation transaction.

    ``commit`` MUST atomically validate all read/CAS guards, persist every
    replacement, exact idempotent response, bounded audit and ordered CTR-EVENT-01 event,
    allocate global event ids, update projections, and enqueue every raw fact.
    Receipt, sequence, idempotency, attestation, outbox, or projection failure
    rolls back the complete command. The adapter MUST independently validate
    trusted-producer attestations; values supplied by CMP-02 are not self-proof.
    """

    def operation(self, operation_id: str) -> OperationAggregate | None: ...
    def idempotency(self, principal: OperationPrincipal,
                    idempotency_key: str) -> OperationIdempotencyDecision | None: ...
    def events(self, *, principal: OperationPrincipal, stream_id: str,
               after_event_id: int, limit: int) -> tuple[OperationEvent, ...]: ...
    def commit(self, value: OperationAtomicCommit) -> OperationCommitResult: ...


class TrustedOriginPort(Protocol):
    """CMP-11-owned trust authority; CMP-02 cannot attest itself."""

    def attest(self, *, event: OperationEventDraft,
               receipt: OperationReceipt | None) -> TrustedProducerAttestation: ...


class ClockPort(Protocol):
    def now(self) -> datetime: ...


class OperationAuditPort(Protocol):
    """Non-authoritative bounded observability; no content or secrets."""

    def record(self, event_type: str, principal: OperationPrincipal,
               attributes: tuple[tuple[str, str], ...]) -> None: ...
