"""Adapter-neutral ports for retrieval storage, parsing, embeddings and indexes."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import json
from typing import Mapping, Protocol, Sequence

from src.domain.retrieval import (Candidate, Chunk, Citation, IdempotencyBinding, IndexGeneration,
                                  OwnerScope, Principal, QuerySpec, RetrievalDomain, RetrievalEvent,
                                  RetrievalJob, RetrievalSource, SourceSpan, canonical_hash,
                                  exact_hash, exact_int, exact_string, exact_time)


@dataclass(frozen=True, slots=True)
class ParserBlock:
    ordinal: int
    normalized_text: str
    block_kind: str
    language: str | None
    parser_fingerprint: str
    span: SourceSpan
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderAttemptContext:
    job_id: str
    attempt: int
    lease_holder: str
    lease_expires_at: datetime
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    index_id: str
    namespace: str
    generation: int
    index_version: int

    def __post_init__(self) -> None:
        for name, maximum in (("job_id", 200), ("lease_holder", 200),
                              ("deployment_id", 64), ("domain_id", 80),
                              ("index_id", 200), ("namespace", 500)):
            exact_string(getattr(self, name), name, maximum)
        if type(self.owner_scope) is not OwnerScope:
            raise TypeError("provider attempt owner scope must be exact")
        for name in ("attempt", "generation", "index_version"):
            exact_int(getattr(self, name), name, 1)
        for name in ("activation_epoch", "lease_epoch", "fencing_token"):
            exact_int(getattr(self, name), name)
        exact_time(self.lease_expires_at, "lease_expires_at")

    def canonical_value(self) -> dict[str, object]:
        return {"job_id": self.job_id, "attempt": self.attempt,
                "lease_holder": self.lease_holder,
                "lease_expires_at": self.lease_expires_at.isoformat(),
                "activation_epoch": self.activation_epoch,
                "lease_epoch": self.lease_epoch,
                "fencing_token": self.fencing_token,
                "deployment_id": self.deployment_id,
                "owner_scope": self.owner_scope.value,
                "domain_id": self.domain_id, "index_id": self.index_id,
                "namespace": self.namespace, "generation": self.generation,
                "index_version": self.index_version}


class ProviderEffectClass(str, Enum):
    EMBEDDING = "embedding"
    VECTOR_CREATE = "vector_create"
    VECTOR_UPSERT = "vector_upsert"
    VECTOR_VERIFY = "vector_verify"
    VECTOR_DELETE = "vector_delete"
    VECTOR_COMPACT = "vector_compact"
    VECTOR_DROP = "vector_drop"
    FTS_UPSERT = "fts_upsert"
    FTS_DELETE = "fts_delete"
    FTS_COMPACT = "fts_compact"


class ProviderEffectOutcome(str, Enum):
    APPLIED = "applied"
    VERIFIED = "verified"
    CONFIRMED_NOT_APPLIED = "confirmed_not_applied"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ProviderReceipt:
    context: ProviderAttemptContext
    effect_class: ProviderEffectClass
    receipt_id: str
    request_hash: str
    outcome: ProviderEffectOutcome
    payload_hash: str

    def __post_init__(self) -> None:
        if (type(self.context) is not ProviderAttemptContext
                or type(self.effect_class) is not ProviderEffectClass
                or type(self.outcome) is not ProviderEffectOutcome):
            raise TypeError("provider receipt uses unknown closed values")
        exact_string(self.receipt_id, "provider receipt id", 500)
        exact_hash(self.request_hash, "provider request hash")
        exact_hash(self.payload_hash, "provider payload hash")

    def canonical_value(self) -> dict[str, object]:
        return {"context": self.context.canonical_value(),
                "effect_class": self.effect_class.value,
                "receipt_id": self.receipt_id,
                "request_hash": self.request_hash,
                "outcome": self.outcome.value,
                "payload_hash": self.payload_hash}

    def checkpoint_entry(self) -> tuple[str, str, str]:
        payload = json.dumps(self.canonical_value(), ensure_ascii=False,
                             sort_keys=True, separators=(",", ":"), allow_nan=False)
        return self.effect_class.value, self.receipt_id, payload


@dataclass(frozen=True, slots=True)
class ProviderEffectIntent:
    context: ProviderAttemptContext
    effect_class: ProviderEffectClass
    intent_id: str
    request_hash: str

    def __post_init__(self) -> None:
        if (type(self.context) is not ProviderAttemptContext
                or type(self.effect_class) is not ProviderEffectClass):
            raise TypeError("provider effect intent uses unknown closed values")
        exact_string(self.intent_id, "provider effect intent id", 500)
        exact_hash(self.request_hash, "provider intent request hash")

    def canonical_value(self) -> dict[str, object]:
        return {"context": self.context.canonical_value(),
                "effect_class": self.effect_class.value,
                "intent_id": self.intent_id,
                "request_hash": self.request_hash}

    def checkpoint_entry(self) -> tuple[str, str, str]:
        payload = json.dumps(self.canonical_value(), ensure_ascii=False,
                             sort_keys=True, separators=(",", ":"), allow_nan=False)
        return self.effect_class.value, self.intent_id, payload


@dataclass(frozen=True, slots=True)
class EmbeddingReceipt:
    provider_receipt: ProviderReceipt
    provider_id: str
    model_id: str
    model_version: str
    normalization: str
    dimensions: int
    vectors: tuple[tuple[float, ...], ...]

    def __post_init__(self) -> None:
        if (type(self.provider_receipt) is not ProviderReceipt
                or self.provider_receipt.effect_class is not ProviderEffectClass.EMBEDDING):
            raise TypeError("embedding receipt lacks its authoritative provider envelope")


@dataclass(frozen=True, slots=True)
class VectorReceipt:
    provider_receipt: ProviderReceipt
    accepted_chunks: tuple[tuple[str, str, str, int, str, str, int, int, str], ...]

    def __post_init__(self) -> None:
        if (type(self.provider_receipt) is not ProviderReceipt
                or self.provider_receipt.effect_class is not ProviderEffectClass.VECTOR_UPSERT):
            raise TypeError("vector receipt lacks its authoritative provider envelope")


@dataclass(frozen=True, slots=True)
class QueryEmbeddingReceipt:
    receipt_id: str
    request_hash: str
    provider_id: str
    model_id: str
    model_version: str
    normalization: str
    dimensions: int
    vectors: tuple[tuple[float, ...], ...]

    def __post_init__(self) -> None:
        exact_string(self.receipt_id, "query embedding receipt id", 500)
        exact_hash(self.request_hash, "query embedding request hash")


@dataclass(frozen=True, slots=True)
class SearchReceipt:
    receipt_id: str
    provider_kind: str
    query_id: str
    query_mode: str
    request_hash: str
    metadata_filters: tuple[tuple[str, str], ...]
    permission_snapshot_id: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    index_id: str
    namespace: str
    generation: int
    index_version: int
    query_vector_hash: str | None
    query_embedding_receipt_id: str | None
    candidates: tuple[Candidate, ...]
    citations: tuple[Citation, ...]

    def __post_init__(self) -> None:
        exact_string(self.receipt_id, "search receipt id", 500)
        if self.provider_kind not in {"vector", "fts", "exact_metadata"}:
            raise TypeError("search provider kind is not closed")
        exact_string(self.query_id, "query_id", 200)
        exact_string(self.query_mode, "query_mode", 80)
        exact_hash(self.request_hash, "search request hash")
        exact_hash(self.permission_snapshot_id, "permission_snapshot_id")
        if (type(self.metadata_filters) is not tuple
                or tuple(sorted(self.metadata_filters)) != self.metadata_filters
                or len({key for key, _ in self.metadata_filters}) != len(self.metadata_filters)):
            raise TypeError("search filters must be canonical and unique")
        for name, maximum in (("deployment_id", 64), ("domain_id", 80),
                              ("index_id", 200), ("namespace", 500)):
            exact_string(getattr(self, name), name, maximum)
        if type(self.owner_scope) is not OwnerScope:
            raise TypeError("search owner scope must be exact")
        exact_int(self.generation, "generation", 1)
        exact_int(self.index_version, "index_version", 1)
        if self.provider_kind == "vector":
            exact_hash(self.query_vector_hash, "query_vector_hash")
            exact_string(self.query_embedding_receipt_id,
                         "query_embedding_receipt_id", 500)
        elif self.query_vector_hash is not None or self.query_embedding_receipt_id is not None:
            raise TypeError("non-vector search cannot claim query embedding identity")
        if type(self.candidates) is not tuple or type(self.citations) is not tuple:
            raise TypeError("search candidates and citations must be exact tuples")


class RetrievalTransactionPort(Protocol):
    def source(self, source_id: str) -> RetrievalSource | None: ...
    def save_source(self, source: RetrievalSource) -> None: ...
    def save_source_cas(self, *, expected: RetrievalSource, replacement: RetrievalSource) -> None: ...
    def index(self, index_id: str) -> IndexGeneration | None: ...
    def generation(self, *, index_id: str, generation: int) -> IndexGeneration | None: ...
    def active_generation(self, *, deployment_id: str, owner_scope: str, domain_id: str) -> IndexGeneration | None: ...
    def save_index(self, index: IndexGeneration) -> None: ...
    def save_index_cas(self, *, expected: IndexGeneration, replacement: IndexGeneration) -> None: ...
    def activate_generation(self, *, expected_active: IndexGeneration | None,
                            expected_target: IndexGeneration,
                            verified_target: IndexGeneration,
                            retired_prior: IndexGeneration | None) -> None: ...
    def sources_for_rebuild(self, *, deployment_id: str, owner_scope: str, domain_id: str,
                            visible_watermark: int, limit: int) -> tuple[RetrievalSource, ...]: ...
    def job(self, job_id: str) -> RetrievalJob | None: ...
    def pending_job(self, *, source_id: str, kind: str) -> RetrievalJob | None: ...
    def save_job(self, job: RetrievalJob) -> None: ...
    def save_job_cas(self, *, expected: RetrievalJob, replacement: RetrievalJob) -> None: ...
    def save_chunks(self, chunks: tuple[Chunk, ...]) -> None: ...
    def save_citations(self, citations: tuple[Citation, ...]) -> None: ...
    def citation_for_chunk(self, chunk_id: str) -> Citation | None: ...
    def domain(self, domain_id: str) -> RetrievalDomain | None: ...
    def domains(self, *, deployment_id: str, owner_scope: str) -> tuple[RetrievalDomain, ...]: ...
    def idempotency(self, *, principal_id: str, key: str) -> IdempotencyBinding | None: ...
    def save_idempotency(self, binding: IdempotencyBinding) -> None: ...
    def next_stream_sequence(self, stream_id: str) -> int: ...
    def append_events(self, events: tuple[RetrievalEvent, ...]) -> None: ...
    def query_snippet(self, chunk_id: str, max_characters: int) -> tuple[str, bool]: ...
    def exact_metadata_search(self, *, query: QuerySpec, request_hash: str,
                              filters: Mapping[str, str], permission_snapshot_id: str,
                              index: IndexGeneration) -> SearchReceipt: ...
    def commit(self) -> None: ...


class RetrievalUnitOfWorkPort(Protocol):
    def queued_rebuilds(self, *, now: datetime, limit: int) -> tuple: ...
    def for_authorized_rebuild(self, job_id: str, principal: Principal, *, stop_event=None) -> "RetrievalUnitOfWorkPort": ...
    def __enter__(self) -> RetrievalTransactionPort: ...
    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool | None: ...


class SourceContentPort(Protocol):
    def immutable_bytes(self, source: RetrievalSource, *, job: RetrievalJob,
                        byte_limit: int, deadline: datetime) -> bytes: ...


class ParserPort(Protocol):
    def parse(self, *, job: RetrievalJob, source: RetrievalSource, content: bytes, byte_limit: int,
              output_limit: int, deadline: datetime, policy_version: str) -> tuple[ParserBlock, ...]: ...


class EmbeddingPort(Protocol):
    def embed_chunks(self, *, context: ProviderAttemptContext, request_hash: str,
                     texts: Sequence[str], provider_id: str, model_id: str,
                     model_version: str, dimensions: int,
                     deadline: datetime) -> EmbeddingReceipt: ...
    def embed_query(self, *, request_hash: str, text: str, provider_id: str, model_id: str,
                    model_version: str, dimensions: int,
                    deadline_ms: int) -> QueryEmbeddingReceipt: ...
    def reconcile(self, *, context: ProviderAttemptContext,
                  intents: tuple[ProviderEffectIntent, ...],
                  receipts: tuple[ProviderReceipt, ...]) -> tuple[ProviderReceipt, ...]: ...


class VectorIndexPort(Protocol):
    def create_generation(self, index: IndexGeneration, *, context: ProviderAttemptContext,
                          request_hash: str) -> ProviderReceipt: ...
    def upsert(self, *, context: ProviderAttemptContext, request_hash: str,
               index: IndexGeneration, chunks: tuple[Chunk, ...],
               vectors: tuple[tuple[float, ...], ...]) -> VectorReceipt: ...
    def search(self, *, request_hash: str, query: QuerySpec, index: IndexGeneration,
               vector: tuple[float, ...], limit: int, metadata_filters: Mapping[str, str],
               permission_snapshot_id: str, query_vector_hash: str,
               query_embedding_receipt_id: str) -> SearchReceipt: ...
    def verify(self, *, context: ProviderAttemptContext, request_hash: str,
               index: IndexGeneration,
               expected_chunks: tuple[tuple[str, str, str, int, str, str, int, int, str], ...],
               receipt_id: str) -> ProviderReceipt: ...
    def delete_source(self, *, context: ProviderAttemptContext, request_hash: str,
                      index: IndexGeneration, source_id: str,
                      source_version: int) -> ProviderReceipt: ...
    def compact(self, *, context: ProviderAttemptContext, request_hash: str,
                index: IndexGeneration, checkpoint: str | None) -> ProviderReceipt: ...
    def drop_generation(self, index: IndexGeneration, *, context: ProviderAttemptContext,
                        request_hash: str) -> ProviderReceipt: ...
    def reconcile(self, *, context: ProviderAttemptContext,
                  intents: tuple[ProviderEffectIntent, ...],
                  receipts: tuple[ProviderReceipt, ...]) -> tuple[ProviderReceipt, ...]: ...


class FullTextIndexPort(Protocol):
    def upsert(self, *, context: ProviderAttemptContext, request_hash: str,
               index: IndexGeneration, chunks: tuple[Chunk, ...],
               texts: tuple[str, ...]) -> ProviderReceipt: ...
    def search(self, *, request_hash: str, query: QuerySpec, index: IndexGeneration,
               limit: int, metadata_filters: Mapping[str, str],
               permission_snapshot_id: str) -> SearchReceipt: ...
    def delete_source(self, *, context: ProviderAttemptContext, request_hash: str,
                      index: IndexGeneration, source_id: str,
                      source_version: int) -> ProviderReceipt: ...
    def compact(self, *, context: ProviderAttemptContext, request_hash: str,
                index: IndexGeneration, checkpoint: str | None) -> ProviderReceipt: ...
    def reconcile(self, *, context: ProviderAttemptContext,
                  intents: tuple[ProviderEffectIntent, ...],
                  receipts: tuple[ProviderReceipt, ...]) -> tuple[ProviderReceipt, ...]: ...


class RetrievalAuthorizationPort(Protocol):
    def authorized_domains(self, principal: Principal, requested: tuple[str, ...], permission: str) -> tuple[str, ...]: ...
    def source_is_current_and_queryable(self, principal: Principal, source_id: str,
                                        source_version: int, domain_id: str,
                                        permission_snapshot_id: str) -> bool: ...


class RetrievalClockPort(Protocol):
    def now(self) -> datetime: ...


class RetrievalAuditPort(Protocol):
    def emit(self, fields: Mapping[str, str | int | bool]) -> None: ...


class HelperPort(Protocol):
    def notify_progress(self, fields: Mapping[str, str | int | bool]) -> None: ...
