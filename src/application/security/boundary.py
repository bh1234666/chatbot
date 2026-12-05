"""Stateless CMP-10 application boundary for ingress and policy decisions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
from types import MappingProxyType
from typing import Any, Mapping, Protocol

from src.domain.security import (
    CONTRACT_VERSION, AuthorizationPolicy, CsrfProof, IdentityEnvelope,
    LocalBootstrapPolicy, LocalBootstrapProof, OwnerScope, PermissionDenied,
    PermissionRule, PrincipalIdentity,
    ManualRealSendConsent, ProhibitedAction, ProhibitedActionPolicy,
    QQDeliveryIntent, QQDeliveryPolicy, QQPolicyEvidence, QQProviderMode,
    QQRecipient, QQSendAuthorization, REDACTED, Role, ValidationError, redact,
    require_closed, require_contract_version,
    require_nonnegative_integer, require_string, require_uuid, validate_auth_input,
)
from .ports import ManualRealSendConsentPort


def _exact_bool(value: Any, name: str) -> None:
    if type(value) is not bool:
        raise ValidationError(f"{name} must be an exact boolean")


def _nonnegative(value: Any, name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValidationError(f"{name} must be a nonnegative integer")


def _require_consumed_consent_successor(
        value: Any, *, consent_id: str, expected_version: int,
        principal: PrincipalIdentity, intent: QQDeliveryIntent,
        payload_hash: str, now: datetime) -> ManualRealSendConsent:
    """Fail closed unless a consent port returns the exact consumed successor fact."""
    if type(value) is not ManualRealSendConsent or type(now) is not datetime or now.tzinfo is None:
        raise ValidationError("manual consent port returned an undeclared runtime type")
    instant = now.astimezone(timezone.utc)
    if (type(value.consent_id) is not str or value.consent_id != consent_id
            or type(value.version) is not int or value.version != expected_version + 1
            or not value.consumed
            or type(value.consumed_at) is not datetime
            or value.consumed_at != instant
            or type(value.consumed_by_principal_id) is not str
            or value.consumed_by_principal_id != principal.principal_id
            or type(value.supervisor_principal_id) is not str
            or value.supervisor_principal_id != principal.principal_id
            or type(value.owner_scope) is not OwnerScope
            or value.owner_scope != principal.identity.owner_scope
            or type(value.endpoint_id) is not str
            or value.endpoint_id != intent.endpoint_id
            or type(value.recipient_fingerprint) is not str
            or value.recipient_fingerprint != intent.recipient.fingerprint
            or type(value.payload_hash) is not str
            or value.payload_hash != payload_hash
            or type(value.consume_fencing_token) is not int
            or value.consume_fencing_token != 1
            or type(value.one_shot) is not bool or value.one_shot is not True
            or type(value.harmless_text_only) is not bool or value.harmless_text_only is not True
            or type(value.issued_at) is not datetime or type(value.expires_at) is not datetime
            or instant < value.issued_at or instant >= value.expires_at):
        raise ValidationError("manual consent port returned an inconsistent successor fact")
    return value


@dataclass(frozen=True, slots=True)
class MutationHeaders:
    contract_version: str
    csrf_token: str
    idempotency_key: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> MutationHeaders:
        require_closed(value, {"X-Contract-Version", "X-CSRF-Token", "Idempotency-Key"},
                       name="headers")
        return cls(
            require_contract_version(value.get("X-Contract-Version")),
            require_string(value.get("X-CSRF-Token"), name="X-CSRF-Token", minimum=16),
            require_string(value.get("Idempotency-Key"), name="Idempotency-Key", minimum=8, maximum=200),
        )


@dataclass(frozen=True, slots=True)
class MutationRequest:
    request_id: str
    expected_version: int | None
    input: Mapping[str, Any]

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> MutationRequest:
        if not isinstance(value, Mapping):
            raise ValidationError("request body must be an object")
        require_closed(value, {"request_id", "expected_version", "input"}, name="request body")
        if "request_id" not in value or "input" not in value:
            raise ValidationError("request_id and input are required")
        expected = value.get("expected_version")
        if expected is not None:
            expected = require_nonnegative_integer(expected, name="expected_version")
        return cls(require_uuid(value["request_id"], name="request_id"), expected,
                   MappingProxyType(validate_auth_input(value["input"])))


@dataclass(frozen=True, slots=True)
class QueryRequest:
    contract_version: str
    resource_id: str
    cursor: str | None = None
    limit: int = 50

    @classmethod
    def from_mapping(cls, *, headers: Mapping[str, Any], path: Mapping[str, Any],
                     query: Mapping[str, Any], resource_name: str) -> QueryRequest:
        require_closed(headers, {"X-Contract-Version"}, name="headers")
        require_closed(path, {resource_name}, name="path")
        require_closed(query, {"cursor", "limit"}, name="query")
        resource_id = require_string(path.get(resource_name), name=resource_name, minimum=1)
        cursor = query.get("cursor")
        if cursor is not None:
            cursor = require_string(cursor, name="cursor")
        limit = query.get("limit", 50)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise ValidationError("limit must be an integer from 1 through 200")
        return cls(require_contract_version(headers.get("X-Contract-Version")), resource_id, cursor, limit)


@dataclass(frozen=True, slots=True)
class SnapshotQueryRequest:
    contract_version: str
    cursor: str | None = None
    limit: int = 50

    @classmethod
    def from_mapping(cls, *, headers: Mapping[str, Any],
                     query: Mapping[str, Any]) -> SnapshotQueryRequest:
        require_closed(headers, {"X-Contract-Version"}, name="headers")
        require_closed(query, {"cursor", "limit"}, name="query")
        cursor = query.get("cursor")
        if cursor is not None:
            cursor = require_string(cursor, name="cursor")
        limit = query.get("limit", 50)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise ValidationError("limit must be an integer from 1 through 200")
        return cls(require_contract_version(headers.get("X-Contract-Version")), cursor, limit)


def idempotency_request_hash(*, principal_id: str, method: str, path: str,
                             body: Mapping[str, Any]) -> str:
    """Bind an idempotency identity to principal, route, and canonical input."""
    material = {"principal_id": principal_id, "method": method.upper(), "path": path, "body": body}
    try:
        canonical = json.dumps(material, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise ValidationError("request is not canonical finite JSON") from None
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class BoundaryDecision:
    identity: IdentityEnvelope
    principal_id: str
    required_role: Role
    target_scope: str


@dataclass(frozen=True, slots=True)
class QQEndpointPolicyResult:
    provider_mode: QQProviderMode
    endpoint_version: int
    outbound_enabled: bool
    policy_ready: bool
    emergency_stop: bool
    capabilities: frozenset[str]

    def __post_init__(self) -> None:
        if type(self.provider_mode) is not QQProviderMode:
            raise ValidationError("provider_mode must be a declared QQProviderMode")
        _nonnegative(self.endpoint_version, "endpoint_version")
        _exact_bool(self.outbound_enabled, "outbound_enabled")
        _exact_bool(self.policy_ready, "policy_ready")
        _exact_bool(self.emergency_stop, "emergency_stop")
        if (type(self.capabilities) is not frozenset
                or any(type(value) is not str or not value for value in self.capabilities)):
            raise ValidationError("capabilities must be a frozenset of nonempty strings")


@dataclass(frozen=True, slots=True)
class QQRecipientPolicyResult:
    granted: bool
    grant_version_current: bool
    reply_target_authorized: bool
    mention_all_granted: bool

    def __post_init__(self) -> None:
        _exact_bool(self.granted, "granted")
        _exact_bool(self.grant_version_current, "grant_version_current")
        _exact_bool(self.reply_target_authorized, "reply_target_authorized")
        _exact_bool(self.mention_all_granted, "mention_all_granted")


@dataclass(frozen=True, slots=True)
class QQContentPolicyResult:
    allowed: bool
    trusted_provenance: bool
    render_policy_version: int

    def __post_init__(self) -> None:
        _exact_bool(self.allowed, "allowed")
        _exact_bool(self.trusted_provenance, "trusted_provenance")
        _nonnegative(self.render_policy_version, "render_policy_version")


@dataclass(frozen=True, slots=True)
class QQAttachmentPolicyResult:
    allowed: bool
    committed_hash_verified: bool

    def __post_init__(self) -> None:
        _exact_bool(self.allowed, "allowed")
        _exact_bool(self.committed_hash_verified, "committed_hash_verified")


@dataclass(frozen=True, slots=True)
class QQRatePolicyResult:
    allowed: bool
    resource_quota_available: bool

    def __post_init__(self) -> None:
        _exact_bool(self.allowed, "allowed")
        _exact_bool(self.resource_quota_available, "resource_quota_available")


@dataclass(frozen=True, slots=True)
class QQApprovalPolicyResult:
    required: bool
    matches: bool

    def __post_init__(self) -> None:
        _exact_bool(self.required, "required")
        _exact_bool(self.matches, "matches")


class QQEndpointPolicyPort(Protocol):
    def inspect(self, principal: PrincipalIdentity,
                intent: QQDeliveryIntent) -> QQEndpointPolicyResult: ...


class QQRecipientPolicyPort(Protocol):
    def evaluate(self, principal: PrincipalIdentity,
                 intent: QQDeliveryIntent) -> QQRecipientPolicyResult: ...


class QQContentPolicyPort(Protocol):
    def evaluate(self, principal: PrincipalIdentity,
                 intent: QQDeliveryIntent) -> QQContentPolicyResult: ...


class QQAttachmentPolicyPort(Protocol):
    def evaluate(self, principal: PrincipalIdentity,
                 intent: QQDeliveryIntent) -> QQAttachmentPolicyResult: ...


class QQRateLimitPort(Protocol):
    def evaluate(self, principal: PrincipalIdentity,
                 intent: QQDeliveryIntent) -> QQRatePolicyResult: ...


class QQApprovalPolicyPort(Protocol):
    def evaluate(self, principal: PrincipalIdentity, intent: QQDeliveryIntent,
                 payload_hash: str) -> QQApprovalPolicyResult: ...


class QQIdempotencyPolicyPort(Protocol):
    def is_bound(self, principal: PrincipalIdentity, intent: QQDeliveryIntent,
                 payload_hash: str) -> bool: ...


class QQAuditPolicyPort(Protocol):
    def ready(self, principal: PrincipalIdentity, intent: QQDeliveryIntent,
              payload_hash: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class QQDefensivePorts:
    endpoint: QQEndpointPolicyPort
    recipient: QQRecipientPolicyPort
    content: QQContentPolicyPort
    attachment: QQAttachmentPolicyPort
    rate: QQRateLimitPort
    approval: QQApprovalPolicyPort
    idempotency: QQIdempotencyPolicyPort
    audit: QQAuditPolicyPort
    manual_consent: ManualRealSendConsentPort | None = None


class SecurityBoundary:
    """Validate ingress and enforce the declared policy before state access."""

    def __init__(self) -> None:
        self._authorization = AuthorizationPolicy()

    def authorize(self, *, principal: PrincipalIdentity | None, identity: IdentityEnvelope,
                  required_role: Role, target_scope, browser_state_change: bool,
                  resource_owner_required: bool = False, csrf_proof: CsrfProof | None = None,
                  supplied_csrf: str | None = None) -> BoundaryDecision:
        rule = PermissionRule(identity, required_role, target_scope, browser_state_change,
                              resource_owner_required)
        self._authorization.require(principal, rule, csrf_proof=csrf_proof,
                                    supplied_csrf=supplied_csrf)
        assert principal is not None
        return BoundaryDecision(identity, principal.principal_id, required_role, target_scope.value)

    @staticmethod
    def authorize_local_bootstrap(*, proof: LocalBootstrapProof, supplied_nonce: str,
                                  identity: IdentityEnvelope) -> BoundaryDecision:
        LocalBootstrapPolicy.require(proof, supplied_nonce=supplied_nonce,
                                     expected_identity=identity)
        return BoundaryDecision(identity, "local-bootstrap", Role.LOCAL_BOOTSTRAP,
                                identity.owner_scope.value)

    @staticmethod
    def reject_prohibited_action(action: ProhibitedAction | str) -> None:
        ProhibitedActionPolicy.require_allowed(action)

    def authorize_qq_delivery(self, *, principal: PrincipalIdentity | None,
                              intent: QQDeliveryIntent,
                              csrf_proof: CsrfProof | None,
                              supplied_csrf: str | None,
                              ports: QQDefensivePorts,
                              now: datetime,
                              manual_consent_id: str | None = None,
                              manual_consent_version: int | None = None) -> QQSendAuthorization:
        """Return authorization facts only; never calls a QQ provider."""
        if (type(principal) is not PrincipalIdentity or type(intent) is not QQDeliveryIntent
                or type(ports) is not QQDefensivePorts or type(csrf_proof) is not CsrfProof
                or type(now) is not datetime
                or type(principal.identity) is not IdentityEnvelope
                or type(principal.identity.owner_scope) is not OwnerScope
                or type(intent.identity) is not IdentityEnvelope
                or type(intent.identity.owner_scope) is not OwnerScope
                or type(intent.recipient) is not QQRecipient
                or type(principal.principal_id) is not str
                or type(intent.endpoint_id) is not str
                or type(intent.client_delivery_id) is not str):
            raise ValidationError("QQ authorization received an undeclared trusted runtime type")
        self.authorize(
            principal=principal, identity=intent.identity,
            required_role=Role.AUTHORIZED_SENDER,
            target_scope=intent.identity.owner_scope,
            browser_state_change=True,
            csrf_proof=csrf_proof, supplied_csrf=supplied_csrf,
        )
        assert principal is not None
        endpoint = ports.endpoint.inspect(principal, intent)
        recipient = ports.recipient.evaluate(principal, intent)
        content = ports.content.evaluate(principal, intent)
        attachment = ports.attachment.evaluate(principal, intent)
        rate = ports.rate.evaluate(principal, intent)
        expected_results = (
            (endpoint, QQEndpointPolicyResult),
            (recipient, QQRecipientPolicyResult),
            (content, QQContentPolicyResult),
            (attachment, QQAttachmentPolicyResult),
            (rate, QQRatePolicyResult),
        )
        if any(type(value) is not expected for value, expected in expected_results):
            raise ValidationError("QQ policy port returned an undeclared runtime type")
        payload_hash = intent.payload_hash(render_policy_version=content.render_policy_version)
        approval = ports.approval.evaluate(principal, intent, payload_hash)
        if type(approval) is not QQApprovalPolicyResult:
            raise ValidationError("QQ approval port returned an undeclared runtime type")
        idempotency_bound = ports.idempotency.is_bound(principal, intent, payload_hash)
        audit_ready = ports.audit.ready(principal, intent, payload_hash)
        _exact_bool(idempotency_bound, "idempotency_bound")
        _exact_bool(audit_ready, "audit_ready")
        evidence = QQPolicyEvidence(
            provider_mode=endpoint.provider_mode,
            endpoint_version=endpoint.endpoint_version,
            outbound_enabled=endpoint.outbound_enabled,
            policy_ready=endpoint.policy_ready,
            emergency_stop=endpoint.emergency_stop,
            endpoint_capabilities=endpoint.capabilities,
            recipient_granted=recipient.granted,
            grant_version_current=recipient.grant_version_current,
            reply_target_authorized=recipient.reply_target_authorized,
            mention_all_granted=recipient.mention_all_granted,
            content_allowed=content.allowed,
            content_provenance_trusted=content.trusted_provenance,
            attachments_allowed=attachment.allowed,
            attachments_committed_hash_verified=attachment.committed_hash_verified,
            rate_allowed=rate.allowed,
            resource_quota_available=rate.resource_quota_available,
            approval_required=approval.required,
            approval_matches=approval.matches,
            idempotency_bound=idempotency_bound,
            audit_ready=audit_ready,
            render_policy_version=content.render_policy_version,
        )
        consumed_consent = None
        if evidence.provider_mode is QQProviderMode.REAL:
            QQDeliveryPolicy.validate_base(principal=principal, intent=intent, evidence=evidence)
            if (ports.manual_consent is None or type(manual_consent_id) is not str
                    or not manual_consent_id or type(manual_consent_version) is not int
                    or manual_consent_version < 0):
                raise ValidationError("real provider requires an authoritative consent identity and version")
            try:
                returned_consent = ports.manual_consent.compare_and_consume(
                    consent_id=manual_consent_id,
                    expected_version=manual_consent_version,
                    owner_scope=principal.identity.owner_scope,
                    endpoint_id=intent.endpoint_id,
                    recipient_fingerprint=intent.recipient.fingerprint,
                    payload_hash=payload_hash,
                    supervisor_principal_id=principal.principal_id,
                    now=now,
                )
            except (ValidationError, PermissionDenied):
                raise
            except Exception:
                raise ValidationError("manual consent compare-and-consume failed closed") from None
            consumed_consent = _require_consumed_consent_successor(
                returned_consent,
                consent_id=manual_consent_id,
                expected_version=manual_consent_version,
                principal=principal,
                intent=intent,
                payload_hash=payload_hash,
                now=now,
            )
        return QQDeliveryPolicy.authorize(
            principal=principal, intent=intent, evidence=evidence, now=now,
            manual_consent=consumed_consent,
        )

    @staticmethod
    def public_observation(fields: Mapping[str, Any]) -> Mapping[str, Any]:
        if not isinstance(fields, Mapping):
            raise ValidationError("structured observation must be an object")
        safe = redact(_project_public_observation(fields))
        if not isinstance(safe, Mapping):
            raise ValidationError("structured observation must be an object")
        return MappingProxyType(dict(safe))


_PROTECTED_OBSERVATION_PARTS = (
    "text", "content", "message", "payload", "body", "prompt", "recipient",
    "group_id", "user_id", "path", "filename", "file_name", "artifact_path",
    "internal", "staging", "staged_ref", "provider_safe_ref", "secret", "token",
    "credential", "cookie", "authorization", "password", "api_key",
)
_PUBLIC_BOOLEAN_FIELDS = frozenset({
    "accepted", "applied", "available", "connected", "deduplicated", "enabled",
    "emergency_stop", "outbound_available", "outbound_enabled", "policy_ready",
    "provider_connected", "ready", "reachable", "retryable", "synthetic",
})
_PUBLIC_INTEGER_FIELDS = frozenset({
    "attempt_no", "count", "endpoint_version", "event_count", "event_id",
    "fencing_token", "http_status", "latency_ms", "lease_epoch", "limit",
    "part_count", "part_index", "queue_depth", "reconnect_count", "resource_version",
    "schema_version", "source_event_id", "stream_seq", "unknown_count", "used",
    "version", "watermark",
})
_PUBLIC_ID_FIELDS = frozenset({
    "attempt_id", "causation_id", "client_delivery_id", "consent_id", "correlation_id",
    "delivery_id", "deployment_id", "endpoint_id", "event_uuid", "handle_id",
    "operation_id", "part_id", "principal_id", "request_id", "resource_id", "stream_id",
})
_PUBLIC_HASH_FIELDS = frozenset({
    "artifact_hash", "fingerprint", "payload_hash", "policy_hash", "raw_response_hash",
    "request_hash", "source_hash",
})
_PUBLIC_TOKEN_FIELDS = frozenset({
    "action", "category", "channel", "code", "error_code", "event", "event_type",
    "kind", "level", "method", "mode", "operation", "outcome", "part_kind",
    "provider_mode", "reason", "retry_class", "state", "status", "verification",
})
_PUBLIC_TIME_FIELDS = frozenset({
    "accepted_at", "completed_at", "created_at", "dispatched_at", "expires_at",
    "issued_at", "last_delivery_observed_at", "observed_at", "occurred_at", "updated_at",
})
_PUBLIC_CONTAINER_FIELDS = frozenset({
    "attributes", "data", "diagnostic", "diagnostics", "error", "errors", "health",
    "items", "labels", "metrics", "observation", "receipt", "receipts", "result",
})
_PUBLIC_LIST_FIELDS = frozenset({"capabilities", "supported_parts", "transitions"})


def _public_token(value: Any, *, maximum: int = 200) -> Any:
    if (isinstance(value, str) and 1 <= len(value) <= maximum
            and re.fullmatch(r"[A-Za-z0-9_.:@+\-]+", value) is not None):
        return value
    return REDACTED


def _project_public_field(normalized: str, value: Any) -> Any:
    if any(part in normalized for part in _PROTECTED_OBSERVATION_PARTS):
        return REDACTED
    if normalized in _PUBLIC_BOOLEAN_FIELDS:
        return value if type(value) is bool else REDACTED
    if normalized in _PUBLIC_INTEGER_FIELDS:
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else REDACTED
    if normalized in _PUBLIC_ID_FIELDS:
        return None if value is None else _public_token(value)
    if normalized in _PUBLIC_HASH_FIELDS:
        return (value if isinstance(value, str) and len(value) == 64
                and all(char in "0123456789abcdef" for char in value) else REDACTED)
    if normalized in _PUBLIC_TOKEN_FIELDS:
        return None if value is None else _public_token(value, maximum=160)
    if normalized in _PUBLIC_TIME_FIELDS:
        return None if value is None else _public_token(value, maximum=64)
    if normalized in _PUBLIC_CONTAINER_FIELDS:
        if isinstance(value, Mapping):
            return _project_public_observation(value)
        if isinstance(value, (list, tuple)):
            return [(_project_public_observation(item) if isinstance(item, Mapping) else REDACTED)
                    for item in value[:200]]
        return REDACTED
    if normalized in _PUBLIC_LIST_FIELDS and isinstance(value, (list, tuple, frozenset)):
        return [_public_token(item, maximum=80) for item in list(value)[:200]]
    return REDACTED


def _project_public_observation(value: Mapping[str, Any]) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for index, (key, item) in enumerate(value.items()):
        if index >= 200:
            output["_truncated"] = True
            break
        normalized = str(key).casefold().replace("-", "_")
        output[str(key)] = _project_public_field(normalized, item)
    return output


SECURITY_MUTATION_CONTRACTS: Mapping[str, tuple[str, Role]] = MappingProxyType({
    "API-010": ("/api/auth/bootstrap", Role.LOCAL_BOOTSTRAP),
    "API-011": ("/api/auth/local-reentry", Role.LOCAL_BOOTSTRAP),
    "API-012": ("/api/auth/local-reentry/request", Role.LOCAL_BOOTSTRAP),
    "API-013": ("/api/auth/exchange", Role.LOCAL_BOOTSTRAP),
    "API-014": ("/api/auth/invitations/exchange", Role.OPERATOR),
    "API-016": ("/api/auth/logout", Role.OPERATOR),
    "API-017": ("/api/auth/invitations", Role.OPERATOR),
    "API-194": ("/api/approvals", Role.OPERATOR),
})

SECURITY_QUERY_CONTRACTS: Mapping[str, tuple[str, Role]] = MappingProxyType({
    "API-015": ("/api/auth/session", Role.AUTHENTICATED),
    "API-195": ("/api/approvals/{approval_id}", Role.AUTHENTICATED),
})

QQ_SECURITY_CONTRACTS: Mapping[str, tuple[str, Role]] = MappingProxyType({
    "API-235": ("/api/qq/{endpoint_id}/deliveries:preview", Role.AUTHORIZED_SENDER),
    "API-236": ("/api/qq/{endpoint_id}/deliveries", Role.AUTHORIZED_SENDER),
    "API-237": ("/api/qq/{endpoint_id}/deliveries", Role.AUTHENTICATED),
    "API-238": ("/api/qq/{endpoint_id}/deliveries/{delivery_id}", Role.AUTHENTICATED),
    "API-239": ("/api/qq/{endpoint_id}/deliveries/{delivery_id}:cancel", Role.AUTHORIZED_SENDER),
    "API-240": ("/api/qq/{endpoint_id}/deliveries/{delivery_id}:recover", Role.OPERATOR),
})

assert CONTRACT_VERSION == "1.0"
