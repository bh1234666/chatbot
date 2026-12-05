"""Local deterministic and isolated real-provider PORT-RAG-03 adapters."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
import struct
from typing import Protocol

from src.domain.endpoints.errors import CapabilityUnavailable, ValidationError
from src.domain.endpoints.model import (
    EmbeddingReceipt, EmbeddingRequest, EmbeddingUsage, EndpointMode,
    ProviderAttempt, ProviderOutcome, canonical_hash, vector_hash,
)


LOCAL_FIXTURE_VERSION = "det-hash16-v1"
LOCAL_DIMENSIONS = 16


def deterministic_vector(text: str, dimensions: int = LOCAL_DIMENSIONS,
                         normalization: str = "l2") -> tuple[float, ...]:
    """Fixed-dimensional hash-seeded offline vector with no semantic claim."""
    if type(text) is not str or dimensions != LOCAL_DIMENSIONS:
        raise ValidationError("local fixture supports exactly 16 dimensions")
    seed = hashlib.sha256((LOCAL_FIXTURE_VERSION + "\0" + text).encode("utf-8")).digest()
    values = []
    for index in range(dimensions):
        word = struct.unpack(">H", seed[index * 2:index * 2 + 2])[0]
        values.append((word / 32767.5) - 1.0)
    if normalization in ("l2", "unit"):
        magnitude = math.sqrt(sum(value * value for value in values))
        values = [value / magnitude for value in values]
    elif normalization != "none":
        raise ValidationError("local normalization is not supported")
    return tuple(float(value) for value in values)


class DeterministicLocalEmbeddingProvider:
    """Pure local fixture adapter: offline, fixed 16D, hash-seeded, non-semantic."""

    def __init__(self, now=lambda: datetime.now(timezone.utc)) -> None:
        self._now = now

    def embed(self, request: EmbeddingRequest,
              attempt: ProviderAttempt) -> EmbeddingReceipt:
        if (attempt.mode is not EndpointMode.LOCAL_DETERMINISTIC
                or request.dimensions != LOCAL_DIMENSIONS
                or request.model_version != LOCAL_FIXTURE_VERSION):
            raise CapabilityUnavailable("request is not the deterministic local fixture identity")
        vectors = tuple(deterministic_vector(text, request.dimensions,
                                             request.normalization)
                        for text in request.ordered_texts)
        return EmbeddingReceipt(
            receipt_id=f"local-{canonical_hash([attempt.attempt_id, request.request_hash])[:48]}",
            attempt=attempt, outcome=ProviderOutcome.APPLIED,
            ordered_vectors=vectors,
            ordered_vector_hashes=tuple(vector_hash(item) for item in vectors),
            dimensions=request.dimensions, normalization=request.normalization,
            provider_model_fingerprint=canonical_hash([
                request.provider_ref, request.model, request.model_version,
                request.dimensions, request.normalization]),
            usage=EmbeddingUsage(len(request.ordered_texts),
                                 sum(map(len, request.ordered_texts)), 0),
            observed_at=self._now(), retry_class="never")

    def reconcile(self, request: EmbeddingRequest,
                  attempt: ProviderAttempt) -> EmbeddingReceipt:
        return self.embed(request, attempt)


@dataclass(frozen=True, slots=True)
class RealEmbeddingResponse:
    receipt_id: str
    request_hash: str
    vectors: tuple[tuple[float, ...], ...]
    provider_model_fingerprint: str
    provider_units: int
    observed_at: datetime


class AuthenticatedEmbeddingTransportPort(Protocol):
    """Operator-configured transport; addresses/secrets never originate in content."""

    def invoke(self, request: EmbeddingRequest,
               attempt: ProviderAttempt) -> RealEmbeddingResponse: ...
    def reconcile(self, request: EmbeddingRequest,
                  attempt: ProviderAttempt) -> RealEmbeddingResponse | None: ...


class RealEmbeddingProviderBoundary:
    """Real-mode adapter boundary, isolated from the deterministic local provider."""

    def __init__(self, transport: AuthenticatedEmbeddingTransportPort) -> None:
        self._transport = transport

    def embed(self, request: EmbeddingRequest,
              attempt: ProviderAttempt) -> EmbeddingReceipt:
        if attempt.mode is not EndpointMode.REAL_PROVIDER:
            raise CapabilityUnavailable("real transport rejected a local-mode attempt")
        return self._receipt(request, attempt, self._transport.invoke(request, attempt))

    def reconcile(self, request: EmbeddingRequest,
                  attempt: ProviderAttempt) -> EmbeddingReceipt:
        response = self._transport.reconcile(request, attempt)
        if response is None:
            return EmbeddingReceipt(
                receipt_id=f"unknown-{attempt.attempt_id}", attempt=attempt,
                outcome=ProviderOutcome.UNKNOWN, ordered_vectors=(),
                ordered_vector_hashes=(), dimensions=request.dimensions,
                normalization=request.normalization,
                provider_model_fingerprint=canonical_hash([
                    request.provider_ref, request.model, request.model_version,
                    request.dimensions, request.normalization]),
                usage=EmbeddingUsage(len(request.ordered_texts),
                                     sum(map(len, request.ordered_texts)), 0),
                observed_at=datetime.now(timezone.utc),
                error_code="RECONCILIATION_INCONCLUSIVE",
                retry_class="reconcile_only")
        return self._receipt(request, attempt, response)

    @staticmethod
    def _receipt(request: EmbeddingRequest, attempt: ProviderAttempt,
                 response: RealEmbeddingResponse) -> EmbeddingReceipt:
        if (type(response) is not RealEmbeddingResponse
                or response.request_hash != request.request_hash
                or len(response.vectors) != len(request.ordered_texts)):
            raise ValidationError("real provider response escaped exact request")
        return EmbeddingReceipt(
            receipt_id=response.receipt_id, attempt=attempt,
            outcome=ProviderOutcome.APPLIED,
            ordered_vectors=response.vectors,
            ordered_vector_hashes=tuple(vector_hash(item) for item in response.vectors),
            dimensions=request.dimensions, normalization=request.normalization,
            provider_model_fingerprint=response.provider_model_fingerprint,
            usage=EmbeddingUsage(len(request.ordered_texts),
                                 sum(map(len, request.ordered_texts)),
                                 response.provider_units),
            observed_at=response.observed_at, retry_class="never")

