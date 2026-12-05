"""Production owner-port bundle and fail-closed readiness."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any, Mapping

from src.application.agent_runtime.ports import (
    AuthorityPort, CapabilityCatalogPort, ContextMixerPort, ContinuationPort,
    DialogueTurnAdmissionPort, EffectPort, EvaluatorPort, EvidencePort, GoalPort, HelperPort,
    HumanInputPort, ModelTurnPort, PlannerPort, ProgressPort, ResourceBudgetPort,
    TaskMailboxPort, TaskPort, WorkGraphPort,
)
from src.domain.agent_runtime.errors import ContractMismatch


@dataclass(frozen=True, slots=True)
class ProductionBinding:
    port_id: str
    implementation_id: str
    owner_component_id: str
    version: str
    readiness: str
    production: bool
    instance: Any

    def __post_init__(self) -> None:
        if (not self.port_id or not self.implementation_id or not self.owner_component_id
                or not self.version or self.readiness not in {"ready", "degraded", "not_ready"}):
            raise ContractMismatch("production binding metadata is invalid")


@dataclass(frozen=True, slots=True)
class OwnerBackedRuntimePorts:
    dialogue_turn: ProductionBinding
    goal: ProductionBinding
    task: ProductionBinding
    mailbox: ProductionBinding
    planner: ProductionBinding
    work_graph: ProductionBinding
    capability_catalog: ProductionBinding
    model_turn: ProductionBinding
    authority: ProductionBinding
    resource_budget: ProductionBinding
    effect: ProductionBinding
    continuation: ProductionBinding
    helper: ProductionBinding
    context_mixer: ProductionBinding
    evaluator: ProductionBinding
    evidence: ProductionBinding
    human_input: ProductionBinding
    progress: ProductionBinding

    @property
    def dialogue_turn_port(self) -> DialogueTurnAdmissionPort:
        return self.dialogue_turn.instance

    @property
    def goal_port(self) -> GoalPort:
        return self.goal.instance

    @property
    def task_port(self) -> TaskPort:
        return self.task.instance

    @property
    def mailbox_port(self) -> TaskMailboxPort:
        return self.mailbox.instance

    @property
    def planner_port(self) -> PlannerPort:
        return self.planner.instance

    @property
    def work_graph_port(self) -> WorkGraphPort:
        return self.work_graph.instance

    @property
    def catalog_port(self) -> CapabilityCatalogPort:
        return self.capability_catalog.instance

    @property
    def model_port(self) -> ModelTurnPort:
        return self.model_turn.instance

    @property
    def authority_port(self) -> AuthorityPort:
        return self.authority.instance

    @property
    def resource_port(self) -> ResourceBudgetPort:
        return self.resource_budget.instance

    @property
    def effect_port(self) -> EffectPort:
        return self.effect.instance

    @property
    def continuation_port(self) -> ContinuationPort:
        return self.continuation.instance

    @property
    def helper_port(self) -> HelperPort:
        return self.helper.instance

    @property
    def mixer_port(self) -> ContextMixerPort:
        return self.context_mixer.instance

    @property
    def evaluator_port(self) -> EvaluatorPort:
        return self.evaluator.instance

    @property
    def evidence_port(self) -> EvidencePort:
        return self.evidence.instance

    @property
    def human_input_port(self) -> HumanInputPort:
        return self.human_input.instance

    @property
    def progress_port(self) -> ProgressPort:
        return self.progress.instance


@dataclass(frozen=True, slots=True)
class RuntimeReadiness:
    ready: bool
    state: str
    binding_fingerprint: str
    binding_states: tuple[Mapping[str, Any], ...]
    missing_or_rejected: tuple[str, ...]


_REQUIRED_METHODS: dict[str, tuple[str, ...]] = {
    "dialogue_turn": ("accept_turn", "read_turn"),
    "goal": ("accept_goal", "read_goal", "revise_goal", "transition_goal", "list_goal_revisions"),
    "task": ("accept_task", "claim_task", "read_task", "transition_task", "attach_completion_proof"),
    "mailbox": ("append", "read_after", "apply_through", "mailbox_watermark", "append_for_active_binding"),
    "planner": ("propose_incremental_plan", "propose_replan"),
    "work_graph": ("validate_and_commit", "read_graph", "ready_nodes", "apply_observation", "commit_replan", "settle_graph", "validate_ready_execution", "reserve_effect_key"),
    "capability_catalog": ("build_capability_view", "read_descriptor"),
    "model_turn": ("dispatch_model_turn", "cancel_model_turn"),
    "authority": ("authorize_plan_delta", "authorize_effect", "revalidate_continuation"),
    "resource_budget": ("reserve_effect", "release", "read_consumed", "consume"),
    "effect": ("commit_intent", "dispatch", "cancel", "reconcile_unknown"),
    "continuation": ("commit_checkpoint_and_wait", "satisfy_wake", "read_checkpoint", "restart_facts", "claim_runnable", "pause", "resume", "cancel"),
    "helper": ("assign_helper", "claim_helper", "run_helper", "submit_handoff", "integrate_handoffs"),
    "context_mixer": ("admit_lane", "revoke_lane", "mix_snapshot", "read_safe_manifest"),
    "evaluator": ("evaluate", "build_completion_proof"),
    "evidence": ("commit_evidence_ref", "resolve_evidence", "validate_output", "read_delivery_state", "completion_evidence"),
    "human_input": ("request_input", "read_request", "submit_answer"),
    "progress": ("append_progress_fact", "project_task_progress"),
}

_EXPECTED_BINDINGS: dict[str, tuple[str, str, str]] = {
    # Dialogue ingress is the pre-existing CMP-01 command port.  The other
    # seventeen identities are the AgentRuntime ports added by v5.0.1.
    "dialogue_turn": ("CMP-01-COMMAND", "CMP-01", "5.0.1"),
    "goal": ("RUNTIME-V5-PORT-GOAL", "CMP-02", "5.0.1"),
    "task": ("RUNTIME-V5-PORT-TASK", "CMP-02", "5.0.1"),
    "mailbox": ("RUNTIME-V5-PORT-MAILBOX", "CMP-02", "5.0.1"),
    "planner": ("RUNTIME-V5-PORT-PLANNER", "CMP-02", "5.0.1"),
    "work_graph": ("RUNTIME-V5-PORT-WORK-GRAPH", "CMP-03", "5.0.1"),
    "capability_catalog": ("RUNTIME-V5-PORT-CAPABILITY-CATALOG", "CMP-04", "5.0.1"),
    "model_turn": ("RUNTIME-V5-PORT-MODEL-TURN", "CMP-05", "5.0.1"),
    "authority": ("RUNTIME-V5-PORT-AUTHORITY", "CMP-10", "5.0.1"),
    "resource_budget": ("RUNTIME-V5-PORT-RESOURCE-BUDGET", "CMP-08", "5.0.1"),
    "effect": ("RUNTIME-V5-PORT-EFFECT", "CMP-04", "5.0.1"),
    "continuation": ("RUNTIME-V5-PORT-CONTINUATION", "CMP-02", "5.0.1"),
    "helper": ("RUNTIME-V5-PORT-HELPER", "CMP-03", "5.0.1"),
    "context_mixer": ("RUNTIME-V5-PORT-CONTEXT-MIXER", "CMP-01", "5.0.1"),
    "evaluator": ("RUNTIME-V5-PORT-EVALUATOR", "CMP-02", "5.0.1"),
    "evidence": ("RUNTIME-V5-PORT-EVIDENCE", "CMP-11", "5.0.1"),
    "human_input": ("RUNTIME-V5-PORT-HUMAN-INPUT", "CMP-02", "5.0.1"),
    "progress": ("RUNTIME-V5-PORT-PROGRESS", "CMP-11", "5.0.1"),
}


class ProductionReadinessGate:
    def evaluate(self, ports: OwnerBackedRuntimePorts) -> RuntimeReadiness:
        from src.domain.agent_runtime import canonical_hash

        states: list[Mapping[str, Any]] = []
        rejected: list[str] = []
        instances=[getattr(ports,item.name).instance for item in fields(ports)]
        duplicate_instances={id(value) for value in instances if sum(item is value for item in instances)>1}
        for descriptor in fields(ports):
            name = descriptor.name
            binding: ProductionBinding = getattr(ports, name)
            missing_methods = tuple(method for method in _REQUIRED_METHODS[name]
                                    if not callable(getattr(binding.instance, method, None)))
            implementation_lower = binding.implementation_id.lower()
            runtime_identity = (f"{type(binding.instance).__module__}."
                                f"{type(binding.instance).__qualname__}").lower()
            expected_port, expected_owner, expected_version = _EXPECTED_BINDINGS[name]
            identity_mismatches = tuple(label for label, actual, expected in (
                ("port_id", binding.port_id, expected_port),
                ("owner_component_id", binding.owner_component_id, expected_owner),
                ("version", binding.version, expected_version),
                ("instance.port_id",getattr(binding.instance,"port_id",None),expected_port),
                ("instance.owner_component_id",getattr(binding.instance,"owner_component_id",None),expected_owner)) if actual != expected)
            valid = (binding.production and binding.readiness == "ready"
                     and binding.instance is not None and not missing_methods
                     and not identity_mismatches
                     and id(binding.instance) not in duplicate_instances
                     and all(marker not in implementation_lower
                             for marker in ("inert", "example", "fake", "stub"))
                     and all(marker not in runtime_identity
                             for marker in ("inert", "example", "fake", "stub")))
            states.append({"name": name, "port_id": binding.port_id,
                           "owner_component_id": binding.owner_component_id,
                           "implementation_id": binding.implementation_id,
                           "runtime_identity": runtime_identity,
                           "version": binding.version, "ready": valid,
                           "missing_methods": missing_methods,
                           "identity_mismatches": identity_mismatches,
                           "expected_port_id": expected_port,
                           "expected_owner_component_id": expected_owner,
                           "expected_version": expected_version})
            if not valid:
                rejected.append(name)
        fingerprint = canonical_hash(states)
        return RuntimeReadiness(ready=not rejected,
                                state="ready" if not rejected else "not_ready",
                                binding_fingerprint=fingerprint,
                                binding_states=tuple(states),
                                missing_or_rejected=tuple(rejected))

    def require_ready(self, ports: OwnerBackedRuntimePorts) -> RuntimeReadiness:
        result = self.evaluate(ports)
        if not result.ready:
            raise ContractMismatch("AgentRuntime production bindings are not ready: "
                                   + ",".join(result.missing_or_rejected))
        return result
