"""Immutable, task-scoped archives for original complete context batches.

This owner does not decide which evidence may leave the provider view.  The
caller must verify original tool observations and retain live/uncertain state.
It only persists exact JSON values and serves their public read projection.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat

from backend.domain import DomainFault


PREFIX = "context-history:"
HEX = re.compile(r"[a-fA-F0-9]{64}\Z")


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _public(value):
    """Never expose owner/private metadata through the ordinary model reader."""
    if isinstance(value, dict):
        return {key: _public(item) for key, item in value.items()
                if not key.startswith("_")}
    if isinstance(value, list):
        return [_public(item) for item in value]
    return value


class HistoryArchive:
    def __init__(self, store, root, *, data_dir=None):
        self.store = store
        self.root = Path(root).resolve(strict=True)
        data = Path(data_dir) if data_dir is not None else self.root / "data"
        if not data.exists():
            data.mkdir(mode=0o700)
        if data.is_symlink() or data.resolve(strict=True) != data or not data.is_dir():
            raise RuntimeError("History archive requires the canonical deployment data directory")
        self.path = data / "context-history.sqlite"
        if self.path.exists() or self.path.is_symlink():
            self._check_file()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self.path, flags, 0o600)
        except FileExistsError:
            self._check_file()
        else:
            os.close(descriptor)
        self._check_file()
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE IF NOT EXISTS context_history_archives(
                owner_scope TEXT NOT NULL,
                handle_id TEXT NOT NULL,
                archive_sha256 TEXT NOT NULL,
                batch_json TEXT NOT NULL,
                PRIMARY KEY(owner_scope, handle_id, archive_sha256)
            ) WITHOUT ROWID""")
            db.execute("""CREATE TABLE IF NOT EXISTS context_history_selections(
                owner_scope TEXT NOT NULL,
                handle_id TEXT NOT NULL,
                archive_sha256 TEXT NOT NULL,
                PRIMARY KEY(owner_scope, handle_id, archive_sha256)
            ) WITHOUT ROWID""")

    def _check_file(self):
        item = self.path.lstat()
        if self.path.is_symlink() or not stat.S_ISREG(item.st_mode):
            raise RuntimeError("History archive must be a regular deployment-owned file")

    @contextmanager
    def _db(self, *, readonly=False):
        self._check_file()
        db = sqlite3.connect(self.path.as_uri() + ("?mode=ro" if readonly else "?mode=rw"),
                             uri=True, timeout=20)
        try:
            yield db
            if not readonly:
                db.commit()
        except BaseException:
            if not readonly:
                db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def _task(self, principal, handle_id, *, connection=None):
        scope = getattr(principal, "owner_scope", None)
        if not isinstance(scope, str) or not scope or not isinstance(handle_id, str) or not handle_id:
            self._invalid()
        borrowed = connection is not None
        if borrowed and not connection.in_transaction:
            self._invalid()
        with (nullcontext(connection) if borrowed else self.store.connect()) as tx:
            if not borrowed:
                tx.execute("BEGIN")
            if tx.execute("SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?",
                          (handle_id, scope)).fetchone() is None:
                self._missing()
            yield scope

    @staticmethod
    def _batch(batch):
        """An archive is one full assistant/tool batch, never injected rules."""
        if not isinstance(batch, (list, tuple)) or len(batch) < 2:
            HistoryArchive._invalid()
        if any(not isinstance(message, dict) for message in batch):
            HistoryArchive._invalid()
        if batch[0].get("role") != "assistant" or any(message.get("role") != "tool" for message in batch[1:]):
            HistoryArchive._invalid()
        calls = batch[0].get("tool_calls")
        if not isinstance(calls, list) or not calls or any(not isinstance(call, dict) for call in calls):
            HistoryArchive._invalid()
        ids = [call.get("id") for call in calls]
        if (any(not isinstance(value, str) or not value for value in ids)
                or len(ids) != len(set(ids))
                or ids != [message.get("tool_call_id") for message in batch[1:]]):
            HistoryArchive._invalid()
        try:
            text = _canonical(list(batch))
        except (TypeError, ValueError, OverflowError):
            HistoryArchive._invalid()
        # A JSON round trip fixes the exact persisted JSON value contract.
        if not isinstance(json.loads(text), list):
            HistoryArchive._invalid()
        return text

    def archive(self, principal, handle_id, batch):
        text = self._batch(batch)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with self._task(principal, handle_id) as scope, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO context_history_archives VALUES(?,?,?,?)",
                       (scope, handle_id, digest, text))
            stored = db.execute("SELECT batch_json FROM context_history_archives "
                "WHERE owner_scope=? AND handle_id=? AND archive_sha256=?",
                (scope, handle_id, digest)).fetchone()
            if stored is None or stored[0] != text:
                self._changed()
        return PREFIX + digest, digest

    def selected(self, principal, handle_id):
        """Previously accepted provider-view decisions, never inferred from archive existence."""
        with self._task(principal, handle_id) as scope, self._db(readonly=True) as db:
            rows = db.execute("SELECT archive_sha256 FROM context_history_selections "
                "WHERE owner_scope=? AND handle_id=? ORDER BY archive_sha256", (scope, handle_id)).fetchall()
        result = set()
        for row in rows:
            if not isinstance(row[0], str) or HEX.fullmatch(row[0]) is None:
                self._changed()
            result.add(row[0].lower())
        return result

    def select(self, principal, handle_id, digests):
        """Commit selections only after the full provider view passed its original budget owner."""
        values = tuple(dict.fromkeys(digests))
        if any(not isinstance(value, str) or HEX.fullmatch(value) is None for value in values):
            self._invalid()
        newly_selected = []
        with self._task(principal, handle_id) as scope, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            for digest in values:
                row = db.execute("SELECT batch_json FROM context_history_archives "
                    "WHERE owner_scope=? AND handle_id=? AND archive_sha256=?",
                    (scope, handle_id, digest.lower())).fetchone()
                if row is None:
                    self._missing()
                if hashlib.sha256(row[0].encode('utf-8')).hexdigest() != digest.lower():
                    self._changed()
                inserted = db.execute("INSERT OR IGNORE INTO context_history_selections VALUES(?,?,?)",
                    (scope, handle_id, digest.lower()))
                if inserted.rowcount:
                    newly_selected.append((digest.lower(),row[0]))

        # Original cold selection is committed before indexing is queued. Index
        # failure cannot undo evidence or make the provider view over budget.
        bridge = getattr(self.store,'context_history_rag',None)
        if bridge is not None:
            for digest,text in newly_selected:
                try:
                    bridge.archive(principal.owner_scope,handle_id,'context-history:'+digest,text)
                except Exception as exc:
                    self.store.runtime_event(handle_id,'context_history.index_enqueue_failed',principal.principal_id,
                        {'error_type':type(exc).__name__,'error_code':getattr(exc,'code',None),'source_ref':'context-history:'+digest})

    def read(self, principal, handle_id, arguments, *, connection=None):
        allowed = {"source_ref", "expected_sha256", "offset", "max_chars", "view"}
        if not isinstance(arguments, dict) or set(arguments) - allowed:
            self._invalid()
        source, expected = arguments.get("source_ref"), arguments.get("expected_sha256")
        offset, size = arguments.get("offset", 0), arguments.get("max_chars", 12000)
        view = arguments.get("view", "tool_result_json")
        if (not isinstance(source, str) or not source.startswith(PREFIX)
                or HEX.fullmatch(source[len(PREFIX):]) is None
                or not isinstance(expected, str) or HEX.fullmatch(expected) is None
                or type(offset) is not int or not 0 <= offset <= 2**63-1
                or type(size) is not int or not 1 <= size <= 12000
                or view != "tool_result_json"):
            self._invalid()
        source_digest = source[len(PREFIX):].lower()
        with self._task(principal, handle_id, connection=connection) as scope, self._db(readonly=True) as db:
            row = db.execute("SELECT batch_json FROM context_history_archives "
                "WHERE owner_scope=? AND handle_id=? AND archive_sha256=?",
                (scope, handle_id, source_digest)).fetchone()
            if row is None:
                self._missing()
            text = row[0]
            if not isinstance(text, str):
                self._changed()
            actual = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if not (secrets.compare_digest(actual, source_digest)
                    and secrets.compare_digest(actual, expected.lower())):
                self._changed()
            try:
                batch = json.loads(text)
                if self._batch(batch) != text:
                    self._changed()
            except (ValueError, TypeError):
                self._changed()
        public = _canonical({"messages": _public(batch)})
        end = min(offset + size, len(public))
        next_call = ({"tool_id": "tool.result.read", "arguments": {
            "source_ref": source, "expected_sha256": actual,
            "offset": end, "max_chars": size}} if end < len(public) else None)
        return {"status": "ok", "content": {
            "source_ref": source, "source_sha256": actual,
            "source_status": "archived_context_batch",
            "format": "context_history_json", "trust": "tool_output_untrusted_data",
            "evidence_status": "read_of_archived_context_not_new_execution",
            "hash_scope": "complete_private_canonical_batch",
            "text_scope": "public_batch_projection_without_private_keys",
            "public_projection_sha256": hashlib.sha256(public.encode("utf-8")).hexdigest(),
            "text": public[offset:end], "offset": offset,
            "total_chars": len(public), "has_more": next_call is not None,
            "next_call": next_call}}

    @staticmethod
    def _invalid():
        raise DomainFault(422, "TOOL_RESULT_QUERY_INVALID", "validation", "Invalid context history query")

    @staticmethod
    def _missing():
        raise DomainFault(404, "TOOL_RESULT_SOURCE_NOT_FOUND", "not_found", "Context history is unavailable in this task")

    @staticmethod
    def _changed():
        raise DomainFault(409, "TOOL_RESULT_HASH_MISMATCH", "conflict", "Archived context history no longer matches its evidence")
