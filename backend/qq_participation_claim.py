"""Coordinate automatic participation in one uninterrupted native repeat run.

The caller holds a SQLite write transaction when this check precedes a claim.
Only exact, unaddressed native observations with proven content qualify. This is not semantic
deduplication, a group cooldown, or a replacement for task/follow-up routing.
"""
import json
from .qq_timeline import has_intervening_delivery
from .qq_repeat import repeat_message_segments, repeat_content_key
from .qq_repeat_artifacts import repeat_image_artifacts


def source_key(payload, bot, image_artifacts=None):
    if not isinstance(payload, dict) or payload.get('recalled') is True:
        return None
    detail = payload.get('sender') or {}
    sender = str(payload.get('user_id') or (detail.get('user_id') if isinstance(detail, dict) else '') or '')
    if not sender or sender == str(bot):
        return None
    parts = payload.get('message')
    if not isinstance(parts, list):
        text = payload.get('raw_message') or payload.get('text') or parts
        if not isinstance(text, str) or '[CQ:' in text:
            return None
        parts = [{'type': 'text', 'data': {'text': text}}]
    # Eligibility is narrower than +1 materialization: addressed messages
    # carry distinct task ownership; images need owner-verified content hashes.
    if any(not isinstance(part, dict) or part.get('type') not in {'text', 'face', 'image'} for part in parts):
        return None
    parsed = repeat_message_segments({**payload, 'message': parts})
    if parsed is None:
        return None
    key = repeat_content_key(parsed, image_artifacts)
    if not key or not any(part[1] for part in key):
        return None
    if key[0][0] == 'text' and key[0][1].lstrip().startswith('/'):
        return None
    return tuple(key), sender


def participating_peer(connection, handle_id):
    source = connection.execute('SELECT * FROM qq_inbox WHERE handle_id=?', (handle_id,)).fetchone()
    if source is None:
        return None
    try:
        payload = json.loads(source['payload_json'])
        identity = source_key(payload, source['bot_identity'],
            repeat_image_artifacts(connection, source['owner_scope'], payload))
    except (TypeError, ValueError):
        return None
    if identity is None:
        return None
    group = str(payload.get('group_id') or '')
    if not group:
        return None
    key, sender = identity
    senders = {sender}
    low = high = source['watermark']
    scope = (source['endpoint_id'], source['bot_identity'], source['owner_scope'], group)
    for comparison, order in [('<', 'DESC'), ('>', 'ASC')]:
        cursor = source['watermark']
        adjacent_time = source['received_at']
        complete = False
        while not complete:
            rows = connection.execute(
                'SELECT watermark,payload_json,received_at FROM qq_inbox WHERE endpoint_id=? AND bot_identity=? '
                'AND owner_scope=? AND CAST(json_extract(payload_json,\'$.group_id\') AS TEXT)=? '
                f'AND watermark{comparison}? ORDER BY watermark {order} LIMIT 64', (*scope, cursor)).fetchall()
            if not rows:
                break
            for row in rows:
                try:
                    candidate_payload = json.loads(row['payload_json'])
                    candidate = source_key(candidate_payload, source['bot_identity'],
                        repeat_image_artifacts(connection, source['owner_scope'], candidate_payload))
                except (TypeError, ValueError):
                    candidate = None
                if candidate is None or candidate[0] != key:
                    complete = True
                    break
                earlier, later = ((row['received_at'], adjacent_time) if comparison == '<'
                                  else (adjacent_time, row['received_at']))
                if has_intervening_delivery(connection, source['endpoint_id'], group,
                        earlier, before=later, include_inflight=False):
                    complete = True
                    break
                senders.add(candidate[1])
                cursor = row['watermark']
                adjacent_time = row['received_at']
                low, high = min(low, cursor), max(high, cursor)
    if len(senders) < 2:
        return None
    peer = connection.execute(
        'SELECT d.handle_id,d.status FROM qq_runtime_deliveries d JOIN qq_inbox i ON i.handle_id=COALESCE(json_extract(d.plan_json,\'$.source_handle_id\'),d.handle_id) AND i.owner_scope=d.owner_scope '
        'WHERE i.endpoint_id=? AND i.bot_identity=? AND i.owner_scope=? '
        'AND CAST(json_extract(i.payload_json,\'$.group_id\') AS TEXT)=? '
        'AND i.watermark BETWEEN ? AND ? AND d.handle_id<>? '
        "AND d.status IN ('DISPATCHING','APPLIED','PARTIALLY_APPLIED','UNKNOWN') "
        "AND json_extract(d.plan_json,'$.patrol_action') IN ('REPLY','REPEAT_PLUS_ONE') "
        'ORDER BY d.updated_at,d.handle_id LIMIT 1', (*scope, low, high, handle_id)).fetchone()
    if peer is None and 'plan_json' in {r[1] for r in connection.execute('PRAGMA table_info(qq_runtime_feedback)')}:
        peer = connection.execute(
            'SELECT f.handle_id,f.status FROM qq_runtime_feedback f JOIN qq_inbox i ON i.handle_id=f.handle_id '
            'WHERE i.endpoint_id=? AND i.bot_identity=? AND i.owner_scope=? '
            "AND CAST(json_extract(i.payload_json,'$.group_id') AS TEXT)=? "
            'AND i.watermark BETWEEN ? AND ? AND f.handle_id<>? '
            "AND f.status IN ('DISPATCHING','APPLIED','PARTIALLY_APPLIED','UNKNOWN') "
            "AND json_extract(f.plan_json,'$.patrol_action')='REPLY' "
            'ORDER BY f.updated_at,f.feedback_id LIMIT 1',(*scope,low,high,handle_id)).fetchone()
    return ({'handle_id': peer['handle_id'], 'status': peer['status'],
             'first_watermark': low, 'last_watermark': high} if peer else None)
