"""Transactional application services for CMP-09 PromptPersonaOverlay."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from src.domain.prompts import (
    BindingState, DefinitionState, IdempotencyConflict, OperationOverlay,
    OverlayState, PersonaBinding, PersonaDefinition, PromptBinding,
    PromptDefinition, ResourceNotFound, RuntimeResolution, ValidationFailure,
    content_hash, overlay_public_view, persona_binding_public_view,
    persona_public_view, prompt_binding_public_view, prompt_public_view,
    resolution_public_view, resolve_runtime,
    validate_public_view,
)
from .dto import (
    BindingAction, ChangeBinding, ChangeOverlay, ChangePersona, ChangePrompt,
    CommandContext, CommandReceipt, CommandResult, CreateOverlay,
    CreatePersona, CreatePersonaBinding, CreatePrompt, CreatePromptBinding,
    DomainEvent, EditPersona, EditPrompt, OverlayAction, PersonaAction,
    PromptAction, PublicProjection, QueryContext, ResolvePrompt, ResultKind,
)
from .ports import (
    PromptClockPort, PromptIdentityPort, PromptObservabilityPort,
    PromptQueryPort, PromptTransactionPort, PromptUnitOfWorkPort,
)


class PromptPersonaService:
    def __init__(self, unit_of_work: PromptUnitOfWorkPort, clock: PromptClockPort,
                 identities: PromptIdentityPort, queries: PromptQueryPort,
                 observability: PromptObservabilityPort | None = None) -> None:
        if unit_of_work is None or clock is None or identities is None or queries is None:
            raise ValidationFailure("all required CMP-09 ports must be supplied")
        self._uow = unit_of_work
        self._clock = clock
        self._identities = identities
        self._queries = queries
        self._observability = observability

    def _now(self):
        value = self._clock.now()
        if type(value) is not datetime or value.tzinfo is None:
            raise ValidationFailure("clock returned an invalid datetime")
        return value.astimezone(timezone.utc)

    def _new_identity(self, context: CommandContext, kind: str):
        from src.domain.prompts import IdentityEnvelope
        value = self._identities.new_identity(
            deployment_id=context.deployment_id, owner_scope=context.owner_scope,
            correlation_id=context.correlation_id, kind=kind)
        if (type(value) is not IdentityEnvelope
                or value.deployment_id != context.deployment_id
                or value.owner_scope != context.owner_scope
                or value.correlation_id != context.correlation_id):
            raise ValidationFailure("identity port returned a widened or undeclared identity")
        return value

    @staticmethod
    def _require_create_guard(context: CommandContext) -> None:
        if (context.guard.resource_version != 0
                or context.guard.activation_epoch != 0
                or context.guard.fencing_token < 1):
            from src.domain.prompts import VersionConflict
            raise VersionConflict()

    @staticmethod
    def _require_loaded(value: Any, expected_type: type, context: CommandContext,
                        resource_id: str, resource_name: str,
                        version: int | None = None) -> Any:
        if type(value) is not expected_type:
            raise ResourceNotFound(resource_name)
        identity = value.identity
        if (identity.deployment_id != context.deployment_id
                or identity.owner_scope != context.owner_scope
                or identity.resource_id != resource_id
                or (version is not None and value.version != version)):
            from src.domain.prompts import PermissionDenied
            raise PermissionDenied()
        return value

    @staticmethod
    def _replay(tx: PromptTransactionPort, context: CommandContext,
                request_hash: str, operation: str,
                expected_kind: ResultKind,
                requested_resource_id: str) -> CommandResult | None:
        prior = tx.receipt(principal_id=context.principal.principal_id,
                           idempotency_key=context.idempotency_key)
        if prior is None:
            return None
        if (type(prior) is not CommandReceipt or prior.request_hash != request_hash
                or prior.principal_id != context.principal.principal_id
                or prior.idempotency_key != context.idempotency_key
                or prior.deployment_id != context.deployment_id
                or prior.owner_scope != context.owner_scope
                or prior.operation != operation
                or prior.result_kind is not expected_kind
                or type(prior.result) is not CommandResult
                or prior.result.deployment_id != context.deployment_id
                or prior.result.owner_scope != context.owner_scope
                or prior.result.kind is not expected_kind
                or prior.result.resource_id != prior.requested_resource_id
                or prior.requested_resource_id != requested_resource_id
                or prior.result.resource_id != requested_resource_id):
            raise IdempotencyConflict()
        return prior.result

    @staticmethod
    def _event(tx: PromptTransactionPort, *, context: CommandContext,
               resource_id: str, event_type: str, occurred_at,
               version: int, activation_epoch: int, lease_epoch: int,
               fencing_token: int,
               attributes: tuple[tuple[str, str | int | bool], ...] = ()) -> DomainEvent:
        stream_id = f"prompt-persona:{resource_id}"
        event_id, sequence = tx.next_event_identity(stream_id=stream_id)
        if type(event_id) is not int or type(sequence) is not int:
            raise ValidationFailure("event allocator returned undeclared values")
        return DomainEvent(
            event_id, stream_id, sequence, event_type, context.correlation_id,
            context.principal.principal_id, context.deployment_id,
            context.owner_scope, resource_id, occurred_at, version,
            activation_epoch, lease_epoch, fencing_token, attributes,
        )

    def _finish(self, tx: PromptTransactionPort, *, context: CommandContext,
                request_hash: str, operation: str,
                requested_resource_id: str, result: CommandResult,
                event: DomainEvent) -> CommandResult:
        if type(result) is not CommandResult or type(event) is not DomainEvent:
            raise ValidationFailure("transaction result or event is invalid")
        tx.append_event(event)
        stored = replace(result, event_ids=(event.event_id,))
        if (event.deployment_id != result.deployment_id
                or event.owner_scope != result.owner_scope
                or event.resource_id != result.resource_id
                or result.deployment_id != context.deployment_id
                or result.owner_scope != context.owner_scope
                or result.resource_id != requested_resource_id):
            raise ValidationFailure("event, result, and command identities do not match")
        tx.save_projection(deployment_id=context.deployment_id,
                           owner_scope=context.owner_scope,
                           resource_kind=result.kind.value,
                           resource_id=result.resource_id,
                           view=result.public_view)
        tx.save_receipt(CommandReceipt(
            context.principal.principal_id, context.idempotency_key,
            request_hash, context.deployment_id, context.owner_scope,
            operation, requested_resource_id, result.kind, stored))
        tx.commit()
        return stored

    def _observe(self, operation: str, result: CommandResult, *, replayed: bool = False) -> None:
        if self._observability is not None:
            self._observability.emit({
                "component_id": "CMP-09", "operation": operation,
                "resource_id": result.resource_id, "resource_kind": result.kind.value,
                "version": result.version, "state": result.state,
                "replayed": replayed,
            })

    @staticmethod
    def _result(kind: ResultKind, value: Any, view: Mapping[str, Any]) -> CommandResult:
        return CommandResult(kind, value.identity.deployment_id, value.identity.owner_scope,
                             value.identity.resource_id, value.version,
                             value.activation_epoch, value.lease_epoch,
                             value.fencing_token, value.state.value, view)

    def _mutate(self, *, context: CommandContext, operation: str,
                fields: Mapping[str, Any], expected_kind: ResultKind,
                requested_resource_id: str,
                work: Callable[[PromptTransactionPort, Any], tuple[Any, ResultKind, Mapping[str, Any]]]) -> CommandResult:
        request_hash = context.request_hash(operation, fields)
        now = self._now()
        with self._uow as tx:
            replay = self._replay(tx, context, request_hash, operation,
                                  expected_kind, requested_resource_id)
            if replay is not None:
                self._observe(operation, replay, replayed=True)
                return replay
            value, kind, view = work(tx, now)
            if kind is not expected_kind:
                raise ValidationFailure("mutation returned an unexpected result kind")
            result = self._result(kind, value, view)
            event = self._event(
                tx, context=context, resource_id=value.identity.resource_id,
                event_type=f"prompt_persona.{operation}", occurred_at=now,
                version=value.version, activation_epoch=value.activation_epoch,
                lease_epoch=value.lease_epoch, fencing_token=value.fencing_token,
                attributes=(("kind", kind.value), ("state", value.state.value)),
            )
            result = self._finish(tx, context=context, request_hash=request_hash,
                                  operation=operation,
                                  requested_resource_id=requested_resource_id,
                                  result=result, event=event)
        self._observe(operation, result)
        return result

    def create_persona(self, command: CreatePersona) -> CommandResult:
        if type(command) is not CreatePersona:
            raise ValidationFailure("command must be an exact CreatePersona")
        c = command.context
        self._require_create_guard(c)
        identity = self._new_identity(c, "persona")
        fields = {"name": command.name, "alias": command.alias,
                  "public_capabilities": command.public_capabilities,
                  "secret_prompt_hash": content_hash(command.secret_prompt),
                  "source_kind": command.source_kind}

        def work(tx, now):
            existing = tx.persona(resource_id=identity.resource_id,
                                  deployment_id=c.deployment_id, owner_scope=c.owner_scope)
            if existing is not None:
                self._require_loaded(existing, PersonaDefinition, c,
                                     identity.resource_id, "persona")
                from src.domain.prompts import VersionConflict
                raise VersionConflict()
            value = PersonaDefinition(
                identity, 1, 0, c.guard.lease_epoch, c.guard.fencing_token,
                DefinitionState.DRAFT, command.name, command.alias,
                command.public_capabilities, command.secret_prompt,
                command.source_kind, content_hash(command.secret_prompt), False,
                False, now, now,
            )
            tx.save_persona(value)
            return value, ResultKind.PERSONA, persona_public_view(value)

        return self._mutate(context=c, operation="persona_created", fields=fields,
                            expected_kind=ResultKind.PERSONA,
                            requested_resource_id=identity.resource_id, work=work)

    def edit_persona(self, command: EditPersona) -> CommandResult:
        if type(command) is not EditPersona:
            raise ValidationFailure("command must be an exact EditPersona")
        c = command.context
        fields = {"persona_id": command.persona_id, "name": command.name,
                  "alias": command.alias, "capabilities": command.public_capabilities,
                  "secret_prompt_hash": content_hash(command.secret_prompt)}

        def work(tx, now):
            current = tx.persona(resource_id=command.persona_id,
                                 deployment_id=c.deployment_id, owner_scope=c.owner_scope)
            current = self._require_loaded(current, PersonaDefinition, c,
                                           command.persona_id, "persona")
            value = current.edit(actor_scope=c.principal.owner_scope, expected=c.guard,
                                 now=now, name=command.name, alias=command.alias,
                                 public_capabilities=command.public_capabilities,
                                 secret_prompt=command.secret_prompt)
            tx.save_persona(value)
            return value, ResultKind.PERSONA, persona_public_view(value)

        return self._mutate(context=c, operation="persona_edited", fields=fields,
                            expected_kind=ResultKind.PERSONA,
                            requested_resource_id=command.persona_id, work=work)

    def change_persona(self, command: ChangePersona) -> CommandResult:
        if type(command) is not ChangePersona or type(command.action) is not PersonaAction:
            raise ValidationFailure("command must be an exact ChangePersona")
        c = command.context

        def work(tx, now):
            current = tx.persona(resource_id=command.persona_id,
                                 deployment_id=c.deployment_id, owner_scope=c.owner_scope)
            current = self._require_loaded(current, PersonaDefinition, c,
                                           command.persona_id, "persona")
            common = {"actor_scope": c.principal.owner_scope, "expected": c.guard, "now": now}
            if command.action is PersonaAction.VALIDATE:
                value = current.validate(**common)
            elif command.action is PersonaAction.ENTER_SHADOW:
                value = current.set_shadow(enabled=True, **common)
            elif command.action is PersonaAction.EXIT_SHADOW:
                value = current.set_shadow(enabled=False, **common)
            elif command.action is PersonaAction.PUBLISH:
                value = current.publish(**common)
            elif command.action is PersonaAction.DEPRECATE:
                value = current.deprecate(**common)
            else:
                value = current.archive(**common)
            tx.save_persona(value)
            return value, ResultKind.PERSONA, persona_public_view(value)

        return self._mutate(context=c, operation=f"persona_{command.action.value}",
                            fields={"persona_id": command.persona_id},
                            expected_kind=ResultKind.PERSONA,
                            requested_resource_id=command.persona_id, work=work)

    def create_prompt(self, command: CreatePrompt) -> CommandResult:
        from src.domain.prompts import PromptKind
        if type(command) is not CreatePrompt or type(command.kind) is not PromptKind:
            raise ValidationFailure("command must be an exact CreatePrompt")
        c = command.context
        self._require_create_guard(c)
        identity = self._new_identity(c, "prompt")
        fields = {"name": command.name, "kind": command.kind.value,
                  "content_hash": content_hash(command.content)}

        def work(tx, now):
            existing = tx.prompt(resource_id=identity.resource_id,
                                 deployment_id=c.deployment_id, owner_scope=c.owner_scope)
            if existing is not None:
                self._require_loaded(existing, PromptDefinition, c,
                                     identity.resource_id, "prompt")
                from src.domain.prompts import VersionConflict
                raise VersionConflict()
            value = PromptDefinition(identity, 1, 0, c.guard.lease_epoch,
                                     c.guard.fencing_token, DefinitionState.DRAFT,
                                     command.name, command.kind, command.content,
                                     content_hash(command.content), now, now)
            tx.save_prompt(value)
            return value, ResultKind.PROMPT, prompt_public_view(value)

        return self._mutate(context=c, operation="prompt_created", fields=fields,
                            expected_kind=ResultKind.PROMPT,
                            requested_resource_id=identity.resource_id, work=work)

    def edit_prompt(self, command: EditPrompt) -> CommandResult:
        from src.domain.prompts import PromptKind
        if type(command) is not EditPrompt or type(command.kind) is not PromptKind:
            raise ValidationFailure("command must be an exact EditPrompt")
        c = command.context
        fields = {"prompt_id": command.prompt_id, "name": command.name,
                  "kind": command.kind.value, "content_hash": content_hash(command.content)}

        def work(tx, now):
            current = tx.prompt(resource_id=command.prompt_id,
                                deployment_id=c.deployment_id, owner_scope=c.owner_scope)
            current = self._require_loaded(current, PromptDefinition, c,
                                           command.prompt_id, "prompt")
            value = current.edit(actor_scope=c.principal.owner_scope, expected=c.guard,
                                 now=now, name=command.name, kind=command.kind,
                                 content=command.content)
            tx.save_prompt(value)
            return value, ResultKind.PROMPT, prompt_public_view(value)

        return self._mutate(context=c, operation="prompt_edited", fields=fields,
                            expected_kind=ResultKind.PROMPT,
                            requested_resource_id=command.prompt_id, work=work)

    def change_prompt(self, command: ChangePrompt) -> CommandResult:
        if type(command) is not ChangePrompt or type(command.action) is not PromptAction:
            raise ValidationFailure("command must be an exact ChangePrompt")
        c = command.context

        def work(tx, now):
            current = tx.prompt(resource_id=command.prompt_id,
                                deployment_id=c.deployment_id, owner_scope=c.owner_scope)
            current = self._require_loaded(current, PromptDefinition, c,
                                           command.prompt_id, "prompt")
            common = {"actor_scope": c.principal.owner_scope, "expected": c.guard, "now": now}
            value = current.validate(**common) if command.action is PromptAction.VALIDATE else current.publish(**common)
            tx.save_prompt(value)
            return value, ResultKind.PROMPT, prompt_public_view(value)

        return self._mutate(context=c, operation=f"prompt_{command.action.value}",
                            fields={"prompt_id": command.prompt_id},
                            expected_kind=ResultKind.PROMPT,
                            requested_resource_id=command.prompt_id, work=work)

    def create_persona_binding(self, command: CreatePersonaBinding) -> CommandResult:
        if type(command) is not CreatePersonaBinding:
            raise ValidationFailure("command must be an exact CreatePersonaBinding")
        c = command.context
        self._require_create_guard(c)
        c.principal.require(command.target_scope, "prompts.write")
        identity = self._new_identity(c, "persona_binding")
        fields = {"persona_id": command.persona_id, "persona_version": command.persona_version,
                  "channel": command.channel, "target_scope": command.target_scope.value,
                  "archive_id": command.archive_id, "priority": command.priority,
                  "source": command.source}

        def work(tx, now):
            persona = tx.persona(resource_id=command.persona_id,
                                 deployment_id=c.deployment_id, owner_scope=c.owner_scope,
                                 version=command.persona_version)
            persona = self._require_loaded(persona, PersonaDefinition, c,
                command.persona_id, "published persona version", command.persona_version)
            if persona.state is not DefinitionState.PUBLISHED:
                raise ResourceNotFound("published persona version")
            existing = tx.persona_binding(resource_id=identity.resource_id,
                deployment_id=c.deployment_id, owner_scope=c.owner_scope)
            if existing is not None:
                self._require_loaded(existing, PersonaBinding, c,
                                     identity.resource_id, "persona binding")
                from src.domain.prompts import VersionConflict
                raise VersionConflict()
            value = PersonaBinding(identity, 1, 0, c.guard.lease_epoch,
                c.guard.fencing_token, BindingState.DRAFT, command.persona_id,
                command.persona_version, command.channel, command.target_scope,
                command.archive_id, command.priority, command.source, now, now)
            tx.save_persona_binding(value)
            return value, ResultKind.PERSONA_BINDING, persona_binding_public_view(value)

        return self._mutate(context=c, operation="persona_binding_created", fields=fields,
                            expected_kind=ResultKind.PERSONA_BINDING,
                            requested_resource_id=identity.resource_id, work=work)

    def create_prompt_binding(self, command: CreatePromptBinding) -> CommandResult:
        from src.domain.prompts import SelectorTerm
        if (type(command) is not CreatePromptBinding or type(command.selector) is not tuple
                or any(type(term) is not SelectorTerm for term in command.selector)):
            raise ValidationFailure("command must be an exact CreatePromptBinding")
        c = command.context
        self._require_create_guard(c)
        c.principal.require(command.target_scope, "prompts.write")
        identity = self._new_identity(c, "prompt_binding")
        fields = {"prompt_id": command.prompt_id, "prompt_version": command.prompt_version,
                  "target_scope": command.target_scope.value,
                  "selector": tuple((x.key, x.value) for x in command.selector),
                  "priority": command.priority}

        def work(tx, now):
            prompt = tx.prompt(resource_id=command.prompt_id,
                               deployment_id=c.deployment_id, owner_scope=c.owner_scope,
                               version=command.prompt_version)
            prompt = self._require_loaded(prompt, PromptDefinition, c,
                command.prompt_id, "published prompt version", command.prompt_version)
            if prompt.state is not DefinitionState.PUBLISHED:
                raise ResourceNotFound("published prompt version")
            existing = tx.prompt_binding(resource_id=identity.resource_id,
                deployment_id=c.deployment_id, owner_scope=c.owner_scope)
            if existing is not None:
                self._require_loaded(existing, PromptBinding, c,
                                     identity.resource_id, "prompt binding")
                from src.domain.prompts import VersionConflict
                raise VersionConflict()
            value = PromptBinding(identity, 1, 0, c.guard.lease_epoch,
                c.guard.fencing_token, BindingState.DRAFT, command.prompt_id,
                command.prompt_version, command.target_scope, command.selector,
                command.priority, now, now)
            tx.save_prompt_binding(value)
            return value, ResultKind.PROMPT_BINDING, prompt_binding_public_view(value)

        return self._mutate(context=c, operation="prompt_binding_created", fields=fields,
                            expected_kind=ResultKind.PROMPT_BINDING,
                            requested_resource_id=identity.resource_id, work=work)

    def change_binding(self, command: ChangeBinding, *, persona: bool) -> CommandResult:
        if type(command) is not ChangeBinding or type(command.action) is not BindingAction or type(persona) is not bool:
            raise ValidationFailure("binding change inputs are invalid")
        c = command.context
        if persona and command.action is not BindingAction.ACTIVATE:
            raise ValidationFailure("persona bindings do not support rollback")

        def work(tx, now):
            if persona:
                current = tx.persona_binding(resource_id=command.binding_id,
                    deployment_id=c.deployment_id, owner_scope=c.owner_scope)
                current = self._require_loaded(current, PersonaBinding, c,
                                               command.binding_id, "persona binding")
                definition = tx.persona(resource_id=current.persona_id,
                    deployment_id=c.deployment_id, owner_scope=c.owner_scope,
                    version=current.persona_version)
                definition = self._require_loaded(definition, PersonaDefinition, c,
                    current.persona_id, "published persona version", current.persona_version)
                if definition.state is not DefinitionState.PUBLISHED:
                    raise ResourceNotFound("published persona version")
                value = current.activate(actor_scope=c.principal.owner_scope,
                                         expected=c.guard, now=now)
                tx.save_persona_binding(value)
                return value, ResultKind.PERSONA_BINDING, persona_binding_public_view(value)
            current = tx.prompt_binding(resource_id=command.binding_id,
                deployment_id=c.deployment_id, owner_scope=c.owner_scope)
            current = self._require_loaded(current, PromptBinding, c,
                                           command.binding_id, "prompt binding")
            if command.action is BindingAction.ACTIVATE:
                value = current.activate(actor_scope=c.principal.owner_scope,
                                         expected=c.guard, now=now)
            else:
                if type(command.target_prompt_version) is not int:
                    raise ValidationFailure("rollback target version is required")
                target = tx.prompt(resource_id=current.prompt_id,
                    deployment_id=c.deployment_id, owner_scope=c.owner_scope,
                    version=command.target_prompt_version)
                target = self._require_loaded(target, PromptDefinition, c,
                    current.prompt_id, "published rollback prompt version",
                    command.target_prompt_version)
                if target.state is not DefinitionState.PUBLISHED:
                    raise ResourceNotFound("published rollback prompt version")
                value = current.rollback(actor_scope=c.principal.owner_scope,
                    expected=c.guard, target_prompt_version=command.target_prompt_version,
                    now=now)
            tx.save_prompt_binding(value)
            return value, ResultKind.PROMPT_BINDING, prompt_binding_public_view(value)

        return self._mutate(context=c,
            operation=f"{'persona' if persona else 'prompt'}_binding_{command.action.value}",
            fields={"binding_id": command.binding_id,
                    "target_prompt_version": command.target_prompt_version},
            expected_kind=(ResultKind.PERSONA_BINDING if persona
                           else ResultKind.PROMPT_BINDING),
            requested_resource_id=command.binding_id, work=work)

    def create_overlay(self, command: CreateOverlay) -> CommandResult:
        from src.domain.prompts import OverlayKind
        if (type(command) is not CreateOverlay or type(command.kind) is not OverlayKind
                or type(command.expires_at) is not datetime or command.expires_at.tzinfo is None):
            raise ValidationFailure("command must be an exact CreateOverlay")
        c = command.context
        self._require_create_guard(c)
        identity = self._new_identity(c, "overlay")
        fields = {"operation_id": command.operation_id, "kind": command.kind.value,
                  "content_hash": content_hash(command.content), "tool_id": command.tool_id,
                  "error_fingerprint": command.error_fingerprint,
                  "template_id": command.template_id, "max_uses": command.max_uses,
                  "expires_at": command.expires_at.isoformat()}

        def work(tx, now):
            existing = tx.overlay(resource_id=identity.resource_id,
                operation_id=command.operation_id, deployment_id=c.deployment_id,
                owner_scope=c.owner_scope)
            if existing is not None:
                self._require_loaded(existing, OperationOverlay, c,
                                     identity.resource_id, "operation overlay")
                from src.domain.prompts import VersionConflict
                raise VersionConflict()
            value = OperationOverlay(identity, command.operation_id, 1, 1,
                c.guard.lease_epoch, c.guard.fencing_token, OverlayState.ACTIVE,
                command.kind, command.content, content_hash(command.content),
                command.tool_id, command.error_fingerprint, command.template_id,
                command.max_uses, 0, command.expires_at, now)
            tx.save_overlay(value)
            return value, ResultKind.OVERLAY, overlay_public_view(value, now=now)

        return self._mutate(context=c, operation="overlay_created", fields=fields,
                            expected_kind=ResultKind.OVERLAY,
                            requested_resource_id=identity.resource_id, work=work)

    def change_overlay(self, command: ChangeOverlay) -> CommandResult:
        if type(command) is not ChangeOverlay or type(command.action) is not OverlayAction:
            raise ValidationFailure("command must be an exact ChangeOverlay")
        c = command.context

        def work(tx, now):
            current = tx.overlay(resource_id=command.overlay_id,
                operation_id=command.operation_id, deployment_id=c.deployment_id,
                owner_scope=c.owner_scope)
            current = self._require_loaded(current, OperationOverlay, c,
                                           command.overlay_id, "operation overlay")
            if current.operation_id != command.operation_id:
                from src.domain.prompts import PermissionDenied
                raise PermissionDenied()
            if command.action is OverlayAction.CONSUME:
                value = current.consume(actor_scope=c.principal.owner_scope,
                                        expected=c.guard, now=now)
            else:
                value = current.revoke(actor_scope=c.principal.owner_scope,
                    expected=c.guard, now=now, reason=command.reason)
            tx.save_overlay(value)
            return value, ResultKind.OVERLAY, overlay_public_view(value, now=now)

        return self._mutate(context=c, operation=f"overlay_{command.action.value}",
            fields={"operation_id": command.operation_id,
                    "overlay_id": command.overlay_id, "reason": command.reason},
            expected_kind=ResultKind.OVERLAY,
            requested_resource_id=command.overlay_id, work=work)

    def get(self, query: QueryContext, *, resource_kind: ResultKind) -> Mapping[str, Any]:
        if type(query) is not QueryContext or type(resource_kind) is not ResultKind or query.resource_id is None:
            raise ValidationFailure("get query is invalid")
        value = self._queries.get(deployment_id=query.deployment_id,
            owner_scope=query.owner_scope, resource_kind=resource_kind.value,
            resource_id=query.resource_id)
        if value is None:
            raise ResourceNotFound(resource_kind.value)
        if (type(value) is not PublicProjection
                or value.deployment_id != query.deployment_id
                or value.owner_scope != query.owner_scope
                or value.resource_kind != resource_kind.value
                or value.resource_id != query.resource_id):
            raise ValidationFailure("query port returned an undeclared view")
        validate_public_view(resource_kind.value, value.view)
        return value.view

    def list(self, query: QueryContext, *, resource_kind: ResultKind) -> tuple[Mapping[str, Any], ...]:
        if type(query) is not QueryContext or type(resource_kind) is not ResultKind:
            raise ValidationFailure("list query is invalid")
        values = self._queries.list(deployment_id=query.deployment_id,
            owner_scope=query.owner_scope, resource_kind=resource_kind.value,
            limit=query.limit, cursor=query.cursor)
        if (type(values) is not tuple or any(
                type(v) is not PublicProjection
                or v.deployment_id != query.deployment_id
                or v.owner_scope != query.owner_scope
                or v.resource_kind != resource_kind.value for v in values)):
            raise ValidationFailure("query port returned undeclared views")
        for value in values:
            validate_public_view(resource_kind.value, value.view)
        return tuple(value.view for value in values)

    def resolve_internal(self, query: ResolvePrompt) -> RuntimeResolution:
        if type(query) is not ResolvePrompt or query.context.owner_scope != query.resolution.owner_scope:
            raise ValidationFailure("resolution query is invalid")
        snapshot = self._queries.resolution_snapshot(
            deployment_id=query.context.deployment_id,
            owner_scope=query.context.owner_scope,
            operation_id=query.resolution.operation_id,
            tool_id=query.resolution.tool_id,
            error_fingerprint=query.resolution.error_fingerprint,
            template_id=query.resolution.template_id,
            overlay_limit=16)
        from .dto import ResolutionSnapshot
        if type(snapshot) is not ResolutionSnapshot:
            raise ValidationFailure("resolution port returned an undeclared snapshot")
        return resolve_runtime(context=query.resolution, personas=snapshot.personas,
            persona_bindings=snapshot.persona_bindings, prompts=snapshot.prompts,
            prompt_bindings=snapshot.prompt_bindings, overlays=snapshot.overlays)

    def resolve_public(self, query: ResolvePrompt) -> Mapping[str, Any]:
        return resolution_public_view(self.resolve_internal(query))
