from __future__ import annotations

import difflib
from contextlib import nullcontext
import hashlib
import json
import os
import re
import secrets
import threading
from pathlib import Path
from typing import Any, Iterable

from .domain import DomainFault, Principal, Runtime, Store, future, new_id, utc_now
from .execution import ToolDispatcher


_TERMINAL = {"completed", "failed", "canceled", "unknown"}
_PROMPT_KEYS = {
    "system_prompt", "prompt", "promptfragment", "prompt_fragment", "hidden_prompt",
    "hidden_instruction", "instructions", "messages",
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


from .input_control import trim_incomplete_provider_tail as _trim_incomplete_provider_tail


def _strip_legacy_reasoning_tool_units(
        messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Remove complete legacy tool units that cannot satisfy Provider reasoning-state replay."""
    prepared: list[dict[str, Any]] = []
    removed = 0
    index = 0
    while index < len(messages):
        message = messages[index]
        calls = message.get("tool_calls") if message.get("role") == "assistant" else None
        if calls and not isinstance(message.get("reasoning_content"), str):
            call_ids = [str(item.get("id") or "") for item in calls]
            cursor = index + 1
            observed: list[str] = []
            while cursor < len(messages) and messages[cursor].get("role") == "tool":
                observed.append(str(messages[cursor].get("tool_call_id") or ""))
                cursor += 1
            if observed == call_ids:
                removed += cursor - index
                index = cursor
                continue
        if message.get("role") == "assistant" and not isinstance(
                message.get("reasoning_content"), str):
            removed += 1
            index += 1
            continue
        prepared.append(message)
        index += 1
    return prepared, removed


def _redact(value: Any) -> Any:
    """A deny-by-default DTO scrubber for local public workflow data."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in _PROMPT_KEYS or "system_prompt" in normalized or "prompt_fragment" in normalized:
                continue
            result[str(key)] = _redact(item)
        return result
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def existing_conversation_workspace(connection, *, data_dir: Path, owner_scope: str,
                                    conversation_id: str) -> dict[str, str] | None:
    """Read the local owner's exact existing per-conversation project; never create/select one."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_conversation_accounts'").fetchone() is None:
        return None
    root = (data_dir / "projects" / "conversations" / conversation_id).resolve()
    row = connection.execute(
        "SELECT p.project_id FROM local_conversation_accounts c "
        "JOIN local_workspace_identities i ON i.identity_id=c.identity_id AND i.owner_scope=c.owner_scope "
        "JOIN local_project_bindings p ON p.identity_id=c.identity_id AND p.owner_scope=c.owner_scope "
        "WHERE c.conversation_id=? AND c.owner_scope=? AND i.status='ACTIVE' "
        "AND p.status='ACTIVE' AND p.root_canonical=?",
        (conversation_id, owner_scope, str(root))).fetchone()
    return None if row is None else {"project_id": row["project_id"], "workspace_scope": row["project_id"]}


def enqueue_accepted_communication(store, principal, handle_id, window, connection):
    """Join the input CAS using the existing local queue and accepted source."""
    if not connection.in_transaction:
        raise ValueError('Original communication transaction is required')
    from .runtime_ownership import assert_current
    assert_current(store, connection, handle_id, epoch=window['activation_epoch'])
    existing = connection.execute('SELECT queue_id FROM local_message_queue WHERE owner_scope=? AND handle_id=?',
                                   (principal.owner_scope, handle_id)).fetchone()
    if existing:
        return existing[0]
    proof, conversation_id = window['accepted_source'], window['binding']['conversation_id']
    queue_id, now = new_id('queue'), utc_now()
    position = connection.execute("SELECT COALESCE(MAX(position),0)+1 FROM local_message_queue WHERE owner_scope=? AND conversation_id=? AND status IN ('QUEUED','DISPATCHING')",
                                  (principal.owner_scope, conversation_id)).fetchone()[0]
    connection.execute('INSERT INTO local_message_queue '
        '(queue_id,owner_scope,conversation_id,version,position,status,message,attachments_json,handle_id,created_at,updated_at,attempt) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,0)', (queue_id, principal.owner_scope, conversation_id, 0, position,
            'QUEUED', proof['message'], json.dumps(proof['attachments']), handle_id, now, now))
    connection.execute("UPDATE operations SET status='waiting',updated_at=? WHERE handle_id=? AND owner_scope=?",
                       (now, handle_id, principal.owner_scope))
    store._append_event(connection, 'local-queue:' + conversation_id, 'local.message_queued', principal.principal_id,
                        {'queue_id': queue_id, 'position': position, 'source_handle_id': handle_id,
                         'attachment_count': len(proof['attachments'])})
    return queue_id


class LocalAgentApplicationPort:
    """Operator-only local workbench port.

    Workspace identities are labels and scoped project containers. They never
    mint or replace an authenticated Principal. Every query is still bounded
    by the caller's authoritative ``owner_scope``.
    """

    def __init__(self, store: Store, dispatcher: ToolDispatcher, runtime: Runtime,
                 allowed_roots: Iterable[Path | str] | None = None,
                 dialogue_context: Any | None = None):
        self.store, self.dispatcher, self.runtime = store, dispatcher, runtime
        runtime.local_agent_port = self
        helper_owner = getattr(dispatcher, "helpers", None)
        if callable(getattr(helper_owner, "bind_execution_control", None)):
            helper_owner.bind_execution_control(self)
        # Optional CMP-01 spec-port facade. Shared composition remains WP-06-owned.
        self._dialogue_context = dialogue_context
        configured = list(allowed_roots or [])
        configured.extend(item for item in os.environ.get("AFV2_LOCAL_WORKSPACE_ALLOWED_ROOTS", "").split(";") if item)
        self.temporary_project_root = self.store.data_dir / "projects" / "conversations"
        self.temporary_project_root.mkdir(parents=True, exist_ok=True)
        configured.append(self.temporary_project_root)
        self.allowed_roots = self._canonical_roots(configured)
        self._run_lock = threading.Lock()
        self._run_threads: set[str] = set()
        self._initialize()
        self.runtime.add_terminal_observer(self._queue_operation_terminal)

    @staticmethod
    def _canonical_roots(values: Iterable[Path | str]) -> tuple[Path, ...]:
        roots: list[Path] = []
        for value in values:
            try:
                root = Path(value).expanduser().resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if root.is_dir() and root not in roots:
                roots.append(root)
        return tuple(roots)

    def _initialize(self) -> None:
        with self.store.connect() as connection:
            connection.executescript("""
            CREATE TABLE IF NOT EXISTS local_workspace_identities(
              identity_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,alias TEXT NOT NULL,
              workspace_scope TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,
              created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
              UNIQUE(owner_scope,alias));
            CREATE TABLE IF NOT EXISTS local_workspace_selection(
              owner_scope TEXT NOT NULL,principal_id TEXT NOT NULL,identity_id TEXT NOT NULL,
              selected_at TEXT NOT NULL,PRIMARY KEY(owner_scope,principal_id));
            CREATE TABLE IF NOT EXISTS local_conversation_accounts(
              conversation_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,identity_id TEXT NOT NULL,
              created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS local_conversation_artifacts(
              conversation_id TEXT NOT NULL,artifact_id TEXT NOT NULL,owner_scope TEXT NOT NULL,
              role TEXT NOT NULL,created_at TEXT NOT NULL,
              PRIMARY KEY(conversation_id,artifact_id));
            CREATE TABLE IF NOT EXISTS local_account_memories(
              identity_id TEXT NOT NULL,memory_id TEXT NOT NULL,owner_scope TEXT NOT NULL,
              created_at TEXT NOT NULL,PRIMARY KEY(identity_id,memory_id));
            CREATE TABLE IF NOT EXISTS local_allowed_roots(
              owner_scope TEXT NOT NULL,root_canonical TEXT NOT NULL,root_fingerprint TEXT NOT NULL,
              source TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(owner_scope,root_canonical));
            CREATE TABLE IF NOT EXISTS local_project_bindings(
              project_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,identity_id TEXT NOT NULL,
              name TEXT NOT NULL,root_canonical TEXT NOT NULL,allow_root TEXT NOT NULL,
              root_fingerprint TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,
              baseline_id TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
              UNIQUE(owner_scope,identity_id,root_canonical));
            CREATE TABLE IF NOT EXISTS local_project_baseline_files(
              baseline_id TEXT NOT NULL,relative_path TEXT NOT NULL,sha256 TEXT NOT NULL,
              size INTEGER NOT NULL,text_content TEXT,PRIMARY KEY(baseline_id,relative_path));
            CREATE TABLE IF NOT EXISTS local_project_runs(
              handle_id TEXT PRIMARY KEY,project_id TEXT NOT NULL,owner_scope TEXT NOT NULL,
              principal_json TEXT NOT NULL,idempotency_key TEXT NOT NULL,payload_hash TEXT NOT NULL,
              arguments_json TEXT NOT NULL,status TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
              UNIQUE(owner_scope,project_id,idempotency_key));
            CREATE TABLE IF NOT EXISTS local_agent_messages(
              message_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,conversation_id TEXT NOT NULL,
              handle_id TEXT,client_message_id TEXT,role TEXT NOT NULL,content TEXT NOT NULL,
              attachments_json TEXT NOT NULL,created_at TEXT NOT NULL,
              UNIQUE(owner_scope,client_message_id));
            CREATE TABLE IF NOT EXISTS local_message_queue(
              queue_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,conversation_id TEXT NOT NULL,
              version INTEGER NOT NULL,position INTEGER NOT NULL,status TEXT NOT NULL,
              message TEXT NOT NULL,attachments_json TEXT NOT NULL,handle_id TEXT,
              created_at TEXT NOT NULL,updated_at TEXT NOT NULL,attempt INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS local_queue_attempts(
              queue_id TEXT NOT NULL,attempt INTEGER NOT NULL,handle_id TEXT,status TEXT NOT NULL,
              error_json TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
              PRIMARY KEY(queue_id,attempt),UNIQUE(handle_id));
            CREATE TABLE IF NOT EXISTS local_operation_resource_fences(
              handle_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,activation_epoch INTEGER NOT NULL,
              fence_json TEXT NOT NULL,committed_at TEXT NOT NULL);
            """)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(local_message_queue)")}
            if "attempt" not in columns:
                connection.execute("ALTER TABLE local_message_queue ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0")
            connection.execute(
                "INSERT OR IGNORE INTO local_conversation_artifacts "
                "SELECT o.conversation_id,a.artifact_id,o.owner_scope,'operation_output',a.created_at "
                "FROM artifact_projection a JOIN operations o "
                "ON a.parent_ref='operation:'||o.handle_id "
                "WHERE o.conversation_id IS NOT NULL AND a.owner_scope=o.owner_scope")

    @staticmethod
    def _operator(principal: Principal) -> None:
        if not principal.is_operator:
            raise DomainFault(403, "LOCAL_OPERATOR_REQUIRED", "authorization",
                              "Local workspace administration requires the operator Principal")

    @staticmethod
    def _identity_view(row, selected: bool = False) -> dict[str, Any]:
        return {
            "id": row["identity_id"], "alias": row["alias"], "version": row["version"],
            "status": row["status"], "selected": selected,
            "workspace_scope": row["workspace_scope"], "auth_scope": row["owner_scope"],
            "identity_kind": "operator_workspace_view",
            "security_note": "This view does not create or replace an authenticated Principal.",
        }

    def identity_create(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        self._operator(principal)
        alias = body.get("alias")
        if not isinstance(alias, str) or not alias.strip() or len(alias.strip()) > 80:
            raise DomainFault(422, "LOCAL_ALIAS_INVALID", "validation", "A bounded workspace alias is required")
        identity_id, now = new_id("local-workspace"), utc_now()
        workspace_scope = f"{principal.owner_scope}/local-workspace/{identity_id}"
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("INSERT INTO local_workspace_identities VALUES(?,?,?,?,?,?,?,?)",
                                   (identity_id, principal.owner_scope, alias.strip(), workspace_scope,
                                    0, "ACTIVE", now, now))
            except Exception as exc:
                connection.rollback()
                if type(exc).__name__ == "IntegrityError":
                    raise DomainFault(409, "LOCAL_ALIAS_CONFLICT", "conflict",
                                      "The workspace alias already exists in this owner scope") from None
                raise
            existing = connection.execute(
                "SELECT identity_id FROM local_workspace_selection WHERE owner_scope=? AND principal_id=?",
                (principal.owner_scope, principal.principal_id)).fetchone()
            if not existing:
                connection.execute("INSERT INTO local_workspace_selection VALUES(?,?,?,?)",
                                   (principal.owner_scope, principal.principal_id, identity_id, now))
            self.store._append_event(connection, f"local-workspace:{identity_id}", "local.workspace_created",
                                     principal.principal_id,
                                     {"identity_id": identity_id, "workspace_scope": workspace_scope})
            connection.commit()
        return next(item for item in self.identity_list(principal) if item["id"] == identity_id)

    def identity_list(self, principal: Principal) -> list[dict[str, Any]]:
        self._operator(principal)
        with self.store.connect() as connection:
            selected = connection.execute(
                "SELECT identity_id FROM local_workspace_selection WHERE owner_scope=? AND principal_id=?",
                (principal.owner_scope, principal.principal_id)).fetchone()
            rows = connection.execute(
                "SELECT * FROM local_workspace_identities WHERE owner_scope=? AND status='ACTIVE' ORDER BY created_at",
                (principal.owner_scope,)).fetchall()
        selected_id = selected["identity_id"] if selected else None
        return [self._identity_view(row, row["identity_id"] == selected_id) for row in rows]

    def identity_switch(self, principal: Principal, identity_id: str, expected_version: int) -> dict[str, Any]:
        self._operator(principal)
        if not isinstance(expected_version, int):
            raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM local_workspace_identities WHERE identity_id=? AND owner_scope=? AND status='ACTIVE'",
                (identity_id, principal.owner_scope)).fetchone()
            if not row:
                connection.rollback(); raise DomainFault(404, "LOCAL_WORKSPACE_NOT_FOUND", "not_found",
                                                         "Workspace identity was not found")
            if row["version"] != expected_version:
                connection.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                                         "Workspace identity version is stale")
            connection.execute(
                "INSERT INTO local_workspace_selection VALUES(?,?,?,?) ON CONFLICT(owner_scope,principal_id) "
                "DO UPDATE SET identity_id=excluded.identity_id,selected_at=excluded.selected_at",
                (principal.owner_scope, principal.principal_id, identity_id, utc_now()))
            self.store._append_event(connection, f"local-workspace:{identity_id}", "local.workspace_selected",
                                     principal.principal_id, {"identity_id": identity_id})
            connection.commit()
        return next(item for item in self.identity_list(principal) if item["id"] == identity_id)

    def _roots_for(self, principal: Principal) -> tuple[Path, ...]:
        self._operator(principal)
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT root_canonical FROM local_allowed_roots WHERE owner_scope=? ORDER BY created_at",
                (principal.owner_scope,)).fetchall()
        return self._canonical_roots([*self.allowed_roots, *(row["root_canonical"] for row in rows)])

    def allowed_root_views(self, principal: Principal) -> list[dict[str, str]]:
        roots = self._roots_for(principal)
        with self.store.connect() as connection:
            selected = {row["root_canonical"]: row["source"] for row in connection.execute(
                "SELECT root_canonical,source FROM local_allowed_roots WHERE owner_scope=?",
                (principal.owner_scope,)).fetchall()}
        return [{"id": _sha256(str(root).encode("utf-8"))[:20], "path": str(root),
                 "source": selected.get(str(root), "temporary_project_root"
                                        if root == self.temporary_project_root.resolve()
                                        else "deployment_allowlist")}
                for root in roots]

    def allow_root_add(self, principal: Principal, body: dict[str, Any]) -> dict[str, str]:
        """Persist an exact directory explicitly selected by the local operator."""
        self._operator(principal)
        requested = body.get("path")
        if not isinstance(requested, str) or not requested.strip():
            raise DomainFault(422, "ALLOW_ROOT_REQUIRED", "validation", "A directory path is required")
        try:
            root = Path(requested).expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            raise DomainFault(404, "ALLOW_ROOT_NOT_FOUND", "not_found", "The selected directory was not found") from None
        if not root.is_dir() or root.parent == root:
            raise DomainFault(422, "ALLOW_ROOT_INVALID", "validation",
                              "The allow root must be a concrete directory, not a filesystem root")
        if self._is_link(root):
            raise DomainFault(403, "ALLOW_ROOT_LINK_DENIED", "authorization",
                              "A symlink or junction cannot be registered as an allow root")
        fingerprint = _sha256((str(root) + "\0" + principal.owner_scope).encode("utf-8"))
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT OR IGNORE INTO local_allowed_roots VALUES(?,?,?,?,?)",
                               (principal.owner_scope, str(root), fingerprint, "operator_selection", utc_now()))
            self.store._append_event(connection, f"local-allow-root:{fingerprint}", "local.allow_root_selected",
                                     principal.principal_id, {"root_fingerprint": fingerprint})
            connection.commit()
        return next(item for item in self.allowed_root_views(principal) if item["path"] == str(root))

    def allow_root_remove(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        """Revoke an explicitly selected root without weakening built-in roots."""
        self._operator(principal)
        requested, root_id = body.get("path"), body.get("root_id")
        if not isinstance(requested, str) or not requested.strip() or not isinstance(root_id, str) or not root_id:
            raise DomainFault(422, "ALLOW_ROOT_NOT_SELECTED", "validation",
                              "path and root_id are required")
        try:
            root = Path(requested).expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            raise DomainFault(404, "ALLOW_ROOT_NOT_SELECTED", "not_found",
                              "The allow root was not selected") from None
        observed_id = _sha256(str(root).encode("utf-8"))[:20]
        if not secrets.compare_digest(root_id, observed_id):
            raise DomainFault(409, "ALLOW_ROOT_IDENTITY_MISMATCH", "concurrency",
                              "The allow-root identity does not match its canonical path")
        if root in self.allowed_roots:
            raise DomainFault(403, "ALLOW_ROOT_PROTECTED", "authorization",
                              "Deployment and temporary project roots cannot be removed")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            selected = connection.execute(
                "SELECT root_fingerprint FROM local_allowed_roots WHERE owner_scope=? AND root_canonical=?",
                (principal.owner_scope, str(root))).fetchone()
            if not selected:
                connection.rollback()
                raise DomainFault(404, "ALLOW_ROOT_NOT_SELECTED", "not_found",
                                  "The allow root was not selected")
            active = connection.execute(
                "SELECT project_id FROM local_project_bindings WHERE owner_scope=? AND allow_root=? "
                "AND status='ACTIVE' LIMIT 1", (principal.owner_scope, str(root))).fetchone()
            if active:
                connection.rollback()
                raise DomainFault(409, "ALLOW_ROOT_IN_USE", "conflict",
                                  "The allow root is used by an active project binding",
                                  details={"project_id": active["project_id"]})
            connection.execute(
                "DELETE FROM local_allowed_roots WHERE owner_scope=? AND root_canonical=?",
                (principal.owner_scope, str(root)))
            self.store._append_event(
                connection, f"local-allow-root:{selected['root_fingerprint']}",
                "local.allow_root_removed", principal.principal_id,
                {"root_fingerprint": selected["root_fingerprint"], "path": str(root)})
            connection.commit()
        return {"id": root_id, "path": str(root), "removed": True}

    def _selected_identity(self, principal: Principal, identity_id: str | None = None):
        self._operator(principal)
        def read_selected():
            with self.store.connect() as connection:
                if identity_id:
                    return connection.execute(
                        "SELECT * FROM local_workspace_identities WHERE identity_id=? AND owner_scope=? AND status='ACTIVE'",
                        (identity_id, principal.owner_scope)).fetchone()
                return connection.execute(
                    "SELECT i.* FROM local_workspace_selection s JOIN local_workspace_identities i "
                    "ON i.identity_id=s.identity_id WHERE s.owner_scope=? AND s.principal_id=? AND i.status='ACTIVE'",
                    (principal.owner_scope, principal.principal_id)).fetchone()
        row = read_selected()
        if not row and not identity_id:
            # A fresh local install must be usable before the operator visits
            # settings.  Account switching remains explicit after this single
            # durable default account is created.
            try:
                self.identity_create(principal, {"alias": "默认账号"})
            except DomainFault as exc:
                if exc.code != "LOCAL_ALIAS_CONFLICT":
                    raise
            row = read_selected()
        if not row:
            raise DomainFault(409, "LOCAL_WORKSPACE_NOT_SELECTED", "conflict",
                              "Create and select a local workspace identity first")
        return row

    def selected_account_id(self, principal: Principal) -> str:
        return str(self._selected_identity(principal)["identity_id"])

    def conversation_account_id(self, principal: Principal, conversation_id: str) -> str:
        account_id = str(self._conversation_account(principal, conversation_id)["id"])
        if account_id != self.selected_account_id(principal):
            raise DomainFault(404, "LOCAL_CONVERSATION_NOT_FOUND", "not_found",
                              "Conversation is outside the selected account")
        return account_id

    def require_bound_conversation_account(self, principal, conversation_id):
        """Read an existing binding without claiming an unbound conversation."""
        self.store.get_conversation(principal, conversation_id)
        selected = self.selected_account_id(principal)
        with self.store.connect() as connection:
            row = connection.execute(
                'SELECT identity_id FROM local_conversation_accounts WHERE conversation_id=? AND owner_scope=?',
                (conversation_id, principal.owner_scope)).fetchone()
        if row is None or row['identity_id'] != selected:
            raise DomainFault(404, 'LOCAL_CONVERSATION_NOT_FOUND', 'not_found',
                              'Conversation is outside the selected account')
        return selected

    def submit_selected_conversation(self, principal, body):
        """Admit through the original Web conversation, account and project owners."""
        body = dict(body)
        original_request_body = dict(body)
        # Selection changes use this same lock. Keep the captured account stable
        # through original Runtime admission, including idempotent replays.
        with self.store._write_lock:
            if not body.get('conversation_id'):
                conversation = self.create_conversation(principal,
                    {'title': str(body.get('message') or 'New conversation')[:80]},
                    request_body=original_request_body)
                body['conversation_id'] = conversation['id']
            body['local_account_id'] = self.require_bound_conversation_account(
                principal, body['conversation_id'])
            if body.get('project_id'):
                self.project_get(principal, body['project_id'])
            else:
                body['project_id'] = self.ensure_conversation_project(principal, body['conversation_id'])['id']
                body['temporary_project'] = True
            return self.runtime.submit(principal, body, request_body=original_request_body)

    @staticmethod
    def _is_link(path: Path) -> bool:
        try:
            return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())
        except OSError:
            return True

    def _validate_root(self, principal: Principal, requested: str) -> tuple[Path, Path]:
        if not isinstance(requested, str) or not requested.strip():
            raise DomainFault(422, "PROJECT_ROOT_REQUIRED", "validation", "An external project directory is required")
        try:
            root = Path(requested).expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            raise DomainFault(404, "PROJECT_ROOT_NOT_FOUND", "not_found", "Project directory was not found") from None
        if not root.is_dir():
            raise DomainFault(422, "PROJECT_ROOT_NOT_DIRECTORY", "validation", "Project root must be a directory")
        allow_root = next((item for item in self._roots_for(principal) if root == item or item in root.parents), None)
        if allow_root is None:
            raise DomainFault(403, "PROJECT_ROOT_NOT_ALLOWED", "authorization",
                              "Project directory is outside the configured local allow roots")
        cursor = root
        while cursor != allow_root:
            if self._is_link(cursor):
                raise DomainFault(403, "PROJECT_ROOT_LINK_DENIED", "authorization",
                                  "Symlink or junction project roots are not allowed")
            cursor = cursor.parent
        if self._is_link(allow_root):
            raise DomainFault(403, "PROJECT_ALLOW_ROOT_LINK_DENIED", "authorization",
                              "The configured allow root cannot be a symlink or junction")
        return root, allow_root

    def _scan_files(self, root: Path, relative: Path | None = None, limit: int = 5000):
        target = root / relative if relative else root
        count = 0
        for item in target.rglob("*") if target.is_dir() else [target]:
            if count >= limit:
                break
            try:
                if self._is_link(item) or not item.is_file():
                    continue
                item.resolve(strict=True).relative_to(root)
                stat = item.stat()
            except (OSError, ValueError):
                continue
            count += 1
            yield item, stat

    def _capture_baseline(self, root: Path, baseline_id: str) -> dict[str, int]:
        rows, total, omitted = [], 0, 0
        for item, stat in self._scan_files(root):
            try:
                source_hash = _file_sha256(item)
            except OSError:
                omitted += 1; continue
            total += stat.st_size
            text: str | None = None
            if stat.st_size <= 1024 * 1024 and total <= 32 * 1024 * 1024:
                try:
                    text = item.read_text("utf-8")
                except (OSError, UnicodeDecodeError):
                    pass
            else:
                omitted += 1
            rows.append((baseline_id, item.relative_to(root).as_posix(), source_hash, stat.st_size, text))
        with self.store.connect() as connection:
            connection.executemany("INSERT INTO local_project_baseline_files VALUES(?,?,?,?,?)", rows)
        return {"files": len(rows), "text_omitted": omitted}

    @staticmethod
    def _binding_view(row) -> dict[str, Any]:
        return {
            "id": row["project_id"], "version": row["version"], "status": row["status"],
            "data": {"name": row["name"], "workspace_ref": f"local-workspace:{row['project_id']}",
                     "identity_id": row["identity_id"], "root_path": row["root_canonical"],
                     "allow_root": row["allow_root"], "root_fingerprint": row["root_fingerprint"],
                     "baseline_id": row["baseline_id"], "binding_kind": "external_directory",
                     "updated_at": row["updated_at"]},
        }

    def project_bind(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        identity = self._selected_identity(principal, body.get("identity_id"))
        name = body.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise DomainFault(422, "PROJECT_NAME_REQUIRED", "validation", "A bounded project name is required")
        root, allow_root = self._validate_root(principal, body.get("root_path"))
        project_id, baseline_id, now = new_id("local-project"), new_id("baseline"), utc_now()
        fingerprint = _sha256((str(root) + "\0" + identity["workspace_scope"]).encode("utf-8"))
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("INSERT INTO local_project_bindings VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (project_id, principal.owner_scope, identity["identity_id"], name.strip(),
                                    str(root), str(allow_root), fingerprint, 0, "ACTIVE", baseline_id, now, now))
                self.store._append_event(connection, f"local-project:{project_id}", "local.project_bound",
                                         principal.principal_id,
                                         {"project_id": project_id, "identity_id": identity["identity_id"],
                                          "root_fingerprint": fingerprint, "version": 0})
                connection.commit()
            except Exception as exc:
                connection.rollback()
                if type(exc).__name__ == "IntegrityError":
                    raise DomainFault(409, "PROJECT_BINDING_CONFLICT", "conflict",
                                      "This directory is already bound to the selected workspace") from None
                raise
        self._capture_baseline(root, baseline_id)
        return self.project_get(principal, project_id)

    def _project_row(self, principal: Principal, project_id: str):
        self._operator(principal)
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT * FROM local_project_bindings WHERE project_id=? AND owner_scope=? AND status='ACTIVE'",
                (project_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "LOCAL_PROJECT_NOT_FOUND", "not_found", "Local project was not found")
        if row["identity_id"] != self._selected_identity(principal)["identity_id"]:
            raise DomainFault(404, "LOCAL_PROJECT_NOT_FOUND", "not_found",
                              "Local project is outside the selected account")
        return row

    def project_get(self, principal: Principal, project_id: str) -> dict[str, Any]:
        return self._binding_view(self._project_row(principal, project_id))

    def project_list(self, principal: Principal, identity_id: str | None = None) -> list[dict[str, Any]]:
        selected = self._selected_identity(principal)
        if identity_id is not None and identity_id != selected["identity_id"]:
            raise DomainFault(404, "LOCAL_WORKSPACE_NOT_FOUND", "not_found",
                              "Local account is outside the selected account")
        identity = selected
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM local_project_bindings WHERE owner_scope=? AND identity_id=? AND status='ACTIVE' "
                "ORDER BY updated_at DESC", (principal.owner_scope, identity["identity_id"])).fetchall()
        return [self._binding_view(row) for row in rows]

    def ensure_conversation_project(self, principal: Principal,
                                    conversation_id: str) -> dict[str, Any]:
        """Return a durable per-conversation workspace when no project was selected."""
        self._operator(principal)
        self.store.get_conversation(principal, conversation_id)
        selected = self._conversation_account(principal, conversation_id)
        if selected["id"] != self._selected_identity(principal)["identity_id"]:
            raise DomainFault(404, "LOCAL_CONVERSATION_NOT_FOUND", "not_found",
                              "Conversation is outside the selected account")
        root = (self.temporary_project_root / conversation_id).resolve()
        root.mkdir(parents=True, exist_ok=True)
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT * FROM local_project_bindings WHERE owner_scope=? AND identity_id=? "
                "AND root_canonical=? AND status='ACTIVE'",
                (principal.owner_scope, selected["id"], str(root))).fetchone()
        if row is not None:
            return self._binding_view(row)
        try:
            return self.project_bind(principal, {
                "identity_id": selected["id"],
                "name": "临时对话 " + conversation_id.rsplit("-", 1)[-1][:12],
                "root_path": str(root),
            })
        except DomainFault as exc:
            if exc.code != "PROJECT_BINDING_CONFLICT":
                raise
            with self.store.connect() as connection:
                row = connection.execute(
                    "SELECT * FROM local_project_bindings WHERE owner_scope=? AND identity_id=? "
                    "AND root_canonical=? AND status='ACTIVE'",
                    (principal.owner_scope, selected["id"], str(root))).fetchone()
            if row is None:
                raise
            return self._binding_view(row)

    def _path(self, principal: Principal, project_id: str, relative: str | None,
              must_exist: bool = True) -> tuple[Any, Path, Path]:
        row = self._project_row(principal, project_id)
        root, allow_root = self._validate_root(principal, row["root_canonical"])
        if str(allow_root) != row["allow_root"] or _sha256(
                (str(root) + "\0" + self._identity_scope(row["identity_id"], principal.owner_scope)).encode("utf-8")
        ) != row["root_fingerprint"]:
            raise DomainFault(409, "PROJECT_BINDING_CHANGED", "conflict",
                              "The canonical project binding no longer matches its persisted scope")
        candidate = Path(relative or ".")
        if candidate.is_absolute():
            raise DomainFault(422, "PROJECT_PATH_INVALID", "validation", "Project paths must be relative")
        try:
            target = (root / candidate).resolve(strict=must_exist)
            target.relative_to(root)
        except (OSError, RuntimeError):
            raise DomainFault(404, "PROJECT_PATH_NOT_FOUND", "not_found", "Project path was not found") from None
        except ValueError:
            raise DomainFault(403, "PROJECT_PATH_ESCAPE", "authorization", "Project path escapes its binding") from None
        cursor = target if target.is_dir() else target.parent
        while cursor != root:
            if self._is_link(cursor):
                raise DomainFault(403, "PROJECT_PATH_LINK_DENIED", "authorization",
                                  "Project paths cannot traverse symlinks or junctions")
            cursor = cursor.parent
        return row, root, target

    def _identity_scope(self, identity_id: str, owner_scope: str) -> str:
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT workspace_scope FROM local_workspace_identities WHERE identity_id=? AND owner_scope=?",
                (identity_id, owner_scope)).fetchone()
        if not row:
            raise DomainFault(409, "LOCAL_WORKSPACE_SCOPE_MISSING", "conflict", "Workspace scope is unavailable")
        return row["workspace_scope"]

    def project_tree(self, principal: Principal, project_id: str, relative: str | None = None) -> list[dict[str, Any]]:
        _, root, target = self._path(principal, project_id, relative)
        candidates = target.iterdir() if target.is_dir() else [target]
        result = []
        for item in sorted(candidates, key=lambda path: path.name.lower())[:1000]:
            try:
                if self._is_link(item):
                    continue
                resolved = item.resolve(strict=True); resolved.relative_to(root); stat = resolved.stat()
            except (OSError, ValueError):
                continue
            result.append({"path": resolved.relative_to(root).as_posix(),
                           "kind": "directory" if resolved.is_dir() else "file",
                           "size": stat.st_size if resolved.is_file() else None,
                           "modified_ns": stat.st_mtime_ns})
        return result

    def project_file(self, principal: Principal, project_id: str, relative: str) -> dict[str, Any]:
        _, root, target = self._path(principal, project_id, relative)
        if not target.is_file() or self._is_link(target):
            raise DomainFault(404, "PROJECT_FILE_NOT_FOUND", "not_found", "Project file was not found")
        size = target.stat().st_size
        source_hash = _file_sha256(target)
        if size > 2 * 1024 * 1024:
            return {"content": None, "metadata": {"path": target.relative_to(root).as_posix(),
                    "sha256": source_hash, "size": size, "reason": "preview_limit"}}
        data = target.read_bytes()
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            content = None
        return {"content": content, "metadata": {"path": target.relative_to(root).as_posix(),
                "sha256": source_hash, "size": size, "encoding": "utf-8" if content is not None else "binary"}}

    def project_search(self, principal: Principal, project_id: str, query: str,
                       relative: str | None = None) -> list[dict[str, Any]]:
        if not isinstance(query, str) or not query or len(query) > 500:
            raise DomainFault(422, "PROJECT_SEARCH_INVALID", "validation", "A bounded search query is required")
        _, root, target = self._path(principal, project_id, relative)
        results: list[dict[str, Any]] = []
        for item, stat in self._scan_files(root, target.relative_to(root), limit=5000):
            if stat.st_size > 1024 * 1024:
                continue
            try:
                lines = item.read_text("utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(lines, 1):
                if query.casefold() in line.casefold():
                    results.append({"path": item.relative_to(root).as_posix(), "line": number,
                                    "excerpt": line[:500]})
                    if len(results) >= 200:
                        return results
        return results

    def project_diff(self, principal: Principal, project_id: str,
                     relative: str | None = None) -> dict[str, Any]:
        row, root, target = self._path(principal, project_id, relative)
        prefix = target.relative_to(root).as_posix()
        if prefix == ".":
            prefix = ""
        with self.store.connect() as connection:
            baseline_rows = connection.execute(
                "SELECT * FROM local_project_baseline_files WHERE baseline_id=? AND (?='' OR relative_path=? OR relative_path LIKE ?)",
                (row["baseline_id"], prefix, prefix, prefix.rstrip("/") + "/%" if prefix else "%")).fetchall()
        baseline = {item["relative_path"]: item for item in baseline_rows}
        current: dict[str, tuple[str, bytes | None, int]] = {}
        for item, stat in self._scan_files(root, target.relative_to(root)):
            try:
                source_hash = _file_sha256(item)
                data = item.read_bytes() if stat.st_size <= 1024 * 1024 else None
                current[item.relative_to(root).as_posix()] = (source_hash, data, stat.st_size)
            except OSError:
                pass
        entries, patches, patch_bytes = [], [], 0
        for path in sorted(set(baseline) | set(current)):
            old = baseline.get(path); new = current.get(path)
            old_hash, new_hash = (old["sha256"] if old else None), (new[0] if new else None)
            if old_hash == new_hash:
                continue
            change = "added" if old is None else "deleted" if new is None else "modified"
            item = {"path": path, "change": change, "before_sha256": old_hash, "after_sha256": new_hash,
                    "before_size": old["size"] if old else None, "after_size": new[2] if new else None}
            old_text = old["text_content"] if old else ""
            try:
                new_text = new[1].decode("utf-8") if new and new[1] is not None else "" if not new else None
            except (UnicodeDecodeError, AttributeError):
                new_text = None
            if old_text is not None and new_text is not None:
                patch = "".join(difflib.unified_diff(
                    old_text.splitlines(True), new_text.splitlines(True),
                    fromfile=f"baseline/{path}", tofile=f"current/{path}", n=3))
                encoded = patch.encode("utf-8")
                if patch_bytes + len(encoded) <= 1024 * 1024:
                    item["unified_diff"] = patch
                    patches.append(patch); patch_bytes += len(encoded)
                else:
                    item["diff_omitted"] = "response_limit"
            else:
                item["diff_omitted"] = "binary_or_baseline_content_limit"
            entries.append(item)
        return {"project_id": project_id, "baseline_id": row["baseline_id"], "path": prefix,
                "changed": len(entries), "entries": entries, "unified_diff": "".join(patches),
                "comparison": "persisted_binding_baseline_to_current_filesystem"}

    def project_reset_baseline(self, principal: Principal, project_id: str,
                               expected_version: int) -> dict[str, Any]:
        row, root, _ = self._path(principal, project_id, ".")
        if row["version"] != expected_version:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Project binding version is stale")
        baseline_id, now = new_id("baseline"), utc_now()
        self._capture_baseline(root, baseline_id)
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE local_project_bindings SET baseline_id=?,version=version+1,updated_at=? "
                "WHERE project_id=? AND owner_scope=? AND version=?",
                (baseline_id, now, project_id, principal.owner_scope, expected_version)).rowcount
            if not changed:
                connection.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                                         "Project binding version changed")
            self.store._append_event(connection, f"local-project:{project_id}", "local.project_baseline_reset",
                                     principal.principal_id,
                                     {"project_id": project_id, "baseline_id": baseline_id,
                                      "version": expected_version + 1})
            connection.commit()
        return self.project_get(principal, project_id)

    @staticmethod
    def _qq_delegation_request(row: Any) -> tuple[dict[str, Any], list[str]]:
        try:
            request = json.loads(row["typed_request_json"])
            artifact_refs = json.loads(row["artifact_refs_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            raise DomainFault(422, "QQ_PROJECT_DELEGATION_MALFORMED", "validation",
                              "QQ project delegation payload is malformed") from None
        expected = {"type", "binding_id", "binding_version", "project_id", "source",
                    "activation_basis", "instruction", "artifact_refs", "idempotency_key"}
        source = request.get("source") if isinstance(request, dict) else None
        if (not isinstance(request, dict) or set(request) != expected
                or request.get("type") != "qq.project_delegation.v1"
                or request.get("binding_id") != row["binding_id"]
                or request.get("binding_version") != row["binding_version"]
                or request.get("project_id") != row["project_id"]
                or not isinstance(source, dict)
                or set(source) != {"handle_id", "message_key_hash", "sender_hash", "current_turn_hash"}
                or source.get("handle_id") != row["source_handle"]
                or not isinstance(request.get("instruction"), str)
                or not request["instruction"].strip()
                or len(request["instruction"]) > 8000
                or not isinstance(artifact_refs, list)
                or request.get("artifact_refs") != artifact_refs
                or any(not isinstance(item, str)
                       or re.fullmatch(r"artifact:[A-Za-z0-9._-]{1,200}", item) is None
                       for item in artifact_refs)):
            raise DomainFault(422, "QQ_PROJECT_DELEGATION_MALFORMED", "validation",
                              "QQ project delegation payload violates its closed schema")
        observed = _sha256(json.dumps(
            request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8"))
        if observed != row["request_hash"]:
            raise DomainFault(409, "QQ_PROJECT_DELEGATION_HASH_MISMATCH", "conflict",
                              "QQ project delegation request hash does not match")
        return request, artifact_refs

    def _cancel_stale_qq_delegation(self, delegation_id: str, project_handle_id: str | None,
                                    actor_id: str, reason: str) -> dict[str, Any]:
        now = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE qq_project_delegations SET status='CANCELLED',updated_at=? "
                "WHERE delegation_id=? AND status IN ('REQUESTED','ACCEPTED','CANCEL_REQUESTED')",
                (now, delegation_id))
            if project_handle_id:
                connection.execute(
                    "UPDATE operations SET status='canceled',error_json=?,updated_at=? "
                    "WHERE handle_id=? AND status='accepted'",
                    (json.dumps({"code": "QQ_PROJECT_BINDING_STALE", "category": "authorization",
                                 "message": "Delegated task was cancelled before activation"}),
                     now, project_handle_id))
            self.store._append_event(
                connection, f"qq-project-delegation:{delegation_id}",
                "qq.local_agent_delegation_cancelled", actor_id,
                {"delegation_hash": _sha256(delegation_id.encode()), "reason": reason,
                 "project_handle_hash": (_sha256(project_handle_id.encode())
                                         if project_handle_id else None)})
            connection.commit()
        return {"delegation_id": delegation_id, "status": "CANCELLED",
                "project_handle_id": project_handle_id, "reason": reason,
                "automatic_runtime_activations": 0}

    def accept_qq_project_delegation(self, principal: Principal,
                                     delegation_id: str) -> dict[str, Any]:
        """Accept a QQ request into the durable Local Agent task ingress.

        Acceptance is deliberately not activation: this method creates an
        idempotent ``chat`` operation and task contract but never calls
        ``Runtime.submit``/``submit_existing``.  The QQ external Principal is
        neither reused nor granted any Local Agent authority.
        """
        if (principal.principal_type not in {"operator", "service"}
                or not principal.is_operator):
            raise DomainFault(403, "QQ_PROJECT_DELEGATION_ACCEPT_FORBIDDEN", "authorization",
                              "An operator or authorized service Principal must accept delegation")
        if not isinstance(delegation_id, str) or not delegation_id:
            raise DomainFault(422, "QQ_PROJECT_DELEGATION_ID_INVALID", "validation",
                              "delegation_id is required")
        with self.store.connect() as connection:
            tables = {item[0] for item in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('qq_project_delegations','qq_project_bindings')").fetchall()}
            if tables != {"qq_project_delegations", "qq_project_bindings"}:
                raise DomainFault(503, "QQ_PROJECT_BRIDGE_NOT_READY", "dependency",
                                  "QQ project bridge schema is not installed")
            row = connection.execute(
                "SELECT * FROM qq_project_delegations WHERE delegation_id=?", (delegation_id,)).fetchone()
            if row is None:
                raise DomainFault(404, "QQ_PROJECT_DELEGATION_NOT_FOUND", "not_found",
                                  "QQ project delegation was not found")
            delegation = dict(row)
            binding = connection.execute(
                "SELECT * FROM qq_project_bindings WHERE binding_id=?",
                (delegation["binding_id"],)).fetchone()
            endpoint = connection.execute(
                "SELECT owner_scope,status FROM endpoints WHERE endpoint_id=? AND kind='qq'",
                (binding["endpoint_id"],)).fetchone() if binding else None
            project = connection.execute(
                "SELECT owner_scope,status FROM projects WHERE project_id=?",
                (delegation["project_id"],)).fetchone()
            local_project = connection.execute(
                "SELECT * FROM local_project_bindings WHERE project_id=?",
                (delegation["project_id"],)).fetchone()
            archive = connection.execute(
                "SELECT owner_scope,status,persona_id,persona_version FROM qq_archives WHERE archive_id=?",
                (binding["archive_id"],)).fetchone() if binding else None
            memberships = connection.execute(
                "SELECT owner_scope,status,channel_binding_json FROM group_memberships WHERE group_id=?",
                (binding["group_id"],)).fetchall() if binding else []

        stale = (binding is None or binding["status"] != "ACTIVE"
                 or int(binding["version"]) != int(delegation["binding_version"])
                 or binding["project_id"] != delegation["project_id"]
                 or binding["owner_scope"] != principal.owner_scope
                 or endpoint is None or endpoint["status"] != "PUBLISHED"
                 or endpoint["owner_scope"] != binding["owner_scope"]
                 or project is None or project["status"] != "ACTIVE"
                 or project["owner_scope"] != binding["owner_scope"]
                 or local_project is None or local_project["status"] != "ACTIVE"
                 or local_project["owner_scope"] != binding["owner_scope"]
                 or archive is None or archive["status"] != "ACTIVE"
                 or archive["owner_scope"] != binding["owner_scope"]
                 or archive["persona_id"] != binding["persona_id"]
                 or int(archive["persona_version"]) != int(binding["persona_version"]))
        joined = False
        if not stale:
            for membership in memberships:
                try:
                    channel = json.loads(membership["channel_binding_json"] or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if (membership["owner_scope"] == binding["owner_scope"]
                        and membership["status"] == "JOINED"
                        and channel.get("endpoint_id") == binding["endpoint_id"]
                        and channel.get("active_archive_id") == binding["archive_id"]
                        and channel.get("active_persona_id") == binding["persona_id"]
                        and int(channel.get("persona_version", -1)) == int(binding["persona_version"])):
                    joined = True
                    break
        if stale or not joined:
            return self._cancel_stale_qq_delegation(
                delegation_id, delegation.get("project_handle_id"), principal.principal_id,
                "exact_binding_or_project_stale")
        if delegation["status"] in {"REJECTED", "CANCELLED", "COMPLETED", "EXPIRED"}:
            return {"delegation_id": delegation_id, "status": delegation["status"],
                    "project_handle_id": delegation.get("project_handle_id"),
                    "automatic_runtime_activations": 0}
        try:
            request, artifact_refs = self._qq_delegation_request(delegation)
        except DomainFault as exc:
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute(
                    "UPDATE qq_project_delegations SET status='REJECTED',updated_at=? "
                    "WHERE delegation_id=? AND status='REQUESTED'", (utc_now(), delegation_id))
            return {"delegation_id": delegation_id, "status": "REJECTED",
                    "project_handle_id": None, "reason": exc.code,
                    "automatic_runtime_activations": 0}
        artifact_ids = [item.split(":", 1)[1] for item in artifact_refs]
        if artifact_ids:
            with self.store.connect() as connection:
                placeholders = ",".join("?" for _ in artifact_ids)
                committed = connection.execute(
                    f"SELECT artifact_id FROM artifacts WHERE owner_scope=? AND status='COMMITTED' "
                    f"AND artifact_id IN ({placeholders})",
                    (binding["owner_scope"], *artifact_ids)).fetchall()
            if {item["artifact_id"] for item in committed} != set(artifact_ids):
                with self.store.connect() as connection:
                    connection.execute(
                        "UPDATE qq_project_delegations SET status='REJECTED',updated_at=? "
                        "WHERE delegation_id=? AND status='REQUESTED'", (utc_now(), delegation_id))
                return {"delegation_id": delegation_id, "status": "REJECTED",
                        "project_handle_id": None, "reason": "ARTIFACT_SCOPE_OR_STATE_INVALID",
                        "automatic_runtime_activations": 0}

        service_id = "project-delegation:" + _sha256(
            (binding["binding_id"] + "|" + str(binding["version"])).encode())[:32]
        project_principal = Principal(
            "qq-project-delegation", service_id, "service", binding["owner_scope"],
            ("local.project.task", "artifact.read"), "", future(60))
        conversation_id = "conversation-qq-project-" + _sha256(delegation_id.encode())[:32]
        now = utc_now()
        conversation_data = {"title": "QQ delegated project task",
                             "channel_binding": "web-local-agent"}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing_conversation = connection.execute(
                "SELECT owner_scope,data_json FROM conversations WHERE conversation_id=?",
                (conversation_id,)).fetchone()
            if existing_conversation is None:
                connection.execute(
                    "INSERT INTO conversations VALUES(?,?,?,?,?,?,?)",
                    (conversation_id, project_principal.owner_scope, 0, "OPEN",
                     json.dumps(conversation_data), now, now))
                self.store._append_event(
                    connection, f"conversation:{conversation_id}", "conversation.created",
                    project_principal.principal_id,
                    {"conversation_id": conversation_id, "owner_scope": project_principal.owner_scope,
                     "version": 0, "status": "OPEN", "data": conversation_data})
            elif (existing_conversation["owner_scope"] != project_principal.owner_scope
                  or json.loads(existing_conversation["data_json"]) != conversation_data):
                connection.rollback()
                raise DomainFault(409, "QQ_PROJECT_CONVERSATION_CONFLICT", "conflict",
                                  "Delegation conversation identity conflicts")
            account = connection.execute(
                "SELECT identity_id FROM local_conversation_accounts WHERE conversation_id=?",
                (conversation_id,)).fetchone()
            if account is not None and account["identity_id"] != local_project["identity_id"]:
                connection.rollback()
                raise DomainFault(409, "QQ_PROJECT_ACCOUNT_CONFLICT", "conflict",
                                  "Delegation conversation project account conflicts")
            connection.execute(
                "INSERT OR IGNORE INTO local_conversation_accounts VALUES(?,?,?,?)",
                (conversation_id, project_principal.owner_scope, local_project["identity_id"], now))
            connection.commit()
        task_body = {
            "conversation_id": conversation_id,
            "message": request["instruction"].strip(),
            "client_message_id": "qq-project-delegation:" + delegation_id,
            "channel": "web-local-agent", "project_id": delegation["project_id"],
            "attachments": artifact_refs,
        }
        operation, _ = self.store.create_chat(project_principal, task_body)
        handle_id = operation["handle_id"]
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE qq_project_delegations SET status='ACCEPTED',project_handle_id=?,updated_at=? "
                "WHERE delegation_id=? AND status='REQUESTED' AND binding_version=?",
                (handle_id, utc_now(), delegation_id, int(binding["version"]))).rowcount
            current = connection.execute(
                "SELECT status,project_handle_id FROM qq_project_delegations WHERE delegation_id=?",
                (delegation_id,)).fetchone()
            if not changed and (current["status"] != "ACCEPTED"
                                or current["project_handle_id"] != handle_id):
                connection.rollback()
                return self._cancel_stale_qq_delegation(
                    delegation_id, handle_id, principal.principal_id,
                    "delegation_changed_during_accept")
            if changed:
                self.store._append_event(
                    connection, f"qq-project-delegation:{delegation_id}",
                    "qq.local_agent_delegation_accepted", principal.principal_id,
                    {"delegation_hash": _sha256(delegation_id.encode()),
                     "binding_hash": _sha256(binding["binding_id"].encode()),
                     "binding_version": int(binding["version"]),
                     "project_hash": _sha256(delegation["project_id"].encode()),
                     "project_handle_hash": _sha256(handle_id.encode())})
            connection.commit()
        return {"delegation_id": delegation_id, "status": "ACCEPTED",
                "project_handle_id": handle_id, "operation": operation,
                "automatic_runtime_activations": 0,
                "project_principal": {"principal_type": "service",
                                      "capabilities": ["local.project.task", "artifact.read"]}}

    def project_run(self, principal: Principal, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        row, root, _ = self._path(principal, project_id, ".")
        if body.get("expected_version") != row["version"]:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Project binding version is stale")
        argv, resource = body.get("argv_or_task"), body.get("resource_request") or {}
        if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
            raise DomainFault(422, "PROJECT_RUN_INVALID", "validation", "argv_or_task must be an argv array")
        key = resource.get("idempotency_key")
        if not isinstance(key, str) or not key:
            raise DomainFault(422, "IDEMPOTENCY_KEY_REQUIRED", "validation", "resource_request.idempotency_key is required")
        arguments = {"argv": argv, "cwd": str(root), "target": resource.get("target"),
                     "idempotency_key": key, "resource_grant_id": resource.get("resource_grant_id"),
                     "lease_id": resource.get("lease_id"), "fencing_token": resource.get("fencing_token"),
                     "approval_id": resource.get("approval_id")}
        payload_hash = _sha256(json.dumps({"project_id": project_id, "arguments": arguments},
                                          ensure_ascii=False, sort_keys=True).encode("utf-8"))
        handle_id, now = new_id("operation"), utc_now()
        snapshot = {"principal_id": principal.principal_id, "principal_type": principal.principal_type,
                    "owner_scope": principal.owner_scope, "capabilities": list(principal.capabilities)}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM local_project_runs WHERE owner_scope=? AND project_id=? AND idempotency_key=?",
                (principal.owner_scope, project_id, key)).fetchone()
            if existing:
                connection.rollback()
                if existing["payload_hash"] != payload_hash:
                    raise DomainFault(409, "IDEMPOTENCY_CONFLICT", "conflict", "Project run key has another payload")
                return self.store.operation(principal, existing["handle_id"])
            connection.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (handle_id, principal.owner_scope, "local.project.run", "accepted",
                                f"/api/operations/{handle_id}", None, None, None, now, now))
            connection.execute("INSERT INTO local_project_runs VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (handle_id, project_id, principal.owner_scope, json.dumps(snapshot), key,
                                payload_hash, json.dumps(arguments), "ACCEPTED", now, now))
            self.store._append_public_event(connection, handle_id, "accepted", {"project_id": project_id},
                                            principal.principal_id)
            self.store._append_event(connection, f"chain:{handle_id}", "local.project_execution_requested",
                                     principal.principal_id,
                                     {"project_id": project_id, "root_fingerprint": row["root_fingerprint"],
                                      "payload_hash": payload_hash}, correlation_id=handle_id)
            connection.commit()
        self._schedule_run(handle_id)
        return self.store.operation(principal, handle_id)

    def _schedule_run(self, handle_id: str) -> None:
        with self._run_lock:
            if handle_id in self._run_threads:
                return
            self._run_threads.add(handle_id)
        threading.Thread(target=self._run_project, args=(handle_id,), daemon=True).start()

    def _run_project(self, handle_id: str) -> None:
        try:
            with self.store.connect() as connection:
                row = connection.execute("SELECT * FROM local_project_runs WHERE handle_id=?", (handle_id,)).fetchone()
            if not row or not self.store.claim_operation(handle_id):
                return
            principal_data = json.loads(row["principal_json"])
            principal = Principal("local-project-worker", principal_data["principal_id"],
                                  principal_data["principal_type"], principal_data["owner_scope"],
                                  tuple(principal_data.get("capabilities") or []), "", future(60))
            with self.store.connect() as connection:
                connection.execute("UPDATE local_project_runs SET status='RUNNING',updated_at=? WHERE handle_id=?",
                                   (utc_now(), handle_id))
            self.store.append_operation_event(handle_id, "intermediate_reply", {"stage": "project_execution"})
            execution = self.dispatcher.execute_managed(principal, handle_id, json.loads(row["arguments_json"]))
            status = "completed" if execution["status"] == "ok" else "unknown" if execution["status"] == "unknown" else "failed"
            current = self.store.operation(principal, handle_id)
            if current["status"] != "canceled":
                result = {"project_id": row["project_id"], "execution": execution}
                self.store.set_operation(handle_id, status, result=result if status == "completed" else None,
                                         error=result if status != "completed" else None)
                self.store.append_operation_event(handle_id, "done" if status == "completed" else "error", result)
            with self.store.connect() as connection:
                connection.execute("UPDATE local_project_runs SET status=?,updated_at=? WHERE handle_id=?",
                                   (("CANCELED" if current["status"] == "canceled" else status.upper()),
                                    utc_now(), handle_id))
        except DomainFault as exc:
            error = {"code": exc.code, "category": exc.category, "message": exc.message,
                     "retryable": exc.retryable}
            terminal_status = "unknown" if exc.code == "SIDE_EFFECT_UNKNOWN" else "failed"
            self.store.set_operation(handle_id, terminal_status, error=error)
            self.store.append_operation_event(handle_id, "error", error)
            with self.store.connect() as connection:
                connection.execute("UPDATE local_project_runs SET status=?,updated_at=? WHERE handle_id=?",
                                   (terminal_status.upper(), utc_now(), handle_id))
        except Exception as exc:
            error = {"code": "LOCAL_PROJECT_EXECUTION_INTERNAL", "category": "execution",
                     "message": f"Local project execution failed ({type(exc).__name__})", "retryable": False}
            self.store.set_operation(handle_id, "failed", error=error)
            self.store.append_operation_event(handle_id, "error", error)
            with self.store.connect() as connection:
                connection.execute("UPDATE local_project_runs SET status='FAILED',updated_at=? WHERE handle_id=?",
                                   (utc_now(), handle_id))
        finally:
            with self._run_lock:
                self._run_threads.discard(handle_id)

    def dialogue_context_request(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        """Forward a closed CMP-01 request to its optional composition port.

        This facade never calls retrieval.build_index. TOOL-RAG-02/03, memory,
        model and storage remain declared dependency ports until WP-06 wiring.
        """
        self._operator(principal)
        if type(body) is not dict:
            raise DomainFault(422, "DIALOGUE_CONTEXT_INVALID", "validation", "Dialogue context request must be an object")
        allowed = {"action", "conversation_id", "query_text", "domains", "permission_snapshot_id",
                   "budget", "minimum_score", "context_version", "context_id", "expected_guard",
                   "request_id", "idempotency_key", "correlation_id"}
        if set(body) - allowed:
            raise DomainFault(422, "DIALOGUE_CONTEXT_UNKNOWN_FIELD", "validation", "Dialogue context request has unknown fields")
        action = body.get("action")
        if action not in {"build", "invoke_model", "interrupt"}:
            raise DomainFault(422, "DIALOGUE_CONTEXT_ACTION_INVALID", "validation", "Dialogue context action is invalid")
        for key in ("conversation_id", "idempotency_key", "correlation_id"):
            if type(body.get(key)) is not str or not body[key]:
                raise DomainFault(422, "DIALOGUE_CONTEXT_IDENTITY_REQUIRED", "validation", f"{key} is required")
        if action == "build":
            if (type(body.get("query_text")) is not str or not body["query_text"]
                    or type(body.get("domains")) is not list or not body["domains"]
                    or len(body["domains"]) > 32 or any(type(item) is not str or not item for item in body["domains"])
                    or len(set(body["domains"])) != len(body["domains"])
                    or type(body.get("permission_snapshot_id")) is not str
                    or not re.fullmatch(r"[0-9a-f]{64}", body["permission_snapshot_id"])
                    or type(body.get("budget")) is not dict):
                raise DomainFault(422, "DIALOGUE_CONTEXT_BUILD_INVALID", "validation", "Build requires explicit domains, permission snapshot and budget")
        else:
            if type(body.get("context_id")) is not str or not body["context_id"] or type(body.get("expected_guard")) is not dict:
                raise DomainFault(422, "DIALOGUE_CONTEXT_GUARD_REQUIRED", "validation", "Context id and exact guard are required")
        if self._dialogue_context is None:
            raise DomainFault(503, "DIALOGUE_CONTEXT_NOT_INTEGRATED", "unavailable", "CMP-01 dependency ports are not integrated")
        result = self._dialogue_context.handle_local(principal=principal, request=body)
        if type(result) is not dict:
            raise DomainFault(500, "DIALOGUE_CONTEXT_RESULT_INVALID", "internal", "Dialogue context port returned an invalid result")
        return _redact(result)

    def transcript(self, principal: Principal, conversation_id: str) -> dict[str, Any]:
        conversation = self.store.get_conversation(principal, conversation_id)
        if conversation["data"].get("channel_binding") != "web-local-agent":
            raise DomainFault(404, "LOCAL_CONVERSATION_NOT_FOUND", "not_found",
                              "A web-local-agent conversation was not found")
        if self._conversation_account(principal, conversation_id)["id"] != \
                self._selected_identity(principal)["identity_id"]:
            raise DomainFault(404, "LOCAL_CONVERSATION_NOT_FOUND", "not_found",
                              "Conversation is outside the selected account")
        with self.store.connect() as connection:
            operations = connection.execute(
                "SELECT o.*,c.checkpoint_json FROM operations o LEFT JOIN runtime_checkpoints c ON c.handle_id=o.handle_id "
                "WHERE o.owner_scope=? AND o.conversation_id=? ORDER BY o.created_at",
                (principal.owner_scope, conversation_id)).fetchall()
            operations = [row for row in operations if row["kind"] == "chat"
                          or self.store.native_task_owned(row["handle_id"], principal.owner_scope,
                                                         connection=connection)]
            explicit = connection.execute(
                "SELECT * FROM local_agent_messages WHERE owner_scope=? AND conversation_id=? ORDER BY created_at",
                (principal.owner_scope, conversation_id)).fetchall()
            # Native accept_turn stores a DialogueTurn envelope for read_turn
            # and idempotency. Display its admitted authored objective without
            # rewriting that storage or interpreting arbitrary user JSON.
            native_authored = {}
            for message in explicit:
                handle = message["handle_id"]
                if (message["role"] != "user" or not handle
                        or not self.store.native_task_owned(handle, principal.owner_scope,
                                                            connection=connection)):
                    continue
                try:
                    context = self.store.operation_execution_context(
                        principal.owner_scope, handle, connection=connection)
                    if context is None or context.conversation_id != conversation_id:
                        continue
                    event = connection.execute(
                        "SELECT payload_json FROM domain_events WHERE stream_id=? "
                        "AND event_type='agent_runtime.task_admitted' ORDER BY stream_seq LIMIT 1",
                        (f"chain:{handle}",)).fetchone()
                    admission = json.loads(event[0]) if event else {}
                    if (admission.get("task_id") == handle
                            and admission.get("deployment_id") == self.store.deployment_id
                            and admission.get("owner_scope") == principal.owner_scope
                            and admission.get("conversation_id") == conversation_id
                            and admission.get("turn_id") == message["message_id"]
                            and isinstance(admission.get("objective"), str)):
                        native_authored[message["message_id"]] = admission["objective"]
                except (DomainFault, TypeError, ValueError, AttributeError):
                    # Missing or inconsistent source is not permission to
                    # invent an objective; retain the original visible input.
                    continue
            artifact_rows = connection.execute(
                "SELECT DISTINCT a.artifact_id,a.display_name,a.media_type,a.size,a.blob_hash,a.parent_ref,"
                "COALESCE(CASE WHEN a.parent_ref LIKE 'operation:%' THEN substr(a.parent_ref,11) END,"
                "t.handle_id) reply_handle "
                "FROM artifact_projection a JOIN local_conversation_artifacts c "
                "ON c.artifact_id=a.artifact_id AND c.owner_scope=a.owner_scope "
                "LEFT JOIN execution_artifact_links l ON l.artifact_id=a.artifact_id "
                "LEFT JOIN tool_executions t ON t.execution_id=l.execution_id AND t.owner_scope=a.owner_scope "
                "WHERE c.owner_scope=? AND c.conversation_id=? AND a.status='COMMITTED' "
                "AND (a.parent_ref LIKE 'operation:%' OR t.handle_id IS NOT NULL) "
                "ORDER BY a.created_at,a.artifact_id",
                (principal.owner_scope, conversation_id)).fetchall()
        reply_artifacts: dict[str, list[dict[str, Any]]] = {}
        for artifact in artifact_rows:
            handle = str(artifact["reply_handle"])
            reply_artifacts.setdefault(handle, []).append({
                "artifact_ref": "artifact:" + artifact["artifact_id"],
                "display_name": artifact["display_name"],
                "media_type": artifact["media_type"],
                "size": artifact["size"],
                "blob_hash": artifact["blob_hash"],
            })
        messages: list[dict[str, Any]] = []
        explicit_clients = {row["client_message_id"] for row in explicit if row["client_message_id"]}
        for operation in operations:
            body: dict[str, Any] = {}
            if operation["checkpoint_json"]:
                checkpoint = json.loads(operation["checkpoint_json"])
                if isinstance(checkpoint.get("body"), dict):
                    body = checkpoint["body"]
            if (body.get("channel") == "web-local-agent" and body.get("client_message_id") not in explicit_clients
                    and body.get("display_user_message", True)):
                messages.append({"id": f"user:{operation['handle_id']}", "role": "user",
                                 "content": str(body.get("message") or ""),
                                 "attachments": [str(item) for item in body.get("attachments") or []],
                                 "handle_id": operation["handle_id"],
                                 "client_message_id": body.get("client_message_id"),
                                 "created_at": operation["created_at"]})
            if operation["result_json"]:
                result = json.loads(operation["result_json"])
                if isinstance(result.get("output"), str):
                    messages.append({"id": f"assistant:{operation['handle_id']}", "role": "assistant",
                                     "content": result["output"],
                                     "attachments": reply_artifacts.get(operation["handle_id"], []),
                                     "handle_id": operation["handle_id"],
                                     "client_message_id": body.get("client_message_id"),
                                     "created_at": operation["updated_at"]})
            elif operation["error_json"]:
                error = _redact(json.loads(operation["error_json"]))
                messages.append({"id": f"status:{operation['handle_id']}", "role": "status",
                                 "content": json.dumps(error, ensure_ascii=False), "attachments": [],
                                 "handle_id": operation["handle_id"],
                                 "client_message_id": body.get("client_message_id"),
                                 "created_at": operation["updated_at"]})
        for row in explicit:
            messages.append({"id": row["message_id"], "role": row["role"],
                             "content": native_authored.get(row["message_id"], row["content"]),
                             "attachments": json.loads(row["attachments_json"]), "handle_id": row["handle_id"],
                             "client_message_id": row["client_message_id"],
                             "created_at": row["created_at"]})
        messages.sort(key=lambda item: (item["created_at"], item["id"]))
        return {"conversation": conversation, "channel": "web-local-agent", "messages": messages,
                "authority": "SQLite operations/runtime_checkpoints/local_agent_messages"}

    def search_conversation(self, principal: Principal, conversation_id: str,
                            query: str, limit: int = 50) -> dict[str, Any]:
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise DomainFault(422, "CONVERSATION_SEARCH_INVALID", "validation",
                              "A bounded non-empty conversation query is required")
        limit = max(1, min(int(limit), 200))
        transcript = self.transcript(principal, conversation_id)
        needle = query.casefold().strip()
        matches = []
        for message in transcript["messages"]:
            content = str(message.get("content") or "")
            position = content.casefold().find(needle)
            if position < 0:
                continue
            start = max(0, position - 160)
            end = min(len(content), position + len(query) + 340)
            matches.append(_redact({
                "message_id": message.get("id"), "role": message.get("role"),
                "handle_id": message.get("handle_id"),
                "created_at": message.get("created_at"),
                "excerpt": content[start:end],
                "attachments": message.get("attachments") or [],
            }))
            if len(matches) >= limit:
                break
        return {"conversation_id": conversation_id, "query": query,
                "matches": matches, "truncated": len(matches) >= limit,
                "authority": "owner-scoped public transcript"}

    def create_conversation(self, principal: Principal, body: dict[str, Any], *, request_body=None) -> dict[str, Any]:
        """Create the authoritative Web Local Agent conversation before any client use."""
        title = body.get("title")
        if title is not None and (not isinstance(title, str) or len(title) > 500):
            raise DomainFault(422, "LOCAL_CONVERSATION_TITLE_INVALID", "validation",
                              "A bounded conversation title is required")
        request_identity = None
        admission = None
        if request_body is not None:
            # The route passes the actual parsed HTTP body, before adding a
            # generated conversation, project or account; no request field can
            # supply its own durable identity association.
            if (not isinstance(request_body.get('message'), str) or not request_body['message'].strip()
                    or not isinstance(request_body.get('client_message_id'), str) or not request_body['client_message_id']):
                raise DomainFault(422, 'INVALID_CHAT_REQUEST', 'validation', 'message and client_message_id are required')
            identity = self._selected_identity(principal)
            request_identity = {'body': dict(request_body), 'account_id': identity['identity_id']}
            def admission(connection, conversation_id, *, replay):
                self._admit_selected_conversation_account(connection, principal, conversation_id,
                    identity['identity_id'], replay=replay)
        conversation = self.store.create_conversation(
            principal, {"title": (title or "New local engineering conversation").strip(),
                        "channel_binding": "web-local-agent"}, request_identity=request_identity,
            conversation_admission=admission)
        self._conversation_account(principal, conversation["id"])
        project = self.ensure_conversation_project(principal, conversation["id"])
        return {**conversation, "temporary_project_id": project["id"],
                "temporary_project": project["data"]}

    def list_conversations(self, principal: Principal, status: str | None = None,
                           limit: int = 100) -> list[dict[str, Any]]:
        rows = self.store.list_conversations(principal, status, limit)
        selected = self._selected_identity(principal)["identity_id"]
        result = []
        for row in rows:
            if row["data"].get("channel_binding") != "web-local-agent":
                continue
            if self._conversation_account(principal, row["id"])["id"] != selected:
                continue
            project = self.ensure_conversation_project(principal, row["id"])
            result.append({**row, "temporary_project_id": project["id"],
                           "temporary_project": project["data"]})
        return result

    def _admit_selected_conversation_account(self, connection, principal, conversation_id, identity_id, *, replay):
        """Bind original Local account in the conversation creation transaction."""
        if not connection.in_transaction:
            raise DomainFault(409, 'LOCAL_ACCOUNT_ADMISSION_INVALID', 'concurrency', 'An original conversation transaction is required')
        current = connection.execute("SELECT i.identity_id FROM local_workspace_selection s JOIN local_workspace_identities i "
            "ON i.identity_id=s.identity_id AND i.owner_scope=s.owner_scope "
            "WHERE s.owner_scope=? AND s.principal_id=? AND i.status='ACTIVE'",
            (principal.owner_scope, principal.principal_id)).fetchone()
        if current is None or current['identity_id'] != identity_id:
            raise DomainFault(409, 'LOCAL_ACCOUNT_CHANGED', 'concurrency', 'Selected account changed during admission')
        prior = connection.execute('SELECT identity_id FROM local_conversation_accounts WHERE conversation_id=? AND owner_scope=?',
            (conversation_id, principal.owner_scope)).fetchone()
        if prior is not None and prior['identity_id'] == identity_id:
            return
        if replay or prior is not None:
            raise DomainFault(404, 'LOCAL_CONVERSATION_NOT_FOUND', 'not_found', 'Original conversation account binding differs')
        connection.execute('INSERT INTO local_conversation_accounts VALUES(?,?,?,?)',
            (conversation_id, principal.owner_scope, identity_id, utc_now()))

    def _conversation_account(self, principal: Principal, conversation_id: str) -> dict[str, Any]:
        """Bind every local conversation durably to exactly one selected local account."""
        self.store.get_conversation(principal, conversation_id)
        with self.store.connect() as connection:
            binding = connection.execute(
                "SELECT identity_id FROM local_conversation_accounts WHERE conversation_id=? AND owner_scope=?",
                (conversation_id, principal.owner_scope)).fetchone()
        if binding:
            return self._identity_view(self._selected_identity(principal, binding["identity_id"]))
        selected = self._selected_identity(principal)
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT OR IGNORE INTO local_conversation_accounts VALUES(?,?,?,?)",
                (conversation_id, principal.owner_scope, selected["identity_id"], utc_now()))
            binding = connection.execute(
                "SELECT identity_id FROM local_conversation_accounts WHERE conversation_id=? AND owner_scope=?",
                (conversation_id, principal.owner_scope)).fetchone()
            connection.commit()
        return self._identity_view(self._selected_identity(principal, binding["identity_id"]))

    def workflow(self, principal: Principal, conversation_id: str) -> dict[str, Any]:
        self.transcript(principal, conversation_id)  # channel and Scope authorization
        with self.store.connect() as connection:
            operations = connection.execute(
                "SELECT * FROM operations WHERE owner_scope=? AND conversation_id=? ORDER BY created_at",
                (principal.owner_scope, conversation_id)).fetchall()
            operations = [row for row in operations if row["kind"] == "chat"
                          or self.store.native_task_owned(row["handle_id"], principal.owner_scope,
                                                         connection=connection)]
            result = []
            for operation in operations:
                events = connection.execute(
                    "SELECT seq,event,data_json,created_at FROM operation_events WHERE handle_id=? ORDER BY seq",
                    (operation["handle_id"],)).fetchall()
                domain_events = connection.execute(
                    "SELECT event_id,event_type,occurred_at,payload_json FROM domain_events WHERE stream_id=? ORDER BY stream_seq",
                    (f"chain:{operation['handle_id']}",)).fetchall()
                public_operation = self.store.operation(principal, operation["handle_id"])
                result.append({"handle_id": operation["handle_id"], "kind": operation["kind"],
                               "communication_role": public_operation["communication_role"],
                               "task_outcome": _redact((public_operation.get("result") or {}).get("task_outcome")),
                               "status": operation["status"], "created_at": operation["created_at"],
                               "updated_at": operation["updated_at"],
                               "public_events": [{"seq": event["seq"], "event": event["event"],
                                                  "data": _redact(json.loads(event["data_json"])),
                                                  "created_at": event["created_at"]} for event in events],
                               "workflow_nodes": [{"id": event["event_id"], "type": event["event_type"],
                                                   "data": _redact(json.loads(event["payload_json"])),
                                                   "occurred_at": event["occurred_at"]} for event in domain_events]})
        return {"conversation_id": conversation_id, "channel": "web-local-agent", "operations": result}

    def _queue_view(self, principal: Principal, row) -> dict[str, Any]:
        with self.store.connect() as connection:
            attempts = connection.execute(
                "SELECT * FROM local_queue_attempts WHERE queue_id=? ORDER BY attempt", (row["queue_id"],)).fetchall()
        operation = None
        if row["handle_id"]:
            try:
                current = self.store.operation(principal, row["handle_id"])
                operation = {"handle_id": current["handle_id"], "status": current["status"],
                             "status_url": current["status_url"], "error": _redact(current.get("error"))}
            except DomainFault:
                operation = {"handle_id": row["handle_id"], "status": "missing", "error": None}
        return {"id": row["queue_id"], "version": row["version"], "position": row["position"],
                "status": row["status"], "message": row["message"], "attempt": row["attempt"],
                "conversation_id": row["conversation_id"], "operation": operation,
                "attempts": [{"attempt": item["attempt"], "handle_id": item["handle_id"],
                              "status": item["status"],
                              "error": _redact(json.loads(item["error_json"])) if item["error_json"] else None,
                              "created_at": item["created_at"], "updated_at": item["updated_at"]}
                             for item in attempts],
                "attachments": json.loads(row["attachments_json"]), "handle_id": row["handle_id"],
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def _queue_operation_terminal(self, handle_id: str) -> None:
        with self.store.connect() as connection:
            operation = connection.execute(
                "SELECT status,error_json FROM operations WHERE handle_id=?", (handle_id,)).fetchone()
        if not operation or operation["status"] not in {"completed", "failed", "canceled", "unknown"}:
            return
        queue_status = {"completed": "COMPLETED", "canceled": "CANCELED"}.get(operation["status"], "FAILED")
        now = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT queue_id,attempt,owner_scope FROM local_message_queue WHERE handle_id=?", (handle_id,)).fetchone()
            if row:
                connection.execute(
                    "UPDATE local_message_queue SET status=?,version=version+1,updated_at=? "
                    "WHERE queue_id=? AND handle_id=? AND status IN ('DISPATCHING','DISPATCHED')",
                    (queue_status, now, row["queue_id"], handle_id))
                connection.execute(
                    "UPDATE local_queue_attempts SET status=?,error_json=?,updated_at=? "
                    "WHERE queue_id=? AND attempt=? AND handle_id=?",
                    (queue_status, operation["error_json"], now, row["queue_id"], row["attempt"], handle_id))
                self.store._append_event(connection, f"local-queue:{row['queue_id']}",
                                         "local.queue_operation_terminal", "system:queue",
                                         {"queue_id": row["queue_id"], "attempt": row["attempt"],
                                          "handle_id": handle_id, "status": queue_status})
            connection.commit()

    def _reconcile_queue_operations(self, principal: Principal, conversation_id: str) -> None:
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT handle_id FROM local_message_queue WHERE owner_scope=? AND conversation_id=? "
                "AND status IN ('DISPATCHING','DISPATCHED') AND handle_id IS NOT NULL",
                (principal.owner_scope, conversation_id)).fetchall()
        for row in rows:
            self._queue_operation_terminal(row["handle_id"])

    def queue_list(self, principal: Principal, conversation_id: str) -> list[dict[str, Any]]:
        conversation = self.store.get_conversation(principal, conversation_id)
        if not conversation['data'].get('channel_binding'):
            with self.store.connect() as connection:
                rows = connection.execute(
                    "SELECT queue_id FROM local_message_queue WHERE owner_scope=? AND conversation_id=? "
                    "AND status<>'DELETED' ORDER BY position,created_at",
                    (principal.owner_scope, conversation_id)).fetchall()
            # Each accepted source retains its own original authority proof.
            return [self.queue_get(principal, row['queue_id']) for row in rows]
        self.transcript(principal, conversation_id)
        self._reconcile_queue_operations(principal, conversation_id)
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM local_message_queue WHERE owner_scope=? AND conversation_id=? "
                "AND status<>'DELETED' ORDER BY position,created_at",
                (principal.owner_scope, conversation_id)).fetchall()
        return [self._queue_view(principal, row) for row in rows]

    def queue_enqueue(self, principal: Principal, conversation_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.transcript(principal, conversation_id)
        message = body.get("message")
        attachments = body.get("attachments") or []
        if not isinstance(message, str) or not message.strip() or len(message) > 200_000:
            raise DomainFault(422, "QUEUE_MESSAGE_INVALID", "validation", "A bounded queue message is required")
        if not isinstance(attachments, list) or not all(isinstance(item, str) for item in attachments):
            raise DomainFault(422, "QUEUE_ATTACHMENTS_INVALID", "validation", "attachments must be string references")
        queue_id, now = new_id("queue"), utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            position = connection.execute(
                "SELECT COALESCE(MAX(position),0)+1 FROM local_message_queue WHERE owner_scope=? AND conversation_id=? "
                "AND status IN ('QUEUED','DISPATCHING')", (principal.owner_scope, conversation_id)).fetchone()[0]
            connection.execute(
                "INSERT INTO local_message_queue"
                "(queue_id,owner_scope,conversation_id,version,position,status,message,attachments_json,handle_id,created_at,updated_at,attempt) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                (queue_id, principal.owner_scope, conversation_id, 0, position, "QUEUED",
                 message.strip(), json.dumps(attachments), None, now, now))
            self.store._append_event(connection, f"local-queue:{conversation_id}", "local.message_queued",
                                     principal.principal_id,
                                     {"queue_id": queue_id, "position": position,
                                      "attachment_count": len(attachments)})
            connection.commit()
        return self.queue_get(principal, queue_id)

    def queue_get(self, principal: Principal, queue_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM local_message_queue WHERE queue_id=? AND owner_scope=?",
                                     (queue_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "QUEUE_ITEM_NOT_FOUND", "not_found", "Queue item was not found")
        conversation = self.store.get_conversation(principal, row["conversation_id"])
        if not conversation['data'].get('channel_binding') and row['handle_id']:
            # API-created conversations have no local-account presentation
            # binding. The existing queue/input receipts still authorize their
            # accepted Web work; do not fabricate an account or change channel.
            with self.store.connect() as connection:
                connection.execute('BEGIN')
                window = self.runtime.interrupt_service.input_window(principal, row['handle_id'], connection=connection)
                route = (window or {}).get('communication_route') or {}
                queued = connection.execute("SELECT actor_id FROM domain_events WHERE stream_id=? "
                    "AND event_type='local.message_queued' AND json_extract(payload_json,'$.queue_id')=? "
                    "AND json_extract(payload_json,'$.source_handle_id')=?",
                    ('local-queue:' + row['conversation_id'], queue_id, row['handle_id'])).fetchone()
                if (window is None or window['binding']['conversation_id'] != row['conversation_id']
                        or window['binding']['channel'] != 'web-local-agent'
                        or (window.get('admitted_principal') or {}).get('principal_id') != principal.principal_id
                        or route.get('kind') != 'MAILBOX' or route.get('intent') != 'NEW_WORK'
                        or queued is None or queued[0] != principal.principal_id):
                    raise DomainFault(403, 'COMMUNICATION_SOURCE_INVALID', 'authorization', 'Queue lacks original Web admission')
                from .communication_sources import web_payload
                payload = web_payload(connection, principal.owner_scope, row['handle_id'], window)
                if route.get('source_sha256') != _sha256(payload.encode()):
                    raise DomainFault(403, 'COMMUNICATION_SOURCE_INVALID', 'authorization', 'Queued source changed')
        else:
            self.transcript(principal, row["conversation_id"])
        if row["handle_id"] and row["status"] in {"DISPATCHING", "DISPATCHED"}:
            self._queue_operation_terminal(row["handle_id"])
            with self.store.connect() as connection:
                row = connection.execute("SELECT * FROM local_message_queue WHERE queue_id=? AND owner_scope=?",
                                         (queue_id, principal.owner_scope)).fetchone()
        return self._queue_view(principal, row)

    def queue_update(self, principal: Principal, queue_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = self.queue_get(principal, queue_id)
        expected, message = body.get("expected_version"), body.get("message")
        if expected != current["version"] or not isinstance(message, str) or not message.strip():
            raise DomainFault(409 if isinstance(expected, int) else 422, "QUEUE_VERSION_OR_MESSAGE_INVALID",
                              "conflict" if isinstance(expected, int) else "validation",
                              "Queue version is stale or message is invalid")
        editable = current["status"] in {"QUEUED", "FAILED", "CANCELED"}
        if not editable:
            raise DomainFault(409, "QUEUE_STATE_CONFLICT", "conflict",
                              "Only queued or failed items can be edited")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            position = current["position"]
            retained_source = None
            if current.get('handle_id') and current['status'] == 'QUEUED':
                source_window = self.runtime.interrupt_service.input_window(principal, current['handle_id'], connection=connection)
                if (source_window and source_window.get('communication_role') == 'message'
                        and (source_window.get('communication_route') or {}).get('state') == 'WAITING'):
                    retained_source = current['handle_id']
                    self.runtime.interrupt_service.enqueue(principal, retained_source, {
                        'message': message.strip(), 'client_message_id': f'queue-edit:{queue_id}:{expected}',
                        'classification': 'change_goal', 'mode': 'steer'}, connection=connection)
            if current["status"] != "QUEUED":
                position = connection.execute(
                    "SELECT COALESCE(MAX(position),0)+1 FROM local_message_queue WHERE owner_scope=? "
                    "AND conversation_id=? AND status IN ('QUEUED','DISPATCHING','DISPATCHED')",
                    (principal.owner_scope, current["conversation_id"])).fetchone()[0]
            changed = connection.execute(
                "UPDATE local_message_queue SET message=?,status='QUEUED',handle_id=?,position=?,"
                "version=version+1,updated_at=? WHERE queue_id=? AND owner_scope=? AND version=? "
                "AND status IN ('QUEUED','FAILED','CANCELED')",
                (message.strip(), retained_source, position, utc_now(), queue_id, principal.owner_scope, expected)).rowcount
            connection.commit()
        if not changed:
            raise DomainFault(409, "QUEUE_STATE_CONFLICT", "conflict", "Queue item changed or is dispatching")
        return self.queue_get(principal, queue_id)

    def queue_requeue(self, principal: Principal, queue_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = self.queue_get(principal, queue_id)
        if body.get("expected_version") != current["version"]:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Queue version is stale")
        if current["status"] not in {"FAILED", "CANCELED"}:
            raise DomainFault(409, "QUEUE_STATE_CONFLICT", "conflict",
                              "Only failed or canceled queue items can be requeued")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            position = connection.execute(
                "SELECT COALESCE(MAX(position),0)+1 FROM local_message_queue WHERE owner_scope=? "
                "AND conversation_id=? AND status IN ('QUEUED','DISPATCHING','DISPATCHED')",
                (principal.owner_scope, current["conversation_id"])).fetchone()[0]
            changed = connection.execute(
                "UPDATE local_message_queue SET status='QUEUED',handle_id=NULL,position=?,version=version+1,updated_at=? "
                "WHERE queue_id=? AND owner_scope=? AND version=? AND status IN ('FAILED','CANCELED')",
                (position, utc_now(), queue_id, principal.owner_scope, current["version"])).rowcount
            if changed:
                self.store._append_event(connection, f"local-queue:{queue_id}", "local.message_requeued",
                                         principal.principal_id,
                                         {"queue_id": queue_id, "previous_handle_id": current["handle_id"],
                                          "next_attempt": current["attempt"] + 1})
            connection.commit()
        if not changed:
            raise DomainFault(409, "QUEUE_STATE_CONFLICT", "conflict", "Queue item changed while requeueing")
        return self.queue_get(principal, queue_id)

    def queue_retry(self, principal: Principal, queue_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.queue_requeue(principal, queue_id, body)
        return self.queue_dispatch(principal, queue_id)

    def queue_move(self, principal: Principal, queue_id: str, body: dict[str, Any]) -> list[dict[str, Any]]:
        current = self.queue_get(principal, queue_id)
        direction = body.get("direction")
        if body.get("expected_version") != current["version"] or direction not in {"up", "down"}:
            raise DomainFault(409, "QUEUE_MOVE_CONFLICT", "conflict", "Queue version or direction is invalid")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            comparator, order = ("<", "DESC") if direction == "up" else (">", "ASC")
            other = connection.execute(
                f"SELECT * FROM local_message_queue WHERE owner_scope=? AND conversation_id=? AND status='QUEUED' "
                f"AND position {comparator} ? ORDER BY position {order} LIMIT 1",
                (principal.owner_scope, current["conversation_id"], current["position"])).fetchone()
            if other:
                connection.execute("UPDATE local_message_queue SET position=?,version=version+1,updated_at=? WHERE queue_id=?",
                                   (other["position"], utc_now(), queue_id))
                connection.execute("UPDATE local_message_queue SET position=?,version=version+1,updated_at=? WHERE queue_id=?",
                                   (current["position"], utc_now(), other["queue_id"]))
            connection.commit()
        with self.store.connect() as connection:
            row = connection.execute("SELECT conversation_id FROM local_message_queue WHERE queue_id=?", (queue_id,)).fetchone()
        return self.queue_list(principal, row["conversation_id"])

    def queue_delete(self, principal: Principal, queue_id: str, expected_version: int) -> dict[str, Any]:
        current = self.queue_get(principal, queue_id)
        if expected_version != current["version"]:
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Queue version is stale")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            changed = connection.execute(
                "UPDATE local_message_queue SET status='DELETED',version=version+1,updated_at=? "
                "WHERE queue_id=? AND owner_scope=? AND version=? AND status='QUEUED'",
                (utc_now(), queue_id, principal.owner_scope, expected_version)).rowcount
            if changed and current.get('handle_id'):
                self.runtime.interrupt_service.enqueue(principal, current['handle_id'], {
                    'message': 'Cancel this queued work.', 'client_message_id': f'queue-delete:{queue_id}:{expected_version}',
                    'classification': 'abort', 'mode': 'steer'}, connection=connection)
            connection.commit()
        if not changed:
            raise DomainFault(409, "QUEUE_STATE_CONFLICT", "conflict", "Queue item is already dispatching")
        if current.get('handle_id'):
            from .input_control import OperationInputControlAdapter
            OperationInputControlAdapter(self.store, self.runtime.interrupt_service, self.dispatcher,
                execution_control=self).apply_communication_cancel(principal, current['handle_id'])
        return {**current, "version": expected_version + 1, "status": "DELETED"}

    def resume_dispatched_communication(self, principal, handle_id):
        """Original Continuation consumes a previously committed queue admission."""
        with self.store.connect() as connection:
            queued = connection.execute("SELECT queue_id,conversation_id FROM local_message_queue WHERE owner_scope=? "
                "AND handle_id=? AND status='DISPATCHED'", (principal.owner_scope, handle_id)).fetchone()
            if queued is None:
                return False
            window = self.runtime.interrupt_service.input_window(principal, handle_id, connection=connection)
            route = (window or {}).get('communication_route') or {}
            admitted = connection.execute("SELECT actor_id FROM domain_events WHERE stream_id=? "
                "AND event_type='local.message_queued' AND json_extract(payload_json,'$.queue_id')=? "
                "AND json_extract(payload_json,'$.source_handle_id')=?",
                ('local-queue:' + queued['conversation_id'], queued['queue_id'], handle_id)).fetchone()
            if admitted is None and route.get('intent') != 'NEW_WORK':
                # Ordinary user queues continue through generic Runtime recovery.
                return False
            if admitted is None or admitted['actor_id'] != principal.principal_id:
                raise DomainFault(403, 'COMMUNICATION_SOURCE_INVALID', 'authorization', 'Original queue source receipt is unavailable')
            if (window is None or window.get('communication_role') != 'work'
                    or route.get('kind') != 'MAILBOX' or route.get('intent') != 'NEW_WORK' or route.get('state') != 'WORK'
                    or (window.get('admitted_principal') or {}).get('principal_id') != principal.principal_id):
                raise DomainFault(409, 'COMMUNICATION_ROUTE_INVALID', 'concurrency', 'Original queue admission changed')
            from .communication_sources import web_payload, sha
            payload = web_payload(connection, principal.owner_scope, handle_id, window)
            if route.get('source_sha256') != sha(payload):
                raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Accepted queue source changed')
            checkpoint = connection.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE owner_scope=? AND handle_id=?',
                (principal.owner_scope, handle_id)).fetchone()
            try:
                saved = json.loads(checkpoint[0]) if checkpoint is not None else None
                body = saved.get('body') if isinstance(saved, dict) else None
                if not isinstance(body, dict):
                    raise ValueError('Original Runtime body is missing')
            except (TypeError, ValueError) as exc:
                raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency',
                                  'Original queued Runtime checkpoint is unavailable') from exc
        self.runtime.submit_existing(principal, handle_id, body)
        return True

    def queue_dispatch(self, principal: Principal, queue_id: str, *, continuation_owned=False) -> dict[str, Any]:
        current = self.queue_get(principal, queue_id)
        with self.store.connect() as connection:
            row = connection.execute("SELECT conversation_id FROM local_message_queue WHERE queue_id=?", (queue_id,)).fetchone()
            from .communication_sources import work_handles
            active = work_handles(connection, principal.owner_scope, row['conversation_id'],
                                  principal.principal_id, exclude=current.get('handle_id'))
        if active:
            raise DomainFault(409, "CONVERSATION_OPERATION_ACTIVE", "conflict",
                              "The queue remains durable until the active operation reaches a terminal state")
        web_owner = (self.runtime.web_task_entry_resolver(principal.owner_scope)
                     if callable(getattr(self.runtime, 'web_task_entry_resolver', None)) else None)
        attempt, now = current["attempt"] + 1, utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE local_message_queue SET status='DISPATCHING',attempt=?,version=version+1,updated_at=? "
                "WHERE queue_id=? AND owner_scope=? AND version=? AND status='QUEUED'",
                (attempt, now, queue_id, principal.owner_scope, current["version"])).rowcount
            if changed:
                if current.get('handle_id'):
                    self.runtime.interrupt_service.promote_web_communication(principal, current['handle_id'], connection=connection)
                    if web_owner is not None:
                        saved = connection.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE owner_scope=? AND handle_id=?',
                            (principal.owner_scope, current['handle_id'])).fetchone()
                        accepted_body = json.loads(saved[0])['body'] if saved else None
                        if not isinstance(accepted_body, dict):
                            raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Original Web checkpoint is missing')
                        web_owner.admit_web(principal, current['handle_id'], accepted_body, connection=connection)
                    recovery = self.dispatcher.continuation.prepare_operation_recovery(current['handle_id'], connection=connection)
                    if recovery != 'ready':
                        raise DomainFault(409, 'CONTINUATION_NOT_READY', 'concurrency', 'Original communication continuation is not ready')
                connection.execute(
                    "INSERT INTO local_queue_attempts(queue_id,attempt,handle_id,status,error_json,created_at,updated_at) "
                    "VALUES(?,?,NULL,'DISPATCHING',NULL,?,?)", (queue_id, attempt, now, now))
                if current.get('handle_id'):
                    # Queue admission and the original READY node commit together.
                    # Runtime execution is consumed only by the Continuation owner.
                    connection.execute("UPDATE local_message_queue SET status='DISPATCHED',updated_at=? WHERE queue_id=?",
                                       (now, queue_id))
                    connection.execute("UPDATE local_queue_attempts SET handle_id=?,status='DISPATCHED',updated_at=? "
                                       "WHERE queue_id=? AND attempt=?", (current['handle_id'], now, queue_id, attempt))
                    self.store._append_event(connection, f"local-queue:{queue_id}", "local.message_dispatched",
                        principal.principal_id, {'queue_id': queue_id, 'attempt': attempt, 'handle_id': current['handle_id']})
            connection.commit()
        if not changed:
            raise DomainFault(409, "QUEUE_STATE_CONFLICT", "conflict", "Queue item is not dispatchable")
        if current.get('handle_id'):
            if not continuation_owned:
                self.runtime.continuation_scheduler_tick()
            return {"queue_item": self.queue_get(principal, queue_id),
                    "operation": self.store.operation(principal, current['handle_id'])}
        try:
            handle, _ = self.runtime.submit(principal, {"conversation_id": row["conversation_id"],
                "message": current["message"], "client_message_id": f"queue:{queue_id}:attempt:{attempt}",
                "channel": "web-local-agent", "attachments": current["attachments"],
                "queue_id": queue_id, "queue_attempt": attempt})
        except Exception as exc:
            failed_at = utc_now()
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                error = {"code": type(exc).__name__, "message": "Queue dispatch could not create an operation"}
                connection.execute(
                    "UPDATE local_message_queue SET status='FAILED',version=version+1,updated_at=? WHERE queue_id=?",
                    (failed_at, queue_id))
                connection.execute(
                    "UPDATE local_queue_attempts SET status='FAILED',error_json=?,updated_at=? "
                    "WHERE queue_id=? AND attempt=?",
                    (json.dumps(error), failed_at, queue_id, attempt))
                connection.commit()
            raise
        dispatched_at = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE local_message_queue SET status='DISPATCHED',handle_id=?,version=version+1,updated_at=? "
                "WHERE queue_id=? AND attempt=? AND status='DISPATCHING'",
                (handle["handle_id"], dispatched_at, queue_id, attempt))
            connection.execute(
                "UPDATE local_queue_attempts SET handle_id=?,status='DISPATCHED',updated_at=? "
                "WHERE queue_id=? AND attempt=? AND status='DISPATCHING'",
                (handle["handle_id"], dispatched_at, queue_id, attempt))
            self.store._append_event(connection, f"local-queue:{queue_id}", "local.message_dispatched",
                                     principal.principal_id,
                                     {"queue_id": queue_id, "attempt": attempt,
                                      "handle_id": handle["handle_id"]})
            connection.commit()
        self._queue_operation_terminal(handle["handle_id"])
        return {"queue_item": self.queue_get(principal, queue_id), "operation": handle}

    def _interrupt_target(self, principal: Principal, handle_id: str, body: dict[str, Any]):
        # Admission and exact-retry semantics belong to the durable input owner.
        # A status read here races completion after an input has been accepted.
        self.store.operation(principal, handle_id)
        if not isinstance(body, dict):
            raise DomainFault(422, "INTERRUPT_BODY_INVALID", "validation", "The request body must be an object")
        message, client_id = body.get("message"), body.get("client_message_id")
        if not isinstance(message, str) or not message.strip() or not isinstance(client_id, str) or not client_id:
            raise DomainFault(422, "INTERRUPT_INVALID", "validation", "message and client_message_id are required")
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT conversation_id,kind FROM operations WHERE handle_id=? AND owner_scope=?",
                (handle_id, principal.owner_scope)).fetchone()
        if not row or (row["kind"] != "chat" and not self.store.native_task_owned(handle_id, principal.owner_scope)) or not row["conversation_id"]:
            raise DomainFault(409, "INTERRUPT_KIND_UNSUPPORTED", "conflict", "This handle is not an active local chat")
        conversation = self.store.get_conversation(principal, row["conversation_id"])
        if (conversation["data"].get("channel_binding") != "web-local-agent"
                and not (self.store.native_task_owned(handle_id, principal.owner_scope)
                         and not conversation["data"].get("channel_binding"))):
            raise DomainFault(403, "LOCAL_CHANNEL_REQUIRED", "authorization", "QQ operations are excluded")
        return row, message.strip(), client_id.strip()

    def validate_interrupt_operation(self, principal: Principal, handle_id: str,
                                     body: dict[str, Any]) -> None:
        """Check the local ingress boundary before committing a shared input."""
        self._interrupt_target(principal, handle_id, body)

    def interrupt_operation(self, principal: Principal, handle_id: str, body: dict[str, Any]) -> dict[str, Any]:
        row, message, client_id = self._interrupt_target(principal, handle_id, body)
        if getattr(self.runtime, "interrupt_service", None) is not None:
            accepted = self.runtime.observe_committed_followup(
                principal, handle_id, client_id, message.strip())
        else:
            accepted = self.runtime.enqueue_followup(handle_id, message.strip(),
                {"channel": "web-local-agent", "client_message_id": client_id})
        if not accepted:
            raise DomainFault(409, "FOLLOWUP_WINDOW_CLOSED", "conflict",
                              "The runtime no longer accepts follow-ups for this handle")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # An accepted revision may already have completed before this local
            # projection runs. Its journal receipt remains a successful result.
            current = connection.execute("SELECT status FROM operations WHERE handle_id=? AND owner_scope=?",
                                         (handle_id, principal.owner_scope)).fetchone()
            if current["status"] not in {"accepted", "queued", "running", "waiting"}:
                connection.rollback()
                return self.store.operation(principal, handle_id)
            try:
                connection.execute("INSERT INTO local_agent_messages VALUES(?,?,?,?,?,?,?,?,?)",
                                   (new_id("message"), principal.owner_scope, row["conversation_id"], handle_id,
                                    client_id, "user", message.strip(), json.dumps(body.get("attachments") or []), utc_now()))
            except Exception as exc:
                connection.rollback()
                if type(exc).__name__ == "IntegrityError":
                    return self.store.operation(principal, handle_id)
                raise
            self.store._append_event(connection, f"chain:{handle_id}", "local.followup_accepted",
                                     principal.principal_id,
                                     {"client_message_hash": _sha256(client_id.encode()), "channel": "web-local-agent"},
                                     correlation_id=handle_id)
            connection.commit()
        self.store.append_operation_event(handle_id, "intermediate_reply", {"stage": "followup_accepted"})
        fence = self.dispatcher.interrupt_handle_resources(
            principal, handle_id, mode="pause", reason="user_followup")
        self._persist_resource_fence(principal, handle_id, fence)
        result = self.store.operation(principal, handle_id)
        result["resource_fence"] = fence
        return result

    def abort_operation(self, principal: Principal, handle_id: str, reason: str | None) -> dict[str, Any]:
        self.store.operation(principal, handle_id)
        canceled = self.store.cancel_operation(principal, handle_id, reason or "user_abort")
        fence = self.dispatcher.interrupt_handle_resources(
            principal, handle_id, mode="cancel", reason=reason or "user_abort")
        self._persist_resource_fence(principal, handle_id, fence)
        canceled["resource_fence"] = fence
        return canceled

    def stop_operation(self, principal: Principal, handle_id: str,
                       reason: str | None = None) -> dict[str, Any]:
        operation = self.store.operation(principal, handle_id)
        if operation["status"] not in {"accepted", "queued", "running", "waiting"}:
            raise DomainFault(409, "OPERATION_NOT_ACTIVE", "conflict", "Only an active operation can be stopped")
        now = utc_now()
        error = {"code": "USER_STOPPED", "category": "interrupt",
                 "message": reason or "Operation stopped by user", "retryable": True}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            checkpoint = connection.execute(
                "SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?",
                (handle_id, principal.owner_scope)).fetchone()
            if not checkpoint:
                connection.rollback()
                raise DomainFault(409, "CHECKPOINT_NOT_AVAILABLE", "conflict",
                                  "The operation has no durable checkpoint to resume")
            changed = connection.execute(
                "UPDATE operations SET status='partial',error_json=?,updated_at=? "
                "WHERE handle_id=? AND owner_scope=? AND status IN ('accepted','queued','running','waiting')",
                (json.dumps(error, ensure_ascii=False), now, handle_id, principal.owner_scope)).rowcount
            if not changed:
                connection.rollback()
                return self.store.operation(principal, handle_id)
            value = json.loads(checkpoint["checkpoint_json"])
            value["user_stop"] = {"reason": reason or "user_stop", "stopped_at": now,
                                  "resume_same_intent": True}
            connection.execute(
                "UPDATE runtime_checkpoints SET stage='user_stopped',checkpoint_json=?,updated_at=? "
                "WHERE handle_id=? AND owner_scope=?",
                (json.dumps(value, ensure_ascii=False), now, handle_id, principal.owner_scope))
            self.store._append_event(connection, f"chain:{handle_id}", "checkpoint.written",
                                     principal.principal_id,
                                     {"stage": "user_stopped", "resume_same_intent": True},
                                     correlation_id=handle_id)
            self.store._append_event(connection, f"chain:{handle_id}", "node.partial",
                                     principal.principal_id, {"reason": "user_stop"},
                                     correlation_id=handle_id)
            connection.commit()
        self.store.append_operation_event(handle_id, "waiting",
                                          {"reason": "USER_STOPPED", "retryable": True})
        fence = self.dispatcher.interrupt_handle_resources(
            principal, handle_id, mode="pause", reason=reason or "user_stop")
        self._persist_resource_fence(principal, handle_id, fence)
        result = self.store.operation(principal, handle_id)
        result["resource_fence"] = fence
        return result

    def _persist_resource_fence(self, principal: Principal, handle_id: str,
                                fence: dict[str, Any]) -> None:
        if (not isinstance(fence, dict) or fence.get("handle_id") != handle_id
                or not isinstance(fence.get("quiescent_verified"), bool)):
            raise DomainFault(503, "QUIESCENCE_SNAPSHOT_UNAVAILABLE", "dependency",
                              "Execution resource fence is invalid", retryable=True)
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            checkpoint = connection.execute(
                "SELECT activation_epoch,checkpoint_json FROM runtime_checkpoints "
                "WHERE handle_id=? AND owner_scope=?", (handle_id, principal.owner_scope)).fetchone()
            durable = dict(fence)
            epoch = int(checkpoint["activation_epoch"]) if checkpoint else 0
            durable["activation_epoch"] = epoch
            now = utc_now()
            if checkpoint:
                value = json.loads(checkpoint["checkpoint_json"])
                value["resource_fence"] = durable
                connection.execute(
                    "UPDATE runtime_checkpoints SET checkpoint_json=?,updated_at=? "
                    "WHERE handle_id=? AND owner_scope=? AND activation_epoch=?",
                    (json.dumps(value, ensure_ascii=False), now, handle_id,
                     principal.owner_scope, epoch))
            connection.execute(
                "INSERT INTO local_operation_resource_fences VALUES(?,?,?,?,?) "
                "ON CONFLICT(handle_id) DO UPDATE SET activation_epoch=excluded.activation_epoch,"
                "fence_json=excluded.fence_json,committed_at=excluded.committed_at "
                "WHERE local_operation_resource_fences.owner_scope=excluded.owner_scope",
                (handle_id, principal.owner_scope, epoch,
                 json.dumps(durable, ensure_ascii=False), now))
            self.store._append_event(
                connection, f"chain:{handle_id}", "operation.resources_fenced",
                principal.principal_id,
                {key: durable.get(key) for key in (
                    "handle_id", "mode", "activation_epoch", "process_aborted",
                    "terminated_process_ids", "active_process_count_before",
                    "active_process_count_after", "provider_requests_canceled",
                    "fenced_at", "fence_ms", "quiescent_verified")},
                correlation_id=handle_id)
            connection.commit()

    def operation_quiescence(self, principal: Principal, handle_id: str) -> dict[str, Any]:
        operation = self.store.operation(principal, handle_id)
        if operation["status"] not in {"partial", "waiting"}:
            raise DomainFault(409, "OPERATION_NOT_PAUSED", "conflict",
                              "Quiescence is available only for a paused operation")
        with self.store.connect() as connection:
            checkpoint = connection.execute(
                "SELECT activation_epoch,stage,checkpoint_json,updated_at FROM runtime_checkpoints "
                "WHERE handle_id=? AND owner_scope=?", (handle_id, principal.owner_scope)).fetchone()
            fence_row = connection.execute(
                "SELECT activation_epoch,fence_json,committed_at FROM local_operation_resource_fences "
                "WHERE handle_id=? AND owner_scope=?", (handle_id, principal.owner_scope)).fetchone()
        if not checkpoint:
            raise DomainFault(409, "QUIESCENCE_FENCE_NOT_COMMITTED", "conflict",
                              "Paused operation has no durable resource fence")
        fence = json.loads(fence_row["fence_json"]) if fence_row else None
        epoch = int(checkpoint["activation_epoch"])
        if (not isinstance(fence, dict) or int(fence_row["activation_epoch"]) != epoch
                or fence.get("activation_epoch") != epoch):
            raise DomainFault(409, "QUIESCENCE_FENCE_NOT_COMMITTED", "conflict",
                              "Paused operation resource fence is not committed")
        snapshot = self.dispatcher.handle_resource_state(principal, handle_id)
        quiescent = bool(snapshot["quiescent"] and fence.get("quiescent_verified"))
        public_fence = {key: fence.get(key) for key in (
            "process_aborted", "provider_requests_canceled", "terminated_handles",
            "terminated_process_ids", "fence_ms")}
        return {
            "handle_id": handle_id, "operation_status": operation["status"],
            "checkpoint_id": "checkpoint:" + _sha256(checkpoint["checkpoint_json"].encode()),
            "checkpoint_stage": checkpoint["stage"],
            "activation_epoch": epoch, **snapshot, "quiescent": quiescent,
            "interrupt_fence": public_fence,
        }

    def continue_operation(self, principal: Principal, handle_id: str, body: dict[str, Any], *,
                           _connection=None, _communication_source=None) -> dict[str, Any]:
        references = body.get("attachments")
        if references is not None and (not isinstance(references, list) or len(references) > 64
                or not all(isinstance(reference, str) for reference in references)):
            raise DomainFault(422, "INPUT_REFS_INVALID", "validation", "Continuation attachments must be a bounded list of references")
        if (_connection is None) != (_communication_source is None):
            raise DomainFault(409, "COMMUNICATION_SOURCE_INVALID", "authorization", "Continuation source and original transaction must be supplied together")
        if _connection is not None:
            if not _connection.in_transaction or not _communication_source:
                raise DomainFault(409, "COMMUNICATION_SOURCE_INVALID", "authorization", "Original communication transaction is required")
            source = self.runtime.interrupt_service.input_window(principal, _communication_source, connection=_connection)
            route = (source or {}).get("communication_route") or {}
            proof = (source or {}).get("accepted_source") or {}
            if (route.get("kind") != "CONTINUE" or route.get("target_handle_id") != handle_id
                    or source.get("communication_role") != "message"
                    or source["binding"]["participant_id"] != principal.principal_id
                    or proof.get("client_message_id") != body.get("client_message_id")
                    or proof.get("message") != body.get("message")
                    or (proof.get("attachments") or []) != (body.get("attachments") or [])):
                raise DomainFault(409, "COMMUNICATION_SOURCE_INVALID", "authorization", "Continuation differs from accepted Web source")
        operation = self.store.operation(principal, handle_id)
        with self.store.connect() as connection:
            row = connection.execute("SELECT conversation_id,kind FROM operations WHERE handle_id=? AND owner_scope=?",
                                     (handle_id, principal.owner_scope)).fetchone()
        if not row or (row["kind"] != "chat" and not self.store.native_task_owned(handle_id, principal.owner_scope)) or not row["conversation_id"]:
            raise DomainFault(409, "CONTINUE_KIND_UNSUPPORTED", "conflict", "Only local chat handles can continue here")
        conversation = self.store.get_conversation(principal, row["conversation_id"])
        if (conversation["data"].get("channel_binding") != "web-local-agent"
                and not (self.store.native_task_owned(handle_id, principal.owner_scope)
                         and not conversation["data"].get("channel_binding"))):
            raise DomainFault(403, "LOCAL_CHANNEL_REQUIRED", "authorization", "QQ operations are excluded")
        stopped_waiting = (operation["status"] == "waiting"
            and (operation.get("error") or {}).get("code") in {"RUNTIME_INPUT_STOPPED", "RESOURCE_BUDGET_PAUSED"})
        if operation["status"] == "waiting" and not stopped_waiting:
            recovery = self.runtime.recover()
            refreshed = self.store.operation(principal, handle_id)
            if refreshed["status"] not in {"accepted", "running", "completed"}:
                raise DomainFault(409, "CONTINUATION_NOT_REQUEUED", "conflict",
                                  "The persisted checkpoint could not be resumed", details=recovery)
            return refreshed
        reconciled_unknown = False
        if operation["status"] == "unknown":
            operation_error = operation.get("error") if isinstance(operation, dict) else None
            with self.store.connect() as connection:
                unresolved = connection.execute(
                    "SELECT execution_id FROM tool_executions WHERE handle_id=? AND owner_scope=? "
                    "AND status IN ('INTENT','DISPATCHED','LOST','UNKNOWN') LIMIT 1",
                    (handle_id, principal.owner_scope)).fetchone()
            if (not principal.is_operator or body.get("operator_retry_approval") is not True
                    or (operation_error or {}).get("code") != "SIDE_EFFECT_UNKNOWN" or unresolved):
                raise DomainFault(409, "UNKNOWN_REQUIRES_RECONCILIATION", "conflict",
                                  "An UNKNOWN side effect must be reconciled before continuing")
            reconciled_unknown = True
        if operation["status"] not in _TERMINAL and operation["status"] != "partial" and not stopped_waiting:
            raise DomainFault(409, "OPERATION_STILL_ACTIVE", "conflict", "Use interrupt while the operation is active")
        client_id = body.get("client_message_id") or body.get("idempotency_key")
        action = body.get("continuation_action")
        if not isinstance(client_id, str) or not client_id:
            raise DomainFault(422, "CONTINUE_MESSAGE_REQUIRED", "validation",
                              "A client_message_id is required for a terminal continuation")
        if operation["status"] in {"canceled", "failed", "partial"} or reconciled_unknown or stopped_waiting:
            with self.store._write_lock, (nullcontext(_connection) if _connection is not None else self.store.connect()) as connection:
                if _connection is None:
                    connection.execute("BEGIN IMMEDIATE")
                current = connection.execute(
                    "SELECT status,error_json FROM operations WHERE handle_id=? AND owner_scope=?",
                    (handle_id, principal.owner_scope)).fetchone()
                checkpoint_row = connection.execute(
                    "SELECT activation_epoch,checkpoint_json FROM runtime_checkpoints "
                    "WHERE handle_id=? AND owner_scope=?", (handle_id, principal.owner_scope)).fetchone()
                if current and (current["status"] in {"accepted", "running"} or
                        (current["status"] == "waiting" and not (stopped_waiting and
                         json.loads(current["error_json"] or "{}").get("code") in {"RUNTIME_INPUT_STOPPED", "RESOURCE_BUDGET_PAUSED"}))):
                    if _connection is not None:
                        raise DomainFault(409, "COMMUNICATION_FENCE_STALE", "concurrency", "Continuation target is already active")
                    connection.rollback()
                    return self.store.operation(principal, handle_id)
                if checkpoint_row:
                    checkpoint = json.loads(checkpoint_row["checkpoint_json"])
                    operation_error = operation.get("error") if isinstance(operation, dict) else None
                    error_details = (operation_error or {}).get("details") or {}
                    provider_error = error_details.get("provider_error") or {}
                    if (provider_error.get("classification") == "provider_state_field_required"
                            or "reasoning_content" in str(provider_error.get("message") or "")):
                        checkpoint["messages"], removed = _strip_legacy_reasoning_tool_units(
                            checkpoint.get("messages") or [])
                        if removed:
                            checkpoint["messages"].append({"role": "system", "content": json.dumps({
                                "runtime_provider_state_recovery": {
                                    "removed_legacy_tool_messages": removed,
                                    "reason": "missing_provider_reasoning_content",
                                    "authoritative_evidence": "completed_tools and persisted receipts",
                                    "required_action": "Continue without reconstructing or inventing reasoning content."}},
                                ensure_ascii=False)})
                            checkpoint["active_repair"] = {}
                            checkpoint["failure_counts"] = {}
                            checkpoint["tool_batch"] = {}
                    if operation["status"] in {"partial", "unknown"} or stopped_waiting:
                        partial_repair = checkpoint.get("active_repair") or {}
                        partial_tool = str(partial_repair.get("tool_id") or "")
                        already_disabled = partial_tool in {
                            str(item) for item in (checkpoint.get("body") or {}).get(
                                "disabled_tool_ids") or []}
                        preserve_process_recovery = bool(
                            not already_disabled and
                            partial_repair.get("error_code") in {
                                "PROCESS_EXIT_NONZERO", "RECOVERY_STRATEGY_REQUIRED"}
                            and partial_repair.get("call_signature"))
                        disable_partial_tool = (not preserve_process_recovery and
                                                (partial_tool == "python.execute" or
                                                 partial_tool.startswith("compile.") or
                                                partial_repair.get("error_code") ==
                                                 "TOOL_RETRY_CIRCUIT_OPEN"))
                        if (disable_partial_tool and partial_tool
                                and isinstance(checkpoint.get("body"), dict)):
                            disabled = {str(item) for item in
                                        checkpoint["body"].get("disabled_tool_ids") or []}
                            disabled.add(partial_tool)
                            checkpoint["body"]["disabled_tool_ids"] = sorted(disabled)
                            checkpoint["messages"].append({"role": "system", "content": json.dumps({
                                "runtime_tool_disabled": {"tool_id": partial_tool,
                                    "reason": partial_repair.get("error_code"),
                                    "required_action": "Use another exact tool or final synthesis; this tool is unavailable."}},
                                ensure_ascii=False)})
                            checkpoint["active_repair"] = {}
                            checkpoint["failure_counts"] = {}
                            checkpoint["tool_batch"] = {}
                        checkpoint["prior_activation_iteration"] = int(checkpoint.get("iteration", 0))
                        checkpoint["iteration"] = 0
                        checkpoint["messages"] = [item for item in (checkpoint.get("messages") or [])
                                                  if "runtime_final_synthesis" not in str(item.get("content") or "")]
                        previous_repair = checkpoint.get("active_repair") or {}
                        previous_tool = previous_repair.get("tool_id")
                        checkpoint["messages"], trimmed = _trim_incomplete_provider_tail(
                            checkpoint["messages"])
                        if trimmed:
                            checkpoint["continuation_trimmed_incomplete_messages"] = trimmed
                        if trimmed or previous_tool:
                            recovery_action = (
                                "Use the existing receipt. Change arguments or a relevant file, switch to a read-only diagnostic, or obtain explicit operator approval before retrying."
                                if preserve_process_recovery else
                                "Do not call python.execute again in this activation. Use process.run with "
                                "the project-scoped interpreter, or synthesize the final answer from completed evidence."
                                if previous_tool == "python.execute" else
                                "Do not repeat the prior invalid call. Use workspace.list or a different exact file "
                                "path, or synthesize the final answer from completed evidence.")
                            checkpoint["messages"].append({"role": "system", "content": json.dumps({
                                "runtime_continuation_recovery": {
                                    "trimmed_incomplete_tool_messages": trimmed,
                                    "previous_error_code": previous_repair.get("error_code"),
                                    "previous_tool": previous_tool,
                                    "required_action": recovery_action}}, ensure_ascii=False)})
                        if (previous_tool == "python.execute" and not preserve_process_recovery
                                and isinstance(checkpoint.get("body"), dict)):
                            disabled = {str(item) for item in
                                        checkpoint["body"].get("disabled_tool_ids") or []}
                            disabled.add("python.execute")
                            checkpoint["body"]["disabled_tool_ids"] = sorted(disabled)
                        if not preserve_process_recovery:
                            checkpoint["active_repair"] = {}
                            checkpoint["failure_counts"] = {}
                        checkpoint["tool_batch"] = {}
                        if reconciled_unknown:
                            checkpoint["messages"].append({"role": "system", "content": json.dumps({
                                "runtime_unknown_reconciled": {
                                    "reason": "all_tool_executions_terminalized",
                                    "operator_retry_approval": True,
                                    "required_action": "Use existing receipts and collect only missing evidence."}},
                                ensure_ascii=False)})
                        if preserve_process_recovery:
                            if body.get("operator_retry_approval") is True and not principal.is_operator:
                                connection.rollback()
                                raise DomainFault(
                                    403, "OPERATOR_RETRY_APPROVAL_REQUIRED", "authorization",
                                    "Only an operator may approve an unchanged failed process retry")
                            checkpoint.setdefault("body", {})["operator_retry_approval"] = bool(
                                body.get("operator_retry_approval") is True and principal.is_operator)
                            checkpoint["messages"].append({"role": "system", "content": json.dumps({
                                "runtime_process_recovery": {
                                    "error_code": partial_repair.get("error_code"),
                                    "failed_call_signature": partial_repair.get("call_signature"),
                                    "stderr_summary": partial_repair.get("stderr_summary") or {},
                                    "relevant_file_hashes": partial_repair.get("relevant_file_hashes") or {},
                                    "existing_receipt_refs": partial_repair.get("receipt_refs") or [],
                                    "required_action": "Change arguments or a relevant file, use a read-only diagnostic, or obtain explicit operator approval before retrying the failed call."}},
                                ensure_ascii=False)})
                        progress = checkpoint.get("progress_state")
                        if isinstance(progress, dict):
                            progress["stalled_iterations"] = 0
                            progress["changed"] = False
                    tool_call = checkpoint.get("pending_tool_call")
                    if isinstance(tool_call, dict) and isinstance(tool_call.get("function"), dict):
                        try:
                            arguments = json.loads(tool_call["function"].get("arguments") or "{}")
                        except json.JSONDecodeError:
                            arguments = {}
                        for key in ("approval_id", "resource_grant_id", "lease_id", "fencing_token"):
                            arguments.pop(key, None)
                        tool_call = json.loads(json.dumps(tool_call))
                        tool_call["function"]["arguments"] = json.dumps(arguments, ensure_ascii=False)
                        checkpoint["pending_tool_call"] = tool_call
                    checkpoint.pop("pending_authorization", None)
                    continuation_bindings = []
                    if body.get("attachments"):
                        from src.adapters.sqlite.v5_runtime.native_inputs import NativeInputReferencePort
                        continuation_bindings = NativeInputReferencePort(self.store).resolve(
                            body["attachments"], principal.owner_scope, connection=connection)
                        references = [item["source_ref"] for item in continuation_bindings]
                        request_body = checkpoint.setdefault("body", {})
                        request_body["attachments"] = list(dict.fromkeys(
                            list(request_body.get("attachments") or []) + references))
                        bindings = request_body.setdefault("_native_input_bindings", [])
                        for binding in continuation_bindings:
                            if binding not in bindings:
                                bindings.append(binding)
                        checkpoint.setdefault("messages", []).append(
                            self.runtime.attachment_context_message(references, role="user"))
                    continuation_message = body.get("message")
                    if isinstance(continuation_message, str) and continuation_message.strip():
                        continuation_message = continuation_message.strip()
                        previous_message = connection.execute(
                            "SELECT handle_id,content,attachments_json FROM local_agent_messages "
                            "WHERE owner_scope=? AND client_message_id=?",
                            (principal.owner_scope, client_id)).fetchone()
                        if previous_message and ((previous_message["handle_id"] != handle_id
                                                  and (_communication_source is None or previous_message["handle_id"] != _communication_source))
                                                 or previous_message["content"] != continuation_message
                                                 or json.loads(previous_message["attachments_json"]) != (body.get("attachments") or [])):
                            raise DomainFault(409, "IDEMPOTENCY_CONFLICT", "conflict",
                                              "Continuation message id was already used with different content")
                        if _communication_source is not None:
                            checkpoint.setdefault("messages", []).append({"role": "user", "content": continuation_message})
                        if previous_message is None and _communication_source is None:
                            # Persist the new instruction with the resumed checkpoint so
                            # a restart cannot lose it or replay it as a new request.
                            checkpoint.setdefault("messages", []).append({
                                "role": "user", "content": continuation_message})
                            connection.execute("INSERT INTO local_agent_messages VALUES(?,?,?,?,?,?,?,?,?)",
                                (new_id("message"), principal.owner_scope, row["conversation_id"], handle_id,
                                 client_id, "user", continuation_message,
                                 json.dumps(body.get("attachments") or []), utc_now()))
                    epoch = int(checkpoint_row["activation_epoch"]) + 1
                    checkpoint["activation_epoch"] = epoch
                    checkpoint["continuation_request"] = {
                        "action": "resume_checkpoint", "source_handle_id": handle_id,
                        "client_message_id_hash": _sha256(client_id.encode()), "requested_at": utc_now()}
                    now = utc_now()
                    changed = connection.execute(
                        "UPDATE operations SET status='accepted',result_json=NULL,error_json=NULL,updated_at=? "
                        "WHERE handle_id=? AND owner_scope=? AND (status IN ('canceled','failed','partial','unknown') "
                        "OR (status='waiting' AND json_extract(error_json,'$.code') IN ('RUNTIME_INPUT_STOPPED','RESOURCE_BUDGET_PAUSED')))",
                        (now, handle_id, principal.owner_scope)).rowcount
                    if changed:
                        connection.execute(
                            "UPDATE runtime_checkpoints SET activation_epoch=?,stage='continuation_requested',"
                            "checkpoint_json=?,updated_at=? WHERE handle_id=? AND owner_scope=?",
                            (epoch, json.dumps(checkpoint, ensure_ascii=False), now,
                             handle_id, principal.owner_scope))
                        from . import runtime_ownership
                        runtime_ownership.fence_for_admitted_resume(
                            self.store, connection, handle_id, principal.owner_scope,
                            epoch, principal.principal_id)
                        self.store._append_event(connection, f"chain:{handle_id}", "continuation.requested",
                                                 principal.principal_id,
                                                 {"source_handle_id": handle_id, "activation_epoch": epoch,
                                                  "action": "resume_checkpoint", "owner_scope": principal.owner_scope,
                                                  "input_bindings": continuation_bindings}, correlation_id=handle_id)
                        self.store._append_public_event(connection, handle_id, "recovery",
                                                        {"stage": "continuation_requested",
                                                         "activation_epoch": epoch},
                                                        principal.principal_id)
                    if _connection is not None:
                        if not changed:
                            raise DomainFault(409, "COMMUNICATION_FENCE_STALE", "concurrency", "Continuation target changed before checkpoint admission")
                        return {"handle_id": handle_id, "status": "accepted", "activation_epoch": epoch}
                    connection.commit()
                    recovery = self.runtime.recover()
                    refreshed = self.store.operation(principal, handle_id)
                    if refreshed["status"] not in {"accepted", "running", "waiting", "completed"}:
                        raise DomainFault(409, "CONTINUATION_NOT_REQUEUED", "conflict",
                                          "The durable checkpoint could not be resumed", details=recovery)
                    return refreshed
                if _connection is not None:
                    raise DomainFault(409, "CONTINUATION_CHECKPOINT_MISSING", "conflict", "Continuation requires the original runtime checkpoint")
                connection.rollback()
        if _connection is not None:
            raise DomainFault(409, "OPERATION_NOT_SUSPENDED", "conflict", "Natural continuation cannot create a new task")
        message = body.get("message")
        if isinstance(message, str) and message.strip():
            continuation_action = "follow_up"
            message = message.strip()
        elif action in {"resume_context", "follow_up"} or operation["status"] == "completed":
            continuation_action = "resume_context"
            message = ("Continue from the prior operation's durable task context and completed result. "
                       "Treat this as a structured continuation request, not as a literal user message.")
        else:
            raise DomainFault(422, "CONTINUE_MESSAGE_REQUIRED", "validation",
                              "A checkpoint resume or explicit continuation request is required")
        new_handle, _ = self.runtime.submit(principal, {"conversation_id": row["conversation_id"],
                                      "message": message, "client_message_id": client_id,
                                      "channel": "web-local-agent", "continuation_of": handle_id,
                                      "continuation_action": continuation_action,
                                      "display_user_message": continuation_action == "follow_up",
                                      "project_id": body.get("project_id"),
                                      "attachments": body.get("attachments") or []})
        self.store.runtime_event(new_handle["handle_id"], "local.continuation_created", principal.principal_id,
                                 {"previous_handle_id": handle_id, "conversation_id": row["conversation_id"]})
        return new_handle


__all__ = ["LocalAgentApplicationPort"]
