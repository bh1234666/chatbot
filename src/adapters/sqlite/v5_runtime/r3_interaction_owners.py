"""D3 SQLite owners for frozen C3 raw, patrol and feedback interfaces."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import base64,json
from pathlib import Path
import sqlite3
from typing import Any, Mapping
import uuid

from src.domain.interaction import (
    CallbackAuthentication,CallbackAuthenticationContext,ProtectedRawPayload,RawCallbackCommand, ConversationKind, ConversationSelector, FeedbackDecision,
    FeedbackRateState, InteractionValidationError, ObservationClaim,
    ObservationWindow, PinnedChannelEndpoint, PublicProgressFact,
    ReplyMentionDecision,
)

from ._base import dumps, loads, parse_time


@dataclass(frozen=True, slots=True)
class FeedbackWorkItem:
    owner_scope: str
    selector: ConversationSelector
    recipient_id: str
    fact: PublicProgressFact


class SQLiteInteractionWorkDiscovery:
    """Restart-safe discovery for bounded C3 consumers; it never claims or dispatches."""

    def __init__(self, database_path: Path, *, deployment_id: str) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id

    @staticmethod
    def _selector_matches(value: Mapping[str, Any], selector: ConversationSelector,
                          *, task_id: str | None = None,
                          recipient_id: str | None = None) -> bool:
        return (value.get("endpoint_id") in {None, selector.endpoint_id}
                and value.get("conversation_id") in {None, selector.conversation_id}
                and value.get("conversation_kind") in {
                    None, selector.conversation_kind.value}
                and (task_id is None or value.get("task_id") in {None, task_id})
                and (recipient_id is None
                     or value.get("recipient_id") in {None, recipient_id}))

    def patrol_selectors(self, *, limit: int = 32
                         ) -> tuple[tuple[str, ConversationSelector], ...]:
        if not 1 <= limit <= 128:
            raise ValueError("patrol discovery limit is invalid")
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            candidates = connection.execute(
                "SELECT DISTINCT owner_scope,channel_kind,endpoint_id,conversation_kind,"
                "conversation_id FROM observation_claims WHERE deployment_id=? "
                "AND status='CANDIDATE' ORDER BY owner_scope,channel_kind,endpoint_id,"
                "conversation_kind,conversation_id LIMIT ?",
                (self.deployment_id, limit)).fetchall()
            grants = connection.execute(
                "SELECT owner_scope,selector_json FROM resource_grants WHERE "
                "capability='interaction.patrol' AND status='ACTIVE' "
                "ORDER BY owner_scope,issued_at DESC").fetchall()
        finally:
            connection.close()
        by_owner: dict[str, list[Mapping[str, Any]]] = {}
        for row in grants:
            by_owner.setdefault(str(row["owner_scope"]), []).append(loads(row["selector_json"]))
        result = []
        for row in candidates:
            selector = ConversationSelector(
                str(row["channel_kind"]), str(row["endpoint_id"]),
                ConversationKind(str(row["conversation_kind"])),
                str(row["conversation_id"]))
            owner_scope = str(row["owner_scope"])
            if any(self._selector_matches(grant, selector)
                   for grant in by_owner.get(owner_scope, ())):
                result.append((owner_scope, selector))
        return tuple(result)

    def native_patrol_pending_scopes(self, *, limit: int = 32, instance_nonce: str):
        """Discover committed claims whose original QQ projection is absent."""
        if not 1 <= limit <= 128:
            raise ValueError("patrol recovery discovery limit is invalid")
        with sqlite3.connect(self.database_path, timeout=5.0) as connection:
            rows = connection.execute(
                "SELECT DISTINCT c.owner_scope FROM observation_claims c JOIN memories m "
                "ON m.kind='native_patrol_composition' AND m.status='ACTIVE' "
                "AND json_extract(m.payload_json,'$.claim.claim_id')=c.claim_id "
                "AND json_extract(m.payload_json,'$.owner_scope')=c.owner_scope "
                "JOIN memories a ON a.kind='native_patrol_authorization' AND a.status='ACTIVE' "
                "AND a.source=m.source AND a.owner_scope=m.owner_scope "
                "JOIN delivery_intents d ON d.delivery_intent_id=json_extract(a.payload_json,'$.delivery_intent_id') "
                "AND d.owner_scope=c.owner_scope AND d.deployment_id=c.deployment_id "
                "WHERE c.deployment_id=? AND c.status='COMPLETED' AND d.status='AUTHORIZED' "
                "AND NOT EXISTS(SELECT 1 FROM qq_runtime_deliveries q WHERE q.handle_id=m.source) "
                "ORDER BY c.owner_scope LIMIT ?", (self.deployment_id, limit)).fetchall()
            interrupted = connection.execute(
                "SELECT DISTINCT c.owner_scope FROM observation_claims c JOIN memories m "
                "ON m.kind='native_patrol_composition' AND m.status='ACTIVE' "
                "AND json_extract(m.payload_json,'$.claim.claim_id')=c.claim_id "
                "AND json_extract(m.payload_json,'$.owner_scope')=c.owner_scope "
                "WHERE c.deployment_id=? AND c.status='ACTIVE' "
                "AND json_extract(m.payload_json,'$.origin_instance_nonce')<>? "
                "ORDER BY c.owner_scope LIMIT ?", (self.deployment_id,instance_nonce,limit)).fetchall()
        return tuple(dict.fromkeys(row[0] for row in [*rows,*interrupted]))[:limit]

    def feedback_items(self, *, limit: int = 32) -> tuple[FeedbackWorkItem, ...]:
        if not 1 <= limit <= 128:
            raise ValueError("feedback discovery limit is invalid")
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            facts = connection.execute(
                "SELECT * FROM public_progress_facts WHERE deployment_id=? "
                "ORDER BY occurred_at,fact_id LIMIT ?", (self.deployment_id, limit * 4)).fetchall()
            bindings = connection.execute(
                "SELECT owner_scope,source,payload_json FROM memories WHERE "
                "kind='participant_task_binding' AND status='ACTIVE' "
                "ORDER BY owner_scope,memory_id").fetchall()
            decisions = connection.execute(
                "SELECT decision_id,fact_refs_json FROM feedback_decisions").fetchall()
            grants = connection.execute(
                "SELECT owner_scope,selector_json FROM resource_grants WHERE "
                "capability='interaction.feedback' AND status='ACTIVE' "
                "ORDER BY owner_scope,issued_at DESC").fetchall()
        finally:
            connection.close()
        consumed = {identity for row in decisions for identity in loads(row["fact_refs_json"])}
        consumed.update(
            str(row["decision_id"]).removeprefix("feedback-rate:")
            for row in decisions if str(row["decision_id"]).startswith("feedback-rate:"))
        bound: dict[tuple[str, str], Mapping[str, Any]] = {}
        for row in bindings:
            bound.setdefault((str(row["owner_scope"]), str(row["source"])),
                             loads(row["payload_json"])["participant_key"])
        by_owner: dict[str, list[Mapping[str, Any]]] = {}
        for row in grants:
            by_owner.setdefault(str(row["owner_scope"]), []).append(loads(row["selector_json"]))
        result = []
        for row in facts:
            fact_id = str(row["fact_id"])
            owner_scope = str(row["owner_scope"])
            key = bound.get((owner_scope, str(row["task_id"])))
            if fact_id in consumed or key is None:
                continue
            selector = ConversationSelector(
                str(key["channel_kind"]), str(key["endpoint_id"]),
                ConversationKind(str(key["conversation_kind"])),
                str(key["conversation_id"]))
            recipient_id = str(key["participant_id"])
            if not any(self._selector_matches(
                    grant, selector, task_id=str(row["task_id"]),
                    recipient_id=recipient_id)
                    for grant in by_owner.get(owner_scope, ())):
                continue
            result.append(FeedbackWorkItem(
                owner_scope, selector, recipient_id,
                PublicProgressFact(
                    fact_id, str(row["task_id"]), int(row["activation_epoch"]),
                    str(row["state"]), str(row["kind"]), loads(row["public_json"]),
                    parse_time(row["occurred_at"]), str(row["source_event_ref"]))))
            if len(result) == limit:
                break
        return tuple(result)


class SQLiteCallbackAuthenticationOwner:
    def __init__(self, *, deployment_id: str, owner_scope: str) -> None:
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope

    def authenticate(self, *, endpoint: PinnedChannelEndpoint,
                     callback: Mapping[str, Any], raw_ref: str,
                     payload_hash: str) -> CallbackAuthentication:
        required = {"deployment_id": self.deployment_id, "owner_scope": self.owner_scope,
                    "channel_kind": endpoint.channel_kind,
                    "endpoint_id": endpoint.endpoint_id,
                    "raw_ref": raw_ref, "payload_hash": payload_hash.lower()}
        if any(str(callback.get(name, "")).lower() != str(value).lower()
               for name, value in required.items()):
            raise InteractionValidationError("callback authentication scope differs")
        nonce_hash = str(callback.get("nonce_hash") or "")
        if len(nonce_hash) != 64:
            raise InteractionValidationError("callback authentication nonce is unavailable")
        identity = hashlib.sha256(dumps({**required, "nonce_hash": nonce_hash}).encode()).hexdigest()
        key_id=str(callback.get("key_id") or "callback-key")
        request_hash=str(callback.get("request_hash") or payload_hash).lower()
        return CallbackAuthenticationContext(f"callback-auth:{identity}",self.deployment_id,self.owner_scope,endpoint.channel_kind,endpoint.endpoint_id,key_id,nonce_hash.lower(),request_hash)


class SQLiteProtectedRawPayloadOwner:
    """Protected raw payload lookup; caller-normalized fields are never consumed."""

    def __init__(self, database_path: Path, *, owner_scope: str) -> None:
        self.database_path = database_path
        self.owner_scope = owner_scope

    @staticmethod
    def _memory_id(owner_scope: str, raw_ref: str) -> str:
        return f"qq-raw:{owner_scope}:{hashlib.sha256(raw_ref.encode()).hexdigest()}"

    def stage_authenticated(self, *, endpoint_id: str, raw_ref: str,
                            payload_hash: str, raw: Mapping[str, Any]) -> str:
        """Durable provider-boundary helper; staging itself performs no provider effect."""
        if type(raw) is not dict or not endpoint_id or not raw_ref:
            raise InteractionValidationError("protected raw payload is invalid")
        identity = self._memory_id(self.owner_scope, raw_ref)
        now = datetime.now(timezone.utc).isoformat()
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO memories(memory_id,owner_scope,version,status,kind,source,"
                "verification_facts_json,payload_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(memory_id) DO NOTHING",
                (identity, self.owner_scope, 1, "ACTIVE", "qq_protected_raw", raw_ref,
                 dumps({"endpoint_id": endpoint_id, "payload_hash": payload_hash.lower()}),
                 dumps(dict(raw)), now, now))
            row = connection.execute("SELECT owner_scope,status,kind,source,verification_facts_json,payload_json "
                "FROM memories WHERE memory_id=?", (identity,)).fetchone()
            facts = loads(row[4])
            stored = (json.loads(base64.b64decode(facts["provider_payload_base64"], validate=True))
                      if facts.get("provider_payload_base64") else loads(row[5]))
            if (tuple(row[:4]) != (self.owner_scope, "ACTIVE", "qq_protected_raw", raw_ref)
                    or facts.get("endpoint_id") != endpoint_id
                    or str(facts.get("payload_hash", "")).lower() != payload_hash.lower()
                    or stored != raw):
                raise InteractionValidationError("protected raw staging identity conflicts")
            connection.commit()
        finally:
            connection.close()
        return raw_ref

    def persist_verified(self, command: RawCallbackCommand) -> ProtectedRawPayload:
        """Complete the authenticated staging record without replacing its identity."""
        raw_ref = f"callback-raw:{command.endpoint.endpoint_id}:{command.authentication.nonce_hash}"
        decoded = command.envelope.decoded_bytes()
        if (command.authentication.owner_scope != self.owner_scope
                or command.authentication.endpoint_id != command.endpoint.endpoint_id
                or hashlib.sha256(decoded).hexdigest() != command.envelope.payload_hash):
            raise InteractionValidationError("protected callback authentication differs")
        identity = self._memory_id(self.owner_scope, raw_ref)
        now = datetime.now(timezone.utc).isoformat()
        facts = {"endpoint_id": command.endpoint.endpoint_id,
                 "payload_hash": command.envelope.payload_hash,
                 "provider_payload_base64": command.envelope.provider_payload_base64,
                 "callback_request_hash": command.authentication.request_hash,
                 "callback_key_id": command.authentication.key_id,
                 "callback_nonce_hash": command.authentication.nonce_hash}
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute("SELECT * FROM memories WHERE memory_id=?", (identity,)).fetchone()
            if existing is None:
                connection.execute(
                    "INSERT INTO memories(memory_id,owner_scope,version,status,kind,source,"
                    "verification_facts_json,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (identity, self.owner_scope, 1, "ACTIVE", "qq_protected_raw", raw_ref,
                     dumps(facts), dumps({"protected": True}), now, now))
            else:
                prior = loads(existing["verification_facts_json"])
                if (existing["owner_scope"] != self.owner_scope or existing["kind"] != "qq_protected_raw"
                        or existing["status"] != "ACTIVE" or existing["source"] != raw_ref
                        or prior.get("endpoint_id") != facts["endpoint_id"]
                        or str(prior.get("payload_hash", "")).lower() != facts["payload_hash"]
                        or any(key in prior and prior[key] != facts[key] for key in
                               ("callback_request_hash", "callback_key_id", "callback_nonce_hash"))
                        or (prior.get("provider_payload_base64") is not None
                            and prior["provider_payload_base64"] != facts["provider_payload_base64"])
                        or (prior.get("provider_payload_base64") is None
                            and loads(existing["payload_json"]) != json.loads(decoded))):
                    raise InteractionValidationError("protected callback staging conflicts")
                if any(key not in prior for key in facts):
                    connection.execute("UPDATE memories SET verification_facts_json=?,version=version+1,"
                        "updated_at=? WHERE memory_id=?", (dumps({**prior, **facts}), now, identity))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return ProtectedRawPayload(raw_ref, command.envelope.payload_hash,
            command.envelope.provider_content_type, command.envelope.provider_event_hint)

    def callback_binding(self, protected: ProtectedRawPayload) -> Mapping[str, Any]:
        with sqlite3.connect(self.database_path) as connection:
            row = connection.execute("SELECT verification_facts_json FROM memories WHERE memory_id=? "
                "AND owner_scope=? AND kind='qq_protected_raw' AND status='ACTIVE'",
                (self._memory_id(self.owner_scope, protected.raw_ref), self.owner_scope)).fetchone()
        if row is None:
            raise InteractionValidationError("protected callback binding unavailable")
        facts = loads(row[0])
        if facts.get("payload_hash") != protected.payload_hash:
            raise InteractionValidationError("protected callback hash differs")
        return facts

    def read_decoded(self,protected:ProtectedRawPayload)->bytes:
        connection=sqlite3.connect(self.database_path);connection.row_factory=sqlite3.Row
        try:row=connection.execute("SELECT verification_facts_json FROM memories WHERE memory_id=? AND owner_scope=? AND status='ACTIVE'",(self._memory_id(self.owner_scope,protected.raw_ref),self.owner_scope)).fetchone()
        finally:connection.close()
        if row is None:raise InteractionValidationError("protected payload unavailable")
        facts=loads(row[0]);value=base64.b64decode(facts["provider_payload_base64"],validate=True)
        if hashlib.sha256(value).hexdigest()!=protected.payload_hash:raise InteractionValidationError("protected payload hash differs")
        return value

    def read_authenticated(self, authentication: CallbackAuthentication) -> Mapping[str, Any]:
        identity = self._memory_id(self.owner_scope, authentication.raw_ref)
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT verification_facts_json,payload_json FROM memories WHERE memory_id=? "
                "AND owner_scope=? AND kind='qq_protected_raw' AND status='ACTIVE'",
                (identity, self.owner_scope)).fetchone()
            if row is None:
                token = authentication.raw_ref.removeprefix("qq-inbox:")
                row = connection.execute(
                    "SELECT payload_hash,payload_json FROM qq_inbox WHERE owner_scope=? "
                    "AND endpoint_id=? AND (handle_id=? OR message_key=?) ORDER BY received_at DESC LIMIT 1",
                    (self.owner_scope, authentication.endpoint_id, token, token)).fetchone()
                if row is None or row["payload_json"] is None:
                    raise InteractionValidationError("protected raw payload is unavailable")
                if str(row["payload_hash"]).lower() != authentication.payload_hash:
                    raise InteractionValidationError("protected raw payload hash differs")
                value = loads(row["payload_json"])
            else:
                facts = loads(row["verification_facts_json"])
                if (facts.get("endpoint_id") != authentication.endpoint_id
                        or str(facts.get("payload_hash", "")).lower()
                        != authentication.payload_hash):
                    raise InteractionValidationError("protected raw authentication differs")
                value = loads(row["payload_json"])
            if type(value) is not dict:
                raise InteractionValidationError("protected raw payload is not an object")
            return value
        finally:
            connection.close()

    def read_staged(self, *, endpoint_id: str, raw_ref: str,
                    payload_hash: str) -> Mapping[str, Any]:
        identity = self._memory_id(self.owner_scope, raw_ref)
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT verification_facts_json,payload_json FROM memories WHERE memory_id=? "
                "AND owner_scope=? AND kind='qq_protected_raw' AND status='ACTIVE'",
                (identity, self.owner_scope)).fetchone()
            if row is None:
                raise InteractionValidationError("protected raw payload is unavailable")
            facts = loads(row["verification_facts_json"])
            if (facts.get("endpoint_id") != endpoint_id or
                    str(facts.get("payload_hash", "")).lower() != payload_hash.lower()):
                raise InteractionValidationError("protected raw payload binding differs")
            value = loads(row["payload_json"])
            if type(value) is not dict:
                raise InteractionValidationError("protected raw payload is not an object")
            return value
        finally:
            connection.close()


class SQLitePatrolCandidateConsumer:
    def __init__(self, database_path: Path, *, deployment_id: str,
                 owner_scope: str) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope

    def next_epoch(self, selector: ConversationSelector) -> int:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            value = connection.execute(
                "SELECT COALESCE(MAX(claim_epoch),0) FROM observation_claims WHERE "
                "deployment_id=? AND owner_scope=? AND channel_kind=? AND endpoint_id=? "
                "AND conversation_kind=? AND conversation_id=? AND status!='CANDIDATE'",
                (self.deployment_id, self.owner_scope, selector.channel_kind,
                 selector.endpoint_id, selector.conversation_kind.value,
                 selector.conversation_id)).fetchone()[0]
            return int(value) + 1
        finally:
            connection.close()

    def claim_window(self, selector: ConversationSelector, *, limit: int,
                     claim_epoch: int, lease_expires_at: datetime) -> ObservationWindow | None:
        if not 1 <= limit <= 128 or claim_epoch < 1:
            raise InteractionValidationError("patrol candidate claim bound is invalid")
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT c.claim_id,c.candidate_ids_json FROM observation_claims c WHERE c.deployment_id=? "
                "AND c.owner_scope=? AND c.channel_kind=? AND c.endpoint_id=? AND c.conversation_kind=? "
                "AND c.conversation_id=? AND c.status='CANDIDATE' AND NOT EXISTS ("
                "SELECT 1 FROM observation_claims owned "
                "JOIN json_each(owned.candidate_ids_json) member "
                "JOIN json_each(c.candidate_ids_json) candidate ON candidate.value=member.value "
                "WHERE owned.deployment_id=c.deployment_id AND owned.owner_scope=c.owner_scope "
                "AND owned.channel_kind=c.channel_kind AND owned.endpoint_id=c.endpoint_id "
                "AND owned.conversation_kind=c.conversation_kind AND owned.conversation_id=c.conversation_id "
                "AND owned.status IN ('ACTIVE','EXPIRED','COMPLETED','RELEASED','CONSUMED') "
                "AND NOT (owned.claim_id GLOB 'patrol-preview:*' AND "
                "(owned.status!='ACTIVE' OR owned.lease_expires_at<=?)) "
                "AND NOT (owned.status='RELEASED' AND EXISTS (SELECT 1 FROM memories preview "
                "WHERE preview.owner_scope=owned.owner_scope AND preview.source=owned.claim_id "
                "AND preview.kind='patrol_claim_receipt' AND preview.status='ACTIVE' "
                "AND json_extract(preview.payload_json,'$.released')='PREVIEW_COMPLETED' "
                "AND json_extract(preview.payload_json,'$.claim.claim_id')=owned.claim_id))) "
                "ORDER BY c.created_at,c.claim_id LIMIT ?",
                (self.deployment_id, self.owner_scope, selector.channel_kind,
                 selector.endpoint_id, selector.conversation_kind.value,
                 selector.conversation_id, datetime.now(timezone.utc).isoformat(), limit)).fetchall()
            candidates = tuple(dict.fromkeys(
                identity for row in rows for identity in loads(row["candidate_ids_json"])))
            if not candidates:
                return None
            material = dumps({"selector": selector, "candidates": candidates,
                              "claim_epoch": claim_epoch})
            window_ref = f"patrol-window:{hashlib.sha256(material.encode()).hexdigest()}"
            return ObservationWindow(window_ref, selector, candidates)
        finally:
            connection.close()


    def consume_in_transaction(self, connection, claim: ObservationClaim, now: datetime) -> None:
        """Retain candidate history and settle it with its original claim owner."""
        if not connection.in_transaction:
            raise InteractionValidationError("candidate consumption requires the claim owner transaction")
        connection.execute(
            "UPDATE observation_claims SET status='CONSUMED',updated_at=? "
            "WHERE deployment_id=? AND owner_scope=? AND channel_kind=? AND endpoint_id=? "
            "AND conversation_kind=? AND conversation_id=? AND status='CANDIDATE' "
            "AND EXISTS (SELECT 1 FROM json_each(observation_claims.candidate_ids_json) candidate "
            "JOIN json_each(?) selected ON selected.value=candidate.value)",
            (now.isoformat(), self.deployment_id, self.owner_scope, claim.selector.channel_kind,
             claim.selector.endpoint_id, claim.selector.conversation_kind.value,
             claim.selector.conversation_id, dumps(claim.candidate_observation_ids)))


class SQLitePatrolDecisionStore:
    def __init__(self, database_path: Path, *, deployment_id: str,
                 owner_scope: str) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope

    def append_decision(self, claim: ObservationClaim,
                        decision: ReplyMentionDecision) -> ReplyMentionDecision:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT action,reason_code,confidence,target_observation_id,target_participant_id "
                "FROM reply_mention_decisions WHERE decision_id=?", (decision.decision_id,)).fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO reply_mention_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (decision.decision_id, claim.claim_id, decision.action,
                     decision.reason_code, decision.confidence,
                     decision.target_observation_id, decision.target_participant_id,
                     "patrol-scheduler", hashlib.sha256(claim.claim_id.encode()).hexdigest(),
                     hashlib.sha256(dumps(decision).encode()).hexdigest(),
                     datetime.now(timezone.utc).isoformat()))
            elif tuple(row) != (decision.action, decision.reason_code, decision.confidence,
                                decision.target_observation_id,
                                decision.target_participant_id):
                raise InteractionValidationError("patrol decision identity conflict")
            SQLitePatrolCandidateConsumer(self.database_path, deployment_id=self.deployment_id,
                owner_scope=self.owner_scope).consume_in_transaction(
                    connection, claim, datetime.now(timezone.utc))
            connection.commit()
            return decision
        finally:
            connection.close()


class SQLiteFeedbackRateState:
    def __init__(self, database_path: Path, *, owner_scope: str) -> None:
        self.database_path = database_path
        self.owner_scope = owner_scope

    def _identity(self, task_id: str, policy_version: int) -> str:
        return f"feedback-rate:{self.owner_scope}:{task_id}:{policy_version}"

    def read(self, task_id: str, policy_version: int) -> FeedbackRateState:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            row = connection.execute(
                "SELECT payload_json FROM memories WHERE memory_id=? AND owner_scope=? "
                "AND kind='feedback_rate_state' AND status='ACTIVE'",
                (self._identity(task_id, policy_version), self.owner_scope)).fetchone()
            if row is None:
                return FeedbackRateState(task_id, policy_version, 0,
                                         datetime.fromtimestamp(0, timezone.utc))
            value = loads(row[0]); value["next_eligible_at"] = parse_time(value["next_eligible_at"])
            return FeedbackRateState(**value)
        finally:
            connection.close()

    def record(self, state: FeedbackRateState) -> FeedbackRateState:
        identity = self._identity(state.task_id, state.policy_version)
        now = datetime.now(timezone.utc).isoformat()
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            connection.execute(
                "INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(memory_id) DO UPDATE "
                "SET version=version+1,payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                (identity, self.owner_scope, 1, "ACTIVE", "feedback_rate_state",
                 state.task_id, dumps({"policy_version": state.policy_version}),
                 dumps(state), now, now))
            connection.commit(); return state
        finally:
            connection.close()


class SQLiteFeedbackDecisionStore:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    def append(self, fact: PublicProgressFact,
               decision: FeedbackDecision) -> FeedbackDecision:
        if fact.task_id != decision.task_id:
            raise InteractionValidationError("feedback decision task differs")
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            prior = connection.execute(
                "SELECT task_id,action,reason_code,message,fact_refs_json,policy_version "
                "FROM feedback_decisions WHERE decision_id=?", (decision.decision_id,)).fetchone()
            expected = (decision.task_id, decision.action, decision.reason_code,
                        decision.message, dumps(decision.fact_refs), decision.policy_version)
            if prior is None:
                connection.execute(
                    "INSERT INTO feedback_decisions VALUES(?,?,?,?,?,?,?,?)",
                    (decision.decision_id, decision.task_id, decision.action,
                     decision.reason_code, decision.message, dumps(decision.fact_refs),
                     decision.policy_version, datetime.now(timezone.utc).isoformat()))
                connection.commit()
            elif tuple(prior) != expected:
                raise InteractionValidationError("feedback decision identity conflict")
            return decision
        finally:
            connection.close()

    def has_fact(self, fact_id: str) -> bool:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            rows = connection.execute(
                "SELECT fact_refs_json FROM feedback_decisions ORDER BY created_at").fetchall()
            return any(fact_id in tuple(loads(row[0])) for row in rows)
        finally:
            connection.close()


__all__ = ["FeedbackWorkItem", "SQLiteCallbackAuthenticationOwner",
           "SQLiteInteractionWorkDiscovery", "SQLiteFeedbackDecisionStore",
           "SQLiteFeedbackRateState", "SQLitePatrolCandidateConsumer",
           "SQLitePatrolDecisionStore", "SQLiteProtectedRawPayloadOwner"]
