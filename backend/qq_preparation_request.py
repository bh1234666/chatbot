"""R2 control requests; these are neither replies nor authorization grants."""
from __future__ import annotations

import json

KEY = 'preparation_request'
STATE_KEY = 'tool_access_request'

INSTRUCTION = (
    'If the current user request needs missing original content or an actual tool action, '
    'do not claim the file is unreadable or ask for re-upload merely because it has not been read. '
    'Use artifact.search to locate an earlier same-conversation file, document.extract for document '
    'text, artifact.read for content windows, and authorized workspace.list/search/read for deeper '
    'project paths. Retrieve missing sections and paginated results yourself when available. '
    'This standalone response cannot execute tools yet. To request the original owner to admit '
    'this same unsent request as work, return ONLY this JSON control object, with no content_plan, '
    'reply text or tool_calls: {"preparation_request":{"tool_ids":["exact authorized tool id"], '
    '"reason":"specific missing evidence or action","source_quote":"verbatim continuous quote '
    'from the current participant request","source_handle_id":"current operation id"}}. '
    'Choose only tools in the supplied authorized catalog that are currently enabled. '
    'This requests execution admission, never invents permissions, mounts or a successful result. '
    'Do not request unavailable tools repeatedly; use the returned owner diagnosis to change method. '
    'Workspace tools remain within the original project scope; do not bypass it through Python or '
    'absolute paths. Ordinary conversation still returns the normal content plan.'
)


def instruction(handle_id, schemas):
    catalog = [{'tool_id': item['function']['name'],
                'description': str(item['function'].get('description') or '')[:240]}
               for item in schemas or []]
    return INSTRUCTION + '\n' + json.dumps({
        'current_operation_id': handle_id, 'authorized_request_catalog': catalog}, ensure_ascii=False)


def parse(response):
    """Return None for normal R2 output; reject malformed control envelopes."""
    raw = response.get('content')
    if not isinstance(raw, str):
        return None
    duplicates = []
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                duplicates.append(key)
            result[key] = value
        return result
    try:
        data = json.loads(raw, object_pairs_hook=pairs)
    except ValueError:
        if '"' + KEY + '"' in raw:
            raise ValueError('Tool request must be one complete JSON control envelope') from None
        return None
    if type(data) is not dict or KEY not in data:
        return None
    if (duplicates or set(data) != {KEY} or response.get('tool_calls')
            or response.get('finish_reason') not in (None, 'stop')):
        raise ValueError('Tool request cannot contain duplicate keys, tool calls or a final reply')
    request = data[KEY]
    if (type(request) is not dict
            or set(request) != {'tool_ids', 'reason', 'source_quote', 'source_handle_id'}
            or type(request.get('tool_ids')) is not list or not request['tool_ids']
            or len(request['tool_ids']) > 32
            or any(type(tool) is not str or not tool.strip() or len(tool) > 200
                   for tool in request['tool_ids'])
            or len(set(request['tool_ids'])) != len(request['tool_ids'])
            or any(type(request.get(key)) is not str or not request[key].strip()
                   for key in ('reason', 'source_quote', 'source_handle_id'))
            or any(len(request[key]) > 4000 for key in ('reason', 'source_quote'))
            or len(request['source_handle_id']) > 200):
        raise ValueError('Tool request needs exact tool IDs, a reason and the original source binding')
    return request


def validate_catalog(request, handle_id, catalog, availability):
    if request['source_handle_id'] != handle_id:
        return {'code': 'PREPARATION_TOOL_REQUEST_SOURCE_MISMATCH',
                'instruction': 'Use only the current operation and its original participant request.'}
    available = set(availability.enabled_tool_ids)
    refused = {tool: availability.decision(tool)['reason'] for tool in request['tool_ids']
               if tool not in available}
    if refused:
        return {'code': 'PREPARATION_TOOL_REQUEST_UNAVAILABLE', 'requested_tools': refused,
                'available_tool_ids': list(availability.enabled_tool_ids),
                'catalog_fingerprint': catalog.catalog_fingerprint,
                'instruction': 'No tools were granted or executed. Choose an enabled tool and change '
                    'method; do not repeat this denied request or treat unread content as unreadable.'}
    return None
