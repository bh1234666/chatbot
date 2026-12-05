"""Ports for deterministic memory-tree rebuilds from authoritative facts."""

from __future__ import annotations

from typing import Protocol

from src.domain.memory import AuthoritativeMemoryFact, MemoryTreeNode, SourceCitationRef
from src.domain.retrieval import OwnerScope


class MemoryAuthorityPort(Protocol):
    def facts(self, *, deployment_id: str, owner_scope: OwnerScope, domain_id: str,
              through_watermark: int, limit: int) -> tuple[AuthoritativeMemoryFact, ...]: ...
    def citations(self, fact: AuthoritativeMemoryFact) -> tuple[SourceCitationRef, ...]: ...


class MemoryTreePort(Protocol):
    def current_version(self, *, deployment_id: str, owner_scope: OwnerScope, domain_id: str) -> int: ...
    def replace_tree(self, *, deployment_id: str, owner_scope: OwnerScope, domain_id: str,
                     expected_version: int, nodes: tuple[MemoryTreeNode, ...],
                     watermark: int) -> None: ...
    def commit(self) -> None: ...
