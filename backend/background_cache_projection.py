"""Provider-only ordering for the two owned background summarizer contracts.

No cached model answers or stale state: each call still uses its current data.
JSON key order/whitespace changes, plus one exact duplicate snapshot reference.
All unique data and array order remain intact.
"""
from copy import deepcopy
import json
from src.application.context_payload_projection import _json_body, _same_json_value


def _ordered(value, first):
    return {key: value[key] for key in [*filter(value.__contains__, first),
            *(key for key in value if key not in first)]}


def social(messages):
    result = deepcopy(messages)
    required = {'identity','base_persona','interaction','prior_state','evolution_context',
                'description_review_required','contract'}
    if len(result) != 2 or result[1].get('role') != 'user':
        return result
    payload = _json_body(result[1].get('content'))
    if not isinstance(payload, dict) or not required <= payload.keys():
        return result
    evolution = payload.get('evolution_context')
    if isinstance(evolution, dict):
        payload['evolution_context'] = _ordered(evolution, ['evidence','current','current_source_ref'])
    state = payload.get('prior_state')
    if (isinstance(state, dict) and isinstance(evolution, dict)
            and isinstance(state.get('evolution'), dict)
            and _same_json_value(state['evolution'], evolution.get('current'))):
        state['evolution'] = {'same_content_at': 'evolution_context.current'}
    payload = _ordered(payload, ['base_persona','evolution_context','prior_state',
                                'identity','description_review_required','contract','interaction'])
    result[1]['content'] = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return result


def memory(payload):
    # The retained evidence catalog changes less often than the rewritten
    # summary. The clock and new interaction belong at the end of the prefix.
    payload = deepcopy(payload)
    original = deepcopy(payload)
    rule_key = 'source_catalog_scope_reference'
    rule = ("Only source_catalog rows with scope_ref='scope' take group_id and archive_id "
            "from top-level scope; no other scope fields are inherited. "
            "Rows without scope_ref do not inherit missing fields. This reference does not change source availability.")
    scope, catalog = payload.get('scope'), payload.get('source_catalog')
    if (isinstance(scope, dict) and isinstance(catalog, dict)
            and all(type(scope.get(key)) is str and scope[key] for key in ('group_id', 'archive_id'))
            and (rule_key not in payload or payload[rule_key] == rule)
            and (rule_key in payload or not any(isinstance(row, dict) and 'scope_ref' in row
                                               for row in catalog.values()))):
        changed = False
        for key, row in catalog.items():
            if (not isinstance(row, dict) or 'scope_ref' in row
                    or not all(type(row.get(field)) is str and row[field] == scope[field]
                               for field in ('group_id', 'archive_id'))):
                continue
            catalog[key] = {field: value for field, value in row.items()
                            if field not in {'group_id', 'archive_id'}}
            catalog[key]['scope_ref'] = 'scope'
            changed = True
        if changed:
            payload[rule_key] = rule
            def size(value):
                return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
            if size(payload) >= size(original):
                payload = original
    return _ordered(payload, ['scope',rule_key,'source_catalog','previous_memory',
                              'previous_warm_context','coverage','new_turns','snapshot_time'])
