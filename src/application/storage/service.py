"""CMP-11 application services; all durable effects cross declared ports."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json

from src.domain.storage import (
    ArtifactProjection,
    ArtifactRecord,
    ArtifactState,
    BlobFact,
    OutputState,
    ProjectionCursor,
    StorageConflict,
    StorageEvent,
    StorageIdempotency,
    StorageIntegrityError,
    StorageNotFound,
    StoragePermissionDenied,
    StorageValidationError,
    StructuredOutputRecord,
    exact_time,
    new_structured_output,
    typed_facts_hash,
    validate_presentation,
    validate_structured_payload,
)

from .commands import (
    ArtifactMutationCommand,
    ArtifactReadQuery,
    ArtifactReadResult,
    PolishOutputCommand,
    OutputReadQuery,
    OutputReadResult,
    PublicFileQuery,
    PublicFileResult,
    RebuildProjectionCommand,
    ReplayProjectionCommand,
    RecoverArtifactsCommand,
    ReserveArtifactCommand,
    StageBlobCommand,
    StorageContext,
    StorageResult,
    StorageResultKind,
    ValidateOutputCommand,
)
from .ports import (
    ContentAddressedBlobPort,
    PublicFilePort,
    StorageAuditPort,
    StorageClockPort,
    StorageTransactionPort,
    StorageUnitOfWorkPort,
)


READ = "storage.read"
WRITE = "storage.write"
ADMIN = "storage.admin"
OUTPUT_WRITE = "output.write"
PROJECTION_REBUILD = "projection.rebuild"
PUBLIC_READ = "public_file.read"


class StorageService:
    def __init__(self, unit_of_work: StorageUnitOfWorkPort,
                 blobs: ContentAddressedBlobPort, clock: StorageClockPort,
                 audit: StorageAuditPort) -> None:
        if unit_of_work is None or blobs is None or clock is None or audit is None:
            raise StorageValidationError("all storage ports are required")
        self._uow = unit_of_work
        self._blobs = blobs
        self._clock = clock
        self._audit_port = audit

    def _now(self) -> datetime:
        return exact_time(self._clock.now(), "clock.now")

    @staticmethod
    def _same_resource(left, right) -> bool:
        return (type(left) is type(right)
                and left.deployment_id == right.deployment_id
                and left.owner_scope == right.owner_scope
                and left.resource_id == right.resource_id)

    @staticmethod
    def _replay(tx: StorageTransactionPort, context: StorageContext,
                request_hash: str) -> StorageResult | None:
        record = tx.idempotency(principal_id=context.principal.principal_id,
                                key=context.idempotency_key)
        if record is None:
            return None
        if (type(record) is not StorageIdempotency
                or record.request_hash != request_hash
                or type(record.result) is not StorageResult):
            raise StorageConflict("Idempotency key is bound to another request")
        return record.result.as_replay()

    @staticmethod
    def _event(tx: StorageTransactionPort, *, artifact: ArtifactRecord | None,
               context: StorageContext, resource_id: str, event_type: str,
               occurred_at: datetime, version: int, activation_epoch: int,
               fencing_token: int,
               attributes: tuple[tuple[str, str | int | bool], ...]) -> StorageEvent:
        stream_id = f"storage:{resource_id}"
        event_id, stream_seq = tx.next_event_identity(stream_id=stream_id)
        owner_scope = context.identity.owner_scope if artifact is None else artifact.identity.owner_scope
        return StorageEvent(
            event_id, stream_id, stream_seq, event_type,
            context.identity.correlation_id, context.causation_id,
            context.principal.principal_id, owner_scope, occurred_at,
            version, activation_epoch, fencing_token, attributes,
        )

    @staticmethod
    def _finish(tx: StorageTransactionPort, *, context: StorageContext,
                request_hash: str, result: StorageResult,
                events: tuple[StorageEvent, ...]) -> StorageResult:
        if (type(result) is not StorageResult or type(events) is not tuple
                or any(type(event) is not StorageEvent for event in events)):
            raise StorageValidationError("finish facts must be exact")
        for event in events:
            tx.append_event(event)
        stored = StorageResult(
            result.kind, result.resource_id, result.version,
            result.activation_epoch, result.fencing_token, result.state,
            result.attributes, tuple(event.event_id for event in events), False,
        )
        tx.save_idempotency(StorageIdempotency(
            context.principal.principal_id, context.idempotency_key,
            context.identity.owner_scope, request_hash, stored,
        ))
        tx.commit()
        return stored

    def _audit(self, result: StorageResult, operation: str) -> None:
        self._audit_port.emit({
            "component_id": "CMP-11",
            "operation": operation,
            "resource_id": result.resource_id,
            "version": result.version,
            "activation_epoch": result.activation_epoch,
            "fencing_token": result.fencing_token,
            "state": result.state,
            "replayed": result.replayed,
        })

    @staticmethod
    def _artifact_result(record: ArtifactRecord) -> StorageResult:
        return StorageResult(
            StorageResultKind.ARTIFACT, record.artifact_id, record.version,
            record.activation_epoch, record.fencing_token, record.state.value,
            (("blob_hash", record.blob_hash), ("size", record.size),
             ("media_type", record.media_type), ("display_name", record.display_name),
             ("reservation_id", record.reservation_id)),
        )

    @staticmethod
    def _projection(record: ArtifactRecord, event_id: int) -> ArtifactProjection:
        return ArtifactProjection(
            record.artifact_id, record.identity.owner_scope, record.version,
            record.state, record.blob_hash, record.size, record.media_type,
            record.display_name, record.producer, record.retention,
            record.created_at, event_id,
        )

    def reserve_artifact(self, command: ReserveArtifactCommand) -> StorageResult:
        if type(command) is not ReserveArtifactCommand:
            raise StorageValidationError("command must be exact")
        context = command.context
        context.principal.require(context.identity, WRITE)
        if (context.expected_version != 0 or context.expected_activation_epoch != 1
                or context.expected_fencing_token != 1):
            raise StorageConflict()
        request_hash = context.hash("artifact.reserve", (
            command.reservation_id, command.blob.digest, command.blob.size,
            command.media_type, command.display_name, command.producer,
            command.parent_ref or "none", command.transform or "none", command.retention,
        ))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "artifact.reserve")
                return replay
            if tx.artifact(artifact_id=context.identity.resource_id,
                           deployment_id=context.identity.deployment_id,
                           owner_scope=context.identity.owner_scope) is not None:
                raise StorageConflict("Artifact identity already exists")
            record = ArtifactRecord(
                context.identity, context.identity.resource_id, command.reservation_id,
                1, 1, 1, ArtifactState.STAGING, command.blob.digest,
                command.blob.size, command.media_type, command.display_name,
                command.producer, command.parent_ref, command.transform,
                command.retention, now, now,
            )
            tx.save_artifact(record)
            event = self._event(
                tx, artifact=record, context=context, resource_id=record.artifact_id,
                event_type="artifact.staging", occurred_at=now, version=record.version,
                activation_epoch=record.activation_epoch,
                fencing_token=record.fencing_token,
                attributes=(("artifact_id", record.artifact_id),
                            ("reservation_id", record.reservation_id),
                            ("blob_hash", record.blob_hash), ("size", record.size)),
            )
            tx.save_projection(self._projection(record, event.event_id))
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=self._artifact_result(record), events=(event,))
        self._audit(result, "artifact.reserve")
        return result

    def stage_blob(self, command: StageBlobCommand) -> StorageResult:
        if type(command) is not StageBlobCommand:
            raise StorageValidationError("command must be exact")
        context = command.context
        context.principal.require(context.identity, WRITE)
        actual = BlobFact.from_bytes(command.content)
        request_hash = context.hash("artifact.stage_blob", (
            command.reservation_id, actual.digest, actual.size,
        ))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "artifact.stage_blob")
                return replay
            record = tx.artifact(artifact_id=context.identity.resource_id,
                                 deployment_id=context.identity.deployment_id,
                                 owner_scope=context.identity.owner_scope)
            self._require_current(record, context, ArtifactState.STAGING)
            assert record is not None
            if record.reservation_id != command.reservation_id or actual != BlobFact(record.blob_hash, record.size):
                raise StorageIntegrityError()
        self._blobs.stage(reservation_id=command.reservation_id,
                          digest=actual.digest, content=command.content)
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "artifact.stage_blob")
                return replay
            record = tx.artifact(artifact_id=context.identity.resource_id,
                                 deployment_id=context.identity.deployment_id,
                                 owner_scope=context.identity.owner_scope)
            self._require_current(record, context, ArtifactState.STAGING)
            assert record is not None
            event = self._event(
                tx, artifact=record, context=context, resource_id=record.artifact_id,
                event_type="artifact.blob_staged", occurred_at=now,
                version=record.version, activation_epoch=record.activation_epoch,
                fencing_token=record.fencing_token,
                attributes=(("artifact_id", record.artifact_id),
                            ("reservation_id", record.reservation_id),
                            ("blob_hash", actual.digest), ("size", actual.size)),
            )
            base = StorageResult(
                StorageResultKind.BLOB, record.artifact_id, record.version,
                record.activation_epoch, record.fencing_token, "staged",
                (("reservation_id", record.reservation_id),
                 ("blob_hash", actual.digest), ("size", actual.size)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=base, events=(event,))
        self._audit(result, "artifact.stage_blob")
        return result

    def commit_artifact(self, command: ArtifactMutationCommand) -> StorageResult:
        if type(command) is not ArtifactMutationCommand:
            raise StorageValidationError("command must be exact")
        context = command.context
        context.principal.require(context.identity, WRITE)
        request_hash = context.hash("artifact.commit", (command.artifact_id,))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "artifact.commit")
                return replay
            record = tx.artifact(artifact_id=command.artifact_id,
                                 deployment_id=context.identity.deployment_id,
                                 owner_scope=context.identity.owner_scope)
            self._require_current(record, context, ArtifactState.STAGING)
            assert record is not None
        content = self._blobs.read_staged(reservation_id=record.reservation_id,
                                          digest=record.blob_hash)
        if content is None:
            raise StorageIntegrityError()
        fact = BlobFact(record.blob_hash, record.size)
        fact.verify(content)
        self._blobs.commit(reservation_id=record.reservation_id, digest=record.blob_hash)
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "artifact.commit")
                return replay
            current = tx.artifact(artifact_id=command.artifact_id,
                                  deployment_id=context.identity.deployment_id,
                                  owner_scope=context.identity.owner_scope)
            self._require_current(current, context, ArtifactState.STAGING)
            assert current is not None
            committed = current.transition(
                ArtifactState.COMMITTED,
                expected_version=context.expected_version,
                expected_activation_epoch=context.expected_activation_epoch,
                fencing_token=context.expected_fencing_token, now=now,
                actual_size=fact.size, actual_digest=fact.digest,
            )
            tx.save_artifact(committed)
            event = self._event(
                tx, artifact=committed, context=context, resource_id=committed.artifact_id,
                event_type="artifact.committed", occurred_at=now,
                version=committed.version, activation_epoch=committed.activation_epoch,
                fencing_token=committed.fencing_token,
                attributes=(("artifact_id", committed.artifact_id),
                            ("blob_hash", committed.blob_hash), ("size", committed.size)),
            )
            tx.save_projection(self._projection(committed, event.event_id))
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=self._artifact_result(committed), events=(event,))
        self._audit(result, "artifact.commit")
        return result

    def begin_delete(self, command: ArtifactMutationCommand) -> StorageResult:
        return self._transition_artifact(command, ArtifactState.COMMITTED,
                                         ArtifactState.DELETING, "artifact.deleting")

    def finish_delete(self, command: ArtifactMutationCommand) -> StorageResult:
        if type(command) is not ArtifactMutationCommand:
            raise StorageValidationError("command must be exact")
        context = command.context
        context.principal.require(context.identity, WRITE)
        request_hash = context.hash("artifact.finish_delete", (command.artifact_id,))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "artifact.finish_delete")
                return replay
            record = tx.artifact(artifact_id=command.artifact_id,
                                 deployment_id=context.identity.deployment_id,
                                 owner_scope=context.identity.owner_scope)
            self._require_current(record, context, ArtifactState.DELETING)
            assert record is not None
        self._blobs.delete(digest=record.blob_hash)
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "artifact.finish_delete")
                return replay
            current = tx.artifact(artifact_id=command.artifact_id,
                                  deployment_id=context.identity.deployment_id,
                                  owner_scope=context.identity.owner_scope)
            self._require_current(current, context, ArtifactState.DELETING)
            assert current is not None
            deleted = current.transition(
                ArtifactState.DELETED, expected_version=context.expected_version,
                expected_activation_epoch=context.expected_activation_epoch,
                fencing_token=context.expected_fencing_token, now=now,
            )
            tx.save_artifact(deleted)
            event = self._event(
                tx, artifact=deleted, context=context, resource_id=deleted.artifact_id,
                event_type="artifact.deleted", occurred_at=now,
                version=deleted.version, activation_epoch=deleted.activation_epoch,
                fencing_token=deleted.fencing_token,
                attributes=(("artifact_id", deleted.artifact_id),),
            )
            tx.save_projection(self._projection(deleted, event.event_id))
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=self._artifact_result(deleted), events=(event,))
        self._audit(result, "artifact.finish_delete")
        return result

    def _transition_artifact(self, command: ArtifactMutationCommand,
                             required: ArtifactState, target: ArtifactState,
                             event_type: str) -> StorageResult:
        if type(command) is not ArtifactMutationCommand:
            raise StorageValidationError("command must be exact")
        context = command.context
        context.principal.require(context.identity, WRITE)
        request_hash = context.hash(event_type, (command.artifact_id,))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, event_type)
                return replay
            record = tx.artifact(artifact_id=command.artifact_id,
                                 deployment_id=context.identity.deployment_id,
                                 owner_scope=context.identity.owner_scope)
            self._require_current(record, context, required)
            assert record is not None
            changed = record.transition(
                target, expected_version=context.expected_version,
                expected_activation_epoch=context.expected_activation_epoch,
                fencing_token=context.expected_fencing_token, now=now,
            )
            tx.save_artifact(changed)
            event = self._event(
                tx, artifact=changed, context=context, resource_id=changed.artifact_id,
                event_type=event_type, occurred_at=now, version=changed.version,
                activation_epoch=changed.activation_epoch,
                fencing_token=changed.fencing_token,
                attributes=(("artifact_id", changed.artifact_id),
                            ("state", changed.state.value)),
            )
            tx.save_projection(self._projection(changed, event.event_id))
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=self._artifact_result(changed), events=(event,))
        self._audit(result, event_type)
        return result

    @staticmethod
    def _require_current(record: ArtifactRecord | None, context: StorageContext,
                         state: ArtifactState) -> None:
        if record is None:
            raise StorageNotFound("artifact")
        if (type(record) is not ArtifactRecord
                or record.identity.deployment_id != context.identity.deployment_id
                or record.identity.owner_scope != context.identity.owner_scope
                or record.artifact_id != context.identity.resource_id):
            raise StoragePermissionDenied()
        record.compare(expected_version=context.expected_version,
                       expected_activation_epoch=context.expected_activation_epoch,
                       fencing_token=context.expected_fencing_token)
        if record.state is not state:
            raise StorageConflict("Artifact is not in the required state")

    def read_artifact(self, query: ArtifactReadQuery) -> ArtifactReadResult:
        if type(query) is not ArtifactReadQuery:
            raise StorageValidationError("query must be exact")
        query.principal.require(query.identity, READ)
        with self._uow as tx:
            record = tx.artifact(artifact_id=query.identity.resource_id,
                                 deployment_id=query.identity.deployment_id,
                                 owner_scope=query.identity.owner_scope)
            if type(record) is not ArtifactRecord:
                raise StorageNotFound("artifact")
            record.compare(expected_version=query.expected_version,
                           expected_activation_epoch=query.expected_activation_epoch,
                           fencing_token=query.fencing_token)
            if record.state is not ArtifactState.COMMITTED:
                raise StorageConflict("Artifact is not publicly readable")
        content = self._blobs.read(digest=record.blob_hash)
        BlobFact(record.blob_hash, record.size).verify(content)
        result = self._artifact_result(record)
        self._audit(result, "artifact.read")
        return ArtifactReadResult(result, content)

    def validate_output(self, command: ValidateOutputCommand) -> StorageResult:
        if type(command) is not ValidateOutputCommand:
            raise StorageValidationError("command must be exact")
        context = command.context
        context.principal.require(context.identity, OUTPUT_WRITE)
        if (context.expected_version != 0 or context.expected_activation_epoch != 1
                or context.expected_fencing_token != 1):
            raise StorageConflict()
        clean = validate_structured_payload(command.payload, context.identity.owner_scope)
        facts_hash = typed_facts_hash(clean)
        request_hash = context.hash("output.validate", (command.operation_id, facts_hash))
        now = self._now()
        output = new_structured_output(context.identity, command.operation_id, clean, now)
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "output.validate")
                return replay
            if tx.output(output_id=output.output_id,
                         deployment_id=context.identity.deployment_id,
                         owner_scope=context.identity.owner_scope) is not None:
                raise StorageConflict("Output identity already exists")
            tx.save_output(output)
            event = self._event(
                tx, artifact=None, context=context, resource_id=output.output_id,
                event_type="output.validated", occurred_at=now,
                version=output.version, activation_epoch=output.activation_epoch,
                fencing_token=output.fencing_token,
                attributes=(("output_id", output.output_id),
                            ("operation_id", output.operation_id),
                            ("typed_hash", output.pre_typed_hash)),
            )
            base = StorageResult(
                StorageResultKind.OUTPUT, output.output_id, output.version,
                output.activation_epoch, output.fencing_token, output.state.value,
                (("operation_id", output.operation_id),
                 ("pre_typed_hash", output.pre_typed_hash)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=base, events=(event,))
        self._audit(result, "output.validate")
        return result

    def polish_output(self, command: PolishOutputCommand) -> StorageResult:
        if type(command) is not PolishOutputCommand:
            raise StorageValidationError("command must be exact")
        context = command.context
        context.principal.require(context.identity, OUTPUT_WRITE)
        presentation = validate_presentation(command.presentation)
        presentation_hash = hashlib.sha256(json.dumps(
            presentation, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        request_hash = context.hash("output.polish", (command.output_id, presentation_hash))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "output.polish")
                return replay
            output = tx.output(output_id=command.output_id,
                               deployment_id=context.identity.deployment_id,
                               owner_scope=context.identity.owner_scope)
            if type(output) is not StructuredOutputRecord:
                raise StorageNotFound("output")
            if not self._same_resource(output.identity, context.identity):
                raise StoragePermissionDenied()
            polished = output.polish(
                presentation, expected_version=context.expected_version,
                expected_activation_epoch=context.expected_activation_epoch,
                fencing_token=context.expected_fencing_token, now=now,
            )
            tx.save_output(polished)
            event = self._event(
                tx, artifact=None, context=context, resource_id=polished.output_id,
                event_type="output.polished", occurred_at=now,
                version=polished.version, activation_epoch=polished.activation_epoch,
                fencing_token=polished.fencing_token,
                attributes=(("output_id", polished.output_id),
                            ("operation_id", polished.operation_id),
                            ("pre_typed_hash", polished.pre_typed_hash),
                            ("post_typed_hash", polished.post_typed_hash or "")),
            )
            base = StorageResult(
                StorageResultKind.OUTPUT, polished.output_id, polished.version,
                polished.activation_epoch, polished.fencing_token,
                polished.state.value,
                (("operation_id", polished.operation_id),
                 ("pre_typed_hash", polished.pre_typed_hash),
                 ("post_typed_hash", polished.post_typed_hash or ""),
                 ("structured_facts_preserved",
                  polished.pre_typed_hash == polished.post_typed_hash)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=base, events=(event,))
        self._audit(result, "output.polish")
        return result

    def read_output(self, query: OutputReadQuery) -> OutputReadResult:
        if type(query) is not OutputReadQuery:
            raise StorageValidationError("query must be exact")
        query.principal.require(query.identity, READ)
        with self._uow as tx:
            output = tx.output(output_id=query.identity.resource_id,
                               deployment_id=query.identity.deployment_id,
                               owner_scope=query.identity.owner_scope)
            if type(output) is not StructuredOutputRecord:
                raise StorageNotFound("output")
        result = StorageResult(
            StorageResultKind.OUTPUT, output.output_id, output.version,
            output.activation_epoch, output.fencing_token, output.state.value,
            (("operation_id", output.operation_id),
             ("pre_typed_hash", output.pre_typed_hash),
             ("post_typed_hash", output.post_typed_hash or "none")),
        )
        self._audit(result, "output.read")
        return OutputReadResult(result, output.post_payload_json or output.pre_payload_json)

    def recover_artifacts(self, command: RecoverArtifactsCommand) -> StorageResult:
        if type(command) is not RecoverArtifactsCommand:
            raise StorageValidationError("command must be exact")
        context = command.context
        context.principal.require(context.identity, ADMIN)
        request_hash = context.hash("artifact.recover", (command.limit,))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "artifact.recover")
                return replay
            candidates = tx.recovery_candidates(
                deployment_id=context.identity.deployment_id,
                owner_scope=context.identity.owner_scope, limit=command.limit,
            )
        observations: dict[str, tuple[BlobFact | None, bool]] = {}
        for record in candidates:
            if type(record) is not ArtifactRecord:
                raise StorageValidationError("recovery returned an undeclared record")
            if record.state is ArtifactState.STAGING:
                try:
                    content = self._blobs.read_staged(
                        reservation_id=record.reservation_id, digest=record.blob_hash,
                    )
                except StorageIntegrityError:
                    content = None
                if content is None:
                    self._blobs.discard_staged(
                        reservation_id=record.reservation_id, digest=record.blob_hash,
                    )
                    observations[record.artifact_id] = (None, False)
                else:
                    try:
                        fact = BlobFact.from_bytes(content)
                        BlobFact(record.blob_hash, record.size).verify(content)
                    except StorageIntegrityError:
                        observations[record.artifact_id] = (None, False)
                    else:
                        self._blobs.commit(reservation_id=record.reservation_id,
                                           digest=record.blob_hash)
                        observations[record.artifact_id] = (fact, True)
            elif record.state is ArtifactState.DELETING:
                self._blobs.delete(digest=record.blob_hash)
                observations[record.artifact_id] = (None, True)
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "artifact.recover")
                return replay
            events: list[StorageEvent] = []
            recovered = 0
            failed = 0
            for observed in candidates:
                current = tx.artifact(artifact_id=observed.artifact_id,
                                      deployment_id=context.identity.deployment_id,
                                      owner_scope=context.identity.owner_scope)
                if current != observed:
                    raise StorageConflict("Recovery candidate changed concurrently")
                fact, usable = observations.get(observed.artifact_id, (None, False))
                if observed.state is ArtifactState.STAGING:
                    target = ArtifactState.COMMITTED if usable else ArtifactState.FAILED
                    changed = observed.transition(
                        target, expected_version=observed.version,
                        expected_activation_epoch=observed.activation_epoch,
                        fencing_token=observed.fencing_token, now=now,
                        actual_size=fact.size if fact else None,
                        actual_digest=fact.digest if fact else None,
                    )
                    failed += int(target is ArtifactState.FAILED)
                elif observed.state is ArtifactState.DELETING:
                    changed = observed.transition(
                        ArtifactState.DELETED, expected_version=observed.version,
                        expected_activation_epoch=observed.activation_epoch,
                        fencing_token=observed.fencing_token, now=now,
                    )
                else:
                    continue
                recovered += 1
                tx.save_artifact(changed)
                event = self._event(
                    tx, artifact=changed, context=context,
                    resource_id=changed.artifact_id,
                    event_type=f"artifact.{changed.state.value}", occurred_at=now,
                    version=changed.version,
                    activation_epoch=changed.activation_epoch,
                    fencing_token=changed.fencing_token,
                    attributes=(("artifact_id", changed.artifact_id),
                                ("recovery", True),
                                ("state", changed.state.value)),
                )
                events.append(event)
                tx.save_projection(self._projection(changed, event.event_id))
            base = StorageResult(
                StorageResultKind.RECOVERY, context.identity.resource_id,
                context.expected_version + 1, context.expected_activation_epoch,
                context.expected_fencing_token + 1, "recovered",
                (("recovered_count", recovered), ("failed_count", failed),
                 ("bounded_limit", command.limit)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=base, events=tuple(events))
        self._audit(result, "artifact.recover")
        return result

    def rebuild_projection(self, command: RebuildProjectionCommand) -> StorageResult:
        if type(command) is not RebuildProjectionCommand:
            raise StorageValidationError("command must be exact")
        context = command.context
        context.principal.require(context.identity, PROJECTION_REBUILD)
        request_hash = context.hash("projection.rebuild", (command.projection_id, command.limit))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "projection.rebuild")
                return replay
            records = tx.artifacts_for_rebuild(
                deployment_id=context.identity.deployment_id,
                owner_scope=context.identity.owner_scope, limit=command.limit,
            )
            last_event_id = 0
            last_stream_seq = 0
            row_hashes: list[str] = []
            for record in records:
                event_id, stream_seq = tx.artifact_event_fact(artifact_id=record.artifact_id)
                projection = self._projection(record, event_id)
                tx.save_projection(projection)
                last_event_id, last_stream_seq = event_id, stream_seq
                row_hashes.append(hashlib.sha256(repr(projection).encode("utf-8")).hexdigest())
            event = self._event(
                tx, artifact=None, context=context,
                resource_id=context.identity.resource_id,
                event_type="projection.rebuilt", occurred_at=now,
                version=context.expected_version + 1,
                activation_epoch=context.expected_activation_epoch,
                fencing_token=context.expected_fencing_token + 1,
                attributes=(("projection_id", command.projection_id),
                            ("source_count", len(records))),
            )
            last_event_id = max(last_event_id, event.event_id)
            last_stream_seq = max(last_stream_seq, event.stream_seq)
            cursor_hash = hashlib.sha256("|".join(row_hashes).encode("utf-8")).hexdigest()
            public_hash = hashlib.sha256(repr(tuple(row_hashes)).encode("utf-8")).hexdigest()
            cursor = ProjectionCursor(
                command.projection_id, f"owner:{context.identity.owner_scope.value}",
                len(records), cursor_hash, last_event_id, last_stream_seq,
                public_hash, now,
            )
            tx.save_cursor(cursor)
            base = StorageResult(
                StorageResultKind.PROJECTION, command.projection_id,
                context.expected_version + 1, context.expected_activation_epoch,
                context.expected_fencing_token + 1, "rebuilt",
                (("source_count", len(records)), ("cursor_hash", cursor.cursor_hash),
                 ("public_row_hash", cursor.public_row_hash)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=base, events=(event,))
        self._audit(result, "projection.rebuild")
        return result

    def replay_projection(self, command: ReplayProjectionCommand) -> StorageResult:
        if type(command) is not ReplayProjectionCommand:
            raise StorageValidationError("command must be exact")
        context = command.context
        context.principal.require(context.identity, PROJECTION_REBUILD)
        request_hash = context.hash("projection.replay", (
            command.projection_id, command.after_event_id, command.limit,
        ))
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash)
            if replay is not None:
                self._audit(replay, "projection.replay")
                return replay
            source_events = tx.events_for_replay(
                owner_scope=context.identity.owner_scope,
                after_event_id=command.after_event_id, limit=command.limit,
            )
            projected: set[str] = set()
            row_hashes: list[str] = []
            watermark = command.after_event_id
            watermark_seq = 1
            for source in source_events:
                watermark = max(watermark, source.event_id)
                watermark_seq = source.stream_seq
                attributes = dict(source.attributes)
                artifact_id = attributes.get("artifact_id")
                if type(artifact_id) is not str or artifact_id in projected:
                    continue
                record = tx.artifact(
                    artifact_id=artifact_id,
                    deployment_id=context.identity.deployment_id,
                    owner_scope=context.identity.owner_scope,
                )
                if record is None:
                    continue
                projection = self._projection(record, source.event_id)
                tx.save_projection(projection)
                projected.add(artifact_id)
                row_hashes.append(hashlib.sha256(repr(projection).encode("utf-8")).hexdigest())
            event = self._event(
                tx, artifact=None, context=context,
                resource_id=context.identity.resource_id,
                event_type="projection.replayed", occurred_at=now,
                version=context.expected_version + 1,
                activation_epoch=context.expected_activation_epoch,
                fencing_token=context.expected_fencing_token + 1,
                attributes=(("projection_id", command.projection_id),
                            ("source_count", len(source_events)),
                            ("projected_count", len(projected))),
            )
            watermark = max(watermark, event.event_id)
            watermark_seq = max(watermark_seq, event.stream_seq)
            cursor = ProjectionCursor(
                command.projection_id, f"owner:{context.identity.owner_scope.value}",
                len(source_events),
                hashlib.sha256("|".join(row_hashes).encode("utf-8")).hexdigest(),
                watermark, watermark_seq,
                hashlib.sha256(repr(tuple(row_hashes)).encode("utf-8")).hexdigest(),
                now,
            )
            tx.save_cursor(cursor)
            base = StorageResult(
                StorageResultKind.PROJECTION, command.projection_id,
                context.expected_version + 1, context.expected_activation_epoch,
                context.expected_fencing_token + 1, "replayed",
                (("source_count", len(source_events)),
                 ("projected_count", len(projected)),
                 ("cursor_hash", cursor.cursor_hash)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  result=base, events=(event,))
        self._audit(result, "projection.replay")
        return result

    def read_public_file(self, query: PublicFileQuery,
                         port: PublicFilePort) -> PublicFileResult:
        if type(query) is not PublicFileQuery or port is None:
            raise StorageValidationError("public file query and port are required")
        if (query.principal.owner_scope != query.owner_scope
                or PUBLIC_READ not in query.principal.capabilities):
            raise StoragePermissionDenied()
        record = port.record(owner_scope=query.owner_scope, file_id=query.file_id)
        content = port.read(file_id=query.file_id)
        record.blob.verify(content)
        result = PublicFileResult(query.file_id, record.media_type, content,
                                  record.blob.digest, record.blob.size)
        self._audit_port.emit({
            "component_id": "CMP-11", "operation": "public_file.read",
            "resource_id": query.file_id.value, "version": record.version,
            "size": record.blob.size, "state": "served",
        })
        return result
