"""Read-only projection of the existing tool registry/authority owner."""
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from src.domain.agent_runtime import CapabilityDescriptor


@dataclass(frozen=True, slots=True)
class ToolCapabilityProjection:
    schema: Mapping[str, Any]
    descriptor: CapabilityDescriptor
    authorization_basis: str


class ToolCapabilityProjectionPort(Protocol):
    def capability_projections(self, principal: Any = None,
                               workspace_scope: str | None = None) -> tuple[ToolCapabilityProjection, ...]: ...


__all__ = ["ToolCapabilityProjection", "ToolCapabilityProjectionPort"]
