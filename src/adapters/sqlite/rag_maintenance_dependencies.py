"""SQLite/local concrete dependency bundle for CMP-07 retrieval maintenance."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import Any, Mapping

from src.adapters.model.embedding import LOCAL_DIMENSIONS, LOCAL_FIXTURE_VERSION, deterministic_vector
from src.adapters.sqlite.retrieval_embedding_identity import read_index_identity, save_index_identity
from src.application.retrieval.commands import MaintenanceResult
from src.application.retrieval.ports import (
    EmbeddingReceipt, ParserBlock, ProviderEffectClass, ProviderEffectIntent,
    ProviderEffectOutcome, ProviderReceipt, QueryEmbeddingReceipt, SearchReceipt,
    VectorReceipt,
)
from src.application.shared.rag_maintenance_dependencies import RAGMaintenanceDependencies
from src.domain.retrieval import (
    AuthorityKind, Candidate, Chunk, Citation, Guard, IdempotencyBinding,
    IndexGeneration, IndexState, JobCheckpoint, JobKind, JobState, NotFound,
    OwnerScope, Principal, QuerySpec, RawFactIdentity, MemoryTreeIdentity, RetrievalDomain, RetrievalEvent,
    RetrievalJob, RetrievalSource, SourceKind, SourceSpan, SourceState,
    ValidationError, VersionConflict, canonical_hash, stable_id,
)


def _time(value: str | None, fallback: datetime | None = None) -> datetime:
    if value:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc)
    return fallback or datetime.now(timezone.utc)


def _now_text() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _source(row: sqlite3.Row) -> RetrievalSource:
    state = SourceState(row["status"])
    kind = SourceKind(row["source_kind"])
    classification = json.loads(row["classification_json"])
    identity = classification.get("_source_identity") or {}
    return RetrievalSource(
        row["source_id"], row["deployment_id"], OwnerScope(row["owner_scope"]),
        row["domain_id"], kind, row["source_ref"], row["mime"],
        int(row["byte_count"]), row["content_hash"], int(row["source_version"]),
        int(row["visible_watermark"]),
        json.loads(row["classification_json"]).get("decision", row["status"]),
        AuthorityKind.RAW_IMMUTABLE_OPERATION_LOG if kind is SourceKind.TOOL_LOG
        else AuthorityKind.REBUILDABLE_MEMORY_TREE if kind is SourceKind.MEMORY_RECORD
        else AuthorityKind.IMMUTABLE_SOURCE_CONTENT,
        state, int(row["version"]), int(identity.get("activation_epoch", 0)),
        int(identity.get("lease_epoch", 0)), int(identity.get("fencing_token", 0)),
        int(identity.get("policy_version", 1)),
        bool(identity.get("large_document", state is SourceState.INDEX_REQUIRED)),
        RawFactIdentity(**identity["raw_fact"]) if identity.get("raw_fact") is not None else None,
        MemoryTreeIdentity(**identity["memory_tree"]) if identity.get("memory_tree") is not None else None,
    )


def _index(row: sqlite3.Row, transaction: sqlite3.Connection) -> IndexGeneration:
    identity = read_index_identity(transaction, row)
    return IndexGeneration(
        row["index_id"], row["deployment_id"], OwnerScope(row["owner_scope"]),
        row["domain_id"], int(row["generation"]), int(row["version"]),
        IndexState(row["status"]), identity["provider_id"], identity["model_id"],
        identity["model_version"], identity["normalization"], int(row["dimensions"]), identity["parser_policy_version"],
        identity["chunk_policy_version"], row["index_policy_id"], identity["namespace"],
        int(row["source_watermark"]), int(row["activation_epoch"]), 0, 0,
    )


def _checkpoint(value: str, attempt: int, next_eligible: str | None) -> JobCheckpoint | None:
    try:
        data = json.loads(value or "{}")
    except (TypeError, ValueError):
        raise ValidationError("retrieval checkpoint JSON is invalid") from None
    data.pop("_job_identity", None)
    if not data:
        return None
    return JobCheckpoint(
        int(data.get("source_watermark", 0)), int(data.get("chunk_progress", 0)),
        int(data.get("embedding_batch", 0)), data.get("vector_receipt"),
        int(data.get("verification_progress", 0)), int(data.get("attempt", attempt)),
        _time(next_eligible), data.get("provider_effect_state", "none"),
        data.get("provider_receipt_hash"),
        tuple(tuple(item) for item in data.get("provider_receipts", ())),
        tuple(tuple(item) for item in data.get("provider_effect_intents", ())),
    )


class SQLiteRetrievalMaintenanceTransaction:
    def __init__(self, connection: sqlite3.Connection, deployment_id: str, *, commit_transaction: bool = True) -> None:
        self._commit_transaction = commit_transaction
        self._tx, self._deployment_id, self._committed = connection, deployment_id, False
        self._reserved_sequences: dict[str, int] = {}

    def source(self, source_id: str):
        rows = self._tx.execute("SELECT * FROM retrieval_sources WHERE deployment_id=? AND source_id=?",
                                (self._deployment_id, source_id)).fetchall()
        if len(rows) > 1:
            raise ValidationError("retrieval source identity is ambiguous")
        return _source(rows[0]) if rows else None

    def save_source(self, source: RetrievalSource) -> None:
        prior = self.source(source.source_id)
        if prior is None:
            raise ValidationError("new source persistence is owned by source registration")
        self._save_source(source, prior)

    def save_source_cas(self, *, expected: RetrievalSource, replacement: RetrievalSource) -> None:
        self._save_source(replacement, expected)

    def _save_source(self, value: RetrievalSource, expected: RetrievalSource | None) -> None:
        if expected is None:
            raise ValidationError("new source persistence is owned by source registration")
        if any(getattr(value, key) != getattr(expected, key) for key in (
                "source_id", "deployment_id", "owner_scope", "domain_id", "kind")):
            raise ValidationError("source identity cannot change owner or kind")
        content_changed = any(getattr(value, key) != getattr(expected, key) for key in (
            "source_ref", "source_version", "content_hash", "byte_count", "mime", "raw_fact", "memory_tree"))
        if content_changed and value.source_version <= expected.source_version:
            raise VersionConflict("source content identity requires a newer immutable version")
        if content_changed and value.kind is not SourceKind.TOOL_LOG:
            artifact = self._tx.execute(
                "SELECT blob_hash,size,media_type FROM artifacts WHERE artifact_id=? AND owner_scope=? AND status='COMMITTED'",
                (value.source_ref, value.owner_scope.value)).fetchone()
            if (artifact is None or artifact["blob_hash"] != value.content_hash
                    or artifact["size"] != value.byte_count or artifact["media_type"] != value.mime):
                raise ValidationError("updated source must bind an exact committed Artifact")
        row = self._tx.execute("SELECT classification_json FROM retrieval_sources WHERE deployment_id=? "
            "AND owner_scope=? AND domain_id=? AND source_id=? AND version=?",
            (expected.deployment_id, expected.owner_scope.value, expected.domain_id,
             expected.source_id, expected.version)).fetchone()
        if row is None:
            raise VersionConflict()
        if content_changed:
            # Legacy jobs had no version field. Pin their current pre-update snapshot
            # before publishing a new source version, so historical jobs stay immutable.
            rows = self._tx.execute("SELECT * FROM retrieval_jobs WHERE deployment_id=? AND owner_scope=? AND source_id=?",
                (expected.deployment_id, expected.owner_scope.value, expected.source_id)).fetchall()
            for job_row in rows:
                if "_job_identity" not in json.loads(job_row["checkpoint_json"] or "{}"):
                    prior = self._job(job_row)
                    self.save_job_cas(expected=prior, replacement=prior)
        classification = json.loads(row["classification_json"])
        classification["decision"] = value.classification
        classification["_source_identity"] = {key: getattr(value, key) for key in (
            "source_ref", "byte_count", "mime", "activation_epoch", "lease_epoch", "fencing_token",
            "policy_version", "large_document")}
        classification["_source_identity"].update(
            raw_fact=asdict(value.raw_fact) if value.raw_fact is not None else None,
            memory_tree=asdict(value.memory_tree) if value.memory_tree is not None else None)
        encoded = json.dumps(classification, sort_keys=True, separators=(",", ":"))
        changed = self._tx.execute(
            "UPDATE retrieval_sources SET status=?,version=?,visible_watermark=?,source_ref=?,source_version=?,"
            "content_hash=?,byte_count=?,mime=?,classification_json=?,updated_at=? "
            "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND source_id=? AND version=? "
            "AND source_version=? AND content_hash=?",
            (value.state.value, value.version, value.visible_watermark, value.source_ref, value.source_version,
             value.content_hash, value.byte_count, value.mime, encoded, _now_text(), value.deployment_id,
             value.owner_scope.value, value.domain_id, value.source_id, expected.version,
             expected.source_version, expected.content_hash)).rowcount
        if changed != 1:
            raise VersionConflict()
        if content_changed:
            self._tx.execute("INSERT INTO retrieval_source_versions VALUES(?,?,?,?,?,?,?,?,?)",
                (value.deployment_id, value.owner_scope.value, value.domain_id, value.source_id,
                 value.source_version, value.content_hash, "parser-v1", encoded, _now_text()))

    def index(self, index_id: str):
        rows = self._tx.execute("SELECT * FROM retrieval_indexes WHERE deployment_id=? AND index_id=? "
            "ORDER BY active DESC,generation DESC LIMIT 2", (self._deployment_id, index_id)).fetchall()
        if not rows:
            return None
        if len(rows) > 1 and int(rows[0]["active"]) == int(rows[1]["active"]):
            raise ValidationError("retrieval index identity is ambiguous")
        return _index(rows[0], self._tx)

    def generation(self, *, index_id: str, generation: int):
        rows = self._tx.execute("SELECT * FROM retrieval_indexes WHERE deployment_id=? AND index_id=? AND generation=?",
                                (self._deployment_id, index_id, generation)).fetchall()
        if len(rows) > 1:
            raise ValidationError("retrieval generation identity is ambiguous")
        return _index(rows[0], self._tx) if rows else None

    def active_generation(self, *, deployment_id: str, owner_scope: str, domain_id: str):
        row = self._tx.execute("SELECT * FROM retrieval_indexes WHERE deployment_id=? AND owner_scope=? "
            "AND domain_id=? AND active=1", (deployment_id, owner_scope, domain_id)).fetchone()
        return _index(row, self._tx) if row else None

    def save_index(self, value: IndexGeneration) -> None:
        prior = self.generation(index_id=value.index_id, generation=value.generation)
        now = _now_text()
        if prior is None:
            self._tx.execute("INSERT INTO retrieval_indexes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (value.deployment_id, value.owner_scope.value, value.domain_id, value.index_id,
                 value.generation, value.state.value, 0,
                 canonical_hash([value.provider_id, value.model_id, value.model_version,
                                 value.normalization, value.dimensions]), value.dimensions,
                 value.index_policy_version, value.source_watermark, value.version,
                 value.activation_epoch, now, now))
            save_index_identity(self._tx, value)
        else:
            self.save_index_cas(expected=prior, replacement=value)

    def save_index_cas(self, *, expected: IndexGeneration, replacement: IndexGeneration) -> None:
        save_index_identity(self._tx, replacement)
        changed = self._tx.execute("UPDATE retrieval_indexes SET status=?,version=?,source_watermark=?,"
            "activation_epoch=?,updated_at=? WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
            "AND index_id=? AND generation=? AND version=?",
            (replacement.state.value, replacement.version, replacement.source_watermark,
             replacement.activation_epoch, _now_text(), replacement.deployment_id,
             replacement.owner_scope.value, replacement.domain_id, replacement.index_id,
             replacement.generation, expected.version)).rowcount
        if changed != 1:
            raise VersionConflict()

    def activate_generation(self, *, expected_active, expected_target,
                            verified_target, retired_prior) -> None:
        if expected_active is not None:
            self.save_index_cas(expected=expected_active, replacement=retired_prior)
            self._tx.execute("UPDATE retrieval_indexes SET active=0 WHERE deployment_id=? AND owner_scope=? "
                "AND domain_id=? AND index_id=? AND generation=?", (expected_active.deployment_id,
                expected_active.owner_scope.value, expected_active.domain_id,
                expected_active.index_id, expected_active.generation))
        self.save_index_cas(expected=expected_target, replacement=verified_target)
        self._tx.execute("UPDATE retrieval_indexes SET active=1 WHERE deployment_id=? AND owner_scope=? "
            "AND domain_id=? AND index_id=? AND generation=?", (verified_target.deployment_id,
            verified_target.owner_scope.value, verified_target.domain_id,
            verified_target.index_id, verified_target.generation))

    def sources_for_rebuild(self, *, deployment_id: str, owner_scope: str,
                            domain_id: str, visible_watermark: int, limit: int):
        rows = self._tx.execute("SELECT * FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? "
            "AND domain_id=? AND visible_watermark<=? AND status IN ('active','stale') "
            "ORDER BY source_id LIMIT ?", (deployment_id, owner_scope, domain_id,
                                           visible_watermark, limit)).fetchall()
        return tuple(_source(row) for row in rows)

    def job(self, job_id: str):
        rows = self._tx.execute("SELECT * FROM retrieval_jobs WHERE deployment_id=? AND job_id=?",
                                (self._deployment_id, job_id)).fetchall()
        if len(rows) > 1:
            raise ValidationError("retrieval job identity is ambiguous")
        return self._job(rows[0]) if rows else None

    def _job(self, row: sqlite3.Row) -> RetrievalJob:
        source_version = 1
        if row["source_id"]:
            source = self.source(row["source_id"])
            if source is not None:
                source_version = source.source_version
        elif row["target_index_id"] and row["target_generation"]:
            index = self.generation(index_id=row["target_index_id"], generation=int(row["target_generation"]))
            if index is not None:
                source_version = max(1, index.source_watermark)
        identity = json.loads(row["checkpoint_json"] or "{}").get("_job_identity") or {}
        source_version = identity.get("source_version", source_version)
        return RetrievalJob(
            row["job_id"], identity.get("operation_id", row["operation"]), JobKind(row["operation"]), row["source_id"],
            source_version, row["target_index_id"] or "unassigned-index",
            int(row["target_generation"] or 1), row["deployment_id"], OwnerScope(row["owner_scope"]),
            row["domain_id"], JobState(row["status"]), int(row["version"]),
            int(row["activation_epoch"]), int(row["lease_epoch"]), int(row["fencing_token"]),
            int(row["attempt"]), _time(row["deadline_at"]),
            _checkpoint(row["checkpoint_json"], int(row["attempt"]), row["next_eligible_at"]),
            tuple(identity.get("skipped_source_versions") or ()), row["holder"],
            _time(row["lease_expires_at"]) if row["lease_expires_at"] else None,
        )

    def rebuild_principal(self, job: RetrievalJob) -> Principal:
        """Recover the last durable admission, then recheck current owner authority."""
        row = self._tx.execute(
            "SELECT p.*,i.operation AS admission_operation,i.response_json AS admission_response "
            "FROM retrieval_idempotency i JOIN principals p "
            "ON p.principal_id=i.principal_id AND p.owner_scope=i.owner_scope "
            "WHERE i.deployment_id=? AND (?=i.owner_scope OR substr(?,1,length(i.owner_scope)+1)=i.owner_scope || '/') "
            "AND i.operation IN ('retrieval.index.rebuild','retrieval.job.retry',"
            "'retrieval.dream.incremental','retrieval.dream.delete','retrieval.source.refresh','retrieval.source.incremental','retrieval.build_index') "
            "AND json_extract(i.response_json,'$.resource_id')=? "
            "ORDER BY i.created_at DESC,i.rowid DESC LIMIT 1",
            (job.deployment_id, job.owner_scope.value, job.owner_scope.value, job.job_id)).fetchone()
        domain = self._tx.execute(
            "SELECT status FROM retrieval_domains WHERE deployment_id=? AND owner_scope=? AND domain_id=?",
            (job.deployment_id, job.owner_scope.value, job.domain_id)).fetchone()
        if row is None or row["status"] != "ACTIVE" or domain is None or domain[0] != "active":
            raise ValidationError("queued rebuild authority is no longer active")
        if job.kind in {JobKind.BUILD, JobKind.INCREMENTAL, JobKind.DELETE}:
            binding = json.loads(row["admission_response"]).get("_binding") or {}
            if (binding.get("domain_id") != job.domain_id
                    or binding.get("source_version") != job.source_version
                    or binding.get("generation") != job.target_generation):
                raise ValidationError("queued source maintenance snapshot has changed")
            source = self.source(job.source_id or "")
            if (source is None or source.deployment_id != job.deployment_id
                    or source.owner_scope != job.owner_scope or source.domain_id != job.domain_id
                    or source.source_version != job.source_version):
                raise ValidationError("queued source maintenance binding is no longer current")
        capabilities = json.loads(row["capabilities_json"])
        required = {"retrieval.write" if job.kind in {JobKind.INCREMENTAL, JobKind.BUILD} else "retrieval.admin",
                    "retrieval.domain.select", "retrieval.domain:" + job.domain_id}
        if type(capabilities) is not list or not required <= set(capabilities):
            raise ValidationError("queued rebuild authority is no longer sufficient")
        return Principal(row["principal_id"], job.deployment_id, OwnerScope(row["owner_scope"]),
                         frozenset(capabilities), frozenset({job.domain_id}))

    def pending_job(self, *, source_id: str, kind: str):
        row = self._tx.execute("SELECT * FROM retrieval_jobs WHERE deployment_id=? AND source_id=? "
            "AND operation=? AND status NOT IN ('succeeded','failed','canceled') ORDER BY target_generation DESC, "
            "COALESCE(json_extract(checkpoint_json,'$._job_identity.source_version'),0) DESC,created_at DESC,rowid DESC LIMIT 1",
            (self._deployment_id, source_id, kind)).fetchone()
        return self._job(row) if row else None

    @staticmethod
    def _job_checkpoint_json(value: RetrievalJob) -> str:
        data = asdict(value.checkpoint) if value.checkpoint is not None else {}
        if value.checkpoint is not None:
            data["next_eligibility"] = value.checkpoint.next_eligibility.isoformat()
        data["_job_identity"] = {"operation_id": value.operation_id,
            "source_version": value.source_version, "skipped_source_versions": value.skipped_source_versions}
        return json.dumps(data, sort_keys=True, separators=(",", ":"))

    def save_job(self, value: RetrievalJob) -> None:
        prior = self.job(value.job_id)
        if prior is not None:
            self.save_job_cas(expected=prior, replacement=value); return
        now = _now_text()
        self._tx.execute("INSERT INTO retrieval_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (value.deployment_id, value.owner_scope.value, value.job_id, value.kind.value,
             value.domain_id, value.source_id, value.index_id, value.target_generation,
             value.state.value, value.version, value.activation_epoch, value.lease_epoch,
             value.fencing_token, value.lease_holder,
             value.lease_expires_at.isoformat() if value.lease_expires_at else None,
             value.attempt, self._job_checkpoint_json(value),
             value.checkpoint.next_eligibility.isoformat() if value.checkpoint else None,
             value.deadline.isoformat(), now, now))

    def save_job_cas(self, *, expected: RetrievalJob, replacement: RetrievalJob) -> None:
        changed = self._tx.execute("UPDATE retrieval_jobs SET status=?,version=?,activation_epoch=?,"
            "lease_epoch=?,fencing_token=?,holder=?,lease_expires_at=?,attempt=?,checkpoint_json=?,"
            "next_eligible_at=?,target_index_id=?,target_generation=?,deadline_at=?,updated_at=? WHERE deployment_id=? AND owner_scope=? AND job_id=? "
            "AND version=? AND activation_epoch=? AND lease_epoch=? AND fencing_token=?",
            (replacement.state.value, replacement.version, replacement.activation_epoch,
             replacement.lease_epoch, replacement.fencing_token, replacement.lease_holder,
             replacement.lease_expires_at.isoformat() if replacement.lease_expires_at else None,
             replacement.attempt, self._job_checkpoint_json(replacement),
             replacement.checkpoint.next_eligibility.isoformat() if replacement.checkpoint else None,
             replacement.index_id, replacement.target_generation, replacement.deadline.isoformat(), _now_text(),
             replacement.deployment_id, replacement.owner_scope.value, replacement.job_id, expected.version, expected.activation_epoch,
             expected.lease_epoch, expected.fencing_token)).rowcount
        if changed != 1:
            raise VersionConflict()

    def save_chunks(self, chunks: tuple[Chunk, ...]) -> None:
        for value in chunks:
            self._tx.execute("INSERT INTO retrieval_chunks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(deployment_id,owner_scope,domain_id,index_id,generation,chunk_id) "
                "DO UPDATE SET status=excluded.status",
                (value.deployment_id, value.owner_scope.value, value.domain_id, value.index_id,
                 value.generation, value.chunk_id, value.source_id, value.source_version,
                 value.ordinal, value.chunk_hash, 0,
                 json.dumps(asdict(value.span), sort_keys=True, separators=(",", ":")),
                 json.dumps(dict(value.metadata) if hasattr(value, 'metadata') else {}, sort_keys=True),
                 "active", ""))

    def save_citations(self, citations: tuple[Citation, ...]) -> None:
        if citations:
            raise ValidationError("citation persistence is owned by the query transaction")

    def citation_for_chunk(self, chunk_id: str):
        return None

    def domain(self, domain_id: str):
        rows = self._tx.execute("SELECT * FROM retrieval_domains WHERE deployment_id=? AND domain_id=?",
                                (self._deployment_id, domain_id)).fetchall()
        if len(rows) != 1:
            return None
        row = rows[0]
        return RetrievalDomain(row["domain_id"], row["deployment_id"], OwnerScope(row["owner_scope"]),
                               int(row["version"]), row["domain_id"] in {"memory","knowledge","tool_log","project_document"},
                               frozenset(SourceKind))

    def domains(self, *, deployment_id: str, owner_scope: str):
        rows = self._tx.execute("SELECT * FROM retrieval_domains WHERE deployment_id=? AND owner_scope=? ORDER BY domain_id",
                                (deployment_id, owner_scope)).fetchall()
        return tuple(RetrievalDomain(row["domain_id"], row["deployment_id"], OwnerScope(row["owner_scope"]),
            int(row["version"]), row["domain_id"] in {"memory","knowledge","tool_log","project_document"},
            frozenset(SourceKind)) for row in rows)

    def idempotency(self, *, principal_id: str, key: str):
        row = self._tx.execute("SELECT * FROM retrieval_idempotency WHERE deployment_id=? AND principal_id=? "
            "AND idempotency_key=?", (self._deployment_id, principal_id, key)).fetchone()
        if row is None:
            return None
        data = json.loads(row["response_json"])
        binding_snapshot = data.pop("_binding", None)
        response = MaintenanceResult(**data)
        resource = self.source(row["requested_resource_id"])
        if resource is None:
            resource = self.job(row["requested_resource_id"])
        if resource is None:
            resource = self.index(row["requested_resource_id"])
        domain = resource.domain_id if resource else "unknown"
        source_version = getattr(resource, "source_version", getattr(resource, "source_watermark", 0))
        generation = getattr(resource, "target_generation", getattr(resource, "generation", 0))
        if binding_snapshot is not None:
            domain = binding_snapshot["domain_id"]
            source_version = binding_snapshot["source_version"]
            generation = binding_snapshot["generation"]
        return IdempotencyBinding(principal_id, self._deployment_id, OwnerScope(row["owner_scope"]),
            key, row["operation"], row["requested_resource_id"], domain, source_version,
            generation, row["request_hash"], response)

    def save_idempotency(self, value: IdempotencyBinding) -> None:
        response = asdict(value.response)
        response["_binding"] = {"domain_id": value.domain_id,
            "source_version": value.source_version, "generation": value.generation}
        self._tx.execute("INSERT INTO retrieval_idempotency VALUES(?,?,?,?,?,?,?,?,?)",
            (value.deployment_id, value.owner_scope.value, value.principal_id, value.key,
             value.operation, value.resource_id, value.request_hash,
             json.dumps(response, sort_keys=True, separators=(",", ":")), _now_text()))

    def next_stream_sequence(self, stream_id: str) -> int:
        current = self._reserved_sequences.get(stream_id)
        if current is None:
            current = int(self._tx.execute(
                "SELECT COALESCE(MAX(stream_seq),0) FROM retrieval_events WHERE stream_id=?",
                (stream_id,)).fetchone()[0])
        current += 1
        self._reserved_sequences[stream_id] = current
        return current

    def append_events(self, events: tuple[RetrievalEvent, ...]) -> None:
        for event in events:
            public = {"resource_id": event.resource_id, "resource_version": event.resource_version,
                      "attributes": dict(event.attributes)}
            self._tx.execute("INSERT INTO retrieval_events(stream_id,stream_seq,deployment_id,owner_scope,"
                "correlation_id,event_type,event_version,public_json,occurred_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (event.stream_id, event.stream_sequence, event.deployment_id, event.owner_scope.value,
                 event.correlation_id, event.event_type, 1,
                 json.dumps(public, sort_keys=True, separators=(",", ":")), event.occurred_at.isoformat()))

    def query_snippet(self, chunk_id: str, max_characters: int):
        row = self._tx.execute("SELECT normalized_text FROM retrieval_chunks WHERE chunk_id=?", (chunk_id,)).fetchone()
        if row is None:
            raise NotFound("retrieval chunk")
        text = row[0]
        return text[:max_characters], len(text) > max_characters

    def exact_metadata_search(self, **kwargs):
        raise ValidationError("query search is owned by the B2 security-aware query transaction")

    def commit(self) -> None:
        if self._commit_transaction:
            self._tx.commit()
        self._committed = True


class SQLiteRetrievalMaintenanceUnitOfWork:
    def __init__(self, store) -> None:
        if not callable(getattr(store, "connect", None)) or type(getattr(store, "deployment_id", None)) is not str:
            raise ValidationError("store lacks its public SQLite boundary")
        self._store, self._connection = store, None

    def queued_rebuilds(self, *, now: datetime, limit: int):
        # Apply current authority before LIMIT so revoked work cannot starve other owners.
        with self._store.connect() as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            rows = connection.execute(
                "SELECT j.* FROM retrieval_jobs j JOIN retrieval_idempotency i ON i.rowid=("
                "SELECT i2.rowid FROM retrieval_idempotency i2 WHERE i2.deployment_id=j.deployment_id "
                "AND (i2.owner_scope=j.owner_scope OR substr(j.owner_scope,1,length(i2.owner_scope)+1)=i2.owner_scope || '/') "
                "AND i2.operation IN ('retrieval.index.rebuild','retrieval.job.retry',"
                "'retrieval.dream.incremental','retrieval.dream.delete','retrieval.source.refresh','retrieval.source.incremental','retrieval.build_index') "
                "AND CAST(json_extract(i2.response_json,'$.resource_id') AS TEXT)=j.job_id "
                "AND json_extract(i2.response_json,'$.resource_id')=j.job_id "
                "ORDER BY i2.created_at DESC,i2.rowid DESC LIMIT 1) "
                "JOIN principals p ON p.principal_id=i.principal_id AND p.owner_scope=i.owner_scope "
                "JOIN retrieval_domains d ON d.deployment_id=j.deployment_id "
                "AND d.owner_scope=j.owner_scope AND d.domain_id=j.domain_id "
                "WHERE j.deployment_id=? AND j.operation IN ('rebuild','incremental','delete','build') AND p.status='ACTIVE' "
                "AND d.status='active' AND json_valid(p.capabilities_json) "
                "AND (j.operation='rebuild' OR EXISTS (SELECT 1 FROM retrieval_sources s "
                "WHERE s.deployment_id=j.deployment_id AND s.owner_scope=j.owner_scope "
                "AND s.source_id=j.source_id AND s.domain_id=j.domain_id "
                "AND s.source_version=json_extract(i.response_json,'$._binding.source_version') "
                "AND j.target_generation=json_extract(i.response_json,'$._binding.generation'))) "
                "AND (CASE WHEN j.operation IN ('incremental','build') THEN 'retrieval.write' ELSE 'retrieval.admin' END) "
                "IN (SELECT value FROM json_each(p.capabilities_json)) "
                "AND 'retrieval.domain.select' IN (SELECT value FROM json_each(p.capabilities_json)) "
                "AND ('retrieval.domain:' || j.domain_id) IN (SELECT value FROM json_each(p.capabilities_json)) "
                "AND ((j.status='queued' AND (j.next_eligible_at IS NULL OR julianday(j.next_eligible_at)<=julianday(?))) "
                "OR (j.status IN ('leased','running','checkpointed') AND julianday(j.lease_expires_at)<=julianday(?)) "
                "OR (j.operation='incremental' AND j.status='failed' AND julianday(j.deadline_at)<=julianday(?) "
                "AND COALESCE(json_extract(j.checkpoint_json,'$.provider_effect_state'),'none')='none' "
                "AND COALESCE(json_array_length(j.checkpoint_json,'$.provider_effect_intents'),0)=0 "
                "AND COALESCE(json_array_length(j.checkpoint_json,'$.provider_receipts'),0)=0 "
                "AND json_extract(j.checkpoint_json,'$.provider_receipt_hash') IS NULL "
                "AND json_extract(j.checkpoint_json,'$.vector_receipt') IS NULL "
                "AND COALESCE(json_extract(j.checkpoint_json,'$.chunk_progress'),0)=0 "
                "AND COALESCE(json_extract(j.checkpoint_json,'$.embedding_batch'),0)=0 "
                "AND COALESCE(json_extract(j.checkpoint_json,'$.verification_progress'),0)=0)) "
                "ORDER BY CASE WHEN j.operation='delete' THEN 0 ELSE 1 END,j.updated_at,j.job_id LIMIT ?",
                (self._store.deployment_id, now.isoformat(), now.isoformat(), now.isoformat(), limit)).fetchall()
            tx = SQLiteRetrievalMaintenanceTransaction(connection, self._store.deployment_id)
            values = tuple((tx._job(row), tx.rebuild_principal(tx._job(row))) for row in rows)
            connection.rollback()
            return values

    def for_authorized_rebuild(self, job_id: str, principal: Principal, *, stop_event=None):
        return SQLiteAuthorizedRebuildUnitOfWork(self._store, job_id, principal, stop_event=stop_event)

    def __enter__(self):
        self._connection = self._store.connect()
        self._connection.execute("BEGIN IMMEDIATE")
        return SQLiteRetrievalMaintenanceTransaction(self._connection, self._store.deployment_id)

    def __exit__(self, exc_type, exc, traceback):
        assert self._connection is not None
        if self._connection.in_transaction:
            self._connection.rollback()
        self._connection.close(); self._connection = None
        return False


class SQLiteAuthorizedRebuildUnitOfWork(SQLiteRetrievalMaintenanceUnitOfWork):
    """Revalidate the admitted principal on every worker transaction, including activation."""
    def __init__(self, store, job_id: str, principal: Principal, *, stop_event=None):
        super().__init__(store)
        self._job_id, self._principal = job_id, principal
        self._stop_event = stop_event

    def __enter__(self):
        tx = super().__enter__()
        try:
            if self._stop_event is not None and self._stop_event.is_set():
                raise ValidationError("rebuild worker is stopping")
            job = tx.job(self._job_id)
            if job is None or job.kind not in {JobKind.REBUILD, JobKind.INCREMENTAL, JobKind.DELETE, JobKind.BUILD}:
                raise ValidationError("admitted retrieval maintenance job is absent")
            current = tx.rebuild_principal(job)
            if (current.principal_id != self._principal.principal_id
                    or current.owner_scope != self._principal.owner_scope
                    or not current.permissions <= self._principal.permissions):
                raise ValidationError("queued rebuild authority changed")
            return tx
        except BaseException:
            self.__exit__(None, None, None)
            raise


class TransactionBoundRAGMaintenanceUnitOfWork:
    """Expose one caller-owned active transaction through the accepted UoW port."""
    def __init__(self, store, transaction: sqlite3.Connection, *, defer_commit: bool = False) -> None:
        # Store connections may be current pool leases. Use the existing checked
        # escape without weakening the concrete connection or transaction guard.
        from backend.storage_connections import unwrap_connection
        transaction = unwrap_connection(transaction)
        if (not callable(getattr(store, "connect", None))
                or type(getattr(store, "deployment_id", None)) is not str
                or type(transaction) is not sqlite3.Connection
                or not transaction.in_transaction):
            raise ValidationError("active public SQLite transaction is required")
        self._defer_commit = defer_commit
        self._deployment_id = store.deployment_id
        self._transaction = transaction
        self._entered = False

    def __enter__(self):
        if self._entered or not self._transaction.in_transaction:
            raise ValidationError("transaction-bound maintenance UoW is not reusable")
        self._entered = True
        return SQLiteRetrievalMaintenanceTransaction(
            self._transaction, self._deployment_id, commit_transaction=not self._defer_commit)

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is not None and not self._defer_commit and self._transaction.in_transaction:
            self._transaction.rollback()
        return False


def build_transaction_bound_rag_maintenance_uow(
        store, transaction: sqlite3.Connection, *, defer_commit: bool = False):
    """Bind maintenance to the caller's active current-authority transaction."""
    return TransactionBoundRAGMaintenanceUnitOfWork(store, transaction, defer_commit=defer_commit)


class SQLiteArtifactSourceContent:
    def __init__(self, store) -> None:
        self._store = store
        self._blob_root = store.data_dir / "blobs"

    def immutable_bytes(self, source, *, job, byte_limit, deadline):
        if source.kind is SourceKind.TOOL_LOG:
            from src.adapters.sqlite.rag_transaction import SQLiteTrustedOriginAdapter
            operation_id, separator, event_id = source.source_ref.partition("#")
            tx = self._store.connect()
            try:
                origins = SQLiteTrustedOriginAdapter(self._store).origins_in_transaction(
                    tx, deployment_id=source.deployment_id,
                    owner_scope=source.owner_scope.value, domain_id=source.domain_id,
                    operation_id=operation_id)
            finally:
                tx.close()
            if separator:
                origins = tuple(item for item in origins if item.get("event_id") == event_id)
            content = json.dumps(origins, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":")).encode("utf-8")
            if (len(content) != source.byte_count or len(content) > byte_limit
                    or hashlib.sha256(content).hexdigest() != source.content_hash):
                raise ValidationError("authoritative tool-log bytes changed")
            return content
        tx = self._store.connect()
        try:
            tx.execute('BEGIN')
            row = tx.execute("SELECT blob_hash,size,status,owner_scope FROM artifacts WHERE artifact_id=?",
                             (source.source_ref,)).fetchone()
            from src.adapters.sqlite.artifact_derivation import artifact_content_visible
            if not artifact_content_visible(tx, source.deployment_id, source.owner_scope.value, source.source_ref,
                                            content_hash=source.content_hash, byte_count=source.byte_count):
                raise ValidationError("immutable source Artifact ancestor is unavailable or unauthorized")
        finally:
            tx.close()
        if (row is None or row["owner_scope"] != source.owner_scope.value or row["status"] != "COMMITTED"
                or int(row["size"]) != source.byte_count or int(row["size"]) > byte_limit):
            raise ValidationError("immutable source artifact is absent or unauthorized")
        digest = row["blob_hash"]
        path = self._blob_root / digest[:2] / digest
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise ValidationError("immutable source artifact bytes are absent") from exc
        if hashlib.sha256(content).hexdigest() != source.content_hash:
            raise ValidationError("immutable source content hash mismatch")
        return content


class BoundedUTF8Parser:
    def parse(self, *, job, source, content, byte_limit, output_limit, deadline, policy_version):
        if len(content) > byte_limit or datetime.now(timezone.utc) > deadline:
            raise ValidationError("parser bound or deadline exceeded")
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            raise ValidationError("source content is not valid UTF-8") from None
        normalized = "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").split("\n")).strip()
        if not normalized or len(normalized.encode("utf-8")) > output_limit:
            raise ValidationError("parser output is empty or outside bounds")
        digest = hashlib.sha256(content).hexdigest()
        span = SourceSpan("byte", 0, len(content), digest)
        return (ParserBlock(0, normalized, "text", None,
            canonical_hash([policy_version, source.mime, digest]), span),)


def _receipt(context, effect, request_hash, payload, outcome=ProviderEffectOutcome.APPLIED):
    payload_hash = canonical_hash(payload)
    return ProviderReceipt(context, effect,
        f"local-{effect.value}-{canonical_hash([context.job_id, context.attempt, request_hash])[:40]}",
        request_hash, outcome, payload_hash)


class LocalEmbeddingBridge:
    def readiness(self):
        from src.adapters.sqlite.retrieval_embedding_identity import FIXTURE, FIXTURE_FINGERPRINT
        return {"state": "degraded", "semantic": False, **FIXTURE,
                "fingerprint": FIXTURE_FINGERPRINT, "reason": "deterministic_fixture"}

    def embed_chunks(self, *, context, request_hash, texts, provider_id, model_id,
                     model_version, dimensions, deadline):
        if (provider_id, model_id, model_version, dimensions) != (
                "local-deterministic", "hash16", LOCAL_FIXTURE_VERSION, LOCAL_DIMENSIONS):
            raise ValidationError("local embedding identity mismatch")
        vectors = tuple(deterministic_vector(text, dimensions, "l2") for text in texts)
        receipt = _receipt(context, ProviderEffectClass.EMBEDDING, request_hash,
                           [hashlib.sha256(text.encode()).hexdigest() for text in texts])
        return EmbeddingReceipt(receipt, provider_id, model_id, model_version, "l2", dimensions, vectors)

    def embed_query(self, *, request_hash, text, provider_id, model_id, model_version, dimensions, deadline_ms):
        if (provider_id, model_id, model_version, dimensions) != (
                "local-deterministic", "hash16", LOCAL_FIXTURE_VERSION, LOCAL_DIMENSIONS):
            raise ValidationError("local embedding identity mismatch")
        vector = deterministic_vector(text, dimensions, "l2")
        return QueryEmbeddingReceipt("local-query-" + request_hash[:40], request_hash, provider_id,
                                     model_id, model_version, "l2", dimensions, (vector,))

    def reconcile(self, *, context, intents, receipts):
        return _reconcile(context, intents, receipts)


class SQLiteVectorBridge:
    """Durable local vector provider over normative MIG-0003 rows."""
    def __init__(self, store): self._store = store

    @staticmethod
    def _scope(index, context):
        if (context.deployment_id != index.deployment_id
                or context.owner_scope != index.owner_scope
                or context.domain_id != index.domain_id
                or context.index_id != index.index_id
                or context.namespace != index.namespace
                or context.generation != index.generation
                or context.index_version != index.version):
            raise ValidationError("vector provider scope is not exact")
        return (index.deployment_id, index.owner_scope.value, index.domain_id,
                index.index_id, index.generation)

    @staticmethod
    def _generation(tx, index, scope):
        row = tx.execute("SELECT version,status,embedding_fingerprint,dimensions FROM retrieval_indexes "
            "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND index_id=? AND generation=?",
            scope).fetchone()
        if (row is None or int(row["dimensions"]) != index.dimensions
                or not (int(row["version"]) == index.version
                        or row["status"] in {"building", "rebuilding", "ready"}
                        and int(row["version"]) + 1 == index.version)):
            raise ValidationError("durable vector generation is absent or stale")
        return row

    def create_generation(self, index, *, context, request_hash):
        scope = self._scope(index, context)
        tx = self._store.connect()
        try:
            if int(tx.execute("PRAGMA user_version").fetchone()[0]) < 3:
                raise ValidationError("durable vector provider requires schema version 3 or later")
            self._generation(tx, index, scope)
        finally:
            tx.close()
        return _receipt(context, ProviderEffectClass.VECTOR_CREATE, request_hash, [index.namespace])

    def upsert(self, *, context, request_hash, index, chunks, vectors):
        scope = self._scope(index, context)
        if type(chunks) is not tuple or type(vectors) is not tuple or len(chunks) != len(vectors):
            raise ValidationError("vector upsert batch is not exact")
        tx = self._store.connect()
        try:
            tx.execute("BEGIN IMMEDIATE")
            generation = self._generation(tx, index, scope)
            for chunk, vector in zip(chunks, vectors, strict=True):
                if (chunk.deployment_id, chunk.owner_scope, chunk.domain_id,
                        chunk.index_id, chunk.namespace, chunk.generation,
                        chunk.index_version) != (
                        index.deployment_id, index.owner_scope, index.domain_id,
                        index.index_id, index.namespace, index.generation, index.version):
                    raise ValidationError("vector chunk scope is not exact")
                span_json = json.dumps(asdict(chunk.span), sort_keys=True,
                                       separators=(",", ":"))
                metadata_json = json.dumps({
                    "parser_fingerprint": chunk.parser_fingerprint,
                    "chunk_policy_version": chunk.chunk_policy_version,
                    "raw_fact": asdict(chunk.raw_fact) if chunk.raw_fact is not None else None,
                    "memory_tree": asdict(chunk.memory_tree) if chunk.memory_tree is not None else None,
                }, sort_keys=True, separators=(",", ":"))
                prior = tx.execute("SELECT source_id,source_version,ordinal,text_hash,span_json "
                    "FROM retrieval_chunks WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
                    "AND index_id=? AND generation=? AND chunk_id=?",
                    scope + (chunk.chunk_id,)).fetchone()
                expected = (chunk.source_id, chunk.source_version, chunk.ordinal,
                            chunk.chunk_hash, span_json)
                if prior is not None and tuple(prior) != expected:
                    raise ValidationError("durable vector chunk identity was reused")
                tx.execute("INSERT INTO retrieval_chunks(deployment_id,owner_scope,domain_id,index_id,"
                    "generation,chunk_id,source_id,source_version,ordinal,text_hash,token_count,span_json,"
                    "metadata_json,status,normalized_text) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(deployment_id,owner_scope,domain_id,index_id,generation,chunk_id) "
                    "DO UPDATE SET status='active'", scope + (chunk.chunk_id, chunk.source_id,
                    chunk.source_version, chunk.ordinal, chunk.chunk_hash, 0, span_json,
                    metadata_json, "active", ""))
                vector_ref = json.dumps(vector, separators=(",", ":"), allow_nan=False)
                vector_hash = canonical_hash(list(vector))
                prior_embedding = tx.execute("SELECT embedding_fingerprint,dimensions,vector_ref,"
                    "vector_hash FROM retrieval_embeddings WHERE deployment_id=? AND owner_scope=? "
                    "AND domain_id=? AND index_id=? AND generation=? AND chunk_id=?",
                    scope + (chunk.chunk_id,)).fetchone()
                embedding = (generation["embedding_fingerprint"], index.dimensions,
                             vector_ref, vector_hash)
                if prior_embedding is not None and tuple(prior_embedding) != embedding:
                    raise ValidationError("durable vector identity was reused")
                tx.execute("INSERT INTO retrieval_embeddings(deployment_id,owner_scope,domain_id,"
                    "index_id,generation,chunk_id,embedding_fingerprint,dimensions,vector_ref,"
                    "vector_hash,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(deployment_id,owner_scope,domain_id,index_id,generation,chunk_id) "
                    "DO UPDATE SET status='active'", scope + (chunk.chunk_id,) + embedding
                    + ("active", _now_text()))
            tx.commit()
        finally:
            tx.close()
        accepted = tuple((c.chunk_id, c.chunk_hash, c.source_id, c.source_version,
            c.source_hash, c.span.kind, c.span.start, c.span.end_exclusive,
            c.span.span_hash) for c in chunks)
        return VectorReceipt(_receipt(context, ProviderEffectClass.VECTOR_UPSERT,
            request_hash, accepted), accepted)

    def verify(self, *, context, request_hash, index, expected_chunks, receipt_id):
        scope = self._scope(index, context)
        tx = self._store.connect()
        try:
            self._generation(tx, index, scope)
            job = tx.execute("SELECT operation,checkpoint_json FROM retrieval_jobs WHERE deployment_id=? "
                "AND owner_scope=? AND job_id=?", (context.deployment_id,
                context.owner_scope.value, context.job_id)).fetchone()
            checkpoint = json.loads(job["checkpoint_json"]) if job is not None else {}
            durable_receipts = checkpoint.get("provider_receipts", ())
            if not any(type(item) is list and len(item) == 3
                    and item[0] == ProviderEffectClass.VECTOR_UPSERT.value
                    and item[1] == receipt_id for item in durable_receipts):
                raise ValidationError("vector upsert receipt is not durable")
            rows = tx.execute("SELECT c.chunk_id,c.text_hash,c.source_id,c.source_version,"
                "s.content_hash,c.span_json FROM retrieval_chunks c JOIN retrieval_embeddings e ON "
                "e.deployment_id=c.deployment_id AND e.owner_scope=c.owner_scope AND "
                "e.domain_id=c.domain_id AND e.index_id=c.index_id AND e.generation=c.generation "
                "AND e.chunk_id=c.chunk_id JOIN retrieval_sources s ON "
                "s.deployment_id=c.deployment_id AND s.owner_scope=c.owner_scope AND "
                "s.domain_id=c.domain_id AND s.source_id=c.source_id WHERE c.deployment_id=? "
                "AND c.owner_scope=? AND c.domain_id=? AND c.index_id=? AND c.generation=? "
                "AND e.status='active' ORDER BY c.chunk_id", scope).fetchall()
            actual = []
            for row in rows:
                span = json.loads(row["span_json"])
                actual.append((row["chunk_id"], row["text_hash"], row["source_id"],
                    int(row["source_version"]), row["content_hash"], span["kind"],
                    int(span["start"]), int(span["end_exclusive"]), span["span_hash"]))
        finally:
            tx.close()
        expected, observed = set(expected_chunks), set(actual)
        source_update = job is not None and (job["operation"] == "incremental" or
            job["operation"] == "build" and index.state is IndexState.READY)
        if (not expected <= observed
                or not source_update
                and expected != observed):
            raise ValidationError("durable vector generation is incomplete")
        return _receipt(context,ProviderEffectClass.VECTOR_VERIFY,request_hash,expected_chunks,ProviderEffectOutcome.VERIFIED)

    def delete_source(self, *, context, request_hash, index, source_id, source_version):
        scope = self._scope(index, context)
        tx = self._store.connect()
        try:
            tx.execute("BEGIN IMMEDIATE")
            self._generation(tx, index, scope)
            chunk_ids = tuple(row[0] for row in tx.execute("SELECT chunk_id FROM retrieval_chunks "
                "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND index_id=? "
                "AND generation=? AND source_id=? AND source_version=? ORDER BY chunk_id",
                scope + (source_id, source_version)))
            for chunk_id in chunk_ids:
                tx.execute("DELETE FROM retrieval_embeddings WHERE deployment_id=? AND owner_scope=? "
                    "AND domain_id=? AND index_id=? AND generation=? AND chunk_id=?",
                    scope + (chunk_id,))
            tx.commit()
        finally:
            tx.close()
        return _receipt(context,ProviderEffectClass.VECTOR_DELETE,request_hash,
                        [source_id, source_version, chunk_ids])

    def compact(self, *, context, request_hash, index, checkpoint):
        scope = self._scope(index, context)
        tx = self._store.connect()
        try:
            self._generation(tx, index, scope)
            tx.execute("PRAGMA optimize")
        finally:
            tx.close()
        return _receipt(context,ProviderEffectClass.VECTOR_COMPACT,request_hash,
                        [index.namespace, checkpoint])

    def drop_generation(self, index, *, context, request_hash):
        scope = self._scope(index, context)
        tx = self._store.connect()
        try:
            tx.execute("BEGIN IMMEDIATE")
            self._generation(tx, index, scope)
            deleted = tx.execute("DELETE FROM retrieval_embeddings WHERE deployment_id=? "
                "AND owner_scope=? AND domain_id=? AND index_id=? AND generation=?",
                scope).rowcount
            tx.commit()
        finally:
            tx.close()
        return _receipt(context,ProviderEffectClass.VECTOR_DROP,request_hash,
                        [index.namespace, deleted])
    def search(self, **kwargs): raise ValidationError("query search is owned by B2")
    def reconcile(self, *, context, intents, receipts): return _reconcile(context,intents,receipts)


class SQLiteFullTextBridge:
    def __init__(self, store): self._store=store
    def upsert(self, *, context, request_hash, index, chunks, texts):
        tx=self._store.connect()
        try:
            tx.execute("BEGIN IMMEDIATE")
            for chunk,text in zip(chunks,texts,strict=True):
                tx.execute("DELETE FROM retrieval_chunks_fts WHERE deployment_id=? AND owner_scope=? "
                    "AND domain_id=? AND index_id=? AND generation=? AND chunk_id=?",
                    (chunk.deployment_id, chunk.owner_scope.value, chunk.domain_id,
                     chunk.index_id, chunk.generation, chunk.chunk_id))
                tx.execute("INSERT INTO retrieval_chunks_fts VALUES(?,?,?,?,?,?,?)",
                    (chunk.deployment_id,chunk.owner_scope.value,chunk.domain_id,chunk.index_id,chunk.generation,chunk.chunk_id,text))
                changed = tx.execute("UPDATE retrieval_chunks SET normalized_text=? WHERE deployment_id=? "
                    "AND owner_scope=? AND domain_id=? AND index_id=? AND generation=? AND chunk_id=?",
                    (text, chunk.deployment_id, chunk.owner_scope.value, chunk.domain_id,
                     chunk.index_id, chunk.generation, chunk.chunk_id)).rowcount
                if changed != 1:
                    raise ValidationError("durable vector chunk is absent from full-text upsert")
            tx.commit()
        finally:
            tx.close()
        return _receipt(context,ProviderEffectClass.FTS_UPSERT,request_hash,[c.chunk_id for c in chunks])
    def delete_source(self, *, context, request_hash, index, source_id, source_version):
        tx=self._store.connect()
        try:
            ids=[r[0] for r in tx.execute("SELECT chunk_id FROM retrieval_chunks WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND index_id=? AND generation=? AND source_id=? AND source_version=?",
                (index.deployment_id,index.owner_scope.value,index.domain_id,index.index_id,index.generation,source_id,source_version))]
            tx.execute("BEGIN IMMEDIATE")
            for chunk_id in ids:
                tx.execute("DELETE FROM retrieval_chunks_fts WHERE deployment_id=? AND owner_scope=? "
                    "AND domain_id=? AND index_id=? AND generation=? AND chunk_id=?",
                    (index.deployment_id, index.owner_scope.value, index.domain_id,
                     index.index_id, index.generation, chunk_id))
            tx.commit()
        finally:
            tx.close()
        return _receipt(context,ProviderEffectClass.FTS_DELETE,request_hash,ids)
    def compact(self, *, context, request_hash, index, checkpoint):
        tx=self._store.connect()
        try:
            tx.execute("BEGIN IMMEDIATE")
            tx.execute("INSERT INTO retrieval_chunks_fts(retrieval_chunks_fts) VALUES('optimize')")
            tx.commit()
        finally:
            tx.close()
        return _receipt(context,ProviderEffectClass.FTS_COMPACT,request_hash,[index.namespace,checkpoint])
    def search(self, **kwargs): raise ValidationError("query search is owned by B2")
    def reconcile(self, *, context, intents, receipts): return _reconcile(context,intents,receipts)


def _reconcile(context, intents, receipts):
    by={(r.effect_class,r.request_hash):r for r in receipts if r.context==context}
    result=[]
    for intent in intents:
        prior=by.get((intent.effect_class,intent.request_hash))
        result.append(prior or ProviderReceipt(context,intent.effect_class,
            "reconcile-"+intent.intent_id,intent.request_hash,
            ProviderEffectOutcome.UNKNOWN,canonical_hash([intent.intent_id,"evidence_absent"])))
    return tuple(result)


class UTCClock:
    def now(self): return datetime.now(timezone.utc)


class SQLiteObservationBridge:
    def __init__(self, store, *, transaction=None):
        self._store, self._transaction = store, transaction
    def emit(self,fields):
        public={k:v for k,v in fields.items() if k in {"component_id","operation","resource_id","version","state","replayed"}}
        tx=self._transaction if self._transaction is not None else self._store.connect()
        try:
            if self._transaction is None:
                tx.execute("BEGIN IMMEDIATE")
            stream="retrieval-observation"; seq=int(tx.execute("SELECT COALESCE(MAX(stream_seq),0)+1 FROM domain_events WHERE stream_id=?",(stream,)).fetchone()[0])
            tx.execute("INSERT INTO domain_events VALUES(?,?,?,?,?,?,?,?,?)",
                ("rag-observe-"+canonical_hash([seq,public])[:40],stream,seq,"retrieval.observed","1.0",
                 public.get("resource_id","retrieval"),"system",_now_text(),json.dumps(public,sort_keys=True,separators=(",",":"))))
            if self._transaction is None:
                tx.commit()
        finally:
            if self._transaction is None:
                tx.close()
    def notify_progress(self,fields): self.emit(fields)


def build_sqlite_rag_maintenance_dependencies(store, *, authorization, embedding=None):
    if authorization is None:
        raise ValidationError("current retrieval authorization port is required")
    # Original composition owns this additive index. The scheduler resolves
    # one durable admission per job; history must not require a JSON scan for
    # every candidate. Authority predicates and newest-admission ordering stay.
    with store.connect() as connection:
        connection.execute('CREATE INDEX IF NOT EXISTS retrieval_admission_job_v1 '
            "ON retrieval_idempotency(deployment_id,CAST(json_extract(response_json,'$.resource_id') AS TEXT),created_at DESC)")
    observation=SQLiteObservationBridge(store)
    return RAGMaintenanceDependencies(
        SQLiteRetrievalMaintenanceUnitOfWork(store), SQLiteArtifactSourceContent(store),
        BoundedUTF8Parser(), embedding if embedding is not None else LocalEmbeddingBridge(), SQLiteVectorBridge(store),
        SQLiteFullTextBridge(store), authorization, UTCClock(),
        observation, observation,
    )


__all__ = ["SQLiteRetrievalMaintenanceUnitOfWork",
           "TransactionBoundRAGMaintenanceUnitOfWork",
           "build_transaction_bound_rag_maintenance_uow",
           "build_sqlite_rag_maintenance_dependencies"]
