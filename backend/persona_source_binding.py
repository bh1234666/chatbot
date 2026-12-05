"""Bind a stable Persona reference to operation-specific source audit data."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
import json
from typing import Any

from .persona_parts import PARTS_KEY, POLICY_HASH_KEY, SOURCE_KEY, content_sha256


SCHEMA = 'persona.source-binding.v1'


def source_binding(original_source: Mapping[str, Any] | None, policy_text: str, *,
                    owner_scope: str, persona_identity: Mapping[str, Any],
                    original_policy_text: str) -> dict[str, Any]:
    """Place this value in attribution_context before computing context_sha256.

    This records an existing owner decision. Hashes bind content; they are not
    a signature or a way for model-supplied source JSON to gain authority.
    Parts are private checkpoint data, so the audit projection excludes them.
    """
    if not owner_scope or persona_identity.get('owner_scope') != owner_scope:
        raise ValueError('Persona audit binding must use the operation owner')
    source = {key: deepcopy(value) for key, value in (original_source or {}).items()
              if key not in {PARTS_KEY, POLICY_HASH_KEY}}
    material = {'schema': SCHEMA, 'owner_scope': owner_scope,
                'persona_identity': deepcopy(dict(persona_identity)),
                'policy_sha256': content_sha256(policy_text),
                'original_policy_sha256': content_sha256(original_policy_text),
                'original_source': source, 'source_sha256': content_sha256(source)}
    return {**material, 'binding_sha256': content_sha256(material)}


def verify_source_binding(binding: Mapping[str, Any], *, owner_scope: str, policy_text: str,
                           persona_identity: Mapping[str, Any] | None = None,
                           original_source: Mapping[str, Any] | None = None,
                           original_policy_text: str | None = None) -> bool:
    if not isinstance(binding, Mapping) or binding.get('schema') != SCHEMA:
        return False
    identity, source = binding.get('persona_identity'), binding.get('original_source')
    if (binding.get('owner_scope') != owner_scope or not isinstance(identity, Mapping)
            or identity.get('owner_scope') != owner_scope or not isinstance(source, Mapping)
            or binding.get('policy_sha256') != content_sha256(policy_text)
            or binding.get('source_sha256') != content_sha256(source)):
        return False
    if persona_identity is not None and dict(identity) != dict(persona_identity):
        return False
    if original_source is not None:
        projected = {key: value for key, value in original_source.items()
                     if key not in {PARTS_KEY, POLICY_HASH_KEY}}
        if dict(source) != projected:
            return False
    if original_policy_text is not None and binding.get('original_policy_sha256') != content_sha256(original_policy_text):
        return False
    material = {key: value for key, value in binding.items() if key != 'binding_sha256'}
    return binding.get('binding_sha256') == content_sha256(material)


def find_source_binding(messages: Sequence[Mapping[str, Any]], *, handle_id: str,
                         owner_scope: str, policy_text: str,
                         persona_identity: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """Find the owner-created audit payload without relying on message index."""
    candidates = []
    for message in messages:
        source = message.get(SOURCE_KEY) or {}
        if (message.get('role') != 'user' or source.get('kind') != 'prepared_result'
                or not str(source.get('source_ref') or '').startswith('operation:' + handle_id + ':prepared:')):
            continue
        try:
            content = json.loads(message.get('content') or '')
        except (ValueError, TypeError):
            continue
        if not isinstance(content, dict) or not isinstance(content.get('attribution_context'), dict):
            continue
        binding = content['attribution_context'].get('persona_source_binding')
        if isinstance(binding, Mapping) and verify_source_binding(binding,
                owner_scope=owner_scope, policy_text=policy_text, persona_identity=persona_identity):
            candidates.append(dict(binding))
    if len(candidates) != 1:
        return None
    return deepcopy(candidates[0])
