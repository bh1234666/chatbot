"""Authoritative closed HTTP registry derived from pinned specification 5.0.0."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from .generated_closed_contracts import (
    GENERATED_PAYLOAD_SHA256,
    SOURCE_RUNTIME_CONTRACTS_SHA256,
    load_generated_closed_contracts,
)
from .generated_v5_contracts import load_generated_v5_contracts
from .runtime_readback import declare_runtime_readback
from .artifact_readback import declare_artifact_readback
from .retrieval_readback import declare_retrieval_readback
from .native_generic_contracts import native_generic_contracts, CONTRACT_REVISION
from .retrieval_domain_contract import retrieval_domain_contract
from .retrieval_permissions_contract import retrieval_permissions_contracts
from .generic_lifecycle_contracts import lifecycle_contracts


PUBLIC_ROUTE_COUNT = 332
# Computed from the exact merged product-owned contract payload below.
PUBLIC_ROUTE_SHA256 = "66F1FEF6AA9208983710703DD8DEC2EDC302ECD7CA7BF6E9E8322A9750DF9985"
RUNTIME_CONTRACTS_SHA256 = SOURCE_RUNTIME_CONTRACTS_SHA256


class ClosedRouteRegistryError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ClosedHTTPContract:
    contract_id: str
    method: str
    path: str
    permission: str
    request: Mapping[str, Any]
    response_status: int
    response_content_type: str
    response_schema: Mapping[str, Any]
    errors: frozenset[tuple[int, str]]
    error_schemas: Mapping[tuple[int, str], Mapping[str, Any]]
    transaction: str
    semantics: str
    path_pattern: re.Pattern[str]


def route_inventory_hash(routes: Iterable[tuple[str, str]]) -> str:
    ordered = tuple(sorted((method.upper(), path) for method, path in routes))
    if len(ordered) != len(set(ordered)):
        raise ClosedRouteRegistryError("public method/path inventory contains duplicates")
    material = "\n".join(f"{method} {path}" for method, path in ordered)
    return hashlib.sha256(material.encode("utf-8")).hexdigest().upper()


def verify_closed_public_routes(routes: Iterable[tuple[str, str]]) -> None:
    ordered = tuple(routes)
    if len(ordered) != PUBLIC_ROUTE_COUNT:
        raise ClosedRouteRegistryError(
            f"expected {PUBLIC_ROUTE_COUNT} public routes, observed {len(ordered)}"
        )
    observed = route_inventory_hash(ordered)
    if observed != PUBLIC_ROUTE_SHA256:
            raise ClosedRouteRegistryError("public method/path inventory differs from specification 5.0.0")


def _path_pattern(path: str) -> re.Pattern[str]:
    cursor = 0
    parts = ["^"]
    for match in re.finditer(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", path):
        parts.append(re.escape(path[cursor:match.start()]))
        parts.append(f"(?P<{match.group(1)}>[^/]+)")
        cursor = match.end()
    parts.append(re.escape(path[cursor:]))
    parts.append("$")
    return re.compile("".join(parts))


class ClosedHTTPContractRegistry:
    """Exact product-owned contract registry; every public API resolves here."""

    def __init__(self, document: Mapping[str, Any]) -> None:
        if document.get("public_api_count") != PUBLIC_ROUTE_COUNT:
            raise ClosedRouteRegistryError("specification public_api_count is not current")
        rows = document.get("public_api")
        if type(rows) is not list or len(rows) != PUBLIC_ROUTE_COUNT:
            raise ClosedRouteRegistryError("specification public_api registry is incomplete")
        contracts: list[ClosedHTTPContract] = []
        for row in rows:
            response = row["response"]
            contracts.append(ClosedHTTPContract(
                contract_id=row["contract_id"], method=row["method"].upper(), path=row["path"],
                permission=row["permission"], request=MappingProxyType(dict(row["request"])),
                response_status=int(response["status"]),
                response_content_type=str(response["content_type"]).lower(),
                response_schema=MappingProxyType(dict(response.get("schema") or {})),
                errors=frozenset((int(item["status"]), str(item["code"])) for item in row["errors"]),
                error_schemas=MappingProxyType({
                    (int(item["status"]), str(item["code"])):
                    MappingProxyType(dict(item.get("schema") or document["error_envelope"]))
                    for item in row["errors"]}),
                transaction=str(row["transaction"]), semantics=str(row["semantics"]),
                path_pattern=_path_pattern(row["path"]),
            ))
        identities = {item.contract_id for item in contracts}
        keys = {(item.method, item.path) for item in contracts}
        if len(identities) != PUBLIC_ROUTE_COUNT or len(keys) != PUBLIC_ROUTE_COUNT:
            raise ClosedRouteRegistryError("contract identity or method/path is duplicated")
        verify_closed_public_routes(keys)
        self._contracts = tuple(contracts)
        self._by_key = MappingProxyType({(item.method, item.path): item for item in contracts})
        self._error_schema = MappingProxyType(dict(document["error_envelope"]))
        self._protocol = MappingProxyType(dict(document["protocol"]))

    @property
    def contracts(self) -> tuple[ClosedHTTPContract, ...]:
        return self._contracts

    @property
    def error_schema(self) -> Mapping[str, Any]:
        return self._error_schema

    @property
    def protocol(self) -> Mapping[str, Any]:
        return self._protocol

    def by_route(self, method: str, path_template: str) -> ClosedHTTPContract:
        try:
            return self._by_key[(method.upper(), path_template)]
        except KeyError as exc:
            raise ClosedRouteRegistryError("public route has no declared HTTP contract") from exc

    def match(self, method: str, path: str) -> tuple[ClosedHTTPContract, Mapping[str, str]] | None:
        upper = method.upper()
        for contract in self._contracts:
            if contract.method != upper:
                continue
            matched = contract.path_pattern.fullmatch(path)
            if matched is not None:
                return contract, MappingProxyType(matched.groupdict())
        return None


def load_closed_http_contract_registry() -> ClosedHTTPContractRegistry:
    try:
        document = load_generated_closed_contracts()
        v5 = load_generated_v5_contracts()
        document = dict(document)
        v5_rows = list(v5["public_api"])
        for row in v5_rows:
            body = row["request"].get("body")
            if body is not None and "schema" in body:
                body["content_type"] = "application/json"
        command_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["request_id", "input"],
            "properties": {
                "request_id": {"type": "string", "format": "uuid"},
                "expected_version": {"type": "integer", "minimum": 0},
                "input": {"type": "object", "maxProperties": 12},
            },
        }
        read_request = {"headers": [{"name": "X-Contract-Version", "required": True,
                         "schema": {"const": "1.0"}}], "path": [], "query": [], "body": None,
                        "additional_headers": False, "additional_path_parameters": False,
                        "additional_query_parameters": False}
        write_request = {**read_request, "body": {"content_type": "application/json",
                                                   "schema": command_schema}}
        grant_path = [{"name": "grant_id", "required": True,
                       "schema": {"type": "string", "minLength": 1, "maxLength": 200}}]
        common_errors = [{"status": status, "code": code} for status, code in (
            (401, "AUTH_REQUIRED"), (403, "FORBIDDEN"), (404, "NOT_FOUND"),
            (409, "VERSION_CONFLICT"), (409, "IDEMPOTENCY_CONFLICT"),
            (422, "VALIDATION_ERROR"), (503, "DEPENDENCY_UNAVAILABLE"))]
        def grant_contract(contract_id: str, method: str, path: str, *, write: bool,
                           path_parameters: bool = False, status: int = 200) -> dict[str, Any]:
            request = dict(write_request if write else read_request)
            if path_parameters:
                request["path"] = grant_path
            return {"contract_id": contract_id, "method": method, "path": path,
                    "permission": "QQ_MANAGE", "request": request,
                    "response": {"status": status, "content_type": "application/json",
                                 "schema": {"type": "object"}},
                    "errors": common_errors, "transaction": "Owner-scoped audited SQLite transaction",
                    "semantics": "Manage explicit finite QQ recipient authority"}
        grant_rows = [
            grant_contract("API-295", "POST", "/api/qq-admin/recipient-grants", write=True, status=202),
            grant_contract("API-296", "GET", "/api/qq-admin/recipient-grants", write=False),
            grant_contract("API-297", "GET", "/api/qq-admin/recipient-grants/{grant_id}",
                           write=False, path_parameters=True),
            grant_contract("API-298", "POST", "/api/qq-admin/recipient-grants/{grant_id}:enable",
                           write=True, path_parameters=True, status=202),
            grant_contract("API-299", "POST", "/api/qq-admin/recipient-grants/{grant_id}:revoke",
                           write=True, path_parameters=True, status=202),
        ]
        diagnostics_request = dict(read_request)
        diagnostics_request["query"] = [
            {"name": "persona_id", "required": True,
             "schema": {"type": "string", "minLength": 1, "maxLength": 200}},
            {"name": "group_id", "required": True,
             "schema": {"type": "string", "pattern": "[0-9]{1,32}"}},
            {"name": "user_id", "required": False,
             "schema": {"type": "string", "pattern": "[0-9]{1,32}"}},
        ]
        social_rows = [
            {**grant_contract("API-300", "GET", "/api/persona-admin/social-state/schema", write=False),
             "semantics": "Read bounded Persona dynamics schema and presets"},
            {**grant_contract("API-301", "POST", "/api/persona-admin/social-state:update",
                              write=True, status=202),
             "semantics": "Apply one bounded evidence-backed social state summary"},
            {**grant_contract("API-302", "GET", "/api/persona-admin/social-state/diagnostics", write=False),
             "request": diagnostics_request,
             "semantics": "Read operator-only exact Persona social diagnostics"},
        ]
        command_headers = [
            {"name": "X-Contract-Version", "required": True,
             "schema": {"const": "1.0"}},
            {"name": "X-CSRF-Token", "required": True,
             "schema": {"type": "string", "minLength": 16}},
            {"name": "Idempotency-Key", "required": True,
             "schema": {"type": "string", "minLength": 8, "maxLength": 200}},
        ]
        resource_response = {
            "type": "object", "additionalProperties": False,
            "required": ["contract_version", "request_id", "data"],
            "properties": {
                "contract_version": {"const": "1.0"},
                "request_id": {"type": "string"},
                "data": {
                    "type": "object", "additionalProperties": False,
                    "required": ["kind", "version", "resource_id", "state", "attributes"],
                    "properties": {
                        "kind": {"type": "string"},
                        "version": {"type": "integer", "minimum": 0},
                        "resource_id": {"type": "string", "minLength": 1},
                        "state": {"type": "string", "minLength": 1},
                        "attributes": {"type": "object"},
                    },
                },
            },
        }
        correction_fields = {
            "persona_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "group_id": {"type": "string", "pattern": "^[0-9]{1,32}$"},
            "archive_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "before_description": {"type": "string", "maxLength": 1200},
            "after_description": {"type": "string", "maxLength": 1200},
            "reason": {"type": "string", "minLength": 1, "maxLength": 600},
            "evidence": {"type": "array", "minItems": 1, "maxItems": 20,
                "items": {"type": "object", "additionalProperties": False,
                    "required": ["ref", "span"], "properties": {
                        "ref": {"type": "string", "minLength": 1, "maxLength": 200},
                        "span": {"type": "string", "minLength": 3, "maxLength": 500}}}},
        }
        correction_row = {
            **grant_contract("API-427", "POST", "/api/persona-admin/evolution:correct", write=True, status=202),
            "permission": "OPERATOR",
            "request": {**write_request, "headers": command_headers,
                "body": {"content_type": "application/json", "schema": {
                    "type": "object", "additionalProperties": False,
                    "required": ["request_id", "expected_version", "input"], "properties": {
                        "request_id": {"type": "string", "format": "uuid"},
                        "expected_version": {"type": "integer", "minimum": 1},
                        "input": {"type": "object", "additionalProperties": False,
                            "required": list(correction_fields), "properties": correction_fields}}}}},
            "response": {"status": 202, "content_type": "application/json", "schema": resource_response},
            "transaction": "Archive owner CAS and append-only source correction history with idempotent receipt",
            "semantics": "Operator corrects existing persona development from verified original evidence without creating an interaction",
        }
        def j06_error(status: int, code: str) -> dict[str, Any]:
            return {"status": status, "code": code}
        j06_rows = [
            {
                "contract_id": "API-314", "method": "DELETE",
                "path": "/api/local/allow-roots/{root_id}", "permission": "OPERATOR",
                "request": {
                    "headers": command_headers,
                    "path": [{"name": "root_id", "required": True,
                              "schema": {"type": "string", "minLength": 1, "maxLength": 200}}],
                    "query": [], "additional_headers": False,
                    "additional_path_parameters": False, "additional_query_parameters": False,
                    "body": {"content_type": "application/json", "schema": {
                        "type": "object", "additionalProperties": False,
                        "required": ["request_id", "input"],
                        "properties": {
                            "request_id": {"type": "string", "format": "uuid"},
                            "input": {"type": "object", "additionalProperties": False,
                                      "required": ["path"],
                                      "properties": {"path": {"type": "string", "minLength": 1,
                                                                  "maxLength": 32768}}},
                        },
                    }},
                },
                "response": {"status": 200, "content_type": "application/json",
                             "schema": resource_response},
                "errors": [
                    j06_error(401, "AUTH_REQUIRED"), j06_error(403, "FORBIDDEN"),
                    j06_error(403, "CSRF_INVALID"), j06_error(403, "ALLOW_ROOT_PROTECTED"),
                    j06_error(404, "ALLOW_ROOT_NOT_SELECTED"),
                    j06_error(409, "ALLOW_ROOT_IDENTITY_MISMATCH"),
                    j06_error(409, "ALLOW_ROOT_IN_USE"),
                    j06_error(422, "VALIDATION_ERROR"),
                    j06_error(422, "ALLOW_ROOT_NOT_SELECTED"),
                    j06_error(503, "DEPENDENCY_UNAVAILABLE"),
                ],
                "transaction": "One owner-scoped atomic allow-root removal transaction",
                "semantics": "Remove only the exact operator-selected root after path/identity and in-use checks",
            },
            {
                "contract_id": "API-315", "method": "POST",
                "path": "/api/approvals/{approval_id}:revoke", "permission": "OPERATOR",
                "request": {
                    "headers": command_headers,
                    "path": [{"name": "approval_id", "required": True,
                              "schema": {"type": "string", "minLength": 1, "maxLength": 200}}],
                    "query": [], "additional_headers": False,
                    "additional_path_parameters": False, "additional_query_parameters": False,
                    "body": {"content_type": "application/json", "schema": {
                        "type": "object", "additionalProperties": False,
                        "required": ["request_id", "expected_version", "input"],
                        "properties": {
                            "request_id": {"type": "string", "format": "uuid"},
                            "expected_version": {"type": "integer", "minimum": 0},
                            "input": {"type": "object", "additionalProperties": False,
                                      "required": ["reason"],
                                      "properties": {"reason": {"type": "string", "minLength": 1,
                                                                    "maxLength": 500}}},
                        },
                    }},
                },
                "response": {"status": 200, "content_type": "application/json",
                             "schema": resource_response},
                "errors": [
                    j06_error(401, "AUTH_REQUIRED"), j06_error(403, "FORBIDDEN"),
                    j06_error(403, "CSRF_INVALID"), j06_error(404, "APPROVAL_NOT_FOUND"),
                    j06_error(409, "VERSION_CONFLICT"), j06_error(409, "APPROVAL_NOT_ACTIVE"),
                    j06_error(422, "VALIDATION_ERROR"),
                    j06_error(422, "APPROVAL_REVOKE_INVALID"),
                    j06_error(503, "DEPENDENCY_UNAVAILABLE"),
                ],
                "transaction": "One owner-scoped atomic approval revocation and authority-fence transaction",
                "semantics": "Revoke the exact approval with CAS; repeated REVOKED commands are idempotent",
            },
        ]
        quiescence_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["contract_version", "request_id", "data"],
            "properties": {
                "contract_version": {"const": "1.0"},
                "request_id": {"type": "string"},
                "data": {
                    "type": "object", "additionalProperties": False,
                    "required": ["kind", "version", "resource_id", "state", "attributes"],
                    "properties": {
                        "kind": {"const": "operation_quiescence"},
                        "version": {"type": "integer", "minimum": 0},
                        "resource_id": {"type": "string", "minLength": 1},
                        "state": {"enum": ["QUIESCENT", "NOT_QUIESCENT"]},
                        "attributes": {
                            "type": "object", "additionalProperties": False,
                            "required": [
                                "handle_id", "operation_status", "checkpoint_id",
                                "checkpoint_stage", "activation_epoch", "captured_at",
                                "quiescent", "active_tool_dispatches", "active_process_count",
                                "active_process_ids", "active_windows_job_handles",
                                "active_provider_requests", "pending_authorizations",
                                "attempt_watermark", "effect_watermark", "interrupt_fence",
                            ],
                            "properties": {
                                "handle_id": {"type": "string", "minLength": 1},
                                "operation_status": {"enum": ["partial", "waiting"]},
                                "checkpoint_id": {"type": "string", "minLength": 1},
                                "checkpoint_stage": {"type": "string", "minLength": 1},
                                "activation_epoch": {"type": "integer", "minimum": 0},
                                "captured_at": {"type": "string", "format": "date-time"},
                                "quiescent": {"type": "boolean"},
                                "active_tool_dispatches": {"type": "integer", "minimum": 0},
                                "active_process_count": {"type": "integer", "minimum": 0},
                                "active_process_ids": {"type": "array", "items": {"type": "integer"}},
                                "active_windows_job_handles": {"type": "array", "items": {"type": "string"}},
                                "active_provider_requests": {"type": "integer", "minimum": 0},
                                "pending_authorizations": {"type": "integer", "minimum": 0},
                                "attempt_watermark": {"type": "integer", "minimum": 0},
                                "effect_watermark": {"type": "integer", "minimum": 0},
                                "interrupt_fence": {
                                    "type": "object", "additionalProperties": False,
                                    "required": ["process_aborted", "provider_requests_canceled",
                                                 "terminated_handles", "terminated_process_ids", "fence_ms"],
                                    "properties": {
                                        "process_aborted": {"type": "boolean"},
                                        "provider_requests_canceled": {"type": "integer", "minimum": 0},
                                        "terminated_handles": {"type": "array", "items": {"type": "string"}},
                                        "terminated_process_ids": {"type": "array", "items": {"type": "integer"}},
                                        "fence_ms": {"type": "integer", "minimum": 0},
                                    },
                                },
                            },
                        },
                    },
                },
            },
        }
        quiescence_row = {
            "contract_id": "API-321", "method": "GET",
            "path": "/api/local/operations/{handle_id}/quiescence",
            "permission": "OPERATOR",
            "request": {
                "headers": read_request["headers"],
                "path": [{"name": "handle_id", "required": True,
                          "schema": {"type": "string", "minLength": 1, "maxLength": 200}}],
                "query": [], "body": None, "additional_headers": False,
                "additional_path_parameters": False, "additional_query_parameters": False,
            },
            "response": {"status": 200, "content_type": "application/json",
                         "schema": quiescence_schema},
            "errors": [
                j06_error(401, "AUTH_REQUIRED"), j06_error(403, "FORBIDDEN"),
                j06_error(404, "OPERATION_NOT_FOUND"),
                j06_error(409, "OPERATION_NOT_PAUSED"),
                j06_error(409, "QUIESCENCE_FENCE_NOT_COMMITTED"),
                j06_error(422, "VALIDATION_ERROR"),
                j06_error(503, "QUIESCENCE_SNAPSHOT_UNAVAILABLE"),
                j06_error(503, "PROCESS_FENCE_TIMEOUT"),
            ],
            "transaction": "One owner-scoped read-only resource and durable-fence snapshot",
            "semantics": "Read a paused Local Agent operation's authoritative quiescence state",
        }
        transition_fields = {
            "command_id": {"type": "string", "minLength": 1},
            "action": {"const": "restart"},
            "old_supervisor_pid": {"type": "integer", "minimum": 1},
            "new_supervisor_pid": {"type": "integer", "minimum": 1},
            "old_backend_pid": {"type": "integer", "minimum": 1},
            "new_backend_pid": {"type": "integer", "minimum": 1},
            "old_instance_nonce": {"type": "string", "minLength": 1},
            "new_instance_nonce": {"type": "string", "minLength": 1},
            "shutdown_requested_at": {"type": "string", "format": "date-time"},
            "old_backend_exited_at": {"type": "string", "format": "date-time"},
            "new_backend_ready_at": {"type": "string", "format": "date-time"},
            "old_backend_exit_confirmed": {"const": True},
            "deployment_id_before": {"type": "string", "minLength": 1},
            "deployment_id_after": {"type": "string", "minLength": 1},
            "deployment_version_before": {"type": "integer", "minimum": 0},
            "deployment_version_after": {"type": "integer", "minimum": 1},
            "recovered_operation_count": {"type": "integer", "minimum": 0},
            "recovered_checkpoint_count": {"type": "integer", "minimum": 0},
            "transition_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        }
        restart_transition_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["contract_version", "request_id", "data"],
            "properties": {
                "contract_version": {"const": "1.0"},
                "request_id": {"type": "string"},
                "data": {
                    "type": "object", "additionalProperties": False,
                    "required": ["kind", "version", "resource_id", "state", "attributes"],
                    "properties": {
                        "kind": {"const": "deployment_restart_transition"},
                        "version": {"type": "integer", "minimum": 1},
                        "resource_id": {"type": "string", "minLength": 1},
                        "state": {"const": "READY"},
                        "attributes": {
                            "type": "object", "additionalProperties": False,
                            "required": list(transition_fields), "properties": transition_fields,
                        },
                    },
                },
            },
        }
        lease_fence_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["lease_id", "terminated_count", "terminated_process_ids",
                         "terminated_handles", "fence_ms"],
            "properties": {
                "lease_id": {"type": "string", "minLength": 1},
                "terminated_count": {"type": "integer", "minimum": 0},
                "terminated_process_ids": {"type": "array", "items": {"type": "integer"}},
                "terminated_handles": {"type": "array", "items": {"type": "string"}},
                "fence_ms": {"type": "integer", "minimum": 0},
            },
        }
        lease_event_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["event_id", "event_type", "occurred_at", "actor_id",
                         "fencing_token", "reason", "approval_id", "revocation_fence"],
            "properties": {
                "event_id": {"type": "string", "minLength": 1},
                "event_type": {"enum": ["resource.lease_released", "resource.lease_revoked"]},
                "occurred_at": {"type": "string", "format": "date-time"},
                "actor_id": {"type": "string", "minLength": 1},
                "fencing_token": {"type": "integer", "minimum": 1},
                "reason": {"enum": ["explicit_release", "approval_revoked", "expired", "recovery"]},
                "approval_id": {"type": ["string", "null"]},
                "revocation_fence": lease_fence_schema,
            },
        }
        lease_events_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["contract_version", "request_id", "data"],
            "properties": {
                "contract_version": {"const": "1.0"}, "request_id": {"type": "string"},
                "data": {
                    "type": "object", "additionalProperties": False,
                    "required": ["kind", "version", "resource_id", "items", "next_cursor"],
                    "properties": {
                        "kind": {"const": "resource_lease_events"}, "version": {"const": 1},
                        "resource_id": {"type": "string", "minLength": 1},
                        "items": {"type": "array", "items": lease_event_schema},
                        "next_cursor": {"type": ["string", "null"]},
                    },
                },
            },
        }
        lease_events_row = {
            "contract_id": "API-316", "method": "GET",
            "path": "/api/resource/leases/{lease_id}/events", "permission": "AUTHENTICATED",
            "request": {
                "headers": read_request["headers"],
                "path": [{"name": "lease_id", "required": True,
                          "schema": {"type": "string", "minLength": 1, "maxLength": 200}}],
                "query": [
                    {"name": "cursor", "required": False, "schema": {"type": "string"}},
                    {"name": "limit", "required": False,
                     "schema": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}},
                ],
                "body": None, "additional_headers": False,
                "additional_path_parameters": False, "additional_query_parameters": False,
            },
            "response": {"status": 200, "content_type": "application/json",
                         "schema": lease_events_schema},
            "errors": [j06_error(401, "AUTH_REQUIRED"), j06_error(403, "FORBIDDEN"),
                       j06_error(404, "LEASE_NOT_FOUND"), j06_error(422, "VALIDATION_ERROR"),
                       j06_error(503, "DEPENDENCY_UNAVAILABLE")],
            "transaction": "One owner-scoped immutable Lease event tail read",
            "semantics": "Read a bounded redacted Lease release/revocation audit tail",
        }
        provider_call_fields = {
            "iteration": {"type": "integer", "minimum": 1},
            "model_request_id": {"type": ["string", "null"]},
            "proxy_request_id": {"type": ["string", "null"]},
            "provider_request_id": {"type": "string", "minLength": 1},
            "response_id": {"type": "string", "minLength": 1},
            "model": {"type": "string", "minLength": 1},
            "usage": {"type": ["object", "null"], "additionalProperties": False,
                      "properties": {key: {"type": "integer", "minimum": 0} for key in (
                          "input_tokens", "output_tokens", "total_tokens", "prompt_tokens",
                          "completion_tokens", "cache_read_tokens", "cache_write_tokens")}},
            "latency_ms": {"type": ["integer", "null"], "minimum": 0},
            "delivery_state": {"const": "COMMITTED"},
        }
        provider_attribute_fields = {
            "handle_id": {"type": "string", "minLength": 1},
            "operation_status": {"type": "string", "minLength": 1},
            "endpoint_id": {"type": "string", "minLength": 1},
            "endpoint_version": {"type": "integer", "minimum": 0},
            "configuration_revision": {"type": "integer", "minimum": 0},
            "endpoint_kind": {"const": "model"},
            "launch_mode": {"type": "string", "minLength": 1},
            "provider_classification": {"enum": ["REAL_PROVIDER", "LOOPBACK_MOCK_PROVIDER",
                                                     "UNCLASSIFIED_EXTERNAL", "DISABLED"]},
            "requested_model": {"type": "string", "minLength": 1},
            "authority_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "captured_at": {"type": "string", "format": "date-time"},
            "calls": {"type": "array", "minItems": 1, "items": {
                "type": "object", "additionalProperties": False,
                "required": list(provider_call_fields), "properties": provider_call_fields}},
        }
        provider_observation_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["contract_version", "request_id", "data"],
            "properties": {
                "contract_version": {"const": "1.0"}, "request_id": {"type": "string"},
                "data": {"type": "object", "additionalProperties": False,
                         "required": ["kind", "version", "resource_id", "state", "attributes"],
                         "properties": {
                             "kind": {"const": "provider_observations"},
                             "version": {"type": "integer", "minimum": 0},
                             "resource_id": {"type": "string", "minLength": 1},
                             "state": {"const": "COMMITTED"},
                             "attributes": {"type": "object", "additionalProperties": False,
                                            "required": list(provider_attribute_fields),
                                            "properties": provider_attribute_fields}}},
            },
        }
        provider_observation_row = {
            "contract_id": "API-317", "method": "GET",
            "path": "/api/operations/{handle_id}/provider-observations",
            "permission": "AUTHENTICATED",
            "request": {"headers": read_request["headers"],
                        "path": [{"name": "handle_id", "required": True,
                                  "schema": {"type": "string", "minLength": 1, "maxLength": 200}}],
                        "query": [], "body": None, "additional_headers": False,
                        "additional_path_parameters": False, "additional_query_parameters": False},
            "response": {"status": 200, "content_type": "application/json",
                         "schema": provider_observation_schema},
            "errors": [j06_error(401, "AUTH_REQUIRED"), j06_error(403, "FORBIDDEN"),
                       j06_error(404, "OPERATION_NOT_FOUND"),
                       j06_error(409, "PROVIDER_OBSERVATION_NOT_READY"),
                       j06_error(409, "PROVIDER_BINDING_CONFLICT"),
                       j06_error(409, "PROVIDER_CALL_ABSENT"),
                       j06_error(422, "VALIDATION_ERROR"),
                       j06_error(503, "PROVIDER_PROVENANCE_UNAVAILABLE")],
            "transaction": "One owner-scoped immutable Provider observation read",
            "semantics": "Read dispatch-time endpoint identity bound to committed Provider calls",
        }
        sha256_schema = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
        nullable_sha256_schema = {"type": ["string", "null"], "pattern": "^[0-9a-f]{64}$"}
        attempt_argument_schema = {
            "type": "object", "additionalProperties": False,
            "properties": {
                "argv": {"type": "array", "maxItems": 128,
                         "items": {"type": "string", "maxLength": 4096}},
                "cwd": {"type": "string", "maxLength": 1000},
                "path": {"type": "string", "maxLength": 1000},
                "expected_sha256": sha256_schema,
                "expected_absent": {"type": "boolean"},
                "content_sha256": sha256_schema,
                "idempotency_key_sha256": sha256_schema,
            },
        }
        attempt_receipt_schema = {
            "type": "object", "additionalProperties": False,
            "properties": {
                "exit_code": {"type": "integer"},
                "expected_exit_codes": {"type": "array", "maxItems": 32,
                                        "items": {"type": "integer"}},
                "exit_code_expected": {"type": "boolean"},
                "receipt_sha256": sha256_schema,
                "result_sha256": sha256_schema,
                "outcome": {"type": "string", "maxLength": 100},
            },
        }
        attempt_snapshot_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["kind", "path", "sha256"],
            "properties": {
                "kind": {"type": "string", "maxLength": 100},
                "path": {"type": "string", "maxLength": 1000},
                "sha256": sha256_schema,
            },
        }
        workspace_cas_schema = {
            "type": ["object", "null"], "additionalProperties": False,
            "required": ["operation", "path", "expected_sha256", "observed_sha256",
                         "new_sha256", "effect_id", "idempotency_key_sha256",
                         "idempotency_replayed"],
            "properties": {
                "operation": {"enum": ["create", "replace", "delete"]},
                "path": {"type": "string", "maxLength": 1000},
                "expected_sha256": nullable_sha256_schema,
                "observed_sha256": nullable_sha256_schema,
                "new_sha256": nullable_sha256_schema,
                "effect_id": {"type": "string", "pattern": "^workspace-effect:[0-9a-f]{64}$"},
                "idempotency_key_sha256": sha256_schema,
                "idempotency_replayed": {"type": "boolean"},
            },
        }
        attempt_attribute_fields = {
            "attempt_id": {"type": "string", "minLength": 1},
            "call_id": {"type": ["string", "null"]},
            "canonical_tool_id": {"type": ["string", "null"]},
            "tool_version": {"type": "string", "minLength": 1},
            "status": {"type": ["string", "null"]},
            "side_effect_state": {"type": ["string", "null"]},
            "started_ns": {"type": ["integer", "null"], "minimum": 0},
            "completed_ns": {"type": ["integer", "null"], "minimum": 0},
            "argument_manifest": attempt_argument_schema,
            "receipt_manifest": attempt_receipt_schema,
            "snapshot_refs": {"type": "array", "maxItems": 64,
                              "items": attempt_snapshot_schema},
            "recovered": {"type": ["boolean", "null"]},
            "failed_attempt_id": {"type": ["string", "null"]},
            "resolved_by_attempt_id": {"type": ["string", "null"]},
            "workspace_cas": workspace_cas_schema,
            "wire_tool_id": {"type": ["string", "null"]},
            "error_class": {"type": ["string", "null"]},
            "error_code": {"type": ["string", "null"]},
            "error_fingerprint": {"type": ["string", "null"]},
            "contract_step_id": {"type": ["string", "null"]},
            "evidence_refs": {"type": "array", "maxItems": 256,
                              "items": {"type": "string", "maxLength": 2000}},
            "batch_id": {"type": ["string", "null"]},
            "execution_mode": {"type": ["string", "null"]},
        }
        attempt_resource_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["kind", "version", "resource_id", "state", "attributes"],
            "properties": {
                "kind": {"const": "tool-attempts"},
                "version": {"const": 1},
                "resource_id": {"type": "string", "minLength": 1},
                "state": {"type": "string", "minLength": 1},
                "attributes": {"type": "object", "additionalProperties": False,
                               "required": list(attempt_attribute_fields),
                               "properties": attempt_attribute_fields},
            },
        }
        attempt_collection_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["contract_version", "request_id", "data"],
            "properties": {
                "contract_version": {"const": "1.0"},
                "request_id": {"type": "string"},
                "data": {"type": "object", "additionalProperties": False,
                         "required": ["kind", "version", "resource_id", "state", "items", "next_cursor"],
                         "properties": {
                             "kind": {"const": "tool_attempts"}, "version": {"const": 1},
                             "resource_id": {"type": "string", "minLength": 1},
                             "state": {"type": "string", "minLength": 1},
                             "items": {"type": "array", "maxItems": 200,
                                       "items": attempt_resource_schema},
                             "next_cursor": {"type": ["string", "null"]},
                         }},
            },
        }
        document["public_api"] = (list(document["public_api"]) + v5_rows + grant_rows
                                  + social_rows + j06_rows + [correction_row, quiescence_row, lease_events_row,
                                                              provider_observation_row])
        for row in document["public_api"]:
            if row["contract_id"] in {"API-263", "API-290"}:
                # Native input has a real content producer. Each branch remains
                # closed; reference-only legacy callers keep their wire shape.
                from copy import deepcopy
                original = row["request"]["body"]["schema"]
                message = deepcopy(original)
                message["properties"].pop("content_ref")
                message["properties"]["message"] = {
                    "type": "string", "minLength": 1, "maxLength": 65536}
                message["required"] = ["message" if key == "content_ref" else key
                                       for key in message["required"]]
                row["request"]["body"]["schema"] = {"oneOf": [original, message]}
                data = row["response"]["schema"]["properties"]["data"]
                data["properties"].update({
                    "content_ref": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "queue_sequence": {"type": "integer", "minimum": 1},
                })
            declare_runtime_readback(row)
            declare_artifact_readback(row)
            declare_retrieval_readback(row)
            if row["contract_id"] == "API-246":
                # Existing source refresh admits explicit immutable Artifact replacement.
                identity = {
                    "source_ref": {"type": "string", "minLength": 1, "maxLength": 500},
                    "source_version": {"type": "integer", "minimum": 1},
                    "content_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                    "byte_count": {"type": "integer", "minimum": 0, "maximum": 1073741824},
                    "mime": {"type": "string", "minLength": 1, "maxLength": 200},
                    "visible_watermark": {"type": "integer", "minimum": 0},
                }
                row["request"]["body"]["schema"]["properties"]["committed_source"] = {
                    "type": "object", "additionalProperties": False,
                    "properties": identity, "required": list(identity)}
            if row["contract_id"] == "API-260":
                # The existing handler returns the durable task identity. Keep
                # its success DTO closed while declaring that usable handle.
                data_schema = row["response"]["schema"]["properties"]["data"]
                data_schema["properties"]["task_id"] = {"type": "string", "minLength": 1, "maxLength": 500}
                data_schema["required"] = [*data_schema["required"], "task_id"]
            if row["contract_id"] == "API-032":
                row["request"]["query"] = [{
                    "name": "limit", "required": False,
                    "schema": {"type": "integer", "minimum": 1, "maximum": 200,
                               "default": 100}}]
                row["response"]["schema"] = attempt_collection_schema
                row["errors"] = [
                    j06_error(401, "AUTH_REQUIRED"), j06_error(403, "FORBIDDEN"),
                    j06_error(404, "OPERATION_NOT_FOUND"),
                    j06_error(422, "VALIDATION_ERROR"),
                    j06_error(503, "ATTEMPT_PROVENANCE_UNAVAILABLE"),
                    j06_error(503, "DEPENDENCY_UNAVAILABLE"),
                ]
            if row["contract_id"] in {"API-217", "API-218"}:
                row["response"]["schema"] = restart_transition_schema
                row["errors"] = [
                    j06_error(401, "AUTH_REQUIRED"), j06_error(403, "FORBIDDEN"),
                    j06_error(404, "DEPLOYMENT_COMMAND_NOT_FOUND"),
                    j06_error(409, "DEPLOYMENT_TRANSITION_INCOMPLETE"),
                    j06_error(422, "VALIDATION_ERROR"),
                    j06_error(503, "SUPERVISOR_PROVENANCE_UNAVAILABLE"),
                ]
            if row["contract_id"] == "API-091":
                row["request"]["query"] = [
                    {"name": "q", "required": True,
                     "schema": {"type": "string", "minLength": 1, "maxLength": 8000}},
                    {"name": "scope", "required": True,
                     "schema": {"type": "string", "minLength": 1, "maxLength": 500}},
                    {"name": "limit", "required": False,
                     "schema": {"type": "integer", "minimum": 1,
                                "maximum": 100, "default": 20}},
                ]
            if row["contract_id"] in {"API-144", "API-148", "API-153", "API-314", "API-315"}:
                for code in ("IDEMPOTENCY_CONFLICT", "IDEMPOTENCY_OUTCOME_UNKNOWN"):
                    if not any(item.get("code") == code for item in row["errors"]):
                        row["errors"].append({"status": 409, "code": code})
            if row["contract_id"] == "API-204" and not any(
                    item.get("code") == "PROCESS_FENCE_TIMEOUT" for item in row["errors"]):
                row["errors"].append({"status": 503, "code": "PROCESS_FENCE_TIMEOUT"})
            if row["contract_id"] == "API-315" and not any(
                    item.get("code") == "PROCESS_FENCE_TIMEOUT" for item in row["errors"]):
                row["errors"].append({"status": 503, "code": "PROCESS_FENCE_TIMEOUT"})
        document["public_api"].extend(native_generic_contracts())
        document["public_api"].append(retrieval_domain_contract())
        document["public_api"].extend(retrieval_permissions_contracts())
        document["public_api"].extend(lifecycle_contracts())
        document["public_api_count"] = len(document["public_api"])
        document["protocol"] = dict(document["protocol"])
        document["protocol"]["specification_revision"] = CONTRACT_REVISION
    except (RuntimeError, ValueError, TypeError) as exc:
        raise ClosedRouteRegistryError("product-owned closed-contract registry is invalid") from exc
    if type(document) is not dict:
        raise ClosedRouteRegistryError("product-owned closed-contract registry must be an object")
    return ClosedHTTPContractRegistry(document)


__all__ = [
    "ClosedHTTPContract", "ClosedHTTPContractRegistry", "ClosedRouteRegistryError",
    "GENERATED_PAYLOAD_SHA256", "PUBLIC_ROUTE_COUNT", "PUBLIC_ROUTE_SHA256",
    "RUNTIME_CONTRACTS_SHA256",
    "load_closed_http_contract_registry", "route_inventory_hash", "verify_closed_public_routes",
]
