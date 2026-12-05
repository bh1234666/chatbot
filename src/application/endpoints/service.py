"""Endpoint/model/embedding and QQ application services with durable effect boundaries."""

from __future__ import annotations

from datetime import timedelta

from src.domain.endpoints.errors import (
    CapabilityUnavailable, DeadlineExceeded, DependencyUnknown, IdempotencyConflict,
    PermissionDenied, ValidationError, VersionConflict,
)
from src.domain.endpoints.model import (
    EmbeddingReceipt, EmbeddingRequest, EmbeddingUsage, EndpointKind, EndpointMode,
    EndpointPrincipal, EndpointState, ModelRequest, ProviderAttempt, ProviderOutcome,
    ReadinessState, canonical_hash,
)
from src.domain.endpoints.qq import (
    QQAdminAction, QQDeliveryOutcome, QQDeliveryReceipt, QQDeliveryRequest,
    QQInboundEnvelope,
)
from .ports import (
    DataEgressPolicyPort, EmbeddingProviderPort, EndpointAuditPort,
    EndpointClockPort, EndpointRepositoryPort, ModelProviderPort,
    QQAdministrationPort, QQDeliverySafetyPort, QQInboundAuthenticationPort,
    QQProviderPort,
)


class EndpointModelService:
    def __init__(self, *, repository: EndpointRepositoryPort,
                 local_embedding: EmbeddingProviderPort,
                 real_embedding: EmbeddingProviderPort,
                 model_provider: ModelProviderPort,
                 egress: DataEgressPolicyPort, audit: EndpointAuditPort,
                 clock: EndpointClockPort) -> None:
        self._repository = repository
        self._local_embedding = local_embedding
        self._real_embedding = real_embedding
        self._model_provider = model_provider
        self._egress = egress
        self._audit = audit
        self._clock = clock

    def embed(self, principal: EndpointPrincipal,
              request: EmbeddingRequest) -> EmbeddingReceipt:
        endpoint = self._embedding_endpoint(principal, request)
        prior = self._repository.embedding_attempt_by_key(principal, request.idempotency_key)
        if prior is not None:
            if prior.request_hash != request.request_hash:
                raise IdempotencyConflict("embedding key is bound to another request")
            receipt = self._repository.embedding_receipt(prior.attempt_id)
            if receipt is None:
                raise DependencyUnknown("durable embedding intent has no authoritative receipt")
            return receipt
        now = self._clock.now()
        if now >= request.deadline:
            raise DeadlineExceeded()
        attempt = ProviderAttempt(
            attempt_id=f"embedding-{request.batch_id}-1", request_id=request.request_id,
            attempt=1, endpoint_id=endpoint.endpoint_id,
            endpoint_version=endpoint.version, provider_ref=endpoint.provider_ref,
            model=endpoint.model, model_version=endpoint.capabilities.model_version,
            idempotency_key=request.idempotency_key, request_hash=request.request_hash,
            deadline=request.deadline, mode=endpoint.mode,
        )
        # Intent and exact attempt identity are durable before provider I/O.
        self._repository.save_embedding_intent(attempt)
        self._audit.record("endpoint.embedding.intent", principal, (
            ("attempt_id", attempt.attempt_id), ("endpoint_id", endpoint.endpoint_id),
            ("request_hash", attempt.request_hash), ("mode", endpoint.mode.value)))
        provider = self._local_embedding if endpoint.mode is EndpointMode.LOCAL_DETERMINISTIC else self._real_embedding
        try:
            receipt = provider.embed(request, attempt)
            self._validate_embedding_receipt(request, attempt, receipt)
        except Exception as exc:
            receipt = EmbeddingReceipt(
                receipt_id=f"unknown-{attempt.attempt_id}", attempt=attempt,
                outcome=ProviderOutcome.UNKNOWN, ordered_vectors=(),
                ordered_vector_hashes=(), dimensions=request.dimensions,
                normalization=request.normalization,
                provider_model_fingerprint=canonical_hash([
                    endpoint.provider_ref, endpoint.model,
                    endpoint.capabilities.model_version, request.dimensions,
                    request.normalization]),
                usage=EmbeddingUsage(len(request.ordered_texts),
                                     sum(map(len, request.ordered_texts)), 0),
                observed_at=self._clock.now(), error_code=type(exc).__name__.upper()[:80],
                retry_class="reconcile_only",
            )
        self._repository.save_embedding_receipt(attempt, receipt)
        self._audit.record("endpoint.embedding.receipt", principal, (
            ("attempt_id", attempt.attempt_id), ("outcome", receipt.outcome.value),
            ("receipt_id", receipt.receipt_id)))
        return receipt

    def reconcile_embedding(self, principal: EndpointPrincipal,
                            request: EmbeddingRequest) -> EmbeddingReceipt:
        endpoint = self._embedding_endpoint(principal, request)
        attempt = self._repository.embedding_attempt_by_key(principal, request.idempotency_key)
        if attempt is None or attempt.request_hash != request.request_hash:
            raise VersionConflict("embedding attempt is absent or changed")
        prior = self._repository.embedding_receipt(attempt.attempt_id)
        if prior is None or prior.outcome is not ProviderOutcome.UNKNOWN:
            raise VersionConflict("only UNKNOWN embedding effects may be reconciled")
        provider = self._local_embedding if endpoint.mode is EndpointMode.LOCAL_DETERMINISTIC else self._real_embedding
        receipt = provider.reconcile(request, attempt)
        self._validate_embedding_receipt(request, attempt, receipt)
        self._repository.save_embedding_receipt(attempt, receipt)
        return receipt

    def retry_embedding(self, principal: EndpointPrincipal,
                        request: EmbeddingRequest) -> EmbeddingReceipt:
        endpoint = self._embedding_endpoint(principal, request)
        prior_attempt = self._repository.embedding_attempt_by_key(principal, request.idempotency_key)
        if prior_attempt is None:
            return self.embed(principal, request)
        prior = self._repository.embedding_receipt(prior_attempt.attempt_id)
        if (prior is None or prior.outcome is not ProviderOutcome.CONFIRMED_NOT_APPLIED
                or prior.retry_class != "same_request_bounded" or prior_attempt.attempt >= 3):
            raise VersionConflict("embedding retry is not authoritatively safe")
        if self._clock.now() >= request.deadline:
            raise DeadlineExceeded()
        attempt = ProviderAttempt(
            attempt_id=f"embedding-{request.batch_id}-{prior_attempt.attempt + 1}",
            request_id=request.request_id, attempt=prior_attempt.attempt + 1,
            endpoint_id=endpoint.endpoint_id, endpoint_version=endpoint.version,
            provider_ref=endpoint.provider_ref, model=endpoint.model,
            model_version=endpoint.capabilities.model_version,
            idempotency_key=request.idempotency_key,
            request_hash=request.request_hash, deadline=request.deadline,
            mode=endpoint.mode)
        self._repository.save_embedding_retry(prior_attempt, attempt)
        self._audit.record("endpoint.embedding.retry_intent", principal, (
            ("attempt_id", attempt.attempt_id),
            ("prior_attempt_id", prior_attempt.attempt_id),
            ("attempt", str(attempt.attempt))))
        provider = self._local_embedding if endpoint.mode is EndpointMode.LOCAL_DETERMINISTIC else self._real_embedding
        try:
            receipt = provider.embed(request, attempt)
            self._validate_embedding_receipt(request, attempt, receipt)
        except Exception as exc:
            receipt = EmbeddingReceipt(
                receipt_id=f"unknown-{attempt.attempt_id}", attempt=attempt,
                outcome=ProviderOutcome.UNKNOWN, ordered_vectors=(),
                ordered_vector_hashes=(), dimensions=request.dimensions,
                normalization=request.normalization,
                provider_model_fingerprint=canonical_hash([
                    endpoint.provider_ref, endpoint.model,
                    endpoint.capabilities.model_version, request.dimensions,
                    request.normalization]),
                usage=EmbeddingUsage(len(request.ordered_texts),
                                     sum(map(len, request.ordered_texts)), 0),
                observed_at=self._clock.now(), error_code=type(exc).__name__.upper()[:80],
                retry_class="reconcile_only")
        self._repository.save_embedding_receipt(attempt, receipt)
        return receipt

    def model_request(self, principal: EndpointPrincipal, request: ModelRequest) -> object:
        endpoint = self._repository.endpoint(request.endpoint_id)
        if endpoint is None or endpoint.version != request.endpoint_version:
            raise VersionConflict("model endpoint version changed")
        if endpoint.kind is not EndpointKind.MODEL:
            raise CapabilityUnavailable("endpoint kind is not model")
        principal.require("model.invoke", deployment_id=endpoint.deployment_id,
                          owner_scope=endpoint.owner_scope)
        capabilities = endpoint.capabilities
        if not capabilities.text or (request.tools and not capabilities.tools) or (
                request.stream and not capabilities.streaming):
            raise CapabilityUnavailable("text/tool/stream capability is not ready")
        if endpoint.state is not EndpointState.PUBLISHED or endpoint.readiness is not ReadinessState.READY:
            raise CapabilityUnavailable("model endpoint is not ready")
        return self._model_provider.stream(request) if request.stream else self._model_provider.complete(request)

    def _embedding_endpoint(self, principal: EndpointPrincipal,
                            request: EmbeddingRequest):
        endpoint = self._repository.endpoint(request.endpoint_id)
        if endpoint is None or endpoint.version != request.endpoint_version:
            raise VersionConflict("embedding endpoint version changed")
        if endpoint.kind is not EndpointKind.MODEL:
            raise CapabilityUnavailable("endpoint kind is not model")
        principal.require("model.embedding", deployment_id=endpoint.deployment_id,
                          owner_scope=endpoint.owner_scope)
        caps = endpoint.capabilities
        if (endpoint.state is not EndpointState.PUBLISHED
                or endpoint.readiness is not ReadinessState.READY
                or endpoint.mode is EndpointMode.DISABLED or not caps.embedding):
            raise CapabilityUnavailable("embedding capability is not ready")
        if (request.provider_ref, request.model, request.model_version,
                request.dimensions, request.normalization) != (
                endpoint.provider_ref, endpoint.model, caps.model_version,
                caps.dimensions, caps.normalization):
            raise VersionConflict("embedding request changed endpoint/model identity")
        if (len(request.ordered_texts) > caps.max_batch
                or any(len(text) > caps.max_text_chars for text in request.ordered_texts)
                or sum(map(len, request.ordered_texts)) > caps.max_total_chars):
            raise ValidationError("embedding request exceeds endpoint bounds")
        if endpoint.mode is EndpointMode.REAL_PROVIDER:
            egress_receipt = self._egress.authorize_embedding(
                principal, endpoint, request.ordered_text_hashes)
            if not egress_receipt:
                raise PermissionDenied("real-provider data egress denied")
        elif caps.data_egress_class not in ("none", "local_only"):
            raise VersionConflict("local provider advertises an external egress class")
        return endpoint

    @staticmethod
    def _validate_embedding_receipt(request: EmbeddingRequest,
                                    attempt: ProviderAttempt,
                                    receipt: EmbeddingReceipt) -> None:
        expected_model_fingerprint = canonical_hash([
            request.provider_ref, request.model, request.model_version,
            request.dimensions, request.normalization])
        if (type(receipt) is not EmbeddingReceipt or receipt.attempt != attempt
                or receipt.attempt.request_hash != request.request_hash
                or receipt.dimensions != request.dimensions
                or receipt.normalization != request.normalization
                or receipt.provider_model_fingerprint != expected_model_fingerprint
                or (receipt.outcome is ProviderOutcome.APPLIED
                    and len(receipt.ordered_vectors) != len(request.ordered_texts))):
            raise VersionConflict("embedding receipt escaped exact request/attempt identity")


class QQCapabilityService:
    """Preserves inbound/admin/outbound QQ capability without granting provider authority."""

    def __init__(self, *, repository: EndpointRepositoryPort,
                 inbound_auth: QQInboundAuthenticationPort,
                 administration: QQAdministrationPort,
                 safety: QQDeliverySafetyPort, provider: QQProviderPort,
                 audit: EndpointAuditPort, clock: EndpointClockPort) -> None:
        self._repository = repository
        self._inbound_auth = inbound_auth
        self._administration = administration
        self._safety = safety
        self._provider = provider
        self._audit = audit
        self._clock = clock

    def accept_inbound(self, principal: EndpointPrincipal,
                       envelope: QQInboundEnvelope) -> str:
        endpoint = self._qq_endpoint(principal, envelope.endpoint_id, "qq.inbound")
        receipt = self._inbound_auth.authenticate(principal, envelope)
        if not receipt:
            raise PermissionDenied("QQ inbound authentication failed")
        self._audit.record("qq.inbound.authenticated", principal, (
            ("endpoint_id", endpoint.endpoint_id),
            ("provider_event_id", envelope.provider_event_id),
            ("event_type", envelope.event_type.value)))
        return receipt

    def administer(self, principal: EndpointPrincipal, endpoint_id: str,
                   action: QQAdminAction, request_hash: str) -> str:
        endpoint = self._qq_endpoint(principal, endpoint_id, "qq.admin")
        receipt = self._administration.authorize(principal, endpoint, action, request_hash)
        if not receipt:
            raise PermissionDenied("QQ administration policy denied")
        return receipt

    def dispatch(self, principal: EndpointPrincipal,
                 request: QQDeliveryRequest) -> QQDeliveryReceipt:
        endpoint = self._qq_endpoint(principal, request.endpoint_id,
                                     "risk.external_write.qq")
        if endpoint.version != request.expected_endpoint_version:
            raise VersionConflict("QQ endpoint version changed")
        if self._clock.now() >= request.deadline:
            raise DeadlineExceeded()
        replay = self._repository.qq_delivery_by_key(
            principal, endpoint.endpoint_id, request.client_delivery_id)
        if replay is not None:
            _, payload_hash, receipt = replay
            if payload_hash != request.payload_hash:
                raise IdempotencyConflict("QQ delivery key changed payload")
            if receipt is None:
                raise DependencyUnknown("QQ delivery intent has no authoritative receipt")
            return receipt
        if self._safety.emergency_stop_active(principal, endpoint.endpoint_id):
            raise PermissionDenied("QQ emergency stop is active")
        recipient_grant = self._safety.authorize_recipient(principal, endpoint, request)
        content_receipt = self._safety.authorize_content(principal, request)
        artifact_receipts = self._safety.authorize_artifacts(principal, request)
        approval_receipt = self._safety.authorize_rate_and_approval(principal, request)
        if not recipient_grant or not content_receipt or not approval_receipt:
            raise PermissionDenied("QQ delivery policy denied")
        if request.supervised and request.human_confirmation_id is None:
            raise PermissionDenied("supervised compose requires fresh human confirmation")
        if not request.supervised and (request.reply_to is None or request.source_output_id is None):
            raise PermissionDenied("automatic QQ reply requires bound inbound reply and semantic output")
        delivery_id = f"qq-delivery-{canonical_hash([endpoint.endpoint_id, request.client_delivery_id])[:40]}"
        attempt_id = f"qq-attempt-{canonical_hash([delivery_id, request.payload_hash, 1])[:40]}"
        self._repository.save_qq_intent(principal, request, delivery_id,
                                        request.payload_hash)
        self._audit.record("qq.delivery.intent", principal, (
            ("delivery_id", delivery_id), ("endpoint_id", endpoint.endpoint_id),
            ("payload_hash", request.payload_hash),
            ("artifact_receipt_count", str(len(artifact_receipts)))))
        try:
            receipt = self._provider.dispatch(
                principal, endpoint, request, delivery_id=delivery_id,
                attempt_id=attempt_id)
            if (type(receipt) is not QQDeliveryReceipt
                    or receipt.delivery_id != delivery_id
                    or receipt.attempt_id != attempt_id
                    or receipt.endpoint_id != endpoint.endpoint_id
                    or receipt.endpoint_version != endpoint.version
                    or receipt.request_hash != request.payload_hash):
                raise VersionConflict("QQ provider receipt escaped exact delivery identity")
        except Exception as exc:
            receipt = QQDeliveryReceipt(
                receipt_id=f"unknown-{attempt_id}", attempt_id=attempt_id,
                delivery_id=delivery_id, endpoint_id=endpoint.endpoint_id,
                endpoint_version=endpoint.version, request_hash=request.payload_hash,
                outcome=QQDeliveryOutcome.UNKNOWN_SIDE_EFFECT,
                provider_action="dispatch", external_message_ids=(),
                raw_response_hash=canonical_hash([type(exc).__name__, attempt_id]),
                observed_at=self._clock.now(), retry_class="reconcile_only")
        self._repository.save_qq_receipt(delivery_id, receipt)
        return receipt

    def cancel_delivery(self, principal: EndpointPrincipal,
                        delivery_id: str) -> QQDeliveryReceipt:
        stored = self._repository.qq_delivery(principal, delivery_id)
        if stored is None:
            raise ValidationError("QQ delivery does not exist")
        request, prior = stored
        endpoint = self._qq_endpoint(principal, request.endpoint_id,
                                     "risk.external_write.qq")
        if prior is not None and prior.outcome is QQDeliveryOutcome.APPLIED:
            raise VersionConflict("applied QQ delivery cannot be retroactively canceled")
        receipt = self._provider.cancel(principal, delivery_id)
        self._validate_qq_receipt(endpoint, request, delivery_id, receipt)
        self._repository.save_qq_receipt(delivery_id, receipt)
        return receipt

    def query_delivery(self, principal: EndpointPrincipal,
                       delivery_id: str) -> QQDeliveryReceipt:
        stored = self._repository.qq_delivery(principal, delivery_id)
        if stored is None:
            raise ValidationError("QQ delivery does not exist")
        request, _ = stored
        endpoint = self._qq_endpoint(principal, request.endpoint_id,
                                     "risk.external_write.qq")
        receipt = self._provider.query(principal, delivery_id)
        self._validate_qq_receipt(endpoint, request, delivery_id, receipt)
        return receipt

    def recover_unknown(self, principal: EndpointPrincipal,
                        delivery_id: str) -> QQDeliveryReceipt:
        stored = self._repository.qq_delivery(principal, delivery_id)
        if stored is None:
            raise ValidationError("QQ delivery does not exist")
        request, prior = stored
        if prior is None or prior.outcome is not QQDeliveryOutcome.UNKNOWN_SIDE_EFFECT:
            raise VersionConflict("only UNKNOWN QQ delivery may be reconciled")
        endpoint = self._qq_endpoint(principal, request.endpoint_id,
                                     "risk.external_write.qq")
        receipt = self._provider.query(principal, delivery_id)
        self._validate_qq_receipt(endpoint, request, delivery_id, receipt)
        self._repository.save_qq_receipt(delivery_id, receipt)
        return receipt

    @staticmethod
    def _validate_qq_receipt(endpoint, request: QQDeliveryRequest,
                             delivery_id: str,
                             receipt: QQDeliveryReceipt) -> None:
        if (type(receipt) is not QQDeliveryReceipt
                or receipt.delivery_id != delivery_id
                or receipt.endpoint_id != endpoint.endpoint_id
                or receipt.endpoint_version != endpoint.version
                or receipt.request_hash != request.payload_hash):
            raise VersionConflict("QQ receipt escaped exact delivery identity")

    def _qq_endpoint(self, principal: EndpointPrincipal, endpoint_id: str,
                     permission: str):
        endpoint = self._repository.endpoint(endpoint_id)
        if endpoint is None or endpoint.state is not EndpointState.PUBLISHED:
            raise CapabilityUnavailable("QQ endpoint is unavailable")
        if endpoint.kind is not EndpointKind.QQ:
            raise CapabilityUnavailable("endpoint kind is not QQ")
        principal.require(permission, deployment_id=endpoint.deployment_id,
                          owner_scope=endpoint.owner_scope)
        return endpoint
