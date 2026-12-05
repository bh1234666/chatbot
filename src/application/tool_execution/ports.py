"""Dependency ports for CMP-04; implementations are owned by other components."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from src.domain.tool_execution.model import (
    BuildIndexRequest, BuildIndexResponse, CitationRequest, CitationResponse,
    DomainQueryRequest, DomainQueryResponse, OwnedProcessIdentity, ResourceLease,
    RetrievalSourceFeedEvent, ToolAtomicCommit, ToolExecutionIntent, ToolPrincipal,
    ToolReceipt,
)


class ToolExecutionUnitOfWorkPort(Protocol):
    """One commit atomically applies CAS/idempotency/audit/event/receipt/outbox.

    Implementations MUST roll back every staged fact when any validation, CAS,
    idempotency, event-order, receipt, or outbox write fails.
    """

    def intent(self, operation_id: str) -> ToolExecutionIntent | None: ...
    def intent_by_idempotency(self, principal: ToolPrincipal, idempotency_key: str) -> ToolExecutionIntent | None: ...
    def commit(self, value: ToolAtomicCommit) -> None: ...


class ToolAuthorizationPort(Protocol):
    def authorize_tool(self, principal: ToolPrincipal, tool_id: str, action: str,
                       domain_id: str) -> None: ...
    def authoritative_source_classification(self, principal: ToolPrincipal, source_id: str,
                                            source_version: int, domain_id: str) -> str: ...
    def authorize_domains(self, principal: ToolPrincipal, domains: tuple[str, ...]) -> tuple[str, ...]: ...
    def authorize_citation(self, principal: ToolPrincipal, citation_id: str) -> None: ...


class ResourceLeasePort(Protocol):
    def acquire(self, *, resource_id: str, holder_id: str, prior_activation_epoch: int,
                prior_lease_epoch: int, prior_fencing_token: int,
                deadline_at: datetime) -> ResourceLease: ...


class ToolEffectPort(Protocol):
    """Real provider effects are invoked only by an explicitly supervised runtime adapter."""

    def invoke(self, intent: ToolExecutionIntent) -> ToolReceipt: ...
    def cancel(self, intent: ToolExecutionIntent) -> ToolReceipt: ...
    def reconcile(self, intent: ToolExecutionIntent) -> ToolReceipt: ...


class RetrievalToolPort(Protocol):
    """Spec-only CMP-07 boundary; no provider/storage implementation is integrated here."""

    def schedule_explicit_build(self, principal: ToolPrincipal,
                                request: BuildIndexRequest) -> BuildIndexResponse: ...
    def domain_query(self, principal: ToolPrincipal,
                     request: DomainQueryRequest) -> DomainQueryResponse: ...
    def explain_citation(self, principal: ToolPrincipal,
                         request: CitationRequest) -> CitationResponse: ...


class RetrievalSourceFeedPort(Protocol):
    def publish(self, event: RetrievalSourceFeedEvent) -> str: ...


class ClockPort(Protocol):
    def now(self) -> datetime: ...


class AuditPort(Protocol):
    def record(self, event_type: str, principal: ToolPrincipal,
               attributes: tuple[tuple[str, str], ...]) -> None: ...


class HelperPort(Protocol):
    """Declaration only. CMP-03 wiring is proposal-only in this authorization."""

    def submit(self, operation_id: str, request_hash: str) -> str: ...


class OwnedProcessPort(Protocol):
    """CTR-PROCESS-01 boundary; adapters must compare the complete identity."""

    def prepared_identity(self, intent: ToolExecutionIntent) -> OwnedProcessIdentity | None: ...
    def observe(self, expected: OwnedProcessIdentity) -> OwnedProcessIdentity | None: ...
    def stop_owned(self, expected: OwnedProcessIdentity) -> str: ...
