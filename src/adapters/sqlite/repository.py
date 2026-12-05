"""Transaction-aware SQLite implementation of CMP-11 repositories and event ports."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid
from typing import Any

from migrations.runner import MIGRATIONS

from src.application.storage.commands import StorageResult, StorageResultKind
from src.domain.storage import (
    ArtifactProjection,
    ArtifactRecord,
    ArtifactState,
    MemoryTreeProjection,
    OwnerScope,
    ProjectionCursor,
    StorageConflict,
    StorageEvent,
    StorageIdempotency,
    StorageIdentity,
    StorageValidationError,
    RawToolLogFact,
    RetrievalChunk,
    RetrievalCitation,
    RetrievalDomain,
    RetrievalEmbedding,
    RetrievalIndex,
    RetrievalIdempotencyRecord,
    RetrievalIndexState,
    RetrievalNamespace,
    RetrievalPublicProjection,
    RetrievalQueryAudit,
    RetrievalSource,
    RetrievalSourceState,
    RetrievalStorageEvent,
    SourceSpan,
    exact_time,
    StructuredOutputRecord,
    OutputState,
)


def _utc_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _result_json(result: StorageResult) -> str:
    payload = {
        "kind": result.kind.value,
        "resource_id": result.resource_id,
        "version": result.version,
        "activation_epoch": result.activation_epoch,
        "fencing_token": result.fencing_token,
        "state": result.state,
        "attributes": [list(item) for item in result.attributes],
        "event_ids": list(result.event_ids),
        "replayed": False,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _result(value: str) -> StorageResult:
    raw: Any = json.loads(value)
    if type(raw) is not dict:
        raise StorageValidationError("stored result must be a closed object")
    return StorageResult(
        StorageResultKind(raw["kind"]), raw["resource_id"], raw["version"],
        raw["activation_epoch"], raw["fencing_token"], raw["state"],
        tuple(tuple(item) for item in raw["attributes"]),
        tuple(raw["event_ids"]), False,
    )


def _classification_json(value) -> str:
    from src.domain.storage.retrieval import retrieval_classification_mapping
    return json.dumps(retrieval_classification_mapping(value), ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"), allow_nan=False)


def _classification(value: str):
    from src.domain.storage.retrieval import retrieval_classification_from_mapping
    return retrieval_classification_from_mapping(json.loads(value))


def _pairs_json(value: tuple[tuple[str, str | int | bool], ...]) -> str:
    return json.dumps(dict(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _pairs(value: str) -> tuple[tuple[str, str | int | bool], ...]:
    raw: Any = json.loads(value)
    if type(raw) is not dict or any(type(item) not in {str, int, bool} for item in raw.values()):
        raise StorageValidationError("stored metadata must be a closed scalar object")
    return tuple(sorted(raw.items()))


def _knowledge_data(value: str) -> dict:
    """KB algorithm provenance is structured; other storage metadata stays closed."""
    raw = json.loads(value)
    if type(raw) is not dict:
        raise StorageValidationError('stored knowledge metadata must be an object')
    for key,item in raw.items():
        if key in {'salience','navigation_weight'}:
            if type(item) not in {int,float} or not 0<=item<=1:
                raise StorageValidationError('stored knowledge weight must be finite and normalized')
        elif key in {'salience_provenance','edge_refinement'}:
            if type(item) is not dict:
                raise StorageValidationError('stored knowledge provenance must be an object')
        elif type(item) not in {str,int,bool}:
            raise StorageValidationError('stored knowledge structural metadata must remain scalar')
    return raw


def _ordered_pairs_json(value: tuple[tuple[str, str | int | bool], ...]) -> str:
    return json.dumps([list(item) for item in value], ensure_ascii=False,
                      separators=(",", ":"))


def _ordered_pairs(value: str) -> tuple[tuple[str, str | int | bool], ...]:
    raw: Any = json.loads(value)
    if (type(raw) is not list
            or any(type(item) is not list or len(item) != 2
                   or type(item[0]) is not str
                   or type(item[1]) not in {str, int, bool} for item in raw)):
        raise StorageValidationError("stored ordered response must be closed")
    result = tuple((item[0], item[1]) for item in raw)
    if len({item[0] for item in result}) != len(result):
        raise StorageValidationError("stored ordered response keys must be unique")
    return result


def _span_json(span: SourceSpan) -> str:
    return json.dumps({"kind": span.kind, "encoding": span.encoding,
                       "start": span.start, "end_exclusive": span.end_exclusive,
                       "span_hash": span.span_hash}, sort_keys=True, separators=(",", ":"))


def _span(value: str) -> SourceSpan:
    raw: Any = json.loads(value)
    if type(raw) is not dict or set(raw) != {"kind", "encoding", "start", "end_exclusive", "span_hash"}:
        raise StorageValidationError("stored source span must be closed")
    return SourceSpan(raw["kind"], raw["encoding"], raw["start"],
                      raw["end_exclusive"], raw["span_hash"])


class SQLiteStorageTransaction:
    def __init__(self, database_path: Path, *, connection: sqlite3.Connection | None = None) -> None:
        self._database_path = database_path
        self._connection: sqlite3.Connection | None = None
        self._committed = False
        self._bound_connection = connection
        self._savepoint = "storage_" + uuid.uuid4().hex

    def __enter__(self) -> SQLiteStorageTransaction:
        if self._bound_connection is not None:
            if not self._bound_connection.in_transaction:
                raise StorageConflict("Bound storage owner requires an active outer transaction")
            self._connection = self._bound_connection
            self._connection.execute("SAVEPOINT " + self._savepoint)
            self._committed = False
            return self
        connection = sqlite3.connect(self._database_path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute("BEGIN IMMEDIATE")
        self._connection = connection
        self._committed = False
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        assert self._connection is not None
        if self._bound_connection is not None:
            if exc_type is not None or not self._committed:
                self._connection.execute("ROLLBACK TO " + self._savepoint)
            self._connection.execute("RELEASE " + self._savepoint)
            self._connection = None
            return False
        try:
            if not self._committed:
                self._connection.rollback()
        finally:
            self._connection.close()
            self._connection = None
        return False

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("storage transaction is not active")
        return self._connection

    @staticmethod
    def _facts(record: ArtifactRecord) -> str:
        return json.dumps({
            "deployment_id": record.identity.deployment_id,
            "activation_epoch": record.activation_epoch,
            "fencing_token": record.fencing_token,
            "transform": record.transform,
            "updated_at": _utc_text(record.updated_at),
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def artifact(self, *, artifact_id: str, deployment_id: str,
                 owner_scope: OwnerScope) -> ArtifactRecord | None:
        row = self.connection.execute(
            "SELECT a.*,w.reservation_id,w.fencing_token,w.policy_version,w.completed_at,"
            "m.producer,m.parent_ref,m.transform,m.retention "
            "FROM artifacts a JOIN artifact_writes w ON w.artifact_id=a.artifact_id "
            "JOIN artifact_metadata m ON m.artifact_id=a.artifact_id "
            "WHERE a.artifact_id=? AND a.owner_scope=?",
            (artifact_id, owner_scope.value),
        ).fetchone()
        if row is None:
            return None
        facts = json.loads(row["transform"])
        if facts.get("deployment_id") != deployment_id:
            return None
        identity = StorageIdentity(deployment_id, owner_scope,
                                   f"stored:{artifact_id}", artifact_id)
        return ArtifactRecord(
            identity, artifact_id, row["reservation_id"], int(row["version"]),
            int(facts["activation_epoch"]), int(facts["fencing_token"]),
            ArtifactState(row["status"]), row["blob_hash"], int(row["size"]),
            row["media_type"], row["display_name"], row["producer"],
            row["parent_ref"], facts.get("transform"), row["retention"],
            _time(row["created_at"]), _time(facts["updated_at"]),
        )

    def save_artifact(self, record: ArtifactRecord) -> None:
        existing = self.connection.execute(
            "SELECT version FROM artifacts WHERE artifact_id=?", (record.artifact_id,)
        ).fetchone()
        if existing is not None and int(existing[0]) not in {record.version, record.version - 1}:
            raise StorageConflict()
        self.connection.execute(
            "INSERT INTO artifacts(artifact_id,owner_scope,version,status,blob_hash,size,media_type,display_name,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(artifact_id) DO UPDATE SET "
            "version=excluded.version,status=excluded.status,blob_hash=excluded.blob_hash,"
            "size=excluded.size,media_type=excluded.media_type,display_name=excluded.display_name",
            (record.artifact_id, record.identity.owner_scope.value, record.version,
             record.state.value, record.blob_hash, record.size, record.media_type,
             record.display_name, _utc_text(record.created_at)),
        )
        completed = _utc_text(record.updated_at) if record.state is not ArtifactState.STAGING else None
        self.connection.execute(
            "INSERT INTO artifact_writes(reservation_id,artifact_id,owner_scope,status,fencing_token,policy_version,"
            "expected_bytes,actual_bytes,created_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(reservation_id) DO UPDATE SET artifact_id=excluded.artifact_id,status=excluded.status,"
            "fencing_token=excluded.fencing_token,policy_version=excluded.policy_version,"
            "actual_bytes=excluded.actual_bytes,completed_at=excluded.completed_at",
            (record.reservation_id, record.artifact_id, record.identity.owner_scope.value,
             record.state.value, record.fencing_token, record.activation_epoch,
             record.size, record.size if record.state is ArtifactState.COMMITTED else None,
             _utc_text(record.created_at), completed),
        )
        self.connection.execute(
            "INSERT INTO artifact_metadata(artifact_id,producer,parent_ref,transform,retention) VALUES(?,?,?,?,?) "
            "ON CONFLICT(artifact_id) DO UPDATE SET producer=excluded.producer,parent_ref=excluded.parent_ref,"
            "transform=excluded.transform,retention=excluded.retention",
            (record.artifact_id, record.producer, record.parent_ref,
             self._facts(record), record.retention),
        )

    def _artifacts(self, deployment_id: str, owner_scope: OwnerScope,
                   statuses: tuple[str, ...], limit: int) -> tuple[ArtifactRecord, ...]:
        placeholders = ",".join("?" for _ in statuses)
        rows = self.connection.execute(
            f"SELECT artifact_id FROM artifacts WHERE owner_scope=? AND status IN ({placeholders}) "
            "ORDER BY created_at,artifact_id LIMIT ?",
            (owner_scope.value, *statuses, limit),
        ).fetchall()
        records = [self.artifact(artifact_id=row[0], deployment_id=deployment_id,
                                 owner_scope=owner_scope) for row in rows]
        return tuple(record for record in records if record is not None)

    def recovery_candidates(self, *, deployment_id: str, owner_scope: OwnerScope,
                            limit: int) -> tuple[ArtifactRecord, ...]:
        return self._artifacts(deployment_id, owner_scope, ("staging", "deleting"), limit)

    def artifacts_for_rebuild(self, *, deployment_id: str, owner_scope: OwnerScope,
                              limit: int) -> tuple[ArtifactRecord, ...]:
        return self._artifacts(deployment_id, owner_scope,
                               tuple(state.value for state in ArtifactState), limit)

    def output(self, *, output_id: str, deployment_id: str,
               owner_scope: OwnerScope) -> StructuredOutputRecord | None:
        row = self.connection.execute(
            "SELECT * FROM output_validations WHERE output_id=? AND owner_scope=?",
            (output_id, owner_scope.value),
        ).fetchone()
        if row is None:
            return None
        receipt = json.loads(row["validation_receipt_json"])
        if receipt.get("deployment_id") != deployment_id:
            return None
        identity = StorageIdentity(deployment_id, owner_scope,
                                   f"stored:{output_id}", output_id)
        return StructuredOutputRecord(
            identity, output_id, row["operation_id"], int(receipt["version"]),
            int(receipt["activation_epoch"]), int(receipt["fencing_token"]),
            OutputState(str(row["status"]).lower()), row["pre_payload_json"],
            row["post_payload_json"], row["pre_typed_hash"], row["post_typed_hash"],
            _time(row["created_at"]), _time(row["polished_at"]) if row["polished_at"] else None,
        )

    def save_output(self, output: StructuredOutputRecord) -> None:
        now = _utc_text(output.polished_at or output.created_at)
        self.connection.execute(
            "INSERT INTO operations(handle_id,owner_scope,kind,status,status_url,result_json,error_json,"
            "conversation_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(handle_id) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at",
            (output.operation_id, output.identity.owner_scope.value, "output-polishing",
             output.state.value, f"/api/operations/{output.operation_id}", None, None,
             None, _utc_text(output.created_at), now),
        )
        validation_receipt = json.dumps({
            "deployment_id": output.identity.deployment_id,
            "version": output.version,
            "activation_epoch": output.activation_epoch,
            "fencing_token": output.fencing_token,
            "pre_typed_hash": output.pre_typed_hash,
        }, sort_keys=True, separators=(",", ":"))
        polish_receipt = None if output.state is OutputState.VALIDATED else json.dumps({
            "pre_typed_hash": output.pre_typed_hash,
            "post_typed_hash": output.post_typed_hash,
            "structured_facts_preserved": output.pre_typed_hash == output.post_typed_hash,
        }, sort_keys=True, separators=(",", ":"))
        self.connection.execute(
            "INSERT INTO output_validations(output_id,operation_id,owner_scope,status,pre_payload_json,"
            "post_payload_json,validation_receipt_json,polish_receipt_json,pre_typed_hash,post_typed_hash,"
            "created_at,polished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(output_id) DO UPDATE SET status=excluded.status,post_payload_json=excluded.post_payload_json,"
            "validation_receipt_json=excluded.validation_receipt_json,polish_receipt_json=excluded.polish_receipt_json,"
            "post_typed_hash=excluded.post_typed_hash,polished_at=excluded.polished_at",
            (output.output_id, output.operation_id, output.identity.owner_scope.value,
             output.state.value.upper(), output.pre_payload_json, output.post_payload_json,
             validation_receipt, polish_receipt, output.pre_typed_hash,
             output.post_typed_hash, _utc_text(output.created_at),
             _utc_text(output.polished_at) if output.polished_at else None),
        )

    def save_projection(self, projection: ArtifactProjection) -> None:
        self.connection.execute(
            "INSERT INTO artifact_projection(artifact_id,owner_scope,version,status,blob_hash,size,media_type,"
            "display_name,created_at,producer,parent_ref,transform,retention,source_event_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(artifact_id) DO UPDATE SET "
            "version=excluded.version,status=excluded.status,blob_hash=excluded.blob_hash,size=excluded.size,"
            "media_type=excluded.media_type,display_name=excluded.display_name,producer=excluded.producer,"
            "retention=excluded.retention,source_event_id=excluded.source_event_id",
            (projection.artifact_id, projection.owner_scope.value, projection.version,
             projection.state.value, projection.blob_hash, projection.size,
             projection.media_type, projection.display_name,
             _utc_text(projection.created_at),
             projection.producer, None, None, projection.retention,
             str(projection.source_event_id)),
        )

    def save_cursor(self, cursor: ProjectionCursor) -> None:
        self.connection.execute(
            "INSERT INTO projection_target_state(projection_id,target_stream_id,source_count,cursor_hash,"
            "watermark_event_id,watermark_stream_seq,public_row_hash,rebuilt_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(projection_id,target_stream_id) DO UPDATE SET source_count=excluded.source_count,"
            "cursor_hash=excluded.cursor_hash,watermark_event_id=excluded.watermark_event_id,"
            "watermark_stream_seq=excluded.watermark_stream_seq,public_row_hash=excluded.public_row_hash,"
            "rebuilt_at=excluded.rebuilt_at",
            (cursor.projection_id, cursor.target_stream_id, cursor.source_count,
             cursor.cursor_hash, str(cursor.watermark_event_id), cursor.watermark_stream_seq,
             cursor.public_row_hash, _utc_text(cursor.rebuilt_at)),
        )

    def artifact_event_fact(self, *, artifact_id: str) -> tuple[int, int]:
        row = self.connection.execute(
            "SELECT event_id,stream_seq FROM domain_events WHERE stream_id=? "
            "ORDER BY stream_seq DESC LIMIT 1", (f"storage:{artifact_id}",)
        ).fetchone()
        if row is None:
            raise StorageConflict("Artifact has no authoritative event")
        return int(row[0]), int(row[1])

    def events_for_replay(self, *, owner_scope: OwnerScope, after_event_id: int,
                          limit: int) -> tuple[StorageEvent, ...]:
        rows = self.connection.execute(
            "SELECT * FROM domain_events WHERE CAST(event_id AS INTEGER)>? "
            "ORDER BY CAST(event_id AS INTEGER) LIMIT ?",
            (after_event_id, limit),
        ).fetchall()
        events: list[StorageEvent] = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            if payload.get("owner_scope") != owner_scope.value:
                continue
            events.append(StorageEvent(
                int(row["event_id"]), row["stream_id"], int(row["stream_seq"]),
                row["event_type"], row["correlation_id"], payload.get("causation_id"),
                row["actor_id"], owner_scope, _time(row["occurred_at"]),
                int(payload["version"]), int(payload["activation_epoch"]),
                int(payload["fencing_token"]),
                tuple(tuple(item) for item in payload["attributes"]),
            ))
        return tuple(events)

    def idempotency(self, *, principal_id: str, key: str) -> StorageIdempotency | None:
        row = self.connection.execute(
            "SELECT i.request_hash,o.owner_scope,o.result_json FROM idempotency i "
            "JOIN operations o ON o.handle_id=i.handle_id WHERE i.principal_id=? AND i.key=?",
            (principal_id, key),
        ).fetchone()
        if row is None:
            return None
        if row["result_json"] is None:
            raise StorageConflict("Idempotency record is incomplete")
        return StorageIdempotency(principal_id, key, OwnerScope(row["owner_scope"]),
                                  row["request_hash"], _result(row["result_json"]))

    def save_idempotency(self, record: StorageIdempotency) -> None:
        handle_hash = hashlib.sha256(
            f"{record.principal_id}\0{record.key}".encode("utf-8")
        ).hexdigest()
        handle_id = f"storage-idem:{handle_hash}"
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.connection.execute(
            "INSERT INTO operations(handle_id,owner_scope,kind,status,status_url,result_json,error_json,"
            "conversation_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (handle_id, record.owner_scope.value, "storage-command", "completed",
             f"/api/operations/{handle_id}", _result_json(record.result), None, None, now, now),
        )
        self.connection.execute(
            "INSERT INTO idempotency(principal_id,key,request_hash,handle_id) VALUES(?,?,?,?)",
            (record.principal_id, record.key, record.request_hash, handle_id),
        )

    def next_event_identity(self, *, stream_id: str) -> tuple[int, int]:
        event_id = int(self.connection.execute(
            "SELECT COALESCE(MAX(CAST(event_id AS INTEGER)),0)+1 FROM domain_events"
        ).fetchone()[0])
        stream_seq = int(self.connection.execute(
            "SELECT COALESCE(MAX(stream_seq),0)+1 FROM domain_events WHERE stream_id=?",
            (stream_id,),
        ).fetchone()[0])
        return event_id, stream_seq

    def append_event(self, event: StorageEvent) -> None:
        payload = json.dumps({
            "owner_scope": event.owner_scope.value,
            "causation_id": event.causation_id,
            "version": event.version,
            "activation_epoch": event.activation_epoch,
            "fencing_token": event.fencing_token,
            "attributes": [list(item) for item in event.attributes],
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.connection.execute(
            "INSERT INTO domain_events(event_id,stream_id,stream_seq,event_type,schema_version,"
            "correlation_id,actor_id,occurred_at,payload_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (str(event.event_id), event.stream_id, event.stream_seq, event.event_type,
             "1", event.correlation_id, event.actor_id,
            _utc_text(event.occurred_at), payload),
        )

    def retrieval_domain(self, namespace: RetrievalNamespace) -> RetrievalDomain | None:
        row = self.connection.execute(
            "SELECT * FROM retrieval_domains WHERE deployment_id=? AND owner_scope=? AND domain_id=?",
            (namespace.deployment_id, namespace.owner_scope.value, namespace.domain_id),
        ).fetchone()
        if row is None:
            return None
        return RetrievalDomain(namespace, int(row["version"]), row["status"],
                               _pairs(row["policy_json"]), _time(row["created_at"]),
                               _time(row["updated_at"]))

    def save_retrieval_domain(self, domain: RetrievalDomain) -> None:
        current = self.connection.execute(
            "SELECT version FROM retrieval_domains WHERE deployment_id=? AND owner_scope=? AND domain_id=?",
            (domain.namespace.deployment_id, domain.namespace.owner_scope.value,
             domain.namespace.domain_id),
        ).fetchone()
        if current is not None and int(current[0]) not in {domain.version, domain.version - 1}:
            raise StorageConflict("Retrieval domain CAS failed")
        self.connection.execute(
            "INSERT INTO retrieval_domains(deployment_id,owner_scope,domain_id,version,status,policy_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(deployment_id,owner_scope,domain_id) DO UPDATE SET "
            "version=excluded.version,status=excluded.status,policy_json=excluded.policy_json,updated_at=excluded.updated_at",
            (domain.namespace.deployment_id, domain.namespace.owner_scope.value,
             domain.namespace.domain_id, domain.version, domain.status,
             _pairs_json(domain.policy), _utc_text(domain.created_at),
             _utc_text(domain.updated_at)),
        )

    def retrieval_source(self, *, namespace: RetrievalNamespace,
                         source_id: str) -> RetrievalSource | None:
        row = self.connection.execute(
            "SELECT s.*,v.parser_policy_id FROM retrieval_sources s "
            "JOIN retrieval_source_versions v ON v.deployment_id=s.deployment_id AND v.owner_scope=s.owner_scope "
            "AND v.domain_id=s.domain_id AND v.source_id=s.source_id AND v.source_version=s.source_version "
            "WHERE s.deployment_id=? AND s.owner_scope=? AND s.domain_id=? AND s.source_id=?",
            (namespace.deployment_id, namespace.owner_scope.value, namespace.domain_id, source_id),
        ).fetchone()
        if row is None:
            return None
        return RetrievalSource(namespace, row["source_id"], row["source_kind"], row["source_ref"],
                               int(row["source_version"]), row["content_hash"], int(row["byte_count"]),
                               row["mime"], RetrievalSourceState(row["status"]),
                               _classification(row["classification_json"]), int(row["visible_watermark"]),
                               int(row["version"]), row["parser_policy_id"],
                               _time(row["created_at"]), _time(row["updated_at"]))

    def save_retrieval_source(self, source: RetrievalSource,
                              expected_version: int | None) -> None:
        current = self.connection.execute(
            "SELECT version FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND source_id=?",
            (source.namespace.deployment_id, source.namespace.owner_scope.value,
             source.namespace.domain_id, source.source_id),
        ).fetchone()
        if ((current is None) != (expected_version is None)
                or current is not None and int(current[0]) != expected_version):
            raise StorageConflict("Retrieval source CAS failed")
        if ((current is None and source.version != 1)
                or current is not None and source.version != expected_version + 1):
            raise StorageConflict("Retrieval source version must advance exactly once")
        values = (source.namespace.deployment_id, source.namespace.owner_scope.value,
                  source.namespace.domain_id, source.source_id, source.source_kind,
                  source.source_ref, source.source_version, source.content_hash,
                  source.byte_count, source.mime, source.state.value,
                  _classification_json(source.classification), source.visible_watermark,
                  source.version, _utc_text(source.created_at), _utc_text(source.updated_at))
        if current is None:
            self.connection.execute(
                "INSERT INTO retrieval_sources(deployment_id,owner_scope,domain_id,source_id,source_kind,source_ref,"
                "source_version,content_hash,byte_count,mime,status,classification_json,visible_watermark,version,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
        else:
            updated = self.connection.execute(
                "UPDATE retrieval_sources SET source_kind=?,source_ref=?,source_version=?,content_hash=?,byte_count=?,"
                "mime=?,status=?,classification_json=?,visible_watermark=?,version=?,updated_at=? "
                "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND source_id=? AND version=?",
                (source.source_kind, source.source_ref, source.source_version, source.content_hash,
                 source.byte_count, source.mime, source.state.value, _classification_json(source.classification),
                 source.visible_watermark, source.version, _utc_text(source.updated_at),
                 source.namespace.deployment_id, source.namespace.owner_scope.value,
                 source.namespace.domain_id, source.source_id, expected_version),
            ).rowcount
            if updated != 1:
                raise StorageConflict("Retrieval source CAS failed")
        self.connection.execute(
            "INSERT INTO retrieval_source_versions(deployment_id,owner_scope,domain_id,source_id,source_version,"
            "content_hash,parser_policy_id,classification_json,created_at) VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(deployment_id,owner_scope,domain_id,source_id,source_version) DO UPDATE SET "
            "content_hash=excluded.content_hash,parser_policy_id=excluded.parser_policy_id,classification_json=excluded.classification_json",
            (source.namespace.deployment_id, source.namespace.owner_scope.value,
             source.namespace.domain_id, source.source_id, source.source_version,
             source.content_hash, source.parser_policy_id,
              _classification_json(source.classification), _utc_text(source.updated_at)),
        )
        if source.source_kind == "tool_log":
            self._bind_raw_tool_log(source)
        if current is not None:
            self.invalidate_memory_tree(
                namespace=source.namespace, source_id=source.source_id,
                reason="source_authority_changed", updated_at=source.updated_at,
                limit=10_000)

    def _native_tool_origins(self, namespace, operation_id):
        from src.adapters.sqlite.rag_transaction import SQLiteTrustedOriginAdapter
        from src.application.shared.trusted_origin import TrustedOriginError
        try:
            return SQLiteTrustedOriginAdapter.verified_origins_in_transaction(
                self.connection, deployment_id=namespace.deployment_id,
                owner_scope=namespace.owner_scope.value, domain_id=namespace.domain_id,
                operation_id=operation_id)
        except TrustedOriginError as exc:
            raise StorageConflict("Trusted raw origin is absent or unprovable") from exc

    def _bind_raw_tool_log(self, source: RetrievalSource) -> None:
        source_count = int(self.connection.execute(
            "SELECT COUNT(*) FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? "
            "AND domain_id=? AND source_kind='tool_log' AND source_ref=? "
            "AND status NOT IN ('tombstoned','deleted')",
            (source.namespace.deployment_id, source.namespace.owner_scope.value,
             source.namespace.domain_id, source.source_ref)).fetchone()[0])
        if source_count != 1:
            raise StorageConflict("Raw tool-log source binding is ambiguous")
        operation_id, separator, event_id = source.source_ref.partition('#')
        origins = self._native_tool_origins(source.namespace, operation_id)
        if separator and not any(item['event_id'] == event_id for item in origins):
            raise StorageConflict("Raw tool-log event is not an authoritative source")

    def retrieval_index(self, *, namespace: RetrievalNamespace, index_id: str,
                        generation: int) -> RetrievalIndex | None:
        row = self.connection.execute(
            "SELECT * FROM retrieval_indexes WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
            "AND index_id=? AND generation=?",
            (namespace.deployment_id, namespace.owner_scope.value, namespace.domain_id,
             index_id, generation),
        ).fetchone()
        if row is None:
            return None
        return RetrievalIndex(namespace, row["index_id"], int(row["generation"]),
                              RetrievalIndexState(row["status"]), bool(row["active"]),
                              row["embedding_fingerprint"], int(row["dimensions"]),
                              row["index_policy_id"], int(row["source_watermark"]),
                              int(row["version"]), int(row["activation_epoch"]),
                              _time(row["created_at"]), _time(row["updated_at"]))

    def save_retrieval_index(self, index: RetrievalIndex,
                             expected_version: int | None) -> None:
        key = (index.namespace.deployment_id, index.namespace.owner_scope.value,
               index.namespace.domain_id, index.index_id, index.generation)
        current = self.connection.execute(
            "SELECT version FROM retrieval_indexes WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
            "AND index_id=? AND generation=?", key).fetchone()
        if ((current is None) != (expected_version is None)
                or current is not None and int(current[0]) != expected_version):
            raise StorageConflict("Retrieval index CAS failed")
        if ((current is None and index.version != 1)
                or current is not None and index.version != expected_version + 1):
            raise StorageConflict("Retrieval index version must advance exactly once")
        if index.active:
            other = self.connection.execute(
                "SELECT 1 FROM retrieval_indexes WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
                "AND active=1 AND NOT(index_id=? AND generation=?) LIMIT 1", key).fetchone()
            if other is not None:
                raise StorageConflict("Prior active generation must be retired by exact CAS first")
        if current is None:
            self.connection.execute(
                "INSERT INTO retrieval_indexes(deployment_id,owner_scope,domain_id,index_id,generation,status,active,"
                "embedding_fingerprint,dimensions,index_policy_id,source_watermark,version,activation_epoch,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*key, index.state.value, int(index.active), index.embedding_fingerprint,
                 index.dimensions, index.index_policy_id, index.source_watermark,
                 index.version, index.activation_epoch, _utc_text(index.created_at),
                 _utc_text(index.updated_at)))
        else:
            changed = self.connection.execute(
                "UPDATE retrieval_indexes SET status=?,active=?,embedding_fingerprint=?,dimensions=?,index_policy_id=?,"
                "source_watermark=?,version=?,activation_epoch=?,updated_at=? WHERE deployment_id=? AND owner_scope=? "
                "AND domain_id=? AND index_id=? AND generation=? AND version=?",
                (index.state.value, int(index.active), index.embedding_fingerprint,
                 index.dimensions, index.index_policy_id, index.source_watermark,
                 index.version, index.activation_epoch, _utc_text(index.updated_at),
                 *key, expected_version),
            ).rowcount
            if changed != 1:
                raise StorageConflict("Retrieval index CAS failed")

    def save_retrieval_chunk(self, chunk: RetrievalChunk) -> None:
        index = self.retrieval_index(namespace=chunk.namespace, index_id=chunk.index_id,
                                     generation=chunk.generation)
        source = self.retrieval_source(namespace=chunk.namespace, source_id=chunk.source_id)
        if index is None or source is None or source.source_version != chunk.source_version:
            raise StorageConflict("Chunk source or generation does not match")
        prior = self.connection.execute(
            "SELECT source_id,source_version,ordinal,text_hash,span_json,metadata_json,status,normalized_text "
            "FROM retrieval_chunks WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND index_id=? "
            "AND generation=? AND chunk_id=?",
            (chunk.namespace.deployment_id, chunk.namespace.owner_scope.value,
             chunk.namespace.domain_id, chunk.index_id, chunk.generation, chunk.chunk_id)).fetchone()
        expected = (chunk.source_id, chunk.source_version, chunk.ordinal, chunk.text_hash,
                    _span_json(chunk.span), _pairs_json(chunk.metadata), chunk.status,
                    chunk.normalized_text)
        if prior is not None and tuple(prior) != expected:
            raise StorageConflict("Chunk identity was reused for changed content")
        self.connection.execute(
            "INSERT INTO retrieval_chunks(deployment_id,owner_scope,domain_id,index_id,generation,chunk_id,source_id,"
            "source_version,ordinal,text_hash,token_count,span_json,metadata_json,status,normalized_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(deployment_id,owner_scope,domain_id,index_id,generation,chunk_id) "
            "DO UPDATE SET text_hash=excluded.text_hash,token_count=excluded.token_count,span_json=excluded.span_json,"
            "metadata_json=excluded.metadata_json,status=excluded.status,normalized_text=excluded.normalized_text",
            (chunk.namespace.deployment_id, chunk.namespace.owner_scope.value,
             chunk.namespace.domain_id, chunk.index_id, chunk.generation,
             chunk.chunk_id, chunk.source_id, chunk.source_version, chunk.ordinal,
             chunk.text_hash, chunk.token_count, _span_json(chunk.span),
             _pairs_json(chunk.metadata), chunk.status, chunk.normalized_text))
        self.connection.execute(
            "DELETE FROM retrieval_chunks_fts WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
            "AND index_id=? AND generation=? AND chunk_id=?",
            (chunk.namespace.deployment_id, chunk.namespace.owner_scope.value,
             chunk.namespace.domain_id, chunk.index_id, chunk.generation, chunk.chunk_id))
        self.connection.execute(
            "INSERT INTO retrieval_chunks_fts(deployment_id,owner_scope,domain_id,index_id,generation,chunk_id,normalized_text) "
            "VALUES(?,?,?,?,?,?,?)", (chunk.namespace.deployment_id,
             chunk.namespace.owner_scope.value, chunk.namespace.domain_id,
             chunk.index_id, chunk.generation, chunk.chunk_id, chunk.normalized_text))

    def save_retrieval_embedding(self, embedding: RetrievalEmbedding) -> None:
        index = self.retrieval_index(namespace=embedding.namespace, index_id=embedding.index_id,
                                     generation=embedding.generation)
        if (index is None or index.embedding_fingerprint != embedding.embedding_fingerprint
                or index.dimensions != embedding.dimensions):
            raise StorageConflict("Embedding generation fingerprint or dimension mismatch")
        prior = self.connection.execute(
            "SELECT embedding_fingerprint,dimensions,vector_ref,vector_hash,status FROM retrieval_embeddings "
            "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND index_id=? AND generation=? AND chunk_id=?",
            (embedding.namespace.deployment_id, embedding.namespace.owner_scope.value,
             embedding.namespace.domain_id, embedding.index_id, embedding.generation,
             embedding.chunk_id)).fetchone()
        expected = (embedding.embedding_fingerprint, embedding.dimensions,
                    embedding.vector_ref, embedding.vector_hash, embedding.status)
        if prior is not None and tuple(prior) != expected:
            raise StorageConflict("Embedding identity was reused for changed vector metadata")
        self.connection.execute(
            "INSERT INTO retrieval_embeddings(deployment_id,owner_scope,domain_id,index_id,generation,chunk_id,"
            "embedding_fingerprint,dimensions,vector_ref,vector_hash,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(deployment_id,owner_scope,domain_id,index_id,generation,chunk_id) DO UPDATE SET "
            "vector_ref=excluded.vector_ref,vector_hash=excluded.vector_hash,status=excluded.status",
            (embedding.namespace.deployment_id, embedding.namespace.owner_scope.value,
             embedding.namespace.domain_id, embedding.index_id, embedding.generation,
             embedding.chunk_id, embedding.embedding_fingerprint, embedding.dimensions,
             embedding.vector_ref, embedding.vector_hash, embedding.status,
             _utc_text(embedding.created_at)))

    def delete_generation_rows(self, *, namespace: RetrievalNamespace,
                               index_id: str, generation: int) -> tuple[int, int]:
        args = (namespace.deployment_id, namespace.owner_scope.value,
                namespace.domain_id, index_id, generation)
        embeddings = self.connection.execute(
            "DELETE FROM retrieval_embeddings WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
            "AND index_id=? AND generation=?", args).rowcount
        self.connection.execute(
            "DELETE FROM retrieval_chunks_fts WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
            "AND index_id=? AND generation=?", args)
        chunks = self.connection.execute(
            "DELETE FROM retrieval_chunks WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
            "AND index_id=? AND generation=?", args).rowcount
        return chunks, embeddings

    def generation_citation_count(self, *, namespace: RetrievalNamespace,
                                  index_id: str, generation: int) -> int:
        return int(self.connection.execute(
            "SELECT COUNT(*) FROM retrieval_citations WHERE deployment_id=? AND owner_scope=? "
            "AND domain_id=? AND index_id=? AND generation=?",
            (namespace.deployment_id, namespace.owner_scope.value,
             namespace.domain_id, index_id, generation)).fetchone()[0])

    def save_retrieval_query(self, query: RetrievalQueryAudit) -> None:
        self.connection.execute(
            "INSERT INTO retrieval_queries(deployment_id,owner_scope,domain_id,query_id,domain_set_hash,index_snapshot_json,"
            "request_hash,mode,status,result_fingerprint,created_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (query.namespace.deployment_id, query.namespace.owner_scope.value,
             query.namespace.domain_id, query.query_id, query.domain_set_hash,
             _pairs_json(query.index_snapshot),
             query.request_hash, query.mode, query.status, query.result_fingerprint,
             _utc_text(query.created_at), _utc_text(query.completed_at) if query.completed_at else None))

    def save_retrieval_citation(self, citation: RetrievalCitation) -> None:
        source = self.retrieval_source(namespace=citation.namespace, source_id=citation.source_id)
        if (source is None or source.state in {RetrievalSourceState.TOMBSTONED, RetrievalSourceState.DELETED}
                or source.source_version != citation.source_version
                or source.content_hash != citation.content_hash
                or not self._source_is_eligible(source)):
            raise StorageConflict("Citation source is stale, absent, or mismatched")
        chunk = self.connection.execute(
            "SELECT span_json,text_hash FROM retrieval_chunks WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
            "AND index_id=? AND generation=? AND chunk_id=? AND source_id=? AND source_version=?",
            (citation.namespace.deployment_id, citation.namespace.owner_scope.value,
             citation.namespace.domain_id, citation.index_id, citation.generation,
             citation.chunk_id, citation.source_id, citation.source_version)).fetchone()
        if (chunk is None or _span(chunk["span_json"]) != citation.span
                or chunk["text_hash"] != citation.chunk_hash):
            raise StorageConflict("Citation chunk or span hash is not authoritative")
        self.connection.execute(
            "INSERT INTO retrieval_citations(deployment_id,owner_scope,query_id,rank,citation_id,domain_id,source_id,"
            "source_version,index_id,generation,chunk_id,chunk_hash,content_hash,span_json,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (citation.namespace.deployment_id, citation.namespace.owner_scope.value,
             citation.query_id, citation.rank, citation.citation_id,
             citation.namespace.domain_id, citation.source_id, citation.source_version,
             citation.index_id, citation.generation, citation.chunk_id,
             citation.chunk_hash, citation.content_hash, _span_json(citation.span),
             _utc_text(citation.created_at)))

    @staticmethod
    def _source_is_eligible(source: RetrievalSource) -> bool:
        classification = dict(source.classification)
        retention = classification.get("retention_state", "retained")
        permission = classification.get("permission_state", "granted")
        read_allowed = classification.get("read_allowed", True)
        return (retention in {"retained", "retention_limited"}
                and permission in {"granted", "authorized", "allowed"}
                and read_allowed is True)

    def retrieval_citation(self, *, namespace: RetrievalNamespace,
                           citation_id: str) -> RetrievalCitation | None:
        row = self.connection.execute(
            "SELECT * FROM retrieval_citations WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND citation_id=?",
            (namespace.deployment_id, namespace.owner_scope.value,
             namespace.domain_id, citation_id)).fetchone()
        if row is None:
            return None
        native_query_citation = not {'index_id', 'generation', 'chunk_hash'} <= set(row.keys())
        if native_query_citation:
            # API-256 persists generation in the owning query snapshot, and
            # chunk hash in the exact generation's chunk. Never substitute the
            # currently active generation for an older citation's identity.
            query = self.connection.execute(
                'SELECT index_snapshot_json FROM retrieval_queries WHERE deployment_id=? '
                'AND owner_scope=? AND query_id=?',
                (namespace.deployment_id, namespace.owner_scope.value, row['query_id'])).fetchone()
            snapshots = json.loads(query['index_snapshot_json']) if query else None
            selected = [item for item in snapshots if type(item) is dict
                and item.get('domain_id') == namespace.domain_id] if type(snapshots) is list else []
            if (len(selected) != 1 or type(selected[0].get('index_id')) is not str
                    or type(selected[0].get('index_generation')) is not int
                    or selected[0]['index_generation'] < 1):
                raise StorageConflict('Citation query generation snapshot is unavailable')
            snapshot = selected[0]
            original = self.connection.execute(
                'SELECT text_hash FROM retrieval_chunks WHERE deployment_id=? AND owner_scope=? '
                'AND domain_id=? AND index_id=? AND generation=? AND chunk_id=? '
                'AND source_id=? AND source_version=? AND status=\'active\'',
                (namespace.deployment_id, namespace.owner_scope.value, namespace.domain_id,
                 snapshot['index_id'], snapshot['index_generation'], row['chunk_id'],
                 row['source_id'], row['source_version'])).fetchone()
            if original is None:
                raise StorageConflict('Citation query generation chunk is unavailable')
            from src.adapters.sqlite.rag_security import source_artifact_visible
            if not source_artifact_visible(self.connection, namespace.deployment_id,
                    namespace.owner_scope.value, row['source_id']):
                raise StorageConflict('Citation source Artifact is no longer visible')
            row = {**dict(row), 'index_id': snapshot['index_id'],
                'generation': snapshot['index_generation'], 'chunk_hash': original['text_hash']}
        citation = RetrievalCitation(
            namespace=namespace, query_id=row["query_id"], rank=int(row["rank"]),
            citation_id=row["citation_id"], source_id=row["source_id"],
            source_version=int(row["source_version"]), index_id=row["index_id"],
            generation=int(row["generation"]), chunk_id=row["chunk_id"],
            chunk_hash=row["chunk_hash"], content_hash=row["content_hash"],
            span=_span(row["span_json"]), created_at=_time(row["created_at"]))
        source = self.retrieval_source(namespace=namespace, source_id=citation.source_id)
        if native_query_citation and (source is None or source.state is not RetrievalSourceState.ACTIVE):
            raise StorageConflict('Citation source is no longer active')
        version = self.connection.execute(
            "SELECT content_hash,classification_json FROM retrieval_source_versions "
            "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND source_id=? AND source_version=?",
            (namespace.deployment_id, namespace.owner_scope.value, namespace.domain_id,
             citation.source_id, citation.source_version)).fetchone()
        chunk = self.connection.execute(
            "SELECT source_id,source_version,text_hash,span_json FROM retrieval_chunks "
            "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND index_id=? AND generation=? AND chunk_id=?",
            (namespace.deployment_id, namespace.owner_scope.value, namespace.domain_id,
             citation.index_id, citation.generation, citation.chunk_id)).fetchone()
        if (source is None or version is None or chunk is None
                or source.state in {RetrievalSourceState.TOMBSTONED, RetrievalSourceState.DELETED}
                or source.source_version != citation.source_version
                or source.content_hash != citation.content_hash
                or version["content_hash"] != citation.content_hash
                or not self._source_is_eligible(source)
                or chunk["source_id"] != citation.source_id
                or int(chunk["source_version"]) != citation.source_version
                or chunk["text_hash"] != citation.chunk_hash
                or _span(chunk["span_json"]) != citation.span):
            raise StorageConflict("Citation authority is stale or unavailable")
        if source.source_kind == 'tool_log':
            # A historical citation does not preserve authority after the raw
            # producer ledger changes. Reuse the existing exact-origin owner.
            self._bind_raw_tool_log(source)
        return citation

    def raw_tool_log(self, *, namespace: RetrievalNamespace, operation_id: str,
                     event_type: str | None, correlation_id: str | None,
                     tool_id: str | None, limit: int) -> tuple[RawToolLogFact, ...]:
        sources = self.connection.execute(
            "SELECT source_ref FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? "
            "AND domain_id=? AND source_kind='tool_log' AND status NOT IN ('tombstoned','deleted') "
            "AND (source_ref=? OR instr(source_ref,?||'#')=1)",
            (namespace.deployment_id,namespace.owner_scope.value,namespace.domain_id,
             operation_id,operation_id)).fetchall()
        if not sources:
            raise StorageConflict("Raw deployment/owner/domain/handle binding is absent")
        refs = {row['source_ref'] for row in sources}
        origins = self._native_tool_origins(namespace, operation_id)
        facts = []
        for item in origins:
            if operation_id not in refs and operation_id+'#'+item['event_id'] not in refs:
                continue
            if any(value is not None and item[key] != value for key,value in (
                    ('event_type',event_type),('correlation_id',correlation_id),('tool_id',tool_id))):
                continue
            facts.append(RawToolLogFact(namespace,operation_id,item['event_type'],
                item['correlation_id'],item['tool_id'],item['event_sequence'],item['record_hash']))
            if len(facts)>=limit:break
        return tuple(facts)

    def knowledge_graph_snapshot(self, *, deployment_id: str, owner_scope: OwnerScope,
                                 page_size: int = 128, max_records: int = 10000):
        from src.domain.storage.knowledge import KnowledgeGraphRecord, KnowledgeGraphSnapshot, canonical
        if type(page_size) is not int or not 1<=page_size<=512 or type(max_records) is not int or not 1<=max_records<=10000:
            raise StorageConflict('Knowledge graph page/complete-record bound is invalid')
        records=[];pages=0;material_bytes=0
        for table,kind,key in (('kb_nodes','node','node_id'),('kb_edges','edge','edge_id')):
            cursor=''
            while True:
                rows=self.connection.execute(f'SELECT * FROM {table} WHERE owner_scope=? AND {key}>? ORDER BY {key} LIMIT ?',
                    (owner_scope.value,cursor,page_size)).fetchall()
                pages+=1
                for row in rows:
                    encoded=canonical(dict(row));material_bytes+=len(encoded.encode())
                    if len(records)>=max_records or material_bytes>8*1024*1024:
                        raise StorageConflict('Complete knowledge graph snapshot exceeds its declared bound')
                    records.append(KnowledgeGraphRecord(kind,encoded))
                if len(rows)<page_size:break
                cursor=rows[-1][key]
        heads=self.connection.execute("SELECT * FROM retrieval_projections WHERE deployment_id=? AND owner_scope=? "
            "AND projection_kind='memory_tree_head' ORDER BY resource_id LIMIT 10001",
            (deployment_id,owner_scope.value)).fetchall()
        if len(heads)>10000:raise StorageConflict('Knowledge graph head snapshot exceeds its declared bound')
        heads_json=canonical([dict(row) for row in heads])
        if material_bytes+len(heads_json.encode())>8*1024*1024:
            raise StorageConflict('Complete knowledge graph snapshot exceeds its declared bound')
        return KnowledgeGraphSnapshot(deployment_id,owner_scope,tuple(records),heads_json,pages)

    def memory_dag_cleanup_plan(self, snapshot):
        from src.domain.storage.knowledge import canonical,plan_memory_dag_cleanup
        states=[];invalid=set();roots={}
        for record in snapshot.records:
            row,data=record.row,record.data
            if row['producer']!='retrieval-memory-tree':
                raise StorageConflict('DAG cleanup only supports retrieval-memory-tree producer')
            if record.kind!='node' or data.get('stale') or data.get('ineligible'):continue
            namespace=RetrievalNamespace(snapshot.deployment_id,snapshot.owner_scope,data['domain_id'])
            group=(data['domain_id'],data['root_node_id'])
            if group not in roots:
                roots[group]={node.node_id:node for node in self.memory_tree(namespace=namespace,
                    root_node_id=data['root_node_id'],limit=10000)}
            node=roots[group].get(row['node_id'])
            if node is None:raise StorageConflict('DAG snapshot node is no longer available')
            valid=not node.stale and not node.ineligible
            try:self.validate_memory_tree_summary(node)
            except StorageConflict:valid=False
            if not valid:invalid.add(row['node_id'])
            dependencies=[]
            artifact_ids={str(data.get('summary_artifact_ref','')).removeprefix('artifact:')}
            for citation_id in node.citation_ids:
                citation=self.connection.execute('SELECT * FROM retrieval_citations WHERE deployment_id=? AND owner_scope=? '
                    'AND domain_id=? AND citation_id=?',(snapshot.deployment_id,snapshot.owner_scope.value,namespace.domain_id,citation_id)).fetchone()
                if citation is None:
                    dependencies.append(['citation',citation_id,None]);continue
                source=self.connection.execute('SELECT * FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND source_id=?',
                    (snapshot.deployment_id,snapshot.owner_scope.value,namespace.domain_id,citation['source_id'])).fetchone()
                query=self.connection.execute('SELECT index_snapshot_json FROM retrieval_queries WHERE deployment_id=? AND owner_scope=? AND query_id=?',
                    (snapshot.deployment_id,snapshot.owner_scope.value,citation['query_id'])).fetchone()
                version=self.connection.execute('SELECT * FROM retrieval_source_versions WHERE deployment_id=? AND owner_scope=? AND domain_id=? '
                    'AND source_id=? AND source_version=?',(snapshot.deployment_id,snapshot.owner_scope.value,namespace.domain_id,
                    citation['source_id'],citation['source_version'])).fetchone()
                dependencies.append([dict(citation),dict(source) if source else None,dict(query) if query else None,dict(version) if version else None])
                if source and source['source_kind']!='tool_log':artifact_ids.add(source['source_ref'])
            for artifact_id in sorted(artifact_ids):
                artifact=self.connection.execute('SELECT * FROM artifacts WHERE owner_scope=? AND artifact_id=?',
                    (snapshot.owner_scope.value,artifact_id)).fetchone()
                metadata=self.connection.execute('SELECT * FROM artifact_metadata WHERE artifact_id=?',(artifact_id,)).fetchone()
                dependencies.append(['artifact',artifact_id,dict(artifact) if artifact else None,dict(metadata) if metadata else None])
            states.append([row['node_id'],valid,dependencies])
        return plan_memory_dag_cleanup(snapshot,canonical(states),invalid)

    def knowledge_salience_plan(self, snapshot, as_of):
        from src.domain.storage.knowledge import plan_knowledge_salience
        return plan_knowledge_salience(self.memory_dag_cleanup_plan(snapshot),as_of)

    def apply_knowledge_salience(self, *, record, mutation, updated_at):
        from src.domain.storage.knowledge import canonical
        row,data=record.row,record.data
        if record.kind!='node' or mutation['id']!=row['node_id'] or row['producer']!='retrieval-memory-tree':
            raise StorageConflict('Salience mutation escaped original node owner')
        if data.get('salience')==mutation['salience'] and data.get('salience_provenance')==mutation['salience_provenance']:
            return False
        data.update(salience=mutation['salience'],salience_provenance=mutation['salience_provenance'])
        changed=self.connection.execute('UPDATE kb_nodes SET version=version+1,data_json=?,updated_at=? '
            'WHERE owner_scope=? AND node_id=? AND version=? AND watermark=? AND data_json=? AND supersedes_json=? AND producer=?',
            (canonical(data),_utc_text(updated_at),row['owner_scope'],row['node_id'],row['version'],row['watermark'],row['data_json'],row['supersedes_json'],row['producer'])).rowcount
        if changed!=1:raise StorageConflict('Salience original node CAS changed')
        return True

    def knowledge_edge_refine_plan(self, snapshot):
        from src.domain.storage.knowledge import plan_knowledge_edge_refine
        return plan_knowledge_edge_refine(self.memory_dag_cleanup_plan(snapshot))

    def apply_knowledge_edge_refine(self, *, record, mutation, updated_at):
        from src.domain.storage.knowledge import canonical
        row,data=record.row,record.data
        if record.kind!='edge' or mutation['id']!=row['edge_id'] or row['producer']!='retrieval-memory-tree':
            raise StorageConflict('Edge refinement escaped original producer')
        fields={key:mutation[key] for key in ('navigation_weight','edge_refinement')}
        if all(data.get(key)==value for key,value in fields.items()):return False
        data.update(fields)
        changed=self.connection.execute('UPDATE kb_edges SET version=version+1,data_json=?,updated_at=? '
            'WHERE owner_scope=? AND edge_id=? AND version=? AND watermark=? AND data_json=? AND supersedes_json=? AND producer=?',
            (canonical(data),_utc_text(updated_at),row['owner_scope'],row['edge_id'],row['version'],row['watermark'],row['data_json'],row['supersedes_json'],row['producer'])).rowcount
        if changed!=1:raise StorageConflict('Edge refinement original CAS changed')
        return True

    def mark_memory_tree_ineligible(self, *, owner_scope: OwnerScope, record, reason: str, updated_at: datetime) -> bool:
        """Original projection authority flags; exact record CAS preserves other facts."""
        from src.domain.storage.knowledge import canonical
        row,data=record.row,record.data
        if row['producer']!='retrieval-memory-tree' or row['owner_scope']!=owner_scope.value:
            raise StorageConflict('Only the original tree producer may invalidate its projection')
        if data.get('stale') or data.get('ineligible'):
            return False
        table,key=('kb_nodes','node_id') if record.kind=='node' else ('kb_edges','edge_id')
        data.update(stale=True,ineligible=True,authority_reason=reason)
        changed=self.connection.execute(f'UPDATE {table} SET version=version+1,data_json=?,updated_at=? '
            f'WHERE owner_scope=? AND {key}=? AND version=? AND watermark=? AND data_json=? AND supersedes_json=? AND producer=?',
            (canonical(data),_utc_text(updated_at),owner_scope.value,row[key],row['version'],row['watermark'],
             row['data_json'],row['supersedes_json'],row['producer'])).rowcount
        if changed!=1:raise StorageConflict('Memory DAG record CAS changed')
        return True

    def memory_tree_version(self, *, namespace: RetrievalNamespace) -> int:
        row = self.connection.execute(
            "SELECT version FROM retrieval_projections WHERE deployment_id=? AND owner_scope=? "
            "AND projection_kind='memory_tree_head' AND resource_id=?",
            (namespace.deployment_id, namespace.owner_scope.value, "memory-tree:" + namespace.domain_id)).fetchone()
        return int(row["version"]) if row is not None else 0

    def memory_tree_watermark(self, *, namespace: RetrievalNamespace) -> int:
        row = self.connection.execute("SELECT public_json FROM retrieval_projections WHERE deployment_id=? "
            "AND owner_scope=? AND projection_kind='memory_tree_head' AND resource_id=?",
            (namespace.deployment_id, namespace.owner_scope.value, "memory-tree:" + namespace.domain_id)).fetchone()
        return int(json.loads(row["public_json"])["rebuild_watermark"]) if row is not None else 0

    def validate_memory_tree_summary(self, node: MemoryTreeProjection) -> None:
        from .artifact_derivation import artifact_lineage_visible
        if node.summary_artifact_ref is None:
            raise StorageConflict("Memory tree replacement requires a committed summary Artifact")
        artifact_id = node.summary_artifact_ref.removeprefix("artifact:")
        if not artifact_lineage_visible(self.connection, node.namespace.deployment_id,
                node.namespace.owner_scope.value, artifact_id, content_hash=node.summary_hash):
            raise StorageConflict("Memory tree summary Artifact authority changed")
        for citation_id in node.citation_ids:
            source = self.connection.execute("SELECT s.classification_json FROM retrieval_citations c "
                "JOIN retrieval_sources s ON s.deployment_id=c.deployment_id AND s.owner_scope=c.owner_scope "
                "AND s.domain_id=c.domain_id AND s.source_id=c.source_id WHERE c.deployment_id=? "
                "AND c.owner_scope=? AND c.domain_id=? AND c.citation_id=?",
                (node.namespace.deployment_id, node.namespace.owner_scope.value, node.namespace.domain_id, citation_id)).fetchone()
            if source is None or (json.loads(source["classification_json"]).get("_source_identity") or {}).get("memory_tree"):
                raise StorageConflict("Memory tree summary must cite original facts, not another abstraction")

    def retire_memory_tree(self, *, namespace: RetrievalNamespace, updated_at: datetime) -> None:
        # Retain old abstractions and their references; only this producer owns them.
        for table, key in (("kb_nodes", "node_id"), ("kb_edges", "edge_id")):
            rows = self.connection.execute(
                f"SELECT {key},data_json FROM {table} WHERE owner_scope=? AND producer='retrieval-memory-tree' "
                "AND json_extract(data_json,'$.deployment_id')=? AND json_extract(data_json,'$.domain_id')=? "
                "AND COALESCE(json_extract(data_json,'$.authority_reason'),'current')!='tree_replaced' LIMIT 10001",
                (namespace.owner_scope.value, namespace.deployment_id, namespace.domain_id)).fetchall()
            if len(rows) > 10000:
                raise StorageConflict("Memory tree retirement exceeds complete replacement bound")
            for row in rows:
                data = _knowledge_data(row["data_json"])
                if (data.get("deployment_id") != namespace.deployment_id
                        or data.get("domain_id") != namespace.domain_id
                        or data.get("authority_reason") == "tree_replaced"):
                    continue
                data.update(stale=True, ineligible=True, authority_reason="tree_replaced")
                self.connection.execute(f"UPDATE {table} SET version=version+1,data_json=?,updated_at=? "
                    f"WHERE owner_scope=? AND {key}=?",
                    (_pairs_json(tuple(sorted(data.items()))), _utc_text(updated_at),
                     namespace.owner_scope.value, row[key]))

    def save_memory_tree_projection(self, node: MemoryTreeProjection) -> None:
        # Preserve split/merge lineage against the immediately previous head.
        # Query-created citation IDs can change across rebuilds, so compare the
        # original source/version/chunk identity, never summary similarity alone.
        prior=self.connection.execute("SELECT node_id,data_json FROM kb_nodes WHERE owner_scope=? AND producer='retrieval-memory-tree' "
            "AND json_extract(data_json,'$.deployment_id')=? AND json_extract(data_json,'$.domain_id')=? "
            "AND json_extract(data_json,'$.tree_version')=? AND json_extract(data_json,'$.depth')=? ORDER BY node_id LIMIT 10001",
            (node.namespace.owner_scope.value,node.namespace.deployment_id,node.namespace.domain_id,node.tree_version-1,node.depth)).fetchall()
        if len(prior)>10000:raise StorageConflict('Memory tree predecessor set exceeds complete bound')
        needed=set(node.citation_ids)
        for previous in prior:needed.update(_knowledge_data(previous['data_json'])['citation_ids'].split('\n'))
        if len(needed)>20000:raise StorageConflict('Memory tree predecessor citations exceed complete bound')
        citation_rows=self.connection.execute('SELECT citation_id,source_id,source_version,chunk_id '
            'FROM retrieval_citations WHERE deployment_id=? AND owner_scope=? AND domain_id=? '
            'AND citation_id IN (SELECT value FROM json_each(?))',
            (node.namespace.deployment_id,node.namespace.owner_scope.value,node.namespace.domain_id,json.dumps(sorted(needed)))).fetchall()
        citation_keys={row['citation_id']:(row['source_id'],row['source_version'],row['chunk_id']) for row in citation_rows}
        current_keys={citation_keys[c] for c in node.citation_ids if c in citation_keys}
        supersedes=[]
        for previous in prior:
            keys={citation_keys[c] for c in _knowledge_data(previous['data_json'])['citation_ids'].split('\n') if c in citation_keys}
            if keys&current_keys:supersedes.append(previous['node_id'])
        data = _pairs_json((
            ("deployment_id", node.namespace.deployment_id),
            ("domain_id", node.namespace.domain_id),
            ("root_node_id", node.root_node_id),
            ("parent_node_id", node.parent_node_id or ""),
            ("depth", node.depth), ("tree_version", node.tree_version),
            ("rebuild_watermark", node.rebuild_watermark),
             ("summary_hash", node.summary_hash),
             ("summary_artifact_ref", node.summary_artifact_ref or ""),
             ("title", node.title),
             ("citation_ids", "\n".join(node.citation_ids)),
             ("stale", node.stale),
             ("ineligible", node.ineligible),
             ("authority_reason", node.authority_reason),
        ))
        self.connection.execute(
            "INSERT INTO kb_nodes(owner_scope,node_id,version,watermark,data_json,supersedes_json,producer,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(owner_scope,node_id) DO UPDATE SET version=excluded.version,"
            "watermark=excluded.watermark,data_json=excluded.data_json,producer=excluded.producer,updated_at=excluded.updated_at",
            (node.namespace.owner_scope.value, node.node_id, node.tree_version,
             str(node.rebuild_watermark), data, json.dumps(supersedes), "retrieval-memory-tree",
             _utc_text(node.updated_at)))
        if node.parent_node_id is not None:
            edge_id = hashlib.sha256(
                f"{node.namespace.deployment_id}\0{node.namespace.domain_id}\0{node.parent_node_id}\0{node.node_id}".encode()
            ).hexdigest()
            self.connection.execute(
                "INSERT INTO kb_edges(owner_scope,edge_id,version,watermark,from_node_id,to_node_id,data_json,"
                "supersedes_json,producer,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner_scope,edge_id) "
                "DO UPDATE SET version=excluded.version,watermark=excluded.watermark,data_json=excluded.data_json,updated_at=excluded.updated_at",
                (node.namespace.owner_scope.value, edge_id, node.tree_version,
                 str(node.rebuild_watermark), node.parent_node_id, node.node_id,
                  _pairs_json((("deployment_id", node.namespace.deployment_id),
                               ("domain_id", node.namespace.domain_id),
                               ("citation_ids", "\n".join(node.citation_ids)),
                               ("stale", node.stale),
                               ("ineligible", node.ineligible),
                               ("authority_reason", node.authority_reason))),
                  "[]", "retrieval-memory-tree", _utc_text(node.updated_at)))

    def invalidate_memory_tree(self, *, namespace: RetrievalNamespace,
                               source_id: str, reason: str,
                               updated_at: datetime, limit: int) -> int:
        from src.domain.storage.knowledge import KnowledgeGraphRecord,canonical
        citation_rows = self.connection.execute(
            "SELECT citation_id FROM retrieval_citations WHERE deployment_id=? AND owner_scope=? "
            "AND domain_id=? AND source_id=? ORDER BY citation_id",
            (namespace.deployment_id, namespace.owner_scope.value,
             namespace.domain_id, source_id)).fetchall()
        citation_ids = {row["citation_id"] for row in citation_rows}
        if not citation_ids:
            return 0
        rows = self.connection.execute(
            "SELECT * FROM kb_nodes WHERE owner_scope=? AND producer='retrieval-memory-tree' "
            "ORDER BY node_id LIMIT ?",
            (namespace.owner_scope.value, limit + 1)).fetchall()
        if len(rows) > limit:
            raise StorageConflict("Memory-tree invalidation exceeds its bound")
        affected: list[str] = []
        changed_nodes = 0
        for row in rows:
            data = _knowledge_data(row["data_json"])
            dependencies = set(str(data.get("citation_ids", "")).split("\n"))
            if (data.get("deployment_id") != namespace.deployment_id
                    or data.get("domain_id") != namespace.domain_id
                    or citation_ids.isdisjoint(dependencies)):
                continue
            affected.append(row["node_id"])
            changed_nodes += int(self.mark_memory_tree_ineligible(owner_scope=namespace.owner_scope,
                    record=KnowledgeGraphRecord('node',canonical(dict(row))),reason=reason,updated_at=updated_at))
        for node_id in affected:
            edge_rows = self.connection.execute(
                "SELECT * FROM kb_edges WHERE owner_scope=? "
                "AND producer='retrieval-memory-tree' AND (from_node_id=? OR to_node_id=?)",
                (namespace.owner_scope.value, node_id, node_id)).fetchall()
            for edge in edge_rows:
                data = _knowledge_data(edge["data_json"])
                if (data.get("deployment_id") != namespace.deployment_id
                        or data.get("domain_id") != namespace.domain_id):
                    continue
                self.mark_memory_tree_ineligible(owner_scope=namespace.owner_scope,
                    record=KnowledgeGraphRecord('edge',canonical(dict(edge))),reason=reason,updated_at=updated_at)
        return changed_nodes

    def memory_tree(self, *, namespace: RetrievalNamespace, root_node_id: str,
                    limit: int) -> tuple[MemoryTreeProjection, ...]:
        rows = self.connection.execute(
            "SELECT * FROM kb_nodes WHERE owner_scope=? AND producer='retrieval-memory-tree' "
            "AND json_extract(data_json,'$.deployment_id')=? AND json_extract(data_json,'$.domain_id')=? "
            "AND json_extract(data_json,'$.root_node_id')=? "
            "ORDER BY CAST(json_extract(data_json,'$.depth') AS INTEGER), "
            "COALESCE((SELECT json_extract(e.data_json,'$.navigation_weight') FROM kb_edges e "
            "WHERE e.owner_scope=kb_nodes.owner_scope AND e.to_node_id=kb_nodes.node_id "
            "AND e.producer='retrieval-memory-tree' AND COALESCE(json_extract(e.data_json,'$.stale'),0)=0 "
            "AND COALESCE(json_extract(e.data_json,'$.ineligible'),0)=0 ORDER BY e.edge_id LIMIT 1), "
            "json_extract(data_json,'$.salience'),1) DESC, CAST(watermark AS INTEGER),node_id LIMIT ?",
            (namespace.owner_scope.value, namespace.deployment_id, namespace.domain_id, root_node_id, limit)).fetchall()
        nodes: list[MemoryTreeProjection] = []
        for row in rows:
            data = _knowledge_data(row["data_json"])
            if (data.get("deployment_id") != namespace.deployment_id
                    or data.get("domain_id") != namespace.domain_id
                    or data.get("root_node_id") != root_node_id):
                continue
            stale = data.get("stale") is True
            ineligible = data.get("ineligible") is True
            reason = str(data.get("authority_reason", "current"))
            citation_ids = tuple(str(data["citation_ids"]).split("\n"))
            if not stale and not ineligible:
                try:
                    if data.get("summary_artifact_ref"):
                        from .artifact_derivation import artifact_lineage_visible
                        if not artifact_lineage_visible(self.connection, namespace.deployment_id,
                                namespace.owner_scope.value, data["summary_artifact_ref"].removeprefix("artifact:"),
                                content_hash=data["summary_hash"]):
                            raise StorageConflict("summary Artifact unavailable")
                    for citation_id in citation_ids:
                        if self.retrieval_citation(namespace=namespace,
                                                   citation_id=citation_id) is None:
                            raise StorageConflict("citation absent")
                except StorageConflict:
                    stale = True
                    ineligible = True
                    reason = "citation_authority_changed"
            nodes.append(MemoryTreeProjection(
                namespace, row["node_id"], data["root_node_id"],
                data["parent_node_id"] or None, int(data["depth"]),
                int(data["tree_version"]), int(data["rebuild_watermark"]),
                data["summary_hash"], citation_ids, stale,
                _time(row["updated_at"]), ineligible, reason,
                data.get("summary_artifact_ref") or None, str(data.get("title", "Memory"))))
        return tuple(nodes)

    def save_retrieval_projection(self, projection: RetrievalPublicProjection) -> None:
        self.connection.execute(
            "INSERT INTO retrieval_projections(deployment_id,owner_scope,projection_kind,resource_id,version,public_json,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(deployment_id,owner_scope,projection_kind,resource_id) DO UPDATE SET "
            "version=excluded.version,public_json=excluded.public_json,updated_at=excluded.updated_at",
            (projection.namespace.deployment_id, projection.namespace.owner_scope.value,
             projection.projection_kind, projection.resource_id, projection.version,
             _pairs_json(projection.fields), _utc_text(projection.updated_at)))

    def retrieval_idempotency(self, *, namespace: RetrievalNamespace,
                              principal_id: str, key: str) -> RetrievalIdempotencyRecord | None:
        row = self.connection.execute(
            "SELECT * FROM retrieval_idempotency WHERE deployment_id=? AND owner_scope=? AND principal_id=? "
            "AND idempotency_key=?",
            (namespace.deployment_id, namespace.owner_scope.value, principal_id, key)).fetchone()
        if row is None:
            return None
        response = _ordered_pairs(row["response_json"])
        created = row["created_at"]
        return RetrievalIdempotencyRecord(namespace, row["principal_id"],
                                          row["idempotency_key"], row["operation"],
                                          row["requested_resource_id"], row["request_hash"],
                                          response, _time(created))

    def save_retrieval_idempotency(self, record: RetrievalIdempotencyRecord) -> None:
        try:
            self.connection.execute(
                "INSERT INTO retrieval_idempotency(deployment_id,owner_scope,principal_id,idempotency_key,operation,"
                "requested_resource_id,request_hash,response_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (record.namespace.deployment_id, record.namespace.owner_scope.value,
                 record.principal_id, record.idempotency_key, record.operation,
                 record.requested_resource_id, record.request_hash,
                  _ordered_pairs_json(record.response), _utc_text(record.created_at)))
        except sqlite3.IntegrityError as exc:
            raise StorageConflict("Retrieval idempotency identity already exists") from exc

    def next_retrieval_stream_seq(self, *, stream_id: str) -> int:
        return int(self.connection.execute(
            "SELECT COALESCE(MAX(stream_seq),0)+1 FROM retrieval_events WHERE stream_id=?",
            (stream_id,)).fetchone()[0])

    def append_retrieval_event(self, event: RetrievalStorageEvent) -> None:
        self.connection.execute(
            "INSERT INTO retrieval_events(stream_id,stream_seq,deployment_id,owner_scope,correlation_id,event_type,"
            "event_version,public_json,occurred_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (event.stream_id, event.stream_seq, event.namespace.deployment_id,
             event.namespace.owner_scope.value, event.correlation_id, event.event_type,
             event.event_version, _pairs_json(event.fields), _utc_text(event.occurred_at)))

    def rebuild_retrieval_projections(self, *, namespace: RetrievalNamespace,
                                      updated_at: datetime, limit: int) -> int:
        # Reads authoritative rows and writes only redacted public facts; it does
        # not parse, embed, search, delete, compact, or mutate source/index state.
        scope = (namespace.deployment_id, namespace.owner_scope.value,
                 namespace.domain_id)
        total = 0

        def paged(sql: str, args: tuple[Any, ...]):
            offset = 0
            while True:
                rows = self.connection.execute(
                    f"{sql} LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
                if not rows:
                    return
                yield from rows
                offset += len(rows)

        def save(kind: str, resource_id: str, version: int,
                 fields: tuple[tuple[str, str | int | bool], ...]) -> None:
            nonlocal total
            self.save_retrieval_projection(RetrievalPublicProjection(
                namespace, kind, resource_id, version, fields,
                exact_time(updated_at, "updated_at")))
            total += 1

        for row in paged(
                "SELECT domain_id,version,status FROM retrieval_domains "
                "WHERE deployment_id=? AND owner_scope=? AND domain_id=? ORDER BY domain_id",
                scope):
            save("domain", row["domain_id"], int(row["version"]),
                 (("kind", "domain"), ("resource_id", row["domain_id"]),
                  ("state", row["status"])))
        for row in paged(
                "SELECT source_id,version,status,source_version,visible_watermark,content_hash "
                "FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
                "ORDER BY source_id", scope):
            save("source", row["source_id"], int(row["version"]),
                 (("kind", "source"), ("resource_id", row["source_id"]),
                  ("state", row["status"]), ("source_version", int(row["source_version"])),
                  ("visible_watermark", int(row["visible_watermark"])),
                  ("content_hash", row["content_hash"])))
        for row in paged(
                "SELECT index_id,generation,version,status,active,source_watermark,embedding_fingerprint "
                "FROM retrieval_indexes WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
                "ORDER BY index_id,generation", scope):
            resource_id = f'{row["index_id"]}:{int(row["generation"])}'
            save("generation", resource_id, int(row["version"]),
                 (("kind", "generation"), ("resource_id", resource_id),
                  ("index_id", row["index_id"]), ("generation", int(row["generation"])),
                  ("state", row["status"]), ("active", bool(row["active"])),
                  ("source_watermark", int(row["source_watermark"])),
                  ("fingerprint", row["embedding_fingerprint"])))
        for row in paged(
                "SELECT i.index_id,i.generation,i.version,i.status,i.active,i.source_watermark,i.embedding_fingerprint "
                "FROM retrieval_indexes i WHERE i.deployment_id=? AND i.owner_scope=? AND i.domain_id=? "
                "AND i.generation=(SELECT MAX(j.generation) FROM retrieval_indexes j "
                "WHERE j.deployment_id=i.deployment_id AND j.owner_scope=i.owner_scope "
                "AND j.domain_id=i.domain_id AND j.index_id=i.index_id) ORDER BY i.index_id",
                scope):
            save("index", row["index_id"], int(row["version"]),
                 (("kind", "index"), ("resource_id", row["index_id"]),
                  ("latest_generation", int(row["generation"])),
                  ("state", row["status"]), ("active", bool(row["active"])),
                  ("source_watermark", int(row["source_watermark"])),
                  ("fingerprint", row["embedding_fingerprint"])))
        for row in paged(
                "SELECT job_id,operation,status,version,attempt,activation_epoch,target_generation "
                "FROM retrieval_jobs WHERE deployment_id=? AND owner_scope=? AND domain_id=? "
                "ORDER BY job_id", scope):
            fields: tuple[tuple[str, str | int | bool], ...] = (
                ("kind", "job"), ("resource_id", row["job_id"]),
                ("operation", row["operation"]), ("state", row["status"]),
                ("attempt", int(row["attempt"])),
                ("activation_epoch", int(row["activation_epoch"])))
            if row["target_generation"] is not None:
                fields += (("target_generation", int(row["target_generation"])),)
            save("job", row["job_id"], int(row["version"]), fields)
        prefix = f"retrieval:{namespace.domain_id}:"
        for row in paged(
                "SELECT event_id,stream_id,stream_seq,event_type,event_version,correlation_id "
                "FROM retrieval_events WHERE deployment_id=? AND owner_scope=? "
                "AND substr(stream_id,1,?)=? ORDER BY event_id",
                (namespace.deployment_id, namespace.owner_scope.value,
                 len(prefix), prefix)):
            resource_id = str(row["event_id"])
            save("event", resource_id, int(row["event_version"]),
                 (("kind", "event"), ("resource_id", resource_id),
                  ("stream_id", row["stream_id"]),
                  ("stream_seq", int(row["stream_seq"])),
                  ("state", row["event_type"]),
                  ("correlation_id", row["correlation_id"])))
        for row in paged(
                "SELECT q.query_id,q.status,q.mode,q.result_fingerprint,q.request_hash,COUNT(c.citation_id) citation_count "
                "FROM retrieval_queries q LEFT JOIN retrieval_citations c ON c.deployment_id=q.deployment_id "
                "AND c.owner_scope=q.owner_scope AND c.query_id=q.query_id AND c.domain_id=q.domain_id "
                "WHERE q.deployment_id=? AND q.owner_scope=? AND q.domain_id=? "
                "GROUP BY q.deployment_id,q.owner_scope,q.domain_id,q.query_id "
                "ORDER BY q.query_id", scope):
            save("query", row["query_id"], 1,
                 (("kind", "query"), ("resource_id", row["query_id"]),
                  ("state", row["status"]), ("mode", row["mode"]),
                  ("citation_count", int(row["citation_count"])),
                  ("fingerprint", row["result_fingerprint"] or row["request_hash"])))
        for row in paged(
                "SELECT citation_id,query_id,rank,source_id,source_version,index_id,generation,"
                "chunk_id,chunk_hash,content_hash FROM retrieval_citations "
                "WHERE deployment_id=? AND owner_scope=? AND domain_id=? ORDER BY citation_id",
                scope):
            save("citation", row["citation_id"], 1,
                 (("kind", "citation"), ("resource_id", row["citation_id"]),
                  ("query_id", row["query_id"]), ("rank", int(row["rank"])),
                  ("source_id", row["source_id"]),
                  ("source_version", int(row["source_version"])),
                  ("index_id", row["index_id"]),
                  ("generation", int(row["generation"])),
                  ("chunk_id", row["chunk_id"]),
                  ("chunk_hash", row["chunk_hash"]),
                  ("content_hash", row["content_hash"])))

        count_fields: list[tuple[str, str | int | bool]] = [
            ("kind", "counts"), ("resource_id", namespace.domain_id)]
        for name, table, domain_column in (
                ("source_count", "retrieval_sources", True),
                ("generation_count", "retrieval_indexes", True),
                ("job_count", "retrieval_jobs", True),
                ("citation_count", "retrieval_citations", True)):
            where = "deployment_id=? AND owner_scope=? AND domain_id=?" if domain_column else "deployment_id=? AND owner_scope=?"
            value = self.connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {where}", scope).fetchone()[0]
            count_fields.append((name, int(value)))
        event_count = self.connection.execute(
            "SELECT COUNT(*) FROM retrieval_events WHERE deployment_id=? AND owner_scope=? "
            "AND substr(stream_id,1,?)=?",
            (namespace.deployment_id, namespace.owner_scope.value,
             len(prefix), prefix)).fetchone()[0]
        count_fields.append(("event_count", int(event_count)))
        query_count = self.connection.execute(
            "SELECT COUNT(*) FROM retrieval_queries WHERE deployment_id=? AND owner_scope=? AND domain_id=?",
            scope).fetchone()[0]
        count_fields.append(("query_count", int(query_count)))
        save("counts", namespace.domain_id, 1, tuple(count_fields))
        ready = self.retrieval_readiness()
        current_schema_version = MIGRATIONS[-1].to_version
        save("readiness", namespace.domain_id, current_schema_version,
             (("kind", "readiness"), ("resource_id", namespace.domain_id),
               ("state", "ready" if ready else "not_ready"),
               ("schema_version", current_schema_version)))
        return total

    def retrieval_readiness(self) -> bool:
        try:
            if int(self.connection.execute("PRAGMA user_version").fetchone()[0]) != MIGRATIONS[-1].to_version:
                return False
            required = {"retrieval_domains", "retrieval_sources", "retrieval_source_versions",
                        "retrieval_indexes", "retrieval_chunks", "retrieval_chunks_fts",
                        "retrieval_embeddings", "retrieval_jobs", "retrieval_idempotency",
                        "retrieval_queries", "retrieval_citations", "retrieval_events",
                        "retrieval_projections", "domain_events", "operations", "tool_executions"}
            present = {row[0] for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
            if not required <= present:
                return False
            bad = self.connection.execute(
                "SELECT 1 FROM retrieval_indexes WHERE active=1 AND status!='ready' LIMIT 1").fetchone()
            foreign = self.connection.execute("PRAGMA foreign_key_check").fetchone()
            return bad is None and foreign is None
        except sqlite3.Error:
            return False

    def commit(self) -> None:
        if self._bound_connection is None:
            self.connection.commit()
        self._committed = True


class SQLiteStorageUnitOfWork:
    def __init__(self, database_path: Path, *, connection: sqlite3.Connection | None = None) -> None:
        if not isinstance(database_path, Path):
            raise StorageValidationError("database path must be exact")
        self._database_path = database_path
        self._bound_connection = connection

    def __enter__(self) -> SQLiteStorageTransaction:
        self._transaction = SQLiteStorageTransaction(self._database_path, connection=self._bound_connection)
        return self._transaction.__enter__()

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        return self._transaction.__exit__(exc_type, exc_value, traceback)
