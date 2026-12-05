"""Package-local deterministic vector fixture for isolated conformance only.

It performs no network or provider action and makes no semantic-quality claim.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import re

from src.domain.storage import (
    RetrievalNamespace,
    StorageConflict,
    StorageValidationError,
    VectorCompactionOutcome,
    VectorCompactionReceipt,
)


_TOKEN = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True, slots=True)
class VectorHit:
    chunk_id: str
    score: int
    metadata: tuple[tuple[str, str | int | bool], ...]


class DeterministicVectorFixture:
    """Exact in-process VectorIndexPort fixture using signed SHA-256 buckets."""

    fixture_version = "det-hash16-v1"
    dimensions = 16
    production_semantic_quality = False

    def __init__(self) -> None:
        self._generations: dict[tuple[str, str, str, str, int], dict[str, tuple[tuple[int, ...], tuple[tuple[str, str | int | bool], ...]]]] = {}
        self._drop_receipts: dict[tuple[str, str, str, str, int], VectorCompactionReceipt] = {}

    @staticmethod
    def embed(text: str) -> tuple[int, ...]:
        if type(text) is not str or not text or len(text) > 1_048_576:
            raise StorageValidationError("fixture text is outside its bound")
        values = [0] * 16
        for token in _TOKEN.findall(text.casefold()):
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            for offset, byte in enumerate(digest):
                values[offset % 16] += (byte & 0x7F) * (1 if byte & 0x80 else -1)
        return tuple(values)

    @staticmethod
    def _key(namespace: RetrievalNamespace, index_id: str, generation: int) -> tuple[str, str, str, str, int]:
        if type(namespace) is not RetrievalNamespace or type(index_id) is not str or not index_id:
            raise StorageValidationError("vector namespace is invalid")
        if type(generation) is not int or generation < 1:
            raise StorageValidationError("vector generation is invalid")
        return (namespace.deployment_id, namespace.owner_scope.value,
                namespace.domain_id, index_id, generation)

    def create_generation(self, namespace: RetrievalNamespace, index_id: str,
                          generation: int) -> str:
        key = self._key(namespace, index_id, generation)
        self._generations.setdefault(key, {})
        return hashlib.sha256(repr(key).encode("utf-8")).hexdigest()

    def upsert(self, namespace: RetrievalNamespace, index_id: str, generation: int,
               chunk_id: str, vector: tuple[int, ...],
               metadata: tuple[tuple[str, str | int | bool], ...]) -> str:
        key = self._key(namespace, index_id, generation)
        if key not in self._generations:
            raise StorageConflict("vector generation is absent")
        if (type(chunk_id) is not str or not chunk_id or type(vector) is not tuple
                or len(vector) != self.dimensions or any(type(item) is not int for item in vector)
                or type(metadata) is not tuple or len(metadata) > 64):
            raise StorageValidationError("vector row is not exact and bounded")
        row = (vector, tuple(sorted(metadata)))
        prior = self._generations[key].get(chunk_id)
        if prior is not None and prior != row:
            raise StorageConflict("idempotent vector upsert changed an existing row")
        self._generations[key][chunk_id] = row
        return hashlib.sha256(repr((key, chunk_id, row)).encode("utf-8")).hexdigest()

    def delete(self, namespace: RetrievalNamespace, index_id: str, generation: int,
               chunk_ids: tuple[str, ...]) -> str:
        key = self._key(namespace, index_id, generation)
        rows = self._generations.get(key)
        if rows is None or type(chunk_ids) is not tuple or len(chunk_ids) > 100_000:
            raise StorageValidationError("vector delete is invalid or unbounded")
        for chunk_id in chunk_ids:
            rows.pop(chunk_id, None)
        return hashlib.sha256(repr((key, chunk_ids)).encode("utf-8")).hexdigest()

    def search(self, namespace: RetrievalNamespace, index_id: str, generation: int,
               query: tuple[int, ...], *, top_k: int,
               metadata_filter: tuple[tuple[str, str | int | bool], ...] = ()) -> tuple[VectorHit, ...]:
        key = self._key(namespace, index_id, generation)
        rows = self._generations.get(key)
        if rows is None or type(query) is not tuple or len(query) != self.dimensions:
            raise StorageConflict("vector query generation or dimensions mismatch")
        if (type(top_k) is not int or not 1 <= top_k <= 50
                or any(type(item) is not int or not math.isfinite(item) for item in query)):
            raise StorageValidationError("vector query is invalid or unbounded")
        required = dict(metadata_filter)
        hits: list[VectorHit] = []
        for chunk_id, (vector, metadata) in rows.items():
            available = dict(metadata)
            if any(available.get(name) != value for name, value in required.items()):
                continue
            score = sum(left * right for left, right in zip(query, vector, strict=True))
            hits.append(VectorHit(chunk_id, score, metadata))
        hits.sort(key=lambda item: (-item.score, item.chunk_id))
        return tuple(hits[:top_k])

    def drop_generation(self, namespace: RetrievalNamespace, index_id: str,
                        generation: int, *, dimensions: int = 16,
                        max_items: int = 100_000) -> VectorCompactionReceipt:
        key = self._key(namespace, index_id, generation)
        if type(dimensions) is not int or dimensions != self.dimensions:
            raise StorageConflict("vector generation dimensions mismatch")
        if type(max_items) is not int or not 1 <= max_items <= 100_000:
            raise StorageValidationError("vector compaction bound is invalid")
        prior = self._drop_receipts.get(key)
        if prior is not None:
            return prior
        rows = self._generations.get(key)
        if rows is not None and len(rows) > max_items:
            raise StorageConflict("vector generation exceeds compaction bound")
        outcome = (VectorCompactionOutcome.APPLIED if rows is not None
                   else VectorCompactionOutcome.CONFIRMED_NOT_PRESENT)
        self._generations.pop(key, None)
        digest = hashlib.sha256(repr((key, outcome.value, dimensions)).encode("utf-8")).hexdigest()
        receipt = VectorCompactionReceipt(namespace, index_id, generation, outcome, digest)
        self._drop_receipts[key] = receipt
        return receipt
