from __future__ import annotations

from contextlib import nullcontext

import hashlib
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
from typing import Any

from .domain import DomainFault, Principal, Store, new_id, scope_contains, utc_now


_TERMINAL = frozenset({"SUCCEEDED", "FAILED", "PARTIAL", "CANCELED"})
_RETRYABLE = frozenset({"FAILED", "PARTIAL", "CANCELED", "WAITING", "RECOVERABLE"})
_CATALOG = (
    ("general", 1, "General bounded helper assignment"),
    ("code", 1, "Scoped implementation and technical verification"),
    ("read", 1, "Read-only evidence extraction"),
    ("edit", 1, "Scoped document and structured-text production"),
    ("verify", 1, "Read-only independent validation"),
    ("retrieval_index_builder", 1, "Explicit large or complex project-document build-index handoff"),
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _load(value: str | None, default: Any = None) -> Any:
    return default if value is None else json.loads(value)


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


class HelperApplicationPort:
    """Durable application port for helper lifecycle management.

    This component deliberately does not execute a helper or complete a parent
    continuation node. A dispatcher claims an activation with :meth:`start`,
    and only a validated structured handoff becomes a helper milestone. The
    parent continuation remains responsible for integration/merge.
    """

    def __init__(self, store: Store):
        self.store = store
        self._execution_control = None
        self._initialize()
        self._recover_stale_running_activations()

    def bind_execution_control(self, control):
        """Bind the existing LocalAgent/Dispatcher owner, never another loop."""
        if control.store is not self.store:
            raise ValueError("helper execution control must share the original Store")
        self._execution_control = control

    def _interrupt_child_resources(self, principal, row, activation_id, mode, reason):
        handles = (self.child_operation_id(row["helper_id"], activation_id),
                   f"helper-operation-{row['helper_id']}")
        with self.store.connect() as connection:
            children = [handle for handle in handles if connection.execute(
                "SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=? AND kind='helper'",
                (handle, principal.owner_scope)).fetchone()]
        if children and self._execution_control is None:
            raise DomainFault(503, "HELPER_CONTROL_UNBOUND", "dependency", "Original helper execution control is unavailable")
        return [self._execution_control.dispatcher.interrupt_handle_resources(
            principal, handle, mode=mode, reason=reason) for handle in children]

    def child_operations(self, principal, parent_handle):
        """Read all admitted activations; an old canceled worker may still own IO."""
        self.store.operation(principal, parent_handle)
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT o.handle_id FROM helpers h JOIN helper_activations a ON a.helper_id=h.helper_id "
                "JOIN operations o ON o.owner_scope=h.owner_scope AND o.kind='helper' AND "
                "(o.handle_id='helper-operation-'||h.helper_id||'-'||a.activation_id OR "
                "o.handle_id='helper-operation-'||h.helper_id) WHERE h.owner_scope=? AND h.parent_operation_id=?",
                (principal.owner_scope, parent_handle)).fetchall()
        return [row[0] for row in rows]

    def interrupt_parent(self, principal, parent_handle, *, mode, reason):
        """Route each current child through original control and result owners."""
        if mode not in {"pause", "cancel"}:
            raise DomainFault(422, "INTERRUPT_MODE_INVALID", "validation", "Unknown helper control mode")
        self.store.operation(principal, parent_handle)
        with self.store.connect() as connection:
            rows = [dict(row) for row in connection.execute(
                "SELECT h.*,a.tool_call_id FROM helpers h JOIN helper_activations a "
                "ON a.activation_id=h.current_activation_id WHERE h.owner_scope=? "
                "AND h.parent_operation_id=? AND h.status='RUNNING' AND a.status='RUNNING'",
                (principal.owner_scope, parent_handle))]
        fences, interrupted = [], 0
        for row in rows:
            activation_id = row["current_activation_id"]
            child = self.child_operation_id(row["helper_id"], activation_id)
            try:
                if mode == "cancel":
                    result = self.cancel(principal, row["helper_id"], row["version"], reason)
                    fences.extend(result.get("resource_fences") or [])
                else:
                    with self.store.connect() as connection:
                        operation = connection.execute("SELECT status FROM operations WHERE handle_id=? AND owner_scope=?",
                            (child, principal.owner_scope)).fetchone()
                    if operation is not None:
                        if self._execution_control is None:
                            raise DomainFault(503, "HELPER_CONTROL_UNBOUND", "dependency", "Original helper execution control is unavailable")
                        if operation["status"] in {"accepted", "queued", "running", "waiting"}:
                            try:
                                result = self._execution_control.stop_operation(principal, child, reason)
                            except DomainFault as exc:
                                if exc.code == "CHECKPOINT_NOT_AVAILABLE":
                                    # An admitted child that has not begun has no
                                    # work to resume; close it through the original owner.
                                    result = self._execution_control.abort_operation(principal, child, reason)
                                elif exc.code == "OPERATION_NOT_ACTIVE":
                                    result = {}  # The child completed between read and stop.
                                else:
                                    raise
                            if "resource_fence" in result:
                                fences.append(result["resource_fence"])
                            else:
                                fences.extend(self._interrupt_child_resources(principal, row, activation_id, mode, reason))
                        else:
                            fences.extend(self._interrupt_child_resources(principal, row, activation_id, mode, reason))
                    latest = self.get(principal, row["helper_id"])
                    if latest["current_activation_id"] == activation_id and latest["status"] == "RUNNING":
                        self.ingest_result(principal, row["helper_id"], {
                            "result_id": "parent-pause:" + activation_id,
                            "idempotency_key": "parent-pause:" + activation_id,
                            "activation_id": activation_id, "expected_version": latest["version"],
                            "outcome": "PARTIAL", "checkpoint": {"child_operation_id": child,
                                "reason": "parent_pause", "parent_operation_id": parent_handle},
                            "tool_result": {"kind": "ToolResult", "tool_call_id": row["tool_call_id"],
                                "status": "partial", "output": {"reason": reason}}})
                interrupted += 1
            except DomainFault as exc:
                if exc.code not in {"HELPER_VERSION_CONFLICT", "HELPER_TERMINAL", "HELPER_RESULT_FENCE_STALE",
                                     "HELPER_ACTIVATION_NOT_RUNNING", "HELPER_CONTINUATION_FENCE_STALE"}:
                    raise
                # Another original owner already settled this activation. Its
                # precise child resources still need fencing; never touch a retry.
                fences.extend(self._interrupt_child_resources(principal, row, activation_id, mode, reason))
        return {"helpers_interrupted": interrupted, "helper_resource_fences": fences,
                "helper_quiescent_verified": all(item.get("quiescent_verified") is True for item in fences)}

    @staticmethod
    def child_operation_id(helper_id, activation_id):
        return f"helper-operation-{helper_id}-{activation_id}"

    @staticmethod
    def assert_native_child_fence(connection, handle_id, owner_scope):
        child = connection.execute(
            "SELECT o.kind,c.checkpoint_json FROM operations o LEFT JOIN runtime_checkpoints c "
            "ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope "
            "WHERE o.handle_id=? AND o.owner_scope=?", (handle_id, owner_scope)).fetchone()
        if child is None or child["kind"] != "helper":
            return
        body = (_load(child["checkpoint_json"], {}) or {}).get("body") or {}
        if body.get('_native_input_bindings'):
            from src.adapters.sqlite.v5_runtime.native_inputs import NativeInputReferencePort
            NativeInputReferencePort.validate_current(connection,body['_native_input_bindings'],owner_scope)
        activation_id = body.get("_helper_activation_id")
        if not activation_id:
            raise DomainFault(409, "HELPER_ACTIVATION_UNBOUND", "concurrency", "Helper execution has no activation binding")
        row = connection.execute(
            "SELECT h.status,h.current_activation_id,p.status parent_status,c.activation_epoch "
            "FROM helpers h JOIN operations p ON p.handle_id=h.parent_operation_id AND p.owner_scope=h.owner_scope "
            "JOIN runtime_checkpoints c ON c.handle_id=p.handle_id AND c.owner_scope=p.owner_scope "
            "WHERE h.helper_id=? AND h.owner_scope=?", (body.get("helper_id"),owner_scope)).fetchone()
        if (row is None or row["status"] != "RUNNING" or row["current_activation_id"] != activation_id
                or row["parent_status"] != "running" or row["activation_epoch"] != body.get("_helper_parent_epoch")):
            raise DomainFault(409, "HELPER_PARENT_FENCED", "concurrency", "Helper or parent activation is no longer current")

    def _cancel_child(self, connection, row, activation_id, error, now):
        connection.execute(
            "UPDATE operations SET status='canceled',error_json=?,updated_at=? "
            "WHERE owner_scope=? AND handle_id IN (?,?) "
            "AND status NOT IN ('completed','failed','canceled','unknown','partial')",
            (_json(error),now,row["owner_scope"],self.child_operation_id(row["helper_id"],activation_id),
             f"helper-operation-{row['helper_id']}"))

    def _initialize(self) -> None:
        with self.store.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS helper_catalog(
                  work_role TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,
                  description TEXT NOT NULL,capability_ceiling_json TEXT NOT NULL,
                  created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
                  PRIMARY KEY(work_role,version));
                CREATE TABLE IF NOT EXISTS helpers(
                  helper_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,helper_scope TEXT NOT NULL,
                  parent_operation_id TEXT,parent_chain_id TEXT NOT NULL,parent_node_id TEXT,
                  work_role TEXT NOT NULL,catalog_version INTEGER NOT NULL,
                  contract_slice_json TEXT NOT NULL,effective_capabilities_json TEXT NOT NULL,
                  denied_capabilities_json TEXT NOT NULL,idempotency_key TEXT NOT NULL,
                  request_hash TEXT NOT NULL,status TEXT NOT NULL,version INTEGER NOT NULL,
                  attempt INTEGER NOT NULL,current_activation_id TEXT,checkpoint_json TEXT,
                  result_json TEXT,error_json TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
                  UNIQUE(owner_scope,idempotency_key));
                CREATE TABLE IF NOT EXISTS helper_activations(
                  activation_id TEXT PRIMARY KEY,helper_id TEXT NOT NULL,attempt INTEGER NOT NULL,
                  status TEXT NOT NULL,runtime_instance_nonce TEXT,tool_call_id TEXT NOT NULL,
                  tool_call_json TEXT NOT NULL,tool_result_json TEXT,error_json TEXT,
                  checkpoint_json TEXT,started_at TEXT,completed_at TEXT,created_at TEXT NOT NULL,
                  FOREIGN KEY(helper_id) REFERENCES helpers(helper_id),
                  UNIQUE(helper_id,attempt));
                CREATE TABLE IF NOT EXISTS helper_checkpoints(
                  checkpoint_id TEXT PRIMARY KEY,helper_id TEXT NOT NULL,activation_id TEXT NOT NULL,
                  sequence INTEGER NOT NULL,payload_json TEXT NOT NULL,created_at TEXT NOT NULL,
                  FOREIGN KEY(helper_id) REFERENCES helpers(helper_id),
                  FOREIGN KEY(activation_id) REFERENCES helper_activations(activation_id),
                  UNIQUE(helper_id,activation_id,sequence));
                CREATE TABLE IF NOT EXISTS helper_result_ingestions(
                  result_id TEXT PRIMARY KEY,helper_id TEXT NOT NULL,activation_id TEXT NOT NULL,
                  owner_scope TEXT NOT NULL,idempotency_key TEXT NOT NULL,payload_hash TEXT NOT NULL,
                  response_json TEXT NOT NULL,created_at TEXT NOT NULL,
                  FOREIGN KEY(helper_id) REFERENCES helpers(helper_id),
                  UNIQUE(helper_id,idempotency_key));
                CREATE TABLE IF NOT EXISTS helper_milestones(
                  milestone_id TEXT PRIMARY KEY,helper_id TEXT NOT NULL,activation_id TEXT NOT NULL,
                  parent_chain_id TEXT NOT NULL,parent_node_id TEXT,handoff_json TEXT NOT NULL,
                  status TEXT NOT NULL,created_at TEXT NOT NULL,
                  FOREIGN KEY(helper_id) REFERENCES helpers(helper_id),
                  UNIQUE(helper_id,activation_id));
                CREATE INDEX IF NOT EXISTS helpers_scope_created_idx
                  ON helpers(owner_scope,created_at,helper_id);
                CREATE INDEX IF NOT EXISTS helpers_parent_chain_idx
                  ON helpers(owner_scope,parent_chain_id,created_at,helper_id);
                CREATE INDEX IF NOT EXISTS helper_activations_helper_idx
                  ON helper_activations(helper_id,attempt);
                """
            )
            now = utc_now()
            for role, version, description in _CATALOG:
                connection.execute(
                    "INSERT OR IGNORE INTO helper_catalog"
                    "(work_role,version,status,description,capability_ceiling_json,created_at,updated_at) "
                    "VALUES(?,?,'ACTIVE',?,'[\"*\"]',?,?)",
                    (role, version, description, now, now),
                )

    def catalog(self, principal: Principal, include_inactive: bool = False) -> dict[str, Any]:
        del principal  # Catalog contains no tenant data.
        where = "" if include_inactive else "WHERE status='ACTIVE'"
        with self.store.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM helper_catalog {where} ORDER BY work_role,version DESC"
            ).fetchall()
        items = [
            {
                "work_role": row["work_role"],
                "version": row["version"],
                "status": row["status"],
                "description": row["description"],
                "capability_ceiling": _load(row["capability_ceiling_json"], []),
            }
            for row in rows
        ]
        return {"items": items, "next_cursor": None, "count": len(items)}

    def create(self, principal: Principal, request: dict[str, Any], *, connection=None) -> dict[str, Any]:
        owns_transaction = connection is None
        if not owns_transaction and not connection.in_transaction:
            raise ValueError("Helper handoff requires an existing owner transaction")
        if type(request) is not dict:
            raise DomainFault(422, "HELPER_REQUEST_INVALID", "validation", "Helper request must be an object")
        parent_chain_id = request.get("parent_chain_id")
        contract_slice = request.get("contract_slice")
        work_role = request.get("work_role")
        idempotency_key = request.get("idempotency_key")
        if not isinstance(parent_chain_id, str) or not parent_chain_id:
            raise DomainFault(422, "PARENT_CHAIN_REQUIRED", "validation", "parent_chain_id is required")
        if not isinstance(contract_slice, dict) or not contract_slice:
            raise DomainFault(422, "CONTRACT_SLICE_REQUIRED", "validation", "A non-empty ContractSlice is required")
        if not isinstance(work_role, str) or not work_role:
            raise DomainFault(422, "WORK_ROLE_REQUIRED", "validation", "work_role is required")
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise DomainFault(422, "IDEMPOTENCY_KEY_REQUIRED", "validation", "idempotency_key is required")

        helper_id = new_id("helper")
        helper_scope = request.get("scope") or f"{principal.owner_scope}/helpers/{helper_id}"
        if not isinstance(helper_scope, str) or not scope_contains(principal.owner_scope, helper_scope):
            raise DomainFault(403, "HELPER_SCOPE_DENIED", "authorization", "Helper scope exceeds the parent scope")
        requested = request.get("capabilities", list(principal.capabilities))
        if not isinstance(requested, list) or any(not isinstance(item, str) for item in requested):
            raise DomainFault(422, "HELPER_CAPABILITIES_INVALID", "validation", "capabilities must be strings")
        parent_caps = set(principal.capabilities)
        effective = sorted({item for item in requested if item in parent_caps and item != "system.operator"})
        denied = sorted(set(requested) - set(effective))
        parent_operation_id = request.get("parent_operation_id")
        parent_node_id = request.get("parent_node_id")
        self._assert_parent_links(principal, parent_operation_id, parent_chain_id, parent_node_id, connection=connection)

        request_basis = {
            "parent_operation_id": parent_operation_id,
            "parent_chain_id": parent_chain_id,
            "parent_node_id": parent_node_id,
            "contract_slice": contract_slice,
            "work_role": work_role,
            "scope": helper_scope if request.get("scope") else "<generated-child-scope>",
            "capabilities": requested,
        }
        request_hash = _hash(request_basis)
        now = utc_now()
        with self.store._write_lock, (self.store.connect() if owns_transaction else nullcontext(connection)) as connection:
            if owns_transaction:
                connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM helpers WHERE owner_scope=? AND idempotency_key=?",
                (principal.owner_scope, idempotency_key),
            ).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise DomainFault(409, "HELPER_IDEMPOTENCY_CONFLICT", "conflict", "Idempotency key was reused with a different request")
                view = self.get(principal, existing["helper_id"], connection=connection)
                view["deduplicated"] = True
                return view
            catalog = connection.execute(
                "SELECT * FROM helper_catalog WHERE work_role=? AND status='ACTIVE' ORDER BY version DESC LIMIT 1",
                (work_role,),
            ).fetchone()
            if not catalog:
                raise DomainFault(422, "WORK_ROLE_UNKNOWN", "validation", "work_role is not active in the helper catalog")
            activation_id = new_id("activation")
            tool_call_id = new_id("call")
            tool_call = {
                "kind": "ToolCall",
                "tool_call_id": tool_call_id,
                "tool": "agent.run",
                "arguments": {"helper_id": helper_id, "activation_id": activation_id, "attempt": 1},
            }
            connection.execute(
                "INSERT INTO helpers(helper_id,owner_scope,helper_scope,parent_operation_id,parent_chain_id,parent_node_id,"
                "work_role,catalog_version,contract_slice_json,effective_capabilities_json,denied_capabilities_json,"
                "idempotency_key,request_hash,status,version,attempt,current_activation_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'QUEUED',0,1,?,?,?)",
                (helper_id, principal.owner_scope, helper_scope, parent_operation_id, parent_chain_id, parent_node_id,
                 work_role, catalog["version"], _json(contract_slice), _json(effective), _json(denied),
                 idempotency_key, request_hash, activation_id, now, now),
            )
            connection.execute(
                "INSERT INTO helper_activations(activation_id,helper_id,attempt,status,tool_call_id,tool_call_json,created_at) "
                "VALUES(?,?,1,'QUEUED',?,?,?)",
                (activation_id, helper_id, tool_call_id, _json(tool_call), now),
            )
            payload = {
                "helper_id": helper_id,
                "activation_id": activation_id,
                "parent_operation_id": parent_operation_id,
                "parent_chain_id": parent_chain_id,
                "parent_node_id": parent_node_id,
                "child_node_id": parent_node_id,
                "helper_scope": helper_scope,
                "contract_slice": contract_slice,
                "task_id": contract_slice.get("task_id"),
                "work_role": work_role,
                "effective_capabilities": effective,
                "denied_capabilities": denied,
            }
            if parent_node_id:
                bound_child = connection.execute(
                    "SELECT parent_node_id FROM continuation_nodes WHERE node_id=? AND chain_id=? AND owner_scope=?",
                    (parent_node_id, parent_chain_id, principal.owner_scope),
                ).fetchone()
                payload["delegating_parent_node_id"] = bound_child["parent_node_id"] if bound_child else None
            self.store._append_event(connection, f"helper:{helper_id}", "helper.submitted", principal.principal_id, payload)
            self.store._append_event(connection, f"chain:{parent_chain_id}", "agent.delegated", principal.principal_id, payload)
            if owns_transaction:
                connection.commit()
        # A self-owned lease expired with its context; a borrowed transaction
        # must stay attached so the view includes the caller's uncommitted work.
        view = self.get(principal, helper_id, connection=None if owns_transaction else connection)
        view["deduplicated"] = False
        return view

    def create_retrieval_index_helper(self, principal: Principal,
                                      request: dict[str, Any]) -> dict[str, Any]:
        """Create the specialized helper envelope; execution stays on declared ports.

        This compatibility facade neither reads a document path nor invokes retrieval.
        It accepts only an immutable artifact handoff already classified
        ``index_required`` by ``src.application.projects``.
        """
        if not isinstance(request, dict):
            raise DomainFault(422, "INDEX_HELPER_REQUEST_INVALID", "validation", "Index helper request must be an object")
        exact = {"deployment_id", "owner_scope", "project_id", "workspace_root_id", "source_id",
                 "artifact_id", "artifact_version", "immutable_ref", "content_hash",
                 "domain_id", "classification", "classification_policy_version",
                 "correlation_id", "feed_receipt", "artifact_handoff_hash",
                 "canonical_workspace_root", "canonical_artifact_path",
                 "build_index_task", "parent_chain_id", "parent_node_id",
                 "parent_operation_id", "idempotency_key"}
        if set(request) - exact:
            raise DomainFault(422, "INDEX_HELPER_UNKNOWN_FIELD", "validation", "Index helper request has unknown fields")
        required = exact - {"parent_node_id", "parent_operation_id"}
        if any(key not in request for key in required) or request.get("classification") != "index_required":
            raise DomainFault(422, "INDEX_HELPER_CLASSIFICATION_REQUIRED", "validation",
                              "Only an exact index_required project document may use this helper")
        string_fields = ("deployment_id", "owner_scope", "project_id", "workspace_root_id", "source_id",
                         "domain_id", "correlation_id", "feed_receipt", "artifact_handoff_hash",
                         "canonical_workspace_root", "canonical_artifact_path", "parent_chain_id",
                         "idempotency_key")
        if any(type(request.get(key)) is not str or not request[key] for key in string_fields):
            raise DomainFault(422, "INDEX_HELPER_IDENTITY_INVALID", "validation",
                              "Index helper identities must be exact non-empty strings")
        if request["owner_scope"] != principal.owner_scope:
            raise DomainFault(403, "INDEX_HELPER_OWNER_MISMATCH", "forbidden", "Index helper owner scope is not authoritative")
        if type(request.get("classification_policy_version")) is not int or request["classification_policy_version"] < 1:
            raise DomainFault(422, "INDEX_HELPER_POLICY_INVALID", "validation", "Classification policy version must be an exact integer")
        immutable_ref = request.get("immutable_ref")
        artifact_id = request.get("artifact_id")
        artifact_version = request.get("artifact_version")
        content_hash = request.get("content_hash")
        if (type(artifact_id) is not str or not artifact_id or type(artifact_version) is not int
                or artifact_version < 1 or type(content_hash) is not str
                or re.fullmatch(r"[0-9a-f]{64}", content_hash) is None or type(immutable_ref) is not str
                or immutable_ref != f"artifact:{artifact_id}@{artifact_version}#sha256:{content_hash}"
                or "://" in immutable_ref):
            raise DomainFault(422, "INDEX_HELPER_SOURCE_NOT_IMMUTABLE", "validation",
                              "Index helper source must be an exact immutable artifact reference")
        task = request.get("build_index_task")
        task_keys = {"request_id", "source_id", "source_version", "domain_id", "index_policy_id",
                     "expected_version", "expected_activation_epoch", "expected_lease_epoch",
                     "fencing_token", "deadline_ms"}
        if type(task) is not dict or set(task) != task_keys:
            raise DomainFault(422, "INDEX_HELPER_TOOL_TASK_INVALID", "validation",
                              "build_index_task must match TOOL-RAG-01 exactly")
        if (type(task["request_id"]) is not str or task["request_id"] != request["correlation_id"]
                or type(task["source_id"]) is not str or task["source_id"] != request["source_id"]
                or type(task["source_version"]) is not int or task["source_version"] != artifact_version
                or type(task["domain_id"]) is not str or task["domain_id"] != request["domain_id"]
                or type(task["index_policy_id"]) is not str or not task["index_policy_id"]
                or any(type(task[key]) is not int or task[key] < 0 for key in
                       ("expected_version", "expected_activation_epoch", "expected_lease_epoch", "fencing_token"))
                or type(task["deadline_ms"]) is not int or not 100 <= task["deadline_ms"] <= 3_600_000):
            raise DomainFault(422, "INDEX_HELPER_TOOL_TASK_MISMATCH", "validation",
                              "build_index_task identities and guards must match the source request")
        root_value, artifact_path_value = request["canonical_workspace_root"], request["canonical_artifact_path"]
        path_type = PureWindowsPath if re.match(r"^[A-Za-z]:[\\/]", root_value) else PurePosixPath
        root_path, artifact_path = path_type(root_value), path_type(artifact_path_value)
        try:
            relative_path = artifact_path.relative_to(root_path)
        except ValueError:
            relative_path = None
        if (not root_path.is_absolute() or not artifact_path.is_absolute() or relative_path is None
                or not relative_path.parts or any(part in (".", "..") for part in root_path.parts + artifact_path.parts)):
            raise DomainFault(422, "INDEX_HELPER_ARTIFACT_OUTSIDE_ROOT", "validation",
                              "Canonical artifact path must be contained by the canonical workspace root")
        handoff = {"deployment_id": request["deployment_id"], "owner_scope": request["owner_scope"],
            "project_id": request["project_id"], "domain_id": request["domain_id"],
            "workspace_root_id": request["workspace_root_id"], "artifact_id": artifact_id,
            "artifact_version": artifact_version, "immutable_ref": immutable_ref, "content_hash": content_hash,
            "source_id": request["source_id"], "correlation_id": request["correlation_id"],
            "feed_receipt": request["feed_receipt"], "canonical_workspace_root": root_value,
            "canonical_artifact_path": artifact_path_value}
        if request["artifact_handoff_hash"] != _hash(handoff):
            raise DomainFault(422, "INDEX_HELPER_HANDOFF_HASH_MISMATCH", "validation",
                              "Artifact handoff hash does not match the closed handoff")
        delegated = {
            "parent_operation_id": request.get("parent_operation_id"),
            "parent_chain_id": request["parent_chain_id"],
            "parent_node_id": request.get("parent_node_id"),
            "work_role": "retrieval_index_builder",
            "idempotency_key": request["idempotency_key"],
            "capabilities": ["retrieval.source.read", "retrieval.index.write"],
            "contract_slice": {
                "task_id": task["request_id"],
                "contract_id": "TOOL-RAG-01",
                "source_id": request["source_id"],
                "project_id": request["project_id"],
                "deployment_id": request["deployment_id"],
                "owner_scope": request["owner_scope"],
                "domain_id": request["domain_id"],
                "correlation_id": request["correlation_id"],
                "feed_receipt": request["feed_receipt"],
                "workspace_root_id": request["workspace_root_id"],
                "artifact_handoff": {
                    "artifact_id": artifact_id, "artifact_version": artifact_version,
                    "immutable_ref": immutable_ref, "content_hash": content_hash,
                    "canonical_workspace_root": root_value,
                    "canonical_artifact_path": artifact_path_value,
                    "artifact_handoff_hash": request["artifact_handoff_hash"],
                },
                "build_index_task": task,
            },
        }
        return self.create(principal, delegated)

    @staticmethod
    def has_native_delegation_receipt(connection, owner_scope, helper_id, activation_id):
        return connection.execute("SELECT 1 FROM domain_events e, json_each(e.payload_json,'$.result.content.helpers') h "
            "WHERE e.event_type='helper.delegation_receipt_committed' "
            "AND json_extract(e.payload_json,'$.owner_scope')=? "
            "AND json_extract(h.value,'$.helper_id')=? AND json_extract(h.value,'$.current_activation_id')=? "
            "AND EXISTS(SELECT 1 FROM helpers current WHERE current.helper_id=? AND current.owner_scope=? "
            "AND current.parent_operation_id=e.correlation_id) LIMIT 1",
            (owner_scope,helper_id,activation_id,helper_id,owner_scope)).fetchone() is not None

    @staticmethod
    def native_recovery_authorized(store, connection, handle_id):
        """An original Helper admission, not body flags, authorizes recovery."""
        from . import runtime_ownership
        child = connection.execute("SELECT o.owner_scope,c.activation_epoch,c.checkpoint_json FROM operations o "
            "JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope "
            "WHERE o.handle_id=? AND o.kind='helper' AND o.status IN ('accepted','running')", (handle_id,)).fetchone()
        if child is None:
            return False
        body = json.loads(child['checkpoint_json']).get('body') or {}
        helper = connection.execute("SELECT * FROM helpers WHERE helper_id=? AND owner_scope=?",
            (body.get('helper_id'),child['owner_scope'])).fetchone()
        event = connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type='helper.native_recovery_admitted' ORDER BY stream_seq DESC LIMIT 1", (handle_id,)).fetchone()
        if helper is None or event is None:
            return False
        admission = json.loads(event[0])
        parent = runtime_ownership.read(store, connection, helper['parent_operation_id'])
        parent_context = runtime_ownership.current(store, helper['parent_operation_id'])
        if parent_context is None or not runtime_ownership.matches(store, connection, parent_context):
            return False
        previous = runtime_ownership.read(store, connection, handle_id)
        if (not runtime_ownership.live(parent) or previous is None or runtime_ownership.live(previous)
                or previous['status'] != 'ACTIVE' or helper['status'] != 'RUNNING'
                or admission.get('helper_id') != helper['helper_id']
                or admission.get('activation_id') != helper['current_activation_id']
                or body.get('_helper_activation_id') != helper['current_activation_id']
                or admission.get('parent_epoch') != parent['activation_epoch']
                or admission.get('parent_token_hash') != hashlib.sha256(parent['execution_token'].encode()).hexdigest()
                or admission.get('previous_child_token_hash') != hashlib.sha256(previous['execution_token'].encode()).hexdigest()
                or admission.get('previous_child_epoch') != child['activation_epoch']):
            return False
        try:
            HelperApplicationPort.assert_native_child_fence(connection, handle_id, child['owner_scope'])
        except DomainFault:
            return False
        return not store.uncertainty_response_facts(handle_id, child['owner_scope'], connection=connection)['renderer']['unknown_actions']

    def resume_native_attempt(self, principal, helper_id, expected_version):
        """Continue an unclosed agent.run attempt; do not create a retry attempt."""
        from . import runtime_ownership
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = self._helper_row(connection, principal, helper_id)
            if row['version'] != expected_version or row['status'] not in ('RUNNING','RECOVERABLE'):
                raise DomainFault(409,'HELPER_RECOVERY_CONFLICT','concurrency','Helper attempt is not recoverable at this version')
            activation_id = row['current_activation_id']
            handle = self.child_operation_id(helper_id, activation_id)
            if connection.execute('SELECT 1 FROM helper_result_ingestions WHERE helper_id=? AND activation_id=?',
                                  (helper_id,activation_id)).fetchone():
                raise DomainFault(409,'HELPER_ATTEMPT_CLOSED','concurrency','Original helper attempt already has an ingested result')
            parent_context = runtime_ownership.current(self.store, row['parent_operation_id'])
            if parent_context is None or not runtime_ownership.matches(self.store,connection,parent_context):
                raise DomainFault(409,'HELPER_PARENT_FENCED','concurrency','Only the current parent executor can resume its helper')
            parent = connection.execute("SELECT c.activation_epoch FROM operations o JOIN runtime_checkpoints c "
                "ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope WHERE o.handle_id=? AND o.owner_scope=? AND o.status='running'",
                (row['parent_operation_id'],principal.owner_scope)).fetchone()
            child = connection.execute("SELECT o.status,c.activation_epoch,c.checkpoint_json FROM operations o JOIN runtime_checkpoints c "
                "ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope WHERE o.handle_id=? AND o.owner_scope=? AND o.kind='helper'",
                (handle,principal.owner_scope)).fetchone()
            owner = runtime_ownership.read(self.store,connection,handle)
            if owner is None:
                # No original Runtime claim means no native worker was ever
                # admitted. Reconnect only an actual delegation with no effects;
                # never infer a dead executor merely from an absent thread.
                original = connection.execute('SELECT o.kind,o.owner_scope,o.status,c.checkpoint_json '
                    'FROM operations o LEFT JOIN runtime_checkpoints c ON c.handle_id=o.handle_id '
                    'WHERE o.handle_id=?',(handle,)).fetchone()
                facts = self.store.response_effect_snapshot(handle,principal.owner_scope,connection=connection)['facts']
                value = json.loads(original['checkpoint_json'] or '{}') if original else {}
                body = value.get('body') or {}
                if (parent is None or parent['activation_epoch']!=parent_context['activation_epoch']
                        or not self.has_native_delegation_receipt(connection,principal.owner_scope,helper_id,activation_id)
                        or original is not None and (original['owner_scope']!=principal.owner_scope
                            or original['kind']!='helper' or original['status']!='accepted')
                        or any(facts.get(key) for key in ('executions','workspace_writes','observations'))
                        or value.get('completed_tools')
                        or body and (body.get('helper_id')!=helper_id or body.get('_helper_activation_id')!=activation_id)):
                    raise DomainFault(409,'HELPER_INITIALIZATION_UNPROVEN','concurrency','Original helper initialization is not proven unexecuted')
                if body:
                    body['_helper_parent_epoch']=parent['activation_epoch']
                    connection.execute('UPDATE runtime_checkpoints SET checkpoint_json=? WHERE handle_id=?',(_json(value),handle))
                connection.execute("UPDATE helpers SET status='RUNNING',version=version+1,error_json=NULL,updated_at=? WHERE helper_id=?",(utc_now(),helper_id))
                connection.execute("UPDATE helper_activations SET status='RUNNING',runtime_instance_nonce=?,error_json=NULL,tool_result_json=NULL,completed_at=NULL WHERE activation_id=?",
                    (self.store.instance_nonce,activation_id))
                self.store._append_event(connection,'helper:'+helper_id,'helper.native_initialization_admitted',principal.principal_id,
                    {'helper_id':helper_id,'activation_id':activation_id,'child_operation_id':handle,
                     'parent_epoch':parent['activation_epoch'],'parent_token_hash':hashlib.sha256(parent_context['execution_token'].encode()).hexdigest(),
                     'original_runtime_claim_absent':True},correlation_id=handle)
                view=self.get(principal,helper_id,connection=connection)
                view['initialization_pending']=True
                return view
            if (parent is None or child is None or owner is None or runtime_ownership.live(owner)
                    or child['status'] not in ('accepted','running','completed')
                    or (child['status'] != 'completed' and owner['status'] != 'ACTIVE')
                    or parent['activation_epoch'] != parent_context['activation_epoch']):
                raise DomainFault(409,'HELPER_EXECUTOR_UNRESOLVED','concurrency','The original helper execution is live, closed or unproven')
            if self.store.uncertainty_response_facts(handle,principal.owner_scope,connection=connection)['renderer']['unknown_actions']:
                raise DomainFault(409,'HELPER_EFFECT_UNKNOWN','execution','Unknown helper effects require reconciliation')
            value=json.loads(child['checkpoint_json']);body=value.get('body') or {}
            if body.get('helper_id') != helper_id or body.get('_helper_activation_id') != activation_id:
                raise DomainFault(409,'HELPER_ACTIVATION_UNBOUND','concurrency','Original helper checkpoint binding differs')
            body['_helper_parent_epoch']=parent['activation_epoch']
            connection.execute('UPDATE runtime_checkpoints SET checkpoint_json=? WHERE handle_id=?',(_json(value),handle))
            connection.execute("UPDATE helpers SET status='RUNNING',version=version+1,error_json=NULL,updated_at=? WHERE helper_id=?",(utc_now(),helper_id))
            connection.execute("UPDATE helper_activations SET status='RUNNING',runtime_instance_nonce=?,error_json=NULL,completed_at=NULL WHERE activation_id=?",
                (self.store.instance_nonce,activation_id))
            self.assert_native_child_fence(connection,handle,principal.owner_scope)
            self.store._append_event(connection,'helper:'+helper_id,'helper.native_recovery_admitted',principal.principal_id,
                {'helper_id':helper_id,'activation_id':activation_id,'child_operation_id':handle,
                 'parent_epoch':parent['activation_epoch'],'parent_token_hash':hashlib.sha256(parent_context['execution_token'].encode()).hexdigest(),
                 'previous_child_epoch':child['activation_epoch'],'previous_child_token_hash':hashlib.sha256(owner['execution_token'].encode()).hexdigest()},
                correlation_id=handle)
        return self.get(principal,helper_id)

    def start(self, principal: Principal, helper_id: str, expected_version: int,
              worker_process: dict[str, Any] | None = None) -> dict[str, Any]:
        """Internal dispatcher claim; no process is launched by this port."""
        if worker_process is not None:
            if (not isinstance(worker_process, dict) or
                    not isinstance(worker_process.get("pid"), int) or worker_process["pid"] <= 0 or
                    not isinstance(worker_process.get("task_id"), str) or not worker_process["task_id"]):
                raise DomainFault(422, "HELPER_WORKER_PROCESS_INVALID", "validation",
                                  "Worker process requires a positive pid and task_id")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._helper_row(connection, principal, helper_id)
            if row["parent_operation_id"]:
                parent = connection.execute("SELECT status FROM operations WHERE handle_id=? AND owner_scope=?",
                    (row["parent_operation_id"], principal.owner_scope)).fetchone()
                if parent is None or parent["status"] not in {"accepted", "running"}:
                    raise DomainFault(409, "HELPER_PARENT_FENCED", "concurrency", "Helper parent is not active")
            if row["version"] != expected_version or row["status"] != "QUEUED":
                connection.rollback()
                raise DomainFault(409, "HELPER_START_CONFLICT", "conflict", "Helper is not claimable at this version")
            activation = connection.execute(
                "SELECT * FROM helper_activations WHERE activation_id=? AND helper_id=?",
                (row["current_activation_id"], helper_id),
            ).fetchone()
            now = utc_now()
            connection.execute(
                "UPDATE helper_activations SET status='RUNNING',runtime_instance_nonce=?,started_at=? WHERE activation_id=?",
                (self.store.instance_nonce, now, activation["activation_id"]),
            )
            connection.execute(
                "UPDATE helpers SET status='RUNNING',version=version+1,updated_at=? WHERE helper_id=?",
                (now, helper_id),
            )
            if row["parent_node_id"]:
                changed = connection.execute(
                    "UPDATE continuation_nodes SET state='RUNNING',version=version+1,attempt=attempt+1,updated_at=? "
                    "WHERE node_id=? AND chain_id=? AND owner_scope=? AND state='READY'",
                    (now, row["parent_node_id"], row["parent_chain_id"], principal.owner_scope),
                ).rowcount
                if changed != 1:
                    connection.rollback()
                    raise DomainFault(409, "HELPER_CONTINUATION_NOT_READY", "conflict",
                                      "Bound continuation child is not ready")
                self.store._append_event(
                    connection, f"chain:{row['parent_chain_id']}", "node.leased", principal.principal_id,
                    {"node_id": row["parent_node_id"], "helper_id": helper_id,
                     "activation_id": activation["activation_id"], "attempt": row["attempt"]},
                )
            tool_call = _load(activation["tool_call_json"], {})
            self.store._append_event(connection, f"helper:{helper_id}", "tool.called", principal.principal_id, tool_call)
            self.store._append_event(
                connection, f"helper:{helper_id}", "helper.activation.started", principal.principal_id,
                {"helper_id": helper_id, "activation_id": activation["activation_id"], "attempt": row["attempt"]},
            )
            if worker_process is not None:
                self.store._append_event(
                    connection, f"helper:{helper_id}", "helper.worker_process.started",
                    principal.principal_id,
                    {"helper_id": helper_id, "activation_id": activation["activation_id"],
                     "pid": worker_process["pid"], "task_id": worker_process["task_id"]},
                )
            connection.commit()
        return self.get(principal, helper_id)

    def record_worker_exit(self, principal: Principal, helper_id: str, request: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(request, dict):
            raise DomainFault(422, "HELPER_WORKER_EXIT_INVALID", "validation", "Worker exit must be an object")
        activation_id = request.get("activation_id")
        pid = request.get("pid")
        exit_code = request.get("exit_code")
        task_id = request.get("task_id")
        if (not isinstance(activation_id, str) or not activation_id or
                not isinstance(pid, int) or pid <= 0 or
                not isinstance(exit_code, int) or
                not isinstance(task_id, str) or not task_id):
            raise DomainFault(422, "HELPER_WORKER_EXIT_INVALID", "validation",
                              "Worker exit requires activation_id, pid, integer exit_code and task_id")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._helper_row(connection, principal, helper_id)
            activation = connection.execute(
                "SELECT activation_id FROM helper_activations WHERE activation_id=? AND helper_id=?",
                (activation_id, helper_id),
            ).fetchone()
            if not activation:
                connection.rollback()
                raise DomainFault(409, "HELPER_WORKER_ACTIVATION_MISMATCH", "conflict",
                                  "Worker exit does not match a Helper activation")
            payload = {"helper_id": helper_id, "activation_id": activation_id, "pid": pid,
                       "exit_code": exit_code, "task_id": task_id, "helper_status": row["status"]}
            self.store._append_event(connection, f"helper:{helper_id}",
                                     "helper.worker_process.exited", principal.principal_id, payload)
            connection.commit()
        return payload

    def list(self, principal: Principal, parent_chain_id: str | None = None,
             cursor: str | None = None, limit: int = 50) -> dict[str, Any]:
        limit = max(1, min(int(limit), 200))
        clauses = ["owner_scope=?"]
        params: list[Any] = [principal.owner_scope]
        if parent_chain_id:
            clauses.append("parent_chain_id=?")
            params.append(parent_chain_id)
        if cursor:
            try:
                cursor_created, cursor_id = cursor.split("|", 1)
            except ValueError as exc:
                raise DomainFault(422, "HELPER_CURSOR_INVALID", "validation", "Cursor is invalid") from exc
            clauses.append("(created_at>? OR (created_at=? AND helper_id>?))")
            params.extend([cursor_created, cursor_created, cursor_id])
        params.append(limit + 1)
        with self.store.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM helpers WHERE {' AND '.join(clauses)} ORDER BY created_at,helper_id LIMIT ?", params
            ).fetchall()
            selected = rows[:limit]
            items = [self._view(connection, row, include_history=False) for row in selected]
        next_cursor = None
        if len(rows) > limit and selected:
            next_cursor = f"{selected[-1]['created_at']}|{selected[-1]['helper_id']}"
        return {"items": items, "next_cursor": next_cursor, "count": len(items)}

    def get(self, principal: Principal, helper_id: str, *, connection=None) -> dict[str, Any]:
        with (self.store.connect() if connection is None else nullcontext(connection)) as connection:
            row = self._helper_row(connection, principal, helper_id)
            return self._view(connection, row, include_history=True)

    def cancel(self, principal: Principal, helper_id: str, expected_version: int,
               reason: str = "canceled") -> dict[str, Any]:
        if not isinstance(reason, str) or not reason.strip():
            raise DomainFault(422, "HELPER_CANCEL_REASON_REQUIRED", "validation", "Cancellation reason is required")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._helper_row(connection, principal, helper_id)
            if row["version"] != expected_version:
                connection.rollback()
                raise DomainFault(409, "HELPER_VERSION_CONFLICT", "conflict", "Helper version is stale")
            if row["status"] in _TERMINAL:
                connection.rollback()
                raise DomainFault(409, "HELPER_TERMINAL", "conflict", "Terminal helper cannot be canceled")
            activation = connection.execute(
                "SELECT * FROM helper_activations WHERE activation_id=?", (row["current_activation_id"],)
            ).fetchone()
            now = utc_now()
            tool_result = {
                "kind": "ToolResult", "tool_call_id": activation["tool_call_id"],
                "status": "canceled", "output": {"reason": reason},
            }
            connection.execute(
                "UPDATE helper_activations SET status='CANCELED',tool_result_json=?,completed_at=? WHERE activation_id=?",
                (_json(tool_result), now, activation["activation_id"]),
            )
            connection.execute(
                "UPDATE helpers SET status='CANCELED',version=version+1,updated_at=? WHERE helper_id=?",
                (now, helper_id),
            )
            if row["parent_node_id"]:
                connection.execute(
                    "UPDATE continuation_nodes SET state='CANCELED',version=version+1,updated_at=? "
                    "WHERE node_id=? AND chain_id=? AND owner_scope=? AND state NOT IN ('SUCCEEDED','CANCELED')",
                    (now, row["parent_node_id"], row["parent_chain_id"], principal.owner_scope),
                )
            if activation["status"] == "RUNNING":
                self._cancel_child(connection, row, activation["activation_id"],
                    {"code":"HELPER_CANCELED","category":"runtime","message":reason},now)
                self.store._append_event(connection, f"helper:{helper_id}", "tool.result", principal.principal_id, tool_result)
            self.store._append_event(
                connection, f"helper:{helper_id}", "helper.canceled", principal.principal_id,
                {"helper_id": helper_id, "activation_id": activation["activation_id"], "reason": reason},
            )
            connection.commit()
        fences = self._interrupt_child_resources(principal, row, activation["activation_id"], "cancel", reason)
        result = self.get(principal, helper_id)
        result["resource_fences"] = fences
        return result

    def retry(self, principal: Principal, helper_id: str, expected_version: int,
              checkpoint_id: str | None = None) -> dict[str, Any]:
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._helper_row(connection, principal, helper_id)
            if row["version"] != expected_version or row["status"] not in _RETRYABLE:
                connection.rollback()
                raise DomainFault(409, "HELPER_RETRY_CONFLICT", "conflict", "Helper is not retryable at this version")
            checkpoint = None
            if checkpoint_id:
                checkpoint = connection.execute(
                    "SELECT * FROM helper_checkpoints WHERE checkpoint_id=? AND helper_id=?",
                    (checkpoint_id, helper_id),
                ).fetchone()
                if not checkpoint:
                    connection.rollback()
                    raise DomainFault(404, "HELPER_CHECKPOINT_NOT_FOUND", "not_found", "Checkpoint was not found")
            attempt = row["attempt"] + 1
            activation_id, tool_call_id, now = new_id("activation"), new_id("call"), utc_now()
            tool_call = {
                "kind": "ToolCall", "tool_call_id": tool_call_id, "tool": "agent.run",
                "arguments": {"helper_id": helper_id, "activation_id": activation_id, "attempt": attempt,
                              "checkpoint_id": checkpoint_id},
            }
            checkpoint_json = checkpoint["payload_json"] if checkpoint else row["checkpoint_json"]
            connection.execute(
                "INSERT INTO helper_activations(activation_id,helper_id,attempt,status,tool_call_id,tool_call_json,checkpoint_json,created_at) "
                "VALUES(?,?,?,'QUEUED',?,?,?,?)",
                (activation_id, helper_id, attempt, tool_call_id, _json(tool_call), checkpoint_json, now),
            )
            connection.execute(
                "UPDATE helpers SET status='QUEUED',version=version+1,attempt=?,current_activation_id=?,"
                "checkpoint_json=?,result_json=NULL,error_json=NULL,updated_at=? WHERE helper_id=?",
                (attempt, activation_id, checkpoint_json, now, helper_id),
            )
            if row["parent_node_id"]:
                connection.execute(
                    "UPDATE continuation_nodes SET state='READY',version=version+1,activation_epoch=activation_epoch+1,"
                    "checkpoint_json=?,updated_at=? WHERE node_id=? AND chain_id=? AND owner_scope=?",
                    (checkpoint_json, now, row["parent_node_id"], row["parent_chain_id"], principal.owner_scope),
                )
            self.store._append_event(
                connection, f"helper:{helper_id}", "helper.retry.queued", principal.principal_id,
                {"helper_id": helper_id, "activation_id": activation_id, "attempt": attempt,
                 "checkpoint_id": checkpoint_id},
            )
            connection.commit()
        return self.get(principal, helper_id)

    def ingest_result(self, principal: Principal, helper_id: str, request: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(request, dict):
            raise DomainFault(422, "HELPER_RESULT_INVALID", "validation", "Result must be an object")
        result_id = request.get("result_id")
        idempotency_key = request.get("idempotency_key") or result_id
        activation_id = request.get("activation_id")
        expected_version = request.get("expected_version")
        outcome = str(request.get("outcome", "")).upper()
        if not all(isinstance(value, str) and value for value in (result_id, idempotency_key, activation_id)):
            raise DomainFault(422, "HELPER_RESULT_ID_REQUIRED", "validation", "result_id, activation_id and idempotency key are required")
        if outcome not in {"SUCCEEDED", "FAILED", "PARTIAL", "WAITING"}:
            raise DomainFault(422, "HELPER_OUTCOME_INVALID", "validation", "Result outcome is invalid")
        payload_hash = _hash(request)
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                "SELECT * FROM helper_result_ingestions WHERE helper_id=? AND idempotency_key=?",
                (helper_id, idempotency_key),
            ).fetchone()
            if prior:
                helper = self._helper_row(connection, principal, helper_id)
                del helper
                if prior["payload_hash"] != payload_hash:
                    connection.rollback()
                    raise DomainFault(409, "HELPER_RESULT_IDEMPOTENCY_CONFLICT", "conflict", "Result key was reused with different content")
                response = _load(prior["response_json"], {})
                response["deduplicated"] = True
                connection.rollback()
                return response
            row = self._helper_row(connection, principal, helper_id)
            if row["version"] != expected_version or row["current_activation_id"] != activation_id:
                connection.rollback()
                raise DomainFault(409, "HELPER_RESULT_FENCE_STALE", "conflict", "Helper version or activation is stale")
            activation = connection.execute(
                "SELECT * FROM helper_activations WHERE activation_id=? AND helper_id=?", (activation_id, helper_id)
            ).fetchone()
            if not activation or activation["status"] != "RUNNING":
                connection.rollback()
                raise DomainFault(409, "HELPER_ACTIVATION_NOT_RUNNING", "conflict", "Activation is not running")
            tool_result = request.get("tool_result")
            if not isinstance(tool_result, dict) or tool_result.get("kind") != "ToolResult":
                connection.rollback()
                raise DomainFault(422, "TOOL_RESULT_REQUIRED", "validation", "Every helper call must end with a ToolResult")
            if tool_result.get("tool_call_id") != activation["tool_call_id"]:
                connection.rollback()
                raise DomainFault(409, "TOOL_RESULT_CALL_MISMATCH", "conflict", "ToolResult does not pair with the activation ToolCall")
            error = request.get("error")
            checkpoint_payload = request.get("checkpoint")
            handoff = request.get("handoff")
            if outcome == "FAILED":
                if not isinstance(error, dict) or not all(isinstance(error.get(key), str) and error.get(key) for key in ("code", "category", "message")):
                    connection.rollback()
                    raise DomainFault(422, "HELPER_ERROR_REQUIRED", "validation", "Failed result requires a structured error")
                if tool_result.get("status") not in {"error", "failed"}:
                    connection.rollback()
                    raise DomainFault(422, "FAILED_TOOL_RESULT_INVALID", "validation", "Failed call requires an error ToolResult")
            if outcome in {"PARTIAL", "WAITING"} and (not isinstance(checkpoint_payload, dict) or not checkpoint_payload):
                connection.rollback()
                raise DomainFault(422, "HELPER_CHECKPOINT_REQUIRED", "validation", "Incomplete result requires a checkpoint")
            if outcome == "SUCCEEDED":
                if not isinstance(handoff, dict):
                    connection.rollback()
                    raise DomainFault(422, "HANDOFF_RESULT_REQUIRED", "validation", "Success requires a structured HandoffResult")
                evidence = handoff.get("evidence")
                artifacts = handoff.get("artifacts", [])
                facts = handoff.get("facts")
                if not isinstance(evidence, list) or not evidence or not isinstance(artifacts, list) or not isinstance(facts, dict):
                    connection.rollback()
                    raise DomainFault(422, "HANDOFF_RESULT_INVALID", "validation", "HandoffResult requires facts, artifacts and evidence")
                if tool_result.get("status") not in {"ok", "succeeded"}:
                    connection.rollback()
                    raise DomainFault(422, "SUCCESS_TOOL_RESULT_INVALID", "validation", "Successful call requires an ok ToolResult")
                native = [item for item in evidence if isinstance(item,dict) and item.get("kind") == "native_model_execution"]
                child_id = self.child_operation_id(helper_id, activation_id)
                native_bound = connection.execute("SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?",
                    (child_id,principal.owner_scope)).fetchone()
                if native or native_bound:
                    self.assert_native_child_fence(connection,child_id,principal.owner_scope)
                    child = connection.execute("SELECT status,result_json FROM operations WHERE handle_id=? AND owner_scope=?",
                        (child_id,principal.owner_scope)).fetchone()
                    result = _load(child["result_json"],{}) if child else {}
                    output = result.get("output")
                    actual_facts = result.get("evidence") or []
                    from src.adapters.sqlite.v5_runtime.native_workgraph import NativeWorkGraphPort
                    successful = [fact for fact in actual_facts if NativeWorkGraphPort.durable_fact(connection,child_id,principal.owner_scope,fact)]
                    expected_tool_facts = [{"kind":"native_tool_fact","attempt_id":fact.get("attempt_id"),
                        "tool_id":fact.get("canonical_tool_id"),"evidence_refs":fact.get("evidence_refs") or []} for fact in successful]
                    valid = (len(native)==1 and child is not None and child["status"]=="completed"
                        and isinstance(output,str) and native[0].get("child_operation_id")==child_id
                        and native[0].get("activation_id")==activation_id
                        and native[0].get("output_sha256")==hashlib.sha256(output.encode()).hexdigest()
                        and facts.get("output")==output and facts.get("child_operation_id")==child_id
                        and facts.get("tool_count")==len(actual_facts)
                        and facts.get("external_work_verified")==bool(successful)
                        and artifacts==(result.get("artifacts") or [])
                        and evidence[1:]==expected_tool_facts)
                    if not valid:
                        raise DomainFault(409,"HELPER_NATIVE_EVIDENCE_INVALID","validation","Native helper handoff does not match its committed execution")

            now = utc_now()
            milestone_id = new_id("milestone") if outcome == "SUCCEEDED" else None
            checkpoint_id = None
            if isinstance(checkpoint_payload, dict) and checkpoint_payload:
                checkpoint_id = new_id("checkpoint")
                sequence = connection.execute(
                    "SELECT COALESCE(MAX(sequence),0)+1 FROM helper_checkpoints WHERE helper_id=? AND activation_id=?",
                    (helper_id, activation_id),
                ).fetchone()[0]
                connection.execute(
                    "INSERT INTO helper_checkpoints VALUES(?,?,?,?,?,?)",
                    (checkpoint_id, helper_id, activation_id, sequence, _json(checkpoint_payload), now),
                )
                self.store._append_event(
                    connection, f"helper:{helper_id}", "checkpoint.written", principal.principal_id,
                    {"helper_id": helper_id, "activation_id": activation_id,
                     "checkpoint_id": checkpoint_id, "checkpoint": checkpoint_payload},
                )
            result_value = handoff if outcome == "SUCCEEDED" else request.get("result")
            # Native budget use and typed ceiling lineage belong to the helper
            # owner, not the incoming result checkpoint. Preserve them through
            # completion and never accept a replacement supplied by a result.
            activation_checkpoint = dict(checkpoint_payload or {})
            prior_activation_checkpoint = _load(activation["checkpoint_json"], {}) or {}
            for native_key in ("native_usage", "native_budget_lineage", "native_f3_binding"):
                activation_checkpoint.pop(native_key, None)
                if native_key in prior_activation_checkpoint:
                    activation_checkpoint[native_key] = prior_activation_checkpoint[native_key]
            connection.execute(
                "UPDATE helper_activations SET status=?,tool_result_json=?,error_json=?,checkpoint_json=?,completed_at=? "
                "WHERE activation_id=?",
                (outcome, _json(tool_result), _json(error) if error else None,
                 _json(activation_checkpoint) if activation_checkpoint else None, now, activation_id),
            )
            connection.execute(
                "UPDATE helpers SET status=?,version=version+1,checkpoint_json=?,result_json=?,error_json=?,updated_at=? "
                "WHERE helper_id=?",
                (outcome, _json(checkpoint_payload) if checkpoint_payload else row["checkpoint_json"],
                 _json(result_value) if result_value is not None else None, _json(error) if error else None,
                 now, helper_id),
            )
            terminal_parent_node_id = row["parent_node_id"]
            terminal_activation_epoch = None
            terminal_task_id = (_load(row["contract_slice_json"], {}) or {}).get("task_id")
            if row["parent_node_id"]:
                child = connection.execute(
                    "SELECT * FROM continuation_nodes WHERE node_id=? AND chain_id=? AND owner_scope=?",
                    (row["parent_node_id"], row["parent_chain_id"], principal.owner_scope),
                ).fetchone()
                if not child or child["state"] != "RUNNING":
                    connection.rollback()
                    raise DomainFault(409, "HELPER_CONTINUATION_FENCE_STALE", "conflict",
                                      "Bound continuation child is not running")
                terminal_activation_epoch = child["activation_epoch"]
                child_state = "SUCCEEDED" if outcome == "SUCCEEDED" else outcome
                connection.execute(
                    "UPDATE continuation_nodes SET state=?,version=version+1,checkpoint_json=?,result_json=?,updated_at=? "
                    "WHERE node_id=? AND version=? AND state='RUNNING'",
                    (child_state, _json(checkpoint_payload) if checkpoint_payload else child["checkpoint_json"],
                     _json(result_value) if result_value is not None else None, now,
                     child["node_id"], child["version"]),
                )
                connection.execute(
                    "UPDATE continuation_chains SET version=version+1,updated_at=? "
                    "WHERE chain_id=? AND owner_scope=?",
                    (now, row["parent_chain_id"], principal.owner_scope),
                )
                if outcome == "SUCCEEDED":
                    continuation_evidence = list(handoff["evidence"]) + [
                        {"kind": "artifact", "ref": artifact} for artifact in handoff["artifacts"]
                    ]
                    connection.execute(
                        "INSERT INTO continuation_milestones VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (milestone_id, row["parent_chain_id"], child["node_id"], "handoff", "COMMITTED",
                         _json(handoff["facts"]), _json(continuation_evidence), "[]", None, now),
                    )
                    self.store._append_event(
                        connection, f"chain:{row['parent_chain_id']}", "node.succeeded", principal.principal_id,
                        {"node_id": child["node_id"], "helper_id": helper_id,
                         "activation_id": activation_id, "activation_epoch": child["activation_epoch"]},
                    )
            self.store._append_event(connection, f"helper:{helper_id}", "tool.result", principal.principal_id, tool_result)
            if error:
                self.store._append_event(connection, f"helper:{helper_id}", "helper.error", principal.principal_id, error)
            self.store._append_event(
                connection, f"helper:{helper_id}", "activation.completed", principal.principal_id,
                {"helper_id": helper_id, "activation_id": activation_id, "outcome": outcome,
                 "checkpoint_id": checkpoint_id, "milestone_handoff": outcome == "SUCCEEDED",
                 "parent_node_id": terminal_parent_node_id,
                 "activation_epoch": terminal_activation_epoch, "task_id": terminal_task_id},
            )
            if outcome == "SUCCEEDED":
                connection.execute(
                    "INSERT INTO helper_milestones VALUES(?,?,?,?,?,?, 'COMMITTED',?)",
                    (milestone_id, helper_id, activation_id, row["parent_chain_id"], row["parent_node_id"], _json(handoff), now),
                )
                handoff_event = {
                    "helper_id": helper_id, "activation_id": activation_id, "milestone_id": milestone_id,
                    "parent_node_id": row["parent_node_id"], "handoff": handoff,
                }
                self.store._append_event(connection, f"helper:{helper_id}", "milestone.handoff", principal.principal_id, handoff_event)
                self.store._append_event(connection, f"chain:{row['parent_chain_id']}", "milestone.handoff", principal.principal_id, handoff_event)
            output_items = [tool_result]
            if error:
                output_items.append({"kind": "Error", **error})
            if checkpoint_id:
                output_items.append({"kind": "Checkpoint", "checkpoint_id": checkpoint_id,
                                     "payload": checkpoint_payload})
            response = {
                "helper_id": helper_id, "activation_id": activation_id, "status": outcome,
                "version": row["version"] + 1, "checkpoint_id": checkpoint_id,
                "milestone_id": milestone_id, "parent_node_id": terminal_parent_node_id,
                "activation_epoch": terminal_activation_epoch, "task_id": terminal_task_id,
                "output_items": output_items, "deduplicated": False,
            }
            connection.execute(
                "INSERT INTO helper_result_ingestions VALUES(?,?,?,?,?,?,?,?)",
                (result_id, helper_id, activation_id, principal.owner_scope, idempotency_key,
                 payload_hash, _json(response), now),
            )
            connection.commit()
        return response

    def recovery_view(self, principal: Principal) -> dict[str, Any]:
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM helpers WHERE owner_scope=? AND status IN ('QUEUED','RUNNING','WAITING','RECOVERABLE') "
                "ORDER BY updated_at,helper_id",
                (principal.owner_scope,),
            ).fetchall()
            items = [self._view(connection, row, include_history=True) for row in rows]
        return {"items": items, "count": len(items), "runtime_instance_nonce": self.store.instance_nonce}

    def _recover_stale_running_activations(self) -> None:
        now = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            orphaned = connection.execute(
                "SELECT h.helper_id,h.owner_scope,h.parent_operation_id,h.parent_chain_id,h.parent_node_id,"
                "a.activation_id,a.tool_call_id,p.status AS parent_status "
                "FROM helpers h JOIN helper_activations a ON a.activation_id=h.current_activation_id "
                "JOIN operations p ON p.handle_id=h.parent_operation_id "
                "WHERE h.status IN ('RUNNING','RECOVERABLE') "
                "AND p.status IN ('completed','failed','canceled','unknown','partial')"
            ).fetchall()
            for row in orphaned:
                error = {
                    "code": "HELPER_PARENT_TERMINAL", "category": "runtime",
                    "message": "The parent operation became terminal before this helper completed",
                    "retryable": False, "parent_status": row["parent_status"],
                }
                tool_result = {
                    "kind": "ToolResult", "tool_call_id": row["tool_call_id"],
                    "status": "canceled", "output": {"error": error},
                }
                connection.execute(
                    "UPDATE helper_activations SET status='CANCELED',tool_result_json=?,error_json=?,completed_at=? "
                    "WHERE activation_id=?", (_json(tool_result), _json(error), now, row["activation_id"]),
                )
                connection.execute(
                    "UPDATE helpers SET status='CANCELED',version=version+1,error_json=?,updated_at=? "
                    "WHERE helper_id=?", (_json(error), now, row["helper_id"]),
                )
                if row["parent_node_id"]:
                    connection.execute(
                        "UPDATE continuation_nodes SET state='CANCELED',version=version+1,updated_at=? "
                        "WHERE node_id=? AND chain_id=? AND owner_scope=? "
                        "AND state NOT IN ('SUCCEEDED','CANCELED')",
                        (now, row["parent_node_id"], row["parent_chain_id"], row["owner_scope"]),
                    )
                self._cancel_child(connection,row,row["activation_id"],error,now)
                self.store._append_event(
                    connection, f"helper:{row['helper_id']}", "helper.canceled",
                    "system:recovery", {"reason": "parent_terminal", **error},
                )
            rows = connection.execute(
                "SELECT h.helper_id,h.owner_scope,h.parent_chain_id,a.activation_id,a.runtime_instance_nonce,a.tool_call_id "
                "FROM helpers h JOIN helper_activations a ON a.activation_id=h.current_activation_id "
                "WHERE h.status='RUNNING' AND a.status='RUNNING' "
                "AND (h.parent_operation_id IS NULL OR NOT EXISTS (SELECT 1 FROM operations p "
                "WHERE p.handle_id=h.parent_operation_id AND p.status IN "
                "('completed','failed','canceled','unknown','partial'))) "
                "AND COALESCE(a.runtime_instance_nonce,'')<>?",
                (self.store.instance_nonce,),
            ).fetchall()
            for row in rows:
                # Native child execution death is proven by its original token
                # lease, never by a backend nonce. Its unclosed attempt is
                # resumed only from the currently owning parent's Runtime.
                native_child = connection.execute("SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=? AND kind='helper'",
                    (self.child_operation_id(row['helper_id'],row['activation_id']),row['owner_scope'])).fetchone()
                if native_child or self.has_native_delegation_receipt(
                        connection,row["owner_scope"],row["helper_id"],row["activation_id"]):
                    continue
                error = {
                    "code": "HELPER_RUNTIME_RESTARTED", "category": "runtime",
                    "message": "The helper activation owner exited before a terminal result",
                    "retryable": True,
                }
                tool_result = {
                    "kind": "ToolResult", "tool_call_id": row["tool_call_id"], "status": "error",
                    "output": {"error": error, "recovery": "retry_required"},
                }
                connection.execute(
                    "UPDATE helper_activations SET status='RECOVERABLE',tool_result_json=?,error_json=?,completed_at=? "
                    "WHERE activation_id=?",
                    (_json(tool_result), _json(error), now, row["activation_id"]),
                )
                connection.execute(
                    "UPDATE helpers SET status='RECOVERABLE',version=version+1,updated_at=? WHERE helper_id=?",
                    (now, row["helper_id"]),
                )
                self.store._append_event(
                    connection, f"helper:{row['helper_id']}", "tool.result", "system:recovery", tool_result,
                )
                self.store._append_event(
                    connection, f"helper:{row['helper_id']}", "helper.error", "system:recovery", error,
                )
                self.store._append_event(
                    connection, f"helper:{row['helper_id']}", "helper.recovery.required", "system:recovery",
                    {"helper_id": row["helper_id"], "activation_id": row["activation_id"],
                     "previous_instance_nonce": row["runtime_instance_nonce"],
                     "current_instance_nonce": self.store.instance_nonce},
                )
            connection.commit()

    def _assert_parent_links(self, principal: Principal, parent_operation_id: Any,
                             parent_chain_id: str, parent_node_id: Any, *, connection=None) -> None:
        if parent_operation_id is not None and not isinstance(parent_operation_id, str):
            raise DomainFault(422, "PARENT_OPERATION_INVALID", "validation", "parent_operation_id must be a string")
        if parent_node_id is not None and not isinstance(parent_node_id, str):
            raise DomainFault(422, "PARENT_NODE_INVALID", "validation", "parent_node_id must be a string")
        with (self.store.connect() if connection is None else nullcontext(connection)) as connection:
            if parent_operation_id:
                operation = connection.execute(
                    "SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?",
                    (parent_operation_id, principal.owner_scope),
                ).fetchone()
                if not operation:
                    raise DomainFault(404, "PARENT_OPERATION_NOT_FOUND", "not_found", "Parent operation was not found")
            table_names = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('continuation_chains','continuation_nodes')"
            ).fetchall()}
            if "continuation_chains" in table_names:
                chain = connection.execute(
                    "SELECT 1 FROM continuation_chains WHERE chain_id=? AND owner_scope=?",
                    (parent_chain_id, principal.owner_scope),
                ).fetchone()
                if not chain:
                    raise DomainFault(404, "PARENT_CHAIN_NOT_FOUND", "not_found", "Parent continuation was not found")
            if parent_node_id and "continuation_nodes" in table_names:
                node = connection.execute(
                    "SELECT 1 FROM continuation_nodes WHERE node_id=? AND chain_id=? AND owner_scope=?",
                    (parent_node_id, parent_chain_id, principal.owner_scope),
                ).fetchone()
                if not node:
                    raise DomainFault(404, "PARENT_NODE_NOT_FOUND", "not_found", "Parent continuation node was not found")

    @staticmethod
    def _helper_row(connection, principal: Principal, helper_id: str):
        row = connection.execute(
            "SELECT * FROM helpers WHERE helper_id=? AND owner_scope=?",
            (helper_id, principal.owner_scope),
        ).fetchone()
        if not row:
            raise DomainFault(404, "HELPER_NOT_FOUND", "not_found", "Helper was not found")
        return row

    @staticmethod
    def _view(connection, row, include_history: bool) -> dict[str, Any]:
        activation = connection.execute(
            "SELECT * FROM helper_activations WHERE activation_id=?", (row["current_activation_id"],)
        ).fetchone()
        view = {
            "helper_id": row["helper_id"], "owner_scope": row["owner_scope"],
            "scope": row["helper_scope"], "parent_operation_id": row["parent_operation_id"],
            "parent_chain_id": row["parent_chain_id"], "parent_node_id": row["parent_node_id"],
            "work_role": row["work_role"], "catalog_version": row["catalog_version"],
            "contract_slice": _load(row["contract_slice_json"], {}),
            "effective_capabilities": _load(row["effective_capabilities_json"], []),
            "denied_capabilities": _load(row["denied_capabilities_json"], []),
            "status": row["status"], "version": row["version"], "attempt": row["attempt"],
            "current_activation_id": row["current_activation_id"],
            "checkpoint": _load(row["checkpoint_json"]), "result": _load(row["result_json"]),
            "error": _load(row["error_json"]), "created_at": row["created_at"], "updated_at": row["updated_at"],
        }
        if activation:
            view["activation"] = {
                "activation_id": activation["activation_id"], "attempt": activation["attempt"],
                "status": activation["status"], "tool_call": _load(activation["tool_call_json"], {}),
                "tool_result": _load(activation["tool_result_json"]),
                "started_at": activation["started_at"], "completed_at": activation["completed_at"],
            }
        if include_history:
            activations = connection.execute(
                "SELECT * FROM helper_activations WHERE helper_id=? ORDER BY attempt", (row["helper_id"],)
            ).fetchall()
            view["activation_history"] = [
                {"activation_id": item["activation_id"], "attempt": item["attempt"], "status": item["status"],
                 "tool_call": _load(item["tool_call_json"], {}), "tool_result": _load(item["tool_result_json"]),
                 "error": _load(item["error_json"]), "checkpoint": _load(item["checkpoint_json"]),
                 "started_at": item["started_at"], "completed_at": item["completed_at"]}
                for item in activations
            ]
            milestones = connection.execute(
                "SELECT * FROM helper_milestones WHERE helper_id=? ORDER BY created_at", (row["helper_id"],)
            ).fetchall()
            view["milestones"] = [
                {"milestone_id": item["milestone_id"], "activation_id": item["activation_id"],
                 "status": item["status"], "handoff": _load(item["handoff_json"], {}),
                 "created_at": item["created_at"]}
                for item in milestones
            ]
        return view


# Integration-friendly name matching the other backend service modules.
HelperManagementService = HelperApplicationPort
