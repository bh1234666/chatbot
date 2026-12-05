"""Closed commands, contexts, and results for CMP-11."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import uuid
from typing import Any

from src.domain.storage import (
    CONTRACT_VERSION,
    MAX_ARTIFACT_BYTES,
    MAX_SIGNED_64,
    BlobFact,
    OwnerScope,
    PublicFileId,
    StorageIdentity,
    StoragePrincipal,
    StorageValidationError,
    canonical_hash,
    exact_int,
    exact_string,
)


def _uuid(value: Any, name: str) -> str:
    if type(value) is not str:
        raise StorageValidationError(f"{name} must be a canonical UUID")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise StorageValidationError(f"{name} must be a canonical UUID") from None
    if str(parsed) != value.lower():
        raise StorageValidationError(f"{name} must be a canonical UUID")
    return value.lower()


@dataclass(frozen=True, slots=True)
class StorageContext:
    contract_version: str
    request_id: str
    idempotency_key: str
    principal: StoragePrincipal
    identity: StorageIdentity
    expected_version: int
    expected_activation_epoch: int
    expected_fencing_token: int
    causation_id: str | None = None

    def __post_init__(self) -> None:
        if type(self.contract_version) is not str or self.contract_version != CONTRACT_VERSION:
            raise StorageValidationError("unsupported contract version")
        _uuid(self.request_id, "request_id")
        exact_string(self.idempotency_key, "idempotency_key")
        if type(self.principal) is not StoragePrincipal or type(self.identity) is not StorageIdentity:
            raise StorageValidationError("principal and identity must be exact")
        exact_int(self.expected_version, "expected_version")
        exact_int(self.expected_activation_epoch, "expected_activation_epoch", minimum=1)
        exact_int(self.expected_fencing_token, "expected_fencing_token", minimum=1)
        if self.causation_id is not None:
            exact_string(self.causation_id, "causation_id")

    def hash(self, operation: str, parts: tuple[str | int | bool, ...]) -> str:
        exact_string(operation, "operation")
        return canonical_hash((
            operation, self.request_id, self.principal.principal_id,
            self.identity.deployment_id, self.identity.owner_scope.value,
            self.identity.resource_id, self.expected_version,
            self.expected_activation_epoch, self.expected_fencing_token, *parts,
        ))


@dataclass(frozen=True, slots=True)
class ReserveArtifactCommand:
    context: StorageContext
    reservation_id: str
    blob: BlobFact
    media_type: str
    display_name: str
    producer: str
    parent_ref: str | None
    transform: str | None
    retention: str

    def __post_init__(self) -> None:
        if type(self.context) is not StorageContext or type(self.blob) is not BlobFact:
            raise StorageValidationError("reservation inputs must be exact")
        exact_string(self.reservation_id, "reservation_id")
        exact_string(self.media_type, "media_type", maximum=120, identifier=False)
        exact_string(self.display_name, "display_name", maximum=255, identifier=False)
        exact_string(self.producer, "producer")
        exact_string(self.retention, "retention")
        if self.parent_ref is not None:
            exact_string(self.parent_ref, "parent_ref")
        if self.transform is not None:
            exact_string(self.transform, "transform", maximum=400, identifier=False)


@dataclass(frozen=True, slots=True)
class StageBlobCommand:
    context: StorageContext
    reservation_id: str
    content: bytes

    def __post_init__(self) -> None:
        if type(self.context) is not StorageContext or type(self.content) is not bytes:
            raise StorageValidationError("blob staging inputs must be exact")
        exact_string(self.reservation_id, "reservation_id")
        if len(self.content) > MAX_ARTIFACT_BYTES:
            raise StorageValidationError("blob content exceeds its declared bound")


@dataclass(frozen=True, slots=True)
class ArtifactMutationCommand:
    context: StorageContext
    artifact_id: str

    def __post_init__(self) -> None:
        if type(self.context) is not StorageContext:
            raise StorageValidationError("context must be exact")
        exact_string(self.artifact_id, "artifact_id")
        if self.artifact_id != self.context.identity.resource_id:
            raise StorageValidationError("artifact identity must match context")


@dataclass(frozen=True, slots=True)
class ValidateOutputCommand:
    context: StorageContext
    operation_id: str
    payload: dict[str, Any]

    def __post_init__(self) -> None:
        if type(self.context) is not StorageContext or type(self.payload) is not dict:
            raise StorageValidationError("output validation inputs must be exact")
        exact_string(self.operation_id, "operation_id")


@dataclass(frozen=True, slots=True)
class PolishOutputCommand:
    context: StorageContext
    output_id: str
    presentation: dict[str, str]

    def __post_init__(self) -> None:
        if type(self.context) is not StorageContext or type(self.presentation) is not dict:
            raise StorageValidationError("polishing inputs must be exact")
        exact_string(self.output_id, "output_id")
        if self.output_id != self.context.identity.resource_id:
            raise StorageValidationError("output identity must match context")


@dataclass(frozen=True, slots=True)
class RebuildProjectionCommand:
    context: StorageContext
    projection_id: str
    limit: int

    def __post_init__(self) -> None:
        if type(self.context) is not StorageContext:
            raise StorageValidationError("context must be exact")
        exact_string(self.projection_id, "projection_id")
        exact_int(self.limit, "limit", minimum=1, maximum=200)


@dataclass(frozen=True, slots=True)
class ReplayProjectionCommand:
    context: StorageContext
    projection_id: str
    after_event_id: int
    limit: int

    def __post_init__(self) -> None:
        if type(self.context) is not StorageContext:
            raise StorageValidationError("context must be exact")
        exact_string(self.projection_id, "projection_id")
        exact_int(self.after_event_id, "after_event_id")
        exact_int(self.limit, "limit", minimum=1, maximum=200)


@dataclass(frozen=True, slots=True)
class RecoverArtifactsCommand:
    context: StorageContext
    limit: int

    def __post_init__(self) -> None:
        if type(self.context) is not StorageContext:
            raise StorageValidationError("context must be exact")
        exact_int(self.limit, "limit", minimum=1, maximum=200)


@dataclass(frozen=True, slots=True)
class ArtifactReadQuery:
    principal: StoragePrincipal
    identity: StorageIdentity
    expected_version: int
    expected_activation_epoch: int
    fencing_token: int

    def __post_init__(self) -> None:
        if type(self.principal) is not StoragePrincipal or type(self.identity) is not StorageIdentity:
            raise StorageValidationError("read identity must be exact")
        exact_int(self.expected_version, "expected_version", minimum=1)
        exact_int(self.expected_activation_epoch, "expected_activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)


@dataclass(frozen=True, slots=True)
class OutputReadQuery:
    principal: StoragePrincipal
    identity: StorageIdentity

    def __post_init__(self) -> None:
        if type(self.principal) is not StoragePrincipal or type(self.identity) is not StorageIdentity:
            raise StorageValidationError("output read identity must be exact")


@dataclass(frozen=True, slots=True)
class PublicFileQuery:
    principal: StoragePrincipal
    owner_scope: OwnerScope
    file_id: PublicFileId

    def __post_init__(self) -> None:
        if (type(self.principal) is not StoragePrincipal
                or type(self.owner_scope) is not OwnerScope
                or type(self.file_id) is not PublicFileId):
            raise StorageValidationError("public file query must be exact")


class StorageResultKind(str, Enum):
    ARTIFACT = "artifact"
    BLOB = "content_addressed_blob"
    OUTPUT = "structured_output"
    PROJECTION = "projection_cursor"
    RECOVERY = "artifact_recovery"


@dataclass(frozen=True, slots=True)
class StorageResult:
    kind: StorageResultKind
    resource_id: str
    version: int
    activation_epoch: int
    fencing_token: int
    state: str
    attributes: tuple[tuple[str, str | int | bool], ...]
    event_ids: tuple[int, ...] = ()
    replayed: bool = False

    def __post_init__(self) -> None:
        if type(self.kind) is not StorageResultKind:
            raise StorageValidationError("result kind must be exact")
        exact_string(self.resource_id, "resource_id")
        exact_int(self.version, "version")
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)
        exact_string(self.state, "state")
        if (type(self.attributes) is not tuple or len(self.attributes) > 32
                or any(type(item) is not tuple or len(item) != 2
                       or type(item[0]) is not str
                       or type(item[1]) not in {str, int, bool}
                       for item in self.attributes)):
            raise StorageValidationError("result attributes must be closed")
        if (type(self.event_ids) is not tuple
                or any(type(item) is not int or not 1 <= item <= MAX_SIGNED_64
                       for item in self.event_ids)):
            raise StorageValidationError("event identities are invalid")
        if type(self.replayed) is not bool:
            raise StorageValidationError("replayed must be exact")

    def as_replay(self) -> StorageResult:
        return StorageResult(self.kind, self.resource_id, self.version,
                             self.activation_epoch, self.fencing_token,
                             self.state, self.attributes, self.event_ids, True)


@dataclass(frozen=True, slots=True)
class ArtifactReadResult:
    artifact: StorageResult
    content: bytes

    def __post_init__(self) -> None:
        if type(self.artifact) is not StorageResult or type(self.content) is not bytes:
            raise StorageValidationError("artifact read result must be exact")


@dataclass(frozen=True, slots=True)
class OutputReadResult:
    output: StorageResult
    payload_json: str

    def __post_init__(self) -> None:
        if (type(self.output) is not StorageResult or type(self.payload_json) is not str
                or not self.payload_json or len(self.payload_json) > 1_000_000):
            raise StorageValidationError("output read result must be exact")


@dataclass(frozen=True, slots=True)
class PublicFileResult:
    file_id: PublicFileId
    media_type: str
    content: bytes
    digest: str
    size: int

    def __post_init__(self) -> None:
        if type(self.file_id) is not PublicFileId or type(self.content) is not bytes:
            raise StorageValidationError("public file result must be exact")
        exact_string(self.media_type, "media_type", maximum=120, identifier=False)
        BlobFact(self.digest, self.size).verify(self.content)
