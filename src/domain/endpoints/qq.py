"""Closed CTR-QQ-01 inbound, administration and outbound delivery values."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import re
from typing import Any, Mapping

from .errors import ValidationError
from .model import canonical_hash, exact_bool, exact_hash, exact_int, exact_string, exact_time


class QQInboundEventType(str, Enum):
    SESSION = "session"
    GROUP = "group"
    MEMBER = "member"
    INBOUND_MESSAGE = "inbound_message"
    LOGIN_STATE = "login_state"
    PROVIDER_STATUS = "provider_status"


@dataclass(frozen=True, slots=True)
class QQInboundEnvelope:
    provider_event_id: str
    endpoint_id: str
    event_type: QQInboundEventType
    occurred_at: datetime
    payload: Mapping[str, Any]
    signature: str

    def __post_init__(self) -> None:
        exact_string(self.provider_event_id, "provider_event_id")
        exact_string(self.endpoint_id, "endpoint_id")
        if type(self.event_type) is not QQInboundEventType or type(self.payload) is not dict:
            raise ValidationError("QQ inbound type/payload is invalid")
        exact_time(self.occurred_at, "occurred_at")
        exact_string(self.signature, "signature", 1000)


class QQRecipientKind(str, Enum):
    GROUP = "group"
    PRIVATE = "private"


@dataclass(frozen=True, slots=True)
class QQRecipient:
    kind: QQRecipientKind
    recipient_id: str
    conversation_group_id: str | None = None

    def __post_init__(self) -> None:
        if type(self.kind) is not QQRecipientKind or re.fullmatch(r"[0-9]{1,32}", self.recipient_id) is None:
            raise ValidationError("QQ recipient is not a normalized decimal identity")
        if self.conversation_group_id is not None and re.fullmatch(r"[0-9]{1,32}", self.conversation_group_id) is None:
            raise ValidationError("conversation group identity is invalid")
        if self.kind is QQRecipientKind.GROUP and self.conversation_group_id is not None:
            raise ValidationError("group recipient cannot declare private conversation context")


class QQPartKind(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    VOICE = "voice"


@dataclass(frozen=True, slots=True)
class QQDeliveryPart:
    part_id: str
    kind: QQPartKind
    text: str | None = None
    artifact_id: str | None = None
    artifact_hash: str | None = None
    display_text: str | None = None

    def __post_init__(self) -> None:
        exact_string(self.part_id, "part_id")
        if type(self.kind) is not QQPartKind:
            raise ValidationError("QQ part kind is invalid")
        if self.kind is QQPartKind.TEXT:
            exact_string(self.text, "text", 200_000)
            if self.artifact_id is not None or self.artifact_hash is not None:
                raise ValidationError("text part cannot carry artifact authority")
        else:
            exact_string(self.artifact_id, "artifact_id")
            exact_hash(self.artifact_hash, "artifact_hash")
            if self.text is not None:
                raise ValidationError("media part cannot carry raw text payload")
        if self.display_text is not None:
            exact_string(self.display_text, "display_text", 2000, allow_empty=True)


@dataclass(frozen=True, slots=True)
class QQDeliveryRequest:
    request_id: str
    endpoint_id: str
    expected_endpoint_version: int
    recipient: QQRecipient
    reply_to: str | None
    mentions: tuple[str, ...]
    parts: tuple[QQDeliveryPart, ...]
    client_delivery_id: str
    approval_id: str | None
    source_output_id: str | None
    render_policy_version: str
    deadline: datetime
    supervised: bool
    human_confirmation_id: str | None

    def __post_init__(self) -> None:
        exact_string(self.request_id, "request_id", 128)
        exact_string(self.endpoint_id, "endpoint_id")
        exact_int(self.expected_endpoint_version, "expected_endpoint_version")
        if type(self.recipient) is not QQRecipient:
            raise ValidationError("recipient is invalid")
        if self.reply_to is not None:
            exact_string(self.reply_to, "reply_to")
        if (type(self.mentions) is not tuple or len(self.mentions) > 64
                or len(set(self.mentions)) != len(self.mentions)
                or any(re.fullmatch(r"all|[0-9]{1,32}", item) is None for item in self.mentions)):
            raise ValidationError("mentions must be explicit, bounded and unique")
        if type(self.parts) is not tuple or not 1 <= len(self.parts) <= 64:
            raise ValidationError("ordered QQ delivery parts are outside bounds")
        if len({item.part_id for item in self.parts}) != len(self.parts):
            raise ValidationError("QQ part identities must be unique")
        exact_string(self.client_delivery_id, "client_delivery_id")
        if len(self.client_delivery_id) < 8:
            raise ValidationError("client_delivery_id is too short")
        if self.approval_id is not None:
            exact_string(self.approval_id, "approval_id")
        if self.source_output_id is not None:
            exact_string(self.source_output_id, "source_output_id")
        exact_string(self.render_policy_version, "render_policy_version")
        exact_time(self.deadline, "deadline")
        exact_bool(self.supervised, "supervised")
        if self.human_confirmation_id is not None:
            exact_string(self.human_confirmation_id, "human_confirmation_id")

    @property
    def payload_hash(self) -> str:
        return canonical_hash({
            "endpoint_id": self.endpoint_id,
            "endpoint_version": self.expected_endpoint_version,
            "recipient": (self.recipient.kind.value, self.recipient.recipient_id,
                          self.recipient.conversation_group_id),
            "reply_to": self.reply_to, "mentions": self.mentions,
            "parts": tuple((part.part_id, part.kind.value, part.text, part.artifact_id,
                            part.artifact_hash, part.display_text) for part in self.parts),
            "render_policy_version": self.render_policy_version,
        })


class QQDeliveryOutcome(str, Enum):
    APPLIED = "applied"
    CONFIRMED_NOT_APPLIED = "confirmed_not_applied"
    UNKNOWN_SIDE_EFFECT = "unknown_side_effect"


@dataclass(frozen=True, slots=True)
class QQDeliveryReceipt:
    receipt_id: str
    attempt_id: str
    delivery_id: str
    endpoint_id: str
    endpoint_version: int
    request_hash: str
    outcome: QQDeliveryOutcome
    provider_action: str
    external_message_ids: tuple[str, ...]
    raw_response_hash: str
    observed_at: datetime
    retry_class: str

    def __post_init__(self) -> None:
        for name in ("receipt_id", "attempt_id", "delivery_id", "endpoint_id", "provider_action"):
            exact_string(getattr(self, name), name)
        exact_int(self.endpoint_version, "endpoint_version", 1)
        exact_hash(self.request_hash, "request_hash")
        if type(self.outcome) is not QQDeliveryOutcome:
            raise ValidationError("QQ receipt outcome is invalid")
        if type(self.external_message_ids) is not tuple or len(self.external_message_ids) > 64:
            raise ValidationError("external message identities are outside bounds")
        exact_hash(self.raw_response_hash, "raw_response_hash")
        exact_time(self.observed_at, "observed_at")
        if self.retry_class not in ("never", "same_business_key_bounded", "reconcile_only"):
            raise ValidationError("QQ retry class is invalid")
        if self.outcome is QQDeliveryOutcome.UNKNOWN_SIDE_EFFECT and self.retry_class != "reconcile_only":
            raise ValidationError("unknown QQ side effect must be reconcile-only")


class QQAdminAction(str, Enum):
    ENDPOINT_VERSION = "endpoint_version"
    LOGIN = "login"
    RECONNECT = "reconnect"
    GROUP_ARCHIVE_BINDING_POLICY = "group_archive_binding_policy"
    EMERGENCY_STOP = "emergency_stop"
    RECIPIENT_GRANT = "recipient_grant"
    RATE_APPROVAL = "rate_approval"
    DELIVERY_QUERY = "delivery_query"
    CANCEL = "cancel"

