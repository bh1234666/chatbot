"""Deterministically rebuild cited navigation summaries without replacing raw facts."""

from __future__ import annotations

from src.domain.memory import MemoryTreeNode
from src.domain.memory.abstraction import split_merge_facts
from src.domain.retrieval import (MemoryTreeIdentity, OwnerScope, Principal, ValidationError,
                                  canonical_hash, exact_int, exact_string, stable_id)

from .ports import MemoryAuthorityPort, MemoryTreePort


class MemoryTreeRebuildService:
    def __init__(self, authority: MemoryAuthorityPort, tree: MemoryTreePort) -> None:
        if authority is None or tree is None:
            raise ValidationError("memory authority and tree ports are required")
        self._authority = authority
        self._tree = tree

    def rebuild(self, *, principal: Principal, deployment_id: str, owner_scope: OwnerScope,
                domain_id: str, watermark: int, expected_tree_version: int,
                max_facts: int = 10_000, group_size: int = 64) -> tuple[MemoryTreeNode, ...]:
        principal.require(deployment_id=deployment_id, owner_scope=owner_scope,
                          permission="retrieval.write", domains=(domain_id,))
        exact_string(domain_id, "domain_id", 80)
        exact_int(watermark, "watermark")
        exact_int(expected_tree_version, "expected_tree_version")
        exact_int(max_facts, "max_facts", 1, 10_000)
        exact_int(group_size, "group_size", 1, 256)
        current = self._tree.current_version(deployment_id=deployment_id,
            owner_scope=owner_scope, domain_id=domain_id)
        if current != expected_tree_version:
            raise ValidationError("memory tree CAS version changed")
        facts = self._authority.facts(deployment_id=deployment_id, owner_scope=owner_scope,
            domain_id=domain_id, through_watermark=watermark, limit=max_facts + 1)
        if len(facts) > max_facts:
            raise ValidationError("memory tree exceeds its complete-rebuild fact bound")
        ordered = tuple(sorted(facts, key=lambda item: (item.watermark, item.source_id,
                                                        item.source_version, item.fact_id)))
        if any(item.watermark > watermark for item in ordered):
            raise ValidationError("memory authority returned a future fact")
        tree_version = current + 1
        root_id = stable_id("memroot", deployment_id, owner_scope.value, domain_id, watermark, tree_version)
        children, groups, group, group_chars = [], [], [], 0
        for unit in split_merge_facts(ordered):
            if group and (len(group) >= group_size or group_chars + 1 + len(unit.text) > 4000):
                groups.append(tuple(group)); group, group_chars = [], 0
            group_chars += len(unit.text) + bool(group)
            group.append(unit)
        if group:
            groups.append(tuple(group))
        offset = 0
        for group in groups:
            by_citation = {}
            for fact in (fact for unit in group for fact in unit.facts):
                fact_citations = self._authority.citations(fact)
                if not fact_citations:
                    raise ValidationError("memory authority fact has no authoritative citation")
                for citation in fact_citations:
                    if citation.citation_id in by_citation and by_citation[citation.citation_id] != citation:
                        raise ValidationError("memory authority citation identity conflicts")
                    by_citation[citation.citation_id] = citation
            citations = tuple(by_citation.values())
            summary = "\n".join(unit.text for unit in group)
            node_id = stable_id("memnode", root_id, offset, canonical_hash({
                "text": summary, "citations": sorted(by_citation), "policy": "lossless-paragraph-exact-merge-v1"}))
            identity = MemoryTreeIdentity(node_id, root_id, root_id, 1, tree_version,
                                          watermark, len(citations))
            children.append(MemoryTreeNode(identity, deployment_id, owner_scope, domain_id,
                f"Memory {offset + 1}-{offset + len(group)}", summary, citations))
            offset += len(group)
        root_by_citation = {}
        for child in children:
            for citation in child.citations:
                if citation.citation_id in root_by_citation and root_by_citation[citation.citation_id] != citation:
                    raise ValidationError("memory authority citation identity conflicts")
                root_by_citation[citation.citation_id] = citation
        root_citations = tuple(root_by_citation.values())
        nodes = tuple(children)
        if root_citations:
            root_identity = MemoryTreeIdentity(root_id, root_id, None, 0, tree_version,
                                               watermark, len(root_citations))
            root_summary = canonical_hash({"child_ids": [node.identity.node_id for node in children],
                                           "watermark": watermark, "tree_version": tree_version})
            root = MemoryTreeNode(root_identity, deployment_id, owner_scope, domain_id,
                                  "Memory", f"Rebuild fingerprint {root_summary}", root_citations)
            nodes = (root,) + nodes
        self._tree.replace_tree(deployment_id=deployment_id, owner_scope=owner_scope,
            domain_id=domain_id, expected_version=current, nodes=nodes, watermark=watermark)
        self._tree.commit()
        return nodes
