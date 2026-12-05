"""Observe public-event checksums on WAL read snapshots, outside writer admission.

Source and public event rows still commit together. projection_state stores the
last verified snapshot; its revision distinguishes that snapshot from live data.
"""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import sqlite3
import threading


_STATE_LOCK = threading.Lock()


class _ObservationOwner:
    def __init__(self):
        self.refresh = threading.Lock()
        self.flights_lock = threading.Lock()
        self.flights = {}
        self.completed_revision = None
        self.completed_result = None


class _SnapshotFlight:
    def __init__(self):
        self.done = threading.Event()
        self.result = None
        self.error = None
        self.stopped = False


def _owner(store):
    # Attach ownership to this Store, rather than retaining stores or database
    # paths in a process-global cache. Initialization never enters storage.
    with _STATE_LOCK:
        owner = getattr(store, '_public_sse_observation_owner', None)
        if owner is None:
            owner = _ObservationOwner()
            store._public_sse_observation_owner = owner
        return owner


def install(connection):
    connection.execute('CREATE TABLE IF NOT EXISTS public_sse_revision '
        '(singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,observed_revision INTEGER NOT NULL)')
    connection.execute('INSERT OR IGNORE INTO public_sse_revision VALUES(1,0,-1)')
    for table in ('domain_events', 'operation_events', 'projection_state'):
        for action in ('INSERT', 'UPDATE', 'DELETE'):
            aliases = ('NEW',) if action == 'INSERT' else ('OLD',) if action == 'DELETE' else ('OLD', 'NEW')
            condition = ''
            if table == 'domain_events':
                condition = ' WHEN ' + ' OR '.join(alias + ".event_type='projection.sse_event'" for alias in aliases)
            elif table == 'projection_state':
                condition = ' WHEN ' + ' OR '.join(alias + ".projection_id='public_sse'" for alias in aliases)
            connection.execute('CREATE TRIGGER IF NOT EXISTS public_sse_revision_' + table + '_' + action.lower()
                + ' AFTER ' + action + ' ON ' + table + condition + ' BEGIN '
                + 'UPDATE public_sse_revision SET revision=revision+1 WHERE singleton=1; END')


def snapshot(connection):
    """Return the exact original checksum/count contract from one transaction."""
    from .domain import utc_now
    revision = connection.execute('SELECT revision,observed_revision FROM public_sse_revision WHERE singleton=1').fetchone()
    cached = connection.execute("SELECT * FROM projection_state WHERE projection_id='public_sse'").fetchone()
    if cached is not None and revision[0] == revision[1]:
        return dict(cached), revision[0], True
    rows = connection.execute(
        "SELECT stream_seq,event_id,json_extract(payload_json,'$.handle_id','$.event') cursor_item "
        "FROM domain_events WHERE event_type='projection.sse_event' ORDER BY stream_id,stream_seq").fetchall()
    items = []
    for row in rows:
        handle, event = json.loads(row['cursor_item'])
        items.append((handle, row['stream_seq'], event))
    material = json.dumps(items, separators=(',', ':'))
    public_count = int(connection.execute(
        "SELECT COUNT(*) FROM json_each(?) d JOIN operation_events o "
        "ON o.handle_id=json_extract(d.value,'$[0]') AND o.seq=json_extract(d.value,'$[1]') "
        "AND o.event=json_extract(d.value,'$[2]')", (material,)).fetchone()[0])
    return {'projection_id': 'public_sse', 'source_count': len(rows), 'public_count': public_count,
        'cursor_hash': hashlib.sha256(material.encode()).hexdigest(),
        'watermark': rows[-1]['event_id'] if rows else None, 'rebuilt_at': utc_now()}, revision[0], False


def observe(store, stop_event=None):
    with closing(store.connect()) as connection:
        connection.execute('PRAGMA query_only=ON')
        if stop_event is not None:
            connection.set_progress_handler(lambda: int(stop_event.is_set()), 1000)
        connection.execute('BEGIN')
        # This first read pins the WAL snapshot. Equal revisions cover all
        # source/public/state mutations, so concurrent readers may share that
        # exact computation. A newer revision must never join an older flight.
        revision = tuple(connection.execute('SELECT revision,observed_revision '
            'FROM public_sse_revision WHERE singleton=1').fetchone())
        owner = _owner(store)
        while True:
            if stop_event is not None and stop_event.is_set():
                raise sqlite3.OperationalError('interrupted')
            with owner.flights_lock:
                if owner.completed_revision == revision:
                    return deepcopy(owner.completed_result)
                flight = owner.flights.get(revision)
                computing = flight is None
                if computing:
                    flight = owner.flights[revision] = _SnapshotFlight()
            if computing:
                try:
                    flight.result = snapshot(connection)
                    if stop_event is not None and stop_event.is_set():
                        raise sqlite3.OperationalError('interrupted')
                    with owner.flights_lock:
                        # Keep one small result, never source rows. Every caller
                        # first pins and reads its own exact live revision pair.
                        # Retain the original snapshot rebuilt_at, not a new
                        # observation time; no TTL or older-revision fallback.
                        if (owner.completed_revision is None
                                or revision[0] >= owner.completed_revision[0]):
                            owner.completed_revision = revision
                            owner.completed_result = deepcopy(flight.result)
                    return deepcopy(flight.result)
                except BaseException as exc:
                    flight.error = exc
                    flight.stopped = stop_event is not None and stop_event.is_set()
                    raise
                finally:
                    # In-flight ownership is separate from the one exact-key
                    # result; failures and cancellation never publish a memo.
                    with owner.flights_lock:
                        owner.flights.pop(revision, None)
                        flight.done.set()
            while not flight.done.wait(.05):
                if stop_event is not None and stop_event.is_set():
                    raise sqlite3.OperationalError('interrupted')
            if stop_event is not None and stop_event.is_set():
                raise sqlite3.OperationalError('interrupted')
            if flight.error is not None:
                if flight.stopped:
                    # A scheduler cancellation does not cancel a live health
                    # reader. Re-own this already-pinned snapshot if needed.
                    continue
                raise flight.error
            return deepcopy(flight.result)


def refresh(store, stop_event=None):
    """One scheduler tick, no per-message queue and no retry-until-current loop."""
    if stop_event is not None and stop_event.is_set():
        return {'state': 'stopped'}
    owner = _owner(store)
    if not owner.refresh.acquire(blocking=False):
        return {'state': 'in_progress'}
    try:
        return _refresh(store, stop_event)
    finally:
        owner.refresh.release()


def _refresh(store, stop_event=None):
    if stop_event is not None and stop_event.is_set():
        return {'state': 'stopped'}
    try:
        state, revision, cached = observe(store, stop_event)
    except sqlite3.OperationalError:
        if stop_event is not None and stop_event.is_set():
            return {'state': 'stopped'}
        raise
    if cached:
        return {'state': 'ready', 'revision': revision, 'cached': True}
    with store.write_admission(stop_event) as admitted:
        if not admitted:
            return {'state': 'stopped'}
        with closing(store.connect()) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            current = connection.execute('SELECT revision,observed_revision FROM public_sse_revision WHERE singleton=1').fetchone()
            # Another observer may already have published a newer snapshot.
            if current[1] > revision:
                return {'state': 'ready', 'revision': current[1], 'superseded': True}
            connection.execute('INSERT INTO projection_state VALUES(?,?,?,?,?,?) ON CONFLICT(projection_id) '
                'DO UPDATE SET source_count=excluded.source_count,public_count=excluded.public_count,'
                'cursor_hash=excluded.cursor_hash,watermark=excluded.watermark,rebuilt_at=excluded.rebuilt_at',
                tuple(state[key] for key in ('projection_id','source_count','public_count','cursor_hash','watermark','rebuilt_at')))
            # The preceding projection_state write itself advances revision.
            observed = revision + 1 if current[0] == revision else revision
            connection.execute('UPDATE public_sse_revision SET observed_revision=? WHERE singleton=1', (observed,))
            connection.commit()
    return {'state': 'ready', 'revision': observed, 'cached': False,
        'pending': current[0] != revision, 'consistent': state['source_count'] == state['public_count']}
