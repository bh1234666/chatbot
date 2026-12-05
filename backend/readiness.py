from __future__ import annotations

from typing import Any


def qq_identity_ready(defaults: dict[str, Any], pinned_endpoints: int,
                      missing_bot_identity: tuple[str, ...]) -> bool:
    return (not (defaults and defaults.get("enabled") is True)
            or bool(str(defaults.get("bot_identity") or "").strip())
            or (pinned_endpoints > 0 and not missing_bot_identity))
