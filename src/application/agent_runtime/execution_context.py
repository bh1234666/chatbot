"""Read-only execution context projected from an existing admitted operation."""
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class OperationExecutionContext:
    operation_id: str
    owner_scope: str
    conversation_id: str | None
    project_id: str | None
    workspace_scope: str | None
    activation_epoch: int | None
    principal: Any | None


class OperationExecutionContextPort(Protocol):
    def operation_execution_context(self, owner_scope: str,
                                    operation_id: str) -> OperationExecutionContext | None: ...


__all__ = ["OperationExecutionContext", "OperationExecutionContextPort"]
