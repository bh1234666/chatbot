"""Transactional CMP-08 use cases expressed only through declared ports."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable

from src.domain.resources import (
    ContentionTicket,
    FairContentionQueue,
    GrantState,
    IdempotencyRecord,
    LeaseState,
    LeaseUseAuthorization,
    OwnerScope,
    ResourceEvent,
    ResourceGrant,
    ResourceIdentity,
    ResourceLease,
    ResourceNotFound,
    ResourcePermissionDenied,
    ResourcePolicy,
    ResourcePolicyRules,
    ResourceStaleUse,
    ResourceUsage,
    ResourceValidationError,
    ResourceVector,
    ResourceVersionConflict,
    exact_time,
)

from .commands import (
    AssertLeaseUseQuery,
    ChangeLeaseCommand,
    CreateGrantCommand,
    GrantNextLeaseCommand,
    LeaseAction,
    LeaseUseResult,
    MutationContext,
    PutPolicyCommand,
    QueryContext,
    RequestLeaseCommand,
    ResourceResult,
    ResultKind,
)
from .ports import ResourceAuditPort, ResourceClockPort, ResourceTransactionPort, ResourceUnitOfWorkPort


WRITE_CAPABILITY = "resource.write"
READ_CAPABILITY = "resource.read"
ADMIN_CAPABILITY = "resource.admin"


class ResourcePolicyService:
    """Own policy, grant, lease, quota and fair contention state transitions."""

    def __init__(self, unit_of_work: ResourceUnitOfWorkPort,
                 clock: ResourceClockPort, audit: ResourceAuditPort | None = None) -> None:
        if unit_of_work is None or clock is None:
            raise ResourceValidationError("unit_of_work and clock ports are required")
        self._uow = unit_of_work
        self._clock = clock
        self._audit_port = audit

    def _now(self) -> datetime:
        value = self._clock.now()
        return exact_time(value, "clock.now")

    @staticmethod
    def _replay(tx: ResourceTransactionPort, context: MutationContext,
                request_hash: str) -> ResourceResult | None:
        existing = tx.idempotency(principal_id=context.principal.principal_id,
                                  key=context.idempotency_key)
        if existing is None:
            return None
        if (type(existing) is not IdempotencyRecord
                or existing.request_hash != request_hash
                or type(existing.result) is not ResourceResult):
            raise ResourceVersionConflict("idempotency identity is bound to another request")
        return existing.result.as_replay()

    @staticmethod
    def _event(tx: ResourceTransactionPort, *, identity: ResourceIdentity,
               actor_id: str, event_type: str, occurred_at: datetime,
               version: int, activation_epoch: int, fencing_token: int,
               attributes: tuple[tuple[str, str | int | bool], ...],
               correlation_id: str | None = None) -> ResourceEvent:
        stream_id = f"resource:{identity.resource_id}"
        event_id, stream_seq = tx.next_event_identity(stream_id=stream_id)
        if type(event_id) is not int or type(stream_seq) is not int:
            raise ResourceValidationError("event identity port returned undeclared values")
        return ResourceEvent(
            event_id=event_id,
            stream_id=stream_id,
            stream_seq=stream_seq,
            event_type=event_type,
            correlation_id=identity.correlation_id if correlation_id is None else correlation_id,
            actor_id=actor_id,
            owner_scope=identity.owner_scope,
            occurred_at=occurred_at,
            version=version,
            activation_epoch=activation_epoch,
            fencing_token=fencing_token,
            attributes=attributes,
        )

    @staticmethod
    def _finish(tx: ResourceTransactionPort, *, context: MutationContext,
                request_hash: str, result: ResourceResult,
                events: tuple[ResourceEvent, ...]) -> ResourceResult:
        if type(result) is not ResourceResult or any(type(item) is not ResourceEvent for item in events):
            raise ResourceValidationError("transaction result or events have undeclared types")
        for event in events:
            tx.append_event(event)
        stored = replace(result, event_ids=tuple(item.event_id for item in events))
        tx.save_idempotency(IdempotencyRecord(
            context.principal.principal_id,
            context.idempotency_key,
            request_hash,
            stored,
        ))
        tx.commit()
        return stored

    def _record_stale_use(self, tx: ResourceTransactionPort, *,
                          context: MutationContext, lease: ResourceLease,
                          request_hash: str, occurred_at: datetime) -> ResourceResult:
        """Atomically record a replayable denial without changing lease state."""
        result = ResourceResult(
            ResultKind.LEASE_USE,
            lease.lease_id,
            lease.version,
            lease.activation_epoch,
            lease.fencing_token,
            "stale_use_denied",
            (("code", "STALE_RESOURCE_USE"), ("lease_state", lease.state.value)),
        )
        event = self._event(
            tx,
            identity=lease.identity,
            actor_id=context.principal.principal_id,
            event_type="resource.stale_use_rejected",
            occurred_at=occurred_at,
            version=lease.version,
            activation_epoch=lease.activation_epoch,
            fencing_token=lease.fencing_token,
            attributes=(("lease_id", lease.lease_id),
                        ("code", "STALE_RESOURCE_USE")),
            correlation_id=context.identity.correlation_id,
        )
        return self._finish(tx, context=context, request_hash=request_hash,
                            result=result, events=(event,))

    @staticmethod
    def _lease_stamps_match(lease: ResourceLease, context: MutationContext) -> bool:
        return (lease.version == context.expected_version
                and lease.activation_epoch == context.expected_activation_epoch
                and lease.fencing_token == context.expected_fencing_token)

    def _audit(self, result: ResourceResult, operation: str) -> None:
        if self._audit_port is None:
            return
        fields = {
            "component_id": "CMP-08",
            "operation": operation,
            "resource_id": result.resource_id,
            "version": result.version,
            "activation_epoch": result.activation_epoch,
            "fencing_token": result.fencing_token,
            "state": result.state,
            "replayed": result.replayed,
        }
        self._audit_port.emit(fields)

    @staticmethod
    def _same_resource(left: ResourceIdentity, right: ResourceIdentity) -> bool:
        """Correlation identifies a request, not the durable aggregate."""
        return (type(left) is ResourceIdentity and type(right) is ResourceIdentity
                and left.deployment_id == right.deployment_id
                and left.owner_scope == right.owner_scope
                and left.resource_id == right.resource_id)

    @staticmethod
    def _policy_result(policy: ResourcePolicy, *, replayed: bool = False) -> ResourceResult:
        return ResourceResult(
            ResultKind.POLICY,
            policy.policy_id,
            policy.version,
            policy.activation_epoch,
            policy.fencing_token,
            "active",
            (
                ("cpu_slots", policy.capacity.cpu_slots),
                ("memory_mb", policy.capacity.memory_mb),
                ("worker_slots", policy.capacity.worker_slots),
                ("queue_limit", policy.queue_limit),
                ("lease_ttl_seconds", policy.lease_ttl_seconds),
            ),
            replayed=replayed,
        )

    @staticmethod
    def _grant_result(grant: ResourceGrant) -> ResourceResult:
        return ResourceResult(
            ResultKind.GRANT,
            grant.grant_id,
            grant.version,
            grant.activation_epoch,
            grant.fencing_token,
            grant.state.value,
            (
                ("policy_id", grant.policy_id),
                ("policy_version", grant.policy_version),
                ("capability", grant.capability.value),
                ("priority", grant.priority),
            ),
        )

    @staticmethod
    def _lease_result(lease: ResourceLease) -> ResourceResult:
        return ResourceResult(
            ResultKind.LEASE,
            lease.lease_id,
            lease.version,
            lease.activation_epoch,
            lease.fencing_token,
            lease.state.value,
            (
                ("grant_id", lease.grant_id),
                ("policy_id", lease.policy_id),
                ("policy_version", lease.policy_version),
                ("holder", lease.holder),
                ("cpu_slots", lease.amount.cpu_slots),
                ("memory_mb", lease.amount.memory_mb),
                ("worker_slots", lease.amount.worker_slots),
            ),
        )

    def put_policy(self, command: PutPolicyCommand) -> ResourceResult:
        if type(command) is not PutPolicyCommand:
            raise ResourceValidationError("command must be an exact PutPolicyCommand")
        context = command.context
        context.principal.require(context.identity, WRITE_CAPABILITY)
        request_hash = context.hash("resource_policy.put", (
            command.capacity.cpu_slots, command.capacity.memory_mb,
            command.capacity.worker_slots, command.owner_quota.cpu_slots,
            command.owner_quota.memory_mb, command.owner_quota.worker_slots,
            command.queue_limit, command.lease_ttl_seconds, command.aging_seconds,
        ))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "resource_policy.put")
                return replay
            current = tx.policy(deployment_id=context.identity.deployment_id,
                                owner_scope=context.identity.owner_scope)
            if current is None:
                if (context.expected_version != 0 or context.expected_activation_epoch != 1
                        or context.expected_fencing_token != 1):
                    raise ResourceVersionConflict()
                policy = ResourcePolicy(
                    identity=context.identity,
                    policy_id=context.identity.resource_id,
                    version=1,
                    activation_epoch=1,
                    fencing_token=1,
                    capacity=command.capacity,
                    owner_quota=command.owner_quota,
                    queue_limit=command.queue_limit,
                    lease_ttl_seconds=command.lease_ttl_seconds,
                    aging_seconds=command.aging_seconds,
                    updated_at=now,
                )
            else:
                if (type(current) is not ResourcePolicy
                        or not self._same_resource(current.identity, context.identity)):
                    raise ResourcePermissionDenied()
                ResourcePolicyRules.compare_policy(
                    current,
                    expected_version=context.expected_version,
                    expected_activation_epoch=context.expected_activation_epoch,
                    fencing_token=context.expected_fencing_token,
                )
                policy = current.successor(
                    expected_version=context.expected_version,
                    capacity=command.capacity,
                    owner_quota=command.owner_quota,
                    queue_limit=command.queue_limit,
                    lease_ttl_seconds=command.lease_ttl_seconds,
                    aging_seconds=command.aging_seconds,
                    now=now,
                )
            tx.save_policy(policy)
            event = self._event(
                tx, identity=policy.identity, actor_id=context.principal.principal_id,
                event_type="resource.policy_published", occurred_at=now,
                version=policy.version, activation_epoch=policy.activation_epoch,
                fencing_token=policy.fencing_token,
                attributes=(("policy_id", policy.policy_id),),
                correlation_id=context.identity.correlation_id,
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=self._policy_result(policy), events=(event,))
        self._audit(result, "resource_policy.put")
        return result

    def create_grant(self, command: CreateGrantCommand) -> ResourceResult:
        if type(command) is not CreateGrantCommand:
            raise ResourceValidationError("command must be an exact CreateGrantCommand")
        context = command.context
        context.principal.require(context.identity, WRITE_CAPABILITY)
        request_hash = context.hash("resource_grant.create", (
            command.policy_id, command.capability.value,
            command.amount.cpu_slots, command.amount.memory_mb,
            command.amount.worker_slots, command.priority,
            command.expires_at.isoformat() if command.expires_at else "none",
        ))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "resource_grant.create")
                return replay
            policy = tx.policy(deployment_id=context.identity.deployment_id,
                               owner_scope=context.identity.owner_scope)
            if type(policy) is not ResourcePolicy or policy.policy_id != command.policy_id:
                raise ResourceNotFound("policy")
            ResourcePolicyRules.compare_policy(
                policy,
                expected_version=context.expected_version,
                expected_activation_epoch=context.expected_activation_epoch,
                fencing_token=context.expected_fencing_token,
            )
            owner_usage = tx.owner_usage(policy_id=policy.policy_id,
                                         deployment_id=policy.identity.deployment_id,
                                         owner_scope=policy.identity.owner_scope)
            deployment_usage = tx.deployment_usage(policy_id=policy.policy_id,
                                                   deployment_id=policy.identity.deployment_id)
            ResourcePolicyRules.require_quota(
                policy, owner_usage=owner_usage,
                deployment_usage=deployment_usage, requested=command.amount,
            )
            grant = ResourceGrant(
                identity=context.identity,
                grant_id=context.identity.resource_id,
                policy_id=policy.policy_id,
                policy_version=policy.version,
                version=1,
                activation_epoch=policy.activation_epoch,
                fencing_token=1,
                capability=command.capability,
                amount=command.amount,
                priority=command.priority,
                state=GrantState.ACTIVE,
                issued_at=now,
                expires_at=command.expires_at,
            )
            if tx.grant(grant_id=grant.grant_id, deployment_id=grant.identity.deployment_id,
                        owner_scope=grant.identity.owner_scope) is not None:
                raise ResourceVersionConflict("grant identity already exists")
            tx.save_grant(grant)
            event = self._event(
                tx, identity=grant.identity, actor_id=context.principal.principal_id,
                event_type="resource.grant_issued", occurred_at=now,
                version=grant.version, activation_epoch=grant.activation_epoch,
                fencing_token=grant.fencing_token,
                attributes=(("grant_id", grant.grant_id), ("policy_id", grant.policy_id)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=self._grant_result(grant), events=(event,))
        self._audit(result, "resource_grant.create")
        return result

    def request_lease(self, command: RequestLeaseCommand) -> ResourceResult:
        if type(command) is not RequestLeaseCommand:
            raise ResourceValidationError("command must be an exact RequestLeaseCommand")
        context = command.context
        context.principal.require(context.identity, WRITE_CAPABILITY)
        request_hash = context.hash("resource_lease.request", (
            command.policy_id, command.grant_id, command.holder,
            command.amount.cpu_slots, command.amount.memory_mb,
            command.amount.worker_slots, command.priority,
            command.queue_version, command.queue_activation_epoch,
            command.queue_fencing_token,
        ))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "resource_lease.request")
                return replay
            policy = tx.policy(deployment_id=context.identity.deployment_id,
                               owner_scope=context.identity.owner_scope)
            grant = tx.grant(grant_id=command.grant_id,
                             deployment_id=context.identity.deployment_id,
                             owner_scope=context.identity.owner_scope)
            if type(policy) is not ResourcePolicy or policy.policy_id != command.policy_id:
                raise ResourceNotFound("policy")
            if type(grant) is not ResourceGrant:
                raise ResourceNotFound("grant")
            ResourcePolicyRules.require_grant(
                grant, policy=policy, now=now,
                expected_version=context.expected_version,
                expected_activation_epoch=context.expected_activation_epoch,
                fencing_token=context.expected_fencing_token,
            )
            if not command.amount.fits_within(grant.amount):
                raise ResourcePermissionDenied()
            if tx.lease(lease_id=context.identity.resource_id,
                        deployment_id=context.identity.deployment_id,
                        owner_scope=context.identity.owner_scope) is not None:
                raise ResourceVersionConflict("lease identity already exists")
            queue_id = f"queue:{policy.policy_id}"
            queue = tx.queue(queue_id=queue_id,
                             deployment_id=context.identity.deployment_id,
                             owner_scope=context.identity.owner_scope)
            if queue is None:
                if (command.queue_version != 0 or command.queue_activation_epoch != policy.activation_epoch
                        or command.queue_fencing_token != 1):
                    raise ResourceVersionConflict("queue creation stamp is stale")
                queue = FairContentionQueue(
                    ResourceIdentity(context.identity.deployment_id,
                                     context.identity.owner_scope,
                                     context.identity.correlation_id, queue_id),
                    queue_id, 0, policy.activation_epoch, 1,
                    policy.queue_limit, policy.aging_seconds, 1,
                )
            ticket = ContentionTicket(
                identity=context.identity,
                ticket_id=f"ticket:{context.identity.resource_id}",
                lease_id=context.identity.resource_id,
                grant_id=grant.grant_id,
                amount=command.amount,
                priority=command.priority,
                enqueued_at=now,
                stable_sequence=queue.next_sequence,
            )
            queue = queue.enqueue(
                ticket,
                expected_version=command.queue_version,
                expected_activation_epoch=command.queue_activation_epoch,
                fencing_token=command.queue_fencing_token,
            )
            lease = ResourceLease(
                identity=context.identity,
                lease_id=context.identity.resource_id,
                grant_id=grant.grant_id,
                policy_id=policy.policy_id,
                policy_version=policy.version,
                version=1,
                activation_epoch=policy.activation_epoch,
                fencing_token=1,
                state=LeaseState.REQUESTED,
                holder=command.holder,
                amount=command.amount,
                consumed=ResourceVector.zero(),
                requested_at=now,
                updated_at=now,
            )
            tx.save_queue(queue)
            tx.save_lease(lease)
            event = self._event(
                tx, identity=lease.identity, actor_id=context.principal.principal_id,
                event_type="resource.lease_requested", occurred_at=now,
                version=lease.version, activation_epoch=lease.activation_epoch,
                fencing_token=lease.fencing_token,
                attributes=(("lease_id", lease.lease_id), ("grant_id", lease.grant_id),
                            ("queue_version", queue.version)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=self._lease_result(lease), events=(event,))
        self._audit(result, "resource_lease.request")
        return result

    def grant_next(self, command: GrantNextLeaseCommand) -> ResourceResult:
        if type(command) is not GrantNextLeaseCommand:
            raise ResourceValidationError("command must be an exact GrantNextLeaseCommand")
        context = command.context
        context.principal.require(context.identity, ADMIN_CAPABILITY)
        request_hash = context.hash("resource_lease.grant_next", (command.policy_id, command.queue_id))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "resource_lease.grant_next")
                return replay
            policy = tx.policy(deployment_id=context.identity.deployment_id,
                               owner_scope=context.identity.owner_scope)
            queue = tx.queue(queue_id=command.queue_id,
                             deployment_id=context.identity.deployment_id,
                             owner_scope=context.identity.owner_scope)
            if type(policy) is not ResourcePolicy or policy.policy_id != command.policy_id:
                raise ResourceNotFound("policy")
            if type(queue) is not FairContentionQueue:
                raise ResourceNotFound("queue")
            available = ResourcePolicyRules.effective_available(
                policy,
                tx.deployment_usage(policy_id=policy.policy_id,
                                    deployment_id=policy.identity.deployment_id),
            )
            updated_queue, lease_id = ResourcePolicyRules.select_fair(
                queue,
                expected_version=context.expected_version,
                expected_activation_epoch=context.expected_activation_epoch,
                fencing_token=context.expected_fencing_token,
                now=now,
                available=available,
            )
            if lease_id is None:
                result = ResourceResult(
                    ResultKind.CONTENTION, queue.queue_id, queue.version,
                    queue.activation_epoch, queue.fencing_token, "waiting",
                    (("queue_depth", len(queue.tickets)),),
                )
                event = self._event(
                    tx, identity=queue.identity, actor_id=context.principal.principal_id,
                    event_type="resource.contention_waiting", occurred_at=now,
                    version=queue.version, activation_epoch=queue.activation_epoch,
                    fencing_token=queue.fencing_token,
                    attributes=(("queue_depth", len(queue.tickets)),),
                    correlation_id=context.identity.correlation_id,
                )
            else:
                lease = tx.lease(lease_id=lease_id,
                                 deployment_id=context.identity.deployment_id,
                                 owner_scope=context.identity.owner_scope)
                if type(lease) is not ResourceLease:
                    raise ResourceNotFound("lease")
                granted = lease.transition(
                    LeaseState.GRANTED,
                    expected_version=lease.version,
                    expected_activation_epoch=lease.activation_epoch,
                    fencing_token=lease.fencing_token,
                    now=now,
                )
                tx.save_queue(updated_queue)
                tx.save_lease(granted)
                result = self._lease_result(granted)
                event = self._event(
                    tx, identity=granted.identity, actor_id=context.principal.principal_id,
                    event_type="resource.lease_granted", occurred_at=now,
                    version=granted.version, activation_epoch=granted.activation_epoch,
                    fencing_token=granted.fencing_token,
                    attributes=(("lease_id", granted.lease_id),
                                ("queue_version", updated_queue.version)),
                    correlation_id=context.identity.correlation_id,
                )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=result, events=(event,))
        self._audit(result, "resource_lease.grant_next")
        return result

    def change_lease(self, command: ChangeLeaseCommand) -> ResourceResult:
        if type(command) is not ChangeLeaseCommand:
            raise ResourceValidationError("command must be an exact ChangeLeaseCommand")
        context = command.context
        capability = ADMIN_CAPABILITY if command.action in {LeaseAction.REVOKE, LeaseAction.EXPIRE} else WRITE_CAPABILITY
        context.principal.require(context.identity, capability)
        request_hash = context.hash("resource_lease.change", (
            command.lease_id, command.action.value,
            command.amount.cpu_slots if command.amount else 0,
            command.amount.memory_mb if command.amount else 0,
            command.amount.worker_slots if command.amount else 0,
            command.ttl_seconds or 0,
        ))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "resource_lease.change")
                return replay
            lease = tx.lease(lease_id=command.lease_id,
                             deployment_id=context.identity.deployment_id,
                             owner_scope=context.identity.owner_scope)
            if type(lease) is not ResourceLease:
                raise ResourceNotFound("lease")
            if (not self._same_resource(lease.identity, context.identity)
                    or lease.lease_id != command.lease_id):
                raise ResourcePermissionDenied()
            if not self._lease_stamps_match(lease, context):
                result = self._record_stale_use(
                    tx, context=context, lease=lease, request_hash=request_hash,
                    occurred_at=now,
                )
            else:
                common = {
                    "expected_version": context.expected_version,
                    "expected_activation_epoch": context.expected_activation_epoch,
                    "fencing_token": context.expected_fencing_token,
                    "now": now,
                }
                try:
                    if command.action is LeaseAction.ACTIVATE:
                        changed = ResourcePolicyRules.activate(
                            lease, ttl_seconds=command.ttl_seconds, **common,
                        )
                    elif command.action is LeaseAction.RENEW:
                        changed = lease.renew(ttl_seconds=command.ttl_seconds, **common)
                    elif command.action is LeaseAction.CONSUME:
                        changed = lease.consume(command.amount, **common)
                    else:
                        target = {
                            LeaseAction.RELEASE: LeaseState.RELEASED,
                            LeaseAction.REVOKE: LeaseState.REVOKED,
                            LeaseAction.EXPIRE: LeaseState.EXPIRED,
                        }[command.action]
                        changed = ResourcePolicyRules.terminal(lease, target, **common)
                except ResourceStaleUse:
                    result = self._record_stale_use(
                        tx, context=context, lease=lease, request_hash=request_hash,
                        occurred_at=now,
                    )
                else:
                    tx.save_lease(changed)
                    event_names = {
                        LeaseAction.ACTIVATE: "resource.lease_activated",
                        LeaseAction.RENEW: "resource.lease_renewed",
                        LeaseAction.CONSUME: "resource.lease_consumed",
                        LeaseAction.RELEASE: "resource.lease_released",
                        LeaseAction.REVOKE: "resource.lease_revoked",
                        LeaseAction.EXPIRE: "resource.lease_expired",
                    }
                    event = self._event(
                        tx, identity=changed.identity,
                        actor_id=context.principal.principal_id,
                        event_type=event_names[command.action],
                        occurred_at=now, version=changed.version,
                        activation_epoch=changed.activation_epoch,
                        fencing_token=changed.fencing_token,
                        attributes=(("lease_id", changed.lease_id),
                                    ("state", changed.state.value)),
                        correlation_id=context.identity.correlation_id,
                    )
                    result = self._finish(
                        tx, context=context, request_hash=request_hash,
                        result=self._lease_result(changed), events=(event,),
                    )
        self._audit(result, "resource_lease.change")
        return result

    def explain_quota(self, context: MutationContext, *, policy_id: str,
                      requested: ResourceVector) -> ResourceResult:
        if (type(context) is not MutationContext or type(policy_id) is not str
                or type(requested) is not ResourceVector):
            raise ResourceValidationError("quota explanation inputs have undeclared types")
        context.principal.require(context.identity, WRITE_CAPABILITY)
        request_hash = context.hash("resource_quota.explain", (
            policy_id, requested.cpu_slots, requested.memory_mb, requested.worker_slots,
        ))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "resource_quota.explain")
                return replay
            policy = tx.policy(deployment_id=context.identity.deployment_id,
                               owner_scope=context.identity.owner_scope)
            if type(policy) is not ResourcePolicy or policy.policy_id != policy_id:
                raise ResourceNotFound("policy")
            ResourcePolicyRules.compare_policy(
                policy, expected_version=context.expected_version,
                expected_activation_epoch=context.expected_activation_epoch,
                fencing_token=context.expected_fencing_token,
            )
            owner_usage = tx.owner_usage(policy_id=policy.policy_id,
                                         deployment_id=policy.identity.deployment_id,
                                         owner_scope=policy.identity.owner_scope)
            deployment_usage = tx.deployment_usage(policy_id=policy.policy_id,
                                                   deployment_id=policy.identity.deployment_id)
            decision = ResourcePolicyRules.quota(
                policy, owner_usage=owner_usage,
                deployment_usage=deployment_usage, requested=requested,
            )
            result = ResourceResult(
                ResultKind.QUOTA, context.identity.resource_id,
                policy.version, policy.activation_epoch, policy.fencing_token,
                "allowed" if decision.allowed else "denied",
                (("allowed", decision.allowed), ("reason", decision.reason),
                 ("policy_id", policy.policy_id)),
            )
            event = self._event(
                tx, identity=context.identity, actor_id=context.principal.principal_id,
                event_type="resource.quota_explained", occurred_at=now,
                version=policy.version, activation_epoch=policy.activation_epoch,
                fencing_token=policy.fencing_token,
                attributes=(("allowed", decision.allowed), ("reason", decision.reason)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=result, events=(event,))
        self._audit(result, "resource_quota.explain")
        return result

    def assert_lease_use(self, query: AssertLeaseUseQuery) -> LeaseUseResult:
        if type(query) is not AssertLeaseUseQuery:
            raise ResourceValidationError("query must be an exact AssertLeaseUseQuery")
        context = query.context
        context.principal.require(context.identity, READ_CAPABILITY)
        request_hash = context.hash("resource_lease.assert_use", (
            query.lease_id,
            query.amount.cpu_slots if query.amount else 0,
            query.amount.memory_mb if query.amount else 0,
            query.amount.worker_slots if query.amount else 0,
        ))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "resource_lease.assert_use")
                return LeaseUseResult(denial=replay)
            lease = tx.lease(lease_id=query.lease_id,
                             deployment_id=context.identity.deployment_id,
                             owner_scope=context.identity.owner_scope)
            if type(lease) is not ResourceLease:
                raise ResourceNotFound("lease")
            if (not self._same_resource(lease.identity, context.identity)
                    or lease.lease_id != query.lease_id):
                raise ResourcePermissionDenied()
            if not self._lease_stamps_match(lease, context):
                denial = self._record_stale_use(
                    tx, context=context, lease=lease, request_hash=request_hash,
                    occurred_at=now,
                )
                result = LeaseUseResult(denial=denial)
            else:
                try:
                    lease.assert_usable(
                        expected_version=query.expected_version,
                        expected_activation_epoch=query.expected_activation_epoch,
                        fencing_token=query.fencing_token,
                        now=now,
                        amount=query.amount,
                    )
                except ResourceStaleUse:
                    denial = self._record_stale_use(
                        tx, context=context, lease=lease, request_hash=request_hash,
                        occurred_at=now,
                    )
                    result = LeaseUseResult(denial=denial)
                else:
                    assert lease.expires_at is not None
                    result = LeaseUseResult(LeaseUseAuthorization(
                        lease.lease_id, lease.grant_id, lease.identity.owner_scope,
                        lease.version, lease.activation_epoch, lease.fencing_token,
                        lease.expires_at,
                    ))
        if result.denial is not None:
            self._audit(result.denial, "resource_lease.assert_use")
        return result

    def get_policy(self, query: QueryContext) -> ResourceResult:
        self._authorize_query(query)
        with self._uow as tx:
            policy = tx.policy(deployment_id=query.deployment_id, owner_scope=query.owner_scope)
            if type(policy) is not ResourcePolicy or policy.policy_id != query.resource_id:
                raise ResourceNotFound("policy")
            return self._policy_result(policy)

    def get_grant(self, query: QueryContext) -> ResourceResult:
        self._authorize_query(query)
        with self._uow as tx:
            grant = tx.grant(grant_id=query.resource_id, deployment_id=query.deployment_id,
                             owner_scope=query.owner_scope)
            if type(grant) is not ResourceGrant:
                raise ResourceNotFound("grant")
            return self._grant_result(grant)

    def get_lease(self, query: QueryContext) -> ResourceResult:
        self._authorize_query(query)
        with self._uow as tx:
            lease = tx.lease(lease_id=query.resource_id, deployment_id=query.deployment_id,
                             owner_scope=query.owner_scope)
            if type(lease) is not ResourceLease:
                raise ResourceNotFound("lease")
            return self._lease_result(lease)

    def usage(self, query: QueryContext, *, policy_id: str) -> ResourceResult:
        self._authorize_query(query)
        with self._uow as tx:
            policy = tx.policy(deployment_id=query.deployment_id, owner_scope=query.owner_scope)
            if type(policy) is not ResourcePolicy or policy.policy_id != policy_id:
                raise ResourceNotFound("policy")
            usage = tx.owner_usage(policy_id=policy_id, deployment_id=query.deployment_id,
                                   owner_scope=query.owner_scope)
            if type(usage) is not ResourceUsage:
                raise ResourceValidationError("usage port returned an undeclared type")
            total = usage.total
            return ResourceResult(
                ResultKind.QUOTA, query.resource_id, policy.version,
                policy.activation_epoch, policy.fencing_token, "observed",
                (("cpu_slots", total.cpu_slots), ("memory_mb", total.memory_mb),
                 ("worker_slots", total.worker_slots), ("policy_id", policy.policy_id)),
            )

    @staticmethod
    def _authorize_query(query: QueryContext) -> None:
        if type(query) is not QueryContext:
            raise ResourceValidationError("query must be an exact QueryContext")
        identity = ResourceIdentity(query.deployment_id, query.owner_scope,
                                    "resource-query", query.resource_id)
        query.principal.require(identity, READ_CAPABILITY)

    def recover_expired(self, context: MutationContext, *, limit: int) -> ResourceResult:
        """Bounded recovery; no accepted lease remains silently active after expiry."""
        if type(context) is not MutationContext or type(limit) is not int or not 1 <= limit <= 200:
            raise ResourceValidationError("recovery inputs are invalid or unbounded")
        context.principal.require(context.identity, ADMIN_CAPABILITY)
        request_hash = context.hash("resource_lease.recover_expired", (limit,))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "resource_lease.recover_expired")
                return replay
            due = tx.due_active_leases(deployment_id=context.identity.deployment_id,
                                       now=now, limit=limit)
            if type(due) is not tuple or any(type(item) is not ResourceLease for item in due):
                raise ResourceValidationError("recovery port returned undeclared lease values")
            events: list[ResourceEvent] = []
            for lease in due:
                if not context.principal.owner_scope.contains(lease.identity.owner_scope):
                    raise ResourcePermissionDenied()
                expired = lease.transition(
                    LeaseState.EXPIRED,
                    expected_version=lease.version,
                    expected_activation_epoch=lease.activation_epoch,
                    fencing_token=lease.fencing_token,
                    now=now,
                )
                tx.save_lease(expired)
                events.append(self._event(
                    tx, identity=expired.identity, actor_id=context.principal.principal_id,
                    event_type="resource.lease_expired", occurred_at=now,
                    version=expired.version, activation_epoch=expired.activation_epoch,
                    fencing_token=expired.fencing_token,
                    attributes=(("lease_id", expired.lease_id), ("reason", "deadline")),
                    correlation_id=context.identity.correlation_id,
                ))
            result = ResourceResult(
                ResultKind.LEASE, context.identity.resource_id,
                context.expected_version + 1, context.expected_activation_epoch,
                context.expected_fencing_token + 1, "recovered",
                (("expired_count", len(due)), ("bounded_limit", limit)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=result, events=tuple(events))
        self._audit(result, "resource_lease.recover_expired")
        return result
