"""Reference exact duplicate QQ background copies in the provider view only.

Three kinds of byte-identical repetition are folded, and only in the provider
view (the logical checkpoint messages are never changed):

1. A contextual ``archive_warm_context``/``lived_social_context`` block that
   is exactly equal to the same owner's
   ``current_turn_authority.archive_persona_context`` copy.
2. ``warm_context.overview`` when it is the same string as its own
   ``description`` (``archive_warm_memory.read_warm_context`` returns
   ``overview`` as a compatibility alias of ``description``).
3. The same description/overview alias within an explicitly opted-in R2
   participation input's ``archive_warm_context``.

Anything that differs (scope, time, text, operation, trust) stays visible so
the model can still see conflicts.
"""
from copy import deepcopy
import json
from collections.abc import Mapping

from .context_sources import SOURCE_KEY, source_from_message
from .context_json_order import ORDER_KEY, PARTICIPATION_PROFILE, ordered_json_content

SAME_TEXT_MARKER = 'same_text_as'


def _json_body(content):
    def unique_object(pairs):
        value={}
        for key,item in pairs:
            if key in value:
                raise ValueError('Ambiguous duplicate JSON key')
            value[key]=item
        return value
    def invalid_constant(value):
        raise ValueError('Non-finite JSON constant')
    try:
        return json.loads(content,object_pairs_hook=unique_object,parse_constant=invalid_constant)
    except (ValueError,TypeError):
        return None


def _same_json_value(left,right):
    # Python considers True == 1 and 1 == 1.0; their original JSON values are
    # different. Never replace one of those observations with the other.
    try:
        return (json.dumps(left,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
                == json.dumps(right,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False))
    except (TypeError,ValueError):
        return False


def _same_overview(warm):
    return (isinstance(warm, dict) and isinstance(warm.get('description'), str)
            and warm['description'].strip() != '' and warm.get('overview') == warm['description'])


def _fold_overview(warm):
    return {**warm, 'overview': {SAME_TEXT_MARKER: 'description'}}


def _eligible_source(message, kind, trust):
    source = message.get(SOURCE_KEY) or {}
    if not isinstance(source, Mapping):
        return None
    # source_type is authoritative at the actual wire boundary. A legacy trust
    # field that disagrees with it must not silently designate a dedupe anchor.
    if (message.get('role') != 'system' or source.get('kind') != kind
            or any(key in source and source[key] != trust for key in ('source_type', 'trust'))
            or source.get('native_role', 'system') != 'system'
            or ('scope' in source and not isinstance(source['scope'], Mapping))
            or ('attribution' in source and not isinstance(source['attribution'], Mapping))):
        return None
    effective=source_from_message(message)
    return effective if effective.source_type == trust else None


def _participation_source(message):
    """An explicit R2 owner opt-in, never inferred from user JSON fields."""
    marker = message.get(SOURCE_KEY)
    if not isinstance(marker, Mapping):
        return None
    source = source_from_message(message)
    ref = source.source_ref
    known_ref = any(ref.startswith(prefix) and ref.endswith(suffix)
                    and len(ref) > len(prefix) + len(suffix)
                    for prefix, suffix in [('operation:', ':participation-inputs'),
                                           ('r2-catalog:', ':aligned-inputs')])
    if (message.get('role') != 'user' or source.kind != 'current_task_inputs'
            or source.source_type != 'untrusted_data' or not known_ref
            or marker.get('native_role', 'user') != 'user'
            or any(key in marker and marker[key] != 'untrusted_data'
                   for key in ('source_type', 'trust'))
            or source.extra.get(ORDER_KEY) != {'profile': PARTICIPATION_PROFILE}):
        return None
    return source


def repeated_background_views(messages, *, retained_indices=None):
    """Provider-only views whose cross-message anchors cannot be evicted.

    ``retained_indices`` names messages guaranteed by the assembly owner to
    remain present. None means the entire input is retained, as in project_context.
    A bare content path is used only with one unambiguous current-turn root.
    """
    authorities = {}
    authority_bodies = {}
    bodies = {}
    authority_root_count = 0
    for index, message in enumerate(messages):
        body = _json_body(message.get('content', ''))
        if not isinstance(body, dict):
            continue
        bodies[index]=body
        if 'current_turn_authority' in body:
            authority_root_count += 1
        source=_eligible_source(message, 'current_turn_authority', 'attributed_input')
        if source is None or not source.source_ref.startswith('operation:') or not source.source_ref.endswith(':current-turn'):
            continue
        owner=source.source_ref[:-len(':current-turn')]
        authority = body.get('current_turn_authority') if isinstance(body, dict) else None
        if isinstance(authority, dict) and isinstance(authority.get('archive_persona_context'), dict):
            if retained_indices is None or index in retained_indices:
                authorities.setdefault(owner, []).append((authority,source))
            authority_bodies[index] = body
    views = {}
    for index, message in enumerate(messages):
        source=_eligible_source(message, 'contextual_fact', 'untrusted_data')
        if source is None or not source.source_ref.startswith('operation:') or ':context:' not in source.source_ref:
            continue
        body=bodies.get(index)
        if not isinstance(body, dict):
            continue
        replacements = {}
        authority = authorities.get(source.source_ref.split(':context:', 1)[0], [])
        if (authority_root_count == 1 and len(authority) == 1
                and _same_json_value(source.scope,authority[0][1].scope)
                and _same_json_value(source.attribution,authority[0][1].attribution)):
            context = authority[0][0]['archive_persona_context']
            for field, canonical in [('archive_warm_context', 'warm_context'), ('lived_social_context', 'social')]:
                value = body.get(field)
                # Equality includes archive scope, timestamps and the whole original
                # text. Different/stale values remain visible for conflict handling.
                if isinstance(value, dict) and value and _same_json_value(value,context.get(canonical)):
                    replacements[field] = {'same_content_at': 'current_turn_authority.archive_persona_context.' + canonical}
        warm = body.get('archive_warm_context')
        if 'archive_warm_context' not in replacements and _same_overview(warm):
            replacements['archive_warm_context'] = _fold_overview(warm)
        if replacements:
            views[index] = {**deepcopy(body), **replacements}
    for index, body in authority_bodies.items():
        context = body['current_turn_authority']['archive_persona_context']
        warm = context.get('warm_context')
        if _same_overview(warm):
            view = deepcopy(body)
            view['current_turn_authority']['archive_persona_context']['warm_context'] = _fold_overview(warm)
            views[index] = view
    # Participation has one native-user envelope, so it is intentionally not
    # eligible for cross-message authority references. Its own overview alias
    # can still reference its exact description without losing any observation.
    for index, message in enumerate(messages):
        body = bodies.get(index)
        if _participation_source(message) is None or not isinstance(body, dict):
            continue
        warm = body.get('archive_warm_context')
        if _same_overview(warm):
            views[index] = {**deepcopy(body), 'archive_warm_context': _fold_overview(warm)}
    return views


def apply_background_view(item, message, view, boundary_content):
    """Install a provider view on an already projected data message.

    Role-projected data retains its boundary wrapper; explicitly opted-in R2
    native user envelopes retain their original JSON ordering and role.
    Platform/task authority keeps its text.
    Returns True when the view was applied.
    """
    projected = {**message, 'content': json.dumps(view, ensure_ascii=False)}
    participation_source = _participation_source(message)
    if participation_source is not None:
        item['content'] = ordered_json_content(projected, participation_source)
    elif getattr(item, 'role_projected', False) and item.source.source_type != 'accepted_user_input':
        item['content'] = boundary_content(projected, item.source)
    else:
        return False
    item.content_projected = True
    item.projected_content = deepcopy(item['content'])
    return True
