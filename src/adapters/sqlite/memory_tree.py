"""Memory ports adapted to the existing transactional retrieval storage owner."""
from datetime import datetime, timezone
import hashlib

from src.application.storage.retrieval import RetrievalStorageService, RetrievalMutationContext
from src.domain.storage import (RetrievalNamespace, OwnerScope as StorageScope,
    StoragePrincipal, MemoryTreeProjection)
from src.domain.retrieval import canonical_hash, ValidationError
from .repository import SQLiteStorageUnitOfWork


class SQLiteMemoryTreePort:
    def __init__(self, *, database_path, connection, principal, deployment_id,
                 owner_scope, domain_id, request_id, summaries):
        principal.require(deployment_id=deployment_id, owner_scope=owner_scope,
                          permission="retrieval.write", domains=(domain_id,))
        self.namespace = RetrievalNamespace(deployment_id, StorageScope(owner_scope.value), domain_id)
        # Application retrieval.write delegates only this exact domain's storage
        # write. This is a permission mapping after original actor authorization.
        self.principal = StoragePrincipal(deployment_id, StorageScope(principal.owner_scope.value),
            principal.principal_id, frozenset({"retrieval.index.write"}))
        self.uow = SQLiteStorageUnitOfWork(database_path, connection=connection)
        self.request_id, self.summaries, self.receipt = request_id, summaries, None

    def _namespace(self, deployment_id, owner_scope, domain_id):
        if self.namespace != RetrievalNamespace(deployment_id, StorageScope(owner_scope.value), domain_id):
            raise ValidationError("memory tree adapter namespace changed")

    def current_version(self, *, deployment_id, owner_scope, domain_id):
        self._namespace(deployment_id, owner_scope, domain_id)
        with self.uow as tx:
            return tx.memory_tree_version(namespace=self.namespace)

    def replace_tree(self, *, deployment_id, owner_scope, domain_id, expected_version, nodes, watermark):
        self._namespace(deployment_id, owner_scope, domain_id)
        now = datetime.now(timezone.utc)
        projections = []
        for node in nodes:
            digest = hashlib.sha256(node.summary.encode()).hexdigest()
            summary = self.summaries.get(node.identity.node_id)
            if summary is None or summary["content_hash"] != digest:
                raise ValidationError("memory tree prepared summary does not match rebuild")
            identity = node.identity
            projections.append(MemoryTreeProjection(self.namespace, identity.node_id,
                identity.root_node_id, identity.parent_node_id, identity.depth, identity.tree_version,
                watermark, digest, tuple(c.citation_id for c in node.citations), False, now,
                summary_artifact_ref=summary["artifact_ref"], title=node.title))
        resource = "memory-tree:" + domain_id
        request_hash = canonical_hash({"namespace": [deployment_id, owner_scope.value, domain_id],
            "expected_version": expected_version, "watermark": watermark,
            "nodes": [[node.node_id, node.summary_hash, node.summary_artifact_ref, node.citation_ids]
                      for node in projections]})
        context = RetrievalMutationContext(self.namespace, self.principal, self.request_id,
            self.request_id, request_hash, "retrieval.memory_tree.replace", resource, now)
        self.receipt = dict(RetrievalStorageService(self.uow).replace_memory_tree(context,
            expected_version=expected_version, watermark=watermark, nodes=tuple(projections)))

    def commit(self):
        # Storage already released its savepoint. Only the original Dream owner
        # may commit the surrounding fenced transaction.
        if self.receipt is None:
            raise ValidationError("memory tree replacement has no owner receipt")


class MemoryFactSnapshot:
    def __init__(self, facts, citations):
        self.snapshot, self.references = tuple(facts), citations

    def facts(self, *, deployment_id, owner_scope, domain_id, through_watermark, limit):
        for fact in self.snapshot:
            if (fact.deployment_id != deployment_id or fact.owner_scope != owner_scope
                    or fact.domain_id != domain_id or fact.watermark > through_watermark):
                raise ValidationError("memory fact snapshot escaped admitted namespace or watermark")
        return self.snapshot[:limit]

    def citations(self, fact):
        refs = self.references.get(fact.fact_id, ())
        if any(ref.source_id != fact.source_id or ref.source_version != fact.source_version for ref in refs):
            raise ValidationError("memory citation differs from its exact fact")
        return refs


class MemoryTreePlan:
    """Pure preparation port; its result is re-executed through SQLite at commit."""
    def __init__(self, version):
        self.version, self.nodes = version, None

    def current_version(self, **namespace):
        return self.version

    def replace_tree(self, *, expected_version, nodes, **namespace):
        if expected_version != self.version:
            raise ValidationError("memory plan version changed")
        self.nodes = nodes

    def commit(self):
        if self.nodes is None:
            raise ValidationError("memory plan has no replacement")
