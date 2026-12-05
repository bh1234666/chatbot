"""Tool-free review projection of the existing Persona owner's prompt parts."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from .persona_parts import (PersonaPartsRecoveryError, behavior_prompt, content_sha256,
                           parts_from_message, validate_persona_parts)


SCHEMA = 'persona.review-view.v1'
_EXPRESSION_PARAMETERS = frozenset({
    'response_style', 'verbosity', 'initiative', 'emotion', 'social_style', 'humor',
    'empathy', 'assertiveness', 'emoji_frequency', 'self_disclosure', 'relationship_style',
    'conflict_style', 'addressing_style', 'speech_traits', 'interests', 'boundaries',
    'behavior_dynamics',
})


def review_parameters(parameters: Mapping[str, Any] | None) -> dict[str, Any]:
    """Keep expression/social configuration, excluding execution and voice data."""
    projected = {key: deepcopy(value) for key, value in (parameters or {}).items()
                 if key in _EXPRESSION_PARAMETERS}
    dynamics = projected.get('behavior_dynamics')
    if isinstance(dynamics, dict):
        dynamics.pop('voice_text_link', None)
    return projected


def review_view(parts: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the complete authored profile; omit generated execution guidance.

    Author-authored prose is never split, searched, or silently rewritten.
    ``policy_text`` is the verified speaker's system identity in R3, with an
    identical reference retained for source audit. It grants no execution
    authority. R3's tool list remains the runner's empty list.
    """
    validate_persona_parts(parts)
    behavior = {'description': parts['behavior']['description'],
                'parameters': review_parameters(parts['behavior']['parameters'])}
    if parts.get('legacy_frozen_policy') is True:
        # Old default-persona checkpoints have no publication event or authored
        # parameter snapshot. Their complete policy bytes are the only source.
        policy_text = parts['profile']['text']
    else:
        policy_text = (parts['profile']['text'] + behavior_prompt(behavior)
                       + parts['expression']['guidance'])
    result = {'schema': SCHEMA, 'identity': deepcopy(dict(parts['identity'])),
              'profile': deepcopy(dict(parts['profile'])), 'behavior': behavior,
              'expression': deepcopy(dict(parts['expression'])),
              'policy_text': policy_text, 'policy_sha256': content_sha256(policy_text)}
    result['fingerprint'] = content_sha256(result)
    return result


def review_view_from_message(message: Mapping[str, Any], *, owner_scope: str | None = None,
                             channel: str | None = None) -> dict[str, Any]:
    parts = parts_from_message(message, owner_scope=owner_scope, channel=channel)
    if parts is None:
        raise PersonaPartsRecoveryError('Recover the original Persona parts before building its review view')
    return review_view(parts)
