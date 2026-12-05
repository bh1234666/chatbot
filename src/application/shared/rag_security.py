"""Public authority-backed RAG security composition surface.

The service policy is owned by ``src.application.security.rag``.  This module
adds a sealed composition boundary so callers cannot substitute booleans,
labels, lambdas, or self-attested objects for authoritative adapters.
"""

from __future__ import annotations

from typing import Any

from src.application.security.rag import (
    RAGSecurityService as _PolicyService,
    RetrievalCurrentStatePort,
    RetrievalPermissionPort,
    RetrievalProviderTrustPort,
    RetrievalQuotaPort,
    RetrievalSecurityAuditPort,
    SecurityClockPort,
)
from src.domain.security import PermissionDenied, PrincipalIdentity
from src.domain.security.rag import (
    RAGSecurityPolicy, RetrievalAuthority, RetrievalResourceKind,
    RetrievalResourceSnapshot, RetrievalTool,
)


class RAGSecurityCompositionError(RuntimeError):
    pass


class RAGSecurityService(_PolicyService):
    """Public service constructible only from the six exact concrete adapters."""

    @classmethod
    def _from_sqlite_authority(
            cls, *, permissions: RetrievalPermissionPort,
            current_state: RetrievalCurrentStatePort,
            provider_trust: RetrievalProviderTrustPort,
            quotas: RetrievalQuotaPort,
            audit: RetrievalSecurityAuditPort,
            clock: SecurityClockPort) -> RAGSecurityService:
        # Local import avoids a module cycle while retaining exact-type checks.
        from src.adapters.sqlite.rag_security import (
            SQLiteRetrievalCurrentStateAdapter,
            SQLiteRetrievalPermissionAdapter,
            SQLiteRetrievalProviderTrustAdapter,
            SQLiteRetrievalQuotaAdapter,
            SQLiteRetrievalSecurityAuditAdapter,
            SystemSecurityClockAdapter,
        )
        expected = (
            SQLiteRetrievalPermissionAdapter,
            SQLiteRetrievalCurrentStateAdapter,
            SQLiteRetrievalProviderTrustAdapter,
            SQLiteRetrievalQuotaAdapter,
            SQLiteRetrievalSecurityAuditAdapter,
            SystemSecurityClockAdapter,
        )
        supplied = (permissions, current_state, provider_trust, quotas, audit, clock)
        if tuple(type(item) for item in supplied) != expected:
            raise RAGSecurityCompositionError(
                "RAGSecurityService requires all six exact authoritative adapters")
        return cls(permissions=permissions, current_state=current_state,
                   provider_trust=provider_trust, quotas=quotas,
                   audit=audit, clock=clock)

    def authorize_non_provider_query(
            self, principal: PrincipalIdentity, *, domains: tuple[str, ...],
            selected_resource: RetrievalResourceSnapshot, mode: str,
            policy_fingerprint: str) -> RetrievalAuthority:
        """Authorize exact metadata or policy-gated degraded retrieval.

        ``policy_fingerprint`` is a hash of authoritative deployment policy,
        not a caller assertion.  Provider-free modes never fabricate provider
        evidence.
        """
        resource_id = self._resource_id(selected_resource, "[invalid-query-resource]")
        try:
            if (type(selected_resource) is not RetrievalResourceSnapshot
                    or selected_resource.kind is not RetrievalResourceKind.INDEX
                    or mode not in {"vector", "hybrid", "tree_navigation",
                                    "degraded_full_text", "exact_metadata"}
                    or type(policy_fingerprint) is not str
                    or len(policy_fingerprint) != 64):
                raise PermissionDenied()
            authority = self._authorize(principal, RetrievalTool.DOMAIN_QUERY,
                                        domains, resource_id)
            current = self._current_state.current(
                principal, selected_resource.kind, resource_id)
            RAGSecurityPolicy.revalidate(authority, selected_resource, current)
        except Exception as exc:
            reason = getattr(exc, "code", "FORBIDDEN")
            self._denied_fact(principal, "TOOL-RAG-02", domains, resource_id, reason)
            raise
        self._audit_fact(principal, authority, "TOOL-RAG-02", "allowed",
                         selected_resource.fingerprint, None, policy_fingerprint)
        return authority


def build_rag_security_service(store: Any) -> RAGSecurityService:
    """Public factory used by the final backend/app.py composition owner."""
    from src.adapters.sqlite.rag_security import _build_rag_security_service
    return _build_rag_security_service(store)


def build_transaction_bound_rag_security_service(store: Any, transaction: Any) -> RAGSecurityService:
    """Build the same six concrete ports on one caller-owned atomic boundary."""
    from src.adapters.sqlite.rag_security import build_transaction_bound_rag_security_service as build
    return build(store, transaction)


__all__ = [
    "RAGSecurityService",
    "RAGSecurityCompositionError",
    "RetrievalPermissionPort",
    "RetrievalCurrentStatePort",
    "RetrievalProviderTrustPort",
    "RetrievalQuotaPort",
    "RetrievalSecurityAuditPort",
    "SecurityClockPort",
    "build_rag_security_service",
    "build_transaction_bound_rag_security_service",
]
