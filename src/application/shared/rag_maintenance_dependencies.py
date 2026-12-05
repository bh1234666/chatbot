"""Public construction bundle for the accepted CMP-07 maintenance service."""
from __future__ import annotations

from dataclasses import dataclass

from src.application.retrieval.service import RetrievalIndexMaintenanceService


@dataclass(frozen=True, slots=True)
class RAGMaintenanceDependencies:
    unit_of_work: object
    content: object
    parser: object
    embedding: object
    vector: object
    full_text: object
    authorization: object
    clock: object
    audit: object
    helper: object

    def build_service(self, *, unit_of_work=None) -> RetrievalIndexMaintenanceService:
        values = tuple(getattr(self, name) for name in self.__slots__)
        if any(value is None for value in values):
            raise ValueError("RAG maintenance dependencies must all be concrete")
        selected_uow = self.unit_of_work if unit_of_work is None else unit_of_work
        if selected_uow is None:
            raise ValueError("RAG maintenance unit of work must be concrete")
        service = RetrievalIndexMaintenanceService(
            unit_of_work=selected_uow, content=self.content,
            parser=self.parser, embedding=self.embedding, vector=self.vector,
            full_text=self.full_text, authorization=self.authorization,
            clock=self.clock, audit=self.audit, helper=self.helper,
        )
        return service


def build_rag_maintenance_dependencies(store, *, authorization, embedding=None) -> RAGMaintenanceDependencies:
    from src.adapters.sqlite.rag_maintenance_dependencies import build_sqlite_rag_maintenance_dependencies
    return build_sqlite_rag_maintenance_dependencies(
        store, authorization=authorization, embedding=embedding)


def build_rag_maintenance_service(store, *, authorization) -> RetrievalIndexMaintenanceService:
    return build_rag_maintenance_dependencies(
        store, authorization=authorization).build_service()


__all__ = ["RAGMaintenanceDependencies", "build_rag_maintenance_dependencies",
           "build_rag_maintenance_service"]
