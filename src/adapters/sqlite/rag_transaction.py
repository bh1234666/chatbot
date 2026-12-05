"""Atomic SQLite implementation of API-256 and trusted raw-operation origin."""

from __future__ import annotations

from datetime import datetime, timezone
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import sqlite3
import threading
import time
import logging
from typing import Any

from src.application.shared.rag_transaction import (RAGContractError,
    RAGReadyExecutionResult, RAGReadyQueryExecutionPort, canonical_json,
    validate_api256_response)
from src.application.shared.trusted_origin import (
    RawOperationIdentity, TrustedOriginError, TrustedRawOperationOrigin,
)
from src.adapters.sqlite.rag_runtime_ports import SQLiteRAGSecurityTransactionAdapter
from src.domain.security import SecurityError
from src.domain.retrieval import MemoryTreeIdentity, ValidationError


PRODUCER = "trusted-operation-origin-v1"
_GUARDS_INIT = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _query_timing(stage, request_id, started, **facts):
    """Keep slow model/commit phases visible under production's warning filter."""
    from backend.storage_timing import REPORT_SECONDS
    wall = time.monotonic()-started
    logger = logging.getLogger('afv2.retrieval_timing')
    logger.log(logging.WARNING if wall >= REPORT_SECONDS else logging.INFO,
        'RAG_QUERY_TIMING %s', canonical_json({'stage': stage, 'request_id': request_id,
            'wall_ms': round(wall*1000, 3), **facts}))


class SQLiteTrustedOriginAdapter:
    def __init__(self, store) -> None:
        self.store = store

    @staticmethod
    def _authoritative_rows(tx: sqlite3.Connection, identity: RawOperationIdentity):
        row = tx.execute(
            "SELECT o.handle_id operation_handle_id,o.owner_scope operation_owner_scope,"
            "o.kind operation_kind,o.conversation_id operation_conversation_id,"
            "o.created_at operation_created_at,t.execution_id,t.owner_scope tool_owner_scope,"
            "t.handle_id tool_handle_id,t.idempotency_key,t.tool_id,t.payload_hash,t.target,"
            "t.status tool_status,t.intent_at,t.dispatched_at AS invoked_at,t.receipt_json,t.error_json tool_error_json,"
            "t.lease_id,t.fencing_token,de.event_type operation_event,de.payload_json operation_data,"
            "de.occurred_at operation_event_created_at,de.stream_id,de.stream_seq,de.event_type,"
            "de.schema_version,de.correlation_id,de.actor_id,de.occurred_at,de.payload_json "
            "FROM operations o JOIN tool_executions t ON t.execution_id=? AND t.handle_id=o.handle_id "
            "JOIN domain_events de ON de.event_id=? WHERE o.handle_id=?",
            (identity.execution_id, identity.event_id,
             identity.operation_id)).fetchone()
        if row is None:
            raise TrustedOriginError("authoritative raw operation facts are absent")
        if (row["operation_owner_scope"] != identity.owner_scope
                or row["tool_owner_scope"] != identity.owner_scope
                or row["tool_handle_id"] != identity.operation_id
                or row["tool_id"] != identity.tool_id
                or row["operation_event"] != identity.event_type
                or row["event_type"] != identity.event_type
                or row["correlation_id"] != identity.correlation_id
                or row["stream_id"] != identity.operation_id
                or int(row["stream_seq"]) != identity.event_sequence):
            raise TrustedOriginError("authoritative raw operation identities do not match")
        return row

    @staticmethod
    def _record(identity: RawOperationIdentity, row: sqlite3.Row) -> str:
        immutable = {"origin_schema": "trusted_raw_origin/v1", "producer_id": PRODUCER,
                     "identity": {name: getattr(identity, name) for name in identity.__dataclass_fields__},
                     "operation": {name: row["operation_" + name] for name in
                         ("handle_id", "owner_scope", "kind", "conversation_id", "created_at")},
                     "tool_execution": {"execution_id": row["execution_id"], "owner_scope": row["tool_owner_scope"],
                         "handle_id": row["tool_handle_id"], "idempotency_key": row["idempotency_key"],
                         "tool_id": row["tool_id"], "payload_hash": row["payload_hash"], "target": row["target"],
                         "status": row["tool_status"], "intent_at": row["intent_at"], "invoked_at": row["invoked_at"],
                         "receipt_json": row["receipt_json"], "error_json": row["tool_error_json"],
                         "lease_id": row["lease_id"], "fencing_token": row["fencing_token"]},
                     "operation_event": {"event": row["operation_event"], "data_json": row["operation_data"],
                                         "created_at": row["operation_event_created_at"]},
                     "domain_event": {name: row[name] for name in ("stream_id", "stream_seq", "event_type",
                         "schema_version", "correlation_id", "actor_id", "occurred_at", "payload_json")}}
        return _hash(immutable)

    def produce_in_transaction(self, tx: sqlite3.Connection,
                               identity: RawOperationIdentity) -> TrustedRawOperationOrigin:
        if identity.deployment_id != self.store.deployment_id:
            raise TrustedOriginError("deployment identity does not match producer")
        row = self._authoritative_rows(tx, identity)
        digest = self._record(identity, row)
        origin_event_id = "retrieval-origin-" + _hash([
            identity.operation_id, identity.event_id, identity.execution_id])[:40]
        stream_id = "retrieval-origin:" + identity.operation_id
        payload = {"origin_schema": "trusted_raw_origin/v1", "producer_id": PRODUCER,
                   "origin_version": 1, "record_hash": digest,
                   "identity": {name: getattr(identity, name)
                                for name in identity.__dataclass_fields__}}
        prior = tx.execute("SELECT payload_json FROM domain_events WHERE event_id=?",
                           (origin_event_id,)).fetchone()
        if prior is None:
            sequence = int(tx.execute(
                "SELECT COALESCE(MAX(stream_seq),0)+1 FROM domain_events WHERE stream_id=?",
                (stream_id,)).fetchone()[0])
            tx.execute("INSERT INTO domain_events VALUES(?,?,?,?,?,?,?,?,?)",
                       (origin_event_id, stream_id, sequence,
                        "retrieval.trusted_origin.produced", "1.0",
                        identity.correlation_id, PRODUCER, _now(), canonical_json(payload)))
        elif json.loads(prior["payload_json"]) != payload:
            raise TrustedOriginError("trusted origin identity was reused for changed facts")
        return TrustedRawOperationOrigin(identity, PRODUCER, 1, digest)

    def produce(self, identity: RawOperationIdentity) -> TrustedRawOperationOrigin:
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            result = self.produce_in_transaction(tx, identity)
            tx.commit()
            return result

    def verify(self, origin: TrustedRawOperationOrigin) -> None:
        if origin.producer_id != PRODUCER or origin.origin_version != 1:
            raise TrustedOriginError("origin producer is not authoritative")
        with self.store.connect() as tx:
            row = self._authoritative_rows(tx, origin.identity)
            event_id = "retrieval-origin-" + _hash([
                origin.identity.operation_id, origin.identity.event_id,
                origin.identity.execution_id])[:40]
            stored = tx.execute("SELECT payload_json FROM domain_events WHERE event_id=?",
                                (event_id,)).fetchone()
            payload = json.loads(stored["payload_json"]) if stored is not None else None
            if (type(payload) is not dict or payload.get("producer_id") != PRODUCER
                    or payload.get("origin_version") != 1
                    or payload.get("record_hash") != origin.record_hash
                    or self._record(origin.identity, row) != origin.record_hash):
                raise TrustedOriginError("trusted origin failed authoritative revalidation")

    def verify_source(self, *, deployment_id: str, owner_scope: str,
                      domain_id: str, operation_id: str) -> None:
        with self.store.connect() as tx:
            self.verify_source_in_transaction(tx, deployment_id=deployment_id,
                owner_scope=owner_scope, domain_id=domain_id, operation_id=operation_id)

    @classmethod
    def verified_origins_in_transaction(cls, tx: sqlite3.Connection, *, deployment_id: str,
                                        owner_scope: str, domain_id: str,
                                        operation_id: str) -> tuple[dict[str, Any], ...]:
        """All consumers revalidate the original producer ledger in their own transaction."""
        rows = tx.execute(
            "SELECT event_id,actor_id,payload_json FROM domain_events WHERE stream_id=? "
            "AND event_type='retrieval.trusted_origin.produced' ORDER BY stream_seq,event_id",
            ("retrieval-origin:" + operation_id,)).fetchall()
        result = []
        for row in rows:
            try:
                payload = json.loads(row['payload_json'])
                values = payload.get('identity') if type(payload) is dict else None
                if type(values) is not dict:
                    raise TrustedOriginError("trusted origin identity is invalid")
                if any(values.get(key) != value for key,value in (
                        ('deployment_id',deployment_id),('owner_scope',owner_scope),
                        ('domain_id',domain_id),('operation_id',operation_id))):
                    continue
                identity = RawOperationIdentity(**values)
                authoritative = cls._authoritative_rows(tx, identity)
                original_event_id = "retrieval-origin-" + _hash([
                    identity.operation_id, identity.event_id, identity.execution_id])[:40]
                if (row['event_id'] != original_event_id or row['actor_id'] != PRODUCER
                        or payload.get('origin_schema') != 'trusted_raw_origin/v1'
                        or payload.get('producer_id') != PRODUCER or payload.get('origin_version') != 1
                        or cls._record(identity, authoritative) != payload.get('record_hash')):
                    raise TrustedOriginError("trusted source origin is stale or mismatched")
                result.append({**values, 'record_hash': payload['record_hash']})
            except (TypeError,ValueError,KeyError) as exc:
                raise TrustedOriginError("trusted origin record is malformed") from exc
        if not result:
            raise TrustedOriginError("trusted origin is absent for the exact authority scope")
        return tuple(result)

    def verify_source_in_transaction(self, tx: sqlite3.Connection, *, deployment_id: str,
                                     owner_scope: str, domain_id: str,
                                     operation_id: str) -> None:
        if deployment_id != self.store.deployment_id:
            raise TrustedOriginError("trusted origin deployment is mismatched")
        self.verified_origins_in_transaction(tx,deployment_id=deployment_id,
            owner_scope=owner_scope,domain_id=domain_id,operation_id=operation_id)

    def origins_in_transaction(self, tx: sqlite3.Connection, *, deployment_id: str,
                               owner_scope: str, domain_id: str,
                               operation_id: str) -> tuple[dict[str, Any], ...]:
        if deployment_id != self.store.deployment_id:
            raise TrustedOriginError("trusted origin deployment is mismatched")
        return self.verified_origins_in_transaction(tx,deployment_id=deployment_id,
            owner_scope=owner_scope,domain_id=domain_id,operation_id=operation_id)


class SQLiteRAGQueryTransaction:
    def __init__(self, store, trusted_origin: SQLiteTrustedOriginAdapter | None = None,
                 security: SQLiteRAGSecurityTransactionAdapter | None = None,
                 ready_query: RAGReadyQueryExecutionPort | None = None) -> None:
        self.store = store
        self.trusted_origin = trusted_origin or SQLiteTrustedOriginAdapter(store)
        self.security = security or SQLiteRAGSecurityTransactionAdapter(store)
        self.ready_query = ready_query
        with _GUARDS_INIT:
            guards = getattr(store, '_rag_query_guards', None)
            if guards is None:
                guards = (threading.Lock(), {})
                store._rag_query_guards = guards
        self._query_guard_lock, self._query_guards = guards

    @contextmanager
    def _query_guard(self, key):
        # Serialize only this adapter's exact idempotency key. Slow embedding
        # must never occupy the Store writer or serialize unrelated requests.
        with self._query_guard_lock:
            guard, users = self._query_guards.get(key, (threading.Lock(), 0))
            self._query_guards[key] = (guard, users + 1)
        try:
            with guard:
                yield
        finally:
            with self._query_guard_lock:
                _, users = self._query_guards[key]
                if users == 1:
                    del self._query_guards[key]
                else:
                    self._query_guards[key] = (guard, users - 1)

    def execute(self, *, principal_id: str, owner_scope: str,
                idempotency_key: str, request: dict[str, Any]) -> dict[str, Any]:
        request = deepcopy(request)
        with self._query_guard((owner_scope, principal_id, idempotency_key)):
            return self._execute(principal_id=principal_id, owner_scope=owner_scope,
                idempotency_key=idempotency_key, request=request)

    def _prepare_embeddings(self, principal_id, owner_scope, idempotency_key, request, deadline):
        from src.adapters.sqlite.rag_maintenance import SQLiteRAGReadyQueryExecutionAdapter
        if (type(self.ready_query) is not SQLiteRAGReadyQueryExecutionAdapter
                or type(self.security) is not SQLiteRAGSecurityTransactionAdapter
                or request['query_intent'] == 'exact_tool_log'):
            return None
        with self.store.connect() as tx:
            tx.execute('PRAGMA query_only=ON')
            tx.execute('BEGIN')
            if tx.execute('SELECT 1 FROM retrieval_idempotency WHERE deployment_id=? AND owner_scope=? '
                    'AND principal_id=? AND idempotency_key=?',
                    (self.store.deployment_id, owner_scope, principal_id, idempotency_key)).fetchone():
                return {'replay_expected': True}  # Final transaction checks hash and current replay authority.
            snapshots = self._query_snapshots(tx, owner_scope, request)
            try:
                authorized = self.security.authorize_query_readonly(tx, principal_id=principal_id,
                    owner_scope=owner_scope, request=request, index_ids=tuple(s['index_id'] for s in snapshots))
            except SecurityError as exc:
                raise RAGContractError('POLICY_DENIED', 'retrieval security authority denied') from exc
            plan = self.ready_query.embedding_plan(tx, authorized=authorized, snapshots=tuple(snapshots))
        started = time.monotonic()
        vectors = self.ready_query.prepare_embeddings(plan, request, deadline=deadline)
        _query_timing('query_embedding', request['request_id'], started, model_count=len(plan))
        return {'snapshots': snapshots, 'vectors': vectors, 'deadline': deadline}

    def _execute(self, *, principal_id, owner_scope, idempotency_key, request):
        identity = {"principal_id": principal_id, "deployment_id": self.store.deployment_id,
                    "owner_scope": owner_scope, "operation": "retrieval.query",
                    "requested_resource": sorted(request["domains"]), "request": request}
        request_hash = _hash(identity)
        deadline = time.monotonic() + request['deadline_ms']/1000.0
        prepared = self._prepare_embeddings(principal_id, owner_scope, idempotency_key, request, deadline)
        with self.store._write_lock, self.store.connect() as tx:
            transaction_started = time.monotonic()
            tx.execute("BEGIN IMMEDIATE")
            prior = tx.execute("SELECT operation,requested_resource_id,request_hash,response_json "
                               "FROM retrieval_idempotency WHERE deployment_id=? AND owner_scope=? "
                               "AND principal_id=? AND idempotency_key=?",
                               (self.store.deployment_id, owner_scope, principal_id, idempotency_key)).fetchone()
            resource = "domains:" + _hash(sorted(request["domains"]))
            if prior is not None:
                if (prior["operation"] != "retrieval.query" or prior["requested_resource_id"] != resource
                        or prior["request_hash"] != request_hash):
                    raise RAGContractError("IDEMPOTENCY_CONFLICT", "idempotency identity was reused for changed input")
                replay = json.loads(prior["response_json"])
                try:
                    self.security.authorize_query_replay_readonly(
                        tx, principal_id=principal_id, owner_scope=owner_scope, request=request, response=replay)
                except SecurityError as exc:
                    raise RAGContractError("POLICY_DENIED", "cached retrieval source is no longer authorized") from exc
                return replay
            if prepared is not None and prepared.get('replay_expected'):
                raise RAGContractError('DEPENDENCY_UNAVAILABLE',
                    'retrieval idempotency record disappeared before replay')
            response = self._execute_new(tx, principal_id, owner_scope, request, request_hash, prepared=prepared)
            response_json = canonical_json(response)
            tx.execute("INSERT INTO retrieval_idempotency VALUES(?,?,?,?,?,?,?,?,?)",
                       (self.store.deployment_id, owner_scope, principal_id, idempotency_key,
                        "retrieval.query", resource, request_hash, response_json, _now()))
            tx.commit()
            _query_timing('query_commit', request['request_id'], transaction_started)
            return json.loads(response_json)

    def resolve_citation(self, *, principal_id: str, owner_scope: str,
                         citation_id: str, correlation_id: str,
                         include_preview: bool = False,
                         max_preview_chars: int = 0) -> dict[str, Any]:
        """Resolve under API-258's strictly read-only current-authority snapshot."""
        with self.store.connect() as tx:
            tx.execute("PRAGMA query_only=ON")
            tx.execute("BEGIN")
            before_changes = tx.total_changes
            try:
                authorized = self.security.authorize_citation_readonly(
                    tx, principal_id=principal_id, owner_scope=owner_scope,
                    citation_id=citation_id, correlation_id=correlation_id)
            except SecurityError as exc:
                raise RAGContractError("FORBIDDEN", "citation security authority denied") from exc
            row = tx.execute(
                "SELECT c.*,q.index_snapshot_json,s.source_kind,s.source_ref,s.status source_status,"
                "s.visible_watermark,s.content_hash current_content_hash,s.classification_json,"
                "v.parser_policy_id FROM retrieval_citations c JOIN retrieval_queries q ON "
                "q.deployment_id=c.deployment_id AND q.owner_scope=c.owner_scope AND q.query_id=c.query_id "
                "JOIN retrieval_sources s ON s.deployment_id=c.deployment_id AND s.owner_scope=c.owner_scope "
                "AND s.domain_id=c.domain_id AND s.source_id=c.source_id "
                "JOIN retrieval_source_versions v ON v.deployment_id=c.deployment_id "
                "AND v.owner_scope=c.owner_scope AND v.domain_id=c.domain_id AND v.source_id=c.source_id "
                "AND v.source_version=c.source_version WHERE c.deployment_id=? AND c.owner_scope=? "
                "AND c.citation_id=?",
                (self.store.deployment_id, owner_scope, citation_id)).fetchone()
            snapshots = json.loads(row["index_snapshot_json"]) if row is not None else []
            selected = [item for item in snapshots if type(item) is dict
                        and item.get("domain_id") == (row["domain_id"] if row else None)]
            if len(selected) != 1:
                raise RAGContractError("FORBIDDEN", "citation index snapshot is unavailable")
            snapshot = selected[0]
            chunk = tx.execute(
                "SELECT text_hash,metadata_json,normalized_text,span_json,status FROM retrieval_chunks "
                "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND index_id=? "
                "AND generation=? AND chunk_id=? AND source_id=? AND source_version=?",
                (self.store.deployment_id, owner_scope, row["domain_id"], snapshot["index_id"],
                 snapshot["index_generation"], row["chunk_id"], row["source_id"],
                 row["source_version"])).fetchone()
            if (row is None or chunk is None or row["source_status"] != "active"
                    or chunk["status"] != "active"
                    or int(row["visible_watermark"]) != int(row["source_version"])
                    or row["current_content_hash"] != row["content_hash"]
                    or chunk["span_json"] != row["span_json"]):
                raise RAGContractError("FORBIDDEN", "citation authority is stale or unavailable")
            if (authorized.source_id != row["source_id"]
                    or authorized.source_version != int(row["source_version"])
                    or authorized.source_hash != row["content_hash"]
                    or authorized.chunk_hash != chunk["text_hash"]
                    or authorized.citation_id != citation_id):
                raise RAGContractError("FORBIDDEN", "citation authority changed after authorization")
            if row["source_kind"] == "tool_log":
                self.trusted_origin.verify_source_in_transaction(tx, deployment_id=self.store.deployment_id,
                    owner_scope=owner_scope, domain_id=row["domain_id"], operation_id=row["source_ref"])
            classification = json.loads(row["classification_json"])
            metadata = json.loads(chunk["metadata_json"])
            retention = classification.get("retention_state", "retained")
            memory_tree = metadata.get("memory_tree")
            if memory_tree is not None:
                try:
                    if type(memory_tree) is not dict:
                        raise TypeError("tree metadata must be an object")
                    MemoryTreeIdentity(**memory_tree)
                except (TypeError, ValidationError) as exc:
                    raise RAGContractError("FORBIDDEN", "memory-tree citation identity is malformed") from exc
            preview_hash = _hash(chunk["normalized_text"])
            preview_text = "" if not include_preview or max_preview_chars == 0 else "[REDACTED]"[:max_preview_chars]
            raw_fact = None
            if row["source_kind"] == "tool_log":
                origins = self.trusted_origin.origins_in_transaction(
                    tx, deployment_id=self.store.deployment_id, owner_scope=owner_scope,
                    domain_id=row["domain_id"], operation_id=row["source_ref"])
                if not origins:
                    raise RAGContractError("FORBIDDEN", "raw citation origin is unavailable")
                origin = origins[0]
                raw_fact = {"operation_id": origin["operation_id"], "event_type": origin["event_type"],
                            "correlation_id": origin["correlation_id"], "tool_id": origin["tool_id"],
                            "event_sequence": int(origin["event_sequence"]),
                            "record_hash": origin["record_hash"]}
            response = {"kind": "retrieval_citation", "citation_id": citation_id, "version": 1,
                    "state": "active", "deployment_id": self.store.deployment_id,
                    "owner_scope": owner_scope, "domain_id": row["domain_id"], "source_kind": row["source_kind"],
                    "source_id": row["source_id"], "source_version": int(row["source_version"]),
                    "source_hash": row["content_hash"], "index_id": snapshot["index_id"],
                    "index_generation": int(snapshot["index_generation"]),
                    "index_version": int(snapshot["index_version"]),
                    "chunk_id": row["chunk_id"],
                    "chunk_hash": chunk["text_hash"], "source_span": json.loads(row["span_json"]),
                    "parser_version": row["parser_policy_id"],
                    "chunk_policy_version": str(metadata.get("chunk_policy_version", "chunk-policy-v1")),
                    "content_preview": {"text": preview_text, "redacted": True,
                                        "truncated": bool(chunk["normalized_text"]),
                                        "preview_hash": preview_hash},
                    "raw_fact_identity": raw_fact, "memory_tree_identity": memory_tree,
                    "authority": {"authority_kind": ("raw_immutable_operation_log" if raw_fact else
                                                       "rebuildable_memory_tree_abstraction" if memory_tree else
                                                       "immutable_source_content"),
                                  "source_authority": "derived" if memory_tree else "authoritative", "current_permission": "allowed",
                                  "tombstoned": False, "retention_state": retention,
                                  "exact_fact": raw_fact is not None, "abstraction": memory_tree is not None,
                                  "raw_record_required_for_exact_fact": raw_fact is not None},
                    "fingerprint": _hash([citation_id, row["content_hash"], chunk["text_hash"],
                                          row["span_json"], raw_fact, memory_tree])}
            if tx.total_changes != before_changes:
                raise RAGContractError("INTERNAL_ERROR", "API-258 read-only snapshot was mutated")
            tx.rollback()
            return response

    def _query_snapshots(self, tx, owner_scope, request):
        domains = request["domains"]
        domain_rows = tx.execute("SELECT domain_id FROM retrieval_domains WHERE deployment_id=? AND owner_scope=? "
                                 f"AND domain_id IN ({','.join('?' for _ in domains)}) AND status='active'",
                                 (self.store.deployment_id, owner_scope, *domains)).fetchall()
        if {row[0] for row in domain_rows} != set(domains):
            raise RAGContractError("FORBIDDEN", "requested domain set is not authorized")
        snapshots = []
        for domain in domains:
            row = tx.execute("SELECT * FROM retrieval_indexes WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
                             "AND active=1 AND status='ready' ORDER BY generation DESC LIMIT 1",
                             (self.store.deployment_id, owner_scope, domain)).fetchone()
            if row is None:
                raise RAGContractError("DEPENDENCY_UNAVAILABLE", "fixed ready index snapshot is unavailable")
            snapshots.append({"domain_id": domain, "index_id": row["index_id"],
                "index_generation": int(row["generation"]), "index_version": int(row["version"]),
                "source_watermark": int(row["source_watermark"]),
                "embedding_fingerprint": row["embedding_fingerprint"]})
        return snapshots

    def _execute_new(self, tx: sqlite3.Connection, principal_id: str, owner_scope: str,
                     request: dict[str, Any], request_hash: str, *, prepared=None) -> dict[str, Any]:
        snapshots = self._query_snapshots(tx, owner_scope, request)
        try:
            authorized = self.security.authorize_query(
                tx, principal_id=principal_id, owner_scope=owner_scope, request=request,
                index_ids=tuple(item["index_id"] for item in snapshots))
        except SecurityError as exc:
            raise RAGContractError("POLICY_DENIED", "retrieval security authority denied") from exc
        if prepared is not None and snapshots != prepared['snapshots']:
            raise RAGContractError('DEPENDENCY_UNAVAILABLE',
                'retrieval generation changed during query embedding preparation')
        if prepared is not None and time.monotonic() >= prepared['deadline']:
            raise RAGContractError('DEPENDENCY_UNAVAILABLE', 'retrieval query deadline expired before commit')
        if authorized.mode == "exact_metadata" and request["query_intent"] != "exact_tool_log":
            raise RAGContractError("FORBIDDEN", "exact metadata authority does not match query intent")
        if authorized.mode == "degraded_full_text" and request["allow_degraded_full_text"] is not True:
            raise RAGContractError("FORBIDDEN", "degraded authority requires explicit caller consent")
        if request["query_intent"] == "exact_tool_log":
            return self._exact_tool_log(tx, principal_id, owner_scope, request, request_hash, snapshots)
        if authorized.mode in {"vector", "hybrid", "tree_navigation"}:
            if self.ready_query is None:
                if request["query_intent"] == "semantic" and request["allow_degraded_full_text"]:
                    try:
                        degraded = self.security.authorize_degraded_query(
                            tx, principal_id=principal_id, owner_scope=owner_scope,
                            request=request, index_ids=tuple(item["index_id"] for item in snapshots))
                    except SecurityError as exc:
                        raise RAGContractError("DEPENDENCY_UNAVAILABLE",
                                               "ready query dependency is unavailable") from exc
                    if degraded.mode == "degraded_full_text":
                        return self._degraded_query(tx, principal_id, owner_scope,
                                                    request, request_hash, snapshots)
                raise RAGContractError("DEPENDENCY_UNAVAILABLE",
                                       "ready query execution port is not composed")
            result = self.ready_query.execute_ready(
                tx, principal_id=principal_id, owner_scope=owner_scope,
                authorized=authorized, request=request, snapshots=tuple(snapshots),
                **({'prepared_vectors': prepared['vectors'], 'deadline': prepared['deadline']}
                    if prepared is not None else {}))
            if type(result) is not RAGReadyExecutionResult or result.mode != authorized.mode:
                raise RAGContractError("DEPENDENCY_UNAVAILABLE",
                                       "ready query execution escaped its authorized mode")
            if prepared is not None and time.monotonic() >= prepared['deadline']:
                raise RAGContractError('DEPENDENCY_UNAVAILABLE', 'retrieval query deadline expired before commit')
            return self._commit_result(
                tx, principal_id, owner_scope, request, request_hash, snapshots,
                list(result.hits)[:request["top_k"]], result.mode,
                list(result.degraded_reasons), result.truncated)
        if authorized.mode == "degraded_full_text":
            return self._degraded_query(tx, principal_id, owner_scope, request, request_hash, snapshots)
        raise RAGContractError("DEPENDENCY_UNAVAILABLE", "query mode is not composed")

    def _degraded_query(self, tx, principal_id, owner_scope, request, request_hash, snapshots):
        from src.adapters.sqlite.rag_security import source_artifact_visible
        hits = []
        source_visibility = {}
        source_ids = request["metadata_filter"]["source_ids"]
        source_kinds = request["metadata_filter"]["source_kinds"]
        for snapshot in snapshots:
            rows = tx.execute("SELECT c.*,s.content_hash,s.status source_status,s.source_kind,s.visible_watermark,"
                              "i.version index_version FROM retrieval_chunks c JOIN retrieval_sources s ON "
                              "s.deployment_id=c.deployment_id AND s.owner_scope=c.owner_scope AND s.domain_id=c.domain_id "
                              "AND s.source_id=c.source_id JOIN retrieval_indexes i ON i.deployment_id=c.deployment_id "
                              "AND i.owner_scope=c.owner_scope AND i.domain_id=c.domain_id AND i.index_id=c.index_id "
                              "AND i.generation=c.generation WHERE c.deployment_id=? AND c.owner_scope=? AND c.domain_id=? "
                              "AND c.index_id=? AND c.generation=? AND c.status='active' AND s.status='active' "
                              "AND s.source_version=c.source_version AND s.visible_watermark=c.source_version "
                              "AND instr(lower(c.normalized_text),lower(?))>0 ORDER BY c.source_id,c.ordinal,c.chunk_id",
                              (self.store.deployment_id, owner_scope, snapshot["domain_id"], snapshot["index_id"],
                               snapshot["index_generation"], request["query_text"]))
            selected = 0
            for row in rows:
                if row['source_id'] not in source_visibility:
                    source_visibility[row['source_id']] = source_artifact_visible(
                        tx, self.store.deployment_id, owner_scope, row['source_id'])
                if not source_visibility[row['source_id']]: continue
                if source_ids and row["source_id"] not in source_ids:
                    continue
                if source_kinds and row["source_kind"] not in source_kinds:
                    continue
                hits.append(self._chunk_hit(row, snapshot, len(hits) + 1, request["request_id"]))
                selected += 1
                if selected >= request['per_domain_limit']: break
        return self._commit_result(tx, principal_id, owner_scope, request, request_hash, snapshots,
                                   hits[:request["top_k"]], "degraded_full_text",
                                   ["EXPLICIT_DEGRADED_FULL_TEXT"], len(hits) > request["top_k"])

    def _exact_tool_log(self, tx, principal_id, owner_scope, request, request_hash, snapshots):
        operation_id = request["metadata_filter"]["operation_id"]
        if not operation_id:
            raise RAGContractError("VALIDATION_ERROR", "exact_tool_log requires operation_id")
        hits = []
        for snapshot in snapshots:
            origins = self.trusted_origin.origins_in_transaction(
                tx, deployment_id=self.store.deployment_id, owner_scope=owner_scope,
                domain_id=snapshot["domain_id"], operation_id=operation_id)
            rows = tx.execute("SELECT s.source_id,s.source_version,s.content_hash,s.source_ref,c.chunk_id,c.text_hash,"
                              "c.span_json,c.normalized_text FROM retrieval_sources s JOIN retrieval_chunks c ON "
                              "c.deployment_id=s.deployment_id AND c.owner_scope=s.owner_scope "
                              "AND c.domain_id=s.domain_id AND c.source_id=s.source_id "
                              "AND c.source_version=s.source_version AND c.index_id=? AND c.generation=? "
                              "WHERE s.deployment_id=? AND s.owner_scope=? AND s.domain_id=? "
                              "AND s.source_kind='tool_log' AND s.source_ref LIKE ? AND s.status='active' "
                              "AND c.status='active' ORDER BY c.ordinal,c.chunk_id LIMIT ?",
                              (snapshot["index_id"], snapshot["index_generation"], self.store.deployment_id,
                               owner_scope, snapshot["domain_id"], operation_id + "#%",
                               request["per_domain_limit"])).fetchall()
            for row in rows:
                for origin in origins:
                    if row["source_ref"] != operation_id + "#" + origin["event_id"]:
                        continue
                    span = json.loads(row["span_json"])
                    citation_id = "citation-" + _hash([
                        request["request_id"], origin["event_id"], row["chunk_id"]])[:40]
                    hit = self._base_hit(row, snapshot, len(hits) + 1, citation_id, span)
                    hit.update({"result_kind": "raw_tool_log", "raw_fact": {
                        "operation_id": operation_id, "event_type": origin["event_type"],
                        "correlation_id": origin["correlation_id"], "tool_id": origin["tool_id"],
                        "event_sequence": int(origin["event_sequence"]),
                        "record_hash": origin["record_hash"]}, "explanation": {
                        "retrieval_mode": "exact_metadata", "authority_kind": "raw_authoritative_fact",
                        "matched_fields": ["operation_id"], "exact_match": True, "stale": False,
                        "redaction_applied": True, "summary_navigation": False,
                        "reason_codes": ["EXACT_OPERATION_ID"]}})
                    hits.append(hit)
        return self._commit_result(tx, principal_id, owner_scope, request, request_hash, snapshots,
                                   hits[:request["top_k"]], "exact_metadata", [], len(hits) > request["top_k"])

    def _base_hit(self, row, snapshot, rank, citation_id, span):
        return {"rank": rank, "domain_id": snapshot["domain_id"], "index_id": snapshot["index_id"],
            "index_generation": snapshot["index_generation"], "index_version": snapshot["index_version"],
            "source_id": row["source_id"], "source_version": int(row["source_version"]),
            "source_hash": row["content_hash"], "chunk_id": row["chunk_id"], "chunk_hash": row["text_hash"],
            "source_span": span, "vector_score": None, "lexical_score": 1.0, "fusion_score": 1.0,
            "redacted_preview": row["normalized_text"][:4000], "citation_refs": [{"citation_id": citation_id,
                "source_id": row["source_id"], "source_version": int(row["source_version"]),
                "content_hash": row["content_hash"], "chunk_id": row["chunk_id"],
                "chunk_hash": row["text_hash"], "span": span}], "memory_tree": None}

    def _chunk_hit(self, row, snapshot, rank, request_id):
        span = json.loads(row["span_json"])
        citation_id = "citation-" + _hash([request_id, row["source_id"], row["source_version"], row["chunk_id"], span])[:40]
        hit = self._base_hit(row, snapshot, rank, citation_id, span)
        hit.update({"result_kind": "source_chunk", "raw_fact": None, "explanation": {
            "retrieval_mode": "degraded_full_text", "authority_kind": "immutable_source_content",
            "matched_fields": ["content"], "exact_match": False, "stale": False,
            "redaction_applied": True, "summary_navigation": False, "reason_codes": ["LEXICAL_FUSION"]}})
        return hit

    def _commit_result(self, tx, principal_id, owner_scope, request, request_hash,
                       snapshots, hits, mode, degraded_reasons, truncated):
        from src.adapters.sqlite.rag_security import source_artifact_visible
        visible = {}
        selected_hits = []
        for hit in hits:
            source_id = hit['source_id']
            if source_id not in visible:
                visible[source_id] = source_artifact_visible(tx, self.store.deployment_id, owner_scope, source_id)
            if visible[source_id]: selected_hits.append({**hit, 'rank': len(selected_hits) + 1})
        hits = selected_hits
        query_id = "query-" + _hash([self.store.deployment_id, owner_scope, principal_id, request["request_id"]])[:40]
        fingerprint = _hash([query_id, snapshots, hits, mode, degraded_reasons, truncated])
        state = "degraded" if mode == "degraded_full_text" else "succeeded"
        data = {"kind": "retrieval_query_result", "query_id": query_id, "version": 1, "state": state,
                "deployment_id": self.store.deployment_id, "owner_scope": owner_scope,
                "requested_domains": request["domains"], "index_snapshots": snapshots, "mode": mode,
                "hits": hits, "domain_counts": [{"domain_id": domain, "count": sum(1 for h in hits if h["domain_id"] == domain)} for domain in request["domains"]],
                "degraded_reasons": degraded_reasons, "truncated": truncated, "fingerprint": fingerprint}
        response = {"contract_version": "1.0", "request_id": request["request_id"], "data": data}
        validate_api256_response(response, request["request_id"])
        now = _now()
        tx.execute("INSERT INTO retrieval_queries(deployment_id,owner_scope,query_id,domain_set_hash,"
                   "index_snapshot_json,request_hash,mode,status,result_fingerprint,created_at,completed_at) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (self.store.deployment_id, owner_scope, query_id, _hash(request["domains"]),
                    canonical_json(snapshots), request_hash, mode, state, fingerprint, now, now))
        for hit in hits:
            citation = hit["citation_refs"][0]
            tx.execute("INSERT INTO retrieval_citations(deployment_id,owner_scope,query_id,rank,"
                       "citation_id,domain_id,source_id,source_version,chunk_id,content_hash,span_json,created_at) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (self.store.deployment_id, owner_scope, query_id, hit["rank"], citation["citation_id"],
                        hit["domain_id"], hit["source_id"], hit["source_version"], hit["chunk_id"],
                        hit["source_hash"], canonical_json(hit["source_span"]), now))
        stream = "retrieval-query:" + query_id
        seq = int(tx.execute("SELECT COALESCE(MAX(stream_seq),0)+1 FROM retrieval_events WHERE stream_id=?",
                             (stream,)).fetchone()[0])
        event_public = {"query_id": query_id, "state": state, "mode": mode,
                        "citation_count": len(hits), "fingerprint": fingerprint}
        tx.execute("INSERT INTO retrieval_events(stream_id,stream_seq,deployment_id,owner_scope,correlation_id,event_type,event_version,public_json,occurred_at) VALUES(?,?,?,?,?,?,?,?,?)",
                   (stream, seq, self.store.deployment_id, owner_scope, request["request_id"],
                    "retrieval.query.completed", 1, canonical_json(event_public), now))
        checkpoint = {"kind": "query_checkpoint", "query_id": query_id, "event_stream": stream,
                      "event_sequence": seq, "citation_count": len(hits), "result_fingerprint": fingerprint}
        projection = {"kind": "query", "query_id": query_id, "state": state, "mode": mode,
                      "citation_count": len(hits), "fingerprint": fingerprint}
        tx.execute("INSERT INTO retrieval_projections VALUES(?,?,?,?,?,?,?)",
                   (self.store.deployment_id, owner_scope, "query_checkpoint", query_id, 1,
                    canonical_json(checkpoint), now))
        tx.execute("INSERT INTO retrieval_projections VALUES(?,?,?,?,?,?,?)",
                   (self.store.deployment_id, owner_scope, "query", query_id, 1,
                    canonical_json(projection), now))
        return response


def build_api256_adapter(store, ready_query: RAGReadyQueryExecutionPort | None = None):
    from src.application.shared.rag_transaction import API256Adapter
    return API256Adapter(SQLiteRAGQueryTransaction(store, ready_query=ready_query))


def build_api258_citation_adapter(store):
    from src.application.shared.rag_transaction import API258CitationAdapter
    return API258CitationAdapter(SQLiteRAGQueryTransaction(store))
