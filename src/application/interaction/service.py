"""Channel-neutral V5 interaction use cases and API-282..API-294 handlers."""

from __future__ import annotations
from collections.abc import Callable
from typing import Any, Mapping

from src.domain.interaction import *
from .ports import *


class ChannelInteractionService:
    def __init__(self, *, journal: ObservationJournalPort,
                 policy_port: InteractionPolicyPort,
                 patrol_claims: PatrolClaimPort | None = None,
                 patrol_decisions: PatrolDecisionPort | None = None,
                 mailbox: TaskMailboxHandoffPort | None = None,
                 feedback: FeedbackCoordinatorPort | None = None,
                 delivery: DeliveryPort | None = None,
                 health: InteractionHealthPort | None = None) -> None:
        self.journal = journal
        self.policy_port = policy_port
        self.patrol_claims = patrol_claims
        self.patrol_decisions = patrol_decisions
        self.mailbox = mailbox
        self.feedback = feedback
        self.delivery = delivery
        self.health = health

    def observe_then_decide(self, observation: NormalizedObservation,
                            policy: InteractionPolicy, *, bot_identity: str | None,
                            active_task: bool = False) -> InteractionPolicyDecision:
        committed = self.journal.append(observation)
        return self.policy_port.evaluate_observation(
            committed, policy, bot_identity=bot_identity, active_task=active_task)

    def handoff(self, message: TaskMailboxMessage, *, goal_revision: int,
                task_revision: int, activation_epoch: int, lease_epoch: int,
                fencing_token: int) -> Mapping[str, Any]:
        if not message.matches(goal_revision=goal_revision, task_revision=task_revision,
                               activation_epoch=activation_epoch, lease_epoch=lease_epoch,
                               fencing_token=fencing_token):
            return {"status": "REJECTED", "task_work_mutated": False,
                    "mailbox_message_id": message.mailbox_message_id}
        if self.mailbox is None:
            return {"status": "QUEUED", "task_work_mutated": False,
                    "item": message.to_agent_runtime_item()}
        return self.mailbox.enqueue_agent_runtime_item(message.to_agent_runtime_item())

    def validate_patrol_decision(self, decision: ReplyMentionDecision,
                                 claim: ObservationClaim) -> ReplyMentionDecision:
        observations = {item.observation_id: item for item in
                        self.journal.list_conversation(claim.selector, 128)}
        decision.validate_against(claim, observations)
        return decision

    def patrol_preview(self, window: ObservationWindow, *, policy_version: int,
                       claim_id: str, claim_epoch: int,
                       lease_expires_at: Any) -> tuple[ObservationClaim, ReplyMentionDecision]:
        if self.patrol_claims is None or self.patrol_decisions is None:
            raise InteractionValidationError("patrol preview ports are not composed")
        if type(policy_version) is not int or policy_version < 0:
            raise InteractionValidationError("policy_version is outside bounds")
        durable: dict[str, NormalizedObservation] = {}
        for observation_id in window.candidate_observation_ids:
            observation = self.journal.get(observation_id)
            if (observation is None or observation.selector != window.selector or
                    observation.selector.conversation_kind is not ConversationKind.GROUP or
                    observation.is_self):
                raise InteractionValidationError("patrol candidate is not a durable claim-eligible observation")
            durable[observation_id] = observation
        claim = self.patrol_claims.claim(window, tuple(durable), claim_id,
                                         claim_epoch, lease_expires_at)
        try:
            decision = self.patrol_decisions.decide(claim, durable)
            decision.validate_against(claim, durable)
            return claim, decision
        except Exception:
            self.patrol_claims.release(claim, "DECISION_FAILED")
            raise

    def authorize_delivery(self, intent: DeliveryIntent, *, authority_granted: bool,
                           allowed_recipients: frozenset[str]) -> DeliveryIntent:
        if not authority_granted or intent.recipient_id not in allowed_recipients:
            raise InteractionValidationError("delivery authority or recipient denied")
        if any(target not in allowed_recipients for target in intent.mention_targets):
            raise InteractionValidationError("mention target is outside authority")
        validated = intent if intent.status is DeliveryStatus.VALIDATED else intent.transition(DeliveryStatus.VALIDATED)
        authorized = validated.transition(DeliveryStatus.AUTHORIZED)
        return self.delivery.save_intent(authorized) if self.delivery else authorized

    def reconcile_delivery(self, intent: DeliveryIntent, attempt: ProviderAttempt,
                           authoritative_receipt: ProviderReceipt | None) -> DeliveryIntent:
        """Resolve UNKNOWN only through RECONCILING; this method never dispatches or retries."""
        if attempt.delivery_intent_id != intent.delivery_intent_id:
            raise InteractionValidationError("reconciliation attempt does not bind intent")
        current = (intent.transition(DeliveryStatus.RECONCILING)
                   if intent.status is DeliveryStatus.UNKNOWN else intent)
        if current.status is not DeliveryStatus.RECONCILING:
            raise InteractionValidationError("delivery is not reconcilable")
        if authoritative_receipt is None or authoritative_receipt.outcome is ProviderOutcome.UNKNOWN:
            return self.delivery.save_intent(current) if self.delivery else current
        if (authoritative_receipt.effect_id != attempt.effect_id or
                authoritative_receipt.attempt_no != attempt.attempt_no):
            raise InteractionValidationError("authoritative receipt does not bind attempt")
        target = (DeliveryStatus.APPLIED if authoritative_receipt.outcome is ProviderOutcome.APPLIED
                  else DeliveryStatus.CONFIRMED_NOT_APPLIED)
        resolved = current.transition(target)
        if self.delivery is not None:
            self.delivery.save_receipt(authoritative_receipt)
            return self.delivery.save_intent(resolved)
        return resolved

    def record_normal_short(self, span: InteractionSpan) -> None:
        if self.health is not None:
            self.health.record_span(span)


class ChannelInteractionApiHandlers:
    """Typed handler export only; V5-D owns route registration and auth composition."""

    contracts = {
        "API-282": ("POST", "/api/channels/{channel_kind}/endpoints/{endpoint_id}/observations"),
        "API-283": ("GET", "/api/channel-admin/{channel_kind}/endpoints/{endpoint_id}/conversations/{conversation_kind}/{conversation_id}/observations"),
        "API-284": ("GET", "/api/channel-admin/{channel_kind}/endpoints/{endpoint_id}/conversations/{conversation_kind}/{conversation_id}/interaction-policy"),
        "API-285": ("PATCH", "/api/channel-admin/{channel_kind}/endpoints/{endpoint_id}/conversations/{conversation_kind}/{conversation_id}/interaction-policy"),
        "API-286": ("POST", "/api/channel-admin/{channel_kind}/endpoints/{endpoint_id}/conversations/{conversation_kind}/{conversation_id}/patrol:preview"),
        "API-287": ("POST", "/api/channel-admin/{channel_kind}/endpoints/{endpoint_id}/conversations/{conversation_kind}/{conversation_id}/patrol:enable"),
        "API-288": ("POST", "/api/channel-admin/{channel_kind}/endpoints/{endpoint_id}/conversations/{conversation_kind}/{conversation_id}/patrol:disable"),
        "API-289": ("GET", "/api/tasks/{task_id}/mailbox"),
        "API-290": ("POST", "/api/tasks/{task_id}/mailbox"),
        "API-291": ("GET", "/api/tasks/{task_id}/progress"),
        "API-292": ("GET", "/api/channels/{channel_kind}/endpoints/{endpoint_id}/delivery-intents/{delivery_intent_id}"),
        "API-293": ("POST", "/api/channels/{channel_kind}/endpoints/{endpoint_id}/delivery-intents/{delivery_intent_id}:cancel"),
        "API-294": ("GET", "/api/interaction-health"),
    }

    def __init__(self, service: ChannelInteractionService, *,
                 bindings: Mapping[str, Callable[..., Mapping[str, Any]]] | None = None) -> None:
        self.service = service
        self.bindings = dict(bindings or {})
        unknown = set(self.bindings).difference(self.contracts)
        if unknown:
            raise InteractionValidationError("interaction API binding is outside closed range")

    def readiness(self) -> Mapping[str, Any]:
        internally_bound = {"API-286"}
        missing = tuple(sorted(set(self.contracts).difference(self.bindings).difference(
            internally_bound)))
        return {"ready": not missing, "state": "READY" if not missing else "NOT_READY",
                "bound_count": len(self.contracts) - len(missing),
                "missing_contracts": missing}

    def _invoke(self, contract_id: str, **arguments: Any) -> dict[str, Any]:
        handler = self.bindings.get(contract_id)
        if handler is None:
            raise InteractionValidationError(f"{contract_id} typed owner binding is unavailable")
        value = handler(**arguments)
        if (type(value) is not dict or
                value.get("kind") != f"api_{contract_id[4:]}_result"):
            raise InteractionValidationError("interaction API binding returned invalid DTO")
        return dict(value)

    def api_282_observe(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-282", **arguments)

    def api_283_observations(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-283", **arguments)

    def api_284_policy(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-284", **arguments)

    def api_285_update_policy(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-285", **arguments)

    def api_286_patrol_preview(self, *, window: ObservationWindow, policy_version: int,
                               claim_id: str, claim_epoch: int, lease_expires_at: Any,
                               correlation_id: str) -> dict[str, Any]:
        _, decision = self.service.patrol_preview(
            window, policy_version=policy_version, claim_id=claim_id,
            claim_epoch=claim_epoch, lease_expires_at=lease_expires_at)
        return self.result(
            "API-286", decision.action, correlation_id,
            channel_kind=window.selector.channel_kind,
            endpoint_id=window.selector.endpoint_id,
            conversation_kind=window.selector.conversation_kind.value,
            conversation_id=window.selector.conversation_id)

    def api_287_enable_patrol(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-287", **arguments)

    def api_288_disable_patrol(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-288", **arguments)

    def api_289_mailbox(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-289", **arguments)

    def api_290_append_mailbox(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-290", **arguments)

    def api_291_progress(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-291", **arguments)

    def api_292_delivery(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-292", **arguments)

    def api_293_cancel_delivery(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-293", **arguments)

    def api_294_health(self, **arguments: Any) -> dict[str, Any]:
        return self._invoke("API-294", **arguments)

    @staticmethod
    def result(contract_id: str, state: str, correlation_id: str, **fields: Any) -> dict[str, Any]:
        if contract_id not in ChannelInteractionApiHandlers.contracts:
            raise InteractionValidationError("unknown interaction API")
        number = contract_id.removeprefix("API-")
        return {"kind": f"api_{number}_result", "version": 0, "state": state,
                "correlation_id": correlation_id, **fields}


def build_channel_interaction_handlers(**dependencies: Any) -> ChannelInteractionApiHandlers:
    bindings = dependencies.pop("api_bindings", None)
    return ChannelInteractionApiHandlers(
        ChannelInteractionService(**dependencies), bindings=bindings)
