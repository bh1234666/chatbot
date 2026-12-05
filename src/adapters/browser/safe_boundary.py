"""Pure validation boundary for browser/process actions.

It deliberately performs no navigation, process management, network access, or QQ send.
Validated values may be handed to a separately authorized runtime adapter.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlsplit

from src.domain.tool_execution.errors import PermissionDenied, ValidationError
from src.domain.tool_execution.model import (
    OwnedProcessIdentity, ToolPrincipal, exact_bool, exact_hash, exact_int, exact_string,
)


class BrowserAction(str, Enum):
    NAVIGATE = "navigate"
    READ_VISIBLE_STATE = "read_visible_state"
    MUTATE_SAME_ORIGIN = "mutate_same_origin"
    QQ_OUTBOUND = "qq_outbound"


@dataclass(frozen=True, slots=True)
class BrowserActionIntent:
    request_id: str
    action: BrowserAction
    target_url: str
    deployment_id: str
    owner_scope: str
    csrf_token_hash: str | None
    supervised: bool
    human_confirmation_id: str | None
    payload_chars: int

    def __post_init__(self) -> None:
        exact_string(self.request_id, "request_id", 128)
        if type(self.action) is not BrowserAction:
            raise ValidationError("browser action is not closed")
        exact_string(self.target_url, "target_url", 2048)
        exact_string(self.deployment_id, "deployment_id", 64)
        exact_string(self.owner_scope, "owner_scope", 500)
        if self.csrf_token_hash is not None:
            exact_hash(self.csrf_token_hash, "csrf_token_hash")
        exact_bool(self.supervised, "supervised")
        if self.human_confirmation_id is not None:
            exact_string(self.human_confirmation_id, "human_confirmation_id", 200)
        exact_int(self.payload_chars, "payload_chars", 0, 200_000)


class BrowserSafetyBoundary:
    """Fail-closed policy that preserves supervised QQ capability without invoking it."""

    def __init__(self, *, allowed_origins: frozenset[str]) -> None:
        if type(allowed_origins) is not frozenset or not allowed_origins:
            raise ValidationError("allowed_origins must be a nonempty frozen set")
        self._allowed_origins = frozenset(self._canonical_origin(item) for item in allowed_origins)

    def validate(self, principal: ToolPrincipal, intent: BrowserActionIntent) -> BrowserActionIntent:
        if (principal.deployment_id != intent.deployment_id
                or not principal.owner_scope.contains(type(principal.owner_scope)(intent.owner_scope))):
            raise PermissionDenied("browser action escaped deployment or owner scope")
        origin = self._canonical_origin(intent.target_url)
        if origin not in self._allowed_origins:
            raise PermissionDenied("browser target is not an allowlisted same origin")
        if intent.action in (BrowserAction.MUTATE_SAME_ORIGIN, BrowserAction.QQ_OUTBOUND):
            if intent.csrf_token_hash is None:
                raise PermissionDenied("state-changing browser action requires CSRF binding")
        if intent.action is BrowserAction.QQ_OUTBOUND:
            if "qq.outbound" not in principal.permissions:
                raise PermissionDenied("QQ outbound permission is absent")
        return intent

    @staticmethod
    def _canonical_origin(url: str) -> str:
        parsed = urlsplit(exact_string(url, "url", 2048))
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise ValidationError("browser URL scheme/authority is invalid")
        host = parsed.hostname.lower()
        if host not in ("localhost", "127.0.0.1", "::1"):
            raise PermissionDenied("browser control is loopback-only")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return f"{parsed.scheme}://[{host}]:{port}" if ":" in host else f"{parsed.scheme}://{host}:{port}"
