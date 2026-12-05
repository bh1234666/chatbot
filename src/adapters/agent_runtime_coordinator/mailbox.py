"""Owner-backed exact active-task index and bounded typed classifier adapter."""

from __future__ import annotations

from typing import Any, Mapping, Protocol

from src.domain.agent_runtime import (
    ActiveTaskBinding, MailboxClassifierInput, MailboxIntent,
    ParticipantConversationKey, TaskMailboxItem, TypedMailboxDecision,
)
from src.domain.agent_runtime.errors import ContractMismatch, StaleFence


class ParticipantTaskBindingRecordPort(Protocol):
    """CMP-02 record boundary keyed by the complete canonical key mapping."""

    def get_exact(self, key: Mapping[str, str]) -> ActiveTaskBinding | None: ...
    def put_exact(self, key: Mapping[str, str], value: ActiveTaskBinding) -> None: ...
    def delete_exact(self, key: Mapping[str, str], expected_task_id: str) -> bool: ...
    def reserve_and_append_exact(self, key: Mapping[str, str],
                                 expected: ActiveTaskBinding,
                                 item: TaskMailboxItem) -> tuple[ActiveTaskBinding, TaskMailboxItem]: ...


class MailboxDecisionModelPort(Protocol):
    def classify(self, value: MailboxClassifierInput) -> Mapping[str, Any]: ...


class OwnerBackedActiveTaskIndex:
    """Exact full-key adapter; no participant-only or fuzzy method exists."""

    def __init__(self, records: ParticipantTaskBindingRecordPort) -> None:
        self.records = records

    def find_active_task(self,
                         key: ParticipantConversationKey) -> ActiveTaskBinding | None:
        value = self.records.get_exact(key.as_mapping())
        if value is not None and value.participant_key != key:
            raise ContractMismatch("active-task record aliased another participant key")
        return value

    def bind_active_task(self, value: ActiveTaskBinding) -> ActiveTaskBinding:
        prior = self.find_active_task(value.participant_key)
        if prior is not None and prior.task_id != value.task_id:
            raise StaleFence("participant conversation already binds another active task")
        self.records.put_exact(value.participant_key.as_mapping(), value)
        stored = self.find_active_task(value.participant_key)
        if stored != value:
            raise ContractMismatch("active-task binding did not round-trip losslessly")
        return value

    def clear_active_task(self, key: ParticipantConversationKey,
                          expected_task_id: str) -> bool:
        return self.records.delete_exact(key.as_mapping(), expected_task_id)

    def reserve_and_append(self, binding: ActiveTaskBinding,
                           item: TaskMailboxItem, mailbox: Any = None
                           ) -> tuple[ActiveTaskBinding, TaskMailboxItem]:
        if item.queue_sequence != binding.next_queue_sequence:
            raise StaleFence("mailbox item did not reserve current next sequence")
        advanced, appended = self.records.reserve_and_append_exact(
            binding.participant_key.as_mapping(), binding, item)
        if (appended != item or advanced.task_id != binding.task_id or
                advanced.next_queue_sequence != binding.next_queue_sequence + 1):
            raise ContractMismatch("atomic mailbox append did not advance exact binding")
        return advanced, appended


class BoundedTypedLLMMailboxClassifier:
    """Strict adapter around a model proposal; it grants no authority."""

    def __init__(self, model: MailboxDecisionModelPort) -> None:
        self.model = model

    def classify_mailbox(self,
                         value: MailboxClassifierInput) -> TypedMailboxDecision:
        if value.allowed_intents != tuple(MailboxIntent):
            raise ContractMismatch("classifier input must allow exactly six intents")
        raw = self.model.classify(value)
        required = {"intent", "reason_code", "confidence"}
        if type(raw) is not dict or set(raw) != required:
            raise ContractMismatch("classifier output must be a closed typed object")
        try:
            intent = MailboxIntent(raw["intent"])
        except (TypeError, ValueError) as error:
            raise ContractMismatch("classifier intent is outside the closed enum") from error
        return TypedMailboxDecision(
            intent=intent, reason_code=raw["reason_code"],
            confidence=raw["confidence"], source="TYPED_LLM")
