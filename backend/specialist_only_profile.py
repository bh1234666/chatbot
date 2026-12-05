"""Fail-closed restrictions for the switchable specialist-only deployment."""
from __future__ import annotations

import os
import json
from pathlib import Path
from functools import lru_cache

from .domain import DomainFault


def enabled() -> bool:
    return os.environ.get("AFV2_SPECIALIST_ONLY_PROFILE") == "1"


BLOCKED_TOOLS = frozenset({"media.ocr", "speech.tts"})


@lru_cache(maxsize=8)
def _configuration(path: str, modified: int) -> dict:
    return json.loads(Path(path).read_text("utf-8-sig"))


def forbidden_tool(tool_id: str) -> bool:
    if tool_id not in BLOCKED_TOOLS:
        return False
    if enabled():
        return True
    path = os.environ.get("AFV2_CONFIG")
    if not path:
        return False
    config = _configuration(path, Path(path).stat().st_mtime_ns)
    mounts = config.get("tool_mounts") or {}
    if tool_id in mounts:
        return mounts[tool_id] is False
    providers = (config.get("local_initialization") or {}).get("providers") or {}
    names = ("tts",) if tool_id == "speech.tts" else ("umiocr", "mineru")
    present = [providers[name] for name in names if name in providers]
    return bool(present) and all(item.get("enabled") is False for item in present)


def require_tool(tool_id: str) -> None:
    if forbidden_tool(tool_id):
        raise DomainFault(403, "SPECIALIST_ONLY_TOOL_DISABLED", "authorization",
                          "Requested tool is not mounted; select a published tool")


def available_tools(tool_ids):
    return [tool_id for tool_id in tool_ids if not forbidden_tool(tool_id)]


def project_voice_configuration(value):
    if not forbidden_tool('speech.tts'):
        return value
    if isinstance(value, dict):
        return {key: project_voice_configuration(item) for key, item in value.items()
                if not key.startswith('voice_')}
    return value


def project_media_result(value):
    """Omit unmounted local-provider metadata; never rewrite source text."""
    if not forbidden_tool('media.ocr'):
        return value
    if isinstance(value, dict):
        return {key: project_media_result(item) for key, item in value.items()
                if 'ocr' not in key.lower()}
    if isinstance(value, list):
        return [project_media_result(item) for item in value]
    return value


def require_endpoint(kind: str, launch_mode: str = "external") -> None:
    if forbidden_tool({"tts": "speech.tts", "ocr": "media.ocr"}.get(kind.lower(), "")):
        raise DomainFault(403, "SPECIALIST_ONLY_ENDPOINT_DISABLED", "authorization",
                          "Requested endpoint kind is not mounted")
