"""One observation refresh of previously visible QQ sources; no decision policy."""
from copy import deepcopy
import json
from .qq_timeline import visible_delivery_text, provider_message_ids, observation_time, progress_receipts
from .qq_participation_rate import load_context
from .qq_timeline import project_visible_reply, indexed_reply_projections


def _identity(item):
    return (str(item.get('source_handle_id') or ''), str(item.get('emission_id') or ''),
            tuple(str(x) for x in item.get('message_ids') or []), str(item.get('text') or ''))


def refresher(store, principal, handle_id, endpoint_id, group_id, archive_id, bot_identity, payload, source_ids, advisor_refresh=None, advisor_observed_at=None):
    """Baseline is the exact payload already handed to model, never a later DB read.

    Restrict new observations to the same previously visible source rows. This
    does not admit a new human input or enlarge an R2 handoff read dependency.
    """
    original = deepcopy(payload)
    original_content = json.dumps(payload,ensure_ascii=False)
    sources = sorted(set(str(x) for x in source_ids if x != handle_id))
    baseline = {_identity(item) for item in original.get('conversation_timeline',[])
                if item.get('speaker')=='bot' and item.get('delivery_recorded_at')}
    observed_ids = {str(message_id) for item in original.get('conversation_timeline', [])
                    if item.get('speaker') == 'bot' and not item.get('delivery_recorded_at')
                    for message_id in ([item['message_id']] if item.get('message_id') is not None else item.get('message_ids') or [])}
    def refresh(history):
        if not sources:
            return None
        current_received_at = None
        effective = original.get('effective_task_inputs') or {}
        owned = [effective.get('root_input') or {}, *(effective.get('accepted_inputs') or [])]
        current = [item for item in owned if item.get('source_handle_id') == effective.get('focus_source_id')]
        current = current[0] if len(current) == 1 else None
        db=store.connect()
        try:
            conversation=db.execute('SELECT conversation_id FROM operations WHERE handle_id=? AND owner_scope=?',
                                    (handle_id,principal.owner_scope)).fetchone()
            if conversation is None or not conversation[0]:return None
            if advisor_refresh is not None and current is not None:
                observed = db.execute(
                    "SELECT q.received_at,q.watermark,q.payload_json FROM qq_inbox q "
                    "JOIN operations o ON o.handle_id=q.handle_id AND o.owner_scope=q.owner_scope "
                    "WHERE q.handle_id=? AND q.owner_scope=? AND q.endpoint_id=? AND q.bot_identity=? "
                    "AND CAST(json_extract(q.payload_json,'$.group_id') AS TEXT)=? AND o.conversation_id=? "
                    "AND COALESCE(json_extract(q.payload_json,'$.recalled'),0)!=1 AND q.status!='RECALLED'",
                    (current.get('source_handle_id'),principal.owner_scope,endpoint_id,bot_identity,
                     str(group_id),conversation[0])).fetchone()
                if observed is not None:
                    wire = json.loads(observed['payload_json'])
                    envelope = current.get('envelope') or {}
                    if (str(wire.get('message_id') or '') == str(current.get('message_id') or '')
                            and observed['watermark'] == current.get('watermark')
                            and str(wire.get('user_id') or '') == str(envelope.get('sender_qq') or envelope.get('sender') or '')):
                        current_received_at = observed['received_at']
            eligible = {row[0] for row in db.execute(
                "SELECT q.handle_id FROM qq_inbox q JOIN operations o ON o.handle_id=q.handle_id AND o.owner_scope=q.owner_scope "
                "WHERE q.handle_id IN (SELECT value FROM json_each(?)) AND q.owner_scope=? AND q.endpoint_id=? "
                "AND q.bot_identity=? AND CAST(json_extract(q.payload_json,'$.group_id') AS TEXT)=? "
                "AND COALESCE(json_extract(q.payload_json,'$.recalled'),0)!=1 AND q.status!='RECALLED' AND o.conversation_id=?",
                (json.dumps(sources),principal.owner_scope,endpoint_id,bot_identity,str(group_id),conversation[0]))}
            # Freeze only the already-visible sources, then perform indexed
            # receipt/operation lookups from those sources. Materializing every
            # past delivery in the group reads large historical result JSONs;
            # an unconstrained join can also choose the stamina scope index and
            # rescan all group deliveries once for each visible source.
            rows=db.execute("WITH visible AS MATERIALIZED ("
                "SELECT q.handle_id,q.watermark,q.payload_json,q.owner_scope FROM qq_inbox q INDEXED BY qq_inbox_handle_owner_v1 "
                "WHERE q.handle_id IN (SELECT value FROM json_each(?)) AND q.owner_scope=? AND q.endpoint_id=? "
                "AND q.bot_identity=? AND CAST(json_extract(q.payload_json,'$.group_id') AS TEXT)=? "
                "AND COALESCE(json_extract(q.payload_json,'$.recalled'),0)!=1 AND q.status!='RECALLED') "
                "SELECT q.handle_id,q.watermark,q.payload_json,d.status,d.updated_at,d.provider_message_id,d.plan_json,o.result_json "
                "FROM visible q CROSS JOIN qq_runtime_deliveries d INDEXED BY qq_deliveries_source_lookup_v1 "
                "ON CAST(COALESCE(json_extract(d.plan_json,'$.source_handle_id'),d.handle_id) AS TEXT)=q.handle_id "
                "AND COALESCE(json_extract(d.plan_json,'$.source_handle_id'),d.handle_id)=q.handle_id AND d.owner_scope=q.owner_scope "
                "CROSS JOIN operations o ON o.handle_id=d.handle_id AND o.owner_scope=q.owner_scope "
                "WHERE d.endpoint_id=? AND d.group_id=? AND d.archive_id=? "
                "AND d.status IN ('APPLIED','PARTIALLY_APPLIED') AND o.conversation_id=? ORDER BY o.rowid",
                (json.dumps(sources),principal.owner_scope,endpoint_id,bot_identity,str(group_id),endpoint_id,str(group_id),archive_id,conversation[0])).fetchall()
            feedback=progress_receipts(db,principal.owner_scope,endpoint_id=endpoint_id,group_id=group_id,
                                      bot_identity=bot_identity,conversation_id=conversation[0],limit=24)
        finally:db.close()
        delivered=[]
        for row in rows:
            try:
                result=json.loads(row['result_json'] or '{}')
                if not isinstance(result,dict):continue
                text=visible_delivery_text(result,row['status'])
                if not text:continue
                plan=json.loads(row['plan_json'] or '{}');plan=plan if isinstance(plan,dict) else {}
                receipt=result.get('delivery');receipt=receipt if isinstance(receipt,dict) else {}
                source=json.loads(row['payload_json'])
                if not isinstance(source,dict):continue
                targets=receipt.get('mentions',plan.get('mention_targets'))
                delivered.append({'speaker':'bot','speaker_qq':bot_identity,'source_handle_id':row['handle_id'],
                    **project_visible_reply(text, row['status'], limit=1000),'delivery_recorded_at':row['updated_at'],'message_ids':provider_message_ids(row['provider_message_id']),
                    'in_response_to_watermark':row['watermark'],'in_response_to_message_id':str(source.get('message_id')) if source.get('message_id') is not None else None,
                    'addressed_to':targets if isinstance(targets,list) else [],'reply_to':receipt.get('reply_to_message_id',plan.get('reply_to_message_id')),
                    'ordering_basis':'delivery_receipt_recorded'})
            except (ValueError,TypeError):continue
        for item in feedback:
            if item['handle_id'] not in eligible:continue
            if any(item.get(key) is not None and str(item[key]) != str(value)
                   for key,value in [('owner_scope',principal.owner_scope),('endpoint_id',endpoint_id),
                                     ('group_id',group_id),('archive_id',archive_id)]):continue
            result=item.get('observed_result')
            if not isinstance(result,dict):continue
            receipt=result.get('delivery') or {}
            if not isinstance(receipt,dict):continue
            delivered.append({'speaker':'bot','speaker_qq':bot_identity,'source_handle_id':item['handle_id'],
                **project_visible_reply(item['visible_text'], item['status']),'delivery_recorded_at':item['recorded_at'],'emission_id':item['feedback_id'],
                'message_ids':item['message_ids'],'addressed_to':receipt.get('mentions') or [],
                'reply_to':receipt.get('reply_to_message_id'),'ordering_basis':'delivery_receipt_recorded'})
        new=[item for item in delivered if _identity(item) not in baseline
             and not (item['message_ids'] and set(item['message_ids']) <= observed_ids)]
        if not new:return None
        updated=deepcopy(original)
        timeline=updated.get('conversation_timeline',[])
        replacements={(item['source_handle_id'],item.get('emission_id')) for item in delivered}
        timeline=[item for item in timeline if not (item.get('speaker')=='bot' and item.get('delivery_recorded_at')
                  and (item.get('source_handle_id'),item.get('emission_id')) in replacements)]
        delivered_ids = {message_id for item in delivered for message_id in item['message_ids']}
        timeline = [item for item in timeline if not (item.get('speaker') == 'bot'
                    and str(item.get('message_id')) in delivered_ids)]
        timeline.extend(delivered)
        timeline.sort(key=lambda item:observation_time(item.get('delivery_recorded_at') or item.get('received_at')))
        updated['conversation_timeline']=timeline[-32:]
        updated['recent_agent_messages']=list(dict.fromkeys(item['text'] for item in timeline if item.get('speaker')=='bot' and item.get('text')))[-24:]
        updated['recent_agent_message_projections']=indexed_reply_projections(updated['recent_agent_messages'], timeline)
        load=load_context(store,principal,handle_id,endpoint_id,str(group_id),archive_id,updated['conversation_timeline'],
            stamina_parameters=(original.get('participation_load',{}).get('stamina') or {}).get('parameters'))
        updated['participation_load']=load
        updated['recent_agent_message_share']=load['agent_message_share']
        updated['recent_window_counts']={'other_participant':load['other_participant_messages'],'agent':load['delivered_agent_messages'],'window_seconds':120}
        updated['receipt_refresh']={'new_acknowledged_count':len(new),'scope':'Previously visible source rows; owned participant inputs unchanged. Other contextual projections describe the original input snapshot.'}
        result=deepcopy(history);replaced=0
        for message in result:
            if message.get('role')=='user' and message.get('content')==original_content:
                message['content']=json.dumps(updated,ensure_ascii=False);replaced+=1
        if replaced!=1:
            raise ValueError('Original live payload not found exactly once')
        response = {'messages':result,'new_receipt_count':len(new)}
        if advisor_refresh is not None:
            def refresh_advisor(timeout_seconds):
                fresh, observation = advisor_refresh(updated, timeout_seconds, current_received_at=current_received_at)
                refreshed_messages = deepcopy(history)
                replaced = 0
                for message in refreshed_messages:
                    if message.get('role') == 'user' and message.get('content') == original_content:
                        message['content'] = json.dumps(fresh, ensure_ascii=False)
                        replaced += 1
                if replaced != 1:
                    raise ValueError('Original live payload not found exactly once')
                return refreshed_messages, observation
            response['refresh_advisor'] = refresh_advisor
            accept = getattr(advisor_refresh, 'accept', None)
            if callable(accept):
                response['accept_advisor_refresh'] = accept
        return response
    def initialize(history, timeout_seconds):
        # Only local delivery timestamps after the original source query start
        # can establish this window; missing/invalid timestamps prove nothing.
        nonlocal original, original_content, baseline
        started = observation_time(advisor_observed_at)
        if advisor_refresh is None or not started:
            return None
        arrived = [item for item in original.get('conversation_timeline', [])
                   if item.get('speaker') == 'bot'
                   and str(item.get('speaker_qq') or '') == str(bot_identity)
                   and item.get('source_handle_id') in sources
                   and observation_time(item.get('delivery_recorded_at')) > started]
        if not arrived:
            return None
        # Resolve the exact message before invoking the optional worker, so a
        # projection failure cannot leave its shared advice partly accepted.
        result = deepcopy(history)
        matches = [message for message in result if message.get('role') == 'user'
                   and message.get('content') == original_content]
        if len(matches) != 1:
            raise ValueError('Original live payload not found exactly once')
        # The current owned input can fall outside the bounded timeline. Read
        # only its timestamp with the same identity fence as later R50 refresh.
        effective = original.get('effective_task_inputs') or {}
        selected = [item for item in [effective.get('root_input') or {},
                    *(effective.get('accepted_inputs') or [])]
                    if item.get('source_handle_id') == effective.get('focus_source_id')]
        current_received_at = None
        if len(selected) == 1:
            current = selected[0]
            with store.connect() as db:
                observed = db.execute(
                    "SELECT q.received_at,q.watermark,q.payload_json FROM qq_inbox q "
                    "JOIN operations o ON o.handle_id=q.handle_id AND o.owner_scope=q.owner_scope "
                    "JOIN operations root ON root.handle_id=? AND root.owner_scope=o.owner_scope "
                    "AND root.conversation_id=o.conversation_id "
                    "WHERE q.handle_id=? AND q.owner_scope=? AND q.endpoint_id=? AND q.bot_identity=? "
                    "AND CAST(json_extract(q.payload_json,'$.group_id') AS TEXT)=? "
                    "AND COALESCE(json_extract(q.payload_json,'$.recalled'),0)!=1 AND q.status!='RECALLED'",
                    (handle_id,current.get('source_handle_id'),principal.owner_scope,
                     endpoint_id,bot_identity,str(group_id))).fetchone()
            if observed is not None:
                wire = json.loads(observed['payload_json'])
                envelope = current.get('envelope') or {}
                if (str(wire.get('message_id') or '') == str(current.get('message_id') or '')
                        and observed['watermark'] == current.get('watermark')
                        and str(wire.get('user_id') or '') == str(envelope.get('sender_qq') or envelope.get('sender') or '')):
                    current_received_at = observed['received_at']
        fresh, observation = advisor_refresh(original, timeout_seconds,
                                              current_received_at=current_received_at)
        content = json.dumps(fresh, ensure_ascii=False)
        matches[0]['content'] = content
        accept = getattr(advisor_refresh, 'accept', None)
        if callable(accept):
            accept()
        original, original_content = deepcopy(fresh), content
        baseline = {_identity(item) for item in original.get('conversation_timeline', [])
                    if item.get('speaker') == 'bot' and item.get('delivery_recorded_at')}
        return result, {**observation, 'new_receipt_count': len(arrived)}

    refresh.initialize = initialize
    return refresh
