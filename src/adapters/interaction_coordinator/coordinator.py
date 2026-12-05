"""Production V5 interaction composition without owning runtime or provider state."""

from __future__ import annotations
from datetime import datetime
import uuid
from typing import Any, Mapping

from src.application.interaction import (
    AgentRuntimeInteractionPort, ContextProjectionPort, DeliveryPort,
    FeedbackAuthorityPort, FeedbackCoordinatorPort, InteractionPolicyPort,
    InteractionPolicyStorePort, ObservationJournalPort, PatrolClaimPort,
    PatrolCandidatePort, PatrolDecisionPort, PinnedEndpointPort, ProtectedRawPayloadPort,
)
from src.application.interaction.service import ChannelInteractionService
from src.domain.interaction import *


class InteractionCoordinator:
    """Consumes policy decisions; every durable state remains behind its owner port."""

    def __init__(self, *, endpoints: PinnedEndpointPort,
                 raw_payloads: ProtectedRawPayloadPort,
                 journal: ObservationJournalPort, policies: InteractionPolicyStorePort,
                 policy_decisions: InteractionPolicyPort,
                 runtime: AgentRuntimeInteractionPort,
                 contexts: ContextProjectionPort,
                 patrol_candidates: PatrolCandidatePort,
                 patrol_claims: PatrolClaimPort,
                 patrol_decisions: PatrolDecisionPort,
                 feedback: FeedbackCoordinatorPort,
                 feedback_authority: FeedbackAuthorityPort,
                 delivery: DeliveryPort) -> None:
        self.endpoints = endpoints
        self.raw_payloads = raw_payloads
        self.journal = journal
        self.policies = policies
        self.policy_decisions = policy_decisions
        self.runtime = runtime
        self.contexts = contexts
        self.patrol_candidates = patrol_candidates
        self.patrol_claims = patrol_claims
        self.patrol_decisions = patrol_decisions
        self.feedback = feedback
        self.feedback_authority = feedback_authority
        self.delivery = delivery
        self.observation_admission = None  # Optional adapter to the original native channel owner.

    def api_282_observe(self, *, command: RawCallbackCommand) -> dict[str, Any]:
        endpoint = command.endpoint
        channel_kind, endpoint_id = endpoint.channel_kind, endpoint.endpoint_id
        resolved = self.endpoints.resolve_pinned(channel_kind, endpoint_id)
        if resolved is None:
            raise InteractionValidationError("pinned endpoint is unavailable")
        pinned, adapter = resolved
        if pinned != endpoint or not endpoint.active:
            raise InteractionValidationError("pinned endpoint identity is invalid")
        protected = self.raw_payloads.persist_verified(command)
        observation = adapter.normalize_protected(
            protected=protected, provider_bytes=self.raw_payloads.read_decoded(protected),
            deployment_id=command.authentication.deployment_id,
            owner_scope=command.authentication.owner_scope)
        return self.observe_normalized(observation, endpoint=endpoint,
                                       correlation_id=command.correlation_id)

    def observe_normalized(self, observation: NormalizedObservation, *,
                           endpoint: PinnedChannelEndpoint,
                           correlation_id: str) -> dict[str, Any]:
        if (observation.selector.channel_kind != endpoint.channel_kind or
                observation.selector.endpoint_id != endpoint.endpoint_id):
            raise InteractionValidationError("normalized observation endpoint differs")
        channel_kind, endpoint_id = endpoint.channel_kind, endpoint.endpoint_id
        if self.observation_admission is not None:
            self.observation_admission.validate_observation(observation)
        committed = self.journal.append(observation)  # mandatory boundary before all policy/runtime reads
        participant_scope = ContextScope(ContextLaneKind.PARTICIPANT_PRIVATE,
                                         committed.selector,
                                         participant_id=committed.participant_id)
        active_task = (self.runtime.active_task_for(participant_scope)
                       if self.observation_admission is None else None)
        policy = self.policies.read(committed.selector)
        if policy is None:
            policy = InteractionPolicy(0, participation_enabled=False)
        decision = self.policy_decisions.evaluate_observation(
            committed, policy, bot_identity=endpoint.bot_identity,
            active_task=active_task is not None)
        projections = self._project_observation(committed)
        admitted = None
        if self.observation_admission is not None:
            admitted = self.observation_admission(committed, decision)
            if decision.action is PolicyAction.PATROL_CANDIDATE:
                self.patrol_candidates.enqueue_candidate(committed, policy.version)
            state = str(admitted["state"])
        else:
            state = self._consume(decision, committed, active_task, projections,
                                  policy.version)
        return {"kind": "api_282_result", "version": 0, "state": state,
                "correlation_id": correlation_id, "channel_kind": channel_kind,
                "endpoint_id": endpoint_id,
                "operation_id": None if admitted is None else admitted["operation_id"],
                "operation_ref": None if admitted is None else admitted["operation_ref"]}

    def _project_observation(self, observation: NormalizedObservation) -> tuple[ContextProjection, ...]:
        group_or_private = (ContextLaneKind.GROUP_SHARED if
                            observation.selector.conversation_kind is ConversationKind.GROUP
                            else ContextLaneKind.PARTICIPANT_PRIVATE)
        scope = ContextScope(group_or_private, observation.selector,
                             participant_id=(observation.participant_id
                                             if group_or_private is ContextLaneKind.PARTICIPANT_PRIVATE else None))
        shared = ContextProjection(scope, observation.observation_id, observation.raw_ref,
                                   observation.payload_hash)
        projections = [self.contexts.append(shared)]
        if group_or_private is ContextLaneKind.GROUP_SHARED:
            private = ContextProjection(
                ContextScope(ContextLaneKind.PARTICIPANT_PRIVATE, observation.selector,
                             participant_id=observation.participant_id),
                observation.observation_id, observation.raw_ref, observation.payload_hash)
            projections.append(self.contexts.append(private))
        return tuple(projections)

    def _consume(self, decision: InteractionPolicyDecision,
                 observation: NormalizedObservation,
                 active_task: Mapping[str, Any] | None,
                 projections: tuple[ContextProjection, ...], policy_version: int) -> str:
        if decision.action in (PolicyAction.OBSERVE_ONLY, PolicyAction.DENY):
            return decision.action.value
        if decision.action is PolicyAction.CONTROL_COMMAND:
            classification = decision.mailbox_classification
            if classification is MailboxClassification.NEW_TASK:
                task = self.runtime.activate_from_observation(observation, projections)
                return "ACTIVATED_NEW_TASK:" + str(task["task_id"])
            if classification is MailboxClassification.ACK_ONLY:
                return "ACKNOWLEDGED"
            action = {
                MailboxClassification.APPEND_CONTEXT: PolicyAction.APPEND_TASK,
                MailboxClassification.STEER_GOAL: PolicyAction.STEER_TASK,
                MailboxClassification.REPLACE_CONSTRAINTS: PolicyAction.REPLACE_TASK,
                MailboxClassification.CANCEL: PolicyAction.CANCEL_TASK,
            }.get(classification)
            if action is None:
                raise InteractionValidationError("mailbox classification is unsupported")
            decision = InteractionPolicyDecision(
                decision.decision_id, decision.observation_id, action,
                decision.reason_code, decision.policy_version,
                decision.conversation_scope, decision.participant_scope)
        if decision.action is PolicyAction.ACTIVATE_NEW_TASK:
            task = self.runtime.activate_from_observation(observation, projections)
            task_id = str(task["task_id"])
            self.contexts.append(ContextProjection(
                ContextScope(ContextLaneKind.TASK_WORK, observation.selector, task_id=task_id),
                observation.observation_id, observation.raw_ref, observation.payload_hash))
            return "ACTIVATED"
        if decision.action is PolicyAction.NEW_TASK:
            task = self.runtime.activate_from_observation(observation, projections)
            return "ACTIVATED_NEW_TASK:" + str(task["task_id"])
        if decision.action is PolicyAction.ACK_ONLY:
            return "ACKNOWLEDGED"
        if decision.action in (PolicyAction.APPEND_TASK, PolicyAction.STEER_TASK,
                               PolicyAction.REPLACE_TASK, PolicyAction.CANCEL_TASK):
            if active_task is None:
                raise InteractionValidationError("mailbox action has no active task")
            classification = {PolicyAction.APPEND_TASK: MailboxClassification.APPEND_CONTEXT,
                              PolicyAction.STEER_TASK: MailboxClassification.STEER_GOAL,
                              PolicyAction.REPLACE_TASK: MailboxClassification.REPLACE_CONSTRAINTS,
                              PolicyAction.CANCEL_TASK: MailboxClassification.CANCEL}[decision.action]
            participant_scope = ContextScope(
                ContextLaneKind.PARTICIPANT_PRIVATE, observation.selector,
                participant_id=observation.participant_id)
            message = TaskMailboxMessage(
                mailbox_message_id=f"mailbox:{observation.observation_id}",
                task_id=str(active_task["task_id"]),
                goal_revision=int(active_task["goal_revision"]),
                task_revision=int(active_task["task_revision"]),
                activation_epoch=int(active_task["activation_epoch"]),
                lease_epoch=int(active_task["lease_epoch"]),
                fencing_token=int(active_task["fencing_token"]),
                observation_id=observation.observation_id,
                participant_scope=participant_scope,
                classification=classification, content_ref=observation.raw_ref,
                queue_sequence=int(active_task["mailbox_watermark"]) + 1,
                client_message_id=observation.provider_message_id,
                payload_hash=observation.payload_hash)
            self.runtime.enqueue_mailbox(active_task, message)
            return "MAILBOX_QUEUED"
        if decision.action is PolicyAction.PATROL_CANDIDATE:
            self.patrol_candidates.enqueue_candidate(observation, policy_version)
            return "PATROL_QUEUED"
        raise InteractionValidationError("unsupported policy action")

    def api_285_update_policy(self, *, selector: ConversationSelector,
                              expected_policy_version: int,
                              policy_input: Mapping[str, Any],
                              correlation_id: str) -> dict[str, Any]:
        def exact_bool(name: str, default: bool = False) -> bool:
            value = policy_input.get(name, default)
            if type(value) is not bool:
                raise InteractionValidationError(f"{name} must be boolean")
            return value
        def exact_int(name: str, default: int = 0) -> int:
            value = policy_input.get(name, default)
            if type(value) is not int:
                raise InteractionValidationError(f"{name} must be integer")
            return value
        patrol_enabled = exact_bool("patrol_enabled")
        feedback_mode = str(policy_input["feedback_mode"])
        policy = InteractionPolicy(
            version=expected_policy_version + 1,
            participation_enabled=True, patrol_enabled=patrol_enabled,
            feedback_enabled=feedback_mode != "off",
            proactive_authority=exact_bool("proactive_authority"),
            quiet_window_satisfied=exact_bool("quiet_window_satisfied"),
            cooldown_satisfied=exact_bool("cooldown_satisfied"),
            quota_available=exact_bool("quota_available"),
            cooldown_seconds=exact_int("cooldown_seconds"),
            daily_limit=exact_int("daily_limit"),
            mention_strategy=str(policy_input["mention_strategy"]),
            feedback_mode=feedback_mode,
            quiet_window_seconds=exact_int("quiet_window_seconds"))
        persisted = self.policies.compare_and_swap(selector, expected_policy_version, policy)
        return {"kind": "api_285_result", "version": persisted.version,
                "state": "UPDATED", "correlation_id": correlation_id,
                "channel_kind": selector.channel_kind, "endpoint_id": selector.endpoint_id,
                "conversation_kind": selector.conversation_kind.value,
                "conversation_id": selector.conversation_id}

    def api_286_preview(self, *, window: ObservationWindow, policy_version: int,
                        claim_id: str, claim_epoch: int, lease_expires_at: datetime,
                        correlation_id: str) -> dict[str, Any]:
        policy = self.policies.read(window.selector)
        if policy is None or policy.version != policy_version:
            raise InteractionValidationError("preview policy version is stale")
        allowed, reason = policy.patrol_gate()
        if not allowed:
            raise InteractionValidationError(f"patrol gate denied: {reason}")
        service = ChannelInteractionService(
            journal=self.journal, policy_port=self.policy_decisions,
            patrol_claims=self.patrol_claims, patrol_decisions=self.patrol_decisions)
        claim, decision = service.patrol_preview(
            window, policy_version=policy_version, claim_id="patrol-preview:" + claim_id,
            claim_epoch=claim_epoch, lease_expires_at=lease_expires_at)
        try:
            return {"kind": "api_286_result", "version": 0, "state": decision.action,
                    "correlation_id": correlation_id,
                    "channel_kind": window.selector.channel_kind,
                    "endpoint_id": window.selector.endpoint_id,
                    "conversation_kind": window.selector.conversation_kind.value,
                    "conversation_id": window.selector.conversation_id}
        finally:
            # A synthetic preview must not reserve the real candidate for execution.
            self.patrol_claims.release(claim, "PREVIEW_COMPLETED")


    def create_feedback_delivery(self, *, fact: PublicProgressFact,
                                 selector: ConversationSelector,
                                 recipient_id: str,
                                 owner_scope: str) -> DeliveryIntent | None:
        policy = self.policies.read(selector)
        if policy is None or not policy.feedback_enabled or policy.feedback_mode == "off":
            return None
        decision = self.feedback.consider((fact,), policy)
        if decision.action != "EMIT":
            return None
        if (decision.task_id != fact.task_id or decision.policy_version != policy.version or
                decision.fact_refs != (fact.fact_id,) or
                decision.message != fact.public_payload.get("message")):
            raise InteractionValidationError("feedback decision is not entailed by public fact")
        allowed, authority_ref = self.feedback_authority.authorize_feedback(
            fact, selector, recipient_id, policy)
        if not allowed:
            return None
        part = ObservationPart(ObservationPartKind.TEXT,
                               canonical_hash(decision.message), text=decision.message)
        intent = DeliveryIntent(
            f"feedback:{decision.decision_id}", owner_scope, selector, recipient_id,
            "PROGRESS_FEEDBACK_GRANT", (part,), None,
            ((recipient_id,) if policy.mention_strategy == "sender" else ()),
            decision.fact_refs, authority_ref,
            f"feedback-{canonical_hash((decision.decision_id, recipient_id))[:24]}",
            endpoint_id=selector.endpoint_id)
        authorized = intent.transition(DeliveryStatus.VALIDATED).transition(DeliveryStatus.AUTHORIZED)
        return self.delivery.save_intent(authorized)

    def authorize_patrol_delivery(self, *, selector: ConversationSelector,
                                  policy_version: int) -> str:
        """Second gate immediately before delivery authorization; it never dispatches."""
        current = self.policies.read(selector)
        if current is None or current.version != policy_version:
            raise InteractionValidationError("patrol delivery policy is stale")
        allowed, reason = current.patrol_gate()
        if not allowed:
            raise InteractionValidationError(f"patrol delivery denied: {reason}")
        return f"patrol-authority:{selector.endpoint_id}:{policy_version}"
