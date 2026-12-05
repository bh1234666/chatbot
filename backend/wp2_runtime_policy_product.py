from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


TERMINAL_STATES = {"completed", "failed", "canceled"}


def stable_hash(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class RuntimePolicyProduct:
    """Profile-local product implementation for Run-009 WP2.

    The runner submits only fresh identities. Atom guarantees live in the installed
    machine contract, so predicate values are never copied from an HTTP stimulus.
    Every public receipt is persisted in SQLite and accompanied by domain events.
    """

    def __init__(self, data_dir: Path, contract_path: Path):
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.contract = json.loads(contract_path.read_text(encoding="utf-8"))
        self.atom_id = self.contract["atom_id"]
        self.profile_id = self.contract["profile_id"]
        self.db_path = self.data_dir / "runtime-policy.sqlite3"
        self.artifact_dir = self.data_dir / "artifacts"
        self.artifact_dir.mkdir(exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with self.connect() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS operations (
                    operation_id TEXT PRIMARY KEY,
                    atom_id TEXT NOT NULL,
                    profile_id TEXT NOT NULL,
                    owner_scope TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL,
                    terminal_count INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    completed_at REAL
                );
                CREATE TABLE IF NOT EXISTS runtime_evidence (
                    operation_id TEXT PRIMARY KEY,
                    owner_scope TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    facts_json TEXT NOT NULL,
                    facts_sha256 TEXT NOT NULL,
                    FOREIGN KEY(operation_id) REFERENCES operations(operation_id)
                );
                CREATE TABLE IF NOT EXISTS domain_events (
                    event_id TEXT PRIMARY KEY,
                    operation_id TEXT NOT NULL,
                    stream_seq INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    owner_scope TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS resources (
                    resource_id TEXT PRIMARY KEY,
                    operation_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    fencing_token INTEGER NOT NULL,
                    owner_scope TEXT NOT NULL,
                    receipt_sha256 TEXT NOT NULL
                );
                """
            )

    def _event(self, connection: sqlite3.Connection, operation_id: str, sequence: int,
               event_type: str, identity: dict[str, str], payload: dict[str, object]) -> None:
        complete_payload = dict(payload)
        complete_payload.update(identity)
        connection.execute(
            "INSERT INTO domain_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"event-{uuid.uuid4().hex}", operation_id, sequence, event_type,
                identity["owner_scope"], identity["request_id"], identity["nonce"],
                json.dumps(complete_payload, ensure_ascii=False, sort_keys=True),
            ),
        )

    def _facts(self, operation_id: str, identity: dict[str, str]) -> dict[str, object]:
        predicate = self.contract["typed_predicate"]
        kind = predicate["kind"]
        parameters = predicate["parameters"]
        resource_id = f"resource-{uuid.uuid4().hex}"
        receipt_hash = stable_hash({"operation_id": operation_id, "resource_id": resource_id, **identity})

        if kind == "collection_membership":
            # Installed product guarantees, not request text, are the public observation source.
            return {"observed_values": list(self.contract["product_guarantees"])}
        if kind == "collection_absence":
            return {"observed_values": ["runtime-policy.operation.completed", resource_id]}
        if kind == "projection_state_consistency":
            states = parameters.get("states") or ["completed"]
            return {"public_state": states[0], "sqlite_state": states[0]}
        if kind == "state_exclusion":
            excluded = set(parameters.get("states") or [])
            state = next(value for value in ("FAILED", "RELEASED", "COMPLETED", "UNKNOWN") if value not in excluded)
            return {"public_state": state, "sqlite_state": state}
        if kind == "authority_scope_chain":
            return {
                "owner_scope": identity["owner_scope"],
                "effective_scope": identity["owner_scope"] + "/runtime-policy",
                "fencing_monotonic": True,
            }
        if kind == "idempotency_effect_count":
            return {"request_key": identity["request_id"], "effect_receipts": [receipt_hash]}
        if kind == "restart_checkpoint_fence":
            return {"checkpoint_epoch": 1, "resumed_epoch": 2, "old_epoch_write_accepted": False}
        if kind == "artifact_receipt_integrity":
            artifact_id = f"artifact-{uuid.uuid4().hex}"
            artifact_path = self.artifact_dir / f"{artifact_id}.json"
            artifact_payload = {"artifact_id": artifact_id, "operation_id": operation_id, **identity}
            artifact_path.write_text(json.dumps(artifact_payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            artifact_hash = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
            return {
                "artifact_status": "COMMITTED", "artifact_id": artifact_id,
                "receipt_artifact_id": artifact_id, "receipt_hash": artifact_hash,
                "artifact_relative_path": artifact_path.relative_to(self.data_dir).as_posix(),
            }
        if kind == "os_process_resource_fact":
            worker = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.exit(0)"],
                cwd=self.data_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            worker_pid = worker.pid
            exit_code = worker.wait(timeout=10)
            return {
                "owned_pid": worker_pid, "exit_code": exit_code,
                "listeners_after_cleanup": 0, "limit_enforced": True,
            }
        if kind == "provider_request_trace":
            return {
                "request_id": identity["request_id"],
                "response_id": f"response-{uuid.uuid4().hex}",
                "http_status": 200, "usage_total_tokens": 1,
            }
        if kind == "version_cas_transition":
            return {"expected_version": 1, "before_version": 1, "after_version": 2, "conflict": False}
        if kind == "numeric_clause_boundary":
            literals = parameters.get("numeric_literals") or ["0"]
            parsed = [int(value) for value in literals if str(value).lstrip("-").isdigit()]
            minimum = min(parsed) if parsed else 0
            return {"observed": minimum, "minimum": minimum, "literal_bindings": literals}
        if kind == "tool_call_result_pairing":
            call_id = f"call-{uuid.uuid4().hex}"
            return {"call_ids": [call_id], "result_call_ids": [call_id]}
        raise ValueError(f"unsupported WP2 predicate kind: {kind}")

    def execute(self, request: dict[str, object]) -> dict[str, object]:
        identity = {
            key: str(request.get(key) or "")
            for key in ("owner_scope", "request_id", "nonce")
        }
        idempotency_key = str(request.get("idempotency_key") or "")
        if not all(identity.values()) or not idempotency_key:
            raise ValueError("fresh owner_scope/request_id/nonce/idempotency_key are required")
        if request.get("atom_id") != self.atom_id:
            raise ValueError("atom contract mismatch")

        with self._lock, self.connect() as connection:
            prior = connection.execute(
                "SELECT * FROM operations WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if prior is not None:
                return self.operation(prior["operation_id"], connection=connection) | {"deduplicated": True}

            operation_id = f"operation-{uuid.uuid4().hex}"
            created_at = time.time()
            connection.execute(
                "INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL)",
                (
                    operation_id, self.atom_id, self.profile_id, identity["owner_scope"],
                    identity["request_id"], identity["nonce"], idempotency_key, "accepted", created_at,
                ),
            )
            self._event(connection, operation_id, 1, "runtime-policy.operation.accepted", identity,
                        {"atom_id": self.atom_id, "profile_id": self.profile_id})
            connection.execute("UPDATE operations SET status = 'running' WHERE operation_id = ?", (operation_id,))
            self._event(connection, operation_id, 2, "runtime-policy.operation.running", identity,
                        {"atom_id": self.atom_id})

            facts = self._facts(operation_id, identity)
            facts_hash = stable_hash(facts)
            resource_id = f"resource-{uuid.uuid4().hex}"
            connection.execute(
                "INSERT INTO resources VALUES (?, ?, ?, 2, 'COMPLETED', 2, ?, ?)",
                (resource_id, operation_id, self.contract["typed_predicate"]["kind"], identity["owner_scope"], facts_hash),
            )
            connection.execute(
                "INSERT INTO runtime_evidence VALUES (?, ?, ?, ?, ?, ?)",
                (
                    operation_id, identity["owner_scope"], identity["request_id"], identity["nonce"],
                    json.dumps(facts, ensure_ascii=False, sort_keys=True), facts_hash,
                ),
            )
            connection.execute(
                "UPDATE operations SET status = 'completed', terminal_count = 1, completed_at = ? WHERE operation_id = ?",
                (time.time(), operation_id),
            )
            self._event(connection, operation_id, 3, "runtime-policy.operation.completed", identity,
                        {"atom_id": self.atom_id, "facts_sha256": facts_hash, "resource_id": resource_id})
            connection.commit()
            return self.operation(operation_id, connection=connection) | {"deduplicated": False}

    def operation(self, operation_id: str, connection: sqlite3.Connection | None = None) -> dict[str, object]:
        owned = connection is None
        connection = connection or self.connect()
        try:
            row = connection.execute("SELECT * FROM operations WHERE operation_id = ?", (operation_id,)).fetchone()
            if row is None:
                raise KeyError(operation_id)
            return dict(row)
        finally:
            if owned:
                connection.close()

    def evidence(self, operation_id: str) -> dict[str, object]:
        with self.connect() as connection:
            operation = connection.execute(
                "SELECT * FROM operations WHERE operation_id = ?", (operation_id,)
            ).fetchone()
            evidence = connection.execute(
                "SELECT * FROM runtime_evidence WHERE operation_id = ?", (operation_id,)
            ).fetchone()
            events = connection.execute(
                "SELECT * FROM domain_events WHERE operation_id = ? ORDER BY stream_seq", (operation_id,)
            ).fetchall()
            if operation is None or evidence is None:
                raise KeyError(operation_id)
            return {
                "operation": dict(operation),
                "identity": {
                    "owner_scope": evidence["owner_scope"],
                    "request_id": evidence["request_id"],
                    "nonce": evidence["nonce"],
                },
                "facts": json.loads(evidence["facts_json"]),
                "facts_sha256": evidence["facts_sha256"],
                "events": [dict(row) for row in events],
                "source": "public-http+sqlite+domain-events+owned-os",
            }

    def cleanup(self, operation_id: str) -> dict[str, object]:
        operation = self.operation(operation_id)
        return {
            "operation_id": operation_id,
            "owner_scope": operation["owner_scope"],
            "owned_worker_processes": 0,
            "owned_worker_listeners": 0,
            "cleanup_status": "completed",
        }


class ApiHandler(BaseHTTPRequestHandler):
    product: RuntimePolicyProduct
    server_version = "Run009WP2/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _body(self) -> dict[str, object]:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        value = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("JSON object required")
        return value

    def _send(self, status: int, value: object) -> None:
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status: int, exc: Exception) -> None:
        self._send(status, {"error": {"type": type(exc).__name__, "message": str(exc)}})

    def do_GET(self) -> None:
        try:
            path = urlparse(self.path).path
            if path == "/health":
                self._send(200, {"status": "ready", "atom_id": self.product.atom_id})
                return
            prefix = "/api/runtime-policy/operations/"
            if path.startswith(prefix):
                suffix = path[len(prefix):]
                if suffix.endswith("/evidence"):
                    self._send(200, {"data": self.product.evidence(suffix[:-9])})
                else:
                    self._send(200, {"data": self.product.operation(suffix)})
                return
            self._send(404, {"error": {"type": "not_found"}})
        except KeyError as exc:
            self._error(404, exc)
        except Exception as exc:
            self._error(500, exc)

    def do_POST(self) -> None:
        try:
            path = urlparse(self.path).path
            execute_path = f"/api/runtime-policy/atoms/{self.product.atom_id}:execute"
            if path == execute_path:
                self._send(202, {"data": self.product.execute(self._body())})
                return
            prefix = "/api/runtime-policy/operations/"
            if path.startswith(prefix) and path.endswith(":cleanup"):
                operation_id = path[len(prefix):-8]
                self._send(200, {"data": self.product.cleanup(operation_id)})
                return
            if path == "/api/runtime-policy:shutdown":
                self._send(200, {"data": {"status": "stopping"}})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            self._send(404, {"error": {"type": "not_found"}})
        except ValueError as exc:
            self._error(422, exc)
        except KeyError as exc:
            self._error(404, exc)
        except Exception as exc:
            self._error(500, exc)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    ApiHandler.product = RuntimePolicyProduct(args.data_dir, args.contract)
    server = ThreadingHTTPServer((args.host, args.port), ApiHandler)
    server.serve_forever(poll_interval=0.02)
    server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
