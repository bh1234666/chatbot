"""Concrete runtime bindings for the complete specification dependency DAG."""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable, Iterable, Mapping

from src.application.shared.component_registry import (
    ALLOWED_DEPENDENCIES, CAPABILITY_BY_TARGET, AuthorityIdentity,
    CapabilityKind, CompositionError, PortObservation, PortRequest, PortResponse,
)
from src.adapters.http.composition_registry import PublicServiceDispatch
from src.domain.retrieval import canonical_hash


@dataclass(frozen=True, slots=True)
class DependencyRoute:
    """One source-to-target capability with an explicit public operation set."""
    service: object
    operations: tuple[str, ...]
    unavailable_reason: str
    probe: Callable[[], PortObservation]

    def __post_init__(self) -> None:
        if self.service is None or not self.operations or not callable(self.probe):
            raise CompositionError("dependency route requires a concrete service and operations")
        if (len(set(self.operations)) != len(self.operations)
                or any(type(name) is not str or not name or name.startswith("_")
                       for name in self.operations)):
            raise CompositionError("dependency operations must be unique public names")
        if type(self.unavailable_reason) is not str or not self.unavailable_reason:
            raise CompositionError("dependency unavailable reason is required")
        if any(not callable(getattr(self.service, name, None)) for name in self.operations):
            raise CompositionError("dependency service lacks a declared public operation")


@dataclass(frozen=True, slots=True)
class BoundDependency:
    source_component_id: str
    target_component_id: str
    capability_kind: CapabilityKind
    authority: AuthorityIdentity
    dispatch: PublicServiceDispatch
    probe: Callable[[], PortObservation]

    def observe(self) -> PortObservation:
        value = self.probe()
        if type(value) is not PortObservation:
            raise CompositionError("dependency readiness probe returned an undeclared type")
        return value

    def invoke(self, request: PortRequest) -> PortResponse:
        if request.authority != self.authority:
            raise CompositionError("dependency request authority mismatch")
        return self.dispatch(request)


class DependencyRuntime:
    """Sealed 30-edge runtime; edges cannot fall back to a target query port."""
    def __init__(self, authority: AuthorityIdentity,
                 bindings: Iterable[BoundDependency]) -> None:
        if type(authority) is not AuthorityIdentity:
            raise CompositionError("dependency runtime authority is invalid")
        by_edge: dict[tuple[str, str], BoundDependency] = {}
        for binding in bindings:
            if type(binding) is not BoundDependency:
                raise CompositionError("dependency runtime accepts only bound dependencies")
            edge = (binding.source_component_id, binding.target_component_id)
            if (edge not in ALLOWED_DEPENDENCIES or edge in by_edge
                    or binding.authority != authority
                    or binding.capability_kind is not CAPABILITY_BY_TARGET[edge[1]]):
                raise CompositionError("dependency binding identity is invalid")
            by_edge[edge] = binding
        if set(by_edge) != ALLOWED_DEPENDENCIES:
            raise CompositionError("all 30 declared dependency bindings are required")
        self._authority = authority
        self._bindings = MappingProxyType(by_edge)

    @property
    def authority(self) -> AuthorityIdentity:
        return self._authority

    @property
    def bindings(self) -> Mapping[tuple[str, str], BoundDependency]:
        return self._bindings

    def invoke(self, source_component_id: str, target_component_id: str,
               operation_id: str, *, args: tuple[object, ...] = (),
               kwargs: Mapping[str, object] | None = None) -> PortResponse:
        edge = (source_component_id, target_component_id)
        binding = self._bindings.get(edge)
        if binding is None or type(args) is not tuple or kwargs is not None and not isinstance(kwargs, Mapping):
            raise CompositionError("runtime dependency invocation is invalid")
        observation = binding.observe()
        if not observation.available:
            raise CompositionError(observation.reason_code)
        return binding.invoke(PortRequest(
            "1.0", self._authority, operation_id,
            {"args": args, "kwargs": dict(kwargs or {})},
        ))

    def readiness(self) -> Mapping[str, object]:
        rows = []
        ready = True
        for edge in sorted(self._bindings):
            observation = self._bindings[edge].observe()
            ready = ready and observation.available
            rows.append({"source": edge[0], "target": edge[1],
                         "capability": self._bindings[edge].capability_kind.value,
                         "state": "ready" if observation.available else "not_ready",
                         "reason": observation.reason_code})
        return MappingProxyType({"state": "ready" if ready else "not_ready",
                                 "dependencies": tuple(rows)})


class RAGRuntimeCallGraph:
    """Only public entry for HTTP retrieval and maintenance component work."""
    _MAINTENANCE = {
        "refresh_source": ("retrieval.source.refresh", "source"),
        "delete_source": ("retrieval.source.delete", "source"),
        "rebuild_index": ("retrieval.index.rebuild", "index"),
        "compact_index": ("retrieval.index.compact", "index"),
        "cancel_job": ("retrieval.job.cancel", "job"),
        "retry_job": ("retrieval.job.retry", "job"),
    }

    def __init__(self, dependencies: DependencyRuntime,
                 components: object) -> None:
        from src.application.shared.component_registry import ComponentRegistry
        if type(dependencies) is not DependencyRuntime or type(components) is not ComponentRegistry:
            raise CompositionError("RAG call graph requires sealed runtimes")
        if dependencies.authority != components.authority:
            raise CompositionError("RAG call graph authority mismatch")
        self._dependencies, self._components = dependencies, components

    @staticmethod
    def _value(response: PortResponse) -> object:
        if frozenset(response.data) == {"value"}:
            return response.data["value"]
        return dict(response.data)

    @staticmethod
    def _contract_headers(headers: Mapping[str, object]) -> dict[str, object]:
        lowered = {str(key).lower(): value for key, value in headers.items()}
        return {
            "X-Contract-Version": lowered.get("x-contract-version"),
            "X-CSRF-Token": lowered.get("x-csrf-token"),
            "Idempotency-Key": lowered.get("idempotency-key"),
        }

    def query(self, *, principal_id: str, owner_scope: str,
              headers: Mapping[str, object], body: Mapping[str, object]) -> object:
        result = self._dependencies.invoke("CMP-01", "CMP-07", "query_api256",
            kwargs={"principal_id": principal_id, "owner_scope": owner_scope,
                    "headers": self._contract_headers(headers), "body": dict(body)})
        return self._value(result)

    def register_source(self, *, principal, body: Mapping[str, object]) -> object:
        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "register_source",
            kwargs={"principal": principal, "body": dict(body)}))

    def sources(self, *, principal) -> object:
        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "sources", kwargs={"principal": principal}))

    def source(self, *, principal, source_id: str) -> object:
        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "source",
            kwargs={"principal": principal, "source_id": source_id}))

    def build_index(self, *, principal, body: Mapping[str, object]) -> object:
        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "build_index",
            kwargs={"principal": principal, "body": dict(body)}))

    def indexes(self, *, principal) -> object:
        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "indexes", kwargs={"principal": principal}))

    def index(self, *, principal, index_id: str) -> object:
        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "index",
            kwargs={"principal": principal, "index_id": index_id}))

    def jobs(self, *, principal) -> object:
        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "jobs", kwargs={"principal": principal}))

    def job(self, *, principal, job_id: str) -> object:
        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "job",
            kwargs={"principal": principal, "job_id": job_id}))

    def domains(self, *, principal) -> object:
        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "domains", kwargs={"principal": principal}))

    def citation(self, *, principal_id: str, owner_scope: str,
                 headers: Mapping[str, object], citation_id: str,
                 include_preview: bool, max_preview_chars: int,
                 request_id: str) -> object:
        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "citation_api258",
              kwargs={"principal_id": principal_id, "owner_scope": owner_scope,
                     "headers": self._contract_headers(headers), "citation_id": citation_id,
                    "include_preview": include_preview,
                    "max_preview_chars": max_preview_chars,
                    "request_id": request_id}))

    def authorize_source_refresh(self, *, principal_id: str, owner_scope: str,
                                 source_id: str, correlation_id: str) -> None:
        self._dependencies.invoke("CMP-01", "CMP-10", "authorize_source_refresh", kwargs={
            "principal_id": principal_id, "owner_scope": owner_scope,
            "source_id": source_id, "correlation_id": correlation_id})

    def maintenance(self, operation_id: str, *, principal_id: str,
                    owner_scope: str, resource_id: str,
                    idempotency_key: str, body: Mapping[str, object]) -> object:
        identity = self._MAINTENANCE.get(operation_id)
        if identity is None:
            raise CompositionError("maintenance operation is not closed")
        operation, resource_kind = identity
        authority_request = {"principal_id": principal_id,
            "owner_scope": owner_scope,
            "correlation_id": body.get("request_id"), "operation": operation,
            "resource_kind": resource_kind, "resource_id": resource_id,
            "expected_version": body.get("expected_version"),
            "expected_activation_epoch": body.get("expected_activation_epoch"),
            "expected_lease_epoch": body.get("expected_lease_epoch"),
            "fencing_token": body.get("fencing_token")}

        def execute(authorization, unit_of_work):
            return self._value(self._dependencies.invoke(
                "CMP-01", "CMP-07", operation_id,
                kwargs={"authorization": authorization,
                        "unit_of_work": unit_of_work,
                        "resource_id": resource_id,
                        "idempotency_key": idempotency_key,
                        "body": dict(body)}))

        return self._value(self._dependencies.invoke(
            "CMP-01", "CMP-10", "execute_authorized_maintenance",
            kwargs={"effect": execute, **authority_request}))

    def readiness(self, *, principal_id: str, owner_scope: str) -> dict[str, object]:
        retrieval = self._value(self._dependencies.invoke(
            "CMP-01", "CMP-07", "retrieval_readiness",
            kwargs={"principal_id": principal_id, "owner_scope": owner_scope}))
        if not isinstance(retrieval, Mapping):
            raise CompositionError("retrieval readiness result is invalid")
        dependency = self._dependencies.readiness()
        component = self._components.readiness()
        capabilities = {
            "migration_checksum_valid": retrieval.get("migration_ready") is True,
            "fts5_ready": retrieval.get("fts5_ready",
                                         retrieval.get("fts_ready")) is True,
            "vector_ready": retrieval.get("vector_ready") is True,
            "embedding_ready": retrieval.get("embedding_ready") is True,
            "parser_ready": retrieval.get("parser_ready") is True,
            "active_generation_ready": retrieval.get(
                "active_generation_ready", retrieval.get("vector_ready")) is True,
            "recovery_ready": retrieval.get("recovery_ready") is True,
            "redaction_ready": retrieval.get("redaction_ready") is True,
        }
        reasons = []
        for reason in retrieval.get("degraded_reasons", retrieval.get("reasons", ())):
            if type(reason) is str and reason and reason not in reasons:
                reasons.append(reason[:200])
        for row in dependency["dependencies"]:
            if row["state"] != "ready" and row["reason"] not in reasons:
                reasons.append(str(row["reason"])[:200])
        for row in component["components"]:
            for reason in row["reasons"]:
                if reason not in reasons:
                    reasons.append(str(reason)[:200])
        graph_ready = dependency["state"] == "ready" and component["state"] == "ready"
        state = ("not_ready" if not capabilities["migration_checksum_valid"]
                 else "ready" if graph_ready and all(capabilities.values())
                 else "degraded")
        data = {"kind": "retrieval_readiness", "resource_id": "retrieval",
            "version": 1, "state": state,
            "deployment_id": self._dependencies.authority.deployment_id,
            # API-259 pins these compatibility constants in its closed 1.0 schema.
            # Actual storage/ledger versions are exposed by Hub and /api/health/ready.
            "owner_scope": owner_scope, "database_version": 3,
            "schema_version": 3, "migration_id": "MIG-0003",
            **capabilities, "degraded_reasons": reasons[:16]}
        data["fingerprint"] = canonical_hash(data)
        return data


def build_dependency_runtime(*, authority: AuthorityIdentity,
                             routes: Mapping[tuple[str, str], DependencyRoute]) -> DependencyRuntime:
    """Bind each allowed edge to its own service and closed operation allowlist."""
    if not isinstance(routes, Mapping) or set(routes) != ALLOWED_DEPENDENCIES:
        raise CompositionError("dependency routes must exactly match the 30-edge DAG")
    bindings = []
    for source, target in sorted(ALLOWED_DEPENDENCIES):
        route = routes[(source, target)]
        if type(route) is not DependencyRoute:
            raise CompositionError("dependency route type is invalid")
        dispatch = PublicServiceDispatch(
            (route.service,), route.operations,
            reason_code=route.unavailable_reason,
        )
        bindings.append(BoundDependency(
            source, target, CAPABILITY_BY_TARGET[target], authority, dispatch, route.probe,
        ))
    return DependencyRuntime(authority, tuple(bindings))


def rag_runtime_dependency_routes(
        runtime_ports: Mapping[str, object],
        probe: Callable[[], PortObservation]) -> Mapping[tuple[str, str], DependencyRoute]:
    """Exact C2 consumption map for the B2 RAG runtime port bundle.

    A2 merges these routes with the remaining declared component routes before
    calling ``build_dependency_runtime``.  The returned values are live method
    dispatchers, not readiness metadata.
    """
    if not isinstance(runtime_ports, Mapping) or set(runtime_ports) != {
            "security", "trusted_origin_commit", "storage", "observability"}:
        raise CompositionError("B2 RAG runtime port bundle is not exact")
    security = runtime_ports["security"]
    origin = runtime_ports["trusted_origin_commit"]
    storage = runtime_ports["storage"]
    routes = {
        ("CMP-01", "CMP-10"): DependencyRoute(
            security, ("authorize_query", "authorize_citation", "authorize_maintenance", "authorize_source_refresh",
                       "execute_authorized_maintenance"),
            "RAG_SECURITY_UNAVAILABLE", probe),
        ("CMP-04", "CMP-10"): DependencyRoute(
            security, ("authorize_provider_query",),
            "RAG_PROVIDER_SECURITY_UNAVAILABLE", probe),
        ("CMP-07", "CMP-10"): DependencyRoute(
            security, ("authorize_query", "authorize_provider_query", "authorize_citation",
                       "authorize_maintenance"),
            "RAG_SECURITY_UNAVAILABLE", probe),
        ("CMP-11", "CMP-10"): DependencyRoute(
            security, ("authorize_citation",),
            "RAG_CITATION_SECURITY_UNAVAILABLE", probe),
        ("CMP-04", "CMP-11"): DependencyRoute(
            origin, ("commit", "commit_authoritative_event"),
            "TRUSTED_ORIGIN_COMMIT_UNAVAILABLE", probe),
        ("CMP-07", "CMP-11"): DependencyRoute(
            storage, ("query_effect_counts",),
            "RAG_STORAGE_EVIDENCE_UNAVAILABLE", probe),
    }
    # Observability is consumed as CMP-07-EVENT because CMP-06 is not an
    # allowed dependency target in the normative 30-edge DAG.
    observation = runtime_ports["observability"]
    if not callable(getattr(observation, "redacted_query_observation", None)):
        raise CompositionError("B2 RAG observability port is unavailable")
    return MappingProxyType(routes)


RAG_HTTP_OPERATIONS = ("register_source", "sources", "source", "build_index",
                       "indexes", "index", "jobs", "job", "domains",
                       "query_api256", "citation_api258", "retrieval_readiness",
                       "delete_source", "refresh_source", "rebuild_index", "compact_index",
                       "cancel_job", "retry_job")


def rag_http_dependency_route(service: object,
                              probe: Callable[[], PortObservation]) -> DependencyRoute:
    """Exact public CMP-01 -> CMP-07 binding consumed by the HTTP owner."""
    return DependencyRoute(service, RAG_HTTP_OPERATIONS,
                           "RAG_HTTP_RUNTIME_UNAVAILABLE", probe)


__all__ = ["BoundDependency", "DependencyRoute", "DependencyRuntime",
           "RAGRuntimeCallGraph", "build_dependency_runtime",
           "rag_http_dependency_route", "rag_runtime_dependency_routes"]
