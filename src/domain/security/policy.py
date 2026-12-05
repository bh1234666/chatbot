"""CMP-10 authentication, authorization, CSRF, and invariant policies."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timezone
from typing import Final

from .model import (
    AuthenticatedSession,
    AuthenticationRequired,
    ConcurrencyStamp,
    CsrfProof,
    LocalBootstrapProof,
    ManualRealSendConsent,
    PermissionDenied,
    PermissionRule,
    PrincipalIdentity,
    ProhibitedAction,
    QQDeliveryIntent,
    QQPartKind,
    QQPolicyEvidence,
    QQProviderMode,
    QQSendAuthorization,
    Role,
    SessionState,
    VersionConflict,
)


_PROHIBITED: Final[frozenset[ProhibitedAction]] = frozenset(ProhibitedAction)


def csrf_fingerprint(token: str) -> str:
    if not isinstance(token, str) or len(token) < 16:
        raise PermissionDenied()
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def bootstrap_nonce_fingerprint(nonce: str) -> str:
    if not isinstance(nonce, str) or nonce == "":
        raise PermissionDenied()
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


class LocalBootstrapPolicy:
    @staticmethod
    def require(proof: LocalBootstrapProof, *, supplied_nonce: str,
                expected_identity) -> None:
        if not proof.loopback or proof.identity != expected_identity:
            raise PermissionDenied()
        try:
            supplied = bootstrap_nonce_fingerprint(supplied_nonce)
        except (UnicodeError, PermissionDenied):
            raise PermissionDenied() from None
        if not hmac.compare_digest(supplied, proof.nonce_fingerprint):
            raise PermissionDenied()


class AuthenticationPolicy:
    @staticmethod
    def require_active(session: AuthenticatedSession, *, now: datetime) -> PrincipalIdentity:
        instant = now.astimezone(timezone.utc) if now.tzinfo is not None else None
        if instant is None or session.state is not SessionState.ACTIVE or instant >= session.expires_at:
            raise AuthenticationRequired()
        return session.principal


class AuthorizationPolicy:
    """Deny-by-default role and owner-scope enforcement."""

    @staticmethod
    def _effective_roles(principal: PrincipalIdentity) -> frozenset[Role]:
        roles = set(principal.roles)
        if roles.intersection({Role.OPERATOR, Role.OWNER, Role.ADMIN, Role.AUTHORIZED_SENDER}):
            roles.add(Role.AUTHENTICATED)
        return frozenset(roles)

    def require(self, principal: PrincipalIdentity | None, rule: PermissionRule,
                *, csrf_proof: CsrfProof | None = None, supplied_csrf: str | None = None) -> None:
        if principal is None:
            raise AuthenticationRequired()
        if principal.identity.deployment_id != rule.identity.deployment_id:
            raise PermissionDenied()
        if not principal.identity.owner_scope.contains(rule.target_scope):
            raise PermissionDenied()
        if rule.resource_owner_required and principal.identity.owner_scope != rule.target_scope:
            raise PermissionDenied()
        if rule.required_role not in self._effective_roles(principal):
            raise PermissionDenied()
        if rule.browser_state_change:
            CsrfPolicy.require(rule.identity, csrf_proof, supplied_csrf)


class CsrfPolicy:
    @staticmethod
    def require(identity, proof: CsrfProof | None, supplied_token: str | None) -> None:
        if proof is None or supplied_token is None or proof.identity != identity:
            raise PermissionDenied()
        try:
            supplied = csrf_fingerprint(supplied_token)
        except (UnicodeError, PermissionDenied):
            raise PermissionDenied() from None
        if not hmac.compare_digest(supplied, proof.token_fingerprint):
            raise PermissionDenied()


class ConcurrencyPolicy:
    @staticmethod
    def require(expected: ConcurrencyStamp, current: ConcurrencyStamp) -> None:
        if expected != current:
            raise VersionConflict()


class EventSequencePolicy:
    @staticmethod
    def require_next(*, previous_stream_seq: int, next_stream_seq: int,
                     previous_correlation_id: str, next_correlation_id: str) -> None:
        if next_stream_seq != previous_stream_seq + 1:
            raise VersionConflict()
        if next_correlation_id != previous_correlation_id:
            raise VersionConflict()


class ProhibitedActionPolicy:
    @staticmethod
    def require_allowed(action: ProhibitedAction | str) -> None:
        try:
            normalized = action if isinstance(action, ProhibitedAction) else ProhibitedAction(action)
        except (TypeError, ValueError):
            raise PermissionDenied() from None
        if normalized in _PROHIBITED:
            raise PermissionDenied()


class QQDeliveryPolicy:
    """Permit QQ sending only after every declared defensive gate is satisfied."""

    _PART_CAPABILITY: Final[dict[QQPartKind, str]] = {
        QQPartKind.TEXT: "send_text",
        QQPartKind.IMAGE: "send_image",
        QQPartKind.FILE: "send_file",
        QQPartKind.VOICE: "send_voice",
    }

    @classmethod
    def validate_base(cls, *, principal: PrincipalIdentity, intent: QQDeliveryIntent,
                      evidence: QQPolicyEvidence) -> str:
        """Validate every non-consent gate and return the bound payload hash."""
        if (type(principal) is not PrincipalIdentity or type(intent) is not QQDeliveryIntent
                or type(evidence) is not QQPolicyEvidence):
            raise PermissionDenied()
        if Role.AUTHORIZED_SENDER not in AuthorizationPolicy._effective_roles(principal):
            raise PermissionDenied()
        if "risk.external_write.qq" not in principal.capabilities:
            raise PermissionDenied()
        if (principal.identity.deployment_id != intent.identity.deployment_id
                or not principal.identity.owner_scope.contains(intent.identity.owner_scope)):
            raise PermissionDenied()
        if evidence.endpoint_version != intent.expected_endpoint_version:
            raise VersionConflict()
        required_capabilities = {cls._PART_CAPABILITY[part.kind] for part in intent.parts}
        if not required_capabilities.issubset(evidence.endpoint_capabilities):
            raise PermissionDenied()
        mandatory = (
            evidence.outbound_enabled,
            evidence.policy_ready,
            not evidence.emergency_stop,
            evidence.recipient_granted,
            evidence.grant_version_current,
            evidence.reply_target_authorized,
            evidence.content_allowed,
            evidence.content_provenance_trusted,
            evidence.attachments_allowed,
            evidence.attachments_committed_hash_verified,
            evidence.rate_allowed,
            evidence.resource_quota_available,
            evidence.idempotency_bound,
            evidence.audit_ready,
        )
        if not all(mandatory):
            raise PermissionDenied()
        if "all" in intent.mentions and not evidence.mention_all_granted:
            raise PermissionDenied()
        if evidence.approval_required and not evidence.approval_matches:
            raise PermissionDenied()
        return intent.payload_hash(render_policy_version=evidence.render_policy_version)

    @classmethod
    def authorize(cls, *, principal: PrincipalIdentity, intent: QQDeliveryIntent,
                  evidence: QQPolicyEvidence, now: datetime,
                  manual_consent: ManualRealSendConsent | None = None) -> QQSendAuthorization:
        payload_hash = cls.validate_base(principal=principal, intent=intent, evidence=evidence)
        if evidence.provider_mode is QQProviderMode.REAL:
            cls._require_manual_real_send(
                principal=principal, intent=intent, payload_hash=payload_hash,
                consent=manual_consent, now=now,
            )
        return QQSendAuthorization(
            identity=intent.identity,
            client_delivery_id=intent.client_delivery_id,
            payload_hash=payload_hash,
            provider_mode=evidence.provider_mode,
            recipient_fingerprint=intent.recipient.fingerprint,
            render_policy_version=evidence.render_policy_version,
            manual_consent_id=(manual_consent.consent_id
                               if evidence.provider_mode is QQProviderMode.REAL
                               and manual_consent is not None else None),
        )

    @staticmethod
    def _require_manual_real_send(*, principal: PrincipalIdentity,
                                  intent: QQDeliveryIntent, payload_hash: str,
                                  consent: ManualRealSendConsent | None,
                                  now: datetime) -> None:
        instant = (now.astimezone(timezone.utc)
                   if type(now) is datetime and now.tzinfo is not None else None)
        harmless_text = (len(intent.parts) == 1
                         and intent.parts[0].kind is QQPartKind.TEXT
                         and bool(intent.parts[0].text))
        if (instant is None or type(consent) is not ManualRealSendConsent or not consent.consumed
                or not consent.harmless_text_only or not harmless_text
                or consent.consumed_at != instant
                or consent.consumed_by_principal_id != principal.principal_id
                or consent.supervisor_principal_id != principal.principal_id
                or consent.consume_fencing_token <= 0
                or instant < consent.issued_at or instant >= consent.expires_at
                or consent.owner_scope != principal.identity.owner_scope
                or consent.endpoint_id != intent.endpoint_id
                or consent.recipient_fingerprint != intent.recipient.fingerprint
                or consent.payload_hash != payload_hash):
            raise PermissionDenied()
