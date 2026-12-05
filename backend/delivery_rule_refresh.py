"""Refresh only delivery projections minted by the current operation owner."""
from copy import deepcopy
import json


def web_provider_view(messages, operation):
    """Only elide fields already supplied verbatim by this operation's own required messages."""
    if not operation:
        return messages
    ref = 'operation:' + operation
    def lookup(suffix,role,kind,trust):
        rows=[(i,m) for i,m in enumerate(messages) if m.get('role')==role
              and (s:=m.get('_context_source') or {}).get('source_ref')==ref+suffix
              and s.get('kind')==kind and s.get('trust')==trust and s.get('required') is True]
        if len(rows)!=1:return None,None
        i,m=rows[0]
        try:return i,json.loads(m['content'])
        except (TypeError,KeyError,ValueError):return None,None
    head,head_body=lookup(':delivery-contract','system','task_contract','task_authority')
    idx,authority=lookup(':task-authority','system','task_authority','platform_authority')
    if head is None or idx is None or head>=idx:return messages
    stable=(head_body or {}).get('output_delivery_contract')
    delivery=((authority or {}).get('task_contract') or {}).get('delivery')
    if not isinstance(stable,dict) or not isinstance(delivery,dict):return messages
    if stable.get('channel')!='web-local-agent' or delivery.get('channel')!=stable['channel']:return messages
    if not stable.get('rules') or stable['rules']!=delivery.get('rules'):return messages
    # Leave the task's actual requirements, capabilities and current authority untouched.
    del delivery['rules']
    projected=list(messages)
    projected[idx]={**messages[idx],'content':json.dumps(authority,ensure_ascii=False)}
    # Older checkpoints and new clients can both carry the separate flags
    # projection. Omit it only if the surviving, required current authority
    # contains every one of those fields unchanged.
    tail, flags_body=lookup(':turn-delivery-contract','user','task_contract','task_authority')
    if tail is not None and head<tail<idx and isinstance(flags_body,dict) and set(flags_body)=={'task_contract'}:
        tc=flags_body['task_contract']
        if isinstance(tc,dict) and set(tc)=={'delivery'} and isinstance(tc['delivery'],dict):
            if all(k in delivery and type(delivery[k]) is type(v) and delivery[k]==v for k,v in tc['delivery'].items()):
                del projected[tail]
    return projected


def refresh(messages, handle_id, delivery):
    operation = 'operation:' + handle_id
    channel = delivery.get('channel')
    for item in messages:
        source = item.get('_context_source') or {}
        if not isinstance(source, dict):
            continue
        owned_contract = (source.get('kind') == 'task_contract'
            and source.get('trust') == 'task_authority')
        prefix = (item.get('role') == 'system' and owned_contract
            and source.get('source_ref') == operation + ':delivery-contract')
        web_tail = (channel == 'web-local-agent' and item.get('role') == 'user' and owned_contract
            and source.get('source_ref') == operation + ':turn-delivery-contract')
        current = (item.get('role') == 'system' and source.get('kind') == 'current_turn_authority'
            and source.get('trust') == 'attributed_input'
            and source.get('source_ref') == operation + ':current-turn')
        if not (prefix or web_tail or current):
            continue
        try:
            value = json.loads(item.get('content') or '')
        except (ValueError, TypeError):
            continue
        if not isinstance(value, dict):
            continue
        if prefix and isinstance(value.get('output_delivery_contract'), dict):
            value['output_delivery_contract'] = ({key: deepcopy(delivery.get(key))
                for key in ('channel', 'rules')} if channel in ('qq', 'web-local-agent')
                else deepcopy(delivery))
        elif web_tail and isinstance(value.get('task_contract'), dict):
            value['task_contract']['delivery'] = {
                key: deepcopy(data) for key, data in delivery.items() if key not in ('channel', 'rules')}
        elif current and isinstance(value.get('current_turn_authority'), dict):
            value['current_turn_authority']['delivery_contract'] = deepcopy(delivery)
        else:
            continue
        rendered = json.dumps(value, ensure_ascii=False)
        if item['content'] != rendered:
            item['content'] = rendered
