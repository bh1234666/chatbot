"""Auditable token estimates with the existing UTF-8 conservative fallback.

A matching request tokenizer may be compared in shadow mode. It is never
auto-downloaded, guessed from an API brand, or enabled by a character ratio.
Only an explicitly enabled full-request binding can change the estimate used
for capacity. Provider usage remains the independent measurement.
"""
from __future__ import annotations

from copy import deepcopy
from contextvars import ContextVar
from dataclasses import dataclass
import json
from typing import Any, Callable, Mapping, Sequence


@dataclass(frozen=True)
class RequestTokenizer:
    endpoint: str
    model: str
    api_mode: str
    revision: str
    evidence_ref: str
    count_request: Callable[[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]], int]
    includes_protocol_overhead: bool = False


current_request_tokenizer = ContextVar("verified_request_tokenizer", default=None)


@dataclass(frozen=True)
class InputTokenEstimate:
    estimated_input_tokens: int
    payload_bytes: int
    estimator: str
    tokenizer_tokens: int | None
    reason: str
    tokenizer_revision: str | None = None
    evidence_ref: str | None = None

    def manifest(self) -> dict[str, Any]:
        return dict(self.__dict__)


def serialized_request_bytes(messages: Sequence[Mapping[str, Any]],
                             tools: Sequence[Mapping[str, Any]] | None = None) -> int:
    return sum(len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
               for value in (messages, tools or []))


def estimate_provider_input(messages: Sequence[Mapping[str, Any]],
                            tools: Sequence[Mapping[str, Any]] | None = None, *,
                            endpoint: str = "", model: str = "", api_mode: str = "chat_completions",
                            tokenizer: RequestTokenizer | None = None,
                            enable_verified_tokenizer: bool = False) -> InputTokenEstimate:
    payload_bytes = serialized_request_bytes(messages, tools)
    token_count = None
    reason = "no_matching_request_tokenizer"
    revision = evidence = None
    if tokenizer is not None:
        matches = ((tokenizer.endpoint.rstrip("/"), tokenizer.model, tokenizer.api_mode)
                   == (endpoint.rstrip("/"), model, api_mode))
        if not matches:
            reason = "tokenizer_identity_mismatch"
        elif not tokenizer.includes_protocol_overhead or not tokenizer.evidence_ref or not tokenizer.revision:
            reason = "tokenizer_protocol_or_evidence_unverified"
        else:
            try:
                counted = tokenizer.count_request(deepcopy(messages), deepcopy(tools or []))
                if type(counted) is not int or counted < 1:
                    reason = "tokenizer_count_invalid"
                else:
                    token_count, revision, evidence = counted, tokenizer.revision, tokenizer.evidence_ref
                    reason = "verified_tokenizer_enabled" if enable_verified_tokenizer else "verified_tokenizer_shadow"
            except Exception:
                # A local optional estimator failure cannot end user work.
                reason = "tokenizer_unavailable"
    enabled = token_count is not None and enable_verified_tokenizer
    return InputTokenEstimate(token_count if enabled else payload_bytes, payload_bytes,
        "provider_request_tokenizer" if enabled else "utf8_upper_bound", token_count,
        reason, revision, evidence)


def estimate_bound_input(messages, tools):
    """Count one candidate wire view with the tokenizer bound to this request."""
    tokenizer = current_request_tokenizer.get()
    return estimate_provider_input(messages, tools,
        endpoint=tokenizer.endpoint if tokenizer else "",
        model=tokenizer.model if tokenizer else "",
        api_mode=tokenizer.api_mode if tokenizer else "chat_completions",
        tokenizer=tokenizer, enable_verified_tokenizer=tokenizer is not None)


def compare_provider_usage(estimate: InputTokenEstimate, usage: Mapping[str, Any] | None
                           ) -> dict[str, Any]:
    """Compare estimates with measurements; unknown usage remains unknown."""
    actual = None
    if isinstance(usage, Mapping):
        candidate = usage.get("prompt_tokens", usage.get("input_tokens"))
        if type(candidate) is int and candidate >= 0:
            actual = candidate
        else:
            hit, miss = usage.get("prompt_cache_hit_tokens"), usage.get("prompt_cache_miss_tokens")
            if type(hit) is int and type(miss) is int and hit >= 0 and miss >= 0:
                actual = hit + miss
    return {"actual_input_tokens": actual, "estimated_input_tokens": estimate.estimated_input_tokens,
        "tokenizer_tokens": estimate.tokenizer_tokens,
        "estimate_minus_actual": None if actual is None else estimate.estimated_input_tokens - actual,
        "tokenizer_minus_actual": None if actual is None or estimate.tokenizer_tokens is None
                                else estimate.tokenizer_tokens - actual,
        "measurement_known": actual is not None}


__all__ = ["RequestTokenizer", "InputTokenEstimate", "serialized_request_bytes",
           "estimate_provider_input", "compare_provider_usage"]
