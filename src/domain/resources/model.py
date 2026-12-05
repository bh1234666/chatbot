"""Exact, adapter-independent values and aggregates for CMP-08 ResourcePolicy."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import re
from types import MappingProxyType
from typing import Any, Mapping

from .errors import (
    ResourceCapacityExceeded,
    ResourcePermissionDenied,
    ResourceStaleUse,
    ResourceValidationError,
    ResourceVersionConflict,
)


CONTRACT_VERSION = "1.0"
MAX_IDENTIFIER = 200
MAX_QUEUE_SIZE = 10_000
MAX_TTL_SECONDS = 86_400
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")


def exact_string(value: Any, name: str, *, maximum: int = MAX_IDENTIFIER) -> str:
    if (type(value) is not str or not value or len(value) > maximum
            or _IDENTIFIER.fullmatch(value) is None):
        raise ResourceValidationError(f"{name} must be a bounded identifier")
    return value


def exact_int(value: Any, name: str, *, minimum: int = 0,
              maximum: int = 2**63 - 1) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ResourceValidationError(f"{name} must be an exact bounded integer")
    return value


def exact_time(value: Any, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise ResourceValidationError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class OwnerScope:
    value: str

    def __post_init__(self) -> None:
        exact_string(self.value, "owner_scope")

    def contains(self, candidate: OwnerScope) -> bool:
        if type(candidate) is not OwnerScope:
            return False
        return candidate.value == self.value or candidate.value.startswith(self.value + "/")


@dataclass(frozen=True, slots=True)
class ResourceIdentity:
    deployment_id: str
    owner_scope: OwnerScope
    correlation_id: str
    resource_id: str

    def __post_init__(self) -> None:
        exact_string(self.deployment_id, "deployment_id", maximum=64)
        if type(self.owner_scope) is not OwnerScope:
            raise ResourceValidationError("owner_scope must be an exact OwnerScope")
        exact_string(self.correlation_id, "correlation_id")
        exact_string(self.resource_id, "resource_id")


@dataclass(frozen=True, slots=True)
class ResourcePrincipal:
    deployment_id: str
    owner_scope: OwnerScope
    principal_id: str
    capabilities: frozenset[str]

    def __post_init__(self) -> None:
        exact_string(self.deployment_id, "deployment_id", maximum=64)
        if type(self.owner_scope) is not OwnerScope:
            raise ResourceValidationError("owner_scope must be an exact OwnerScope")
        exact_string(self.principal_id, "principal_id")
        if (type(self.capabilities) is not frozenset
                or any(type(item) is not str or not item or len(item) > 120
                       for item in self.capabilities)):
            raise ResourceValidationError("capabilities must be an exact frozenset of strings")

    def require(self, identity: ResourceIdentity, capability: str) -> None:
        if (type(identity) is not ResourceIdentity or type(capability) is not str
                or self.deployment_id != identity.deployment_id
                or not self.owner_scope.contains(identity.owner_scope)
                or capability not in self.capabilities):
            raise ResourcePermissionDenied()


class ResourceCapability(str, Enum):
    CPU = "cpu"
    MEMORY = "memory"
    WORKER = "worker"
    COMPOSITE = "composite"


@dataclass(frozen=True, slots=True)
class ResourceVector:
    cpu_slots: int
    memory_mb: int
    worker_slots: int

    def __post_init__(self) -> None:
        exact_int(self.cpu_slots, "cpu_slots", maximum=1_000_000)
        exact_int(self.memory_mb, "memory_mb", maximum=2**40)
        exact_int(self.worker_slots, "worker_slots", maximum=1_000_000)

    @classmethod
    def zero(cls) -> ResourceVector:
        return cls(0, 0, 0)

    def is_zero(self) -> bool:
        return self == ResourceVector.zero()

    def fits_within(self, limit: ResourceVector) -> bool:
        if type(limit) is not ResourceVector:
            return False
        return (self.cpu_slots <= limit.cpu_slots
                and self.memory_mb <= limit.memory_mb
                and self.worker_slots <= limit.worker_slots)

    def plus(self, other: ResourceVector) -> ResourceVector:
        if type(other) is not ResourceVector:
            raise ResourceValidationError("resource vector must have its exact declared type")
        return ResourceVector(
            self.cpu_slots + other.cpu_slots,
            self.memory_mb + other.memory_mb,
            self.worker_slots + other.worker_slots,
        )

    def minus(self, other: ResourceVector) -> ResourceVector:
        if type(other) is not ResourceVector or not other.fits_within(self):
            raise ResourceCapacityExceeded("resource accounting would become negative")
        return ResourceVector(
            self.cpu_slots - other.cpu_slots,
            self.memory_mb - other.memory_mb,
            self.worker_slots - other.worker_slots,
        )

    def public(self) -> Mapping[str, int]:
        return MappingProxyType({
            "cpu_slots": self.cpu_slots,
            "memory_mb": self.memory_mb,
            "worker_slots": self.worker_slots,
        })


@dataclass(frozen=True, slots=True)
class ResourcePolicy:
    identity: ResourceIdentity
    policy_id: str
    version: int
    activation_epoch: int
    fencing_token: int
    capacity: ResourceVector
    owner_quota: ResourceVector
    queue_limit: int
    lease_ttl_seconds: int
    aging_seconds: int
    updated_at: datetime

    def __post_init__(self) -> None:
        if type(self.identity) is not ResourceIdentity:
            raise ResourceValidationError("identity must be an exact ResourceIdentity")
        exact_string(self.policy_id, "policy_id")
        exact_int(self.version, "version")
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)
        if type(self.capacity) is not ResourceVector or type(self.owner_quota) is not ResourceVector:
            raise ResourceValidationError("capacity and quota must be exact ResourceVector values")
        if not self.owner_quota.fits_within(self.capacity):
            raise ResourceValidationError("owner quota cannot exceed deployment capacity")
        exact_int(self.queue_limit, "queue_limit", minimum=1, maximum=MAX_QUEUE_SIZE)
        exact_int(self.lease_ttl_seconds, "lease_ttl_seconds", minimum=5,
                  maximum=MAX_TTL_SECONDS)
        exact_int(self.aging_seconds, "aging_seconds", minimum=1, maximum=86_400)
        exact_time(self.updated_at, "updated_at")

    def successor(self, *, expected_version: int, capacity: ResourceVector,
                  owner_quota: ResourceVector, queue_limit: int,
                  lease_ttl_seconds: int, aging_seconds: int,
                  now: datetime) -> ResourcePolicy:
        if type(expected_version) is not int or expected_version != self.version:
            raise ResourceVersionConflict()
        return replace(
            self,
            version=self.version + 1,
            activation_epoch=self.activation_epoch + 1,
            fencing_token=self.fencing_token + 1,
            capacity=capacity,
            owner_quota=owner_quota,
            queue_limit=queue_limit,
            lease_ttl_seconds=lease_ttl_seconds,
            aging_seconds=aging_seconds,
            updated_at=exact_time(now, "now"),
        )


class GrantState(str, Enum):
    ACTIVE = "active"
    RELEASED = "released"
    REVOKED = "revoked"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class ResourceGrant:
    identity: ResourceIdentity
    grant_id: str
    policy_id: str
    policy_version: int
    version: int
    activation_epoch: int
    fencing_token: int
    capability: ResourceCapability
    amount: ResourceVector
    priority: int
    state: GrantState
    issued_at: datetime
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if type(self.identity) is not ResourceIdentity:
            raise ResourceValidationError("identity must be an exact ResourceIdentity")
        exact_string(self.grant_id, "grant_id")
        exact_string(self.policy_id, "policy_id")
        exact_int(self.policy_version, "policy_version")
        exact_int(self.version, "version", minimum=1)
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)
        if type(self.capability) is not ResourceCapability or type(self.amount) is not ResourceVector:
            raise ResourceValidationError("grant capability or amount has an undeclared type")
        if self.amount.is_zero():
            raise ResourceValidationError("grant amount cannot be zero")
        exact_int(self.priority, "priority", maximum=255)
        if type(self.state) is not GrantState:
            raise ResourceValidationError("grant state has an undeclared type")
        issued = exact_time(self.issued_at, "issued_at")
        if self.expires_at is not None and exact_time(self.expires_at, "expires_at") <= issued:
            raise ResourceValidationError("grant expiry must follow issuance")

    def usable(self, *, now: datetime, policy: ResourcePolicy) -> bool:
        instant = exact_time(now, "now")
        return (type(policy) is ResourcePolicy and self.state is GrantState.ACTIVE
                and self.policy_id == policy.policy_id
                and self.policy_version == policy.version
                and self.activation_epoch == policy.activation_epoch
                and (self.expires_at is None or instant < self.expires_at))


class LeaseState(str, Enum):
    REQUESTED = "requested"
    GRANTED = "granted"
    ACTIVE = "active"
    RELEASED = "released"
    REVOKED = "revoked"
    EXPIRED = "expired"


LEASE_TERMINAL_STATES = frozenset({LeaseState.RELEASED, LeaseState.REVOKED, LeaseState.EXPIRED})
_LEASE_TRANSITIONS = MappingProxyType({
    LeaseState.REQUESTED: frozenset({LeaseState.GRANTED}),
    LeaseState.GRANTED: frozenset({LeaseState.ACTIVE}),
    LeaseState.ACTIVE: LEASE_TERMINAL_STATES,
})


@dataclass(frozen=True, slots=True)
class ResourceLease:
    identity: ResourceIdentity
    lease_id: str
    grant_id: str
    policy_id: str
    policy_version: int
    version: int
    activation_epoch: int
    fencing_token: int
    state: LeaseState
    holder: str
    amount: ResourceVector
    consumed: ResourceVector
    requested_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if type(self.identity) is not ResourceIdentity:
            raise ResourceValidationError("identity must be an exact ResourceIdentity")
        for value, name in ((self.lease_id, "lease_id"), (self.grant_id, "grant_id"),
                            (self.policy_id, "policy_id"), (self.holder, "holder")):
            exact_string(value, name)
        exact_int(self.policy_version, "policy_version")
        exact_int(self.version, "version", minimum=1)
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)
        if type(self.state) is not LeaseState:
            raise ResourceValidationError("lease state has an undeclared type")
        if type(self.amount) is not ResourceVector or type(self.consumed) is not ResourceVector:
            raise ResourceValidationError("lease amounts must be exact ResourceVector values")
        if self.amount.is_zero() or not self.consumed.fits_within(self.amount):
            raise ResourceValidationError("lease amount or consumption is invalid")
        requested = exact_time(self.requested_at, "requested_at")
        exact_time(self.updated_at, "updated_at")
        if self.expires_at is not None and exact_time(self.expires_at, "expires_at") <= requested:
            raise ResourceValidationError("lease expiry must follow request time")
        if self.state in {LeaseState.ACTIVE, LeaseState.EXPIRED} and self.expires_at is None:
            raise ResourceValidationError("active or expired lease requires an expiry")

    @property
    def terminal(self) -> bool:
        return self.state in LEASE_TERMINAL_STATES

    def _compare(self, *, expected_version: int, expected_activation_epoch: int,
                 fencing_token: int) -> None:
        if (type(expected_version) is not int or type(expected_activation_epoch) is not int
                or type(fencing_token) is not int or expected_version != self.version
                or expected_activation_epoch != self.activation_epoch
                or fencing_token != self.fencing_token):
            raise ResourceVersionConflict()

    def transition(self, target: LeaseState, *, expected_version: int,
                   expected_activation_epoch: int, fencing_token: int,
                   now: datetime, ttl_seconds: int | None = None) -> ResourceLease:
        self._compare(expected_version=expected_version,
                      expected_activation_epoch=expected_activation_epoch,
                      fencing_token=fencing_token)
        if type(target) is not LeaseState or target not in _LEASE_TRANSITIONS.get(self.state, frozenset()):
            raise ResourceVersionConflict("lease state transition is not declared")
        instant = exact_time(now, "now")
        expiry = self.expires_at
        if target is LeaseState.ACTIVE:
            exact_int(ttl_seconds, "ttl_seconds", minimum=5, maximum=MAX_TTL_SECONDS)
            expiry = instant + timedelta(seconds=ttl_seconds)
        elif target is LeaseState.EXPIRED:
            if expiry is None or instant < expiry:
                raise ResourceVersionConflict("lease has not reached its expiry")
        return replace(self, state=target, version=self.version + 1,
                       fencing_token=self.fencing_token + 1,
                       updated_at=instant, expires_at=expiry)

    def renew(self, *, expected_version: int, expected_activation_epoch: int,
              fencing_token: int, now: datetime, ttl_seconds: int) -> ResourceLease:
        self._compare(expected_version=expected_version,
                      expected_activation_epoch=expected_activation_epoch,
                      fencing_token=fencing_token)
        if self.state is not LeaseState.ACTIVE:
            raise ResourceVersionConflict("only an active lease can renew")
        instant = exact_time(now, "now")
        exact_int(ttl_seconds, "ttl_seconds", minimum=5, maximum=MAX_TTL_SECONDS)
        if self.expires_at is None or instant >= self.expires_at:
            raise ResourceStaleUse()
        return replace(self, version=self.version + 1,
                       activation_epoch=self.activation_epoch + 1,
                       fencing_token=self.fencing_token + 1,
                       updated_at=instant,
                       expires_at=instant + timedelta(seconds=ttl_seconds))

    def consume(self, amount: ResourceVector, *, expected_version: int,
                expected_activation_epoch: int, fencing_token: int,
                now: datetime) -> ResourceLease:
        self.assert_usable(expected_version=expected_version,
                           expected_activation_epoch=expected_activation_epoch,
                           fencing_token=fencing_token, now=now, amount=amount)
        consumed = self.consumed.plus(amount)
        if not consumed.fits_within(self.amount):
            raise ResourceCapacityExceeded("lease consumption exceeds its grant")
        return replace(self, consumed=consumed, version=self.version + 1,
                       fencing_token=self.fencing_token + 1,
                       updated_at=exact_time(now, "now"))

    def assert_usable(self, *, expected_version: int, expected_activation_epoch: int,
                      fencing_token: int, now: datetime,
                      amount: ResourceVector | None = None) -> None:
        try:
            self._compare(expected_version=expected_version,
                          expected_activation_epoch=expected_activation_epoch,
                          fencing_token=fencing_token)
        except ResourceVersionConflict:
            raise ResourceStaleUse() from None
        instant = exact_time(now, "now")
        if (self.state is not LeaseState.ACTIVE or self.expires_at is None
                or instant >= self.expires_at):
            raise ResourceStaleUse()
        if amount is not None:
            if type(amount) is not ResourceVector or not self.consumed.plus(amount).fits_within(self.amount):
                raise ResourceCapacityExceeded("lease has insufficient remaining capacity")


@dataclass(frozen=True, slots=True)
class ContentionTicket:
    identity: ResourceIdentity
    ticket_id: str
    lease_id: str
    grant_id: str
    amount: ResourceVector
    priority: int
    enqueued_at: datetime
    stable_sequence: int

    def __post_init__(self) -> None:
        if type(self.identity) is not ResourceIdentity or type(self.amount) is not ResourceVector:
            raise ResourceValidationError("ticket identity or amount has an undeclared type")
        for value, name in ((self.ticket_id, "ticket_id"), (self.lease_id, "lease_id"),
                            (self.grant_id, "grant_id")):
            exact_string(value, name)
        exact_int(self.priority, "priority", maximum=255)
        exact_time(self.enqueued_at, "enqueued_at")
        exact_int(self.stable_sequence, "stable_sequence", minimum=1)

    def fair_key(self, *, now: datetime, aging_seconds: int,
                 owner_service_count: int) -> tuple[Any, ...]:
        instant = exact_time(now, "now")
        exact_int(aging_seconds, "aging_seconds", minimum=1, maximum=86_400)
        exact_int(owner_service_count, "owner_service_count")
        waited = max(0, int((instant - self.enqueued_at).total_seconds()))
        effective_priority = min(255, self.priority + waited // aging_seconds)
        return (-effective_priority, owner_service_count, self.enqueued_at,
                self.stable_sequence, self.ticket_id)


@dataclass(frozen=True, slots=True)
class FairContentionQueue:
    identity: ResourceIdentity
    queue_id: str
    version: int
    activation_epoch: int
    fencing_token: int
    max_size: int
    aging_seconds: int
    next_sequence: int
    tickets: tuple[ContentionTicket, ...] = ()
    owner_service_counts: tuple[tuple[str, int], ...] = ()

    def __post_init__(self) -> None:
        if type(self.identity) is not ResourceIdentity:
            raise ResourceValidationError("queue identity must be exact")
        exact_string(self.queue_id, "queue_id")
        exact_int(self.version, "version")
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)
        exact_int(self.max_size, "max_size", minimum=1, maximum=MAX_QUEUE_SIZE)
        exact_int(self.aging_seconds, "aging_seconds", minimum=1, maximum=86_400)
        exact_int(self.next_sequence, "next_sequence", minimum=1)
        if (type(self.tickets) is not tuple
                or any(type(item) is not ContentionTicket for item in self.tickets)
                or len(self.tickets) > self.max_size):
            raise ResourceValidationError("queue tickets are invalid or unbounded")
        if (type(self.owner_service_counts) is not tuple
                or any(type(item) is not tuple or len(item) != 2
                       or type(item[0]) is not str or type(item[1]) is not int or item[1] < 0
                       for item in self.owner_service_counts)):
            raise ResourceValidationError("owner service counters are invalid")

    def enqueue(self, ticket: ContentionTicket, *, expected_version: int,
                expected_activation_epoch: int, fencing_token: int) -> FairContentionQueue:
        if type(ticket) is not ContentionTicket or type(expected_version) is not int:
            raise ResourceValidationError("ticket or version has an undeclared type")
        if (expected_version != self.version
                or type(expected_activation_epoch) is not int
                or expected_activation_epoch != self.activation_epoch
                or type(fencing_token) is not int or fencing_token != self.fencing_token):
            raise ResourceVersionConflict()
        if (ticket.identity.deployment_id != self.identity.deployment_id
                or ticket.identity.owner_scope != self.identity.owner_scope):
            raise ResourcePermissionDenied()
        if len(self.tickets) >= self.max_size:
            raise ResourceCapacityExceeded("contention queue is full")
        if any(item.ticket_id == ticket.ticket_id or item.lease_id == ticket.lease_id
               for item in self.tickets):
            raise ResourceVersionConflict("ticket identity already exists")
        if ticket.stable_sequence != self.next_sequence:
            raise ResourceVersionConflict("ticket stable sequence is stale")
        return replace(self, version=self.version + 1,
                       fencing_token=self.fencing_token + 1,
                       next_sequence=self.next_sequence + 1,
                       tickets=self.tickets + (ticket,))

    def pop_fair(self, *, expected_version: int, expected_activation_epoch: int,
                 fencing_token: int, now: datetime,
                 available: ResourceVector) -> tuple[FairContentionQueue, ContentionTicket | None]:
        if (type(expected_version) is not int or expected_version != self.version
                or type(expected_activation_epoch) is not int
                or expected_activation_epoch != self.activation_epoch
                or type(fencing_token) is not int or fencing_token != self.fencing_token):
            raise ResourceVersionConflict()
        if type(available) is not ResourceVector:
            raise ResourceValidationError("available capacity must be exact")
        counts = dict(self.owner_service_counts)
        eligible = [item for item in self.tickets if item.amount.fits_within(available)]
        if not eligible:
            return self, None
        selected = min(eligible, key=lambda item: item.fair_key(
            now=now, aging_seconds=self.aging_seconds,
            owner_service_count=counts.get(item.identity.owner_scope.value, 0),
        ))
        owner = selected.identity.owner_scope.value
        counts[owner] = counts.get(owner, 0) + 1
        updated = replace(
            self,
            version=self.version + 1,
            fencing_token=self.fencing_token + 1,
            tickets=tuple(item for item in self.tickets if item.ticket_id != selected.ticket_id),
            owner_service_counts=tuple(sorted(counts.items())),
        )
        return updated, selected


@dataclass(frozen=True, slots=True)
class ResourceUsage:
    deployment_id: str
    owner_scope: OwnerScope
    active: ResourceVector
    reserved: ResourceVector

    def __post_init__(self) -> None:
        exact_string(self.deployment_id, "deployment_id", maximum=64)
        if (type(self.owner_scope) is not OwnerScope or type(self.active) is not ResourceVector
                or type(self.reserved) is not ResourceVector):
            raise ResourceValidationError("usage fields have undeclared types")

    @property
    def total(self) -> ResourceVector:
        return self.active.plus(self.reserved)


@dataclass(frozen=True, slots=True)
class QuotaDecision:
    allowed: bool
    requested: ResourceVector
    owner_after: ResourceVector
    deployment_after: ResourceVector
    policy_version: int
    activation_epoch: int
    reason: str

    def __post_init__(self) -> None:
        if type(self.allowed) is not bool:
            raise ResourceValidationError("allowed must be an exact boolean")
        if any(type(item) is not ResourceVector
               for item in (self.requested, self.owner_after, self.deployment_after)):
            raise ResourceValidationError("quota vectors must be exact")
        exact_int(self.policy_version, "policy_version")
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_string(self.reason, "reason")


@dataclass(frozen=True, slots=True)
class LeaseUseAuthorization:
    lease_id: str
    grant_id: str
    owner_scope: OwnerScope
    version: int
    activation_epoch: int
    fencing_token: int
    expires_at: datetime

    def __post_init__(self) -> None:
        exact_string(self.lease_id, "lease_id")
        exact_string(self.grant_id, "grant_id")
        if type(self.owner_scope) is not OwnerScope:
            raise ResourceValidationError("owner_scope must be exact")
        exact_int(self.version, "version", minimum=1)
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)
        exact_time(self.expires_at, "expires_at")


@dataclass(frozen=True, slots=True)
class ResourceEvent:
    event_id: int
    stream_id: str
    stream_seq: int
    event_type: str
    correlation_id: str
    actor_id: str
    owner_scope: OwnerScope
    occurred_at: datetime
    version: int
    activation_epoch: int
    fencing_token: int
    attributes: tuple[tuple[str, str | int | bool], ...]

    def __post_init__(self) -> None:
        exact_int(self.event_id, "event_id", minimum=1)
        exact_string(self.stream_id, "stream_id")
        exact_int(self.stream_seq, "stream_seq", minimum=1)
        exact_string(self.event_type, "event_type")
        exact_string(self.correlation_id, "correlation_id")
        exact_string(self.actor_id, "actor_id")
        if type(self.owner_scope) is not OwnerScope:
            raise ResourceValidationError("event owner scope must be exact")
        exact_time(self.occurred_at, "occurred_at")
        exact_int(self.version, "version")
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)
        if (type(self.attributes) is not tuple or len(self.attributes) > 32
                or any(type(item) is not tuple or len(item) != 2
                       or type(item[0]) is not str
                       or type(item[1]) not in {str, int, bool}
                       for item in self.attributes)):
            raise ResourceValidationError("event attributes must be closed, typed, and bounded")


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    principal_id: str
    key: str
    request_hash: str
    result: Any

    def __post_init__(self) -> None:
        exact_string(self.principal_id, "principal_id")
        exact_string(self.key, "idempotency_key")
        if (type(self.request_hash) is not str or len(self.request_hash) != 64
                or any(char not in "0123456789abcdef" for char in self.request_hash)):
            raise ResourceValidationError("request_hash must be a lowercase SHA-256")


def stable_request_hash(parts: tuple[str | int | bool, ...]) -> str:
    if (type(parts) is not tuple or len(parts) > 64
            or any(type(item) not in {str, int, bool} for item in parts)):
        raise ResourceValidationError("request hash parts must be closed and typed")
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()
