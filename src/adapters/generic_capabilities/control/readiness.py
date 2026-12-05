"""Fail-closed identity and method readiness for F4 existing-owner ports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from src.domain.generic_capabilities.control.model import canonical_hash


@dataclass(frozen=True, slots=True)
class OwnerPortBinding:
    slot: str
    port_id: str
    owner_component_id: str
    contract_version: str
    schema_hash: str
    implementation_id: str
    production: bool
    ready: bool
    instance: Any


@dataclass(frozen=True, slots=True)
class ControlOwnerPorts:
    budget: OwnerPortBinding
    cancellation: OwnerPortBinding
    mailbox: OwnerPortBinding
    model: OwnerPortBinding
    capability: OwnerPortBinding
    helper: OwnerPortBinding
    process: OwnerPortBinding
    provider: OwnerPortBinding
    completion: OwnerPortBinding
    evidence_outputs: OwnerPortBinding
    effect_inventory: OwnerPortBinding
    authority: OwnerPortBinding


EXPECTED_OWNER_PORTS: Mapping[str, tuple[str, str, tuple[str, ...]]] = {
    "budget": ("RUNTIME-V5-PORT-RESOURCE-BUDGET", "CMP-08", (
        "current_binding", "reserve", "consume", "reserve_nested",
        "release_nested", "consume_nested_and_rollup", "task_resources_closed")),
    "cancellation": ("GENCAP-CANCEL-001", "CMP-02", (
        "current_watermark", "active_targets", "claim_request", "transition",
        "append_acknowledgement", "bind_reconciliation", "has_open_scope")),
    "mailbox": ("RUNTIME-V5-PORT-MAILBOX", "CMP-02", ("cancel",)),
    "model": ("RUNTIME-V5-PORT-MODEL-TURN", "CMP-05", ("cancel",)),
    "capability": ("API-307", "CMP-04", ("cancel", "read_cancel_context")),
    "helper": ("RUNTIME-V5-PORT-HELPER", "CMP-03", ("cancel",)),
    "process": ("GENCAP-PROCESS-001", "CMP-06", ("cancel",)),
    "provider": ("GENCAP-PROVIDER-001", "CMP-05", ("cancel",)),
    "completion": ("RUNTIME-V5-PORT-EVALUATOR", "CMP-02", (
        "validate_completion_proof",)),
    "evidence_outputs": ("RUNTIME-V5-PORT-COMPLETION-EVIDENCE", "CMP-11", (
        "current_evidence_refs", "current_validated_output_refs")),
    "effect_inventory": ("RUNTIME-V5-PORT-EFFECT-INVENTORY", "CMP-04", (
        "current_effect_outcomes",)),
    "authority": ("RUNTIME-V5-PORT-AUTHORITY", "CMP-10", (
        "authorize_cancel",)),
}


@dataclass(frozen=True, slots=True)
class OwnerPortReadiness:
    ready: bool
    states: tuple[Mapping[str, Any], ...]
    rejected_slots: tuple[str, ...]
    fingerprint: str


class ControlOwnerReadinessGate:
    def evaluate(self, ports: ControlOwnerPorts) -> OwnerPortReadiness:
        states: list[Mapping[str, Any]] = []
        rejected: list[str] = []
        for slot, (port_id, owner, methods) in EXPECTED_OWNER_PORTS.items():
            binding = getattr(ports, slot)
            missing = tuple(name for name in methods
                            if not callable(getattr(binding.instance, name, None)))
            mismatches = tuple(name for name, actual, expected in (
                ("slot", binding.slot, slot),
                ("port_id", binding.port_id, port_id),
                ("owner_component_id", binding.owner_component_id, owner),
                ("contract_version", binding.contract_version, "5.1.0"),
            ) if actual != expected)
            identity = (f"{type(binding.instance).__module__}."
                        f"{type(binding.instance).__qualname__}").lower()
            accepted = (
                binding.production and binding.ready and binding.instance is not None and
                len(binding.schema_hash) == 64 and
                all(character in "0123456789abcdefABCDEF" for character in binding.schema_hash) and
                not missing and not mismatches and
                all(token not in identity for token in ("fake", "stub", "inert", "placeholder"))
            )
            states.append({
                "slot": slot, "port_id": binding.port_id,
                "owner_component_id": binding.owner_component_id,
                "contract_version": binding.contract_version,
                "schema_hash": binding.schema_hash,
                "implementation_id": binding.implementation_id,
                "accepted": accepted, "missing_methods": missing,
                "identity_mismatches": mismatches,
            })
            if not accepted:
                rejected.append(slot)
        return OwnerPortReadiness(
            not rejected, tuple(states), tuple(rejected), canonical_hash(states))
