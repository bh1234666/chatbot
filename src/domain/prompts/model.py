"""Pure values and state machines for CMP-09 PromptPersonaOverlay.

The module imports no adapter, database, HTTP, clock, or global configuration.
Secret persona instructions and prompt/overlay content exist only in internal
authoritative values; every public view is a closed redacted projection.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import re
from types import MappingProxyType
from typing import Any, Mapping


CONTRACT_VERSION = "1.0"


class PromptPersonaError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ValidationFailure(PromptPersonaError):
    def __init__(self, message: str) -> None:
        super().__init__("VALIDATION_ERROR", message)


class PermissionDenied(PromptPersonaError):
    def __init__(self) -> None:
        super().__init__("FORBIDDEN", "Permission denied")


class ResourceNotFound(PromptPersonaError):
    def __init__(self, resource: str) -> None:
        super().__init__("NOT_FOUND", f"{resource} was not found")


class VersionConflict(PromptPersonaError):
    def __init__(self) -> None:
        super().__init__("VERSION_CONFLICT", "Resource concurrency guard does not match")


class StateConflict(PromptPersonaError):
    def __init__(self) -> None:
        super().__init__("STATE_CONFLICT", "Definition transition is not allowed")


class IdempotencyConflict(PromptPersonaError):
    def __init__(self) -> None:
        super().__init__("IDEMPOTENCY_CONFLICT", "Command identity has different canonical input")


def _exact_string(value: Any, name: str, *, minimum: int = 1, maximum: int = 200) -> str:
    if type(value) is not str or not minimum <= len(value) <= maximum:
        raise ValidationFailure(f"{name} is outside its declared string bounds")
    return value


def _nonnegative(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValidationFailure(f"{name} must be a nonnegative integer")
    return value


def _utc(value: Any, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise ValidationFailure(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def content_hash(content: str) -> str:
    _exact_string(content, "content", maximum=200_000)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def canonical_hash(value: Mapping[str, Any]) -> str:
    if not isinstance(value, Mapping):
        raise ValidationFailure("canonical input must be an object")
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        raise ValidationFailure("canonical input is not finite JSON") from None
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class OwnerScope:
    value: str

    def __post_init__(self) -> None:
        _exact_string(self.value, "owner_scope", maximum=500)
        if self.value.endswith("/") or "//" in self.value:
            raise ValidationFailure("owner_scope must be canonical")

    def contains(self, candidate: OwnerScope) -> bool:
        return (type(candidate) is OwnerScope
                and (candidate.value == self.value or candidate.value.startswith(self.value + "/")))


@dataclass(frozen=True, slots=True)
class IdentityEnvelope:
    deployment_id: str
    owner_scope: OwnerScope
    correlation_id: str
    resource_id: str

    def __post_init__(self) -> None:
        _exact_string(self.deployment_id, "deployment_id")
        if type(self.owner_scope) is not OwnerScope:
            raise ValidationFailure("owner_scope must be an OwnerScope")
        _exact_string(self.correlation_id, "correlation_id")
        _exact_string(self.resource_id, "resource_id")


@dataclass(frozen=True, slots=True)
class MutationGuard:
    resource_version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int

    def __post_init__(self) -> None:
        for name in ("resource_version", "activation_epoch", "lease_epoch", "fencing_token"):
            _nonnegative(getattr(self, name), name)


def require_owner_and_guard(*, actor_scope: OwnerScope, resource_scope: OwnerScope,
                            expected: MutationGuard, current: MutationGuard) -> None:
    if (type(actor_scope) is not OwnerScope or type(resource_scope) is not OwnerScope
            or not actor_scope.contains(resource_scope)):
        raise PermissionDenied()
    if type(expected) is not MutationGuard or type(current) is not MutationGuard or expected != current:
        raise VersionConflict()


class DefinitionState(str, Enum):
    DRAFT = "draft"
    VALID = "valid"
    PUBLISHED = "published"
    ENABLED = "enabled"
    DISABLED = "disabled"
    ARCHIVED = "archived"


class BindingState(str, Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    INACTIVE = "inactive"
    ARCHIVED = "archived"


class OverlayState(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"


class PromptKind(str, Enum):
    RUNTIME_STATIC = "runtime_static"
    TOOL_POLICY = "tool_policy"
    RECOVERY = "recovery"
    OPERATION = "operation"


class OverlayKind(str, Enum):
    TOOL = "tool"
    ERROR = "error"
    RECOVERY = "recovery"
    OPERATION = "operation"


@dataclass(frozen=True, slots=True)
class SelectorTerm:
    key: str
    value: str

    def __post_init__(self) -> None:
        if re.fullmatch(r"[a-z][a-z0-9_.-]{0,79}", _exact_string(self.key, "selector key", maximum=80)) is None:
            raise ValidationFailure("selector key is invalid")
        _exact_string(self.value, "selector value", maximum=200)


@dataclass(frozen=True, slots=True)
class PersonaDefinition:
    identity: IdentityEnvelope
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    state: DefinitionState
    name: str
    alias: str
    public_capabilities: tuple[str, ...]
    secret_prompt: str
    source_kind: str
    source_fingerprint: str
    shadow_enabled: bool
    deprecated: bool
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if type(self.identity) is not IdentityEnvelope or type(self.state) is not DefinitionState:
            raise ValidationFailure("persona identity or state type is invalid")
        for name in ("version", "activation_epoch", "lease_epoch", "fencing_token"):
            _nonnegative(getattr(self, name), name)
        _exact_string(self.name, "persona name")
        _exact_string(self.alias, "persona alias")
        if (type(self.public_capabilities) is not tuple or len(self.public_capabilities) > 64
                or len(set(self.public_capabilities)) != len(self.public_capabilities)
                or any(type(item) is not str or not 1 <= len(item) <= 120
                       for item in self.public_capabilities)):
            raise ValidationFailure("public capabilities must be unique bounded strings")
        _exact_string(self.secret_prompt, "persona prompt", maximum=200_000)
        _exact_string(self.source_kind, "source kind", maximum=80)
        fingerprint = _exact_string(self.source_fingerprint, "source fingerprint", maximum=64)
        if len(fingerprint) != 64 or any(ch not in "0123456789abcdef" for ch in fingerprint):
            raise ValidationFailure("source fingerprint must be a lowercase SHA-256 digest")
        if type(self.shadow_enabled) is not bool or type(self.deprecated) is not bool:
            raise ValidationFailure("persona rollout flags must be booleans")
        created, updated = _utc(self.created_at, "created_at"), _utc(self.updated_at, "updated_at")
        if updated < created:
            raise ValidationFailure("updated_at precedes created_at")

    @property
    def guard(self) -> MutationGuard:
        return MutationGuard(self.version, self.activation_epoch, self.lease_epoch, self.fencing_token)

    def _change(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                now: datetime, **changes: Any) -> PersonaDefinition:
        require_owner_and_guard(actor_scope=actor_scope, resource_scope=self.identity.owner_scope,
                                expected=expected, current=self.guard)
        return replace(self, version=self.version + 1, updated_at=_utc(now, "now"), **changes)

    def edit(self, *, actor_scope: OwnerScope, expected: MutationGuard, now: datetime,
             name: str, alias: str, public_capabilities: tuple[str, ...],
             secret_prompt: str) -> PersonaDefinition:
        if self.state is not DefinitionState.DRAFT:
            raise StateConflict()
        return self._change(actor_scope=actor_scope, expected=expected, now=now,
                            name=name, alias=alias, public_capabilities=public_capabilities,
                            secret_prompt=secret_prompt,
                            source_fingerprint=content_hash(secret_prompt))

    def validate(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                 now: datetime) -> PersonaDefinition:
        if self.state is not DefinitionState.DRAFT:
            raise StateConflict()
        return self._change(actor_scope=actor_scope, expected=expected, now=now,
                            state=DefinitionState.VALID)

    def set_shadow(self, *, enabled: bool, actor_scope: OwnerScope,
                   expected: MutationGuard, now: datetime) -> PersonaDefinition:
        if self.state is not DefinitionState.VALID or type(enabled) is not bool:
            raise StateConflict()
        return self._change(actor_scope=actor_scope, expected=expected, now=now,
                            shadow_enabled=enabled)

    def publish(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                now: datetime) -> PersonaDefinition:
        if self.state is not DefinitionState.VALID:
            raise StateConflict()
        return self._change(actor_scope=actor_scope, expected=expected, now=now,
                            state=DefinitionState.PUBLISHED, shadow_enabled=False)

    def deprecate(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                  now: datetime) -> PersonaDefinition:
        if self.state is not DefinitionState.PUBLISHED or self.deprecated:
            raise StateConflict()
        return self._change(actor_scope=actor_scope, expected=expected, now=now,
                            deprecated=True)

    def archive(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                now: datetime) -> PersonaDefinition:
        if self.state is not DefinitionState.PUBLISHED:
            raise StateConflict()
        return self._change(actor_scope=actor_scope, expected=expected, now=now,
                            state=DefinitionState.ARCHIVED)


@dataclass(frozen=True, slots=True)
class PromptDefinition:
    identity: IdentityEnvelope
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    state: DefinitionState
    name: str
    kind: PromptKind
    content: str
    content_hash: str
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if (type(self.identity) is not IdentityEnvelope or type(self.state) is not DefinitionState
                or type(self.kind) is not PromptKind):
            raise ValidationFailure("prompt identity, state, or kind type is invalid")
        for name in ("version", "activation_epoch", "lease_epoch", "fencing_token"):
            _nonnegative(getattr(self, name), name)
        _exact_string(self.name, "prompt name")
        _exact_string(self.content, "prompt content", maximum=200_000)
        if self.content_hash != content_hash(self.content):
            raise ValidationFailure("prompt content hash does not match")
        created, updated = _utc(self.created_at, "created_at"), _utc(self.updated_at, "updated_at")
        if updated < created:
            raise ValidationFailure("updated_at precedes created_at")

    @property
    def guard(self) -> MutationGuard:
        return MutationGuard(self.version, self.activation_epoch, self.lease_epoch, self.fencing_token)

    def _change(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                now: datetime, **changes: Any) -> PromptDefinition:
        require_owner_and_guard(actor_scope=actor_scope, resource_scope=self.identity.owner_scope,
                                expected=expected, current=self.guard)
        return replace(self, version=self.version + 1, updated_at=_utc(now, "now"), **changes)

    def edit(self, *, actor_scope: OwnerScope, expected: MutationGuard,
             now: datetime, name: str, kind: PromptKind,
             content: str) -> PromptDefinition:
        if self.state is not DefinitionState.DRAFT:
            raise StateConflict()
        return self._change(actor_scope=actor_scope, expected=expected, now=now,
                            name=name, kind=kind, content=content,
                            content_hash=content_hash(content))

    def validate(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                 now: datetime) -> PromptDefinition:
        if self.state is not DefinitionState.DRAFT:
            raise StateConflict()
        return self._change(actor_scope=actor_scope, expected=expected, now=now,
                            state=DefinitionState.VALID)

    def publish(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                now: datetime) -> PromptDefinition:
        if self.state is not DefinitionState.VALID:
            raise StateConflict()
        return self._change(actor_scope=actor_scope, expected=expected, now=now,
                            state=DefinitionState.PUBLISHED)


@dataclass(frozen=True, slots=True)
class PersonaBinding:
    identity: IdentityEnvelope
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    state: BindingState
    persona_id: str
    persona_version: int
    channel: str
    target_scope: OwnerScope
    archive_id: str | None
    priority: int
    source: str
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if (type(self.identity) is not IdentityEnvelope or type(self.state) is not BindingState
                or type(self.target_scope) is not OwnerScope):
            raise ValidationFailure("persona binding types are invalid")
        for name in ("version", "activation_epoch", "lease_epoch", "fencing_token",
                     "persona_version", "priority"):
            _nonnegative(getattr(self, name), name)
        _exact_string(self.persona_id, "persona_id")
        _exact_string(self.channel, "channel", maximum=80)
        if self.archive_id is not None:
            _exact_string(self.archive_id, "archive_id")
        _exact_string(self.source, "source", maximum=120)
        created, updated = _utc(self.created_at, "created_at"), _utc(self.updated_at, "updated_at")
        if updated < created:
            raise ValidationFailure("updated_at precedes created_at")

    @property
    def guard(self) -> MutationGuard:
        return MutationGuard(self.version, self.activation_epoch, self.lease_epoch, self.fencing_token)

    def activate(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                 now: datetime) -> PersonaBinding:
        require_owner_and_guard(actor_scope=actor_scope, resource_scope=self.identity.owner_scope,
                                expected=expected, current=self.guard)
        if self.state not in {BindingState.DRAFT, BindingState.INACTIVE}:
            raise StateConflict()
        return replace(self, state=BindingState.ACTIVE, version=self.version + 1,
                       activation_epoch=self.activation_epoch + 1, updated_at=_utc(now, "now"))


@dataclass(frozen=True, slots=True)
class PromptBinding:
    identity: IdentityEnvelope
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    state: BindingState
    prompt_id: str
    prompt_version: int
    target_scope: OwnerScope
    selector: tuple[SelectorTerm, ...]
    priority: int
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if (type(self.identity) is not IdentityEnvelope or type(self.state) is not BindingState
                or type(self.target_scope) is not OwnerScope or type(self.selector) is not tuple
                or any(type(term) is not SelectorTerm for term in self.selector)):
            raise ValidationFailure("prompt binding types are invalid")
        if len(self.selector) > 32 or len({term.key for term in self.selector}) != len(self.selector):
            raise ValidationFailure("prompt selector must be unique and bounded")
        for name in ("version", "activation_epoch", "lease_epoch", "fencing_token",
                     "prompt_version", "priority"):
            _nonnegative(getattr(self, name), name)
        _exact_string(self.prompt_id, "prompt_id")
        created, updated = _utc(self.created_at, "created_at"), _utc(self.updated_at, "updated_at")
        if updated < created:
            raise ValidationFailure("updated_at precedes created_at")

    @property
    def guard(self) -> MutationGuard:
        return MutationGuard(self.version, self.activation_epoch, self.lease_epoch, self.fencing_token)

    def activate(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                 now: datetime) -> PromptBinding:
        require_owner_and_guard(actor_scope=actor_scope, resource_scope=self.identity.owner_scope,
                                expected=expected, current=self.guard)
        if self.state not in {BindingState.DRAFT, BindingState.INACTIVE}:
            raise StateConflict()
        return replace(self, state=BindingState.ACTIVE, version=self.version + 1,
                       activation_epoch=self.activation_epoch + 1, updated_at=_utc(now, "now"))

    def rollback(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                 target_prompt_version: int, now: datetime) -> PromptBinding:
        require_owner_and_guard(actor_scope=actor_scope, resource_scope=self.identity.owner_scope,
                                expected=expected, current=self.guard)
        if self.state is not BindingState.ACTIVE or target_prompt_version >= self.prompt_version:
            raise StateConflict()
        return replace(self, prompt_version=_nonnegative(target_prompt_version, "target_prompt_version"),
                       version=self.version + 1, activation_epoch=self.activation_epoch + 1,
                       updated_at=_utc(now, "now"))


@dataclass(frozen=True, slots=True)
class OperationOverlay:
    identity: IdentityEnvelope
    operation_id: str
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    state: OverlayState
    kind: OverlayKind
    content: str
    content_hash: str
    tool_id: str | None
    error_fingerprint: str | None
    template_id: str
    max_uses: int
    uses: int
    expires_at: datetime
    created_at: datetime
    revoked_at: datetime | None = None
    revoked_reason: str | None = None

    def __post_init__(self) -> None:
        if (type(self.identity) is not IdentityEnvelope or type(self.state) is not OverlayState
                or type(self.kind) is not OverlayKind):
            raise ValidationFailure("overlay identity, state, or kind type is invalid")
        _exact_string(self.operation_id, "operation_id")
        for name in ("version", "activation_epoch", "lease_epoch", "fencing_token",
                     "max_uses", "uses"):
            _nonnegative(getattr(self, name), name)
        if not 1 <= self.max_uses <= 100 or self.uses > self.max_uses:
            raise ValidationFailure("overlay use bounds are invalid")
        _exact_string(self.content, "overlay content", maximum=200_000)
        if self.content_hash != content_hash(self.content):
            raise ValidationFailure("overlay content hash does not match")
        for name in ("tool_id", "error_fingerprint"):
            value = getattr(self, name)
            if value is not None:
                _exact_string(value, name)
        _exact_string(self.template_id, "template_id")
        created, expires = _utc(self.created_at, "created_at"), _utc(self.expires_at, "expires_at")
        if expires <= created:
            raise ValidationFailure("overlay expiry must follow creation")
        if self.revoked_at is not None:
            _utc(self.revoked_at, "revoked_at")
        if self.revoked_reason is not None:
            _exact_string(self.revoked_reason, "revoked_reason", maximum=500)
        if ((self.state is OverlayState.ACTIVE and (self.revoked_at is not None or self.revoked_reason is not None))
                or (self.state is OverlayState.REVOKED
                    and (self.revoked_at is None or self.revoked_reason is None))):
            raise ValidationFailure("overlay revocation facts do not match state")

    @property
    def guard(self) -> MutationGuard:
        return MutationGuard(self.version, self.activation_epoch, self.lease_epoch, self.fencing_token)

    def effective_at(self, now: datetime) -> bool:
        instant = _utc(now, "now")
        return self.state is OverlayState.ACTIVE and self.uses < self.max_uses and instant < self.expires_at

    def consume(self, *, actor_scope: OwnerScope, expected: MutationGuard,
                now: datetime) -> OperationOverlay:
        require_owner_and_guard(actor_scope=actor_scope, resource_scope=self.identity.owner_scope,
                                expected=expected, current=self.guard)
        if not self.effective_at(now):
            raise StateConflict()
        return replace(self, uses=self.uses + 1, version=self.version + 1)

    def revoke(self, *, actor_scope: OwnerScope, expected: MutationGuard,
               now: datetime, reason: str) -> OperationOverlay:
        require_owner_and_guard(actor_scope=actor_scope, resource_scope=self.identity.owner_scope,
                                expected=expected, current=self.guard)
        if self.state is not OverlayState.ACTIVE:
            raise StateConflict()
        return replace(self, state=OverlayState.REVOKED, version=self.version + 1,
                       activation_epoch=self.activation_epoch + 1,
                       revoked_at=_utc(now, "now"), revoked_reason=reason)


@dataclass(frozen=True, slots=True)
class ResolutionContext:
    deployment_id: str
    owner_scope: OwnerScope
    channel: str
    target_scope: OwnerScope
    operation_id: str | None
    attributes: tuple[SelectorTerm, ...]
    now: datetime
    tool_id: str | None = None
    error_fingerprint: str | None = None
    template_id: str | None = None

    def __post_init__(self) -> None:
        _exact_string(self.deployment_id, "deployment_id")
        if (type(self.owner_scope) is not OwnerScope or type(self.target_scope) is not OwnerScope
                or not self.owner_scope.contains(self.target_scope)):
            raise PermissionDenied()
        _exact_string(self.channel, "channel", maximum=80)
        if self.operation_id is not None:
            _exact_string(self.operation_id, "operation_id")
        for name in ("tool_id", "error_fingerprint", "template_id"):
            value = getattr(self, name)
            if value is not None:
                _exact_string(value, name)
        if (type(self.attributes) is not tuple or len(self.attributes) > 64
                or any(type(item) is not SelectorTerm for item in self.attributes)
                or len({item.key for item in self.attributes}) != len(self.attributes)):
            raise ValidationFailure("resolution attributes are invalid")
        _utc(self.now, "now")


@dataclass(frozen=True, slots=True)
class RuntimePersona:
    persona_id: str
    persona_version: int
    binding_id: str
    binding_version: int
    secret_prompt: str
    fingerprint: str

    def __post_init__(self) -> None:
        for name in ("persona_id", "binding_id"):
            _exact_string(getattr(self, name), name)
        _nonnegative(self.persona_version, "persona_version")
        _nonnegative(self.binding_version, "binding_version")
        _exact_string(self.secret_prompt, "secret_prompt", maximum=200_000)
        _digest(self.fingerprint, "persona fingerprint")


@dataclass(frozen=True, slots=True)
class RuntimePromptLayer:
    source: str
    kind: str
    content: str
    fingerprint: str
    precedence: int

    def __post_init__(self) -> None:
        _exact_string(self.source, "layer source", maximum=1000)
        _exact_string(self.kind, "layer kind", maximum=80)
        _exact_string(self.content, "layer content", maximum=200_000)
        _digest(self.fingerprint, "layer fingerprint")
        _nonnegative(self.precedence, "layer precedence")


@dataclass(frozen=True, slots=True)
class RuntimeResolution:
    persona: RuntimePersona | None
    prompts: tuple[RuntimePromptLayer, ...]
    applicable_overlay_ids: tuple[str, ...]
    fingerprint: str

    def __post_init__(self) -> None:
        if self.persona is not None and type(self.persona) is not RuntimePersona:
            raise ValidationFailure("runtime persona is invalid")
        if (type(self.prompts) is not tuple
                or any(type(layer) is not RuntimePromptLayer for layer in self.prompts)):
            raise ValidationFailure("runtime prompt layers are invalid")
        if (type(self.applicable_overlay_ids) is not tuple
                or len(self.applicable_overlay_ids) > 16
                or any(type(item) is not str or not item for item in self.applicable_overlay_ids)
                or len(set(self.applicable_overlay_ids)) != len(self.applicable_overlay_ids)):
            raise ValidationFailure("runtime overlay IDs are invalid")
        _digest(self.fingerprint, "runtime resolution fingerprint")


def _scope_specificity(scope: OwnerScope) -> tuple[int, int]:
    return (scope.value.count("/") + 1, len(scope.value))


def resolve_runtime(*, context: ResolutionContext,
                    personas: tuple[PersonaDefinition, ...],
                    persona_bindings: tuple[PersonaBinding, ...],
                    prompts: tuple[PromptDefinition, ...],
                    prompt_bindings: tuple[PromptBinding, ...],
                    overlays: tuple[OperationOverlay, ...]) -> RuntimeResolution:
    """Resolve deterministically; this pure function never consumes or writes."""
    if any(type(items) is not tuple for items in
           (personas, persona_bindings, prompts, prompt_bindings, overlays)):
        raise ValidationFailure("resolution candidates must be tuples")
    expected_types = (PersonaDefinition, PersonaBinding, PromptDefinition,
                      PromptBinding, OperationOverlay)
    for candidates, expected_type in zip(
            (personas, persona_bindings, prompts, prompt_bindings, overlays),
            expected_types):
        if any(type(item) is not expected_type for item in candidates):
            raise ValidationFailure("resolution candidates contain undeclared values")
    for candidates in (personas, persona_bindings, prompts, prompt_bindings, overlays):
        if any(item.identity.deployment_id != context.deployment_id
               or item.identity.owner_scope != context.owner_scope for item in candidates):
            raise PermissionDenied()
        keys = tuple((item.identity.resource_id, item.version) for item in candidates)
        if len(set(keys)) != len(keys):
            raise ValidationFailure("resolution candidates contain duplicate identities")
    persona_by_key = {(p.identity.resource_id, p.version): p for p in personas
                      if (type(p) is PersonaDefinition
                          and p.state is DefinitionState.PUBLISHED and not p.deprecated)}
    matching_persona = [b for b in persona_bindings
                        if (type(b) is PersonaBinding and b.state is BindingState.ACTIVE
                            and b.identity.owner_scope == context.owner_scope
                            and b.channel == context.channel
                            and b.target_scope.contains(context.target_scope)
                            and (b.persona_id, b.persona_version) in persona_by_key)]
    matching_persona.sort(key=lambda b: (-_scope_specificity(b.target_scope)[0],
                                         -_scope_specificity(b.target_scope)[1],
                                         -b.priority, b.identity.resource_id))
    runtime_persona = None
    if matching_persona:
        binding = matching_persona[0]
        persona = persona_by_key[(binding.persona_id, binding.persona_version)]
        material = f"{persona.identity.resource_id}:{persona.version}:{binding.identity.resource_id}:{binding.version}"
        runtime_persona = RuntimePersona(
            persona.identity.resource_id, persona.version, binding.identity.resource_id,
            binding.version, persona.secret_prompt,
            hashlib.sha256(material.encode("utf-8")).hexdigest())

    attributes = {term.key: term.value for term in context.attributes}
    prompt_by_key = {(p.identity.resource_id, p.version): p for p in prompts
                     if type(p) is PromptDefinition and p.state is DefinitionState.PUBLISHED}
    matching_prompts: list[tuple[PromptBinding, PromptDefinition]] = []
    for binding in prompt_bindings:
        if (type(binding) is not PromptBinding or binding.state is not BindingState.ACTIVE
                or binding.identity.owner_scope != context.owner_scope
                or not binding.target_scope.contains(context.target_scope)):
            continue
        prompt = prompt_by_key.get((binding.prompt_id, binding.prompt_version))
        if prompt is not None and all(attributes.get(term.key) == term.value for term in binding.selector):
            matching_prompts.append((binding, prompt))
    matching_prompts.sort(key=lambda pair: (-_scope_specificity(pair[0].target_scope)[0],
                                             -_scope_specificity(pair[0].target_scope)[1],
                                             -pair[0].priority, pair[1].kind.value,
                                             pair[0].identity.resource_id))
    layers: list[RuntimePromptLayer] = []
    for index, (binding, prompt) in enumerate(matching_prompts):
        layers.append(RuntimePromptLayer(
            f"prompt:{prompt.identity.resource_id}@{prompt.version};binding:{binding.identity.resource_id}@{binding.version}",
            prompt.kind.value, prompt.content, prompt.content_hash, index))

    matching_overlays = [overlay for overlay in overlays
                         if (context.operation_id is not None
                             and overlay.operation_id == context.operation_id
                             and (overlay.tool_id is None or overlay.tool_id == context.tool_id)
                             and (overlay.error_fingerprint is None
                                  or overlay.error_fingerprint == context.error_fingerprint)
                             and overlay.template_id == context.template_id
                             and overlay.effective_at(context.now))]
    if len(matching_overlays) > 16:
        raise ValidationFailure("resolved operation overlays exceed the declared maximum")
    counts = {kind: 0 for kind in OverlayKind}
    for overlay in matching_overlays:
        counts[overlay.kind] += 1
        if counts[overlay.kind] > 16:
            raise ValidationFailure("resolved overlay category exceeds the declared maximum")
    overlay_kind_order = {OverlayKind.TOOL: 0, OverlayKind.ERROR: 1,
                          OverlayKind.RECOVERY: 2, OverlayKind.OPERATION: 3}
    matching_overlays.sort(key=lambda o: (overlay_kind_order[o.kind], o.identity.resource_id))
    start = len(layers)
    for index, overlay in enumerate(matching_overlays, start=start):
        layers.append(RuntimePromptLayer(
            f"overlay:{overlay.identity.resource_id}@{overlay.version}", overlay.kind.value,
            overlay.content, overlay.content_hash, index))
    material = repr((runtime_persona.fingerprint if runtime_persona else None,
                     tuple((layer.source, layer.fingerprint, layer.precedence) for layer in layers)))
    return RuntimeResolution(runtime_persona, tuple(layers),
                             tuple(o.identity.resource_id for o in matching_overlays),
                             hashlib.sha256(material.encode("utf-8")).hexdigest())


def persona_public_view(value: PersonaDefinition) -> Mapping[str, Any]:
    if type(value) is not PersonaDefinition:
        raise ValidationFailure("persona view requires an exact PersonaDefinition")
    view = MappingProxyType({
        "persona_id": value.identity.resource_id, "version": value.version,
        "state": value.state.value, "name": value.name, "alias": value.alias,
        "public_capabilities": value.public_capabilities,
        "source_kind": value.source_kind, "source_fingerprint": value.source_fingerprint,
        "shadow_enabled": value.shadow_enabled, "deprecated": value.deprecated,
        "prompt": "[REDACTED]", "updated_at": value.updated_at.isoformat(),
    })
    validate_public_view("persona", view)
    return view


def prompt_public_view(value: PromptDefinition) -> Mapping[str, Any]:
    if type(value) is not PromptDefinition:
        raise ValidationFailure("prompt view requires an exact PromptDefinition")
    view = MappingProxyType({
        "prompt_id": value.identity.resource_id, "version": value.version,
        "state": value.state.value, "name": value.name, "kind": value.kind.value,
        "content_hash": value.content_hash, "content": "[REDACTED]",
        "updated_at": value.updated_at.isoformat(),
    })
    validate_public_view("prompt", view)
    return view


def persona_binding_public_view(value: PersonaBinding) -> Mapping[str, Any]:
    if type(value) is not PersonaBinding:
        raise ValidationFailure("persona binding view requires an exact value")
    view = MappingProxyType({
        "binding_id": value.identity.resource_id, "version": value.version,
        "state": value.state.value, "persona_id": value.persona_id,
        "persona_version": value.persona_version, "channel": value.channel,
        "target_scope": value.target_scope.value, "archive_id": value.archive_id,
        "priority": value.priority, "source": value.source,
    })
    validate_public_view("persona_binding", view)
    return view


def prompt_binding_public_view(value: PromptBinding) -> Mapping[str, Any]:
    if type(value) is not PromptBinding:
        raise ValidationFailure("prompt binding view requires an exact value")
    view = MappingProxyType({
        "binding_id": value.identity.resource_id, "version": value.version,
        "state": value.state.value, "prompt_id": value.prompt_id,
        "prompt_version": value.prompt_version, "target_scope": value.target_scope.value,
        "selector": tuple(MappingProxyType({"key": term.key, "value": term.value})
                          for term in value.selector),
        "priority": value.priority,
    })
    validate_public_view("prompt_binding", view)
    return view


def overlay_public_view(value: OperationOverlay, *, now: datetime) -> Mapping[str, Any]:
    if type(value) is not OperationOverlay:
        raise ValidationFailure("overlay view requires an exact value")
    effective = value.effective_at(now)
    view = MappingProxyType({
        "overlay_id": value.identity.resource_id, "operation_id": value.operation_id,
        "version": value.version, "state": value.state.value, "effective": effective,
        "kind": value.kind.value,
        "content_hash": value.content_hash, "content": "[REDACTED]",
        "template_id": value.template_id, "max_uses": value.max_uses,
        "uses": value.uses, "expires_at": value.expires_at.isoformat(),
        "revoked_at": value.revoked_at.isoformat() if value.revoked_at else None,
        "revoked_reason": value.revoked_reason,
    })
    validate_public_view("overlay", view)
    return view


def resolution_public_view(value: RuntimeResolution) -> Mapping[str, Any]:
    if type(value) is not RuntimeResolution:
        raise ValidationFailure("resolution view requires an exact value")
    view = MappingProxyType({
        "persona": (None if value.persona is None else MappingProxyType({
            "persona_id": value.persona.persona_id,
            "persona_version": value.persona.persona_version,
            "binding_id": value.persona.binding_id,
            "binding_version": value.persona.binding_version,
            "fingerprint": value.persona.fingerprint,
        })),
        "prompt_layers": tuple(MappingProxyType({
            "source": layer.source, "kind": layer.kind,
            "fingerprint": layer.fingerprint, "precedence": layer.precedence,
            "content": "[REDACTED]",
        }) for layer in value.prompts),
        "overlay_ids": value.applicable_overlay_ids,
        "fingerprint": value.fingerprint,
    })
    validate_public_view("resolution", view)
    return view


def _digest(value: Any, name: str) -> None:
    text = _exact_string(value, name, maximum=64)
    if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
        raise ValidationFailure(f"{name} must be a lowercase SHA-256 digest")


def _closed_view(value: Any, keys: frozenset[str], name: str) -> Mapping[str, Any]:
    if type(value) is not MappingProxyType or frozenset(value.keys()) != keys:
        raise ValidationFailure(f"{name} is not an exact closed public view")
    return value


def _view_int(value: Any, name: str) -> None:
    _nonnegative(value, name)


def _view_enum(value: Any, allowed: set[str], name: str) -> None:
    if type(value) is not str or value not in allowed:
        raise ValidationFailure(f"{name} is invalid")


def validate_public_view(resource_kind: str, value: Mapping[str, Any]) -> None:
    """Fail closed on unknown, mutable, content-bearing, or mistyped public fields."""
    _exact_string(resource_kind, "resource_kind", maximum=80)
    if resource_kind == "persona":
        view = _closed_view(value, frozenset({
            "persona_id", "version", "state", "name", "alias", "public_capabilities",
            "source_kind", "source_fingerprint", "shadow_enabled", "deprecated",
            "prompt", "updated_at"}), "persona")
        for name in ("persona_id", "name", "alias", "source_kind", "updated_at"):
            _exact_string(view[name], name, maximum=500)
        _view_int(view["version"], "version")
        _view_enum(view["state"], {state.value for state in DefinitionState}, "persona state")
        caps = view["public_capabilities"]
        if (type(caps) is not tuple or len(caps) > 64
                or any(type(item) is not str or not 1 <= len(item) <= 120 for item in caps)
                or len(set(caps)) != len(caps)):
            raise ValidationFailure("persona capabilities are invalid")
        _digest(view["source_fingerprint"], "source_fingerprint")
        if type(view["shadow_enabled"]) is not bool or type(view["deprecated"]) is not bool:
            raise ValidationFailure("persona rollout flags are invalid")
        if view["prompt"] != "[REDACTED]":
            raise ValidationFailure("persona prompt is not redacted")
        return
    if resource_kind == "prompt":
        view = _closed_view(value, frozenset({
            "prompt_id", "version", "state", "name", "kind", "content_hash",
            "content", "updated_at"}), "prompt")
        for name in ("prompt_id", "name", "updated_at"):
            _exact_string(view[name], name, maximum=500)
        _view_int(view["version"], "version")
        _view_enum(view["state"], {state.value for state in DefinitionState}, "prompt state")
        _view_enum(view["kind"], {kind.value for kind in PromptKind}, "prompt kind")
        _digest(view["content_hash"], "content_hash")
        if view["content"] != "[REDACTED]":
            raise ValidationFailure("prompt content is not redacted")
        return
    if resource_kind in {"persona_binding", "prompt_binding"}:
        expected = (frozenset({"binding_id", "version", "state", "persona_id",
            "persona_version", "channel", "target_scope", "archive_id", "priority", "source"})
            if resource_kind == "persona_binding" else
            frozenset({"binding_id", "version", "state", "prompt_id", "prompt_version",
                       "target_scope", "selector", "priority"}))
        view = _closed_view(value, expected, resource_kind)
        for name in ("binding_id", "target_scope"):
            _exact_string(view[name], name, maximum=500)
        for name in ("version", "priority"):
            _view_int(view[name], name)
        _view_enum(view["state"], {state.value for state in BindingState}, "binding state")
        if resource_kind == "persona_binding":
            for name in ("persona_id", "channel", "source"):
                _exact_string(view[name], name, maximum=500)
            _view_int(view["persona_version"], "persona_version")
            if view["archive_id"] is not None:
                _exact_string(view["archive_id"], "archive_id")
        else:
            _exact_string(view["prompt_id"], "prompt_id")
            _view_int(view["prompt_version"], "prompt_version")
            selector = view["selector"]
            if type(selector) is not tuple or len(selector) > 32:
                raise ValidationFailure("public prompt selector is invalid")
            selector_keys: set[str] = set()
            for term in selector:
                item = _closed_view(term, frozenset({"key", "value"}), "selector term")
                SelectorTerm(item["key"], item["value"])
                if item["key"] in selector_keys:
                    raise ValidationFailure("public prompt selector has duplicate keys")
                selector_keys.add(item["key"])
        return
    if resource_kind == "overlay":
        view = _closed_view(value, frozenset({
            "overlay_id", "operation_id", "version", "state", "effective", "kind",
            "content_hash", "content", "template_id", "max_uses", "uses",
            "expires_at", "revoked_at", "revoked_reason"}), "overlay")
        for name in ("overlay_id", "operation_id", "template_id", "expires_at"):
            _exact_string(view[name], name, maximum=500)
        for name in ("version", "max_uses", "uses"):
            _view_int(view[name], name)
        if type(view["effective"]) is not bool:
            raise ValidationFailure("overlay public state is invalid")
        _view_enum(view["state"], {s.value for s in OverlayState}, "overlay state")
        _view_enum(view["kind"], {kind.value for kind in OverlayKind}, "overlay kind")
        _digest(view["content_hash"], "content_hash")
        if view["content"] != "[REDACTED]":
            raise ValidationFailure("overlay content is not redacted")
        for name in ("revoked_at", "revoked_reason"):
            if view[name] is not None:
                _exact_string(view[name], name, maximum=500)
        return
    if resource_kind == "resolution":
        view = _closed_view(value, frozenset({
            "persona", "prompt_layers", "overlay_ids", "fingerprint"}), "resolution")
        persona = view["persona"]
        if persona is not None:
            item = _closed_view(persona, frozenset({"persona_id", "persona_version",
                "binding_id", "binding_version", "fingerprint"}), "resolved persona")
            for name in ("persona_id", "binding_id"):
                _exact_string(item[name], name)
            for name in ("persona_version", "binding_version"):
                _view_int(item[name], name)
            _digest(item["fingerprint"], "persona fingerprint")
        layers = view["prompt_layers"]
        if type(layers) is not tuple or len(layers) > 200:
            raise ValidationFailure("resolved prompt layers are invalid")
        for layer in layers:
            item = _closed_view(layer, frozenset({"source", "kind", "fingerprint",
                                                  "precedence", "content"}), "prompt layer")
            _exact_string(item["source"], "layer source", maximum=1000)
            _view_enum(item["kind"], ({kind.value for kind in PromptKind}
                                      | {kind.value for kind in OverlayKind}), "layer kind")
            _digest(item["fingerprint"], "layer fingerprint")
            _view_int(item["precedence"], "precedence")
            if item["content"] != "[REDACTED]":
                raise ValidationFailure("resolved layer content is not redacted")
        overlay_ids = view["overlay_ids"]
        if (type(overlay_ids) is not tuple or len(overlay_ids) > 16
                or any(type(item) is not str or not item for item in overlay_ids)
                or len(set(overlay_ids)) != len(overlay_ids)):
            raise ValidationFailure("resolved overlay IDs are invalid")
        _digest(view["fingerprint"], "resolution fingerprint")
        return
    raise ValidationFailure("public projection kind is undeclared")
