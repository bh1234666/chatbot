"""Lossless JSON key ordering explicitly selected by an input's source owner.

This is a provider serialization policy, not provenance discovery. No text or
field name can grant an instruction role. Logical checkpoints remain byte-for-
byte unchanged; source owners still refresh, filter and authorize their views.
"""
from __future__ import annotations

from copy import deepcopy
import json
from typing import Any, Mapping

from .context_sources import SOURCE_KEY, SourceEnvelope, source_from_message


ORDER_KEY = 'provider_json_order'
PARTICIPATION_PROFILE = 'qq-participation-live.v1'

# Only these exact code-owned top-level explanations qualify as fixed prefix
# material. Unknown or edited same-name fields stay with the live data. Nested
# instructions remain in place: moving them would change their consumer shape.
PARTICIPATION_FIXED_FIELDS = {
    'reply_projection_semantics': 'context_projection describes only the prompt excerpt of receipt-confirmed visible text. Its projected_text_truncated flag does not mean QQ delivery was incomplete; delivery_status retains the actual APPLIED/PARTIALLY_APPLIED outcome. Lengths count visible text, not an unsent draft. These are observation metadata, not new tasks.',
    'focus_instruction': 'Root and accepted_inputs are sources claimed for processing; they do not by themselves establish a reply or execution commitment. Current focus identifies the latest claimed input. Consider all these sources when deciding participation and choose act targets by exact source_handle_id, not by display name. In active_task_state, inbox_processing records inlet/dispatch state; admitted_execution identifies an existing TASK/GOAL admission whose unfinished work remains relevant. Other operation states are preserved without inferring a commitment.',
    'history_coverage': {'complete_archive': False, 'source_window_limit': 84,
                         'timeline_limit': 168, 'retrieval_tool': 'memory.retrieve'},
}
PARTICIPATION_HISTORY_FIELDS = (
    'historical_conversation_memory', 'conversation_timeline', 'recent_conversation',
)


def attach_participation_json_order(message: Mapping[str, Any]) -> dict[str, Any]:
    """Opt in only from the source-owning QQ participation input producer."""
    source = source_from_message(message)
    if (not isinstance(message.get(SOURCE_KEY), Mapping)
            or source.kind != 'current_task_inputs' or source.native_role != 'user'
            or source.source_type != 'untrusted_data'):
        raise ValueError('Participation JSON ordering requires its original untrusted user source')
    result = deepcopy(dict(message))
    result[SOURCE_KEY][ORDER_KEY] = {'profile': PARTICIPATION_PROFILE}
    return result


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Repeated JSON key cannot be projected losslessly')
        value[key] = item
    return value


def _invalid_constant(value):
    raise ValueError('Non-JSON constant: ' + value)


def ordered_json_content(message: Mapping[str, Any], source: SourceEnvelope) -> str | None:
    """Reorder a known owner's JSON object, or preserve its original bytes.

    All values and nesting stay intact. History is not cached independently:
    each projection uses the current logical owner view, including withdrawals,
    scope, record IDs, watermarks, claims and exact reread references.
    """
    if (source.extra.get(ORDER_KEY) != {'profile': PARTICIPATION_PROFILE}
            or source.kind != 'current_task_inputs' or source.native_role != 'user'
            or source.source_type != 'untrusted_data'):
        return None
    text = message.get('content')
    if not isinstance(text, str):
        return None
    try:
        payload = json.loads(text, object_pairs_hook=_unique_object,
                             parse_constant=_invalid_constant)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    # JSON types matter here (False must not match 0 through Python equality).
    keys = [key for key, value in PARTICIPATION_FIXED_FIELDS.items()
            if key in payload and json.dumps(payload[key], sort_keys=True) ==
            json.dumps(value, sort_keys=True)]
    keys += [key for key in PARTICIPATION_HISTORY_FIELDS if key in payload]
    keys += [key for key in payload if key not in keys]
    return json.dumps({key: payload[key] for key in keys},
                      ensure_ascii=False, separators=(',', ':'))


__all__ = ['ORDER_KEY', 'PARTICIPATION_PROFILE', 'attach_participation_json_order',
           'ordered_json_content']
