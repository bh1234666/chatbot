"""Final shared-root input for concrete specification-port composition.

The HTTP owner supplies public application handlers and capability probes. This
module refuses unbound or string-described components and private-callable bypasses.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Iterable
from src.adapters.http.composition_registry import (PublicServiceDispatch, TypedComponentPortAdapter,
    TypedDependencyPortAdapter)
from src.application.shared.component_registry import (COMPONENT_DEFINITIONS, ComponentRegistry,
    ComponentRuntime, CompositionError, PortKind, AuthorityIdentity, ALLOWED_DEPENDENCIES,
    CAPABILITY_BY_TARGET)
from src.application.shared.dependency_runtime import DependencyRuntime, RAGRuntimeCallGraph

@dataclass(frozen=True, slots=True)
class ApplicationServices:
    """Eleven real application-facing service instances supplied by the HTTP owner."""
    dialogue: object | None
    operation: object | None
    helper: object | None
    tool: object | None
    endpoint: object | None
    deployment: object | None
    retrieval: object | None
    resource: object | None
    prompt_persona: object | None
    security: object | None
    storage_output: object | None

@dataclass(frozen=True, slots=True)
class V5ApplicationServices:
    """Public A/B/C exports plus D-owned persistence and facade bindings."""
    agent_runtime: object
    capability_artifact: object
    interaction: object
    persistence: object
    facade: object

def _instances(value: object | None) -> tuple[object, ...]:
    if value is None:
        return ()
    if type(value) is tuple:
        return tuple(item for item in value if item is not None)
    return (value,)

_METHODS = {
    "CMP-01": {PortKind.COMMAND: ("submit",), PortKind.QUERY: ("build_public_context",), PortKind.EVENT: ("operation_events",)},
    "CMP-02": {PortKind.COMMAND: ("cancel_operation",), PortKind.QUERY: ("operation",), PortKind.EVENT: ("append_operation_event",)},
    "CMP-03": {PortKind.COMMAND: ("create",), PortKind.QUERY: ("get",), PortKind.EVENT: ("recovery_view",)},
    "CMP-04": {PortKind.COMMAND: ("execute",), PortKind.QUERY: ("tool_get",), PortKind.EVENT: ("record_tool_health", "commit", "commit_authoritative_event")},
    "CMP-05": {PortKind.COMMAND: ("create_endpoint",), PortKind.QUERY: ("get_endpoint",), PortKind.EVENT: ("record_endpoint_observation",)},
    "CMP-06": {PortKind.COMMAND: ("enqueue_deployment",), PortKind.QUERY: ("composition_self_check",), PortKind.EVENT: ("composition_manifest",)},
    "CMP-07": {PortKind.COMMAND: ("register_source", "delete_source", "refresh_source", "rebuild_index", "compact_index", "cancel_job", "retry_job"), PortKind.QUERY: ("source", "index", "jobs", "job"), PortKind.EVENT: ("readiness", "redacted_query_observation")},
    "CMP-08": {PortKind.COMMAND: ("update_policy",), PortKind.QUERY: ("policy",), PortKind.EVENT: ("resource_usage",)},
    "CMP-09": {PortKind.COMMAND: ("binding_create",), PortKind.QUERY: ("binding_get",), PortKind.EVENT: ("overlays",)},
    "CMP-10": {PortKind.COMMAND: ("authorize_build_index",), PortKind.QUERY: ("authorize_domain_query", "authorize_query", "authorize_provider_query", "authorize_citation"), PortKind.EVENT: ("revalidate_result_chain",)},
    "CMP-11": {PortKind.COMMAND: ("validate",), PortKind.QUERY: ("get", "query_effect_counts"), PortKind.EVENT: ("polish",)},
}

def build_component_registry(*, component_ports: Iterable[TypedComponentPortAdapter],
                             dependency_ports: Iterable[TypedDependencyPortAdapter]) -> ComponentRegistry:
    ports = tuple(component_ports)
    if any(type(port) is not TypedComponentPortAdapter for port in ports):
        raise CompositionError("only the concrete typed component adapter is accepted")
    by_identity = {(port.component_id, port.port_kind): port for port in ports}
    if len(by_identity) != len(ports):
        raise CompositionError("component port identity is duplicated")
    components = []
    for definition in COMPONENT_DEFINITIONS:
        try:
            components.append(ComponentRuntime(definition,
                by_identity[(definition.component_id, PortKind.COMMAND)],
                by_identity[(definition.component_id, PortKind.QUERY)],
                by_identity[(definition.component_id, PortKind.EVENT)]))
        except KeyError as exc:
            raise CompositionError("all 33 exact component ports are required") from exc
    dependencies = tuple(dependency_ports)
    if any(type(port) is not TypedDependencyPortAdapter for port in dependencies):
        raise CompositionError("only the concrete typed dependency adapter is accepted")
    return ComponentRegistry(tuple(components), dependencies)

def composition_readiness(registry: ComponentRegistry):
    if type(registry) is not ComponentRegistry:
        raise CompositionError("a sealed concrete component registry is required")
    return registry.readiness()

def build_application_component_registry(*, authority: AuthorityIdentity,
                                         services: ApplicationServices,
                                         dependency_runtime: DependencyRuntime) -> ComponentRegistry:
    """Build 33 ports and 30 edges without asking the HTTP owner to map handlers."""
    if (type(authority) is not AuthorityIdentity or type(services) is not ApplicationServices
            or type(dependency_runtime) is not DependencyRuntime
            or dependency_runtime.authority != authority):
        raise CompositionError("exact composition authority and service bundle are required")
    instances = dict(zip((item.component_id for item in COMPONENT_DEFINITIONS), (
        _instances((services.dialogue, services.operation)), _instances(services.operation),
        _instances(services.helper), _instances(services.tool), _instances(services.endpoint),
        _instances(services.deployment), _instances(services.retrieval),
        _instances(services.resource), _instances(services.prompt_persona),
        _instances(services.security), _instances(services.storage_output)), strict=True))
    component_ports = []
    dispatches = {}
    for component_id in (item.component_id for item in COMPONENT_DEFINITIONS):
        for kind in PortKind:
            methods = _METHODS[component_id][kind]
            dispatch = PublicServiceDispatch(instances[component_id], methods,
                reason_code=f"{component_id}_{kind.value}_CAPABILITY_UNAVAILABLE")
            dispatches[(component_id, kind)] = dispatch
            component_ports.append(TypedComponentPortAdapter(
                component_id, kind, authority, dispatch, dispatch.probe))
    dependency_ports = []
    for source, target in sorted(ALLOWED_DEPENDENCIES):
        binding = dependency_runtime.bindings[(source, target)]
        dependency_ports.append(TypedDependencyPortAdapter(source, target,
            binding.capability_kind, authority, binding.invoke, binding.observe))
    return build_component_registry(component_ports=component_ports,
                                    dependency_ports=dependency_ports)

@dataclass(frozen=True, slots=True)
class ApplicationRuntime:
    registry: ComponentRegistry
    dependencies: DependencyRuntime
    rag: RAGRuntimeCallGraph
    v5: V5ApplicationServices | None = None

def build_application_runtime(*, authority: AuthorityIdentity,
                              services: ApplicationServices,
                              dependency_runtime: DependencyRuntime,
                              v5_services: V5ApplicationServices | None = None) -> ApplicationRuntime:
    registry = build_application_component_registry(
        authority=authority, services=services,
        dependency_runtime=dependency_runtime)
    if v5_services is not None and type(v5_services) is not V5ApplicationServices:
        raise CompositionError("v5 services must use the closed shared value")
    return ApplicationRuntime(registry, dependency_runtime,
                              RAGRuntimeCallGraph(dependency_runtime, registry), v5_services)

def shared_composition_manifest(registry: ComponentRegistry | None = None):
    """Compatibility export that still requires a sealed concrete registry."""
    if registry is None:
        raise CompositionError("string-only composition is forbidden; supply a sealed registry")
    return composition_readiness(registry)

__all__ = ["ApplicationRuntime", "ApplicationServices", "V5ApplicationServices", "build_application_component_registry",
    "build_application_runtime",
    "build_component_registry", "composition_readiness", "shared_composition_manifest"]
