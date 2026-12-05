"""Typed F2 API-301..306 and API-308 module handlers; HTTP routing is deferred."""
from __future__ import annotations
from datetime import datetime
from typing import Any, Mapping
from src.domain.generic_capabilities.invocation import *
from .ports import CatalogViewPort, InvocationRepositoryPort
from .service import CapabilityInvocationService


class CapabilityInvocationApiHandlers:
    contracts = {
        "API-301": ("POST", "/api/capability-invocations:validate"),
        "API-302": ("POST", "/api/capability-invocations:authorize"),
        "API-303": ("POST", "/api/capability-invocations"),
        "API-304": ("GET", "/api/capability-invocations/{invocation_id}"),
        "API-305": ("GET", "/api/capability-invocations/{invocation_id}/progress"),
        "API-306": ("GET", "/api/capability-invocations/{invocation_id}/receipts/{receipt_id}"),
        "API-308": ("GET", "/api/capability-invocations/{invocation_id}/errors"),
    }
    contract_version = "1.1"

    def __init__(self, *, service: CapabilityInvocationService, catalog: CatalogViewPort,
                 repository: InvocationRepositoryPort) -> None:
        self.service, self.catalog, self.repository = service, catalog, repository

    @staticmethod
    def _result(api: str, state: str, correlation_id: str,
                request_id: str, **fields: object) -> dict[str, object]:
        data = {"kind": f"api_{api[4:]}_result", "state": state,
                "correlation_id": correlation_id, **fields}
        return {"contract_version": "1.1", "request_id": request_id, "data": data}

    @staticmethod
    def _ref(value: object, prefix: str) -> dict[str, str]:
        if isinstance(value, Mapping) and set(value) == {"value_ref", "value_hash"}:
            digest = str(value["value_hash"])
            if len(digest) != 64 or any(ch not in "0123456789abcdefABCDEF" for ch in digest):
                raise InvocationContractError("referenced projection hash differs")
            return {"value_ref": str(value["value_ref"]), "value_hash": str(value["value_hash"])}
        return {"value_ref": prefix, "value_hash": canonical_hash(value)}

    @classmethod
    def _headers(cls, *, contract_version: str,
                 csrf_token: str | None = None,
                 idempotency_key: str | None = None,
                 mutation: bool = False) -> None:
        if contract_version != cls.contract_version:
            raise InvocationContractError("request contract version differs")
        if mutation and (type(csrf_token) is not str or not csrf_token or
                         len(csrf_token) > 256 or
                         type(idempotency_key) is not str or not idempotency_key or
                         len(idempotency_key) > 200):
            raise InvocationContractError("mutation headers are missing")

    def api_301_validate(self, *, view_fingerprint: str, capability_id: str,
                         capability_version: str, input_schema_hash: str,
                         arguments: Mapping[str, str], request_id: str,
                         contract_version: str, csrf_token: str,
                         idempotency_key: str,
                         now: datetime) -> dict[str, object]:
        self._headers(contract_version=contract_version, csrf_token=csrf_token,
                      idempotency_key=idempotency_key, mutation=True)
        if set(arguments) != {"value_ref", "value_hash"}:
            raise InvocationContractError("arguments must be a closed reference")
        binding = self.catalog.resolve_invocation_binding(
            view_fingerprint=view_fingerprint, capability_id=capability_id,
            capability_version=capability_version, input_schema_hash=input_schema_hash)
        if binding is None: raise InvocationContractError("catalog/view dependency unavailable")
        proposal = CapabilityInvocationProposal(
            "proposal:" + canonical_hash((idempotency_key, view_fingerprint,
                                            capability_id, capability_version,
                                            input_schema_hash, arguments))[:40],
            binding, arguments["value_ref"], arguments["value_hash"])
        value = self.service.validate(proposal, now=now)
        return self._result("API-301", value.decision.value, request_id, request_id,
                            validation_id=value.validation_id, decision=value.decision.value,
                            normalized_arguments_hash=value.normalized_arguments_hash,
                            failures=value.failures)

    def api_302_authorize(self, *, validation_id: str, principal_ref: str,
                          policy_snapshot_ref: str, budget_snapshot_ref: str,
                          requested_effect_hash: str, request_id: str,
                          contract_version: str, csrf_token: str,
                          idempotency_key: str,
                          now: datetime) -> dict[str, object]:
        self._headers(contract_version=contract_version, csrf_token=csrf_token,
                      idempotency_key=idempotency_key, mutation=True)
        value = self.service.authorize(
            validation_id=validation_id, principal_ref=principal_ref,
            policy_snapshot_ref=policy_snapshot_ref, budget_snapshot_ref=budget_snapshot_ref,
            requested_effect_hash=requested_effect_hash,
            idempotency_key=idempotency_key, now=now)
        return self._result("API-302", value.decision.value, request_id, request_id,
                            authority_decision_ref=value.authority_decision_ref,
                            decision=value.decision.value, reservation_ref=value.reservation_ref)

    def api_303_invoke(self, *, validation_id: str, authority_decision_ref: str,
                       idempotency_key: str, task_revision: int, activation_epoch: int,
                       lease_epoch: int, fencing_token: int, cancellation_watermark: int,
                       request_id: str, contract_version: str, csrf_token: str,
                       header_idempotency_key: str, now: datetime) -> dict[str, object]:
        self._headers(contract_version=contract_version, csrf_token=csrf_token,
                      idempotency_key=header_idempotency_key, mutation=True)
        if header_idempotency_key != idempotency_key:
            raise InvocationContractError("header/body idempotency differs")
        identity = canonical_hash((validation_id, authority_decision_ref,
                                   idempotency_key))[:40]
        invocation_id, intent_id, attempt_id = (
            "invocation:" + identity, "intent:" + identity, "attempt:" + identity)
        value = self.service.commit_dispatch(
            validation_id=validation_id, authority_decision_ref=authority_decision_ref,
            invocation_id=invocation_id, intent_id=intent_id, attempt_id=attempt_id,
            idempotency_key=idempotency_key, task_revision=task_revision,
            activation_epoch=activation_epoch, lease_epoch=lease_epoch,
            fencing_token=fencing_token, cancellation_watermark=cancellation_watermark,
            now=now)
        return self._result("API-303", value.state.value, request_id, request_id,
                            invocation_id=value.invocation_id, intent_id=value.intent_id,
                            attempt_id=value.attempt_id)

    def api_304_invocation(self, *, invocation_id: str,
                           request_id: str, contract_version: str) -> dict[str, object]:
        self._headers(contract_version=contract_version)
        value = self.repository.invocation(invocation_id)
        if value is None: raise LookupError("invocation not found")
        result = None if value.result_id is None else self.repository.result(value.result_id)
        return self._result("API-304", value.state.value, request_id, request_id,
                            invocation=self._ref(value, "capability-invocation:" + invocation_id),
                            result=(None if result is None else
                                    self._ref(result, "capability-result:" + result.result_id)),
                            error=(None if not value.error_refs else
                                   self._ref(value.error_refs[-1], value.error_refs[-1])))

    def api_305_progress(self, *, invocation_id: str,
                         request_id: str, contract_version: str) -> dict[str, object]:
        self._headers(contract_version=contract_version)
        events, cursor = self.repository.progress(invocation_id)
        refs = tuple(self._ref(value, f"capability-progress:{invocation_id}:{index}")
                     for index, value in enumerate(events))
        return self._result("API-305", "OBSERVED", request_id, request_id,
                            events=refs, next_cursor=cursor)

    def api_306_receipt(self, *, invocation_id: str, receipt_id: str,
                        request_id: str, contract_version: str) -> dict[str, object]:
        self._headers(contract_version=contract_version)
        value = self.repository.receipt(invocation_id, receipt_id)
        if value is None: raise LookupError("receipt not found")
        return self._result("API-306", "OBSERVED", request_id, request_id,
                            receipt=self._ref(value, "capability-receipt:" + receipt_id),
                            redacted=True)

    def api_308_errors(self, *, invocation_id: str,
                       request_id: str, contract_version: str) -> dict[str, object]:
        self._headers(contract_version=contract_version)
        errors = tuple(self._ref(value, f"capability-error:{invocation_id}:{index}")
                       for index, value in enumerate(self.repository.errors(invocation_id)))
        return self._result("API-308", "OBSERVED", request_id, request_id,
                            errors=errors)
