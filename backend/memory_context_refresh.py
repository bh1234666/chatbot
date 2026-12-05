"""Refresh source authority of Memory observations at the original model boundary."""
import json
from .conversation_memory import ConversationMemoryAdapter
from .domain import DomainFault
from src.application.context_assembler import sourced_message


def refresh_memory_context_sources(dispatcher, principal, handle_id, messages, completed_tools):
    """Mutate only stale model projections; return invalidated original call IDs.

    Original results/receipts and completed_tools remain unchanged. Assistant
    calls and every result's tool_call_id remain paired, including saved pages.
    """
    from .tool_result_reader import ToolResultReader
    facts={str(f.get('call_id')):f for f in completed_tools if f.get('call_id')}
    if not any((f.get('canonical_tool_id') or f.get('tool_id')) in {'memory.retrieve','tool.result.read'} for f in facts.values()):
        return []
    if dispatcher is None or getattr(dispatcher,'store',None) is None:
        raise DomainFault(409,'MEMORY_SOURCE_REVOKED','concurrency','Original Memory source owner is unavailable')
    adapter=ConversationMemoryAdapter(dispatcher.store,getattr(dispatcher,'memory_service',None))
    invalidated=[]
    for index,message in enumerate(messages):
        if message.get('role')!='tool':continue
        call_id=str(message.get('tool_call_id') or '')
        fact=facts.get(call_id) or {}
        tool_id=fact.get('canonical_tool_id') or fact.get('tool_id')
        if tool_id not in {'memory.retrieve','tool.result.read'}:continue
        try:result=json.loads(message.get('content') or '{}')
        except (TypeError,ValueError):continue
        if not isinstance(result,dict):continue
        if result.get('status')=='source_revoked' and isinstance(result.get('historical_observation'),dict):
            result=result['historical_observation']
        elif result.get('status')=='source_revoked':continue
        content=result.get('content') or {}
        saved=result.get('complete_result') or (message.get('_context_source') or {}).get('reread')
        arguments=None
        if tool_id=='tool.result.read' and isinstance(content,dict) and content.get('source_ref') and content.get('source_sha256'):
            arguments={'source_ref':content['source_ref'],'expected_sha256':content['source_sha256'],'max_chars':1}
        elif isinstance(saved,dict) and saved.get('tool_id')=='tool.result.read':
            arguments=saved.get('arguments')
        try:
            if tool_id=='memory.retrieve':adapter.assert_result_current(principal,handle_id,result)
            if arguments:
                # The reader resolves original source_tool and checks only
                # Memory source liveness; it never repeats provider effects.
                checked=ToolResultReader(dispatcher.store).read(principal,handle_id,{**arguments,'offset':0,'max_chars':1})
                revocation=(checked.get('content') or {}).get('source_revocation')
                if revocation:raise DomainFault(409,'MEMORY_SOURCE_REVOKED','concurrency','Historical source is withdrawn',details={'revocation':revocation})
        except DomainFault as exc:
            if tool_id!='memory.retrieve' and exc.code!='MEMORY_SOURCE_REVOKED':continue
            replacement={'status':'source_revoked','content':{
                'code':'MEMORY_SOURCE_REVOKED','original_call_id':call_id,
                'original_record_retained':True,
                'instruction':'The original Memory and saved tool observation are retained by their owners. This projection marks the prior observation withdrawn from current action evidence; use an authorized source reference to inspect its status.'}}
            marker=(exc.details or {}).get('revocation')
            if marker:
                replacement['content']['revocation']=marker
                replacement['content']['valid_for_action']=False
                replacement['content']['instruction']='This historical observation remains readable under current source permissions, but its source is withdrawn. Preserve it as marked history; never treat it as current action authority.'
                replacement['historical_observation']=result
            replacement['content']['source_refs']=list(dict.fromkeys(
                [v.get('source_ref') for v in ([content]+content.get('items',[])) if isinstance(v,dict) and v.get('source_ref')]
                +([marker['source_ref']] if marker and marker.get('source_ref') else []))) if isinstance(content,dict) else []
            messages[index]=sourced_message({**message,'content':json.dumps(replacement,ensure_ascii=False)},
                kind='source_revocation',source_ref='operation:'+handle_id+':tool:'+call_id,required=True,trust='platform_authority')
            invalidated.append(call_id)
    return invalidated
