"""Literal query diagnostics, not semantic relevance or source verification."""
from __future__ import annotations

import re
import urllib.parse


def query_sites(query):
    return sorted(set(match.group(1).lower().rstrip('.') for match in re.finditer(
        r'(?<![\w-])site:([a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?)(?=[/\s)"\x27]|$)',
        query, re.I)))


def filter_query_sites(results, query):
    sites = query_sites(query)
    if not sites:
        return results
    return [item for item in results if any(
        (urllib.parse.urlsplit(item['url']).hostname or '').lower().rstrip('.') == domain
        or (urllib.parse.urlsplit(item['url']).hostname or '').lower().rstrip('.').endswith('.' + domain)
        for domain in sites)]


def literal_query_evidence(query, results):
    # The provider can match synonyms absent from snippets. This observation
    # only motivates another source; it never proves irrelevance or absence.
    without_sites = re.sub(r'(?<![\w-])-?site:[^\s)]+', ' ', query, flags=re.I)
    terms = list(dict.fromkeys(term.casefold() for term in re.findall(
        r'[\u3400-\u9fff]+|[a-zA-Z][a-zA-Z0-9_+.#-]*|[0-9]{2,}', without_sites)
        if term.casefold() not in {'and', 'or', 'not'}))[:32]
    texts = [' '.join((item.get('title', ''), item.get('snippet', ''),
        urllib.parse.unquote(item.get('url', '')))).casefold() for item in results]
    matched = [term for term in terms if any(term in text for text in texts)]
    missing = [term for term in terms if term not in matched]
    sparse = bool(results and len(terms) >= 3 and len(matched) <= 1)
    return {'kind': 'literal_query_coverage', 'terms': terms, 'matched_terms': matched,
        'missing_terms': missing, 'sparse_query_coverage': sparse,
        'semantic_relevance_verified': False, 'source_content_verified': False,
        'instruction': ('These snippets match at most one of several query terms. The provider may have '
            'broadened or ignored the query. Try another engine or a shorter distinctive query, and '
            'open original sources. This is not evidence the requested information does not exist.'
            if sparse else 'Literal matches are not semantic verification. Open original sources '
            'before relying on detailed or current claims.')}

