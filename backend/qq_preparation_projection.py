"""Per-call R2 projection; original sourced expression material stays for R3."""
from copy import deepcopy
import json

from .persona_parts import (parts_from_message, compatibility_system_prompt,
                            preparation_system_prompt, attach_persona_parts)
from src.application.context_wire_projection import restore_logical_messages


def participation(messages):
    """Remove expression-library data from the patrol provider view only.

    Original catalogues remain owner-bound for post-decision R3 injection.
    This is deliberately a top-level protocol projection, not a recursive
    key scrub of quoted dialogue or tool results.
    """
    result = restore_logical_messages(deepcopy(messages))
    for message in result:
        if message.get('role') not in {'system', 'user'}:
            continue
        try:
            block = json.loads(message.get('content') or '')
        except (ValueError, TypeError):
            continue
        if not isinstance(block, dict):
            continue
        block.pop('persona_patrol_l2', None)
        if isinstance(block.get('persona'), dict):
            block['persona'].pop('persona_patrol_l2', None)
            from .specialist_only_profile import project_voice_configuration
            # Only the runtime-owned parameter block; preserve authored prose.
            for key in ('persona_parameters', 'persona_policy'):
                if isinstance(block['persona'].get(key), dict):
                    block['persona'][key] = project_voice_configuration(block['persona'][key])
        reference = block.get('reference_only_not_current_conversation')
        if isinstance(reference, dict):
            reference.pop('persona_behavior_corpus', None)
        catalogue = block.get('r2_handoff_catalog')
        if isinstance(catalogue, dict):
            catalogue['behaviors'] = []
            catalogue['expression_selection'] = 'deferred_to_R3; use empty behavior_refs'
        advisor = block.get('rotating_behavior_advisor')
        if isinstance(advisor, dict):
            advisor.pop('forced_generation', None)
            advisor['instruction'] = ('Observed participation tendency only, not addressing evidence or a hard gate. '
                                      'Wording suggestions are reserved for R3. Use current attributed dialogue.')
            advisor['expression_scope'] = 'wording retained for R3 only; scores are not admission gates'
        message['content'] = json.dumps(block, ensure_ascii=False)
    return result


def project(messages):
    result = restore_logical_messages(deepcopy(messages))
    for index, message in enumerate(result):
        source = message.get('_context_source') or {}
        if source.get('kind') == 'persona_policy' and source.get('trust') == 'platform_authority':
            parts = parts_from_message(message)
            if parts is not None and not parts.get('legacy_frozen_policy'):
                originals = [compatibility_system_prompt(parts, include_unmounted=True),
                             preparation_system_prompt(parts, include_unmounted=True),
                             compatibility_system_prompt(parts)]
                # Only exact owner composition can be reduced; retain appended
                # runtime instructions and arbitrary historical policy bytes.
                for original in originals:
                    if message.get('content', '').startswith(original):
                        content = preparation_system_prompt(parts) + message['content'][len(original):]
                        result[index] = attach_persona_parts({**message, 'content': content}, parts)
                        break
            continue
        if source.get('kind') not in {'contextual_fact', 'preparation_handoff', 'current_turn_authority'}:
            continue
        if source.get('trust') not in {'untrusted_data', 'attributed_input'} or message.get('role') not in {'user','system'}:
            continue
        try:
            block = json.loads(message.get('content') or '')
        except (ValueError, TypeError):
            continue
        if not isinstance(block, dict):
            continue
        changed = False
        ref=str(source.get('source_ref') or '')
        if (source.get('kind') == 'current_turn_authority' and ref.startswith('operation:')
                and isinstance(block.get('current_turn_authority'), dict)):
            block['current_turn_authority'].pop('rotating_behavior_advisor', None)
            changed = True
        if (source.get('kind') == 'contextual_fact' and message.get('role') == 'system'
                and ref.startswith('operation:') and ':context:' in ref and 'corpus_context' in block):
            block['corpus_context'] = {'scope': 'style_only_retained_for_R3_not_content_evidence'}
            changed = True
        handoff = block.get('r2_handoff')
        if (source.get('kind') == 'preparation_handoff' and ref.startswith('handoff:')
                and isinstance(handoff, dict)):
            for key in ('expression_reads', 'expression_refs', 'expression_observations', 'behavior_reads', 'corpus_context'):
                if key in handoff:
                    handoff.pop(key)
                    changed = True
        if changed:
            message['content'] = json.dumps(block, ensure_ascii=False)
    return result
