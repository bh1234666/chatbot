"""Recover only a proved, previously enabled embedding after owner loss.

No PID is adopted or terminated. A new enable operation is dispatched by the
Supervisor, using its existing approval and process ownership checks.
"""
from contextlib import closing
import hashlib
import json
import sqlite3
import time
import uuid


def _withdrawal_proof(connection, endpoint, process, ownership):
    if type(ownership) is not dict:
        raise ValueError("EMBEDDING_RECOVERY_OWNERSHIP_INVALID")
    old_version = ownership.get("endpoint_version")
    if (endpoint["kind"] != "embedding" or endpoint["status"] != "VALIDATED" or endpoint["launch_mode"] != "managed"
            or ownership.get("verified") is not True or type(old_version) is not int
            or endpoint["version"] != old_version + 1):
        raise ValueError("EMBEDDING_RECOVERY_VERSION_CHANGED")
    event = connection.execute(
        "SELECT * FROM domain_events WHERE stream_id=? AND event_type="
        "'config.endpoint_managed_unavailable' ORDER BY stream_seq DESC LIMIT 1",
        ("endpoint:" + endpoint["endpoint_id"],)).fetchone()
    facts = json.loads(event["payload_json"]) if event else {}
    observation = json.loads(endpoint["last_observation_json"] or "{}")
    state = process["status"].lower()
    expected = {"endpoint_id": endpoint["endpoint_id"], "endpoint_version": old_version,
                "pid": process["pid"], "supervisor_pid": process["supervisor_pid"],
                "state": state, "publication_withdrawn": True}
    if (not event or event["actor_id"] != "Supervisor"
            or any(facts.get(k) != v for k, v in expected.items())
            or any(observation.get(k) != expected[k] for k in ("pid", "supervisor_pid", "state"))
            or facts.get("observed_at") != observation.get("observed_at")
            or facts.get("observed_at") != process["updated_at"]):
        raise ValueError("EMBEDDING_RECOVERY_WITHDRAWAL_UNPROVEN")
    # A later disable, including a failed command, is an explicit superseding
    # intent. Do not infer enabled intent solely from an old process row.
    command = connection.execute(
        "SELECT * FROM managed_endpoint_commands WHERE endpoint_id=? "
        "ORDER BY rowid DESC LIMIT 1", (endpoint["endpoint_id"],)).fetchone()
    result = json.loads(command["result_json"] or "{}") if command else {}
    if (not command or command["owner_scope"] != endpoint["owner_scope"]
            or command["action"] != "enable" or command["status"] != "completed"
            or command["expected_version"] != old_version
            or result.get("outcome") != "completed" or result.get("ownership_verified") is not True
            or result.get("pid") != process["pid"]
            or result.get("supervisor_pid") != process["supervisor_pid"]):
        raise ValueError("EMBEDDING_RECOVERY_ENABLE_UNPROVEN")
    operation = connection.execute("SELECT owner_scope,status FROM operations WHERE handle_id=?",
                                   (command["handle_id"],)).fetchone()
    if not operation or operation["owner_scope"] != endpoint["owner_scope"] or operation["status"] != "completed":
        raise ValueError("EMBEDDING_RECOVERY_ENABLE_UNPROVEN")
    binding = connection.execute("SELECT * FROM composition_bindings WHERE endpoint_kind='embedding'").fetchone()
    if (not binding or binding["endpoint_id"] != endpoint["endpoint_id"]
            or binding["endpoint_version"] != old_version or binding["status"] != "UNAVAILABLE"):
        raise ValueError("EMBEDDING_RECOVERY_SELECTION_CHANGED")
    return {"withdrawal_event_id": event["event_id"], "enable_operation_id": command["handle_id"],
            "withdrawal_sha256": hashlib.sha256(event["payload_json"].encode()).hexdigest(),
            "previous_endpoint_version": old_version, "previous_process_status": process["status"]}


def claim_interrupted_embeddings(database, *, pid_alive, port_available, authorize):
    """Atomically make eligible interrupted children resumable, once per start.

The old version may advance only through the exact Supervisor withdrawal
event. Publication and composition remain unavailable until real health passes.
"""
    with closing(sqlite3.connect(database, timeout=5)) as connection:
        ids = [r[0] for r in connection.execute(
            "SELECT p.endpoint_id FROM managed_endpoint_processes p JOIN endpoints e USING(endpoint_id) "
            "WHERE p.status IN ('ORPHANED','EXITED') AND e.kind='embedding'")]
    for endpoint_id in ids:
        try:
            with closing(sqlite3.connect(database, timeout=5)) as connection, connection:
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN IMMEDIATE")
                endpoint = connection.execute("SELECT * FROM endpoints WHERE endpoint_id=?", (endpoint_id,)).fetchone()
                process = connection.execute("SELECT * FROM managed_endpoint_processes WHERE endpoint_id=?", (endpoint_id,)).fetchone()
                if not process or process["status"] not in {"ORPHANED", "EXITED"}:
                    continue
                ownership = json.loads(process["ownership_json"] or "{}")
                source = _withdrawal_proof(connection, endpoint, process, ownership)
                configuration = json.loads(endpoint["configuration_json"])
                authorize(connection, endpoint, configuration, ownership)
                if pid_alive(process["pid"]) or pid_alive(process["supervisor_pid"]):
                    raise ValueError("EMBEDDING_RECOVERY_OLD_OWNER_ALIVE")
                if not port_available(endpoint):
                    raise ValueError("EMBEDDING_RECOVERY_ADDRESS_IN_USE")
                now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                version = endpoint["version"] + 1
                ownership.update({"endpoint_version": version, "planned_stop_id": str(uuid.uuid4()),
                                  "startup_recovery": source})
                connection.execute("UPDATE endpoints SET status='PUBLISHED',version=?,updated_at=? WHERE endpoint_id=?",
                                   (version, now, endpoint_id))
                connection.execute("UPDATE managed_endpoint_processes SET status='SUSPENDED',ownership_json=?,updated_at=? "
                                   "WHERE endpoint_id=?", (json.dumps(ownership), now, endpoint_id))
                revision = int(connection.execute("SELECT value FROM metadata WHERE key='composition_revision'").fetchone()[0]) + 1
                connection.execute("UPDATE composition_bindings SET endpoint_version=?,status='UNAVAILABLE',revision=?,updated_at=? "
                                   "WHERE endpoint_id=?", (version, revision, now, endpoint_id))
                connection.execute("UPDATE metadata SET value=? WHERE key='composition_revision'", (str(revision),))
                stream = "endpoint:" + endpoint_id
                sequence = connection.execute("SELECT COALESCE(MAX(stream_seq),0)+1 FROM domain_events WHERE stream_id=?", (stream,)).fetchone()[0]
                connection.execute("INSERT INTO domain_events VALUES(?,?,?,?,?,?,?,?,?)", (
                    str(uuid.uuid4()), stream, sequence, "config.embedding_startup_recovery_claimed", "2.0.0",
                    endpoint_id, "Supervisor", now, json.dumps({"endpoint_id": endpoint_id,
                        "endpoint_version": version, "functional_ready": False, **source})))
        except (ValueError, TypeError, KeyError, OSError, RuntimeError) as exc:
            # Optional embedding failure must remain visible without preventing
            # the core service from starting or automatically changing intent.
            print("Embedding startup recovery blocked: " + str(exc), flush=True)
