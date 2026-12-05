"""Typed participant conversation identity and six-way mailbox classification."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Mapping

from .errors import ContractMismatch
from .model import canonical_hash, require_nonnegative, require_text


@dataclass(frozen=True, slots=True)
class ParticipantConversationKey:
    deployment_id: str
    owner_scope: str
    channel_kind: str
    endpoint_id: str
    conversation_kind: str
    conversation_id: str
    participant_id: str

    def __post_init__(self) -> None:
        for name in ("deployment_id", "owner_scope", "channel_kind", "endpoint_id",
                     "conversation_kind", "conversation_id", "participant_id"):
            require_text(getattr(self, name), name)
        if self.conversation_kind not in {"group", "private"}:
            raise ContractMismatch("conversation_kind must be group or private")
        if self.channel_kind != self.channel_kind.lower():
            raise ContractMismatch("channel_kind must be a stable lowercase identity")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ParticipantConversationKey":
        names = {"deployment_id", "owner_scope", "channel_kind", "endpoint_id",
                 "conversation_kind", "conversation_id", "participant_id"}
        if type(value) is not dict or set(value) != names:
            raise ContractMismatch("participant conversation key must be complete and closed")
        return cls(**value)

    def as_mapping(self) -> Mapping[str, str]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}

    @property
    def fingerprint(self) -> str:
        return canonical_hash(self.as_mapping())

    @property
    def participant_scope(self) -> str:
        return f"participant-conversation:{self.fingerprint}"


class MailboxIntent(StrEnum):
    APPEND = "APPEND"
    STEER = "STEER"
    REPLACE = "REPLACE"
    CANCEL = "CANCEL"
    NEW_WORK = "NEW_WORK"
    ACK = "ACK"


class MailboxClassification(StrEnum):
    APPEND_CONTEXT = "APPEND_CONTEXT"
    STEER_GOAL = "STEER_GOAL"
    REPLACE_CONSTRAINTS = "REPLACE_CONSTRAINTS"
    CANCEL = "CANCEL"
    NEW_TASK = "NEW_TASK"
    ACK_ONLY = "ACK_ONLY"


INTENT_CLASSIFICATION: Mapping[MailboxIntent, MailboxClassification] = {
    MailboxIntent.APPEND: MailboxClassification.APPEND_CONTEXT,
    MailboxIntent.STEER: MailboxClassification.STEER_GOAL,
    MailboxIntent.REPLACE: MailboxClassification.REPLACE_CONSTRAINTS,
    MailboxIntent.CANCEL: MailboxClassification.CANCEL,
    MailboxIntent.NEW_WORK: MailboxClassification.NEW_TASK,
    MailboxIntent.ACK: MailboxClassification.ACK_ONLY,
}


class DeterministicControlSignal(StrEnum):
    APPEND = "APPEND"
    STEER = "STEER"
    REPLACE = "REPLACE"
    CANCEL = "CANCEL"
    NEW_WORK = "NEW_WORK"
    ACK = "ACK"


CONTROL_PRECEDENCE: tuple[DeterministicControlSignal, ...] = (
    DeterministicControlSignal.CANCEL,
    DeterministicControlSignal.REPLACE,
    DeterministicControlSignal.STEER,
    DeterministicControlSignal.NEW_WORK,
    DeterministicControlSignal.ACK,
    DeterministicControlSignal.APPEND,
)


@dataclass(frozen=True, slots=True)
class ActiveTaskBinding:
    participant_key: ParticipantConversationKey
    task_id: str
    goal_revision: int
    task_revision: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    next_queue_sequence: int

    def __post_init__(self) -> None:
        require_text(self.task_id, "task_id")
        for name in ("goal_revision", "task_revision", "activation_epoch",
                     "lease_epoch", "fencing_token", "next_queue_sequence"):
            require_nonnegative(getattr(self, name), name)
        if self.next_queue_sequence < 1:
            raise ContractMismatch("next_queue_sequence must start at one")


@dataclass(frozen=True, slots=True)
class MailboxClassificationRequest:
    participant_key: ParticipantConversationKey
    observation_id: str
    content_ref: str
    payload_hash: str
    client_message_id: str
    normalized_control_signals: tuple[DeterministicControlSignal, ...] = ()
    classifier_facts: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        for name in ("observation_id", "content_ref", "payload_hash",
                     "client_message_id"):
            require_text(getattr(self, name), name)
        if len(self.classifier_facts) > 32:
            raise ContractMismatch("classifier facts must be bounded")
        if len(self.normalized_control_signals) != len(set(self.normalized_control_signals)):
            raise ContractMismatch("control signals must be unique")


@dataclass(frozen=True, slots=True)
class MailboxClassifierInput:
    participant_key_fingerprint: str
    observation_id: str
    content_ref: str
    active_task_id: str
    allowed_intents: tuple[MailboxIntent, ...]
    facts: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True, slots=True)
class TypedMailboxDecision:
    intent: MailboxIntent
    reason_code: str
    confidence: float
    source: str

    def __post_init__(self) -> None:
        require_text(self.reason_code, "reason_code")
        if type(self.confidence) not in {float, int} or not 0 <= self.confidence <= 1:
            raise ContractMismatch("classifier confidence must be within [0,1]")
        if self.source not in {"DETERMINISTIC_CONTROL", "TYPED_LLM", "NO_ACTIVE_TASK"}:
            raise ContractMismatch("classifier decision source is invalid")

    @property
    def classification(self) -> MailboxClassification:
        return INTENT_CLASSIFICATION[self.intent]


@dataclass(frozen=True, slots=True)
class ClassifiedMailboxItem:
    decision: TypedMailboxDecision
    mailbox_item_id: str
    task_id: str
    classification: MailboxClassification
    participant_key_fingerprint: str
    queue_sequence: int
    requires_task_work_apply: bool
