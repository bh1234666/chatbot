"""Typed R2 communication proposals, not a manager or a source of facts.

The input/Store owners sign these references; this module never opens storage,
calls a model, runs tools, or accepts a free-text reasoning/answer payload.
"""
from src.application.context_assembler import sourced_message
from copy import deepcopy
import hashlib
import json

KINDS = frozenset({'answer', 'acknowledge', 'react', 'clarify', 'explain_scope',
                   'deliver', 'continue_intent'})
RESPONSE_EXTENTS = frozenset({'single_point', 'focused', 'expanded'})
PRIVATE_KEYS = frozenset({'_preparation_advisory', '_r2_handoff_catalog', '_r2_handoff_pending'})
from .participation_prompt_parts import PERSONA_PERSPECTIVE, INSTRUCTION, handoff_instruction
SCHEMA = 'qq.r2-handoff.v1'
MAX_COMMUNICATIVE_INTENT_CHARS = 400


def sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def refs(value, *, maximum=16):
    if (type(value) is not list or len(value) > maximum or len(set(map(str, value))) != len(value)
            or any(type(item) is not str or not item or len(item) > 240 for item in value)):
        raise ValueError('Invalid handoff reference list')
    return list(value)


def parse_proposal(value):
    if (type(value) is not dict or not {'schema', 'acts', 'evidence_refs', 'behavior_refs'} <= set(value)
            or set(value) - {'schema', 'acts', 'evidence_refs', 'behavior_refs', 'addressing'}
            or value['schema'] != SCHEMA or type(value['acts']) is not list
            or not 1 <= len(value['acts']) <= 4):
        raise ValueError('Invalid typed handoff proposal: expected an object with schema=qq.r2-handoff.v1, acts (1..4), evidence_refs and behavior_refs; only addressing is additionally allowed.')
    result = {'schema': SCHEMA, 'acts': [], 'evidence_refs': refs(value['evidence_refs']),
              'behavior_refs': refs(value['behavior_refs'])}
    for act in value['acts']:
        required = {'kind', 'target_source_ids', 'behavior_refs', 'evidence_refs'}
        if (type(act) is not dict or not required <= set(act)
                or set(act) - required - {'communicative_intent', 'participation_role', 'response_extent'}
                or act.get('kind') not in KINDS):
            raise ValueError('Invalid communication act: fields kind,target_source_ids,behavior_refs,evidence_refs are required; only communicative_intent, participation_role and response_extent may be added. kind must be one of ' + ','.join(sorted(KINDS)))
        target = refs(act['target_source_ids'])
        if not target:
            raise ValueError('Communication act needs an owned input')
        behaviors, evidence = refs(act['behavior_refs']), refs(act['evidence_refs'])
        if not set(behaviors) <= set(result['behavior_refs']) or not set(evidence) <= set(result['evidence_refs']):
            raise ValueError('Act refers to unselected evidence: each act behavior_refs/evidence_refs must be a subset of the matching handoff-level arrays; use [] at both levels when none is selected.')
        result['acts'].append({'kind': act['kind'], 'target_source_ids': target,
                               'behavior_refs': behaviors, 'evidence_refs': evidence})
        if 'response_extent' in act:
            extent = act['response_extent']
            if type(extent) is not str or extent not in RESPONSE_EXTENTS:
                raise ValueError('Invalid response_extent: choose single_point, focused or expanded; this is expression scope, never answer text or a word limit.')
            result['acts'][-1]['response_extent'] = extent
        if 'communicative_intent' in act:
            intent = act['communicative_intent']
            if (type(intent) is not str or not intent.strip()
                    or len(intent) > MAX_COMMUNICATIVE_INTENT_CHARS):
                raise ValueError('Invalid communication intent')
            result['acts'][-1]['communicative_intent'] = intent
        if 'participation_role' in act:
            result['acts'][-1]['participation_role'] = parse_participation_role(act['participation_role'])
    from .qq_addressing_choice import parse as parse_addressing
    addressing = parse_addressing(value.get('addressing'))
    if addressing is not None:
        result['addressing'] = addressing
    return deepcopy(result)



def parse_participation_role(value):
    if (type(value) is not dict
            or set(value) != {'incoming_addressee', 'self_position', 'basis'}
            or value['incoming_addressee'] not in {'self', 'other', 'group', 'undetermined'}
            or value['self_position'] not in {'addressee', 'voluntary_participant'}
            or value['basis'] not in {'protocol', 'context', 'undetermined'}):
        raise ValueError('Invalid participation_role: exactly incoming_addressee=self/other/group/undetermined, self_position=addressee/voluntary_participant, basis=protocol/context/undetermined; no reasons or extra fields.')
    if (value['self_position'] == 'addressee' and value['incoming_addressee'] != 'self'
            or (value['incoming_addressee'] == 'undetermined') != (value['basis'] == 'undetermined')):
        raise ValueError('Inconsistent participation_role: addressee requires incoming_addressee=self; undetermined incoming_addressee requires basis=undetermined and vice versa.')
    return deepcopy(value)


def role_protocol_matches(role, payload, bot_identity, quoted_sender=None):
    """Check claimed protocol and missing-attribution readings; preserve contextual interpretation."""
    targets = {str(part.get('data', {}).get('qq')) for part in payload.get('message', [])
               if isinstance(part, dict) and part.get('type') == 'at'
               and isinstance(part.get('data'), dict) and part['data'].get('qq') is not None}
    if quoted_sender is not None:
        targets.add(str(quoted_sender))
    bot_identity = str(bot_identity)
    if role['basis'] == 'undetermined':
        return not targets
    if role['basis'] != 'protocol':
        return True
    if role['incoming_addressee'] == 'self':
        return bot_identity in targets
    if role['incoming_addressee'] == 'other':
        return bool(targets - {'all'}) and bot_identity not in targets and 'all' not in targets
    return role['incoming_addressee'] == 'group' and 'all' in targets


from .preparation_prompt_parts import (RENDER_INSTRUCTION, PREPARATION_INSTRUCTION,
    PRE_DELIVERY_PREPARATION_INSTRUCTION)
from .prompt_rule_compatibility import (
    PRE_SCENE_PREPARATION_INSTRUCTION, LEGACY_RENDER_INSTRUCTION, PRE_INTENT_RENDER_INSTRUCTION,
    PRE_BOUNDARY_RENDER_INSTRUCTION, PRE_INTERPRETATION_RENDER_INSTRUCTION,
    PRE_TYPED_ONLY_RENDER_INSTRUCTION, PRE_SUPPLEMENTAL_EXPRESSION_RENDER_INSTRUCTION,
    PRE_EXPRESSION_ROLE_RENDER_INSTRUCTION, PRE_R3_POLISH_RENDER_INSTRUCTION,
    PRE_ROLE_V1_RENDER_INSTRUCTION, PRE_ROLE_RENDER_INSTRUCTION, PRE_EXTENT_RENDER_INSTRUCTION,
    PRE_RESULT_RENDER_INSTRUCTION, PRE_STRICT_RENDER_INSTRUCTION, PRE_RECIPIENT_RENDER_INSTRUCTION,
    PRE_SCENE_RENDER_INSTRUCTION, PRE_NATIVE_RELATION_RENDER_INSTRUCTION,
    PRE_NATIVE_RELATION_BASELINE_RENDER_INSTRUCTION, PRE_DELIVERY_RENDER_INSTRUCTION,
    _RENDER_INSTRUCTION_VERSIONS, refresh_render_instruction)


def render_projection(owned_handoff):
    """Render typed acts and evidence without the planner's free-text interpretation.

    The signed receipt remains complete for ownership checks and pending-work
    observations. This changes only the final model's prompt view.
    """
    handoff = deepcopy({k: v for k, v in owned_handoff.items() if k != 'corpus_context'})
    # Legacy receipts retain their signed observations for audit/recovery;
    # only selected style references belong in the generation prompt.
    handoff.pop('expression_observations', None)
    readings = []
    for index, act in enumerate(handoff.get('acts', [])):
        act.pop('communicative_intent', None)
        role = act.pop('participation_role', None)
        if role is not None:
            reading = parse_participation_role(role)
            act['participation_position'] = reading.pop('self_position')
            readings.append({'act_index': index, 'target_source_ids': deepcopy(act['target_source_ids']),
                             **reading})
    result = {'r2_handoff': handoff}
    if readings:
        result['r2_participation_readings'] = {'items': readings,
            'status': 'revisable_model_interpretation_not_facts_permissions_or_committed_act_authority'}
    return result


def refresh_expression_selection(messages):
    """Drop only legacy owner-projected unselected examples, never source text."""
    for index, item in enumerate(messages):
        source = item.get('_context_source') or {}
        if (item.get('role') != 'user' or source.get('kind') != 'preparation_handoff'
                or source.get('trust') != 'untrusted_data'
                or not str(source.get('source_ref') or '').startswith('handoff:')):
            continue
        try:
            value = json.loads(item.get('content') or '')
        except (ValueError, TypeError):
            continue
        handoff = value.get('r2_handoff') if isinstance(value, dict) else None
        if isinstance(handoff, dict) and 'expression_observations' in handoff:
            handoff.pop('expression_observations')
            messages[index] = {**item, 'content': json.dumps(value, ensure_ascii=False)}


def retire_projection(messages, handoff_id):
    """Remove this owner's superseded plan from live and recovered prompts."""
    retained = []
    for message in messages:
        content = message.get('content')
        if (message.get('role') == 'system' and isinstance(content, str)
                and content in _RENDER_INSTRUCTION_VERSIONS):
            continue
        if message.get('role') in {'system', 'user'} and isinstance(content, str):
            try:
                value = json.loads(content)
            except (TypeError, ValueError):
                value = None
            if isinstance(value, dict):
                handoff = value.get('r2_handoff')
                corpus = value.get('corpus_context')
                if isinstance(handoff, dict) and handoff.get('handoff_id') == handoff_id:
                    continue
                if isinstance(corpus, dict) and corpus.get('selection_ref') == handoff_id:
                    continue
        retained.append(message)
    messages[:] = retained


def _valid_expression_example_wrapper(value):
    if (not isinstance(value, dict)
            or set(value) != {'original_expression_example', 'interpretation'}
            or not isinstance(value['interpretation'], str)):
        return False
    example = value['original_expression_example']
    if (not isinstance(example, dict)
            or set(example) != {'example_id', 'context', 'observed_next'}
            or not isinstance(example['example_id'], str)
            or not isinstance(example['context'], list)):
        return False
    for event in [*example['context'], example['observed_next']]:
        if (not isinstance(event, dict)
                or set(event) != {'speaker_alias', 'offset_seconds', 'text', 'content_known', 'source_ordinal'}
                or not isinstance(event['speaker_alias'], str)
                or type(event['offset_seconds']) not in (int, float)
                or not isinstance(event['text'], str)
                or type(event['content_known']) is not bool
                or type(event['source_ordinal']) is not int):
            return False
    return True


def provider_catalogue_view(catalogue, *, expression=False):
    result = deepcopy(catalogue)
    if not expression:
        result['behaviors'] = []
        result['expression_selection'] = 'deferred_to_R3; use empty behavior_refs'
        return result
    for item in result.get('behaviors', []):
        if not isinstance(item, dict):
            continue
        citation = item.get('citation')
        if (not isinstance(citation, dict) or citation.get('tier') != 'L3'
                or citation.get('selection_role') != 'optional_original_expression'
                or not isinstance(item.get('text'), str)):
            continue
        try:
            decoded = json.loads(item['text'])
        except (ValueError, TypeError):
            continue
        if (_valid_expression_example_wrapper(decoded)
                and decoded['original_expression_example']['example_id'] == citation.get('chunk_id')):
            item['text'] = decoded
    return result


def provider_corpus_context_view(corpus):
    """Project aligned optional examples only; never change committed owner data."""
    result = deepcopy(corpus)
    if not isinstance(result, dict):
        return result
    contexts, citations = result.get('context'), result.get('citations')
    if (not isinstance(contexts, list) or not isinstance(citations, list)
            or len(contexts) != len(citations)):
        return result
    # Reuse the same strict wrapper/citation predicate as the R2 provider view.
    projected = provider_catalogue_view({'behaviors': [
        {'text': text, 'citation': citation}
        for text, citation in zip(contexts, citations)]}, expression=True)
    result['context'] = [item['text'] for item in projected['behaviors']]
    return result


def alignment_messages(original_request, catalog, clean_payload):
    """Rebuild from source-owned request blocks; never accept model history."""
    from src.application.context_sources import source_from_message
    handle_id = catalog.get('current_source_id')
    if not isinstance(handle_id, str) or not handle_id:
        raise ValueError('Alignment requires the original current source owner')
    live_indices, catalog_indices = [], []
    for index, message in enumerate(original_request):
        if message.get('role') not in {'system', 'user'}:
            raise ValueError('Alignment cannot reuse provider history')
        marker = message.get('_context_source') or {}
        source = source_from_message(message, index=index)
        if source.kind in {'current_task_inputs', 'r2_handoff_catalog'}:
            if (source.source_type != 'untrusted_data' or source.compatibility is not None
                    or marker.get('trust', source.source_type) != source.source_type):
                raise ValueError('Alignment source declaration is inconsistent')
        if source.kind == 'current_task_inputs':
            ref = source.source_ref
            if (message.get('role') != 'user'
                    or not isinstance(ref, str)
                    or not (ref == 'operation:' + handle_id + ':participation-inputs'
                            or ref.startswith('r2-catalog:') and ref.endswith(':aligned-inputs'))):
                raise ValueError('Alignment current input has a foreign source owner')
            live_indices.append(index)
        elif source.kind == 'r2_handoff_catalog':
            ref = source.source_ref
            if (message.get('role') != 'user'
                    or not isinstance(ref, str) or not ref.startswith('r2-catalog:')):
                raise ValueError('Alignment catalogue has no original source owner')
            catalog_indices.append(index)
    if len(live_indices) != 1 or len(catalog_indices) != 1:
        raise ValueError('Alignment requires exactly one owned current input and catalogue')
    live_ref = original_request[live_indices[0]]['_context_source']['source_ref']
    original_catalog_ref = original_request[catalog_indices[0]]['_context_source']['source_ref']
    if (live_ref.startswith('r2-catalog:')
            and live_ref != original_catalog_ref + ':aligned-inputs'):
        raise ValueError('Alignment current input and catalogue have different source owners')
    messages = []
    for index, message in enumerate(original_request):
        if index == live_indices[0]:
            continue
        if index == catalog_indices[0]:
            messages.append(sourced_message({'role': 'user', 'content': json.dumps({'r2_handoff_catalog': provider_catalogue_view(catalog)}, ensure_ascii=False)}, kind='r2_handoff_catalog', source_ref='r2-catalog:' + catalog['catalog_id']))
        else:
            messages.append(deepcopy(message))
    messages.append({'role': 'system', 'content': (
        'Make a fresh participation and communication decision from these source-owned inputs. '
        'There is no prior decision or prior read evidence in this request. Choose REPLY, SILENT '
        'or REPEAT_PLUS_ONE freely; for REPLY adopt only the presented relevant observations and '
        'select fresh acts and refs. Existing read tools remain available within the same budget.')})
    messages.append(sourced_message({'role': 'user', 'content': json.dumps(clean_payload, ensure_ascii=False)}, kind='current_task_inputs', source_ref='r2-catalog:' + catalog['catalog_id'] + ':aligned-inputs'))
    return messages


def alignment_payload(source_base, owner_inputs):
    """Project source-tagged history by owner IDs, never by textual matching."""
    clean = deepcopy(source_base)
    excluded = set(owner_inputs['excluded_source_ids'])
    if (clean.get('current_audio_video_perception') or {}).get('source_handle_id') in excluded:
        clean.pop('current_audio_video_perception', None)
    referenced=clean.get('referenced_audio_video_perception')
    if isinstance(referenced,dict):
        source_ids={referenced.get('source_handle_id')}
        source_ids.update(((item.get('origin') or {}).get('quoted_source') or {}).get('handle_id')
            for item in referenced.get('reference_sources',[]) if isinstance(item,dict))
        if source_ids & excluded:clean.pop('referenced_audio_video_perception',None)
    quote = clean.get('root_quoted_media_perception')
    if isinstance(quote, dict) and ({quote.get('source_handle_id'),
                                  quote.get('quoted_source_handle_id')} & excluded):
        clean.pop('root_quoted_media_perception', None)
    forwards = clean.get('root_forwarded_media_perception')
    if isinstance(forwards, dict) and forwards.get('source_handle_id') in excluded:
        clean.pop('root_forwarded_media_perception', None)
    forwards = clean.get('root_forwarded_context')
    if isinstance(forwards, dict) and forwards.get('source_handle_id') in excluded:
        clean.pop('root_forwarded_context', None)
    for key in ('recent_conversation', 'conversation_timeline'):
        clean[key] = [item for item in clean.get(key, []) if item.get('source_handle_id') not in excluded]
    effective = clean.get('effective_task_inputs')
    if isinstance(effective, dict):
        # R3 receives native observation-only background independently of task
        # authority. This fresh R2 view must still exclude sources removed
        # from its own private inference closure, including their nested copy.
        for key in ('observation_context', 'unadopted_observations'):
            if key in effective:
                effective[key] = [item for item in effective[key]
                                  if item.get('source_handle_id') not in excluded]
        # Filtering produces an informational model view, not the original
        # full native projection certified by this hash. Never rewrite owner
        # state or reuse its full-projection receipt for the filtered bytes.
        effective.pop('projection_sha256', None)
    # These optional summaries were computed from the wider source view. The
    # retained raw timeline/root/accepted inputs supply the actual context.
    for key in ('participants', 'recent_agent_messages', 'recent_agent_message_projections', 'recent_agent_message_share',
                'recent_window_counts', 'topic_continuity', 'conversation_continuity',
                'turn_taking_context', 'rotating_behavior_advisor', 'social_experience',
                'historical_conversation_memory', 'archive_warm_context'):
        clean.pop(key, None)
    # archive.last_summary recursively combines model-written summaries and
    # completed turns; its owner discards summarized batches and stores no
    # native source closure. It cannot be filtered or proved independent of an
    # excluded source. Withhold this aggregate only for clean replanning; the
    # retained raw history, accepted inputs/media and read tools remain usable.
    clean.update({key: deepcopy(value) for key, value in owner_inputs.items() if key != 'excluded_source_ids'})
    scene = source_base.get('conversation_scene')
    if isinstance(scene, dict) and scene.get('sources'):
        from .qq_identity_context import conversation_scene
        # The scene is another original-source view. A clean replan must not
        # retain an excluded quote or names through this nested copy.
        original_effective = source_base.get('effective_task_inputs') or {}
        original_records = [*source_base.get('conversation_timeline', []),
            *original_effective.get('observation_context', []), *original_effective.get('unadopted_observations', [])]
        excluded_native_ids = {str(native_id) for record in original_records
            if record.get('source_handle_id') in excluded
            for native_id in [record.get('message_id'), *record.get('message_ids', [])] if native_id is not None}
        native_quotes = []
        for source in scene['sources']:
            reference = source.get('reply_reference')
            if (not reference or reference['status'] not in ('resolved', 'withdrawn')
                    or reference.get('source_handle_id') in excluded or reference['message_id'] in excluded_native_ids):
                continue
            native_quotes.append({'status': 'resolved', 'message_id': reference['message_id'],
                'sender_qq': reference['author']['qq'],
                'sender_name': next(iter(reference['author']['names']), None),
                'content': reference['text'], '_source_handle_id': reference.get('source_handle_id'),
                'text_truncated': reference['text_truncated'], 'valid_for_action': reference['status'] != 'withdrawn'})
        root = scene['sources'][0]
        scene_payload = dict(clean)
        if not scene_payload.get('effective_task_inputs'):
            scene_payload.update(message=root['authored_text'], message_id=root['message_id'],
                sender_qq=root['author']['qq'], sender_name=next(iter(root['author']['names']), None),
                current_message_addressing={'addressed_to': root['called_account_ids'],
                    'reply_to': (root.get('reply_reference') or {}).get('message_id')})
        clean['conversation_scene'] = (conversation_scene(scene_payload, root['source_handle_id'],
            native_quotes=native_quotes, archive_id=scene.get('archive_id'), self_names=scene['self_account']['names'])
            if root['source_handle_id'] not in excluded else None)
    return clean
