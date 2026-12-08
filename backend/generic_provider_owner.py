"""Exact external-provider admission inside the existing Runtime dispatch.

ControlPlane remains the endpoint lifecycle owner. ExternalCapabilityService
remains the effect, idempotency, UNKNOWN-outcome and Artifact owner. This adapter
does not authorize callers or create a second invocation/recovery queue.
"""
from contextlib import closing, contextmanager
from contextvars import ContextVar
import hashlib
import json

from .domain import DomainFault
from .external import ExternalCapabilityService, MODEL_OCR_KIND, MODEL_OCR_PREFIX
from . import runtime_ownership


KINDS = {"media.ocr": ("ocr",), "speech.tts": ("tts",),
         "compile.c": ("compiler",), "compile.cpp": ("compiler",)}
_ALIAS_PROVIDER = ContextVar("original_external_alias_provider", default=None)


def admitted_provider_kind(capability, kind, status, endpoint_id):
    if kind == MODEL_OCR_KIND:
        return (capability == "media.ocr" and status == "CONFIGURED"
                and isinstance(endpoint_id, str) and endpoint_id.startswith(MODEL_OCR_PREFIX))
    return kind in KINDS.get(capability, ()) and status == "PUBLISHED"


@contextmanager
def pinned_alias_provider(store, handle_id, capability, pin, *, secret_control=None):
    token = _ALIAS_PROVIDER.set((str(store.db_path), handle_id, capability, pin, secret_control))
    try:
        yield
    finally:
        _ALIAS_PROVIDER.reset(token)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _material(store, row):
    return {"deployment_id": store.deployment_id, "endpoint_id": row["endpoint_id"],
            "owner_scope": row["owner_scope"], "kind": row["kind"],
            "version": int(row["version"]), "status": row["status"],
            "launch_mode": row["launch_mode"], "address_hash": _hash(row["address"]),
            "configuration_hash": _hash(json.loads(row["configuration_json"]))}


class NativeExternalProviderOwner:
    def __init__(self, external):
        self.external = external
        self.store = external.store
        self.control = external.control

    def capture(self, principal, capability, endpoint_id=None):
        kinds = KINDS.get(capability)
        if not kinds:
            raise DomainFault(422, "GENERIC_PROVIDER_NOT_APPLICABLE", "validation",
                              "This capability has no external endpoint provider")
        route = (self.external._model_ocr_route()
                 if capability == "media.ocr" and endpoint_id is None else None)
        row = route[0] if route else None
        if row is None:
            with closing(self.store.connect()) as connection:
                row = connection.execute(
                "SELECT * FROM endpoints WHERE kind IN (" + ",".join("?" for _ in kinds) +
                ") AND status='PUBLISHED' AND launch_mode!='disabled' "
                "AND owner_scope IN (?,?) AND (? IS NULL OR endpoint_id=?) "
                "ORDER BY updated_at DESC,endpoint_id LIMIT 1",
                (*kinds, principal.owner_scope, "deployment/" + self.store.deployment_id,
                 endpoint_id, endpoint_id)).fetchone()
        if row is None:
            raise DomainFault(503, "ENDPOINT_UNAVAILABLE", "dependency",
                              "No published scoped endpoint is available", retryable=True)
        material = _material(self.store, row)
        material.update(capability=capability, principal_id=principal.principal_id,
                        principal_scope=principal.owner_scope)
        return {**material, "fingerprint": _hash(material)}

    def _resolve(self, connection, principal, capability, pin):
        material = {k: v for k, v in pin.items() if k != "fingerprint"}
        if (_hash(material) != pin.get("fingerprint") or
                pin.get("capability") != capability or
                pin.get("principal_id") != principal.principal_id or
                pin.get("principal_scope") != principal.owner_scope):
            raise DomainFault(409, "GENERIC_PROVIDER_PIN_STALE", "concurrency",
                              "Provider pin identity differs")
        if pin.get("kind") == MODEL_OCR_KIND and capability == "media.ocr":
            route = self.external._model_ocr_route()
            row = route[0] if route else None
        else:
            row = connection.execute("SELECT * FROM endpoints WHERE endpoint_id=?",
                                     (pin.get("endpoint_id"),)).fetchone()
        expected = {k: v for k, v in material.items()
                    if k not in {"capability", "principal_id", "principal_scope"}}
        if (row is None or _material(self.store, row) != expected or
                not admitted_provider_kind(capability, row["kind"], row["status"], row["endpoint_id"]) or
                row["launch_mode"] == "disabled" or
                row["owner_scope"] not in {principal.owner_scope,
                                           "deployment/" + self.store.deployment_id}):
            raise DomainFault(409, "GENERIC_PROVIDER_PIN_STALE", "concurrency",
                              "Endpoint version, configuration or lifecycle changed")
        return dict(row), json.loads(row["configuration_json"])

    def execute(self, principal, capability, arguments, handle_id=None, provider_pin=None):
        """Called after original ToolDispatcher authority/budget/health checks.

        In-flight admitted requests retain their captured configuration. Endpoint
        mutation fences subsequent dispatch; it never blindly replays an unknown
        effect against another provider. Lifecycle commands stay on ControlPlane.
        """
        claim = runtime_ownership.current(self.store, handle_id)
        if claim is None or claim["owner_scope"] != principal.owner_scope:
            raise DomainFault(409, "GENERIC_RUNTIME_REQUIRED", "concurrency",
                              "Original Runtime dispatch context is required")
        override = _ALIAS_PROVIDER.get()
        if (provider_pin is None and override is not None and
                override[:3] == (str(self.store.db_path), handle_id, capability)):
            provider_pin = override[3]
        pin = provider_pin if provider_pin is not None else self.capture(principal, capability)
        with closing(self.store.connect()) as connection:
            if not runtime_ownership.matches(self.store, connection, claim):
                raise DomainFault(409, "GENERIC_RUNTIME_FENCE_STALE", "concurrency",
                                  "Original Runtime ownership changed")
            self._resolve(connection, principal, capability, pin)
        # A per-call view avoids mutating the shared external owner across tasks.
        # Skip its constructor: the original owner already owns initialization.
        view = object.__new__(_PinnedExternalCall)
        view.__dict__.update(self.external.__dict__)
        if (override is not None and override[:3] == (str(self.store.db_path), handle_id, capability)
                and override[3] == pin and override[4] is not None):
            view.control = override[4]
        view._provider_owner, view._provider_pin = self, dict(pin)
        view._provider_principal, view._provider_capability = principal, capability
        view._provider_claim = claim
        return view.execute(principal, capability, arguments, handle_id)


class _PinnedExternalCall(ExternalCapabilityService):
    def _endpoint(self, kinds):
        kind = self._provider_pin["kind"]
        if kind not in kinds and not (kind == MODEL_OCR_KIND and "ocr" in kinds):
            raise DomainFault(409, "GENERIC_PROVIDER_PIN_STALE", "concurrency",
                              "Producer requested another provider kind")
        with closing(self.store.connect()) as connection:
            return self._provider_owner._resolve(connection, self._provider_principal,
                self._provider_capability, self._provider_pin)

    def _request(self, principal, capability, endpoint, configuration, payload, key):
        # Do not rewrite key: UNKNOWN from an earlier dispatch must remain UNKNOWN
        # even when provider selection changes. Original request owns the effect.
        with self.store._write_lock, closing(self.store.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not runtime_ownership.matches(self.store, connection, self._provider_claim):
                raise DomainFault(409, "GENERIC_RUNTIME_FENCE_STALE", "concurrency",
                                  "Original Runtime ownership changed before dispatch")
            current, _ = self._provider_owner._resolve(connection, principal, capability,
                                                       self._provider_pin)
            if current != endpoint:
                # Observations may change without a configuration change.
                if _material(self.store, current) != _material(self.store, endpoint):
                    raise DomainFault(409, "GENERIC_PROVIDER_PIN_STALE", "concurrency",
                                      "Selected provider differs from captured endpoint")
            prior = connection.execute("SELECT * FROM external_attempts WHERE owner_scope=? "
                "AND capability=? AND idempotency_key=?",
                (principal.owner_scope, capability, key)).fetchone()
            if prior is not None and prior["endpoint_id"] != endpoint["endpoint_id"]:
                raise DomainFault(409, "GENERIC_PROVIDER_REPLAY_CONFLICT", "conflict",
                                  "Existing effect belongs to another provider; resolve it first")
            # Admission identity also fences simultaneous calls before the
            # original external owner has inserted its effect intent.
            admitted = connection.execute(
                    "SELECT payload_json FROM domain_events WHERE event_type="
                    "'generic.external_provider_admitted' AND "
                    "json_extract(payload_json,'$.provider_pin.principal_scope')=? AND "
                    "json_extract(payload_json,'$.provider_pin.capability')=? AND "
                    "json_extract(payload_json,'$.idempotency_key_hash')=? "
                    "ORDER BY occurred_at LIMIT 1",
                    (principal.owner_scope, capability, _hash(key))).fetchone()
            old_pin = json.loads(admitted["payload_json"])["provider_pin"] if admitted else None
            receipt = json.loads(prior["receipt_json"] or "{}") if prior is not None else {}
            if ((old_pin is not None and any(old_pin.get(k) != self._provider_pin.get(k)
                        for k in ("endpoint_id", "version", "configuration_hash", "address_hash")))
                        or (receipt.get("endpoint_version") is not None and
                            receipt["endpoint_version"] != endpoint["version"])):
                raise DomainFault(409, "GENERIC_PROVIDER_REPLAY_CONFLICT", "conflict",
                                  "Existing effect used another provider version; resolve it first")
            if admitted is None:
                from .native_resource_metering import reserve_bounded_work, settle_bounded_work
                payload_hash = hashlib.sha256(json.dumps(payload, ensure_ascii=False,
                    separators=(",", ":")).encode()).hexdigest()
                provider_work = reserve_bounded_work(self.store, principal,
                    self._provider_claim['handle_id'], 'provider_job', _hash(key),
                    {'endpoint_id': endpoint['endpoint_id'], 'capability': capability,
                     'payload_hash': payload_hash}, connection=connection)
                self.store._append_event(connection, "chain:" + self._provider_claim["handle_id"],
                    "generic.external_provider_admitted", principal.principal_id,
                    {"provider_pin": self._provider_pin, "idempotency_key_hash": _hash(key),
                     "payload_hash": payload_hash,
                     "activation_epoch": self._provider_claim["activation_epoch"]},
                    correlation_id=self._provider_claim["handle_id"])
                settle_bounded_work(provider_work, connection=connection, dispatched=True)
            connection.commit()
        return super()._request(principal, capability, endpoint, configuration, payload, key)
