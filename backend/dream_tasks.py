"""Pure, bounded Dream task catalog and runner.

The runner deliberately does not open SQLite, touch files, emit public SSE, or
perform any other side effect.  It returns domain-event and SQLite-fact
suggestions for ``StandardServices`` to commit in its existing transaction.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence


JsonObject = dict[str, Any]
PreemptCheck = Callable[[], bool]


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _error(code: str, category: str, message: str, *, retryable: bool,
           details: Mapping[str, Any] | None = None) -> JsonObject:
    return {"code": code, "category": category, "message": message,
            "retryable": retryable, "details": dict(details or {})}


def _iso_expired(value: Any, as_of: Any) -> bool:
    """Compare two injected facts; never let wall-clock timing change a retry."""
    if not isinstance(value, str) or not value or not isinstance(as_of, str) or not as_of:
        return False
    try:
        point = datetime.fromisoformat(value.replace("Z", "+00:00"))
        observed = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
        if point.tzinfo is None:
            point = point.replace(tzinfo=timezone.utc)
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        return point <= observed
    except ValueError:
        return False


def _compact(value: Any) -> Any:
    """Deterministically reduce redundant JSON without changing fact meaning."""
    if isinstance(value, dict):
        return {str(key): _compact(item) for key, item in sorted(value.items()) if item is not None}
    if isinstance(value, list):
        result: list[Any] = []
        seen: set[str] = set()
        for item in value:
            normalized = _compact(item)
            fingerprint = _canonical(normalized)
            if fingerprint not in seen:
                seen.add(fingerprint)
                result.append(normalized)
        return result
    if isinstance(value, str):
        return " ".join(value.split())
    return value


@dataclass(frozen=True)
class DreamTaskDefinition:
    definition_id: str
    category: str
    handler: str
    input_projection: str
    artifacts: tuple[str, ...]
    completion_criterion: str
    permission_set: tuple[str, ...] = ("maintenance.read", "maintenance.suggest")
    triggers: tuple[str, ...] = ("manual", "schedule", "idle", "recovery")
    priority: int = 0
    preemptible: bool = True
    max_batch: int = 100
    max_attempts: int = 3

    def public_view(self) -> JsonObject:
        return asdict(self)


class DreamTaskCatalog:
    """Explicit catalog; construction does not register into SQLite on import."""

    def __init__(self, definitions: Iterable[DreamTaskDefinition]):
        self._definitions: dict[str, DreamTaskDefinition] = {}
        for definition in definitions:
            if definition.definition_id in self._definitions:
                raise ValueError(f"duplicate Dream definition: {definition.definition_id}")
            self._definitions[definition.definition_id] = definition

    def list(self) -> list[JsonObject]:
        return [item.public_view() for item in sorted(
            self._definitions.values(), key=lambda item: (item.priority, item.definition_id))]

    def get(self, definition_id: str) -> DreamTaskDefinition:
        try:
            return self._definitions[definition_id]
        except KeyError as exc:
            raise KeyError(f"unknown Dream definition: {definition_id}") from exc

    def definition_for_category(self, category: str) -> DreamTaskDefinition:
        matches = [item for item in self._definitions.values() if item.category == category]
        if not matches:
            raise KeyError(f"unknown Dream category: {category}")
        return sorted(matches, key=lambda item: (item.priority, item.definition_id))[0]


def build_default_catalog() -> DreamTaskCatalog:
    """Return the Standard catalog, including the required concrete categories."""
    definitions = (
        DreamTaskDefinition("dream.maintenance-cleanup", "workspace_cleanup", "maintenance_cleanup",
                            "expired/unreferenced maintenance and workspace facts",
                            ("cleanup_decisions",), "every bounded candidate is retained or cleanup-suggested", max_batch=64),
        DreamTaskDefinition("dream.artifact-wal-recovery", "artifact_wal_recovery", "maintenance_cleanup",
                            "orphan artifact WAL facts", ("recovery_decisions",),
                            "every orphan is retained or recovery-suggested", priority=1, max_batch=32),
        DreamTaskDefinition("dream.memory-compression", "memory_compression", "memory_compression",
                            "scope-visible memory records with source/evidence/conflicts",
                            ("memory_candidates", "compression_audit"),
                            "candidate hash reconciles with normalized source facts", priority=10, max_batch=100),
        DreamTaskDefinition("dream.kb-dag", "kb_dag_cleanup", "kb_dag",
                            "versioned KB nodes/edges at a watermark", ("kb_mutation_facts",),
                            "each mutation retains versions, watermark and supersession", priority=20, max_batch=100),
        DreamTaskDefinition("dream.kb-salience-decay", "kb_salience_decay", "kb_dag",
                            "versioned KB nodes at a watermark", ("kb_mutation_facts",),
                            "decay suggestion has an expected node version", priority=21, max_batch=100),
        DreamTaskDefinition("dream.kb-edge-refine", "kb_edge_refine", "kb_dag",
                            "versioned KB edges at a watermark", ("kb_mutation_facts",),
                            "edge suggestion names both nodes and expected edge version", priority=22, max_batch=100),
        DreamTaskDefinition("dream.kb-abstract-split-merge", "kb_abstract_split_merge", "kb_dag",
                            "versioned KB nodes and explicit supersession", ("kb_mutation_facts",),
                            "split/merge suggestion records every superseded node", priority=23, max_batch=64),
        DreamTaskDefinition("dream.file-searchability", "file_image_index", "file_searchability",
                            "visible current artifact facts", ("derived_index_facts",),
                            "index or cleanup suggestion retains producer/parent/hash", priority=30, max_batch=64),
        DreamTaskDefinition("dream.file-metadata-index", "file_metadata_index", "file_searchability",
                            "current Artifact metadata without document/OCR inference", ("derived_index_facts",),
                            "metadata index retains current owner/version/source hash and provenance", priority=29, max_batch=64),
        DreamTaskDefinition("dream.file-pdf-index", "file_pdf_index", "file_searchability",
                            "visible current PDF artifact facts", ("derived_index_facts",),
                            "index or cleanup suggestion retains producer/parent/hash", priority=31, max_batch=32),
        DreamTaskDefinition("dream.file-office-index", "file_office_index", "file_searchability",
                            "visible current Office artifact facts", ("derived_index_facts",),
                            "index or cleanup suggestion retains producer/parent/hash", priority=32, max_batch=32),
        DreamTaskDefinition("dream.file-media-index", "file_media_index", "file_searchability",
                            "visible current media artifact facts", ("derived_index_facts",),
                            "index or cleanup suggestion retains producer/parent/hash", priority=33, max_batch=16),
        DreamTaskDefinition("dream.file-derived-index-cleanup", "file_derived_index_cleanup", "file_searchability",
                            "deleted/hidden/replaced artifact facts", ("derived_index_cleanup_facts",),
                            "every stale derived row has a fenced cleanup suggestion", priority=34, max_batch=100),
        DreamTaskDefinition("dream.retrieval-incremental", "retrieval_incremental", "retrieval_maintenance",
                            "committed ordinary memory, knowledge and raw tool-log source events",
                            ("retrieval_job_intents",),
                            "newest committed source watermark has one idempotent fenced maintenance intent",
                            priority=40, max_batch=100),
        DreamTaskDefinition("dream.retrieval-tombstone", "retrieval_tombstone", "retrieval_maintenance",
                            "tombstoned or permission-revoked retrieval sources",
                            ("retrieval_delete_intents",),
                            "query ineligibility precedes a prioritized physical deletion intent",
                            priority=4, max_batch=100),
        DreamTaskDefinition("dream.memory-tree-rebuild", "memory_tree_rebuild", "retrieval_maintenance",
                            "committed cited memory and raw-log watermarks",
                            ("memory_tree_rebuild_intents",),
                            "rebuildable summaries retain source citations and never replace raw facts",
                            priority=41, max_batch=64),
    )
    return DreamTaskCatalog(definitions)


class DreamTaskRunner:
    """Run one deterministic batch and return commit suggestions to the caller."""

    def __init__(self, catalog: DreamTaskCatalog | None = None):
        self.catalog = catalog or build_default_catalog()

    def run(self, definition_id: str, *, owner_scope: str, items: Sequence[Mapping[str, Any]],
            idempotency_key: str, checkpoint: Mapping[str, Any] | None = None,
            batch_size: int | None = None, attempt: int = 1,
            foreground_preempt_requested: PreemptCheck | None = None,
            category: str | None = None) -> JsonObject:
        try:
            definition = self.catalog.get(definition_id)
        except KeyError:
            try:
                definition = self.catalog.definition_for_category(str(category or ""))
            except KeyError:
                return self._failed(definition_id, owner_scope, idempotency_key,
                                    _error("DREAM_DEFINITION_NOT_FOUND", "not_found",
                                           "Dream task definition was not found", retryable=False))
        if not owner_scope or not idempotency_key:
            return self._failed(definition_id, owner_scope, idempotency_key,
                                _error("DREAM_INVOCATION_INVALID", "validation",
                                       "owner_scope and idempotency_key are required", retryable=False))
        if definition.handler == 'kb_dag':
            return self._failed(definition_id, owner_scope, idempotency_key,
                _error('DREAM_HANDLER_UNBOUND', 'dependency',
                       'Knowledge-graph semantic maintenance has no bound worker; existing graph contents are preserved.',
                       retryable=False, details={'category': definition.category,
                                                'mutation_proposed': False}))
        if attempt < 1 or attempt > definition.max_attempts:
            error = _error("DREAM_RETRY_EXHAUSTED", "recovery", "bounded retry limit was exceeded",
                           retryable=False, details={"attempt": attempt, "max_attempts": definition.max_attempts})
            result = self._failed(definition_id, owner_scope, idempotency_key, error)
            result["sqlite_facts"].append({"table": "maintenance_circuits", "operation": "UPSERT",
                                            "key": {"definition_id": definition_id,
                                                    "target_scope": owner_scope},
                                            "values": {"status": "OPEN", "reason": error["code"],
                                                       "global": False, "recovery": "operator_or_ttl"}})
            return result

        snapshot = [dict(item) for item in items]
        input_fingerprint = _digest({"definition_id": definition_id, "owner_scope": owner_scope,
                                     "items": snapshot})
        checkpoint = dict(checkpoint or {})
        prior_fingerprint = checkpoint.get("input_fingerprint")
        if prior_fingerprint and prior_fingerprint != input_fingerprint:
            return self._failed(definition_id, owner_scope, idempotency_key,
                                _error("DREAM_CHECKPOINT_INPUT_MISMATCH", "concurrency",
                                       "checkpoint does not belong to this input snapshot", retryable=False,
                                       details={"checkpoint_fingerprint": prior_fingerprint,
                                                "input_fingerprint": input_fingerprint}))
        cursor = checkpoint.get("cursor", 0)
        if not isinstance(cursor, int) or cursor < 0 or cursor > len(snapshot):
            return self._failed(definition_id, owner_scope, idempotency_key,
                                _error("DREAM_CHECKPOINT_INVALID", "validation",
                                       "checkpoint cursor is outside the input snapshot", retryable=False))
        try:
            limit = min(definition.max_batch, max(1, int(batch_size or definition.max_batch)))
        except (TypeError, ValueError):
            return self._failed(definition_id, owner_scope, idempotency_key,
                                _error("DREAM_BATCH_SIZE_INVALID", "validation",
                                       "batch_size must be an integer", retryable=False))
        token = _digest({"scope": owner_scope, "definition_id": definition_id,
                         "idempotency_key": idempotency_key})
        if checkpoint.get("completed") is True and cursor == len(snapshot):
            return self._envelope(definition, owner_scope, token, "COMPLETED", checkpoint,
                                  [], [], [], deduplicated=True)
        preempted = self._check_preempt(foreground_preempt_requested)
        if preempted is not None:
            return self._preempted(definition, owner_scope, token, cursor, input_fingerprint,
                                   attempt, preempted)

        facts: list[JsonObject] = []
        events: list[JsonObject] = []
        errors: list[JsonObject] = []
        end = min(cursor + limit, len(snapshot))
        for position in range(cursor, end):
            preempted = self._check_preempt(foreground_preempt_requested)
            if preempted is not None:
                next_checkpoint = self._checkpoint(position, input_fingerprint, token, attempt, False)
                result = self._envelope(definition, owner_scope, token, "WAITING", next_checkpoint,
                                        facts, events, errors, deduplicated=False)
                result["preempted"] = True
                result["preempt_reason"] = preempted
                result["events"].append(self._event(token, "dream.preempted",
                                                     {"cursor": position, "reason": preempted}))
                return result
            try:
                item_facts, item_events = self._process(definition, owner_scope, snapshot[position], token)
                facts.extend(item_facts)
                events.extend(item_events)
            except (KeyError, TypeError, ValueError) as exc:
                errors.append(_error("DREAM_ITEM_INVALID", "validation", str(exc), retryable=False,
                                     details={"cursor": position, "item_fingerprint": _digest(snapshot[position])}))

        completed = end == len(snapshot)
        next_checkpoint = self._checkpoint(end, input_fingerprint, token, attempt, completed)
        status = ("WAITING" if not completed else
                  "COMPLETED" if not errors else
                  "PARTIAL" if facts else "FAILED")
        events.append(self._event(token, "dream.completed" if status == "COMPLETED" else "dream.batch_progressed",
                                  {"cursor": end, "input_count": len(snapshot), "status": status,
                                   "error_count": len(errors), "user_contract_completed": False}))
        facts.append({"table": "dream_task_idempotency", "operation": "UPSERT",
                      "key": {"idempotency_token": token},
                      "values": {"definition_id": definition_id, "owner_scope": owner_scope,
                                 "input_fingerprint": input_fingerprint, "checkpoint": next_checkpoint,
                                 "status": status},
                      "preconditions": {"same_token_requires_same_input_fingerprint": True}})
        return self._envelope(definition, owner_scope, token, status, next_checkpoint,
                              facts, events, errors, deduplicated=False)

    @staticmethod
    def _checkpoint(cursor: int, fingerprint: str, token: str, attempt: int, completed: bool) -> JsonObject:
        return {"cursor": cursor, "input_fingerprint": fingerprint, "idempotency_token": token,
                "attempt": attempt, "completed": completed, "resume_required": not completed}

    @staticmethod
    def _check_preempt(callback: PreemptCheck | None) -> str | None:
        if callback is None:
            return None
        try:
            return "foreground_admitted" if callback() else None
        except Exception as exc:  # callback is an injected availability boundary
            return f"preempt_check_unavailable:{type(exc).__name__}"

    def _process(self, definition: DreamTaskDefinition, owner_scope: str,
                 item: JsonObject, token: str) -> tuple[list[JsonObject], list[JsonObject]]:
        handler = {
            "maintenance_cleanup": self._maintenance_cleanup,
            "memory_compression": self._memory_compression,
            "kb_dag": self._kb_dag,
            "file_searchability": self._file_searchability,
            "retrieval_maintenance": self._retrieval_maintenance,
        }[definition.handler]
        return handler(definition, owner_scope, item, token)

    def _maintenance_cleanup(self, definition: DreamTaskDefinition, owner_scope: str,
                             item: JsonObject, token: str) -> tuple[list[JsonObject], list[JsonObject]]:
        record_id = str(item.get("id") or item.get("maintenance_id") or item.get("artifact_id") or "")
        if not record_id:
            raise ValueError("maintenance cleanup item requires id")
        if definition.category in {"artifact_wal_recovery", "workspace_cleanup"} and item.get("source_snapshot") is not None:
            recover = definition.category == "artifact_wal_recovery"
            operation = "RECOVER_ARTIFACT_WRITE" if recover else "DELETE_WHERE_VERSION"
            fact = {"table": item["table"], "operation": operation,
                    "key": {"id": record_id, "owner_scope": owner_scope},
                    "preconditions": {"source_fingerprint": item["source_fingerprint"]},
                    "values": {"source_snapshot": item["source_snapshot"]}}
            return [fact], [self._event(token, "dream.storage_suggested",
                {"record_id": record_id, "category": definition.category})]
        state = str(item.get("status") or "").upper()
        protected = bool(item.get("legal_hold") or item.get("referenced_by") or item.get("active_chain"))
        eligible = not protected and (state in {"EXPIRED", "ORPHANED", "DELETED", "CANDIDATE"}
                                      or _iso_expired(item.get("expires_at"), item.get("evaluation_time")))
        decision = "DELETE_WHERE_VERSION" if eligible else "RETAIN"
        fact = {"table": str(item.get("table") or "maintenance_work"), "operation": decision,
                "key": {"id": record_id, "owner_scope": owner_scope},
                "preconditions": {"expected_version": item.get("version"), "not_referenced": True,
                                  "not_legal_hold": True},
                "values": {"reason": "expired_unreferenced" if eligible else "protected_or_current"}}
        return [fact], [self._event(token, "dream.cleanup_suggested",
                                    {"record_id": record_id, "eligible": eligible,
                                     "category": definition.category})]

    def _memory_compression(self, definition: DreamTaskDefinition, owner_scope: str,
                            item: JsonObject, token: str) -> tuple[list[JsonObject], list[JsonObject]]:
        memory_id = str(item.get("memory_id") or item.get("id") or "")
        source, evidence = item.get("source"), item.get("evidence")
        if not memory_id or not isinstance(source, str) or not isinstance(evidence, list):
            raise ValueError("memory compression requires memory_id, source and evidence[]")
        scope = str(item.get("scope") or owner_scope)
        if scope != owner_scope and not scope.startswith(owner_scope + "/"):
            raise ValueError("memory scope is outside owner_scope")
        if str(item.get("status") or "").upper() != "COMMITTED":
            fact = {"table": "memories", "operation": "NOOP", "key": {"memory_id": memory_id},
                    "values": {"reason": "unreviewed_memory_not_promoted", "status": item.get("status")}}
            return [fact], [self._event(token, "dream.memory_skipped",
                                        {"memory_id": memory_id, "reason": "not_committed"})]
        payload = _compact(item.get("payload") or {})
        candidate = {"scope": scope, "kind": item.get("kind"), "source": source,
                     "source_memory_ids": [memory_id], "evidence": evidence,
                     "conflicts": list(item.get("conflicts") or []), "payload": payload,
                     "status": "CANDIDATE", "producer": definition.definition_id}
        candidate["content_hash"] = _digest(candidate)
        fact = {"table": "memories", "operation": "INSERT_OR_IGNORE",
                "key": {"content_hash": candidate["content_hash"], "owner_scope": owner_scope},
                "values": candidate,
                "preconditions": {"source_status": "COMMITTED", "candidate_status": "CANDIDATE",
                                  "requires_review_before_commit": True}}
        return [fact], [self._event(token, "memory.candidate_suggested",
                                    {"source_memory_id": memory_id,
                                     "candidate_hash": candidate["content_hash"]})]

    def _kb_dag(self, definition: DreamTaskDefinition, owner_scope: str,
                item: JsonObject, token: str) -> tuple[list[JsonObject], list[JsonObject]]:
        # Incrementing a version and copying a few fields does not implement
        # graph cleanup, salience decay, edge refinement or semantic merging.
        raise ValueError('Knowledge-graph semantic worker is not bound')

    def _file_searchability(self, definition: DreamTaskDefinition, owner_scope: str,
                            item: JsonObject, token: str) -> tuple[list[JsonObject], list[JsonObject]]:
        artifact_id = str(item.get("artifact_id") or item.get("id") or "")
        version = item.get("version")
        if not artifact_id or not isinstance(version, int):
            raise ValueError("file searchability requires artifact_id and integer version")
        visible = bool(item.get("visible", False))
        current = item.get("current_version", version) == version
        active = str(item.get("status") or "ACTIVE").upper() not in {"DELETED", "REVOKED"}
        producer = str(item.get("producer") or definition.definition_id)
        parent = str(item.get("parent_artifact_id") or artifact_id)
        content_hash = str(item.get("content_hash") or "")
        if not visible or not current or not active:
            fact = {"table": "artifact_search_index", "operation": "DELETE_WHERE_VERSION",
                    "key": {"artifact_id": artifact_id, "owner_scope": owner_scope},
                    "preconditions": {"indexed_source_version": version},
                    "values": {"reason": "source_deleted_hidden_or_replaced", "producer": producer,
                               "parent_artifact_id": parent, "source_hash": content_hash}}
            return [fact], [self._event(token, "dream.file_index_cleanup_suggested",
                                        {"artifact_id": artifact_id, "source_version": version})]
        if not content_hash:
            raise ValueError("visible current artifact requires content_hash")
        if definition.category in {'file_pdf_index', 'file_image_index', 'file_office_index', 'file_media_index'}:
            if (item.get('content_outcome') == 'NO_EXTRACTABLE_TEXT'
                    and item.get('inspection_complete') is True and item.get('content_ready') is False
                    and item.get('execution_id') and not item.get('retrieval_source_id') and not item.get('text_hash')):
                # The maintenance owner validates this exact OCR receipt before
                # committing events. No text-index mutation is proposed here.
                return [], [self._event(token, 'dream.file_no_text_observed',
                    {'artifact_id': artifact_id, 'source_version': version,
                     'execution_id': item['execution_id'], 'content_outcome': 'NO_EXTRACTABLE_TEXT'})]
            if item.get('content_ready') is not True or not item.get('retrieval_source_id') or not item.get('text_hash'):
                raise ValueError('Real extracted content has not reached the retrieval consumer')
        derived = {"artifact_id": artifact_id, "source_version": version,
                   "mime_type": item.get("mime_type"), "producer": producer,
                   "parent_artifact_id": parent, "source_hash": content_hash,
                   "text_hash": item.get("text_hash"), "thumbnail_hash": item.get("thumbnail_hash"),
                   "visibility_fingerprint": item.get("visibility_fingerprint")}
        derived["index_hash"] = _digest(derived)
        fact = {"table": "artifact_search_index", "operation": "UPSERT",
                "key": {"artifact_id": artifact_id, "owner_scope": owner_scope}, "values": derived,
                "preconditions": {"source_version": version, "visible": True,
                                  "source_hash": content_hash}}
        return [fact], [self._event(token, "dream.file_index_suggested",
                                    {"artifact_id": artifact_id, "source_version": version,
                                     "index_hash": derived["index_hash"], "producer": producer,
                                     "parent_artifact_id": parent, "source_hash": content_hash})]

    def _retrieval_maintenance(self, definition: DreamTaskDefinition, owner_scope: str,
                               item: JsonObject, token: str) -> tuple[list[JsonObject], list[JsonObject]]:
        source_id = str(item.get("source_id") or "")
        source_kind = str(item.get("source_kind") or "")
        domain_id = str(item.get("domain_id") or "")
        deployment_id = str(item.get("deployment_id") or "")
        source_version = item.get("source_version")
        watermark = item.get("visible_watermark")
        content_hash = str(item.get("content_hash") or "")
        scope = str(item.get("owner_scope") or owner_scope)
        if (not source_id or not domain_id or not deployment_id or scope != owner_scope
                or not isinstance(source_version, int) or source_version < 1
                or not isinstance(watermark, int) or watermark < 0
                or len(content_hash) != 64):
            raise ValueError("retrieval maintenance requires exact bounded source identity, version, watermark and hash")
        if definition.category == "retrieval_incremental":
            if source_kind not in {"memory_record", "knowledge_artifact", "tool_log"}:
                raise ValueError("automatic retrieval maintenance excludes project documents and unknown source kinds")
            if bool(item.get("large_document")) or str(item.get("state")) == "index_required":
                fact = {"table": "retrieval_jobs", "operation": "NOOP",
                        "key": {"source_id": source_id, "source_version": source_version},
                        "values": {"reason": "explicit_retrieval_build_index_required",
                                   "automatic": False}}
                return [fact], [self._event(token, "retrieval.explicit_build_required",
                                            {"source_id": source_id, "source_version": source_version})]
            if source_kind == "tool_log" and not all(item.get(key) is not None for key in (
                    "operation_id", "event_type", "correlation_id", "tool_id", "event_sequence")):
                raise ValueError("raw tool-log maintenance requires exact operation/event/correlation/tool identity")
            job_key = _digest({"deployment_id": deployment_id, "owner_scope": scope,
                               "domain_id": domain_id, "source_id": source_id,
                               "source_version": source_version, "kind": "incremental"})
            fact = {"table": "retrieval_jobs", "operation": "COALESCE_NEWEST_COMMITTED_VERSION",
                    "key": {"job_key": job_key, "source_id": source_id, "owner_scope": scope},
                    "preconditions": {"committed": True, "source_version": source_version,
                                      "visible_watermark": watermark, "content_hash": content_hash},
                    "values": {"kind": "incremental", "state": "queued", "automatic": True,
                               "deployment_id": deployment_id, "domain_id": domain_id,
                               "source_version": source_version, "visible_watermark": watermark,
                               "priority": "normal", "raw_fact_authoritative": source_kind == "tool_log"}}
            return [fact], [self._event(token, "retrieval.incremental_maintenance_suggested",
                                        {"source_id": source_id, "source_version": source_version,
                                         "visible_watermark": watermark, "job_key": job_key})]
        priority = "tombstone" if definition.category == "retrieval_tombstone" else "memory_tree"
        job_key = _digest({"deployment_id": deployment_id, "owner_scope": scope,
                           "domain_id": domain_id, "source_id": source_id,
                           "source_version": source_version, "kind": priority})
        fact = {"table": "retrieval_jobs", "operation": "INSERT_OR_IGNORE",
                "key": {"job_key": job_key, "owner_scope": scope},
                "preconditions": {"source_version": source_version,
                                  "visible_watermark": watermark, "content_hash": content_hash},
                "values": {"kind": "delete" if priority == "tombstone" else "rebuild",
                           "state": "queued", "deployment_id": deployment_id,
                           "domain_id": domain_id, "source_id": source_id,
                           "source_version": source_version, "priority": priority,
                           "raw_fact_preserved": priority == "memory_tree"}}
        event_type = ("retrieval.tombstone_deletion_suggested" if priority == "tombstone"
                      else "retrieval.memory_tree_rebuild_suggested")
        return [fact], [self._event(token, event_type,
                                    {"source_id": source_id, "source_version": source_version,
                                     "visible_watermark": watermark, "job_key": job_key})]

    @staticmethod
    def _event(token: str, event_type: str, payload: Mapping[str, Any]) -> JsonObject:
        return {"stream_id": f"dream-task:{token}", "event_type": event_type,
                "actor_id": "agent:dream", "payload": dict(payload), "public_sse": False}

    def _preempted(self, definition: DreamTaskDefinition, owner_scope: str, token: str,
                   cursor: int, fingerprint: str, attempt: int, reason: str) -> JsonObject:
        checkpoint = self._checkpoint(cursor, fingerprint, token, attempt, False)
        result = self._envelope(definition, owner_scope, token, "WAITING", checkpoint,
                                [], [self._event(token, "dream.preempted",
                                                {"cursor": cursor, "reason": reason})], [], False)
        result.update({"preempted": True, "preempt_reason": reason})
        return result

    @staticmethod
    def _envelope(definition: DreamTaskDefinition, owner_scope: str, token: str,
                  status: str, checkpoint: Mapping[str, Any], facts: list[JsonObject],
                  events: list[JsonObject], errors: list[JsonObject],
                  deduplicated: bool) -> JsonObject:
        return {"definition_id": definition.definition_id, "category": definition.category,
                "owner_scope": owner_scope, "status": status, "preemptible": definition.preemptible,
                "idempotency_token": token, "deduplicated": deduplicated,
                "checkpoint": dict(checkpoint), "sqlite_facts": facts,
                "events": events, "errors": errors, "external_side_effects": []}

    def _failed(self, definition_id: str, owner_scope: str, idempotency_key: str,
                error: JsonObject) -> JsonObject:
        token = _digest({"scope": owner_scope, "definition_id": definition_id,
                         "idempotency_key": idempotency_key})
        return {"definition_id": definition_id, "owner_scope": owner_scope, "status": "FAILED",
                "idempotency_token": token, "deduplicated": False, "checkpoint": {},
                "sqlite_facts": [],
                "events": [self._event(token, "dream.failed", {"error": error})],
                "errors": [error], "external_side_effects": []}


__all__ = ["DreamTaskCatalog", "DreamTaskDefinition", "DreamTaskRunner", "build_default_catalog"]
