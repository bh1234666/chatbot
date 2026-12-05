"""Pure optional addressing values; native handoff and delivery retain authority."""
import re


def parse(value):
    if (type(value) is not dict or set(value) != {
            'source_handle_id', 'reply_to_incoming', 'mention_targets'}
            or type(value['source_handle_id']) is not str or not value['source_handle_id']
            or len(value['source_handle_id']) > 240
            or type(value['reply_to_incoming']) is not bool
            or type(value['mention_targets']) is not list
            or len(value['mention_targets']) > 16
            or any(type(x) is not str or not x or len(x) > 240 for x in value['mention_targets'])
            or len(set(value['mention_targets'])) != len(value['mention_targets'])):
        return None
    return {**value, 'mention_targets': list(value['mention_targets'])}


def candidates(payload):
    sender = str(payload.get('user_id') or (payload.get('sender') or {}).get('user_id') or '')
    values = [sender] if sender else []
    # The native receiving account is also a legal mention target. This only
    # makes SELF available; the final model still chooses whether to @ anyone.
    self_id = str(payload.get('self_id') or '')
    if self_id and self_id != 'all' and self_id not in values:
        values.append(self_id)
    mentioned = []
    segments = payload.get('message')
    for segment in (segments if isinstance(segments, list) else []):
        if not isinstance(segment, dict) or segment.get('type') != 'at':
            continue
        data = segment.get('data') if isinstance(segment.get('data'), dict) else {}
        target = str(data.get('qq') or '')
        if target and target != 'all':
            if target not in values:
                values.append(target)
            if target not in mentioned:
                mentioned.append(target)
        if len(values) >= 16:
            break
    return values, mentioned


def relay_targets(message, output, mentioned):
    explicit = (mentioned if mentioned and re.search(
        r'(?:帮\S{0,4}(?:叫|喊|艾特|@)|(?:叫|喊|艾特|@)\S{0,4}(?:一下|过来)|让\S{0,8}(?:看|来|回))', message) else [])
    mentions = (explicit if len(explicit) == 1
        and re.search(r'(?:来(?:看|一下|看看|瞅)|看(?:一下|下|看)|回(?:一下|下)|说(?:一下|下)|过来|出来)', output)
        and not re.search(r'(?:不喊|不叫|别喊|别叫|算了|懒得)', output) else [])
    return explicit, mentions


def valid_for_source(choice, source_id, payload):
    choice = parse(choice)
    allowed, _ = candidates(payload)
    return bool(choice is not None and choice['source_handle_id'] == source_id
                and set(choice['mention_targets']) <= set(allowed)
                and (not choice['reply_to_incoming'] or payload.get('message_id') is not None))
