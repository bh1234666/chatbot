"""Closed application DTOs for CMP-09."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping

from src.domain.prompts import (
    CONTRACT_VERSION, BindingState, DefinitionState, IdentityEnvelope,
    MutationGuard, OperationOverlay, OverlayKind, OverlayState, OwnerScope,
    PersonaBinding, PersonaDefinition, PromptBinding, PromptDefinition,
    PromptKind, ResolutionContext, SelectorTerm,
    ValidationFailure, canonical_hash, content_hash, validate_public_view,
)


def _string(value: Any, name: str, maximum: int = 200) -> str:
    if type(value) is not str or not 1 <= len(value) <= maximum:
        raise ValidationFailure(f"{name} is outside its declared bounds")
    return value


def _stamp(value: Any, name: str) -> int:
    if type(value) is not int or not 0 <= value <= 9_223_372_036_854_775_807:
        raise ValidationFailure(f"{name} is outside its declared bounds")
    return value


def _sha256(value: Any, name: str) -> str:
    text = _string(value, name, 64)
    if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
        raise ValidationFailure(f"{name} must be a lowercase SHA-256 digest")
    return text


@dataclass(frozen=True, slots=True)
class Principal:
    principal_id: str
    owner_scope: OwnerScope
    capabilities: tuple[str, ...]

    def __post_init__(self) -> None:
        _string(self.principal_id, "principal_id")
        if (type(self.owner_scope) is not OwnerScope or type(self.capabilities) is not tuple
                or len(self.capabilities) > 64 or len(set(self.capabilities)) != len(self.capabilities)
                or any(type(item) is not str or not 1 <= len(item) <= 120
                       for item in self.capabilities)):
            raise ValidationFailure("principal is invalid")

    def require(self, scope: OwnerScope, capability: str) -> None:
        if (type(scope) is not OwnerScope or not self.owner_scope.contains(scope)
                or capability not in self.capabilities):
            from src.domain.prompts import PermissionDenied
            raise PermissionDenied()


@dataclass(frozen=True, slots=True)
class CommandContext:
    principal: Principal
    deployment_id: str
    owner_scope: OwnerScope
    correlation_id: str
    request_id: str
    idempotency_key: str
    guard: MutationGuard
    contract_version: str = CONTRACT_VERSION

    def __post_init__(self) -> None:
        if type(self.principal) is not Principal or type(self.owner_scope) is not OwnerScope:
            raise ValidationFailure("command context types are invalid")
        for name in ("deployment_id", "correlation_id", "request_id", "idempotency_key"):
            _string(getattr(self, name), name, 500)
        if type(self.guard) is not MutationGuard or self.contract_version != CONTRACT_VERSION:
            raise ValidationFailure("command guard or contract version is invalid")
        self.principal.require(self.owner_scope, "prompts.write")

    def request_hash(self, operation: str, fields: Mapping[str, Any]) -> str:
        _string(operation, "operation", 120)
        return canonical_hash({
            "contract_version": self.contract_version,
            "principal_id": self.principal.principal_id,
            "deployment_id": self.deployment_id,
            "owner_scope": self.owner_scope.value,
            "request_id": self.request_id,
            "operation": operation,
            "guard": {
                "resource_version": self.guard.resource_version,
                "activation_epoch": self.guard.activation_epoch,
                "lease_epoch": self.guard.lease_epoch,
                "fencing_token": self.guard.fencing_token,
            },
            "input": dict(fields),
        })


@dataclass(frozen=True, slots=True)
class QueryContext:
    principal: Principal
    deployment_id: str
    owner_scope: OwnerScope
    resource_id: str | None = None
    limit: int = 100
    cursor: str | None = None
    contract_version: str = CONTRACT_VERSION

    def __post_init__(self) -> None:
        if type(self.principal) is not Principal or type(self.owner_scope) is not OwnerScope:
            raise ValidationFailure("query context types are invalid")
        _string(self.deployment_id, "deployment_id")
        if self.resource_id is not None:
            _string(self.resource_id, "resource_id")
        if type(self.limit) is not int or not 1 <= self.limit <= 200:
            raise ValidationFailure("query limit is invalid")
        if self.cursor is not None:
            _string(self.cursor, "cursor", 1000)
        if self.contract_version != CONTRACT_VERSION:
            raise ValidationFailure("contract version is invalid")
        self.principal.require(self.owner_scope, "prompts.read")


@dataclass(frozen=True, slots=True)
class CreatePersona:
    context: CommandContext
    name: str
    alias: str
    public_capabilities: tuple[str, ...]
    secret_prompt: str
    source_kind: str = "managed"

    def __post_init__(self) -> None:
        if type(self.context) is not CommandContext:
            raise ValidationFailure("persona context is invalid")
        _string(self.name, "name"); _string(self.alias, "alias")
        _string(self.source_kind, "source_kind", 80)
        content_hash(self.secret_prompt)
        if (type(self.public_capabilities) is not tuple
                or len(self.public_capabilities) > 64
                or len(set(self.public_capabilities)) != len(self.public_capabilities)
                or any(type(item) is not str or not 1 <= len(item) <= 120
                       for item in self.public_capabilities)):
            raise ValidationFailure("public capabilities are invalid")


@dataclass(frozen=True, slots=True)
class EditPersona:
    context: CommandContext
    persona_id: str
    name: str
    alias: str
    public_capabilities: tuple[str, ...]
    secret_prompt: str

    def __post_init__(self) -> None:
        CreatePersona(self.context, self.name, self.alias,
                      self.public_capabilities, self.secret_prompt)
        _string(self.persona_id, "persona_id")


class PersonaAction(str, Enum):
    VALIDATE = "validate"
    ENTER_SHADOW = "enter_shadow"
    EXIT_SHADOW = "exit_shadow"
    PUBLISH = "publish"
    DEPRECATE = "deprecate"
    ARCHIVE = "archive"


@dataclass(frozen=True, slots=True)
class ChangePersona:
    context: CommandContext
    persona_id: str
    action: PersonaAction

    def __post_init__(self) -> None:
        if type(self.context) is not CommandContext or type(self.action) is not PersonaAction:
            raise ValidationFailure("persona change types are invalid")
        _string(self.persona_id, "persona_id")


@dataclass(frozen=True, slots=True)
class CreatePrompt:
    context: CommandContext
    name: str
    kind: PromptKind
    content: str

    def __post_init__(self) -> None:
        if type(self.context) is not CommandContext or type(self.kind) is not PromptKind:
            raise ValidationFailure("prompt create types are invalid")
        _string(self.name, "name"); content_hash(self.content)


@dataclass(frozen=True, slots=True)
class EditPrompt:
    context: CommandContext
    prompt_id: str
    name: str
    kind: PromptKind
    content: str

    def __post_init__(self) -> None:
        CreatePrompt(self.context, self.name, self.kind, self.content)
        _string(self.prompt_id, "prompt_id")


class PromptAction(str, Enum):
    VALIDATE = "validate"
    PUBLISH = "publish"


@dataclass(frozen=True, slots=True)
class ChangePrompt:
    context: CommandContext
    prompt_id: str
    action: PromptAction

    def __post_init__(self) -> None:
        if type(self.context) is not CommandContext or type(self.action) is not PromptAction:
            raise ValidationFailure("prompt change types are invalid")
        _string(self.prompt_id, "prompt_id")


@dataclass(frozen=True, slots=True)
class CreatePersonaBinding:
    context: CommandContext
    persona_id: str
    persona_version: int
    channel: str
    target_scope: OwnerScope
    archive_id: str | None
    priority: int
    source: str

    def __post_init__(self) -> None:
        if type(self.context) is not CommandContext or type(self.target_scope) is not OwnerScope:
            raise ValidationFailure("persona binding types are invalid")
        for name in ("persona_version", "priority"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValidationFailure(f"{name} is invalid")
        _string(self.persona_id, "persona_id"); _string(self.channel, "channel", 80)
        _string(self.source, "source", 120)
        if self.archive_id is not None:
            _string(self.archive_id, "archive_id")
        self.context.principal.require(self.target_scope, "prompts.write")


@dataclass(frozen=True, slots=True)
class CreatePromptBinding:
    context: CommandContext
    prompt_id: str
    prompt_version: int
    target_scope: OwnerScope
    selector: tuple[SelectorTerm, ...]
    priority: int

    def __post_init__(self) -> None:
        if (type(self.context) is not CommandContext or type(self.target_scope) is not OwnerScope
                or type(self.selector) is not tuple or len(self.selector) > 32
                or any(type(term) is not SelectorTerm for term in self.selector)
                or len({term.key for term in self.selector}) != len(self.selector)):
            raise ValidationFailure("prompt binding types are invalid")
        for name in ("prompt_version", "priority"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValidationFailure(f"{name} is invalid")
        _string(self.prompt_id, "prompt_id")
        self.context.principal.require(self.target_scope, "prompts.write")


class BindingAction(str, Enum):
    ACTIVATE = "activate"
    ROLLBACK = "rollback"


@dataclass(frozen=True, slots=True)
class ChangeBinding:
    context: CommandContext
    binding_id: str
    action: BindingAction
    target_prompt_version: int | None = None

    def __post_init__(self) -> None:
        if type(self.context) is not CommandContext or type(self.action) is not BindingAction:
            raise ValidationFailure("binding change types are invalid")
        _string(self.binding_id, "binding_id")
        if (self.target_prompt_version is not None
                and (type(self.target_prompt_version) is not int or self.target_prompt_version < 0)):
            raise ValidationFailure("target prompt version is invalid")
        if self.action is BindingAction.ROLLBACK and self.target_prompt_version is None:
            raise ValidationFailure("rollback requires a target prompt version")


@dataclass(frozen=True, slots=True)
class CreateOverlay:
    context: CommandContext
    operation_id: str
    kind: OverlayKind
    content: str
    tool_id: str | None
    error_fingerprint: str | None
    template_id: str
    max_uses: int
    expires_at: datetime

    def __post_init__(self) -> None:
        if (type(self.context) is not CommandContext or type(self.kind) is not OverlayKind
                or type(self.expires_at) is not datetime or self.expires_at.tzinfo is None
                or type(self.max_uses) is not int or not 1 <= self.max_uses <= 100):
            raise ValidationFailure("overlay create types are invalid")
        _string(self.operation_id, "operation_id"); _string(self.template_id, "template_id")
        content_hash(self.content)
        for name in ("tool_id", "error_fingerprint"):
            value = getattr(self, name)
            if value is not None:
                _string(value, name)


class OverlayAction(str, Enum):
    CONSUME = "consume"
    REVOKE = "revoke"


@dataclass(frozen=True, slots=True)
class ChangeOverlay:
    context: CommandContext
    operation_id: str
    overlay_id: str
    action: OverlayAction
    reason: str = "consumed"

    def __post_init__(self) -> None:
        if type(self.context) is not CommandContext or type(self.action) is not OverlayAction:
            raise ValidationFailure("overlay change types are invalid")
        _string(self.operation_id, "operation_id"); _string(self.overlay_id, "overlay_id")
        _string(self.reason, "reason", 500)


@dataclass(frozen=True, slots=True)
class ResolvePrompt:
    context: QueryContext
    resolution: ResolutionContext

    def __post_init__(self) -> None:
        if (type(self.context) is not QueryContext or type(self.resolution) is not ResolutionContext
                or self.context.deployment_id != self.resolution.deployment_id
                or self.context.owner_scope != self.resolution.owner_scope):
            raise ValidationFailure("resolution request identities are invalid")


class ResultKind(str, Enum):
    PERSONA = "persona"
    PROMPT = "prompt"
    PERSONA_BINDING = "persona_binding"
    PROMPT_BINDING = "prompt_binding"
    OVERLAY = "overlay"
    RESOLUTION = "resolution"


@dataclass(frozen=True, slots=True)
class CommandResult:
    kind: ResultKind
    deployment_id: str
    owner_scope: OwnerScope
    resource_id: str
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    state: str
    public_view: Mapping[str, Any]
    event_ids: tuple[int, ...] = ()
    replayed: bool = False

    def __post_init__(self) -> None:
        if type(self.kind) is not ResultKind or type(self.owner_scope) is not OwnerScope:
            raise ValidationFailure("result kind is invalid")
        _string(self.deployment_id, "result deployment_id")
        _string(self.resource_id, "result resource_id")
        for name in ("version", "activation_epoch", "lease_epoch", "fencing_token"):
            _stamp(getattr(self, name), name)
        _string(self.state, "result state", 80)
        if type(self.public_view) is not MappingProxyType:
            raise ValidationFailure("result view must be a closed immutable mapping")
        validate_public_view(self.kind.value, self.public_view)
        identity_fields = {
            ResultKind.PERSONA: "persona_id", ResultKind.PROMPT: "prompt_id",
            ResultKind.PERSONA_BINDING: "binding_id",
            ResultKind.PROMPT_BINDING: "binding_id", ResultKind.OVERLAY: "overlay_id",
        }
        if self.kind is ResultKind.RESOLUTION:
            if self.state != "resolved":
                raise ValidationFailure("resolution result state is invalid")
        elif (self.public_view["state"] != self.state
              or self.public_view[identity_fields[self.kind]] != self.resource_id):
            raise ValidationFailure("result state or resource identity does not match its public view")
        if (type(self.event_ids) is not tuple
                or any(type(item) is not int or item < 1 for item in self.event_ids)
                or type(self.replayed) is not bool):
            raise ValidationFailure("result event or replay facts are invalid")

    def as_replay(self) -> CommandResult:
        return self


@dataclass(frozen=True, slots=True)
class DomainEvent:
    event_id: int
    stream_id: str
    stream_sequence: int
    event_type: str
    correlation_id: str
    actor_id: str
    deployment_id: str
    owner_scope: OwnerScope
    resource_id: str
    occurred_at: datetime
    version: int
    activation_epoch: int
    lease_epoch: int
    fencing_token: int
    attributes: tuple[tuple[str, str | int | bool], ...]

    def __post_init__(self) -> None:
        if type(self.event_id) is not int or self.event_id < 1:
            raise ValidationFailure("event_id is invalid")
        if type(self.stream_sequence) is not int or self.stream_sequence < 1:
            raise ValidationFailure("stream_sequence is invalid")
        for name in ("stream_id", "event_type", "correlation_id", "actor_id",
                     "deployment_id", "resource_id"):
            _string(getattr(self, name), name, 500)
        if self.stream_id != f"prompt-persona:{self.resource_id}" or not self.event_type.startswith("prompt_persona."):
            raise ValidationFailure("event stream or type is invalid")
        if type(self.owner_scope) is not OwnerScope or type(self.occurred_at) is not datetime or self.occurred_at.tzinfo is None:
            raise ValidationFailure("event scope or time is invalid")
        for name in ("version", "activation_epoch", "lease_epoch", "fencing_token"):
            _stamp(getattr(self, name), name)
        if type(self.attributes) is not tuple or len(self.attributes) > 32:
            raise ValidationFailure("event attributes are invalid")
        seen: set[str] = set()
        for attribute in self.attributes:
            if type(attribute) is not tuple or len(attribute) != 2:
                raise ValidationFailure("event attribute is not a pair")
            key, value = attribute
            _string(key, "event attribute key", 80)
            if key not in {"kind", "state"} or key in seen:
                raise ValidationFailure("event attribute key is undeclared or duplicated")
            seen.add(key)
            if type(value) not in {str, int, bool}:
                raise ValidationFailure("event attribute value is invalid")
            if type(value) is str:
                _string(value, "event attribute value", 500)
            elif type(value) is int:
                _stamp(value, "event attribute integer")
        if seen != {"kind", "state"}:
            raise ValidationFailure("event facts are incomplete")
        facts = dict(self.attributes)
        if facts["kind"] not in {kind.value for kind in ResultKind}:
            raise ValidationFailure("event result kind is invalid")
        declared_states = ({state.value for state in DefinitionState}
                           | {state.value for state in BindingState}
                           | {state.value for state in OverlayState})
        if type(facts["state"]) is not str or facts["state"] not in declared_states:
            raise ValidationFailure("event state is invalid")


@dataclass(frozen=True, slots=True)
class CommandReceipt:
    principal_id: str
    idempotency_key: str
    request_hash: str
    deployment_id: str
    owner_scope: OwnerScope
    operation: str
    requested_resource_id: str
    result_kind: ResultKind
    result: CommandResult

    def __post_init__(self) -> None:
        _string(self.principal_id, "receipt principal_id")
        _string(self.idempotency_key, "receipt idempotency_key", 500)
        _sha256(self.request_hash, "receipt request_hash")
        _string(self.deployment_id, "receipt deployment_id")
        _string(self.operation, "receipt operation", 120)
        _string(self.requested_resource_id, "receipt requested_resource_id")
        if (type(self.owner_scope) is not OwnerScope or type(self.result) is not CommandResult
                or type(self.result_kind) is not ResultKind
                or self.result.deployment_id != self.deployment_id
                or self.result.owner_scope != self.owner_scope
                or self.result.resource_id != self.requested_resource_id
                or self.result.kind is not self.result_kind):
            raise ValidationFailure("receipt identity or result is invalid")


@dataclass(frozen=True, slots=True)
class PublicProjection:
    deployment_id: str
    owner_scope: OwnerScope
    resource_kind: str
    resource_id: str
    view: Mapping[str, Any]

    def __post_init__(self) -> None:
        _string(self.deployment_id, "projection deployment_id")
        if type(self.owner_scope) is not OwnerScope:
            raise ValidationFailure("projection owner scope is invalid")
        _string(self.resource_kind, "projection resource_kind", 80)
        _string(self.resource_id, "projection resource_id")
        if type(self.view) is not MappingProxyType:
            raise ValidationFailure("projection view must be a closed immutable mapping")
        validate_public_view(self.resource_kind, self.view)
        identity_fields = {
            "persona": "persona_id", "prompt": "prompt_id",
            "persona_binding": "binding_id", "prompt_binding": "binding_id",
            "overlay": "overlay_id",
        }
        if (self.resource_kind != "resolution"
                and self.view[identity_fields[self.resource_kind]] != self.resource_id):
            raise ValidationFailure("projection resource identity does not match its view")


@dataclass(frozen=True, slots=True)
class ResolutionSnapshot:
    personas: tuple[PersonaDefinition, ...]
    persona_bindings: tuple[PersonaBinding, ...]
    prompts: tuple[PromptDefinition, ...]
    prompt_bindings: tuple[PromptBinding, ...]
    overlays: tuple[OperationOverlay, ...]

    def __post_init__(self) -> None:
        expected = (PersonaDefinition, PersonaBinding, PromptDefinition,
                    PromptBinding, OperationOverlay)
        for values, item_type in zip((self.personas, self.persona_bindings,
                                      self.prompts, self.prompt_bindings,
                                      self.overlays), expected):
            if type(values) is not tuple or any(type(item) is not item_type for item in values):
                raise ValidationFailure("resolution snapshot is not closed and typed")
        if len(self.overlays) > 16:
            raise ValidationFailure("resolution snapshot exceeds the overlay maximum")
        counts = {kind: 0 for kind in OverlayKind}
        for overlay in self.overlays:
            counts[overlay.kind] += 1
            if counts[overlay.kind] > 16:
                raise ValidationFailure("resolution snapshot overlay category exceeds its maximum")
