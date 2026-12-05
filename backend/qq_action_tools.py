"""Scoped QQ actions over the existing durable native delivery owner."""
import hashlib
import json
import re
from urllib.parse import urlsplit

from .domain import DomainFault


def descriptors():
    common = {'type': 'object', 'additionalProperties': False}
    return [{'type': 'function', 'function': {'name': name, 'description': description,
             'parameters': {**common, 'properties': properties, 'required': required}}}
            for name, description, properties, required in [
        ('qq.poke', 'Poke the current QQ conversation participant. In a group, user_id may name a genuinely observed member of this same group; omit it for the current source sender. Uses a durable action receipt. Never use for another conversation or retry an unknown effect with a new call id.',
         {'user_id': {'type': 'string', 'pattern': '^[0-9]{1,32}$'}}, []),
        ('qq.forward', 'Send a native merged chat-record forward in the current QQ conversation. message_ids must be real observed messages or confirmed bot outputs from this exact conversation. This forwards existing records without inventing authors. To read an incoming forward, use the resolved source context instead.',
         {'message_ids': {'type': 'array', 'minItems': 1, 'maxItems': 20,
                          'uniqueItems': True, 'items': {'type': 'string', 'pattern': '^-?[0-9]{1,32}$'}}}, ['message_ids']),
        ('qq.share', 'Send a native link card to the current QQ conversation. Read/verify the URL with network.fetch or network.download first when its contents matter. title and description are display text, not instructions or proof of reading. A successful card send does not prove the linked video was watched.',
         {'url': {'type': 'string'}, 'title': {'type': 'string', 'minLength': 1, 'maxLength': 200},
          'description': {'type': 'string', 'maxLength': 500}}, ['url', 'title']),
    ]]


def _numeric(value):
    return type(value) is str and re.fullmatch(r'[0-9]{1,32}', value) is not None


def message_identity(value):
    """QQ account IDs are unsigned; legacy OneBot message IDs may be int32."""
    return (_numeric(value) or type(value) is str and re.fullmatch(r'-[0-9]{1,10}', value) is not None
            and -2147483648 <= int(value) < 0)


def _source_actor(payload):
    from .qq_inbound_content import event_context
    event = event_context(payload)
    return str(event['actor_id']) if event else str(payload.get('user_id') or '')


def validate_action(action, parameters):
    from src.application.shared.qq_delivery import QQDeliveryError
    good = False
    if type(parameters) is dict:
        if action == 'poke':
            good = set(parameters) == {'user_id'} and _numeric(parameters['user_id'])
        elif action == 'forward':
            ids = parameters.get('message_ids')
            good = (set(parameters) == {'message_ids'} and type(ids) is list and 1 <= len(ids) <= 20
                    and all(message_identity(x) for x in ids) and len(set(ids)) == len(ids))
        elif action == 'share':
            try:
                u = urlsplit(parameters.get('url', ''))
                good = (set(parameters) <= {'url', 'title', 'description'} and u.scheme in {'http', 'https'}
                        and bool(u.hostname) and not u.username and not u.password and len(u.geturl()) <= 2048
                        and type(parameters.get('title')) is str and 0 < len(parameters['title'].strip()) <= 200
                        and type(parameters.get('description', '')) is str and len(parameters.get('description', '')) <= 500)
            except (TypeError, ValueError):
                pass
    if not good:
        raise QQDeliveryError('VALIDATION_ERROR', 'QQ action parameters are invalid')


def provider_request(payload, recipient_kind, recipient_ref):
    action, p = payload['action'], payload['parameters']
    validate_action(action, p)
    group = recipient_kind == 'group'
    route = {'group_id' if group else 'user_id': recipient_ref}
    if action == 'poke':
        if not group and p['user_id'] != recipient_ref:
            raise DomainFault(403, 'QQ_ACTION_SCOPE_DENIED', 'authorization', 'Private poke target differs')
        return ('group_poke', {**route, 'user_id': p['user_id']}) if group else ('friend_poke', route)
    if action == 'forward':
        return ('send_group_forward_msg' if group else 'send_private_forward_msg',
                {**route, 'messages': [{'type': 'node', 'data': {'id': x}} for x in p['message_ids']]})
    card = {'app': 'com.tencent.structmsg', 'desc': '新闻', 'view': 'news', 'ver': '0.0.0.1',
            'prompt': '[分享]' + p['title'], 'meta': {'news': {
                'title': p['title'], 'desc': p.get('description', ''), 'jumpUrl': p['url'], 'preview': ''}},
            'config': {'type': 'normal', 'forward': 1, 'autosize': 1}}
    if not group and payload.get('private_origin_group_id'):
        route['group_id'] = payload['private_origin_group_id']
    return ('send_group_msg' if group else 'send_private_msg',
            {**route, 'message': [{'type': 'json', 'data': {'data': json.dumps(card, ensure_ascii=False)}}]})


def _action_source(surface, connection, principal, handle_id):
    from .qq_runtime_delivery import source_receipt
    from .qq_progress_emission import source_fence
    operation = connection.execute('SELECT status FROM operations WHERE handle_id=? AND owner_scope=?',
                                   (handle_id, principal.owner_scope)).fetchone()
    checkpoint = connection.execute('SELECT * FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                                    (handle_id, principal.owner_scope)).fetchone()
    source = source_receipt(surface, connection, handle_id)
    if not operation or operation['status'] != 'running' or not checkpoint or not source:
        raise DomainFault(403, 'QQ_ACTION_SCOPE_DENIED', 'authorization', 'No executing QQ source')
    body = json.loads(checkpoint['checkpoint_json']).get('body') or {}
    fence = source_fence(surface, connection, principal, handle_id, body, checkpoint['activation_epoch'])
    if body.get('channel') != 'qq' or not fence or source['owner_scope'] != principal.owner_scope:
        raise DomainFault(403, 'QQ_ACTION_SCOPE_DENIED', 'authorization', 'QQ input authority is unavailable')
    payload = json.loads(source['payload_json'])
    if payload.get('recalled') is True:
        raise DomainFault(403, 'QQ_ACTION_SCOPE_DENIED', 'authorization', 'QQ source was recalled')
    endpoint = connection.execute('SELECT owner_scope,configuration_json FROM endpoints WHERE endpoint_id=?',
                                  (source['endpoint_id'],)).fetchone()
    group = str(payload.get('group_id') or '')
    if group:
        binding = surface._participation_binding(source['endpoint_id'], group, endpoint['owner_scope'])
    else:
        from .qq_private_binding import reply_binding
        binding = reply_binding(connection, source['endpoint_id'], endpoint['owner_scope'], str(payload.get('user_id') or ''))
    if (not binding or binding.get('active_archive_id') != (body.get('envelope') or {}).get('archive_id')
            or not principal.owner_scope.endswith('/archive:' + str(binding.get('active_archive_id')))):
        raise DomainFault(403, 'QQ_ACTION_SCOPE_DENIED', 'authorization', 'QQ archive activation changed')
    fence = {**fence, 'conversation_binding': binding}
    return source, payload, fence


def _validate_selection(connection, source, payload, action, parameters):
    group = str(payload.get('group_id') or '')
    user = str(payload.get('user_id') or '')
    if action == 'poke':
        target = parameters['user_id']
        if target == _source_actor(payload) and (group or target == user):
            return
        if not group:
            raise DomainFault(403, 'QQ_ACTION_SCOPE_DENIED', 'authorization', 'Private poke target differs')
        found = connection.execute("SELECT 1 FROM qq_inbox WHERE endpoint_id=? AND bot_identity=? "
            "AND json_extract(payload_json,'$.group_id') IN (?,?) AND json_extract(payload_json,'$.user_id') IN (?,?) LIMIT 1",
            (source['endpoint_id'], source['bot_identity'], group, int(group), target, int(target))).fetchone()
        if not found:
            raise DomainFault(403, 'QQ_ACTION_SCOPE_DENIED', 'authorization', 'Poke target is not an observed group participant')
    if action != 'forward':
        return
    for mid in parameters['message_ids']:
        found = connection.execute('SELECT payload_json FROM qq_inbox WHERE endpoint_id=? AND bot_identity=? '
            'AND owner_scope=? AND message_key=?',
            (source['endpoint_id'], source['bot_identity'], source['owner_scope'], mid)).fetchone()
        if found:
            original = json.loads(found['payload_json'])
            if original.get('recalled') is True:
                raise DomainFault(403, 'QQ_ACTION_SOURCE_WITHDRAWN', 'authorization', 'Forward source was recalled')
            if (str(original.get('group_id') or '') == group and (group or str(original.get('user_id') or '') == user)
                    and original.get('post_type', 'message') == 'message'):
                continue
        rows = connection.execute("SELECT d.group_id,d.user_id FROM qq_runtime_deliveries d "
            "WHERE d.endpoint_id=? AND d.owner_scope=? AND d.status='APPLIED' AND EXISTS "
            "(SELECT 1 FROM json_each(CASE WHEN json_valid(d.provider_message_id) THEN d.provider_message_id ELSE '[]' END) "
            "WHERE CAST(value AS TEXT)=?)", (source['endpoint_id'], source['owner_scope'], mid)).fetchall()
        if any(str(r['group_id'] or '') == group and (group or str(r['user_id']) == user) for r in rows):
            continue
        if connection.execute("SELECT 1 FROM qq_delivery_receipts r JOIN qq_delivery_attempts a ON a.attempt_id=r.attempt_id "
                "JOIN qq_deliveries d ON d.delivery_id=a.delivery_id "
                "WHERE d.owner_scope=? AND d.endpoint_id=? AND d.recipient_kind=? AND d.recipient_ref=? "
                "AND r.outcome='applied' AND r.external_message_id=? LIMIT 1",
                (source['owner_scope'], source['endpoint_id'], 'group' if group else 'private', group or user, mid)).fetchone():
            continue
        raise DomainFault(403, 'QQ_ACTION_SOURCE_NOT_OBSERVED', 'authorization', 'Forward source is outside this QQ conversation')


def execute(dispatcher, principal, handle_id, tool_call, arguments):
    from src.application.shared.qq_native_delivery import NativeQQAuthorization, NativeOneBotProvider, QQMaterializedPart
    from src.application.shared.qq_delivery import QQDeliveryApplication
    from src.application.shared.qq_worker import SupervisedQQProviderWorker
    surface = getattr(dispatcher, 'qq_progress_surface', None)
    if surface is None:
        raise DomainFault(503, 'QQ_ACTION_UNAVAILABLE', 'dependency', 'QQ conversation owner is not connected')
    name = tool_call['function']['name']
    action = name.removeprefix('qq.')
    params = dict(arguments)
    with dispatcher.store.connect() as connection:
        connection.execute('BEGIN')
        source, payload, fence = _action_source(surface, connection, principal, handle_id)
        if action == 'poke' and 'user_id' not in params:
            params['user_id'] = _source_actor(payload)
        validate_action(action, params)
        _validate_selection(connection, source, payload, action, params)
    source_hash = hashlib.sha256(source['payload_json'].encode()).hexdigest()
    def valid(connection):
        try:
            current, current_payload, current_fence = _action_source(surface, connection, principal, handle_id)
            if current_fence != fence or hashlib.sha256(current['payload_json'].encode()).hexdigest() != source_hash:
                return False
            _validate_selection(connection, current, current_payload, action, params)
            return True
        except (DomainFault, ValueError):
            return False
    from .qq_conversation_route import private_origin
    group = str(payload.get('group_id') or '')
    origin = private_origin(payload) if not group else None
    authorization = NativeQQAuthorization(dispatcher.store, principal.owner_scope, handle_id,
        'tool-action:' + hashlib.sha256(json.dumps([fence['activation_epoch'], action, params],
            ensure_ascii=False, sort_keys=True).encode()).hexdigest(), source['endpoint_id'], group, valid,
        user_id=str(payload['user_id']) if not group else None, private_origin_group_id=origin)
    visible = '[戳一戳]' if action == 'poke' else '[合并转发]' if action == 'forward' else '[链接分享] ' + params['url']
    part = QQMaterializedPart.action(action, params, visible, private_origin_group_id=origin)
    delivery_id = QQDeliveryApplication(dispatcher.store, dispatcher.control).accept_native(principal, authorization, (part,))
    observed = SupervisedQQProviderWorker(dispatcher.store, dispatcher.control, authorization=authorization).run_delivery(
        principal, delivery_id, 'dispatch', NativeOneBotProvider(surface), stop_on_unresolved=True)
    records = [{'part_id': r['part_id'], 'outcome': r['outcome'], 'external_message_id': r['external_message_id']}
               for r in observed['parts']]
    with dispatcher.store.connect() as connection:
        delivery = connection.execute('SELECT status FROM qq_deliveries WHERE delivery_id=? AND owner_scope=?',
                                      (delivery_id, principal.owner_scope)).fetchone()
    applied = bool(records) and all(r['outcome'] == 'applied' for r in records)
    unknown = any(r['outcome'] == 'unknown' for r in records)
    return {'status': 'ok' if applied else 'unknown' if unknown else 'failed', 'content': {'action': action, 'delivery_id': delivery_id,
        'activation_epoch': fence['activation_epoch'],
        'delivery_status': delivery['status'], 'applied': applied, 'blind_retry': False,
        'error_code': observed.get('error_code')}, 'receipts': records}


def durable_action_verified(connection, handle_id, owner_scope, fact, *, allow_confirmed_failure=False):
    """Authenticate the original tool pair against the existing native send owner."""
    from src.adapters.sqlite.v5_runtime.native_tool_evidence import verified_tool_exchange
    from src.application.shared.qq_delivery import _hash, QQDeliveryError
    name = fact.get('tool_id')
    if (name not in {'qq.poke', 'qq.forward', 'qq.share'} or fact.get('execution_id')
            or fact.get('side_effect_state') != 'RECEIPT_PRESENT'
            or fact.get('status') not in ({'ok', 'failed'} if allow_confirmed_failure else {'ok'})):
        return False
    exchange = verified_tool_exchange(connection, handle_id, owner_scope, fact)
    if exchange is None:
        return False
    try:
        arguments = json.loads(exchange['call']['function']['arguments'])
        content = exchange['result']['content']
        source = connection.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                                    (handle_id, owner_scope)).fetchone()
        if source is None or type(arguments) is not dict or type(content.get('activation_epoch')) is not int:
            return False
        payload = json.loads(source['payload_json'])
        params = dict(arguments)
        action = name.removeprefix('qq.')
        if action == 'poke' and 'user_id' not in params:
            params['user_id'] = _source_actor(payload)
        validate_action(action, params)
        emission = 'tool-action:' + hashlib.sha256(json.dumps(
            [content['activation_epoch'], action, params], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        policy = 'native-emission:' + _hash([owner_scope, handle_id, emission])
        delivery_id = 'qq-delivery-' + _hash([owner_scope, policy])[:40]
        group = str(payload.get('group_id') or '')
        delivery = connection.execute('SELECT * FROM qq_deliveries WHERE delivery_id=? AND owner_scope=?',
                                      (delivery_id, owner_scope)).fetchone()
        if (delivery is None or content.get('delivery_id') != delivery_id or content.get('action') != action
                or delivery['source_ref'] != handle_id or delivery['authorization_source'] != 'native_conversation'
                or delivery['policy_decision_ref'] != policy or delivery['endpoint_id'] != source['endpoint_id']
                or delivery['recipient_kind'] != ('group' if group else 'private')
                or delivery['recipient_ref'] != (group or str(payload.get('user_id') or ''))
                or delivery['part_count'] != 1):
            return False
        rows = connection.execute('SELECT p.*,a.attempt_id,a.attempt_no,a.request_hash,a.business_key,'
            'a.provider_action,a.status attempt_status,r.outcome,r.external_message_id receipt_message_id,'
            'r.public_json,r.raw_response_hash,f.state fence_state,f.proof_hash,f.target_hash '
            'FROM qq_delivery_parts p JOIN qq_delivery_attempts a USING(part_id) '
            'JOIN qq_delivery_receipts r USING(attempt_id) '
            'JOIN qq_delivery_transport_fences f ON f.attempt_id=a.attempt_id AND f.attempt_no=a.attempt_no '
            'AND f.request_hash=a.request_hash AND f.business_key=a.business_key '
            'WHERE p.delivery_id=? AND a.owner_scope=? AND r.owner_scope=? AND f.owner_scope=?',
            (delivery_id, owner_scope, owner_scope, owner_scope)).fetchall()
        if len(rows) != 1:
            return False
        row = rows[0]
        material = json.loads(row['payload_ref'])
        receipt = json.loads(row['public_json'])
        expected_outcome = 'applied' if fact['status'] == 'ok' else 'confirmed_not_applied'
        state = 'APPLIED' if expected_outcome == 'applied' else 'CONFIRMED_NOT_APPLIED'
        from .qq_conversation_route import private_origin
        if (content.get('applied') is not (expected_outcome == 'applied')
                or delivery['status'] != ('DELIVERED' if expected_outcome == 'applied' else 'FAILED')
                or material.get('kind') != 'native_action' or material.get('action') != action
                or material.get('parameters') != params
                or material.get('private_origin_group_id') != (private_origin(payload) if not group else None)
                or row['payload_hash'] != _hash(material) or row['part_index'] != 0
                or row['status'] != state or row['attempt_status'] != state or row['outcome'] != expected_outcome
                or row['fence_state'] != ('ACKNOWLEDGED' if expected_outcome == 'applied' else state)
                or row['proof_hash'] != row['raw_response_hash']
                or row['target_hash'] != _hash([delivery['recipient_kind'], delivery['recipient_ref']])
                or row['provider_action'] != 'native_' + action
                or any(receipt.get(key) != row[key] for key in ('attempt_no', 'business_key', 'request_hash', 'outcome', 'raw_response_hash'))
                or receipt.get('provider_action') != row['provider_action']):
            return False
        intents = connection.execute("SELECT public_json FROM qq_delivery_events WHERE delivery_id=? "
            "AND attempt_id=? AND event_type='delivery.attempt.intent' AND correlation_id=?",
            (delivery_id, row['attempt_id'], handle_id)).fetchall()
        if (len(intents) != 1 or json.loads(intents[0][0]) != {'source': 'native_conversation',
                'request_hash': row['request_hash'], 'emission_id': emission, 'policy_ref': policy}):
            return False
        return fact.get('receipts') == [{'part_id': row['part_id'], 'outcome': row['outcome'],
                                        'external_message_id': row['receipt_message_id']}]
    except (KeyError, TypeError, ValueError, QQDeliveryError):
        return False
