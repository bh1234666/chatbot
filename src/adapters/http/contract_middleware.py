"""Shared request/response enforcement for all 291 closed HTTP contracts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
import json
import math
import re
import uuid
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from .closed_route_registry import ClosedHTTPContract, ClosedHTTPContractRegistry
from .contract_response import ClosedHandlerResponseError, ClosedHandlerResponseFactory


class HTTPContractViolation(ValueError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _json_loads_closed(raw: bytes) -> Any:
    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise HTTPContractViolation(422, "VALIDATION_ERROR", "duplicate JSON member")
            result[key] = value
        return result

    def invalid_constant(_: str) -> None:
        raise HTTPContractViolation(422, "VALIDATION_ERROR", "JSON numbers must be finite")

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=object_pairs,
                          parse_constant=invalid_constant)
    except HTTPContractViolation:
        raise
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPContractViolation(422, "VALIDATION_ERROR", "request JSON is invalid") from exc


def _type_matches(value: Any, kind: str) -> bool:
    return {
        "object": type(value) is dict,
        "array": type(value) is list,
        "string": type(value) is str,
        "integer": type(value) is int,
        "number": type(value) in {int, float} and not isinstance(value, bool)
                  and math.isfinite(float(value)),
        "boolean": type(value) is bool,
        "null": value is None,
    }.get(kind, False)


def validate_schema(value: Any, schema: Mapping[str, Any], pointer: str = "$") -> None:
    if not schema:
        return
    if "const" in schema and value != schema["const"]:
        raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} differs from const")
    if "enum" in schema and value not in schema["enum"]:
        raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} is outside enum")
    if "oneOf" in schema:
        successes = 0
        for option in schema["oneOf"]:
            try:
                validate_schema(value, option, pointer)
                successes += 1
            except HTTPContractViolation:
                pass
        if successes != 1:
            raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} does not match oneOf")
        return
    declared = schema.get("type")
    if declared is not None:
        kinds = (declared,) if type(declared) is str else tuple(declared)
        if not any(_type_matches(value, kind) for kind in kinds):
            raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} has invalid type")
    if type(value) is dict:
        maximum = schema.get("maxProperties")
        if maximum is not None and len(value) > int(maximum):
            raise HTTPContractViolation(422, "VALIDATION_ERROR",
                                        f"{pointer} property count is outside bounds")
        required = set(schema.get("required") or [])
        missing = required - set(value)
        if missing:
            raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} misses required members")
        properties = schema.get("properties") or {}
        if schema.get("additionalProperties") is False and set(value) - set(properties):
            raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} has undeclared members")
        for key, child in value.items():
            if key in properties:
                validate_schema(child, properties[key], f"{pointer}/{key}")
    elif type(value) is list:
        if len(value) < int(schema.get("minItems", 0)) or len(value) > int(schema.get("maxItems", 2**31)):
            raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} item count is outside bounds")
        if schema.get("uniqueItems"):
            canonical = [json.dumps(item, sort_keys=True, separators=(",", ":")) for item in value]
            if len(canonical) != len(set(canonical)):
                raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} items are not unique")
        child_schema = schema.get("items")
        if child_schema:
            for index, child in enumerate(value):
                validate_schema(child, child_schema, f"{pointer}/{index}")
    elif type(value) is str:
        length = len(value)
        if length < int(schema.get("minLength", 0)) or length > int(schema.get("maxLength", 2**31)):
            raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} length is outside bounds")
        if schema.get("pattern") and re.fullmatch(schema["pattern"], value) is None:
            raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} does not match pattern")
        if schema.get("format") == "uuid":
            try:
                uuid.UUID(value)
            except (ValueError, AttributeError):
                raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} is not a UUID") from None
        if schema.get("format") == "date-time":
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} is not date-time") from None
    elif type(value) in {int, float} and not isinstance(value, bool):
        if value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{pointer} is outside numeric bounds")


def _coerce_query(value: str, schema: Mapping[str, Any]) -> Any:
    kind = schema.get("type")
    kinds = {kind} if type(kind) is str else set(kind or [])
    if "integer" in kinds:
        try:
            return int(value)
        except ValueError:
            return value
    if "number" in kinds:
        try:
            return float(value)
        except ValueError:
            return value
    if "boolean" in kinds and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    return value


class ClosedContractMiddleware:
    """Fail-closed shared boundary used by every declared /api route."""

    def __init__(self, registry: ClosedHTTPContractRegistry,
                 principal_resolver: Callable[[Request], Any],
                 response_factory: ClosedHandlerResponseFactory) -> None:
        self._registry = registry
        self._principal_resolver = principal_resolver
        self._responses = response_factory

    async def dispatch(self, request: Request,
                       call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        matched = self._registry.match(request.method, request.url.path)
        if matched is None:
            return await call_next(request)
        contract, path_values = matched
        # API-001..API-259 retain the published unversioned compatibility
        # surface used by the bundled legacy/local frontends.  A caller opts
        # into their strict closed contract by sending X-Contract-Version.
        # API-260+ are v5-only and remain fail-closed for every request.
        try:
            contract_number = int(contract.contract_id.split("-", 1)[1])
        except (IndexError, ValueError):
            contract_number = 260
        if contract_number < 260 and request.headers.get("X-Contract-Version") is None:
            return await call_next(request)
        request_id = self._request_id(request)
        token = self._responses.bind(contract, request_id)
        try:
            try:
                await self._validate_request(request, contract, path_values)
                self._validate_permission(request, contract)
            except HTTPContractViolation as exc:
                return self._boundary_error(contract, request_id, exc.status, exc.code, exc.message)
            try:
                response = await call_next(request)
            except Exception as exc:
                status = int(getattr(exc, "status", 500))
                code = str(getattr(exc, "code", "DEPENDENCY_UNAVAILABLE"))
                message = str(getattr(exc, "message", "request failed"))
                return self._boundary_error(contract, request_id, status, code, message)
            return await self._validate_response(contract, request_id, response)
        finally:
            self._responses.reset(token)

    @staticmethod
    def _request_id(request: Request) -> str:
        supplied = request.headers.get("X-Request-ID", "")
        return supplied if supplied and len(supplied) <= 128 else uuid.uuid4().hex

    async def _validate_request(self, request: Request, contract: ClosedHTTPContract,
                                path_values: Mapping[str, str]) -> None:
        declared = contract.request
        for header in declared.get("headers") or []:
            value = request.headers.get(header["name"])
            if value is None:
                if header.get("required"):
                    raise HTTPContractViolation(422, "VALIDATION_ERROR", f"{header['name']} is required")
                continue
            validate_schema(value, header["schema"], f"header/{header['name']}")
        for parameter in declared.get("path") or []:
            value = path_values.get(parameter["name"])
            if value is None and parameter.get("required"):
                raise HTTPContractViolation(422, "VALIDATION_ERROR", "path parameter is required")
            if value is not None:
                validate_schema(_coerce_query(value, parameter["schema"]), parameter["schema"],
                                f"path/{parameter['name']}")
        declared_query = {item["name"]: item for item in declared.get("query") or []}
        if set(request.query_params) - set(declared_query):
            raise HTTPContractViolation(422, "VALIDATION_ERROR", "query contains undeclared fields")
        for name, parameter in declared_query.items():
            values = request.query_params.getlist(name)
            if not values:
                if parameter.get("required"):
                    raise HTTPContractViolation(422, "VALIDATION_ERROR", f"query/{name} is required")
                continue
            schema = parameter["schema"]
            value: Any = ([_coerce_query(item, schema.get("items") or {}) for item in values]
                          if schema.get("type") == "array" else _coerce_query(values[-1], schema))
            validate_schema(value, schema, f"query/{name}")
        body_contract = declared.get("body")
        raw = await request.body()
        if body_contract is None:
            if raw:
                raise HTTPContractViolation(422, "VALIDATION_ERROR", "request body is not declared")
            return
        expected_type = str(body_contract.get("content_type") or "").lower()
        actual_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
        if expected_type and actual_type != expected_type:
            raise HTTPContractViolation(422, "VALIDATION_ERROR", "request content type differs from contract")
        if expected_type == "application/json":
            validate_schema(_json_loads_closed(raw), body_contract["schema"], "body")

    def _validate_permission(self, request: Request, contract: ClosedHTTPContract) -> None:
        permission = contract.permission
        if permission in {"PUBLIC", "LOCAL_BOOTSTRAP", "ENDPOINT_CALLBACK"}:
            return
        try:
            principal = self._principal_resolver(request)
        except Exception as exc:
            raise HTTPContractViolation(401, "AUTH_REQUIRED", "authentication is required") from exc
        if permission in {"OPERATOR", "ADMIN"} and not principal.is_operator:
            raise HTTPContractViolation(403, "FORBIDDEN", "operator authority is required")
        if permission == "AUTHORIZED_SENDER" and "risk.external_write.qq" not in principal.capabilities:
            raise HTTPContractViolation(403, "FORBIDDEN", "QQ outbound authority is required")

    async def _validate_response(self, contract: ClosedHTTPContract, request_id: str,
                                 response: Response) -> Response:
        content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
        if response.status_code < 400 and response.status_code != contract.response_status:
            return self._contract_failure(contract, request_id,
                                          "handler status differs from contract")
        if contract.response_content_type != "application/json":
            if content_type != contract.response_content_type:
                return self._contract_failure(contract, request_id, "response content type differs from contract")
            return response
        if content_type != contract.response_content_type:
            return self._contract_failure(contract, request_id, "response content type differs from contract")
        if hasattr(response, "body_iterator"):
            chunks = [chunk async for chunk in response.body_iterator]
            body = b"".join(chunk.encode("utf-8") if type(chunk) is str else chunk for chunk in chunks)
        else:
            body = bytes(getattr(response, "body", b""))
        if response.status_code >= 400:
            try:
                parsed = _json_loads_closed(body)
                if type(parsed) is not dict:
                    raise HTTPContractViolation(500, "DEPENDENCY_UNAVAILABLE",
                                                "handler error envelope is not an object")
                error = parsed.get("error")
                if type(error) is not dict:
                    raise HTTPContractViolation(500, "DEPENDENCY_UNAVAILABLE",
                                                "handler error envelope is incomplete")
                code = str(error.get("code", ""))
                if (response.status_code, code) not in contract.errors:
                    raise HTTPContractViolation(500, "DEPENDENCY_UNAVAILABLE",
                                                "handler error is outside the contract")
                validate_schema(parsed, contract.error_schemas[(response.status_code, code)],
                                "handler_error")
            except HTTPContractViolation:
                return self._contract_failure(contract, request_id,
                                              "handler error differs from contract")
            return self._rebuild_response(response, body)
        if content_type == "application/json":
            try:
                parsed = _json_loads_closed(body)
                validate_schema(parsed, contract.response_schema, "response")
            except HTTPContractViolation:
                return self._contract_failure(contract, request_id, "response schema differs from contract")
            return self._rebuild_response(response, body)
        return self._rebuild_response(response, body)

    @staticmethod
    def _rebuild_response(response: Response, body: bytes) -> Response:
        headers = {key: value for key, value in response.headers.items()
                   if key.lower() != "content-length"}
        return Response(body, status_code=response.status_code, headers=headers,
                        media_type=response.media_type, background=response.background)

    def _contract_failure(self, contract: ClosedHTTPContract, request_id: str, message: str) -> JSONResponse:
        return self._boundary_error(contract, request_id, 503, "DEPENDENCY_UNAVAILABLE", message)

    def _boundary_error(self, contract: ClosedHTTPContract, request_id: str, status: int,
                        code: str, message: str) -> JSONResponse:
        try:
            return self._responses.error(status=status, code=code, message=message[:2000],
                                         retryable=status >= 500)
        except ClosedHandlerResponseError:
            return self._responses.contract_failure(
                "request or handler differs from contract")


__all__ = ["ClosedContractMiddleware", "HTTPContractViolation", "validate_schema"]
