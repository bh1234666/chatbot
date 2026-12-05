"""Bindings from the existing product artifact/resource owners to V5-B ports."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable

from src.adapters.sqlite.artifact_derivation import (
    DerivedArtifactWrite, artifact_ref, find_derivation,
)

from src.domain.artifacts import (
    ArtifactRef, AuthorizationDecision, AuthorizationState,
    CapabilityTransformationPlanProposal, GoalSpec, TransformationStep,
)
from src.domain.agent_runtime import (
    EffectOutcome, ReconcileUnknownEffectCommand, ToolObservation,
)
from src.domain.interaction import (
    NormalizedObservation, ObservationClaim, ObservationWindow, ReplyMentionDecision,
    ConversationSelector, ConversationKind, DeliveryStatus, InteractionValidationError,
    PatrolClaimUnavailable,
)


class SQLiteArtifactContent:
    def __init__(self, database_path: Path, blob_root: Path,
                 principal_factory: Callable[[str, str], Any], control: Any) -> None:
        self.database_path = database_path
        self.blob_root = blob_root
        self.principal_factory = principal_factory
        self.control = control

    def _row(self, artifact: ArtifactRef) -> sqlite3.Row:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute('BEGIN')
            row = connection.execute(
                "SELECT * FROM artifacts WHERE artifact_id=? AND owner_scope=? AND version=? "
                "AND status='COMMITTED'", (artifact.artifact_id, artifact.owner_scope,
                                            artifact.revision)).fetchone()
            if row is not None:
                from src.adapters.sqlite.artifact_derivation import artifact_content_visible
                if not artifact_content_visible(connection, self.control.store.deployment_id,
                        artifact.owner_scope, artifact.artifact_id, content_hash=artifact.content_hash,
                        byte_count=artifact.size_bytes):
                    row = None
        finally:
            connection.close()
        if row is None or f"sha256:{row['blob_hash']}" != artifact.content_hash:
            raise LookupError("immutable artifact revision is unavailable")
        return row

    def read_immutable(self, artifact: ArtifactRef, *, byte_limit: int,
                       deadline: datetime) -> bytes:
        if datetime.now(timezone.utc) >= deadline or byte_limit <= 0:
            raise TimeoutError("artifact read deadline or byte bound is invalid")
        row = self._row(artifact)
        if int(row["size"]) > byte_limit:
            raise ValueError("artifact exceeds the authorized inspection bound")
        content = (self.blob_root / row["blob_hash"][:2] / row["blob_hash"]).read_bytes()
        if hashlib.sha256(content).hexdigest() != row["blob_hash"]:
            raise RuntimeError("artifact blob hash mismatch")
        return content

    def put_derived(self, *, owner_scope: str, parents: tuple[ArtifactRef, ...],
                    content: bytes, media_claims: tuple[str, ...],
                    labels: tuple[tuple[str, str], ...], expected_hash: str) -> ArtifactRef:
        digest = hashlib.sha256(content).hexdigest()
        if expected_hash not in {digest, f"sha256:{digest}"}:
            raise ValueError("derived artifact hash mismatch")
        parent_ref = None if not parents else f"artifact:{parents[0].artifact_id}@{parents[0].revision}"
        intent_id = dict(labels).get('transform_intent')
        resource_owner = ControlResourceLease(self.control, self.principal_factory)
        def binding(connection):
            row = connection.execute('SELECT execution_id FROM artifact_transform_intents '
                'WHERE deployment_id=? AND owner_scope=? AND intent_id=?',
                (self.control.store.deployment_id, owner_scope, intent_id)).fetchone()
            if row is None:
                raise PermissionError('derived output has no original execution intent')
            return resource_owner.execution_binding(connection, execution_id=row['execution_id'],
                owner_scope=owner_scope, deadline=datetime.max.replace(tzinfo=timezone.utc))
        with self.control.store.connect() as connection:
            admitted = binding(connection)
        result = self.control.put_artifact(
            admitted['principal'], content,
            f"derived-{digest[:16]}.bin", media_claims[0] if media_claims else
            "application/octet-stream", parent_ref=parent_ref,
            transform="v5-capability-workflow", producer="v5-capability-workflow",
            derived_write=DerivedArtifactWrite(owner_scope, parents, media_claims, labels,
                                               "sha256:" + digest, authority_guard=lambda connection: binding(connection)))
        artifact_id = str(result["artifact_ref"]).removeprefix("artifact:")
        return SQLiteArtifactResolver(self.database_path)(artifact_id, int(result["version"]),
                                                          digest, owner_scope)


    def find_derived_by_intent(self, *, owner_scope: str, intent_id: str) -> ArtifactRef | None:
        with self.control.store.connect() as connection:
            derived = find_derivation(connection, self.control.store.deployment_id,
                                      owner_scope, intent_id=intent_id)
        if derived is not None:
            self.read_immutable(derived, byte_limit=max(1, derived.size_bytes or 0),
                                deadline=datetime.now(timezone.utc) + timedelta(seconds=30))
        return derived


class SQLiteArtifactResolver:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    def __call__(self, artifact_id: str, revision: int, artifact_hash: str,
                 owner_scope: str) -> ArtifactRef:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT * FROM artifacts WHERE artifact_id=? AND owner_scope=? AND version=? "
                "AND status='COMMITTED'", (artifact_id, owner_scope, revision)).fetchone()
            binding = connection.execute(
                "SELECT ref_json FROM artifact_derivations WHERE artifact_id=? AND owner_scope=?",
                (artifact_id, owner_scope)).fetchone()
        finally:
            connection.close()
        supplied = artifact_hash.removeprefix("sha256:").lower()
        if row is None or str(row["blob_hash"]).lower() != supplied:
            raise LookupError("artifact identity, revision or hash differs")
        if binding is not None:
            derived = artifact_ref(json.loads(binding["ref_json"]))
            if (derived.artifact_id != artifact_id or derived.owner_scope != owner_scope
                    or derived.revision != revision or derived.content_hash != "sha256:" + supplied
                    or derived.size_bytes != int(row["size"])):
                raise LookupError("derived artifact binding differs from Artifact owner")
            return derived
        return ArtifactRef(artifact_id=artifact_id, revision=revision,
                           content_hash=f"sha256:{row['blob_hash']}",
                           media_claims=(str(row["media_type"]),), owner_scope=owner_scope,
                           size_bytes=int(row["size"]), labels=(("display_name", str(row["display_name"])),))


class SQLiteGoalSpecResolver:
    """Resolve opaque refs from owner-scoped persisted goal/memory state."""
    def __init__(self, database_path: Path, deployment_id: str) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id

    def __call__(self, goal_ref: str, constraints_ref: str, owner_scope: str) -> GoalSpec:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        try:
            goal = connection.execute(
                "SELECT r.constraints_json FROM persistent_goals g "
                "JOIN persistent_goal_revisions r ON r.deployment_id=g.deployment_id "
                "AND r.owner_scope=g.owner_scope AND r.goal_id=g.goal_id "
                "AND r.revision=g.current_revision WHERE g.deployment_id=? AND g.owner_scope=? "
                "AND g.goal_id=?", (self.deployment_id, owner_scope,
                                    goal_ref.removeprefix("goal:"))).fetchone()
            memory = connection.execute(
                "SELECT payload_json FROM memories WHERE owner_scope=? AND memory_id=? AND status='COMMITTED'",
                (owner_scope, constraints_ref.removeprefix("memory:"))).fetchone()
        finally:
            connection.close()
        if goal is None or memory is None:
            raise LookupError("owned goal and committed constraints are required")
        values: dict[str, Any] = {}
        if memory is not None:
            candidate = json.loads(memory[0])
            if type(candidate) is dict:
                values.update(candidate)
        if goal is not None:
            constraints = json.loads(goal[0])
            for item in constraints if type(constraints) is list else ():
                if type(item) is str and item.startswith("effects:"):
                    values.setdefault("desired_effects", item.removeprefix("effects:").split(","))
        effects = tuple(sorted(set(str(item) for item in values.get("desired_effects", ("safe_preview",)) if item)))
        floor = values.get("quality_floor") if type(values.get("quality_floor")) is dict else {"coverage": 0.8}
        return GoalSpec(goal_id=goal_ref, desired_effects=effects,
                        quality_floor=tuple(sorted((str(key), float(value)) for key, value in floor.items())),
                        constraints=(("allowed_permissions", tuple(sorted(set(str(item) for item in
                                     values.get("allowed_permissions", ("artifact.derive", "artifact.read")))))),))


class SQLiteArtifactPolicy:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    def authorize_artifact_plan(self, *, proposal: CapabilityTransformationPlanProposal,
                                principal_id: str, owner_scope: str,
                                policy_context_ref: str, now: datetime) -> AuthorizationDecision:
        connection = sqlite3.connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT capabilities_json,status FROM principals WHERE principal_id=? AND owner_scope=?",
                (principal_id, owner_scope)).fetchone()
        finally:
            connection.close()
        capabilities = set() if row is None else set(json.loads(row[0]))
        allowed = row is not None and row[1] == "ACTIVE" and (
            "system.operator" in capabilities or
            set(proposal.authorization_requests).issubset(capabilities))
        return AuthorizationDecision(
            authorization_id=f"authorization-{hashlib.sha256((proposal.proposal_id + '|' + principal_id + '|' + policy_context_ref).encode()).hexdigest()[:32]}",
            proposal_id=proposal.proposal_id, proposal_hash=proposal.proposal_hash,
            catalog_revision=proposal.catalog_snapshot, catalog_hash=proposal.catalog_hash,
            principal=principal_id, owner_scope=owner_scope,
            decision=AuthorizationState.AUTHORIZED if allowed else AuthorizationState.DENIED,
            grants=tuple(sorted(proposal.authorization_requests)) if allowed else (),
            denial_reasons=() if allowed else ("principal_capability_or_policy_denied",),
            decided_at=now, expires_at=now + timedelta(minutes=5) if allowed else None)


class ControlResourceLease:
    def __init__(self, control: Any, principal_factory: Callable[[str, str], Any]) -> None:
        self.control = control
        self.principal_factory = principal_factory

    def _bound_ceiling(self, connection, *, resource_ceiling_ref, owner_scope,
                       principal_id, authorization_id, required_capabilities=()):
        from backend.domain import DomainFault, Principal, future
        principal = connection.execute('SELECT * FROM principals WHERE principal_id=? AND owner_scope=?',
            (principal_id, owner_scope)).fetchone()
        grant = connection.execute('SELECT * FROM resource_grants WHERE grant_id=? AND owner_scope=?',
            (resource_ceiling_ref, owner_scope)).fetchone()
        lease = connection.execute('SELECT * FROM resource_leases WHERE grant_id=? AND owner_scope=? '
            "AND status='ACTIVE' ORDER BY issued_at DESC LIMIT 1", (resource_ceiling_ref, owner_scope)).fetchone()
        if (principal is None or principal['status'] != 'ACTIVE' or grant is None or grant['status'] != 'ACTIVE'
                or grant['capability'] != 'artifact.execute' or lease is None
                or lease['holder'] != principal_id or datetime.fromisoformat(lease['expires_at']) <= datetime.now(timezone.utc)
                or json.loads(grant['selector_json']).get('authorization_id') != authorization_id):
            raise DomainFault(403, 'ARTIFACT_RESOURCE_BINDING_DENIED', 'authorization',
                              'An active resource ceiling bound to the original authorization is required')
        capabilities = tuple(json.loads(principal['capabilities_json']))
        if 'system.operator' not in capabilities and not set(required_capabilities).issubset(capabilities):
            raise DomainFault(403, 'ARTIFACT_PRINCIPAL_REVOKED', 'authorization',
                              'The original actor no longer has the authorized capabilities')
        actor = Principal('artifact-execution:' + authorization_id, principal_id, principal['principal_type'],
            owner_scope, capabilities, '', future(5))
        return actor, dict(grant), dict(lease)

    def validate_artifact_ceiling(self, *, resource_ceiling_ref, authorization, proposal):
        with self.control.store.connect() as connection:
            from backend.dream_artifact_content import validate_maintenance_origin
            validate_maintenance_origin(connection, proposal.goal.canonical_value(),
                principal_id=authorization.principal, owner_scope=authorization.owner_scope)
            self._bound_ceiling(connection, resource_ceiling_ref=resource_ceiling_ref,
                owner_scope=authorization.owner_scope, principal_id=authorization.principal,
                authorization_id=authorization.authorization_id, required_capabilities=authorization.grants)

    def execution_binding(self, connection, *, execution_id, owner_scope, deadline):
        from backend.domain import DomainFault
        row = connection.execute("SELECT step_summary_json FROM artifact_executions WHERE execution_id=? AND json_extract(step_summary_json,'$.owner_scope')=?",
            (execution_id, owner_scope)).fetchone()
        if row is None:
            raise DomainFault(403, 'ARTIFACT_EXECUTION_BINDING_MISSING', 'authorization', 'Execution binding is missing')
        execution = json.loads(row[0])
        authorization = connection.execute('SELECT * FROM authorization_decisions '
            "WHERE authorization_id=? AND json_extract(principal_json,'$.owner_scope')=?",
            (execution['authorization_id'], owner_scope)).fetchone()
        if authorization is None:
            raise DomainFault(403, 'ARTIFACT_AUTHORIZATION_MISSING', 'authorization', 'Original authorization is missing')
        auth = json.loads(authorization['principal_json'])
        if (authorization['decision'] != 'AUTHORIZED' or auth['principal'] != execution.get('resource_principal_id')
                or authorization['proposal_hash'] != execution['proposal_hash']
                or authorization['expires_at'] is not None and datetime.fromisoformat(authorization['expires_at']) <= datetime.now(timezone.utc)):
            raise DomainFault(403, 'ARTIFACT_AUTHORIZATION_CHANGED', 'authorization', 'Original authorization binding changed')
        actor, grant, lease = self._bound_ceiling(connection,
            resource_ceiling_ref=execution.get('resource_ceiling_ref'), owner_scope=owner_scope,
            principal_id=execution.get('resource_principal_id'), authorization_id=execution['authorization_id'],
            required_capabilities=json.loads(authorization['grants_json']))
        from backend.dream_artifact_content import validate_maintenance_origin
        proposal = connection.execute('SELECT proposal_json FROM plan_proposals WHERE proposal_id=?',
            (execution['proposal_id'],)).fetchone()
        if proposal is None:
            raise DomainFault(403, 'ARTIFACT_PROPOSAL_MISSING', 'authorization', 'Original proposal is missing')
        validate_maintenance_origin(connection, json.loads(proposal[0])['proposal']['goal'],
            principal_id=actor.principal_id, owner_scope=owner_scope)
        amount = json.loads(grant['amount_json'])
        if any(amount.get(key, 0) < requested for key, requested in
               {'cpu_cores': 1, 'ram_mb': 64, 'processes': 1}.items()):
            raise DomainFault(403, 'ARTIFACT_RESOURCE_CEILING_EXCEEDED', 'resource',
                              'The authorized resource ceiling cannot accommodate this step')
        if datetime.now(timezone.utc) >= deadline:
            raise DomainFault(409, 'ARTIFACT_EXECUTION_DEADLINE', 'resource', 'Artifact execution deadline expired')
        duration = amount.get('duration_seconds', 0)
        if not isinstance(duration, (int, float)) or duration <= 0:
            raise DomainFault(403, 'ARTIFACT_RESOURCE_DURATION_REQUIRED', 'resource', 'Artifact runtime duration is not authorized')
        bounds = execution.get('plan_bounds') or {}
        if not bounds.get('deadline_at'):
            raise DomainFault(403, 'ARTIFACT_RUNTIME_BOUNDS_MISSING', 'resource', 'Artifact runtime bounds are missing')
        effective_deadline = min(deadline, datetime.fromisoformat(bounds['deadline_at']),
            datetime.fromisoformat(lease['expires_at']),
            datetime.fromisoformat(execution['created_at']) + timedelta(seconds=duration))
        if datetime.now(timezone.utc) >= effective_deadline:
            raise DomainFault(409, 'ARTIFACT_RESOURCE_DURATION_EXHAUSTED', 'resource', 'Artifact authorized runtime is exhausted')
        return {"principal": actor, "view": {"grant": grant, "lease": lease}, "execution_id": execution_id, "execution": execution}

    def acquire_artifact_step(self, *, execution_id, step, owner_scope, deadline, capability):
        from backend.domain import DomainFault
        if (step.capability_id, step.capability_version) != (capability.capability_id, capability.version):
            raise ValueError('Artifact step manifest binding differs from the selected plan')
        with self.control.store.connect() as connection:
            binding = self.execution_binding(connection, execution_id=execution_id, owner_scope=owner_scope, deadline=deadline)
        required = {'cpu_cores': max(1, capability.cost.cpu_units),
                    'ram_mb': max(64, capability.cost.memory_mb, capability.runtime.max_memory_mb),
                    'processes': 1}
        amount = json.loads(binding['view']['grant']['amount_json'])
        if any(amount.get(key, 0) < value for key, value in required.items()):
            raise DomainFault(403, 'ARTIFACT_RESOURCE_CEILING_EXCEEDED', 'resource',
                              'Current step manifest exceeds the authorized resource ceiling')
        binding['step_deadline'] = min(deadline, datetime.now(timezone.utc)
            + timedelta(milliseconds=capability.runtime.deadline_ms))
        binding['step_resources'] = required
        return binding

    def revalidate_artifact_step(self, lease, *, deadline):
        from backend.domain import DomainFault
        with self.control.store.connect() as connection:
            current = self.execution_binding(connection, execution_id=lease['execution_id'],
                owner_scope=lease['principal'].owner_scope, deadline=deadline)
        if any(current['view']['lease'][key] != lease['view']['lease'][key]
               for key in ('lease_id', 'fencing_token')):
            raise DomainFault(409, 'ARTIFACT_RESOURCE_FENCE_STALE', 'concurrency', 'Artifact lease fence changed')
        amount = json.loads(current['view']['grant']['amount_json'])
        if any(amount.get(key, 0) < value for key, value in lease.get('step_resources', {}).items()):
            raise DomainFault(403, 'ARTIFACT_RESOURCE_CEILING_EXCEEDED', 'resource',
                              'Current step manifest no longer fits its resource ceiling')
        deadline = min(deadline, lease.get('step_deadline', deadline))
        duration = amount.get('duration_seconds', 0)
        if not isinstance(duration, (int, float)) or duration <= 0:
            raise DomainFault(403, 'ARTIFACT_RESOURCE_DURATION_REQUIRED', 'resource', 'Artifact runtime duration is not authorized')
        effective = min(deadline, datetime.fromisoformat(current['view']['lease']['expires_at']),
            datetime.fromisoformat(current['execution']['created_at']) + timedelta(seconds=duration))
        if datetime.now(timezone.utc) >= effective:
            raise DomainFault(409, 'ARTIFACT_RESOURCE_DURATION_EXHAUSTED', 'resource', 'Artifact authorized runtime is exhausted')
        return effective

    def validate_artifact_commit(self, transaction, *, execution_id, owner_scope):
        connection = transaction.connection
        if not connection.in_transaction:
            raise ValueError('Artifact publication requires its original owner transaction')
        self.execution_binding(connection, execution_id=execution_id, owner_scope=owner_scope,
                               deadline=datetime.max.replace(tzinfo=timezone.utc))

    def close_artifact_execution(self, *, execution_id, owner_scope):
        from backend.domain import DomainFault, Principal, future
        with self.control.store.connect() as connection:
            row = connection.execute("SELECT state,step_summary_json FROM artifact_executions WHERE execution_id=? "
                "AND json_extract(step_summary_json,'$.owner_scope')=?", (execution_id, owner_scope)).fetchone()
            if row is None or row['state'] not in {'SUCCEEDED', 'PARTIAL', 'FAILED', 'CANCELLED'}:
                return
            execution = json.loads(row['step_summary_json'])
            resource = connection.execute("SELECT * FROM resource_leases WHERE grant_id=? AND owner_scope=? AND status='ACTIVE'",
                (execution.get('resource_ceiling_ref'), owner_scope)).fetchone()
            if resource is None or resource['holder'] != execution.get('resource_principal_id'):
                return
            resource = dict(resource)
        actor = Principal('artifact-resource-release:' + execution_id, execution['resource_principal_id'],
            'service', owner_scope, (), '', future(5))
        try:
            self.control.release_lease(actor, resource['lease_id'], {
                'expected_status': resource['status'], 'fencing_token': resource['fencing_token']})
        except DomainFault as error:
            if error.code not in {'FENCING_TOKEN_STALE', 'LEASE_NOT_ACTIVE'}:
                raise
            with self.control.store.connect() as connection:
                observed = connection.execute('SELECT status FROM resource_leases WHERE lease_id=? '
                    'AND owner_scope=? AND grant_id=? AND holder=?',
                    (resource['lease_id'], owner_scope, resource['grant_id'], resource['holder'])).fetchone()
            if observed is None or observed['status'] not in {'RELEASED', 'EXPIRED', 'REVOKED'}:
                raise

    def release_artifact_step(self, lease: object) -> None:
        if type(lease) is not dict:
            raise TypeError("artifact lease is invalid")
        if lease.get('execution_id'):
            self.close_artifact_execution(execution_id=lease['execution_id'], owner_scope=lease['principal'].owner_scope)
            from backend.dream_artifact_content import DocumentAdmissionWaiting, validate_maintenance_origin
            with self.control.store.connect() as connection:
                proposal = connection.execute('SELECT proposal_json FROM plan_proposals WHERE proposal_id=?',
                    (lease['execution']['proposal_id'],)).fetchone()
                if proposal is not None:
                    try:
                        validate_maintenance_origin(connection, json.loads(proposal[0])['proposal']['goal'],
                            principal_id=lease['principal'].principal_id, owner_scope=lease['principal'].owner_scope)
                    except DocumentAdmissionWaiting:
                        resource = connection.execute('SELECT * FROM resource_leases WHERE lease_id=? AND status=?',
                            (lease['view']['lease']['lease_id'], 'ACTIVE')).fetchone()
                    else:
                        resource = None
                else:
                    resource = None
            if resource is not None:
                self.control.release_lease(lease['principal'], resource['lease_id'], {
                    'expected_status': 'ACTIVE', 'fencing_token': resource['fencing_token']})
            return
        view = lease["view"]["lease"]
        self.control.release_lease(lease["principal"], view["lease_id"], {
            "expected_status": view["status"], "fencing_token": view["fencing_token"]})

class SQLiteArtifactInspectionBudget:
    """Consumes an exact ACTIVE ControlServices grant as an inspection byte budget."""
    def __init__(self,database_path:Path)->None:
        self.database_path=database_path
        connection=sqlite3.connect(database_path)
        try:connection.execute("CREATE TABLE IF NOT EXISTS artifact_inspection_budget_consumption(budget_ref TEXT NOT NULL,owner_scope TEXT NOT NULL,consumed_bytes INTEGER NOT NULL,revision INTEGER NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(budget_ref,owner_scope))");connection.commit()
        finally:connection.close()
    def consume(self,*,budget_ref:str,owner_scope:str,requested_bytes:int,deadline:datetime)->int:
        if type(requested_bytes) is not int or requested_bytes<1 or datetime.now(timezone.utc)>=deadline:raise ValueError("inspection budget request invalid or expired")
        connection=sqlite3.connect(self.database_path,isolation_level=None);connection.row_factory=sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE");grant=connection.execute("SELECT * FROM resource_grants WHERE grant_id=? AND owner_scope=? AND status='ACTIVE'",(budget_ref,owner_scope)).fetchone();lease=connection.execute("SELECT * FROM resource_leases WHERE grant_id=? AND owner_scope=? AND status='ACTIVE' ORDER BY issued_at DESC LIMIT 1",(budget_ref,owner_scope)).fetchone()
            if not grant or grant["capability"] not in {"artifact.inspect","artifact:inspect"} or not lease or datetime.fromisoformat(lease["expires_at"])<deadline:raise PermissionError("inspection budget authority unavailable")
            amount=json.loads(grant["amount_json"]);ceiling=int(amount.get("inspection_bytes",0));prior=connection.execute("SELECT consumed_bytes,revision FROM artifact_inspection_budget_consumption WHERE budget_ref=? AND owner_scope=?",(budget_ref,owner_scope)).fetchone();consumed=0 if prior is None else int(prior[0]);remaining=ceiling-consumed;granted=min(requested_bytes,remaining)
            if granted<1:raise PermissionError("inspection byte budget exhausted")
            if prior is None:connection.execute("INSERT INTO artifact_inspection_budget_consumption VALUES(?,?,?,?,?)",(budget_ref,owner_scope,granted,1,datetime.now(timezone.utc).isoformat()))
            else:connection.execute("UPDATE artifact_inspection_budget_consumption SET consumed_bytes=?,revision=revision+1,updated_at=? WHERE budget_ref=? AND owner_scope=? AND revision=?",(consumed+granted,datetime.now(timezone.utc).isoformat(),budget_ref,owner_scope,int(prior[1])))
            connection.commit();return granted
        except Exception:connection.rollback();raise
        finally:connection.close()


class SQLiteRuntimeSupport:
    """Read/reconcile support for public runtime APIs; never dispatches an effect."""
    def __init__(self, database_path: Path, deployment_id: str, owner_scope: str) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    def read_graph(self, graph_id: str, version: int | None = None) -> dict[str, Any] | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM agent_work_graphs WHERE deployment_id=? AND owner_scope=? "
                "AND graph_id=? AND (? IS NULL OR version=?) ORDER BY version DESC LIMIT 1",
                (self.deployment_id, self.owner_scope, graph_id, version, version)).fetchone()
            if row is None:
                return None
            nodes = connection.execute(
                "SELECT node_id,state,version,activation_epoch,node_spec_json,checkpoint_ref,result_ref "
                "FROM agent_work_nodes WHERE deployment_id=? AND owner_scope=? AND graph_id=? "
                "AND graph_version=? ORDER BY node_id", (self.deployment_id, self.owner_scope,
                                                         graph_id, row["version"])).fetchall()
            edges = connection.execute(
                "SELECT source_node_id,target_node_id,edge_kind,join_group FROM agent_work_edges "
                "WHERE deployment_id=? AND owner_scope=? AND graph_id=? AND graph_version=? "
                "ORDER BY source_node_id,target_node_id,edge_kind",
                (self.deployment_id, self.owner_scope, graph_id, row["version"])).fetchall()
            return {"graph_id": graph_id, "version": row["version"], "state": row["state"],
                    "graph_hash": row["graph_hash"],
                    "nodes": [dict(item) for item in nodes],
                    "edges": [dict(item) for item in edges]}
        finally:
            connection.close()

    def read_request(self, input_request_id: str) -> dict[str, Any] | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM agent_human_inputs WHERE deployment_id=? AND owner_scope=? "
                "AND input_request_id=?", (self.deployment_id, self.owner_scope,
                                            input_request_id)).fetchone()
            return None if row is None else {**dict(row), "request": json.loads(row["request_json"])}
        finally:
            connection.close()

    def submit_answer(self, input_request_id: str, answer: dict[str, Any],
                      idempotency_key: str) -> dict[str, Any]:
        canonical = json.dumps(answer, sort_keys=True, separators=(",", ":"))
        answer_hash = hashlib.sha256(canonical.encode()).hexdigest()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT state,answer_hash FROM agent_human_inputs WHERE deployment_id=? "
                "AND owner_scope=? AND input_request_id=?", (self.deployment_id,
                                                              self.owner_scope,
                                                              input_request_id)).fetchone()
            if row is None:
                raise LookupError("human input request not found")
            if row["answer_hash"] is not None:
                if row["answer_hash"] != answer_hash:
                    raise ValueError("human input answer identity conflict")
                connection.rollback()
                return {"state": "ANSWERED", "version": int(answer.get("revision", 0))}
            connection.execute(
                "UPDATE agent_human_inputs SET state='ANSWERED',answer_hash=?,answered_at=? "
                "WHERE deployment_id=? AND owner_scope=? AND input_request_id=?",
                (answer_hash, datetime.now(timezone.utc).isoformat(), self.deployment_id,
                 self.owner_scope, input_request_id))
            connection.commit()
            return {"state": "ANSWERED", "version": int(answer.get("revision", 0))}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def reconcile_unknown(self, command: ReconcileUnknownEffectCommand) -> ToolObservation:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT handle_id,status,receipt_json,error_json FROM tool_executions "
                "WHERE owner_scope=? AND execution_id=?", (self.owner_scope,
                                                            command.intent_id)).fetchone()
        finally:
            connection.close()
        evidence = b"" if row is None else str(row["receipt_json"] or row["error_json"] or "").encode()
        verified = bool(evidence) and hashlib.sha256(evidence).hexdigest() == command.evidence_hash
        status = "" if row is None else str(row["status"]).upper()
        outcome = (EffectOutcome.APPLIED if verified and status in {"SUCCEEDED", "APPLIED"}
                   else EffectOutcome.CONFIRMED_NOT_APPLIED
                   if verified and status in {"FAILED", "CANCELED", "CONFIRMED_NOT_APPLIED"}
                   else EffectOutcome.UNKNOWN)
        return ToolObservation(
            observation_id=f"reconcile:{command.intent_id}:{command.attempt_revision}",
            intent_id=command.intent_id, attempt_id=f"attempt:{command.attempt_revision}",
            outcome=outcome, output_refs=(),
            evidence_refs=((command.reconciliation_evidence_ref,) if verified else ()),
            usage={"cost_units": 0},
            error=None if verified else {"code": "EVIDENCE_INSUFFICIENT", "retryable": False},
            receipt_hash=hashlib.sha256(evidence).hexdigest() if verified else None)


class SQLitePatrolClaims:
    def __init__(self, database_path: Path, deployment_id: str, owner_scope: str) -> None:
        self.database_path = database_path
        self.deployment_id = deployment_id
        self.owner_scope = owner_scope
        from .interaction import SQLiteDeliveryStore
        self.delivery = SQLiteDeliveryStore(database_path, deployment_id=deployment_id, owner_scope=owner_scope)

    @staticmethod
    def _claim_value(row):
        return ObservationClaim(row["claim_id"], ConversationSelector(row["channel_kind"], row["endpoint_id"],
            ConversationKind(row["conversation_kind"]), row["conversation_id"]),
            tuple(json.loads(row["candidate_ids_json"])), int(row["claim_epoch"]),
            datetime.fromisoformat(row["lease_expires_at"]))

    def _row(self, connection, claim_id):
        return connection.execute("SELECT * FROM observation_claims WHERE claim_id=? AND deployment_id=? "
            "AND owner_scope=?", (claim_id, self.deployment_id, self.owner_scope)).fetchone()

    def current(self, claim_id, *, now=None):
        now = now or datetime.now(timezone.utc)
        with self.delivery.transaction() as connection:
            row = self._row(connection, claim_id)
            if row is None or row["status"] != "ACTIVE":
                return None
            claim = self._claim_value(row)
            if claim.lease_expires_at <= now:
                connection.execute("UPDATE observation_claims SET status='EXPIRED',updated_at=? WHERE claim_id=?",
                    (now.isoformat(), claim_id))
                return None
            return claim

    def _receipt_id(self, claim_id):
        return "patrol-receipt:" + hashlib.sha256(
            f"{self.deployment_id}|{self.owner_scope}|{claim_id}".encode()).hexdigest()

    def _receipt(self, connection, claim_id):
        row = connection.execute("SELECT payload_json FROM memories WHERE memory_id=? AND owner_scope=? "
            "AND kind='patrol_claim_receipt' AND status='ACTIVE'",
            (self._receipt_id(claim_id), self.owner_scope)).fetchone()
        return None if row is None else json.loads(row[0])

    def _assert_claim(self, connection, claim, now):
        row = self._row(connection, claim.claim_id)
        if (row is None or row["status"] != "ACTIVE" or self._claim_value(row) != claim
                or claim.lease_expires_at <= now):
            raise InteractionValidationError("patrol claim is stale")

    def _assert_decision(self, connection, claim, decision):
        row = connection.execute("SELECT claim_id,action,reason_code,confidence,"
            "target_observation_id,target_participant_id FROM reply_mention_decisions "
            "WHERE decision_id=?", (decision.decision_id,)).fetchone()
        if row is None or tuple(row) != (claim.claim_id, decision.action, decision.reason_code,
                decision.confidence, decision.target_observation_id, decision.target_participant_id):
            raise InteractionValidationError("patrol decision is not the original durable decision")

    def _settle(self, connection, claim, status, receipt, now):
        from ._base import dumps
        value = {"claim": json.loads(dumps(claim)), **receipt}
        identity = self._receipt_id(claim.claim_id)
        connection.execute("INSERT INTO memories(memory_id,owner_scope,version,status,kind,source,"
            "verification_facts_json,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (identity,self.owner_scope,1,"ACTIVE","patrol_claim_receipt",claim.claim_id,
             dumps({"claim_epoch":claim.claim_epoch}),dumps(value),now.isoformat(),now.isoformat()))
        connection.execute("UPDATE observation_claims SET status=?,updated_at=? WHERE claim_id=?",
            (status,now.isoformat(),claim.claim_id))
        from .r3_interaction_owners import SQLitePatrolCandidateConsumer
        if not claim.claim_id.startswith("patrol-preview:") and receipt.get("released") != "PREVIEW_COMPLETED":
            SQLitePatrolCandidateConsumer(self.database_path, deployment_id=self.deployment_id,
                owner_scope=self.owner_scope).consume_in_transaction(connection, claim, now)

    @staticmethod
    def _same_receipt(receipt, claim, decision, intent_id):
        from ._base import dumps
        return receipt == {"claim":json.loads(dumps(claim)), "decision":json.loads(dumps(decision)),
                           "delivery_intent_id":intent_id}

    def complete_silent(self, claim, decision, *, owner_now):
        decision.validate_against(claim,{})
        if decision.action != "SILENT":
            raise InteractionValidationError("silent completion requires SILENT")
        from ._base import dumps
        with self.delivery.transaction() as connection:
            prior = self._receipt(connection,claim.claim_id)
            if prior is not None:
                if not self._same_receipt(prior,claim,decision,None):
                    raise InteractionValidationError("patrol completion conflicts")
                return None
            self._assert_claim(connection,claim,owner_now)
            self._assert_decision(connection,claim,decision)
            self._settle(connection,claim,"COMPLETED",{"decision":json.loads(dumps(decision)),
                "delivery_intent_id":None},owner_now)

    def complete_with_intent(self, claim, decision, intent, *, owner_now):
        from ._base import dumps
        if (decision.action != "REPLY" or intent.claim_id != claim.claim_id
                or intent.decision_id != decision.decision_id or intent.selector != claim.selector
                or intent.target_observation_id != decision.target_observation_id
                or intent.target_participant_id != decision.target_participant_id
                or intent.authority_mode != "PROACTIVE_GRANT"
                or intent.status is not DeliveryStatus.AUTHORIZED):
            raise InteractionValidationError("patrol intent binding differs")
        with self.delivery.transaction() as connection:
            prior = self._receipt(connection,claim.claim_id)
            if prior is not None:
                if not self._same_receipt(prior,claim,decision,intent.delivery_intent_id):
                    raise InteractionValidationError("patrol completion conflicts")
                stored = connection.execute("SELECT * FROM delivery_intents WHERE delivery_intent_id=? "
                    "AND deployment_id=? AND owner_scope=?", (intent.delivery_intent_id,self.deployment_id,self.owner_scope)).fetchone()
                if stored is None or self.delivery._intent(stored) != intent:
                    raise InteractionValidationError("completed patrol intent differs")
                return self.delivery._intent(stored)
            self._assert_claim(connection,claim,owner_now)
            self._assert_decision(connection,claim,decision)
            observations = {row["observation_id"]: row for row in connection.execute(
                "SELECT observation_id,participant_id FROM channel_observations WHERE deployment_id=? "
                "AND owner_scope=? AND channel_kind=? AND endpoint_id=? AND conversation_kind=? AND conversation_id=?",
                (self.deployment_id,self.owner_scope,claim.selector.channel_kind,claim.selector.endpoint_id,
                 claim.selector.conversation_kind.value,claim.selector.conversation_id))}
            target = observations.get(decision.target_observation_id)
            if (target is None or target["participant_id"] != decision.target_participant_id
                    or decision.target_observation_id not in claim.candidate_observation_ids):
                raise InteractionValidationError("patrol target observation differs")
            persisted = self.delivery.save_intent_in_transaction(connection,intent)
            self._settle(connection,claim,"COMPLETED",{"decision":json.loads(dumps(decision)),
                "delivery_intent_id":intent.delivery_intent_id},owner_now)
            projection = getattr(self, "native_intent_projection", None)
            if projection is not None:
                projection(connection, claim, decision, persisted)
            return persisted

    def completed_intent(self, claim, decision, intent_id, *, connection):
        prior = self._receipt(connection,claim.claim_id)
        return prior is not None and self._same_receipt(prior,claim,decision,intent_id)

    def release(self, claim, reason_code):
        now = datetime.now(timezone.utc)
        with self.delivery.transaction() as connection:
            prior = self._receipt(connection,claim.claim_id)
            from ._base import dumps
            if prior is not None:
                if prior != {"claim":json.loads(dumps(claim)),"released":reason_code}:
                    raise InteractionValidationError("patrol release conflicts")
                return
            row = self._row(connection,claim.claim_id)
            if row is None or row["status"] not in {"ACTIVE","EXPIRED"} or self._claim_value(row) != claim:
                raise InteractionValidationError("patrol claim is no longer releasable")
            self._settle(connection,claim,"RELEASED",{"released":reason_code},now)

    def next_epoch(self, window: ObservationWindow) -> int:
        connection = sqlite3.connect(self.database_path)
        try:
            value = connection.execute(
                "SELECT COALESCE(MAX(claim_epoch),0) FROM observation_claims WHERE "
                "deployment_id=? AND owner_scope=? AND channel_kind=? AND endpoint_id=? "
                "AND conversation_kind=? AND conversation_id=?",
                (self.deployment_id, self.owner_scope, window.selector.channel_kind,
                 window.selector.endpoint_id, window.selector.conversation_kind.value,
                 window.selector.conversation_id)).fetchone()[0]
            return int(value) + 1
        finally:
            connection.close()

    def claim(self, window: ObservationWindow, candidates: tuple[str, ...],
              claim_id: str, claim_epoch: int,
              lease_expires_at: datetime) -> ObservationClaim:
        if candidates != window.candidate_observation_ids:
            raise ValueError("patrol candidates differ from durable window")
        claim = ObservationClaim(claim_id, window.selector, candidates,
                                 claim_epoch, lease_expires_at)
        now = datetime.now(timezone.utc).isoformat()
        connection = sqlite3.connect(self.database_path, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                "SELECT 1 FROM observation_claims owned "
                "JOIN json_each(owned.candidate_ids_json) member "
                "JOIN json_each(?) requested ON requested.value=member.value WHERE deployment_id=? "
                "AND owner_scope=? AND channel_kind=? AND endpoint_id=? "
                "AND conversation_kind=? AND conversation_id=? "
                "AND status IN ('ACTIVE','EXPIRED','COMPLETED','RELEASED','CONSUMED') "
                "AND NOT (owned.claim_id GLOB 'patrol-preview:*' AND (status!='ACTIVE' OR lease_expires_at<=?)) "
                "AND NOT (status='RELEASED' AND EXISTS (SELECT 1 FROM memories preview "
                "WHERE preview.owner_scope=owned.owner_scope AND preview.source=owned.claim_id "
                "AND preview.kind='patrol_claim_receipt' AND preview.status='ACTIVE' "
                "AND json_extract(preview.payload_json,'$.released')='PREVIEW_COMPLETED' "
                "AND json_extract(preview.payload_json,'$.claim.claim_id')=owned.claim_id)) LIMIT 1",
                (json.dumps(candidates), self.deployment_id, self.owner_scope, window.selector.channel_kind,
                 window.selector.endpoint_id, window.selector.conversation_kind.value,
                 window.selector.conversation_id, now)).fetchone()
            if prior is not None:
                raise PatrolClaimUnavailable("patrol candidate is already claimed or consumed")
            connection.execute(
                "INSERT INTO observation_claims VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (claim_id, self.deployment_id, self.owner_scope,
                 window.selector.channel_kind, window.selector.endpoint_id,
                 window.selector.conversation_kind.value, window.selector.conversation_id,
                 claim_epoch, "ACTIVE", json.dumps(candidates),
                 lease_expires_at.isoformat(), now, now))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return claim


class ModelPatrolDecision:
    """LLM-chosen reply/mention decision; fail-closed SILENT without a ready model."""
    def __init__(self, database_path: Path, model: Any) -> None:
        self.database_path = database_path
        self.model = model

    def decide(self, claim: ObservationClaim,
               observations: dict[str, NormalizedObservation]) -> ReplyMentionDecision:
        action, target_id, target_participant, confidence, reason = (
            "SILENT", None, None, 1.0, "MODEL_UNAVAILABLE")
        if getattr(self.model, "configured", False):
            public_rows = [{"observation_id": item.observation_id,
                            "participant_id": item.participant_id,
                            "participant_display_name": item.participant_display_name,
                            "text": "\n".join(part.text or "" for part in item.parts)[:2000]}
                           for item in observations.values()]
            result = self.model.complete([
                {"role": "system", "content": "Choose patrol action using only the supplied durable candidates. Return JSON with action SILENT or REPLY, target_observation_id, target_participant_id, confidence, reason_code. Never invent a target."},
                {"role": "user", "content": json.dumps(public_rows, ensure_ascii=False)},
            ], timeout_seconds=10)
            try:
                value = json.loads(str(result.get("content") or ""))
                if value.get("action") == "REPLY":
                    target_id = str(value["target_observation_id"])
                    candidate = observations[target_id]
                    target_participant = candidate.participant_id
                    action = "REPLY"
                confidence = max(0.0, min(1.0, float(value.get("confidence", 0.0))))
                reason = str(value.get("reason_code") or "MODEL_DECISION")[:200]
            except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                action, target_id, target_participant, confidence, reason = (
                    "SILENT", None, None, 1.0, "MODEL_OUTPUT_INVALID")
        decision = ReplyMentionDecision(
            decision_id=f"decision-{hashlib.sha256((claim.claim_id + '|' + action + '|' + str(target_id)).encode()).hexdigest()[:32]}",
            claim_id=claim.claim_id, action=action, reason_code=reason,
            confidence=float(confidence), target_observation_id=target_id,
            target_participant_id=target_participant)
        decision.validate_against(claim, observations)
        canonical = json.dumps({"action": action, "reason": reason, "target": target_id},
                               sort_keys=True, separators=(",", ":"))
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                "INSERT INTO reply_mention_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (decision.decision_id, claim.claim_id, decision.action, decision.reason_code,
                 decision.confidence, decision.target_observation_id,
                 decision.target_participant_id, "configured-model" if getattr(self.model, "configured", False) else "fail-closed",
                 hashlib.sha256(json.dumps(sorted(observations)).encode()).hexdigest(),
                 hashlib.sha256(canonical.encode()).hexdigest(),
                 datetime.now(timezone.utc).isoformat()))
            connection.commit()
        finally:
            connection.close()
        return decision


__all__ = ["ControlResourceLease", "SQLiteArtifactContent", "SQLiteArtifactPolicy",
           "SQLiteArtifactResolver", "SQLiteGoalSpecResolver", "SQLiteRuntimeSupport",
           "SQLitePatrolClaims", "ModelPatrolDecision"]
