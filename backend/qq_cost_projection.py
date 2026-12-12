"""Keep fixed QQ policy ahead of request-local context; retain all data."""
from src.application.context_wire_projection import restore_logical_messages
from src.application.context_sources import source_from_message

STABLE_POLICY_KINDS = frozenset({
    'persona_policy', 'participation_contract', 'final_utterance_instruction',
    'token_funding_policy',
    'balance_awareness_policy',
})


def project(messages):
    from .qq_final_utterance import PERSONA_RENDER_CHECK
    result = restore_logical_messages(messages)
    if not any(source_from_message(m).kind == 'participation_contract' for m in result):
        return result
    static, dynamic = [], []
    for message in result:
        source = source_from_message(message)
        fixed_handoff = source.kind == 'preparation_handoff' and str(message.get('content') or '').startswith('Round2 ')
        fixed_render_check = (source.kind == 'persona_render_check'
                              and message.get('content') == PERSONA_RENDER_CHECK)
        is_static = (message.get('role') == 'system' and source.source_type == 'platform_authority'
                     and (source.kind in STABLE_POLICY_KINDS or fixed_handoff or fixed_render_check))
        (static if is_static else dynamic).append(message)
    # Relative data/tool ordering is unchanged. Exact background deduplication
    # remains the provenance-aware context assembler's responsibility.
    return static + dynamic


def _wording_request(messages):
    """Project only the expression call. Review retains the original bound context."""
    import json
    from src.application.context_payload_projection import _json_body
    from .qq_content_realization import WORDING_INSTRUCTION
    from .qq_content_plan import validate_plan

    group = {}
    for msg in messages:
        kind = source_from_message(msg).kind
        if kind in {'prepared_result', 'persona_render_policy', 'persona_render_identity',
                    'persona_reference', 'expression_context', 'platform_identity_policy'}:
            if kind in group:
                raise ValueError('Duplicate expression input')
            group[kind] = msg
    if 'prepared_result' not in group:
        return None
    prepared = group['prepared_result']
    body = _json_body(prepared.get('content'))
    # The independent review also uses prepared_result and persona_render_policy.
    # Its original claim-entailment sources are not a wording request.
    if 'persona_render_identity' not in group:
        return None
    if not isinstance(body, dict) or 'content_plan' not in (body.get('prepared_result') or {}):
        raise ValueError('No expression plan')
    plan = body['prepared_result']['content_plan']
    if not validate_plan(plan) or not isinstance(body.get('render_binding'), dict):
        raise ValueError('Missing bound content plan')
    policy, identity = group['persona_render_policy'], group['persona_render_identity']
    if (any(m['role'] != 'system' or source_from_message(m).source_type != 'platform_authority'
            for m in (policy, identity)) or prepared['role'] != 'user'
            or source_from_message(prepared).source_type != 'untrusted_data'):
        raise ValueError('Invalid expression source')
    context = body['attribution_context']
    output = {'prepared_result': {'content_plan': {k: plan[k] for k in ('intent', 'points')}},
              'reply_policy': context['reply_policy']}
    if feedback := body.get('render_repair_feedback'):
        output['wording_retry'] = (feedback.get('diagnostic') or {}).get('code')
    kinds = ('platform_identity_policy', 'expression_context')
    return [identity, {**policy, 'content': WORDING_INSTRUCTION},
            *(group[k] for k in kinds if k in group),
            {**prepared, 'content': json.dumps(output, ensure_ascii=False, separators=(',', ':'))}]


def render(messages):
    """Fold duplicated R3 history into its canonical source record table.

    Called on the provider copy only; bindings and validators keep the original.
    Any conflicting field or ambiguous record id leaves that payload unchanged.
    """
    import json
    from copy import deepcopy
    from src.application.context_payload_projection import _json_body, _same_json_value
    result = restore_logical_messages(messages)
    wording = _wording_request(result)
    if wording is not None:
        return wording
    common = {'record_id': 'record_id', 'kind': 'kind', 'text': 'text',
              'metadata': 'native_metadata', 'evidence_scope': 'evidence_scope'}
    for message in result:
        source = source_from_message(message)
        if source.kind != 'prepared_result' or source.source_type != 'untrusted_data':
            continue
        value = _json_body(message.get('content'))
        if not isinstance(value, dict) or 'render_binding' not in value:
            continue
        context = value.get('attribution_context') or {}
        history = context.get('history')
        records = (context.get('request_context') or {}).get('records')
        if not isinstance(history, list) or not history or not isinstance(records, list):
            continue
        if not all(isinstance(r, dict) and r.get('record_id') for r in records + history):
            continue
        ids = [r['record_id'] for r in records]
        if len(set(ids)) != len(ids) or len({r['record_id'] for r in history}) != len(history):
            continue
        by_id = {r['record_id']: r for r in records}
        projected = deepcopy(records)
        output = {r['record_id']: r for r in projected}
        valid = True
        for row in history:
            canonical = by_id.get(row['record_id'])
            if canonical is None or 'history_provenance' in canonical:
                valid = False; break
            if any(key in row and (target not in canonical or not _same_json_value(row[key], canonical[target]))
                   for key, target in common.items()):
                valid = False; break
            if (row.get('speaker') or {}).get('qq') != canonical.get('speaker_qq'):
                valid = False; break
            output[row['record_id']]['history_provenance'] = {key: deepcopy(item)
                for key, item in row.items() if key not in common}
        if not valid:
            continue
        context['request_context']['records'] = projected
        context['history_record_ids'] = [r['record_id'] for r in history]
        context['history_records_ref'] = 'request_context.records (same record_id; history_provenance retains original source attribution)'
        del context['history']
        message['content'] = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    from .qq_render_cache_prefix import project as project_render_prefix
    return project_render_prefix(result)
