"""Handler-owned response envelopes for the closed public HTTP surface."""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from fastapi.responses import JSONResponse

from .closed_route_registry import ClosedHTTPContract, ClosedHTTPContractRegistry


class ClosedHandlerResponseError(RuntimeError):
    """The handler attempted a response outside its bound contract plan."""


@dataclass(frozen=True, slots=True)
class ClosedHandlerResponsePlan:
    contract_id: str
    status: int
    content_type: str
    errors: frozenset[tuple[int, str]]
    error_schemas: Mapping[tuple[int, str], Mapping[str, Any]]
    failure: tuple[int, str]


@dataclass(frozen=True, slots=True)
class _BoundResponse:
    plan: ClosedHandlerResponsePlan
    request_id: str


class ClosedHandlerResponseFactory:
    """Build exact envelopes during handler or exception-adapter execution."""

    def __init__(self, registry: ClosedHTTPContractRegistry) -> None:
        self._contract_version = str(registry.protocol["contract_version"])
        self._plans: Mapping[str, ClosedHandlerResponsePlan] = MappingProxyType({
            contract.contract_id: ClosedHandlerResponsePlan(
                contract_id=contract.contract_id,
                status=contract.response_status,
                content_type=contract.response_content_type,
                errors=contract.errors,
                error_schemas=contract.error_schemas,
                failure=((503, "DEPENDENCY_UNAVAILABLE")
                         if (503, "DEPENDENCY_UNAVAILABLE") in contract.errors
                         else (503, "PROVIDER_UNAVAILABLE")),
            )
            for contract in registry.contracts
        })
        self._bound: ContextVar[_BoundResponse | None] = ContextVar(
            "closed_handler_response", default=None)

    def bind(self, contract: ClosedHTTPContract, request_id: str) -> Token:
        plan = self._plans.get(contract.contract_id)
        if plan is None:
            raise ClosedHandlerResponseError("handler contract has no response plan")
        return self._bound.set(_BoundResponse(plan, request_id))

    def reset(self, token: Token) -> None:
        self._bound.reset(token)

    def request_id(self) -> str | None:
        bound = self._bound.get()
        return bound.request_id if bound is not None else None

    def success(self, data: Any, *, status: int) -> JSONResponse:
        bound = self._required()
        if bound.plan.content_type != "application/json" or status != bound.plan.status:
            raise ClosedHandlerResponseError("handler success differs from response plan")
        return JSONResponse({"contract_version": self._contract_version,
                             "request_id": bound.request_id, "data": data},
                            status_code=status)

    def exact_envelope(self, envelope: Mapping[str, Any], *, status: int) -> JSONResponse:
        """Publish an already complete typed-handler envelope without rewriting it."""
        bound = self._required()
        if (bound.plan.content_type != "application/json" or status != bound.plan.status
                or frozenset(envelope) != {"contract_version", "request_id", "data"}
                or envelope.get("contract_version") != self._contract_version):
            raise ClosedHandlerResponseError("typed handler envelope differs from response plan")
        return JSONResponse(dict(envelope), status_code=status)

    def error(self, *, status: int, code: str, message: str,
              retryable: bool, details: Mapping[str, Any] | None = None) -> JSONResponse:
        bound = self._required()
        if (status, code) not in bound.plan.errors:
            raise ClosedHandlerResponseError("handler error differs from response plan")
        schema = bound.plan.error_schemas[(status, code)]
        properties = schema.get("properties") or {}
        error_schema = (properties.get("error") or {}).get("properties") or {}
        error: dict[str, Any] = {"code": code, "message": message,
                                 "retryable": bool(retryable)}
        if "category" in error_schema:
            error["category"] = ({401: "authentication", 403: "authorization",
                                  404: "not_found", 409: "concurrency",
                                  422: "validation", 429: "resource"}.get(status, "dependency"))
        if "details" in error_schema:
            error["details"] = dict(details or {})
        elif details is not None:
            error["details"] = dict(details)
        if "meta" in properties:
            envelope = {"error": error, "meta": {"request_id": bound.request_id,
                                                   "contract_version": self._contract_version}}
        else:
            envelope = {"contract_version": self._contract_version,
                        "request_id": bound.request_id, "error": error}
        return JSONResponse(envelope, status_code=status)

    def contract_failure(self, message: str) -> JSONResponse:
        bound = self._required()
        status, code = bound.plan.failure
        return self.error(status=status, code=code, message=message, retryable=True)

    def _required(self) -> _BoundResponse:
        bound = self._bound.get()
        if bound is None:
            raise ClosedHandlerResponseError("closed response plan is not bound")
        return bound


__all__ = ["ClosedHandlerResponseError", "ClosedHandlerResponseFactory",
           "ClosedHandlerResponsePlan"]
