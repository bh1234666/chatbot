"""Production AgentRuntime composition over owner-backed typed ports."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping
import uuid
from itertools import count

from src.application.agent_runtime import (
    ContinuationCoordinator, DynamicToolLoop, HelperCoordinator,
    MailboxCoordinator, TieredCompletionEvaluator,
)
from src.domain.agent_runtime import (
    AgentTask, Budget, CompletionLevel, ContextLane, ContinuationCheckpoint,
    EffectOutcome, HelperAssignment, PersistentGoal, RuntimeExecutionResult,
    RuntimeMode, StartAgentRuntimeCommand, TaskState, WakeCondition,
    canonical_hash, canonical_json, utc_now,
)
from src.domain.agent_runtime.errors import ContractMismatch, ResourceLimit

from .bindings import OwnerBackedRuntimePorts, ProductionReadinessGate, RuntimeReadiness


class ProductionAgentRuntimeCoordinator:
    """Reachable production loop with no capability-name or format branch."""

    def __init__(self, ports: OwnerBackedRuntimePorts, *, max_model_turns: int | None = None,
                 max_helpers: int = 8) -> None:
        if max_model_turns is not None and max_model_turns < 1:
            raise ResourceLimit("model loop bound is invalid")
        self.ports = ports
        self.max_model_turns = max_model_turns
        self.readiness_gate = ProductionReadinessGate()
        self.readiness_gate.require_ready(ports)
        self.tool_loop = DynamicToolLoop(
            catalog=ports.catalog_port, model=ports.model_port,
            authority=ports.authority_port, resources=ports.resource_port,
            effects=ports.effect_port, graph=ports.work_graph_port,
            progress=ports.progress_port)
        self.mailbox = MailboxCoordinator(ports.mailbox_port, ports.task_port)
        self.continuation = ContinuationCoordinator(
            tasks=ports.task_port, goals=ports.goal_port,
            continuation=ports.continuation_port,
            authority=ports.authority_port, resources=ports.resource_port)
        self.helpers = HelperCoordinator(ports.helper_port, ports.resource_port,
                                         max_parallel=max_helpers)
        self.completion = TieredCompletionEvaluator()

    def readiness(self) -> RuntimeReadiness:
        return self.readiness_gate.evaluate(self.ports)

    def start(self, command: StartAgentRuntimeCommand) -> RuntimeExecutionResult:
        self.readiness_gate.require_ready(self.ports)
        native = getattr(self, 'native_execution', None)
        if native is not None:
            return native.start(command)
        if command.admission is not None:
            replay = self.ports.dialogue_turn_port.accept_start(command)
            if replay is not None:
                return replay
        else:
            self.ports.dialogue_turn_port.accept_turn(command.dialogue_turn)
            if command.effective_mode is RuntimeMode.GOAL:
                assert command.persistent_goal is not None
                self.ports.goal_port.accept_goal(command.persistent_goal)
            self.ports.task_port.accept_task(command.task)
        task = command.task
        try:
            task = self.ports.task_port.claim_task(command.task.task_id, command.task.version)
            task = self._ensure_running(task)
            self._admit_turn_lane(command, task)
            result = self._run(command, task)
        except Exception as exc:
            if command.admission is not None:
                from src.domain.agent_runtime.errors import StaleFence
                try:
                    self.ports.task_port.finish_start(task.task_id, task.activation_epoch,
                        None, error=type(exc).__name__)
                except StaleFence:
                    pass  # A newer owner/cancellation must not be overwritten.
            raise
        if command.admission is not None:
            self.ports.task_port.finish_start(task.task_id, task.activation_epoch, result)
        return result

    def _ensure_running(self, task: AgentTask) -> AgentTask:
        if task.state is TaskState.CLAIMED:
            return self.ports.task_port.transition_task(task.task_id, task.version,
                                                        TaskState.RUNNING.value)
        if task.state is not TaskState.RUNNING:
            raise ContractMismatch("claimed task did not become runnable")
        return task

    def _admit_turn_lane(self, command: StartAgentRuntimeCommand, task: AgentTask) -> None:
        turn = command.dialogue_turn
        content = ({"message_ref": turn.message_ref, "attachment_refs": turn.attachment_refs,
                    **({"objective": command.admission.objective} if command.admission is not None else {})},)
        # UTF-8 bytes upper-bound token consumption; the owner rejects an input
        # that cannot fit rather than silently dropping the admitted objective.
        token_budget = max(2048, len(canonical_json(content).encode("utf-8")))
        self.ports.mixer_port.admit_lane(ContextLane(
            lane_id=f"turn:{turn.turn_id}", deployment_id=command.task.deployment_id,
            owner_scope=command.task.owner_scope, task_id=command.task.task_id,
            goal_revision=command.task.goal_revision,
            activation_epoch=task.activation_epoch, kind="conversation",
            source_refs=(turn.message_ref,) + turn.attachment_refs,
            trust="untrusted", authority="none", sensitivity="protected_ref",
            freshness="current", token_budget=token_budget, ordering=0,
            disclosure="model", fingerprint=canonical_hash({
                "turn_id": turn.turn_id, "message_ref": turn.message_ref,
                "attachment_refs": turn.attachment_refs, "content": content}),
            content=content,
        ))

    def _run(self, command: StartAgentRuntimeCommand,
             initial_task: AgentTask) -> RuntimeExecutionResult:
        task = initial_task
        goal = command.persistent_goal
        observations = ()
        observation_refs: list[str] = []
        helper_refs: list[str] = []
        last_plan_ref: str | None = None
        ceilings = [value for value in (self.max_model_turns, task.budget.max_model_turns) if value is not None]
        max_turns = min(ceilings) if ceilings else None
        for turn_index in (range(max_turns) if max_turns is not None else count()):
            task = self.ports.task_port.read_task(task.task_id) or task
            self._apply_current_mailbox(task)
            task = self.ports.task_port.read_task(task.task_id) or task
            view = self.ports.catalog_port.build_capability_view(task)
            snapshot = self.ports.mixer_port.mix_snapshot(task, goal, view)
            result, current = self.tool_loop.run_turn(
                task=task, goal=goal, context=snapshot,
                prior_observations=observations)
            observations = current
            for item in current:
                observation_refs.append(item.observation_id)
                self._admit_observation(task, item, turn_index)
            if result.plan_delta is not None:
                last_plan_ref = result.plan_delta.proposal_id
            if result.helper_proposals:
                assignments = self._helper_assignments(task, result.helper_proposals)
                integrated = self.helpers.run_independent(task, assignments)
                helper_refs.extend(integrated)
                self._admit_helper_refs(task, integrated, turn_index)
            if any(item.outcome is EffectOutcome.UNKNOWN for item in current):
                return RuntimeExecutionResult(
                    task_id=task.task_id, mode=command.effective_mode,
                    state=TaskState.UNKNOWN.value, response_ref=None,
                    checkpoint_ref=task.checkpoint_ref, completion_level=None,
                    model_turn_count=turn_index + 1,
                    tool_observation_refs=tuple(observation_refs),
                    helper_handoff_refs=tuple(helper_refs),
                    plan_proposal_ref=last_plan_ref,
                    reasons=("material effect outcome is UNKNOWN",))
            if result.wait_request is not None:
                checkpoint_ref = self._wait(task, snapshot.snapshot_id,
                                            last_plan_ref, result.wait_request,
                                            observation_refs)
                return RuntimeExecutionResult(
                    task_id=task.task_id, mode=command.effective_mode,
                    state="WAITING", response_ref=result.text_candidate_ref,
                    checkpoint_ref=checkpoint_ref,
                    completion_level=CompletionLevel.TASK_PARTIAL,
                    model_turn_count=turn_index + 1,
                    tool_observation_refs=tuple(observation_refs),
                    helper_handoff_refs=tuple(helper_refs),
                    plan_proposal_ref=last_plan_ref)
            if command.effective_mode is RuntimeMode.DIRECT and not current:
                assessed = self.completion.assess(
                    CompletionLevel.TURN_COMPLETE, task=task, goal=None,
                    evaluations=(), response_ref=result.text_candidate_ref)
                if assessed.satisfied:
                    return RuntimeExecutionResult(
                        task_id=task.task_id, mode=RuntimeMode.DIRECT,
                        state=CompletionLevel.TURN_COMPLETE.value,
                        response_ref=result.text_candidate_ref, checkpoint_ref=None,
                        completion_level=CompletionLevel.TURN_COMPLETE,
                        model_turn_count=turn_index + 1,
                        tool_observation_refs=tuple(observation_refs),
                        helper_handoff_refs=tuple(helper_refs),
                        plan_proposal_ref=last_plan_ref)
            if result.completion_proposal is not None:
                completed = self._evaluate_completion(command, task, goal,
                                                      result.text_candidate_ref,
                                                      observation_refs,
                                                      helper_refs,
                                                      turn_index + 1,
                                                      last_plan_ref)
                if completed is not None:
                    return completed
        return RuntimeExecutionResult(
            task_id=task.task_id, mode=command.effective_mode,
            state=TaskState.REPAIR_PENDING.value, response_ref=None,
            checkpoint_ref=task.checkpoint_ref, completion_level=None,
            model_turn_count=max_turns,
            tool_observation_refs=tuple(observation_refs),
            helper_handoff_refs=tuple(helper_refs),
            plan_proposal_ref=last_plan_ref,
            reasons=("bounded model loop exhausted without completion",))

    def _apply_current_mailbox(self, task: AgentTask) -> None:
        pending = self.ports.mailbox_port.read_after(task.task_id,
                                                     task.mailbox_watermark)
        if pending:
            self.mailbox.apply(task.task_id, pending[-1].queue_sequence)

    def _admit_observation(self, task: AgentTask, observation: Any,
                           turn_index: int) -> None:
        self.ports.mixer_port.admit_lane(ContextLane(
            lane_id=f"tool:{observation.observation_id}",
            deployment_id=task.deployment_id, owner_scope=task.owner_scope,
            task_id=task.task_id, goal_revision=task.goal_revision,
            activation_epoch=task.activation_epoch, kind="tool_observation",
            source_refs=(observation.observation_id,) + observation.evidence_refs,
            trust="typed_observation", authority="none", sensitivity="public_ref",
            freshness="current", token_budget=1024, ordering=turn_index,
            disclosure="model", fingerprint=canonical_hash(observation),
            content=({"outcome": observation.outcome.value,
                      "output_refs": observation.output_refs,
                      "evidence_refs": observation.evidence_refs,
                      "error": observation.error},),
        ))

    def _helper_assignments(self, task: AgentTask,
                            proposals: tuple[Mapping[str, Any], ...]) -> tuple[HelperAssignment, ...]:
        consumed = self.ports.resource_port.read_consumed(task.task_id)
        remaining = task.budget.remaining(consumed)
        count = len(proposals)
        if remaining.max_helpers is not None and count > remaining.max_helpers:
            raise ResourceLimit("helper proposals exceed cumulative remaining budget")
        assignments: list[HelperAssignment] = []
        for index, value in enumerate(proposals):
            requested = frozenset(value.get("capability_ceiling", ()))
            assignments.append(HelperAssignment(
                helper_id=str(value.get("helper_id") or f"helper-{uuid.uuid4().hex}"),
                parent_task_id=task.task_id,
                node_id=str(value.get("node_id") or f"helper-node-{index}"),
                contract_slice=dict(value.get("contract_slice", {})),
                context_refs=tuple(value.get("context_refs", ())),
                capability_ceiling=requested,
                budget_slice=Budget(
                    None if remaining.max_model_turns is None else remaining.max_model_turns // max(1, count),
                    None if remaining.max_tool_calls is None else remaining.max_tool_calls // max(1, count), 0,
                    None if remaining.max_cost_units is None else remaining.max_cost_units // max(1, count)),
                state="ASSIGNED", version=1,
                activation_epoch=task.activation_epoch))
        return tuple(assignments)

    def _admit_helper_refs(self, task: AgentTask, refs: tuple[str, ...],
                           turn_index: int) -> None:
        for ref in refs:
            self.ports.mixer_port.admit_lane(ContextLane(
                lane_id=f"helper:{ref}", deployment_id=task.deployment_id,
                owner_scope=task.owner_scope, task_id=task.task_id,
                goal_revision=task.goal_revision,
                activation_epoch=task.activation_epoch, kind="helper_handoff",
                source_refs=(ref,), trust="validated_handoff", authority="none",
                sensitivity="public_ref", freshness="current", token_budget=512,
                ordering=turn_index, disclosure="model",
                fingerprint=canonical_hash({"task_id": task.task_id, "ref": ref}),
                content=({"handoff_ref": ref},)))

    def _wait(self, task: AgentTask, snapshot_ref: str, plan_ref: str | None,
              request: Mapping[str, Any], observation_refs: list[str]) -> str:
        required = {"kind", "selector", "expires_at"}
        if type(request) is not dict or set(request) != required:
            raise ContractMismatch("wait request is not a closed typed value")
        selector = request["selector"]
        wake_id = f"wake-{uuid.uuid4().hex}"
        wake = WakeCondition(
            wake_id=wake_id, task_id=task.task_id, kind=str(request["kind"]),
            selector=selector, match_hash=canonical_hash(selector), once=True,
            expires_at=request["expires_at"], registered_epoch=task.activation_epoch)
        graph = (self.ports.work_graph_port.read_graph(task.graph_id)
                 if task.graph_id else None)
        consumed = self.ports.resource_port.read_consumed(task.task_id)
        checkpoint = ContinuationCheckpoint(
            checkpoint_id=f"checkpoint-{uuid.uuid4().hex}", task_id=task.task_id,
            goal_revision=task.goal_revision,
            graph_version=(graph.version if graph is not None else 0), node_id=None,
            activation_epoch=task.activation_epoch, lease_epoch=task.lease_epoch,
            fencing_token=task.fencing_token,
            mailbox_watermark=self.ports.mailbox_port.mailbox_watermark(task.task_id),
            context_snapshot_ref=snapshot_ref,
            agent_work_plan_proposal_ref=plan_ref,
            completed_work_refs=tuple(observation_refs), pending_effect_refs=(),
            evaluation_refs=(), remaining_budget=task.budget.remaining(consumed),
            wake_condition_ref=wake_id)
        self.continuation.wait(task, checkpoint, wake)
        return checkpoint.checkpoint_id

    def _evaluate_completion(self, command: StartAgentRuntimeCommand,
                             task: AgentTask, goal: PersistentGoal | None,
                             response_ref: str | None,
                             observation_refs: list[str], helper_refs: list[str],
                             model_turn_count: int,
                             plan_ref: str | None) -> RuntimeExecutionResult | None:
        graph = (self.ports.work_graph_port.read_graph(task.graph_id)
                 if task.graph_id else None)
        graph_version = graph.version if graph is not None else 0
        evaluations = tuple(self.ports.evaluator_port.evaluate(
            criterion, tuple(observation_refs) + tuple(helper_refs), graph_version)
            for criterion in command.criteria)
        if goal is not None and goal.revision != task.goal_revision:
            raise ContractMismatch("completion Goal revision is stale")
        self.completion.validate_current_evaluations(
            task=task, criteria=command.criteria, evaluations=evaluations,
            graph_version=graph_version)
        if not evaluations or any(item.result != "SATISFIED" for item in evaluations):
            return None
        scope = "GOAL" if command.effective_mode is RuntimeMode.GOAL else "TASK"
        evidence = self.ports.evidence_port.completion_evidence(task, evaluations)
        if (evidence.task_id != task.task_id or
                evidence.goal_revision != task.goal_revision or
                evidence.graph_version != graph_version or
                tuple(item.evaluation_id for item in evaluations)
                != evidence.criterion_evidence_refs):
            raise ContractMismatch("completion evidence does not bind current task/evaluations")
        proof = self.ports.evaluator_port.build_completion_proof(
            scope=scope, task=task, goal=goal, evaluations=evaluations,
            settled_node_refs=evidence.settled_node_refs,
            effect_receipt_refs=evidence.effect_receipt_refs)
        expected_proof = (task.task_id, task.goal_revision, evidence.graph_version,
                          evidence.criterion_evidence_refs,
                          evidence.settled_node_refs, evidence.effect_receipt_refs,
                          evidence.resource_closure_refs,
                          evidence.output_validation_ref, evidence.delivery_ref,
                          evidence.authority_snapshot_ref,
                          evidence.budget_snapshot_ref)
        actual_proof = (proof.task_id, proof.goal_revision, proof.graph_version,
                        proof.criterion_evaluation_refs, proof.settled_node_refs,
                        proof.effect_receipt_refs, proof.resource_closure_refs,
                        proof.output_validation_ref, proof.delivery_ref,
                        proof.authority_snapshot_ref, proof.budget_snapshot_ref)
        if actual_proof != expected_proof:
            raise ContractMismatch("CompletionProof substituted authoritative facts")
        level = (CompletionLevel.GOAL_COMPLETE if scope == "GOAL"
                 else CompletionLevel.TASK_COMPLETE)
        assessed = self.completion.assess(
            level, task=task, goal=goal, evaluations=evaluations,
            settled_nodes=evidence.settled_node_refs,
            effect_outcomes=evidence.effect_outcomes,
            resource_closed=bool(evidence.resource_closure_refs),
            output_validated=bool(evidence.output_validation_ref),
            response_ref=response_ref, human_acceptance=(scope != "GOAL" or
                                                         not command.human_acceptance_required
                                                         or bool(command.human_acceptance_ref)),
            proof=proof)
        if not assessed.satisfied:
            return None
        self.ports.task_port.attach_completion_proof(task.task_id, task.version, proof)
        if scope == "GOAL" and goal is not None:
            self.ports.goal_port.transition_goal(goal.goal_id, goal.revision, "COMPLETED")
        return RuntimeExecutionResult(
            task_id=task.task_id, mode=command.effective_mode, state=level.value,
            response_ref=response_ref, checkpoint_ref=None, completion_level=level,
            model_turn_count=model_turn_count,
            tool_observation_refs=tuple(observation_refs),
            helper_handoff_refs=tuple(helper_refs), plan_proposal_ref=plan_ref)


class ProductionRuntimeApiHandlers:
    """Typed A2 handler export; route registration remains D2-owned."""

    def __init__(self, coordinator: ProductionAgentRuntimeCoordinator) -> None:
        self.coordinator = coordinator

    def api_260_create_task(self,
                            command: StartAgentRuntimeCommand) -> RuntimeExecutionResult:
        return self.coordinator.start(command)
