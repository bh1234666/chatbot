"""F5 contracts with collision-free deployment identities.

The accepted module contracts keep API-295..313 as logical identities. Public
registration maps them to API-400..418, preserving existing QQ/Persona contracts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping

from src.application.generic_capabilities.catalog.api import (
    CatalogApiHandlers, handler_export_map as catalog_handler_export_map,
)
from src.application.generic_capabilities.invocation.api import CapabilityInvocationApiHandlers
from src.application.generic_capabilities.control.api import CapabilityCancellationApi
from src.application.shared.generic_capability_composition import (
    EXPECTED_ROUTE_FINGERPRINT, canonical_sha256,
)


class F5HttpCompositionError(ValueError):
    pass


DEPLOYED_CONTRACT_REVISION = "5.1.1-generic"
DEPLOYED_API_IDS = {f"API-{old}": f"API-{old + 105}" for old in range(295, 314)}
DEPLOYED_ROUTE_FINGERPRINT = "862DBDC1BA7A3B6D3CA7E405A5934FD789A1775BCC109EC3577C6BB8944EDF43"


@dataclass(frozen=True, slots=True)
class ClosedApiRoute:
    api_id: str
    method: str
    path: str
    handler: Callable[..., object]


_F2_METHODS = {
    "API-301": "api_301_validate", "API-302": "api_302_authorize",
    "API-303": "api_303_invoke", "API-304": "api_304_invocation",
    "API-305": "api_305_progress", "API-306": "api_306_receipt",
    "API-308": "api_308_errors",
}


class GenericCapabilityHttpComposition:
    def __init__(self, *, catalog: CatalogApiHandlers,
                 invocation: CapabilityInvocationApiHandlers,
                 cancellation: CapabilityCancellationApi) -> None:
        self.catalog = catalog
        self.invocation = invocation
        self.cancellation = cancellation

    def routes(self) -> tuple[ClosedApiRoute, ...]:
        values: dict[str, ClosedApiRoute] = {}
        for api_id, symbol in catalog_handler_export_map().items():
            method_name = symbol.split(".", 1)[1]
            handler = getattr(self.catalog, method_name, None)
            if not callable(handler):
                raise F5HttpCompositionError(f"unresolvable {api_id} handler")
            contract = self._catalog_contract(api_id)
            values[api_id] = ClosedApiRoute(api_id, contract[0], contract[1], handler)
        for api_id, method_name in _F2_METHODS.items():
            handler = getattr(self.invocation, method_name, None)
            contract = self.invocation.contracts.get(api_id)
            if not callable(handler) or contract is None:
                raise F5HttpCompositionError(f"unresolvable {api_id} handler")
            values[api_id] = ClosedApiRoute(api_id, contract[0], contract[1], handler)
        if not callable(getattr(self.cancellation, "cancel", None)):
            raise F5HttpCompositionError("unresolvable API-307 handler")
        values["API-307"] = ClosedApiRoute(
            "API-307", "POST", "/api/capability-invocations/{invocation_id}:cancel",
            self.cancellation.cancel)
        expected = tuple(f"API-{value}" for value in range(295, 314))
        if tuple(sorted(values, key=lambda item: int(item[4:]))) != expected:
            raise F5HttpCompositionError("API-295..API-313 registration differs")
        identities = {(route.method, route.path) for route in values.values()}
        if len(identities) != len(values):
            raise F5HttpCompositionError("duplicate method/path registration")
        routes = tuple(values[api_id] for api_id in expected)
        if canonical_sha256(tuple((item.api_id, item.method, item.path,
                                   item.handler.__qualname__) for item in routes)) != EXPECTED_ROUTE_FINGERPRINT:
            raise F5HttpCompositionError("accepted route fingerprint differs")
        return routes

    def route_identities(self) -> tuple[tuple[str, str, str, str], ...]:
        return tuple((item.api_id, item.method, item.path, item.handler.__qualname__)
                     for item in self.routes())

    def register(self, registrar: Callable[[str, str, str, Callable[..., object]], None]) -> None:
        if not callable(registrar):
            raise F5HttpCompositionError("registrar is not callable")
        for route in self.deployed_routes():
            registrar(route.api_id, route.method, route.path, route.handler)

    def deployed_routes(self) -> tuple[ClosedApiRoute, ...]:
        routes = tuple(ClosedApiRoute(DEPLOYED_API_IDS[item.api_id], item.method,
                                     item.path, item.handler) for item in self.routes())
        material = tuple((item.api_id, item.method, item.path,
                          item.handler.__qualname__) for item in routes)
        if canonical_sha256(material) != DEPLOYED_ROUTE_FINGERPRINT:
            raise F5HttpCompositionError("deployed Generic route fingerprint differs")
        return routes

    @staticmethod
    def _catalog_contract(api_id: str) -> tuple[str, str]:
        contracts: Mapping[str, tuple[str, str]] = {
            "API-295": ("GET", "/api/capability-plugins"),
            "API-296": ("POST", "/api/capability-plugins:register"),
            "API-297": ("GET", "/api/capability-plugins/{plugin_id}/versions/{plugin_version}"),
            "API-298": ("POST", "/api/capability-plugins/{plugin_id}/versions/{plugin_version}:transition"),
            "API-299": ("GET", "/api/capability-catalog/snapshots/{snapshot_id}"),
            "API-300": ("POST", "/api/tasks/{task_id}/capability-view"),
            "API-309": ("GET", "/api/capability-catalog/snapshots/{snapshot_id}/diff/{other_snapshot_id}"),
            "API-310": ("POST", "/api/capability-plugins/{plugin_id}/versions/{plugin_version}:configure"),
            "API-311": ("POST", "/api/capability-catalog/snapshots:publish"),
            "API-312": ("GET", "/api/capability-management/operations/{operation_id}"),
            "API-313": ("POST", "/api/capability-management/operations/{operation_id}:cancel"),
        }
        try:
            return contracts[api_id]
        except KeyError as exc:
            raise F5HttpCompositionError(f"undeclared catalog API {api_id}") from exc


__all__ = ["GenericCapabilityHttpComposition"]
