"""Closed retrieval persistence values owned by CMP-11.

These values describe durable storage facts only.  Ranking, source scheduling and
generation activation policy remain owned by CMP-07 and arrive through ports.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
import math
from typing import Any

from .errors import StorageConflict, StorageValidationError
from .model import (
    MAX_ARTIFACT_BYTES,
    OwnerScope,
    exact_digest,
    exact_int,
    exact_string,
    exact_time,
)


MAX_DOMAIN_ID = 80
MAX_MIME = 120
MAX_CHUNK_TEXT = 1_048_576
MAX_METADATA_ITEMS = 64
MAX_DIMENSIONS = 65_536


def _closed_pairs(value: Any, name: str, *, maximum: int = MAX_METADATA_ITEMS) -> tuple[tuple[str, str | int | bool], ...]:
    if (type(value) is not tuple or len(value) > maximum
            or any(type(item) is not tuple or len(item) != 2
                   or type(item[0]) is not str or not item[0]
                   or type(item[1]) not in {str, int, bool} for item in value)):
        raise StorageValidationError(f"{name} must be a closed bounded tuple")
    keys = tuple(item[0] for item in value)
    if len(set(keys)) != len(keys):
        raise StorageValidationError(f"{name} keys must be unique")
    return value


@dataclass(frozen=True, slots=True)
class RetrievalClassificationArray:
    values: tuple["RetrievalClassificationValue", ...]


@dataclass(frozen=True, slots=True)
class RetrievalClassificationObject:
    entries: tuple[tuple[str, "RetrievalClassificationValue"], ...]


RetrievalClassificationValue = str | int | bool | float | None | RetrievalClassificationArray | RetrievalClassificationObject


def _closed_classification(value):
    """Bound and freeze actual producer JSON without conflating arrays and objects."""
    remaining = [4096]
    def validate(item, depth):
        remaining[0] -= 1
        if depth > 16 or remaining[0] < 0:
            raise StorageValidationError("classification exceeds structural bounds")
        if item is None or type(item) in {str, int, bool}:
            if type(item) is str and len(item) > MAX_CHUNK_TEXT:
                raise StorageValidationError("classification text exceeds bounds")
            return
        if type(item) is float and math.isfinite(item):
            return
        if type(item) is RetrievalClassificationArray:
            if type(item.values) is not tuple or len(item.values) > 1024:
                raise StorageValidationError("classification array must be a bounded tuple")
            for child in item.values:
                validate(child, depth + 1)
            return
        if type(item) is RetrievalClassificationObject:
            entries = item.entries
            if type(entries) is not tuple or len(entries) > MAX_METADATA_ITEMS:
                raise StorageValidationError("classification object must be a bounded tuple")
            keys = set()
            for pair in entries:
                if (type(pair) is not tuple or len(pair) != 2 or type(pair[0]) is not str
                        or not pair[0] or len(pair[0]) > 500 or pair[0] in keys):
                    raise StorageValidationError("classification keys must be unique bounded strings")
                keys.add(pair[0])
                validate(pair[1], depth + 1)
            return
        raise StorageValidationError("classification value is not exact immutable JSON")
    validate(RetrievalClassificationObject(value), 0)
    return value


def retrieval_classification_from_mapping(value):
    if type(value) is not dict:
        raise StorageValidationError("stored classification must be an object")
    def freeze(item, depth=0):
        if depth > 16:
            raise StorageValidationError("classification exceeds depth bounds")
        if type(item) is dict:
            return RetrievalClassificationObject(tuple((key, freeze(child, depth + 1))
                                                       for key, child in sorted(item.items())))
        if type(item) is list:
            return RetrievalClassificationArray(tuple(freeze(child, depth + 1) for child in item))
        return item
    return _closed_classification(freeze(value).entries)


def retrieval_classification_mapping(value):
    _closed_classification(value)
    def thaw(item):
        if type(item) is RetrievalClassificationObject:
            return {key: thaw(child) for key, child in item.entries}
        if type(item) is RetrievalClassificationArray:
            return [thaw(child) for child in item.values]
        return item
    return thaw(RetrievalClassificationObject(value))


@dataclass(frozen=True, slots=True)
class RetrievalNamespace:
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str

    def __post_init__(self) -> None:
        exact_string(self.deployment_id, "deployment_id", maximum=64)
        if type(self.owner_scope) is not OwnerScope:
            raise StorageValidationError("owner_scope must be exact")
        exact_string(self.domain_id, "domain_id", maximum=MAX_DOMAIN_ID)


class RetrievalSourceState(str, Enum):
    REGISTERED = "registered"
    INDEX_REQUIRED = "index_required"
    ACTIVE = "active"
    STALE = "stale"
    TOMBSTONED = "tombstoned"
    DELETED = "deleted"
    ERROR = "error"


class RetrievalIndexState(str, Enum):
    BUILDING = "building"
    READY = "ready"
    DEGRADED = "degraded"
    REBUILDING = "rebuilding"
    COMPACTING = "compacting"
    FAILED = "failed"
    RETIRED = "retired"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class RetrievalDomain:
    namespace: RetrievalNamespace
    version: int
    status: str
    policy: tuple[tuple[str, str | int | bool], ...]
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("namespace must be exact")
        exact_int(self.version, "version", minimum=1)
        exact_string(self.status, "status", maximum=80)
        _closed_pairs(self.policy, "policy")
        exact_time(self.created_at, "created_at")
        exact_time(self.updated_at, "updated_at")


@dataclass(frozen=True, slots=True)
class RetrievalSource:
    namespace: RetrievalNamespace
    source_id: str
    source_kind: str
    source_ref: str
    source_version: int
    content_hash: str
    byte_count: int
    mime: str
    state: RetrievalSourceState
    classification: tuple[tuple[str, RetrievalClassificationValue], ...]
    visible_watermark: int
    version: int
    parser_policy_id: str
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("namespace must be exact")
        for value, name in ((self.source_id, "source_id"),
                            (self.source_kind, "source_kind"),
                            (self.parser_policy_id, "parser_policy_id")):
            exact_string(value, name)
        if self.source_kind == "tool_log":
            exact_string(self.source_ref, "source_ref", maximum=401, identifier=False)
            operation_id, separator, event_id = self.source_ref.partition("#")
            exact_string(operation_id, "source_ref.operation_id")
            if separator:
                exact_string(event_id, "source_ref.event_id")
        else:
            exact_string(self.source_ref, "source_ref")
        exact_int(self.source_version, "source_version", minimum=1)
        exact_digest(self.content_hash, "content_hash")
        exact_int(self.byte_count, "byte_count", maximum=MAX_ARTIFACT_BYTES)
        exact_string(self.mime, "mime", maximum=MAX_MIME, identifier=False)
        if type(self.state) is not RetrievalSourceState:
            raise StorageValidationError("source state must be exact")
        _closed_classification(self.classification)
        exact_int(self.visible_watermark, "visible_watermark")
        exact_int(self.version, "version", minimum=1)
        exact_time(self.created_at, "created_at")
        exact_time(self.updated_at, "updated_at")

    def compare(self, expected_version: int) -> None:
        if type(expected_version) is not int or expected_version != self.version:
            raise StorageConflict("Retrieval source version is stale")

    def updated(self, *, source_version: int, content_hash: str, byte_count: int,
                mime: str, visible_watermark: int, expected_version: int,
                now: datetime) -> RetrievalSource:
        self.compare(expected_version)
        if source_version <= self.source_version or visible_watermark < self.visible_watermark:
            raise StorageConflict("Source and watermark must increase")
        return replace(self, source_version=source_version,
                       content_hash=exact_digest(content_hash, "content_hash"),
                       byte_count=exact_int(byte_count, "byte_count", maximum=MAX_ARTIFACT_BYTES),
                       mime=exact_string(mime, "mime", maximum=MAX_MIME, identifier=False),
                       state=RetrievalSourceState.STALE,
                       visible_watermark=visible_watermark, version=self.version + 1,
                       updated_at=exact_time(now, "now"))

    def tombstone(self, *, expected_version: int, visible_watermark: int,
                  now: datetime) -> RetrievalSource:
        self.compare(expected_version)
        if visible_watermark < self.visible_watermark:
            raise StorageConflict("Tombstone watermark is stale")
        return replace(self, state=RetrievalSourceState.TOMBSTONED,
                       visible_watermark=visible_watermark, version=self.version + 1,
                       updated_at=exact_time(now, "now"))


@dataclass(frozen=True, slots=True)
class RetrievalIndex:
    namespace: RetrievalNamespace
    index_id: str
    generation: int
    state: RetrievalIndexState
    active: bool
    embedding_fingerprint: str
    dimensions: int
    index_policy_id: str
    source_watermark: int
    version: int
    activation_epoch: int
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("namespace must be exact")
        exact_string(self.index_id, "index_id")
        exact_int(self.generation, "generation", minimum=1)
        if type(self.state) is not RetrievalIndexState or type(self.active) is not bool:
            raise StorageValidationError("index state and active flag must be exact")
        if self.active and self.state is not RetrievalIndexState.READY:
            raise StorageValidationError("only a ready generation may be active")
        exact_digest(self.embedding_fingerprint, "embedding_fingerprint")
        exact_int(self.dimensions, "dimensions", minimum=1, maximum=MAX_DIMENSIONS)
        exact_string(self.index_policy_id, "index_policy_id")
        exact_int(self.source_watermark, "source_watermark")
        exact_int(self.version, "version", minimum=1)
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_time(self.created_at, "created_at")
        exact_time(self.updated_at, "updated_at")


@dataclass(frozen=True, slots=True)
class SourceSpan:
    kind: str
    encoding: str
    start: int
    end_exclusive: int
    span_hash: str

    def __post_init__(self) -> None:
        if self.kind not in {"byte", "page"} or self.encoding != "UTF-8":
            raise StorageValidationError("source span kind or encoding is invalid")
        exact_int(self.start, "span_start")
        exact_int(self.end_exclusive, "span_end", minimum=1)
        if self.end_exclusive <= self.start:
            raise StorageValidationError("source span must be nonempty")
        exact_digest(self.span_hash, "span_hash")


@dataclass(frozen=True, slots=True)
class RetrievalChunk:
    namespace: RetrievalNamespace
    index_id: str
    generation: int
    chunk_id: str
    source_id: str
    source_version: int
    ordinal: int
    text_hash: str
    token_count: int
    span: SourceSpan
    metadata: tuple[tuple[str, str | int | bool], ...]
    status: str
    normalized_text: str

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace or type(self.span) is not SourceSpan:
            raise StorageValidationError("chunk namespace or span must be exact")
        for value, name in ((self.index_id, "index_id"), (self.chunk_id, "chunk_id"),
                            (self.source_id, "source_id"), (self.status, "status")):
            exact_string(value, name)
        exact_int(self.generation, "generation", minimum=1)
        exact_int(self.source_version, "source_version", minimum=1)
        exact_int(self.ordinal, "ordinal")
        exact_digest(self.text_hash, "text_hash")
        exact_int(self.token_count, "token_count")
        _closed_pairs(self.metadata, "metadata")
        exact_string(self.normalized_text, "normalized_text", maximum=MAX_CHUNK_TEXT,
                     identifier=False)


@dataclass(frozen=True, slots=True)
class RetrievalEmbedding:
    namespace: RetrievalNamespace
    index_id: str
    generation: int
    chunk_id: str
    embedding_fingerprint: str
    dimensions: int
    vector_ref: str
    vector_hash: str
    status: str
    created_at: datetime

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("embedding namespace must be exact")
        for value, name in ((self.index_id, "index_id"), (self.chunk_id, "chunk_id"),
                            (self.vector_ref, "vector_ref"), (self.status, "status")):
            exact_string(value, name)
        exact_int(self.generation, "generation", minimum=1)
        exact_digest(self.embedding_fingerprint, "embedding_fingerprint")
        exact_int(self.dimensions, "dimensions", minimum=1, maximum=MAX_DIMENSIONS)
        exact_digest(self.vector_hash, "vector_hash")
        exact_time(self.created_at, "created_at")


@dataclass(frozen=True, slots=True)
class RetrievalQueryAudit:
    namespace: RetrievalNamespace
    query_id: str
    domain_set_hash: str
    index_snapshot: tuple[tuple[str, str | int | bool], ...]
    request_hash: str
    mode: str
    status: str
    result_fingerprint: str | None
    created_at: datetime
    completed_at: datetime | None

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("query namespace must be exact")
        for value, name in ((self.query_id, "query_id"), (self.mode, "mode"),
                            (self.status, "status")):
            exact_string(value, name)
        exact_digest(self.domain_set_hash, "domain_set_hash")
        _closed_pairs(self.index_snapshot, "index_snapshot")
        exact_digest(self.request_hash, "request_hash")
        if self.result_fingerprint is not None:
            exact_digest(self.result_fingerprint, "result_fingerprint")
        exact_time(self.created_at, "created_at")
        if self.completed_at is not None:
            exact_time(self.completed_at, "completed_at")


@dataclass(frozen=True, slots=True)
class RetrievalCitation:
    namespace: RetrievalNamespace
    query_id: str
    rank: int
    citation_id: str
    source_id: str
    source_version: int
    index_id: str
    generation: int
    chunk_id: str
    chunk_hash: str
    content_hash: str
    span: SourceSpan
    created_at: datetime

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace or type(self.span) is not SourceSpan:
            raise StorageValidationError("citation namespace or span must be exact")
        for value, name in ((self.query_id, "query_id"),
                            (self.citation_id, "citation_id"),
                            (self.source_id, "source_id"), (self.index_id, "index_id"),
                            (self.chunk_id, "chunk_id")):
            exact_string(value, name)
        exact_int(self.rank, "rank", minimum=1, maximum=50)
        exact_int(self.source_version, "source_version", minimum=1)
        exact_int(self.generation, "generation", minimum=1)
        exact_digest(self.chunk_hash, "chunk_hash")
        exact_digest(self.content_hash, "content_hash")
        exact_time(self.created_at, "created_at")


@dataclass(frozen=True, slots=True)
class RawToolLogFact:
    namespace: RetrievalNamespace
    operation_id: str
    event_type: str
    correlation_id: str
    tool_id: str
    event_sequence: int
    record_hash: str

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("raw log namespace must be exact")
        for value, name in ((self.operation_id, "operation_id"),
                            (self.event_type, "event_type"),
                            (self.correlation_id, "correlation_id"),
                            (self.tool_id, "tool_id")):
            exact_string(value, name)
        exact_int(self.event_sequence, "event_sequence")
        exact_digest(self.record_hash, "record_hash")


@dataclass(frozen=True, slots=True)
class MemoryTreeProjection:
    namespace: RetrievalNamespace
    node_id: str
    root_node_id: str
    parent_node_id: str | None
    depth: int
    tree_version: int
    rebuild_watermark: int
    summary_hash: str
    citation_ids: tuple[str, ...]
    stale: bool
    updated_at: datetime
    ineligible: bool = False
    authority_reason: str = "current"
    summary_artifact_ref: str | None = None
    title: str = "Memory"

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("tree namespace must be exact")
        exact_string(self.node_id, "node_id")
        exact_string(self.root_node_id, "root_node_id")
        if self.parent_node_id is not None:
            exact_string(self.parent_node_id, "parent_node_id")
        exact_int(self.depth, "depth", maximum=32)
        exact_int(self.tree_version, "tree_version", minimum=1)
        exact_int(self.rebuild_watermark, "rebuild_watermark")
        exact_digest(self.summary_hash, "summary_hash")
        if (type(self.citation_ids) is not tuple or not self.citation_ids
                or len(self.citation_ids) > 10_000
                or any(type(item) is not str or not item for item in self.citation_ids)):
            raise StorageValidationError("tree citations must be nonempty and bounded")
        if type(self.stale) is not bool or type(self.ineligible) is not bool:
            raise StorageValidationError("tree authority flags must be exact")
        exact_time(self.updated_at, "updated_at")
        exact_string(self.authority_reason, "authority_reason", maximum=80)
        exact_string(self.title, "title", maximum=500, identifier=False)
        if self.summary_artifact_ref is not None:
            exact_string(self.summary_artifact_ref, "summary_artifact_ref")
            if not self.summary_artifact_ref.startswith("artifact:"):
                raise StorageValidationError("Memory tree summary must reference an Artifact")


class VectorCompactionOutcome(str, Enum):
    APPLIED = "applied"
    CONFIRMED_NOT_PRESENT = "confirmed_not_present"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class VectorCompactionReceipt:
    namespace: RetrievalNamespace
    index_id: str
    generation: int
    outcome: VectorCompactionOutcome
    receipt_hash: str

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("vector receipt namespace must be exact")
        exact_string(self.index_id, "index_id")
        exact_int(self.generation, "generation", minimum=1)
        if type(self.outcome) is not VectorCompactionOutcome:
            raise StorageValidationError("vector receipt outcome must be exact")
        exact_digest(self.receipt_hash, "receipt_hash")


@dataclass(frozen=True, slots=True)
class RetrievalPublicProjection:
    namespace: RetrievalNamespace
    projection_kind: str
    resource_id: str
    version: int
    fields: tuple[tuple[str, str | int | bool], ...]
    updated_at: datetime

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("projection namespace must be exact")
        exact_string(self.projection_kind, "projection_kind")
        exact_string(self.resource_id, "resource_id")
        exact_int(self.version, "version", minimum=1)
        _closed_pairs(self.fields, "projection fields")
        exact_time(self.updated_at, "updated_at")


@dataclass(frozen=True, slots=True)
class RetrievalIdempotencyRecord:
    namespace: RetrievalNamespace
    principal_id: str
    idempotency_key: str
    operation: str
    requested_resource_id: str
    request_hash: str
    response: tuple[tuple[str, str | int | bool], ...]
    created_at: datetime

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("idempotency namespace must be exact")
        for value, name in ((self.principal_id, "principal_id"),
                            (self.idempotency_key, "idempotency_key"),
                            (self.operation, "operation"),
                            (self.requested_resource_id, "requested_resource_id")):
            exact_string(value, name)
        exact_digest(self.request_hash, "request_hash")
        _closed_pairs(self.response, "response")
        exact_time(self.created_at, "created_at")


@dataclass(frozen=True, slots=True)
class RetrievalStorageEvent:
    namespace: RetrievalNamespace
    stream_id: str
    stream_seq: int
    correlation_id: str
    event_type: str
    event_version: int
    fields: tuple[tuple[str, str | int | bool], ...]
    occurred_at: datetime

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace:
            raise StorageValidationError("event namespace must be exact")
        for value, name in ((self.stream_id, "stream_id"),
                            (self.correlation_id, "correlation_id"),
                            (self.event_type, "event_type")):
            exact_string(value, name)
        exact_int(self.stream_seq, "stream_seq", minimum=1)
        exact_int(self.event_version, "event_version", minimum=1)
        _closed_pairs(self.fields, "event fields")
        exact_time(self.occurred_at, "occurred_at")
