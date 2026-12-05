"""Closed v5.1 generic capability catalog contracts.

This module defines values only.  It owns no persistence, plugin loading,
authority, process, effect, artifact, budget, task, or completion state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import hashlib
import json
import re
from typing import Any, Mapping


SPEC_VERSION = "5.1.0"
SPEC_ZIP_SHA256 = "8C9003E505E939F06C85892C025002A79F9E7671B143C5E102DD8ABCBD5D4E86"
SCHEMA_DIALECT = "cleanroom.closed-json-schema/1.1"

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
_SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$")
_SHA = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")


class CatalogContractError(ValueError):
    """Fail-closed catalog contract rejection."""


def canonical_sha256(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest().upper()


def _id(value: object, field: str) -> str:
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise CatalogContractError(f"{field} must be a bounded identifier")
    return value


def _version(value: object, field: str) -> str:
    if type(value) is not str or _SEMVER.fullmatch(value) is None:
        raise CatalogContractError(f"{field} must be an exact semantic version")
    prerelease = value.split('+', 1)[0].partition('-')[2]
    if prerelease and any(item.isdigit() and len(item) > 1 and item.startswith('0')
                          for item in prerelease.split('.')):
        raise CatalogContractError(f"{field} has a numeric prerelease identifier with leading zeros")
    return value


def _sha(value: object, field: str) -> str:
    if type(value) is not str or _SHA.fullmatch(value) is None:
        raise CatalogContractError(f"{field} must be SHA-256")
    return value.removeprefix("sha256:").upper()


def _aware(value: object, field: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise CatalogContractError(f"{field} must be timezone-aware")
    return value


def _closed_mapping(value: object, field: str, *, max_keys: int = 128) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not 0 <= len(value) <= max_keys:
        raise CatalogContractError(f"{field} must be a bounded mapping")
    if any(type(key) is not str or not key for key in value):
        raise CatalogContractError(f"{field} keys must be non-empty strings")
    canonical_sha256(value)
    return value


class GenericCapabilityKind(str, Enum):
    QUERY = "QUERY"
    ACTION = "ACTION"
    GENERATOR = "GENERATOR"
    EXECUTOR = "EXECUTOR"
    INSPECTOR = "INSPECTOR"
    TRANSFORMER = "TRANSFORMER"
    VERIFIER = "VERIFIER"


class EffectClass(str, Enum):
    NONE = "NONE"
    LOCAL_DERIVATION = "LOCAL_DERIVATION"
    EXTERNAL_READ = "EXTERNAL_READ"
    EXTERNAL_WRITE = "EXTERNAL_WRITE"
    PROCESS = "PROCESS"


class PluginLifecycleState(str, Enum):
    DISCOVERED = "DISCOVERED"
    VALIDATED = "VALIDATED"
    ENABLED = "ENABLED"
    READY = "READY"
    DEGRADED = "DEGRADED"
    DISABLED = "DISABLED"
    UNAVAILABLE = "UNAVAILABLE"
    RETIRED = "RETIRED"


class ManagementOperationState(str, Enum):
    PROPOSED = "PROPOSED"
    AUTHORITY_PENDING = "AUTHORITY_PENDING"
    VALIDATING = "VALIDATING"
    DRAIN_PENDING = "DRAIN_PENDING"
    COMMITTING = "COMMITTING"
    PUBLISHED = "PUBLISHED"
    ROLLED_BACK = "ROLLED_BACK"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class CompatibilityClass(str, Enum):
    IDENTICAL = "IDENTICAL"
    ADDITIVE_MINOR = "ADDITIVE_MINOR"
    BREAKING_MAJOR_REQUIRED = "BREAKING_MAJOR_REQUIRED"
    INCOMPATIBLE = "INCOMPATIBLE"


@dataclass(frozen=True, slots=True)
class CapabilityKindSemantics:
    kind: GenericCapabilityKind
    effect_ceiling: tuple[EffectClass, ...]
    result_contract: str
    process_contract: str

    def __post_init__(self) -> None:
        if type(self.kind) is not GenericCapabilityKind or not self.effect_ceiling:
            raise CatalogContractError("capability kind semantics are closed")
        if len(set(self.effect_ceiling)) != len(self.effect_ceiling):
            raise CatalogContractError("effect ceiling contains duplicates")
        _id(self.result_contract, "result_contract")
        _id(self.process_contract, "process_contract")


@dataclass(frozen=True, slots=True)
class LegacyCapabilityKindMapping:
    legacy_kind: GenericCapabilityKind
    generic_kind: GenericCapabilityKind
    compatibility_rule: str

    def __post_init__(self) -> None:
        expected = {
            GenericCapabilityKind.INSPECTOR: GenericCapabilityKind.QUERY,
            GenericCapabilityKind.TRANSFORMER: GenericCapabilityKind.GENERATOR,
            GenericCapabilityKind.VERIFIER: GenericCapabilityKind.QUERY,
        }
        if expected.get(self.legacy_kind) is not self.generic_kind:
            raise CatalogContractError("legacy capability mapping differs")
        if type(self.compatibility_rule) is not str or not self.compatibility_rule:
            raise CatalogContractError("compatibility rule is required")


@dataclass(frozen=True, slots=True)
class CapabilitySchema:
    schema_id: str
    semantic_version: str
    canonical_sha256: str
    dialect: str
    document: Mapping[str, Any]

    def __post_init__(self) -> None:
        _id(self.schema_id, "schema_id")
        _version(self.semantic_version, "schema semantic_version")
        object.__setattr__(self, "canonical_sha256", _sha(self.canonical_sha256, "schema hash"))
        if self.dialect != SCHEMA_DIALECT:
            raise CatalogContractError("schema dialect differs")
        doc = _closed_mapping(self.document, "schema document", max_keys=64)
        if doc.get("type") != "object" or doc.get("additionalProperties") is not False:
            raise CatalogContractError("capability schema root must be a closed object")
        if canonical_sha256(doc) != self.canonical_sha256:
            raise CatalogContractError("schema canonical hash differs")

    @classmethod
    def create(cls, schema_id: str, version: str,
               document: Mapping[str, Any]) -> "CapabilitySchema":
        return cls(schema_id, version, canonical_sha256(document), SCHEMA_DIALECT, document)


@dataclass(frozen=True, slots=True)
class PluginFingerprint:
    manifest_hash: str
    package_hash: str
    factory_identity: str
    factory_version: str
    provider_identity: str
    provider_version: str
    schema_hashes: tuple[str, ...]
    configuration_fingerprint: str
    capability_identities: tuple[str, ...]
    fingerprint: str

    def __post_init__(self) -> None:
        for field in ("manifest_hash", "package_hash", "configuration_fingerprint"):
            object.__setattr__(self, field, _sha(getattr(self, field), field))
        for field in ("factory_identity", "provider_identity"):
            _id(getattr(self, field), field)
        _version(self.factory_version, "factory_version")
        _version(self.provider_version, "provider_version")
        if not self.schema_hashes or len(set(self.schema_hashes)) != len(self.schema_hashes):
            raise CatalogContractError("schema hashes must be non-empty and unique")
        normalized = tuple(_sha(item, "schema_hash") for item in self.schema_hashes)
        object.__setattr__(self, "schema_hashes", normalized)
        if not self.capability_identities or len(set(self.capability_identities)) != len(self.capability_identities):
            raise CatalogContractError("capability identities must be non-empty and unique")
        for item in self.capability_identities:
            _id(item, "capability identity")
        expected = canonical_sha256(self.material())
        object.__setattr__(self, "fingerprint", _sha(self.fingerprint, "plugin fingerprint"))
        if self.fingerprint != expected:
            raise CatalogContractError("plugin fingerprint material differs")

    def material(self) -> Mapping[str, Any]:
        return {
            "manifest_hash": self.manifest_hash,
            "package_hash": self.package_hash,
            "factory": [self.factory_identity, self.factory_version],
            "provider": [self.provider_identity, self.provider_version],
            "schema_hashes": self.schema_hashes,
            "configuration_fingerprint": self.configuration_fingerprint,
            "capability_identities": self.capability_identities,
        }

    @classmethod
    def create(cls, *, manifest_hash: str, package_hash: str,
               factory_identity: str, factory_version: str,
               provider_identity: str, provider_version: str,
               schema_hashes: tuple[str, ...], configuration_fingerprint: str,
               capability_identities: tuple[str, ...]) -> "PluginFingerprint":
        material = {
            "manifest_hash": _sha(manifest_hash, "manifest_hash"),
            "package_hash": _sha(package_hash, "package_hash"),
            "factory": [factory_identity, factory_version],
            "provider": [provider_identity, provider_version],
            "schema_hashes": tuple(_sha(item, "schema_hash") for item in schema_hashes),
            "configuration_fingerprint": _sha(configuration_fingerprint, "configuration_fingerprint"),
            "capability_identities": capability_identities,
        }
        return cls(manifest_hash, package_hash, factory_identity, factory_version,
                   provider_identity, provider_version, schema_hashes,
                   configuration_fingerprint, capability_identities,
                   canonical_sha256(material))


@dataclass(frozen=True, slots=True)
class CapabilityDeclaration:
    capability_id: str
    capability_version: str
    kind: GenericCapabilityKind
    input_schema: CapabilitySchema
    output_schema: CapabilitySchema
    parameter_schema: CapabilitySchema
    permission_requirements: tuple[str, ...]
    contract_hash: str
    effect_contract_hash: str
    security_contract_hash: str
    authority_contract_hash: str
    provenance_contract_hash: str
    loss_contract_hash: str

    def __post_init__(self) -> None:
        _id(self.capability_id, "capability_id")
        _version(self.capability_version, "capability_version")
        if type(self.kind) is not GenericCapabilityKind:
            raise CatalogContractError("capability kind is closed")
        if len(set(self.permission_requirements)) != len(self.permission_requirements):
            raise CatalogContractError("permission requirements contain duplicates")
        for item in self.permission_requirements:
            _id(item, "permission requirement")
        for field in ("contract_hash", "effect_contract_hash", "security_contract_hash",
                      "authority_contract_hash", "provenance_contract_hash",
                      "loss_contract_hash"):
            object.__setattr__(self, field, _sha(getattr(self, field), field))

    @property
    def identity(self) -> str:
        return f"{self.capability_id}:{self.capability_version}"


@dataclass(frozen=True, slots=True)
class PluginManifestV2:
    plugin_id: str
    plugin_version: str
    provider_id: str
    provider_version: str
    factory_id: str
    factory_version: str
    package_hash: str
    manifest_hash: str
    configuration_schema_hash: str
    configuration_fingerprint: str
    capabilities: tuple[CapabilityDeclaration, ...]
    readiness_contract: str
    fingerprint: PluginFingerprint

    def __post_init__(self) -> None:
        for field in ("plugin_id", "provider_id", "factory_id", "readiness_contract"):
            _id(getattr(self, field), field)
        for field in ("plugin_version", "provider_version", "factory_version"):
            _version(getattr(self, field), field)
        for field in ("package_hash", "manifest_hash", "configuration_schema_hash",
                      "configuration_fingerprint"):
            object.__setattr__(self, field, _sha(getattr(self, field), field))
        if not self.capabilities or len({item.identity for item in self.capabilities}) != len(self.capabilities):
            raise CatalogContractError("manifest capability identities must be non-empty and unique")
        expected_schemas = tuple(sorted({h for item in self.capabilities for h in (
            item.input_schema.canonical_sha256, item.output_schema.canonical_sha256,
            item.parameter_schema.canonical_sha256)}))
        if (self.fingerprint.manifest_hash != self.manifest_hash or
                self.fingerprint.package_hash != self.package_hash or
                self.fingerprint.factory_identity != self.factory_id or
                self.fingerprint.factory_version != self.factory_version or
                self.fingerprint.provider_identity != self.provider_id or
                self.fingerprint.provider_version != self.provider_version or
                self.fingerprint.configuration_fingerprint != self.configuration_fingerprint or
                self.fingerprint.schema_hashes != expected_schemas or
                self.fingerprint.capability_identities != tuple(sorted(item.identity for item in self.capabilities))):
            raise CatalogContractError("manifest and plugin fingerprint differ")


_PLUGIN_TRANSITIONS = {
    PluginLifecycleState.DISCOVERED: {PluginLifecycleState.VALIDATED},
    PluginLifecycleState.VALIDATED: {PluginLifecycleState.ENABLED, PluginLifecycleState.DISABLED, PluginLifecycleState.RETIRED},
    PluginLifecycleState.ENABLED: {PluginLifecycleState.READY, PluginLifecycleState.DEGRADED, PluginLifecycleState.UNAVAILABLE, PluginLifecycleState.DISABLED, PluginLifecycleState.RETIRED},
    PluginLifecycleState.READY: {PluginLifecycleState.DEGRADED, PluginLifecycleState.UNAVAILABLE, PluginLifecycleState.DISABLED, PluginLifecycleState.RETIRED},
    PluginLifecycleState.DEGRADED: {PluginLifecycleState.READY, PluginLifecycleState.UNAVAILABLE, PluginLifecycleState.DISABLED, PluginLifecycleState.RETIRED},
    PluginLifecycleState.UNAVAILABLE: {PluginLifecycleState.VALIDATED, PluginLifecycleState.DISABLED, PluginLifecycleState.RETIRED},
    PluginLifecycleState.DISABLED: {PluginLifecycleState.VALIDATED, PluginLifecycleState.RETIRED},
    PluginLifecycleState.RETIRED: set(),
}


@dataclass(frozen=True, slots=True)
class PluginLifecycleRecord:
    owner_scope: str
    plugin_id: str
    plugin_version: str
    revision: int
    state: PluginLifecycleState
    activation_epoch: int
    plugin_fingerprint: str
    reason_code: str
    occurred_at: datetime

    def __post_init__(self) -> None:
        _id(self.owner_scope, "owner_scope")
        _id(self.plugin_id, "plugin_id")
        _version(self.plugin_version, "plugin_version")
        if type(self.revision) is not int or self.revision < 1:
            raise CatalogContractError("lifecycle revision must be positive")
        if type(self.state) is not PluginLifecycleState:
            raise CatalogContractError("lifecycle state is closed")
        if type(self.activation_epoch) is not int or self.activation_epoch < 0:
            raise CatalogContractError("activation_epoch must be non-negative")
        object.__setattr__(self, "plugin_fingerprint", _sha(self.plugin_fingerprint, "plugin_fingerprint"))
        _id(self.reason_code, "reason_code")
        _aware(self.occurred_at, "occurred_at")

    def transition(self, target: PluginLifecycleState, *, expected_revision: int,
                   reason_code: str, occurred_at: datetime) -> "PluginLifecycleRecord":
        if expected_revision != self.revision or target not in _PLUGIN_TRANSITIONS[self.state]:
            raise CatalogContractError("stale or invalid plugin lifecycle transition")
        return PluginLifecycleRecord(self.owner_scope, self.plugin_id, self.plugin_version,
                                     self.revision + 1, target, self.activation_epoch + 1,
                                     self.plugin_fingerprint, reason_code, occurred_at)


@dataclass(frozen=True, slots=True)
class CatalogSnapshotMember:
    ordinal: int
    plugin_id: str
    plugin_version: str
    plugin_fingerprint: str
    capability_id: str
    capability_version: str
    manifest_hash: str
    input_schema_hash: str
    output_schema_hash: str
    parameter_schema_hash: str
    configuration_fingerprint: str
    readiness_revision: int

    def __post_init__(self) -> None:
        if type(self.ordinal) is not int or self.ordinal < 0 or type(self.readiness_revision) is not int or self.readiness_revision < 1:
            raise CatalogContractError("snapshot member ordinal/revision differs")
        for field in ("plugin_id", "capability_id"):
            _id(getattr(self, field), field)
        for field in ("plugin_version", "capability_version"):
            _version(getattr(self, field), field)
        for field in ("plugin_fingerprint", "manifest_hash", "input_schema_hash",
                      "output_schema_hash", "parameter_schema_hash", "configuration_fingerprint"):
            object.__setattr__(self, field, _sha(getattr(self, field), field))

    def material(self) -> Mapping[str, Any]:
        return {field: getattr(self, field) for field in self.__dataclass_fields__}


@dataclass(frozen=True, slots=True)
class CapabilityCatalogSnapshotV2:
    owner_scope: str
    snapshot_id: str
    catalog_revision: str
    members: tuple[CatalogSnapshotMember, ...]
    snapshot_hash: str
    created_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None

    def __post_init__(self) -> None:
        _id(self.owner_scope, "owner_scope")
        _id(self.snapshot_id, "snapshot_id")
        _id(self.catalog_revision, "catalog_revision")
        if not self.members or tuple(item.ordinal for item in self.members) != tuple(range(len(self.members))):
            raise CatalogContractError("snapshot members must be non-empty and canonically ordered")
        identities = tuple((item.capability_id, item.capability_version) for item in self.members)
        if len(set(identities)) != len(identities):
            raise CatalogContractError("snapshot capability identity is duplicated")
        object.__setattr__(self, "snapshot_hash", _sha(self.snapshot_hash, "snapshot_hash"))
        expected = canonical_sha256({"catalog_revision": self.catalog_revision,
                                     "members": [item.material() for item in self.members]})
        if self.snapshot_hash != expected:
            raise CatalogContractError("snapshot hash differs")
        _aware(self.created_at, "created_at")
        if self.expires_at is not None:
            _aware(self.expires_at, "expires_at")
        if self.revoked_at is not None:
            _aware(self.revoked_at, "revoked_at")

    @classmethod
    def create(cls, *, owner_scope: str, snapshot_id: str, catalog_revision: str,
               members: tuple[CatalogSnapshotMember, ...], created_at: datetime,
               expires_at: datetime | None = None) -> "CapabilityCatalogSnapshotV2":
        digest = canonical_sha256({"catalog_revision": catalog_revision,
                                   "members": [item.material() for item in members]})
        return cls(owner_scope, snapshot_id, catalog_revision, members, digest,
                   created_at, expires_at)


@dataclass(frozen=True, slots=True)
class CapabilityViewV2:
    snapshot_hash: str
    task_id: str
    task_revision: int
    goal_revision: int
    activation_epoch: int
    owner_scope: str
    workspace_scope: str
    capability_ceiling: tuple[str, ...]
    permission_ceiling: tuple[str, ...]
    budget_snapshot_ref: str
    expires_at: datetime
    view_fingerprint: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "snapshot_hash", _sha(self.snapshot_hash, "snapshot_hash"))
        for field in ("task_id", "owner_scope", "workspace_scope", "budget_snapshot_ref"):
            _id(getattr(self, field), field)
        for field in ("task_revision", "goal_revision", "activation_epoch"):
            if type(getattr(self, field)) is not int or getattr(self, field) < 0:
                raise CatalogContractError(f"{field} must be non-negative")
        for values, field in ((self.capability_ceiling, "capability_ceiling"),
                              (self.permission_ceiling, "permission_ceiling")):
            if len(set(values)) != len(values):
                raise CatalogContractError(f"{field} contains duplicates")
            for item in values:
                _id(item, field)
        _aware(self.expires_at, "expires_at")
        object.__setattr__(self, "view_fingerprint", _sha(self.view_fingerprint, "view_fingerprint"))
        if self.view_fingerprint != canonical_sha256(self.material()):
            raise CatalogContractError("view fingerprint differs")

    def material(self) -> Mapping[str, Any]:
        return {
            "snapshot_hash": self.snapshot_hash, "task_id": self.task_id,
            "task_revision": self.task_revision, "goal_revision": self.goal_revision,
            "activation_epoch": self.activation_epoch, "owner_scope": self.owner_scope,
            "workspace_scope": self.workspace_scope,
            "capability_ceiling": self.capability_ceiling,
            "permission_ceiling": self.permission_ceiling,
            "budget_snapshot_ref": self.budget_snapshot_ref,
            "expires_at": self.expires_at.isoformat(),
        }

    @classmethod
    def create(cls, **values: Any) -> "CapabilityViewV2":
        probe = cls.__new__(cls)
        for name, value in values.items():
            object.__setattr__(probe, name, value)
        material = {
            "snapshot_hash": _sha(values["snapshot_hash"], "snapshot_hash"),
            "task_id": values["task_id"], "task_revision": values["task_revision"],
            "goal_revision": values["goal_revision"], "activation_epoch": values["activation_epoch"],
            "owner_scope": values["owner_scope"], "workspace_scope": values["workspace_scope"],
            "capability_ceiling": values["capability_ceiling"],
            "permission_ceiling": values["permission_ceiling"],
            "budget_snapshot_ref": values["budget_snapshot_ref"],
            "expires_at": values["expires_at"].isoformat(),
        }
        return cls(**values, view_fingerprint=canonical_sha256(material))


@dataclass(frozen=True, slots=True)
class ManifestCompatibilityDecision:
    old_fingerprint: str
    new_fingerprint: str
    classification: CompatibilityClass
    contract_compatible: bool
    schema_compatible: bool
    effect_compatible: bool
    security_compatible: bool
    authority_compatible: bool
    provenance_compatible: bool
    loss_compatible: bool
    reasons: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "old_fingerprint", _sha(self.old_fingerprint, "old_fingerprint"))
        object.__setattr__(self, "new_fingerprint", _sha(self.new_fingerprint, "new_fingerprint"))
        if type(self.classification) is not CompatibilityClass:
            raise CatalogContractError("compatibility classification is closed")
        flags = (self.contract_compatible, self.schema_compatible, self.effect_compatible,
                 self.security_compatible, self.authority_compatible,
                 self.provenance_compatible, self.loss_compatible)
        if any(type(flag) is not bool for flag in flags):
            raise CatalogContractError("compatibility facts must be boolean")
        if not all(flags) and self.classification not in {
                CompatibilityClass.BREAKING_MAJOR_REQUIRED, CompatibilityClass.INCOMPATIBLE}:
            raise CatalogContractError("breaking compatibility cannot be classified additive")


@dataclass(frozen=True, slots=True)
class F1F4PartitionManifest:
    partition_id: str
    spec_version: str
    spec_zip_sha256: str
    module_manifest_sha256: str
    typed_exports: tuple[tuple[str, str, str], ...]
    owner_ports: tuple[tuple[str, str, str], ...]
    product_write_set: tuple[str, ...]
    must_not_write: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.partition_id not in {"F1", "F2", "F3", "F4"}:
            raise CatalogContractError("partition id is closed")
        if self.spec_version != SPEC_VERSION or _sha(self.spec_zip_sha256, "spec_zip_sha256") != SPEC_ZIP_SHA256:
            raise CatalogContractError("partition specification binding differs")
        object.__setattr__(self, "spec_zip_sha256", SPEC_ZIP_SHA256)
        object.__setattr__(self, "module_manifest_sha256", _sha(self.module_manifest_sha256, "module_manifest_sha256"))
        for rows, field in ((self.typed_exports, "typed_exports"), (self.owner_ports, "owner_ports")):
            if not rows or len({row[0] for row in rows}) != len(rows):
                raise CatalogContractError(f"{field} identities must be non-empty and unique")
            for identity, version, schema_hash in rows:
                _id(identity, field); _version(version, field); _sha(schema_hash, field)
        if not self.product_write_set or len(set(self.product_write_set)) != len(self.product_write_set):
            raise CatalogContractError("partition write set differs")


@dataclass(frozen=True, slots=True)
class F5CompositionInputContract:
    authorization_ref: str
    authorization_sha256: str
    partitions: tuple[F1F4PartitionManifest, ...]
    independent_accept_refs: tuple[tuple[str, str], ...]
    implementation_manifest_refs: tuple[tuple[str, str], ...]
    trace_refs: tuple[tuple[str, str], ...]
    postimage_refs: tuple[tuple[str, str], ...]
    readiness_refs: tuple[tuple[str, str, bool], ...]

    def __post_init__(self) -> None:
        _id(self.authorization_ref, "authorization_ref")
        object.__setattr__(self, "authorization_sha256", _sha(self.authorization_sha256, "authorization_sha256"))
        if tuple(item.partition_id for item in self.partitions) != ("F1", "F2", "F3", "F4"):
            raise CatalogContractError("F5 requires exact ordered F1-F4 inputs")
        for name in ("independent_accept_refs", "implementation_manifest_refs",
                     "trace_refs", "postimage_refs", "readiness_refs"):
            rows = getattr(self, name)
            if len(rows) != 4:
                raise CatalogContractError(f"F5 {name} must cover F1-F4")
            for row in rows:
                _id(row[0], name); _sha(row[1], name)
                if name == "readiness_refs" and row[2] is not True:
                    raise CatalogContractError("F5 owner ports must be ready")
        paths = [path for part in self.partitions for path in part.product_write_set]
        exports = [row[0] for part in self.partitions for row in part.typed_exports]
        if len(set(paths)) != len(paths) or len(set(exports)) != len(exports):
            raise CatalogContractError("F5 partition paths or exports overlap")


GENERIC_KIND_SEMANTICS: Mapping[GenericCapabilityKind, CapabilityKindSemantics] = {
    GenericCapabilityKind.QUERY: CapabilityKindSemantics(GenericCapabilityKind.QUERY, (EffectClass.NONE, EffectClass.EXTERNAL_READ), "facts/evidence/artifacts", "optional-bounded-read-only"),
    GenericCapabilityKind.ACTION: CapabilityKindSemantics(GenericCapabilityKind.ACTION, (EffectClass.LOCAL_DERIVATION, EffectClass.EXTERNAL_WRITE, EffectClass.PROCESS), "receipt/effects/evidence/artifacts", "optional"),
    GenericCapabilityKind.GENERATOR: CapabilityKindSemantics(GenericCapabilityKind.GENERATOR, (EffectClass.NONE, EffectClass.LOCAL_DERIVATION), "typed-value/derived-artifacts", "optional-bounded"),
    GenericCapabilityKind.EXECUTOR: CapabilityKindSemantics(GenericCapabilityKind.EXECUTOR, (EffectClass.PROCESS, EffectClass.EXTERNAL_READ, EffectClass.EXTERNAL_WRITE), "process/receipt/effects/evidence/artifacts", "required-when-declared"),
}

LEGACY_KIND_MAPPINGS = (
    LegacyCapabilityKindMapping(GenericCapabilityKind.INSPECTOR, GenericCapabilityKind.QUERY, "evidence-backed-observations-only"),
    LegacyCapabilityKindMapping(GenericCapabilityKind.TRANSFORMER, GenericCapabilityKind.GENERATOR, "immutable-derived-artifacts-and-provenance"),
    LegacyCapabilityKindMapping(GenericCapabilityKind.VERIFIER, GenericCapabilityKind.QUERY, "quality-decision-and-independent-evidence"),
)
