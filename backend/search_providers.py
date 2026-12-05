"""Organic Baidu/Sogou result readers with explicit destination provenance.

Only published result cards are candidates. Opaque search-engine redirects are
kept as redirects and never satisfy a filter for an inferred destination host.
"""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser

from .web_search import direct_url


_VOID = frozenset('area base br col embed hr img input link meta param source track wbr'.split())
_PROVIDERS = {'baidu-html': 'https://www.baidu.com/', 'sogou-html': 'https://www.sogou.com/'}


@dataclass
class _Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)
    parent: object = None

    @property
    def classes(self):
        return set(self.attrs.get('class', '').split())

    def walk(self):
        pending = [self]
        while pending:
            node = pending.pop()
            yield node
            pending.extend(c for c in reversed(node.children) if isinstance(c, _Node))

    def text(self):
        pending, parts = [self], []
        while pending:
            node = pending.pop()
            if isinstance(node, str):
                parts.append(node)
            elif node.tag not in {'script', 'style', 'noscript'}:
                pending.extend(reversed(node.children))
        return ''.join(parts)


class _Document(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node('document')
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs), parent=self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.stack.pop()

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.stack[-1].tag not in {'script', 'style'}:
            self.stack[-1].children.append(data)


def _plain(value):
    # Text is already HTML-decoded exactly once by HTMLParser.
    return re.sub(r'\s+', ' ', value).strip()


def _title_key(value):
    return re.sub(r'[\s\ue000-\uf8ff]', '', value)


def _excluded(node):
    current = node
    while current is not None:
        attrs, classes = current.attrs, current.classes
        if (classes & {'ec-tuiguang', 'ec_wise_ad', 'ec-result', 'commercial', 'ad', 'ads',
                       'p4p', 'sogou-ad', 'adwrap', 'r-sech', 'ext_query'}
                or attrs.get('data-tuiguang') or attrs.get('data-adid')
                or attrs.get('tpl') in {'ad', 'ec_ad', 'tuiguang'}
                or re.match(r'^(?:ad|ec_ad|sponsored)[_-]', attrs.get('id', ''), re.I)
                or attrs.get('aria-hidden') == 'true'
                or re.search(r'display\s*:\s*none|visibility\s*:\s*hidden',
                             attrs.get('style', ''), re.I)):
            return True
        current = current.parent
    for item in node.walk():
        if (item.classes & {'ec-tuiguang', 'ec_ad_label', 'ad-label', 'ad-tag', 'p4p-label'}
                or (item.classes & {'c-gray', 'c-color-gray', 'ad'}
                    and _plain(item.text()) in {'广告', '推广', '赞助'})):
            return True
    return False


def _public_url(value, base):
    if not isinstance(value, str) or not value.strip():
        return None
    value = urllib.parse.urljoin(base, value.strip())
    value = direct_url(value)
    if not value:
        return None
    # Providers sometimes publish literal Unicode in mu, unlike their escaped href.
    return urllib.parse.quote(value, safe="!#$%&'()*+,-./:;=?@_~[]")


def _published_target(value, base):
    # Destination metadata is an absolute URL, unlike a provider-relative href.
    if not isinstance(value, str) or not value.strip().lower().startswith(('http://', 'https://')):
        return None
    return _public_url(value, base)


def _is_wrapper(url):
    parsed = urllib.parse.urlsplit(url)
    return ((parsed.hostname or '').lower().rstrip('.') in {
        'baidu.com', 'www.baidu.com', 'sogou.com', 'www.sogou.com'}
        and parsed.path in {'/link', '/link/'})


def _matches(url, domains):
    host = (urllib.parse.urlsplit(url).hostname or '').lower().rstrip('.')
    return any(host == d or host.endswith('.' + d) for d in domains)


def parse_provider_search(markup: str, limit: int, domains: list[str] | None,
                          source: str) -> tuple[list[dict], str]:
    """Return organic cards, recognized-empty source, challenge, or unrecognized."""
    if source not in _PROVIDERS:
        return [], 'unrecognized'
    document = _Document()
    document.feed(markup)
    nodes = list(document.root.walk())
    titles = [_plain(n.text()) for n in nodes if n.tag == 'title']
    if (any(re.search(r'安全验证|访问验证|搜狗验证码|百度安全|异常访问|访问异常|人机验证', t) for t in titles)
            or any(n.attrs.get('id') in {'captcha', 'captcha-form', 'challenge-form', 'anomaly-form',
                                        'seccodeForm', 'seccodeInput'}
                   for n in nodes)):
        return [], 'challenge'
    if source == 'baidu-html':
        cards = [n for n in nodes if n.tag == 'div' and {'result', 'c-container'} <= n.classes
                 and n.attrs.get('id', '').isdigit()]
        page_recognized = any(n.attrs.get('id') == 'content_left' for n in nodes)
    else:
        cards = [n for n in nodes if n.tag == 'div' and n.classes & {'vrwrap', 'rb'}]
        page_recognized = any(n.attrs.get('id') == 'sogou_wrap_id' for n in nodes)
    results, seen = [], set()
    domains = [d.lower().rstrip('.') for d in domains or []]
    for card in cards:
        if _excluded(card):
            continue
        parts = list(card.walk())
        heading = next((n for n in parts if n.tag == 'h3'
                        and (source == 'baidu-html' or 'vr-title' in n.classes)), None)
        if heading is None:
            continue
        anchor = next((n for n in heading.walk() if n.tag == 'a' and n.attrs.get('href')), None)
        if anchor is None:
            continue
        title = _plain(anchor.text())
        href = _public_url(anchor.attrs.get('href'), _PROVIDERS[source])
        if not title or not href:
            continue
        target = None
        if source == 'baidu-html':
            target = _published_target(card.attrs.get('mu'), _PROVIDERS[source])
            snippet_node = next((n for n in parts if n.attrs.get('data-module') == 'abstract'
                                 or 'c-abstract' in n.classes), None)
        else:
            snippet_node = next((n for n in parts if n.classes & {'fz-mid', 'star-wiki', 'str_info'}), None)
            if _is_wrapper(href):
                for item in parts:
                    attrs = item.attrs
                    if not attrs.get('data-url') or not ('r-sech' in item.classes or 'ext_query' in item.classes):
                        continue
                    # These are original-card metadata, not result links from the related-search widget.
                    published_title = urllib.parse.unquote(attrs.get('data-title', ''))
                    normal_card = (attrs.get('data-normal') == '1'
                                   and bool(re.search(r'_(\d+)$', anchor.attrs.get('id', '')))
                                   and re.search(r'_(\d+)$', anchor.attrs.get('id', '')).group(1)
                                   == (re.search(r'_(\d+)$', attrs.get('id', '')).group(1)
                                       if re.search(r'_(\d+)$', attrs.get('id', '')) else None))
                    if _title_key(published_title) == _title_key(title) or normal_card:
                        target = _published_target(attrs['data-url'], _PROVIDERS[source])
                        if target:
                            break
        if target and _is_wrapper(target):
            target = None
        url = target or href
        wrapper = _is_wrapper(url)
        # A wrapper's provider host cannot prove any requested destination scope.
        if domains and (wrapper or not _matches(url, domains)):
            continue
        if url in seen:
            continue
        seen.add(url)
        result = {'title': title[:200], 'url': url,
                  'snippet': _plain(snippet_node.text())[:500] if snippet_node else ''}
        if wrapper:
            result['url_kind'] = 'provider_redirect'
        results.append(result)
        if len(results) >= max(1, min(limit, 10)):
            break
    if cards or results:
        return results, source
    # A generic homepage or a new layout is not evidence of zero matches.
    empty = re.search(r'没有找到|未找到(?:相关|符合)|找不到(?:和|与)|没有与.{0,100}相关的网页', document.root.text())
    return ([], source) if page_recognized and empty else ([], 'unrecognized')
