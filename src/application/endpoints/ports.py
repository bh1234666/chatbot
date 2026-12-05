"""CMP-05 ports. Shared/provider/storage implementations remain separately owned."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from src.domain.endpoints.model import (
    EmbeddingReceipt, EmbeddingRequest, EndpointPrincipal, EndpointVersion,
    ModelRequest, ProviderAttempt,
)
from src.domain.endpoints.qq import (
    QQAdminAction, QQDeliveryReceipt, QQDeliveryRequest, QQInboundEnvelope,
)


class EndpointRepositoryPort(Protocol):
    def endpoint(self, endpoint_id: str) -> EndpointVersion | None: ...
    def embedding_attempt_by_key(self, principal: EndpointPrincipal,
                                 idempotency_key: str) -> ProviderAttempt | None: ...
    def embedding_receipt(self, attempt_id: str) -> EmbeddingReceipt | None: ...
    def save_embedding_intent(self, attempt: ProviderAttempt) -> None: ...
    def save_embedding_retry(self, expected: ProviderAttempt,
                             replacement: ProviderAttempt) -> None: ...
    def save_embedding_receipt(self, attempt: ProviderAttempt,
                               receipt: EmbeddingReceipt) -> None: ...
    def qq_delivery_by_key(self, principal: EndpointPrincipal, endpoint_id: str,
                           client_delivery_id: str) -> tuple[str, str, QQDeliveryReceipt | None] | None: ...
    def save_qq_intent(self, principal: EndpointPrincipal, request: QQDeliveryRequest,
                       delivery_id: str, payload_hash: str) -> None: ...
    def save_qq_receipt(self, delivery_id: str, receipt: QQDeliveryReceipt) -> None: ...
    def qq_delivery(self, principal: EndpointPrincipal,
                    delivery_id: str) -> tuple[QQDeliveryRequest, QQDeliveryReceipt | None] | None: ...


class EmbeddingProviderPort(Protocol):
    """PORT-RAG-03 closed provider surface."""

    def embed(self, request: EmbeddingRequest, attempt: ProviderAttempt) -> EmbeddingReceipt: ...
    def reconcile(self, request: EmbeddingRequest,
                  attempt: ProviderAttempt) -> EmbeddingReceipt: ...


class ModelProviderPort(Protocol):
    """Existing text/tool/stream capability surface; not replaced by embedding."""

    def complete(self, request: ModelRequest) -> object: ...
    def stream(self, request: ModelRequest) -> object: ...


class DataEgressPolicyPort(Protocol):
    def authorize_embedding(self, principal: EndpointPrincipal, endpoint: EndpointVersion,
                            ordered_text_hashes: tuple[str, ...]) -> str: ...


class EndpointAuditPort(Protocol):
    def record(self, event_type: str, principal: EndpointPrincipal,
               attributes: tuple[tuple[str, str], ...]) -> None: ...


class EndpointClockPort(Protocol):
    def now(self) -> datetime: ...


class QQInboundAuthenticationPort(Protocol):
    def authenticate(self, principal: EndpointPrincipal, envelope: QQInboundEnvelope) -> str: ...


class QQAdministrationPort(Protocol):
    def authorize(self, principal: EndpointPrincipal, endpoint: EndpointVersion,
                  action: QQAdminAction, request_hash: str) -> str: ...


class QQDeliverySafetyPort(Protocol):
    """CMP-10 policy composition; untrusted content cannot implement this port."""

    def authorize_recipient(self, principal: EndpointPrincipal, endpoint: EndpointVersion,
                            request: QQDeliveryRequest) -> str: ...
    def authorize_content(self, principal: EndpointPrincipal,
                          request: QQDeliveryRequest) -> str: ...
    def authorize_artifacts(self, principal: EndpointPrincipal,
                            request: QQDeliveryRequest) -> tuple[str, ...]: ...
    def authorize_rate_and_approval(self, principal: EndpointPrincipal,
                                    request: QQDeliveryRequest) -> str: ...
    def emergency_stop_active(self, principal: EndpointPrincipal,
                              endpoint_id: str) -> bool: ...


class QQProviderPort(Protocol):
    """Real send adapter port. Never implemented by untrusted provider/model content."""

    def dispatch(self, principal: EndpointPrincipal, endpoint: EndpointVersion,
                 request: QQDeliveryRequest, *, delivery_id: str,
                 attempt_id: str) -> QQDeliveryReceipt: ...
    def cancel(self, principal: EndpointPrincipal, delivery_id: str) -> QQDeliveryReceipt: ...
    def query(self, principal: EndpointPrincipal, delivery_id: str) -> QQDeliveryReceipt: ...
