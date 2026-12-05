"""Bounded MemoryTree preparation and commit on original Dream/RAG/Artifact owners."""
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import uuid

from src.application.memory.service import MemoryTreeRebuildService
from src.adapters.sqlite.memory_tree import MemoryFactSnapshot, MemoryTreePlan, SQLiteMemoryTreePort
from src.adapters.sqlite.repository import SQLiteStorageUnitOfWork
from src.adapters.sqlite.rag_maintenance_dependencies import (SQLiteRetrievalMaintenanceTransaction,
    SQLiteObservationBridge, build_transaction_bound_rag_maintenance_uow)
from src.application.retrieval.commands import MutationContext, SourceMaintenanceCommand
from src.domain.memory import AuthoritativeMemoryFact, SourceCitationRef
from src.domain.retrieval import OwnerScope, MemoryTreeIdentity, ValidationError, canonical_hash
from src.domain.storage import RetrievalNamespace, OwnerScope as StorageScope
from .domain import Principal


class DreamMemoryTreeBridge:
    MAX_SOURCES = 256

    def __init__(self, standard):
        self.standard, self.store = standard, standard.store
        self.memory = standard.memory_retrieval
        self.retrieval = self.memory.retrieval
        self.original = standard._dream_retrieval_bridge()

    def _actor(self, connection, work, domain):
        typed = self.original._principal(connection, work, domain, "memory_tree_rebuild")
        typed.require(deployment_id=self.store.deployment_id, owner_scope=OwnerScope(work["target_scope"]),
                      permission="retrieval.write", domains=(domain,))
        if typed.owner_scope.value != work["target_scope"]:
            raise ValidationError("memory tree requires the original target-scoped actor")
        row = connection.execute("SELECT principal_type FROM principals WHERE principal_id=?", (typed.principal_id,)).fetchone()
        actor = Principal("", typed.principal_id, row["principal_type"], typed.owner_scope.value,
            tuple(sorted(typed.permissions)), "", "9999-12-31T23:59:59Z")
        return typed, actor

    def _fence(self, connection, work):
        row = connection.execute("SELECT w.*,l.status lease_status,l.fencing_token lease_token "
            "FROM maintenance_work w JOIN resource_leases l ON l.lease_id=w.lease_id WHERE maintenance_id=?",
            (work["maintenance_id"],)).fetchone()
        if (row is None or row["status"] != "RUNNING" or row["lease_status"] != "ACTIVE"
                or any(row[key] != work[key] for key in ("activation_epoch", "lease_id", "fencing_token"))
                or row["lease_token"] != work["fencing_token"]):
            raise ValidationError("memory tree original Dream activation is no longer current")
        return row

    def _sources(self, connection, work):
        rows = connection.execute("SELECT s.* FROM retrieval_sources s WHERE s.deployment_id=? AND s.owner_scope=? "
            "AND s.source_kind IN ('memory_record','tool_log') AND s.status NOT IN ('tombstoned','deleted') "
            "ORDER BY s.domain_id,s.source_id", (self.store.deployment_id, work["target_scope"])).fetchall()
        result = []
        for row in rows:
            if (json.loads(row["classification_json"]).get("_source_identity") or {}).get("memory_tree"):
                continue
            if row["source_kind"] == "memory_record":
                memory = connection.execute("SELECT m.status FROM memory_retrieval_bindings b JOIN memories m "
                    "ON m.memory_id=b.memory_id AND m.owner_scope=b.owner_scope WHERE b.source_id=? "
                    "AND b.owner_scope=? AND b.status='ACTIVE'", (row["source_id"], row["owner_scope"])).fetchone()
                if memory is None or memory["status"] != "COMMITTED":
                    raise ValidationError("memory tree source has no original committed Memory binding")
            if row["status"] != "active":
                raise ValidationError("memory tree requires each admitted source index to be active")
            fact = self.original._input(connection, row)
            fact["source_ref"] = row["source_ref"]
            result.append(fact)
        if len(result) > self.MAX_SOURCES:
            raise ValidationError("memory tree full snapshot exceeds source bound")
        return result

    def _snapshot(self, work):
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._fence(connection, work)
            progress = json.loads(row["progress_json"] or "{}")
            if progress.get("tree_receipts") is not None:
                return None
            sources = self._sources(connection, work)
            domains = {item["domain_id"] for item in sources}
            heads = connection.execute("SELECT resource_id FROM retrieval_projections WHERE deployment_id=? "
                "AND owner_scope=? AND projection_kind='memory_tree_head'",
                (self.store.deployment_id, work["target_scope"])).fetchall()
            domains.update(row["resource_id"].removeprefix("memory-tree:") for row in heads)
            if not domains:
                domains.add("memory")
            versions, head_watermark = {}, 0
            for domain in sorted(domains):
                self._actor(connection, work, domain)
                namespace = RetrievalNamespace(self.store.deployment_id, StorageScope(work["target_scope"]), domain)
                with SQLiteStorageUnitOfWork(self.store.db_path, connection=connection) as tx:
                    versions[domain] = tx.memory_tree_version(namespace=namespace)
                    head_watermark = max(head_watermark, tx.memory_tree_watermark(namespace=namespace))
            snapshot = {"sources": sources, "versions": versions,
                        "watermark": max(head_watermark, max((item["visible_watermark"] for item in sources), default=0))}
            prior = progress.get("tree_input_snapshot")
            if prior is not None and prior != snapshot:
                raise ValidationError("memory tree source snapshot or expected head changed during recovery")
            progress["tree_input_snapshot"] = snapshot
            connection.execute("UPDATE maintenance_work SET progress_json=? WHERE maintenance_id=?",
                (json.dumps(progress, ensure_ascii=False), work["maintenance_id"]))
            connection.commit()
            return snapshot

    def _facts(self, work, snapshot, domain):
        facts, refs = [], {}
        for source in snapshot["sources"]:
            if source["domain_id"] != domain:
                continue
            with self.store.connect() as connection:
                self._fence(connection, work)
                _, actor = self._actor(connection, work, domain)
                chunks = connection.execute("SELECT c.* FROM retrieval_chunks c JOIN retrieval_indexes i "
                    "ON i.deployment_id=c.deployment_id AND i.owner_scope=c.owner_scope AND i.domain_id=c.domain_id "
                    "AND i.index_id=c.index_id AND i.generation=c.generation WHERE c.deployment_id=? "
                    "AND c.owner_scope=? AND c.domain_id=? AND c.source_id=? AND c.source_version=? "
                    "AND c.status='active' AND i.active=1 ORDER BY c.ordinal",
                    (self.store.deployment_id, work["target_scope"], domain, source["source_id"], source["source_version"])).fetchall()
            if not chunks or len(chunks) > 50:
                raise ValidationError("memory tree source exceeds complete citation-query chunk bound")
            key = "tree-facts-" + uuid.uuid4().hex
            body = {"request_id": key, "query_text": "memory navigation", "query_intent": "semantic",
                "domains": [domain], "top_k": 50, "per_domain_limit": 100,
                "metadata_filter": {"operation_id": None, "event_type": None, "correlation_id": None,
                    "tool_id": None, "source_ids": [source["source_id"]], "source_kinds": [source["source_kind"]]},
                "tree_selector": {"root_node_id": None, "parent_node_id": None, "max_depth": 0,
                    "include_ancestors": False, "include_children": False},
                "generation_policy": "active_ready", "exact_generations": [], "retrieval_mode": "vector",
                "allow_degraded_full_text": False, "minimum_score": 0.0,
                "context_budget_tokens": 50000, "deadline_ms": 5000}
            response = self.memory.query_adapter.handle(principal_id=actor.principal_id, owner_scope=actor.owner_scope,
                headers={"X-Contract-Version": "1.0", "X-CSRF-Token": "dream-memory-tree", "Idempotency-Key": key}, body=body)
            hits = {hit["chunk_id"]: hit for hit in response["data"]["hits"]}
            if set(hits) != {chunk["chunk_id"] for chunk in chunks}:
                raise ValidationError("memory tree citation query did not cover the whole admitted source")
            for chunk in chunks:
                hit = hits[chunk["chunk_id"]]
                if (hit["source_version"] != source["source_version"] or hit["source_hash"] != source["content_hash"]
                        or hit["chunk_hash"] != chunk["text_hash"]):
                    raise ValidationError("memory tree citation snapshot changed")
                fact = AuthoritativeMemoryFact(chunk["chunk_id"], self.store.deployment_id,
                    OwnerScope(work["target_scope"]), domain, source["source_id"], source["source_version"],
                    source["visible_watermark"], chunk["text_hash"], None, chunk["normalized_text"])
                facts.append(fact)
                refs[fact.fact_id] = tuple(SourceCitationRef(item["citation_id"], fact.source_id,
                    fact.source_version, chunk["chunk_id"], chunk["text_hash"]) for item in hit["citation_refs"])
        return MemoryFactSnapshot(facts, refs)

    def prepare(self, work):
        snapshot = self._snapshot(work)
        if snapshot is None:
            return {"resume": True}
        domains = []
        for domain, version in snapshot["versions"].items():
            with self.store.connect() as connection:
                typed, actor = self._actor(connection, work, domain)
            authority, plan = self._facts(work, snapshot, domain), MemoryTreePlan(version)
            nodes = MemoryTreeRebuildService(authority, plan).rebuild(principal=typed,
                deployment_id=self.store.deployment_id, owner_scope=OwnerScope(work["target_scope"]),
                domain_id=domain, watermark=snapshot["watermark"], expected_tree_version=version)
            summaries = {}
            for node in nodes:
                content = node.summary.encode()
                digest = hashlib.sha256(content).hexdigest()
                transform = "memory-tree:" + node.identity.node_id
                parents = [source["source_ref"] for source in snapshot["sources"]
                           if source["source_kind"] != "tool_log" and source["source_id"] in {c.source_id for c in node.citations}]
                parent = "artifact:" + parents[0] if parents else None
                with self.store.connect() as connection:
                    self._fence(connection, work)
                    self._actor(connection, work, domain)
                    prior = connection.execute("SELECT a.artifact_id FROM artifacts a JOIN artifact_metadata m "
                        "ON m.artifact_id=a.artifact_id WHERE a.owner_scope=? AND a.status='COMMITTED' AND a.blob_hash=? "
                        "AND m.producer='memory-tree' AND m.transform=? AND m.parent_ref IS ? ORDER BY a.artifact_id LIMIT 1",
                        (work["target_scope"], digest, transform, parent)).fetchone()
                artifact = {"artifact_ref": "artifact:" + prior["artifact_id"]} if prior else self.memory.control.put_artifact(
                    actor, content, node.identity.node_id + ".txt", "text/plain", parent_ref=parent,
                    producer="memory-tree", transform=transform)
                summaries[node.identity.node_id] = {"artifact_ref": artifact["artifact_ref"], "content_hash": digest,
                    "byte_count": len(content), "identity": asdict(node.identity)}
            domains.append({"domain_id": domain, "authority": authority, "summaries": summaries})
        return {"snapshot": snapshot, "domains": domains}

    def consume(self, connection, work, prepared):
        self._fence(connection, work)
        progress = json.loads(work["progress_json"] or "{}")
        receipts = progress.get("tree_receipts")
        snapshot = progress.get("tree_input_snapshot")
        if snapshot is None or self._sources(connection, work) != snapshot["sources"]:
            raise ValidationError("memory tree authoritative source snapshot changed before commit")
        if receipts is None:
            if prepared.get("snapshot") != snapshot:
                raise ValidationError("memory tree preparation is not bound to original snapshot")
            receipts = []
            for item in prepared["domains"]:
                domain = item["domain_id"]
                typed, actor = self._actor(connection, work, domain)
                port = SQLiteMemoryTreePort(database_path=self.store.db_path, connection=connection,
                    principal=typed, deployment_id=self.store.deployment_id, owner_scope=OwnerScope(work["target_scope"]),
                    domain_id=domain, request_id="tree-" + canonical_hash([work["maintenance_id"], domain]),
                    summaries=item["summaries"])
                nodes = MemoryTreeRebuildService(item["authority"], port).rebuild(principal=typed,
                    deployment_id=self.store.deployment_id, owner_scope=OwnerScope(work["target_scope"]),
                    domain_id=domain, watermark=snapshot["watermark"], expected_tree_version=snapshot["versions"][domain])
                sources = []
                for node in nodes:
                    summary = item["summaries"][node.identity.node_id]
                    registered = self.retrieval.register_source(actor, {
                        "request_id": "tree-source-" + node.identity.node_id, "source_kind": "memory_record",
                        "source_ref": summary["artifact_ref"].removeprefix("artifact:"), "source_version": 1,
                        "domain_id": domain, "content_hash": summary["content_hash"], "byte_count": summary["byte_count"],
                        "mime": "text/plain", "estimated_tokens": max(1, summary["byte_count"] // 4), "pages": 0,
                        "estimated_chunks": 1, "expected_version": 0}, transaction=connection, memory_tree_identity=node.identity)
                    sources.append(registered["resource_id"])
                    tx = SQLiteRetrievalMaintenanceTransaction(connection, self.store.deployment_id, commit_transaction=False)
                    source = tx.source(registered["resource_id"])
                    request = "tree-index-" + node.identity.node_id
                    service = self.retrieval.maintenance_service.with_unit_of_work(
                        build_transaction_bound_rag_maintenance_uow(self.store, connection, defer_commit=True),
                        audit=SQLiteObservationBridge(self.store, transaction=connection))
                    service.admit_source_maintenance(SourceMaintenanceCommand(
                        MutationContext(typed, request, request, source.source_id, source.guard),
                        source.source_id, source.kind, source.source_version, source.visible_watermark,
                        source.content_hash, "incremental"))
                receipts.append({**port.receipt, "source_ids": sources,
                    "summary_artifact_refs": [value["artifact_ref"] for value in item["summaries"].values()]})
        pending = 0
        for receipt in receipts:
            domain = receipt["domain_id"]
            self._actor(connection, work, domain)
            namespace = RetrievalNamespace(self.store.deployment_id, StorageScope(work["target_scope"]), domain)
            with SQLiteStorageUnitOfWork(self.store.db_path, connection=connection) as tx:
                if tx.memory_tree_version(namespace=namespace) != receipt["tree_version"]:
                    raise ValidationError("memory tree committed head was superseded")
                for node in tx.memory_tree(namespace=namespace, root_node_id=receipt["root_node_id"], limit=10000) if receipt["root_node_id"] else ():
                    if node.stale or node.ineligible:
                        raise ValidationError("memory tree committed node authority changed")
            for source_id in receipt["source_ids"]:
                source = connection.execute("SELECT status FROM retrieval_sources WHERE source_id=? AND owner_scope=?",
                    (source_id, work["target_scope"])).fetchone()
                jobs = connection.execute("SELECT status FROM retrieval_jobs WHERE source_id=? AND owner_scope=?",
                    (source_id, work["target_scope"])).fetchall()
                if source is None or not jobs or any(row["status"] in {"failed", "canceled"} for row in jobs):
                    raise ValidationError("memory tree summary indexing failed")
                pending += int(source["status"] != "active" or any(row["status"] != "succeeded" for row in jobs))
        return {"tree_receipts": receipts, "retrieval_pending_items": pending,
                "retrieval_completed_items": sum(len(r["source_ids"]) for r in receipts) - pending,
                "retrieval_admitted_items": sum(len(r["source_ids"]) for r in receipts)}
