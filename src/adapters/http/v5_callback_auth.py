"""Endpoint-bound API-282 HMAC, timestamp, nonce and replay boundary."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
from typing import Any, Callable, Mapping


class V5CallbackAuthError(RuntimeError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class V5CallbackAuthenticator:
    def __init__(self, *, deployment_id: str, connect: Callable[[], Any],
                 secret_resolver: Callable[[str], str], window_seconds: int = 300) -> None:
        self.deployment_id = deployment_id
        self.connect = connect
        self.secret_resolver = secret_resolver
        self.window_seconds = window_seconds

    def authenticate(self, *, method: str, canonical_path: str,
                     channel_kind: str, endpoint_id: str,
                     headers: Mapping[str, str], raw: bytes) -> Mapping[str, Any]:
        key_id = headers.get("X-Callback-Key-Id", "")
        timestamp = headers.get("X-Callback-Timestamp", "")
        nonce = headers.get("X-Callback-Nonce", "")
        algorithm = headers.get("X-Callback-Signature-Algorithm", "")
        signature = headers.get("X-Callback-Signature", "")
        supplied_scope = headers.get("X-Callback-Endpoint-Scope", "")
        if algorithm != "HMAC-SHA256" or not key_id or not nonce or len(nonce) > 200:
            raise V5CallbackAuthError(401, "CALLBACK_SIGNATURE_INVALID", "callback identity is invalid")
        try:
            signed_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError as exc:
            raise V5CallbackAuthError(401, "CALLBACK_TIMESTAMP_INVALID", "callback timestamp is invalid") from exc
        now = datetime.now(timezone.utc)
        if abs((now - signed_at).total_seconds()) > self.window_seconds:
            raise V5CallbackAuthError(401, "CALLBACK_TIMESTAMP_INVALID", "callback timestamp is outside the accepted window")
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT owner_scope,configuration_json FROM endpoints WHERE endpoint_id=? AND kind=? AND LOWER(status) IN ('published','active','degraded')",
                (endpoint_id, channel_kind),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise V5CallbackAuthError(403, "CALLBACK_ENDPOINT_SCOPE_MISMATCH", "callback endpoint scope is unavailable")
        owner_scope = str(row["owner_scope"])
        configuration = json.loads(row["configuration_json"])
        expected_scope = f"{self.deployment_id}|{owner_scope}|{channel_kind}|{endpoint_id}"
        if not hmac.compare_digest(supplied_scope, expected_scope):
            raise V5CallbackAuthError(403, "CALLBACK_ENDPOINT_SCOPE_MISMATCH", "callback endpoint scope differs")
        purpose = str(configuration.get("callback_secret_purpose") or f"{channel_kind}:{endpoint_id}:callback")
        configured_key_id = str(configuration.get("callback_key_id") or purpose)
        if not hmac.compare_digest(key_id, configured_key_id):
            raise V5CallbackAuthError(401, "CALLBACK_SIGNATURE_INVALID", "callback key identity is invalid")
        payload_hash = hashlib.sha256(raw).hexdigest().upper()
        signed = json.dumps([method.upper(), canonical_path, self.deployment_id, owner_scope,
                             endpoint_id, key_id, timestamp, nonce, payload_hash],
                            ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        secret = self.secret_resolver(purpose)
        expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature.lower(), expected.lower()):
            raise V5CallbackAuthError(401, "CALLBACK_SIGNATURE_INVALID", "callback signature is invalid")
        nonce_hash = hashlib.sha256(nonce.encode("utf-8")).hexdigest().upper()
        expires = datetime.fromtimestamp(signed_at.timestamp() + self.window_seconds,
                                         timezone.utc).isoformat()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT request_hash FROM channel_callback_nonces WHERE deployment_id=? AND owner_scope=? AND endpoint_id=? AND key_id=? AND nonce_hash=?",
                (self.deployment_id, owner_scope, endpoint_id, key_id, nonce_hash),
            ).fetchone()
            if existing is not None and str(existing["request_hash"]) != payload_hash:
                connection.rollback()
                raise V5CallbackAuthError(409, "CALLBACK_NONCE_REPLAY", "callback nonce was reused")
            if existing is None:
                connection.execute(
                    "INSERT INTO channel_callback_nonces(deployment_id,owner_scope,endpoint_id,key_id,nonce_hash,signed_at,expires_at,request_hash,status) VALUES(?,?,?,?,?,?,?,?,?)",
                    (self.deployment_id, owner_scope, endpoint_id, key_id, nonce_hash,
                     signed_at.isoformat(), expires, payload_hash, "ACCEPTED"),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {"deployment_id": self.deployment_id, "owner_scope": owner_scope,
                "endpoint_id": endpoint_id, "channel_kind": channel_kind,
                "payload_hash": payload_hash, "nonce_hash": nonce_hash, "key_id": key_id,
                "exact_replay": existing is not None}


__all__ = ["V5CallbackAuthError", "V5CallbackAuthenticator"]
