"""Pure F1 catalog validation and owner-port coordination."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from src.domain.generic_capabilities.catalog import (
    CapabilityCatalogSnapshotV2, CapabilityDeclaration, CapabilityViewV2,
    CatalogContractError, CompatibilityClass, GENERIC_KIND_SEMANTICS,
    GenericCapabilityKind, LEGACY_KIND_MAPPINGS, ManifestCompatibilityDecision,
    PluginFingerprint, PluginLifecycleRecord, PluginLifecycleState,
    PluginManifestV2, canonical_sha256,
)

from .ports import (CatalogPublicationPort, PluginFactoryPort,
                    PluginManagementCommandPort, PluginManagementRepositoryPort)


class CatalogContractService:
    """Domain-neutral catalog rules; no plugin type or media branch is present."""

    @staticmethod
    def semantics(kind: GenericCapabilityKind):
        if kind in GENERIC_KIND_SEMANTICS:
            return GENERIC_KIND_SEMANTICS[kind]
        for mapping in LEGACY_KIND_MAPPINGS:
            if mapping.legacy_kind is kind:
                return GENERIC_KIND_SEMANTICS[mapping.generic_kind]
        raise CatalogContractError("capability kind is unavailable")

    @staticmethod
    def validate_manifest(manifest: PluginManifestV2) -> PluginManifestV2:
        if type(manifest) is not PluginManifestV2:
            raise CatalogContractError("manifest type differs")
        for declaration in manifest.capabilities:
            CatalogContractService.semantics(declaration.kind)
        return manifest

    @staticmethod
    def compare_manifests(old: PluginManifestV2,
                          new: PluginManifestV2) -> ManifestCompatibilityDecision:
        if old.plugin_id != new.plugin_id:
            raise CatalogContractError("compatibility comparison crosses plugin identity")
        old_major = int(old.plugin_version.split(".", 1)[0])
        new_major = int(new.plugin_version.split(".", 1)[0])
        old_caps = {item.capability_id: item for item in old.capabilities}
        new_caps = {item.capability_id: item for item in new.capabilities}
        retained = all(identity in new_caps for identity in old_caps)
        schemas = retained and all(
            old_caps[key].input_schema.canonical_sha256 == new_caps[key].input_schema.canonical_sha256 and
            old_caps[key].output_schema.canonical_sha256 == new_caps[key].output_schema.canonical_sha256 and
            old_caps[key].parameter_schema.canonical_sha256 == new_caps[key].parameter_schema.canonical_sha256
            for key in old_caps)
        contracts = retained and all(old_caps[key].contract_hash == new_caps[key].contract_hash
                                     for key in old_caps)
        effects = retained and all(old_caps[key].effect_contract_hash == new_caps[key].effect_contract_hash
                                   for key in old_caps)
        security = retained and all(old_caps[key].security_contract_hash == new_caps[key].security_contract_hash
                                    for key in old_caps)
        authority = retained and all(old_caps[key].authority_contract_hash == new_caps[key].authority_contract_hash
                                     for key in old_caps)
        provenance = retained and all(old_caps[key].provenance_contract_hash == new_caps[key].provenance_contract_hash
                                      for key in old_caps)
        loss = retained and all(old_caps[key].loss_contract_hash == new_caps[key].loss_contract_hash
                                for key in old_caps)
        provider = (old.provider_id, old.provider_version) == (new.provider_id, new.provider_version)
        factory = (old.factory_id, old.factory_version) == (new.factory_id, new.factory_version)
        security = security and provider and factory
        all_compatible = all((retained, schemas, contracts, effects, security,
                              authority, provenance, loss))
        breaking = not all_compatible
        if breaking:
            classification = (CompatibilityClass.BREAKING_MAJOR_REQUIRED
                              if new_major > old_major else CompatibilityClass.INCOMPATIBLE)
        elif old.fingerprint.fingerprint == new.fingerprint.fingerprint:
            classification = CompatibilityClass.IDENTICAL
        elif all_compatible and new_major == old_major:
            classification = CompatibilityClass.ADDITIVE_MINOR
        else:
            classification = CompatibilityClass.INCOMPATIBLE
        reasons = tuple(label for label, ok in (
            ("capability_removed", retained), ("schema_changed", schemas),
            ("contract_changed", contracts), ("effect_changed", effects),
            ("security_changed", security), ("authority_changed", authority),
            ("provenance_changed", provenance), ("loss_changed", loss)) if not ok)
        return ManifestCompatibilityDecision(
            old.fingerprint.fingerprint, new.fingerprint.fingerprint, classification,
            contracts and retained, schemas, effects, security, authority,
            provenance, loss, reasons)

    @staticmethod
    def exact_factory(factory: PluginFactoryPort, *, owner_scope: str,
                      lifecycle: PluginLifecycleRecord,
                      manifest: PluginManifestV2) -> object:
        if lifecycle.state not in {PluginLifecycleState.ENABLED, PluginLifecycleState.READY}:
            raise CatalogContractError("plugin fingerprint is not enabled")
        if lifecycle.plugin_fingerprint != manifest.fingerprint.fingerprint:
            raise CatalogContractError("lifecycle and manifest fingerprint differ")
        return factory.resolve_exact(owner_scope=owner_scope,
                                     plugin_id=manifest.plugin_id,
                                     plugin_version=manifest.plugin_version,
                                     fingerprint=manifest.fingerprint)


class CatalogManagementService:
    """Typed API-facing coordination; every mutation remains delegated to its owner."""

    def __init__(self, *, commands: PluginManagementCommandPort,
                 repository: PluginManagementRepositoryPort,
                 publication: CatalogPublicationPort) -> None:
        self.commands = commands
        self.repository = repository
        self.publication = publication

    def list_plugins(self, owner_scope: str) -> tuple[Mapping[str, Any], ...]:
        return self.repository.list_plugins(owner_scope=owner_scope)

    def register(self, *, owner_scope: str, manifest: PluginManifestV2,
                 principal_ref: str, authority_ref: str, idempotency_key: str,
                 expected_catalog_revision: str,
                 correlation_id: str) -> PluginLifecycleRecord:
        CatalogContractService.validate_manifest(manifest)
        return self.commands.register(
            owner_scope=owner_scope, principal_ref=principal_ref,
            authority_ref=authority_ref, idempotency_key=idempotency_key,
            expected_catalog_revision=expected_catalog_revision,
            manifest=manifest, correlation_id=correlation_id)

    def transition(self, *, current: PluginLifecycleRecord,
                   target: PluginLifecycleState, expected_revision: int,
                   principal_ref: str, authority_ref: str, idempotency_key: str,
                   reason_code: str, occurred_at: datetime,
                   correlation_id: str) -> PluginLifecycleRecord:
        candidate = current.transition(target, expected_revision=expected_revision,
                                       reason_code=reason_code, occurred_at=occurred_at)
        stored = self.commands.transition(
            current=current, target=target, expected_revision=expected_revision,
            principal_ref=principal_ref, authority_ref=authority_ref,
            idempotency_key=idempotency_key, reason_code=reason_code,
            occurred_at=occurred_at, correlation_id=correlation_id)
        if stored != candidate:
            raise CatalogContractError("lifecycle owner substituted transition")
        return stored

    def plugin(self, *, owner_scope: str, plugin_id: str,
               plugin_version: str) -> Mapping[str, Any] | None:
        return self.repository.read_plugin(owner_scope=owner_scope,
                                           plugin_id=plugin_id,
                                           plugin_version=plugin_version)

    def snapshot(self, *, owner_scope: str,
                 snapshot_id: str) -> CapabilityCatalogSnapshotV2 | None:
        return self.repository.read_snapshot(owner_scope=owner_scope,
                                             snapshot_id=snapshot_id)

    def diff(self, *, owner_scope: str, snapshot_id: str,
             other_snapshot_id: str) -> ManifestCompatibilityDecision:
        return self.publication.diff(owner_scope=owner_scope, snapshot_id=snapshot_id,
                                     other_snapshot_id=other_snapshot_id)

    def operation(self, *, owner_scope: str,
                  operation_id: str) -> Mapping[str, Any] | None:
        return self.repository.read_operation(owner_scope=owner_scope,
                                              operation_id=operation_id)
