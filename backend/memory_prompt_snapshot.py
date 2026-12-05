"""Split an authorized memory view without caching or revalidating its owner.

Archive memory owners still check withdrawal, persona version and consumed-input
bounds on every read. This module only projects their *current* result; it never
retains an old valid paragraph when that owner returns a revoked/empty view.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Mapping, Sequence


SCOPE_KEYS = ("owner_scope", "persona_id", "group_id", "archive_id")
MEMORY_DYNAMIC_FIELDS = frozenset({
    "age_seconds", "current_time", "now", "status", "valid_for_action",
    "unavailable_source_turn_keys", "original_snapshot_retained",
})


class SnapshotScopeFault(Exception):
    def __init__(self, fields: Sequence[str]):
        super().__init__("Prompt snapshot needs its original authorized owner scope")
        self.code = "CONTEXT_SNAPSHOT_SCOPE_MISMATCH"
        self.retryable = True
        self.details = {"scope_fields": list(fields), "recovery": "rebuild_from_original_source_owner"}


def validated_scope(scope: Mapping[str, Any], source_scope: Mapping[str, Any] | None = None
                     ) -> dict[str, Any]:
    actual = deepcopy(dict(scope))
    missing = [key for key in SCOPE_KEYS if not isinstance(actual.get(key), str) or not actual[key]]
    if missing:
        raise SnapshotScopeFault(missing)
    if source_scope is not None:
        mismatches = [key for key, value in source_scope.items()
                      if key in actual and actual[key] != value]
        if mismatches:
            raise SnapshotScopeFault(mismatches)
    return actual


@dataclass(frozen=True)
class SlowContextParts:
    stable_content: Mapping[str, Any]
    dynamic_content: Mapping[str, Any]
    fingerprint: str
    original_key_order: tuple[str, ...]

    def combined_view(self) -> dict[str, Any]:
        """Lossless old view, including its original serialization key order."""
        values = {**self.stable_content["snapshot"], **self.dynamic_content["current"]}
        return {key: deepcopy(values[key]) for key in self.original_key_order}

    def provider_parts(self) -> tuple[dict[str, Any], dict[str, Any]]:
        return deepcopy(dict(self.stable_content)), deepcopy(dict(self.dynamic_content))


def build_snapshot_parts(view: Mapping[str, Any], *, scope: Mapping[str, Any],
                         stable_keys: Sequence[str], snapshot_kind: str,
                         revision: Any = None, input_watermark: Any = None,
                         permission_version: Any = None,
                         dynamic_binding: Mapping[str, Any] | None = None) -> SlowContextParts:
    """Build a stateless projection of an already authorized source snapshot."""
    owned_scope = validated_scope(scope, view.get("scope") if isinstance(view.get("scope"), Mapping) else None)
    stable_key_set = set(stable_keys)
    stable = {"schema": "prompt-slow-context.v1", "kind": snapshot_kind,
        "scope": owned_scope, "revision": deepcopy(revision),
        "input_watermark": deepcopy(input_watermark), "permission_version": deepcopy(permission_version),
        "snapshot": {key: deepcopy(value) for key, value in view.items() if key in stable_key_set}}
    fingerprint = hashlib.sha256(json.dumps(stable, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()
    dynamic = {"snapshot_fingerprint": fingerprint,
        "current": {key: deepcopy(value) for key, value in view.items() if key not in stable_key_set},
        "binding": deepcopy(dict(dynamic_binding or {}))}
    return SlowContextParts(stable, dynamic, fingerprint, tuple(view))


def split_memory_snapshot(view: Mapping[str, Any], *, scope: Mapping[str, Any],
                          snapshot_kind: str = "archive_warm_context",
                          revision: Any = None, input_watermark: Any = None,
                          permission_version: Any = None, current_time: Any = None) -> SlowContextParts:
    """Move only dynamic fields; the owner computes age/currentness exactly."""
    if revision is None:
        revision = {key: deepcopy(view[key]) for key in ("revision_id", "version", "as_of", "captured_at") if key in view}
    return build_snapshot_parts(view, scope=scope,
        stable_keys=[key for key in view if key not in MEMORY_DYNAMIC_FIELDS],
        snapshot_kind=snapshot_kind, revision=revision, input_watermark=input_watermark,
        permission_version=permission_version, dynamic_binding={"current_time": current_time})


__all__ = ["SlowContextParts", "SnapshotScopeFault", "validated_scope",
           "build_snapshot_parts", "split_memory_snapshot"]
