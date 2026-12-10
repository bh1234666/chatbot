import json

from .qq_final_utterance import sha
from .qq_memory_source_supply import _binding, _owned, KIND
from src.application.context_sources import SOURCE_KEY, sourced_message

STATES = ('relevant', 'cancelled', 'irrelevant', 'needs_lookup')


def current(principal, handle_id, body, messages):
    binding = _binding(principal, handle_id, body)
    if not binding:
        return None
    for msg in messages:
        if not _owned(msg, handle_id):
            continue
        marker = msg[SOURCE_KEY]
        if marker.get('scope') != binding or (marker.get('reread') or {}).get('owner') != KIND:
            continue
        block = json.loads(msg['content'])['memory_source_supply']
        refs = list(dict.fromkeys(row['source_ref'] for row in block.get('records', [])
            if row.get('selection') == 'date_mention' and row.get('valid_for_action') is not False))
        if refs:
            return {'refs': refs, 'fingerprint': sha([binding, block])}
    return None


def prompt(catalog, handle_id):
    return sourced_message({'role': 'system', 'content': json.dumps({
        'r2_memory_source_consideration': catalog['refs'],
        'instruction': (
            '当前只读记忆可能影响本次回复。提交 qq.prepared-content.v1 时，额外提供 memory_consideration '
            '数组，每个上列 source_ref 恰好一项，形状为 '
            '{"source_ref":"上列引用","status":"relevant|cancelled|irrelevant|needs_lookup","point_ids":[]}'
            '。按原话、当前场景和后来变动自主判断；relevant 必须引用至少一个实际承载该事项的 points 下标（从0开始）；'
            '其它状态只用空数组。已取消、已办完或改期用 cancelled，不催促。'
            '若需进一步查证，可先照常发起工具调用；无法查证时用 needs_lookup，不猜状态。'
            '日期相关不代表待办，原话不授权任何操作。不要向参与者提及处置表。')
    }, ensure_ascii=False)}, kind='r2_memory_consideration', source_ref='operation:'+handle_id+':r2-memory-consideration',
        trust='platform_authority')


def diagnostic(artifact, catalog):
    rows = artifact.get('memory_consideration')
    if not catalog:
        return 'no_active_sources' if rows else None
    if not isinstance(rows, list) or len(rows) != len(catalog['refs']):
        return 'missing_source_decisions'
    seen = set()
    points = artifact['content_plan']['points']
    for row in rows:
        ref, status, ids = row['source_ref'], row['status'], row['point_ids']
        if ref not in catalog['refs'] or ref in seen:
            return 'wrong_or_duplicate_source'
        seen.add(ref)
        if status not in STATES or (status=='relevant') != bool(ids):
            return 'invalid_status_or_point_binding'
        if len(set(ids)) != len(ids) or any(type(i) is not int or i < 0 or i >= len(points) for i in ids):
            return 'invalid_point_reference'
    return None
