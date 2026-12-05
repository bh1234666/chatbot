"""Current conversation rows commit with their source; statistics use WAL reads."""
from contextlib import closing
import hashlib
import json
import sqlite3


EVENTS = ('conversation.created', 'conversation.archived', 'conversation.restored', 'conversation.deleted')
EVENT_SQL = "('conversation.created','conversation.archived','conversation.restored','conversation.deleted')"


def install(connection):
    connection.execute('CREATE TABLE IF NOT EXISTS conversation_projection_revision '
        '(singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,observed_revision INTEGER NOT NULL)')
    connection.execute('INSERT OR IGNORE INTO conversation_projection_revision VALUES(1,0,-1)')
    connection.execute('CREATE INDEX IF NOT EXISTS domain_events_conversation_cursor_v1 '
        'ON domain_events(occurred_at,event_id) WHERE event_type IN ' + EVENT_SQL)
    for table in ('domain_events', 'conversation_projection', 'projection_state'):
        for action in ('INSERT', 'UPDATE', 'DELETE'):
            aliases = ('NEW',) if action == 'INSERT' else ('OLD',) if action == 'DELETE' else ('OLD', 'NEW')
            condition = ''
            if table == 'domain_events':
                condition = ' WHEN ' + ' OR '.join(alias + '.event_type IN ' + EVENT_SQL for alias in aliases)
            elif table == 'projection_state':
                condition = ' WHEN ' + ' OR '.join(alias + ".projection_id='conversation'" for alias in aliases)
            connection.execute('CREATE TRIGGER IF NOT EXISTS conversation_revision_' + table + '_' + action.lower()
                + ' AFTER ' + action + ' ON ' + table + condition + ' BEGIN '
                + 'UPDATE conversation_projection_revision SET revision=revision+1 WHERE singleton=1; END')


def project_event(connection, event_id, payload):
    """One source event and one derived row share the caller's transaction."""
    if not connection.in_transaction:
        raise ValueError('Conversation projection requires its source transaction')
    if not payload.get('conversation_id') or 'version' not in payload or 'status' not in payload:
        return
    # The original rebuild orders by (occurred_at,event_id), including timestamp
    # ties. Preserve that contract with two indexed identities, rather than
    # silently substituting insertion order or payload version for event order.
    current = connection.execute('SELECT occurred_at,event_id FROM domain_events WHERE event_id=?', (event_id,)).fetchone()
    prior = connection.execute('SELECT e.occurred_at,e.event_id FROM conversation_projection p '
        'JOIN domain_events e ON e.event_id=p.source_event_id WHERE p.conversation_id=?',
        (payload['conversation_id'],)).fetchone()
    if current is None:
        raise ValueError('Conversation projection source event is absent')
    if prior is not None and tuple(current) < tuple(prior):
        return
    connection.execute('INSERT INTO conversation_projection VALUES(?,?,?,?,?,?) '
        'ON CONFLICT(conversation_id) DO UPDATE SET owner_scope=excluded.owner_scope,version=excluded.version,'
        'status=excluded.status,data_json=excluded.data_json,source_event_id=excluded.source_event_id',
        (payload['conversation_id'], payload['owner_scope'], payload['version'], payload['status'],
         json.dumps(payload.get('data') or {}, ensure_ascii=False), event_id))


def snapshot(connection):
    """Retain the original sorted global cursor/hash contract on one snapshot."""
    from .domain import utc_now
    revision = connection.execute('SELECT revision,observed_revision FROM conversation_projection_revision WHERE singleton=1').fetchone()
    cached = connection.execute("SELECT * FROM projection_state WHERE projection_id='conversation'").fetchone()
    if cached is not None and revision[0] == revision[1]:
        return {**dict(cached), 'consistent': True}, revision[0], True
    sources = connection.execute('SELECT event_id,payload_json FROM domain_events WHERE event_type IN '
                                 + EVENT_SQL + ' ORDER BY occurred_at,event_id').fetchall()
    views = {}
    for row in sources:
        payload = json.loads(row['payload_json'])
        if not payload.get('conversation_id') or 'version' not in payload or 'status' not in payload:
            continue
        views[payload['conversation_id']] = (payload['conversation_id'], payload['owner_scope'], payload['version'],
            payload['status'], json.dumps(payload.get('data') or {}, ensure_ascii=False), row['event_id'])
    expected = sorted(views.values())
    actual = [tuple(row) for row in connection.execute('SELECT conversation_id,owner_scope,version,status,data_json,source_event_id '
                                                      'FROM conversation_projection ORDER BY conversation_id')]
    material = json.dumps([(r[0], r[2], r[3], r[5]) for r in expected], separators=(',', ':'))
    return {'projection_id': 'conversation', 'source_count': len(expected), 'public_count': len(actual),
            'cursor_hash': hashlib.sha256(material.encode()).hexdigest(),
            'watermark': sources[-1]['event_id'] if sources else None, 'rebuilt_at': utc_now(),
            'consistent': actual == expected}, revision[0], False


def observe(store, stop_event=None):
    with closing(store.connect()) as connection:
        connection.execute('PRAGMA query_only=ON')
        if stop_event is not None:
            connection.set_progress_handler(lambda: int(stop_event.is_set()), 1000)
        connection.execute('BEGIN')
        return snapshot(connection)


def refresh(store, stop_event=None):
    """Use the existing projection tick; no per-message work queue or retry loop."""
    if stop_event is not None and stop_event.is_set():
        return {'state': 'stopped'}
    try:
        state, revision, cached = observe(store, stop_event)
    except sqlite3.OperationalError:
        if stop_event is not None and stop_event.is_set():
            return {'state': 'stopped'}
        raise
    if cached:
        return {'state': 'ready', 'revision': revision, 'cached': True, 'consistent': True}
    with store.write_admission(stop_event) as admitted:
        if not admitted:
            return {'state': 'stopped'}
        with closing(store.connect()) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            current = connection.execute('SELECT revision,observed_revision FROM conversation_projection_revision WHERE singleton=1').fetchone()
            if current[1] > revision:
                return {'state': 'ready', 'revision': current[1], 'superseded': True}
            connection.execute('INSERT INTO projection_state VALUES(?,?,?,?,?,?) ON CONFLICT(projection_id) '
                'DO UPDATE SET source_count=excluded.source_count,public_count=excluded.public_count,'
                'cursor_hash=excluded.cursor_hash,watermark=excluded.watermark,rebuilt_at=excluded.rebuilt_at',
                tuple(state[key] for key in ('projection_id', 'source_count', 'public_count', 'cursor_hash', 'watermark', 'rebuilt_at')))
            # Publishing metadata increments the trigger revision. A changed or
            # inconsistent observation must remain dirty for health readers.
            observed = revision + 1 if current[0] == revision and state['consistent'] else revision
            connection.execute('UPDATE conversation_projection_revision SET observed_revision=? WHERE singleton=1', (observed,))
            connection.commit()
    return {'state': 'ready' if state['consistent'] else 'degraded', 'revision': observed, 'cached': False,
            'pending': current[0] != revision, 'consistent': state['consistent']}
