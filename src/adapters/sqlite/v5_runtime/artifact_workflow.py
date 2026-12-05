"""Transactional ArtifactWorkflowUnitOfWork over the exact MIG-0004 owner tables."""

from __future__ import annotations

from datetime import datetime
import sqlite3
from threading import local
from typing import Any

from src.domain.artifacts import (
    ArtifactExecution, ArtifactExecutionStep, ArtifactProvenanceEdge, ArtifactRef,
    ArtifactSignal, AuthorizationDecision, AuthorizationState,
    CapabilityTransformationPlanProposal, ExecutionProgressCursor,
    ExecutionProgressEvent, ExecutionReceipt, ExecutionState, GoalSpec,
    InspectionRecord, PartialArtifactResult, PlanBounds, QualityDecision, QualityReport, StepState,
    TransformIntent, TransformIntentState,
    TransformationStep,
)
from src.domain.capabilities import canonical_hash

from ._base import SQLiteScope, dumps, loads, parse_time, json_value


def _artifact(value: dict[str, Any]) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=value["artifact_id"], revision=int(value["revision"]),
        content_hash=value["content_hash"], media_claims=tuple(value["media_claims"]),
        owner_scope=value["owner_scope"], size_bytes=value.get("size_bytes"),
        parent_refs=tuple(_artifact(item) for item in value.get("parent_refs", ())),
        labels=tuple(sorted(value.get("labels", {}).items())) if isinstance(value.get("labels", {}), dict)
        else tuple(tuple(item) for item in value.get("labels", ())))


def _goal(value: dict[str, Any]) -> GoalSpec:
    return GoalSpec(goal_id=value["goal_id"],
                    desired_effects=tuple(value["desired_effects"]),
                    quality_floor=tuple(sorted((key, float(item)) for key, item in value["quality_floor"].items())),
                    constraints=tuple(sorted((key, tuple(item) if key == "allowed_permissions" and isinstance(item, list) else item)
                                             for key, item in value.get("constraints", {}).items())),
                    preferred_outputs=tuple(value.get("preferred_outputs", ())))


def _step(value: dict[str, Any]) -> TransformationStep:
    parameters = value.get("parameters", {})
    return TransformationStep(
        step_id=value["step_id"], capability_id=value["capability_id"],
        capability_version=value["capability_version"],
        dependency_ids=tuple(value["dependency_ids"]),
        input_refs=tuple(_artifact(item) for item in value["input_refs"]),
        expected_effects=tuple(value["expected_effects"]),
        parameters=tuple(sorted(parameters.items())) if isinstance(parameters, dict)
        else tuple(tuple(item) for item in parameters),
        expected_quality_improvement=float(value.get("expected_quality_improvement", 0.0)))


def _proposal(value: dict[str, Any]) -> CapabilityTransformationPlanProposal:
    bounds = value["bounds"]
    expected = value.get("expected_quality", {})
    return CapabilityTransformationPlanProposal(
        proposal_id=value["proposal_id"], goal=_goal(value["goal"]),
        catalog_snapshot=value["catalog_snapshot"], catalog_hash=value["catalog_hash"],
        steps=tuple(_step(item) for item in value["steps"]),
        bounds=PlanBounds(
            max_plan_attempts=int(bounds["max_plan_attempts"]),
            max_step_executions=int(bounds["max_step_executions"]),
            max_alternative_transitions=int(bounds["max_alternative_transitions"]),
            max_no_improvement_transitions=int(bounds["max_no_improvement_transitions"]),
            minimum_quality_improvement=float(bounds["minimum_quality_improvement"]),
            deadline_at=parse_time(bounds["deadline_at"]), cost_ceiling=int(bounds["cost_ceiling"])),
        expected_quality=tuple(sorted((key, float(item)) for key, item in expected.items()))
        if isinstance(expected, dict) else tuple(tuple(item) for item in expected),
        alternatives=tuple(_step(item) for item in value.get("alternatives", ())),
        authorization_requests=tuple(value.get("authorization_requests", ())),
        known_limitations=tuple(value.get("known_limitations", ())), status=value["status"],
        proposal_revision=int(value.get("proposal_revision", 0)))


def _bounds(value: dict[str, Any] | None) -> PlanBounds | None:
    return None if value is None else PlanBounds(
        **{**value, "deadline_at": parse_time(value["deadline_at"])})


def _partial(value: dict[str, Any] | None) -> PartialArtifactResult | None:
    if value is None:
        return None
    return PartialArtifactResult(
        satisfied_effects=tuple(value["satisfied_effects"]),
        missing_effects=tuple(value["missing_effects"]),
        quality_scores=tuple(tuple(item) for item in value["quality_scores"]),
        limitations=tuple(value["limitations"]),
        artifact_refs=tuple(_artifact(item) for item in value["artifact_refs"]))


def _intent(value: dict[str, Any]) -> TransformIntent:
    return TransformIntent(**{
        **value, "state": TransformIntentState(value["state"]),
        "input_refs": tuple(_artifact(item) for item in value["input_refs"]),
        "output_refs": tuple(_artifact(item) for item in value.get("output_refs", ())),
        "created_at": parse_time(value["created_at"]),
        "updated_at": parse_time(value["updated_at"]),
    })


def _execution(value: dict[str, Any]) -> ArtifactExecution:
    return ArtifactExecution(
        execution_id=value["execution_id"], authorization_id=value["authorization_id"],
        proposal_id=value["proposal_id"], proposal_hash=value["proposal_hash"],
        catalog_hash=value["catalog_hash"], owner_scope=value["owner_scope"],
        state=ExecutionState(value["state"]),
        steps=tuple(ArtifactExecutionStep(
            execution_id=item["execution_id"], step_id=item["step_id"],
            state=StepState(item["state"]), attempt=int(item["attempt"]),
            updated_at=parse_time(item["updated_at"]), receipt_ref=item.get("receipt_ref"),
            quality_report_ref=item.get("quality_report_ref"),
            failure_reason=item.get("failure_reason"),
            provenance_ref=item.get("provenance_ref"),
            verification_decision=(None if item.get("verification_decision") is None
                                   else QualityDecision(item["verification_decision"])))
            for item in value["steps"]),
        progress_sequence=int(value["progress_sequence"]),
        result_refs=tuple(_artifact(item) for item in value["result_refs"]),
        created_at=parse_time(value["created_at"]), updated_at=parse_time(value["updated_at"]),
        terminal_reason=value.get("terminal_reason"),
        plan_bounds=_bounds(value.get("plan_bounds")),
        cumulative_cost=int(value.get("cumulative_cost", 0)),
        alternative_count=int(value.get("alternative_count", 0)),
        no_improvement_count=int(value.get("no_improvement_count", 0)),
        partial_result=_partial(value.get("partial_result")),
        active_alternative_id=value.get("active_alternative_id"),
        resource_ceiling_ref=value.get('resource_ceiling_ref'),
        resource_principal_id=value.get('resource_principal_id'))


class SQLiteArtifactWorkflowUnitOfWork(SQLiteScope):
    """Creates a fresh transaction for every context-manager entry."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._local = local()

    def __enter__(self) -> "SQLiteArtifactWorkflowTransaction":
        connection = self.connect()
        connection.execute("BEGIN IMMEDIATE")
        transaction = SQLiteArtifactWorkflowTransaction(connection, owner_scope=self.owner_scope,
                                                        deployment_id=self.deployment_id)
        self._local.transaction = transaction
        return transaction

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        transaction = getattr(self._local, "transaction", None)
        if transaction is not None:
            transaction.finish(exc_type)
            del self._local.transaction
        return None

    def transaction(self) -> "SQLiteArtifactWorkflowTransactionContext":
        return SQLiteArtifactWorkflowTransactionContext(self)


class SQLiteArtifactWorkflowTransactionContext:
    def __init__(self, uow: SQLiteArtifactWorkflowUnitOfWork) -> None:
        self.uow = uow
        self.tx: SQLiteArtifactWorkflowTransaction | None = None

    def __enter__(self) -> "SQLiteArtifactWorkflowTransaction":
        connection = self.uow.connect()
        connection.execute("BEGIN IMMEDIATE")
        self.tx = SQLiteArtifactWorkflowTransaction(connection, owner_scope=self.uow.owner_scope,
                                                     deployment_id=self.uow.deployment_id)
        return self.tx

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        assert self.tx is not None
        return self.tx.finish(exc_type)


class SQLiteArtifactWorkflowTransaction:
    def __init__(self, connection: sqlite3.Connection, *, owner_scope: str,
                 deployment_id: str) -> None:
        self.deployment_id = deployment_id
        self.connection = connection
        self.owner_scope = owner_scope
        self.committed = False
        self.closed = False

    def __enter__(self) -> "SQLiteArtifactWorkflowTransaction":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        return self.finish(exc_type)

    def finish(self, exc_type: object) -> bool:
        if not self.closed:
            if exc_type is not None or not self.committed:
                self.connection.rollback()
            self.connection.close()
            self.closed = True
        return False

    def commit(self) -> None:
        if self.closed:
            raise RuntimeError("transaction is closed")
        self.connection.commit()
        self.committed = True

    def inspection(self, inspection_id: str, *, owner_scope: str) -> InspectionRecord | None:
        if owner_scope != self.owner_scope:
            return None
        row = self.connection.execute(
            "SELECT * FROM artifact_inspections WHERE inspection_id=?", (inspection_id,)).fetchone()
        if row is None:
            return None
        value = loads(row["signals_json"])
        if value["artifact_ref"]["owner_scope"] != owner_scope:
            return None
        return InspectionRecord(
            inspection_id=row["inspection_id"], artifact_ref=_artifact(value["artifact_ref"]),
            catalog_revision=row["catalog_revision"],
            signals=tuple(ArtifactSignal(
                signal_id=item["signal_id"], signal_type=item["signal_type"], value=item["value"],
                confidence=float(item["confidence"]), evidence_ref=item["evidence_ref"],
                producer=item["producer"], warnings=tuple(item["warnings"]),
                observed_at=parse_time(item.get("observed_at"))) for item in value["signals"]),
            warnings=tuple(loads(row["warnings_json"])), state=row["state"],
            created_at=parse_time(row["created_at"]))

    def save_inspection(self, inspection: InspectionRecord) -> None:
        if inspection.artifact_ref.owner_scope != self.owner_scope:
            raise ValueError("inspection owner scope mismatch")
        self.connection.execute(
            "INSERT INTO artifact_inspections VALUES(?,?,?,?,?,?,?,?,?)",
            (inspection.inspection_id, inspection.artifact_ref.artifact_id,
             inspection.artifact_ref.revision, inspection.artifact_ref.content_hash,
             inspection.catalog_revision, inspection.state,
             dumps({"artifact_ref": inspection.artifact_ref, "signals": inspection.signals}),
             dumps(inspection.warnings), inspection.created_at.isoformat()))

    def proposal(self, proposal_id: str, *, owner_scope: str) -> CapabilityTransformationPlanProposal | None:
        row = self.connection.execute("SELECT * FROM plan_proposals WHERE proposal_id=?",
                                      (proposal_id,)).fetchone()
        if row is None:
            return None
        envelope = loads(row["proposal_json"])
        if owner_scope != self.owner_scope or envelope["owner_scope"] != owner_scope:
            return None
        result = _proposal(envelope["proposal"])
        if result.proposal_hash != row["proposal_hash"]:
            raise ValueError("persisted proposal hash mismatch")
        return result

    def save_proposal(self, proposal: CapabilityTransformationPlanProposal,
                      *, owner_scope: str) -> None:
        if owner_scope != self.owner_scope or not proposal.steps or not proposal.steps[0].input_refs:
            raise ValueError("proposal owner or artifact binding is unavailable")
        artifact = proposal.steps[0].input_refs[0]
        if artifact.owner_scope != owner_scope:
            raise ValueError("proposal artifact owner mismatch")
        self.connection.execute(
            "INSERT INTO plan_proposals VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (proposal.proposal_id, "CapabilityTransformationPlanProposal",
             artifact.artifact_id, dumps(proposal.goal), f"inspection:{proposal.proposal_id}",
             proposal.catalog_snapshot, dumps({"owner_scope": owner_scope, "proposal": proposal.canonical_value()}),
             proposal.proposal_hash, None, proposal.status,
             datetime.now().astimezone().isoformat()))
        for step in proposal.steps:
            self.connection.execute(
                "INSERT INTO plan_steps VALUES(?,?,?,?,?,?,?,?)",
                (proposal.proposal_id, step.step_id, step.capability_id,
                 step.capability_version, dumps(step.dependency_ids), dumps(step.input_refs),
                 dumps(step.expected_effects), "PROPOSED"))

    def authorization(self, authorization_id: str, *, owner_scope: str) -> AuthorizationDecision | None:
        row = self.connection.execute(
            "SELECT * FROM authorization_decisions WHERE authorization_id=?",
            (authorization_id,)).fetchone()
        if row is None:
            return None
        principal = loads(row["principal_json"])
        if owner_scope != self.owner_scope or principal["owner_scope"] != owner_scope:
            return None
        return AuthorizationDecision(
            authorization_id=row["authorization_id"], proposal_id=row["proposal_id"],
            proposal_hash=row["proposal_hash"], catalog_revision=row["catalog_revision"],
            catalog_hash=principal["catalog_hash"], principal=principal["principal"],
            owner_scope=principal["owner_scope"], decision=AuthorizationState(row["decision"]),
            grants=tuple(loads(row["grants_json"])),
            denial_reasons=tuple(loads(row["denial_reasons_json"])),
            decided_at=parse_time(row["decided_at"]), expires_at=parse_time(row["expires_at"]),
            runtime_envelope_hash=row["runtime_envelope_hash"],
            authorization_revision=int(principal.get("authorization_revision", 0)))

    def save_authorization(self, decision: AuthorizationDecision) -> None:
        if decision.owner_scope != self.owner_scope:
            raise ValueError("authorization owner mismatch")
        self.connection.execute(
            "INSERT INTO authorization_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (decision.authorization_id, decision.proposal_id, decision.proposal_hash,
             decision.runtime_envelope_hash, decision.catalog_revision,
             dumps({"principal": decision.principal, "owner_scope": decision.owner_scope,
                    "catalog_hash": decision.catalog_hash,
                    "authorization_revision": decision.authorization_revision}), decision.decision.value,
             dumps(decision.grants), dumps(decision.denial_reasons),
             decision.decided_at.isoformat(),
             None if decision.expires_at is None else decision.expires_at.isoformat()))

    def compare_and_save_authorization(self,*,proposal_id:str,owner_scope:str,expected_revision:int,expected_hash:str,decision:AuthorizationDecision)->bool:
        proposal=self.proposal(proposal_id,owner_scope=owner_scope)
        if proposal is None or expected_revision!=proposal.proposal_revision or proposal.proposal_hash!=expected_hash or decision.proposal_id!=proposal_id:return False
        self.save_authorization(decision);return True

    def execution(self, execution_id: str, *, owner_scope: str) -> ArtifactExecution | None:
        row = self.connection.execute("SELECT * FROM artifact_executions WHERE execution_id=?",
                                      (execution_id,)).fetchone()
        if row is None:
            return None
        result = _execution(loads(row["step_summary_json"]))
        return result if owner_scope == self.owner_scope == result.owner_scope else None

    def save_execution(self, execution: ArtifactExecution) -> None:
        if execution.owner_scope != self.owner_scope:
            raise ValueError("execution owner mismatch")
        terminal = None if execution.terminal_reason is None else dumps({"reason": execution.terminal_reason})
        self.connection.execute(
            "INSERT INTO artifact_executions VALUES(?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(execution_id) DO UPDATE SET state=excluded.state,"
            "step_summary_json=excluded.step_summary_json,progress_sequence=excluded.progress_sequence,"
            "terminal_reason_json=excluded.terminal_reason_json,result_refs_json=excluded.result_refs_json,"
            "updated_at=excluded.updated_at",
            (execution.execution_id, execution.authorization_id, execution.proposal_id,
             execution.proposal_hash, execution.state.value, dumps(execution),
             execution.progress_sequence, terminal, dumps(execution.result_refs),
             execution.created_at.isoformat(), execution.updated_at.isoformat()))
        for step in execution.steps:
            self.connection.execute(
                "INSERT INTO artifact_execution_steps VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(execution_id,step_id) DO UPDATE SET state=excluded.state,"
                "attempt=excluded.attempt,receipt_id=excluded.receipt_id,"
                "quality_report_id=excluded.quality_report_id,failure_reason_json=excluded.failure_reason_json,"
                "updated_at=excluded.updated_at",
                (step.execution_id, step.step_id, step.state.value, step.attempt,
                 step.receipt_ref, step.quality_report_ref,
                 None if step.failure_reason is None else dumps({"reason": step.failure_reason}),
                 step.updated_at.isoformat()))

    def compare_and_start_execution(self,*,authorization_id:str,owner_scope:str,expected_revision:int,expected_hash:str,execution:ArtifactExecution,event:ExecutionProgressEvent,cursor:ExecutionProgressCursor)->bool:
        authorization=self.authorization(authorization_id,owner_scope=owner_scope)
        if authorization is None or authorization.authorization_revision!=expected_revision or authorization.authorization_hash!=expected_hash or execution.authorization_id!=authorization_id:return False
        used=self.connection.execute("SELECT 1 FROM artifact_executions WHERE authorization_id=?",(authorization_id,)).fetchone()
        if used:return False
        self.save_execution(execution);self.append_progress(event);self.save_cursor(cursor);return True

    def append_progress(self, event: ExecutionProgressEvent) -> None:
        self.connection.execute(
            "INSERT INTO execution_progress_events VALUES(?,?,?,?,?,?,?)",
            (event.execution_id, event.sequence, event.event_type, event.step_id,
             event.state, dumps(dict(event.payload)), event.occurred_at.isoformat()))

    def save_cursor(self, cursor: ExecutionProgressCursor) -> None:
        self.connection.execute(
            "INSERT INTO execution_progress_cursors VALUES(?,?,?,?) ON CONFLICT(execution_id,consumer_id) "
            "DO UPDATE SET last_sequence=excluded.last_sequence,updated_at=excluded.updated_at",
            (cursor.execution_id, cursor.consumer_id, cursor.last_sequence,
             cursor.updated_at.isoformat()))

    def has_transform_intents(self, execution_id: str, *, owner_scope: str) -> bool:
        if owner_scope != self.owner_scope:
            raise ValueError('Artifact transform intent owner differs')
        return self.connection.execute('SELECT 1 FROM artifact_transform_intents WHERE deployment_id=? '
            'AND owner_scope=? AND execution_id=? LIMIT 1',
            (self.deployment_id, owner_scope, execution_id)).fetchone() is not None

    def transform_intent(self, intent_id: str, *, owner_scope: str) -> TransformIntent | None:
        if owner_scope != self.owner_scope:
            return None
        row = self.connection.execute(
            "SELECT intent_json FROM artifact_transform_intents "
            "WHERE deployment_id=? AND owner_scope=? AND intent_id=?",
            (self.deployment_id, owner_scope, intent_id)).fetchone()
        return None if row is None else _intent(loads(row["intent_json"]))

    def save_transform_intent(self, intent: TransformIntent) -> None:
        if intent.owner_scope != self.owner_scope:
            raise ValueError("transform intent owner mismatch")
        execution = self.execution(intent.execution_id, owner_scope=self.owner_scope)
        if execution is None or not any(step.step_id == intent.step_id for step in execution.steps):
            raise ValueError("transform intent execution binding is unavailable")
        prior = self.transform_intent(intent.intent_id, owner_scope=self.owner_scope)
        if prior is not None:
            identity = ("intent_id", "execution_id", "step_id", "owner_scope", "capability_id",
                        "capability_version", "parameters_hash", "input_refs", "attempt", "created_at")
            if any(getattr(prior, key) != getattr(intent, key) for key in identity):
                raise ValueError("transform intent immutable identity conflict")
            if (prior.state is TransformIntentState.APPLIED and prior != intent
                    or prior.state is TransformIntentState.UNKNOWN
                    and intent.state is TransformIntentState.PERSISTED):
                raise ValueError("transform intent state cannot move backwards")
        elif intent.state is not TransformIntentState.PERSISTED:
            raise ValueError("transform intent must be persisted before effects")
        self.connection.execute(
            "INSERT INTO artifact_transform_intents "
            "(deployment_id,owner_scope,intent_id,execution_id,step_id,attempt,state,intent_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(deployment_id,owner_scope,intent_id) "
            "DO UPDATE SET state=excluded.state,intent_json=excluded.intent_json,updated_at=excluded.updated_at",
            (self.deployment_id, self.owner_scope, intent.intent_id, intent.execution_id,
             intent.step_id, intent.attempt, intent.state.value, dumps(intent),
             intent.created_at.isoformat(), intent.updated_at.isoformat()))

    def append_receipt(self, receipt: ExecutionReceipt) -> None:
        execution = self.connection.execute(
            "SELECT proposal_id,proposal_hash FROM artifact_executions WHERE execution_id=?",
            (receipt.execution_id,)).fetchone()
        if execution is None:
            raise ValueError("receipt execution not found")
        aggregate = self.execution(receipt.execution_id, owner_scope=self.owner_scope)
        if aggregate is None:
            raise ValueError("receipt execution owner mismatch")
        prior = self.connection.execute(
            "SELECT * FROM execution_receipts WHERE receipt_id=?", (receipt.receipt_id,)).fetchone()
        if prior is not None:
            identity = ("execution_id", "step_id", "capability_id", "capability_version", "parameters_hash")
            if (any(prior[key] != getattr(receipt, key) for key in identity)
                    or loads(prior["input_hashes_json"]) != list(receipt.input_hashes)):
                raise ValueError("receipt immutable identity conflict")
            if prior["outcome"] == "UNKNOWN" and receipt.outcome == "APPLIED":
                self.connection.execute(
                    "UPDATE execution_receipts SET output_refs_json=?,outcome='APPLIED',finished_at=? "
                    "WHERE receipt_id=? AND outcome='UNKNOWN'",
                    (dumps(receipt.output_refs), receipt.finished_at.isoformat(), receipt.receipt_id))
                return
            if (prior["outcome"] == receipt.outcome
                    and loads(prior["output_refs_json"]) == loads(dumps(receipt.output_refs))):
                return
            raise ValueError("receipt outcome transition is not authoritative")
        self.connection.execute(
            "INSERT INTO execution_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (receipt.receipt_id, receipt.execution_id, execution["proposal_id"],
             execution["proposal_hash"], receipt.step_id, receipt.capability_id,
             receipt.capability_version, receipt.parameters_hash, dumps(receipt.input_hashes),
             dumps(receipt.output_refs), receipt.outcome, receipt.started_at.isoformat(),
             receipt.finished_at.isoformat()))

    def append_quality(self, report: QualityReport, *, execution_id: str) -> str:
        report_id = f"quality:{canonical_hash({'execution_id': execution_id, 'report': json_value(report)})}"
        self.connection.execute(
            "INSERT INTO quality_reports VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (report_id, execution_id, report.artifact_ref.artifact_id,
             report.artifact_ref.revision, report.verifier.split('@', 1)[0],
             report.verifier.split('@', 1)[1], dumps(dict(report.dimensions)),
             report.decision.value, dumps(report.limitations), dumps(report.evidence_refs),
             datetime.now().astimezone().isoformat()))
        return report_id

    def append_provenance(self, edge: ArtifactProvenanceEdge) -> None:
        capability_id, _, capability_version = edge.capability.partition("@")
        self.connection.execute(
            "INSERT INTO artifact_provenance_edges VALUES(?,?,?,?,?,?,?,?,?,?)",
            (edge.edge_id, edge.output.artifact_id, edge.output.revision,
             dumps(edge.inputs), capability_id, capability_version or "unknown",
             edge.parameters_hash, edge.receipt_ref, edge.region_map_ref,
             dumps({"declaration": edge.loss_declaration})))
