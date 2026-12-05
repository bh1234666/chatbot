"""Source-grounded requirement proposals; never an executor or completion judge.

Semantic decomposition belongs to the original R2/R3 turns. These helpers only
validate source provenance and supported deterministic observation predicates.
"""
from copy import deepcopy
import hashlib
import json
import math


SUPPORTED_READ_TOOLS = frozenset({'python.calculate', 'network.fetch', 'workspace.read', 'artifact.read'})


def source_hash(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def valid_execution_request(value):
    if type(value) is not dict or type(value.get('mode')) is not str or value['mode'] not in {'TASK', 'GOAL'}:
        return False
    if value['mode'] == 'TASK':
        return set(value) == {'mode'}
    return (set(value) in ({'mode'}, {'mode', 'requirements'})
            and ('requirements' not in value or type(value['requirements']) is list))


def validate_requirements(value, source):
    if not isinstance(source, str) or not source.strip():
        raise ValueError('requirement source is unavailable')
    if type(value) is not list or not 1 <= len(value) <= 64:
        raise ValueError('requirements must be a bounded nonempty list')
    result = []
    identities = set()
    for item in value:
        if type(item) is not dict or set(item) != {'id', 'source_quote', 'source_start', 'predicate'}:
            raise ValueError('requirement must contain only id/source_quote/source_start/predicate')
        identity, quote, start = item['id'], item['source_quote'], item['source_start']
        if (not isinstance(identity, str) or not identity or len(identity) > 100 or identity in identities
                or not isinstance(quote, str) or not quote.strip() or type(start) is not int or start < 0
                or source[start:start+len(quote)] != quote):
            raise ValueError('requirement identity or exact source span differs')
        predicate = item['predicate']
        if type(predicate) is not dict or predicate.get('kind') not in {'tool_observation', 'unverified', 'output_value'}:
            raise ValueError('unsupported requirement predicate must be explicitly unverified')
        if predicate['kind'] == 'unverified':
            if set(predicate) != {'kind', 'reason'} or not isinstance(predicate['reason'], str) or not predicate['reason'].strip():
                raise ValueError('unverified requirement needs its unresolved reason')
        elif predicate['kind'] == 'output_value':
            if (set(predicate) != {'kind', 'dependencies', 'pointer', 'aggregation', 'label'}
                    or type(predicate['dependencies']) is not list or not predicate['dependencies']
                    or any(not isinstance(x, str) or not x for x in predicate['dependencies'])
                    or len(set(predicate['dependencies'])) != len(predicate['dependencies'])
                    or not isinstance(predicate['pointer'], str) or not predicate['pointer'].startswith('/')
                    or predicate['aggregation'] not in {'identity', 'sum'}
                    or not isinstance(predicate['label'], str) or not predicate['label'].strip()
                    or predicate['label'] not in source
                    or (predicate['aggregation'] == 'identity' and len(predicate['dependencies']) != 1)):
                raise ValueError('output value requires source label and explicit observed-value dependencies')
        else:
            if (set(predicate) != {'kind', 'tool_id', 'arguments'}
                    or predicate['tool_id'] not in SUPPORTED_READ_TOOLS
                    or type(predicate['arguments']) is not dict or not predicate['arguments']):
                raise ValueError('observation predicate needs a supported tool and explicit input constraints')
            # JSON can never contain executable predicates or parser callables.
            try:
                encoded = json.dumps(predicate['arguments'], allow_nan=False, ensure_ascii=False)
            except (TypeError, ValueError):
                raise ValueError('argument constraints are not closed JSON') from None
            if len(encoded) > 16000:
                raise ValueError('argument constraints exceed the original bounded proposal')
            required = {'python.calculate': 'expression', 'network.fetch': 'url',
                        'workspace.read': 'path', 'artifact.read': 'artifact_ref'}[predicate['tool_id']]
            if not isinstance(predicate['arguments'].get(required), str) or not predicate['arguments'][required].strip():
                raise ValueError('observation predicate omits its specific input identity')
        identities.add(identity)
        result.append(deepcopy(item))
    return result


def validate_dependencies(requirements):
    by_id = {item['id']: item for item in requirements}
    for item in requirements:
        predicate = item['predicate']
        if predicate['kind'] == 'output_value':
            if any(ref not in by_id or by_id[ref]['predicate']['kind'] != 'tool_observation'
                   for ref in predicate['dependencies']):
                raise ValueError('output values must depend on actual observation requirements')


def validate_review(value, source, proposed):
    if type(value) is not dict or set(value) != {'source_sha256', 'requirements'}:
        raise ValueError('requirement review must bind the exact original source')
    if value['source_sha256'] != source_hash(source):
        raise ValueError('requirement review source hash differs')
    reviewed = validate_requirements(value['requirements'], source)
    validate_dependencies(reviewed)
    by_id = {item['id']: item for item in reviewed}
    for previous in proposed:
        current = by_id.get(previous['id'])
        if current is None or current['source_quote'] != previous['source_quote'] or current['source_start'] != previous['source_start']:
            raise ValueError('R3 cannot delete or replace an admitted source requirement')
        if previous['predicate']['kind'] != 'unverified' and current['predicate'] != previous['predicate']:
            raise ValueError('R3 cannot weaken an admitted supported requirement')
    return reviewed


def arguments_match(requirement, call, canonical_tool_id):
    predicate = requirement['predicate']
    if predicate['kind'] != 'tool_observation' or predicate['tool_id'] != canonical_tool_id:
        return False
    try:
        arguments = call.get('function', {}).get('arguments')
        arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
    except (TypeError, ValueError):
        return False
    if type(arguments) is not dict:
        return False
    # Type-sensitive canonical JSON prevents True == 1 and records the exact
    # model-proposed input, rather than matching only the tool name or count.
    canonical = lambda x: json.dumps(x, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    try:
        return all(key in arguments and canonical(arguments[key]) == canonical(value)
                   for key, value in predicate['arguments'].items())
    except (TypeError, ValueError):
        return False


def review_instruction(source, proposed):
    return {'source_text': source, 'source_sha256': source_hash(source), 'proposed_requirements': proposed,
        'instruction': (
            'Before executing this GOAL, inspect the entire original source for omitted work, constraints, '
            'and outputs. Return content as a JSON object with goal_requirements_review containing '
            'source_sha256 and requirements. Each requirement has id, exact source_quote, zero-based '
            'source_start, and predicate. You may retain and add requirements; never remove or weaken '
            'an existing supported requirement. predicate is {kind:tool_observation,tool_id,arguments} '
            'for a supported original read capability with specific input constraints, or '
            '{kind:output_value,dependencies:[observation requirement ids],pointer:JSON pointer into original content,'
            'aggregation:identity|sum,label:exact original source label} for exact observed scalar/content '
            'reporting or numeric totals. For final reporting return only a JSON object '
            '{goal_output_bindings:[all output_value requirement ids in their accepted order]}; '
            'the original output owner resolves the actual values and renders each source label and value. '
            'Do not supply guessed values or append a second free-text answer. This represents exact '
            'observed-value reporting only, not free-form paraphrase or factual verification semantics. '
            'Use {kind:unverified,reason} for anything not represented by a supported deterministic predicate. '
            'Do not silently classify unsupported requested work as fulfilled or omit it. '
            'You may propose the first original tool_calls in this same response. '
            'Source spans prove provenance only, not semantic completeness. Never provide status, '
            'receipt ids, proof ids, permissions or a completion claim in this proposal.')}


def observed_value(content, pointer):
    value = content
    for part in pointer.split('/')[1:]:
        key = part.replace('~1', '/').replace('~0', '~')
        if isinstance(value, dict):
            value = value[key]
        elif isinstance(value, list) and key.isdigit():
            value = value[int(key)]
        else:
            raise ValueError('observed content pointer does not resolve')
    if type(value) not in {str, int, float} or isinstance(value, float) and not math.isfinite(value):
        raise ValueError('output predicate needs a finite scalar or exact content string')
    return value


def render_output_value(predicate, observed_contents):
    values = [observed_value(observed_contents[ref], predicate['pointer']) for ref in predicate['dependencies']]
    if predicate['aggregation'] == 'sum':
        if any(type(x) not in {int, float} for x in values):
            raise ValueError('only actual numeric observations may be aggregated')
        value = sum(values)
    else:
        value = values[0]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError('aggregate must be finite')
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    rendered = str(value)
    if not rendered:
        raise ValueError('empty observed output is not a fulfilled report')
    return predicate['label'] + '：' + rendered


def render_output_values(requirements, observed_contents):
    outputs = [r for r in requirements if r['predicate']['kind'] == 'output_value']
    if not outputs:
        raise ValueError('there is no accepted deterministic output requirement')
    return '\n'.join(render_output_value(r['predicate'], observed_contents) for r in outputs)


def output_value_matches(predicate, observed_contents, output):
    try:
        return output == render_output_value(predicate, observed_contents)
    except (KeyError, IndexError, ValueError, TypeError):
        return False
