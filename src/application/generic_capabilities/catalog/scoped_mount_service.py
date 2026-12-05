"""Application service for explicit scoped mounts and CapabilityView projection."""

from __future__ import annotations

from dataclasses import dataclass

from src.domain.generic_capabilities.catalog.scoped_mount import (
    CreateScopedMount, MountState, ScopedCapabilityMount, ScopedMountError,
)

from .scoped_mount_ports import (
    DeployedCapabilityPort, ExplicitUserRequestPort, HelperOriginPort, MountAuthorityPort,
    ScopedMountRepositoryPort,
)


@dataclass(frozen=True, slots=True)
class ScopedCapabilityView:
    owner_scope: str
    workspace_scope: str | None
    standard_capabilities: tuple[str, ...]
    mounted_capabilities: tuple[ScopedCapabilityMount, ...]

    @property
    def capability_ids(self) -> tuple[str, ...]:
        return self.standard_capabilities + tuple(item.capability_id for item in self.mounted_capabilities)


class ScopedMountService:
    """Coordinates existing deployed capability references; generates or installs nothing."""

    def __init__(self, repository: ScopedMountRepositoryPort,
                 explicit_requests: ExplicitUserRequestPort,
                 authorities: MountAuthorityPort,
                 deployed_capabilities: DeployedCapabilityPort,
                 helper_origins: HelperOriginPort,
                 standard_capabilities: tuple[str, ...]) -> None:
        if len(set(standard_capabilities)) != len(standard_capabilities):
            raise ScopedMountError("standard deployment capability list contains duplicates")
        self.repository = repository
        self.explicit_requests = explicit_requests
        self.authorities = authorities
        self.deployed_capabilities = deployed_capabilities
        self.helper_origins = helper_origins
        self.standard_capabilities = standard_capabilities

    def mount_from_explicit_request(self, command: CreateScopedMount, *, actor_ref: str) -> ScopedCapabilityMount:
        request = self.explicit_requests.resolve(
            explicit_user_request_ref=command.explicit_user_request_ref)
        if (request.request_ref != command.explicit_user_request_ref
                or not self.explicit_requests.assert_owner(
                    fact=request, owner_scope=command.owner_scope,
                    workspace_scope=command.workspace_scope)
                or request.capability_id != command.capability_id
                or request.capability_version != command.capability_version):
            raise ScopedMountError("explicit request does not bind the exact owner/workspace/capability")
        origin = self.helper_origins.resolve_origin(
            explicit_user_request_ref=command.explicit_user_request_ref, actor_ref=actor_ref)
        if (origin.explicit_user_request_ref != command.explicit_user_request_ref
                or origin.actor_ref != actor_ref or origin.origin not in {"USER", "HELPER"}):
            raise ScopedMountError("actor origin fact differs")
        if origin.origin == "HELPER":
            if (origin.parent_grant_ceiling is None
                    or not command.requested_grant_ceiling.is_subset_of(origin.parent_grant_ceiling)):
                raise ScopedMountError("helper mount may only narrow its authoritative parent ceiling")
        elif origin.parent_grant_ceiling is not None:
            raise ScopedMountError("non-helper origin cannot carry a helper parent ceiling")
        authority = self.authorities.authorize(
            authority_ref=command.authority_ref, owner_scope=command.owner_scope,
            workspace_scope=command.workspace_scope, mount_scope=command.mount_scope,
            grant_ceiling=command.requested_grant_ceiling)
        if (not authority.authorized or authority.authority_ref != command.authority_ref
                or authority.owner_scope != command.owner_scope
                or authority.workspace_scope != command.workspace_scope
                or authority.mount_scope is not command.mount_scope
                or authority.grant_ceiling != command.requested_grant_ceiling):
            raise ScopedMountError("authority does not bind the exact mount scope and grant ceiling")
        deployed = self.deployed_capabilities.resolve_exact(
            capability_id=command.capability_id,
            capability_version=command.capability_version,
            deployed_capability_ref=command.deployed_capability_ref)
        if (deployed.deployed_capability_ref != command.deployed_capability_ref
                or deployed.capability_id != command.capability_id
                or deployed.capability_version != command.capability_version
                or deployed.readiness != "READY"):
            raise ScopedMountError("deployed capability exact identity is absent or not READY")
        return self.repository.create(command.to_mount())

    def disable(self, *, owner_scope: str, mount_id: str, expected_revision: int) -> ScopedCapabilityMount:
        return self._transition(owner_scope, mount_id, expected_revision, MountState.DISABLED)

    def retire(self, *, owner_scope: str, mount_id: str, expected_revision: int) -> ScopedCapabilityMount:
        return self._transition(owner_scope, mount_id, expected_revision, MountState.RETIRED)

    def _transition(self, owner_scope: str, mount_id: str, expected_revision: int,
                    state: MountState) -> ScopedCapabilityMount:
        current = self.repository.read(owner_scope=owner_scope, mount_id=mount_id)
        if current is None or current.revision != expected_revision:
            raise ScopedMountError("mount is missing or revision is stale")
        return self.repository.update(current.transition(state), expected_revision=expected_revision)

    def capability_view(self, *, owner_scope: str,
                        workspace_scope: str | None) -> ScopedCapabilityView:
        mounted = tuple(
            item for item in self.repository.active_for_owner(owner_scope=owner_scope)
            if item.visible_to(owner_scope=owner_scope, workspace_scope=workspace_scope)
        )
        return ScopedCapabilityView(owner_scope, workspace_scope,
                                    self.standard_capabilities, mounted)
