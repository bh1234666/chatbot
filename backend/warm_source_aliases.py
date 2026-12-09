"""Short provider-only source handles; canonical attribution stays in storage.

Only protocol fields are projected. Chat text and descriptions are never
searched/replaced. Invalid or colliding catalogs retain the original protocol.
"""
from copy import deepcopy
import hashlib
import json


def _alias(key):
    return 's:' + hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]


def project(messages):
    if len(messages) != 2 or messages[1].get('role') != 'user':
        return messages, {}
    try:
        payload = json.loads(messages[1]['content'])
    except (KeyError, TypeError, ValueError):
        return messages, {}
    if not isinstance(payload, dict) or not isinstance(payload.get('source_catalog'), dict):
        return messages, {}
    catalog = payload['source_catalog']
    aliases = {key: _alias(key) for key in catalog}
    # Never merge two sources or make a canonical key ambiguous with an alias.
    if len(set(aliases.values())) != len(aliases) or set(aliases.values()) & set(catalog):
        return messages, {}
    def keys(value):
        return [aliases.get(key, key) if isinstance(key, str) else key for key in value] if isinstance(value, list) else value
    payload['source_catalog'] = {aliases[key]: value for key, value in catalog.items()}
    previous = payload.get('previous_warm_context')
    if isinstance(previous, dict) and 'source_turn_keys' in previous:
        previous['source_turn_keys'] = keys(previous['source_turn_keys'])
        for q in previous.get('open_self_quotes', []):
            q['turn_key']=aliases.get(q['turn_key'],q['turn_key'])
    for turn in payload.get('new_turns') or []:
        if not isinstance(turn, dict):
            continue
        if isinstance(turn.get('turn_key'), str):
            turn['turn_key'] = aliases.get(turn['turn_key'], turn['turn_key'])
        targets = turn.get('reply_targets')
        if isinstance(targets, dict) and 'source_turn_keys' in targets:
            targets['source_turn_keys'] = keys(targets['source_turn_keys'])
    if payload.get('scope'):
        pending = payload.get('previous_warm_context') or {}
        prior_items = pending.get('open_self_quotes', [])
        if prior_items:
            payload['pending_resolution_check'] = {
                'prior': [{'open_key':q['turn_key'],'open_quote':q['quote']} for q in prior_items],
                'subsequent_dialogue': [{'later_key':t['turn_key'],
                    'member_ending':(t.get('original_incoming') or '')[-180:],
                    **({'verified_self_quote':t['native_quote']['verified_self_quote']} if (t.get('native_quote') or {}).get('verified_self_quote') else {}),
                    'self_ending':(t.get('virtual_person_reply') or '')[-180:]}
                    for t in payload.get('new_turns',[]) if t.get('turn_key')],
                'scope':'先逐项复核旧约定，再检查新约定。提醒用户办事与那件事本身是两件事：用户确认已收到提醒就已兑现，不必等事情办完。'
                    '若用户取消或确认收到同一件事的提醒，在 resolved_self_quotes 中原样复制对应的 open_key 和 open_quote，'
                    '并复制 later_key 和 later_quote（确认或取消的原话）。未提及、他人的回应或另一件事不算。若后续消息带 verified_self_quote，说明它直接引用了唯一待办的原回复。对这条回复明确取消时可以用成员的简短原话作为 later_quote、subject_span 留空。仅仅引用而没有取消或确认的意思时保持待办。其他情况按事项词核对。 每项另给 subject_span：两段原话都出现的同一事项名称或辨识短语。later_quote 必须同时包含该对象和取消或兑现的原话。无法指明同一事项就暂留；“不用”“好的”“明天”等态度时间词不是对象。'}
        payload['self_commitment_check'] = {
            'previous': [{'key':q['turn_key'],'quote':q['quote']} for q in pending.get('open_self_quotes',[])],
            'reply_endings': [{'key':t['turn_key'],'text':t['virtual_person_reply'][-200:]}
                for t in payload.get('new_turns',[]) if t.get('virtual_person_reply') and
                t.get('self_output_status') in ('confirmed_delivery','visible_offline_transcript')],
            'scope':'按 key 查全文；先填写 commitment_decisions，再写其他字段，每条 reply_endings 必须有一个对应值。先读整句判断将来谁还要做什么。只有说话者本人承接了一个尚未兑现的具体动作，值才是 {"actor":"SELF","kind":"undertaking","quote":"含触发条件的承诺原句"}；其余填 null。自己对别人说的建议，即使有明天、到时候等词，行动者仍是别人。混合句只摘自己的约定及必要条件，不摘给对方的建议；已经在说的提醒不是将来还会再提醒的承诺。约好在指定日期再通知对方，即使尚早、约定在段末，也必须登记。区分 SELF 的动作和建议别人做事。取消或兑现后从 open_self_quotes 删除。'}
    result = deepcopy(messages)
    result[1]['content'] = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return result, {alias: key for key, alias in aliases.items()}


def restore(response, aliases):
    if not aliases:
        return response
    try:
        payload = json.loads(response.get('content'))
    except (TypeError, ValueError):
        return response
    warm = payload.get('warm_context') if isinstance(payload, dict) else None
    if not isinstance(warm, dict) or not isinstance(warm.get('source_turn_keys'), list):
        return response
    # Unknown handles remain unknown and fail the existing canonical validator.
    warm['source_turn_keys'] = [aliases.get(key, key) if isinstance(key, str) else key
                                for key in warm['source_turn_keys']]
    if isinstance(warm.get('open_self_quotes'),list):
        for q in warm['open_self_quotes']:
            if isinstance(q,dict) and isinstance(q.get('turn_key'),str):
                q['turn_key']=aliases.get(q['turn_key'],q['turn_key'])
    result = dict(response)
    result['content'] = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return result
