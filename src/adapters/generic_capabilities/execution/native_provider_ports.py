"""Read-only F3 projections of the original Control endpoint/configuration owners.

References encode an exact endpoint version and fingerprint. No shadow registry,
network probe, secret material read or alternate provider lifecycle is introduced.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import quote, unquote, urlparse

from src.domain.generic_capabilities.execution import (
    ConfigurationSnapshotRef, DataEgressClass, ExecutionContractError,
    ProviderBinding, ProviderReadiness, ProviderReadinessProjection,
    ProviderRetryClass, SecretPurposeRequirement, canonical_hash,
)

_CONFIG_PREFIX = "native-endpoint-config"
_PROVIDER_PREFIX = "native-endpoint-provider"
_PUBLIC_PREFIX = "native-endpoint-public"
_CONFIG_SCHEMA_HASH = canonical_hash({"type": "object", "additionalProperties": True})
_READINESS_SCHEMA_HASH = canonical_hash({
    "owner": "ControlServices.endpoint_observation", "version": 1,
    "fields": ["reachable", "state", "observed_at"], "maximum_age_seconds": 30,
})
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _reference(prefix, endpoint_id, version, fingerprint):
    result = f"{prefix}:{quote(endpoint_id, safe='')}:{version}:{fingerprint}"
    if len(result) > 500:
        raise ExecutionContractError("native endpoint reference exceeds contract bounds")
    return result


def _parse(reference, prefix):
    if not isinstance(reference, str) or len(reference) > 500:
        return None
    parts = reference.split(":")
    if len(parts) != 4 or parts[0] != prefix or not parts[2].isdigit():
        return None
    return unquote(parts[1]), int(parts[2]), parts[3]


def _time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, TypeError):
        return None


def _purposes(configuration):
    values = set()
    def visit(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if str(key).endswith("secret_purpose") and isinstance(child, str) and child:
                    values.add(child)
                else:
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(configuration)
    if len(values) > 32:
        raise ExecutionContractError("endpoint secret purposes exceed the F3 contract")
    return tuple(sorted(values))


class NativeConfigurationSnapshotPort:
    def __init__(self, control, *, owner_scope: str):
        if not isinstance(owner_scope, str) or not owner_scope:
            raise ExecutionContractError("configuration projection requires an exact owner scope")
        self.control, self.store, self.owner_scope = control, control.store, owner_scope

    def _facts(self, endpoint_id):
        with closing(self.store.connect()) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            row = connection.execute("SELECT * FROM endpoints WHERE endpoint_id=? AND owner_scope=?",
                                     (endpoint_id, self.owner_scope)).fetchone()
            if row is None or int(row["version"]) < 1:
                return None
            row = dict(row)
            configuration = json.loads(row["configuration_json"])
            if not isinstance(configuration, dict):
                raise ExecutionContractError("original endpoint configuration is not an object")
            purposes = []
            for purpose in _purposes(configuration):
                secret = connection.execute("SELECT version,secret_ref FROM secret_status WHERE purpose=?",
                                            (purpose,)).fetchone()
                purposes.append({"purpose": purpose, "version": int(secret["version"]) if secret else None,
                                 "secret_ref": secret["secret_ref"] if secret else None})
            lifecycle = connection.execute("SELECT MAX(occurred_at) FROM domain_events WHERE stream_id=? "
                "AND event_type IN ('external.endpoint_created','external.endpoint_updated',"
                "'external.endpoint_validated','external.endpoint_published','local.endpoint_published')",
                ("endpoint:" + endpoint_id,)).fetchone()[0]
        material = {"deployment_id": self.store.deployment_id, "owner_scope": self.owner_scope,
            "endpoint_id": endpoint_id, "version": int(row["version"]), "kind": row["kind"],
            "launch_mode": row["launch_mode"], "address_hash": canonical_hash(row["address"]),
            "configuration_hash": canonical_hash(configuration),
            "secret_reference_set_hash": canonical_hash(purposes)}
        fingerprint = canonical_hash(material)
        snapshot = ConfigurationSnapshotRef(
            _reference(_CONFIG_PREFIX, endpoint_id, row["version"], fingerprint),
            self.store.deployment_id, self.owner_scope, endpoint_id, str(row["version"]),
            int(row["version"]), _CONFIG_SCHEMA_HASH, material["configuration_hash"],
            fingerprint, material["secret_reference_set_hash"],
            _reference(_PUBLIC_PREFIX, endpoint_id, row["version"], fingerprint))
        return row, configuration, tuple(purposes), snapshot, _time(lifecycle)

    def references(self, endpoint_id):
        facts = self._facts(endpoint_id)
        if facts is None:
            return None
        row, _, _, snapshot, _ = facts
        return {"configuration_snapshot_ref": snapshot.configuration_snapshot_ref,
            "provider_binding_ref": _reference(_PROVIDER_PREFIX, endpoint_id, row["version"],
                                                snapshot.configuration_fingerprint),
            "public_redacted_ref": snapshot.public_redacted_ref}

    def _resolve(self, reference, prefix):
        parsed = _parse(reference, prefix)
        if parsed is None:
            return None
        facts = self._facts(parsed[0])
        if facts is None or facts[0]["version"] != parsed[1] or facts[3].configuration_fingerprint != parsed[2]:
            return None
        return facts

    def read(self, configuration_snapshot_ref):
        facts = self._resolve(configuration_snapshot_ref, _CONFIG_PREFIX)
        return facts[3] if facts is not None else None

    def public_view(self, public_redacted_ref):
        """Resolve the opaque public reference without emitting configuration values."""
        facts = self._resolve(public_redacted_ref, _PUBLIC_PREFIX)
        if facts is None:
            return None
        row, _, purposes, snapshot, _ = facts
        return {"endpoint_id": row["endpoint_id"], "version": row["version"],
                "kind": row["kind"], "status": row["status"], "launch_mode": row["launch_mode"],
                "configuration_hash": snapshot.configuration_hash,
                "secret_purposes": [item["purpose"] for item in purposes]}


class NativeProviderBindingPort:
    def __init__(self, control, *, owner_scope: str):
        self.configurations = NativeConfigurationSnapshotPort(control, owner_scope=owner_scope)

    def references(self, endpoint_id):
        return self.configurations.references(endpoint_id)

    def _project(self, provider_binding_ref):
        facts = self.configurations._resolve(provider_binding_ref, _PROVIDER_PREFIX)
        if facts is None:
            return None
        row, configuration, purposes, snapshot, lifecycle_at = facts
        observation = json.loads(row["last_observation_json"] or "{}")
        if not isinstance(observation, dict):
            observation = {}
        observed_at = _time(observation.get("observed_at"))
        checked_at = observed_at or _EPOCH
        fresh_until = checked_at + timedelta(seconds=30)
        now = datetime.now(timezone.utc)
        reasons = []
        if row["status"] != "PUBLISHED" or row["launch_mode"] == "disabled":
            reasons.append("endpoint_not_published_or_disabled")
        if observed_at is None:
            reasons.append("observation_timestamp_missing")
        elif observed_at > now or fresh_until <= now:
            reasons.append("observation_expired_or_future")
        if lifecycle_at is not None and checked_at < lifecycle_at:
            reasons.append("observation_precedes_configuration_publication")
        if observation.get("reachable") is not True or observation.get("state") not in {"online", "ready", "running"}:
            reasons.append("original_owner_did_not_observe_ready")
        state = ProviderReadiness.UNAVAILABLE if reasons else ProviderReadiness.READY
        # Do not infer cancellation or safe post-dispatch retry from transport.
        scheme = urlparse(row["address"]).scheme.lower()
        egress = DataEgressClass.NONE if scheme == "loopback" else DataEgressClass.CONTENT
        provider_id = str(configuration.get("provider") or row["kind"])
        provider_version = str(configuration.get("provider_version") or row["version"])
        requirements = []
        for purpose in purposes:
            reference = purpose["secret_ref"]
            reference_type = ("ENVIRONMENT_REFERENCE" if isinstance(reference,str) and reference.startswith("env:")
                else "DPAPI_SECRET_REF" if isinstance(reference,str) and reference.startswith("secret:") else None)
            if reference_type is None:
                raise ExecutionContractError("native provider secret reference type unsupported")
            requirements.append(SecretPurposeRequirement(
                "native-secret-purpose:" + canonical_hash(purpose), purpose["purpose"],
                row["owner_scope"], provider_id, "invoke", egress, reference_type))
        timeout = configuration.get("timeout_seconds", 30)
        if type(timeout) not in (int, float) or not 0 < timeout <= 86400:
            raise ExecutionContractError("original provider timeout is outside typed bounds")
        binding = ProviderBinding(provider_binding_ref, snapshot.deployment_id, row["owner_scope"],
            row["endpoint_id"], snapshot, tuple(requirements), provider_id, provider_version,
            canonical_hash({"endpoint_kind": row["kind"], "provider_id": provider_id,
                            "provider_version": provider_version, "transport": scheme}),
            snapshot.configuration_fingerprint, egress, max(1, int(timeout * 1000)),
            ProviderRetryClass.RECONCILIATION_ONLY, state,
            max(1, int(checked_at.timestamp() * 1_000_000)), _READINESS_SCHEMA_HASH,
            fresh_until, (), False)
        readiness = ProviderReadinessProjection(provider_binding_ref, binding.fingerprint,
            binding.readiness_revision, binding.readiness_schema_hash, state,
            tuple(reasons), checked_at, fresh_until)
        return binding, readiness

    def read_binding(self, provider_binding_ref):
        projected = self._project(provider_binding_ref)
        return projected[0] if projected is not None else None

    def readiness(self, provider_binding_ref):
        projected = self._project(provider_binding_ref)
        if projected is None:
            raise ExecutionContractError("original provider reference is absent, foreign or stale")
        return projected[1]
