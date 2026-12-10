"""Operation-bound read orchestration over existing Runtime and input owners.

No task, provider, network, result storage or scheduler is owned here.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import sqlite3
import json
import time
import uuid

from .domain import DomainFault

def _participation_source_context(messages, handle_id, handoff_catalog_ref=None):
    """Private source view of one actual owner-issued model request."""
    expected = {'operation:' + handle_id + ':participation-inputs'}
    if handoff_catalog_ref is not None:
        expected.add('r2-catalog:' + handoff_catalog_ref + ':aligned-inputs')
    matched = []
    for message in messages:
        marker = message.get('_context_source') or {}
        if marker.get('kind') != 'current_task_inputs' or marker.get('source_ref') not in expected:
            continue
        try:
            payload = json.loads(message.get('content', ''))
        except (TypeError, ValueError):
            return None
        if (not isinstance(payload, dict) or not isinstance(payload.get('conversation_timeline'), list)
                or not isinstance(payload.get('message'), str)):
            return None
        matched.append((marker['source_ref'], payload))
    if len(matched) != 1:
        return None
    source_ref, payload = matched[0]
    current_text = payload['message']
    effective = payload.get('effective_task_inputs')
    if effective is not None:
        if not isinstance(effective, dict) or not isinstance(effective.get('accepted_inputs'), list):
            return None
        focus_id = effective.get('focus_source_id')
        focused = [item for item in [effective.get('root_input'), *effective['accepted_inputs']]
                   if isinstance(item, dict) and focus_id and item.get('source_handle_id') == focus_id]
        if len(focused) != 1 or not isinstance(focused[0].get('authored_text'), str):
            return None
        current_text = focused[0]['authored_text']
    fragments = {}
    for item in payload['conversation_timeline']:
        if not isinstance(item, dict) or item.get('speaker') != 'bot':
            continue
        source = str(item.get('source_handle_id') or '')
        if source:
            fragments.setdefault(source, []).append(str(item.get('text') or ''))
    targets = [handle_id]
    if isinstance(effective, dict):
        targets = [item['source_handle_id'] for item in [effective.get('root_input'), *effective['accepted_inputs']]
                   if isinstance(item, dict) and isinstance(item.get('source_handle_id'), str)]
    native_self_invite = bool(payload.get('bot_identity') and str(payload['bot_identity']) in
        [str(x) for x in (payload.get('current_message_addressing') or {}).get('addressed_to', [])])
    return {'native_self_invite': native_self_invite, 'source_ref': source_ref, 'self_fragments': fragments, 'current_text': current_text,
            'act_target_source_ids': list(dict.fromkeys(targets))}


def _indexed_participation_messages(messages, handle_id, handoff_catalog_ref=None):
    """Expose exact selectable SELF IDs from this request, including refreshes.

    Work on a copy: the freshness owner still matches its original payload.
    This index adds no observations, sources, or adoption authority.
    """
    context = _participation_source_context(messages, handle_id, handoff_catalog_ref)
    if context is None:
        return messages
    result = deepcopy(messages)
    for message in result:
        marker = message.get('_context_source') or {}
        if marker.get('kind') == 'current_task_inputs' and marker.get('source_ref') == context['source_ref']:
            payload = json.loads(message['content'])
            # Empty/nontext delivery rows cannot supply a nonblank quotation.
            # Expose exact existing text, rather than inviting a guess from an ID.
            quotable = {source: [text for text in fragments if text.strip()]
                        for source, fragments in context['self_fragments'].items()
                        if any(text.strip() for text in fragments)}
            payload['self_quote_source_ids'] = list(quotable)
            payload['self_quote_fragments'] = quotable
            payload['act_target_source_ids'] = context['act_target_source_ids']
            payload['act_target_instruction'] = 'Copy targets from these original current/accepted source IDs. SELF quote IDs and history IDs are not current act targets. Additional observations require the original explicit adoption process; this index grants no authority.'
            # Only structural JSON whitespace changes. All source text, fields,
            # attribution and freshness-owner bytes in the input remain intact.
            message['content'] = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return result


def _bind_participation_source_context(response, messages, handle_id, handoff_catalog_ref=None):
    # Overwrite any same-named provider metadata; content cannot assert provenance.
    if isinstance(response, dict):
        return {**response, '_r2_participation_sources': _participation_source_context(messages, handle_id, handoff_catalog_ref)}
    return response


READ_TOOLS = frozenset({"memory.retrieve", "retrieval.domain_query", "web.search", "network.fetch", "tool.result.read"})

FINAL_DECISION_INSTRUCTION = (
    "This is the final preparation decision slot; its read budget has ended. No further tool calls are available in this preparation phase. "
    "This phase limit does not remove the original execution owner's capabilities for subsequently admitted work. "
    "Using only the observations already provided, return one complete JSON object under the original "
    "decision and handoff schemas. Preserve their source and authority constraints. Do not invent facts, "
    "evidence references, or a handoff; omit unsupported evidence. Do not output commentary or tool calls."
)


def _final_protocol_diagnostic(response, options):
    """Describe protocol faults without recovering decisions or disclosing text."""
    content = response.get("content")
    calls = response.get("tool_calls") or []
    finish = response.get("finish_reason")
    violations = []
    if content is None or (isinstance(content, str) and not content.strip()):
        violations.append("empty_content")
    if finish == "length":
        violations.append("truncated_output")
    if calls:
        violations.append("unexpected_tool_calls")
    if not violations:
        return None
    reasoning = response.get("reasoning_content")
    usage = response.get("usage") or {}
    completion = usage.get("completion_tokens") if isinstance(usage, dict) else None
    maximum = (options or {}).get("max_tokens")
    return {"stage": "preparation_final_decision", "violations": violations,
            "finish_reason": finish if finish in {"stop", "length", "tool_calls", "content_filter", None} else "other",
            "content_chars": len(content) if isinstance(content, str) else None,
            "tool_call_count": len(calls), "reasoning_chars": len(reasoning) if isinstance(reasoning, str) else 0,
            "completion_tokens": completion if isinstance(completion, int) and not isinstance(completion, bool) else None,
            "max_tokens": maximum if isinstance(maximum, int) and not isinstance(maximum, bool) else None,
            "decision_recovered": False, "extra_model_calls": 0}



def _repair_observation(response, feedback, *, snapshot, state, options,
                        call_wall_ms, feedback_branch):
    """Bounded private metadata for the original repair reservation transaction."""
    from .patrol_decision import parse_patrol_decision
    from .r2_handoff import parse_proposal
    def number(value):
        return value if type(value) is int and 0 <= value <= 2**63 - 1 else None
    code = feedback.get('code')
    code = code if type(code) is str and code in {'QQ_R2_DECISION_INVALID', 'R2_HANDOFF_FORMAT_INVALID'} else 'unclassified'
    branch = 'communication_applicability' if feedback_branch == 'communication_applicability' else 'unclassified'
    if branch == 'unclassified':
        try:
            decision, _ = parse_patrol_decision(response.get('content'), finish_reason=response.get('finish_reason'))
        except (ValueError, TypeError):
            branch = 'decision_json'
        else:
            if code == 'QQ_R2_DECISION_INVALID':
                branch = 'decision_contract'
            elif code == 'R2_HANDOFF_FORMAT_INVALID':
                try:
                    parse_proposal(decision.get('handoff') if isinstance(decision, dict) else None)
                except (ValueError, TypeError):
                    branch = 'handoff_schema'
                else:
                    branch = 'handoff_evidence'
    finish = response.get('finish_reason')
    content = response.get('content')
    calls = response.get('tool_calls') or []
    usage = response.get('usage') if isinstance(response.get('usage'), dict) else {}
    return {'diagnostic_version': 1, 'stage': 'preparation_repair_trigger',
        'snapshot': {key: number(snapshot.get(key)) for key in ('version', 'activation_epoch', 'model_input_seq')},
        'model_call_ordinal': number(state.get('model_calls')),
        'final_call_ordinal': number(state.get('final_calls')),
        'finish_reason': finish if finish in ('stop', 'length', 'tool_calls', 'content_filter', None) else 'other',
        'empty_content': content is None or (isinstance(content, str) and not content.strip()),
        'truncated_output': finish == 'length', 'has_tool_calls': bool(calls),
        'tool_call_count': len(calls) if isinstance(calls, (list, tuple)) else None,
        'feedback_code': code, 'feedback_branch': branch,
        'prompt_tokens': number(usage.get('prompt_tokens')),
        'completion_tokens': number(usage.get('completion_tokens')),
        'max_tokens': number((options or {}).get('max_tokens')),
        'call_wall_ms': number(call_wall_ms)}

def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _handoff_format_feedback(response, state, *, communication_message=None, validate_handoff=True, require_reply_handoff=False, execution_admission=True):
    """Only diagnose format/ref selection; the Store still owns admission."""
    from .patrol_decision import parse_patrol_decision
    from .r2_handoff import handoff_instruction, parse_proposal
    try:
        decision, _ = parse_patrol_decision(response.get('content'), finish_reason=response.get('finish_reason'))
    except (ValueError, TypeError):
        if communication_message is not None:
            return {'code': 'QQ_R2_DECISION_INVALID',
                    'reason': 'Preparation returned incomplete decision JSON; return one complete object. '
                              'REPLY, SILENT and REPEAT_PLUS_ONE remain available.',
                    'finish_reason': response.get('finish_reason')}
        return None
    if communication_message is not None:
        from .patrol_decision import decision_contract_error, decision_instruction
        source_context = response.get('_r2_participation_sources')
        if isinstance(decision, dict) and 'participation_basis' in decision and not isinstance(source_context, dict):
            error = 'participation_basis requires its actual owner-issued source context.'
        else:
            error=decision_contract_error(decision,communication_message=communication_message, execution_admission=execution_admission,
                require_reply_handoff=require_reply_handoff, require_participation_check=True,
                visible_self_fragments=(source_context or {}).get('self_fragments'),
                current_authored_text=(source_context or {}).get('current_text'),
                native_self_invite=(source_context or {}).get('native_self_invite', False))
        if error:
            feedback = {'code':'QQ_R2_DECISION_INVALID','reason':error,
                    'self_quote_source_ids': list((source_context or {}).get('self_fragments') or {}),
                    'act_target_source_ids': (source_context or {}).get('act_target_source_ids', []),
                    'handoff_contract': handoff_instruction(communication_message=communication_message, require_reply_handoff=require_reply_handoff) if require_reply_handoff else None,
                    'contract':decision_instruction(communication_message=communication_message,require_reply_handoff=require_reply_handoff, execution_admission=execution_admission)}
            from .patrol_decision import participation_repair_hint
            # Explain only the unchanged validator's first error. This does not
            # create a retry, choose an action or relax any source/route check.
            hint = participation_repair_hint(decision, contract_error=error,
                current_authored_text=(source_context or {}).get('current_text'),
                visible_self_fragments=(source_context or {}).get('self_fragments'))
            if hint is not None:
                feedback['repair_hint'] = hint
            return feedback
    if not validate_handoff:
        return None
    if not isinstance(decision, dict) or decision.get('action') != 'REPLY' or decision.get('handoff') is None:
        return None
    available = ['context-compaction:' + item['compaction_id'] for item in state.get('exchanges', [])]
    try:
        proposal = parse_proposal(decision['handoff'])
        if set(proposal['evidence_refs']) <= set(available):
            return None
        if not available:
            # A fresh aligned scope has no transferable read evidence. Let
            # the original owner reject old/foreign refs without reviving it.
            return None
        reason = 'Preparation evidence refs must come from prepared_evidence.source_ref, not result content source_ref.'
    except (ValueError, TypeError):
        reason = 'The handoff object does not match its exact typed schema.'
    return {'code': 'R2_HANDOFF_FORMAT_INVALID', 'reason': reason,
            'prepared_evidence_refs': available, 'contract': handoff_instruction(
                communication_message=communication_message, require_reply_handoff=require_reply_handoff)}


def _communication_applicability_feedback(runtime, principal, handle_id, response):
    """Diagnose against the original live checkpoint; admission remains its owner."""
    from .patrol_decision import parse_patrol_decision
    from .qq_communication import can_continue
    decision, _ = parse_patrol_decision(response.get('content'), finish_reason=response.get('finish_reason'))
    if not isinstance(decision, dict) or decision.get('action') != 'REPLY' or decision.get('communication') != {'kind': 'CONTINUE'}:
        return None
    interrupts = runtime.interrupt_service
    native = interrupts.communication_snapshot(principal, handle_id)
    allowed = can_continue(runtime.store, principal, native)
    if interrupts.communication_snapshot(principal, handle_id) != native:
        raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Communication applicability changed', retryable=True)
    if allowed:
        return None
    active = native.get('active')
    return {'code': 'QQ_R2_DECISION_INVALID',
            'reason': 'CONTINUE requires an original resumable SUSPENDED checkpoint. The current target cannot continue. Reconsider the communication decision using the existing source context; no input has been accepted by this diagnosis.',
            'active_phase': active['window']['phase'] if active else None,
            'contract': 'CONTINUE resumes a paused checkpoint. MAILBOX with APPEND, STEER or REPLACE submits new input to active PREPARING/DECIDING/EXECUTING work. Choose the semantically appropriate original route or SILENT; no automatic route substitution is performed.'}


def source_proof_payload(store,principal,source,connection):
    row=(connection.execute('SELECT payload_json FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
        (source,principal.owner_scope)).fetchone() if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_inbox'").fetchone() else None)
    if row is not None:return row[0]
    state = connection.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?',
                               (principal.owner_scope, source)).fetchone()
    window = (json.loads(state[0]).get('interrupt_runtime') or {}).get('input_lifecycle') if state else None
    if window and window['binding']['channel'] == 'web-local-agent' and window.get('accepted_source'):
        from .communication_sources import web_payload
        return web_payload(connection, principal.owner_scope, source, window)
    resolver=getattr(store,'preparation_context_source_proof',None)
    return resolver(source,connection=connection) if resolver is not None else None


def source_proofs(store, principal, handle_id, *, connection=None, source_scope=None):
    """Conservatively bind every visible native source, irrespective of query."""
    if connection is None:
        with store.connect() as db:
            db.execute("BEGIN")
            return source_proofs(store, principal, handle_id, connection=db, source_scope=source_scope)
    db = connection
    ids = {handle_id}
    rows = db.execute("SELECT payload_json FROM interrupt_queue WHERE owner_scope=? AND handle_id=?",
                      (principal.owner_scope, handle_id)).fetchall()
    for row in rows:
        ref = (json.loads(row[0]).get("native_observation") or {}).get("source_handle_id")
        if ref:
            ids.add(ref)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_followups'").fetchone():
        ids.update(row[0] for row in db.execute("SELECT followup_handle_id FROM qq_followups WHERE active_handle_id=? AND owner_scope=?",
                                              (handle_id, principal.owner_scope)).fetchall())
    if source_scope is not None:
        if handle_id not in source_scope or not set(source_scope) <= ids:
            raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Scoped preparation source changed")
        ids = set(source_scope)
    proofs = []
    for source in sorted(ids):
        material=source_proof_payload(store,principal,source,db)
        if material is None:
            raise DomainFault(409, 'ADVISORY_SOURCE_UNAVAILABLE', 'concurrency', 'Original preparation source is unavailable')
        proofs.append({"handle_id": source, "payload_sha256": _hash(material)})
    return proofs


def _handoff_owner_feedback(response, check):
    from .patrol_decision import parse_patrol_decision
    selected, _ = parse_patrol_decision(response.get('content'),finish_reason=response.get('finish_reason'))
    try:
        check(selected)
    except DomainFault as exc:
        if exc.code == 'R2_HANDOFF_INVALID':
            return {'code':'QQ_R2_DECISION_INVALID','owner_code':exc.code,'reason':str(exc),
                    'act_target_source_ids': (response.get('_r2_participation_sources') or {}).get('act_target_source_ids', []),
                    'instruction':'Correct only against the existing owner catalog and available evidence. Current/accepted target IDs are listed separately from SELF quotations and historical evidence. Do not invent targets, refs or authority.'}
        if exc.code != 'R2_HANDOFF_DEPENDENCY_UNADOPTED':
            raise  # Stale/recalled/foreign owners are not formatting errors.
    return None


def _trusted_audit_context(audit_context, *, principal, handle_id, snapshot):
    """Build R1 audit identity from the admitted owner and input window.

    Callers may provide descriptive audit fields, but ownership and group
    identity are derived from the native admission records for every model
    turn, including repairs and social refreshes.
    """
    context = dict(audit_context or {})
    context.update({"operation_id": handle_id, "stage": "preparation_advisory",
                    "activation_epoch": snapshot["activation_epoch"],
                    "owner_scope": principal.owner_scope})
    binding = snapshot.get("binding") or {}
    if isinstance(binding, dict):
        context["group_id"] = str(binding.get("group_id") or "")
    return context


def complete(runtime, messages, *, principal, handle_id, snapshot, timeout_seconds, options=None, audit_context=None,
             handoff_catalog_ref=None, social_refresh=None, handoff_owner_check=None, progress_time=False, execution_admission=True):
    service, store = runtime.interrupt_service, runtime.store
    measured_ms = {}
    def measured(name, function, *args, **kwargs):
        started = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            measured_ms[name] = measured_ms.get(name, 0.0) + (time.perf_counter() - started) * 1000
    context = measured('admission_context', store.operation_execution_context, principal.owner_scope, handle_id)
    if context is None or context.principal is None or context.activation_epoch != snapshot["activation_epoch"]:
        raise DomainFault(403, "ADVISORY_ADMISSION_REQUIRED", "authorization", "Read advisory needs exact preparation authority")
    trusted_audit_context = _trusted_audit_context(
        audit_context, principal=principal, handle_id=handle_id, snapshot=snapshot)
    # Caller identity and current capabilities are checked by the shared owner.
    operation_schemas = measured('tool_schema', runtime.dispatcher.schemas_for_operation, principal, handle_id)
    from src.application.context_assembler import sourced_message
    from src.adapters.sqlite.v5_runtime.composition import execution_policy
    from src.domain.agent_runtime import RuntimeMode
    execution_modes = {}
    for mode in (RuntimeMode.TASK, RuntimeMode.GOAL):
        policy = execution_policy(mode, handle_id)
        execution_modes[mode.value] = {
            'autonomous_work_required': policy['autonomous_work_required'],
            'required_evidence_kinds': sorted({kind for criterion in policy['criteria']
                                              for kind in criterion.required_evidence_kinds})}
    capability_facts = {
        'phase': 'preparation',
        'execution_mode_policy': execution_modes,
        'execution_mode_meaning': 'These are the original command-owner defaults if an execution proposal is admitted. '
            'TASK accepts actual execution work, not a more serious or detailed answer. Ordinary explanation and '
            'code examples may use a normal reply without execution_request. Do not invent execution work merely '
            'to satisfy a mode you selected; select the mode matching the work you actually accept. '
            'A later admitted contract and its revisions remain authoritative; this preview is not admission.', 
        'operation_tool_catalog': [schema['function']['name'] for schema in operation_schemas],
        'preparation_read_tools': [schema['function']['name'] for schema in operation_schemas
                                   if schema['function']['name'] in READ_TOOLS],
        'authority': 'Original dispatcher catalog for this admitted principal and operation; dispatch revalidates ownership, permissions and readiness.',
        'phase_boundary': 'The tools callable in this preparation request are only read lookups. '
            'They do not describe all tools available to the later execution phase. '
            'Judge an accepted execution request using the original operation catalog; do not infer '
            'that an execution tool is absent merely because it cannot be called during preparation. '
            'Catalog presence is not evidence that a tool has run or that a task has been admitted.'}
    if (snapshot.get('binding', {}).get('channel') == 'qq'
            and any(schema['function']['name'] == 'memory.retrieve' for schema in operation_schemas)):
        from .conversation_memory import QQ_MEMORY_RECALL_GUIDANCE
        capability_facts['historical_recall'] = {
            'tool': 'memory.retrieve',
            'guidance': QQ_MEMORY_RECALL_GUIDANCE,
            'browse_arguments': {'order': 'oldest', 'limit': 30},
            'scope_decision': 'A request to summarize remembered conversation or make a presentation '
                'may be accepted with its stated partial-memory scope. Do not turn absence of a '
                'formatted export or a short prompt window into a capability refusal. Preparation '
                'need not finish the research or browse every page before selecting the original '
                'execution route; the admitted execution can retrieve and produce the deliverable.'}
    messages = [*deepcopy(messages), sourced_message({'role':'system','content':json.dumps(
        {'preparation_execution_capabilities':capability_facts},ensure_ascii=False)},
        kind='capability_context',source_ref='operation:'+handle_id+':preparation-execution-capabilities',
        trust='platform_authority')]
    def current_scope():
        return (measured('scope_read', store.r2_handoff_read_scope, principal, handle_id, snapshot, handoff_catalog_ref, service)
                if handoff_catalog_ref is not None else None)
    scope = current_scope()
    proofs = measured('source_proofs', source_proofs, store, principal, handle_id, source_scope=scope)
    dependency = _hash({"messages": messages, "source_proofs": proofs, "model_input_seq": snapshot["model_input_seq"]})

    def progress(mutation=None):
        if current_scope() != scope or measured('source_proofs', source_proofs, store, principal, handle_id, source_scope=scope) != proofs:
            raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Advisory native source changed")
        def update(state):
            state["source_proofs"] = proofs
            state["snapshot"] = {key: snapshot[key] for key in ("version", "activation_epoch", "model_input_seq")}
            if mutation:
                if progress_time:
                    working = deepcopy(state)
                    working['deadline'] = float('inf')
                    mutation(working)
                    working['deadline'] = None
                    state.update(working)
                else:
                    mutation(state)
        value = None
        if mutation is None:
            value = measured('owner_progress', service.preparation_advisory_progress, principal, handle_id, snapshot, dependency,
                             None if progress_time else timeout_seconds, read_only=True)
        if value is None:
            value = measured('owner_progress', service.preparation_advisory_progress, principal, handle_id, snapshot, dependency,
                             None if progress_time else timeout_seconds, mutation=update)
        if progress_time:
            # Infinity is an in-process comparison convenience, never stored
            # or sent to a model. Durable policy is explicit and deadline=null.
            value['deadline'] = float('inf')
        return value

    state = progress()
    history = deepcopy(messages)
    initialize = getattr(social_refresh, 'initialize', None)
    if callable(initialize):
        initialized = measured('initial_social_refresh', initialize, history, (timeout_seconds if progress_time else max(0.0, state['deadline'] - time.time())))
        if initialized is not None:
            history, observation = initialized
            dependency = _hash({"messages": history, "source_proofs": proofs,
                                "model_input_seq": snapshot["model_input_seq"]})
            state = progress(lambda value: value.update(initial_advisor_refresh=observation))
    # The compaction/result owner holds raw evidence. Progress contains refs only.
    batches = {}
    read_facts=[]
    for ref in state.get("exchanges", []):
        with store.connect() as db:
            row = db.execute("SELECT call_json,result_json,projection_json FROM context_compactions "
                "WHERE compaction_id=? AND owner_scope=? AND handle_id=?",
                (ref["compaction_id"], principal.owner_scope, handle_id)).fetchone()
        if row is None:
            raise DomainFault(409, "ADVISORY_RESULT_UNAVAILABLE", "runtime", "Saved read observation is unavailable")
        call, result, projection = (json.loads(row[key]) for key in ("call_json", "result_json", "projection_json"))
        if projection.get("preparation_only", {}).get("dependency_sha256") != dependency or _hash(result) != ref["result_sha256"]:
            raise DomainFault(409, "ADVISORY_RESULT_UNAVAILABLE", "runtime", "Saved read observation changed")
        continuation = projection["preparation_only"].get("continuation") or {}
        batch = batches.setdefault(continuation.get("batch_id"), {"assistant": continuation.get("assistant"), "results": {}})
        batch["results"][call["id"]] = (call, result, projection)
    for batch in batches.values():
        if not isinstance(batch["assistant"], dict):
            raise DomainFault(409, "ADVISORY_RESULT_UNAVAILABLE", "runtime", "Saved provider continuation is unavailable")
        history.append(deepcopy(batch["assistant"]))
        for call in batch["assistant"].get("tool_calls", []):
            if call["id"] in batch["results"]:
                saved_projection=batch["results"][call["id"]][2]
                read_facts.append({'call_id':call['id'],'tool_id':saved_projection.get('canonical_tool_id') or saved_projection.get('tool_id')})
                _append_tool(history, *batch["results"][call["id"]], store, principal=principal, handle_id=handle_id)
            else:
                # A crash can commit only part of a read batch. Preserve the
                # provider transcript and let the model choose whether to retry.
                _append_tool(history, call, {"status": "failed", "content": {"error": {
                    "code": "ADVISORY_READ_INTERRUPTED", "message": "No committed observation exists for this call; it may be retried"}},
                    "side_effect_state": "NOT_DISPATCHED", "receipts": []}, {}, store)

    format_repair = False
    format_repair_origin = None
    social_history = None
    # Reads share a smaller deadline so the original final decision slot can
    # still select from committed observations. Never extend the owner deadline.
    final_reserve = min(8.0, max(0.0, float(timeout_seconds)) / 4)
    read_timed_out = False
    while True:
        state = progress()
        remaining = state["deadline"] - time.time()
        if remaining <= 0:
            raise DomainFault(504, "MODEL_TIMEOUT", "timeout", "Preparation advisory deadline exhausted", retryable=True)
        tool_view = getattr(runtime.dispatcher, 'tool_view_for_operation', None)
        availability = None
        if callable(tool_view):
            catalog, availability = measured('tool_schema', tool_view, principal, handle_id,
                stage='preparation_advisory')
            schemas = catalog.schemas
            enabled_ids = availability.enabled_tool_ids
        else:
            schemas = [schema for schema in measured('tool_schema', runtime.dispatcher.schemas_for_operation, principal, handle_id)
                       if schema['function']['name'] in READ_TOOLS]
            enabled_ids = [schema['function']['name'] for schema in schemas]
        enabled = bool(not format_repair and not read_timed_out and enabled_ids and (progress_time or state["model_calls"] < 4)
                       and (progress_time or state["tool_calls"] < 6) and remaining > final_reserve + 2)
        from .qq_simple_preparation import eligible as simple_eligible, direct_response, INSTRUCTION as simple_instruction, upgrade_options
        simple_pass = bool(progress_time and enabled and not state.get('simple_preparation_attempted')
                           and state['model_calls'] == 0 and state['final_calls'] == 0
                           and simple_eligible(history, handle_id, snapshot))
        def reserve_model(value):
            key = "model_calls" if enabled else "final_calls"
            if not progress_time and value[key] >= (4 if enabled else 1):
                raise DomainFault(504, "MODEL_TIMEOUT", "timeout", "Preparation advisory final decision budget exhausted", retryable=True)
            value[key] += 1
            if simple_pass:
                value['simple_preparation_attempted'] = True
        state = progress(reserve_model)
        call_remaining = (timeout_seconds if progress_time else
                          state["deadline"] - time.time() - (final_reserve if enabled else 0))
        if call_remaining <= 0:
            if enabled and state["deadline"] > time.time() and state["final_calls"] < 1:
                # Reservation itself can spend the remaining read window.
                # Keep its consumed slot, then recheck original guards before
                # using the still-available final decision time.
                read_timed_out = True
                continue
            raise DomainFault(504, "MODEL_TIMEOUT", "timeout", "Preparation advisory deadline exhausted", retryable=True)
        try:
            from .memory_context_refresh import refresh_memory_context_sources
            refresh_memory_context_sources(runtime.dispatcher,principal,handle_id,history,read_facts)
            call_history = history if enabled else [*history, {"role": "system", "content": FINAL_DECISION_INSTRUCTION}]
            # Preserve reasoning for exploratory reads. The existing final slot
            # must spend its remaining budget on complete QQ decision JSON.
            call_options = ({**(options or {}), 'thinking': 'disabled'}
                            if not enabled and not progress_time and snapshot.get('binding', {}).get('channel') == 'qq'
                            else options)
            call_history = measured('input_serialization', _indexed_participation_messages, call_history, handle_id, handoff_catalog_ref)
            if state.get('decision_protocol_feedback'):
                call_history = [*call_history, {'role': 'system', 'content': json.dumps({
                    'previous_decision_validation': state['decision_protocol_feedback'],
                    'instruction': 'An earlier proposal from this preparation owner was rejected and was NOT accepted. '
                        'Use this diagnostic only to avoid repeating its protocol defect. Decide from the current '
                        'source context, current owner catalogue and currently available evidence. No earlier '
                        'proposal, catalogue, source reference, participation choice or authority is carried forward '
                        'by this feedback. Return the applicable complete decision under the current contract.'}, ensure_ascii=False)}]
            if state.get('simple_preparation_feedback'):
                call_history = [*call_history, {'role': 'system', 'content': json.dumps({
                    'preparation_route_validation': state['simple_preparation_feedback'],
                    'instruction': 'The earlier lightweight proposal failed validation and was NOT accepted. Correct against the original source context and catalogue; preserve all available tools and original decision choices. Do not repeat a rejected reference or treat that proposal as fact.'}, ensure_ascii=False)}]
            # An escalation belongs to the durable preparation, not this
            # Python invocation. Reentry must not silently disable it.
            strength = state.get('preparation_reasoning_strength')
            if strength in {'high', 'max'}:
                call_options = {**(call_options or {}), 'thinking': strength}
            call_schemas = schemas if availability is not None or enabled else []
            if availability is not None:
                from .tool_availability import with_tool_availability
                if not enabled:
                    _, availability = measured('tool_schema', tool_view, principal, handle_id,
                        stage='preparation_advisory', all_disabled_reason='preparation_decision_only')
                call_history = with_tool_availability(call_history, availability, handle_id)
            if simple_pass:
                call_history = [*call_history, {'role': 'system', 'content': simple_instruction}]
            elif snapshot.get('binding', {}).get('channel') == 'qq':
                from .qq_simple_preparation import UPGRADE_INSTRUCTION
                call_history = [*call_history, {'role': 'system', 'content': UPGRADE_INSTRUCTION}]
            if simple_pass:
                call_options = {**(options or {}), 'thinking': 'low'}
            call_started = time.monotonic()
            response = measured('provider_calls', runtime.advisory_complete, call_history, call_schemas,
                timeout_seconds=call_remaining, options=call_options,
                audit_context=trusted_audit_context)
            response = _bind_participation_source_context(response, call_history, handle_id, handoff_catalog_ref)
            call_wall_ms = max(0, int((time.monotonic() - call_started) * 1000))
        except DomainFault as exc:
            if exc.code != "MODEL_TIMEOUT" or not enabled:
                raise
            # Check cancellation/source/lease before any fallback. A timed-out
            # response contributes no transcript or evidence; only prior reads
            # remain available to the same final decision owner.
            state = progress()
            if state["deadline"] <= time.time() or state["final_calls"] >= 1:
                raise
            read_timed_out = True
            continue
        try:
            state = progress((lambda value: value.pop('simple_preparation_feedback', None))
                             if state.get('simple_preparation_feedback') is not None else None)
        except DomainFault as exc:
            # The native +1 finalization owner must see an already selected
            # repeat even when its input window moved during the model call.
            # Dropping it here would permit a new REPLY decision to rescue it.
            if exc.code == "INPUT_WINDOW_STALE" and not response.get("tool_calls"):
                from .patrol_decision import parse_patrol_decision
                current = service.input_window(principal, handle_id)
                try:
                    decision, _ = parse_patrol_decision(response.get("content"), finish_reason=response.get("finish_reason"))
                except (ValueError, TypeError):
                    decision = None
                if (current and current["phase"] == "DECIDING"
                        and current["activation_epoch"] == snapshot["activation_epoch"]
                        and isinstance(decision, dict) and decision.get("action") == "REPEAT_PLUS_ONE"):
                    return response
            raise
        if state["deadline"] <= time.time():
            raise DomainFault(504, "MODEL_TIMEOUT", "timeout", "Preparation advisory deadline exhausted", retryable=True)
        from .qq_simple_preparation import requested_upgrade
        if simple_pass or (snapshot.get('binding', {}).get('channel') == 'qq' and requested_upgrade(response)):
            direct = direct_response(response, handle_id)
            route_feedback = None
            if direct is not None and not direct.get('tool_calls'):
                route_feedback = _handoff_format_feedback(direct, state, execution_admission=execution_admission,
                    communication_message=snapshot.get('communication_role', 'work') == 'message', validate_handoff=handoff_catalog_ref is not None,
                    require_reply_handoff=handoff_catalog_ref is not None)
            if direct is not None and not direct.get('tool_calls') and route_feedback is None and handoff_owner_check is not None:
                route_feedback = _handoff_owner_feedback(direct, handoff_owner_check)
            if route_feedback is not None:
                direct = None
            route = 'direct' if direct is not None else 'deliberate'
            progress(lambda value: value.update(simple_preparation_route=route, simple_preparation_feedback=route_feedback))
            store.runtime_event(handle_id, 'model.simple_preparation_route', principal.principal_id,
                {'route': route, 'wall_ms': call_wall_ms, **{k: response.get(k) for k in
                    ('model_request_id', 'proxy_request_id', 'latency_ms', 'usage')}})
            if direct is None:
                # The same model can request stronger preparation. No proposal
                # or speculative tool call is executed before original checks.
                options = upgrade_options(response, call_options)
                progress(lambda value: value.update(
                    preparation_reasoning_strength=options.get('thinking')))
                continue
            response = direct
        calls = response.get("tool_calls") or []
        if not enabled:
            diagnostic = _final_protocol_diagnostic(response, options)
            if diagnostic is not None:
                response["advisory_protocol"] = diagnostic
                store.runtime_event(handle_id, "model.preparation_decision_protocol", principal.principal_id, diagnostic)
        if not calls:
            if format_repair_origin is not None:
                from .patrol_decision import parse_patrol_decision
                try:
                    repaired, _ = parse_patrol_decision(response.get('content'), finish_reason=response.get('finish_reason'))
                except (ValueError, TypeError):
                    repaired = None
                if not isinstance(repaired, dict) or repaired.get('action') not in {'REPLY', 'SILENT', 'REPEAT_PLUS_ONE'}:
                    # Failed formatting must not erase the prior participation
                    # choice. Its invalid handoff still faces the Store guard.
                    response = {**response, 'content': format_repair_origin.get('content'),
                                'tool_calls': [], 'handoff_format_fallback': True,
                                '_r2_participation_sources': format_repair_origin.get('_r2_participation_sources')}
            qq_decision=snapshot.get('binding',{}).get('channel')=='qq'
            feedback_branch = "decision_or_handoff"
            feedback = _handoff_format_feedback(response,state, execution_admission=execution_admission,
                communication_message=snapshot.get('communication_role','work')=='message' if qq_decision else None,
                validate_handoff=handoff_catalog_ref is not None,
                require_reply_handoff=qq_decision and handoff_catalog_ref is not None)
            if feedback is None and handoff_owner_check is not None:
                feedback = _handoff_owner_feedback(response,handoff_owner_check)
                if feedback is not None:feedback_branch = 'handoff_owner_validation'
            if feedback is None and qq_decision and snapshot.get('communication_role','work') == 'message':
                feedback = _communication_applicability_feedback(runtime, principal, handle_id, response)
                feedback_branch = "communication_applicability"
            repair_key = _hash({'code': feedback.get('code'), 'reason': feedback.get('reason')}) if feedback else None
            repair_keys = state.get('handoff_repaired_defects') or []
            repair_allowed = (not state.get('handoff_format_repairs') and state['final_calls'] < 1
                              or progress_time and bool(repair_keys) and repair_key not in repair_keys
                              and state['model_calls'] + state['final_calls'] < 5)
            if (feedback and repair_allowed and state['deadline'] - time.time() > 2):
                # Spend the existing final-decision slot, never create another
                # model loop, read allowance, deadline or authority grant.
                observation = _repair_observation(response, feedback, snapshot=snapshot, state=state,
                    options=call_options, call_wall_ms=call_wall_ms, feedback_branch=feedback_branch)
                def reserve_repair(value):
                    value['handoff_format_repairs'] = int(value.get('handoff_format_repairs') or 0) + 1
                    value['handoff_repaired_defects'] = [*repair_keys, repair_key]
                    value['repair_observation'] = observation
                state = progress(reserve_repair)
                format_repair_origin = response
                social_history = deepcopy(history)
                history.append({'role': 'assistant', 'content': str(response.get('content') or '')})
                history.append({'role': 'user', 'content': json.dumps({
                    'handoff_validation': feedback,
                    'instruction': 'Repair the decision protocol fields using the existing observations and participation choice; do not solve the downstream reply task or restart substantive analysis merely to fix JSON. Escalation remains available for genuine substantive ambiguity, not required by a format error. Return the corrected complete decision JSON. No additional tools are available. Omit unsupported evidence rather than inventing references.'}, ensure_ascii=False)})
                format_repair = True
                continue
            if feedback and feedback['code']=='QQ_R2_DECISION_INVALID':
                # Reentry can exhaust the same repair reservation without
                # retaining its in-memory transcript. Preserve only the owner
                # diagnostic, never the rejected proposal or its old catalogue.
                progress(lambda value: value.update(decision_protocol_feedback={
                    'code': feedback['code'], 'reason': str(feedback.get('reason') or '')[:2000]}))
                store.runtime_event(handle_id,'model.preparation_decision_protocol',principal.principal_id,
                    {**feedback,'rejected':True,'extra_model_calls':0})
                raise DomainFault(422,'QQ_R2_DECISION_INVALID','validation',feedback['reason'])
            if feedback is None and state.get('decision_protocol_feedback'):
                state = progress(lambda value: value.update(decision_protocol_feedback=None))
            # Reconsider only a valid REPLY against newly acknowledged peer
            # output, once within the same original owner and budget.
            if social_refresh is not None and feedback is None:
                from .patrol_decision import parse_patrol_decision
                selected, _ = parse_patrol_decision(response.get('content'), finish_reason=response.get('finish_reason'))
                if isinstance(selected, dict) and selected.get('action') == 'REPLY' and not state.get('social_refresh_count'):
                    try:
                        refreshed = measured('social_refresh_read', social_refresh, social_history if social_history is not None else history)
                    except (ValueError, TypeError, sqlite3.Error):
                        refreshed = None
                        state = progress(lambda value: value.update(social_refresh_observation={'status':'unavailable','reason':'receipt_projection_failed'}))
                    if refreshed is not None:
                        reservation = {}
                        def reserve_social(value):
                            if value.get('social_refresh_count'):
                                return
                            observation = {'status':'skipped','reason':'budget_exhausted',
                                           'new_receipt_count':refreshed['new_receipt_count']}
                            value['social_refresh_count'] = 1
                            if value['deadline'] - time.time() <= 2:
                                observation['reason'] = 'deadline_exhausted'
                            else:
                                key = ('model_calls' if value['model_calls'] < 4 else
                                       'final_calls' if value['final_calls'] < 1 else None)
                                if key is not None:
                                    value[key] += 1
                                    observation.update(status='reserved',reason='new_acknowledged_output',counter=key)
                                    reservation['acquired'] = True
                            value['social_refresh_observation'] = observation
                        state = progress(reserve_social)
                        observation = state['social_refresh_observation']
                        if reservation.get('acquired'):
                            original_response = response
                            try:
                                refresh_started = time.monotonic()
                                refresh_messages = refreshed['messages']
                                if refreshed.get('refresh_advisor') is not None:
                                    refresh_messages, advisor_observation = measured('advisor_refresh', refreshed['refresh_advisor'],
                                        (timeout_seconds if progress_time else max(0.0, state['deadline'] - time.time())))
                                    state = progress(lambda value: value['social_refresh_observation'].update(
                                        advisor=advisor_observation))
                                if state['deadline'] <= time.time():
                                    raise DomainFault(504, 'MODEL_TIMEOUT', 'model', 'Social refresh deadline exhausted')
                                refresh_memory_context_sources(runtime.dispatcher,principal,handle_id,refresh_messages,read_facts)
                                refresh_messages = _indexed_participation_messages(refresh_messages, handle_id, handoff_catalog_ref)
                                refresh_schemas = []
                                if callable(tool_view):
                                    refresh_catalog, refresh_availability = measured('tool_schema', tool_view,
                                        principal, handle_id, stage='preparation_advisory',
                                        all_disabled_reason='preparation_decision_only')
                                    refresh_schemas = refresh_catalog.schemas
                                    refresh_messages = with_tool_availability(refresh_messages, refresh_availability, handle_id)
                                revised = measured('provider_calls', runtime.advisory_complete, [*refresh_messages,
                                    {'role':'system','content':FINAL_DECISION_INSTRUCTION +
                                     ' Newly acknowledged bot replies are now reflected in the current conversation. '
                                     'Make a fresh participation decision from these observations. '
                                     'Choose REPLY, SILENT or REPEAT_PLUS_ONE freely; a previous private decision is not a promise to send.'}], refresh_schemas,
                                    timeout_seconds=timeout_seconds if progress_time else max(0.001,state['deadline']-time.time()),
                                    options={**(options or {}),'thinking':'disabled'},
                                    audit_context=trusted_audit_context)
                                revised = _bind_participation_source_context(revised, refresh_messages, handle_id, handoff_catalog_ref)
                                if not isinstance(revised, dict):
                                    revised = {'content': ''}
                                try:
                                    state = progress()
                                except DomainFault as exc:
                                    if (exc.code == 'INPUT_WINDOW_STALE' and not revised.get('tool_calls')
                                            and state['deadline'] > time.time()):
                                        current = service.input_window(principal,handle_id)
                                        try:
                                            choice,_ = parse_patrol_decision(revised.get('content'),finish_reason=revised.get('finish_reason'))
                                        except (ValueError,TypeError):
                                            choice = None
                                        if (current and current['phase']=='DECIDING' and current['activation_epoch']==snapshot['activation_epoch']
                                                and isinstance(choice,dict) and choice.get('action')=='REPEAT_PLUS_ONE'):
                                            return revised
                                    raise
                                revised_feedback = _handoff_format_feedback(revised,state, execution_admission=execution_admission,
                                    communication_message=snapshot.get('communication_role','work')=='message' if qq_decision else None,
                                    validate_handoff=handoff_catalog_ref is not None,
                                    require_reply_handoff=qq_decision and handoff_catalog_ref is not None)
                                if revised_feedback is None and handoff_owner_check is not None:
                                    revised_feedback = _handoff_owner_feedback(revised,handoff_owner_check)
                                if revised_feedback is None and qq_decision and snapshot.get('communication_role','work')=='message':
                                    revised_feedback = _communication_applicability_feedback(runtime,principal,handle_id,revised)
                                if revised.get('tool_calls') or revised_feedback or state['deadline'] <= time.time():
                                    reason = 'deadline_exhausted' if state['deadline'] <= time.time() else 'invalid_decision'
                                    response = original_response
                                    status = 'stale_fallback'
                                else:
                                    response = revised
                                    if refreshed.get('accept_advisor_refresh') is not None:
                                        refreshed['accept_advisor_refresh']()
                                    reason = 'valid_refreshed_decision'
                                    status = 'completed'
                            except DomainFault as exc:
                                # Only optional provider failures may retain the earlier valid decision.
                                # Authority, cancellation, lifecycle and source faults must propagate.
                                if exc.code not in {'MODEL_TIMEOUT', 'MODEL_RETRY_EXHAUSTED',
                                        'MODEL_EMPTY_RESPONSE', 'MODEL_RESPONSE_TOO_LARGE'}:
                                    raise
                                state = progress()
                                response = original_response
                                status,reason = 'stale_fallback','model_failed'
                            state = progress(lambda value: value['social_refresh_observation'].update(
                                status=status,reason=reason,call_wall_ms=max(0,int((time.monotonic()-refresh_started)*1000))))
            response["advisory_usage"] = {"model_calls": state["model_calls"], "tool_reads": state["tool_calls"],
                "final_calls": state["final_calls"], "evidence_scope": "R2_private_pending_owner_commit",
                "measured_segments_ms": {key: round(value, 3) for key, value in measured_ms.items()},
                "timing_scope": "This advisory invocation; segment sums exclude unmeasured gaps. Provider calls include transport/retries, not just the last model response."}
            return response
        if not enabled:
            raise DomainFault(422, "ADVISORY_DECISION_REQUIRED", "validation", "Tools-disabled advisory must return its decision")
        assistant = runtime._assistant_history_message(response, calls)
        continuation = {"batch_id": str(uuid.uuid4()), "assistant": assistant}
        history.append(assistant)
        for call in calls:
            state = progress()
            fault = None
            try:
                tool_id = runtime.dispatcher.resolve_tool_identity(str((call.get("function") or {}).get("name") or "")).get("canonical_tool_id")
                if tool_id not in READ_TOOLS:
                    fault = DomainFault(403, "ADVISORY_READ_ONLY", "authorization", "Preparation advisory only allows read lookup tools")
            except DomainFault as exc:
                fault = exc
            if not progress_time and (state["tool_calls"] >= 6 or state["deadline"] - time.time() <= final_reserve + 2):
                fault = DomainFault(409, "ADVISORY_READ_BUDGET", "budget", "No read budget remains; decide from existing observations")
            else:
                def reserve_read(value):
                    if not progress_time and value["tool_calls"] >= 6:
                        raise DomainFault(409, "ADVISORY_READ_BUDGET", "budget", "No read budget remains")
                    value["tool_calls"] += 1
                try:
                    progress(reserve_read)
                except DomainFault as exc:
                    if exc.code != "ADVISORY_READ_BUDGET": raise
                    fault = exc
            failures = dict(state["failure_counts"])
            result, _ = measured('tool_execution', runtime._execute_for_model, principal, handle_id, call, failures,
                                                   pre_dispatch_fault=fault, preparation_only=True,
                                                   dispatch_deadline=None if progress_time else state["deadline"] - final_reserve)
            state = progress()  # A completed old read never restores a stale decision.
            if time.time() >= state["deadline"]:
                store.runtime_event(handle_id, "tool.preparation_result_expired", principal.principal_id,
                    {"attempt_id": result.get("attempt_id"), "call_id": call.get("id"),
                     "receipts": result.get("receipts", []), "decision_evidence_admitted": False})
                raise DomainFault(504, "MODEL_TIMEOUT", "timeout", "Read completed after preparation deadline", retryable=True)
            projection = store.record_tool_exchange_compaction(handle_id, principal, call, result,
                preparation_dependency=dependency, preparation_continuation=continuation)
            def record(value):
                value["failure_counts"] = failures
                value.setdefault("exchanges", []).append({"compaction_id": projection["compaction_id"],
                                                           "result_sha256": projection["result_sha256"]})
            progress(record)
            read_facts.append({'call_id':call['id'],'tool_id':projection.get('canonical_tool_id') or projection.get('tool_id')})
            _append_tool(history, call, result, projection, store, principal=principal, handle_id=handle_id)


def _append_tool(history, call, result, projection, store, *, principal=None, handle_id=None):
    from .memory_context_refresh import project_saved_read
    result = project_saved_read(store, principal, handle_id, result,
        {'tool_id': (call.get('function') or {}).get('name'), **projection})
    view = store._model_tool_view(result, str((call.get("function") or {}).get("name") or ""))
    if projection.get("compaction_id"):
        view["prepared_evidence"] = {"source_ref": "context-compaction:" + projection["compaction_id"],
            "expected_sha256": projection["result_sha256"], "scope": "R2_private_until_owner_handoff"}
        from .corpus_expression_role import public_role
        view["prepared_evidence"].update(public_role(result))
    if view.get("projection_truncated"):
        from .tool_result_reader import result_read_call
        view["complete_result"] = result_read_call("context-compaction:" + projection["compaction_id"], projection["result_sha256"])
    from .tool_result_reader import saved_fetched_document_view, apply_saved_fetch_links_view
    document_view = saved_fetched_document_view(result, projection)
    if document_view:
        view['fetched_document'] = document_view
        apply_saved_fetch_links_view(view, result, projection)
    history.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": json.dumps(view, ensure_ascii=False)})
