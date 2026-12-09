"""Native QQ planning, material adaptation and conversation receipt projections.

Physical effects use the existing application QQ delivery/attempt/receipt owner.
StandardSurfaces retains its native conversation policy and compatibility ports.
"""
from __future__ import annotations

import hashlib
import json
import re
import logging
import time
from typing import Any

from .domain import DomainFault, Principal, future, utc_now, _log_runtime_failure
from .qq_participation_claim import participating_peer
from src.domain.interaction import InteractionValidationError


def project_patrol_delivery(self, connection, handle_id):
    bridge = getattr(self, 'native_patrol_bridge', None)
    if bridge is not None:
        try:
            bridge.project_delivery(handle_id, connection=connection)
        except InteractionValidationError:
            # A broken projection proof cannot erase the shared owner's actual
            # receipt or prevent this queue from recording its cancellation.
            self.store._append_event(connection, f'chain:{handle_id}',
                'qq.patrol_intent_projection_rejected', 'qq-delivery',
                {'handle_id': handle_id, 'reason': 'original_projection_proof_differs'})


def source_receipt(self,connection,handle_id):
    from .qq_reply_policy import effective_reply_configuration
    def configured(value):
        configuration = effective_reply_configuration(self.store, json.loads(value['configuration_json'] or '{}'))
        return {**value, 'configuration_json': json.dumps(configuration, ensure_ascii=False, sort_keys=True,
            separators=(',', ':'))}
    source=connection.execute('SELECT i.*,e.address,e.configuration_json FROM qq_inbox i '
        'JOIN endpoints e ON e.endpoint_id=i.endpoint_id WHERE i.handle_id=?',(handle_id,)).fetchone()
    if source is not None:return configured(dict(source))
    bridge=getattr(self,'native_patrol_bridge',None)
    if bridge is None:return None
    source=bridge.source(handle_id,connection=connection,authorized=bridge.authorized(handle_id,connection=connection))
    if source is None:return None
    endpoint=connection.execute('SELECT address,configuration_json FROM endpoints WHERE endpoint_id=?',
        (source['endpoint_id'],)).fetchone()
    return None if endpoint is None else configured({**source,**dict(endpoint)})


def _archive_summary_inputs(body, receipt, handoff):
    """Freeze a bounded summary projection beside the strict delivery target."""
    if not isinstance(receipt, dict) or receipt.get('source_handle_id') is not None:
        return None
    frozen = body.get('_qq_effective_input')
    unknown = {'version': 1, 'target_kind': 'group_or_unknown', 'sources': [],
               'projection_sha256': receipt.get('projection_sha256'),
               'input_fence': receipt.get('input_fence')}
    if (not isinstance(frozen, dict) or frozen.get('projection_sha256') != receipt.get('projection_sha256')
            or frozen.get('binding') != receipt.get('binding')
            or frozen.get('input_fence') != receipt.get('input_fence') or not handoff):
        return unknown
    material = {key: value for key, value in frozen.items() if key != 'projection_sha256'}
    if hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True,
                                 separators=(',', ':')).encode()).hexdigest() != receipt.get('projection_sha256'):
        return unknown
    ids = list(dict.fromkeys(source for act in handoff['proposal']['acts']
                             for source in act.get('target_source_ids', [])))
    from .archive_warm_memory import MAX_BATCH_SOURCES
    if not 2 <= len(ids) <= MAX_BATCH_SOURCES:
        return unknown
    inputs = {item['source_handle_id']: item for item in
              [frozen['root_input'], *frozen['accepted_inputs']]}
    if any(source not in inputs for source in ids):
        return unknown
    return {**unknown, 'target_kind': 'multiple', 'sources': [
        {**{key: inputs[source][key] for key in
            ('source_handle_id', 'message_id', 'source_sha256', 'queue_seq')},
         'sender_qq': inputs[source]['envelope']['sender_qq']} for source in ids]}


def _accepted_artifact_selection(surface, principal, handle_id, output, body):
    """Read the final renderer owner's selection; provider/result data grants none."""
    from .qq_final_utterance import sha
    from .qq_persona_render import source_hash, STATE_KEY
    from .qq_content_plan import valid_artifact_refs

    def invalid(reason):
        raise DomainFault(409, 'QQ_ARTIFACT_SELECTION_INVALID', 'delivery', reason)

    with surface.store.connect() as connection:
        connection.execute('BEGIN')
        event = connection.execute("SELECT actor_id,payload_json FROM domain_events WHERE stream_id=? "
            "AND correlation_id=? AND event_type='qq.persona_render_accepted' ORDER BY stream_seq DESC LIMIT 1",
            ('chain:' + handle_id, handle_id)).fetchone()
        if event is None:
            return None
        try:
            accepted = json.loads(event['payload_json'])
        except (ValueError, TypeError):
            invalid('The accepted attachment receipt is unreadable')
        if not isinstance(accepted, dict):
            invalid('The accepted attachment receipt is not an object')
        if 'artifact_selection' not in accepted:
            return None
        selection = accepted['artifact_selection']
        operation = connection.execute('SELECT owner_scope FROM operations WHERE handle_id=?', (handle_id,)).fetchone()
        checkpoint = connection.execute('SELECT owner_scope,activation_epoch,checkpoint_json FROM runtime_checkpoints '
            'WHERE handle_id=?', (handle_id,)).fetchone()
        contract = connection.execute('SELECT revision FROM task_contracts WHERE handle_id=? AND owner_scope=?',
            (handle_id, principal.owner_scope)).fetchone()
        if (operation is None or operation['owner_scope'] != principal.owner_scope
                or event['actor_id'] != principal.principal_id or checkpoint is None
                or checkpoint['owner_scope'] != principal.owner_scope):
            invalid('Selected attachments have no current operation and renderer owner')
        if (not isinstance(selection, dict) or selection.get('schema') != 'qq.artifact-selection.v1'
                or not valid_artifact_refs(selection.get('artifact_refs'))):
            invalid('Selected attachments do not match the original selection schema')
        if (not isinstance(body, dict) or selection.get('input_sha256') != source_hash(body)
                or selection.get('text_sha256') != sha(output) or accepted.get('text_sha256') != sha(output)
                or type(accepted.get('activation_epoch')) is not int
                or accepted['activation_epoch'] != checkpoint['activation_epoch']):
            invalid('Selected attachments no longer match the accepted text, input or execution')
        try:
            saved = json.loads(checkpoint['checkpoint_json'])
        except (ValueError, TypeError):
            invalid('The accepted attachment checkpoint is unreadable')
        if not isinstance(saved, dict):
            invalid('The accepted attachment checkpoint is not an object')
        progress = saved.get('progress_state') or {}
        prepared = progress.get(STATE_KEY) if isinstance(progress, dict) else None
        review = accepted.get('review_evidence') or {}
        if not isinstance(review, dict):
            invalid('Selected attachments have no frozen review evidence')
        plan = review.get('content_plan')
        if (not isinstance(plan, dict) or review.get('content_plan_sha256') != sha(plan)
                or selection.get('content_plan_sha256') != sha(plan)
                or review.get('accepted_text') != output
                or type(selection.get('contract_revision')) is not int
                or contract is not None and selection['contract_revision'] != contract['revision']
                or selection.get('evidence_sha256') != sha(saved.get('completed_tools') or [])):
            invalid('Selected attachments no longer match the frozen content plan and evidence')
        if isinstance(prepared, dict) and (
                prepared.get('content_plan') != plan or prepared.get('content_plan_sha256') != sha(plan)
                or prepared.get('input_sha256') != selection['input_sha256']
                or prepared.get('contract_revision') != selection['contract_revision']
                or prepared.get('evidence_sha256') != selection['evidence_sha256']):
            invalid('Selected attachments differ from the current prepared checkpoint')
        if plan.get('artifact_refs') != selection['artifact_refs']:
            invalid('Selected attachments differ from the frozen content plan')
        sources = selection.get('artifact_source_context', [])
        if 'artifact_source_context' in selection:
            from .qq_artifact_sources import quoted_output_sources
            if (not isinstance(sources, list)
                    or selection.get('artifact_source_context_sha256') != sha(sources)
                    or review.get('artifact_source_context') != sources
                    or review.get('artifact_source_context_sha256') != sha(sources)
                    or sources != quoted_output_sources(surface.store, principal, handle_id, body,
                        connection=connection)
                    or isinstance(prepared, dict) and prepared.get('artifact_source_context') != sources):
                invalid('Referenced outputs no longer match the original quoted input and applied delivery')
        return {'artifact_refs': list(selection['artifact_refs']), 'sources': sources}


def selected_final_artifacts(surface, principal, handle_id, output, body=None):
    """Select committed operation outputs using the accepted renderer receipt."""
    selection = _accepted_artifact_selection(surface, principal, handle_id, output, body)
    structured = selection is not None
    references = selection['artifact_refs'] if structured else None
    if not structured:
        references = list(dict.fromkeys(re.findall(r'(?<![A-Za-z0-9_])artifact:[A-Za-z0-9][A-Za-z0-9_-]*', output)))
    if not references:
        return []
    artifacts = surface._qq_operation_artifacts(principal, handle_id, selected_refs=set(references))
    own_refs = {item['artifact_ref'] for item in artifacts}
    if structured:
        for source in selection['sources']:
            artifacts.extend({**item, 'source_binding': source} for item in surface._qq_operation_artifacts(
                principal, source['source_handle_id'], selected_refs=set(references))
                if item['artifact_ref'] not in own_refs)
    available = {item['artifact_ref']:item for item in artifacts}
    if structured and any(ref not in available for ref in references):
        raise DomainFault(409, 'QQ_SELECTED_ARTIFACT_UNAVAILABLE', 'delivery',
                          'An explicitly selected attachment is unavailable or belongs to another operation')
    if structured:
        for ref in references:
            try:
                surface.control.read_artifact(principal, available[ref]['artifact_id'])
            except (DomainFault, OSError):
                raise DomainFault(409, 'QQ_SELECTED_ARTIFACT_UNAVAILABLE', 'delivery',
                                  'An explicitly selected attachment has no readable verified file') from None
    # The original collector rejects unavailable/foreign references. Do not
    # turn a nonselected attachment into a new post-synthesis operation fault.
    return [available[ref] for ref in references if ref in available]


def _accepted_message_segments(surface, principal, handle_id, output, body):
    """Only the original renderer acceptance may choose message boundaries."""
    from .qq_final_utterance import sha, input_hash
    from .qq_reply_policy import validate_segments
    with surface.store.connect() as connection:
        connection.execute('BEGIN')
        row = connection.execute("SELECT actor_id,payload_json FROM domain_events WHERE stream_id=? "
            "AND correlation_id=? AND event_type='qq.persona_render_accepted' ORDER BY stream_seq DESC LIMIT 1",
            ('chain:' + handle_id, handle_id)).fetchone()
        if row is None:
            return None
        try:
            accepted = json.loads(row['payload_json'])
            if type(accepted) is not dict:
                raise ValueError('The renderer acceptance must be an object')
        except (ValueError, TypeError):
            raise DomainFault(409, 'QQ_MESSAGE_SEGMENTS_INVALID', 'delivery', 'The renderer acceptance is unreadable') from None
        if 'message_segments' not in accepted:
            return None  # Historical accepted single-text responses remain single.
        checkpoint = connection.execute('SELECT owner_scope,activation_epoch FROM runtime_checkpoints WHERE handle_id=?',
            (handle_id,)).fetchone()
        operation = connection.execute('SELECT owner_scope FROM operations WHERE handle_id=?', (handle_id,)).fetchone()
    try:
        proof, review = accepted['message_segments'], accepted['review_evidence']
        if (operation is None or checkpoint is None or operation['owner_scope'] != principal.owner_scope
                or checkpoint['owner_scope'] != principal.owner_scope or row['actor_id'] != principal.principal_id
                or accepted.get('activation_epoch') != checkpoint['activation_epoch']
                or accepted.get('input_sha256') != input_hash(body) or accepted.get('text_sha256') != sha(output)
                or review.get('accepted_text') != output or review.get('message_segments') != proof
                or set(proof) != {'schema', 'segments', 'text_sha256', 'segments_sha256', 'policy', 'policy_sha256'}
                or proof['schema'] != 'qq.message-segmentation.v1' or proof['text_sha256'] != sha(output)
                or proof['segments_sha256'] != sha(proof['segments']) or proof['policy_sha256'] != sha(proof['policy'])):
            raise ValueError('Segmentation does not match its original owner, text, input or acceptance')
        validate_segments(output, proof['segments'], proof['policy'])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DomainFault(409, 'QQ_MESSAGE_SEGMENTS_INVALID', 'delivery',
            'The reviewed message segmentation is invalid: ' + str(exc)) from None
    return proof


def prepare_runtime_output(self, handle_id: str, principal: Principal, body: dict[str, Any],
                              result: dict[str, Any], *, deferred_writes=None, emission=None,
                              frozen_plan=None) -> dict[str, Any]:
    """Commit an idempotent automatic reply intent; terminal handling owns the effect."""
    if body.get("channel") != "qq":
        return result
    def owner_snapshot(connection):
        from .model_balance import is_abandoned, fault
        if is_abandoned(connection, handle_id):
            raise fault({'reply_abandoned': True})
        source = source_receipt(self,connection,handle_id)
        source_group = str(json.loads(source['payload_json']).get('group_id') or '') if source else ''
        memberships = connection.execute("SELECT * FROM group_memberships WHERE group_id=? ORDER BY principal_id",
            (source_group,)).fetchall()
        policy_row = connection.execute("SELECT * FROM group_controls WHERE group_id=?", (source_group,)).fetchone()
        handoff = self.store.committed_r2_handoff(principal, handle_id, connection=connection)
        from .qq_artifact_sources import quoted_output_sources
        return {'source':dict(source) if source else None, 'memberships':[dict(item) for item in memberships],
            'policy':dict(policy_row) if policy_row else None, 'r2_handoff':handoff,
            'artifact_sources': quoted_output_sources(self.store, principal, handle_id, body,
                connection=connection)}
    with self.store.connect() as connection:
        connection.execute('BEGIN')
        initial_owner = owner_snapshot(connection)
        row = initial_owner['source']
    if not row:
        return result
    configuration, payload = json.loads(row["configuration_json"]), json.loads(row["payload_json"])
    # A recall can arrive while the model is still running.  Re-read the
    # durable flag at the delivery boundary so a reply is never emitted
    # for content the sender has already withdrawn.
    if payload.get("recalled") is True:
        return {**result, "delivery": {"status": "skipped", "reason": "source_message_recalled"}}
    group = str(payload.get("group_id") or "")
    binding = self._participation_binding(row["endpoint_id"], group, principal.owner_scope.split("/qq:", 1)[0]) if group else None
    if not group:
        from .qq_private_binding import reply_binding
        sender = str(payload.get('user_id') or (payload.get('sender') or {}).get('user_id') or '')
        with self.store.connect() as connection:
            binding = reply_binding(connection,row['endpoint_id'],principal.owner_scope.split('/qq:',1)[0],sender)
    if binding is None:
        return {**result, "delivery": {"status": "skipped", "reason": "group_not_configured_for_participation"}}
    expected_archive = (body.get("envelope") or {}).get("archive_id") if isinstance(body.get("envelope"), dict) else None
    if expected_archive != binding.get("active_archive_id"):
        return {**result, "delivery": {"status": "skipped", "reason": "stale_archive_activation"}}
    output = result.get("output")
    if not isinstance(output, str) or not output:
        return {**result, "delivery": {"status": "skipped", "reason": "no_validated_text"}}
    # Identity is a delivery invariant, not merely an R3 renderer preference.
    # Check before creating a durable queue slot so compatibility, progress,
    # and recovery paths cannot preserve a provider/model self-description.
    from .qq_content_realization import identity_conflict
    if identity_conflict(output):
        return {**result, "delivery": {
            "status": "skipped", "reason": "persona_identity_conflict",
            "error_code": "QQ_PERSONA_IDENTITY_CONFLICT", "blind_retry": False}}
    envelope = body.get("envelope") if isinstance(body.get("envelope"), dict) else {}
    if envelope.get("patrol_action") in {"REPLY", "REPEAT_PLUS_ONE"}:
        with self.store.connect() as connection:
            peer = participating_peer(connection, row['handle_id'])
        if peer:
            return {**result, "delivery": {"status": "skipped",
                "reason": "repeat_run_already_participated", "participation_peer": peer}}
    policy = self._group_policy(group) if group else {}
    output_artifacts = [] if emission is not None or result.get("uncertainty_response") else selected_final_artifacts(self, principal, handle_id, output, body)
    from .speech.binding import verify_task_audio
    verify_task_audio(self.store, principal, handle_id, output_artifacts)
    envelope = body.get("envelope") if isinstance(body.get("envelope"), dict) else {}
    # A patrol model may choose the Persona-bound REPEAT_PLUS_ONE action.
    # Materialize it only for an actually adjacent, uninterrupted duplicate
    # and reuse the original source segments. If that opportunity has gone,
    # finish without sending; this exit never becomes a normal reply.
    repeat_plus_one = False
    repeat_segments = None
    if envelope.get("patrol_action") == "REPEAT_PLUS_ONE":
        repeat = self._qq_repeat_material(row, payload)
        if repeat is None:
            return {**result, "delivery": {"status": "skipped", "reason": "repeat_source_no_longer_matches"}}
        repeat_plus_one = True
        repeat_segments, output, output_artifacts = repeat["segments"], repeat["output"], repeat["artifacts"]
        result = {**result, "output": output, "repeat_plus_one": True}
    if result.get("reply_mode") == "qq_exact_repeat" and not repeat_plus_one:
        return {**result, "delivery": {"status": "skipped", "reason": "repeat_source_no_longer_matches"}}
    if (not repeat_plus_one and not output_artifacts
            and envelope.get("proactive_reply") is True
            and self._qq_draft_is_internal(principal, handle_id, body, output)):
        return {**result, "delivery": {"status": "skipped", "reason": "internal_nonparticipation_draft"}}
    target_receipt, target_payload = self._qq_effective_delivery_target(principal, handle_id, body)
    if body.get("_qq_effective_input") is not None and target_receipt is None:
        return {**result, "delivery": {"status": "skipped", "reason": "stale_effective_input_target"}}
    patrol_quote_source = envelope.get("patrol_quote_source") is True
    addressing_diagnostic = {}
    if frozen_plan is not None:
        addressing_diagnostic.update(frozen_plan.get("addressing_decision") or {"source": "frozen_plan"})
        bridge=getattr(self,'native_patrol_bridge',None)
        frozen=bridge.read('native_patrol_draft_content',handle_id) if bridge is not None else None
        if (frozen is None or frozen['plan']!=frozen_plan or not bridge.authorized(handle_id)):
            raise DomainFault(409,'QQ_DRAFT_PLAN_UNAUTHORIZED','authorization','Frozen plan lacks original claim authorization')
        mentions=list(frozen_plan['mention_targets'])
        quote_incoming=frozen_plan['reply_to_message_id'] is not None
    else:
        from .qq_addressing_context import recent_addressing_context
        addressing_context = recent_addressing_context(self.store, str(row["owner_scope"]),
            row["endpoint_id"], str(row["bot_identity"]), group, body.get("conversation_id"), row["handle_id"]) if group and not repeat_plus_one else None
        mentions, quote_incoming = ([], False) if repeat_plus_one or not group else self._automatic_addressing(
            policy, target_payload or payload, output,
            proactive_reply=envelope.get("proactive_reply") is True,
            owner_scope=str(row["owner_scope"]), archive_id=str(binding["active_archive_id"]),
            group_id=group, patrol_quote_hint=patrol_quote_source, outgoing_speaker_id=str(row["bot_identity"]),
            addressing_context=addressing_context, diagnostics=addressing_diagnostic,
            audit_context={"operation_id":handle_id, "conversation_id":body.get("conversation_id"), "iteration":"addressing_selector", "stage":"addressing_selector"})
        if repeat_plus_one or not group:
            addressing_diagnostic["source"] = "repeat_or_private"
    calls = addressing_diagnostic.get('model_calls') or ([addressing_diagnostic]
        if addressing_diagnostic.get('model_request_id') else [])
    for index, raw_call in enumerate(calls):
        call = {'iteration':'addressing_selector', 'stage':'addressing_selector', 'format_attempt':index,
            **{key:raw_call.get(key) for key in (
                'model_request_id','proxy_request_id','response_id','model','latency_ms','usage','provider_payload')}}
        result = {**result, 'model_calls': [*(result.get('model_calls') or []), call],
            'model_observability': [*(result.get('model_observability') or []), {
                **call, 'provider_request_id':call.get('proxy_request_id'),
                'latency_status':'available' if isinstance(call.get('latency_ms'),int) else 'unavailable',
                'usage_status':'available' if call.get('usage') else 'unavailable'}]}
    if target_receipt is not None and target_receipt["source_handle_id"] is None:
        quote_incoming = False
    prefix: list[dict[str, Any]] = []
    reply_to_message_id = None
    reply_payload = target_payload or payload
    from .qq_inbound_content import event_context
    if event_context(reply_payload) is not None or reply_payload.get("post_type") not in {None, "message"}:
        # Notice IDs locate events, never a quoteable QQ chat message. A real
        # native notice sequence does not change that transport distinction.
        quote_incoming = False
    if quote_incoming and reply_payload.get("message_id") is not None:
        reply_to_message_id = str(reply_payload["message_id"])
        prefix.append({"type": "reply", "data": {"id": reply_to_message_id}})
    inline_mentions = addressing_diagnostic.get("inline_mentions") or []
    inline_targets = {item["qq"] for item in inline_mentions}
    for target in mentions:
        if target in inline_targets:
            continue
        prefix.extend([{"type": "at", "data": {"qq": target}},
                       {"type": "text", "data": {"text": " "}}])
    from .qq_reply_policy import require_text_bound, text_limit, reply_policy, validate_segments, local_mentions
    limit = text_limit(configuration)
    segment_proof = (_accepted_message_segments(self, principal, handle_id, output, body)
        if emission is None and not repeat_plus_one else None)
    text_parts = segment_proof['segments'] if segment_proof else [output]
    validate_segments(output, text_parts, reply_policy(configuration))
    from .qq_addressing_material import text_segments
    mention_parts = local_mentions(output, text_parts, inline_mentions)
    planned_messages = [(prefix if index == 0 else []) + text_segments(part, mention_parts[index])
        for index, part in enumerate(text_parts)] if output else []
    for message in planned_messages:
        require_text_bound(message, limit)
    if repeat_segments is not None:
        require_text_bound(repeat_segments, limit)
        planned_messages = [list(repeat_segments)]
    plan_hash = hashlib.sha256(json.dumps(
        {"group_id": group, **({'user_id':sender} if not group else {}), "messages": planned_messages,
         "artifacts": output_artifacts}, ensure_ascii=False,
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    from .corpus_query import runtime_authored_text
    plan = {"provider": "onebot", "action": "send_group_msg" if group else "send_private_msg",
            "voice_user_request": runtime_authored_text(body) or self._message_parts(target_payload or payload, str(payload.get('self_id') or ''))[0],
            "reply_to_message_id": reply_to_message_id,
            "mention_targets": mentions, "messages": planned_messages,
            **({'text_parts': list(text_parts), 'message_segments': segment_proof} if segment_proof else {}),
            "addressing_decision": addressing_diagnostic, "inline_mentions": inline_mentions,
            "artifacts": output_artifacts, "patrol_action": envelope.get("patrol_action"),
            **({'artifact_source_context': [dict(source) for source in initial_owner['artifact_sources']]}
                if any(item.get('source_binding') for item in output_artifacts) else {}),
            "repeat_plus_one": repeat_plus_one,
            "segments_hash": plan_hash, "network_dispatched": False,
            **({"input_target": target_receipt} if target_receipt is not None and not repeat_plus_one else {})}
    summary_inputs = _archive_summary_inputs(body, target_receipt, initial_owner['r2_handoff'])
    if summary_inputs is not None and not repeat_plus_one:
        plan['archive_summary_inputs'] = summary_inputs
    if row['handle_id']!=handle_id:
        plan['source_handle_id']=row['handle_id']
    def validate_addressing(connection):
        from .qq_addressing_context import validate_candidate_proofs
        if not validate_candidate_proofs(connection, addressing_diagnostic, row['owner_scope'],
                row['endpoint_id'], row['bot_identity'], group, body.get('conversation_id')):
            raise DomainFault(409, 'QQ_RESPONSE_OWNER_STALE', 'concurrency',
                'Native mention identity evidence changed before response commit', retryable=True)
    draft_bridge=getattr(self,'native_patrol_bridge',None)
    if draft_bridge is not None:
        draft=draft_bridge.capture(handle_id,principal,body,result,plan,deferred_writes=deferred_writes,
            validate_material=validate_addressing)
        if draft is not None:return draft
    delivery_status = "QUEUED" if configuration.get("outbound_enabled", False) else "DISABLED"
    offline_transcript_visible = (delivery_status == "DISABLED"
                                  and configuration.get("offline_transcript_visible") is True)
    now = utc_now()
    sender_data = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    prepared_owner = initial_owner
    def persist(connection):
        validate_addressing(connection)
        if emission is not None:
            from .qq_progress_emission import persist_intent
            if owner_snapshot(connection) != prepared_owner:
                raise DomainFault(409, 'QQ_RESPONSE_OWNER_STALE', 'concurrency', 'QQ emission source changed')
            return persist_intent(self, connection, principal, handle_id, body, result,
                                  plan, emission, row, binding, delivery_status)
        if deferred_writes is not None:
            if not connection.in_transaction:
                raise ValueError('QQ prepared output requires the response owner transaction')
            if owner_snapshot(connection) != prepared_owner:
                raise DomainFault(409, 'QQ_RESPONSE_OWNER_STALE', 'concurrency', 'QQ source, endpoint, archive or R2 receipt changed before response commit')
            prior = connection.execute('SELECT status FROM qq_runtime_deliveries WHERE handle_id=?', (handle_id,)).fetchone()
            if prior and prior['status'] != 'CONTINUED':
                raise DomainFault(409, 'QQ_RESPONSE_INTENT_EXISTS', 'conflict', 'A prepared notice cannot overwrite an existing delivery')
        # Keep the exact receipt chosen before rendering/staging. Re-project
        # on this transaction only to validate it, never to rebase the reply.
        if plan.get("input_target") is not None and not self._qq_delivery_target_valid(
                connection, principal, handle_id, body, plan["input_target"]):
            if deferred_writes is not None:
                raise DomainFault(409, 'QQ_EFFECTIVE_INPUT_TARGET_STALE', 'concurrency', 'Frozen QQ input target changed before response commit')
            return False
        connection.execute(
            "INSERT OR IGNORE INTO qq_runtime_deliveries("
            "handle_id,owner_scope,endpoint_id,group_id,user_id,archive_id,output_hash,status,"
            "mention_json,provider_message_id,error_code,created_at,updated_at,plan_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(handle_id) DO UPDATE SET "
            "output_hash=excluded.output_hash,status=excluded.status,mention_json=excluded.mention_json,"
            "provider_message_id=NULL,error_code=excluded.error_code,created_at=excluded.created_at,"
            "updated_at=excluded.updated_at,plan_json=excluded.plan_json WHERE qq_runtime_deliveries.status='CONTINUED'",
            (handle_id, row["owner_scope"], row["endpoint_id"], group,
             str(payload.get("user_id") or sender_data.get("user_id") or ""),
             binding["active_archive_id"], hashlib.sha256(output.encode()).hexdigest(),
             delivery_status, json.dumps(mentions), None,
             "QQ_OUTBOUND_DISABLED" if delivery_status == "DISABLED" else None,
             now, now, json.dumps(plan, ensure_ascii=False, separators=(",", ":"))))
        return True
    if deferred_writes is None:
        from .r2_handoff_preflight import preflight_r2_handoff
        with (preflight_r2_handoff(self.store, principal, handle_id,
                                  enabled=emission is not None),
              self.store._write_lock, self.store.connect() as connection):
            connection.execute('BEGIN IMMEDIATE')
            if not persist(connection):
                return {**result, "delivery": {"status": "skipped", "reason": "stale_effective_input_target"}}
    else:
        deferred_writes.append(persist)
    delivery = {
        "status": delivery_status,
        "reason": ("configured_group_auto_reply" if delivery_status == "QUEUED"
                   else "qq_outbound_not_enabled"),
        "reply_to_message_id": reply_to_message_id,
        "mentions": mentions, "segments_hash": plan_hash,
        "artifacts": [{key: item[key] for key in
                        ("artifact_ref", "display_name", "media_type", "size")}
                       for item in output_artifacts],
        "automatic_real_provider_calls": 0}
    if offline_transcript_visible:
        delivery["offline_transcript_visible"] = True
        delivery["offline_transcript_output_sha256"] = hashlib.sha256(output.encode()).hexdigest()
    return {**result, "delivery": delivery}



def deliver_terminal(self, handle_id: str) -> None:
    try:
        from .runtime_failure_notice import queue_notice
        notice_id = queue_notice(self, handle_id)
        if notice_id is not None:
            deliver_emission(self, handle_id, emission_id=notice_id)
        return deliver_emission(self, handle_id)
    except Exception as exc:
        # Terminal observers are best-effort, so record the failure here before
        # the original observer dispatcher contains it. QUEUED remains durable.
        logging.getLogger(__name__).exception('QQ terminal delivery interrupted: %s', handle_id)
        self.store.runtime_event(handle_id, 'runtime.delivery_anomaly', 'qq-delivery', {
            'code': 'QQ_TERMINAL_DELIVERY_INTERRUPTED', 'severity': 'warning',
            'error_type': type(exc).__name__, 'error_code': getattr(exc, 'code', None),
            'recovery': 'queued_only_original_owner'})
        raise


def recover_queued(surface, *, stop_event=None):
    """Retry only unclaimed final emissions through the existing send owner."""
    if stop_event is not None and stop_event.is_set():
        return {'state': 'stopped', 'examined': 0}
    stopped = getattr(surface, '_activation_stopped', None)
    if stopped is not None and stopped.is_set():
        return {'state': 'stopped', 'examined': 0}
    from .runtime_failure_notice import recover_missing
    recover_missing(surface, stop_event=stop_event)
    with surface.store.connect() as db:
        rows = db.execute("SELECT d.handle_id,d.endpoint_id,d.plan_json,e.configuration_json,t.state transport_state,"
            "NULL emission_id,d.created_at AS queued_at "
            "FROM qq_runtime_deliveries d JOIN operations o ON o.handle_id=d.handle_id "
            "JOIN endpoints e ON e.endpoint_id=d.endpoint_id "
            "LEFT JOIN qq_transport_state t ON t.endpoint_id=d.endpoint_id "
            "WHERE d.status='QUEUED' AND o.status='completed' AND e.status='PUBLISHED' "
            "UNION ALL SELECT d.handle_id,d.endpoint_id,d.plan_json,e.configuration_json,t.state,"
            "d.feedback_id emission_id,d.created_at FROM qq_runtime_feedback d "
            "JOIN endpoints e ON e.endpoint_id=d.endpoint_id "
            "LEFT JOIN qq_transport_state t ON t.endpoint_id=d.endpoint_id "
            "WHERE d.status='QUEUED' AND (d.error_code='MODEL_BALANCE_EXHAUSTED' "
            "OR d.stage='runtime.failure_notice') AND e.status='PUBLISHED' "
            "ORDER BY queued_at").fetchall()
    retry = getattr(surface, '_queued_delivery_retry', {})
    surface._queued_delivery_retry = retry
    current_handles = {row['emission_id'] or row['handle_id'] for row in rows}
    for old in set(retry) - current_handles:
        retry.pop(old, None)
    attempted = failed = 0
    for row in rows:
        if ((stop_event is not None and stop_event.is_set())
                or (stopped is not None and stopped.is_set())):
            break
        config = json.loads(row['configuration_json'] or '{}')
        if config.get('ingress_mode') == 'websocket' and row['transport_state'] != 'ACTIVE':
            continue
        if (json.loads(row['plan_json'] or '{}').get('balance_retry_not_before_unix') or 0) > time.time():
            continue
        handle = row['handle_id']
        retry_key = row['emission_id'] or handle
        attempts, due = retry.get(retry_key, (0, 0))
        if time.monotonic() < due:
            continue
        attempted += 1
        try:
            if row['emission_id']:
                deliver_emission(surface, handle, emission_id=row['emission_id'])
            else:
                surface.qq_auto_deliver_terminal(handle)
        except Exception:
            failed += 1  # Original wrapper retained the diagnostic; no lost queue slot.
        with surface.store.connect() as db:
            fresh = (db.execute('SELECT status FROM qq_runtime_feedback WHERE feedback_id=?', (row['emission_id'],)).fetchone()
                if row['emission_id'] else db.execute('SELECT status FROM qq_runtime_deliveries WHERE handle_id=?', (handle,)).fetchone())
        if fresh is not None and fresh['status'] == 'QUEUED':
            retry[retry_key] = (attempts + 1, time.monotonic() + min(30., 2. ** min(attempts + 1, 5)))
        else:
            retry.pop(retry_key, None)
    return {'state': 'degraded' if failed else 'ready', 'examined': len(rows), 'attempted': attempted}


def recover_native_projection(surface, connection, row, *, progress):
    """Rebuild conversation visibility from effect-owner evidence; never send."""
    plan = json.loads(row['plan_json'] or '{}')
    delivery_id = plan.get('delivery_id')
    context = plan.get('receipt_projection_context')
    if not delivery_id or not isinstance(context, dict):
        return False  # Legacy slots keep their conservative recovery contract.
    delivery = connection.execute('SELECT * FROM qq_deliveries WHERE delivery_id=? AND owner_scope=?',
        (delivery_id, row['owner_scope'])).fetchone()
    if delivery is None or delivery['source_ref'] != row['handle_id']:
        return False
    from src.application.shared.qq_worker import SupervisedQQProviderWorker
    records = SupervisedQQProviderWorker(surface.store,surface.control).delivery_observation(
        delivery_id,row['owner_scope'],connection=connection)['parts']
    messages, files, visible, artifacts = [], [], [], []
    unresolved = None
    rejected = False
    for record in records:
        material = json.loads(record['payload_ref'])
        if record['outcome'] == 'applied':
            visible.append(material['visible_text'])
            if record['external_message_id']:
                messages.append(record['external_message_id'])
            if record['external_file_id']:
                files.append(record['external_file_id'])
            for artifact_id in material['artifact_ids']:
                item = next((a for a in context.get('artifacts', []) if a['artifact_id'] == artifact_id), None)
                if item:
                    artifacts.append({key:item[key] for key in
                        ('artifact_ref','display_name','media_type','size','blob_hash')})
        elif record['outcome'] == 'unknown' or record['attempt_status'] in {'DISPATCHED', 'UNKNOWN'}:
            unresolved = {'index':record['part_index'],
                'kind':'file' if material['kind'] == 'native_file' else 'message'}
        elif record['outcome'] == 'confirmed_not_applied':
            rejected = True
    status = ('APPLIED' if records and len(visible) == len(records) else 'PARTIALLY_APPLIED' if visible
        else 'UNKNOWN' if unresolved else 'CONFIRMED_NOT_APPLIED' if rejected else 'CANCELLED')
    error = 'PROCESS_LOST_AFTER_DISPATCH_START' if unresolved else (
        'QQ_SEND_CONFIRMED_NOT_APPLIED' if rejected else None if status == 'APPLIED' else 'NATIVE_EMISSION_PROCESS_LOST')
    result = {**context['result'], 'delivery': {'status':status, 'delivery_id':delivery_id,
        'provider_message_ids':messages, 'provider_file_ids':files,
        **{key:context.get(key) for key in ('mentions','medium','reply_to_message_id','voice_artifact',
            'voice_fallback_error','voice_observability')},
        'artifacts':artifacts,'visible_output':''.join(visible) if visible else None,
        'acknowledged_part_count':len(visible),'unresolved_effect':unresolved is not None,
        'unresolved_part':unresolved,'error_code':error,'blind_retry':False}}
    table, key = ('qq_runtime_feedback','feedback_id') if progress else ('qq_runtime_deliveries','handle_id')
    connection.execute(f'UPDATE {table} SET status=?,provider_message_id=?,error_code=?,updated_at=? WHERE {key}=?',
        (status,json.dumps(messages),error,utc_now(),row[key]))
    if progress:
        connection.execute('UPDATE qq_runtime_feedback SET receipt_json=? WHERE feedback_id=?',
            (json.dumps(result,ensure_ascii=False),row[key]))
    else:
        operation = connection.execute('SELECT status,result_json FROM operations WHERE handle_id=? AND owner_scope=?',
            (row['handle_id'],row['owner_scope'])).fetchone()
        if operation and operation['status'] == context['operation_status']:
            current = json.loads(operation['result_json'] or '{}')
            same = (hashlib.sha256((operation['result_json'] or '').encode()).hexdigest() == context['operation_result_sha256']
                or (current.get('delivery') or {}).get('delivery_id') == delivery_id)
            if same:
                connection.execute('UPDATE operations SET result_json=?,updated_at=? WHERE handle_id=? AND result_json IS ?',
                    (json.dumps(result,ensure_ascii=False),utc_now(),row['handle_id'],operation['result_json']))
    project_patrol_delivery(surface, connection, row['handle_id'])
    _refund_unsent_projection(surface,row['handle_id'],
        emission_id=row['feedback_id'] if progress else None,connection=connection)
    return True


def _refund_unsent_projection(surface, handle_id, *, emission_id=None, connection=None):
    """Recheck the settled projection; this never sends or changes its outcome."""
    try:
        table, key, slot = (('qq_runtime_feedback','feedback_id',emission_id) if emission_id is not None
            else ('qq_runtime_deliveries','handle_id',handle_id))
        query='SELECT status,plan_json FROM ' + table + ' WHERE ' + key + '=? AND handle_id=?'
        if connection is None:
            with surface.store.connect() as db:
                row=db.execute(query,(slot,handle_id)).fetchone()
        else:
            row=connection.execute(query,(slot,handle_id)).fetchone()
        if row is None or row['status'] not in {'CANCELLED','CONFIRMED_NOT_APPLIED'}:
            return
        from .qq_participation_rate import release
        source=(json.loads(row['plan_json'] or '{}') or {}).get('source_handle_id')
        handles=[handle_id]
        if isinstance(source,str) and source and source != handle_id:
            handles.append(source)
        for original in handles:
            release(surface.store,original,connection=connection)
    except Exception:
        # Refund failures cannot erase an authoritative effect receipt or make
        # a confirmed no-send outcome look uncertain. The receipt stays retryable.
        logging.getLogger(__name__).exception('QQ unsent participation refund failed: %s',handle_id)


def deliver_emission(self, handle_id, *, emission_id=None):
    try:
        return _deliver_emission(self,handle_id,emission_id=emission_id)
    finally:
        # All original write contexts have exited, including early cancellations.
        _refund_unsent_projection(self,handle_id,emission_id=emission_id)


def _deliver_emission(self, handle_id, *, emission_id=None):
    """Adapt final/progress material to the shared QQ effect owner."""
    progress = emission_id is not None
    table, key, slot = ('qq_runtime_feedback', 'feedback_id', emission_id) if progress else ('qq_runtime_deliveries', 'handle_id', handle_id)
    result_column = 'd.result_json' if progress else 'o.result_json'
    with self.store.connect() as connection:
        found = connection.execute(
            f"SELECT d.*,o.status operation_status,{result_column} emission_result_json,i.payload_json,e.configuration_json "
            f"FROM {table} d JOIN operations o ON o.handle_id=d.handle_id "
            "LEFT JOIN qq_inbox i ON i.handle_id=d.handle_id JOIN endpoints e ON e.endpoint_id=d.endpoint_id "
            f"WHERE d.{key}=? AND d.handle_id=?", (slot, handle_id)).fetchone()
    if (found and not progress and found['status'] == 'DISABLED' and found['operation_status'] == 'completed'
            and found['group_id'] and found['archive_id']):
        from .conversation_memory import _offline_reply
        record = json.loads(found['emission_result_json'] or '{}')
        plan = json.loads(found['plan_json'] or '{}')
        if (_offline_reply(record) and not plan.get('source_handle_id')
                and (plan.get('archive_summary_inputs') or {}).get('target_kind') != 'multiple'
                and (plan.get('input_target') or {}).get('source_handle_id') in (None, handle_id)):
            self._update_archive_summary(found['archive_id'], {}, '', {}, source_handle_id=handle_id, enqueue_only=True)
        return
    if not found or found['status'] != 'QUEUED':
        return
    row = dict(found)
    # Resolve adapter policy outside the owner write transaction; the captured
    # native membership is revalidated transactionally below.
    with self.store.connect() as connection:
        endpoint_owner=connection.execute('SELECT owner_scope FROM endpoints WHERE endpoint_id=?',(row['endpoint_id'],)).fetchone()
        membership_snapshot=[dict(r) for r in connection.execute('SELECT * FROM group_memberships WHERE group_id=? ORDER BY principal_id',(str(row['group_id']),))]
    initial_binding=self._participation_binding(row['endpoint_id'],str(row['group_id']),endpoint_owner['owner_scope']) if endpoint_owner else None
    if not row['group_id'] and endpoint_owner:
        from .qq_private_binding import reply_binding
        with self.store.connect() as connection:
            initial_binding=reply_binding(connection,row['endpoint_id'],endpoint_owner['owner_scope'],row['user_id'])
    def eligible(connection):
        from .model_balance import is_abandoned
        if is_abandoned(connection, handle_id):
            return None
        operation = connection.execute('SELECT status,result_json FROM operations WHERE handle_id=? AND owner_scope=?',
            (handle_id,row['owner_scope'])).fetchone()
        if not operation:
            return None
        if progress:
            from .runtime_failure_notice import STAGE, valid_notice
            from .qq_progress_emission import valid_emission
            valid = valid_notice if row['stage'] == STAGE else valid_emission
            if not valid(self, connection, row):
                return None
        elif operation['status'] != 'completed' and not self.store.committed_incomplete_response(handle_id,row['owner_scope'],connection=connection):
            return None
        return operation
    def target_context(connection):
        checkpoint = connection.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
            (handle_id,row['owner_scope'])).fetchone()
        body = (json.loads(checkpoint['checkpoint_json']).get('body') or {}) if checkpoint else {}
        actor = Principal('qq-target-check','service','qq-target-check',row['owner_scope'],(),'',future(60))
        return actor,body
    def source_valid(connection, plan):
        endpoint = connection.execute('SELECT owner_scope,configuration_json FROM endpoints WHERE endpoint_id=?', (row['endpoint_id'],)).fetchone()
        try:
            source = source_receipt(self,connection,handle_id)
        except InteractionValidationError:
            # Revocation invalidates an existing queue slot; it is not a retryable
            # transport failure and must settle through the original queue owner.
            return False
        if (not endpoint or not source or source['owner_scope'] != row['owner_scope']
                or source['endpoint_id'] != row['endpoint_id']
                or source['handle_id'] != plan.get('source_handle_id', handle_id)
                or json.loads(source['payload_json']).get('recalled') is True):
            return False
        if row['payload_json'] is None:
            row['payload_json'] = source['payload_json']
        if plan.get('repeat_plus_one') is True:
            # Source identity/hash are checked above by the original claim bridge.
            # Only this actual delivery handle is excluded from the group timeline.
            repeat = self._qq_repeat_material(source, json.loads(source['payload_json']),
                exclude_delivery_handle=handle_id, connection=connection)
            if repeat is None or repeat['output'] != json.loads(operation['result_json'] or '{}').get('output'):
                return False
        if json.loads(endpoint['configuration_json']).get('outbound_enabled') is not True:
            return False
        raw_source = json.loads(source['payload_json'])
        if raw_source.get('post_type') == 'internal_event' and raw_source.get('notice_type') == 'archive_funding_update':
            from .funding_update_events import event_for
            if event_for(connection, source) is None:
                return False  # Current accounting switch/binding remains a physical-send fence.
        if raw_source.get('message_type') == 'private' and row['group_id']:
            return False  # Never dispatch a legacy misrouted private intent to a group.
        if not row['group_id']:
            from .qq_private_binding import reply_binding
            payload=json.loads(source['payload_json'])
            sender=str(payload.get('user_id') or (payload.get('sender') or {}).get('user_id') or '')
            current_binding=reply_binding(connection,row['endpoint_id'],endpoint['owner_scope'],sender)
            if (payload.get('group_id') or sender!=row['user_id'] or current_binding!=initial_binding
                    or not current_binding or current_binding.get('active_archive_id')!=row['archive_id']):
                return False
        memberships=[dict(r) for r in connection.execute('SELECT * FROM group_memberships WHERE group_id=? ORDER BY principal_id',(str(row['group_id']),))]
        if memberships != membership_snapshot or not initial_binding or initial_binding.get('active_archive_id') != row['archive_id']:
            return False
        actor,body=target_context(connection)
        if plan.get('artifact_source_context'):
            from .qq_artifact_sources import quoted_output_sources
            if plan['artifact_source_context'] != quoted_output_sources(self.store, actor, handle_id, body,
                    connection=connection):
                return False
        return plan.get('input_target') is None or self._qq_delivery_target_valid(connection,actor,handle_id,body,plan['input_target'])
    def cancel(code, canceled_result=None):
        with self.store._write_lock,self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute(f"UPDATE {table} SET status='CANCELLED',error_code=?,updated_at=? WHERE {key}=? AND status IN ('QUEUED','DISPATCHING')",(code,utc_now(),slot))
            if canceled_result is not None and not progress:
                connection.execute('UPDATE operations SET result_json=?,updated_at=? WHERE handle_id=? AND status=? AND result_json IS ?',
                    (json.dumps(canceled_result,ensure_ascii=False),utc_now(),handle_id,operation['status'],committed_result_json))
            if not progress:
                project_patrol_delivery(self, connection, handle_id)
    with self.store._write_lock,self.store.connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        operation=eligible(connection)
        if operation is None:
            if progress:
                connection.execute("UPDATE qq_runtime_feedback SET status='CANCELLED',error_code='STALE_EMISSION_FENCE',updated_at=? WHERE feedback_id=? AND status='QUEUED'", (utc_now(),slot))
            return
        nonfulfillment_response=operation['status'] in {'partial','unknown'}
        committed_result_json=operation['result_json']
        fresh=connection.execute(f'SELECT * FROM {table} WHERE {key}=?', (slot,)).fetchone()
        if not fresh or fresh['status'] != 'QUEUED':
            return
        plan=json.loads(fresh['plan_json'] or '{}')
        if not source_valid(connection,plan):
            code='REPEAT_SOURCE_NO_LONGER_MATCHES' if plan.get('repeat_plus_one') else 'STALE_EFFECTIVE_INPUT_TARGET'
            connection.execute(f"UPDATE {table} SET status='CANCELLED',error_code=?,updated_at=? WHERE {key}=? AND status='QUEUED'",(code,utc_now(),slot))
            if not progress and plan.get('repeat_plus_one'):
                cancelled_result=json.loads(committed_result_json or '{}')
                cancelled_result['delivery']={'status':'skipped','reason':'repeat_source_no_longer_matches','blind_retry':False}
                connection.execute('UPDATE operations SET result_json=? WHERE handle_id=? AND status=? AND result_json IS ?',
                    (json.dumps(cancelled_result,ensure_ascii=False),handle_id,operation['status'],committed_result_json))
            if not progress:
                project_patrol_delivery(self, connection, handle_id)
            return
        if (plan.get('balance_retry_not_before_unix') or 0) > time.time():
            return  # Persisted dependency wait also survives a surface restart.
        peer=participating_peer(connection,plan.get('source_handle_id',handle_id)) if plan.get('patrol_action') in {'REPLY','REPEAT_PLUS_ONE'} else None
        if peer:
            connection.execute(f"UPDATE {table} SET status='CANCELLED',error_code=?,updated_at=? WHERE {key}=? AND status='QUEUED'",('REPEAT_RUN_ALREADY_PARTICIPATED',utc_now(),slot))
            if not progress:
                cancelled_result=json.loads(committed_result_json or '{}')
                cancelled_result['delivery']={'status':'skipped','reason':'repeat_run_already_participated','participation_peer':peer,'blind_retry':False}
                connection.execute('UPDATE operations SET result_json=?,updated_at=? WHERE handle_id=? AND status=? AND result_json IS ?',
                    (json.dumps(cancelled_result,ensure_ascii=False),utc_now(),handle_id,operation['status'],committed_result_json))
            if not progress:
                project_patrol_delivery(self, connection, handle_id)
            return
        claimed=connection.execute(f"UPDATE {table} SET status='DISPATCHING',updated_at=? WHERE {key}=? AND status='QUEUED'",(utc_now(),slot)).rowcount
    if claimed != 1:
        return
    result=json.loads((row['emission_result_json'] if progress else committed_result_json) or '{}')
    payload=json.loads(row['payload_json'] or '{}')
    output=result.get('output')
    if not isinstance(output,str) or not output:
        cancel('NO_VALIDATED_TEXT')
        return
    # Last durable boundary before a native QQ effect.  This reuses the R3
    # identity contract so compatibility, force-pass and recovery paths cannot
    # dispatch a provider/model self-description accepted by an older renderer.
    from .qq_content_realization import identity_conflict
    if identity_conflict(output):
        rejected = {**result, 'output': output,
                    'delivery': {'status': 'skipped', 'reason': 'persona_identity_conflict',
                                 'error_code': 'QQ_PERSONA_IDENTITY_CONFLICT',
                                 'blind_retry': False}}
        cancel('QQ_PERSONA_IDENTITY_CONFLICT', rejected)
        return
    def before_send(connection=None):
        if connection is None:
            with self.store._write_lock,self.store.connect() as tx:
                tx.execute('BEGIN IMMEDIATE')
                return before_send(tx)
        current=connection.execute(f'SELECT status FROM {table} WHERE {key}=?',(slot,)).fetchone()
        return bool(current and current['status']=='DISPATCHING' and eligible(connection) is not None and source_valid(connection,plan))
    mentions = [str(value) for value in plan.get("mention_targets", [])]
    from .qq_inbound_content import event_context
    notice_source = event_context(payload) is not None or payload.get("post_type") not in {None, "message"}
    quote_incoming = plan.get("reply_to_message_id") is not None and not notice_source
    segments: list[dict[str, Any]] = []
    if quote_incoming:
        segments.append({"type": "reply", "data": {"id": str(plan["reply_to_message_id"])}})
    for target in mentions:
        segments.extend([{"type": "at", "data": {"qq": target}},
                         {"type": "text", "data": {"text": " "}}])
    from .qq_reply_policy import require_text_bound, text_limit, reply_policy, validate_segments, effective_reply_configuration
    configuration = effective_reply_configuration(self.store, json.loads(row["configuration_json"] or "{}"))
    limit = text_limit(configuration)
    planned_artifacts = [item for item in plan.get("artifacts") or []
                         if isinstance(item, dict)]
    provider_artifacts: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    provider_ids: list[str] = []
    provider_file_ids: list[str] = []
    delivered_artifacts: list[dict[str, Any]] = []
    visible_parts: list[str] = []
    current_external_part = None
    delivery_id = None
    medium, voice_artifact, voice_error, voice_observability = "text", None, None, None
    try:
        text_parts = plan.get('text_parts') or [output]
        validate_segments(output, text_parts, reply_policy(configuration))
        segment_proof = plan.get('message_segments')
        if segment_proof is not None:
            from .qq_final_utterance import sha
            if (segment_proof.get('text_sha256') != sha(output)
                    or segment_proof.get('segments') != text_parts
                    or segment_proof.get('segments_sha256') != sha(text_parts)
                    or segment_proof.get('policy_sha256') != sha(segment_proof.get('policy'))):
                raise DomainFault(409, 'QQ_MESSAGE_SEGMENTS_INVALID', 'delivery', 'Frozen message boundaries changed')
        elif len(text_parts) != 1:
            raise DomainFault(409, 'QQ_MESSAGE_SEGMENTS_INVALID', 'delivery', 'Multiple messages lack renderer acceptance')
        provider_artifacts = [self._qq_provider_artifact(row["owner_scope"], item)
                              for item in planned_artifacts]
        images = [item for item in provider_artifacts
                  if str(item["media_type"]).lower().startswith("image/")]
        files = [item for item in provider_artifacts if item not in images]
        original_output = output
        text_file_artifacts = list(files)
        for item in files:
            ref = str(item["artifact_ref"])
            output = re.sub(r"!\[[^\]]*\]\(" + re.escape(ref) + r"\)",
                            str(item["display_name"]), output)
            output = output.replace(ref, str(item["display_name"]))
        try:
            incoming, _, _ = self._message_parts(payload, str(payload.get('self_id') or ''))
            incoming = plan.get('voice_user_request', incoming)
            use_voice, voice_parameters = ((False, {}) if plan.get("repeat_plus_one") is True or result.get("uncertainty_response")
                                           or progress and row['stage'] == 'runtime.failure_notice'
                                           else self._persona_voice(str(row["archive_id"]), output, incoming, provider_artifacts,
                                                                    handle_id, row['owner_scope']))
        except Exception as exc:
            if isinstance(exc, DomainFault) and exc.code == 'MODEL_BALANCE_EXHAUSTED':
                from .model_balance import retry_delay
                # Voice selection precedes native delivery acceptance and every
                # external effect. Requeue only this unchanged, clean claim.
                with self.store._write_lock, self.store.connect() as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    current = connection.execute(f'SELECT * FROM {table} WHERE {key}=?', (slot,)).fetchone()
                    if (current is None or current['status'] != 'DISPATCHING'
                            or current['plan_json'] != fresh['plan_json']):
                        return  # Another owner changed the slot; never overwrite it.
                    if plan.get('delivery_id'):
                        if not recover_native_projection(self, connection, current, progress=progress):
                            connection.execute(f"UPDATE {table} SET status='UNKNOWN',error_code=?,updated_at=? WHERE {key}=? AND status='DISPATCHING'",
                                ('NATIVE_DELIVERY_REQUIRES_RECONCILIATION', utc_now(), slot))
                    elif (delivery_id is None and current_external_part is None and before_send(connection)):
                        waiting_plan = {**plan, 'balance_retry_not_before_unix': time.time() + retry_delay(exc.details)}
                        connection.execute(f"UPDATE {table} SET status='QUEUED',plan_json=?,error_code=?,updated_at=? "
                            f"WHERE {key}=? AND status='DISPATCHING' AND plan_json IS ?",
                            (json.dumps(waiting_plan, ensure_ascii=False), exc.code, utc_now(), slot, fresh['plan_json']))
                    else:
                        # No native send was accepted. A recall/stop that raced
                        # voice selection cancels this clean claim, not UNKNOWN.
                        connection.execute(f"UPDATE {table} SET status='CANCELLED',error_code=?,updated_at=? WHERE {key}=? AND status='DISPATCHING'",
                            ('STALE_EFFECTIVE_INPUT_TARGET', utc_now(), slot))
                        if not progress:
                            project_patrol_delivery(self, connection, handle_id)
                return
            use_voice, voice_parameters = False, {}
            voice_error = type(exc).__name__
        voice_path = None
        if use_voice:
            try:
                existing_audio = next((a for a in files if a['artifact_ref'] == voice_parameters.get('_audio_artifact_ref')
                                       and str(a['media_type']).startswith('audio/')), None)
                if existing_audio is not None:
                    from .speech.binding import verify_persona_audio
                    verify_persona_audio(self.store, existing_audio['artifact_ref'], voice_parameters)
                    voice_artifact, voice_path = existing_audio['artifact_ref'], existing_audio['provider_safe_ref']
                    voice_observability = {'reused_audio_artifact': True}
                    files.remove(existing_audio)
                else:
                    speech_output = output
                    if plan.get('inline_mentions'):
                        from .qq_addressing_material import text_segments
                        names = {item['qq']: (item.get('names') or [item['qq']])[0]
                            for item in (plan.get('addressing_decision') or {}).get('candidate_proofs', [])}
                        speech_output = ''.join(part['data']['text'] if part['type']=='text'
                            else names.get(part['data']['qq'], part['data']['qq'])
                            for part in text_segments(original_output, plan['inline_mentions']))
                        for item in text_file_artifacts:
                            speech_output = speech_output.replace(item['artifact_ref'], item['display_name'])
                    voice_artifact, voice_path, voice_observability = self._synthesize_persona_voice(
                        row["owner_scope"], voice_parameters, speech_output)
                medium = "voice"
            except Exception as exc:
                voice_error = type(exc).__name__
                if (self.persona_experience is not None
                        and not nonfulfillment_response and segment_proof is None):
                    original_output = self.persona_experience.voice_fallback(original_output, voice_parameters)
                    output = self.persona_experience.voice_fallback(output, voice_parameters)
                    result["output"] = output
        # QQ voice replies must not carry a reply/quote segment.  NapCat can
        # send that combination, but it produces an awkward quoted voice
        # message in the client.  Keep any LLM-selected mentions intact.
        voice_segments = [segment for segment in segments if segment.get("type") != "reply"]
        if plan.get("repeat_plus_one") is True:
            image_by_ref = {item["artifact_ref"]: item for item in images}
            outgoing = []
            for message in plan["messages"]:
                current, image_ids = [], []
                for part in message:
                    if part["type"] == "image":
                        item = image_by_ref[part["data"]["artifact_ref"]]
                        data = {"file": item["provider_safe_ref"]}
                        if "sub_type" in part["data"]:
                            data["sub_type"] = part["data"]["sub_type"]
                        current.append({"type": "image", "data": data})
                        image_ids.append(item["artifact_id"])
                    else:
                        current.append(part)
                outgoing.append((current, self._repeat_visible_text(message), image_ids))
        elif voice_path:
            outgoing = [(voice_segments + [{"type": "record", "data": {"file": voice_path}}],
                         output, [voice_artifact.removeprefix('artifact:')])]
            if images:
                outgoing.extend(self._qq_mixed_output_messages("", [], images, limit))
        else:
            inline_mentions = plan.get('inline_mentions') or []
            inline_targets = {item['qq'] for item in inline_mentions}
            # Prefix spacing is incidental; removing only duplicate native at
            # preserves the exact accepted body and its selected inline slots.
            prefix = [part for part in segments if part['type'] == 'reply']
            for qq in mentions:
                if qq not in inline_targets:
                    prefix.extend([{'type':'at','data':{'qq':qq}}, {'type':'text','data':{'text':' '}}])
            outgoing = self._qq_mixed_output_messages(original_output, prefix, images, limit,
                inline_mentions=inline_mentions, file_artifacts=text_file_artifacts,
                **({'text_parts': text_parts} if segment_proof else {}))
        for current, _, _ in outgoing:
            if notice_source:
                current[:] = [part for part in current if part.get('type') != 'reply']
            require_text_bound(current, limit)
        if not before_send():
            result["delivery"] = {"status": "skipped", "reason": "stale_emission_fence", "blind_retry": False}
            cancel('STALE_EMISSION_FENCE', result)
            return
        from src.application.shared.qq_delivery import QQDeliveryApplication
        from src.application.shared.qq_native_delivery import (NativeQQAuthorization,
            NativeOneBotProvider, QQMaterializedPart)
        from src.application.shared.qq_worker import SupervisedQQProviderWorker
        actor=Principal('qq-delivery','service','qq-delivery',row['owner_scope'],(),'',future(60))
        from .qq_conversation_route import private_origin
        with self.store.connect() as route_connection:
            route_source = source_receipt(self, route_connection, handle_id)
        origin = private_origin(json.loads(route_source['payload_json'])) if route_source and not row['group_id'] else None
        authorization=NativeQQAuthorization(self.store,row['owner_scope'],handle_id,
            str(slot)+':'+str(plan.get('segments_hash')),row['endpoint_id'],str(row['group_id'] or ''),before_send,
            user_id=str(row['user_id']) if not row['group_id'] else None, private_origin_group_id=origin)
        interval = float((segment_proof or {}).get('policy', {}).get('interval_seconds', 0))
        material=tuple(QQMaterializedPart.message(current,visible,image_ids,private_origin_group_id=origin,
            **({'delay_before_seconds': interval} if index and interval else {}))
            for index,(current,visible,image_ids) in enumerate(outgoing))+tuple(QQMaterializedPart.file(item) for item in files)
        projection_context={'result':result,'operation_status':operation['status'],
            'operation_result_sha256':hashlib.sha256((committed_result_json or '').encode()).hexdigest(),
            'mentions':mentions,'medium':('mixed' if (images or files) and (output or voice_path) else medium),
            'reply_to_message_id':str(plan['reply_to_message_id']) if medium!='voice' and quote_incoming else None,
            'voice_artifact':voice_artifact,'voice_fallback_error':voice_error,'voice_observability':voice_observability,
            'artifacts':provider_artifacts}
        def link_projection(connection,delivery_id):
            projection=json.loads(connection.execute(f'SELECT plan_json FROM {table} WHERE {key}=?',(slot,)).fetchone()[0])
            projection.update({'delivery_id':delivery_id,'receipt_projection_context':projection_context})
            if connection.execute(f"UPDATE {table} SET plan_json=? WHERE {key}=? AND status='DISPATCHING'",
                    (json.dumps(projection,ensure_ascii=False),slot)).rowcount!=1:
                raise DomainFault(409,'QQ_RESPONSE_OWNER_STALE','concurrency','QQ projection was superseded')
        delivery_id=QQDeliveryApplication(self.store,self.control).accept_native(actor,authorization,material,project=link_projection)
        observed=SupervisedQQProviderWorker(self.store,self.control,authorization=authorization).run_delivery(
            actor,delivery_id,'dispatch',NativeOneBotProvider(self),stop_on_unresolved=True)
        error=observed['error_code']
        for record in observed['parts']:
            protected=json.loads(record['payload_ref'])
            if record['outcome']=='applied':
                visible_parts.append(protected['visible_text'])
                if record['external_message_id']:
                    provider_ids.append(record['external_message_id'])
                if record['external_file_id']:
                    provider_file_ids.append(record['external_file_id'])
                for artifact_id in protected['artifact_ids']:
                    item=next((candidate for candidate in provider_artifacts if candidate['artifact_id']==artifact_id),None)
                    if item is not None:
                        delivered_artifacts.append({key:item[key] for key in
                            ('artifact_ref','display_name','media_type','size','blob_hash')})
            elif record['outcome']=='unknown':
                current_external_part={'index':record['part_index'],
                    'kind':'file' if protected['kind']=='native_file' else 'message'}
        if images or files:
            medium = 'mixed' if output or voice_path else ('image' if images and not files else 'file')
        if error:
            status=('PARTIALLY_APPLIED' if visible_parts else 'UNKNOWN' if current_external_part is not None
                else 'CONFIRMED_NOT_APPLIED' if error=='QQ_SEND_CONFIRMED_NOT_APPLIED' else 'CANCELLED')
        else:
            status='APPLIED'
    except DomainFault as exc:
        status = ("PARTIALLY_APPLIED" if visible_parts else
                  "CANCELLED" if exc.code == "QQ_EMISSION_FENCED_BEFORE_PART" else
                  "CONFIRMED_NOT_APPLIED" if exc.code in {"QQ_SEND_CONFIRMED_NOT_APPLIED", "QQ_REPLY_TEXT_TOO_LONG"} else "UNKNOWN")
        error = exc.code
    except Exception as exc:
        status, error = ("PARTIALLY_APPLIED" if visible_parts else "UNKNOWN"), type(exc).__name__
    result["delivery"] = {"status": status, "delivery_id":delivery_id, "provider_message_ids": provider_ids,
                          "provider_file_ids": provider_file_ids,
                          "mentions": mentions, "medium": medium,
                          "reply_to_message_id": (str(plan["reply_to_message_id"])
                                                  if medium != "voice" and quote_incoming else None),
                          "voice_artifact": voice_artifact, "voice_fallback_error": voice_error,
                          "voice_observability": voice_observability,
                          "artifacts": delivered_artifacts,
                          "visible_output": "".join(visible_parts) if visible_parts else None,
                          "acknowledged_part_count": len(visible_parts),
                          "unresolved_effect": current_external_part is not None and error != 'QQ_SEND_CONFIRMED_NOT_APPLIED',
                          "unresolved_part": current_external_part if error != 'QQ_SEND_CONFIRMED_NOT_APPLIED' else None,
                          "error_code": error,
                          "blind_retry": False}
    with self.store._write_lock, self.store.connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        now = utc_now()
        settle_where = "(status='DISPATCHING' OR (status IN ('UNKNOWN','PARTIALLY_APPLIED') AND error_code='PROCESS_LOST_AFTER_DISPATCH_START'))" if progress else "status='DISPATCHING'"
        settled = connection.execute(
            f"UPDATE {table} SET status=?,mention_json=?,provider_message_id=?,error_code=?,updated_at=? WHERE {key}=? AND {settle_where}",
            (status,json.dumps(mentions),json.dumps(provider_ids),error,now,slot)).rowcount
        if progress and settled != 1:
            return
        if progress:
            connection.execute('UPDATE qq_runtime_feedback SET receipt_json=? WHERE feedback_id=?',
                (json.dumps(result,ensure_ascii=False),slot))
            event = ('qq.runtime_failure_notice_observed' if row['stage'] == 'runtime.failure_notice'
                     else 'qq.progress_emission_observed')
            self.store._append_event(connection,f'chain:{handle_id}',event,'qq-delivery',
                {'emission_id':slot,'status':status,'result':result},correlation_id=handle_id)
        else:
            # Late receipts never restore a superseded operation result.
            connection.execute('UPDATE operations SET result_json=?,updated_at=? WHERE handle_id=? AND status=? AND result_json IS ?',
                (json.dumps(result,ensure_ascii=False),now,handle_id,operation['status'],committed_result_json))
            project_patrol_delivery(self, connection, handle_id)
    if status in {'APPLIED','PARTIALLY_APPLIED'}:
        if progress and row['stage'] == 'runtime.failure_notice':
            return  # This system status is not task completion or new summary work.
        try:
            if progress:
                result={**result,'progress_emission_id':slot}
            if (plan.get('input_target') or {}).get('source_handle_id') is None:
                from .archive_warm_memory import enqueue_delivery_summary
                enqueue_delivery_summary(self, str(row['archive_id']),
                    source_handle_id=plan.get('source_handle_id',handle_id),
                    summary_inputs=plan.get('archive_summary_inputs'),
                    output=result['delivery'].get('visible_output') or output,
                    result=result, emission_key=('progress:' if progress else 'final:')+str(slot))
                return
            memory_payload=payload
            memory_source=handle_id
            if (plan.get('input_target') or {}).get('source_handle_id'):
                with self.store.connect() as connection:
                    source=connection.execute('SELECT payload_json FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                        (plan['input_target']['source_handle_id'],row['owner_scope'])).fetchone()
                if source is not None:
                    memory_payload=json.loads(source['payload_json'])
                    memory_source=plan['input_target']['source_handle_id']
            self._update_archive_summary(str(row['archive_id']),memory_payload,result['delivery'].get('visible_output') or output,result,
                                         source_handle_id=memory_source,enqueue_only=True)
        except Exception as exc:
            _log_runtime_failure('QQ_DELIVERY_MEMORY_UPDATE_FAILED', exc,
                logger_name=__name__, handle_id=handle_id, owner_scope=row['owner_scope'],
                phase='progress_memory' if progress else 'final_memory')
