"""Deterministic, bounded, effect-free adapters for V5-C composition and checks."""

from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Callable, Mapping

from src.domain.interaction import *


class InMemoryObservationJournal:
    def __init__(self) -> None:
        self._by_id: dict[str, NormalizedObservation] = {}
        self._provider: dict[tuple[str, str, str, str], str] = {}

    def append(self, observation: NormalizedObservation) -> NormalizedObservation:
        key = (observation.deployment_id, observation.owner_scope,
               observation.selector.endpoint_id, observation.provider_message_id)
        existing_id = self._provider.get(key)
        if existing_id is not None:
            existing = self._by_id[existing_id]
            if existing.payload_hash != observation.payload_hash:
                raise InteractionValidationError("provider identity payload conflict")
            return existing
        self._provider[key] = observation.observation_id
        self._by_id[observation.observation_id] = observation
        return observation

    def get(self, observation_id: str) -> NormalizedObservation | None:
        return self._by_id.get(observation_id)

    def list_conversation(self, selector: ConversationSelector,
                          limit: int = 100) -> tuple[NormalizedObservation, ...]:
        if not 1 <= limit <= 200:
            raise InteractionValidationError("observation limit is outside bounds")
        values = [item for item in self._by_id.values() if item.selector == selector]
        return tuple(sorted(values, key=lambda item: (item.occurred_at, item.observation_id))[-limit:])


class DeterministicInteractionPolicy:
    def __init__(self, active_task_classification: MailboxClassification | None = None) -> None:
        self.active_task_classification = active_task_classification

    def evaluate_observation(self, observation: NormalizedObservation,
                             policy: InteractionPolicy, *, bot_identity: str | None,
                             active_task: bool = False) -> InteractionPolicyDecision:
        if observation.is_self:
            action, reason = PolicyAction.OBSERVE_ONLY, "SELF_MESSAGE"
        elif not policy.participation_enabled:
            action, reason = PolicyAction.OBSERVE_ONLY, "PARTICIPATION_DISABLED"
        elif active_task and self.active_task_classification is None:
            action, reason = PolicyAction.DENY, "MAILBOX_CLASSIFIER_UNAVAILABLE"
        elif active_task:
            action, reason = PolicyAction.CONTROL_COMMAND, "ACTIVE_TASK_CLASSIFIED"
        elif observation.selector.conversation_kind is ConversationKind.PRIVATE:
            action, reason = PolicyAction.ACTIVATE_NEW_TASK, "PRIVATE_MESSAGE"
        elif bot_identity is not None and bot_identity in observation.addressed_to:
            action, reason = PolicyAction.ACTIVATE_NEW_TASK, "EXACT_MENTION"
        elif (policy.patrol_enabled and policy.quiet_window_satisfied and
              policy.cooldown_satisfied and policy.quota_available and
              policy.proactive_authority):
            action, reason = PolicyAction.PATROL_CANDIDATE, "PATROL_ENABLED"
        else:
            action, reason = PolicyAction.OBSERVE_ONLY, "POLICY_DENIED"
        participant_scope = ContextScope(
            ContextLaneKind.PARTICIPANT_PRIVATE, observation.selector,
            participant_id=observation.participant_id)
        return InteractionPolicyDecision(
            decision_id=f"decision:{observation.observation_id}",
            observation_id=observation.observation_id, action=action,
            reason_code=reason, policy_version=policy.version,
            conversation_scope=observation.selector,
            participant_scope=participant_scope,
            mailbox_classification=(self.active_task_classification
                                    if action is PolicyAction.CONTROL_COMMAND else None))


class SyntheticInertChannelProvider:
    """Exercises provider lifecycle while making zero external effects."""
    def __init__(self, outcome: ProviderOutcome = ProviderOutcome.APPLIED) -> None:
        self.outcome = outcome
        self.effect_count = 0
        self.commands: list[Mapping[str, Any]] = []
        self.receipts: dict[str, ProviderReceipt] = {}

    def dispatch(self, command: Mapping[str, Any]) -> ProviderReceipt:
        self.commands.append(dict(command))
        effect_id = str(command["effect_id"])
        receipt = ProviderReceipt(effect_id=effect_id, attempt_no=int(command["attempt_no"]),
                                  outcome=self.outcome, observed_at=datetime.now().astimezone(),
                                  raw_response_hash=canonical_hash({"inert": True, "outcome": self.outcome.value}))
        self.receipts[effect_id] = receipt
        return receipt

    def query_receipt(self, effect_id: str) -> ProviderReceipt:
        return self.receipts[effect_id]


class InMemoryInteractionHealth:
    def __init__(self) -> None:
        self.spans: list[InteractionSpan] = []

    def record_span(self, span: InteractionSpan) -> None:
        self.spans.append(span)

    def read_health(self) -> InteractionHealth:
        misses = sum(span.workload_class == "normal_short" and span.duration_ms > 30000
                     for span in self.spans)
        return InteractionHealth(spans=tuple(self.spans), slo_misses=misses,
                                 semantics_changed=False)


class InMemoryPatrolClaims:
    def __init__(self, delivery: "InMemoryDeliveryStore | None" = None) -> None:
        self.claims: dict[str, ObservationClaim] = {}
        self.completed: dict[str, tuple[str, str | None]] = {}
        self.released: dict[str, str] = {}
        self.expired: dict[str, str] = {}
        self.delivery = delivery
        self._lock = RLock()

    def claim(self, window: ObservationWindow, candidates: tuple[str, ...],
              claim_id: str, claim_epoch: int,
              lease_expires_at: datetime) -> ObservationClaim:
        with self._lock:
            if candidates != window.candidate_observation_ids:
                raise InteractionValidationError("claim candidates must exactly match the durable window")
            already = {candidate for claim in self.claims.values()
                       for candidate in claim.candidate_observation_ids}
            if any(candidate in already for candidate in candidates):
                raise InteractionValidationError("candidate is already claimed")
            claim = ObservationClaim(claim_id, window.selector, candidates, claim_epoch, lease_expires_at)
            self.claims[claim_id] = claim
            return claim

    def current(self, claim_id: str, *, now: datetime | None = None) -> ObservationClaim | None:
        with self._lock:
            effective_now = now or datetime.now(timezone.utc)
            claim = self.claims.get(claim_id)
            if claim is not None and claim.lease_expires_at <= effective_now:
                self.expire(claim, now=effective_now, reason_code="LEASE_EXPIRED")
                return None
            return claim

    def _assert_current_fresh(self, claim: ObservationClaim, *,
                              owner_now: datetime) -> None:
        if type(owner_now) is not datetime or owner_now.tzinfo is None:
            raise InteractionValidationError("claim owner time must be timezone-aware")
        if self.claims.get(claim.claim_id) != claim:
            raise InteractionValidationError("patrol claim is not current")
        if claim.lease_expires_at <= owner_now:
            del self.claims[claim.claim_id]
            self.expired[claim.claim_id] = "LEASE_EXPIRED_DURING_CONSUME"
            raise InteractionValidationError("patrol claim expired before atomic consume")

    def _consume(self, claim: ObservationClaim, *, owner_now: datetime) -> None:
        self._assert_current_fresh(claim, owner_now=owner_now)
        del self.claims[claim.claim_id]

    def complete_silent(self, claim: ObservationClaim,
                        decision: ReplyMentionDecision, *,
                        owner_now: datetime) -> None:
        with self._lock:
            decision.validate_against(claim, {})
            if decision.action != "SILENT":
                raise InteractionValidationError("silent completion requires SILENT")
            prior = self.completed.get(claim.claim_id)
            if prior is not None:
                if prior != (decision.decision_id, None):
                    raise InteractionValidationError("patrol claim completion conflict")
                return
            self._consume(claim, owner_now=owner_now)
            self.completed[claim.claim_id] = (decision.decision_id, None)

    def complete_with_intent(self, claim: ObservationClaim,
                             decision: ReplyMentionDecision,
                             intent: DeliveryIntent, *,
                             owner_now: datetime) -> DeliveryIntent:
        if (decision.action != "REPLY" or intent.claim_id != claim.claim_id or
                intent.decision_id != decision.decision_id or
                intent.status is not DeliveryStatus.AUTHORIZED):
            raise InteractionValidationError("patrol completion binding differs")
        with self._lock:
            prior = self.completed.get(claim.claim_id)
            if prior is not None:
                if prior != (decision.decision_id, intent.delivery_intent_id):
                    raise InteractionValidationError("patrol claim completion conflict")
                if self.delivery is None:
                    return intent
                stored = self.delivery.intents.get(intent.delivery_intent_id)
                if stored != intent:
                    raise InteractionValidationError("patrol completed intent differs")
                return stored
            if self.delivery is None:
                raise InteractionValidationError("atomic patrol delivery owner is unavailable")
            self._assert_current_fresh(claim, owner_now=owner_now)
            persisted = self.delivery.save_intent(intent)
            del self.claims[claim.claim_id]
            self.completed[claim.claim_id] = (decision.decision_id,
                                              intent.delivery_intent_id)
            return persisted

    def release(self, claim: ObservationClaim, reason_code: str) -> None:
        with self._lock:
            if self.released.get(claim.claim_id) == reason_code:
                return
            if self.claims.get(claim.claim_id) != claim:
                raise InteractionValidationError("patrol claim is not current")
            del self.claims[claim.claim_id]
            self.released[claim.claim_id] = reason_code

    def expire(self, claim: ObservationClaim, *, now: datetime,
               reason_code: str) -> None:
        with self._lock:
            if type(now) is not datetime or now.tzinfo is None:
                raise InteractionValidationError("claim expiry time must be timezone-aware")
            if claim.lease_expires_at > now:
                raise InteractionValidationError("current patrol claim cannot be expired")
            if self.expired.get(claim.claim_id) == reason_code:
                return
            if self.claims.get(claim.claim_id) != claim:
                raise InteractionValidationError("patrol claim is not current")
            del self.claims[claim.claim_id]
            self.expired[claim.claim_id] = reason_code


class DeterministicPatrolDecision:
    """Synthetic stand-in for an LLM whose result is still claim-validated by the service."""
    def __init__(self, decision: ReplyMentionDecision) -> None:
        self.decision = decision

    def decide(self, claim: ObservationClaim,
               observations: Mapping[str, NormalizedObservation]) -> ReplyMentionDecision:
        self.decision.validate_against(claim, observations)
        return self.decision


class DeterministicFeedbackCoordinator:
    """Consumes PublicProgressFact only; no task-work or hidden-context input exists."""
    def consider(self, facts: tuple[PublicProgressFact, ...],
                 policy: InteractionPolicy) -> FeedbackDecision:
        if not policy.feedback_enabled or not facts:
            return FeedbackDecision("feedback:silent", "", "SILENT", "POLICY_GATE",
                                    "", (), policy.version)
        latest = facts[-1]
        message = str(latest.public_payload.get("message", ""))[:500]
        if not message:
            return FeedbackDecision(f"feedback:{latest.fact_id}", latest.task_id,
                                    "SILENT", "NO_PUBLIC_MESSAGE", "", (), policy.version)
        return FeedbackDecision(f"feedback:{latest.fact_id}", latest.task_id, "EMIT",
                                "PUBLIC_MILESTONE", message, (latest.fact_id,), policy.version)


class InMemoryDeliveryStore:
    def __init__(self) -> None:
        self.intents: dict[str, DeliveryIntent] = {}
        self.attempts: dict[str, ProviderAttempt] = {}
        self.receipts: dict[str, ProviderReceipt] = {}

    def save_intent(self, intent: DeliveryIntent) -> DeliveryIntent:
        existing = self.intents.get(intent.delivery_intent_id)
        if existing is not None and existing != intent:
            raise InteractionValidationError("delivery intent identity conflict")
        duplicate = next((item for item in self.intents.values()
                          if item.owner_scope == intent.owner_scope and
                          item.selector.endpoint_id == intent.selector.endpoint_id and
                          item.idempotency_key == intent.idempotency_key), None)
        if duplicate is not None and duplicate != intent:
            raise InteractionValidationError("delivery idempotency conflict")
        self.intents[intent.delivery_intent_id] = intent
        return intent

    def save_attempt(self, attempt: ProviderAttempt) -> ProviderAttempt:
        existing = self.attempts.get(attempt.effect_id)
        if existing is not None and existing != attempt:
            raise InteractionValidationError("provider effect identity conflict")
        self.attempts[attempt.effect_id] = attempt
        return attempt

    def save_receipt(self, receipt: ProviderReceipt) -> ProviderReceipt:
        self.receipts[receipt.effect_id] = receipt
        return receipt


class InjectedMessageComposer:
    """Claim/persona/context-derived composer adapter with an injected derivation function."""
    def __init__(self, derive: Callable[[MessageCompositionInput], tuple[ObservationPart, ...]],
                 composer_identity: str) -> None:
        if not callable(derive):
            raise InteractionValidationError("message derivation function is required")
        self.derive = derive
        version_pinned_identity(composer_identity, "composer_identity")
        self.composer_identity = composer_identity
        self.drafts: dict[str, ReplyDraft] = {}
        self.compose_count = 0

    def compose_reply_candidate(self, *,
                                composition: MessageCompositionInput) -> ContentCandidate:
        claim, decision = composition.claim, composition.decision
        observations = {item.observation_id: item for item in composition.observations}
        if decision.action != "REPLY":
            raise InteractionValidationError("composer requires REPLY")
        target = observations[decision.target_observation_id]
        target_text = "".join(part.text or "" for part in target.parts
                              if part.kind is ObservationPartKind.TEXT).strip()
        parts = self._derive_input_sensitive(composition)
        if (type(parts) is not tuple or not parts or
                any(type(item) is not ObservationPart for item in parts)):
            raise InteractionValidationError("composer derivation returned invalid parts")
        composed_text = "".join(part.text or "" for part in parts
                                if part.kind is ObservationPartKind.TEXT).strip()
        if not composed_text or composed_text == target_text:
            raise InteractionValidationError("empty or verbatim-echo composition is not conforming")
        self.compose_count += 1
        content_hash = canonical_hash(tuple((item.kind.value, item.content_hash,
                                             item.text, item.artifact_ref) for item in parts))
        content_ref = f"content:{content_hash}"
        return ContentCandidate(
            f"candidate:{decision.decision_id}", claim.claim_id, decision.decision_id,
            decision.target_observation_id, decision.target_participant_id,
            composition.persona_ref, composition.policy_ref,
            composition.context_snapshot_ref, composition.context_snapshot_hash,
            claim.candidate_observation_ids, content_ref, content_hash, parts,
            self.composer_identity)

    def _derive_input_sensitive(self, composition: MessageCompositionInput
                                ) -> tuple[ObservationPart, ...]:
        parts = self.derive(composition)
        if (type(parts) is not tuple or not parts or
                any(type(item) is not ObservationPart for item in parts)):
            raise InteractionValidationError("composer derivation returned invalid parts")
        signature = canonical_hash(parts)
        if canonical_hash(self.derive(composition)) != signature:
            raise InteractionValidationError("composer derivation is not deterministic")
        claim = replace(composition.claim,
                        claim_id=composition.claim.claim_id + ":input-probe")
        decision = replace(composition.decision,
                           claim_id=claim.claim_id,
                           decision_id=composition.decision.decision_id + ":input-probe")
        probes = (
            replace(composition, claim=claim, decision=decision),
            replace(composition, persona_ref=composition.persona_ref + ":input-probe"),
            replace(composition, policy_ref=composition.policy_ref + ":input-probe"),
            replace(composition,
                    context_snapshot_ref=composition.context_snapshot_ref + ":input-probe",
                    context_snapshot_hash=canonical_hash((composition.context_snapshot_hash,
                                                          "input-probe"))),
        )
        if any(canonical_hash(self.derive(probe)) == signature for probe in probes):
            raise InteractionValidationError(
                "composer ignores a claim, persona, policy or context binding")
        return parts

    def validate_reply_draft(self, *, candidate: ContentCandidate,
                             claim: ObservationClaim,
                             decision: ReplyMentionDecision) -> ReplyDraft:
        candidate.validate_claim_binding(claim, decision)
        return ReplyDraft(
            f"draft:{candidate.content_candidate_id}", candidate.content_candidate_id,
            candidate.claim_id, candidate.decision_id,
            candidate.target_observation_id, candidate.target_participant_id,
            candidate.persona_ref, candidate.policy_ref,
            candidate.context_snapshot_ref, candidate.content_ref,
            candidate.content_hash, candidate.parts,
            f"validation:{candidate.content_hash}", ReplyDraftStatus.VALIDATED)

    def persist_reply_draft(self, draft: ReplyDraft) -> ReplyDraft:
        existing = self.drafts.get(draft.reply_draft_id)
        if existing is not None and existing != draft:
            raise InteractionValidationError("reply draft identity conflict")
        self.drafts[draft.reply_draft_id] = draft
        return draft

    def reject_reply_draft(self, draft: ReplyDraft, reason_code: str) -> ReplyDraft:
        values = {name: getattr(draft, name) for name in draft.__slots__}
        values.update(status=ReplyDraftStatus.REJECTED,
                      validation_ref=f"rejected:{reason_code}")
        rejected = ReplyDraft(**values)
        self.drafts[rejected.reply_draft_id] = rejected
        return rejected
