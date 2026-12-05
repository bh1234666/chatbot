"""Exclusive V5-D registration for API-260..API-294."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .closed_route_registry import ClosedHTTPContractRegistry


class V5RouteRegistrationError(RuntimeError):
    pass


def register_v5_routes(
    app: FastAPI, *, registry: ClosedHTTPContractRegistry, facade: Any,
    principal_resolver: Callable[[Request], Any],
    browser_mutation_guard: Callable[[Request, Any], None],
    callback_authenticator: Callable[[Request, bytes], Awaitable[Mapping[str, Any]]],
    response_builder: Callable[[Request, dict[str, Any], int], JSONResponse],
) -> tuple[str, ...]:
    contracts = tuple(item for item in registry.contracts
                      if 260 <= int(item.contract_id.removeprefix("API-")) <= 294)
    if len(contracts) != 35:
        raise V5RouteRegistrationError("V5 closed contract set is incomplete")
    registered: list[str] = []

    def endpoint_for(contract):
        async def endpoint(request: Request) -> JSONResponse:
            raw = await request.body()
            body: dict[str, Any] = {}
            if raw:
                value = await request.json()
                if type(value) is not dict:
                    raise V5RouteRegistrationError("V5 request body must be an object")
                body = value
            principal = None
            callback_context: Mapping[str, Any] | None = None
            if contract.permission == "ENDPOINT_CALLBACK":
                callback_context = await callback_authenticator(request, raw)
            elif contract.permission != "PUBLIC":
                principal = principal_resolver(request)
                if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
                    browser_mutation_guard(request, principal)
            result = facade.handle(
                contract_id=contract.contract_id,
                principal=principal,
                path=dict(request.path_params),
                query=dict(request.query_params),
                body=body,
                callback_context=callback_context,
                idempotency_key=request.headers.get("Idempotency-Key"),
                request_id=request.headers.get("X-Request-ID") or f"request-{uuid.uuid4().hex}",
            )
            if not isinstance(result, dict):
                raise V5RouteRegistrationError("V5 facade returned an undeclared value")
            return response_builder(request, result, contract.response_status)
        endpoint.__name__ = f"v5_{contract.contract_id.lower().replace('-', '_')}"
        return endpoint

    for contract in contracts:
        app.add_api_route(contract.path, endpoint_for(contract), methods=[contract.method],
                          status_code=contract.response_status, include_in_schema=False)
        registered.append(contract.contract_id)
    return tuple(registered)


__all__ = ["V5RouteRegistrationError", "register_v5_routes"]
