"""Typed eleven-component composition boundary for specification 4.0.0."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, Protocol, runtime_checkable

CONTRACT_VERSION = "1.0"
COMPONENT_IDS = tuple(f"CMP-{number:02d}" for number in range(1, 12))

class CompositionError(ValueError):
    pass

class PortKind(str, Enum):
    COMMAND = "COMMAND"
    QUERY = "QUERY"
    EVENT = "EVENT"

class CapabilityKind(str, Enum):
    OPERATION = "operation"
    TOOL_PROCESS = "tool_process"
    PROVIDER = "provider"
    RETRIEVAL = "retrieval"
    RESOURCE = "resource"
    PROMPT_PERSONA = "prompt_persona"
    SECURITY = "security"
    STORAGE = "storage"
    OBSERVABILITY = "observability"

@dataclass(frozen=True, slots=True)
class AuthorityIdentity:
    deployment_id: str
    owner_scope: str
    def __post_init__(self) -> None:
        if (type(self.deployment_id) is not str or not 1 <= len(self.deployment_id) <= 64
                or type(self.owner_scope) is not str or not 1 <= len(self.owner_scope) <= 500):
            raise CompositionError("composition authority identity is invalid")

@dataclass(frozen=True, slots=True)
class PortObservation:
    available: bool
    reason_code: str
    version: str = CONTRACT_VERSION
    def __post_init__(self) -> None:
        if (type(self.available) is not bool or type(self.reason_code) is not str
                or not 1 <= len(self.reason_code) <= 120 or self.version != CONTRACT_VERSION):
            raise CompositionError("port observation is invalid")

@dataclass(frozen=True, slots=True)
class PortRequest:
    contract_version: str
    authority: AuthorityIdentity
    operation_id: str
    payload: Mapping[str, Any]
    def __post_init__(self) -> None:
        if (self.contract_version != CONTRACT_VERSION or type(self.authority) is not AuthorityIdentity
                or type(self.operation_id) is not str or not self.operation_id
                or not isinstance(self.payload, Mapping)):
            raise CompositionError("port request is invalid")

@dataclass(frozen=True, slots=True)
class PortResponse:
    contract_version: str
    authority: AuthorityIdentity
    operation_id: str
    data: Mapping[str, Any]
    def __post_init__(self) -> None:
        if (self.contract_version != CONTRACT_VERSION or type(self.authority) is not AuthorityIdentity
                or type(self.operation_id) is not str or not self.operation_id
                or not isinstance(self.data, Mapping)):
            raise CompositionError("port response is invalid")

@runtime_checkable
class ComponentPort(Protocol):
    component_id: str
    port_id: str
    port_kind: PortKind
    authority: AuthorityIdentity
    def observe(self) -> PortObservation: ...
    def invoke(self, request: PortRequest) -> PortResponse: ...

@runtime_checkable
class DependencyPort(Protocol):
    source_component_id: str
    target_component_id: str
    capability_kind: CapabilityKind
    authority: AuthorityIdentity
    def observe(self) -> PortObservation: ...
    def invoke(self, request: PortRequest) -> PortResponse: ...

@dataclass(frozen=True, slots=True)
class ComponentDefinition:
    component_id: str
    name: str
    required_port_ids: tuple[str, str, str]

COMPONENT_DEFINITIONS = tuple(
    ComponentDefinition(component_id, name, tuple(f"{component_id}-{kind.value}" for kind in PortKind))
    for component_id, name in (
        ("CMP-01", "DialogueContext"), ("CMP-02", "OperationEventStream"),
        ("CMP-03", "ProjectAgentHelper"), ("CMP-04", "ToolExecutionRecovery"),
        ("CMP-05", "EndpointModelQQDelivery"), ("CMP-06", "DeploymentSupervisor"),
        ("CMP-07", "MemoryMaintenance"), ("CMP-08", "ResourcePolicy"),
        ("CMP-09", "PromptPersonaOverlay"), ("CMP-10", "SecurityBoundary"),
        ("CMP-11", "StorageOutputProjection"),
    ))

ALLOWED_DEPENDENCIES = frozenset({
    ("CMP-01", "CMP-02"), ("CMP-01", "CMP-07"), ("CMP-01", "CMP-09"), ("CMP-01", "CMP-10"),
    ("CMP-02", "CMP-04"), ("CMP-02", "CMP-07"), ("CMP-02", "CMP-10"), ("CMP-02", "CMP-11"),
    ("CMP-03", "CMP-02"), ("CMP-03", "CMP-04"), ("CMP-03", "CMP-07"), ("CMP-03", "CMP-10"), ("CMP-03", "CMP-11"),
    ("CMP-04", "CMP-08"), ("CMP-04", "CMP-10"), ("CMP-04", "CMP-11"),
    ("CMP-05", "CMP-04"), ("CMP-05", "CMP-08"), ("CMP-05", "CMP-10"), ("CMP-05", "CMP-11"),
    ("CMP-06", "CMP-10"), ("CMP-06", "CMP-11"),
    ("CMP-07", "CMP-04"), ("CMP-07", "CMP-05"), ("CMP-07", "CMP-08"), ("CMP-07", "CMP-10"), ("CMP-07", "CMP-11"),
    ("CMP-08", "CMP-10"), ("CMP-09", "CMP-10"), ("CMP-11", "CMP-10"),
})
CAPABILITY_BY_TARGET = {"CMP-02": CapabilityKind.OPERATION, "CMP-04": CapabilityKind.TOOL_PROCESS,
    "CMP-05": CapabilityKind.PROVIDER, "CMP-07": CapabilityKind.RETRIEVAL,
    "CMP-08": CapabilityKind.RESOURCE, "CMP-09": CapabilityKind.PROMPT_PERSONA,
    "CMP-10": CapabilityKind.SECURITY, "CMP-11": CapabilityKind.STORAGE}

@dataclass(frozen=True, slots=True)
class ComponentRuntime:
    definition: ComponentDefinition
    command: ComponentPort
    query: ComponentPort
    event: ComponentPort
    def __post_init__(self) -> None:
        ports = (self.command, self.query, self.event)
        if type(self.definition) is not ComponentDefinition or any(not isinstance(port, ComponentPort) for port in ports):
            raise CompositionError("component runtime lacks concrete typed ports")
        for port, kind, port_id in zip(ports, PortKind, self.definition.required_port_ids, strict=True):
            if (port.component_id != self.definition.component_id or port.port_kind is not kind
                    or port.port_id != port_id or type(port.authority) is not AuthorityIdentity):
                raise CompositionError("component port identity does not match its definition")

class ComponentRegistry:
    """Sealed registry; all dependency edges cross a concrete typed port."""
    def __init__(self, components: tuple[ComponentRuntime, ...], dependencies: tuple[DependencyPort, ...]) -> None:
        expected = {item.component_id: item for item in COMPONENT_DEFINITIONS}
        actual = {item.definition.component_id: item for item in components}
        if len(actual) != len(components) or set(actual) != set(expected):
            raise CompositionError("all eleven component runtimes are required exactly once")
        if any(item.definition != expected[item.definition.component_id] for item in components):
            raise CompositionError("component definition does not match specification 4.0.0")
        authority = components[0].command.authority
        for component in components:
            if any(port.authority != authority for port in (component.command, component.query, component.event)):
                raise CompositionError("component authority identities do not match")
        edges: dict[tuple[str, str], DependencyPort] = {}
        for edge in dependencies:
            if not isinstance(edge, DependencyPort):
                raise CompositionError("dependency is not a concrete typed port")
            identity = (edge.source_component_id, edge.target_component_id)
            if identity in edges or identity not in ALLOWED_DEPENDENCIES:
                raise CompositionError("dependency edge is duplicate or forbidden")
            if edge.authority != authority or edge.capability_kind is not CAPABILITY_BY_TARGET[identity[1]]:
                raise CompositionError("dependency capability or authority identity is invalid")
            edges[identity] = edge
        if set(edges) != ALLOWED_DEPENDENCIES:
            raise CompositionError("the complete declared dependency DAG must be bound")
        self._authority, self._components, self._dependencies = authority, MappingProxyType(actual), MappingProxyType(edges)
    @property
    def authority(self) -> AuthorityIdentity: return self._authority
    @property
    def components(self) -> Mapping[str, ComponentRuntime]: return self._components
    @property
    def dependencies(self) -> Mapping[tuple[str, str], DependencyPort]: return self._dependencies
    def invoke(self, component_id: str, port_kind: PortKind,
               operation_id: str, *, args: tuple[Any, ...] = (),
               kwargs: Mapping[str, Any] | None = None) -> PortResponse:
        if (component_id not in self._components or type(port_kind) is not PortKind
                or type(args) is not tuple or kwargs is not None and not isinstance(kwargs, Mapping)):
            raise CompositionError("component invocation identity is invalid")
        component = self._components[component_id]
        port = (component.command if port_kind is PortKind.COMMAND
                else component.query if port_kind is PortKind.QUERY else component.event)
        return port.invoke(PortRequest(CONTRACT_VERSION, self._authority,
            operation_id, {"args": args, "kwargs": dict(kwargs or {})}))
    def readiness(self) -> Mapping[str, Any]:
        component_rows, ready = [], True
        for component_id in COMPONENT_IDS:
            component = self._components[component_id]
            ports = (component.command, component.query, component.event)
            observations = tuple(port.observe() for port in ports)
            available = all(item.available for item in observations); ready = ready and available
            component_rows.append({"component_id": component_id, "name": component.definition.name,
                "required_ports": [port.port_id for port in ports], "state": "ready" if available else "not_ready",
                "reasons": [item.reason_code for item in observations if not item.available]})
        dependency_rows = []
        for identity in sorted(self._dependencies):
            edge, observation = self._dependencies[identity], self._dependencies[identity].observe()
            ready = ready and observation.available
            dependency_rows.append({"source": identity[0], "target": identity[1],
                "capability": edge.capability_kind.value, "state": "ready" if observation.available else "not_ready",
                "reason": observation.reason_code})
        return MappingProxyType({"contract_version": CONTRACT_VERSION,
            "deployment_id": self._authority.deployment_id, "owner_scope": self._authority.owner_scope,
            "state": "ready" if ready else "not_ready", "components": tuple(component_rows),
            "dependencies": tuple(dependency_rows)})

__all__ = ["ALLOWED_DEPENDENCIES", "AuthorityIdentity", "CapabilityKind", "ComponentDefinition",
    "ComponentPort", "ComponentRegistry", "ComponentRuntime", "CompositionError", "DependencyPort",
    "PortKind", "PortObservation", "PortRequest", "PortResponse", "COMPONENT_DEFINITIONS", "COMPONENT_IDS"]
