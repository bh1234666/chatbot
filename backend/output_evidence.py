"""Optional output-to-observation associations in original publication transactions.

Uses only the original task-scoped ToolResultReader; never certifies semantics.
Resolved source spans address decoded JSON string values, not JSON bytes.
"""
import hashlib
import json
import re
from backend.domain import DomainFault
from backend.tool_result_reader import ToolResultReader

FIELDS = {'reply_text', 'source_ref', 'source_sha256', 'pointer', 'quote'}

def invalid():
    raise DomainFault(422, 'OUTPUT_EVIDENCE_INVALID', 'validation',
                      'Invalid output-to-observation association')

def span(text, quote):
    if type(quote) is not str or not quote or len(quote) > 12000:
        invalid()
    first = text.find(quote)
    if first < 0 or text.find(quote, first + 1) >= 0:
        invalid()
    return [first, first + len(quote)]

def leaf(document, pointer):
    if type(pointer) is not str or len(pointer) > 2000 or not pointer.startswith('/'):
        invalid()
    value = document
    for raw in pointer[1:].split('/'):
        if re.search(r'~(?![01])', raw):
            invalid()
        key = raw.replace('~1', '/').replace('~0', '~')
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and re.fullmatch(r'0|[1-9][0-9]*', key) and int(key) < len(value):
            value = value[int(key)]
        else:
            invalid()
    if type(value) is not str:
        invalid()
    return value

def validate(store, principal, handle_id, payload, *, final_output, connection=None):
    # Called after all mutating output observers, using the eventual commit text.
    if type(payload) is not dict or set(payload) != {'reply', 'evidence'}:
        invalid()
    reply, items = payload['reply'], payload['evidence']
    if (type(reply) is not str or not reply or reply != final_output
            or type(items) is not list or not 0 <= len(items) <= 64
            or (items and len(reply) > 32000)):
        invalid()
    reader, resolved, cache = ToolResultReader(store), [], {}
    for item in items:
        if type(item) is not dict or set(item) != FIELDS:
            invalid()
        if type(item['source_ref']) is not str or type(item['source_sha256']) is not str:
            invalid()
        reply_span = span(reply, item['reply_text'])
        key = item['source_ref'], item['source_sha256']
        if key not in cache:
            parts, offset = [], 0
            while True:
                page = reader.read(principal, handle_id, {'source_ref': key[0],
                    'expected_sha256': key[1], 'offset': offset, 'max_chars': 12000}, connection=connection)['content']
                if page['format'] != 'tool_result_json' or page['total_chars'] > 1000000:
                    invalid()
                parts.append(page['text'])
                offset += len(page['text'])
                if not page['has_more']:
                    break
                if not page['text']:
                    invalid()
            cache[key] = json.loads(''.join(parts))
        source_span = span(leaf(cache[key], item['pointer']), item['quote'])
        resolved.append({**item, 'reply_span': reply_span, 'source_span': source_span,
                         'source_span_coordinate': 'decoded_json_pointer_string_codepoints'})
    bound = {'reply': reply, 'evidence': resolved}
    return {'payload': bound, 'reply_and_evidence_sha256': hashlib.sha256(
        json.dumps(bound, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
        'association_verified': bool(resolved), 'semantic_verified': False,
        'factual_coverage_verified': False, 'publication_authorized': False,
        'source_scope': 'saved_tool_observation_excerpt_only'}


def bind_commit(store, connection, handle_id, owner_scope, actor_id, output, result, principal):
    """Optional association validation owned by the original publication transaction."""
    from copy import deepcopy
    if 'output_evidence' not in result:
        if 'output_evidence_binding' in result:
            invalid()
        return result
    if (principal is None or principal.owner_scope != owner_scope
            or principal.principal_id != actor_id or not connection.in_transaction):
        invalid()
    # Own the exact metadata subsequently stored/published; never trust a supplied verdict.
    clean = deepcopy(result)
    if clean.get('output') != output:
        invalid()
    clean['output_evidence_binding'] = validate(store, principal, handle_id,
        clean['output_evidence'], final_output=output, connection=connection)
    return clean
