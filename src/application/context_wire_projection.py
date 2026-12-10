"""Project source-aware context without letting data acquire instruction roles.

The wire dictionaries serialize as ordinary provider messages.  Their Python
attributes retain provenance across deepcopy, list expansion, and filtering;
attributes never enter provider JSON.  Restore logical messages *before* a
JSON roundtrip or conversion to plain dicts, since those operations erase the
side channel by design.  Checkpoints retain logical messages, never wire views.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Iterable, Mapping, Sequence

from .context_sources import SOURCE_KEY, SourceEnvelope, source_from_message
from .context_json_order import ordered_json_content
from .context_payload_projection import repeated_background_views, apply_background_view, _json_body


PROJECTION_VERSION = 4
DATA_BOUNDARY = "context_source_data"


class ContextProjectionFault(Exception):
    def __init__(self, code: str, message: str, *, details: Any = None):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details
        self.retryable = True


class WireMessage(dict):
    """Ordinary JSON dict with process-local, owner-issued source metadata."""

    def __init__(self, message: Mapping[str, Any], *, source: SourceEnvelope,
                 original_marker: Any, had_marker: bool,
                 logical_role: str, logical_content: Any,
                 role_projected: bool = False, content_projected: bool = False):
        super().__init__(deepcopy(dict(message)))
        self.source = source
        self.original_marker = deepcopy(original_marker)
        self.had_marker = had_marker
        self.logical_role = logical_role
        self.logical_content = deepcopy(logical_content)
        self.role_projected = role_projected
        self.content_projected = content_projected
        self.projected_content = deepcopy(self.get("content"))

    def logical_message(self) -> dict[str, Any]:
        result = deepcopy(dict(self))
        # Tool names may legitimately be transformed by the provider adapter.
        # Retain its current calls/arguments, rather than replay a stale copy.
        if self.role_projected or self.content_projected:
            projected_role = 'user' if self.role_projected else self.logical_role
            if result.get("role") != projected_role or result.get("content") != self.projected_content:
                raise ContextProjectionFault("CONTEXT_PROJECTED_VIEW_CHANGED",
                    "Changed data projection must be rebuilt by its source owner",
                    details={"source_ref": self.source.source_ref})
            result["role"] = self.logical_role
            result["content"] = deepcopy(self.logical_content)
        elif result.get("role") != self.logical_role:
            raise ContextProjectionFault("CONTEXT_PROJECTED_ROLE_CHANGED",
                "Changed message role must be rebuilt by its source owner",
                details={"source_ref": self.source.source_ref})
        if self.had_marker:
            result[SOURCE_KEY] = deepcopy(self.original_marker)
        else:
            result.pop(SOURCE_KEY, None)
        return result


class WireMessages(list):
    """List-compatible provider view; element side channels survive list copies."""

    @property
    def source_manifest(self) -> list[dict[str, Any]]:
        return [message.source.manifest() if isinstance(message, WireMessage)
                else source_from_message(message, index=index).manifest()
                for index, message in enumerate(self)]

    def logical_messages(self) -> list[dict[str, Any]]:
        return restore_logical_messages(self)


@dataclass(frozen=True)
class ContextProjection:
    wire_messages: WireMessages
    source_manifest: tuple[dict[str, Any], ...]
    wire_hash: str
    version: int = PROJECTION_VERSION


def restore_logical_messages(messages: Iterable[Mapping[str, Any]] | ContextProjection
                             ) -> list[dict[str, Any]]:
    """Recover owner messages without classifying a naked wire array again."""
    if isinstance(messages, ContextProjection):
        messages = messages.wire_messages
    return [message.logical_message() if isinstance(message, WireMessage)
            else deepcopy(dict(message)) for message in messages]


def _boundary_content(message: Mapping[str, Any], source: SourceEnvelope) -> Any:
    content = deepcopy(message.get("content"))
    # Request-local owner references stay in the manifest/sidecar. They are
    # not provider instructions or content locators, and would split stable prefixes.
    # Explicit references inside content and author attribution remain verbatim.
    header = {"source_type": source.source_type, "kind": source.kind,
              "native_role": source.native_role,
              "instruction_scope": "data_only"}
    if source.attribution:
        header["attribution"] = deepcopy(dict(source.attribution))
    if isinstance(content, list):
        # Do not stringify images/audio. Provider multimodal parts remain intact.
        return [{"type": "text", "text": json.dumps({DATA_BOUNDARY: header},
                    ensure_ascii=False, separators=(",", ":"))}, *content]
    # Owner-composed QQ envelopes already have a structured representation.
    # Nest it directly instead of JSON-encoding a JSON string. Raw user text,
    # tool payloads and ambiguous JSON retain their original representation.
    if source.kind in {'conversation_history', 'contextual_fact',
                       'current_turn_authority', 'preparation_handoff'}:
        structured = _json_body(content)
        if isinstance(structured, dict):
            content = structured
    return json.dumps({DATA_BOUNDARY: {**header, "content": content}},
                      ensure_ascii=False, separators=(",", ":"))


def project_message(message: Mapping[str, Any], *, index: int = 0) -> WireMessage:
    if isinstance(message, WireMessage):
        # Validate any owner-visible edits before keeping its source sidecar.
        message.logical_message()
        item = deepcopy(message)
        item.pop(SOURCE_KEY, None)
        return item
    source = source_from_message(message, index=index)
    item = deepcopy({key: value for key, value in message.items() if key != SOURCE_KEY})
    native_role = str(item.get("role") or "user")
    role_projected = native_role in {"system", "developer"} and not source.is_authority
    content_projected = False
    if role_projected:
        item["role"] = "user"
        if source.source_type != "accepted_user_input":
            item["content"] = _boundary_content(message, source)
    else:
        ordered_content = ordered_json_content(message, source)
        if ordered_content is not None and ordered_content != item.get('content'):
            item['content'] = ordered_content
            content_projected = True
        # Internal prompts can share the owner's conversation after a handoff.
        # Make their actual origin explicit in the user-role history on the wire.
        if (native_role == 'user' and source.kind == 'conversation_history'
                and source.source_type == 'untrusted_data'
                and source.attribution.get('input_origin') in ('handoff', 'self')):
            item['content'] = _boundary_content(message, source)
            content_projected = True
    if (native_role == "assistant" and not item.get("tool_calls")
            and isinstance(item.get("content"), str)
            and source.kind in {"qq_review_feedback", "execution_recovery_feedback"}
            and source.source_type == "untrusted_data"
            and source.source_ref.endswith(":proposal")
            and item.get("reasoning_content") is None):
        # Owner-composed feedback has no hidden model state. Real state is never
        # overwritten, and feedback does not acquire a platform role.
        item["reasoning_content"] = ""
    return WireMessage(item, source=source, original_marker=message.get(SOURCE_KEY),
        had_marker=SOURCE_KEY in message, logical_role=native_role,
        logical_content=message.get("content"), role_projected=role_projected,
        content_projected=content_projected)


def project_indexed_message(message: Mapping[str, Any], *, index: int, views: Mapping[int, Any]) -> WireMessage:
    """``project_message`` plus the shared duplicate-background provider view.

    Used by the production assembler so its provider view equals
    ``project_context`` for the same logical messages.
    """
    item = project_message(message, index=index)
    if index in views and not isinstance(message, WireMessage):
        apply_background_view(item, message, views[index], _boundary_content)
    return item


def validate_tool_pairing(messages: Sequence[Mapping[str, Any]]) -> None:
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.get("role") == "tool":
            raise ContextProjectionFault("MODEL_PAYLOAD_TOOL_ORPHAN",
                "Provider payload contains an orphan tool result", details={"message_index": index})
        calls = message.get("tool_calls") if message.get("role") == "assistant" else None
        if not calls:
            index += 1
            continue
        ids = [str(call.get("id") or "") for call in calls]
        if not all(ids) or len(ids) != len(set(ids)):
            raise ContextProjectionFault("MODEL_PAYLOAD_CALL_IDS_INVALID",
                "Provider payload tool call ids are missing or duplicated",
                details={"message_index": index, "call_count": len(ids)})
        cursor = index + 1
        while cursor < len(messages) and messages[cursor].get("role") == "tool":
            cursor += 1
        actual = [str(item.get("tool_call_id") or "") for item in messages[index + 1:cursor]]
        if actual != ids:
            raise ContextProjectionFault("MODEL_PAYLOAD_PAIRING_INVALID",
                "Provider payload assistant/tool batch is not exactly paired in order",
                details={"message_index": index, "call_count": len(ids), "result_count": len(actual)})
        index = cursor


def project_context(messages: Sequence[Mapping[str, Any]] | ContextProjection,
                    *, validate_pairing: bool = True) -> ContextProjection:
    if isinstance(messages, ContextProjection):
        messages = messages.wire_messages
    # A caller may filter an already projected list and remove its anchor.
    # Rebuild from the retained logical sources before making new references.
    messages = restore_logical_messages(messages)
    if validate_pairing:
        validate_tool_pairing(messages)
    views = repeated_background_views(messages)
    wire = WireMessages()
    for index, message in enumerate(messages):
        wire.append(project_indexed_message(message, index=index, views=views))
    payload = json.dumps(wire, ensure_ascii=False, separators=(",", ":"))
    return ContextProjection(wire_messages=wire,
        source_manifest=tuple(wire.source_manifest),
        wire_hash=hashlib.sha256(payload.encode("utf-8")).hexdigest())


__all__ = ["PROJECTION_VERSION", "DATA_BOUNDARY", "ContextProjectionFault",
           "ContextProjection", "WireMessage", "WireMessages", "project_message",
           "project_context", "project_indexed_message", "restore_logical_messages",
           "validate_tool_pairing"]
