"""QQ/OneBot V5 adapter. Provider details stop at ChannelAdapterPort."""

from __future__ import annotations
from datetime import datetime
import uuid
import json
import hashlib
from typing import Any, Mapping

from src.domain.interaction import *
from backend.qq_inbound_content import poke_notice, event_context, shared_cards, shared_card_text


class QQInteractionAdapter:
    channel_kind = "qq"
    plugin_id = "qq-onebot-raw"
    plugin_version = "5.0.1"
    capabilities = frozenset({"inbound.message", "inbound.private", "inbound.reply",
                              "mention.identity", "delivery.text", "delivery.mention",
                              "delivery.reply", "receipt.query", "patrol.scheduler"})
    capability_fingerprint = hashlib.sha256(
        "|".join(sorted(capabilities)).encode()).hexdigest()

    def __init__(self, *, endpoint_id: str, bot_identity: str,
                 provider: Any | None = None) -> None:
        if not endpoint_id or not bot_identity:
            raise InteractionValidationError("QQ endpoint and bot identity are required")
        self.endpoint_id = endpoint_id
        self.bot_identity = bot_identity
        self.provider = provider

    def classify_inbound(self, raw: Mapping[str, Any]) -> str:
        return "MESSAGE" if raw.get("post_type") == "message" or poke_notice(raw) else "NON_MESSAGE_META"

    def normalize_inbound(self, *, raw: Mapping[str, Any], deployment_id: str,
                          owner_scope: str, raw_ref: str, payload_hash: str,
                          authenticated: bool) -> NormalizedObservation:
        if not authenticated:
            raise InteractionValidationError("AUTHENTICATION_FAILED")
        if self.classify_inbound(raw) != "MESSAGE":
            raise InteractionValidationError("NON_MESSAGE_META")
        event = event_context(raw, payload_hash)
        if event and event.get('self_id') not in {None, self.bot_identity}:
            raise InteractionValidationError('OneBot event bot identity differs')
        message_type = ('group' if event['group_id'] else 'private') if event else raw.get("message_type")
        if message_type not in ("group", "private"):
            raise InteractionValidationError("QQ message_type is not closed")
        participant_id = event['actor_id'] if event else str(raw.get("user_id", ""))
        if not participant_id:
            raise InteractionValidationError("QQ sender is missing")
        sender_view = raw.get("sender") if type(raw.get("sender")) is dict else {}
        conversation_id = (event['group_id'] or event['actor_id']) if event else str(raw.get("group_id" if message_type == "group" else "user_id", ""))
        selector = ConversationSelector("qq", self.endpoint_id,
                                        ConversationKind(message_type), conversation_id)
        parts: list[ObservationPart] = []
        addressed_to: list[str] = []
        segments = raw.get("message")
        if event:
            # REACTION preserves the native event; it is not participant text
            # or a fabricated mention. addressed_to records its actual target.
            segments = [{'type': 'native_event', 'data': event}]
            addressed_to.append(event['target_id'])
        if type(segments) is not list or not 1 <= len(segments) <= 128:
            raise InteractionValidationError("QQ message segments are outside bounds")
        for index, segment in enumerate(segments):
            if type(segment) is not dict:
                segment = {"type": "malformed", "data": {"value_hash": canonical_hash(segment)}}
            kind, data = str(segment.get("type", "unknown")), segment.get("data", {})
            if type(data) is not dict:
                data = {"value_hash": canonical_hash(data)}
            digest = canonical_hash({"type": kind, "data": data})
            if kind == "text":
                text = str(data.get("text", ""))[:32768]
                parts.append(ObservationPart(ObservationPartKind.TEXT, digest, text=text))
            elif kind == 'native_event' and event:
                parts.append(ObservationPart(ObservationPartKind.REACTION, digest,
                    text=json.dumps(event, ensure_ascii=False), raw_ref=raw_ref))
            elif kind in {'json', 'xml', 'share'}:
                card = shared_cards({'message': [segment]})[0]
                card['segment_index'] = index
                parts.append(ObservationPart(ObservationPartKind.OPAQUE_UNTRUSTED, digest,
                    text=shared_card_text(card), opaque_kind=kind, raw_ref=f'{raw_ref}#segment-{index}'[:500]))
            elif kind == "at":
                target = str(data.get("qq", ""))
                if target:
                    addressed_to.append(target)
                parts.append(ObservationPart(ObservationPartKind.MENTION, digest,
                                             text=target[:200]))
            elif kind == "reply":
                reply_id = str(data.get("id") or data.get("message_id") or "")
                if not reply_id:
                    raise InteractionValidationError("QQ reply segment is missing message id")
                parts.append(ObservationPart(ObservationPartKind.REPLY, digest,
                                             text=reply_id[:200]))
            elif kind in ("image", "file", "record", "video"):
                mapped = {"image": ObservationPartKind.IMAGE, "file": ObservationPartKind.FILE,
                          "record": ObservationPartKind.VOICE, "video": ObservationPartKind.VIDEO}[kind]
                protected_ref = str(data.get("file_id") or data.get("file") or f"{raw_ref}#segment-{index}")[:500]
                parts.append(ObservationPart(mapped, digest, artifact_ref=protected_ref))
            elif kind in ("face", "poke"):
                parts.append(ObservationPart(ObservationPartKind.REACTION, digest,
                                             text=kind))
            else:
                parts.append(ObservationPart(ObservationPartKind.OPAQUE_UNTRUSTED, digest,
                                             opaque_kind=kind[:64] or "unknown",
                                             raw_ref=f"{raw_ref}#segment-{index}"[:500]))
        message_id = event['event_key'] if event else str(raw.get("message_id", ""))
        occurred = raw.get("time")
        if type(occurred) in (int, float):
            occurred_at = datetime.fromtimestamp(occurred).astimezone()
        elif type(occurred) is datetime:
            occurred_at = occurred
        else:
            raise InteractionValidationError("QQ occurred_at is missing")
        return NormalizedObservation(
            observation_id=f"qq:{self.endpoint_id}:{message_id}", deployment_id=deployment_id,
            owner_scope=owner_scope, selector=selector, participant_id=participant_id,
            is_self=participant_id == self.bot_identity,
            is_bot=(participant_id == self.bot_identity or
                    (bool(raw.get("sender", {}).get("is_bot", False))
                     if type(raw.get("sender")) is dict else False)),
            addressed_to=tuple(dict.fromkeys(addressed_to)), parts=tuple(parts),
            provider_message_id=message_id, occurred_at=occurred_at, raw_ref=raw_ref,
            payload_hash=payload_hash,
            participant_display_name=str(sender_view.get("card")
                                         or sender_view.get("nickname") or "")[:200])

    def normalize_protected(self, *, protected: ProtectedRawPayload,
                            provider_bytes: bytes, deployment_id: str,
                            owner_scope: str) -> NormalizedObservation:
        if protected.provider_content_type != "application/json":
            raise InteractionValidationError("QQ protected payload content type is unsupported")
        if hashlib.sha256(provider_bytes).hexdigest() != protected.payload_hash:
            raise InteractionValidationError("QQ protected payload bytes differ from hash")
        try:
            raw = json.loads(provider_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InteractionValidationError("QQ protected payload is not valid JSON") from exc
        if type(raw) is not dict:
            raise InteractionValidationError("QQ protected payload is not an object")
        return self.normalize_inbound(
            raw=raw, deployment_id=deployment_id, owner_scope=owner_scope,
            raw_ref=protected.raw_ref, payload_hash=protected.payload_hash,
            authenticated=True)

    def render_delivery(self, intent: DeliveryIntent, attempt: ProviderAttempt) -> Mapping[str, Any]:
        if intent.status is not DeliveryStatus.AUTHORIZED and intent.status is not DeliveryStatus.CLAIMED:
            raise InteractionValidationError("QQ rendering requires authorized delivery")
        if attempt.delivery_intent_id != intent.delivery_intent_id or attempt.recipient_id != intent.recipient_id:
            raise InteractionValidationError("provider attempt does not bind exact intent recipient")
        if attempt.idempotency_key != intent.idempotency_key:
            raise InteractionValidationError("provider attempt idempotency mismatch")
        segments: list[dict[str, Any]] = []
        if intent.reply_to_observation_id is not None:
            prefix = f"qq:{self.endpoint_id}:"
            if not intent.reply_to_observation_id.startswith(prefix):
                raise InteractionValidationError("QQ reply target belongs to another endpoint")
            reply_message_id = intent.reply_to_observation_id[len(prefix):]
            if not reply_message_id or not reply_message_id.lstrip("-").isdigit():
                raise InteractionValidationError("QQ reply target has no provider message id")
            segments.append({"type": "reply", "data": {"id": reply_message_id}})
        for target in intent.mention_targets:
            segments.append({"type": "at", "data": {"qq": target}})
        for part in intent.parts:
            if part.kind is ObservationPartKind.TEXT:
                segments.append({"type": "text", "data": {"text": part.text or ""}})
            elif part.kind in (ObservationPartKind.IMAGE, ObservationPartKind.FILE,
                               ObservationPartKind.VOICE, ObservationPartKind.VIDEO):
                segments.append({"type": part.kind.value, "data": {"file": part.artifact_ref}})
            else:
                raise InteractionValidationError("unrenderable delivery part")
        return {"provider": "onebot", "action": "send_group_msg" if
                intent.selector.conversation_kind is ConversationKind.GROUP else "send_private_msg",
                "endpoint_id": self.endpoint_id, "recipient_id": intent.recipient_id,
                "conversation_id": intent.selector.conversation_id, "message": tuple(segments),
                "effect_id": attempt.effect_id, "attempt_no": attempt.attempt_no,
                "idempotency_key": attempt.idempotency_key, "fencing_token": attempt.fencing_token}

    def dispatch(self, command: Mapping[str, Any]) -> ProviderReceipt:
        if self.provider is None:
            raise InteractionValidationError("QQ provider is not composed")
        return self.provider.dispatch(command)

    def query_receipt(self, effect_id: str) -> ProviderReceipt:
        if self.provider is None:
            raise InteractionValidationError("QQ provider is not composed")
        return self.provider.query_receipt(effect_id)
