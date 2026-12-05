"""MIG-0004 channel interaction persistence and atomic mailbox handoff."""

from __future__ import annotations

from dataclasses import replace

from datetime import datetime, timezone
from contextlib import nullcontext
import hashlib
import sqlite3
from typing import Any, Mapping

from src.domain.agent_runtime import TaskMailboxItem, canonical_hash as runtime_hash
from src.domain.interaction import (
    ConversationKind, ConversationSelector, DeliveryIntent, DeliveryStatus,
    InteractionHealth, InteractionPolicy, InteractionSpan, InteractionValidationError,
    NormalizedObservation, ObservationPart, ObservationPartKind, ProviderAttempt,
    ProviderOutcome, ProviderReceipt,
)

from ._base import SQLiteScope, dumps, loads, parse_time
from .agent_runtime import SQLiteAgentRuntimeStore


def _part(value: Mapping[str, Any]) -> ObservationPart:
    return ObservationPart(kind=ObservationPartKind(value["kind"]),
                           content_hash=value["content_hash"], text=value.get("text"),
                           artifact_ref=value.get("artifact_ref"),
                           opaque_kind=value.get("opaque_kind"), raw_ref=value.get("raw_ref"))


def _selector(value: Mapping[str, Any]) -> ConversationSelector:
    return ConversationSelector(channel_kind=value["channel_kind"], endpoint_id=value["endpoint_id"],
                                conversation_kind=ConversationKind(value["conversation_kind"]),
                                conversation_id=value["conversation_id"])


def _observation(row: sqlite3.Row) -> NormalizedObservation:
    parts_envelope = loads(row["parts_json"])
    if isinstance(parts_envelope, list):
        parts_envelope = {"parts": parts_envelope, "is_bot": False}
    return NormalizedObservation(
        observation_id=row["observation_id"], deployment_id=row["deployment_id"],
        owner_scope=row["owner_scope"],
        selector=ConversationSelector(channel_kind=row["channel_kind"],
                                      endpoint_id=row["endpoint_id"],
                                      conversation_kind=ConversationKind(row["conversation_kind"]),
                                      conversation_id=row["conversation_id"]),
        participant_id=row["participant_id"], is_self=bool(row["is_self"]),
        is_bot=bool(parts_envelope.get("is_bot", False)),
        addressed_to=tuple(loads(row["addressed_to_json"])),
        parts=tuple(_part(item) for item in parts_envelope["parts"]),
        provider_message_id=row["provider_message_id"], occurred_at=parse_time(row["occurred_at"]),
        raw_ref=row["raw_ref"], payload_hash=row["payload_hash"],
        participant_display_name=parts_envelope.get("participant_display_name"))


class SQLiteObservationJournal(SQLiteScope):
    def _append_with(self, connection: sqlite3.Connection,
                     observation: NormalizedObservation) -> NormalizedObservation:
        if observation.deployment_id != self.deployment_id or observation.owner_scope != self.owner_scope:
            raise InteractionValidationError("observation scope mismatch")
        prior = connection.execute(
            "SELECT * FROM channel_observations WHERE deployment_id=? AND owner_scope=? "
            "AND endpoint_id=? AND provider_message_id=?",
            (self.deployment_id, self.owner_scope, observation.selector.endpoint_id,
             observation.provider_message_id)).fetchone()
        if prior is not None:
            if prior["payload_hash"] != observation.payload_hash:
                raise InteractionValidationError("provider identity payload conflict")
            return _observation(prior)
        connection.execute(
            "INSERT INTO channel_observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (observation.observation_id, self.deployment_id, self.owner_scope,
             observation.selector.channel_kind, observation.selector.endpoint_id,
             observation.selector.conversation_kind.value, observation.selector.conversation_id,
             observation.participant_id, int(observation.is_self), dumps(observation.addressed_to),
             dumps({"parts": observation.parts, "is_bot": observation.is_bot,
                    "participant_display_name": observation.participant_display_name}),
             observation.provider_message_id, observation.payload_hash,
             observation.raw_ref, "OBSERVED", observation.occurred_at.isoformat()))
        return observation

    def append(self, observation: NormalizedObservation) -> NormalizedObservation:
        with self.transaction() as connection:
            return self._append_with(connection, observation)

    def get(self, observation_id: str) -> NormalizedObservation | None:
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT * FROM channel_observations WHERE observation_id=? AND deployment_id=? "
                "AND owner_scope=?", (observation_id, self.deployment_id,
                                      self.owner_scope)).fetchone()
            return None if row is None else _observation(row)
        finally:
            connection.close()

    def list_conversation(self, selector: ConversationSelector,
                          limit: int = 100) -> tuple[NormalizedObservation, ...]:
        if not 1 <= limit <= 200:
            raise InteractionValidationError("observation limit is outside bounds")
        connection = self.connect()
        try:
            rows = connection.execute(
                "SELECT * FROM channel_observations WHERE deployment_id=? AND owner_scope=? "
                "AND channel_kind=? AND endpoint_id=? AND conversation_kind=? AND conversation_id=? "
                "ORDER BY occurred_at DESC,observation_id DESC LIMIT ?",
                (self.deployment_id, self.owner_scope, selector.channel_kind,
                 selector.endpoint_id, selector.conversation_kind.value,
                 selector.conversation_id, limit)).fetchall()
            return tuple(_observation(row) for row in reversed(rows))
        finally:
            connection.close()


class SQLiteInteractionPolicyStore(SQLiteScope):
    def save(self, selector: ConversationSelector, policy: InteractionPolicy,
             *, policy_id: str | None = None, status: str = "ACTIVE",
             connection=None, patrol_definition=None) -> InteractionPolicy:
        identity = policy_id or (f"policy:{self.deployment_id}:{self.owner_scope}:"
                                 f"{selector.channel_kind}:{selector.endpoint_id}:"
                                 f"{selector.conversation_kind.value}:{selector.conversation_id}")
        now = datetime.now(timezone.utc).isoformat()
        with (self.transaction() if connection is None else nullcontext(connection)) as connection:
            current = connection.execute(
                "SELECT version FROM interaction_policies WHERE deployment_id=? AND owner_scope=? "
                "AND channel_kind=? AND endpoint_id=? AND conversation_kind=? AND conversation_id=?",
                (self.deployment_id, self.owner_scope, selector.channel_kind, selector.endpoint_id,
                 selector.conversation_kind.value, selector.conversation_id)).fetchone()
            if current is not None and policy.version <= current["version"]:
                raise InteractionValidationError("policy version must increase")
            connection.execute(
                "INSERT INTO interaction_policies VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(deployment_id,owner_scope,channel_kind,endpoint_id,conversation_kind,conversation_id) "
                "DO UPDATE SET policy_id=excluded.policy_id,version=excluded.version,status=excluded.status,"
                "policy_json=excluded.policy_json,policy_hash=excluded.policy_hash,updated_at=excluded.updated_at",
                (identity, self.deployment_id, self.owner_scope, selector.channel_kind,
                 selector.endpoint_id, selector.conversation_kind.value, selector.conversation_id,
                 policy.version, status, dumps(policy), runtime_hash(policy), now))
            binding = patrol_definition
            if binding is None and current is not None:
                binding = self.patrol_definition_binding(selector, current["version"], connection=connection)
            if binding is not None:
                key = self._patrol_binding_key(selector, policy.version)
                payload = dumps(binding)
                connection.execute("INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (key, self.owner_scope, policy.version, "ACTIVE", "interaction_patrol_definition_binding",
                     self._patrol_binding_key(selector, 0), dumps({"sha256": runtime_hash(binding)}), payload, now, now))
        return policy

    def _patrol_binding_key(self, selector, version):
        return "patrol-definition-binding:" + runtime_hash({"deployment_id": self.deployment_id,
            "owner_scope": self.owner_scope, "selector": selector, "policy_version": version})

    def patrol_definition_binding(self, selector, version, *, connection=None):
        if connection is None:
            with self.connect() as db:
                return self.patrol_definition_binding(selector, version, connection=db)
        row = connection.execute("SELECT payload_json FROM memories WHERE memory_id=? AND owner_scope=? "
            "AND kind='interaction_patrol_definition_binding' AND status='ACTIVE'",
            (self._patrol_binding_key(selector, version), self.owner_scope)).fetchone()
        return None if row is None else loads(row[0])

    def get(self, selector: ConversationSelector) -> InteractionPolicy | None:
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT policy_json FROM interaction_policies WHERE deployment_id=? AND owner_scope=? "
                "AND channel_kind=? AND endpoint_id=? AND conversation_kind=? AND conversation_id=?",
                (self.deployment_id, self.owner_scope, selector.channel_kind,
                 selector.endpoint_id, selector.conversation_kind.value,
                 selector.conversation_id)).fetchone()
            if row is None:
                return None
            value = loads(row[0])
            return InteractionPolicy(**value)
        finally:
            connection.close()


class SQLiteDeliveryStore(SQLiteScope):
    """Durable generic intents; attempts and receipts remain nested in recipient_json."""

    @staticmethod
    def _intent(row: sqlite3.Row) -> DeliveryIntent:
        conversation = loads(row["conversation_json"])
        recipient = loads(row["recipient_json"])
        return DeliveryIntent(
            delivery_intent_id=row["delivery_intent_id"], owner_scope=row["owner_scope"],
            selector=_selector(conversation["selector"]), recipient_id=recipient["recipient_id"],
            authority_mode=row["authority_mode"],
            parts=tuple(_part(item) for item in loads(row["parts_json"])),
            reply_to_observation_id=conversation.get("reply_to_observation_id"),
            mention_targets=tuple(loads(row["mention_targets_json"])),
            source_refs=tuple(loads(row["source_refs_json"])), policy_ref=row["policy_ref"],
            idempotency_key=row["idempotency_key"], status=DeliveryStatus(row["status"]),
            version=row["version"], endpoint_id=row["endpoint_id"],
            **conversation.get("proactive", {}))

    def save_intent(self, intent: DeliveryIntent) -> DeliveryIntent:
        with self.transaction() as connection:
            return self.save_intent_in_transaction(connection, intent)

    def save_intent_in_transaction(self, connection, intent: DeliveryIntent) -> DeliveryIntent:
        """Let the existing patrol claim owner join the original intent transaction."""
        if not connection.in_transaction:
            raise InteractionValidationError("delivery intent requires an owner transaction")
        if intent.owner_scope != self.owner_scope:
            raise InteractionValidationError("delivery owner mismatch")
        now = datetime.now(timezone.utc).isoformat()
        prior = connection.execute(
            "SELECT * FROM delivery_intents WHERE delivery_intent_id=?",
            (intent.delivery_intent_id,)).fetchone()
        if prior is not None and (prior["deployment_id"] != self.deployment_id
                                  or prior["owner_scope"] != self.owner_scope):
            raise InteractionValidationError("delivery identity belongs to another scope")
        if prior is not None and intent.version == prior["version"]:
            if self._intent(prior) != intent:
                raise InteractionValidationError("delivery immutable version conflicts")
            return self._intent(prior)
        if prior is not None:
            previous = self._intent(prior)
            if any(getattr(previous, name) != getattr(intent, name)
                   for name in intent.__slots__ if name not in {"status", "version"}):
                raise InteractionValidationError("delivery immutable content conflicts")
        recipient = ({"recipient_id": intent.recipient_id, "attempts": [], "receipts": []}
                     if prior is None else loads(prior["recipient_json"]))
        if prior is not None and (prior["idempotency_key"] != intent.idempotency_key
                                  or intent.version < prior["version"]):
            raise InteractionValidationError("delivery identity/version conflict")
        connection.execute(
            "INSERT INTO delivery_intents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(delivery_intent_id) DO UPDATE SET conversation_json=excluded.conversation_json,"
            "recipient_json=excluded.recipient_json,authority_mode=excluded.authority_mode,"
            "parts_json=excluded.parts_json,mention_targets_json=excluded.mention_targets_json,"
            "source_refs_json=excluded.source_refs_json,policy_ref=excluded.policy_ref,"
            "status=excluded.status,version=excluded.version,updated_at=excluded.updated_at",
            (intent.delivery_intent_id, self.deployment_id, self.owner_scope,
             intent.selector.endpoint_id,
             dumps({"selector": intent.selector,
                    "reply_to_observation_id": intent.reply_to_observation_id,
                    "proactive": {name: getattr(intent, name) for name in (
                        "claim_id", "decision_id", "reply_draft_id", "target_observation_id",
                        "target_participant_id", "persona_ref", "policy_version",
                        "context_snapshot_ref", "content_ref", "content_hash")}
                    if intent.authority_mode == "PROACTIVE_GRANT" else {}}),
             dumps(recipient), intent.authority_mode, dumps(intent.parts),
             dumps(intent.mention_targets), dumps(intent.source_refs), intent.policy_ref,
             intent.idempotency_key, intent.status.value, intent.version, now, now))
        return intent


    def _native_effect(self, connection, intent):
        """Read exact original native ownership; never create provider evidence."""
        if (intent.authority_mode != "PROACTIVE_GRANT" or not intent.claim_id
                or not connection.execute("SELECT 1 FROM sqlite_master WHERE name='memories'").fetchone()):
            return None
        def memory(kind, identity):
            row = connection.execute("SELECT owner_scope,payload_json FROM memories WHERE memory_id=? AND kind=? AND status='ACTIVE'",
                (kind + ':' + identity, kind)).fetchone()
            return (row['owner_scope'], loads(row['payload_json'])) if row else (None, None)
        runtime_scope, r2 = memory('native_patrol_r2', intent.claim_id)
        if r2 is None:
            return None
        handle = r2['handle_id']
        binding_scope, binding = memory('native_patrol_composition', handle)
        auth_scope, authorization = memory('native_patrol_authorization', handle)
        content_scope, content = memory('native_patrol_draft_content', handle)
        if (binding is None or authorization is None or content is None
                or not runtime_scope == binding_scope == auth_scope == content_scope == binding['runtime_owner_scope']
                or binding['owner_scope'] != self.owner_scope
                or binding['claim']['claim_id'] != intent.claim_id
                or authorization['delivery_intent_id'] != intent.delivery_intent_id
                or authorization['claim_id'] != intent.claim_id
                or authorization['decision_id'] != intent.decision_id
                or r2['decision']['decision_id'] != intent.decision_id
                or authorization['content_sha256'] != hashlib.sha256(dumps(content).encode()).hexdigest()):
            raise InteractionValidationError('native delivery projection ownership differs')
        queue = connection.execute('SELECT * FROM qq_runtime_deliveries WHERE handle_id=? AND owner_scope=?',
            (handle, runtime_scope)).fetchone()
        if queue is None:
            return None
        plan = loads(queue['plan_json'] or '{}')
        if (queue['endpoint_id'] != intent.selector.endpoint_id
                or str(queue['group_id']) != intent.selector.conversation_id
                or plan.get('source_handle_id') != binding['source_handle_id']
                or plan.get('segments_hash') != content['plan']['segments_hash']):
            raise InteractionValidationError('native delivery projection source differs')
        evidence = {'handle_id': handle, 'source_handle_id': binding['source_handle_id'],
            'native_queue_status': queue['status'], 'delivery_id': plan.get('delivery_id'),
            'effect_owner': 'QQDeliveryApplication/SupervisedQQProviderWorker', 'blind_retry': False}
        shared = None
        if evidence['delivery_id']:
            shared = connection.execute('SELECT * FROM qq_deliveries WHERE delivery_id=? AND owner_scope=?',
                (evidence['delivery_id'], runtime_scope)).fetchone()
            if (shared is None or shared['source_ref'] != handle
                    or shared['authorization_source'] != 'native_conversation'
                    or shared['endpoint_id'] != intent.selector.endpoint_id
                    or shared['recipient_kind'] != 'group' or shared['recipient_ref'] != intent.selector.conversation_id):
                raise InteractionValidationError('native effect owner projection differs')
            evidence['effect_state'] = shared['status']
            evidence['effect_version'] = shared['version']
            parts = connection.execute('SELECT part_id,status FROM qq_delivery_parts WHERE delivery_id=? ORDER BY part_index',
                (shared['delivery_id'],)).fetchall()
            evidence['part_states'] = [dict(part) for part in parts]
            state = ({'DELIVERED': DeliveryStatus.APPLIED, 'CANCELLED': DeliveryStatus.CANCELED,
                'FAILED': DeliveryStatus.CONFIRMED_NOT_APPLIED,
                'UNKNOWN': DeliveryStatus.UNKNOWN, 'PARTIALLY_APPLIED': DeliveryStatus.UNKNOWN}.get(shared['status']))
            if (shared['status'] == 'PARTIALLY_APPLIED' and queue['status'] == 'DISPATCHING'
                    and any(part['status'] in {'QUEUED', 'CLAIMED', 'DISPATCHED'} for part in parts)):
                # The shared owner also uses PARTIALLY_APPLIED between successful
                # parts. A readback must not terminate that still-running send.
                state = None
        else:
            state = DeliveryStatus.CANCELED if queue['status'] == 'CANCELLED' else None
            # The conversation projection cannot prove an applied effect without
            # the original shared owner link, even after a interrupted adoption.
            if queue['status'] in {'APPLIED', 'PARTIALLY_APPLIED', 'UNKNOWN'}:
                state = DeliveryStatus.UNKNOWN
        return {'state': state, 'evidence': evidence, 'runtime_scope': runtime_scope,
            'handle_id': handle, 'inflight': queue['status'] == 'DISPATCHING' or shared is not None}

    def project_native_intent(self, connection, delivery_intent_id):
        """Adopt original effect-owner state into this existing intent projection."""
        if not connection.in_transaction:
            raise InteractionValidationError('native projection requires owner transaction')
        row = connection.execute('SELECT * FROM delivery_intents WHERE delivery_intent_id=? AND deployment_id=? AND owner_scope=?',
            (delivery_intent_id, self.deployment_id, self.owner_scope)).fetchone()
        if row is None:
            return None
        intent = self._intent(row)
        native = self._native_effect(connection, intent)
        if native is None or native['state'] is None:
            return intent
        state = native['state']
        recipient = loads(row['recipient_json'])
        if intent.status is state and recipient.get('native_effect_projection') == native['evidence']:
            return intent
        # This is observation adoption, not a second dispatch lifecycle. The
        # original immutable attempts/receipts stay exclusively in qq_* owners.
        recipient['native_effect_projection'] = native['evidence']
        changed = connection.execute('UPDATE delivery_intents SET status=?,version=version+1,recipient_json=?,updated_at=? '
            'WHERE delivery_intent_id=? AND deployment_id=? AND owner_scope=? AND version=?',
            (state.value, dumps(recipient), datetime.now(timezone.utc).isoformat(), delivery_intent_id,
             self.deployment_id, self.owner_scope, intent.version)).rowcount
        if changed != 1:
            raise InteractionValidationError('delivery projection version conflict')
        return replace(intent, status=state, version=intent.version + 1)

    def get_intent(self, delivery_intent_id: str) -> DeliveryIntent | None:
        with self.transaction() as connection:
            return self.project_native_intent(connection, delivery_intent_id)

    def cancel_intent(self, delivery_intent_id, *, expected_version, endpoint_id, channel_kind):
        """Cancel under the same SQLite fence as original native dispatch claims."""
        refusal = None
        with self.transaction() as connection:
            intent = self.project_native_intent(connection, delivery_intent_id)
            if intent is None:
                return None
            if intent.selector.endpoint_id != endpoint_id or intent.selector.channel_kind != channel_kind:
                raise InteractionValidationError('delivery endpoint differs')
            native = self._native_effect(connection, intent)
            if intent.version != expected_version:
                refusal = 'delivery version conflict'
            elif (native is not None and native['inflight']) or intent.status not in {
                    DeliveryStatus.DRAFT, DeliveryStatus.VALIDATED, DeliveryStatus.AUTHORIZED, DeliveryStatus.QUEUED}:
                refusal = 'delivery cannot be canceled after provider claim'
            else:
                intent = self.save_intent_in_transaction(connection, intent.transition(DeliveryStatus.CANCELED))
        # Preserve recovered physical evidence even when cancellation is rejected.
        if refusal:
            raise ValueError(refusal)
        return intent

    def save_attempt(self, attempt: ProviderAttempt) -> ProviderAttempt:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT recipient_json FROM delivery_intents WHERE delivery_intent_id=? "
                "AND deployment_id=? AND owner_scope=?",
                (attempt.delivery_intent_id, self.deployment_id, self.owner_scope)).fetchone()
            if row is None:
                raise InteractionValidationError("delivery intent not found")
            envelope = loads(row[0]); attempts = envelope.setdefault("attempts", [])
            prior = next((item for item in attempts if item["effect_id"] == attempt.effect_id), None)
            value = loads(dumps(attempt))
            if prior is not None and prior != value:
                raise InteractionValidationError("provider effect identity conflict")
            if prior is None:
                attempts.append(value)
                connection.execute(
                    "UPDATE delivery_intents SET recipient_json=?,updated_at=? WHERE delivery_intent_id=?",
                    (dumps(envelope), datetime.now(timezone.utc).isoformat(),
                     attempt.delivery_intent_id))
        return attempt

    def save_receipt(self, receipt: ProviderReceipt) -> ProviderReceipt:
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT delivery_intent_id,recipient_json FROM delivery_intents WHERE deployment_id=? "
                "AND owner_scope=?", (self.deployment_id, self.owner_scope)).fetchall()
            for row in rows:
                envelope = loads(row["recipient_json"])
                if any(item["effect_id"] == receipt.effect_id for item in envelope.get("attempts", ())):
                    receipts = envelope.setdefault("receipts", [])
                    value = loads(dumps(receipt))
                    prior = next((item for item in receipts if item["effect_id"] == receipt.effect_id), None)
                    if prior is not None and prior != value:
                        raise InteractionValidationError("provider receipt conflict")
                    if prior is None:
                        receipts.append(value)
                        connection.execute(
                            "UPDATE delivery_intents SET recipient_json=?,updated_at=? WHERE delivery_intent_id=?",
                            (dumps(envelope), datetime.now(timezone.utc).isoformat(),
                             row["delivery_intent_id"]))
                    return receipt
            raise InteractionValidationError("provider attempt not found")


class SQLiteInteractionHealth(SQLiteScope):
    def record_span(self, span: InteractionSpan) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO interaction_spans VALUES(?,?,?,?,?,?,?,?,?)",
                (span.span_id, span.trace_id, None, span.name, span.workload_class,
                 span.outcome, span.started_at.isoformat(), span.ended_at.isoformat(),
                 dumps(dict(span.attributes))))

    def read_health(self) -> InteractionHealth:
        connection = self.connect()
        try:
            rows = connection.execute(
                "SELECT * FROM interaction_spans ORDER BY started_at,span_id").fetchall()
            spans = tuple(InteractionSpan(
                trace_id=row["trace_id"], span_id=row["span_id"], name=row["name"],
                workload_class=row["workload_class"], started_at=parse_time(row["started_at"]),
                ended_at=parse_time(row["ended_at"]), outcome=row["outcome"],
                attributes=tuple(sorted(loads(row["attributes_json"]).items()))) for row in rows)
            misses = sum(span.workload_class == "normal_short" and span.duration_ms > 30000
                         for span in spans)
            return InteractionHealth(spans=spans, slo_misses=misses, semantics_changed=False)
        finally:
            connection.close()


class SQLiteInteractionMailboxHandoff(SQLiteScope):
    """CMP-02 shared repository transaction for observation plus mailbox identity."""

    def __init__(self, database_path, *, deployment_id: str, owner_scope: str) -> None:
        super().__init__(database_path, deployment_id=deployment_id, owner_scope=owner_scope)
        self.runtime = SQLiteAgentRuntimeStore(database_path, deployment_id=deployment_id,
                                               owner_scope=owner_scope)
        self.journal = SQLiteObservationJournal(database_path, deployment_id=deployment_id,
                                                owner_scope=owner_scope)

    @staticmethod
    def _item(value: Mapping[str, Any]) -> TaskMailboxItem:
        now = datetime.now(timezone.utc)
        return TaskMailboxItem(
            mailbox_item_id=str(value["mailbox_item_id"]), task_id=str(value["task_id"]),
            goal_revision=int(value["goal_revision"]), task_revision=int(value["task_revision"]),
            activation_epoch=int(value["activation_epoch"]), lease_epoch=int(value["lease_epoch"]),
            fencing_token=int(value["fencing_token"]), queue_sequence=int(value["queue_sequence"]),
            action=str(value["action"]), mode=str(value.get("mode", "INTERACTION")),
            client_message_id=str(value.get("client_message_id", value["mailbox_item_id"])),
            observation_id=value.get("observation_id"), participant_scope=value.get("participant_scope"),
            content_ref=str(value["content_ref"]),
            payload_hash=str(value.get("payload_hash") or runtime_hash(value)),
            created_at=now)

    def enqueue_agent_runtime_item(self, item: Mapping[str, Any]) -> Mapping[str, Any]:
        persisted = self.runtime.append(self._item(item))
        return {"status": "QUEUED", "task_work_mutated": False,
                "mailbox_item_id": persisted.mailbox_item_id,
                "queue_sequence": persisted.queue_sequence}

    def append_observation_and_enqueue(self, observation: NormalizedObservation,
                                       item: Mapping[str, Any]) -> Mapping[str, Any]:
        mailbox = self._item({**item, "observation_id": observation.observation_id,
                              "participant_scope": observation.participant_id})
        with self.transaction() as connection:
            self.journal._append_with(connection, observation)
            persisted = self.runtime._append_mailbox(connection, mailbox)
        return {"status": "QUEUED", "task_work_mutated": False,
                "observation_id": observation.observation_id,
                "mailbox_item_id": persisted.mailbox_item_id,
                "queue_sequence": persisted.queue_sequence}
