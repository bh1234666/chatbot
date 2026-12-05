"""Typed API-260..API-274 handler exports.

This module deliberately performs no route registration; V5-D owns backend/app.py
and the HTTP composition registry.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from src.domain.agent_runtime import (
    AgentTask, PersistentGoal, ReconcileUnknownEffectCommand, TaskMailboxItem,
)

from .ports import (
    ContinuationPort, EffectPort, GoalPort, HumanInputPort, ProgressPort,
    TaskMailboxPort, TaskPort, WorkGraphPort,
)


API_IDS = tuple(f"API-{number:03d}" for number in range(260, 275))


@dataclass(frozen=True, slots=True)
class RuntimeApiHandlers:
    tasks: TaskPort
    goals: GoalPort
    mailbox: TaskMailboxPort
    continuation: ContinuationPort
    graph: WorkGraphPort
    effects: EffectPort
    human_input: HumanInputPort
    progress: ProgressPort

    def api_260_create_task(self, task: AgentTask) -> AgentTask:
        return self.tasks.accept_task(task)

    def api_261_read_task(self, task_id: str) -> AgentTask | None:
        return self.tasks.read_task(task_id)

    def api_262_task_events(self, task_id: str, *, after_cursor: int = 0,
                            limit: int = 64) -> tuple[Mapping[str, Any], ...]:
        return self.progress.project_task_progress(task_id, after_cursor, limit)

    def api_263_append_mailbox(self, item: TaskMailboxItem) -> TaskMailboxItem:
        return self.mailbox.append(item)

    def api_264_pause_task(self, task_id: str, expected_version: int) -> AgentTask:
        return self.continuation.pause(task_id, expected_version)

    def api_265_resume_task(self, task_id: str, expected_version: int) -> AgentTask:
        return self.continuation.resume(task_id, expected_version)

    def api_266_cancel_task(self, task_id: str, expected_version: int) -> AgentTask:
        return self.continuation.cancel(task_id, expected_version)

    def api_267_work_graph(self, task_id: str) -> Any:
        task = self.tasks.read_task(task_id)
        return None if task is None or task.graph_id is None else self.graph.read_graph(task.graph_id)

    def api_268_completion_proof_ref(self, task_id: str) -> str | None:
        task = self.tasks.read_task(task_id)
        return None if task is None else task.completion_proof_ref

    def api_268_completion_proof(self, task_id: str) -> Mapping[str, Any] | None:
        return self.tasks.read_completion_proof(task_id)

    def api_269_create_goal(self, goal: PersistentGoal) -> PersistentGoal:
        return self.goals.accept_goal(goal)

    def api_270_read_goal(self, goal_id: str) -> PersistentGoal | None:
        return self.goals.read_goal(goal_id)

    def api_271_revise_goal(self, expected_revision: int,
                            goal: PersistentGoal) -> PersistentGoal:
        return self.goals.revise_goal(expected_revision, goal)

    def api_272_read_input_request(self, input_request_id: str) -> Any:
        return self.human_input.read_request(input_request_id)

    def api_273_answer_input_request(self, input_request_id: str,
                                     answer: Mapping[str, Any],
                                     idempotency_key: str) -> Mapping[str, Any]:
        return self.human_input.submit_answer(input_request_id, answer,
                                              idempotency_key)

    def api_274_reconcile_unknown(self, *, task_id: str, intent_id: str,
                                  body: Mapping[str, Any]) -> Any:
        command = ReconcileUnknownEffectCommand.from_api(
            task_id=task_id, intent_id=intent_id, body=body)
        return self.effects.reconcile_unknown(command)


def handler_export_map() -> Mapping[str, str]:
    exports = {
        "API-260": "RuntimeApiHandlers.api_260_create_task",
        "API-261": "RuntimeApiHandlers.api_261_read_task",
        "API-262": "RuntimeApiHandlers.api_262_task_events",
        "API-263": "RuntimeApiHandlers.api_263_append_mailbox",
        "API-264": "RuntimeApiHandlers.api_264_pause_task",
        "API-265": "RuntimeApiHandlers.api_265_resume_task",
        "API-266": "RuntimeApiHandlers.api_266_cancel_task",
        "API-267": "RuntimeApiHandlers.api_267_work_graph",
        "API-268": "RuntimeApiHandlers.api_268_completion_proof_ref",
        "API-269": "RuntimeApiHandlers.api_269_create_goal",
        "API-270": "RuntimeApiHandlers.api_270_read_goal",
        "API-271": "RuntimeApiHandlers.api_271_revise_goal",
        "API-272": "RuntimeApiHandlers.api_272_read_input_request",
        "API-273": "RuntimeApiHandlers.api_273_answer_input_request",
        "API-274": "RuntimeApiHandlers.api_274_reconcile_unknown",
    }
    if tuple(exports) != API_IDS:
        raise RuntimeError("API handler export set is not exact")
    for symbol in exports.values():
        owner, method = symbol.split(".", 1)
        if owner != RuntimeApiHandlers.__name__ or not callable(
                getattr(RuntimeApiHandlers, method, None)):
            raise RuntimeError(f"unresolvable API handler export: {symbol}")
    return exports
