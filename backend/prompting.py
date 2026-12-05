from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from .domain import DomainFault, Principal, Store, scope_contains, utc_now


def _future_seconds(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


class PromptApplicationPort:
    """Versioned Prompt catalog/bindings plus trace-scoped transient overlays."""

    def __init__(self, store: Store):
        self.store = store
        with store.connect() as connection:
            connection.executescript("""
            CREATE TABLE IF NOT EXISTS prompt_catalog(
              prompt_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,name TEXT NOT NULL,kind TEXT NOT NULL,
              version INTEGER NOT NULL,status TEXT NOT NULL,content TEXT NOT NULL,content_hash TEXT NOT NULL,
              created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS prompt_versions(
              prompt_id TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,content TEXT NOT NULL,
              content_hash TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(prompt_id,version));
            CREATE TABLE IF NOT EXISTS prompt_bindings(
              binding_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,
              prompt_id TEXT NOT NULL,prompt_version INTEGER NOT NULL,target_scope TEXT NOT NULL,
              selector_json TEXT NOT NULL,priority INTEGER NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS prompt_binding_revisions(
              binding_id TEXT NOT NULL,version INTEGER NOT NULL,prompt_version INTEGER NOT NULL,status TEXT NOT NULL,
              reason TEXT,created_at TEXT NOT NULL,PRIMARY KEY(binding_id,version));
            CREATE TABLE IF NOT EXISTS prompt_overlays(
              overlay_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,trace_id TEXT NOT NULL,kind TEXT NOT NULL,
              version INTEGER NOT NULL,status TEXT NOT NULL,content TEXT NOT NULL,content_hash TEXT NOT NULL,
              tool_id TEXT,error_fingerprint TEXT,template_id TEXT NOT NULL,max_uses INTEGER NOT NULL,
              uses INTEGER NOT NULL,expires_at TEXT NOT NULL,created_at TEXT NOT NULL,revoked_at TEXT,
              tool_version INTEGER,error_class TEXT,source TEXT NOT NULL DEFAULT 'runtime',
              reason TEXT,ttl_seconds INTEGER NOT NULL DEFAULT 300,supersedes_ref TEXT,revoked_reason TEXT);
            CREATE INDEX IF NOT EXISTS idx_prompt_overlay_effective
              ON prompt_overlays(owner_scope,trace_id,tool_id,error_fingerprint,template_id,status);
            """)
            overlay_columns = {row[1] for row in connection.execute("PRAGMA table_info(prompt_overlays)")}
            for name, ddl in (
                ("tool_version", "INTEGER"), ("error_class", "TEXT"),
                ("source", "TEXT NOT NULL DEFAULT 'runtime'"), ("reason", "TEXT"),
                ("ttl_seconds", "INTEGER NOT NULL DEFAULT 300"), ("supersedes_ref", "TEXT"),
                ("revoked_reason", "TEXT"),
            ):
                if name not in overlay_columns:
                    connection.execute(f"ALTER TABLE prompt_overlays ADD COLUMN {name} {ddl}")

    @staticmethod
    def _view(row, include_content: bool = False) -> dict[str, Any]:
        view = {"id": row["prompt_id"], "name": row["name"], "kind": row["kind"],
                "version": row["version"], "status": row["status"],
                "fingerprint": row["content_hash"], "updated_at": row["updated_at"],
                "resource_kind": "catalog", "metadata_visibility": "可读安全元数据"}
        if include_content:
            view["content"] = row["content"]
        return view

    @staticmethod
    def _overlay_view(row, include_content: bool = False) -> dict[str, Any]:
        view = {"id": row["overlay_id"], "trace_id": row["trace_id"], "kind": row["kind"],
                "version": row["version"], "status": row["status"],
                "fingerprint": row["content_hash"], "tool_id": row["tool_id"],
                "error_fingerprint": row["error_fingerprint"], "template_id": row["template_id"],
                "max_uses": row["max_uses"], "uses": row["uses"],
                "expires_at": row["expires_at"], "created_at": row["created_at"],
                "revoked_at": row["revoked_at"], "operation_id": row["trace_id"],
                "tool_version": row["tool_version"], "error_class": row["error_class"],
                "source": row["source"], "reason": row["reason"],
                "ttl_seconds": row["ttl_seconds"], "scope": row["owner_scope"],
                "supersedes_ref": row["supersedes_ref"], "revoked_reason": row["revoked_reason"]}
        if include_content:
            view["content"] = row["content"]
        return view

    def create(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        definition = body.get("definition") if isinstance(body.get("definition"), dict) else body
        name, kind = definition.get("name"), definition.get("kind")
        content = body.get("content_write_only", body.get("content"))
        if body.get("expected_version", 0) != 0 or not isinstance(name, str) or not name.strip():
            raise DomainFault(422, "PROMPT_CREATE_INVALID", "validation", "Prompt definition is invalid")
        if kind not in {"runtime_static", "tool_policy", "recovery", "maintenance"}:
            raise DomainFault(422, "PROMPT_KIND_INVALID", "validation", "Prompt kind is not supported")
        if not isinstance(content, str) or not content.strip() or len(content) > 100_000:
            raise DomainFault(422, "PROMPT_CONTENT_INVALID", "validation", "Prompt content is empty or too large")
        prompt_id, now = f"prompt-{uuid.uuid4()}", utc_now()
        fingerprint = hashlib.sha256(content.encode("utf-8")).hexdigest()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO prompt_catalog VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (prompt_id, principal.owner_scope, name.strip(), kind, 1, "DRAFT",
                                content, fingerprint, now, now))
            connection.execute("INSERT INTO prompt_versions VALUES(?,?,?,?,?,?)",
                               (prompt_id, 1, "DRAFT", content, fingerprint, now))
            self.store._append_event(connection, f"prompt:{prompt_id}", "prompt.created",
                                     principal.principal_id, {"version": 1, "kind": kind,
                                                              "fingerprint": fingerprint})
            connection.commit()
        return self.get(principal, prompt_id)

    def list(self, principal: Principal) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            rows = connection.execute("SELECT * FROM prompt_catalog WHERE owner_scope=? ORDER BY name,prompt_id",
                                      (principal.owner_scope,)).fetchall()
        return [self._view(row) for row in rows]

    def get(self, principal: Principal, prompt_id: str, include_content: bool = False) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM prompt_catalog WHERE prompt_id=? AND owner_scope=?",
                                     (prompt_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "PROMPT_NOT_FOUND", "not_found", "Prompt was not found")
        return self._view(row, include_content)

    def update(self, principal: Principal, prompt_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = self.get(principal, prompt_id, include_content=True)
        expected, patch = body.get("expected_version"), body.get("patch") or {}
        if expected != current["version"] or not isinstance(patch, dict):
            raise DomainFault(409 if isinstance(expected, int) else 422, "PROMPT_VERSION_INVALID",
                              "conflict" if isinstance(expected, int) else "validation",
                              "Prompt version is stale or patch is invalid")
        content = body.get("content_write_only", patch.get("content", current["content"]))
        name = patch.get("name", current["name"])
        if not isinstance(content, str) or not content.strip() or len(content) > 100_000 or not isinstance(name, str):
            raise DomainFault(422, "PROMPT_PATCH_INVALID", "validation", "Prompt patch is invalid")
        version, fingerprint, now = expected + 1, hashlib.sha256(content.encode("utf-8")).hexdigest(), utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE prompt_catalog SET name=?,version=?,status='DRAFT',content=?,content_hash=?,updated_at=? "
                "WHERE prompt_id=? AND owner_scope=? AND version=?",
                (name.strip(), version, content, fingerprint, now, prompt_id, principal.owner_scope, expected)).rowcount
            if not changed:
                connection.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Prompt version is stale")
            connection.execute("INSERT INTO prompt_versions VALUES(?,?,?,?,?,?)",
                               (prompt_id, version, "DRAFT", content, fingerprint, now))
            self.store._append_event(connection, f"prompt:{prompt_id}", "prompt.updated",
                                     principal.principal_id, {"version": version, "fingerprint": fingerprint})
            connection.commit()
        return self.get(principal, prompt_id)

    def validate(self, principal: Principal, prompt_id: str, expected_version: int) -> dict[str, Any]:
        current = self.get(principal, prompt_id, include_content=True)
        if current["version"] != expected_version:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Prompt version is stale")
        diagnostics = {"valid": bool(current["content"].strip()), "length": len(current["content"])}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE prompt_catalog SET status='VALIDATED',updated_at=? WHERE prompt_id=?",
                               (utc_now(), prompt_id))
            connection.execute("UPDATE prompt_versions SET status='VALIDATED' WHERE prompt_id=? AND version=?",
                               (prompt_id, expected_version))
            self.store._append_event(connection, f"prompt:{prompt_id}", "prompt.validated",
                                     principal.principal_id, {"version": expected_version,
                                                              "fingerprint": current["fingerprint"],
                                                              "diagnostics": diagnostics})
            connection.commit()
        return self.get(principal, prompt_id)

    def publish(self, principal: Principal, prompt_id: str, expected_version: int) -> dict[str, Any]:
        current = self.get(principal, prompt_id, include_content=True)
        if current["version"] != expected_version or current["status"] != "VALIDATED":
            raise DomainFault(409, "PROMPT_NOT_VALIDATED", "conflict", "Validated Prompt version is required")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE prompt_catalog SET status='PUBLISHED',updated_at=? WHERE prompt_id=?",
                               (utc_now(), prompt_id))
            connection.execute("UPDATE prompt_versions SET status='PUBLISHED' WHERE prompt_id=? AND version=?",
                               (prompt_id, expected_version))
            self.store._append_event(connection, f"prompt:{prompt_id}", "prompt.published",
                                     principal.principal_id, {"version": expected_version,
                                                              "fingerprint": current["fingerprint"]})
            connection.commit()
        return self.get(principal, prompt_id)

    def binding_create(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        prompt_id, prompt_version, target_scope = body.get("prompt_id"), body.get("prompt_version"), body.get("target_scope")
        if body.get("expected_version") != 0 or not isinstance(prompt_id, str) or not isinstance(prompt_version, int):
            raise DomainFault(422, "PROMPT_BINDING_INVALID", "validation", "Prompt binding fields are invalid")
        if not isinstance(target_scope, str) or not scope_contains(principal.owner_scope, target_scope):
            raise DomainFault(403, "PROMPT_BINDING_SCOPE_DENIED", "authorization", "Binding target Scope is denied")
        with self.store.connect() as connection:
            prompt = connection.execute("SELECT 1 FROM prompt_versions WHERE prompt_id=? AND version=? AND status='PUBLISHED'",
                                        (prompt_id, prompt_version)).fetchone()
        if not prompt:
            raise DomainFault(409, "PROMPT_VERSION_NOT_PUBLISHED", "conflict", "Binding requires a published Prompt version")
        binding_id, now = f"prompt-binding-{uuid.uuid4()}", utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO prompt_bindings VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                               (binding_id, principal.owner_scope, 1, "DRAFT", prompt_id, prompt_version,
                                target_scope, json.dumps(body.get("selector") or {}, ensure_ascii=False),
                                int(body.get("priority", 0)), now, now))
            connection.execute("INSERT INTO prompt_binding_revisions VALUES(?,?,?,?,?,?)",
                               (binding_id, 1, prompt_version, "DRAFT", "created", now))
            self.store._append_event(connection, f"prompt-binding:{binding_id}", "prompt.binding_created",
                                     principal.principal_id, {"prompt_id": prompt_id, "prompt_version": prompt_version,
                                                              "target_scope": target_scope, "version": 1})
            connection.commit()
        return self.binding_get(principal, binding_id)

    def binding_get(self, principal: Principal, binding_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM prompt_bindings WHERE binding_id=? AND owner_scope=?",
                                     (binding_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "PROMPT_BINDING_NOT_FOUND", "not_found", "Prompt binding was not found")
        return {"id": row["binding_id"], "version": row["version"], "status": row["status"],
                "data": {"prompt_id": row["prompt_id"], "prompt_version": row["prompt_version"],
                         "target_scope": row["target_scope"], "selector": json.loads(row["selector_json"]),
                         "priority": row["priority"]}, "updated_at": row["updated_at"]}

    def binding_list(self, principal: Principal, target_scope: str | None = None) -> list[dict[str, Any]]:
        query, parameters = "SELECT binding_id FROM prompt_bindings WHERE owner_scope=?", [principal.owner_scope]
        if target_scope:
            query += " AND target_scope=?"; parameters.append(target_scope)
        query += " ORDER BY priority DESC,binding_id"
        with self.store.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self.binding_get(principal, row["binding_id"]) for row in rows]

    def binding_activate(self, principal: Principal, binding_id: str, expected_version: int) -> dict[str, Any]:
        current = self.binding_get(principal, binding_id)
        if current["version"] != expected_version:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Prompt binding version is stale")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE prompt_bindings SET version=version+1,status='ACTIVE',updated_at=? "
                               "WHERE binding_id=? AND owner_scope=? AND version=?",
                               (utc_now(), binding_id, principal.owner_scope, expected_version))
            connection.execute("INSERT INTO prompt_binding_revisions VALUES(?,?,?,?,?,?)",
                               (binding_id, expected_version + 1, current["data"]["prompt_version"],
                                "ACTIVE", "activated", utc_now()))
            self.store._append_event(connection, f"prompt-binding:{binding_id}", "prompt.binding_activated",
                                     principal.principal_id, {"version": expected_version + 1,
                                                              "prompt_version": current["data"]["prompt_version"]})
            connection.commit()
        return self.binding_get(principal, binding_id)

    def binding_rollback(self, principal: Principal, binding_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = self.binding_get(principal, binding_id)
        expected, target = body.get("expected_version"), body.get("target_prompt_version")
        if expected != current["version"] or not isinstance(target, int):
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Prompt binding rollback is invalid")
        with self.store.connect() as connection:
            prompt = connection.execute("SELECT 1 FROM prompt_versions WHERE prompt_id=? AND version=? AND status='PUBLISHED'",
                                        (current["data"]["prompt_id"], target)).fetchone()
        if not prompt:
            raise DomainFault(409, "PROMPT_VERSION_NOT_PUBLISHED", "conflict", "Rollback target is not published")
        reason, now = str(body.get("reason") or "operator_rollback"), utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE prompt_bindings SET version=version+1,status='ACTIVE',prompt_version=?,updated_at=? "
                               "WHERE binding_id=? AND owner_scope=? AND version=?",
                               (target, now, binding_id, principal.owner_scope, expected))
            connection.execute("INSERT INTO prompt_binding_revisions VALUES(?,?,?,?,?,?)",
                               (binding_id, expected + 1, target, "ACTIVE", reason, now))
            self.store._append_event(connection, f"prompt-binding:{binding_id}", "prompt.binding_rolled_back",
                                     principal.principal_id, {"version": expected + 1,
                                                              "from_prompt_version": current["data"]["prompt_version"],
                                                              "target_prompt_version": target, "reason": reason})
            connection.commit()
        return self.binding_get(principal, binding_id)

    def create_overlay(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        trace_id, kind = body.get("trace_id"), body.get("kind", "error_repair")
        tool_id, error_fingerprint = body.get("tool_id"), body.get("error_fingerprint")
        template_id = body.get("template_id") or "runtime.inline-repair.v1"
        ttl, max_uses = body.get("ttl_seconds", 300), body.get("max_uses", 1)
        tool_version = body.get("tool_version")
        error_class = body.get("error_class")
        source = str(body.get("source") or "operator")
        reason = str(body.get("reason") or "") or None
        supersedes_ref = body.get("supersedes_ref")
        content = body.get("content")
        if content is None and isinstance(body.get("reason"), str):
            content = json.dumps({"reason": body["reason"], "template_id": template_id}, ensure_ascii=False)
        if not isinstance(trace_id, str) or not trace_id or kind not in {"error_repair", "constraint", "runtime_hint"}:
            raise DomainFault(422, "PROMPT_OVERLAY_INVALID", "validation", "Overlay trace and kind are invalid")
        if not isinstance(content, str) or not content.strip() or len(content) > 20_000:
            raise DomainFault(422, "PROMPT_OVERLAY_CONTENT_INVALID", "validation", "Overlay content is invalid")
        if not isinstance(ttl, int) or not 1 <= ttl <= 86400 or not isinstance(max_uses, int) or not 1 <= max_uses <= 16:
            raise DomainFault(422, "PROMPT_OVERLAY_TTL_INVALID", "validation", "Overlay TTL/uses are invalid")
        with self.store.connect() as connection:
            operation = connection.execute("SELECT owner_scope FROM operations WHERE handle_id=?", (trace_id,)).fetchone()
        if not operation or not scope_contains(principal.owner_scope, operation["owner_scope"]):
            raise DomainFault(404, "PROMPT_OVERLAY_TRACE_NOT_FOUND", "not_found", "Overlay trace was not found")
        overlay_id, now = f"prompt-overlay-{uuid.uuid4()}", utc_now()
        fingerprint = hashlib.sha256(content.encode("utf-8")).hexdigest()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM prompt_overlays WHERE owner_scope=? AND trace_id=? "
                "AND COALESCE(tool_id,'')=COALESCE(?, '') AND COALESCE(error_fingerprint,'')=COALESCE(?, '') "
                "AND template_id=? AND status IN ('PENDING','APPLIED') AND expires_at>?",
                (principal.owner_scope, trace_id, tool_id, error_fingerprint, template_id, now)).fetchone()
            if existing:
                connection.rollback(); return self._overlay_view(existing, include_content=True)
            connection.execute("INSERT INTO prompt_overlays "
                               "(overlay_id,owner_scope,trace_id,kind,version,status,content,content_hash,tool_id,"
                               "error_fingerprint,template_id,max_uses,uses,expires_at,created_at,revoked_at,"
                               "tool_version,error_class,source,reason,ttl_seconds,supersedes_ref,revoked_reason) "
                               "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,NULL)",
                               (overlay_id, principal.owner_scope, trace_id, kind, 1, "PENDING", content,
                                fingerprint, tool_id, error_fingerprint, template_id, max_uses, 0,
                                _future_seconds(ttl), now, tool_version, error_class, source, reason,
                                ttl, supersedes_ref))
            self.store._append_event(connection, f"chain:{trace_id}", "prompt.overlay_injected",
                                     principal.principal_id, {"overlay_id": overlay_id, "kind": kind,
                                                              "fingerprint": fingerprint, "ttl_seconds": ttl,
                                                              "tool_id": tool_id,
                                                              "error_fingerprint": error_fingerprint,
                                                              "template_id": template_id, "max_uses": max_uses},
                                     correlation_id=trace_id)
            connection.commit()
        return self.overlay_get(principal, overlay_id, include_content=False)

    def inject_runtime_overlay(self, principal: Principal, trace_id: str, kind: str,
                               payload: dict[str, Any], ttl_seconds: int = 300) -> str:
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        view = self.create_overlay(principal, {"trace_id": trace_id, "kind": kind,
            "content": json.dumps(payload, ensure_ascii=False, sort_keys=True), "ttl_seconds": ttl_seconds,
            "tool_id": payload.get("tool_id"), "error_fingerprint": payload.get("failure_signature"),
            "tool_version": payload.get("tool_version", 1),
            "error_class": error.get("error_class"), "source": "runtime_tool_failure",
            "reason": error.get("code") or "tool_failure",
            "template_id": f"repair.{error.get('error_class') or error.get('code') or 'generic'}.v1",
            "max_uses": 2})
        return view["id"]

    def apply_overlay(self, principal: Principal, overlay_id: str) -> dict[str, Any]:
        current = self.overlay_get(principal, overlay_id, include_content=False)
        if current["status"] not in {"PENDING", "APPLIED"} or current["uses"] >= current["max_uses"]:
            return current
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE prompt_overlays SET status='APPLIED',uses=uses+1,version=version+1 "
                               "WHERE overlay_id=? AND owner_scope=? AND status IN ('PENDING','APPLIED') AND uses<max_uses",
                               (overlay_id, principal.owner_scope))
            self.store._append_event(connection, f"chain:{current['trace_id']}", "prompt.overlay_applied",
                                     principal.principal_id, {"overlay_id": overlay_id,
                                                              "fingerprint": current["fingerprint"],
                                                              "use": current["uses"] + 1,
                                                              "max_uses": current["max_uses"]},
                                     correlation_id=current["trace_id"])
            connection.commit()
        return self.overlay_get(principal, overlay_id, include_content=False)

    def overlay_get(self, principal: Principal, overlay_id: str,
                    include_content: bool = False) -> dict[str, Any]:
        self.expire_overlays()
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM prompt_overlays WHERE overlay_id=? AND owner_scope=?",
                                     (overlay_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "PROMPT_OVERLAY_NOT_FOUND", "not_found", "Prompt overlay was not found")
        return self._overlay_view(row, include_content)

    def overlays(self, principal: Principal, trace_id: str | None = None,
                 include_content: bool = False) -> list[dict[str, Any]]:
        self.expire_overlays()
        query, parameters = "SELECT * FROM prompt_overlays WHERE owner_scope=?", [principal.owner_scope]
        if trace_id:
            query += " AND trace_id=?"; parameters.append(trace_id)
        query += " ORDER BY created_at"
        with self.store.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._overlay_view(row, include_content) for row in rows]

    def revoke_overlay(self, principal: Principal, overlay_id: str,
                       expected_version: int | None = None, reason: str = "operator_revoke") -> dict[str, Any]:
        current = self.overlay_get(principal, overlay_id)
        if expected_version is None or current["version"] != expected_version:
            raise DomainFault(409 if isinstance(expected_version, int) else 422,
                              "PROMPT_OVERLAY_VERSION_CONFLICT",
                              "conflict" if isinstance(expected_version, int) else "validation",
                              "Overlay expected_version is missing or stale")
        if current["status"] in {"PENDING", "APPLIED"}:
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("UPDATE prompt_overlays SET status='REVOKED',version=version+1,revoked_at=?,"
                                   "revoked_reason=? "
                                   "WHERE overlay_id=? AND owner_scope=? AND status IN ('PENDING','APPLIED')",
                                   (utc_now(), reason, overlay_id, principal.owner_scope))
                self.store._append_event(connection, f"chain:{current['trace_id']}", "prompt.overlay_revoked",
                                         principal.principal_id, {"overlay_id": overlay_id,
                                                                  "fingerprint": current["fingerprint"],
                                                                  "reason": reason},
                                         correlation_id=current["trace_id"])
                connection.commit()
        return self.overlay_get(principal, overlay_id)

    def revoke_runtime_overlay(self, principal: Principal, overlay_id: str,
                               reason: str = "repair_succeeded") -> dict[str, Any]:
        current = self.overlay_get(principal, overlay_id)
        return self.revoke_overlay(principal, overlay_id, current["version"], reason)

    def expire_overlays(self) -> int:
        now = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute("SELECT overlay_id,trace_id,content_hash FROM prompt_overlays "
                                      "WHERE status IN ('PENDING','APPLIED') AND expires_at<=?", (now,)).fetchall()
            for row in rows:
                connection.execute("UPDATE prompt_overlays SET status='EXPIRED',version=version+1,revoked_at=? "
                                   "WHERE overlay_id=? AND status IN ('PENDING','APPLIED')", (now, row["overlay_id"]))
                self.store._append_event(connection, f"chain:{row['trace_id']}", "prompt.overlay_expired",
                                         "system:prompt", {"overlay_id": row["overlay_id"],
                                                            "fingerprint": row["content_hash"]},
                                         correlation_id=row["trace_id"])
            connection.commit()
        return len(rows)

    def runtime_layers(self, principal: Principal, trace_id: str) -> list[dict[str, str]]:
        self.expire_overlays()
        with self.store.connect() as connection:
            manifest_row = connection.execute(
                "SELECT manifest_json FROM context_manifests WHERE handle_id=? AND owner_scope=?",
                (trace_id, principal.owner_scope)).fetchone()
            target_scope = principal.owner_scope
            if manifest_row:
                manifest = json.loads(manifest_row["manifest_json"])
                if isinstance(manifest.get("scope"), str):
                    target_scope = manifest["scope"]
            static_rows = connection.execute(
                "SELECT DISTINCT c.prompt_id,c.kind,c.version,c.content,c.content_hash FROM prompt_catalog c "
                "JOIN prompt_bindings b ON b.prompt_id=c.prompt_id AND b.prompt_version=c.version "
                "WHERE c.owner_scope=? AND c.status='PUBLISHED' AND c.kind IN ('runtime_static','tool_policy','recovery') "
                "AND b.status='ACTIVE' AND (?=b.target_scope OR ? LIKE b.target_scope||'/%') "
                "ORDER BY b.priority DESC,c.kind,c.prompt_id",
                (principal.owner_scope, target_scope, target_scope)).fetchall()
            overlay_rows = connection.execute(
                "SELECT overlay_id,kind,version,content,content_hash FROM prompt_overlays "
                "WHERE owner_scope=? AND trace_id=? AND status IN ('PENDING','APPLIED') "
                "AND uses<max_uses AND expires_at>? "
                "ORDER BY created_at", (principal.owner_scope, trace_id, utc_now())).fetchall()
        if overlay_rows:
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                for row in overlay_rows:
                    current = connection.execute(
                        "SELECT status,uses,max_uses,trace_id,content_hash FROM prompt_overlays WHERE overlay_id=?",
                        (row["overlay_id"],)).fetchone()
                    if not current or current["status"] not in {"PENDING", "APPLIED"}:
                        continue
                    used = int(current["uses"]) + 1
                    status = "CONSUMED" if used >= int(current["max_uses"]) else "APPLIED"
                    connection.execute(
                        "UPDATE prompt_overlays SET status=?,uses=?,version=version+1 WHERE overlay_id=?",
                        (status, used, row["overlay_id"]))
                    self.store._append_event(connection, f"chain:{trace_id}", "prompt.overlay_applied",
                                             principal.principal_id,
                                             {"overlay_id": row["overlay_id"], "fingerprint": row["content_hash"],
                                              "use": used, "max_uses": current["max_uses"]},
                                             correlation_id=trace_id)
                    if status == "CONSUMED":
                        self.store._append_event(connection, f"chain:{trace_id}", "prompt.overlay_consumed",
                                                 principal.principal_id,
                                                 {"overlay_id": row["overlay_id"],
                                                  "fingerprint": row["content_hash"], "uses": used},
                                                 correlation_id=trace_id)
                connection.commit()
        return ([{"source": f"prompt:{row['prompt_id']}@{row['version']}", "kind": row["kind"],
                  "content": row["content"], "fingerprint": row["content_hash"]} for row in static_rows] +
                [{"source": f"overlay:{row['overlay_id']}@{row['version']}", "kind": row["kind"],
                  "content": row["content"], "fingerprint": row["content_hash"]} for row in overlay_rows])
