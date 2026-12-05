"""Production artifact-worker state over the exact MIG-0004 execution ledger.

Worker claims and checkpoints are internal execution progress facts.  They use
negative progress sequences, leaving the public positive execution sequence
space unchanged and avoiding any private schema.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Mapping

from src.adapters.artifact_worker import (
    ArtifactExecutionScheduler, ArtifactExecutionWorker, ArtifactWorkerLimits,
    ArtifactWorkerReadiness,
)
from src.application.artifacts import ArtifactExecutionService
from src.domain.artifacts import (
    ArtifactExecution, ArtifactExecutionClaim, ArtifactRef, ArtifactWorkerCheckpoint,
    ExecutionReceipt, UnknownEffectReconciliation, WorkerCheckpointState,
)

from ._base import SQLiteScope, dumps, loads, parse_time
from .artifact_workflow import SQLiteArtifactWorkflowUnitOfWork, _artifact, _execution, _intent


_CLAIM_EVENTS = ("artifact_worker_claimed", "artifact_worker_renewed",
                 "artifact_worker_released")


def _claim(value: Mapping[str, Any]) -> ArtifactExecutionClaim:
    return ArtifactExecutionClaim(
        claim_id=str(value["claim_id"]), execution_id=str(value["execution_id"]),
        owner_scope=str(value["owner_scope"]), worker_id=str(value["worker_id"]),
        activation_epoch=int(value["activation_epoch"]),
        lease_epoch=int(value["lease_epoch"]), fencing_token=int(value["fencing_token"]),
        attempt=int(value["attempt"]), claimed_at=parse_time(str(value["claimed_at"])),
        expires_at=parse_time(str(value["expires_at"])))


def _checkpoint(value: Mapping[str, Any]) -> ArtifactWorkerCheckpoint:
    return ArtifactWorkerCheckpoint(
        checkpoint_id=str(value["checkpoint_id"]), execution_id=str(value["execution_id"]),
        owner_scope=str(value["owner_scope"]), claim_id=str(value["claim_id"]),
        activation_epoch=int(value["activation_epoch"]), lease_epoch=int(value["lease_epoch"]),
        fencing_token=int(value["fencing_token"]),
        execution_progress_sequence=int(value["execution_progress_sequence"]),
        state=WorkerCheckpointState(str(value["state"])),
        completed_step_ids=tuple(value["completed_step_ids"]),
        receipt_refs=tuple(value["receipt_refs"]),
        provenance_refs=tuple(value["provenance_refs"]),
        quality_report_refs=tuple(value["quality_report_refs"]),
        unknown_receipt_refs=tuple(value["unknown_receipt_refs"]),
        retry_count=int(value["retry_count"]), alternative_count=int(value["alternative_count"]),
        no_improvement_count=int(value["no_improvement_count"]),
        wait_reason=value.get("wait_reason"), checkpoint_hash=str(value["checkpoint_hash"]),
        updated_at=parse_time(str(value["updated_at"])))


class SQLiteArtifactWorkerState(SQLiteScope):
    """Atomic owner-scoped worker claims, checkpoints and recovery facts."""

    @staticmethod
    def _next_internal_sequence(connection: sqlite3.Connection,
                                execution_id: str) -> int:
        value = connection.execute(
            "SELECT MIN(sequence) FROM execution_progress_events WHERE execution_id=?",
            (execution_id,)).fetchone()[0]
        return -1 if value is None or int(value) >= 0 else int(value) - 1

    @classmethod
    def _event(cls, connection: sqlite3.Connection, *, execution_id: str,
               event_type: str, state: str, payload: Mapping[str, Any],
               now: datetime, step_id: str | None = None) -> None:
        connection.execute(
            "INSERT INTO execution_progress_events(execution_id,sequence,event_type,step_id,state,payload_json,occurred_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (execution_id, cls._next_internal_sequence(connection, execution_id),
             event_type, step_id, state, dumps(payload), now.isoformat()))

    @staticmethod
    def _latest_claim_row(connection: sqlite3.Connection,
                          execution_id: str) -> sqlite3.Row | None:
        placeholders = ",".join("?" for _ in _CLAIM_EVENTS)
        return connection.execute(
            f"SELECT event_type,payload_json FROM execution_progress_events "
            f"WHERE execution_id=? AND event_type IN ({placeholders}) "
            "ORDER BY sequence ASC LIMIT 1", (execution_id, *_CLAIM_EVENTS)).fetchone()

    @classmethod
    def _current_claim(cls, connection: sqlite3.Connection,
                       execution_id: str) -> ArtifactExecutionClaim | None:
        row = cls._latest_claim_row(connection, execution_id)
        if row is None or row["event_type"] == "artifact_worker_released":
            return None
        return _claim(loads(row["payload_json"])["claim"])

    def claim_authorized(self, *, owner_scope: str, worker_id: str, now: datetime,
                         lease_seconds: int) -> tuple[ArtifactExecutionClaim, ArtifactExecution] | None:
        if owner_scope != self.owner_scope or not worker_id or lease_seconds <= 0:
            raise ValueError("worker claim scope or lease is invalid")
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM artifact_executions WHERE state IN ('AUTHORIZED','EXECUTING','VERIFYING') "
                "ORDER BY created_at,execution_id").fetchall()
            for row in rows:
                aggregate = _execution(loads(row["step_summary_json"]))
                if aggregate.owner_scope != owner_scope:
                    continue
                checkpoint_row = connection.execute(
                    "SELECT payload_json FROM execution_progress_events WHERE execution_id=? "
                    "AND event_type='artifact_worker_checkpoint' ORDER BY sequence ASC LIMIT 1",
                    (aggregate.execution_id,)).fetchone()
                if checkpoint_row is not None:
                    checkpoint = _checkpoint(loads(checkpoint_row[0])["checkpoint"])
                    if (checkpoint.state is WorkerCheckpointState.TERMINAL
                            or checkpoint.updated_at >= now):
                        continue
                prior = self._current_claim(connection, aggregate.execution_id)
                if prior is not None and prior.active(now):
                    continue
                history = connection.execute(
                    "SELECT payload_json FROM execution_progress_events WHERE execution_id=? "
                    "AND event_type IN ('artifact_worker_claimed','artifact_worker_renewed')",
                    (aggregate.execution_id,)).fetchall()
                claims = tuple(_claim(loads(item[0])["claim"]) for item in history)
                activation = max((item.activation_epoch for item in claims), default=0) + 1
                lease_epoch = max((item.lease_epoch for item in claims), default=0) + 1
                fence = max((item.fencing_token for item in claims), default=0) + 1
                attempt = max((item.attempt for item in claims), default=0) + 1
                claim_id = f"claim:{aggregate.execution_id}:{activation}:{worker_id}"
                if len(claim_id) > 200:
                    material = dumps((owner_scope, aggregate.execution_id, activation, worker_id))
                    claim_id = "claim:sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()
                claim = ArtifactExecutionClaim(
                    claim_id=claim_id,
                    execution_id=aggregate.execution_id, owner_scope=owner_scope,
                    worker_id=worker_id, activation_epoch=activation,
                    lease_epoch=lease_epoch, fencing_token=fence, attempt=attempt,
                    claimed_at=now, expires_at=now + timedelta(seconds=lease_seconds))
                self._event(connection, execution_id=aggregate.execution_id,
                            event_type="artifact_worker_claimed", state="CLAIMED",
                            payload={"claim": claim}, now=now)
                return claim, aggregate
        return None

    def renew_claim(self, claim: ArtifactExecutionClaim, *, expected_fencing_token: int,
                    now: datetime, lease_seconds: int) -> ArtifactExecutionClaim:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        with self.transaction() as connection:
            current = self._current_claim(connection, claim.execution_id)
            if (current is None or current.claim_id != claim.claim_id
                    or current.fencing_token != expected_fencing_token
                    or current.owner_scope != self.owner_scope or not current.active(now)):
                raise ValueError("artifact worker claim is stale")
            renewed = ArtifactExecutionClaim(
                claim_id=current.claim_id, execution_id=current.execution_id,
                owner_scope=current.owner_scope, worker_id=current.worker_id,
                activation_epoch=current.activation_epoch, lease_epoch=current.lease_epoch,
                fencing_token=current.fencing_token, attempt=current.attempt,
                claimed_at=now, expires_at=now + timedelta(seconds=lease_seconds))
            self._event(connection, execution_id=claim.execution_id,
                        event_type="artifact_worker_renewed", state="CLAIMED",
                        payload={"claim": renewed}, now=now)
            return renewed

    def checkpoint(self, *, execution_id: str,
                   owner_scope: str) -> ArtifactWorkerCheckpoint | None:
        if owner_scope != self.owner_scope:
            return None
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT payload_json FROM execution_progress_events WHERE execution_id=? "
                "AND event_type='artifact_worker_checkpoint' ORDER BY sequence ASC LIMIT 1",
                (execution_id,)).fetchone()
            return None if row is None else _checkpoint(loads(row[0])["checkpoint"])
        finally:
            connection.close()

    def commit_checkpoint(self, checkpoint: ArtifactWorkerCheckpoint,
                          *, expected_fencing_token: int) -> None:
        if checkpoint.owner_scope != self.owner_scope:
            raise ValueError("checkpoint owner mismatch")
        with self.transaction() as connection:
            current = self._current_claim(connection, checkpoint.execution_id)
            if (current is None or current.claim_id != checkpoint.claim_id
                    or current.fencing_token != expected_fencing_token
                    or checkpoint.fencing_token != expected_fencing_token):
                raise ValueError("checkpoint fencing token is stale")
            row = connection.execute(
                "SELECT progress_sequence FROM artifact_executions WHERE execution_id=?",
                (checkpoint.execution_id,)).fetchone()
            if row is None or checkpoint.execution_progress_sequence > int(row[0]):
                raise ValueError("checkpoint is ahead of the execution aggregate")
            self._event(connection, execution_id=checkpoint.execution_id,
                        event_type="artifact_worker_checkpoint",
                        state=checkpoint.state.value, payload={"checkpoint": checkpoint},
                        now=checkpoint.updated_at)

    def release_claim(self, claim: ArtifactExecutionClaim,
                      *, expected_fencing_token: int) -> None:
        with self.transaction() as connection:
            current = self._current_claim(connection, claim.execution_id)
            if (current is None or current.claim_id != claim.claim_id
                    or current.fencing_token != expected_fencing_token
                    or current.owner_scope != self.owner_scope):
                raise ValueError("artifact worker claim is stale")
            self._event(connection, execution_id=claim.execution_id,
                        event_type="artifact_worker_released", state="RELEASED",
                        payload={"claim": current}, now=datetime.now(timezone.utc))

    def recoverable(self, *, owner_scope: str, now: datetime,
                    limit: int) -> tuple[ArtifactExecution, ...]:
        if owner_scope != self.owner_scope or not 1 <= limit <= 256:
            raise ValueError("recovery scope or limit is invalid")
        connection = self.connect()
        try:
            rows = connection.execute(
                "SELECT * FROM artifact_executions WHERE state IN ('AUTHORIZED','EXECUTING','VERIFYING') "
                "ORDER BY updated_at,execution_id").fetchall()
            result: list[ArtifactExecution] = []
            for row in rows:
                aggregate = _execution(loads(row["step_summary_json"]))
                if aggregate.owner_scope != owner_scope:
                    continue
                checkpoint = self.checkpoint(
                    execution_id=aggregate.execution_id, owner_scope=owner_scope)
                if checkpoint is not None and checkpoint.state is WorkerCheckpointState.TERMINAL:
                    continue
                claim = self._current_claim(connection, aggregate.execution_id)
                if claim is None or not claim.active(now):
                    result.append(aggregate)
                if len(result) == limit:
                    break
            return tuple(result)
        finally:
            connection.close()

    def unknown_receipts(self, *, execution_id: str,
                         owner_scope: str) -> tuple[ExecutionReceipt, ...]:
        if owner_scope != self.owner_scope:
            return ()
        connection = self.connect()
        try:
            execution_row = connection.execute(
                "SELECT step_summary_json FROM artifact_executions WHERE execution_id=?",
                (execution_id,)).fetchone()
            if execution_row is None or _execution(loads(execution_row[0])).owner_scope != owner_scope:
                return ()
            resolved = {loads(row[0])["reconciliation"]["receipt_ref"] for row in connection.execute(
                "SELECT payload_json FROM execution_progress_events WHERE execution_id=? "
                "AND event_type='artifact_worker_reconciliation'", (execution_id,)).fetchall()
                if loads(row[0])["reconciliation"]["outcome"] != "UNKNOWN"}
            rows = connection.execute(
                "SELECT * FROM execution_receipts WHERE execution_id=? AND outcome='UNKNOWN' "
                "ORDER BY finished_at,receipt_id", (execution_id,)).fetchall()
            values = []
            for row in rows:
                if row["receipt_id"] in resolved:
                    continue
                values.append(ExecutionReceipt(
                    receipt_id=row["receipt_id"], execution_id=row["execution_id"],
                    step_id=row["step_id"], capability_id=row["capability_id"],
                    capability_version=row["capability_version"],
                    parameters_hash=row["parameters_hash"],
                    input_hashes=tuple(loads(row["input_hashes_json"])),
                    output_refs=tuple(_artifact(item) for item in loads(row["output_refs_json"])),
                    outcome=row["outcome"], started_at=parse_time(row["started_at"]),
                    finished_at=parse_time(row["finished_at"])))
            return tuple(values)
        finally:
            connection.close()

    def commit_reconciliation(self, reconciliation: UnknownEffectReconciliation,
                              *, expected_fencing_token: int) -> None:
        with self.transaction() as connection:
            current = self._current_claim(connection, reconciliation.execution_id)
            if (current is None or current.fencing_token != expected_fencing_token
                    or current.owner_scope != self.owner_scope):
                raise ValueError("reconciliation fencing token is stale")
            row = connection.execute(
                "SELECT step_id,outcome FROM execution_receipts WHERE receipt_id=? AND execution_id=?",
                (reconciliation.receipt_ref, reconciliation.execution_id)).fetchone()
            if row is None or row["step_id"] != reconciliation.step_id:
                raise ValueError("reconciliation receipt binding differs")
            self._event(connection, execution_id=reconciliation.execution_id,
                        event_type="artifact_worker_reconciliation",
                        step_id=reconciliation.step_id, state=reconciliation.outcome,
                        payload={"reconciliation": reconciliation},
                        now=reconciliation.reconciled_at)
            # This is an observation, not an execution commit. The workflow owner
            # adopts the output and updates intent/receipt/provenance atomically.
            # Reconciled receipts are excluded by the event above until adoption.


class SQLiteArtifactUnknownReconciliation(SQLiteScope):
    """Read-only observation of the current receipt ledger; never retries an effect."""

    def __init__(self, database_path: Path, *, deployment_id: str,
                 owner_scope: str, content: object | None = None) -> None:
        super().__init__(database_path, deployment_id=deployment_id, owner_scope=owner_scope)
        self.content = content

    def reconcile(self, receipt: ExecutionReceipt, *, owner_scope: str,
                  deadline: datetime) -> UnknownEffectReconciliation:
        now = datetime.now(timezone.utc)
        if owner_scope != self.owner_scope or now >= deadline:
            raise ValueError("reconciliation scope or deadline is invalid")
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT r.*,e.step_summary_json FROM execution_receipts r "
                "JOIN artifact_executions e ON e.execution_id=r.execution_id "
                "WHERE r.receipt_id=? AND r.execution_id=? AND r.step_id=?",
                (receipt.receipt_id, receipt.execution_id, receipt.step_id)).fetchone()
            intents = (connection.execute(
                "SELECT intent_json FROM artifact_transform_intents "
                "WHERE deployment_id=? AND owner_scope=? AND execution_id=? AND step_id=?",
                (self.deployment_id, owner_scope, receipt.execution_id, receipt.step_id)).fetchall()
                if self.content is not None else ())
        finally:
            connection.close()
        if row is not None:
            if _execution(loads(row["step_summary_json"])).owner_scope != owner_scope:
                raise ValueError("reconciliation execution owner differs")
            identity = ("execution_id", "step_id", "capability_id", "capability_version", "parameters_hash")
            if (any(row[key] != getattr(receipt, key) for key in identity)
                    or loads(row["input_hashes_json"]) != list(receipt.input_hashes)):
                raise ValueError("reconciliation receipt identity differs")
        evidence = ({"receipt_id": receipt.receipt_id, "execution_id": receipt.execution_id,
                     "step_id": receipt.step_id, "outcome": "UNKNOWN", "observed": False}
                    if row is None else
                    {"receipt_id": row["receipt_id"], "execution_id": row["execution_id"],
                     "step_id": row["step_id"], "outcome": row["outcome"],
                     "parameters_hash": row["parameters_hash"],
                     "finished_at": row["finished_at"], "observed": True})
        if row is not None and row["outcome"] == "UNKNOWN" and self.content is not None:
            matches = []
            for item in intents:
                intent = _intent(loads(item["intent_json"]))
                if (receipt.receipt_id == f"receipt-{intent.execution_id}-{intent.step_id}-{intent.attempt}"
                        and receipt.capability_id == intent.capability_id
                        and receipt.capability_version == intent.capability_version
                        and receipt.parameters_hash == intent.parameters_hash
                        and receipt.input_hashes == tuple(ref.content_hash for ref in intent.input_refs)
                        and row["parameters_hash"] == receipt.parameters_hash
                        and loads(row["input_hashes_json"]) == list(receipt.input_hashes)):
                    matches.append(intent)
            if len(matches) == 1:
                try:
                    derived = self.content.find_derived_by_intent(
                        owner_scope=owner_scope, intent_id=matches[0].intent_id)
                except (LookupError, OSError, RuntimeError, ValueError):
                    derived = None
                if derived is not None and derived.parent_refs == matches[0].input_refs:
                    evidence = {**evidence, "outcome": "APPLIED",
                                "intent_id": matches[0].intent_id,
                                "derived_artifact": derived.canonical_value()}
        outcome = str(evidence["outcome"])
        if outcome not in {"APPLIED", "CONFIRMED_NOT_APPLIED"}:
            outcome = "UNKNOWN"
        material = dumps(evidence).encode("utf-8")
        digest = hashlib.sha256(material).hexdigest()
        return UnknownEffectReconciliation(
            receipt_ref=receipt.receipt_id, execution_id=receipt.execution_id,
            step_id=receipt.step_id, outcome=outcome,
            authoritative_evidence_ref=f"sqlite-receipt:{receipt.receipt_id}:{digest}",
            evidence_hash=digest, reconciled_at=now)


class SQLiteArtifactOwnerDiscovery:
    """Bounded durable discovery of owner scopes with eligible artifact work."""

    def __init__(self, database_path: Path, *, deployment_id: str) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id

    def eligible_owner_scopes(self, *, now: datetime, limit: int = 64,
                              scan_limit: int = 256) -> tuple[str, ...]:
        if now.tzinfo is None or not 1 <= limit <= 256 or not 1 <= scan_limit <= 1024:
            raise ValueError("artifact owner discovery bounds are invalid")
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT execution_id,step_summary_json FROM artifact_executions "
                "WHERE state IN ('AUTHORIZED','EXECUTING','VERIFYING') "
                "ORDER BY updated_at,execution_id LIMIT ?", (scan_limit,)).fetchall()
            owners: set[str] = set()
            for row in rows:
                checkpoint_row = connection.execute(
                    "SELECT payload_json FROM execution_progress_events WHERE execution_id=? "
                    "AND event_type='artifact_worker_checkpoint' ORDER BY sequence ASC LIMIT 1",
                    (row["execution_id"],)).fetchone()
                if checkpoint_row is not None:
                    checkpoint = _checkpoint(loads(checkpoint_row[0])["checkpoint"])
                    if checkpoint.state is WorkerCheckpointState.TERMINAL:
                        continue
                aggregate = _execution(loads(row["step_summary_json"]))
                if aggregate.owner_scope:
                    owners.add(aggregate.owner_scope)
                if len(owners) == limit:
                    break
            return tuple(sorted(owners))
        finally:
            connection.close()


@dataclass(frozen=True, slots=True)
class SQLiteArtifactWorkerBundle:
    state: SQLiteArtifactWorkerState
    reconciliation: SQLiteArtifactUnknownReconciliation
    worker: ArtifactExecutionWorker
    scheduler: ArtifactExecutionScheduler
    readiness_port: ArtifactWorkerReadiness

    def readiness(self) -> Mapping[str, object]:
        return self.readiness_port.readiness()


def build_sqlite_artifact_worker_bundle(
        database_path: Path, *, deployment_id: str, owner_scope: str,
        worker_id: str, execution: ArtifactExecutionService,
        repository: SQLiteArtifactWorkflowUnitOfWork, policy: object,
        reconciliation: SQLiteArtifactUnknownReconciliation | None = None,
        limits: ArtifactWorkerLimits = ArtifactWorkerLimits()) -> SQLiteArtifactWorkerBundle:
    """Bind the B2 worker without constructing providers or starting a thread."""
    state = SQLiteArtifactWorkerState(database_path, deployment_id=deployment_id,
                                      owner_scope=owner_scope)
    reconcile = reconciliation or SQLiteArtifactUnknownReconciliation(
        database_path, deployment_id=deployment_id, owner_scope=owner_scope,
        content=getattr(execution, "_content", None))
    worker = ArtifactExecutionWorker(state=state, execution=execution,
                                     reconciliation=reconcile, limits=limits)
    scheduler = ArtifactExecutionScheduler(state=state, worker=worker,
                                           owner_scope=owner_scope, worker_id=worker_id)
    bindings = {
        "content": getattr(execution, "_content", None),
        "catalog": getattr(execution, "_catalog", None),
        "plugins": getattr(execution, "_plugins", None),
        "policy": policy, "resources": getattr(execution, "_resources", None),
        "repository": repository, "worker_state": state,
        "reconciliation": reconcile, "worker": worker, "scheduler": scheduler,
    }
    readiness = ArtifactWorkerReadiness(bindings=bindings)
    return SQLiteArtifactWorkerBundle(state, reconcile, worker, scheduler, readiness)


__all__ = ["SQLiteArtifactOwnerDiscovery", "SQLiteArtifactUnknownReconciliation",
           "SQLiteArtifactWorkerBundle",
           "SQLiteArtifactWorkerState", "build_sqlite_artifact_worker_bundle"]
