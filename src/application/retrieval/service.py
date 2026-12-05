"""CMP-07 retrieval lifecycle and hybrid query orchestration through declared ports."""

from __future__ import annotations

from dataclasses import asdict, replace
from copy import copy
from datetime import datetime, timedelta
import hashlib
import json
import math
from typing import Iterable, Mapping

from src.domain.retrieval import (AuthorityKind, Candidate, Chunk, Citation, Guard, HybridFusionPolicy,
                                  IdempotencyBinding, IdempotencyConflict, IndexGeneration, IndexState,
                                  JobCheckpoint, JobKind, JobState, LargeDocumentPolicy, NotFound,
                                  OwnerScope, ProviderContractError, QueryMode, RankedCandidate, RetrievalEvent,
                                  RawFactIdentity, RetrievalJob, RetrievalLimits, RetrievalSource, SourceKind, SourceState,
                                  ValidationError, VersionConflict, canonical_hash, exact_int, exact_string, stable_id)

from .commands import (BuildIndexCommand, IndexMutationCommand, JobExecutionResult, JobMutationCommand,
                       MaintenanceResult, MutationContext, QueryCommand, QueryHit, QueryResult,
                       CommittedSourceReplacement, RefreshSourceCommand, RegisterSourceCommand, SourceEventCommand, SourceMaintenanceCommand, SourceMutationCommand)
from .ports import (EmbeddingPort, FullTextIndexPort, HelperPort, ParserBlock, ParserPort,
                     ProviderAttemptContext, ProviderEffectClass, ProviderEffectIntent,
                     ProviderEffectOutcome,
                     ProviderReceipt, SearchReceipt,
                     RetrievalAuditPort, RetrievalAuthorizationPort, RetrievalClockPort,
                     RetrievalTransactionPort, RetrievalUnitOfWorkPort, SourceContentPort, VectorIndexPort)


READ_PERMISSION = "retrieval.read"
WRITE_PERMISSION = "retrieval.write"
ADMIN_PERMISSION = "retrieval.admin"


class RetrievalIndexMaintenanceService:
    def __init__(self, *, unit_of_work: RetrievalUnitOfWorkPort, content: SourceContentPort,
                 parser: ParserPort, embedding: EmbeddingPort, vector: VectorIndexPort,
                 full_text: FullTextIndexPort, authorization: RetrievalAuthorizationPort,
                 clock: RetrievalClockPort, audit: RetrievalAuditPort | None = None,
                 helper: HelperPort | None = None, limits: RetrievalLimits | None = None,
                 large_policy: LargeDocumentPolicy | None = None,
                 fusion_policy: HybridFusionPolicy | None = None) -> None:
        required = (unit_of_work, content, parser, embedding, vector, full_text, authorization, clock)
        if any(item is None for item in required):
            raise ValidationError("all retrieval execution ports are required")
        self._uow = unit_of_work
        self._content = content
        self._parser = parser
        self._embedding = embedding
        self._vector = vector
        self._fts = full_text
        self._authorization = authorization
        self._clock = clock
        self._audit = audit
        self._helper = helper
        self._limits = limits or RetrievalLimits()
        self._large = large_policy or LargeDocumentPolicy()
        self._fusion = fusion_policy or HybridFusionPolicy()
        self._queued_probe_after = None

    def embedding_readiness(self) -> dict:
        """Observe the composed provider without starting inference or network IO."""
        observe = getattr(self._embedding, "readiness", None)
        if not callable(observe):
            return {"state": "not_ready", "semantic": False}
        try:
            value = observe()
        except Exception:
            return {"state": "not_ready", "semantic": False}
        return value if type(value) is dict else {"state": "not_ready", "semantic": False}

    def embedding_configuration(self) -> dict:
        configured = getattr(self._embedding, "configured_identity", None)
        return configured() if callable(configured) else self.embedding_readiness()

    def probe_embedding(self) -> dict:
        """Explicit health probe used by a scheduled job, separate from status reads."""
        probe = getattr(self._embedding, "probe", None)
        return probe() if callable(probe) else self.embedding_readiness()

    def with_unit_of_work(self, unit_of_work: RetrievalUnitOfWorkPort, *, audit=None):
        """Bind the same maintenance owner ports to a caller's admission transaction."""
        if unit_of_work is None:
            raise ValidationError("maintenance unit of work is required")
        bound = copy(self)
        bound._uow = unit_of_work
        if audit is not None:
            bound._audit = audit
        return bound

    def consume_queued_rebuilds(self, *, limit: int = 1, stop_event=None) -> dict:
        """One bounded scheduler tick, using durable admission and the existing worker."""
        if type(limit) is not int or not 1 <= limit <= 10:
            raise ValidationError("rebuild worker batch is outside bounds")
        now = self._now()
        candidates = self._uow.queued_rebuilds(now=now, limit=limit)
        if not candidates:
            return {"state": "idle", "jobs": []}
        indexing = any(job.kind is not JobKind.DELETE for job, _ in candidates)
        observed = self.embedding_readiness() if indexing else {}
        if indexing and (observed.get("state") != "ready" or observed.get("semantic") is not True):
            if self._queued_probe_after is None or now >= self._queued_probe_after:
                self._queued_probe_after = now + timedelta(seconds=5)
                observed = self.probe_embedding()
        fields = ("provider_id", "model_id", "model_version", "normalization", "dimensions")
        provider_ready = (observed.get("state") == "ready" and observed.get("semantic") is True
                          and all(key in observed for key in fields))
        results = []
        for job, principal in candidates:
            if job.kind is not JobKind.DELETE and not provider_ready:
                results.append({"job_id": job.job_id, "state": "waiting_provider"})
                continue
            worker = copy(self)
            worker._uow = self._uow.for_authorized_rebuild(
                job.job_id, principal, stop_event=stop_event)
            try:
                if job.can_renew_automatic_window(worker._now()):
                    with worker._uow as tx:
                        current = tx.job(job.job_id)
                        if current != job:
                            raise VersionConflict('job changed before automatic window renewal')
                        renewed_at = worker._now()
                        renewed = job.renew_automatic_window(job.guard, now=renewed_at,
                            deadline=renewed_at + timedelta(minutes=10))
                        tx.save_job_cas(expected=job, replacement=renewed)
                        tx.append_events((worker._event(tx, worker._job_context(principal, job), renewed,
                            'retrieval.job.execution_window_renewed',
                            (('reason_code', 'EXPIRED_WITHOUT_PROVIDER_IO'),
                             ('prior_state', job.state.value), ('prior_deadline', job.deadline.isoformat()),
                             ('deadline', renewed.deadline.isoformat()))),))
                        tx.commit()
                        job = renewed
                if job.state is not JobState.QUEUED:
                    worker.recover_expired_jobs(principal, (job,), limit=1)
                    with worker._uow as tx:
                        job = tx.job(job.job_id)
                    if job.state is not JobState.QUEUED:
                        results.append({"job_id": job.job_id, "state": job.state.value,
                                        "reason": "reconciliation_required"})
                        continue
                result = (worker.execute_cleanup_job(job.job_id, principal)
                          if job.kind is JobKind.DELETE else
                          worker.execute_index_job(job.job_id, principal,
                              parser_policy_version="parser-v1", chunk_policy_version="chunk-v1",
                              index_policy_version="index-v1", **{key: observed[key] for key in fields}))
                results.append({"job_id": job.job_id, "state": result.result.state,
                                "chunk_count": result.chunk_count})
            except Exception as exc:
                results.append({"job_id": job.job_id, "state": "blocked",
                                "reason": type(exc).__name__})
        return {"state": ("waiting_provider" if results and all(
                    item["state"] == "waiting_provider" for item in results) else
                    "degraded" if any(item["state"] != "succeeded" for item in results) else "ready"),
                "jobs": results}

    def _now(self):
        value = self._clock.now()
        if value.tzinfo is None:
            raise ProviderContractError("clock returned a naive timestamp")
        return value

    @staticmethod
    def _result(resource: object, kind: str, *, replayed: bool = False) -> MaintenanceResult:
        resource_id = resource.resource_id
        exact_string(resource_id, "resource.resource_id")
        owner = getattr(resource, "owner_scope")
        state = getattr(resource, "state")
        domain = getattr(resource, "domain_id", None)
        result = MaintenanceResult(kind, resource_id, getattr(resource, "version"), state.value,
                                   getattr(resource, "deployment_id"), owner.value, domain, "", replayed)
        fingerprint = canonical_hash({"kind": result.kind, "resource_id": result.resource_id,
                                      "version": result.version, "state": result.state,
                                      "deployment_id": result.deployment_id, "owner_scope": result.owner_scope,
                                      "domain_id": result.domain_id})
        return replace(result, fingerprint=fingerprint)

    @staticmethod
    def _request_hash(operation: str, context: MutationContext, fields: Mapping[str, object]) -> str:
        return canonical_hash({"operation": operation, "principal_id": context.principal.principal_id,
                               "deployment_id": context.principal.deployment_id,
                               "owner_scope": context.principal.owner_scope.value,
                               "resource_id": context.requested_resource_id,
                               "guard": list(context.guard.__dict__.values()) if hasattr(context.guard, "__dict__") else [
                                   context.guard.resource_version, context.guard.source_version, context.guard.generation,
                                   context.guard.activation_epoch, context.guard.lease_epoch, context.guard.fencing_token],
                               "fields": fields})

    @staticmethod
    def _replay(tx: RetrievalTransactionPort, context: MutationContext, *, operation: str,
                domain_id: str, source_version: int, generation: int, request_hash: str) -> object | None:
        binding = tx.idempotency(principal_id=context.principal.principal_id, key=context.idempotency_key)
        if binding is None:
            return None
        if (type(binding) is not IdempotencyBinding or not binding.matches(principal=context.principal,
                operation=operation, resource_id=context.requested_resource_id, domain_id=domain_id,
                source_version=source_version, generation=generation, request_hash=request_hash)):
            raise IdempotencyConflict()
        return binding.response

    def _finish(self, tx: RetrievalTransactionPort, context: MutationContext, *, operation: str,
                domain_id: str, source_version: int, generation: int, request_hash: str,
                result: MaintenanceResult, events: tuple[RetrievalEvent, ...]) -> MaintenanceResult:
        tx.append_events(events)
        tx.save_idempotency(IdempotencyBinding(context.principal.principal_id,
            context.principal.deployment_id, context.principal.owner_scope, context.idempotency_key,
            operation, context.requested_resource_id, domain_id, source_version, generation,
            request_hash, result))
        tx.commit()
        self._emit_audit(operation, result, replayed=False)
        return result

    def _event(self, tx: RetrievalTransactionPort, context: MutationContext, resource: object,
               event_type: str, attributes: tuple[tuple[str, str | int | bool], ...] = ()) -> RetrievalEvent:
        resource_id = resource.resource_id
        exact_string(resource_id, "resource.resource_id")
        stream_id = f"retrieval:{resource_id}"
        sequence = tx.next_stream_sequence(stream_id)
        return RetrievalEvent(stable_id("evt", stream_id, sequence, event_type), stream_id, sequence,
            event_type, context.correlation_id, getattr(resource, "deployment_id"),
            getattr(resource, "owner_scope"), resource_id, getattr(resource, "version"), self._now(), attributes)

    def _emit_audit(self, operation: str, result: MaintenanceResult, *, replayed: bool) -> None:
        if self._audit is not None:
            self._audit.emit({"component_id": "CMP-07", "operation": operation,
                              "resource_id": result.resource_id, "version": result.version,
                              "state": result.state, "replayed": replayed})

    @staticmethod
    def _authority(kind: SourceKind) -> AuthorityKind:
        if kind is SourceKind.TOOL_LOG:
            return AuthorityKind.RAW_IMMUTABLE_OPERATION_LOG
        if kind is SourceKind.MEMORY_RECORD:
            return AuthorityKind.REBUILDABLE_MEMORY_TREE
        return AuthorityKind.IMMUTABLE_SOURCE_CONTENT

    def register_source(self, command: RegisterSourceCommand) -> MaintenanceResult:
        if type(command) is not RegisterSourceCommand or type(command.context) is not MutationContext:
            raise ValidationError("command must be an exact RegisterSourceCommand")
        c = command.context
        c.principal.require(deployment_id=c.principal.deployment_id, owner_scope=c.principal.owner_scope,
                            permission=WRITE_PERMISSION, domains=(command.domain_id,))
        if c.guard != Guard(0, command.source_version, 0, 1, 0, 0):
            raise VersionConflict("source creation guard is invalid")
        large, reasons = self._large.classify(byte_count=command.byte_count,
            estimated_tokens=command.estimated_tokens, pages=command.pages,
            estimated_chunks=command.estimated_chunks, mime=command.mime)
        operation = "retrieval.source.register"
        request_hash = self._request_hash(operation, c, {"source_kind": command.source_kind.value,
            "source_ref": command.source_ref, "source_version": command.source_version,
            "domain_id": command.domain_id, "content_hash": command.content_hash,
            "byte_count": command.byte_count, "mime": command.mime, "large": large,
            "policy_version": self._large.version})
        with self._uow as tx:
            replay = self._replay(tx, c, operation=operation, domain_id=command.domain_id,
                                  source_version=command.source_version, generation=0, request_hash=request_hash)
            if replay is not None:
                if type(replay) is not MaintenanceResult:
                    raise IdempotencyConflict()
                self._emit_audit(operation, replay, replayed=True)
                return replace(replay, replayed=True)
            if tx.source(c.requested_resource_id) is not None:
                raise VersionConflict("source already exists without an exact idempotency replay")
            source = RetrievalSource(c.requested_resource_id, c.principal.deployment_id,
                c.principal.owner_scope, command.domain_id, command.source_kind, command.source_ref,
                command.mime, command.byte_count, command.content_hash, command.source_version,
                command.visible_watermark, command.classification, self._authority(command.source_kind),
                SourceState.INDEX_REQUIRED if large else SourceState.REGISTERED, 1, 1, 0, 0,
                self._large.version, large)
            tx.save_source(source)
            events = [self._event(tx, c, source, "retrieval.source.registered",
                                  (("large_document", large), ("policy_version", self._large.version)))]
            if not large:
                job = self._new_job(source, JobKind.INCREMENTAL, operation_id=c.correlation_id,
                                    index_id=stable_id("idx", source.deployment_id, source.owner_scope.value, source.domain_id),
                                    generation=1, deadline=self._now() + timedelta(minutes=10))
                tx.save_job(job)
                events.append(self._event(tx, c, job, "retrieval.job.queued", (("automatic", True),)))
            result = self._result(source, "retrieval_source")
            return self._finish(tx, c, operation=operation, domain_id=command.domain_id,
                source_version=command.source_version, generation=0, request_hash=request_hash,
                result=result, events=tuple(events))

    def accept_source_event(self, command: SourceEventCommand) -> MaintenanceResult:
        if type(command) is not SourceEventCommand:
            raise ValidationError("exact typed source event is required")
        return self._refresh_committed_source(command, "retrieval.source.incremental")

    def refresh_source(self, command: RefreshSourceCommand) -> MaintenanceResult:
        if type(command) is not RefreshSourceCommand:
            raise ValidationError("exact typed source refresh is required")
        return self._refresh_committed_source(command, "retrieval.source.refresh")

    def _refresh_committed_source(self, command, operation: str) -> MaintenanceResult:
        c = command.context
        replacement = command.committed_source
        if replacement is not None and type(replacement) is not CommittedSourceReplacement:
            raise ValidationError("committed source identity must use the declared type")
        fields = asdict(command)
        fields.pop("context")
        if type(command) is SourceEventCommand:
            fields["source_kind"] = command.source_kind.value
        request_hash = self._request_hash(operation, c, fields)
        with self._uow as tx:
            source = tx.source(command.source_id)
            if source is None:
                raise NotFound("retrieval source")
            c.principal.require(deployment_id=source.deployment_id, owner_scope=source.owner_scope,
                                permission=WRITE_PERMISSION, domains=(source.domain_id,))
            active = tx.active_generation(deployment_id=source.deployment_id,
                owner_scope=source.owner_scope.value, domain_id=source.domain_id)
            generation = active.generation if active is not None else 1
            event = command if type(command) is SourceEventCommand else None
            target_version = replacement.source_version if replacement else (
                event.source_version if event else source.source_version)
            replay = self._replay(tx, c, operation=operation, domain_id=source.domain_id,
                source_version=target_version, generation=generation, request_hash=request_hash)
            if replay is not None:
                return replace(replay, replayed=True)
            if c.requested_resource_id != source.source_id or c.guard != source.guard:
                raise VersionConflict()
            if (source.large_document
                    or source.state not in {SourceState.REGISTERED, SourceState.STALE, SourceState.ACTIVE}):
                raise ValidationError("refresh requires a committed ordinary source")
            if event is not None and event.source_kind is not source.kind:
                raise ValidationError("source event cannot change the source kind")
            updated = source
            if event is not None or replacement is not None:
                watermark = replacement.visible_watermark if replacement else event.visible_watermark
                content_hash = replacement.content_hash if replacement else event.content_hash
                if target_version <= source.source_version or watermark < source.visible_watermark:
                    raise VersionConflict("source event is not monotonic")
                if type(command) is RefreshSourceCommand and target_version != source.source_version + 1:
                    raise VersionConflict("public refresh must publish the next source version")
                if replacement is not None and source.kind is SourceKind.TOOL_LOG:
                    raise ValidationError("Artifact replacement cannot replace trusted raw tool-log facts")
                if event is not None and replacement is not None and (
                        event.source_version != target_version or event.content_hash != content_hash
                        or event.visible_watermark != watermark):
                    raise ValidationError("event and committed source identity disagree")
                raw_fact = source.raw_fact
                if event is not None and source.kind is SourceKind.TOOL_LOG:
                    if any(value is None for value in (event.raw_operation_id, event.raw_event_type,
                            event.raw_tool_id, event.raw_event_sequence)):
                        raise ValidationError("tool-log events require exact raw fact identities")
                    raw_fact = RawFactIdentity(event.raw_operation_id, event.raw_event_type,
                        c.correlation_id, event.raw_tool_id, event.raw_event_sequence, event.content_hash)
                updated = replace(source, source_version=target_version, content_hash=content_hash,
                    visible_watermark=watermark, source_ref=replacement.source_ref if replacement else source.source_ref,
                    byte_count=replacement.byte_count if replacement else source.byte_count,
                    mime=replacement.mime if replacement else source.mime,
                    state=SourceState.STALE if source.state is SourceState.ACTIVE else source.state,
                    version=source.version + 1, raw_fact=raw_fact,
                    memory_tree=event.memory_tree_identity if event is not None and source.kind is SourceKind.MEMORY_RECORD else source.memory_tree)
                tx.save_source_cas(expected=source, replacement=updated)
            pending = tx.pending_job(source_id=source.source_id, kind=JobKind.INCREMENTAL.value)
            if (pending is None or pending.target_generation != generation
                    or (pending.source_version != target_version and pending.state is not JobState.QUEUED)):
                pending = self._new_job(updated, JobKind.INCREMENTAL, operation_id=c.correlation_id,
                    index_id=active.index_id if active else stable_id("idx", updated.deployment_id,
                        updated.owner_scope.value, updated.domain_id),
                    generation=generation, deadline=self._now() + timedelta(minutes=10))
                tx.save_job(pending)
            elif pending.source_version != target_version:
                skipped = tuple(sorted(set(pending.skipped_source_versions + tuple(range(
                    pending.source_version, target_version)))))
                changed = replace(pending, source_version=target_version,
                                  version=pending.version + 1, skipped_source_versions=skipped)
                tx.save_job_cas(expected=pending, replacement=changed)
                pending = changed
            result = self._result(pending, "retrieval_job")
            events = (() if updated is source else (self._event(tx, c, updated, "retrieval.source.stale"),))
            events += (self._event(tx, c, pending, "retrieval.job.coalesced",
                (("source_version", target_version), ("skipped_count", len(pending.skipped_source_versions)))),)
            return self._finish(tx, c, operation=operation, domain_id=source.domain_id,
                source_version=target_version, generation=generation,
                request_hash=request_hash, result=result, events=events)

    def build_index(self, command: BuildIndexCommand) -> MaintenanceResult:
        if type(command) is not BuildIndexCommand:
            raise ValidationError("command must be an exact BuildIndexCommand")
        c = command.context
        operation = "retrieval.build_index"
        if command.index_policy_id != "index-v1":
            raise ValidationError("explicit build requires the installed index-v1 policy")
        exact_int(command.source_version, "source_version", 1)
        if not isinstance(command.deadline, datetime) or command.deadline.tzinfo is None:
            raise ValidationError("build deadline must be an aware datetime")
        request_hash = self._request_hash(operation, c, {"source_id": command.source_id,
            "source_version": command.source_version, "domain_id": command.domain_id,
            "index_policy_id": command.index_policy_id, "deadline": command.deadline.isoformat()})
        with self._uow as tx:
            source = tx.source(command.source_id)
            if source is None:
                raise NotFound("retrieval source")
            c.principal.require(deployment_id=source.deployment_id, owner_scope=source.owner_scope,
                                permission=WRITE_PERMISSION, domains=(source.domain_id,))
            if c.requested_resource_id != source.source_id or command.domain_id != source.domain_id:
                raise VersionConflict("build source and domain identity differ")
            admitted = tx.idempotency(principal_id=c.principal.principal_id, key=c.idempotency_key)
            active = tx.active_generation(deployment_id=source.deployment_id,
                owner_scope=source.owner_scope.value, domain_id=source.domain_id)
            generation = (admitted.generation if type(admitted) is IdempotencyBinding else
                          active.generation if active is not None else 1)
            replay = self._replay(tx, c, operation=operation, domain_id=source.domain_id,
                                  source_version=command.source_version, generation=generation, request_hash=request_hash)
            if replay is not None:
                return replace(replay, replayed=True)
            if (c.guard != source.guard or command.source_version != source.source_version
                    or source.state is not SourceState.INDEX_REQUIRED):
                raise VersionConflict("explicit build requires the exact index_required source version and guard")
            if command.deadline <= self._now():
                raise ValidationError("build deadline must be in the future")
            if active is not None and (active.state is not IndexState.READY or
                    active.index_policy_version != command.index_policy_id):
                raise VersionConflict("explicit build requires a ready active generation with the installed policy")
            job = self._new_job(source, JobKind.BUILD, operation_id=c.correlation_id,
                index_id=active.index_id if active is not None else stable_id(
                    "idx", source.deployment_id, source.owner_scope.value, source.domain_id),
                generation=generation, deadline=command.deadline)
            tx.save_job(job)
            event = self._event(tx, c, job, "retrieval.job.queued", (("automatic", False),))
            result = self._result(job, "retrieval_job")
            return self._finish(tx, c, operation=operation, domain_id=source.domain_id,
                source_version=source.source_version, generation=generation, request_hash=request_hash,
                result=result, events=(event,))

    def admit_source_maintenance(self, command: SourceMaintenanceCommand) -> MaintenanceResult:
        """Queue exact current-source maintenance through the existing job/idempotency owner."""
        if type(command) is not SourceMaintenanceCommand or command.operation not in {"incremental", "delete"}:
            raise ValidationError("source maintenance command is invalid")
        c = command.context
        kind = JobKind(command.operation)
        operation = "retrieval.dream." + command.operation
        request_hash = self._request_hash(operation, c, {
            "source_id": command.source_id, "source_kind": command.source_kind.value,
            "source_version": command.source_version, "watermark": command.visible_watermark,
            "content_hash": command.content_hash})
        with self._uow as tx:
            source = tx.source(command.source_id)
            if source is None:
                raise NotFound("retrieval source")
            c.principal.require(deployment_id=source.deployment_id, owner_scope=source.owner_scope,
                permission=WRITE_PERMISSION if kind is JobKind.INCREMENTAL else ADMIN_PERMISSION,
                domains=(source.domain_id,))
            active = tx.active_generation(deployment_id=source.deployment_id,
                owner_scope=source.owner_scope.value, domain_id=source.domain_id)
            generation = active.generation if active is not None else 1
            replay = self._replay(tx, c, operation=operation, domain_id=source.domain_id,
                source_version=command.source_version, generation=generation, request_hash=request_hash)
            if replay is not None:
                return replace(replay, replayed=True)
            if (c.requested_resource_id != source.source_id or c.guard != source.guard
                    or source.kind is not command.source_kind
                    or source.source_version != command.source_version
                    or source.visible_watermark != command.visible_watermark
                    or source.content_hash != command.content_hash):
                raise VersionConflict("source maintenance snapshot is stale")
            if source.large_document:
                raise ValidationError("automatic source maintenance excludes explicit large-document builds")
            if kind is JobKind.DELETE:
                if source.state is not SourceState.TOMBSTONED or active is None or active.state is not IndexState.READY:
                    raise VersionConflict("cleanup requires an authoritative tombstone and active index")
            elif source.state not in {SourceState.REGISTERED, SourceState.STALE, SourceState.ACTIVE}:
                raise VersionConflict("incremental source is not currently committed")
            pending = tx.pending_job(source_id=source.source_id, kind=kind.value)
            if (pending is None or pending.source_version != source.source_version
                    or pending.target_generation != generation):
                pending = self._new_job(source, kind, operation_id=c.correlation_id,
                    index_id=active.index_id if active is not None else stable_id(
                        "idx", source.deployment_id, source.owner_scope.value, source.domain_id),
                    generation=generation, deadline=self._now() + timedelta(minutes=10))
                tx.save_job(pending)
            result = self._result(pending, "retrieval_job")
            return self._finish(tx, c, operation=operation, domain_id=source.domain_id,
                source_version=source.source_version, generation=generation, request_hash=request_hash,
                result=result, events=(self._event(tx, c, pending, "retrieval.job.admitted",
                    (("maintenance_kind", kind.value), ("source_version", source.source_version))),))

    def tombstone_source(self, command: SourceMutationCommand) -> MaintenanceResult:
        if type(command) is not SourceMutationCommand:
            raise ValidationError("command must be an exact SourceMutationCommand")
        c = command.context
        operation = "retrieval.source.delete"
        with self._uow as tx:
            source = tx.source(command.source_id)
            if source is None:
                raise NotFound("retrieval source")
            c.principal.require(deployment_id=source.deployment_id, owner_scope=source.owner_scope,
                                permission=WRITE_PERMISSION, domains=(source.domain_id,))
            request_hash = self._request_hash(operation, c, {"source_id": command.source_id, "reason": command.reason})
            replay = self._replay(tx, c, operation=operation, domain_id=source.domain_id,
                                  source_version=source.source_version, generation=c.guard.generation,
                                  request_hash=request_hash)
            if replay is not None:
                return replace(replay, replayed=True)
            if c.requested_resource_id != source.source_id:
                raise VersionConflict()
            tombstone = source.transition(SourceState.TOMBSTONED, c.guard)
            tx.save_source(tombstone)
            job = self._new_job(tombstone, JobKind.DELETE, operation_id=c.correlation_id,
                index_id=stable_id("idx", source.deployment_id, source.owner_scope.value, source.domain_id),
                generation=max(1, c.guard.generation), deadline=self._now() + timedelta(hours=1))
            tx.save_job(job)
            result = self._result(tombstone, "retrieval_source")
            events = (self._event(tx, c, tombstone, "retrieval.source.tombstoned",
                                  (("reason_code", "USER_REQUEST"),)),
                      self._event(tx, c, job, "retrieval.job.queued", (("priority", "tombstone"),)))
            return self._finish(tx, c, operation=operation, domain_id=source.domain_id,
                source_version=source.source_version, generation=c.guard.generation,
                request_hash=request_hash, result=result, events=events)

    def rebuild_index(self, command: IndexMutationCommand) -> MaintenanceResult:
        """Schedule a verified shadow generation while the prior ready generation remains active."""
        if type(command) is not IndexMutationCommand:
            raise ValidationError("command must be an exact IndexMutationCommand")
        c = command.context
        operation = "retrieval.index.rebuild"
        with self._uow as tx:
            index = tx.index(command.index_id)
            if index is None:
                raise NotFound("retrieval index")
            active = tx.active_generation(deployment_id=index.deployment_id,
                owner_scope=index.owner_scope.value, domain_id=index.domain_id)
            c.principal.require(deployment_id=index.deployment_id, owner_scope=index.owner_scope,
                                permission=ADMIN_PERMISSION, domains=(index.domain_id,))
            if (active != index or c.requested_resource_id != index.index_id
                    or c.guard != index.guard or index.state is not IndexState.READY):
                raise VersionConflict("rebuild requires the exact active ready generation")
            target = index.generation + 1
            target_embedding = dict(command.target_embedding)
            if target_embedding and (len(command.target_embedding) != 5 or set(target_embedding) != {
                    "provider_id", "model_id", "model_version", "normalization", "dimensions"}):
                raise ValidationError("target embedding identity must be complete and exact")
            request_fields = {"index_id": index.index_id, "target_generation": target,
                "reason": command.reason}
            if target_embedding:
                request_fields["target_embedding"] = target_embedding
            request_hash = self._request_hash(operation, c, request_fields)
            replay = self._replay(tx, c, operation=operation, domain_id=index.domain_id,
                                  source_version=index.source_watermark, generation=target,
                                  request_hash=request_hash)
            if replay is not None:
                return replace(replay, replayed=True)
            if tx.generation(index_id=index.index_id, generation=target) is not None:
                raise VersionConflict("shadow target generation already exists")
            shadow = replace(index, generation=target, version=1, state=IndexState.REBUILDING,
                namespace=stable_id("ns", index.deployment_id, index.owner_scope.value,
                                    index.domain_id, target), activation_epoch=index.activation_epoch + 1,
                **target_embedding)
            job = RetrievalJob(stable_id("job", c.correlation_id, index.index_id, target, "rebuild"),
                c.correlation_id, JobKind.REBUILD, None, index.source_watermark, index.index_id,
                target, index.deployment_id, index.owner_scope, index.domain_id, JobState.QUEUED,
                1, shadow.activation_epoch, index.lease_epoch, index.fencing_token, 1, command.deadline)
            tx.save_index(shadow)
            tx.save_job(job)
            result = self._result(job, "retrieval_job")
            events = (self._event(tx, c, shadow, "retrieval.index.rebuilding",
                                  (("shadow_generation", target),)),
                      self._event(tx, c, job, "retrieval.job.queued", (("kind", "rebuild"),)))
            return self._finish(tx, c, operation=operation, domain_id=index.domain_id,
                source_version=index.source_watermark, generation=target,
                request_hash=request_hash, result=result, events=events)

    def compact_index(self, command: IndexMutationCommand) -> MaintenanceResult:
        """Schedule crash-safe compaction without changing active retrieval identities."""
        if type(command) is not IndexMutationCommand:
            raise ValidationError("command must be an exact IndexMutationCommand")
        c = command.context
        operation = "retrieval.index.compact"
        with self._uow as tx:
            index = tx.index(command.index_id)
            if index is None:
                raise NotFound("retrieval index")
            c.principal.require(deployment_id=index.deployment_id, owner_scope=index.owner_scope,
                                permission=ADMIN_PERMISSION, domains=(index.domain_id,))
            if c.requested_resource_id != index.index_id or c.guard != index.guard or index.state not in (
                    IndexState.READY, IndexState.DEGRADED):
                raise VersionConflict("compaction requires an exact queryable generation")
            request_hash = self._request_hash(operation, c, {"index_id": index.index_id,
                "generation": index.generation, "reason": command.reason,
                "deadline": command.deadline.isoformat()})
            replay = self._replay(tx, c, operation=operation, domain_id=index.domain_id,
                                  source_version=index.source_watermark, generation=index.generation,
                                  request_hash=request_hash)
            if replay is not None:
                return replace(replay, replayed=True)
            job = RetrievalJob(stable_id("job", c.correlation_id, index.index_id,
                index.generation, "compact"), c.correlation_id, JobKind.COMPACT, None,
                index.source_watermark, index.index_id, index.generation, index.deployment_id,
                index.owner_scope, index.domain_id, JobState.QUEUED, 1, index.activation_epoch,
                index.lease_epoch, index.fencing_token, 1, command.deadline)
            tx.save_job(job)
            result = self._result(job, "retrieval_job")
            event = self._event(tx, c, job, "retrieval.compaction.queued",
                                (("active_identity_unchanged", True),))
            return self._finish(tx, c, operation=operation, domain_id=index.domain_id,
                source_version=index.source_watermark, generation=index.generation,
                request_hash=request_hash, result=result, events=(event,))

    def cancel_job(self, command: JobMutationCommand) -> MaintenanceResult:
        if type(command) is not JobMutationCommand:
            raise ValidationError("command must be an exact JobMutationCommand")
        return self._change_job(command, JobState.CANCELED, "retrieval.job.cancel")

    def retry_job(self, command: JobMutationCommand) -> MaintenanceResult:
        if type(command) is not JobMutationCommand:
            raise ValidationError("command must be an exact JobMutationCommand")
        return self._change_job(command, JobState.QUEUED, "retrieval.job.retry")

    def _change_job(self, command: JobMutationCommand, target: JobState,
                    operation: str) -> MaintenanceResult:
        c = command.context
        with self._uow as tx:
            job = tx.job(command.job_id)
            if job is None:
                raise NotFound("retrieval job")
            c.principal.require(deployment_id=job.deployment_id, owner_scope=job.owner_scope,
                                permission=ADMIN_PERMISSION, domains=(job.domain_id,))
            request_hash = self._request_hash(operation, c, {"job_id": job.job_id,
                                                              "target": target.value,
                                                              "reason": command.reason})
            replay = self._replay(tx, c, operation=operation, domain_id=job.domain_id,
                                  source_version=job.source_version, generation=job.target_generation,
                                  request_hash=request_hash)
            if replay is not None:
                return replace(replay, replayed=True)
            if c.requested_resource_id != job.job_id or c.guard != job.guard:
                raise VersionConflict()
            if (target is JobState.QUEUED and job.checkpoint is not None
                    and job.checkpoint.provider_effect_state in {
                        "unknown", "canceled_after_io", "verified"}):
                raise VersionConflict("provider effect requires authoritative reconciliation before retry")
            changed = job.transition(target, c.guard)
            tx.save_job_cas(expected=job, replacement=changed)
            result = self._result(changed, "retrieval_job")
            event = self._event(tx, c, changed, f"retrieval.job.{target.value}",
                                (("reason_code", "OPERATOR_REQUEST"),))
            return self._finish(tx, c, operation=operation, domain_id=job.domain_id,
                source_version=job.source_version, generation=job.target_generation,
                request_hash=request_hash, result=result, events=(event,))

    def _new_job(self, source: RetrievalSource, kind: JobKind, *, operation_id: str,
                 index_id: str, generation: int, deadline) -> RetrievalJob:
        job_id = stable_id("job", operation_id, source.source_id, source.source_version, kind.value, generation)
        return RetrievalJob(job_id, operation_id, kind, source.source_id, source.source_version,
            index_id, generation, source.deployment_id, source.owner_scope, source.domain_id,
            JobState.QUEUED, 1, source.activation_epoch, source.lease_epoch, source.fencing_token,
            1, deadline)

    def execute_index_job(self, job_id: str, principal, *, parser_policy_version: str,
                          chunk_policy_version: str, index_policy_version: str,
                          provider_id: str, model_id: str, model_version: str,
                          normalization: str, dimensions: int) -> JobExecutionResult:
        """Run only after durable lease/running state and activate a verified target by CAS."""
        running, state_events = self._prepare_job_for_io(job_id, principal, WRITE_PERMISSION,
            (JobKind.INCREMENTAL, JobKind.BUILD, JobKind.REBUILD))
        if running.deadline <= self._now():
            self._record_provider_failure(running, principal, "none", None)
            raise ProviderContractError("job deadline expired", retryable=False)
        try:
            target, prior_active, sources = self._execution_snapshot(running, principal,
                parser_policy_version=parser_policy_version, chunk_policy_version=chunk_policy_version,
                index_policy_version=index_policy_version, provider_id=provider_id, model_id=model_id,
                model_version=model_version, normalization=normalization, dimensions=dimensions)
        except Exception:
            self._record_provider_failure(running, principal, "none", None)
            raise
        provider_receipts: list[tuple[str, str, str]] = []
        provider_intents: list[tuple[str, str, str]] = []
        try:
            all_chunks: list[Chunk] = []
            all_texts: list[str] = []
            source_by_id = {source.source_id: source for source in sources}
            for source in sources:
                content = self._content.immutable_bytes(source, job=running,
                    byte_limit=self._limits.max_source_bytes, deadline=running.deadline)
                if len(content) != source.byte_count or hashlib.sha256(content).hexdigest() != source.content_hash:
                    raise ProviderContractError("immutable source bytes do not match source count and hash")
                blocks = self._parser.parse(job=running, source=source, content=content,
                    byte_limit=self._limits.max_source_bytes, output_limit=self._limits.max_chunks,
                    deadline=running.deadline, policy_version=parser_policy_version)
                materialized_target = replace(target, version=target.version + 1)
                chunks, texts = self._chunks(source, materialized_target, blocks, chunk_policy_version)
                all_chunks.extend(chunks)
                all_texts.extend(texts)
            chunks, texts = tuple(all_chunks), tuple(all_texts)
            if not chunks or len(chunks) > self._limits.max_chunks:
                raise ProviderContractError("job produced an empty or oversized chunk set")
            materialized_target = replace(target, version=target.version + 1)
            self._assert_pre_provider_snapshot(running, target, prior_active, sources)
            provider_context = self._provider_context(running, materialized_target)
            embedding_request = self._provider_request_hash(
                provider_context, ProviderEffectClass.EMBEDDING,
                {"provider_id": provider_id, "model_id": model_id,
                 "model_version": model_version, "dimensions": dimensions,
                 "text_hashes": tuple(canonical_hash([text]) for text in texts)})
            running, intent_events, _ = self._durable_provider_intent(
                running, principal, context=provider_context,
                effect=ProviderEffectClass.EMBEDDING,
                request_hash=embedding_request,
                source_watermark=max(source.visible_watermark for source in sources),
                chunk_progress=len(chunks), embedding_batch=0,
                vector_receipt=None, verification_progress=0,
                receipts=provider_receipts, intents=provider_intents)
            state_events += intent_events
            embedding_receipt = self._embedding.embed_chunks(
                context=provider_context, request_hash=embedding_request,
                texts=texts, provider_id=provider_id,
                model_id=model_id, model_version=model_version, dimensions=dimensions,
                deadline=running.deadline)
            provider_receipts.append(self._provider_receipt(
                embedding_receipt.provider_receipt, provider_context,
                ProviderEffectClass.EMBEDDING, embedding_request,
                (ProviderEffectOutcome.APPLIED, ProviderEffectOutcome.UNKNOWN)))
            if embedding_receipt.provider_receipt.outcome is not ProviderEffectOutcome.APPLIED:
                raise ProviderContractError("embedding provider effect is UNKNOWN")
            if (embedding_receipt.provider_id, embedding_receipt.model_id,
                    embedding_receipt.model_version, embedding_receipt.normalization,
                    embedding_receipt.dimensions) != (
                    target.provider_id, target.model_id, target.model_version,
                    target.normalization, target.dimensions):
                raise ProviderContractError("embedding receipt is incompatible with exact target generation")
            self._validate_vectors(embedding_receipt.vectors, len(chunks), target.dimensions)
            running, durable_events, checkpoint = self._durable_provider_checkpoint(
                running, principal,
                source_watermark=max(source.visible_watermark for source in sources),
                chunk_progress=len(chunks),
                embedding_batch=len(embedding_receipt.vectors),
                vector_receipt=None, verification_progress=0,
                receipts=provider_receipts, intents=provider_intents)
            state_events += durable_events
            self._assert_pre_provider_snapshot(running, target, prior_active, sources)
            if target.state in (IndexState.BUILDING, IndexState.REBUILDING):
                create_request = self._provider_request_hash(
                    provider_context, ProviderEffectClass.VECTOR_CREATE,
                    {"index_id": materialized_target.index_id,
                     "namespace": materialized_target.namespace,
                     "generation": materialized_target.generation,
                     "index_version": materialized_target.version})
                running, intent_events, _ = self._durable_provider_intent(
                    running, principal, context=provider_context,
                    effect=ProviderEffectClass.VECTOR_CREATE,
                    request_hash=create_request,
                    source_watermark=max(source.visible_watermark for source in sources),
                    chunk_progress=len(chunks),
                    embedding_batch=len(embedding_receipt.vectors),
                    vector_receipt=None, verification_progress=0,
                    receipts=provider_receipts, intents=provider_intents)
                state_events += intent_events
                create_receipt = self._vector.create_generation(
                    materialized_target, context=provider_context,
                    request_hash=create_request)
                provider_receipts.append(self._provider_receipt(
                    create_receipt, provider_context, ProviderEffectClass.VECTOR_CREATE,
                    create_request, (ProviderEffectOutcome.APPLIED,
                                     ProviderEffectOutcome.UNKNOWN)))
                if create_receipt.outcome is not ProviderEffectOutcome.APPLIED:
                    raise ProviderContractError("vector create effect is UNKNOWN")
                running, durable_events, checkpoint = self._durable_provider_checkpoint(
                    running, principal,
                    source_watermark=max(source.visible_watermark for source in sources),
                    chunk_progress=len(chunks),
                    embedding_batch=len(embedding_receipt.vectors),
                    vector_receipt=None, verification_progress=0,
                    receipts=provider_receipts, intents=provider_intents)
                state_events += durable_events
                self._assert_pre_provider_snapshot(running, target, prior_active, sources)
            expected_receipt_chunks = tuple((chunk.chunk_id, chunk.chunk_hash, chunk.source_id,
                chunk.source_version, chunk.source_hash, chunk.span.kind, chunk.span.start,
                chunk.span.end_exclusive, chunk.span.span_hash) for chunk in chunks)
            vector_request = self._provider_request_hash(
                provider_context, ProviderEffectClass.VECTOR_UPSERT,
                {"accepted_chunks": expected_receipt_chunks,
                 "vector_hashes": tuple(canonical_hash(list(vector))
                                        for vector in embedding_receipt.vectors)})
            running, intent_events, _ = self._durable_provider_intent(
                running, principal, context=provider_context,
                effect=ProviderEffectClass.VECTOR_UPSERT,
                request_hash=vector_request,
                source_watermark=max(source.visible_watermark for source in sources),
                chunk_progress=len(chunks),
                embedding_batch=len(embedding_receipt.vectors),
                vector_receipt=None, verification_progress=0,
                receipts=provider_receipts, intents=provider_intents)
            state_events += intent_events
            vector_receipt = self._vector.upsert(
                context=provider_context, request_hash=vector_request,
                index=materialized_target, chunks=chunks,
                vectors=embedding_receipt.vectors)
            self._validate_vector_receipt(vector_receipt, provider_context,
                                          vector_request, expected_receipt_chunks)
            provider_receipts.append(self._provider_receipt(
                vector_receipt.provider_receipt, provider_context,
                ProviderEffectClass.VECTOR_UPSERT, vector_request,
                (ProviderEffectOutcome.APPLIED, ProviderEffectOutcome.UNKNOWN)))
            if vector_receipt.provider_receipt.outcome is not ProviderEffectOutcome.APPLIED:
                raise ProviderContractError("vector upsert effect is UNKNOWN")
            running, durable_events, checkpoint = self._durable_provider_checkpoint(
                running, principal,
                source_watermark=max(source.visible_watermark for source in sources),
                chunk_progress=len(chunks),
                embedding_batch=len(embedding_receipt.vectors),
                vector_receipt=vector_receipt.provider_receipt.receipt_id,
                verification_progress=0, receipts=provider_receipts,
                intents=provider_intents)
            state_events += durable_events
            self._assert_pre_provider_snapshot(running, target, prior_active, sources)
            fts_request = self._provider_request_hash(
                provider_context, ProviderEffectClass.FTS_UPSERT,
                {"chunks": expected_receipt_chunks,
                 "text_hashes": tuple(canonical_hash([text]) for text in texts)})
            running, intent_events, _ = self._durable_provider_intent(
                running, principal, context=provider_context,
                effect=ProviderEffectClass.FTS_UPSERT,
                request_hash=fts_request,
                source_watermark=max(source.visible_watermark for source in sources),
                chunk_progress=len(chunks),
                embedding_batch=len(embedding_receipt.vectors),
                vector_receipt=vector_receipt.provider_receipt.receipt_id,
                verification_progress=0, receipts=provider_receipts,
                intents=provider_intents)
            state_events += intent_events
            fts_receipt = self._fts.upsert(
                context=provider_context, request_hash=fts_request,
                index=materialized_target, chunks=chunks, texts=texts)
            provider_receipts.append(self._provider_receipt(
                fts_receipt, provider_context, ProviderEffectClass.FTS_UPSERT,
                fts_request, (ProviderEffectOutcome.APPLIED,
                              ProviderEffectOutcome.UNKNOWN)))
            if fts_receipt.outcome is not ProviderEffectOutcome.APPLIED:
                raise ProviderContractError("FTS upsert effect is UNKNOWN")
            running, durable_events, checkpoint = self._durable_provider_checkpoint(
                running, principal,
                source_watermark=max(source.visible_watermark for source in sources),
                chunk_progress=len(chunks),
                embedding_batch=len(embedding_receipt.vectors),
                vector_receipt=vector_receipt.provider_receipt.receipt_id,
                verification_progress=0, receipts=provider_receipts,
                intents=provider_intents)
            state_events += durable_events
            self._assert_pre_provider_snapshot(running, target, prior_active, sources)
            verify_context = self._provider_context(running, materialized_target)
            verify_request = self._provider_request_hash(
                verify_context, ProviderEffectClass.VECTOR_VERIFY,
                {"upsert_receipt_id": vector_receipt.provider_receipt.receipt_id,
                 "accepted_chunks": expected_receipt_chunks})
            running, intent_events, _ = self._durable_provider_intent(
                running, principal, context=verify_context,
                effect=ProviderEffectClass.VECTOR_VERIFY,
                request_hash=verify_request,
                source_watermark=max(source.visible_watermark for source in sources),
                chunk_progress=len(chunks),
                embedding_batch=len(embedding_receipt.vectors),
                vector_receipt=vector_receipt.provider_receipt.receipt_id,
                verification_progress=0, receipts=provider_receipts,
                intents=provider_intents)
            state_events += intent_events
            verified = self._vector.verify(
                context=verify_context, request_hash=verify_request,
                index=materialized_target, expected_chunks=expected_receipt_chunks,
                receipt_id=vector_receipt.provider_receipt.receipt_id)
            provider_receipts.append(self._provider_receipt(
                verified, verify_context, ProviderEffectClass.VECTOR_VERIFY,
                verify_request, (ProviderEffectOutcome.VERIFIED,
                                 ProviderEffectOutcome.UNKNOWN)))
            if verified.outcome is not ProviderEffectOutcome.VERIFIED:
                raise ProviderContractError("exact target generation verification failed")
            running, durable_events, verified_checkpoint = self._durable_provider_checkpoint(
                running, principal,
                source_watermark=max(source.visible_watermark for source in sources),
                chunk_progress=len(chunks),
                embedding_batch=len(embedding_receipt.vectors),
                vector_receipt=vector_receipt.provider_receipt.receipt_id,
                verification_progress=len(chunks), receipts=provider_receipts,
                intents=provider_intents,
                effect_state="verified")
            state_events += durable_events
        except Exception:
            self._record_provider_failure(running, principal, "unknown",
                                          tuple(provider_receipts))
            raise
        ready = replace(materialized_target, state=IndexState.READY,
                        source_watermark=max(target.source_watermark,
                                             max(source.visible_watermark for source in sources)),
                        lease_epoch=running.lease_epoch, fencing_token=running.fencing_token)
        with self._uow as tx:
            current_job = tx.job(running.job_id)
            current_target = tx.generation(index_id=target.index_id, generation=target.generation)
            current_active = tx.active_generation(deployment_id=running.deployment_id,
                owner_scope=running.owner_scope.value, domain_id=running.domain_id)
            if current_job != running or current_target != target or current_active != prior_active:
                race = current_job
            elif running.lease_expires_at is None or running.lease_expires_at <= self._now():
                race = current_job
            else:
                race = None
                tx.save_chunks(chunks)
                source_events = []
                if running.kind is not JobKind.REBUILD:
                    source = sources[0]
                    current_source = tx.source(source.source_id)
                    if current_source != source:
                        raise VersionConflict("source changed before exact post-provider CAS")
                    active_source = (source if source.state is SourceState.ACTIVE
                                     else source.transition(SourceState.ACTIVE, source.guard))
                    if active_source != source:
                        tx.save_source_cas(expected=source, replacement=active_source)
                        source_events.append(self._event(tx, self._job_context(principal, running),
                                                         active_source, "retrieval.source.active"))
                if target == prior_active:
                    tx.save_index_cas(expected=target, replacement=ready)
                else:
                    retired = (replace(prior_active.transition(IndexState.RETIRED, prior_active.guard),
                                       lease_epoch=running.lease_epoch,
                                       fencing_token=running.fencing_token)
                               if prior_active is not None else None)
                    tx.activate_generation(expected_active=prior_active, expected_target=target,
                                           verified_target=ready, retired_prior=retired)
                completed = running.transition(JobState.SUCCEEDED, running.guard,
                                               checkpoint=verified_checkpoint)
                tx.save_job_cas(expected=running, replacement=completed)
                context = self._job_context(principal, running)
                events = tuple(source_events) + (
                    self._event(tx, context, ready, "retrieval.index.ready",
                                (("generation", ready.generation), ("chunk_count", len(chunks)))),
                    self._event(tx, context, completed, "retrieval.job.succeeded",
                                (("chunk_count", len(chunks)),)))
                tx.append_events(events)
                tx.commit()
        if race is not None:
            self._record_post_io_race(race, principal, verified_checkpoint)
            raise VersionConflict("job canceled or changed after provider I/O")
        result = self._result(completed, "retrieval_job")
        self._emit_audit("retrieval.job.execute", result, replayed=False)
        if self._helper is not None:
            self._helper.notify_progress({"component_id": "CMP-07", "job_id": running.job_id,
                                          "state": "succeeded", "chunk_count": len(chunks)})
        return JobExecutionResult(result, tuple(state_events) + events, len(chunks),
                                  vector_receipt.provider_receipt.receipt_id)

    def execute_cleanup_job(self, job_id: str, principal) -> JobExecutionResult:
        """Execute idempotent delete or compaction work and checkpoint its provider receipts."""
        running, state_events = self._prepare_job_for_io(job_id, principal, ADMIN_PERMISSION,
                                                         (JobKind.DELETE, JobKind.COMPACT))
        try:
            with self._uow as tx:
                index = tx.generation(index_id=running.index_id, generation=running.target_generation)
                active = tx.active_generation(deployment_id=running.deployment_id,
                    owner_scope=running.owner_scope.value, domain_id=running.domain_id)
                if index is None or index != active or index.state is not IndexState.READY:
                    raise VersionConflict("cleanup target generation is no longer active")
                source = tx.source(running.source_id or "") if running.kind is JobKind.DELETE else None
                if running.kind is JobKind.DELETE and (source is None or source.state is not SourceState.TOMBSTONED):
                    raise VersionConflict("physical deletion requires an authoritative tombstone")
        except Exception:
            self._record_provider_failure(running, principal, "none", None)
            raise
        provider_receipts: list[tuple[str, str, str]] = []
        provider_intents: list[tuple[str, str, str]] = []
        try:
            provider_context = self._provider_context(running, index)
            if running.kind is JobKind.DELETE:
                vector_request = self._provider_request_hash(
                    provider_context, ProviderEffectClass.VECTOR_DELETE,
                    {"source_id": source.source_id,
                     "source_version": source.source_version})
                running, intent_events, _ = self._durable_provider_intent(
                    running, principal, context=provider_context,
                    effect=ProviderEffectClass.VECTOR_DELETE,
                    request_hash=vector_request,
                    source_watermark=running.source_version, chunk_progress=0,
                    embedding_batch=0, vector_receipt=None,
                    verification_progress=0, receipts=provider_receipts,
                    intents=provider_intents)
                state_events += intent_events
                vector_receipt = self._vector.delete_source(
                    context=provider_context, request_hash=vector_request,
                    index=index, source_id=source.source_id,
                    source_version=source.source_version)
                provider_receipts.append(self._provider_receipt(
                    vector_receipt, provider_context, ProviderEffectClass.VECTOR_DELETE,
                    vector_request, (ProviderEffectOutcome.APPLIED,
                                     ProviderEffectOutcome.UNKNOWN)))
                if vector_receipt.outcome is not ProviderEffectOutcome.APPLIED:
                    raise ProviderContractError("vector delete effect is UNKNOWN")
                running, durable_events, checkpoint = self._durable_provider_checkpoint(
                    running, principal, source_watermark=running.source_version,
                    chunk_progress=0, embedding_batch=0,
                    vector_receipt=vector_receipt.receipt_id,
                    verification_progress=0, receipts=provider_receipts,
                    intents=provider_intents)
                state_events += durable_events
                fts_request = self._provider_request_hash(
                    provider_context, ProviderEffectClass.FTS_DELETE,
                    {"source_id": source.source_id,
                     "source_version": source.source_version})
                running, intent_events, _ = self._durable_provider_intent(
                    running, principal, context=provider_context,
                    effect=ProviderEffectClass.FTS_DELETE,
                    request_hash=fts_request,
                    source_watermark=running.source_version, chunk_progress=0,
                    embedding_batch=0, vector_receipt=vector_receipt.receipt_id,
                    verification_progress=0, receipts=provider_receipts,
                    intents=provider_intents)
                state_events += intent_events
                fts_receipt = self._fts.delete_source(
                    context=provider_context, request_hash=fts_request,
                    index=index, source_id=source.source_id,
                    source_version=source.source_version)
                provider_receipts.append(self._provider_receipt(
                    fts_receipt, provider_context, ProviderEffectClass.FTS_DELETE,
                    fts_request, (ProviderEffectOutcome.APPLIED,
                                  ProviderEffectOutcome.UNKNOWN)))
                if fts_receipt.outcome is not ProviderEffectOutcome.APPLIED:
                    raise ProviderContractError("FTS delete effect is UNKNOWN")
                running, durable_events, checkpoint = self._durable_provider_checkpoint(
                    running, principal, source_watermark=running.source_version,
                    chunk_progress=0, embedding_batch=0,
                    vector_receipt=vector_receipt.receipt_id,
                    verification_progress=1, receipts=provider_receipts,
                    intents=provider_intents,
                    effect_state="verified")
                state_events += durable_events
            else:
                checkpoint_receipt = running.checkpoint.vector_receipt if running.checkpoint else None
                vector_request = self._provider_request_hash(
                    provider_context, ProviderEffectClass.VECTOR_COMPACT,
                    {"checkpoint": checkpoint_receipt})
                running, intent_events, _ = self._durable_provider_intent(
                    running, principal, context=provider_context,
                    effect=ProviderEffectClass.VECTOR_COMPACT,
                    request_hash=vector_request,
                    source_watermark=running.source_version, chunk_progress=0,
                    embedding_batch=0, vector_receipt=checkpoint_receipt,
                    verification_progress=0, receipts=provider_receipts,
                    intents=provider_intents)
                state_events += intent_events
                vector_receipt = self._vector.compact(
                    context=provider_context, request_hash=vector_request,
                    index=index, checkpoint=checkpoint_receipt)
                provider_receipts.append(self._provider_receipt(
                    vector_receipt, provider_context, ProviderEffectClass.VECTOR_COMPACT,
                    vector_request, (ProviderEffectOutcome.APPLIED,
                                     ProviderEffectOutcome.UNKNOWN)))
                if vector_receipt.outcome is not ProviderEffectOutcome.APPLIED:
                    raise ProviderContractError("vector compact effect is UNKNOWN")
                running, durable_events, checkpoint = self._durable_provider_checkpoint(
                    running, principal, source_watermark=running.source_version,
                    chunk_progress=0, embedding_batch=0,
                    vector_receipt=vector_receipt.receipt_id,
                    verification_progress=0, receipts=provider_receipts,
                    intents=provider_intents)
                state_events += durable_events
                fts_request = self._provider_request_hash(
                    provider_context, ProviderEffectClass.FTS_COMPACT,
                    {"checkpoint": checkpoint_receipt})
                running, intent_events, _ = self._durable_provider_intent(
                    running, principal, context=provider_context,
                    effect=ProviderEffectClass.FTS_COMPACT,
                    request_hash=fts_request,
                    source_watermark=running.source_version, chunk_progress=0,
                    embedding_batch=0, vector_receipt=vector_receipt.receipt_id,
                    verification_progress=0, receipts=provider_receipts,
                    intents=provider_intents)
                state_events += intent_events
                fts_receipt = self._fts.compact(
                    context=provider_context, request_hash=fts_request,
                    index=index, checkpoint=checkpoint_receipt)
                provider_receipts.append(self._provider_receipt(
                    fts_receipt, provider_context, ProviderEffectClass.FTS_COMPACT,
                    fts_request, (ProviderEffectOutcome.APPLIED,
                                  ProviderEffectOutcome.UNKNOWN)))
                if fts_receipt.outcome is not ProviderEffectOutcome.APPLIED:
                    raise ProviderContractError("FTS compact effect is UNKNOWN")
                running, durable_events, checkpoint = self._durable_provider_checkpoint(
                    running, principal, source_watermark=running.source_version,
                    chunk_progress=0, embedding_batch=0,
                    vector_receipt=vector_receipt.receipt_id,
                    verification_progress=1, receipts=provider_receipts,
                    intents=provider_intents,
                    effect_state="verified")
                state_events += durable_events
        except Exception:
            self._record_provider_failure(running, principal, "unknown",
                                          tuple(provider_receipts))
            raise
        with self._uow as tx:
            current = tx.job(running.job_id)
            current_index = tx.generation(index_id=index.index_id, generation=index.generation)
            if current != running or current_index != index:
                race = current
            elif running.lease_expires_at is None or running.lease_expires_at <= self._now():
                race = current
            else:
                race = None
                completed = running.transition(JobState.SUCCEEDED, running.guard, checkpoint=checkpoint)
                tx.save_job_cas(expected=running, replacement=completed)
                context = self._job_context(principal, running)
                events = [self._event(tx, context, completed,
                    "retrieval.deletion.succeeded" if source is not None else "retrieval.compaction.succeeded",
                    (("vector_receipt_present", bool(vector_receipt)),
                     ("fts_receipt_present", bool(fts_receipt))))]
            if race is None and source is not None:
                current_source = tx.source(source.source_id)
                if current_source != source:
                    raise VersionConflict("tombstoned source changed during physical deletion")
                deleted = source.transition(SourceState.DELETED, source.guard)
                tx.save_source_cas(expected=source, replacement=deleted)
                events.append(self._event(tx, context, deleted, "retrieval.source.deleted"))
            if race is None:
                tx.append_events(tuple(events))
                tx.commit()
        if race is not None:
            self._record_post_io_race(race, principal, checkpoint)
            raise VersionConflict("cleanup job canceled or changed after provider I/O")
        result = self._result(completed, "retrieval_job")
        return JobExecutionResult(result, tuple(state_events) + tuple(events), 0,
                                  vector_receipt.receipt_id)

    def _prepare_job_for_io(self, job_id: str, principal, permission: str,
                            allowed_kinds: tuple[JobKind, ...]) -> tuple[RetrievalJob, tuple[RetrievalEvent, ...]]:
        with self._uow as tx:
            job = tx.job(job_id)
        if job is None:
            raise NotFound("retrieval job")
        principal.require(deployment_id=job.deployment_id, owner_scope=job.owner_scope,
                          permission=ADMIN_PERMISSION if job.kind is JobKind.REBUILD else permission,
                          domains=(job.domain_id,))
        if (job.kind not in allowed_kinds or job.attempt > self._limits.max_attempts
                or job.state is not JobState.QUEUED):
            raise VersionConflict("job kind or bounded attempt is not executable")
        events: tuple[RetrievalEvent, ...] = ()
        job, event = self._durable_job_transition(job, principal, JobState.LEASED,
                                                  "retrieval.job.leased")
        events += (event,)
        job, event = self._durable_job_transition(job, principal, JobState.RUNNING,
                                                  "retrieval.job.running")
        events += (event,)
        if job.state is not JobState.RUNNING:
            raise VersionConflict("provider I/O requires an exactly persisted running job")
        return job, events

    def _durable_job_transition(self, expected: RetrievalJob, principal, target: JobState,
                                event_type: str, checkpoint: JobCheckpoint | None = None) -> tuple[RetrievalJob, RetrievalEvent]:
        with self._uow as tx:
            current = tx.job(expected.job_id)
            if current != expected:
                raise VersionConflict("job changed before durable transition")
            lease_holder = (stable_id("lease-holder", expected.job_id, expected.attempt,
                                      expected.lease_epoch + 1)
                            if target is JobState.LEASED else None)
            lease_expires_at = (min(self._now() + timedelta(minutes=5), expected.deadline)
                                if target is JobState.LEASED else None)
            replacement = expected.transition(target, expected.guard, checkpoint=checkpoint,
                                              lease_holder=lease_holder,
                                              lease_expires_at=lease_expires_at)
            tx.save_job_cas(expected=expected, replacement=replacement)
            event = self._event(tx, self._job_context(principal, expected), replacement, event_type,
                                (("attempt", replacement.attempt),
                                 ("fencing_token", replacement.fencing_token),
                                 ("lease_holder", replacement.lease_holder or "none"),
                                 ("lease_expires_at", replacement.lease_expires_at.isoformat()
                                  if replacement.lease_expires_at else "none")))
            tx.append_events((event,))
            tx.commit()
        return replacement, event

    def _checkpoint_and_resume(self, running: RetrievalJob, principal,
                               checkpoint: JobCheckpoint) -> tuple[RetrievalJob, tuple[RetrievalEvent, ...]]:
        checkpointed, first = self._durable_job_transition(running, principal, JobState.CHECKPOINTED,
            "retrieval.job.checkpointed", checkpoint)
        resumed, second = self._durable_job_transition(checkpointed, principal, JobState.RUNNING,
                                                       "retrieval.job.running")
        return resumed, (first, second)

    def _durable_provider_checkpoint(
            self, running: RetrievalJob, principal, *, source_watermark: int,
            chunk_progress: int, embedding_batch: int, vector_receipt: str | None,
            verification_progress: int,
            receipts: list[tuple[str, str, str]],
            intents: list[tuple[str, str, str]] | None = None,
            effect_state: str = "receipt_recorded",
            ) -> tuple[RetrievalJob, tuple[RetrievalEvent, ...], JobCheckpoint]:
        checkpoint = JobCheckpoint(
            source_watermark, chunk_progress, embedding_batch, vector_receipt,
            verification_progress, running.attempt, self._now(), effect_state,
            canonical_hash({"intents": intents or [], "receipts": receipts}),
            tuple(receipts), tuple(intents or ()))
        resumed, events = self._checkpoint_and_resume(running, principal, checkpoint)
        return resumed, events, checkpoint

    def _durable_provider_intent(
            self, running: RetrievalJob, principal, *,
            context: ProviderAttemptContext, effect: ProviderEffectClass,
            request_hash: str, source_watermark: int, chunk_progress: int,
            embedding_batch: int, vector_receipt: str | None,
            verification_progress: int,
            receipts: list[tuple[str, str, str]],
            intents: list[tuple[str, str, str]],
            ) -> tuple[RetrievalJob, tuple[RetrievalEvent, ...], JobCheckpoint]:
        if any(stage == effect.value for stage, _, _ in intents):
            raise ProviderContractError("provider effect intent identity was reused")
        intent = ProviderEffectIntent(
            context, effect,
            stable_id("provider-intent", context.job_id, context.attempt,
                      context.lease_epoch, context.fencing_token, effect.value,
                      request_hash), request_hash)
        intents.append(intent.checkpoint_entry())
        return self._durable_provider_checkpoint(
            running, principal, source_watermark=source_watermark,
            chunk_progress=chunk_progress, embedding_batch=embedding_batch,
            vector_receipt=vector_receipt,
            verification_progress=verification_progress, receipts=receipts,
            intents=intents, effect_state="unknown")

    @staticmethod
    def _job_context(principal, job: RetrievalJob) -> MutationContext:
        return MutationContext(principal, stable_id("idem", job.job_id, job.version),
                               job.operation_id, job.job_id, job.guard)

    @staticmethod
    def _provider_context(job: RetrievalJob,
                          index: IndexGeneration) -> ProviderAttemptContext:
        if job.lease_holder is None or job.lease_expires_at is None:
            raise ProviderContractError("provider effects require a complete durable lease")
        return ProviderAttemptContext(
            job.job_id, job.attempt, job.lease_holder, job.lease_expires_at,
            job.activation_epoch, job.lease_epoch, job.fencing_token,
            job.deployment_id, job.owner_scope, job.domain_id, index.index_id,
            index.namespace, index.generation, index.version)

    @staticmethod
    def _provider_request_hash(context: ProviderAttemptContext,
                               effect: ProviderEffectClass,
                               payload: Mapping[str, object]) -> str:
        return canonical_hash({"context": context.canonical_value(),
                               "effect_class": effect.value, "request": payload})

    @staticmethod
    def _provider_receipt(receipt: ProviderReceipt,
                          context: ProviderAttemptContext,
                          effect: ProviderEffectClass, request_hash: str,
                          allowed_outcomes: tuple[ProviderEffectOutcome, ...]) -> tuple[str, str, str]:
        if (type(receipt) is not ProviderReceipt or receipt.context != context
                or receipt.effect_class is not effect
                or receipt.request_hash != request_hash
                or receipt.outcome not in allowed_outcomes):
            raise ProviderContractError("provider receipt escaped exact attempt, request or outcome")
        return receipt.checkpoint_entry()

    @staticmethod
    def _receipt_from_entry(entry: tuple[str, str, str]) -> ProviderReceipt:
        try:
            stage, receipt_id, receipt_json = entry
            value = json.loads(receipt_json)
            raw = value["context"]
            context = ProviderAttemptContext(
                raw["job_id"], raw["attempt"], raw["lease_holder"],
                datetime.fromisoformat(raw["lease_expires_at"]),
                raw["activation_epoch"], raw["lease_epoch"], raw["fencing_token"],
                raw["deployment_id"], OwnerScope(raw["owner_scope"]),
                raw["domain_id"], raw["index_id"], raw["namespace"],
                raw["generation"], raw["index_version"])
            receipt = ProviderReceipt(context, ProviderEffectClass(value["effect_class"]),
                                      value["receipt_id"], value["request_hash"],
                                      ProviderEffectOutcome(value["outcome"]),
                                      value["payload_hash"])
        except (KeyError, TypeError, ValueError):
            raise ProviderContractError("checkpoint provider receipt is invalid") from None
        if receipt.checkpoint_entry() != (stage, receipt_id, receipt_json):
            raise ProviderContractError("checkpoint provider receipt is not canonical")
        return receipt

    @staticmethod
    def _intent_from_entry(entry: tuple[str, str, str]) -> ProviderEffectIntent:
        try:
            stage, intent_id, intent_json = entry
            value = json.loads(intent_json)
            raw = value["context"]
            context = ProviderAttemptContext(
                raw["job_id"], raw["attempt"], raw["lease_holder"],
                datetime.fromisoformat(raw["lease_expires_at"]),
                raw["activation_epoch"], raw["lease_epoch"], raw["fencing_token"],
                raw["deployment_id"], OwnerScope(raw["owner_scope"]),
                raw["domain_id"], raw["index_id"], raw["namespace"],
                raw["generation"], raw["index_version"])
            intent = ProviderEffectIntent(
                context, ProviderEffectClass(value["effect_class"]),
                value["intent_id"], value["request_hash"])
        except (KeyError, TypeError, ValueError):
            raise ProviderContractError("checkpoint provider effect intent is invalid") from None
        if intent.checkpoint_entry() != (stage, intent_id, intent_json):
            raise ProviderContractError("checkpoint provider effect intent is not canonical")
        return intent

    @staticmethod
    def _merge_provider_receipts(
            prior: tuple[tuple[str, str, str], ...],
            current: tuple[tuple[str, str, str], ...]) -> tuple[tuple[str, str, str], ...]:
        merged = {item[0]: item for item in prior}
        for item in current:
            existing = merged.get(item[0])
            if existing is not None and existing != item:
                raise ProviderContractError("provider receipt stage changed identity")
            merged[item[0]] = item
        return tuple(merged[stage] for stage in sorted(merged))

    def _record_provider_failure(self, expected: RetrievalJob, principal,
                                 effect_state: str,
                                 receipts: tuple[tuple[str, str, str], ...] | None) -> None:
        prior = expected.checkpoint
        provider_receipts = self._merge_provider_receipts(
            prior.provider_receipts if prior else (), receipts or ())
        provider_intents = prior.provider_effect_intents if prior else ()
        vector_receipt = (prior.vector_receipt if prior else None)
        for stage, receipt_id, _ in provider_receipts:
            if stage.startswith("vector_"):
                vector_receipt = receipt_id
        checkpoint = JobCheckpoint(
            prior.source_watermark if prior else expected.source_version,
            prior.chunk_progress if prior else 0,
            prior.embedding_batch if prior else 0,
            vector_receipt,
            prior.verification_progress if prior else 0,
            expected.attempt, self._now(), effect_state,
            canonical_hash({"intents": provider_intents,
                            "receipts": provider_receipts})
            if provider_receipts or provider_intents else None,
            provider_receipts, provider_intents)
        with self._uow as tx:
            current = tx.job(expected.job_id)
            if current == expected and expected.state is JobState.RUNNING:
                replacement = expected.transition(JobState.FAILED, expected.guard, checkpoint=checkpoint)
                event_type = "retrieval.job.failed"
            elif current is not None and current.state is JobState.CANCELED:
                checkpoint = replace(checkpoint, provider_effect_state="canceled_after_io")
                replacement = current.record_terminal_checkpoint(current.guard, checkpoint)
                event_type = "retrieval.job.canceled_after_io"
            else:
                return
            tx.save_job_cas(expected=current, replacement=replacement)
            event = self._event(tx, self._job_context(principal, current), replacement, event_type,
                                (("provider_effect_state", checkpoint.provider_effect_state),))
            tx.append_events((event,))
            tx.commit()

    def _record_post_io_race(self, current: RetrievalJob | None, principal,
                             checkpoint: JobCheckpoint) -> None:
        if current is None or current.state not in (JobState.RUNNING, JobState.CANCELED):
            return
        with self._uow as tx:
            exact = tx.job(current.job_id)
            if exact != current:
                return
            effect_state = ("canceled_after_io" if current.state is JobState.CANCELED else "unknown")
            terminal_checkpoint = replace(checkpoint, provider_effect_state=effect_state)
            replacement = (current.record_terminal_checkpoint(current.guard, terminal_checkpoint)
                           if current.state is JobState.CANCELED
                           else current.transition(JobState.FAILED, current.guard,
                                                   checkpoint=terminal_checkpoint))
            tx.save_job_cas(expected=current, replacement=replacement)
            event = self._event(tx, self._job_context(principal, current), replacement,
                                ("retrieval.job.canceled_after_io" if current.state is JobState.CANCELED
                                 else "retrieval.job.provider_effect_unknown"),
                                (("provider_effect_state", effect_state),))
            tx.append_events((event,))
            tx.commit()

    def _execution_snapshot(self, running: RetrievalJob, principal, *,
                            parser_policy_version: str, chunk_policy_version: str,
                            index_policy_version: str, provider_id: str, model_id: str,
                            model_version: str, normalization: str,
                            dimensions: int) -> tuple[IndexGeneration, IndexGeneration | None,
                                                       tuple[RetrievalSource, ...]]:
        with self._uow as tx:
            prior = tx.active_generation(deployment_id=running.deployment_id,
                owner_scope=running.owner_scope.value, domain_id=running.domain_id)
            target = tx.generation(index_id=running.index_id, generation=running.target_generation)
            if target is None:
                if running.kind not in (JobKind.BUILD, JobKind.INCREMENTAL) or prior is not None:
                    raise VersionConflict("exact target generation is absent")
                source = tx.source(running.source_id or "")
                if source is None:
                    raise NotFound("retrieval source")
                target = IndexGeneration(running.index_id, running.deployment_id, running.owner_scope,
                    running.domain_id, running.target_generation, 1, IndexState.BUILDING,
                    provider_id, model_id, model_version, normalization, dimensions,
                    parser_policy_version, chunk_policy_version, index_policy_version,
                    stable_id("ns", running.deployment_id, running.owner_scope.value,
                              running.domain_id, running.target_generation),
                    source.visible_watermark, running.activation_epoch, 0, 0)
                tx.save_index(target)
                tx.commit()
            if (target.index_id != running.index_id or target.generation != running.target_generation
                    or target.deployment_id != running.deployment_id
                    or target.owner_scope != running.owner_scope or target.domain_id != running.domain_id
                    or not target.compatible_embedding(provider_id=provider_id, model_id=model_id,
                        model_version=model_version, normalization=normalization, dimensions=dimensions)
                    or (target.parser_policy_version, target.chunk_policy_version,
                        target.index_policy_version) != (
                        parser_policy_version, chunk_policy_version, index_policy_version)):
                raise ProviderContractError("persisted target generation configuration mismatch")
            if running.kind is JobKind.REBUILD:
                if (target.state is not IndexState.REBUILDING or prior is None
                        or prior.state is not IndexState.READY or prior == target
                        or prior.generation >= target.generation):
                    raise VersionConflict("rebuild requires a distinct shadow and prior ready generation")
                sources = tx.sources_for_rebuild(deployment_id=running.deployment_id,
                    owner_scope=running.owner_scope.value, domain_id=running.domain_id,
                    visible_watermark=target.source_watermark, limit=min(1000, self._limits.max_chunks))
            else:
                source = tx.source(running.source_id or "")
                if source is None:
                    raise NotFound("retrieval source")
                sources = (source,)
                if target.state not in (IndexState.BUILDING, IndexState.READY):
                    raise VersionConflict("build or incremental target state is invalid")
            if not sources or any(source.deployment_id != running.deployment_id
                    or source.owner_scope != running.owner_scope or source.domain_id != running.domain_id
                    or source.state in (SourceState.TOMBSTONED, SourceState.DELETED)
                    for source in sources):
                raise VersionConflict("execution source snapshot is empty, foreign or ineligible")
        return target, prior, sources

    def _assert_pre_provider_snapshot(self, running: RetrievalJob, target: IndexGeneration,
                                      prior: IndexGeneration | None,
                                      sources: tuple[RetrievalSource, ...]) -> None:
        with self._uow as tx:
            if (tx.job(running.job_id) != running
                    or running.lease_expires_at is None
                    or running.lease_expires_at <= self._now()
                    or tx.generation(index_id=target.index_id, generation=target.generation) != target
                    or tx.active_generation(deployment_id=running.deployment_id,
                        owner_scope=running.owner_scope.value, domain_id=running.domain_id) != prior
                    or any(tx.source(source.source_id) != source for source in sources)):
                raise VersionConflict("job or fixed source/generation snapshot changed before provider mutation")

    @staticmethod
    def _validate_vector_receipt(receipt, context: ProviderAttemptContext,
                                 request_hash: str,
                                 expected_chunks: tuple[tuple[str, str, str, int, str, str, int, int, str], ...]) -> None:
        if (receipt.provider_receipt.context != context
                or receipt.provider_receipt.effect_class is not ProviderEffectClass.VECTOR_UPSERT
                or receipt.provider_receipt.request_hash != request_hash
                or receipt.accepted_chunks != expected_chunks):
            raise ProviderContractError("vector receipt escaped exact target generation or chunk identities")

    def _chunks(self, source: RetrievalSource, index: IndexGeneration,
                blocks: tuple[ParserBlock, ...],
                chunk_policy_version: str) -> tuple[tuple[Chunk, ...], tuple[str, ...]]:
        if not blocks or len(blocks) > self._limits.max_chunks:
            raise ProviderContractError("parser returned an empty or oversized block set")
        chunks, texts, prior_end = [], [], 0
        for expected_ordinal, block in enumerate(blocks):
            if type(block) is not ParserBlock or block.ordinal != expected_ordinal:
                raise ProviderContractError("parser block identities are unstable or unordered")
            encoded = block.normalized_text.encode("utf-8")
            if not encoded or len(encoded) > self._limits.max_chunk_bytes:
                raise ProviderContractError("parser block is empty or oversized")
            if block.span.kind == "byte" and block.span.start > block.span.end_exclusive:
                raise ProviderContractError("parser span is invalid")
            if block.span.kind == "byte" and prior_end and block.span.start < prior_end - self._limits.max_overlap_bytes:
                raise ProviderContractError("parser overlap exceeds the bound")
            prior_end = max(prior_end, block.span.end_exclusive)
            text_hash = canonical_hash([block.normalized_text])
            chunk_id = stable_id("chk", source.deployment_id, source.owner_scope.value,
                source.domain_id, source.source_id, source.source_version, block.parser_fingerprint,
                chunk_policy_version, block.ordinal, block.span.start, block.span.end_exclusive, text_hash)
            chunk_hash = canonical_hash([chunk_id, text_hash, block.span.span_hash])
            chunks.append(Chunk(chunk_id, source.deployment_id, source.owner_scope,
                index.index_id, index.namespace, index.generation, index.version,
                source.source_id,
                source.source_version, source.content_hash, source.domain_id,
                block.ordinal, text_hash, chunk_hash, block.parser_fingerprint,
                chunk_policy_version, block.span, source.raw_fact, source.memory_tree))
            texts.append(block.normalized_text)
        return tuple(chunks), tuple(texts)

    @staticmethod
    def _validate_vectors(vectors: tuple[tuple[float, ...], ...], count: int, dimensions: int) -> None:
        if type(vectors) is not tuple or len(vectors) != count:
            raise ProviderContractError("embedding count differs from chunk count")
        for vector in vectors:
            if type(vector) is not tuple or len(vector) != dimensions or any(
                    type(value) is not float or not math.isfinite(value) for value in vector):
                raise ProviderContractError("embedding vector is nonfinite or has wrong dimensions")

    @staticmethod
    def _citation(source: RetrievalSource, index: IndexGeneration, chunk: Chunk) -> Citation:
        citation_id = stable_id("cit", source.deployment_id, source.owner_scope.value,
            source.domain_id, source.source_id, source.source_version, index.index_id,
            index.generation, chunk.chunk_id, chunk.span.span_hash)
        return Citation(citation_id, source.deployment_id, source.owner_scope, source.domain_id,
            source.kind, source.source_id, source.source_version, source.content_hash,
            index.index_id, index.namespace, index.generation, index.version, chunk)

    def query(self, command: QueryCommand) -> QueryResult:
        if type(command) is not QueryCommand:
            raise ValidationError("command must be an exact QueryCommand")
        p, spec = command.principal, command.spec
        filter_keys = {key for key, _ in spec.metadata_filters}
        if spec.mode is QueryMode.EXACT_METADATA and not filter_keys.intersection(
                {"operation_id", "event_type", "correlation_id", "tool_id"}):
            raise ValidationError("exact metadata lookup requires an exact raw tool-log selector")
        if spec.mode is QueryMode.TREE_NAVIGATION and not filter_keys.intersection(
                {"node_id", "parent_node_id", "root_node_id"}):
            raise ValidationError("memory-tree navigation requires an exact tree selector")
        authorized = self._authorization.authorized_domains(p, spec.domains, READ_PERMISSION)
        if tuple(authorized) != spec.domains:
            raise ValidationError("query domain set is unknown, unauthorized, duplicate or widened")
        p.require(deployment_id=p.deployment_id, owner_scope=p.owner_scope,
                  permission=READ_PERMISSION, domains=spec.domains)
        vector_candidates: list[Candidate] = []
        lexical_candidates: list[Candidate] = []
        search_receipts: list[SearchReceipt] = []
        generations: list[tuple[str, int]] = []
        degraded: list[str] = []
        with self._uow as tx:
            snapshots: dict[str, IndexGeneration] = {}
            permission_snapshots: dict[str, str] = {}
            for domain in spec.domains:
                index = tx.active_generation(deployment_id=p.deployment_id,
                    owner_scope=p.owner_scope.value, domain_id=domain)
                if index is None or index.state not in (
                        (IndexState.READY, IndexState.DEGRADED)
                        if spec.mode is QueryMode.DEGRADED_FULL_TEXT and spec.allow_degraded
                        else (IndexState.READY,)):
                    raise ProviderContractError("a fixed ready active generation is required")
                snapshots[domain] = index
                permission_snapshots[domain] = self._permission_snapshot(p, spec, index)
                generations.append((index.index_id, index.generation))
            if spec.mode in (QueryMode.EXACT_METADATA, QueryMode.TREE_NAVIGATION):
                for index in snapshots.values():
                    permission_snapshot_id = permission_snapshots[index.domain_id]
                    filters = self._filters(p, spec, index, permission_snapshot_id)
                    request_hash = self._search_request_hash(
                        p, spec, index, "exact_metadata", filters,
                        permission_snapshot_id)
                    receipt = tx.exact_metadata_search(
                        query=spec, request_hash=request_hash, filters=filters,
                        permission_snapshot_id=permission_snapshot_id, index=index)
                    self._validate_search_receipt(
                        receipt, p, spec, index, "exact_metadata", request_hash,
                        filters, permission_snapshot_id)
                    search_receipts.append(receipt)
                    vector_candidates.extend(receipt.candidates)
            elif spec.mode is not QueryMode.DEGRADED_FULL_TEXT:
                for index in snapshots.values():
                    permission_snapshot_id = permission_snapshots[index.domain_id]
                    filters = self._filters(p, spec, index, permission_snapshot_id)
                    embedding_request = canonical_hash({
                        "query_id": spec.query_id, "query_mode": spec.mode.value,
                        "query_text_hash": canonical_hash([spec.text]),
                        "deployment_id": p.deployment_id,
                        "owner_scope": p.owner_scope.value,
                        "domain_id": index.domain_id, "index_id": index.index_id,
                        "namespace": index.namespace, "generation": index.generation,
                        "index_version": index.version,
                        "permission_snapshot_id": permission_snapshot_id})
                    embedded = self._embedding.embed_query(
                        request_hash=embedding_request, text=spec.text,
                        provider_id=index.provider_id,
                        model_id=index.model_id, model_version=index.model_version,
                        dimensions=index.dimensions, deadline_ms=spec.deadline_ms)
                    if (embedded.request_hash != embedding_request
                            or not index.compatible_embedding(provider_id=embedded.provider_id,
                            model_id=embedded.model_id, model_version=embedded.model_version,
                            normalization=embedded.normalization, dimensions=embedded.dimensions)):
                        raise ProviderContractError("query embedding is incompatible with active generation")
                    self._validate_vectors(embedded.vectors, 1, index.dimensions)
                    query_vector_hash = canonical_hash(list(embedded.vectors[0]))
                    request_hash = self._search_request_hash(
                        p, spec, index, "vector", filters,
                        permission_snapshot_id,
                        query_vector_hash=query_vector_hash,
                        query_embedding_receipt_id=embedded.receipt_id)
                    receipt = self._vector.search(
                        request_hash=request_hash, query=spec, index=index,
                        vector=embedded.vectors[0], limit=spec.candidate_limit,
                        metadata_filters=filters,
                        permission_snapshot_id=permission_snapshot_id,
                        query_vector_hash=query_vector_hash,
                        query_embedding_receipt_id=embedded.receipt_id)
                    self._validate_search_receipt(
                        receipt, p, spec, index, "vector", request_hash,
                        filters, permission_snapshot_id,
                        query_vector_hash=query_vector_hash,
                        query_embedding_receipt_id=embedded.receipt_id)
                    search_receipts.append(receipt)
                    vector_candidates.extend(receipt.candidates)
                    if spec.mode is QueryMode.HYBRID:
                        request_hash = self._search_request_hash(
                            p, spec, index, "fts", filters,
                            permission_snapshot_id)
                        receipt = self._fts.search(
                            request_hash=request_hash, query=spec, index=index,
                            limit=spec.candidate_limit, metadata_filters=filters,
                            permission_snapshot_id=permission_snapshot_id)
                        self._validate_search_receipt(
                            receipt, p, spec, index, "fts", request_hash,
                            filters, permission_snapshot_id)
                        search_receipts.append(receipt)
                        lexical_candidates.extend(receipt.candidates)
            else:
                if not spec.allow_degraded:
                    raise ValidationError("full-text fallback requires explicit degraded-mode consent")
                degraded.append("EXPLICIT_DEGRADED_FULL_TEXT")
                for index in snapshots.values():
                    permission_snapshot_id = permission_snapshots[index.domain_id]
                    filters = self._filters(p, spec, index, permission_snapshot_id)
                    request_hash = self._search_request_hash(
                        p, spec, index, "fts", filters, permission_snapshot_id)
                    receipt = self._fts.search(
                        request_hash=request_hash, query=spec, index=index,
                        limit=spec.candidate_limit, metadata_filters=filters,
                        permission_snapshot_id=permission_snapshot_id)
                    self._validate_search_receipt(
                        receipt, p, spec, index, "fts", request_hash,
                        filters, permission_snapshot_id)
                    search_receipts.append(receipt)
                    lexical_candidates.extend(receipt.candidates)
            self._validate_candidates(p, spec, vector_candidates, snapshots,
                                      permission_snapshots)
            self._validate_candidates(p, spec, lexical_candidates, snapshots,
                                      permission_snapshots)
            if spec.mode is QueryMode.HYBRID:
                ranked = self._fusion.fuse(vector_candidates, lexical_candidates)
            elif spec.mode is QueryMode.DEGRADED_FULL_TEXT:
                ranked = tuple(RankedCandidate(item, 1.0 / (60 + rank), None, rank)
                               for rank, item in enumerate(lexical_candidates, 1))
            else:
                ranked = tuple(RankedCandidate(item, item.vector_score or 0.0, rank, None)
                               for rank, item in enumerate(vector_candidates, 1))
            selected = [item for item in ranked if item.fusion_score >= spec.minimum_score][:spec.top_k]
            hits = []
            counts = {domain: 0 for domain in spec.domains}
            authoritative_citations: dict[str, Citation] = {}
            for receipt in search_receipts:
                for citation in receipt.citations:
                    prior = authoritative_citations.get(citation.chunk.chunk_id)
                    if prior is not None and prior != citation:
                        raise ProviderContractError("search receipts disagree on citation materialization")
                    authoritative_citations[citation.chunk.chunk_id] = citation
            for ranked_item in selected:
                candidate = ranked_item.candidate
                if counts[candidate.domain_id] >= spec.per_domain_limit:
                    continue
                citation = authoritative_citations.get(candidate.chunk_id)
                snapshot = snapshots[candidate.domain_id]
                permission_snapshot_id = permission_snapshots[candidate.domain_id]
                if citation is None or not self._citation_matches(candidate, citation, snapshot):
                    raise ProviderContractError("candidate, citation, chunk or fixed snapshot identity mismatch")
                if not self._authorization.source_is_current_and_queryable(
                        p, candidate.source_id, candidate.source_version, candidate.domain_id,
                        permission_snapshot_id):
                    raise ProviderContractError("candidate permission or current source queryability changed")
                snippet, redacted = tx.query_snippet(candidate.chunk_id, min(spec.context_budget, 4000))
                authority = (citation.chunk.raw_fact and "raw_authoritative_fact"
                             or citation.chunk.memory_tree and "rebuildable_abstraction"
                             or "immutable_source_content")
                reasons = (("VECTOR_SIMILARITY",) if ranked_item.vector_rank else ()) + (
                    ("LEXICAL_FUSION",) if ranked_item.lexical_rank else ())
                hits.append(QueryHit(candidate, ranked_item.fusion_score, citation.citation_id,
                                     snippet, redacted, authority, reasons))
                counts[candidate.domain_id] += 1
            tx.commit()
        fingerprint = canonical_hash({"query_id": spec.query_id, "mode": spec.mode.value,
            "generations": generations, "hits": [(hit.candidate.chunk_id, hit.fusion_score,
                                                     hit.citation_id) for hit in hits],
            "degraded": degraded, "fusion_version": self._fusion.version})
        return QueryResult(spec.query_id, spec.mode.value, tuple(generations), tuple(hits),
            tuple((domain, counts[domain]) for domain in spec.domains), tuple(degraded),
            len(ranked) > len(hits), fingerprint)

    @staticmethod
    def _permission_snapshot(principal, spec, index: IndexGeneration) -> str:
        return canonical_hash({
            "principal_id": principal.principal_id,
            "deployment_id": principal.deployment_id,
            "owner_scope": principal.owner_scope.value,
            "permissions": sorted(principal.permissions),
            "principal_domains": sorted(principal.domains),
            "requested_domains": spec.domains,
            "metadata_filters": spec.metadata_filters,
            "permission": READ_PERMISSION,
            "domain_id": index.domain_id,
            "index_id": index.index_id,
            "namespace": index.namespace,
            "generation": index.generation,
            "index_version": index.version,
        })

    @staticmethod
    def _filters(principal, spec, index: IndexGeneration,
                 permission_snapshot_id: str) -> dict[str, str]:
        filters = dict(spec.metadata_filters)
        mandatory = {"deployment_id": principal.deployment_id,
                     "owner_scope": principal.owner_scope.value,
                     "domain_id": index.domain_id, "index_id": index.index_id,
                     "namespace": index.namespace, "generation": str(index.generation),
                     "index_version": str(index.version),
                     "source_state": SourceState.ACTIVE.value,
                     "permission": "allowed",
                     "permission_snapshot_id": permission_snapshot_id}
        if any(key in filters and filters[key] != value for key, value in mandatory.items()):
            raise ValidationError("query metadata filters conflict with the mandatory snapshot")
        filters.update(mandatory)
        return dict(sorted(filters.items()))

    @staticmethod
    def _search_request_hash(principal, spec, index: IndexGeneration,
                             provider_kind: str, filters: Mapping[str, str],
                             permission_snapshot_id: str, *,
                             query_vector_hash: str | None = None,
                             query_embedding_receipt_id: str | None = None) -> str:
        return canonical_hash({
            "query_id": spec.query_id, "query_mode": spec.mode.value,
            "query_text_hash": canonical_hash([spec.text]),
            "top_k": spec.top_k, "candidate_limit": spec.candidate_limit,
            "minimum_score": spec.minimum_score,
            "provider_kind": provider_kind,
            "deployment_id": principal.deployment_id,
            "owner_scope": principal.owner_scope.value,
            "domain_id": index.domain_id, "index_id": index.index_id,
            "namespace": index.namespace, "generation": index.generation,
            "index_version": index.version,
            "permission_snapshot_id": permission_snapshot_id,
            "query_vector_hash": query_vector_hash,
            "query_embedding_receipt_id": query_embedding_receipt_id,
            "metadata_filters": tuple(sorted(filters.items()))})

    def _validate_search_receipt(self, receipt: SearchReceipt, principal, spec,
                                 index: IndexGeneration, provider_kind: str,
                                 request_hash: str, filters: Mapping[str, str],
                                 permission_snapshot_id: str, *,
                                 query_vector_hash: str | None = None,
                                 query_embedding_receipt_id: str | None = None) -> None:
        if (type(receipt) is not SearchReceipt
                or receipt.provider_kind != provider_kind
                or receipt.query_id != spec.query_id
                or receipt.query_mode != spec.mode.value
                or receipt.request_hash != request_hash
                or receipt.metadata_filters != tuple(sorted(filters.items()))
                or receipt.permission_snapshot_id != permission_snapshot_id
                or receipt.deployment_id != principal.deployment_id
                or receipt.owner_scope != principal.owner_scope
                or receipt.domain_id != index.domain_id
                or receipt.index_id != index.index_id
                or receipt.namespace != index.namespace
                or receipt.generation != index.generation
                or receipt.index_version != index.version
                or receipt.query_vector_hash != query_vector_hash
                or receipt.query_embedding_receipt_id != query_embedding_receipt_id
                or len(receipt.candidates) > spec.candidate_limit
                or len(receipt.citations) != len(receipt.candidates)
                or len({item.chunk_id for item in receipt.candidates}) != len(receipt.candidates)
                or {item.chunk.chunk_id for item in receipt.citations}
                   != {item.chunk_id for item in receipt.candidates}):
            raise ProviderContractError("search receipt escaped exact request, filters or fixed snapshot")
        citations = {item.chunk.chunk_id: item for item in receipt.citations}
        for candidate in receipt.candidates:
            citation = citations[candidate.chunk_id]
            if (candidate.permission_snapshot_id != permission_snapshot_id
                    or citation.permission_snapshot_id != permission_snapshot_id
                    or not self._citation_matches(candidate, citation, index)):
                raise ProviderContractError("search receipt candidate/citation chain is not authoritative")

    def _validate_candidates(self, principal, spec, candidates: Iterable[Candidate],
                             snapshots: Mapping[str, IndexGeneration],
                             permission_snapshots: Mapping[str, str]) -> None:
        items = tuple(candidates)
        if len(items) > self._limits.max_candidates or len({item.chunk_id for item in items}) != len(items):
            raise ProviderContractError("candidate set is oversized or has unstable duplicate identities")
        for item in items:
            index = snapshots.get(item.domain_id)
            permission_snapshot_id = permission_snapshots.get(item.domain_id)
            if (index is None or item.domain_id not in spec.domains
                    or item.deployment_id != principal.deployment_id
                    or item.owner_scope != principal.owner_scope
                    or item.index_id != index.index_id or item.namespace != index.namespace
                    or item.generation != index.generation or item.index_version != index.version
                    or item.permission_snapshot_id != permission_snapshot_id
                    or dict(item.metadata) != self._filters(
                        principal, spec, index, permission_snapshot_id or "")
                    or not self._authorization.source_is_current_and_queryable(
                        principal, item.source_id, item.source_version, item.domain_id,
                        item.permission_snapshot_id)):
                raise ProviderContractError("candidate escaped mandatory metadata and permission filters")

    @staticmethod
    def _citation_matches(candidate: Candidate, citation: Citation,
                          index: IndexGeneration) -> bool:
        chunk = citation.chunk
        return (candidate.deployment_id == citation.deployment_id == chunk.deployment_id == index.deployment_id
            and candidate.owner_scope == citation.owner_scope == chunk.owner_scope == index.owner_scope
            and candidate.domain_id == citation.domain_id == chunk.domain_id == index.domain_id
            and candidate.index_id == citation.index_id == chunk.index_id == index.index_id
            and candidate.namespace == citation.namespace == chunk.namespace == index.namespace
            and candidate.generation == citation.index_generation == chunk.generation == index.generation
            and candidate.index_version == citation.index_version == chunk.index_version == index.version
            and candidate.permission_snapshot_id == citation.permission_snapshot_id
            and candidate.source_id == citation.source_id == chunk.source_id
            and candidate.source_version == citation.source_version == chunk.source_version
            and candidate.source_hash == citation.source_hash == chunk.source_hash
            and candidate.chunk_id == chunk.chunk_id and candidate.chunk_hash == chunk.chunk_hash
            and candidate.chunk_ordinal == chunk.ordinal
            and candidate.source_span == chunk.span)

    def reconcile_unknown_job(self, job_id: str, principal) -> MaintenanceResult:
        """Record an authoritative provider reconciliation without blind replay."""
        with self._uow as tx:
            job = tx.job(job_id)
        if (job is None or job.state is not JobState.FAILED or job.checkpoint is None
                or job.checkpoint.provider_effect_state != "unknown"):
            raise VersionConflict("only a failed UNKNOWN provider effect may be reconciled")
        principal.require(deployment_id=job.deployment_id, owner_scope=job.owner_scope,
                          permission=ADMIN_PERMISSION, domains=(job.domain_id,))
        recorded = tuple(self._receipt_from_entry(item)
                         for item in job.checkpoint.provider_receipts)
        intents = tuple(self._intent_from_entry(item)
                        for item in job.checkpoint.provider_effect_intents)
        if (not intents or len({item.effect_class for item in intents}) != len(intents)
                or len({item.effect_class for item in recorded}) != len(recorded)):
            raise ProviderContractError("UNKNOWN job lacks a complete unique provider intent set")
        context = intents[0].context
        by_recorded_effect = {item.effect_class: item for item in recorded}
        if (any(item.context != context for item in intents + recorded)
                or not set(by_recorded_effect) <= {item.effect_class for item in intents}):
            raise ProviderContractError("UNKNOWN provider intents do not share one attempt context")
        embedding_intents = tuple(item for item in intents
                                  if item.effect_class is ProviderEffectClass.EMBEDDING)
        vector_intents = tuple(item for item in intents
                               if item.effect_class.value.startswith("vector_"))
        fts_intents = tuple(item for item in intents
                            if item.effect_class.value.startswith("fts_"))
        reconciled: list[ProviderReceipt] = []
        if embedding_intents:
            reconciled.extend(self._embedding.reconcile(
                context=context, intents=embedding_intents,
                receipts=tuple(by_recorded_effect[item.effect_class]
                               for item in embedding_intents
                               if item.effect_class in by_recorded_effect)))
        if vector_intents:
            reconciled.extend(self._vector.reconcile(
                context=context, intents=vector_intents,
                receipts=tuple(by_recorded_effect[item.effect_class]
                               for item in vector_intents
                               if item.effect_class in by_recorded_effect)))
        if fts_intents:
            reconciled.extend(self._fts.reconcile(
                context=context, intents=fts_intents,
                receipts=tuple(by_recorded_effect[item.effect_class]
                               for item in fts_intents
                               if item.effect_class in by_recorded_effect)))
        if any(type(item) is not ProviderReceipt for item in reconciled):
            raise ProviderContractError("provider reconciliation returned a noncanonical receipt")
        by_effect = {item.effect_class: item for item in reconciled}
        if (len(by_effect) != len(intents)
                or set(by_effect) != {item.effect_class for item in intents}):
            raise ProviderContractError("provider reconciliation did not cover every durable effect intent")
        for intent in intents:
            current = by_effect[intent.effect_class]
            if (type(current) is not ProviderReceipt or current.context != context
                    or current.request_hash != intent.request_hash
                    or current.outcome not in {ProviderEffectOutcome.APPLIED,
                                               ProviderEffectOutcome.VERIFIED,
                                               ProviderEffectOutcome.CONFIRMED_NOT_APPLIED,
                                               ProviderEffectOutcome.UNKNOWN}):
                raise ProviderContractError("provider reconciliation changed attempt or request identity")
        ordered = tuple(by_effect[item.effect_class] for item in intents)
        outcomes = {item.outcome for item in ordered}
        effect_state = ("unknown" if ProviderEffectOutcome.UNKNOWN in outcomes
                        else "verified" if outcomes.intersection({
                            ProviderEffectOutcome.APPLIED, ProviderEffectOutcome.VERIFIED})
                        else "confirmed_not_applied")
        receipts = tuple(item.checkpoint_entry() for item in ordered)
        checkpoint = replace(job.checkpoint, provider_effect_state=effect_state,
                             provider_receipt_hash=canonical_hash({
                                 "intents": job.checkpoint.provider_effect_intents,
                                 "receipts": receipts}),
                             provider_receipts=receipts,
                             next_eligibility=self._now())
        with self._uow as tx:
            current = tx.job(job.job_id)
            if current != job:
                raise VersionConflict("job changed during provider reconciliation")
            updated = job.record_terminal_checkpoint(job.guard, checkpoint)
            tx.save_job_cas(expected=job, replacement=updated)
            event = self._event(tx, self._job_context(principal, job), updated,
                                "retrieval.job.provider_reconciled",
                                (("provider_effect_state", effect_state),))
            tx.append_events((event,))
            tx.commit()
        return self._result(updated, "retrieval_job")

    def recover_expired_jobs(self, principal, jobs: tuple[RetrievalJob, ...], *, limit: int = 100) -> tuple[str, ...]:
        """Bounded restart recovery; adapters supply an owner-scoped expired-job batch."""
        if not 1 <= limit <= 100 or len(jobs) > limit:
            raise ValidationError("recovery batch is outside bounds")
        recovered = []
        now = self._now()
        for supplied in jobs:
            with self._uow as tx:
                current = tx.job(supplied.job_id)
            if (current != supplied or supplied.lease_expires_at is None
                    or supplied.lease_expires_at > now
                    or supplied.state not in (JobState.LEASED, JobState.RUNNING, JobState.CHECKPOINTED)):
                continue
            principal.require(deployment_id=supplied.deployment_id, owner_scope=supplied.owner_scope,
                              permission=ADMIN_PERMISSION, domains=(supplied.domain_id,))
            try:
                no_provider_io = current.state is JobState.LEASED
                if current.state in (JobState.LEASED, JobState.CHECKPOINTED):
                    current, _ = self._durable_job_transition(current, principal, JobState.RUNNING,
                                                               "retrieval.job.recovery_running")
                checkpoint = JobCheckpoint(current.source_version,
                    current.checkpoint.chunk_progress if current.checkpoint else 0,
                    current.checkpoint.embedding_batch if current.checkpoint else 0,
                    current.checkpoint.vector_receipt if current.checkpoint else None,
                    current.checkpoint.verification_progress if current.checkpoint else 0,
                    current.attempt, now,
                    "confirmed_not_applied" if no_provider_io else "unknown",
                    current.checkpoint.provider_receipt_hash if current.checkpoint else None,
                    current.checkpoint.provider_receipts if current.checkpoint else (),
                    current.checkpoint.provider_effect_intents if current.checkpoint else ())
                current, _ = self._durable_job_transition(current, principal, JobState.FAILED,
                                                           "retrieval.job.recovery_failed", checkpoint)
                if no_provider_io and current.attempt < self._limits.max_attempts:
                    current, _ = self._durable_job_transition(current, principal, JobState.QUEUED,
                                                               "retrieval.job.recovery_queued")
                recovered.append(current.job_id)
            except VersionConflict:
                continue
        return tuple(recovered)
