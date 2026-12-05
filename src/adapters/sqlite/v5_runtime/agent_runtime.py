"""MIG-0004-backed Goal, task, mailbox, progress and continuation owner ports."""

from __future__ import annotations

from dataclasses import replace
from contextlib import nullcontext
from datetime import datetime, timezone
import sqlite3
import uuid
from typing import Any, Mapping

from src.domain.agent_runtime import (
    ActiveTaskBinding,AgentTask, Budget, CompletionProof, ContinuationCheckpoint, GoalState,
    PersistentGoal, TaskMailboxItem, TaskState, WakeCondition, canonical_hash,
)
from src.domain.agent_runtime.errors import ContractMismatch, StaleFence

from ._base import SQLiteScope, dumps, loads, parse_time


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _budget(value: Mapping[str, Any]) -> Budget:
    return Budget(**{name: None if value.get(name) is None else int(value[name])
                     for name in Budget.__slots__})


class SQLiteAgentRuntimeStore(SQLiteScope):
    """One scoped adapter implements the related CMP-02 atomic boundaries."""

    def native_task_owned(self, task_id, *, connection=None):
        with (self.connect() if connection is None else nullcontext(connection)) as tx:
            exists = tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_task_execution_bindings'").fetchone()
            return bool(exists and tx.execute("SELECT 1 FROM agent_task_execution_bindings WHERE deployment_id=? "
                "AND owner_scope=? AND task_id=? AND execution_owner='native'",
                (self.deployment_id, self.owner_scope, task_id)).fetchone())

    def _assert_legacy_task_owner(self, task_id, *, connection=None):
        if self.native_task_owned(task_id, connection=connection):
            raise ContractMismatch("native operation owner alone mutates this task projection")

    def effect_dispatch_state(self, connection, task_id: str, fencing_token: int) -> bool:
        """Read the task fence within the effect owner's dispatch admission transaction."""
        if not connection.in_transaction:
            raise ContractMismatch("effect dispatch admission requires an active owner transaction")
        row = connection.execute("SELECT state,fencing_token FROM agent_tasks WHERE deployment_id=? "
            "AND owner_scope=? AND task_id=?", (self.deployment_id, self.owner_scope, task_id)).fetchone()
        return bool(row is not None and row["fencing_token"] == fencing_token
                    and row["state"] in {"RUNNING", "VERIFYING"})

    def bind_task_effect_reader(self, reader) -> None:
        self._task_effect_reader = reader

    def bind_operation_projection(self, projection) -> None:
        """Composition supplies the shared operation owner, not another state driver."""
        self._operation_projection = projection

    def _project_operation(self, connection, task: AgentTask, result=None, error=None) -> None:
        projection = getattr(self, "_operation_projection", None)
        if projection is not None:
            projection(connection, task, result=result, error=error)

    def finish_start(self, task_id: str, activation_epoch: int, result, *, error=None) -> AgentTask:
        self._assert_legacy_task_owner(task_id)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?",
                (self.deployment_id, self.owner_scope, task_id)).fetchone()
            if row is None:
                raise StaleFence("admitted task disappeared")
            current = self._task_from(row)
            if current.activation_epoch != activation_epoch or current.state in {
                    TaskState.CANCELED, TaskState.PAUSED, TaskState.PAUSING}:
                raise StaleFence("start result belongs to a superseded activation")
            if result is not None and result.task_id != task_id:
                raise ContractMismatch("runtime result task differs")
            operation = connection.execute("SELECT result_json FROM operations WHERE handle_id=? AND owner_scope=?",
                (task_id, self.owner_scope)).fetchone()
            finish_hash = canonical_hash({"activation_epoch": activation_epoch, "result": result, "error": error})
            previous = loads(operation[0] or "{}") if operation else {}
            if previous.get("start_finish_hash") is not None and previous.get("activation_epoch") == activation_epoch:
                if previous["start_finish_hash"] != finish_hash:
                    raise StaleFence("admitted activation already has a different finished response")
                return current
            state = current.state
            read_effects = getattr(self, "_task_effect_reader", None)
            statuses = set(read_effects(connection, task_id)) if read_effects is not None else set()
            attempts = bool(statuses)
            unresolved_effect = bool(statuses - {"APPLIED", "CONFIRMED_NOT_APPLIED", "NOT_DISPATCHED", "REJECTED", "CANCELED"})
            if error is not None:
                if unresolved_effect or current.state is TaskState.UNKNOWN:
                    state = TaskState.UNKNOWN
                elif current.state in {TaskState.WAITING_EVENT, TaskState.WAITING_RESOURCE,
                        TaskState.WAITING_INPUT, TaskState.WAITING_APPROVAL, TaskState.REPAIR_PENDING}:
                    state = current.state
                elif attempts:
                    state = TaskState.REPAIR_PENDING
                else:
                    state = TaskState.FAILED
            elif result.state == "TURN_COMPLETE":
                if current.state not in {TaskState.RUNNING, TaskState.VERIFYING} or unresolved_effect:
                    raise StaleFence("turn response contradicts the current execution state")
                state = TaskState.PARTIAL
            elif result.state in {"UNKNOWN", "REPAIR_PENDING"}:
                state = TaskState.UNKNOWN if unresolved_effect else TaskState(result.state)
            if current.state is TaskState.COMPLETED:
                proof = connection.execute("SELECT scope FROM agent_completion_proofs WHERE deployment_id=? "
                    "AND owner_scope=? AND task_id=? AND proof_id=?", (self.deployment_id, self.owner_scope,
                     task_id, current.completion_proof_ref)).fetchone()
                expected = None if proof is None else {"TASK": "TASK_COMPLETE", "GOAL": "GOAL_COMPLETE"}.get(proof[0])
                if error is not None or result is None or result.state != expected or result.completion_level != expected:
                    raise StaleFence("completed task cannot accept a contradictory response")
                state = current.state
            elif result is not None and (result.completion_level in {"TASK_COMPLETE", "GOAL_COMPLETE"}
                    or result.state in {"TASK_COMPLETE", "GOAL_COMPLETE"}):
                raise StaleFence("runtime result has no owner-committed completion proof")
            updated = replace(current, state=state, version=current.version + 1)
            changed = connection.execute(
                "UPDATE agent_tasks SET state=?,version=?,updated_at=? WHERE deployment_id=? "
                "AND owner_scope=? AND task_id=? AND version=? AND activation_epoch=?",
                (updated.state.value, updated.version, _now().isoformat(), self.deployment_id,
                 self.owner_scope, task_id, current.version, activation_epoch)).rowcount
            if changed != 1:
                raise StaleFence("runtime response publication lost its task fence")
            self._project_operation(connection, updated, result=result, error=error)
        return updated

    def _goal_from(self, revision: sqlite3.Row, state: str | None = None) -> PersistentGoal:
        objective = loads(revision["objective_json"])
        criteria = tuple(loads(revision['criteria_json']))
        constraints = tuple(loads(revision['constraints_json']))
        budget = _budget(loads(revision['budget_json']))
        if (criteria == ('complete the requested objective',) and len(constraints) == 1
                and constraints[0].startswith(('conversation:', 'mode:'))):
            budget = budget.retire_automatic_default('GOAL')
        return PersistentGoal(
            goal_id=revision["goal_id"], revision=revision["revision"],
            objective=objective["objective"], criteria=criteria,
            constraints=constraints,
            input_refs=tuple(loads(revision["input_refs_json"])),
            budget=budget,
            deadline=parse_time(revision["deadline"]),
            capability_ceiling=frozenset(loads(revision["capability_ceiling_json"])),
            state=GoalState(state or objective["state"]),
            policy_refs=tuple(loads(revision["policy_refs_json"])),
            created_by=revision["created_by"], created_at=parse_time(revision["created_at"]),
            updated_at=parse_time(objective["updated_at"]),
        )

    def _insert_goal_revision(self, connection: sqlite3.Connection,
                              goal: PersistentGoal) -> None:
        revision_hash = canonical_hash(goal)
        connection.execute(
            "INSERT INTO persistent_goal_revisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.deployment_id, self.owner_scope, goal.goal_id, goal.revision,
             dumps({"objective": goal.objective, "state": goal.state.value,
                    "updated_at": goal.updated_at}), dumps(goal.criteria),
             dumps(goal.constraints), dumps(goal.budget),
             None if goal.deadline is None else goal.deadline.isoformat(),
             dumps(goal.capability_ceiling), dumps(goal.input_refs), dumps(goal.policy_refs),
             revision_hash, goal.created_by, goal.created_at.isoformat()))

    def accept_goal(self, goal: PersistentGoal, *, connection=None) -> PersistentGoal:
        if connection is not None and not connection.in_transaction:
            raise ContractMismatch("goal admission needs an active owner transaction")
        with (self.transaction() if connection is None else nullcontext(connection)) as connection:
            try:
                connection.execute(
                    "INSERT INTO persistent_goals VALUES(?,?,?,?,?,?,?,?)",
                    (self.deployment_id, self.owner_scope, goal.goal_id, goal.revision,
                     goal.state.value, 0, goal.created_at.isoformat(), goal.updated_at.isoformat()))
                self._insert_goal_revision(connection, goal)
            except sqlite3.IntegrityError as error:
                raise ContractMismatch("goal already exists") from error
        return goal

    def read_goal(self, goal_id: str) -> PersistentGoal | None:
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT r.*,g.state FROM persistent_goals g JOIN persistent_goal_revisions r "
                "ON r.deployment_id=g.deployment_id AND r.owner_scope=g.owner_scope "
                "AND r.goal_id=g.goal_id AND r.revision=g.current_revision "
                "WHERE g.deployment_id=? AND g.owner_scope=? AND g.goal_id=?",
                (self.deployment_id, self.owner_scope, goal_id)).fetchone()
            return None if row is None else self._goal_from(row, row["state"])
        finally:
            connection.close()

    def revise_goal(self, current_revision: int, revised: PersistentGoal, *, connection=None) -> PersistentGoal:
        if revised.revision != current_revision + 1:
            raise StaleFence("goal revision must be monotonic")
        if connection is not None and not connection.in_transaction:
            raise ContractMismatch("goal revision requires an active owner transaction")
        with (nullcontext(connection) if connection is not None else self.transaction()) as connection:
            current = connection.execute(
                "SELECT current_revision FROM persistent_goals WHERE deployment_id=? "
                "AND owner_scope=? AND goal_id=?",
                (self.deployment_id, self.owner_scope, revised.goal_id)).fetchone()
            if current is None or current[0] != current_revision:
                raise StaleFence("goal revision conflict")
            self._insert_goal_revision(connection, revised)
            changed = connection.execute(
                "UPDATE persistent_goals SET current_revision=?,state=?,version=version+1,updated_at=? "
                "WHERE deployment_id=? AND owner_scope=? AND goal_id=? AND current_revision=?",
                (revised.revision, revised.state.value, revised.updated_at.isoformat(),
                 self.deployment_id, self.owner_scope, revised.goal_id, current_revision)).rowcount
            if changed != 1:
                raise StaleFence("goal revision conflict")
        return revised

    def transition_goal(self, goal_id: str, revision: int, state: str, *, connection=None) -> PersistentGoal:
        if connection is not None and not connection.in_transaction:
            raise ContractMismatch("goal transition needs an active owner transaction")
        with (self.transaction() if connection is None else nullcontext(connection)) as connection:
            row = connection.execute(
                "SELECT r.*,g.state FROM persistent_goals g JOIN persistent_goal_revisions r "
                "ON r.deployment_id=g.deployment_id AND r.owner_scope=g.owner_scope "
                "AND r.goal_id=g.goal_id AND r.revision=g.current_revision "
                "WHERE g.deployment_id=? AND g.owner_scope=? AND g.goal_id=?",
                (self.deployment_id, self.owner_scope, goal_id)).fetchone()
            current = None if row is None else self._goal_from(row, row['state'])
            if current is None or current.revision != revision:
                raise StaleFence("goal revision conflict")
            updated = replace(current, state=GoalState(state), updated_at=_now())
            changed = connection.execute(
                "UPDATE persistent_goals SET state=?,version=version+1,updated_at=? WHERE "
                "deployment_id=? AND owner_scope=? AND goal_id=? AND current_revision=?",
                (updated.state.value, updated.updated_at.isoformat(), self.deployment_id,
                 self.owner_scope, goal_id, revision)).rowcount
            if changed != 1:
                raise StaleFence("goal revision conflict")
        return updated

    def list_goal_revisions(self, goal_id: str) -> tuple[PersistentGoal, ...]:
        connection = self.connect()
        try:
            head = connection.execute(
                "SELECT current_revision,state FROM persistent_goals WHERE deployment_id=? "
                "AND owner_scope=? AND goal_id=?",
                (self.deployment_id, self.owner_scope, goal_id)).fetchone()
            if head is None:
                return ()
            rows = connection.execute(
                "SELECT * FROM persistent_goal_revisions WHERE deployment_id=? AND owner_scope=? "
                "AND goal_id=? ORDER BY revision",
                (self.deployment_id, self.owner_scope, goal_id)).fetchall()
            return tuple(self._goal_from(row, head["state"] if row["revision"] == head["current_revision"] else None)
                         for row in rows)
        finally:
            connection.close()

    def _task_from(self, row: sqlite3.Row) -> AgentTask:
        envelope = loads(row["budget_json"])
        implicit_direct_deadline = (envelope['task_kind'] == 'DIRECT'
            and _budget(envelope['budget']) == Budget(32, 128, 8, 5000))
        return AgentTask(
            task_id=row["task_id"], deployment_id=self.deployment_id,
            owner_scope=self.owner_scope, goal_id=row["goal_id"],
            goal_revision=row["goal_revision"] or 0, task_kind=envelope["task_kind"],
            state=TaskState(row["state"]), version=row["version"],
            activation_epoch=row["activation_epoch"], lease_epoch=row["lease_epoch"],
            fencing_token=row["fencing_token"], mailbox_watermark=row["mailbox_watermark"],
            budget=_budget(envelope["budget"]).retire_automatic_default(envelope["task_kind"]),
            deadline=None if implicit_direct_deadline else parse_time(row["deadline"]),
            capability_ceiling=frozenset(loads(row["capability_ceiling_json"])),
            graph_id=row["graph_id"], checkpoint_ref=row["checkpoint_ref"],
            completion_proof_ref=row["completion_proof_ref"])

    def accept_task(self, task: AgentTask, *, connection=None) -> AgentTask:
        if task.owner_scope != self.owner_scope or task.deployment_id != self.deployment_id:
            raise ContractMismatch("task admission scope differs")
        if connection is not None and not connection.in_transaction:
            raise ContractMismatch("task admission needs an active owner transaction")
        now = _now().isoformat()
        try:
            with (self.transaction() if connection is None else nullcontext(connection)) as connection:
                connection.execute(
                    "INSERT INTO agent_tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self.deployment_id, self.owner_scope, task.task_id, task.goal_id,
                     task.goal_revision, task.state.value, task.version, task.activation_epoch,
                     task.lease_epoch, task.fencing_token, task.mailbox_watermark,
                     task.graph_id, task.checkpoint_ref, task.completion_proof_ref,
                     dumps({"task_kind": task.task_kind, "budget": task.budget}),
                     None if task.deadline is None else task.deadline.isoformat(),
                     dumps(task.capability_ceiling), now, now))
        except sqlite3.IntegrityError as error:
            raise ContractMismatch("task already exists") from error
        return task

    def read_task(self, task_id: str) -> AgentTask | None:
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?",
                (self.deployment_id, self.owner_scope, task_id)).fetchone()
            return None if row is None else self._task_from(row)
        finally:
            connection.close()

    def _replace_task(self, current: AgentTask, updated: AgentTask) -> AgentTask:
        self._assert_legacy_task_owner(current.task_id)
        with self.transaction() as connection:
            changed = connection.execute(
                "UPDATE agent_tasks SET state=?,version=?,activation_epoch=?,lease_epoch=?,"
                "fencing_token=?,mailbox_watermark=?,graph_id=?,checkpoint_ref=?,"
                "completion_proof_ref=?,updated_at=? WHERE deployment_id=? AND owner_scope=? "
                "AND task_id=? AND version=?",
                (updated.state.value, updated.version, updated.activation_epoch,
                 updated.lease_epoch, updated.fencing_token, updated.mailbox_watermark,
                 updated.graph_id, updated.checkpoint_ref, updated.completion_proof_ref,
                 _now().isoformat(), self.deployment_id, self.owner_scope, current.task_id,
                 current.version)).rowcount
            if changed != 1:
                raise StaleFence("task version conflict")
            self._project_operation(connection, updated)
        return updated

    def _expect_task(self, task_id: str, expected_version: int) -> AgentTask:
        task = self.read_task(task_id)
        if task is None or task.version != expected_version:
            raise StaleFence("task version conflict")
        return task

    def claim_task(self, task_id: str, expected_version: int) -> AgentTask:
        task = self._expect_task(task_id, expected_version)
        return self._replace_task(task, replace(
            task, state=TaskState.CLAIMED, version=task.version + 1,
            activation_epoch=task.activation_epoch + 1, lease_epoch=task.lease_epoch + 1,
            fencing_token=task.fencing_token + 1))

    def transition_task(self, task_id: str, expected_version: int, state: str,
                        checkpoint_ref: str | None = None) -> AgentTask:
        task = self._expect_task(task_id, expected_version)
        return self._replace_task(task, replace(
            task, state=TaskState(state), version=task.version + 1,
            checkpoint_ref=checkpoint_ref or task.checkpoint_ref))

    def read_completion_proof(self, task_id: str) -> Mapping[str, Any] | None:
        """Resolve only the proof currently attached to this scoped task."""
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT p.proof_json FROM agent_tasks t JOIN agent_completion_proofs p "
                "ON p.deployment_id=t.deployment_id AND p.owner_scope=t.owner_scope "
                "AND p.task_id=t.task_id AND p.proof_id=t.completion_proof_ref "
                "WHERE t.deployment_id=? AND t.owner_scope=? AND t.task_id=?",
                (self.deployment_id, self.owner_scope, task_id)).fetchone()
            return None if row is None else loads(row["proof_json"])
        finally:
            connection.close()

    def attach_completion_proof(self, task_id: str, expected_version: int,
                                proof: CompletionProof) -> AgentTask:
        self._assert_legacy_task_owner(task_id)
        task = self._expect_task(task_id, expected_version)
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO agent_completion_proofs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (self.deployment_id, self.owner_scope, proof.proof_id, proof.scope,
                 proof.goal_id, proof.goal_revision, proof.task_id, proof.graph_version,
                 dumps(proof), proof.proof_hash, proof.created_at.isoformat()))
            changed = connection.execute(
                "UPDATE agent_tasks SET state='COMPLETED',version=version+1,completion_proof_ref=?,"
                "updated_at=? WHERE deployment_id=? AND owner_scope=? AND task_id=? AND version=?",
                (proof.proof_id, _now().isoformat(), self.deployment_id, self.owner_scope,
                 task_id, expected_version)).rowcount
            if changed != 1:
                raise StaleFence("task version conflict")
            self._project_operation(connection, replace(task, state=TaskState.COMPLETED,
                version=task.version + 1, completion_proof_ref=proof.proof_id))
        return replace(task, state=TaskState.COMPLETED, version=task.version + 1,
                       completion_proof_ref=proof.proof_id)

    @staticmethod
    def _mailbox_from(row: sqlite3.Row) -> TaskMailboxItem:
        return TaskMailboxItem(
            mailbox_item_id=row["mailbox_item_id"], task_id=row["task_id"],
            goal_revision=row["goal_revision"], task_revision=row["task_revision"],
            activation_epoch=row["activation_epoch"], lease_epoch=row["lease_epoch"],
            fencing_token=row["fencing_token"], queue_sequence=row["queue_sequence"],
            action=row["action"], mode=row["mode"], client_message_id=row["client_message_id"],
            observation_id=row["observation_id"], participant_scope=row["participant_scope"],
            content_ref=row["content_ref"], payload_hash=row["payload_hash"],
            status=row["status"], created_at=parse_time(row["created_at"]),
            applied_at=parse_time(row["applied_at"]))

    def _append_mailbox(self, connection: sqlite3.Connection,
                        item: TaskMailboxItem) -> TaskMailboxItem:
        self._assert_legacy_task_owner(item.task_id, connection=connection)
        prior = connection.execute(
            "SELECT * FROM agent_task_mailbox WHERE deployment_id=? AND owner_scope=? "
            "AND task_id=? AND client_message_id=?",
            (self.deployment_id, self.owner_scope, item.task_id,
             item.client_message_id)).fetchone()
        if prior is not None:
            if prior["payload_hash"] != item.payload_hash:
                raise ContractMismatch("mailbox idempotency conflict")
            return self._mailbox_from(prior)
        task_row = connection.execute(
            "SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?",
            (self.deployment_id, self.owner_scope, item.task_id)).fetchone()
        if task_row is None:
            raise ContractMismatch("mailbox task not found")
        task = self._task_from(task_row)
        item.assert_applicable_to(task)
        latest = connection.execute(
            "SELECT COALESCE(MAX(queue_sequence),0) FROM agent_task_mailbox WHERE "
            "deployment_id=? AND owner_scope=? AND task_id=?",
            (self.deployment_id, self.owner_scope, item.task_id)).fetchone()[0]
        if item.queue_sequence != latest + 1:
            raise ContractMismatch("mailbox queue sequence must be contiguous")
        connection.execute(
            "INSERT INTO agent_task_mailbox VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.deployment_id, self.owner_scope, item.task_id, item.queue_sequence,
             item.mailbox_item_id, item.goal_revision, item.task_revision,
             item.activation_epoch, item.lease_epoch, item.fencing_token, item.action,
             item.mode, item.client_message_id, item.observation_id,
             item.participant_scope, item.content_ref, item.payload_hash, item.status,
             item.created_at.isoformat(), None if item.applied_at is None else item.applied_at.isoformat()))
        return item

    def append(self, item: TaskMailboxItem) -> TaskMailboxItem:
        with self.transaction() as connection:
            return self._append_mailbox(connection, item)

    def append_for_active_binding(self,binding:ActiveTaskBinding,item:TaskMailboxItem)->tuple[ActiveTaskBinding,TaskMailboxItem]:
        if (binding.task_id!=item.task_id or binding.goal_revision!=item.goal_revision or binding.task_revision!=item.task_revision or binding.activation_epoch!=item.activation_epoch or binding.lease_epoch!=item.lease_epoch or binding.fencing_token!=item.fencing_token or binding.next_queue_sequence!=item.queue_sequence):raise StaleFence("active mailbox binding differs")
        appended=self.append(item);return replace(binding,next_queue_sequence=binding.next_queue_sequence+1),appended

    def read_after(self, task_id: str, watermark: int,
                   limit: int = 64) -> tuple[TaskMailboxItem, ...]:
        if self.native_task_owned(task_id):
            native = getattr(self, 'native_execution', None)
            if native is None:
                raise ContractMismatch("native task input owner is not bound")
            return native.read_mailbox_after(task_id, watermark, limit)
        if not 1 <= limit <= 256:
            raise ContractMismatch("mailbox limit is outside bounds")
        connection = self.connect()
        try:
            rows = connection.execute(
                "SELECT * FROM agent_task_mailbox WHERE deployment_id=? AND owner_scope=? "
                "AND task_id=? AND queue_sequence>? ORDER BY queue_sequence LIMIT ?",
                (self.deployment_id, self.owner_scope, task_id, watermark, limit)).fetchall()
            return tuple(self._mailbox_from(row) for row in rows)
        finally:
            connection.close()

    def apply_through(self, task_id: str, *, goal_revision: int, task_revision: int,
                      activation_epoch: int, lease_epoch: int, fencing_token: int,
                      queue_sequence: int) -> tuple[TaskMailboxItem, ...]:
        with self.transaction() as connection:
            self._assert_legacy_task_owner(task_id, connection=connection)
            task_row = connection.execute(
                "SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?",
                (self.deployment_id, self.owner_scope, task_id)).fetchone()
            if task_row is None:
                raise ContractMismatch("task not found")
            task = self._task_from(task_row)
            task.assert_fence(goal_revision=goal_revision, task_revision=task_revision,
                              activation_epoch=activation_epoch, lease_epoch=lease_epoch,
                              fencing_token=fencing_token)
            rows = connection.execute(
                "SELECT * FROM agent_task_mailbox WHERE deployment_id=? AND owner_scope=? "
                "AND task_id=? AND queue_sequence>? AND queue_sequence<=? ORDER BY queue_sequence",
                (self.deployment_id, self.owner_scope, task_id, task.mailbox_watermark,
                 queue_sequence)).fetchall()
            items = tuple(self._mailbox_from(row) for row in rows)
            for item in items:
                item.assert_applicable_to(task)
            applied_at = _now()
            connection.execute(
                "UPDATE agent_task_mailbox SET status='APPLIED',applied_at=? WHERE "
                "deployment_id=? AND owner_scope=? AND task_id=? AND queue_sequence>? "
                "AND queue_sequence<=?", (applied_at.isoformat(), self.deployment_id,
                self.owner_scope, task_id, task.mailbox_watermark, queue_sequence))
            if items:
                connection.execute(
                    "UPDATE agent_tasks SET mailbox_watermark=?,updated_at=? WHERE "
                    "deployment_id=? AND owner_scope=? AND task_id=?",
                    (items[-1].queue_sequence, applied_at.isoformat(), self.deployment_id,
                     self.owner_scope, task_id))
            return tuple(replace(item, status="APPLIED", applied_at=applied_at) for item in items)

    def mailbox_watermark(self, task_id: str) -> int:
        task = self.read_task(task_id)
        return 0 if task is None else task.mailbox_watermark

    def append_progress_fact(self, task_id: str, activation_epoch: int,
                             kind: str, public: Mapping[str, Any]) -> str:
        fact_id = f"progress-{uuid.uuid4().hex}"
        with self.transaction() as connection:
            self._assert_legacy_task_owner(task_id, connection=connection)
            task = connection.execute(
                "SELECT state,activation_epoch FROM agent_tasks WHERE deployment_id=? "
                "AND owner_scope=? AND task_id=?",
                (self.deployment_id, self.owner_scope, task_id)).fetchone()
            if task is None or task["activation_epoch"] != activation_epoch:
                raise StaleFence("progress activation is stale")
            connection.execute(
                "INSERT INTO public_progress_facts VALUES(?,?,?,?,?,?,?,?,?,?)",
                (fact_id, self.deployment_id, self.owner_scope, task_id,
                 activation_epoch, task["state"], kind, dumps(public),
                 f"agent-task:{task_id}:{activation_epoch}", _now().isoformat()))
        return fact_id

    def project_task_progress(self, task_id: str, after_cursor: int,
                              limit: int) -> tuple[Mapping[str, Any], ...]:
        if self.native_task_owned(task_id):
            native = getattr(self, 'native_execution', None)
            if native is None:
                raise ContractMismatch("native task read port is not bound")
            return native.project_task_progress(task_id, after_cursor, limit)
        if after_cursor < 0 or not 1 <= limit <= 256:
            raise ContractMismatch("progress cursor or limit is invalid")
        connection = self.connect()
        try:
            rows = connection.execute(
                "SELECT rowid AS cursor,* FROM public_progress_facts WHERE deployment_id=? "
                "AND owner_scope=? AND task_id=? AND rowid>? ORDER BY rowid LIMIT ?",
                (self.deployment_id, self.owner_scope, task_id, after_cursor, limit)).fetchall()
            return tuple({"cursor": row["cursor"], "fact_id": row["fact_id"],
                          "task_id": row["task_id"], "activation_epoch": row["activation_epoch"],
                          "state": row["state"], "kind": row["kind"],
                          "public": loads(row["public_json"]),
                          "source_event_ref": row["source_event_ref"],
                          "occurred_at": row["occurred_at"]} for row in rows)
        finally:
            connection.close()

    def commit_checkpoint_and_wait(self, checkpoint: ContinuationCheckpoint,
                                   wake: WakeCondition) -> str:
        self._assert_legacy_task_owner(checkpoint.task_id)
        if checkpoint.task_id != wake.task_id or checkpoint.wake_condition_ref != wake.wake_id:
            raise ContractMismatch("checkpoint/wake identity mismatch")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?",
                (self.deployment_id, self.owner_scope, checkpoint.task_id)).fetchone()
            if row is None:
                raise ContractMismatch("task not found")
            task = self._task_from(row)
            task.assert_fence(goal_revision=checkpoint.goal_revision,
                              task_revision=task.version,
                              activation_epoch=checkpoint.activation_epoch,
                              lease_epoch=checkpoint.lease_epoch,
                              fencing_token=checkpoint.fencing_token)
            connection.execute(
                "INSERT INTO agent_task_checkpoints VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.deployment_id, self.owner_scope, checkpoint.task_id,
                 checkpoint.checkpoint_id, checkpoint.goal_revision,
                 checkpoint.graph_version, checkpoint.node_id, checkpoint.activation_epoch,
                 checkpoint.lease_epoch, checkpoint.fencing_token,
                 checkpoint.mailbox_watermark, dumps(checkpoint), checkpoint.checkpoint_hash,
                 _now().isoformat()))
            connection.execute(
                "INSERT INTO continuation_wakes(wake_id,chain_id,node_id,kind,match_key,once_flag,"
                "expires_at,dedupe_key,status,registered_epoch,fired_at) VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
                (wake.wake_id, checkpoint.task_id, checkpoint.node_id or checkpoint.task_id,
                 wake.kind, wake.match_hash, int(wake.once),
                 None if wake.expires_at is None else wake.expires_at.isoformat(),
                 f"v5:{self.owner_scope}:{wake.wake_id}", wake.state,
                 wake.registered_epoch))
            changed = connection.execute(
                "UPDATE agent_tasks SET state='WAITING_EVENT',version=version+1,checkpoint_ref=?,"
                "updated_at=? WHERE deployment_id=? AND owner_scope=? AND task_id=? AND version=?",
                (checkpoint.checkpoint_id, _now().isoformat(), self.deployment_id,
                 self.owner_scope, checkpoint.task_id, task.version)).rowcount
            if changed != 1:
                raise StaleFence("task version conflict")
            self._project_operation(connection, replace(task, state=TaskState.WAITING_EVENT,
                version=task.version + 1, checkpoint_ref=checkpoint.checkpoint_id))
        return wake.wake_id

    def satisfy_wake(self, wake_id: str, fact_ref: str) -> bool:
        if not fact_ref:
            raise ContractMismatch("wake fact reference is required")
        with self.transaction() as connection:
            changed = connection.execute(
                "UPDATE continuation_wakes SET status='FIRED',fired_at=? WHERE wake_id=? "
                "AND chain_id IN (SELECT task_id FROM agent_tasks WHERE deployment_id=? "
                "AND owner_scope=?) AND status='REGISTERED'",
                (_now().isoformat(), wake_id, self.deployment_id, self.owner_scope)).rowcount
            return changed == 1

    def read_checkpoint(self,checkpoint_id:str)->ContinuationCheckpoint|None:
        connection=self.connect()
        try:row=connection.execute("SELECT checkpoint_json FROM agent_task_checkpoints WHERE deployment_id=? AND owner_scope=? AND checkpoint_id=?",(self.deployment_id,self.owner_scope,checkpoint_id)).fetchone()
        finally:connection.close()
        if row is None:return None
        value=loads(row[0]);value["completed_work_refs"]=tuple(value["completed_work_refs"]);value["pending_effect_refs"]=tuple(value["pending_effect_refs"]);value["evaluation_refs"]=tuple(value["evaluation_refs"]);value["remaining_budget"]=_budget(value["remaining_budget"]);return ContinuationCheckpoint(**value)

    def restart_facts(self,task_id:str,checkpoint_id:str)->Mapping[str,Any]:
        task=self.read_task(task_id);checkpoint=self.read_checkpoint(checkpoint_id)
        if task is None or checkpoint is None or checkpoint.task_id!=task_id:raise ContractMismatch("restart task/checkpoint unavailable")
        task.assert_fence(goal_revision=checkpoint.goal_revision,task_revision=task.version,activation_epoch=checkpoint.activation_epoch,lease_epoch=checkpoint.lease_epoch,fencing_token=checkpoint.fencing_token)
        return {"graph_version":checkpoint.graph_version,"plan_ref":checkpoint.agent_work_plan_proposal_ref,"lease_epoch":task.lease_epoch,"fencing_token":task.fencing_token,"authority_snapshot_ref":f"authority:{task.task_id}:{task.fencing_token}","retry_state_hash":canonical_hash((checkpoint.pending_effect_refs,checkpoint.completed_work_refs)),"pending_unknown_refs":checkpoint.pending_effect_refs}

    def claim_runnable(self, task_id: str, expected_activation_epoch: int) -> AgentTask:
        task = self.read_task(task_id)
        if task is None or task.activation_epoch != expected_activation_epoch:
            raise StaleFence("continuation activation is stale")
        return self._replace_task(task, replace(
            task, state=TaskState.CLAIMED, version=task.version + 1,
            activation_epoch=task.activation_epoch + 1, lease_epoch=task.lease_epoch + 1,
            fencing_token=task.fencing_token + 1))

    def pause(self, task_id: str, expected_version: int) -> AgentTask:
        if getattr(self, 'native_execution', None) is not None and self.native_execution.owns(task_id):
            return self.native_execution.control(task_id, expected_version, 'pause')
        return self.transition_task(task_id, expected_version, TaskState.PAUSED.value)

    def resume(self, task_id: str, expected_version: int) -> AgentTask:
        if getattr(self, 'native_execution', None) is not None:
            if self.native_execution.owns(task_id):
                return self.native_execution.control(task_id, expected_version, 'resume')
            self.native_execution.reject_historical_recovery(task_id, expected_version)
        task = self._expect_task(task_id, expected_version)
        return self._replace_task(task, replace(
            task, state=TaskState.RUNNABLE, version=task.version + 1,
            activation_epoch=task.activation_epoch + 1,
            fencing_token=task.fencing_token + 1))

    def cancel(self, task_id: str, expected_version: int) -> AgentTask:
        if getattr(self, 'native_execution', None) is not None and self.native_execution.owns(task_id):
            return self.native_execution.control(task_id, expected_version, 'cancel')
        return self.transition_task(task_id, expected_version, TaskState.CANCELED.value)
