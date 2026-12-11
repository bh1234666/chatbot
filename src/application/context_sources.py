"""Owner-issued context provenance, independent of provider wire roles.

Only the message producer may attach ``_context_source``.  Text, files, and
tool bodies are data: this module never parses them to discover provenance.
This is a transport contract, not an authentication mechanism for imported
messages; ingress owners must construct messages rather than accept arbitrary
provider-role dictionaries from a user.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Mapping


SOURCE_KEY = "_context_source"
SOURCE_VERSION = 1
SOURCE_TYPES = frozenset({
    "platform_authority", "task_authority", "accepted_user_input",
    "attributed_input", "untrusted_data", "verified_receipt",
})
AUTHORITY_TYPES = frozenset({"platform_authority", "task_authority"})


@dataclass(frozen=True)
class SourceEnvelope:
    kind: str
    source_ref: str
    source_type: str
    native_role: str
    required: bool = True
    scope: Mapping[str, Any] = field(default_factory=dict)
    attribution: Mapping[str, Any] = field(default_factory=dict)
    reread: Any = None
    compatibility: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if self.source_type not in SOURCE_TYPES:
            raise ValueError("Unknown context source type: " + str(self.source_type))
        if not self.kind or not self.source_ref or not self.native_role:
            raise ValueError("Context source kind, reference, and native role are required")

    @property
    def is_authority(self) -> bool:
        return self.source_type in AUTHORITY_TYPES

    def marker(self) -> dict[str, Any]:
        """Checkpoint-compatible marker; ``trust`` remains for old readers."""
        result = deepcopy(dict(self.extra))
        result.update(version=SOURCE_VERSION, kind=self.kind,
                      source_ref=self.source_ref, source_type=self.source_type,
                      trust=self.source_type, native_role=self.native_role,
                      required=self.required)
        if self.scope:
            result["scope"] = deepcopy(dict(self.scope))
        if self.attribution:
            result["attribution"] = deepcopy(dict(self.attribution))
        if self.reread is not None:
            result["reread"] = deepcopy(self.reread)
        if self.compatibility:
            result["compatibility"] = self.compatibility
        return result

    def manifest(self) -> dict[str, Any]:
        manifest = self.marker()
        # Candidate tool bytes belong to the request assembler, not to diagnostics.
        manifest.pop("withdrawn_prefix_bytes", None)
        return manifest


def sourced_message(message: Mapping[str, Any], *, kind: str,
                    source_ref: str, required: bool = True,
                    trust: str = "untrusted_data", reread: Any = None,
                    source_type: str | None = None,
                    scope: Mapping[str, Any] | None = None,
                    attribution: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Attach an explicit owner declaration without interpreting the content."""
    result = deepcopy(dict(message))
    envelope = SourceEnvelope(kind=str(kind), source_ref=str(source_ref),
        source_type=source_type or trust, native_role=str(message.get("role") or "user"),
        required=bool(required), scope=deepcopy(dict(scope or {})),
        attribution=deepcopy(dict(attribution or {})), reread=deepcopy(reread))
    result[SOURCE_KEY] = envelope.marker()
    return result


def source_from_message(message: Mapping[str, Any], *, index: int = 0) -> SourceEnvelope:
    """Read top-level owner metadata, including recorded legacy compatibility.

    Unmarked system/developer messages are existing owner-created rules and
    retain their native role.  This compatibility is explicit in the manifest;
    no wording, JSON keys inside content, or text hashes confer authority.
    A present but malformed/unknown marker never takes that legacy path.
    """
    role = str(message.get("role") or "user")
    if SOURCE_KEY not in message:
        authority = role in {"system", "developer"}
        return SourceEnvelope(kind="legacy_platform_rule" if authority else "legacy_message",
            source_ref="legacy:message:" + str(index),
            source_type="platform_authority" if authority else "untrusted_data",
            native_role=role, required=authority,
            compatibility="unmarked_owner_rule" if authority else "unmarked_owner_message")
    raw = message.get(SOURCE_KEY)
    if not isinstance(raw, Mapping):
        return SourceEnvelope(kind="invalid_source_metadata", source_ref="legacy:invalid:" + str(index),
            source_type="untrusted_data", native_role=role, required=True,
            compatibility="invalid_owner_marker")
    marker = deepcopy(dict(raw))
    declared = marker.get("source_type", marker.get("trust", "untrusted_data"))
    compatible = marker.get("compatibility")
    if not isinstance(declared, str) or declared not in SOURCE_TYPES:
        declared = "untrusted_data"
        compatible = "unknown_owner_source_type"
    scope = marker.get("scope")
    attribution = marker.get("attribution")
    known = {"version", "kind", "source_ref", "source_type", "trust", "native_role",
             "required", "scope", "attribution", "reread", "compatibility"}
    return SourceEnvelope(kind=str(marker.get("kind") or "legacy_tagged_message"),
        source_ref=str(marker.get("source_ref") or "legacy:tagged:" + str(index)),
        source_type=declared, native_role=role,
        required=marker.get("required", role in {"system", "developer"}) is True,
        scope=scope if isinstance(scope, Mapping) else {},
        attribution=attribution if isinstance(attribution, Mapping) else {},
        reread=marker.get("reread"), compatibility=compatible,
        extra={key: value for key, value in marker.items() if key not in known})


__all__ = ["SOURCE_KEY", "SOURCE_VERSION", "SOURCE_TYPES", "AUTHORITY_TYPES",
           "SourceEnvelope", "source_from_message", "sourced_message"]
