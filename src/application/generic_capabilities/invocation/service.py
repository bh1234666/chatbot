"""F2 invocation chain coordinator; all external owners are injected ports."""
from __future__ import annotations
from dataclasses import replace
from datetime import datetime
from src.domain.generic_capabilities.invocation import *
from .ports import (
    ArtifactResultSetOwnerPort, AuthorityBudgetPort, CanonicalSchemaValidationPort,
    CatalogViewPort, DispatchSchedulePort, EffectOwnerPort, InvocationRepositoryPort,
    ToolObservationAdmissionPort,
)


class CapabilityInvocationService:
    def __init__(self, *, catalog: CatalogViewPort, schemas: CanonicalSchemaValidationPort,
                 authority: AuthorityBudgetPort, scheduler: DispatchSchedulePort,
                 artifacts: ArtifactResultSetOwnerPort, effects: EffectOwnerPort,
                 observations: ToolObservationAdmissionPort,
                 repository: InvocationRepositoryPort) -> None:
        self.catalog, self.schemas, self.authority, self.scheduler = catalog, schemas, authority, scheduler
        self.artifacts, self.effects, self.observations, self.repository = artifacts, effects, observations, repository

    def validate(self, proposal: CapabilityInvocationProposal, *, now: datetime) -> CapabilityValidationDecision:
        binding = self.catalog.resolve_invocation_binding(
            view_fingerprint=proposal.binding.view_fingerprint,
            capability_id=proposal.binding.capability_id,
            capability_version=proposal.binding.capability_version,
            input_schema_hash=proposal.binding.input_schema_hash)
        stale = binding is None or binding != proposal.binding or now >= proposal.binding.expires_at
        normalized_ref, normalized_hash, failures = self.schemas.validate_and_default(
            schema_hash=proposal.binding.input_schema_hash,
            arguments_ref=proposal.arguments_ref, arguments_hash=proposal.arguments_hash)
        decision = ValidationDecision.STALE_SCHEMA if stale else (
            ValidationDecision.INVALID if failures else ValidationDecision.VALID)
        value = CapabilityValidationDecision(
            validation_id="validation:" + proposal.proposal_hash[:40],
            proposal_hash=proposal.proposal_hash, schema_hash=proposal.binding.input_schema_hash,
            normalized_arguments_ref=normalized_ref, normalized_arguments_hash=normalized_hash,
            decision=decision, failures=(("stale_snapshot_or_view",) if stale else failures),
            snapshot_hash=proposal.binding.snapshot_hash,
            view_fingerprint=proposal.binding.view_fingerprint,
            task_id=proposal.binding.task_id, task_revision=proposal.binding.task_revision,
            goal_revision=proposal.binding.goal_revision, validated_at=now)
        self.repository.save_validation(proposal, value)
        return value

    def authorize(self, *, validation_id: str, principal_ref: str, policy_snapshot_ref: str,
                  budget_snapshot_ref: str, requested_effect_hash: str,
                  idempotency_key: str, now: datetime) -> CapabilityAuthorityBinding:
        row = self.repository.validation(validation_id)
        if row is None or row[1].decision is not ValidationDecision.VALID:
            raise InvocationContractError("only VALID may be authorized")
        value = self.authority.authorize(
            validation=row[1], principal_ref=principal_ref,
            policy_snapshot_ref=policy_snapshot_ref, budget_snapshot_ref=budget_snapshot_ref,
            requested_effect_hash=requested_effect_hash,
            idempotency_key=idempotency_key, now=now)
        if value.validation_id != validation_id: raise InvocationContractError("authority binding mismatch")
        self.repository.save_authority(value)
        return value

    def commit_dispatch(self, *, validation_id: str, authority_decision_ref: str,
                        invocation_id: str, intent_id: str, attempt_id: str,
                        idempotency_key: str, task_revision: int, activation_epoch: int,
                        lease_epoch: int, fencing_token: int, cancellation_watermark: int,
                        now: datetime) -> CapabilityDispatchIntent:
        row, authority = self.repository.validation(validation_id), self.repository.authority(authority_decision_ref)
        if (row is None or authority is None
                or authority.decision is not AuthorityDecision.AUTHORIZED
                or authority.validation_id != validation_id):
            raise InvocationContractError("valid authority binding required")
        proposal, validation = row
        b = proposal.binding
        if task_revision != b.task_revision or activation_epoch != b.activation_epoch:
            raise InvocationContractError("task/view fence is stale")
        request_hash = canonical_hash((
            b.owner_scope, validation_id, authority_decision_ref, idempotency_key,
            task_revision, activation_epoch, lease_epoch, fencing_token,
            cancellation_watermark,
        ))
        prior = self.repository.claim_dispatch_idempotency(
            owner_scope=b.owner_scope, validation_id=validation_id,
            authority_decision_ref=authority_decision_ref,
            idempotency_key=idempotency_key, request_hash=request_hash,
            invocation_id=invocation_id)
        if prior is not None:
            return prior
        effect = None
        if b.effect_class is not EffectClass.NONE:
            effect = EffectIntentBinding(
                effect_id="effect:" + invocation_id, effect_class=b.effect_class,
                business_effect_key=idempotency_key, idempotency_scope=b.owner_scope,
                authority_ref=authority_decision_ref,
                budget_reservation_ref=authority.reservation_ref or "missing",
                task_revision=task_revision, goal_revision=b.goal_revision,
                activation_epoch=activation_epoch, lease_epoch=lease_epoch,
                fencing_token=fencing_token, cancellation_epoch=cancellation_watermark,
                snapshot_hash=b.snapshot_hash, view_fingerprint=b.view_fingerprint,
                validation_id=validation_id)
        intent = CapabilityDispatchIntent(
            invocation_id=invocation_id, intent_id=intent_id, validation_id=validation_id,
            authority_decision_ref=authority_decision_ref, attempt_id=attempt_id,
            idempotency_key=idempotency_key,
            normalized_arguments_ref=validation.normalized_arguments_ref,
            normalized_arguments_hash=validation.normalized_arguments_hash,
            snapshot_hash=b.snapshot_hash, view_fingerprint=b.view_fingerprint,
            plugin_fingerprint=b.plugin_fingerprint, capability_id=b.capability_id,
            capability_version=b.capability_version,
            output_schema_hash=b.output_schema_hash, task_revision=task_revision,
            goal_revision=b.goal_revision, activation_epoch=activation_epoch,
            lease_epoch=lease_epoch, fencing_token=fencing_token,
            cancellation_watermark=cancellation_watermark, effect=effect)
        invocation = CapabilityInvocation(
            invocation_id, 1, proposal, validation_id, authority_decision_ref,
            intent_id, attempt_id, InvocationState.INTENT_COMMITTED, None, (), now, now)
        attempt = CapabilityAttempt(
            invocation_id, 1, attempt_id, b.plugin_fingerprint, b.capability_id,
            b.capability_version, validation.normalized_arguments_hash,
            canonical_hash(intent), InvocationState.INTENT_COMMITTED, "PINNED_NO_BLIND_RETRY", now)
        self.repository.commit_dispatch(invocation, intent, attempt, effect)
        self.repository.bind_dispatch_idempotency(
            owner_scope=b.owner_scope, validation_id=validation_id,
            authority_decision_ref=authority_decision_ref,
            idempotency_key=idempotency_key, request_hash=request_hash,
            intent=intent)
        schedule_ref = self.scheduler.schedule(intent)
        if not schedule_ref: raise InvocationContractError("dispatch scheduler failed closed")
        self.repository.save_invocation(invocation.transition(InvocationState.DISPATCHED, now))
        return intent

    def admit_result(self, *, invocation_id: str, result: CapabilityResult,
                     artifact_set: ArtifactResultSetBinding | None,
                     now: datetime) -> ToolObservationV2:
        invocation, intent = self.repository.invocation(invocation_id), self.repository.intent(invocation_id)
        if invocation is None or intent is None or result.invocation_id != invocation_id:
            raise InvocationContractError("result invocation binding mismatch")
        if (result.attempt_id != intent.attempt_id or result.snapshot_hash != intent.snapshot_hash
                or result.plugin_fingerprint != intent.plugin_fingerprint
                or result.capability_id != intent.capability_id
                or result.capability_version != intent.capability_version
                or result.output_schema_hash != intent.output_schema_hash):
            raise InvocationContractError("result pin binding mismatch")
        failures = self.schemas.validate_result(schema_hash=intent.output_schema_hash, result=result)
        if failures: raise InvocationContractError("result schema validation failed")
        publication_ref = None
        if artifact_set is not None:
            if (artifact_set.capability_result_ref != result.result_id
                    or result.artifact_result_set_ref != artifact_set.result_set_id):
                raise InvocationContractError("artifact result set mismatch")
            publication_ref = self.artifacts.validate_and_publish(artifact_set)
            if publication_ref != "artifact-result-set:" + artifact_set.result_set_id:
                raise InvocationContractError("artifact owner publication binding mismatch")
        elif result.artifact_result_set_ref is not None:
            raise InvocationContractError("dangling artifact result set reference")
        self.repository.save_result(result, artifact_set, publication_ref)
        target = InvocationState(result.outcome.value)
        current = invocation
        if current.state is InvocationState.DISPATCHED and target not in {InvocationState.UNKNOWN}:
            current = current.transition(target, now)
        elif target is InvocationState.UNKNOWN:
            current = current.transition(InvocationState.UNKNOWN, now)
        else: raise InvocationContractError("result cannot enter current invocation state")
        current = replace(current, result_id=result.result_id)
        self.repository.save_invocation(current)
        observation = ToolObservationV2(
            observation_id="observation:" + result.result_hash[:40], task_id=invocation.proposal.binding.task_id,
            invocation_id=invocation_id, intent_id=intent.intent_id, attempt_id=intent.attempt_id,
            result_id=result.result_id, validation_id=intent.validation_id,
            authority_decision_ref=intent.authority_decision_ref,
            snapshot_hash=intent.snapshot_hash, view_fingerprint=intent.view_fingerprint,
            outcome=result.outcome, result_ref="capability-result:" + result.result_id,
            result_hash=result.result_hash, evidence_refs=result.evidence_refs, observed_at=now)
        self.observations.admit(observation); self.repository.save_observation(observation)
        return observation

    def reconcile_effect(self, value: EffectReconciliationBinding, *,
                         invocation_id: str, now: datetime) -> EffectReceiptBinding:
        invocation = self.repository.invocation(invocation_id)
        if invocation is None or invocation.state not in {InvocationState.UNKNOWN, InvocationState.RECONCILING}:
            raise InvocationContractError("only UNKNOWN invocation may reconcile")
        intent = self.repository.intent(invocation_id)
        prior_receipt = self.repository.effect_receipt(invocation_id, value.receipt_ref)
        if (value.invocation_id != invocation_id or intent is None or intent.effect is None
                or value.effect_id != intent.effect.effect_id or prior_receipt is None
                or prior_receipt.effect_id != value.effect_id
                or prior_receipt.receipt_ref != value.receipt_ref
                or prior_receipt.outcome is not EffectReceiptOutcome.UNKNOWN):
            raise InvocationContractError("reconciliation identity binding mismatch")
        if invocation.state is InvocationState.UNKNOWN:
            invocation = invocation.transition(InvocationState.RECONCILING, now)
            self.repository.save_invocation(invocation)
        receipt = self.effects.reconcile(value)
        if (receipt.receipt_ref != value.receipt_ref or receipt.effect_id != value.effect_id
                or receipt.outcome is not value.outcome):
            raise InvocationContractError("effect owner reconciliation binding mismatch")
        target = (InvocationState.SUCCEEDED if receipt.outcome is EffectReceiptOutcome.APPLIED
                  else InvocationState.FAILED if receipt.outcome is EffectReceiptOutcome.CONFIRMED_NOT_APPLIED
                  else InvocationState.UNKNOWN)
        invocation = invocation.transition(target, now)
        self.repository.save_reconciliation(value, receipt, invocation)
        return receipt
