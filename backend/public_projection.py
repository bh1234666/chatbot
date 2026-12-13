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


def _revision_triggers():
    for table in ('domain_events', 'operation_events', 'projection_state'):
        for action in ('INSERT', 'UPDATE', 'DELETE'):
            aliases = ('NEW',) if action == 'INSERT' else ('OLD',) if action == 'DELETE' else ('OLD', 'NEW')
            condition = ''
            if table == 'domain_events':
                condition = ' WHEN ' + ' OR '.join(alias + ".event_type='projection.sse_event'" for alias in aliases)
            elif table == 'projection_state':
                condition = ' WHEN ' + ' OR '.join(alias + ".projection_id='public_sse'" for alias in aliases)
            yield ('CREATE TRIGGER IF NOT EXISTS public_sse_revision_' + table + '_' + action.lower()
                + ' AFTER ' + action + ' ON ' + table + condition + ' BEGIN '
                + 'UPDATE public_sse_revision SET revision=revision+1 WHERE singleton=1; END')
    # A restored/replaced clock must not erase evidence of an earlier mutation.
    for action in ('INSERT', 'DELETE', 'UPDATE OF revision'):
        yield ('CREATE TRIGGER IF NOT EXISTS public_sse_clock_' + action.split()[0].lower()
               + ' AFTER ' + action + ' ON public_sse_revision'
               + (' WHEN NEW.revision!=OLD.revision+1' if action.startswith('UPDATE') else '')
               + ' BEGIN DELETE FROM public_sse_verified_v1; END')


def install(connection):
    connection.execute('CREATE TABLE IF NOT EXISTS public_sse_revision '
        '(singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,observed_revision INTEGER NOT NULL)')
    connection.execute('CREATE TABLE IF NOT EXISTS public_sse_verified_v1 ('
        'singleton INTEGER PRIMARY KEY CHECK(singleton=1), schema_cookie INTEGER NOT NULL, '
        'revision INTEGER NOT NULL, source_count INTEGER NOT NULL, public_count INTEGER NOT NULL, '
        'source_head INTEGER NOT NULL, public_head INTEGER NOT NULL)')
    for sql in _revision_triggers():
        connection.execute(sql)
    connection.execute('INSERT OR IGNORE INTO public_sse_revision VALUES(1,0,-1)')


def _clock_is_intact(db):
    installed = {row[0] for row in db.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'public_sse_*'")}
    return all(sql.replace(' IF NOT EXISTS', '', 1) in installed for sql in _revision_triggers())


def _source_cursor(db):
    rows = db.execute(
        "SELECT stream_seq,event_id,json_extract(payload_json,'$.handle_id','$.event') cursor_item "
        "FROM domain_events WHERE event_type='projection.sse_event' ORDER BY stream_id,stream_seq").fetchall()
    items = []
    for row in rows:
        handle, event = json.loads(row['cursor_item'])
        items.append((handle, row['stream_seq'], event))
    material = json.dumps(items, separators=(',', ':'))
    return len(rows), rows[-1]['event_id'] if rows else None, material


def _save_proof(db, count):
    db.execute('INSERT OR REPLACE INTO public_sse_verified_v1 '
        'SELECT 1,?,revision,?,(SELECT COUNT(*) FROM operation_events),'
        '(SELECT coalesce(max(rowid),0) FROM domain_events),'
        '(SELECT coalesce(max(rowid),0) FROM operation_events) '
        'FROM public_sse_revision WHERE singleton=1',
        (db.execute('PRAGMA schema_version').fetchone()[0], count))


def _paired_cursor(db):
    # Some SQLite builds re-evaluate json_extract even when an expression
    # index is selected. Use only plain index columns on both sides. Full
    # verification certifies the canonical sse:<handle> stream convention.
    items = []
    watermark = None
    for stream, seq, ident, handle, event in db.execute(
            "SELECT e.stream_id,e.stream_seq,e.event_id,o.handle_id,o.event "
            "FROM domain_events e INDEXED BY domain_events_sse_cursor_v1 "
            "LEFT JOIN operation_events o INDEXED BY operation_events_public_identity_v1 "
            "ON o.handle_id=substr(e.stream_id,5) AND o.seq=e.stream_seq "
            "WHERE e.event_type='projection.sse_event' ORDER BY e.stream_id,e.stream_seq"):
        if not isinstance(handle, str) or stream != 'sse:' + handle or not isinstance(event, str):
            return None
        items.append((handle, seq, event))
        watermark = ident
    material = json.dumps(items, separators=(',', ':'))
    return len(items), watermark, hashlib.sha256(material.encode()).hexdigest()


def record_full_check(db, count, digest):
    paired = _paired_cursor(db)
    if _clock_is_intact(db) and paired is not None and paired[2] == digest:
        _save_proof(db, count)
    else:
        db.execute('DELETE FROM public_sse_verified_v1')


def check_appends(db):
    """Verify a new suffix under the same BEGIN IMMEDIATE as the full fallback.

    Each source or public mutation advances the clock and adds *at most* one
    live row. Thus equality with the net growth excludes all edits, deletes
    and REPLACE's implicit deletes, even with recursive_triggers off. The two
    rowid suffix lengths must then independently account for every added row.
    The indexed cursor observes identities only; it never certifies content.
    """
    proof = db.execute('SELECT v.*,r.revision AS live FROM public_sse_verified_v1 v '
        'JOIN public_sse_revision r USING(singleton) WHERE v.singleton=1').fetchone()
    if (not proof or proof['schema_cookie'] != db.execute('PRAGMA schema_version').fetchone()[0]
            or not _clock_is_intact(db)):
        return False
    # Non-SSE REPLACE can evict a source without firing an AFTER DELETE
    # trigger. Check the partial index cardinality even on a clean clock.
    count = db.execute("SELECT COUNT(*) FROM domain_events INDEXED BY domain_events_sse_cursor_v1 "
                       "WHERE event_type='projection.sse_event'").fetchone()[0]
    public = db.execute('SELECT COUNT(*) FROM operation_events').fetchone()[0]
    delta = count - proof['source_count']
    if (delta < 0 or public - proof['public_count'] != delta
            or proof['live'] - proof['revision'] != 2 * delta):
        return False
    if not delta:
        return True
    sources = db.execute("SELECT stream_seq,payload_json,stream_id "
        "FROM domain_events NOT INDEXED "
        "WHERE rowid>? AND event_type='projection.sse_event'", (proof['source_head'],)).fetchall()
    projected = db.execute("SELECT handle_id,seq,event,data_json FROM operation_events NOT INDEXED "
        "WHERE rowid>?", (proof['public_head'],)).fetchall()
    if len(sources) != delta or len(projected) != delta:
        return False
    added = {(row[0], row[1]): row for row in projected}
    for seq, raw, stream in sources:
        source = json.loads(raw)
        if (not isinstance(source, dict) or not isinstance(source.get('handle_id'), str)
                or not isinstance(source.get('event'), str) or 'data' not in source
                or stream != 'sse:' + source['handle_id']):
            return False
        row = added.pop((source['handle_id'], seq), None)
        if not row or source['event'] != row[2] or source['data'] != json.loads(row[3]):
            return False
    from .domain import utc_now
    paired = _paired_cursor(db)
    if paired is None or paired[0] != count:
        return False
    _, watermark, digest = paired
    db.execute("INSERT OR REPLACE INTO projection_state VALUES('public_sse',?,?,?,?,?)",
               (count, count, digest, watermark, utc_now()))
    db.execute('UPDATE public_sse_revision SET observed_revision=revision WHERE singleton=1')
    _save_proof(db, count)
    return True


def snapshot(connection):
    """Return the exact original checksum/count contract from one transaction."""
    from .domain import utc_now
    revision = connection.execute('SELECT revision,observed_revision FROM public_sse_revision WHERE singleton=1').fetchone()
    cached = connection.execute("SELECT * FROM projection_state WHERE projection_id='public_sse'").fetchone()
    if cached is not None and revision[0] == revision[1]:
        return dict(cached), revision[0], True
    count, watermark, material = _source_cursor(connection)
    public_count = int(connection.execute(
        "SELECT COUNT(*) FROM json_each(?) d JOIN operation_events o "
        "ON o.handle_id=json_extract(d.value,'$[0]') AND o.seq=json_extract(d.value,'$[1]') "
        "AND o.event=json_extract(d.value,'$[2]')", (material,)).fetchone()[0])
    return {'projection_id': 'public_sse', 'source_count': count, 'public_count': public_count,
        'cursor_hash': hashlib.sha256(material.encode()).hexdigest(),
        'watermark': watermark, 'rebuilt_at': utc_now()}, revision[0], False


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
            # Account only for this metadata write, never for the observations
            # it summarizes. In particular, matching keys do not bless edits.
            connection.execute('UPDATE public_sse_verified_v1 SET revision=revision+1 WHERE singleton=1')
            connection.commit()
    return {'state': 'ready', 'revision': observed, 'cached': False,
        'pending': current[0] != revision, 'consistent': state['source_count'] == state['public_count']}
