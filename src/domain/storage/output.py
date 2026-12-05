"""Recursively closed structured-output validation and polishing."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
import hashlib
import json
import math
from typing import Any

from .errors import StorageConflict, StoragePermissionDenied, StorageValidationError
from .model import (
    MAX_SIGNED_64,
    OwnerScope,
    StorageIdentity,
    exact_digest,
    exact_int,
    exact_string,
    exact_time,
)


FACT_FIELDS = frozenset({"claims", "numbers", "paths", "permissions", "completion_state"})
TOP_LEVEL_FIELDS = FACT_FIELDS | {"presentation"}
MAX_FACTS_PER_KIND = 200
MAX_TEXT = 200_000
MAX_SHORT_TEXT = 4000


def _exact_object(value: Any, fields: frozenset[str], name: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != fields:
        raise StorageValidationError(f"{name} must be a closed object")
    return value


def _exact_list(value: Any, name: str, *, nonempty: bool = True) -> list[Any]:
    if (type(value) is not list or len(value) > MAX_FACTS_PER_KIND
            or nonempty and not value):
        raise StorageValidationError(f"{name} must be an exact bounded list")
    return value


def _text(value: Any, name: str, maximum: int = MAX_SHORT_TEXT) -> str:
    if type(value) is not str or not value or len(value) > maximum:
        raise StorageValidationError(f"{name} must be exact bounded text")
    return value


def validate_presentation(value: Any) -> dict[str, str]:
    item = _exact_object(value, frozenset({"text", "style"}), "presentation")
    return {"text": _text(item["text"], "presentation.text", MAX_TEXT),
            "style": _text(item["style"], "presentation.style", 80)}


def validate_structured_payload(payload: Any, owner_scope: OwnerScope) -> dict[str, Any]:
    if type(owner_scope) is not OwnerScope:
        raise StorageValidationError("owner_scope must be exact")
    if type(payload) is not dict or not FACT_FIELDS.issubset(payload) or set(payload) - TOP_LEVEL_FIELDS:
        raise StorageValidationError("structured output must be a closed object")
    normalized: dict[str, Any] = {}
    seen: set[str] = set()

    claims: list[dict[str, Any]] = []
    for raw in _exact_list(payload["claims"], "claims"):
        item = _exact_object(raw, frozenset({"id", "content", "structure"}), "claim")
        fact_id = exact_string(item["id"], "claim.id")
        if fact_id in seen:
            raise StorageValidationError("fact ids must be globally unique")
        seen.add(fact_id)
        structure = _exact_object(item["structure"],
                                  frozenset({"kind", "subject", "predicate"}),
                                  "claim.structure")
        claims.append({
            "id": fact_id,
            "content": _text(item["content"], "claim.content", MAX_TEXT),
            "structure": {name: _text(structure[name], f"claim.structure.{name}", 200)
                          for name in ("kind", "subject", "predicate")},
        })
    normalized["claims"] = claims

    numbers: list[dict[str, Any]] = []
    for raw in _exact_list(payload["numbers"], "numbers"):
        item = _exact_object(raw, frozenset({"id", "type", "value", "sign", "precision", "unit"}),
                             "number")
        fact_id = exact_string(item["id"], "number.id")
        if fact_id in seen:
            raise StorageValidationError("fact ids must be globally unique")
        seen.add(fact_id)
        number_type = item["type"]
        if type(number_type) is not str or number_type not in {"integer", "decimal"}:
            raise StorageValidationError("number.type is invalid")
        value = item["value"]
        if (number_type == "integer" and type(value) is not int
                or number_type == "decimal" and type(value) not in {int, float}
                or type(value) is float and not math.isfinite(value)):
            raise StorageValidationError("number.value has an undeclared type")
        if type(value) is int and not -MAX_SIGNED_64 <= value <= MAX_SIGNED_64:
            raise StorageValidationError("number.value is outside signed-64 bounds")
        sign = item["sign"]
        expected_sign = "zero" if value == 0 else "positive" if value > 0 else "negative"
        if type(sign) is not str or sign != expected_sign:
            raise StorageValidationError("number.sign does not match its value")
        precision = exact_int(item["precision"], "number.precision", maximum=18)
        numbers.append({"id": fact_id, "type": number_type, "value": value,
                        "sign": sign, "precision": precision,
                        "unit": _text(item["unit"], "number.unit", 80)})
    normalized["numbers"] = numbers

    paths: list[dict[str, str]] = []
    for raw in _exact_list(payload["paths"], "paths"):
        item = _exact_object(raw, frozenset({"id", "path", "path_kind", "normalized"}), "path")
        fact_id = exact_string(item["id"], "path.id")
        if fact_id in seen:
            raise StorageValidationError("fact ids must be globally unique")
        seen.add(fact_id)
        kind = item["path_kind"]
        if type(kind) is not str or kind not in {"absolute", "relative"}:
            raise StorageValidationError("path.path_kind is invalid")
        paths.append({"id": fact_id, "path": _text(item["path"], "path.path", 4000),
                      "path_kind": kind,
                      "normalized": _text(item["normalized"], "path.normalized", 4000)})
    normalized["paths"] = paths

    permissions = _exact_object(
        payload["permissions"],
        frozenset({"owner_scope", "effective_scope", "capabilities", "permission_set"}),
        "permissions",
    )
    if permissions["owner_scope"] != owner_scope.value:
        raise StoragePermissionDenied()
    effective = OwnerScope(exact_string(permissions["effective_scope"], "effective_scope"))
    if not owner_scope.contains(effective):
        raise StoragePermissionDenied()
    normalized_permissions: dict[str, Any] = {
        "owner_scope": owner_scope.value,
        "effective_scope": effective.value,
    }
    for name in ("capabilities", "permission_set"):
        values = _exact_list(permissions[name], f"permissions.{name}", nonempty=False)
        if any(type(item) is not str or not item or len(item) > 120 for item in values):
            raise StorageValidationError(f"permissions.{name} contains an invalid value")
        if len(values) != len(set(values)):
            raise StorageValidationError(f"permissions.{name} contains duplicates")
        normalized_permissions[name] = list(values)
    normalized["permissions"] = normalized_permissions

    completion = _exact_object(
        payload["completion_state"],
        frozenset({"state", "terminal_receipt_id", "terminal_kind"}),
        "completion_state",
    )
    state = completion["state"]
    if type(state) is not str or state not in {"completed", "failed", "canceled"}:
        raise StorageValidationError("completion_state.state must be terminal")
    normalized["completion_state"] = {
        "state": state,
        "terminal_receipt_id": exact_string(completion["terminal_receipt_id"],
                                             "terminal_receipt_id"),
        "terminal_kind": exact_string(completion["terminal_kind"], "terminal_kind"),
    }
    if "presentation" in payload:
        normalized["presentation"] = validate_presentation(payload["presentation"])
    return deepcopy(normalized)


def canonical_facts_json(payload: dict[str, Any]) -> str:
    facts = {key: payload[key] for key in sorted(FACT_FIELDS)}
    return json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def typed_facts_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_facts_json(payload).encode("utf-8")).hexdigest()


class OutputState(str, Enum):
    VALIDATED = "validated"
    POLISHED = "polished"


@dataclass(frozen=True, slots=True)
class StructuredOutputRecord:
    identity: StorageIdentity
    output_id: str
    operation_id: str
    version: int
    activation_epoch: int
    fencing_token: int
    state: OutputState
    pre_payload_json: str
    post_payload_json: str | None
    pre_typed_hash: str
    post_typed_hash: str | None
    created_at: datetime
    polished_at: datetime | None = None

    def __post_init__(self) -> None:
        if type(self.identity) is not StorageIdentity:
            raise StorageValidationError("output identity must be exact")
        exact_string(self.output_id, "output_id")
        exact_string(self.operation_id, "operation_id")
        if self.output_id != self.identity.resource_id:
            raise StorageValidationError("output identity is inconsistent")
        exact_int(self.version, "version", minimum=1)
        exact_int(self.activation_epoch, "activation_epoch", minimum=1)
        exact_int(self.fencing_token, "fencing_token", minimum=1)
        if type(self.state) is not OutputState:
            raise StorageValidationError("output state must be exact")
        if type(self.pre_payload_json) is not str or len(self.pre_payload_json) > 1_000_000:
            raise StorageValidationError("pre payload JSON is invalid")
        if self.post_payload_json is not None and (type(self.post_payload_json) is not str
                                                   or len(self.post_payload_json) > 1_000_000):
            raise StorageValidationError("post payload JSON is invalid")
        exact_digest(self.pre_typed_hash, "pre_typed_hash")
        if self.post_typed_hash is not None:
            exact_digest(self.post_typed_hash, "post_typed_hash")
        exact_time(self.created_at, "created_at")
        if self.polished_at is not None:
            exact_time(self.polished_at, "polished_at")
        if self.state is OutputState.POLISHED and (self.post_payload_json is None
                                                   or self.post_typed_hash is None
                                                   or self.polished_at is None):
            raise StorageValidationError("polished output requires complete facts")

    def polish(self, presentation: dict[str, str], *, expected_version: int,
               expected_activation_epoch: int, fencing_token: int,
               now: datetime) -> StructuredOutputRecord:
        if (type(expected_version) is not int or type(expected_activation_epoch) is not int
                or type(fencing_token) is not int or expected_version != self.version
                or expected_activation_epoch != self.activation_epoch
                or fencing_token != self.fencing_token):
            raise StorageConflict()
        if self.state is not OutputState.VALIDATED:
            raise StorageConflict("Output has already been polished")
        clean_presentation = validate_presentation(presentation)
        payload = json.loads(self.pre_payload_json)
        payload["presentation"] = clean_presentation
        post_json = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False)
        post_hash = typed_facts_hash(payload)
        if post_hash != self.pre_typed_hash:
            raise StorageConflict("Polishing changed authoritative facts")
        instant = exact_time(now, "now")
        return replace(self, version=self.version + 1,
                       fencing_token=self.fencing_token + 1,
                       state=OutputState.POLISHED,
                       post_payload_json=post_json,
                       post_typed_hash=post_hash, polished_at=instant)


def new_structured_output(identity: StorageIdentity, operation_id: str,
                          payload: dict[str, Any], now: datetime) -> StructuredOutputRecord:
    clean = validate_structured_payload(payload, identity.owner_scope)
    wire = json.dumps(clean, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
    return StructuredOutputRecord(
        identity, identity.resource_id, operation_id, 1, 1, 1,
        OutputState.VALIDATED, wire, None, typed_facts_hash(clean), None,
        exact_time(now, "now"), None,
    )
