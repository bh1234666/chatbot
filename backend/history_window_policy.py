"""Select complete owner-rendered history groups; never own archive state.

The default suffix algorithm matches Store.conversation_history's R168 byte
selection.  Anchored capacity boundaries are a separate opt-in candidate for
shadow measurement.  Required inputs and receipts take priority over caching.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Mapping, Sequence

from src.application.context_wire_projection import validate_tool_pairing


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def anchored_window_start(total: int, minimum: int, step: int) -> int:
    """The existing Store turn anchor, including its boundary compatibility."""
    minimum = max(1, int(minimum))
    step = max(1, int(step))
    if total <= minimum + step:
        return 0
    return ((total - minimum) // step) * step


class HistoryCapacityFault(Exception):
    def __init__(self, *, required_bytes: int, byte_budget: int, source_refs: Sequence[str]):
        super().__init__("Required complete history units exceed available context capacity")
        self.code = "MODEL_PAYLOAD_BUDGET_EXCEEDED"
        self.retryable = True
        self.details = {"required_bytes": required_bytes, "byte_budget": byte_budget,
                        "required_source_refs": list(source_refs),
                        "recovery": "context_rebuild_or_explicit_continue"}


class HistorySourceFault(Exception):
    def __init__(self, *, missing_unit_ids: Sequence[str], missing_source_refs: Sequence[str]):
        super().__init__("Required history sources must be rebuilt by their original owner")
        self.code = "CONTEXT_REQUIRED_SOURCE_MISSING"
        self.retryable = True
        self.details = {"missing_unit_ids": list(missing_unit_ids),
                        "missing_source_refs": list(missing_source_refs),
                        "recovery": "rebuild_history_from_source_owner"}


@dataclass(frozen=True)
class HistoryUnit:
    unit_id: str
    messages: tuple[Mapping[str, Any], ...]
    required: bool = False
    source_refs: tuple[str, ...] = ()
    reread: tuple[Mapping[str, Any], ...] = ()

    @classmethod
    def from_group(cls, group: Sequence[Mapping[str, Any]], *, unit_id: str) -> "HistoryUnit":
        messages = tuple(deepcopy(dict(message)) for message in group)
        sources = [message.get("_context_source") for message in messages]
        sources = [source for source in sources if isinstance(source, Mapping)]
        return cls(str(unit_id), messages,
            any(source.get("required") is True for source in sources),
            tuple(dict.fromkeys(str(source["source_ref"]) for source in sources if source.get("source_ref"))),
            tuple(deepcopy(source["reread"]) for source in sources if isinstance(source.get("reread"), Mapping)))

    @property
    def byte_size(self) -> int:
        return len(_json(list(self.messages)).encode("utf-8"))


@dataclass(frozen=True)
class HistoryWindow:
    units: tuple[HistoryUnit, ...]
    selected_indices: tuple[int, ...]
    omitted_indices: tuple[int, ...]
    payload_bytes: int
    anchor: int
    selection_reasons: tuple[str, ...]
    fingerprint: str
    recovery_references: tuple[Mapping[str, Any], ...] = ()
    input_watermark: Any = None
    candidate_enabled: bool = False

    def groups(self) -> list[list[dict[str, Any]]]:
        return [[deepcopy(dict(message)) for message in unit.messages] for unit in self.units]

    def messages(self) -> list[dict[str, Any]]:
        return [message for group in self.groups() for message in group]

    def manifest(self) -> dict[str, Any]:
        return {"selected_unit_ids": [unit.unit_id for unit in self.units],
                "selected_indices": list(self.selected_indices), "omitted_indices": list(self.omitted_indices),
                "payload_bytes": self.payload_bytes, "anchor": self.anchor,
                "selection_reasons": list(self.selection_reasons), "fingerprint": self.fingerprint,
                "recovery_references": deepcopy(list(self.recovery_references)),
                "input_watermark": deepcopy(self.input_watermark), "candidate_enabled": self.candidate_enabled}


def provider_history_coverage(coverage: Mapping[str, Any]) -> dict[str, Any]:
    """Keep archive visibility/retrieval facts, summarize internal index diagnostics.

    Selection manifests remain complete in Store/checkpoints. Per-unit indices
    and repeated selection reasons cannot serve as conversation evidence or
    retrieval keys; sending thousands of them only inflates the provider prompt.
    Unknown fields and actual recovery references are preserved verbatim.
    """
    result = deepcopy(dict(coverage))
    selection = result.get('selection')
    if not isinstance(selection, dict):
        return result
    for key, count_key in (
            ('selected_unit_ids', 'selected_unit_count'),
            ('selected_indices', 'selected_index_count'),
            ('omitted_indices', 'omitted_index_count')):
        values = selection.get(key)
        if isinstance(values, list):
            selection.pop(key)
            selection[count_key] = len(values)
    reasons = selection.get('selection_reasons')
    if isinstance(reasons, list) and all(isinstance(value, str) for value in reasons):
        counts: dict[str, int] = {}
        for reason in reasons:
            counts[reason] = counts.get(reason, 0) + 1
        selection.pop('selection_reasons')
        selection['selection_reason_counts'] = counts
    return result


def select_history_window(groups: Sequence[HistoryUnit | Sequence[Mapping[str, Any]]], *,
                          byte_budget: int | None = None, anchor: int = 0,
                          required_unit_ids: Sequence[str] = (),
                          required_source_refs: Sequence[str] = (),
                          callable_tool_ids: Sequence[str] = (),
                          input_watermark: Any = None,
                          capacity_anchor_step: int = 1) -> HistoryWindow:
    """Choose complete units, preserving the baseline suffix unless requested.

    ``anchor`` records the existing archive/turn start; it does not filter the
    already owner-selected groups again. ``capacity_anchor_step>1`` enables a
    candidate boundary rounded forward in whole units; default 1 is unchanged.
    Reread references are offered only if their reader is genuinely callable.
    """
    units = [unit if isinstance(unit, HistoryUnit) else HistoryUnit.from_group(unit, unit_id=str(index))
             for index, unit in enumerate(groups)]
    for unit in units:
        validate_tool_pairing(unit.messages)
    ids = [unit.unit_id for unit in units]
    if len(ids) != len(set(ids)):
        raise ValueError("History units require unique owner identifiers")
    if type(capacity_anchor_step) is not int or capacity_anchor_step < 1:
        raise ValueError("capacity_anchor_step must be a positive integer")
    requested_ids, requested_refs = set(required_unit_ids), set(required_source_refs)
    missing = requested_ids - set(ids)
    missing_refs = requested_refs - {ref for unit in units for ref in unit.source_refs}
    if missing or missing_refs:
        raise HistorySourceFault(missing_unit_ids=sorted(missing), missing_source_refs=sorted(missing_refs))
    required = {index for index, unit in enumerate(units)
                if unit.required or unit.unit_id in requested_ids or requested_refs.intersection(unit.source_refs)}
    # The existing suffix loop serializes only the retained tail and its first
    # rejected predecessor. Keep that bound for large history windows; only
    # extra required units need their byte cost measured.
    sizes: dict[int, int] = {}

    def size_for(index: int) -> int:
        if index not in sizes:
            sizes[index] = units[index].byte_size
        return sizes[index]

    budget = None if byte_budget is None else max(0, int(byte_budget))
    selected: set[int] = set()
    remaining = budget
    for index in reversed(range(len(units))):
        size = size_for(index)
        if remaining is not None and size > remaining:
            break
        selected.add(index)
        if remaining is not None:
            remaining -= size
    suffix_start = min(selected, default=len(units))
    required_bytes = sum(size_for(index) for index in required)
    if budget is not None and required_bytes > budget:
        refs = sorted({ref for index in required for ref in units[index].source_refs})
        raise HistoryCapacityFault(required_bytes=required_bytes, byte_budget=budget, source_refs=refs)
    selected.update(required)
    selected_bytes = sum(size_for(index) for index in selected)
    if budget is not None:
        for index in sorted(selected - required):
            if selected_bytes <= budget:
                break
            selected.remove(index)
            selected_bytes -= sizes[index]
    candidate = capacity_anchor_step > 1
    optional = selected - required
    if candidate and optional:
        boundary = ((min(optional) + anchor + capacity_anchor_step - 1)
                    // capacity_anchor_step) * capacity_anchor_step
        boundary = min(max(optional) + anchor, boundary)
        for index in sorted(selected - required):
            if index + anchor < boundary:
                selected.remove(index)
                selected_bytes -= sizes[index]
    omitted = set(range(len(units))) - selected
    callable_ids = set(callable_tool_ids)
    references = []
    seen_references = set()
    for index in sorted(omitted):
        for reference in units[index].reread:
            if reference.get("tool_id") not in callable_ids:
                continue
            key = _json(reference)
            if key not in seen_references:
                references.append(deepcopy(dict(reference)))
                seen_references.add(key)
    reasons = tuple("required_source" if index in required else "retained_suffix" if index in selected
                    else "capacity_or_anchor" if index >= suffix_start else "outside_capacity_suffix"
                    for index in range(len(units)))
    selected_units = tuple(units[index] for index in sorted(selected))
    fingerprint_payload = {"anchor": anchor, "input_watermark": input_watermark,
        "units": [{"id": unit.unit_id, "messages": list(unit.messages)} for unit in selected_units]}
    fingerprint = hashlib.sha256(json.dumps(fingerprint_payload, ensure_ascii=False,
        sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return HistoryWindow(selected_units, tuple(sorted(selected)), tuple(sorted(omitted)),
        selected_bytes, anchor, reasons, fingerprint, tuple(references), deepcopy(input_watermark), candidate)


__all__ = ["HistoryUnit", "HistoryWindow", "HistoryCapacityFault", "HistorySourceFault",
           "anchored_window_start", "select_history_window", "provider_history_coverage"]
