"""Search reply transport and visible execution status, not semantic validation."""
from copy import deepcopy
import json
import re
from contextlib import nullcontext
from .domain import DomainFault


def invalid():
    raise DomainFault(422, 'SEARCH_OUTPUT_CONTRACT_INVALID', 'validation',
                      'Search reply contract or execution-status disclosure changed')


def collect(store, principal, handle_id, facts, *, connection=None):
    """Only current native facts and explicitly committed R2 selected observations."""
    result = deepcopy(facts or [])
    if principal is None:
        return result
    with (nullcontext(connection) if connection is not None else store.connect()) as db:
        if connection is None:
            db.execute('BEGIN')
        receipt = store.committed_r2_handoff(principal, handle_id, connection=db)
        if receipt:
            for item in receipt['evidence']:
                row = db.execute('SELECT result_json,projection_json FROM context_compactions '
                    'WHERE compaction_id=? AND owner_scope=? AND handle_id=?',
                    (item['compaction_id'], principal.owner_scope, handle_id)).fetchone()
                if row is None:
                    invalid()
                value, projection = json.loads(row[0]), json.loads(row[1])
                if projection.get('tool_id') == 'web.search':
                    result.append({'tool_id': 'web.search', 'status': value.get('status'),
                                   'source_ref': 'context-compaction:' + item['compaction_id'],
                                   'stage': 'committed_r2_selected_read'})
    return result


def status(facts):
    searches = [f for f in facts or [] if f.get('tool_id') == 'web.search']
    if not searches:
        return None
    counts = {k: sum(f.get('status') == k for f in searches) for k in ('ok', 'failed', 'unknown')}
    counts['other'] = len(searches) - sum(counts.values())
    return {'attempts': len(searches), **counts, 'semantic_verified': False,
            'scope': 'current_runtime_and_committed_selected_r2_web_search_observations'}


def notice(observed):
    if observed is None or not (observed['failed'] or observed['unknown'] or observed['other']):
        return ''
    return ('检索状态：本轮搜索成功 {ok} 次，失败 {failed} 次，结果未知 {unknown} 次，'
            '其他未成功状态 {other} 次。以下正文未经过搜索证据核验。\n\n').format(**observed)


def protocol(facts):
    observed = status(facts)
    if observed is None:
        return None
    return {'version': 1, 'observed_search_status': observed,
        'optional_terminal_content_schema': {'runtime_output_evidence': {'reply': 'nonempty natural reply string', 'evidence': [
            {'reply_text': 'exact unique substring of reply', 'source_ref': 'original complete_result source_ref',
             'source_sha256': 'original expected_sha256', 'pointer': '/content/... JSON pointer to string',
             'quote': 'exact unique quote in that source string'}]}},
        'instruction': 'Normal plain-text answers remain accepted. To associate quotes with saved observations, '
            'you may instead return the optional terminal JSON envelope with the sole key runtime_output_evidence. '
            'Its value has exactly reply and evidence. Malformed explicit envelopes are rejected without a repair call. '
            'Tool calls still use the existing tool protocol. Empty evidence is allowed and means no verified association. '
            'Use existing complete_result references; never invent sources. Quote/pointer matching only checks association, '
            'not whether a paraphrase is true. Separate observed source statements from inference and unknowns. '
            'Do not claim failed searches succeeded. This protocol neither requires more tools nor requests another model round.'}


def parse_terminal(content):
    try:
        parsed = json.loads(content)
    except (ValueError, TypeError):
        # An explicit envelope must not silently degrade to visible protocol bytes.
        if (isinstance(content, str) and content.lstrip().startswith('{')
                and re.search(r'"runtime_output_evidence"\s*:', content)):
            invalid()
        return content, None
    if type(parsed) is not dict or 'runtime_output_evidence' not in parsed:
        return content, None
    if set(parsed) != {'runtime_output_evidence'}:
        invalid()
    parsed = parsed['runtime_output_evidence']
    if (type(parsed) is not dict or set(parsed) != {'reply', 'evidence'}
            or type(parsed['reply']) is not str or not parsed['reply'].strip()
            or parsed['reply'] != parsed['reply'].strip()
            or type(parsed['evidence']) is not list or len(parsed['evidence']) > 64):
        invalid()
    return parsed['reply'], deepcopy(parsed)


def prepare_result(output, envelope, facts):
    observed = status(facts)
    if observed is None:
        return output, {}
    if envelope is not None and envelope['reply'] != output:
        invalid()
    output = notice(observed) + output
    payload = deepcopy(envelope) if envelope is not None else {'reply': output, 'evidence': []}
    payload['reply'] = output
    return output, {'output_evidence': payload, 'output_search_status': observed,
                    'output_evidence_mode': 'model_associations' if envelope else 'unannotated_plain_text'}


def validate_commit(output, result, facts):
    observed = status(facts)
    if observed is None:
        if 'output_search_status' in result:
            invalid()
        return
    if (result.get('output_search_status') != observed or result.get('output') != output
            or not output.startswith(notice(observed)) or 'output_evidence' not in result):
        invalid()
