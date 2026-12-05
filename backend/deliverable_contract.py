"""Bounded deterministic deliverable checks, not a semantic success classifier.

Request inference is conservative and separate from exact output/receipt checks.
Real markup proves content exists and is structurally complete, not that every
artistic or semantic requirement is satisfied.
"""
from __future__ import annotations

from html.parser import HTMLParser
from copy import deepcopy
import re
import xml.etree.ElementTree as ET


_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"\n]*"|\'[^\'\n]*\'')
_FENCES = re.compile(r'(?ms)^```[^\n]*\n.*?^```\s*$|^~~~[^\n]*\n.*?^~~~\s*$')
_PREFIX = r'(?:^|[;；。\n])\s*(?:(?:请你?|帮我|给我|麻烦你?|你来)\s*)?'
_FILE = r'[\w./\\-]+\.[A-Za-z][A-Za-z0-9]{0,11}'
_SAVED_BEFORE = re.compile(r'(?:已(?:经)?\s*)?(?:存成|保存(?:为|到|成)?|写入(?:到)?|生成(?:了)?|创建(?:了)?|saved(?:\s+as)?|created|wrote)'
                           r'[^\n。；;!?]{0,24}?(?P<name>' + _FILE + r')', re.I)
_SAVED_AFTER = re.compile(r'(?P<name>' + _FILE + r')[`\s]*[^\n。；;!?]{0,10}?(?:已(?:经)?(?:生成|保存|写入|创建)|has been (?:saved|created)|was (?:saved|created))', re.I)


def creation_requirement(positive_request: str) -> dict:
    """Only direct positive requests; quoted examples/repetition are not actions."""
    text = _QUOTED.sub('', _FENCES.sub('', positive_request))
    if re.match(_PREFIX + r'(?:复读|原样|重复|解释|说明|分析|repeat\b|explain\b)', text, re.I):
        return {}
    source = re.search(_PREFIX + r'(?:用|使用|基于)\s*(html|svg)(?![a-z])\s*(?:来)?\s*(?:画|绘制|做|制作|写|生成|创建)', text, re.I)
    new_file = re.search(_PREFIX + r'(?:新建|创建|生成|写)(?:一个|个|一份)?\s*(html|svg)(?![a-z])', text, re.I)
    if source or new_file:
        # A requested fragment is not a request for a complete document.
        if (re.search(r'片段|\bsnippet\b|\bfragment\b', text, re.I)
                and not re.search(r'(?:不要|不是|而非|无需).{0,6}片段|完整(?:网页|页面|文档)', text)):
            return {}
        selected = min((match for match in (source, new_file) if match), key=lambda match: match.start())
        result = {'source_format': selected.group(1).lower(), 'file_required': bool(new_file)}
        target = re.split(r'[，。；;\n]', text[selected.end():], maxsplit=1)[0]
        if (result['source_format'] == 'svg' and source
                and not re.search(r'不要|无需|不需要', target)
                and re.search(r'网页|\bweb\s*page\b|\bhtml\b', target, re.I)):
            result['container_format'] = 'html'
        return result
    drawing = re.search(_PREFIX + r'(?:画(?:一个|一只|一张|一幅|个|只|张|幅)|绘制(?:一个|一只|一张|一幅|个|只|张|幅)?)\s*\S'
                        r'|' + _PREFIX + r'(?:draw|render)\s+(?:an?\s+)?\S', text, re.I)
    return {'source_format': 'image', 'file_required': False} if drawing else {}


def creation_criteria(contract: dict) -> list[dict]:
    criteria = []
    source_format = contract.get('created_source_format')
    if source_format in {'html', 'svg'}:
        criteria.append({'id': 'requested_markup_delivered', 'kind': 'deterministic',
                         'source_format': source_format,
                         'inline_required': contract.get('inline_complete_content_required') is True,
                         **({'artifact_selection_required': True} if contract.get('channel') == 'qq' else {}),
                         **({'inline_file_overflow_limit': 1500} if contract.get('channel') == 'qq'
                            and contract.get('inline_complete_content_required') else {}),
                         **({'container_format': contract['created_container_format']}
                            if contract.get('created_container_format') else {})})
    if (source_format or contract.get('workspace_write_requested') is True
            or contract.get('downloadable_artifact_requested') is True):
        criteria.append({'id': 'output_file_claims_grounded', 'kind': 'deterministic',
                         'requires_artifact': contract.get('channel') == 'qq'
                             or contract.get('downloadable_artifact_requested') is True})
    return criteria


def markup_requirements(criterion: dict) -> list[dict]:
    """Read old single-format criteria and additive format requirements alike."""
    return criterion.get('source_requirements') or [{
        'source_format': criterion.get('source_format'),
        'inline_required': criterion.get('inline_required') is True,
        **({'artifact_selection_required': True} if criterion.get('artifact_selection_required') else {}),
        **({'inline_file_overflow_limit': criterion['inline_file_overflow_limit']}
           if criterion.get('inline_file_overflow_limit') else {}),
        **({'container_format': criterion['container_format']} if criterion.get('container_format') else {})}]


def revise_creation_criteria(criteria: list[dict], contract: dict, *, replace: bool = False) -> list[dict]:
    """Called by the existing accepted-goal owner, never by output inspection.

    Additions accumulate format obligations. An explicit goal replacement may
    replace markup format parameters, while unrelated task requirements survive.
    """
    revised = deepcopy(criteria)
    for incoming in creation_criteria(contract):
        existing = next((item for item in revised if item.get('id') == incoming['id']), None)
        if existing is None:
            revised.append(incoming)
        elif incoming['id'] == 'requested_markup_delivered':
            requirements = [] if replace else markup_requirements(existing)
            source = incoming['source_format']
            matching = next((item for item in requirements if item['source_format'] == source
                             and item.get('container_format') == incoming.get('container_format')), None)
            if matching is None:
                requirements.append({'source_format': source, 'inline_required': incoming['inline_required'],
                                     **({'artifact_selection_required': True} if incoming.get('artifact_selection_required') else {}),
                                     **({'inline_file_overflow_limit': incoming['inline_file_overflow_limit']}
                                        if incoming.get('inline_file_overflow_limit') else {}),
                                     **({'container_format': incoming['container_format']}
                                        if incoming.get('container_format') else {})})
            else:
                matching['inline_required'] = matching['inline_required'] or incoming['inline_required']
                if incoming.get('artifact_selection_required'):
                    matching['artifact_selection_required'] = True
                if incoming.get('inline_file_overflow_limit'):
                    matching['inline_file_overflow_limit'] = incoming['inline_file_overflow_limit']
            existing.update({'source_format': requirements[0]['source_format'],
                             'inline_required': requirements[0]['inline_required'],
                             'source_requirements': requirements})
        elif incoming['id'] == 'output_file_claims_grounded':
            existing['requires_artifact'] = existing.get('requires_artifact') is True or incoming['requires_artifact']
    return revised


def saved_file_claims(output: str) -> list[str]:
    # Quoting a filename is ordinary typography; quoting a whole assertion is
    # reported content and cannot claim an action by this assistant.
    text = _QUOTED.sub(lambda match: match.group()[1:-1]
                       if re.fullmatch(_FILE, match.group()[1:-1]) else '', _FENCES.sub('', output))
    names = []
    for clause in re.split(r'[\n。；;!?，,]', text):
        if re.search(r'(?:如果|假如|假设|他说|她说|对方说|尚未|没有|未曾|未能|不能|无法)|\b(?:if|would|not|never|says?|said)\b', clause, re.I):
            continue
        if re.search(r'^\s*(?:[-*]\s*)?(?:请|你可以|可以|建议|自行|[把将](?:上面|以上|这段|代码))', clause):
            continue
        for pattern in (_SAVED_BEFORE, _SAVED_AFTER):
            names.extend(match.group('name').replace('\\', '/') for match in pattern.finditer(clause))
    return list(dict.fromkeys(names))


class _HTMLShape(HTMLParser):
    VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}
    HEAD_CONTENT = {'head', 'base', 'link', 'meta', 'title', 'style', 'script', 'template', 'noscript'}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.root = False
        self.body = False
        self.content = False
        self.invalid = False
        self.svg_content = False
    def _open_implicit_body(self, tag):
        # HTML allows the body start/end tags to be omitted. Retain the
        # explicit document and drawable-content checks without rejecting a
        # complete page merely because the browser supplies those tags.
        if self.stack == ['html'] and tag not in self.HEAD_CONTENT | {'body'}:
            self.body = True
            self.stack.append('body')
    def handle_starttag(self, tag, attrs):
        self._open_implicit_body(tag)
        if ('body' in self.stack and 'svg' in self.stack
                and not any(t in self.stack for t in ('script', 'style', 'template'))
                and tag in {'path', 'circle', 'ellipse', 'rect', 'line', 'polyline', 'polygon', 'text', 'image', 'use'}):
            self.svg_content = True
        if tag == 'html': self.root = True
        if tag == 'body': self.body = True
        elif 'body' in self.stack and tag not in {'script', 'style'}: self.content = True
        if tag not in self.VOID: self.stack.append(tag)
    def handle_startendtag(self, tag, attrs):
        self._open_implicit_body(tag)
        if ('body' in self.stack and 'svg' in self.stack
                and not any(t in self.stack for t in ('script', 'style', 'template'))
                and tag in {'path', 'circle', 'ellipse', 'rect', 'line', 'polyline', 'polygon', 'text', 'image', 'use'}):
            self.svg_content = True
        if 'body' in self.stack: self.content = True
    def handle_endtag(self, tag):
        if tag in self.VOID: return
        if tag == 'html' and self.stack[-1:] == ['body']:
            self.stack.pop()
        if not self.stack or self.stack[-1] != tag: self.invalid = True
        else: self.stack.pop()
    def handle_data(self, data):
        if data.strip(): self._open_implicit_body('#text')
        if 'body' in self.stack and self.stack[-1] not in {'script', 'style'} and data.strip(): self.content = True


def complete_markup(content: str, source_format: str, container_format: str | None = None) -> bool:
    source = content.strip()
    if container_format:
        if (source_format, container_format) != ('svg', 'html') or not complete_markup(source, 'html'):
            return False
        parser = _HTMLShape()
        parser.feed(source)
        parser.close()
        return parser.svg_content
    if source_format == 'svg':
        try:
            root = ET.fromstring(source)
        except (ET.ParseError, ValueError):
            return False
        return (root.tag.rsplit('}', 1)[-1] == 'svg' and any(
            node.tag.rsplit('}', 1)[-1] in {'path', 'circle', 'ellipse', 'rect', 'line', 'polyline', 'polygon', 'text', 'image', 'use'}
            for node in root.iter() if isinstance(node.tag, str)))
    if source_format != 'html' or not re.match(r'(?:<!doctype\s+html[^>]*>\s*)?<html(?:\s[^>]*)?>', source, re.I):
        return False
    if not re.search(r'</html>\s*$', source, re.I): return False
    parser = _HTMLShape()
    try:
        parser.feed(source)
        parser.close()
    except (ValueError, AssertionError):
        return False
    return parser.root and parser.body and parser.content and not parser.stack and not parser.invalid


def inline_markup(output: str, source_format: str, container_format: str | None = None) -> bool:
    if complete_markup(output, source_format, container_format): return True
    # Only a complete unquoted fenced block; an opening fence or quoted example
    # does not become the requested artifact merely by mentioning an HTML tag.
    return any(complete_markup(match.group(1), source_format, container_format) for match in re.finditer(
        r'(?ms)^```(?:html|svg|xml)?\s*\n(.*?)^```[ \t]*$', output))
