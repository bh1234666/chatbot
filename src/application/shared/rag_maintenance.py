"""HTTP-neutral retrieval maintenance commands over the accepted CMP-07 service."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping, Protocol

from src.application.retrieval.commands import (
    IndexMutationCommand, JobMutationCommand, MutationContext,
    CommittedSourceReplacement, RefreshSourceCommand, SourceMutationCommand,
)
from src.application.retrieval.service import RetrievalIndexMaintenanceService
from src.application.shared.rag_runtime_ports import AuthorizedRAGMaintenance
from src.domain.retrieval import Guard, Principal, ValidationError


MUTATION_FIELDS = frozenset({
    "request_id", "expected_version", "expected_activation_epoch",
    "expected_lease_epoch", "fencing_token", "reason",
})


class MaintenanceClockPort(Protocol):
    def now(self) -> datetime: ...


def _closed_body(value: Mapping[str, Any], *, refresh: bool = False) -> dict[str, Any]:
    if refresh and isinstance(value, Mapping) and "committed_source" in value:
        base = _closed_body({k: v for k, v in value.items() if k != "committed_source"})
        identity = value["committed_source"]
        if not isinstance(identity, Mapping) or set(identity) != {"source_ref", "source_version",
                "content_hash", "byte_count", "mime", "visible_watermark"}:
            raise ValidationError("committed source identity is not exact and closed")
        for name in ("source_ref", "content_hash", "mime"):
            if type(identity[name]) is not str or not 1 <= len(identity[name]) <= 500:
                raise ValidationError("committed source text is outside bounds")
        for name in ("source_version", "byte_count", "visible_watermark"):
            if type(identity[name]) is not int or identity[name] < (1 if name == "source_version" else 0):
                raise ValidationError("committed source number is outside bounds")
        return {**base, "committed_source": dict(identity)}
    if not isinstance(value, Mapping) or frozenset(value) != MUTATION_FIELDS:
        raise ValidationError("retrieval maintenance body is not exact and closed")
    body = dict(value)
    for name in ("request_id", "reason"):
        if type(body[name]) is not str or not 1 <= len(body[name]) <= (128 if name == "request_id" else 1000):
            raise ValidationError(f"{name} is outside bounds")
    for name in ("expected_version", "expected_activation_epoch",
                 "expected_lease_epoch", "fencing_token"):
        if type(body[name]) is not int or body[name] < 0:
            raise ValidationError(f"{name} must be a nonnegative integer")
    return body


class RAGMaintenanceApplication:
    """Build exact CMP-07 command values; persistence/provider work stays in its ports."""
    def __init__(self, service: RetrievalIndexMaintenanceService,
                 clock: MaintenanceClockPort) -> None:
        if type(service) is not RetrievalIndexMaintenanceService or clock is None:
            raise ValidationError("maintenance service and clock are required")
        self._service = service
        self._clock = clock

    def _context(self, authorization: AuthorizedRAGMaintenance, operation: str,
                 resource_kind: str, resource_id: str,
                 idempotency_key: str, body: Mapping[str, Any]) -> tuple[MutationContext, dict[str, Any]]:
        if type(authorization) is not AuthorizedRAGMaintenance:
            raise ValidationError("maintenance authority must come from current security")
        principal = authorization.principal
        if type(principal) is not Principal:
            raise ValidationError("maintenance principal must be authoritative and typed")
        if type(resource_id) is not str or not 1 <= len(resource_id) <= 200:
            raise ValidationError("maintenance resource identity is outside bounds")
        if type(idempotency_key) is not str or not 8 <= len(idempotency_key) <= 200:
            raise ValidationError("maintenance idempotency key is outside bounds")
        closed = _closed_body(body, refresh=operation == "retrieval.source.refresh")
        guard = authorization.guard
        if (authorization.operation != operation
                or authorization.resource_kind != resource_kind
                or authorization.resource_id != resource_id
                or type(authorization.permission_snapshot_id) is not str
                or len(authorization.permission_snapshot_id) != 64
                or type(guard) is not Guard
                or guard.resource_version != closed["expected_version"]
                or guard.activation_epoch != closed["expected_activation_epoch"]
                or guard.lease_epoch != closed["expected_lease_epoch"]
                or guard.fencing_token != closed["fencing_token"]):
            raise ValidationError("maintenance request guard does not match current authority")
        return MutationContext(principal, idempotency_key, closed["request_id"],
                               resource_id, guard), closed

    def refresh_source(self, authorization: AuthorizedRAGMaintenance, source_id: str,
                       idempotency_key: str, body: Mapping[str, Any]):
        context, closed = self._context(authorization, "retrieval.source.refresh", "source",
                                        source_id, idempotency_key, body)
        identity = closed.get("committed_source")
        return self._service.refresh_source(RefreshSourceCommand(
            context, source_id, closed["reason"],
            CommittedSourceReplacement(**identity) if identity is not None else None))

    def delete_source(self, authorization: AuthorizedRAGMaintenance, source_id: str,
                      idempotency_key: str, body: Mapping[str, Any]):
        context, closed = self._context(authorization, "retrieval.source.delete", "source",
                                        source_id, idempotency_key, body)
        return self._service.tombstone_source(SourceMutationCommand(
            context, source_id, closed["reason"],
        ))

    def rebuild_index(self, authorization: AuthorizedRAGMaintenance, index_id: str,
                      idempotency_key: str, body: Mapping[str, Any]):
        context, closed = self._context(authorization, "retrieval.index.rebuild", "index",
                                        index_id, idempotency_key, body)
        observed = self._service.embedding_configuration()
        target = ()
        if observed.get("state") in {"ready", "configured"} and observed.get("semantic") is True:
            fields = ("provider_id", "model_id", "model_version", "normalization", "dimensions")
            if not all(key in observed for key in fields):
                raise ValidationError("configured embedding model identity is incomplete")
            target = tuple((key, observed[key]) for key in fields)
        elif observed.get("reason") != "deterministic_fixture":
            raise ValidationError("configured embedding model identity is unavailable")
        return self._service.rebuild_index(IndexMutationCommand(
            context, index_id, closed["reason"], self._deadline(), target,
        ))

    def compact_index(self, authorization: AuthorizedRAGMaintenance, index_id: str,
                      idempotency_key: str, body: Mapping[str, Any]):
        context, closed = self._context(authorization, "retrieval.index.compact", "index",
                                        index_id, idempotency_key, body)
        return self._service.compact_index(IndexMutationCommand(
            context, index_id, closed["reason"], self._deadline(),
        ))

    def cancel_job(self, authorization: AuthorizedRAGMaintenance, job_id: str,
                   idempotency_key: str, body: Mapping[str, Any]):
        context, closed = self._context(authorization, "retrieval.job.cancel", "job",
                                        job_id, idempotency_key, body)
        return self._service.cancel_job(JobMutationCommand(
            context, job_id, closed["reason"],
        ))

    def retry_job(self, authorization: AuthorizedRAGMaintenance, job_id: str,
                  idempotency_key: str, body: Mapping[str, Any]):
        context, closed = self._context(authorization, "retrieval.job.retry", "job",
                                        job_id, idempotency_key, body)
        return self._service.retry_job(JobMutationCommand(
            context, job_id, closed["reason"],
        ))

    def _deadline(self) -> datetime:
        now = self._clock.now()
        if type(now) is not datetime or now.tzinfo is None:
            raise ValidationError("maintenance clock returned an invalid timestamp")
        return now + timedelta(hours=1)


__all__ = ["MUTATION_FIELDS", "MaintenanceClockPort", "RAGMaintenanceApplication"]
