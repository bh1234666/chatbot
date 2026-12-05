"""Channel-independent control result; implementations delegate existing owners."""
from dataclasses import dataclass
from typing import Any, Literal, Protocol


@dataclass(frozen=True, slots=True)
class PreparationControlResult:
    status: Literal["NO_CONTROL", "STOPPED", "ABORTED", "RESUMED"]
    handle_id: str
    activation_epoch: int = 0
    applied_queue_seq: int = 0
    recovery_owner: str | None = None


class OperationInputControlPort(Protocol):
    def apply_preparation_control(self, principal: Any, handle_id: str) -> PreparationControlResult: ...
    def finalize_preparation(self, principal: Any, handle_id: str, *, activation_epoch: int,
                             result: dict) -> bool: ...
