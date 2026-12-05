"""Bounded, owner-reviewed QQ message segmentation, independent of transport."""
from copy import deepcopy
from bisect import bisect_left
import re

DEFAULT_TEXT_LIMIT = 1500
MAX_SEGMENTS = 8
MAX_TOTAL_TEXT = 6000


def bind_reply_defaults(store, qq_defaults):
    """Bind immutable launch-file defaults; never turn them into DB overrides."""
    value = (qq_defaults or {}).get('segmented_reply')
    if value is not None:
        if type(value) is not dict:
            raise ValueError('qq_defaults.segmented_reply must be an object')
        reply_policy({'segmented_reply': value})
    store._qq_segmented_reply_defaults = deepcopy(value)


def effective_reply_configuration(store, configuration):
    """Endpoint fields override launch defaults, including explicit enabled=false."""
    result = deepcopy(configuration)
    defaults = getattr(store, '_qq_segmented_reply_defaults', None)
    if defaults is not None:
        explicit = result.get('segmented_reply', {})
        if type(explicit) is not dict:
            raise ValueError('Endpoint segmented_reply must be an object')
        result['segmented_reply'] = {**deepcopy(defaults), **explicit}
    reply_policy(result)
    return result


def reply_policy(configuration=None):
    configuration = configuration or {}
    value = configuration.get('segmented_reply') or {}
    if not isinstance(value, dict):
        raise ValueError('segmented_reply must be an object')
    enabled = value.get('enabled', False)
    if type(enabled) is not bool:
        raise ValueError('segmented_reply.enabled must be boolean')
    def integer(key, default, maximum):
        result = value.get(key, default)
        if type(result) is not int or not 1 <= result <= maximum:
            raise ValueError('segmented_reply.' + key + ' is outside the allowed range')
        return result
    interval = value.get('interval_seconds', 1.2)
    if type(interval) not in (int, float) or not 0 <= interval <= 10:
        raise ValueError('segmented_reply.interval_seconds must be between 0 and 10')
    limit = text_limit(configuration)
    return {'enabled': enabled, 'max_segments': integer('max_segments', MAX_SEGMENTS, MAX_SEGMENTS) if enabled else 1,
            'max_text_part_length': limit,
            'max_total_text_length': integer('max_total_text_length', MAX_TOTAL_TEXT, MAX_TOTAL_TEXT) if enabled else limit,
            'interval_seconds': float(interval) if enabled else 0.0}


def protected_spans(text, parts=None):
    """Message boundaries must not bisect executable/literal transport units."""
    patterns = (r'`+[^`\n]+`+', r'!?\[[^\]\n]*\]\([^\s)]+(?:[^)]*)\)',
                r'https?://[^\s<>\u3000。！？；，]+', r'artifact:[A-Za-z0-9][A-Za-z0-9_.-]*',
                r'\[(?:CQ:at,qq=\d+|(?:mention\s+QQ|提及\s*QQ)\s*[:：]\s*\d+)\]',
                r'(?<![\w@])@\w+')
    spans = [(match.start(), match.end()) for pattern in patterns for match in re.finditer(pattern, text)]
    # A message edge is a line edge for fenced blocks, even though canonical
    # text contains no transport separators. Use virtual line edges only for
    # fence recognition and map ranges back; URLs/mentions still use exact
    # concatenation so a split literal cannot be hidden by a virtual newline.
    inserted, offset = [], 0
    for index, part in enumerate((parts or [text])[:-1]):
        offset += len(part)
        inserted.append(offset + index)
    fence_text = '\n'.join(parts) if parts else text
    def original(position):
        return position - bisect_left(inserted, position)
    fence_pattern = r'(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1(?![`~])'
    spans.extend((original(match.start()), original(match.end()))
                 for match in re.finditer(fence_pattern, fence_text))
    # An unfinished fenced block is indivisible as well; do not split a partial
    # program merely because no closing delimiter was generated.
    fences = list(re.finditer(r'(?m)^[ \t]*(`{3,}|~{3,})', fence_text))
    if len(fences) % 2:
        spans.append((original(fences[-1].start()), len(text)))
    return spans


def validate_segments(text, segments, policy=None):
    policy = policy or reply_policy()
    # A frozen policy is data too: reject corrupt/stale overlarge bounds rather
    # than treating its presence/hash as an exemption from the global caps.
    if (type(policy) is not dict or type(policy.get('enabled')) is not bool
            or type(policy.get('max_segments')) is not int or not 1 <= policy['max_segments'] <= MAX_SEGMENTS
            or type(policy.get('max_text_part_length')) is not int
            or not 1 <= policy['max_text_part_length'] <= DEFAULT_TEXT_LIMIT
            or type(policy.get('max_total_text_length')) is not int
            or not 1 <= policy['max_total_text_length'] <= MAX_TOTAL_TEXT
            or type(policy.get('interval_seconds')) not in (int, float)
            or not 0 <= policy['interval_seconds'] <= 10
            or not policy['enabled'] and policy['max_segments'] != 1):
        raise ValueError('The QQ segmentation policy is invalid')
    if type(text) is not str or not text.strip():
        raise ValueError('The complete QQ text must be nonempty')
    if (type(segments) is not list or not 1 <= len(segments) <= policy['max_segments']
            or any(type(part) is not str or not part.strip() for part in segments)):
        raise ValueError('Expected 1 to ' + str(policy['max_segments']) + ' nonempty message segments')
    if ''.join(segments) != text:
        raise ValueError('Concatenating segments must reproduce text exactly, without omissions, duplication or separators')
    if len(text) > policy['max_total_text_length']:
        raise ValueError('QQ text exceeds the total ' + str(policy['max_total_text_length']) + ' character limit')
    if any(len(part) > policy['max_text_part_length'] for part in segments):
        raise ValueError('Each QQ segment must fit ' + str(policy['max_text_part_length']) + ' characters')
    spans = protected_spans(text, segments)
    offset = 0
    for part in segments[:-1]:
        offset += len(part)
        if any(start < offset < end for start, end in spans):
            raise ValueError('A message boundary splits a URL, link, code block, artifact reference or native mention')
    return list(segments)


def normalize_segment_boundaries(text, segments, policy=None):
    """Canonicalize structured QQ segments as independent messages.

    A renderer must not use blank lines as an implicit transport separator:
    the segment array is the separator. Strip only CR/LF bytes at segment
    edges, preserving spaces and all newlines inside a segment. This removes
    both leading blank lines in a later message and trailing blank lines in the
    preceding message before the reviewed payload is frozen.
    """
    policy = policy or reply_policy()
    # This helper is called both immediately after R3 and again when the
    # reviewed payload is frozen.  On the second call ``text`` is already the
    # canonical concatenation while ``segments`` may still be the raw model
    # array with boundary CR/LF.  Validate the shape first, then accept only
    # the two equivalent forms below; arbitrary omissions, insertions, or
    # separators still fail closed.
    if type(text) is not str or not text.strip():
        raise ValueError('The complete QQ text must be nonempty')
    if (type(segments) is not list or not 1 <= len(segments) <= MAX_SEGMENTS
            or any(type(part) is not str or not part.strip() for part in segments)):
        raise ValueError('Expected 1 to ' + str(MAX_SEGMENTS) + ' nonempty message segments')
    parts = list(segments)
    normalized = [part.strip('\r\n') for part in parts]
    if any(not part.strip() for part in normalized):
        raise ValueError('Structured QQ segments contain no visible text')
    raw_text = ''.join(parts)
    # The canonical text deliberately follows the explicit segment array;
    # no hidden separator is inserted between independently sent messages.
    canonical_text = ''.join(normalized)
    if raw_text != text and canonical_text != text:
        raise ValueError('Concatenating segments must reproduce text exactly, except for segment-edge CR/LF')
    return validate_segments(canonical_text, normalized, policy)


def local_mentions(text, parts, selections):
    """Rebase selected mention occurrences using the full accepted text offsets."""
    rows = [[] for _ in parts]
    for item in selections or []:
        matches = list(re.finditer(re.escape(item['text']), text))
        if type(item.get('occurrence')) is not int or not 0 <= item['occurrence'] < len(matches):
            raise ValueError('Selected mention no longer occurs in the accepted text')
        match = matches[item['occurrence']]
        offset = 0
        for index, part in enumerate(parts):
            end = offset + len(part)
            if offset <= match.start() < end:
                if match.end() > end:
                    raise ValueError('A message boundary splits a selected native mention')
                rows[index].append({**item, 'occurrence': part.count(item['text'], 0, match.start() - offset)})
                break
            offset = end
    return rows

def text_limit(configuration=None):
    return max(1, min(DEFAULT_TEXT_LIMIT, int((configuration or {}).get('max_text_part_length', DEFAULT_TEXT_LIMIT))))

def text_size(message):
    if isinstance(message, str):
        return len(message)
    return sum(len(str((part.get('data') or {}).get('text', '')))
               for part in (message or []) if isinstance(part, dict) and part.get('type') == 'text')

def require_text_bound(message, limit):
    size = text_size(message)
    if size > limit:
        from .domain import DomainFault
        raise DomainFault(422, 'QQ_REPLY_TEXT_TOO_LONG', 'validation',
            'QQ message segment exceeds its configured text limit; revise the reviewed segmentation or attach a complete file.',
            retryable=False, details={'text_length': size, 'max_text_length': limit, 'not_dispatched': True})
