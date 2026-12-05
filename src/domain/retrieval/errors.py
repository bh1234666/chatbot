"""Closed errors for CMP-07 retrieval state and orchestration."""

from __future__ import annotations


class RetrievalError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class ValidationError(RetrievalError):
    def __init__(self, message: str) -> None:
        super().__init__("RETRIEVAL_VALIDATION_ERROR", message)


class PermissionDenied(RetrievalError):
    def __init__(self) -> None:
        super().__init__("RETRIEVAL_FORBIDDEN", "retrieval permission denied")


class NotFound(RetrievalError):
    def __init__(self, kind: str) -> None:
        super().__init__("RETRIEVAL_NOT_FOUND", f"{kind} was not found")


class VersionConflict(RetrievalError):
    def __init__(self, message: str = "retrieval concurrency guard does not match") -> None:
        super().__init__("RETRIEVAL_VERSION_CONFLICT", message)


class StateConflict(RetrievalError):
    def __init__(self, message: str = "retrieval state transition is not allowed") -> None:
        super().__init__("RETRIEVAL_STATE_CONFLICT", message)


class IdempotencyConflict(RetrievalError):
    def __init__(self) -> None:
        super().__init__("RETRIEVAL_IDEMPOTENCY_CONFLICT", "idempotency identity is bound to another request")


class ProviderContractError(RetrievalError):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__("RETRIEVAL_PROVIDER_CONTRACT_ERROR", message, retryable=retryable)
