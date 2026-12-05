"""Shared V5-D facade binding A/B/C typed exports to production persistence."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from src.application.agent_runtime.api import RuntimeApiHandlers
from src.adapters.agent_runtime_coordinator import ProductionRuntimeApiHandlers
from src.application.artifacts.api import CapabilityArtifactApiHandlers
from src.application.interaction import ChannelInteractionApiHandlers


class V5FacadeError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class V5ExportBinding:
    runtime: RuntimeApiHandlers
    runtime_start: ProductionRuntimeApiHandlers
    artifacts: CapabilityArtifactApiHandlers
    interaction: ChannelInteractionApiHandlers
    persistence: Any

    def __post_init__(self) -> None:
        if type(self.runtime) is not RuntimeApiHandlers:
            raise V5FacadeError("V5-A RuntimeApiHandlers binding is required")
        if type(self.runtime_start) is not ProductionRuntimeApiHandlers:
            raise V5FacadeError("V5-A ProductionRuntimeApiHandlers binding is required")
        if type(self.artifacts) is not CapabilityArtifactApiHandlers:
            raise V5FacadeError("V5-B CapabilityArtifactApiHandlers binding is required")
        if type(self.interaction) is not ChannelInteractionApiHandlers:
            raise V5FacadeError("V5-C ChannelInteractionApiHandlers binding is required")
        if not callable(getattr(self.persistence, "handle_api", None)):
            raise V5FacadeError("V5 production persistence facade is required")


class V5ApplicationFacade:
    """One closed route facade; component owners retain all state authority."""
    def __init__(self, binding: V5ExportBinding) -> None:
        self.binding = binding

    def readiness(self) -> Mapping[str, Any]:
        value = self.binding.persistence.readiness()
        return {"state": "ready" if value.get("ready") else "not_ready",
                "api_range": "API-260..API-294", "migration": "MIG-0004", **value}

    def handle(self, *, contract_id: str, principal: Any, path: Mapping[str, str],
               query: Mapping[str, str], body: Mapping[str, Any],
               callback_context: Mapping[str, Any] | None,
               request_id: str, idempotency_key: str | None = None) -> dict[str, Any]:
        try:
            number = int(contract_id.removeprefix("API-"))
        except ValueError as exc:
            raise V5FacadeError("contract identity is invalid") from exc
        if not 260 <= number <= 294:
            raise V5FacadeError("contract is outside V5 facade")
        owner_scope = (str(callback_context["owner_scope"]) if callback_context is not None
                       else str(getattr(principal, "owner_scope", "")))
        principal_id = ("endpoint-callback" if callback_context is not None
                        else str(getattr(principal, "principal_id", "")))
        if not owner_scope:
            raise V5FacadeError("owner scope is required")
        return self.binding.persistence.handle_api(
            contract_id=contract_id, owner_scope=owner_scope, principal_id=principal_id,
            authenticated_principal=principal if callback_context is None else None,
            idempotency_key=idempotency_key,
            path=dict(path), query=dict(query), body=dict(body), request_id=request_id,
            callback_context=None if callback_context is None else dict(callback_context),
            typed_exports={"runtime": self.binding.runtime,
                           "runtime_start": self.binding.runtime_start,
                           "artifacts": self.binding.artifacts,
                           "interaction": self.binding.interaction},
        )


__all__ = ["V5ApplicationFacade", "V5ExportBinding", "V5FacadeError"]
