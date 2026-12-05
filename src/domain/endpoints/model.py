"""Immutable endpoint, model, embedding and provider-attempt values for CMP-05."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math
import re
from typing import Any

from .errors import PermissionDenied, ValidationError


def exact_string(value: Any, name: str, maximum: int = 200, *, allow_empty: bool = False) -> str:
    if type(value) is not str or not (0 if allow_empty else 1) <= len(value) <= maximum:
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
        body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False, default=lambda item: item.value if isinstance(item, Enum) else str(item))
    except (TypeError, ValueError) as exc:
        raise ValidationError("canonical input must be finite JSON") from exc
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class OwnerScope:
    value: str

    def __post_init__(self) -> None:
        exact_string(self.value, "owner_scope", 500)
        if self.value.startswith("/") or self.value.endswith("/") or "//" in self.value:
            raise ValidationError("owner_scope must be canonical")

    def contains(self, other: "OwnerScope") -> bool:
        return type(other) is OwnerScope and (self.value == other.value or other.value.startswith(self.value + "/"))


@dataclass(frozen=True, slots=True)
class EndpointPrincipal:
    principal_id: str
    deployment_id: str
    owner_scope: OwnerScope
    permissions: frozenset[str]

    def __post_init__(self) -> None:
        exact_string(self.principal_id, "principal_id")
        exact_string(self.deployment_id, "deployment_id", 64)
        if type(self.owner_scope) is not OwnerScope or type(self.permissions) is not frozenset or len(self.permissions) > 128:
            raise ValidationError("principal authorization is invalid")

    def require(self, permission: str, *, deployment_id: str, owner_scope: OwnerScope) -> None:
        if (permission not in self.permissions or deployment_id != self.deployment_id
                or not self.owner_scope.contains(owner_scope)):
            raise PermissionDenied("endpoint permission or scope denied")


class EndpointMode(str, Enum):
    LOCAL_DETERMINISTIC = "local_deterministic"
    REAL_PROVIDER = "real_provider"
    DISABLED = "disabled"


class EndpointKind(str, Enum):
    MODEL = "model"
    QQ = "qq"
    OCR = "ocr"
    TTS = "tts"
    COMPILER = "compiler"


class EndpointState(str, Enum):
    DRAFT = "draft"
    PUBLISHED = "published"
    DISABLED = "disabled"


class ReadinessState(str, Enum):
    READY = "ready"
    DEGRADED = "degraded"
    NOT_READY = "not_ready"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ModelCapabilities:
    text: bool
    tools: bool
    streaming: bool
    embedding: bool
    model_version: str
    dimensions: int | None
    normalization: str | None
    max_batch: int
    max_text_chars: int
    max_total_chars: int
    data_egress_class: str

    def __post_init__(self) -> None:
        for name in ("text", "tools", "streaming", "embedding"):
            exact_bool(getattr(self, name), name)
        exact_string(self.model_version, "model_version")
        if self.dimensions is not None:
            exact_int(self.dimensions, "dimensions", 1, 65_536)
        if self.normalization is not None and self.normalization not in ("none", "l2", "unit"):
            raise ValidationError("normalization is not closed")
        exact_int(self.max_batch, "max_batch", 1, 2048)
        exact_int(self.max_text_chars, "max_text_chars", 1, 2_000_000)
        exact_int(self.max_total_chars, "max_total_chars", 1, 20_000_000)
        if self.data_egress_class not in ("none", "local_only", "operator_approved", "restricted"):
            raise ValidationError("data_egress_class is not closed")
        if self.embedding and (self.dimensions is None or self.normalization is None):
            raise ValidationError("embedding capability requires dimensions and normalization")

    def canonical_value(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__slots__}


@dataclass(frozen=True, slots=True)
class EndpointVersion:
    endpoint_id: str
    version: int
    deployment_id: str
    owner_scope: OwnerScope
    kind: EndpointKind
    provider_ref: str
    model: str
    mode: EndpointMode
    state: EndpointState
    readiness: ReadinessState
    capabilities: ModelCapabilities
    capability_fingerprint: str

    def __post_init__(self) -> None:
        exact_string(self.endpoint_id, "endpoint_id")
        exact_int(self.version, "version", 1)
        exact_string(self.deployment_id, "deployment_id", 64)
        exact_string(self.provider_ref, "provider_ref")
        exact_string(self.model, "model")
        if (type(self.owner_scope) is not OwnerScope or type(self.kind) is not EndpointKind
                or type(self.mode) is not EndpointMode
                or type(self.state) is not EndpointState or type(self.readiness) is not ReadinessState
                or type(self.capabilities) is not ModelCapabilities):
            raise ValidationError("endpoint declares unknown closed values")
        exact_hash(self.capability_fingerprint, "capability_fingerprint")
        expected = canonical_hash({
            "endpoint_id": self.endpoint_id, "version": self.version,
            "kind": self.kind.value, "provider_ref": self.provider_ref, "model": self.model,
            "mode": self.mode.value, "capabilities": self.capabilities.canonical_value(),
        })
        if self.capability_fingerprint != expected:
            raise ValidationError("endpoint capability fingerprint is not exact")


@dataclass(frozen=True, slots=True)
class ProviderAttempt:
    attempt_id: str
    request_id: str
    attempt: int
    endpoint_id: str
    endpoint_version: int
    provider_ref: str
    model: str
    model_version: str
    idempotency_key: str
    request_hash: str
    deadline: datetime
    mode: EndpointMode

    def __post_init__(self) -> None:
        for name, maximum in (("attempt_id", 200), ("request_id", 128), ("endpoint_id", 200),
                              ("provider_ref", 200), ("model", 200), ("model_version", 200),
                              ("idempotency_key", 200)):
            exact_string(getattr(self, name), name, maximum)
        exact_int(self.attempt, "attempt", 1, 16)
        exact_int(self.endpoint_version, "endpoint_version", 1)
        if len(self.idempotency_key) < 8:
            raise ValidationError("idempotency_key is too short")
        exact_hash(self.request_hash, "request_hash")
        exact_time(self.deadline, "deadline")
        if type(self.mode) is not EndpointMode:
            raise ValidationError("attempt mode is invalid")


@dataclass(frozen=True, slots=True)
class EmbeddingRequest:
    batch_id: str
    request_id: str
    endpoint_id: str
    endpoint_version: int
    ordered_texts: tuple[str, ...]
    ordered_text_hashes: tuple[str, ...]
    provider_ref: str
    model: str
    model_version: str
    dimensions: int
    normalization: str
    deadline: datetime
    idempotency_key: str

    def __post_init__(self) -> None:
        for name, maximum in (("batch_id", 200), ("request_id", 128), ("endpoint_id", 200),
                              ("provider_ref", 200), ("model", 200), ("model_version", 200),
                              ("idempotency_key", 200)):
            exact_string(getattr(self, name), name, maximum)
        exact_int(self.endpoint_version, "endpoint_version", 1)
        if type(self.ordered_texts) is not tuple or not 1 <= len(self.ordered_texts) <= 2048:
            raise ValidationError("embedding batch is outside bounds")
        if type(self.ordered_text_hashes) is not tuple or len(self.ordered_text_hashes) != len(self.ordered_texts):
            raise ValidationError("text hashes do not match ordered batch")
        total = 0
        for text, digest in zip(self.ordered_texts, self.ordered_text_hashes):
            exact_string(text, "embedding text", 2_000_000, allow_empty=True)
            exact_hash(digest, "text_hash")
            if hashlib.sha256(text.encode("utf-8")).hexdigest() != digest:
                raise ValidationError("ordered text hash is not exact")
            total += len(text)
        if total > 20_000_000:
            raise ValidationError("embedding batch character total is too large")
        exact_int(self.dimensions, "dimensions", 1, 65_536)
        if self.normalization not in ("none", "l2", "unit"):
            raise ValidationError("normalization is not closed")
        exact_time(self.deadline, "deadline")
        if len(self.idempotency_key) < 8:
            raise ValidationError("idempotency_key is too short")

    @property
    def request_hash(self) -> str:
        return canonical_hash({
            "batch_id": self.batch_id, "request_id": self.request_id,
            "endpoint_id": self.endpoint_id, "endpoint_version": self.endpoint_version,
            "ordered_text_hashes": self.ordered_text_hashes,
            "provider_ref": self.provider_ref, "model": self.model,
            "model_version": self.model_version, "dimensions": self.dimensions,
            "normalization": self.normalization, "deadline": self.deadline.isoformat(),
            "idempotency_key": self.idempotency_key,
        })


class ProviderOutcome(str, Enum):
    APPLIED = "applied"
    CONFIRMED_NOT_APPLIED = "confirmed_not_applied"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class EmbeddingUsage:
    input_count: int
    input_characters: int
    provider_units: int

    def __post_init__(self) -> None:
        exact_int(self.input_count, "input_count", 1, 2048)
        exact_int(self.input_characters, "input_characters", 0, 20_000_000)
        exact_int(self.provider_units, "provider_units")


def vector_hash(vector: tuple[float, ...]) -> str:
    if type(vector) is not tuple or not vector:
        raise ValidationError("vector must be a nonempty tuple")
    values = []
    for value in vector:
        if type(value) is not float or not math.isfinite(value):
            raise ValidationError("vector entries must be finite floats")
        values.append(value)
    return canonical_hash(values)


@dataclass(frozen=True, slots=True)
class EmbeddingReceipt:
    receipt_id: str
    attempt: ProviderAttempt
    outcome: ProviderOutcome
    ordered_vectors: tuple[tuple[float, ...], ...]
    ordered_vector_hashes: tuple[str, ...]
    dimensions: int
    normalization: str
    provider_model_fingerprint: str
    usage: EmbeddingUsage
    observed_at: datetime
    error_code: str | None = None
    retry_class: str = "never"

    def __post_init__(self) -> None:
        exact_string(self.receipt_id, "receipt_id", 500)
        if type(self.attempt) is not ProviderAttempt or type(self.outcome) is not ProviderOutcome:
            raise ValidationError("embedding receipt attempt/outcome is invalid")
        if type(self.ordered_vectors) is not tuple or type(self.ordered_vector_hashes) is not tuple:
            raise ValidationError("embedding vectors/hashes must be tuples")
        if self.outcome is ProviderOutcome.APPLIED:
            if not self.ordered_vectors or len(self.ordered_vectors) != len(self.ordered_vector_hashes):
                raise ValidationError("applied receipt lacks exact vector batch")
            for vector, digest in zip(self.ordered_vectors, self.ordered_vector_hashes):
                if len(vector) != self.dimensions or vector_hash(vector) != exact_hash(digest, "vector_hash"):
                    raise ValidationError("vector dimensions/hash mismatch")
        elif self.ordered_vectors or self.ordered_vector_hashes:
            raise ValidationError("non-applied receipt cannot carry vectors")
        exact_int(self.dimensions, "dimensions", 1, 65_536)
        if self.normalization not in ("none", "l2", "unit"):
            raise ValidationError("normalization is not closed")
        exact_hash(self.provider_model_fingerprint, "provider_model_fingerprint")
        if type(self.usage) is not EmbeddingUsage:
            raise ValidationError("usage is invalid")
        exact_time(self.observed_at, "observed_at")
        if self.error_code is not None:
            exact_string(self.error_code, "error_code", 80)
        if self.retry_class not in ("never", "same_request_bounded", "reconcile_only"):
            raise ValidationError("retry_class is not closed")
        if self.outcome is ProviderOutcome.UNKNOWN and self.retry_class != "reconcile_only":
            raise ValidationError("UNKNOWN must be reconcile-only")


@dataclass(frozen=True, slots=True)
class ModelMessage:
    role: str
    content: str

    def __post_init__(self) -> None:
        if self.role not in ("system", "user", "assistant", "tool"):
            raise ValidationError("message role is invalid")
        exact_string(self.content, "message.content", 2_000_000, allow_empty=True)


@dataclass(frozen=True, slots=True)
class ModelRequest:
    request_id: str
    endpoint_id: str
    endpoint_version: int
    model: str
    messages: tuple[ModelMessage, ...]
    tools: tuple[dict[str, Any], ...]
    stream: bool
    deadline_ms: int

    def __post_init__(self) -> None:
        exact_string(self.request_id, "request_id", 128)
        exact_string(self.endpoint_id, "endpoint_id")
        exact_int(self.endpoint_version, "endpoint_version", 1)
        exact_string(self.model, "model")
        if type(self.messages) is not tuple or len(self.messages) > 512:
            raise ValidationError("messages are outside bounds")
        if type(self.tools) is not tuple or len(self.tools) > 128:
            raise ValidationError("tools are outside bounds")
        exact_bool(self.stream, "stream")
        exact_int(self.deadline_ms, "deadline_ms", 1000, 3_600_000)
