"""Closed commands, queries, and typed public results for CMP-08."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import re
import uuid
from typing import Any

from src.domain.resources import (
    CONTRACT_VERSION,
    LeaseUseAuthorization,
    OwnerScope,
    ResourceCapability,
    ResourceIdentity,
    ResourcePrincipal,
    ResourceValidationError,
    ResourceVector,
    stable_request_hash,
)


MAX_SIGNED_64 = 2**63 - 1
MAX_QUEUE_SIZE = 10_000
MAX_TTL_SECONDS = 86_400
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")


def _uuid(value: Any, name: str) -> str:
    if type(value) is not str:
        raise ResourceValidationError(f"{name} must be a UUID string")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise ResourceValidationError(f"{name} must be a UUID string") from None
    if str(parsed) != value.lower():
        raise ResourceValidationError(f"{name} must use canonical UUID form")
    return value.lower()


def _bounded(value: Any, name: str, minimum: int = 1, maximum: int = 200) -> str:
    if (type(value) is not str or not minimum <= len(value) <= maximum
            or _IDENTIFIER.fullmatch(value) is None):
        raise ResourceValidationError(f"{name} is outside its declared bounds")
    return value


def _stamp(value: Any, name: str, *, minimum: int = 0,
           maximum: int = MAX_SIGNED_64) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ResourceValidationError(f"{name} must be an exact integer")
    return value


@dataclass(frozen=True, slots=True)
class MutationContext:
    contract_version: str
    request_id: str
    idempotency_key: str
    principal: ResourcePrincipal
    identity: ResourceIdentity
    expected_version: int
    expected_activation_epoch: int
    expected_fencing_token: int

    def __post_init__(self) -> None:
        if type(self.contract_version) is not str or self.contract_version != CONTRACT_VERSION:
            raise ResourceValidationError("unsupported contract version")
        _uuid(self.request_id, "request_id")
        _bounded(self.idempotency_key, "idempotency_key", 8, 200)
        if type(self.principal) is not ResourcePrincipal or type(self.identity) is not ResourceIdentity:
            raise ResourceValidationError("principal and identity must have exact declared types")
        _stamp(self.expected_version, "expected_version")
        _stamp(self.expected_activation_epoch, "expected_activation_epoch", minimum=1)
        _stamp(self.expected_fencing_token, "expected_fencing_token", minimum=1)

    def hash(self, operation: str, parts: tuple[str | int | bool, ...]) -> str:
        _bounded(operation, "operation")
        return stable_request_hash((
            operation, self.request_id, self.principal.principal_id,
            self.identity.deployment_id, self.identity.owner_scope.value,
            self.identity.resource_id, self.expected_version,
            self.expected_activation_epoch, self.expected_fencing_token,
            *parts,
        ))


@dataclass(frozen=True, slots=True)
class QueryContext:
    contract_version: str
    principal: ResourcePrincipal
    deployment_id: str
    owner_scope: OwnerScope
    resource_id: str

    def __post_init__(self) -> None:
        if type(self.contract_version) is not str or self.contract_version != CONTRACT_VERSION:
            raise ResourceValidationError("unsupported contract version")
        if type(self.principal) is not ResourcePrincipal or type(self.owner_scope) is not OwnerScope:
            raise ResourceValidationError("query identity has an undeclared type")
        _bounded(self.deployment_id, "deployment_id", 1, 64)
        _bounded(self.resource_id, "resource_id")


@dataclass(frozen=True, slots=True)
class PutPolicyCommand:
    context: MutationContext
    capacity: ResourceVector
    owner_quota: ResourceVector
    queue_limit: int
    lease_ttl_seconds: int
    aging_seconds: int

    def __post_init__(self) -> None:
        if (type(self.context) is not MutationContext
                or type(self.capacity) is not ResourceVector
                or type(self.owner_quota) is not ResourceVector):
            raise ResourceValidationError("policy command fields have undeclared types")
        _stamp(self.queue_limit, "queue_limit", minimum=1, maximum=MAX_QUEUE_SIZE)
        _stamp(self.lease_ttl_seconds, "lease_ttl_seconds", minimum=5,
               maximum=MAX_TTL_SECONDS)
        _stamp(self.aging_seconds, "aging_seconds", minimum=1,
               maximum=MAX_TTL_SECONDS)


@dataclass(frozen=True, slots=True)
class CreateGrantCommand:
    context: MutationContext
    policy_id: str
    capability: ResourceCapability
    amount: ResourceVector
    priority: int
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if (type(self.context) is not MutationContext
                or type(self.capability) is not ResourceCapability
                or type(self.amount) is not ResourceVector):
            raise ResourceValidationError("grant command fields have undeclared types")
        _bounded(self.policy_id, "policy_id")
        _stamp(self.priority, "priority", maximum=255)
        if self.expires_at is not None and (type(self.expires_at) is not datetime
                                            or self.expires_at.tzinfo is None):
            raise ResourceValidationError("expires_at must be timezone-aware")


@dataclass(frozen=True, slots=True)
class RequestLeaseCommand:
    context: MutationContext
    policy_id: str
    grant_id: str
    holder: str
    amount: ResourceVector
    priority: int
    queue_version: int
    queue_activation_epoch: int
    queue_fencing_token: int

    def __post_init__(self) -> None:
        if type(self.context) is not MutationContext or type(self.amount) is not ResourceVector:
            raise ResourceValidationError("lease request fields have undeclared types")
        for value, name in ((self.policy_id, "policy_id"), (self.grant_id, "grant_id"),
                            (self.holder, "holder")):
            _bounded(value, name)
        _stamp(self.priority, "priority", maximum=255)
        _stamp(self.queue_version, "queue_version")
        _stamp(self.queue_activation_epoch, "queue_activation_epoch", minimum=1)
        _stamp(self.queue_fencing_token, "queue_fencing_token", minimum=1)


@dataclass(frozen=True, slots=True)
class GrantNextLeaseCommand:
    context: MutationContext
    policy_id: str
    queue_id: str

    def __post_init__(self) -> None:
        if type(self.context) is not MutationContext:
            raise ResourceValidationError("context must be exact")
        _bounded(self.policy_id, "policy_id")
        _bounded(self.queue_id, "queue_id")


class LeaseAction(str, Enum):
    ACTIVATE = "activate"
    RENEW = "renew"
    CONSUME = "consume"
    RELEASE = "release"
    REVOKE = "revoke"
    EXPIRE = "expire"


@dataclass(frozen=True, slots=True)
class ChangeLeaseCommand:
    context: MutationContext
    lease_id: str
    action: LeaseAction
    amount: ResourceVector | None = None
    ttl_seconds: int | None = None

    def __post_init__(self) -> None:
        if type(self.context) is not MutationContext or type(self.action) is not LeaseAction:
            raise ResourceValidationError("lease change fields have undeclared types")
        _bounded(self.lease_id, "lease_id")
        if self.lease_id != self.context.identity.resource_id:
            raise ResourceValidationError("lease identity must match mutation context")
        if self.amount is not None and type(self.amount) is not ResourceVector:
            raise ResourceValidationError("amount must be an exact ResourceVector")
        if self.ttl_seconds is not None:
            _stamp(self.ttl_seconds, "ttl_seconds", minimum=5,
                   maximum=MAX_TTL_SECONDS)
        if self.action is LeaseAction.CONSUME and self.amount is None:
            raise ResourceValidationError("consume requires an amount")
        if self.action in {LeaseAction.ACTIVATE, LeaseAction.RENEW} and self.ttl_seconds is None:
            raise ResourceValidationError("activate and renew require ttl_seconds")
        if self.action not in {LeaseAction.CONSUME} and self.amount is not None:
            raise ResourceValidationError("only consume accepts an amount")


@dataclass(frozen=True, slots=True)
class AssertLeaseUseQuery:
    context: MutationContext
    lease_id: str
    expected_version: int
    expected_activation_epoch: int
    fencing_token: int
    amount: ResourceVector | None = None

    def __post_init__(self) -> None:
        if type(self.context) is not MutationContext:
            raise ResourceValidationError("query mutation context must be exact")
        _bounded(self.lease_id, "lease_id")
        if self.lease_id != self.context.identity.resource_id:
            raise ResourceValidationError("lease identity must match mutation context")
        _stamp(self.expected_version, "expected_version", minimum=1)
        _stamp(self.expected_activation_epoch, "expected_activation_epoch", minimum=1)
        _stamp(self.fencing_token, "fencing_token", minimum=1)
        if (self.expected_version != self.context.expected_version
                or self.expected_activation_epoch != self.context.expected_activation_epoch
                or self.fencing_token != self.context.expected_fencing_token):
            raise ResourceValidationError("lease-use stamps must match mutation context")
        if self.amount is not None and type(self.amount) is not ResourceVector:
            raise ResourceValidationError("amount must be an exact ResourceVector")


class ResultKind(str, Enum):
    POLICY = "resource_policy"
    GRANT = "resource_grant"
    LEASE = "resource_lease"
    QUOTA = "quota_decision"
    CONTENTION = "contention_order"
    LEASE_USE = "lease_use"


@dataclass(frozen=True, slots=True)
class ResourceResult:
    kind: ResultKind
    resource_id: str
    version: int
    activation_epoch: int
    fencing_token: int
    state: str
    attributes: tuple[tuple[str, str | int | bool], ...]
    event_ids: tuple[int, ...] = ()
    replayed: bool = False

    def __post_init__(self) -> None:
        if type(self.kind) is not ResultKind:
            raise ResourceValidationError("result kind must be exact")
        _bounded(self.resource_id, "resource_id")
        _stamp(self.version, "version")
        _stamp(self.activation_epoch, "activation_epoch", minimum=1)
        _stamp(self.fencing_token, "fencing_token", minimum=1)
        _bounded(self.state, "state")
        if (type(self.attributes) is not tuple or len(self.attributes) > 32
                or any(type(item) is not tuple or len(item) != 2
                       or type(item[0]) is not str
                       or type(item[1]) not in {str, int, bool}
                       for item in self.attributes)):
            raise ResourceValidationError("result attributes must be closed and bounded")
        if (type(self.event_ids) is not tuple
                or any(type(item) is not int or not 1 <= item <= MAX_SIGNED_64
                       for item in self.event_ids)):
            raise ResourceValidationError("event ids must be positive integers")
        if type(self.replayed) is not bool:
            raise ResourceValidationError("replayed must be an exact boolean")

    def as_replay(self) -> ResourceResult:
        return ResourceResult(
            self.kind, self.resource_id, self.version, self.activation_epoch,
            self.fencing_token, self.state, self.attributes, self.event_ids, True,
        )


@dataclass(frozen=True, slots=True)
class LeaseUseResult:
    authorization: LeaseUseAuthorization | None = None
    denial: ResourceResult | None = None

    def __post_init__(self) -> None:
        authorized = type(self.authorization) is LeaseUseAuthorization and self.denial is None
        denied = self.authorization is None and type(self.denial) is ResourceResult
        if not (authorized or denied):
            raise ResourceValidationError("lease use result must contain one exact outcome")
