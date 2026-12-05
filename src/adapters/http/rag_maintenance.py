"""Route-neutral public adapter for API-245/250/251/254/255."""
from __future__ import annotations

from dataclasses import asdict
from typing import Any, Mapping

from src.application.retrieval.commands import MaintenanceResult
from src.application.retrieval.service import RetrievalIndexMaintenanceService
from src.application.shared.rag_maintenance import RAGMaintenanceApplication
from src.application.shared.rag_maintenance_dependencies import RAGMaintenanceDependencies
from src.application.shared.rag_runtime_ports import AuthorizedRAGMaintenance
from src.domain.retrieval import ValidationError


class RAGMaintenanceHTTPAdapter:
    def __init__(self, application: RAGMaintenanceApplication) -> None:
        if type(application) is not RAGMaintenanceApplication:
            raise ValidationError("exact RAG maintenance application is required")
        self._application = application

    @staticmethod
    def _public(value: MaintenanceResult) -> dict[str, str | int | None]:
        if type(value) is not MaintenanceResult:
            raise ValidationError("maintenance service returned an undeclared result")
        data = asdict(value)
        data.pop("replayed", None)
        return data

    def refresh_source(self, authorization: AuthorizedRAGMaintenance, source_id: str,
                       idempotency_key: str, body: Mapping[str, Any]):
        return self._public(self._application.refresh_source(
            authorization, source_id, idempotency_key, body))

    def delete_source(self, authorization: AuthorizedRAGMaintenance, source_id: str,
                      idempotency_key: str, body: Mapping[str, Any]):
        return self._public(self._application.delete_source(
            authorization, source_id, idempotency_key, body))

    def rebuild_index(self, authorization: AuthorizedRAGMaintenance, index_id: str,
                      idempotency_key: str, body: Mapping[str, Any]):
        return self._public(self._application.rebuild_index(
            authorization, index_id, idempotency_key, body))

    def compact_index(self, authorization: AuthorizedRAGMaintenance, index_id: str,
                      idempotency_key: str, body: Mapping[str, Any]):
        return self._public(self._application.compact_index(
            authorization, index_id, idempotency_key, body))

    def cancel_job(self, authorization: AuthorizedRAGMaintenance, job_id: str,
                   idempotency_key: str, body: Mapping[str, Any]):
        return self._public(self._application.cancel_job(
            authorization, job_id, idempotency_key, body))

    def retry_job(self, authorization: AuthorizedRAGMaintenance, job_id: str,
                  idempotency_key: str, body: Mapping[str, Any]):
        return self._public(self._application.retry_job(
            authorization, job_id, idempotency_key, body))


class RAGRuntimeHTTPFacade:
    """HTTP-neutral target for the sealed CMP-01 -> CMP-07 runtime edge."""
    def __init__(self, *, retrieval_adapter, query_adapter, citation_adapter,
                 maintenance: RAGMaintenanceDependencies) -> None:
        required_retrieval = ("register_source", "sources", "source", "build",
                              "indexes", "index", "jobs", "job", "domains",
                              "readiness")
        if (any(not callable(getattr(retrieval_adapter, name, None))
                for name in required_retrieval)
                or not callable(getattr(query_adapter, "handle", None))
                or not callable(getattr(citation_adapter, "handle", None))
                or type(maintenance) is not RAGMaintenanceDependencies):
            raise ValidationError("exact RAG runtime adapters are required")
        self._retrieval = retrieval_adapter
        self._query = query_adapter
        self._citation = citation_adapter
        self._maintenance = maintenance

    def register_source(self, *, principal, body: Mapping[str, Any]):
        return self._retrieval.register_source(principal, dict(body))

    def sources(self, *, principal):
        return self._retrieval.sources(principal)

    def source(self, *, principal, source_id: str):
        return self._retrieval.source(principal, source_id)

    def build_index(self, *, principal, body: Mapping[str, Any]):
        return self._retrieval.build(principal, dict(body))

    def indexes(self, *, principal):
        return self._retrieval.indexes(principal)

    def index(self, *, principal, index_id: str):
        return self._retrieval.index(principal, index_id)

    def jobs(self, *, principal):
        return self._retrieval.jobs(principal)

    def job(self, *, principal, job_id: str):
        return self._retrieval.job(principal, job_id)

    def domains(self, *, principal):
        return self._retrieval.domains(principal)

    def readiness(self):
        value = self._retrieval.readiness()
        if type(value) is not dict:
            raise ValidationError("retrieval readiness adapter returned an invalid value")
        return value

    def retrieval_readiness(self, *, principal_id: str, owner_scope: str):
        if (type(principal_id) is not str or not principal_id
                or type(owner_scope) is not str or not owner_scope):
            raise ValidationError("authenticated readiness identity is required")
        return self.readiness()

    def query_api256(self, *, principal_id: str, owner_scope: str,
                     headers: Mapping[str, str], body: Mapping[str, Any]):
        return self._query.handle(
            principal_id=principal_id, owner_scope=owner_scope,
            headers=headers, body=dict(body))

    def citation_api258(self, *, principal_id: str, owner_scope: str,
                        headers: Mapping[str, str], citation_id: str,
                        include_preview: bool, max_preview_chars: int,
                        request_id: str):
        return self._citation.handle(
            principal_id=principal_id, owner_scope=owner_scope,
            headers=headers, citation_id=citation_id,
            include_preview=include_preview,
            max_preview_chars=max_preview_chars, request_id=request_id)

    def _execute(self, operation_id: str, *, authorization,
                 unit_of_work, resource_id: str, idempotency_key: str,
                 body: Mapping[str, Any]):
        if type(authorization) is not AuthorizedRAGMaintenance or unit_of_work is None:
            raise ValidationError("typed authority and transaction-bound UoW are required")
        service = self._maintenance.build_service(unit_of_work=unit_of_work)
        adapter = RAGMaintenanceHTTPAdapter(RAGMaintenanceApplication(
            service, self._maintenance.clock))
        operation = getattr(adapter, operation_id, None)
        if not callable(operation) or operation_id not in {
                "delete_source", "refresh_source", "rebuild_index", "compact_index",
                "cancel_job", "retry_job"}:
            raise ValidationError("maintenance operation is not closed")
        return operation(authorization, resource_id, idempotency_key, body)

    def refresh_source(self, *, authorization, unit_of_work, resource_id: str,
                       idempotency_key: str, body: Mapping[str, Any]):
        return self._execute("refresh_source", authorization=authorization,
            unit_of_work=unit_of_work, resource_id=resource_id,
            idempotency_key=idempotency_key, body=body)

    def delete_source(self, *, authorization, unit_of_work, resource_id: str,
                      idempotency_key: str, body: Mapping[str, Any]):
        return self._execute("delete_source", authorization=authorization,
            unit_of_work=unit_of_work, resource_id=resource_id,
            idempotency_key=idempotency_key, body=body)

    def rebuild_index(self, *, authorization, unit_of_work, resource_id: str,
                      idempotency_key: str, body: Mapping[str, Any]):
        return self._execute("rebuild_index", authorization=authorization,
            unit_of_work=unit_of_work, resource_id=resource_id,
            idempotency_key=idempotency_key, body=body)

    def compact_index(self, *, authorization, unit_of_work, resource_id: str,
                      idempotency_key: str, body: Mapping[str, Any]):
        return self._execute("compact_index", authorization=authorization,
            unit_of_work=unit_of_work, resource_id=resource_id,
            idempotency_key=idempotency_key, body=body)

    def cancel_job(self, *, authorization, unit_of_work, resource_id: str,
                   idempotency_key: str, body: Mapping[str, Any]):
        return self._execute("cancel_job", authorization=authorization,
            unit_of_work=unit_of_work, resource_id=resource_id,
            idempotency_key=idempotency_key, body=body)

    def retry_job(self, *, authorization, unit_of_work, resource_id: str,
                  idempotency_key: str, body: Mapping[str, Any]):
        return self._execute("retry_job", authorization=authorization,
            unit_of_work=unit_of_work, resource_id=resource_id,
            idempotency_key=idempotency_key, body=body)


def build_rag_maintenance_http_adapter(*, unit_of_work, clock,
        retrieval_service: RetrievalIndexMaintenanceService | None = None,
        content=None, parser=None, embedding=None, vector=None, full_text=None,
        authorization=None, audit=None, helper=None, limits=None,
        large_policy=None, fusion_policy=None) -> RAGMaintenanceHTTPAdapter:
    """Construct the public adapter from an accepted service or its real ports.

    Provider/storage dependencies are never fabricated.  Callers may pass the
    accepted service plus its UoW, or pass every required concrete execution
    port and let this factory construct the service.
    """
    if unit_of_work is None or clock is None:
        raise ValidationError("maintenance unit of work and clock are required")
    if retrieval_service is None:
        required = (content, parser, embedding, vector, full_text, authorization)
        if any(item is None for item in required):
            raise ValidationError("all concrete retrieval execution ports are required")
        retrieval_service = RetrievalIndexMaintenanceService(
            unit_of_work=unit_of_work, content=content, parser=parser,
            embedding=embedding, vector=vector, full_text=full_text,
            authorization=authorization, clock=clock, audit=audit,
            helper=helper, limits=limits, large_policy=large_policy,
            fusion_policy=fusion_policy,
        )
    elif type(retrieval_service) is not RetrievalIndexMaintenanceService:
        raise ValidationError("retrieval_service must be the accepted CMP-07 service")
    return RAGMaintenanceHTTPAdapter(RAGMaintenanceApplication(
        retrieval_service, clock))


__all__ = ["RAGMaintenanceHTTPAdapter", "RAGRuntimeHTTPFacade",
           "build_rag_maintenance_http_adapter"]
