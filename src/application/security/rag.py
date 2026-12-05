"""CMP-10 application boundary for RAG authorization and security evidence."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from src.domain.security.model import (
    IdentityEnvelope, PermissionDenied, PrincipalIdentity, SecurityError,
    ValidationError,
)
from src.domain.security.rag import (
    IndexJobDemand, IndexJobLimits, ProviderTrustEvidence, ProviderTrustExpectation, RAGAuditFact,
    RAGDeniedAuditFact,
    RAGSecurityPolicy, RetrievalAuthority, RetrievalResourceKind,
    RetrievalResourceSnapshot, RetrievalTool, canonical_hash,
)


class RetrievalPermissionPort(Protocol):
    def authority(self, principal: PrincipalIdentity, tool: RetrievalTool,
                  domains: tuple[str, ...], resource_id: str) -> RetrievalAuthority: ...


class RetrievalCurrentStatePort(Protocol):
    def current(self, principal: PrincipalIdentity, kind: RetrievalResourceKind,
                resource_id: str) -> RetrievalResourceSnapshot: ...


class RetrievalProviderTrustPort(Protocol):
    def evidence(self, principal: PrincipalIdentity,
                 expected: ProviderTrustExpectation) -> ProviderTrustEvidence: ...


class RetrievalQuotaPort(Protocol):
    def limits(self, principal: PrincipalIdentity,
               domains: tuple[str, ...], job_id: str,
               permission_snapshot_id: str,
               authorization_version: int) -> IndexJobLimits: ...
    def demand(self, principal: PrincipalIdentity,
               domains: tuple[str, ...], job_id: str,
               permission_snapshot_id: str,
               authorization_version: int) -> IndexJobDemand: ...


class RetrievalSecurityAuditPort(Protocol):
    def append(self, fact: RAGAuditFact) -> str: ...
    def append_denial(self, fact: RAGDeniedAuditFact) -> str: ...


class SecurityClockPort(Protocol):
    def now(self) -> datetime: ...


class RAGSecurityService:
    """Authorizes TOOL-RAG-01/02/03 and emits complete redacted audit facts."""

    def __init__(self, *, permissions: RetrievalPermissionPort,
                 current_state: RetrievalCurrentStatePort,
                 provider_trust: RetrievalProviderTrustPort,
                 quotas: RetrievalQuotaPort, audit: RetrievalSecurityAuditPort,
                 clock: SecurityClockPort) -> None:
        self._permissions = permissions
        self._current_state = current_state
        self._provider_trust = provider_trust
        self._quotas = quotas
        self._audit = audit
        self._clock = clock

    def authorize_build_index(self, principal: PrincipalIdentity, *, domains: tuple[str, ...],
                              source: RetrievalResourceSnapshot,
                              job_id: str) -> RetrievalAuthority:
        try:
            if (type(source) is not RetrievalResourceSnapshot
                    or source.kind is not RetrievalResourceKind.SOURCE):
                raise ValidationError("build_index authority requires a source")
            authority = self._authorize(principal, RetrievalTool.BUILD_INDEX,
                                        domains, source.identity.resource_id)
            current = self._current_state.current(principal, source.kind,
                                                  source.identity.resource_id)
            RAGSecurityPolicy.revalidate(authority, source, current)
            limits = self._quotas.limits(
                principal, domains, job_id, authority.permission_snapshot_id,
                authority.authorization_version)
            demand = self._quotas.demand(
                principal, domains, job_id, authority.permission_snapshot_id,
                authority.authorization_version)
            decision = RAGSecurityPolicy.require_job_limits(
                authority, job_id=job_id, demand=demand, limits=limits)
            if decision != "execute":
                raise PermissionDenied()
        except SecurityError as exc:
            self._denied_fact(principal, "TOOL-RAG-01", domains,
                              self._resource_id(source, job_id), exc.code)
            raise
        self._audit_fact(principal, authority, "TOOL-RAG-01", "allowed",
                         source.fingerprint, None,
                         canonical_hash([demand.fingerprint, limits.fingerprint]))
        return authority

    def authorize_domain_query(self, principal: PrincipalIdentity, *, domains: tuple[str, ...],
                               selected_resource: RetrievalResourceSnapshot,
                               endpoint_id: str,
                               endpoint_version: int, provider_ref: str,
                               model: str, model_version: str, dimensions: int,
                               normalization: str, data_egress_class: str,
                               request_fingerprint: str,
                               capability_receipt_hash: str) -> RetrievalAuthority:
        resource_id = self._resource_id(selected_resource, "[invalid-query-resource]")
        try:
            if (type(selected_resource) is not RetrievalResourceSnapshot
                    or selected_resource.kind is not RetrievalResourceKind.INDEX):
                raise ValidationError("domain query requires a selected current index snapshot")
            authority = self._authorize(principal, RetrievalTool.DOMAIN_QUERY,
                                        domains, resource_id)
            current = self._current_state.current(
                principal, selected_resource.kind, resource_id)
            RAGSecurityPolicy.revalidate(authority, selected_resource, current)
            expected = ProviderTrustExpectation(
                endpoint_id, endpoint_version, provider_ref, model, model_version,
                dimensions, normalization, data_egress_class,
                request_fingerprint, capability_receipt_hash)
            evidence = self._provider_trust.evidence(principal, expected)
            RAGSecurityPolicy.require_provider_trust(
                evidence, expected, now=self._clock.now())
        except SecurityError as exc:
            self._denied_fact(principal, "TOOL-RAG-02", domains,
                              resource_id, exc.code)
            raise
        self._audit_fact(principal, authority, "TOOL-RAG-02", "allowed", None,
                         evidence.fingerprint, None)
        return authority

    def authorize_explain_citation(self, principal: PrincipalIdentity, *,
                                   domains: tuple[str, ...],
                                   citation: RetrievalResourceSnapshot) -> RetrievalAuthority:
        try:
            if (type(citation) is not RetrievalResourceSnapshot
                    or citation.kind is not RetrievalResourceKind.CITATION):
                raise ValidationError("explain_citation authority requires a citation")
            authority = self._authorize(principal, RetrievalTool.EXPLAIN_CITATION,
                                        domains, citation.identity.resource_id)
            current = self._current_state.current(principal, citation.kind,
                                                  citation.identity.resource_id)
            RAGSecurityPolicy.revalidate(authority, citation, current)
        except SecurityError as exc:
            self._denied_fact(principal, "TOOL-RAG-03", domains,
                              self._resource_id(citation, "[invalid-citation]"), exc.code)
            raise
        self._audit_fact(principal, authority, "TOOL-RAG-03", "allowed",
                         citation.fingerprint, None, None)
        return authority

    def revalidate_result_chain(self, principal: PrincipalIdentity,
                                authority: RetrievalAuthority,
                                snapshots: tuple[RetrievalResourceSnapshot, ...]) -> str:
        domains = authority.domains if type(authority) is RetrievalAuthority else ("[invalid-domain]",)
        resource_id = (authority.identity.resource_id
                       if type(authority) is RetrievalAuthority else "[invalid-chain]")
        try:
            if (type(snapshots) is not tuple or len(snapshots) != 4
                    or any(type(item) is not RetrievalResourceSnapshot for item in snapshots)
                    or len({(item.kind, item.identity.resource_id) for item in snapshots}) != len(snapshots)):
                raise ValidationError("result-chain snapshots must contain one exact source/index/chunk/citation chain")
            RAGSecurityPolicy.authorize(principal, authority, now=self._clock.now())
            current_snapshots = []
            for expected in snapshots:
                current = self._current_state.current(
                    principal, expected.kind, expected.identity.resource_id)
                RAGSecurityPolicy.revalidate(authority, expected, current)
                current_snapshots.append(current)
            current_chain = tuple(current_snapshots)
            RAGSecurityPolicy.require_result_chain(authority, current_chain)
            fingerprint = canonical_hash([item.fingerprint for item in current_chain])
        except SecurityError as exc:
            self._denied_fact(principal, "retrieval.result_chain", domains,
                              resource_id, exc.code)
            raise
        self._audit_fact(principal, authority, "retrieval.result_chain",
                         "allowed", fingerprint, None, None)
        return fingerprint

    def authorize_cancel_index_job(self, principal: PrincipalIdentity, *,
                                   domains: tuple[str, ...], job_id: str) -> RetrievalAuthority:
        try:
            authority = self._authorize(principal, RetrievalTool.BUILD_INDEX,
                                        domains, job_id)
            limits = self._quotas.limits(
                principal, domains, job_id, authority.permission_snapshot_id,
                authority.authorization_version)
            demand = self._quotas.demand(
                principal, domains, job_id, authority.permission_snapshot_id,
                authority.authorization_version)
            decision = RAGSecurityPolicy.require_job_limits(
                authority, job_id=job_id, demand=demand, limits=limits)
            if decision != "cancel":
                raise PermissionDenied()
        except SecurityError as exc:
            self._denied_fact(principal, "retrieval.index_job.cancel", domains,
                              job_id, exc.code)
            raise
        self._audit_fact(principal, authority, "retrieval.index_job.cancel",
                         "canceled", None, None,
                         canonical_hash([demand.fingerprint, limits.fingerprint]))
        return authority

    def _authorize(self, principal: PrincipalIdentity, tool: RetrievalTool,
                   domains: tuple[str, ...], resource_id: str) -> RetrievalAuthority:
        authority = self._permissions.authority(principal, tool, domains, resource_id)
        if (type(authority) is not RetrievalAuthority or authority.tool is not tool
                or authority.domains != domains
                or authority.identity.resource_id != resource_id):
            raise PermissionDenied()
        RAGSecurityPolicy.authorize(principal, authority, now=self._clock.now())
        return authority

    def _audit_fact(self, principal: PrincipalIdentity,
                    authority: RetrievalAuthority, action: str, decision: str,
                    resource_fingerprint: str | None,
                    provider_fingerprint: str | None,
                    quota_fingerprint: str | None) -> None:
        now = self._clock.now()
        fact = RAGAuditFact(
            audit_id=f"rag-audit-{canonical_hash([principal.principal_id, action, authority.permission_snapshot_id, now.isoformat()])[:40]}",
            identity=authority.identity, action=action, decision=decision,
            reason_codes=("CURRENT_PERMISSION", "DEPLOYMENT_OWNER_DOMAIN_SCOPE"),
            domains=authority.domains,
            permission_snapshot_id=authority.permission_snapshot_id,
            resource_fingerprint=resource_fingerprint,
            provider_fingerprint=provider_fingerprint,
            quota_fingerprint=quota_fingerprint, occurred_at=now)
        receipt = self._audit.append(fact)
        if type(receipt) is not str or not receipt:
            raise PermissionDenied()

    def _denied_fact(self, principal: PrincipalIdentity, action: str,
                     domains: tuple[str, ...], resource_id: str,
                     reason_code: str) -> None:
        if type(principal) is not PrincipalIdentity:
            raise PermissionDenied()
        safe_domains = self._safe_domains(domains)
        safe_resource_id = (resource_id if type(resource_id) is str and resource_id
                            else "[invalid-resource]")
        safe_action = action if type(action) is str and action else "retrieval.denied"
        safe_reason = (reason_code if type(reason_code) is str and reason_code
                       else "FORBIDDEN")
        now = self._clock.now()
        identity = IdentityEnvelope(
            principal.identity.deployment_id, principal.identity.owner_scope,
            principal.identity.correlation_id, safe_resource_id)
        fact = RAGDeniedAuditFact(
            audit_id=f"rag-denied-{canonical_hash([principal.principal_id, safe_action, safe_domains, safe_resource_id, safe_reason, now.isoformat()])[:40]}",
            identity=identity, action=safe_action, reason_code=safe_reason,
            domains=safe_domains,
            request_fingerprint=canonical_hash([
                principal.principal_id, safe_action, safe_domains,
                safe_resource_id, safe_reason]),
            occurred_at=now)
        receipt = self._audit.append_denial(fact)
        if type(receipt) is not str or not receipt:
            raise PermissionDenied()

    @staticmethod
    def _resource_id(value: object, fallback: str) -> str:
        if (type(value) is RetrievalResourceSnapshot
                and type(value.identity) is IdentityEnvelope):
            return value.identity.resource_id
        return fallback

    @staticmethod
    def _safe_domains(domains: object) -> tuple[str, ...]:
        if (type(domains) is tuple and 1 <= len(domains) <= 32
                and len(set(domains)) == len(domains)
                and all(type(item) is str and 1 <= len(item) <= 80 for item in domains)):
            return domains
        return ("[invalid-domain]",)
