"""Fence a QQ review against newly visible replies to its original sources.

This is a read projection of the existing history owner, not a task policy or a
text deduplicator. A changed receipt returns the accepted input to preparation.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re

from src.application.context_assembler import SOURCE_KEY
from src.application.context_sources import source_from_message


def _object(value):
    try:
        value = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _identity(text, message_ids, target):
    return json.dumps([str(target.get('message_id') or ''), str(target.get('sender_qq') or ''),
        sorted(str(value) for value in message_ids), hashlib.sha256(text.encode('utf-8')).hexdigest()],
        ensure_ascii=False, separators=(',', ':'))


def freeze(render_messages, *, source_messages=None):
    """Bind the review's source scope and the history owner's receipt baseline.

    Attribution is a bounded view of native history. A receipt omitted by that
    projection was not delivered during review: comparing a small baseline to
    the full original history otherwise invents the same event every round.
    """
    payloads = [_object(item.get('content')) for item in render_messages
        if item.get('role') == 'user' and (item.get(SOURCE_KEY) or {}).get('kind') == 'prepared_result']
    if len(payloads) != 1:
        return None
    attribution = payloads[0].get('attribution_context') or {}
    # Both projections are in this exact call. Read the attribution owner's
    # complete history records rather than infer identity from reply wording.
    records = attribution.get('history') or []
    participant = str((attribution.get('current_speaker') or {}).get('qq') or '')
    if not participant:
        return None
    sources, receipts = set(), set()
    for record in records:
        if not isinstance(record, dict):
            continue
        if (record.get('kind') == 'participant_message'
                and str((record.get('speaker') or {}).get('qq') or '') == participant):
            sources.update(str(value) for value in record.get('message_ids') or [] if value is not None)
        if record.get('kind') != 'self_delivered_utterance':
            continue
        metadata = record.get('metadata') or {}
        target = metadata.get('in_response_to') or {}
        ids = record.get('message_ids') or []
        text = record.get('text')
        if (str(target.get('sender_qq') or '') != participant or not target.get('message_id')
                or not metadata.get('delivery_recorded_at') or not ids or not isinstance(text, str)):
            continue
        # A visible receipt also makes its target a visible original source,
        # even if the bounded history omitted that source's longer text.
        sources.add(str(target['message_id']))
        receipts.add(_identity(text, ids, target))
    snapshot = {'participant_id': participant, 'source_message_ids': sorted(sources),
                'receipt_identities': sorted(receipts)}
    if source_messages is not None:
        # Use the same native source validation as the later fence, restricted
        # to this review's actual source scope. No extra speech enters R3.
        receipts.update(_identity(row['text'], row['message_ids'], row['in_response_to'])
            for row in newly_visible(snapshot, source_messages))
        snapshot['receipt_identities'] = sorted(receipts)
    return snapshot


def newly_visible(snapshot, history_messages):
    """Read only bound native history and the original review's source scope."""
    if not snapshot or not snapshot.get('source_message_ids'):
        return []
    sources = set(snapshot['source_message_ids'])
    baseline = set(snapshot.get('receipt_identities') or [])
    result, seen = [], set()
    for index, message in enumerate(history_messages):
        source = source_from_message(message, index=index)
        if (source.kind != 'conversation_history' or source.source_type != 'untrusted_data'
                or source.compatibility is not None
                or not re.fullmatch(r'sha256:[0-9a-f]{64}', source.source_ref)):
            continue
        observation = _object(message.get('content')).get('qq_historical_observation') or {}
        receipt = observation.get('reply_record') or {}
        target = receipt.get('in_response_to') or {}
        text, ids = observation.get('text'), receipt.get('message_ids') or []
        if (observation.get('kind') != 'bot_utterance'
                or receipt.get('applies_to') != 'text_in_this_qq_historical_observation'
                or receipt.get('ordering_basis') != 'delivery_receipt_recorded'
                or not receipt.get('delivery_recorded_at') or not ids or not isinstance(text, str)
                or str(target.get('message_id') or '') not in sources
                or str(target.get('sender_qq') or '') != snapshot['participant_id']):
            continue
        identity = _identity(text, ids, target)
        if identity in baseline or identity in seen:
            continue
        seen.add(identity)
        result.append({'text': text, 'message_ids': deepcopy(ids),
            'delivery_recorded_at': receipt['delivery_recorded_at'],
            'in_response_to': deepcopy(target)})
    return result


def diagnostic(snapshot, history_messages):
    replies = newly_visible(snapshot, history_messages)
    if not replies:
        return None
    return {'code': 'RENDER_INPUT_SUPERSEDED',
        'reason': 'A confirmed group reply to an original visible source became available after '
            'this candidate was prepared or reviewed. Reassess the current accepted request '
            'against the actual delivered reply; keep independent new requirements and explicit '
            'requests to repeat. A receipt alone does not complete or merge the current request.',
        'newly_visible_replies': replies}


def receipt_frontier(store, principal, handle_id, snapshot):
    """Observe only original visible source rows through existing receipt indexes.

    The first observation never becomes the review baseline: callers still
    compare the refreshed history with freeze()'s actual model input. Reusing an
    unchanged frontier only avoids rebuilding that same history at later fences.
    """
    with store.connect() as db:
        db.execute('BEGIN')
        current = db.execute('SELECT i.endpoint_id,i.bot_identity,i.payload_json,o.conversation_id '
            'FROM qq_inbox i JOIN operations o ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope '
            'WHERE i.handle_id=? AND i.owner_scope=?', (handle_id, principal.owner_scope)).fetchone()
        if current is None:
            return None  # Legacy/native task adapters retain the full history check.
        group = str(_object(current['payload_json']).get('group_id') or '')
        rows = db.execute("SELECT q.handle_id FROM qq_inbox q JOIN operations o "
            "ON o.handle_id=q.handle_id AND o.owner_scope=q.owner_scope "
            "WHERE q.endpoint_id=? AND q.bot_identity=? AND q.owner_scope=? "
            "AND q.message_key IN (SELECT value FROM json_each(?)) "
            "AND CAST(json_extract(q.payload_json,'$.group_id') AS TEXT)=? "
            "AND CAST(json_extract(q.payload_json,'$.user_id') AS TEXT)=? AND o.conversation_id=?",
            (current['endpoint_id'], current['bot_identity'], principal.owner_scope,
             json.dumps(snapshot['source_message_ids']), group, snapshot['participant_id'],
             current['conversation_id'])).fetchall()
        handles = [row['handle_id'] for row in rows]
        if not handles:
            return None
        material = [tuple(row) for row in db.execute(
            "SELECT d.handle_id,d.status,d.updated_at,d.output_hash,d.provider_message_id "
            "FROM qq_runtime_deliveries d INDEXED BY qq_deliveries_source_lookup_v1 "
            "WHERE CAST(COALESCE(json_extract(d.plan_json,'$.source_handle_id'),d.handle_id) AS TEXT) "
            "IN (SELECT value FROM json_each(?)) AND d.owner_scope=? AND d.endpoint_id=? AND d.group_id=? "
            "AND d.status IN ('APPLIED','PARTIALLY_APPLIED') ORDER BY d.handle_id",
            (json.dumps(handles), principal.owner_scope, current['endpoint_id'], group))]
        columns = {row[1] for row in db.execute('PRAGMA table_info(qq_runtime_feedback)')}
        if {'owner_scope', 'updated_at'} <= columns:
            material.extend(tuple(row) for row in db.execute(
                "SELECT feedback_id,status,updated_at,message_hash,provider_message_id "
                "FROM qq_runtime_feedback WHERE handle_id IN (SELECT value FROM json_each(?)) "
                "AND owner_scope=? AND status IN ('APPLIED','PARTIALLY_APPLIED') ORDER BY feedback_id",
                (json.dumps(handles), principal.owner_scope)))
    return hashlib.sha256(json.dumps(material, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
