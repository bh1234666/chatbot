"""Hexagonal ports owned by CMP-10.

Ports expose identities, time, atomic security persistence, and opaque secret
use.  No adapter or external provider implementation is imported here.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import datetime, timezone
from threading import RLock
from typing import Callable, Mapping, Protocol, TypeVar

from src.domain.security import (
    AuthenticatedSession, IdentityEnvelope, ManualRealSendConsent, OwnerScope,
    PermissionDenied, PrincipalIdentity, SecretReference, SecurityEvent,
    SecurityProjection, ValidationError,
)


T = TypeVar("T")


class ClockPort(Protocol):
    def now(self) -> datetime: ...


class IdentityPort(Protocol):
    def new_identity(self, *, deployment_id: str, owner_scope: str,
                     correlation_id: str | None = None,
                     resource_id: str | None = None) -> IdentityEnvelope: ...


class SecretProviderPort(Protocol):
    """Use a secret within a provider-owned bounded callback.

    The port never returns plaintext.  Implementations must dispose/zero any
    temporary buffer when the callback returns.
    """

    def probe(self, reference: SecretReference) -> Mapping[str, object]: ...

    def use(self, reference: SecretReference,
            operation: Callable[[memoryview], T]) -> T: ...


class ManualRealSendConsentPort(Protocol):
    """Atomically compare and consume one trusted real-send consent record.

    Persistent adapters must implement this as one conditional transaction
    fenced by owner, consent identity/version, bindings and unconsumed state.
    """

    def compare_and_consume(
            self, *, consent_id: str, expected_version: int,
            owner_scope: OwnerScope, endpoint_id: str,
            recipient_fingerprint: str, payload_hash: str,
            supervisor_principal_id: str, now: datetime) -> ManualRealSendConsent: ...


class InMemoryManualRealSendConsentPort:
    """Process-local, thread-safe reference adapter for isolated integration.

    It performs the same single critical-section compare-and-consume operation
    required of a durable database adapter and never calls a provider.
    """

    def __init__(self) -> None:
        self._lock = RLock()
        self._records: dict[str, ManualRealSendConsent] = {}

    def register(self, consent: ManualRealSendConsent) -> None:
        if type(consent) is not ManualRealSendConsent or consent.consumed:
            raise ValidationError("only an authoritative unconsumed consent may be registered")
        with self._lock:
            if consent.consent_id in self._records:
                raise ValidationError("consent identity already exists")
            self._records[consent.consent_id] = consent

    def compare_and_consume(
            self, *, consent_id: str, expected_version: int,
            owner_scope: OwnerScope, endpoint_id: str,
            recipient_fingerprint: str, payload_hash: str,
            supervisor_principal_id: str, now: datetime) -> ManualRealSendConsent:
        if (type(consent_id) is not str or not consent_id
                or type(expected_version) is not int or expected_version < 0
                or type(owner_scope) is not OwnerScope
                or type(endpoint_id) is not str or not endpoint_id
                or type(recipient_fingerprint) is not str
                or type(payload_hash) is not str
                or type(supervisor_principal_id) is not str or not supervisor_principal_id
                or type(now) is not datetime or now.tzinfo is None):
            raise PermissionDenied()
        instant = now.astimezone(timezone.utc)
        with self._lock:
            consent = self._records.get(consent_id)
            if (type(consent) is not ManualRealSendConsent
                    or consent.version != expected_version or consent.consumed
                    or consent.owner_scope != owner_scope
                    or consent.endpoint_id != endpoint_id
                    or consent.recipient_fingerprint != recipient_fingerprint
                    or consent.payload_hash != payload_hash
                    or consent.supervisor_principal_id != supervisor_principal_id
                    or instant < consent.issued_at or instant >= consent.expires_at):
                raise PermissionDenied()
            consumed = replace(
                consent,
                version=consent.version + 1,
                consumed_at=instant,
                consumed_by_principal_id=supervisor_principal_id,
                consume_fencing_token=consent.consume_fencing_token + 1,
            )
            self._records[consent_id] = consumed
            return consumed


class SecurityReadPort(Protocol):
    def session_by_token_fingerprint(self, token_fingerprint: str) -> AuthenticatedSession | None: ...

    def principal(self, principal_id: str, *, deployment_id: str,
                  owner_scope: str) -> PrincipalIdentity | None: ...

    def projection(self, resource_id: str, *, deployment_id: str,
                   owner_scope: str) -> SecurityProjection | None: ...


class SecurityTransactionPort(Protocol):
    """One command/effect/idempotency/event/projection atomic boundary."""

    def idempotent_response(self, *, principal_id: str, key: str,
                            request_hash: str) -> Mapping[str, object] | None: ...

    def put_idempotent_response(self, *, principal_id: str, key: str,
                                request_hash: str,
                                response: Mapping[str, object]) -> None: ...

    def save_principal(self, principal: PrincipalIdentity) -> None: ...

    def save_session(self, session: AuthenticatedSession) -> None: ...

    def append_event(self, event: SecurityEvent) -> None: ...

    def save_projection(self, projection: SecurityProjection) -> None: ...


class SecurityUnitOfWorkPort(AbstractContextManager[SecurityTransactionPort], Protocol):
    def __enter__(self) -> SecurityTransactionPort: ...

    def __exit__(self, exc_type, exc_value, traceback) -> bool | None: ...


class StructuredObservationPort(Protocol):
    def emit_log(self, fields: Mapping[str, object]) -> None: ...

    def increment_metric(self, name: str, *, value: int = 1,
                         labels: Mapping[str, str] | None = None) -> None: ...
