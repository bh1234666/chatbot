"""Exclusive SQLite connection leases with bounded idle reuse.

Idle capacity limits retained resources, never the number of admitted callers.
Every busy lease has its own connection, including nested leases on one thread.
"""
from __future__ import annotations

from collections import deque
import re
import sqlite3
import threading
import time
import weakref

from . import storage_timing


_SESSION_PRAGMAS = frozenset({"query_only", "foreign_keys", "busy_timeout", "synchronous"})
_UNSAFE_SQL = re.compile(r"\b(?:ATTACH|DETACH|TEMP|TEMPORARY)\b", re.I)
_COMMENTS = re.compile(r"/\*.*?\*/|--[^\r\n]*", re.S)
_PRAGMA = re.compile(r"\s*PRAGMA\s+(?:main\s*\.\s*)?(\w+)\s*(.*)\Z", re.I | re.S)
_INSPECTION_PRAGMAS = frozenset({
    "table_info", "table_xinfo", "index_info", "index_xinfo", "index_list",
    "foreign_key_list", "foreign_key_check", "database_list", "compile_options",
})


def _observe(stage, callback, *args):
    started = time.monotonic()
    try:
        return callback(*args)
    finally:
        ended = time.monotonic()
        if ended - started >= storage_timing.REPORT_SECONDS:
            storage_timing._report(
                'sqlite', stage=stage, wall_ms=round((ended-started)*1000, 3),
                callsite=storage_timing._caller(), started_monotonic=started,
                ended_monotonic=ended)


def unwrap_connection(value):
    """Expose only a current concrete lease to an existing exact-type guard.

    The caller must retain its original transaction and provenance checks.
    A raw escape disables reuse, because its cursors/settings cannot be tracked.
    """
    if type(value) is ConnectionLease:
        value._check()
        value._pool._assert_current(value._token, value._connection)
        value._reusable = False
        return value._connection
    return value


class SQLiteConnectionPool:
    def __init__(self, database_path, *, max_idle=32):
        if type(max_idle) is not int or max_idle < 0:
            raise ValueError("max_idle must be a nonnegative integer")
        self.database_path = database_path
        self.max_idle = max_idle
        self._lock = threading.Lock()
        self._idle = deque()
        self._active = {}
        self._closed = False
        self._retain_idle = True
        self._high_water = 0
        self._created = self._reused = self._discarded = 0

    @staticmethod
    def _reset(connection, *, pragmas=_SESSION_PRAGMAS):
        # Clear caller callbacks before cleanup so an old cancellation/authorizer
        # cannot affect the next lease or prevent rollback of abandoned work.
        connection.set_authorizer(None)
        connection.set_progress_handler(None, 0)
        connection.set_trace_callback(None)
        if connection.in_transaction:
            connection.rollback()
        connection.isolation_level = None
        connection.row_factory = sqlite3.Row
        connection.text_factory = str
        # Each execute crosses SQLite's GIL boundary. Under concurrent work,
        # resetting unchanged settings can extend a writer lease substantially.
        # A new connection resets all settings; tracked leases reset only those
        # mentioned by their SQL, including failed setting attempts.
        for name, value in (("query_only", "OFF"), ("foreign_keys", "ON"),
                            ("busy_timeout", "15000"), ("synchronous", "FULL")):
            if name in pragmas:
                connection.execute("PRAGMA " + name + "=" + value).close()

    def acquire(self):
        token = object()
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("SQLite connection pool is closed")
            connection = self._idle.pop() if self._idle else None
            # Count in-flight opens too: shutdown cannot report a clean drain
            # while a previously admitted acquire is still touching storage.
            self._active[token] = connection
            self._high_water = max(self._high_water, len(self._active))
            if connection is not None:
                self._reused += 1
        try:
            if connection is None:
                connection = sqlite3.connect(self.database_path, timeout=15, isolation_level=None,
                                             check_same_thread=False)
                self._reset(connection)
                with self._lock:
                    self._created += 1
            with self._lock:
                self._active[token] = connection
                closed = self._closed
            if closed:
                raise sqlite3.ProgrammingError("SQLite connection pool is closed")
            return ConnectionLease(self, token, connection)
        except BaseException:
            try:
                if connection is not None:
                    connection.close()
            finally:
                with self._lock:
                    self._active.pop(token, None)
            raise

    def _assert_current(self, token, connection):
        with self._lock:
            if self._active.get(token) is not connection:
                raise sqlite3.ProgrammingError("SQLite connection lease is not current")

    def _release(self, token, connection, *, reusable, dirty_pragmas=_SESSION_PRAGMAS):
        if reusable:
            try:
                self._reset(connection, pragmas=dirty_pragmas)
            except BaseException:
                reusable = False
        with self._lock:
            if self._active.get(token) is not connection:
                reusable = False
            capacity = min(self.max_idle, self._high_water)
            if reusable and not self._closed and self._retain_idle and len(self._idle) < capacity:
                self._idle.append(connection)
                self._active.pop(token, None)
                return
            self._discarded += 1
        try:
            connection.close()
        finally:
            with self._lock:
                self._active.pop(token, None)

    def close(self):
        """Reject new leases; idle close now, already admitted leases close on return."""
        with self._lock:
            self._closed = True
            idle = list(self._idle)
            self._idle.clear()
            active = len(self._active)
        for connection in idle:
            connection.close()
        return {"idle_closed": len(idle), "active_leases": active}

    def retire_idle_cache(self):
        """Reclaim cached resources without fencing owners still draining.

        This is not a stopped/drained state. Call close only when all storage
        owners have completed; until then subsequent uncapped leases may open.
        """
        with self._lock:
            self._retain_idle = False
            idle = list(self._idle)
            self._idle.clear()
            active = len(self._active)
        for connection in idle:
            connection.close()
        return {"idle_closed": len(idle), "active_leases": active}

    def observation(self):
        with self._lock:
            return {"created": self._created, "reused": self._reused, "discarded": self._discarded,
                    "active_leases": len(self._active), "idle_connections": len(self._idle),
                    "concurrency_high_water": self._high_water, "max_idle": self.max_idle,
                    "closed": self._closed, "retaining_idle": self._retain_idle}

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class ConnectionLease:
    def __init__(self, pool, token, connection):
        object.__setattr__(self, "_pool", pool)
        object.__setattr__(self, "_token", token)
        object.__setattr__(self, "_connection", connection)
        object.__setattr__(self, "_thread", threading.current_thread())
        # A temporary execute(...).fetchone() must release its native cursor
        # immediately, while detached live cursors remain tracked for close.
        object.__setattr__(self, "_cursors", weakref.WeakSet())
        object.__setattr__(self, "_closed", False)
        object.__setattr__(self, "_depth", 0)
        object.__setattr__(self, "_reusable", True)
        object.__setattr__(self, "_dirty_pragmas", set())

    def _check(self):
        if self._closed:
            raise sqlite3.ProgrammingError("SQLite connection lease is closed")
        if threading.current_thread() is not self._thread:
            raise sqlite3.ProgrammingError("SQLite connection lease belongs to another thread")

    def _sql(self, sql):
        self._check()
        if isinstance(sql, str):
            if _UNSAFE_SQL.search(sql):
                self._reusable = False
            if 'pragma' in sql.lower():
                # Unknown/quoted/commented variants are discarded rather than
                # guessed safe. False positives only reduce cache reuse.
                for statement in _COMMENTS.sub(' ', sql).split(';'):
                    if 'pragma' not in statement.lower():
                        continue
                    match = _PRAGMA.fullmatch(statement)
                    if not match:
                        self._reusable = False
                        continue
                    name, suffix = match.groups()
                    if name.lower() in _SESSION_PRAGMAS:
                        self._dirty_pragmas.add(name.lower())
                    if (name.lower() not in _SESSION_PRAGMAS
                            and name.lower() not in _INSPECTION_PRAGMAS
                            and not (name.lower() in {'journal_mode', 'user_version', 'data_version'}
                                     and not suffix.strip())):
                        self._reusable = False

    def _wrap_cursor(self, cursor):
        wrapped = CursorLease(self, cursor)
        self._cursors.add(wrapped)
        return wrapped

    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, parameters):
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql):
        return self.cursor().executescript(sql)

    def cursor(self, *args, **kwargs):
        self._check()
        if args or kwargs:
            self._reusable = False
        else:
            kwargs = {'factory': storage_timing.ObservedCursor}
        return self._wrap_cursor(self._connection.cursor(*args, **kwargs))

    def commit(self):
        self._check()
        # Never close a pending RETURNING cursor to make a failing commit succeed.
        return _observe('commit', self._connection.commit)

    def rollback(self):
        self._check()
        return self._connection.rollback()

    def __enter__(self):
        self._check()
        self._depth += 1
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self._check()
        try:
            return _observe('transaction_exit', self._connection.__exit__, exc_type, exc, traceback)
        finally:
            self._depth = max(0, self._depth - 1)
            if not self._depth:
                self._dispose()

    def _dispose(self, *, abandoned=False):
        if self._closed:
            return
        connection = self._connection
        # Close on exceptional cleanup rather than retaining a connection whose
        # state cannot be proven reset. Context commit/rollback has already run.
        reusable = self._reusable and not abandoned
        try:
            connection.set_authorizer(None)
            connection.set_progress_handler(None, 0)
            connection.set_trace_callback(None)
            if connection.in_transaction:
                connection.rollback()
            for cursor in tuple(self._cursors):
                cursor._close_from_lease()
        except BaseException:
            reusable = False
        finally:
            self._closed = True
            self._connection = None
            self._cursors.clear()
            self._pool._release(self._token, connection, reusable=reusable,
                                dirty_pragmas=self._dirty_pragmas)

    def close(self):
        if not self._closed:
            self._check()
            self._dispose()

    def __getattr__(self, name):
        self._check()
        value = getattr(self._connection, name)
        if name in {'row_factory', 'text_factory'} or not callable(value):
            return value

        def call(*args, **kwargs):
            self._check()
            if name not in {"set_authorizer", "set_progress_handler", "set_trace_callback", "getlimit"}:
                self._reusable = False
            if name == "backup":
                if args:
                    args = (unwrap_connection(args[0]), *args[1:])
                elif 'target' in kwargs:
                    kwargs['target'] = unwrap_connection(kwargs['target'])
            return getattr(self._connection, name)(*args, **kwargs)
        return call

    def __setattr__(self, name, value):
        if name.startswith("_"):
            object.__setattr__(self, name, value)
            return
        self._check()
        if name not in {"row_factory", "text_factory", "isolation_level"}:
            self._reusable = False
        if name == 'row_factory' and value is not None and value is not sqlite3.Row:
            # Python row factories receive the raw cursor and can retain it.
            self._reusable = False
        setattr(self._connection, name, value)

    def __del__(self):
        try:
            self._dispose(abandoned=True)
        except Exception:
            pass


class CursorLease:
    _RESULT_ATTRIBUTES = frozenset({"rowcount", "lastrowid", "description"})

    def __init__(self, lease, cursor):
        object.__setattr__(self, "_lease", lease)
        object.__setattr__(self, "_cursor", cursor)
        object.__setattr__(self, "_closed", False)
        object.__setattr__(self, "_results", {})

    def _check(self):
        self._lease._check()
        if self._closed:
            raise sqlite3.ProgrammingError("SQLite cursor lease is closed")

    @property
    def connection(self):
        return self._lease

    def execute(self, sql, parameters=()):
        self._check()
        self._lease._sql(sql)
        self._cursor.execute(sql, parameters)
        return self

    def executemany(self, sql, parameters):
        self._check()
        self._lease._sql(sql)
        self._cursor.executemany(sql, parameters)
        return self

    def executescript(self, sql):
        self._check()
        self._lease._sql(sql)
        self._cursor.executescript(sql)
        return self

    def __iter__(self):
        self._check()
        return self

    def __next__(self):
        self._check()
        return next(self._cursor)

    def _close_from_lease(self):
        if not self._closed:
            self._results = {name: getattr(self._cursor, name) for name in self._RESULT_ATTRIBUTES}
            try:
                self._cursor.close()
            finally:
                self._closed = True
                self._cursor = None
                self._lease._cursors.discard(self)

    def close(self):
        if not self._closed:
            self._check()
            self._close_from_lease()

    def __getattr__(self, name):
        if self._closed and name in self._RESULT_ATTRIBUTES:
            return self._results[name]
        self._check()
        value = getattr(self._cursor, name)
        if name == 'row_factory' or not callable(value):
            return value

        def call(*args, **kwargs):
            self._check()
            return getattr(self._cursor, name)(*args, **kwargs)
        return call

    def __setattr__(self, name, value):
        if name.startswith("_"):
            object.__setattr__(self, name, value)
            return
        self._check()
        if name == 'row_factory' and value is not None and value is not sqlite3.Row:
            self._lease._reusable = False
        setattr(self._cursor, name, value)

    def __del__(self):
        try:
            self._close_from_lease()
        except Exception:
            pass
