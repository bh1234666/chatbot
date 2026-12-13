from __future__ import annotations

import hashlib
import base64
import ctypes
import io
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any
from ctypes import wintypes

from .domain import DomainFault, Principal, Store, future, new_id, scope_contains, utc_now
from src.adapters.sqlite.artifact_derivation import DerivedArtifactWrite
from .local_compiler_provider import initialize_loopback_compiler_endpoint
from .speech.registry import select_speech_module
from .control_projection_incremental import EVENT_TYPES as _CONTROL_EVENTS


_CONTROL_TYPES_SQL = "(" + ",".join("'" + kind + "'" for kind in _CONTROL_EVENTS) + ")"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _dpapi(value: bytes, protect: bool) -> bytes:
    if os.name != "nt":
        raise DomainFault(503, "SECRET_PROVIDER_UNAVAILABLE", "dependency", "Windows DPAPI is unavailable")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    source_buffer = ctypes.create_string_buffer(value)
    source = _DATA_BLOB(len(value), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_byte)))
    target = _DATA_BLOB()
    if protect:
        ok = crypt32.CryptProtectData(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(target))
    else:
        ok = crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(target))
    if not ok:
        raise DomainFault(503, "SECRET_PROVIDER_FAILED", "dependency", "Windows DPAPI operation failed")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(target.pbData)


class ControlServices:
    def __init__(self, store: Store, *, qq_observation_only: bool = False):
        self.store = store
        self._projection_rebuild_lock = threading.RLock()
        self._projection_cache = None
        self.qq_observation_only = qq_observation_only
        self._execution_revoker = None
        self.blob_root = store.data_dir / "blobs"
        self.blob_root.mkdir(parents=True, exist_ok=True)
        self._initialize()
        self.lease_recovery_observation = self.reclaim_expired_leases()

    def bind_execution_revoker(self, revoker) -> None:
        """Bind the in-process Windows Job fence without coupling app routes."""
        if not callable(revoker):
            raise TypeError("execution revoker must be callable")
        self._execution_revoker = revoker

    def _check_qq_observation_configuration(self, kind, configuration):
        if (self.qq_observation_only and str(kind).lower() == "qq"
                and configuration.get("outbound_enabled") is True):
            raise DomainFault(403, "QQ_OBSERVATION_ONLY", "authorization",
                              "Deployment observation mode prevents enabling QQ outbound")

    def _initialize(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS endpoints(
          endpoint_id TEXT PRIMARY KEY, kind TEXT NOT NULL, owner_scope TEXT NOT NULL,
          version INTEGER NOT NULL, status TEXT NOT NULL, address TEXT NOT NULL,
          launch_mode TEXT NOT NULL, configuration_json TEXT NOT NULL,
          last_observation_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          limit_enforced INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS secret_status(
          purpose TEXT PRIMARY KEY, version INTEGER NOT NULL, secret_hash TEXT NOT NULL,
          secret_ref TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS secret_material(
          purpose TEXT PRIMARY KEY,ciphertext_b64 TEXT NOT NULL,updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS approvals(
          approval_id TEXT PRIMARY KEY, owner_scope TEXT NOT NULL, version INTEGER NOT NULL,
          status TEXT NOT NULL, data_json TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS artifacts(
          artifact_id TEXT PRIMARY KEY, owner_scope TEXT NOT NULL, version INTEGER NOT NULL,
          status TEXT NOT NULL, blob_hash TEXT NOT NULL, size INTEGER NOT NULL,
          media_type TEXT NOT NULL, display_name TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS artifact_writes(
          reservation_id TEXT PRIMARY KEY, artifact_id TEXT, owner_scope TEXT NOT NULL,
          status TEXT NOT NULL, fencing_token INTEGER NOT NULL, policy_version INTEGER NOT NULL,
          expected_bytes INTEGER NOT NULL, actual_bytes INTEGER, created_at TEXT NOT NULL, completed_at TEXT);
        CREATE TABLE IF NOT EXISTS artifact_metadata(
          artifact_id TEXT PRIMARY KEY, producer TEXT NOT NULL, parent_ref TEXT,
          transform TEXT, retention TEXT NOT NULL,
          FOREIGN KEY(artifact_id) REFERENCES artifacts(artifact_id));
        CREATE TABLE IF NOT EXISTS artifact_projection(
          artifact_id TEXT PRIMARY KEY, owner_scope TEXT NOT NULL, version INTEGER NOT NULL,
          status TEXT NOT NULL, blob_hash TEXT NOT NULL, size INTEGER NOT NULL,
          media_type TEXT NOT NULL, display_name TEXT NOT NULL, created_at TEXT NOT NULL,
          producer TEXT NOT NULL, parent_ref TEXT, transform TEXT, retention TEXT NOT NULL,
          source_event_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS projection_target_state(
          projection_id TEXT NOT NULL, target_stream_id TEXT NOT NULL,
          source_count INTEGER NOT NULL, cursor_hash TEXT NOT NULL,
          watermark_event_id TEXT NOT NULL, watermark_stream_seq INTEGER NOT NULL,
          public_row_hash TEXT NOT NULL, rebuilt_at TEXT NOT NULL,
          PRIMARY KEY(projection_id,target_stream_id));
        CREATE TABLE IF NOT EXISTS resource_policy(
          deployment_id TEXT PRIMARY KEY, version INTEGER NOT NULL, data_json TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS resource_grants(
          grant_id TEXT PRIMARY KEY, owner_scope TEXT NOT NULL, capability TEXT NOT NULL,
          selector_json TEXT NOT NULL, amount_json TEXT NOT NULL, priority INTEGER NOT NULL,
          status TEXT NOT NULL, policy_version INTEGER NOT NULL, issued_at TEXT NOT NULL,
          policy_json TEXT, policy_hash TEXT);
        CREATE TABLE IF NOT EXISTS resource_leases(
          lease_id TEXT PRIMARY KEY, grant_id TEXT NOT NULL, owner_scope TEXT NOT NULL,
          status TEXT NOT NULL, fencing_token INTEGER NOT NULL, holder TEXT NOT NULL,
          issued_at TEXT NOT NULL, expires_at TEXT NOT NULL,
          FOREIGN KEY(grant_id) REFERENCES resource_grants(grant_id));
        -- Follow live leases rather than the accumulated retired ledger.
        -- These access paths do not change resource or fencing decisions.
        CREATE INDEX IF NOT EXISTS resource_leases_active_grant_expiry_v1
          ON resource_leases(grant_id,expires_at,lease_id,owner_scope) WHERE status='ACTIVE';
        CREATE INDEX IF NOT EXISTS resource_leases_active_expiry_v1
          ON resource_leases(status,expires_at,lease_id) WHERE status='ACTIVE';
        CREATE INDEX IF NOT EXISTS resource_grants_owner_capability_v1
          ON resource_grants(owner_scope,capability,grant_id);
        -- Cover the three migration probes without visiting event payloads.
        -- SQLite matches each equality to a separate OR term of this predicate.
        CREATE INDEX IF NOT EXISTS domain_events_control_seed_v1
          ON domain_events(stream_id,event_type)
          WHERE event_type='artifact.snapshot' OR event_type='resource.grant_snapshot'
             OR event_type='resource.lease_snapshot';
        CREATE TABLE IF NOT EXISTS resource_grant_projection(
          grant_id TEXT PRIMARY KEY, owner_scope TEXT NOT NULL, capability TEXT NOT NULL,
          selector_json TEXT NOT NULL, amount_json TEXT NOT NULL, priority INTEGER NOT NULL,
          status TEXT NOT NULL, policy_version INTEGER NOT NULL, issued_at TEXT NOT NULL,
          source_event_id TEXT NOT NULL, policy_json TEXT, policy_hash TEXT);
        CREATE TABLE IF NOT EXISTS resource_lease_projection(
          lease_id TEXT PRIMARY KEY, grant_id TEXT NOT NULL, owner_scope TEXT NOT NULL,
          status TEXT NOT NULL, fencing_token INTEGER NOT NULL, holder TEXT NOT NULL,
          issued_at TEXT NOT NULL, expires_at TEXT NOT NULL, source_event_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS deployment_commands(
          handle_id TEXT PRIMARY KEY, command_id TEXT UNIQUE NOT NULL, action TEXT NOT NULL,
          expected_version INTEGER NOT NULL, status TEXT NOT NULL, result_json TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS managed_endpoint_commands(
          handle_id TEXT PRIMARY KEY, endpoint_id TEXT NOT NULL, owner_scope TEXT NOT NULL,
          action TEXT NOT NULL, expected_version INTEGER NOT NULL, status TEXT NOT NULL,
          result_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS managed_endpoint_processes(
          endpoint_id TEXT PRIMARY KEY, status TEXT NOT NULL, pid INTEGER,
          image_path TEXT, started_at TEXT, supervisor_pid INTEGER,
          ownership_json TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS composition_bindings(
          binding_id TEXT PRIMARY KEY,endpoint_kind TEXT NOT NULL,endpoint_id TEXT NOT NULL,
          endpoint_version INTEGER NOT NULL,adapter TEXT NOT NULL,status TEXT NOT NULL,
          activation TEXT NOT NULL,revision INTEGER NOT NULL,manifest_json TEXT NOT NULL,updated_at TEXT NOT NULL);
        """
        default_policy = {
            "allow_gpu": False, "gpu_devices": [], "max_vram_mb": 0,
            "max_ram_mb": 2048, "max_cpu_cores": 2, "max_processes": 8,
            "max_concurrency": 4, "max_duration_seconds": 300,
            "workspace_roots": [], "max_disk_mb": 1024, "network": "deny",
            "retrieval_query_limits": {"max_top_k": 50,
                                        "max_context_budget_tokens": 50000,
                                        "max_deadline_ms": 300000},
        }
        with self.store.connect() as connection:
            connection.executescript(schema)
            # A constant key keeps the subset in rowid order. Replay still reads
            # the authoritative rows, without indexing large payloads or sorting
            # unrelated runtime events on each short-lived worker's first read.
            connection.execute("CREATE INDEX IF NOT EXISTS domain_events_control_replay_v1 "
                               "ON domain_events((1)) WHERE event_type IN " + _CONTROL_TYPES_SQL)
            connection.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES('deployment_version','1')")
            connection.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES('composition_revision','0')")
            connection.execute("INSERT OR IGNORE INTO resource_policy VALUES(?,?,?,?)",
                               (self.store.deployment_id, 1, json.dumps(default_policy), utc_now()))
            for table in ("resource_grants", "resource_grant_projection"):
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
                if "policy_json" not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN policy_json TEXT")
                if "policy_hash" not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN policy_hash TEXT")
            endpoint_columns = {row[1] for row in connection.execute("PRAGMA table_info(endpoints)").fetchall()}
            if "limit_enforced" not in endpoint_columns:
                connection.execute("ALTER TABLE endpoints ADD COLUMN limit_enforced INTEGER NOT NULL DEFAULT 0")
            canonical = json.dumps(default_policy, sort_keys=True, separators=(",", ":"))
            active = connection.execute("SELECT version,data_json FROM resource_policy WHERE deployment_id=?",
                                        (self.store.deployment_id,)).fetchone()
            if active:
                canonical = json.dumps(json.loads(active["data_json"]), sort_keys=True, separators=(",", ":"))
            connection.execute(
                "UPDATE resource_grants SET policy_json=COALESCE(policy_json,?),policy_hash=COALESCE(policy_hash,?) "
                "WHERE policy_json IS NULL OR policy_hash IS NULL",
                (canonical, hashlib.sha256(canonical.encode()).hexdigest()))
        self._install_control_projection_revision()
        self._seed_projection_snapshots()
        self.rebuild_control_projections()

    def _seed_projection_snapshots(self) -> None:
        """One-time migration: establish authoritative snapshot events for existing rows."""
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            artifacts = connection.execute(
                "SELECT a.*,m.producer,m.parent_ref,m.transform,m.retention FROM artifacts a "
                "JOIN artifact_metadata m ON m.artifact_id=a.artifact_id "
                "WHERE typeof(a.artifact_id)!='text' OR NOT EXISTS (SELECT 1 FROM domain_events e "
                "WHERE e.stream_id='artifact:'||a.artifact_id AND e.event_type='artifact.snapshot')").fetchall()
            legacy_ids = any(not isinstance(row["artifact_id"], str) for row in artifacts)
            if legacy_ids:
                artifacts = connection.execute("SELECT a.*,m.producer,m.parent_ref,m.transform,m.retention FROM artifacts a JOIN artifact_metadata m ON m.artifact_id=a.artifact_id").fetchall()
            for row in artifacts:
                # Preserve legacy malformed/NULL IDs and their Python stream
                # rendering; ordinary TEXT IDs were filtered by SQLite.
                if legacy_ids:
                    present = connection.execute(
                        "SELECT 1 FROM domain_events WHERE stream_id=? AND event_type='artifact.snapshot'",
                        (f"artifact:{row['artifact_id']}",)).fetchone()
                    if present:
                        continue
                self.store._append_event(connection, f"artifact:{row['artifact_id']}", "artifact.snapshot",
                                         "system:migration", {key: row[key] for key in row.keys()})
            grants = connection.execute(
                "SELECT g.* FROM resource_grants g "
                "WHERE typeof(g.grant_id)!='text' OR NOT EXISTS (SELECT 1 FROM domain_events e "
                "WHERE e.stream_id='grant:'||g.grant_id AND e.event_type='resource.grant_snapshot')").fetchall()
            legacy_ids = any(not isinstance(row["grant_id"], str) for row in grants)
            if legacy_ids:
                grants = connection.execute("SELECT * FROM resource_grants").fetchall()
            for row in grants:
                # Preserve legacy malformed/NULL IDs and their Python stream
                # rendering; ordinary TEXT IDs were filtered by SQLite.
                if legacy_ids:
                    present = connection.execute(
                        "SELECT 1 FROM domain_events WHERE stream_id=? AND event_type='resource.grant_snapshot'",
                        (f"grant:{row['grant_id']}",)).fetchone()
                    if present:
                        continue
                self.store._append_event(connection, f"grant:{row['grant_id']}", "resource.grant_snapshot",
                                         "system:migration", {key: row[key] for key in row.keys()})
            leases = connection.execute(
                "SELECT l.* FROM resource_leases l "
                "WHERE typeof(l.lease_id)!='text' OR NOT EXISTS (SELECT 1 FROM domain_events e "
                "WHERE e.stream_id='lease:'||l.lease_id AND e.event_type='resource.lease_snapshot')").fetchall()
            legacy_ids = any(not isinstance(row["lease_id"], str) for row in leases)
            if legacy_ids:
                leases = connection.execute("SELECT * FROM resource_leases").fetchall()
            for row in leases:
                # Preserve legacy malformed/NULL IDs and their Python stream
                # rendering; ordinary TEXT IDs were filtered by SQLite.
                if legacy_ids:
                    present = connection.execute(
                        "SELECT 1 FROM domain_events WHERE stream_id=? AND event_type='resource.lease_snapshot'",
                        (f"lease:{row['lease_id']}",)).fetchone()
                    if present:
                        continue
                self.store._append_event(connection, f"lease:{row['lease_id']}", "resource.lease_snapshot",
                                         "system:migration", {key: row[key] for key in row.keys()})
            connection.commit()

    @staticmethod
    def _control_projection_columns():
        return (
            ("artifact_projection", "artifact_id,owner_scope,version,status,blob_hash,size,media_type,display_name,created_at,producer,parent_ref,transform,retention,source_event_id"),
            ("resource_grant_projection", "grant_id,owner_scope,capability,selector_json,amount_json,priority,status,policy_version,issued_at,source_event_id,policy_json,policy_hash"),
            ("resource_lease_projection", "lease_id,grant_id,owner_scope,status,fencing_token,holder,issued_at,expires_at,source_event_id"),
        )

    def _install_control_projection_revision(self):
        """Fence the complete projection read-set without rescanning it under writer lock."""
        event_types = _CONTROL_TYPES_SQL
        tables = [name for name, _ in self._control_projection_columns()]
        tables += ['domain_events', 'projection_state', 'resource_policy']
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('CREATE TABLE IF NOT EXISTS control_projection_revision '
                '(singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL)')
            connection.execute('INSERT OR IGNORE INTO control_projection_revision VALUES(1,0)')
            from .control_projection_incremental import install_pending_events
            install_pending_events(connection)
            for table in tables:
                for action in ('INSERT', 'UPDATE', 'DELETE'):
                    aliases = ('NEW',) if action == 'INSERT' else ('OLD',) if action == 'DELETE' else ('OLD', 'NEW')
                    condition = ''
                    if table == 'domain_events':
                        condition = ' WHEN ' + ' OR '.join(alias + '.event_type IN ' + event_types for alias in aliases)
                    elif table == 'projection_state':
                        condition = ' WHEN ' + ' OR '.join(alias + ".projection_id IN ('artifact','resource')" for alias in aliases)
                    connection.execute('CREATE TRIGGER IF NOT EXISTS control_projection_revision_' + table + '_' + action.lower()
                        + ' AFTER ' + action + ' ON ' + table + condition + ' BEGIN '
                        + 'UPDATE control_projection_revision SET revision=revision+1 WHERE singleton=1; END')
            connection.commit()

    @staticmethod
    def _control_projection_revision(connection):
        return connection.execute('SELECT revision FROM control_projection_revision WHERE singleton=1').fetchone()[0]

    def _control_projection_snapshot(self, connection):
        rows = {row["event_id"]: row for row in connection.execute(
            "SELECT * FROM domain_events WHERE event_type IN " + _CONTROL_TYPES_SQL).fetchall()}
        projections = {table: {row[0]: tuple(row) for row in connection.execute(
            f"SELECT {columns} FROM {table}").fetchall()}
            for table, columns in self._control_projection_columns()}
        states = tuple(tuple(row) for row in connection.execute(
            "SELECT * FROM projection_state WHERE projection_id IN ('artifact','resource') "
            "ORDER BY projection_id").fetchall())
        policy = connection.execute("SELECT * FROM resource_policy WHERE deployment_id=?",
                                    (self.store.deployment_id,)).fetchone()
        return {"sources": rows, "projections": projections, "states": states, "policy": policy}

    def _control_projection_plan(self, snapshot):
        rows = sorted(snapshot["sources"].values(),
                      key=lambda row: (row["occurred_at"], row["event_id"]))
        artifacts: dict[str, dict[str, Any]] = {}
        grants: dict[str, dict[str, Any]] = {}
        leases: dict[str, dict[str, Any]] = {}
        for row in rows:
            payload = json.loads(row["payload_json"])
            event_type = row["event_type"]
            if event_type in {"artifact.snapshot", "artifact.committed"} and payload.get("artifact_id"):
                artifacts[payload["artifact_id"]] = {**payload, "source_event_id": row["event_id"]}
            elif event_type == "artifact.deleted" and payload.get("artifact_id") in artifacts:
                artifacts[payload["artifact_id"]].update(
                    {"status": "DELETED", "version": payload.get("version", 2),
                     "source_event_id": row["event_id"]})
            elif event_type in {"resource.grant_snapshot", "resource.grant_issued"} and payload.get("grant_id"):
                grants[payload["grant_id"]] = {**payload, "source_event_id": row["event_id"]}
            elif event_type in {"resource.grant_released", "resource.grant_revoked"} and payload.get("grant_id") in grants:
                grants[payload["grant_id"]].update(
                    {"status": "RELEASED" if event_type.endswith("released") else "REVOKED",
                     "source_event_id": row["event_id"]})
            if event_type in {"resource.lease_snapshot", "resource.grant_issued"} and payload.get("lease_id"):
                leases[payload["lease_id"]] = {**payload, "source_event_id": row["event_id"]}
            elif event_type in {"resource.lease_released", "resource.lease_revoked"} and payload.get("lease_id") in leases:
                leases[payload["lease_id"]].update(
                    {"status": "RELEASED" if event_type.endswith("released") else "REVOKED",
                     "fencing_token": payload["fencing_token"], "source_event_id": row["event_id"]})
        artifact_rows = []
        grant_rows = []
        lease_rows = []
        for item in artifacts.values():
            artifact_rows.append((
                item["artifact_id"], item["owner_scope"], item["version"], item["status"], item["blob_hash"],
                item["size"], item["media_type"], item["display_name"], item["created_at"], item["producer"],
                item.get("parent_ref"), item.get("transform"), item.get("retention", "scope_policy"),
                item["source_event_id"]))
        for item in grants.values():
            policy_json = item.get("policy_json")
            if not policy_json:
                policy_json = json.dumps(json.loads(snapshot["policy"]["data_json"]), sort_keys=True, separators=(",", ":"))
            policy_hash = item.get("policy_hash") or hashlib.sha256(policy_json.encode()).hexdigest()
            grant_rows.append((
                item["grant_id"], item["owner_scope"], item["capability"], item["selector_json"],
                item["amount_json"], item["priority"], item["status"], item["policy_version"],
                item["issued_at"], item["source_event_id"], policy_json, policy_hash))
        for item in leases.values():
            lease_rows.append((
                item["lease_id"], item["grant_id"], item["owner_scope"], item["status"],
                item["fencing_token"], item["holder"], item["issued_at"], item["expires_at"],
                item["source_event_id"]))
        changes = []
        for (table, columns), expected in zip(self._control_projection_columns(),
                                              (artifact_rows, grant_rows, lease_rows)):
            current = snapshot["projections"][table]
            expected_ids = {row[0] for row in expected}
            deleted = tuple((identity,) for identity in current.keys() - expected_ids)
            changed = tuple(row for row in expected if current.get(row[0]) != row)
            changes.append((table, columns, deleted, changed))
        return {"changes": changes, "_expected_rows": dict(zip(
            (table for table, _ in self._control_projection_columns()),
            (artifact_rows, grant_rows, lease_rows))), "states": (
            ("artifact", len(artifacts), list(artifacts.values())[-1]["source_event_id"] if artifacts else None),
            ("resource", len(grants) + len(leases), rows[-1]["event_id"] if rows else None)),
            "result": {"artifact_count": len(artifacts), "resource_count": len(grants) + len(leases)}}

    @staticmethod
    def _commit_control_projection_plan(connection, plan):
        for table, columns, deleted, changed in plan["changes"]:
            names = columns.split(",")
            connection.executemany(f"DELETE FROM {table} WHERE {names[0]}=?", deleted)
            updates = ",".join(f"{name}=excluded.{name}" for name in names[1:])
            connection.executemany(
                f"INSERT INTO {table} ({columns}) VALUES ({','.join('?' for _ in names)}) "
                f"ON CONFLICT({names[0]}) DO UPDATE SET {updates}", changed)
        for projection_id, count, watermark in plan["states"]:
            material = json.dumps([projection_id, count, watermark], separators=(",", ":"))
            connection.execute(
                "INSERT INTO projection_state VALUES(?,?,?,?,?,?) ON CONFLICT(projection_id) DO UPDATE SET "
                "source_count=excluded.source_count,public_count=excluded.public_count,cursor_hash=excluded.cursor_hash,"
                "watermark=excluded.watermark,rebuilt_at=excluded.rebuilt_at",
                (projection_id, count, count, hashlib.sha256(material.encode()).hexdigest(), watermark, utc_now()))

    def rebuild_control_projections(self) -> dict[str, Any]:
        # Concurrent image/artifact callers otherwise build the same large
        # replay repeatedly and invalidate each other's projection timestamps.
        # Wait outside the Store writer. A caller already owning that writer
        # must bypass this gate to avoid reversing the two-lock order.
        if getattr(self.store._write_lock, '_is_owned', lambda: False)():
            return self._rebuild_control_projections()
        with self._projection_rebuild_lock:
            return self._rebuild_control_projections()

    def _rebuild_control_projections(self) -> dict[str, Any]:
        from .control_projection_incremental import ControlProjectionCache

        # The normal owner serializes its disposable cache, outside the Store
        # writer. A writer-owned caller retains full replay to avoid lock inversion.
        owns_lock = getattr(self.store._write_lock, "_is_owned", lambda: False)()
        if not owns_lock:
            for _ in range(2):
                cache = getattr(self, "_projection_cache", None)
                with self.store.connect() as connection:
                    connection.execute("BEGIN")
                    revision = self._control_projection_revision(connection)
                    rows = cache.appended_rows(connection, revision) if cache is not None else None
                    if rows == ([], {}):
                        connection.rollback()
                        return cache.result()
                    snapshot = self._control_projection_snapshot(connection) if rows is None else None
                    connection.rollback()
                staged = cache.stage(self, rows) if rows is not None else None
                if staged is None:
                    if snapshot is None:
                        # An unsupported legacy key uses the original full replay.
                        # Start a new snapshot so its revision covers that read set.
                        with self.store.connect() as connection:
                            connection.execute("BEGIN")
                            revision = self._control_projection_revision(connection)
                            snapshot = self._control_projection_snapshot(connection)
                            connection.rollback()
                    plan = self._control_projection_plan(snapshot)
                    next_cache = ControlProjectionCache.from_snapshot(snapshot, plan)
                    delta = None
                else:
                    plan, delta = staged
                    next_cache = cache
                with self.store._write_lock, self.store.connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    if self._control_projection_revision(connection) != revision:
                        connection.rollback()
                        continue
                    self._commit_control_projection_plan(connection, plan)
                    connection.execute("DELETE FROM control_projection_pending")
                    connection.execute("DELETE FROM control_projection_pending_artifacts")
                    committed_revision = self._control_projection_revision(connection)
                    connection.commit()
                if next_cache is not None:
                    if delta is not None:
                        next_cache.accept(delta, committed_revision)
                    else:
                        next_cache.revision = committed_revision
                self._projection_cache = next_cache
                return plan["result"]
        # After bounded conflicts, replay the now-stable affected targets under
        # the writer. Unaccounted mutations still require authoritative full
        # replay. A reentrant writer caller must not touch another owner's cache.
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cache = getattr(self, "_projection_cache", None) if not owns_lock else None
            revision = self._control_projection_revision(connection)
            rows = cache.appended_rows(connection, revision) if cache is not None else None
            if rows == ([], {}):
                connection.rollback()
                return cache.result()
            staged = cache.stage(self, rows) if rows is not None else None
            if staged is None:
                plan = self._control_projection_plan(self._control_projection_snapshot(connection))
            else:
                plan, delta = staged
            self._commit_control_projection_plan(connection, plan)
            connection.execute("DELETE FROM control_projection_pending")
            connection.execute("DELETE FROM control_projection_pending_artifacts")
            committed_revision = self._control_projection_revision(connection)
            connection.commit()
        if staged is not None:
            cache.accept(delta, committed_revision)
        return plan["result"]

    @staticmethod
    def _projection_row_hash(row: sqlite3.Row | dict[str, Any] | None) -> str | None:
        if row is None:
            return None
        document = {key: row[key] for key in row.keys()} if isinstance(row, sqlite3.Row) else dict(row)
        return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def rebuild_projection_target(self, principal: Principal, projection_id: str,
                                  artifact_id: str) -> dict[str, Any]:
        """Replay one artifact stream in stream_seq order into its derived projection row."""
        if projection_id != "artifact" or not artifact_id:
            raise DomainFault(422, "PROJECTION_REPLAY_TARGET_INVALID", "validation",
                              "Only a concrete artifact projection target is supported")
        stream_id = f"artifact:{artifact_id}"
        with self.store._write_lock, self.store.connect() as connection:
            rows = connection.execute(
                "SELECT event_id,stream_id,stream_seq,event_type,payload_json FROM domain_events "
                "WHERE stream_id=? AND event_type IN "
                "('artifact.snapshot','artifact.committed','artifact.deleted') "
                "ORDER BY stream_seq,event_id", (stream_id,)).fetchall()
            if not rows:
                raise DomainFault(404, "PROJECTION_REPLAY_SOURCE_NOT_FOUND", "not_found",
                                  "The authoritative artifact stream was not found")
            replayed: dict[str, Any] | None = None
            previous_seq = 0
            for row in rows:
                stream_seq = int(row["stream_seq"])
                if stream_seq <= previous_seq:
                    raise DomainFault(409, "PROJECTION_REPLAY_SEQUENCE_INVALID", "conflict",
                                      "Authoritative stream_seq is not strictly increasing")
                previous_seq = stream_seq
                payload = json.loads(row["payload_json"])
                if row["event_type"] in {"artifact.snapshot", "artifact.committed"}:
                    replayed = {**payload, "source_event_id": row["event_id"]}
                elif row["event_type"] == "artifact.deleted" and replayed is not None:
                    replayed.update({"status": "DELETED", "version": payload.get("version", 2),
                                     "source_event_id": row["event_id"]})
            if replayed is None or replayed.get("artifact_id") != artifact_id or \
                    replayed.get("owner_scope") != principal.owner_scope:
                raise DomainFault(403, "PROJECTION_REPLAY_SCOPE_MISMATCH", "authorization",
                                  "The target stream is not owned by the current scope")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM artifact_projection WHERE artifact_id=?", (artifact_id,))
            connection.execute("INSERT INTO artifact_projection VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                replayed["artifact_id"], replayed["owner_scope"], replayed["version"], replayed["status"],
                replayed["blob_hash"], replayed["size"], replayed["media_type"], replayed["display_name"],
                replayed["created_at"], replayed["producer"], replayed.get("parent_ref"),
                replayed.get("transform"), replayed.get("retention", "scope_policy"),
                replayed["source_event_id"]))
            all_events = connection.execute(
                "SELECT event_id,stream_id,stream_seq,event_type,payload_json FROM domain_events "
                "WHERE event_type IN ('artifact.snapshot','artifact.committed','artifact.deleted') "
                "ORDER BY stream_id,stream_seq,event_id").fetchall()
            source_count = len({row["stream_id"] for row in all_events})
            public_count = int(connection.execute("SELECT COUNT(*) FROM artifact_projection").fetchone()[0])
            watermark = all_events[-1]["event_id"] if all_events else None
            cursor_material = [{key: row[key] for key in row.keys()} for row in all_events]
            cursor_hash = hashlib.sha256(json.dumps(
                cursor_material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            target_cursor_material = [{key: row[key] for key in row.keys()} for row in rows]
            target_cursor_hash = hashlib.sha256(json.dumps(
                target_cursor_material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            target_watermark = rows[-1]["event_id"]
            target_watermark_seq = int(rows[-1]["stream_seq"])
            connection.execute(
                "INSERT INTO projection_state VALUES(?,?,?,?,?,?) ON CONFLICT(projection_id) DO UPDATE SET "
                "source_count=excluded.source_count,public_count=excluded.public_count," 
                "cursor_hash=excluded.cursor_hash,watermark=excluded.watermark,rebuilt_at=excluded.rebuilt_at",
                (projection_id, source_count, public_count, cursor_hash, watermark, utc_now()))
            projection_row = connection.execute(
                "SELECT * FROM artifact_projection WHERE artifact_id=?", (artifact_id,)).fetchone()
            target_row_hash = self._projection_row_hash(projection_row)
            connection.execute(
                "INSERT INTO projection_target_state VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(projection_id,target_stream_id) DO UPDATE SET "
                "source_count=excluded.source_count,cursor_hash=excluded.cursor_hash,"
                "watermark_event_id=excluded.watermark_event_id,"
                "watermark_stream_seq=excluded.watermark_stream_seq,"
                "public_row_hash=excluded.public_row_hash,rebuilt_at=excluded.rebuilt_at",
                (projection_id, stream_id, len(rows), target_cursor_hash, target_watermark,
                 target_watermark_seq, target_row_hash, utc_now()))
            connection.commit()
        return {"projection_id": projection_id, "artifact_id": artifact_id, "stream_id": stream_id,
                "replayed_event_ids": [row["event_id"] for row in rows],
                "replayed_stream_seqs": [int(row["stream_seq"]) for row in rows],
                "source_count": source_count, "public_count": public_count,
                "cursor_hash": cursor_hash, "watermark": watermark,
                "row_sha256": target_row_hash, "target_cursor_hash": target_cursor_hash,
                "target_watermark": target_watermark,
                "target_watermark_stream_seq": target_watermark_seq,
                "command_truth_modified": False, "event_log_modified": False}

    def reclaim_expired_leases(self) -> dict[str, Any]:
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            reclaimed = self._revoke_expired_leases(connection, utc_now())
            connection.commit()
        if reclaimed:
            self.rebuild_control_projections()
        reconciled = self._reconcile_authoritative_leases()
        return {"reclaimed": len(reclaimed), "items": reclaimed,
                "reconciled": len(reconciled), "reconciled_items": reconciled}

    def _revoke_expired_leases(self, connection: sqlite3.Connection, now: str) -> list[dict[str, Any]]:
        """Fence expired authoritative leases and append their durable events atomically."""
        reclaimed: list[dict[str, Any]] = []
        rows = connection.execute(
            "SELECT lease_id,fencing_token FROM resource_leases "
            "WHERE status='ACTIVE' AND expires_at<=? ORDER BY lease_id", (now,)).fetchall()
        for row in rows:
            old_token = int(row["fencing_token"])
            new_token = old_token + 1
            changed = connection.execute(
                "UPDATE resource_leases SET status='REVOKED',fencing_token=? "
                "WHERE lease_id=? AND status='ACTIVE' AND fencing_token=? AND expires_at<=?",
                (new_token, row["lease_id"], old_token, now)).rowcount
            if changed != 1:
                continue
            self.store._append_event(
                connection, f"lease:{row['lease_id']}", "resource.lease_revoked", "system:recovery",
                {"lease_id": row["lease_id"], "previous_fencing_token": old_token,
                  "fencing_token": new_token, "reason": "expired"})
            grant = connection.execute(
                "SELECT grant_id FROM resource_leases WHERE lease_id=?", (row["lease_id"],)).fetchone()
            if grant:
                connection.execute(
                    "UPDATE resource_grants SET status='REVOKED' WHERE grant_id=? AND status='ACTIVE'",
                    (grant["grant_id"],))
                self.store._append_event(
                    connection, f"grant:{grant['grant_id']}", "resource.grant_revoked", "system:recovery",
                    {"grant_id": grant["grant_id"], "status": "REVOKED",
                     "lease_id": row["lease_id"], "reason": "expired"})
            reclaimed.append({"lease_id": row["lease_id"], "previous_fencing_token": old_token,
                              "fencing_token": new_token})
        return reclaimed

    def _reconcile_authoritative_leases(self) -> list[dict[str, Any]]:
        """Make a durable repair event when an earlier crash left a stale Lease projection."""
        repaired: list[dict[str, Any]] = []
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT l.*,p.status AS projection_status,p.fencing_token AS projection_fencing_token "
                "FROM resource_leases l LEFT JOIN resource_lease_projection p ON p.lease_id=l.lease_id "
                "WHERE p.lease_id IS NULL OR p.status<>l.status OR p.fencing_token<>l.fencing_token "
                "ORDER BY l.lease_id").fetchall()
            for row in rows:
                payload = {"lease_id": row["lease_id"], "fencing_token": row["fencing_token"],
                           "reason": "authoritative_reconciliation"}
                projection_token = row["projection_fencing_token"]
                if projection_token is not None:
                    payload["previous_fencing_token"] = projection_token
                if row["projection_status"] is None or row["status"] == "ACTIVE":
                    event_type = "resource.lease_snapshot"
                    payload = {key: row[key] for key in
                               ("lease_id", "grant_id", "owner_scope", "status", "fencing_token",
                                "holder", "issued_at", "expires_at")}
                    payload["reason"] = "authoritative_reconciliation"
                elif row["status"] == "REVOKED":
                    event_type = "resource.lease_revoked"
                elif row["status"] == "RELEASED":
                    event_type = "resource.lease_released"
                else:
                    connection.rollback()
                    raise RuntimeError(f"Unsupported authoritative Lease status: {row['status']}")
                event_id = self.store._append_event(
                    connection, f"lease:{row['lease_id']}", event_type, "system:recovery", payload)
                repaired.append({"lease_id": row["lease_id"], "status": row["status"],
                                 "fencing_token": row["fencing_token"], "event_id": event_id})
            connection.commit()
        if repaired:
            self.rebuild_control_projections()
        return repaired

    @staticmethod
    def _versioned(row: sqlite3.Row, id_field: str) -> dict[str, Any]:
        excluded = {id_field, "version", "status", "data_json", "configuration_json",
                    "created_at", "updated_at", "owner_scope", "last_observation_json"}
        data = json.loads(row["data_json"]) if "data_json" in row.keys() else {
            key: row[key] for key in row.keys() if key not in excluded
        }
        if "configuration_json" in row.keys():
            data["configuration"] = json.loads(row["configuration_json"])
            data["kind"] = row["kind"]
            data["address"] = row["address"]
            data["launch_mode"] = row["launch_mode"]
            if "limit_enforced" in row.keys():
                data["limit_enforced"] = bool(row["limit_enforced"])
            if row["last_observation_json"]:
                data["last_observation"] = json.loads(row["last_observation_json"])
        return {"id": row[id_field], "version": row["version"], "status": row["status"], "data": data}

    @staticmethod
    def _reject_inline_secrets(value: Any, path: str = "configuration") -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                normalized = str(key).lower().replace("-", "_")
                sensitive = any(token in normalized for token in ("password", "token", "api_key", "private_key", "secret"))
                reference = normalized.endswith(("_ref", "_purpose")) or normalized in {"secret_ref", "secret_purpose"}
                numeric_output_limit = (path == 'configuration' and normalized == 'max_output_tokens'
                                        and type(item) is int and 1 <= item <= 2**63 - 1)
                if sensitive and not reference and not numeric_output_limit and item is not None and item != "":
                    raise DomainFault(422, "INLINE_SECRET_DENIED", "validation",
                                      f"Sensitive value at {path}.{key} must use SecretRef")
                ControlServices._reject_inline_secrets(item, f"{path}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                ControlServices._reject_inline_secrets(item, f"{path}[{index}]")

    @staticmethod
    def _validate_endpoint_configuration(kind: str, configuration: dict[str, Any]) -> None:
        """Validate provider settings that affect bounded network execution."""
        if kind.lower() == 'model':
            for key in ('response_body_max_bytes', 'max_output_tokens'):
                if key in configuration and (type(configuration[key]) is not int or
                                              not 1 <= configuration[key] <= 2**63 - 1):
                    raise DomainFault(422, 'MODEL_ENDPOINT_LIMIT_INVALID', 'validation',
                                      key + ' must be a positive integer', details={'field': key})
            return
        if kind.lower() != "qq":
            return
        users=configuration.get('allowed_private_users')
        archive=configuration.get('private_archive_id')
        if users is not None and (type(users) is not list or any(type(value) not in {str,int}
                or not str(value).isdigit() or int(str(value)) <= 0 for value in users)):
            raise DomainFault(422,'QQ_PRIVATE_USERS_INVALID','validation','允许私聊的 QQ 号必须是正整数列表')
        if archive is not None and (not isinstance(archive,str) or not archive):
            raise DomainFault(422,'QQ_PRIVATE_ARCHIVE_INVALID','validation','请选择有效的私聊 Archive，或清空绑定')
        if archive and not users:
            raise DomainFault(422,'QQ_PRIVATE_USERS_REQUIRED','validation','授权私聊任务时，至少填写一个允许私聊的 QQ 号')
        value = configuration.get('voice_request_timeout_seconds')
        if 'voice_request_timeout_seconds' in configuration and (type(value) not in {int, float} or not 1 <= value <= 120):
            raise DomainFault(422, "QQ_VOICE_TIMEOUT_INVALID", "validation",
                              "voice_request_timeout_seconds must be between 1 and 120 seconds")

    def create_endpoint(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        kind, address, mode = body.get("kind"), body.get("address"), body.get("launch_mode")
        from .specialist_only_profile import require_endpoint
        require_endpoint(str(kind or ""), str(mode or ""))
        if not all(isinstance(value, str) and value for value in (kind, mode)) or mode not in {"external", "managed", "disabled"}:
            raise DomainFault(422, "ENDPOINT_INVALID", "validation", "kind and a valid launch_mode are required")
        if mode != "disabled" and not isinstance(address, str):
            raise DomainFault(422, "ENDPOINT_ADDRESS_REQUIRED", "validation", "Enabled endpoint requires address")
        configuration = body.get("configuration") or {}
        if not isinstance(configuration, dict):
            raise DomainFault(422, "ENDPOINT_CONFIGURATION_INVALID", "validation", "Endpoint configuration must be an object")
        self._reject_inline_secrets(configuration)
        self._validate_endpoint_configuration(kind, configuration)
        self._check_qq_observation_configuration(kind, configuration)
        endpoint_id, now = new_id("endpoint"), utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if kind.lower()=='qq':
                from .qq_private_binding import validate_configuration
                validate_configuration(connection,principal.owner_scope,configuration)
            policy_row = connection.execute(
                "SELECT version,data_json FROM resource_policy WHERE deployment_id=?",
                (self.store.deployment_id,),
            ).fetchone()
            policy = json.loads(policy_row["data_json"]) if policy_row else {}
            numeric_ceilings = (
                "max_ram_mb", "max_cpu_cores", "max_processes", "max_concurrency",
                "max_duration_seconds", "max_disk_mb",
            )
            limit_enforced = bool(
                policy_row
                and all(isinstance(policy.get(key), int) and policy[key] >= 0 for key in numeric_ceilings)
                and isinstance(policy.get("allow_gpu"), bool)
            )
            connection.execute(
                "INSERT INTO endpoints(endpoint_id,kind,owner_scope,version,status,address,launch_mode,"
                "configuration_json,last_observation_json,created_at,updated_at,limit_enforced) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (endpoint_id, kind, principal.owner_scope, 0, "DRAFT", address or "", mode,
                 json.dumps(configuration), None, now, now, int(limit_enforced)),
            )
            self.store._append_event(connection, f"endpoint:{endpoint_id}", "external.endpoint_created",
                                     principal.principal_id,
                                     {"kind": kind, "launch_mode": mode,
                                      "limit_enforced": limit_enforced,
                                      "resource_policy_version": int(policy_row["version"]) if policy_row else None})
            connection.commit()
        return self.get_endpoint(principal, endpoint_id)

    def get_endpoint(self, principal: Principal, endpoint_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM endpoints WHERE endpoint_id=? AND owner_scope=?",
                                     (endpoint_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "ENDPOINT_NOT_FOUND", "not_found", "Endpoint was not found")
        view = self._versioned(row, "endpoint_id")
        with self.store.connect() as connection:
            binding = connection.execute("SELECT status,activation,revision,endpoint_version FROM composition_bindings WHERE endpoint_id=? ORDER BY revision DESC LIMIT 1",
                                         (endpoint_id,)).fetchone()
        if binding:
            view["data"]["activation"] = dict(binding)
        return view

    def list_endpoints(self, principal: Principal) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            rows = connection.execute("SELECT * FROM endpoints WHERE owner_scope=? ORDER BY created_at",
                                     (principal.owner_scope,)).fetchall()
        return [self._versioned(row, "endpoint_id") for row in rows]

    def published_endpoint(self, kind: str, *, endpoint_id: str | None = None) -> dict[str, Any] | None:
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM endpoints WHERE kind=? AND status='PUBLISHED' "
                "AND (? IS NULL OR endpoint_id=?) ORDER BY updated_at DESC",
                (kind, endpoint_id, endpoint_id)).fetchall()
            for row in rows:
                if kind == "embedding" and row["launch_mode"] == "managed":
                    process = connection.execute("SELECT status,pid,supervisor_pid,started_at,ownership_json FROM managed_endpoint_processes "
                        "WHERE endpoint_id=?", (row["endpoint_id"],)).fetchone()
                    try:
                        ownership = json.loads(process["ownership_json"] or "{}") if process else {}
                    except (ValueError, TypeError):
                        ownership = {}
                    if (process is None or process["status"] != "ACTIVE" or type(ownership) is not dict
                            or ownership.get("endpoint_version") != row["version"]
                            or ownership.get("verified") is not True):
                        return None
                result = self._versioned(row, "endpoint_id")
                if kind == "embedding" and row["launch_mode"] == "managed":
                    result["_managed_process_identity"] = dict(process)
                return result
        return None

    def enqueue_managed_endpoint(self, principal: Principal, endpoint_id: str,
                                 action: str, expected_version: int) -> dict[str, Any]:
        if action not in {"enable", "disable"}:
            raise DomainFault(422, "MANAGED_ACTION_INVALID", "validation", "Managed Endpoint action is invalid")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            endpoint = connection.execute(
                "SELECT * FROM endpoints WHERE endpoint_id=? AND owner_scope=?",
                (endpoint_id, principal.owner_scope)).fetchone()
            if not endpoint:
                connection.rollback()
                raise DomainFault(404, "ENDPOINT_NOT_FOUND", "not_found", "Endpoint was not found")
            if endpoint["version"] != expected_version:
                connection.rollback()
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale")
            if endpoint["launch_mode"] != "managed" or endpoint["status"] != "PUBLISHED":
                connection.rollback()
                raise DomainFault(409, "MANAGED_ENDPOINT_NOT_PUBLISHED", "conflict",
                                  "Only a published managed Endpoint can be started or stopped")
            handle_id, now = new_id("operation"), utc_now()
            connection.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)", (
                handle_id, principal.owner_scope, f"endpoint.{action}", "accepted",
                f"/api/operations/{handle_id}", None, None, None, now, now))
            self.store._append_public_event(connection, handle_id, "accepted",
                                            {"action": action}, principal.principal_id)
            connection.execute("INSERT INTO managed_endpoint_commands VALUES(?,?,?,?,?,?,?,?,?)", (
                handle_id, endpoint_id, principal.owner_scope, action, expected_version,
                "accepted", None, now, now))
            connection.commit()
        return self.store.operation(principal, handle_id)

    def mutate_endpoint(self, principal: Principal, endpoint_id: str, body: dict[str, Any], action: str) -> dict[str, Any]:
        expected = body.get("expected_version")
        if not isinstance(expected, int) or expected < 0:
            raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
        transitions = {"validate": ({"DRAFT", "VALIDATED"}, "VALIDATED"),
                       "publish": ({"VALIDATED"}, "PUBLISHED")}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM endpoints WHERE endpoint_id=? AND owner_scope=?",
                                     (endpoint_id, principal.owner_scope)).fetchone()
            if not row:
                connection.rollback()
                raise DomainFault(404, "ENDPOINT_NOT_FOUND", "not_found", "Endpoint was not found")
            from .specialist_only_profile import require_endpoint
            require_endpoint(str(row["kind"]), str(row["launch_mode"]))
            if row["version"] != expected:
                self.store._append_event(
                    connection, f"endpoint:{endpoint_id}", "config.endpoint_stale_write_rejected",
                    principal.principal_id,
                    {"endpoint_id": endpoint_id, "action": action,
                     "expected_version": expected, "current_version": row["version"]},
                    correlation_id=(body.get("request_id") if isinstance(body.get("request_id"), str)
                                    and body.get("request_id") else None),
                )
                connection.commit()
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale",
                                  details={"current_version": row["version"]})
            status = row["status"]
            address, mode = row["address"], row["launch_mode"]
            configuration = json.loads(row["configuration_json"])
            if action == "update":
                patch = body.get("patch") or body.get("payload") or {}
                if not isinstance(patch, dict):
                    connection.rollback()
                    raise DomainFault(422, "PATCH_INVALID", "validation", "patch must be an object")
                address = patch.get("address", address)
                mode = patch.get("launch_mode", mode)
                configuration_patch = patch.get("configuration") or {}
                if not isinstance(configuration_patch, dict):
                    connection.rollback()
                    raise DomainFault(422, "ENDPOINT_CONFIGURATION_INVALID", "validation",
                                      "Endpoint configuration must be an object")
                configuration.update(configuration_patch)
                self._reject_inline_secrets(configuration)
                self._validate_endpoint_configuration(str(row["kind"]), configuration)
                if mode not in {"external", "managed", "disabled"}:
                    connection.rollback()
                    raise DomainFault(422, "LAUNCH_MODE_INVALID", "validation", "launch_mode is invalid")
                status = "DRAFT"
            else:
                sources, target = transitions[action]
                if status not in sources:
                    connection.rollback()
                    raise DomainFault(409, "STATE_CONFLICT", "conflict", f"Cannot {action} from {status}")
                if action == "validate" and mode != "disabled" and not address:
                    connection.rollback()
                    raise DomainFault(422, "ENDPOINT_ADDRESS_REQUIRED", "validation", "Endpoint address is required")
                if action == "publish" and mode == "managed":
                    policy_row = connection.execute(
                        "SELECT data_json FROM resource_policy WHERE deployment_id=?",
                        (self.store.deployment_id,)).fetchone()
                    effective_policy = json.loads(policy_row["data_json"]) if policy_row else {}
                    if (row["kind"].lower() == "gpu" or configuration.get("requires_gpu")) and not effective_policy.get("allow_gpu"):
                        connection.rollback()
                        raise DomainFault(403, "GPU_DISABLED", "resource",
                                          "Managed GPU Endpoint is denied by the deployment ceiling")
                    approval_id, executable_ref = configuration.get("managed_approval_id"), configuration.get("executable_ref")
                    approval = connection.execute("SELECT * FROM approvals WHERE approval_id=? AND status='ACTIVE'",
                                                  (approval_id,)).fetchone() if approval_id else None
                    approval_data = json.loads(approval["data_json"]) if approval else {}
                    try:
                        normalized_executable = str(Path(str(executable_ref)).resolve(strict=True))
                    except (OSError, ValueError):
                        normalized_executable = ""
                    if (not approval or not isinstance(executable_ref, str) or not executable_ref
                            or approval_data.get("subject_ref") != normalized_executable
                            or approval_data.get("capability") not in {"process.run", "process.spawn", "endpoint.manage"}):
                        connection.rollback()
                        raise DomainFault(403, "MANAGED_ENDPOINT_APPROVAL_REQUIRED", "authorization",
                                          "Managed Endpoint publish requires an active executable approval")
                    configuration["executable_ref"] = normalized_executable
                status = target
            self._check_qq_observation_configuration(row['kind'], configuration)
            if row['kind'].lower()=='qq':
                self._validate_endpoint_configuration('qq',configuration)
                from .qq_private_binding import validate_configuration
                validate_configuration(connection,principal.owner_scope,configuration)
            connection.execute("UPDATE endpoints SET version=version+1,status=?,address=?,launch_mode=?,configuration_json=?,updated_at=? WHERE endpoint_id=?",
                               (status, address, mode, json.dumps(configuration), utc_now(), endpoint_id))
            event_action = "published" if action == "publish" else f"{action}d"
            self.store._append_event(connection, f"endpoint:{endpoint_id}", f"external.endpoint_{event_action}",
                                     principal.principal_id, {"status": status})
            if action == "publish":
                current_revision = int(connection.execute("SELECT value FROM metadata WHERE key='composition_revision'").fetchone()[0])
                revision = current_revision + 1
                adapters = {"qq": "QQAdapterHost", "ocr": "OCRFacade", "tts": "TTSAdapter",
                            "compiler": "CompilerAdapter", "model": "ModelAdapter"}
                adapter = adapters.get(row["kind"], "ExternalCapabilityAdapter")
                activation = "supervisor_restart" if mode == "managed" else "live_recompose"
                binding_status = "RESTART_REQUIRED" if mode == "managed" else "ACTIVE"
                manifest = {"binding_id": f"endpoint:{row['kind']}", "endpoint_id": endpoint_id,
                            "endpoint_version": expected + 1, "kind": row["kind"], "adapter": adapter,
                            "executor": adapter, "launch_mode": mode, "activation": activation,
                            "secret_purposes": sorted(str(value) for key, value in configuration.items()
                                                      if key.endswith("secret_purpose") and isinstance(value, str))}
                connection.execute("INSERT INTO composition_bindings VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(binding_id) DO UPDATE SET endpoint_id=excluded.endpoint_id,endpoint_version=excluded.endpoint_version,adapter=excluded.adapter,status=excluded.status,activation=excluded.activation,revision=excluded.revision,manifest_json=excluded.manifest_json,updated_at=excluded.updated_at",
                                   (manifest["binding_id"], row["kind"], endpoint_id, expected + 1, adapter,
                                    binding_status, activation, revision, json.dumps(manifest), utc_now()))
                connection.execute("UPDATE metadata SET value=? WHERE key='composition_revision'", (str(revision),))
                self.store._append_event(connection, f"composition:{self.store.deployment_id}", "config.composition_rebuilt",
                                         principal.principal_id, {"revision": revision, "binding_id": manifest["binding_id"],
                                                                  "endpoint_id": endpoint_id, "endpoint_version": expected + 1,
                                                                  "activation": activation, "status": binding_status})
            connection.commit()
        return self.get_endpoint(principal, endpoint_id)

    def composition_manifest(self) -> dict[str, Any]:
        with self.store.connect() as connection:
            revision = int(connection.execute("SELECT value FROM metadata WHERE key='composition_revision'").fetchone()[0])
            rows = connection.execute("SELECT * FROM composition_bindings ORDER BY binding_id").fetchall()
        return {"revision": revision, "deployment_id": self.store.deployment_id,
                "bindings": [{**json.loads(row["manifest_json"]), "endpoint_id": row["endpoint_id"],
                              "endpoint_version": row["endpoint_version"], "adapter": row["adapter"],
                              "activation": row["activation"], "status": row["status"],
                              "revision": row["revision"]} for row in rows],
                "restart_required": any(row["status"] == "RESTART_REQUIRED" for row in rows)}

    def optional_capability_status(self) -> list[dict[str, Any]]:
        result = []
        with self.store.connect() as connection:
            for kind in ("qq", "ocr", "tts", "compiler"):
                from .specialist_only_profile import forbidden_tool
                if forbidden_tool({'tts': 'speech.tts', 'ocr': 'media.ocr'}.get(kind, '')):
                    result.append({'id': kind, 'status': 'disabled', 'critical': False,
                                   'reason': 'tool_not_mounted'})
                    continue
                endpoint = connection.execute(
                    "SELECT * FROM endpoints WHERE kind=? AND status='PUBLISHED' AND launch_mode!='disabled' ORDER BY updated_at DESC LIMIT 1",
                    (kind,)).fetchone()
                binding = connection.execute("SELECT * FROM composition_bindings WHERE endpoint_kind=?",
                                             (kind,)).fetchone()
                if not endpoint:
                    result.append({"id": kind, "status": "disabled", "critical": False,
                                   "reason": "no_published_endpoint"})
                    continue
                observation = json.loads(endpoint["last_observation_json"]) if endpoint["last_observation_json"] else None
                if binding and binding["status"] == "RESTART_REQUIRED":
                    status, reason = "degraded", "supervisor_restart_required"
                elif observation and observation.get("reachable"):
                    status, reason = "ready", None
                else:
                    status, reason = "degraded", "functional_probe_required"
                result.append({"id": kind, "status": status, "critical": False,
                               "provider": json.loads(endpoint['configuration_json'] or '{}').get('provider'),
                               "reason": reason, "endpoint_id": endpoint["endpoint_id"],
                               "endpoint_version": endpoint["version"]})
        return result

    def composition_self_check(self) -> dict[str, Any]:
        required = {"gateway": "fastapi-http-sse", "runtime": "unified-runtime",
                    "context": "context-manager-v1", "output": "semantic-output-v1",
                    "event_store": "sqlite-event-store", "continuation": "sqlite-fenced-continuation-v1",
                    "maintenance": "preemptible-dream-scheduler-v1"}
        errors = [f"{key}:placeholder" for key, value in required.items()
                  if not value or value.lower() in {"null", "placeholder", "none"}]
        manifest = self.composition_manifest()
        with self.store.connect() as connection:
            for binding in manifest["bindings"]:
                endpoint = connection.execute("SELECT version,status,launch_mode FROM endpoints WHERE endpoint_id=?",
                                              (binding["endpoint_id"],)).fetchone()
                if not endpoint:
                    errors.append(f"{binding['binding_id']}:endpoint_missing")
                elif (binding["status"] != "UNAVAILABLE" and (
                        endpoint["status"] != "PUBLISHED" or endpoint["version"] != binding["endpoint_version"])):
                    errors.append(f"{binding['binding_id']}:endpoint_version_mismatch")
                if not binding.get("executor") or str(binding["executor"]).lower() in {"null", "placeholder", "none"}:
                    errors.append(f"{binding['binding_id']}:executor_missing")
        return {"valid": not errors, "errors": errors, "revision": manifest["revision"],
                "required_bindings": required, "external_bindings": len(manifest["bindings"])}

    def probe_endpoint(self, principal: Principal, endpoint_id: str, expected_version: int) -> dict[str, Any]:
        endpoint = self.get_endpoint(principal, endpoint_id)
        from .specialist_only_profile import require_endpoint
        require_endpoint(str(endpoint["data"]["kind"]), str(endpoint["data"]["launch_mode"]))
        if endpoint["version"] != expected_version:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale")
        data = endpoint["data"]
        if data["launch_mode"] == "disabled":
            observation = {"reachable": False, "state": "disabled", "observed_at": utc_now()}
        elif data.get("kind") == "embedding":
            from backend.semantic_embedding import LocalModelEmbeddingBridge
            started = time.monotonic()
            bridge = LocalModelEmbeddingBridge(self, endpoint_id=endpoint_id)
            health = bridge.probe()
            endpoint["_managed_process_identity"] = bridge._process_identity
            ready = health.get("state") == "ready" and health.get("semantic") is True
            observation = {"reachable": ready, "state": "online" if ready else "not_ready",
                "provider": "configured_embedding", "readiness": health,
                "capabilities": ["retrieval.embedding"] if ready else [],
                "latency_ms": int((time.monotonic() - started) * 1000), "observed_at": utc_now()}
        elif data.get("kind") == "compiler" and data.get("address") == "loopback://mingw":
            observation = self._probe_loopback_compiler(data)
        elif data.get("kind") == "tts" and select_speech_module(data, data.get('configuration') or {}):
            started = time.monotonic()
            provider = select_speech_module(data, data.get('configuration') or {})
            readiness = provider.readiness(data.get("configuration") or {})
            observation = {"reachable": readiness["ready"],
                           "state": "online" if readiness["ready"] else "offline",
                           "provider": provider.provider_id, "capabilities": ["speech.tts"] if readiness['ready'] else [],
                           "readiness": readiness,
                           "latency_ms": int((time.monotonic() - started) * 1000),
                           "observed_at": utc_now()}
        else:
            started = time.monotonic()
            try:
                request = urllib.request.Request(data["address"], method="GET")
                with urllib.request.urlopen(request, timeout=5) as response:
                    reachable = 200 <= response.status < 500
                    status_code = response.status
                    response_body = response.read(1024 * 1024)
                response_view = None
                if response_body:
                    try:
                        decoded = json.loads(response_body.decode("utf-8"))
                        response_view = {"bot_identity": decoded.get("bot_identity"),
                                         "capabilities": decoded.get("capabilities")}
                    except (ValueError, UnicodeDecodeError, AttributeError):
                        response_view = None
                observation = {"reachable": reachable, "state": "online" if reachable else "offline",
                               "status_code": status_code, "latency_ms": int((time.monotonic() - started) * 1000),
                               "observed_at": utc_now(),
                               "bot_identity": response_view.get("bot_identity") if response_view else None,
                               "capabilities": response_view.get("capabilities") if response_view else None}
            except (OSError, urllib.error.URLError, ValueError) as exc:
                observation = {"reachable": False, "state": "offline", "error": type(exc).__name__,
                               "observed_at": utc_now()}
        return self._record_endpoint_probe(endpoint, observation)

    def _record_endpoint_probe(self, endpoint: dict[str, Any], observation: dict[str, Any]) -> dict[str, Any]:
        """Commit a real probe through the original control owner, with lifecycle fences."""
        endpoint_id, expected_version, data = endpoint["id"], endpoint["version"], endpoint["data"]
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if data.get("kind") == "embedding" and observation.get("reachable") is True:
                process = connection.execute("SELECT status,pid,supervisor_pid,started_at,ownership_json FROM managed_endpoint_processes WHERE endpoint_id=?",
                    (endpoint_id,)).fetchone()
                ownership = json.loads(process["ownership_json"] or "{}") if process else {}
                if (not process or process["status"] != "ACTIVE" or ownership.get("verified") is not True
                        or ownership.get("endpoint_version") != expected_version
                        or dict(process) != endpoint.get("_managed_process_identity")):
                    raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Managed embedding changed during its probe")
                approval = connection.execute("SELECT data_json FROM approvals WHERE approval_id=? AND status='ACTIVE'",
                    (ownership.get("approval_id"),)).fetchone()
                from datetime import datetime, timezone
                try:
                    expires = datetime.fromisoformat(json.loads(approval[0]).get("expires_at", "").replace("Z", "+00:00")) if approval else None
                    authorized = expires is not None and expires > datetime.now(timezone.utc)
                except (ValueError, TypeError):
                    authorized = False
                if not authorized:
                    raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Managed embedding approval changed during its probe")
            changed = connection.execute("UPDATE endpoints SET last_observation_json=?,updated_at=? "
                "WHERE endpoint_id=? AND version=? AND status=?",
                (json.dumps(observation), utc_now(), endpoint_id, expected_version, endpoint["status"])).rowcount
            if changed != 1:
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Endpoint changed during its probe")
            if data.get("kind") == "embedding":
                connection.execute("UPDATE composition_bindings SET status=?,updated_at=? "
                    "WHERE endpoint_id=? AND endpoint_version=?",
                    ("ACTIVE" if observation["reachable"] else "UNAVAILABLE",
                        utc_now(), endpoint_id, expected_version))
        return observation

    @staticmethod
    def _probe_loopback_compiler(data: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        initialized = initialize_loopback_compiler_endpoint(data.get("configuration") or {})
        readiness = initialized["manifest"]["readiness"]
        ready = readiness["ready"] is True
        return {
            "reachable": ready,
            "state": "online" if ready else "offline",
            "provider": "local_mingw",
            "capabilities": initialized["manifest"]["capabilities"],
            "readiness": readiness,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "observed_at": utc_now(),
        }

    def record_endpoint_observation(self, principal: Principal, endpoint_id: str,
                                    operation_id: str, action: str,
                                    observation: dict[str, Any]) -> None:
        """Persist the control-plane fact behind an external Endpoint probe.

        The observation remains separate from managed process ownership: an
        external Endpoint is observed by the control plane, while only the
        Supervisor is allowed to create or terminate a managed child process.
        """
        endpoint = self.get_endpoint(principal, endpoint_id)
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.store._append_event(
                connection, f"endpoint:{endpoint_id}", "config.endpoint_observed",
                principal.principal_id,
                {"endpoint_id": endpoint_id, "launch_mode": endpoint["data"]["launch_mode"],
                 "action": action, "operation_id": operation_id,
                 "state": observation.get("state"),
                 "reachable": observation.get("reachable") is True},
                correlation_id=operation_id,
            )
            connection.commit()

    def put_secret(self, principal: Principal, purpose: str, body: dict[str, Any]) -> dict[str, Any]:
        if body.get("purpose") != purpose or not isinstance(body.get("secret_value"), str) or not body["secret_value"]:
            raise DomainFault(422, "SECRET_WRITE_INVALID", "validation", "purpose and non-empty secret_value are required")
        expected = body.get("expected_version")
        if not isinstance(expected, int) or expected < 0:
            raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM secret_status WHERE purpose=?", (purpose,)).fetchone()
            current = row["version"] if row else 0
            if current != expected:
                connection.rollback()
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale",
                                  details={"current_version": current})
            version, secret_ref = current + 1, f"secret:{purpose}:{current + 1}:{secrets.token_hex(8)}"
            connection.execute("INSERT INTO secret_status VALUES(?,?,?,?,?) ON CONFLICT(purpose) DO UPDATE SET version=excluded.version,secret_hash=excluded.secret_hash,secret_ref=excluded.secret_ref,updated_at=excluded.updated_at",
                               (purpose, version, hashlib.sha256(body["secret_value"].encode()).hexdigest(), secret_ref, utc_now()))
            ciphertext = base64.b64encode(_dpapi(body["secret_value"].encode("utf-8"), True)).decode("ascii")
            connection.execute("INSERT INTO secret_material VALUES(?,?,?) ON CONFLICT(purpose) DO UPDATE SET ciphertext_b64=excluded.ciphertext_b64,updated_at=excluded.updated_at",
                               (purpose, ciphertext, utc_now()))
            request_id = body.get("request_id")
            if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
                connection.rollback()
                raise DomainFault(422, "SECRET_REQUEST_ID_INVALID", "validation",
                                  "request_id must be a non-empty string when supplied")
            self.store._append_event(connection, f"secret:{purpose}", "config.secret_updated",
                                     principal.principal_id, {"purpose": purpose, "version": version,
                                                              "secret_ref": secret_ref},
                                     correlation_id=request_id.strip() if request_id else None)
            connection.commit()
        return {"purpose": purpose, "configured": True, "version": version, "secret_ref": secret_ref}

    def put_secret_ref(self, principal: Principal, purpose: str,
                       body: dict[str, Any]) -> dict[str, Any]:
        """Bind an opaque environment SecretRef without accepting plaintext."""
        secret_ref = body.get("secret_ref")
        match = re.fullmatch(r"env:([A-Za-z_][A-Za-z0-9_]*)", secret_ref or "")
        if match is None:
            raise DomainFault(422, "SECRET_REF_INVALID", "validation",
                              "secret_ref must be an env:VARIABLE reference")
        variable = match.group(1)
        value = os.environ.get(variable)
        if not value:
            raise DomainFault(503, "SECRET_REF_NOT_READY", "dependency",
                              "Referenced secret is not available", retryable=True)
        expected = body.get("expected_version")
        if expected is not None and (not isinstance(expected, int) or expected < 0):
            raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation",
                              "expected_version must be a non-negative integer")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT version FROM secret_status WHERE purpose=?",
                                     (purpose,)).fetchone()
            current = int(row["version"]) if row else 0
            if expected is not None and current != expected:
                connection.rollback()
                raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                  "expected_version is stale", details={"current_version": current})
            version = current + 1
            connection.execute(
                "INSERT INTO secret_status VALUES(?,?,?,?,?) ON CONFLICT(purpose) DO UPDATE SET "
                "version=excluded.version,secret_hash=excluded.secret_hash,"
                "secret_ref=excluded.secret_ref,updated_at=excluded.updated_at",
                (purpose, version, hashlib.sha256(value.encode()).hexdigest(), secret_ref, utc_now()))
            connection.execute("DELETE FROM secret_material WHERE purpose=?", (purpose,))
            self.store._append_event(
                connection, f"secret:{purpose}", "config.secret_ref_updated",
                principal.principal_id,
                {"purpose": purpose, "version": version, "secret_ref": secret_ref},
                correlation_id=str(body.get("request_id") or "") or None)
            connection.commit()
        value = ""
        return {"purpose": purpose, "configured": True, "version": version,
                "secret_ref": secret_ref}

    def secret_status(self, purpose: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT purpose,version,secret_ref FROM secret_status WHERE purpose=?", (purpose,)).fetchone()
        return ({"purpose": purpose, "configured": True, "version": row["version"], "secret_ref": row["secret_ref"]}
                if row else {"purpose": purpose, "configured": False, "version": 0})

    def resolve_secret(self, purpose: str) -> str:
        with self.store.connect() as connection:
            status = connection.execute("SELECT secret_ref,secret_hash FROM secret_status WHERE purpose=?",
                                        (purpose,)).fetchone()
            row = connection.execute("SELECT ciphertext_b64 FROM secret_material WHERE purpose=?",
                                     (purpose,)).fetchone()
        if status and str(status["secret_ref"]).startswith("env:"):
            variable = str(status["secret_ref"])[4:]
            resolved = os.environ.get(variable)
            if not resolved:
                raise DomainFault(503, "SECRET_NOT_CONFIGURED", "dependency",
                                  "Required SecretRef is not available", retryable=True)
            if not secrets.compare_digest(hashlib.sha256(resolved.encode("utf-8")).hexdigest(), status["secret_hash"]):
                raise DomainFault(409, "SECRET_REF_STALE", "configuration",
                                  "Environment secret changed; bind a new SecretRef version before use")
            return resolved
        if not row:
            raise DomainFault(503, "SECRET_NOT_CONFIGURED", "dependency", "Required Secret is not configured")
        plaintext = _dpapi(base64.b64decode(row["ciphertext_b64"]), False)
        try:
            return plaintext.decode("utf-8")
        finally:
            plaintext = b""

    def validate_environment_secret_ref(self, purpose: str, secret_ref: str,
                                        expected_version: int) -> bool:
        """Validate an exact environment binding without exposing material or its hash."""
        match = re.fullmatch(r"env:([A-Za-z_][A-Za-z0-9_]*)", secret_ref or "")
        if match is None or type(expected_version) is not int or expected_version < 1:
            return False
        with self.store.connect() as connection:
            row = connection.execute("SELECT version,secret_ref,secret_hash FROM secret_status WHERE purpose=?",
                                     (purpose,)).fetchone()
            if row is None or row["version"] != expected_version or row["secret_ref"] != secret_ref:
                return False
            value = os.environ.get(match.group(1))
            if not value:
                return False
            try:
                return secrets.compare_digest(hashlib.sha256(value.encode("utf-8")).hexdigest(), row["secret_hash"])
            finally:
                value = None

    def resolve_secret_ref(self, secret_ref: str) -> dict[str, Any]:
        """Safely probe an opaque SecretRef without returning secret material.

        SecretRefs are current-version capabilities. Rotation therefore makes
        an older ref stale even though its purpose remains configured.
        """
        parts = secret_ref.split(":") if isinstance(secret_ref, str) else []
        if len(parts) != 4 or parts[0] != "secret" or not parts[1] or not parts[2].isdigit():
            return {"usable": False, "status": "invalid", "purpose": None, "version": None,
                    "resolved_sha256": None}
        purpose, version = parts[1], int(parts[2])
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT s.version,s.secret_ref,m.ciphertext_b64 FROM secret_status s "
                "LEFT JOIN secret_material m ON m.purpose=s.purpose WHERE s.purpose=?", (purpose,)
            ).fetchone()
        usable = bool(row and row["ciphertext_b64"] and row["version"] == version and
                      secrets.compare_digest(row["secret_ref"], secret_ref))
        resolved_sha256 = None
        if usable:
            resolved = self.resolve_secret(purpose)
            try:
                resolved_sha256 = hashlib.sha256(resolved.encode("utf-8")).hexdigest()
            finally:
                resolved = ""
        return {"usable": usable, "status": "current" if usable else "stale",
                "purpose": purpose, "version": version,
                "current_version": int(row["version"]) if row else None,
                "resolved_sha256": resolved_sha256}

    def create_approval(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        required = {"capability", "subject_ref", "scope", "expires_at", "expected_version"}
        if required - set(body) or body.get("expected_version") != 0:
            raise DomainFault(422, "APPROVAL_INVALID", "validation", "Approval fields and expected_version=0 are required")
        approval_id, now = new_id("approval"), utc_now()
        data = {key: value for key, value in body.items() if key != "expected_version"}
        if body.get("capability") in {"process.run", "process.spawn", "endpoint.manage"}:
            subject = body.get("subject_ref")
            try:
                resolved = Path(str(subject)).resolve(strict=True)
            except (OSError, ValueError):
                raise DomainFault(422, "EXECUTABLE_NOT_FOUND", "validation",
                                  "Executable approval subject must be an existing absolute file") from None
            if not resolved.is_file() or not resolved.is_absolute():
                raise DomainFault(422, "EXECUTABLE_INVALID", "validation", "Executable approval subject is invalid")
            stat = resolved.stat()
            observed_hash = hashlib.sha256(resolved.read_bytes()).hexdigest()
            expected_hash = body.get("artifact_hash")
            if expected_hash is not None and expected_hash != observed_hash:
                raise DomainFault(409, "EXECUTABLE_HASH_MISMATCH", "conflict",
                                  "Submitted executable hash does not match server observation")
            data["subject_ref"] = str(resolved)
            data["artifact_hash"] = observed_hash
            data["file_identity"] = {"size": stat.st_size, "modified_ns": stat.st_mtime_ns,
                                     "file_index": stat.st_ino}
        approval_scope = body["scope"]
        if not isinstance(approval_scope, str) or not (
            approval_scope == principal.owner_scope or approval_scope.startswith(principal.owner_scope + "/")
        ):
            raise DomainFault(403, "APPROVAL_SCOPE_DENIED", "authorization", "Approval scope is outside operator scope")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?)",
                               (approval_id, approval_scope, 0, "ACTIVE", json.dumps(data), now))
            self.store._append_event(connection, f"approval:{approval_id}", "approval.created",
                                     principal.principal_id, {"capability": body["capability"], "scope": body["scope"]})
            connection.commit()
        return self.get_approval(principal, approval_id)

    def get_approval(self, principal: Principal, approval_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT * FROM approvals WHERE approval_id=? AND (owner_scope=? OR owner_scope LIKE ?)",
                (approval_id, principal.owner_scope, principal.owner_scope + "/%" if principal.is_operator else "\x00")).fetchone()
        if not row:
            raise DomainFault(404, "APPROVAL_NOT_FOUND", "not_found", "Approval was not found")
        return self._versioned(row, "approval_id")

    def revoke_approval(self, principal: Principal, approval_id: str,
                        body: dict[str, Any]) -> dict[str, Any]:
        expected, reason = body.get("expected_version"), body.get("reason")
        if not isinstance(expected, int) or not isinstance(reason, str) or not reason.strip():
            raise DomainFault(422, "APPROVAL_REVOKE_INVALID", "validation",
                              "expected_version and a bounded reason are required")
        if len(reason.strip()) > 500:
            raise DomainFault(422, "APPROVAL_REVOKE_INVALID", "validation",
                              "Approval revoke reason is too long")
        lease_ids: list[str] = []
        replayed = False
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM approvals WHERE approval_id=? AND (owner_scope=? OR owner_scope LIKE ?)",
                (approval_id, principal.owner_scope,
                 principal.owner_scope + "/%" if principal.is_operator else "\x00")).fetchone()
            if not row:
                connection.rollback()
                raise DomainFault(404, "APPROVAL_NOT_FOUND", "not_found", "Approval was not found")
            if row["status"] == "REVOKED" and expected in {row["version"], row["version"] - 1}:
                prior = json.loads(row["data_json"]).get("revocation") or {}
                if prior.get("reason") != reason.strip():
                    connection.rollback()
                    raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                      "A revoked approval cannot be replayed with another reason")
                has_authorization_table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='process_authorization_requests'"
                ).fetchone()
                lease_ids = ([] if not has_authorization_table else [item["lease_id"] for item in connection.execute(
                    "SELECT DISTINCT lease_id FROM process_authorization_requests "
                    "WHERE approval_id=? AND lease_id IS NOT NULL", (approval_id,)).fetchall()])
                connection.rollback()
                replayed = True
            else:
                if row["version"] != expected:
                    connection.rollback()
                    raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale")
                if row["status"] != "ACTIVE":
                    connection.rollback()
                    raise DomainFault(409, "APPROVAL_NOT_ACTIVE", "conflict",
                                      "Only an active approval can be revoked")
                data = json.loads(row["data_json"])
                data["revocation"] = {"reason": reason.strip(), "actor": principal.principal_id,
                                      "at": utc_now()}
                connection.execute(
                    "UPDATE approvals SET status='REVOKED',version=version+1,data_json=? "
                    "WHERE approval_id=? AND version=? AND status='ACTIVE'",
                    (json.dumps(data), approval_id, expected))
                has_authorization_table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='process_authorization_requests'"
                ).fetchone()
                requests = ([] if not has_authorization_table else connection.execute(
                    "SELECT DISTINCT lease_id FROM process_authorization_requests "
                    "WHERE approval_id=? AND lease_id IS NOT NULL", (approval_id,)).fetchall())
                for request in requests:
                    lease = connection.execute(
                        "SELECT grant_id,status,fencing_token FROM resource_leases WHERE lease_id=?",
                        (request["lease_id"],)).fetchone()
                    if not lease or lease["status"] != "ACTIVE":
                        continue
                    new_token = int(lease["fencing_token"]) + 1
                    connection.execute(
                        "UPDATE resource_leases SET status='REVOKED',fencing_token=? "
                        "WHERE lease_id=? AND status='ACTIVE'", (new_token, request["lease_id"]))
                    connection.execute(
                        "UPDATE resource_grants SET status='REVOKED' WHERE grant_id=? AND status='ACTIVE'",
                        (lease["grant_id"],))
                    lease_ids.append(request["lease_id"])
                    self.store._append_event(
                        connection, f"lease:{request['lease_id']}", "resource.lease_revoked",
                        principal.principal_id, {"lease_id": request["lease_id"],
                                                 "fencing_token": new_token,
                                                 "reason": "approval_revoked",
                                                 "approval_id": approval_id})
                self.store._append_event(
                    connection, f"approval:{approval_id}", "approval.revoked",
                    principal.principal_id, {"approval_id": approval_id,
                                             "expected_version": expected,
                                             "reason": reason.strip(),
                                             "lease_ids": lease_ids})
                connection.commit()
        # Process startup holds its job registry while checking the writer-owned
        # lease fence. Replays, like first revocation, must leave the writer
        # lock before synchronously waiting for those jobs to terminate.
        fences = [self._execution_revoker(lease_id) for lease_id in lease_ids
                  if self._execution_revoker is not None]
        if not replayed:
            self.rebuild_control_projections()
        result = self.get_approval(principal, approval_id)
        result["revocation_fence"] = {"lease_ids": lease_ids, "jobs": fences,
                                      "terminated_count": sum(item["terminated_count"] for item in fences)}
        return result

    def policy(self) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM resource_policy WHERE deployment_id=?",
                                     (self.store.deployment_id,)).fetchone()
        return {"id": self.store.deployment_id, "version": row["version"], "status": "PUBLISHED",
                "data": json.loads(row["data_json"])}

    def update_policy(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        expected, patch = body.get("expected_version"), body.get("patch") or body.get("payload")
        if not isinstance(expected, int) or not isinstance(patch, dict):
            raise DomainFault(422, "RESOURCE_POLICY_INVALID", "validation", "expected_version and policy payload are required")
        current = self.policy()
        if current["version"] != expected:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale")
        data = {**current["data"], **patch}
        numeric = ["max_vram_mb", "max_ram_mb", "max_cpu_cores", "max_processes", "max_concurrency",
                   "max_duration_seconds", "max_disk_mb"]
        if any(not isinstance(data.get(key), int) or data[key] < 0 for key in numeric):
            raise DomainFault(422, "RESOURCE_LIMIT_INVALID", "validation", "Resource limits must be non-negative integers")
        from src.domain.generic_capabilities.control.model import USAGE_DIMENSIONS
        generic_limits = data.get("generic_budget_limits", {})
        if (type(generic_limits) is not dict or any(key not in USAGE_DIMENSIONS or
                type(value) is not int or not 0 <= value <= 2**63 - 1
                for key, value in generic_limits.items())):
            raise DomainFault(422, "RESOURCE_LIMIT_INVALID", "validation",
                              "Generic budget limits require declared dimensions and non-negative integers")
        if not data.get("allow_gpu") and (data.get("gpu_devices") or data.get("max_vram_mb")):
            raise DomainFault(422, "GPU_POLICY_CONFLICT", "validation", "GPU limits cannot be enabled when allow_gpu=false")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute("UPDATE resource_policy SET version=version+1,data_json=?,updated_at=? WHERE deployment_id=? AND version=?",
                               (json.dumps(data), utc_now(), self.store.deployment_id, expected)).rowcount
            if changed != 1:
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Resource policy changed before publication")
            self.store._append_event(connection, f"resource-policy:{self.store.deployment_id}", "resource.policy_published",
                                     principal.principal_id, {"from_version": expected, "to_version": expected + 1})
            connection.commit()
        return self.policy()

    def explain(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        scope, request = body.get("scope"), body.get("request") or {}
        if not isinstance(scope, str) or not scope_contains(principal.owner_scope, scope):
            return {"decision": "deny", "reasons": ["scope_outside_principal"], "limits": {}}
        policy = self.policy()["data"]
        reasons = []
        mapping = {"ram_mb": "max_ram_mb", "cpu_cores": "max_cpu_cores", "processes": "max_processes",
                   "duration_seconds": "max_duration_seconds", "disk_mb": "max_disk_mb"}
        for asked, limit in mapping.items():
            if isinstance(request.get(asked), (int, float)) and request[asked] > policy[limit]:
                reasons.append(f"{asked}_exceeds_{limit}")
        if request.get("gpu") and not policy["allow_gpu"]:
            reasons.append("gpu_disabled")
        return {"decision": "deny" if reasons else "allow", "reasons": reasons or ["within_effective_policy"],
                "limits": policy}

    def create_grant(self, principal: Principal, body: dict[str, Any], *,
                     _defer_projection: bool = False) -> dict[str, Any]:
        policy_view = self.policy()
        request = body.get("amount") or {}
        if not isinstance(body.get("scope"), str) or not scope_contains(principal.owner_scope, body["scope"]):
            decision = {"decision": "deny", "reasons": ["scope_outside_principal"], "limits": {}}
        else:
            reasons = []
            mapping = {"ram_mb": "max_ram_mb", "cpu_cores": "max_cpu_cores", "processes": "max_processes",
                       "duration_seconds": "max_duration_seconds", "disk_mb": "max_disk_mb"}
            for asked, limit in mapping.items():
                if isinstance(request.get(asked), (int, float)) and request[asked] > policy_view["data"][limit]:
                    reasons.append(f"{asked}_exceeds_{limit}")
            if request.get("gpu") and not policy_view["data"]["allow_gpu"]:
                reasons.append("gpu_disabled")
            decision = {"decision": "deny" if reasons else "allow",
                        "reasons": reasons or ["within_effective_policy"], "limits": policy_view["data"]}
        if decision["decision"] != "allow":
            raise DomainFault(403, "RESOURCE_DENIED", "authorization", "Resource request exceeds effective policy",
                              details=decision)
        grant_id, lease_id, now = new_id("grant"), new_id("lease"), utc_now()
        token = secrets.randbelow(2**31 - 1) + 1
        lease_minutes = body.get("lease_minutes", 5)
        if not isinstance(lease_minutes, (int, float)) or not 0.02 <= float(lease_minutes) <= 5:
            raise DomainFault(422, "LEASE_DURATION_INVALID", "validation",
                              "lease_minutes must be between 0.02 and 5 minutes")
        expires = future(float(lease_minutes))
        policy_version = policy_view["version"]
        policy_json = json.dumps(policy_view["data"], sort_keys=True, separators=(",", ":"))
        policy_hash = hashlib.sha256(policy_json.encode()).hexdigest()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now_value = utc_now()
            self._revoke_expired_leases(connection, now_value)
            max_concurrency = max(1, int(policy_view["data"].get("max_concurrency", 1)))
            per_scope_limit = max(1, max_concurrency // 2)
            # Dream preemption creates logical scheduler leases, not process
            # reservations. Exempt only the existing internal pool contract;
            # unknown leases and real execution grants remain capacity-counted.
            capacity_lease = (
                "NOT EXISTS (SELECT 1 FROM resource_grants g WHERE g.grant_id=l.grant_id "
                "AND g.owner_scope=l.owner_scope "
                "AND CASE WHEN json_valid(g.selector_json) THEN json_extract(g.selector_json,'$.pool') END=? "
                "AND ((g.capability='interaction' AND l.holder LIKE 'operation:%') "
                "OR (g.capability='maintenance.dream' AND l.holder LIKE 'maintenance:%')))"
            )
            dream_pool = f"dream-pool:{self.store.deployment_id}"
            scope_active = int(connection.execute(
                "SELECT COUNT(*) FROM resource_leases l WHERE l.owner_scope=? AND l.status='ACTIVE' AND l.expires_at>? AND " + capacity_lease,
                (principal.owner_scope, now_value, dream_pool)).fetchone()[0])
            global_active = int(connection.execute(
                "SELECT COUNT(*) FROM resource_leases l WHERE l.status='ACTIVE' AND l.expires_at>? AND " + capacity_lease,
                (now_value, dream_pool)).fetchone()[0])
            if scope_active >= per_scope_limit:
                connection.rollback()
                raise DomainFault(429, "RESOURCE_SCOPE_QUOTA", "resource",
                                  "Scope concurrency share is exhausted", retryable=True,
                                  details={"scope_active": scope_active, "scope_limit": per_scope_limit,
                                           "global_active": global_active, "global_limit": max_concurrency})
            if global_active >= max_concurrency:
                connection.rollback()
                raise DomainFault(429, "RESOURCE_CAPACITY", "resource",
                                  "Resource concurrency capacity is exhausted", retryable=True)
            connection.execute(
                "INSERT INTO resource_grants"
                "(grant_id,owner_scope,capability,selector_json,amount_json,priority,status,policy_version,issued_at,policy_json,policy_hash) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                               (grant_id, principal.owner_scope, str(body.get("capability", "")),
                                json.dumps(body.get("selector") or {}), json.dumps(body.get("amount") or {}),
                                int(body.get("priority", 0)), "ACTIVE", policy_version, now, policy_json, policy_hash))
            connection.execute("INSERT INTO resource_leases VALUES(?,?,?,?,?,?,?,?)",
                               (lease_id, grant_id, principal.owner_scope, "ACTIVE", token,
                                principal.principal_id, now, expires))
            self.store._append_event(connection, f"grant:{grant_id}", "resource.grant_issued",
                                     principal.principal_id, {
                                         "grant_id": grant_id, "owner_scope": principal.owner_scope,
                                         "capability": str(body.get("capability", "")),
                                         "selector_json": json.dumps(body.get("selector") or {}),
                                         "amount_json": json.dumps(body.get("amount") or {}),
                                         "priority": int(body.get("priority", 0)), "status": "ACTIVE",
                                         "policy_version": policy_version, "policy_json": policy_json,
                                         "policy_hash": policy_hash, "issued_at": now,
                                         "lease_id": lease_id, "fencing_token": token,
                                         "holder": principal.principal_id, "expires_at": expires,
                                     })
            connection.commit()
        if not _defer_projection:
            self.rebuild_control_projections()
            return {"grant": self.get_grant(principal, grant_id)["grant"],
                    "lease": self.get_lease(principal, lease_id)}
        # Internal locked owners commit before rebuilding outside their outer
        # lock. Return the same shape from authority, never a stale projection.
        with self.store.connect() as connection:
            grant = connection.execute("SELECT * FROM resource_grants WHERE grant_id=? AND owner_scope=?",
                (grant_id, principal.owner_scope)).fetchone()
            lease = connection.execute("SELECT * FROM resource_leases WHERE lease_id=? AND owner_scope=?",
                (lease_id, principal.owner_scope)).fetchone()
        value = {key: grant[key] for key in ("grant_id", "capability", "priority", "status", "policy_version", "issued_at")}
        value.update(scope=grant["owner_scope"], selector=json.loads(grant["selector_json"]),
            amount=json.loads(grant["amount_json"]), policy_hash=grant["policy_hash"])
        lease_value = {key: lease[key] for key in ("lease_id", "grant_id", "status", "fencing_token", "holder", "issued_at", "expires_at")}
        lease_value.update(scope=lease["owner_scope"], status=("EXPIRED" if lease["status"] == "ACTIVE"
            and lease["expires_at"] <= utc_now() else lease["status"]))
        return {"grant": value, "lease": lease_value}

    def get_grant(self, principal: Principal, grant_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM resource_grant_projection WHERE grant_id=? AND owner_scope=?",
                                     (grant_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "GRANT_NOT_FOUND", "not_found", "Resource grant was not found")
        grant = {key: row[key] for key in ("grant_id", "capability", "priority", "status", "policy_version", "issued_at")}
        grant.update({"scope": row["owner_scope"], "selector": json.loads(row["selector_json"]),
                      "amount": json.loads(row["amount_json"]), "policy_hash": row["policy_hash"]})
        return {"grant": grant, "consumption": {"status": row["status"]}}

    def get_lease(self, principal: Principal, lease_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM resource_lease_projection WHERE lease_id=? AND owner_scope=?",
                                     (lease_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "LEASE_NOT_FOUND", "not_found", "Resource lease was not found")
        status = "EXPIRED" if row["status"] == "ACTIVE" and row["expires_at"] <= utc_now() else row["status"]
        return {"lease_id": row["lease_id"], "grant_id": row["grant_id"], "status": status,
                "fencing_token": row["fencing_token"], "holder": row["holder"], "scope": row["owner_scope"],
                "issued_at": row["issued_at"], "expires_at": row["expires_at"]}

    def get_lease_events(self, principal: Principal, lease_id: str,
                         cursor: str | None = None, limit: int = 50) -> dict[str, Any]:
        """Project a bounded, owner-scoped and redacted immutable Lease event tail."""
        if type(limit) is not int or not 1 <= limit <= 200:
            raise DomainFault(422, "VALIDATION_ERROR", "validation", "limit is invalid")
        try:
            before = int(cursor) if cursor is not None else None
        except (TypeError, ValueError):
            raise DomainFault(422, "VALIDATION_ERROR", "validation", "cursor is invalid") from None
        if before is not None and before < 1:
            raise DomainFault(422, "VALIDATION_ERROR", "validation", "cursor is invalid")
        with self.store.connect() as connection:
            lease = connection.execute(
                "SELECT fencing_token FROM resource_lease_projection "
                "WHERE lease_id=? AND owner_scope=?", (lease_id, principal.owner_scope)).fetchone()
            if not lease:
                raise DomainFault(404, "LEASE_NOT_FOUND", "not_found",
                                  "Resource lease was not found")
            rows = connection.execute(
                "SELECT event_id,stream_seq,event_type,actor_id,occurred_at,payload_json "
                "FROM domain_events WHERE stream_id=? "
                "AND event_type IN ('resource.lease_released','resource.lease_revoked') "
                "AND (? IS NULL OR stream_seq<?) ORDER BY stream_seq DESC,event_id DESC LIMIT ?",
                (f"lease:{lease_id}", before, before, limit + 1)).fetchall()
        has_more = len(rows) > limit
        selected = rows[:limit]
        items = []
        for row in selected:
            payload = json.loads(row["payload_json"] or "{}")
            raw_reason = payload.get("reason")
            if row["event_type"] == "resource.lease_released":
                reason = "explicit_release"
            elif raw_reason == "approval_revoked":
                reason = "approval_revoked"
            elif raw_reason == "expired":
                reason = "expired"
            else:
                reason = "recovery"
            raw_fence = payload.get("revocation_fence")
            if not isinstance(raw_fence, dict):
                raw_fence = {}
            fence = {
                "lease_id": lease_id,
                "terminated_count": max(0, int(raw_fence.get("terminated_count", 0))),
                "terminated_process_ids": [int(item) for item in
                                           raw_fence.get("terminated_process_ids", [])
                                           if type(item) is int and item > 0],
                "terminated_handles": [str(item) for item in
                                       raw_fence.get("terminated_handles", [])
                                       if isinstance(item, str) and item],
                "fence_ms": max(0, int(raw_fence.get("fence_ms", 0))),
            }
            items.append({
                "event_id": row["event_id"], "event_type": row["event_type"],
                "occurred_at": row["occurred_at"], "actor_id": row["actor_id"],
                "fencing_token": max(1, int(payload.get("fencing_token")
                                             or lease["fencing_token"])),
                "reason": reason,
                "approval_id": (payload.get("approval_id")
                                if isinstance(payload.get("approval_id"), str) else None),
                "revocation_fence": fence,
            })
        return {"kind": "resource_lease_events", "version": 1,
                "resource_id": lease_id, "items": items,
                "next_cursor": str(selected[-1]["stream_seq"]) if has_more and selected else None}

    def resource_usage(self, principal: Principal, scope: str) -> list[dict[str, Any]]:
        if not scope_contains(principal.owner_scope, scope):
            raise DomainFault(403, "SCOPE_DENIED", "authorization",
                              "Requested resource scope is outside the principal scope")
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT execution_id,handle_id,status,intent_at,dispatched_at,receipt_json,error_json "
                "FROM tool_executions WHERE owner_scope=? ORDER BY intent_at DESC LIMIT 200", (scope,)).fetchall()
        usage = []
        for row in rows:
            result = json.loads(row["receipt_json"]) if row["receipt_json"] else {}
            receipt = (result.get("receipts") or [{}])[0]
            usage.append({
                "execution_id": row["execution_id"], "handle_id": row["handle_id"], "status": row["status"],
                "intent_at": row["intent_at"], "dispatched_at": row["dispatched_at"],
                "external_ref": receipt.get("external_ref"), "windows_job": receipt.get("windows_job"),
                "policy_version": receipt.get("policy_version"), "policy_hash": receipt.get("policy_hash"),
                "termination_reason": receipt.get("termination_reason"),
                "throttle_reason": receipt.get("throttle_reason"), "usage": receipt.get("usage"),
                "error": json.loads(row["error_json"]) if row["error_json"] else None,
            })
        return usage

    def release_lease(self, principal: Principal, lease_id: str, body: dict[str, Any]) -> dict[str, Any]:
        fault: DomainFault | None = None
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = utc_now()
            self._revoke_expired_leases(connection, now)
            row = connection.execute(
                "SELECT status,fencing_token,expires_at FROM resource_leases "
                "WHERE lease_id=? AND owner_scope=?", (lease_id, principal.owner_scope)).fetchone()
            if not row:
                connection.rollback()
                raise DomainFault(404, "LEASE_NOT_FOUND", "not_found", "Resource lease was not found")
            expected_status, expected_token = body.get("expected_status"), body.get("fencing_token")
            if expected_status != row["status"] or expected_token != row["fencing_token"]:
                fault = DomainFault(409, "FENCING_TOKEN_STALE", "concurrency",
                                    "Lease state or fencing token is stale")
            elif row["status"] != "ACTIVE" or row["expires_at"] <= now:
                fault = DomainFault(409, "LEASE_NOT_ACTIVE", "conflict",
                                    "Only an active lease can be released")
            else:
                changed = connection.execute(
                    "UPDATE resource_leases SET status='RELEASED' "
                    "WHERE lease_id=? AND owner_scope=? AND status='ACTIVE' "
                    "AND fencing_token=? AND expires_at>?",
                    (lease_id, principal.owner_scope, expected_token, now)).rowcount
                if changed != 1:
                    connection.rollback()
                    raise DomainFault(409, "FENCING_TOKEN_STALE", "concurrency",
                                      "Lease state or fencing token is stale")
                grant = connection.execute(
                    "SELECT grant_id FROM resource_leases WHERE lease_id=?", (lease_id,)).fetchone()
                if grant:
                    connection.execute(
                        "UPDATE resource_grants SET status='RELEASED' WHERE grant_id=? AND owner_scope=? "
                        "AND status='ACTIVE'", (grant["grant_id"], principal.owner_scope))
                    self.store._append_event(
                        connection, f"grant:{grant['grant_id']}", "resource.grant_released",
                        principal.principal_id, {"grant_id": grant["grant_id"], "status": "RELEASED",
                                                 "lease_id": lease_id, "reason": "explicit_release"})
            connection.commit()
        if fault is not None:
            self.rebuild_control_projections()
            raise fault
        fence = (self._execution_revoker(lease_id) if self._execution_revoker is not None
                 else {"lease_id": lease_id, "terminated_count": 0,
                       "terminated_process_ids": [], "terminated_handles": [], "fence_ms": 0})
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.store._append_event(
                connection, f"lease:{lease_id}", "resource.lease_released",
                principal.principal_id,
                {"lease_id": lease_id, "fencing_token": expected_token,
                 "reason": "explicit_release", "approval_id": None,
                 "revocation_fence": fence})
            connection.commit()
        self.rebuild_control_projections()
        released = self.get_lease(principal, lease_id)
        return {"lease": released, "status": released["status"],
                "fencing_token": released["fencing_token"], "revocation_fence": fence}

    @staticmethod
    def _artifact_disk_charge(connection, owner_scope: str, blob_hash: str,
                              content_size: int) -> tuple[int, int]:
        """Charge each content blob once per owner, retaining every ArtifactRef.

        Blob storage already deduplicates by SHA256. Separate provenance,
        deliveries and source references must not multiply its byte charge.
        Other owners' blobs never provide a quota discount in this scope.
        """
        row = connection.execute(
            "SELECT COALESCE(SUM(blob_size),0), "
            "COALESCE(MAX(CASE WHEN blob_hash=? THEN 1 ELSE 0 END),0) FROM ("
            "SELECT blob_hash,MAX(size) AS blob_size FROM artifacts "
            "WHERE owner_scope=? AND status='COMMITTED' GROUP BY blob_hash)",
            (blob_hash, owner_scope)).fetchone()
        return int(row[0]), 0 if row[1] else content_size

    def _verify_artifact_blob(self, digest: str, size: int) -> None:
        """A committed immutable identity is usable only while its bytes match."""
        path = self.blob_root / digest[:2] / digest
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise DomainFault(503, "ARTIFACT_BLOB_UNAVAILABLE", "storage",
                              "Artifact immutable bytes are unavailable", retryable=True) from exc
        if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
            raise DomainFault(500, "ARTIFACT_HASH_MISMATCH", "storage",
                              "Artifact blob hash integrity verification failed")

    def recover_artifact_write(self, connection, principal, snapshot, validate_fence):
        from .artifact_wal import recover_write
        return recover_write(self, connection, principal, snapshot, validate_fence)

    def _commit_direct_upload(self, connection, principal, descriptor):
        from .artifact_wal import commit_upload_write, reservation_snapshot
        snapshot = reservation_snapshot(connection, descriptor['reservation_id'], descriptor['owner_scope'])
        result = commit_upload_write(self, connection, principal, snapshot, expected_descriptor=descriptor)
        if result['state'] not in {'COMMITTED', 'ADOPTED'}:
            raise DomainFault(409, "ARTIFACT_FENCED", "concurrency", "Original upload intent cannot commit")
        return result

    def put_artifact(self, principal: Principal, content: bytes, display_name: str, media_type: str,
                     parent_ref: str | None = None, transform: str | None = None,
                     producer: str = "file.upload", *,
                     derived_write: DerivedArtifactWrite | None = None,
                     _defer_projection: bool = False) -> dict[str, Any]:
        from .document_extraction import DocumentExtractionAdapter
        media_type = DocumentExtractionAdapter.resolve_media_type(content, media_type)
        if not content:
            raise DomainFault(422, "FILE_EMPTY", "validation", "Uploaded file is empty")
        if len(content) > 64 * 1024 * 1024:
            raise DomainFault(413, "FILE_TOO_LARGE", "validation", "Uploaded file exceeds the configured limit")
        if any(part in {"..", ""} for part in display_name.replace("\\", "/").split("/")) or "/" in display_name or "\\" in display_name:
            raise DomainFault(422, "FILE_NAME_INVALID", "validation", "File name must not contain a path")
        policy_view = self.policy()
        quota_bytes = int(policy_view["data"]["max_disk_mb"]) * 1024 * 1024
        blob_hash = hashlib.sha256(content).hexdigest()
        with self.store.connect() as connection:
            if derived_write is not None:
                if type(derived_write) is not DerivedArtifactWrite:
                    raise TypeError("derived write must use the Artifact owner contract")
                prior = derived_write.validate(connection, self.store.deployment_id,
                                                principal.owner_scope, blob_hash, len(content))
                if prior is not None:
                    self._verify_artifact_blob(blob_hash, len(content))
                    return {"artifact_ref": f"artifact:{prior.artifact_id}",
                            "version": prior.revision, "projection_deferred": False}
            used_bytes, additional_bytes = self._artifact_disk_charge(
                connection, principal.owner_scope, blob_hash, len(content))
        if additional_bytes and used_bytes + additional_bytes > quota_bytes:
            raise DomainFault(403, "ARTIFACT_QUOTA_EXCEEDED", "resource",
                              "Artifact would exceed the effective disk quota",
                              details={"used_bytes": used_bytes, "requested_bytes": additional_bytes,
                                       "quota_bytes": quota_bytes, "policy_version": policy_view["version"]})
        blob_path = self.blob_root / blob_hash[:2] / blob_hash
        blob_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_id, reservation_id, now = new_id("artifact"), new_id("artifact-write"), utc_now()
        fencing_token = secrets.randbelow(2**31 - 1) + 1
        temporary = blob_path.with_suffix(".writing-" + uuid.uuid4().hex)
        from .artifact_wal import fingerprint, is_direct_upload
        recovery_descriptor = {
            "schema": "control-artifact-recovery/v1", "artifact_id": artifact_id,
            "reservation_id": reservation_id, "owner_scope": principal.owner_scope,
            "principal_id": principal.principal_id, "blob_hash": blob_hash, "size": len(content),
            "display_name": display_name, "media_type": media_type, "producer": producer,
            "parent_ref": parent_ref, "transform": transform, "derived": derived_write is not None,
            "fencing_token": fencing_token, "created_at": now}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO artifact_writes VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                               (reservation_id, artifact_id, principal.owner_scope, "WRITING", fencing_token,
                                policy_view["version"], len(content), None, now))
            self.store._append_event(connection, f"artifact:{artifact_id}", "artifact.reserved",
                                     principal.principal_id, {"reservation_id": reservation_id,
                                                              "expected_bytes": len(content),
                                                              "policy_version": policy_view["version"],
                                                              "recovery_descriptor": recovery_descriptor,
                                                              "recovery_descriptor_hash": fingerprint(recovery_descriptor)})
            connection.commit()
        try:
            if not blob_path.exists():
                temporary.write_bytes(content)
                if hashlib.sha256(temporary.read_bytes()).hexdigest() != blob_hash:
                    raise DomainFault(500, "ARTIFACT_HASH_MISMATCH", "storage", "Artifact hash verification failed")
                try:
                    # Atomic publication must not replace an existing immutable reader.
                    # Both paths share a directory/filesystem; an existing target wins.
                    os.link(temporary, blob_path)
                except FileExistsError:
                    pass
                temporary.unlink(missing_ok=True)
                if os.environ.get("AFV2_ARTIFACT_FAULT") == "after_blob_write":
                    raise OSError("injected Artifact failure after blob write")
            self._verify_artifact_blob(blob_hash, len(content))
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if is_direct_upload(recovery_descriptor):
                    self._commit_direct_upload(connection, principal, recovery_descriptor)
                else:
                    lease = connection.execute(
                        "SELECT status,fencing_token FROM artifact_writes WHERE reservation_id=? AND owner_scope=?",
                        (reservation_id, principal.owner_scope)).fetchone()
                    if not lease or lease["status"] != "WRITING" or lease["fencing_token"] != fencing_token:
                        connection.rollback()
                        raise DomainFault(409, "ARTIFACT_FENCED", "concurrency", "Artifact writer lease is stale")
                    if derived_write is not None:
                        prior = derived_write.validate(connection, self.store.deployment_id,
                                                        principal.owner_scope, blob_hash, len(content))
                        if prior is not None:
                            connection.execute(
                                "UPDATE artifact_writes SET status='ABANDONED',actual_bytes=?,completed_at=? "
                                "WHERE reservation_id=? AND fencing_token=?",
                                (len(content), utc_now(), reservation_id, fencing_token))
                            connection.commit()
                            return {"artifact_ref": f"artifact:{prior.artifact_id}",
                                    "version": prior.revision, "projection_deferred": False}
                    current_used, current_additional = self._artifact_disk_charge(
                        connection, principal.owner_scope, blob_hash, len(content))
                    current_policy = self.policy()
                    current_quota = int(current_policy["data"]["max_disk_mb"]) * 1024 * 1024
                    if current_additional and current_used + current_additional > current_quota:
                        connection.execute("UPDATE artifact_writes SET status='ABANDONED',actual_bytes=?,completed_at=? WHERE reservation_id=?",
                                           (len(content), utc_now(), reservation_id))
                        connection.commit()
                        raise DomainFault(403, "ARTIFACT_QUOTA_EXCEEDED", "resource",
                                          "Artifact quota changed before commit")
                    connection.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?,?)",
                                       (artifact_id, principal.owner_scope, 1, "COMMITTED", blob_hash, len(content),
                                        media_type, display_name, now))
                    connection.execute("INSERT INTO artifact_metadata VALUES(?,?,?,?,?)",
                                       (artifact_id, producer, parent_ref, transform, "scope_policy"))
                    if derived_write is not None:
                        derived_write.commit(connection, self.store.deployment_id,
                                             artifact_id, len(content), now)
                    connection.execute("UPDATE artifact_writes SET status='COMMITTED',actual_bytes=?,completed_at=? WHERE reservation_id=? AND fencing_token=?",
                                       (len(content), utc_now(), reservation_id, fencing_token))
                    self.store._append_event(connection, f"artifact:{artifact_id}", "artifact.committed",
                                             principal.principal_id, {
                                                 "artifact_id": artifact_id, "owner_scope": principal.owner_scope,
                                                 "version": 1, "status": "COMMITTED", "blob_hash": blob_hash,
                                                 "size": len(content), "media_type": media_type,
                                                 "display_name": display_name, "created_at": now,
                                                 "producer": producer, "parent_ref": parent_ref,
                                                 "transform": transform, "retention": "scope_policy",
                                                 "reservation_id": reservation_id, "fencing_token": fencing_token,
                                             })
                connection.commit()
        except Exception as exc:
            temporary.unlink(missing_ok=True)
            adopted = False
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if is_direct_upload(recovery_descriptor):
                    committed = connection.execute(
                        "SELECT 1 FROM artifact_writes WHERE reservation_id=? AND status='COMMITTED'",
                        (reservation_id,)).fetchone()
                    if committed:
                        self._commit_direct_upload(connection, principal, recovery_descriptor)
                        adopted = True
                if not adopted:
                    connection.execute("UPDATE artifact_writes SET status='ABANDONED',actual_bytes=?,completed_at=? WHERE reservation_id=? AND status='WRITING'",
                                       (len(content), utc_now(), reservation_id))
                connection.commit()
            if adopted:
                if not _defer_projection:
                    self.rebuild_control_projections()
                return {"artifact_ref": f"artifact:{artifact_id}", "version": 1,
                        "projection_deferred": _defer_projection}
            if isinstance(exc, OSError):
                raise DomainFault(503, "ARTIFACT_WRITE_FAILED", "storage",
                                  "Artifact write was abandoned before metadata commit", retryable=True) from None
            raise
        if not _defer_projection:
            self.rebuild_control_projections()
        if isinstance(parent_ref, str) and parent_ref.startswith("artifact:"):
            parent_id = parent_ref.split(":", 1)[1]
            with self.store.connect() as connection:
                local_artifact_index = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='local_conversation_artifacts'").fetchone()
                if local_artifact_index:
                    connection.execute(
                        "INSERT OR IGNORE INTO local_conversation_artifacts "
                        "SELECT conversation_id,?,owner_scope,'derived_output',? "
                        "FROM local_conversation_artifacts WHERE artifact_id=? AND owner_scope=?",
                        (artifact_id, now, parent_id, principal.owner_scope))
        return {"artifact_ref": f"artifact:{artifact_id}", "version": 1,
                "projection_deferred": _defer_projection}

    def list_artifacts(self, principal: Principal, conversation_id: str | None = None) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            if conversation_id:
                rows = connection.execute(
                    "SELECT a.* FROM artifact_projection a JOIN local_conversation_artifacts c "
                    "ON c.artifact_id=a.artifact_id WHERE a.owner_scope=? AND c.owner_scope=? "
                    "AND c.conversation_id=? AND a.status='COMMITTED' ORDER BY a.created_at DESC",
                    (principal.owner_scope, principal.owner_scope, conversation_id)).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM artifact_projection WHERE owner_scope=? "
                    "AND status='COMMITTED' ORDER BY created_at DESC",
                    (principal.owner_scope,)).fetchall()
        return [{"id": row["artifact_id"], "version": row["version"], "status": row["status"],
                 "name": row["display_name"], "media_type": row["media_type"], "size": row["size"],
                 "etag": row["blob_hash"], "created_at": row["created_at"],
                 "producer": row["producer"], "parent_ref": row["parent_ref"],
                 "transform": row["transform"], "retention": row["retention"]} for row in rows]

    def search_artifacts(self, principal: Principal, query: str = '', *, media_type: str = '',
                         producer: str = '', offset: int = 0, limit: int = 20) -> dict[str, Any]:
        """Discover owned files from current authorized metadata, never infer OCR."""
        if (not isinstance(query, str) or len(query) > 500 or not isinstance(media_type, str)
                or not isinstance(producer, str) or type(offset) is not int or offset < 0
                or type(limit) is not int or not 1 <= limit <= 100):
            raise DomainFault(422, 'ARTIFACT_SEARCH_INVALID', 'validation', 'Invalid Artifact metadata search window')
        with self.store.connect() as connection:
            indexed = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifact_search_index'").fetchone()
            index_join = ("LEFT JOIN artifact_search_index i ON i.owner_scope=a.owner_scope AND i.artifact_id=a.artifact_id "
                          "AND i.status='ACTIVE' AND i.source_version=a.version AND i.source_hash=a.blob_hash "
                          if indexed else '')
            index_column = 'i.index_hash' if indexed else 'NULL'
            # The existing public projection grants visibility. Rejoin the
            # authoritative row so a stale projection cannot expose a revoked
            # source or advertise an index for a different version.
            rows = connection.execute(
                "SELECT p.*, " + index_column + " AS metadata_index_hash FROM artifact_projection p "
                "JOIN artifacts a ON a.artifact_id=p.artifact_id AND a.owner_scope=p.owner_scope "
                "AND a.status='COMMITTED' AND a.version=p.version AND a.blob_hash=p.blob_hash " + index_join +
                "WHERE p.owner_scope=? AND p.status='COMMITTED' "
                "AND instr(lower(p.display_name||' '||p.media_type||' '||p.producer||' '||COALESCE(p.parent_ref,'')),lower(?))>0 "
                "AND (?='' OR instr(lower(p.media_type),lower(?))=1) AND (?='' OR p.producer=?) "
                "ORDER BY p.created_at DESC,p.artifact_id LIMIT ? OFFSET ?",
                (principal.owner_scope, query.strip(), media_type, media_type, producer, producer, limit + 1, offset)).fetchall()
        truncated = len(rows) > limit
        items = [{'artifact_ref': 'artifact:' + row['artifact_id'], 'name': row['display_name'],
                  'media_type': row['media_type'], 'size': row['size'], 'version': row['version'],
                  'producer': row['producer'], 'parent_ref': row['parent_ref'], 'source_sha256': row['blob_hash'],
                  'metadata_index': 'current' if row['metadata_index_hash'] else 'pending',
                  'metadata_index_hash': row['metadata_index_hash']} for row in rows[:limit]]
        return {'items': items, 'search_surface': 'file_name_media_type_producer_parent_metadata',
                'full_text_or_ocr_searched': False, 'truncated': truncated,
                **({'next_call': {'tool_id': 'artifact.search', 'arguments': {'query': query,
                    'media_type': media_type, 'producer': producer, 'offset': offset + limit, 'max_results': limit}}}
                   if truncated else {})}

    def artifact(self, principal: Principal, artifact_id: str) -> tuple[sqlite3.Row, Path]:
        correction = None
        with self.store.connect() as connection:
            connection.execute('BEGIN')
            row = connection.execute("SELECT p.* FROM artifact_projection p JOIN artifacts a "
                                     "ON a.artifact_id=p.artifact_id AND a.owner_scope=p.owner_scope "
                                     "AND a.status='COMMITTED' AND a.version=p.version AND a.blob_hash=p.blob_hash "
                                     "WHERE p.artifact_id=? AND p.owner_scope=? AND p.status='COMMITTED'",
                                     (artifact_id, principal.owner_scope)).fetchone()
            if row is not None:
                from src.adapters.sqlite.artifact_derivation import artifact_content_visible
                if not artifact_content_visible(connection, self.store.deployment_id, principal.owner_scope,
                        artifact_id, content_hash=row['blob_hash'], byte_count=row['size']):
                    row = None
            if not row and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", artifact_id):
                correction = connection.execute(
                    "SELECT artifact_id FROM artifact_projection WHERE artifact_id=? "
                    "AND owner_scope=? AND status='COMMITTED'",
                    ("artifact-" + artifact_id, principal.owner_scope)).fetchone()
        if not row:
            if correction:
                raise DomainFault(404, "ARTIFACT_NOT_FOUND", "not_found",
                    "The supplied ID omitted the artifact- prefix. Retry with the exact ArtifactRef; "
                    "this lookup failure does not establish that the source is unreadable.",
                    details={"correct_artifact_ref": "artifact:" + correction["artifact_id"]})
            raise DomainFault(404, "ARTIFACT_NOT_FOUND", "not_found", "Artifact was not found")
        return row, self.blob_root / row["blob_hash"][:2] / row["blob_hash"]

    def read_artifact(self, principal: Principal, artifact_id: str) -> tuple[sqlite3.Row, bytes]:
        row, path = self.artifact(principal, artifact_id)
        try:
            content = path.read_bytes()
        except OSError:
            raise DomainFault(503, "ARTIFACT_BLOB_UNAVAILABLE", "storage", "Artifact blob is unavailable",
                              retryable=True) from None
        if hashlib.sha256(content).hexdigest() != row["blob_hash"]:
            raise DomainFault(500, "ARTIFACT_BLOB_CORRUPT", "storage", "Artifact blob hash does not match metadata")
        return row, content

    def preview_artifact(self, principal: Principal, artifact_id: str, body: dict[str, Any]) -> dict[str, Any]:
        row, content = self.read_artifact(principal, artifact_id)
        if row["media_type"] in {"application/zip", "application/x-zip-compressed"} or row["display_name"].lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(content)) as archive:
                    members = archive.infolist()
                    total = sum(item.file_size for item in members)
                    unsafe = []
                    for item in members:
                        normalized = item.filename.replace("\\", "/")
                        parts = normalized.split("/")
                        ratio = item.file_size / max(1, item.compress_size)
                        mode = (item.external_attr >> 16) & 0o170000
                        if (not normalized or normalized.startswith("/") or ".." in parts
                                or (parts and ":" in parts[0]) or "\\" in item.filename
                                or ratio > 100 or mode == 0o120000):
                            unsafe.append(item.filename)
                    if len(members) > 512 or total > 64 * 1024 * 1024:
                        unsafe.append("archive_limits")
                    if unsafe:
                        return self.store.durable_result(
                            principal, "artifact.archive_extract",
                            {"code": "ARCHIVE_UNSAFE", "listed_members": len(members),
                             "total_uncompressed_bytes": total, "unsafe_members": unsafe,
                             "extracted": 0}, status="failed")
                    derived = []
                    for item in members:
                        if item.is_dir():
                            continue
                        member_content = archive.read(item)
                        created = self.put_artifact(
                            principal, member_content, Path(item.filename).name,
                            "application/octet-stream", parent_ref=f"artifact:{artifact_id}",
                            transform="archive.extract", producer="artifact.archive")
                        derived.append(created["artifact_ref"])
                return self.store.durable_result(
                    principal, "artifact.archive_extract",
                    {"listed_members": len(members), "total_uncompressed_bytes": total,
                     "extracted": len(derived), "artifacts": derived})
            except zipfile.BadZipFile:
                return self.store.durable_result(
                    principal, "artifact.archive_extract",
                    {"code": "ARCHIVE_INVALID", "listed_members": 0, "extracted": 0}, status="failed")
        if row["media_type"].startswith("text/"):
            preview = content[:64 * 1024]
            created = self.put_artifact(principal, preview, row["display_name"] + ".preview.txt", "text/plain",
                                        parent_ref=f"artifact:{artifact_id}", transform="preview",
                                        producer="artifact.preview")
            return self.store.durable_result(principal, "artifact.preview",
                                             {"source": f"artifact:{artifact_id}", "preview": created["artifact_ref"]})
        return self.store.durable_result(principal, "artifact.preview",
                                         {"code": "PREVIEW_UNSUPPORTED", "media_type": row["media_type"]}, status="failed")

    def preserve_qq_retrieval_grant(self, principal, *, connection):
        """Keep the original authority owner's explicit write grant at QQ re-entry."""
        from dataclasses import replace
        expected = 'qq-archive-agent-' + hashlib.sha256(principal.owner_scope.encode()).hexdigest()[:32]
        if principal.principal_type != 'service' or principal.principal_id != expected:
            return principal
        row = connection.execute('SELECT capabilities_json FROM principals WHERE principal_id=? AND owner_scope=? '
            "AND principal_type='service' AND status='ACTIVE'", (expected, principal.owner_scope)).fetchone()
        if row is not None and 'retrieval.write' in json.loads(row['capabilities_json']):
            return replace(principal, capabilities=tuple(sorted(set(principal.capabilities) | {'retrieval.write'})))
        return principal

    def qq_archive_indexing_authority(self, principal, group_id, body=None):
        """Configure only an admitted QQ Archive actor and its own memory domain."""
        if not isinstance(group_id, str) or not group_id.isdigit():
            raise DomainFault(422, 'VALIDATION_ERROR', 'validation', 'Exact QQ group ID is required')
        fields = {'request_id','archive_id','endpoint_id','expected_group_version',
                  'expected_permissions_hash','expected_domain_version','enabled','reason'}
        if body is not None and (not isinstance(body, dict) or set(body) != fields
                or any(type(body[k]) is not str or not 1 <= len(body[k]) <= 1000
                    for k in ('request_id','archive_id','endpoint_id','reason'))
                or type(body['enabled']) is not bool
                or any(type(body[k]) is not int or body[k] < 0 for k in ('expected_group_version','expected_domain_version'))
                or not isinstance(body['expected_permissions_hash'], str)
                or re.fullmatch('[0-9a-f]{64}',body['expected_permissions_hash']) is None):
            raise DomainFault(422, 'VALIDATION_ERROR', 'validation', 'Exact original group, permissions and domain fences are required')
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if 'retrieval.domain.select' not in self._retrieval_permission_actor(connection, principal):
                raise DomainFault(403,'QQ_INDEXING_SCOPE_DENIED','authorization','Original domain selection authority is required')
            membership = connection.execute('SELECT * FROM group_memberships WHERE group_id=? AND principal_id=? AND owner_scope=?',
                (group_id, principal.principal_id, principal.owner_scope)).fetchone()
            if membership is None or membership['status'] != 'JOINED':
                raise DomainFault(403,'QQ_INDEXING_SCOPE_DENIED','authorization','Original joined group is required')
            binding = json.loads(membership['channel_binding_json'])
            endpoint_id, archive_id = binding.get('endpoint_id'), binding.get('active_archive_id')
            endpoint = connection.execute('SELECT owner_scope,kind FROM endpoints WHERE endpoint_id=?',(endpoint_id,)).fetchone()
            assignment = connection.execute('SELECT group_id FROM qq_archive_assignments WHERE archive_id=? AND owner_scope=?',
                (archive_id,principal.owner_scope)).fetchone()
            conversations = connection.execute('SELECT DISTINCT owner_scope,bot_identity FROM qq_conversations WHERE endpoint_id=? AND conversation_key=?',
                (endpoint_id, f'group:{group_id}:archive:{archive_id}')).fetchall()
            if (endpoint is None or endpoint['kind'] != 'qq' or endpoint['owner_scope'] != principal.owner_scope
                    or assignment is None or assignment['group_id'] != group_id or len(conversations) != 1):
                raise DomainFault(403,'QQ_INDEXING_SCOPE_DENIED','authorization','Exact native endpoint and Archive binding are required')
            target_scope = conversations[0]['owner_scope']
            expected_scope = f"{principal.owner_scope}/qq:{endpoint_id}:{conversations[0]['bot_identity']}/group:{group_id}/archive:{archive_id}"
            actor_id = 'qq-archive-agent-' + hashlib.sha256(target_scope.encode()).hexdigest()[:32]
            actor = connection.execute('SELECT * FROM principals WHERE principal_id=? AND owner_scope=?',(actor_id,target_scope)).fetchone()
            if (target_scope != expected_scope or actor is None or actor['principal_type'] != 'service' or actor['status'] != 'ACTIVE'):
                raise DomainFault(403,'QQ_INDEXING_SCOPE_DENIED','authorization','Original admitted Archive actor is required')
            capabilities = set(json.loads(actor['capabilities_json']))
            required = {'retrieval.domain.select','retrieval.domain:memory','artifact.read','artifact.derive'}
            if not required <= capabilities:
                raise DomainFault(409,'QQ_INDEXING_PREREQUISITE','conflict','Original Archive read/derive/domain permissions are incomplete')
            domain = connection.execute('SELECT version,status FROM retrieval_domains WHERE deployment_id=? AND owner_scope=? AND domain_id=?',
                (self.store.deployment_id,target_scope,'memory')).fetchone()
            version = int(domain['version']) if domain else 0
            actor_view = Principal('authority-view',actor_id,'service',target_scope,tuple(capabilities),'',principal.expires_at)
            fingerprint = self._retrieval_permission_view(actor_view,capabilities)['permissions_hash']
            def view():
                return {'group_id':group_id,'group_version':membership['version'],'endpoint_id':endpoint_id,'archive_id':archive_id,
                    'principal_id':actor_id,'owner_scope':target_scope,'domain_id':'memory','domain_version':version,
                    'domain_status':domain['status'] if domain else None,'write_enabled':'retrieval.write' in capabilities,
                    'permissions_hash':fingerprint}
            before = view()
            if body is None:
                connection.rollback();return before
            stream='qq-archive-indexing:'+actor_id
            request_hash=hashlib.sha256(json.dumps(body,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            previous=connection.execute("SELECT payload_json FROM domain_events WHERE stream_id=? AND event_type='qq.archive_indexing_authorized' "
                'AND correlation_id=? AND actor_id=? ORDER BY stream_seq DESC LIMIT 1',(stream,body['request_id'],principal.principal_id)).fetchone()
            if previous:
                saved=json.loads(previous[0])
                if saved['request_hash']!=request_hash:raise DomainFault(409,'IDEMPOTENCY_CONFLICT','conflict','Original indexing command changed')
                connection.rollback();return saved['result']
            if (body['archive_id'] != archive_id or body['endpoint_id'] != endpoint_id
                    or body['expected_group_version'] != membership['version']
                    or body['expected_domain_version'] != version or body['expected_permissions_hash'] != fingerprint):
                raise DomainFault(409,'QQ_INDEXING_FENCE_STALE','conflict','Original group, domain or permission state changed')
            if body['enabled']:
                active_domains = connection.execute("SELECT domain_id FROM retrieval_domains WHERE deployment_id=? AND owner_scope=? AND status='active'",
                    (self.store.deployment_id,target_scope)).fetchall()
                if any(r['domain_id'] != 'memory' and 'retrieval.domain:' + r['domain_id'] in capabilities for r in active_domains):
                    raise DomainFault(409,'QQ_INDEXING_SHARED_WRITE_AUTHORITY','conflict',
                        'Generic write permission would also enable another selected active domain')
                definition=connection.execute("SELECT status,payload_json FROM maintenance_definitions WHERE definition_id='dream.file-searchability'").fetchone()
                if definition is None or definition['status'] not in {'ENABLED','PUBLISHED'} or json.loads(definition['payload_json']).get('enabled') is False:
                    raise DomainFault(409,'QQ_INDEXING_DISABLED','conflict','Original automatic file-index definition is disabled')
                if domain is not None and domain['status'] != 'active':
                    raise DomainFault(409,'QQ_INDEXING_DOMAIN_INACTIVE','conflict','Original memory domain is inactive')
                if domain is None:
                    now=utc_now()
                    connection.execute('INSERT INTO retrieval_domains VALUES(?,?,?,?,?,?,?,?)',
                        (self.store.deployment_id,target_scope,'memory',1,'active','{}',now,now))
                    version=1;domain={'status':'active'}
                capabilities.add('retrieval.write')
            else:
                capabilities.discard('retrieval.write')
            connection.execute('UPDATE principals SET capabilities_json=? WHERE principal_id=? AND owner_scope=?',
                (json.dumps(sorted(capabilities)),actor_id,target_scope))
            fingerprint=self._retrieval_permission_view(actor_view,capabilities)['permissions_hash']
            result=view()
            self.store._append_event(connection,stream,'qq.archive_indexing_authorized',principal.principal_id,
                {'before':before,'result':result,'reason':body['reason'],'request_hash':request_hash,
                 'capability':'retrieval.write','enabled':body['enabled'],'original_actor_retained':True},correlation_id=body['request_id'])
            connection.commit();return result
    def select_retrieval_domain(self, principal: Principal, domain_id: str,
                                expected_version: int, enabled: bool) -> dict[str, Any]:
        """Explicit local operator domain selection; retain all other permissions."""
        if (type(domain_id) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}", domain_id)
                or type(expected_version) is not int or expected_version < 0 or type(enabled) is not bool):
            raise DomainFault(422, "VALIDATION_ERROR", "validation", "Invalid retrieval domain selection")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            actor = connection.execute("SELECT owner_scope,status,capabilities_json FROM principals WHERE principal_id=?",
                                       (principal.principal_id,)).fetchone()
            capabilities = set(json.loads(actor["capabilities_json"])) if actor else set()
            if (actor is None or actor["owner_scope"] != principal.owner_scope or actor["status"] != "ACTIVE"
                    or not {"system.operator", "retrieval.admin", "retrieval.domain.select"} <= capabilities):
                raise DomainFault(403, "FORBIDDEN", "authorization", "Current local domain administrator is required")
            row = connection.execute("SELECT version,status FROM retrieval_domains WHERE deployment_id=? "
                "AND owner_scope=? AND domain_id=?", (self.store.deployment_id, principal.owner_scope, domain_id)).fetchone()
            version = int(row["version"]) if row else 0
            if version != expected_version:
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Domain version changed")
            if row and row["status"] != "active":
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Domain is not active")
            capability = "retrieval.domain:" + domain_id
            if row and (capability in capabilities) == enabled:
                return {"domain_id": domain_id, "version": version, "selected": enabled}
            now = utc_now()
            if row:
                connection.execute("UPDATE retrieval_domains SET version=version+1,updated_at=? "
                    "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND version=?",
                    (now, self.store.deployment_id, principal.owner_scope, domain_id, version))
            else:
                connection.execute("INSERT INTO retrieval_domains VALUES(?,?,?,?,?,?,?,?)",
                    (self.store.deployment_id, principal.owner_scope, domain_id, 1, "active", "{}", now, now))
            if enabled:
                capabilities.add(capability)
            else:
                capabilities.discard(capability)
            connection.execute("UPDATE principals SET capabilities_json=? WHERE principal_id=? AND owner_scope=?",
                (json.dumps(sorted(capabilities)), principal.principal_id, principal.owner_scope))
            self.store._append_event(connection, "retrieval-domain:" + domain_id,
                "retrieval.domain_selection_changed", principal.principal_id,
                {"domain_id": domain_id, "owner_scope": principal.owner_scope,
                 "selected": enabled, "version": version + 1})
            connection.commit()
        return {"domain_id": domain_id, "version": version + 1, "selected": enabled}

    def _retrieval_permission_actor(self, connection, principal: Principal) -> set[str]:
        actor = connection.execute(
            "SELECT owner_scope,principal_type,status,capabilities_json FROM principals WHERE principal_id=?",
            (principal.principal_id,)).fetchone()
        try:
            raw = json.loads(actor["capabilities_json"]) if actor else None
        except (TypeError, ValueError):
            raw = None
        if (actor is None or actor["owner_scope"] != principal.owner_scope
                or actor["principal_type"] != "operator" or actor["status"] != "ACTIVE"
                or not isinstance(raw, list) or any(type(item) is not str for item in raw)
                or not {"system.operator", "retrieval.admin"} <= set(raw)):
            raise DomainFault(403, "FORBIDDEN", "authorization",
                              "Current local operator and retrieval administrator are required")
        return set(raw)

    def _retrieval_permission_view(self, principal: Principal, capabilities: set[str]) -> dict[str, Any]:
        material = {"deployment_id": self.store.deployment_id, "principal_id": principal.principal_id,
                    "owner_scope": principal.owner_scope, "capabilities": sorted(capabilities)}
        fingerprint = hashlib.sha256(json.dumps(material, sort_keys=True,
            ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
        return {"principal_id": principal.principal_id, "owner_scope": principal.owner_scope,
                "permissions_hash": fingerprint,
                "capabilities": sorted(capabilities & {"retrieval.explain_citation"})}

    def read_retrieval_permissions(self, principal: Principal) -> dict[str, Any]:
        """Expose this operator's explicit retrieval opt-in, not a default grant."""
        with self.store.connect() as connection:
            capabilities = self._retrieval_permission_actor(connection, principal)
        return self._retrieval_permission_view(principal, capabilities)

    def set_retrieval_permission(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        """CAS one self-scoped opt-in through original principals/events owners."""
        if (type(body) is not dict or set(body) != {
                "request_id", "expected_permissions_hash", "capability", "enabled"}
                or type(body.get("request_id")) is not str or not 1 <= len(body["request_id"]) <= 200
                or type(body.get("expected_permissions_hash")) is not str
                or re.fullmatch(r"[a-fA-F0-9]{64}", body["expected_permissions_hash"]) is None
                or body.get("capability") != "retrieval.explain_citation"
                or type(body.get("enabled")) is not bool):
            raise DomainFault(422, "VALIDATION_ERROR", "validation",
                              "Explicit citation permission request and current permission hash are required")
        expected = body["expected_permissions_hash"].lower()
        request_hash = hashlib.sha256(json.dumps({**body, "expected_permissions_hash": expected},
            sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
        stream = "retrieval-permissions:" + principal.principal_id
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            capabilities = self._retrieval_permission_actor(connection, principal)
            prior = connection.execute(
                "SELECT payload_json FROM domain_events WHERE stream_id=? AND event_type=? "
                "AND correlation_id=? AND actor_id=? ORDER BY stream_seq DESC LIMIT 1",
                (stream, "retrieval.permission_configured", body["request_id"], principal.principal_id)).fetchone()
            if prior is not None:
                saved = json.loads(prior["payload_json"])
                if saved.get("request_hash") != request_hash or saved.get("owner_scope") != principal.owner_scope:
                    raise DomainFault(409, "IDEMPOTENCY_CONFLICT", "conflict", "Permission request identity was already used")
                return saved["result"]
            before = self._retrieval_permission_view(principal, capabilities)
            if before["permissions_hash"] != expected:
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Current permission set changed")
            if body["enabled"]:
                capabilities.add(body["capability"])
            else:
                capabilities.discard(body["capability"])
            result = self._retrieval_permission_view(principal, capabilities)
            if before["permissions_hash"] != result["permissions_hash"]:
                connection.execute("UPDATE principals SET capabilities_json=? WHERE principal_id=? AND owner_scope=?",
                    (json.dumps(sorted(capabilities)), principal.principal_id, principal.owner_scope))
            self.store._append_event(connection, stream, "retrieval.permission_configured", principal.principal_id,
                {"owner_scope": principal.owner_scope, "capability": body["capability"],
                 "enabled": body["enabled"], "previous_permissions_hash": before["permissions_hash"],
                 "request_hash": request_hash, "result": result}, correlation_id=body["request_id"])
            connection.commit()
        return result

    def delete_artifact(self, principal: Principal, artifact_id: str, expected_version: int) -> dict[str, Any]:
        row, _ = self.artifact(principal, artifact_id)
        if row["version"] != expected_version:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE artifacts SET version=version+1,status='DELETED' WHERE artifact_id=?",
                               (artifact_id,))
            self.store._append_event(connection, f"artifact:{artifact_id}", "artifact.deleted",
                                     principal.principal_id, {"artifact_id": artifact_id,
                                                              "version": expected_version + 1,
                                                              "blob_hash": row["blob_hash"]})
            connection.commit()
        self.rebuild_control_projections()
        return self.store.durable_result(principal, "artifact.delete", {"artifact_id": artifact_id, "status": "DELETED"})

    def enqueue_deployment(self, principal: Principal, action: str, body: dict[str, Any]) -> dict[str, Any]:
        expected, command_id = body.get("expected_version"), body.get("command_id")
        if not isinstance(expected, int) or not isinstance(command_id, str) or not command_id:
            raise DomainFault(422, "DEPLOYMENT_COMMAND_INVALID", "validation", "expected_version and command_id are required")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute("SELECT handle_id,action FROM deployment_commands WHERE command_id=?",
                                          (command_id,)).fetchone()
            if existing:
                connection.rollback()
                if existing["action"] != action:
                    raise DomainFault(409, "COMMAND_ID_CONFLICT", "conflict", "command_id was used for another action")
                return self.store.operation(principal, existing["handle_id"])
            current = int(connection.execute("SELECT value FROM metadata WHERE key='deployment_version'").fetchone()[0]) if connection.execute("SELECT 1 FROM metadata WHERE key='deployment_version'").fetchone() else 1
            if expected != current:
                connection.rollback()
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale",
                                  details={"current_version": current})
            handle_id, now = new_id("operation"), utc_now()
            connection.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (handle_id, principal.owner_scope, f"deployment.{action}", "accepted",
                                f"/api/deployment/commands/{handle_id}", None, None, None, now, now))
            self.store._append_public_event(connection, handle_id, "accepted", {"action": action},
                                            principal.principal_id)
            connection.execute("INSERT INTO deployment_commands VALUES(?,?,?,?,?,?,?,?)",
                               (handle_id, command_id, action, expected, "response_pending", None, now, now))
            connection.commit()
        return self.store.operation(principal, handle_id)

    def acknowledge_deployment_response(self, principal: Principal, handle_id: str) -> None:
        """Make a durable command dispatchable only after its HTTP response was sent."""
        now = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT d.action,d.status FROM deployment_commands d JOIN operations o ON o.handle_id=d.handle_id "
                "WHERE d.handle_id=? AND o.owner_scope=?", (handle_id, principal.owner_scope)).fetchone()
            if not row:
                connection.rollback()
                return
            changed = connection.execute(
                "UPDATE deployment_commands SET status='accepted',updated_at=? "
                "WHERE handle_id=? AND status='response_pending'", (now, handle_id)).rowcount
            if changed:
                self.store._append_public_event(connection, handle_id, "intermediate_reply",
                                                {"stage": "response_flushed", "action": row["action"]},
                                                principal.principal_id)
            connection.commit()

    def deployment_by_command_id(self, principal: Principal, command_id: str) -> dict[str, Any]:
        if not command_id:
            raise DomainFault(422, "COMMAND_ID_REQUIRED", "validation", "command_id is required")
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT d.handle_id FROM deployment_commands d JOIN operations o ON o.handle_id=d.handle_id "
                "WHERE d.command_id=? AND o.owner_scope=?", (command_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "DEPLOYMENT_COMMAND_NOT_FOUND", "not_found",
                              "Deployment command was not found")
        return self.store.operation(principal, row["handle_id"])

    def _deployment_restart_transition(self, principal: Principal, *,
                                       command_id: str | None = None,
                                       handle_id: str | None = None) -> dict[str, Any]:
        if not command_id and not handle_id:
            raise DomainFault(422, "VALIDATION_ERROR", "validation",
                              "A deployment command identity is required")
        with self.store.connect() as connection:
            if command_id:
                row = connection.execute(
                    "SELECT d.* FROM deployment_commands d JOIN operations o ON o.handle_id=d.handle_id "
                    "WHERE d.command_id=? AND o.owner_scope=?", (command_id, principal.owner_scope)).fetchone()
            else:
                row = connection.execute(
                    "SELECT d.* FROM deployment_commands d JOIN operations o ON o.handle_id=d.handle_id "
                    "WHERE d.handle_id=? AND o.owner_scope=?", (handle_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "DEPLOYMENT_COMMAND_NOT_FOUND", "not_found",
                              "Deployment command was not found")
        if row["action"] != "restart" or row["status"] != "completed" or not row["result_json"]:
            raise DomainFault(409, "DEPLOYMENT_TRANSITION_INCOMPLETE", "conflict",
                              "Deployment restart transition is not complete", retryable=True)
        try:
            transition = json.loads(row["result_json"])
            expected_fields = {
                "command_id", "action", "old_supervisor_pid", "new_supervisor_pid",
                "old_backend_pid", "new_backend_pid", "old_instance_nonce",
                "new_instance_nonce", "shutdown_requested_at", "old_backend_exited_at",
                "new_backend_ready_at", "old_backend_exit_confirmed",
                "deployment_id_before", "deployment_id_after",
                "deployment_version_before", "deployment_version_after",
                "recovered_operation_count", "recovered_checkpoint_count", "transition_hash",
            }
            preimage = {key: value for key, value in transition.items() if key != "transition_hash"}
            computed_hash = hashlib.sha256(json.dumps(
                preimage, ensure_ascii=False, sort_keys=True,
                separators=(",", ":")).encode("utf-8")).hexdigest()
            valid = (
                set(transition) == expected_fields
                and transition["command_id"] == row["command_id"]
                and transition["action"] == "restart"
                and all(type(transition[key]) is int and transition[key] > 0 for key in (
                    "old_supervisor_pid", "new_supervisor_pid",
                    "old_backend_pid", "new_backend_pid"))
                and transition["old_backend_pid"] != transition["new_backend_pid"]
                and all(isinstance(transition[key], str) and transition[key] for key in (
                    "old_instance_nonce", "new_instance_nonce", "shutdown_requested_at",
                    "old_backend_exited_at", "new_backend_ready_at",
                    "deployment_id_before", "deployment_id_after"))
                and transition["old_instance_nonce"] != transition["new_instance_nonce"]
                and transition["shutdown_requested_at"] <= transition["old_backend_exited_at"]
                <= transition["new_backend_ready_at"]
                and transition["old_backend_exit_confirmed"] is True
                and transition["deployment_id_before"] == transition["deployment_id_after"]
                and type(transition["deployment_version_before"]) is int
                and type(transition["deployment_version_after"]) is int
                and transition["deployment_version_after"] == transition["deployment_version_before"] + 1
                and all(type(transition[key]) is int and transition[key] >= 0 for key in (
                    "recovered_operation_count", "recovered_checkpoint_count"))
                and secrets.compare_digest(str(transition["transition_hash"]), computed_hash)
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            valid = False
        if not valid:
            raise DomainFault(503, "SUPERVISOR_PROVENANCE_UNAVAILABLE", "dependency",
                              "Supervisor restart provenance is invalid", retryable=True)
        return transition

    def deployment_restart_transition_by_command_id(
            self, principal: Principal, command_id: str) -> dict[str, Any]:
        return self._deployment_restart_transition(principal, command_id=command_id)

    def deployment_restart_transition_by_handle(
            self, principal: Principal, handle_id: str) -> dict[str, Any]:
        return self._deployment_restart_transition(principal, handle_id=handle_id)
