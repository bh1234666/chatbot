"""Closed, fail-closed RAG security values and policies for CMP-10.

This module is pure: it performs no retrieval, provider, storage, network, or
QQ action and does not alter the previously accepted QQ security semantics.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math
import re
from typing import Any, Mapping

from .model import (
    IdentityEnvelope, OwnerScope, PermissionDenied, PrincipalIdentity,
    ValidationError, VersionConflict,
)


def _string(value: Any, name: str, maximum: int = 200, *, empty: bool = False) -> str:
    if type(value) is not str or not (0 if empty else 1) <= len(value) <= maximum:
        raise ValidationError(f"{name} is outside its declared string bounds")
    return value


def _integer(value: Any, name: str, minimum: int = 0, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValidationError(f"{name} is outside its declared integer bounds")
    return value


def _boolean(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ValidationError(f"{name} must be boolean")
    return value


def _hash(value: Any, name: str) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
        raise ValidationError(f"{name} must be a SHA-256 digest")
    return value.lower()


def _time(value: Any, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise ValidationError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def canonical_hash(value: Any) -> str:
    try:
        body = json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False,
                          default=lambda item: item.value if isinstance(item, Enum) else str(item))
    except (TypeError, ValueError) as exc:
        raise ValidationError("canonical value must be finite JSON") from exc
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class RetrievalTool(str, Enum):
    BUILD_INDEX = "retrieval.build_index"
    DOMAIN_QUERY = "retrieval.domain_query"
    EXPLAIN_CITATION = "retrieval.explain_citation"


class RetrievalResourceKind(str, Enum):
    SOURCE = "source"
    INDEX = "index"
    CHUNK = "chunk"
    CITATION = "citation"


@dataclass(frozen=True, slots=True)
class RetrievalAuthority:
    identity: IdentityEnvelope
    tool: RetrievalTool
    domains: tuple[str, ...]
    permission_snapshot_id: str
    authorization_version: int
    expires_at: datetime

    def __post_init__(self) -> None:
        if type(self.identity) is not IdentityEnvelope or type(self.tool) is not RetrievalTool:
            raise ValidationError("retrieval authority identity/tool is invalid")
        if (type(self.domains) is not tuple or not 1 <= len(self.domains) <= 32
                or len(set(self.domains)) != len(self.domains)):
            raise ValidationError("retrieval domains must be explicit, nonempty, bounded and unique")
        for domain in self.domains:
            _string(domain, "domain_id", 80)
        _hash(self.permission_snapshot_id, "permission_snapshot_id")
        _integer(self.authorization_version, "authorization_version", 1)
        _time(self.expires_at, "expires_at")


@dataclass(frozen=True, slots=True)
class RetrievalResourceSnapshot:
    identity: IdentityEnvelope
    kind: RetrievalResourceKind
    domain_id: str
    resource_version: int
    source_id: str
    source_version: int
    source_hash: str
    index_id: str | None
    index_generation: int | None
    index_version: int | None
    chunk_id: str | None
    chunk_hash: str | None
    citation_id: str | None
    span_hash: str | None
    state: str
    retention_state: str
    tombstoned: bool
    current_permission: bool

    def __post_init__(self) -> None:
        if type(self.identity) is not IdentityEnvelope or type(self.kind) is not RetrievalResourceKind:
            raise ValidationError("retrieval resource identity/kind is invalid")
        _string(self.domain_id, "domain_id", 80)
        _integer(self.resource_version, "resource_version")
        _string(self.source_id, "source_id")
        _integer(self.source_version, "source_version", 1)
        _hash(self.source_hash, "source_hash")
        optional_strings = ("index_id", "chunk_id", "citation_id")
        for name in optional_strings:
            value = getattr(self, name)
            if value is not None:
                _string(value, name)
        for name in ("index_generation", "index_version"):
            value = getattr(self, name)
            if value is not None:
                _integer(value, name, 1)
        for name in ("chunk_hash", "span_hash"):
            value = getattr(self, name)
            if value is not None:
                _hash(value, name)
        _string(self.state, "state", 80)
        if self.retention_state not in ("retained", "retention_limited", "tombstoned", "deleted"):
            raise ValidationError("retention_state is not closed")
        _boolean(self.tombstoned, "tombstoned")
        _boolean(self.current_permission, "current_permission")
        required = {
            RetrievalResourceKind.INDEX: (self.index_id, self.index_generation, self.index_version),
            RetrievalResourceKind.CHUNK: (self.index_id, self.index_generation, self.index_version,
                                          self.chunk_id, self.chunk_hash, self.span_hash),
            RetrievalResourceKind.CITATION: (self.index_id, self.index_generation, self.index_version,
                                             self.chunk_id, self.chunk_hash, self.citation_id, self.span_hash),
        }.get(self.kind, ())
        if any(value is None for value in required):
            raise ValidationError("retrieval resource snapshot lacks kind-required identity")

    @property
    def fingerprint(self) -> str:
        return canonical_hash({name: getattr(self, name) for name in self.__slots__})


class SensitiveClass(str, Enum):
    PUBLIC = "public"
    INTERNAL = "internal"
    PERSONAL = "personal"
    SECRET = "secret"
    AUTHENTICATION = "authentication"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class RawLogField:
    name: str
    value_hash: str
    classification: SensitiveClass
    preview: str | None = None

    def __post_init__(self) -> None:
        _string(self.name, "field.name", 200)
        _hash(self.value_hash, "field.value_hash")
        if type(self.classification) is not SensitiveClass:
            raise ValidationError("raw-log classification is not closed")
        if self.preview is not None:
            _string(self.preview, "field.preview", 512, empty=True)
        if self.classification is not SensitiveClass.PUBLIC and self.preview not in (None, "[REDACTED]"):
            raise ValidationError("sensitive raw-log field exposed a preview")


@dataclass(frozen=True, slots=True)
class RawToolLogSecurityView:
    operation_id: str
    event_type: str
    tool_id: str
    correlation_id: str
    record_hash: str
    fields: tuple[RawLogField, ...]
    classification_version: str
    redaction_version: str

    def __post_init__(self) -> None:
        for name in ("operation_id", "event_type", "tool_id", "correlation_id"):
            _string(getattr(self, name), name)
        _hash(self.record_hash, "record_hash")
        if type(self.fields) is not tuple or len(self.fields) > 200 or len({item.name for item in self.fields}) != len(self.fields):
            raise ValidationError("raw-log security fields must be bounded and unique")
        _string(self.classification_version, "classification_version")
        _string(self.redaction_version, "redaction_version")


@dataclass(frozen=True, slots=True)
class ProviderTrustExpectation:
    endpoint_id: str
    endpoint_version: int
    provider_ref: str
    model: str
    model_version: str
    dimensions: int
    normalization: str
    data_egress_class: str
    request_fingerprint: str
    capability_receipt_hash: str

    def __post_init__(self) -> None:
        for name in ("endpoint_id", "provider_ref", "model", "model_version",
                     "data_egress_class"):
            _string(getattr(self, name), name)
        _integer(self.endpoint_version, "endpoint_version", 1)
        _integer(self.dimensions, "dimensions", 1, 65_536)
        if self.normalization not in ("none", "l2", "unit"):
            raise ValidationError("provider normalization is not closed")
        _hash(self.request_fingerprint, "request_fingerprint")
        _hash(self.capability_receipt_hash, "capability_receipt_hash")


@dataclass(frozen=True, slots=True)
class ProviderTrustEvidence:
    endpoint_id: str
    endpoint_version: int
    provider_ref: str
    model: str
    model_version: str
    dimensions: int
    normalization: str
    data_egress_class: str
    request_fingerprint: str
    capability_receipt_hash: str
    provider_model_fingerprint: str
    mode: str
    capability_ready: bool
    provider_trusted: bool
    data_egress_allowed: bool
    finite_values: bool
    receipt_verified: bool
    expires_at: datetime

    def __post_init__(self) -> None:
        for name in ("endpoint_id", "provider_ref", "model", "model_version",
                     "data_egress_class"):
            _string(getattr(self, name), name)
        _integer(self.endpoint_version, "endpoint_version", 1)
        _integer(self.dimensions, "dimensions", 1, 65_536)
        if self.normalization not in ("none", "l2", "unit") or self.mode not in (
                "local_deterministic", "real_provider"):
            raise ValidationError("provider normalization/mode is not closed")
        _hash(self.provider_model_fingerprint, "provider_model_fingerprint")
        _hash(self.request_fingerprint, "request_fingerprint")
        _hash(self.capability_receipt_hash, "capability_receipt_hash")
        for name in ("capability_ready", "provider_trusted", "data_egress_allowed",
                     "finite_values", "receipt_verified"):
            _boolean(getattr(self, name), name)
        _time(self.expires_at, "expires_at")

    @property
    def fingerprint(self) -> str:
        return canonical_hash({name: getattr(self, name) for name in self.__slots__})


@dataclass(frozen=True, slots=True)
class IndexJobLimits:
    identity: IdentityEnvelope
    job_id: str
    domains: tuple[str, ...]
    permission_snapshot_id: str
    authorization_version: int
    snapshot_version: int
    max_active_jobs: int
    max_queued_jobs: int
    max_source_bytes: int
    max_chunks: int
    max_embedding_batch: int
    max_attempts: int
    max_deadline_ms: int

    def __post_init__(self) -> None:
        if type(self.identity) is not IdentityEnvelope:
            raise ValidationError("job-limit identity is invalid")
        _string(self.job_id, "job_id")
        _domains(self.domains, "job-limit domains")
        _hash(self.permission_snapshot_id, "permission_snapshot_id")
        _integer(self.authorization_version, "authorization_version", 1)
        _integer(self.snapshot_version, "snapshot_version", 1)
        _integer(self.max_active_jobs, "max_active_jobs", 1, 10_000)
        _integer(self.max_queued_jobs, "max_queued_jobs", 1, 100_000)
        _integer(self.max_source_bytes, "max_source_bytes", 1, 1_073_741_824)
        _integer(self.max_chunks, "max_chunks", 1, 1_000_000)
        _integer(self.max_embedding_batch, "max_embedding_batch", 1, 2048)
        _integer(self.max_attempts, "max_attempts", 1, 16)
        _integer(self.max_deadline_ms, "max_deadline_ms", 100, 3_600_000)

    @property
    def fingerprint(self) -> str:
        return canonical_hash({name: getattr(self, name) for name in self.__slots__})


@dataclass(frozen=True, slots=True)
class IndexJobDemand:
    identity: IdentityEnvelope
    job_id: str
    domains: tuple[str, ...]
    permission_snapshot_id: str
    authorization_version: int
    snapshot_version: int
    active_jobs: int
    queued_jobs: int
    source_bytes: int
    estimated_chunks: int
    embedding_batch: int
    attempt: int
    deadline_ms: int
    cancel_requested: bool
    cancel_authorized: bool

    def __post_init__(self) -> None:
        if type(self.identity) is not IdentityEnvelope:
            raise ValidationError("job-demand identity is invalid")
        _string(self.job_id, "job_id")
        _domains(self.domains, "job-demand domains")
        _hash(self.permission_snapshot_id, "permission_snapshot_id")
        _integer(self.authorization_version, "authorization_version", 1)
        _integer(self.snapshot_version, "snapshot_version", 1)
        for name in ("active_jobs", "queued_jobs", "source_bytes", "estimated_chunks",
                     "embedding_batch", "attempt", "deadline_ms"):
            _integer(getattr(self, name), name)
        _boolean(self.cancel_requested, "cancel_requested")
        _boolean(self.cancel_authorized, "cancel_authorized")

    @property
    def fingerprint(self) -> str:
        return canonical_hash({name: getattr(self, name) for name in self.__slots__})


@dataclass(frozen=True, slots=True)
class RAGAuditFact:
    audit_id: str
    identity: IdentityEnvelope
    action: str
    decision: str
    reason_codes: tuple[str, ...]
    domains: tuple[str, ...]
    permission_snapshot_id: str
    resource_fingerprint: str | None
    provider_fingerprint: str | None
    quota_fingerprint: str | None
    occurred_at: datetime

    def __post_init__(self) -> None:
        _string(self.audit_id, "audit_id")
        if type(self.identity) is not IdentityEnvelope:
            raise ValidationError("audit identity is invalid")
        _string(self.action, "action")
        if self.decision not in ("allowed", "denied", "canceled"):
            raise ValidationError("audit decision is not closed")
        if type(self.reason_codes) is not tuple or not 1 <= len(self.reason_codes) <= 16:
            raise ValidationError("audit reason codes are outside bounds")
        if type(self.domains) is not tuple or not 1 <= len(self.domains) <= 32:
            raise ValidationError("audit domains are outside bounds")
        _hash(self.permission_snapshot_id, "permission_snapshot_id")
        for name in ("resource_fingerprint", "provider_fingerprint", "quota_fingerprint"):
            value = getattr(self, name)
            if value is not None:
                _hash(value, name)
        _time(self.occurred_at, "occurred_at")


@dataclass(frozen=True, slots=True)
class RAGDeniedAuditFact:
    audit_id: str
    identity: IdentityEnvelope
    action: str
    reason_code: str
    domains: tuple[str, ...]
    request_fingerprint: str
    occurred_at: datetime

    def __post_init__(self) -> None:
        _string(self.audit_id, "audit_id")
        if type(self.identity) is not IdentityEnvelope:
            raise ValidationError("denied audit identity is invalid")
        _string(self.action, "action")
        _string(self.reason_code, "reason_code", 80)
        if (type(self.domains) is not tuple or not 1 <= len(self.domains) <= 32
                or len(set(self.domains)) != len(self.domains)):
            raise ValidationError("denied audit domains are invalid")
        _hash(self.request_fingerprint, "request_fingerprint")
        _time(self.occurred_at, "occurred_at")


def _domains(value: Any, name: str) -> tuple[str, ...]:
    if (type(value) is not tuple or not 1 <= len(value) <= 32
            or len(set(value)) != len(value)):
        raise ValidationError(f"{name} must be explicit, unique and bounded")
    for domain in value:
        _string(domain, "domain_id", 80)
    return value


class RAGSecurityPolicy:
    """Exact, deny-by-default authorization and revalidation rules."""

    _CAPABILITY = {
        RetrievalTool.BUILD_INDEX: "retrieval.build_index",
        RetrievalTool.DOMAIN_QUERY: "retrieval.domain_query",
        RetrievalTool.EXPLAIN_CITATION: "retrieval.explain_citation",
    }

    @classmethod
    def authorize(cls, principal: PrincipalIdentity,
                  authority: RetrievalAuthority, *, now: datetime) -> None:
        if type(principal) is not PrincipalIdentity or type(authority) is not RetrievalAuthority:
            raise PermissionDenied()
        instant = _time(now, "now")
        identity = authority.identity
        if (principal.identity.deployment_id != identity.deployment_id
                or not principal.identity.owner_scope.contains(identity.owner_scope)
                or instant >= authority.expires_at
                or "retrieval.domain.select" not in principal.capabilities
                or cls._CAPABILITY[authority.tool] not in principal.capabilities
                or any(f"retrieval.domain:{domain}" not in principal.capabilities
                       for domain in authority.domains)):
            raise PermissionDenied()

    @staticmethod
    def revalidate(authority: RetrievalAuthority,
                   expected: RetrievalResourceSnapshot,
                   current: RetrievalResourceSnapshot) -> None:
        if (type(expected) is not RetrievalResourceSnapshot
                or type(current) is not RetrievalResourceSnapshot
                or expected != current or current.domain_id not in authority.domains
                or current.identity.deployment_id != authority.identity.deployment_id
                or not authority.identity.owner_scope.contains(current.identity.owner_scope)
                or not current.current_permission or current.tombstoned
                or current.retention_state not in ("retained", "retention_limited")
                or current.state not in ("active", "ready")):
            raise VersionConflict()

    @staticmethod
    def require_provider_trust(evidence: ProviderTrustEvidence,
                               expected: ProviderTrustExpectation, *, now: datetime) -> None:
        if (type(evidence) is not ProviderTrustEvidence
                or type(expected) is not ProviderTrustExpectation
                or _time(now, "now") >= evidence.expires_at):
            raise PermissionDenied()
        actual_identity = (
            evidence.endpoint_id, evidence.endpoint_version, evidence.provider_ref,
            evidence.model, evidence.model_version, evidence.dimensions,
            evidence.normalization, evidence.data_egress_class,
            evidence.request_fingerprint, evidence.capability_receipt_hash)
        expected_identity = (
            expected.endpoint_id, expected.endpoint_version, expected.provider_ref,
            expected.model, expected.model_version, expected.dimensions,
            expected.normalization, expected.data_egress_class,
            expected.request_fingerprint, expected.capability_receipt_hash)
        if actual_identity != expected_identity:
            raise PermissionDenied()
        required = (evidence.capability_ready, evidence.provider_trusted,
                    evidence.data_egress_allowed, evidence.finite_values,
                    evidence.receipt_verified)
        if not all(required):
            raise PermissionDenied()

    @staticmethod
    def require_job_limits(authority: RetrievalAuthority, *, job_id: str,
                           demand: IndexJobDemand, limits: IndexJobLimits) -> str:
        if type(demand) is not IndexJobDemand or type(limits) is not IndexJobLimits:
            raise PermissionDenied()
        if type(authority) is not RetrievalAuthority:
            raise PermissionDenied()
        expected_scope = (authority.identity.deployment_id,
                          authority.identity.owner_scope, authority.domains,
                          authority.permission_snapshot_id,
                          authority.authorization_version, job_id)
        limit_scope = (limits.identity.deployment_id, limits.identity.owner_scope,
                       limits.domains, limits.permission_snapshot_id,
                       limits.authorization_version, limits.job_id)
        demand_scope = (demand.identity.deployment_id, demand.identity.owner_scope,
                        demand.domains, demand.permission_snapshot_id,
                        demand.authorization_version, demand.job_id)
        if (limit_scope != expected_scope or demand_scope != expected_scope
                or limits.identity.resource_id != job_id
                or demand.identity.resource_id != job_id
                or demand.snapshot_version != limits.snapshot_version):
            raise PermissionDenied()
        if demand.cancel_requested:
            if not demand.cancel_authorized:
                raise PermissionDenied()
            return "cancel"
        if (demand.active_jobs >= limits.max_active_jobs
                or demand.queued_jobs >= limits.max_queued_jobs
                or demand.source_bytes > limits.max_source_bytes
                or demand.estimated_chunks > limits.max_chunks
                or demand.embedding_batch > limits.max_embedding_batch
                or demand.attempt > limits.max_attempts
                or demand.deadline_ms > limits.max_deadline_ms):
            raise PermissionDenied()
        return "execute"

    @staticmethod
    def require_result_chain(authority: RetrievalAuthority,
                             snapshots: tuple[RetrievalResourceSnapshot, ...]) -> None:
        if type(authority) is not RetrievalAuthority or type(snapshots) is not tuple:
            raise PermissionDenied()
        if len(snapshots) != 4:
            raise PermissionDenied()
        by_kind = {item.kind: item for item in snapshots
                   if type(item) is RetrievalResourceSnapshot}
        if set(by_kind) != set(RetrievalResourceKind):
            raise PermissionDenied()
        source = by_kind[RetrievalResourceKind.SOURCE]
        index = by_kind[RetrievalResourceKind.INDEX]
        chunk = by_kind[RetrievalResourceKind.CHUNK]
        citation = by_kind[RetrievalResourceKind.CITATION]
        common_source = (source.source_id, source.source_version, source.source_hash)
        if any((item.source_id, item.source_version, item.source_hash) != common_source
               for item in (index, chunk, citation)):
            raise VersionConflict()
        common_index = (index.index_id, index.index_generation, index.index_version)
        if any((item.index_id, item.index_generation, item.index_version) != common_index
               for item in (chunk, citation)):
            raise VersionConflict()
        if ((citation.chunk_id, citation.chunk_hash, citation.span_hash)
                != (chunk.chunk_id, chunk.chunk_hash, chunk.span_hash)):
            raise VersionConflict()
        if (source.identity.resource_id != source.source_id
                or index.identity.resource_id != index.index_id
                or chunk.identity.resource_id != chunk.chunk_id
                or citation.identity.resource_id != citation.citation_id
                or source.domain_id not in authority.domains
                or any(item.domain_id != source.domain_id for item in snapshots)
                or any(item.identity.deployment_id != authority.identity.deployment_id
                       or not authority.identity.owner_scope.contains(item.identity.owner_scope)
                       or item.tombstoned or not item.current_permission
                       or item.retention_state not in ("retained", "retention_limited")
                       for item in snapshots)):
            raise VersionConflict()

    @staticmethod
    def redact_raw_log(*, operation_id: str, event_type: str, tool_id: str,
                       correlation_id: str, record_hash: str,
                       fields: Mapping[str, tuple[Any, SensitiveClass]],
                       classification_version: str,
                       redaction_version: str) -> RawToolLogSecurityView:
        if type(fields) is not dict or len(fields) > 200:
            raise ValidationError("raw log fields must be a bounded exact mapping")
        projected = []
        for name in sorted(fields):
            entry = fields[name]
            if type(name) is not str or type(entry) is not tuple or len(entry) != 2:
                raise ValidationError("raw log field classification entry is invalid")
            value, classification = entry
            if type(classification) is not SensitiveClass:
                classification = SensitiveClass.UNKNOWN
            digest = canonical_hash([name, value])
            preview = (str(value)[:512] if classification is SensitiveClass.PUBLIC
                       else "[REDACTED]")
            projected.append(RawLogField(name, digest, classification, preview))
        return RawToolLogSecurityView(
            operation_id, event_type, tool_id, correlation_id,
            _hash(record_hash, "record_hash"), tuple(projected),
            classification_version, redaction_version)
