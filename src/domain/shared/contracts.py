"""Shared-hub contract identities for the specification 4.0.0 composition root."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any


CONTRACT_VERSION = "1.0"
PUBLIC_API_COUNT = 256
PUBLIC_SSE_EVENTS = frozenset({
    "accepted", "intermediate_reply", "output_delta", "artifact_ready",
    "waiting", "partial", "recovery", "done", "error", "canceled",
})
RAG_API_IDS = tuple(f"API-{number:03d}" for number in range(242, 260))


class SharedContractError(ValueError):
    pass


def canonical_hash(value: Any) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def exact_object(value: Any, fields: frozenset[str], *, name: str) -> dict[str, Any]:
    if type(value) is not dict or frozenset(value) != fields:
        raise SharedContractError(f"{name} must contain exactly the declared fields")
    return value


@dataclass(frozen=True, slots=True)
class ComponentPortBinding:
    component_id: str
    port_name: str
    implementation: str
    readiness: str
    version: str = "4.0.0"

    def __post_init__(self) -> None:
        if (type(self.component_id) is not str or not self.component_id
                or type(self.port_name) is not str or not self.port_name
                or type(self.implementation) is not str or not self.implementation
                or self.readiness not in {"ready", "degraded", "not_ready", "proposal_only"}):
            raise SharedContractError("component port binding is invalid")


@dataclass(frozen=True, slots=True)
class CompositionManifest:
    bindings: tuple[ComponentPortBinding, ...]
    public_api_count: int
    sse_events: frozenset[str]
    migration_version: int
    trusted_origin_producer: str

    def __post_init__(self) -> None:
        if (type(self.bindings) is not tuple
                or {item.component_id for item in self.bindings}
                   != {f"CMP-{number:02d}" for number in range(1, 12)}
                or self.public_api_count != PUBLIC_API_COUNT
                or self.sse_events != PUBLIC_SSE_EVENTS
                or self.migration_version != 4
                or self.trusted_origin_producer != "trusted-operation-origin-v1"):
            raise SharedContractError("composition manifest is incomplete")
