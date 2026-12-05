"""Re-encode only the owned R2 observation snapshot, without querying new inputs."""
from copy import deepcopy
import hashlib
import json
from datetime import datetime, timezone

from .rotating_behavior_advisor import behavior_advisor_prompt


def _time(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    raise ValueError('snapshot timestamp missing')


def project(payload, *, owner_scope, handle_id, endpoint_id, group_id, archive_id,
            bot_identity, self_user, current_received_at=None):
    effective = payload.get('effective_task_inputs') or {}
    binding = effective.get('binding') or {}
    for key, expected in [('owner_scope', owner_scope), ('handle_id', handle_id),
                          ('endpoint_id', endpoint_id), ('group', group_id),
                          ('bot_identity', bot_identity)]:
        if str(binding.get(key) or '') != str(expected):
            raise ValueError('snapshot binding mismatch')
    sources = [effective.get('root_input') or {}, *(effective.get('accepted_inputs') or [])]
    focus = effective.get('focus_source_id')
    selected = [s for s in sources if s.get('source_handle_id') == focus]
    if len(selected) != 1 or not self_user:
        raise ValueError('owned focus or Persona binding missing')
    source = selected[0]
    envelope = source.get('envelope') or {}
    for key, expected in [('endpoint_id', endpoint_id), ('group', group_id),
                          ('archive_id', archive_id), ('bot_identity', bot_identity)]:
        if str(envelope.get(key) or '') != str(expected):
            raise ValueError('focus envelope mismatch')
    sender = str(envelope.get('sender_qq') or envelope.get('sender') or '')
    if not sender or sender == str(bot_identity):
        raise ValueError('invalid current human sender')
    message_id = str(source.get('message_id') or envelope.get('message_id') or '')
    watermark = source.get('watermark', envelope.get('watermark'))
    if not message_id or watermark is None:
        raise ValueError('current message identity missing')
    current = {'speaker_user': sender, 'speaker_name': envelope.get('sender_name') or '',
               'speaker_is_self': False, 'text': source.get('authored_text', source.get('message', '')),
               'message_id': message_id, 'watermark': watermark,
               'received_at': current_received_at or envelope.get('received_at') or '', 'sent_at': envelope.get('sent_at'),
               'addressed_to': envelope.get('addressed_to') or [], 'reply_to': envelope.get('reply_to'),
               'media_kinds': [kind for kind in source.get('message_kinds') or []
                               if kind in {'image', 'file', 'record', 'video'}],
               'message_type': 'unknown', 'sub_type': 'unknown'}
    timeline = []
    matched = 0
    for item in payload.get('conversation_timeline') or []:
        speaker = str(item.get('speaker_qq') or '')
        is_self = item.get('speaker') == 'bot'
        if not speaker or (is_self and speaker != str(bot_identity)):
            raise ValueError('timeline speaker mismatch')
        ids = item.get('message_ids') or []
        native_id = str(item.get('message_id') or (ids[0] if len(ids) == 1 else ''))
        is_current = (item.get('source_handle_id') == focus and not is_self)
        if is_current:
            if native_id != message_id or item.get('watermark') != watermark or speaker != sender:
                raise ValueError('current timeline identity mismatch')
            matched += 1
            current['received_at'] = item.get('received_at') or current['received_at']
            timeline.append(deepcopy(current))
            continue
        if 'text' not in item:
            raise ValueError('snapshot text unavailable')
        timeline.append({'speaker_user': self_user if is_self else speaker,
            'speaker_name': item.get('speaker_name') or '', 'speaker_is_self': is_self,
            'text': item['text'], 'message_id': native_id,
            'watermark': item.get('watermark'),
            'received_at': item.get('delivery_recorded_at') or item.get('received_at') or '',
            'sent_at': item.get('sent_at'), 'addressed_to': item.get('addressed_to') or [],
            'reply_to': item.get('reply_to'), 'media_kinds': item.get('media_kinds') or [],
            'message_type': 'unknown', 'sub_type': 'unknown'})
    if matched > 1:
        raise ValueError('duplicate current source')
    if not matched:
        stamp = _time(current['received_at'])
        current['received_at'] = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
        position = len(timeline)
        for i, item in enumerate(timeline):
            if _time(item['received_at']) > stamp:
                position = i
                break
        timeline.insert(position, deepcopy(current))
    return {'self_user': self_user, 'group_id': str(group_id), 'archive_id': archive_id,
            'watermark': watermark, 'timeline': timeline, 'current_message': current,
            'current_in_timeline': True}


def refresher(advisor, advice, **binding):
    """Capture archive-owned Persona identity independently of worker success."""
    self_user = ((advice or {}).get('persona_binding') or {}).get('self_user')
    pending = {}

    def refresh(payload, timeout_seconds, *, current_received_at=None):
        pending.clear()
        updated = deepcopy(payload)
        updated.pop('rotating_behavior_advisor', None)
        observation = {'status': 'unavailable', 'reason': 'snapshot_advice_unavailable'}
        value = {'schema': 'afv2.rotating-behavior-advice.v1', 'enabled': True,
                 'status': 'unavailable', 'reason': observation['reason'], 'hard_gate': False,
                 'persona_binding': {'self_user': self_user}}
        try:
            if advisor is None:
                observation['reason'] = 'worker_endpoint_unavailable'
            elif timeout_seconds <= 0:
                observation['reason'] = 'deadline_exhausted'
            else:
                request = project(updated, self_user=self_user, current_received_at=current_received_at, **binding)
                value = advisor.advise(**request, timeout_seconds=timeout_seconds)
                if not isinstance(value, dict):
                    raise TypeError('advisor response must be an object')
                value = {**value, 'persona_binding': {'self_user': self_user},
                    'observation_binding': {**binding,
                        'source_handle_id': (updated.get('effective_task_inputs') or {}).get('focus_source_id'),
                        'watermark': request['watermark'],
                        'snapshot_sha256': hashlib.sha256(json.dumps(request, ensure_ascii=False,
                            sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()}}
                prompt = behavior_advisor_prompt(value)
                if prompt is not None:
                    updated['rotating_behavior_advisor'] = prompt
                    observation = {'status': 'available', 'reason': 'same_observation_snapshot'}
                else:
                    observation = {'status': (str(value.get('status')) if value.get('status') != 'available' else 'unavailable') or 'unavailable',
                        'reason': str(value.get('reason') or 'worker_result_incomplete')[:240]}
        except Exception as exc:
            observation = {'status': 'unavailable', 'reason': type(exc).__name__}
            value = {'schema': 'afv2.rotating-behavior-advice.v1', 'enabled': True,
                     'status': 'unavailable', 'hard_gate': False,
                     'persona_binding': {'self_user': self_user}}
        if observation['status'] != 'available':
            value = {**value, 'status': observation['status'], 'reason': observation['reason']}
        pending['advice'] = deepcopy(value)
        return updated, observation

    def accept():
        # Called only after the original preparation owner accepts the revised
        # decision. Failed/deadline fallback keeps its original matching advice.
        if isinstance(advice, dict) and 'advice' in pending:
            advice.clear()
            advice.update(deepcopy(pending.pop('advice')))

    refresh.accept = accept
    return refresh
