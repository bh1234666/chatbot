"""Lossless paragraph abstraction; exact duplicates share all original citations.

Near matches are intentionally retained: small textual differences can be facts.
These are navigation units, never replacement raw records or new source authority.
"""
from dataclasses import dataclass
import re

from src.domain.retrieval import ValidationError


@dataclass(frozen=True, slots=True)
class AbstractUnit:
    text: str
    facts: tuple


def split_merge_facts(facts, *, max_chars=4000, max_units=9999):
    """Split on paragraph/sentence boundaries and merge exact text duplicates.

Every non-whitespace character remains in an output unit. A split unit retains
its whole source citation (not an invented narrower span). Duplicate units union
fact provenance before callers resolve and validate citations.
    """
    if type(max_chars) is not int or max_chars < 32:
        raise ValidationError('abstract unit character bound is invalid')
    units = {}
    for fact in facts:
        occurrences = {}
        paragraphs = re.split(r'\n\s*\n', fact.summary_text)
        for paragraph in paragraphs:
            remaining = paragraph.strip()
            while remaining:
                boundary = len(remaining)
                if boundary > max_chars:
                    window = remaining[:max_chars]
                    candidates = [match.end() for match in re.finditer(r'[。！？.!?](?:\s|$)|\n', window)]
                    boundary = candidates[-1] if candidates else max_chars
                    if boundary < max_chars // 4:
                        boundary = max_chars
                text = remaining[:boundary].strip()
                remaining = remaining[boundary:].lstrip()
                if not text:
                    continue
                occurrence=occurrences.get(text,0)
                occurrences[text]=occurrence+1
                origins = units.setdefault((text,occurrence), {})
                key = (fact.source_id, fact.source_version, fact.fact_id)
                if key in origins and origins[key] != fact:
                    raise ValidationError('abstract fact identity conflicts')
                origins[key] = fact
                if len(units) > max_units:
                    raise ValidationError('complete abstract split exceeds node bound')
    return tuple(AbstractUnit(text, tuple(origins.values())) for (text,_), origins in units.items())
