"""Stable, code-owned prompt fragments.

This registry is an extraction layer only.  It preserves message boundaries and
does not own Persona, operation, authorization, or checkpoint state.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import json
from typing import Any

from .prompt_context_contracts import CONTRACT_VERSION


SCHEMA = 'prompt.fragment.v1'


def content_hash(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError('Fragment content must be text')
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class PromptFragment:
    fragment_id: str
    version: int
    stage: str
    content: str
    scope: str = 'global'
    authority: str = 'platform_authority'

    def __post_init__(self):
        if not isinstance(self.content, str):
            raise TypeError('Fragment content must be text')
        if (not isinstance(self.fragment_id, str) or not self.fragment_id
                or type(self.version) is not int or self.version < 1
                or not self.stage
                or not isinstance(self.scope, str) or not isinstance(self.authority, str)):
            raise ValueError('Prompt fragments need a stable id/version/stage/content/scope')

    @property
    def content_sha256(self) -> str:
        return content_hash(self.content)

    def record(self) -> dict[str, Any]:
        return {'schema': SCHEMA, 'contract_version': CONTRACT_VERSION,
                'fragment_id': self.fragment_id, 'version': self.version,
                'stage': self.stage, 'scope': self.scope, 'authority': self.authority,
                'content_sha256': self.content_sha256}


def _ordered(fragments: Iterable[PromptFragment]) -> tuple[PromptFragment, ...]:
    values = tuple(fragments)
    if any(not isinstance(value, PromptFragment) for value in values):
        raise TypeError('Expected PromptFragment values')
    ids = [value.fragment_id for value in values]
    if len(ids) != len(set(ids)):
        raise ValueError('Fragment IDs must be unique within one assembly')
    return values


def manifest(fragments: Iterable[PromptFragment]) -> dict[str, Any]:
    values = _ordered(fragments)
    records = [value.record() for value in values]
    digest = hashlib.sha256(json.dumps(records, ensure_ascii=False,
        sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    return {'schema': SCHEMA, 'contract_version': CONTRACT_VERSION,
            'fragments': records, 'fingerprint': digest}


def message_view(fragments: Iterable[PromptFragment], *, role: str = 'system') -> list[dict[str, str]]:
    """Return one message per fragment; no concatenation or dynamic metadata."""
    return [{'role': role, 'content': value.content} for value in _ordered(fragments)]


class PromptFragmentRegistry:
    """An immutable-by-snapshot registry with explicit insertion order."""

    def __init__(self, fragments: Iterable[PromptFragment] = ()):
        self._fragments = _ordered(fragments)

    def snapshot(self) -> tuple[PromptFragment, ...]:
        return self._fragments

    def manifest(self) -> dict[str, Any]:
        return manifest(self._fragments)

    def messages(self, *, role: str = 'system') -> list[dict[str, str]]:
        return message_view(self._fragments, role=role)


def fragment(fragment_id: str, content: str, *, stage: str, version: int = 1,
             scope: str = 'global', authority: str = 'platform_authority') -> PromptFragment:
    return PromptFragment(fragment_id, version, stage, content, scope, authority)


__all__ = ['SCHEMA', 'PromptFragment', 'PromptFragmentRegistry', 'content_hash',
           'fragment', 'manifest', 'message_view']
