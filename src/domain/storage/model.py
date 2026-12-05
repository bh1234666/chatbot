"""Exact typed artifact, event, idempotency, and projection values for CMP-11."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import hashlib
import re
from typing import Any

from .errors import (
    StorageCapacityExceeded,
    StorageConflict,
    StorageIntegrityError,
    StoragePermissionDenied,
    StorageValidationError,
)


CONTRACT_VERSION = "1.0"
MAX_SIGNED_64 = 2**63 - 1
MAX_IDENTIFIER = 200
MAX_ARTIFACT_BYTES = 1_073_741_824
MAX_DISPLAY_NAME = 255
MAX_MEDIA_TYPE = 120
MAX_EVENT_ATTRIBUTES = 32
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def exact_string(value: Any, name: str, *, maximum: int = MAX_IDENTIFIER,
                 identifier: bool = True) -> str:
    if (type(value) is not str or not value or len(value) > maximum
            or identifier and _IDENTIFIER.fullmatch(value) is None):
        raise StorageValidationError(f"{name} is outside its declared bounds")
    return value


def exact_int(value: Any, name: str, *, minimum: int = 0,
              maximum: int = MAX_SIGNED_64) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise StorageValidationError(f"{name} must be an exact bounded integer")
    return value


def exact_time(value: Any, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise StorageValidationError(f"{name} must be an exact timezone-aware datetime")
    return value.astimezone(timezone.utc)


def exact_digest(value: Any, name: str = "sha256") -> str:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise StorageValidationError(f"{name} must be a lowercase SHA-256")
    return value


@dataclass(frozen=True, slots=True)
class OwnerScope:
    value: str

    def __post_init__(self) -> None:
        exact_string(self.value, "owner_scope")

    def contains(self, candidate: OwnerScope) -> bool:
        return (type(candidate) is OwnerScope
                and (candidate.value == self.value
                     or candidate.value.startswith(self.value + "/")))


@dataclass(frozen=True, slots=True)
class StorageIdentity:
    deployment_id: str
    owner_scope: OwnerScope
    correlation_id: str
    resource_id: str

    def __post_init__(self) -> None:
        exact_string(self.deployment_id, "deployment_id", maximum=64)
        if type(self.owner_scope) is not OwnerScope:
            raise StorageValidationError("owner_scope must be an exact OwnerScope")
        exact_string(self.correlation_id, "correlation_id")
        exact_string(self.resource_id, "resource_id")


@dataclass(frozen=True, slots=True)
class StoragePrincipal:
    deployment_id: str
    owner_scope: OwnerScope
    principal_id: str
    capabilities: frozenset[str]

    def __post_init__(self) -> None:
        exact_string(self.deployment_id, "deployment_id", maximum=64)
        if type(self.owner_scope) is not OwnerScope:
            raise StorageValidationError("owner_scope must be exact")
        exact_string(self.principal_id, "principal_id")
        if (type(self.capabilities) is not frozenset
                or any(type(item) is not str or not item or len(item) > 120
                       for item in self.capabilities)):
            raise StorageValidationError("capabilities must be an exact frozenset")

    def require(self, identity: StorageIdentity, capability: str) -> None:
        if (type(identity) is not StorageIdentity or type(capability) is not str
                or self.deployment_id != identity.deployment_id
                or not self.owner_scope.contains(identity.owner_scope)
                or capability not in self.capabilities):
            raise StoragePermissionDenied()


class ArtifactState(str, Enum):
    STAGING = "staging"
    COMMITTED = "committed"
    DELETING = "deleting"
    DELETED = "deleted"
    FAILED = "failed"


ARTIFACT_TERMINAL = frozenset({ArtifactState.COMMITTED, ArtifactState.DELETED, ArtifactState.FAILED})
_TRANSITIONS = {
    ArtifactState.STAGING: frozenset({ArtifactState.COMMITTED, ArtifactState.FAILED}),
    ArtifactState.COMMITTED: frozenset({ArtifactState.DELETING}),
    ArtifactState.DELETING: frozenset({ArtifactState.DELETED}),
}


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    identity: StorageIdentity
    artifact_id: str
    reservation_id: str
    version: int
    activation_epoch: int
    fencing_token: int
    state: ArtifactState
    blob_hash: str
    size: int
    media_type: str
    display_name: str
    producer: str
    parent_ref: str | None
    transform: str | None
    retention: str
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if type(self.identity) is not StorageIdentity:
            raise StorageValidationError("identity must be exact")
        for value, name in ((self.artifact_id, "artifact_id"),
                            (self.reservation_id, "reservation_id"),
                            (self.producer, "producer"), (self.retention, "retention")):
            exact_string(value, name)
        if self.artifact_id != self.identity.resource_id:
            raise StorageValidationError("artifact identity is inconsistent")
        exact_int(self.version, "version", minimum=1)
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)
        if type(self.state) is not ArtifactState:
            raise StorageValidationError("artifact state must be exact")
        exact_digest(self.blob_hash, "blob_hash")
        exact_int(self.size, "size", maximum=MAX_ARTIFACT_BYTES)
        exact_string(self.media_type, "media_type", maximum=MAX_MEDIA_TYPE, identifier=False)
        exact_string(self.display_name, "display_name", maximum=MAX_DISPLAY_NAME, identifier=False)
        if self.parent_ref is not None:
            exact_string(self.parent_ref, "parent_ref")
        if self.transform is not None:
            exact_string(self.transform, "transform", maximum=400, identifier=False)
        exact_time(self.created_at, "created_at")
        exact_time(self.updated_at, "updated_at")

    @property
    def terminal(self) -> bool:
        return self.state in ARTIFACT_TERMINAL

    def compare(self, *, expected_version: int, expected_activation_epoch: int,
                fencing_token: int) -> None:
        if (type(expected_version) is not int
                or type(expected_activation_epoch) is not int
                or type(fencing_token) is not int
                or expected_version != self.version
                or expected_activation_epoch != self.activation_epoch
                or fencing_token != self.fencing_token):
            raise StorageConflict()

    def transition(self, target: ArtifactState, *, expected_version: int,
                   expected_activation_epoch: int, fencing_token: int,
                   now: datetime, actual_size: int | None = None,
                   actual_digest: str | None = None) -> ArtifactRecord:
        self.compare(expected_version=expected_version,
                     expected_activation_epoch=expected_activation_epoch,
                     fencing_token=fencing_token)
        if type(target) is not ArtifactState or target not in _TRANSITIONS.get(self.state, frozenset()):
            raise StorageConflict("Artifact transition is not declared")
        if target is ArtifactState.COMMITTED:
            exact_int(actual_size, "actual_size", maximum=MAX_ARTIFACT_BYTES)
            exact_digest(actual_digest, "actual_digest")
            if actual_size != self.size or actual_digest != self.blob_hash:
                raise StorageIntegrityError()
        return replace(self, state=target, version=self.version + 1,
                       fencing_token=self.fencing_token + 1,
                       updated_at=exact_time(now, "now"))


@dataclass(frozen=True, slots=True)
class BlobFact:
    digest: str
    size: int

    def __post_init__(self) -> None:
        exact_digest(self.digest)
        exact_int(self.size, "size", maximum=MAX_ARTIFACT_BYTES)

    @classmethod
    def from_bytes(cls, content: bytes) -> BlobFact:
        if type(content) is not bytes or len(content) > MAX_ARTIFACT_BYTES:
            raise StorageCapacityExceeded("Artifact bytes exceed the declared bound")
        return cls(hashlib.sha256(content).hexdigest(), len(content))

    def verify(self, content: bytes) -> None:
        if type(content) is not bytes:
            raise StorageValidationError("content must be exact bytes")
        actual = BlobFact.from_bytes(content)
        if actual != self:
            raise StorageIntegrityError()


@dataclass(frozen=True, slots=True)
class ArtifactProjection:
    artifact_id: str
    owner_scope: OwnerScope
    version: int
    state: ArtifactState
    blob_hash: str
    size: int
    media_type: str
    display_name: str
    producer: str
    retention: str
    created_at: datetime
    source_event_id: int

    def __post_init__(self) -> None:
        exact_string(self.artifact_id, "artifact_id")
        if type(self.owner_scope) is not OwnerScope or type(self.state) is not ArtifactState:
            raise StorageValidationError("projection scope or state must be exact")
        exact_int(self.version, "version", minimum=1)
        exact_digest(self.blob_hash, "blob_hash")
        exact_int(self.size, "size", maximum=MAX_ARTIFACT_BYTES)
        exact_string(self.media_type, "media_type", maximum=MAX_MEDIA_TYPE, identifier=False)
        exact_string(self.display_name, "display_name", maximum=MAX_DISPLAY_NAME, identifier=False)
        exact_string(self.producer, "producer")
        exact_string(self.retention, "retention")
        exact_time(self.created_at, "created_at")
        exact_int(self.source_event_id, "source_event_id", minimum=1)


@dataclass(frozen=True, slots=True)
class ProjectionCursor:
    projection_id: str
    target_stream_id: str
    source_count: int
    cursor_hash: str
    watermark_event_id: int
    watermark_stream_seq: int
    public_row_hash: str
    rebuilt_at: datetime

    def __post_init__(self) -> None:
        exact_string(self.projection_id, "projection_id")
        exact_string(self.target_stream_id, "target_stream_id")
        exact_int(self.source_count, "source_count")
        exact_digest(self.cursor_hash, "cursor_hash")
        exact_int(self.watermark_event_id, "watermark_event_id", minimum=1)
        exact_int(self.watermark_stream_seq, "watermark_stream_seq", minimum=1)
        exact_digest(self.public_row_hash, "public_row_hash")
        exact_time(self.rebuilt_at, "rebuilt_at")


@dataclass(frozen=True, slots=True)
class StorageEvent:
    event_id: int
    stream_id: str
    stream_seq: int
    event_type: str
    correlation_id: str
    causation_id: str | None
    actor_id: str
    owner_scope: OwnerScope
    occurred_at: datetime
    version: int
    activation_epoch: int
    fencing_token: int
    attributes: tuple[tuple[str, str | int | bool], ...]

    def __post_init__(self) -> None:
        exact_int(self.event_id, "event_id", minimum=1)
        for value, name in ((self.stream_id, "stream_id"),
                            (self.event_type, "event_type"),
                            (self.correlation_id, "correlation_id"),
                            (self.actor_id, "actor_id")):
            exact_string(value, name)
        exact_int(self.stream_seq, "stream_seq", minimum=1)
        if self.causation_id is not None:
            exact_string(self.causation_id, "causation_id")
        if type(self.owner_scope) is not OwnerScope:
            raise StorageValidationError("event owner scope must be exact")
        exact_time(self.occurred_at, "occurred_at")
        exact_int(self.version, "version")
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)
        if (type(self.attributes) is not tuple or len(self.attributes) > MAX_EVENT_ATTRIBUTES
                or any(type(item) is not tuple or len(item) != 2
                       or type(item[0]) is not str
                       or type(item[1]) not in {str, int, bool}
                       for item in self.attributes)):
            raise StorageValidationError("event attributes must be closed and bounded")


@dataclass(frozen=True, slots=True)
class StorageIdempotency:
    principal_id: str
    key: str
    owner_scope: OwnerScope
    request_hash: str
    result: Any

    def __post_init__(self) -> None:
        exact_string(self.principal_id, "principal_id")
        exact_string(self.key, "idempotency_key")
        if type(self.owner_scope) is not OwnerScope:
            raise StorageValidationError("idempotency owner_scope must be exact")
        exact_digest(self.request_hash, "request_hash")


def canonical_hash(parts: tuple[str | int | bool, ...]) -> str:
    if (type(parts) is not tuple or len(parts) > 64
            or any(type(item) not in {str, int, bool} for item in parts)):
        raise StorageValidationError("canonical hash parts must be closed and exact")
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()
