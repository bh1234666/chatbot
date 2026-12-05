"""Foreground-waiting public reads with an owner-fenced late-result inbox.

This owner never edits a transcript, grants tool success, resumes a task or
sends a reply. The Runtime must pair the deferred call and consume a ready
result in the same transaction as its checkpoint/evidence update.
"""
from __future__ import annotations

from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import threading
import time
from typing import Any, Callable, Mapping
import uuid


TOOLS = frozenset({'web.search', 'network.fetch'})
_SECRET_KEYS = frozenset({'authorization', 'proxy_authorization', 'api_key', 'apikey',
    'password', 'secret', 'cookie', 'cookies', 'credentials', 'credential', 'execution_token'})


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _hash(value):
    raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False,
        sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _public_result(value):
    """Keep tool data, never request headers, credentials or exception objects."""
    def clean(item):
        if isinstance(item, dict):
            return {key: clean(child) for key, child in item.items()
                    if str(key).lower().replace('-', '_') not in _SECRET_KEYS}
        if isinstance(item, (list, tuple)):
            return [clean(child) for child in item]
        return item
    if type(value) is not dict or value.get('status') not in {'ok', 'failed'}:
        raise ValueError('Expected a completed public read result')
    result = clean({key: value[key] for key in
        ('status', 'content', 'receipts', 'usage', '_fetched_document') if key in value})
    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':'), allow_nan=False)
    # The existing network reader is bounded to 4 MiB of source bytes. This
    # bound concerns retained result storage, never accepted-task termination.
    if len(encoded.encode('utf-8')) > 16 * 1024 * 1024:
        raise ValueError('Public read result exceeds retained storage capacity')
    return encoded


@dataclass(frozen=True)
class SearchBinding:
    owner_scope: str
    handle_id: str
    activation_epoch: int
    execution_token: str = field(repr=False)

    def __post_init__(self):
        if (not self.owner_scope or not self.handle_id or not self.execution_token
                or type(self.activation_epoch) is not int or self.activation_epoch < 0):
            raise ValueError('An exact current Runtime binding is required')

    @property
    def token_sha256(self):
        return _hash(self.execution_token)


@dataclass(frozen=True)
class SearchOutcome:
    # ready is actual completed tool data; deferred is not success or failure.
    kind: str
    ticket: Mapping[str, Any]
    result: dict[str, Any] | None = None


class BackgroundSearchService:
    """One Runtime's read jobs; durable receipts never become new user input."""

    def __init__(self, store, *, instance_id: str | None = None):
        self.store = store
        self.instance_id = instance_id or 'search-runtime-' + str(uuid.uuid4())
        self._lock = threading.RLock()
        self._events: dict[str, threading.Event] = {}
        self._threads: set[threading.Thread] = set()
        self._stopping = threading.Event()
        with store._write_lock, store.connect() as tx:
            tx.executescript('''
                CREATE TABLE IF NOT EXISTS runtime_background_search(
                    ticket_id TEXT PRIMARY KEY, owner_scope TEXT NOT NULL,
                    handle_id TEXT NOT NULL, activation_epoch INTEGER NOT NULL,
                    execution_token_sha256 TEXT NOT NULL, instance_id TEXT NOT NULL,
                    call_id TEXT NOT NULL, tool_id TEXT NOT NULL, call_sha256 TEXT NOT NULL,
                    input_sha256 TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL, foreground_deferred INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT, result_sha256 TEXT, reason TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(owner_scope,handle_id,activation_epoch,call_id));
                CREATE INDEX IF NOT EXISTS runtime_background_search_owner
                ON runtime_background_search(owner_scope,handle_id,activation_epoch,status);
            ''')

    def _active(self, tx, binding):
        from . import runtime_ownership
        operation = tx.execute('SELECT o.status,c.activation_epoch FROM operations o '
            'JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope '
            'WHERE o.handle_id=? AND o.owner_scope=?',
            (binding.handle_id, binding.owner_scope)).fetchone()
        owner = runtime_ownership.read(self.store, tx, binding.handle_id)
        return bool(operation and operation['status'] == 'running'
            and operation['activation_epoch'] == binding.activation_epoch
            and owner and runtime_ownership.live(owner)
            and owner['owner_scope'] == binding.owner_scope
            and owner['activation_epoch'] == binding.activation_epoch
            and owner['execution_token'] == binding.execution_token)

    @staticmethod
    def _belongs(row, binding):
        return bool(row and row['owner_scope'] == binding.owner_scope
            and row['handle_id'] == binding.handle_id
            and row['activation_epoch'] == binding.activation_epoch
            and row['execution_token_sha256'] == binding.token_sha256)

    @staticmethod
    def _ticket(row):
        return {key: row[key] for key in ('ticket_id', 'handle_id', 'activation_epoch',
            'call_id', 'tool_id', 'call_sha256', 'status', 'foreground_deferred',
            'result_sha256', 'reason', 'created_at', 'updated_at')}

    def _outcome(self, row):
        status = row['status']
        return SearchOutcome({'DISPATCHED': 'deferred', 'READY': 'ready',
            'CONSUMED': 'consumed', 'INTERRUPTED': 'interrupted',
            'DISCARDED': 'discarded'}[status], self._ticket(row),
            json.loads(row['result_json']) if status == 'READY' and row['result_json'] else None)

    def invoke(self, binding: SearchBinding, tool_call: Mapping[str, Any], *,
               foreground_timeout_seconds: float, run: Callable[[], dict[str, Any]],
               input_sha256: str = '', canonical_tool_id: str | None = None) -> SearchOutcome:
        """Wait for the normal timeout; only an unfinished read is then deferred.

        ``run`` must perform only the admitted public read, with its separately
        bounded transport lifetime. A matching call never executes twice.
        """
        if (type(foreground_timeout_seconds) not in {int, float}
                or not math.isfinite(foreground_timeout_seconds) or foreground_timeout_seconds <= 0):
            raise ValueError('Foreground timeout must be positive and finite')
        function = tool_call.get('function') or {}
        tool_id, call_id = canonical_tool_id or function.get('name'), tool_call.get('id')
        if tool_id not in TOOLS or not isinstance(call_id, str) or not call_id:
            raise ValueError('Only an original web.search/network.fetch call is admitted')
        digest = _hash(tool_call)
        started = time.monotonic()
        with self._lock:
            if self._stopping.is_set():
                raise RuntimeError('Background search owner is stopping')
            with self.store._write_lock, self.store.connect() as tx:
                tx.execute('BEGIN IMMEDIATE')
                if not self._active(tx, binding):
                    raise ValueError('Background search Runtime binding is stale')
                row = tx.execute('SELECT * FROM runtime_background_search WHERE owner_scope=? '
                    'AND handle_id=? AND activation_epoch=? AND call_id=?',
                    (binding.owner_scope, binding.handle_id, binding.activation_epoch, call_id)).fetchone()
                if row:
                    if not self._belongs(row, binding) or row['call_sha256'] != digest:
                        raise ValueError('Original background search call binding changed')
                    if row['status'] != 'DISPATCHED' or row['foreground_deferred']:
                        return self._outcome(row)
                    ticket_id = row['ticket_id']
                    event = self._events.get(ticket_id)
                    if event is None:
                        # A persisted reservation never authorizes a second
                        # dispatch after a process restart or lost worker.
                        tx.execute("UPDATE runtime_background_search SET status='INTERRUPTED',"
                            "reason='worker_not_owned',updated_at=? WHERE ticket_id=?", (_now(), ticket_id))
                        row = tx.execute('SELECT * FROM runtime_background_search WHERE ticket_id=?', (ticket_id,)).fetchone()
                        return self._outcome(row)
                else:
                    previous = tx.execute('SELECT * FROM runtime_background_search WHERE owner_scope=? '
                        'AND handle_id=? AND call_id=? ORDER BY created_at DESC LIMIT 1',
                        (binding.owner_scope, binding.handle_id, call_id)).fetchone()
                    if previous:
                        # A new activation is not authority to replay the same
                        # durable call. Recovery must explicitly transfer it.
                        return SearchOutcome('interrupted', self._ticket(previous))
                    ticket_id = 'background-search-' + str(uuid.uuid4())
                    event = self._events[ticket_id] = threading.Event()
                    now = _now()
                    tx.execute('INSERT INTO runtime_background_search(ticket_id,owner_scope,handle_id,'
                        'activation_epoch,execution_token_sha256,instance_id,call_id,tool_id,call_sha256,'
                        'status,created_at,updated_at,input_sha256) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (ticket_id, binding.owner_scope, binding.handle_id, binding.activation_epoch,
                         binding.token_sha256, self.instance_id, call_id, tool_id, digest, 'DISPATCHED', now, now,
                         input_sha256))
                    context = copy_context()
                    worker = threading.Thread(target=lambda: context.run(self._run, ticket_id, binding, run, event),
                        name='background-search:' + ticket_id, daemon=True)
                    self._threads.add(worker)
                    # The reservation is committed before any HTTP dispatch.
                    tx.commit()
                    try:
                        worker.start()
                    except BaseException:
                        self._threads.discard(worker)
                        event.set()
                        tx.execute("UPDATE runtime_background_search SET status='INTERRUPTED',"
                            "reason='worker_start_failed',updated_at=? WHERE ticket_id=?", (_now(), ticket_id))
                        raise
        returned_in_time = event.wait(max(0.0, foreground_timeout_seconds - (time.monotonic() - started)))
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            row = tx.execute('SELECT * FROM runtime_background_search WHERE ticket_id=?', (ticket_id,)).fetchone()
            if not self._active(tx, binding):
                tx.execute("UPDATE runtime_background_search SET status='DISCARDED',result_json=NULL,"
                    "reason='owner_inactive',updated_at=? WHERE ticket_id=? AND status IN ('DISPATCHED','READY')",
                    (_now(), ticket_id))
            elif row['status'] == 'DISPATCHED' or not returned_in_time and row['status'] == 'READY':
                tx.execute('UPDATE runtime_background_search SET foreground_deferred=1,updated_at=? WHERE ticket_id=?',
                           (_now(), ticket_id))
            final_row = tx.execute('SELECT * FROM runtime_background_search WHERE ticket_id=?', (ticket_id,)).fetchone()
            if not returned_in_time and final_row['status'] in {'DISPATCHED', 'READY'}:
                return SearchOutcome('deferred', self._ticket(final_row))
            return self._outcome(final_row)

    def _run(self, ticket_id, binding, run, event):
        try:
            try:
                encoded = _public_result(run())
            except Exception as exc:
                from .domain import DomainFault
                error = {
                    'code': 'BACKGROUND_SEARCH_READ_FAILED', 'category': 'dependency',
                    'message': 'Background read failed; inspect the original source or choose another strategy',
                    'details': {'exception_type': type(exc).__name__}, 'retryable': True}
                if isinstance(exc, DomainFault):
                    # Public-read adapters already produce bounded safe DomainFault
                    # diagnostics. Preserve their category rather than masking a
                    # DNS/scope/HTTP failure as another generic timeout.
                    error = {'code': exc.code, 'category': exc.category, 'message': exc.message,
                             'retryable': exc.retryable, 'details': exc.details}
                encoded = _public_result({'status': 'failed', 'content': {'error': error}, 'receipts': []})
            with self.store._write_lock:
                # shutdown owns this same writer before the Store pool closes.
                # A retained socket may finish afterwards, but must not reopen
                # the closed database or publish an unhandled thread error.
                if self._stopping.is_set():
                    return
                with self.store.connect() as tx:
                    tx.execute('BEGIN IMMEDIATE')
                    row = tx.execute('SELECT * FROM runtime_background_search WHERE ticket_id=?', (ticket_id,)).fetchone()
                    if not self._belongs(row, binding) or row['status'] != 'DISPATCHED':
                        return
                    accepted = self._active(tx, binding)
                    tx.execute('UPDATE runtime_background_search SET status=?,result_json=?,result_sha256=?,'
                        'reason=?,updated_at=? WHERE ticket_id=? AND status=\'DISPATCHED\'',
                        ('READY' if accepted else 'DISCARDED', encoded if accepted else None,
                         _hash(encoded) if accepted else None, None if accepted else 'owner_inactive', _now(), ticket_id))
        finally:
            event.set()
            with self._lock:
                self._threads.discard(threading.current_thread())
                self._events.pop(ticket_id, None)

    def ready(self, binding: SearchBinding) -> list[SearchOutcome]:
        """Nonblocking polling at a Runtime model/commit boundary, never a wake."""
        with self.store.connect() as tx:
            if not self._active(tx, binding):
                return []
            rows = tx.execute("SELECT * FROM runtime_background_search WHERE owner_scope=? AND handle_id=? "
                "AND activation_epoch=? AND execution_token_sha256=? AND status='READY' ORDER BY created_at,ticket_id",
                (binding.owner_scope, binding.handle_id, binding.activation_epoch, binding.token_sha256)).fetchall()
            return [self._outcome(row) for row in rows]

    def get(self, binding: SearchBinding, ticket_id: str, *, connection=None) -> SearchOutcome | None:
        """Read one exact ticket, without granting it transcript admission."""
        def read(tx):
            if not self._active(tx, binding):
                return None
            row = tx.execute('SELECT * FROM runtime_background_search WHERE ticket_id=?', (ticket_id,)).fetchone()
            return self._outcome(row) if self._belongs(row, binding) else None
        if connection is not None:
            return read(connection)
        with self.store.connect() as tx:
            return read(tx)

    def consume(self, binding: SearchBinding, ticket_id: str, result_sha256: str, *, connection) -> bool:
        """Join the caller's checkpoint/evidence transaction; never commit alone."""
        if not connection.in_transaction:
            raise ValueError('Original Runtime checkpoint transaction is required')
        row = connection.execute('SELECT * FROM runtime_background_search WHERE ticket_id=?', (ticket_id,)).fetchone()
        if (not self._active(connection, binding) or not self._belongs(row, binding)
                or row['status'] != 'READY' or row['result_sha256'] != result_sha256):
            return False
        connection.execute("UPDATE runtime_background_search SET status='CONSUMED',result_json=NULL,updated_at=? "
            "WHERE ticket_id=? AND status='READY'", (_now(), ticket_id))
        return True

    def recover_interrupted(self, binding: SearchBinding, *, previous_execution_token_sha256: str) -> list[dict[str, Any]]:
        """Mark the prior worker's pending reads; never redispatch or adopt late data.

        The Runtime recovery owner supplies the prior checkpoint's token digest.
        Already READY/CONSUMED results stay durable for that owner's explicit
        checkpoint recovery; they are not silently rebound to a newer epoch.
        """
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            if not self._active(tx, binding):
                raise ValueError('Recovery requires the current Runtime owner')
            rows = tx.execute("SELECT * FROM runtime_background_search WHERE owner_scope=? AND handle_id=? "
                "AND execution_token_sha256=? AND instance_id<>? AND status='DISPATCHED'",
                (binding.owner_scope, binding.handle_id, previous_execution_token_sha256, self.instance_id)).fetchall()
            for row in rows:
                tx.execute("UPDATE runtime_background_search SET status='INTERRUPTED',reason='process_restarted',"
                           "updated_at=? WHERE ticket_id=? AND status='DISPATCHED'", (_now(), row['ticket_id']))
            return [self._ticket(tx.execute('SELECT * FROM runtime_background_search WHERE ticket_id=?',
                (row['ticket_id'],)).fetchone()) for row in rows]

    def recover_ticket(self, binding: SearchBinding, ticket: Mapping[str, Any], *,
                       call_sha256: str, connection) -> bool:
        """Transfer READY only through the original checkpoint recovery owner.

        The caller must have restored this ticket and exact call from the same
        operation's durable transcript, before accepting any changed input.
        A dead in-flight HTTP request is interrupted, never replayed.
        """
        if not connection.in_transaction or not self._active(connection, binding):
            return False
        row = connection.execute('SELECT * FROM runtime_background_search WHERE ticket_id=?',
                                 (ticket.get('ticket_id'),)).fetchone()
        if (row is None or row['owner_scope'] != binding.owner_scope or row['handle_id'] != binding.handle_id
                or row['call_id'] != ticket.get('call_id') or row['call_sha256'] != call_sha256
                or row['activation_epoch'] != ticket.get('activation_epoch')
                or row['status'] not in {'DISPATCHED', 'READY', 'INTERRUPTED'}):
            return False
        if row['instance_id'] == self.instance_id and self._belongs(row, binding):
            return True
        state = 'READY' if row['status'] == 'READY' else 'INTERRUPTED'
        connection.execute('UPDATE runtime_background_search SET activation_epoch=?,execution_token_sha256=?,'
            'instance_id=?,status=?,reason=?,updated_at=? WHERE ticket_id=?',
            (binding.activation_epoch, binding.token_sha256, self.instance_id, state,
             None if state == 'READY' else 'process_restarted', _now(), row['ticket_id']))
        return True

    def discard(self, binding: SearchBinding, *, reason='task_finished', connection=None):
        """Can join finalization: late workers cannot publish after this closes."""
        def apply(tx):
            tx.execute("UPDATE runtime_background_search SET status='DISCARDED',result_json=NULL,reason=?,updated_at=? "
                "WHERE owner_scope=? AND handle_id=? AND activation_epoch=? AND execution_token_sha256=? "
                "AND status IN ('DISPATCHED','READY')", (reason, _now(), binding.owner_scope,
                binding.handle_id, binding.activation_epoch, binding.token_sha256))
        if connection is not None:
            if not connection.in_transaction:
                raise ValueError('Finalization must use its original transaction')
            apply(connection)
        else:
            with self.store._write_lock, self.store.connect() as tx:
                tx.execute('BEGIN IMMEDIATE');apply(tx)

    def shutdown(self):
        """Fence current jobs without waiting for sockets or creating new work."""
        self._stopping.set()
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("UPDATE runtime_background_search SET status='INTERRUPTED',reason='runtime_shutdown',"
                "updated_at=? WHERE instance_id=? AND status='DISPATCHED'", (_now(), self.instance_id))
        with self._lock:
            for event in self._events.values():
                event.set()
            return {'active_read_threads': sum(thread.is_alive() for thread in self._threads),
                    'late_results_fenced': True}
