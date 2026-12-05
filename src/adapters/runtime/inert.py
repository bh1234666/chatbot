"""Inert, deterministic V5-A owner-port adapters for isolated development checks.

These adapters have no filesystem, database, process, network, provider or QQ
capability. Production owner bindings are supplied later by V5-D composition.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import hashlib
from threading import RLock
from typing import Any, Mapping

from src.domain.agent_runtime import (
    AgentTask, CapabilityDescriptor, CapabilityView, EffectOutcome,
    HelperAssignment, HelperHandoff, ModelTurnResult, PersistentGoal,
    ReconcileUnknownEffectCommand, TaskMailboxItem, TaskState, ToolCallIntent,
    ToolObservation,
    canonical_hash, utc_now,
)
from src.domain.agent_runtime.errors import ContractMismatch, StaleFence


class InMemoryGoalPort:
    def __init__(self) -> None:
        self._goals: dict[str, list[PersistentGoal]] = {}
        self._lock = RLock()

    def accept_goal(self, goal: PersistentGoal) -> PersistentGoal:
        with self._lock:
            if goal.goal_id in self._goals:
                raise ContractMismatch("goal already exists")
            self._goals[goal.goal_id] = [goal]
            return goal

    def read_goal(self, goal_id: str) -> PersistentGoal | None:
        values = self._goals.get(goal_id)
        return None if not values else values[-1]

    def revise_goal(self, current_revision: int, revised: PersistentGoal) -> PersistentGoal:
        with self._lock:
            current = self.read_goal(revised.goal_id)
            if current is None or current.revision != current_revision or revised.revision != current_revision + 1:
                raise StaleFence("goal revision conflict")
            self._goals[revised.goal_id].append(revised)
            return revised

    def transition_goal(self, goal_id: str, revision: int, state: str) -> PersistentGoal:
        current = self.read_goal(goal_id)
        if current is None or current.revision != revision:
            raise StaleFence("goal revision conflict")
        revised = replace(current, state=type(current.state)(state), updated_at=utc_now())
        self._goals[goal_id][-1] = revised
        return revised

    def list_goal_revisions(self, goal_id: str) -> tuple[PersistentGoal, ...]:
        return tuple(self._goals.get(goal_id, ()))


class InMemoryTaskPort:
    def __init__(self) -> None:
        self._tasks: dict[str, AgentTask] = {}
        self._lock = RLock()

    def accept_task(self, task: AgentTask) -> AgentTask:
        with self._lock:
            if task.task_id in self._tasks:
                raise ContractMismatch("task already exists")
            self._tasks[task.task_id] = task
            return task

    def read_task(self, task_id: str) -> AgentTask | None:
        return self._tasks.get(task_id)

    def claim_task(self, task_id: str, expected_version: int) -> AgentTask:
        task = self._expect(task_id, expected_version)
        claimed = replace(task, state=TaskState.CLAIMED, version=task.version + 1,
                          activation_epoch=task.activation_epoch + 1,
                          lease_epoch=task.lease_epoch + 1,
                          fencing_token=task.fencing_token + 1)
        self._tasks[task_id] = claimed
        return claimed

    def transition_task(self, task_id: str, expected_version: int, state: str,
                        checkpoint_ref: str | None = None) -> AgentTask:
        task = self._expect(task_id, expected_version)
        revised = replace(task, state=TaskState(state), version=task.version + 1,
                          checkpoint_ref=checkpoint_ref or task.checkpoint_ref)
        self._tasks[task_id] = revised
        return revised

    def attach_completion_proof(self, task_id: str, expected_version: int,
                                proof: Any) -> AgentTask:
        task = self._expect(task_id, expected_version)
        revised = replace(task, state=TaskState.COMPLETED, version=task.version + 1,
                          completion_proof_ref=proof.proof_id)
        self._tasks[task_id] = revised
        return revised

    def _expect(self, task_id: str, version: int) -> AgentTask:
        task = self._tasks.get(task_id)
        if task is None or task.version != version:
            raise StaleFence("task version conflict")
        return task


class InMemoryTaskMailboxPort:
    def __init__(self) -> None:
        self._items: dict[str, list[TaskMailboxItem]] = {}
        self._dedupe: dict[tuple[str, str], tuple[str, TaskMailboxItem]] = {}
        self._watermarks: dict[str, int] = {}
        self._lock = RLock()

    def append(self, item: TaskMailboxItem) -> TaskMailboxItem:
        key = (item.task_id, item.client_message_id)
        with self._lock:
            prior = self._dedupe.get(key)
            if prior:
                if prior[0] != item.payload_hash:
                    raise ContractMismatch("mailbox idempotency conflict")
                return prior[1]
            values = self._items.setdefault(item.task_id, [])
            expected = 1 if not values else values[-1].queue_sequence + 1
            if item.queue_sequence != expected:
                raise ContractMismatch("mailbox queue sequence must be contiguous")
            values.append(item)
            self._dedupe[key] = (item.payload_hash, item)
            return item

    def read_after(self, task_id: str, watermark: int, limit: int = 64) -> tuple[TaskMailboxItem, ...]:
        return tuple(item for item in self._items.get(task_id, ())
                     if item.queue_sequence > watermark)[:limit]

    def apply_through(self, task_id: str, *, goal_revision: int, task_revision: int,
                      activation_epoch: int, lease_epoch: int, fencing_token: int,
                      queue_sequence: int) -> tuple[TaskMailboxItem, ...]:
        selected = tuple(item for item in self._items.get(task_id, ())
                         if self._watermarks.get(task_id, 0) < item.queue_sequence <= queue_sequence)
        for item in selected:
            actual = (item.goal_revision, item.task_revision, item.activation_epoch,
                      item.lease_epoch, item.fencing_token)
            expected = (goal_revision, task_revision, activation_epoch, lease_epoch,
                        fencing_token)
            if actual != expected:
                raise StaleFence("mailbox application fence mismatch")
        applied = tuple(replace(item, status="APPLIED", applied_at=utc_now())
                        for item in selected)
        if applied:
            self._watermarks[task_id] = applied[-1].queue_sequence
        return applied

    def mailbox_watermark(self, task_id: str) -> int:
        return self._watermarks.get(task_id, 0)


class StaticCapabilityCatalog:
    def __init__(self, view: CapabilityView) -> None:
        self.view = view

    def build_capability_view(self, task: AgentTask) -> CapabilityView:
        if self.view.task_id != task.task_id or self.view.goal_revision != task.goal_revision:
            raise ContractMismatch("capability view does not bind the task")
        return self.view

    def read_descriptor(self, capability_id: str, version: str) -> CapabilityDescriptor | None:
        try:
            return self.view.descriptor(capability_id, version)
        except ContractMismatch:
            return None


class ScriptedModelPort:
    def __init__(self, turns: tuple[ModelTurnResult, ...]) -> None:
        self._turns = list(turns)

    def dispatch_model_turn(self, **_: Any) -> ModelTurnResult:
        if not self._turns:
            raise ContractMismatch("scripted model exhausted")
        return self._turns.pop(0)

    def cancel_model_turn(self, model_turn_id: str) -> None:
        return None


class AllowListedAuthority:
    def authorize_plan_delta(self, task: AgentTask, proposal: Any) -> str:
        return f"plan-auth:{task.task_id}:{proposal.proposal_hash}"

    def authorize_effect(self, task: AgentTask, descriptor: CapabilityDescriptor,
                         canonical_input_hash: str) -> str:
        if descriptor.capability_id not in task.capability_ceiling:
            raise ContractMismatch("capability exceeds task ceiling")
        return f"effect-auth:{task.task_id}:{descriptor.capability_id}:{canonical_input_hash}"

    def revalidate_continuation(self, task: AgentTask, checkpoint: Any) -> str:
        if task.fencing_token != checkpoint.fencing_token:
            raise StaleFence("continuation fence is stale")
        return f"continuation-auth:{task.task_id}:{checkpoint.checkpoint_hash}"


class InertResourceBudget:
    def reserve_effect(self, task: AgentTask, descriptor: CapabilityDescriptor,
                       authority_ref: str, deadline: datetime) -> tuple[str, str]:
        return (f"grant:{canonical_hash(authority_ref)}",
                f"lease:{task.task_id}:{task.lease_epoch}")

    def release(self, lease_ref: str | None) -> None:
        return None


class InertEffectPort:
    """Records intents and returns references only; it cannot perform an effect."""

    def __init__(self, outcome: EffectOutcome = EffectOutcome.APPLIED) -> None:
        self.outcome = outcome
        self.intents: dict[str, ToolCallIntent] = {}
        self.attempt_revisions: dict[str, int] = {}
        self.reconciliation_evidence: dict[str, tuple[str, EffectOutcome]] = {}
        self.dispatch_count = 0
        self.reconcile_count = 0

    def commit_intent(self, intent: ToolCallIntent) -> ToolCallIntent:
        prior = self.intents.get(intent.intent_id)
        if prior is not None and prior != intent:
            raise ContractMismatch("intent identity conflict")
        self.intents[intent.intent_id] = intent
        self.attempt_revisions.setdefault(intent.intent_id, 0)
        return intent

    def dispatch(self, intent: ToolCallIntent, arguments: Mapping[str, Any]) -> ToolObservation:
        if intent.intent_id not in self.intents:
            raise ContractMismatch("intent must commit before dispatch")
        self.dispatch_count += 1
        return ToolObservation(
            observation_id=f"obs:{intent.intent_id}", intent_id=intent.intent_id,
            attempt_id=intent.attempt_id, outcome=self.outcome,
            output_refs=(f"inert-output:{canonical_hash(arguments)}",),
            evidence_refs=(f"inert-evidence:{intent.intent_id}",), usage={"cost_units": 0},
            error=None, receipt_hash=canonical_hash({"intent": intent.intent_id,
                                                    "outcome": self.outcome.value}),
        )

    def cancel(self, intent_id: str) -> ToolObservation:
        intent = self.intents[intent_id]
        return replace(self.dispatch(intent, {}), outcome=EffectOutcome.CANCELED)

    def register_reconciliation_evidence(self, evidence_ref: str, payload: bytes,
                                         outcome: EffectOutcome) -> str:
        digest = hashlib.sha256(payload).hexdigest()
        self.reconciliation_evidence[evidence_ref] = (digest, outcome)
        return digest

    def reconcile_unknown(self, command: ReconcileUnknownEffectCommand) -> ToolObservation:
        """Synthetic authoritative check with zero dispatch/provider effects."""
        intent = self.intents.get(command.intent_id)
        self.reconcile_count += 1
        evidence = self.reconciliation_evidence.get(command.reconciliation_evidence_ref)
        current = (intent is not None and intent.task_id == command.task_id
                   and self.attempt_revisions.get(command.intent_id) == command.attempt_revision)
        verified = (evidence is not None and evidence[0] == command.evidence_hash)
        outcome = evidence[1] if current and verified else EffectOutcome.UNKNOWN
        attempt_id = intent.attempt_id if intent is not None else f"unknown-revision-{command.attempt_revision}"
        return ToolObservation(
            observation_id=f"reconcile:{command.intent_id}:{self.reconcile_count}",
            intent_id=command.intent_id, attempt_id=attempt_id, outcome=outcome,
            output_refs=(),
            evidence_refs=((command.reconciliation_evidence_ref,) if verified else ()),
            usage={"cost_units": 0},
            error=(None if current and verified else
                   {"code": "EVIDENCE_INSUFFICIENT", "retryable": False}),
            receipt_hash=(canonical_hash({"intent": command.intent_id,
                                          "attempt_revision": command.attempt_revision,
                                          "evidence_hash": command.evidence_hash,
                                          "outcome": outcome.value})
                          if current and verified else None),
        )
