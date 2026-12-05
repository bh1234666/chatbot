"""Fail-closed pinned QQ interaction adapter registry for production composition."""

from __future__ import annotations
from src.adapters.qq.v5_interaction import QQInteractionAdapter
from src.domain.interaction import InteractionValidationError, PinnedChannelEndpoint


class PinnedQQEndpointRegistry:
    def __init__(self) -> None:
        self._values: dict[tuple[str, str], tuple[PinnedChannelEndpoint, QQInteractionAdapter]] = {}

    def register(self, endpoint: PinnedChannelEndpoint,
                 adapter: QQInteractionAdapter) -> None:
        if (endpoint.channel_kind != "qq" or adapter.channel_kind != "qq" or
                endpoint.endpoint_id != adapter.endpoint_id or
                endpoint.bot_identity != adapter.bot_identity or
                endpoint.plugin_id != adapter.plugin_id or
                endpoint.plugin_version != adapter.plugin_version or
                endpoint.capability_fingerprint != adapter.capability_fingerprint or
                not endpoint.active):
            raise InteractionValidationError("QQ endpoint pin does not match adapter identity")
        key = (endpoint.channel_kind, endpoint.endpoint_id)
        existing = self._values.get(key)
        if existing is not None and existing != (endpoint, adapter):
            raise InteractionValidationError("QQ endpoint pin is immutable")
        self._values[key] = (endpoint, adapter)

    def resolve_pinned(self, channel_kind: str, endpoint_id: str):
        return self._values.get((channel_kind, endpoint_id))

    def readiness(self, channel_kind: str, endpoint_id: str) -> str:
        value = self._values.get((channel_kind, endpoint_id))
        if value is None:
            return "NOT_READY"
        endpoint, adapter = value
        return "READY" if (
            endpoint.active and endpoint.channel_kind == adapter.channel_kind and
            endpoint.endpoint_id == adapter.endpoint_id and
            endpoint.bot_identity == adapter.bot_identity and
            endpoint.plugin_id == adapter.plugin_id and
            endpoint.plugin_version == adapter.plugin_version and
            endpoint.capability_fingerprint == adapter.capability_fingerprint
        ) else "NOT_READY"
