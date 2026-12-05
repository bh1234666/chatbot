"""Closed application inputs and outputs for RetrievalIndexMaintenance."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from src.domain.retrieval import (Candidate, Guard, MemoryTreeIdentity, Principal, QuerySpec,
                                  RetrievalEvent, SourceKind, exact_int, exact_string)


@dataclass(frozen=True, slots=True)
class MutationContext:
    principal: Principal
    idempotency_key: str
    correlation_id: str
    requested_resource_id: str
    guard: Guard

    def __post_init__(self) -> None:
        if type(self.principal) is not Principal or type(self.guard) is not Guard:
            raise TypeError("mutation principal and guard must use declared types")
        exact_string(self.idempotency_key, "idempotency_key")
        exact_string(self.correlation_id, "correlation_id")
        exact_string(self.requested_resource_id, "requested_resource_id")


@dataclass(frozen=True, slots=True)
class RegisterSourceCommand:
    context: MutationContext
    source_kind: SourceKind
    source_ref: str
    source_version: int
    domain_id: str
    content_hash: str
    byte_count: int
    mime: str
    estimated_tokens: int
    pages: int
    estimated_chunks: int
    visible_watermark: int
    classification: str


@dataclass(frozen=True, slots=True)
class CommittedSourceReplacement:
    source_ref: str
    source_version: int
    content_hash: str
    byte_count: int
    mime: str
    visible_watermark: int


@dataclass(frozen=True, slots=True)
class RefreshSourceCommand:
    context: MutationContext
    source_id: str
    reason: str
    committed_source: CommittedSourceReplacement | None = None


@dataclass(frozen=True, slots=True)
class SourceEventCommand:
    context: MutationContext
    source_id: str
    source_kind: SourceKind
    source_version: int
    content_hash: str
    visible_watermark: int
    event_version: int
    raw_operation_id: str | None = None
    raw_event_type: str | None = None
    raw_tool_id: str | None = None
    raw_event_sequence: int | None = None
    memory_tree_identity: MemoryTreeIdentity | None = None
    committed_source: CommittedSourceReplacement | None = None


@dataclass(frozen=True, slots=True)
class BuildIndexCommand:
    context: MutationContext
    source_id: str
    source_version: int
    domain_id: str
    index_policy_id: str
    deadline: datetime


@dataclass(frozen=True, slots=True)
class SourceMutationCommand:
    context: MutationContext
    source_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class SourceMaintenanceCommand:
    """Admit maintenance of an already committed source; never invent a source version."""
    context: MutationContext
    source_id: str
    source_kind: SourceKind
    source_version: int
    visible_watermark: int
    content_hash: str
    operation: str


@dataclass(frozen=True, slots=True)
class IndexMutationCommand:
    context: MutationContext
    index_id: str
    reason: str
    deadline: datetime
    target_embedding: tuple[tuple[str, str | int], ...] = ()


@dataclass(frozen=True, slots=True)
class JobMutationCommand:
    context: MutationContext
    job_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class QueryCommand:
    principal: Principal
    spec: QuerySpec


@dataclass(frozen=True, slots=True)
class MaintenanceResult:
    kind: str
    resource_id: str
    version: int
    state: str
    deployment_id: str
    owner_scope: str
    domain_id: str | None
    fingerprint: str
    replayed: bool = False

    def __post_init__(self) -> None:
        exact_string(self.kind, "result.kind", 80)
        exact_string(self.resource_id, "result.resource_id")
        exact_int(self.version, "result.version")
        exact_string(self.state, "result.state", 80)
        exact_string(self.deployment_id, "result.deployment_id", 64)
        exact_string(self.owner_scope, "result.owner_scope", 500)


@dataclass(frozen=True, slots=True)
class QueryHit:
    candidate: Candidate
    fusion_score: float
    citation_id: str
    snippet: str
    redacted: bool
    authority_kind: str
    reason_codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class QueryResult:
    query_id: str
    mode: str
    generation_ids: tuple[tuple[str, int], ...]
    hits: tuple[QueryHit, ...]
    domain_counts: tuple[tuple[str, int], ...]
    degraded_reasons: tuple[str, ...]
    truncated: bool
    fingerprint: str


@dataclass(frozen=True, slots=True)
class JobExecutionResult:
    result: MaintenanceResult
    events: tuple[RetrievalEvent, ...]
    chunk_count: int
    vector_receipt: str | None
