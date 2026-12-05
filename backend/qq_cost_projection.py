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


def render(messages):
    """Fold duplicated R3 history into its canonical source record table.

    Called on the provider copy only; bindings and validators keep the original.
    Any conflicting field or ambiguous record id leaves that payload unchanged.
    """
    import json
    from copy import deepcopy
    from src.application.context_payload_projection import _json_body, _same_json_value
    result = restore_logical_messages(messages)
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
