"""Durable wake-to-claim scheduler boundary."""

from __future__ import annotations

from dataclasses import dataclass

from src.application.agent_runtime import ContinuationCoordinator
from src.domain.agent_runtime import AgentTask, Budget, ContinuationResumeClaim
from src.domain.agent_runtime.errors import ContractMismatch


@dataclass(frozen=True, slots=True)
class SchedulerClaim:
    task_id: str
    wake_id: str
    fact_ref: str
    prior_activation_epoch: int
    checkpoint_id: str
    checkpoint_hash: str
    goal_revision: int
    graph_version: int
    plan_ref: str | None
    task_revision: int
    lease_epoch: int
    fencing_token: int
    remaining_budget: Budget
    authority_snapshot_ref: str
    retry_state_hash: str
    pending_unknown_refs: tuple[str, ...] = ()

    def to_resume_claim(self) -> ContinuationResumeClaim:
        return ContinuationResumeClaim(
            task_id=self.task_id,
            wake_id=self.wake_id,
            fact_ref=self.fact_ref,
            checkpoint_id=self.checkpoint_id,
            checkpoint_hash=self.checkpoint_hash,
            goal_revision=self.goal_revision,
            graph_version=self.graph_version,
            plan_ref=self.plan_ref,
            task_revision=self.task_revision,
            prior_activation_epoch=self.prior_activation_epoch,
            lease_epoch=self.lease_epoch,
            fencing_token=self.fencing_token,
            remaining_budget=self.remaining_budget,
            authority_snapshot_ref=self.authority_snapshot_ref,
            retry_state_hash=self.retry_state_hash,
            pending_unknown_refs=self.pending_unknown_refs,
        )


class ProductionContinuationScheduler:
    def __init__(self, coordinator: ContinuationCoordinator) -> None:
        self.coordinator = coordinator

    def satisfy_and_claim(self, claim: SchedulerClaim) -> AgentTask:
        if not claim.task_id or not claim.wake_id or not claim.fact_ref:
            raise ContractMismatch("scheduler claim identity is incomplete")
        task = self.coordinator.resume_after_wake(claim.to_resume_claim())
        if task.activation_epoch <= claim.prior_activation_epoch:
            raise ContractMismatch("scheduler owner did not issue a fresh activation")
        if task.lease_epoch <= claim.lease_epoch:
            raise ContractMismatch("scheduler owner did not issue a fresh lease")
        if task.fencing_token <= claim.fencing_token:
            raise ContractMismatch("scheduler owner did not issue a fresh fence")
        return task
