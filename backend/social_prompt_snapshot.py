"""Separate slow persona development from current social feelings/relationships.

Both archive and legacy social owners already compute decay, expiration and
current-member phrasing. Keep those computed fields dynamic and unchanged.
The projector accepts their public natural view, never raw diagnostic state.
"""
from __future__ import annotations

from typing import Any, Mapping

from .memory_prompt_snapshot import SlowContextParts, build_snapshot_parts


SOCIAL_STABLE_FIELDS = frozenset({
    "persona_evolution", "gradual_persona_development", "effect_instruction", "instruction",
})


def split_social_snapshot(view: Mapping[str, Any], *, scope: Mapping[str, Any],
                          current_user_id: str | None,
                          revision: Any = None, input_watermark: Any = None,
                          permission_version: Any = None, current_time: Any = None) -> SlowContextParts:
    """Use the owner's present relation and decay; never calculate a substitute.

    Accepts both PersonaSocialStateService.natural_projection and Runtime's
    _persona_social_prompt view. Unknown future fields stay dynamic, preventing
    an unrecognized current relationship from entering the reusable prefix.
    """
    if revision is None and isinstance(view.get("persona_evolution"), Mapping):
        revision = {"persona_evolution_version": view["persona_evolution"].get("version")}
    return build_snapshot_parts(view, scope=scope, stable_keys=SOCIAL_STABLE_FIELDS,
        snapshot_kind="persona_social_context", revision=revision,
        input_watermark=input_watermark, permission_version=permission_version,
        dynamic_binding={"current_user_id": current_user_id, "current_time": current_time})


__all__ = ["SOCIAL_STABLE_FIELDS", "split_social_snapshot"]
