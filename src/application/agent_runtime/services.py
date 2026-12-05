"""V5-A orchestration services over typed owner ports only."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import uuid
from typing import Iterable, Mapping, Any

from src.domain.agent_runtime import (
    AgentTask, AgentWorkPlanProposal, BudgetUsage, CapabilityView, CompletionAssessment,
    CompletionLevel, ContextLane, ContextSnapshot, ContinuationCheckpoint,
    ContinuationResumeClaim,
    CriterionSpec, EffectOutcome, EvaluationResult, HelperAssignment,
    HelperHandoff, PersistentGoal, TaskMailboxItem, ToolCallIntent,
    ReconcileUnknownEffectCommand, ToolCallProposal, ToolObservation,
    UnknownEffectBlocked, WakeCondition,
    canonical_hash, utc_now,
)
from src.domain.agent_runtime.errors import ContractMismatch, PolicyDenied, ResourceLimit

from .ports import (
    AuthorityPort, CapabilityCatalogPort, ContextMixerPort, ContinuationPort,
    EffectPort, EvaluatorPort, GoalPort, HelperPort, ModelTurnPort,
    PlannerPort, ProgressPort, ResourceBudgetPort, TaskMailboxPort, TaskPort,
    WorkGraphPort,
)


LANE_PRECEDENCE = {
    "system_policy": 0, "goal_contract": 1, "task_contract": 2,
    "milestone": 3, "conversation": 4, "mailbox": 4, "work": 5,
    "tool_observation": 6, "helper_handoff": 6,
    "retrieved_untrusted": 7, "external_untrusted": 7,
    "human_input": 4,
}


class DeterministicContextMixer:
    """Pure bounded mixer suitable for a CMP-01 port implementation."""

    def __init__(self, *, deployment_id: str, owner_scope: str,
                 policy_version: str = "v5.0.1", max_tokens: int = 16_000,
                 require_complete_kinds: tuple[str, ...] = ()) -> None:
        if not deployment_id or not owner_scope:
            raise ContractMismatch("context mixer requires exact deployment and owner")
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope
        self.policy_version = policy_version
        self.max_tokens = max_tokens
        self.require_complete_kinds = require_complete_kinds
        self._lanes: dict[tuple[str, str, str, str], ContextLane] = {}
        self._snapshots: dict[str, ContextSnapshot] = {}

    def admit_lane(self, lane: ContextLane) -> None:
        if lane.kind not in LANE_PRECEDENCE:
            raise ContractMismatch("unknown context lane kind")
        if lane.deployment_id != self.deployment_id or lane.owner_scope != self.owner_scope:
            raise ContractMismatch("context lane owner scope differs")
        key = (lane.deployment_id, lane.owner_scope, lane.task_id, lane.lane_id)
        aliases = [value for candidate, value in self._lanes.items()
                   if candidate[-1] == lane.lane_id and candidate != key]
        if aliases:
            raise ContractMismatch("context lane identity collides across task scope")
        existing = self._lanes.get(key)
        if existing is not None and existing != lane:
            raise ContractMismatch("context lane immutable identity conflict")
        self._lanes[key] = lane

    def revoke_lane(self, lane_id: str) -> None:
        matches = [key for key in self._lanes if key[-1] == lane_id]
        if len(matches) > 1:
            raise ContractMismatch("context lane revoke is scope-ambiguous")
        if matches:
            self._lanes.pop(matches[0])

    def mix_snapshot(self, task: AgentTask, goal: PersistentGoal | None,
                     capability_view: CapabilityView) -> ContextSnapshot:
        if (task.deployment_id != self.deployment_id or
                task.owner_scope != self.owner_scope):
            raise ContractMismatch("context task owner scope differs")
        if capability_view.task_id != task.task_id or capability_view.goal_revision != task.goal_revision:
            raise ContractMismatch("context capability view is stale")
        ordered = sorted((lane for lane in self._lanes.values()
                          if lane.deployment_id == self.deployment_id
                          and lane.owner_scope == self.owner_scope
                          and lane.task_id == task.task_id
                          and lane.goal_revision == task.goal_revision
                          and lane.activation_epoch == task.activation_epoch),
                         key=lambda lane: (LANE_PRECEDENCE[lane.kind], lane.ordering, lane.lane_id))
        manifest: list[Mapping[str, Any]] = []
        used = 0
        truncated = False
        for lane in ordered:
            allowance = min(lane.token_budget, self.max_tokens - used)
            if lane.kind in self.require_complete_kinds and allowance < lane.token_budget:
                raise ResourceLimit("required context lane cannot be represented in the context budget")
            if allowance <= 0:
                truncated = True
                # Later required lanes still need their budget check. An empty
                # optional lane must not hide the actual conversation either.
                continue
            manifest.append({"lane_id": lane.lane_id, "kind": lane.kind,
                             "source_refs": lane.source_refs, "trust": lane.trust,
                             "authority": lane.authority, "token_budget": allowance,
                             "fingerprint": lane.fingerprint,
                             "content": lane.content})
            used += allowance
            truncated = truncated or allowance < lane.token_budget
        preimage = {"deployment_id": self.deployment_id,
                    "owner_scope": self.owner_scope,
                    "task_id": task.task_id, "goal_revision": task.goal_revision,
                    "activation_epoch": task.activation_epoch,
                    "capability_view": capability_view.fingerprint,
                    "mailbox_watermark": task.mailbox_watermark,
                    "policy": self.policy_version, "manifest": manifest,
                    "truncated": truncated}
        fingerprint = canonical_hash(preimage)
        snapshot = ContextSnapshot(
            snapshot_id=f"ctx-{fingerprint[:24]}", deployment_id=self.deployment_id,
            owner_scope=self.owner_scope, task_id=task.task_id,
            goal_revision=task.goal_revision, activation_epoch=task.activation_epoch,
            lane_refs=tuple(item["lane_id"] for item in manifest),
            mixer_policy_version=self.policy_version, token_count=used,
            truncated=truncated, fingerprint=fingerprint, created_at=utc_now(),
            safe_manifest=tuple(manifest),
        )
        self._snapshots[snapshot.snapshot_id] = snapshot
        return snapshot

    def read_safe_manifest(self, snapshot_id: str) -> tuple[Mapping[str, Any], ...]:
        return self._snapshots[snapshot_id].safe_manifest


class GoalCoordinator:
    def __init__(self, goals: GoalPort, tasks: TaskPort) -> None:
        self.goals = goals
        self.tasks = tasks

    def create(self, goal: PersistentGoal) -> PersistentGoal:
        return self.goals.accept_goal(goal)

    def revise(self, goal_id: str, revised: PersistentGoal) -> PersistentGoal:
        current = self.goals.read_goal(goal_id)
        if current is None or revised.goal_id != goal_id or revised.revision != current.revision + 1:
            raise ContractMismatch("goal revision must be immutable and monotonic")
        return self.goals.revise_goal(current.revision, revised)


class MailboxCoordinator:
    def __init__(self, mailbox: TaskMailboxPort, tasks: TaskPort) -> None:
        self.mailbox = mailbox
        self.tasks = tasks

    def append(self, item: TaskMailboxItem) -> TaskMailboxItem:
        return self.mailbox.append(item)

    def apply(self, task_id: str, through_sequence: int) -> tuple[TaskMailboxItem, ...]:
        task = self.tasks.read_task(task_id)
        if task is None:
            raise ContractMismatch("task not found")
        pending = self.mailbox.read_after(task_id, task.mailbox_watermark)
        for item in pending:
            if item.queue_sequence <= through_sequence:
                item.assert_applicable_to(task)
        return self.mailbox.apply_through(
            task_id, goal_revision=task.goal_revision, task_revision=task.version,
            activation_epoch=task.activation_epoch, lease_epoch=task.lease_epoch,
            fencing_token=task.fencing_token, queue_sequence=through_sequence,
        )


class DynamicToolLoop:
    """One bounded observation-driven loop.

    The model may choose zero, one, or multiple authorized capabilities and may
    supply an optional progressive plan delta. No capability-name routing exists.
    """

    def __init__(self, *, catalog: CapabilityCatalogPort, model: ModelTurnPort,
                 authority: AuthorityPort, resources: ResourceBudgetPort,
                 effects: EffectPort, graph: WorkGraphPort | None = None,
                 progress: ProgressPort | None = None) -> None:
        self.catalog = catalog
        self.model = model
        self.authority = authority
        self.resources = resources
        self.effects = effects
        self.graph = graph
        self.progress = progress

    def run_turn(self, *, task: AgentTask, goal: PersistentGoal | None,
                 context: ContextSnapshot,
                 prior_observations: tuple[ToolObservation, ...] = ()) -> tuple[Any, tuple[ToolObservation, ...]]:
        prior_usage = self.resources.read_consumed(task.task_id)
        requested_usage = prior_usage.plus(BudgetUsage(model_turns=1))
        if not task.budget.contains(requested_usage):
            raise ResourceLimit("model turns exceed cumulative task budget")
        usage = self.resources.consume(task, BudgetUsage(model_turns=1))
        if usage != requested_usage or not task.budget.contains(usage):
            raise ResourceLimit("model turn did not reserve cumulative task budget")
        view = self.catalog.build_capability_view(task)
        result = self.model.dispatch_model_turn(task=task, goal=goal, context=context,
                                                capability_view=view,
                                                observations=prior_observations)
        if result.tool_calls:
            requested_usage = usage.plus(BudgetUsage(tool_calls=len(result.tool_calls)))
            if not task.budget.contains(requested_usage):
                raise ResourceLimit("tool calls exceed cumulative task budget")
            usage = self.resources.consume(task, BudgetUsage(tool_calls=len(result.tool_calls)))
            if usage != requested_usage or not task.budget.contains(usage):
                raise ResourceLimit("tool calls exceed cumulative task budget")
        effect_keys = tuple(item.business_effect_key for item in result.tool_calls
                            if item.business_effect_key is not None)
        if len(effect_keys) != len(set(effect_keys)):
            raise ContractMismatch("one execution batch cannot duplicate a business effect key")
        if task.graph_id and result.tool_calls and self.graph is not None:
            if any(item.node_id is None for item in result.tool_calls):
                raise ContractMismatch("owned WorkGraph execution requires exact node identities")
            policies = {(item.join_policy, item.failure_policy) for item in result.tool_calls}
            if len(policies) != 1:
                raise ContractMismatch("execution batch join/failure policy differs")
            join_policy, failure_policy = next(iter(policies))
            self.graph.validate_ready_execution(
                task.graph_id, tuple(item.node_id for item in result.tool_calls if item.node_id),
                join_policy, failure_policy)
        if result.plan_delta is not None:
            self._accept_optional_plan(task, result.plan_delta)
        observations = tuple(self._execute_proposal(task, view, proposal)
                             for proposal in result.tool_calls)
        if any(item.outcome is EffectOutcome.UNKNOWN for item in observations):
            if self.progress is not None:
                self.progress.append_progress_fact(task.task_id, task.activation_epoch,
                                                   "UNKNOWN", {"blocked": True})
        return result, observations

    def _accept_optional_plan(self, task: AgentTask,
                              proposal: AgentWorkPlanProposal) -> None:
        if proposal.task_id != task.task_id or proposal.goal_revision != task.goal_revision:
            raise ContractMismatch("plan proposal is stale")
        self.authority.authorize_plan_delta(task, proposal)
        if proposal.node_proposals and self.graph is not None:
            self.graph.validate_and_commit(proposal)

    def _execute_proposal(self, task: AgentTask, view: CapabilityView,
                          proposal: ToolCallProposal) -> ToolObservation:
        intent_id = f"intent-{proposal.tool_call_id}"
        attempt_id = f"attempt-{task.activation_epoch}-{proposal.tool_call_id}"
        committed = False
        try:
            if (proposal.capability_id in getattr(view, "unavailable_capabilities", ())
                    and utc_now() < view.expires_at):
                # Only the owner catalog can mark an authorized name unavailable.
                # Unknown names still follow the original exact descriptor check.
                return ToolObservation(
                    observation_id=f"obs-{uuid.uuid4().hex}", intent_id=intent_id,
                    attempt_id=attempt_id, outcome=EffectOutcome.REJECTED,
                    output_refs=(), evidence_refs=(), usage={}, receipt_hash=None,
                    error={"code": "TOOL_UNAVAILABLE_THIS_TURN", "category": "availability",
                        "retryable": True, "message": "Authorized tool is unavailable this turn",
                        "details": {"canonical_tool_id": proposal.capability_id,
                            "reason": "owner_capability_view_unavailable", "dispatch_started": False,
                            "side_effect_state": "NOT_DISPATCHED",
                            "repair_action": "choose_an_enabled_tool_or_reassess_current_task_state"}})
            descriptor = view.descriptor(proposal.capability_id,
                                         proposal.descriptor_version)
            input_hash = canonical_hash(proposal.arguments)
            if proposal.business_effect_key is not None:
                if self.graph is None or task.graph_id is None or proposal.node_id is None:
                    raise ContractMismatch("business effect key requires owned WorkGraph node")
                self.graph.reserve_effect_key(task.graph_id, proposal.node_id,
                                              proposal.business_effect_key,
                                              task.fencing_token)
            authority_ref = self.authority.authorize_effect(task, descriptor, input_hash)
            deadline = task.deadline or datetime.max.replace(tzinfo=timezone.utc)
            grant_ref, lease_ref = self.resources.reserve_effect(
                task, descriptor, authority_ref, deadline)
            intent = ToolCallIntent(
                intent_id=intent_id, task_id=task.task_id, node_id=proposal.node_id,
                attempt_id=attempt_id, capability_id=descriptor.capability_id,
                descriptor_version=descriptor.version, canonical_input_hash=input_hash,
                authority_snapshot_ref=authority_ref, grant_ref=grant_ref,
                lease_ref=lease_ref, fencing_token=task.fencing_token,
                deadline=deadline, effect_class=descriptor.effect_class,
                idempotency_key=f"{task.task_id}:{attempt_id}:{input_hash}",
            )
            committed = self.effects.commit_intent(intent)
            committed = True
            observation = self.effects.dispatch(intent, proposal.arguments)
            if observation.intent_id != intent_id or observation.attempt_id != attempt_id:
                raise ContractMismatch("effect returned an observation for another attempt")
            return observation
        except Exception as error:
            # Every proposal receives one normalized result, including rejection.
            diagnostic = {"code": type(error).__name__, "message": str(error)[:300]}
            if (not committed and getattr(error, "code", None) == "TOOL_UNAVAILABLE_THIS_TURN"
                    and isinstance(getattr(error, "details", None), Mapping)
                    and error.details.get("dispatch_started") is False
                    and error.details.get("side_effect_state") == "NOT_DISPATCHED"):
                diagnostic.update(code=error.code, category="availability", retryable=True,
                                  details=dict(error.details))
            return ToolObservation(
                observation_id=f"obs-{uuid.uuid4().hex}", intent_id=intent_id,
                attempt_id=attempt_id,
                outcome=(EffectOutcome.UNKNOWN if committed else EffectOutcome.REJECTED),
                output_refs=(), evidence_refs=(), usage={},
                error=diagnostic,
                receipt_hash=None,
            )

    def reconcile(self, command: ReconcileUnknownEffectCommand) -> ToolObservation:
        result = self.effects.reconcile_unknown(command)
        if result.intent_id != command.intent_id:
            raise ContractMismatch("reconciliation returned another intent identity")
        if result.outcome not in {EffectOutcome.APPLIED,
                                  EffectOutcome.CONFIRMED_NOT_APPLIED,
                                  EffectOutcome.UNKNOWN}:
            raise ContractMismatch("invalid reconciliation outcome")
        return result


class ContinuationCoordinator:
    def __init__(self, *, tasks: TaskPort, goals: GoalPort,
                 continuation: ContinuationPort, authority: AuthorityPort,
                 resources: ResourceBudgetPort) -> None:
        self.tasks = tasks
        self.goals = goals
        self.continuation = continuation
        self.authority = authority
        self.resources = resources

    def wait(self, task: AgentTask, checkpoint: ContinuationCheckpoint,
             wake: WakeCondition) -> str:
        task.assert_fence(goal_revision=checkpoint.goal_revision,
                          task_revision=task.version,
                          activation_epoch=checkpoint.activation_epoch,
                          lease_epoch=checkpoint.lease_epoch,
                          fencing_token=checkpoint.fencing_token)
        if checkpoint.task_id != task.task_id or wake.task_id != task.task_id:
            raise ContractMismatch("continuation identity mismatch")
        if checkpoint.wake_condition_ref != wake.wake_id:
            raise ContractMismatch("checkpoint must bind its wake")
        self.authority.revalidate_continuation(task, checkpoint)
        return self.continuation.commit_checkpoint_and_wait(checkpoint, wake)

    def resume_after_wake(self, claim: ContinuationResumeClaim) -> AgentTask:
        task = self.tasks.read_task(claim.task_id)
        if task is None:
            raise ContractMismatch("task not found")
        checkpoint = self.continuation.read_checkpoint(claim.checkpoint_id)
        if checkpoint is None or checkpoint.checkpoint_hash != claim.checkpoint_hash:
            raise ContractMismatch("current checkpoint identity or hash differs")
        if claim.wake_id != checkpoint.wake_condition_ref:
            raise ContractMismatch("resume wake does not match checkpoint wake")
        if task.checkpoint_ref != checkpoint.checkpoint_id:
            raise ContractMismatch("task no longer binds the claimed checkpoint")
        task.assert_fence(goal_revision=claim.goal_revision,
                          task_revision=claim.task_revision,
                          activation_epoch=claim.prior_activation_epoch,
                          lease_epoch=claim.lease_epoch,
                          fencing_token=claim.fencing_token)
        if (checkpoint.task_id != task.task_id or
                checkpoint.goal_revision != task.goal_revision or
                checkpoint.graph_version != claim.graph_version or
                checkpoint.agent_work_plan_proposal_ref != claim.plan_ref or
                checkpoint.activation_epoch != claim.prior_activation_epoch or
                checkpoint.lease_epoch != claim.lease_epoch or
                checkpoint.fencing_token != claim.fencing_token):
            raise ContractMismatch("checkpoint task, Goal, plan, activation, lease or fence is stale")
        if task.goal_id is not None:
            goal = self.goals.read_goal(task.goal_id)
            if goal is None or goal.revision != claim.goal_revision:
                raise ContractMismatch("current Goal revision differs")
        facts = self.continuation.restart_facts(task.task_id, checkpoint.checkpoint_id)
        required = {"graph_version", "plan_ref", "lease_epoch", "fencing_token",
                    "authority_snapshot_ref", "retry_state_hash", "pending_unknown_refs"}
        if type(facts) is not dict or set(facts) != required:
            raise ContractMismatch("restart facts are not closed")
        expected = (claim.graph_version, claim.plan_ref,
                    checkpoint.lease_epoch, checkpoint.fencing_token,
                    claim.authority_snapshot_ref, claim.retry_state_hash,
                    claim.pending_unknown_refs)
        actual = (facts["graph_version"], facts["plan_ref"], facts["lease_epoch"],
                  facts["fencing_token"], facts["authority_snapshot_ref"],
                  facts["retry_state_hash"], tuple(facts["pending_unknown_refs"]))
        if actual != expected:
            raise ContractMismatch("restart graph, plan, retry, lease or fence differs")
        consumed = self.resources.read_consumed(task.task_id)
        if (task.budget.remaining(consumed) != claim.remaining_budget or
                checkpoint.remaining_budget != claim.remaining_budget):
            raise ResourceLimit("remaining cumulative budget differs")
        authority_ref = self.authority.revalidate_continuation(task, checkpoint)
        if authority_ref != claim.authority_snapshot_ref:
            raise PolicyDenied("continuation authority changed")
        if not self.continuation.satisfy_wake(claim.wake_id, claim.fact_ref):
            raise ContractMismatch("wake did not match")
        return self.continuation.claim_runnable(claim)


class HelperCoordinator:
    def __init__(self, port: HelperPort, resources: ResourceBudgetPort,
                 *, max_parallel: int) -> None:
        if max_parallel < 1 or max_parallel > 32:
            raise ResourceLimit("helper parallelism must be bounded")
        self.port = port
        self.resources = resources
        self.max_parallel = max_parallel

    def run_independent(self, task: AgentTask,
                        assignments: tuple[HelperAssignment, ...]) -> tuple[str, ...]:
        if len(assignments) > min(self.max_parallel, task.budget.max_helpers
                                 if task.budget.max_helpers is not None else self.max_parallel):
            raise ResourceLimit("helper proposal exceeds concurrency budget")
        prior_usage = self.resources.read_consumed(task.task_id)
        requested_usage = prior_usage.plus(BudgetUsage(helpers=len(assignments)))
        if not task.budget.contains(requested_usage):
            raise ResourceLimit("helpers exceed cumulative task budget")
        usage = self.resources.consume(task, BudgetUsage(helpers=len(assignments)))
        if usage != requested_usage or not task.budget.contains(usage):
            raise ResourceLimit("helpers exceed cumulative task budget")
        claimed: list[HelperAssignment] = []
        for assignment in assignments:
            if assignment.parent_task_id != task.task_id:
                raise ContractMismatch("helper parent mismatch")
            if not assignment.capability_ceiling <= task.capability_ceiling:
                raise PolicyDenied("helper capability ceiling exceeds parent")
            assigned = self.port.assign_helper(assignment)
            owner_claim = self.port.claim_helper(assigned.helper_id, assigned.version)
            if (owner_claim.helper_id != assigned.helper_id or
                    owner_claim.parent_task_id != task.task_id or
                    owner_claim.state != "CLAIMED"):
                raise ContractMismatch("helper claim ownership differs")
            claimed.append(owner_claim)
        with ThreadPoolExecutor(max_workers=self.max_parallel,
                                thread_name_prefix="v5-helper") as pool:
            handoffs = tuple(pool.map(self.port.run_helper, tuple(claimed)))
        validated = tuple(self.port.submit_handoff(item) for item in handoffs)
        return self.port.integrate_handoffs(task.task_id, validated)


class TieredCompletionEvaluator:
    """Deterministic completion gates; model text is never evidence."""

    def validate_current_evaluations(
            self, *, task: AgentTask, criteria: tuple[CriterionSpec, ...],
            evaluations: tuple[EvaluationResult, ...], graph_version: int) -> None:
        if len(criteria) != len(evaluations):
            raise ContractMismatch("completion evaluation count differs from criteria")
        for criterion, evaluation in zip(criteria, evaluations, strict=True):
            if (criterion.goal_revision != task.goal_revision or
                    evaluation.criterion_id != criterion.criterion_id or
                    evaluation.goal_revision != task.goal_revision or
                    evaluation.graph_version != graph_version):
                raise ContractMismatch(
                    "completion evaluation is stale for criterion, Goal or graph")

    def assess(self, level: CompletionLevel, *, task: AgentTask,
               goal: PersistentGoal | None,
               evaluations: tuple[EvaluationResult, ...],
               settled_nodes: tuple[str, ...] = (),
               effect_outcomes: tuple[EffectOutcome, ...] = (),
               resource_closed: bool = False, output_validated: bool = False,
               response_ref: str | None = None, checkpoint_ref: str | None = None,
               remaining_criteria: tuple[str, ...] = (),
               human_acceptance: bool = False,
               proof: Any = None) -> CompletionAssessment:
        reasons: list[str] = []
        if any((item.outcome if hasattr(item, "outcome") else item) is EffectOutcome.UNKNOWN
               for item in effect_outcomes):
            reasons.append("blocking UNKNOWN")
        if level is CompletionLevel.TURN_COMPLETE:
            if not response_ref:
                reasons.append("missing response or durable task handle")
        elif level is CompletionLevel.TASK_PARTIAL:
            if not checkpoint_ref or not remaining_criteria:
                reasons.append("partial requires checkpoint and remaining criteria")
        elif level is CompletionLevel.TASK_COMPLETE:
            if any(item.result != "SATISFIED" for item in evaluations):
                reasons.append("blocking criterion not satisfied")
            if not resource_closed or not output_validated:
                reasons.append("resource or output validation incomplete")
            if proof is None or getattr(proof, "scope", None) != "TASK":
                reasons.append("missing Task CompletionProof")
            elif (proof.task_id != task.task_id or
                  proof.goal_revision != task.goal_revision or
                  proof.criterion_evaluation_refs != tuple(item.evaluation_id for item in evaluations) or
                  proof.settled_node_refs != settled_nodes or
                  proof.effect_receipt_refs and
                  len(proof.effect_receipt_refs) != len(effect_outcomes)):
                reasons.append("Task CompletionProof is stale or fact-mismatched")
            if any(item is not EffectOutcome.APPLIED for item in effect_outcomes):
                reasons.append("effect receipt is not authoritatively APPLIED")
            if task.graph_id is not None and not settled_nodes:
                reasons.append("owned WorkGraph is not authoritatively settled")
        elif level is CompletionLevel.GOAL_COMPLETE:
            if goal is None or any(item.result != "SATISFIED" for item in evaluations):
                reasons.append("current Goal criteria not satisfied")
            if not human_acceptance:
                reasons.append("declared human acceptance missing")
            if proof is None or getattr(proof, "scope", None) != "GOAL":
                reasons.append("missing Goal CompletionProof")
            elif (goal is None or proof.goal_id != goal.goal_id or
                  proof.goal_revision != goal.revision or
                  proof.criterion_evaluation_refs != tuple(item.evaluation_id for item in evaluations)):
                reasons.append("Goal CompletionProof is stale or fact-mismatched")
            if not resource_closed or not output_validated:
                reasons.append("Goal resource or output validation incomplete")
        return CompletionAssessment(level=level, satisfied=not reasons,
                                    reasons=tuple(reasons), proof=proof)
