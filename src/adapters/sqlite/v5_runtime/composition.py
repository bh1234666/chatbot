"""Typed production bundle and narrow generic facade for V5 shared composition."""

from __future__ import annotations

from src.adapters.http.runtime_readback import public_events, public_graph, public_proof

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import base64,json
from pathlib import Path
import re
import threading
import uuid
from typing import Any, Mapping

from src.adapters.capabilities import InMemoryCapabilityRegistry
from src.adapters.capabilities.document_content import document_content_plugins
from src.adapters.channel import DeterministicFeedbackCoordinator, DeterministicInteractionPolicy
from src.application.agent_runtime.api import RuntimeApiHandlers
from src.adapters.agent_runtime_coordinator import ProductionRuntimeApiHandlers
from src.application.artifacts.api import CapabilityArtifactApiHandlers
from src.application.artifacts.service import (
    ArtifactAuthorizationService, ArtifactExecutionService, ArtifactInspectionService,
    TransformationPlannerService,
)
from src.application.artifacts.api import (
    AuthorizationCommand, ExecutionCommand, InspectionCommand, ProposalCommand,
)
from src.application.interaction.service import ChannelInteractionApiHandlers, ChannelInteractionService
from src.domain.agent_runtime import (
    AgentTask, Budget, CompletionProof, CriterionSpec, DialogueTurn, GoalState, PersistentGoal,
    RuntimeMode, StartAgentRuntimeCommand, TaskStartAdmission, TaskMailboxItem, TaskState,
    canonical_hash,
)
from src.domain.agent_runtime.errors import ContractMismatch
from src.domain.interaction import (
    CallbackAuthenticationContext,ProviderCallbackEnvelope,RawCallbackCommand,ConversationKind, ConversationSelector, DeliveryStatus, InteractionPolicy,
    NormalizedObservation, ObservationPart, ObservationPartKind, ObservationWindow,
)
from migrations.runner import CURRENT_SCHEMA_VERSION, SQLiteMigrationRunner

from ._base import json_value, parse_time
from .agent_runtime import SQLiteAgentRuntimeStore
from .artifact_workflow import SQLiteArtifactWorkflowUnitOfWork
from .interaction import (
    SQLiteDeliveryStore, SQLiteInteractionHealth, SQLiteInteractionMailboxHandoff,
    SQLiteInteractionPolicyStore, SQLiteObservationJournal,
)
from .artifact_worker import (
    SQLiteArtifactOwnerDiscovery, SQLiteArtifactWorkerBundle,
    build_sqlite_artifact_worker_bundle,
)
from .r3_interaction_owners import SQLiteInteractionWorkDiscovery
from .production_interaction import (
    ProductionInteractionComposition, build_production_interaction_composition,
)
from .production_runtime import (
    ProductionRuntimeComposition, build_production_runtime_composition,
)


def _budget(value: Mapping[str, Any]) -> Budget:
    return Budget(**{name: None if value.get(name) is None else int(value[name])
                     for name in Budget.__slots__})


def _task(value: Mapping[str, Any]) -> AgentTask:
    return AgentTask(
        task_id=str(value["task_id"]), deployment_id=str(value["deployment_id"]),
        owner_scope=str(value["owner_scope"]), goal_id=value.get("goal_id"),
        goal_revision=int(value.get("goal_revision", 0)),
        task_kind=str(value.get("task_kind", "agent")), state=TaskState(value["state"]),
        version=int(value.get("version", 0)),
        activation_epoch=int(value.get("activation_epoch", 0)),
        lease_epoch=int(value.get("lease_epoch", 0)),
        fencing_token=int(value.get("fencing_token", 0)),
        mailbox_watermark=int(value.get("mailbox_watermark", 0)),
        budget=_budget(value["budget"]), deadline=parse_time(value.get("deadline")),
        capability_ceiling=frozenset(value.get("capability_ceiling", ())),
        graph_id=value.get("graph_id"), checkpoint_ref=value.get("checkpoint_ref"),
        completion_proof_ref=value.get("completion_proof_ref"))


def _goal(value: Mapping[str, Any]) -> PersistentGoal:
    return PersistentGoal(
        goal_id=str(value["goal_id"]), revision=int(value.get("revision", 0)),
        objective=str(value["objective"]), criteria=tuple(value["criteria"]),
        constraints=tuple(value.get("constraints", ())), input_refs=tuple(value.get("input_refs", ())),
        budget=_budget(value["budget"]), deadline=parse_time(value.get("deadline")),
        capability_ceiling=frozenset(value.get("capability_ceiling", ())),
        state=GoalState(value["state"]), policy_refs=tuple(value.get("policy_refs", ())),
        created_by=str(value["created_by"]), created_at=parse_time(value["created_at"]),
        updated_at=parse_time(value["updated_at"]))


def _mailbox(value: Mapping[str, Any]) -> TaskMailboxItem:
    return TaskMailboxItem(
        mailbox_item_id=str(value["mailbox_item_id"]), task_id=str(value["task_id"]),
        goal_revision=int(value["goal_revision"]), task_revision=int(value["task_revision"]),
        activation_epoch=int(value["activation_epoch"]), lease_epoch=int(value["lease_epoch"]),
        fencing_token=int(value["fencing_token"]), queue_sequence=int(value["queue_sequence"]),
        action=str(value["action"]), mode=str(value.get("mode", "API")),
        client_message_id=str(value.get("client_message_id", value["mailbox_item_id"])),
        observation_id=value.get("observation_id"), participant_scope=value.get("participant_scope"),
        content_ref=str(value["content_ref"]), payload_hash=str(value["payload_hash"]),
        status=str(value.get("status", "PENDING")),
        created_at=parse_time(value["created_at"]) if value.get("created_at") else datetime.now().astimezone())


def _selector(path: str) -> ConversationSelector:
    match = re.search(r"/endpoints/([^/]+)/conversations/([^/]+)/([^/]+)", path)
    if match is None:
        raise ValueError("conversation selector path is invalid")
    channel = path.split("/")[3 if path.startswith("/api/channels/") else 4]
    return ConversationSelector(channel_kind=channel, endpoint_id=match.group(1),
                                conversation_kind=ConversationKind(match.group(2)),
                                conversation_id=match.group(3))


def execution_policy(mode, identity):
    """Original command-owner defaults, also readable before mode selection."""
    # Autonomous mode alone does not create a tool/helper obligation.  The
    # model may choose a tool when useful, while an explicit user/API
    # execution contract is assembled and kept blocking by its own owner.
    criteria = (() if mode in {RuntimeMode.DIRECT, RuntimeMode.AUTO} else
                (CriterionSpec(
                    criterion_id=f"criterion-{identity}", goal_revision=0,
                    scope=mode.value, evaluator_id="sqlite-evidence-v1",
                    predicate_version="1", required_evidence_kinds=("output",),
                    freshness_rule="current", blocking=False,
                    satisfaction_rule="all", failure_policy="repair"),))
    return {"autonomous_work_required": mode in {RuntimeMode.TASK, RuntimeMode.GOAL},
            "criteria": criteria}


def authenticated_start_command(*, deployment_id, owner_scope, principal_id,
        authenticated_principal, body, request_id, idempotency_key=None,
        task_identity=None, client_message_id=None):
    """One command assembly for the original typed and accepted Web owners."""
    if (authenticated_principal is None
            or authenticated_principal.owner_scope != owner_scope
            or authenticated_principal.principal_id != principal_id):
        raise PermissionError("Task entry requires the actual authenticated principal")
    now = datetime.now(timezone.utc)
    admission = TaskStartAdmission(
        principal_id=principal_id,
        principal_type=authenticated_principal.principal_type,
        owner_scope=owner_scope,
        capabilities=tuple(authenticated_principal.capabilities),
        request_id=request_id, idempotency_key=idempotency_key or request_id,
        request_hash=canonical_hash({"principal_id": principal_id,
            "principal_type": authenticated_principal.principal_type, "body": dict(body)}),
        objective=str(body["objective"]))
    identity = task_identity or "task-" + canonical_hash({"deployment_id": deployment_id,
        "owner_scope": owner_scope, "idempotency_key": admission.idempotency_key})[:32]
    budget = Budget()
    mode_name = str(body["mode"]).upper()
    mode = RuntimeMode({"DIALOGUE": "DIRECT", "AGENT": "TASK"}.get(
        mode_name, mode_name))
    goal_identity = f"goal-{identity}" if mode is RuntimeMode.GOAL else None
    policy = execution_policy(mode, identity)
    goal = (None if goal_identity is None else PersistentGoal(
        goal_id=goal_identity, revision=0, objective=str(body["objective"]),
        criteria=("complete the requested objective",),
        constraints=(f"conversation:{body['conversation_id']}",),
        input_refs=tuple(str(item) for item in body["input_refs"]), budget=budget,
        deadline=None, capability_ceiling=frozenset(), state=GoalState.ACTIVE,
        policy_refs=(), created_by=principal_id, created_at=now, updated_at=now))
    task = AgentTask(
        task_id=identity, deployment_id=deployment_id,
        owner_scope=owner_scope, goal_id=goal_identity, goal_revision=0,
        task_kind=mode.value, state=TaskState.ACCEPTED, version=0,
        activation_epoch=0, lease_epoch=0, fencing_token=0,
        mailbox_watermark=0, budget=budget, deadline=None,
        capability_ceiling=frozenset())
    inputs = tuple(str(item) for item in body["input_refs"])
    turn = DialogueTurn(
        turn_id=f"turn-{identity}", conversation_id=str(body["conversation_id"]),
        participant_id=principal_id, channel="http",
        message_ref=(inputs[0] if inputs else f"objective:{hashlib.sha256(str(body['objective']).encode()).hexdigest()}"),
        attachment_refs=inputs, client_message_id=client_message_id or f"client-{request_id}-{identity}",
        correlation_id=request_id, accepted_at=now, task_id=identity)
    start = StartAgentRuntimeCommand(
        dialogue_turn=turn, task=task, mode=mode, persistent_goal=goal,
        **policy, admission=admission)
    return start



@dataclass(frozen=True, slots=True)
class SQLiteV5Bundle:
    runtime: SQLiteAgentRuntimeStore
    artifact_workflow: SQLiteArtifactWorkflowUnitOfWork
    observations: SQLiteObservationJournal
    policies: SQLiteInteractionPolicyStore
    deliveries: SQLiteDeliveryStore
    health: SQLiteInteractionHealth
    mailbox_handoff: SQLiteInteractionMailboxHandoff
    runtime_handlers: RuntimeApiHandlers
    production_runtime: ProductionRuntimeComposition
    artifact_handlers: CapabilityArtifactApiHandlers
    artifact_worker_bundle: SQLiteArtifactWorkerBundle
    interaction_handlers: ChannelInteractionApiHandlers
    production_interaction: ProductionInteractionComposition
    owner_scope: str

    def readiness(self) -> Mapping[str, Any]:
        migration_ready = SQLiteMigrationRunner(self.runtime.database_path).readiness()
        exact_handlers = (type(self.runtime_handlers) is RuntimeApiHandlers
                          and type(self.production_runtime.handlers) is ProductionRuntimeApiHandlers
                          and type(self.artifact_handlers) is CapabilityArtifactApiHandlers
                          and type(self.interaction_handlers) is ChannelInteractionApiHandlers)
        dependencies_bound = not any(isinstance(value, _UnavailablePort) for value in (
            self.runtime_handlers.graph, self.runtime_handlers.effects,
            self.runtime_handlers.human_input,
            self.artifact_handlers._artifact_resolver,
            self.artifact_handlers._goal_resolver,
            self.artifact_handlers._inspection._content,
            self.artifact_handlers._inspection_budgets,
            self.artifact_handlers._authorization._policy,
            self.artifact_handlers._execution._resources,
        )) and self.interaction_handlers.service.patrol_claims is not None \
            and self.interaction_handlers.service.patrol_decisions is not None
        runtime_ready = self.production_runtime.readiness.ready
        worker_readiness = self.artifact_worker_bundle.readiness()
        interaction_readiness = self.production_interaction.readiness
        production_ready = (runtime_ready and worker_readiness.get("ready") is True
                            and interaction_readiness.get("ready") is True)
        return {"ready": migration_ready and exact_handlers and dependencies_bound and production_ready,
                "schema_version": CURRENT_SCHEMA_VERSION,
                "migration_ready": migration_ready,
                "handler_exports_ready": exact_handlers,
                "production_dependencies_bound": dependencies_bound,
                "agent_runtime": {"ready": runtime_ready,
                                  "binding_count": len(self.production_runtime.readiness.binding_states),
                                  "missing_or_rejected": self.production_runtime.readiness.missing_or_rejected},
                "artifact_worker": dict(worker_readiness),
                "interaction_coordinator": dict(interaction_readiness),
                "owner_scope": self.owner_scope,
                "real_provider_effect_count": 0}

    def complete_goal_from_continuation(
            self, *, chain_id: str, principal_id: str,
            completion: Mapping[str, Any]) -> Mapping[str, Any]:
        """Bind exact committed helper results to one immutable Goal CompletionProof."""
        required = {"owner_scope", "goal_id", "goal_revision", "helper_results", "integration_milestone_id",
                    "task_requirements_hash", "completion_state", "output_status"}
        if set(completion) - (required | {"diff_evidence", "verification_evidence"}) or not required <= set(completion):
            raise ValueError("completion proof request is not closed")
        if completion["completion_state"] != "COMPLETED" or completion["output_status"] != "COMPLETE":
            raise ValueError("partial or incomplete output cannot complete a Goal")
        if completion["owner_scope"] != self.owner_scope:
            raise ValueError("completion proof owner scope differs from authenticated owner")
        goal_id, revision = str(completion["goal_id"]), int(completion["goal_revision"])
        goal = self.runtime.read_goal(goal_id)
        if goal is None:
            raise LookupError("goal not found in owner scope")
        if goal.revision != revision:
            raise ValueError("goal revision is stale")
        with self.runtime.connect() as connection:
            chain = connection.execute(
                "SELECT * FROM continuation_chains WHERE chain_id=? AND owner_scope=?",
                (chain_id, self.owner_scope)).fetchone()
            if chain is None:
                raise LookupError("continuation not found in owner scope")
            contract = json.loads(chain["contract_json"])
            if (contract.get("goal_id") != goal_id
                    or int(contract.get("goal_revision", -1)) != revision):
                raise ValueError("continuation and Goal binding differ")
            requirements = contract.get("task_requirements") or {
                key: contract[key] for key in sorted(contract)
                if key not in {"goal_id", "goal_revision"}}
            requirements_hash = canonical_hash(requirements)
            if completion["task_requirements_hash"] != requirements_hash:
                raise ValueError("task requirements hash differs")
            integration = connection.execute(
                "SELECT * FROM continuation_milestones WHERE milestone_id=? AND chain_id=? "
                "AND node_id=? AND type='integration' AND status='COMMITTED'",
                (str(completion["integration_milestone_id"]), chain_id,
                 chain["root_node_id"])).fetchone()
            if integration is None:
                raise ValueError("integration milestone is not committed")
            helper_results = completion["helper_results"]
            if type(helper_results) is not list or not helper_results:
                raise ValueError("helper result bindings are required")
            if any(type(item) is not dict or set(item) != {"helper_id", "handoff_ref", "result_hash"}
                   for item in helper_results):
                raise ValueError("helper result binding is not closed")
            supplied_handoffs = {str(item["handoff_ref"]) for item in helper_results}
            integration_parents = set(json.loads(integration["parents_json"]))
            if supplied_handoffs != integration_parents:
                raise ValueError("helper handoffs differ from integrated evidence")
            child_ids: list[str] = []
            helper_ids: list[str] = []
            result_hashes: list[str] = []
            for item in helper_results:
                helper = connection.execute(
                    "SELECT * FROM helpers WHERE helper_id=? AND owner_scope=? AND parent_chain_id=?",
                    (str(item["helper_id"]), self.owner_scope, chain_id)).fetchone()
                if helper is None or helper["status"] != "SUCCEEDED":
                    raise ValueError("helper is not successfully settled in this owner scope")
                milestone = connection.execute(
                    "SELECT * FROM helper_milestones WHERE milestone_id=? AND helper_id=? "
                    "AND parent_chain_id=? AND parent_node_id=? AND status='COMMITTED'",
                    (str(item["handoff_ref"]), helper["helper_id"], chain_id,
                     helper["parent_node_id"])).fetchone()
                if milestone is None:
                    raise ValueError("helper handoff does not bind the claimed helper")
                result_value = json.loads(helper["result_json"] or "null")
                result_hash = canonical_hash(result_value)
                if str(item["result_hash"]) != result_hash:
                    raise ValueError("helper result hash differs")
                helper_ids.append(helper["helper_id"])
                child_ids.append(helper["parent_node_id"])
                result_hashes.append(result_hash)
            if len(helper_ids) != len(set(helper_ids)):
                raise ValueError("helper result bindings are duplicated")
            project_requirements = requirements.get("project") if isinstance(requirements, dict) else None
            if project_requirements:
                if not completion.get("diff_evidence") or not completion.get("verification_evidence"):
                    raise ValueError("project completion requires relevant diff and verification evidence")
            elif completion.get("diff_evidence") or completion.get("verification_evidence"):
                raise ValueError("unrelated project evidence cannot complete this Goal")
            prior = connection.execute(
                "SELECT proof_json FROM agent_completion_proofs WHERE deployment_id=? AND owner_scope=? "
                "AND scope='GOAL' AND goal_id=? AND goal_revision=? ORDER BY created_at LIMIT 1",
                (self.runtime.deployment_id, self.owner_scope, goal_id, revision)).fetchone()
        now = datetime.now(timezone.utc)
        proof_values = {
            "proof_id": "", "scope": "GOAL", "goal_id": goal_id,
            "goal_revision": revision, "task_id": f"continuation:{chain_id}",
            "graph_version": int(chain["version"]),
            "criterion_evaluation_refs": tuple(sorted(integration_parents)),
            "settled_node_refs": tuple(sorted(child_ids)), "effect_receipt_refs": (),
            "resource_closure_refs": tuple(sorted(helper_ids)),
            "output_validation_ref": str(integration["milestone_id"]), "delivery_ref": None,
            "authority_snapshot_ref": f"authority:{canonical_hash((self.owner_scope, principal_id))}",
            "budget_snapshot_ref": f"requirements:{requirements_hash}", "created_at": now,
        }
        binding_hash = canonical_hash({
            "goal_id": goal_id, "goal_revision": revision, "task_id": proof_values["task_id"],
            "requirements_hash": requirements_hash, "helper_ids": tuple(sorted(helper_ids)),
            "handoff_refs": tuple(sorted(integration_parents)),
            "result_hashes": tuple(sorted(result_hashes)),
            "integration_hash": canonical_hash({"facts": json.loads(integration["facts_json"]),
                                                 "evidence": json.loads(integration[
                                                     "evidence_json" if "evidence_json" in integration.keys()
                                                     else "verification_facts_json"])}),
            "diff_evidence": completion.get("diff_evidence") or (),
            "verification_evidence": completion.get("verification_evidence") or (),
        })
        proof_values["proof_id"] = f"proof:{binding_hash[:24]}"
        proof_hash = canonical_hash(proof_values)
        proof = CompletionProof(**proof_values, proof_hash=proof_hash)
        if prior is not None:
            existing = json.loads(prior["proof_json"])
            if existing.get("proof_id") != proof.proof_id:
                raise ValueError("Goal already completed by different proof bindings")
            return {"goal_id": goal_id, "goal_revision": revision, "state": "COMPLETED",
                    "proof_id": proof.proof_id, "proof_hash": existing["proof_hash"],
                    "deduplicated": True}
        with self.runtime.transaction() as connection:
            connection.execute(
                "INSERT INTO agent_completion_proofs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (self.runtime.deployment_id, self.owner_scope, proof.proof_id, proof.scope,
                 proof.goal_id, proof.goal_revision, proof.task_id, proof.graph_version,
                 json.dumps({name: (value.isoformat() if isinstance(value, datetime) else value)
                             for name, value in {**proof.preimage(), "proof_hash": proof.proof_hash}.items()},
                            sort_keys=True), proof.proof_hash, proof.created_at.isoformat()))
            changed = connection.execute(
                "UPDATE persistent_goals SET state='COMPLETED',version=version+1,updated_at=? "
                "WHERE deployment_id=? AND owner_scope=? AND goal_id=? AND current_revision=? "
                "AND state!='COMPLETED'",
                (now.isoformat(), self.runtime.deployment_id, self.owner_scope,
                 goal_id, revision)).rowcount
            if changed != 1:
                raise ValueError("Goal completion fence changed")
        return {"goal_id": goal_id, "goal_revision": revision, "state": "COMPLETED",
                "proof_id": proof.proof_id, "proof_hash": proof.proof_hash,
                "deduplicated": False}

    def handle_api(self, *, contract_id: str, owner_scope: str, principal_id: str,
                   path: Mapping[str, str], query: Mapping[str, Any] | None,
                   body: Mapping[str, Any] | None, request_id: str,
                   callback_context: Mapping[str, Any] | None = None,
                   authenticated_principal: Any = None,
                   idempotency_key: str | None = None,
                   typed_exports: Mapping[str, Any]) -> Mapping[str, Any]:
        """Dispatch the closed public surface through the accepted A/B/C exports."""
        if owner_scope != self.owner_scope:
            raise PermissionError("owner scope mismatch")
        if (typed_exports.get("runtime") is not self.runtime_handlers
                or typed_exports.get("runtime_start") is not self.production_runtime.handlers
                or typed_exports.get("artifacts") is not self.artifact_handlers
                or typed_exports.get("interaction") is not self.interaction_handlers):
            raise RuntimeError("typed export binding differs from sealed composition")
        query = query or {}; body = body or {}
        runtime = self.runtime_handlers
        artifacts = self.artifact_handlers
        now = datetime.now(timezone.utc)

        def response(state: str, *, version: int = 0, **identity: str) -> Mapping[str, Any]:
            return {"kind": f"api_{contract_id[4:]}_result", "version": version,
                    "state": state, "correlation_id": request_id, **identity}

        def task_id() -> str:
            return str(path["task_id"])

        def mailbox_item(task: AgentTask) -> TaskMailboxItem:
            client_id = str(body["client_message_id"])
            return TaskMailboxItem(
                mailbox_item_id=f"mailbox-{hashlib.sha256((task.task_id + '|' + client_id).encode()).hexdigest()[:32]}",
                task_id=task.task_id, goal_revision=task.goal_revision,
                task_revision=int(body["expected_task_revision"]),
                activation_epoch=task.activation_epoch, lease_epoch=task.lease_epoch,
                fencing_token=task.fencing_token, queue_sequence=task.mailbox_watermark + 1,
                action=str(body["action"]), mode=str(body["mode"]),
                client_message_id=client_id, observation_id=None,
                participant_scope=None, content_ref=str(body["content_ref"]),
                payload_hash=hashlib.sha256(
                    f"{body['action']}|{body['mode']}|{body['content_ref']}".encode()).hexdigest())

        result: Any
        if contract_id == "API-260":
            if (authenticated_principal is None
                    or getattr(authenticated_principal, "owner_scope", None) != owner_scope
                    or getattr(authenticated_principal, "principal_id", None) != principal_id
                    or callback_context is not None):
                raise PermissionError("API-260 requires the actual authenticated principal")
            if not request_id or request_id == "runtime-generated":
                raise ValueError("API-260 requires a unique request identity")
            start = authenticated_start_command(deployment_id=self.runtime.deployment_id,
                owner_scope=owner_scope, principal_id=principal_id,
                authenticated_principal=authenticated_principal, body=body,
                request_id=request_id, idempotency_key=idempotency_key)
            assert self.production_runtime.handlers is not None
            result = self.production_runtime.handlers.api_260_create_task(start)
            persisted = self.runtime.read_task(result.task_id)
            return response(result.state, version=0 if persisted is None else persisted.version,
                            task_id=result.task_id)
        elif contract_id == "API-261":
            result = runtime.api_261_read_task(task_id())
            native = getattr(runtime.tasks, "native_execution", None)
            public_result = (native.read_public_result(task_id())
                if result is not None and native is not None and native.owns(task_id()) else None)
            return {**response("NOT_FOUND" if result is None else result.state.value,
                            version=0 if result is None else result.version,
                            task_id=task_id()), "result": public_result}
        elif contract_id == "API-262":
            result = runtime.api_262_task_events(
                task_id(), after_cursor=int(query.get("after_cursor", 0)),
                limit=int(query.get("limit", 64)))
            return {**response("OK", version=len(result), task_id=task_id()),
                    **public_events(result, int(query.get("after_cursor", 0)))}
        elif contract_id in {"API-263", "API-290"}:
            task = runtime.api_261_read_task(task_id())
            if task is None:
                return response("NOT_FOUND", task_id=task_id())
            native = getattr(self.runtime, "native_execution", None)
            if self.runtime.native_task_owned(task.task_id):
                if native is None:
                    raise ContractMismatch("native task input owner is not bound")
                result = native.append_input(task.task_id, body, authenticated_principal)
                return {**response(result.status, version=result.queue_sequence, task_id=task_id()),
                        "content_ref": result.content_ref, "queue_sequence": result.queue_sequence}
            if native is not None:
                native.reject_historical_recovery(task.task_id, int(body["expected_task_revision"]))
            if "message" in body:
                raise ContractMismatch("historical task input still requires its original reference producer")
            result = runtime.api_263_append_mailbox(mailbox_item(task))
            return response(result.status, version=result.queue_sequence, task_id=task_id())
        elif contract_id in {"API-264", "API-265", "API-266"}:
            version = int(body["expected_task_revision"])
            operation = {"API-264": runtime.api_264_pause_task,
                         "API-265": runtime.api_265_resume_task,
                         "API-266": runtime.api_266_cancel_task}[contract_id]
            result = operation(task_id(), version)
            return response(result.state.value, version=result.version, task_id=result.task_id)
        elif contract_id == "API-267":
            result = runtime.api_267_work_graph(task_id())
            return {**response("NOT_FOUND" if result is None else "OK", task_id=task_id()),
                    "graph": public_graph(result)}
        elif contract_id == "API-268":
            result = runtime.api_268_completion_proof(task_id())
            proof_ref = runtime.api_268_completion_proof_ref(task_id())
            return {**response("NOT_FOUND" if result is None else "OK", task_id=task_id()),
                    "proof_ref": proof_ref, "proof": public_proof(result)}
        elif contract_id == "API-269":
            identity = f"goal-{uuid.uuid4().hex}"
            result = runtime.api_269_create_goal(PersistentGoal(
                goal_id=identity, revision=0, objective=str(body["objective"]),
                criteria=("complete the requested objective",),
                constraints=(f"mode:{body['mode']}",),
                input_refs=tuple(str(item) for item in body["input_refs"]),
                budget=Budget(), deadline=None,
                capability_ceiling=frozenset((str(body["capability_ceiling_ref"]),)),
                state=GoalState.ACTIVE, policy_refs=(), created_by=principal_id,
                created_at=now, updated_at=now))
            return response(result.state.value, version=result.revision, goal_id=result.goal_id)
        elif contract_id == "API-270":
            goal_id = str(path["goal_id"])
            result = runtime.api_270_read_goal(goal_id)
            return response("NOT_FOUND" if result is None else result.state.value,
                            version=0 if result is None else result.revision, goal_id=goal_id)
        elif contract_id == "API-271":
            goal_id = str(path["goal_id"])
            current = runtime.api_270_read_goal(goal_id)
            if current is None:
                return response("NOT_FOUND", goal_id=goal_id)
            revised = replace(current, revision=int(body["expected_goal_revision"]) + 1,
                              objective=str(body["objective"]),
                              constraints=current.constraints + (str(body["constraints_ref"]),),
                              updated_at=now)
            result = runtime.api_271_revise_goal(int(body["expected_goal_revision"]), revised)
            return response(result.state.value, version=result.revision, goal_id=goal_id)
        elif contract_id == "API-272":
            identity = str(path["input_request_id"])
            result = runtime.api_272_read_input_request(identity)
            return response("NOT_FOUND" if result is None else "OK", input_request_id=identity)
        elif contract_id == "API-273":
            identity = str(path["input_request_id"])
            result = runtime.api_273_answer_input_request(
                identity, {"revision": body["input_request_revision"],
                           "answer_ref": body["answer_ref"], "answer_hash": body["answer_hash"]},
                str(body["answer_hash"]))
            return response(str(result.get("state", "OK")),
                            version=int(result.get("version", 0)), input_request_id=identity)
        elif contract_id == "API-274":
            native = getattr(self.runtime, "native_execution", None)
            if native is not None and native.owns(task_id()):
                from src.domain.agent_runtime import ReconcileUnknownEffectCommand
                command = ReconcileUnknownEffectCommand.from_api(task_id=task_id(),
                    intent_id=str(path["intent_id"]), body=dict(body))
                result = native.reconcile_unknown(command, principal=authenticated_principal,
                    request_id=request_id, idempotency_key=idempotency_key)
            else:
                result = runtime.api_274_reconcile_unknown(
                    task_id=task_id(), intent_id=str(path["intent_id"]), body=dict(body))
            return response(str(result.outcome.value),
                            task_id=task_id(), intent_id=str(path["intent_id"]))
        elif contract_id == "API-275":
            return artifacts.api_275_capabilities(owner_scope=owner_scope, request_id=request_id)
        elif contract_id == "API-276":
            return {**artifacts.api_276_capability(
                owner_scope=owner_scope, capability_id=str(path["capability_id"]),
                version=str(path["version"]), request_id=request_id),
                "capability_id": str(path["capability_id"])}
        elif contract_id == "API-277":
            artifact_id = str(path["artifact_id"])
            signals = tuple(sorted(set(item.strip() for item in
                                    str(body["requested_signal_set"]).split(",") if item.strip())))
            result = artifacts.api_277_inspect(
                owner_scope=owner_scope, artifact_id=artifact_id,
                command=InspectionCommand(int(body["artifact_revision"]),
                                          str(body["artifact_hash"]), signals,
                                          str(body["inspection_budget_ref"])),
                request_id=request_id, inspection_id=f"inspection-{uuid.uuid4().hex}",
                byte_limit=4 * 1024 * 1024, now=now, deadline=now + timedelta(seconds=60))
            return {**result, "artifact_id": artifact_id}
        elif contract_id == "API-278":
            artifact_id = str(path["artifact_id"])
            with self.artifact_workflow as tx:
                inspection = tx.inspection(str(body["inspection_id"]), owner_scope=owner_scope)
            if inspection is None:
                raise LookupError("inspection not found")
            result = artifacts.api_278_propose(
                owner_scope=owner_scope, artifact_id=artifact_id,
                artifact_hash=inspection.artifact_ref.content_hash.removeprefix("sha256:"),
                command=ProposalCommand(int(body["artifact_revision"]),
                                        str(body["inspection_id"]), str(body["goal_ref"]),
                                        str(body["constraints_ref"])),
                request_id=request_id, proposal_id=f"proposal-{uuid.uuid4().hex}",
                cost_ceiling=10_000, deadline=now + timedelta(minutes=5))
            return {**result, "artifact_id": artifact_id}
        elif contract_id == "API-279":
            proposal_id = str(path["proposal_id"])
            result = artifacts.api_279_authorize(
                owner_scope=owner_scope, proposal_id=proposal_id, principal_id=principal_id,
                command=AuthorizationCommand(int(body["proposal_revision"]),
                                             str(body["proposal_hash"]),
                                             str(body["policy_context_ref"])),
                request_id=request_id, now=now)
            return {**result, "proposal_id": proposal_id}
        elif contract_id == "API-280":
            authorization_id = str(path["authorization_id"])
            result = artifacts.api_280_execute(
                owner_scope=owner_scope, authorization_id=authorization_id,
                command=ExecutionCommand(int(body["authorization_revision"]),
                                         str(body["authorization_hash"]),
                                         str(body["resource_ceiling_ref"])),
                request_id=request_id, execution_id=f"execution-{uuid.uuid4().hex}",
                consumer_id=principal_id, now=now)
            return {**result, "authorization_id": authorization_id}
        elif contract_id == "API-281":
            from src.adapters.http.artifact_readback import public_artifact_result
            with self.artifact_workflow as tx:
                result = tx.execution(str(path["execution_id"]), owner_scope=owner_scope)
            return public_artifact_result({**response("NOT_FOUND" if result is None else result.state.value,
                version=0 if result is None else result.progress_sequence, execution_id=str(path["execution_id"])),
                "result_refs": [] if result is None else [ref.canonical_value() for ref in result.result_refs],
                "terminal_reason": None if result is None else result.terminal_reason})
        elif contract_id == "API-282":
            callback = callback_context or {}
            expected_callback = {
                "deployment_id": self.runtime.deployment_id,
                "owner_scope": owner_scope,
                "channel_kind": str(path["channel_kind"]),
                "endpoint_id": str(path["endpoint_id"]),
            }
            if any(str(callback.get(key, "")) != str(value)
                   for key, value in expected_callback.items()):
                raise PermissionError("callback endpoint or owner binding mismatch")
            authenticated_hash = str(callback.get("payload_hash") or "")
            if not re.fullmatch(r"[A-Fa-f0-9]{64}", authenticated_hash):
                raise PermissionError("authenticated callback payload hash is unavailable")
            server_raw_ref = str(callback.get("raw_ref") or "")
            if not server_raw_ref:
                raise PermissionError("server callback raw reference is unavailable")
            resolved=self.production_interaction.endpoints.resolve_pinned(str(path["channel_kind"]),str(path["endpoint_id"]))
            if resolved is None:raise PermissionError("pinned callback endpoint unavailable")
            encoded=str(callback.get("provider_payload_base64") or base64.b64encode(json.dumps(dict(body),sort_keys=True,separators=(",",":")).encode()).decode())
            envelope=ProviderCallbackEnvelope(encoded,str(callback.get("provider_content_type") or "application/json"),authenticated_hash.lower())
            authentication=CallbackAuthenticationContext(str(callback.get("authentication_id") or "callback:"+request_id),self.runtime.deployment_id,owner_scope,str(path["channel_kind"]),str(path["endpoint_id"]),str(callback.get("key_id") or "callback-key"),str(callback.get("nonce_hash") or "0"*64),str(callback.get("request_hash") or authenticated_hash).lower())
            try:
                return self.production_interaction.coordinator.api_282_observe(
                    command=RawCallbackCommand(resolved[0], envelope, authentication, request_id))
            except (ValueError, KeyError, TypeError) as exc:
                from backend.domain import DomainFault
                raise DomainFault(422, "VALIDATION_ERROR", "validation", "Callback observation binding is invalid") from exc
        elif contract_id == "API-283":
            selector = ConversationSelector(str(path["channel_kind"]), str(path["endpoint_id"]),
                                            ConversationKind(str(path["conversation_kind"])),
                                            str(path["conversation_id"]))
            result = self.observations.list_conversation(selector, int(query.get("limit", 100)))
            return response("OK", version=len(result), channel_kind=selector.channel_kind,
                            endpoint_id=selector.endpoint_id,
                            conversation_kind=selector.conversation_kind.value,
                            conversation_id=selector.conversation_id)
        elif contract_id == "API-284":
            selector = ConversationSelector(str(path["channel_kind"]), str(path["endpoint_id"]),
                                            ConversationKind(str(path["conversation_kind"])),
                                            str(path["conversation_id"]))
            result = self.policies.get(selector)
            return response("NOT_FOUND" if result is None else "OK",
                            version=0 if result is None else result.version,
                            channel_kind=selector.channel_kind, endpoint_id=selector.endpoint_id,
                            conversation_kind=selector.conversation_kind.value,
                            conversation_id=selector.conversation_id)
        elif contract_id == "API-285":
            selector = ConversationSelector(str(path["channel_kind"]), str(path["endpoint_id"]),
                                            ConversationKind(str(path["conversation_kind"])),
                                            str(path["conversation_id"]))
            return self.production_interaction.coordinator.api_285_update_policy(
                selector=selector, expected_policy_version=int(body["expected_policy_version"]),
                policy_input=dict(body["policy"]), correlation_id=request_id)
        elif contract_id == "API-286":
            selector = ConversationSelector(str(path["channel_kind"]), str(path["endpoint_id"]),
                                            ConversationKind(str(path["conversation_kind"])),
                                            str(path["conversation_id"]))
            from backend.domain import DomainFault
            current = self.production_interaction.policy_owner.read(selector)
            if current is None:
                raise DomainFault(404, "NOT_FOUND", "not_found", "Patrol policy is unavailable")
            if current.version != int(body["policy_version"]):
                raise DomainFault(409, "VERSION_CONFLICT", "concurrency", "Patrol policy version is stale")
            allowed, reason = current.patrol_gate()
            if not allowed:
                raise DomainFault(422, "POLICY_DENIED", "policy", "Patrol preview gate denied: " + reason)
            window_ref = str(body["candidate_window_ref"])
            explicit = (tuple(item for item in window_ref.removeprefix("observations:").split(",") if item)
                        if window_ref.startswith("observations:") else ())
            connection = self.observations.connect()
            try:
                if explicit:
                    placeholders = ",".join("?" for _ in explicit)
                    rows = connection.execute(
                        f"SELECT observation_id FROM channel_observations WHERE deployment_id=? "
                        f"AND owner_scope=? AND channel_kind=? AND endpoint_id=? AND conversation_kind=? "
                        f"AND conversation_id=? AND observation_id IN ({placeholders}) ORDER BY occurred_at,observation_id",
                        (self.runtime.deployment_id, owner_scope, selector.channel_kind,
                         selector.endpoint_id, selector.conversation_kind.value,
                         selector.conversation_id, *explicit)).fetchall()
                elif window_ref == f"conversation:{selector.conversation_id}:latest":
                    recent = connection.execute(
                        "SELECT observation_id FROM channel_observations WHERE deployment_id=? "
                        "AND owner_scope=? AND channel_kind=? AND endpoint_id=? AND conversation_kind=? "
                        "AND conversation_id=? AND is_self=0 ORDER BY occurred_at DESC,observation_id DESC LIMIT 32",
                        (self.runtime.deployment_id, owner_scope, selector.channel_kind,
                         selector.endpoint_id, selector.conversation_kind.value,
                         selector.conversation_id)).fetchall()
                    rows = tuple(reversed(recent))
                else:
                    rows = connection.execute(
                        "SELECT observation_id FROM channel_observations WHERE deployment_id=? "
                        "AND owner_scope=? AND channel_kind=? AND endpoint_id=? AND conversation_kind=? "
                        "AND conversation_id=? AND raw_ref=? ORDER BY occurred_at,observation_id",
                        (self.runtime.deployment_id, owner_scope, selector.channel_kind,
                         selector.endpoint_id, selector.conversation_kind.value,
                         selector.conversation_id, window_ref)).fetchall()
            finally:
                connection.close()
            candidates = tuple(str(row[0]) for row in rows)
            if not candidates or (explicit and set(candidates) != set(explicit)):
                raise LookupError("candidate observation window is unavailable")
            window = ObservationWindow(window_ref, selector, candidates)
            claim_port = self.interaction_handlers.service.patrol_claims
            epoch = claim_port.next_epoch(window) if callable(getattr(claim_port, "next_epoch", None)) else 1
            return self.production_interaction.coordinator.api_286_preview(
                window=window, policy_version=current.version,
                claim_id=f"claim-{uuid.uuid4().hex}", claim_epoch=epoch,
                lease_expires_at=now + timedelta(seconds=30), correlation_id=request_id)
        elif contract_id in {"API-287", "API-288"}:
            selector = ConversationSelector(str(path["channel_kind"]), str(path["endpoint_id"]),
                                            ConversationKind(str(path["conversation_kind"])),
                                            str(path["conversation_id"]))
            current = self.production_interaction.policy_owner.set_patrol_enabled(
                selector, expected_version=int(body["expected_policy_version"]),
                enabled=contract_id == "API-287", definition_ref=body.get("task_definition_ref"))
            state = "ENABLED" if contract_id == "API-287" else "DISABLED"
            return response(state, version=current.version, channel_kind=selector.channel_kind,
                            endpoint_id=selector.endpoint_id,
                            conversation_kind=selector.conversation_kind.value,
                            conversation_id=selector.conversation_id)
        elif contract_id == "API-289":
            result = self.runtime.read_after(task_id(), int(query.get("after", 0)),
                                             int(query.get("limit", 64)))
            return response("OK", version=len(result), task_id=task_id())
        elif contract_id == "API-291":
            result = self.runtime.project_task_progress(
                task_id(), int(query.get("after_cursor", query.get("after", 0))),
                                                        int(query.get("limit", 64)))
            return {**response("OK", version=len(result), task_id=task_id()),
                    **public_events(result, int(query.get("after_cursor", query.get("after", 0))))}
        elif contract_id == "API-292":
            identity = str(path["delivery_intent_id"])
            result = self.deliveries.get_intent(identity)
            if result is not None and (result.selector.endpoint_id != str(path["endpoint_id"])
                    or result.selector.channel_kind != str(path["channel_kind"])):
                result = None
            return response("NOT_FOUND" if result is None else result.status.value,
                            version=0 if result is None else result.version,
                            channel_kind=str(path["channel_kind"]), endpoint_id=str(path["endpoint_id"]),
                            delivery_intent_id=identity)
        elif contract_id == "API-293":
            intent_id = str(path["delivery_intent_id"])
            from backend.domain import DomainFault
            try:
                result = self.deliveries.cancel_intent(intent_id,
                    expected_version=int(body["expected_delivery_version"]),
                    endpoint_id=str(path["endpoint_id"]), channel_kind=str(path["channel_kind"]))
            except ValueError as exc:
                conflict = 'version conflict' in str(exc)
                raise DomainFault(409 if conflict else 422,
                    'VERSION_CONFLICT' if conflict else 'POLICY_DENIED',
                    'concurrency' if conflict else 'policy', str(exc)) from None
            if result is None:
                return response("NOT_FOUND", channel_kind=str(path["channel_kind"]),
                                endpoint_id=str(path["endpoint_id"]), delivery_intent_id=intent_id)
            return response(result.status.value, version=result.version,
                            channel_kind=str(path["channel_kind"]), endpoint_id=str(path["endpoint_id"]),
                            delivery_intent_id=intent_id)
        elif contract_id == "API-294":
            result = self.health.read_health()
            return response("DEGRADED" if result.slo_misses else "READY",
                            version=len(result.spans))
        raise RuntimeError("V5 contract is not bound")


class SQLiteV5RuntimeRouter:
    """Owner-scope router; one exact bundle is cached per isolated scope."""

    def __init__(self, database_path: Path, *, deployment_id: str, **dependencies: Any) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id
        self.dependencies = dependencies
        self.artifact_owner_discovery = SQLiteArtifactOwnerDiscovery(
            database_path, deployment_id=deployment_id)
        self.interaction_work_discovery = SQLiteInteractionWorkDiscovery(
            database_path, deployment_id=deployment_id)
        self._bundles: dict[str, SQLiteV5Bundle] = {}
        self._artifact_workers: dict[str, SQLiteArtifactWorkerBundle] = {}
        self._lock = threading.RLock()
        self._native_execution_binding = None
        self._native_interaction_binding = None

    def bind_native_execution(self, native_runtime, local_port):
        """Bind all entry scopes to the existing native operation owner."""
        from .native_execution import bind_native_execution
        with self._lock:
            self._native_execution_binding = (native_runtime, local_port)
            native_runtime.store.native_runtime_router = self
            from backend.native_resource_metering import install_metering
            install_metering(native_runtime, self)
            native_runtime.web_task_entry_resolver = lambda scope: self.for_scope(scope).runtime.native_execution
            native_runtime.execution_policy_resolver = lambda scope, task_id: self.for_scope(scope).runtime.native_execution
            native_runtime.store.native_outcome_resolver = lambda scope, task_id: self.for_scope(scope).runtime.native_execution.outcomes
            native_runtime.store.native_input_validation = lambda connection, scope, task_id: self.for_scope(scope).runtime.native_execution.validate_inputs(
                task_id,connection=connection)
            native_runtime.store.native_contract_revision = lambda connection, **payload: self.for_scope(
                payload['owner_scope']).runtime.native_execution.revise_contract(connection, **payload)
            for bundle in self._bundles.values():
                bind_native_execution(bundle, native_runtime, local_port)

    def bind_native_interaction(self, surfaces):
        """Route authenticated observations through the existing QQ ingress/input owner."""
        from .native_interaction import bind_native_interaction
        with self._lock:
            self._native_interaction_binding = surfaces
            from .native_patrol import NativePatrolBridge
            bridge = NativePatrolBridge(self, surfaces)
            surfaces.native_patrol_bridge = bridge
            surfaces.runtime.conversation_draft_policy_resolver = bridge.policy_for
            surfaces.store.preparation_context_source_proof = bridge.preparation_proof
            for bundle in self._bundles.values():
                bind_native_interaction(bundle, surfaces)

    def _artifact_worker_for_scope(self, owner_scope: str) -> SQLiteArtifactWorkerBundle:
        """Build the B worker without touching unfinished A3/C3 compositions."""
        with self._lock:
            cached = self._artifact_workers.get(owner_scope)
            if cached is not None:
                return cached
            arguments = {"deployment_id": self.deployment_id, "owner_scope": owner_scope}
            workflow = SQLiteArtifactWorkflowUnitOfWork(self.database_path, **arguments)
            registry = self.dependencies.get("capability_registry") or InMemoryCapabilityRegistry(
                document_content_plugins(self.database_path, owner_scope, self.dependencies.get('model_ocr')))
            unavailable = _UnavailablePort()
            execution = ArtifactExecutionService(
                uow=workflow,
                content=self.dependencies.get("artifact_content") or unavailable,
                catalog=registry.catalog, plugins=registry,
                resources=self.dependencies.get("artifact_resources") or unavailable)
            worker_id = f"artifact-worker:{self.deployment_id}:{owner_scope}"
            if len(worker_id) > 200:
                material = json.dumps((self.deployment_id, owner_scope), ensure_ascii=False,
                                      separators=(",", ":"))
                worker_id = "artifact-worker:sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()
            worker = build_sqlite_artifact_worker_bundle(
                self.database_path, **arguments,
                worker_id=worker_id,
                execution=execution, repository=workflow,
                policy=self.dependencies.get("artifact_policy") or unavailable)
            self._artifact_workers[owner_scope] = worker
            return worker

    def for_scope(self, owner_scope: str) -> SQLiteV5Bundle:
        with self._lock:
            bundle = self._bundles.get(owner_scope)
            if bundle is None:
                dependencies = dict(self.dependencies)
                support_factory = dependencies.pop("runtime_support_factory", None)
                if support_factory is not None:
                    dependencies["runtime_support"] = support_factory(owner_scope)
                patrol_claim_factory = dependencies.pop("patrol_claim_factory", None)
                if patrol_claim_factory is not None:
                    dependencies["patrol_claims"] = patrol_claim_factory(owner_scope)
                bundle = build_v5_sqlite_bundle(
                    self.database_path, deployment_id=self.deployment_id,
                    owner_scope=owner_scope, **dependencies)
                if self._native_execution_binding is not None:
                    from .native_execution import bind_native_execution
                    bind_native_execution(bundle, *self._native_execution_binding)
                if self._native_interaction_binding is not None:
                    from .native_interaction import bind_native_interaction
                    bind_native_interaction(bundle, self._native_interaction_binding)
                self._bundles[owner_scope] = bundle
            return bundle

    def readiness(self) -> Mapping[str, Any]:
        migration_ready = SQLiteMigrationRunner(self.database_path).readiness()
        scopes = tuple(bundle.readiness() for bundle in self._bundles.values())
        bundles_ready = all(item.get("ready") is True for item in scopes)
        return {"ready": migration_ready and bundles_ready,
                "schema_version": CURRENT_SCHEMA_VERSION,
                "migration_ready": migration_ready, "owner_scope_router": True,
                "interaction_work_discovery": True,
                "active_owner_scopes": len(self._bundles), "real_provider_effect_count": 0}

    def handle_api(self, *, owner_scope: str, typed_exports: Mapping[str, Any],
                   **arguments: Any) -> Mapping[str, Any]:
        bundle = self.for_scope(owner_scope)
        return bundle.handle_api(owner_scope=owner_scope,
                                 typed_exports={"runtime": bundle.runtime_handlers,
                                                "runtime_start": bundle.production_runtime.handlers,
                                                "artifacts": bundle.artifact_handlers,
                                                "interaction": bundle.interaction_handlers},
                                 **arguments)

    def artifact_scheduler_tick(self, *, now: datetime | None = None,
                                stop_event=None) -> tuple[Mapping[str, Any], ...]:
        """Discover durable eligible owners, then run one bounded tick per scope."""
        observed = now or datetime.now(timezone.utc)
        results = []
        if stop_event is not None and stop_event.is_set():
            return ()
        for owner_scope in self.artifact_owner_discovery.eligible_owner_scopes(now=observed):
            if stop_event is not None and stop_event.is_set():
                break
            worker = self._artifact_worker_for_scope(owner_scope)
            if worker.readiness().get("ready") is True:
                results.append(json_value(worker.scheduler.tick(now=observed)))
        return tuple(results)

    def interaction_scheduler_tick(self, *, now: datetime | None = None,
                                   patrol_limit: int = 16,
                                   feedback_limit: int = 32, stop_event=None) -> Mapping[str, Any]:
        """Consume durable C3 work without creating a provider attempt or receipt."""
        observed = now or datetime.now(timezone.utc)
        result: dict[str, Any] = {
            "patrol_claimed": 0, "patrol_silent": 0,
            "patrol_awaiting_message": 0, "patrol_authorized": 0, "feedback_decisions": 0,
            "feedback_authorized": 0, "failures": [],
            "provider_effect_count": 0,
        }
        result["patrol_recovered"] = 0
        if stop_event is not None and stop_event.is_set():
            return result
        if self._native_interaction_binding is not None:
            for owner_scope in self.interaction_work_discovery.native_patrol_pending_scopes(
                    limit=patrol_limit,instance_nonce=self._native_interaction_binding.store.instance_nonce):
                if stop_event is not None and stop_event.is_set():
                    return result
                try:
                    composer = self.for_scope(owner_scope).production_interaction.native_patrol_composer
                    result["patrol_recovered"] += composer.recover_pending(limit=patrol_limit, stop_event=stop_event)
                except Exception as exc:
                    result["failures"].append({"kind":"patrol_recovery","owner_scope":owner_scope,
                                               "error":type(exc).__name__})
        for owner_scope, selector in self.interaction_work_discovery.patrol_selectors(
                limit=patrol_limit):
            if stop_event is not None and stop_event.is_set():
                return result
            try:
                interaction = self.for_scope(owner_scope).production_interaction
                epoch = interaction.patrol_candidate_consumer.next_epoch(selector)
                consumed = interaction.patrol_scheduler.consume(
                    selector, limit=patrol_limit, claim_epoch=epoch,
                    lease_expires_at=observed + timedelta(seconds=30), now=observed)
                if consumed is None:
                    continue
                claim, decision = consumed
                result["patrol_claimed"] += 1
                if decision.action == "SILENT":
                    result["patrol_silent"] += 1
                else:
                    composer = getattr(interaction, "native_patrol_composer", None)
                    if composer is None:
                        result["patrol_awaiting_message"] += 1
                    else:
                        intent = composer.authorize_and_materialize(claim, decision, now=observed)
                        if intent is not None:
                            result["patrol_authorized"] += 1
            except Exception as exc:
                result["failures"].append({
                    "kind": "patrol", "owner_scope": owner_scope,
                    "selector": selector.conversation_id,
                    "error": type(exc).__name__})
        for item in self.interaction_work_discovery.feedback_items(limit=feedback_limit):
            if stop_event is not None and stop_event.is_set():
                return result
            try:
                interaction = self.for_scope(item.owner_scope).production_interaction
                _, intent = interaction.feedback_scheduler.consume(
                    fact=item.fact, selector=item.selector,
                    recipient_id=item.recipient_id, owner_scope=item.owner_scope,
                    now=observed)
                result["feedback_decisions"] += 1
                if intent is not None:
                    if intent.status is not DeliveryStatus.AUTHORIZED:
                        raise RuntimeError("feedback scheduler returned non-authorized intent")
                    result["feedback_authorized"] += 1
            except Exception as exc:
                result["failures"].append({
                    "kind": "feedback", "owner_scope": item.owner_scope,
                    "task_id": item.fact.task_id,
                    "error": type(exc).__name__})
        return result

    def satisfy_continuation(self, owner_scope: str, claim: Any) -> AgentTask:
        """Explicit wake entry point; no polling or provider effect is hidden here."""
        bundle = self.for_scope(owner_scope)
        scheduler = bundle.production_runtime.scheduler
        if scheduler is None:
            raise RuntimeError("production continuation scheduler is not ready")
        return scheduler.satisfy_and_claim(claim)


def build_v5_sqlite_bundle(database_path: Path, *, deployment_id: str,
                           owner_scope: str, artifact_content: Any = None,
                           artifact_policy: Any = None, artifact_resources: Any = None,
                           inspection_budgets: Any = None,
                           artifact_resolver: Any = None, goal_resolver: Any = None,
                           capability_registry: Any = None,
                           runtime_support: Any = None,
                           patrol_claims: Any = None,
                           patrol_decisions: Any = None,
                           message_composer: Any = None,
                           model: Any = None, model_ocr: Any = None, dispatcher: Any = None,
                           control: Any = None, output_validation: Any = None,
                           principal_resolver: Any = None,
                           helper_runner: Any = None) -> SQLiteV5Bundle:
    arguments = {"deployment_id": deployment_id, "owner_scope": owner_scope}
    runtime = SQLiteAgentRuntimeStore(database_path, **arguments)
    artifact_workflow = SQLiteArtifactWorkflowUnitOfWork(database_path, **arguments)
    observations = SQLiteObservationJournal(database_path, **arguments)
    policies = SQLiteInteractionPolicyStore(database_path, **arguments)
    deliveries = SQLiteDeliveryStore(database_path, **arguments)
    health = SQLiteInteractionHealth(database_path, **arguments)
    handoff = SQLiteInteractionMailboxHandoff(database_path, **arguments)
    unavailable = _UnavailablePort()
    support = runtime_support or unavailable
    resolver = principal_resolver or unavailable
    helper = helper_runner or unavailable
    runtime_handlers = RuntimeApiHandlers(
        tasks=runtime, goals=runtime, mailbox=runtime, continuation=runtime,
        graph=support, effects=support, human_input=support, progress=runtime)
    registry = capability_registry or InMemoryCapabilityRegistry(document_content_plugins(database_path, owner_scope, model_ocr))
    content = artifact_content or unavailable
    artifact_handlers = CapabilityArtifactApiHandlers(
        catalog=registry.catalog,
        inspection=ArtifactInspectionService(content=content, plugins=registry),
        planner=TransformationPlannerService(registry.catalog),
        authorization=ArtifactAuthorizationService(artifact_policy or unavailable),
        execution=ArtifactExecutionService(
            uow=artifact_workflow, content=content, catalog=registry.catalog,
            plugins=registry, resources=artifact_resources or unavailable),
        inspection_budgets=inspection_budgets or unavailable,
        uow=artifact_workflow, artifact_resolver=artifact_resolver or unavailable,
        goal_resolver=goal_resolver or unavailable)
    production_runtime = build_production_runtime_composition(
        database_path, deployment_id=deployment_id, owner_scope=owner_scope,
        runtime=runtime, model=model or unavailable, dispatcher=dispatcher or unavailable,
        control=control or unavailable, output_validation=output_validation or unavailable,
        principal_resolver=resolver, helper_runner=helper)
    artifact_worker = build_sqlite_artifact_worker_bundle(
        database_path, deployment_id=deployment_id, owner_scope=owner_scope,
        worker_id=f"artifact-worker:{deployment_id}:{owner_scope}",
        execution=artifact_handlers._execution, repository=artifact_workflow,
        policy=artifact_policy or unavailable)
    interaction_handlers = ChannelInteractionApiHandlers(ChannelInteractionService(
        journal=observations, policy_port=DeterministicInteractionPolicy(),
        patrol_claims=patrol_claims, patrol_decisions=patrol_decisions,
        mailbox=handoff, feedback=DeterministicFeedbackCoordinator(),
        delivery=deliveries, health=health))

    def start_from_observation(observation: NormalizedObservation,
                               projections: tuple[Any, ...]) -> Mapping[str, Any]:
        handlers = production_runtime.handlers
        if handlers is None:
            raise RuntimeError("production agent runtime is not ready")
        identity = f"task-{hashlib.sha256(observation.observation_id.encode()).hexdigest()[:32]}"
        now = datetime.now(timezone.utc)
        task = AgentTask(
            task_id=identity, deployment_id=deployment_id, owner_scope=owner_scope,
            goal_id=None, goal_revision=0, task_kind=RuntimeMode.DIRECT.value,
            state=TaskState.ACCEPTED, version=0, activation_epoch=0, lease_epoch=0,
            fencing_token=0, mailbox_watermark=0, budget=Budget(),
            deadline=None, capability_ceiling=frozenset())
        turn = DialogueTurn(
            turn_id=f"turn-{identity}", conversation_id=observation.selector.conversation_id,
            participant_id=observation.participant_id,
            channel=observation.selector.channel_kind,
            message_ref=observation.raw_ref,
            attachment_refs=tuple(item.content_ref for item in projections),
            client_message_id=observation.provider_message_id,
            correlation_id=observation.observation_id, accepted_at=now, task_id=identity)
        result = handlers.api_260_create_task(StartAgentRuntimeCommand(
            dialogue_turn=turn, task=task, mode=RuntimeMode.DIRECT))
        persisted = runtime.read_task(identity)
        return {"task_id": identity, "state": result.state,
                "version": 0 if persisted is None else persisted.version}

    production_interaction = build_production_interaction_composition(
        database_path, deployment_id=deployment_id, owner_scope=owner_scope,
        runtime=runtime, observations=observations, policies=policies,
        deliveries=deliveries, patrol_claims=patrol_claims,
        patrol_decisions=patrol_decisions,
        message_composer=message_composer or unavailable,
        control=control or unavailable, principal_resolver=resolver,
        model=model or unavailable,
        start_from_observation=start_from_observation)
    return SQLiteV5Bundle(
        runtime=runtime, artifact_workflow=artifact_workflow, observations=observations,
        policies=policies, deliveries=deliveries, health=health, mailbox_handoff=handoff,
        runtime_handlers=runtime_handlers, production_runtime=production_runtime,
        artifact_handlers=artifact_handlers, artifact_worker_bundle=artifact_worker,
        interaction_handlers=interaction_handlers,
        production_interaction=production_interaction,
        owner_scope=owner_scope)


def build_v5_sqlite_router(database_path: Path, *, deployment_id: str,
                           **dependencies: Any) -> SQLiteV5RuntimeRouter:
    return SQLiteV5RuntimeRouter(database_path, deployment_id=deployment_id,
                                 **dependencies)


class _UnavailablePort:
    """Explicit fail-closed placeholder for capabilities supplied by shared composition."""

    def __getattr__(self, name: str) -> Any:
        def unavailable(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError(f"shared composition has not bound {name}")
        return unavailable

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("shared composition has not bound this resolver")
