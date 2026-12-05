"""Production patrol and feedback consumers; no provider-dispatch dependency exists."""

from __future__ import annotations
from datetime import datetime, timedelta
from time import monotonic

from src.application.interaction import (
    DeliveryPort, FeedbackAuthorityPort, FeedbackCoordinatorPort,
    FeedbackDecisionStorePort, FeedbackRateStatePort, InteractionPolicyPort,
    InteractionPolicyStorePort, MessageComposerPort, ObservationJournalPort,
    PatrolCandidateConsumerPort, PatrolClaimPort, PatrolDecisionPort,
    PatrolDecisionStorePort,
)
from src.application.interaction.service import ChannelInteractionService
from src.domain.interaction import *


class PatrolScheduler:
    def __init__(self, *, candidates: PatrolCandidateConsumerPort,
                 claims: PatrolClaimPort, decisions: PatrolDecisionPort,
                 decision_store: PatrolDecisionStorePort,
                 journal: ObservationJournalPort,
                 policy_decisions: InteractionPolicyPort,
                 policies: InteractionPolicyStorePort) -> None:
        self.candidates = candidates
        self.claims = claims
        self.decisions = decisions
        self.decision_store = decision_store
        self.journal = journal
        self.policy_decisions = policy_decisions
        self.policies = policies

    def consume(self, selector: ConversationSelector, *, limit: int,
                claim_epoch: int, lease_expires_at: datetime,
                now: datetime) -> tuple[ObservationClaim, ReplyMentionDecision] | None:
        policy = self.policies.read(selector)
        if policy is None:
            raise InteractionValidationError("patrol policy is unavailable")
        allowed, reason = policy.patrol_gate()
        if not allowed:
            raise InteractionValidationError(f"patrol candidate consume denied: {reason}")
        window = self.candidates.claim_window(
            selector, limit=limit, claim_epoch=claim_epoch,
            lease_expires_at=lease_expires_at)
        if window is None:
            return None
        service = ChannelInteractionService(
            journal=self.journal, policy_port=self.policy_decisions,
            patrol_claims=self.claims, patrol_decisions=self.decisions)
        try:
            claim, decision = service.patrol_preview(
                window, policy_version=policy.version, claim_id=window.window_ref,
                claim_epoch=claim_epoch, lease_expires_at=lease_expires_at)
        except PatrolClaimUnavailable:
            # Another owner may acquire or settle the window after discovery.
            return None
        try:
            stored = self.decision_store.append_decision(claim, decision)
            if stored.action == "SILENT":
                self.claims.complete_silent(claim, stored, owner_now=now)
            return claim, stored
        except Exception:
            if self.claims.current(claim.claim_id) == claim:
                self.claims.release(claim, "DECISION_STORE_FAILED")
            raise


class PatrolDeliveryCoordinator:
    def __init__(self, *, policies: InteractionPolicyStorePort,
                 journal: ObservationJournalPort, composer: MessageComposerPort,
                 claims: PatrolClaimPort) -> None:
        self.policies = policies
        self.journal = journal
        self.composer = composer
        self.claims = claims

    def create_authorized_intent(self, *, claim: ObservationClaim,
                                 decision: ReplyMentionDecision,
                                 policy_version: int, owner_scope: str,
                                 persona_ref: str, context_snapshot_ref: str,
                                 context_snapshot_hash: str,
                                 idempotency_key: str,
                                 now: datetime) -> DeliveryIntent | None:
        started = monotonic()
        def owner_now():
            # Carry elapsed rendering time through the owner's supplied clock.
            # A long model turn cannot keep a claim alive using its start time.
            return now + timedelta(seconds=max(0.0, monotonic() - started))
        observations = {item.observation_id: item for item in
                        self.journal.list_conversation(claim.selector, 128)}
        if self.claims.current(claim.claim_id, now=now) != claim:
            raise InteractionValidationError("patrol claim is not current")
        try:
            decision.validate_against(claim, observations)
            if decision.action == "SILENT":
                self.claims.complete_silent(claim, decision, owner_now=now)
                return None
            current = self.policies.read(claim.selector)
            if current is None or current.version != policy_version:
                raise InteractionValidationError("patrol delivery policy is stale")
            allowed, reason = current.patrol_gate()
            if not allowed:
                raise InteractionValidationError(f"patrol delivery denied: {reason}")
            expected_draft_id = f"draft:candidate:{decision.decision_id}"
            expected_idempotency = ("patrol-" + canonical_hash(
                (claim.claim_id, decision.decision_id, expected_draft_id))[:32])
            if idempotency_key != expected_idempotency:
                raise InteractionValidationError("patrol idempotency key is not claim-bound")
            composition = MessageCompositionInput(
            claim=claim, decision=decision,
            observations=tuple(observations[item]
                               for item in claim.candidate_observation_ids),
            persona_ref=persona_ref, policy_ref=f"patrol-policy:{policy_version}",
            context_snapshot_ref=context_snapshot_ref,
            context_snapshot_hash=context_snapshot_hash)
            candidate = self.composer.compose_reply_candidate(composition=composition)
            candidate.validate_claim_binding(claim, decision)
            draft = self.composer.validate_reply_draft(
            candidate=candidate, claim=claim, decision=decision)
            draft.validate_candidate(candidate)
            if draft.status is not ReplyDraftStatus.VALIDATED:
                self.composer.reject_reply_draft(draft, "CONTENT_VALIDATION_FAILED")
                self.claims.release(claim, "CONTENT_VALIDATION_FAILED")
                return None
            persisted = self.composer.persist_reply_draft(draft)
            persisted.validate_candidate(candidate)
            if persisted.status is not ReplyDraftStatus.VALIDATED:
                raise InteractionValidationError("persisted reply draft is not VALIDATED")
            final_policy = self.policies.read(claim.selector)
            final_now = owner_now()
            if (final_policy is None or final_policy.version != policy_version or
                    self.claims.current(claim.claim_id, now=final_now) != claim):
                raise InteractionValidationError("claim or patrol policy became stale")
            final_allowed, final_reason = final_policy.patrol_gate()
            if not final_allowed:
                raise InteractionValidationError(f"patrol final gate denied: {final_reason}")
            intent = DeliveryIntent.from_validated_reply_draft(
            delivery_intent_id=f"patrol:{claim.claim_id}:{decision.decision_id}",
            owner_scope=owner_scope, selector=claim.selector,
            recipient_id=persisted.target_participant_id, draft=persisted,
            policy_version=policy_version,
            source_refs=(decision.decision_id, claim.claim_id,
                         persisted.reply_draft_id),
            idempotency_key=idempotency_key)
            authorized = intent.transition(DeliveryStatus.VALIDATED).transition(
                DeliveryStatus.AUTHORIZED)
            if persisted.reply_draft_id != expected_draft_id:
                raise InteractionValidationError("reply draft identity is not decision-bound")
            return self.claims.complete_with_intent(
                claim, decision, authorized, owner_now=owner_now())
        except Exception:
            if self.claims.current(claim.claim_id, now=owner_now()) == claim:
                self.claims.release(claim, "PATROL_DELIVERY_REJECTED")
            raise


class FeedbackScheduler:
    """No task/runtime port is accepted, so feedback cannot hold a task lock."""
    def __init__(self, *, policies: InteractionPolicyStorePort,
                 coordinator: FeedbackCoordinatorPort,
                 rate_state: FeedbackRateStatePort,
                 decision_store: FeedbackDecisionStorePort,
                 authority: FeedbackAuthorityPort,
                 delivery: DeliveryPort) -> None:
        self.policies = policies
        self.coordinator = coordinator
        self.rate_state = rate_state
        self.decision_store = decision_store
        self.authority = authority
        self.delivery = delivery

    def consume(self, *, fact: PublicProgressFact, selector: ConversationSelector,
                recipient_id: str, owner_scope: str, now: datetime,
                minimum_gap_seconds: int = 30) -> tuple[FeedbackDecision, DeliveryIntent | None]:
        if type(minimum_gap_seconds) is not int or not 1 <= minimum_gap_seconds <= 86400:
            raise InteractionValidationError("feedback minimum gap is outside bounds")
        if type(now) is not datetime or now.tzinfo is None:
            raise InteractionValidationError("feedback now must be timezone-aware")
        policy = self.policies.read(selector)
        if policy is None:
            raise InteractionValidationError("feedback policy is unavailable")
        if not policy.feedback_enabled or policy.feedback_mode == "off":
            decision = FeedbackDecision(
                f"feedback-policy:{fact.fact_id}", fact.task_id,
                "SILENT", "POLICY_GATE", "", (), policy.version)
            return self._persist_exact(fact, decision), None
        state = self.rate_state.read(fact.task_id, policy.version)
        if now < state.next_eligible_at:
            decision = FeedbackDecision(
                f"feedback-rate:{fact.fact_id}", fact.task_id, "SILENT", "RATE_GATE",
                "", (), policy.version)
            return self._persist_exact(fact, decision), None
        proposed = self.coordinator.consider((fact,), policy)
        if proposed.task_id != fact.task_id or proposed.policy_version != policy.version:
            raise InteractionValidationError("feedback decision binding differs")
        if proposed.action == "EMIT":
            expected_message = fact.public_payload.get("message")
            if (proposed.fact_refs != (fact.fact_id,) or
                    type(expected_message) is not str or
                    proposed.message != expected_message):
                raise InteractionValidationError("feedback EMIT is not entailed by public fact")
        decision = self._persist_exact(fact, proposed)
        if decision.action != "EMIT":
            return decision, None
        allowed, authority_ref = self.authority.authorize_feedback(
            fact, selector, recipient_id, policy)
        if not allowed:
            return decision, None
        part = ObservationPart(ObservationPartKind.TEXT,
                               canonical_hash(decision.message), text=decision.message)
        intent = DeliveryIntent(
            f"feedback:{decision.decision_id}", owner_scope, selector, recipient_id,
            "PROGRESS_FEEDBACK_GRANT", (part,), None,
            ((recipient_id,) if policy.mention_strategy == "sender" else ()),
            decision.fact_refs, authority_ref,
            f"feedback-{canonical_hash((decision.decision_id, recipient_id))[:24]}",
            endpoint_id=selector.endpoint_id)
        authorized = intent.transition(DeliveryStatus.VALIDATED).transition(
            DeliveryStatus.AUTHORIZED)
        self.rate_state.record(FeedbackRateState(
            fact.task_id, policy.version, state.emitted_count + 1,
            now + timedelta(seconds=minimum_gap_seconds)))
        return decision, self.delivery.save_intent(authorized)

    def _persist_exact(self, fact: PublicProgressFact,
                       decision: FeedbackDecision) -> FeedbackDecision:
        stored = self.decision_store.append(fact, decision)
        if stored != decision:
            raise InteractionValidationError(
                "feedback decision store substituted the validated decision")
        return decision
