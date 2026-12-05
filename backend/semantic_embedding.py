"""Existing retrieval EmbeddingPort bound to a managed local model endpoint."""
from __future__ import annotations

from datetime import datetime, timezone
import http.client
import ipaddress
import json
import math
import time
from urllib.parse import urlsplit

from src.application.retrieval.ports import (EmbeddingReceipt, QueryEmbeddingReceipt,
    ProviderReceipt, ProviderEffectClass, ProviderEffectOutcome)
from src.adapters.sqlite.retrieval_embedding_identity import MODEL_FIELDS, embedding_fingerprint
from src.domain.retrieval import ValidationError, canonical_hash


class LocalModelEmbeddingBridge:
    def __init__(self, control, *, endpoint_id=None):
        self.control = control
        self.endpoint_id = endpoint_id
        self._observation = None
        self._process_identity = None
        self._observed_monotonic = 0.0

    def _binding(self):
        endpoint = (self.control.published_endpoint("embedding", endpoint_id=self.endpoint_id)
            if self.endpoint_id is not None else self.control.published_endpoint("embedding"))
        if endpoint is None:
            raise ValidationError("no published embedding endpoint")
        data = endpoint["data"]
        configuration = data.get("configuration") or {}
        url = urlsplit(data.get("address") or "")
        if (endpoint["status"] != "PUBLISHED" or data.get("launch_mode") != "managed"
                or url.scheme != "http" or url.username or url.password or url.query or url.fragment
                or url.path not in {"", "/"} or url.hostname is None
                or not ipaddress.ip_address(url.hostname).is_loopback):
            raise ValidationError("embedding endpoint must be an explicit managed loopback service")
        identity = configuration.get("embedding_identity")
        if (type(identity) is not dict or set(identity) != {*MODEL_FIELDS, "fingerprint"}
                or identity["provider_id"] != "local-transformers"
                or identity["normalization"] != "l2"
                or type(identity["dimensions"]) is not int or identity["dimensions"] < 1
                or identity["fingerprint"] != embedding_fingerprint(identity)):
            raise ValidationError("embedding endpoint model identity is incomplete")
        secret = self.control.resolve_secret(str(configuration.get("auth_secret_purpose") or ""))
        if len(secret) < 32:
            raise ValidationError("embedding endpoint authentication is unavailable")
        return endpoint, url, identity, secret

    @staticmethod
    def _request(url, secret, path, body=None, *, timeout):
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=max(0.1, timeout))
        try:
            raw = None if body is None else json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
            connection.request("GET" if raw is None else "POST", path, body=raw,
                headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json"})
            response = connection.getresponse()
            data = response.read(2_000_001)
            if response.status != 200 or len(data) > 2_000_000:
                raise ValidationError("embedding provider rejected the bounded request")
            return json.loads(data)
        finally:
            connection.close()

    def configured_identity(self):
        """Read the published model binding without health I/O or readiness claims."""
        try:
            endpoint, _, identity, _ = self._binding()
            return {"state": "configured", "semantic": True, **identity,
                    "endpoint_id": endpoint["id"], "endpoint_version": endpoint["version"]}
        except Exception as exc:
            return {"state": "not_ready", "semantic": False,
                    "reason": "embedding_" + type(exc).__name__}

    def probe(self):
        """Explicit bounded health IO; readiness itself never contacts the worker."""
        try:
            endpoint, url, identity, secret = self._binding()
            observed = self._request(url, secret, "/health", timeout=2)
            if (observed.get("state") != "ready" or observed.get("semantic") is not True
                    or any(observed.get(key) != value for key, value in identity.items())
                    or not observed.get("probed_at")):
                raise ValidationError("embedding provider has not verified the configured model")
            self._observation = {"state": "ready", "semantic": True, **identity,
                "endpoint_id": endpoint["id"], "endpoint_version": endpoint["version"],
                "probed_at": observed["probed_at"]}
            current, _, current_identity, _ = self._binding()
            if (current["id"] != endpoint["id"] or current["version"] != endpoint["version"]
                    or current_identity != identity
                    or current.get("_managed_process_identity") != endpoint.get("_managed_process_identity")):
                raise ValidationError("embedding binding changed during health observation")
            self.control._record_endpoint_probe(endpoint, {
                "reachable": True, "state": "online", "provider": "configured_embedding",
                "readiness": dict(self._observation), "capabilities": ["retrieval.embedding"],
                "observed_at": datetime.now(timezone.utc).isoformat()})
            self._process_identity = endpoint.get("_managed_process_identity")
            self._observed_monotonic = time.monotonic()
            return dict(self._observation)
        except Exception as exc:
            self._observation = None
            return {"state": "not_ready", "semantic": False,
                "reason": "embedding_" + type(exc).__name__}

    def readiness(self):
        try:
            endpoint, _, identity, _ = self._binding()
            observed = self._observation
            stale = (observed is None or time.monotonic() - self._observed_monotonic > 60
                    or observed["endpoint_id"] != endpoint["id"]
                    or observed["endpoint_version"] != endpoint["version"]
                    or self._process_identity != endpoint.get("_managed_process_identity")
                    or any(observed.get(key) != value for key, value in identity.items()))
            if stale:
                # Original startup probe ran before the managed worker was listening.
                # A published binding with a stale observation is re-probed once per
                # window; failure keeps not_ready and does not retry inside the window.
                if time.monotonic() - self._observed_monotonic <= 60:
                    raise ValidationError("configured model has no matching verified observation")
                self._observed_monotonic = time.monotonic()
                probed = self.probe()
                if probed.get("state") != "ready":
                    raise ValidationError("configured model has no matching verified observation")
                observed = self._observation
            return dict(observed)
        except Exception as exc:
            self._observation = None
            return {"state": "not_ready", "semantic": False,
                "reason": "embedding_" + type(exc).__name__}

    def _embed(self, texts, expected, deadline):
        try:
            return self._embed_bound(texts, expected, deadline)
        except Exception:
            self._observation = None
            raise

    def _embed_bound(self, texts, expected, deadline):
        if (type(texts) not in {tuple, list} or not texts
                or any(type(text) is not str or not text for text in texts)):
            raise ValidationError("embedding request requires nonempty ordered texts")
        endpoint, url, identity, secret = self._binding()
        if any(identity[key] != expected[key] for key in MODEL_FIELDS):
            raise ValidationError("active model differs from persisted index identity; rebuild is required")
        vectors, receipts = [], []
        for offset in range(0, len(texts), 4):
            batch = list(texts[offset:offset + 4])
            remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
            if remaining <= 0:
                raise ValidationError("embedding request deadline expired")
            request_hash = canonical_hash([identity["fingerprint"], batch])
            value = self._request(url, secret, "/embeddings", {"request_hash": request_hash,
                "fingerprint": identity["fingerprint"], "texts": batch}, timeout=min(60.0, remaining))
            if datetime.now(timezone.utc) >= deadline:
                raise ValidationError("embedding response arrived after the request deadline")
            result = value.get("vectors")
            if (value.get("request_hash") != request_hash
                    or any(value.get(key) != item for key, item in identity.items())
                    or type(result) is not list or len(result) != len(batch)
                    or any(type(vector) is not list or len(vector) != identity["dimensions"]
                        or any(type(x) not in {float, int} or not math.isfinite(x) for x in vector)
                        or abs(sum(x*x for x in vector) - 1.0) > 0.001 for vector in result)):
                raise ValidationError("embedding response escaped its input or model identity")
            if not isinstance(value.get("receipt_id"), str) or not value["receipt_id"]:
                raise ValidationError("embedding response receipt is absent")
            vectors.extend(tuple(float(x) for x in vector) for vector in result)
            receipts.append(value["receipt_id"])
        current, _, current_identity, _ = self._binding()
        if (current["id"] != endpoint["id"] or current["version"] != endpoint["version"] or current_identity != identity
                or current.get("_managed_process_identity") != endpoint.get("_managed_process_identity")):
            raise ValidationError("embedding endpoint changed during execution")
        self._observation = {"state": "ready", "semantic": True, **identity,
            "endpoint_id": endpoint["id"], "endpoint_version": endpoint["version"],
            "probed_at": datetime.now(timezone.utc).isoformat()}
        self._observed_monotonic = time.monotonic()
        self._process_identity = endpoint.get("_managed_process_identity")
        return tuple(vectors), {"endpoint_id": endpoint["id"], "endpoint_version": endpoint["version"],
            "identity": identity, "receipt_ids": receipts, "vectors_hash": canonical_hash(vectors)}

    def embed_chunks(self, *, context, request_hash, texts, provider_id, model_id,
                     model_version, dimensions, deadline):
        identity = dict(provider_id=provider_id, model_id=model_id, model_version=model_version,
                        normalization="l2", dimensions=dimensions)
        vectors, facts = self._embed(texts, identity, deadline)
        receipt = ProviderReceipt(context, ProviderEffectClass.EMBEDDING,
            "semantic-" + canonical_hash(facts)[:48], request_hash,
            ProviderEffectOutcome.APPLIED, canonical_hash(facts))
        return EmbeddingReceipt(receipt, provider_id, model_id, model_version, "l2", dimensions, vectors)

    def embed_query(self, *, request_hash, text, provider_id, model_id, model_version, dimensions, deadline_ms):
        from datetime import timedelta
        identity = dict(provider_id=provider_id, model_id=model_id, model_version=model_version,
                        normalization="l2", dimensions=dimensions)
        vectors, facts = self._embed((text,), identity,
            datetime.now(timezone.utc) + timedelta(milliseconds=deadline_ms))
        return QueryEmbeddingReceipt("semantic-query-" + canonical_hash(facts)[:40], request_hash,
            provider_id, model_id, model_version, "l2", dimensions, vectors)

    def reconcile(self, *, context, intents, receipts):
        from src.adapters.sqlite.rag_maintenance_dependencies import _reconcile
        return _reconcile(context, intents, receipts)
