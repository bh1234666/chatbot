"""Typed failures owned by the CMP-08 ResourcePolicy domain."""

from __future__ import annotations

from typing import Final


class ResourcePolicyError(Exception):
    """Base error carrying only a stable public code and safe message."""

    code: Final[str] = "RESOURCE_POLICY_ERROR"
    category: Final[str] = "resource"
    retryable: Final[bool] = False

    def __init__(self, message: str) -> None:
        if type(message) is not str or not message or len(message) > 400:
            message = "Resource policy operation failed"
        super().__init__(message)
        self.message = message


class ResourceValidationError(ResourcePolicyError):
    code = "VALIDATION_ERROR"
    category = "validation"


class ResourcePermissionDenied(ResourcePolicyError):
    code = "FORBIDDEN"
    category = "authorization"

    def __init__(self) -> None:
        super().__init__("Resource access is not permitted")


class ResourceNotFound(ResourcePolicyError):
    code = "NOT_FOUND"
    category = "not_found"

    def __init__(self, resource_kind: str) -> None:
        safe = resource_kind if type(resource_kind) is str and resource_kind in {
            "policy", "grant", "lease", "queue"
        } else "resource"
        super().__init__(f"{safe.capitalize()} was not found")


class ResourceVersionConflict(ResourcePolicyError):
    code = "VERSION_CONFLICT"
    category = "conflict"

    def __init__(self, reason: str = "resource version, epoch, or fencing token is stale") -> None:
        super().__init__(reason)


class ResourceCapacityExceeded(ResourcePolicyError):
    code = "RESOURCE_LIMIT"
    category = "resource"
    retryable = True

    def __init__(self, reason: str = "resource capacity is unavailable") -> None:
        super().__init__(reason)


class ResourceStaleUse(ResourcePolicyError):
    code = "STALE_RESOURCE_USE"
    category = "conflict"

    def __init__(self) -> None:
        super().__init__("lease identity, version, activation epoch, or fencing token is stale")

