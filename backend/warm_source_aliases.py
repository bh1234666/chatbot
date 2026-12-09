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
        payload['self_commitment_check'] = {
            'previous': [{'key':q['turn_key'],'quote':q['quote']} for q in pending.get('open_self_quotes',[])],
            'reply_endings': [{'key':t['turn_key'],'text':t['virtual_person_reply'][-200:]}
                for t in payload.get('new_turns',[]) if t.get('virtual_person_reply') and
                t.get('self_output_status') in ('confirmed_delivery','visible_offline_transcript')],
            'scope':'按 key 查全文；先填写 commitment_decisions，再写其他字段，每条 reply_endings 必须有一个对应值。值是 null（没有尚待兑现的承诺）或逐字引用的字符串（SELF 承担的将来动作）。约好在指定日期再通知对方，即使尚早、约定在段末，也必须登记。区分 SELF 的动作和建议别人做事。取消或兑现后从 open_self_quotes 删除。'}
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
