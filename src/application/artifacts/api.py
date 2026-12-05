"""Typed API-275..API-281 handlers; route registration belongs to V5-D."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from src.application.artifacts.ports import ArtifactWorkflowUnitOfWorkPort, InspectionBudgetPort
from src.application.artifacts.service import (
    ArtifactAuthorizationService, ArtifactExecutionService, ArtifactInspectionService,
    TransformationPlannerService,
)
from src.application.capabilities.ports import CapabilityCatalogPort
from src.domain.artifacts import ArtifactRef, GoalSpec


@dataclass(frozen=True, slots=True)
class InspectionCommand:
    artifact_revision: int
    artifact_hash: str
    requested_signal_set: tuple[str, ...]
    inspection_budget_ref: str


@dataclass(frozen=True, slots=True)
class ProposalCommand:
    artifact_revision: int
    inspection_id: str
    goal_ref: str
    constraints_ref: str


@dataclass(frozen=True, slots=True)
class AuthorizationCommand:
    proposal_revision: int
    proposal_hash: str
    policy_context_ref: str


@dataclass(frozen=True, slots=True)
class ExecutionCommand:
    authorization_revision: int
    authorization_hash: str
    resource_ceiling_ref: str


class CapabilityArtifactApiHandlers:
    contract_version = "1.0"
    contracts = (
        ("API-275", "GET", "/api/capabilities"),
        ("API-276", "GET", "/api/capabilities/{capability_id}/versions/{version}"),
        ("API-277", "POST", "/api/artifacts/{artifact_id}/inspections"),
        ("API-278", "POST", "/api/artifacts/{artifact_id}/plan-proposals"),
        ("API-279", "POST", "/api/plan-proposals/{proposal_id}/authorizations"),
        ("API-280", "POST", "/api/authorized-plans/{authorization_id}/executions"),
        ("API-281", "GET", "/api/executions/{execution_id}"),
    )

    def __init__(self, *, catalog: CapabilityCatalogPort,
                 inspection: ArtifactInspectionService,
                 planner: TransformationPlannerService,
                 authorization: ArtifactAuthorizationService,
                 execution: ArtifactExecutionService,
                 inspection_budgets: InspectionBudgetPort,
                 uow: ArtifactWorkflowUnitOfWorkPort,
                 artifact_resolver: Callable[[str, int, str, str], ArtifactRef],
                 goal_resolver: Callable[[str, str, str], GoalSpec]) -> None:
        self._catalog = catalog; self._inspection = inspection; self._planner = planner
        self._authorization = authorization; self._execution = execution; self._uow = uow
        self._inspection_budgets = inspection_budgets
        self._artifact_resolver = artifact_resolver; self._goal_resolver = goal_resolver

    @staticmethod
    def _result(kind: str, state: str, correlation_id: str,
                version: int | str = 0, **fields: object) -> dict[str, object]:
        return {"kind": kind, "version": version, "state": state,
                "correlation_id": correlation_id, **fields}

    def api_275_capabilities(self, *, owner_scope: str, request_id: str) -> dict[str, object]:
        snapshot = self._catalog.snapshot(owner_scope=owner_scope)
        return self._result("api_275_result", snapshot.catalog_revision, request_id,
                            len(snapshot.manifests))

    def api_276_capability(self, *, owner_scope: str, capability_id: str,
                           version: str, request_id: str) -> dict[str, object]:
        manifest = self._catalog.get(owner_scope=owner_scope, capability_id=capability_id,
                                     version=version)
        if manifest is None:
            raise LookupError("capability not found")
        return self._result("api_276_result", manifest.readiness.value, request_id,
                            manifest.version, capability_id=manifest.capability_id)

    def api_277_inspect(self, *, owner_scope: str, artifact_id: str,
                        command: InspectionCommand, request_id: str,
                        inspection_id: str, byte_limit: int,
                        now: datetime, deadline: datetime) -> dict[str, object]:
        artifact = self._artifact_resolver(artifact_id, command.artifact_revision,
                                           command.artifact_hash, owner_scope)
        granted_limit = self._inspection_budgets.consume(
            budget_ref=command.inspection_budget_ref, owner_scope=owner_scope,
            requested_bytes=byte_limit, deadline=deadline)
        if type(granted_limit) is not int or not 0 < granted_limit <= byte_limit:
            raise ValueError("inspection budget grant is invalid")
        catalog = self._catalog.snapshot(owner_scope=owner_scope)
        record = self._inspection.inspect(
            artifact=artifact, requested_signals=command.requested_signal_set,
            catalog=catalog, byte_limit=granted_limit, deadline=deadline,
            inspection_id=inspection_id, created_at=now)
        with self._uow as tx:
            tx.save_inspection(record); tx.commit()
        return self._result("api_277_result", record.state, request_id,
                            artifact.revision, artifact_id=artifact_id, inspection_id=record.inspection_id)

    def api_278_propose(self, *, owner_scope: str, artifact_id: str,
                        artifact_hash: str, command: ProposalCommand,
                        request_id: str, proposal_id: str,
                        cost_ceiling: int, deadline: datetime) -> dict[str, object]:
        artifact = self._artifact_resolver(artifact_id, command.artifact_revision,
                                           artifact_hash, owner_scope)
        goal = self._goal_resolver(command.goal_ref, command.constraints_ref, owner_scope)
        with self._uow as tx:
            inspection = tx.inspection(command.inspection_id, owner_scope=owner_scope)
        if inspection is None:
            raise LookupError("inspection not found")
        catalog = self._catalog.snapshot(owner_scope=owner_scope)
        proposal = self._planner.propose(
            artifact=artifact, goal=goal, inspection=inspection, catalog=catalog,
            proposal_id=proposal_id, deadline=deadline, cost_ceiling=cost_ceiling)
        with self._uow as tx:
            tx.save_proposal(proposal, owner_scope=owner_scope); tx.commit()
        return self._result("api_278_result", proposal.status, request_id,
                            proposal.proposal_revision, artifact_id=artifact_id,
                            proposal_id=proposal.proposal_id, proposal_hash=proposal.proposal_hash.removeprefix("sha256:"))

    def api_279_authorize(self, *, owner_scope: str, proposal_id: str,
                          principal_id: str, command: AuthorizationCommand,
                          request_id: str, now: datetime) -> dict[str, object]:
        with self._uow as tx:
            proposal = tx.proposal(proposal_id, owner_scope=owner_scope)
        if proposal is None:
            raise LookupError("proposal not found")
        digest = "sha256:" + command.proposal_hash.removeprefix("sha256:").lower()
        decision = self._authorization.authorize(
            proposal=proposal, supplied_proposal_hash=digest,
            principal_id=principal_id, owner_scope=owner_scope,
            policy_context_ref=command.policy_context_ref, now=now)
        with self._uow as tx:
            saved = tx.compare_and_save_authorization(
                proposal_id=proposal_id, owner_scope=owner_scope,
                expected_revision=command.proposal_revision,
                expected_hash=digest, decision=decision)
            if not saved:
                raise ValueError("stale proposal revision")
            tx.commit()
        return self._result("api_279_result", decision.decision.value, request_id,
                            decision.authorization_revision,
                            proposal_id=proposal_id, authorization_id=decision.authorization_id,
                            authorization_hash=decision.authorization_hash.removeprefix("sha256:"))

    def api_280_execute(self, *, owner_scope: str, authorization_id: str,
                        command: ExecutionCommand, request_id: str,
                        execution_id: str, consumer_id: str,
                        now: datetime) -> dict[str, object]:
        with self._uow as tx:
            decision = tx.authorization(authorization_id, owner_scope=owner_scope)
            proposal = (None if decision is None else
                        tx.proposal(decision.proposal_id, owner_scope=owner_scope))
        if decision is None or proposal is None:
            raise LookupError("authorization binding not found")
        execution, _ = self._execution.start(
            authorization=decision, proposal=proposal,
            resource_ceiling_ref=command.resource_ceiling_ref,
            execution_id=execution_id, consumer_id=consumer_id, now=now,
            expected_authorization_revision=command.authorization_revision,
            expected_authorization_hash="sha256:" + command.authorization_hash.removeprefix("sha256:").lower())
        return self._result("api_280_result", execution.state.value, request_id,
                            execution.progress_sequence,
                            authorization_id=authorization_id, execution_id=execution.execution_id)

    def api_281_execution(self, *, owner_scope: str, execution_id: str,
                          request_id: str) -> dict[str, object]:
        with self._uow as tx:
            execution = tx.execution(execution_id, owner_scope=owner_scope)
        if execution is None:
            raise LookupError("execution not found")
        return self._result("api_281_result", execution.state.value, request_id,
                            execution.progress_sequence, execution_id=execution_id,
                            result_refs=[ref.canonical_value() for ref in execution.result_refs])


def build_capability_artifact_handlers(**dependencies: object) -> CapabilityArtifactApiHandlers:
    return CapabilityArtifactApiHandlers(**dependencies)  # type: ignore[arg-type]
