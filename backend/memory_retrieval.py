"""Production Memory-to-RAG maintenance and semantic lookup bridge."""
from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from typing import Any

from .domain import DomainFault, Principal


class MemoryRetrievalBridge:
    # Hash fixtures still require literal evidence. Learned vectors may recall
    # paraphrases, but only from their actual committed generation identity and
    # with a positive similarity floor. This cosine floor is a selection policy,
    # not a calibrated relevance probability; model-specific calibration may
    # supply a different value through the existing bridge's constructor.
    MINIMUM_VECTOR_SCORE = 0.0
    MINIMUM_RELEVANCE_SCORE = 1
    MINIMUM_SEMANTIC_SCORE = 0.5

    @staticmethod
    def _relevance_units(query: str) -> frozenset[str]:
        units: set[str] = set()
        for part in re.findall(r"[a-z0-9_]{2,}|[\u3400-\u9fff]+", query.casefold()):
            if re.fullmatch(r"[\u3400-\u9fff]+", part) and len(part) > 2:
                units.update(part[index:index + 2] for index in range(len(part) - 1))
            else:
                units.add(part)
        return frozenset(units)

    @classmethod
    def _relevant(cls, query: str, hit: dict[str, Any]) -> bool:
        preview = str(hit.get("redacted_preview") or "").casefold()
        return sum(unit in preview for unit in cls._relevance_units(query)) >= cls.MINIMUM_RELEVANCE_SCORE

    def __init__(self, store, control, retrieval, query_adapter, *, minimum_semantic_score=MINIMUM_SEMANTIC_SCORE) -> None:
        if (type(minimum_semantic_score) not in {int, float}
                or not math.isfinite(minimum_semantic_score) or not 0 < minimum_semantic_score <= 1):
            raise ValueError('Memory semantic similarity floor must be finite and in (0,1]')
        self.minimum_semantic_score = float(minimum_semantic_score)
        self.store, self.control = store, control
        self.retrieval, self.query_adapter = retrieval, query_adapter
        with store.connect() as tx:
            tx.execute("""CREATE TABLE IF NOT EXISTS memory_retrieval_bindings(
              owner_scope TEXT NOT NULL,memory_id TEXT NOT NULL,source_id TEXT NOT NULL,
              artifact_id TEXT NOT NULL,status TEXT NOT NULL,updated_at TEXT NOT NULL,
              PRIMARY KEY(owner_scope,memory_id))""")

        from .memory_maintenance import MemoryMaintenance
        self.maintenance = MemoryMaintenance(self)

    def ensure_source(self, principal: Principal, memory: dict[str, Any], *, foreground: bool) -> bool:
        """Register source and binding together; the existing retrieval worker owns its index job."""
        identity, scope = memory["id"], principal.owner_scope
        payload = json.dumps(memory["data"]["payload"], ensure_ascii=False,
                             sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        # Adopt the original immutable Artifact if a process stopped after its commit.
        # Producer, transform, owner, generated memory name and bytes must all match.
        with self.store.connect() as tx:
            binding = tx.execute("SELECT artifact_id FROM memory_retrieval_bindings WHERE owner_scope=? AND memory_id=?",
                                 (scope, identity)).fetchone()
            prior = tx.execute("""SELECT a.artifact_id FROM artifacts a JOIN artifact_metadata m USING(artifact_id)
                LEFT JOIN retrieval_sources s ON s.source_ref=a.artifact_id AND s.deployment_id=?
                    AND s.owner_scope=a.owner_scope AND s.domain_id='memory' AND s.source_kind='memory_record'
                WHERE a.owner_scope=? AND a.display_name=? AND a.blob_hash=? AND a.status='COMMITTED'
                AND m.producer='memory-rag-maintenance' AND m.transform='memory.commit'
                ORDER BY (s.source_id IS NOT NULL) DESC,a.rowid LIMIT 1""",
                (self.store.deployment_id, scope, identity+".json", digest)).fetchone()
        if binding and (not prior or prior[0] != binding[0]):
            raise ValueError("Original memory Artifact is missing or changed")
        artifact_id = prior[0] if prior else self.control.put_artifact(
            principal, payload, identity+".json", "application/json",
            transform="memory.commit", producer="memory-rag-maintenance")["artifact_ref"].split(":",1)[1]
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            # A forget or committed correction can race preparation; never rebind it.
            pending = tx.execute("SELECT operation FROM memory_index_work WHERE owner_scope=? AND memory_id=?",
                                 (scope, identity)).fetchone()
            if pending is None or pending[0] != 'index':
                return False
            source = tx.execute("SELECT * FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? "
                                "AND domain_id='memory' AND source_kind='memory_record' AND source_ref=?",
                                (self.store.deployment_id,scope,artifact_id)).fetchone()
            if source is None:
                source_id = self.retrieval.register_source(principal, {
                    "request_id": "memory-commit-" + identity, "source_kind": "memory_record",
                    "source_ref": artifact_id, "source_version": 1, "domain_id": "memory",
                    "content_hash": digest, "byte_count": len(payload), "mime": "application/json",
                    "estimated_tokens": max(1,len(payload)//4), "pages":0, "estimated_chunks":1,
                    "expected_version":0}, transaction=tx)["resource_id"]
            elif source["content_hash"] == digest and source["source_version"] == 1:
                source_id = source["source_id"]
            else:
                raise ValueError("Original memory source identity changed")
            ready = source is not None and source["status"] == "active"
            tx.execute("INSERT OR REPLACE INTO memory_retrieval_bindings VALUES(?,?,?,?,?,datetime('now'))",
                       (scope, identity, source_id, artifact_id, "ACTIVE" if ready else "INDEXING"))
            job = tx.execute("SELECT job_id FROM retrieval_jobs WHERE deployment_id=? AND owner_scope=? "
                "AND source_id=? AND operation='incremental' AND status='queued' LIMIT 1",
                (self.store.deployment_id,scope,source_id)).fetchone()
            tx.commit()
        if not ready and foreground and job:
            self.retrieval.run_local_job(principal, job[0])
            with self.store.connect() as tx:
                ready = tx.execute("UPDATE memory_retrieval_bindings SET status='ACTIVE' WHERE owner_scope=? "
                    "AND memory_id=? AND source_id=? AND status='INDEXING' AND EXISTS(SELECT 1 FROM retrieval_sources "
                    "WHERE deployment_id=? AND owner_scope=? AND source_id=? AND status='active')",
                    (scope,identity,source_id,self.store.deployment_id,scope,source_id)).rowcount == 1
        return ready

    def removed(self, principal: Principal, memory_id: str):
        with self.store.connect() as tx:
            row = tx.execute("SELECT b.source_id,s.status FROM memory_retrieval_bindings b JOIN retrieval_sources s "
                "ON s.source_id=b.source_id AND s.owner_scope=b.owner_scope AND s.deployment_id=? "
                "WHERE b.owner_scope=? AND b.memory_id=? AND b.status!='REMOVED'",
                (self.store.deployment_id,principal.owner_scope,memory_id)).fetchone()
            if row is None:
                # Pre-upgrade crash: an original source may already exist without a binding.
                # Recover only the source whose committed Artifact matches the original Memory.
                memory = tx.execute("SELECT payload_json FROM memories WHERE owner_scope=? AND memory_id=?",
                                    (principal.owner_scope,memory_id)).fetchone()
                if memory is None:
                    return
                payload = json.dumps(json.loads(memory[0]),ensure_ascii=False,sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")
                sources = tx.execute("""SELECT s.source_id,s.status,a.artifact_id FROM artifacts a
                    JOIN artifact_metadata m USING(artifact_id) JOIN retrieval_sources s ON s.source_ref=a.artifact_id
                    AND s.owner_scope=a.owner_scope WHERE a.owner_scope=? AND a.display_name=? AND a.blob_hash=?
                    AND m.producer='memory-rag-maintenance' AND m.transform='memory.commit'
                    AND s.deployment_id=? AND s.domain_id='memory' AND s.source_kind='memory_record'
                    AND s.content_hash=a.blob_hash AND s.status!='deleted'""",
                    (principal.owner_scope,memory_id+".json",hashlib.sha256(payload).hexdigest(),
                     self.store.deployment_id)).fetchall()
                if not sources:
                    return
                if len(sources) != 1:
                    raise ValueError("Original memory has ambiguous source authority")
                row = sources[0]
                tx.execute("INSERT OR REPLACE INTO memory_retrieval_bindings VALUES(?,?,?,?,?,datetime('now'))",
                    (principal.owner_scope,memory_id,row['source_id'],row['artifact_id'],'REMOVING'))
        if row["status"] != 'deleted':
            self.retrieval.remove_source(principal,row['source_id'])
        with self.store.connect() as tx:
            tx.execute("UPDATE memory_retrieval_bindings SET status='REMOVED',updated_at=datetime('now') "
                       "WHERE owner_scope=? AND memory_id=? AND source_id=?",
                       (principal.owner_scope,memory_id,row['source_id']))

    def search(self, principal: Principal, query: str, limit: int) -> tuple[str, ...]:
        # A new lookup observes newly committed/forgotten memories. Reusing a
        # query-text-derived idempotency key would replay an old hit set forever.
        identity = 'memory-search-' + uuid.uuid4().hex
        body = {
            "request_id": identity,
            "query_text": query, "query_intent": "semantic", "domains": ["memory"],
            "top_k": max(1, min(int(limit), 50)), "per_domain_limit": 100,
            "metadata_filter": {"operation_id": None, "event_type": None,
                "correlation_id": None, "tool_id": None, "source_ids": [],
                "source_kinds": ["memory_record"]},
            "tree_selector": {"root_node_id": None, "parent_node_id": None,
                "max_depth": 0, "include_ancestors": False,
                "include_children": False},
            "generation_policy": "active_ready", "exact_generations": [],
            "retrieval_mode": "vector", "allow_degraded_full_text": False,
            "minimum_score": self.MINIMUM_VECTOR_SCORE,
            "context_budget_tokens": 5000,
            "deadline_ms": 5000,
        }
        try:
            response = self.query_adapter.handle(
                principal_id=principal.principal_id, owner_scope=principal.owner_scope,
                headers={"X-Contract-Version": "1.0",
                         "X-CSRF-Token": principal.csrf_token or "local-memory-rag",
                         "Idempotency-Key": identity},
                body=body)
            with self.store.connect() as tx:
                tx.execute('BEGIN')
                # Preserve the original API-256 current authority checks even
                # when a source or principal changes after the query commits.
                from src.adapters.sqlite.rag_runtime_ports import SQLiteRAGSecurityTransactionAdapter
                SQLiteRAGSecurityTransactionAdapter(self.store).authorize_query_replay_readonly(
                    tx, principal_id=principal.principal_id, owner_scope=principal.owner_scope,
                    request=body, response=response)
                admitted = tx.execute('SELECT response_json FROM retrieval_idempotency '
                    'WHERE deployment_id=? AND owner_scope=? AND principal_id=? AND idempotency_key=?',
                    (self.store.deployment_id, principal.owner_scope, principal.principal_id, identity)).fetchone()
                if admitted is None or json.loads(admitted[0]) != response:
                    raise ValueError('Memory hit set is not the committed API-256 response')
                semantic_generations = self._semantic_generations(tx, principal, response['data'])
                source_ids = [hit['source_id'] for hit in response['data']['hits']
                    if self._relevant(query, hit) or self._semantic_relevant(hit, semantic_generations)]
                if not source_ids:
                    return ()
                placeholders = ','.join('?' for _ in source_ids)
                rows = tx.execute('SELECT b.source_id,b.memory_id FROM memory_retrieval_bindings b '
                    'JOIN memories m ON m.owner_scope=b.owner_scope AND m.memory_id=b.memory_id '
                    'WHERE b.owner_scope=? AND b.status=\'ACTIVE\' AND m.status=\'COMMITTED\' '
                    f'AND b.source_id IN ({placeholders})', (principal.owner_scope, *source_ids)).fetchall()
                by_source = {row['source_id']:row['memory_id'] for row in rows}
                return tuple(dict.fromkeys(by_source[source_id] for source_id in source_ids if source_id in by_source))
        except Exception as exc:
            raise DomainFault(403, "MEMORY_RETRIEVAL_DENIED", "authorization",
                              "Memory vector retrieval authority was denied") from exc

    def _semantic_generations(self, tx, principal, data):
        from src.adapters.sqlite.retrieval_embedding_identity import read_index_identity, FIXTURE_FINGERPRINT
        selected = set()
        if data.get('mode') != 'vector' or data.get('state') != 'succeeded':
            return selected
        for snapshot in data['index_snapshots']:
            row = tx.execute('SELECT * FROM retrieval_indexes WHERE deployment_id=? AND owner_scope=? '
                'AND domain_id=? AND index_id=? AND generation=? AND active=1 AND status=\'ready\'',
                (self.store.deployment_id, principal.owner_scope, snapshot['domain_id'],
                 snapshot['index_id'], snapshot['index_generation'])).fetchone()
            if row is None or row['embedding_fingerprint'] != snapshot['embedding_fingerprint']:
                continue
            model = read_index_identity(tx, row)
            if (row['embedding_fingerprint'] != FIXTURE_FINGERPRINT
                    and model['provider_id'] == 'local-transformers' and model['normalization'] == 'l2'):
                selected.add((snapshot['domain_id'],snapshot['index_id'],snapshot['index_generation']))
        return selected

    def _semantic_relevant(self, hit, generations):
        score = hit.get('vector_score')
        # vector_score is the ready adapter's clamped dot product of L2 vectors;
        # neither rank, FTS scores nor hybrid fusion scores are cosine evidence.
        return ((hit['domain_id'],hit['index_id'],hit['index_generation']) in generations
            and type(score) in {int,float} and math.isfinite(score)
            and self.minimum_semantic_score <= score <= 1.0)


__all__ = ["MemoryRetrievalBridge"]
