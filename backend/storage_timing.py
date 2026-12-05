"""FIFO reentrant storage admission and slow-operation diagnostics."""
from collections import OrderedDict
import hashlib
import json
import logging
import math
import sqlite3
import sys
import threading
import time

LOGGER = logging.getLogger('afv2.storage_timing')
REPORT_SECONDS = 0.1  # Observation threshold only; never interrupts any work.


def _caller():
    frame = sys._getframe(1)
    try:
        while frame and frame.f_globals.get('__name__') in (__name__, 'backend.storage_connections'):
            frame = frame.f_back
        return (f'{frame.f_code.co_filename}:{frame.f_lineno}:{frame.f_code.co_name}'
                if frame else 'unavailable')
    finally:
        del frame


def _report(kind, **values):
    try:
        LOGGER.warning('STORAGE_TIMING %s', json.dumps(
            {'kind':kind, 'observed_at_unix':time.time(), 'thread':threading.current_thread().name, **values},
            ensure_ascii=True, separators=(',', ':')))
    except Exception:
        # Diagnostics never replace an original result or exception.
        pass


class ObservedRLock:
    def __init__(self):
        self._lock = threading.RLock()
        self._depth = 0
        self._turn = threading.Lock()
        self._waiters = OrderedDict()

    def _wake_first(self):
        # Called under _turn. An occupied writer cannot be handed off yet.
        # Only the queue head needs to run; waking every waiter makes each
        # transaction more expensive as the backlog increases.
        if self._depth == 0 and self._waiters:
            next(iter(self._waiters)).set()

    def _record_acquired(self, started):
        if self._depth == 0:
            self._started = started
            self._acquired = time.monotonic()
            self._site = _caller()
        self._depth += 1

    def acquire(self, blocking=True, timeout=-1):
        return self._acquire(blocking, timeout)

    def acquire_until(self, stop_event):
        # Check cancellation without throwing away our place in the queue.
        return self._acquire(True, -1, stop_event)

    def _acquire(self, blocking, timeout, stop_event=None):
        if not blocking and timeout != -1:
            raise ValueError("can't specify a timeout for a non-blocking call")
        if timeout < 0 and timeout != -1:
            raise ValueError('timeout value must be positive')
        if math.isnan(timeout):
            raise ValueError('Invalid value NaN')
        if timeout > threading.TIMEOUT_MAX:
            raise OverflowError('timestamp out of range for platform time_t')
        started = time.monotonic()
        deadline = None if timeout == -1 else started + timeout
        with self._turn:
            if stop_event is not None and stop_event.is_set():
                return False
            if self._lock._is_owned():
                self._lock.acquire(False)
                self._record_acquired(started)
                return True
            if not blocking:
                acquired = not self._waiters and self._lock.acquire(False)
                if acquired:
                    self._record_acquired(started)
                return acquired
            if not self._waiters and self._lock.acquire(False):
                self._record_acquired(started)
                return True
            ticket = threading.Event()
            self._waiters[ticket] = None
        try:
            while True:
                with self._turn:
                    if stop_event is not None and stop_event.is_set():
                        return False
                    remaining = None if deadline is None else deadline-time.monotonic()
                    if remaining is not None and remaining <= 0:
                        return False
                    if next(iter(self._waiters)) is ticket and self._lock.acquire(False):
                        del self._waiters[ticket]
                        self._record_acquired(started)
                        return True
                    pause = remaining
                    if stop_event is not None:
                        pause = .05 if pause is None else min(.05, pause)
                    # Clear while queue/ownership changes are excluded, so
                    # releasing immediately before wait cannot lose a wakeup.
                    ticket.clear()
                ticket.wait(pause)
        finally:
            with self._turn:
                self._waiters.pop(ticket, None)
                self._wake_first()

    def release(self):
        # An incorrect releasing thread must receive the original RuntimeError
        # without modifying the current owner's depth or diagnostic state.
        record = None
        with self._turn:
            if not self._lock._is_owned():
                return self._lock.release()
            self._depth -= 1
            if self._depth == 0:
                ended = time.monotonic()
                wait, held = self._acquired-self._started, ended-self._acquired
                if max(wait, held) >= REPORT_SECONDS:
                    record = {'callsite':self._site, 'wait_ms':round(wait*1000,3),
                        'held_ms':round(held*1000,3), 'requested_monotonic':self._started,
                        'acquired_monotonic':self._acquired,'released_monotonic':ended}
            self._lock.release()
            self._wake_first()
        if record is not None:
            _report('write_lock', **record)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *args):
        self.release()

    def __getattr__(self, name):
        return getattr(self._lock, name)

    def _release_save(self):
        depth, site = self._depth, self._site
        while self._depth > 1:
            self.release()
        self.release()
        return depth, site

    def _acquire_restore(self, state):
        depth, site = state
        for _ in range(depth):
            self.acquire()
        self._site = site


class ObservedCursor(sqlite3.Cursor):
    def _observe(self, stage, callback, *args):
        started = time.monotonic()
        try:
            return callback(*args)
        finally:
            elapsed = time.monotonic()-started
            if elapsed >= REPORT_SECONDS:
                _report('sqlite',stage=stage,wall_ms=round(elapsed*1000,3),
                    callsite=getattr(self,'_site',None) or _caller(),query_sha256=getattr(self,'_query_hash',None),
                    started_monotonic=started,ended_monotonic=time.monotonic())

    def execute(self, sql, parameters=()):
        self._site=_caller();self._query_hash=hashlib.sha256(sql.encode()).hexdigest()
        return self._observe('execute',super().execute,sql,parameters)

    def executemany(self, sql, parameters):
        self._site=_caller();self._query_hash=hashlib.sha256(sql.encode()).hexdigest()
        return self._observe('executemany',super().executemany,sql,parameters)

    def executescript(self, sql):
        self._site=_caller();self._query_hash=hashlib.sha256(sql.encode()).hexdigest()
        return self._observe('executescript',super().executescript,sql)

    def fetchone(self):
        return self._observe('fetchone',super().fetchone)

    def fetchall(self):
        return self._observe('fetchall',super().fetchall)

    def fetchmany(self, size=None):
        return self._observe('fetchmany',super().fetchmany,*(() if size is None else (size,)))


class ObservedConnection(sqlite3.Connection):
    def cursor(self, factory=None):
        return super().cursor(factory or ObservedCursor)

    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql,parameters)

    def executemany(self, sql, parameters):
        return self.cursor().executemany(sql,parameters)

    def executescript(self, sql):
        return self.cursor().executescript(sql)

    def commit(self):
        started=time.monotonic()
        try:return super().commit()
        finally:
            elapsed=time.monotonic()-started
            if elapsed>=REPORT_SECONDS:
                _report('sqlite',stage='commit',wall_ms=round(elapsed*1000,3),callsite=_caller(),
                        started_monotonic=started,ended_monotonic=time.monotonic())
