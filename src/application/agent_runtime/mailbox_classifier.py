"""Production six-way mailbox classifier and fenced owner-port application."""

from __future__ import annotations

from dataclasses import dataclass
import uuid

from src.domain.agent_runtime import (
    ActiveTaskBinding, ClassifiedMailboxItem, DeterministicControlSignal,
    MailboxClassification, MailboxClassificationRequest, MailboxClassifierInput,
    MailboxIntent, TaskMailboxItem, TypedMailboxDecision, canonical_hash,
)
from src.domain.agent_runtime.errors import ContractMismatch, StaleFence

from .ports import ActiveTaskQueryPort, TaskMailboxPort, TypedLLMMailboxClassifierPort


_CONTROL_INTENT = {
    DeterministicControlSignal.APPEND: MailboxIntent.APPEND,
    DeterministicControlSignal.STEER: MailboxIntent.STEER,
    DeterministicControlSignal.REPLACE: MailboxIntent.REPLACE,
    DeterministicControlSignal.CANCEL: MailboxIntent.CANCEL,
    DeterministicControlSignal.NEW_WORK: MailboxIntent.NEW_WORK,
    DeterministicControlSignal.ACK: MailboxIntent.ACK,
}

_CONTROL_PRECEDENCE = (
    DeterministicControlSignal.CANCEL,
    DeterministicControlSignal.REPLACE,
    DeterministicControlSignal.STEER,
    DeterministicControlSignal.NEW_WORK,
    DeterministicControlSignal.ACK,
    DeterministicControlSignal.APPEND,
)


@dataclass(frozen=True, slots=True)
class MailboxClassificationOutcome:
    classified: ClassifiedMailboxItem
    item: TaskMailboxItem


class ProductionTaskMailboxClassifier:
    """Control-first; otherwise a closed typed LLM decision.

    Active follow-up is never defaulted to APPEND_CONTEXT. Without a normalized
    deterministic control signal, every active-task message reaches the typed
    classifier port with exactly six allowed intents.
    """

    def __init__(self, *, active_tasks: ActiveTaskQueryPort,
                 llm_classifier: TypedLLMMailboxClassifierPort,
                 mailbox: TaskMailboxPort) -> None:
        self.active_tasks = active_tasks
        self.llm_classifier = llm_classifier
        self.mailbox = mailbox

    def classify_and_enqueue(self,
                             request: MailboxClassificationRequest) -> MailboxClassificationOutcome:
        active = self.active_tasks.find_active_task(request.participant_key)
        if active is None:
            raise ContractMismatch("NEW_WORK requires task creation before mailbox enqueue")
        decision = self.classify_for_active(request, active)
        item = TaskMailboxItem(
            mailbox_item_id=f"mailbox-{uuid.uuid4().hex}", task_id=active.task_id,
            goal_revision=active.goal_revision, task_revision=active.task_revision,
            activation_epoch=active.activation_epoch, lease_epoch=active.lease_epoch,
            fencing_token=active.fencing_token,
            queue_sequence=active.next_queue_sequence,
            action=decision.classification.value, mode="SAFE_BOUNDARY",
            client_message_id=request.client_message_id,
            observation_id=request.observation_id,
            participant_scope=request.participant_key.participant_scope,
            content_ref=request.content_ref, payload_hash=request.payload_hash)
        advanced, appended = self.active_tasks.reserve_and_append(
            active, item, self.mailbox)
        if (appended.task_id != active.task_id
                or appended.participant_scope != request.participant_key.participant_scope
                or appended.action != decision.classification.value):
            raise ContractMismatch("mailbox owner changed a lossless mapped field")
        if advanced.next_queue_sequence != appended.queue_sequence + 1:
            raise ContractMismatch("mailbox sequence was not atomically advanced")
        classified = ClassifiedMailboxItem(
            decision=decision, mailbox_item_id=appended.mailbox_item_id,
            task_id=appended.task_id, classification=decision.classification,
            participant_key_fingerprint=request.participant_key.fingerprint,
            queue_sequence=appended.queue_sequence,
            requires_task_work_apply=(decision.classification not in {
                MailboxClassification.NEW_TASK, MailboxClassification.ACK_ONLY}))
        return MailboxClassificationOutcome(classified=classified, item=appended)

    def classify_for_active(self, request: MailboxClassificationRequest,
                            active_binding: ActiveTaskBinding) -> TypedMailboxDecision:
        """Propose an intent without enqueueing or advancing the original owner.

        The caller supplies an owner snapshot, never authority. Revalidate it
        before and after the model call; the consuming owner must still fence
        its eventual transition because this read-only decision reserves nothing.
        """
        if (not isinstance(active_binding, ActiveTaskBinding)
                or active_binding.participant_key != request.participant_key):
            raise ContractMismatch("classification participant binding differs")
        if self.active_tasks.find_active_task(request.participant_key) != active_binding:
            raise StaleFence("classification active-task binding is stale")
        decision = self._decision(request, active_binding)
        if self.active_tasks.find_active_task(request.participant_key) != active_binding:
            raise StaleFence("active-task binding changed during classification")
        return decision

    def classify_without_active_task(self,
                                     request: MailboxClassificationRequest) -> TypedMailboxDecision:
        if self.active_tasks.find_active_task(request.participant_key) is not None:
            raise ContractMismatch("active task exists; mailbox classification is required")
        return TypedMailboxDecision(intent=MailboxIntent.NEW_WORK,
                                    reason_code="NO_ACTIVE_TASK", confidence=1.0,
                                    source="NO_ACTIVE_TASK")

    def apply_at_safe_boundary(self, request: MailboxClassificationRequest,
                               outcome: MailboxClassificationOutcome) -> tuple[TaskMailboxItem, ...]:
        active = self.active_tasks.find_active_task(request.participant_key)
        if active is None or active.task_id != outcome.item.task_id:
            raise StaleFence("participant active-task binding changed")
        expected = (active.goal_revision, active.task_revision,
                    active.activation_epoch, active.lease_epoch,
                    active.fencing_token)
        actual = (outcome.item.goal_revision, outcome.item.task_revision,
                  outcome.item.activation_epoch, outcome.item.lease_epoch,
                  outcome.item.fencing_token)
        if actual != expected:
            raise StaleFence("mailbox classification fence is stale")
        return self.mailbox.apply_through(
            active.task_id, goal_revision=active.goal_revision,
            task_revision=active.task_revision,
            activation_epoch=active.activation_epoch,
            lease_epoch=active.lease_epoch, fencing_token=active.fencing_token,
            queue_sequence=outcome.item.queue_sequence)

    def _decision(self, request: MailboxClassificationRequest,
                  active: ActiveTaskBinding | None) -> TypedMailboxDecision:
        if active is None:
            return TypedMailboxDecision(intent=MailboxIntent.NEW_WORK,
                                        reason_code="NO_ACTIVE_TASK", confidence=1.0,
                                        source="NO_ACTIVE_TASK")
        signals = set(request.normalized_control_signals)
        for signal in _CONTROL_PRECEDENCE:
            if signal in signals:
                return TypedMailboxDecision(intent=_CONTROL_INTENT[signal],
                                            reason_code=f"CONTROL_{signal.value}",
                                            confidence=1.0,
                                            source="DETERMINISTIC_CONTROL")
        model_input = MailboxClassifierInput(
            participant_key_fingerprint=request.participant_key.fingerprint,
            observation_id=request.observation_id, content_ref=request.content_ref,
            active_task_id=active.task_id, allowed_intents=tuple(MailboxIntent),
            facts=request.classifier_facts)
        decision = self.llm_classifier.classify_mailbox(model_input)
        if (decision.source != "TYPED_LLM"
                or decision.intent not in model_input.allowed_intents):
            raise ContractMismatch("typed classifier returned an invalid decision")
        return decision
