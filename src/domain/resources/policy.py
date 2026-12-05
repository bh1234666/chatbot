"""Pure policy rules for quota, fair contention, leasing, and stale-use fencing."""

from __future__ import annotations

from datetime import datetime

from .errors import ResourceCapacityExceeded, ResourcePermissionDenied, ResourceVersionConflict
from .model import (
    FairContentionQueue,
    GrantState,
    LeaseState,
    OwnerScope,
    QuotaDecision,
    ResourceGrant,
    ResourceIdentity,
    ResourceLease,
    ResourcePolicy,
    ResourcePrincipal,
    ResourceUsage,
    ResourceVector,
    exact_time,
)


class ResourcePolicyRules:
    """Deny-by-default, deterministic policies with no adapter imports."""

    @staticmethod
    def require_owner(principal: ResourcePrincipal, identity: ResourceIdentity,
                      capability: str) -> None:
        if type(principal) is not ResourcePrincipal or type(identity) is not ResourceIdentity:
            raise ResourcePermissionDenied()
        principal.require(identity, capability)

    @staticmethod
    def compare_policy(policy: ResourcePolicy, *, expected_version: int,
                       expected_activation_epoch: int, fencing_token: int) -> None:
        if (type(policy) is not ResourcePolicy or type(expected_version) is not int
                or type(expected_activation_epoch) is not int
                or type(fencing_token) is not int
                or policy.version != expected_version
                or policy.activation_epoch != expected_activation_epoch
                or policy.fencing_token != fencing_token):
            raise ResourceVersionConflict()

    @staticmethod
    def quota(policy: ResourcePolicy, *, owner_usage: ResourceUsage,
              deployment_usage: ResourceVector,
              requested: ResourceVector) -> QuotaDecision:
        if (type(policy) is not ResourcePolicy or type(owner_usage) is not ResourceUsage
                or type(deployment_usage) is not ResourceVector
                or type(requested) is not ResourceVector):
            raise ResourcePermissionDenied()
        if (owner_usage.deployment_id != policy.identity.deployment_id
                or owner_usage.owner_scope != policy.identity.owner_scope):
            raise ResourcePermissionDenied()
        owner_after = owner_usage.total.plus(requested)
        deployment_after = deployment_usage.plus(requested)
        owner_ok = owner_after.fits_within(policy.owner_quota)
        deployment_ok = deployment_after.fits_within(policy.capacity)
        return QuotaDecision(
            allowed=owner_ok and deployment_ok,
            requested=requested,
            owner_after=owner_after,
            deployment_after=deployment_after,
            policy_version=policy.version,
            activation_epoch=policy.activation_epoch,
            reason=("within_quota" if owner_ok and deployment_ok
                    else "owner_quota_exceeded" if not owner_ok
                    else "deployment_capacity_exceeded"),
        )

    @classmethod
    def require_quota(cls, policy: ResourcePolicy, *, owner_usage: ResourceUsage,
                      deployment_usage: ResourceVector,
                      requested: ResourceVector) -> QuotaDecision:
        decision = cls.quota(policy, owner_usage=owner_usage,
                             deployment_usage=deployment_usage, requested=requested)
        if not decision.allowed:
            raise ResourceCapacityExceeded(decision.reason)
        return decision

    @staticmethod
    def require_grant(grant: ResourceGrant, *, policy: ResourcePolicy,
                      now: datetime, expected_version: int,
                      expected_activation_epoch: int,
                      fencing_token: int) -> None:
        if (type(grant) is not ResourceGrant or type(policy) is not ResourcePolicy
                or type(expected_version) is not int
                or type(expected_activation_epoch) is not int
                or type(fencing_token) is not int
                or grant.version != expected_version
                or grant.activation_epoch != expected_activation_epoch
                or grant.fencing_token != fencing_token
                or not grant.usable(now=now, policy=policy)):
            raise ResourceVersionConflict("grant version, epoch, fence, or policy binding is stale")

    @staticmethod
    def select_fair(queue: FairContentionQueue, *, expected_version: int,
                    expected_activation_epoch: int, fencing_token: int,
                    now: datetime, available: ResourceVector
                    ) -> tuple[FairContentionQueue, str | None]:
        if type(queue) is not FairContentionQueue:
            raise ResourcePermissionDenied()
        updated, ticket = queue.pop_fair(expected_version=expected_version,
                                         expected_activation_epoch=expected_activation_epoch,
                                         fencing_token=fencing_token,
                                         now=now, available=available)
        return updated, ticket.lease_id if ticket is not None else None

    @staticmethod
    def activate(lease: ResourceLease, *, expected_version: int,
                 expected_activation_epoch: int, fencing_token: int,
                 now: datetime, ttl_seconds: int) -> ResourceLease:
        if type(lease) is not ResourceLease:
            raise ResourcePermissionDenied()
        return lease.transition(
            LeaseState.ACTIVE,
            expected_version=expected_version,
            expected_activation_epoch=expected_activation_epoch,
            fencing_token=fencing_token,
            now=now,
            ttl_seconds=ttl_seconds,
        )

    @staticmethod
    def terminal(lease: ResourceLease, target: LeaseState, *, expected_version: int,
                 expected_activation_epoch: int, fencing_token: int,
                 now: datetime) -> ResourceLease:
        if type(lease) is not ResourceLease or target not in {
            LeaseState.RELEASED, LeaseState.REVOKED, LeaseState.EXPIRED
        }:
            raise ResourcePermissionDenied()
        return lease.transition(
            target,
            expected_version=expected_version,
            expected_activation_epoch=expected_activation_epoch,
            fencing_token=fencing_token,
            now=now,
        )

    @staticmethod
    def assert_owner_scope(record_scope: OwnerScope, requested_scope: OwnerScope) -> None:
        if (type(record_scope) is not OwnerScope or type(requested_scope) is not OwnerScope
                or record_scope != requested_scope):
            raise ResourcePermissionDenied()

    @staticmethod
    def effective_available(policy: ResourcePolicy,
                            deployment_usage: ResourceVector) -> ResourceVector:
        if type(policy) is not ResourcePolicy or type(deployment_usage) is not ResourceVector:
            raise ResourcePermissionDenied()
        if not deployment_usage.fits_within(policy.capacity):
            raise ResourceCapacityExceeded("authoritative usage exceeds policy capacity")
        return policy.capacity.minus(deployment_usage)

    @staticmethod
    def grant_is_terminal(grant: ResourceGrant, *, now: datetime) -> bool:
        instant = exact_time(now, "now")
        return (grant.state is not GrantState.ACTIVE
                or grant.expires_at is not None and instant >= grant.expires_at)
