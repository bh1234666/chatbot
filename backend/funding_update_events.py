"""Durable administrative funding changes admitted through the original QQ owner.

This outbox admits a typed accounting event, never a human utterance or a
payment receipt. It neither generates wording nor sends a provider message.
"""
import hashlib
import json

from .domain import new_id, utc_now


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def ensure_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS qq_funding_update_outbox(
        owner_scope TEXT NOT NULL, archive_id TEXT NOT NULL, version INTEGER NOT NULL,
        qq TEXT NOT NULL, before_fen INTEGER NOT NULL, after_fen INTEGER NOT NULL,
        operator_id TEXT NOT NULL, created_at TEXT NOT NULL, status TEXT NOT NULL,
        handle_id TEXT UNIQUE, endpoint_id TEXT, bot_identity TEXT, group_id TEXT,
        payload_sha256 TEXT, updated_at TEXT NOT NULL,
        PRIMARY KEY(owner_scope,archive_id,version))''')
    db.execute('CREATE INDEX IF NOT EXISTS qq_funding_update_pending '
               'ON qq_funding_update_outbox(status,created_at)')


def enqueue(db, *, owner_scope, archive_id, version, qq, before_fen, after_fen, operator_id, now):
    if after_fen <= before_fen:
        return
    db.execute('INSERT INTO qq_funding_update_outbox '
        '(owner_scope,archive_id,version,qq,before_fen,after_fen,operator_id,created_at,status,updated_at) '
        "VALUES(?,?,?,?,?,?,?,?,'PENDING',?)",
        (owner_scope, archive_id, version, qq, before_fen, after_fen, operator_id, now, now))


def cancel(db, owner_scope, archive_id, *, reason='funding_disabled'):
    """Withdraw only internal, unfinished inputs; physical receipts stay intact."""
    now = utc_now()
    records = db.execute("SELECT * FROM qq_funding_update_outbox WHERE owner_scope=? AND archive_id=? "
        "AND status IN ('PENDING','ADMITTED')", (owner_scope, archive_id)).fetchall()
    has_inbox = db.execute("SELECT 1 FROM sqlite_master WHERE name='qq_inbox'").fetchone()
    for record in records:
        if record['handle_id'] and has_inbox:
            source = db.execute('SELECT i.payload_json,o.status FROM qq_inbox i JOIN operations o '
                'ON o.handle_id=i.handle_id WHERE i.handle_id=?', (record['handle_id'],)).fetchone()
            if source and source['status'] in {'completed', 'failed', 'canceled', 'unknown'}:
                continue
            if source:
                payload = json.loads(source['payload_json'])
                payload.update(recalled=True, funding_update_canceled=reason)
                db.execute("UPDATE qq_inbox SET payload_json=?,status='RECALLED',updated_at=? WHERE handle_id=?",
                    (json.dumps(payload, ensure_ascii=False, sort_keys=True), now, record['handle_id']))
        db.execute("UPDATE qq_funding_update_outbox SET status='CANCELED',updated_at=? "
            'WHERE owner_scope=? AND archive_id=? AND version=?',
            (now, owner_scope, archive_id, record['version']))


def _enabled(db, owner_scope, archive_id):
    from .archive_token_funding import _read
    archive = db.execute('SELECT status,owner_scope FROM qq_archives WHERE archive_id=?', (archive_id,)).fetchone()
    return bool(archive and archive['status'] == 'ACTIVE' and archive['owner_scope'] == owner_scope
                and _read(db, owner_scope, archive_id)['settings']['funding_enabled'])


def _route(db, record):
    """Require one exact active Archive/group binding, never a private fallback."""
    from .qq_input_admission import participation_binding
    routes = []
    for row in db.execute("SELECT * FROM group_memberships WHERE owner_scope=? AND status='JOINED'",
                          (record['owner_scope'],)).fetchall():
        binding = json.loads(row['channel_binding_json'] or '{}')
        if binding.get('active_archive_id') != record['archive_id']:
            continue
        endpoint = db.execute("SELECT * FROM endpoints WHERE endpoint_id=? AND kind='qq' AND status='PUBLISHED'",
                              (binding.get('endpoint_id'),)).fetchone()
        if endpoint is None or endpoint['owner_scope'] != record['owner_scope']:
            continue
        config = json.loads(endpoint['configuration_json'])
        bot = str(config.get('bot_identity') or '')
        group = str(row['group_id'])
        allowed = config.get('allowed_groups') or []
        if (config.get('outbound_enabled') is not True or not bot.isdecimal() or int(bot) <= 0
                or allowed and group not in {str(item) for item in allowed}):
            continue
        active = participation_binding(db, endpoint['endpoint_id'], group, endpoint['owner_scope'])
        if active and active['active_archive_id'] == record['archive_id']:
            routes.append((endpoint, bot, group))
    unique = {(r[0]['endpoint_id'], r[1], r[2]): r for r in routes}
    return next(iter(unique.values())) if len(unique) == 1 else None


def event_for(db, inbox):
    """Only an atomic outbox/inbox binding authenticates a funding event."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='qq_funding_update_outbox'").fetchone():
        return None
    row = db.execute("SELECT * FROM qq_funding_update_outbox WHERE handle_id=? AND status IN ('ADMITTED','SETTLED')",
                     (inbox['handle_id'],)).fetchone()
    if row is None:
        return None
    payload = json.loads(inbox['payload_json'])
    expected_scope = (f"{row['owner_scope']}/qq:{row['endpoint_id']}:{row['bot_identity']}/"
                      f"group:{row['group_id']}/archive:{row['archive_id']}")
    if (inbox['owner_scope'] != expected_scope or inbox['endpoint_id'] != row['endpoint_id']
            or str(inbox['bot_identity']) != row['bot_identity'] or inbox['payload_hash'] != row['payload_sha256']
            or inbox['message_key'] != f"funding-update:{row['archive_id']}:{row['version']}"
            or digest(inbox['payload_json']) != row['payload_sha256'] or payload.get('recalled') is True
            or not _enabled(db, row['owner_scope'], row['archive_id'])):
        return None
    route = _route(db, row)
    if route is None or (route[0]['endpoint_id'], route[1], route[2]) != (
            row['endpoint_id'], row['bot_identity'], row['group_id']):
        return None
    from .archive_token_funding import yuan
    return {'event_kind': 'funding_update', 'event_key': inbox['message_key'],
        'actor_id': row['qq'], 'target_id': row['bot_identity'], 'self_id': row['bot_identity'],
        'group_id': row['group_id'], 'archive_id': row['archive_id'], 'funding_version': row['version'],
        'before_amount_cny': yuan(row['before_fen']), 'after_amount_cny': yuan(row['after_fen']),
        'increase_amount_cny': yuan(row['after_fen'] - row['before_fen']), 'currency': 'CNY',
        'registered_by': row['operator_id'], 'occurred_at': payload['time'],
        'text': (f"[后台功德榜登记更新事件；不是 QQ 用户发言或实际支付回执] QQ {row['qq']} 的累计资助登记"
                 f"从 {yuan(row['before_fen'])} 元增加到 {yuan(row['after_fen'])} 元，新增登记 "
                 f"{yuan(row['after_fen'] - row['before_fen'])} 元。"),
        'evidence_scope': 'operator_registered_funding_increase_not_user_speech_or_payment_receipt',
        'raw_payload_sha256': row['payload_sha256']}


def recover(surface, *, limit=20, stop_event=None):
    """Called by the existing scheduler; admission and dedupe share one commit."""
    if (not getattr(surface, 'runtime', None) or surface._activation_stopped.is_set()
            or stop_event is not None and stop_event.is_set()):
        return {'admitted': 0, 'scheduled': 0}
    with surface.store.write_admission(stop_event or surface._activation_stopped) as permitted:
        if not permitted:
            return {'admitted': 0, 'scheduled': 0}
        return _recover_admitted(surface, limit=limit, stop_event=stop_event)


def _recover_admitted(surface, *, limit, stop_event):
    store, ready, admitted = surface.store, [], 0
    with store._write_lock, store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        ensure_schema(db)
        # Pending admission cannot be starved by long-running/unknown deliveries.
        records = [*db.execute("SELECT * FROM qq_funding_update_outbox WHERE status='PENDING' "
                               'ORDER BY created_at LIMIT ?', (limit,)).fetchall(),
                   *db.execute("SELECT * FROM qq_funding_update_outbox WHERE status='ADMITTED' "
                               'ORDER BY updated_at LIMIT ?', (limit,)).fetchall()]
        for row in records:
            if not _enabled(db, row['owner_scope'], row['archive_id']):
                cancel(db, row['owner_scope'], row['archive_id'])
                continue
            if row['status'] == 'ADMITTED':
                operation = db.execute('SELECT status FROM operations WHERE handle_id=?', (row['handle_id'],)).fetchone()
                if operation and operation['status'] in {'completed', 'failed', 'canceled', 'unknown'}:
                    db.execute("UPDATE qq_funding_update_outbox SET status='SETTLED',updated_at=? "
                               'WHERE handle_id=?', (utc_now(), row['handle_id']))
                    # The immutable handle is the original receipt/attempt link;
                    # never manufacture a new retry for a terminal effect.
                    store._append_event(db, 'operation:' + row['handle_id'], 'qq.funding_update_settled',
                        row['operator_id'], {'handle_id': row['handle_id'], 'operation_status': operation['status'],
                            'archive_id': row['archive_id'], 'version': row['version']})
                    continue
                if operation and operation['status'] == 'accepted':
                    source = db.execute('SELECT * FROM qq_inbox WHERE handle_id=?', (row['handle_id'],)).fetchone()
                    if source and event_for(db, source):
                        ready.append(row['handle_id'])
                db.execute('UPDATE qq_funding_update_outbox SET updated_at=? WHERE handle_id=?',
                           (utc_now(), row['handle_id']))
                # Runtime and QQ delivery retain every admitted operation's
                # settlement/recovery ownership, including unknown effects.
                continue
            # An abandoned archived route must never gain a new destination by
            # inspecting a caller-supplied endpoint or private peer.
            route = _route(db, row)
            if route is None:
                continue
            endpoint, bot, group = route
            now, handle = utc_now(), new_id('operation')
            key = f"funding-update:{row['archive_id']}:{row['version']}"
            payload = {'post_type': 'internal_event', 'notice_type': 'archive_funding_update',
                'self_id': bot, 'group_id': group, 'user_id': row['qq'],
                'time': row['created_at'], 'message_id': key, 'message': [], 'raw_message': '',
                'sender': {'user_id': row['qq'], 'nickname': '后台功德榜登记（不是该用户发言）'}}
            payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            fingerprint = digest(payload_json)
            owner = f"{row['owner_scope']}/qq:{endpoint['endpoint_id']}:{bot}/group:{group}/archive:{row['archive_id']}"
            watermark = db.execute('SELECT COALESCE(MAX(watermark),0)+1 FROM qq_inbox WHERE endpoint_id=?',
                                   (endpoint['endpoint_id'],)).fetchone()[0]
            db.execute('INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)',
                (handle, owner, 'qq.inbound', 'accepted', f'/api/operations/{handle}', None, None, None, now, now))
            db.execute('INSERT INTO qq_inbox(endpoint_id,bot_identity,message_key,nonce,owner_scope,handle_id,'
                'status,payload_hash,watermark,received_at,payload_json,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (endpoint['endpoint_id'], bot, key, key, owner, handle, 'ACCEPTED', fingerprint,
                 watermark, now, payload_json, now))
            db.execute("UPDATE qq_funding_update_outbox SET status='ADMITTED',handle_id=?,endpoint_id=?,"
                'bot_identity=?,group_id=?,payload_sha256=?,updated_at=? WHERE owner_scope=? AND archive_id=? AND version=?',
                (handle, endpoint['endpoint_id'], bot, group, fingerprint, now,
                 row['owner_scope'], row['archive_id'], row['version']))
            store._append_public_event(db, handle, 'accepted',
                {'channel': 'qq', 'source_kind': 'operator_funding_update', 'watermark': watermark}, row['operator_id'])
            store._append_event(db, 'operation:' + handle, 'qq.funding_update_admitted', row['operator_id'],
                {'archive_id': row['archive_id'], 'version': row['version'], 'payload_sha256': fingerprint,
                 'source_kind': 'operator_registered_funding_increase', 'handle_id': handle})
            admitted += 1
            ready.append(handle)
    scheduled = 0
    for handle in ready:
        if surface._activation_stopped.is_set() or stop_event is not None and stop_event.is_set():
            break
        surface._schedule_qq_activation(handle)
        scheduled += 1
    return {'admitted': admitted, 'scheduled': scheduled}


def reply_proposal(handle):
    """Required accounting acknowledgement, with wording left to R2 and R3."""
    from .r2_handoff import SCHEMA
    return {'schema': SCHEMA, 'acts': [{'kind': 'acknowledge', 'target_source_ids': [handle],
        'behavior_refs': [], 'evidence_refs': [], 'response_extent': 'single_point',
        'communicative_intent': '感谢当前后台功德榜净增加登记中的资助者，不宣称实际付款或 API 已充值。',
        'participation_role': {'incoming_addressee': 'self', 'self_position': 'addressee', 'basis': 'context'}}],
        'evidence_refs': [], 'behavior_refs': []}


def required_decision(handle, current_text='', *, communication_message=False):
    return {'action': 'REPLY', 'reason': '后台已授权的一次新资助登记感谢，措辞由后续人设表达决定。',
        'quote_current_message': False, 'adopt_source_ids': [], 'handoff': reply_proposal(handle),
        **({'communication': {'kind': 'STANDALONE_REPLY'}} if communication_message else {}),
        'participation_check': {'exchange_without_self': 'self', 'exchange': 'self',
            'contribution': 'answer_invitation', 'anchor': current_text,
            'reason': '当前源是已认证的后台资金登记事件，不是借用群内别人的交谈。'}}
