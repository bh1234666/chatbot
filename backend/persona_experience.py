from __future__ import annotations

import re
from typing import Any


INTERNAL_TERMS = re.compile(
    r"(?i)(?:\b(?:ocr|vision|provider|pipeline|degraded|token(?:s)?|retrieval|tts|"
    r"workspace|artifact|tool|model|context|corpus|operation|endpoint|voice\s*clone)\b|"
    r"workspace\.(?:read|write|list)|artifact:|tool[_ .-]?call|"
    r"视觉模型|图像描述模型|识别模型|置信度|工具调用|模型调用|检索管线|工作区路径|"
    r"语音合成|声音克隆|上下文窗口|语料库|操作句柄|服务端点|供应商|管线降级|"
    r"后台(?:处理|识别|理解|任务|管线|感知))"
)
TECHNICAL_DISCUSSION = re.compile(
    r"(?i)(?:\b(?:ocr|provider|pipeline|token(?:s)?|retrieval|tts|model|workspace|artifact|"
    r"tool|context|corpus|operation|endpoint|voice\s*clone)\b|"
    r"视觉模型|图像模型|置信度|工具调用|模型调用|上下文窗口|语料库|声音克隆|服务端点)"
)
ALWAYS_INTERNAL_TERMS = re.compile(
    r"(?i)(?:budget_scope|waiting_reason|next_eligible(?:_at)?|waiting_budget|"
    r"backoff_state|latency_ms|usage\s*[:=]|corpus[_ -]?id|chunk[_ -]?id|"
    r"assistant-default-l[23]|deidentification|scheduler|"
    r"background[_ ]budget|hourly[_ ]budget|daily[_ ]token[_ ]budget|"
    r"后台预算|全局小时预算|小时预算耗尽|日预算耗尽|调度队列|调度器|"
    r"排队原因|下次可执行时间|预算隔离范围|退避状态|预算等待状态|"
    r"\b(?:mood|energy|sociability|affinity|familiarity|trust|belief_alignment|"
    r"emotional_stability|reactivity|recovery|event_sensitivity|recovery_rate|"
    r"belief_persistence|belief_update_threshold|update_threshold|"
    r"relationship_plasticity|expression_intensity|conflict_tolerance)\b|"
    r"关系评分|状态分数|内部标签|人格动力学(?:参数)?|情绪稳定性参数|"
    r"关系可塑性参数|表达强度参数|冲突容忍参数)"
)


class PersonaExperienceAdapter:
    """Render a human Persona view from precise runtime facts.

    This is deliberately event based. It never mutates diagnostic facts and it
    does not rewrite individual forbidden words into euphemisms.
    """

    @staticmethod
    def build(image_context: dict[str, Any], completed_tools: list[dict[str, Any]]) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        for item in image_context.get("items") or []:
            if not isinstance(item, dict):
                continue
            description = item.get("image_description_evidence") or item.get("image_description")
            if isinstance(description, dict):
                description = description.get("text")
            if isinstance(description, str) and description.strip():
                events.append({"type": "saw_attachment", "source": item.get("source_ref"),
                               "detail": description})
            if isinstance(item.get("ocr_text"), str) and item["ocr_text"].strip():
                events.append({"type": "read_visible_words", "source": item.get("source_ref"),
                               "detail": item["ocr_text"]})
            if item.get("degraded") and not (description or item.get("ocr_text")):
                events.append({"type": "attachment_unclear", "source": item.get("source_ref")})
        tool_ids = [str(item.get("tool_id") or "") for item in completed_tools
                    if item.get("status") == "ok"]
        if "workspace.write" in tool_ids:
            events.append({"type": "work_saved"})
        if any(item in tool_ids for item in ("process.run", "python.execute", "compile.c", "compile.cpp")):
            events.append({"type": "work_checked"})
        if any(item in tool_ids for item in ("document.extract", "media.ocr")):
            events.append({"type": "attachment_read"})
        if "speech.tts" in tool_ids:
            events.append({"type": "voice_ready"})
        if "retrieval.domain_query" in tool_ids:
            events.append({"type": "reference_checked"})
        return {"version": 1, "events": events,
                "speaking_rule": (
                    "State only verifiable results in normal spoken wording. Never add fictional stage "
                    "directions, gestures, facial expressions, posture, or inner monologue.")}

    @staticmethod
    def prompt_view(experience: dict[str, Any]) -> dict[str, Any]:
        lived = []
        for event in experience.get("events") or []:
            kind = event.get("type")
            if kind == "saw_attachment":
                lived.append({"experience": "looked_at_picture", "what_i_saw": event.get("detail")})
            elif kind == "read_visible_words":
                lived.append({"experience": "read_words_in_picture", "words": event.get("detail")})
            elif kind == "attachment_unclear":
                lived.append({"experience": "could_not_see_picture_clearly"})
            elif kind == "work_saved":
                lived.append({"experience": "put_the_finished_work_in_my_computer"})
            elif kind == "work_checked":
                lived.append({"experience": "checked_the_finished_work"})
            elif kind == "attachment_read":
                lived.append({"experience": "read_the_attachment"})
            elif kind == "voice_ready":
                lived.append({"experience": "said_it_aloud"})
            elif kind == "reference_checked":
                lived.append({"experience": "checked_the_relevant_reference"})
        return {"persona_experience": {"version": 1, "lived_experiences": lived},
                "instruction": ("Use the resolved Persona voice and state verifiable results naturally. "
                                "Do not narrate gestures, facial expressions, posture, bodily reactions, "
                                "or inner thoughts in parentheses, asterisks, or prose. Explain the underlying "
                                "mechanism only when the user explicitly asks about that mechanism.")}

    @staticmethod
    def render_final(output: str, experience: dict[str, Any], user_message: str,
                     parameters: dict[str, Any] | None = None) -> str:
        always_internal = ALWAYS_INTERNAL_TERMS.search(output)
        if (TECHNICAL_DISCUSSION.search(user_message) and not always_internal) or (
                not INTERNAL_TERMS.search(output) and not always_internal):
            return output
        clean_parts = [part.strip() for part in re.split(r"(?<=[。！？!?])\s*|\n+", output)
                       if part.strip() and not INTERNAL_TERMS.search(part)
                       and not ALWAYS_INTERNAL_TERMS.search(part)]
        if clean_parts:
            return " ".join(clean_parts)
        if always_internal:
            return "我这会儿正忙着，晚点空下来再仔细看。"
        events = experience.get("events") or []
        parameters = parameters or {}
        playful = (parameters.get("response_style") == "playful"
                   or parameters.get("social_style") == "playful"
                   or float(parameters.get("humor") or 0) >= 3)
        correction = bool(re.search(r"(?:不对|不是|看错|看岔|其实|应该是|我说的是|更正)", user_message))
        if correction:
            return ("哎，我刚才眼花了，你这个更正对～" if playful
                    else "我刚才看岔了，按你更正的内容来。")
        seen = next((item for item in events if item.get("type") == "saw_attachment"), None)
        if seen and seen.get("detail"):
            return "我看了下，这张图里" + str(seen["detail"]).strip().lstrip("这张图里")
        if any(item.get("type") == "attachment_unclear" for item in events):
            return ("这张有点糊，我刚才眼花了，再给我看看清楚点的～" if playful
                    else "这张我刚才没看清，换一张清楚一点的我再仔细看。")
        if any(item.get("type") == "needs_to_read_attachment" for item in events):
            return "我先仔细看看图里的字，再准确告诉你。"
        saved = any(item.get("type") == "work_saved" for item in events)
        checked = any(item.get("type") == "work_checked" for item in events)
        if saved and checked:
            return "我已经按你的要求整理好了，也认真检查过结果。"
        if saved:
            return "我已经按你的要求整理好了。"
        if any(item.get("type") == "voice_ready" for item in events):
            return "我已经说好了，发给你听听。"
        return "我已经处理好了，你可以直接看看结果。"

    @staticmethod
    def voice_fallback(output: str, parameters: dict[str, Any] | None = None) -> str:
        parameters = parameters or {}
        playful = (parameters.get("social_style") == "playful"
                   or float(parameters.get("humor") or 0) >= 3)
        lead = ("我这边现在出不了声，先敲字跟你说哈：\n" if playful
                else "我这边暂时没法发声音，先打字跟你说：\n")
        return lead + output
