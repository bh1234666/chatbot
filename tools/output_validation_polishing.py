"""Pure local structured-output polishing utility."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from typing import Any

from src.domain.storage import OwnerScope, typed_facts_hash, validate_presentation, validate_structured_payload


@dataclass(frozen=True, slots=True)
class PolishingReceipt:
    pre_typed_hash: str
    post_typed_hash: str
    structured_facts_preserved: bool
    presentation_hash: str


@dataclass(frozen=True, slots=True)
class PolishingResult:
    structured_payload: dict[str, Any]
    receipt: PolishingReceipt


def polish_structured_output(*, payload: dict[str, Any], presentation: dict[str, str],
                             owner_scope: str) -> PolishingResult:
    """Validate closed facts and replace only the declared presentation field."""
    scope = OwnerScope(owner_scope)
    clean = validate_structured_payload(payload, scope)
    clean_presentation = validate_presentation(presentation)
    pre_hash = typed_facts_hash(clean)
    polished = deepcopy(clean)
    polished["presentation"] = clean_presentation
    post_hash = typed_facts_hash(polished)
    presentation_hash = hashlib.sha256(json.dumps(
        clean_presentation, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    return PolishingResult(
        polished,
        PolishingReceipt(pre_hash, post_hash, pre_hash == post_hash, presentation_hash),
    )


__all__ = ["PolishingReceipt", "PolishingResult", "polish_structured_output"]
