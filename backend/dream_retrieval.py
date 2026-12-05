"""Dream suggestions enter the existing authorized retrieval maintenance owner."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json

from src.adapters.sqlite.rag_maintenance_dependencies import (
    SQLiteObservationBridge, SQLiteRetrievalMaintenanceTransaction,
    build_transaction_bound_rag_maintenance_uow,
)
from src.application.retrieval.commands import IndexMutationCommand, MutationContext, SourceMaintenanceCommand
from src.domain.retrieval import OwnerScope, Principal, SourceKind, ValidationError


RETRIEVAL_CATEGORIES = frozenset({"retrieval_incremental", "retrieval_tombstone", "memory_tree_rebuild", "kb_abstract_split_merge"})


class DreamRetrievalMaintenanceBridge:
    def __init__(self, store, retrieval):
        if retrieval is None or retrieval.maintenance_service is None:
            raise ValidationError("Dream retrieval maintenance owner is not composed")
        self.store, self.retrieval = store, retrieval

    def _principal(self, connection, work, domain_id, category):
        scheduled = connection.execute(
            "SELECT actor_id FROM domain_events WHERE stream_id=? AND event_type='maintenance.scheduled' "
            "ORDER BY stream_seq LIMIT 1", ("maintenance:" + work["maintenance_id"],)).fetchone()
        row = None if scheduled is None else connection.execute(
            "SELECT * FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",
            (scheduled["actor_id"], work["owner_scope"])).fetchone()
        domain = connection.execute(
            "SELECT status FROM retrieval_domains WHERE deployment_id=? AND owner_scope=? AND domain_id=?",
            (self.store.deployment_id, work["target_scope"], domain_id)).fetchone()
        required = {"retrieval.write" if category == "retrieval_incremental" else "retrieval.admin",
                    "retrieval.domain.select", "retrieval.domain:" + domain_id}
        capabilities = json.loads(row["capabilities_json"]) if row is not None else []
        if (row is None or type(capabilities) is not list or not required <= set(capabilities)
                or domain is None or domain["status"] != "active"
                or not OwnerScope(row["owner_scope"]).contains(OwnerScope(work["target_scope"]))):
            raise ValidationError("Dream retrieval original principal or domain authority is unavailable")
        return Principal(row["principal_id"], self.store.deployment_id, OwnerScope(row["owner_scope"]),
                         frozenset(capabilities), frozenset({domain_id}))

    def _input(self, connection, row):
        version = connection.execute(
            "SELECT content_hash FROM retrieval_source_versions WHERE deployment_id=? AND owner_scope=? "
            "AND domain_id=? AND source_id=? AND source_version=?",
            (self.store.deployment_id, row["owner_scope"], row["domain_id"], row["source_id"],
             row["source_version"])).fetchone()
        if version is None or version["content_hash"] != row["content_hash"]:
            raise ValidationError("Dream source has no matching committed source version")
        result = {key: row[key] for key in ("deployment_id", "owner_scope", "source_id", "source_kind",
                                           "domain_id", "source_version", "content_hash", "visible_watermark")}
        result.update(state=row["status"], large_document=row["status"] == "index_required")
        if row["source_kind"] == "tool_log":
            if self.retrieval.trusted_origin is None:
                raise ValidationError("trusted raw-operation origin is not composed")
            operation_id, separator, event_id = row["source_ref"].partition("#")
            origins = self.retrieval.trusted_origin.origins_in_transaction(
                connection, deployment_id=self.store.deployment_id, owner_scope=row["owner_scope"],
                domain_id=row["domain_id"], operation_id=operation_id)
            if separator:
                origins = tuple(item for item in origins if item.get("event_id") == event_id)
            material = json.dumps(origins, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            if (len(origins) != 1 or len(material) != row["byte_count"]
                    or hashlib.sha256(material).hexdigest() != row["content_hash"]):
                raise ValidationError("Dream tool-log source is not one exact authoritative raw fact")
            result.update({key: origins[0][key] for key in (
                "operation_id", "event_type", "correlation_id", "tool_id", "event_sequence")})
        elif row["status"] != "tombstoned":
            source_ref = str(row["source_ref"])
            artifact_id = source_ref
            artifact = connection.execute(
                "SELECT blob_hash,status FROM artifacts WHERE artifact_id=? AND owner_scope=?",
                (artifact_id, row["owner_scope"])).fetchone()
            if (artifact is None
                    or artifact["status"] != "COMMITTED" or artifact["blob_hash"] != row["content_hash"]):
                raise ValidationError("Dream retrieval input is not a current committed Artifact source")
        return result

    def project_inputs(self, connection, work, category):
        return self.project_page(connection, work, category)[0]

    def project_page(self, connection, work, category, scan=None, receipts=()):
        """Keyset pages retain a finite source watermark in existing maintenance progress."""
        if category == 'kb_abstract_split_merge':
            category = 'memory_tree_rebuild'
        scan = dict(scan or {})
        states = ("tombstoned",) if category == "retrieval_tombstone" else (
            ("active", "stale") if category == "memory_tree_rebuild" else ("registered", "stale", "index_required"))
        predicate = (
            "s.deployment_id=? AND s.owner_scope=? AND d.status='active' "
            "AND s.source_kind IN ('memory_record','knowledge_artifact','tool_log') "
            "AND s.status IN (" + ",".join("?" for _ in states) + ")")
        if category == "memory_tree_rebuild":
            predicate += " AND s.source_kind='memory_record'"
        join = (" FROM retrieval_sources s JOIN retrieval_domains d ON d.deployment_id=s.deployment_id "
                "AND d.owner_scope=s.owner_scope AND d.domain_id=s.domain_id WHERE ")
        parameters = (self.store.deployment_id, work["target_scope"], *states)
        if "source_rowid_watermark" not in scan:
            scan["source_rowid_watermark"] = int(connection.execute(
                "SELECT COALESCE(MAX(s.rowid),0)" + join + predicate, parameters).fetchone()[0])
        cursor, watermark = int(scan.get("source_rowid_cursor", 0)), int(scan["source_rowid_watermark"])
        if cursor < 0 or watermark < cursor:
            raise ValidationError("Dream retrieval scan cursor is invalid")
        rows = connection.execute(
            "SELECT s.rowid AS scan_rowid,s.*" + join + predicate
            + " AND s.rowid>? AND s.rowid<=? ORDER BY s.rowid LIMIT 513",
            (*parameters, cursor, watermark)).fetchall()
        more, rows = len(rows) > 512, rows[:512]
        result = []
        seen = {item["source_id"] for item in receipts}
        rebuilt = set(scan.get("rebuilt_domains") or ()) | {
            item["domain_id"] for item in receipts if item["operation"] == "rebuild"}
        for row in rows:
            if row["source_id"] in seen:
                continue
            if category == "memory_tree_rebuild":
                if row["domain_id"] in rebuilt:
                    continue
                rebuilt.add(row["domain_id"])
            self._principal(connection, work, row["domain_id"], category)
            result.append(self._input(connection, row))
        scan.update(source_rowid_cursor=int(rows[-1]["scan_rowid"]) if rows else watermark,
                    has_more=more, scanned_items=int(scan.get("scanned_items", 0)) + len(rows),
                    page=int(scan.get("page", 0)) + 1, rebuilt_domains=sorted(rebuilt))
        return result, scan

    def consume(self, connection, work, category, facts, previous):
        receipts = list(previous.get("retrieval_jobs") or [])
        skipped = int(previous.get("retrieval_skipped_items", 0))
        for fact in facts:
            if fact.get("table") != "retrieval_jobs":
                if fact.get("table") != "dream_task_idempotency":
                    raise ValidationError("Dream retrieval emitted an unsupported effect table")
                continue
            key, values, expected = fact.get("key") or {}, fact.get("values") or {}, fact.get("preconditions") or {}
            source_id = key.get("source_id") or values.get("source_id")
            row = connection.execute(
                "SELECT * FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? AND source_id=?",
                (self.store.deployment_id, work["target_scope"], source_id)).fetchone()
            if row is None:
                raise ValidationError("Dream retrieval source is not owned by the maintenance target")
            self._input(connection, row)
            principal = self._principal(connection, work, row["domain_id"], category)
            if fact.get("operation") == "NOOP":
                if row["status"] != "index_required" or key.get("source_version") != row["source_version"]:
                    raise ValidationError("Dream skipped source does not require an explicit build")
                skipped += 1
                continue
            if (key.get("owner_scope") != row["owner_scope"] or values.get("deployment_id") != self.store.deployment_id
                    or values.get("domain_id") != row["domain_id"]
                    or expected.get("source_version") != row["source_version"]
                    or expected.get("visible_watermark") != row["visible_watermark"]
                    or expected.get("content_hash") != row["content_hash"]
                    or values.get("source_version") != row["source_version"]):
                raise ValidationError("Dream retrieval suggestion differs from committed source identity")
            expected_kind = {"retrieval_incremental": "incremental", "retrieval_tombstone": "delete",
                             "memory_tree_rebuild": "rebuild"}[category]
            expected_operation = "COALESCE_NEWEST_COMMITTED_VERSION" if expected_kind == "incremental" else "INSERT_OR_IGNORE"
            if values.get("kind") != expected_kind or fact.get("operation") != expected_operation:
                raise ValidationError("Dream retrieval action differs from its admitted definition")
            tx = SQLiteRetrievalMaintenanceTransaction(connection, self.store.deployment_id, commit_transaction=False)
            source = tx.source(source_id)
            request = "dream-" + hashlib.sha256((work["maintenance_id"] + "|" + source_id).encode()).hexdigest()
            service = self.retrieval.maintenance_service.with_unit_of_work(
                build_transaction_bound_rag_maintenance_uow(self.store, connection, defer_commit=True),
                audit=SQLiteObservationBridge(self.store, transaction=connection))
            if expected_kind == "rebuild":
                if source.kind is not SourceKind.MEMORY_RECORD:
                    raise ValidationError("Dream memory-tree rebuild requires a real memory source")
                index = tx.active_generation(deployment_id=self.store.deployment_id,
                    owner_scope=source.owner_scope.value, domain_id=source.domain_id)
                if index is None:
                    raise ValidationError("Dream memory-tree rebuild has no active index generation")
                context = MutationContext(principal, request, request, index.index_id, index.guard)
                result = service.rebuild_index(IndexMutationCommand(context, index.index_id,
                    "dream_memory_tree_rebuild", datetime.now(timezone.utc) + timedelta(minutes=10)))
            else:
                context = MutationContext(principal, request, request, source_id, source.guard)
                result = service.admit_source_maintenance(SourceMaintenanceCommand(
                    context, source_id, source.kind, source.source_version, source.visible_watermark,
                    source.content_hash, expected_kind))
            receipt = {"job_id": result.resource_id, "domain_id": row["domain_id"], "source_id": source_id,
                       "owner_scope": row["owner_scope"], "operation": expected_kind,
                       "source_version": row["source_version"], "content_hash": row["content_hash"],
                       "visible_watermark": row["visible_watermark"]}
            if receipt not in receipts:
                receipts.append(receipt)
        completed = 0
        for receipt in receipts:
            self._principal(connection, work, receipt["domain_id"], category)
            source = connection.execute(
                "SELECT source_version,content_hash,visible_watermark FROM retrieval_sources "
                "WHERE deployment_id=? AND owner_scope=? AND source_id=? AND domain_id=?",
                (self.store.deployment_id, work["target_scope"], receipt["source_id"], receipt["domain_id"])).fetchone()
            if source is None or any(source[key] != receipt[key] for key in (
                    "source_version", "content_hash", "visible_watermark")):
                raise ValidationError("Dream admitted source snapshot has changed")
            row = connection.execute(
                "SELECT status,operation,domain_id FROM retrieval_jobs WHERE deployment_id=? "
                "AND owner_scope=? AND job_id=?",
                (self.store.deployment_id, work["target_scope"], receipt["job_id"])).fetchone()
            if row is None or row["operation"] != receipt["operation"] or row["domain_id"] != receipt["domain_id"]:
                raise ValidationError("Dream retrieval job receipt no longer matches its owner")
            if row["status"] in {"failed", "canceled"}:
                raise ValidationError("Dream retrieval worker reached an unsuccessful terminal result")
            completed += int(row["status"] == "succeeded")
        return {"retrieval_jobs": receipts, "retrieval_admitted_items": len(receipts),
                "retrieval_completed_items": completed, "retrieval_skipped_items": skipped,
                "retrieval_pending_items": len(receipts) - completed}
