"""Authoritative raw facts and rebuildable cited memory-tree abstractions."""

from __future__ import annotations

from dataclasses import dataclass

from src.domain.retrieval import (MemoryTreeIdentity, OwnerScope, RawFactIdentity,
                                  ValidationError, exact_hash, exact_int, exact_string)


@dataclass(frozen=True, slots=True)
class SourceCitationRef:
    citation_id: str
    source_id: str
    source_version: int
    chunk_id: str
    chunk_hash: str

    def __post_init__(self) -> None:
        exact_string(self.citation_id, "citation_id")
        exact_string(self.source_id, "source_id")
        exact_int(self.source_version, "source_version", 1)
        exact_string(self.chunk_id, "chunk_id")
        exact_hash(self.chunk_hash, "chunk_hash")


@dataclass(frozen=True, slots=True)
class AuthoritativeMemoryFact:
    fact_id: str
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    source_id: str
    source_version: int
    watermark: int
    record_hash: str
    raw_tool_log: RawFactIdentity | None
    summary_text: str

    def __post_init__(self) -> None:
        for name, maximum in (("fact_id", 200), ("deployment_id", 64), ("domain_id", 80), ("source_id", 200)):
            exact_string(getattr(self, name), name, maximum)
        if type(self.owner_scope) is not OwnerScope:
            raise ValidationError("memory fact owner scope is invalid")
        exact_int(self.source_version, "source_version", 1)
        exact_int(self.watermark, "watermark")
        exact_hash(self.record_hash, "record_hash")
        exact_string(self.summary_text, "summary_text", 16_000)


@dataclass(frozen=True, slots=True)
class MemoryTreeNode:
    identity: MemoryTreeIdentity
    deployment_id: str
    owner_scope: OwnerScope
    domain_id: str
    title: str
    summary: str
    citations: tuple[SourceCitationRef, ...]

    def __post_init__(self) -> None:
        if type(self.identity) is not MemoryTreeIdentity or type(self.owner_scope) is not OwnerScope:
            raise ValidationError("memory tree identity or scope is invalid")
        exact_string(self.deployment_id, "deployment_id", 64)
        exact_string(self.domain_id, "domain_id", 80)
        exact_string(self.title, "title", 500)
        exact_string(self.summary, "summary", 16_000)
        if (not self.citations or len(self.citations) > 10_000
                or len({item.citation_id for item in self.citations}) != len(self.citations)):
            raise ValidationError("memory tree citations must be nonempty, unique and bounded")
        if self.identity.source_citation_count != len(self.citations):
            raise ValidationError("memory tree citation count mismatch")

    @property
    def exact_fact(self) -> bool:
        return False

    @property
    def rebuildable(self) -> bool:
        return True
