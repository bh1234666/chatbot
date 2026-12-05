"""Typed owner ports for the v5.1 F1 catalog partition."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Protocol

from src.domain.generic_capabilities.catalog import (
    CapabilityCatalogSnapshotV2, CapabilityViewV2, F1F4PartitionManifest,
    ManifestCompatibilityDecision, PluginFingerprint, PluginLifecycleRecord,
    PluginLifecycleState, PluginManifestV2,
)


class PluginFactoryPort(Protocol):
    """Resolve only one exact enabled fingerprint; construction grants no authority."""

    def resolve_exact(self, *, owner_scope: str, plugin_id: str,
                      plugin_version: str, fingerprint: PluginFingerprint) -> object: ...


class PluginManagementCommandPort(Protocol):
    """CMP-06 lifecycle orchestration boundary."""

    def register(self, *, owner_scope: str, principal_ref: str, authority_ref: str,
                 idempotency_key: str, expected_catalog_revision: str,
                 manifest: PluginManifestV2, correlation_id: str) -> PluginLifecycleRecord: ...

    def transition(self, *, current: PluginLifecycleRecord,
                   target: PluginLifecycleState, expected_revision: int,
                   principal_ref: str, authority_ref: str, idempotency_key: str,
                   reason_code: str, occurred_at: datetime,
                   correlation_id: str) -> PluginLifecycleRecord: ...

    def configure(self, *, owner_scope: str, plugin_id: str, plugin_version: str,
                  operation: str, expected_lifecycle_revision: int,
                  configuration_schema_hash: str, configuration_ref: str,
                  configuration_hash: str, secret_reference_set_hash: str,
                  principal_ref: str, authority_ref: str, idempotency_key: str,
                  correlation_id: str) -> Mapping[str, Any]: ...

    def cancel_operation(self, *, owner_scope: str, operation_id: str,
                         expected_operation_revision: int, principal_ref: str,
                         authority_ref: str, idempotency_key: str,
                         reason_code: str, correlation_id: str) -> Mapping[str, Any]: ...


class PluginManagementRepositoryPort(Protocol):
    """CMP-11/CMP-02 composed durable aggregate and projection boundary."""

    def list_plugins(self, *, owner_scope: str) -> tuple[Mapping[str, Any], ...]: ...
    def read_plugin(self, *, owner_scope: str, plugin_id: str,
                    plugin_version: str) -> Mapping[str, Any] | None: ...
    def read_snapshot(self, *, owner_scope: str,
                      snapshot_id: str) -> CapabilityCatalogSnapshotV2 | None: ...
    def read_operation(self, *, owner_scope: str,
                       operation_id: str) -> Mapping[str, Any] | None: ...
    def append_partition_manifest(self, manifest: F1F4PartitionManifest) -> str: ...


class CatalogPublicationPort(Protocol):
    """CMP-11 snapshot publication through CMP-06 orchestration and CMP-04 drain."""

    def publish(self, *, owner_scope: str, expected_catalog_revision: str,
                member_set_hash: str, principal_ref: str, authority_ref: str,
                drain_decision_ref: str, idempotency_key: str,
                correlation_id: str) -> CapabilityCatalogSnapshotV2: ...

    def diff(self, *, owner_scope: str, snapshot_id: str,
             other_snapshot_id: str) -> ManifestCompatibilityDecision: ...

    def project_view(self, *, owner_scope: str, task_id: str, task_revision: int,
                     goal_revision: int, snapshot_hash: str,
                     capability_ceiling_ref: str, budget_snapshot_ref: str,
                     idempotency_key: str) -> CapabilityViewV2: ...


class CatalogReadinessPort(Protocol):
    def binding_state(self) -> Mapping[str, Any]: ...

