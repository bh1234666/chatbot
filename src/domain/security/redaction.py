"""Secret-safe public/log projection helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from .model import SecretReference, ValidationError


REDACTED: Final[str] = "[REDACTED]"
_SENSITIVE_PARTS: Final[tuple[str, ...]] = (
    "api_key", "authorization", "cookie", "credential", "password", "private_key",
    "secret", "token",
)
_REFERENCE_KEYS: Final[frozenset[str]] = frozenset({
    "env_ref", "secret_ref", "secret_purpose", "callback_secret_purpose",
    "outbound_secret_purpose",
})


def _sensitive_key(key: object) -> bool:
    normalized = str(key).casefold().replace("-", "_")
    return any(part in normalized for part in _SENSITIVE_PARTS) and normalized not in _REFERENCE_KEYS


def reject_secret_plaintext(value: Any, *, path: str = "$") -> None:
    """Reject values shaped as inline secret material before persistence/use."""
    if isinstance(value, SecretReference):
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            child = f"{path}.{key}"
            if _sensitive_key(key) and item not in (None, ""):
                raise ValidationError(f"secret plaintext is prohibited at {child}")
            reject_secret_plaintext(item, path=child)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray, memoryview)):
        for index, item in enumerate(value):
            reject_secret_plaintext(item, path=f"{path}[{index}]")


def redact(value: Any, *, max_depth: int = 12, max_items: int = 200) -> Any:
    """Return a bounded, recursively redacted structure for logs/public views."""
    if max_depth < 0:
        return "[TRUNCATED]"
    if isinstance(value, SecretReference):
        return dict(value.public_view())
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= max_items:
                result["_truncated"] = True
                break
            result[str(key)] = REDACTED if _sensitive_key(key) else redact(
                item, max_depth=max_depth - 1, max_items=max_items)
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray, memoryview)):
        items = list(value[:max_items]) if hasattr(value, "__getitem__") else list(value)[:max_items]
        return [redact(item, max_depth=max_depth - 1, max_items=max_items) for item in items]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return REDACTED
    return value
