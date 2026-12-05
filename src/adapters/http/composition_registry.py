"""Concrete public-callable adapters for the typed composition registry."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Callable, Iterable
from src.application.shared.component_registry import (AuthorityIdentity, CapabilityKind,
    CompositionError, PortKind, PortObservation, PortRequest, PortResponse)

Handler = Callable[[PortRequest], PortResponse]
Probe = Callable[[], PortObservation]
def _public_callable(value: object, name: str) -> None:
    if not callable(value) or getattr(value, "__name__", "_").startswith("_"):
        raise CompositionError(f"{name} must be a public concrete callable")

@dataclass(frozen=True, slots=True)
class TypedComponentPortAdapter:
    component_id: str
    port_kind: PortKind
    authority: AuthorityIdentity
    handler: Handler
    probe: Probe
    def __post_init__(self) -> None:
        if (type(self.component_id) is not str or self.component_id not in {f"CMP-{n:02d}" for n in range(1, 12)}
                or type(self.port_kind) is not PortKind or type(self.authority) is not AuthorityIdentity):
            raise CompositionError("component adapter identity is invalid")
        _public_callable(self.handler, "component handler"); _public_callable(self.probe, "component probe")
    @property
    def port_id(self) -> str: return f"{self.component_id}-{self.port_kind.value}"
    def observe(self) -> PortObservation:
        value = self.probe()
        if type(value) is not PortObservation: raise CompositionError("component probe returned an undeclared type")
        return value
    def invoke(self, request: PortRequest) -> PortResponse:
        if type(request) is not PortRequest or request.authority != self.authority:
            raise CompositionError("component request authority mismatch")
        value = self.handler(request)
        if type(value) is not PortResponse or value.authority != self.authority or value.operation_id != request.operation_id:
            raise CompositionError("component response identity mismatch")
        return value

@dataclass(frozen=True, slots=True)
class TypedDependencyPortAdapter:
    source_component_id: str
    target_component_id: str
    capability_kind: CapabilityKind
    authority: AuthorityIdentity
    handler: Handler
    probe: Probe
    def __post_init__(self) -> None:
        if (type(self.source_component_id) is not str or type(self.target_component_id) is not str
                or type(self.capability_kind) is not CapabilityKind or type(self.authority) is not AuthorityIdentity):
            raise CompositionError("dependency adapter identity is invalid")
        _public_callable(self.handler, "dependency handler"); _public_callable(self.probe, "dependency probe")
    def observe(self) -> PortObservation:
        value = self.probe()
        if type(value) is not PortObservation: raise CompositionError("dependency probe returned an undeclared type")
        return value
    def invoke(self, request: PortRequest) -> PortResponse:
        if type(request) is not PortRequest or request.authority != self.authority:
            raise CompositionError("dependency request authority mismatch")
        value = self.handler(request)
        if type(value) is not PortResponse or value.authority != self.authority or value.operation_id != request.operation_id:
            raise CompositionError("dependency response identity mismatch")
        return value

__all__ = ["TypedComponentPortAdapter", "TypedDependencyPortAdapter"]

class PublicServiceDispatch:
    """Closed dispatcher over an explicit allowlist of public service methods."""
    def __init__(self, services: Iterable[object], allowed_methods: Iterable[str], *, reason_code: str) -> None:
        self._services = tuple(item for item in services if item is not None)
        self._allowed = frozenset(allowed_methods)
        self._reason = reason_code
        if (not self._allowed or any(type(name) is not str or not name or name.startswith("_")
                                    for name in self._allowed)):
            raise CompositionError("public service method allowlist is invalid")
        self.__name__ = "public_service_dispatch"
    def _method(self, name: str):
        if name not in self._allowed:
            raise CompositionError("operation is not declared on this component port")
        methods = [getattr(service, name) for service in self._services
                   if callable(getattr(service, name, None))]
        if len(methods) != 1:
            raise CompositionError("declared public operation is missing or ambiguous")
        return methods[0]
    def probe(self) -> PortObservation:
        available = bool(self._services) and all(any(callable(getattr(service, name, None))
            for service in self._services) for name in self._allowed)
        return PortObservation(available, "CAPABILITY_READY" if available else self._reason)
    def __call__(self, request: PortRequest) -> PortResponse:
        if frozenset(request.payload) != frozenset({"args", "kwargs"}):
            raise CompositionError("component invocation payload must contain exact args and kwargs")
        args, kwargs = request.payload["args"], request.payload["kwargs"]
        if type(args) is not tuple or type(kwargs) is not dict:
            raise CompositionError("component invocation arguments are invalid")
        value: Any = self._method(request.operation_id)(*args, **kwargs)
        data = value if isinstance(value, dict) else {"value": value}
        return PortResponse("1.0", request.authority, request.operation_id, data)

__all__.append("PublicServiceDispatch")
