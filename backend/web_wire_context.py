"""Trim only the Web provider view; authorization and stored results are unchanged."""
import json
import re
from src.application.context_sources import sourced_message


def project(messages, tools, callable_ids, operation, *, calls_disabled=False):
    if not operation:
        return messages
    ref = 'operation:' + operation
    requests = [m.get('content') for m in messages if
                (m.get('_context_source') or {}).get('source_ref') == ref+':accepted-request']
    text = requests[0] if len(requests)==1 and isinstance(requests[0],str) else ''
    pet_event = text.startswith('【桌宠宿主事件】')
    if pet_event:
        try:
            event=json.loads(text.split('】',1)[1])
            text=event['data']['text'] if event.get('source')=='owner' else ''
        except (TypeError,KeyError,ValueError):text=''
    lean = isinstance(text,str) and re.search(r'分享|推荐|好玩|概括|总结|讲了什么|summari[sz]e|recommend',text,re.I) and not re.search(
        r'脚本|资源|预加载|网页结构|前端|调试|排查|源码|加载|网络请求|script|resource|html|debug|network|javascript|\bdom\b',text,re.I)
    out=list(messages)
    catalog={t['function']['name'] for t in tools if isinstance(t.get('function'),dict) and 'name' in t['function']}
    calls={}
    legend=None
    for i,m in enumerate(messages):
        src=m.get('_context_source') or {}
        if (pet_event and m.get('role') == 'user'
                and src.get('required') is False and src.get('source_type') == 'untrusted_data'
                and ((src.get('kind') == 'contextual_fact' and str(src.get('source_ref','')).startswith(ref + ':context:'))
                     or (src.get('kind') == 'conversation_history' and (src.get('attribution') or {}).get('input_origin') == 'user'))):
            content = compact_pet_history(m.get('content'))
            if content is not None:
                out[i] = {**m, 'content': content}
        if m.get('role')=='assistant':
            calls.update({c.get('id'):(c.get('function') or {}).get('name') for c in m.get('tool_calls') or []})
        tool_id=m.get('tool_call_id')
        resource=(not calls_disabled and lean and 'tool.result.read' in callable_ids and m.get('role')=='tool'
                  and calls.get(tool_id)=='network.fetch' and src.get('source_ref')==ref+':tool:'+str(tool_id))
        readiness=(m.get('role')=='system' and src.get('kind')=='tool_availability'
                   and src.get('trust')=='platform_authority' and src.get('source_ref')==ref+':tool-availability')
        if not (readiness or resource):continue
        try:v=json.loads(m['content'])
        except (ValueError,KeyError,TypeError):continue
        if not isinstance(v,dict):continue
        if readiness:
            table=v.get('tool_availability')
            if not catalog or not isinstance(table,dict) or not catalog.issubset(table) or not all(
                    isinstance(a,dict) and set(a)=={'enabled','reason'} and type(a['enabled']) is bool
                    and (not a['enabled'] or a['reason']=='available') for a in table.values()):continue
            if any(table[k]['enabled'] for k in table.keys()-catalog):continue
            del v['tool_availability']
            v['unavailable_tools_this_turn']={k:a['reason'] for k,a in table.items() if not a['enabled']}
            if calls_disabled and set(v) == {'unavailable_tools_this_turn', 'tool_availability_binding'}:
                # The binding and individual exceptions are retained in the
                # checkpoint. No tool (including a rereader) can run in this call.
                v = {'tool_use_this_response': 'disabled for every tool; answer from supplied context'}
            legend=sourced_message({'role':'system','content':'Tool schemas list the authorized catalog. The current unavailable_tools_this_turn map excludes listed tools and gives the reason. A disabled tool_use_this_response overrides the entire catalog. Dispatch verifies permissions.'},
                kind='tool_readiness_policy',source_ref=ref+':tool-readiness-policy',trust='platform_authority')
        else:
            reread=src.get('reread')
            if not isinstance(reread,dict) or reread.get('tool_id')!='tool.result.read' or v.get('complete_result')!=reread:continue
            content=v.get('content')
            evidence=content.get('page_evidence') if isinstance(content,dict) else None
            if not isinstance(evidence,dict) or not isinstance(evidence.get('resources'),list):continue
            resources=evidence['resources']
            kept=[r for r in resources if not isinstance(r,dict) or r.get('kind') not in ('script_preload','script')]
            if len(kept)==len(resources):continue
            evidence.update(resources=kept,script_entries_in_complete_result=len(resources)-len(kept))
        out[i]={**m,'content':json.dumps(v,ensure_ascii=False,separators=(',',':'))}
    if legend:
        n=0
        while n<len(out) and out[n].get('role')=='system' and (out[n].get('_context_source') or {}).get('kind') in ('persona_policy','capability_context','task_contract','prompt_fragment'):
            n+=1
        out.insert(n,legend)
    return split_platform_workspace(out, ref)


def compact_pet_history(text):
    """Drop redundant transport framing from historical data only.

    Require byte-equivalent JS-style canonical JSON: unknown envelope keys,
    duplicate keys, appended data and hand-written lookalikes stay verbatim.
    All nested data, including activity and receipt IDs, remains in the view.
    """
    prefix = '【桌宠宿主事件】'
    if not isinstance(text, str) or not text.startswith(prefix) or not text.endswith('\n'):
        return None
    wire = text[len(prefix):-1]
    try:
        obj = json.loads(wire)
        if (not isinstance(obj, dict) or list(obj) != ['source', 'data']
                or not isinstance(obj['data'], dict) or not isinstance(obj['source'], str)
                or obj['source'] not in ('owner', 'self_handoff', 'idle_trigger', 'plugin_receipt')
                or json.dumps(obj, ensure_ascii=False, separators=(',', ':')) != wire):
            return None
        data = obj['data']
        # Owner events also include manual actions: keep their named fields.
        if obj['source'] == 'owner' and set(data) == {'text'} and isinstance(data['text'], str):
            return '主人原话：' + json.dumps(data['text'], ensure_ascii=False)
        return json.dumps({obj['source']: data}, ensure_ascii=False, separators=(',', ':'))
    except (ValueError, TypeError, RecursionError):
        return None


def split_platform_workspace(messages, ref):
    # Scope is supplied in this request, never replayed from another session.
    # Only split the canonical initial host facts before owner-issued delivery
    # rules; leave unknown layouts and non-Web contracts alone.
    if len(messages) < 3:
        return messages
    platform, contract = messages[1:3]
    def owned(m, kind, suffix, trust):
        s = m.get('_context_source') or {}
        return (m.get('role') == 'system' and s.get('required') is True
                and s.get('kind') == kind and s.get('trust') == trust
                and s.get('source_ref') == ref + suffix)
    if not (owned(platform, 'capability_context', ':platform', 'platform_authority')
            and owned(contract, 'task_contract', ':delivery-contract', 'task_authority')):
        return messages
    try:
        payload = json.loads(platform['content'])
        delivery = json.loads(contract['content'])['output_delivery_contract']
        facts = payload['runtime_platform_facts']
        if (set(payload) != {'runtime_platform_facts'} or not isinstance(facts, dict)
                or delivery['channel'] != 'web-local-agent' or not isinstance(facts.get('project_root'), str)
                or not isinstance(facts.get('workspace_roots'), list)):
            return messages
    except (TypeError, KeyError, ValueError):
        return messages
    workspace = {key: facts.pop(key) for key in ('project_root', 'workspace_roots')}
    fixed = {**platform, 'content': json.dumps(payload, ensure_ascii=False)}
    scope = sourced_message({'role': 'system', 'content': json.dumps({'runtime_platform_facts': workspace},
                            ensure_ascii=False)}, kind='capability_context',
                            source_ref=ref + ':platform-workspace', trust='platform_authority')
    pos = 3
    if pos < len(messages) and owned(messages[pos], 'tool_readiness_policy',
                                    ':tool-readiness-policy', 'platform_authority'):
        pos += 1
    tail = list(messages[pos:])
    header = [messages[0], fixed, *messages[2:pos], scope]
    authorities = [i for i,m in enumerate(tail) if
                   owned(m, 'task_authority', ':task-authority', 'platform_authority')]
    if len(authorities) == 1:
        i = authorities[0]
        try:
            body = json.loads(tail[i]['content'])
        except (KeyError, TypeError, ValueError):
            body = None
        if isinstance(body, dict) and isinstance(body.get('permission_boundary'), dict) and 'task_contract' in body:
            # Use this operation's exact permission facts, not cached
            # capabilities. Its goals and evidence requirements stay at the tail.
            boundary = {'permission_boundary': body.pop('permission_boundary')}
            header.append(sourced_message({'role': 'system', 'content': json.dumps(boundary, ensure_ascii=False)},
                         kind='task_authority', source_ref=ref + ':permission-boundary', trust='platform_authority'))
            tail[i] = {**tail[i], 'content': json.dumps(body, ensure_ascii=False, separators=(',', ':'))}
    return [*header, *tail]


# Rendered only after context budgeting: every reference points to a complete
# list that survived in this very request, never to a dropped archive turn.
def fold_history_menus(messages):
    from copy import copy
    seen = {}
    current = {}
    menu_names = {'client_image_menu': '[配图]', 'client_action_menu': '[动作]'}
    user_no = folded = 0
    out = list(messages)
    for index, m in enumerate(messages):
        if m.get('role') != 'user':
            continue
        user_no += 1
        src = getattr(m, 'source', None)
        if src and src.kind in menu_names and src.required and src.source_type == 'untrusted_data':
            # Match the entire menu, including its usage rules; a different
            # version must never be substituted. Refer by name: the matcher
            # may reorder independent menu blocks after this projection.
            value = m.get('content')
            name = menu_names[src.kind]
            if isinstance(value, str) and value.lstrip('\r\n').startswith(name + ' 回复结尾可选'):
                current[name] = value.lstrip('\r\n')
            continue
        if not (src and src.kind in ('contextual_fact','conversation_history') and not src.required
                and src.source_type == 'untrusted_data' and src.native_role == 'user'
                and isinstance(m.get('content'), str) and not m.content_projected):
            continue
        history = m['content']
        for name, menu in current.items():
            if menu not in history:
                continue
            # Bound both ends so a menu with a changed final rule or a
            # quotation embedded in a longer sentence remains verbatim.
            history, count = re.subn(r'(?m)^' + re.escape(menu) + r'(?=\r?$)',
                '（此处旧' + name + '菜单全文同上方本轮的' + name + '清单。）', history)
            folded += count
        lines = history.splitlines(keepends=True)
        parts = []
        i = 0
        while i < len(lines):
            heading = lines[i]
            parts.append(heading)
            i += 1
            if not heading.startswith(('[配图] 回复结尾可选附一张表情包给用户看，',
                                       '[动作] 回复结尾可选做一个动作给用户看，')):
                continue
            start = i
            while i < len(lines) and lines[i].startswith('- '):
                i += 1
            listing = ''.join(lines[start:i])
            key = (heading, listing)
            if (len(listing) < 256 or i == len(lines)
                    or not lines[i].startswith('挑中就在回复最后另起一行写 ')):
                parts.append(listing)
            elif key not in seen:
                seen[key] = user_no
                parts.append(listing)
            elif seen[key] == user_no:
                parts.append(listing)
            else:
                parts.append(f'（旧菜单与上文第 {seen[key]} 条 user 消息中的同名清单逐项相同。）\n')
                folded += 1
        content = ''.join(parts)
        if content != m['content']:
            changed = copy(m)
            changed['content'] = changed.projected_content = content
            changed.content_projected = True
            out[index] = changed
    return (out if folded else messages), folded
