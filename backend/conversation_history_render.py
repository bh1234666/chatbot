"""Bounded reuse of pure history rendering, keyed by complete observed bytes.

No row selection, SQL, publication or evidence freshness is cached. Live receipts
and evidence are read by their owners on every call. A hit reuses immutable text;
Store returns fresh message dictionaries. Cache misses never wait on each other.
"""
from collections import OrderedDict
from dataclasses import dataclass
import json
import secrets
import sys
import threading

from .qq_timeline import observation_time, provider_message_ids


@dataclass(frozen=True)
class TextPolicy:
    qq_history_text: object
    qq_payload_addressing: object
    qq_attributed_message: object


def _weight(value):
    pending, size = [value], 0
    while pending:
        item = pending.pop()
        size += sys.getsizeof(item)
        if isinstance(item, tuple):
            pending.extend(item)
    return size


class HistoryRenderCache:
    """Per-Store content cache; the short lock protects only cache bookkeeping."""
    def __init__(self, *, max_entries=4096, max_bytes=64 * 1024 * 1024):
        # One anchored native window currently retains about 44 MiB of exact
        # input keys plus immutable output. A smaller ceiling cyclically evicts
        # the whole sequential working set, giving zero hits on every refresh.
        # This is a lazy per-Store ceiling, not an allocation or freshness cache.
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._entries = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()
        self.hits = self.misses = 0

    def get(self, key, produce):
        # Hash large source strings before taking the cache lock.
        try:
            hash(key)
        except TypeError:
            return produce()
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                self._entries.move_to_end(key)
                self.hits += 1
                return cached[0]
            self.misses += 1
        value = produce()
        weight = _weight(key) + _weight(value)
        if weight > self.max_bytes or self.max_entries < 1:
            return value
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._bytes -= previous[1]
            self._entries[key] = (value, weight)
            self._bytes += weight
            while self._bytes > self.max_bytes or len(self._entries) > self.max_entries:
                _, (_, removed) = self._entries.popitem(last=False)
                self._bytes -= removed
        return value

    def lower_bound(self, row, policy):
        payload_text, result_text = row['payload_json'], row['result_json']
        key = ('lower', policy, row['kind'], payload_text, result_text, row['received_at'])
        def produce():
            payload = json.loads(payload_text or 'null')
            result = json.loads(result_text or '{}')
            if row['kind'] != 'qq.inbound' or not isinstance(payload, dict) or not isinstance(result, dict):
                return 0
            text = policy.qq_history_text(payload)
            if not isinstance(text, str):
                text = json.dumps(text, ensure_ascii=False)
            sender = payload.get('sender') if isinstance(payload.get('sender'), dict) else {}
            envelope = {'sender_qq': payload.get('user_id'),
                'sender_name': sender.get('card') or sender.get('nickname'),
                'group': payload.get('group_id'), 'sent_at': payload.get('time'),
                'received_at': row['received_at'], **policy.qq_payload_addressing(payload)}
            text = policy.qq_attributed_message(text, envelope)
            return len(json.dumps([{'role': 'user', 'content': text}],
                                 ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        return self.get(key, produce)

    def render(self, row, policy, owner_scope, bounded, admitted_partial,
               receipt, observations, patrol_observations):
        values = tuple(row[field] for field in ('handle_id', 'kind', 'result_json', 'created_at',
            'updated_at', 'checkpoint_json', 'payload_json', 'received_at'))
        produce = lambda: _render(policy, row, owner_scope, bounded, admitted_partial,
                                  receipt, observations, patrol_observations)
        try:
            # Empty optional evidence does not allocate/encode on the hot path.
            key = ('row', policy, owner_scope, bounded, admitted_partial, values,
                tuple(receipt.items()) if receipt else (),
                json.dumps(observations, ensure_ascii=False, separators=(',', ':'))
                    if any(observations.values()) else '',
                json.dumps(patrol_observations, ensure_ascii=False, separators=(',', ':'))
                    if patrol_observations else '')
            hash(key)
        except (TypeError, ValueError):
            # Nonstandard owner values keep the original renderer behavior.
            return produce()
        return self.get(key, produce)


def for_store(store):
    cache = getattr(store, '_conversation_history_render_cache', None)
    if cache is None:
        cache = store.__dict__.setdefault('_conversation_history_render_cache', HistoryRenderCache())
    return cache


def _render(self, row, owner_scope, bounded, admitted_partial, receipt, observations, patrol_observations):
    from .domain import digest
    messages, chronological = [], []
    contains_qq = False
    web_origin = None
    try:
        checkpoint = json.loads(row["checkpoint_json"] or "{}")
        prior_body = checkpoint.get("body") if isinstance(checkpoint, dict) else {}
        if (row['kind'] != 'qq.inbound' and isinstance(prior_body, dict)
                and prior_body.get('channel') == 'web-local-agent'):
            source = prior_body.get('pet_turn', 'user')
            web_origin = source if source in ('owner', 'self', 'handoff', 'user') else None
        result = json.loads(row["result_json"] or "{}")
        user_text = prior_body.get("message") if isinstance(prior_body, dict) else None
        qq_payload = None
        if row["kind"] == "qq.inbound" and row["payload_json"]:
            qq_payload = json.loads(row["payload_json"])
        if (bounded or not user_text) and row["kind"] == "qq.inbound" and row["payload_json"]:
            user_text = self.qq_history_text(qq_payload)
            if not isinstance(user_text, str):
                user_text = json.dumps(user_text, ensure_ascii=False)
        qq_history = (row["kind"] == "qq.inbound"
                      or (isinstance(prior_body, dict) and prior_body.get("channel") == "qq"))
        contains_qq = contains_qq or qq_history
        envelope = {}
        if isinstance(user_text, str) and qq_history:
            prior_envelope = prior_body.get("envelope") if isinstance(prior_body, dict) else None
            sender_data = qq_payload.get("sender") if isinstance(qq_payload, dict) else {}
            if not isinstance(sender_data, dict):
                sender_data = {}
            envelope = (dict(prior_envelope) if isinstance(prior_envelope, dict)
                        and not bounded else {})
            envelope.setdefault("sender_qq", qq_payload.get("user_id") if isinstance(qq_payload, dict) else None)
            envelope.setdefault("sender_name", sender_data.get("card") or sender_data.get("nickname"))
            envelope.setdefault("group", qq_payload.get("group_id") if isinstance(qq_payload, dict) else None)
            envelope.setdefault("sent_at", qq_payload.get("time") if isinstance(qq_payload, dict) else None)
            envelope["received_at"] = row["received_at"]
            if isinstance(qq_payload, dict):
                envelope.update(self.qq_payload_addressing(qq_payload))
            user_text = self.qq_attributed_message(user_text, envelope)
            if bounded:
                if observations.get('forward'):
                    user_text += "\n" + json.dumps({'historical_forward_observations':
                        observations['forward']}, ensure_ascii=False)
                if observations.get('reply'):
                    user_text += "\n" + json.dumps({'historical_reply_observations':
                        observations['reply']}, ensure_ascii=False)
        assistant_text = result.get("output") if isinstance(result, dict) else None
        if row["kind"] == "qq.inbound" and isinstance(result, dict):
            delivery = result.get("delivery") if isinstance(result.get("delivery"), dict) else {}
            if delivery.get("status") == "PARTIALLY_APPLIED":
                assistant_text = delivery.get("visible_output")
            elif delivery.get("status") == "DISABLED":
                transcript_hash = delivery.get("offline_transcript_output_sha256")
                if not (delivery.get("offline_transcript_visible") is True
                        and isinstance(assistant_text, str)
                        and isinstance(transcript_hash, str)
                        and secrets.compare_digest(digest(assistant_text), transcript_hash)):
                    assistant_text = None
            elif delivery.get("status") != "APPLIED":
                assistant_text = None
        if qq_history and admitted_partial:
            # A committed response is not proof that QQ sent it. The
            # existing delivery owner's receipt must bind this draft.
            delivery = result.get('delivery') if isinstance(result.get('delivery'), dict) else {}
            if (receipt is None or receipt['output_hash'] != digest(result['output'])
                    or receipt['status'] != delivery.get('status')):
                assistant_text = None
        if isinstance(user_text, str) and user_text.strip():
            user_message = {"role": "user", "content": user_text}
            if qq_history and isinstance(qq_payload, dict):
                from .historical_image_evidence import historical_image_evidence, bind_history_media_message
                prior_media = historical_image_evidence(result, qq_payload,
                    owner_scope, row["handle_id"])
                prior_keys = {(x['artifact_ref'],x['evidence_kind'],x['content_sha256']) for x in prior_media}
                prior_media += [x for x in patrol_observations
                                if (x['artifact_ref'],x['evidence_kind'],x['content_sha256']) not in prior_keys]
                user_message["content"] = bind_history_media_message(user_message["content"], qq_payload,
                    owner_scope, row['handle_id'], prior_media)
            messages.append(user_message)
            chronological.append((observation_time(row["received_at"] or row["created_at"]),
                                  len(chronological), [user_message]))
        if isinstance(assistant_text, str) and assistant_text.strip():
            reply_message = {"role": "assistant", "content": assistant_text}
            messages.append(reply_message)
            reply_group = [reply_message]
            if qq_history:
                delivery = result.get("delivery")
                delivery = delivery if isinstance(delivery, dict) else {}
                response_target = {"message_id": envelope.get("message_id"),
                                   "sender_qq": envelope.get("sender_qq"), "sent_at": envelope.get("sent_at")}
                if receipt and receipt["output_hash"] == digest(str(result.get("output") or "")):
                    target_receipt = json.loads(receipt.get("plan_json") or "{}").get("input_target") or {}
                    if target_receipt.get("source_handle_id") and target_receipt.get("message_id"):
                        response_target = {key: target_receipt.get(key) for key in ("message_id", "sender_qq", "sent_at")}
                reply_group.insert(0, {"role": "system", "content": json.dumps({
                    "qq_delivered_reply": {
                        "applies_to": "immediately following assistant message",
                        "in_response_to": response_target,
                        "addressed_to": delivery.get("mentions") or [],
                        "reply_to": delivery.get("reply_to_message_id"),
                        "message_ids": (provider_message_ids(receipt["provider_message_id"])
                                        if receipt else []),
                        "delivery_recorded_at": receipt["updated_at"] if receipt else None,
                        "ordering_basis": ("delivery_receipt_recorded" if receipt
                                           else "operation_updated_not_provider_send_time"),
                    }}, ensure_ascii=False, separators=(",", ":"))})
            chronological.append((observation_time(receipt["updated_at"] if receipt else row["updated_at"]),
                                  len(chronological), reply_group))
    except (TypeError, ValueError, json.JSONDecodeError):
        pass
    # Only immutable roles/content and ordering timestamps leave this cache.
    return (contains_qq, tuple(tuple(message.items()) for message in messages),
            tuple((stamp, tuple(tuple(message.items()) for message in group))
                  for stamp, _, group in chronological), web_origin)
