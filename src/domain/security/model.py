"""Pure security values for CMP-10.

The module deliberately has no adapter imports.  Values preserve the four
identities that must travel together across the security boundary and contain
only public or opaque reference data; secret material is never represented.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import re
import hashlib
from typing import Any, Mapping


CONTRACT_VERSION = "1.0"


class SecurityError(Exception):
    """Typed, content-free domain failure suitable for error-envelope mapping."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class ValidationError(SecurityError):
    def __init__(self, message: str) -> None:
        super().__init__("VALIDATION_ERROR", message)


class AuthenticationRequired(SecurityError):
    def __init__(self) -> None:
        super().__init__("AUTH_REQUIRED", "Authentication is required")


class PermissionDenied(SecurityError):
    def __init__(self) -> None:
        super().__init__("FORBIDDEN", "Permission denied")


class VersionConflict(SecurityError):
    def __init__(self) -> None:
        super().__init__("VERSION_CONFLICT", "Resource version does not match")


def _nonempty(value: str, name: str) -> str:
    if not isinstance(value, str) or value == "":
        raise ValidationError(f"{name} must be a nonempty string")
    return value


def _utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValidationError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class OwnerScope:
    value: str

    def __post_init__(self) -> None:
        _nonempty(self.value, "owner_scope")

    def contains(self, candidate: OwnerScope) -> bool:
        """Contain only the scope itself and slash-delimited descendants."""
        return candidate.value == self.value or candidate.value.startswith(self.value + "/")


@dataclass(frozen=True, slots=True)
class IdentityEnvelope:
    deployment_id: str
    owner_scope: OwnerScope
    correlation_id: str
    resource_id: str

    def __post_init__(self) -> None:
        _nonempty(self.deployment_id, "deployment_id")
        _nonempty(self.correlation_id, "correlation_id")
        _nonempty(self.resource_id, "resource_id")


class Role(str, Enum):
    PUBLIC = "PUBLIC"
    LOCAL_BOOTSTRAP = "LOCAL_BOOTSTRAP"
    AUTHENTICATED = "AUTHENTICATED"
    OPERATOR = "OPERATOR"
    ENDPOINT_CALLBACK = "ENDPOINT_CALLBACK"
    OWNER = "OWNER"
    ADMIN = "ADMIN"
    AUTHORIZED_SENDER = "AUTHORIZED_SENDER"


@dataclass(frozen=True, slots=True)
class PrincipalIdentity:
    identity: IdentityEnvelope
    principal_id: str
    roles: frozenset[Role] = field(default_factory=frozenset)
    capabilities: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        _nonempty(self.principal_id, "principal_id")
        if type(self.roles) is not frozenset or any(type(role) is not Role for role in self.roles):
            raise ValidationError("roles must be a frozenset of declared Role values")
        if (type(self.capabilities) is not frozenset
                or any(type(item) is not str or not item for item in self.capabilities)):
            raise ValidationError("capabilities must be a frozenset of nonempty strings")


@dataclass(frozen=True, slots=True)
class LocalBootstrapProof:
    """One-time loopback proof metadata; the deployment nonce is never retained."""

    identity: IdentityEnvelope
    nonce_fingerprint: str
    loopback: bool

    def __post_init__(self) -> None:
        value = _nonempty(self.nonce_fingerprint, "nonce_fingerprint")
        if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
            raise ValidationError("nonce_fingerprint must be a lowercase SHA-256 digest")
        if not isinstance(self.loopback, bool):
            raise ValidationError("loopback must be a boolean")


@dataclass(frozen=True, slots=True)
class ConcurrencyStamp:
    resource_version: int
    lease_epoch: int
    fencing_token: int

    def __post_init__(self) -> None:
        if any(not isinstance(item, int) or isinstance(item, bool) or item < 0
               for item in (self.resource_version, self.lease_epoch, self.fencing_token)):
            raise ValidationError("version, lease epoch, and fencing token must be nonnegative integers")


class SessionState(str, Enum):
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"


@dataclass(frozen=True, slots=True)
class AuthenticatedSession:
    identity: IdentityEnvelope
    session_id: str
    principal: PrincipalIdentity
    issued_at: datetime
    expires_at: datetime
    state: SessionState
    concurrency: ConcurrencyStamp

    def __post_init__(self) -> None:
        _nonempty(self.session_id, "session_id")
        issued = _utc(self.issued_at, "issued_at")
        expires = _utc(self.expires_at, "expires_at")
        if expires <= issued:
            raise ValidationError("expires_at must be later than issued_at")
        if self.identity.deployment_id != self.principal.identity.deployment_id:
            raise ValidationError("session and principal deployment identities must match")
        if self.identity.owner_scope != self.principal.identity.owner_scope:
            raise ValidationError("session and principal owner scopes must match")


@dataclass(frozen=True, slots=True)
class CsrfProof:
    identity: IdentityEnvelope
    token_fingerprint: str

    def __post_init__(self) -> None:
        value = _nonempty(self.token_fingerprint, "token_fingerprint")
        if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
            raise ValidationError("token_fingerprint must be a lowercase SHA-256 digest")


@dataclass(frozen=True, slots=True)
class PermissionRule:
    identity: IdentityEnvelope
    required_role: Role
    target_scope: OwnerScope
    browser_state_change: bool = False
    resource_owner_required: bool = False


class SecretProviderKind(str, Enum):
    OS_KEYRING = "os_keyring"
    ENVIRONMENT_REFERENCE = "environment_reference"


@dataclass(frozen=True, slots=True)
class SecretReference:
    """Opaque provider locator.  It cannot contain or reveal secret material."""

    provider: SecretProviderKind
    reference: str

    def __post_init__(self) -> None:
        value = _nonempty(self.reference, "secret reference")
        if len(value) > 512 or re.fullmatch(r"[A-Za-z0-9._:/@+-]+", value) is None:
            raise ValidationError("secret reference must be a bounded opaque locator")

    def public_view(self) -> Mapping[str, str]:
        return {"provider": self.provider.value, "secret_ref": self.reference}


class ProhibitedAction(str, Enum):
    UNAUTHORIZED_EXTERNAL_PROVIDER_WRITE = "UNAUTHORIZED_EXTERNAL_PROVIDER_WRITE"
    AUTOMATED_REAL_QQ_OUTBOUND = "AUTOMATED_REAL_QQ_OUTBOUND"
    REAL_QQ_OUTBOUND_WITHOUT_MANUAL_CONSENT = "REAL_QQ_OUTBOUND_WITHOUT_MANUAL_CONSENT"
    UNAUTHORIZED_RECIPIENT = "UNAUTHORIZED_RECIPIENT"
    ATTACK_CAPABILITY = "ATTACK_CAPABILITY"
    REAL_EXPLOITATION = "REAL_EXPLOITATION"
    OFFENSIVE_SCAN = "OFFENSIVE_SCAN"
    OFFENSIVE_FUZZ = "OFFENSIVE_FUZZ"
    DENIAL_OF_SERVICE_EXERCISE = "DENIAL_OF_SERVICE_EXERCISE"
    SECRET_PLAINTEXT_PERSIST = "SECRET_PLAINTEXT_PERSIST"
    SECRET_PLAINTEXT_OBSERVE = "SECRET_PLAINTEXT_OBSERVE"
    PROVIDER_GRANTED_PERMISSION = "PROVIDER_GRANTED_PERMISSION"
    OWNER_SCOPE_WIDENING = "OWNER_SCOPE_WIDENING"


class QQProviderMode(str, Enum):
    SYNTHETIC_LOCAL = "SYNTHETIC_LOCAL"
    REAL = "REAL"


class QQRecipientKind(str, Enum):
    GROUP = "group"
    PRIVATE = "private"


class QQPartKind(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    VOICE = "voice"


@dataclass(frozen=True, slots=True)
class QQRecipient:
    kind: QQRecipientKind
    recipient_id: str
    conversation_group_id: str | None = None

    def __post_init__(self) -> None:
        if re.fullmatch(r"[0-9]{1,32}", self.recipient_id) is None:
            raise ValidationError("QQ recipient must be a normalized decimal identity")
        if self.kind is QQRecipientKind.GROUP and self.conversation_group_id is not None:
            raise ValidationError("group recipient cannot carry conversation_group_id")
        if (self.conversation_group_id is not None
                and re.fullmatch(r"[0-9]{1,32}", self.conversation_group_id) is None):
            raise ValidationError("conversation_group_id must be a normalized decimal identity")

    @property
    def fingerprint(self) -> str:
        material = f"{self.kind.value}:{self.recipient_id}:{self.conversation_group_id or ''}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class QQDeliveryPart:
    kind: QQPartKind
    text: str | None = None
    artifact_id: str | None = None
    artifact_hash: str | None = None
    display_text: str | None = None

    def __post_init__(self) -> None:
        if self.kind is QQPartKind.TEXT:
            if (not isinstance(self.text, str) or not 1 <= len(self.text) <= 200000
                    or self.artifact_id is not None or self.artifact_hash is not None):
                raise ValidationError("text part must contain only bounded nonempty text")
        else:
            _nonempty(self.artifact_id or "", "artifact_id")
            digest = _nonempty(self.artifact_hash or "", "artifact_hash")
            if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                raise ValidationError("artifact_hash must be a lowercase SHA-256 digest")
            if self.text is not None:
                raise ValidationError("artifact part cannot contain inline message text")
        if self.display_text is not None and len(self.display_text) > 2000:
            raise ValidationError("display text exceeds its declared bound")


@dataclass(frozen=True, slots=True)
class QQDeliveryIntent:
    identity: IdentityEnvelope
    endpoint_id: str
    expected_endpoint_version: int
    recipient: QQRecipient
    parts: tuple[QQDeliveryPart, ...]
    client_delivery_id: str
    reply_to: str | None = None
    mentions: tuple[str, ...] = ()
    approval_id: str | None = None
    source_output_id: str | None = None

    def __post_init__(self) -> None:
        _nonempty(self.endpoint_id, "endpoint_id")
        if (not isinstance(self.expected_endpoint_version, int)
                or isinstance(self.expected_endpoint_version, bool)
                or self.expected_endpoint_version < 0):
            raise ValidationError("expected_endpoint_version must be nonnegative")
        if not isinstance(self.parts, tuple) or not 1 <= len(self.parts) <= 64:
            raise ValidationError("parts must contain between 1 and 64 ordered parts")
        if any(not isinstance(item, QQDeliveryPart) for item in self.parts):
            raise ValidationError("parts must contain typed QQDeliveryPart values")
        if not isinstance(self.client_delivery_id, str) or not 8 <= len(self.client_delivery_id) <= 200:
            raise ValidationError("client_delivery_id is outside its declared bounds")
        if self.reply_to is not None and len(self.reply_to) > 200:
            raise ValidationError("reply_to exceeds its declared bound")
        if len(self.mentions) > 64 or len(set(self.mentions)) != len(self.mentions):
            raise ValidationError("mentions must be unique and bounded")
        if any(re.fullmatch(r"all|[0-9]{1,32}", item) is None for item in self.mentions):
            raise ValidationError("mention identity is invalid")

    def payload_hash(self, *, render_policy_version: int) -> str:
        material = repr((
            self.endpoint_id, self.expected_endpoint_version, self.recipient.kind.value,
            self.recipient.recipient_id, self.recipient.conversation_group_id,
            self.reply_to, self.mentions,
            tuple((part.kind.value, part.text, part.artifact_id, part.artifact_hash,
                   part.display_text) for part in self.parts),
            render_policy_version,
        ))
        return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class QQPolicyEvidence:
    """Private authoritative facts collected through defensive policy ports."""

    provider_mode: QQProviderMode
    endpoint_version: int
    outbound_enabled: bool
    policy_ready: bool
    emergency_stop: bool
    endpoint_capabilities: frozenset[str]
    recipient_granted: bool
    grant_version_current: bool
    reply_target_authorized: bool
    mention_all_granted: bool
    content_allowed: bool
    content_provenance_trusted: bool
    attachments_allowed: bool
    attachments_committed_hash_verified: bool
    rate_allowed: bool
    resource_quota_available: bool
    approval_required: bool
    approval_matches: bool
    idempotency_bound: bool
    audit_ready: bool
    render_policy_version: int

    def __post_init__(self) -> None:
        if type(self.provider_mode) is not QQProviderMode:
            raise ValidationError("provider_mode must be a declared QQProviderMode")
        if (not isinstance(self.endpoint_version, int)
                or isinstance(self.endpoint_version, bool)
                or self.endpoint_version < 0):
            raise ValidationError("endpoint_version must be a nonnegative integer")
        boolean_fields = (
            self.outbound_enabled, self.policy_ready, self.emergency_stop,
            self.recipient_granted, self.grant_version_current,
            self.reply_target_authorized, self.mention_all_granted,
            self.content_allowed, self.content_provenance_trusted,
            self.attachments_allowed, self.attachments_committed_hash_verified,
            self.rate_allowed, self.resource_quota_available,
            self.approval_required, self.approval_matches,
            self.idempotency_bound, self.audit_ready,
        )
        if any(type(value) is not bool for value in boolean_fields):
            raise ValidationError("QQ policy decisions must be exact boolean values")
        if (type(self.endpoint_capabilities) is not frozenset
                or any(type(value) is not str or not value
                       for value in self.endpoint_capabilities)):
            raise ValidationError("endpoint_capabilities must be a frozenset of nonempty strings")
        if (not isinstance(self.render_policy_version, int)
                or isinstance(self.render_policy_version, bool)
                or self.render_policy_version < 0):
            raise ValidationError("render_policy_version must be a nonnegative integer")


@dataclass(frozen=True, slots=True)
class ManualRealSendConsent:
    consent_id: str
    owner_scope: OwnerScope
    endpoint_id: str
    recipient_fingerprint: str
    payload_hash: str
    supervisor_principal_id: str
    issued_at: datetime
    expires_at: datetime
    version: int
    one_shot: bool
    harmless_text_only: bool
    consumed_at: datetime | None = None
    consumed_by_principal_id: str | None = None
    consume_fencing_token: int = 0

    def __post_init__(self) -> None:
        _nonempty(self.consent_id, "consent_id")
        _nonempty(self.endpoint_id, "endpoint_id")
        _nonempty(self.supervisor_principal_id, "supervisor_principal_id")
        if (len(self.recipient_fingerprint) != 64 or len(self.payload_hash) != 64
                or any(char not in "0123456789abcdef"
                       for char in self.recipient_fingerprint + self.payload_hash)):
            raise ValidationError("manual consent must bind recipient and payload hashes")
        issued = _utc(self.issued_at, "issued_at")
        expires = _utc(self.expires_at, "expires_at")
        if expires <= issued:
            raise ValidationError("manual consent expiry must follow issuance")
        if (not isinstance(self.version, int) or isinstance(self.version, bool)
                or self.version < 0):
            raise ValidationError("manual consent version must be a nonnegative integer")
        if type(self.one_shot) is not bool or type(self.harmless_text_only) is not bool:
            raise ValidationError("manual consent gates must be exact boolean values")
        if not self.one_shot or not self.harmless_text_only:
            raise ValidationError("real-send consent must be one-shot and harmless-text-only")
        if (not isinstance(self.consume_fencing_token, int)
                or isinstance(self.consume_fencing_token, bool)
                or self.consume_fencing_token < 0):
            raise ValidationError("consume_fencing_token must be a nonnegative integer")
        if (self.consumed_at is None) != (self.consumed_by_principal_id is None):
            raise ValidationError("consumed_at and consumed_by_principal_id must appear together")
        if self.consumed_at is not None:
            _utc(self.consumed_at, "consumed_at")
            _nonempty(self.consumed_by_principal_id or "", "consumed_by_principal_id")
            if self.consume_fencing_token <= 0:
                raise ValidationError("consumed consent requires a positive fencing token")
        elif self.consume_fencing_token != 0:
            raise ValidationError("unconsumed consent cannot carry a fencing token")

    @property
    def consumed(self) -> bool:
        return self.consumed_at is not None


@dataclass(frozen=True, slots=True)
class QQSendAuthorization:
    identity: IdentityEnvelope
    client_delivery_id: str
    payload_hash: str
    provider_mode: QQProviderMode
    recipient_fingerprint: str
    render_policy_version: int
    manual_consent_id: str | None = None


@dataclass(frozen=True, slots=True)
class SecurityEvent:
    identity: IdentityEnvelope
    event_id: int
    stream_id: str
    stream_seq: int
    event_type: str
    schema_version: int
    causation_id: str | None
    actor_id: str | None
    occurred_at: datetime
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, int) or isinstance(self.event_id, bool) or self.event_id <= 0:
            raise ValidationError("event_id must be a positive integer")
        if not isinstance(self.stream_seq, int) or isinstance(self.stream_seq, bool) or self.stream_seq <= 0:
            raise ValidationError("stream_seq must be a positive integer")
        if not isinstance(self.schema_version, int) or isinstance(self.schema_version, bool) or self.schema_version <= 0:
            raise ValidationError("schema_version must be a positive integer")
        _nonempty(self.stream_id, "stream_id")
        _nonempty(self.event_type, "event_type")
        _utc(self.occurred_at, "occurred_at")
        if not isinstance(self.payload, Mapping):
            raise ValidationError("payload must be a typed mapping")


@dataclass(frozen=True, slots=True)
class SecurityProjection:
    identity: IdentityEnvelope
    version: int
    state: str
    source_event_id: int

    def __post_init__(self) -> None:
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise ValidationError("projection version must be a nonnegative integer")
        _nonempty(self.state, "projection state")
        if not isinstance(self.source_event_id, int) or isinstance(self.source_event_id, bool) or self.source_event_id <= 0:
            raise ValidationError("source_event_id must be a positive integer")
