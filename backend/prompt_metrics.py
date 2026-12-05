"""Non-authoritative request measurements; no prompt text or policy decisions."""
from datetime import datetime, timezone
import hashlib
import json
import os

DEFAULT_CONFIGURATION_VERSION = (os.environ.get('CHATBOT_PROMPT_CONFIGURATION_VERSION')
                                 or 'cache-longterm-20261024-v2')

SCHEMA = 'prompt.request-observation.v1'

def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':')).encode('utf-8')).hexdigest()

def request_observation(request_body, audit_context, request_id, *, endpoint, captured_at=None):
    context = audit_context or {}
    messages = request_body.get('messages') or []
    prefix = hashlib.sha256()
    segments = []
    availability = None
    for index, message in enumerate(messages):
        encoded = json.dumps(message, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        prefix.update(len(encoded).to_bytes(8, 'big'))
        prefix.update(encoded)
        segments.append({'index': index, 'role': message.get('role'), 'bytes': len(encoded),
            'fingerprint': hashlib.sha256(encoded).hexdigest(), 'prefix_fingerprint': prefix.hexdigest()})
        # Large JSON data messages need bounded sub-message evidence: a whole
        # message hash cannot locate a changed history/clock field. No text is saved.
        if len(encoded) >= 1024:
            segments[-1]['byte_prefix_fingerprints'] = {
                str(size): hashlib.sha256(encoded[:size]).hexdigest()
                for size in (1024, 4096, 16384, 65536) if size <= len(encoded)}
        # This is only a metric. It never grants permission or affects dispatch.
        try:
            value = json.loads(message.get('content') or '')
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict) and isinstance(value.get('tool_availability'), dict):
            availability = value['tool_availability']
    return {'schema': SCHEMA, 'request_id': request_id,
        'captured_at': captured_at or datetime.now(timezone.utc).isoformat(),
        'stage': context.get('stage') or context.get('surface') or 'unknown',
        'owner_scope': context.get('owner_scope'),
        'group_id': context.get('group_id') or context.get('group'),
        'conversation_id': context.get('conversation_id'),
        'operation_id': context.get('operation_id') or context.get('handle_id'),
        'model': request_body.get('model'), 'endpoint_fingerprint': fingerprint(endpoint),
        'configuration_version': context.get('prompt_configuration_version') or DEFAULT_CONFIGURATION_VERSION,
        'tools_fingerprint': fingerprint(request_body.get('tools') or []),
        'options_fingerprint': fingerprint({key: value for key, value in request_body.items()
                                            if key not in {'messages', 'tools'}}),
        'availability_fingerprint': fingerprint(availability) if availability is not None else None,
        'request_fingerprint': fingerprint(request_body), 'segments': segments,
        'usage_status': 'unknown', 'cache_hit_tokens': None, 'cache_miss_tokens': None}

def completed_observation(observation, usage, *, latency_ms, transport_attempts=1):
    values = usage if isinstance(usage, dict) else {}
    def count(key):
        value = values.get(key)
        return value if type(value) is int and value >= 0 else None
    hit, miss = count('prompt_cache_hit_tokens'), count('prompt_cache_miss_tokens')
    details = values.get('prompt_tokens_details')
    nested_present = isinstance(details, dict) and 'cached_tokens' in details
    nested = details.get('cached_tokens') if nested_present else None
    nested_valid = type(nested) is int and nested >= 0
    invalid = any(key in values and count(key) is None
                  for key in ('prompt_tokens', 'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens'))
    invalid = invalid or (nested_present and not nested_valid)
    if nested_valid:
        invalid = invalid or (hit is not None and hit != nested)
        hit = nested if hit is None else hit
    prompt = count('prompt_tokens')
    if prompt is not None:
        invalid = invalid or any(value is not None and value > prompt for value in (hit, miss))
        invalid = invalid or (hit is not None and miss is not None and hit + miss != prompt)
        # OpenAI reports the cached subset, not a separate uncached count.
        # Missing details never mean zero hits; derive only from explicit data.
        if nested_valid and miss is None and not invalid:
            miss = prompt - hit
    if invalid:
        hit = miss = None
    return {**observation, 'cache_hit_tokens': hit, 'cache_miss_tokens': miss,
        'usage_status': 'available' if hit is not None and miss is not None else 'unknown',
        'cache_usage_status': ('inconsistent' if invalid else
                               'available' if hit is not None and miss is not None else 'missing'),
        'reported_cache_counts': {
            'prompt_tokens': prompt, 'hit': count('prompt_cache_hit_tokens'),
            'miss': count('prompt_cache_miss_tokens'),
            'nested_hit': nested if nested_valid else None},
        'prompt_tokens': count('prompt_tokens'), 'completion_tokens': count('completion_tokens'),
        'latency_ms': latency_ms, 'transport_attempts': transport_attempts}

def observations(value):
    """Accept existing nested audit exports without counting their copies twice."""
    if isinstance(value, dict):
        if value.get('schema') == SCHEMA:
            yield value
        else:
            for nested in value.values():
                yield from observations(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from observations(nested)

def aggregate(records):
    unique = {}
    for row in records:
        identity = (row.get('endpoint_fingerprint'), row.get('request_id'))
        if not identity[1]:
            continue
        old = unique.get(identity)
        if old is None or (old.get('usage_status') != 'available' and row.get('usage_status') == 'available'):
            unique[identity] = row
    groups = {}
    for row in unique.values():
        timestamp = row.get('captured_at') or ''
        try:
            hour = datetime.fromisoformat(timestamp.replace('Z', '+00:00')).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:00Z')
        except (ValueError, TypeError):
            hour = 'unknown'
        keys = ('stage', 'owner_scope', 'group_id', 'model', 'endpoint_fingerprint', 'configuration_version')
        identity = (*[row.get(key) for key in keys], hour)
        group = groups.setdefault(identity, {**dict(zip(keys, identity)), 'hour_utc': hour,
            'requests': 0, 'cache_usage_unknown': 0, 'cache_hit_tokens': 0, 'cache_miss_tokens': 0,
            'prompt_tokens': 0, 'completion_tokens': 0, 'token_usage_unknown': 0, 'latencies_ms': []})
        group['requests'] += 1
        hit, miss = row.get('cache_hit_tokens'), row.get('cache_miss_tokens')
        if type(hit) is int and hit >= 0 and type(miss) is int and miss >= 0:
            group['cache_hit_tokens'] += hit
            group['cache_miss_tokens'] += miss
        else:
            group['cache_usage_unknown'] += 1
        prompt, completion = row.get('prompt_tokens'), row.get('completion_tokens')
        if type(prompt) is int and type(completion) is int:
            group['prompt_tokens'] += prompt
            group['completion_tokens'] += completion
        else:
            group['token_usage_unknown'] += 1
        latency = row.get('latency_ms')
        if type(latency) in (int, float) and latency >= 0:
            group['latencies_ms'].append(latency)
    for group in groups.values():
        denominator = group['cache_hit_tokens'] + group['cache_miss_tokens']
        group['cache_hit_ratio'] = group['cache_hit_tokens'] / denominator if denominator else None
        ordered = sorted(group.pop('latencies_ms'))
        group['latency_p50_ms'] = ordered[(len(ordered) - 1) // 2] if ordered else None
        group['latency_p95_ms'] = ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)] if ordered else None
    return {'schema': 'prompt.cache-report.v1', 'unique_requests': len(unique), 'groups': list(groups.values())}
