"""Closed API-307 application contract; transport integration is not included."""

from __future__ import annotations

from datetime import datetime
import hashlib
from typing import Any, Mapping

from src.domain.generic_capabilities.control import CancelRequest, CancelScope
from src.domain.generic_capabilities.control.model import (
    CancelScopeState, ControlContractError,
)

from .ports import Api307AuthorityPort, CapabilityCancellationPort
from .service import GenericControlCoordinator


API_307_ID = "API-307"
API_307_METHOD = "POST"
API_307_PATH = "/api/capability-invocations/{invocation_id}:cancel"
API_307_CONTRACT_VERSION = "1.1"


class CapabilityCancellationApi:
    def __init__(self, *, coordinator: GenericControlCoordinator,
                 capability: CapabilityCancellationPort,
                 authority: Api307AuthorityPort) -> None:
        self.coordinator = coordinator
        self.capability = capability
        self.authority = authority

    def cancel(self, *, invocation_id: str, contract_version: str,
               idempotency_key: str, csrf_token: str, principal_ref: str,
               request_id: str, body: Mapping[str, Any],
               owner_now: datetime) -> Mapping[str, Any]:
        if contract_version != API_307_CONTRACT_VERSION:
            raise ControlContractError("API-307 contract version differs")
        for value, name, maximum in (
            (invocation_id, "invocation_id", 200),
            (idempotency_key, "idempotency_key", 200),
            (csrf_token, "csrf_token", 256),
            (principal_ref, "principal_ref", 200),
            (request_id, "request_id", 128),
        ):
            if type(value) is not str or not value or len(value) > maximum:
                raise ControlContractError(f"{name} is outside bounds")
        expected_keys = {
            "expected_invocation_revision", "cancellation_watermark",
            "reason_code",
        }
        if type(body) is not dict or set(body) != expected_keys:
            raise ControlContractError("API-307 body is not closed")
        expected_revision = body["expected_invocation_revision"]
        cancellation_watermark = body["cancellation_watermark"]
        reason_code = body["reason_code"]
        if (type(expected_revision) is not int or expected_revision < 0 or
                type(cancellation_watermark) is not int or cancellation_watermark < 0 or
                type(reason_code) is not str or not reason_code or len(reason_code) > 100):
            raise ControlContractError("API-307 body is invalid")
        if not self.authority.authorize_cancel(
                principal_ref=principal_ref, csrf_token=csrf_token,
                invocation_id=invocation_id, idempotency_key=idempotency_key):
            raise ControlContractError("API-307 authority denied")
        context = self.capability.read_cancel_context(invocation_id)
        if context is None or context.invocation_revision != expected_revision:
            raise ControlContractError("API-307 invocation binding is stale")
        if context.fence.cancellation_watermark != cancellation_watermark:
            raise ControlContractError("API-307 cancellation watermark is stale")
        scope_id = "cancel:" + hashlib.sha256(
            f"{context.owner_scope}\0{invocation_id}\0{idempotency_key}".encode("utf-8")
        ).hexdigest()
        request = CancelRequest(
            request_id, scope_id, idempotency_key, expected_revision,
            reason_code, context.fence, owner_now)
        scope = CancelScope(
            scope_id, context.owner_scope, "TASK_CANCEL", context.fence,
            context.targets, CancelScopeState.REQUESTED, 1, owner_now)
        final, acknowledgements = self.coordinator.propagate_cancellation(
            scope=scope, request=request)
        ack_state = (
            "UNKNOWN_EFFECT_REMAINS"
            if final.state is CancelScopeState.UNKNOWN_RECONCILIATION_REQUIRED
            else "ACKNOWLEDGED"
        )
        return {
            "contract_version": API_307_CONTRACT_VERSION,
            "request_id": request_id,
            "data": {
                "kind": "api_307_result", "state": final.state.value,
                "correlation_id": request_id,
                "cancellation_id": final.cancel_scope_id,
                "ack_state": ack_state,
            },
        }
