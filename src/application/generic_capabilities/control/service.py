"""F4 owner-port-only coordination with fail-closed fences."""

from __future__ import annotations

from datetime import datetime

from src.domain.generic_capabilities.control import (
    CapabilityCompletionEvidenceMap, CancelAcknowledgement, CancelRequest,
    CancelScope, CancellationWatermark, CompletionAdmissionDecision,
    CumulativeBudgetBinding, NestedReservationBinding, ResourceUsageDelta,
)
from src.domain.generic_capabilities.control.model import (
    CancelAcknowledgementOutcome, CancelScopeState, CompletionAdmissionState,
    ControlContractError, canonical_hash,
)

from .ports import (
    BudgetControlPort, CancellationRepositoryPort, CapabilityCancellationPort,
    CompletionEvaluationPort, ControlObservationPort, EvidenceOutputOwnerPort,
    EffectInventoryOwnerPort,
    HelperCancellationPort, MailboxCancellationPort, ModelCancellationPort,
    ProcessCancellationPort, ProviderCancellationPort, TargetCancellationPort,
)


class GenericControlCoordinator:
    def __init__(self, *, budget: BudgetControlPort,
                 cancellations: CancellationRepositoryPort,
                 mailbox: MailboxCancellationPort,
                 model: ModelCancellationPort,
                 capability: CapabilityCancellationPort,
                 helper: HelperCancellationPort,
                 process: ProcessCancellationPort,
                 provider: ProviderCancellationPort,
                 completion: CompletionEvaluationPort,
                 evidence_outputs: EvidenceOutputOwnerPort,
                 effect_inventory: EffectInventoryOwnerPort,
                 observations: ControlObservationPort | None = None) -> None:
        self.budget = budget
        self.cancellations = cancellations
        self.completion = completion
        self.evidence_outputs = evidence_outputs
        self.effect_inventory = effect_inventory
        self.observations = observations
        self._targets: dict[str, TargetCancellationPort] = {
            "MAILBOX": mailbox, "MODEL": model, "CAPABILITY": capability,
            "HELPER": helper, "PROCESS": process, "PROVIDER": provider,
        }

    def _current_fence(self, expected: CancellationWatermark
                       ) -> CancellationWatermark:
        current = self.cancellations.current_watermark(expected.task_id)
        expected.assert_exact(current)
        return current

    @staticmethod
    def _receipt(value: str, name: str) -> str:
        if type(value) is not str or not value or len(value) > 500:
            raise ControlContractError(f"{name} is invalid")
        return value

    def reserve_before_dispatch(self, *, binding: CumulativeBudgetBinding,
                                usage: ResourceUsageDelta,
                                now: datetime) -> str:
        current_fence = self._current_fence(binding.fence)
        current_binding = self.budget.current_binding(binding.budget_binding_ref)
        if current_binding != binding:
            raise ControlContractError("budget binding is stale")
        binding.assert_dispatchable(current=current_fence, now=now, delta=usage)
        receipt = self._receipt(
            self.budget.reserve(expected=binding, usage=usage),
            "budget reservation receipt")
        self._emit("generic.control.budget_reserved", (
            ("task_id", binding.fence.task_id),
            ("usage_id", usage.usage_id),
            ("receipt_ref", receipt),
        ))
        return receipt

    def consume_before_commit(self, *, binding: CumulativeBudgetBinding,
                              reservation_ref: str,
                              usage: ResourceUsageDelta,
                              now: datetime) -> str:
        current_fence = self._current_fence(binding.fence)
        current_binding = self.budget.current_binding(binding.budget_binding_ref)
        if current_binding != binding:
            raise ControlContractError("budget binding is stale")
        if usage.task_id != binding.fence.task_id or usage.owner_scope != binding.owner_scope:
            raise ControlContractError("settlement usage is outside budget owner scope")
        # An existing reservation is settled by its owner, including after its
        # deadline. It does not need another dispatch slot or another quota grant.
        return self._receipt(
            self.budget.consume(expected=binding,
                                reservation_ref=reservation_ref, usage=usage),
            "budget consumption receipt")

    def reserve_nested(self, *, parent: CumulativeBudgetBinding,
                       reservation: NestedReservationBinding,
                       now: datetime) -> str:
        reservation.assert_within(parent)
        current_fence = self._current_fence(parent.fence)
        current_binding = self.budget.current_binding(parent.budget_binding_ref)
        if current_binding != parent:
            raise ControlContractError("parent budget binding is stale")
        synthetic_usage = ResourceUsageDelta(
            f"nested:{reservation.reservation_ref}", parent.fence.task_id,
            parent.owner_scope, reservation.child_work_ref,
            reservation.workload_class, reservation.reserved_units, now)
        parent.assert_dispatchable(current=current_fence, now=now,
                                   delta=synthetic_usage)
        return self._receipt(self.budget.reserve_nested(
            expected=parent, reservation=reservation),
            "nested reservation receipt")

    def release_nested(self, *, parent: CumulativeBudgetBinding,
                       reservation_ref: str) -> str:
        self._current_fence(parent.fence)
        if self.budget.current_binding(parent.budget_binding_ref) != parent:
            raise ControlContractError("parent budget binding is stale")
        return self._receipt(self.budget.release_nested(
            expected=parent, reservation_ref=reservation_ref),
            "nested release receipt")

    def consume_nested_and_rollup(self, *, parent: CumulativeBudgetBinding,
                                  reservation: NestedReservationBinding,
                                  actual_usage: ResourceUsageDelta,
                                  now: datetime) -> str:
        if (reservation.parent_budget_binding_ref != parent.budget_binding_ref
                or reservation.parent_task_id != parent.fence.task_id):
            raise ControlContractError("nested reservation parent differs")
        if (actual_usage.task_id != parent.fence.task_id
                or actual_usage.owner_scope != parent.owner_scope
                or actual_usage.operation_ref != reservation.child_work_ref
                or actual_usage.workload_class != reservation.workload_class):
            raise ControlContractError("nested actual usage binding differs")
        reserved = dict(reservation.reserved_units)
        if any(value > reserved.get(key, 0) for key, value in actual_usage.charged_units):
            raise ControlContractError("nested actual usage exceeds reservation")
        current_fence = self._current_fence(parent.fence)
        current = self.budget.current_binding(parent.budget_binding_ref)
        if current != parent:
            raise ControlContractError("parent budget binding is stale")
        return self._receipt(self.budget.consume_nested_and_rollup(
            expected=parent, reservation=reservation, actual_usage=actual_usage),
            "nested atomic rollup receipt")

    def propagate_cancellation(self, *, scope: CancelScope,
                               request: CancelRequest
                               ) -> tuple[CancelScope, tuple[CancelAcknowledgement, ...]]:
        if scope.cancel_scope_id != request.cancel_scope_id:
            raise ControlContractError("request and scope differ")
        scope.fence.assert_exact(request.fence)
        self._current_fence(scope.fence)
        authoritative_targets = self.cancellations.active_targets(
            task_id=scope.fence.task_id, cause=scope.cause, fence=scope.fence)
        if (not authoritative_targets or tuple(sorted(authoritative_targets)) != scope.targets
                or len(set(authoritative_targets)) != len(authoritative_targets)):
            raise ControlContractError("cancel scope omits authoritative active targets")
        stored = self.cancellations.claim_request(request, scope)
        if stored != scope:
            raise ControlContractError("cancellation idempotency conflict")
        current = self.cancellations.transition(
            expected=stored, target=CancelScopeState.PROPAGATING)
        if current != stored.transition(CancelScopeState.PROPAGATING,
                                        expected_revision=stored.revision):
            raise ControlContractError("cancel owner transition differs")

        acknowledgements: list[CancelAcknowledgement] = []
        for owner_kind, target_ref in scope.targets:
            self._current_fence(scope.fence)
            acknowledgement = self._targets[owner_kind].cancel(
                target_ref=target_ref, request=request)
            acknowledgement.assert_binds(scope)
            if acknowledgement.target_owner != owner_kind:
                raise ControlContractError("target owner substituted acknowledgement")
            stored_ack = self.cancellations.append_acknowledgement(
                expected=current, acknowledgement=acknowledgement)
            if stored_ack != acknowledgement:
                raise ControlContractError("cancel owner substituted acknowledgement")
            acknowledgements.append(stored_ack)
        self._current_fence(scope.fence)
        if {(item.target_owner, item.target_ref) for item in acknowledgements} != set(scope.targets):
            raise ControlContractError("all authoritative cancel targets must acknowledge")

        unknown = tuple(item for item in acknowledgements
                        if item.outcome is CancelAcknowledgementOutcome.UNKNOWN)
        if unknown:
            self._current_fence(scope.fence)
            reconciliation_ref = self._receipt(
                self.cancellations.bind_reconciliation(
                    expected=current, acknowledgements=unknown),
                "reconciliation reference")
            proposed = current.transition(
                CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED,
                expected_revision=current.revision,
                reconciliation_ref=reconciliation_ref)
            current = self.cancellations.transition(
                expected=current,
                target=CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED,
                reconciliation_ref=reconciliation_ref)
            if current != proposed:
                raise ControlContractError("UNKNOWN cancellation transition differs")
        else:
            self._current_fence(scope.fence)
            proposed = current.transition(
                CancelScopeState.ACKNOWLEDGED,
                expected_revision=current.revision)
            current = self.cancellations.transition(
                expected=current, target=CancelScopeState.ACKNOWLEDGED)
            if current != proposed:
                raise ControlContractError("acknowledged transition differs")
            self._current_fence(scope.fence)
            proposed = current.transition(CancelScopeState.CLOSED,
                                          expected_revision=current.revision)
            current = self.cancellations.transition(
                expected=current, target=CancelScopeState.CLOSED)
            if current != proposed:
                raise ControlContractError("cancel close transition differs")
        return current, tuple(acknowledgements)

    def propagate_pause(self, *, scope: CancelScope, request: CancelRequest):
        if scope.cause != "TASK_PAUSE":
            raise ControlContractError("pause entry cause differs")
        return self.propagate_cancellation(scope=scope, request=request)

    def propagate_mailbox_replace(self, *, scope: CancelScope, request: CancelRequest):
        if scope.cause != "MAILBOX_REPLACE":
            raise ControlContractError("replace entry cause differs")
        return self.propagate_cancellation(scope=scope, request=request)

    def propagate_mailbox_steer(self, *, scope: CancelScope, request: CancelRequest):
        if scope.cause != "MAILBOX_STEER":
            raise ControlContractError("steer entry cause differs")
        return self.propagate_cancellation(scope=scope, request=request)

    def evaluate_completion(self, *, evidence: CapabilityCompletionEvidenceMap,
                            current_fence: CancellationWatermark,
                            now: datetime) -> CompletionAdmissionDecision:
        reasons: list[str] = []
        state = CompletionAdmissionState.EVALUATING
        try:
            evidence.fence.assert_exact(current_fence)
            self._current_fence(current_fence)
        except ControlContractError:
            state, reasons = CompletionAdmissionState.SUPERSEDED, ["STALE_FENCE"]
        if not reasons and (evidence.unknown_effect_refs or
                            self.cancellations.has_open_scope(
                                evidence.task_id, current_fence)):
            state, reasons = (CompletionAdmissionState.RECONCILIATION_REQUIRED,
                              ["UNKNOWN_OR_OPEN_CANCELLATION"])
        if not reasons:
            owner_evidence = self.evidence_outputs.current_evidence_refs(
                task_id=evidence.task_id, owner_scope=evidence.owner_scope,
                fence=current_fence)
            owner_outputs = self.evidence_outputs.current_validated_output_refs(
                task_id=evidence.task_id, owner_scope=evidence.owner_scope,
                fence=current_fence)
            effect_rows = self.effect_inventory.current_effect_outcomes(
                task_id=evidence.task_id, fence=current_fence)
            if tuple(sorted(owner_evidence)) != evidence.evidence_refs:
                reasons.append("CURRENT_EVIDENCE_OWNER_MISMATCH")
            if tuple(sorted(owner_outputs)) != evidence.validated_output_refs:
                reasons.append("VALIDATED_OUTPUT_OWNER_MISMATCH")
            known_effects = tuple(sorted(ref for ref, outcome in effect_rows
                                         if outcome in {"APPLIED", "CONFIRMED_NOT_APPLIED"}))
            unknown_effects = tuple(sorted(ref for ref, outcome in effect_rows
                                           if outcome == "UNKNOWN"))
            if (any(outcome not in {"APPLIED", "CONFIRMED_NOT_APPLIED", "UNKNOWN"}
                    for _, outcome in effect_rows)
                    or known_effects != evidence.known_effect_receipt_refs
                    or unknown_effects != evidence.unknown_effect_refs):
                reasons.append("CURRENT_EFFECT_INVENTORY_MISMATCH")
            if not evidence.evidence_refs:
                reasons.append("CURRENT_EVIDENCE_REQUIRED")
            if evidence.open_resource_refs:
                reasons.append("RESOURCES_OPEN")
            if evidence.invalid_output_refs or not evidence.validated_output_refs:
                reasons.append("VALIDATED_OUTPUT_REQUIRED")
            if evidence.completion_proof_ref is None:
                reasons.append("COMPLETION_PROOF_REQUIRED")
            elif evidence.proof_binding_hash != evidence.binding_hash:
                reasons.append("PROOF_BINDING_STALE")
            if reasons:
                state = (CompletionAdmissionState.RECONCILIATION_REQUIRED
                         if "CURRENT_EFFECT_INVENTORY_MISMATCH" in reasons
                         else CompletionAdmissionState.INCOMPLETE)
        if not reasons and not self.budget.task_resources_closed(
                evidence.task_id, current_fence):
            state, reasons = CompletionAdmissionState.INCOMPLETE, ["BUDGET_NOT_CLOSED"]
        if not reasons and not self.completion.validate_completion_proof(
                evidence, current_fence):
            state, reasons = CompletionAdmissionState.INCOMPLETE, ["PROOF_INVALID"]
        if not reasons:
            state = CompletionAdmissionState.PROOF_READY
        return CompletionAdmissionDecision(
            evidence.task_id, state,
            state is CompletionAdmissionState.PROOF_READY,
            tuple(reasons), current_fence, evidence.binding_hash,
            evidence.completion_proof_ref, now)

    def _emit(self, event_type: str,
              attributes: tuple[tuple[str, str], ...]) -> None:
        if self.observations is not None:
            self.observations.emit(event_type, attributes)
