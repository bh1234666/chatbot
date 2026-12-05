"""Scoped capability aliases in the original tool registry and dispatcher.

Registration binds an existing producer's exact input contract. It does not
load executable code, grant capability authority or create another executor.
"""
from contextlib import closing, nullcontext
import json
import re

from .domain import DomainFault, utc_now
from . import runtime_ownership
from .generic_provider_owner import KINDS, NativeExternalProviderOwner, _hash, pinned_alias_provider

ALIAS_KEY = "x_native_alias"


class NativeCapabilityLifecycle:
    def __init__(self, dispatcher):
        self.dispatcher = dispatcher
        self.store = dispatcher.store

    @staticmethod
    def _operator(principal):
        if not principal.is_operator:
            raise DomainFault(403, "OPERATOR_REQUIRED", "authorization", "Operator capability is required")

    @staticmethod
    def _version(body):
        value = body.get("expected_version")
        if type(value) is not int or value < 0:
            raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
        return value

    def _row(self, connection, capability_id, principal=None):
        row = connection.execute("SELECT * FROM tool_registry WHERE tool_id=?", (capability_id,)).fetchone()
        if row is None:
            raise DomainFault(404, "CAPABILITY_NOT_FOUND", "not_found", "Capability was not found")
        schema = json.loads(row["schema_json"])
        alias = schema.get(ALIAS_KEY)
        if principal is not None and alias and alias.get("owner_scope") != principal.owner_scope:
            raise DomainFault(404, "CAPABILITY_NOT_FOUND", "not_found", "Capability was not found")
        return row, schema, alias

    def _producer(self, connection, producer_id):
        builtins = {item["function"]["name"] for item in self.dispatcher._builtin_schemas()}
        if producer_id not in builtins:
            raise DomainFault(422, "CAPABILITY_PRODUCER_UNSUPPORTED", "validation",
                              "producer_id must name an original builtin producer; alias chains are not supported")
        row, schema, alias = self._row(connection, producer_id)
        if alias:
            raise DomainFault(409, "CAPABILITY_ALIAS_CYCLE", "conflict", "Producer cannot be another alias")
        return row, schema

    def register(self, principal, body):
        self._operator(principal)
        capability_id, producer_id = body.get("capability_id"), body.get("producer_id")
        if not isinstance(capability_id, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,99}", capability_id):
            raise DomainFault(422, "CAPABILITY_ID_INVALID", "validation", "A canonical capability_id is required")
        expected = self._version(body)
        with self.store._write_lock, closing(self.store.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            producer, source_schema = self._producer(connection, producer_id)
            if capability_id in {item["function"]["name"] for item in self.dispatcher._builtin_schemas()}:
                raise DomainFault(409, "CAPABILITY_BUILTIN_IMMUTABLE", "conflict",
                                  "Use the original tool management API to enable or disable builtins")
            prior = connection.execute("SELECT * FROM tool_registry WHERE tool_id=?", (capability_id,)).fetchone()
            if prior is not None:
                raise DomainFault(409, "CAPABILITY_ALREADY_REGISTERED", "conflict",
                                  "Capability already exists; configure or disable its existing version")
            if expected != 0:
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "New capability requires expected_version=0")
            schema = json.loads(json.dumps(source_schema))
            parameters = schema["function"]["parameters"]
            if body.get("input_schema") is not None and body["input_schema"] != parameters:
                raise DomainFault(422, "CAPABILITY_SCHEMA_UNSUPPORTED", "validation",
                                  "input_schema must exactly match the original producer contract")
            schema["function"]["name"] = capability_id
            if body.get("description") is not None:
                if not isinstance(body["description"], str) or len(body["description"]) > 4000:
                    raise DomainFault(422, "CAPABILITY_DESCRIPTION_INVALID", "validation", "Description must be a bounded string")
                schema["function"]["description"] = body["description"]
            schema[ALIAS_KEY] = {"owner_scope": principal.owner_scope, "producer_id": producer_id,
                                "producer_input_hash": _hash(parameters), "provider": None}
            # External aliases become visible only after an exact provider is bound.
            status = "DISABLED" if producer_id in KINDS else "ENABLED"
            now = utc_now()
            connection.execute("INSERT INTO tool_registry VALUES(?,?,?,?,?)",
                (capability_id, 1, status, json.dumps(schema, ensure_ascii=False), now))
            self.dispatcher._ensure_health_row(connection, capability_id, principal.owner_scope)
            self.store._append_event(connection, "tool:" + capability_id,
                "generic.capability_registered", principal.principal_id,
                {"capability_id": capability_id, "producer_id": producer_id,
                 "owner_scope": principal.owner_scope, "version": 1, "status": status})
            connection.commit()
        return self.dispatcher.tool_get(capability_id)

    def configure_provider(self, principal, capability_id, body):
        self._operator(principal)
        expected = self._version(body)
        config = body.get("provider_config")
        if (not isinstance(config, dict) or set(config) != {"endpoint_id", "expected_endpoint_version"}
                or not isinstance(config.get("endpoint_id"), str)
                or type(config.get("expected_endpoint_version")) is not int):
            raise DomainFault(422, "PROVIDER_CONFIG_INVALID", "validation",
                              "provider_config requires endpoint_id and expected_endpoint_version; manage secrets/configuration through original endpoint APIs")
        with self.store._write_lock, closing(self.store.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row, schema, alias = self._row(connection, capability_id, principal)
            if not alias:
                raise DomainFault(422, "CAPABILITY_ALIAS_REQUIRED", "validation", "Provider binding requires a registered alias")
            if row["version"] != expected:
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Capability version is stale")
            producer, source_schema = self._producer(connection, alias["producer_id"])
            if alias["producer_id"] not in KINDS:
                raise DomainFault(422, "CAPABILITY_PROVIDER_UNSUPPORTED", "validation", "This original producer has no endpoint adapter")
            pin = NativeExternalProviderOwner(self.dispatcher.external).capture(
                principal, alias["producer_id"], config["endpoint_id"])
            if pin["version"] != config["expected_endpoint_version"]:
                raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Endpoint version is stale")
            alias["provider"] = {k: pin[k] for k in
                ("endpoint_id", "version", "configuration_hash", "address_hash", "kind")}
            connection.execute("UPDATE tool_registry SET version=version+1,status='ENABLED',schema_json=?,updated_at=? WHERE tool_id=?",
                (json.dumps(schema, ensure_ascii=False), utc_now(), capability_id))
            connection.execute("UPDATE tool_health SET state='UNKNOWN',updated_at=? WHERE tool_id=? AND state='DISABLED'",
                               (utc_now(), capability_id))
            self.store._append_event(connection, "tool:" + capability_id,
                "generic.capability_provider_bound", principal.principal_id,
                {"capability_id": capability_id, "owner_scope": principal.owner_scope,
                 "version": expected + 1, "provider": alias["provider"]})
            connection.commit()
        return self.dispatcher.tool_get(capability_id)

    def disable(self, principal, capability_id, body):
        self._operator(principal)
        expected = self._version(body)
        with self.store._write_lock:
            with closing(self.store.connect()) as connection:
                self._row(connection, capability_id, principal)
            return self.dispatcher.mutate_tool(principal, capability_id,
                {"expected_version": expected, "action": "disable"})

    def execute_alias(self, principal, handle_id, tool_call, *,
                      deadline_at=None, helper_receipt_callback=None):
        capability_id = tool_call["function"]["name"]
        with closing(self.store.connect()) as connection:
            row, schema, alias = self._row(connection, capability_id, principal)
            if alias is None:
                return None
            producer, source_schema = self._producer(connection, alias["producer_id"])
            if row["status"] != "ENABLED" or producer["status"] != "ENABLED":
                raise DomainFault(403, "TOOL_DISABLED", "authorization", "Alias or original producer is disabled")
            if _hash(source_schema["function"]["parameters"]) != alias["producer_input_hash"]:
                raise DomainFault(409, "CAPABILITY_PRODUCER_SCHEMA_CHANGED", "conflict", "Original producer input schema changed")
        producer_id = alias["producer_id"]
        context = nullcontext()
        if producer_id in KINDS:
            if runtime_ownership.current(self.store, handle_id) is None:
                raise DomainFault(409, "GENERIC_RUNTIME_REQUIRED", "concurrency",
                                  "External aliases require the original Runtime context")
            configured = alias.get("provider")
            if not configured:
                raise DomainFault(409, "CAPABILITY_PROVIDER_UNBOUND", "configuration", "Bind a published provider before invocation")
            pin = NativeExternalProviderOwner(self.dispatcher.external).capture(principal, producer_id, configured["endpoint_id"])
            if any(pin.get(k) != v for k, v in configured.items()):
                raise DomainFault(409, "GENERIC_PROVIDER_PIN_STALE", "concurrency", "Configured provider changed; explicitly rebind the alias")
            context = pinned_alias_provider(self.store, handle_id, producer_id, pin)
        # Re-enter the SAME dispatcher: original producer permission, health,
        # process grants, budget, cancellation and completion all remain intact.
        original_call = {**tool_call, "function": {**tool_call["function"], "name": producer_id}}
        from .tool_availability import trusted_alias_dispatch
        with context, trusted_alias_dispatch(owner_scope=principal.owner_scope, handle_id=handle_id,
                call_id=tool_call.get('id'), alias_tool_id=capability_id, producer_tool_id=producer_id):
            result = self.dispatcher.execute(principal, handle_id, original_call,
                deadline_at=deadline_at,
                helper_receipt_callback=helper_receipt_callback)
        return result
