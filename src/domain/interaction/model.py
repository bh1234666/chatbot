"""Closed V5 channel-interaction values (REQ-0888..REQ-0942)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import base64
import binascii
import hashlib
import json
import re
from typing import Any, Mapping


class InteractionValidationError(ValueError):
    pass


class PatrolClaimUnavailable(InteractionValidationError):
    """The durable candidates already belong to another claim or terminal result."""


def _text(value: str, name: str, maximum: int = 4096, *, empty: bool = False) -> str:
    if type(value) is not str or len(value) > maximum or (not empty and not value):
        raise InteractionValidationError(f"{name} is outside its declared bounds")
    return value


def _integer(value: int, name: str, maximum: int = 2**63 - 1) -> int:
    if type(value) is not int or value < 0 or value > maximum:
        raise InteractionValidationError(f"{name} is outside its declared bounds")
    return value


def _time(value: datetime, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise InteractionValidationError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _hash(value: str, name: str) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
        raise InteractionValidationError(f"{name} must be SHA-256")
    return value.lower()


def version_pinned_identity(value: str, name: str) -> str:
    _text(value, name, 500)
    if re.fullmatch(r"[A-Za-z0-9_.:-]+(?:@|/)[0-9]+(?:\.[0-9]+){0,3}", value) is None:
        raise InteractionValidationError(f"{name} must include an exact numeric version")
    return value


def canonical_hash(value: Any) -> str:
    body = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=lambda item: item.value if isinstance(item, Enum) else str(item))
    return hashlib.sha256(body.encode()).hexdigest()


class ConversationKind(str, Enum):
    GROUP = "group"
    PRIVATE = "private"


class ObservationPartKind(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    VOICE = "voice"
    VIDEO = "video"
    REACTION = "reaction"
    MENTION = "mention"
    REPLY = "reply"
    OPAQUE_UNTRUSTED = "opaque_untrusted"


class PolicyAction(str, Enum):
    OBSERVE_ONLY = "OBSERVE_ONLY"
    ACTIVATE_NEW_TASK = "ACTIVATE_NEW_TASK"
    APPEND_TASK = "APPEND_TASK"
    STEER_TASK = "STEER_TASK"
    CANCEL_TASK = "CANCEL_TASK"
    REPLACE_TASK = "REPLACE_TASK"
    NEW_TASK = "NEW_TASK"
    ACK_ONLY = "ACK_ONLY"
    CONTROL_COMMAND = "CONTROL_COMMAND"
    PATROL_CANDIDATE = "PATROL_CANDIDATE"
    DENY = "DENY"


class MailboxClassification(str, Enum):
    APPEND_CONTEXT = "APPEND_CONTEXT"
    STEER_GOAL = "STEER_GOAL"
    REPLACE_CONSTRAINTS = "REPLACE_CONSTRAINTS"
    CANCEL = "CANCEL"
    NEW_TASK = "NEW_TASK"
    ACK_ONLY = "ACK_ONLY"


class DeliveryStatus(str, Enum):
    DRAFT = "DRAFT"
    VALIDATED = "VALIDATED"
    AUTHORIZED = "AUTHORIZED"
    QUEUED = "QUEUED"
    CLAIMED = "CLAIMED"
    DISPATCHED = "DISPATCHED"
    APPLIED = "APPLIED"
    CONFIRMED_NOT_APPLIED = "CONFIRMED_NOT_APPLIED"
    UNKNOWN = "UNKNOWN"
    RECONCILING = "RECONCILING"
    CANCELED = "CANCELED"


class ReplyDraftStatus(str, Enum):
    DRAFT = "DRAFT"
    VALIDATED = "VALIDATED"
    REJECTED = "REJECTED"


class ProviderOutcome(str, Enum):
    APPLIED = "APPLIED"
    CONFIRMED_NOT_APPLIED = "CONFIRMED_NOT_APPLIED"
    UNKNOWN = "UNKNOWN"


class ContextLaneKind(str, Enum):
    GROUP_SHARED = "GROUP_SHARED"
    PARTICIPANT_PRIVATE = "PARTICIPANT_PRIVATE"
    TASK_WORK = "TASK_WORK"
    MAILBOX = "MAILBOX"
    FEEDBACK = "FEEDBACK"
    DELIVERY = "DELIVERY"


@dataclass(frozen=True, slots=True)
class ConversationSelector:
    channel_kind: str
    endpoint_id: str
    conversation_kind: ConversationKind
    conversation_id: str

    def __post_init__(self) -> None:
        _text(self.channel_kind, "channel_kind", 64)
        _text(self.endpoint_id, "endpoint_id", 200)
        if type(self.conversation_kind) is not ConversationKind:
            raise InteractionValidationError("conversation_kind is not closed")
        _text(self.conversation_id, "conversation_id", 200)


@dataclass(frozen=True, slots=True)
class ContextScope:
    lane: ContextLaneKind
    selector: ConversationSelector
    participant_id: str | None = None
    task_id: str | None = None

    def __post_init__(self) -> None:
        if type(self.lane) is not ContextLaneKind:
            raise InteractionValidationError("context lane is not closed")
        if self.lane is ContextLaneKind.PARTICIPANT_PRIVATE:
            _text(self.participant_id or "", "participant_id", 200)
        elif self.participant_id is not None:
            raise InteractionValidationError("participant identity cannot alias a non-private lane")
        if self.lane in (ContextLaneKind.TASK_WORK, ContextLaneKind.MAILBOX):
            _text(self.task_id or "", "task_id", 200)


@dataclass(frozen=True, slots=True)
class ObservationPart:
    kind: ObservationPartKind
    content_hash: str
    text: str | None = None
    artifact_ref: str | None = None
    opaque_kind: str | None = None
    raw_ref: str | None = None

    def __post_init__(self) -> None:
        if type(self.kind) is not ObservationPartKind:
            raise InteractionValidationError("part kind is not closed")
        _hash(self.content_hash, "content_hash")
        if self.text is not None:
            _text(self.text, "text", 32768, empty=True)
        if self.artifact_ref is not None:
            _text(self.artifact_ref, "artifact_ref", 500)
        if self.kind is ObservationPartKind.OPAQUE_UNTRUSTED:
            _text(self.opaque_kind or "", "opaque_kind", 64)
            _text(self.raw_ref or "", "raw_ref", 500)


@dataclass(frozen=True, slots=True)
class NormalizedObservation:
    observation_id: str
    deployment_id: str
    owner_scope: str
    selector: ConversationSelector
    participant_id: str
    is_self: bool
    is_bot: bool
    addressed_to: tuple[str, ...]
    parts: tuple[ObservationPart, ...]
    provider_message_id: str
    occurred_at: datetime
    raw_ref: str
    payload_hash: str
    event_class: str = "MESSAGE"
    participant_display_name: str | None = None

    def __post_init__(self) -> None:
        for name in ("observation_id", "deployment_id", "owner_scope", "participant_id",
                     "provider_message_id", "raw_ref"):
            _text(getattr(self, name), name, 500)
        if type(self.selector) is not ConversationSelector or self.event_class != "MESSAGE":
            raise InteractionValidationError("observation selector/event class is invalid")
        if type(self.is_self) is not bool or type(self.is_bot) is not bool:
            raise InteractionValidationError("sender flags must be boolean")
        if type(self.addressed_to) is not tuple or len(self.addressed_to) > 64:
            raise InteractionValidationError("addressed_to is outside bounds")
        if type(self.parts) is not tuple or not 1 <= len(self.parts) <= 128:
            raise InteractionValidationError("parts are outside bounds")
        _time(self.occurred_at, "occurred_at")
        _hash(self.payload_hash, "payload_hash")
        if self.participant_display_name is not None:
            _text(self.participant_display_name, "participant_display_name", 200, empty=True)


@dataclass(frozen=True, slots=True)
class InteractionPolicy:
    version: int
    participation_enabled: bool = True
    patrol_enabled: bool = False
    feedback_enabled: bool = False
    proactive_authority: bool = False
    quiet_window_satisfied: bool = False
    cooldown_satisfied: bool = False
    quota_available: bool = False
    cooldown_seconds: int = 0
    daily_limit: int = 0
    mention_strategy: str = "sender"
    feedback_mode: str = "off"
    quiet_window_seconds: int = 0

    def __post_init__(self) -> None:
        _integer(self.version, "policy.version")
        for name in ("participation_enabled", "patrol_enabled", "feedback_enabled",
                     "proactive_authority", "quiet_window_satisfied",
                     "cooldown_satisfied", "quota_available"):
            if type(getattr(self, name)) is not bool:
                raise InteractionValidationError(f"{name} must be boolean")
        _integer(self.cooldown_seconds, "cooldown_seconds", 86400)
        _integer(self.daily_limit, "daily_limit", 1000)
        _integer(self.quiet_window_seconds, "quiet_window_seconds", 86400)
        if self.mention_strategy not in ("llm", "sender", "none"):
            raise InteractionValidationError("mention_strategy is not closed")
        if self.feedback_mode not in ("off", "milestones", "social"):
            raise InteractionValidationError("feedback_mode is not closed")

    def patrol_gate(self) -> tuple[bool, str]:
        checks = ((self.participation_enabled, "PARTICIPATION_DISABLED"),
                  (self.patrol_enabled, "PATROL_DISABLED"),
                  (self.quiet_window_satisfied, "QUIET_WINDOW"),
                  (self.cooldown_satisfied, "COOLDOWN"),
                  (self.quota_available and self.daily_limit > 0, "QUOTA"),
                  (self.proactive_authority, "PROACTIVE_AUTHORITY"))
        return next(((False, reason) for allowed, reason in checks if not allowed),
                    (True, "ELIGIBLE"))


@dataclass(frozen=True, slots=True)
class PinnedChannelEndpoint:
    channel_kind: str
    endpoint_id: str
    bot_identity: str
    plugin_id: str
    plugin_version: str
    capability_fingerprint: str
    active: bool = True

    def __post_init__(self) -> None:
        for name in ("channel_kind", "endpoint_id", "bot_identity", "plugin_id", "plugin_version"):
            _text(getattr(self, name), name, 200)
        _hash(self.capability_fingerprint, "capability_fingerprint")
        if type(self.active) is not bool:
            raise InteractionValidationError("endpoint active must be boolean")


@dataclass(frozen=True, slots=True)
class ContextProjection:
    scope: ContextScope
    source_ref: str
    content_ref: str
    payload_hash: str

    def __post_init__(self) -> None:
        if type(self.scope) is not ContextScope:
            raise InteractionValidationError("context projection scope is invalid")
        _text(self.source_ref, "source_ref", 500)
        _text(self.content_ref, "content_ref", 500)
        _hash(self.payload_hash, "payload_hash")


@dataclass(frozen=True, slots=True)
class ProviderCallbackEnvelope:
    provider_payload_base64: str
    provider_content_type: str
    payload_hash: str
    provider_event_hint: str | None = None
    occurred_at: datetime | None = None

    def __post_init__(self) -> None:
        _text(self.provider_payload_base64, "provider_payload_base64", 5_592_408)
        if self.provider_content_type not in {
                "application/json", "application/octet-stream",
                "application/x-www-form-urlencoded", "text/plain", "application/cbor"}:
            raise InteractionValidationError("provider content type is unsupported")
        _hash(self.payload_hash, "payload_hash")
        if self.provider_event_hint is not None:
            _text(self.provider_event_hint, "provider_event_hint", 128)
            if re.fullmatch(r"[A-Za-z0-9._:-]+", self.provider_event_hint) is None:
                raise InteractionValidationError("provider_event_hint is invalid")
        if self.occurred_at is not None:
            _time(self.occurred_at, "occurred_at")
        try:
            decoded = base64.b64decode(self.provider_payload_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise InteractionValidationError("provider payload base64 is invalid") from exc
        if not decoded or len(decoded) > 4 * 1024 * 1024:
            raise InteractionValidationError("decoded provider payload is outside bounds")
        if hashlib.sha256(decoded).hexdigest() != self.payload_hash.lower():
            raise InteractionValidationError("decoded provider payload hash differs")

    def decoded_bytes(self) -> bytes:
        return base64.b64decode(self.provider_payload_base64, validate=True)


@dataclass(frozen=True, slots=True)
class CallbackAuthenticationContext:
    authentication_id: str
    deployment_id: str
    owner_scope: str
    channel_kind: str
    endpoint_id: str
    key_id: str
    nonce_hash: str
    request_hash: str

    def __post_init__(self) -> None:
        for name in ("authentication_id", "deployment_id", "owner_scope", "channel_kind",
                     "endpoint_id", "key_id"):
            _text(getattr(self, name), name, 500)
        _hash(self.nonce_hash, "nonce_hash")
        _hash(self.request_hash, "request_hash")


CallbackAuthentication = CallbackAuthenticationContext


@dataclass(frozen=True, slots=True)
class ProtectedRawPayload:
    raw_ref: str
    payload_hash: str
    provider_content_type: str
    provider_event_hint: str | None = None

    def __post_init__(self) -> None:
        _text(self.raw_ref, "raw_ref", 500)
        _hash(self.payload_hash, "payload_hash")
        _text(self.provider_content_type, "provider_content_type", 100)


@dataclass(frozen=True, slots=True)
class RawCallbackCommand:
    endpoint: PinnedChannelEndpoint
    envelope: ProviderCallbackEnvelope
    authentication: CallbackAuthenticationContext
    correlation_id: str

    def __post_init__(self) -> None:
        if (type(self.endpoint) is not PinnedChannelEndpoint or
                type(self.envelope) is not ProviderCallbackEnvelope or
                type(self.authentication) is not CallbackAuthenticationContext):
            raise InteractionValidationError("raw callback command is not typed")
        _text(self.correlation_id, "correlation_id", 128)
        if (self.authentication.endpoint_id != self.endpoint.endpoint_id or
                self.authentication.channel_kind != self.endpoint.channel_kind):
            raise InteractionValidationError("raw callback endpoint binding differs")


@dataclass(frozen=True, slots=True)
class FeedbackRateState:
    task_id: str
    policy_version: int
    emitted_count: int
    next_eligible_at: datetime

    def __post_init__(self) -> None:
        _text(self.task_id, "task_id", 200)
        _integer(self.policy_version, "policy_version")
        _integer(self.emitted_count, "emitted_count", 1000000)
        _time(self.next_eligible_at, "next_eligible_at")


@dataclass(frozen=True, slots=True)
class InteractionPolicyDecision:
    decision_id: str
    observation_id: str
    action: PolicyAction
    reason_code: str
    policy_version: int
    conversation_scope: ConversationSelector
    participant_scope: ContextScope
    mailbox_classification: MailboxClassification | None = None

    def __post_init__(self) -> None:
        _text(self.decision_id, "decision_id", 500)
        _text(self.observation_id, "observation_id", 500)
        if type(self.action) is not PolicyAction:
            raise InteractionValidationError("policy action is not closed")
        _text(self.reason_code, "reason_code", 200)
        _integer(self.policy_version, "policy_version")
        if (type(self.conversation_scope) is not ConversationSelector or
                type(self.participant_scope) is not ContextScope or
                self.participant_scope.lane is not ContextLaneKind.PARTICIPANT_PRIVATE or
                self.participant_scope.selector != self.conversation_scope):
            raise InteractionValidationError("policy participant scope is not exact")
        if ((self.action is PolicyAction.CONTROL_COMMAND) !=
                (type(self.mailbox_classification) is MailboxClassification)):
            raise InteractionValidationError("control command classification binding differs")


@dataclass(frozen=True, slots=True)
class ObservationWindow:
    window_ref: str
    selector: ConversationSelector
    candidate_observation_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _text(self.window_ref, "window_ref", 4096)
        if type(self.selector) is not ConversationSelector:
            raise InteractionValidationError("observation window selector is invalid")
        if (type(self.candidate_observation_ids) is not tuple or
                not 1 <= len(self.candidate_observation_ids) <= 128 or
                len(set(self.candidate_observation_ids)) != len(self.candidate_observation_ids)):
            raise InteractionValidationError("observation window candidates must be bounded and unique")
        for candidate in self.candidate_observation_ids:
            _text(candidate, "candidate_observation_id", 500)


@dataclass(frozen=True, slots=True)
class ObservationClaim:
    claim_id: str
    selector: ConversationSelector
    candidate_observation_ids: tuple[str, ...]
    claim_epoch: int
    lease_expires_at: datetime

    def __post_init__(self) -> None:
        if not self.candidate_observation_ids or len(self.candidate_observation_ids) > 128:
            raise InteractionValidationError("claim candidates are outside bounds")
        if len(set(self.candidate_observation_ids)) != len(self.candidate_observation_ids):
            raise InteractionValidationError("claim candidates must be unique")
        _integer(self.claim_epoch, "claim_epoch")
        _time(self.lease_expires_at, "lease_expires_at")


@dataclass(frozen=True, slots=True)
class ReplyMentionDecision:
    decision_id: str
    claim_id: str
    action: str
    reason_code: str
    confidence: float
    target_observation_id: str | None = None
    target_participant_id: str | None = None

    def validate_against(self, claim: ObservationClaim,
                         observations: Mapping[str, NormalizedObservation]) -> None:
        if self.claim_id != claim.claim_id or self.action not in ("SILENT", "REPLY"):
            raise InteractionValidationError("reply decision does not match claim")
        if self.action == "SILENT":
            if self.target_observation_id is not None or self.target_participant_id is not None:
                raise InteractionValidationError("silent decision cannot target")
            return
        if self.target_observation_id not in claim.candidate_observation_ids:
            raise InteractionValidationError("reply target is outside claim")
        candidate = observations.get(self.target_observation_id)
        if candidate is None or candidate.participant_id != self.target_participant_id:
            raise InteractionValidationError("mention target is not the claimed sender")


@dataclass(frozen=True, slots=True)
class MessageCompositionInput:
    claim: ObservationClaim
    decision: ReplyMentionDecision
    observations: tuple[NormalizedObservation, ...]
    persona_ref: str
    policy_ref: str
    context_snapshot_ref: str
    context_snapshot_hash: str

    def __post_init__(self) -> None:
        if type(self.claim) is not ObservationClaim or type(self.decision) is not ReplyMentionDecision:
            raise InteractionValidationError("message composition claim/decision is invalid")
        if (type(self.observations) is not tuple or
                any(type(item) is not NormalizedObservation for item in self.observations)):
            raise InteractionValidationError("message composition observations are invalid")
        indexed = {item.observation_id: item for item in self.observations}
        if tuple(indexed) != self.claim.candidate_observation_ids:
            raise InteractionValidationError("message composition observations differ from claim")
        self.decision.validate_against(self.claim, indexed)
        for name in ("persona_ref", "policy_ref", "context_snapshot_ref"):
            _text(getattr(self, name), name, 500)
        _hash(self.context_snapshot_hash, "context_snapshot_hash")


@dataclass(frozen=True, slots=True)
class ContentCandidate:
    content_candidate_id: str
    claim_id: str
    decision_id: str
    target_observation_id: str
    target_participant_id: str
    persona_ref: str
    policy_ref: str
    context_snapshot_ref: str
    context_snapshot_hash: str
    source_observation_refs: tuple[str, ...]
    content_ref: str
    content_hash: str
    parts: tuple[ObservationPart, ...]
    composer_identity: str

    def __post_init__(self) -> None:
        for name in ("content_candidate_id", "claim_id", "decision_id",
                     "target_observation_id", "target_participant_id", "persona_ref",
                     "policy_ref", "context_snapshot_ref", "content_ref",
                     ):
            _text(getattr(self, name), name, 500)
        version_pinned_identity(self.composer_identity, "composer_identity")
        _hash(self.context_snapshot_hash, "context_snapshot_hash")
        _hash(self.content_hash, "content_hash")
        if (type(self.source_observation_refs) is not tuple or
                not 1 <= len(self.source_observation_refs) <= 128 or
                len(set(self.source_observation_refs)) != len(self.source_observation_refs)):
            raise InteractionValidationError("source observation refs are outside bounds")
        if type(self.parts) is not tuple or not 1 <= len(self.parts) <= 128:
            raise InteractionValidationError("candidate parts are outside bounds")
        if canonical_hash(tuple((part.kind.value, part.content_hash, part.text,
                                 part.artifact_ref) for part in self.parts)) != self.content_hash:
            raise InteractionValidationError("candidate parts do not match content_hash")

    def validate_claim_binding(self, claim: ObservationClaim,
                               decision: ReplyMentionDecision) -> None:
        if (decision.action != "REPLY" or self.claim_id != claim.claim_id or
                self.decision_id != decision.decision_id or
                self.target_observation_id != decision.target_observation_id or
                self.target_participant_id != decision.target_participant_id or
                self.target_observation_id not in claim.candidate_observation_ids or
                self.source_observation_refs != claim.candidate_observation_ids):
            raise InteractionValidationError("content candidate claim binding differs")


@dataclass(frozen=True, slots=True)
class ReplyDraft:
    reply_draft_id: str
    content_candidate_id: str
    claim_id: str
    decision_id: str
    target_observation_id: str
    target_participant_id: str
    persona_ref: str
    policy_ref: str
    context_snapshot_ref: str
    content_ref: str
    content_hash: str
    parts: tuple[ObservationPart, ...]
    validation_ref: str
    status: ReplyDraftStatus

    def __post_init__(self) -> None:
        for name in ("reply_draft_id", "content_candidate_id", "claim_id", "decision_id",
                     "target_observation_id", "target_participant_id", "persona_ref",
                     "policy_ref", "context_snapshot_ref", "content_ref", "validation_ref"):
            _text(getattr(self, name), name, 500)
        _hash(self.content_hash, "content_hash")
        if type(self.status) is not ReplyDraftStatus:
            raise InteractionValidationError("reply draft status is not closed")
        if type(self.parts) is not tuple or not 1 <= len(self.parts) <= 128:
            raise InteractionValidationError("reply draft parts are outside bounds")
        if canonical_hash(tuple((part.kind.value, part.content_hash, part.text,
                                 part.artifact_ref) for part in self.parts)) != self.content_hash:
            raise InteractionValidationError("reply draft parts do not match content_hash")

    def validate_candidate(self, candidate: ContentCandidate) -> None:
        if (self.content_candidate_id, self.claim_id, self.decision_id,
                self.target_observation_id, self.target_participant_id, self.persona_ref,
                self.policy_ref, self.context_snapshot_ref, self.content_ref,
                self.content_hash, self.parts) != (
                    candidate.content_candidate_id, candidate.claim_id, candidate.decision_id,
                    candidate.target_observation_id, candidate.target_participant_id,
                    candidate.persona_ref, candidate.policy_ref,
                    candidate.context_snapshot_ref, candidate.content_ref,
                    candidate.content_hash, candidate.parts):
            raise InteractionValidationError("reply draft substituted candidate binding")


@dataclass(frozen=True, slots=True)
class TaskMailboxMessage:
    mailbox_message_id: str
    task_id: str
    goal_revision: int
    task_revision: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    observation_id: str
    participant_scope: ContextScope
    classification: MailboxClassification
    content_ref: str
    queue_sequence: int
    client_message_id: str
    payload_hash: str
    mode: str = "INTERACTION"
    status: str = "QUEUED"

    def __post_init__(self) -> None:
        for name in ("goal_revision", "task_revision", "activation_epoch", "lease_epoch",
                     "fencing_token", "queue_sequence"):
            _integer(getattr(self, name), name)
        if type(self.classification) is not MailboxClassification:
            raise InteractionValidationError("mailbox classification is not closed")
        for name in ("mailbox_message_id", "task_id", "observation_id", "content_ref",
                     "client_message_id", "mode", "status"):
            _text(getattr(self, name), name, 500)
        if (type(self.participant_scope) is not ContextScope or
                self.participant_scope.lane is not ContextLaneKind.PARTICIPANT_PRIVATE):
            raise InteractionValidationError("mailbox participant scope must be the full private key")
        _hash(self.payload_hash, "payload_hash")

    def to_agent_runtime_item(self) -> dict[str, Any]:
        return {"mailbox_item_id": self.mailbox_message_id, "task_id": self.task_id,
                "goal_revision": self.goal_revision, "task_revision": self.task_revision,
                "activation_epoch": self.activation_epoch, "lease_epoch": self.lease_epoch,
                "fencing_token": self.fencing_token, "action": self.classification.value,
                "observation_id": self.observation_id,
                "participant_scope": {
                    "channel_kind": self.participant_scope.selector.channel_kind,
                    "endpoint_id": self.participant_scope.selector.endpoint_id,
                    "conversation_kind": self.participant_scope.selector.conversation_kind.value,
                    "conversation_id": self.participant_scope.selector.conversation_id,
                    "participant_id": self.participant_scope.participant_id,
                },
                "content_ref": self.content_ref, "queue_sequence": self.queue_sequence,
                "client_message_id": self.client_message_id,
                "payload_hash": self.payload_hash, "mode": self.mode,
                "status": self.status}

    def matches(self, *, goal_revision: int, task_revision: int, activation_epoch: int,
                lease_epoch: int, fencing_token: int) -> bool:
        return (self.goal_revision, self.task_revision, self.activation_epoch,
                self.lease_epoch, self.fencing_token) == (
                    goal_revision, task_revision, activation_epoch, lease_epoch, fencing_token)


@dataclass(frozen=True, slots=True)
class PublicProgressFact:
    fact_id: str
    task_id: str
    activation_epoch: int
    state: str
    kind: str
    public_payload: Mapping[str, Any]
    occurred_at: datetime
    source_event_ref: str

    def __post_init__(self) -> None:
        for name in ("fact_id", "task_id", "state", "kind", "source_event_ref"):
            _text(getattr(self, name), name, 500)
        if self.state not in {"ACCEPTED", "RUNNING", "WAITING", "RECOVERING",
                              "COMPLETED", "FAILED", "CANCELED"}:
            raise InteractionValidationError("public progress state is not closed")
        _integer(self.activation_epoch, "activation_epoch")
        if type(self.public_payload) is not dict:
            raise InteractionValidationError("public progress payload must be a closed object")
        if set(self.public_payload).difference({"message", "outcome_ref", "artifact_refs", "limitations"}):
            raise InteractionValidationError("public progress payload has undeclared fields")
        message = self.public_payload.get("message")
        if message is not None:
            _text(message, "public progress message", 500)
        _time(self.occurred_at, "occurred_at")


@dataclass(frozen=True, slots=True)
class FeedbackDecision:
    decision_id: str
    task_id: str
    action: str
    reason_code: str
    message: str
    fact_refs: tuple[str, ...]
    policy_version: int

    def __post_init__(self) -> None:
        for name in ("decision_id", "task_id", "reason_code"):
            _text(getattr(self, name), name, 500)
        if self.action not in {"SILENT", "EMIT"}:
            raise InteractionValidationError("feedback action is not closed")
        if (type(self.fact_refs) is not tuple or len(self.fact_refs) > 64 or
                len(set(self.fact_refs)) != len(self.fact_refs)):
            raise InteractionValidationError("feedback fact refs are outside bounds")
        for reference in self.fact_refs:
            _text(reference, "feedback fact ref", 500)
        _integer(self.policy_version, "policy_version")
        if self.action == "EMIT":
            _text(self.message, "feedback message", 500)
            if not self.fact_refs:
                raise InteractionValidationError("EMIT requires fact refs")
        elif self.message or self.fact_refs:
            raise InteractionValidationError("SILENT cannot carry message or fact refs")


@dataclass(frozen=True, slots=True)
class PersonaLabelBinding:
    label_id: str
    persona_id: str
    persona_version: int
    channel_kind: str
    conversation_scope: ConversationSelector
    display_label: str
    status: str

    @property
    def authorities(self) -> frozenset[str]:
        return frozenset()


@dataclass(frozen=True, slots=True)
class DeliveryIntent:
    delivery_intent_id: str
    owner_scope: str
    selector: ConversationSelector
    recipient_id: str
    authority_mode: str
    parts: tuple[ObservationPart, ...]
    reply_to_observation_id: str | None
    mention_targets: tuple[str, ...]
    source_refs: tuple[str, ...]
    policy_ref: str
    idempotency_key: str
    status: DeliveryStatus = DeliveryStatus.DRAFT
    version: int = 0
    schema_version: str = "delivery-intent/1.1"
    endpoint_id: str | None = None
    claim_id: str | None = None
    decision_id: str | None = None
    reply_draft_id: str | None = None
    target_observation_id: str | None = None
    target_participant_id: str | None = None
    persona_ref: str | None = None
    policy_version: int | None = None
    context_snapshot_ref: str | None = None
    content_ref: str | None = None
    content_hash: str | None = None

    def __post_init__(self) -> None:
        for name in ("delivery_intent_id", "owner_scope", "recipient_id", "authority_mode",
                     "policy_ref", "idempotency_key", "schema_version"):
            _text(getattr(self, name), name, 500)
        if type(self.selector) is not ConversationSelector or type(self.status) is not DeliveryStatus:
            raise InteractionValidationError("delivery selector/status is invalid")
        if type(self.parts) is not tuple or not 1 <= len(self.parts) <= 128:
            raise InteractionValidationError("delivery parts are outside bounds")
        if type(self.mention_targets) is not tuple or len(self.mention_targets) > 64:
            raise InteractionValidationError("mention targets are outside bounds")
        if len(set(self.mention_targets)) != len(self.mention_targets):
            raise InteractionValidationError("mention targets must be unique")
        _integer(self.version, "delivery version")
        if self.endpoint_id != self.selector.endpoint_id:
            raise InteractionValidationError("delivery endpoint_id differs from selector")
        proactive = (self.claim_id, self.decision_id, self.reply_draft_id,
                     self.target_observation_id, self.target_participant_id,
                     self.persona_ref, self.policy_version, self.context_snapshot_ref,
                     self.content_ref, self.content_hash)
        if self.authority_mode == "PROACTIVE_GRANT":
            if any(item is None for item in proactive):
                raise InteractionValidationError("proactive delivery bindings are incomplete")
            for name in ("claim_id", "decision_id", "reply_draft_id",
                         "target_observation_id", "target_participant_id", "persona_ref",
                         "context_snapshot_ref", "content_ref"):
                _text(getattr(self, name) or "", name, 500)
            _integer(self.policy_version, "policy_version")
            _hash(self.content_hash or "", "content_hash")
            if self.reply_to_observation_id != self.target_observation_id:
                raise InteractionValidationError("proactive reply target differs")
            expected_hash = canonical_hash(tuple((part.kind.value, part.content_hash,
                                                  part.text, part.artifact_ref)
                                                 for part in self.parts))
            if (self.recipient_id != self.target_participant_id or
                    self.mention_targets != (self.target_participant_id,) or
                    self.content_hash != expected_hash or
                    self.content_ref != f"content:{expected_hash}" or
                    self.source_refs != (self.decision_id, self.claim_id,
                                         self.reply_draft_id)):
                raise InteractionValidationError("proactive recipient/content/source binding differs")
        elif any(item is not None for item in proactive):
            raise InteractionValidationError("non-proactive delivery has proactive-only fields")

    @classmethod
    def from_validated_reply_draft(cls, *, delivery_intent_id: str,
                                   owner_scope: str, selector: ConversationSelector,
                                   recipient_id: str, draft: ReplyDraft,
                                   policy_version: int,
                                   source_refs: tuple[str, ...],
                                   idempotency_key: str) -> "DeliveryIntent":
        if draft.status is not ReplyDraftStatus.VALIDATED:
            raise InteractionValidationError("only VALIDATED ReplyDraft can create proactive intent")
        return cls(
            delivery_intent_id, owner_scope, selector, recipient_id,
            "PROACTIVE_GRANT", draft.parts, draft.target_observation_id,
            (draft.target_participant_id,), source_refs, draft.policy_ref,
            idempotency_key, endpoint_id=selector.endpoint_id,
            claim_id=draft.claim_id, decision_id=draft.decision_id,
            reply_draft_id=draft.reply_draft_id,
            target_observation_id=draft.target_observation_id,
            target_participant_id=draft.target_participant_id,
            persona_ref=draft.persona_ref, policy_version=policy_version,
            context_snapshot_ref=draft.context_snapshot_ref,
            content_ref=draft.content_ref, content_hash=draft.content_hash)

    def transition(self, target: DeliveryStatus) -> "DeliveryIntent":
        allowed = {DeliveryStatus.DRAFT: {DeliveryStatus.VALIDATED, DeliveryStatus.CANCELED},
                   DeliveryStatus.VALIDATED: {DeliveryStatus.AUTHORIZED, DeliveryStatus.CANCELED},
                   DeliveryStatus.AUTHORIZED: {DeliveryStatus.QUEUED, DeliveryStatus.CANCELED},
                   DeliveryStatus.QUEUED: {DeliveryStatus.CLAIMED, DeliveryStatus.CANCELED},
                   DeliveryStatus.CLAIMED: {DeliveryStatus.DISPATCHED, DeliveryStatus.CONFIRMED_NOT_APPLIED},
                   DeliveryStatus.DISPATCHED: {DeliveryStatus.APPLIED, DeliveryStatus.CONFIRMED_NOT_APPLIED, DeliveryStatus.UNKNOWN},
                   DeliveryStatus.UNKNOWN: {DeliveryStatus.RECONCILING},
                   DeliveryStatus.RECONCILING: {DeliveryStatus.APPLIED, DeliveryStatus.CONFIRMED_NOT_APPLIED, DeliveryStatus.UNKNOWN}}
        if target not in allowed.get(self.status, set()):
            raise InteractionValidationError("invalid delivery transition")
        values = {name: getattr(self, name) for name in self.__slots__}
        values.update(status=target, version=self.version + 1)
        return DeliveryIntent(**values)


@dataclass(frozen=True, slots=True)
class ProviderAttempt:
    effect_id: str
    attempt_no: int
    delivery_intent_id: str
    idempotency_key: str
    lease_epoch: int
    fencing_token: int
    recipient_id: str
    request_hash: str

    def __post_init__(self) -> None:
        for name in ("effect_id", "delivery_intent_id", "idempotency_key", "recipient_id"):
            _text(getattr(self, name), name, 500)
        for name in ("attempt_no", "lease_epoch", "fencing_token"):
            _integer(getattr(self, name), name)
        if self.attempt_no < 1:
            raise InteractionValidationError("attempt_no starts at one")
        _hash(self.request_hash, "request_hash")


@dataclass(frozen=True, slots=True)
class ProviderReceipt:
    effect_id: str
    attempt_no: int
    outcome: ProviderOutcome
    observed_at: datetime
    raw_response_hash: str

    def __post_init__(self) -> None:
        _text(self.effect_id, "effect_id", 500)
        if type(self.outcome) is not ProviderOutcome:
            raise InteractionValidationError("provider outcome is not closed")
        _integer(self.attempt_no, "attempt_no")
        _time(self.observed_at, "observed_at")
        _hash(self.raw_response_hash, "raw_response_hash")


@dataclass(frozen=True, slots=True)
class InteractionSpan:
    trace_id: str
    span_id: str
    name: str
    workload_class: str
    started_at: datetime
    ended_at: datetime
    outcome: str
    attributes: tuple[tuple[str, str], ...] = ()

    @property
    def duration_ms(self) -> float:
        return max(0.0, (self.ended_at - self.started_at).total_seconds() * 1000)


@dataclass(frozen=True, slots=True)
class InteractionHealth:
    normal_short_slo_ms: int = 30000
    spans: tuple[InteractionSpan, ...] = ()
    slo_misses: int = 0
    semantics_changed: bool = False
