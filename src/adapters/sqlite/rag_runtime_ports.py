"""SQLite B2 runtime ports: security, storage evidence and trusted origin."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable, TypeVar

from src.application.shared.rag_runtime_ports import AuthorizedRAGMaintenance, AuthorizedRAGQuery
from src.application.shared.rag_security import build_transaction_bound_rag_security_service
from src.application.shared.trusted_origin import RawOperationIdentity
from src.domain.security import IdentityEnvelope, OwnerScope, PermissionDenied, PrincipalIdentity
from src.domain.security.rag import RAGSecurityPolicy, RetrievalResourceKind, RetrievalTool, canonical_hash
from src.domain.retrieval import Guard, OwnerScope as RetrievalOwnerScope, Principal as RetrievalPrincipal
from .rag_security import (SQLiteRetrievalCurrentStateAdapter, SQLiteRetrievalPermissionAdapter,
                           SQLiteRetrievalQuotaAdapter, SystemSecurityClockAdapter)


T = TypeVar("T")


class SQLiteRAGSecurityTransactionAdapter:
    """Derives caller identity, policy and current state from the same transaction."""

    def __init__(self, store) -> None:
        self._store = store

    def _principal(self, tx: sqlite3.Connection, principal_id: str,
                   owner_scope: str, correlation_id: str) -> PrincipalIdentity:
        row = tx.execute("SELECT * FROM principals WHERE principal_id=? AND owner_scope=? "
                         "AND status='ACTIVE'", (principal_id, owner_scope)).fetchone()
        if row is None:
            raise PermissionDenied()
        try:
            values = json.loads(row["capabilities_json"])
        except (TypeError, ValueError) as exc:
            raise PermissionDenied() from exc
        if type(values) is not list or any(type(item) is not str or not item for item in values):
            raise PermissionDenied()
        identity = IdentityEnvelope(self._store.deployment_id, OwnerScope(owner_scope),
                                    correlation_id, "retrieval-security-request")
        return PrincipalIdentity(identity, principal_id, capabilities=frozenset(values))

    def authorize_query(self, transaction: sqlite3.Connection, *, principal_id: str,
                        owner_scope: str, request: dict[str, Any],
                        index_ids: tuple[str, ...]) -> AuthorizedRAGQuery:
        return self._authorize_query(transaction, principal_id=principal_id, owner_scope=owner_scope,
            request=request, index_ids=index_ids, audit=True)

    def authorize_query_readonly(self, transaction: sqlite3.Connection, *, principal_id: str,
                                 owner_scope: str, request: dict[str, Any],
                                 index_ids: tuple[str, ...]) -> AuthorizedRAGQuery:
        """Preflight pure embedding work; final owner transaction still audits/authorizes."""
        return self._authorize_query(transaction, principal_id=principal_id, owner_scope=owner_scope,
            request=request, index_ids=index_ids, audit=False)

    def _authorize_query(self, transaction, *, principal_id, owner_scope, request, index_ids, audit):
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if (type(transaction) is not sqlite3.Connection or not transaction.in_transaction
                or type(index_ids) is not tuple or len(index_ids) != len(request["domains"])
                or len(set(index_ids)) != len(index_ids)):
            raise PermissionDenied()
        principal = self._principal(transaction, principal_id, owner_scope,
                                    request["request_id"])
        service = build_transaction_bound_rag_security_service(self._store, transaction)
        current = SQLiteRetrievalCurrentStateAdapter(self._store, transaction)
        policy_row = transaction.execute(
            "SELECT version,data_json FROM resource_policy WHERE deployment_id=?",
            (self._store.deployment_id,)).fetchone()
        if policy_row is None:
            raise PermissionDenied()
        try:
            policy = json.loads(policy_row["data_json"])
        except (TypeError, ValueError) as exc:
            raise PermissionDenied() from exc
        if type(policy) is not dict:
            raise PermissionDenied()
        policy_version, limits = SQLiteRetrievalQuotaAdapter(
            self._store, SystemSecurityClockAdapter(), transaction).query_limits(principal)
        if (request["top_k"] > limits["max_top_k"]
                or request["context_budget_tokens"] > limits["max_context_budget_tokens"]
                or request["deadline_ms"] > limits["max_deadline_ms"]):
            raise PermissionDenied()
        degraded_policy = policy.get("retrieval_full_text_fallback")
        if request["query_intent"] == "exact_tool_log":
            mode = "exact_metadata"
        elif request["query_intent"] == "memory_tree_navigation":
            mode = "tree_navigation"
        else:
            mode = request["retrieval_mode"]
            if mode not in {"vector", "hybrid"}:
                raise PermissionDenied()
        policy_fingerprint = canonical_hash({
            "version": policy_version,
            "query_limits": limits,
            "degraded_policy": degraded_policy if request["allow_degraded_full_text"] else None,
            "selected_mode": mode,
        })
        snapshots = tuple(current.current(principal, RetrievalResourceKind.INDEX, item)
                          for item in index_ids)
        domains = tuple(request["domains"])
        if audit:
            authorities = tuple(service.authorize_non_provider_query(
                principal, domains=domains, selected_resource=snapshot,
                mode=mode, policy_fingerprint=policy_fingerprint)
                for snapshot in snapshots)
        else:
            clock = SystemSecurityClockAdapter()
            permissions = SQLiteRetrievalPermissionAdapter(self._store, clock, transaction)
            authorities = []
            for snapshot in snapshots:
                authority = permissions.authority(principal, RetrievalTool.DOMAIN_QUERY,
                    domains, snapshot.identity.resource_id)
                RAGSecurityPolicy.authorize(principal, authority, now=clock.now())
                RAGSecurityPolicy.revalidate(authority, snapshot,
                    current.current(principal, snapshot.kind, snapshot.identity.resource_id))
                authorities.append(authority)
            authorities = tuple(authorities)
        return AuthorizedRAGQuery(principal, authorities, snapshots, mode,
                                  policy_fingerprint)

    def authorize_degraded_query(self, transaction: sqlite3.Connection, *,
                                 principal_id: str, owner_scope: str,
                                 request: dict[str, Any],
                                 index_ids: tuple[str, ...]) -> AuthorizedRAGQuery:
        if request.get("allow_degraded_full_text") is not True:
            raise PermissionDenied()
        principal = self._principal(transaction, principal_id, owner_scope,
                                    request["request_id"])
        policy_row = transaction.execute(
            "SELECT version,data_json FROM resource_policy WHERE deployment_id=?",
            (self._store.deployment_id,)).fetchone()
        if policy_row is None:
            raise PermissionDenied()
        policy = json.loads(policy_row["data_json"])
        degraded = policy.get("retrieval_full_text_fallback") if type(policy) is dict else None
        if (type(degraded) is not dict or degraded.get("enabled") is not True
                or degraded.get("vector_temporarily_unavailable") is not True
                or owner_scope not in degraded.get("allowed_owner_scopes", [])):
            raise PermissionDenied()
        current = SQLiteRetrievalCurrentStateAdapter(self._store, transaction)
        snapshots = tuple(current.current(principal, RetrievalResourceKind.INDEX, item)
                          for item in index_ids)
        fingerprint = canonical_hash({"policy_version": int(policy_row["version"]),
                                      "degraded_policy": degraded})
        service = build_transaction_bound_rag_security_service(self._store, transaction)
        domains = tuple(request["domains"])
        authorities = tuple(service.authorize_non_provider_query(
            principal, domains=domains, selected_resource=snapshot,
            mode="degraded_full_text", policy_fingerprint=fingerprint)
            for snapshot in snapshots)
        return AuthorizedRAGQuery(principal, authorities, snapshots,
                                  "degraded_full_text", fingerprint)

    def authorize_provider_query(self, transaction: sqlite3.Connection, *,
                                 principal_id: str, owner_scope: str,
                                 correlation_id: str, domains: tuple[str, ...],
                                 index_id: str, endpoint_id: str,
                                 endpoint_version: int, provider_ref: str,
                                 model: str, model_version: str, dimensions: int,
                                 normalization: str, data_egress_class: str,
                                 request_fingerprint: str,
                                 capability_receipt_hash: str):
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if type(transaction) is not sqlite3.Connection or not transaction.in_transaction:
            raise PermissionDenied()
        principal = self._principal(transaction, principal_id, owner_scope, correlation_id)
        current = SQLiteRetrievalCurrentStateAdapter(self._store, transaction)
        selected = current.current(principal, RetrievalResourceKind.INDEX, index_id)
        service = build_transaction_bound_rag_security_service(self._store, transaction)
        return service.authorize_domain_query(
            principal, domains=domains, selected_resource=selected,
            endpoint_id=endpoint_id, endpoint_version=endpoint_version,
            provider_ref=provider_ref, model=model, model_version=model_version,
            dimensions=dimensions, normalization=normalization,
            data_egress_class=data_egress_class,
            request_fingerprint=request_fingerprint,
            capability_receipt_hash=capability_receipt_hash)

    def authorize_citation(self, transaction: sqlite3.Connection, *, principal_id: str,
                           owner_scope: str, citation_id: str,
                           correlation_id: str):
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if type(transaction) is not sqlite3.Connection or not transaction.in_transaction:
            raise PermissionDenied()
        principal = self._principal(transaction, principal_id, owner_scope, correlation_id)
        current = SQLiteRetrievalCurrentStateAdapter(self._store, transaction)
        citation = current.current(principal, RetrievalResourceKind.CITATION, citation_id)
        service = build_transaction_bound_rag_security_service(self._store, transaction)
        service.authorize_explain_citation(principal, domains=(citation.domain_id,),
                                           citation=citation)
        return current.current(principal, RetrievalResourceKind.CITATION, citation_id)

    def authorize_query_replay_readonly(self, transaction: sqlite3.Connection, *,
                                        principal_id: str, owner_scope: str, request, response):
        """Recheck current original permissions and source ancestry without replay writes."""
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if type(transaction) is not sqlite3.Connection or not transaction.in_transaction:
            raise PermissionDenied()
        principal = self._principal(transaction, principal_id, owner_scope, request['request_id'])
        current = SQLiteRetrievalCurrentStateAdapter(self._store, transaction)
        permissions = SQLiteRetrievalPermissionAdapter(self._store, SystemSecurityClockAdapter(), transaction)
        for index in response['data']['index_snapshots']:
            selected = current.current(principal, RetrievalResourceKind.INDEX, index['index_id'])
            authority = permissions.authority(principal, RetrievalTool.DOMAIN_QUERY,
                                              tuple(request['domains']), index['index_id'])
            RAGSecurityPolicy.revalidate(authority, selected,
                current.current(principal, RetrievalResourceKind.INDEX, index['index_id']))
        for hit in response['data']['hits']:
            source = current.current(principal, RetrievalResourceKind.SOURCE, hit['source_id'])
            if (not source.current_permission or source.tombstoned or source.state != 'active'
                    or source.source_version != hit['source_version'] or source.source_hash != hit['source_hash']):
                raise PermissionDenied()

    def authorize_citation_readonly(self, transaction: sqlite3.Connection, *,
                                    principal_id: str, owner_scope: str,
                                    citation_id: str, correlation_id: str):
        """Revalidate API-258 without producing an audit/event mutation."""
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if type(transaction) is not sqlite3.Connection or not transaction.in_transaction:
            raise PermissionDenied()
        principal = self._principal(transaction, principal_id, owner_scope, correlation_id)
        current_port = SQLiteRetrievalCurrentStateAdapter(self._store, transaction)
        selected = current_port.current(principal, RetrievalResourceKind.CITATION, citation_id)
        permission = SQLiteRetrievalPermissionAdapter(
            self._store, SystemSecurityClockAdapter(), transaction).authority(
                principal, RetrievalTool.EXPLAIN_CITATION,
                (selected.domain_id,), citation_id)
        current = current_port.current(principal, RetrievalResourceKind.CITATION, citation_id)
        RAGSecurityPolicy.revalidate(permission, selected, current)
        return current

    def authorize_maintenance(self, transaction: sqlite3.Connection, *,
                              principal_id: str, owner_scope: str,
                              correlation_id: str, operation: str,
                              resource_kind: str, resource_id: str,
                              expected_version: int,
                              expected_activation_epoch: int,
                              expected_lease_epoch: int,
                              fencing_token: int) -> AuthorizedRAGMaintenance:
        """Return exact current maintenance authority for the C3 public port."""
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if (type(transaction) is not sqlite3.Connection or not transaction.in_transaction
                or resource_kind not in {"source", "index", "job"}
                or any(type(value) is not str or not value for value in
                       (principal_id, owner_scope, correlation_id, operation, resource_id))
                or any(type(value) is not int or value < 0 for value in
                       (expected_version, expected_activation_epoch,
                        expected_lease_epoch, fencing_token))):
            raise PermissionDenied()
        allowed_operations = {
            "source": {"retrieval.source.delete", "retrieval.source.refresh"},
            "index": {"retrieval.index.rebuild", "retrieval.index.compact"},
            "job": {"retrieval.job.cancel", "retrieval.job.retry"},
        }
        if operation not in allowed_operations[resource_kind]:
            raise PermissionDenied()
        security_principal = self._principal(
            transaction, principal_id, owner_scope, correlation_id)
        if resource_kind == "source":
            row = transaction.execute(
                "SELECT domain_id,source_version,version,status FROM retrieval_sources "
                "WHERE deployment_id=? AND owner_scope=? AND source_id=?",
                (self._store.deployment_id, owner_scope, resource_id)).fetchone()
            if row is None or row["status"] in {"deleted"}:
                raise PermissionDenied()
            from .rag_maintenance_dependencies import SQLiteRetrievalMaintenanceTransaction
            guard = SQLiteRetrievalMaintenanceTransaction(
                transaction, self._store.deployment_id).source(resource_id).guard
            domain = transaction.execute("SELECT status FROM retrieval_domains WHERE deployment_id=? "
                "AND owner_scope=? AND domain_id=?", (self._store.deployment_id, owner_scope, row["domain_id"])).fetchone()
            if domain is None or domain[0] != "active":
                raise PermissionDenied()
            required_permission = "retrieval.write"
        elif resource_kind == "index":
            row = transaction.execute(
                "SELECT domain_id,generation,version,source_watermark,activation_epoch,status FROM retrieval_indexes "
                "WHERE deployment_id=? AND owner_scope=? AND index_id=? "
                "ORDER BY active DESC,generation DESC LIMIT 1",
                (self._store.deployment_id, owner_scope, resource_id)).fetchone()
            if row is None or row["status"] == "deleted":
                raise PermissionDenied()
            guard = Guard(int(row["version"]), int(row["source_watermark"]), int(row["generation"]),
                          int(row["activation_epoch"]), 0, 0)
            required_permission = "retrieval.admin"
        else:
            row = transaction.execute(
                "SELECT domain_id,target_generation,version,activation_epoch,lease_epoch,"
                "fencing_token,status FROM retrieval_jobs WHERE deployment_id=? "
                "AND owner_scope=? AND job_id=?",
                (self._store.deployment_id, owner_scope, resource_id)).fetchone()
            if row is None:
                raise PermissionDenied()
            # Reuse the exact persistence decoder: source-backed jobs and index
            # jobs derive their source watermark differently.
            from .rag_maintenance_dependencies import SQLiteRetrievalMaintenanceTransaction
            current_job = SQLiteRetrievalMaintenanceTransaction(
                transaction, self._store.deployment_id).job(resource_id)
            if current_job is None or current_job.owner_scope.value != owner_scope:
                raise PermissionDenied()
            guard = current_job.guard
            required_permission = "retrieval.admin"
        expected = Guard(expected_version, guard.source_version, guard.generation,
                         expected_activation_epoch, expected_lease_epoch, fencing_token)
        if guard != expected:
            raise PermissionDenied()
        capabilities = security_principal.capabilities
        domain_id = str(row["domain_id"])
        required = {"retrieval.domain.select", f"retrieval.domain:{domain_id}",
                    required_permission}
        if not required <= capabilities:
            raise PermissionDenied()
        principal = RetrievalPrincipal(
            principal_id, self._store.deployment_id,
            RetrievalOwnerScope(owner_scope), frozenset(capabilities),
            frozenset({domain_id}))
        permission_snapshot_id = canonical_hash({
            "principal_id": principal_id, "deployment_id": self._store.deployment_id,
            "owner_scope": owner_scope, "operation": operation,
            "resource_kind": resource_kind, "resource_id": resource_id,
            "domain_id": domain_id, "guard": [getattr(guard, name) for name in guard.__slots__],
            "capabilities": sorted(capabilities),
        })
        return AuthorizedRAGMaintenance(
            principal, guard, permission_snapshot_id, operation,
            resource_kind, resource_id)


class SQLiteTrustedOriginCommitAdapter:
    def __init__(self, store) -> None:
        from .rag_transaction import SQLiteTrustedOriginAdapter
        self._store = store
        self._origin = SQLiteTrustedOriginAdapter(store)

    def commit(self, transaction: sqlite3.Connection, *, identity: RawOperationIdentity):
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if type(transaction) is not sqlite3.Connection or not transaction.in_transaction:
            raise PermissionDenied()
        return self._origin.produce_in_transaction(transaction, identity)

    def commit_authoritative_event(self, *, operation_id: str, execution_id: str,
                                   domain_id: str, event_type: str,
                                   correlation_id: str, actor_id: str,
                                   public_data: dict[str, Any]):
        return self._store.commit_authoritative_tool_event(
            operation_id=operation_id, execution_id=execution_id,
            domain_id=domain_id, event_type=event_type,
            correlation_id=correlation_id, actor_id=actor_id,
            public_data=public_data)


class SQLiteRAGSecurityRuntimeFacade:
    """Public store-owned transaction boundary; callers never receive SQLite."""

    def __init__(self, store) -> None:
        self.__store = store

    def authorize_query(self, *, principal_id: str, owner_scope: str,
                        request: dict[str, Any], index_ids: tuple[str, ...]):
        with self.__store._write_lock, self.__store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            result = SQLiteRAGSecurityTransactionAdapter(self.__store).authorize_query(
                tx, principal_id=principal_id, owner_scope=owner_scope,
                request=request, index_ids=index_ids)
            tx.commit()
            return result

    def authorize_provider_query(self, **request: Any):
        with self.__store._write_lock, self.__store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            result = SQLiteRAGSecurityTransactionAdapter(
                self.__store).authorize_provider_query(tx, **request)
            tx.commit()
            return result

    def authorize_citation(self, *, principal_id: str, owner_scope: str,
                           citation_id: str, correlation_id: str):
        with self.__store.connect() as tx:
            tx.execute("PRAGMA query_only=ON")
            tx.execute("BEGIN")
            before = tx.total_changes
            result = SQLiteRAGSecurityTransactionAdapter(
                self.__store).authorize_citation_readonly(
                    tx, principal_id=principal_id, owner_scope=owner_scope,
                    citation_id=citation_id, correlation_id=correlation_id)
            if tx.total_changes != before:
                raise PermissionDenied()
            tx.rollback()
            return result

    def authorize_source_refresh(self, *, principal_id: str, owner_scope: str,
                                 source_id: str, correlation_id: str) -> AuthorizedRAGMaintenance:
        """Recheck current source authority before replay through the same security owner."""
        from .rag_maintenance_dependencies import SQLiteRetrievalMaintenanceTransaction
        with self.__store.connect() as tx:
            tx.execute("PRAGMA query_only=ON")
            tx.execute("BEGIN")
            source = SQLiteRetrievalMaintenanceTransaction(tx, self.__store.deployment_id).source(source_id)
            if source is None or source.owner_scope.value != owner_scope:
                raise PermissionDenied()
            result = SQLiteRAGSecurityTransactionAdapter(self.__store).authorize_maintenance(tx,
                principal_id=principal_id, owner_scope=owner_scope, correlation_id=correlation_id,
                operation="retrieval.source.refresh", resource_kind="source", resource_id=source_id,
                expected_version=source.version, expected_activation_epoch=source.activation_epoch,
                expected_lease_epoch=source.lease_epoch, fencing_token=source.fencing_token)
            tx.rollback()
            return result

    def authorize_maintenance(self, **request: Any) -> AuthorizedRAGMaintenance:
        with self.__store.connect() as tx:
            tx.execute("PRAGMA query_only=ON")
            tx.execute("BEGIN")
            before = tx.total_changes
            result = SQLiteRAGSecurityTransactionAdapter(
                self.__store).authorize_maintenance(tx, **request)
            if tx.total_changes != before:
                raise PermissionDenied()
            tx.rollback()
            return result

    def execute_authorized_maintenance(
            self, *, effect: Callable[[AuthorizedRAGMaintenance, Any], T],
            **request: Any) -> T:
        """Authorize and run C3 through the same accepted SQLite UoW."""
        if not callable(effect):
            raise PermissionDenied()
        from src.adapters.sqlite.rag_maintenance_dependencies import (
            build_transaction_bound_rag_maintenance_uow,
        )
        with self.__store._write_lock, self.__store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            authorized = SQLiteRAGSecurityTransactionAdapter(
                self.__store).authorize_maintenance(tx, **request)
            unit_of_work = build_transaction_bound_rag_maintenance_uow(
                self.__store, tx)
            result = effect(authorized, unit_of_work)
            if tx.in_transaction:
                tx.commit()
            return result


class SQLiteRAGStorageRuntimeAdapter:
    def query_effect_counts(self, transaction: sqlite3.Connection,
                            query_id: str) -> tuple[int, int, int]:
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if type(transaction) is not sqlite3.Connection or not transaction.in_transaction:
            raise PermissionDenied()
        citations = int(transaction.execute(
            "SELECT COUNT(*) FROM retrieval_citations WHERE query_id=?", (query_id,)).fetchone()[0])
        events = int(transaction.execute(
            "SELECT COUNT(*) FROM retrieval_events WHERE stream_id=?",
            ("retrieval-query:" + query_id,)).fetchone()[0])
        projections = int(transaction.execute(
            "SELECT COUNT(*) FROM retrieval_projections WHERE resource_id=?", (query_id,)).fetchone()[0])
        return citations, events, projections


class SQLiteRAGObservabilityRuntimeAdapter:
    def redacted_query_observation(self, transaction: sqlite3.Connection,
                                   query_id: str) -> dict[str, str | int]:
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if type(transaction) is not sqlite3.Connection or not transaction.in_transaction:
            raise PermissionDenied()
        row = transaction.execute(
            "SELECT status,mode,result_fingerprint FROM retrieval_queries WHERE query_id=?",
            (query_id,)).fetchone()
        if row is None:
            raise PermissionDenied()
        citations = int(transaction.execute(
            "SELECT COUNT(*) FROM retrieval_citations WHERE query_id=?", (query_id,)).fetchone()[0])
        security_events = int(transaction.execute(
            "SELECT COUNT(*) FROM domain_events WHERE event_type IN "
            "('security.rag_decision','security.rag_denied') AND payload_json LIKE ?",
            (f'%"resource_id":"{query_id}"%',)).fetchone()[0])
        return {"query_id": query_id, "state": row["status"], "mode": row["mode"],
                "fingerprint": row["result_fingerprint"], "citation_count": citations,
                "security_event_count": security_events}


def build_rag_runtime_ports(store):
    """Public B2 bundle consumed by A/C without direct Store access."""
    return {
        "security": SQLiteRAGSecurityRuntimeFacade(store),
        "trusted_origin_commit": SQLiteTrustedOriginCommitAdapter(store),
        "storage": SQLiteRAGStorageRuntimeAdapter(),
        "observability": SQLiteRAGObservabilityRuntimeAdapter(),
    }
