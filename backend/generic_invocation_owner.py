"""Atomic calculator invocations inside the original Runtime/Store owners.

This native F2 slice has no scheduler, thread, grant issuer or external effects.
Full generic authority/reservation, provider and lifecycle ports remain unbound.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from typing import Any

from .domain import DomainFault, utc_now
from . import runtime_ownership
from .generic_catalog_owner import NativeToolCatalogPins, CatalogPinError


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


class NativeCalculatorInvocations:
    def __init__(self, dispatcher):
        self.dispatcher = dispatcher
        self.store = dispatcher.store
        self.pins = NativeToolCatalogPins(dispatcher)

    def initialize(self):
        self.pins.initialize()
        with self.store._write_lock, closing(self.store.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""CREATE TABLE IF NOT EXISTS native_generic_invocations(
                deployment_id TEXT NOT NULL, owner_scope TEXT NOT NULL,
                invocation_id TEXT NOT NULL, task_id TEXT NOT NULL, call_id TEXT NOT NULL,
                activation_epoch INTEGER NOT NULL, principal_id TEXT NOT NULL,
                request_hash TEXT NOT NULL, arguments_json TEXT NOT NULL,
                view_fingerprint TEXT NOT NULL, input_schema_hash TEXT NOT NULL,
                output_schema_hash TEXT NOT NULL, execution_token_hash TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('INTENT_COMMITTED','SUCCEEDED')),
                result_json TEXT, result_hash TEXT, created_at TEXT NOT NULL,
                PRIMARY KEY(deployment_id,owner_scope,invocation_id),
                UNIQUE(deployment_id,owner_scope,task_id,activation_epoch,call_id))""")
            connection.commit()

    def readiness(self):
        return {"slice": "native_calculator_atomic_invocation", "full_f2_ready": False,
                "capabilities": ["python.calculate"], "external_dispatch": False,
                "readback_available": True, "catalog_projection_available": True,
                "observations_available": True, "standalone_http_dispatch": False,
                "execution_entry": "original Runtime/ToolDispatcher python.calculate",
                "unimplemented": ["generic_authority_budget", "generic_invocation_http",
                                  "external_provider_dispatch", "f3_f4_control"]}

    def applicable(self, principal, handle_id):
        # Management/direct callers retain their existing path. Native Runtime
        # calls have the original context and the original task projection.
        claim = runtime_ownership.current(self.store, handle_id)
        if claim is None:
            return False
        with closing(self.store.connect()) as connection:
            return connection.execute(
                "SELECT 1 FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?",
                (self.store.deployment_id, principal.owner_scope, handle_id)).fetchone() is not None

    def _validate_arguments(self, binding, arguments):
        schema = self.pins.schema(owner_scope=binding.owner_scope,
            view_fingerprint=binding.view_fingerprint, capability_id=binding.capability_id,
            schema_hash=binding.input_schema_hash)
        if (schema is None or schema.get("additionalProperties") is not False
                or set(schema.get("properties", {})) != {"expression"}
                or type(arguments) is not dict or set(arguments) != {"expression"}
                or type(arguments["expression"]) is not str or len(arguments["expression"]) > 200):
            raise DomainFault(422, "GENERIC_ARGUMENTS_INVALID", "validation",
                              "Arguments differ from the exact calculator schema")
        return canonical(arguments)

    @staticmethod
    def _validate_result(result):
        # The original calculator itself rejects complex/nonfinite outputs.
        if (type(result) is not dict or set(result) != {"status", "content", "receipts", "usage"}
                or result["status"] != "ok" or type(result["content"]) is not dict
                or set(result["content"]) != {"value"} or result["receipts"] != []
                or result["usage"] != {"producer": "runtime", "side_effect": "none"}):
            raise DomainFault(500, "GENERIC_RESULT_INVALID", "execution", "Calculator result contract differs")
        number = result["content"]["value"]
        if type(number) not in (int, float) or (type(number) is float and not math.isfinite(number)):
            raise DomainFault(500, "GENERIC_RESULT_INVALID", "execution", "Calculator value is not finite numeric")

    def _assert_claim(self, connection, principal, handle_id, claim):
        if (claim is None or claim["owner_scope"] != principal.owner_scope
                or not runtime_ownership.matches(self.store, connection, claim)):
            raise DomainFault(409, "GENERIC_RUNTIME_FENCE_STALE", "concurrency", "Original runtime claim changed")
        operation = connection.execute(
            "SELECT status FROM operations WHERE handle_id=? AND owner_scope=?",
            (handle_id, principal.owner_scope)).fetchone()
        checkpoint = connection.execute(
            "SELECT activation_epoch,stage FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?",
            (handle_id, principal.owner_scope)).fetchone()
        if (operation is None or operation["status"] != "running" or checkpoint is None
                or checkpoint["activation_epoch"] != claim["activation_epoch"]
                or checkpoint["stage"] in ("paused", "cancelled", "completed", "failed", "stopped")):
            raise DomainFault(409, "GENERIC_RUNTIME_FENCE_STALE", "concurrency", "Original operation is not executable")

    def execute_calculator(self, principal, handle_id, tool_call, arguments):
        try:
            return self._execute_calculator(principal, handle_id, tool_call, arguments)
        except CatalogPinError as exc:
            raise DomainFault(409, "GENERIC_CATALOG_PIN_STALE", "concurrency", str(exc)) from None

    def execute_calculator_invocation(self, principal, handle_id, tool_call, arguments):
        """Return the committed identity, never an HTTP-created Runtime claim."""
        claim = runtime_ownership.current(self.store, handle_id)
        if claim is None:
            raise DomainFault(409, "GENERIC_RUNTIME_REQUIRED", "concurrency",
                              "Original runtime context is required")
        self.execute_calculator(principal, handle_id, tool_call, arguments)
        invocation_id = "invocation:" + digest((self.store.deployment_id, principal.owner_scope,
            handle_id, claim["activation_epoch"], tool_call["id"]))[:48]
        committed = self.read(principal, invocation_id)
        if committed is None:
            raise DomainFault(409, "GENERIC_RESULT_INTEGRITY", "conflict",
                              "Committed invocation identity is unavailable")
        return committed

    def _execute_calculator(self, principal, handle_id, tool_call, arguments):
        """Called only after ToolDispatcher's original identity/authority/health checks.

        Pure bounded calculation and intent/result/event commit share one original
        Store transaction. A crash before commit leaves no invocation; a crash
        after commit leaves the exact result for the original call identity.
        There is no persisted generic RUNNING queue to independently recover.
        """
        claim = runtime_ownership.current(self.store, handle_id)
        call_id = tool_call.get("id")
        if type(call_id) is not str or not call_id or len(call_id) > 200:
            raise DomainFault(422, "GENERIC_CALL_ID_REQUIRED", "validation", "Original tool call id is required")
        if claim is None:
            raise DomainFault(409, "GENERIC_RUNTIME_REQUIRED", "concurrency", "Original runtime context is required")
        principal, context = self.dispatcher._operation_authority(principal, handle_id)
        binding = self.pins.capture(principal, task_id=handle_id,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            workspace_scope=None if context is None else context.workspace_scope)
        validation_succeeded = False
        from .native_resource_metering import admit_bounded_entry
        admit_bounded_entry(self.store, principal, handle_id, 'validation', call_id,
            {'validator': 'native_calculator_input_schema', 'arguments': arguments,
             'schema': binding.input_schema_hash})
        try:
            arguments_json = self._validate_arguments(binding, arguments)
            validation_succeeded = True
        finally:
            self.store.runtime_event(handle_id, 'generic.validation_observed', principal.principal_id,
                {'owner_scope': principal.owner_scope, 'handle_id': handle_id,
                 'activation_epoch': claim['activation_epoch'], 'call_id': call_id,
                 'validator': 'native_calculator_input_schema', 'succeeded': validation_succeeded})
        invocation_id = "invocation:" + digest((self.store.deployment_id, principal.owner_scope,
            handle_id, claim["activation_epoch"], call_id))[:48]
        request_hash = digest(("python.calculate", json.loads(arguments_json), principal.principal_id,
            binding.input_schema_hash, binding.output_schema_hash, binding.plugin_fingerprint,
            binding.task_revision, binding.goal_revision))
        try:
            with self.store._write_lock, closing(self.store.connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._assert_claim(connection, principal, handle_id, claim)
                self.pins.assert_current(connection, owner_scope=principal.owner_scope,
                    view_fingerprint=binding.view_fingerprint, capability_id="python.calculate",
                    principal_id=principal.principal_id)
                prior = connection.execute("SELECT * FROM native_generic_invocations WHERE deployment_id=? "
                    "AND owner_scope=? AND invocation_id=?", (self.store.deployment_id, principal.owner_scope,
                    invocation_id)).fetchone()
                if prior is not None:
                    if prior["request_hash"] != request_hash or prior["state"] != "SUCCEEDED":
                        raise DomainFault(409, "GENERIC_INVOCATION_CONFLICT", "conflict", "Original call identity differs")
                    value = json.loads(prior["result_json"])
                    if digest(value) != prior["result_hash"]:
                        raise DomainFault(409, "GENERIC_RESULT_INTEGRITY", "conflict", "Stored result integrity differs")
                    self._validate_result(value)
                    connection.rollback()
                    return value
                connection.execute("INSERT INTO native_generic_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self.store.deployment_id, principal.owner_scope, invocation_id, handle_id, call_id,
                     claim["activation_epoch"], principal.principal_id, request_hash, arguments_json,
                     binding.view_fingerprint, binding.input_schema_hash, binding.output_schema_hash,
                     hashlib.sha256(claim["execution_token"].encode()).hexdigest(), "INTENT_COMMITTED", None, None, utc_now()))
                # No generic dispatcher: execute the original pure producer under
                # the same lock/fence. This slice cannot perform network or OS work.
                result = self.dispatcher._calculate(arguments)
                self._validate_result(result)
                self._assert_claim(connection, principal, handle_id, claim)
                connection.execute("UPDATE native_generic_invocations SET state='SUCCEEDED',result_json=?,result_hash=? "
                    "WHERE deployment_id=? AND owner_scope=? AND invocation_id=?",
                    (canonical(result), digest(result), self.store.deployment_id, principal.owner_scope, invocation_id))
                self.store._append_event(connection, "chain:" + handle_id,
                    "generic.native_invocation_committed", principal.principal_id,
                    {"invocation_id": invocation_id, "call_id": call_id,
                     "activation_epoch": claim["activation_epoch"], "capability_id": "python.calculate",
                     "view_fingerprint": binding.view_fingerprint, "result_hash": digest(result),
                     "effect_class": "NONE", "completion_proof": False}, correlation_id=handle_id)
                connection.commit()
                return result
        except CatalogPinError as exc:
            raise DomainFault(409, "GENERIC_CATALOG_PIN_STALE", "concurrency", str(exc)) from None

    def catalog(self, principal):
        """Project verified pins without exposing another principal's task data."""
        with closing(self.store.connect()) as connection:
            rows = connection.execute(
                "SELECT binding_json,material_json FROM native_generic_catalog_pins "
                "WHERE deployment_id=? AND owner_scope=?",
                (self.store.deployment_id, principal.owner_scope)).fetchall()
        result = []
        for row in rows:
            binding, material = self.pins._decode(row)
            if material["view"]["principal_id"] != principal.principal_id:
                continue
            result.append({name: getattr(binding, name) for name in (
                "capability_id", "view_fingerprint", "input_schema_hash",
                "output_schema_hash", "plugin_fingerprint", "task_id")})
            result[-1]["expires_at"] = binding.expires_at.isoformat()
        return result

    def observations(self, principal, invocation_id=None):
        """Read actual committed owner events, not a parallel telemetry table."""
        with closing(self.store.connect()) as connection:
            rows = connection.execute(
                "SELECT e.event_type,e.payload_json,e.occurred_at,i.invocation_id "
                "FROM domain_events e JOIN native_generic_invocations i "
                "ON json_extract(e.payload_json,'$.invocation_id')=i.invocation_id "
                "WHERE i.deployment_id=? AND i.owner_scope=? AND i.principal_id=? "
                "AND e.event_type='generic.native_invocation_committed' "
                "AND (? IS NULL OR i.invocation_id=?) ORDER BY e.occurred_at DESC LIMIT 100",
                (self.store.deployment_id, principal.owner_scope, principal.principal_id,
                 invocation_id, invocation_id)).fetchall()
        return [{"invocation_id": row["invocation_id"], "event_type": row["event_type"],
                 "event_data": json.loads(row["payload_json"]),
                 "observed_at": row["occurred_at"]} for row in rows]

    def read(self, principal, invocation_id):
        """Scoped durable result; readback grants no execution or completion proof."""
        with closing(self.store.connect()) as connection:
            row = connection.execute("SELECT invocation_id,task_id,call_id,activation_epoch,state,"
                "result_json,result_hash,view_fingerprint FROM native_generic_invocations "
                "WHERE deployment_id=? AND owner_scope=? AND principal_id=? AND invocation_id=?",
                (self.store.deployment_id, principal.owner_scope, principal.principal_id, invocation_id)).fetchone()
        if row is None:
            return None
        value = dict(row)
        value["result"] = json.loads(value.pop("result_json"))
        if digest(value["result"]) != value["result_hash"]:
            raise DomainFault(409, "GENERIC_RESULT_INTEGRITY", "conflict", "Stored result integrity differs")
        return value
