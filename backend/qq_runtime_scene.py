"""Read the current input's native people/quote scene at each model boundary."""
import json

from .qq_identity_context import conversation_scene


def runtime_scene(tx, store, principal, handle_id, body, projection=None):
    envelope = body.get('envelope') or {}
    quotes = []
    for cached in body.get('_qq_native_quotes') or []:
        if not isinstance(cached, dict):
            continue
        if cached.get('_source_handle_id'):
            existing = tx.execute('SELECT payload_json,watermark,message_key FROM qq_inbox '
                'WHERE handle_id=? AND owner_scope=?',
                (cached['_source_handle_id'], principal.owner_scope)).fetchone()
            if existing is None or str(existing['message_key']) != str(cached.get('message_id')):
                continue
            if (cached.get('_source_watermark') is not None
                    and existing['watermark'] != cached['_source_watermark']):
                continue
            if str(json.loads(existing['payload_json'] or '{}').get('group_id') or '') != str(envelope.get('group') or ''):
                continue
        quotes.append(cached)
    sources = ([projection['root_input'], *projection['accepted_inputs']]
               if projection else [{'envelope': envelope}])
    for source in sources:
        native = source.get('envelope') or {}
        reference = native.get('reply_to')
        if not reference:
            continue
        row = tx.execute('SELECT handle_id,payload_json FROM qq_inbox WHERE endpoint_id=? '
            'AND bot_identity=? AND message_key=? AND owner_scope=?',
            (native.get('endpoint_id') or envelope.get('endpoint_id'),
             native.get('bot_identity') or envelope.get('bot_identity'),
             str(reference), principal.owner_scope)).fetchone()
        if row is None:
            continue
        payload = json.loads(row['payload_json'] or '{}')
        if str(payload.get('group_id') or '') != str(native.get('group') or envelope.get('group') or ''):
            continue
        sender = payload.get('sender') if isinstance(payload.get('sender'), dict) else {}
        quotes.append({'message_id': str(reference),
            'sender_qq': str(payload.get('user_id') or sender.get('user_id') or 'unknown'),
            'sender_name': sender.get('card') or sender.get('nickname'),
            'content': store.qq_history_text(payload), '_source_handle_id': row['handle_id'],
            'status': 'resolved', 'valid_for_action': payload.get('recalled') is not True})
    payload = {'group_id': envelope.get('group'), 'bot_identity': envelope.get('bot_identity'),
        'sender_qq': envelope.get('sender_qq') or envelope.get('sender'),
        'sender_name': envelope.get('sender_name'), 'message_id': envelope.get('message_id'),
        **({'native_event': envelope['native_event']} if envelope.get('native_event') else {}),
        **({'shared_cards': envelope['shared_cards']} if envelope.get('shared_cards') else {}),
        'message': body.get('corpus_query_text') if isinstance(body.get('corpus_query_text'), str)
                   else str(body.get('message') or ''),
        'current_message_addressing': {'addressed_to': envelope.get('addressed_to'),
                                       'reply_to': envelope.get('reply_to')}}
    if projection:
        payload['effective_task_inputs'] = projection
    return conversation_scene(payload, handle_id, native_quotes=quotes,
        archive_id=envelope.get('archive_id'), self_names=body.get('_qq_scene_self_names') or ())
