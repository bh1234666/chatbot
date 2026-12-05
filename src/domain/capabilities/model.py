"""Closed, adapter-neutral capability catalog values for V5-B."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import re
from typing import Any, Mapping


_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?$")
_SEMVER_RANGE = re.compile(
    r"^(?:\*|(?:\^|~|>=|<=|>|<|=)?(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:[-+][0-9A-Za-z.-]+)?(?:\s+(?:>=|<=|>|<|=)(?:0|[1-9]\d*)\."
    r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?)?)$"
)


class CapabilityValidationError(ValueError):
    pass


def identifier(value: object, field: str) -> str:
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise CapabilityValidationError(f"{field} must be a bounded identifier")
    return value


def semantic_version(value: object, field: str = "version") -> str:
    if type(value) is not str or _SEMVER.fullmatch(value) is None:
        raise CapabilityValidationError(f"{field} must be semantic version")
    return value


def semantic_version_range(value: object, field: str = "version_range") -> str:
    if type(value) is not str or _SEMVER_RANGE.fullmatch(value) is None:
        raise CapabilityValidationError(f"{field} must be a bounded semantic version range")
    return value


def version_satisfies(version: str, version_range: str) -> bool:
    """Small deterministic SemVer-range evaluator for exact, caret, tilde and one comparator."""
    semantic_version(version)
    semantic_version_range(version_range)
    if version_range == "*":
        return True
    def triple(raw: str) -> tuple[int, int, int]:
        core = raw.lstrip("^~<>= ").split("-", 1)[0].split("+", 1)[0]
        return tuple(int(item) for item in core.split("."))  # type: ignore[return-value]
    actual = triple(version)
    parts = version_range.split()
    first = parts[0]
    target = triple(first)
    if first.startswith("^"):
        ok = actual >= target and actual < ((target[0] + 1, 0, 0) if target[0] else (0, target[1] + 1, 0))
    elif first.startswith("~"):
        ok = actual >= target and actual < (target[0], target[1] + 1, 0)
    elif first.startswith(">="):
        ok = actual >= target
    elif first.startswith("<="):
        ok = actual <= target
    elif first.startswith(">"):
        ok = actual > target
    elif first.startswith("<"):
        ok = actual < target
    else:
        ok = actual == target
    if ok and len(parts) == 2:
        second, ceiling = parts[1], triple(parts[1])
        ok = ((actual >= ceiling if second.startswith(">=") else
               actual <= ceiling if second.startswith("<=") else
               actual > ceiling if second.startswith(">") else actual < ceiling))
    return ok


def canonical_hash(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class CapabilityKind(str, Enum):
    INSPECTOR = "INSPECTOR"
    TRANSFORMER = "TRANSFORMER"
    VERIFIER = "VERIFIER"


class PluginReadiness(str, Enum):
    DISCOVERED = "DISCOVERED"
    VALIDATED = "VALIDATED"
    READY = "READY"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"
    RETIRED = "RETIRED"


class LossProfile(str, Enum):
    NONE = "NONE"
    REVERSIBLE = "REVERSIBLE"
    DECLARED_LOSSY = "DECLARED_LOSSY"
    UNKNOWN = "UNKNOWN"


class SideEffectClass(str, Enum):
    NONE = "NONE"
    LOCAL_DERIVATION = "LOCAL_DERIVATION"
    EXTERNAL_READ = "EXTERNAL_READ"
    EXTERNAL_WRITE = "EXTERNAL_WRITE"
    UNKNOWN = "UNKNOWN"


class ParameterValueType(str, Enum):
    STRING = "STRING"
    INTEGER = "INTEGER"
    NUMBER = "NUMBER"
    BOOLEAN = "BOOLEAN"


class PreconditionSource(str, Enum):
    SIGNAL = "SIGNAL"
    CONTRACT = "CONTRACT"
    POLICY = "POLICY"
    RESOURCE = "RESOURCE"


class PreconditionOperator(str, Enum):
    PRESENT = "PRESENT"
    EQUALS = "EQUALS"
    GTE = "GTE"
    LTE = "LTE"


@dataclass(frozen=True, slots=True)
class CapabilityParameter:
    name: str
    value_type: ParameterValueType
    required: bool
    default: str | int | float | bool | None
    minimum: int | float | None = None
    maximum: int | float | None = None

    def __post_init__(self) -> None:
        identifier(self.name, "parameter name")
        if type(self.value_type) is not ParameterValueType or type(self.required) is not bool:
            raise CapabilityValidationError("parameter type/required flag is closed")
        expected = {ParameterValueType.STRING: str, ParameterValueType.INTEGER: int,
                    ParameterValueType.NUMBER: (int, float), ParameterValueType.BOOLEAN: bool}[self.value_type]
        if self.default is None and not self.required:
            raise CapabilityValidationError("optional parameter must declare a default")
        if self.default is not None and (not isinstance(self.default, expected)
                                         or self.value_type is not ParameterValueType.BOOLEAN
                                         and type(self.default) is bool):
            raise CapabilityValidationError("parameter default does not match its declared type")
        if self.value_type in {ParameterValueType.INTEGER, ParameterValueType.NUMBER}:
            if (type(self.minimum) not in {int, float} or type(self.maximum) not in {int, float}
                    or type(self.minimum) is bool or type(self.maximum) is bool
                    or self.minimum > self.maximum):
                raise CapabilityValidationError("numeric parameter requires ordered bounds")
            if self.default is not None and not self.minimum <= self.default <= self.maximum:
                raise CapabilityValidationError("parameter default is outside declared bounds")
        elif self.minimum is not None or self.maximum is not None:
            raise CapabilityValidationError("bounds are valid only for numeric parameters")

    def canonical_value(self) -> dict[str, object]:
        return {"name": self.name, "type": self.value_type.value, "required": self.required,
                "default": self.default, "minimum": self.minimum, "maximum": self.maximum}


@dataclass(frozen=True, slots=True)
class CapabilityPrecondition:
    precondition_id: str
    source: PreconditionSource
    key: str
    operator: PreconditionOperator
    expected: str | int | float | bool | None = None

    def __post_init__(self) -> None:
        identifier(self.precondition_id, "precondition_id")
        identifier(self.key, "precondition key")
        if type(self.source) is not PreconditionSource or type(self.operator) is not PreconditionOperator:
            raise CapabilityValidationError("precondition source/operator is closed")
        if self.operator is PreconditionOperator.PRESENT and self.expected is not None:
            raise CapabilityValidationError("PRESENT precondition has no expected value")
        if self.operator is not PreconditionOperator.PRESENT and self.expected is None:
            raise CapabilityValidationError("comparison precondition requires an expected value")
        if (self.operator in {PreconditionOperator.GTE, PreconditionOperator.LTE}
                and (type(self.expected) not in {int, float} or type(self.expected) is bool)):
            raise CapabilityValidationError("ordered comparison requires a numeric expected value")

    def canonical_value(self) -> dict[str, object]:
        return {"id": self.precondition_id, "source": self.source.value, "key": self.key,
                "operator": self.operator.value, "expected": self.expected}


@dataclass(frozen=True, slots=True)
class CapabilitySignalFact:
    signal_type: str
    value: object
    confidence: float
    evidence_ref: str
    producer: str
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        identifier(self.signal_type, "signal_type")
        if type(self.confidence) is not float or not 0.0 <= self.confidence <= 1.0:
            raise CapabilityValidationError("signal confidence is invalid")
        identifier(self.evidence_ref, "signal evidence_ref")
        if type(self.producer) is not str or not self.producer or len(self.producer) > 300:
            raise CapabilityValidationError("signal producer is invalid")
        if type(self.warnings) is not tuple or any(type(item) is not str for item in self.warnings):
            raise CapabilityValidationError("signal warnings must be a tuple")
        canonical_hash(self.value)

    @property
    def canonical_key(self) -> tuple[str, str, str, str]:
        return self.signal_type, self.evidence_ref, self.producer, canonical_hash(self.value)


@dataclass(frozen=True, slots=True)
class PluginIdentity:
    plugin_id: str
    plugin_version: str
    provider: str
    adapter_factory: str
    plugin_version_range: str
    provider_version: str

    def __post_init__(self) -> None:
        identifier(self.plugin_id, "plugin_id")
        semantic_version(self.plugin_version, "plugin_version")
        semantic_version_range(self.plugin_version_range, "plugin_version_range")
        identifier(self.provider, "provider")
        semantic_version(self.provider_version, "provider_version")
        identifier(self.adapter_factory, "adapter_factory")

    def canonical_value(self) -> dict[str, str]:
        return {"plugin_id": self.plugin_id, "plugin_version": self.plugin_version,
                "plugin_version_range": self.plugin_version_range,
                "provider": self.provider, "provider_version": self.provider_version,
                "adapter_factory": self.adapter_factory}


@dataclass(frozen=True, slots=True)
class CapabilityQuality:
    dimensions: tuple[str, ...]
    confidence_model: str
    loss_profile: LossProfile
    expected_ranges: tuple[tuple[str, tuple[float, float]], ...]
    expected_floor: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        if type(self.dimensions) is not tuple or not self.dimensions:
            raise CapabilityValidationError("quality dimensions are required")
        for value in self.dimensions:
            identifier(value, "quality dimension")
        if tuple(sorted(set(self.dimensions))) != self.dimensions:
            raise CapabilityValidationError("quality dimensions must be sorted and unique")
        identifier(self.confidence_model, "confidence_model")
        if type(self.loss_profile) is not LossProfile:
            raise CapabilityValidationError("loss_profile is closed")
        if tuple(sorted(self.expected_floor)) != self.expected_floor:
            raise CapabilityValidationError("expected_floor must be canonical")
        for name, value in self.expected_floor:
            identifier(name, "quality floor name")
            if type(value) is not float or not 0.0 <= value <= 1.0:
                raise CapabilityValidationError("quality floor must be an exact float in [0,1]")
        if type(self.expected_ranges) is not tuple or tuple(sorted(self.expected_ranges)) != self.expected_ranges:
            raise CapabilityValidationError("expected_ranges must be canonical")
        for name, value in self.expected_ranges:
            identifier(name, "quality range name")
            if (type(value) is not tuple or len(value) != 2
                    or any(type(item) is not float for item in value)
                    or not 0.0 <= value[0] <= value[1] <= 1.0):
                raise CapabilityValidationError("quality range must be an exact bounded float pair")


@dataclass(frozen=True, slots=True)
class CapabilityCost:
    cpu_units: int
    memory_mb: int
    io_bytes: int
    latency_ms: int
    token_units: int = 0
    monetary_microunits: int = 0

    def __post_init__(self) -> None:
        for name in ("cpu_units", "memory_mb", "io_bytes", "latency_ms",
                     "token_units", "monetary_microunits"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise CapabilityValidationError(f"{name} must be a nonnegative integer")

    @property
    def rank(self) -> int:
        return self.latency_ms + self.cpu_units * 10 + self.memory_mb + self.token_units


@dataclass(frozen=True, slots=True)
class CapabilitySecurity:
    side_effect_class: SideEffectClass
    data_egress: str
    active_content_handling: str
    required_permissions: tuple[str, ...]
    sandbox_profile: str

    def __post_init__(self) -> None:
        if type(self.side_effect_class) is not SideEffectClass:
            raise CapabilityValidationError("side effect class is closed")
        if self.data_egress not in {"NONE", "METADATA", "CONTENT", "DECLARED_FIELDS"}:
            raise CapabilityValidationError("data_egress is closed")
        if self.active_content_handling not in {"REJECT", "ISOLATE", "PRESERVE_INERT", "EXECUTE_WITH_AUTHORIZATION"}:
            raise CapabilityValidationError("active_content_handling is closed")
        if type(self.required_permissions) is not tuple or tuple(sorted(set(self.required_permissions))) != self.required_permissions:
            raise CapabilityValidationError("required permissions must be canonical")
        for value in self.required_permissions:
            identifier(value, "required permission")
        identifier(self.sandbox_profile, "sandbox_profile")


@dataclass(frozen=True, slots=True)
class CapabilityRuntime:
    determinism: str
    idempotency: str
    max_input_bytes: int
    deadline_ms: int
    max_concurrency: int
    max_output_bytes: int
    max_memory_mb: int
    max_regions: int
    accelerator_requirements: tuple[str, ...]
    dependencies: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.determinism not in {"DETERMINISTIC", "SEEDED", "NONDETERMINISTIC"}:
            raise CapabilityValidationError("determinism is closed")
        if self.idempotency not in {"IDEMPOTENT", "NON_IDEMPOTENT"}:
            raise CapabilityValidationError("idempotency is closed")
        for name in ("max_input_bytes", "deadline_ms", "max_concurrency",
                     "max_output_bytes", "max_memory_mb", "max_regions"):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise CapabilityValidationError(f"{name} must be positive")
        if tuple(sorted(set(self.dependencies))) != self.dependencies:
            raise CapabilityValidationError("dependencies must be canonical")
        if tuple(sorted(set(self.accelerator_requirements))) != self.accelerator_requirements:
            raise CapabilityValidationError("accelerator_requirements must be canonical")
        for value in self.accelerator_requirements:
            identifier(value, "accelerator requirement")


@dataclass(frozen=True, slots=True)
class CapabilityManifest:
    capability_id: str
    version: str
    plugin: PluginIdentity
    kinds: tuple[CapabilityKind, ...]
    input_contracts: tuple[str, ...]
    output_contracts: tuple[str, ...]
    required_signals: tuple[str, ...]
    effects: tuple[str, ...]
    preconditions: tuple[CapabilityPrecondition, ...]
    parameters_schema: tuple[CapabilityParameter, ...]
    quality: CapabilityQuality
    cost: CapabilityCost
    runtime: CapabilityRuntime
    security: CapabilitySecurity
    provenance_requirements: tuple[str, ...]
    readiness: PluginReadiness
    readiness_reasons: tuple[str, ...] = ()
    degraded_effects: tuple[str, ...] = ()
    degraded_quality_floor: tuple[tuple[str, float], ...] = ()
    fallbacks: tuple[str, ...] = ()
    incompatible_capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        identifier(self.capability_id, "capability_id")
        semantic_version(self.version)
        if type(self.plugin) is not PluginIdentity:
            raise CapabilityValidationError("plugin identity is required")
        if not version_satisfies(self.plugin.plugin_version, self.plugin.plugin_version_range):
            raise CapabilityValidationError("exact plugin version is outside declared compatibility range")
        if type(self.kinds) is not tuple or not self.kinds or len(set(self.kinds)) != len(self.kinds):
            raise CapabilityValidationError("one or more unique kinds are required")
        if any(type(kind) is not CapabilityKind for kind in self.kinds):
            raise CapabilityValidationError("capability kind is closed")
        for name in ("input_contracts", "output_contracts", "required_signals", "effects",
                     "degraded_effects",
                     "provenance_requirements", "fallbacks", "incompatible_capabilities"):
            values = getattr(self, name)
            if type(values) is not tuple or tuple(sorted(set(values))) != values:
                raise CapabilityValidationError(f"{name} must be sorted and unique")
            for value in values:
                identifier(value, name)
        if not self.output_contracts or not self.effects or not self.preconditions or not self.provenance_requirements:
            raise CapabilityValidationError("outputs, effects, preconditions, and provenance are required")
        if (type(self.preconditions) is not tuple
                or any(type(item) is not CapabilityPrecondition for item in self.preconditions)
                or tuple(item.precondition_id for item in self.preconditions)
                   != tuple(sorted(set(item.precondition_id for item in self.preconditions)))):
            raise CapabilityValidationError("preconditions must be closed, sorted and uniquely identified")
        if (type(self.parameters_schema) is not tuple or not self.parameters_schema
                or any(type(item) is not CapabilityParameter for item in self.parameters_schema)
                or tuple(item.name for item in self.parameters_schema)
                   != tuple(sorted(set(item.name for item in self.parameters_schema)))):
            raise CapabilityValidationError("parameters_schema must be a nonempty canonical closed schema")
        if type(self.degraded_quality_floor) is not tuple or tuple(sorted(self.degraded_quality_floor)) != self.degraded_quality_floor:
            raise CapabilityValidationError("degraded_quality_floor must be canonical")
        for name, value in self.degraded_quality_floor:
            identifier(name, "degraded quality dimension")
            if type(value) is not float or not 0.0 <= value <= 1.0:
                raise CapabilityValidationError("degraded quality floor is invalid")
        if (type(self.quality) is not CapabilityQuality or type(self.cost) is not CapabilityCost
                or type(self.runtime) is not CapabilityRuntime or type(self.security) is not CapabilitySecurity
                or type(self.readiness) is not PluginReadiness):
            raise CapabilityValidationError("manifest sections have undeclared types")
        if self.readiness is PluginReadiness.DEGRADED:
            if not self.readiness_reasons or not self.degraded_effects or not self.degraded_quality_floor:
                raise CapabilityValidationError("degraded readiness requires reasons, effects, and quality")
            if not set(self.degraded_effects).issubset(self.effects):
                raise CapabilityValidationError("degraded effects must be declared normal effects")

    @property
    def identity(self) -> str:
        return f"{self.capability_id}@{self.version}"

    def canonical_value(self) -> dict[str, object]:
        def enum_value(value: Enum) -> str:
            return str(value.value)
        return {
            "capability_id": self.capability_id, "version": self.version,
            "plugin": self.plugin.canonical_value(),
            "kinds": [enum_value(v) for v in self.kinds],
            "input_contracts": list(self.input_contracts), "output_contracts": list(self.output_contracts),
            "required_signals": list(self.required_signals), "effects": list(self.effects),
            "preconditions": [item.canonical_value() for item in self.preconditions],
            "parameters_schema": [item.canonical_value() for item in self.parameters_schema],
            "quality": {"dimensions": list(self.quality.dimensions),
                        "confidence_model": self.quality.confidence_model,
                        "loss_profile": self.quality.loss_profile.value,
                        "expected_ranges": {name: list(value) for name, value in self.quality.expected_ranges},
                        "expected_floor": dict(self.quality.expected_floor)},
            "cost": {name: getattr(self.cost, name) for name in self.cost.__dataclass_fields__},
            "runtime": {"determinism": self.runtime.determinism,
                        "idempotency": self.runtime.idempotency,
                        "max_input_bytes": self.runtime.max_input_bytes,
                        "max_output_bytes": self.runtime.max_output_bytes,
                        "max_memory_mb": self.runtime.max_memory_mb,
                        "max_regions": self.runtime.max_regions,
                        "deadline_ms": self.runtime.deadline_ms,
                        "max_concurrency": self.runtime.max_concurrency,
                        "accelerator_requirements": list(self.runtime.accelerator_requirements),
                        "dependencies": list(self.runtime.dependencies)},
            "security": {"side_effect_class": self.security.side_effect_class.value,
                         "data_egress": self.security.data_egress,
                         "active_content_handling": self.security.active_content_handling,
                         "required_permissions": list(self.security.required_permissions),
                         "sandbox_profile": self.security.sandbox_profile},
            "provenance_requirements": list(self.provenance_requirements),
            "readiness": self.readiness.value, "readiness_reasons": list(self.readiness_reasons),
            "degraded_effects": list(self.degraded_effects),
            "degraded_quality_floor": dict(self.degraded_quality_floor),
            "fallbacks": list(self.fallbacks),
            "incompatible_capabilities": list(self.incompatible_capabilities),
        }


@dataclass(frozen=True, slots=True)
class CapabilityCatalogSnapshot:
    catalog_revision: str
    manifests: tuple[CapabilityManifest, ...]
    created_at: str
    snapshot_hash: str

    def __post_init__(self) -> None:
        identifier(self.catalog_revision, "catalog_revision")
        if type(self.manifests) is not tuple:
            raise CapabilityValidationError("manifests must be a tuple")
        identities = tuple(item.identity for item in self.manifests)
        if identities != tuple(sorted(set(identities))):
            raise CapabilityValidationError("manifests must be sorted and uniquely versioned")
        expected = canonical_hash([item.canonical_value() for item in self.manifests])
        if self.snapshot_hash != expected:
            raise CapabilityValidationError("catalog snapshot hash mismatch")


@dataclass(frozen=True, slots=True)
class CapabilityQuery:
    required_effects: tuple[str, ...]
    available_contracts: tuple[str, ...]
    observed_signals: tuple[str, ...]
    allowed_permissions: tuple[str, ...]
    signal_facts: tuple[CapabilitySignalFact, ...] = ()
    policy_facts: tuple[tuple[str, object], ...] = ()
    resource_facts: tuple[tuple[str, object], ...] = ()
    quality_floor: tuple[tuple[str, float], ...] = ()
    max_cost_rank: int = 2**63 - 1
    latency_ceiling_ms: int = 2**63 - 1
    allowed_loss_profiles: tuple[LossProfile, ...] = tuple(LossProfile)
    allowed_side_effects: tuple[SideEffectClass, ...] = tuple(SideEffectClass)
    allowed_data_egress: tuple[str, ...] = ("NONE",)
    locality: str = "ANY"
    risk_ceiling: int = 4
    allow_degraded: bool = False
    limit: int = 20

    def __post_init__(self) -> None:
        for name in ("required_effects", "available_contracts", "observed_signals", "allowed_permissions"):
            values = getattr(self, name)
            if type(values) is not tuple or tuple(sorted(set(values))) != values:
                raise CapabilityValidationError(f"{name} must be canonical")
        for name in ("policy_facts", "resource_facts"):
            values = getattr(self, name)
            if (type(values) is not tuple or tuple(key for key, _ in values)
                    != tuple(sorted(set(key for key, _ in values)))):
                raise CapabilityValidationError(f"{name} must be a canonical closed map")
            for key, value in values:
                identifier(key, name)
                if type(value) not in {str, int, float, bool}:
                    raise CapabilityValidationError(f"{name} values must be scalar")
        if (type(self.signal_facts) is not tuple
                or any(type(item) is not CapabilitySignalFact for item in self.signal_facts)
                or tuple(item.canonical_key for item in self.signal_facts)
                   != tuple(sorted(set(item.canonical_key for item in self.signal_facts)))):
            raise CapabilityValidationError("signal_facts must be canonical evidence-backed values")
        if not {item.signal_type for item in self.signal_facts}.issubset(self.observed_signals):
            raise CapabilityValidationError("signal_facts must be declared in observed_signals")
        if type(self.max_cost_rank) is not int or self.max_cost_rank < 0:
            raise CapabilityValidationError("max_cost_rank is invalid")
        if type(self.latency_ceiling_ms) is not int or self.latency_ceiling_ms < 0:
            raise CapabilityValidationError("latency_ceiling_ms is invalid")
        if (type(self.allowed_loss_profiles) is not tuple
                or any(type(item) is not LossProfile for item in self.allowed_loss_profiles)):
            raise CapabilityValidationError("allowed_loss_profiles is closed")
        if (type(self.allowed_side_effects) is not tuple
                or any(type(item) is not SideEffectClass for item in self.allowed_side_effects)):
            raise CapabilityValidationError("allowed_side_effects is closed")
        if type(self.allowed_data_egress) is not tuple or not self.allowed_data_egress:
            raise CapabilityValidationError("allowed_data_egress is required")
        if self.locality not in {"ANY", "LOCAL_ONLY", "DECLARED_REMOTE"}:
            raise CapabilityValidationError("locality is closed")
        if type(self.risk_ceiling) is not int or not 0 <= self.risk_ceiling <= 4:
            raise CapabilityValidationError("risk_ceiling is invalid")
        if type(self.limit) is not int or not 1 <= self.limit <= 200:
            raise CapabilityValidationError("limit is invalid")


@dataclass(frozen=True, slots=True)
class CapabilityEligibility:
    capability_id: str
    version: str
    eligible: bool
    effect_coverage: float
    exclusion_reasons: tuple[str, ...]
    rank_explanation: tuple[str, ...]
    expected_quality: tuple[tuple[str, float], ...]
    loss_profile: LossProfile
    cost_rank: int
    side_effect_class: SideEffectClass
    data_egress: str
    readiness: PluginReadiness
    precondition_evaluation: tuple[str, ...]
    latency_ms: int
    security_risk: int
    degraded_limitations: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CapabilitySearchResult:
    catalog_revision: str
    candidates: tuple[CapabilityEligibility, ...]
    excluded_candidates: tuple[CapabilityEligibility, ...]

    def __post_init__(self) -> None:
        identifier(self.catalog_revision, "catalog_revision")
        if (type(self.candidates) is not tuple or type(self.excluded_candidates) is not tuple
                or any(not item.eligible for item in self.candidates)
                or any(item.eligible for item in self.excluded_candidates)):
            raise CapabilityValidationError("search result candidate partitions are invalid")
