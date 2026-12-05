"""Collect complete provider SSE turns; partial tool calls are never executable."""
import json
from copy import deepcopy
from collections import deque


_CACHE_FIELDS = {
    'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens',
    'prompt_cache_write_tokens', 'cache_read_input_tokens',
    'cache_creation_input_tokens', 'cached_tokens',
}
_CACHE_READ_FIELDS = {
    'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens',
    'cache_read_input_tokens', 'cached_tokens',
}


class _UsageAccumulator:
    """Keep the latest counters, completing cache metadata only on one basis.

    Usage frames are snapshots, never deltas to add. A gateway may emit a
    detailed provider frame followed by a sparse billing summary. Missing
    fields do not erase that detail, but changing prompt size invalidates old
    cache counts. Contradictory cache reports for one prompt stay unknown;
    Every frame is merged, but only the first four and last four raw frames
    are retained. Per-token usage therefore cannot grow response metadata
    without bound or hide a conflict in an unsampled middle frame.
    """

    def __init__(self):
        self.merged, self.conflicts, self.disputed = {}, set(), set()
        self.count = 0
        self.first = []
        self.last = deque(maxlen=4)

    def add(self, current):
        self.count += 1
        if len(self.first) < 4:
            self.first.append(current)
        else:
            self.last.append(current)
        merged, conflicts, disputed = self.merged, self.conflicts, self.disputed
        if not isinstance(current, dict):
            # Malformed usage must not abort an otherwise complete answer.
            self.merged = {'prompt_tokens': None}
            disputed.update(_CACHE_FIELDS)
            conflicts.add('usage')
            return
        if ('prompt_tokens' in current and 'prompt_tokens' in merged and
                (type(current['prompt_tokens']) is not type(merged['prompt_tokens']) or
                 current['prompt_tokens'] != merged['prompt_tokens'])):
            for key in _CACHE_FIELDS:
                merged.pop(key, None)
            if isinstance(merged.get('prompt_tokens_details'), dict):
                merged['prompt_tokens_details'].pop('cached_tokens', None)
            disputed.clear()

        def update(target, source, prefix=''):
            for key, value in source.items():
                path = prefix + key
                cache_field = path in _CACHE_READ_FIELDS or path == 'prompt_tokens_details.cached_tokens'
                if cache_field and key in target and (
                        type(value) is not type(target[key]) or value != target[key]):
                    disputed.add(path)
                    conflicts.add(path)
                if cache_field and path in disputed:
                    target[key] = None
                elif isinstance(value, dict) and isinstance(target.get(key), dict):
                    update(target[key], value, path + '.')
                else:
                    target[key] = deepcopy(value)
        update(merged, current)
        # A conflicting alias must not be hidden by a valid alternate alias.
        # Only the affected prompt basis is poisoned; later prompt snapshots
        # may supply their own independently valid counters.
        if disputed:
            merged['prompt_cache_hit_tokens'] = None
            merged['prompt_cache_miss_tokens'] = None
            details = merged.setdefault('prompt_tokens_details', {})
            if isinstance(details, dict):
                details['cached_tokens'] = None

    def apply(self, result):
        if not self.count:
            return
        result['usage'] = self.merged
        if self.count > 1 or self.conflicts:
            events = self.first + list(self.last)
            result['afv2_usage_events'] = events
            result['afv2_usage_event_count'] = self.count
            result['afv2_usage_events_truncated'] = self.count - len(events)
        if self.conflicts:
            result['afv2_usage_conflicts'] = sorted(self.conflicts)


class CompletionTooLarge(ValueError):
    def __init__(self, limit, received):
        super().__init__("Completion stream exceeds configured response byte limit")
        self.limit, self.received = limit, received


def collect_completion(response, *, progress=lambda: None, max_bytes=None):
    result = {'choices': [{'index': 0, 'message': {'role': 'assistant'}, 'finish_reason': None}]}
    message = result['choices'][0]['message']
    calls = {}
    received = 0
    text_parts = {}
    usage = _UsageAccumulator()
    while True:
        # SSE framing is not generated completion content. Applying the old
        # JSON entity allowance to every repeated SSE envelope would shrink
        # long answers by an order of magnitude.
        line = response.readline()
        if not line:
            raise ConnectionError('Completion stream ended before DONE')
        line = line.strip()
        if line == b': afv2-upstream-progress':
            # The original local proxy emits this only for actual model deltas.
            progress()
            continue
        if not line.startswith(b'data:'):
            continue
        data = line[5:].strip()
        if data == b'[DONE]':
            if result['choices'][0].get('finish_reason') is None:
                raise ValueError('Completion stream has no terminal choice')
            for key, parts in text_parts.items():
                message[key] = ''.join(parts)
            if calls:
                message['tool_calls'] = [calls[i] for i in sorted(calls)]
            usage.apply(result)
            if max_bytes is not None:
                size = len(json.dumps(result, ensure_ascii=False).encode('utf-8'))
                if size > max_bytes:
                    raise CompletionTooLarge(max_bytes, size)
            return result
        event = json.loads(data)
        if event.get('error'):
            if event['error'].get('type') == 'TimeoutError':
                raise TimeoutError('Upstream completion stream stalled')
            status = event.get('http_status')
            if type(status) is int and 400 <= status <= 599:
                import io
                import urllib.error
                # A proxy can have sent HTTP 200 + progress before the provider
                # rejects the request. Preserve the actual upstream error.
                raise urllib.error.HTTPError('completion-stream', status, 'Upstream completion failed', {},
                    io.BytesIO(json.dumps({'error': event['error']}).encode('utf-8')))
            raise ConnectionError('Upstream completion stream failed')
        if 'afv2_completion' in event:
            # Original proxy restores dotted tool identities only after the
            # complete upstream call has arrived, before forwarding this unit.
            result = event['afv2_completion']
            message = result['choices'][0]['message']
            continue
        if event.get('usage') is not None:
            usage.add(event['usage'])
        for key in ('id', 'model'):
            if event.get(key) is not None:
                result[key] = event[key]
        for choice in event.get('choices') or []:
            if choice.get('index', 0) != 0:
                continue
            delta = choice.get('delta') or {}
            meaningful = False
            for key in ('content', 'reasoning_content'):
                value = delta.get(key)
                if value is not None:
                    if not isinstance(value, str):
                        raise ValueError('Invalid completion text delta')
                    text_parts.setdefault(key, []).append(value)
                    received += len(value.encode('utf-8'))
                    meaningful = meaningful or bool(value)
            for item in delta.get('tool_calls') or []:
                index = item['index']
                if type(index) is not int or index < 0:
                    raise ValueError('Invalid tool delta index')
                call = calls.setdefault(index, {'id': '', 'type': 'function', 'function': {'name': '', 'arguments': ''}})
                if item.get('id'):
                    call['id'] += item['id']
                for key in ('name', 'arguments'):
                    value = (item.get('function') or {}).get(key)
                    if value:
                        call['function'][key] += value
                        received += len(value.encode('utf-8'))
                        meaningful = True
            if choice.get('finish_reason') is not None:
                result['choices'][0]['finish_reason'] = choice['finish_reason']
                meaningful = True
            if max_bytes is not None and received > max_bytes:
                raise CompletionTooLarge(max_bytes, received)
            if meaningful:
                progress()
