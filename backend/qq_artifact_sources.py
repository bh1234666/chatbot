"""Source-owned candidates for reusing an explicitly quoted QQ output.

This does not adopt an old task, select its artifacts, or grant capabilities.
Only the current durable user's quote and an applied bot delivery establish a
candidate source; the new preparation owner must still select exact outputs.
"""
import hashlib
import json
import re
from contextlib import nullcontext


def _object(value):
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _identity(value):
    return str(value) if type(value) in (str, int) and str(value) else None


def _route(payload, bot):
    if not isinstance(payload, dict) or payload.get('recalled') is True:
        return None
    if 'self_id' in payload and _identity(payload['self_id']) != bot:
        return None
    sender = payload.get('sender') or {}
    if not isinstance(sender, dict):
        return None
    if 'user_id' in payload and _identity(payload['user_id']) is None:
        return None
    author = _identity(payload.get('user_id')) or _identity(sender.get('user_id'))
    if (author is None or author == bot or 'user_id' in sender
            and _identity(sender['user_id']) != author):
        return None
    group = _identity(payload.get('group_id')) or ''
    kind = payload.get('message_type')
    if kind is not None and kind != ('group' if group else 'private'):
        return None
    return group, author


def _archive(scope, endpoint, bot, group, peer):
    prefix, separator, tail = scope.rpartition('/archive:')
    if not separator:
        return None
    archive = tail if group else tail.removesuffix('/participant:' + peer)
    expected = f'/qq:{endpoint}:{bot}/' + ('group:' + group if group else 'private:' + peer)
    if (not archive or '/' in archive or not prefix.endswith(expected)
            or not group and tail != archive + '/participant:' + peer):
        return None
    return archive


def _direct_quoted_output_sources(store, principal, handle_id, *, connection):
    """Return revalidatable output origins for this user's one actual quote.

``body`` deliberately grants nothing. Every identity and quote comes from the
original inbox and delivery owners, within one read snapshot. Ambiguous quotes
or conflicting applied receipts are unavailable rather than guessed.
"""
    if not connection.in_transaction:
        raise ValueError('Quoted output sources require the original owner transaction')
    with (nullcontext(connection) if connection is not None else store.connect()) as db:
        if connection is None:
            db.execute('BEGIN')
        current = db.execute('SELECT i.*,o.conversation_id FROM qq_inbox i JOIN operations o '
            'ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope '
            'WHERE i.handle_id=? AND i.owner_scope=?', (handle_id, principal.owner_scope)).fetchone()
        if current is None:
            return []
        bot = str(current['bot_identity'])
        payload = _object(current['payload_json'])
        route = _route(payload, bot)
        if route is None or not current['conversation_id']:
            return []
        group, peer = route
        archive = _archive(principal.owner_scope, current['endpoint_id'], bot, group, peer)
        if archive is None:
            return []
        parts = payload.get('message')
        if not isinstance(parts, list):
            return []
        quotes = []
        for part in parts:
            if isinstance(part, dict) and part.get('type') == 'reply':
                data = part.get('data')
                value = _identity(data.get('id')) if isinstance(data, dict) else None
                if value is None:
                    return []
                quotes.append(value)
        if len(quotes) != 1:
            return []
        quoted_id = quotes[0]
        deliveries = db.execute('SELECT d.* FROM qq_runtime_deliveries d WHERE d.owner_scope=? '
            "AND d.endpoint_id=? AND d.status='APPLIED' AND COALESCE(d.group_id,'')=? AND d.archive_id=? "
            "AND EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(d.provider_message_id) "
            "THEN CASE WHEN json_type(d.provider_message_id)='array' THEN d.provider_message_id "
            "ELSE '[]' END ELSE '[]' END) receipt WHERE receipt.type IN ('text','integer') "
            'AND CAST(receipt.value AS TEXT)=?)',
            (principal.owner_scope, current['endpoint_id'], group, archive, quoted_id)).fetchall()
        matches = []
        for delivery in deliveries:
            plan = _object(delivery['plan_json'])
            if plan is None or re.fullmatch(r'[a-f0-9]{64}', delivery['output_hash'] or '') is None:
                continue
            source_handle = plan.get('source_handle_id', delivery['handle_id'])
            if not isinstance(source_handle, str) or not source_handle:
                continue
            original = db.execute('SELECT i.*,o.conversation_id FROM qq_inbox i JOIN operations o '
                'ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope '
                'WHERE i.handle_id=? AND i.owner_scope=?', (source_handle, principal.owner_scope)).fetchone()
            operation = db.execute('SELECT conversation_id FROM operations WHERE handle_id=? AND owner_scope=?',
                (delivery['handle_id'], principal.owner_scope)).fetchone()
            if (original is None or operation is None or original['endpoint_id'] != current['endpoint_id']
                    or str(original['bot_identity']) != bot
                    or original['conversation_id'] != current['conversation_id']
                    or operation['conversation_id'] != current['conversation_id']):
                continue
            original_route = _route(_object(original['payload_json']), bot)
            if (original_route is None or original_route[0] != group
                    or not group and (original_route[1] != peer or str(delivery['user_id'] or '') != peer)):
                continue
            matches.append({'source_handle_id': delivery['handle_id'],
                'delivery_source_handle_id': source_handle, 'reply_source_handle_id': handle_id,
                'provider_message_id': quoted_id, 'output_hash': delivery['output_hash'],
                'delivery_id': plan.get('delivery_id'), 'owner_scope': principal.owner_scope,
                'endpoint_id': current['endpoint_id'], 'bot_identity': bot,
                'group_id': group, 'user_id': None if group else peer, 'archive_id': archive,
                'conversation_id': current['conversation_id'],
                'reply_source_sha256': hashlib.sha256(current['payload_json'].encode()).hexdigest(),
                'delivery_source_sha256': hashlib.sha256(original['payload_json'].encode()).hexdigest()})
        return matches if len(matches) == 1 else None if matches else []


def quoted_output_sources(store, principal, handle_id, body=None, *, connection=None):
    """Follow at most sixteen real applied reply edges in one owner snapshot.

    Every hop reuses the complete direct-quote identity checks. A failed lookup
    never authorizes guessing an older source by topic or recency. Cycles,
    ambiguous receipts and chains beyond the bound are rejected in full.
    ``body`` never supplies a quote or grants source authority.
    """
    if connection is not None and not connection.in_transaction:
        raise ValueError('Quoted output sources require the original owner transaction')
    with (nullcontext(connection) if connection is not None else store.connect()) as db:
        if connection is None:
            db.execute('BEGIN')
        result, visited_inputs, visited_outputs = [], {handle_id}, set()
        current = handle_id
        for _ in range(17):
            direct = _direct_quoted_output_sources(store, principal, current, connection=db)
            if direct is None:
                return []
            if not direct:
                return result
            source = direct[0]
            next_input = source['delivery_source_handle_id']
            output = source['source_handle_id']
            if (len(result) == 16 or next_input in visited_inputs or output in visited_outputs
                    or output == handle_id):
                return []
            result.append({**source, 'root_reply_source_handle_id': handle_id})
            visited_inputs.add(next_input)
            visited_outputs.add(output)
            current = next_input
        return []
