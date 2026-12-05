"""Attach slow-context parts to owner messages without changing provider text.

This adapter runs after existing source owners have authorized and refreshed
their views. It only records a lossless projection under internal provenance;
the combined message stays byte-identical. Refresh is explicit and recomputes
all blocks from the current owner message, never a cached old paragraph.
"""
from __future__ import annotations

from copy import deepcopy
import json
from typing import Any, Mapping, Sequence

from src.application.context_sources import SOURCE_KEY
from .memory_prompt_snapshot import SnapshotScopeFault, split_memory_snapshot, validated_scope
from .social_prompt_snapshot import split_social_snapshot


SNAPSHOT_KEY = "slow_context_parts"
SCHEMA = "prompt-slow-context-bindings.v1"
_UNCHANGED = object()
SLOTS = (
    (("archive_warm_context",), "memory"),
    (("archive_long_term_memory",), "memory_text"),
    (("historical_conversation_memory",), "memory_text"),
    (("lived_social_context",), "social"),
    (("social_experience",), "social"),
    (("current_turn_authority", "archive_persona_context", "warm_context"), "memory"),
    (("current_turn_authority", "archive_persona_context", "social"), "social"),
)


class MemoryProjectionFault(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, True
        self.details = {"recovery": "rebuild_from_original_source_owner"}


def _at(value: Mapping[str, Any], path: Sequence[str]) -> Any:
    current: Any = value
    for key in path:
        if not isinstance(current, Mapping) or key not in current:
            return None
        current = current[key]
    return current


def _payload(message: Mapping[str, Any]) -> dict[str, Any] | None:
    text = message.get("content")
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def attach_memory_snapshot(message: Mapping[str, Any], *, scope: Mapping[str, Any],
                            current_user_id: str | None = None, input_watermark: Any = None,
                            permission_version: Any = None, current_time: Any = None) -> dict[str, Any]:
    """Project known owner-composed blocks; preserve exact role/content/marker.

    Call only on logical messages from the producer, never from incoming user
    JSON. A source marker must already exist: this adapter cannot mint a
    trusted role or infer owner scope from text. All existing marker fields,
    including persona parts and review bindings, are retained.
    """
    result = deepcopy(dict(message))
    marker = result.get(SOURCE_KEY)
    value = _payload(result)
    if value is None:
        if isinstance(marker, dict):
            marker.pop(SNAPSHOT_KEY, None)
        return result
    selected = []
    for path, kind in SLOTS:
        block = _at(value, path)
        if block is not None and (isinstance(block, Mapping) or kind == "memory_text" and isinstance(block, str)):
            selected.append((path, kind, block))
    if not selected:
        if isinstance(marker, dict):
            marker.pop(SNAPSHOT_KEY, None)
        return result
    if not isinstance(marker, dict) or not marker.get("source_ref"):
        raise MemoryProjectionFault("CONTEXT_SNAPSHOT_SOURCE_REQUIRED",
            "A memory projection requires the original owner source marker")
    owned_scope = validated_scope(scope)
    previous = marker.get(SNAPSHOT_KEY)
    if isinstance(previous, Mapping):
        old_binding = previous.get("owner_binding")
        old_scope = old_binding.get("scope") if isinstance(old_binding, Mapping) else None
        if isinstance(old_scope, Mapping):
            # Live state/version may change, but a message cannot silently move
            # between owners/personas/groups/archives through a metadata refresh.
            mismatches = [key for key in ("owner_scope", "persona_id", "group_id", "archive_id")
                          if old_scope.get(key) != owned_scope.get(key)]
            if mismatches:
                raise SnapshotScopeFault(mismatches)
    blocks = []
    for path, kind, block in selected:
        if kind == "social":
            parts = split_social_snapshot(block, scope=owned_scope, current_user_id=current_user_id,
                input_watermark=input_watermark, permission_version=permission_version, current_time=current_time)
            combined = parts.combined_view()
        else:
            projected = {"text": block, "captured_at": value.get("captured_at")} if isinstance(block, str) else block
            parts = split_memory_snapshot(projected, scope=owned_scope,
                snapshot_kind=".".join(path), input_watermark=input_watermark,
                permission_version=permission_version, current_time=current_time)
            combined = parts.combined_view()
            if isinstance(block, str):
                combined = combined["text"]
        if combined != block:
            raise MemoryProjectionFault("CONTEXT_SNAPSHOT_COMBINATION_CHANGED",
                "Slow-context projection must preserve the complete owner view")
        stable, dynamic = parts.provider_parts()
        blocks.append({"path": list(path), "kind": kind, "fingerprint": parts.fingerprint,
                       "stable": stable, "dynamic": dynamic})
    marker[SNAPSHOT_KEY] = {"schema": SCHEMA, "owner_binding": {
        "scope": owned_scope, "current_user_id": current_user_id,
        "input_watermark": deepcopy(input_watermark), "permission_version": deepcopy(permission_version),
        "current_time": deepcopy(current_time)}, "blocks": blocks}
    return result


def refresh_memory_snapshot(message: Mapping[str, Any], *, owner_binding: Mapping[str, Any] | None = None,
                            current_user_id: Any = _UNCHANGED, input_watermark: Any = _UNCHANGED,
                            permission_version: Any = _UNCHANGED, current_time: Any = _UNCHANGED
                            ) -> dict[str, Any]:
    """Rebuild metadata after owner code changes/withdraws either message block.

    When the accepted input/user/version changes, provide the new binding.
    Otherwise the saved owner-issued binding is reused. This never re-reads or
    validates a source; live owner validity checks must precede the call.
    """
    marker = message.get(SOURCE_KEY)
    prior = marker.get(SNAPSHOT_KEY) if isinstance(marker, Mapping) else None
    if owner_binding is None:
        owner_binding = prior.get("owner_binding") if isinstance(prior, Mapping) else None
    if not isinstance(owner_binding, Mapping):
        return deepcopy(dict(message))
    updated_binding = deepcopy(dict(owner_binding))
    for key, new_value in (("current_user_id", current_user_id), ("input_watermark", input_watermark),
                           ("permission_version", permission_version), ("current_time", current_time)):
        if new_value is not _UNCHANGED:
            updated_binding[key] = new_value
    if not isinstance(updated_binding.get("scope"), Mapping):
        raise MemoryProjectionFault("CONTEXT_SNAPSHOT_BINDING_INVALID", "Original memory scope is missing")
    return attach_memory_snapshot(message, scope=updated_binding["scope"],
        **{key: updated_binding.get(key) for key in
           ("current_user_id", "input_watermark", "permission_version", "current_time")})


def refresh_memory_snapshots(messages: Sequence[Mapping[str, Any]], *,
                             owner_binding: Mapping[str, Any] | None = None,
                             current_user_id: Any = _UNCHANGED, input_watermark: Any = _UNCHANGED,
                             permission_version: Any = _UNCHANGED, current_time: Any = _UNCHANGED
                             ) -> list[dict[str, Any]]:
    """Refresh existing per-message bindings; unrelated messages stay unchanged."""
    from src.application.context_wire_projection import restore_logical_messages
    result = []
    messages = restore_logical_messages(messages)
    for message in messages:
        marker = message.get(SOURCE_KEY)
        if isinstance(marker, Mapping) and SNAPSHOT_KEY in marker:
            result.append(refresh_memory_snapshot(message, owner_binding=owner_binding,
                current_user_id=current_user_id, input_watermark=input_watermark,
                permission_version=permission_version, current_time=current_time))
        else:
            result.append(deepcopy(dict(message)))
    return result


__all__ = ["SNAPSHOT_KEY", "SCHEMA", "SLOTS", "MemoryProjectionFault",
           "attach_memory_snapshot", "refresh_memory_snapshot", "refresh_memory_snapshots"]
