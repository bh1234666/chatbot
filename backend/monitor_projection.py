"""Bounded display DTOs for an already-authorized operation, never a checkpoint dump."""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


_PRIVATE = re.compile(r"(?i)(?:secret|password|passwd|credential|authorization|cookie|api[_-]?key|access[_-]?token|refresh[_-]?token|csrf|private[_-]?key|prompt|reasoning|thought|instructions|messages|headers|environment|^env$)")
_CREDENTIAL = re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|secret|authorization|cookie|credential|csrf)[\"']?\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)")
_URL_PRIVATE = re.compile(r'(?i)(?:token|key|secret|password|credential|signature|authorization|session|cookie|nonce|^sig$|^auth$|^code$)')
_URL = re.compile(r"https?://[^\s<>\"']+")
_ARGUMENTS = frozenset({
    'query', 'queries', 'url', 'urls', 'path', 'paths', 'file_path', 'relative_path',
    'cwd', 'argv', 'command', 'code', 'expression', 'text', 'content', 'filename',
    'selector', 'pattern', 'line', 'start_line', 'end_line', 'limit', 'max_results',
    'timeout_seconds', 'timeout_ms', 'language', 'format', 'operation', 'action',
    'artifact_ref', 'artifact_id', 'source_ref', 'title', 'message', 'target',
    'engine', 'domains', 'max_chars', 'offset', 'find', 'include_links',
    'links_offset', 'max_links', 'recency_days',
})
_RESULTS = frozenset({
    'text', 'output', 'stdout', 'stderr', 'summary', 'message', 'error', 'code',
    'results', 'items', 'links', 'title', 'url', 'snippet', 'description', 'content',
    'status', 'outcome', 'exit_code', 'result', 'value', 'path', 'filename',
    'artifact_ref', 'artifact_id', 'media_type', 'size', 'count', 'total',
    'truncated', 'partial', 'reason', 'retryable', 'details', 'elapsed_ms',
    'duration_ms', 'latency_ms', 'source', 'warnings', 'error_class',
    'attempts', 'engine', 'requested_engine', 'result_count', 'decoding', 'provenance',
    'http_status', 'failure_category', 'format', 'offset', 'total_chars', 'has_more',
    'preview_note', 'preview_error', 'projection_truncated',
})
_EVENTS = frozenset({
    'message', 'text', 'output', 'reason', 'code', 'status', 'stage', 'iteration',
    'tool_id', 'canonical_tool_id', 'wire_tool_id', 'call_id', 'error', 'diagnostic',
    'latency_ms', 'elapsed_ms', 'duration_ms', 'outcome', 'model', 'rejections',
    'retryable', 'attempt', 'event', 'phase', 'progress', 'completed', 'total',
    'ticket_id', 'state', 'background_search', 'foreground_timeout_seconds',
    'engine', 'requested_engine', 'result_count', 'failure_category', 'http_status',
    'query', 'url',
})


def object_value(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def safe_text(value: Any, limit: int = 6000) -> str:
    text = str(value or '')

    def clean_url(match):
        try:
            parsed = urlsplit(match.group())
            host = parsed.netloc.rsplit('@', 1)[-1]
            query = [(key, '[REDACTED]' if _URL_PRIVATE.search(key) else val)
                     for key, val in parse_qsl(parsed.query, keep_blank_values=True)]
            # URL fragments can carry access credentials; they are not needed to inspect a request.
            return urlunsplit((parsed.scheme, host, parsed.path, urlencode(query), ''))
        except ValueError:
            return '[invalid URL]'

    text = _URL.sub(clean_url, text)
    text = re.sub(r'(?i)\bBearer\s+[^\s,;]+', 'Bearer [REDACTED]', text)
    text = re.sub(r'\bsk-[A-Za-z0-9_-]{8,}\b', '[REDACTED]', text)
    text = _CREDENTIAL.sub(r'\1[REDACTED]', text)
    text = re.sub(r'(?i)(--(?:api[_-]?key|token|password|secret|credential)(?:=|\s+))(?:"[^"]*"|\S+)', r'\1[REDACTED]', text)
    text = re.sub(r'(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----', '[REDACTED]', text)
    return text if len(text) <= limit else text[:limit] + '\n…（内容过长，已截取）'


def public_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 5:
        return '…（已折叠更深内容）'
    if isinstance(value, dict):
        return {safe_text(key, 100): public_value(item, depth=depth + 1)
                for key, item in list(value.items())[:40]
                if not _PRIVATE.search(str(key)) and str(key).lower() not in {'token', 'key', 'sig', 'signature'}}
    if isinstance(value, (list, tuple)):
        rows, redact_next = [], False
        for item in value[:30]:
            rows.append('[REDACTED]' if redact_next else public_value(item, depth=depth + 1))
            redact_next = isinstance(item, str) and item.startswith('-') and (
                bool(_PRIVATE.search(item)) or item.lower().lstrip('-') in {'token', 'key'}) and '=' not in item
        if len(value) > 30:
            rows.append(f'…（另有 {len(value) - 30} 项）')
        return rows
    return safe_text(value, 4000) if isinstance(value, str) else value if isinstance(value, (int, float, bool)) or value is None else None


def _fields(value: Any, fields: frozenset) -> dict:
    return public_value({key: item for key, item in object_value(value).items() if key in fields})


def event_view(event: dict) -> dict:
    return {key: event.get(key) for key in ('seq', 'event', 'created_at')} | {
        'data': _fields(event.get('data'), _EVENTS)}


def saved_result_loader(store, principal, handle_id):
    """Read only exact persisted references through the existing task/hash owner.

    No new tool execution, network request or database-wide receipt lookup.
    The UI needs a summary, not unbounded paging of full document bodies.
    """
    from .domain import DomainFault
    from .tool_result_reader import ToolResultReader
    reader, cache = ToolResultReader(store), {}

    def load(pointer):
        args = object_value(pointer.get('arguments') or pointer)
        key = (args.get('source_ref'), args.get('expected_sha256'))
        if not all(isinstance(item, str) for item in key):
            return {}
        if key in cache:
            return cache[key]
        request = {'source_ref': key[0], 'expected_sha256': key[1], 'offset': 0, 'max_chars': 12000}
        chunks = []
        try:
            for _ in range(4):
                page = reader.read(principal, handle_id, request)['content']
                chunks.append(page['text'])
                if not page.get('has_more'):
                    cache[key] = object_value(''.join(chunks))
                    return cache[key]
                request['offset'] = page['offset'] + len(page['text'])
            value = {'content': {'preview_note': '已保存结果超过监控预览范围，保留现有摘要。'}}
        except DomainFault as error:
            value = {'content': {'preview_note': '保存的结果当前不可读取。', 'preview_error': error.code}}
        cache[key] = value
        return value
    return load


def _result_fields(result, load_saved=None):
    content = result.get('content')
    projected = _fields({**result, **(content if isinstance(content, dict) else {})}, _RESULTS)
    if isinstance(content, str):
        projected['text'] = safe_text(content, 4000)
    projected.pop('content', None)
    error = projected.get('error')
    if isinstance(error, dict) and isinstance(error.get('details'), dict):
        # This is a historical error receipt. Live background status belongs
        # in the separate technical view, not beside the timeout as "pending".
        error['details'].pop('background_search', None)
    meaningful = ('text', 'output', 'stdout', 'stderr', 'results', 'items', 'error', 'result', 'value', 'message')
    if load_saved and result.get('complete_result') and not any(projected.get(key) for key in meaningful):
        saved = load_saved(object_value(result['complete_result']))
        projected.update(_result_fields(saved))
    return projected


def _background_view(result, call_id, current_rows):
    content = object_value(result.get('content'))
    error = object_value(content.get('error') or result.get('error'))
    historical = (result.get('background_search') or content.get('background_search')
                  or object_value(error.get('details')).get('background_search'))
    background = _fields(historical, frozenset({'ticket_id', 'state', 'status', 'foreground_timeout_seconds',
                                               'foreground_deferred', 'reason', 'updated_at'}))
    if not background.get('state') and background.get('status'):
        background['state'] = str(background['status']).lower()
    ticket = background.get('ticket_id')
    current = next((row for row in current_rows
                    if row.get('call_id') == call_id and (not ticket or row.get('ticket_id') == ticket)), None)
    if current:
        background.update(_fields(current, frozenset({
            'ticket_id', 'status', 'foreground_deferred', 'reason', 'updated_at'})))
        background['state'] = str(current.get('status') or '').lower()
    return background


def tool_views(checkpoint: dict, attempts: list[dict], *, load_saved=None, background_rows=()) -> list[dict]:
    """Join only assistant tool-call arguments and matching tool receipts by call ID.

    Assistant prose, system/user context and hidden reasoning are intentionally never read.
    An unpaired call is merely requested, not proof that execution started.
    """
    calls, results = {}, {}
    for message in checkpoint.get('messages') or []:
        if not isinstance(message, dict):
            continue
        if message.get('role') == 'assistant':
            for call in message.get('tool_calls') or []:
                if isinstance(call, dict) and call.get('id'):
                    calls[str(call['id'])] = object_value(call.get('function'))
        elif message.get('role') == 'tool' and message.get('tool_call_id'):
            results[str(message['tool_call_id'])] = object_value(message.get('content'))
    rows = []
    recorded = set()
    attempts_per_call = Counter(str(item.get('call_id') or '') for item in attempts)
    for attempt in attempts:
        call_id = str(attempt.get('call_id') or '')
        recorded.add(call_id)
        result = results.get(call_id, {})
        row = public_value(attempt)
        row['arguments'] = _fields(calls.get(call_id, {}).get('arguments'), _ARGUMENTS)
        tool_id = attempt.get('canonical_tool_id') or attempt.get('wire_tool_id') or calls.get(call_id, {}).get('name')
        loader = load_saved if tool_id in {'web.search', 'network.fetch'} else None
        result_attempt = result.get('attempt_id')
        if not result_attempt and attempts_per_call[call_id] > 1 and loader and result.get('complete_result'):
            # Provider projections intentionally omit attempt_id. Resolve the
            # exact saved result when a shared call ID is ambiguous, never
            # guess that every historical attempt owns the latest tool body.
            saved = loader(object_value(result['complete_result']))
            result_attempt = saved.get('attempt_id')
        attempt_id = attempt.get('attempt_id')
        mismatch = bool(result_attempt and result_attempt != attempt_id)
        ambiguous = attempts_per_call[call_id] > 1 and not (result_attempt and attempt_id)
        if mismatch or ambiguous:
            row['result'] = {'preview_note': ('历史调用回执摘要；当前工具正文属于另一条尝试。' if mismatch
                              else '当前记录缺少可匹配的尝试编号，仅显示台账摘要。')}
            if attempt.get('error_code'):
                row['result']['error'] = {'code': attempt['error_code']}
        else:
            row['result'] = _result_fields(result, loader)
        background = _background_view(result, call_id, background_rows)
        if background:
            row['background_search'] = background
        rows.append(row)
    for call_id, call in list(calls.items())[-128:]:
        if call_id in recorded:
            continue
        result = results.get(call_id, {})
        rows.append({'call_id': call_id, 'canonical_tool_id': safe_text(call.get('name'), 200),
                     'status': safe_text(result.get('status') or 'requested', 80),
                     'arguments': _fields(call.get('arguments'), _ARGUMENTS),
                     'result': _result_fields(result, load_saved if call.get('name') in {'web.search', 'network.fetch'} else None)})
        background = _background_view(result, call_id, background_rows)
        if background:
            rows[-1]['background_search'] = background
    return rows[-128:]
