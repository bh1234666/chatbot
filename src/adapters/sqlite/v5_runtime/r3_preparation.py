"""D3-only durable owners prepared without consuming unfinished A3/C3 exports."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3
from typing import Any, Mapping

from src.domain.agent_runtime import (
    ActiveTaskBinding, ParticipantConversationKey, TaskMailboxItem,
)
from src.domain.agent_runtime.errors import ContractMismatch, StaleFence

from ._base import dumps, loads


PARTICIPANT_KEY_FIELDS = (
    "deployment_id", "owner_scope", "channel_kind", "endpoint_id",
    "conversation_kind", "conversation_id", "participant_id",
)


def _participant_key(value: Mapping[str, Any], *, deployment_id: str,
                     owner_scope: str) -> dict[str, str]:
    if type(value) is not dict or set(value) != set(PARTICIPANT_KEY_FIELDS):
        raise ValueError("participant key must contain the exact fields")
    key = {name: str(value[name]) for name in PARTICIPANT_KEY_FIELDS}
    if any(not item for item in key.values()):
        raise ValueError("participant key fields must be non-empty")
    if key["deployment_id"] != deployment_id or key["owner_scope"] != owner_scope:
        raise PermissionError("participant key deployment or owner differs")
    return key


class SQLiteParticipantTaskIndex:
    """Exact full-key persistence/query owner; A3 value adaptation remains unbound."""

    def __init__(self, database_path: Path, *, deployment_id: str,
                 owner_scope: str) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope

    def _identity(self, key: Mapping[str, str]) -> str:
        digest = hashlib.sha256(dumps(dict(key)).encode()).hexdigest()
        return f"participant-task:{self.deployment_id}:{digest}"

    def bind(self, key_value: Mapping[str, Any], *, task_id: str,
             expected_version: int = 0) -> Mapping[str, Any]:
        key = _participant_key(key_value, deployment_id=self.deployment_id,
                               owner_scope=self.owner_scope)
        if not task_id or type(expected_version) is not int or expected_version < 0:
            raise ValueError("participant task binding input is invalid")
        identity = self._identity(key)
        now = datetime.now(timezone.utc).isoformat()
        connection = sqlite3.connect(self.database_path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            task = connection.execute(
                "SELECT state FROM agent_tasks WHERE deployment_id=? AND owner_scope=? "
                "AND task_id=?", (self.deployment_id, self.owner_scope, task_id)).fetchone()
            if task is None or task["state"] in {"COMPLETED", "FAILED", "CANCELED"}:
                raise ValueError("participant binding requires a current nonterminal task")
            prior = connection.execute(
                "SELECT version,payload_json FROM memories WHERE memory_id=? AND owner_scope=? "
                "AND kind='participant_task_binding'", (identity, self.owner_scope)).fetchone()
            actual = 0 if prior is None else int(prior["version"])
            if actual != expected_version:
                raise ValueError("participant task binding version conflict")
            value = {"participant_key": key, "task_id": task_id,
                     "version": actual + 1, "updated_at": now}
            if prior is None:
                connection.execute(
                    "INSERT INTO memories(memory_id,owner_scope,version,status,kind,source,"
                    "verification_facts_json,payload_json,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (identity, self.owner_scope, 1, "ACTIVE", "participant_task_binding",
                     task_id, dumps({"participant_key_sha256": identity.rsplit(":", 1)[-1]}),
                     dumps(value), now, now))
            else:
                connection.execute(
                    "UPDATE memories SET version=?,status='ACTIVE',source=?,payload_json=?,updated_at=? "
                    "WHERE memory_id=? AND owner_scope=? AND version=?",
                    (actual + 1, task_id, dumps(value), now, identity,
                     self.owner_scope, actual))
            connection.commit()
            return value
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def lookup(self, key_value: Mapping[str, Any]) -> Mapping[str, Any] | None:
        key = _participant_key(key_value, deployment_id=self.deployment_id,
                               owner_scope=self.owner_scope)
        identity = self._identity(key)
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT version,payload_json FROM memories WHERE memory_id=? AND owner_scope=? "
                "AND kind='participant_task_binding' AND status='ACTIVE'",
                (identity, self.owner_scope)).fetchone()
            if row is None:
                return None
            value = loads(row["payload_json"])
            if value.get("participant_key") != key:
                raise RuntimeError("participant key hash/payload mismatch")
            task = connection.execute(
                "SELECT task_id,goal_revision,version,activation_epoch,lease_epoch,fencing_token,"
                "mailbox_watermark,state FROM agent_tasks WHERE deployment_id=? AND owner_scope=? "
                "AND task_id=?", (self.deployment_id, self.owner_scope,
                                  value["task_id"])).fetchone()
            if task is None or task["state"] in {"COMPLETED", "FAILED", "CANCELED"}:
                return None
            latest = connection.execute(
                "SELECT COALESCE(MAX(queue_sequence),0) FROM agent_task_mailbox WHERE "
                "deployment_id=? AND owner_scope=? AND task_id=?",
                (self.deployment_id, self.owner_scope, value["task_id"])).fetchone()[0]
            return {"participant_key": key, "binding_version": int(row["version"]),
                    "next_queue_sequence": int(latest) + 1, **dict(task)}
        finally:
            connection.close()

    # Frozen A3 ParticipantTaskBindingRecordPort -----------------------
    def get_exact(self, key: Mapping[str, str]) -> ActiveTaskBinding | None:
        participant_key = ParticipantConversationKey.from_mapping(dict(key))
        value = self.lookup(dict(participant_key.as_mapping()))
        if value is None:
            return None
        return ActiveTaskBinding(
            participant_key=participant_key, task_id=str(value["task_id"]),
            goal_revision=int(value["goal_revision"]),
            task_revision=int(value["version"]),
            activation_epoch=int(value["activation_epoch"]),
            lease_epoch=int(value["lease_epoch"]),
            fencing_token=int(value["fencing_token"]),
            next_queue_sequence=int(value["next_queue_sequence"]))

    def reserve_and_append_exact(
            self, key: Mapping[str, str], expected: ActiveTaskBinding,
            item: TaskMailboxItem) -> tuple[ActiveTaskBinding, TaskMailboxItem]:
        participant_key = ParticipantConversationKey.from_mapping(dict(key))
        if expected.participant_key != participant_key or item.task_id != expected.task_id:
            raise StaleFence("active mailbox binding identity differs")
        if item.queue_sequence != expected.next_queue_sequence:
            raise StaleFence("mailbox queue sequence is stale")
        identity = self._identity(participant_key.as_mapping())
        connection = sqlite3.connect(self.database_path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            record = connection.execute(
                "SELECT payload_json FROM memories WHERE memory_id=? AND owner_scope=? "
                "AND kind='participant_task_binding' AND status='ACTIVE'",
                (identity, self.owner_scope)).fetchone()
            task = connection.execute(
                "SELECT goal_revision,version,activation_epoch,lease_epoch,fencing_token,state "
                "FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?",
                (self.deployment_id, self.owner_scope, expected.task_id)).fetchone()
            if record is None or task is None or loads(record["payload_json"]).get("task_id") != expected.task_id:
                raise StaleFence("active binding changed before mailbox append")
            actual = (int(task["goal_revision"] or 0), int(task["version"]),
                      int(task["activation_epoch"]), int(task["lease_epoch"]),
                      int(task["fencing_token"]))
            wanted = (expected.goal_revision, expected.task_revision,
                      expected.activation_epoch, expected.lease_epoch,
                      expected.fencing_token)
            if actual != wanted or task["state"] in {"COMPLETED", "FAILED", "CANCELED"}:
                raise StaleFence("task fence changed before mailbox append")
            prior = connection.execute(
                "SELECT payload_hash FROM agent_task_mailbox WHERE deployment_id=? "
                "AND owner_scope=? AND task_id=? AND client_message_id=?",
                (self.deployment_id, self.owner_scope, item.task_id,
                 item.client_message_id)).fetchone()
            if prior is not None:
                if prior["payload_hash"] != item.payload_hash:
                    raise ContractMismatch("mailbox idempotency conflict")
                connection.commit()
                return expected, item
            latest = connection.execute(
                "SELECT COALESCE(MAX(queue_sequence),0) FROM agent_task_mailbox WHERE "
                "deployment_id=? AND owner_scope=? AND task_id=?",
                (self.deployment_id, self.owner_scope, item.task_id)).fetchone()[0]
            if item.queue_sequence != int(latest) + 1:
                raise StaleFence("mailbox queue reservation changed")
            connection.execute(
                "INSERT INTO agent_task_mailbox VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.deployment_id, self.owner_scope, item.task_id, item.queue_sequence,
                 item.mailbox_item_id, item.goal_revision, item.task_revision,
                 item.activation_epoch, item.lease_epoch, item.fencing_token,
                 item.action, item.mode, item.client_message_id, item.observation_id,
                 item.participant_scope, item.content_ref, item.payload_hash, item.status,
                 item.created_at.isoformat(),
                 None if item.applied_at is None else item.applied_at.isoformat()))
            connection.commit()
            advanced = ActiveTaskBinding(
                expected.participant_key, expected.task_id, expected.goal_revision,
                expected.task_revision, expected.activation_epoch, expected.lease_epoch,
                expected.fencing_token, expected.next_queue_sequence + 1)
            return advanced, item
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def put_exact(self, key: Mapping[str, str], value: ActiveTaskBinding) -> None:
        participant_key = ParticipantConversationKey.from_mapping(dict(key))
        if participant_key != value.participant_key:
            raise ValueError("participant binding key/value differs")
        current = self.lookup(dict(key))
        expected = 0 if current is None else int(current["binding_version"])
        stored = self.bind(dict(key), task_id=value.task_id,
                           expected_version=expected)
        if int(stored["version"]) != expected + 1:
            raise RuntimeError("participant binding did not advance")

    def delete_exact(self, key: Mapping[str, str], expected_task_id: str) -> bool:
        participant_key = ParticipantConversationKey.from_mapping(dict(key))
        identity = self._identity(participant_key.as_mapping())
        connection = sqlite3.connect(self.database_path, timeout=5.0, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE memories SET status='INACTIVE',updated_at=? WHERE memory_id=? "
                "AND owner_scope=? AND kind='participant_task_binding' AND source=? "
                "AND status='ACTIVE'",
                (datetime.now(timezone.utc).isoformat(), identity,
                 self.owner_scope, expected_task_id)).rowcount
            connection.commit()
            return changed == 1
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def keys_for_task(self, task_id: str, *, limit: int = 16
                      ) -> tuple[ParticipantConversationKey, ...]:
        if not task_id or not 1 <= limit <= 64:
            raise ValueError("participant binding query is invalid")
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            rows = connection.execute(
                "SELECT payload_json FROM memories WHERE owner_scope=? "
                "AND kind='participant_task_binding' AND status='ACTIVE' AND source=? "
                "ORDER BY memory_id LIMIT ?", (self.owner_scope, task_id, limit)).fetchall()
            return tuple(ParticipantConversationKey.from_mapping(
                loads(row[0])["participant_key"]) for row in rows)
        finally:
            connection.close()


class SQLitePatrolFeedbackPreparation:
    """Read-only durable work discovery pending C3 consumer exports."""

    def __init__(self, database_path: Path, *, deployment_id: str,
                 owner_scope: str) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope

    def patrol_candidates(self, *, limit: int = 32) -> tuple[Mapping[str, Any], ...]:
        if not 1 <= limit <= 128:
            raise ValueError("patrol discovery limit is invalid")
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT claim_id,channel_kind,endpoint_id,conversation_kind,conversation_id,"
                "candidate_ids_json,created_at FROM observation_claims WHERE deployment_id=? "
                "AND owner_scope=? AND status='CANDIDATE' ORDER BY created_at,claim_id LIMIT ?",
                (self.deployment_id, self.owner_scope, limit)).fetchall()
            return tuple({**dict(row),
                          "candidate_ids": tuple(loads(row["candidate_ids_json"]))}
                         for row in rows)
        finally:
            connection.close()

    def feedback_facts(self, *, after: str = "", limit: int = 32
                       ) -> tuple[Mapping[str, Any], ...]:
        if not 1 <= limit <= 128:
            raise ValueError("feedback discovery limit is invalid")
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT fact_id,task_id,activation_epoch,state,kind,public_json,source_event_ref,"
                "occurred_at FROM public_progress_facts WHERE deployment_id=? AND owner_scope=? "
                "AND fact_id>? ORDER BY fact_id LIMIT ?",
                (self.deployment_id, self.owner_scope, after, limit)).fetchall()
            return tuple({**dict(row), "public": loads(row["public_json"])} for row in rows)
        finally:
            connection.close()

    @staticmethod
    def readiness() -> Mapping[str, Any]:
        return {"state": "AWAITING_A3_C3_EXPORTS", "ready": False,
                "durable_discovery_ready": True,
                "consumer_interfaces_bound": False,
                "provider_effect_count": 0}


__all__ = ["PARTICIPANT_KEY_FIELDS", "SQLiteParticipantTaskIndex",
           "SQLitePatrolFeedbackPreparation"]
