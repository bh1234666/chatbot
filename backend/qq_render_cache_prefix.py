"""Provider-copy R3 ordering without changing logical source contents.

The original render prompt, checkpoints, semantic bindings and record arrays
are never edited. This projection grants no new instruction role or evidence.
"""
from copy import deepcopy
import json

from src.application.context_payload_projection import _json_body
from src.application.context_sources import source_from_message


def _ordered(value, first):
    return {key: value[key] for key in (*[key for key in first if key in value],
            *[key for key in value if key not in first])}


def project(messages):
    result = deepcopy(messages)
    allowed = {'persona_render_policy', 'balance_awareness_policy',
        'persona_reference', 'platform_identity_policy', 'expression_context',
        'native_source_relations', 'prepared_result'}
    if any(message.get('role') not in {'system', 'user'} or
           source_from_message(message).kind not in allowed for message in result):
        return result
    bodies = [_json_body(message.get('content')) for message in result]
    groups = {}
    for message, body in zip(result, bodies):
        source = source_from_message(message)
        groups.setdefault(source.kind, []).append((message, body, source))
    for kind in ('persona_render_policy', 'persona_reference',
                 'platform_identity_policy', 'prepared_result'):
        if len(groups.get(kind, [])) != 1:
            return result
    policy, _, policy_source = groups['persona_render_policy'][0]
    persona, persona_body, persona_source = groups['persona_reference'][0]
    identity, identity_body, identity_source = groups['platform_identity_policy'][0]
    prepared, prepared_body, prepared_source = groups['prepared_result'][0]
    if (policy.get('role') != 'system' or policy_source.source_type != 'platform_authority'
            or any(message.get('role') != 'user' or source.source_type != 'platform_authority'
                   for message, source in ((persona, persona_source), (identity, identity_source)))
            or prepared.get('role') != 'user' or prepared_source.source_type != 'untrusted_data'
            or not isinstance(prepared_body, dict)
            or not isinstance(prepared_body.get('render_binding'), dict)):
        return result
    for body, key, fields in ((persona_body, 'persona_reference',
            ('policy_text', 'policy_sha256', 'speaker_account', 'archive_id')),
            (identity_body, 'speaker_platform_policy', ('policy_text', 'speaker_account'))):
        if not isinstance(body, dict) or not isinstance(body.get(key), dict):
            return result
        body[key] = _ordered(body[key], fields)
    persona['content'] = json.dumps(persona_body, ensure_ascii=False, separators=(',', ':'))
    identity['content'] = json.dumps(identity_body, ensure_ascii=False, separators=(',', ':'))
    context = prepared_body.get('attribution_context')
    if isinstance(context, dict):
        prepared_body['attribution_context'] = _ordered(context, (
            'reply_policy', 'archive_persona_context', 'history', 'history_record_ids',
            'history_records_ref', 'persona_source_binding', 'request_context',
            'contextual_evidence', 'communication_context', 'self', 'current_speaker',
            'current_turn', 'conversation_scene', 'omissions'))
    prepared_body = _ordered(prepared_body, ('expression_task', 'attribution_context',
        'prepared_result', 'artifact_delivery', 'render_binding'))
    prepared['content'] = json.dumps(prepared_body, ensure_ascii=False, separators=(',', ':'))
    # Keep authority policies in their original order. Identity and persona
    # remain user-role references, followed by all original dynamic messages.
    fixed = [message for message in result if message.get('role') == 'system'
        and source_from_message(message).source_type == 'platform_authority'
        and source_from_message(message).kind in {'persona_render_policy', 'balance_awareness_policy'}]
    selected = {id(message) for message in [*fixed, identity, persona]}
    dynamic = [message for message in result if id(message) not in selected]
    return [*fixed, identity, persona, *dynamic]
