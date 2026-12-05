"""Persistence owner port for scoped capability mounts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from src.domain.generic_capabilities.catalog.scoped_mount import (
    MountGrantCeiling, MountScope, ScopedCapabilityMount,
)


@dataclass(frozen=True, slots=True)
class ExplicitUserRequestFact:
    request_ref: str
    owner_scope: str
    workspace_scope: str | None
    capability_id: str
    capability_version: str


@dataclass(frozen=True, slots=True)
class MountAuthorityGrant:
    authority_ref: str
    owner_scope: str
    workspace_scope: str | None
    mount_scope: MountScope
    grant_ceiling: MountGrantCeiling
    authorized: bool


@dataclass(frozen=True, slots=True)
class DeployedCapabilityFact:
    deployed_capability_ref: str
    capability_id: str
    capability_version: str
    readiness: str


@dataclass(frozen=True, slots=True)
class HelperOriginFact:
    explicit_user_request_ref: str
    actor_ref: str
    origin: str
    parent_grant_ceiling: MountGrantCeiling | None


class ExplicitUserRequestPort(Protocol):
    def resolve(self, *, explicit_user_request_ref: str) -> ExplicitUserRequestFact: ...
    def assert_owner(self, *, fact: ExplicitUserRequestFact, owner_scope: str,
                     workspace_scope: str | None) -> bool: ...


class MountAuthorityPort(Protocol):
    def authorize(self, *, authority_ref: str, owner_scope: str,
                  workspace_scope: str | None, mount_scope: MountScope,
                  grant_ceiling: MountGrantCeiling) -> MountAuthorityGrant: ...


class DeployedCapabilityPort(Protocol):
    def resolve_exact(self, *, capability_id: str, capability_version: str,
                      deployed_capability_ref: str) -> DeployedCapabilityFact: ...


class HelperOriginPort(Protocol):
    def resolve_origin(self, *, explicit_user_request_ref: str,
                       actor_ref: str) -> HelperOriginFact: ...


class ScopedMountRepositoryPort(Protocol):
    def create(self, mount: ScopedCapabilityMount) -> ScopedCapabilityMount: ...
    def read(self, *, owner_scope: str, mount_id: str) -> ScopedCapabilityMount | None: ...
    def update(self, mount: ScopedCapabilityMount, *, expected_revision: int) -> ScopedCapabilityMount: ...
    def active_for_owner(self, *, owner_scope: str) -> tuple[ScopedCapabilityMount, ...]: ...
