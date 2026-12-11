"""Refresh source authority of Memory observations at the original model boundary."""
import json
import hashlib
from copy import deepcopy
from .conversation_memory import ConversationMemoryAdapter
from .domain import DomainFault
from src.application.context_assembler import sourced_message


def observation_stamp(messages, completed_tools):
    ids={f['call_id'] for f in completed_tools if f.get('call_id') and
         (f.get('canonical_tool_id') or f.get('tool_id')) in ('memory.retrieve','tool.result.read')}
    pairs=[(m['tool_call_id'],m.get('content')) for m in messages
           if m.get('role')=='tool' and m.get('tool_call_id') in ids]
    pairs.extend((ref,m.get('content')) for m in messages if (ref:=_handoff_ref(m)))
    if not pairs and not ids:return None
    return hashlib.sha256(json.dumps(pairs,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def _marked_history(result, marker):
    """Place the owner-verified status beside the exact saved rows it covers.

    Never recurse through user-provided local memory data or interpret text
    as a locator. Stored receipts remain immutable; this is a model view.
    """
    view = deepcopy(result)
    content = view.get('content') or {}
    by_ref = {m['source_ref']: m for m in marker.get('sources', [marker])}
    if content.get('source_kind') in ('archive_conversation_source','committed_memory_source'):
        rows = [content]
    elif content.get('source_kind') in ('archive_conversation_history','committed_memory'):
        rows = list(content.get('items', []))
        rows += [row['preceding_message'] for row in rows if isinstance(row.get('preceding_message'),dict)]
        rows += list(content.get('quantity_examples', []))
        if 'distinct_original' in content: rows.append(content['distinct_original'])
    else:
        rows = []
    for row in rows:
        update = by_ref.get(row.get('source_ref'))
        if update:
            row.update(update)
    if content.get('format') == 'tool_result_json':
        content.update(source_revocation=marker, valid_for_action=False)
    return view


def _handoff_ref(message):
    marker=message.get('_context_source') or {}
    ref=marker.get('source_ref') or ''
    if (message.get('role')=='user' and marker.get('kind')=='preparation_handoff'
            and marker.get('trust')=='untrusted_data' and ref.startswith('handoff:') and ref.endswith(':1')):
        return ref


def refresh_handoff_reads(store,principal,handle_id,messages):
    """Only revisit the owner's selected reads. Never append a new handoff or
    authorize its replacement by matching user text."""
    from .r2_handoff import render_projection
    for i,message in enumerate(messages):
        ref=_handoff_ref(message)
        if not ref:continue
        prior=json.loads(message['content']).get('r2_handoff') or {}
        if not (prior.get('evidence') or prior.get('expression_reads')):continue
        fresh=store.project_r2_handoff(principal,handle_id)
        if fresh and ref=='handoff:'+fresh['handoff_id']+':1':
            view=render_projection(fresh)
        else:
            view={'status':'handoff_no_longer_available'}
        messages[i]={**message,'content':json.dumps(view,ensure_ascii=False)}


def project_saved_read(store,principal,handle_id,result,projection,*,connection=None):
    """An owned saved read is an immutable receipt, not perpetual read authority."""
    from .corpus_expression_role import resolve_saved_role
    tool=projection.get('canonical_tool_id') or projection.get('tool_id') or result.get('canonical_tool_id')
    try:
        if tool=='memory.retrieve':
            ConversationMemoryAdapter(store).assert_result_current(principal,handle_id,result,connection=connection)
            return result
        return resolve_saved_role(store,principal,handle_id,result,projection,connection=connection)
    except DomainFault as exc:
        marker=(exc.details or {}).get('revocation')
        if exc.code=='MEMORY_SOURCE_REVOKED' and marker:
            return _marked_history(result,marker)
        if tool in ('memory.retrieve','tool.result.read') and exc.code in {
                'MEMORY_SOURCE_REVOKED','MEMORY_RETRIEVAL_DENIED','TOOL_RESULT_SOURCE_NOT_FOUND',
                'TOOL_RESULT_HASH_MISMATCH'}:
            return {'status':'source_unavailable','content':{'valid_for_action':False}}
        raise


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
        wrapped=result.get('status')=='source_revoked'
        if wrapped and isinstance(result.get('historical_observation'),dict):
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
            if tool_id=='memory.retrieve':
                marker=adapter.assert_result_current(principal,handle_id,result)
                if wrapped and marker:
                    raise DomainFault(409,'MEMORY_SOURCE_REVOKED','concurrency','Source remains withdrawn',details={'revocation':marker})
            if arguments:
                # The reader resolves original source_tool and checks only
                # Memory source liveness; it never repeats provider effects.
                checked=ToolResultReader(dispatcher.store).read(principal,handle_id,{**arguments,'offset':0,'max_chars':1})
                revocation=(checked.get('content') or {}).get('source_revocation')
                if revocation and (wrapped or content.get('source_revocation')!=revocation or content.get('valid_for_action') is not False):
                    raise DomainFault(409,'MEMORY_SOURCE_REVOKED','concurrency','Historical source is withdrawn',details={'revocation':revocation})
        except DomainFault as exc:
            replacement={'status':'source_revoked','content':{
                'code':'MEMORY_SOURCE_REVOKED','original_call_id':call_id,
                'original_record_retained':True,
                'instruction':'The original Memory and saved tool observation are retained by their owners. This projection marks the prior observation withdrawn from current action evidence; use an authorized source reference to inspect its status.'}}
            marker=(exc.details or {}).get('revocation')
            if marker:
                replacement['content']['revocation']=marker
                replacement['content']['valid_for_action']=False
                replacement['content']['instruction']='This historical observation remains readable under current source permissions, but its source is withdrawn. Preserve it as marked history; never treat it as current action authority.'
                replacement['historical_observation']=_marked_history(result,marker)
            replacement['content']['source_refs']=list(dict.fromkeys(
                [v.get('source_ref') for v in ([content]+content.get('items',[])) if isinstance(v,dict) and v.get('source_ref')]
                +([marker['source_ref']] if marker and marker.get('source_ref') else []))) if isinstance(content,dict) else []
            encoded=json.dumps(replacement,ensure_ascii=False)
            messages[index]=sourced_message({**message,'content':encoded},
                kind='source_revocation',source_ref='operation:'+handle_id+':tool:'+call_id,required=True,trust='untrusted_data')
            # An explicit owner withdrawal marker means these bytes remain
            # visible in this scope. Access denial or drift has no such marker.
            if marker and exc.code == 'MEMORY_SOURCE_REVOKED':
                previous=(message.get('_context_source') or {}).get('withdrawn_prefix_bytes') if wrapped else message.get('content')
                if isinstance(previous, str):
                    messages[index]['_context_source']['withdrawn_prefix_bytes']=previous
            if encoded != message.get('content'): invalidated.append(call_id)
    return invalidated
