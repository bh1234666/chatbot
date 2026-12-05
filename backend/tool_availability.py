"""Runtime tool readiness, separate from the stable authorized schema catalog.

All inputs are owner-observed state. No model supplied availability assertion is
consumed here. Build a fresh view immediately before dispatch, before resource
reservations and handler side effects; the existing handlers still own their
atomic permissions, voice binding, progress fences and provider pins.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from typing import Any, Iterable, Mapping

from .tool_catalog_projection import ToolCatalog, canonical_json, fingerprint


AVAILABILITY_VERSION = "tool-availability-v1"
UNAVAILABLE_CODE = "TOOL_UNAVAILABLE_THIS_TURN"
_ALIAS_DISPATCH: ContextVar[tuple | None] = ContextVar("owner_tool_alias_dispatch", default=None)


class ToolUnavailableThisTurn(Exception):
    """A denial, never a tool receipt or permission to terminate the task."""

    code = UNAVAILABLE_CODE
    status = 403
    category = "availability"
    retryable = True

    def __init__(self, tool_id: str, reason: str, availability: "ToolAvailability"):
        self.tool_id, self.reason = tool_id, reason
        self.details = {
            "canonical_tool_id": tool_id, "reason": reason,
            "available_tool_ids": list(availability.enabled_tool_ids),
            "catalog_fingerprint": availability.catalog_fingerprint,
            "availability_fingerprint": availability.availability_fingerprint,
            "dispatch_started": False, "side_effect_state": "NOT_DISPATCHED",
            "repair_action": "choose_an_enabled_tool_or_reassess_current_task_state",
        }
        super().__init__(f"Tool {tool_id} is unavailable this turn: {reason}")


@dataclass(frozen=True)
class ToolAvailability:
    catalog_fingerprint: str
    availability_fingerprint: str
    enabled_tool_ids: tuple[str, ...]
    stage: str
    owner_scope: str
    activation_epoch: Any
    input_version: Any
    _decisions_json: str
    version: str = AVAILABILITY_VERSION

    @property
    def tools(self) -> dict[str, dict[str, Any]]:
        return json.loads(self._decisions_json)

    def decision(self, tool_id: str) -> dict[str, Any]:
        return self.tools.get(tool_id, {"enabled": False, "reason": "tool_not_in_authorized_catalog"})

    def as_payload(self) -> dict[str, Any]:
        """For a sourced dynamic tail block; never mutate schema descriptions."""
        return {"tool_availability": self.tools,
                "tool_availability_binding": {
                    "version": self.version, "catalog_fingerprint": self.catalog_fingerprint,
                    "availability_fingerprint": self.availability_fingerprint,
                    "stage": self.stage, "activation_epoch": self.activation_epoch,
                    "input_version": self.input_version}}


def build_tool_availability(
    catalog: ToolCatalog, *, voice_forbidden: bool = False,
    progress_available: bool = False,
    generic_binding: Mapping[str, Any] | None = None,
    disabled_tool_ids: Iterable[str] = (), disabled_reasons: Mapping[str, str] | None = None,
    all_disabled_reason: str | None = None,
    activation_epoch: Any = None, input_version: Any = None,
) -> ToolAvailability:
    """Describe current readiness without widening the catalog's authorization.

    A ``generic_binding`` is supplied only when the original owner has one;
    absence does not invent a Generic requirement. A present but invalid binding
    enables nothing. Its exact selected capability alone is model-callable.
    ``disabled_reasons`` can carry existing provider-unbound, health, or readiness
    observations. Reasons on a native producer also disable all its aliases.
    Unknown reason keys never expose additional tools.
    """
    if type(voice_forbidden) is not bool or type(progress_available) is not bool:
        raise ValueError("voice_forbidden and progress_available must be owner-observed booleans")
    if generic_binding is not None and not isinstance(generic_binding, Mapping):
        raise ValueError("generic_binding must be the original owner mapping or None")
    if all_disabled_reason is not None and (not isinstance(all_disabled_reason, str) or not all_disabled_reason):
        raise ValueError("An all-disabled state requires a nonempty reason")
    reasons = dict(disabled_reasons or {})
    if any(not isinstance(reason, str) or not reason for reason in reasons.values()):
        raise ValueError("Disabled tools need a nonempty reason")
    disabled = frozenset(disabled_tool_ids)
    selected = generic_binding.get("capability_id") if generic_binding is not None else None
    valid_binding = isinstance(selected, str) and selected in catalog.tool_ids
    decisions = {}
    for tool in catalog.tool_ids:
        producer = catalog.producer_id(tool)
        reason = None
        if voice_forbidden and (tool.startswith("speech.") or producer.startswith("speech.")):
            reason = "persona_voice_preference_-1"
        elif producer == "conversation.progress_intent" and not progress_available:
            reason = "no_current_progress_opportunity"
        elif all_disabled_reason is not None:
            reason = all_disabled_reason
        elif tool in disabled or producer in disabled:
            reason = "disabled_for_operation"
        elif producer in reasons or tool in reasons:
            reason = reasons.get(producer) or reasons[tool]
        elif generic_binding is not None:
            if not valid_binding:
                reason = "generic_capability_unbound_or_not_authorized"
            elif tool != selected:
                reason = "generic_capability_not_selected"
        decisions[tool] = {"enabled": reason is None, "reason": reason or "available"}
    binding = {"version": AVAILABILITY_VERSION, "catalog_fingerprint": catalog.catalog_fingerprint,
               "stage": catalog.stage, "owner_scope": catalog.owner_scope,
               "activation_epoch": activation_epoch, "input_version": input_version,
               "tool_availability": decisions}
    return ToolAvailability(catalog.catalog_fingerprint, fingerprint(binding),
                            tuple(tool for tool, state in decisions.items() if state["enabled"]),
                            catalog.stage, catalog.owner_scope, activation_epoch, input_version,
                            canonical_json(decisions))


def require_tool_available(availability: ToolAvailability, canonical_tool_id: str) -> None:
    """Fail closed on disabled/unknown tools, using a fresh dispatcher snapshot.

    Resolve provider wire names through the existing exact registry resolver
    before calling. Convert this exception to DomainFault at the dispatcher; no
    dependency on domain.py is introduced by these pure modules.
    """
    decision = availability.decision(canonical_tool_id)
    if decision["enabled"] is not True:
        raise ToolUnavailableThisTurn(canonical_tool_id, decision["reason"], availability)


def with_tool_availability(messages: Iterable[Mapping[str, Any]], availability: ToolAvailability,
                           handle_id: str) -> list[dict[str, Any]]:
    """Replace the owner-issued dynamic tail without mutating static tool schemas."""
    from src.application.context_sources import SOURCE_KEY, sourced_message
    from src.application.context_wire_projection import restore_logical_messages
    messages = restore_logical_messages(messages)
    source_ref = 'operation:' + handle_id + ':tool-availability'
    result = [dict(item) for item in messages if not (
        isinstance(item.get(SOURCE_KEY), Mapping)
        and item[SOURCE_KEY].get('kind') == 'tool_availability'
        and item[SOURCE_KEY].get('source_ref') == source_ref)]
    result.append(sourced_message({'role': 'system', 'content': json.dumps(
        availability.as_payload(), ensure_ascii=False, sort_keys=True)},
        kind='tool_availability', source_ref=source_ref, trust='platform_authority'))
    return result


def callable_ids_from_context(messages, tools) -> set[str]:
    """Read only an owner-issued availability block for context recovery hints."""
    from src.application.context_sources import SOURCE_KEY
    visible = {str((tool.get('function') or {}).get('name')) for tool in (tools or [])}
    for message in reversed(messages):
        source = message.get(SOURCE_KEY)
        if (not isinstance(source, Mapping) or source.get('kind') != 'tool_availability'
                or source.get('trust') != 'platform_authority'):
            continue
        try:
            decisions = json.loads(message.get('content') or '{}')['tool_availability']
        except (ValueError, TypeError, KeyError):
            return set()
        if not isinstance(decisions, dict):
            return set()
        return visible & {tool for tool, state in decisions.items()
                          if isinstance(state, dict) and state.get('enabled') is True}
    return visible


@contextmanager
def trusted_alias_dispatch(*, owner_scope: str, handle_id: str, call_id: str | None,
                           alias_tool_id: str, producer_tool_id: str):
    """Wrap only NativeCapabilityLifecycle's verified internal producer call.

    This is process-local authority, never serialized to a checkpoint or model.
    It does not mark the producer model-callable or bypass any other gate.
    """
    token = _ALIAS_DISPATCH.set((owner_scope, handle_id, call_id, alias_tool_id, producer_tool_id))
    try:
        yield
    finally:
        _ALIAS_DISPATCH.reset(token)


def authorized_alias_reentry(catalog: ToolCatalog, availability: ToolAvailability, *,
                            owner_scope: str, handle_id: str, call_id: str | None,
                            canonical_tool_id: str) -> bool:
    """Allow exact native delegation only when its live alias remains enabled.

    The dispatcher calls this only after a fresh availability build. Only the
    Generic selection difference is waived for the producer. Voice restrictions,
    explicit disables, lost progress opportunities and permission revocations
    still deny the nested call. Atomic producer checks remain mandatory.
    """
    binding = _ALIAS_DISPATCH.get()
    if (not binding or binding[:3] != (owner_scope, handle_id, call_id)
            or binding[4] != canonical_tool_id or catalog.owner_scope != owner_scope
            or availability.owner_scope != owner_scope
            or availability.catalog_fingerprint != catalog.catalog_fingerprint):
        return False
    alias, producer = binding[3:]
    return bool(catalog.alias_targets.get(alias) == producer
                and availability.decision(alias)["enabled"] is True
                and availability.decision(producer)["reason"] == "generic_capability_not_selected")
