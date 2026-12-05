"""Fail-closed readiness for the six existing-owner ports consumed by F3."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from src.domain.generic_capabilities.execution import canonical_hash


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
class ExecutionOwnerPorts:
    process: OwnerPortBinding
    helper: OwnerPortBinding
    helper_budget: OwnerPortBinding
    configuration: OwnerPortBinding
    provider: OwnerPortBinding
    secret: OwnerPortBinding


OWNER_PORT_SCHEMA_SHA256 = "0AD0CB97D10DD7DCF04EC4BA87FFDC9CE7A7D96AB5D5EB64365C1394AA9307B2"


EXPECTED_OWNER_PORTS: Mapping[str, tuple[str, str, str, tuple[str, ...]]] = {
    "process": ("GENCAP-PROCESS-001", "CMP-06", OWNER_PORT_SCHEMA_SHA256, (
        "create", "read", "transition", "append_observation",
        "cancel_owned_tree", "cleanup_owned_tree", "resume_from_checkpoint")),
    "helper": ("RUNTIME-V5-PORT-HELPER", "CMP-03", OWNER_PORT_SCHEMA_SHA256, (
        "bind_ceiling", "read_binding", "admit_handoff")),
    "helper_budget": ("RUNTIME-V5-PORT-RESOURCE-BUDGET", "CMP-08", OWNER_PORT_SCHEMA_SHA256, (
        "allows_child",)),
    "configuration": ("GENCAP-PROVIDER-001", "CMP-11", OWNER_PORT_SCHEMA_SHA256, ("read",)),
    "provider": ("GENCAP-PROVIDER-001", "CMP-05", OWNER_PORT_SCHEMA_SHA256, (
        "read_binding", "readiness")),
    "secret": ("GENCAP-SECRET-001", "CMP-10", OWNER_PORT_SCHEMA_SHA256, ("authorize",)),
}


@dataclass(frozen=True, slots=True)
class OwnerPortReadiness:
    ready: bool
    states: tuple[Mapping[str, Any], ...]
    rejected_slots: tuple[str, ...]
    fingerprint: str


class ExecutionOwnerReadinessGate:
    def evaluate(self, ports: ExecutionOwnerPorts) -> OwnerPortReadiness:
        states: list[Mapping[str, Any]] = []
        rejected: list[str] = []
        for slot, expected in EXPECTED_OWNER_PORTS.items():
            binding = getattr(ports, slot)
            expected_port, expected_owner, expected_schema, methods = expected
            missing = tuple(name for name in methods
                            if not callable(getattr(binding.instance, name, None)))
            mismatches = tuple(name for name, actual, wanted in (
                ("slot", binding.slot, slot),
                ("port_id", binding.port_id, expected_port),
                ("owner_component_id", binding.owner_component_id, expected_owner),
                ("contract_version", binding.contract_version, "5.1.0"),
                ("schema_hash", binding.schema_hash.upper(), expected_schema),
            ) if actual != wanted)
            identity = (f"{type(binding.instance).__module__}."
                        f"{type(binding.instance).__qualname__}").lower()
            accepted = (binding.production and binding.ready and
                        binding.instance is not None and not missing and
                        not mismatches and all(token not in identity for token in
                                               ("fake", "stub", "inert", "example")))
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
            ready=not rejected, states=tuple(states),
            rejected_slots=tuple(rejected), fingerprint=canonical_hash(states))
