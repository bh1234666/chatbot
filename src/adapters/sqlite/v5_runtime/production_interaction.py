"""SQLite owner bridges for the C2 production InteractionCoordinator."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Mapping

from src.adapters.channel import DeterministicFeedbackCoordinator, DeterministicInteractionPolicy
from src.adapters.interaction_coordinator import (
    FeedbackScheduler, InteractionCoordinator, PatrolDeliveryCoordinator,
    PatrolScheduler,
)
from src.adapters.agent_runtime_coordinator import (
    BoundedTypedLLMMailboxClassifier, OwnerBackedActiveTaskIndex,
)
from src.application.agent_runtime import ProductionTaskMailboxClassifier
from src.adapters.qq.v5_interaction import QQInteractionAdapter
from src.adapters.qq.v5_production import PinnedQQEndpointRegistry
from src.domain.agent_runtime import (
    ActiveTaskBinding, AgentTask, DeterministicControlSignal,
    MailboxClassificationRequest, MailboxClassifierInput, ParticipantConversationKey,
    TaskMailboxItem, TaskState, canonical_hash as runtime_hash,
)
from src.domain.interaction import (
    ContextProjection, ContextScope, DeliveryIntent, InteractionPolicy,
    InteractionValidationError, NormalizedObservation, ObservationPart,
    ObservationPartKind, PinnedChannelEndpoint, PublicProgressFact,
    TaskMailboxMessage, canonical_hash,
)

from ._base import dumps, loads, parse_time
from .agent_runtime import SQLiteAgentRuntimeStore
from .interaction import (
    SQLiteDeliveryStore, SQLiteInteractionMailboxHandoff,
    SQLiteInteractionPolicyStore, SQLiteObservationJournal,
)
from .r3_preparation import SQLiteParticipantTaskIndex
from .r3_interaction_owners import (
    SQLiteCallbackAuthenticationOwner, SQLiteFeedbackDecisionStore,
    SQLiteFeedbackRateState, SQLitePatrolCandidateConsumer,
    SQLitePatrolDecisionStore, SQLiteProtectedRawPayloadOwner,
)


class NormalizedCallbackAdapter:
    """Pinned QQ decoder for protected provider bytes and legacy internal observations."""
    channel_kind = "qq"
    capabilities = frozenset({"normalized.callback", "mention.identity", "patrol.scheduler"})
    plugin_id="qq-normalized-callback";plugin_version="5.0.1"
    capability_fingerprint=hashlib.sha256("|".join(sorted(capabilities)).encode()).hexdigest()

    def __init__(self, *, endpoint_id: str, bot_identity: str) -> None:
        self.endpoint_id = endpoint_id
        self.bot_identity = bot_identity

    def classify_inbound(self, raw: Mapping[str, Any]) -> str:
        return "MESSAGE" if raw.get("event_type") else "NON_MESSAGE_META"

    def normalize_inbound(self, *, raw: Mapping[str, Any], deployment_id: str,
                          owner_scope: str, raw_ref: str, payload_hash: str,
                          authenticated: bool) -> NormalizedObservation:
        if not authenticated or self.classify_inbound(raw) != "MESSAGE":
            raise InteractionValidationError("authenticated normalized message is required")
        from src.domain.interaction import ConversationKind, ConversationSelector
        event_type = str(raw["event_type"]).lower()
        kind = ConversationKind.PRIVATE if "private" in event_type else ConversationKind.GROUP
        selector = ConversationSelector("qq", self.endpoint_id, kind,
                                        str(raw["conversation_id"]))
        parts = []
        for item in raw["parts"]:
            part_kind = ObservationPartKind(str(item["kind"]))
            parts.append(ObservationPart(
                part_kind, str(item["content_hash"]), text=item.get("text"),
                artifact_ref=item.get("artifact_ref"),
                opaque_kind=("provider_segment" if part_kind is ObservationPartKind.OPAQUE_UNTRUSTED else None),
                raw_ref=(raw_ref if part_kind is ObservationPartKind.OPAQUE_UNTRUSTED else None)))
        participant = str(raw["participant_id"])
        occurred = datetime.fromisoformat(str(raw["occurred_at"]).replace("Z", "+00:00"))
        return NormalizedObservation(
            observation_id=f"qq:{self.endpoint_id}:{raw['provider_message_id']}",
            deployment_id=deployment_id, owner_scope=owner_scope, selector=selector,
            participant_id=participant, is_self=participant == self.bot_identity,
            is_bot=participant == self.bot_identity,
            addressed_to=tuple(str(item) for item in raw["addressed_to"]),
            parts=tuple(parts), provider_message_id=str(raw["provider_message_id"]),
            occurred_at=occurred, raw_ref=raw_ref, payload_hash=payload_hash,
            participant_display_name=str(raw.get("participant_display_name") or "")[:200])

    def normalize_protected(self,*,protected:Any,provider_bytes:bytes,deployment_id:str,owner_scope:str)->NormalizedObservation:
        if hashlib.sha256(provider_bytes).hexdigest()!=protected.payload_hash:raise InteractionValidationError("protected callback bytes differ")
        raw = json.loads(provider_bytes.decode("utf-8"))
        from backend.qq_inbound_content import poke_notice, shared_cards, shared_card_text
        if poke_notice(raw):
            if str(raw.get('self_id') or '') != self.bot_identity:
                raise InteractionValidationError('OneBot callback bot identity differs')
            return QQInteractionAdapter(endpoint_id=self.endpoint_id, bot_identity=self.bot_identity).normalize_protected(
                protected=protected, provider_bytes=provider_bytes, deployment_id=deployment_id, owner_scope=owner_scope)
        if raw.get("post_type") == "message":
            from src.domain.interaction import ConversationKind, ConversationSelector
            sender = str(raw.get("user_id") or (raw.get("sender") or {}).get("user_id") or "")
            kind = ConversationKind(str(raw.get("message_type") or ""))
            conversation = str(raw.get("group_id") or "") if kind is ConversationKind.GROUP else sender
            parts, mentions = [], []
            segments = raw.get("message")
            if not isinstance(segments, list):
                segments = [{"type": "text", "data": {"text": str(raw.get("raw_message") or segments or "")}}]
            kinds = {"image": ObservationPartKind.IMAGE, "file": ObservationPartKind.FILE,
                     "record": ObservationPartKind.VOICE, "video": ObservationPartKind.VIDEO}
            for segment in segments:
                if not isinstance(segment, dict) or not isinstance(segment.get("data"), dict):
                    raise InteractionValidationError("OneBot message segment is invalid")
                name, data = segment.get("type"), segment["data"]
                digest = canonical_hash(data)
                if name == "text":
                    parts.append(ObservationPart(ObservationPartKind.TEXT, digest, text=str(data.get("text") or "")))
                elif name == "at":
                    mentions.append(str(data.get("qq") or ""))
                    parts.append(ObservationPart(ObservationPartKind.MENTION, digest, text=str(data.get("qq") or "")))
                elif name == "reply":
                    parts.append(ObservationPart(ObservationPartKind.REPLY, digest, text=str(data.get("id") or "")))
                elif name in kinds:
                    parts.append(ObservationPart(kinds[name], digest, artifact_ref=data.get("artifact_ref")))
                elif name in {'json', 'xml', 'share'}:
                    card = shared_cards({'message': [segment]})[0]
                    parts.append(ObservationPart(ObservationPartKind.OPAQUE_UNTRUSTED, digest,
                        text=shared_card_text(card), opaque_kind=name, raw_ref=protected.raw_ref))
                else:
                    parts.append(ObservationPart(ObservationPartKind.OPAQUE_UNTRUSTED, digest,
                        opaque_kind=str(name or "provider_segment"), raw_ref=protected.raw_ref))
            provider_id = str(raw.get("message_id") or "")
            occurred = datetime.fromtimestamp(float(raw["time"]), timezone.utc)
            display = raw.get("sender") if isinstance(raw.get("sender"), dict) else {}
            if str(raw.get("self_id") or "") != self.bot_identity:
                raise InteractionValidationError("OneBot callback bot identity differs")
            return NormalizedObservation(f"qq:{self.endpoint_id}:{provider_id}", deployment_id,
                owner_scope, ConversationSelector("qq", self.endpoint_id, kind, conversation), sender,
                sender == self.bot_identity, sender == self.bot_identity, tuple(mentions), tuple(parts),
                provider_id, occurred, protected.raw_ref, protected.payload_hash,
                participant_display_name=str(display.get("card") or display.get("nickname") or "")[:200])
        return self.normalize_inbound(raw=raw, deployment_id=deployment_id, owner_scope=owner_scope,
            raw_ref=protected.raw_ref, payload_hash=protected.payload_hash, authenticated=True)

    def render_delivery(self, intent: Any, attempt: Any) -> Mapping[str, Any]:
        raise InteractionValidationError("normalized callback adapter does not render delivery")

    def dispatch(self, command: Mapping[str, Any]) -> Any:
        raise InteractionValidationError("provider dispatch is outside callback adapter")

    def query_receipt(self, effect_id: str) -> Any:
        raise InteractionValidationError("provider receipt is outside callback adapter")


class SQLitePinnedQQEndpointOwner(PinnedQQEndpointRegistry):
    """Resolve the current published endpoint through its original durable owner."""
    def __init__(self, database_path, owner_scope):
        super().__init__()
        self.database_path, self.owner_scope = database_path, owner_scope

    def resolve_pinned(self, channel_kind, endpoint_id):
        if channel_kind != "qq":
            return None
        with sqlite3.connect(self.database_path) as connection:
            row = connection.execute("SELECT configuration_json FROM endpoints WHERE endpoint_id=? "
                "AND owner_scope=? AND kind='qq' AND LOWER(status) IN ('published','active','degraded')",
                (endpoint_id, self.owner_scope)).fetchone()
        if row is None:
            return None
        config = loads(row[0])
        bot = str(config.get("bot_identity") or "")
        if not bot:
            return None
        adapter = NormalizedCallbackAdapter(endpoint_id=endpoint_id, bot_identity=bot)
        pinned = PinnedChannelEndpoint("qq", endpoint_id, bot, adapter.plugin_id,
            adapter.plugin_version, adapter.capability_fingerprint, True)
        return pinned, adapter

    def readiness(self, channel_kind, endpoint_id):
        return "READY" if self.resolve_pinned(channel_kind, endpoint_id) is not None else "NOT_READY"

    def identity_readiness(self):
        with sqlite3.connect(self.database_path) as connection:
            rows = connection.execute("SELECT endpoint_id,configuration_json FROM endpoints WHERE owner_scope=? "
                "AND kind='qq' AND LOWER(status) IN ('published','active','degraded')", (self.owner_scope,)).fetchall()
        missing = tuple(str(row[0]) for row in rows if not loads(row[1]).get("bot_identity"))
        return {"pinned_endpoint_count": len(rows) - len(missing), "missing_bot_identity": missing}


class SQLitePolicyOwner:
    def __init__(self, store: SQLiteInteractionPolicyStore,
                 database_path: Path, deployment_id: str, owner_scope: str) -> None:
        self.store = store
        self.database_path = database_path
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope

    def patrol_definition_valid(self, policy, selector, *, connection=None):
        if connection is None:
            with sqlite3.connect(self.database_path) as db:
                db.row_factory = sqlite3.Row
                return self.patrol_definition_valid(policy, selector, connection=db)
        binding = self.store.patrol_definition_binding(selector, policy.version, connection=connection)
        if binding is None:
            return not getattr(self, "require_patrol_definition", False)
        from backend.standard import StandardServices
        from backend.domain import DomainFault
        try:
            # Some caller-owned policy transactions use SQLite's tuple row factory.
            prior_factory = connection.row_factory
            connection.row_factory = sqlite3.Row
            try:
                current = StandardServices.resolve_patrol_definition(connection,
                    owner_scope=self.owner_scope, reference=binding["reference"],
                    selector={"channel_kind": selector.channel_kind, "endpoint_id": selector.endpoint_id,
                              "conversation_kind": selector.conversation_kind.value,
                              "conversation_id": selector.conversation_id})
            finally:
                connection.row_factory = prior_factory
            return current == binding
        except (DomainFault, ValueError, KeyError, TypeError):
            return False

    def set_patrol_enabled(self, selector, *, expected_version, enabled, definition_ref=None):
        """Validate definition and commit the original policy and binding together."""
        from backend.standard import StandardServices
        from backend.domain import DomainFault
        with self.store.transaction() as connection:
            row = connection.execute("SELECT policy_json FROM interaction_policies WHERE deployment_id=? "
                "AND owner_scope=? AND channel_kind=? AND endpoint_id=? AND conversation_kind=? AND conversation_id=?",
                (self.deployment_id,self.owner_scope,selector.channel_kind,selector.endpoint_id,
                 selector.conversation_kind.value,selector.conversation_id)).fetchone()
            policy = InteractionPolicy(**loads(row[0])) if row else InteractionPolicy(version=0)
            if policy.version != expected_version:
                raise DomainFault(409,"VERSION_CONFLICT","conflict","Interaction policy version is stale")
            binding = None
            if enabled:
                binding = StandardServices.resolve_patrol_definition(connection, owner_scope=self.owner_scope,
                    reference=definition_ref, selector={"channel_kind":selector.channel_kind,
                    "endpoint_id":selector.endpoint_id,"conversation_kind":selector.conversation_kind.value,
                    "conversation_id":selector.conversation_id})
            return self.store.save(selector, replace(policy, version=expected_version+1,
                patrol_enabled=enabled, proactive_authority=False), connection=connection, patrol_definition=binding)

    def _dynamic(self, policy: InteractionPolicy, selector: Any, *, connection=None,
                 reserved_intent_id: str | None = None) -> InteractionPolicy:
        if connection is None:
            with sqlite3.connect(self.database_path) as current:
                return self._dynamic(policy, selector, connection=current,
                                     reserved_intent_id=reserved_intent_id)
        if not self.patrol_definition_valid(policy, selector, connection=connection):
            policy = replace(policy, patrol_enabled=False)
        now = datetime.now(timezone.utc)
        last_message = connection.execute(
                "SELECT MAX(occurred_at) FROM channel_observations WHERE deployment_id=? AND owner_scope=? "
                "AND endpoint_id=? AND conversation_kind=? AND conversation_id=?",
                (self.deployment_id, self.owner_scope, selector.endpoint_id,
                 selector.conversation_kind.value,
                 selector.conversation_id)).fetchone()[0]
        last_delivery = connection.execute(
                "SELECT MAX(updated_at) FROM delivery_intents WHERE deployment_id=? AND owner_scope=? "
                "AND endpoint_id=? AND (? IS NULL OR delivery_intent_id<>?)", (self.deployment_id, self.owner_scope,
                    selector.endpoint_id, reserved_intent_id, reserved_intent_id)).fetchone()[0]
        today = now.astimezone(timezone.utc).date().isoformat()
        sent_today = int(connection.execute(
                "SELECT COUNT(*) FROM delivery_intents WHERE deployment_id=? AND owner_scope=? "
                "AND endpoint_id=? "
                "AND status IN ('AUTHORIZED','QUEUED','CLAIMED','DISPATCHED','APPLIED','UNKNOWN','RECONCILING') AND updated_at>=? "
                "AND (? IS NULL OR delivery_intent_id<>?)",
                (self.deployment_id, self.owner_scope, selector.endpoint_id,
                 today, reserved_intent_id, reserved_intent_id)).fetchone()[0])
        grants = connection.execute(
                "SELECT selector_json FROM resource_grants WHERE owner_scope=? "
                "AND capability='interaction.patrol' AND status='ACTIVE' "
                "ORDER BY issued_at DESC LIMIT 32", (self.owner_scope,)).fetchall()
        message_time = parse_time(last_message)
        delivery_time = parse_time(last_delivery)
        quiet = (message_time is None or
                 (now - message_time.astimezone(timezone.utc)).total_seconds() >= policy.quiet_window_seconds)
        cooldown = (delivery_time is None or
                    (now - delivery_time.astimezone(timezone.utc)).total_seconds() >= policy.cooldown_seconds)
        proactive = any(
            (lambda value: value.get("endpoint_id") in {None, selector.endpoint_id}
             and value.get("conversation_id") in {None, selector.conversation_id})(loads(row[0]))
            for row in grants)
        return replace(policy, quiet_window_satisfied=quiet,
                       cooldown_satisfied=cooldown,
                       quota_available=sent_today < policy.daily_limit,
                       proactive_authority=proactive)

    def read(self, selector: Any) -> InteractionPolicy | None:
        policy = self.store.get(selector)
        return None if policy is None else self._dynamic(policy, selector)

    def read_reserved_patrol(self, selector, *, intent_id, claim_id, decision_id,
                             connection) -> InteractionPolicy | None:
        """Recheck one settled reservation without counting its own allocation twice.

        All other reservations, current grants, policy switches, and quiet time
        remain authoritative. Caller flags alone never qualify an exclusion.
        """
        from src.domain.interaction import DeliveryStatus, ReplyMentionDecision
        from .production_ports import SQLitePatrolClaims
        row = connection.execute('SELECT * FROM delivery_intents WHERE delivery_intent_id=? '
            'AND deployment_id=? AND owner_scope=?', (intent_id,self.deployment_id,self.owner_scope)).fetchone()
        if row is None:
            raise InteractionValidationError('patrol reservation is unavailable')
        intent = SQLiteDeliveryStore._intent(row)
        claims = SQLitePatrolClaims(self.database_path,self.deployment_id,self.owner_scope)
        claim_row = claims._row(connection,claim_id)
        decision_row = connection.execute('SELECT * FROM reply_mention_decisions WHERE decision_id=? '
            'AND claim_id=?', (decision_id,claim_id)).fetchone()
        if (intent.status is not DeliveryStatus.AUTHORIZED or intent.authority_mode!='PROACTIVE_GRANT'
                or intent.selector!=selector or intent.claim_id!=claim_id or intent.decision_id!=decision_id
                or claim_row is None or claim_row['status']!='COMPLETED' or decision_row is None):
            raise InteractionValidationError('patrol reservation binding differs')
        claim = claims._claim_value(claim_row)
        decision = ReplyMentionDecision(**{name:decision_row[name] for name in (
            'decision_id','claim_id','action','reason_code','confidence','target_observation_id','target_participant_id')})
        if (claim.selector!=selector or decision.action!='REPLY'
                or intent.target_observation_id!=decision.target_observation_id
                or intent.target_participant_id!=decision.target_participant_id
                or not claims.completed_intent(claim,decision,intent_id,connection=connection)):
            raise InteractionValidationError('patrol reservation has no original settlement')
        policy_row=connection.execute('SELECT policy_json,status FROM interaction_policies WHERE deployment_id=? '
            'AND owner_scope=? AND channel_kind=? AND endpoint_id=? AND conversation_kind=? AND conversation_id=?',
            (self.deployment_id,self.owner_scope,selector.channel_kind,selector.endpoint_id,
             selector.conversation_kind.value,selector.conversation_id)).fetchone()
        if policy_row is None or policy_row['status']!='ACTIVE':return None
        return self._dynamic(InteractionPolicy(**loads(policy_row['policy_json'])),selector,
            connection=connection,reserved_intent_id=intent_id)

    def compare_and_swap(self, selector: Any, expected_version: int,
                         policy: InteractionPolicy) -> InteractionPolicy:
        current = self.store.get(selector)
        actual = 0 if current is None else current.version
        if actual != expected_version or policy.version != expected_version + 1:
            raise InteractionValidationError("interaction policy version conflict")
        if policy.patrol_enabled and not self.patrol_definition_valid(current or policy, selector):
            from backend.domain import DomainFault
            raise DomainFault(422, "POLICY_DENIED", "policy", "Enable patrol through a published definition binding")
        # OPERATOR+CSRF route authority is consumed here as the durable proactive grant.
        configured = replace(policy, proactive_authority=False,
                             quiet_window_seconds=max(policy.quiet_window_seconds, 1))
        return self.store.save(selector, configured)

    def current_patrol_grant(self, selector: Any) -> str | None:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            rows = connection.execute(
                "SELECT grant_id,selector_json FROM resource_grants WHERE owner_scope=? "
                "AND capability='interaction.patrol' AND status='ACTIVE' "
                "ORDER BY issued_at DESC LIMIT 32", (self.owner_scope,)).fetchall()
        finally:
            connection.close()
        for grant_id, selector_json in rows:
            value = loads(selector_json)
            if (value.get("endpoint_id") in {None, selector.endpoint_id}
                    and value.get("conversation_id") in {None, selector.conversation_id}):
                return str(grant_id)
        return None


class PatrolFinalGateDelivery:
    def __init__(self, store: SQLiteDeliveryStore,
                 policies: SQLitePolicyOwner) -> None:
        self.store = store
        self.policies = policies

    def save_intent(self, intent: DeliveryIntent) -> DeliveryIntent:
        if intent.authority_mode == "PROACTIVE_GRANT":
            grant_id = self.policies.current_patrol_grant(intent.selector)
            if grant_id is None:
                raise InteractionValidationError("patrol grant is unavailable at final gate")
            intent = replace(intent, policy_ref=f"patrol-grant:{grant_id}")
        return self.store.save_intent(intent)


class ProductionMailboxDecisionModel:
    def __init__(self, model: Any) -> None:
        self.model = model

    def classify(self, value: MailboxClassifierInput) -> Mapping[str, Any]:
        if not getattr(self.model, "configured", False):
            raise InteractionValidationError("mailbox classifier model is unavailable")
        result = self.model.complete([
            {"role": "system", "content": "Classify the follow-up as exactly one of APPEND, STEER, REPLACE, CANCEL, NEW_WORK, ACK. Return JSON intent, reason_code, confidence."},
            {"role": "user", "content": dumps({"observation_id": value.observation_id,
                                                "content_ref": value.content_ref,
                                                "active_task_id": value.active_task_id,
                                                "allowed_intents": value.allowed_intents,
                                                "facts": value.facts})},
        ], [], audit_context={"operation_id": value.active_task_id})
        try:
            parsed = json.loads(str(result.get("content") or ""))
        except (ValueError, TypeError, json.JSONDecodeError) as error:
            raise InteractionValidationError("mailbox classifier output is invalid") from error
        return parsed


class SQLiteRuntimeInteractionBridge:
    def __init__(self, database_path: Path, *, deployment_id: str, owner_scope: str,
                 runtime: SQLiteAgentRuntimeStore,
                 active_index: OwnerBackedActiveTaskIndex,
                 mailbox_classifier: ProductionTaskMailboxClassifier,
                 start_from_observation: Callable[[NormalizedObservation,
                                                   tuple[ContextProjection, ...]], Mapping[str, Any]]) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope
        self.runtime = runtime
        self.active_index = active_index
        self.mailbox_classifier = mailbox_classifier
        self.start_from_observation = start_from_observation
        self.handoff = SQLiteInteractionMailboxHandoff(
            database_path, deployment_id=deployment_id, owner_scope=owner_scope)

    def active_task_for(self, scope: ContextScope) -> Mapping[str, Any] | None:
        if scope.participant_id is None:
            return None
        key = ParticipantConversationKey(
            self.deployment_id, self.owner_scope, scope.selector.channel_kind,
            scope.selector.endpoint_id, scope.selector.conversation_kind.value,
            scope.selector.conversation_id, scope.participant_id)
        active = self.active_index.find_active_task(key)
        if active is None:
            return None
        return {"task_id": active.task_id, "goal_revision": active.goal_revision,
                "task_revision": active.task_revision,
                "activation_epoch": active.activation_epoch,
                "lease_epoch": active.lease_epoch,
                "fencing_token": active.fencing_token,
                "mailbox_watermark": active.next_queue_sequence - 1,
                "participant_key": key.as_mapping()}

    def activate_from_observation(self, observation: NormalizedObservation,
                                  projections: tuple[ContextProjection, ...]) -> Mapping[str, Any]:
        result = dict(self.start_from_observation(observation, projections))
        task = self.runtime.read_task(str(result["task_id"]))
        if task is None:
            raise InteractionValidationError("activated task is unavailable")
        key = ParticipantConversationKey(
            self.deployment_id, self.owner_scope,
            observation.selector.channel_kind, observation.selector.endpoint_id,
            observation.selector.conversation_kind.value,
            observation.selector.conversation_id, observation.participant_id)
        self.active_index.bind_active_task(ActiveTaskBinding(
            key, task.task_id, task.goal_revision, task.version,
            task.activation_epoch, task.lease_epoch, task.fencing_token,
            task.mailbox_watermark + 1))
        return result

    def enqueue_mailbox(self, task: Mapping[str, Any],
                        message: TaskMailboxMessage) -> Mapping[str, Any]:
        key = ParticipantConversationKey.from_mapping(dict(task["participant_key"]))
        signal = {
            "APPEND_CONTEXT": DeterministicControlSignal.APPEND,
            "STEER_GOAL": DeterministicControlSignal.STEER,
            "REPLACE_CONSTRAINTS": DeterministicControlSignal.REPLACE,
            "CANCEL": DeterministicControlSignal.CANCEL,
            "NEW_TASK": DeterministicControlSignal.NEW_WORK,
            "ACK_ONLY": DeterministicControlSignal.ACK,
        }[message.classification.value]
        request = MailboxClassificationRequest(
            participant_key=key, observation_id=message.observation_id,
            content_ref=message.content_ref,
            payload_hash=runtime_hash(message.to_agent_runtime_item()),
            client_message_id=message.mailbox_message_id,
            normalized_control_signals=(signal,))
        outcome = self.mailbox_classifier.classify_and_enqueue(request)
        return {"mailbox_item_id": outcome.item.mailbox_item_id,
                "status": outcome.item.status,
                "classification": outcome.classified.classification.value}


class SQLiteContextProjectionOwner:
    def __init__(self, database_path: Path, owner_scope: str) -> None:
        self.database_path = database_path
        self.owner_scope = owner_scope

    def append(self, projection: ContextProjection) -> ContextProjection:
        identity = f"context:{canonical_hash(projection)}"
        now = datetime.now(timezone.utc).isoformat()
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                "INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(memory_id) DO NOTHING",
                (identity, self.owner_scope, 1, "ACTIVE", "context_projection",
                 projection.source_ref, dumps({"payload_hash": projection.payload_hash}),
                 dumps(projection), now, now))
            connection.commit()
        finally:
            connection.close()
        return projection


class SQLitePatrolCandidateOwner:
    def __init__(self, database_path: Path, deployment_id: str, owner_scope: str) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope

    def enqueue_candidate(self, observation: NormalizedObservation,
                          policy_version: int) -> Mapping[str, Any]:
        identity = f"candidate:{observation.observation_id}"
        now = datetime.now(timezone.utc)
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                "INSERT INTO observation_claims VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(claim_id) DO NOTHING",
                (identity, self.deployment_id, self.owner_scope,
                 observation.selector.channel_kind, observation.selector.endpoint_id,
                 observation.selector.conversation_kind.value,
                 observation.selector.conversation_id, 0, "CANDIDATE",
                 dumps((observation.observation_id,)),
                 (now + timedelta(minutes=5)).isoformat(), now.isoformat(), now.isoformat()))
            connection.commit()
        finally:
            connection.close()
        return {"candidate_id": identity, "status": "QUEUED",
                "observation_id": observation.observation_id}


class ControlFeedbackAuthority:
    def __init__(self, database_path: Path, control: Any, owner_scope: str,
                 principal_resolver: Callable[[str, str], Any]) -> None:
        self.database_path = database_path
        self.control = control
        self.owner_scope = owner_scope
        self.principal_resolver = principal_resolver

    def authorize_feedback(self, fact: PublicProgressFact, selector: Any,
                           recipient_id: str,
                           policy: InteractionPolicy) -> tuple[bool, str]:
        allowed = (policy.feedback_enabled and fact.task_id and recipient_id
                   and policy.feedback_mode in {"milestones", "social"})
        if not allowed:
            return False, "feedback-denied"
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            rows = connection.execute(
                "SELECT grant_id,selector_json FROM resource_grants WHERE owner_scope=? "
                "AND capability='interaction.feedback' AND status='ACTIVE' "
                "ORDER BY issued_at DESC LIMIT 32", (self.owner_scope,)).fetchall()
        finally:
            connection.close()
        for grant_id, selector_json in rows:
            grant_selector = loads(selector_json)
            if (grant_selector.get("task_id") in {None, fact.task_id}
                    and grant_selector.get("endpoint_id") in {None, selector.endpoint_id}
                    and grant_selector.get("recipient_id") in {None, recipient_id}):
                return True, f"feedback-grant:{grant_id}"
        return False, "feedback-grant-unavailable"


class ProductionInteractionCoordinator:
    """D-owned public-schema bridge over the sealed C2 coordinator."""

    def __init__(self, coordinator: InteractionCoordinator, *, deployment_id: str,
                 owner_scope: str, endpoints: PinnedQQEndpointRegistry,
                 raw_payloads: SQLiteProtectedRawPayloadOwner) -> None:
        self._coordinator = coordinator
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope
        self.endpoints = endpoints
        self.raw_payloads = raw_payloads

    def api_282_observe(self, **arguments: Any) -> dict[str, Any]:
        if "command" in arguments:
            return self._coordinator.api_282_observe(**arguments)
        channel_kind = str(arguments["channel_kind"])
        endpoint_id = str(arguments["endpoint_id"])
        if (str(arguments["deployment_id"]) != self.deployment_id or
                str(arguments["owner_scope"]) != self.owner_scope):
            raise InteractionValidationError("callback deployment or owner differs")
        resolved = self.endpoints.resolve_pinned(channel_kind, endpoint_id)
        if resolved is None:
            raise InteractionValidationError("pinned callback endpoint is unavailable")
        endpoint, adapter = resolved
        raw_ref = str(arguments["raw_ref"])
        payload_hash = str(arguments["payload_hash"]).lower()
        raw = self.raw_payloads.read_staged(
            endpoint_id=endpoint_id, raw_ref=raw_ref, payload_hash=payload_hash)
        observation = adapter.normalize_inbound(
            raw=raw, deployment_id=self.deployment_id, owner_scope=self.owner_scope,
            raw_ref=raw_ref, payload_hash=payload_hash, authenticated=True)
        return self._coordinator.observe_normalized(
            observation, endpoint=endpoint,
            correlation_id=str(arguments["correlation_id"]))

    def api_285_update_policy(self, *, selector: Any, expected_policy_version: int,
                              policy_input: Mapping[str, Any],
                              correlation_id: str) -> dict[str, Any]:
        internal = dict(policy_input)
        internal.setdefault("quiet_window_satisfied", True)
        internal.setdefault("cooldown_satisfied", True)
        internal.setdefault("quota_available", int(internal.get("daily_limit", 0)) > 0)
        internal["proactive_authority"] = (
            internal.get("reply_mode") == "patrol"
            and internal.get("patrol_enabled") is True)
        return self._coordinator.api_285_update_policy(
            selector=selector, expected_policy_version=expected_policy_version,
            policy_input=internal, correlation_id=correlation_id)

    def api_286_preview(self, **arguments: Any) -> dict[str, Any]:
        return self._coordinator.api_286_preview(**arguments)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._coordinator, name)


class ProductionInteractionComposition:
    def __init__(self, *, coordinator: ProductionInteractionCoordinator,
                 endpoints: PinnedQQEndpointRegistry, policy_owner: SQLitePolicyOwner,
                 raw_payloads: SQLiteProtectedRawPayloadOwner,
                 participant_records: SQLiteParticipantTaskIndex,
                 mailbox_classifier: ProductionTaskMailboxClassifier,
                 patrol_candidate_consumer: SQLitePatrolCandidateConsumer,
                 patrol_scheduler: PatrolScheduler,
                 patrol_delivery: PatrolDeliveryCoordinator,
                 feedback_scheduler: FeedbackScheduler,
                 feedback_decisions: SQLiteFeedbackDecisionStore,
                 feedback_rate: SQLiteFeedbackRateState,
                 readiness: Mapping[str, Any]) -> None:
        self.coordinator = coordinator
        self.endpoints = endpoints
        self.policy_owner = policy_owner
        self.raw_payloads = raw_payloads
        self.participant_records = participant_records
        self.mailbox_classifier = mailbox_classifier
        self.patrol_candidate_consumer = patrol_candidate_consumer
        self.patrol_scheduler = patrol_scheduler
        self.patrol_delivery = patrol_delivery
        self.feedback_scheduler = feedback_scheduler
        self.feedback_decisions = feedback_decisions
        self.feedback_rate = feedback_rate
        self._readiness = dict(readiness)

    @property
    def readiness(self):
        identity = self.endpoints.identity_readiness()
        ready = (identity["pinned_endpoint_count"] > 0 and not identity["missing_bot_identity"]
                 and not self._readiness.get("missing_ports"))
        return {**self._readiness, **identity, "ready": ready, "state": "READY" if ready else "NOT_READY"}


def build_production_interaction_composition(
        database_path: Path, *, deployment_id: str, owner_scope: str,
        runtime: SQLiteAgentRuntimeStore, observations: SQLiteObservationJournal,
        policies: SQLiteInteractionPolicyStore, deliveries: SQLiteDeliveryStore,
        patrol_claims: Any, patrol_decisions: Any,
        message_composer: Any,
        control: Any, principal_resolver: Callable[[str, str], Any],
        model: Any,
        start_from_observation: Callable[[NormalizedObservation,
                                         tuple[ContextProjection, ...]], Mapping[str, Any]]) -> ProductionInteractionComposition:
    endpoints = SQLitePinnedQQEndpointOwner(database_path, owner_scope)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT endpoint_id,configuration_json,status FROM endpoints WHERE owner_scope=? "
            "AND kind='qq' AND LOWER(status) IN ('published','active','degraded')",
            (owner_scope,)).fetchall()
    finally:
        connection.close()
    missing_identity = []
    for row in rows:
        config = loads(row["configuration_json"])
        bot_identity = str(config.get("bot_identity") or "")
        if not bot_identity:
            missing_identity.append(str(row["endpoint_id"])); continue
        adapter = NormalizedCallbackAdapter(endpoint_id=str(row["endpoint_id"]),
                                       bot_identity=bot_identity)
        endpoints.register(PinnedChannelEndpoint(
            "qq", str(row["endpoint_id"]), bot_identity,
            adapter.plugin_id, adapter.plugin_version,
            adapter.capability_fingerprint, True),
            adapter)  # structural ChannelAdapterPort
    policy_owner = SQLitePolicyOwner(policies, database_path, deployment_id, owner_scope)
    policy_decision_owner = DeterministicInteractionPolicy()
    context_owner = SQLiteContextProjectionOwner(database_path, owner_scope)
    candidate_owner = SQLitePatrolCandidateOwner(database_path, deployment_id, owner_scope)
    feedback_owner = DeterministicFeedbackCoordinator()
    feedback_authority = ControlFeedbackAuthority(database_path, control, owner_scope,
                                                  principal_resolver)
    participant_records = SQLiteParticipantTaskIndex(
        database_path, deployment_id=deployment_id, owner_scope=owner_scope)
    active_index = OwnerBackedActiveTaskIndex(participant_records)
    mailbox_classifier = ProductionTaskMailboxClassifier(
        active_tasks=active_index,
        llm_classifier=BoundedTypedLLMMailboxClassifier(
            ProductionMailboxDecisionModel(model)), mailbox=runtime)
    callback_auth = SQLiteCallbackAuthenticationOwner(
        deployment_id=deployment_id, owner_scope=owner_scope)
    raw_payloads = SQLiteProtectedRawPayloadOwner(
        database_path, owner_scope=owner_scope)
    runtime_bridge = SQLiteRuntimeInteractionBridge(
        database_path, deployment_id=deployment_id, owner_scope=owner_scope,
        runtime=runtime, active_index=active_index,
        mailbox_classifier=mailbox_classifier,
        start_from_observation=start_from_observation)
    patrol_candidate_consumer = SQLitePatrolCandidateConsumer(
        database_path, deployment_id=deployment_id, owner_scope=owner_scope)
    patrol_decision_store = SQLitePatrolDecisionStore(
        database_path, deployment_id=deployment_id, owner_scope=owner_scope)
    feedback_rate = SQLiteFeedbackRateState(database_path, owner_scope=owner_scope)
    feedback_decisions = SQLiteFeedbackDecisionStore(database_path)
    patrol_scheduler = PatrolScheduler(
        candidates=patrol_candidate_consumer, claims=patrol_claims,
        decisions=patrol_decisions, decision_store=patrol_decision_store,
        journal=observations, policy_decisions=policy_decision_owner,
        policies=policy_owner)
    patrol_delivery = PatrolDeliveryCoordinator(
        policies=policy_owner, journal=observations,
        composer=message_composer, claims=patrol_claims)
    feedback_scheduler = FeedbackScheduler(
        policies=policy_owner, coordinator=feedback_owner,
        rate_state=feedback_rate, decision_store=feedback_decisions,
        authority=feedback_authority, delivery=deliveries)
    coordinator = InteractionCoordinator(
        endpoints=endpoints, raw_payloads=raw_payloads,
        journal=observations, policies=policy_owner,
        policy_decisions=policy_decision_owner, runtime=runtime_bridge,
        contexts=context_owner, patrol_candidates=candidate_owner,
        patrol_claims=patrol_claims, patrol_decisions=patrol_decisions,
        feedback=feedback_owner, feedback_authority=feedback_authority,
        delivery=deliveries)
    required = (
        ("endpoints", endpoints, ("resolve_pinned",)),
        ("callback_auth", callback_auth, ("authenticate",)),
        ("raw_payloads", raw_payloads, ("read_authenticated",)),
        ("observations", observations, ("append", "list_conversation")),
        ("policies", policy_owner, ("read", "compare_and_swap", "current_patrol_grant")),
        ("policy_decisions", policy_decision_owner, ("evaluate_observation",)),
        ("runtime", runtime_bridge, ("active_task_for", "activate_from_observation", "enqueue_mailbox")),
        ("participant_records", participant_records, ("get_exact", "put_exact", "delete_exact")),
        ("mailbox_classifier", mailbox_classifier, ("classify_and_enqueue",)),
        ("contexts", context_owner, ("append",)),
        ("patrol_candidates", candidate_owner, ("enqueue_candidate",)),
        ("candidate_consumer", patrol_candidate_consumer, ("claim_window",)),
        ("patrol_claims", patrol_claims, ("claim",)),
        ("patrol_decisions", patrol_decisions, ("decide",)),
        ("patrol_decision_store", patrol_decision_store, ("append_decision",)),
        ("patrol_scheduler", patrol_scheduler, ("consume",)),
        ("patrol_delivery", patrol_delivery, ("create_authorized_intent",)),
        ("feedback", feedback_owner, ("consider",)),
        ("feedback_authority", feedback_authority, ("authorize_feedback",)),
        ("feedback_rate", feedback_rate, ("read", "record")),
        ("feedback_decisions", feedback_decisions, ("append",)),
        ("feedback_scheduler", feedback_scheduler, ("consume",)),
        ("deliveries", deliveries, ("save_intent",)),
    )
    missing_ports = tuple(name for name, instance, methods in required
                          if instance is None
                          or any(not callable(getattr(instance, method, None)) for method in methods))
    ready = bool(rows) and not missing_identity and not missing_ports
    readiness = {"ready": ready,
                 "state": "READY" if ready else "NOT_READY",
                 "pinned_endpoint_count": len(rows) - len(missing_identity),
                 "missing_bot_identity": tuple(missing_identity),
                 "required_ports_bound": len(required) - len(missing_ports),
                 "missing_ports": missing_ports, "provider_effect_count": 0}
    return ProductionInteractionComposition(
        coordinator=ProductionInteractionCoordinator(
            coordinator, deployment_id=deployment_id, owner_scope=owner_scope,
            endpoints=endpoints, raw_payloads=raw_payloads),
        endpoints=endpoints, policy_owner=policy_owner,
        raw_payloads=raw_payloads, participant_records=participant_records,
        mailbox_classifier=mailbox_classifier, patrol_scheduler=patrol_scheduler,
        patrol_candidate_consumer=patrol_candidate_consumer,
        patrol_delivery=patrol_delivery, feedback_scheduler=feedback_scheduler,
        feedback_decisions=feedback_decisions, feedback_rate=feedback_rate,
        readiness=readiness)


__all__ = ["NormalizedCallbackAdapter", "ProductionInteractionComposition",
           "ProductionInteractionCoordinator",
           "SQLiteContextProjectionOwner", "ControlFeedbackAuthority",
           "SQLitePatrolCandidateOwner", "SQLitePolicyOwner",
           "SQLiteRuntimeInteractionBridge", "build_production_interaction_composition"]
