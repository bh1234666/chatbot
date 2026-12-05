"""Durable exact pins projected from the original ToolDispatcher/Store owners.

This is the builtin calculator F1/F2 slice, not the full F1 plugin lifecycle.
It neither registers tools nor grants authority nor dispatches work. Call
assert_current in the original invocation transaction and again at dispatch.
External endpoint pins are diagnostic only until the execution owner consumes
an exact endpoint/version/configuration pin rather than selecting latest.
"""
from __future__ import annotations

from dataclasses import asdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import inspect
import json
from pathlib import Path

from src.domain.generic_capabilities.invocation.model import CatalogInvocationBinding, EffectClass


class CatalogPinError(ValueError):
    pass


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


# Exact successful value returned by the original _calculate, including usage.
# Exceptions remain original DomainFault; they are not successful results.
CALCULATOR_RESULT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["status", "content", "receipts", "usage"],
    "properties": {
        "status": {"type": "string", "enum": ["ok"]},
        "content": {"type": "object", "additionalProperties": False,
                    "required": ["value"], "properties": {"value": {"type": "number"}}},
        "receipts": {"type": "array", "maxItems": 0},
        "usage": {"type": "object", "additionalProperties": False,
                  "required": ["producer", "side_effect"],
                  "properties": {"producer": {"type": "string", "enum": ["runtime"]},
                                 "side_effect": {"type": "string", "enum": ["none"]}}},
    },
}


class NativeToolCatalogPins:
    """Owns only immutable associations under the existing Store transaction."""

    def __init__(self, dispatcher):
        self.dispatcher = dispatcher
        self.store = dispatcher.store
        # Pin the actual executing owner module, never a caller-supplied label.
        source = inspect.getsourcefile(type(dispatcher))
        if not source or not Path(source).is_file():
            raise CatalogPinError("execution owner source identity unavailable")
        self._source_path = Path(source)
        self._loaded_source_hash = hashlib.sha256(self._source_path.read_bytes()).hexdigest()

    def initialize(self):
        """Explicit migration; never run against read-only deployment inspection."""
        with self.store._write_lock, closing(self.store.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""CREATE TABLE IF NOT EXISTS native_generic_catalog_pins(
                deployment_id TEXT NOT NULL, owner_scope TEXT NOT NULL,
                view_fingerprint TEXT NOT NULL, capability_id TEXT NOT NULL,
                binding_json TEXT NOT NULL, material_json TEXT NOT NULL,
                PRIMARY KEY(deployment_id,owner_scope,view_fingerprint,capability_id))""")
            connection.commit()

    def readiness(self):
        return {"slice": "native_builtin_calculator_pins", "full_f1_ready": False,
                "resolvable_capabilities": ["python.calculate"],
                "unimplemented": ["register", "configure", "publish", "drain", "plugin_factory"],
                "external_provider_dispatch_pinned": False}

    def _task(self, connection, owner_scope, task_id):
        row = connection.execute(
            "SELECT version,goal_revision,activation_epoch,state FROM agent_tasks "
            "WHERE deployment_id=? AND owner_scope=? AND task_id=?",
            (self.store.deployment_id, owner_scope, task_id)).fetchone()
        if row is None:
            raise CatalogPinError("original task owner binding missing")
        if row["state"] in {"COMPLETED", "FAILED", "CANCELLED", "CANCELED", "STOPPED"}:
            raise CatalogPinError("original task is terminal")
        return {"task_revision": int(row["version"]),
                "goal_revision": int(row["goal_revision"] or 0),
                "activation_epoch": int(row["activation_epoch"])}

    def _registry(self, connection, capability_id):
        row = connection.execute(
            "SELECT tool_id,version,status,schema_json FROM tool_registry WHERE tool_id=?",
            (capability_id,)).fetchone()
        if row is None or row["status"] != "ENABLED":
            raise CatalogPinError("original registry tool unavailable")
        return {"tool_id": row["tool_id"], "version": int(row["version"]),
                "status": row["status"], "schema": json.loads(row["schema_json"])}

    def _task_limits(self, connection, owner_scope, task_id):
        row = connection.execute(
            "SELECT capability_ceiling_json,budget_json,deadline FROM agent_tasks "
            "WHERE deployment_id=? AND owner_scope=? AND task_id=?",
            (self.store.deployment_id, owner_scope, task_id)).fetchone()
        if row is None:
            raise CatalogPinError("original task limits missing")
        # A hash is evidence of the original owner snapshot, never a grant.
        return {"capability_ceiling_hash": _hash(json.loads(row["capability_ceiling_json"])),
                "budget_hash": _hash(json.loads(row["budget_json"])), "deadline": row["deadline"]}

    def _source_hash(self):
        current = hashlib.sha256(self._source_path.read_bytes()).hexdigest()
        if current != self._loaded_source_hash:
            raise CatalogPinError("execution owner source changed; restart and repin required")
        return current

    def capture(self, principal, *, task_id, expires_at, workspace_scope=None,
                capability_id="python.calculate"):
        if capability_id != "python.calculate":
            raise CatalogPinError("exact native dispatch adapter unsupported for this capability")
        if (not isinstance(expires_at, datetime) or expires_at.tzinfo is None
                or expires_at <= datetime.now(timezone.utc)):
            raise CatalogPinError("view expiry must be a future aware timestamp")
        projections = self.dispatcher.capability_projections(principal, workspace_scope)
        projection = next((p for p in projections if p.descriptor.capability_id == capability_id), None)
        if projection is None:
            raise CatalogPinError("capability absent from original permission projection")
        projected_schema = json.loads(_json(dict(projection.schema)))
        with self.store._write_lock, closing(self.store.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._task(connection, principal.owner_scope, task_id)
            registry = self._registry(connection, capability_id)
            if registry["schema"] != projected_schema:
                raise CatalogPinError("registry changed during projection")
            input_schema = projected_schema["function"]["parameters"]
            if input_schema.get("additionalProperties") is not False:
                raise CatalogPinError("input schema is not closed")
            material = {"registry": registry, "input_schema": input_schema,
                        "output_schema": CALCULATOR_RESULT_SCHEMA,
                        "provider": {"identity": "backend.execution.ToolDispatcher._calculate",
                                     "source_sha256": self._source_hash(),
                                     "configuration_hash": _hash({}), "external_endpoint": None}}
            snapshot_hash = _hash(material)
            view = {"snapshot_hash": snapshot_hash, "owner_scope": principal.owner_scope,
                    "principal_id": principal.principal_id, "task_id": task_id, **task,
                    "task_limits": self._task_limits(connection, principal.owner_scope, task_id),
                    "workspace_scope": workspace_scope, "expires_at": expires_at.isoformat()}
            fingerprint = _hash(view)
            material["view"] = view
            binding = CatalogInvocationBinding(
                snapshot_hash=snapshot_hash, view_fingerprint=fingerprint,
                capability_id=capability_id, capability_version=str(registry["version"]),
                plugin_fingerprint=_hash(material["provider"]),
                input_schema_hash=_hash(input_schema), output_schema_hash=_hash(CALCULATOR_RESULT_SCHEMA),
                effect_class=EffectClass.NONE, owner_scope=principal.owner_scope,
                task_id=task_id, **task, expires_at=expires_at)
            raw = asdict(binding)
            raw["effect_class"] = binding.effect_class.value
            raw["expires_at"] = expires_at.isoformat()
            connection.execute("INSERT OR IGNORE INTO native_generic_catalog_pins VALUES(?,?,?,?,?,?)",
                (self.store.deployment_id, principal.owner_scope, fingerprint, capability_id,
                 _json(raw), _json(material)))
            connection.commit()
        return binding

    @staticmethod
    def _decode(row):
        raw = json.loads(row["binding_json"])
        raw["effect_class"] = EffectClass(raw["effect_class"])
        raw["expires_at"] = datetime.fromisoformat(raw["expires_at"])
        binding = CatalogInvocationBinding(**raw)
        material = json.loads(row["material_json"])
        view = material.pop("view")
        if (binding.capability_id != "python.calculate" or binding.effect_class is not EffectClass.NONE
                or _hash(material) != binding.snapshot_hash or _hash(view) != binding.view_fingerprint
                or _hash(material["input_schema"]) != binding.input_schema_hash
                or _hash(material["output_schema"]) != binding.output_schema_hash
                or _hash(material["provider"]) != binding.plugin_fingerprint
                or view["snapshot_hash"] != binding.snapshot_hash
                or any(view[key] != getattr(binding, key) for key in
                       ("owner_scope", "task_id", "task_revision", "goal_revision", "activation_epoch"))
                or view["expires_at"] != binding.expires_at.isoformat()
                or material["registry"]["tool_id"] != binding.capability_id
                or str(material["registry"]["version"]) != binding.capability_version):
            raise CatalogPinError("durable catalog pin integrity mismatch")
        material["view"] = view
        return binding, material

    def assert_current(self, connection, *, owner_scope, view_fingerprint, capability_id,
                       principal_id=None):
        """No commit: caller must hold the original Store write transaction."""
        if not connection.in_transaction:
            raise CatalogPinError("catalog pin admission needs original owner transaction")
        row = connection.execute(
            "SELECT binding_json,material_json FROM native_generic_catalog_pins "
            "WHERE deployment_id=? AND owner_scope=? AND view_fingerprint=? AND capability_id=?",
            (self.store.deployment_id, owner_scope, view_fingerprint, capability_id)).fetchone()
        if row is None:
            raise CatalogPinError("catalog pin not found for owner")
        binding, material = self._decode(row)
        if binding.expires_at <= datetime.now(timezone.utc):
            raise CatalogPinError("catalog view expired")
        if principal_id is not None and material["view"]["principal_id"] != principal_id:
            raise CatalogPinError("catalog principal differs")
        task = self._task(connection, owner_scope, binding.task_id)
        if any(task[k] != getattr(binding, k) for k in task):
            raise CatalogPinError("original task revision or epoch changed")
        if self._task_limits(connection, owner_scope, binding.task_id) != material["view"]["task_limits"]:
            raise CatalogPinError("original task ceiling/budget/deadline changed")
        if self._registry(connection, capability_id) != material["registry"]:
            raise CatalogPinError("original registry schema/version/status changed")
        if self._source_hash() != material["provider"]["source_sha256"]:
            raise CatalogPinError("original provider implementation changed")
        return binding

    def resolve_invocation_binding(self, *, view_fingerprint, capability_id,
                                   capability_version, input_schema_hash):
        # This F2 port lacks owner scope. It can return an immutable reference,
        # never authorization. Admission must use owner-scoped assert_current.
        with closing(self.store.connect()) as connection:
            rows = connection.execute(
                "SELECT binding_json,material_json FROM native_generic_catalog_pins "
                "WHERE deployment_id=? AND view_fingerprint=? AND capability_id=?",
                (self.store.deployment_id, view_fingerprint, capability_id)).fetchall()
        if len(rows) != 1:
            return None
        binding, _ = self._decode(rows[0])
        if (binding.capability_version != capability_version
                or binding.input_schema_hash.lower() != input_schema_hash.lower()
                or binding.expires_at <= datetime.now(timezone.utc)):
            return None
        return binding

    def schema(self, *, owner_scope, view_fingerprint, capability_id, schema_hash):
        with closing(self.store.connect()) as connection:
            row = connection.execute(
                "SELECT binding_json,material_json FROM native_generic_catalog_pins "
                "WHERE deployment_id=? AND owner_scope=? AND view_fingerprint=? AND capability_id=?",
                (self.store.deployment_id, owner_scope, view_fingerprint, capability_id)).fetchone()
        if row is None:
            raise CatalogPinError("schema owner/view not found")
        binding, material = self._decode(row)
        for key in ("input_schema", "output_schema"):
            if _hash(material[key]) == schema_hash.lower():
                return material[key]
        raise CatalogPinError("exact schema hash not present in view")

    def endpoint_pin(self, connection, *, endpoint_id):
        """Hash original Control configuration without exporting secrets.

        This reference is NOT an executable catalog binding or readiness claim.
        Original external dispatch currently reselects latest endpoint.
        """
        row = connection.execute("SELECT * FROM endpoints WHERE endpoint_id=?", (endpoint_id,)).fetchone()
        if row is None:
            raise CatalogPinError("original Control endpoint missing")
        material = {"endpoint_id": row["endpoint_id"], "owner_scope": row["owner_scope"],
                    "kind": row["kind"], "version": int(row["version"]),
                    "status": row["status"], "launch_mode": row["launch_mode"],
                    "address_hash": _hash(row["address"]),
                    "configuration_hash": _hash(json.loads(row["configuration_json"]))}
        return {**material, "fingerprint": _hash(material), "dispatch_supported": False}
