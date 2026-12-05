"""Fail-closed F1 owner-port binding and DDL-interface declarations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from src.domain.generic_capabilities.catalog import CatalogContractError, SPEC_VERSION


F1_DDL_OBJECT_OWNERS: Mapping[str, str] = {
    "generic_capability_plugins": "CMP-11",
    "generic_plugin_lifecycle_events": "CMP-11",
    "generic_capability_snapshots": "CMP-11",
    "generic_capability_snapshot_members": "CMP-11",
    "generic_plugin_configurations": "CMP-11",
    "generic_capability_management_operations": "CMP-06",
    "generic_capability_management_events": "CMP-02",
    "generic_capability_management_idempotency": "CMP-11",
}

F1_STATE_MACHINE_OWNERS: Mapping[str, str] = {
    "generic_plugin_lifecycle": "CMP-06",
    "generic_capability_management_operation": "CMP-06",
}

_PORT_METHODS: Mapping[str, tuple[str, ...]] = {
    "PLUGIN-MANAGEMENT": ("register", "transition", "configure", "cancel_operation"),
    "PLUGIN-REPOSITORY": ("list_plugins", "read_plugin", "read_snapshot",
                          "read_operation", "append_partition_manifest"),
    "CATALOG-PUBLICATION": ("publish", "diff", "project_view"),
}

_PORT_OWNERS = {
    "PLUGIN-MANAGEMENT": "CMP-06",
    "PLUGIN-REPOSITORY": "CMP-11",
    "CATALOG-PUBLICATION": "CMP-11",
}


@dataclass(frozen=True, slots=True)
class CatalogOwnerBinding:
    port_id: str
    owner_component_id: str
    version: str
    schema_hash: str
    implementation_id: str
    ready: bool
    instance: Any

    def __post_init__(self) -> None:
        if self.port_id not in _PORT_METHODS:
            raise CatalogContractError("F1 owner port id differs")
        if self.owner_component_id != _PORT_OWNERS[self.port_id] or self.version != SPEC_VERSION:
            raise CatalogContractError("F1 owner identity or version differs")
        if type(self.schema_hash) is not str or len(self.schema_hash.removeprefix("sha256:")) != 64:
            raise CatalogContractError("F1 owner port schema hash differs")
        if type(self.ready) is not bool or self.instance is None:
            raise CatalogContractError("F1 owner binding metadata differs")


@dataclass(frozen=True, slots=True)
class CatalogOwnerBindings:
    management: CatalogOwnerBinding
    repository: CatalogOwnerBinding
    publication: CatalogOwnerBinding


@dataclass(frozen=True, slots=True)
class CatalogReadiness:
    ready: bool
    states: tuple[Mapping[str, Any], ...]
    rejected: tuple[str, ...]


class CatalogReadinessGate:
    def evaluate(self, bindings: CatalogOwnerBindings) -> CatalogReadiness:
        expected = {
            "management": "PLUGIN-MANAGEMENT",
            "repository": "PLUGIN-REPOSITORY",
            "publication": "CATALOG-PUBLICATION",
        }
        states: list[Mapping[str, Any]] = []
        rejected: list[str] = []
        for field, port_id in expected.items():
            binding = getattr(bindings, field)
            missing = tuple(name for name in _PORT_METHODS[port_id]
                            if not callable(getattr(binding.instance, name, None)))
            valid = binding.port_id == port_id and binding.ready and not missing
            states.append({
                "field": field, "port_id": binding.port_id,
                "owner_component_id": binding.owner_component_id,
                "version": binding.version, "schema_hash": binding.schema_hash,
                "implementation_id": binding.implementation_id,
                "missing_methods": missing, "ready": valid,
            })
            if not valid:
                rejected.append(field)
        return CatalogReadiness(not rejected, tuple(states), tuple(rejected))

    def require_ready(self, bindings: CatalogOwnerBindings) -> CatalogReadiness:
        result = self.evaluate(bindings)
        if not result.ready:
            raise CatalogContractError("F1 owner bindings are not ready: " + ",".join(result.rejected))
        return result

