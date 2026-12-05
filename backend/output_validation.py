"""Closed, idempotent structured-output validation and polishing adapter."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import uuid
from typing import Any

from src.domain.storage import (
    OwnerScope,
    StorageError,
    StoragePermissionDenied,
    StorageValidationError,
    typed_facts_hash,
    validate_presentation,
    validate_structured_payload as validate_closed_payload,
)

from .domain import DomainFault, Principal, Store, utc_now


REQUIRED_FACT_FIELDS = frozenset({"claims", "numbers", "paths", "permissions", "completion_state"})


def _fault(error: StorageError) -> DomainFault:
    status = 403 if isinstance(error, StoragePermissionDenied) else 422
    return DomainFault(status, error.code, error.category, error.message)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def canonical_typed_hash(payload: dict[str, Any]) -> str:
    try:
        if type(payload) is not dict or type(payload.get("permissions")) is not dict:
            raise StorageValidationError("permissions must be a closed object")
        owner = payload["permissions"].get("owner_scope")
        clean = validate_closed_payload(payload, OwnerScope(owner))
    except StorageError as exc:
        raise _fault(exc) from exc
    return typed_facts_hash(clean)


def validate_structured_payload(principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
    if type(payload) is not dict:
        raise DomainFault(422, "OUTPUT_FACTS_INVALID", "validation",
                          "Structured output must be a closed object")
    try:
        return validate_closed_payload(payload, OwnerScope(principal.owner_scope))
    except StorageError as exc:
        raise _fault(exc) from exc


def _idempotency_key(value: str | None, request_hash: str) -> str:
    if value is None:
        return f"output-auto:{request_hash}"
    if type(value) is not str or not 8 <= len(value) <= 200:
        raise DomainFault(422, "IDEMPOTENCY_KEY_INVALID", "validation",
                          "Idempotency key is outside its declared bounds")
    return value


def _request_id(value: str | None) -> str:
    if value is None:
        return str(uuid.uuid4())
    if type(value) is not str:
        raise DomainFault(422, "REQUEST_ID_INVALID", "validation", "Request id must be a UUID")
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise DomainFault(422, "REQUEST_ID_INVALID", "validation", "Request id must be a UUID") from None
    if str(parsed) != value.lower():
        raise DomainFault(422, "REQUEST_ID_INVALID", "validation", "Request id must be canonical")
    return value.lower()


class OutputValidationPort:
    """Compatibility adapter until shared HTTP/domain hubs consume CMP-11 ports."""

    def __init__(self, store: Store):
        if store is None:
            raise TypeError("store is required")
        self.store = store

    @staticmethod
    def _existing(connection, principal: Principal, key: str,
                  request_hash: str) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT i.request_hash,o.owner_scope,o.result_json FROM idempotency i "
            "JOIN operations o ON o.handle_id=i.handle_id "
            "WHERE i.principal_id=? AND i.key=?",
            (principal.principal_id, key),
        ).fetchone()
        if row is None:
            return None
        if row["owner_scope"] != principal.owner_scope or row["request_hash"] != request_hash:
            raise DomainFault(409, "IDEMPOTENCY_CONFLICT", "conflict",
                              "Idempotency key is bound to another request")
        if not row["result_json"]:
            raise DomainFault(409, "IDEMPOTENCY_INCOMPLETE", "conflict",
                              "Idempotency decision is incomplete")
        result = json.loads(row["result_json"])
        if type(result) is not dict:
            raise DomainFault(500, "IDEMPOTENCY_CORRUPT", "storage",
                              "Stored idempotency response is invalid")
        return result

    def validate(self, principal: Principal, payload: dict[str, Any], *,
                 idempotency_key: str | None = None,
                 request_id: str | None = None) -> dict[str, Any]:
        clean = validate_structured_payload(principal, payload)
        request_wire = _canonical_json(clean)
        payload_hash = hashlib.sha256(request_wire.encode("utf-8")).hexdigest()
        request_identity = (_request_id(request_id) if request_id is not None
                            else str(uuid.UUID(payload_hash[:32])))
        request_hash = hashlib.sha256(
            f"output.validate\0{request_identity}\0{request_wire}".encode("utf-8")
        ).hexdigest()
        key = _idempotency_key(idempotency_key, request_hash)
        identity_hash = hashlib.sha256(
            f"{principal.principal_id}\0{key}\0{request_hash}".encode("utf-8")
        ).hexdigest()
        output_id = f"output-{identity_hash[:32]}"
        operation_id = f"operation-{identity_hash[32:]}"
        created_at = utc_now()
        typed_hash = typed_facts_hash(clean)
        receipt = {
            "receipt_type": "output.validation",
            "output_id": output_id,
            "operation_id": operation_id,
            "owner_scope": principal.owner_scope,
            "valid": True,
            "pre_typed_hash": typed_hash,
            "required_fields": sorted(REQUIRED_FACT_FIELDS),
            "validated_at": created_at,
        }
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = self._existing(connection, principal, key, request_hash)
            if existing is not None:
                connection.rollback()
                return existing
            connection.execute(
                "INSERT INTO operations(handle_id,owner_scope,kind,status,status_url,result_json,error_json,"
                "conversation_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (operation_id, principal.owner_scope, "output-validation", "completed",
                 f"/api/operations/{operation_id}", None, None, None, created_at, created_at),
            )
            connection.execute("INSERT INTO operation_events VALUES(?,?,?,?,?)", (
                operation_id, 1, "done",
                _canonical_json({"output_id": output_id, "status": "validated"}), created_at,
            ))
            connection.execute(
                "INSERT INTO output_validations(output_id,operation_id,owner_scope,status,pre_payload_json,"
                "post_payload_json,validation_receipt_json,polish_receipt_json,pre_typed_hash,post_typed_hash,"
                "created_at,polished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (output_id, operation_id, principal.owner_scope, "VALIDATED", request_wire, None,
                 _canonical_json(receipt), None, typed_hash, None, created_at, None),
            )
            event_id = self.store._append_event(
                connection, f"output:{output_id}", "output.validation.accepted",
                principal.principal_id,
                {"output_id": output_id, "operation_id": operation_id,
                 "owner_scope": principal.owner_scope, "pre_typed_hash": typed_hash,
                 "request_id": request_identity},
                correlation_id=request_identity,
            )
            result = {"output_id": output_id, "operation_id": operation_id,
                      "status": "validated", "pre_payload": deepcopy(clean),
                      "validation_receipt": receipt, "validation_event_id": event_id}
            response_wire = _canonical_json(result)
            connection.execute(
                "UPDATE operations SET result_json=? WHERE handle_id=?",
                (response_wire, operation_id),
            )
            connection.execute(
                "INSERT INTO idempotency(principal_id,key,request_hash,handle_id) VALUES(?,?,?,?)",
                (principal.principal_id, key, request_hash, operation_id),
            )
            connection.commit()
        return result

    def polish(self, principal: Principal, output_id: str, body: dict[str, Any], *,
               idempotency_key: str | None = None,
               request_id: str | None = None) -> dict[str, Any]:
        if type(output_id) is not str or not output_id or len(output_id) > 200:
            raise DomainFault(422, "OUTPUT_ID_INVALID", "validation", "Output id is invalid")
        if type(body) is not dict or set(body) != {"presentation"}:
            raise DomainFault(422, "OUTPUT_PRESENTATION_INVALID", "validation",
                              "Polishing input must be a closed presentation object")
        try:
            presentation = validate_presentation(body["presentation"])
        except StorageError as exc:
            raise _fault(exc) from exc
        presentation_wire = _canonical_json(presentation)
        presentation_identity = hashlib.sha256(
            f"{output_id}\0{presentation_wire}".encode("utf-8")
        ).hexdigest()
        request_identity = (_request_id(request_id) if request_id is not None
                            else str(uuid.UUID(presentation_identity[:32])))
        request_hash = hashlib.sha256(
            f"output.polish\0{request_identity}\0{output_id}\0{presentation_wire}".encode("utf-8")
        ).hexdigest()
        key = _idempotency_key(idempotency_key, request_hash)
        identity_hash = hashlib.sha256(
            f"{principal.principal_id}\0{key}\0{request_hash}".encode("utf-8")
        ).hexdigest()
        polish_operation_id = f"operation-{identity_hash}"
        polished_at = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = self._existing(connection, principal, key, request_hash)
            if existing is not None:
                connection.rollback()
                return existing
            row = connection.execute(
                "SELECT * FROM output_validations WHERE output_id=? AND owner_scope=?",
                (output_id, principal.owner_scope),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise DomainFault(404, "OUTPUT_NOT_FOUND", "output", "Output validation was not found")
            if row["status"] != "VALIDATED":
                connection.rollback()
                raise DomainFault(409, "OUTPUT_STATE_CONFLICT", "conflict",
                                  "Only a validated output can be polished")
            pre_payload = json.loads(row["pre_payload_json"])
            post_payload = deepcopy(pre_payload)
            post_payload["presentation"] = presentation
            post_hash = typed_facts_hash(post_payload)
            if post_hash != row["pre_typed_hash"]:
                connection.rollback()
                raise DomainFault(409, "OUTPUT_FACTS_CHANGED", "conflict",
                                  "Polishing changed authoritative facts")
            receipt = {
                "receipt_type": "output.polishing", "output_id": output_id,
                "operation_id": polish_operation_id, "owner_scope": principal.owner_scope,
                "pre_typed_hash": row["pre_typed_hash"], "post_typed_hash": post_hash,
                "structured_facts_preserved": True,
                "allowed_changed_fields": ["presentation"], "polished_at": polished_at,
            }
            result = {"output_id": output_id, "operation_id": polish_operation_id,
                      "status": "polished", "structured_payload": post_payload,
                      "polish_receipt": receipt}
            connection.execute(
                "INSERT INTO operations(handle_id,owner_scope,kind,status,status_url,result_json,error_json,"
                "conversation_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (polish_operation_id, principal.owner_scope, "output-polishing", "completed",
                 f"/api/operations/{polish_operation_id}", None, None, None,
                 polished_at, polished_at),
            )
            connection.execute(
                "UPDATE output_validations SET status='POLISHED',post_payload_json=?,polish_receipt_json=?,"
                "post_typed_hash=?,polished_at=? WHERE output_id=? AND status='VALIDATED'",
                (_canonical_json(post_payload), _canonical_json(receipt), post_hash,
                 polished_at, output_id),
            )
            event_id = self.store._append_event(
                connection, f"output:{output_id}", "output.polished", principal.principal_id,
                {"output_id": output_id, "operation_id": polish_operation_id,
                 "owner_scope": principal.owner_scope, "post_typed_hash": post_hash,
                 "request_id": request_identity},
                correlation_id=request_identity,
            )
            result["polish_event_id"] = event_id
            response_wire = _canonical_json(result)
            connection.execute(
                "UPDATE operations SET result_json=? WHERE handle_id=?",
                (response_wire, polish_operation_id),
            )
            connection.execute("INSERT INTO operation_events VALUES(?,?,?,?,?)", (
                polish_operation_id, 1, "done",
                _canonical_json({"output_id": output_id, "status": "polished"}), polished_at,
            ))
            connection.execute(
                "INSERT INTO idempotency(principal_id,key,request_hash,handle_id) VALUES(?,?,?,?)",
                (principal.principal_id, key, request_hash, polish_operation_id),
            )
            connection.commit()
        return result

    def get(self, principal: Principal, output_id: str) -> dict[str, Any]:
        if type(output_id) is not str or not output_id or len(output_id) > 200:
            raise DomainFault(422, "OUTPUT_ID_INVALID", "validation", "Output id is invalid")
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT * FROM output_validations WHERE output_id=? AND owner_scope=?",
                (output_id, principal.owner_scope),
            ).fetchone()
        if row is None:
            raise DomainFault(404, "OUTPUT_NOT_FOUND", "output", "Output validation was not found")
        return {
            "output_id": output_id, "operation_id": row["operation_id"],
            "status": str(row["status"]).lower(),
            "structured_payload": json.loads(row["post_payload_json"] or row["pre_payload_json"]),
            "validation_receipt": json.loads(row["validation_receipt_json"]),
            "polish_receipt": json.loads(row["polish_receipt_json"])
            if row["polish_receipt_json"] else None,
        }
