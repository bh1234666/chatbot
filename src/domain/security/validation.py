"""Closed typed boundary validation shared by CMP-10 application DTOs."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Iterable
from uuid import UUID

from .model import CONTRACT_VERSION, ValidationError
from .redaction import reject_secret_plaintext


AUTH_INPUT_FIELDS = frozenset({
    "name", "description", "content", "enabled", "mode", "target_id",
    "configuration", "items", "message", "locale",
})


def require_closed(mapping: Mapping[str, Any], allowed: Iterable[str], *, name: str) -> None:
    unknown = set(mapping).difference(allowed)
    if unknown:
        raise ValidationError(f"{name} contains undeclared fields")


def require_contract_version(value: object) -> str:
    if value != CONTRACT_VERSION:
        raise ValidationError("unsupported contract version")
    return CONTRACT_VERSION


def require_uuid(value: object, *, name: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a UUID string")
    try:
        UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise ValidationError(f"{name} must be a UUID string") from None
    return value


def require_string(value: object, *, name: str, minimum: int = 0,
                   maximum: int | None = None) -> str:
    if not isinstance(value, str) or len(value) < minimum or (maximum is not None and len(value) > maximum):
        raise ValidationError(f"{name} is outside its declared string bounds")
    return value


def require_nonnegative_integer(value: object, *, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValidationError(f"{name} must be a nonnegative integer")
    return value


def validate_auth_input(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationError("input must be an object")
    if len(value) > 12:
        raise ValidationError("input exceeds maxProperties")
    require_closed(value, AUTH_INPUT_FIELDS, name="input")
    result = dict(value)
    bounds = {"name": 200, "description": 4000, "content": 200000,
              "mode": 80, "target_id": 200, "message": 200000}
    for field, maximum in bounds.items():
        if field in result:
            require_string(result[field], name=field, maximum=maximum)
    if "enabled" in result and not isinstance(result["enabled"], bool):
        raise ValidationError("enabled must be a boolean")
    if "configuration" in result and not isinstance(result["configuration"], Mapping):
        raise ValidationError("configuration must be an object")
    if "items" in result:
        items = result["items"]
        if not isinstance(items, list) or len(items) > 200 or any(not isinstance(item, Mapping) for item in items):
            raise ValidationError("items must be an array of at most 200 objects")
    if "locale" in result and result["locale"] not in {"zh-CN", "en"}:
        raise ValidationError("locale is unsupported")
    reject_secret_plaintext(result)
    return result
