"""Typed, redacted failures owned by CMP-11 StorageOutputProjection."""

from __future__ import annotations


class StorageError(Exception):
    code = "STORAGE_ERROR"
    category = "storage"
    retryable = False

    def __init__(self, message: str = "Storage operation failed") -> None:
        safe = message if type(message) is str and 1 <= len(message) <= 300 else "Storage operation failed"
        super().__init__(safe)
        self.message = safe


class StorageValidationError(StorageError):
    code = "VALIDATION_ERROR"
    category = "validation"


class StoragePermissionDenied(StorageError):
    code = "FORBIDDEN"
    category = "authorization"

    def __init__(self) -> None:
        super().__init__("Storage access is not permitted")


class StorageNotFound(StorageError):
    code = "NOT_FOUND"
    category = "not_found"

    def __init__(self, kind: str = "resource") -> None:
        safe = kind if type(kind) is str and kind in {"artifact", "blob", "output", "projection"} else "resource"
        super().__init__(f"{safe.capitalize()} was not found")


class StorageConflict(StorageError):
    code = "VERSION_CONFLICT"
    category = "conflict"

    def __init__(self, message: str = "Storage version, epoch, or fencing token is stale") -> None:
        super().__init__(message)


class StorageIntegrityError(StorageError):
    code = "STORAGE_INTEGRITY_ERROR"
    category = "integrity"

    def __init__(self) -> None:
        super().__init__("Stored bytes do not match declared content facts")


class StorageCapacityExceeded(StorageError):
    code = "STORAGE_LIMIT"
    category = "resource"
    retryable = True


class MigrationError(StorageError):
    code = "MIGRATION_ERROR"
    category = "readiness"

