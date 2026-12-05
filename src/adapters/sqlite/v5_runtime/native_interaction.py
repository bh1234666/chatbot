"""API282 adapter to the original native QQ admission; owns no task or queue."""
from __future__ import annotations

import json
from src.domain.interaction import (
    ConversationKind, InteractionValidationError,
    PolicyAction, ProtectedRawPayload,
)
from .production_interaction import NormalizedCallbackAdapter


class NativeObservationAdmission:
    def __init__(self, bundle, surfaces):
        self.bundle = bundle
        self.surfaces = surfaces
        self.store = surfaces.store
        self.owner_scope = bundle.owner_scope
        self.deployment_id = bundle.runtime.deployment_id

    def validate_observation(self, observation):
        selector = observation.selector
        if (observation.owner_scope != self.owner_scope
                or observation.deployment_id != self.deployment_id
                or selector.channel_kind != "qq"):
            raise InteractionValidationError("native observation admission binding differs")
        prefix = f"callback-raw:{selector.endpoint_id}:"
        if not observation.raw_ref.startswith(prefix):
            raise InteractionValidationError("native observation has no authenticated callback source")
        nonce_hash = observation.raw_ref[len(prefix):]
        protected = ProtectedRawPayload(observation.raw_ref, observation.payload_hash, "application/json")
        raw_owner = self.bundle.production_interaction.raw_payloads
        binding = raw_owner.callback_binding(protected)
        with self.store.connect() as connection:
            endpoint = connection.execute(
                "SELECT * FROM endpoints WHERE endpoint_id=? AND owner_scope=? AND kind='qq' "
                "AND LOWER(status) IN ('published','active','degraded')",
                (selector.endpoint_id, self.owner_scope)).fetchone()
            if endpoint is None:
                raise InteractionValidationError("native callback endpoint is unavailable")
            configuration = json.loads(endpoint["configuration_json"])
            key_id = str(configuration.get("callback_key_id") or configuration.get("callback_secret_purpose")
                         or f"qq:{selector.endpoint_id}:callback")
            auth = connection.execute(
                "SELECT request_hash FROM channel_callback_nonces WHERE deployment_id=? AND owner_scope=? "
                "AND endpoint_id=? AND key_id=? AND nonce_hash=? AND status='ACCEPTED'",
                (self.deployment_id, self.owner_scope, selector.endpoint_id, key_id, nonce_hash)).fetchone()
        if (auth is None or str(auth["request_hash"]).lower() != binding.get("callback_request_hash")
                or binding.get("callback_nonce_hash") != nonce_hash
                or binding.get("callback_key_id") != key_id
                or configuration.get("ingress_mode", "callback") != "callback"):
            raise InteractionValidationError("native callback authentication is unavailable")
        bot = str(configuration.get("bot_identity") or "")
        if not bot:
            raise InteractionValidationError("native callback bot identity is unavailable")
        raw = raw_owner.read_decoded(protected)
        canonical = NormalizedCallbackAdapter(endpoint_id=selector.endpoint_id, bot_identity=bot).normalize_protected(
            protected=protected, provider_bytes=raw, deployment_id=self.deployment_id, owner_scope=self.owner_scope)
        if canonical != observation:
            raise InteractionValidationError("native observation differs from its authenticated source")
        if selector.conversation_kind is ConversationKind.PRIVATE and selector.conversation_id != observation.participant_id:
            raise InteractionValidationError("private callback selector differs from its participant")
        payload = json.loads(raw)
        if payload.get("post_type") != "message":
            raise InteractionValidationError("native QQ callback requires original provider message bytes")
        return endpoint, configuration, payload, raw, nonce_hash

    def __call__(self, observation, decision):
        selector = observation.selector
        if (decision.observation_id != observation.observation_id
                or decision.conversation_scope != selector
                or decision.participant_scope.participant_id != observation.participant_id):
            raise InteractionValidationError("native policy decision binding differs")
        endpoint, configuration, payload, raw, nonce_hash = self.validate_observation(observation)
        policy = self.bundle.production_interaction.policy_owner.read(selector)
        if (0 if policy is None else policy.version) != decision.policy_version:
            raise InteractionValidationError("native observation policy changed before admission")
        active_input_permitted = (policy is not None and policy.participation_enabled
            and not observation.is_self and decision.action not in {PolicyAction.DENY, PolicyAction.ACK_ONLY})
        permitted = decision.action in {PolicyAction.ACTIVATE_NEW_TASK, PolicyAction.NEW_TASK,
            PolicyAction.APPEND_TASK, PolicyAction.STEER_TASK, PolicyAction.REPLACE_TASK, PolicyAction.CANCEL_TASK,
            PolicyAction.CONTROL_COMMAND}
        result = self.surfaces._accept_qq(endpoint, configuration, payload, raw, nonce_hash, "callback",
            observation_admission={"observation_id": observation.observation_id,
                "decision_id": decision.decision_id, "policy_version": decision.policy_version,
                "action": decision.action.value, "activation_permitted": permitted,
                "active_input_permitted": active_input_permitted})
        state = ("OBSERVED" if result.get("classification") else
                 "ACCEPTED" if permitted else decision.action.value)
        return {"state": state, "operation_id": result["handle_id"],
                "operation_ref": f"/api/qq/{selector.endpoint_id}/inbox/{result['handle_id']}"}


def bind_native_interaction(bundle, surfaces):
    bundle.production_interaction.coordinator._coordinator.observation_admission = NativeObservationAdmission(bundle, surfaces)

    from .native_patrol import NativePatrolComposer
    composer = NativePatrolComposer(bundle, surfaces.native_patrol_bridge)
    interaction = bundle.production_interaction
    interaction.policy_owner.require_patrol_definition = True
    interaction.native_patrol_composer = composer
    interaction.patrol_scheduler.decisions = composer
    interaction.patrol_delivery.composer = composer
    interaction.patrol_delivery.claims.native_intent_projection = composer.commit_authorization
