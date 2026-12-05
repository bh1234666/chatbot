"""CMP-04 orchestration with durable intent, fencing, and fail-closed recovery."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from src.domain.tool_execution.errors import (
    IdempotencyConflict, PermissionDenied, ProviderContractError, StateConflict,
    ValidationError, VersionConflict,
)
from src.domain.tool_execution.model import (
    BuildIndexRequest, BuildIndexResponse, CitationRequest, CitationResponse,
    DomainQueryRequest, DomainQueryResponse, EffectOutcome, ExecutionState,
    OwnedProcessIdentity, OwnerScope, RawFactIdentity, RetrievalSourceFeedEvent,
    SourceKind, ToolAtomicCommit, ToolExecutionIntent, ToolIdempotencyBinding,
    ToolPrincipal, ToolReceipt, canonical_hash, exact_hash, exact_int, exact_string,
)
from .ports import (
    AuditPort, ClockPort, ResourceLeasePort, RetrievalSourceFeedPort,
    RetrievalToolPort, ToolAuthorizationPort, ToolEffectPort, OwnedProcessPort,
    ToolExecutionUnitOfWorkPort,
)


EXECUTE_PERMISSION = "tool.execute"
BUILD_PERMISSION = "retrieval.build_index"
QUERY_PERMISSION = "retrieval.domain_query"
CITATION_PERMISSION = "retrieval.explain_citation"


class ToolExecutionService:
    def __init__(self, *, uow: ToolExecutionUnitOfWorkPort,
                 authorization: ToolAuthorizationPort, leases: ResourceLeasePort,
                 effects: ToolEffectPort, retrieval: RetrievalToolPort,
                 source_feed: RetrievalSourceFeedPort, clock: ClockPort,
                 audit: AuditPort, processes: OwnedProcessPort) -> None:
        self._uow = uow
        self._authorization = authorization
        self._leases = leases
        self._effects = effects
        self._retrieval = retrieval
        self._source_feed = source_feed
        self._clock = clock
        self._audit = audit
        self._processes = processes

    def accept(self, *, principal: ToolPrincipal, operation_id: str, request_id: str,
               idempotency_key: str, tool_id: str, action: str, domain_id: str,
               payload_fingerprint: str, deadline_ms: int) -> ToolExecutionIntent:
        principal.require(deployment_id=principal.deployment_id, owner_scope=principal.owner_scope,
                          permission=EXECUTE_PERMISSION, domains=(domain_id,))
        self._authorization.authorize_tool(principal, tool_id, action, domain_id)
        exact_string(operation_id, "operation_id")
        exact_string(request_id, "request_id", 128)
        exact_string(idempotency_key, "idempotency_key")
        exact_string(tool_id, "tool_id")
        exact_string(action, "action")
        exact_hash(payload_fingerprint, "payload_fingerprint")
        exact_int(deadline_ms, "deadline_ms", 100, 3_600_000)
        request_hash = canonical_hash({
            "principal_id": principal.principal_id,
            "deployment_id": principal.deployment_id,
            "owner_scope": principal.owner_scope.value,
            "operation_id": operation_id,
            "request_id": request_id,
            "tool_id": tool_id,
            "action": action,
            "domain_id": domain_id,
            "payload_fingerprint": payload_fingerprint,
            "deadline_ms": deadline_ms,
        })
        replay = self._uow.intent_by_idempotency(principal, idempotency_key)
        if replay is not None:
            if replay.request_hash != request_hash:
                raise IdempotencyConflict("idempotency key was bound to another request")
            return replay
        now = self._clock.now()
        intent = ToolExecutionIntent(
            operation_id=operation_id, request_id=request_id,
            idempotency_key=idempotency_key, tool_id=tool_id, action=action,
            deployment_id=principal.deployment_id, owner_scope=principal.owner_scope,
            domain_id=domain_id, request_hash=request_hash,
            deadline_at=now + timedelta(milliseconds=deadline_ms),
        )
        binding = ToolIdempotencyBinding(
            principal.principal_id, principal.deployment_id, principal.owner_scope,
            idempotency_key, operation_id, request_hash, intent.version)
        self._commit(None, intent, "tool.execution.accepted",
                     idempotency=binding)
        return intent

    def run(self, *, principal: ToolPrincipal, operation_id: str,
            holder_id: str) -> ToolExecutionIntent:
        intent = self._required_intent(principal, operation_id)
        if intent.state not in (ExecutionState.ACCEPTED, ExecutionState.FAILED_CONFIRMED_NOT_APPLIED):
            return intent
        lease = self._leases.acquire(
            resource_id=intent.operation_id, holder_id=holder_id,
            prior_activation_epoch=intent.activation_epoch,
            prior_lease_epoch=intent.lease_epoch,
            prior_fencing_token=intent.fencing_token,
            deadline_at=intent.deadline_at,
        )
        leased = intent.claim(intent.guard, lease, self._clock.now())
        self._commit(intent, leased, "tool.execution.leased")
        prepared = self._processes.prepared_identity(leased)
        if prepared is not None:
            observed = self._processes.observe(prepared)
            if observed is None or not prepared.owns_exactly(observed):
                raise StateConflict("prepared owned process identity is absent or mismatched")
            bound = leased.bind_owned_process(leased.guard, prepared)
            self._commit(leased, bound, "tool.execution.process_bound")
            leased = bound
        running = leased.start(leased.guard, holder_id, self._clock.now())
        self._commit(leased, running, "tool.execution.running",
                     detail=(("attempt", str(running.attempt)),
                             ("fencing_token", str(running.fencing_token))))
        try:
            receipt = self._effects.invoke(running)
            self._validate_receipt(running, receipt)
        except Exception as exc:  # uncertainty is data; it must never trigger blind replay
            receipt = self._local_receipt(
                running, EffectOutcome.UNKNOWN, "EFFECT_EXCEPTION_UNKNOWN",
                canonical_hash([type(exc).__name__, running.request_hash,
                                running.attempt]))
        finished = running.finish(running.guard, holder_id, self._clock.now(), receipt)
        feed = self._raw_log_event(
            finished, event_type=f"tool.execution.{finished.state.value}",
            event_sequence=finished.version, retention_state="retained")
        self._commit(running, finished, f"tool.execution.{finished.state.value}",
                     raw_feed_outbox=feed)
        return finished

    def cancel(self, *, principal: ToolPrincipal, operation_id: str,
               holder_id: str | None = None) -> ToolExecutionIntent:
        intent = self._required_intent(principal, operation_id)
        requested = intent.request_cancel(intent.guard)
        if requested is intent:
            return intent
        if requested.state is ExecutionState.CANCELED:
            feed = self._raw_log_event(
                requested, event_type="tool.execution.canceled",
                event_sequence=requested.version, retention_state="retained")
            self._commit(intent, requested, "tool.execution.canceled",
                         raw_feed_outbox=feed)
            return requested
        self._commit(intent, requested, "tool.execution.cancel_requested")
        # Once an effect may have started, cancellation certainty comes only from a bound receipt.
        try:
            self._cleanup_owned_process(requested)
            receipt = self._effects.cancel(requested)
            self._validate_receipt(requested, receipt)
        except Exception as exc:
            receipt = self._local_receipt(
                requested, EffectOutcome.UNKNOWN, "CANCEL_UNKNOWN",
                canonical_hash(["cancel", type(exc).__name__, requested.request_hash]))
        if holder_id is None:
            holder_id = requested.lease_holder
        if holder_id is None:
            raise StateConflict("active cancellation requires the exact lease holder")
        finished = requested.finish(requested.guard, holder_id, self._clock.now(), receipt,
                                    canceled=True)
        feed = self._raw_log_event(
            finished, event_type=f"tool.execution.{finished.state.value}",
            event_sequence=finished.version, retention_state="retained")
        self._commit(requested, finished, f"tool.execution.{finished.state.value}",
                     raw_feed_outbox=feed)
        return finished

    def reconcile_unknown(self, *, principal: ToolPrincipal,
                          operation_id: str) -> ToolExecutionIntent:
        intent = self._required_intent(principal, operation_id)
        if intent.state is not ExecutionState.UNKNOWN:
            raise StateConflict("only UNKNOWN may be reconciled")
        receipt = self._effects.reconcile(intent)
        self._validate_receipt(intent, receipt)
        reconciled = intent.reconcile(intent.guard, receipt)
        feed = self._raw_log_event(
            reconciled, event_type="tool.execution.reconciled",
            event_sequence=reconciled.version, retention_state="retained")
        self._commit(intent, reconciled, "tool.execution.reconciled",
                     detail=(("outcome", receipt.outcome.value),),
                     raw_feed_outbox=feed)
        return reconciled

    def recover_expired(self, *, principal: ToolPrincipal,
                        intents: tuple[ToolExecutionIntent, ...], limit: int = 100) -> tuple[str, ...]:
        exact_int(limit, "limit", 1, 100)
        if type(intents) is not tuple or len(intents) > limit:
            raise ValidationError("recovery batch is outside bounds")
        now = self._clock.now()
        recovered: list[str] = []
        for supplied in intents:
            current = self._uow.intent(supplied.operation_id)
            if current != supplied or current.lease_expires_at is None or current.lease_expires_at > now:
                continue
            self._require_scope(principal, current)
            if current.state not in (ExecutionState.LEASED, ExecutionState.RUNNING, ExecutionState.CHECKPOINTED):
                continue
            outcome = (EffectOutcome.CONFIRMED_NOT_APPLIED
                       if current.state is ExecutionState.LEASED
                       and current.owned_process is None else EffectOutcome.UNKNOWN)
            if current.owned_process is not None:
                self._cleanup_owned_process(current)
            receipt = self._local_receipt(
                current, outcome,
                "EXPIRED_BEFORE_IO" if outcome is EffectOutcome.CONFIRMED_NOT_APPLIED
                else "EXPIRED_AFTER_POSSIBLE_IO",
                canonical_hash(["restart", current.request_hash,
                                current.attempt, outcome.value]), recorded_at=now)
            replacement = replace(current,
                state=ExecutionState.FAILED_CONFIRMED_NOT_APPLIED
                if outcome is EffectOutcome.CONFIRMED_NOT_APPLIED else ExecutionState.UNKNOWN,
                version=current.version + 1, receipt=receipt)
            feed = self._raw_log_event(
                replacement, event_type=f"tool.execution.{replacement.state.value}",
                event_sequence=replacement.version, retention_state="retained")
            self._commit(current, replacement,
                         f"tool.execution.{replacement.state.value}",
                         raw_feed_outbox=feed)
            recovered.append(current.operation_id)
        return tuple(recovered)

    def build_index(self, *, principal: ToolPrincipal,
                    request: BuildIndexRequest) -> BuildIndexResponse:
        principal.require(deployment_id=principal.deployment_id, owner_scope=principal.owner_scope,
                          permission=BUILD_PERMISSION, domains=(request.domain_id,))
        classification = self._authorization.authoritative_source_classification(
            principal, request.source_id, request.source_version, request.domain_id)
        if classification != "index_required":
            raise PermissionDenied("explicit builder is reserved for authoritative index_required sources")
        response = self._retrieval.schedule_explicit_build(principal, request)
        if (type(response) is not BuildIndexResponse
                or response.deployment_id != principal.deployment_id
                or response.owner_scope != principal.owner_scope
                or response.domain_id != request.domain_id):
            raise ProviderContractError("build result escaped the requested authority")
        return response

    def domain_query(self, *, principal: ToolPrincipal,
                     request: DomainQueryRequest) -> DomainQueryResponse:
        principal.require(deployment_id=principal.deployment_id, owner_scope=principal.owner_scope,
                          permission=QUERY_PERMISSION, domains=request.domains)
        # This authorization intersection occurs before the retrieval port can embed query text.
        authorized = self._authorization.authorize_domains(principal, request.domains)
        if authorized != request.domains:
            raise PermissionDenied("requested domain set was not authorized exactly")
        response = self._retrieval.domain_query(principal, request)
        if (type(response) is not DomainQueryResponse
                or response.deployment_id != principal.deployment_id
                or response.owner_scope != principal.owner_scope
                or response.requested_domains != request.domains):
            raise ProviderContractError("query result escaped exact deployment/owner/domain authority")
        if request.query_intent.value == "exact_tool_log":
            for hit in response.hits:
                if hit.explanation.authority_kind != "raw_authoritative_fact":
                    raise ProviderContractError("exact tool-log query returned non-authoritative data")
        if request.query_intent.value == "memory_tree_navigation":
            for hit in response.hits:
                if hit.explanation.authority_kind != "rebuildable_abstraction":
                    raise ProviderContractError("memory-tree result claimed incorrect authority")
        return response

    def explain_citation(self, *, principal: ToolPrincipal,
                         request: CitationRequest) -> CitationResponse:
        principal.require(deployment_id=principal.deployment_id, owner_scope=principal.owner_scope,
                          permission=CITATION_PERMISSION)
        self._authorization.authorize_citation(principal, request.citation_id)
        response = self._retrieval.explain_citation(principal, request)
        if (type(response) is not CitationResponse or response.citation_id != request.citation_id
                or response.deployment_id != principal.deployment_id
                or response.owner_scope != principal.owner_scope
                or response.domain_id not in principal.domains):
            raise ProviderContractError("citation escaped current authority")
        text = response.content_preview.text
        if (not request.include_preview and text != "") or len(text) > request.max_preview_chars:
            raise ProviderContractError("citation preview exceeded the requested bound")
        authority = response.authority
        if (authority.current_permission != "allowed" or authority.tombstoned is not False
                or authority.retention_state not in ("retained", "retention_limited")):
            raise ProviderContractError("citation is stale, tombstoned, or no longer permitted")
        return response

    def publish_raw_log(self, *, principal: ToolPrincipal, intent: ToolExecutionIntent,
                        event_type: str, event_sequence: int,
                        retention_state: str) -> str:
        self._require_scope(principal, intent)
        event = self._raw_log_event(intent, event_type=event_type,
                                    event_sequence=event_sequence,
                                    retention_state=retention_state)
        # Explicit dispatch consumes the already durable outbox identity; it is
        # never part of the transaction that established the terminal facts.
        feed_receipt = self._source_feed.publish(event)
        exact_hash(feed_receipt, "feed_receipt")
        return feed_receipt

    @staticmethod
    def _raw_log_event(intent: ToolExecutionIntent, *, event_type: str,
                       event_sequence: int,
                       retention_state: str) -> RetrievalSourceFeedEvent:
        exact_string(event_type, "event_type")
        exact_int(event_sequence, "event_sequence")
        record_hash = canonical_hash({
            "operation_id": intent.operation_id, "event_type": event_type,
            "request_id": intent.request_id, "tool_id": intent.tool_id,
            "event_sequence": event_sequence, "request_hash": intent.request_hash,
            "state": intent.state.value, "receipt": intent.receipt.effect_fingerprint if intent.receipt else None,
        })
        raw = RawFactIdentity(intent.operation_id, event_type, intent.request_id,
                              intent.tool_id, event_sequence, record_hash)
        event = RetrievalSourceFeedEvent(
            event_id=f"tool-log-{intent.operation_id}-{event_sequence}", event_version=1,
            deployment_id=intent.deployment_id, owner_scope=intent.owner_scope,
            domain_id=intent.domain_id, source_id=f"tool-log-{intent.operation_id}",
            source_kind=SourceKind.TOOL_LOG, source_version=max(1, event_sequence),
            content_hash=record_hash, operation="committed", watermark=event_sequence,
            correlation_id=intent.request_id, raw_fact=raw,
            retention_state=retention_state,
        )
        return event

    def bind_owned_process(self, *, principal: ToolPrincipal, operation_id: str,
                           identity: OwnedProcessIdentity) -> ToolExecutionIntent:
        """Persist a trusted observed child identity before owned process work."""
        intent = self._required_intent(principal, operation_id)
        observed = self._processes.observe(identity)
        if observed is None or not identity.owns_exactly(observed):
            raise StateConflict("owned process identity is absent or mismatched")
        replacement = intent.bind_owned_process(intent.guard, identity)
        self._commit(intent, replacement, "tool.execution.process_bound")
        return replacement

    def cleanup_owned_process(self, *, principal: ToolPrincipal,
                              operation_id: str) -> str | None:
        intent = self._required_intent(principal, operation_id)
        return self._cleanup_owned_process(intent)

    def _cleanup_owned_process(self, intent: ToolExecutionIntent) -> str | None:
        expected = intent.owned_process
        if expected is None:
            return None
        observed = self._processes.observe(expected)
        if observed is None or not expected.owns_exactly(observed):
            raise StateConflict("owned process re-observation did not match every identity field")
        receipt_hash = self._processes.stop_owned(expected)
        return exact_hash(receipt_hash, "owned_process_stop_receipt")

    def _commit(self, expected: ToolExecutionIntent | None,
                replacement: ToolExecutionIntent, event_type: str, *,
                idempotency: ToolIdempotencyBinding | None = None,
                detail: tuple[tuple[str, str], ...] = (),
                raw_feed_outbox: RetrievalSourceFeedEvent | None = None) -> None:
        value = ToolAtomicCommit(
            expected, replacement, idempotency, event_type, event_type,
            replacement.request_id, raw_feed_outbox, detail)
        # The adapter contract is one all-or-nothing transaction and MUST roll
        # back every staged fact if commit raises.
        self._uow.commit(value)

    def _local_receipt(self, intent: ToolExecutionIntent,
                       outcome: EffectOutcome, detail_code: str,
                       effect_fingerprint: str, *,
                       recorded_at=None) -> ToolReceipt:
        if intent.lease_holder is None or intent.lease_expires_at is None:
            raise StateConflict("receipt requires the complete durable attempt lease")
        return ToolReceipt(
            receipt_id=f"{detail_code.lower()}-{intent.operation_id}-{intent.attempt}",
            operation_id=intent.operation_id, attempt=intent.attempt,
            request_hash=intent.request_hash,
            deployment_id=intent.deployment_id, owner_scope=intent.owner_scope,
            domain_id=intent.domain_id, tool_id=intent.tool_id,
            action=intent.action, lease_holder=intent.lease_holder,
            lease_expires_at=intent.lease_expires_at,
            activation_epoch=intent.activation_epoch,
            lease_epoch=intent.lease_epoch, fencing_token=intent.fencing_token,
            outcome=outcome, effect_fingerprint=effect_fingerprint,
            recorded_at=recorded_at or self._clock.now(), detail_code=detail_code)

    def _required_intent(self, principal: ToolPrincipal,
                         operation_id: str) -> ToolExecutionIntent:
        intent = self._uow.intent(operation_id)
        if intent is None:
            raise ValidationError("operation does not exist")
        self._require_scope(principal, intent)
        self._authorization.authorize_tool(principal, intent.tool_id, intent.action, intent.domain_id)
        return intent

    @staticmethod
    def _require_scope(principal: ToolPrincipal, intent: ToolExecutionIntent) -> None:
        principal.require(deployment_id=intent.deployment_id, owner_scope=intent.owner_scope,
                          permission=EXECUTE_PERMISSION, domains=(intent.domain_id,))

    @staticmethod
    def _validate_receipt(intent: ToolExecutionIntent, receipt: ToolReceipt) -> None:
        if type(receipt) is not ToolReceipt or not receipt.matches(intent):
            raise ProviderContractError("effect receipt changed exact operation attempt")
