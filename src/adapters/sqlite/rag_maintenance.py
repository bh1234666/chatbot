"""Retrieval capability and model-bound ready-query adapters."""
from __future__ import annotations

import json
import math
import sqlite3
import time

from src.adapters.sqlite.retrieval_embedding_identity import read_index_identity, MODEL_FIELDS
from src.application.retrieval.ports import QueryEmbeddingReceipt
from src.application.shared.rag_runtime_ports import AuthorizedRAGQuery
from src.application.shared.rag_transaction import RAGContractError, RAGReadyExecutionResult
from src.application.shared.component_registry import PortObservation
from src.domain.retrieval import canonical_hash


class SQLiteRAGReadyQueryExecutionAdapter:
    """Execute vector, hybrid and memory-tree paths from durable fixed rows."""

    def __init__(self, *, embedding=None):
        # No implicit model selection in production: backend.app passes its
        # configured real provider. The default is an explicit offline fixture.
        if embedding is None:
            from src.adapters.sqlite.rag_maintenance_dependencies import LocalEmbeddingBridge
            embedding = LocalEmbeddingBridge()
        self._embedding = embedding

    @staticmethod
    def _index_identity(transaction, authorized, snapshot):
        row = transaction.execute("SELECT * FROM retrieval_indexes WHERE deployment_id=? "
            "AND owner_scope=? AND domain_id=? AND index_id=? AND generation=?",
            (authorized.principal.identity.deployment_id, authorized.principal.identity.owner_scope.value,
             snapshot["domain_id"], snapshot["index_id"], snapshot["index_generation"])).fetchone()
        try:
            if row is None or row["embedding_fingerprint"] != snapshot["embedding_fingerprint"]:
                raise ValueError("retrieval generation identity changed")
            return read_index_identity(transaction, row)
        except Exception as exc:
            raise RAGContractError("DEPENDENCY_UNAVAILABLE", "retrieval model identity is invalid") from exc

    def _query_vector(self, identity, snapshot, request, remaining_ms):
        try:
            request_hash = canonical_hash([request["request_id"], request["query_text"],
                snapshot["embedding_fingerprint"]])
            if remaining_ms <= 0:
                raise ValueError("query embedding deadline expired")
            result = self._embedding.embed_query(request_hash=request_hash, text=request["query_text"],
                **{key: identity[key] for key in MODEL_FIELDS if key != "normalization"},
                deadline_ms=remaining_ms)
            if (type(result) is not QueryEmbeddingReceipt or result.request_hash != request_hash
                    or any(getattr(result, key) != identity[key] for key in MODEL_FIELDS)
                    or not result.receipt_id or type(result.vectors) is not tuple or len(result.vectors) != 1):
                raise ValueError("query embedding receipt escaped model or input binding")
            vector = result.vectors[0]
            self._validate_vector(vector, identity["dimensions"])
            return vector
        except Exception as exc:
            raise RAGContractError("DEPENDENCY_UNAVAILABLE",
                "configured semantic embedding cannot execute this index generation") from exc

    def embedding_plan(self, transaction, *, authorized, snapshots):
        """Read exact eligible model identities; do not infer or mutate this snapshot."""
        from src.adapters.sqlite.rag_security import source_artifact_visible
        plan = {}
        if authorized.mode not in {"vector", "hybrid"}:
            return plan
        for snapshot in snapshots:
            sources = transaction.execute("SELECT DISTINCT s.source_id FROM retrieval_chunks c "
                "JOIN retrieval_embeddings e ON e.deployment_id=c.deployment_id AND e.owner_scope=c.owner_scope "
                "AND e.domain_id=c.domain_id AND e.index_id=c.index_id AND e.generation=c.generation AND e.chunk_id=c.chunk_id "
                "JOIN retrieval_sources s ON s.deployment_id=c.deployment_id AND s.owner_scope=c.owner_scope "
                "AND s.domain_id=c.domain_id AND s.source_id=c.source_id "
                "WHERE c.deployment_id=? AND c.owner_scope=? AND c.domain_id=? AND c.index_id=? "
                "AND c.generation=? AND c.status='active' AND e.status='active' AND s.status='active' "
                "AND s.source_version=c.source_version AND s.visible_watermark>=c.source_version",
                (authorized.principal.identity.deployment_id, authorized.principal.identity.owner_scope.value,
                 snapshot['domain_id'], snapshot['index_id'], snapshot['index_generation'])).fetchall()
            if any(source_artifact_visible(transaction, authorized.principal.identity.deployment_id,
                    authorized.principal.identity.owner_scope.value, row['source_id']) for row in sources):
                identity = self._index_identity(transaction, authorized, snapshot)
                plan.setdefault(snapshot['embedding_fingerprint'], (identity, dict(snapshot)))
        return plan

    def prepare_embeddings(self, plan, request, *, deadline=None):
        """Pure model work, called after closing the read snapshot and before writer admission."""
        deadline = deadline if deadline is not None else time.monotonic() + request['deadline_ms'] / 1000.0
        vectors = {}
        for fingerprint, (identity, snapshot) in plan.items():
            vectors[fingerprint] = {'request_hash': canonical_hash(request),
                'identity': {key: identity[key] for key in MODEL_FIELDS},
                'vector': self._query_vector(identity, snapshot, request,
                    int((deadline-time.monotonic())*1000))}
        if time.monotonic() >= deadline:
            raise RAGContractError('DEPENDENCY_UNAVAILABLE', 'query embedding deadline expired')
        return vectors

    @staticmethod
    def _validate_vector(vector, dimensions):
        if (type(vector) is not tuple or len(vector) != dimensions
                or any(type(x) not in {float, int} or not math.isfinite(x) for x in vector)
                or abs(sum(x*x for x in vector) - 1.0) > 0.001):
            raise RAGContractError("DEPENDENCY_UNAVAILABLE", "embedding vector is not finite unit length")

    @staticmethod
    def _score(left, right) -> float:
        if (type(left) is not tuple or type(right) is not tuple
                or len(left) != len(right) or not left):
            raise RAGContractError("DEPENDENCY_UNAVAILABLE", "durable vector dimensions are invalid")
        value = sum(float(a) * float(b) for a, b in zip(left, right, strict=True))
        if not math.isfinite(value):
            raise RAGContractError("DEPENDENCY_UNAVAILABLE", "durable vector score is invalid")
        return max(0.0, min(1.0, value))

    @staticmethod
    def _lexical(query: str, text: str) -> float:
        terms = frozenset(query.casefold().split())
        if not terms:
            return 0.0
        present = frozenset(text.casefold().split())
        return len(terms & present) / len(terms)

    @staticmethod
    def _tree_selected(tree, selector) -> bool:
        if type(tree) is not dict:
            return False
        root, parent, depth = (selector["root_node_id"], selector["parent_node_id"],
                               selector["max_depth"])
        if root is not None and tree.get("root_node_id") != root:
            return False
        if parent is not None and not (
                tree.get("parent_node_id") == parent
                or selector["include_ancestors"] and tree.get("node_id") == parent
                or selector["include_children"] and tree.get("root_node_id") == parent):
            return False
        return depth == 0 or type(tree.get("depth")) is int and tree["depth"] <= depth

    @staticmethod
    def _hit(row, snapshot, rank: int, request_id: str, mode: str,
             vector_score: float | None, lexical_score: float | None,
             fusion_score: float, metadata: dict) -> dict:
        span = json.loads(row["span_json"])
        citation_id = "citation-" + canonical_hash([
            request_id, row["source_id"], int(row["source_version"]), row["chunk_id"], span])[:40]
        citation = {"citation_id": citation_id, "source_id": row["source_id"],
            "source_version": int(row["source_version"]), "content_hash": row["content_hash"],
            "chunk_id": row["chunk_id"], "chunk_hash": row["text_hash"], "span": span}
        tree = metadata.get("memory_tree")
        if mode == "tree_navigation":
            matched_fields = ["node_summary"]
            reason_codes = ["TREE_PARENT"]
        else:
            matched_fields = ["content"]
            reason_codes = ["VECTOR_SIMILARITY"]
            if mode == "hybrid" and lexical_score:
                reason_codes.append("LEXICAL_FUSION")
        return {"rank": rank,
            "result_kind": "memory_tree_node" if mode == "tree_navigation" else "source_chunk",
            "domain_id": snapshot["domain_id"], "index_id": snapshot["index_id"],
            "index_generation": snapshot["index_generation"],
            "index_version": snapshot["index_version"], "source_id": row["source_id"],
            "source_version": int(row["source_version"]), "source_hash": row["content_hash"],
            "chunk_id": row["chunk_id"], "chunk_hash": row["text_hash"],
            "source_span": span, "vector_score": vector_score,
            "lexical_score": lexical_score, "fusion_score": fusion_score,
            "redacted_preview": row["normalized_text"][:4000], "citation_refs": [citation],
            "raw_fact": metadata.get("raw_fact"), "memory_tree": tree,
            "explanation": {"retrieval_mode": mode,
                "authority_kind": "rebuildable_abstraction" if tree else
                                  "immutable_source_content",
                "matched_fields": matched_fields,
                "exact_match": mode == "tree_navigation", "stale": False,
                "redaction_applied": True, "summary_navigation": mode == "tree_navigation",
                "reason_codes": reason_codes}}

    def execute_ready(self, transaction, *, principal_id: str, owner_scope: str,
                      authorized, request: dict,
                      snapshots: tuple[dict, ...], prepared_vectors=None, deadline=None) -> RAGReadyExecutionResult:
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if (type(transaction) is not sqlite3.Connection or not transaction.in_transaction
                or type(authorized) is not AuthorizedRAGQuery
                or authorized.principal.principal_id != principal_id
                or authorized.principal.identity.owner_scope.value != owner_scope
                or authorized.mode not in {"vector", "hybrid", "tree_navigation"}
                or type(snapshots) is not tuple
                or len(snapshots) != len(authorized.index_snapshots)):
            raise RAGContractError("POLICY_DENIED", "ready query authority is not exact")
        if int(transaction.execute("PRAGMA user_version").fetchone()[0]) < 9:
            raise RAGContractError("DEPENDENCY_UNAVAILABLE", "ready query requires schema version 9 or later")
        from src.adapters.sqlite.rag_security import source_artifact_visible
        candidates = []
        source_visibility = {}
        query_vectors = {}
        deadline = deadline if deadline is not None else time.monotonic() + request["deadline_ms"] / 1000.0
        for snapshot, current in zip(snapshots, authorized.index_snapshots, strict=True):
            if (snapshot["domain_id"] != current.domain_id
                    or snapshot["index_id"] != current.index_id
                    or snapshot["index_generation"] != current.index_generation
                    or snapshot["index_version"] != current.index_version
                    or not current.current_permission or current.tombstoned):
                raise RAGContractError("POLICY_DENIED", "ready query snapshot changed")
            rows = transaction.execute("SELECT c.*,s.content_hash,s.source_kind,e.vector_ref,"
                "e.dimensions,e.embedding_fingerprint FROM retrieval_chunks c "
                "JOIN retrieval_embeddings e ON e.deployment_id=c.deployment_id AND "
                "e.owner_scope=c.owner_scope AND e.domain_id=c.domain_id AND e.index_id=c.index_id "
                "AND e.generation=c.generation AND e.chunk_id=c.chunk_id "
                "JOIN retrieval_sources s ON s.deployment_id=c.deployment_id AND "
                "s.owner_scope=c.owner_scope AND s.domain_id=c.domain_id AND s.source_id=c.source_id "
                "WHERE c.deployment_id=? AND c.owner_scope=? AND c.domain_id=? AND c.index_id=? "
                "AND c.generation=? AND c.status='active' AND e.status='active' AND s.status='active' "
                "AND s.source_version=c.source_version AND s.visible_watermark>=c.source_version "
                "ORDER BY c.source_id,c.ordinal,c.chunk_id",
                (authorized.principal.identity.deployment_id, owner_scope, snapshot["domain_id"],
                 snapshot["index_id"], snapshot["index_generation"])).fetchall()
            visible_rows = []
            for row in rows:
                if row['source_id'] not in source_visibility:
                    source_visibility[row['source_id']] = source_artifact_visible(transaction,
                        authorized.principal.identity.deployment_id, owner_scope, row['source_id'])
                if source_visibility[row['source_id']]: visible_rows.append(row)
            rows = visible_rows
            query_vector = None
            if rows and authorized.mode != "tree_navigation":
                identity = self._index_identity(transaction, authorized, snapshot)
                fingerprint = snapshot["embedding_fingerprint"]
                if fingerprint not in query_vectors:
                    if prepared_vectors is None:
                        query_vectors[fingerprint] = self._query_vector(identity, snapshot,
                            request, int((deadline - time.monotonic()) * 1000))
                    else:
                        prepared = prepared_vectors.get(fingerprint)
                        if (not prepared or prepared.get('identity') != {key: identity[key] for key in MODEL_FIELDS}
                                or prepared.get('request_hash') != canonical_hash(request)):
                            raise RAGContractError('DEPENDENCY_UNAVAILABLE',
                                'prepared query embedding no longer matches its current input/model binding')
                        self._validate_vector(prepared['vector'], identity['dimensions'])
                        query_vectors[fingerprint] = prepared['vector']
                query_vector = query_vectors[fingerprint]
            domain_candidates = []
            for row in rows:
                if row["embedding_fingerprint"] != snapshot["embedding_fingerprint"]:
                    raise RAGContractError("DEPENDENCY_UNAVAILABLE", "embedding fingerprint changed")
                metadata = json.loads(row["metadata_json"])
                filters = request["metadata_filter"]
                if ((filters["source_ids"] and row["source_id"] not in filters["source_ids"])
                        or (filters["source_kinds"] and row["source_kind"] not in filters["source_kinds"])):
                    continue
                raw_fact = metadata.get("raw_fact") or {}
                if any(filters[key] is not None and raw_fact.get(key) != filters[key]
                       for key in ("operation_id", "event_type", "correlation_id", "tool_id")):
                    continue
                if authorized.mode == "tree_navigation":
                    if not self._tree_selected(metadata.get("memory_tree"), request["tree_selector"]):
                        continue
                    vector_score = lexical_score = None
                    score = 1.0
                else:
                    vector = tuple(json.loads(row["vector_ref"]))
                    self._validate_vector(vector, int(row["dimensions"]))
                    vector_score = self._score(query_vector, vector)
                    lexical_score = self._lexical(request["query_text"], row["normalized_text"])
                    score = vector_score if authorized.mode == "vector" else (
                        0.7 * vector_score + 0.3 * lexical_score)
                    if score < float(request["minimum_score"]):
                        continue
                domain_candidates.append((score, row, metadata, vector_score, lexical_score))
            candidates.extend(sorted(domain_candidates, key=lambda item: (-item[0],
                item[1]["source_id"], int(item[1]["ordinal"]), item[1]["chunk_id"]))[
                    :request["per_domain_limit"]])
        ordered = sorted(candidates, key=lambda item: (-item[0], item[1]["domain_id"],
            item[1]["source_id"], int(item[1]["ordinal"]), item[1]["chunk_id"]))
        selected = ordered[:request["top_k"]]
        hits = tuple(self._hit(row, next(item for item in snapshots
                if item["domain_id"] == row["domain_id"]), rank, request["request_id"],
                authorized.mode, vector_score, lexical_score, score, metadata)
            for rank, (score, row, metadata, vector_score, lexical_score)
            in enumerate(selected, 1))
        return RAGReadyExecutionResult(hits, authorized.mode, (),
                                       len(ordered) > request["top_k"])


def build_rag_schema3_capability_probe(store):
    """Return a live callable probe over the same public SQLite boundary."""
    def observe() -> PortObservation:
        try:
            tx = store.connect()
            try:
                schema = int(tx.execute("PRAGMA user_version").fetchone()[0])
                tx.execute("SELECT index_id FROM retrieval_indexes WHERE 0").fetchall()
                tx.execute("SELECT chunk_id FROM retrieval_embeddings WHERE 0").fetchall()
                tx.execute("SELECT identity_json FROM retrieval_index_embedding_identities WHERE 0").fetchall()
            finally:
                tx.close()
        except Exception:
            return PortObservation(False, "RAG_SCHEMA3_CAPABILITY_UNAVAILABLE")
        return PortObservation(schema >= 9,
            "RAG_SCHEMA3_CAPABILITY_READY" if schema >= 9 else "RAG_SCHEMA_VERSION_MISMATCH")
    return observe


__all__ = ["SQLiteRAGReadyQueryExecutionAdapter", "build_rag_schema3_capability_probe"]
