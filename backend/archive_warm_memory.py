"""Scoped, derived group context in the original archive-summary transaction.

This module owns no worker, global queue, model, or source message. Current
projections are bounded; original messages and append-only revisions survive.
"""
from datetime import datetime, timezone
from contextlib import nullcontext
import hashlib
import json

from .archive_memory import memory_execution_observations, memory_update_messages, parse_memory_update, parse_warm_context
from .domain import DomainFault, new_id, scope_contains, utc_now


MAX_PENDING_SOURCES = 128
MAX_BATCH_SOURCES = 64
MAX_BATCH_CHARS = 16000
# These expressions deliberately match the index. Retired source rows remain
# durable, but no hot query walks their historical prefix.
_SCOPE_EXPRESSIONS = (
    "archive_id", "COALESCE(json_extract(turn_json,'$.scope.owner_scope'),'')",
    "COALESCE(json_extract(turn_json,'$.scope.persona_id'),'')",
    "COALESCE(json_extract(turn_json,'$.scope.persona_version'),-1)",
    "COALESCE(json_extract(turn_json,'$.scope.group_id'),'')")
_SCOPE_WHERE = ' AND '.join(expression+'=?' for expression in _SCOPE_EXPRESSIONS)
_WINDOW_WHERE = 'archive_id=? AND owner_scope=? AND persona_id=? AND persona_version=? AND group_id=?'


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def initialize_warm_memory(tx):
    """Call once from the existing Surface schema initialization transaction."""
    tx.execute("""CREATE TABLE IF NOT EXISTS qq_archive_warm_context(
        owner_scope TEXT NOT NULL,persona_id TEXT NOT NULL,group_id TEXT NOT NULL,archive_id TEXT NOT NULL,
        persona_version INTEGER NOT NULL,version INTEGER NOT NULL,revision_id TEXT NOT NULL,
        context_json TEXT NOT NULL,sources_json TEXT NOT NULL,coverage_json TEXT NOT NULL DEFAULT '{}',updated_at TEXT NOT NULL,
        PRIMARY KEY(owner_scope,persona_id,group_id,archive_id))""")
    tx.execute("""CREATE TABLE IF NOT EXISTS qq_archive_warm_revisions(
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,revision_id TEXT UNIQUE NOT NULL,
        owner_scope TEXT NOT NULL,persona_id TEXT NOT NULL,group_id TEXT NOT NULL,archive_id TEXT NOT NULL,
        persona_version INTEGER NOT NULL,previous_revision_id TEXT,before_context_json TEXT NOT NULL,
        after_context_json TEXT NOT NULL,before_sources_json TEXT NOT NULL,after_sources_json TEXT NOT NULL,
        change_reason TEXT NOT NULL,reason_source TEXT NOT NULL,recorded_at TEXT NOT NULL,
        before_coverage_json TEXT NOT NULL DEFAULT '{}',after_coverage_json TEXT NOT NULL DEFAULT '{}')""")
    for table, names in (('qq_archive_warm_context', ('coverage_json',)),
                         ('qq_archive_warm_revisions', ('before_coverage_json','after_coverage_json'))):
        columns = {row['name'] for row in tx.execute('PRAGMA table_info('+table+')')}
        for name in names:
            if name not in columns:
                tx.execute('ALTER TABLE '+table+' ADD COLUMN '+name+" TEXT NOT NULL DEFAULT '{}'")
    tx.execute("CREATE INDEX IF NOT EXISTS qq_archive_warm_revision_scope ON qq_archive_warm_revisions"
               "(owner_scope,persona_id,group_id,archive_id,sequence)")
    for operation in ("UPDATE", "DELETE"):
        tx.execute(f"CREATE TRIGGER IF NOT EXISTS qq_archive_warm_revision_no_{operation.lower()} "
                   f"BEFORE {operation} ON qq_archive_warm_revisions BEGIN "
                   "SELECT RAISE(ABORT,'Warm memory revisions are append-only'); END")
    tx.execute('CREATE INDEX IF NOT EXISTS qq_archive_summary_window_recent ON qq_archive_summary_turns('
               + ','.join(_SCOPE_EXPRESSIONS) + ',sequence)')
    migrate = tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_archive_summary_windows'").fetchone() is None
    tx.execute('''CREATE TABLE IF NOT EXISTS qq_archive_summary_windows(
        archive_id TEXT NOT NULL,owner_scope TEXT NOT NULL,persona_id TEXT NOT NULL,
        persona_version INTEGER NOT NULL,group_id TEXT NOT NULL,retired_sequence INTEGER NOT NULL DEFAULT 0,
        latest_sequence INTEGER NOT NULL,observed_count INTEGER NOT NULL,summarized_observed_count INTEGER NOT NULL DEFAULT 0,
        pending INTEGER NOT NULL,first_pending_at TEXT NOT NULL,updated_at TEXT NOT NULL,
        PRIMARY KEY(archive_id,owner_scope,persona_id,persona_version,group_id))''')
    tx.execute('CREATE INDEX IF NOT EXISTS qq_archive_summary_windows_pending ON qq_archive_summary_windows'
               '(pending,archive_id,first_pending_at,owner_scope,persona_id,persona_version,group_id)')
    tx.execute('''CREATE TRIGGER IF NOT EXISTS qq_archive_summary_binding_changed
        AFTER UPDATE OF owner_scope,persona_id,persona_version ON qq_archives
        WHEN OLD.owner_scope!=NEW.owner_scope OR OLD.persona_id!=NEW.persona_id OR OLD.persona_version!=NEW.persona_version
        BEGIN UPDATE qq_archive_summary_windows SET pending=0 WHERE pending=1 AND archive_id=OLD.archive_id; END''')
    tx.execute('''CREATE TRIGGER IF NOT EXISTS qq_archive_summary_archive_removed AFTER DELETE ON qq_archives
        BEGIN UPDATE qq_archive_summary_windows SET pending=0 WHERE pending=1 AND archive_id=OLD.archive_id; END''')
    if migrate:
        # One-time migration of the original queue. Restart discovery thereafter
        # reads only pending windows, never GROUP BY across retained history.
        tx.execute('INSERT INTO qq_archive_summary_windows(archive_id,owner_scope,persona_id,persona_version,group_id,'
            'latest_sequence,observed_count,pending,first_pending_at,updated_at) SELECT '
            + ','.join(_SCOPE_EXPRESSIONS) + ',MAX(sequence),COUNT(*),1,MIN(created_at),MAX(created_at) '
            'FROM qq_archive_summary_turns GROUP BY '+','.join(_SCOPE_EXPRESSIONS))
        for row in tx.execute('SELECT * FROM qq_archive_summary_windows WHERE observed_count>?', (MAX_PENDING_SOURCES,)).fetchall():
            cutoff = tx.execute('SELECT sequence FROM qq_archive_summary_turns WHERE '+_SCOPE_WHERE+
                ' ORDER BY sequence DESC LIMIT 1 OFFSET ?', (*_window_key(row),MAX_PENDING_SOURCES)).fetchone()
            tx.execute('UPDATE qq_archive_summary_windows SET retired_sequence=? WHERE '+_WINDOW_WHERE,
                       (cutoff['sequence'],*_window_key(row)))


def _window_key(scope):
    return tuple(scope[key] for key in ('archive_id','owner_scope','persona_id','persona_version','group_id'))


def _register_source(tx, archive_id, scope, sequence, now):
    scope = scope or {'archive_id':archive_id,'owner_scope':'','persona_id':'','persona_version':-1,'group_id':''}
    key = _window_key(scope)
    tx.execute('INSERT INTO qq_archive_summary_windows(archive_id,owner_scope,persona_id,persona_version,group_id,'
        'latest_sequence,observed_count,pending,first_pending_at,updated_at) VALUES(?,?,?,?,?,?,1,1,?,?) '
        'ON CONFLICT(archive_id,owner_scope,persona_id,persona_version,group_id) DO UPDATE SET '
        'latest_sequence=excluded.latest_sequence,observed_count=observed_count+1,pending=1,'
        'first_pending_at=CASE WHEN pending=0 THEN excluded.first_pending_at ELSE first_pending_at END,updated_at=excluded.updated_at',
        (*key,sequence,now,now))
    window = tx.execute('SELECT retired_sequence FROM qq_archive_summary_windows WHERE '+_WINDOW_WHERE,key).fetchone()
    cutoff = tx.execute('SELECT sequence FROM qq_archive_summary_turns WHERE '+_SCOPE_WHERE+
        ' AND sequence>? ORDER BY sequence DESC LIMIT 1 OFFSET ?', (*key,window['retired_sequence'],MAX_PENDING_SOURCES)).fetchone()
    if cutoff:
        tx.execute('UPDATE qq_archive_summary_windows SET retired_sequence=? WHERE '+_WINDOW_WHERE,(cutoff['sequence'],*key))


def pending_summary_archives(tx):
    """Original scheduler discovery: active scoped windows, no source-history scan."""
    return [row['archive_id'] for row in tx.execute('SELECT DISTINCT w.archive_id '
        'FROM qq_archive_summary_windows w JOIN qq_archives a ON a.archive_id=w.archive_id WHERE w.pending=1 '
        "AND (w.owner_scope='' OR (w.owner_scope=a.owner_scope AND w.persona_id=a.persona_id AND w.persona_version=a.persona_version))")]


def _retire_window(tx, window, through_sequence):
    key = _window_key(window)
    tx.execute('UPDATE qq_archive_summary_windows SET retired_sequence=MAX(retired_sequence,?),'
        'summarized_observed_count=MAX(summarized_observed_count,?) WHERE '+_WINDOW_WHERE,
        (through_sequence,window['observed_count'],*key))
    current = tx.execute('SELECT retired_sequence FROM qq_archive_summary_windows WHERE '+_WINDOW_WHERE,key).fetchone()
    first = tx.execute('SELECT created_at FROM qq_archive_summary_turns WHERE '+_SCOPE_WHERE+
        ' AND sequence>? ORDER BY sequence LIMIT 1', (*key,current['retired_sequence'])).fetchone()
    tx.execute('UPDATE qq_archive_summary_windows SET pending=?,first_pending_at=?,updated_at=? WHERE '+_WINDOW_WHERE,
               (int(first is not None),first['created_at'] if first else utc_now(),utc_now(),*key))


def _initialized(tx):
    return tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_archive_warm_context'").fetchone() is not None


def _scope(row, archive_id, group_id):
    return {"owner_scope": row['owner_scope'], "persona_id": row['persona_id'],
            "persona_version": row['persona_version'], "group_id": str(group_id), "archive_id": str(archive_id)}


def _key(scope):
    return tuple(scope[key] for key in ('owner_scope', 'persona_id', 'group_id', 'archive_id'))


def _binding(tx, handle_id):
    row = tx.execute('SELECT q.*,o.conversation_id,o.result_json,o.status operation_status FROM qq_inbox q JOIN operations o '
        'ON o.handle_id=q.handle_id AND o.owner_scope=q.owner_scope WHERE q.handle_id=?', (handle_id,)).fetchone()
    if row is None:
        return None
    payload = json.loads(row['payload_json'])
    conversation_id = row['conversation_id']
    if conversation_id is None and row['operation_status'] == 'completed':
        result = json.loads(row['result_json'] or '{}')
        # SILENT preparation is terminal without Runtime.submit_existing. Its
        # committed result carries the original prepared conversation binding.
        if result.get('classification') == 'observed_no_reply':
            conversation_id = result.get('conversation_id')
    mapped = tx.execute('SELECT conversation_key FROM qq_conversations WHERE conversation_id=? '
        'AND endpoint_id=? AND bot_identity=? AND owner_scope=?',
        (conversation_id, row['endpoint_id'], row['bot_identity'], row['owner_scope'])).fetchone()
    group = str(payload.get('group_id') or '')
    prefix = 'group:'+group+':archive:'
    if not group or mapped is None or not mapped['conversation_key'].startswith(prefix):
        return None
    return {"handle_id": row['handle_id'], "owner_scope": row['owner_scope'],
        "endpoint_id": row['endpoint_id'], "bot_identity": row['bot_identity'],
        "message_key": row['message_key'], "watermark": row['watermark'],
        "conversation_id": conversation_id, "group_id": group,
        "archive_id": mapped['conversation_key'][len(prefix):],
        "payload_sha256": _hash(payload), "observed_at": row['received_at'],
        "sender_qq": str(payload.get('user_id') or 'unknown'),
        "sent_at": payload.get('time'), "recalled": payload.get('recalled') is True}, payload


def _saved_offline_text(tx, source):
    from .conversation_memory import _offline_reply
    row = tx.execute("SELECT result_json FROM operations WHERE handle_id=? AND owner_scope=? AND status='completed'",
                     (source['handle_id'], source['owner_scope'])).fetchone()
    return _offline_reply(json.loads(row[0] or '{}')) if row else None


def _source_valid(tx, source):
    """Exact source-only lookups, never a search across message history."""
    current = _binding(tx, source.get('handle_id'))
    if current is None:
        return False
    bound, _ = current
    if bound['recalled'] or bound != {k: source[k] for k in bound if k in source}:
        return False
    if 'offline_output_sha256' in source:
        text = _saved_offline_text(tx, source)
        if text is None or hashlib.sha256(text.encode()).hexdigest() != source['offline_output_sha256']:
            return False
    quote = source.get('quote_source')
    return ((not quote or _source_valid(tx, quote))
            and all(_source_valid(tx, target) for target in source.get('reply_sources', [])))


def _source_tree(source):
    yield source
    if source.get('quote_source'):
        yield from _source_tree(source['quote_source'])
    for target in source.get('reply_sources', []):
        yield from _source_tree(target)


def _load(tx, scope):
    if not _initialized(tx):
        return None
    return tx.execute('SELECT * FROM qq_archive_warm_context WHERE owner_scope=? AND persona_id=? '
        'AND group_id=? AND archive_id=?', _key(scope)).fetchone()


def read_warm_context(tx, *, owner_scope, persona_id, group_id, archive_id, now=None,
                      upper_watermark_exclusive=None, excluded_source_ids=()):
    """Pure read. Caller supplies its already-authorized archive owner scope.

    A source withdrawal suppresses this derived paragraph, not its historical
    snapshot or the original conversation. No unsupported partial paraphrase is
    fabricated when the removed source may support multiple parts of a paragraph.
    """
    scope = {"owner_scope": owner_scope, "persona_id": persona_id,
             "group_id": str(group_id), "archive_id": str(archive_id)}
    empty = {"schema": "qq.archive-warm-context.v1", "scope": scope, "description": "", "overview": "",
        "status": "empty", "as_of": None, "revision_id": None, "version": 0,
        "valid_for_action": False, "source_turn_keys": [], "source_refs": [], "coverage": {},
        "evidence_status": "derived_group_context_not_persona_or_execution_fact",
        "freshness": "Historical context as of its sources; present applicability must be checked."}
    archive = tx.execute('SELECT owner_scope,persona_id,persona_version FROM qq_archives WHERE archive_id=?',
                         (archive_id,)).fetchone()
    if archive is None or archive['owner_scope'] != owner_scope or archive['persona_id'] != persona_id:
        return {**empty, "status": "scope_unavailable"}
    row = _load(tx, scope)
    if row is None:
        return empty
    content, sources = json.loads(row['context_json']), json.loads(row['sources_json'])
    scope['persona_version'] = row['persona_version']
    out = {**empty, "scope": scope, "as_of": row['updated_at'],
           "revision_id": row['revision_id'], "version": row['version'],
           "source_turn_keys": content['source_turn_keys'], "coverage": json.loads(row['coverage_json']),
           "source_refs": list(dict.fromkeys('qq-inbox:'+str(source['watermark'])
               for key in content['source_turn_keys'] if key in sources for source in _source_tree(sources[key])))}
    moment = datetime.fromisoformat((now or utc_now()).replace('Z', '+00:00'))
    out['age_seconds'] = max(0, round((moment-datetime.fromisoformat(row['updated_at'].replace('Z','+00:00'))).total_seconds(), 3))
    dates = sorted(source['observed_at'] for root in sources.values() for source in _source_tree(root))
    out['source_period'] = {'first_observed_at': dates[0] if dates else None,
                            'last_observed_at': dates[-1] if dates else None}
    if row['persona_version'] != archive['persona_version']:
        return {**out, 'status': 'persona_binding_changed'}
    missing = [key for key in content['source_turn_keys'] if key not in sources or not _source_valid(tx, sources[key])]
    if missing:
        return {**out, 'status': 'source_withdrawn_or_changed', 'unavailable_source_turn_keys': missing,
                'original_snapshot_retained': True}
    excluded = set(excluded_source_ids)
    def outside(source):
        return (source['handle_id'] in excluded or (upper_watermark_exclusive is not None
            and source['watermark'] >= upper_watermark_exclusive) or (source.get('quote_source') and outside(source['quote_source']))
            or any(outside(target) for target in source.get('reply_sources', [])))
    if any(outside(source) for source in sources.values()):
        return {**out, 'status': 'outside_consumed_input_boundary', 'original_snapshot_retained': True}
    return {**out, **({"open_self_quotes":content["open_self_quotes"]} if content.get("open_self_quotes") else {}), "description": content['description'], "overview": content['description'],
            "status": "as_of_snapshot" if content['description'] else "empty",
            "valid_for_action": bool(content['description'])}


def assert_warm_context_current(tx, view, *, upper_watermark_exclusive=None, excluded_source_ids=()):
    if not isinstance(view, dict) or not view.get('description'):
        return
    scope = view.get('scope') or {}
    current = read_warm_context(tx, **{key: scope.get(key) for key in ('owner_scope','persona_id','group_id','archive_id')},
                               upper_watermark_exclusive=upper_watermark_exclusive, excluded_source_ids=excluded_source_ids)
    if (current['description'] != view['description'] or current['revision_id'] != view.get('revision_id')
            or current['valid_for_action'] is not True):
        raise DomainFault(409, 'MEMORY_SOURCE_REVOKED', 'concurrency', 'Warm group context changed or its source was withdrawn')


def read_warm_revisions(tx, *, owner_scope, persona_id, group_id, archive_id, before_sequence=None, limit=20):
    """Bounded append-only history for an already-authorized scoped UI."""
    if not _initialized(tx):
        return []
    cursor = ' AND sequence<?' if before_sequence is not None else ''
    args = (owner_scope,persona_id,str(group_id),str(archive_id)) + ((before_sequence,) if before_sequence is not None else ())
    rows = tx.execute('SELECT * FROM qq_archive_warm_revisions WHERE owner_scope=? AND persona_id=? '
        'AND group_id=? AND archive_id=?'+cursor+' ORDER BY sequence DESC LIMIT ?',
        (*args,max(1,min(50,int(limit))))).fetchall()
    return [dict(row) for row in rows]


def archive_recent_turns(surfaces, archive_id, *, group_id=None, owner_scope=None):
    with surfaces.store.connect() as tx:
        archive = tx.execute('SELECT owner_scope,persona_id,persona_version FROM qq_archives WHERE archive_id=?',(archive_id,)).fetchone()
        if archive is None or (owner_scope is not None and owner_scope != archive['owner_scope']):
            return []
        scope = _scope(archive, archive_id, group_id) if group_id is not None else {
            'archive_id':archive_id,'owner_scope':'','persona_id':'','persona_version':-1,'group_id':''}
        window = tx.execute('SELECT retired_sequence FROM qq_archive_summary_windows WHERE '+_WINDOW_WHERE,_window_key(scope)).fetchone()
        if window is None:
            return []
        rows = tx.execute('SELECT turn_json FROM qq_archive_summary_turns WHERE '+_SCOPE_WHERE+
            ' AND sequence>? ORDER BY sequence DESC LIMIT 8', (*_window_key(scope),window['retired_sequence'])).fetchall()
        turns = [json.loads(row['turn_json']) for row in reversed(rows)]
        for turn in turns:
            if turn.get('source') and not _source_valid(tx, turn['source']):
                _withhold_turn(turn)
        return turns


def update_archive_summary(surfaces, archive_id, payload, output, result=None, *, source_handle_id=None,
                           enqueue_only=False, _connection=None, _reply_context=None):
    result = result if isinstance(result, dict) else {}
    now = utc_now()
    with (nullcontext() if _connection is not None else surfaces.store._write_lock), \
            (nullcontext(_connection) if _connection is not None else surfaces.store.connect()) as tx:
        archive = tx.execute('SELECT last_summary,owner_scope,persona_id,persona_version FROM qq_archives WHERE archive_id=?',
                             (archive_id,)).fetchone()
        if archive is None:
            return {'state': 'archive_unavailable'}
        source = None
        if source_handle_id is not None:
            captured = _binding(tx, source_handle_id)
            if captured is None:
                return {'state': 'source_unavailable'}
            source, payload = captured
            if source['archive_id'] != archive_id or not scope_contains(archive['owner_scope'], source['owner_scope']):
                return {'state': 'source_scope_mismatch'}
        sender = payload.get('sender') if isinstance(payload.get('sender'), dict) else {}
        incoming, _, reply_to = surfaces._message_parts(payload, str(payload.get('self_id') or ''))
        observations, omitted = memory_execution_observations(result)
        delivery = result.get('delivery') or {}
        confirmed = delivery.get('status') in {'APPLIED','PARTIALLY_APPLIED'}
        # Legacy callers retain their original protocol. New bound sources may
        # never turn an unsent candidate or a failed result into SELF history.
        reply = output if source is None else (delivery.get('visible_output') or output) if confirmed else ''
        turn = {'message_id': str(payload.get('message_id') or ''),
            'sender_qq': str(payload.get('user_id') or 'unknown'),
            'sender_name': sender.get('card') or sender.get('nickname') or '未提供',
            'message': incoming[:6000], 'virtual_person_reply': reply[:6000],
            'virtual_person_qq': str(payload.get('self_id') or ''), 'sent_at': payload.get('time'),
            'observed_at': now, 'execution_observations': observations, 'execution_observation_omissions': omitted}
        if source is not None:
            turn.update(scope=_scope(archive, archive_id, source['group_id']), source=source,
                source_kind='original_incoming', native_author={'qq': turn['sender_qq'], 'name': turn['sender_name']},
                original_incoming=incoming[:6000], message_truncated=len(incoming)>6000,
                self_output_status='confirmed_delivery' if confirmed else 'none')
            if reply_to:
                quoted = tx.execute('SELECT handle_id FROM qq_inbox WHERE endpoint_id=? AND bot_identity=? '
                    'AND owner_scope=? AND message_key=? AND watermark<?',
                    (source['endpoint_id'], source['bot_identity'], source['owner_scope'], reply_to, source['watermark'])).fetchone()
                quote = _binding(tx, quoted['handle_id']) if quoted else None
                turn['native_quote'] = {'message_id': reply_to, 'status': 'unresolved', 'author_qq': None}
                if quote and quote[0]['archive_id'] == archive_id and quote[0]['group_id'] == source['group_id']:
                    source['quote_source'] = quote[0]
                    turn['native_quote'].update(status='recalled' if quote[0]['recalled'] else 'bound',
                        author_qq=quote[0]['sender_qq'], source_handle_id=quote[0]['handle_id'],
                        text=surfaces.store.qq_history_text(quote[1])[:6000],
                        interpretation='Quoted speaker evidence; never the outer author speaking about themselves.')
        emission_id = result.get('progress_emission_id')
        if emission_id:
            turn.update(message='', in_response_to_message_id=turn['message_id'],
                        emission_id=emission_id, task_completion_evidence=False)
        if source is not None and not confirmed and _reply_context is None and not emission_id:
            # Only the committed operation can establish a visible transcript.
            offline = _saved_offline_text(tx, source)
            if offline:
                source['offline_output_sha256'] = hashlib.sha256(offline.encode()).hexdigest()
                turn.update(virtual_person_reply=offline[:6000], self_output_status='visible_offline_transcript')
        turn_key = str(emission_id or payload.get('message_id') or _hash(payload))
        if source is not None:
            turn_key = 'source:'+str(source_handle_id)+(':'+str(emission_id) if emission_id else '')
        if source is not None and _reply_context is not None:
            # This is one historical record of the already-observed delivery,
            # not another send and not an answer attributed solely to root.
            source['reply_sources'] = _reply_context['dependencies']
            source['evidence_role'] = 'confirmed_self_delivery'
            source['reply_author_qq'] = turn['virtual_person_qq'] or source['bot_identity']
            turn_key = 'reply:'+_reply_context['emission_key']
            turn.update(message='', original_incoming='', message_id='', native_quote=None,
                native_author={'qq': source['reply_author_qq'], 'name': 'SELF'},
                source_kind='confirmed_self_reply', reply_targets={
                    'kind': _reply_context['target_kind'],
                    'source_turn_keys': _reply_context['target_turn_keys'],
                    'interpretation': ('One confirmed SELF reply jointly responding to these original inputs.'
                        if _reply_context['target_kind']=='multiple' else
                        'Confirmed group reply; its exact input targets are unavailable. Do not infer a root-only reply.')})
        turn['turn_key'] = turn_key
        inserted = tx.execute('INSERT OR IGNORE INTO qq_archive_summary_turns(archive_id,turn_key,turn_json,created_at) '
                   'VALUES(?,?,?,?)', (archive_id, turn_key, _json(turn), now))
        if inserted.rowcount:
            _register_source(tx, archive_id, turn.get('scope'), inserted.lastrowid, now)
    if enqueue_only:
        return {'state': 'queued', 'archive_id': archive_id}
    return drain_archive_summary(surfaces, archive_id)


def enqueue_delivery_summary(surfaces, archive_id, *, source_handle_id, summary_inputs,
                             output, result, emission_key):
    """One bounded atomic enqueue from the original confirmed delivery receipt."""
    if (result.get('delivery') or {}).get('status') not in {'APPLIED', 'PARTIALLY_APPLIED'}:
        return {'state': 'delivery_unconfirmed'}
    with surfaces.store._write_lock, surfaces.store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        root = _binding(tx, source_handle_id)
        if root is None or root[0]['archive_id'] != archive_id:
            return {'state': 'source_unavailable'}
        selected = (summary_inputs or {}).get('sources') or []
        multiple = (summary_inputs or {}).get('target_kind') == 'multiple'
        if multiple and (not isinstance(selected, list) or not 2 <= len(selected) <= MAX_BATCH_SOURCES):
            return {'state': 'source_unavailable'}
        originals = {source_handle_id: root}
        for frozen in selected if multiple else []:
            captured = _binding(tx, frozen.get('source_handle_id'))
            if captured is None:
                return {'state': 'source_unavailable'}
            bound, payload = captured
            raw = tx.execute('SELECT payload_json FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                             (bound['handle_id'], bound['owner_scope'])).fetchone()
            if (any(bound[key] != root[0][key] for key in
                    ('owner_scope', 'endpoint_id', 'bot_identity', 'archive_id', 'group_id', 'conversation_id'))
                    or str(payload.get('message_id') or bound['message_key']) != frozen.get('message_id')
                    or bound['sender_qq'] != frozen.get('sender_qq')
                    or hashlib.sha256(raw['payload_json'].encode()).hexdigest() != frozen.get('source_sha256')):
                return {'state': 'source_changed'}
            originals[bound['handle_id']] = captured
        dependencies = []
        for handle, captured in originals.items():
            queued = update_archive_summary(surfaces, archive_id, captured[1], '', {},
                source_handle_id=handle, enqueue_only=True, _connection=tx)
            if queued['state'] != 'queued':
                return queued
            original = tx.execute('SELECT turn_json FROM qq_archive_summary_turns WHERE archive_id=? AND turn_key=?',
                                  (archive_id, 'source:'+handle)).fetchone()
            dependencies.append(json.loads(original['turn_json'])['source'])
        return update_archive_summary(surfaces, archive_id, root[1], output, result,
            source_handle_id=source_handle_id, enqueue_only=True, _connection=tx,
            _reply_context={'target_kind': 'multiple' if multiple else 'group_or_unknown',
                'target_turn_keys': ['source:'+item['source_handle_id'] for item in selected] if multiple else [],
                'dependencies': dependencies, 'emission_key': emission_key})


def drain_archive_summary(surfaces, archive_id):
    """One coalesced batch; invoke from the original owned background worker.

    Caller may re-arm one wakeup when pending. Model calls keep Runtime's own
    cancellation registry; shutdown must join that original caller, not detach
    this function into an unowned daemon or block incoming turns on it.
    """
    if surfaces._activation_stopped.is_set():
        return {'state': 'stopping', 'pending': True}
    if not getattr(getattr(getattr(surfaces, 'runtime', None), 'model', None), 'configured', False):
        return {'state': 'model_unavailable', 'pending': True}
    with surfaces._archive_summary_lock:
        if archive_id in surfaces._archive_summaries_active:
            return {'state': 'already_active', 'pending': True}
        surfaces._archive_summaries_active.add(archive_id)
    try:
        return flush_archive_summary(surfaces, archive_id)
    finally:
        with surfaces._archive_summary_lock:
            surfaces._archive_summaries_active.discard(archive_id)


def _catalog(sources):
    return {key: {name: source.get(name) for name in
        ('sender_qq','observed_at','sent_at','message_key','group_id','archive_id')}
        | ({'quoted_author_qq': source['quote_source']['sender_qq'],
            'quoted_message_id': source['quote_source']['message_key']} if source.get('quote_source') else {})
        | ({'evidence_role': source['evidence_role'], 'reply_author_qq': source['reply_author_qq']}
           if source.get('evidence_role') == 'confirmed_self_delivery' else {})
        | ({'parts': {'incoming': {'speaker_qq': source['sender_qq']},
                       'offline_reply': {'speaker_qq': source['bot_identity'],
                                         'status': 'visible_offline_transcript_not_delivery'}}}
           if source.get('offline_output_sha256') else {})
        for key, source in sources.items()}


def _withhold_turn(turn):
    turn.update(message='', original_incoming='', virtual_person_reply='', native_quote=None,
                execution_observations=[], source_unavailable=True, self_output_status='withheld_source_changed')


def _model_turn(turn):
    if not turn.get('source'):
        return dict(turn)
    # Source bindings/hashes remain in the immutable source batch. The model
    # needs attributed text, not a second copy of the whole binding per source.
    projected = {key:turn[key] for key in ('turn_key','native_author','original_incoming',
        'virtual_person_reply','virtual_person_qq','self_output_status','sent_at','observed_at',
        'message_truncated','source_unavailable','emission_id') if key in turn}
    if turn.get('reply_targets') is not None:
        projected['source_kind'] = turn['source_kind']
        projected['reply_targets'] = {**turn['reply_targets'],
            'source_turn_keys': list(turn['reply_targets']['source_turn_keys'])}
    if turn.get('native_quote'):
        projected['native_quote'] = dict(turn['native_quote'])
    if turn.get('execution_observations'):
        projected['execution_observations'] = turn['execution_observations'][:8]
        projected['execution_observation_omissions'] = turn.get('execution_observation_omissions',0)+max(0,len(turn['execution_observations'])-8)
    while len(_json(projected)) > MAX_BATCH_CHARS:
        targets = projected.get('reply_targets')
        if targets and len(targets['source_turn_keys']) > 1:
            targets['source_turn_keys'].pop()
            targets['omitted_target_count'] = targets.get('omitted_target_count', 0)+1
            continue
        fields = [(projected,key) for key in ('original_incoming','virtual_person_reply') if projected.get(key)]
        quote = projected.get('native_quote') or {}
        if quote.get('text'):
            fields.append((quote,'text'))
        if not fields:
            break
        container, field = max(fields,key=lambda pair:len(pair[0][pair[1]]))
        container[field] = container[field][:len(container[field])//2]
        projected['source_text_truncated_for_summary'] = True
    return projected


def _quote_selection(document, previous, source_aliases):
    # A partial update omitted the register. Retain its items in the model's
    # source namespace so restore() and the normal authorization checks run.
    if 'open_self_quotes' not in document:
        wire_keys = {canonical: alias for alias, canonical in source_aliases.items()}
        document['open_self_quotes'] = [
            {'turn_key': wire_keys.get(q['turn_key'], q['turn_key']), 'quote': q['quote']}
            for q in (previous or {}).get('open_self_quotes', [])]
    return document['open_self_quotes']


def _review_new_commitments(doc, decisions, previous, aliases):
    """Only the per-reply ownership decision can introduce a new pending quote.
    The overview's list may carry previous quotes but cannot bypass attribution.
    Exact source and visibility checks are performed by _merge_reviewed_quotes.
    """
    warm = doc.get('warm_context')
    if isinstance(warm,dict) and isinstance(warm.get('open_self_quotes'),list):
        old = {(q['turn_key'],q['quote']) for q in (previous or {}).get('open_self_quotes',[])}
        warm['open_self_quotes'] = [q for q in warm['open_self_quotes'] if isinstance(q,dict)
            and isinstance(q.get('turn_key'),str) and isinstance(q.get('quote'),str)
            and (aliases.get(q['turn_key'],q['turn_key']),q['quote']) in old]
    return {key:d['quote'] for key,d in decisions.items()
            if isinstance(d,dict) and d.get('actor')=='SELF' and d.get('kind')=='undertaking'
            and isinstance(d.get('quote'),str)} if isinstance(decisions,dict) else {}


def _merge_reviewed_quotes(doc, decisions, previous, turns, aliases):
    """A prose no-op can accompany a new, source-verified SELF decision."""
    if not isinstance(decisions, dict):
        return
    observed = {t['turn_key']: t.get('virtual_person_reply') or '' for t in turns
                if t.get('self_output_status') in ('visible_offline_transcript','confirmed_delivery')}
    entries = [{'turn_key': key, 'quote': span} for key, span in decisions.items()
               if isinstance(span, str) and 0 < len(span.strip()) and len(span) <= 500
               and span in observed.get(aliases.get(key, key), '')]
    if not entries:
        return
    warm = doc.get('warm_context')
    if warm is None or warm == '':
        clearing = warm == ''
        # No replacement overview: copy the last valid snapshot into the same
        # source-key namespace as the model answer before merging new quotes.
        reverse = {value:key for key,value in aliases.items()}
        old = {} if clearing else (previous or {})
        warm = {'description': old.get('description') or '待兑现的交流约定见所引原话。',
                'source_turn_keys':[reverse.get(k,k) for k in old.get('source_turn_keys', [])]}
        doc['warm_context'] = warm
    if not isinstance(warm,dict):
        return
    spans = _quote_selection(warm, previous, aliases)
    if not isinstance(spans,list):
        return
    for entry in entries:
        if entry not in spans:
            spans.append(entry)
        keys = warm.get('source_turn_keys')
        if isinstance(keys,list) and entry['turn_key'] not in keys:
            keys.append(entry['turn_key'])


def _direct_reply_targets(tx, previous, sources, turns):
    """Match native replies only to unambiguous, fully delivered single-message outputs."""
    prior=(previous or {}).get('open_self_quotes') or []
    if not prior:return {}
    targets={}
    for t in turns:
        later=sources.get(t['turn_key'])
        ref=(t.get('native_quote') or {}).get('message_id')
        if not later or not ref or t.get('source_unavailable'):continue
        bound=_binding(tx,later['handle_id'])
        if not bound:continue
        from .qq_inbound_content import message_segments
        parts=message_segments(bound[1].get('message'))
        if not isinstance(parts,list):continue
        replies=[p for p in parts if isinstance(p,dict) and p.get('type')=='reply']
        if len(replies)!=1 or not isinstance(replies[0].get('data'),dict):continue
        data=replies[0]['data']
        ids=[data[k] for k in ('id','message_id') if k in data]
        if not ids or not all(type(v) in (str,int) and str(v)==str(ref) for v in ids):continue
        # Keep every authored text segment, including qualifiers after the quote.
        # No text-only proof of intent for an image, forward, or other attachment.
        if any(not isinstance(p,dict) or p.get('type') not in {'reply','at','text'} for p in parts):continue
        words=[p.get('data',{}).get('text') for p in parts if p.get('type')=='text' and isinstance(p.get('data'),dict)]
        if not words or not all(isinstance(w,str) for w in words):continue
        authored=''.join(words).strip()
        if not authored:continue
        matches=[]
        for q in prior:
            key=q['turn_key']; old=sources.get(key)
            if not old or not all(old.get(k)==later.get(k) for k in
                    ('endpoint_id','bot_identity','archive_id','group_id','conversation_id','owner_scope','sender_qq')):continue
            if old.get('reply_sources') and any(s.get('sender_qq')!=later['sender_qq'] for s in old['reply_sources']):
                continue
            if old['watermark']>=later['watermark'] or old.get('offline_output_sha256'):continue
            if key not in ('source:'+old['handle_id'],'reply:final:'+old['handle_id']):continue
            row=tx.execute("SELECT d.provider_message_id,d.output_hash,o.result_json FROM qq_runtime_deliveries d "
                "JOIN operations o ON o.handle_id=d.handle_id AND o.owner_scope=d.owner_scope "
                "WHERE d.handle_id=? AND d.owner_scope=? AND d.endpoint_id=? AND d.group_id=? AND d.archive_id=? "
                "AND o.conversation_id=? AND o.status='completed' AND d.status='APPLIED'",
                (old['handle_id'],old['owner_scope'],old['endpoint_id'],old['group_id'],old['archive_id'],old['conversation_id'])).fetchone()
            if not row:continue
            record=json.loads(row['result_json'] or '{}'); delivery=record.get('delivery') or {}
            ids=delivery.get('provider_message_ids'); visible=delivery.get('visible_output')
            if (delivery.get('status')!='APPLIED' or delivery.get('acknowledged_part_count')!=1
                    or not isinstance(ids,list) or len(ids)!=1 or str(ids[0])!=str(ref)
                    or json.loads(row['provider_message_id'] or 'null')!=ids or not isinstance(visible,str)
                    or visible!=record.get('output') or hashlib.sha256(visible.encode()).hexdigest()!=row['output_hash']
                    or q['quote'] not in visible):continue
            matches.append((key,q['quote'],str(ref),authored))
        if len(matches)==1:targets[t['turn_key']]=matches[0]
    return targets


def _preserve_unresolved(doc, decisions, previous, sources, turns, aliases, *, receipts=None, direct=None):
    """The overview can be rewritten freely; removing a pending quote needs later evidence."""
    prior = (previous or {}).get('open_self_quotes') or []
    if not prior:
        return
    warm = doc.get('warm_context')
    if warm is None or warm == '':
        reverse = {value:key for key,value in aliases.items()}
        warm = {'description': (previous['description'] if warm is None else ''),
                'source_turn_keys': [reverse.get(k,k) for k in previous['source_turn_keys']] if warm is None else []}
    if not isinstance(warm,dict):
        return
    active = _quote_selection(warm, previous, aliases)
    keys = warm.get('source_turn_keys')
    if not isinstance(active,list) or not isinstance(keys,list):
        return
    reverse = {value:key for key,value in aliases.items()}
    latest = {t['turn_key']:t for t in turns if not t.get('source_unavailable')}
    removed = set()
    for decision in decisions if isinstance(decisions,list) else ():
        if not isinstance(decision,dict):
            continue
        vals = [decision.get(k) for k in ('open_key','open_quote','later_key','later_quote')]
        if not all(isinstance(v,str) and v.strip() for v in vals):
            continue
        key, span, proof_key, proof = vals
        key, proof_key = aliases.get(key,key), aliases.get(proof_key,proof_key)
        if key not in sources or proof_key not in sources or sources[key]['watermark'] >= sources[proof_key]['watermark']:
            continue
        later = latest.get(proof_key,{})
        # Bind the claimed resolution to a named subject in the same utterance.
        # A bare "never mind" about a different topic cannot close this quote.
        subject = decision.get('subject_span')
        reply = (direct or {}).get(proof_key)
        linked = reply is not None and reply[:2] == (key,span)
        named = isinstance(subject,str) and bool(subject.strip()) and subject in span and subject in proof
        if (not named and not linked) or (key,span) not in {(q['turn_key'],q['quote']) for q in prior}:
            continue
        for field in ('original_incoming','virtual_person_reply'):
            utterance = later.get(field) or ''
            if proof not in utterance:
                continue
            if not named and (field!='original_incoming' or proof.strip().rstrip('。.') != reply[3].strip().rstrip('。.')):
                continue
            if receipts is not None and (key,span) not in removed:
                receipts.append({'open_key':key,'open_quote':span,'later_key':proof_key,
                                 'later_quote':proof,'later_part':field,'subject_span':subject if named else None,
                                 **({'quoted_provider_id':reply[2]} if linked else {})})
            removed.add((key,span))
            break
    removed.intersection_update((q['turn_key'],q['quote']) for q in prior)
    for q in prior:
        key, span = q['turn_key'], q['quote']
        entry = {'turn_key':reverse.get(key,key), 'quote':span}
        if (key,span) in removed:
            active[:] = [v for v in active if v != entry and v != {'turn_key':key,'quote':span}]
        elif entry not in active:
            active.append(entry)
        if entry in active and entry['turn_key'] not in keys:
            keys.append(entry['turn_key'])
    if active and not warm.get('description'):
        warm['description']='待兑现的交流约定见所引原话。'
    doc['warm_context'] = warm if warm.get('description') else ''


def flush_archive_summary(surfaces, archive_id):
    """One original bounded model call and one source/version guarded commit."""
    if surfaces._activation_stopped.is_set():
        return {'state': 'stopping', 'pending': True}
    with surfaces.store.connect() as tx:
        archive = tx.execute('SELECT last_summary,owner_scope,persona_id,persona_version,version,updated_at '
                             'FROM qq_archives WHERE archive_id=?', (archive_id,)).fetchone()
        if archive is None:
            return {'state': 'archive_unavailable', 'pending': False}
        window = tx.execute('SELECT * FROM qq_archive_summary_windows WHERE archive_id=? AND pending=1 '
            "AND (owner_scope='' OR (owner_scope=? AND persona_id=? AND persona_version=?)) "
            'ORDER BY first_pending_at,group_id LIMIT 1',
            (archive_id,archive['owner_scope'],archive['persona_id'],archive['persona_version'])).fetchone()
        if window is None:
            return {'state':'idle','pending':False}
        pending = tx.execute('SELECT sequence,turn_key,turn_json,created_at FROM qq_archive_summary_turns WHERE '+_SCOPE_WHERE+
            ' AND sequence>? ORDER BY sequence DESC LIMIT ?',
            (*_window_key(window),window['retired_sequence'],MAX_PENDING_SOURCES)).fetchall()
        if not pending:
            _retire_window(tx, window, window['latest_sequence'])
            return {'state': 'idle', 'pending': False}
        scope = {key:window[key] for key in ('owner_scope','persona_id','persona_version','group_id','archive_id')} if window['owner_scope'] else None
        moment = datetime.now(timezone.utc)
        age = (moment-datetime.fromisoformat(pending[-1]['created_at'].replace('Z','+00:00'))).total_seconds()
        collection_age = 3 if scope else 300
        if len(pending)<4 and sum(len(item['turn_json']) for item in pending)<6000 and age<collection_age:
            return {'state': 'collecting', 'pending': True, 'retry_after_seconds': max(0.1, collection_age-age)}
        candidates = pending[:MAX_BATCH_SOURCES] if scope else list(reversed(pending))[:8]
        batch, chars = [], 0
        for item in candidates:
            cost = len(_json(_model_turn(json.loads(item['turn_json']))))
            if batch and chars+cost>MAX_BATCH_CHARS:
                break
            batch.append(item)
            chars += cost
        batch.sort(key=lambda item:item['sequence'])
        turns = [json.loads(item['turn_json']) for item in batch]
        retirement_sequence = window['latest_sequence'] if scope else batch[-1]['sequence']
        captured_window = dict(window)
        if not scope:
            captured_window['observed_count'] = window['summarized_observed_count']+len(batch)
        old_warm = _load(tx, scope) if scope else None
        old_content = json.loads(old_warm['context_json']) if old_warm else {'description':'','source_turn_keys':[]}
        old_sources = json.loads(old_warm['sources_json']) if old_warm else {}
        old_coverage = json.loads(old_warm['coverage_json']) if old_warm else {}
        prior_view = read_warm_context(tx, **{k: scope[k] for k in ('owner_scope','persona_id','group_id','archive_id')}) if scope else None
        previous = ({'description': prior_view['description'], 'source_turn_keys': prior_view['source_turn_keys'], **({'open_self_quotes':old_content['open_self_quotes']} if old_content.get('open_self_quotes') else {})}
                    if prior_view and prior_view['valid_for_action'] else None)
        sources = dict(old_sources) if previous else {}
        source_states = []
        for turn in turns:
            source = turn.get('source')
            valid = bool(source and _source_valid(tx, source))
            source_states.append(valid)
            if valid:
                sources[turn['turn_key']] = source
                # A SELF event may be the only selected row at the 64-source
                # boundary. Its original target keys still have native proof.
                for dependency in source.get('reply_sources', []):
                    sources.setdefault('source:'+dependency['handle_id'], dependency)
            elif source:
                # Retain the raw source in the revision below, but do not send
                # withdrawn text to a new summarization as current evidence.
                _withhold_turn(turn)
        direct = _direct_reply_targets(tx, previous, sources, turns)
        for t in turns:
            if t['turn_key'] in direct:
                t['native_quote']['verified_self_quote'] = direct[t['turn_key']][1]
        observed_count = window['observed_count']-window['summarized_observed_count']
        coverage = {'policy':'bounded_recent_source_window','exhaustive':False,
            'pending_source_limit':MAX_PENDING_SOURCES,'batch_source_limit':MAX_BATCH_SOURCES,
            'batch_text_budget_chars':MAX_BATCH_CHARS,'window_observed_source_count':observed_count,
            'selected_source_count':len(batch),'valid_selected_source_count':sum(source_states),
            'omitted_source_count':max(0,observed_count-len(batch)),
            'selected_first_observed_at':min(item['created_at'] for item in batch),
            'selected_last_observed_at':max(item['created_at'] for item in batch),
            'retained_previous_context':bool(previous),
            'original_history_retained':True,
            'meaning':'Recent selected observations since the previous accepted summary batch; omitted sources remain in original history. Positions are not counts.'}
        warm_options = {'previous_warm_context': previous, 'source_catalog': _catalog(sources),
                        'scope': scope, 'snapshot_time': utc_now(), 'coverage':coverage} if scope else {}
    from .warm_source_aliases import project as project_source_keys, restore as restore_source_keys
    model_messages, source_aliases = project_source_keys(memory_update_messages(
        archive['last_summary'], [_model_turn(turn) for turn in turns], **warm_options))
    response = surfaces._advisory_complete(model_messages,
        [], timeout_seconds=30, audit_context={'stage':'archive_warm_memory'},
        options={'thinking':'disabled','response_format':'json_object'})
    resolution_receipts = []
    if scope:
        try:
            doc=json.loads(response.get('content') or '')
            decisions=doc.pop('commitment_decisions',None)
            selected = _review_new_commitments(doc, decisions, previous, source_aliases)
            _merge_reviewed_quotes(doc, selected, previous, turns, source_aliases)
            closed = doc.pop('resolved_self_quotes', None)
            _preserve_unresolved(doc, closed, previous, sources, turns, source_aliases, receipts=resolution_receipts, direct=direct)
            response={**response,'content':_json(doc)}
        except (TypeError,ValueError,AttributeError):
            pass
    response = restore_source_keys(response, source_aliases)
    try:
        update = json.loads(response.get('content') or '')
    except (ValueError, TypeError):
        update = None
    if isinstance(update,dict):
        notes = {k for k in ('type','change_reason_warm') if isinstance(update.get(k),str)}
        if notes:
            response = {**response,'content':_json({k:v for k,v in update.items() if k not in notes})}
    if surfaces._activation_stopped.is_set():
        return {'state': 'stopping', 'pending': True}
    summary = parse_memory_update(response.get('content'), archive['last_summary'])
    if summary is None:
        return {'state': 'invalid_response', 'pending': True, 'retry_after_seconds': 30}
    decoded = json.loads(response['content'])
    warm_requested = scope is not None and 'warm_context' in decoded
    candidate = decoded.get('warm_context')
    quotes = candidate.get('open_self_quotes') if isinstance(candidate, dict) else None
    if isinstance(candidate, dict) and 'open_self_quotes' in candidate:
        candidate = {k:v for k,v in candidate.items() if k!='open_self_quotes'}
    warm = parse_warm_context(candidate, previous, sources) if warm_requested else old_content
    if isinstance(warm,dict) and isinstance(candidate,dict):
        retained = []
        if 'open_self_quotes' not in decoded['warm_context']:
            # A partial/legacy projection did not decide to close the register.
            quotes = [{'turn_key':q['turn_key'],'quote':q['quote']}
                      for q in (previous or {}).get('open_self_quotes',[])]
        elif quotes is None:
            return {'state':'invalid_warm_context','pending':True,'retry_after_seconds':30}
        if quotes is not None:
            if not isinstance(quotes,list) or len(quotes)>16:
                return {'state':'invalid_warm_context','pending':True,'retry_after_seconds':30}
            for q in quotes:
                if not isinstance(q,dict) or set(q)!={'turn_key','quote'}:
                    return {'state':'invalid_warm_context','pending':True,'retry_after_seconds':30}
                key,span=q['turn_key'],q['quote']
                if not isinstance(key,str) or key not in sources or not isinstance(span,str) or not 1<=len(span.strip())<=500:
                    return {'state':'invalid_warm_context','pending':True,'retry_after_seconds':30}
                old = next((v for v in (previous or {}).get('open_self_quotes',[]) if v['turn_key']==key and v['quote']==span),None)
                if not old and not any(t['turn_key']==key and t.get('self_output_status') in ('visible_offline_transcript','confirmed_delivery')
                                       and span in (t.get('virtual_person_reply') or '') for t in turns):
                    return {'state':'invalid_warm_context','pending':True,'retry_after_seconds':30}
                retained.append({'turn_key':key,'quote':span,'sent_at':sources[key]['sent_at']})
            if retained:
                keys=list(dict.fromkeys(warm['source_turn_keys']+[q['turn_key'] for q in retained]))
                if len(keys)>64:return {'state':'invalid_warm_context','pending':True,'retry_after_seconds':30}
                warm={**warm,'source_turn_keys':keys,'open_self_quotes':retained}
    if warm is None:
        return {'state': 'invalid_warm_context', 'pending': True, 'retry_after_seconds': 30}
    new_sources = {key: sources[key] for key in warm['source_turn_keys']} if warm_requested else old_sources
    warm_changed = warm_requested and (warm != old_content or new_sources != old_sources
                                       or old_warm is None or old_warm['persona_version'] != scope['persona_version'])
    source_batch = [{'turn_key':item['turn_key'], 'turn':json.loads(item['turn_json']), 'queued_at':item['created_at']} for item in batch]
    if scope:
        source_batch[0]['source_window_coverage'] = coverage
        if resolution_receipts:
            source_batch[0]['resolved_commitment_evidence'] = resolution_receipts
    batch_hash = _hash({'scope':scope,'retirement_sequence':retirement_sequence,'source_keys':[item['turn_key'] for item in batch]}) if scope else hashlib.sha256(json.dumps([item['turn_key'] for item in batch], ensure_ascii=False, separators=(',',':')).encode()).hexdigest()
    change_reason = decoded.get('change_reason')
    reason_source = 'model_provided' if change_reason else 'legacy_protocol_unspecified'
    if not change_reason:
        change_reason = ('The accepted update retained the current summary unchanged.'
            if summary == archive['last_summary'] and not warm_changed else
            'The accepted update replaced summary state without a specific reason; both snapshots are retained.')
    now, revision_id = utc_now(), new_id('archive-memory-revision')
    with surfaces.store._write_lock, surfaces.store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        # Preserve the exact source snapshot across provider work, including a
        # recall or rebind occurring while the model was preparing its update.
        for turn, was_valid in zip(source_batch, source_states):
            source = turn['turn'].get('source')
            if source and _source_valid(tx, source) != was_valid:
                return {'state':'source_changed','pending':True,'retry_after_seconds':0}
        if direct and _direct_reply_targets(tx, previous, sources, turns)!=direct:
            return {'state':'source_changed','pending':True,'retry_after_seconds':0}
        if any(not _source_valid(tx, source) for source in sources.values()):
            return {'state':'source_changed','pending':True,'retry_after_seconds':0}
        prior_batch = tx.execute('SELECT 1 FROM qq_archive_memory_revisions WHERE archive_id=? AND owner_scope=? AND batch_sha256=?',
                                 (archive_id, archive['owner_scope'], batch_hash)).fetchone()
        sequences = json.dumps([item['sequence'] for item in batch])
        if prior_batch:
            if not scope:
                tx.execute('DELETE FROM qq_archive_summary_turns WHERE archive_id=? AND sequence IN (SELECT value FROM json_each(?))',
                           (archive_id, sequences))
            _retire_window(tx,captured_window,retirement_sequence)
            return {'state':'already_committed','pending':archive_id in pending_summary_archives(tx)}
        state_changed = summary != archive['last_summary'] or warm_changed
        changed = tx.execute('UPDATE qq_archives SET version=version+?,updated_at=CASE WHEN ? THEN ? ELSE updated_at END,last_summary=? '
            'WHERE archive_id=? AND owner_scope=? AND persona_id=? AND persona_version=? AND last_summary=? AND version=? AND updated_at=?',
            (int(state_changed), int(state_changed), now, summary, archive_id, archive['owner_scope'],
             archive['persona_id'], archive['persona_version'], archive['last_summary'], archive['version'], archive['updated_at'])).rowcount
        if not changed:
            return {'state':'archive_changed','pending':True,'retry_after_seconds':0}
        previous_revision = tx.execute('SELECT revision_id,after_memory FROM qq_archive_memory_revisions '
            'WHERE archive_id=? AND owner_scope=? ORDER BY sequence DESC LIMIT 1', (archive_id, archive['owner_scope'])).fetchone()
        previous_id = previous_revision['revision_id'] if previous_revision and previous_revision['after_memory']==archive['last_summary'] else None
        tx.execute('INSERT INTO qq_archive_memory_revisions(revision_id,archive_id,owner_scope,previous_revision_id,before_memory,after_memory,'
            'change_reason,reason_source,batch_sha256,source_batch_json,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (revision_id, archive_id, archive['owner_scope'], previous_id, archive['last_summary'], summary,
             change_reason, reason_source, batch_hash, _json(source_batch), now))
        if warm_changed:
            tx.execute('INSERT INTO qq_archive_warm_revisions(revision_id,owner_scope,persona_id,group_id,archive_id,persona_version,'
                'previous_revision_id,before_context_json,after_context_json,before_sources_json,after_sources_json,change_reason,reason_source,recorded_at,'
                'before_coverage_json,after_coverage_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (revision_id, *_key(scope), scope['persona_version'], old_warm['revision_id'] if old_warm else None,
                 _json(old_content), _json(warm), _json(old_sources), _json(new_sources), change_reason, reason_source, now,_json(old_coverage),_json(coverage)))
            tx.execute('INSERT INTO qq_archive_warm_context(owner_scope,persona_id,group_id,archive_id,persona_version,version,revision_id,context_json,sources_json,coverage_json,updated_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner_scope,persona_id,group_id,archive_id) DO UPDATE SET '
                'persona_version=excluded.persona_version,version=excluded.version,revision_id=excluded.revision_id,'
                'context_json=excluded.context_json,sources_json=excluded.sources_json,coverage_json=excluded.coverage_json,updated_at=excluded.updated_at',
                (*_key(scope), scope['persona_version'], (old_warm['version']+1 if old_warm else 1), revision_id, _json(warm), _json(new_sources), _json(coverage), now))
        if not scope:
            tx.execute('DELETE FROM qq_archive_summary_turns WHERE archive_id=? AND sequence IN (SELECT value FROM json_each(?))',
                       (archive_id, sequences))
        _retire_window(tx,captured_window,retirement_sequence)
        remaining = archive_id in pending_summary_archives(tx)
    return {'state':'committed','pending':remaining,'revision_id':revision_id,'warm_changed':bool(warm_changed)}
