"""Closed typed API assignments for F1-owned API-295..300 and 309..313."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from src.domain.generic_capabilities.catalog import (
    CatalogContractError, PluginLifecycleRecord, PluginLifecycleState,
    PluginManifestV2,
)

from .service import CatalogManagementService


F1_API_IDS = (
    "API-295", "API-296", "API-297", "API-298", "API-299", "API-300",
    "API-309", "API-310", "API-311", "API-312", "API-313",
)


def _required(value: Mapping[str, Any], names: tuple[str, ...]) -> None:
    if set(value) != set(names):
        raise CatalogContractError("API body fields differ from closed contract")


class CatalogApiHandlers:
    def __init__(self, service: CatalogManagementService) -> None:
        self.service = service

    def api_295_list_plugins(self, *, owner_scope: str):
        return self.service.list_plugins(owner_scope)

    def api_296_register_plugin(self, *, owner_scope: str, manifest: PluginManifestV2,
                                body: Mapping[str, Any], principal_ref: str,
                                authority_ref: str, idempotency_key: str,
                                correlation_id: str):
        _required(body, ("manifest_ref", "manifest_hash", "expected_catalog_revision"))
        if body["manifest_hash"] != manifest.manifest_hash:
            raise CatalogContractError("API-296 manifest hash differs")
        return self.service.register(
            owner_scope=owner_scope, manifest=manifest, principal_ref=principal_ref,
            authority_ref=authority_ref, idempotency_key=idempotency_key,
            expected_catalog_revision=body["expected_catalog_revision"],
            correlation_id=correlation_id)

    def api_297_read_plugin(self, *, owner_scope: str, plugin_id: str,
                            plugin_version: str):
        return self.service.plugin(owner_scope=owner_scope, plugin_id=plugin_id,
                                   plugin_version=plugin_version)

    def api_298_transition_plugin(self, *, current: PluginLifecycleRecord,
                                  body: Mapping[str, Any], principal_ref: str,
                                  authority_ref: str, idempotency_key: str,
                                  occurred_at: datetime, correlation_id: str):
        _required(body, ("expected_revision", "target_state", "reason_code"))
        return self.service.transition(
            current=current, target=PluginLifecycleState(body["target_state"]),
            expected_revision=body["expected_revision"], principal_ref=principal_ref,
            authority_ref=authority_ref, idempotency_key=idempotency_key,
            reason_code=body["reason_code"], occurred_at=occurred_at,
            correlation_id=correlation_id)

    def api_299_read_snapshot(self, *, owner_scope: str, snapshot_id: str):
        return self.service.snapshot(owner_scope=owner_scope, snapshot_id=snapshot_id)

    def api_300_project_view(self, *, owner_scope: str, task_id: str,
                             body: Mapping[str, Any], idempotency_key: str):
        _required(body, ("task_revision", "goal_revision", "snapshot_hash",
                         "capability_ceiling_ref", "budget_snapshot_ref"))
        return self.service.publication.project_view(
            owner_scope=owner_scope, task_id=task_id,
            task_revision=body["task_revision"], goal_revision=body["goal_revision"],
            snapshot_hash=body["snapshot_hash"],
            capability_ceiling_ref=body["capability_ceiling_ref"],
            budget_snapshot_ref=body["budget_snapshot_ref"],
            idempotency_key=idempotency_key)

    def api_309_diff_snapshots(self, *, owner_scope: str, snapshot_id: str,
                               other_snapshot_id: str):
        return self.service.diff(owner_scope=owner_scope, snapshot_id=snapshot_id,
                                 other_snapshot_id=other_snapshot_id)

    def api_310_configure_plugin(self, *, owner_scope: str, plugin_id: str,
                                 plugin_version: str, body: Mapping[str, Any],
                                 idempotency_key: str):
        names = ("operation", "expected_lifecycle_revision", "configuration_schema_hash",
                 "configuration_ref", "configuration_hash", "secret_reference_set_hash",
                 "authority_ref", "principal_ref", "correlation_id")
        _required(body, names)
        return self.service.commands.configure(
            owner_scope=owner_scope, plugin_id=plugin_id, plugin_version=plugin_version,
            idempotency_key=idempotency_key, **body)

    def api_311_publish_snapshot(self, *, owner_scope: str, body: Mapping[str, Any],
                                 idempotency_key: str):
        names = ("expected_catalog_revision", "member_set_hash", "authority_ref",
                 "principal_ref", "drain_decision_ref", "correlation_id")
        _required(body, names)
        return self.service.publication.publish(owner_scope=owner_scope,
                                                idempotency_key=idempotency_key, **body)

    def api_312_read_operation(self, *, owner_scope: str, operation_id: str):
        return self.service.operation(owner_scope=owner_scope, operation_id=operation_id)

    def api_313_cancel_operation(self, *, owner_scope: str, operation_id: str,
                                 body: Mapping[str, Any], idempotency_key: str):
        names = ("expected_operation_revision", "authority_ref", "principal_ref",
                 "reason_code", "correlation_id")
        _required(body, names)
        return self.service.commands.cancel_operation(
            owner_scope=owner_scope, operation_id=operation_id,
            idempotency_key=idempotency_key, **body)


def handler_export_map() -> Mapping[str, str]:
    values = {
        "API-295": "CatalogApiHandlers.api_295_list_plugins",
        "API-296": "CatalogApiHandlers.api_296_register_plugin",
        "API-297": "CatalogApiHandlers.api_297_read_plugin",
        "API-298": "CatalogApiHandlers.api_298_transition_plugin",
        "API-299": "CatalogApiHandlers.api_299_read_snapshot",
        "API-300": "CatalogApiHandlers.api_300_project_view",
        "API-309": "CatalogApiHandlers.api_309_diff_snapshots",
        "API-310": "CatalogApiHandlers.api_310_configure_plugin",
        "API-311": "CatalogApiHandlers.api_311_publish_snapshot",
        "API-312": "CatalogApiHandlers.api_312_read_operation",
        "API-313": "CatalogApiHandlers.api_313_cancel_operation",
    }
    if tuple(values) != F1_API_IDS:
        raise RuntimeError("F1 API assignment differs")
    for symbol in values.values():
        owner, method = symbol.split(".", 1)
        if owner != CatalogApiHandlers.__name__ or not callable(getattr(CatalogApiHandlers, method, None)):
            raise RuntimeError("F1 API symbol is unresolvable")
    return values

