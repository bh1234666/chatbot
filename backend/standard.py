from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from typing import Any

from .domain import DomainFault, Principal, Store, future, new_id, scope_contains, utc_now
from .persona import redact_public
from .dream_tasks import DreamTaskRunner
from .dream_retrieval import DreamRetrievalMaintenanceBridge, RETRIEVAL_CATEGORIES
from .dream_artifact_content import DreamArtifactContentBridge, CONTENT_CATEGORIES
from .dream_storage import DreamStorageMaintenanceBridge, STORAGE_CATEGORIES


# A submit observer may run before the Runtime claims the operation. Track that
# gap once per handle, even for jobs admitted *after* the submit observer ran.
_DREAM_FOREGROUND = """
    SELECT owner_scope FROM operations WHERE status='running' AND kind IN ('chat','qq.inbound')
    UNION ALL
    SELECT o.owner_scope FROM dream_foreground f JOIN operations o ON o.handle_id=f.handle_id
    WHERE o.status NOT IN ('completed','failed','canceled','unknown')
"""


class StandardServices:
    def __init__(self, store: Store, memory_retrieval=None, *, artifact_recovery_control=None, defer_worker=False):
        self.store = store
        self.memory_retrieval = memory_retrieval
        self.runtime = None
        self.artifact_recovery_control = artifact_recovery_control
        self._dream_stop = threading.Event()
        self._dream_wake = threading.Event()
        self._dream_artifact_admission_lock = threading.RLock()
        self._dream_artifact_cursor = None  # Load from this store; zero requests a full replay.
        self._dream_artifact_backlog = False
        self._dream_artifact_scan_after = 0.0
        with store.connect() as connection:
            connection.executescript("""
            CREATE TABLE IF NOT EXISTS personas(
              persona_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,version INTEGER NOT NULL,
              status TEXT NOT NULL,data_json TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS persona_bindings(
              binding_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,
              persona_id TEXT NOT NULL,persona_version INTEGER NOT NULL,target_scope TEXT NOT NULL,
              priority INTEGER NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memories(
              memory_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,
              kind TEXT NOT NULL,source TEXT NOT NULL,verification_facts_json TEXT NOT NULL,payload_json TEXT NOT NULL,
              created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memory_supersessions(
              new_memory_id TEXT PRIMARY KEY,old_memory_id TEXT NOT NULL,owner_scope TEXT NOT NULL,
              reason TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memory_preferences(
              preference_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,version INTEGER NOT NULL,
              data_json TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS observations(
              observation_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,idempotency_key TEXT NOT NULL,
              memory_id TEXT NOT NULL,data_json TEXT NOT NULL,created_at TEXT NOT NULL,
              UNIQUE(owner_scope,idempotency_key));
            CREATE TABLE IF NOT EXISTS maintenance_work(
              maintenance_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,definition_id TEXT NOT NULL,
              target_scope TEXT NOT NULL,idempotency_key TEXT NOT NULL,version INTEGER NOT NULL,
              status TEXT NOT NULL,activation_epoch INTEGER NOT NULL,lease_id TEXT,
              fencing_token INTEGER,progress_json TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
              definition_version INTEGER NOT NULL DEFAULT 1,watermark TEXT NOT NULL DEFAULT '',
              attempt INTEGER NOT NULL DEFAULT 0,next_eligible_at TEXT,pause_reason TEXT,
              UNIQUE(owner_scope,idempotency_key));
            CREATE TABLE IF NOT EXISTS maintenance_commands(
              maintenance_id TEXT PRIMARY KEY,handle_id TEXT UNIQUE NOT NULL);
            CREATE TABLE IF NOT EXISTS maintenance_circuits(
              definition_id TEXT NOT NULL,target_scope TEXT NOT NULL,status TEXT NOT NULL,
              reason TEXT NOT NULL,failures INTEGER NOT NULL,opened_at TEXT NOT NULL,expires_at TEXT NOT NULL,
              PRIMARY KEY(definition_id,target_scope));
            CREATE TABLE IF NOT EXISTS maintenance_definitions(
              definition_id TEXT PRIMARY KEY,category TEXT NOT NULL,is_dream INTEGER NOT NULL,
              priority INTEGER NOT NULL,preemptible INTEGER NOT NULL,payload_json TEXT NOT NULL,
              owner_scope TEXT,version INTEGER NOT NULL DEFAULT 1,status TEXT NOT NULL DEFAULT 'PUBLISHED',
              created_at TEXT,updated_at TEXT);
            CREATE TABLE IF NOT EXISTS dream_resource_fences(
              resource_key TEXT PRIMARY KEY,current_fencing INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS dream_preemptions(
              interactive_handle_id TEXT NOT NULL,maintenance_id TEXT NOT NULL,interactive_lease_id TEXT NOT NULL,
              status TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(interactive_handle_id,maintenance_id));
            CREATE INDEX IF NOT EXISTS dream_preemptions_active_maintenance
              ON dream_preemptions(maintenance_id,interactive_handle_id) WHERE status='ACTIVE';
            CREATE INDEX IF NOT EXISTS operations_dream_foreground
              ON operations(owner_scope) WHERE status='running' AND kind IN ('chat','qq.inbound');
            CREATE TABLE IF NOT EXISTS dream_foreground(handle_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS dream_artifact_progress(
              deployment_id TEXT NOT NULL,content_bound INTEGER NOT NULL,
              event_id TEXT NOT NULL,policy_json TEXT NOT NULL,deferred_scopes_json TEXT NOT NULL,
              PRIMARY KEY(deployment_id,content_bound));
            CREATE TABLE IF NOT EXISTS maintenance_candidates(
              candidate_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,definition_id TEXT NOT NULL,
              definition_version INTEGER NOT NULL,target_scope TEXT NOT NULL,watermark TEXT NOT NULL,
              trigger_fingerprint TEXT NOT NULL,status TEXT NOT NULL,fact_json TEXT NOT NULL,created_at TEXT NOT NULL,
              UNIQUE(owner_scope,definition_id,target_scope,watermark));
            CREATE TABLE IF NOT EXISTS maintenance_schedule_keys(
              owner_scope TEXT NOT NULL,definition_id TEXT NOT NULL,target_scope TEXT NOT NULL,
              watermark TEXT NOT NULL,request_idempotency_key TEXT NOT NULL,maintenance_id TEXT NOT NULL,
              handle_id TEXT NOT NULL,created_at TEXT NOT NULL,
              PRIMARY KEY(owner_scope,definition_id,target_scope,watermark));
            CREATE TABLE IF NOT EXISTS dream_task_runs(
              idempotency_token TEXT PRIMARY KEY,maintenance_id TEXT NOT NULL UNIQUE,definition_id TEXT NOT NULL,
              owner_scope TEXT NOT NULL,input_fingerprint TEXT NOT NULL,status TEXT NOT NULL,
              checkpoint_json TEXT NOT NULL,attempt INTEGER NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS dream_memory_candidates(
              content_hash TEXT PRIMARY KEY,memory_id TEXT NOT NULL UNIQUE,owner_scope TEXT NOT NULL,
              definition_id TEXT NOT NULL,source_memory_id TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS kb_nodes(
              owner_scope TEXT NOT NULL,node_id TEXT NOT NULL,version INTEGER NOT NULL,watermark TEXT NOT NULL,
              data_json TEXT NOT NULL,supersedes_json TEXT NOT NULL,producer TEXT NOT NULL,updated_at TEXT NOT NULL,
              PRIMARY KEY(owner_scope,node_id));
            CREATE TABLE IF NOT EXISTS kb_edges(
              owner_scope TEXT NOT NULL,edge_id TEXT NOT NULL,version INTEGER NOT NULL,watermark TEXT NOT NULL,
              from_node_id TEXT NOT NULL,to_node_id TEXT NOT NULL,data_json TEXT NOT NULL,
              supersedes_json TEXT NOT NULL,producer TEXT NOT NULL,updated_at TEXT NOT NULL,
              PRIMARY KEY(owner_scope,edge_id));
            CREATE TABLE IF NOT EXISTS artifact_search_index(
              owner_scope TEXT NOT NULL,artifact_id TEXT NOT NULL,source_version INTEGER NOT NULL,
              index_hash TEXT NOT NULL,producer TEXT NOT NULL,parent_artifact_id TEXT NOT NULL,
              source_hash TEXT NOT NULL,text_hash TEXT,thumbnail_hash TEXT,visibility_fingerprint TEXT,
              status TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(owner_scope,artifact_id));
            """)
            definition_columns = {row[1] for row in connection.execute("PRAGMA table_info(maintenance_definitions)")}
            for name, ddl in (("owner_scope", "TEXT"), ("version", "INTEGER NOT NULL DEFAULT 1"),
                              ("status", "TEXT NOT NULL DEFAULT 'PUBLISHED'"),
                              ("created_at", "TEXT"), ("updated_at", "TEXT")):
                if name not in definition_columns:
                    connection.execute(f"ALTER TABLE maintenance_definitions ADD COLUMN {name} {ddl}")
            work_columns = {row[1] for row in connection.execute("PRAGMA table_info(maintenance_work)")}
            for name, ddl in (("definition_version", "INTEGER NOT NULL DEFAULT 1"),
                              ("watermark", "TEXT NOT NULL DEFAULT ''"),
                              ("attempt", "INTEGER NOT NULL DEFAULT 0"),
                              ("next_eligible_at", "TEXT"), ("pause_reason", "TEXT")):
                if name not in work_columns:
                    connection.execute(f"ALTER TABLE maintenance_work ADD COLUMN {name} {ddl}")
            # Admission scales with pending work, while original owners retain
            # every eligibility and authority check in their own transaction.
            connection.execute("CREATE INDEX IF NOT EXISTS maintenance_work_waiting_v1 "
                "ON maintenance_work(definition_id,next_eligible_at,updated_at,created_at) WHERE status='WAITING'")
            connection.execute("CREATE INDEX IF NOT EXISTS maintenance_work_running_v1 "
                "ON maintenance_work(definition_id,maintenance_id) WHERE status='RUNNING'")
            connection.execute("CREATE INDEX IF NOT EXISTS maintenance_candidates_pending_v1 "
                "ON maintenance_candidates(created_at,candidate_id,definition_id,target_scope) WHERE status='CANDIDATE'")
            connection.execute("UPDATE maintenance_work SET watermark=idempotency_key WHERE watermark='' OR watermark IS NULL")
            connection.execute(
                "INSERT OR IGNORE INTO maintenance_schedule_keys"
                "(owner_scope,definition_id,target_scope,watermark,request_idempotency_key,maintenance_id,handle_id,created_at) "
                "SELECT w.owner_scope,w.definition_id,w.target_scope,w.watermark,w.idempotency_key,"
                "w.maintenance_id,c.handle_id,w.created_at FROM maintenance_work w "
                "JOIN maintenance_commands c ON c.maintenance_id=w.maintenance_id")
        self.dream_runner = DreamTaskRunner()
        with store._write_lock, store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._register_default_dream_catalog(connection)
            connection.execute("DELETE FROM dream_foreground WHERE NOT EXISTS ("
                "SELECT 1 FROM operations o WHERE o.handle_id=dream_foreground.handle_id "
                "AND o.status NOT IN ('completed','failed','canceled','unknown'))")
            self._recover_interrupted_dream_work(connection)
            connection.commit()
        self._dream_worker = threading.Thread(target=self._dream_loop, name="dream-maintenance", daemon=True)
        if not defer_worker:
            self.start_worker()

    def start_worker(self):
        self._dream_worker.start()

    def _register_default_dream_catalog(self, connection) -> None:
        now, deployment_scope = utc_now(), f"deployment/{self.store.deployment_id}"
        definitions = [{"definition_id": "dream.orphan-repair", "category": "orphan_chain_repair",
                        "priority": 0, "preemptible": True,
                        "repairs": ["orphan_chain", "wake", "projection"],
                        "forbidden": ["complete_user_contract", "external_delivery"],
                        "max_batch": 1, "max_attempts": 3}]
        definitions.extend(self.dream_runner.catalog.list())
        for definition in definitions:
            definition_id = str(definition["definition_id"])
            payload = {**definition, "enabled": True, "catalog_source": "standard.composition_root"}
            inserted = connection.execute(
                "INSERT OR IGNORE INTO maintenance_definitions"
                "(definition_id,category,is_dream,priority,preemptible,payload_json,owner_scope,version,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (definition_id, definition["category"], 1, int(definition.get("priority", 0)),
                 1 if definition.get("preemptible", True) else 0,
                 json.dumps(payload, ensure_ascii=False), deployment_scope, 1, "ENABLED", now, now)).rowcount
            if inserted:
                self.store._append_event(connection, f"maintenance-definition:{definition_id}",
                                         "maintenance.definition_registered", "system:composition-root",
                                         {"definition_id": definition_id, "category": definition["category"],
                                          "version": 1, "status": "ENABLED", "preemptible": True})

    def _recover_interrupted_dream_work(self, connection, *, runtime_assignments_only=False) -> None:
        rows = connection.execute(
            "SELECT w.* FROM maintenance_work w JOIN maintenance_definitions d ON d.definition_id=w.definition_id "
            "WHERE d.is_dream=1 AND w.status='RUNNING'").fetchall()
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for row in rows:
            progress = json.loads(row["progress_json"] or "{}")
            assignments = progress.get("runtime_assignments") or []
            if runtime_assignments_only and not assignments:
                continue
            if assignments and "runtime_execution_ownership" in tables:
                from . import runtime_ownership
                owner = runtime_ownership.read(self.store, connection, assignments[-1]["task_id"])
                if runtime_ownership.live(owner):
                    continue
                if runtime_assignments_only and (owner is None or owner['status'] != 'ACTIVE'):
                    continue
            elif runtime_assignments_only:
                continue
            if row["lease_id"] and "resource_leases" in tables:
                connection.execute(
                    "UPDATE resource_leases SET status='REVOKED',fencing_token=fencing_token+1 "
                    "WHERE lease_id=? AND status='ACTIVE'", (row["lease_id"],))
            progress = json.loads(row["progress_json"] or "{}")
            checkpoint = dict(progress.get("checkpoint") or {})
            checkpoint.update({"recovered_after_restart": True, "resume_required": True,
                               "checkpoint_epoch": int(row["activation_epoch"]),
                               "prior_lease_id": checkpoint.get("prior_lease_id") or row["lease_id"],
                               "prior_fencing_token": (checkpoint.get("prior_fencing_token")
                                                       if checkpoint.get("prior_fencing_token") is not None
                                                       else row["fencing_token"])})
            progress.update({"checkpoint": checkpoint, "recovery": "backend_restart"})
            connection.execute(
                "UPDATE maintenance_work SET status='WAITING',version=version+1,"
                "activation_epoch=activation_epoch+1,lease_id=NULL,fencing_token=NULL,"
                "progress_json=?,next_eligible_at=?,updated_at=? WHERE maintenance_id=?",
                (json.dumps(progress, ensure_ascii=False), utc_now(), utc_now(), row["maintenance_id"]))
            handle = connection.execute("SELECT handle_id FROM maintenance_commands WHERE maintenance_id=?",
                                        (row["maintenance_id"],)).fetchone()
            if handle:
                connection.execute(
                    "UPDATE operations SET status='waiting',updated_at=? WHERE handle_id=? "
                    "AND status NOT IN ('completed','failed','canceled','unknown')",
                    (utc_now(), handle["handle_id"]))
                self.store._append_public_event(
                    connection, handle["handle_id"], "recovery",
                    {"stage": "resuming", "status": "waiting", "reason": "backend_restart"},
                    "scheduler")
            self.store._append_event(connection, f"maintenance:{row['maintenance_id']}",
                                     "maintenance.recovered", "scheduler",
                                     {"from_status": "RUNNING",
                                      "activation_epoch": row["activation_epoch"] + 1,
                                      "resumed_epoch": row["activation_epoch"] + 1,
                                      "old_epoch_write_accepted": False,
                                      "checkpoint": checkpoint,
                                      "operation_id": handle["handle_id"] if handle else None},
                                     correlation_id=handle["handle_id"] if handle else None)

    def bind_runtime(self, runtime) -> None:
        self.runtime = runtime
        from .dream_execution import DreamRuntimeAssignmentBridge
        self._runtime_assignments = DreamRuntimeAssignmentBridge(self, runtime)
        self.store.runtime_assignment_owner = self._runtime_assignments
        runtime.add_terminal_observer(self._runtime_assignments.settle)
        runtime.add_submit_observer(self._preempt_dream_for_interactive)
        runtime.add_terminal_observer(self._interactive_terminal)

    def request_stop(self) -> None:
        self._dream_stop.set()
        self._dream_wake.set()

    def _automatic_dream_stop_event(self):
        # Explicit offline owner calls remain available after close/recovery.
        return self._dream_stop if threading.current_thread() is self._dream_worker else None

    def _automatic_dream_stopping(self):
        stop = self._automatic_dream_stop_event()
        return stop is not None and stop.is_set()

    def close(self, timeout: float = 3.0) -> None:
        self.request_stop()
        # Persist an interruption before the backend is replaced.  Keeping the
        # work row RUNNING while revoking its lease lets the next instance use
        # the normal startup recovery path; an old worker can only be fenced.
        checkpoint_error = None
        try:
            self._checkpoint_running_dream_work()
        except Exception as exc:
            checkpoint_error = exc
        finally:
            self._dream_wake.set()
            if self._dream_worker.ident is not None and self._dream_worker is not threading.current_thread():
                self._dream_worker.join(timeout=max(0.0, float(timeout)))
        if self._dream_worker.is_alive():
            raise DomainFault(503, "DREAM_DRAIN_TIMEOUT", "lifecycle", "Dream worker did not drain",
                              retryable=True, details={"undrained": ["standard:dream-maintenance"]}) from checkpoint_error
        if checkpoint_error is not None:
            raise checkpoint_error

    def _checkpoint_running_dream_work(self) -> int:
        """Durably fence Dream work interrupted by backend shutdown."""
        count = 0
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT w.* FROM maintenance_work w JOIN maintenance_definitions d "
                "ON d.definition_id=w.definition_id WHERE d.is_dream=1 AND w.status='RUNNING'"
            ).fetchall()
            for row in rows:
                progress = json.loads(row["progress_json"] or "{}")
                if progress.get("recovery") == "shutdown_checkpoint":
                    continue
                checkpoint = dict(progress.get("checkpoint") or {})
                checkpoint.update({
                    "checkpoint_epoch": int(row["activation_epoch"]),
                    "resume_required": True,
                    "phase": checkpoint.get("phase") or "scan",
                    "reason": "backend_shutdown",
                    "prior_lease_id": row["lease_id"],
                    "prior_fencing_token": row["fencing_token"],
                })
                progress.update({"checkpoint": checkpoint, "recovery": "shutdown_checkpoint"})
                if row["lease_id"]:
                    connection.execute(
                        "UPDATE resource_leases SET status='REVOKED',fencing_token=fencing_token+1 "
                        "WHERE lease_id=? AND status='ACTIVE'", (row["lease_id"],))
                connection.execute(
                    "UPDATE maintenance_work SET version=version+1,lease_id=NULL,fencing_token=NULL,"
                    "progress_json=?,updated_at=? WHERE maintenance_id=? AND status='RUNNING'",
                    (json.dumps(progress, ensure_ascii=False), utc_now(), row["maintenance_id"]))
                handle = connection.execute(
                    "SELECT handle_id FROM maintenance_commands WHERE maintenance_id=?",
                    (row["maintenance_id"],)).fetchone()
                self.store._append_event(
                    connection, f"maintenance:{row['maintenance_id']}",
                    "maintenance.shutdown_checkpoint", "scheduler",
                    {"activation_epoch": int(row["activation_epoch"]),
                     "checkpoint": checkpoint,
                     "operation_id": handle["handle_id"] if handle else None},
                    correlation_id=handle["handle_id"] if handle else None)
                count += 1
            connection.commit()
        bridge = getattr(self, "_runtime_assignments", None)
        if bridge is not None:
            bridge.interrupt([row["maintenance_id"] for row in rows], "pause")
        return count

    @staticmethod
    def _view(row, id_name: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"id": row[id_name], "version": row["version"], "status": row["status"],
                "data": data if data is not None else json.loads(row["data_json"])}

    def persona_create(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        definition = body.get("definition")
        if not isinstance(definition, dict):
            raise DomainFault(422, "PERSONA_DEFINITION_REQUIRED", "validation", "definition must be an object")
        persona_id, now = new_id("persona"), utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO personas VALUES(?,?,?,?,?,?,?)",
                               (persona_id, principal.owner_scope, 0, "DRAFT", json.dumps(definition), now, now))
            self.store._append_event(connection, f"persona:{persona_id}", "persona.created",
                                     principal.principal_id, {"version": 0, "status": "DRAFT"})
            connection.commit()
        return self.persona_get(principal, persona_id)

    def persona_get(self, principal: Principal, persona_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM personas WHERE persona_id=? AND owner_scope=?",
                                     (persona_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "PERSONA_NOT_FOUND", "not_found", "Persona was not found")
        return redact_public(self._view(row, "persona_id"))

    def persona_list(self, principal: Principal, status: str | None = None) -> list[dict[str, Any]]:
        query, params = "SELECT * FROM personas WHERE owner_scope=?", [principal.owner_scope]
        if status:
            query += " AND status=?"; params.append(status)
        query += " ORDER BY created_at"
        with self.store.connect() as connection:
            return [redact_public(self._view(row, "persona_id"))
                    for row in connection.execute(query, params).fetchall()]

    def persona_update(self, principal: Principal, persona_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._persona_mutate(principal, persona_id, body, "update")

    def persona_transition(self, principal: Principal, persona_id: str, body: dict[str, Any], action: str) -> dict[str, Any]:
        return self._persona_mutate(principal, persona_id, body, action)

    def _persona_mutate(self, principal: Principal, persona_id: str, body: dict[str, Any], action: str) -> dict[str, Any]:
        expected = body.get("expected_version")
        if not isinstance(expected, int):
            raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
        transitions = {"validate": ({"DRAFT"}, "VALIDATED"), "enter_shadow": ({"VALIDATED"}, "SHADOW"),
                       "exit_shadow": ({"SHADOW"}, "VALIDATED"), "publish": ({"VALIDATED", "SHADOW"}, "PUBLISHED"),
                       "deprecate": ({"PUBLISHED"}, "DEPRECATED"),
                       "archive": ({"DRAFT", "VALIDATED", "SHADOW", "DEPRECATED"}, "ARCHIVED")}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM personas WHERE persona_id=? AND owner_scope=?",
                                     (persona_id, principal.owner_scope)).fetchone()
            if not row:
                connection.rollback(); raise DomainFault(404, "PERSONA_NOT_FOUND", "not_found", "Persona was not found")
            if row["version"] != expected:
                connection.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale")
            data, status = json.loads(row["data_json"]), row["status"]
            if action == "update":
                if status not in {"DRAFT", "VALIDATED"}:
                    connection.rollback(); raise DomainFault(409, "STATE_CONFLICT", "conflict", "Published Persona is immutable")
                patch = body.get("patch") or body.get("payload") or {}
                if not isinstance(patch, dict):
                    connection.rollback(); raise DomainFault(422, "PATCH_INVALID", "validation", "patch must be an object")
                data.update(patch); status = "DRAFT"
            else:
                sources, target = transitions[action]
                if status not in sources:
                    connection.rollback(); raise DomainFault(409, "STATE_CONFLICT", "conflict", f"Cannot {action} from {status}")
                if action == "validate" and not all(isinstance(data.get(key), str) and data[key].strip()
                                                     for key in ("name", "system_prompt")):
                    connection.rollback(); raise DomainFault(422, "PERSONA_INVALID", "validation",
                                                              "Persona requires name and system_prompt")
                status = target
            connection.execute("UPDATE personas SET version=version+1,status=?,data_json=?,updated_at=? WHERE persona_id=?",
                               (status, json.dumps(data), utc_now(), persona_id))
            self.store._append_event(connection, f"persona:{persona_id}", f"persona.{action}",
                                     principal.principal_id, {"version": expected + 1, "status": status})
            connection.commit()
        return self.persona_get(principal, persona_id)

    def persona_bind(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        persona = self.persona_get(principal, str(body.get("persona_id", "")))
        if persona["status"] != "PUBLISHED" or persona["version"] != body.get("persona_version"):
            raise DomainFault(409, "PERSONA_NOT_PUBLISHED", "conflict", "Binding requires the exact published Persona version")
        scope = body.get("target_scope")
        if not isinstance(scope, str) or not scope_contains(principal.owner_scope, scope):
            raise DomainFault(403, "SCOPE_DENIED", "authorization", "Binding target is outside principal scope")
        binding_id, now = new_id("persona-binding"), utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO persona_bindings VALUES(?,?,?,?,?,?,?,?,?)",
                               (binding_id, principal.owner_scope, 0, "DRAFT", persona["id"], persona["version"],
                                scope, int(body.get("priority", 0)), now))
            self.store._append_event(connection, f"persona-binding:{binding_id}", "persona.binding_created",
                                     principal.principal_id, {"persona_id": persona["id"], "target_scope": scope})
            connection.commit()
        return self.binding_get(principal, binding_id)

    def binding_get(self, principal: Principal, binding_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM persona_bindings WHERE binding_id=? AND owner_scope=?",
                                     (binding_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "BINDING_NOT_FOUND", "not_found", "Persona binding was not found")
        data = {key: row[key] for key in ("persona_id", "persona_version", "target_scope", "priority")}
        return self._view(row, "binding_id", data)

    def binding_activate(self, principal: Principal, binding_id: str, expected: int) -> dict[str, Any]:
        binding = self.binding_get(principal, binding_id)
        if binding["version"] != expected or binding["status"] != "DRAFT":
            raise DomainFault(409, "VERSION_OR_STATE_CONFLICT", "conflict", "Binding cannot be activated")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE persona_bindings SET version=version+1,status='ACTIVE' WHERE binding_id=?",
                               (binding_id,))
            self.store._append_event(connection, f"persona-binding:{binding_id}", "persona.binding_activated",
                                     principal.principal_id, {"version": expected + 1})
            connection.commit()
        return self.binding_get(principal, binding_id)

    def persona_resolve(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        scope = body.get("scope")
        if not isinstance(scope, str) or not scope_contains(principal.owner_scope, scope):
            raise DomainFault(403, "SCOPE_DENIED", "authorization", "Resolve scope is outside principal scope")
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT b.*,p.data_json FROM persona_bindings b JOIN personas p ON p.persona_id=b.persona_id "
                "WHERE b.owner_scope=? AND b.status='ACTIVE' AND (?=b.target_scope OR ? LIKE b.target_scope||'/%') "
                "ORDER BY length(b.target_scope) DESC,b.priority DESC,b.binding_id LIMIT 1",
                (principal.owner_scope, scope, scope)).fetchone()
        resolution = None if not row else {"persona_id": row["persona_id"], "persona_version": row["persona_version"],
                                           "binding_id": row["binding_id"],
                                           "public_view": redact_public(json.loads(row["data_json"]))}
        material = json.dumps({"scope": scope, "channel": body.get("channel"), "tags": body.get("tags") or [],
                               "input_fingerprint": body.get("input_fingerprint"), "resolution": resolution},
                              sort_keys=True, separators=(",", ":"))
        return {"resolution": resolution, "fingerprint": hashlib.sha256(material.encode()).hexdigest()}

    def memory_submit(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        kind, source, payload = body.get("kind"), body.get("source"), body.get("payload")
        scope = body.get("scope")
        if not isinstance(scope, str) or not scope_contains(principal.owner_scope, scope):
            raise DomainFault(403, "SCOPE_DENIED", "authorization", "Memory scope is outside principal scope")
        if not isinstance(kind, str) or not isinstance(source, str) or not isinstance(payload, dict):
            raise DomainFault(422, "MEMORY_INVALID", "validation", "kind, source and object payload are required")
        memory_id, now = new_id("memory"), utc_now()
        stored = {"scope": scope, **payload}
        supersedes = body.get("supersedes")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if supersedes is not None:
                old = connection.execute(
                    "SELECT memory_id,status FROM memories WHERE memory_id=? AND owner_scope=?",
                    (supersedes, principal.owner_scope)).fetchone()
                if not old or old["status"] != "COMMITTED":
                    connection.rollback()
                    raise DomainFault(409, "MEMORY_SUPERSESSION_INVALID", "conflict",
                                      "Supersession requires an existing committed Memory")
            connection.execute("INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (memory_id, principal.owner_scope, 0, "CANDIDATE", kind, source,
                                json.dumps(body.get("evidence") or []), json.dumps(stored), now, now))
            self.store._append_event(connection, f"memory:{memory_id}", "memory.candidate",
                                     principal.principal_id, {"kind": kind, "scope": scope},
                                     correlation_id=memory_id)
            if supersedes is not None:
                reason = str(body.get("supersession_reason") or "conflicting_fact")
                connection.execute("INSERT INTO memory_supersessions VALUES(?,?,?,?,?)",
                                   (memory_id, supersedes, principal.owner_scope, reason, now))
                self.store._append_event(connection, f"memory:{memory_id}", "memory.superseded",
                                         principal.principal_id,
                                         {"old_memory_id": supersedes, "new_memory_id": memory_id,
                                          "reason": reason, "old_record_mutated": False},
                                         correlation_id=memory_id)
            connection.commit()
        return self.memory_get(principal, memory_id)

    def memory_get(self, principal: Principal, memory_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM memories WHERE memory_id=? AND owner_scope=?",
                                     (memory_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "MEMORY_NOT_FOUND", "not_found", "Memory was not found")
        evidence_column = ("verification_facts_json" if "verification_facts_json" in row.keys()
                           else "evidence_json")
        data = {"kind": row["kind"], "source": row["source"], "evidence": json.loads(row[evidence_column]),
                "payload": json.loads(row["payload_json"])}
        with self.store.connect() as connection:
            parent = connection.execute(
                "SELECT old_memory_id,reason FROM memory_supersessions WHERE new_memory_id=? AND owner_scope=?",
                (memory_id, principal.owner_scope)).fetchone()
            child = connection.execute(
                "SELECT new_memory_id,reason FROM memory_supersessions WHERE old_memory_id=? AND owner_scope=? "
                "ORDER BY created_at DESC LIMIT 1", (memory_id, principal.owner_scope)).fetchone()
        data["supersedes"] = parent["old_memory_id"] if parent else None
        data["superseded_by"] = child["new_memory_id"] if child else None
        data["supersession_reason"] = (parent or child)["reason"] if (parent or child) else None
        result = self._view(row, "memory_id", data)
        if row["status"] == "FORGOTTEN":
            # Withdrawal metadata is outside data: the original payload and
            # its evidence remain byte-for-byte owned by the existing record.
            with self.store.connect() as connection:
                result["revocation"] = self.memory_revocation_view(connection, memory_id, row["updated_at"])
        return result

    @staticmethod
    def memory_revocation_view(connection, memory_id: str, updated_at: str) -> dict[str, Any]:
        """Project original events only after the caller authorizes the memory row."""
        event = connection.execute(
            "SELECT actor_id,occurred_at,payload_json FROM domain_events "
            "WHERE stream_id=? AND event_type='memory.forgotten' ORDER BY stream_seq DESC LIMIT 1",
            (f"memory:{memory_id}",)).fetchone()
        event_payload = json.loads(event["payload_json"]) if event else {}
        return {"status": "FORGOTTEN", "valid_for_action": False, "original_record_retained": True,
                "reason": event_payload.get("reason") or "Withdrawn at the owner's request; original text retained.",
                "reason_recorded": bool(event_payload.get("reason")),
                "actor_id": event["actor_id"] if event else None,
                "revoked_at": event["occurred_at"] if event else updated_at}

    def memory_list(self, principal: Principal, status: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
        query, params = "SELECT memory_id FROM memories WHERE owner_scope=?", [principal.owner_scope]
        if status: query += " AND status=?"; params.append(status)
        if kind: query += " AND kind=?"; params.append(kind)
        with self.store.connect() as connection:
            ids = [row[0] for row in connection.execute(query, params).fetchall()]
        return [self.memory_get(principal, memory_id) for memory_id in ids]

    def memory_transition(self, principal: Principal, memory_id: str, expected: int, action: str,
                          *, reason: str | None = None) -> dict[str, Any]:
        if reason is not None and (not isinstance(reason, str) or not reason.strip() or len(reason) > 1000):
            raise DomainFault(422, "MEMORY_REVOCATION_REASON_INVALID", "validation",
                              "Memory revocation reason must be nonempty text of at most 1000 characters")
        if reason is not None and action != "forget":
            raise DomainFault(422, "MEMORY_REVOCATION_REASON_INVALID", "validation",
                              "A revocation reason applies only to forgetting a memory")
        transitions = {"review": ("CANDIDATE", "REVIEWING"), "commit": ("REVIEWING", "COMMITTED"),
                       "forget": ("COMMITTED", "FORGOTTEN")}
        source, target = transitions[action]
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM memories WHERE memory_id=? AND owner_scope=?",
                                     (memory_id, principal.owner_scope)).fetchone()
            if not row: connection.rollback(); raise DomainFault(404, "MEMORY_NOT_FOUND", "not_found", "Memory was not found")
            if row["version"] != expected or row["status"] != source:
                connection.rollback(); raise DomainFault(409, "VERSION_OR_STATE_CONFLICT", "conflict", "Memory transition is invalid")
            connection.execute("UPDATE memories SET version=version+1,status=?,updated_at=? WHERE memory_id=?",
                               (target, utc_now(), memory_id))
            event_type = {"review": "memory.reviewing", "commit": "memory.committed",
                          "forget": "memory.forgotten"}[action]
            payload = {"from": source, "to": target, "version": expected + 1,
                       "kind": row["kind"], "scope": json.loads(row["payload_json"]).get("scope"),
                       "source": row["source"]}
            if action == "forget":
                payload.update(reason=reason.strip() if reason is not None else
                               "Withdrawn at the owner's request; original text retained.",
                               original_record_retained=True, valid_for_action=False)
            event = self.store._append_event(connection, f"memory:{memory_id}", event_type,
                                             principal.principal_id, payload, correlation_id=memory_id)
            maintenance = getattr(self.memory_retrieval, "maintenance", None)
            if maintenance is not None and action in {"commit", "forget"}:
                maintenance.record(connection, principal.owner_scope, memory_id, principal.principal_id, event, action)
            connection.commit()
        result = self.memory_get(principal, memory_id)
        if maintenance is not None and action in {"commit", "forget"}:
            if action == "commit" and result["data"].get("supersedes"):
                maintenance.apply(self, principal.owner_scope, result["data"]["supersedes"])
            ready = maintenance.apply(self, principal.owner_scope, memory_id, foreground=True)
            if not ready:
                result["retrieval_status"] = "pending"
        elif self.memory_retrieval is not None:
            if action == "commit":
                self.memory_retrieval.committed(principal, result)
                if result["data"].get("supersedes"):
                    self.memory_retrieval.removed(principal, result["data"]["supersedes"])
            elif action == "forget":
                self.memory_retrieval.removed(principal, memory_id)
        return result

    def memory_search(self, principal: Principal, query: str, scope: str, limit: int) -> list[dict[str, Any]]:
        if not scope_contains(principal.owner_scope, scope):
            raise DomainFault(403, "SCOPE_DENIED", "authorization", "Memory search scope is denied")
        if self.memory_retrieval is not None:
            return [self.memory_get(principal, memory_id)
                    for memory_id in self.memory_retrieval.search(principal, query, limit)
                    if scope_contains(scope, self.memory_get(
                        principal, memory_id)["data"]["payload"].get("scope", ""))]
        query_lower = query.lower()
        with self.store.connect() as connection:
            superseded = {row[0] for row in connection.execute(
                "SELECT s.old_memory_id FROM memory_supersessions s JOIN memories n ON n.memory_id=s.new_memory_id "
                "WHERE s.owner_scope=? AND n.status='COMMITTED'", (principal.owner_scope,)).fetchall()}
        return [item for item in self.memory_list(principal, status="COMMITTED")
                if item["id"] not in superseded
                if scope_contains(scope, item["data"]["payload"].get("scope", ""))
                and query_lower in json.dumps(item["data"]["payload"], ensure_ascii=False).lower()][:max(1, min(limit, 100))]

    def observation_append(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        key = body.get("idempotency_key")
        if not isinstance(key, str) or not key:
            raise DomainFault(422, "IDEMPOTENCY_KEY_REQUIRED", "validation", "Observation idempotency_key is required")
        with self.store.connect() as connection:
            existing = connection.execute("SELECT memory_id FROM observations WHERE owner_scope=? AND idempotency_key=?",
                                          (principal.owner_scope, key)).fetchone()
        if existing:
            memory = self.memory_get(principal, existing["memory_id"])
            if memory["status"] == "CANDIDATE":
                memory = self.memory_transition(principal, existing["memory_id"], memory["version"], "review")
            if body.get("commit_after_review") is True and memory["status"] == "REVIEWING":
                memory = self.memory_transition(principal, existing["memory_id"], memory["version"], "commit")
            return self.store.durable_result(principal, "observation.append",
                                             {"memory_id": existing["memory_id"], "deduplicated": True,
                                              "status": memory["status"], "version": memory["version"],
                                              "kind": memory["data"]["kind"],
                                              "source": memory["data"]["source"],
                                              "scope": memory["data"]["payload"]["scope"]})
        memory = self.memory_submit(principal, body)
        observation_id = new_id("observation")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO observations VALUES(?,?,?,?,?,?)",
                               (observation_id, principal.owner_scope, key, memory["id"], json.dumps(body), utc_now()))
            self.store._append_event(connection, f"observation:{observation_id}", "observation.appended",
                                     principal.principal_id, {"memory_id": memory["id"]})
            connection.commit()
        memory = self.memory_transition(principal, memory["id"], memory["version"], "review")
        if body.get("commit_after_review") is True:
            memory = self.memory_transition(principal, memory["id"], memory["version"], "commit")
        return self.store.durable_result(principal, "observation.append",
                                         {"observation_id": observation_id, "memory_id": memory["id"],
                                          "deduplicated": False, "status": memory["status"],
                                          "version": memory["version"], "kind": memory["data"]["kind"],
                                          "source": memory["data"]["source"],
                                          "scope": memory["data"]["payload"]["scope"]})

    def preference_put(self, principal: Principal, preference_id: str, body: dict[str, Any]) -> dict[str, Any]:
        expected = body.get("expected_version")
        payload = body.get("patch") or body.get("payload") or {}
        if not isinstance(expected, int) or not isinstance(payload, dict):
            raise DomainFault(422, "PREFERENCE_INVALID", "validation", "expected_version and payload are required")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM memory_preferences WHERE preference_id=? AND owner_scope=?",
                                     (preference_id, principal.owner_scope)).fetchone()
            current = row["version"] if row else 0
            if current != expected:
                connection.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale")
            data = json.loads(row["data_json"]) if row else {}
            data.update(payload)
            connection.execute("INSERT INTO memory_preferences VALUES(?,?,?,?,?) ON CONFLICT(preference_id) DO UPDATE SET version=excluded.version,data_json=excluded.data_json,updated_at=excluded.updated_at",
                               (preference_id, principal.owner_scope, current + 1, json.dumps(data), utc_now()))
            self.store._append_event(connection, f"memory-preference:{preference_id}", "memory.preference_updated",
                                     principal.principal_id, {"version": current + 1})
            connection.commit()
        return {"id": preference_id, "version": current + 1, "status": "ACTIVE", "data": data}

    @staticmethod
    def validate_patrol_definition(definition: dict[str, Any], *, is_dream: bool) -> None:
        """The original definition owner validates its non-Dream patrol kind."""
        selector = definition.get("selector")
        if (is_dream or definition.get("is_dream") is not False
                or definition.get("category") != "interaction.patrol"
                or definition.get("type") != "patrol"
                or definition.get("executor") != "native-patrol@1"
                or not isinstance(selector, dict)
                or set(selector) != {"channel_kind", "endpoint_id", "conversation_kind", "conversation_id"}
                or selector.get("channel_kind") != "qq" or selector.get("conversation_kind") != "group"
                or any(not isinstance(value, str) or not value for value in selector.values())):
            raise DomainFault(422, "VALIDATION_ERROR", "validation", "Patrol definition type, executor or selector is invalid")

    @staticmethod
    def resolve_patrol_definition(connection, *, owner_scope: str, reference: str,
                                  selector: dict[str, str]) -> dict[str, Any]:
        """Read a real published definition under the caller's original transaction."""
        prefix = "maintenance-definition:"
        try:
            identity, raw_version = reference.removeprefix(prefix).rsplit("@", 1)
            version = int(raw_version)
            if not reference.startswith(prefix) or not identity or version < 1:
                raise ValueError()
        except (AttributeError, TypeError, ValueError):
            raise DomainFault(422, "VALIDATION_ERROR", "validation", "Patrol definition reference requires an exact version") from None
        row = connection.execute("SELECT * FROM maintenance_definitions WHERE definition_id=? AND owner_scope=?",
                                 (identity, owner_scope)).fetchone()
        if row is None:
            raise DomainFault(404, "NOT_FOUND", "not_found", "Patrol definition was not found in this scope")
        if int(row["version"]) != version:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Patrol definition version is stale")
        if row["status"] not in {"PUBLISHED", "ENABLED"}:
            raise DomainFault(422, "POLICY_DENIED", "policy", "Patrol definition is not published")
        definition = json.loads(row["payload_json"])
        StandardServices.validate_patrol_definition(definition, is_dream=bool(row["is_dream"]))
        if row["category"] != "interaction.patrol" or definition["selector"] != selector:
            raise DomainFault(422, "POLICY_DENIED", "policy", "Patrol definition selector differs")
        return {"reference": reference, "definition_id": identity, "definition_version": version,
                "owner_scope": owner_scope, "selector": selector, "executor": definition["executor"],
                "content_sha256": hashlib.sha256(row["payload_json"].encode()).hexdigest()}

    def maintenance_definition_create(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        definition = body.get("definition")
        if not isinstance(definition, dict):
            raise DomainFault(422, "MAINTENANCE_DEFINITION_INVALID", "validation", "definition is required")
        category = definition.get("category")
        if not isinstance(category, str) or not category:
            raise DomainFault(422, "MAINTENANCE_CATEGORY_REQUIRED", "validation", "Definition category is required")
        definition_id, now = str(definition.get("id") or new_id("maintenance-definition")), utc_now()
        payload = {**definition, "enabled": False}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO maintenance_definitions"
                               "(definition_id,category,is_dream,priority,preemptible,payload_json,owner_scope,version,status,created_at,updated_at) "
                               "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                               (definition_id, category, 1 if definition.get("is_dream", True) else 0,
                                int(definition.get("priority", 0)), 1 if definition.get("preemptible", True) else 0,
                                json.dumps(payload, ensure_ascii=False), principal.owner_scope, 1, "DRAFT", now, now))
            self.store._append_event(connection, f"maintenance-definition:{definition_id}",
                                     "maintenance.definition_created", principal.principal_id,
                                     {"version": 1, "category": category, "status": "DRAFT"})
            connection.commit()
        return self.maintenance_definition_get(principal, definition_id)

    def maintenance_definition_get(self, principal: Principal, definition_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM maintenance_definitions WHERE definition_id=? "
                                     "AND (owner_scope=? OR owner_scope=?)",
                                     (definition_id, principal.owner_scope,
                                      f"deployment/{self.store.deployment_id}")).fetchone()
        if not row:
            raise DomainFault(404, "MAINTENANCE_DEFINITION_NOT_FOUND", "not_found",
                              "Maintenance definition was not found")
        payload = json.loads(row["payload_json"])
        if row["category"] == "interaction.patrol" and not row["is_dream"]:
            payload["task_definition_ref"] = f"maintenance-definition:{row['definition_id']}@{row['version']}"
        return {"id": row["definition_id"], "version": int(row["version"] or 1),
                "status": row["status"] or "PUBLISHED", "data": {
                    "category": row["category"], "is_dream": bool(row["is_dream"]),
                    "priority": row["priority"], "preemptible": bool(row["preemptible"]),
                    "definition": payload}, "updated_at": row["updated_at"]}

    def maintenance_definition_list(self, principal: Principal, status: str | None = None,
                                    category: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT definition_id FROM maintenance_definitions WHERE (owner_scope=? OR owner_scope=?)"
        parameters: list[Any] = [principal.owner_scope, f"deployment/{self.store.deployment_id}"]
        if status:
            query += " AND status=?"; parameters.append(status.upper())
        if category:
            query += " AND category=?"; parameters.append(category)
        query += " ORDER BY priority,definition_id"
        with self.store.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self.maintenance_definition_get(principal, row["definition_id"]) for row in rows]

    def maintenance_definition_update(self, principal: Principal, definition_id: str,
                                      body: dict[str, Any]) -> dict[str, Any]:
        current = self.maintenance_definition_get(principal, definition_id)
        expected, patch = body.get("expected_version"), body.get("patch") or {}
        if expected != current["version"] or not isinstance(patch, dict):
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Maintenance Definition version is stale")
        data = current["data"]
        definition = {**data["definition"], **patch.get("definition", patch)}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute("UPDATE maintenance_definitions SET category=?,priority=?,preemptible=?,"
                                         "payload_json=?,version=version+1,status='DRAFT',updated_at=? "
                                         "WHERE definition_id=? AND owner_scope=? AND version=?",
                                         (definition.get("category", data["category"]),
                                          int(definition.get("priority", data["priority"])),
                                          1 if definition.get("preemptible", data["preemptible"]) else 0,
                                          json.dumps(definition, ensure_ascii=False), utc_now(), definition_id,
                                          principal.owner_scope, expected)).rowcount
            if not changed:
                connection.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                                          "Maintenance Definition version is stale")
            self.store._append_event(connection, f"maintenance-definition:{definition_id}",
                                     "maintenance.definition_updated", principal.principal_id,
                                     {"version": expected + 1})
            connection.commit()
        return self.maintenance_definition_get(principal, definition_id)

    def maintenance_definition_action(self, principal: Principal, definition_id: str,
                                      expected_version: int, action: str) -> dict[str, Any]:
        current = self.maintenance_definition_get(principal, definition_id)
        if current["version"] != expected_version:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Maintenance Definition version is stale")
        allowed = {"validate": {"DRAFT"}, "publish": {"VALIDATED"},
                   "enable": {"PUBLISHED", "DISABLED"}, "disable": {"ENABLED"}}
        if action not in allowed or current["status"] not in allowed[action]:
            raise DomainFault(409, "MAINTENANCE_DEFINITION_STATE_CONFLICT", "conflict",
                              f"Cannot {action} Definition from {current['status']}")
        status = {"validate": "VALIDATED", "publish": "PUBLISHED",
                  "enable": "ENABLED", "disable": "DISABLED"}[action]
        definition = dict(current["data"]["definition"])
        definition.pop("task_definition_ref", None)
        if current["data"]["category"] == "interaction.patrol":
            self.validate_patrol_definition(definition, is_dream=current["data"]["is_dream"])
        if current["data"]["is_dream"]:
            from .dream_execution import assignment_definition
            assignment_definition(definition)
        definition["enabled"] = status == "ENABLED"
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute("UPDATE maintenance_definitions SET version=version+1,status=?,payload_json=?,updated_at=? "
                               "WHERE definition_id=? AND owner_scope=? AND version=?",
                               (status, json.dumps(definition, ensure_ascii=False), utc_now(), definition_id,
                                principal.owner_scope, expected_version)).rowcount
            if changed != 1:
                connection.rollback()
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Definition changed before lifecycle commit")
            self.store._append_event(connection, f"maintenance-definition:{definition_id}",
                                     f"maintenance.definition_{action}d", principal.principal_id,
                                     {"version": expected_version + 1, "status": status})
            connection.commit()
        return self.maintenance_definition_get(principal, definition_id)

    def maintenance_evaluate(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        definition = self.maintenance_definition_get(principal, str(body.get("definition_id") or ""))
        if definition["data"]["category"] == "interaction.patrol":
            raise DomainFault(422, "POLICY_DENIED", "policy", "Patrol definitions run through the interaction scheduler")
        scope = body.get("target_scope")
        if not isinstance(scope, str) or not scope_contains(principal.owner_scope, scope):
            raise DomainFault(403, "SCOPE_DENIED", "authorization", "Maintenance target Scope is denied")
        if body.get("expected_version") != definition["version"]:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Maintenance Definition version is stale")
        trigger = body.get("trigger_fact") or {}
        trigger_fingerprint = hashlib.sha256(
            json.dumps(trigger, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        watermark_value = body.get("watermark", trigger.get("watermark") if isinstance(trigger, dict) else None)
        watermark = str(watermark_value if watermark_value is not None else trigger_fingerprint)
        candidate_id = "maintenance-candidate-" + hashlib.sha256(
            f"{principal.owner_scope}|{definition['id']}|{scope}|{watermark}".encode()).hexdigest()
        candidate = {"id": candidate_id, "definition_id": definition["id"],
                     "definition_version": definition["version"], "target_scope": scope,
                     "watermark": watermark, "trigger_fingerprint": trigger_fingerprint,
                     "evaluated_at": utc_now()}
        decision = "candidate" if definition["status"] == "ENABLED" else "disabled"
        if decision == "candidate":
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                inserted = connection.execute(
                    "INSERT OR IGNORE INTO maintenance_candidates VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (candidate_id, principal.owner_scope, definition["id"], definition["version"], scope,
                     watermark, trigger_fingerprint, "CANDIDATE",
                     json.dumps(trigger, ensure_ascii=False), utc_now())).rowcount
                if inserted:
                    self.store._append_event(connection, f"maintenance-candidate:{candidate_id}",
                                             "maintenance.candidate_created", principal.principal_id,
                                             {"definition_id": definition["id"], "target_scope": scope,
                                              "watermark": watermark, "scheduled": False})
                elif (definition["id"] == "dream.file-metadata-index"
                      and principal.principal_id == "agent:dream" and isinstance(trigger, dict)
                      and trigger.get("source") == "artifact_owner_events"):
                    # An open circuit can leave the original candidate awaiting
                    # an older definition. Only a fresh, identical owner snapshot
                    # may revalidate it; never rearm scheduled or canceled work.
                    connection.execute(
                        "UPDATE maintenance_candidates SET definition_version=? "
                        "WHERE candidate_id=? AND trigger_fingerprint=? AND status='CANDIDATE' "
                        "AND definition_version<?",
                        (definition["version"], candidate_id, trigger_fingerprint, definition["version"]))
                connection.commit()
        return {"candidate": candidate if decision == "candidate" else None, "decision": decision,
                "scheduled": False}

    def maintenance_list(self, principal: Principal, status: str | None = None,
                         definition_id: str | None = None) -> list[dict[str, Any]]:
        query, parameters = "SELECT maintenance_id FROM maintenance_work WHERE owner_scope=?", [principal.owner_scope]
        if status:
            query += " AND status=?"; parameters.append(status.upper())
        if definition_id:
            query += " AND definition_id=?"; parameters.append(definition_id)
        query += " ORDER BY created_at DESC"
        with self.store.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self.maintenance_get(principal, row["maintenance_id"]) for row in rows]

    def maintenance_log(self, principal: Principal, maintenance_id: str,
                        after_cursor: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        self.maintenance_get(principal, maintenance_id)
        with self.store.connect() as connection:
            rows = connection.execute("SELECT stream_seq,event_type,payload_json,occurred_at FROM domain_events "
                                      "WHERE stream_id=? AND stream_seq>? ORDER BY stream_seq LIMIT ?",
                                      (f"maintenance:{maintenance_id}", max(0, int(after_cursor)),
                                       max(1, min(int(limit), 500)))).fetchall()
        return [{"cursor": row["stream_seq"], "event": row["event_type"],
                 "data": json.loads(row["payload_json"]), "occurred_at": row["occurred_at"]} for row in rows]

    def _maintenance_completion_receipt(self, principal: Principal, maintenance_id: str,
                                        handle_id: str) -> dict[str, Any]:
        """Project a completion receipt exclusively from durable maintenance state."""
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT w.maintenance_id,w.owner_scope,w.definition_id,w.status AS maintenance_status,"
                "w.watermark,d.priority,d.preemptible,o.handle_id,o.status AS operation_status,"
                "k.request_idempotency_key,k.watermark AS schedule_watermark,"
                "(SELECT COUNT(*) FROM maintenance_schedule_keys k0 WHERE k0.owner_scope=w.owner_scope "
                " AND k0.definition_id=w.definition_id AND k0.target_scope=w.target_scope "
                " AND k0.watermark=w.watermark) AS schedule_key_count,"
                "(SELECT COUNT(*) FROM domain_events e WHERE e.stream_id='maintenance:'||w.maintenance_id "
                " AND e.event_type='maintenance.completed') AS completion_event_count,"
                "(SELECT COUNT(*) FROM operation_events oe WHERE oe.handle_id=o.handle_id "
                " AND oe.event='done') AS terminal_done_count "
                "FROM maintenance_work w JOIN maintenance_definitions d ON d.definition_id=w.definition_id "
                "JOIN maintenance_commands c ON c.maintenance_id=w.maintenance_id "
                "JOIN operations o ON o.handle_id=c.handle_id "
                "JOIN maintenance_schedule_keys k ON k.maintenance_id=w.maintenance_id AND k.handle_id=o.handle_id "
                "WHERE w.maintenance_id=? AND o.handle_id=? AND w.owner_scope=?",
                (maintenance_id, handle_id, principal.owner_scope)).fetchone()
            event_rows = connection.execute(
                "SELECT event_type,stream_seq FROM domain_events WHERE stream_id=? ORDER BY stream_seq,event_id",
                (f"maintenance:{maintenance_id}",)).fetchall()
        if not row:
            raise DomainFault(409, "MAINTENANCE_RECEIPT_UNAVAILABLE", "state",
                              "Durable maintenance completion receipt is unavailable")
        receipt = dict(row)
        receipt["preemptible"] = bool(receipt["preemptible"])
        receipt["event_types"] = [item["event_type"] for item in event_rows]
        receipt["dedup_key_unique"] = int(receipt["schedule_key_count"]) == 1
        receipt["watermark_consistent"] = bool(
            receipt["watermark"] and receipt["watermark"] == receipt["schedule_watermark"])
        return receipt

    def maintenance_trigger(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        definition_id, scope, key = body.get("definition_id"), body.get("target_scope"), body.get("idempotency_key")
        expected_version = body.get("expected_version")
        if not isinstance(expected_version, int) or not all(
                isinstance(value, str) and value for value in (definition_id, scope, key)):
            raise DomainFault(422, "MAINTENANCE_TRIGGER_INVALID", "validation",
                              "definition_id, target_scope, idempotency_key and expected_version are required")
        if not scope_contains(principal.owner_scope, scope):
            raise DomainFault(403, "SCOPE_DENIED", "authorization", "Maintenance target scope is denied")
        watermark_value = body.get("watermark")
        if watermark_value is None and isinstance(body.get("trigger_fact"), dict):
            watermark_value = body["trigger_fact"].get("watermark")
        watermark = str(watermark_value if watermark_value is not None else key)
        existing = None
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            definition = connection.execute(
                "SELECT * FROM maintenance_definitions WHERE definition_id=? AND (owner_scope=? OR owner_scope=?)",
                (definition_id, principal.owner_scope, f"deployment/{self.store.deployment_id}")).fetchone()
            if not definition:
                connection.rollback()
                raise DomainFault(404, "MAINTENANCE_DEFINITION_NOT_FOUND", "not_found",
                                  "Maintenance definition was not found")
            if definition["category"] == "interaction.patrol":
                raise DomainFault(422, "POLICY_DENIED", "policy", "Patrol definitions run through the interaction scheduler")
            if int(definition["version"] or 1) != expected_version:
                connection.rollback()
                raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                  "Maintenance Definition version is stale")
            if definition["status"] not in {"ENABLED", "PUBLISHED"} or json.loads(definition["payload_json"]).get("enabled", True) is False:
                connection.rollback()
                raise DomainFault(409, "MAINTENANCE_DEFINITION_DISABLED", "conflict",
                                  "Maintenance definition is disabled")
            circuit = connection.execute(
                "SELECT * FROM maintenance_circuits WHERE definition_id=? AND target_scope=? "
                "AND status='OPEN' AND expires_at>?", (definition_id, scope, utc_now())).fetchone()
            if circuit:
                connection.rollback()
                raise DomainFault(503, "MAINTENANCE_CIRCUIT_OPEN", "availability",
                                  "Maintenance circuit is open for this Definition and Scope", retryable=True,
                                  details={"definition_id": definition_id, "target_scope": scope,
                                           "expires_at": circuit["expires_at"], "reason": circuit["reason"]})
            existing = connection.execute(
                "SELECT maintenance_id,handle_id FROM maintenance_schedule_keys WHERE owner_scope=? "
                "AND definition_id=? AND target_scope=? AND watermark=?",
                (principal.owner_scope, definition_id, scope, watermark)).fetchone()
            if existing:
                connection.rollback()
            else:
                maintenance_id, handle_id, now = new_id("maintenance"), new_id("operation"), utc_now()
                stored_key = hashlib.sha256(
                    f"{principal.owner_scope}|{definition_id}|{scope}|{watermark}|{key}".encode()).hexdigest()
                trigger_items = body.get("items")
                if trigger_items is None and isinstance(body.get("trigger_fact"), dict):
                    trigger_items = body["trigger_fact"].get("items")
                progress = {"percent": 0, "checkpoint": {"cursor": 0, "resume_required": True},
                            "watermark": watermark, "request_idempotency_key": key, "attempt": 0}
                if isinstance(trigger_items, list):
                    progress["input_items"] = trigger_items
                connection.execute(
                    "INSERT INTO maintenance_work"
                    "(maintenance_id,owner_scope,definition_id,target_scope,idempotency_key,version,status,"
                    "activation_epoch,lease_id,fencing_token,progress_json,created_at,updated_at,"
                    "definition_version,watermark,attempt,next_eligible_at,pause_reason) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (maintenance_id, principal.owner_scope, definition_id, scope, stored_key, 0, "WAITING",
                     1, None, None, json.dumps(progress, ensure_ascii=False), now, now,
                     expected_version, watermark, 0, now, None))
                connection.execute("INSERT INTO maintenance_schedule_keys VALUES(?,?,?,?,?,?,?,?)",
                                   (principal.owner_scope, definition_id, scope, watermark, key,
                                    maintenance_id, handle_id, now))
                connection.execute(
                    "UPDATE maintenance_candidates SET status='SCHEDULED' WHERE owner_scope=? "
                    "AND definition_id=? AND target_scope=? AND watermark=? AND status='CANDIDATE'",
                    (principal.owner_scope, definition_id, scope, watermark))
                connection.execute("INSERT INTO maintenance_commands VALUES(?,?)", (maintenance_id, handle_id))
                connection.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)",
                                   (handle_id, principal.owner_scope, "maintenance", "waiting",
                                    f"/api/operations/{handle_id}", None, None, None, now, now))
                self.store._append_public_event(connection, handle_id, "waiting",
                                                {"maintenance_id": maintenance_id, "activation_epoch": 1},
                                                principal.principal_id)
                self.store._append_event(connection, f"maintenance:{maintenance_id}", "maintenance.scheduled",
                                         principal.principal_id,
                                         {"definition_id": definition_id, "definition_version": expected_version,
                                          "target_scope": scope, "watermark": watermark,
                                          "activation_epoch": 1})
                connection.commit()
        if existing:
            maintenance_id, handle_id = existing["maintenance_id"], existing["handle_id"]
        if not existing and bool(definition["is_dream"]) and body.get("defer_execution") is not True:
            self._dream_wake.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with self.store.connect() as connection:
                    claimed = connection.execute(
                        "SELECT status FROM maintenance_work WHERE maintenance_id=?", (maintenance_id,)).fetchone()
                if claimed and claimed["status"] != "WAITING":
                    break
                time.sleep(0.02)
        if body.get("await_terminal") is True:
            timeout_ms = body.get("await_terminal_ms", 10000)
            if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool):
                raise DomainFault(422, "MAINTENANCE_WAIT_INVALID", "validation",
                                  "await_terminal_ms must be an integer")
            deadline = time.monotonic() + max(100, min(timeout_ms, 10000)) / 1000
            while time.monotonic() < deadline:
                with self.store.connect() as connection:
                    terminal = connection.execute(
                        "SELECT w.status AS maintenance_status,o.status AS operation_status "
                        "FROM maintenance_work w JOIN maintenance_commands c ON c.maintenance_id=w.maintenance_id "
                        "JOIN operations o ON o.handle_id=c.handle_id WHERE w.maintenance_id=?",
                        (maintenance_id,)).fetchone()
                if terminal and terminal["maintenance_status"] in {"COMPLETED", "FAILED", "CANCELED"} \
                        and terminal["operation_status"] in {"completed", "failed", "canceled"}:
                    break
                time.sleep(0.02)
        handle = self.store.operation(principal, handle_id)
        work = self.maintenance_get(principal, maintenance_id)
        handle["maintenance_id"] = maintenance_id
        handle["deduplicated"] = existing is not None
        handle["watermark"] = watermark
        handle["maintenance_status"] = work["status"]
        handle["priority"] = int(definition["priority"])
        handle["preemptible"] = bool(definition["preemptible"])
        if body.get("include_completion_receipt") is True:
            handle["completion_receipt"] = self._maintenance_completion_receipt(
                principal, maintenance_id, handle_id)
        return handle

    def maintenance_get(self, principal: Principal, maintenance_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=? AND owner_scope=?",
                                     (maintenance_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "MAINTENANCE_NOT_FOUND", "not_found", "Maintenance work was not found")
        data = {"definition_id": row["definition_id"], "target_scope": row["target_scope"],
                "definition_version": row["definition_version"], "watermark": row["watermark"],
                "activation_epoch": row["activation_epoch"], "lease_id": row["lease_id"],
                "fencing_token": row["fencing_token"], "attempt": row["attempt"],
                "next_eligible_at": row["next_eligible_at"], "pause_reason": row["pause_reason"],
                "progress": json.loads(row["progress_json"])}
        return self._view(row, "maintenance_id", data)

    def dream_catalog(self) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            rows = connection.execute("SELECT * FROM maintenance_definitions WHERE is_dream=1 ORDER BY priority,definition_id").fetchall()
        return [{"id": row["definition_id"], "category": row["category"],
                 "enabled": json.loads(row["payload_json"]).get("enabled", True),
                 "priority": row["priority"], "preemptible": bool(row["preemptible"]),
                 "definition": json.loads(row["payload_json"])} for row in rows]

    def dream_register_defaults(self, principal: Principal) -> list[dict[str, Any]]:
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._register_default_dream_catalog(connection)
            connection.commit()
        return self.dream_catalog()

    def dream_list(self, principal: Principal, status: str | None = None) -> list[dict[str, Any]]:
        query, parameters = "SELECT maintenance_id FROM maintenance_work WHERE owner_scope=?", [principal.owner_scope]
        if status:
            query += " AND status=?"; parameters.append(status.upper())
        query += " ORDER BY created_at DESC"
        with self.store.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self.maintenance_get(principal, row["maintenance_id"]) for row in rows]

    def dream_definition_action(self, principal: Principal, definition_id: str,
                                enabled: bool) -> dict[str, Any]:
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM maintenance_definitions WHERE definition_id=? AND is_dream=1",
                                     (definition_id,)).fetchone()
            if not row:
                connection.rollback(); raise DomainFault(404, "DREAM_DEFINITION_NOT_FOUND", "not_found",
                                                          "Dream definition was not found")
            payload = json.loads(row["payload_json"]); payload["enabled"] = enabled
            connection.execute("UPDATE maintenance_definitions SET payload_json=? WHERE definition_id=?",
                               (json.dumps(payload), definition_id))
            self.store._append_event(connection, f"dream-definition:{definition_id}",
                                     "dream.definition_enabled" if enabled else "dream.definition_disabled",
                                     principal.principal_id, {"enabled": enabled})
            connection.commit()
        return next(item for item in self.dream_catalog() if item["id"] == definition_id)

    def dream_action(self, principal: Principal, maintenance_id: str, action: str,
                     expected_version: int | None = None) -> dict[str, Any]:
        if action not in {"pause", "resume", "cancel"}:
            raise DomainFault(422, "DREAM_ACTION_INVALID", "validation", "Dream action is invalid")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=? AND owner_scope=?",
                                     (maintenance_id, principal.owner_scope)).fetchone()
            if not row:
                connection.rollback(); raise DomainFault(404, "MAINTENANCE_NOT_FOUND", "not_found",
                                                          "Dream work was not found")
            if not isinstance(expected_version, int):
                connection.rollback(); raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation",
                                                          "expected_version is required")
            if row["version"] != expected_version:
                connection.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                                          "Maintenance work version is stale")
            checkpoint = json.loads(row["progress_json"] or "{}").get("checkpoint") or {}
            allowed = ((action == "pause" and row["status"] in {"WAITING", "RUNNING"}) or
                       (action == "resume" and (row["status"] == "PAUSED" or
                                                 (row["status"] == "WAITING" and checkpoint.get("resume_required") is True))) or
                       (action == "cancel" and row["status"] in {"WAITING", "RUNNING", "PAUSED"}))
            if not allowed:
                connection.rollback(); raise DomainFault(409, "DREAM_STATE_CONFLICT", "conflict",
                                                          f"Cannot {action} Dream work in {row['status']}")
            if action == "resume" and row["status"] == "WAITING":
                preemption = connection.execute(
                    "SELECT p.interactive_handle_id,p.interactive_lease_id,o.status AS operation_status "
                    "FROM dream_preemptions p JOIN operations o ON o.handle_id=p.interactive_handle_id "
                    "WHERE p.maintenance_id=? AND p.status='ACTIVE' ORDER BY p.created_at DESC LIMIT 1",
                    (maintenance_id,)).fetchone()
                if preemption:
                    if preemption["operation_status"] not in {"completed", "failed", "canceled", "unknown"}:
                        connection.rollback(); raise DomainFault(
                            409, "INTERACTIVE_PREEMPTION_ACTIVE", "conflict",
                            "Dream work cannot resume until the interactive operation reaches a terminal state",
                            retryable=True)
                    connection.execute("UPDATE resource_leases SET status='RELEASED' WHERE lease_id=? AND status='ACTIVE'",
                                       (preemption["interactive_lease_id"],))
                    connection.execute(
                        "UPDATE dream_preemptions SET status='RELEASED' "
                        "WHERE interactive_handle_id=? AND maintenance_id=? AND status='ACTIVE'",
                        (preemption["interactive_handle_id"], maintenance_id))
                    self.store._append_event(connection, f"maintenance:{maintenance_id}",
                                             "maintenance.resume_eligible", principal.principal_id,
                                             {"interactive_handle_id": preemption["interactive_handle_id"],
                                              "operation_status": preemption["operation_status"],
                                              "ordered_before_resume": True})
            status = {"pause": "PAUSED", "resume": "WAITING", "cancel": "CANCELED"}[action]
            waiting_recovery = (action == "resume" and row["status"] == "WAITING" and
                                checkpoint.get("resume_required") is True)
            next_epoch = int(row["activation_epoch"]) if waiting_recovery else int(row["activation_epoch"]) + 1
            checkpoint_epoch = int(checkpoint.get("checkpoint_epoch", row["activation_epoch"]))
            progress = json.loads(row["progress_json"]); progress["control_action"] = action
            progress["checkpoint"] = {**(progress.get("checkpoint") or {}), "control_action": action,
                                      "controlled_at": utc_now(),
                                      "checkpoint_epoch": checkpoint_epoch,
                                      "resume_required": False if action == "resume" else True}
            reason = str(progress.get("reason") or action)
            if row["lease_id"] and action in {"pause", "cancel"}:
                connection.execute("UPDATE resource_leases SET status='REVOKED',fencing_token=fencing_token+1 "
                                   "WHERE lease_id=? AND status='ACTIVE'", (row["lease_id"],))
            connection.execute("UPDATE maintenance_work SET status=?,activation_epoch=?,"
                               "lease_id=NULL,fencing_token=NULL,progress_json=?,version=version+1,"
                               "pause_reason=?,next_eligible_at=?,updated_at=? WHERE maintenance_id=?",
                               (status, next_epoch, json.dumps(progress), reason if action == "pause" else None,
                                utc_now() if action == "resume" else row["next_eligible_at"],
                                utc_now(), maintenance_id))
            self.store._append_event(connection, f"maintenance:{maintenance_id}", f"dream.{action}d",
                                     principal.principal_id, {"from_status": row["status"], "status": status,
                                                              "activation_epoch": next_epoch,
                                                              "resumed_epoch": next_epoch,
                                                              "checkpoint_epoch": checkpoint_epoch,
                                                              "old_epoch_write_accepted": False})
            handle = connection.execute("SELECT handle_id FROM maintenance_commands WHERE maintenance_id=?",
                                        (maintenance_id,)).fetchone()
            if handle and action == "cancel":
                connection.execute("UPDATE operations SET status='canceled',updated_at=? WHERE handle_id=?",
                                   (utc_now(), handle["handle_id"]))
                self.store._append_public_event(connection, handle["handle_id"], "canceled",
                                                {"reason": "dream_canceled"}, principal.principal_id)
            connection.commit()
        bridge = getattr(self, "_runtime_assignments", None)
        if bridge is not None and action in {"pause", "cancel"}:
            bridge.interrupt([maintenance_id], action)
        if action == "resume":
            self._dream_wake.set()
        return self.maintenance_get(principal, maintenance_id)

    def dream_events(self, principal: Principal, maintenance_id: str) -> list[dict[str, Any]]:
        self.maintenance_get(principal, maintenance_id)
        with self.store.connect() as connection:
            rows = connection.execute("SELECT event_id,event_type,payload_json,occurred_at FROM domain_events "
                                      "WHERE stream_id=? ORDER BY stream_seq", (f"maintenance:{maintenance_id}",)).fetchall()
        return [{"id": row["event_id"], "type": row["event_type"],
                 "data": json.loads(row["payload_json"]), "occurred_at": row["occurred_at"]} for row in rows]

    def maintenance_progress(self, principal: Principal, maintenance_id: str, body: dict[str, Any]) -> dict[str, Any]:
        expected, epoch, lease_id, token = (body.get("expected_version"), body.get("activation_epoch"),
                                            body.get("lease_id"), body.get("fencing_token"))
        if not isinstance(expected, int) or not isinstance(epoch, int) or not isinstance(lease_id, str) or not isinstance(token, int):
            raise DomainFault(422, "MAINTENANCE_PROGRESS_INVALID", "validation", "version, epoch, lease and fence are required")
        progress = body.get("progress")
        if not isinstance(progress, dict):
            raise DomainFault(422, "PROGRESS_INVALID", "validation", "progress must be an object")
        if "runtime_assignments" in progress:
            raise DomainFault(422, "MAINTENANCE_ASSIGNMENT_OWNER_REQUIRED", "validation",
                              "Runtime assignment bindings are written only by the Maintenance owner")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=? AND owner_scope=?",
                                     (maintenance_id, principal.owner_scope)).fetchone()
            lease = connection.execute("SELECT * FROM resource_leases WHERE lease_id=? AND owner_scope=?",
                                       (lease_id, principal.owner_scope)).fetchone()
            if not row:
                connection.rollback(); raise DomainFault(404, "MAINTENANCE_NOT_FOUND", "not_found", "Maintenance work was not found")
            if row["version"] != expected or row["activation_epoch"] != epoch:
                self.store._append_event(
                    connection, f"maintenance:{maintenance_id}", "maintenance.write_rejected",
                    principal.principal_id,
                    {"accepted": False, "reason": "activation_epoch_stale", "writer": "old_worker",
                     "submitted_version": expected, "current_version": row["version"],
                     "submitted_activation_epoch": epoch, "current_activation_epoch": row["activation_epoch"],
                     "submitted_lease_id": lease_id, "submitted_fencing_token": token})
                connection.commit(); raise DomainFault(409, "ACTIVATION_EPOCH_STALE", "concurrency", "Maintenance version or epoch is stale")
            if not lease or lease["status"] != "ACTIVE" or lease["fencing_token"] != token or lease["expires_at"] <= utc_now():
                self.store._append_event(
                    connection, f"maintenance:{maintenance_id}", "maintenance.write_rejected",
                    principal.principal_id,
                    {"accepted": False, "reason": "fencing_token_stale", "writer": "old_worker",
                     "submitted_version": expected, "current_version": row["version"],
                     "submitted_activation_epoch": epoch, "current_activation_epoch": row["activation_epoch"],
                     "submitted_lease_id": lease_id, "submitted_fencing_token": token,
                     "lease_status": lease["status"] if lease else "MISSING",
                     "current_fencing_token": lease["fencing_token"] if lease else None})
                connection.commit(); raise DomainFault(409, "FENCING_TOKEN_STALE", "concurrency", "Maintenance Lease is stale")
            from .dream_execution import assignment_definition
            definition = connection.execute("SELECT payload_json FROM maintenance_definitions WHERE definition_id=?",
                                            (row["definition_id"],)).fetchone()
            previous = json.loads(row["progress_json"] or "{}")
            native_assignment = bool(previous.get("runtime_assignments")
                or (definition and assignment_definition(json.loads(definition[0])) is not None))
            if native_assignment and (progress.get("completed") is True or progress.get("failed") is True):
                raise DomainFault(409, "MAINTENANCE_ASSIGNMENT_OWNER_REQUIRED", "concurrency",
                                  "Native assignment completion requires original task evidence")
            if native_assignment and (row["status"] != "RUNNING" or row["lease_id"] != lease_id or row["fencing_token"] != token):
                raise DomainFault(409, "MAINTENANCE_ASSIGNMENT_FENCED", "concurrency", "Native assignment lease is stale")
            status = ("FAILED" if progress.get("failed") is True else
                      "COMPLETED" if progress.get("completed") is True else "RUNNING")
            payload = {**(previous if native_assignment else {}), **progress, "checkpoint": body.get("checkpoint")}
            connection.execute("UPDATE maintenance_work SET version=version+1,status=?,lease_id=?,fencing_token=?,progress_json=?,updated_at=? WHERE maintenance_id=?",
                               (status, lease_id, token, json.dumps(payload), utc_now(), maintenance_id))
            self.store._append_event(connection, f"maintenance:{maintenance_id}", "maintenance.progressed",
                                     principal.principal_id, {"version": expected + 1, "status": status,
                                                              "activation_epoch": epoch, "lease_id": lease_id,
                                                              "fencing_token": token})
            handle = connection.execute("SELECT handle_id FROM maintenance_commands WHERE maintenance_id=?",
                                        (maintenance_id,)).fetchone()["handle_id"]
            if status == "FAILED":
                reason = str(progress.get("reason") or "maintenance_interrupted")
                expires_at = future(5)
                connection.execute(
                    "INSERT INTO maintenance_circuits VALUES(?,?,?,?,?,?,?) ON CONFLICT(definition_id,target_scope) "
                    "DO UPDATE SET status='OPEN',reason=excluded.reason,failures=maintenance_circuits.failures+1,"
                    "opened_at=excluded.opened_at,expires_at=excluded.expires_at",
                    (row["definition_id"], row["target_scope"], "OPEN", reason, 1, utc_now(), expires_at))
                error = {"code": "MAINTENANCE_INTERRUPTED", "reason": reason,
                         "circuit_scope": row["target_scope"], "expires_at": expires_at}
                connection.execute("UPDATE operations SET status='failed',error_json=?,updated_at=? WHERE handle_id=?",
                                   (json.dumps(error), utc_now(), handle))
                self.store._append_event(connection, f"maintenance:{maintenance_id}",
                                         "maintenance.circuit_opened", principal.principal_id,
                                         {"definition_id": row["definition_id"], "target_scope": row["target_scope"],
                                          "expires_at": expires_at, "global": False})
                self.store._append_public_event(connection, handle, "error", error, principal.principal_id)
            elif status == "COMPLETED":
                result = {"maintenance_id": maintenance_id, "status": status, "version": expected + 1}
                connection.execute("UPDATE operations SET status='completed',result_json=?,updated_at=? WHERE handle_id=?",
                                   (json.dumps(result), utc_now(), handle))
                self.store._append_public_event(connection, handle, "done", result, principal.principal_id)
            else:
                connection.execute("UPDATE operations SET status='running',updated_at=? WHERE handle_id=?",
                                   (utc_now(), handle))
                self.store._append_public_event(connection, handle, "intermediate_reply",
                                                {"maintenance_id": maintenance_id, "progress": progress},
                                                principal.principal_id)
            connection.commit()
        return self.maintenance_get(principal, maintenance_id)

    def _dream_loop(self) -> None:
        while not self._dream_stop.is_set():
            row = None
            try:
                if time.monotonic() >= self._dream_artifact_scan_after:
                    self._dream_artifact_scan_after = time.monotonic() + 5.0
                    self._admit_artifact_index_changes()
                    memory_maintenance = getattr(self.memory_retrieval, "maintenance", None)
                    if memory_maintenance is not None and not self._dream_stop.is_set():
                        memory_maintenance.scan(self)
                    if self._dream_stop.is_set():
                        break
                    with self.store._write_lock, self.store.connect() as connection:
                        connection.execute("BEGIN IMMEDIATE")
                        self._recover_interrupted_dream_work(connection, runtime_assignments_only=True)
                elif getattr(self, '_dream_artifact_backlog', False):
                    # Advance one bounded page between scheduler ticks. Do not
                    # accelerate unrelated maintenance scans or hold a writer
                    # while waiting for the next page.
                    self._admit_artifact_index_changes()
                if self._dream_stop.is_set():
                    break
                with self.store.connect() as connection:
                    # This is a read-only candidate scan; stop must not wait for
                    # a large backlog query before the scheduler can drain.
                    connection.set_progress_handler(lambda: int(self._dream_stop.is_set()), 1000)
                    try:
                        row = connection.execute(
                            "SELECT w.* FROM maintenance_work w JOIN maintenance_definitions d ON d.definition_id=w.definition_id "
                            "WHERE d.is_dream=1 AND d.status IN ('ENABLED','PUBLISHED') "
                            "AND json_extract(d.payload_json,'$.enabled') IS NOT 0 "
                            "AND w.status='WAITING' AND (w.next_eligible_at IS NULL OR w.next_eligible_at<=?) AND NOT EXISTS ("
                            "SELECT 1 FROM dream_preemptions p JOIN operations o ON o.handle_id=p.interactive_handle_id "
                            "WHERE p.maintenance_id=w.maintenance_id AND p.status='ACTIVE' "
                            "AND o.status NOT IN ('completed','failed','canceled','unknown')) AND NOT EXISTS ("
                            # Newly admitted work may have no foreground preemption
                            # marker. Exclude it here so it cannot starve another
                            # owner; _run_dream still rechecks under its claim txn.
                            f"SELECT 1 FROM ({_DREAM_FOREGROUND}) f "
                            "WHERE (f.owner_scope=w.target_scope OR instr(w.target_scope,f.owner_scope||'/')=1 "
                            "OR instr(f.owner_scope,w.target_scope||'/')=1)) ORDER BY d.priority,w.updated_at,w.created_at LIMIT 1",
                            (utc_now(),)).fetchone()
                    except sqlite3.OperationalError as exc:
                        if (self._dream_stop.is_set()
                                and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT):
                            break
                        raise
                    finally:
                        connection.set_progress_handler(None, 0)
                if row and not self._dream_stop.is_set():
                    self._run_dream(row["maintenance_id"])
                    # A child owner may still be waiting before a Dream lease is
                    # needed. Yield the existing scheduler slot to other work.
                    with self.store._write_lock, self.store.connect() as connection:
                        # Only the automatic scheduler backs off missing image
                        # extraction. Direct owner rechecks remain available.
                        connection.execute("UPDATE maintenance_work SET next_eligible_at=CASE "
                            "WHEN definition_id='dream.file-searchability' "
                            "AND json_extract(progress_json,'$.content_ready')=0 "
                            "AND json_extract(progress_json,'$.content_error_type')='DocumentAdmissionWaiting' "
                            "AND json_extract(progress_json,'$.content_wait_reason')=? THEN ? ELSE ? END,updated_at=? "
                            "WHERE maintenance_id=? AND status='WAITING' AND activation_epoch=?",
                            ("Real local parser/OCR cannot satisfy the document text goal",
                             future(360), future(1 / 60), utc_now(), row['maintenance_id'], row['activation_epoch']))
                        connection.commit()
            except Exception as exc:
                self._record_dream_worker_failure(row['maintenance_id'] if row else None, exc)
            self._dream_wake.wait(0.25)
            self._dream_wake.clear()

    def _record_dream_worker_failure(self, maintenance_id, error) -> None:
        """Keep scheduler failures visible and settle a claimed pure-runner failure."""
        try:
            with self.store.connect() as connection:
                work = (connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=?",
                    (maintenance_id,)).fetchone() if maintenance_id else None)
            if work is not None and work['status'] == 'RUNNING' and work['lease_id']:
                progress = json.loads(work['progress_json'] or '{}')
                self._commit_dream_result(work, work['lease_id'], work['fencing_token'], {
                    'status': 'FAILED', 'sqlite_facts': [], 'events': [],
                    'checkpoint': progress.get('runner_checkpoint') or {},
                    'errors': [{'code': 'DREAM_WORKER_EXCEPTION', 'retryable': False,
                                'error_type': type(error).__name__}]})
            # Deduplicate a persistent scan/storage failure until a different
            # failure occurs; never persist exception strings containing data.
            identity = (maintenance_id, type(error).__name__)
            if getattr(self, '_dream_last_worker_error', None) != identity:
                with self.store._write_lock, self.store.connect() as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    self.store._append_event(connection, 'dream:scheduler', 'dream.worker_failed', 'agent:dream',
                        {'maintenance_id': maintenance_id, 'error_type': identity[1], 'public_sse': False})
                    connection.commit()
                self._dream_last_worker_error = identity
        except Exception:
            # A failed database cannot accept its own error event. The worker
            # remains alive so the next iteration can record it after recovery.
            return

    def _admit_artifact_index_changes(self) -> int:
        # Serialize source replay with binding, without reserving the global
        # writer across a batch of independent maintenance transactions.
        stop = self._automatic_dream_stop_event()
        acquired = False
        try:
            if stop is None:
                acquired = self._dream_artifact_admission_lock.acquire()
            else:
                while not stop.is_set():
                    if self._dream_artifact_admission_lock.acquire(timeout=.05):
                        acquired = True
                        break
            if not acquired or self._automatic_dream_stopping():
                return 0
            return self._admit_artifact_index_changes_locked()
        finally:
            if acquired:
                self._dream_artifact_admission_lock.release()

    def _admit_artifact_index_changes_locked(self) -> int:
        """Feed bounded source-event batches into the existing maintenance owner.

        Each committed cursor covers all scopes in this store's ordered event
        stream, not a particular caller's view. Admission and result validation
        still run separately for each artifact's current owner.
        """
        self._dream_artifact_backlog = False
        bridge = getattr(self, '_artifact_content_bridge', None)
        # Pre-bind metadata scans must never consume the content owner's input.
        key = (self.store.deployment_id, int(bridge is not None))
        with self.store.connect() as connection:
            saved = connection.execute(
                "SELECT event_id,policy_json,deferred_scopes_json FROM dream_artifact_progress "
                "WHERE deployment_id=? AND content_bound=?", key).fetchone()
        if bridge is not None:
            bridge.refresh_image_scopes(self._automatic_dream_stop_event(),
                deferred_scopes=json.loads(saved['deferred_scopes_json']) if saved else ())
        with self.store.write_admission(self._automatic_dream_stop_event()) as admitted:
            if not admitted:
                return 0
            with self.store.connect() as connection:
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {'artifacts', 'artifact_metadata'} <= tables:
                    return 0
                # rowids can change after storage maintenance. Resolve the
                # event ID again; a missing anchor or policy change replays.
                policy = json.dumps([tuple(row) for row in connection.execute(
                    "SELECT definition_id,version,status,json_extract(payload_json,'$.enabled') "
                    "FROM maintenance_definitions WHERE definition_id IN ('dream.file-metadata-index',"
                    "'dream.file-pdf-index','dream.file-office-index','dream.file-searchability') "
                    "ORDER BY definition_id")])
                start = 0
                if saved and self._dream_artifact_cursor != 0 and saved['policy_json'] == policy:
                    anchor = connection.execute('SELECT rowid FROM domain_events WHERE event_id=?',
                                                (saved['event_id'],)).fetchone()
                    if anchor:
                        start = anchor[0]
                high = connection.execute('SELECT rowid AS cursor,event_id FROM domain_events '
                                          'ORDER BY rowid DESC LIMIT 1').fetchone()
                if high is None:
                    return 0
                events = connection.execute(
                    "SELECT rowid AS cursor,event_id,actor_id,event_type,payload_json FROM domain_events WHERE rowid>? AND rowid<=? "
                    "AND event_type IN ('artifact.snapshot','artifact.committed','artifact.deleted') ORDER BY rowid LIMIT 128",
                    (start, high['cursor'])).fetchall()
                definition = connection.execute("SELECT * FROM maintenance_definitions WHERE definition_id=?",
                                                ('dream.file-metadata-index',)).fetchone()
                metadata_enabled = bool(definition and definition['status'] == 'ENABLED'
                    and json.loads(definition['payload_json']).get('enabled') is not False)
                groups, content_events = {}, []
                for event in events:
                    artifact_id = json.loads(event['payload_json']).get('artifact_id')
                    row = connection.execute(
                        "SELECT a.*,m.producer,m.parent_ref,i.source_version AS indexed_version,"
                        "i.source_hash AS indexed_hash,i.status AS index_status "
                        "FROM artifacts a LEFT JOIN artifact_metadata m ON m.artifact_id=a.artifact_id "
                        "LEFT JOIN artifact_search_index i ON i.artifact_id=a.artifact_id AND i.owner_scope=a.owner_scope "
                        "WHERE a.artifact_id=?", (artifact_id,)).fetchone()
                    if row is None:
                        continue
                    current = row['status'] == 'COMMITTED'
                    payload = json.loads(event['payload_json'])
                    if (current and event['event_type'] == 'artifact.committed'
                            and payload.get('version') == row['version'] and payload.get('blob_hash') == row['blob_hash']):
                        content_events.append((dict(event), self._artifact_index_input(row), row['owner_scope']))
                    if ((current and row['indexed_version'] == row['version'] and row['indexed_hash'] == row['blob_hash']
                         and row['index_status'] == 'ACTIVE') or (not current and row['indexed_version'] is None)):
                        continue
                    if metadata_enabled:
                        groups.setdefault(row['owner_scope'], {})[row['artifact_id']] = self._artifact_index_input(row)
        for scope, indexed in groups.items():
            if self._automatic_dream_stopping():
                return 0
            items = [indexed[key] for key in sorted(indexed)]
            watermark = hashlib.sha256(json.dumps(items, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            principal = Principal('dream', 'agent:dream', 'service', scope, (), '', future(5))
            body = {'definition_id': definition['definition_id'], 'target_scope': scope,
                    'expected_version': definition['version'], 'watermark': watermark,
                    'idempotency_key': 'artifact-metadata:' + watermark,
                    'defer_execution': True,
                    'trigger_fact': {'source': 'artifact_owner_events', 'watermark': watermark, 'items': items}}
            with self.store.write_admission(self._automatic_dream_stop_event()) as admitted:
                if not admitted:
                    return 0
                self.maintenance_evaluate(principal, body)
        content_scheduled = 0
        if bridge is not None:
            for event, item, scope in content_events:
                if self._automatic_dream_stopping():
                    return 0
                stop = self._automatic_dream_stop_event()
                with self.store.write_admission(stop) as admitted:
                    if not admitted:
                        return 0
                    bridge.admit_source_event(event, item, scope,
                        **({'stop_event': stop} if stop is not None else {}))
        # Replaying already evaluated sources is safe under the original
        # candidate/schedule keys; skipping unseen sources would lose work.
        if self._automatic_dream_stopping():
            return 0
        # Every candidate is durable now, even if its circuit is open. A crash
        # before this single write replays the page through the same keys.
        last = events[-1] if len(events) == 128 else high
        deferred = sorted(bridge.unavailable_image_scopes()) if bridge else []
        progress = (last['event_id'], policy, json.dumps(deferred))
        prior = tuple(saved) if saved else (None, None, None)
        if progress != prior:
            with self.store.write_admission(self._automatic_dream_stop_event()) as admitted:
                if not admitted:
                    return 0
                with self.store.connect() as connection:
                    connection.execute(
                        "INSERT INTO dream_artifact_progress VALUES(?,?,?,?,?) "
                        "ON CONFLICT(deployment_id,content_bound) DO UPDATE SET event_id=excluded.event_id,"
                        "policy_json=excluded.policy_json,deferred_scopes_json=excluded.deferred_scopes_json "
                        "WHERE event_id=? AND policy_json=? AND deferred_scopes_json=?", key + progress + prior)
                    connection.commit()
        self._dream_artifact_cursor = last['cursor']
        self._dream_artifact_backlog = last['cursor'] < high['cursor']
        # Retry durable candidates through the original scope circuit. One
        # paused owner must not prevent other owners' metadata from advancing.
        with self.store.connect() as connection:
            candidates = connection.execute(
                "SELECT c.* FROM maintenance_candidates c WHERE c.definition_id=? AND c.definition_version=? "
                "AND c.status='CANDIDATE' AND NOT EXISTS (SELECT 1 FROM maintenance_circuits x "
                "WHERE x.definition_id=c.definition_id AND x.target_scope=c.target_scope "
                "AND x.status='OPEN' AND x.expires_at>?) ORDER BY c.created_at,c.candidate_id LIMIT 8",
                (definition['definition_id'], definition['version'], utc_now())).fetchall() if metadata_enabled else []
        scheduled = 0
        for candidate in candidates:
            if self._automatic_dream_stopping():
                return scheduled
            principal = Principal('dream', 'agent:dream', 'service', candidate['owner_scope'], (), '', future(5))
            with self.store.write_admission(self._automatic_dream_stop_event()) as admitted:
                if not admitted:
                    return scheduled
                self.maintenance_trigger(principal, {'definition_id': candidate['definition_id'],
                    'target_scope': candidate['target_scope'], 'expected_version': candidate['definition_version'],
                    'watermark': candidate['watermark'], 'idempotency_key': 'artifact-metadata:' + candidate['watermark'],
                    'defer_execution': True, 'trigger_fact': json.loads(candidate['fact_json'])})
            scheduled += 1
        if bridge is not None:
            if self._automatic_dream_stopping():
                return scheduled
            stop = self._automatic_dream_stop_event()
            content_scheduled = bridge.retry_candidates(**({'stop_event': stop} if stop is not None else {}))
        return scheduled + content_scheduled

    @staticmethod
    def _artifact_index_input(row) -> dict[str, Any]:
        return {'artifact_id': row['artifact_id'], 'version': row['version'], 'current_version': row['version'],
                'visible': row['status'] == 'COMMITTED', 'status': row['status'], 'content_hash': row['blob_hash'],
                'mime_type': row['media_type'], 'producer': row['producer'] or 'artifact.owner',
                'parent_artifact_id': row['parent_ref'] or row['artifact_id'],
                'visibility_fingerprint': hashlib.sha256(
                    f"{row['owner_scope']}|{row['status']}|{row['version']}".encode()).hexdigest()}

    def bind_artifact_content(self, router, control):
        with self._dream_artifact_admission_lock, self.store._write_lock:
            self._artifact_content_bridge = DreamArtifactContentBridge(self, router, control)
            # Serialize replay with an in-flight original source cursor update.
            self._dream_artifact_cursor = None
            self._dream_artifact_scan_after = 0.0
        self._dream_wake.set()

    def _run_dream(self, maintenance_id: str) -> None:
        # Only the original automatic worker observes the lifecycle fence here;
        # direct owner calls remain available for offline recovery/verification.
        if threading.current_thread() is self._dream_worker and self._dream_stop.is_set():
            return
        # Admit through the original Artifact owner before holding a Dream slot.
        # This prevents the maintenance lease starving the child resource grant.
        with self.store.connect() as connection:
            pending = connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=? AND status='WAITING'",
                (maintenance_id,)).fetchone()
            selected = None if pending is None else connection.execute(
                'SELECT * FROM maintenance_definitions WHERE definition_id=?', (pending['definition_id'],)).fetchone()
            foreground = connection.execute(_DREAM_FOREGROUND).fetchall()
        from .dream_execution import assignment_definition
        semantic_assignment = assignment_definition(json.loads(selected["payload_json"])) if selected else None
        if pending and semantic_assignment is not None:
            bridge = getattr(self, "_runtime_assignments", None)
            if bridge is None or not bridge.ready_to_claim(pending):
                return
        if pending and selected and not semantic_assignment and selected['category'] in CONTENT_CATEGORIES:
            if (selected['status'] not in {'ENABLED', 'PUBLISHED'}
                    or json.loads(selected['payload_json'] or '{}').get('enabled') is False
                    or pending['next_eligible_at'] and pending['next_eligible_at'] > utc_now()
                    or any(scope_contains(row['owner_scope'], pending['target_scope'])
                        or scope_contains(pending['target_scope'], row['owner_scope']) for row in foreground)):
                return
            bridge = getattr(self, '_artifact_content_bridge', None)
            if bridge is None:
                with self.store._write_lock, self.store.connect() as connection:
                    progress = json.loads(pending['progress_json'] or '{}')
                    progress.update(content_ready=False, content_wait_reason='Original Artifact content owner is not composed')
                    connection.execute("UPDATE maintenance_work SET progress_json=? WHERE maintenance_id=? AND status='WAITING' AND activation_epoch=?",
                        (json.dumps(progress), maintenance_id, pending['activation_epoch']))
                    connection.commit()
                return
            if not bridge.advance(pending, selected):
                return
        now, resource_key = utc_now(), f"dream-pool:{self.store.deployment_id}"
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Serialize against the original shutdown checkpoint transaction.
            # A selection made before stop cannot claim a new lease afterward.
            if threading.current_thread() is self._dream_worker and self._dream_stop.is_set():
                connection.rollback(); return
            row = connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=? AND status='WAITING'",
                                     (maintenance_id,)).fetchone()
            if not row:
                connection.rollback(); return
            definition = connection.execute('SELECT * FROM maintenance_definitions WHERE definition_id=?',
                (row['definition_id'],)).fetchone()
            if (definition is None or definition['status'] not in {'ENABLED', 'PUBLISHED'}
                    or json.loads(definition['payload_json'] or '{}').get('enabled') is False
                    or row['next_eligible_at'] and row['next_eligible_at'] > now):
                connection.rollback(); return
            blocked = connection.execute("SELECT 1 FROM dream_preemptions p JOIN operations o "
                "ON o.handle_id=p.interactive_handle_id WHERE p.maintenance_id=? AND p.status='ACTIVE' "
                "AND o.status NOT IN ('completed','failed','canceled','unknown') LIMIT 1",
                (maintenance_id,)).fetchone()
            foreground = connection.execute(_DREAM_FOREGROUND).fetchall()
            if blocked or any(scope_contains(scope['owner_scope'], row['target_scope'])
                    or scope_contains(row['target_scope'], scope['owner_scope']) for scope in foreground):
                connection.rollback(); return
            policy = connection.execute("SELECT version,data_json FROM resource_policy WHERE deployment_id=?",
                                        (self.store.deployment_id,)).fetchone()
            connection.execute("INSERT OR IGNORE INTO dream_resource_fences VALUES(?,0)", (resource_key,))
            token = int(connection.execute("SELECT current_fencing+1 FROM dream_resource_fences WHERE resource_key=?",
                                          (resource_key,)).fetchone()[0])
            connection.execute("UPDATE dream_resource_fences SET current_fencing=? WHERE resource_key=?", (token, resource_key))
            grant_id, lease_id = new_id("grant"), new_id("lease")
            policy_json = json.dumps(json.loads(policy["data_json"]), sort_keys=True, separators=(",", ":"))
            policy_hash = hashlib.sha256(policy_json.encode()).hexdigest()
            connection.execute("INSERT INTO resource_grants"
                               "(grant_id,owner_scope,capability,selector_json,amount_json,priority,status,policy_version,issued_at,policy_json,policy_hash) "
                               "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                               (grant_id, row["owner_scope"], "maintenance.dream", json.dumps({"pool": resource_key}),
                                json.dumps({"slots": 1}), 0, "ACTIVE", policy["version"] if policy else 1, now,
                                policy_json, policy_hash))
            connection.execute("INSERT INTO resource_leases VALUES(?,?,?,?,?,?,?,?)",
                               (lease_id, grant_id, row["owner_scope"], "ACTIVE", token,
                                f"maintenance:{maintenance_id}", now, "9999-12-31T23:59:59Z"))
            progress = json.loads(row["progress_json"] or "{}")
            checkpoint = dict(progress.get("checkpoint") or {"cursor": 0})
            checkpoint.update({"phase": "scan", "preemptible": True, "resource_key": resource_key,
                               "checkpoint_epoch": int(row["activation_epoch"])})
            progress.update({"percent": max(5, int(progress.get("percent", 0))), "checkpoint": checkpoint})
            connection.execute("UPDATE maintenance_work SET version=version+1,status='RUNNING',lease_id=?,"
                               "fencing_token=?,progress_json=?,attempt=CASE WHEN attempt<1 THEN 1 ELSE attempt END,"
                               "next_eligible_at=NULL,updated_at=? WHERE maintenance_id=?",
                               (lease_id, token, json.dumps(progress, ensure_ascii=False), now, maintenance_id))
            self.store._append_event(connection, f"maintenance:{maintenance_id}", "maintenance.claimed", "agent:dream",
                                     {"priority": 0, "preemptible": True, "activation_epoch": row["activation_epoch"],
                                      "grant_id": grant_id, "lease_id": lease_id, "fencing_token": token})
            connection.commit()
        # An admitted metadata page is a bounded local projection. Yield the
        # writer to queued foreground requests without sleeping through a short
        # worker's shutdown. Keep the normal grace period for all other jobs.
        local_page = (row["definition_id"] == "dream.file-metadata-index"
                      and definition["category"] == "file_metadata_index"
                      and progress.get("request_idempotency_key") == "artifact-metadata:" + row["watermark"]
                      and isinstance(progress.get("input_items"), list)
                      and not progress.get("runtime_assignments")
                      and assignment_definition(json.loads(definition["payload_json"])) is None)
        if local_page:
            time.sleep(0)
            if self._automatic_dream_stopping():
                return
        else:
            self._dream_stop.wait(0.75)
        with self.store.connect() as connection:
            current = connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=?", (maintenance_id,)).fetchone()
        if not current or current["status"] != "RUNNING" or current["lease_id"] != lease_id:
            self._dream_write(maintenance_id, row["activation_epoch"], lease_id, token,
                              {"phase": "late_scan", "cursor": 1})
            return
        with self.store.connect() as connection:
            definition = connection.execute("SELECT * FROM maintenance_definitions WHERE definition_id=?",
                                            (current["definition_id"],)).fetchone()
        if definition and assignment_definition(json.loads(definition["payload_json"])) is not None:
            bridge = getattr(self, "_runtime_assignments", None)
            if bridge is None:
                raise DomainFault(503, "MAINTENANCE_RUNTIME_UNBOUND", "dependency", "Original Runtime is not bound")
            bridge.advance(current, definition)
            return
        if definition and definition["category"] != "orphan_chain_repair":
            if definition["category"] in {"kb_dag_cleanup", "kb_salience_decay", "kb_edge_refine"}:
                from .dream_kb import DreamKnowledgeBridge
                try:
                    plan = DreamKnowledgeBridge(self).prepare(current)
                    result = {"status": "COMPLETED", "sqlite_facts": [], "events": [], "errors": [],
                              "kb_plan": plan, "checkpoint": {"completed": True, "supported_producer": "retrieval-memory-tree"}}
                except Exception as exc:
                    result = {"status": "FAILED", "sqlite_facts": [], "events": [],
                              "errors": [{"code": "DREAM_KB_OWNER_REJECTED", "message": str(exc), "retryable": False}],
                              "checkpoint": {"completed": False, "supported_producer": "retrieval-memory-tree"}}
                self._commit_dream_result(current, lease_id, token, result)
                return
            if definition["category"] in {"memory_tree_rebuild", "kb_abstract_split_merge"}:
                from .dream_memory_tree import DreamMemoryTreeBridge
                try:
                    prepared = DreamMemoryTreeBridge(self).prepare(current)
                    result = {"status": "COMPLETED", "sqlite_facts": [], "events": [],
                              "errors": [], "tree_prepared": prepared, "checkpoint": {"completed": True}}
                except Exception as exc:
                    result = {"status": "FAILED", "sqlite_facts": [], "events": [],
                              "errors": [{"code": "DREAM_MEMORY_TREE_PREPARATION_FAILED", "message": str(exc), "retryable": False}],
                              "checkpoint": {"completed": False}}
                self._commit_dream_result(current, lease_id, token, result)
                return
            try:
                items, runner_checkpoint = self._dream_input_snapshot(current, definition, lease_id, token)
            except Exception as exc:
                if not str(definition['category']).startswith('kb_'):
                    raise
                self._commit_dream_result(current, lease_id, token, {
                    'status': 'FAILED', 'sqlite_facts': [], 'events': [], 'checkpoint': {'completed': False},
                    'errors': [{'code': 'DREAM_KB_SNAPSHOT_REJECTED', 'message': str(exc), 'retryable': False}]})
                return
            if items is None:
                return
            payload = json.loads(definition["payload_json"] or "{}")
            result = self.dream_runner.run(
                current["definition_id"], owner_scope=current["target_scope"], items=items,
                idempotency_key=current["idempotency_key"], checkpoint=runner_checkpoint,
                batch_size=int(payload.get("max_batch") or payload.get("max_items") or 100),
                attempt=max(1, int(current["attempt"] or 1)), category=definition["category"],
                foreground_preempt_requested=lambda: self._dream_preempt_requested(
                    maintenance_id, current["activation_epoch"], lease_id, token))
            self._commit_dream_result(current, lease_id, token, result)
            return
        # RUNNING is an ordinary live activation, not durable orphan evidence.
        # The legacy continuation claim owner does not persist an execution
        # lease binding. Neither an absent local thread nor a different process
        # instance can establish abandonment across processes. Preserve nodes
        # until that owner supplies a fenced recovery contract; do not complete
        # this definition merely because no safe repair can currently be made.
        # The original commit owner rechecks Dream epoch/lease/fence atomically
        # before publishing this waiting checkpoint or releasing its lease.
        self._commit_dream_result(current, lease_id, token, {
            "status": "WAITING", "sqlite_facts": [], "events": [],
            "checkpoint": {"cursor": 0, "resume_required": True,
                           "recovery_owner_status": "durable_activation_binding_unavailable"},
            "errors": [{"code": "DREAM_ORPHAN_OWNER_UNBOUND", "category": "dependency",
                        "message": "Continuation recovery requires an original durable activation lease binding",
                        "retryable": True}],
        })

    def _dream_preempt_requested(self, maintenance_id: str, epoch: int,
                                 lease_id: str, token: int) -> bool:
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT status,activation_epoch,lease_id,fencing_token FROM maintenance_work "
                "WHERE maintenance_id=?", (maintenance_id,)).fetchone()
        return not bool(row and row["status"] == "RUNNING" and row["activation_epoch"] == epoch
                        and row["lease_id"] == lease_id and row["fencing_token"] == token)

    def _dream_input_snapshot(self, work, definition, lease_id: str,
                              token: int) -> tuple[list[dict[str, Any]] | None, dict[str, Any]]:
        progress = json.loads(work["progress_json"] or "{}")
        runner_checkpoint = dict(progress.get("runner_checkpoint") or {})
        if definition['category'] in CONTENT_CATEGORIES:
            receipts = {item['artifact_id']: item for item in progress.get('content_receipts') or []}
            items = [{**item, **receipts.get(item['artifact_id'], {})}
                for item in progress.get('content_inputs') or []]
            return items, runner_checkpoint
        paged = definition["category"] in RETRIEVAL_CATEGORIES and not isinstance(progress.get("input_items"), list)
        next_page = (paged and runner_checkpoint.get("completed") is True
                     and progress.get("retrieval_scan", {}).get("has_more", True))
        if isinstance(progress.get("input_snapshot"), list) and not next_page:
            return progress["input_snapshot"], runner_checkpoint
        scan = None
        if paged:
            with self.store.connect() as connection:
                items, scan = self._dream_retrieval_bridge().project_page(
                    connection, work, definition["category"], progress.get("retrieval_scan"),
                    progress.get("retrieval_jobs") or ())
            runner_checkpoint = {}
        elif isinstance(progress.get("input_items"), list):
            items = progress["input_items"]
        else:
            items = self._project_dream_inputs(work, definition)
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=?",
                                         (work["maintenance_id"],)).fetchone()
            valid = bool(current and current["status"] == "RUNNING"
                         and current["activation_epoch"] == work["activation_epoch"]
                         and current["lease_id"] == lease_id and current["fencing_token"] == token)
            if not valid:
                self.store._append_event(connection, f"maintenance:{work['maintenance_id']}",
                                         "maintenance.write_rejected", "agent:dream",
                                         {"phase": "snapshot", "activation_epoch": work["activation_epoch"],
                                          "lease_id": lease_id, "fencing_token": token})
                connection.commit()
                return None, {}
            latest = json.loads(current["progress_json"] or "{}")
            latest["input_snapshot"] = items
            latest["input_count"] = len(items)
            latest["runner_checkpoint"] = runner_checkpoint
            if scan is not None:
                latest["retrieval_scan"] = scan
            connection.execute("UPDATE maintenance_work SET progress_json=?,updated_at=? WHERE maintenance_id=?",
                               (json.dumps(latest, ensure_ascii=False), utc_now(), work["maintenance_id"]))
            connection.commit()
        return items, runner_checkpoint

    def bind_artifact_recovery(self, control):
        self.artifact_recovery_control = control

    def _dream_storage_bridge(self):
        return DreamStorageMaintenanceBridge(self.store, self.artifact_recovery_control)

    def _dream_retrieval_bridge(self):
        return DreamRetrievalMaintenanceBridge(
            self.store, getattr(self.memory_retrieval, "retrieval", None))

    def _project_dream_inputs(self, work, definition) -> list[dict[str, Any]]:
        category, target_scope = definition["category"], work["target_scope"]
        with self.store.connect() as connection:
            if category in STORAGE_CATEGORIES:
                return self._dream_storage_bridge().project_inputs(connection, work, category)
            if category in RETRIEVAL_CATEGORIES:
                return self._dream_retrieval_bridge().project_inputs(connection, work, category)
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if category == "memory_compression":
                rows = connection.execute(
                    "SELECT * FROM memories WHERE owner_scope=? ORDER BY memory_id", (work["owner_scope"],)).fetchall()
                items = []
                for row in rows:
                    payload = json.loads(row["payload_json"] or "{}")
                    scope = str(payload.get("scope") or work["owner_scope"])
                    if not scope_contains(target_scope, scope):
                        continue
                    items.append({"memory_id": row["memory_id"], "status": row["status"],
                                  "kind": row["kind"], "scope": scope, "source": row["source"],
                                  "evidence": json.loads(row[
                                      "verification_facts_json" if "verification_facts_json" in row.keys()
                                      else "evidence_json"] or "[]"),
                                  "conflicts": list(payload.get("conflicts") or []), "payload": payload})
                return items
            if category.startswith("kb_") or category == "kb_dag":
                from .dream_kb import project_knowledge_inputs
                return project_knowledge_inputs(self.store, connection, work)
            if category.startswith("file_") or category == "file_searchability":
                if "artifacts" not in tables:
                    return []
                rows = connection.execute(
                    "SELECT a.*,m.producer,m.parent_ref FROM artifacts a LEFT JOIN artifact_metadata m "
                    "ON m.artifact_id=a.artifact_id WHERE a.owner_scope=? ORDER BY a.artifact_id",
                    (target_scope,)).fetchall()
                def category_accepts(media_type: str) -> bool:
                    media_type = media_type.lower()
                    if category == "file_pdf_index":
                        return media_type == "application/pdf"
                    if category == "file_office_index":
                        return any(marker in media_type for marker in
                                   ("officedocument", "msword", "ms-excel", "ms-powerpoint", "opendocument"))
                    if category == "file_media_index":
                        return media_type.startswith(("audio/", "video/"))
                    if category == "file_image_index":
                        return media_type.startswith("image/")
                    return True
                return [self._artifact_index_input(row)
                        for row in rows if scope_contains(work["owner_scope"], row["owner_scope"])
                        and category_accepts(str(row["media_type"]))]
        return []

    def _commit_dream_result(self, work, lease_id: str, token: int,
                             result: dict[str, Any], *, pause_reason: str | None = None) -> bool:
        maintenance_id, epoch = work["maintenance_id"], work["activation_epoch"]
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=?",
                                     (maintenance_id,)).fetchone()
            lease = connection.execute("SELECT * FROM resource_leases WHERE lease_id=?", (lease_id,)).fetchone()
            valid = bool(row and lease and row["status"] == "RUNNING" and row["activation_epoch"] == epoch
                         and row["lease_id"] == lease_id and row["fencing_token"] == token
                         and lease["status"] == "ACTIVE" and lease["fencing_token"] == token)
            if not valid:
                self.store._append_event(connection, f"maintenance:{maintenance_id}",
                                         "maintenance.write_rejected", "agent:dream",
                                         {"phase": "task_commit", "activation_epoch": epoch,
                                          "lease_id": lease_id, "fencing_token": token})
                connection.commit()
                return False
            definition = connection.execute(
                "SELECT category FROM maintenance_definitions WHERE definition_id=?",
                (row["definition_id"],)).fetchone()
            semantic_assignment = bool(json.loads(row["progress_json"] or "{}").get("runtime_assignments"))
            retrieval_category = definition["category"] if definition and not semantic_assignment else None
            if semantic_assignment and result.get("status") == "COMPLETED":
                self._runtime_assignments.verify_completion(connection, row)
            if retrieval_category == 'orphan_chain_repair':
                continuation = getattr(getattr(getattr(self, 'runtime', None), 'dispatcher', None), 'continuation', None)
                if continuation is not None:
                    suggestions = continuation.maintenance_recovery_suggestions(connection, row['target_scope'])
                    unassociated=connection.execute("SELECT count(*) FROM continuation_nodes n WHERE n.owner_scope=? "
                        "AND n.state='RUNNING' AND NOT EXISTS(SELECT 1 FROM continuation_runtime_bindings b WHERE b.node_id=n.node_id)",
                        (row['target_scope'],)).fetchone()[0]
                    result = {**result, 'status': 'COMPLETED', 'errors': [],
                        'checkpoint': {'cursor': len(suggestions), 'resume_required': False,
                            'recovery_suggestions': suggestions,'unassociated_running_nodes':unassociated,
                            'scan_completed':True,'user_contract_completed': False}}
            retrieval_progress = {}
            if retrieval_category in CONTENT_CATEGORIES:
                terminal = json.loads(row['progress_json'] or '{}').get('content_terminal')
                if terminal:
                    result = {**result, 'status': 'FAILED', 'sqlite_facts': [], 'events': [],
                        'errors': [{'code': 'DREAM_CONTENT_OWNER_TERMINAL', 'message': terminal, 'retryable': False}]}
                else:
                    try:
                        self._artifact_content_bridge.validate_completion(connection, row)
                        receipts = json.loads(row['progress_json'] or '{}').get('content_receipts') or []
                        no_text = sum(item.get('content_outcome') == 'NO_EXTRACTABLE_TEXT' for item in receipts)
                        result['checkpoint'] = {**(result.get('checkpoint') or {}),
                            'content_indexed_items': len(receipts) - no_text,
                            'content_no_text_items': no_text,
                            'content_outcome': 'CHECKED_WITHOUT_TEXT' if no_text == len(receipts) and no_text
                                else 'CHECKED_WITH_MIXED_TEXT_COVERAGE' if no_text else 'TEXT_INDEXED'}
                    except Exception as exc:
                        result = {**result, 'status': 'WAITING', 'sqlite_facts': [], 'events': [],
                            'errors': [{'code': 'DREAM_CONTENT_OWNER_WAITING', 'message': str(exc), 'retryable': True}]}
            if retrieval_category in RETRIEVAL_CATEGORIES:
                result = dict(result)
                previous = json.loads(row["progress_json"] or "{}")
                connection.execute("SAVEPOINT dream_retrieval_admission")
                try:
                    if result.get("errors") or result.get("status") not in {"COMPLETED", "WAITING"}:
                        raise ValueError("Dream retrieval runner did not produce a valid batch: " +
                                         json.dumps(result.get("errors") or [], ensure_ascii=False))
                    if retrieval_category in {"memory_tree_rebuild", "kb_abstract_split_merge"}:
                        from .dream_memory_tree import DreamMemoryTreeBridge
                        retrieval_progress = DreamMemoryTreeBridge(self).consume(
                            connection, row, result.pop("tree_prepared", {}))
                    else:
                        retrieval_progress = self._dream_retrieval_bridge().consume(
                            connection, row, retrieval_category, result.get("sqlite_facts") or [], previous)
                    if (retrieval_progress["retrieval_pending_items"]
                            or previous.get("retrieval_scan", {}).get("has_more") is True):
                        result["status"] = "WAITING"
                    connection.execute("RELEASE dream_retrieval_admission")
                except Exception as exc:
                    connection.execute("ROLLBACK TO dream_retrieval_admission")
                    connection.execute("RELEASE dream_retrieval_admission")
                    result.update(status="FAILED", errors=[{
                        "code": "DREAM_RETRIEVAL_OWNER_REJECTED", "category": "maintenance",
                        "message": str(exc), "retryable": False}], sqlite_facts=[], events=[])
                    retrieval_progress = {key: value for key, value in previous.items()
                                          if key.startswith("retrieval_")}
                checkpoint = dict(result.get("checkpoint") or {})
                result["sqlite_facts"] = [{"table": "dream_task_idempotency", "operation": "UPSERT",
                    "key": {"idempotency_token": result["idempotency_token"]}, "values": {
                        "input_fingerprint": checkpoint.get("input_fingerprint", ""),
                        "status": result["status"], "checkpoint": checkpoint}}] if result.get("idempotency_token") else []
                # Runner completion describes suggestion production. Public completion
                # follows the existing retrieval workers' authoritative terminal state.
                result["events"] = [event for event in result.get("events") or []
                                    if event.get("event_type") != "dream.completed"]
            kb_progress = {}
            if retrieval_category in {'kb_dag_cleanup','kb_salience_decay','kb_edge_refine'}:
                result = dict(result)
                connection.execute('SAVEPOINT dream_kb_owner')
                try:
                    if result.get('status') != 'COMPLETED' or result.get('errors'):
                        raise ValueError(json.dumps(result.get('errors') or [], ensure_ascii=False))
                    from .dream_kb import DreamKnowledgeBridge
                    kb_progress = DreamKnowledgeBridge(self).consume(connection, row, result.pop('kb_plan', None))
                    connection.execute('RELEASE dream_kb_owner')
                except Exception as exc:
                    connection.execute('ROLLBACK TO dream_kb_owner'); connection.execute('RELEASE dream_kb_owner')
                    result.update(status='FAILED', errors=[{'code': 'DREAM_KB_OWNER_REJECTED',
                        'message': str(exc), 'retryable': False}], sqlite_facts=[], events=[])
            storage_progress = {}
            if retrieval_category in STORAGE_CATEGORIES:
                result = dict(result)
                previous = json.loads(row["progress_json"] or "{}")
                connection.execute("SAVEPOINT dream_storage_owner")
                try:
                    if result.get("errors") or result.get("status") not in {"COMPLETED", "WAITING"}:
                        raise ValueError("Dream storage runner did not produce a valid batch")
                    storage_progress = self._dream_storage_bridge().consume(
                        connection, row, retrieval_category, result.get("sqlite_facts") or [], previous)
                    connection.execute("RELEASE dream_storage_owner")
                except Exception as exc:
                    connection.execute("ROLLBACK TO dream_storage_owner")
                    connection.execute("RELEASE dream_storage_owner")
                    result.update(status="FAILED", errors=[{
                        "code": "DREAM_STORAGE_OWNER_REJECTED", "category": "maintenance",
                        "message": str(exc), "retryable": False}])
                    storage_progress = {key: value for key, value in previous.items() if key.startswith("storage_")}
                checkpoint = dict(result.get("checkpoint") or {})
                result["sqlite_facts"] = [{"table": "dream_task_idempotency", "operation": "UPSERT",
                    "key": {"idempotency_token": result["idempotency_token"]}, "values": {
                        "input_fingerprint": checkpoint.get("input_fingerprint", ""),
                        "status": result["status"], "checkpoint": checkpoint}}] if result.get("idempotency_token") else []
                result["events"] = []
            applied = 0
            for fact in result.get("sqlite_facts") or []:
                applied += self._apply_dream_fact(connection, row, fact)
            if retrieval_category in RETRIEVAL_CATEGORIES:
                applied = int(retrieval_progress.get("retrieval_completed_items", 0))
            if retrieval_category in STORAGE_CATEGORIES:
                applied = int(storage_progress.get("storage_recovered_items", 0)) + int(storage_progress.get("storage_deleted_items", 0))
            if retrieval_category in {'kb_dag_cleanup','kb_salience_decay','kb_edge_refine'}:
                applied = int(kb_progress.get('kb_applied_records', 0))
            for event in result.get("events") or []:
                self.store._append_event(connection, f"maintenance:{maintenance_id}",
                                         str(event.get("event_type") or "dream.task_event"),
                                         str(event.get("actor_id") or "agent:dream"),
                                         {**dict(event.get("payload") or {}),
                                          "task_stream_id": event.get("stream_id"),
                                          "public_sse": False})
            runner_checkpoint = dict(result.get("checkpoint") or {})
            progress = json.loads(row["progress_json"] or "{}")
            progress.update(retrieval_progress)
            progress.update(storage_progress)
            progress.update(kb_progress)
            progress.update({"runner_checkpoint": runner_checkpoint,
                             "checkpoint": {**runner_checkpoint, "phase": "task_batch"},
                             "task_status": result.get("status"), "applied_facts": applied,
                             "errors": result.get("errors") or [],
                             "percent": 100 if result.get("status") == "COMPLETED" else
                                        min(99, int(progress.get("percent", 5)) + 10)})
            handle = connection.execute("SELECT handle_id FROM maintenance_commands WHERE maintenance_id=?",
                                        (maintenance_id,)).fetchone()["handle_id"]
            status = str(result.get("status") or "FAILED")
            if status == "COMPLETED":
                connection.execute(
                    "UPDATE maintenance_work SET version=version+1,status='COMPLETED',progress_json=?,"
                    "updated_at=? WHERE maintenance_id=?",
                    (json.dumps(progress, ensure_ascii=False), utc_now(), maintenance_id))
                connection.execute("UPDATE resource_leases SET status='RELEASED' WHERE lease_id=?", (lease_id,))
                outcome = {"maintenance_id": maintenance_id, "status": "COMPLETED",
                           "definition_id": row["definition_id"], "watermark": row["watermark"],
                           "applied_facts": applied, "checkpoint": runner_checkpoint,
                           **retrieval_progress, **storage_progress, **kb_progress}
                connection.execute("UPDATE operations SET status='completed',result_json=?,updated_at=? WHERE handle_id=?",
                                   (json.dumps(outcome, ensure_ascii=False), utc_now(), handle))
                self.store._append_event(connection, f"maintenance:{maintenance_id}",
                                         "maintenance.completed", "agent:dream", outcome)
                self.store._append_public_event(connection, handle, "done", outcome, "agent:dream")
            elif status == "WAITING":
                connection.execute(
                    "UPDATE maintenance_work SET version=version+1,status=?,pause_reason=?,activation_epoch=activation_epoch+1,"
                    "lease_id=NULL,fencing_token=NULL,progress_json=?,next_eligible_at=?,updated_at=? WHERE maintenance_id=?",
                    ("PAUSED" if pause_reason else "WAITING", pause_reason,
                     json.dumps(progress, ensure_ascii=False), utc_now(), utc_now(), maintenance_id))
                connection.execute("UPDATE resource_leases SET status='RELEASED' WHERE lease_id=?", (lease_id,))
                connection.execute("UPDATE operations SET status='waiting',updated_at=? WHERE handle_id=?",
                                   (utc_now(), handle))
                self.store._append_event(connection, f"maintenance:{maintenance_id}",
                                         "maintenance.checkpointed", "agent:dream",
                                         {"checkpoint": runner_checkpoint, "applied_facts": applied,
                                          "next_activation_epoch": epoch + 1})
            else:
                reason = ((result.get("errors") or [{}])[0].get("code") or "DREAM_TASK_FAILED")
                expires_at = future(5)
                connection.execute(
                    "UPDATE maintenance_work SET version=version+1,status='FAILED',progress_json=?,updated_at=? "
                    "WHERE maintenance_id=?", (json.dumps(progress, ensure_ascii=False), utc_now(), maintenance_id))
                connection.execute("UPDATE resource_leases SET status='RELEASED' WHERE lease_id=?", (lease_id,))
                connection.execute(
                    "INSERT INTO maintenance_circuits VALUES(?,?,?,?,?,?,?) ON CONFLICT(definition_id,target_scope) "
                    "DO UPDATE SET status='OPEN',reason=excluded.reason,failures=maintenance_circuits.failures+1,"
                    "opened_at=excluded.opened_at,expires_at=excluded.expires_at",
                    (row["definition_id"], row["target_scope"], "OPEN", reason, 1, utc_now(), expires_at))
                error = {"code": reason, "category": "maintenance", "retryable": False,
                         "definition_id": row["definition_id"], "target_scope": row["target_scope"],
                         "expires_at": expires_at}
                connection.execute("UPDATE operations SET status='failed',error_json=?,updated_at=? WHERE handle_id=?",
                                   (json.dumps(error), utc_now(), handle))
                self.store._append_event(connection, f"maintenance:{maintenance_id}",
                                         "maintenance.failed", "agent:dream", error)
                self.store._append_public_event(connection, handle, "error", error, "agent:dream")
            connection.commit()
        if storage_progress.get("storage_recovered_items"):
            self.artifact_recovery_control.rebuild_control_projections()
        return True

    def _apply_dream_fact(self, connection, work, fact: dict[str, Any]) -> int:
        table, operation = fact.get("table"), fact.get("operation")
        key, values = dict(fact.get("key") or {}), dict(fact.get("values") or {})
        now = utc_now()
        if table == "dream_task_idempotency" and operation == "UPSERT":
            checkpoint = values.get("checkpoint") or {}
            connection.execute(
                "INSERT INTO dream_task_runs VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(idempotency_token) DO UPDATE SET input_fingerprint=excluded.input_fingerprint,"
                "status=excluded.status,checkpoint_json=excluded.checkpoint_json,attempt=excluded.attempt,updated_at=excluded.updated_at",
                (key["idempotency_token"], work["maintenance_id"], work["definition_id"],
                 work["owner_scope"], values["input_fingerprint"], values["status"],
                 json.dumps(checkpoint, ensure_ascii=False), int(checkpoint.get("attempt", work["attempt"] or 1)), now))
            return 1
        if table == "memories" and operation == "INSERT_OR_IGNORE":
            content_hash = key["content_hash"]
            existing = connection.execute("SELECT memory_id FROM dream_memory_candidates WHERE content_hash=?",
                                          (content_hash,)).fetchone()
            if existing:
                return 0
            memory_id = "memory-dream-" + content_hash[:32]
            source_ids = list(values.get("source_memory_ids") or [])
            payload = dict(values.get("payload") or {})
            payload.update({"scope": values.get("scope"), "conflicts": values.get("conflicts") or [],
                            "producer": values.get("producer"), "content_hash": content_hash,
                            "source_memory_ids": source_ids})
            connection.execute("INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (memory_id, work["owner_scope"], 0, "CANDIDATE",
                                str(values.get("kind") or "compressed"), str(values.get("source") or "dream"),
                                json.dumps(values.get("evidence") or [], ensure_ascii=False),
                                json.dumps(payload, ensure_ascii=False), now, now))
            connection.execute("INSERT INTO dream_memory_candidates VALUES(?,?,?,?,?,?)",
                               (content_hash, memory_id, work["owner_scope"], work["definition_id"],
                                str(source_ids[0] if source_ids else ""), now))
            self.store._append_event(connection, f"memory:{memory_id}", "memory.candidate", "agent:dream",
                                     {"source_memory_ids": source_ids, "content_hash": content_hash,
                                      "scope": values.get("scope"), "status": "CANDIDATE"})
            return 1
        if table in {"kb_nodes", "kb_edges"} and operation == "UPSERT":
            # No semantic worker/owner receipt currently backs these proposals.
            # Reject legacy version-only facts as well as freshly supplied ones;
            # never overwrite content, lineage or the retrieval-memory-tree producer.
            return 0
        if table == "artifact_search_index":
            artifact_id = key["artifact_id"]
            if key.get('owner_scope') != work['target_scope'] or not scope_contains(work['owner_scope'], work['target_scope']):
                return 0
            source = connection.execute('SELECT * FROM artifacts WHERE artifact_id=? AND owner_scope=?',
                                        (artifact_id, work['target_scope'])).fetchone()
            preconditions = fact.get('preconditions') or {}
            if operation == "DELETE_WHERE_VERSION":
                # Only retire a derived index whose source is no longer the
                # current committed version. Never delete Artifact/blob data.
                if source and source['status'] == 'COMMITTED' and source['version'] <= int(preconditions.get('indexed_source_version', 0)):
                    return 0
                return connection.execute(
                    "DELETE FROM artifact_search_index WHERE owner_scope=? AND artifact_id=? AND source_version<=?",
                    (work["target_scope"], artifact_id,
                     int((fact.get("preconditions") or {}).get("indexed_source_version", 0)))).rowcount
            if operation == "UPSERT":
                if (source is None or source['status'] != 'COMMITTED'
                        or source['version'] != preconditions.get('source_version')
                        or source['version'] != values.get('source_version')
                        or source['blob_hash'] != preconditions.get('source_hash')
                        or source['blob_hash'] != values.get('source_hash')
                        or preconditions.get('visible') is not True):
                    return 0
                indexed = connection.execute('SELECT source_version,source_hash,text_hash,thumbnail_hash FROM artifact_search_index WHERE owner_scope=? AND artifact_id=?',
                                             (work['target_scope'], artifact_id)).fetchone()
                if indexed and indexed['source_version'] > source['version']:
                    return 0
                if (indexed and indexed['source_version'] == source['version'] and indexed['source_hash'] == source['blob_hash']
                        and (indexed['text_hash'] or indexed['thumbnail_hash'])
                        and not values.get('text_hash') and not values.get('thumbnail_hash')):
                    # A late metadata-only batch must not erase richer current
                    # document/OCR/thumbnail derivations from the same owner.
                    return 0
                connection.execute(
                    "INSERT INTO artifact_search_index VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(owner_scope,artifact_id) DO UPDATE SET source_version=excluded.source_version,"
                    "index_hash=excluded.index_hash,producer=excluded.producer,parent_artifact_id=excluded.parent_artifact_id,"
                    "source_hash=excluded.source_hash,text_hash=excluded.text_hash,thumbnail_hash=excluded.thumbnail_hash,"
                    "visibility_fingerprint=excluded.visibility_fingerprint,status='ACTIVE',updated_at=excluded.updated_at",
                    (work["target_scope"], artifact_id, int(values["source_version"]), values["index_hash"],
                     str(values.get("producer") or work["definition_id"]), values["parent_artifact_id"],
                     values["source_hash"], values.get("text_hash"), values.get("thumbnail_hash"),
                     values.get("visibility_fingerprint"), "ACTIVE", now))
                return 1
        return 0

    def _dream_write(self, maintenance_id: str, epoch: int, lease_id: str, token: int,
                     progress: dict[str, Any]) -> bool:
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM maintenance_work WHERE maintenance_id=?", (maintenance_id,)).fetchone()
            lease = connection.execute("SELECT * FROM resource_leases WHERE lease_id=?", (lease_id,)).fetchone()
            valid = bool(row and lease and row["status"] == "RUNNING" and row["activation_epoch"] == epoch
                         and row["lease_id"] == lease_id and row["fencing_token"] == token
                         and lease["status"] == "ACTIVE" and lease["fencing_token"] == token)
            if not valid:
                self.store._append_event(connection, f"maintenance:{maintenance_id}", "maintenance.write_rejected",
                                         "agent:dream", {"activation_epoch": epoch, "lease_id": lease_id,
                                                         "fencing_token": token, "reason": "stale_fence"})
                connection.commit(); return False
            status = "COMPLETED" if progress.get("completed") else "RUNNING"
            connection.execute("UPDATE maintenance_work SET version=version+1,status=?,progress_json=?,updated_at=? WHERE maintenance_id=?",
                               (status, json.dumps({"percent": 100 if status == "COMPLETED" else 50,
                                                    "checkpoint": progress}), utc_now(), maintenance_id))
            self.store._append_event(connection, f"maintenance:{maintenance_id}", "maintenance.completed" if status == "COMPLETED" else "maintenance.progressed",
                                     "agent:dream", {"activation_epoch": epoch, "lease_id": lease_id,
                                                     "fencing_token": token, "repaired_node_id": progress.get("repaired_node_id")})
            if status == "COMPLETED":
                connection.execute("UPDATE resource_leases SET status='RELEASED' WHERE lease_id=?", (lease_id,))
                handle = connection.execute("SELECT handle_id FROM maintenance_commands WHERE maintenance_id=?",
                                            (maintenance_id,)).fetchone()["handle_id"]
                result = {"maintenance_id": maintenance_id, "status": status,
                          "repaired_node_id": progress.get("repaired_node_id")}
                connection.execute("UPDATE operations SET status='completed',result_json=?,updated_at=? WHERE handle_id=?",
                                   (json.dumps(result), utc_now(), handle))
                self.store._append_public_event(connection, handle, "done", result, "agent:dream")
            connection.commit(); return True

    def _preempt_dream_for_interactive(self, interactive_handle_id: str, principal: Principal) -> None:
        bridge = getattr(self, "_runtime_assignments", None)
        if bridge is not None:
            with self.store.connect() as connection:
                if bridge.internal(connection, interactive_handle_id):
                    return
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT OR IGNORE INTO dream_foreground VALUES(?)", (interactive_handle_id,))
            # Unclaimed jobs own no resource to revoke. Only include WAITING
            # work if another live foreground request already preempted it, so
            # each overlapping caller continues to fence that same snapshot.
            rows = connection.execute(
                "SELECT w.* FROM maintenance_work w JOIN maintenance_definitions d ON d.definition_id=w.definition_id "
                "WHERE w.maintenance_id IN (SELECT maintenance_id FROM maintenance_work WHERE status='RUNNING' "
                "UNION SELECT p.maintenance_id FROM dream_preemptions p JOIN operations o "
                "ON o.handle_id=p.interactive_handle_id WHERE p.status='ACTIVE' "
                "AND o.status NOT IN ('completed','failed','canceled','unknown')) "
                "AND d.is_dream=1 AND d.preemptible=1 AND w.status IN ('RUNNING','WAITING') "
                "AND (?=w.target_scope OR instr(?,w.target_scope||'/')=1 OR instr(w.target_scope,?||'/')=1)",
                (principal.owner_scope, principal.owner_scope, principal.owner_scope)).fetchall()
            for row in rows:
                if connection.execute("SELECT 1 FROM dream_preemptions WHERE interactive_handle_id=? "
                        "AND maintenance_id=? AND status='ACTIVE'",
                        (interactive_handle_id, row['maintenance_id'])).fetchone():
                    continue
                progress = json.loads(row['progress_json'] or '{}')
                prior_checkpoint = dict(progress.get('checkpoint') or {})
                checkpoint = {**prior_checkpoint, "phase": "preempted", "cursor": prior_checkpoint.get("cursor", 0),
                              "checkpoint_epoch": int(row["activation_epoch"]),
                              "reason": "interactive_admission", "resume_required": True,
                              "prior_lease_id": row["lease_id"],
                              "prior_fencing_token": row["fencing_token"]}
                connection.execute("UPDATE resource_leases SET status='REVOKED',fencing_token=fencing_token+1 WHERE lease_id=? AND status='ACTIVE'",
                                   (row["lease_id"],))
                next_epoch = int(row['activation_epoch']) + (1 if row['status'] == 'RUNNING' else 0)
                progress['checkpoint'] = checkpoint
                connection.execute("UPDATE maintenance_work SET version=version+1,status='WAITING',activation_epoch=?,"
                                   "lease_id=NULL,fencing_token=NULL,progress_json=?,updated_at=? WHERE maintenance_id=?",
                                   (next_epoch, json.dumps(progress, ensure_ascii=False), utc_now(), row["maintenance_id"]))
                resource_key = f"dream-pool:{self.store.deployment_id}"
                connection.execute("INSERT OR IGNORE INTO dream_resource_fences VALUES(?,?)",
                                   (resource_key, int(row["fencing_token"] or 0)))
                next_token = int(connection.execute("SELECT current_fencing+1 FROM dream_resource_fences WHERE resource_key=?",
                                                    (resource_key,)).fetchone()[0])
                connection.execute("UPDATE dream_resource_fences SET current_fencing=? WHERE resource_key=?", (next_token, resource_key))
                policy = connection.execute("SELECT version,data_json FROM resource_policy WHERE deployment_id=?",
                                            (self.store.deployment_id,)).fetchone()
                grant_id, interactive_lease = new_id("grant"), new_id("lease")
                policy_json = json.dumps(json.loads(policy["data_json"]), sort_keys=True, separators=(",", ":"))
                policy_hash = hashlib.sha256(policy_json.encode()).hexdigest()
                connection.execute("INSERT INTO resource_grants"
                                   "(grant_id,owner_scope,capability,selector_json,amount_json,priority,status,policy_version,issued_at,policy_json,policy_hash) "
                                   "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                   (grant_id, principal.owner_scope, "interaction", json.dumps({"pool": resource_key}),
                                    json.dumps({"slots": 1}), 100, "ACTIVE", policy["version"] if policy else 1, utc_now(),
                                    policy_json, policy_hash))
                connection.execute("INSERT INTO resource_leases VALUES(?,?,?,?,?,?,?,?)",
                                   (interactive_lease, grant_id, principal.owner_scope, "ACTIVE", next_token,
                                    f"operation:{interactive_handle_id}", utc_now(), "9999-12-31T23:59:59Z"))
                connection.execute("INSERT OR REPLACE INTO dream_preemptions VALUES(?,?,?,?,?)",
                                   (interactive_handle_id, row["maintenance_id"], interactive_lease, "ACTIVE", utc_now()))
                self.store._append_event(connection, f"maintenance:{row['maintenance_id']}", "checkpoint.written",
                                         principal.principal_id, {"checkpoint": checkpoint, "activation_epoch": row["activation_epoch"]})
                self.store._append_event(connection, f"maintenance:{row['maintenance_id']}", "maintenance.preempted",
                                         principal.principal_id, {"old_lease_id": row["lease_id"],
                                                                  "new_activation_epoch": next_epoch,
                                                                  "interactive_lease_id": interactive_lease,
                                                                  "old_epoch_write_accepted": False})
            connection.commit()
        if bridge is not None:
            bridge.interrupt([row["maintenance_id"] for row in rows], "pause")

    def _interactive_terminal(self, handle_id: str) -> None:
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM dream_foreground WHERE handle_id=?", (handle_id,))
            rows = connection.execute("SELECT * FROM dream_preemptions WHERE interactive_handle_id=? AND status='ACTIVE'",
                                      (handle_id,)).fetchall()
            for row in rows:
                connection.execute("UPDATE resource_leases SET status='RELEASED' WHERE lease_id=?", (row["interactive_lease_id"],))
                connection.execute("UPDATE dream_preemptions SET status='RELEASED' WHERE interactive_handle_id=? AND maintenance_id=?",
                                   (handle_id, row["maintenance_id"]))
                self.store._append_event(connection, f"maintenance:{row['maintenance_id']}", "maintenance.resume_eligible",
                                         "scheduler", {"interactive_handle_id": handle_id})
            connection.commit()
