"""Domain contract for explicit-request, owner-scoped custom capability mounts."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum


class ScopedMountError(ValueError):
    pass


class MountScope(str, Enum):
    OWNER = "OWNER"
    WORKSPACE = "WORKSPACE"


class MountState(str, Enum):
    ACTIVE = "ACTIVE"
    DISABLED = "DISABLED"
    RETIRED = "RETIRED"


def _required(value: str, field: str) -> str:
    if type(value) is not str or not value.strip() or len(value) > 512:
        raise ScopedMountError(f"{field} must be a bounded non-empty string")
    return value


@dataclass(frozen=True, slots=True)
class MountGrantCeiling:
    capability_ids: tuple[str, ...]
    permissions: tuple[str, ...]
    effect_classes: tuple[str, ...]
    resource_budget: tuple[tuple[str, int], ...]
    deadline_epoch_ms: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "capability_ids", tuple(self.capability_ids))
        object.__setattr__(self, "permissions", tuple(self.permissions))
        object.__setattr__(self, "effect_classes", tuple(self.effect_classes))
        object.__setattr__(self, "resource_budget", tuple(tuple(row) for row in self.resource_budget))
        for values, field in ((self.capability_ids, "capability_ids"),
                              (self.permissions, "permissions"),
                              (self.effect_classes, "effect_classes")):
            if len(set(values)) != len(values):
                raise ScopedMountError(f"{field} contains duplicates")
            for value in values:
                _required(value, field)
        names = tuple(name for name, _ in self.resource_budget)
        if len(set(names)) != len(names):
            raise ScopedMountError("resource budget contains duplicates")
        for name, amount in self.resource_budget:
            _required(name, "resource class")
            if type(amount) is not int or amount < 0:
                raise ScopedMountError("resource amount must be a non-negative integer")
        if type(self.deadline_epoch_ms) is not int or self.deadline_epoch_ms <= 0:
            raise ScopedMountError("deadline must be a positive epoch millisecond")

    def is_subset_of(self, parent: "MountGrantCeiling") -> bool:
        child_budget = dict(self.resource_budget)
        parent_budget = dict(parent.resource_budget)
        return (
            set(self.capability_ids).issubset(parent.capability_ids)
            and set(self.permissions).issubset(parent.permissions)
            and set(self.effect_classes).issubset(parent.effect_classes)
            and all(name in parent_budget and amount <= parent_budget[name]
                    for name, amount in child_budget.items())
            and self.deadline_epoch_ms <= parent.deadline_epoch_ms
        )


@dataclass(frozen=True, slots=True)
class ScopedCapabilityMount:
    mount_id: str
    capability_id: str
    capability_version: str
    deployed_capability_ref: str
    explicit_user_request_ref: str
    authority_ref: str
    owner_scope: str
    workspace_scope: str | None
    mount_scope: MountScope
    state: MountState
    grant_ceiling: MountGrantCeiling
    revision: int

    def __post_init__(self) -> None:
        for field in ("mount_id", "capability_id", "capability_version",
                      "deployed_capability_ref", "explicit_user_request_ref",
                      "authority_ref", "owner_scope"):
            _required(getattr(self, field), field)
        if type(self.mount_scope) is not MountScope or type(self.state) is not MountState:
            raise ScopedMountError("mount scope/state must use the closed enum")
        if self.mount_scope is MountScope.WORKSPACE:
            _required(self.workspace_scope or "", "workspace_scope")
        elif self.workspace_scope is not None:
            raise ScopedMountError("workspace_scope is allowed only for WORKSPACE mounts")
        if type(self.grant_ceiling) is not MountGrantCeiling or self.capability_id not in self.grant_ceiling.capability_ids:
            raise ScopedMountError("grant ceiling must contain the mounted capability")
        if type(self.revision) is not int or self.revision < 1:
            raise ScopedMountError("revision must be positive")

    def visible_to(self, *, owner_scope: str, workspace_scope: str | None) -> bool:
        if self.state is not MountState.ACTIVE or self.owner_scope != owner_scope:
            return False
        return self.mount_scope is MountScope.OWNER or (
            self.mount_scope is MountScope.WORKSPACE and self.workspace_scope == workspace_scope
        )

    def transition(self, state: MountState) -> "ScopedCapabilityMount":
        if self.state is MountState.RETIRED or state is MountState.ACTIVE:
            raise ScopedMountError("mount cannot be reactivated or leave RETIRED")
        if state not in (MountState.DISABLED, MountState.RETIRED):
            raise ScopedMountError("unsupported mount transition")
        return replace(self, state=state, revision=self.revision + 1)


@dataclass(frozen=True, slots=True)
class CreateScopedMount:
    """Create intent; helper ceilings must narrow all structured grant dimensions."""
    mount_id: str
    capability_id: str
    capability_version: str
    deployed_capability_ref: str
    explicit_user_request_ref: str
    authority_ref: str
    owner_scope: str
    workspace_scope: str | None
    mount_scope: MountScope
    requested_grant_ceiling: MountGrantCeiling

    def to_mount(self) -> ScopedCapabilityMount:
        if self.mount_scope not in (MountScope.OWNER, MountScope.WORKSPACE):
            raise ScopedMountError("custom mounts are limited to OWNER or WORKSPACE")
        return ScopedCapabilityMount(
            mount_id=self.mount_id,
            capability_id=self.capability_id,
            capability_version=self.capability_version,
            deployed_capability_ref=self.deployed_capability_ref,
            explicit_user_request_ref=self.explicit_user_request_ref,
            authority_ref=self.authority_ref,
            owner_scope=self.owner_scope,
            workspace_scope=self.workspace_scope,
            mount_scope=self.mount_scope,
            state=MountState.ACTIVE,
            grant_ceiling=self.requested_grant_ceiling,
            revision=1,
        )
