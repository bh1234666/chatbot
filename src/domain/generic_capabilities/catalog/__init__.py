"""Public v5.1 F1 catalog domain surface."""

from .model import (
    CapabilityCatalogSnapshotV2, CapabilityDeclaration, CapabilityKindSemantics,
    CapabilitySchema, CapabilityViewV2, CatalogContractError, CatalogSnapshotMember,
    CompatibilityClass, EffectClass, F1F4PartitionManifest, F5CompositionInputContract,
    GENERIC_KIND_SEMANTICS, GenericCapabilityKind, LEGACY_KIND_MAPPINGS,
    LegacyCapabilityKindMapping, ManagementOperationState,
    ManifestCompatibilityDecision, PluginFingerprint, PluginLifecycleRecord,
    PluginLifecycleState, PluginManifestV2, SCHEMA_DIALECT, SPEC_VERSION,
    SPEC_ZIP_SHA256, canonical_sha256,
)

__all__ = [
    "GenericCapabilityKind", "CapabilityKindSemantics",
    "LegacyCapabilityKindMapping", "CapabilitySchema", "PluginManifestV2",
    "PluginFingerprint", "PluginLifecycleRecord", "CapabilityCatalogSnapshotV2",
    "CapabilityViewV2", "ManifestCompatibilityDecision",
    "F1F4PartitionManifest", "F5CompositionInputContract",
]
