"""CMP-02 orchestration for atomic operations, continuation and SSE replay."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from src.domain.operations import (
    EffectOutcome, EvidenceKind, EventScope, ForkBranch, IdempotencyConflict,
    InterruptKind, OperationAggregate, OperationAtomicCommit, OperationCommitResult,
    OperationEvent, OperationEventDraft, OperationGuard, OperationIdempotencyDecision,
    OperationPrincipal, OperationReadPrecondition, OperationReceipt, OperationSnapshot,
    OperationState, ProducerKind, ProviderContractError, RawEventFact, ReceiptConflict,
    SseFrame, SsePage, StateConflict, TERMINAL_STATES, TrustedProducerAttestation,
    ValidationError, canonical_hash, exact_hash, exact_int, exact_string, exact_time,
)

from .ports import ClockPort, OperationUnitOfWorkPort, TrustedOriginPort


READ_PERMISSION = "operations.read"
WRITE_PERMISSION = "operations.write"
CONTRACT_VERSION = "1.0"


class OperationEventStreamService:
    def __init__(self, *, uow: OperationUnitOfWorkPort,
                 trusted_origin: TrustedOriginPort, clock: ClockPort) -> None:
        if uow is None or trusted_origin is None or clock is None:
            raise ValidationError("operation dependencies are required")
        self._uow = uow
        self._trusted_origin = trusted_origin
        self._clock = clock

    def accept(self, *, principal: OperationPrincipal, operation_id: str,
               request_id: str, idempotency_key: str, operation_kind: str,
               producer_kind: ProducerKind, producer_id: str, action: str,
               domain_id: str, correlation_id: str,
               request_fingerprint: str) -> OperationSnapshot:
        principal.require(deployment_id=principal.deployment_id,
                          owner_scope=principal.owner_scope,
                          permission=WRITE_PERMISSION, domain_id=domain_id)
        for name, value, maximum in (("operation_id", operation_id, 200),
                                     ("request_id", request_id, 128),
                                     ("idempotency_key", idempotency_key, 200),
                                     ("operation_kind", operation_kind, 80),
                                     ("producer_id", producer_id, 200),
                                     ("action", action, 200),
                                     ("domain_id", domain_id, 80),
                                     ("correlation_id", correlation_id, 200)):
            exact_string(value, name, maximum)
        if len(idempotency_key) < 8 or type(producer_kind) is not ProducerKind:
            raise ValidationError("operation acceptance identity is invalid")
        exact_hash(request_fingerprint, "request_fingerprint")
        request_hash = self._request_hash("accept", principal, {
            "operation_id": operation_id, "request_id": request_id,
            "operation_kind": operation_kind, "producer_kind": producer_kind.value,
            "producer_id": producer_id, "action": action, "domain_id": domain_id,
            "correlation_id": correlation_id, "request_fingerprint": request_fingerprint})
        replay = self._replay(principal, idempotency_key, "accept", request_hash)
        if replay is not None:
            return replay
        now = self._clock.now()
        operation = OperationAggregate(
            operation_id, request_id, idempotency_key, operation_kind,
            producer_kind, producer_id, action, principal.deployment_id,
            principal.owner_scope, domain_id, correlation_id, request_hash,
            operation_id, None, None, OperationState.ACCEPTED, 0, 1,
            0, 0, 0, 0, 0, 0, None, None, None, 0, None, now, now)
        event = self._event(operation, expected_sequence=0,
                            event_type="operation.accepted", principal=principal,
                            payload=(("operation_kind", operation_kind),
                                     ("producer_kind", producer_kind.value)))
        return self._commit(principal=principal, command_name="accept",
                            request_hash=request_hash, idempotency_key=idempotency_key,
                            expected=(None,), replacements=(operation,), events=(event,))

    def claim(self, *, principal: OperationPrincipal, operation_id: str,
              idempotency_key: str, expected: OperationGuard, holder: str,
              expires_at: datetime, activation_epoch: int, lease_epoch: int,
              fencing_token: int) -> OperationSnapshot:
        operation = self._required(principal, operation_id, WRITE_PERMISSION)
        request_hash = self._request_hash("claim", principal, {
            "operation_id": operation_id, "expected": self._guard_values(expected),
            "holder": holder, "expires_at": exact_time(expires_at, "expires_at"),
            "activation_epoch": activation_epoch, "lease_epoch": lease_epoch,
            "fencing_token": fencing_token})
        replay = self._replay(principal, idempotency_key, "claim", request_hash)
        if replay is not None:
            return replay
        claimed = operation.claim(expected, holder=holder, expires_at=expires_at,
                                  activation_epoch=activation_epoch,
                                  lease_epoch=lease_epoch, fencing_token=fencing_token,
                                  now=self._clock.now())
        event = self._event(claimed, expected_sequence=operation.event_sequence,
                            event_type="operation.running", principal=principal,
                            payload=(("attempt", str(claimed.attempt)),
                                     ("activation_epoch", str(claimed.activation_epoch)),
                                     ("lease_epoch", str(claimed.lease_epoch)),
                                     ("fencing_token", str(claimed.fencing_token))))
        return self._commit(principal=principal, command_name="claim",
                            request_hash=request_hash, idempotency_key=idempotency_key,
                            expected=(operation,), replacements=(claimed,), events=(event,))

    def checkpoint(self, *, principal: OperationPrincipal, operation_id: str,
                   idempotency_key: str, expected: OperationGuard,
                   checkpoint_hash: str, partial: bool = False) -> OperationSnapshot:
        operation = self._required(principal, operation_id, WRITE_PERMISSION)
        exact_hash(checkpoint_hash, "checkpoint_hash")
        if type(partial) is not bool:
            raise ValidationError("partial must be boolean")
        request_hash = self._request_hash("checkpoint", principal, {
            "operation_id": operation_id, "expected": self._guard_values(expected),
            "checkpoint_hash": checkpoint_hash, "partial": partial})
        replay = self._replay(principal, idempotency_key, "checkpoint", request_hash)
        if replay is not None:
            return replay
        target = OperationState.PARTIAL if partial else OperationState.WAITING
        replacement = operation.advance(expected, target, now=self._clock.now(),
                                        checkpoint_hash=checkpoint_hash)
        event_type = "operation.partial" if partial else "operation.waiting"
        event = self._event(replacement, expected_sequence=operation.event_sequence,
                            event_type=event_type, principal=principal,
                            payload=(("checkpoint_hash", checkpoint_hash),))
        return self._commit(principal=principal, command_name="checkpoint",
                            request_hash=request_hash, idempotency_key=idempotency_key,
                            expected=(operation,), replacements=(replacement,), events=(event,))

    def continue_operation(self, *, principal: OperationPrincipal, operation_id: str,
                           idempotency_key: str, expected: OperationGuard,
                           holder: str, expires_at: datetime, activation_epoch: int,
                           lease_epoch: int, fencing_token: int) -> OperationSnapshot:
        operation = self._required(principal, operation_id, WRITE_PERMISSION)
        request_hash = self._request_hash("continue", principal, {
            "operation_id": operation_id, "expected": self._guard_values(expected),
            "holder": holder, "expires_at": exact_time(expires_at, "expires_at"),
            "activation_epoch": activation_epoch, "lease_epoch": lease_epoch,
            "fencing_token": fencing_token})
        replay = self._replay(principal, idempotency_key, "continue", request_hash)
        if replay is not None:
            return replay
        replacement = operation.resume(expected, holder=holder, expires_at=expires_at,
                                       activation_epoch=activation_epoch,
                                       lease_epoch=lease_epoch, fencing_token=fencing_token,
                                       now=self._clock.now())
        event = self._event(replacement, expected_sequence=operation.event_sequence,
                            event_type="operation.continued", principal=principal,
                            payload=(("attempt", str(replacement.attempt)),
                                     ("checkpoint_hash", replacement.checkpoint_hash or "")))
        return self._commit(principal=principal, command_name="continue",
                            request_hash=request_hash, idempotency_key=idempotency_key,
                            expected=(operation,), replacements=(replacement,), events=(event,))

    def interrupt(self, *, principal: OperationPrincipal, operation_id: str,
                  idempotency_key: str, expected: OperationGuard,
                  kind: InterruptKind, message_hash: str,
                  checkpoint_hash: str | None = None) -> OperationSnapshot:
        operation = self._required(principal, operation_id, WRITE_PERMISSION)
        if type(kind) is not InterruptKind or kind is InterruptKind.CONTINUE:
            raise ValidationError("continue requires the fenced continuation command")
        exact_hash(message_hash, "message_hash")
        if checkpoint_hash is not None:
            exact_hash(checkpoint_hash, "checkpoint_hash")
        request_hash = self._request_hash("interrupt", principal, {
            "operation_id": operation_id, "expected": self._guard_values(expected),
            "kind": kind.value, "message_hash": message_hash,
            "checkpoint_hash": checkpoint_hash})
        replay = self._replay(principal, idempotency_key, "interrupt", request_hash)
        if replay is not None:
            return replay
        now = self._clock.now()
        receipt: OperationReceipt | None = None
        if kind in (InterruptKind.SUPPLEMENT, InterruptKind.CHANGE_GOAL):
            replacement = operation.touch(expected, now=now,
                                          checkpoint_hash=checkpoint_hash, interrupt=True)
        elif kind is InterruptKind.STOP:
            if checkpoint_hash is None:
                raise ValidationError("stop requires a durable checkpoint hash")
            replacement = operation.advance(expected, OperationState.WAITING,
                                            now=now, checkpoint_hash=checkpoint_hash)
            replacement = replace(replacement, interrupt_revision=operation.interrupt_revision + 1)
        else:
            receipt = self._local_receipt(operation, EvidenceKind.CONTROL,
                                          EffectOutcome.APPLIED, "interrupt.abort", now)
            replacement = operation.advance(expected, OperationState.CANCELED,
                                            now=now, receipt=receipt,
                                            checkpoint_hash=checkpoint_hash)
            replacement = replace(replacement, interrupt_revision=operation.interrupt_revision + 1)
        event = self._event(replacement, expected_sequence=operation.event_sequence,
                            event_type=f"operation.interrupt.{kind.value}", principal=principal,
                            payload=(("message_hash", message_hash),
                                     ("checkpoint_hash", checkpoint_hash or "")))
        return self._commit(principal=principal, command_name="interrupt",
                            request_hash=request_hash, idempotency_key=idempotency_key,
                            expected=(operation,), replacements=(replacement,), events=(event,),
                            receipt=receipt)

    def converge(self, *, principal: OperationPrincipal, operation_id: str,
                 idempotency_key: str, expected: OperationGuard,
                 receipt: OperationReceipt,
                 applied_state: OperationState = OperationState.COMPLETED) -> OperationSnapshot:
        operation = self._required(principal, operation_id, WRITE_PERMISSION)
        if type(receipt) is not OperationReceipt or receipt.evidence_kind is not EvidenceKind.PROVIDER:
            raise ReceiptConflict("terminal convergence requires a closed provider receipt")
        if not receipt.matches(operation):
            raise ReceiptConflict("model/helper/tool receipt changed exact durable effect identity")
        if applied_state not in (OperationState.COMPLETED, OperationState.FAILED, OperationState.CANCELED):
            raise ValidationError("applied terminal state is invalid")
        request_hash = self._request_hash("converge", principal, {
            "operation_id": operation_id, "expected": self._guard_values(expected),
            "receipt_hash": receipt.fingerprint, "applied_state": applied_state.value})
        replay = self._replay(principal, idempotency_key, "converge", request_hash)
        if replay is not None:
            return replay
        target = (OperationState.UNKNOWN if receipt.outcome is EffectOutcome.UNKNOWN
                  else OperationState.FAILED
                  if receipt.outcome is EffectOutcome.CONFIRMED_NOT_APPLIED
                  else applied_state)
        replacement = operation.advance(expected, target, now=self._clock.now(), receipt=receipt)
        event = self._event(replacement, expected_sequence=operation.event_sequence,
                            event_type=f"operation.{target.value}", principal=principal,
                            payload=(("receipt_hash", receipt.fingerprint),
                                     ("outcome", receipt.outcome.value),
                                     ("semantic_terminal", str(target is not OperationState.UNKNOWN).lower())))
        return self._commit(principal=principal, command_name="converge",
                            request_hash=request_hash, idempotency_key=idempotency_key,
                            expected=(operation,), replacements=(replacement,), events=(event,),
                            receipt=receipt)

    def reconcile_unknown(self, *, principal: OperationPrincipal, operation_id: str,
                          idempotency_key: str, expected: OperationGuard,
                          receipt: OperationReceipt,
                          applied_state: OperationState = OperationState.COMPLETED) -> OperationSnapshot:
        operation = self._required(principal, operation_id, WRITE_PERMISSION)
        if type(receipt) is not OperationReceipt or receipt.evidence_kind is not EvidenceKind.PROVIDER:
            raise ReceiptConflict("reconciliation requires a closed provider receipt")
        if applied_state not in (OperationState.COMPLETED, OperationState.FAILED, OperationState.CANCELED):
            raise ValidationError("reconciliation applied state is invalid")
        request_hash = self._request_hash("reconcile_unknown", principal, {
            "operation_id": operation_id, "expected": self._guard_values(expected),
            "receipt_hash": receipt.fingerprint, "applied_state": applied_state.value})
        replay = self._replay(principal, idempotency_key, "reconcile_unknown", request_hash)
        if replay is not None:
            return replay
        if operation.state is not OperationState.UNKNOWN:
            raise StateConflict("only UNKNOWN work may be reconciled")
        if not receipt.matches(operation):
            raise ReceiptConflict("reconciliation receipt changed exact model/helper/tool attempt")
        target = (OperationState.UNKNOWN if receipt.outcome is EffectOutcome.UNKNOWN
                  else OperationState.FAILED
                  if receipt.outcome is EffectOutcome.CONFIRMED_NOT_APPLIED
                  else applied_state)
        replacement = operation.advance(expected, target, now=self._clock.now(), receipt=receipt)
        event = self._event(replacement, expected_sequence=operation.event_sequence,
                            event_type="operation.reconciled", principal=principal,
                            payload=(("resolved_state", target.value),
                                     ("receipt_hash", receipt.fingerprint),
                                     ("semantic_terminal", str(target is not OperationState.UNKNOWN).lower())))
        return self._commit(principal=principal, command_name="reconcile_unknown",
                            request_hash=request_hash, idempotency_key=idempotency_key,
                            expected=(operation,), replacements=(replacement,), events=(event,),
                            receipt=receipt)

    def recover_restart(self, *, principal: OperationPrincipal, operation_id: str,
                        idempotency_key: str, expected: OperationGuard,
                        recovery_reason_hash: str) -> OperationSnapshot:
        operation = self._required(principal, operation_id, WRITE_PERMISSION)
        exact_hash(recovery_reason_hash, "recovery_reason_hash")
        request_hash = self._request_hash("recover_restart", principal, {
            "operation_id": operation_id, "expected": self._guard_values(expected),
            "recovery_reason_hash": recovery_reason_hash})
        replay = self._replay(principal, idempotency_key, "recover_restart", request_hash)
        if replay is not None:
            return replay
        if operation.state in TERMINAL_STATES:
            return OperationSnapshot.from_operations(operation, (operation,))
        now = self._clock.now()
        receipt: OperationReceipt | None = None
        if operation.state is OperationState.ACCEPTED:
            replacement = operation.touch(expected, now=now)
            event_type = "operation.restart_ready"
        else:
            receipt = self._local_receipt(operation, EvidenceKind.RESTART_RECOVERY,
                                          EffectOutcome.UNKNOWN, recovery_reason_hash, now)
            replacement = operation.advance(expected, OperationState.UNKNOWN,
                                            now=now, receipt=receipt)
            event_type = "operation.restart_unknown"
        event = self._event(replacement, expected_sequence=operation.event_sequence,
                            event_type=event_type, principal=principal,
                            payload=(("reason_hash", recovery_reason_hash),
                                     ("semantic_terminal", "false")))
        return self._commit(principal=principal, command_name="recover_restart",
                            request_hash=request_hash, idempotency_key=idempotency_key,
                            expected=(operation,), replacements=(replacement,), events=(event,),
                            receipt=receipt)

    def fork(self, *, principal: OperationPrincipal, parent_operation_id: str,
             idempotency_key: str, expected: OperationGuard,
             branches: tuple[ForkBranch, ...]) -> OperationSnapshot:
        parent = self._required(principal, parent_operation_id, WRITE_PERMISSION)
        if (type(branches) is not tuple or not branches or len(branches) > 32
                or any(type(item) is not ForkBranch for item in branches)):
            raise ValidationError("fork branches must be a nonempty bounded closed tuple")
        if len({item.operation_id for item in branches}) != len(branches):
            raise ValidationError("fork operation ids are duplicated")
        if len({item.idempotency_key for item in branches}) != len(branches):
            raise ValidationError("fork branch idempotency identities are duplicated")
        request_hash = self._request_hash("fork", principal, {
            "parent_operation_id": parent_operation_id,
            "expected": self._guard_values(expected),
            "branches": tuple((item.operation_id, item.request_id, item.branch_id,
                               item.operation_kind, item.producer_kind.value,
                               item.producer_id, item.action, item.request_hash)
                              for item in branches)})
        replay = self._replay(principal, idempotency_key, "fork", request_hash)
        if replay is not None:
            return replay
        now = self._clock.now()
        updated_parent = parent.touch(expected, now=now)
        children = tuple(OperationAggregate(
            item.operation_id, item.request_id, item.idempotency_key,
            item.operation_kind, item.producer_kind, item.producer_id, item.action,
            parent.deployment_id, parent.owner_scope, parent.domain_id,
            parent.correlation_id, item.request_hash, parent.root_operation_id,
            parent.operation_id, item.branch_id, OperationState.ACCEPTED,
            0, 1, 0, 0, 0, 0, 0, 0, None, None, None, 0, None, now, now)
            for item in branches)
        parent_event = self._event(updated_parent, expected_sequence=parent.event_sequence,
                                   event_type="operation.forked", principal=principal,
                                   payload=(("child_count", str(len(children))),
                                            ("child_ids_hash", canonical_hash(tuple(item.operation_id for item in children)))))
        child_events = tuple(self._event(child, expected_sequence=0,
                                         event_type="operation.branch_accepted", principal=principal,
                                         causation_id=parent_event.event_type,
                                         payload=(("parent_operation_id", parent.operation_id),
                                                  ("branch_id", child.branch_id or "")))
                             for child in children)
        return self._commit(principal=principal, command_name="fork",
                            request_hash=request_hash, idempotency_key=idempotency_key,
                            expected=(parent,) + tuple(None for _ in children),
                            replacements=(updated_parent,) + children,
                            events=(parent_event,) + child_events)

    def merge(self, *, principal: OperationPrincipal, parent_operation_id: str,
              idempotency_key: str, expected: OperationGuard,
              child_operation_ids: tuple[str, ...], resolution_hash: str) -> OperationSnapshot:
        parent = self._required(principal, parent_operation_id, WRITE_PERMISSION)
        if (type(child_operation_ids) is not tuple or not child_operation_ids
                or len(child_operation_ids) > 32
                or len(set(child_operation_ids)) != len(child_operation_ids)):
            raise ValidationError("merge child ids must be nonempty, unique and bounded")
        exact_hash(resolution_hash, "resolution_hash")
        children = tuple(self._required(principal, child_id, READ_PERMISSION)
                         for child_id in child_operation_ids)
        if any(child.parent_operation_id != parent.operation_id
               or child.root_operation_id != parent.root_operation_id
               or child.deployment_id != parent.deployment_id
               or child.owner_scope != parent.owner_scope
               or child.domain_id != parent.domain_id
               or child.state not in (OperationState.COMPLETED, OperationState.PARTIAL,
                                      OperationState.FAILED, OperationState.CANCELED)
               for child in children):
            raise StateConflict("merge children are not exact settled branches of this parent")
        request_hash = self._request_hash("merge", principal, {
            "parent_operation_id": parent_operation_id,
            "expected": self._guard_values(expected),
            "children": tuple((item.operation_id, self._guard_values(item.guard), item.state.value)
                              for item in children),
            "resolution_hash": resolution_hash})
        replay = self._replay(principal, idempotency_key, "merge", request_hash)
        if replay is not None:
            return replay
        replacement = parent.touch(expected, now=self._clock.now(),
                                   checkpoint_hash=resolution_hash)
        event = self._event(replacement, expected_sequence=parent.event_sequence,
                            event_type="operation.merged", principal=principal,
                            payload=(("child_ids_hash", canonical_hash(child_operation_ids)),
                                     ("resolution_hash", resolution_hash)))
        preconditions = tuple(OperationReadPrecondition(item.operation_id, item.guard, item.state)
                              for item in children)
        return self._commit(principal=principal, command_name="merge",
                            request_hash=request_hash, idempotency_key=idempotency_key,
                            expected=(parent,), replacements=(replacement,), events=(event,),
                            read_preconditions=preconditions)

    def snapshot(self, *, principal: OperationPrincipal,
                 operation_id: str) -> OperationSnapshot:
        operation = self._required(principal, operation_id, READ_PERMISSION)
        return OperationSnapshot.from_operations(operation, (operation,))

    def trace(self, *, principal: OperationPrincipal, operation_id: str,
              after_event_id: int = 0, limit: int = 50) -> tuple[OperationEvent, ...]:
        operation = self._required(principal, operation_id, READ_PERMISSION)
        exact_int(after_event_id, "after_event_id")
        exact_int(limit, "limit", 1, 200)
        events = self._uow.events(principal=principal,
                                  stream_id=self._stream_id(operation.operation_id),
                                  after_event_id=after_event_id, limit=limit)
        self._validate_event_page(operation, events, after_event_id)
        return events

    def sse(self, *, principal: OperationPrincipal, operation_id: str,
            last_event_id: int = 0, limit: int = 50) -> SsePage:
        operation = self._required(principal, operation_id, READ_PERMISSION)
        events = self.trace(principal=principal, operation_id=operation_id,
                            after_event_id=last_event_id, limit=limit)
        frames = tuple(SseFrame(item.event_id, item.draft.event_type, CONTRACT_VERSION,
                                item.draft.stream_id, item.draft.stream_seq,
                                item.draft.payload) for item in events)
        cursor = frames[-1].event_id if frames else last_event_id
        semantic_terminal = operation.state in (OperationState.COMPLETED,
                                                 OperationState.FAILED,
                                                 OperationState.CANCELED)
        terminal_in_page = semantic_terminal and any(
            dict(frame.payload).get("semantic_terminal") == "true" for frame in frames)
        return SsePage(frames, cursor, terminal_in_page)

    def tool_attempts(self, *, principal: OperationPrincipal, operation_id: str,
                      after_event_id: int = 0, limit: int = 50) -> tuple[OperationEvent, ...]:
        operation = self._required(principal, operation_id, READ_PERMISSION)
        if operation.producer_kind is not ProducerKind.TOOL:
            return ()
        return self.trace(principal=principal, operation_id=operation_id,
                          after_event_id=after_event_id, limit=limit)

    def _required(self, principal: OperationPrincipal, operation_id: str,
                  permission: str) -> OperationAggregate:
        exact_string(operation_id, "operation_id")
        operation = self._uow.operation(operation_id)
        if operation is None:
            raise ValidationError("operation does not exist")
        principal.require(deployment_id=operation.deployment_id,
                          owner_scope=operation.owner_scope,
                          permission=permission, domain_id=operation.domain_id)
        return operation

    def _replay(self, principal: OperationPrincipal, idempotency_key: str,
                command_name: str, request_hash: str) -> OperationSnapshot | None:
        exact_string(idempotency_key, "idempotency_key")
        if len(idempotency_key) < 8:
            raise ValidationError("idempotency key is too short")
        decision = self._uow.idempotency(principal, idempotency_key)
        if decision is None:
            return None
        if decision.command_name != command_name or decision.request_hash != request_hash:
            raise IdempotencyConflict("idempotency key was bound to another exact request")
        return decision.response

    def _commit(self, *, principal: OperationPrincipal, command_name: str,
                request_hash: str, idempotency_key: str,
                expected: tuple[OperationAggregate | None, ...],
                replacements: tuple[OperationAggregate, ...],
                events: tuple[OperationEventDraft, ...],
                read_preconditions: tuple[OperationReadPrecondition, ...] = (),
                receipt: OperationReceipt | None = None) -> OperationSnapshot:
        snapshot = OperationSnapshot.from_operations(replacements[0], replacements)
        decision = OperationIdempotencyDecision(
            principal.principal_id, principal.deployment_id, principal.owner_scope,
            replacements[0].domain_id, idempotency_key, command_name,
            request_hash, snapshot)
        facts = tuple(fact for event, replacement in zip(events, replacements)
                      for fact in self._raw_facts(event, replacement,
                                                  replacement.terminal_receipt
                                                  if replacement.terminal_receipt is not None else receipt))
        # Fork creates one event per replacement. Other commands are one-to-one.
        value = OperationAtomicCommit(
            expected, replacements, read_preconditions, decision,
            events[0].event_type,
            (("command", command_name), ("operation_id", replacements[0].operation_id),
             ("request_hash", request_hash), ("state", replacements[0].state.value)),
            events, facts)
        result = self._uow.commit(value)
        if (type(result) is not OperationCommitResult or result.response != snapshot
                or tuple(item.draft for item in result.events) != events):
            raise ProviderContractError("operation UoW returned a result outside the atomic command")
        return result.response

    def _raw_facts(self, event: OperationEventDraft, operation: OperationAggregate,
                   receipt: OperationReceipt | None) -> tuple[RawEventFact, ...]:
        attestation = self._trusted_origin.attest(event=event, receipt=receipt)
        if type(attestation) is not TrustedProducerAttestation:
            raise ProviderContractError("trusted origin port returned an open attestation")
        receipt_hash = receipt.fingerprint if receipt is not None else None
        scopes = [(EventScope.OPERATION, f"operation:{operation.operation_id}", None),
                  (EventScope.DOMAIN,
                   f"domain:{operation.domain_id}:operation-events", None)]
        if operation.producer_kind is ProducerKind.TOOL:
            scopes.append((EventScope.TOOL,
                           f"tool:{operation.producer_id}:{operation.operation_id}",
                           operation.producer_id))
        facts = []
        for scope, source_id, tool_id in scopes:
            material = {"event_scope": scope.value, "source_id": source_id,
                "source_version": event.stream_seq, "watermark": event.stream_seq,
                "deployment_id": operation.deployment_id,
                "owner_scope": operation.owner_scope.value,
                "domain_id": operation.domain_id, "operation_id": operation.operation_id,
                "tool_id": tool_id, "event_type": event.event_type,
                "correlation_id": operation.correlation_id,
                "event_sequence": event.stream_seq, "retention_state": "retained",
                "producer_assertion_hash": attestation.assertion_hash,
                "receipt_hash": receipt_hash}
            facts.append(RawEventFact(
                scope, source_id, event.stream_seq, event.stream_seq,
                operation.deployment_id, operation.owner_scope, operation.domain_id,
                operation.operation_id, tool_id, event.event_type,
                operation.correlation_id, event.stream_seq, "retained",
                attestation, receipt_hash, canonical_hash(material)))
        return tuple(facts)

    def _event(self, operation: OperationAggregate, *, expected_sequence: int,
               event_type: str, principal: OperationPrincipal,
               payload: tuple[tuple[str, str], ...],
               causation_id: str | None = None) -> OperationEventDraft:
        return OperationEventDraft(
            self._stream_id(operation.operation_id), expected_sequence,
            operation.event_sequence, event_type, 1, operation.correlation_id,
            causation_id, principal.principal_id, operation.deployment_id,
            operation.owner_scope, operation.domain_id, operation.operation_id,
            self._clock.now(), payload)

    def _local_receipt(self, operation: OperationAggregate, evidence_kind: EvidenceKind,
                       outcome: EffectOutcome, reason: str,
                       now: datetime) -> OperationReceipt:
        reason_hash = reason if len(reason) == 64 else canonical_hash(reason)
        try:
            exact_hash(reason_hash, "reason_hash")
        except ValidationError:
            reason_hash = canonical_hash(reason)
        return OperationReceipt(
            f"{evidence_kind.value}-{operation.operation_id}-{operation.version}",
            evidence_kind, operation.producer_kind, operation.producer_id,
            operation.action, operation.deployment_id, operation.owner_scope,
            operation.domain_id, operation.operation_id, operation.request_id,
            operation.correlation_id, operation.request_hash, operation.attempt,
            operation.effect_version, operation.effect_event_sequence,
            operation.activation_epoch, operation.lease_epoch,
            operation.fencing_token, operation.lease_holder, outcome,
            reason_hash, now)

    @staticmethod
    def _request_hash(command_name: str, principal: OperationPrincipal,
                      material: object) -> str:
        return canonical_hash({"contract_version": CONTRACT_VERSION,
            "command": command_name, "principal_id": principal.principal_id,
            "deployment_id": principal.deployment_id,
            "owner_scope": principal.owner_scope.value, "material": material})

    @staticmethod
    def _guard_values(guard: OperationGuard) -> tuple[int, int, int, int]:
        if type(guard) is not OperationGuard:
            raise ValidationError("operation guard is invalid")
        return guard.version, guard.activation_epoch, guard.lease_epoch, guard.fencing_token

    @staticmethod
    def _stream_id(operation_id: str) -> str:
        return f"operation:{exact_string(operation_id, 'operation_id')}"

    @staticmethod
    def _validate_event_page(operation: OperationAggregate,
                             events: tuple[OperationEvent, ...],
                             after_event_id: int) -> None:
        if type(events) is not tuple or len(events) > 200:
            raise ProviderContractError("event query returned an open or oversized page")
        previous_id = after_event_id
        previous_seq: int | None = None
        for event in events:
            if (type(event) is not OperationEvent or event.event_id <= previous_id
                    or event.draft.stream_id != f"operation:{operation.operation_id}"
                    or event.draft.deployment_id != operation.deployment_id
                    or event.draft.owner_scope != operation.owner_scope
                    or event.draft.domain_id != operation.domain_id
                    or event.draft.operation_id != operation.operation_id
                    or event.draft.correlation_id != operation.correlation_id):
                raise ProviderContractError("event page changed ordering or operation authority")
            if previous_seq is not None and event.draft.stream_seq != previous_seq + 1:
                raise ProviderContractError("event page contains a stream sequence gap")
            previous_id, previous_seq = event.event_id, event.draft.stream_seq
