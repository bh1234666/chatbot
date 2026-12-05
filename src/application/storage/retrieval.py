"""CMP-11 transactional retrieval persistence service.

CMP-07 remains the state/policy owner.  This service accepts already-authorized,
typed storage facts and guarantees namespace containment, CAS, exact retry,
correlated events and redacted synchronous projections in one unit of work.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone

from src.domain.storage import (
    MemoryTreeProjection,
    OwnerScope,
    RetrievalChunk,
    RetrievalCitation,
    RetrievalDomain,
    RetrievalEmbedding,
    RetrievalIdempotencyRecord,
    RetrievalIndex,
    RetrievalIndexState,
    RetrievalNamespace,
    RetrievalPublicProjection,
    RetrievalQueryAudit,
    RawToolLogFact,
    RetrievalSource,
    RetrievalSourceState,
    RetrievalStorageEvent,
    StorageConflict,
    StorageIdentity,
    StorageNotFound,
    StoragePrincipal,
    StorageValidationError,
    VectorCompactionOutcome,
    VectorCompactionReceipt,
    exact_digest,
    exact_int,
    exact_string,
    exact_time,
)

from .ports import StorageUnitOfWorkPort, VectorIndexPort


@dataclass(frozen=True, slots=True)
class RetrievalMutationContext:
    namespace: RetrievalNamespace
    principal: StoragePrincipal
    correlation_id: str
    idempotency_key: str
    request_hash: str
    operation: str
    resource_id: str
    occurred_at: datetime

    def __post_init__(self) -> None:
        if type(self.namespace) is not RetrievalNamespace or type(self.principal) is not StoragePrincipal:
            raise StorageValidationError("retrieval context namespace or principal is invalid")
        for value, name in ((self.correlation_id, "correlation_id"),
                            (self.idempotency_key, "idempotency_key"),
                            (self.operation, "operation"),
                            (self.resource_id, "resource_id")):
            exact_string(value, name)
        exact_digest(self.request_hash, "request_hash")
        exact_time(self.occurred_at, "occurred_at")


class RetrievalStorageService:
    def __init__(self, unit_of_work: StorageUnitOfWorkPort,
                 vector_index: VectorIndexPort | None = None) -> None:
        self._unit_of_work = unit_of_work
        self._vector_index = vector_index

    @staticmethod
    def _authorize(context: RetrievalMutationContext, capability: str) -> None:
        identity = StorageIdentity(context.namespace.deployment_id,
                                   context.namespace.owner_scope,
                                   context.correlation_id, context.resource_id)
        context.principal.require(identity, capability)

    @staticmethod
    def _replay(tx, context: RetrievalMutationContext):
        stored = tx.retrieval_idempotency(
            namespace=context.namespace, principal_id=context.principal.principal_id,
            key=context.idempotency_key)
        if stored is None:
            return None
        if (stored.operation != context.operation
                or stored.requested_resource_id != context.resource_id
                or stored.request_hash != context.request_hash):
            raise StorageConflict("Idempotency identity was reused for changed input")
        return stored.response

    @staticmethod
    def _finish(tx, context: RetrievalMutationContext,
                response: tuple[tuple[str, str | int | bool], ...],
                event_type: str) -> tuple[tuple[str, str | int | bool], ...]:
        stream_id = f"retrieval:{context.namespace.domain_id}:{context.resource_id}"
        event = RetrievalStorageEvent(
            context.namespace, stream_id,
            tx.next_retrieval_stream_seq(stream_id=stream_id),
            context.correlation_id, event_type, 1, response,
            context.occurred_at)
        tx.append_retrieval_event(event)
        tx.save_retrieval_idempotency(RetrievalIdempotencyRecord(
            context.namespace, context.principal.principal_id,
            context.idempotency_key, context.operation, context.resource_id,
            context.request_hash, response, context.occurred_at))
        tx.commit()
        return response

    def register_domain(self, context: RetrievalMutationContext,
                        domain: RetrievalDomain) -> tuple[tuple[str, str | int | bool], ...]:
        self._authorize(context, "retrieval.admin")
        if domain.namespace != context.namespace or context.resource_id != domain.namespace.domain_id:
            raise StorageConflict("Domain command identity mismatch")
        with self._unit_of_work as tx:
            replay = self._replay(tx, context)
            if replay is not None:
                return replay
            if tx.retrieval_domain(context.namespace) is not None:
                raise StorageConflict("Retrieval domain already exists")
            tx.save_retrieval_domain(domain)
            fields = (("kind", "domain"), ("resource_id", domain.namespace.domain_id),
                      ("version", domain.version), ("state", domain.status))
            tx.save_retrieval_projection(RetrievalPublicProjection(
                context.namespace, "domain", domain.namespace.domain_id,
                domain.version, fields, context.occurred_at))
            return self._finish(tx, context, fields, "retrieval.domain.registered")

    def register_source(self, context: RetrievalMutationContext,
                        source: RetrievalSource) -> tuple[tuple[str, str | int | bool], ...]:
        self._authorize(context, "retrieval.source.write")
        if source.namespace != context.namespace or source.source_id != context.resource_id:
            raise StorageConflict("Source command identity mismatch")
        with self._unit_of_work as tx:
            replay = self._replay(tx, context)
            if replay is not None:
                return replay
            if tx.retrieval_domain(context.namespace) is None:
                raise StorageNotFound("retrieval domain")
            tx.save_retrieval_source(source, None)
            fields = self._source_fields(source)
            tx.save_retrieval_projection(RetrievalPublicProjection(
                context.namespace, "source", source.source_id, source.version,
                fields, context.occurred_at))
            return self._finish(tx, context, fields, "retrieval.source.registered")

    def update_source(self, context: RetrievalMutationContext, *, expected_version: int,
                      source_version: int, content_hash: str, byte_count: int,
                      mime: str, visible_watermark: int) -> tuple[tuple[str, str | int | bool], ...]:
        self._authorize(context, "retrieval.source.write")
        with self._unit_of_work as tx:
            replay = self._replay(tx, context)
            if replay is not None:
                return replay
            current = tx.retrieval_source(namespace=context.namespace,
                                          source_id=context.resource_id)
            if current is None:
                raise StorageNotFound("retrieval source")
            changed = current.updated(source_version=source_version,
                                      content_hash=content_hash, byte_count=byte_count,
                                      mime=mime, visible_watermark=visible_watermark,
                                      expected_version=expected_version,
                                      now=context.occurred_at)
            tx.save_retrieval_source(changed, expected_version)
            fields = self._source_fields(changed)
            tx.save_retrieval_projection(RetrievalPublicProjection(
                context.namespace, "source", changed.source_id, changed.version,
                fields, context.occurred_at))
            return self._finish(tx, context, fields, "retrieval.source.stale")

    def tombstone_source(self, context: RetrievalMutationContext, *, expected_version: int,
                         visible_watermark: int) -> tuple[tuple[str, str | int | bool], ...]:
        self._authorize(context, "retrieval.source.write")
        with self._unit_of_work as tx:
            replay = self._replay(tx, context)
            if replay is not None:
                return replay
            current = tx.retrieval_source(namespace=context.namespace,
                                          source_id=context.resource_id)
            if current is None:
                raise StorageNotFound("retrieval source")
            changed = current.tombstone(expected_version=expected_version,
                                        visible_watermark=visible_watermark,
                                        now=context.occurred_at)
            tx.save_retrieval_source(changed, expected_version)
            fields = self._source_fields(changed)
            tx.save_retrieval_projection(RetrievalPublicProjection(
                context.namespace, "source", changed.source_id, changed.version,
                fields, context.occurred_at))
            return self._finish(tx, context, fields, "retrieval.source.tombstoned")

    @staticmethod
    def _source_fields(source: RetrievalSource) -> tuple[tuple[str, str | int | bool], ...]:
        return (("kind", "source"), ("resource_id", source.source_id),
                ("version", source.version), ("source_version", source.source_version),
                ("state", source.state.value),
                ("visible_watermark", source.visible_watermark),
                ("content_hash", source.content_hash))

    def persist_generation(self, context: RetrievalMutationContext, *, index: RetrievalIndex,
                           expected_version: int | None,
                           chunks: tuple[RetrievalChunk, ...],
                           embeddings: tuple[RetrievalEmbedding, ...]) -> tuple[tuple[str, str | int | bool], ...]:
        self._authorize(context, "retrieval.index.write")
        if (index.namespace != context.namespace or index.index_id != context.resource_id
                or type(chunks) is not tuple or type(embeddings) is not tuple):
            raise StorageConflict("Generation command identity mismatch")
        if len(chunks) > 100_000 or len(embeddings) > 100_000:
            raise StorageValidationError("Generation batch exceeds storage bound")
        with self._unit_of_work as tx:
            replay = self._replay(tx, context)
            if replay is not None:
                return replay
            tx.save_retrieval_index(index, expected_version)
            for chunk in chunks:
                if chunk.namespace != context.namespace or chunk.index_id != index.index_id or chunk.generation != index.generation:
                    raise StorageConflict("Chunk namespace or generation mismatch")
                tx.save_retrieval_chunk(chunk)
            for embedding in embeddings:
                if embedding.namespace != context.namespace or embedding.index_id != index.index_id or embedding.generation != index.generation:
                    raise StorageConflict("Embedding namespace or generation mismatch")
                tx.save_retrieval_embedding(embedding)
            fields = (("kind", "index"), ("resource_id", index.index_id),
                      ("generation", index.generation), ("version", index.version),
                      ("state", index.state.value), ("active", index.active),
                      ("source_watermark", index.source_watermark),
                      ("chunk_count", len(chunks)),
                      ("embedding_count", len(embeddings)))
            tx.save_retrieval_projection(RetrievalPublicProjection(
                context.namespace, "index", f"{index.index_id}:{index.generation}",
                index.version, fields, context.occurred_at))
            return self._finish(tx, context, fields, "retrieval.index.persisted")

    def record_query(self, context: RetrievalMutationContext, *, query: RetrievalQueryAudit,
                     citations: tuple[RetrievalCitation, ...]) -> tuple[tuple[str, str | int | bool], ...]:
        self._authorize(context, "retrieval.query")
        if query.namespace != context.namespace or query.query_id != context.resource_id:
            raise StorageConflict("Query command identity mismatch")
        with self._unit_of_work as tx:
            replay = self._replay(tx, context)
            if replay is not None:
                return replay
            tx.save_retrieval_query(query)
            for citation in citations:
                if citation.namespace != context.namespace or citation.query_id != query.query_id:
                    raise StorageConflict("Citation query identity mismatch")
                tx.save_retrieval_citation(citation)
            fields = (("kind", "query"), ("resource_id", query.query_id),
                      ("state", query.status), ("mode", query.mode),
                      ("citation_count", len(citations)),
                      ("fingerprint", query.result_fingerprint or query.request_hash))
            tx.save_retrieval_projection(RetrievalPublicProjection(
                context.namespace, "query", query.query_id, 1, fields,
                context.occurred_at))
            return self._finish(tx, context, fields, "retrieval.query.recorded")

    def read_citation(self, *, namespace: RetrievalNamespace, principal: StoragePrincipal,
                      citation_id: str) -> RetrievalCitation:
        principal.require(StorageIdentity(namespace.deployment_id, namespace.owner_scope,
                                          f"read:{citation_id}", citation_id),
                          "retrieval.source.read")
        with self._unit_of_work as tx:
            citation = tx.retrieval_citation(namespace=namespace, citation_id=citation_id)
            if citation is None:
                raise StorageNotFound("retrieval citation")
            source = tx.retrieval_source(namespace=namespace, source_id=citation.source_id)
            if (source is None or source.state in {RetrievalSourceState.TOMBSTONED,
                                                   RetrievalSourceState.DELETED}
                    or source.source_version != citation.source_version
                    or source.content_hash != citation.content_hash
                    or dict(source.classification).get("retention_state", "retained") not in
                    {"retained", "retention_limited"}):
                raise StorageConflict("Citation authority is stale or unavailable")
            return citation

    def exact_tool_log(self, *, namespace: RetrievalNamespace,
                       principal: StoragePrincipal, operation_id: str,
                       event_type: str | None = None,
                       correlation_id: str | None = None,
                       tool_id: str | None = None,
                       limit: int = 100) -> tuple[RawToolLogFact, ...]:
        principal.require(StorageIdentity(namespace.deployment_id, namespace.owner_scope,
                                          f"raw-log:{operation_id}", operation_id),
                          "retrieval.source.read")
        exact_string(operation_id, "operation_id")
        for value, name in ((event_type, "event_type"),
                            (correlation_id, "correlation_id"),
                            (tool_id, "tool_id")):
            if value is not None:
                exact_string(value, name)
        exact_int(limit, "limit", minimum=1, maximum=1000)
        with self._unit_of_work as tx:
            return tx.raw_tool_log(namespace=namespace, operation_id=operation_id,
                                   event_type=event_type, correlation_id=correlation_id,
                                   tool_id=tool_id, limit=limit)

    def read_memory_tree(self, *, namespace: RetrievalNamespace,
                         principal: StoragePrincipal, root_node_id: str,
                         limit: int = 1000) -> tuple[MemoryTreeProjection, ...]:
        principal.require(StorageIdentity(namespace.deployment_id, namespace.owner_scope,
                                          f"memory-tree:{root_node_id}", root_node_id),
                          "retrieval.source.read")
        exact_string(root_node_id, "root_node_id")
        exact_int(limit, "limit", minimum=1, maximum=10_000)
        with self._unit_of_work as tx:
            return tx.memory_tree(namespace=namespace, root_node_id=root_node_id,
                                  limit=limit)

    def cleanup_memory_dag(self, context: RetrievalMutationContext, plan):
        from src.domain.storage.knowledge import MemoryDAGCleanupPlan
        self._authorize(context,'retrieval.index.write')
        if type(plan) is not MemoryDAGCleanupPlan or plan.policy_version!='memory-navigation-dag-v1':
            raise StorageValidationError('Memory DAG cleanup requires the exact bounded policy plan')
        if (plan.snapshot.deployment_id!=context.namespace.deployment_id
                or plan.snapshot.owner_scope!=context.namespace.owner_scope
                or context.resource_id!='memory-dag-cleanup:'+context.namespace.owner_scope.value
                or context.request_hash!=plan.fingerprint):
            raise StorageConflict('DAG cleanup context differs from the admitted snapshot')
        with self._unit_of_work as tx:
            replay=self._replay(tx,context)
            if replay is not None:return replay
            current=tx.knowledge_graph_snapshot(deployment_id=plan.snapshot.deployment_id,owner_scope=plan.snapshot.owner_scope)
            if current.fingerprint!=plan.snapshot.fingerprint:
                raise StorageConflict('Knowledge graph snapshot CAS changed')
            checked=tx.memory_dag_cleanup_plan(current)
            if checked.fingerprint!=plan.fingerprint:
                raise StorageConflict('Knowledge graph source authority changed after planning')
            selected={'node':set(plan.invalid_node_ids),'edge':set(plan.invalid_edge_ids)}
            changed={'node':0,'edge':0}
            for record in plan.snapshot.records:
                if record.row[record.kind+'_id'] in selected[record.kind]:
                    changed[record.kind]+=int(tx.mark_memory_tree_ineligible(owner_scope=plan.snapshot.owner_scope,
                        record=record,reason='citation_authority_changed',updated_at=context.occurred_at))
            fields=(('kind','memory_dag_cleanup'),('resource_id',context.resource_id),
                ('producer','retrieval-memory-tree'),('policy_version',plan.policy_version),
                ('snapshot_hash',plan.snapshot.fingerprint),('complete_snapshot',True),
                ('checked_records',len(plan.snapshot.records)),('invalidated_nodes',changed['node']),
                ('invalidated_edges',changed['edge']),('outcome','APPLIED' if any(changed.values()) else 'NO_CHANGE'))
            return self._finish(tx,context,fields,'retrieval.memory_dag.cleaned')

    def decay_knowledge_salience(self, context: RetrievalMutationContext, plan):
        import json
        from src.domain.storage.knowledge import KnowledgeSaliencePlan
        self._authorize(context,'retrieval.index.write')
        if type(plan) is not KnowledgeSaliencePlan or plan.policy_version!='source-recency-half-life-30d-v1':
            raise StorageValidationError('Salience requires an exact original policy plan')
        if (plan.snapshot.deployment_id!=context.namespace.deployment_id or plan.snapshot.owner_scope!=context.namespace.owner_scope
                or context.resource_id!='knowledge-salience:'+context.namespace.owner_scope.value or context.request_hash!=plan.fingerprint):
            raise StorageConflict('Salience context differs from original snapshot')
        with self._unit_of_work as tx:
            replay=self._replay(tx,context)
            if replay is not None:return replay
            current=tx.knowledge_graph_snapshot(deployment_id=plan.snapshot.deployment_id,owner_scope=plan.snapshot.owner_scope)
            if current.fingerprint!=plan.snapshot.fingerprint:raise StorageConflict('Salience graph CAS changed')
            checked=tx.knowledge_salience_plan(current,plan.as_of)
            if checked.fingerprint!=plan.fingerprint:raise StorageConflict('Salience original source authority changed')
            records={r.row['node_id']:r for r in current.records if r.kind=='node'}
            applied=sum(int(tx.apply_knowledge_salience(record=records[m['id']],mutation=m,updated_at=context.occurred_at)) for m in json.loads(plan.mutations_json))
            fields=(('kind','knowledge_salience'),('resource_id',context.resource_id),('policy_version',plan.policy_version),
                ('snapshot_hash',current.fingerprint),('plan_hash',plan.fingerprint),('as_of',plan.as_of),
                ('checked_records',len(records)),('updated_nodes',applied),('producer','retrieval-memory-tree'),
                ('outcome','APPLIED' if applied else 'NO_CHANGE'))
            return self._finish(tx,context,fields,'retrieval.knowledge_salience.decayed')

    def refine_knowledge_edges(self, context: RetrievalMutationContext, plan):
        import json
        from src.domain.storage.knowledge import KnowledgeEdgeRefinePlan
        self._authorize(context,'retrieval.index.write')
        if type(plan) is not KnowledgeEdgeRefinePlan or plan.policy_version!='citation-supported-navigation-v1':
            raise StorageValidationError('Edge refinement requires original policy plan')
        if (plan.snapshot.deployment_id!=context.namespace.deployment_id or plan.snapshot.owner_scope!=context.namespace.owner_scope
                or context.resource_id!='knowledge-edge-refine:'+context.namespace.owner_scope.value or context.request_hash!=plan.fingerprint):
            raise StorageConflict('Edge refinement context differs from admitted snapshot')
        with self._unit_of_work as tx:
            replay=self._replay(tx,context)
            if replay is not None:return replay
            current=tx.knowledge_graph_snapshot(deployment_id=plan.snapshot.deployment_id,owner_scope=plan.snapshot.owner_scope)
            if current.fingerprint!=plan.snapshot.fingerprint:raise StorageConflict('Edge refinement snapshot CAS changed')
            checked=tx.knowledge_edge_refine_plan(current)
            if checked.fingerprint!=plan.fingerprint:raise StorageConflict('Edge refinement citation authority changed')
            records={r.row['edge_id']:r for r in current.records if r.kind=='edge'}
            applied=sum(int(tx.apply_knowledge_edge_refine(record=records[m['id']],mutation=m,updated_at=context.occurred_at)) for m in json.loads(plan.mutations_json))
            fields=(('kind','knowledge_edge_refine'),('resource_id',context.resource_id),('policy_version',plan.policy_version),
                ('snapshot_hash',current.fingerprint),('plan_hash',plan.fingerprint),('updated_edges',applied),
                ('outcome','APPLIED' if applied else 'NO_CHANGE'))
            return self._finish(tx,context,fields,'retrieval.knowledge_edges.refined')

    def replace_memory_tree(self, context: RetrievalMutationContext, *,
                            expected_version: int, watermark: int,
                            nodes: tuple[MemoryTreeProjection, ...]) -> tuple[tuple[str, str | int | bool], ...]:
        """Replace one domain's abstraction, including an empty version, atomically."""
        self._authorize(context, "retrieval.index.write")
        exact_int(expected_version, "expected_version")
        exact_int(watermark, "watermark")
        if type(nodes) is not tuple or len(nodes) > 10_000:
            raise StorageValidationError("Memory tree replacement must be a bounded tuple")
        if context.resource_id != "memory-tree:" + context.namespace.domain_id:
            raise StorageConflict("Memory tree replacement must address its domain head")
        version = expected_version + 1
        identities = {node.node_id for node in nodes}
        roots = [node for node in nodes if node.parent_node_id is None]
        if len(identities) != len(nodes) or nodes and len(roots) != 1:
            raise StorageConflict("Memory tree must have unique nodes and exactly one root")
        root_id = roots[0].node_id if roots else ""
        by_id = {node.node_id: node for node in nodes}
        for node in nodes:
            if (node.namespace != context.namespace or node.tree_version != version
                    or node.rebuild_watermark != watermark or node.root_node_id != root_id
                    or node.stale or node.ineligible):
                raise StorageConflict("Memory tree replacement identity is inconsistent")
            if node.parent_node_id is None:
                if node.depth != 0:
                    raise StorageConflict("Memory tree root depth must be zero")
            else:
                parent = by_id.get(node.parent_node_id)
                if parent is None or node.depth != parent.depth + 1:
                    raise StorageConflict("Memory tree parent or depth is inconsistent")
        with self._unit_of_work as tx:
            replay = self._replay(tx, context)
            if replay is not None:
                return replay
            if tx.memory_tree_version(namespace=context.namespace) != expected_version:
                raise StorageConflict("Memory tree CAS version changed")
            if watermark < tx.memory_tree_watermark(namespace=context.namespace):
                raise StorageConflict("Memory tree watermark cannot move backwards")
            for node in nodes:
                for citation_id in node.citation_ids:
                    if tx.retrieval_citation(namespace=context.namespace, citation_id=citation_id) is None:
                        raise StorageConflict("Memory tree node lacks authoritative citation")
                tx.validate_memory_tree_summary(node)
            tx.retire_memory_tree(namespace=context.namespace, updated_at=context.occurred_at)
            for node in nodes:
                tx.save_memory_tree_projection(node)
            fields = (("kind", "memory_tree"), ("resource_id", context.resource_id),
                      ("domain_id", context.namespace.domain_id), ("root_node_id", root_id),
                      ("node_count", len(nodes)), ("tree_version", version),
                      ("rebuild_watermark", watermark), ("authority", "rebuildable_abstraction"))
            tx.save_retrieval_projection(RetrievalPublicProjection(
                context.namespace, "memory_tree_head", context.resource_id,
                version, fields, context.occurred_at))
            return self._finish(tx, context, fields, "retrieval.memory_tree.replaced")

    def save_memory_tree(self, context: RetrievalMutationContext,
                         nodes: tuple[MemoryTreeProjection, ...]) -> tuple[tuple[str, str | int | bool], ...]:
        self._authorize(context, "retrieval.index.write")
        if type(nodes) is not tuple or not nodes or len(nodes) > 10_000:
            raise StorageValidationError("Memory tree batch must be nonempty and bounded")
        with self._unit_of_work as tx:
            replay = self._replay(tx, context)
            if replay is not None:
                return replay
            for node in nodes:
                if node.namespace != context.namespace:
                    raise StorageConflict("Memory tree namespace mismatch")
                for citation_id in node.citation_ids:
                    if tx.retrieval_citation(namespace=context.namespace,
                                             citation_id=citation_id) is None:
                        raise StorageConflict("Memory tree node lacks authoritative citation")
                tx.save_memory_tree_projection(node)
            fields = (("kind", "memory_tree"), ("resource_id", context.resource_id),
                      ("node_count", len(nodes)),
                      ("tree_version", max(node.tree_version for node in nodes)),
                      ("rebuild_watermark", max(node.rebuild_watermark for node in nodes)),
                      ("authority", "rebuildable_abstraction"))
            tx.save_retrieval_projection(RetrievalPublicProjection(
                context.namespace, "memory_tree", context.resource_id,
                max(node.tree_version for node in nodes), fields, context.occurred_at))
            return self._finish(tx, context, fields, "retrieval.memory_tree.rebuilt")

    def compact_generation(self, context: RetrievalMutationContext, *, generation: int,
                           expected_version: int) -> tuple[tuple[str, str | int | bool], ...]:
        self._authorize(context, "retrieval.admin")
        if self._vector_index is None:
            raise StorageConflict("Vector compaction port is unavailable")
        stream_id = f"retrieval:{context.namespace.domain_id}:{context.resource_id}"
        with self._unit_of_work as tx:
            replay = self._replay(tx, context)
            if replay is not None:
                return replay
            current = tx.retrieval_index(namespace=context.namespace,
                                         index_id=context.resource_id,
                                         generation=generation)
            if current is None:
                raise StorageNotFound("retrieval index generation")
            if current.version != expected_version or current.active or current.state not in {
                    RetrievalIndexState.RETIRED, RetrievalIndexState.FAILED}:
                raise StorageConflict("Only an exact retired generation may be compacted")
            if tx.generation_citation_count(
                    namespace=context.namespace, index_id=context.resource_id,
                    generation=generation) != 0:
                raise StorageConflict("Referenced citations must be retained or expired before compaction")
            intent_fields = (("kind", "vector_compaction_intent"),
                             ("resource_id", context.resource_id),
                             ("generation", generation),
                             ("expected_version", expected_version),
                             ("state", "pending"))
            tx.append_retrieval_event(RetrievalStorageEvent(
                context.namespace, stream_id,
                tx.next_retrieval_stream_seq(stream_id=stream_id),
                context.correlation_id, "retrieval.index.compaction_requested", 1,
                intent_fields, context.occurred_at))
            tx.commit()

        try:
            receipt = self._vector_index.drop_generation(
                context.namespace, context.resource_id, generation,
                dimensions=current.dimensions, max_items=100_000)
        except Exception:
            receipt = VectorCompactionReceipt(
                context.namespace, context.resource_id, generation,
                VectorCompactionOutcome.UNKNOWN,
                exact_digest(context.request_hash, "request_hash"))
        if (type(receipt) is not VectorCompactionReceipt
                or receipt.namespace != context.namespace
                or receipt.index_id != context.resource_id
                or receipt.generation != generation):
            raise StorageConflict("Vector compaction receipt identity mismatch")

        if receipt.outcome is VectorCompactionOutcome.UNKNOWN:
            with self._unit_of_work as tx:
                tx.append_retrieval_event(RetrievalStorageEvent(
                    context.namespace, stream_id,
                    tx.next_retrieval_stream_seq(stream_id=stream_id),
                    context.correlation_id, "retrieval.index.compaction_unknown", 1,
                    (("kind", "vector_compaction_receipt"),
                     ("resource_id", context.resource_id),
                     ("generation", generation), ("state", receipt.outcome.value),
                     ("receipt_hash", receipt.receipt_hash)), context.occurred_at))
                tx.commit()
            raise StorageConflict("Vector generation outcome is unknown; SQL rows retained")

        with self._unit_of_work as tx:
            replay = self._replay(tx, context)
            if replay is not None:
                return replay
            verified = tx.retrieval_index(namespace=context.namespace,
                                          index_id=context.resource_id,
                                          generation=generation)
            if (verified is None or verified.version != expected_version
                    or verified.active or verified.state not in {
                        RetrievalIndexState.RETIRED, RetrievalIndexState.FAILED}):
                raise StorageConflict("Generation changed after vector compaction")
            if tx.generation_citation_count(
                    namespace=context.namespace, index_id=context.resource_id,
                    generation=generation) != 0:
                raise StorageConflict("Generation gained a citation during compaction")
            chunks, embeddings = tx.delete_generation_rows(
                namespace=context.namespace, index_id=context.resource_id,
                generation=generation)
            deleted = replace(verified, state=RetrievalIndexState.DELETED,
                              active=False, version=verified.version + 1,
                              updated_at=context.occurred_at)
            tx.save_retrieval_index(deleted, expected_version)
            fields = (("kind", "index"), ("resource_id", context.resource_id),
                      ("generation", generation), ("version", deleted.version),
                      ("state", deleted.state.value), ("deleted_chunks", chunks),
                      ("deleted_embeddings", embeddings),
                      ("vector_outcome", receipt.outcome.value),
                      ("vector_receipt_hash", receipt.receipt_hash))
            tx.save_retrieval_projection(RetrievalPublicProjection(
                context.namespace, "index", f"{context.resource_id}:{generation}",
                deleted.version, fields, context.occurred_at))
            return self._finish(tx, context, fields, "retrieval.index.compacted")

    def rebuild_public_projections(self, *, namespace: RetrievalNamespace,
                                   principal: StoragePrincipal, limit: int,
                                   now: datetime | None = None) -> int:
        principal.require(StorageIdentity(namespace.deployment_id, namespace.owner_scope,
                                          "projection:rebuild", namespace.domain_id),
                          "retrieval.admin")
        exact_int(limit, "limit", minimum=1, maximum=10_000)
        instant = exact_time(now or datetime.now(timezone.utc), "now")
        with self._unit_of_work as tx:
            count = tx.rebuild_retrieval_projections(
                namespace=namespace, updated_at=instant, limit=limit)
            tx.commit()
            return count

    def readiness(self) -> bool:
        try:
            with self._unit_of_work as tx:
                return bool(tx.retrieval_readiness())
        except Exception:
            return False

    def recover(self, *, namespace: RetrievalNamespace, principal: StoragePrincipal,
                limit: int, now: datetime | None = None) -> int:
        # Recovery is deliberately projection-only here.  CMP-07 owns job and
        # generation decisions; CMP-11 never fabricates success or re-embeds.
        return self.rebuild_public_projections(namespace=namespace,
                                               principal=principal, limit=limit,
                                               now=now)
