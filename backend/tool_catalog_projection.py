"""Stable tool schemas projected from an already authorized owner catalog.

This module does not grant permissions or query mutable runtime state. The
dispatcher supplies its effective owner/workspace/endpoint authorization view;
the projection only narrows that view by stage and voice design authority.
Per-turn readiness belongs to :mod:`tool_availability`.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Iterable, Mapping


CATALOG_VERSION = "tool-catalog-v1"
TOOL_AVAILABILITY_INSTRUCTION = (
    "The current tool_availability block controls whether this tool may be called. "
    "A listed schema is not permission to execute: call only when enabled is true. "
    "Unavailability is not completion evidence; continue with allowed work or recovery."
)
PREPARATION_READ_TOOLS = frozenset({
    "memory.retrieve", "retrieval.domain_query", "web.search", "network.fetch", "tool.result.read",
})
_STAGES = {"R1": "preparation_advisory", "R2": "content_preparation", "R3": "persona_render"}


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def normalize_stage(stage: str) -> str:
    if not isinstance(stage, str) or not stage:
        raise ValueError("A nonempty runtime stage is required")
    return _STAGES.get(stage, stage)


@dataclass(frozen=True)
class ToolCatalog:
    """An immutable schema snapshot; every mutable view is a detached copy."""

    stage: str
    owner_scope: str
    channel: str
    endpoint_id: str
    registry_version: str
    authorization_version: str
    local_voice_design: bool
    tool_ids: tuple[str, ...]
    catalog_fingerprint: str
    _schemas_json: str
    _alias_targets: tuple[tuple[str, str], ...]
    version: str = CATALOG_VERSION

    @property
    def schemas(self) -> list[dict[str, Any]]:
        return json.loads(self._schemas_json)

    @property
    def alias_targets(self) -> dict[str, str]:
        return dict(self._alias_targets)

    def producer_id(self, tool_id: str) -> str:
        return dict(self._alias_targets).get(tool_id, tool_id)

    def as_dict(self) -> dict[str, Any]:
        return {"version": self.version, "stage": self.stage, "owner_scope": self.owner_scope,
                "channel": self.channel, "endpoint_id": self.endpoint_id, "registry_version": self.registry_version,
                "authorization_version": self.authorization_version,
                "local_voice_design": self.local_voice_design, "schemas": self.schemas,
                "alias_targets": self.alias_targets, "catalog_fingerprint": self.catalog_fingerprint}


def build_tool_catalog(
    authorized_schemas: Iterable[Mapping[str, Any]], *,
    stage: str = "content_preparation", owner_scope: str, channel: str = "", endpoint_id: str = "",
    registry_version: str = "", authorization_version: str = "",
    alias_targets: Mapping[str, str] | None = None,
    read_only_tool_ids: Iterable[str] | None = None,
    local_voice_design: bool = False,
) -> ToolCatalog:
    """Build a stable authorized upper bound, never a set of callable tools.

    ``authorized_schemas`` and ``alias_targets`` must come from the registry and
    permission owner, not a model response or checkpoint's model-authored fields.
    Unknown/unauthorized alias producers are omitted. Native aliases cannot chain
    in the current registry, so an alias-to-alias mapping is also omitted.

    ``local_voice_design`` must be resolved from the admitted root operation;
    neither a helper-local channel string nor tool arguments can establish it.
    """
    stage = normalize_stage(stage)
    if not isinstance(owner_scope, str) or not owner_scope:
        raise ValueError("An authoritative owner_scope is required")
    if type(local_voice_design) is not bool:
        raise ValueError("local_voice_design must be an authoritative boolean")
    schemas: dict[str, dict[str, Any]] = {}
    if stage != "persona_render":
        for source in authorized_schemas:
            schema = json.loads(canonical_json(source))
            function = schema.get("function")
            if schema.get("type") != "function" or not isinstance(function, dict):
                raise ValueError("Only canonical function tool schemas are supported")
            tool_id = function.get("name")
            if not isinstance(tool_id, str) or not tool_id:
                raise ValueError("A canonical tool name is required")
            if tool_id in schemas:
                raise ValueError("Duplicate canonical tool name: " + tool_id)
            if "x_native_alias" in schema:
                raise ValueError("Alias metadata must be verified and removed by the registry owner")
            schemas[tool_id] = schema
    declared_aliases = dict(alias_targets or {})
    aliases = {tool: producer for tool, producer in declared_aliases.items()
               if tool in schemas and producer in schemas and tool != producer
               and producer not in declared_aliases}
    for tool in set(declared_aliases) & set(schemas) - set(aliases):
        del schemas[tool]

    if stage == "preparation_advisory":
        # A custom allowlist can narrow the existing R1 boundary, never widen it.
        read_only = PREPARATION_READ_TOOLS & (
            frozenset(read_only_tool_ids) if read_only_tool_ids is not None else PREPARATION_READ_TOOLS)
        schemas = {tool: schema for tool, schema in schemas.items()
                   if tool in read_only and aliases.get(tool, tool) in read_only}
    elif read_only_tool_ids is not None:
        read_only = frozenset(read_only_tool_ids)
        schemas = {tool: schema for tool, schema in schemas.items()
                   if tool in read_only and aliases.get(tool, tool) in read_only}

    for tool, schema in schemas.items():
        if aliases.get(tool, tool) == "speech.tts":
            # This changes only with the root's authorization class, not with
            # voice preference, progress opportunities, or a model's request.
            from .speech.expression import restrict_tool
            schema = restrict_tool(schema, local_voice_design)
            schemas[tool] = schema
        description = str(schema["function"].get("description") or "")
        instruction = "Canonical tool ID: " + tool + ". " + TOOL_AVAILABILITY_INSTRUCTION
        if not description.endswith(instruction):
            schema["function"]["description"] = (
                description + ("\n" if description else "") + instruction)

    aliases = {tool: producer for tool, producer in aliases.items() if tool in schemas}
    ordered = [schemas[tool] for tool in sorted(schemas)]
    identity = {"version": CATALOG_VERSION, "stage": stage, "owner_scope": owner_scope,
                "channel": channel, "endpoint_id": endpoint_id, "registry_version": str(registry_version),
                "authorization_version": str(authorization_version),
                "local_voice_design": local_voice_design, "schemas": ordered, "alias_targets": aliases}
    return ToolCatalog(stage, owner_scope, channel, endpoint_id, str(registry_version), str(authorization_version),
                       local_voice_design, tuple(sorted(schemas)), fingerprint(identity),
                       canonical_json(ordered), tuple(sorted(aliases.items())))
