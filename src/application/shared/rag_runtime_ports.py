"""Typed runtime ports exported by B2 for A/C composition."""

from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Any, Callable, Protocol, TypeVar

from src.domain.security import PrincipalIdentity
from src.domain.security.rag import RetrievalAuthority, RetrievalResourceSnapshot
from src.domain.retrieval import Guard, Principal
from .trusted_origin import RawOperationIdentity, TrustedRawOperationOrigin


T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class AuthorizedRAGQuery:
    principal: PrincipalIdentity
    authorities: tuple[RetrievalAuthority, ...]
    index_snapshots: tuple[RetrievalResourceSnapshot, ...]
    mode: str
    policy_fingerprint: str


@dataclass(frozen=True, slots=True)
class AuthorizedRAGMaintenance:
    """Current maintenance authority published for the C3 application port."""

    principal: Principal
    guard: Guard
    permission_snapshot_id: str
    operation: str
    resource_kind: str
    resource_id: str


class RAGSecurityTransactionPort(Protocol):
    def authorize_query(self, transaction: sqlite3.Connection, *, principal_id: str,
                        owner_scope: str, request: dict[str, Any],
                        index_ids: tuple[str, ...]) -> AuthorizedRAGQuery: ...

    def authorize_provider_query(self, transaction: sqlite3.Connection, *,
                                 principal_id: str, owner_scope: str,
                                 correlation_id: str, domains: tuple[str, ...],
                                 index_id: str, endpoint_id: str,
                                 endpoint_version: int, provider_ref: str,
                                 model: str, model_version: str, dimensions: int,
                                 normalization: str, data_egress_class: str,
                                 request_fingerprint: str,
                                 capability_receipt_hash: str) -> RetrievalAuthority: ...

    def authorize_citation(self, transaction: sqlite3.Connection, *, principal_id: str,
                           owner_scope: str, citation_id: str,
                           correlation_id: str) -> RetrievalResourceSnapshot: ...

    def authorize_citation_readonly(self, transaction: sqlite3.Connection, *,
                                    principal_id: str, owner_scope: str,
                                    citation_id: str,
                                    correlation_id: str) -> RetrievalResourceSnapshot: ...

    def authorize_maintenance(self, transaction: sqlite3.Connection, *,
                              principal_id: str, owner_scope: str,
                              correlation_id: str, operation: str,
                              resource_kind: str, resource_id: str,
                              expected_version: int,
                              expected_activation_epoch: int,
                              expected_lease_epoch: int,
                              fencing_token: int) -> AuthorizedRAGMaintenance: ...


class RAGSecurityRuntimeFacadePort(Protocol):
    """Store-owned transaction facade for the sealed dependency graph."""

    def authorize_query(self, *, principal_id: str, owner_scope: str,
                        request: dict[str, Any],
                        index_ids: tuple[str, ...]) -> AuthorizedRAGQuery: ...

    def authorize_provider_query(self, **request: Any) -> RetrievalAuthority: ...

    def authorize_citation(self, *, principal_id: str, owner_scope: str,
                           citation_id: str,
                           correlation_id: str) -> RetrievalResourceSnapshot: ...

    def authorize_source_refresh(self, *, principal_id: str, owner_scope: str,
                                 source_id: str, correlation_id: str) -> AuthorizedRAGMaintenance: ...

    def authorize_maintenance(self, **request: Any) -> AuthorizedRAGMaintenance: ...

    def execute_authorized_maintenance(
            self, *, effect: Callable[[AuthorizedRAGMaintenance, Any], T],
            **request: Any) -> T: ...


class TrustedOriginCommitPort(Protocol):
    def commit(self, transaction: sqlite3.Connection, *,
               identity: RawOperationIdentity) -> TrustedRawOperationOrigin: ...

    def commit_authoritative_event(self, *, operation_id: str, execution_id: str,
                                   domain_id: str, event_type: str,
                                   correlation_id: str, actor_id: str,
                                   public_data: dict[str, Any]) -> dict[str, Any]: ...


class RAGStorageRuntimePort(Protocol):
    def query_effect_counts(self, transaction: sqlite3.Connection,
                            query_id: str) -> tuple[int, int, int]: ...


class RAGObservabilityRuntimePort(Protocol):
    def redacted_query_observation(self, transaction: sqlite3.Connection,
                                   query_id: str) -> dict[str, str | int]: ...
