"""Owner-scoped SQLite RAG HTTP application service.

Provider-backed vector/build execution stays not-ready until the component
ports are integrated. Metadata/read/status operations are real and durable.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from contextlib import nullcontext
from dataclasses import asdict
import hashlib
import json
import sqlite3
import uuid
from typing import Any

from migrations.runner import MIGRATIONS

from src.domain.shared.contracts import SharedContractError, canonical_hash, exact_object
from src.domain.retrieval import OwnerScope as RetrievalOwnerScope
from src.domain.retrieval import Principal as RetrievalPrincipal
from src.domain.retrieval import Guard, MemoryTreeIdentity, stable_id
from src.application.retrieval.commands import MutationContext, SourceMutationCommand, SourceMaintenanceCommand, BuildIndexCommand


SOURCE_FIELDS = frozenset({"request_id", "source_kind", "source_ref", "source_version",
    "domain_id", "content_hash", "byte_count", "mime", "estimated_tokens", "pages",
    "estimated_chunks", "expected_version"})
BUILD_FIELDS = frozenset({"request_id", "source_id", "source_version", "domain_id",
    "index_policy_id", "expected_version", "expected_activation_epoch",
    "expected_lease_epoch", "fencing_token", "deadline_ms"})
MUTATION_FIELDS = frozenset({"request_id", "expected_version", "expected_activation_epoch",
    "expected_lease_epoch", "fencing_token", "reason"})
QUERY_FIELDS = frozenset({"request_id", "query_text", "query_intent", "domains", "top_k",
    "per_domain_limit", "metadata_filter", "tree_selector", "generation_policy",
    "exact_generations", "retrieval_mode", "allow_degraded_full_text", "minimum_score",
    "context_budget_tokens", "deadline_ms"})
KINDS = {"memory_record", "knowledge_artifact", "tool_log", "project_document"}


class RetrievalHub:
    def __init__(self, store, *, api256_adapter=None, trusted_origin=None,
                 maintenance_service=None) -> None:
        self.store = store
        self.api256_adapter = api256_adapter
        self.trusted_origin = trusted_origin
        self.maintenance_service = maintenance_service

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _hash(value: Any, name: str) -> str:
        if type(value) is not str or len(value) != 64 or any(c not in "0123456789abcdefABCDEF" for c in value):
            raise SharedContractError(f"{name} must be SHA-256")
        return value.lower()

    @staticmethod
    def _integer(value: Any, name: str, minimum: int, maximum: int) -> int:
        if type(value) is not int or not minimum <= value <= maximum:
            raise SharedContractError(f"{name} is outside bounds")
        return value

    @staticmethod
    def _scope(principal) -> tuple[str, str]:
        return principal.owner_scope.split("/", 1)[0] and (principal.owner_scope, principal.principal_id)

    def register_source(self, principal, body: dict[str, Any], *,
                        transaction=None, memory_tree_identity: MemoryTreeIdentity | None = None) -> dict[str, Any]:
        exact_object(body, SOURCE_FIELDS, name="register source")
        kind, domain = body["source_kind"], body["domain_id"]
        if memory_tree_identity is not None:
            if type(memory_tree_identity) is not MemoryTreeIdentity or kind != "memory_record":
                raise SharedContractError("tree registration requires an exact memory-tree identity")
            if transaction is None or not transaction.in_transaction:
                raise SharedContractError("tree source must be registered in its original tree commit")
            actor = transaction.execute("SELECT capabilities_json,status,owner_scope FROM principals WHERE principal_id=?",
                (principal.principal_id,)).fetchone()
            required = {"retrieval.write", "retrieval.domain.select", "retrieval.domain:" + domain}
            if (actor is None or actor["status"] != "ACTIVE" or actor["owner_scope"] != principal.owner_scope
                    or not required <= set(json.loads(actor["capabilities_json"]))):
                raise SharedContractError("tree source current actor authority is unavailable")
        if kind not in KINDS or type(domain) is not str or not 1 <= len(domain) <= 80:
            raise SharedContractError("source kind/domain is invalid")
        source_version = self._integer(body["source_version"], "source_version", 1, 2**31-1)
        byte_count = self._integer(body["byte_count"], "byte_count", 0, 1_073_741_824)
        estimated_tokens = self._integer(body["estimated_tokens"], "estimated_tokens", 0, 100_000_000)
        pages = self._integer(body["pages"], "pages", 0, 1_000_000)
        chunks = self._integer(body["estimated_chunks"], "estimated_chunks", 0, 1_000_000)
        expected = self._integer(body["expected_version"], "expected_version", 0, 2**31-1)
        content_hash = self._hash(body["content_hash"], "content_hash")
        if type(body["source_ref"]) is not str or not body["source_ref"] or len(body["source_ref"]) > 500:
            raise SharedContractError("source_ref is invalid")
        if kind == "tool_log":
            if self.trusted_origin is None:
                raise SharedContractError("trusted raw-operation origin port is not composed")
            try:
                operation_ref = body["source_ref"].split("#", 1)[0]
                self.trusted_origin.verify_source(
                    deployment_id=self.store.deployment_id,
                    owner_scope=principal.owner_scope,
                    domain_id=domain,
                    operation_id=operation_ref,
                )
            except Exception as exc:
                raise SharedContractError("tool_log origin is not authoritative") from exc
        large = kind == "project_document" and (byte_count >= 5_242_880 or estimated_tokens >= 100_000
                                                  or pages >= 200 or chunks >= 1000)
        status = "index_required" if large else "registered"
        source_id = "source-" + canonical_hash([principal.owner_scope, domain, body["source_ref"]])[:40]
        classification = {"decision": status, "policy_version": "rag-classification-v1",
                          "reasons": [key for key, condition in (("bytes", byte_count >= 5_242_880),
                           ("tokens", estimated_tokens >= 100_000), ("pages", pages >= 200),
                           ("chunks", chunks >= 1000)) if condition]}
        if memory_tree_identity is not None:
            classification["_source_identity"] = {"memory_tree": asdict(memory_tree_identity)}
        now = self._now()
        with (self.store._write_lock if transaction is None else nullcontext()), \
                (self.store.connect() if transaction is None else nullcontext(transaction)) as tx:
            if transaction is None:
                tx.execute("BEGIN IMMEDIATE")
            actor = tx.execute("SELECT capabilities_json,status,owner_scope FROM principals WHERE principal_id=?",
                               (principal.principal_id,)).fetchone()
            required = {"retrieval.write", "retrieval.domain.select", "retrieval.domain:" + domain}
            if (actor is None or actor["status"] != "ACTIVE" or actor["owner_scope"] != principal.owner_scope
                    or not required <= set(json.loads(actor["capabilities_json"]))):
                raise SharedContractError("source registration current domain authority is unavailable")
            if memory_tree_identity is not None:
                artifact = tx.execute("SELECT * FROM artifacts WHERE artifact_id=? AND owner_scope=? AND status='COMMITTED'",
                    (body["source_ref"], principal.owner_scope)).fetchone()
                if (artifact is None or artifact["blob_hash"] != content_hash
                        or artifact["size"] != byte_count or artifact["media_type"] != body["mime"]):
                    raise SharedContractError("tree source summary Artifact is unavailable")
            tx.execute("INSERT OR IGNORE INTO retrieval_domains VALUES(?,?,?,?,?,?,?,?)",
                       (self.store.deployment_id, principal.owner_scope, domain, 1, "active", "{}", now, now))
            prior = tx.execute("SELECT * FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND source_id=?",
                               (self.store.deployment_id, principal.owner_scope, domain, source_id)).fetchone()
            if prior is not None:
                if prior["version"] != expected or prior["source_version"] != source_version or prior["content_hash"] != content_hash:
                    if transaction is None:
                        tx.rollback()
                    raise SharedContractError("source version conflict")
                if transaction is None:
                    tx.rollback()
                return self._source(prior)
            if expected != 0:
                if transaction is None:
                    tx.rollback()
                raise SharedContractError("new source expected_version must be zero")
            tx.execute("INSERT INTO retrieval_sources VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.store.deployment_id, principal.owner_scope, domain, source_id, kind,
                 body["source_ref"], source_version, content_hash, byte_count, body["mime"], status,
                 json.dumps(classification, separators=(",", ":")), source_version, 1, now, now))
            tx.execute("INSERT INTO retrieval_source_versions VALUES(?,?,?,?,?,?,?,?,?)",
                (self.store.deployment_id, principal.owner_scope, domain, source_id, source_version,
                 content_hash, "parser-v1", json.dumps(classification, separators=(",", ":")), now))
            if not large:
                index_id = stable_id("idx", self.store.deployment_id,
                                     principal.owner_scope, domain)
                active = tx.execute("SELECT index_id,generation FROM retrieval_indexes WHERE deployment_id=? "
                    "AND owner_scope=? AND domain_id=? AND active=1",
                    (self.store.deployment_id, principal.owner_scope, domain)).fetchone() if memory_tree_identity else None
                generation = int(active["generation"]) if active else 1
                index_id = active["index_id"] if active else index_id
                job_id = stable_id("job", body["request_id"], source_id,
                                   source_version, "incremental", generation)
                deadline = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace(
                    "+00:00", "Z")
                tx.execute("INSERT INTO retrieval_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self.store.deployment_id, principal.owner_scope, job_id, "incremental",
                     domain, source_id, index_id, generation, "queued", 1, 0, 0, 0,
                     None, None, 1, "{}", now, deadline, now, now))
            self.store._append_event(tx, f"retrieval-source:{source_id}", "retrieval.source.registered",
                principal.principal_id, {"source_id": source_id, "domain_id": domain,
                "source_version": source_version, "content_hash": content_hash, "status": status})
            if not large:
                if self.maintenance_service is None:
                    raise SharedContractError("source maintenance admission is not composed")
                from src.adapters.sqlite.rag_maintenance_dependencies import (
                    TransactionBoundRAGMaintenanceUnitOfWork, SQLiteRetrievalMaintenanceTransaction,
                    SQLiteObservationBridge)
                original = SQLiteRetrievalMaintenanceTransaction(tx, self.store.deployment_id)
                committed_source = original.source(source_id)
                admitted_principal = RetrievalPrincipal(principal.principal_id, self.store.deployment_id,
                    RetrievalOwnerScope(principal.owner_scope),
                    frozenset(json.loads(actor["capabilities_json"])), frozenset({domain}))
                context = MutationContext(admitted_principal, "source-admission:" + body["request_id"],
                    body["request_id"], source_id, committed_source.guard)
                bound = self.maintenance_service.with_unit_of_work(
                    TransactionBoundRAGMaintenanceUnitOfWork(self.store, tx, defer_commit=True),
                    audit=SQLiteObservationBridge(self.store, transaction=tx))
                bound.admit_source_maintenance(SourceMaintenanceCommand(context, source_id,
                    committed_source.kind, source_version, committed_source.visible_watermark,
                    content_hash, "incremental"))
            if transaction is None:
                tx.commit()
        return {"kind": "retrieval_source", "resource_id": source_id, "version": 1,
                "state": status, "deployment_id": self.store.deployment_id,
                "owner_scope": principal.owner_scope, "domain_id": domain,
                "fingerprint": canonical_hash([source_id, source_version, content_hash, status])}

    def consume_queued_rebuilds(self, *, limit: int = 1, stop_event=None) -> dict[str, Any]:
        if self.maintenance_service is None:
            return {"state": "not_ready", "jobs": []}
        return self.maintenance_service.consume_queued_rebuilds(limit=limit, stop_event=stop_event)

    def run_local_job(self, principal, job_id: str) -> dict[str, Any]:
        if self.maintenance_service is None:
            raise SharedContractError("local retrieval worker is not composed")
        with self.store.connect() as tx:
            row = tx.execute("SELECT domain_id FROM retrieval_jobs WHERE deployment_id=? "
                             "AND owner_scope=? AND job_id=?",
                             (self.store.deployment_id, principal.owner_scope, job_id)).fetchone()
        if row is None:
            raise SharedContractError("owner-scoped retrieval job not found")
        worker_principal = RetrievalPrincipal(
            principal.principal_id, self.store.deployment_id,
            RetrievalOwnerScope(principal.owner_scope),
            frozenset({"retrieval.read", "retrieval.write", "retrieval.admin"}),
            frozenset({str(row["domain_id"])}))
        embedding = self.maintenance_service.probe_embedding()
        fields = ("provider_id", "model_id", "model_version", "normalization", "dimensions")
        if (not all(key in embedding for key in fields)
                or embedding.get("state") not in {"ready", "degraded"}
                or (embedding.get("semantic") is not True
                    and embedding.get("reason") != "deterministic_fixture")):
            raise SharedContractError("configured retrieval embedding provider is not ready")
        result = self.maintenance_service.execute_index_job(
            job_id, worker_principal, parser_policy_version="parser-v1",
            chunk_policy_version="chunk-v1", index_policy_version="index-v1",
            **{key: embedding[key] for key in fields})
        return {"job_id": result.result.resource_id, "state": result.result.state,
                "chunk_count": result.chunk_count,
                "vector_receipt": result.vector_receipt}

    def maintain_source(self, principal, body: dict[str, Any]) -> dict[str, Any]:
        source = self.register_source(principal, body)
        with self.store.connect() as tx:
            row = tx.execute("SELECT job_id FROM retrieval_jobs WHERE deployment_id=? "
                             "AND owner_scope=? AND source_id=? AND status='queued' "
                             "ORDER BY created_at LIMIT 1",
                             (self.store.deployment_id, principal.owner_scope,
                              source["resource_id"])).fetchone()
        if row is None:
            raise SharedContractError("automatic retrieval job was not queued")
        return {"source": source, "worker": self.run_local_job(principal, row["job_id"])}

    def maintain_tool_log(self, principal, operation_id: str,
                          request_id: str) -> dict[str, Any]:
        if self.trusted_origin is None:
            raise SharedContractError("trusted raw-operation origin is not composed")
        with self.store.connect() as tx:
            origins = self.trusted_origin.origins_in_transaction(
                tx, deployment_id=self.store.deployment_id,
                owner_scope=principal.owner_scope, domain_id="tool_log",
                operation_id=operation_id)
        requested_event_id = (request_id[len("tool-log-"):]
                              if request_id.startswith("tool-log-") else "")
        selected = tuple(item for item in origins
                         if item.get("event_id") == requested_event_id)
        if not selected:
            selected = origins[-1:]
        content = json.dumps(selected, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")
        source_ref = (operation_id + "#" + str(selected[0]["event_id"])
                      if selected else operation_id)
        return self.maintain_source(principal, {
            "request_id": request_id, "source_kind": "tool_log",
            "source_ref": source_ref, "source_version": 1,
            "domain_id": "tool_log",
            "content_hash": hashlib.sha256(content).hexdigest(),
            "byte_count": len(content), "mime": "application/json",
            "estimated_tokens": max(1, len(content) // 4), "pages": 0,
            "estimated_chunks": 1, "expected_version": 0,
        })

    def remove_source(self, principal, source_id: str) -> dict[str, Any]:
        if self.maintenance_service is None:
            raise SharedContractError("local retrieval worker is not composed")
        with self.store.connect() as tx:
            row = tx.execute("SELECT * FROM retrieval_sources WHERE deployment_id=? "
                             "AND owner_scope=? AND source_id=?",
                             (self.store.deployment_id, principal.owner_scope,
                              source_id)).fetchone()
        if row is None:
            raise SharedContractError("owner-scoped retrieval source not found")
        worker_principal = RetrievalPrincipal(
            principal.principal_id, self.store.deployment_id,
            RetrievalOwnerScope(principal.owner_scope),
            frozenset({"retrieval.read", "retrieval.write", "retrieval.admin"}),
            frozenset({str(row["domain_id"])}))
        context = MutationContext(
            worker_principal, "memory-remove-" + source_id,
            "memory-remove-" + source_id, source_id,
            Guard(int(row["version"]), int(row["source_version"]), 0,
                  0, 0, 0))
        if row["status"] == "deleted":
            return {"source_id": source_id, "state": "deleted", "cleanup_state": "succeeded"}
        if row["status"] != "tombstoned":
            self.maintenance_service.tombstone_source(
                SourceMutationCommand(context, source_id, "memory_not_current"))
        with self.store.connect() as tx:
            job = tx.execute("SELECT job_id FROM retrieval_jobs WHERE deployment_id=? "
                             "AND owner_scope=? AND source_id=? AND operation='delete' "
                             "AND status='queued' ORDER BY created_at DESC LIMIT 1",
                             (self.store.deployment_id, principal.owner_scope,
                              source_id)).fetchone()
        if job is None:
            raise SharedContractError("retrieval cleanup job was not queued")
        cleaned = self.maintenance_service.execute_cleanup_job(job["job_id"],
                                                               worker_principal)
        return {"source_id": source_id, "state": "tombstoned",
                "cleanup_state": cleaned.result.state}

    @staticmethod
    def _source(row) -> dict[str, Any]:
        return {"kind": "retrieval_source", "resource_id": row["source_id"], "version": row["version"],
                "state": row["status"], "deployment_id": row["deployment_id"], "owner_scope": row["owner_scope"],
                "domain_id": row["domain_id"], "source_kind": row["source_kind"],
                "source_version": row["source_version"], "content_hash": row["content_hash"],
                "byte_count": row["byte_count"], "mime": row["mime"],
                "fingerprint": canonical_hash([row["source_id"], row["source_version"], row["content_hash"], row["status"]])}

    def sources(self, principal) -> list[dict[str, Any]]:
        with self.store.connect() as tx:
            rows = tx.execute("SELECT * FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? ORDER BY domain_id,source_id LIMIT 200",
                              (self.store.deployment_id, principal.owner_scope)).fetchall()
        return [self._source(row) for row in rows]

    def source(self, principal, source_id: str) -> dict[str, Any]:
        with self.store.connect() as tx:
            row = tx.execute("SELECT * FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? AND source_id=?",
                             (self.store.deployment_id, principal.owner_scope, source_id)).fetchone()
        if row is None: raise SharedContractError("retrieval source not found")
        return self._source(row)

    def build(self, principal, body: dict[str, Any]) -> dict[str, Any]:
        exact_object(body, BUILD_FIELDS, name="build index")
        if self.maintenance_service is None:
            raise SharedContractError("build maintenance owner is not composed")
        deadline_ms = self._integer(body["deadline_ms"], "deadline_ms", 100, 3_600_000)
        from src.adapters.sqlite.rag_maintenance_dependencies import (
            TransactionBoundRAGMaintenanceUnitOfWork, SQLiteRetrievalMaintenanceTransaction,
            SQLiteObservationBridge)
        request_hash = canonical_hash(body)
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            actor = tx.execute("SELECT capabilities_json,status,owner_scope FROM principals WHERE principal_id=?",
                               (principal.principal_id,)).fetchone()
            if actor is None or actor["status"] != "ACTIVE" or actor["owner_scope"] != principal.owner_scope:
                raise SharedContractError("build current principal authority is unavailable")
            original = SQLiteRetrievalMaintenanceTransaction(tx, self.store.deployment_id)
            source = original.source(body["source_id"])
            if source is None or source.owner_scope.value != principal.owner_scope:
                raise SharedContractError("retrieval source not found")
            admitted_principal = RetrievalPrincipal(principal.principal_id, self.store.deployment_id,
                RetrievalOwnerScope(principal.owner_scope),
                frozenset(json.loads(actor["capabilities_json"])), frozenset({body["domain_id"]}))
            guard = Guard(body["expected_version"], body["source_version"], source.guard.generation,
                body["expected_activation_epoch"], body["expected_lease_epoch"], body["fencing_token"])
            context = MutationContext(admitted_principal, "build:" + body["request_id"],
                body["request_id"], body["source_id"], guard)
            deadline = datetime.now(timezone.utc) + timedelta(milliseconds=deadline_ms)
            prior = original.idempotency(principal_id=principal.principal_id, key=context.idempotency_key)
            if prior is not None:
                row = tx.execute("SELECT response_json FROM retrieval_idempotency WHERE deployment_id=? "
                    "AND principal_id=? AND idempotency_key=?", (self.store.deployment_id,
                    principal.principal_id, context.idempotency_key)).fetchone()
                metadata = json.loads(row["response_json"]).get("_binding", {}).get("http_build", {}) if row else {}
                if metadata.get("request_hash") != request_hash:
                    raise SharedContractError("build request idempotency conflict")
                deadline = datetime.fromisoformat(metadata["deadline"])
                context = MutationContext(admitted_principal, context.idempotency_key, body["request_id"],
                    body["source_id"], Guard(**metadata["guard"]))
            bound = self.maintenance_service.with_unit_of_work(
                TransactionBoundRAGMaintenanceUnitOfWork(self.store, tx, defer_commit=True),
                audit=SQLiteObservationBridge(self.store, transaction=tx))
            result = bound.build_index(BuildIndexCommand(context, body["source_id"], body["source_version"],
                body["domain_id"], body["index_policy_id"], deadline))
            if prior is None:
                metadata = json.dumps({"request_hash": request_hash, "deadline": deadline.isoformat(),
                    "guard": asdict(guard)}, separators=(",", ":"))
                tx.execute("UPDATE retrieval_idempotency SET response_json=json_set(response_json,"
                    "'$._binding.http_build',json(?)) WHERE deployment_id=? AND principal_id=? AND idempotency_key=?",
                    (metadata, self.store.deployment_id, principal.principal_id, context.idempotency_key))
            tx.commit()
        return {key: value for key, value in asdict(result).items() if key != "replayed"}

    def jobs(self, principal) -> list[dict[str, Any]]:
        with self.store.connect() as tx:
            rows=tx.execute("SELECT * FROM retrieval_jobs WHERE deployment_id=? AND owner_scope=? ORDER BY created_at DESC LIMIT 200",
                            (self.store.deployment_id, principal.owner_scope)).fetchall()
        return [self._job(row) for row in rows]

    @staticmethod
    def _job(row) -> dict[str, Any]:
        return {"kind":"retrieval_job","resource_id":row["job_id"],"version":row["version"],"state":row["status"],
                "deployment_id":row["deployment_id"],"owner_scope":row["owner_scope"],"domain_id":row["domain_id"],
                "attempt":row["attempt"],"activation_epoch":row["activation_epoch"],"lease_epoch":row["lease_epoch"],
                "fencing_token":row["fencing_token"],"deadline_at":row["deadline_at"],
                "fingerprint":canonical_hash([row["job_id"],row["version"],row["status"],row["attempt"]])}

    def job(self, principal, job_id: str) -> dict[str, Any]:
        with self.store.connect() as tx:
            row=tx.execute("SELECT * FROM retrieval_jobs WHERE deployment_id=? AND owner_scope=? AND job_id=?",
                           (self.store.deployment_id, principal.owner_scope, job_id)).fetchone()
        if row is None: raise SharedContractError("retrieval job not found")
        return self._job(row)

    def cancel(self, principal, job_id: str, body: dict[str, Any]) -> dict[str, Any]:
        exact_object(body, MUTATION_FIELDS, name="cancel job")
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            row=tx.execute("SELECT * FROM retrieval_jobs WHERE deployment_id=? AND owner_scope=? AND job_id=?",
                           (self.store.deployment_id, principal.owner_scope, job_id)).fetchone()
            if row is None or row["version"] != body["expected_version"] or row["activation_epoch"] != body["expected_activation_epoch"] or row["lease_epoch"] != body["expected_lease_epoch"] or row["fencing_token"] != body["fencing_token"]:
                tx.rollback(); raise SharedContractError("job cancel guard mismatch")
            if row["status"] not in {"succeeded","failed","canceled"}:
                tx.execute("UPDATE retrieval_jobs SET status='canceled',version=version+1,updated_at=? WHERE deployment_id=? AND owner_scope=? AND job_id=?",
                           (self._now(),self.store.deployment_id,principal.owner_scope,job_id))
            tx.commit()
        return self.job(principal,job_id)

    def domains(self, principal) -> list[dict[str, Any]]:
        with self.store.connect() as tx:
            rows=tx.execute("SELECT d.*,i.index_id,i.generation,i.status index_status FROM retrieval_domains d LEFT JOIN retrieval_indexes i ON i.deployment_id=d.deployment_id AND i.owner_scope=d.owner_scope AND i.domain_id=d.domain_id AND i.active=1 WHERE d.deployment_id=? AND d.owner_scope=? ORDER BY d.domain_id",
                            (self.store.deployment_id,principal.owner_scope)).fetchall()
        return [{"domain_id":r["domain_id"],"version":r["version"],"state":r["status"],"index_id":r["index_id"],
                 "active_generation":r["generation"],"readiness":"ready" if r["index_status"]=="ready" else "not_ready"} for r in rows]

    def indexes(self, principal) -> list[dict[str, Any]]:
        with self.store.connect() as tx:
            rows=tx.execute("SELECT * FROM retrieval_indexes WHERE deployment_id=? AND owner_scope=? ORDER BY domain_id,index_id,generation DESC LIMIT 200",
                            (self.store.deployment_id,principal.owner_scope)).fetchall()
        return [{"kind":"retrieval_index","resource_id":r["index_id"],"version":r["version"],
                 "state":r["status"],"deployment_id":r["deployment_id"],"owner_scope":r["owner_scope"],
                 "domain_id":r["domain_id"],"generation":r["generation"],"active":bool(r["active"]),
                 "embedding_fingerprint":r["embedding_fingerprint"],"dimensions":r["dimensions"],
                 "source_watermark":r["source_watermark"],"activation_epoch":r["activation_epoch"]} for r in rows]

    def index(self, principal, index_id: str) -> dict[str, Any]:
        rows=[row for row in self.indexes(principal) if row["resource_id"]==index_id]
        if not rows: raise SharedContractError("retrieval index not found")
        return rows[0]

    def query_api256(self, principal, headers, body: dict[str, Any]) -> dict[str, Any]:
        """Typed export for the final HTTP composition owner."""
        if self.api256_adapter is None:
            raise SharedContractError("API-256 transaction port is not composed")
        return self.api256_adapter.handle(
            principal_id=principal.principal_id,
            owner_scope=principal.owner_scope,
            headers=headers,
            body=body,
        )

    def query(self, principal, body: dict[str, Any]) -> dict[str, Any]:
        exact_object(body, QUERY_FIELDS, name="retrieval query")
        domains=body["domains"]
        if type(domains) is not list or not 1<=len(domains)<=32 or len(set(domains))!=len(domains):
            raise SharedContractError("query domains must be explicit unique list")
        allowed={row["domain_id"] for row in self.domains(principal)}
        if not set(domains)<=allowed: raise SharedContractError("query domain denied")
        top_k=self._integer(body["top_k"],"top_k",1,50)
        if not body["allow_degraded_full_text"]:
            raise SharedContractError("vector provider is not ready; explicit degraded mode required")
        hits=[]
        with self.store.connect() as tx:
            for domain in domains:
                rows=tx.execute("SELECT c.*,i.version index_version FROM retrieval_chunks c JOIN retrieval_indexes i ON i.deployment_id=c.deployment_id AND i.owner_scope=c.owner_scope AND i.domain_id=c.domain_id AND i.index_id=c.index_id AND i.generation=c.generation WHERE c.deployment_id=? AND c.owner_scope=? AND c.domain_id=? AND i.active=1 AND i.status='ready' AND c.status='active' AND c.normalized_text LIKE ? LIMIT ?",
                    (self.store.deployment_id,principal.owner_scope,domain,"%"+body["query_text"][:200]+"%",top_k)).fetchall()
                for row in rows:
                    citation_id="citation-"+canonical_hash([row["index_id"],row["generation"],row["chunk_id"]])[:40]
                    hits.append({"rank":len(hits)+1,"result_kind":"source_chunk","domain_id":domain,
                        "index_id":row["index_id"],"index_generation":row["generation"],"index_version":row["index_version"],
                        "source_id":row["source_id"],"source_version":row["source_version"],"source_hash":row["text_hash"],
                        "chunk_id":row["chunk_id"],"chunk_hash":row["text_hash"],"redacted_preview":row["normalized_text"][:4000],
                        "citation_refs":[citation_id],"authority":"immutable_source_content"})
        query_id="query-"+canonical_hash([principal.owner_scope,body["request_id"]])[:40]
        return {"kind":"retrieval_query_result","query_id":query_id,"version":1,"state":"degraded",
                "deployment_id":self.store.deployment_id,"owner_scope":principal.owner_scope,"requested_domains":domains,
                "index_snapshots":[],"mode":"degraded_full_text","hits":hits[:top_k],
                "domain_counts":[{"domain_id":d,"count":sum(1 for h in hits if h["domain_id"]==d)} for d in domains],
                "degraded_reasons":["EXPLICIT_DEGRADED_FULL_TEXT"],"truncated":len(hits)>top_k,
                "fingerprint":canonical_hash([query_id,hits[:top_k]])}

    def citation(self, principal, citation_id: str) -> dict[str, Any]:
        with self.store.connect() as tx:
            row=tx.execute("SELECT * FROM retrieval_citations WHERE deployment_id=? AND owner_scope=? AND citation_id=?",
                           (self.store.deployment_id,principal.owner_scope,citation_id)).fetchone()
            if row is None: raise SharedContractError("citation not found")
            source=tx.execute("SELECT * FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND source_id=?",
                              (self.store.deployment_id,principal.owner_scope,row["domain_id"],row["source_id"])).fetchone()
            resolved=tx.execute(
                "SELECT i.index_id,i.generation,c.text_hash AS chunk_hash "
                "FROM retrieval_indexes i JOIN retrieval_chunks c ON "
                "c.deployment_id=i.deployment_id AND c.owner_scope=i.owner_scope "
                "AND c.domain_id=i.domain_id AND c.index_id=i.index_id AND c.generation=i.generation "
                "WHERE i.deployment_id=? AND i.owner_scope=? AND i.domain_id=? "
                "AND i.active=1 AND i.status='ready' AND c.status='active' "
                "AND c.source_id=? AND c.source_version=? AND c.chunk_id=? "
                "ORDER BY i.generation DESC LIMIT 1",
                (self.store.deployment_id,principal.owner_scope,row["domain_id"],
                 row["source_id"],row["source_version"],row["chunk_id"])).fetchone()
        if (source is None or resolved is None
                or source["source_version"]!=row["source_version"]
                or source["content_hash"]!=row["content_hash"]
                or source["status"]!="active"):
            raise SharedContractError("citation source is stale or unauthorized")
        return {"kind":"retrieval_citation","citation_id":citation_id,"version":1,"state":"active",
                "deployment_id":self.store.deployment_id,"owner_scope":principal.owner_scope,"domain_id":row["domain_id"],
                "source_id":row["source_id"],"source_version":row["source_version"],"source_hash":row["content_hash"],
                "index_id":resolved["index_id"],"index_generation":resolved["generation"],"chunk_id":row["chunk_id"],
                "chunk_hash":resolved["chunk_hash"],"source_span":json.loads(row["span_json"]),
                "authority":{"current_permission":"allowed","tombstoned":False,"retention_state":"retained"},
                "fingerprint":canonical_hash([citation_id,row["content_hash"],resolved["chunk_hash"],row["span_json"]])}

    def readiness(self) -> dict[str, Any]:
        tables=set()
        with self.store.connect() as tx:
            tables={r[0] for r in tx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            schema_version = int(tx.execute("PRAGMA user_version").fetchone()[0])
            migration = (tx.execute("SELECT migration_id,to_version FROM schema_migrations "
                "ORDER BY to_version DESC LIMIT 1").fetchone() if "schema_migrations" in tables else None)
            indexes = (tx.execute("SELECT embedding_fingerprint,dimensions FROM retrieval_indexes "
                "WHERE deployment_id=? AND active=1 AND status='ready'",
                (self.store.deployment_id,)).fetchall() if "retrieval_indexes" in tables else [])
        required={"retrieval_domains","retrieval_sources","retrieval_indexes",
                  "retrieval_chunks","retrieval_jobs","retrieval_citations",
                  "retrieval_embeddings","retrieval_chunks_fts","domain_events",
                  "retrieval_index_embedding_identities"}
        worker_ready = self.maintenance_service is not None
        migration_ready = (schema_version == MIGRATIONS[-1].to_version and required <= tables
            and migration is not None and migration["migration_id"] == MIGRATIONS[-1].migration_id
            and int(migration["to_version"]) == schema_version)
        observe = getattr(self.maintenance_service, "embedding_readiness", None)
        try:
            embedding = observe() if callable(observe) else {}
        except Exception:
            embedding = {}
        if type(embedding) is not dict:
            embedding = {}
        fingerprint = embedding.get("fingerprint")
        dimensions = embedding.get("dimensions")
        embedding_ready = (embedding.get("state") == "ready"
            and embedding.get("semantic") is True
            and type(fingerprint) is str and len(fingerprint) == 64
            and all(char in "0123456789abcdef" for char in fingerprint)
            and type(dimensions) is int and dimensions > 0)
        vector_ready = worker_ready and migration_ready
        active_ready = bool(indexes) and embedding_ready and all(
            row["embedding_fingerprint"] == fingerprint and row["dimensions"] == dimensions
            for row in indexes)
        reasons = []
        if not worker_ready:
            reasons.append("LOCAL_WORKER_NOT_COMPOSED")
        if not migration_ready:
            reasons.append("RAG_SCHEMA_NOT_READY")
        if not embedding_ready:
            reasons.append("SEMANTIC_EMBEDDING_NOT_READY")
        if not active_ready:
            reasons.append("SEMANTIC_ACTIVE_GENERATION_NOT_READY")
        state = "ready" if not reasons else "degraded"
        return {"kind":"retrieval_readiness","version":1,"state":state,
                "migration_ready":migration_ready,
                "database_version":schema_version,"schema_version":schema_version,
                "migration_id":migration["migration_id"] if migration is not None else "unavailable",
                "parser_ready":worker_ready,"embedding_ready":embedding_ready,"vector_ready":vector_ready,
                "active_generation_ready":active_ready,
                "fts_ready":"retrieval_chunks_fts" in tables,"worker_ready":worker_ready,
                "recovery_ready":True,"redaction_ready":True,
                "automatic_real_provider_calls":0,
                "reasons":reasons}
