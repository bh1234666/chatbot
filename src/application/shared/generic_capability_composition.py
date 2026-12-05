"""F5 wiring-only composition for the accepted v5.1 generic capability modules.

This module validates immutable module and owner-port identities, then emits a
composition decision.  It owns no F1-F4 or CMP aggregate and performs no I/O,
migration, provider action, or test execution.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Mapping


SPEC_VERSION = "5.1.0"
SPEC_ZIP_SHA256 = "8C9003E505E939F06C85892C025002A79F9E7671B143C5E102DD8ABCBD5D4E86"
AUTHORIZATION_SHA256 = "3AFDED79918C1FE535E47865A261C2B64D58A6AC4B3B6A7B81BC2A7504578756"
MODULE_COMPLETION_SHA256 = "A06B8E1DDFAF914AFFBF9CEEC562F4AD125EC0CD97BC97BCCB3C771658716027"

PARTITION_ORDER = ("F1", "F2", "F3", "F4")
API_IDS = tuple(f"API-{value}" for value in range(295, 314))
EXPECTED_PARTITION_FINGERPRINTS = {
    "F1": "057C9C9BEB9828C87CBE22301615F8155FAF99BCA8E1D7B1CC4721324D7AF66B",
    "F2": "661254A959146ED8427966C994A46BCA99923789DB43DEA49BBC468973EDEAC4",
    "F3": "398CB79F182E3E29CAAFB381AC8E7D762A42AD655B1D4DBAF2E07926881C9447",
    "F4": "020BE2D0B76B9BDE722C21CE0BFC8F9F357A2BB25D3AC2DD87CC4F43C9F2C614",
}
EXPECTED_OWNER_PORT_FINGERPRINT = "9ED3343B84D6B230A0B7D03D153F8EB081BA1FEE95F94B7346C34015FA631AC4"
EXPECTED_ROUTE_FINGERPRINT = "35E454E3CD22D804055D14E6B5AC10BE0AA891A35C4A127971B8DC5F50611F14"
_F1_SCHEMA = "248D68C54709FF9A27701DBE454ADB15ECC01D63DB060053397C34D684C99D18"
_F3_SCHEMA = "0AD0CB97D10DD7DCF04EC4BA87FFDC9CE7A7D96AB5D5EB64365C1394AA9307B2"
_F4_SCHEMA = "9487180D80F9C4C89037214C48CA25CA4F03F007631B70CFD8C0399189FEE01A"
EXPECTED_OWNER_PORTS = (
    ("F1","management","PLUGIN-MANAGEMENT","CMP-06",SPEC_VERSION,_F1_SCHEMA,True),
    ("F1","repository","PLUGIN-REPOSITORY","CMP-11",SPEC_VERSION,_F1_SCHEMA,True),
    ("F1","publication","CATALOG-PUBLICATION","CMP-11",SPEC_VERSION,_F1_SCHEMA,True),
    ("F2","catalog","CatalogViewPort","CMP-11",SPEC_VERSION,"684625F3658608333ABB79037F992E810A23FCC9CCD97BA35A8910A9A7C920B2",True),
    ("F2","schemas","CanonicalSchemaValidationPort","CMP-04",SPEC_VERSION,"2826C6EF50D401932B922DD88956BCDD94DC7F016DB6849C89AAAC1B5EF178A6",True),
    ("F2","authority","AuthorityBudgetPort","CMP-10/CMP-08",SPEC_VERSION,"5DA383500CB450C80AECACB16CE0F7CD4CB05EA057A5B3ABF208A7767BD16131",True),
    ("F2","scheduler","DispatchSchedulePort","CMP-06",SPEC_VERSION,"68314F00CFF375ABBCA2A63E0C17E48150A74D62FA66FE7363060F4EC665C7E5",True),
    ("F2","artifacts","ArtifactResultSetOwnerPort","CMP-11",SPEC_VERSION,"212EB36BECA861065442C89D889922C5084AF61A6F371FB875E896A95675BF76",True),
    ("F2","effects","EffectOwnerPort","CMP-04",SPEC_VERSION,"3E89160EAAC7C23DBC0E59F7E2FE7A7A821771DA41CC66E12F27A56EFA124584",True),
    ("F2","observations","ToolObservationAdmissionPort","CMP-02",SPEC_VERSION,"FBC8D45D8F2915BDE5EB116DC26B5F8F40E03C79F8FABD26296517E48DBB3AA5",True),
    ("F2","repository","InvocationRepositoryPort","CMP-04",SPEC_VERSION,"870C543DE5B7DF0D00F42C6F1BA55768D04D63458EF529D7078FD253FBD869BC",True),
    ("F3","process","GENCAP-PROCESS-001","CMP-06",SPEC_VERSION,_F3_SCHEMA,True),
    ("F3","helper","RUNTIME-V5-PORT-HELPER","CMP-03",SPEC_VERSION,_F3_SCHEMA,True),
    ("F3","helper_budget","RUNTIME-V5-PORT-RESOURCE-BUDGET","CMP-08",SPEC_VERSION,_F3_SCHEMA,True),
    ("F3","configuration","GENCAP-PROVIDER-001","CMP-11",SPEC_VERSION,_F3_SCHEMA,True),
    ("F3","provider","GENCAP-PROVIDER-001","CMP-05",SPEC_VERSION,_F3_SCHEMA,True),
    ("F3","secret","GENCAP-SECRET-001","CMP-10",SPEC_VERSION,_F3_SCHEMA,True),
    ("F4","budget","RUNTIME-V5-PORT-RESOURCE-BUDGET","CMP-08",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","cancellation","GENCAP-CANCEL-001","CMP-02",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","mailbox","RUNTIME-V5-PORT-MAILBOX","CMP-02",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","model","RUNTIME-V5-PORT-MODEL-TURN","CMP-05",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","capability","API-307","CMP-04",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","helper","RUNTIME-V5-PORT-HELPER","CMP-03",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","process","GENCAP-PROCESS-001","CMP-06",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","provider","GENCAP-PROVIDER-001","CMP-05",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","completion","RUNTIME-V5-PORT-EVALUATOR","CMP-02",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","evidence_outputs","RUNTIME-V5-PORT-COMPLETION-EVIDENCE","CMP-11",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","effect_inventory","RUNTIME-V5-PORT-EFFECT-INVENTORY","CMP-04",SPEC_VERSION,_F4_SCHEMA,True),
    ("F4","authority","RUNTIME-V5-PORT-AUTHORITY","CMP-10",SPEC_VERSION,_F4_SCHEMA,True),
)
_PARTITION_READINESS = {
    "F1": "1E1D9BFA8ECEF857A403DF2B1560B8B513B60158D73D32B6F95EE94E0ED125A2",
    "F2": "326081319F6E297B6B58B15EBE6461E9F691F4342D621D7BD25319B9B3055239",
    "F3": "403108CECF23B81F4B974EDBCEE2C5D4B85E62D0444CB818D8D1ED4EDA5EA0B1",
    "F4": "BE4253E0C8D75E5C8E62D045F43A9E948C07F7BA1E950183F57519BA93A431F3",
}
EXPECTED_OWNER_PORTS = tuple(
    row[:-1] + (_PARTITION_READINESS[row[0]], row[-1]) for row in EXPECTED_OWNER_PORTS)
SERIAL_ORDER = (
    "1 verify F1-F4 ACCEPT decisions and manifests",
    "2 verify exact spec/export/trace/postimage/readiness hashes",
    "3 verify pairwise write-set, symbol, API, DDL and state-machine ownership",
    "4 bind read-only owner queries and readiness",
    "5 bind CMP-11 repositories with CMP-02 ordered event transaction boundaries",
    "6 bind CMP-10 authority/signature/secret-reference policy",
    "7 bind CMP-06 management commands with CAS/idempotency",
    "8 bind CMP-04 pinned-invocation drain before CMP-11 catalog publication",
    "9 bind F2 invocation/result with CMP-08 budget, CMP-06 process and CMP-11 artifact owners",
    "10 register closed API-295..API-313 handlers",
    "11 emit composition manifest and readiness only; run no integration without another explicit authorization",
)
FAIL_CLOSED_CONDITIONS = (
    "missing or non-ACCEPT partition audit",
    "manifest/export/trace/postimage/readiness hash mismatch",
    "spec version or ZIP hash mismatch",
    "write-set/API/DDL/state-machine/symbol overlap",
    "missing or ambiguous CMP owner port",
    "port version/schema hash mismatch",
    "unresolved secret reference",
    "unapproved migration",
    "active invocation not drained",
    "event/repository atomic boundary unavailable",
    "budget/process/artifact/effect/cancel/completion owner unavailable",
    "composition authorization missing or stale",
)

_SHA = re.compile(r"^[0-9A-F]{64}$")


class F5CompositionError(ValueError):
    """A fail-closed F5 identity, readiness, or ownership rejection."""


def canonical_sha256(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest().upper()


def _sha(value: object, field: str) -> str:
    if type(value) is not str or _SHA.fullmatch(value.upper()) is None:
        raise F5CompositionError(f"{field} must be SHA-256")
    return value.upper()


def _closed_unique(values: tuple[str, ...], field: str) -> tuple[str, ...]:
    if type(values) is not tuple or not values or len(set(values)) != len(values):
        raise F5CompositionError(f"{field} must be a non-empty unique tuple")
    if any(type(value) is not str or not value for value in values):
        raise F5CompositionError(f"{field} contains an invalid value")
    return values


@dataclass(frozen=True, slots=True)
class F5PartitionInput:
    partition_id: str
    accepted: bool
    spec_zip_sha256: str
    audit_sha256: str
    module_manifest_sha256: str
    typed_export_sha256: str
    trace_sha256: str
    postimage_sha256: str
    readiness_sha256: str
    conformance_sha256: str
    typed_exports: tuple[str, ...]
    product_write_set: tuple[str, ...]
    api_ids: tuple[str, ...]
    ddl_objects: tuple[str, ...]
    state_machines: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.partition_id not in PARTITION_ORDER or self.accepted is not True:
            raise F5CompositionError("partition identity or ACCEPT decision differs")
        for name in ("spec_zip_sha256", "audit_sha256", "module_manifest_sha256",
                     "typed_export_sha256", "trace_sha256", "postimage_sha256",
                     "readiness_sha256", "conformance_sha256"):
            object.__setattr__(self, name, _sha(getattr(self, name), name))
        if self.spec_zip_sha256 != SPEC_ZIP_SHA256:
            raise F5CompositionError("partition specification binding differs")
        for name in ("typed_exports", "product_write_set"):
            _closed_unique(getattr(self, name), name)
        for name in ("api_ids", "ddl_objects", "state_machines"):
            values = getattr(self, name)
            if type(values) is not tuple or len(set(values)) != len(values):
                raise F5CompositionError(f"{name} is not closed and unique")

    def fingerprint_material(self) -> Mapping[str, object]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


@dataclass(frozen=True, slots=True)
class F5OwnerPortIdentity:
    partition_id: str
    slot: str
    port_id: str
    owner_component_id: str
    version: str
    schema_sha256: str
    readiness_receipt_sha256: str
    ready: bool

    def __post_init__(self) -> None:
        if self.partition_id not in PARTITION_ORDER:
            raise F5CompositionError("owner port partition differs")
        if (type(self.slot) is not str or not self.slot or
                type(self.port_id) is not str or not self.port_id or
                type(self.owner_component_id) is not str or not self.owner_component_id):
            raise F5CompositionError("owner port identity is incomplete")
        if self.version != SPEC_VERSION or self.ready is not True:
            raise F5CompositionError("owner port version/readiness differs")
        object.__setattr__(self, "schema_sha256", _sha(self.schema_sha256, "owner schema"))
        object.__setattr__(self, "readiness_receipt_sha256",
                           _sha(self.readiness_receipt_sha256, "owner readiness receipt"))

    @property
    def identity(self) -> tuple[str, str]:
        return self.partition_id, self.slot


@dataclass(frozen=True, slots=True)
class F5SerialGateReceipt:
    step_number: int
    step_text: str
    previous_receipt_sha256: str
    evidence_sha256: str
    receipt_sha256: str

    def __post_init__(self) -> None:
        if (type(self.step_number) is not int or not 1 <= self.step_number <= 11 or
                self.step_text != SERIAL_ORDER[self.step_number - 1]):
            raise F5CompositionError("serial gate step identity differs")
        for name in ("previous_receipt_sha256", "evidence_sha256"):
            object.__setattr__(self, name, _sha(getattr(self, name), name))
        expected = canonical_sha256({
            "step_number": self.step_number, "step_text": self.step_text,
            "previous_receipt_sha256": self.previous_receipt_sha256,
            "evidence_sha256": self.evidence_sha256,
        })
        if _sha(self.receipt_sha256, "receipt_sha256") != expected:
            raise F5CompositionError("serial gate receipt hash differs")


@dataclass(frozen=True, slots=True)
class F5CompositionRequest:
    authorization_sha256: str
    module_completion_sha256: str
    partitions: tuple[F5PartitionInput, ...]
    owner_ports: tuple[F5OwnerPortIdentity, ...]
    secrets_resolved: bool
    migration_authorized: bool
    active_invocation_count: int
    event_repository_atomic: bool
    required_owners_available: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "authorization_sha256",
                           _sha(self.authorization_sha256, "authorization_sha256"))
        object.__setattr__(self, "module_completion_sha256",
                           _sha(self.module_completion_sha256, "module_completion_sha256"))
        if tuple(item.partition_id for item in self.partitions) != PARTITION_ORDER:
            raise F5CompositionError("partitions must be exact ordered F1-F4")
        if (type(self.owner_ports) is not tuple or not self.owner_ports or
                len({item.identity for item in self.owner_ports}) != len(self.owner_ports)):
            raise F5CompositionError("owner ports are missing or ambiguous")
        if type(self.active_invocation_count) is not int or self.active_invocation_count < 0:
            raise F5CompositionError("active invocation count is invalid")
        for name in ("secrets_resolved", "migration_authorized",
                     "event_repository_atomic", "required_owners_available"):
            if type(getattr(self, name)) is not bool:
                raise F5CompositionError(f"{name} must be boolean")


@dataclass(frozen=True, slots=True)
class F5BindingDecision:
    state: str
    reasons: tuple[str, ...]
    partition_fingerprints: tuple[tuple[str, str], ...]
    owner_port_fingerprint: str
    route_fingerprint: str
    final_gate_receipt_sha256: str
    authorization_sha256: str
    decision_sha256: str

    def __post_init__(self) -> None:
        if self.state not in {"READY", "NOT_READY"}:
            raise F5CompositionError("binding decision state is closed")
        object.__setattr__(self, "owner_port_fingerprint",
                           _sha(self.owner_port_fingerprint, "owner_port_fingerprint"))
        object.__setattr__(self, "route_fingerprint",
                           _sha(self.route_fingerprint, "route_fingerprint"))
        object.__setattr__(self, "final_gate_receipt_sha256",
                           _sha(self.final_gate_receipt_sha256, "final_gate_receipt_sha256"))
        object.__setattr__(self, "authorization_sha256",
                           _sha(self.authorization_sha256, "authorization_sha256"))
        expected = canonical_sha256({
            "state": self.state, "reasons": self.reasons,
            "partition_fingerprints": self.partition_fingerprints,
            "owner_port_fingerprint": self.owner_port_fingerprint,
            "route_fingerprint": self.route_fingerprint,
            "final_gate_receipt_sha256": self.final_gate_receipt_sha256,
            "authorization_sha256": self.authorization_sha256,
        })
        if _sha(self.decision_sha256, "decision_sha256") != expected:
            raise F5CompositionError("binding decision hash differs")


@dataclass(frozen=True, slots=True)
class F5CompositionManifest:
    spec_version: str
    spec_zip_sha256: str
    authorization_sha256: str
    module_completion_sha256: str
    partition_fingerprints: tuple[tuple[str, str], ...]
    owner_port_fingerprint: str
    route_fingerprint: str
    final_gate_receipt_sha256: str
    api_ids: tuple[str, ...]
    serial_order: tuple[str, ...]
    fail_closed_conditions: tuple[str, ...]
    manifest_sha256: str

    def __post_init__(self) -> None:
        if self.spec_version != SPEC_VERSION or self.api_ids != API_IDS:
            raise F5CompositionError("composition version or API set differs")
        if self.serial_order != SERIAL_ORDER or self.fail_closed_conditions != FAIL_CLOSED_CONDITIONS:
            raise F5CompositionError("serial order or fail-closed set differs")
        for name in ("spec_zip_sha256", "authorization_sha256",
                     "module_completion_sha256", "owner_port_fingerprint",
                     "route_fingerprint", "final_gate_receipt_sha256"):
            object.__setattr__(self, name, _sha(getattr(self, name), name))
        material = {name: getattr(self, name) for name in self.__dataclass_fields__
                    if name != "manifest_sha256"}
        if _sha(self.manifest_sha256, "manifest_sha256") != canonical_sha256(material):
            raise F5CompositionError("composition manifest hash differs")


@dataclass(frozen=True, slots=True)
class F5ReadinessProjection:
    state: str
    binding_decision_sha256: str
    composition_manifest_sha256: str | None
    handler_count: int
    network_effect_count: int
    provider_effect_count: int
    real_qq_effect_count: int
    attack_effect_count: int

    def __post_init__(self) -> None:
        if self.state not in {"READY", "NOT_READY"}:
            raise F5CompositionError("readiness state differs")
        object.__setattr__(self, "binding_decision_sha256",
                           _sha(self.binding_decision_sha256, "binding_decision_sha256"))
        if self.composition_manifest_sha256 is not None:
            object.__setattr__(self, "composition_manifest_sha256",
                               _sha(self.composition_manifest_sha256,
                                    "composition_manifest_sha256"))
        if type(self.handler_count) is not int or self.handler_count < 0:
            raise F5CompositionError("handler count is invalid")
        effects = (self.network_effect_count, self.provider_effect_count,
                   self.real_qq_effect_count, self.attack_effect_count)
        if any(type(value) is not int or value != 0 for value in effects):
            raise F5CompositionError("F5 readiness requires zero external effects")
        if self.state == "READY" and (self.handler_count != 19 or
                                      self.composition_manifest_sha256 is None):
            raise F5CompositionError("READY projection is incomplete")


class GenericCapabilityComposition:
    """Validate the eleven serial gates and emit wiring-only F5 values."""

    @staticmethod
    def route_identities(routes: tuple[object, ...]) -> tuple[tuple[str, str, str, str], ...]:
        if type(routes) is not tuple or len(routes) != 19:
            raise F5CompositionError("actual callable route table is incomplete")
        identities = []
        for route in routes:
            handler = getattr(route, "handler", None)
            values = (getattr(route, "api_id", None), getattr(route, "method", None),
                      getattr(route, "path", None),
                      getattr(handler, "__qualname__", None) if callable(handler) else None)
            if any(type(value) is not str or not value for value in values):
                raise F5CompositionError("actual callable route identity differs")
            identities.append(values)
        return tuple(identities)

    @classmethod
    def route_fingerprint(cls, routes: tuple[object, ...]) -> str:
        return canonical_sha256(cls.route_identities(routes))

    @staticmethod
    def gate_evidence(*, partitions: tuple[F5PartitionInput, ...],
                      owner_ports: tuple[F5OwnerPortIdentity, ...],
                      route_identities: tuple[tuple[str, str, str, str], ...],
                      authorization_sha256: str, module_completion_sha256: str,
                      secrets_resolved: bool, migration_authorized: bool,
                      active_invocation_count: int,
                      event_repository_atomic: bool,
                      required_owners_available: bool) -> tuple[str, ...]:
        partition_fingerprints = tuple(
            (part.partition_id, canonical_sha256(part.fingerprint_material()))
            for part in partitions)
        all_hashes = tuple((part.partition_id, part.audit_sha256,
                            part.module_manifest_sha256, part.typed_export_sha256,
                            part.trace_sha256, part.postimage_sha256,
                            part.readiness_sha256, part.conformance_sha256)
                           for part in partitions)
        assignments = tuple((part.partition_id, part.typed_exports,
                             part.product_write_set, part.api_ids,
                             part.ddl_objects, part.state_machines)
                            for part in partitions)
        owner_material = tuple((item.partition_id, item.slot, item.port_id,
                                item.owner_component_id, item.version,
                                item.schema_sha256, item.readiness_receipt_sha256,
                                item.ready)
                               for item in owner_ports)
        owner_fingerprint = canonical_sha256(owner_material)
        route_fingerprint = canonical_sha256(route_identities)
        return (
            canonical_sha256(partition_fingerprints),
            canonical_sha256((SPEC_ZIP_SHA256, module_completion_sha256, all_hashes)),
            canonical_sha256(assignments),
            owner_fingerprint,
            canonical_sha256({"event_repository_atomic": event_repository_atomic}),
            canonical_sha256({"secrets_resolved": secrets_resolved,
                              "authorization": authorization_sha256}),
            canonical_sha256({"authorization": authorization_sha256,
                              "module_completion": module_completion_sha256,
                              "migration_authorized": migration_authorized}),
            canonical_sha256({"active_invocation_count": active_invocation_count}),
            canonical_sha256({"required_owners_available": required_owners_available,
                              "owner_port_fingerprint": owner_fingerprint}),
            route_fingerprint,
            canonical_sha256({"state": "READY", "route_fingerprint": route_fingerprint,
                              "owner_port_fingerprint": owner_fingerprint}),
        )

    @staticmethod
    def _build_gate_receipts(evidence_hashes: tuple[str, ...]) -> tuple[F5SerialGateReceipt, ...]:
        if type(evidence_hashes) is not tuple or len(evidence_hashes) != len(SERIAL_ORDER):
            raise F5CompositionError("serial evidence set is incomplete")
        previous = "0" * 64
        values: list[F5SerialGateReceipt] = []
        for number, (step, evidence_hash) in enumerate(zip(SERIAL_ORDER, evidence_hashes), 1):
            material = {"step_number": number, "step_text": step,
                        "previous_receipt_sha256": previous,
                        "evidence_sha256": _sha(evidence_hash, "evidence_sha256")}
            receipt = F5SerialGateReceipt(number, step, previous, evidence_hash,
                                          canonical_sha256(material))
            values.append(receipt)
            previous = receipt.receipt_sha256
        return tuple(values)

    @staticmethod
    def _write_paths_overlap(paths: list[str]) -> bool:
        normalized = []
        for value in paths:
            path = value.replace("\\", "/").removesuffix("/**").rstrip("/")
            if not path:
                return True
            normalized.append(path)
        for index, left in enumerate(normalized):
            for right in normalized[index + 1:]:
                if left == right or left.startswith(right + "/") or right.startswith(left + "/"):
                    return True
        return False

    def bind(self, request: F5CompositionRequest, *,
             routes: tuple[object, ...]) -> tuple[
            F5BindingDecision, F5CompositionManifest | None, F5ReadinessProjection]:
        reasons: list[str] = []
        try:
            route_identities = self.route_identities(routes)
            route_fingerprint = canonical_sha256(route_identities)
        except F5CompositionError:
            route_identities = ()
            route_fingerprint = canonical_sha256(route_identities)
            reasons.append("write-set/API/DDL/state-machine/symbol overlap")
        if request.authorization_sha256 != AUTHORIZATION_SHA256:
            reasons.append("composition authorization missing or stale")
        if request.module_completion_sha256 != MODULE_COMPLETION_SHA256:
            reasons.append("manifest/export/trace/postimage/readiness hash mismatch")
        if route_fingerprint != EXPECTED_ROUTE_FINGERPRINT:
            reasons.append("write-set/API/DDL/state-machine/symbol overlap")
        if not request.secrets_resolved:
            reasons.append("unresolved secret reference")
        if request.migration_authorized:
            reasons.append("unapproved migration")
        if request.active_invocation_count:
            reasons.append("active invocation not drained")
        if not request.event_repository_atomic:
            reasons.append("event/repository atomic boundary unavailable")
        if not request.required_owners_available:
            reasons.append("budget/process/artifact/effect/cancel/completion owner unavailable")

        write_paths = [path for part in request.partitions for path in part.product_write_set]
        exports = [symbol for part in request.partitions for symbol in part.typed_exports]
        assigned_apis = [api for part in request.partitions for api in part.api_ids]
        ddl = [value for part in request.partitions for value in part.ddl_objects]
        states = [value for part in request.partitions for value in part.state_machines]
        if (self._write_paths_overlap(write_paths) or
                any(len(values) != len(set(values)) for values in
                    (exports, assigned_apis, ddl, states))):
            reasons.append("write-set/API/DDL/state-machine/symbol overlap")

        partition_fingerprints = tuple(
            (part.partition_id, canonical_sha256(part.fingerprint_material()))
            for part in request.partitions)
        if any(fingerprint != EXPECTED_PARTITION_FINGERPRINTS[partition]
               for partition, fingerprint in partition_fingerprints):
            reasons.append("manifest/export/trace/postimage/readiness hash mismatch")
        owner_material = tuple((item.partition_id, item.slot, item.port_id,
                                item.owner_component_id, item.version,
                                item.schema_sha256, item.readiness_receipt_sha256,
                                item.ready)
                               for item in request.owner_ports)
        owner_fingerprint = canonical_sha256(owner_material)
        if owner_material != EXPECTED_OWNER_PORTS or owner_fingerprint != EXPECTED_OWNER_PORT_FINGERPRINT:
            reasons.append("missing or ambiguous CMP owner port")
        expected_gate_evidence = self.gate_evidence(
            partitions=request.partitions, owner_ports=request.owner_ports,
            route_identities=route_identities,
            authorization_sha256=request.authorization_sha256,
            module_completion_sha256=request.module_completion_sha256,
            secrets_resolved=request.secrets_resolved,
            migration_authorized=request.migration_authorized,
            active_invocation_count=request.active_invocation_count,
            event_repository_atomic=request.event_repository_atomic,
            required_owners_available=request.required_owners_available)
        gate_receipts = self._build_gate_receipts(expected_gate_evidence)
        final_gate_receipt_sha256 = gate_receipts[-1].receipt_sha256
        state = "NOT_READY" if reasons else "READY"
        decision_material = {
            "state": state, "reasons": tuple(reasons),
            "partition_fingerprints": partition_fingerprints,
            "owner_port_fingerprint": owner_fingerprint,
            "route_fingerprint": route_fingerprint,
            "final_gate_receipt_sha256": final_gate_receipt_sha256,
            "authorization_sha256": request.authorization_sha256,
        }
        decision = F5BindingDecision(
            state, tuple(reasons), partition_fingerprints, owner_fingerprint,
            route_fingerprint, final_gate_receipt_sha256,
            request.authorization_sha256, canonical_sha256(decision_material))
        if reasons:
            return decision, None, F5ReadinessProjection(
                "NOT_READY", decision.decision_sha256, None, 0, 0, 0, 0, 0)

        manifest_material = {
            "spec_version": SPEC_VERSION, "spec_zip_sha256": SPEC_ZIP_SHA256,
            "authorization_sha256": request.authorization_sha256,
            "module_completion_sha256": request.module_completion_sha256,
            "partition_fingerprints": partition_fingerprints,
            "owner_port_fingerprint": owner_fingerprint, "api_ids": API_IDS,
            "route_fingerprint": route_fingerprint,
            "final_gate_receipt_sha256": final_gate_receipt_sha256,
            "serial_order": SERIAL_ORDER,
            "fail_closed_conditions": FAIL_CLOSED_CONDITIONS,
        }
        manifest = F5CompositionManifest(
            SPEC_VERSION, SPEC_ZIP_SHA256, request.authorization_sha256,
            request.module_completion_sha256, partition_fingerprints,
            owner_fingerprint, route_fingerprint, final_gate_receipt_sha256,
            API_IDS, SERIAL_ORDER, FAIL_CLOSED_CONDITIONS,
            canonical_sha256(manifest_material))
        projection = F5ReadinessProjection(
            "READY", decision.decision_sha256, manifest.manifest_sha256,
            len(API_IDS), 0, 0, 0, 0)
        return decision, manifest, projection


__all__ = ["F5CompositionManifest", "F5BindingDecision", "F5ReadinessProjection"]
