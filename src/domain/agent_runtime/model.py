"""Normative V5-A values.

Values are immutable orchestration facts. They carry references and hashes; they
do not read an owner's persistence representation or turn text into authority.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
import re
from typing import Any, Mapping

from .errors import ContractMismatch, StaleFence, UnknownEffectBlocked

JsonMap = Mapping[str, Any]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _jsonable(value: Any) -> Any:
    if is_dataclass(value):
        return {key: _jsonable(item) for key, item in asdict(value).items()}
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_jsonable(item) for item in value)
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def require_text(value: str, field_name: str) -> None:
    if type(value) is not str or not value or len(value) > 500:
        raise ContractMismatch(f"{field_name} must be bounded non-empty text")


def require_nonnegative(value: int, field_name: str) -> None:
    if type(value) is not int or value < 0:
        raise ContractMismatch(f"{field_name} must be a non-negative integer")


class TaskState(StrEnum):
    ACCEPTED = "ACCEPTED"
    RUNNABLE = "RUNNABLE"
    CLAIMED = "CLAIMED"
    RUNNING = "RUNNING"
    WAITING_EVENT = "WAITING_EVENT"
    WAITING_RESOURCE = "WAITING_RESOURCE"
    WAITING_INPUT = "WAITING_INPUT"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    PAUSING = "PAUSING"
    PAUSED = "PAUSED"
    VERIFYING = "VERIFYING"
    REPAIR_PENDING = "REPAIR_PENDING"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELED = "CANCELED"


class GoalState(StrEnum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    WAITING_INPUT = "WAITING_INPUT"
    WAITING_EXTERNAL = "WAITING_EXTERNAL"
    VERIFYING = "VERIFYING"
    BLOCKED = "BLOCKED"
    CANCELING = "CANCELING"
    COMPLETED = "COMPLETED"
    CANCELED = "CANCELED"


class EffectOutcome(StrEnum):
    APPLIED = "applied"
    CONFIRMED_NOT_APPLIED = "confirmed_not_applied"
    UNKNOWN = "unknown"
    REJECTED = "rejected"
    CANCELED = "canceled"


class CompletionLevel(StrEnum):
    TURN_COMPLETE = "TURN_COMPLETE"
    TASK_PARTIAL = "TASK_PARTIAL"
    TASK_COMPLETE = "TASK_COMPLETE"
    GOAL_COMPLETE = "GOAL_COMPLETE"


class RuntimeMode(StrEnum):
    AUTO = "AUTO"
    DIRECT = "DIRECT"
    TASK = "TASK"
    GOAL = "GOAL"


@dataclass(frozen=True, slots=True)
class DialogueTurn:
    turn_id: str
    conversation_id: str
    participant_id: str
    channel: str
    message_ref: str
    attachment_refs: tuple[str, ...]
    client_message_id: str
    correlation_id: str
    accepted_at: datetime
    task_id: str

    def __post_init__(self) -> None:
        for name in ("turn_id", "conversation_id", "participant_id", "channel",
                     "message_ref", "client_message_id", "correlation_id", "task_id"):
            require_text(getattr(self, name), name)
        if self.accepted_at.tzinfo is None:
            raise ContractMismatch("accepted_at must be timezone-aware")


@dataclass(frozen=True, slots=True)
class TaskStartAdmission:
    """Authenticated command boundary; contains no credentials or inferred grants."""
    principal_id: str
    principal_type: str
    owner_scope: str
    capabilities: tuple[str, ...]
    request_id: str
    idempotency_key: str
    request_hash: str
    objective: str

    def __post_init__(self) -> None:
        for name in ("principal_id", "principal_type", "owner_scope", "request_id", "idempotency_key", "request_hash"):
            require_text(getattr(self, name), name)
        if type(self.objective) is not str or not self.objective or len(self.objective) > 4096:
            raise ContractMismatch("objective must match the bounded API-260 input contract")
        if type(self.capabilities) is not tuple or any(not isinstance(item, str) or not item for item in self.capabilities):
            raise ContractMismatch("admission capabilities must be an immutable string tuple")


@dataclass(frozen=True, slots=True)
class StartAgentRuntimeCommand:
    dialogue_turn: DialogueTurn
    task: "AgentTask"
    mode: RuntimeMode = RuntimeMode.AUTO
    persistent_goal: "PersistentGoal | None" = None
    autonomous_work_required: bool = False
    criteria: tuple["CriterionSpec", ...] = ()
    human_acceptance_required: bool = False
    human_acceptance_ref: str | None = None
    admission: TaskStartAdmission | None = None

    def __post_init__(self) -> None:
        if self.admission is not None and (
                self.admission.owner_scope != self.task.owner_scope
                or self.admission.principal_id != self.dialogue_turn.participant_id):
            raise ContractMismatch("authenticated admission differs from task/turn owner")
        if self.dialogue_turn.task_id != self.task.task_id:
            raise ContractMismatch("DialogueTurn and AgentTask must bind the same task")
        if self.mode is RuntimeMode.GOAL and self.persistent_goal is None:
            raise ContractMismatch("GOAL mode requires an explicit PersistentGoal")
        if self.mode is not RuntimeMode.GOAL and self.persistent_goal is not None:
            raise ContractMismatch("PersistentGoal is accepted only in explicit GOAL mode")
        if self.persistent_goal is not None:
            if (self.task.goal_id != self.persistent_goal.goal_id
                    or self.task.goal_revision != self.persistent_goal.revision):
                raise ContractMismatch("task and PersistentGoal revision mismatch")
        if ((self.mode in {RuntimeMode.TASK, RuntimeMode.GOAL}
             or (self.mode is RuntimeMode.AUTO and self.autonomous_work_required))
                and not self.criteria):
            raise ContractMismatch("autonomous task and goal modes require typed completion criteria")
        if self.human_acceptance_ref is not None:
            require_text(self.human_acceptance_ref, "human_acceptance_ref")
        if self.human_acceptance_required and self.mode is not RuntimeMode.GOAL:
            raise ContractMismatch("Goal human acceptance applies only to GOAL mode")

    @property
    def effective_mode(self) -> RuntimeMode:
        if self.mode is not RuntimeMode.AUTO:
            return self.mode
        return RuntimeMode.TASK if self.autonomous_work_required else RuntimeMode.DIRECT


@dataclass(frozen=True, slots=True)
class RuntimeExecutionResult:
    task_id: str
    mode: RuntimeMode
    state: str
    response_ref: str | None
    checkpoint_ref: str | None
    completion_level: CompletionLevel | None
    model_turn_count: int
    tool_observation_refs: tuple[str, ...]
    helper_handoff_refs: tuple[str, ...]
    plan_proposal_ref: str | None
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Budget:
    # None means no task quota. Usage is still recorded; concurrency and
    # physical resource admission are enforced independently.
    max_model_turns: int | None = None
    max_tool_calls: int | None = None
    max_helpers: int | None = None
    max_cost_units: int | None = None

    def __post_init__(self) -> None:
        for name in ("max_model_turns", "max_tool_calls", "max_helpers", "max_cost_units"):
            if getattr(self, name) is not None:
                require_nonnegative(getattr(self, name), name)

    def contains(self, usage: "BudgetUsage") -> bool:
        return all(limit is None or getattr(usage, name.removeprefix('max_')) <= limit
                   for name in self.__slots__ if (limit := getattr(self, name)) is not None)

    def remaining(self, usage: "BudgetUsage") -> "Budget":
        if not self.contains(usage):
            raise ContractMismatch("consumed budget exceeds task ceiling")
        return Budget(*(None if getattr(self, name) is None else
                        getattr(self, name) - getattr(usage, name.removeprefix('max_'))
                        for name in self.__slots__))

    def retire_automatic_default(self, task_kind: str) -> "Budget":
        """Interpret old command-owner defaults without rewriting their history.

        These modes had no user budget input. Explicit budgets on other task
        kinds retain their original meaning.
        """
        if task_kind in {'DIRECT', 'AUTO', 'TASK', 'GOAL'} and tuple(
                getattr(self, name) for name in self.__slots__) in {
                    (64, 256, 16, 10000), (128, 512, 32, 20000), (32, 128, 8, 5000)}:
            return Budget()
        return self


@dataclass(frozen=True, slots=True)
class BudgetUsage:
    model_turns: int = 0
    tool_calls: int = 0
    helpers: int = 0
    cost_units: int = 0

    def __post_init__(self) -> None:
        for name in self.__slots__:
            require_nonnegative(getattr(self, name), name)

    def plus(self, other: "BudgetUsage") -> "BudgetUsage":
        return BudgetUsage(*(getattr(self, name) + getattr(other, name)
                             for name in self.__slots__))


@dataclass(frozen=True, slots=True)
class PersistentGoal:
    goal_id: str
    revision: int
    objective: str
    criteria: tuple[str, ...]
    constraints: tuple[str, ...]
    input_refs: tuple[str, ...]
    budget: Budget
    deadline: datetime | None
    capability_ceiling: frozenset[str]
    state: GoalState
    policy_refs: tuple[str, ...]
    created_by: str
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        require_text(self.goal_id, "goal_id")
        # A user goal follows the same API-260 text contract as admission.
        # The generic 500-character identifier bound is not an objective bound.
        if type(self.objective) is not str or not self.objective or len(self.objective) > 4096:
            raise ContractMismatch("objective must be non-empty text of at most 4096 characters")
        require_nonnegative(self.revision, "revision")
        if not self.criteria or any(type(item) is not str or not item for item in self.criteria):
            raise ContractMismatch("criteria must be a non-empty bounded tuple")
        if self.deadline is not None and self.deadline.tzinfo is None:
            raise ContractMismatch("deadline must be timezone-aware")


@dataclass(frozen=True, slots=True)
class AgentTask:
    task_id: str
    deployment_id: str
    owner_scope: str
    goal_id: str | None
    goal_revision: int
    task_kind: str
    state: TaskState
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    mailbox_watermark: int
    budget: Budget
    deadline: datetime | None
    capability_ceiling: frozenset[str]
    graph_id: str | None = None
    checkpoint_ref: str | None = None
    completion_proof_ref: str | None = None

    def __post_init__(self) -> None:
        for name in ("task_id", "deployment_id", "owner_scope"):
            require_text(getattr(self, name), name)
        for name in ("goal_revision", "version", "activation_epoch", "lease_epoch",
                     "fencing_token", "mailbox_watermark"):
            require_nonnegative(getattr(self, name), name)
        if self.state is TaskState.COMPLETED and not self.completion_proof_ref:
            raise ContractMismatch("COMPLETED requires a completion proof")

    def assert_fence(self, *, goal_revision: int, task_revision: int,
                     activation_epoch: int, lease_epoch: int,
                     fencing_token: int) -> None:
        expected = (self.goal_revision, self.version, self.activation_epoch,
                    self.lease_epoch, self.fencing_token)
        actual = (goal_revision, task_revision, activation_epoch, lease_epoch,
                  fencing_token)
        if actual != expected:
            raise StaleFence("task revision, activation, lease or fence is stale")


@dataclass(frozen=True, slots=True)
class TaskMailboxItem:
    mailbox_item_id: str
    task_id: str
    goal_revision: int
    task_revision: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    queue_sequence: int
    action: str
    mode: str
    client_message_id: str
    observation_id: str | None
    participant_scope: str | None
    content_ref: str
    payload_hash: str
    status: str = "PENDING"
    created_at: datetime = field(default_factory=utc_now)
    applied_at: datetime | None = None

    def __post_init__(self) -> None:
        for name in ("mailbox_item_id", "task_id", "action", "mode",
                     "client_message_id", "content_ref", "payload_hash"):
            require_text(getattr(self, name), name)
        for name in ("goal_revision", "task_revision", "activation_epoch",
                     "lease_epoch", "fencing_token", "queue_sequence"):
            require_nonnegative(getattr(self, name), name)

    def assert_applicable_to(self, task: AgentTask) -> None:
        if self.task_id != task.task_id:
            raise StaleFence("mailbox task identity mismatch")
        task.assert_fence(goal_revision=self.goal_revision,
                          task_revision=self.task_revision,
                          activation_epoch=self.activation_epoch,
                          lease_epoch=self.lease_epoch,
                          fencing_token=self.fencing_token)


@dataclass(frozen=True, slots=True)
class AgentWorkPlanProposal:
    proposal_id: str
    task_id: str
    goal_revision: int
    base_graph_version: int
    plan_kind: str
    summary: str
    node_proposals: tuple[JsonMap, ...]
    assumptions: tuple[str, ...]
    requested_capabilities: tuple[str, ...]
    model_turn_id: str
    domain_payload_type: str | None = None
    domain_proposal_id: str | None = None
    domain_payload: JsonMap | None = None
    domain_payload_hash: str | None = None
    catalog_revision: str | None = None
    authorization_requests: tuple[str, ...] = ()
    runtime_status: str = "PROPOSED"
    proposal_hash: str = ""

    def __post_init__(self) -> None:
        if self.runtime_status != "PROPOSED":
            raise ContractMismatch("a plan is a proposal only")
        if self.plan_kind == "artifact-capability-transformation":
            if (self.domain_payload_type != "CapabilityTransformationPlanProposal"
                    or self.domain_payload is None
                    or not self.domain_proposal_id
                    or self.domain_payload.get("proposal_id") != self.domain_proposal_id
                    or canonical_hash(self.domain_payload) != self.domain_payload_hash):
                raise ContractMismatch("capability transformation payload mismatch")
        elif any(value is not None for value in (self.domain_payload_type,
                                                  self.domain_proposal_id,
                                                  self.domain_payload,
                                                  self.domain_payload_hash)):
            raise ContractMismatch("domain payload requires its declared plan kind")
        computed = canonical_hash(self.preimage())
        if self.proposal_hash and self.proposal_hash != computed:
            raise ContractMismatch("proposal hash mismatch")
        object.__setattr__(self, "proposal_hash", computed)

    def preimage(self) -> JsonMap:
        return {
            "proposal_id": self.proposal_id, "task_id": self.task_id,
            "goal_revision": self.goal_revision,
            "base_graph_version": self.base_graph_version,
            "plan_kind": self.plan_kind, "summary": self.summary,
            "node_proposals": self.node_proposals,
            "assumptions": self.assumptions,
            "requested_capabilities": self.requested_capabilities,
            "model_turn_id": self.model_turn_id,
            "domain_payload_type": self.domain_payload_type,
            "domain_proposal_id": self.domain_proposal_id,
            "domain_payload": self.domain_payload,
            "domain_payload_hash": self.domain_payload_hash,
            "catalog_revision": self.catalog_revision,
            "authorization_requests": self.authorization_requests,
            "runtime_status": self.runtime_status,
        }


@dataclass(frozen=True, slots=True)
class CapabilityDescriptor:
    capability_id: str
    version: str
    input_schema: JsonMap
    output_schema: JsonMap
    effect_class: str
    idempotency_scope: str
    permission_requirements: tuple[str, ...]
    resource_profile: JsonMap
    timeout_support: bool
    cancel_support: bool
    checkpoint_support: bool
    reconcile_support: bool
    health: str
    trust_class: str
    cost_class: str


@dataclass(frozen=True, slots=True)
class CapabilityView:
    view_id: str
    task_id: str
    goal_revision: int
    principal_snapshot_ref: str
    budget_snapshot_ref: str
    descriptors: tuple[CapabilityDescriptor, ...]
    denied_capabilities: tuple[str, ...]
    expires_at: datetime
    fingerprint: str
    # Catalog-owner facts: authorized names whose current readiness is false.
    # These names are never executable descriptors or model-granted authority.
    unavailable_capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.expires_at.tzinfo is None:
            raise ContractMismatch("CapabilityView expiry must be timezone-aware")
        identities = [(item.capability_id, item.version) for item in self.descriptors]
        if len(identities) != len(set(identities)):
            raise ContractMismatch("duplicate capability descriptor")
        if {item.capability_id for item in self.descriptors}.intersection(self.unavailable_capabilities):
            raise ContractMismatch("capability cannot be both enabled and unavailable")

    def descriptor(self, capability_id: str, version: str | None = None) -> CapabilityDescriptor:
        if utc_now() >= self.expires_at:
            raise ContractMismatch("CapabilityView expired")
        matches = [item for item in self.descriptors
                   if item.capability_id == capability_id
                   and (version is None or item.version == version)]
        if len(matches) != 1:
            raise ContractMismatch("capability is not uniquely authorized in the view")
        return matches[0]


@dataclass(frozen=True, slots=True)
class ToolCallProposal:
    tool_call_id: str
    capability_id: str
    descriptor_version: str
    arguments: JsonMap
    node_id: str | None = None
    business_effect_key: str | None = None
    join_policy: str = "ALL_SUCCESS"
    failure_policy: str = "BLOCK_DEPENDENTS"

    def __post_init__(self) -> None:
        if self.business_effect_key is not None:
            require_text(self.business_effect_key, "business_effect_key")
        if self.join_policy not in {"ALL_SUCCESS", "ALL_SETTLED", "ANY_SUCCESS"}:
            raise ContractMismatch("join_policy is not closed")
        if self.failure_policy not in {"BLOCK_DEPENDENTS", "ISOLATE_BRANCH", "REPAIR"}:
            raise ContractMismatch("failure_policy is not closed")


@dataclass(frozen=True, slots=True)
class ToolCallIntent:
    intent_id: str
    task_id: str
    node_id: str | None
    attempt_id: str
    capability_id: str
    descriptor_version: str
    canonical_input_hash: str
    authority_snapshot_ref: str
    grant_ref: str | None
    lease_ref: str | None
    fencing_token: int
    deadline: datetime
    effect_class: str
    idempotency_key: str
    state: str = "INTENT_COMMITTED"


@dataclass(frozen=True, slots=True)
class ToolObservation:
    observation_id: str
    intent_id: str
    attempt_id: str
    outcome: EffectOutcome
    output_refs: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    usage: JsonMap
    error: JsonMap | None
    receipt_hash: str | None
    observed_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class ReconcileUnknownEffectCommand:
    """Closed API-274 command bound to current attempt identity and evidence."""

    task_id: str
    intent_id: str
    attempt_revision: int
    reconciliation_evidence_ref: str
    evidence_hash: str

    def __post_init__(self) -> None:
        require_text(self.task_id, "task_id")
        require_text(self.intent_id, "intent_id")
        require_nonnegative(self.attempt_revision, "attempt_revision")
        if (type(self.reconciliation_evidence_ref) is not str
                or not self.reconciliation_evidence_ref
                or len(self.reconciliation_evidence_ref) > 4096):
            raise ContractMismatch("reconciliation_evidence_ref is invalid")
        if type(self.evidence_hash) is not str or re.fullmatch(r"[A-Fa-f0-9]{64}", self.evidence_hash) is None:
            raise ContractMismatch("evidence_hash must be a SHA-256 hex digest")
        object.__setattr__(self, "evidence_hash", self.evidence_hash.lower())

    @classmethod
    def from_api(cls, *, task_id: str, intent_id: str,
                 body: Mapping[str, Any]) -> "ReconcileUnknownEffectCommand":
        required = {"attempt_revision", "reconciliation_evidence_ref", "evidence_hash"}
        if type(body) is not dict or set(body) != required:
            raise ContractMismatch("API-274 body must contain exactly the declared fields")
        return cls(task_id=task_id, intent_id=intent_id,
                   attempt_revision=body["attempt_revision"],
                   reconciliation_evidence_ref=body["reconciliation_evidence_ref"],
                   evidence_hash=body["evidence_hash"])


@dataclass(frozen=True, slots=True)
class ModelTurnResult:
    model_turn_id: str
    text_candidate_ref: str | None = None
    tool_calls: tuple[ToolCallProposal, ...] = ()
    plan_delta: AgentWorkPlanProposal | None = None
    helper_proposals: tuple[JsonMap, ...] = ()
    wait_request: JsonMap | None = None
    completion_proposal: JsonMap | None = None


@dataclass(frozen=True, slots=True)
class ContextLane:
    lane_id: str
    deployment_id: str
    owner_scope: str
    task_id: str
    goal_revision: int
    activation_epoch: int
    kind: str
    source_refs: tuple[str, ...]
    trust: str
    authority: str
    sensitivity: str
    freshness: str
    token_budget: int
    ordering: int
    disclosure: str
    fingerprint: str
    content: tuple[JsonMap, ...] = ()

    def __post_init__(self) -> None:
        for name in ("lane_id", "deployment_id", "owner_scope", "task_id"):
            require_text(getattr(self, name), name)
        require_nonnegative(self.goal_revision, "goal_revision")
        require_nonnegative(self.activation_epoch, "activation_epoch")
        require_nonnegative(self.token_budget, "token_budget")
        if self.trust not in {"trusted_policy", "trusted_contract", "validated_fact",
                              "typed_observation", "validated_handoff", "untrusted"}:
            raise ContractMismatch("context trust class is not closed")
        if self.trust not in {"trusted_policy", "trusted_contract"} and self.authority != "none":
            raise ContractMismatch("non-authoritative trust class cannot grant authority")
        if self.sensitivity in {"secret", "protected_raw"}:
            raise ContractMismatch("secret or protected raw context must remain referenced")


@dataclass(frozen=True, slots=True)
class ContextSnapshot:
    snapshot_id: str
    deployment_id: str
    owner_scope: str
    task_id: str
    goal_revision: int
    activation_epoch: int
    lane_refs: tuple[str, ...]
    mixer_policy_version: str
    token_count: int
    truncated: bool
    fingerprint: str
    created_at: datetime
    safe_manifest: tuple[JsonMap, ...]

    def __post_init__(self) -> None:
        for name in ("snapshot_id", "deployment_id", "owner_scope", "task_id"):
            require_text(getattr(self, name), name)
        require_nonnegative(self.goal_revision, "goal_revision")
        require_nonnegative(self.activation_epoch, "activation_epoch")


@dataclass(frozen=True, slots=True)
class WakeCondition:
    wake_id: str
    task_id: str
    kind: str
    selector: JsonMap
    match_hash: str
    once: bool
    expires_at: datetime | None
    registered_epoch: int
    state: str = "REGISTERED"
    satisfied_by_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ContinuationCheckpoint:
    checkpoint_id: str
    task_id: str
    goal_revision: int
    graph_version: int
    node_id: str | None
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    mailbox_watermark: int
    context_snapshot_ref: str
    agent_work_plan_proposal_ref: str | None
    completed_work_refs: tuple[str, ...]
    pending_effect_refs: tuple[str, ...]
    evaluation_refs: tuple[str, ...]
    remaining_budget: Budget
    wake_condition_ref: str
    checkpoint_hash: str = ""

    def __post_init__(self) -> None:
        computed = canonical_hash(self.preimage())
        if self.checkpoint_hash and self.checkpoint_hash != computed:
            raise ContractMismatch("checkpoint hash mismatch")
        object.__setattr__(self, "checkpoint_hash", computed)

    def preimage(self) -> JsonMap:
        return {name: getattr(self, name) for name in self.__dataclass_fields__
                if name != "checkpoint_hash"}


@dataclass(frozen=True, slots=True)
class ContinuationResumeClaim:
    task_id: str
    wake_id: str
    fact_ref: str
    checkpoint_id: str
    checkpoint_hash: str
    goal_revision: int
    graph_version: int
    plan_ref: str | None
    task_revision: int
    prior_activation_epoch: int
    lease_epoch: int
    fencing_token: int
    remaining_budget: Budget
    authority_snapshot_ref: str
    retry_state_hash: str
    pending_unknown_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        for name in ("task_id", "wake_id", "fact_ref", "checkpoint_id",
                     "checkpoint_hash", "authority_snapshot_ref", "retry_state_hash"):
            require_text(getattr(self, name), name)
        for name in ("goal_revision", "graph_version", "task_revision", "prior_activation_epoch",
                     "lease_epoch", "fencing_token"):
            require_nonnegative(getattr(self, name), name)
        if self.pending_unknown_refs:
            raise UnknownEffectBlocked("pending UNKNOWN prevents continuation resume")


@dataclass(frozen=True, slots=True)
class HelperAssignment:
    helper_id: str
    parent_task_id: str
    node_id: str
    contract_slice: JsonMap
    context_refs: tuple[str, ...]
    capability_ceiling: frozenset[str]
    budget_slice: Budget
    state: str
    version: int
    activation_epoch: int
    handoff_ref: str | None = None


@dataclass(frozen=True, slots=True)
class HelperHandoff:
    handoff_id: str
    helper_id: str
    node_id: str
    facts: tuple[JsonMap, ...]
    evidence_refs: tuple[str, ...]
    artifact_refs: tuple[str, ...]
    limitations: tuple[str, ...]
    result_hash: str
    validator_receipt_ref: str

    def __post_init__(self) -> None:
        if not self.evidence_refs or not self.validator_receipt_ref:
            raise ContractMismatch("helper handoff requires evidence and validation")


@dataclass(frozen=True, slots=True)
class CriterionSpec:
    criterion_id: str
    goal_revision: int
    scope: str
    evaluator_id: str
    predicate_version: str
    required_evidence_kinds: tuple[str, ...]
    freshness_rule: str
    blocking: bool
    satisfaction_rule: str
    failure_policy: str


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    evaluation_id: str
    criterion_id: str
    goal_revision: int
    graph_version: int
    evaluator_version: str
    evidence_refs: tuple[str, ...]
    result: str
    facts_hash: str
    missing_evidence: tuple[str, ...]
    repairability: str
    evaluated_at: datetime


@dataclass(frozen=True, slots=True)
class CompletionProof:
    proof_id: str
    scope: str
    goal_id: str | None
    goal_revision: int
    task_id: str | None
    graph_version: int
    criterion_evaluation_refs: tuple[str, ...]
    settled_node_refs: tuple[str, ...]
    effect_receipt_refs: tuple[str, ...]
    resource_closure_refs: tuple[str, ...]
    output_validation_ref: str
    delivery_ref: str | None
    authority_snapshot_ref: str
    budget_snapshot_ref: str
    proof_hash: str
    created_at: datetime

    def __post_init__(self) -> None:
        computed = canonical_hash(self.preimage())
        if self.proof_hash != computed:
            raise ContractMismatch("completion proof hash mismatch")
        if self.created_at.tzinfo is None:
            raise ContractMismatch("completion proof time must be timezone-aware")

    def preimage(self) -> JsonMap:
        return {name: getattr(self, name) for name in self.__dataclass_fields__
                if name != "proof_hash"}


@dataclass(frozen=True, slots=True)
class CompletionEvidence:
    task_id: str
    goal_revision: int
    graph_version: int
    criterion_evidence_refs: tuple[str, ...]
    settled_node_refs: tuple[str, ...]
    effect_outcomes: tuple[EffectOutcome, ...]
    effect_receipt_refs: tuple[str, ...]
    resource_closure_refs: tuple[str, ...]
    output_validation_ref: str | None
    delivery_ref: str | None
    authority_snapshot_ref: str
    budget_snapshot_ref: str
    observed_at: datetime

    def __post_init__(self) -> None:
        require_text(self.task_id, "task_id")
        require_nonnegative(self.goal_revision, "goal_revision")
        require_nonnegative(self.graph_version, "graph_version")
        if len(self.effect_outcomes) != len(self.effect_receipt_refs):
            raise ContractMismatch("effect outcomes and receipts differ")
        if self.observed_at.tzinfo is None:
            raise ContractMismatch("completion evidence time must be timezone-aware")


@dataclass(frozen=True, slots=True)
class CompletionAssessment:
    level: CompletionLevel
    satisfied: bool
    reasons: tuple[str, ...]
    proof: CompletionProof | None = None


@dataclass(frozen=True, slots=True)
class HumanInputRequest:
    input_request_id: str
    task_id: str
    goal_revision: int
    affected_nodes: tuple[str, ...]
    reason_code: str
    question: str
    response_schema: JsonMap
    options: tuple[str, ...]
    fact_refs: tuple[str, ...]
    authority_requested: bool
    expires_at: datetime | None
    default_policy: str
    state: str = "REQUESTED"
