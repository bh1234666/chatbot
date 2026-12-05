"""One bounded deterministic offline F4 module conformance routine."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from src.application.generic_capabilities.control.api import CapabilityCancellationApi
from src.application.generic_capabilities.control.ports import InvocationCancellationContext
from src.application.generic_capabilities.control.service import GenericControlCoordinator
from src.domain.generic_capabilities.control import (
    CapabilityCompletionEvidenceMap, CancelAcknowledgement, CancelRequest,
    CancelScope, CancellationWatermark, CumulativeBudgetBinding,
    NestedReservationBinding, ResourceUsageDelta,
)
from src.domain.generic_capabilities.control.model import (
    CONDITIONAL_EXTENSIONS_ACTIVATED, CancelAcknowledgementOutcome,
    CancelScopeState, CompletionAdmissionState, ControlContractError,
    canonical_hash,
)

from .ddl import DDL_APPLICATION_AUTHORIZED, DDL_OBJECTS
from .readiness import (
    EXPECTED_OWNER_PORTS, ControlOwnerPorts, ControlOwnerReadinessGate,
    OwnerPortBinding,
)


class BoundedBudgetOwner:
    def __init__(self, binding):
        self.binding = binding
        self.reserve_calls = 0
        self.consume_calls = 0
        self.reservations = {}

    def current_binding(self, budget_binding_ref):
        return self.binding if self.binding.budget_binding_ref == budget_binding_ref else None

    def reserve(self, *, expected, usage):
        if expected != self.binding: raise ControlContractError("budget CAS stale")
        self.reserve_calls += 1
        receipt = f"budget-reservation:{usage.usage_id}"
        self.reservations[receipt] = usage
        return receipt

    def consume(self, *, expected, reservation_ref, usage):
        if expected != self.binding or self.reservations.get(reservation_ref) != usage:
            raise ControlContractError("budget reservation or CAS stale")
        self.consume_calls += 1
        return f"budget-consumption:{usage.usage_id}"

    def reserve_nested(self, *, expected, reservation):
        if expected != self.binding: raise ControlContractError("budget CAS stale")
        return f"nested-reservation:{reservation.reservation_ref}"

    def release_nested(self, *, expected, reservation_ref):
        if expected != self.binding: raise ControlContractError("budget CAS stale")
        return f"nested-release:{reservation_ref}"

    def consume_nested_and_rollup(self, *, expected, reservation, actual_usage):
        if expected != self.binding: raise ControlContractError("budget CAS stale")
        return f"nested-rollup:{reservation.reservation_ref}:{actual_usage.usage_id}"

    def task_resources_closed(self, task_id, fence):
        return task_id == self.binding.fence.task_id and fence == self.binding.fence


class BoundedCancellationOwner:
    def __init__(self, fence, targets=()):
        self.fence = fence
        self.scope = None
        self.acks = []
        self.targets = targets

    def current_watermark(self, task_id):
        return self.fence if task_id == self.fence.task_id else None

    def active_targets(self, *, task_id, cause, fence):
        return self.targets if task_id == self.fence.task_id and fence == self.fence else ()

    def claim_request(self, request, scope):
        if request.fence != self.fence: raise ControlContractError("request stale")
        self.scope = scope
        self.acks = []
        return scope

    def transition(self, *, expected, target, reconciliation_ref=None):
        if self.scope != expected: raise ControlContractError("cancel CAS stale")
        self.scope = expected.transition(
            target, expected_revision=expected.revision,
            reconciliation_ref=reconciliation_ref)
        return self.scope

    def append_acknowledgement(self, *, expected, acknowledgement):
        if self.scope != expected: raise ControlContractError("cancel CAS stale")
        acknowledgement.assert_binds(expected)
        self.acks.append(acknowledgement)
        return acknowledgement

    def bind_reconciliation(self, *, expected, acknowledgements):
        if self.scope != expected or not acknowledgements:
            raise ControlContractError("reconciliation binding invalid")
        return f"reconciliation:{expected.cancel_scope_id}"

    def has_open_scope(self, task_id, fence):
        return (task_id == self.fence.task_id and fence == self.fence and
                self.scope is not None and self.scope.state is not CancelScopeState.CLOSED)


class BoundedTargetOwner:
    def __init__(self, owner_kind, outcome=CancelAcknowledgementOutcome.ACKNOWLEDGED):
        self.owner_kind = owner_kind
        self.outcome = outcome
        self.calls = 0

    def cancel(self, *, target_ref, request):
        self.calls += 1
        return CancelAcknowledgement(
            request.cancel_scope_id, self.owner_kind, target_ref, self.outcome,
            f"receipt:{self.owner_kind.lower()}:{target_ref}", request.fence,
            request.requested_at)


class BoundedCapabilityOwner(BoundedTargetOwner):
    def __init__(self, context):
        super().__init__("CAPABILITY")
        self.context = context

    def read_cancel_context(self, invocation_id):
        return self.context if invocation_id == self.context.invocation_id else None


class BoundedCompletionOwner:
    def validate_completion_proof(self, evidence, fence):
        return (evidence.fence == fence and evidence.completion_proof_ref is not None and
                 evidence.proof_binding_hash == evidence.binding_hash)


class BoundedEvidenceOutputOwner:
    def current_evidence_refs(self, **kwargs): return ("evidence:1",)
    def current_validated_output_refs(self, **kwargs): return ("output:1",)


class BoundedEffectInventoryOwner:
    def current_effect_outcomes(self, **kwargs):
        return (("effect-receipt:1", "APPLIED"),)


class BoundedAuthorityOwner:
    def authorize_cancel(self, *, principal_ref, csrf_token,
                         invocation_id, idempotency_key):
        return all((principal_ref, csrf_token, invocation_id, idempotency_key))


class BoundedObservationOwner:
    def __init__(self): self.events = []
    def emit(self, event_type, attributes): self.events.append((event_type, attributes))


def _binding(slot, instance):
    port_id, owner, _ = EXPECTED_OWNER_PORTS[slot]
    return OwnerPortBinding(
        slot, port_id, owner, "5.1.0",
        canonical_hash((slot, port_id, owner, "5.1.0")),
        f"bounded-offline-{slot}", True, True, instance)


def bounded_module_conformance() -> dict[str, object]:
    now = datetime(2026, 8, 23, 8, 0, tzinfo=timezone.utc)
    fence = CancellationWatermark("task-1", 3, 2, 4, 5, 6, 7)
    quota = tuple(sorted((
        ("helper", 10), ("invocation", 10), ("provider_job", 10),
        ("tokens", 1000), ("validation", 10),
    )))
    consumed = tuple(sorted((("invocation", 2), ("tokens", 100))))
    budget_binding = CumulativeBudgetBinding(
        "budget:task-1", 1, "owner-1", fence, quota, consumed,
        now + timedelta(hours=1), 4, 1, now + timedelta(minutes=30), False)
    usage = ResourceUsageDelta(
        "usage:1", "task-1", "owner-1", "invocation:1",
        "invocation", tuple(sorted((("invocation", 1), ("tokens", 20)))), now)
    nested = NestedReservationBinding(
        "reservation:helper-1", budget_binding.budget_binding_ref,
        "budget:helper-1", "task-1", "helper:1",
        "helper", tuple(sorted((("helper", 1), ("tokens", 50)))), now)

    targets = tuple(sorted((
        ("CAPABILITY", "invocation:1"), ("HELPER", "helper:1"),
        ("MAILBOX", "mailbox:task-1"), ("MODEL", "model-turn:1"),
        ("PROCESS", "process:1"), ("PROVIDER", "provider-job:1"),
    )))
    context = InvocationCancellationContext(
        "invocation:1", "owner-1", 2, fence, targets)
    budget = BoundedBudgetOwner(budget_binding)
    cancellations = BoundedCancellationOwner(fence, targets)
    mailbox = BoundedTargetOwner("MAILBOX")
    model = BoundedTargetOwner("MODEL")
    capability = BoundedCapabilityOwner(context)
    helper = BoundedTargetOwner("HELPER")
    process = BoundedTargetOwner("PROCESS")
    provider = BoundedTargetOwner("PROVIDER")
    completion = BoundedCompletionOwner()
    evidence_outputs = BoundedEvidenceOutputOwner()
    effect_inventory = BoundedEffectInventoryOwner()
    authority = BoundedAuthorityOwner()
    observations = BoundedObservationOwner()
    coordinator = GenericControlCoordinator(
        budget=budget, cancellations=cancellations, mailbox=mailbox,
        model=model, capability=capability, helper=helper, process=process,
        provider=provider, completion=completion, evidence_outputs=evidence_outputs,
        effect_inventory=effect_inventory, observations=observations)

    reservation_receipt = coordinator.reserve_before_dispatch(
        binding=budget_binding, usage=usage, now=now)
    consumption_receipt = coordinator.consume_before_commit(
        binding=budget_binding, reservation_ref=reservation_receipt,
        usage=usage, now=now)
    nested_receipt = coordinator.reserve_nested(
        parent=budget_binding, reservation=nested, now=now)
    release_receipt = coordinator.release_nested(
        parent=budget_binding, reservation_ref=nested.reservation_ref)

    api = CapabilityCancellationApi(
        coordinator=coordinator, capability=capability, authority=authority)
    api_result = api.cancel(
        invocation_id="invocation:1", contract_version="1.1",
        idempotency_key="idem:cancel:1", csrf_token="csrf:1",
        principal_ref="principal:1", request_id="request:1",
        body={"expected_invocation_revision": 2,
              "cancellation_watermark": 7,
              "reason_code": "user_cancel"}, owner_now=now)

    incomplete_evidence = CapabilityCompletionEvidenceMap(
        "task-1", "owner-1", fence, (), (), (), (), (), (), (),
        ("tool-success:1",), None, None, None)
    incomplete = coordinator.evaluate_completion(
        evidence=incomplete_evidence, current_fence=fence, now=now)

    proof_seed = CapabilityCompletionEvidenceMap(
        "task-1", "owner-1", fence, ("evidence:1",),
        ("effect-receipt:1",), (), ("resource:1",), (),
        ("output:1",), (), ("tool-success:1",), "completion-proof:1",
        canonical_hash(("proof", 1)), "0" * 64)
    complete_evidence = replace(
        proof_seed, proof_binding_hash=proof_seed.binding_hash)
    admitted = coordinator.evaluate_completion(
        evidence=complete_evidence, current_fence=fence, now=now)

    rejected = 0
    consume_calls = budget.consume_calls
    try:
        stale_fence = replace(fence, cancellation_watermark=6)
        coordinator.consume_before_commit(
            binding=replace(budget_binding, fence=stale_fence),
            reservation_ref=reservation_receipt, usage=usage, now=now)
    except ControlContractError:
        rejected += 1
    if budget.consume_calls != consume_calls:
        raise AssertionError("stale submission reached budget owner")
    try:
        coordinator.reserve_nested(
            parent=budget_binding,
            reservation=replace(nested, reserved_units=(("tokens", 901),)),
            now=now)
    except ControlContractError:
        rejected += 1
    try:
        api.cancel(
            invocation_id="invocation:1", contract_version="1.1",
            idempotency_key="idem:stale", csrf_token="csrf:1",
            principal_ref="principal:1", request_id="request:stale",
            body={"expected_invocation_revision": 1,
                  "cancellation_watermark": 7,
                  "reason_code": "stale"}, owner_now=now)
    except ControlContractError:
        rejected += 1

    provider.outcome = CancelAcknowledgementOutcome.UNKNOWN
    unknown_scope = CancelScope(
        "cancel:unknown", "owner-1", "TASK_CANCEL", fence,
        (("PROVIDER", "provider-job:unknown"),),
        CancelScopeState.REQUESTED, 1, now)
    unknown_request = CancelRequest(
        "request:unknown", unknown_scope.cancel_scope_id, "idem:unknown", 2,
        "unknown_effect", fence, now)
    cancellations.targets = unknown_scope.targets
    unknown_final, _ = coordinator.propagate_cancellation(
        scope=unknown_scope, request=unknown_request)
    reconciliation = coordinator.evaluate_completion(
        evidence=complete_evidence, current_fence=fence, now=now)

    owner_ports = ControlOwnerPorts(
        budget=_binding("budget", budget),
        cancellation=_binding("cancellation", cancellations),
        mailbox=_binding("mailbox", mailbox), model=_binding("model", model),
        capability=_binding("capability", capability),
        helper=_binding("helper", helper), process=_binding("process", process),
        provider=_binding("provider", provider),
        completion=_binding("completion", completion),
        evidence_outputs=_binding("evidence_outputs", evidence_outputs),
        effect_inventory=_binding("effect_inventory", effect_inventory),
        authority=_binding("authority", authority),
    )
    readiness = ControlOwnerReadinessGate().evaluate(owner_ports)
    if not all((
        reservation_receipt, consumption_receipt, nested_receipt,
        release_receipt, api_result["data"]["state"] == "CLOSED",
        incomplete.state is not CompletionAdmissionState.PROOF_READY,
        not incomplete.admitted,
        admitted.state is CompletionAdmissionState.PROOF_READY,
        admitted.admitted,
        unknown_final.state is CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED,
        reconciliation.state is CompletionAdmissionState.RECONCILIATION_REQUIRED,
        rejected == 3, readiness.ready, len(readiness.states) == 12,
        len(DDL_OBJECTS) == 2, not DDL_APPLICATION_AUTHORIZED,
        not CONDITIONAL_EXTENSIONS_ACTIVATED,
    )):
        raise AssertionError("F4 bounded module conformance failed")
    return {
        "checks": 18, "rejections": rejected,
        "budget_reservations": budget.reserve_calls,
        "budget_consumptions": budget.consume_calls,
        "cancel_targets": len(targets),
        "cancel_state": api_result["data"]["state"],
        "unknown_cancel_state": unknown_final.state.value,
        "tool_success_only_state": incomplete.state.value,
        "completion_state": admitted.state.value,
        "reconciliation_state": reconciliation.state.value,
        "owner_port_slots": len(readiness.states),
        "owner_port_fingerprint": readiness.fingerprint,
        "ddl_objects": tuple(DDL_OBJECTS),
        "conditional_extensions_activated": 0,
        "provider_effects": 0, "network_effects": 0, "qq_effects": 0,
        "attack_effects": 0, "formal_oracle_effects": 0,
        "integration_effects": 0, "release_effects": 0,
        "production_migration_effects": 0,
    }
