"""Hexagonal ports for CMP-08 persistence, identity, time, and observations."""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime
from typing import Mapping, Protocol

from src.domain.resources import (
    FairContentionQueue,
    IdempotencyRecord,
    OwnerScope,
    ResourceEvent,
    ResourceGrant,
    ResourceIdentity,
    ResourceLease,
    ResourcePolicy,
    ResourceUsage,
    ResourceVector,
)


class ResourceClockPort(Protocol):
    def now(self) -> datetime: ...


class ResourceIdentityPort(Protocol):
    def new_identity(self, *, deployment_id: str, owner_scope: OwnerScope,
                     correlation_id: str, kind: str) -> ResourceIdentity: ...

    def new_id(self, *, kind: str) -> str: ...


class ResourceTransactionPort(Protocol):
    """One transaction; accepted effect, idempotency, event and view commit together."""

    def policy(self, *, deployment_id: str, owner_scope: OwnerScope) -> ResourcePolicy | None: ...
    def save_policy(self, policy: ResourcePolicy) -> None: ...

    def grant(self, *, grant_id: str, deployment_id: str,
              owner_scope: OwnerScope) -> ResourceGrant | None: ...
    def save_grant(self, grant: ResourceGrant) -> None: ...

    def lease(self, *, lease_id: str, deployment_id: str,
              owner_scope: OwnerScope) -> ResourceLease | None: ...
    def save_lease(self, lease: ResourceLease) -> None: ...

    def queue(self, *, queue_id: str, deployment_id: str,
              owner_scope: OwnerScope) -> FairContentionQueue | None: ...
    def save_queue(self, queue: FairContentionQueue) -> None: ...

    def owner_usage(self, *, policy_id: str, deployment_id: str,
                    owner_scope: OwnerScope) -> ResourceUsage: ...
    def deployment_usage(self, *, policy_id: str,
                         deployment_id: str) -> ResourceVector: ...
    def due_active_leases(self, *, deployment_id: str, now: datetime,
                          limit: int) -> tuple[ResourceLease, ...]: ...

    def idempotency(self, *, principal_id: str, key: str) -> IdempotencyRecord | None: ...
    def save_idempotency(self, record: IdempotencyRecord) -> None: ...

    def next_event_identity(self, *, stream_id: str) -> tuple[int, int]: ...
    def append_event(self, event: ResourceEvent) -> None: ...
    def commit(self) -> None: ...


class ResourceUnitOfWorkPort(AbstractContextManager[ResourceTransactionPort], Protocol):
    def __enter__(self) -> ResourceTransactionPort: ...
    def __exit__(self, exc_type, exc_value, traceback) -> bool | None: ...


class ResourceAuditPort(Protocol):
    """Receives only allowlisted identifiers/counters after durable commit."""

    def emit(self, fields: Mapping[str, str | int | bool]) -> None: ...

