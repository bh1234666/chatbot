"""Bounded large-document and deterministic hybrid ranking policies."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .errors import ValidationError
from .model import Candidate, RankedCandidate, exact_int, exact_string


@dataclass(frozen=True, slots=True)
class LargeDocumentPolicy:
    version: int = 1
    byte_threshold: int = 5_242_880
    token_threshold: int = 100_000
    page_threshold: int = 200
    chunk_threshold: int = 1_000
    complex_mime_prefixes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("version", "byte_threshold", "token_threshold", "page_threshold", "chunk_threshold"):
            exact_int(getattr(self, name), name, 1)
        if len(self.complex_mime_prefixes) > 64:
            raise ValidationError("complex MIME policy is unbounded")

    def classify(self, *, byte_count: int, estimated_tokens: int, pages: int,
                 estimated_chunks: int, mime: str) -> tuple[bool, tuple[str, ...]]:
        exact_string(mime, "mime")
        values = (("BYTES", byte_count, self.byte_threshold), ("TOKENS", estimated_tokens, self.token_threshold),
                  ("PAGES", pages, self.page_threshold), ("CHUNKS", estimated_chunks, self.chunk_threshold))
        reasons = tuple(name for name, value, threshold in values if exact_int(value, name.lower()) >= threshold)
        if any(mime.startswith(prefix) for prefix in self.complex_mime_prefixes):
            reasons += ("COMPLEX_MIME",)
        return bool(reasons), reasons


@dataclass(frozen=True, slots=True)
class RetrievalLimits:
    max_source_bytes: int = 1_073_741_824
    max_pages: int = 1_000_000
    max_tokens: int = 100_000_000
    max_chunks: int = 1_000_000
    max_chunk_bytes: int = 262_144
    max_overlap_bytes: int = 65_536
    max_dimensions: int = 65_536
    max_batch: int = 512
    max_queued_jobs: int = 10_000
    max_workers: int = 64
    max_attempts: int = 5
    max_checkpoint_bytes: int = 262_144
    max_query_characters: int = 16_000
    max_domains: int = 32
    max_candidates: int = 1_000
    max_citations: int = 50
    max_generations: int = 16

    def __post_init__(self) -> None:
        for name in self.__slots__:
            exact_int(getattr(self, name), name, 1)


@dataclass(frozen=True, slots=True)
class HybridFusionPolicy:
    version: int = 1
    vector_weight: float = 0.7
    lexical_weight: float = 0.3
    reciprocal_rank_constant: int = 60

    def __post_init__(self) -> None:
        exact_int(self.version, "fusion.version", 1)
        exact_int(self.reciprocal_rank_constant, "reciprocal_rank_constant", 1, 1000)
        if (type(self.vector_weight) is not float or type(self.lexical_weight) is not float
                or self.vector_weight <= 0.0 or self.lexical_weight < 0.0
                or abs(self.vector_weight + self.lexical_weight - 1.0) > 1e-9):
            raise ValidationError("fusion weights must be finite, nonnegative and sum to one")

    def fuse(self, vector: Iterable[Candidate], lexical: Iterable[Candidate]) -> tuple[RankedCandidate, ...]:
        vectors = tuple(vector)
        lexicals = tuple(lexical)
        vector_rank = {item.chunk_id: position for position, item in enumerate(vectors, 1)}
        lexical_rank = {item.chunk_id: position for position, item in enumerate(lexicals, 1)}
        by_id = {item.chunk_id: item for item in vectors}
        for item in lexicals:
            prior = by_id.get(item.chunk_id)
            if prior is not None and (prior.deployment_id, prior.owner_scope, prior.domain_id,
                    prior.index_id, prior.namespace, prior.index_version, prior.generation,
                    prior.source_id, prior.source_version, prior.source_hash,
                    prior.chunk_id, prior.chunk_hash, prior.source_span, prior.chunk_ordinal) != (
                    item.deployment_id, item.owner_scope, item.domain_id, item.index_id,
                    item.namespace, item.index_version, item.generation, item.source_id,
                    item.source_version, item.source_hash, item.chunk_id, item.chunk_hash,
                    item.source_span, item.chunk_ordinal):
                raise ValidationError("vector and lexical identities disagree")
            by_id.setdefault(item.chunk_id, item)
        ranked = []
        for chunk_id, item in by_id.items():
            vr = vector_rank.get(chunk_id)
            lr = lexical_rank.get(chunk_id)
            score = ((self.vector_weight / (self.reciprocal_rank_constant + vr)) if vr else 0.0)
            score += ((self.lexical_weight / (self.reciprocal_rank_constant + lr)) if lr else 0.0)
            ranked.append(RankedCandidate(item, score, vr, lr))
        return tuple(sorted(ranked, key=lambda item: (-item.fusion_score, item.candidate.domain_id,
                           item.candidate.source_id, item.candidate.source_version,
                           item.candidate.chunk_ordinal, item.candidate.chunk_id)))
