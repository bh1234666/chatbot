"""Pure identities, lifecycle machines, citations and query values for CMP-07."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math
import re
from typing import Any, Mapping, Sequence

from .errors import PermissionDenied, StateConflict, ValidationError, VersionConflict


CONTRACT_VERSION = "1.0"
BUILTIN_DOMAINS = ("memory", "knowledge", "tool_log", "project_document")


def exact_string(value: Any, name: str, maximum: int = 200) -> str:
    if type(value) is not str or not 1 <= len(value) <= maximum:
        raise ValidationError(f"{name} is outside its declared string bounds")
    return value


def exact_int(value: Any, name: str, minimum: int = 0, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValidationError(f"{name} is outside its declared integer bounds")
    return value


def exact_hash(value: Any, name: str) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
        raise ValidationError(f"{name} must be a SHA-256 hex digest")
    return value.lower()


def exact_time(value: Any, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise ValidationError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def canonical_hash(value: Mapping[str, Any] | Sequence[Any]) -> str:
    try:
        body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False, default=lambda item: item.value if isinstance(item, Enum) else str(item))
    except (TypeError, ValueError) as exc:
        raise ValidationError("canonical input must be finite JSON") from exc
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def stable_id(prefix: str, *parts: Any) -> str:
    exact_string(prefix, "identity prefix", 32)
    return f"{prefix}-{canonical_hash(list(parts))[:40]}"


@dataclass(frozen=True, slots=True)
class OwnerScope:
    value: str

    def __post_init__(self) -> None:
        exact_string(self.value, "owner_scope", 500)
        if self.value.endswith("/") or "//" in self.value:
            raise ValidationError("owner_scope must be canonical")

    def contains(self, other: "OwnerScope") -> bool:
        return type(other) is OwnerScope and (other.value == self.value or other.value.startswith(self.value + "/"))


@dataclass(frozen=True, slots=True)
class Principal:
    principal_id: str
    deployment_id: str
    owner_scope: OwnerScope
    permissions: frozenset[str]
    domains: frozenset[str]

    def __post_init__(self) -> None:
        exact_string(self.principal_id, "principal_id")
        exact_string(self.deployment_id, "deployment_id", 64)
        if type(self.owner_scope) is not OwnerScope or type(self.permissions) is not frozenset or type(self.domains) is not frozenset:
            raise ValidationError("principal scope, permissions and domains must use declared types")
        if not self.domains or len(self.domains) > 32:
            raise ValidationError("principal domains must be nonempty and bounded")

    def require(self, *, deployment_id: str, owner_scope: OwnerScope, permission: str,
                domains: Sequence[str] = ()) -> None:
        if (self.deployment_id != deployment_id or not self.owner_scope.contains(owner_scope)
                or permission not in self.permissions or any(domain not in self.domains for domain in domains)):
            raise PermissionDenied()


@dataclass(frozen=True, slots=True)
class Guard:
    resource_version: int
    source_version: int
    generation: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int

    def __post_init__(self) -> None:
        for name in self.__slots__:
            exact_int(getattr(self, name), name)


class SourceKind(str, Enum):
    MEMORY_RECORD = "memory_record"
    KNOWLEDGE_ARTIFACT = "knowledge_artifact"
    TOOL_LOG = "tool_log"
    PROJECT_DOCUMENT = "project_document"


class AuthorityKind(str, Enum):
    RAW_IMMUTABLE_OPERATION_LOG = "raw_immutable_operation_log"
    REBUILDABLE_MEMORY_TREE = "rebuildable_memory_tree_abstraction"
    IMMUTABLE_SOURCE_CONTENT = "immutable_source_content"


class SourceState(str, Enum):
    REGISTERED = "registered"
    INDEX_REQUIRED = "index_required"
    ACTIVE = "active"
    STALE = "stale"
    TOMBSTONED = "tombstoned"
    DELETED = "deleted"
    ERROR = "error"


class IndexState(str, Enum):
    ABSENT = "absent"
    BUILDING = "building"
    READY = "ready"
    DEGRADED = "degraded"
    REBUILDING = "rebuilding"
    COMPACTING = "compacting"
    FAILED = "failed"
    RETIRED = "retired"
    DELETED = "deleted"


class JobState(str, Enum):
    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    CHECKPOINTED = "checkpointed"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"


class JobKind(str, Enum):
    INCREMENTAL = "incremental"
    BUILD = "build"
    DELETE = "delete"
    REBUILD = "rebuild"
    COMPACT = "compact"
    RETIRE = "retire"


class QueryMode(str, Enum):
    HYBRID = "hybrid"
    VECTOR = "vector"
    DEGRADED_FULL_TEXT = "degraded_full_text"
    EXACT_METADATA = "exact_metadata"
    TREE_NAVIGATION = "tree_navigation"


SOURCE_TRANSITIONS = {
    SourceState.REGISTERED: frozenset((SourceState.INDEX_REQUIRED, SourceState.ACTIVE, SourceState.TOMBSTONED, SourceState.ERROR)),
    SourceState.INDEX_REQUIRED: frozenset((SourceState.ACTIVE, SourceState.TOMBSTONED, SourceState.ERROR)),
    SourceState.ACTIVE: frozenset((SourceState.STALE, SourceState.TOMBSTONED)),
    SourceState.STALE: frozenset((SourceState.ACTIVE, SourceState.TOMBSTONED, SourceState.ERROR)),
    SourceState.ERROR: frozenset((SourceState.TOMBSTONED,)),
    SourceState.TOMBSTONED: frozenset((SourceState.DELETED,)),
}
INDEX_TRANSITIONS = {
    IndexState.ABSENT: frozenset((IndexState.BUILDING,)),
    IndexState.BUILDING: frozenset((IndexState.READY, IndexState.FAILED)),
    IndexState.READY: frozenset((IndexState.DEGRADED, IndexState.REBUILDING, IndexState.COMPACTING, IndexState.RETIRED)),
    IndexState.DEGRADED: frozenset((IndexState.READY, IndexState.REBUILDING, IndexState.COMPACTING, IndexState.RETIRED)),
    IndexState.REBUILDING: frozenset((IndexState.READY, IndexState.FAILED)),
    IndexState.COMPACTING: frozenset((IndexState.READY, IndexState.DEGRADED, IndexState.FAILED)),
    IndexState.FAILED: frozenset((IndexState.REBUILDING, IndexState.RETIRED)),
    IndexState.RETIRED: frozenset((IndexState.DELETED,)),
}
JOB_TRANSITIONS = {
    JobState.QUEUED: frozenset((JobState.LEASED, JobState.CANCELED)),
    JobState.LEASED: frozenset((JobState.RUNNING, JobState.CANCELED)),
    JobState.RUNNING: frozenset((JobState.CHECKPOINTED, JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELED)),
    JobState.CHECKPOINTED: frozenset((JobState.RUNNING, JobState.CANCELED)),
    JobState.FAILED: frozenset((JobState.QUEUED,)),
}


@dataclass(frozen=True, slots=True)
class SourceSpan:
    kind: str
    start: int
    end_exclusive: int
    span_hash: str
    encoding: str = "UTF-8"

    def __post_init__(self) -> None:
        if self.kind not in ("byte", "page") or self.encoding != "UTF-8":
            raise ValidationError("source span kind or encoding is invalid")
        exact_int(self.start, "span.start")
        exact_int(self.end_exclusive, "span.end_exclusive", 1)
        if self.end_exclusive <= self.start:
            raise ValidationError("source span must be nonempty")
        exact_hash(self.span_hash, "span_hash")


@dataclass(frozen=True, slots=True)
class RawFactIdentity:
    operation_id: str
    event_type: str
    correlation_id: str
    tool_id: str
    event_sequence: int
    record_hash: str

    def __post_init__(self) -> None:
        for name in ("operation_id", "event_type", "correlation_id", "tool_id"):
            exact_string(getattr(self, name), name)
        exact_int(self.event_sequence, "event_sequence")
        exact_hash(self.record_hash, "record_hash")


@dataclass(frozen=True, slots=True)
class MemoryTreeIdentity:
    node_id: str
    root_node_id: str
    parent_node_id: str | None
    depth: int
    tree_version: int
    rebuild_watermark: int
    source_citation_count: int

    def __post_init__(self) -> None:
        exact_string(self.node_id, "node_id")
        exact_string(self.root_node_id, "root_node_id")
        if self.parent_node_id is not None:
            exact_string(self.parent_node_id, "parent_node_id")
        exact_int(self.depth, "depth", 0, 32)
        exact_int(self.tree_version, "tree_version", 1)
        exact_int(self.rebuild_watermark, "rebuild_watermark")
        exact_int(self.source_citation_count, "source_citation_count", 1, 10_000)


@dataclass(frozen=True, slots=True)
class RetrievalDomain:
    domain_id: str
    deployment_id: str
    owner_scope: OwnerScope
    version: int
    builtin: bool
    allowed_source_kinds: frozenset[SourceKind]

    def __post_init__(self) -> None:
        exact_string(self.domain_id, "domain_id", 80)
        exact_string(self.deployment_id, "deployment_id", 64)
        exact_int(self.version, "domain.version", 1)
        if type(self.owner_scope) is not OwnerScope or type(self.allowed_source_kinds) is not frozenset or not self.allowed_source_kinds:
            raise ValidationError("domain scope and source kinds are invalid")


@dataclass(frozen=True, slots=True)
class RetrievalSource:
    source_id: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    kind: SourceKind
    source_ref: str
    mime: str
    byte_count: int
    content_hash: str
    source_version: int
    visible_watermark: int
    classification: str
    authority: AuthorityKind
    state: SourceState
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    policy_version: int
    large_document: bool
    raw_fact: RawFactIdentity | None = None
    memory_tree: MemoryTreeIdentity | None = None

    def __post_init__(self) -> None:
        for name, maximum in (("source_id", 200), ("deployment_id", 64), ("domain_id", 80),
                              ("source_ref", 500), ("mime", 200), ("classification", 80)):
            exact_string(getattr(self, name), name, maximum)
        if type(self.owner_scope) is not OwnerScope or type(self.kind) is not SourceKind or type(self.authority) is not AuthorityKind or type(self.state) is not SourceState:
            raise ValidationError("source declares unknown closed values")
        exact_int(self.byte_count, "byte_count", 0, 1_073_741_824)
        exact_hash(self.content_hash, "content_hash")
        for name in ("source_version", "visible_watermark", "version", "activation_epoch", "lease_epoch", "fencing_token", "policy_version"):
            exact_int(getattr(self, name), name, 1 if name in ("source_version", "version", "policy_version") else 0)
        if self.kind is SourceKind.TOOL_LOG and self.memory_tree is not None:
            raise ValidationError("tool-log sources cannot claim memory-tree authority")
        if self.kind is SourceKind.MEMORY_RECORD and self.raw_fact is not None:
            raise ValidationError("memory-tree summaries cannot replace exact raw tool-log facts")

    @property
    def resource_id(self) -> str:
        exact_string(self.source_id, "source.resource_id", 200)
        return self.source_id

    @property
    def guard(self) -> Guard:
        return Guard(self.version, self.source_version, 0, self.activation_epoch, self.lease_epoch, self.fencing_token)

    def transition(self, target: SourceState, expected: Guard) -> "RetrievalSource":
        if expected != self.guard:
            raise VersionConflict()
        if target not in SOURCE_TRANSITIONS.get(self.state, frozenset()):
            raise StateConflict()
        return replace(self, state=target, version=self.version + 1)


@dataclass(frozen=True, slots=True)
class IndexGeneration:
    index_id: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    generation: int
    version: int
    state: IndexState
    provider_id: str
    model_id: str
    model_version: str
    normalization: str
    dimensions: int
    parser_policy_version: str
    chunk_policy_version: str
    index_policy_version: str
    namespace: str
    source_watermark: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int

    def __post_init__(self) -> None:
        for name, maximum in (("index_id", 200), ("deployment_id", 64), ("domain_id", 80),
                              ("provider_id", 200), ("model_id", 200), ("model_version", 200),
                              ("normalization", 80), ("parser_policy_version", 200),
                              ("chunk_policy_version", 200), ("index_policy_version", 200), ("namespace", 500)):
            exact_string(getattr(self, name), name, maximum)
        if type(self.owner_scope) is not OwnerScope or type(self.state) is not IndexState:
            raise ValidationError("index scope or state is invalid")
        for name in ("generation", "version", "dimensions"):
            exact_int(getattr(self, name), name, 1)
        for name in ("source_watermark", "activation_epoch", "lease_epoch", "fencing_token"):
            exact_int(getattr(self, name), name)

    @property
    def resource_id(self) -> str:
        exact_string(self.index_id, "index.resource_id", 200)
        return self.index_id

    @property
    def guard(self) -> Guard:
        return Guard(self.version, self.source_watermark, self.generation, self.activation_epoch, self.lease_epoch, self.fencing_token)

    def compatible_embedding(self, *, provider_id: str, model_id: str, model_version: str,
                             normalization: str, dimensions: int) -> bool:
        return (self.provider_id, self.model_id, self.model_version, self.normalization, self.dimensions) == (
            provider_id, model_id, model_version, normalization, dimensions)

    def transition(self, target: IndexState, expected: Guard) -> "IndexGeneration":
        if expected != self.guard:
            raise VersionConflict()
        if target not in INDEX_TRANSITIONS.get(self.state, frozenset()):
            raise StateConflict()
        return replace(self, state=target, version=self.version + 1)


@dataclass(frozen=True, slots=True)
class Chunk:
    chunk_id: str
    deployment_id: str
    owner_scope: OwnerScope
    index_id: str
    namespace: str
    generation: int
    index_version: int
    source_id: str
    source_version: int
    source_hash: str
    domain_id: str
    ordinal: int
    normalized_text_hash: str
    chunk_hash: str
    parser_fingerprint: str
    chunk_policy_version: str
    span: SourceSpan
    raw_fact: RawFactIdentity | None = None
    memory_tree: MemoryTreeIdentity | None = None

    def __post_init__(self) -> None:
        for name, maximum in (("chunk_id", 200), ("deployment_id", 64), ("index_id", 200),
                              ("namespace", 500), ("source_id", 200), ("domain_id", 80),
                              ("parser_fingerprint", 200), ("chunk_policy_version", 200)):
            exact_string(getattr(self, name), name, maximum)
        if type(self.owner_scope) is not OwnerScope:
            raise ValidationError("chunk owner scope is invalid")
        exact_int(self.generation, "generation", 1)
        exact_int(self.index_version, "index_version", 1)
        exact_int(self.source_version, "source_version", 1)
        exact_hash(self.source_hash, "source_hash")
        exact_int(self.ordinal, "ordinal")
        exact_hash(self.normalized_text_hash, "normalized_text_hash")
        exact_hash(self.chunk_hash, "chunk_hash")
        if type(self.span) is not SourceSpan:
            raise ValidationError("chunk span is invalid")
        if self.raw_fact is not None and self.memory_tree is not None:
            raise ValidationError("a chunk cannot be both exact raw fact and rebuildable abstraction")


@dataclass(frozen=True, slots=True)
class Citation:
    citation_id: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    source_kind: SourceKind
    source_id: str
    source_version: int
    source_hash: str
    index_id: str
    namespace: str
    index_generation: int
    index_version: int
    chunk: Chunk
    permission_snapshot_id: str | None = None

    def __post_init__(self) -> None:
        for name, maximum in (("citation_id", 200), ("deployment_id", 64), ("domain_id", 80),
                              ("source_id", 200), ("index_id", 200), ("namespace", 500)):
            exact_string(getattr(self, name), name, maximum)
        if type(self.owner_scope) is not OwnerScope or type(self.source_kind) is not SourceKind or type(self.chunk) is not Chunk:
            raise ValidationError("citation scope, kind or chunk is invalid")
        exact_int(self.source_version, "source_version", 1)
        exact_hash(self.source_hash, "source_hash")
        exact_int(self.index_generation, "index_generation", 1)
        exact_int(self.index_version, "index_version", 1)
        if self.permission_snapshot_id is not None:
            exact_hash(self.permission_snapshot_id, "permission_snapshot_id")
        if self.chunk.source_id != self.source_id or self.chunk.source_version != self.source_version:
            raise ValidationError("citation and chunk source identity mismatch")
        if (self.chunk.deployment_id != self.deployment_id or self.chunk.owner_scope != self.owner_scope
                or self.chunk.domain_id != self.domain_id or self.chunk.index_id != self.index_id
                or self.chunk.namespace != self.namespace or self.chunk.generation != self.index_generation
                or self.chunk.index_version != self.index_version
                or self.chunk.source_hash != self.source_hash):
            raise ValidationError("citation and chunk fixed snapshot identity mismatch")


@dataclass(frozen=True, slots=True)
class JobCheckpoint:
    source_watermark: int
    chunk_progress: int
    embedding_batch: int
    vector_receipt: str | None
    verification_progress: int
    attempt: int
    next_eligibility: datetime
    provider_effect_state: str = "none"
    provider_receipt_hash: str | None = None
    provider_receipts: tuple[tuple[str, str, str], ...] = ()
    provider_effect_intents: tuple[tuple[str, str, str], ...] = ()

    def __post_init__(self) -> None:
        for name in ("source_watermark", "chunk_progress", "embedding_batch", "verification_progress"):
            exact_int(getattr(self, name), name)
        exact_int(self.attempt, "attempt", 1)
        if self.vector_receipt is not None:
            exact_string(self.vector_receipt, "vector_receipt", 500)
        exact_time(self.next_eligibility, "next_eligibility")
        if self.provider_effect_state not in {
                "none", "receipt_recorded", "verified", "confirmed_not_applied",
                "unknown", "canceled_after_io"}:
            raise ValidationError("provider effect state is not closed")
        if self.provider_receipt_hash is not None:
            exact_hash(self.provider_receipt_hash, "provider_receipt_hash")
        if (type(self.provider_receipts) is not tuple or len(self.provider_receipts) > 16
                or any(type(item) is not tuple or len(item) != 3
                       or any(type(value) is not str for value in item)
                       for item in self.provider_receipts)):
            raise ValidationError("provider receipts must be exact and bounded")
        stages: set[str] = set()
        provider_context: dict[str, Any] | None = None
        for stage, receipt_id, receipt_json in self.provider_receipts:
            exact_string(stage, "provider receipt stage", 80)
            exact_string(receipt_id, "provider receipt id", 500)
            exact_string(receipt_json, "provider receipt JSON", 1_048_576)
            if stage in stages:
                raise ValidationError("provider receipt stages must be unique")
            stages.add(stage)
            try:
                parsed = json.loads(receipt_json)
            except (TypeError, ValueError):
                raise ValidationError("provider receipt JSON is invalid") from None
            if (type(parsed) is not dict
                    or json.dumps(parsed, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":"), allow_nan=False) != receipt_json):
                raise ValidationError("provider receipt JSON must be a canonical object")
            if set(parsed) != {"context", "effect_class", "outcome", "payload_hash",
                               "receipt_id", "request_hash"}:
                raise ValidationError("provider receipt envelope must be exact and closed")
            context = parsed["context"]
            if (type(context) is not dict or set(context) != {
                    "job_id", "attempt", "lease_holder", "lease_expires_at",
                    "activation_epoch", "lease_epoch", "fencing_token",
                    "deployment_id", "owner_scope", "domain_id", "index_id",
                    "namespace", "generation", "index_version"}):
                raise ValidationError("provider attempt context must be exact and closed")
            if parsed["effect_class"] != stage or parsed["receipt_id"] != receipt_id:
                raise ValidationError("provider receipt identity differs from its checkpoint key")
            if parsed["outcome"] not in {
                    "applied", "verified", "confirmed_not_applied", "unknown"}:
                raise ValidationError("provider receipt outcome is not closed")
            exact_hash(parsed["request_hash"], "provider request hash")
            exact_hash(parsed["payload_hash"], "provider payload hash")
            for name in ("job_id", "lease_holder", "deployment_id", "owner_scope",
                         "domain_id", "index_id", "namespace"):
                exact_string(context[name], f"provider context {name}", 500)
            for name in ("attempt", "generation", "index_version"):
                exact_int(context[name], f"provider context {name}", 1)
            for name in ("activation_epoch", "lease_epoch", "fencing_token"):
                exact_int(context[name], f"provider context {name}")
            try:
                exact_time(datetime.fromisoformat(context["lease_expires_at"]),
                           "provider context lease_expires_at")
            except (TypeError, ValueError):
                raise ValidationError("provider context lease_expires_at is invalid") from None
            if provider_context is not None and provider_context != context:
                raise ValidationError("all provider effects must share one exact attempt context")
            provider_context = context
        if (type(self.provider_effect_intents) is not tuple
                or len(self.provider_effect_intents) > 16):
            raise ValidationError("provider effect intents must be exact and bounded")
        intent_stages: set[str] = set()
        for stage, intent_id, intent_json in self.provider_effect_intents:
            exact_string(stage, "provider intent stage", 80)
            exact_string(intent_id, "provider intent id", 500)
            exact_string(intent_json, "provider intent JSON", 1_048_576)
            if stage in intent_stages:
                raise ValidationError("provider effect intent stages must be unique")
            intent_stages.add(stage)
            try:
                parsed = json.loads(intent_json)
            except (TypeError, ValueError):
                raise ValidationError("provider effect intent JSON is invalid") from None
            if (type(parsed) is not dict
                    or set(parsed) != {"context", "effect_class", "intent_id",
                                      "request_hash"}
                    or parsed["effect_class"] != stage
                    or parsed["intent_id"] != intent_id
                    or json.dumps(parsed, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":"), allow_nan=False) != intent_json):
                raise ValidationError("provider effect intent must be exact canonical JSON")
            exact_hash(parsed["request_hash"], "provider intent request hash")
            context = parsed["context"]
            if (type(context) is not dict or set(context) != {
                    "job_id", "attempt", "lease_holder", "lease_expires_at",
                    "activation_epoch", "lease_epoch", "fencing_token",
                    "deployment_id", "owner_scope", "domain_id", "index_id",
                    "namespace", "generation", "index_version"}):
                raise ValidationError("provider intent context must be exact and closed")
            for name in ("job_id", "lease_holder", "deployment_id", "owner_scope",
                         "domain_id", "index_id", "namespace"):
                exact_string(context[name], f"provider intent context {name}", 500)
            for name in ("attempt", "generation", "index_version"):
                exact_int(context[name], f"provider intent context {name}", 1)
            for name in ("activation_epoch", "lease_epoch", "fencing_token"):
                exact_int(context[name], f"provider intent context {name}")
            try:
                exact_time(datetime.fromisoformat(context["lease_expires_at"]),
                           "provider intent lease_expires_at")
            except (TypeError, ValueError):
                raise ValidationError("provider intent lease_expires_at is invalid") from None
            if provider_context is not None and provider_context != context:
                raise ValidationError("intents and receipts must share one exact attempt context")
            provider_context = context


@dataclass(frozen=True, slots=True)
class RetrievalJob:
    job_id: str
    operation_id: str
    kind: JobKind
    source_id: str | None
    source_version: int
    index_id: str
    target_generation: int
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    state: JobState
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    attempt: int
    deadline: datetime
    checkpoint: JobCheckpoint | None = None
    skipped_source_versions: tuple[int, ...] = ()
    lease_holder: str | None = None
    lease_expires_at: datetime | None = None

    def __post_init__(self) -> None:
        for name, maximum in (("job_id", 200), ("operation_id", 200), ("index_id", 200),
                              ("deployment_id", 64), ("domain_id", 80)):
            exact_string(getattr(self, name), name, maximum)
        if self.source_id is not None:
            exact_string(self.source_id, "source_id")
        if type(self.kind) is not JobKind or type(self.owner_scope) is not OwnerScope or type(self.state) is not JobState:
            raise ValidationError("job kind, scope or state is invalid")
        for name in ("source_version", "target_generation", "version", "attempt"):
            exact_int(getattr(self, name), name, 1)
        for name in ("activation_epoch", "lease_epoch", "fencing_token"):
            exact_int(getattr(self, name), name)
        exact_time(self.deadline, "deadline")
        if self.lease_holder is not None:
            exact_string(self.lease_holder, "lease_holder", 200)
        if self.lease_expires_at is not None:
            exact_time(self.lease_expires_at, "lease_expires_at")
        if self.state in {JobState.LEASED, JobState.RUNNING, JobState.CHECKPOINTED} and (
                self.lease_holder is None or self.lease_expires_at is None):
            raise ValidationError("leased work requires holder and expiry")
        if len(self.skipped_source_versions) > 1000 or tuple(sorted(set(self.skipped_source_versions))) != self.skipped_source_versions:
            raise ValidationError("skipped source versions must be sorted, unique and bounded")

    @property
    def resource_id(self) -> str:
        exact_string(self.job_id, "job.resource_id", 200)
        return self.job_id

    @property
    def guard(self) -> Guard:
        return Guard(self.version, self.source_version, self.target_generation, self.activation_epoch, self.lease_epoch, self.fencing_token)

    def can_renew_automatic_window(self, now: datetime) -> bool:
        """Incremental windows are internal I/O bounds, not queued task expiry."""
        checkpoint = self.checkpoint
        return (self.kind is JobKind.INCREMENTAL
                and self.state in {JobState.QUEUED, JobState.FAILED}
                and self.deadline <= now
                and (checkpoint is None or (
                    checkpoint.provider_effect_state == 'none'
                    and not checkpoint.provider_effect_intents
                    and not checkpoint.provider_receipts
                    and checkpoint.provider_receipt_hash is None
                    and checkpoint.vector_receipt is None
                    and checkpoint.chunk_progress == checkpoint.embedding_batch == checkpoint.verification_progress == 0)))

    def renew_automatic_window(self, expected: Guard, *, now: datetime, deadline: datetime) -> "RetrievalJob":
        if expected != self.guard:
            raise VersionConflict()
        exact_time(now, 'now')
        exact_time(deadline, 'deadline')
        if not self.can_renew_automatic_window(now) or deadline <= now:
            raise StateConflict('automatic window renewal requires expired incremental work with no provider effects')
        # No provider attempt was dispatched. Retain its attempt count and
        # checkpoint; a fresh lease will advance the fencing token before I/O.
        return replace(self, state=JobState.QUEUED, version=self.version + 1,
                       deadline=deadline, lease_holder=None, lease_expires_at=None)

    def transition(self, target: JobState, expected: Guard, *, checkpoint: JobCheckpoint | None = None,
                   lease_holder: str | None = None,
                   lease_expires_at: datetime | None = None) -> "RetrievalJob":
        if expected != self.guard:
            raise VersionConflict()
        if target not in JOB_TRANSITIONS.get(self.state, frozenset()):
            raise StateConflict()
        if target is JobState.QUEUED and self.state is JobState.FAILED and self.attempt >= 5:
            raise StateConflict("bounded retrieval job attempts are exhausted")
        if target is JobState.LEASED:
            exact_string(lease_holder, "lease_holder", 200)
            exact_time(lease_expires_at, "lease_expires_at")
        next_holder = lease_holder if target is JobState.LEASED else self.lease_holder
        next_expiry = lease_expires_at if target is JobState.LEASED else self.lease_expires_at
        if target is JobState.QUEUED:
            next_holder, next_expiry = None, None
        return replace(self, state=target, version=self.version + 1,
                       attempt=self.attempt + (1 if target is JobState.QUEUED else 0),
                       lease_epoch=self.lease_epoch + (1 if target is JobState.LEASED else 0),
                       fencing_token=self.fencing_token + (1 if target is JobState.LEASED else 0),
                       checkpoint=checkpoint or self.checkpoint,
                       lease_holder=next_holder, lease_expires_at=next_expiry)

    def record_terminal_checkpoint(self, expected: Guard, checkpoint: JobCheckpoint) -> "RetrievalJob":
        if expected != self.guard or self.state not in (JobState.CANCELED, JobState.FAILED):
            raise VersionConflict("terminal checkpoint guard does not match")
        if type(checkpoint) is not JobCheckpoint:
            raise ValidationError("terminal checkpoint is invalid")
        return replace(self, version=self.version + 1, checkpoint=checkpoint)


@dataclass(frozen=True, slots=True)
class QuerySpec:
    query_id: str
    text: str
    domains: tuple[str, ...]
    mode: QueryMode
    top_k: int
    per_domain_limit: int
    minimum_score: float
    candidate_limit: int
    context_budget: int
    deadline_ms: int
    allow_degraded: bool
    metadata_filters: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        exact_string(self.query_id, "query_id")
        exact_string(self.text, "query text", 16_000)
        if type(self.domains) is not tuple or not self.domains or len(self.domains) > 32 or len(set(self.domains)) != len(self.domains):
            raise ValidationError("query domains must be explicit, nonempty, unique and bounded")
        if type(self.mode) is not QueryMode:
            raise ValidationError("query mode is invalid")
        exact_int(self.top_k, "top_k", 1, 50)
        exact_int(self.per_domain_limit, "per_domain_limit", 1, 50)
        exact_int(self.candidate_limit, "candidate_limit", self.top_k, 1000)
        exact_int(self.context_budget, "context_budget", 1, 200_000)
        exact_int(self.deadline_ms, "deadline_ms", 50, 60_000)
        if type(self.minimum_score) is not float or not math.isfinite(self.minimum_score) or not 0.0 <= self.minimum_score <= 1.0:
            raise ValidationError("minimum_score must be a finite float in [0,1]")
        if type(self.allow_degraded) is not bool or len(self.metadata_filters) > 32:
            raise ValidationError("query degraded choice or metadata filter count is invalid")


@dataclass(frozen=True, slots=True)
class Candidate:
    chunk_id: str
    chunk_hash: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    index_id: str
    namespace: str
    index_version: int
    source_id: str
    source_version: int
    source_hash: str
    source_span: SourceSpan
    chunk_ordinal: int
    generation: int
    vector_score: float | None
    lexical_score: float | None
    metadata: tuple[tuple[str, str], ...]
    permission_snapshot_id: str

    def __post_init__(self) -> None:
        exact_string(self.chunk_id, "chunk_id")
        exact_hash(self.chunk_hash, "chunk_hash")
        exact_string(self.deployment_id, "deployment_id", 64)
        if type(self.owner_scope) is not OwnerScope:
            raise ValidationError("candidate owner scope is invalid")
        exact_string(self.domain_id, "domain_id", 80)
        exact_string(self.index_id, "index_id")
        exact_string(self.namespace, "namespace", 500)
        exact_int(self.index_version, "index_version", 1)
        exact_string(self.source_id, "source_id")
        exact_int(self.source_version, "source_version", 1)
        exact_hash(self.source_hash, "source_hash")
        if type(self.source_span) is not SourceSpan:
            raise ValidationError("candidate source span is invalid")
        exact_int(self.chunk_ordinal, "chunk_ordinal")
        exact_int(self.generation, "generation", 1)
        exact_hash(self.permission_snapshot_id, "permission_snapshot_id")
        for score in (self.vector_score, self.lexical_score):
            if score is not None and (type(score) is not float or not math.isfinite(score)):
                raise ValidationError("candidate scores must be finite floats")
        if (type(self.metadata) is not tuple or len(self.metadata) > 32
                or any(type(item) is not tuple or len(item) != 2
                       or type(item[0]) is not str or type(item[1]) is not str
                       for item in self.metadata)):
            raise ValidationError("candidate metadata must be exact, closed and bounded")
        if (len({item[0] for item in self.metadata}) != len(self.metadata)
                or tuple(sorted(self.metadata)) != self.metadata):
            raise ValidationError("candidate metadata must be unique and canonical")


@dataclass(frozen=True, slots=True)
class RankedCandidate:
    candidate: Candidate
    fusion_score: float
    vector_rank: int | None
    lexical_rank: int | None


@dataclass(frozen=True, slots=True)
class RetrievalEvent:
    event_id: str
    stream_id: str
    stream_sequence: int
    event_type: str
    correlation_id: str
    deployment_id: str
    owner_scope: OwnerScope
    resource_id: str
    resource_version: int
    occurred_at: datetime
    attributes: tuple[tuple[str, str | int | bool], ...] = ()

    def __post_init__(self) -> None:
        for name, maximum in (("event_id", 200), ("stream_id", 500), ("event_type", 120),
                              ("correlation_id", 200), ("deployment_id", 64), ("resource_id", 200)):
            exact_string(getattr(self, name), name, maximum)
        exact_int(self.stream_sequence, "stream_sequence", 1)
        exact_int(self.resource_version, "resource_version")
        exact_time(self.occurred_at, "occurred_at")
        if len(self.attributes) > 32 or any(type(value) not in (str, int, bool) for _, value in self.attributes):
            raise ValidationError("event attributes must be closed, bounded and contain no text payloads or vectors")


@dataclass(frozen=True, slots=True)
class IdempotencyBinding:
    principal_id: str
    deployment_id: str
    owner_scope: OwnerScope
    key: str
    operation: str
    resource_id: str
    domain_id: str
    source_version: int
    generation: int
    request_hash: str
    response: object

    def __post_init__(self) -> None:
        for name, maximum in (("principal_id", 200), ("deployment_id", 64), ("key", 200),
                              ("operation", 120), ("resource_id", 200), ("domain_id", 80)):
            exact_string(getattr(self, name), name, maximum)
        if type(self.owner_scope) is not OwnerScope:
            raise ValidationError("idempotency owner scope is invalid")
        exact_int(self.source_version, "source_version")
        exact_int(self.generation, "generation")
        exact_hash(self.request_hash, "request_hash")

    def matches(self, *, principal: Principal, operation: str, resource_id: str,
                domain_id: str, source_version: int, generation: int, request_hash: str) -> bool:
        return (self.principal_id == principal.principal_id and self.deployment_id == principal.deployment_id
                and self.owner_scope == principal.owner_scope and self.operation == operation
                and self.resource_id == resource_id and self.domain_id == domain_id
                and self.source_version == source_version and self.generation == generation
                and self.request_hash == request_hash)
