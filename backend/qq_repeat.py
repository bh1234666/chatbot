"""Exact native QQ repeat parsing and comparison; no storage or provider effects."""
from __future__ import annotations
from typing import Any


def repeat_message_segments(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    message = payload.get("message")
    if not isinstance(message, list):
        text = payload.get("raw_message") or payload.get("text") or message
        if not isinstance(text, str) or "[CQ:" in text:
            return None
        message = [{"type": "text", "data": {"text": text}}]
    segments = []
    for segment in message:
        if not isinstance(segment, dict) or not isinstance(segment.get("data"), dict):
            return None
        kind, data = segment.get("type"), segment["data"]
        if kind == "reply":
            continue
        if kind == "text" and isinstance(data.get("text"), str):
            if segments and segments[-1]["type"] == "text":
                segments[-1]["data"]["text"] += data["text"]
            else:
                segments.append({"type": "text", "data": {"text": data["text"]}})
        elif kind == "face" and str(data.get("id", "")).isdigit():
            segments.append({"type": "face", "data": {"id": str(data["id"])}})
        elif kind == "image" and isinstance(data.get("artifact_ref"), str) and data["artifact_ref"].startswith("artifact:"):
            image_data = {"artifact_ref": data["artifact_ref"]}
            if "sub_type" in data:
                if type(data["sub_type"]) is not int or data["sub_type"] not in {0, 1}:
                    return None
                image_data["sub_type"] = data["sub_type"]
            segments.append({"type": "image", "data": image_data})
        else:
            # Rendered text drops media and cannot establish an exact repeat.
            return None
    return segments or None


def repeat_visible_text(segments: list[dict[str, Any]]) -> str:
    return "".join(part["data"]["text"] if part["type"] == "text" else
                   "[QQ表情:" + part["data"]["id"] + "]" if part["type"] == "face" else "[图片]"
                   for part in segments)


def repeat_content_key(parts, image_artifacts=None):
    """Compare native segments; images require caller-verified artifact identity."""
    values = []
    for part in parts or []:
        kind, data = part["type"], part["data"]
        if kind == "image":
            item = (image_artifacts or {}).get(data["artifact_ref"])
            if not item or not item.get("blob_hash"):
                return None
            values.append((kind, item["blob_hash"], data.get("sub_type", 0)))
        else:
            # Trimming would accept a changed chain and send older wording.
            values.append((kind, data["text"] if kind == "text" else data["id"]))
    return tuple(values) if values else None


def matching_human_repeat(prior: dict[str, Any], current: dict[str, Any], bot_identity: str,
                           image_artifacts: dict[str, dict[str, Any]] | None = None) -> bool:
    def sender(payload):
        detail = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
        return str(payload.get("user_id") or detail.get("user_id") or "")
    if any(not sender(p) or sender(p) == str(bot_identity) or p.get("recalled") is True
           for p in (prior, current)):
        return False
    before = repeat_message_segments(prior)
    after = repeat_message_segments(current)
    before_key, after_key = repeat_content_key(before, image_artifacts), repeat_content_key(after, image_artifacts)
    return bool(before and after and before_key is not None and before_key == after_key)
