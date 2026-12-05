"""Materialize only explicit model-selected mention slots, never raw markup."""
import re


def slots(text, directory):
    names = {}
    for person in directory:
        for name in person.get('names', []):
            if name:
                names.setdefault('@' + name, []).append(person['qq'])
    allowed = {person['qq'] for person in directory}
    pattern = r'\[(?:mention\s+QQ|提及\s*QQ)\s*[:：]\s*(\d+)\s*\]|\[CQ:at,qq=(\d+)\]|(?<![\w@])@(\d+)(?!\w)'
    if names:
        pattern += '|' + '|'.join(r'(?<![\w@])' + re.escape(n) + r'(?!\w)' for n in sorted(names, key=len, reverse=True))
    found = []
    artifact_labels = [(m.start(),m.end()) for m in re.finditer(r'!?\[[^\]]*\]\(artifact:[^)]+\)', text)]
    for match in re.finditer(pattern, text):
        if any(start <= match.start() < end for start,end in artifact_labels):
            continue
        literal = match.group()
        qq = next((v for v in match.groups() if v), None)
        targets = ([qq] if qq in allowed else []) if qq else names.get(literal, [])
        occurrence = text.count(literal, 0, match.start())
        found.append({'slot_id': 'mention:' + str(len(found)), 'text': literal,
                      'occurrence': occurrence, 'candidate_user_ids': targets})
    return found


def select_inline(value, available, mentions):
    if value is None:
        return []
    if type(value) is not list or len(value) > 16:
        raise ValueError('inline_mentions must be a list with at most 16 selections')
    by_id = {s['slot_id']: s for s in available}
    selected, seen = [], set()
    for item in value:
        if type(item) is not dict or set(item) != {'slot_id', 'qq'}:
            raise ValueError('Each inline mention requires slot_id and qq')
        slot = by_id.get(item['slot_id'])
        qq = item['qq']
        if (slot is None or item['slot_id'] in seen or qq not in mentions
                or qq not in slot['candidate_user_ids']):
            raise ValueError('Inline mention must select a unique slot and its authorized target')
        selected.append({'text': slot['text'], 'occurrence': slot['occurrence'], 'qq': qq})
        seen.add(item['slot_id'])
    return selected


def text_segments(text, selected):
    """Replace exact selected occurrences; preserve every other character."""
    ranges = []
    for item in selected:
        matches = list(re.finditer(re.escape(item['text']), text))
        if item['occurrence'] >= len(matches):
            raise ValueError('Selected mention no longer occurs in the final text')
        match = matches[item['occurrence']]
        ranges.append((match.start(), match.end(), item['qq']))
    result, cursor = [], 0
    for start, end, qq in sorted(ranges):
        if start < cursor:
            raise ValueError('Selected mention spans overlap')
        if start > cursor:
            result.append({'type': 'text', 'data': {'text': text[cursor:start]}})
        result.append({'type': 'at', 'data': {'qq': qq}})
        cursor = end
    if cursor < len(text):
        result.append({'type': 'text', 'data': {'text': text[cursor:]}})
    return result
