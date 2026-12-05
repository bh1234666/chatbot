"""Production artifact worker over durable owner ports; no provider implementation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Mapping
import hashlib
import json

from src.application.artifacts import ArtifactExecutionService
from src.application.artifacts.ports import (
    ArtifactUnknownReconciliationPort, ArtifactWorkerReadinessPort,
    ArtifactWorkerStatePort,
)
from src.domain.artifacts import (
    ArtifactExecution, ArtifactExecutionClaim, ArtifactWorkerCheckpoint,
    ExecutionState, StepState, WorkerCheckpointState,
)


class ArtifactWorkerError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ArtifactWorkerLimits:
    lease_seconds: int = 30
    max_claims_per_tick: int = 8
    max_steps_per_claim: int = 12
    max_retries_per_claim: int = 3
    max_reconciliations_per_claim: int = 4

    def __post_init__(self) -> None:
        for name in self.__slots__:
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be positive")


@dataclass(frozen=True, slots=True)
class ArtifactWorkerTick:
    owner_scope: str
    worker_id: str
    claimed: int
    progressed: int
    terminal: int
    waiting: int
    reconciled: int
    failures: tuple[str, ...]


class ArtifactExecutionWorker:
    """Claims AUTHORIZED work and advances only exact fenced aggregates."""
    def __init__(self, *, state: ArtifactWorkerStatePort,
                 execution: ArtifactExecutionService,
                 reconciliation: ArtifactUnknownReconciliationPort,
                 limits: ArtifactWorkerLimits = ArtifactWorkerLimits(),
                 clock: Callable[[], datetime] | None = None) -> None:
        self.state = state
        self.execution = execution
        self.reconciliation = reconciliation
        self.limits = limits
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def run_claim(self, claim: ArtifactExecutionClaim, execution: ArtifactExecution,
                  *, now: datetime) -> tuple[ArtifactExecution, ArtifactWorkerCheckpoint, int,
                                             ArtifactExecutionClaim]:
        return self._run_claim(claim, execution, now=now, claim_updated=None)

    def _run_claim(self, claim: ArtifactExecutionClaim, execution: ArtifactExecution,
                   *, now: datetime,
                   claim_updated: Callable[[ArtifactExecutionClaim], None] | None
                   ) -> tuple[ArtifactExecution, ArtifactWorkerCheckpoint, int,
                              ArtifactExecutionClaim]:
        current_now = self.clock()
        self._validate_claim(claim, execution, current_now)
        checkpoint = self.state.checkpoint(execution_id=execution.execution_id,
                                           owner_scope=execution.owner_scope)
        if checkpoint is not None:
            self._validate_checkpoint(checkpoint, claim, execution)
        reconciled, unknown_refs = self._reconcile_unknown(claim, execution, current_now)
        current = execution
        retries = 0 if checkpoint is None else checkpoint.retry_count
        steps_run = 0
        if unknown_refs and reconciled != len(unknown_refs):
            checkpoint = self._checkpoint(
                claim, current, WorkerCheckpointState.RECONCILING, retries,
                "unknown_effect_unresolved", current_now,
                unknown_receipt_refs=unknown_refs)
            self.state.commit_checkpoint(checkpoint,
                                         expected_fencing_token=claim.fencing_token)
            return current, checkpoint, reconciled, claim
        terminal_states = {ExecutionState.SUCCEEDED, ExecutionState.PARTIAL,
                           ExecutionState.FAILED, ExecutionState.CANCELLED}
        while (current.state not in terminal_states
               and steps_run < self.limits.max_steps_per_claim):
            current_now = self.clock()
            if current.plan_bounds is not None:
                if current_now >= current.plan_bounds.deadline_at:
                    current = self.execution.terminate(
                        execution_id=current.execution_id, owner_scope=current.owner_scope,
                        state=ExecutionState.FAILED, reason="deadline_exhausted", now=current_now)
                    break
                if current.alternative_count > current.plan_bounds.max_alternative_transitions:
                    current = self.execution.terminate(
                        execution_id=current.execution_id, owner_scope=current.owner_scope,
                        state=ExecutionState.FAILED, reason="alternative_bound_exhausted", now=current_now)
                    break
                if current.no_improvement_count > current.plan_bounds.max_no_improvement_transitions:
                    current = self.execution.terminate(
                        execution_id=current.execution_id, owner_scope=current.owner_scope,
                        state=ExecutionState.FAILED, reason="no_improvement_bound_exhausted", now=current_now)
                    break
            if not claim.active(current_now):
                checkpoint = self._checkpoint(claim, current, WorkerCheckpointState.WAITING,
                                              retries, "claim_expired", current_now,
                                              unknown_receipt_refs=unknown_refs)
                self.state.commit_checkpoint(checkpoint,
                                             expected_fencing_token=claim.fencing_token)
                return current, checkpoint, reconciled, claim
            claim = self.state.renew_claim(
                claim, expected_fencing_token=claim.fencing_token,
                now=current_now, lease_seconds=self.limits.lease_seconds)
            if claim_updated is not None:
                claim_updated(claim)
            self._validate_claim(claim, current, current_now)
            try:
                advanced = self.execution.execute_next(
                    execution_id=current.execution_id, owner_scope=current.owner_scope,
                    now=current_now)
            except Exception as exc:
                retries += 1
                reason = f"step_error:{type(exc).__name__}"
                plan_retry_limit = (self.limits.max_retries_per_claim if current.plan_bounds is None
                                    else min(self.limits.max_retries_per_claim,
                                             current.plan_bounds.max_plan_attempts))
                exhausted = retries >= plan_retry_limit
                if exhausted:
                    current = self.execution.terminate(
                        execution_id=current.execution_id, owner_scope=current.owner_scope,
                        state=ExecutionState.FAILED, reason="retry_exhausted:" + reason,
                        now=current_now)
                state = (WorkerCheckpointState.TERMINAL
                         if exhausted
                         else WorkerCheckpointState.WAITING)
                checkpoint = self._checkpoint(
                    claim, current, state, retries, reason, current_now,
                    unknown_receipt_refs=unknown_refs)
                self.state.commit_checkpoint(checkpoint,
                                             expected_fencing_token=claim.fencing_token)
                return current, checkpoint, reconciled, claim
            if advanced.progress_sequence <= current.progress_sequence:
                current = self.execution.record_no_improvement(
                    execution_id=current.execution_id, owner_scope=current.owner_scope,
                    now=current_now)
                checkpoint = self._checkpoint(claim, current, WorkerCheckpointState.WAITING,
                                              retries, "no_progress", current_now,
                                              unknown_receipt_refs=unknown_refs)
                self.state.commit_checkpoint(checkpoint,
                                             expected_fencing_token=claim.fencing_token)
                return current, checkpoint, reconciled, claim
            current = advanced
            steps_run += 1
            checkpoint = self._checkpoint(
                claim, current,
                (WorkerCheckpointState.TERMINAL if current.state in terminal_states
                 else WorkerCheckpointState.RUNNING),
                retries, None, current_now, unknown_receipt_refs=unknown_refs)
            self.state.commit_checkpoint(checkpoint,
                                         expected_fencing_token=claim.fencing_token)
        if current.state not in terminal_states:
            current_now = self.clock()
            checkpoint = self._checkpoint(claim, current, WorkerCheckpointState.WAITING,
                                          retries, "step_bound_reached", current_now,
                                          unknown_receipt_refs=unknown_refs)
            self.state.commit_checkpoint(checkpoint,
                                         expected_fencing_token=claim.fencing_token)
        else:
            current_now = self.clock()
            checkpoint = self._checkpoint(claim, current, WorkerCheckpointState.TERMINAL,
                                          retries, current.terminal_reason, current_now,
                                          unknown_receipt_refs=unknown_refs)
            self.state.commit_checkpoint(checkpoint,
                                         expected_fencing_token=claim.fencing_token)
        return current, checkpoint, reconciled, claim

    def _reconcile_unknown(self, claim: ArtifactExecutionClaim,
                           execution: ArtifactExecution,
                           now: datetime) -> tuple[int, tuple[str, ...]]:
        receipts = self.state.unknown_receipts(execution_id=execution.execution_id,
                                               owner_scope=execution.owner_scope)
        if len(receipts) > self.limits.max_reconciliations_per_claim:
            raise ArtifactWorkerError("UNKNOWN reconciliation bound exceeded")
        resolved = 0
        for receipt in receipts:
            observation = self.reconciliation.reconcile(
                receipt, owner_scope=execution.owner_scope,
                deadline=min(claim.expires_at, now + timedelta(seconds=self.limits.lease_seconds)))
            self.state.commit_reconciliation(
                observation, expected_fencing_token=claim.fencing_token)
            if observation.outcome != "UNKNOWN":
                resolved += 1
        return resolved, tuple(sorted(receipt.receipt_id for receipt in receipts))

    @staticmethod
    def _validate_claim(claim: ArtifactExecutionClaim,
                        execution: ArtifactExecution, now: datetime) -> None:
        if (claim.execution_id != execution.execution_id
                or claim.owner_scope != execution.owner_scope
                or execution.state not in {ExecutionState.AUTHORIZED, ExecutionState.EXECUTING,
                                           ExecutionState.VERIFYING}
                or not claim.active(now)):
            raise ArtifactWorkerError("claim is stale or not bound to executable work")

    @staticmethod
    def _validate_checkpoint(checkpoint: ArtifactWorkerCheckpoint,
                             claim: ArtifactExecutionClaim,
                             execution: ArtifactExecution) -> None:
        if (checkpoint.execution_id != execution.execution_id
                or checkpoint.owner_scope != execution.owner_scope
                or checkpoint.execution_progress_sequence > execution.progress_sequence
                or checkpoint.activation_epoch > claim.activation_epoch
                or (checkpoint.activation_epoch == claim.activation_epoch
                    and checkpoint.fencing_token != claim.fencing_token)):
            raise ArtifactWorkerError("checkpoint fence or aggregate sequence is invalid")

    @staticmethod
    def _checkpoint(claim: ArtifactExecutionClaim, execution: ArtifactExecution,
                    state: WorkerCheckpointState, retry_count: int,
                    wait_reason: str | None, now: datetime, *,
                    unknown_receipt_refs: tuple[str, ...] = ()) -> ArtifactWorkerCheckpoint:
        completed = tuple(sorted(step.step_id for step in execution.steps
                                 if step.state in {StepState.SUCCEEDED, StepState.PARTIAL,
                                                   StepState.SKIPPED}))
        receipts = tuple(sorted(step.receipt_ref for step in execution.steps
                                if step.receipt_ref is not None))
        quality = tuple(sorted(step.quality_report_ref for step in execution.steps
                               if step.quality_report_ref is not None))
        provenance = tuple(sorted(step.provenance_ref for step in execution.steps
                                  if step.provenance_ref is not None))
        checkpoint_id = f"checkpoint:{execution.execution_id}:{execution.progress_sequence}"
        if len(checkpoint_id) > 200:
            material = json.dumps((execution.owner_scope, execution.execution_id,
                                   execution.progress_sequence), ensure_ascii=False, separators=(",", ":"))
            checkpoint_id = "checkpoint:sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()
        return ArtifactWorkerCheckpoint.create(
            checkpoint_id=checkpoint_id,
            execution_id=execution.execution_id, owner_scope=execution.owner_scope,
            claim_id=claim.claim_id, activation_epoch=claim.activation_epoch,
            lease_epoch=claim.lease_epoch, fencing_token=claim.fencing_token,
            execution_progress_sequence=execution.progress_sequence, state=state,
            completed_step_ids=completed, receipt_refs=receipts,
            provenance_refs=provenance, quality_report_refs=quality,
            unknown_receipt_refs=unknown_receipt_refs, retry_count=retry_count,
            alternative_count=execution.alternative_count,
            no_improvement_count=execution.no_improvement_count,
            wait_reason=wait_reason, updated_at=now)


class ArtifactExecutionScheduler:
    def __init__(self, *, state: ArtifactWorkerStatePort,
                 worker: ArtifactExecutionWorker, owner_scope: str,
                 worker_id: str) -> None:
        if not owner_scope or not worker_id:
            raise ValueError("owner_scope and worker_id are required")
        self.state, self.worker = state, worker
        self.owner_scope, self.worker_id = owner_scope, worker_id

    def tick(self, *, now: datetime) -> ArtifactWorkerTick:
        claimed = progressed = terminal = waiting = reconciled = 0
        failures: list[str] = []
        for _ in range(self.worker.limits.max_claims_per_tick):
            pair = self.state.claim_authorized(
                owner_scope=self.owner_scope, worker_id=self.worker_id, now=now,
                lease_seconds=self.worker.limits.lease_seconds)
            if pair is None:
                break
            claim, aggregate = pair; claimed += 1
            current_claim = [claim]
            try:
                final, checkpoint, count, claim = self.worker._run_claim(
                    claim, aggregate, now=now,
                    claim_updated=lambda renewed: current_claim.__setitem__(0, renewed))
                current_claim[0] = claim
                reconciled += count
                progressed += int(final.progress_sequence > aggregate.progress_sequence)
                terminal += int(checkpoint.state is WorkerCheckpointState.TERMINAL)
                waiting += int(checkpoint.state is WorkerCheckpointState.WAITING)
            except Exception as exc:
                failures.append(f"{aggregate.execution_id}:{type(exc).__name__}")
            finally:
                self.state.release_claim(current_claim[0],
                                         expected_fencing_token=current_claim[0].fencing_token)
        return ArtifactWorkerTick(self.owner_scope, self.worker_id, claimed, progressed,
                                  terminal, waiting, reconciled, tuple(failures))


class ArtifactWorkerReadiness(ArtifactWorkerReadinessPort):
    def __init__(self, *, bindings: Mapping[str, object]) -> None:
        self.bindings = dict(bindings)

    def readiness(self) -> Mapping[str, object]:
        required = ("content", "catalog", "plugins", "policy", "resources", "repository",
                    "worker_state", "reconciliation", "worker", "scheduler")
        missing = tuple(name for name in required
                        if self.bindings.get(name) is None
                        or self.bindings.get(name).__class__.__name__.startswith("_Unavailable"))
        return {"ready": not missing, "state": "READY" if not missing else "NOT_READY",
                "missing_bindings": missing, "worker_bound": "worker" not in missing,
                "recovery_bound": "worker_state" not in missing and "reconciliation" not in missing}
