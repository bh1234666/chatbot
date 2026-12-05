from __future__ import annotations

from contextlib import nullcontext

import json
from datetime import datetime, timezone
from typing import Any

from .domain import DomainFault, Principal, Store, new_id, utc_now
from .continuation_recovery import ContinuationRecoveryMethods


class ContinuationService(ContinuationRecoveryMethods):
    def __init__(self, store: Store):
        self.store = store
        with store.connect() as connection:
            connection.executescript("""
            CREATE TABLE IF NOT EXISTS continuation_chains(
              chain_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,
              contract_json TEXT NOT NULL,root_node_id TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS continuation_nodes(
              node_id TEXT PRIMARY KEY,chain_id TEXT NOT NULL,parent_node_id TEXT,owner_scope TEXT NOT NULL,
              kind TEXT NOT NULL,state TEXT NOT NULL,version INTEGER NOT NULL,activation_epoch INTEGER NOT NULL,
              attempt INTEGER NOT NULL,contract_slice_json TEXT NOT NULL,dependencies_json TEXT NOT NULL,
              checkpoint_json TEXT,result_json TEXT,wake_id TEXT,updated_at TEXT NOT NULL,
              FOREIGN KEY(chain_id) REFERENCES continuation_chains(chain_id));
            CREATE TABLE IF NOT EXISTS continuation_milestones(
              milestone_id TEXT PRIMARY KEY,chain_id TEXT NOT NULL,node_id TEXT NOT NULL,type TEXT NOT NULL,
              status TEXT NOT NULL,facts_json TEXT NOT NULL,evidence_json TEXT NOT NULL,parents_json TEXT NOT NULL,
              supersedes TEXT,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS continuation_wakes(
              wake_id TEXT PRIMARY KEY,chain_id TEXT NOT NULL,node_id TEXT NOT NULL,kind TEXT NOT NULL,
              match_key TEXT NOT NULL,once_flag INTEGER NOT NULL,expires_at TEXT,dedupe_key TEXT NOT NULL,
              status TEXT NOT NULL,registered_epoch INTEGER NOT NULL,fired_at TEXT,
              UNIQUE(chain_id,node_id,dedupe_key));
            -- Recovery polls only live associations, never the terminal ledger.
            CREATE INDEX IF NOT EXISTS continuation_runtime_recovery_pending_v1
              ON continuation_runtime_bindings(deployment_id,updated_at,handle_id,owner_scope,status)
              WHERE status IN ('BOUND','WAITING','READY','CONSUMING');
            """)

    def command(self, principal: Principal, handle_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
        action = arguments.get("action")
        required_by_action = {
            "create": (),
            "fork": ("chain_id", "parent_node_id", "branches"),
            "claim": ("node_id", "expected_version"),
            "freeze": ("node_id", "expected_version", "activation_epoch", "checkpoint"),
            "wake": ("wake_id", "match_key"),
            "complete": ("node_id", "expected_version", "activation_epoch", "result", "milestone"),
            "partial": ("node_id", "expected_version", "activation_epoch", "checkpoint"),
            "fail": ("node_id", "expected_version", "activation_epoch", "checkpoint"),
            "merge": ("chain_id", "parent_node_id", "child_node_ids", "resolutions"),
            "view": ("chain_id",),
        }
        if action not in required_by_action:
            raise DomainFault(422, "CONTINUATION_ACTION_INVALID", "validation",
                              "Continuation action is invalid")
        missing = [name for name in required_by_action[action]
                   if name not in arguments or arguments[name] is None
                   or isinstance(arguments[name], str) and not arguments[name].strip()]
        if missing:
            raise DomainFault(
                422, "CONTINUATION_ARGUMENT_REQUIRED", "validation",
                "Continuation action is missing required arguments",
                details={"action": action, "required": list(required_by_action[action]),
                         "missing": missing},
            )
        if action == "create":
            content = self.create(principal, arguments.get("chain_id") or handle_id, arguments.get("contract") or {})
        elif action == "fork":
            content = self.fork(principal, arguments["chain_id"], arguments["parent_node_id"], arguments.get("branches") or [])
        elif action == "claim":
            content = self.claim(principal, arguments["node_id"], arguments.get("expected_version"))
        elif action == "freeze":
            content = self.freeze(principal, arguments["node_id"], arguments.get("expected_version"),
                                  arguments.get("activation_epoch"), arguments.get("checkpoint"), arguments.get("wake") or {})
        elif action == "wake":
            content = self.wake(principal, arguments["wake_id"], str(arguments.get("match_key", "")))
        elif action == "complete":
            content = self.complete(principal, arguments["node_id"], arguments.get("expected_version"),
                                    arguments.get("activation_epoch"), arguments.get("result") or {},
                                    arguments.get("milestone") or {})
        elif action in {"partial", "fail"}:
            content = self.settle_incomplete(principal, arguments["node_id"], arguments.get("expected_version"),
                                             arguments.get("activation_epoch"), action,
                                             arguments.get("checkpoint") or {})
        elif action == "merge":
            content = self.merge(principal, arguments["chain_id"], arguments["parent_node_id"],
                                 arguments.get("child_node_ids") or [], arguments.get("resolutions") or {})
        elif action == "view":
            content = self.view(principal, arguments["chain_id"])
        return {"status": "ok", "content": content, "receipts": [],
                "usage": {"producer": "continuation", "side_effect": "internal"}}

    def create(self, principal: Principal, chain_id: str, contract: dict[str, Any], *, connection=None) -> dict[str, Any]:
        if not isinstance(contract, dict):
            raise DomainFault(422, "CONTRACT_INVALID", "validation", "Contract must be an object")
        owns_transaction = connection is None
        if not owns_transaction and not connection.in_transaction:
            raise ValueError("Continuation handoff requires an existing owner transaction")
        root, now = new_id("node"), utc_now()
        with self.store._write_lock, (self.store.connect() if owns_transaction else nullcontext(connection)) as connection:
            if owns_transaction:
                connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute("SELECT chain_id FROM continuation_chains WHERE chain_id=? AND owner_scope=?",
                                          (chain_id, principal.owner_scope)).fetchone()
            if existing:
                return self.view(principal, chain_id, connection=connection)
            connection.execute("INSERT INTO continuation_chains VALUES(?,?,?,?,?,?,?,?)",
                               (chain_id, principal.owner_scope, 0, "ACTIVE", json.dumps(contract), root, now, now))
            connection.execute("INSERT INTO continuation_nodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (root, chain_id, None, principal.owner_scope, "root", "READY", 0, 1, 0,
                                json.dumps(contract), "[]", None, None, None, now))
            self.store._append_event(connection, f"chain:{chain_id}", "chain.created", principal.principal_id,
                                     {"root_node_id": root, "contract_revision": contract.get("revision")})
            if owns_transaction:
                connection.commit()
        # A self-owned lease ends with the transaction context. The caller's
        # borrowed transaction remains live; otherwise acquire a fresh lease.
        return self.view(principal, chain_id, connection=None if owns_transaction else connection)

    def fork(self, principal: Principal, chain_id: str, parent_node_id: str,
             branches: list[dict[str, Any]], emit_delegated: bool = True, *, connection=None) -> dict[str, Any]:
        if not branches or any(not isinstance(item, dict) for item in branches):
            raise DomainFault(422, "BRANCHES_REQUIRED", "validation", "At least one typed branch is required")
        owns_transaction = connection is None
        if not owns_transaction and not connection.in_transaction:
            raise ValueError("Continuation handoff requires an existing owner transaction")
        chain = self._chain(principal, chain_id, connection=connection)
        parent = self._node(principal, parent_node_id, connection=connection)
        if parent["chain_id"] != chain_id:
            raise DomainFault(409, "CHAIN_NODE_MISMATCH", "conflict", "Parent node belongs to another chain")
        created, now = [], utc_now()
        with self.store._write_lock, (self.store.connect() if owns_transaction else nullcontext(connection)) as connection:
            if owns_transaction:
                connection.execute("BEGIN IMMEDIATE")
            for branch in branches:
                contract_slice = branch.get("contract_slice")
                if not isinstance(contract_slice, dict) or not contract_slice:
                    raise DomainFault(422, "CONTRACT_SLICE_REQUIRED", "validation", "Branch contract slice is required")
                node_id = new_id("node")
                connection.execute("INSERT INTO continuation_nodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (node_id, chain_id, parent_node_id, principal.owner_scope,
                                    str(branch.get("kind") or "helper"), "READY", 0, 1, 0,
                                    json.dumps(contract_slice), json.dumps(branch.get("dependencies") or []),
                                    None, None, None, now))
                self.store._append_event(
                    connection, f"chain:{chain_id}",
                    "agent.delegated" if emit_delegated else "continuation.child_forked",
                    principal.principal_id,
                    {"parent_node_id": parent_node_id, "child_node_id": node_id,
                     "contract_slice": contract_slice},
                )
                created.append(node_id)
            connection.execute("UPDATE continuation_chains SET version=version+1,updated_at=? WHERE chain_id=?", (now, chain_id))
            if owns_transaction:
                connection.commit()
        return {"chain_id": chain_id, "parent_node_id": parent_node_id, "child_node_ids": created,
                "status": chain["status"]}

    def claim(self, principal: Principal, node_id: str, expected_version: int | None) -> dict[str, Any]:
        node = self._node(principal, node_id)
        if node["version"] != expected_version or node["state"] != "READY":
            raise DomainFault(409, "NODE_CLAIM_CONFLICT", "conflict", "Node is not claimable at this version")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE continuation_nodes SET state='RUNNING',version=version+1,attempt=attempt+1,updated_at=? WHERE node_id=? AND version=? AND state='READY'",
                               (utc_now(), node_id, expected_version))
            self.store._append_event(connection, f"chain:{node['chain_id']}", "node.leased", principal.principal_id,
                                     {"node_id": node_id, "activation_epoch": node["activation_epoch"],
                                      "attempt": node["attempt"] + 1})
            connection.commit()
        return self._node_view(self._node(principal, node_id))

    def freeze(self, principal: Principal, node_id: str, expected_version: int | None, epoch: int | None,
               checkpoint: dict[str, Any] | None, wake: dict[str, Any]) -> dict[str, Any]:
        node = self._node(principal, node_id)
        if (node["version"] != expected_version or node["activation_epoch"] != epoch
                or node["state"] not in {"READY", "RUNNING"}):
            raise DomainFault(409, "NODE_FENCE_STALE", "conflict", "Node version or activation epoch is stale")
        if not isinstance(checkpoint, dict) or not checkpoint:
            raise DomainFault(422, "CHECKPOINT_REQUIRED", "validation", "Freeze requires a non-empty checkpoint")
        kind = wake.get("kind") or "manual"
        match_key = wake.get("match_key") or f"manual:{node['chain_id']}:{node_id}:{epoch}"
        if not isinstance(kind, str) or not isinstance(match_key, str) or not match_key:
            raise DomainFault(422, "WAKE_INVALID", "validation", "Wake kind and match key must be strings")
        wake_id, dedupe, now = new_id("wake"), str(wake.get("dedupe_key") or new_id("dedupe")), utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO continuation_wakes VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
                               (wake_id, node["chain_id"], node_id, kind, match_key, int(wake.get("once", True)),
                                wake.get("expires_at"), dedupe, "REGISTERED", epoch))
            connection.execute("UPDATE continuation_nodes SET state='WAITING',version=version+1,checkpoint_json=?,wake_id=?,updated_at=? WHERE node_id=?",
                               (json.dumps(checkpoint), wake_id, now, node_id))
            self.store._append_event(connection, f"chain:{node['chain_id']}", "checkpoint.written", principal.principal_id,
                                     {"node_id": node_id, "activation_epoch": epoch, "checkpoint": checkpoint})
            self.store._append_event(connection, f"chain:{node['chain_id']}", "wake.registered", principal.principal_id,
                                     {"node_id": node_id, "wake_id": wake_id, "kind": kind, "match_key": match_key})
            connection.commit()
        return {"node": self._node_view(self._node(principal, node_id)), "wake_id": wake_id,
                "wake_key": match_key}

    def wake(self, principal: Principal, wake_id: str, match_key: str) -> dict[str, Any]:
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            wake = connection.execute("SELECT * FROM continuation_wakes WHERE wake_id=?", (wake_id,)).fetchone()
            if not wake:
                connection.rollback(); raise DomainFault(404, "WAKE_NOT_FOUND", "not_found", "Wake was not found")
            node = connection.execute("SELECT * FROM continuation_nodes WHERE node_id=? AND owner_scope=?",
                                      (wake["node_id"], principal.owner_scope)).fetchone()
            if not node:
                connection.rollback(); raise DomainFault(404, "NODE_NOT_FOUND", "not_found", "Node was not found")
            if wake["status"] == "FIRED":
                connection.rollback(); return {"node": self._node_view(node), "wake_id": wake_id, "deduplicated": True}
            if (wake["status"] != "REGISTERED" or wake["match_key"] != match_key or node["state"] != "WAITING"
                    or wake['registered_epoch']!=node['activation_epoch']):
                connection.rollback(); raise DomainFault(409, "WAKE_CONDITION_NOT_MET", "conflict", "Wake condition did not match")
            if wake["expires_at"] and datetime.fromisoformat(wake["expires_at"].replace("Z", "+00:00")) <= datetime.now(timezone.utc):
                connection.rollback(); raise DomainFault(409, "WAKE_EXPIRED", "conflict", "Wake condition expired")
            old_epoch, new_epoch, now = node["activation_epoch"], node["activation_epoch"] + 1, utc_now()
            connection.execute("UPDATE continuation_wakes SET status='FIRED',fired_at=? WHERE wake_id=?", (now, wake_id))
            connection.execute("UPDATE continuation_nodes SET state='READY',version=version+1,activation_epoch=?,wake_id=NULL,updated_at=? WHERE node_id=?",
                               (new_epoch, now, node["node_id"]))
            runtime_control=self.record_runtime_wake(connection, node['node_id'], new_epoch, wake_id, principal)
            self.store._append_event(connection, f"chain:{node['chain_id']}", "wake.fired", principal.principal_id,
                                     {"wake_id": wake_id, "node_id": node["node_id"], "match_key": match_key, **runtime_control})
            self.store._append_event(connection, f"chain:{node['chain_id']}", "node.ready", principal.principal_id,
                                     {"node_id": node["node_id"], "activation_epoch": new_epoch})
            connection.commit()
        stale = self.progress(principal, node["node_id"], old_epoch, {"late_result": True})
        return {"node": self._node_view(self._node(principal, node["node_id"])), "wake_id": wake_id,
                "deduplicated": False, "stale_activation_write": stale}

    def progress(self, principal: Principal, node_id: str, epoch: int, progress: dict[str, Any]) -> dict[str, Any]:
        node = self._node(principal, node_id)
        accepted = node["state"] == "RUNNING" and node["activation_epoch"] == epoch
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            event = "node.progressed" if accepted else "continuation.write_rejected"
            self.store._append_event(connection, f"chain:{node['chain_id']}", event, principal.principal_id,
                                     {"node_id": node_id, "submitted_epoch": epoch,
                                      "current_epoch": node["activation_epoch"], "progress": progress})
            connection.commit()
        return {"accepted": accepted, "reason": None if accepted else "activation_epoch_stale"}

    def complete(self, principal: Principal, node_id: str, expected_version: int | None, epoch: int | None,
                 result: dict[str, Any], milestone: dict[str, Any]) -> dict[str, Any]:
        node = self._node(principal, node_id)
        if node["version"] != expected_version or node["activation_epoch"] != epoch or node["state"] != "RUNNING":
            raise DomainFault(409, "NODE_COMPLETION_FENCE_STALE", "conflict", "Completion version or epoch is stale")
        facts, evidence = milestone.get("facts"), milestone.get("evidence")
        if not isinstance(facts, dict) or not facts or not isinstance(evidence, list) or not evidence:
            raise DomainFault(422, "MILESTONE_UNVERIFIED", "validation", "Completion requires facts and evidence")
        milestone_id, now = new_id("milestone"), utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE continuation_nodes SET state='SUCCEEDED',version=version+1,result_json=?,updated_at=? WHERE node_id=?",
                               (json.dumps(result), now, node_id))
            connection.execute("INSERT INTO continuation_milestones VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (milestone_id, node["chain_id"], node_id, str(milestone.get("type") or "handoff"),
                                "COMMITTED", json.dumps(facts), json.dumps(evidence),
                                json.dumps(milestone.get("parents") or []), milestone.get("supersedes"), now))
            self.store._append_event(connection, f"chain:{node['chain_id']}", "node.succeeded", principal.principal_id,
                                     {"node_id": node_id, "activation_epoch": epoch})
            self.store._append_event(connection, f"chain:{node['chain_id']}", "milestone.handoff", principal.principal_id,
                                     {"node_id": node_id, "milestone_id": milestone_id,
                                      "facts": facts, "evidence": evidence})
            connection.commit()
        return {"node": self._node_view(self._node(principal, node_id)), "milestone_id": milestone_id}

    def settle_incomplete(self, principal: Principal, node_id: str, expected_version: int | None,
                          epoch: int | None, outcome: str, checkpoint: dict[str, Any]) -> dict[str, Any]:
        node = self._node(principal, node_id)
        if node["version"] != expected_version or node["activation_epoch"] != epoch or node["state"] != "RUNNING":
            raise DomainFault(409, "NODE_COMPLETION_FENCE_STALE", "conflict",
                              "Completion version or epoch is stale")
        state = "PARTIAL" if outcome == "partial" else "FAILED"
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE continuation_nodes SET state=?,version=version+1,checkpoint_json=?,updated_at=? WHERE node_id=?",
                (state, json.dumps(checkpoint), utc_now(), node_id))
            self.store._append_event(connection, f"chain:{node['chain_id']}", "activation.completed",
                                     principal.principal_id,
                                     {"node_id": node_id, "activation_epoch": epoch, "outcome": state,
                                      "milestone_handoff": False})
            connection.commit()
        return {"node": self._node_view(self._node(principal, node_id)),
                "outcome": state, "milestone_handoff": False}

    def merge(self, principal: Principal, chain_id: str, parent_node_id: str, child_node_ids: list[str],
              resolutions: dict[str, Any]) -> dict[str, Any]:
        if not child_node_ids:
            raise DomainFault(422, "MERGE_CHILDREN_REQUIRED", "validation", "Merge requires child nodes")
        parent = self._node(principal, parent_node_id)
        children = [self._node(principal, item) for item in child_node_ids]
        if any(item["chain_id"] != chain_id or item["parent_node_id"] != parent_node_id for item in children):
            raise DomainFault(409, "MERGE_LINEAGE_INVALID", "conflict", "Merge children do not share the parent")
        if any(item["state"] != "SUCCEEDED" for item in children):
            raise DomainFault(409, "MERGE_CHILD_INCOMPLETE", "conflict", "Every merge child must have a committed result")
        with self.store.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM continuation_milestones WHERE node_id IN ({','.join('?' for _ in child_node_ids)}) AND status='COMMITTED'",
                child_node_ids).fetchall()
        handoffs = [row for row in rows if row["type"] == "handoff"]
        if len(handoffs) != len(child_node_ids) or {row["node_id"] for row in handoffs} != set(child_node_ids):
            raise DomainFault(409, "MERGE_HANDOFF_INCOMPLETE", "conflict",
                              "Every child requires exactly one committed handoff milestone")
        if not isinstance(resolutions, dict):
            raise DomainFault(422, "INTEGRATION_EVIDENCE_REQUIRED", "validation",
                              "Merge requires structured integration evidence")
        evidence = resolutions.get("evidence")
        supplied_milestones = resolutions.get("milestone_ids")
        expected_milestones = {row["milestone_id"] for row in handoffs}
        if (not isinstance(evidence, list) or not evidence
                or not isinstance(supplied_milestones, list)
                or set(supplied_milestones) != expected_milestones):
            raise DomainFault(422, "INTEGRATION_EVIDENCE_UNVERIFIED", "validation",
                              "Integration evidence must reference every committed child handoff")
        conflict_resolutions = resolutions.get("resolutions") or {}
        if not isinstance(conflict_resolutions, dict):
            raise DomainFault(422, "INTEGRATION_RESOLUTIONS_INVALID", "validation",
                              "Integration conflict resolutions must be an object")
        values: dict[str, list[Any]] = {}
        for row in handoffs:
            for key, value in json.loads(row["facts_json"]).items():
                values.setdefault(key, []).append(value)
        conflicts = {key: value for key, value in values.items()
                     if len({json.dumps(item, sort_keys=True) for item in value}) > 1
                     and key not in conflict_resolutions}
        if conflicts:
            return {"status": "CONFLICT", "conflicts": conflicts, "merged": False}
        integrated = {key: conflict_resolutions.get(key, items[-1]) for key, items in values.items()}
        ordered_parents = sorted(expected_milestones)
        with self.store.connect() as connection:
            prior = connection.execute(
                "SELECT * FROM continuation_milestones WHERE chain_id=? AND node_id=? "
                "AND type='integration' AND status='COMMITTED' ORDER BY created_at",
                (chain_id, parent_node_id)).fetchall()
        for row in prior:
            if sorted(json.loads(row["parents_json"])) == ordered_parents:
                evidence_column = ("evidence_json" if "evidence_json" in row.keys()
                                   else "verification_facts_json")
                if (json.loads(row["facts_json"]) != integrated
                        or json.loads(row[evidence_column]) != evidence):
                    raise DomainFault(409, "MERGE_IDEMPOTENCY_CONFLICT", "conflict",
                                      "The same helper handoffs were already merged with different evidence")
                return {"status": "MERGED", "merged": True,
                        "milestone_id": row["milestone_id"], "facts": integrated,
                        "parent": self._node_view(parent), "deduplicated": True}
        milestone_id, now = new_id("milestone"), utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO continuation_milestones VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (milestone_id, chain_id, parent_node_id, "integration", "COMMITTED",
                                json.dumps(integrated), json.dumps(evidence),
                                json.dumps(ordered_parents), None, now))
            connection.execute("UPDATE continuation_nodes SET state='READY',version=version+1,activation_epoch=activation_epoch+1,updated_at=? WHERE node_id=?",
                               (now, parent_node_id))
            self.store._append_event(connection, f"chain:{chain_id}", "milestone.integration", principal.principal_id,
                                     {"milestone_id": milestone_id, "parent_node_id": parent_node_id,
                                      "children": child_node_ids, "facts": integrated})
            self.store._append_event(connection, f"chain:{chain_id}", "wake.fired", principal.principal_id,
                                     {"node_id": parent_node_id, "reason": "children_merged"})
            connection.commit()
        return {"status": "MERGED", "merged": True, "milestone_id": milestone_id,
                "facts": integrated, "parent": self._node_view(self._node(principal, parent_node_id)),
                "deduplicated": False}

    def view(self, principal: Principal, chain_id: str, *, connection=None) -> dict[str, Any]:
        chain = self._chain(principal, chain_id, connection=connection)
        with (self.store.connect() if connection is None else nullcontext(connection)) as connection:
            nodes = connection.execute("SELECT * FROM continuation_nodes WHERE chain_id=? AND owner_scope=? ORDER BY rowid",
                                       (chain_id, principal.owner_scope)).fetchall()
            milestones = connection.execute("SELECT milestone_id,node_id,type,status,facts_json FROM continuation_milestones WHERE chain_id=? ORDER BY created_at",
                                            (chain_id,)).fetchall()
        return {"chain_id": chain_id, "version": chain["version"], "status": chain["status"],
                "root_node_id": chain["root_node_id"], "contract": json.loads(chain["contract_json"]),
                "nodes": [self._node_view(item) for item in nodes],
                 "milestones": [{"milestone_id": item["milestone_id"], "node_id": item["node_id"],
                                "type": item["type"], "status": item["status"],
                                 "facts": json.loads(item["facts_json"])} for item in milestones]}

    def retry(self, principal: Principal, chain_id: str, expected_version: int,
              node_id: str, checkpoint_id: str | None = None) -> dict[str, Any]:
        chain, node = self._chain(principal, chain_id), self._node(principal, node_id)
        if chain["version"] != expected_version or node["chain_id"] != chain_id:
            raise DomainFault(409, "CONTINUATION_VERSION_CONFLICT", "conflict", "Continuation version is stale")
        if node["state"] not in {"PARTIAL", "FAILED", "WAITING", "FROZEN"}:
            raise DomainFault(409, "CONTINUATION_RETRY_CONFLICT", "conflict", "Node is not retryable")
        checkpoint = json.loads(node["checkpoint_json"]) if node["checkpoint_json"] else {}
        checkpoint["retry"] = {"checkpoint_id": checkpoint_id, "requested_at": utc_now()}
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE continuation_nodes SET state='READY',version=version+1,"
                               "activation_epoch=activation_epoch+1,attempt=attempt+1,checkpoint_json=?,updated_at=? "
                               "WHERE node_id=? AND owner_scope=? AND version=?",
                               (json.dumps(checkpoint), utc_now(), node_id, principal.owner_scope, node["version"]))
            connection.execute("UPDATE continuation_chains SET version=version+1,updated_at=? WHERE chain_id=?",
                               (utc_now(), chain_id))
            self.store._append_event(connection, f"chain:{chain_id}", "node.retry_queued",
                                     principal.principal_id, {"node_id": node_id,
                                                              "activation_epoch": node["activation_epoch"] + 1,
                                                              "attempt": node["attempt"] + 1,
                                                              "checkpoint_id": checkpoint_id})
            connection.commit()
        return self.view(principal, chain_id)

    def cancel(self, principal: Principal, chain_id: str, expected_version: int,
               reason: str) -> dict[str, Any]:
        chain = self._chain(principal, chain_id)
        if chain["version"] != expected_version:
            raise DomainFault(409, "CONTINUATION_VERSION_CONFLICT", "conflict", "Continuation version is stale")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE continuation_chains SET status='CANCELED',version=version+1,updated_at=? "
                               "WHERE chain_id=? AND owner_scope=? AND version=?",
                               (utc_now(), chain_id, principal.owner_scope, expected_version))
            connection.execute("UPDATE continuation_nodes SET state='CANCELED',version=version+1,updated_at=? "
                               "WHERE chain_id=? AND owner_scope=? AND state NOT IN ('SUCCEEDED','FAILED','CANCELED')",
                               (utc_now(), chain_id, principal.owner_scope))
            self.store._append_event(connection, f"chain:{chain_id}", "chain.canceled",
                                     principal.principal_id, {"reason": reason,
                                                              "version": expected_version + 1})
            connection.commit()
        return self.view(principal, chain_id)

    def _chain(self, principal: Principal, chain_id: str, *, connection=None):
        with (self.store.connect() if connection is None else nullcontext(connection)) as connection:
            row = connection.execute("SELECT * FROM continuation_chains WHERE chain_id=? AND owner_scope=?",
                                     (chain_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "CHAIN_NOT_FOUND", "not_found", "Continuation chain was not found")
        return row

    def _node(self, principal: Principal, node_id: str, *, connection=None):
        with (self.store.connect() if connection is None else nullcontext(connection)) as connection:
            row = connection.execute("SELECT * FROM continuation_nodes WHERE node_id=? AND owner_scope=?",
                                     (node_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "NODE_NOT_FOUND", "not_found", "Continuation node was not found")
        return row

    @staticmethod
    def _node_view(row) -> dict[str, Any]:
        return {"node_id": row["node_id"], "chain_id": row["chain_id"], "parent_node_id": row["parent_node_id"],
                "kind": row["kind"], "state": row["state"], "version": row["version"],
                "activation_epoch": row["activation_epoch"], "attempt": row["attempt"],
                "contract_slice": json.loads(row["contract_slice_json"]),
                "checkpoint": json.loads(row["checkpoint_json"]) if row["checkpoint_json"] else None,
                "result": json.loads(row["result_json"]) if row["result_json"] else None}
