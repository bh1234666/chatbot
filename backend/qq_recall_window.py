"""The preparation owner decides whether the omitted archive matters this turn."""
GUIDANCE = (
    '当前可见历史不全。若回答依赖对方自己的情况、先前说过的条件或约定，而本轮看不到依据，'
    '在让对方重说或给通用建议前，用 memory.retrieve 核对原话。先从问题里挑一个原话可能出现的具体短词；'
    '概括性词语可能不在原话中。若对方请你从自己的旧话里挑一件事聊，却没给姓名或事件名，不要猜搜索词。可以用 memory.retrieve 按本次发言人的 sender_qq 不填 query 浏览原话；先看近期，若只是重复的日常记录，再翻页或用 order=oldest 看另一端。挑与本轮相关、有出处的一件事；较早的事按当时的情况讲，不说成刚发生。若命中只回答了其中一部分，可顺着命中的水位读同一作者相邻的原话，'
    '或换词查另一部分。按来源分别判断后来改变的条件和没有被改动的事实，不把别人的话当成本人的经历。'
    '当天的约定用本条消息的上海日期核对，已取消、已办或未到期不催。已给足的事实直接用，'
    '普通接话无需查询；仍无依据时才说明未知。'
)

def has_omissions(coverage):
    # Store reports the operation window separately from its byte-budget crop.
    # Neither measure says what is in the omitted portion.
    return (coverage.get('has_inbound_outside_auto_history') is True or any(
        type(n) is int and n > 0 for n in (coverage.get('omitted_older_operations'),
                                            coverage.get('omitted_message_units_for_budget'))))

def guidance(coverage,enabled_tools):
    if not has_omissions(coverage):
        return None
    if any(t.get('function',{}).get('name')=='memory.retrieve' for t in enabled_tools):
        return GUIDANCE
    return None

def lookup_scope(coverage, completed_tools, owner):
    """A constraint on absence claims, never proof of the contents of an archive."""
    from .qq_final_utterance import sha
    if not owner or not has_omissions(coverage):
        return None
    reads=[f for f in completed_tools if isinstance(f,dict) and f.get('owner_scope')==owner
           and (f.get('canonical_tool_id') or f.get('tool_id'))=='memory.retrieve']
    state='no_lookup_this_turn' if not reads else 'no_verified_read'
    verified=[]
    for f in reads:
        receipts=f.get('receipts')
        if (f.get('status')!='ok' or f.get('side_effect_state') not in ('RECEIPT_PRESENT','APPLIED')
                or not isinstance(receipts,list) or not receipts
                or sha(receipts)!=(f.get('receipt_manifest') or {}).get('receipt_sha256')):
            continue
        verified.extend(x for x in receipts if isinstance(x,dict) and x.get('kind')=='read_observation'
                        and x.get('outcome')=='success' and x.get('content_sha256'))
    if verified:
        scopes={x.get('observation_scope') for x in verified}
        if scopes=={'empty_archive_page'}:
            state='only_empty_archive_pages'
        elif scopes <= {'empty_archive_page','withdrawn_only_archive_read'}:
            state='empty_or_withdrawn_only'
        else:
            state='scoped_read_receipt'
    return {'automatic_history':'incomplete','memory_tool_this_turn':state}

SCOPE_RULE = ('本轮信息窗口没有覆盖全部历史。no_lookup_this_turn 表示本轮没调用记忆检索，no_verified_read 表示没有核实读取成功；'
    'only_empty_archive_pages 仅表示所查条件下的页为空；empty_or_withdrawn_only 表示只有空页或已撤回的原话，不能据此沿用旧事实。scoped_read_receipt 只证明读过特定范围，不证明相关或查全。'
    '只依据仍有效且可归属的原话说具体事实。若答复要依赖旧话，先自行核对能查到的范围；'
    '可以选择不聊或承认自己想不起来，但不能把未查、漏查或撤回说成对方没讲过或档案里没有。'
    '这些字段是内部核对用，不用向对方汇报检索过程。')


def preparation_scope(coverage, completed_tools, owner, enabled_tools, *, has_source_catalog):
    """An automatically supplied source is not a tool lookup or exhaustive history."""
    import json
    scope = lookup_scope(coverage, completed_tools, owner)
    if scope is None:
        return None
    cue = guidance(coverage, enabled_tools)
    offer_navigation = scope['memory_tool_this_turn'] in {'no_lookup_this_turn', 'no_verified_read'}
    policy = (cue + ' ' if cue and offer_navigation else '') + SCOPE_RULE
    if not cue:
        policy = ('当前窗口并非完整历史。只按已给的有效来源陈述；想不起来不能断言档案里没有。'
                  '本轮未提供记忆检索工具，不要求额外执行。')
    if has_source_catalog:
        policy = '本轮自动供给了部分原话，不等于主动检索，也不代表覆盖本轮所问。' + policy
    return {'role': 'system', 'content': policy + ' ' + json.dumps(scope, separators=(',', ':'))}
