"""Closed immutable values and recovery state machine for CMP-04.

This module has no provider, network, browser, process, or persistence side effects.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math
from pathlib import PurePath
import re
from typing import Any, Mapping, Sequence

from .errors import PermissionDenied, StateConflict, ValidationError, VersionConflict


def exact_string(value: Any, name: str, maximum: int = 200, *, allow_empty: bool = False) -> str:
    minimum = 0 if allow_empty else 1
    if type(value) is not str or not minimum <= len(value) <= maximum:
        raise ValidationError(f"{name} is outside its declared string bounds")
    return value


def exact_int(value: Any, name: str, minimum: int = 0, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValidationError(f"{name} is outside its declared integer bounds")
    return value


def exact_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ValidationError(f"{name} must be boolean")
    return value


def exact_hash(value: Any, name: str) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
        raise ValidationError(f"{name} must be a SHA-256 digest")
    return value.lower()


def exact_time(value: Any, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise ValidationError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def canonical_hash(value: Any) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                             allow_nan=False, default=lambda item: item.value if isinstance(item, Enum) else str(item))
    except (TypeError, ValueError) as exc:
        raise ValidationError("canonical value must be finite JSON") from exc
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class OwnerScope:
    value: str

    def __post_init__(self) -> None:
        exact_string(self.value, "owner_scope", 500)
        if self.value.endswith("/") or "//" in self.value or self.value.startswith("/"):
            raise ValidationError("owner_scope must be canonical")

    def contains(self, other: "OwnerScope") -> bool:
        return type(other) is OwnerScope and (other.value == self.value or other.value.startswith(self.value + "/"))


@dataclass(frozen=True, slots=True)
class ToolPrincipal:
    principal_id: str
    deployment_id: str
    owner_scope: OwnerScope
    permissions: frozenset[str]
    domains: frozenset[str]

    def __post_init__(self) -> None:
        exact_string(self.principal_id, "principal_id")
        exact_string(self.deployment_id, "deployment_id", 64)
        if type(self.owner_scope) is not OwnerScope or type(self.permissions) is not frozenset or type(self.domains) is not frozenset:
            raise ValidationError("principal declares noncanonical authorization values")
        if len(self.permissions) > 128 or not 1 <= len(self.domains) <= 32:
            raise ValidationError("principal authorization set is outside bounds")
        for item in (*self.permissions, *self.domains):
            exact_string(item, "authorization value", 200)

    def require(self, *, deployment_id: str, owner_scope: OwnerScope, permission: str,
                domains: Sequence[str] = ()) -> None:
        if (deployment_id != self.deployment_id or not self.owner_scope.contains(owner_scope)
                or permission not in self.permissions or any(domain not in self.domains for domain in domains)):
            raise PermissionDenied("deployment, owner, permission, or domain denied")


@dataclass(frozen=True, slots=True)
class ExecutionGuard:
    resource_version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int

    def __post_init__(self) -> None:
        exact_int(self.resource_version, "resource_version")
        exact_int(self.activation_epoch, "activation_epoch")
        exact_int(self.lease_epoch, "lease_epoch")
        exact_int(self.fencing_token, "fencing_token")


class ExecutionState(str, Enum):
    ACCEPTED = "accepted"
    LEASED = "leased"
    RUNNING = "running"
    CHECKPOINTED = "checkpointed"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    FAILED_CONFIRMED_NOT_APPLIED = "failed_confirmed_not_applied"
    CANCELED = "canceled"
    UNKNOWN = "unknown"


class EffectOutcome(str, Enum):
    APPLIED = "applied"
    VERIFIED = "verified"
    CONFIRMED_NOT_APPLIED = "confirmed_not_applied"
    UNKNOWN = "unknown"


TERMINAL_STATES = frozenset({ExecutionState.SUCCEEDED, ExecutionState.FAILED,
    ExecutionState.FAILED_CONFIRMED_NOT_APPLIED, ExecutionState.CANCELED, ExecutionState.UNKNOWN})


@dataclass(frozen=True, slots=True)
class ResourceLease:
    resource_id: str
    holder_id: str
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    expires_at: datetime

    def __post_init__(self) -> None:
        exact_string(self.resource_id, "resource_id")
        exact_string(self.holder_id, "holder_id")
        exact_int(self.activation_epoch, "activation_epoch")
        exact_int(self.lease_epoch, "lease_epoch", 1)
        exact_int(self.fencing_token, "fencing_token", 1)
        exact_time(self.expires_at, "expires_at")


@dataclass(frozen=True, slots=True)
class OwnedProcessIdentity:
    pid: int
    image_path: str
    start_time: datetime
    owner_token: str
    listener_host: str
    listener_port: int
    activation_epoch: int

    def __post_init__(self) -> None:
        exact_int(self.pid, "pid", 1)
        exact_string(self.image_path, "image_path", 4096)
        if not PurePath(self.image_path).is_absolute():
            raise ValidationError("process image_path must be absolute")
        exact_time(self.start_time, "start_time")
        exact_string(self.owner_token, "owner_token", 500)
        if self.listener_host not in ("localhost", "127.0.0.1", "::1"):
            raise PermissionDenied("process listener must be loopback")
        exact_int(self.listener_port, "listener_port", 1, 65535)
        exact_int(self.activation_epoch, "activation_epoch", 1)

    def owns_exactly(self, observed: "OwnedProcessIdentity") -> bool:
        return type(observed) is OwnedProcessIdentity and observed == self


@dataclass(frozen=True, slots=True)
class ToolReceipt:
    receipt_id: str
    operation_id: str
    attempt: int
    request_hash: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    tool_id: str
    action: str
    lease_holder: str
    lease_expires_at: datetime
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    outcome: EffectOutcome
    effect_fingerprint: str
    recorded_at: datetime
    detail_code: str

    def __post_init__(self) -> None:
        exact_string(self.receipt_id, "receipt_id")
        exact_string(self.operation_id, "operation_id")
        exact_int(self.attempt, "attempt", 1)
        exact_hash(self.request_hash, "request_hash")
        exact_string(self.deployment_id, "deployment_id", 64)
        if type(self.owner_scope) is not OwnerScope:
            raise ValidationError("receipt owner_scope is invalid")
        for name in ("domain_id", "tool_id", "action", "lease_holder"):
            exact_string(getattr(self, name), name)
        exact_time(self.lease_expires_at, "lease_expires_at")
        exact_int(self.activation_epoch, "activation_epoch")
        exact_int(self.lease_epoch, "lease_epoch", 1)
        exact_int(self.fencing_token, "fencing_token", 1)
        if type(self.outcome) is not EffectOutcome:
            raise ValidationError("receipt outcome is not closed")
        exact_hash(self.effect_fingerprint, "effect_fingerprint")
        exact_time(self.recorded_at, "recorded_at")
        exact_string(self.detail_code, "detail_code", 80)

    def matches(self, intent: "ToolExecutionIntent") -> bool:
        return type(intent) is ToolExecutionIntent and (
            self.operation_id, self.attempt, self.request_hash,
            self.deployment_id, self.owner_scope, self.domain_id,
            self.tool_id, self.action, self.lease_holder,
            self.lease_expires_at, self.activation_epoch,
            self.lease_epoch, self.fencing_token) == (
            intent.operation_id, intent.attempt, intent.request_hash,
            intent.deployment_id, intent.owner_scope, intent.domain_id,
            intent.tool_id, intent.action, intent.lease_holder,
            intent.lease_expires_at, intent.activation_epoch,
            intent.lease_epoch, intent.fencing_token)


@dataclass(frozen=True, slots=True)
class ToolExecutionIntent:
    operation_id: str
    request_id: str
    idempotency_key: str
    tool_id: str
    action: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    request_hash: str
    deadline_at: datetime
    state: ExecutionState = ExecutionState.ACCEPTED
    version: int = 0
    attempt: int = 0
    activation_epoch: int = 0
    lease_epoch: int = 0
    fencing_token: int = 0
    lease_holder: str | None = None
    lease_expires_at: datetime | None = None
    checkpoint_hash: str | None = None
    receipt: ToolReceipt | None = None
    owned_process: OwnedProcessIdentity | None = None
    cancel_requested: bool = False

    def __post_init__(self) -> None:
        for name, maximum in (("operation_id", 200), ("request_id", 128), ("idempotency_key", 200),
                              ("tool_id", 200), ("action", 200), ("deployment_id", 64), ("domain_id", 80)):
            exact_string(getattr(self, name), name, maximum)
        if len(self.idempotency_key) < 8 or type(self.owner_scope) is not OwnerScope:
            raise ValidationError("idempotency key or owner scope is invalid")
        exact_hash(self.request_hash, "request_hash")
        exact_time(self.deadline_at, "deadline_at")
        if type(self.state) is not ExecutionState:
            raise ValidationError("execution state is not closed")
        for name in ("version", "attempt", "activation_epoch", "lease_epoch", "fencing_token"):
            exact_int(getattr(self, name), name)
        if self.lease_holder is not None:
            exact_string(self.lease_holder, "lease_holder")
        if self.lease_expires_at is not None:
            exact_time(self.lease_expires_at, "lease_expires_at")
        if self.checkpoint_hash is not None:
            exact_hash(self.checkpoint_hash, "checkpoint_hash")
        exact_bool(self.cancel_requested, "cancel_requested")
        if self.receipt is not None and not self.receipt.matches(self):
            raise ValidationError("receipt does not bind the exact operation attempt")
        if self.owned_process is not None and type(self.owned_process) is not OwnedProcessIdentity:
            raise ValidationError("owned process identity is invalid")

    @property
    def guard(self) -> ExecutionGuard:
        return ExecutionGuard(self.version, self.activation_epoch, self.lease_epoch, self.fencing_token)

    def claim(self, expected: ExecutionGuard, lease: ResourceLease, now: datetime) -> "ToolExecutionIntent":
        if expected != self.guard or self.state not in (ExecutionState.ACCEPTED, ExecutionState.FAILED_CONFIRMED_NOT_APPLIED):
            raise VersionConflict("intent is not claimable at the supplied guard")
        if (lease.resource_id != self.operation_id or lease.lease_epoch <= self.lease_epoch
                or lease.fencing_token <= self.fencing_token or lease.activation_epoch < self.activation_epoch
                or lease.expires_at <= exact_time(now, "now")):
            raise VersionConflict("lease is stale or belongs to another resource")
        return replace(self, state=ExecutionState.LEASED, version=self.version + 1,
                       attempt=self.attempt + 1, activation_epoch=lease.activation_epoch,
                       lease_epoch=lease.lease_epoch, fencing_token=lease.fencing_token,
                       lease_holder=lease.holder_id, lease_expires_at=lease.expires_at,
                       checkpoint_hash=None, receipt=None, owned_process=None)

    def start(self, expected: ExecutionGuard, holder_id: str, now: datetime) -> "ToolExecutionIntent":
        self._require_live_lease(expected, holder_id, now)
        if self.state is not ExecutionState.LEASED:
            raise StateConflict("only a leased intent may start")
        return replace(self, state=ExecutionState.RUNNING, version=self.version + 1)

    def bind_owned_process(self, expected: ExecutionGuard,
                           identity: OwnedProcessIdentity) -> "ToolExecutionIntent":
        if expected != self.guard or self.state not in (
                ExecutionState.LEASED, ExecutionState.RUNNING):
            raise VersionConflict("owned process may bind only to the current active attempt")
        if type(identity) is not OwnedProcessIdentity or self.owned_process is not None:
            raise ValidationError("owned process identity is absent, invalid, or already bound")
        return replace(self, owned_process=identity, version=self.version + 1)

    def checkpoint(self, expected: ExecutionGuard, holder_id: str, now: datetime,
                   checkpoint_hash: str) -> "ToolExecutionIntent":
        self._require_live_lease(expected, holder_id, now)
        if self.state not in (ExecutionState.RUNNING, ExecutionState.CHECKPOINTED):
            raise StateConflict("only a running intent may checkpoint")
        return replace(self, state=ExecutionState.CHECKPOINTED, version=self.version + 1,
                       checkpoint_hash=exact_hash(checkpoint_hash, "checkpoint_hash"))

    def finish(self, expected: ExecutionGuard, holder_id: str, now: datetime,
               receipt: ToolReceipt, *, canceled: bool = False) -> "ToolExecutionIntent":
        self._require_live_lease(expected, holder_id, now)
        if self.state not in (ExecutionState.RUNNING, ExecutionState.CHECKPOINTED):
            raise StateConflict("only an active attempt may finish")
        if not receipt.matches(self):
            raise VersionConflict("receipt changed exact attempt identity")
        target = (ExecutionState.UNKNOWN if receipt.outcome is EffectOutcome.UNKNOWN
                  else ExecutionState.FAILED_CONFIRMED_NOT_APPLIED
                  if receipt.outcome is EffectOutcome.CONFIRMED_NOT_APPLIED
                  else ExecutionState.CANCELED if canceled or self.cancel_requested
                  else ExecutionState.SUCCEEDED)
        return replace(self, state=target, version=self.version + 1, receipt=receipt)

    def request_cancel(self, expected: ExecutionGuard) -> "ToolExecutionIntent":
        if expected != self.guard:
            raise VersionConflict()
        if self.state in TERMINAL_STATES:
            return self
        if self.state is ExecutionState.ACCEPTED:
            return replace(self, state=ExecutionState.CANCELED, version=self.version + 1,
                           cancel_requested=True)
        return replace(self, version=self.version + 1, cancel_requested=True)

    def reconcile(self, expected: ExecutionGuard, receipt: ToolReceipt) -> "ToolExecutionIntent":
        if expected != self.guard or self.state is not ExecutionState.UNKNOWN:
            raise VersionConflict("only UNKNOWN may be authoritatively reconciled")
        if not receipt.matches(self):
            raise VersionConflict("reconciliation changed attempt identity")
        target = (ExecutionState.UNKNOWN if receipt.outcome is EffectOutcome.UNKNOWN
                  else ExecutionState.FAILED_CONFIRMED_NOT_APPLIED
                  if receipt.outcome is EffectOutcome.CONFIRMED_NOT_APPLIED
                  else ExecutionState.CANCELED if self.cancel_requested else ExecutionState.SUCCEEDED)
        return replace(self, state=target, version=self.version + 1, receipt=receipt)

    def _require_live_lease(self, expected: ExecutionGuard, holder_id: str, now: datetime) -> None:
        current = exact_time(now, "now")
        if (expected != self.guard or holder_id != self.lease_holder or self.lease_expires_at is None
                or self.lease_expires_at <= current or current >= self.deadline_at):
            raise VersionConflict("lease, fence, holder, or deadline is stale")


class SourceKind(str, Enum):
    MEMORY_RECORD = "memory_record"
    KNOWLEDGE_ARTIFACT = "knowledge_artifact"
    TOOL_LOG = "tool_log"
    PROJECT_DOCUMENT = "project_document"


class QueryIntent(str, Enum):
    SEMANTIC = "semantic"
    EXACT_TOOL_LOG = "exact_tool_log"
    MEMORY_TREE_NAVIGATION = "memory_tree_navigation"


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
class RetrievalSourceFeedEvent:
    event_id: str
    event_version: int
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    source_id: str
    source_kind: SourceKind
    source_version: int
    content_hash: str
    operation: str
    watermark: int
    correlation_id: str
    raw_fact: RawFactIdentity
    retention_state: str

    def __post_init__(self) -> None:
        for name, maximum in (("event_id", 200), ("deployment_id", 64), ("domain_id", 80),
                              ("source_id", 200), ("operation", 40), ("correlation_id", 200),
                              ("retention_state", 80)):
            exact_string(getattr(self, name), name, maximum)
        exact_int(self.event_version, "event_version", 1)
        exact_int(self.source_version, "source_version", 1)
        exact_int(self.watermark, "watermark")
        exact_hash(self.content_hash, "content_hash")
        if type(self.owner_scope) is not OwnerScope or self.source_kind is not SourceKind.TOOL_LOG:
            raise ValidationError("tool feed must carry canonical owner scope and tool_log kind")
        if self.operation not in ("committed", "updated", "tombstoned"):
            raise ValidationError("source operation is not closed")
        if self.retention_state not in ("retained", "retention_limited", "tombstoned"):
            raise ValidationError("retention state is not closed")
        if self.raw_fact.correlation_id != self.correlation_id:
            raise ValidationError("feed correlation does not bind raw fact")


@dataclass(frozen=True, slots=True)
class ToolIdempotencyBinding:
    principal_id: str
    deployment_id: str
    owner_scope: OwnerScope
    idempotency_key: str
    operation_id: str
    request_hash: str
    response_version: int

    def __post_init__(self) -> None:
        for name, maximum in (("principal_id", 200), ("deployment_id", 64),
                              ("idempotency_key", 200), ("operation_id", 200)):
            exact_string(getattr(self, name), name, maximum)
        if type(self.owner_scope) is not OwnerScope:
            raise ValidationError("idempotency owner scope is invalid")
        exact_hash(self.request_hash, "request_hash")
        exact_int(self.response_version, "response_version")


@dataclass(frozen=True, slots=True)
class ToolAtomicCommit:
    expected: ToolExecutionIntent | None
    replacement: ToolExecutionIntent
    idempotency: ToolIdempotencyBinding | None
    audit_event_type: str
    lifecycle_event_type: str
    correlation_id: str
    raw_feed_outbox: RetrievalSourceFeedEvent | None = None
    detail: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if type(self.replacement) is not ToolExecutionIntent:
            raise ValidationError("atomic commit replacement is invalid")
        if self.expected is not None and type(self.expected) is not ToolExecutionIntent:
            raise ValidationError("atomic commit expected value is invalid")
        if self.idempotency is not None and type(self.idempotency) is not ToolIdempotencyBinding:
            raise ValidationError("atomic idempotency binding is invalid")
        for name in ("audit_event_type", "lifecycle_event_type", "correlation_id"):
            exact_string(getattr(self, name), name)
        if (self.raw_feed_outbox is not None
                and type(self.raw_feed_outbox) is not RetrievalSourceFeedEvent):
            raise ValidationError("raw feed outbox value is invalid")
        if len(self.detail) > 32 or any(
                type(item) is not tuple or len(item) != 2
                or any(type(value) is not str for value in item)
                for item in self.detail):
            raise ValidationError("atomic commit detail is not closed and bounded")


@dataclass(frozen=True, slots=True)
class BuildIndexRequest:
    request_id: str
    source_id: str
    source_version: int
    domain_id: str
    index_policy_id: str
    expected_version: int
    expected_activation_epoch: int
    expected_lease_epoch: int
    fencing_token: int
    deadline_ms: int

    def __post_init__(self) -> None:
        for name, maximum in (("request_id", 128), ("source_id", 200), ("domain_id", 80), ("index_policy_id", 200)):
            exact_string(getattr(self, name), name, maximum)
        exact_int(self.source_version, "source_version", 1)
        for name in ("expected_version", "expected_activation_epoch", "expected_lease_epoch", "fencing_token"):
            exact_int(getattr(self, name), name)
        exact_int(self.deadline_ms, "deadline_ms", 100, 3_600_000)

    @property
    def fingerprint(self) -> str:
        return canonical_hash({name: getattr(self, name) for name in self.__slots__})


@dataclass(frozen=True, slots=True)
class BuildIndexResponse:
    kind: str
    resource_id: str
    version: int
    state: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str | None
    fingerprint: str

    def __post_init__(self) -> None:
        if self.kind != "retrieval_job" or self.state == "ready":
            raise ValidationError("build response kind/state is invalid")
        exact_string(self.resource_id, "resource_id")
        exact_int(self.version, "version")
        exact_string(self.state, "state", 80)
        exact_string(self.deployment_id, "deployment_id", 64)
        if type(self.owner_scope) is not OwnerScope:
            raise ValidationError("owner_scope is invalid")
        if self.domain_id is not None:
            exact_string(self.domain_id, "domain_id", 80)
        exact_hash(self.fingerprint, "fingerprint")


@dataclass(frozen=True, slots=True)
class MetadataFilter:
    operation_id: str | None
    event_type: str | None
    correlation_id: str | None
    tool_id: str | None
    source_ids: tuple[str, ...] = ()
    source_kinds: tuple[SourceKind, ...] = ()

    def __post_init__(self) -> None:
        for name in ("operation_id", "event_type", "correlation_id", "tool_id"):
            value = getattr(self, name)
            if value is not None:
                exact_string(value, name)
        if type(self.source_ids) is not tuple or len(self.source_ids) > 200 or len(set(self.source_ids)) != len(self.source_ids):
            raise ValidationError("source_ids must be a bounded unique tuple")
        if type(self.source_kinds) is not tuple or len(self.source_kinds) > 4 or len(set(self.source_kinds)) != len(self.source_kinds):
            raise ValidationError("source_kinds must be a bounded unique tuple")

    @property
    def has_exact_tool_selector(self) -> bool:
        return any(getattr(self, name) is not None for name in (
            "operation_id", "event_type", "correlation_id", "tool_id"))


@dataclass(frozen=True, slots=True)
class TreeSelector:
    root_node_id: str | None
    parent_node_id: str | None
    max_depth: int
    include_ancestors: bool
    include_children: bool

    def __post_init__(self) -> None:
        if self.root_node_id is not None:
            exact_string(self.root_node_id, "root_node_id")
        if self.parent_node_id is not None:
            exact_string(self.parent_node_id, "parent_node_id")
        exact_int(self.max_depth, "max_depth", 0, 32)
        exact_bool(self.include_ancestors, "include_ancestors")
        exact_bool(self.include_children, "include_children")


@dataclass(frozen=True, slots=True)
class DomainQueryRequest:
    request_id: str
    query_text: str
    query_intent: QueryIntent
    domains: tuple[str, ...]
    top_k: int
    per_domain_limit: int
    metadata_filter: MetadataFilter
    tree_selector: TreeSelector
    generation_policy: str
    exact_generations: tuple[str, ...]
    retrieval_mode: str
    allow_degraded_full_text: bool
    minimum_score: float
    context_budget_tokens: int
    deadline_ms: int

    def __post_init__(self) -> None:
        exact_string(self.request_id, "request_id", 128)
        exact_string(self.query_text, "query_text", 200_000)
        if type(self.query_intent) is not QueryIntent:
            raise ValidationError("query_intent is not closed")
        if type(self.domains) is not tuple or not 1 <= len(self.domains) <= 32 or len(set(self.domains)) != len(self.domains):
            raise ValidationError("domains must be explicit, nonempty, bounded, and unique")
        for domain in self.domains:
            exact_string(domain, "domain_id", 80)
        exact_int(self.top_k, "top_k", 1, 50)
        exact_int(self.per_domain_limit, "per_domain_limit", 1, 1000)
        if type(self.metadata_filter) is not MetadataFilter or type(self.tree_selector) is not TreeSelector:
            raise ValidationError("query selectors are not canonical")
        if self.generation_policy not in ("active_ready", "exact"):
            raise ValidationError("generation_policy is not closed")
        if type(self.exact_generations) is not tuple or len(self.exact_generations) > 32 or len(set(self.exact_generations)) != len(self.exact_generations):
            raise ValidationError("exact_generations is invalid")
        if (self.generation_policy == "exact") != bool(self.exact_generations):
            raise ValidationError("exact generations and generation policy disagree")
        if self.retrieval_mode not in ("hybrid", "vector"):
            raise ValidationError("retrieval_mode is not closed")
        exact_bool(self.allow_degraded_full_text, "allow_degraded_full_text")
        if type(self.minimum_score) not in (int, float) or isinstance(self.minimum_score, bool) or not math.isfinite(self.minimum_score) or self.minimum_score < 0:
            raise ValidationError("minimum_score must be finite and nonnegative")
        exact_int(self.context_budget_tokens, "context_budget_tokens", 1, 50_000)
        exact_int(self.deadline_ms, "deadline_ms", 100, 300_000)
        if self.query_intent is QueryIntent.EXACT_TOOL_LOG and not self.metadata_filter.has_exact_tool_selector:
            raise ValidationError("exact_tool_log requires an exact metadata selector")
        if self.query_intent is QueryIntent.MEMORY_TREE_NAVIGATION and not (
                self.tree_selector.root_node_id or self.tree_selector.parent_node_id):
            raise ValidationError("memory_tree_navigation requires a node selector")

    @property
    def fingerprint(self) -> str:
        return canonical_hash(self)


@dataclass(frozen=True, slots=True)
class SourceSpan:
    kind: str
    encoding: str
    start: int
    end_exclusive: int
    span_hash: str

    def __post_init__(self) -> None:
        if self.kind not in ("byte", "page") or self.encoding != "UTF-8":
            raise ValidationError("source span kind/encoding is invalid")
        exact_int(self.start, "span.start")
        exact_int(self.end_exclusive, "span.end_exclusive", 1)
        if self.end_exclusive <= self.start:
            raise ValidationError("source span must be nonempty")
        exact_hash(self.span_hash, "span_hash")


@dataclass(frozen=True, slots=True)
class CitationRef:
    citation_id: str
    source_id: str
    source_version: int
    content_hash: str
    chunk_id: str
    chunk_hash: str
    span: SourceSpan

    def __post_init__(self) -> None:
        for name in ("citation_id", "source_id", "chunk_id"):
            exact_string(getattr(self, name), name)
        exact_int(self.source_version, "source_version", 1)
        exact_hash(self.content_hash, "content_hash")
        exact_hash(self.chunk_hash, "chunk_hash")
        if type(self.span) is not SourceSpan:
            raise ValidationError("citation span is invalid")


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
class QueryExplanation:
    retrieval_mode: str
    authority_kind: str
    matched_fields: tuple[str, ...]
    exact_match: bool
    stale: bool
    redaction_applied: bool
    summary_navigation: bool
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        modes = {"hybrid", "vector", "degraded_full_text", "exact_metadata", "tree_navigation"}
        authorities = {"raw_authoritative_fact", "rebuildable_abstraction", "immutable_source_content"}
        fields = {"content", "operation_id", "event_type", "correlation_id", "tool_id", "node_title", "node_summary"}
        reasons = {"VECTOR_SIMILARITY", "LEXICAL_FUSION", "EXACT_OPERATION_ID", "EXACT_EVENT_TYPE",
                   "EXACT_CORRELATION_ID", "TREE_PARENT", "TREE_CHILD", "TREE_ANCESTOR"}
        if self.retrieval_mode not in modes or self.authority_kind not in authorities:
            raise ValidationError("explanation mode/authority is invalid")
        if (len(self.matched_fields) > 7 or len(set(self.matched_fields)) != len(self.matched_fields)
                or not set(self.matched_fields) <= fields or not 1 <= len(self.reason_codes) <= 8
                or len(set(self.reason_codes)) != len(self.reason_codes) or not set(self.reason_codes) <= reasons):
            raise ValidationError("explanation fields/reasons are not closed")
        for name in ("exact_match", "stale", "redaction_applied", "summary_navigation"):
            exact_bool(getattr(self, name), name)
        if self.stale:
            raise ValidationError("stale results cannot be returned")


@dataclass(frozen=True, slots=True)
class IndexSnapshot:
    domain_id: str
    index_id: str
    index_generation: int
    index_version: int
    source_watermark: int
    embedding_fingerprint: str

    def __post_init__(self) -> None:
        exact_string(self.domain_id, "domain_id", 80)
        exact_string(self.index_id, "index_id")
        exact_int(self.index_generation, "index_generation", 1)
        exact_int(self.index_version, "index_version", 1)
        exact_int(self.source_watermark, "source_watermark")
        exact_hash(self.embedding_fingerprint, "embedding_fingerprint")


@dataclass(frozen=True, slots=True)
class QueryHit:
    rank: int
    result_kind: str
    domain_id: str
    index_id: str
    index_generation: int
    index_version: int
    source_id: str
    source_version: int
    source_hash: str
    chunk_id: str
    chunk_hash: str
    source_span: SourceSpan
    vector_score: float | None
    lexical_score: float | None
    fusion_score: float
    redacted_preview: str
    citation_refs: tuple[CitationRef, ...]
    raw_fact: RawFactIdentity | None
    memory_tree: MemoryTreeIdentity | None
    explanation: QueryExplanation

    def __post_init__(self) -> None:
        exact_int(self.rank, "rank", 1, 50)
        if self.result_kind not in ("source_chunk", "raw_tool_log", "memory_tree_node"):
            raise ValidationError("result_kind is invalid")
        for name, maximum in (("domain_id", 80), ("index_id", 200), ("source_id", 200), ("chunk_id", 200)):
            exact_string(getattr(self, name), name, maximum)
        for name in ("index_generation", "index_version", "source_version"):
            exact_int(getattr(self, name), name, 1)
        exact_hash(self.source_hash, "source_hash")
        exact_hash(self.chunk_hash, "chunk_hash")
        if type(self.source_span) is not SourceSpan or type(self.explanation) is not QueryExplanation:
            raise ValidationError("hit span/explanation is not canonical")
        for name in ("vector_score", "lexical_score", "fusion_score"):
            value = getattr(self, name)
            if value is not None and (type(value) not in (int, float) or isinstance(value, bool) or not math.isfinite(value)):
                raise ValidationError(f"{name} must be finite")
        exact_string(self.redacted_preview, "redacted_preview", 4000)
        if not 1 <= len(self.citation_refs) <= 16 or len({item.citation_id for item in self.citation_refs}) != len(self.citation_refs):
            raise ValidationError("citation_refs must be bounded and unique")
        if self.result_kind == "raw_tool_log" and (self.raw_fact is None or self.explanation.authority_kind != "raw_authoritative_fact"):
            raise ValidationError("raw tool-log hit lacks raw authority")
        if self.result_kind == "memory_tree_node" and (self.memory_tree is None or self.explanation.authority_kind != "rebuildable_abstraction"):
            raise ValidationError("memory-tree hit lacks abstraction identity")
        if self.raw_fact is not None and self.memory_tree is not None:
            raise ValidationError("a hit cannot combine raw fact and memory-tree identities")


@dataclass(frozen=True, slots=True)
class DomainCount:
    domain_id: str
    count: int

    def __post_init__(self) -> None:
        exact_string(self.domain_id, "domain_id", 80)
        exact_int(self.count, "count")


@dataclass(frozen=True, slots=True)
class DomainQueryResponse:
    kind: str
    query_id: str
    version: int
    state: str
    deployment_id: str
    owner_scope: OwnerScope
    requested_domains: tuple[str, ...]
    index_snapshots: tuple[IndexSnapshot, ...]
    mode: str
    hits: tuple[QueryHit, ...]
    domain_counts: tuple[DomainCount, ...]
    degraded_reasons: tuple[str, ...]
    truncated: bool
    fingerprint: str

    def __post_init__(self) -> None:
        if self.kind != "retrieval_query_result" or self.state not in ("succeeded", "degraded"):
            raise ValidationError("query response kind/state is invalid")
        exact_string(self.query_id, "query_id")
        exact_int(self.version, "version", 1)
        exact_string(self.deployment_id, "deployment_id", 64)
        if type(self.owner_scope) is not OwnerScope or not 1 <= len(self.requested_domains) <= 32:
            raise ValidationError("query response scope/domains are invalid")
        if self.mode not in ("hybrid", "vector", "degraded_full_text", "exact_metadata", "tree_navigation"):
            raise ValidationError("query response mode is invalid")
        if not 1 <= len(self.index_snapshots) <= 32 or len(self.hits) > 50 or len(self.domain_counts) > 32 or len(self.degraded_reasons) > 16:
            raise ValidationError("query response collections are outside bounds")
        if (len({item.domain_id for item in self.index_snapshots}) != len(self.index_snapshots)
                or any(item.domain_id not in self.requested_domains for item in self.index_snapshots)
                or any(item.domain_id not in self.requested_domains for item in self.hits)
                or any(item.domain_id not in self.requested_domains for item in self.domain_counts)):
            raise ValidationError("query response escaped requested domains")
        exact_bool(self.truncated, "truncated")
        exact_hash(self.fingerprint, "fingerprint")


@dataclass(frozen=True, slots=True)
class CitationRequest:
    citation_id: str
    include_preview: bool
    max_preview_chars: int

    def __post_init__(self) -> None:
        exact_string(self.citation_id, "citation_id")
        exact_bool(self.include_preview, "include_preview")
        exact_int(self.max_preview_chars, "max_preview_chars", 0, 4000)
        if not self.include_preview and self.max_preview_chars != 0:
            raise ValidationError("preview bound must be zero when preview is excluded")


@dataclass(frozen=True, slots=True)
class ContentPreview:
    text: str
    redacted: bool
    truncated: bool
    preview_hash: str

    def __post_init__(self) -> None:
        exact_string(self.text, "preview.text", 4000, allow_empty=True)
        exact_bool(self.redacted, "preview.redacted")
        exact_bool(self.truncated, "preview.truncated")
        exact_hash(self.preview_hash, "preview_hash")
        if self.preview_hash != canonical_hash([self.text, self.redacted, self.truncated]):
            raise ValidationError("content preview is not hash-bound")


@dataclass(frozen=True, slots=True)
class CitationAuthority:
    authority_kind: str
    source_authority: str
    current_permission: str
    tombstoned: bool
    retention_state: str
    exact_fact: bool
    abstraction: bool
    raw_record_required_for_exact_fact: bool

    def __post_init__(self) -> None:
        kinds = {"raw_immutable_operation_log", "rebuildable_memory_tree_abstraction", "immutable_source_content"}
        if self.authority_kind not in kinds or self.source_authority not in ("authoritative", "derived"):
            raise ValidationError("citation authority is invalid")
        if self.current_permission != "allowed" or self.retention_state not in ("retained", "retention_limited"):
            raise ValidationError("citation permission/retention is invalid")
        for name in ("tombstoned", "exact_fact", "abstraction", "raw_record_required_for_exact_fact"):
            exact_bool(getattr(self, name), name)
        if self.tombstoned or (self.exact_fact and self.authority_kind != "raw_immutable_operation_log"):
            raise ValidationError("citation cannot claim active exact authority")


@dataclass(frozen=True, slots=True)
class CitationResponse:
    kind: str
    citation_id: str
    version: int
    state: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    source_kind: SourceKind
    source_id: str
    source_version: int
    source_hash: str
    index_id: str
    index_generation: int
    index_version: int
    chunk_id: str
    chunk_hash: str
    parser_version: str
    chunk_policy_version: str
    source_span: SourceSpan
    content_preview: ContentPreview
    raw_fact_identity: RawFactIdentity | None
    memory_tree_identity: MemoryTreeIdentity | None
    authority: CitationAuthority
    fingerprint: str

    def __post_init__(self) -> None:
        if self.kind != "retrieval_citation" or self.state != "active":
            raise ValidationError("citation kind/state is invalid")
        for name, maximum in (("citation_id", 200), ("deployment_id", 64), ("domain_id", 80),
                              ("source_id", 200), ("index_id", 200), ("chunk_id", 200),
                              ("parser_version", 200), ("chunk_policy_version", 200)):
            exact_string(getattr(self, name), name, maximum)
        if type(self.owner_scope) is not OwnerScope or type(self.source_kind) is not SourceKind:
            raise ValidationError("citation scope/kind is invalid")
        for name in ("version", "source_version", "index_generation", "index_version"):
            exact_int(getattr(self, name), name, 1)
        exact_hash(self.source_hash, "source_hash")
        exact_hash(self.chunk_hash, "chunk_hash")
        exact_hash(self.fingerprint, "fingerprint")
        if (type(self.source_span) is not SourceSpan or type(self.content_preview) is not ContentPreview
                or type(self.authority) is not CitationAuthority):
            raise ValidationError("citation nested values are not canonical")
        if self.source_kind is SourceKind.TOOL_LOG and self.raw_fact_identity is None:
            raise ValidationError("tool-log citation lacks raw fact identity")
        if self.raw_fact_identity is not None and self.memory_tree_identity is not None:
            raise ValidationError("citation cannot combine raw fact and memory-tree abstraction")
