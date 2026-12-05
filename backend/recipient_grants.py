from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any

from .domain import DomainFault, Principal, Store, new_id, utc_now


_KINDS = frozenset({"text", "file", "image", "voice"})
_NO_EXPIRY = "9999-12-31T23:59:59Z"


class RecipientGrantService:
    """Audited, owner-scoped QQ recipient authority lifecycle."""

    def __init__(self, store: Store, control: Any) -> None:
        self.store = store
        self.control = control

    @staticmethod
    def _parse_expiry(value: Any) -> tuple[str, datetime]:
        if value in {None, ""}:
            return _NO_EXPIRY, datetime.max.replace(tzinfo=timezone.utc)
        if not isinstance(value, str):
            raise DomainFault(422, "QQ_GRANT_EXPIRY_INVALID", "validation",
                              "Grant expiry must be an ISO-8601 timestamp or empty")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise DomainFault(422, "QQ_GRANT_EXPIRY_INVALID", "validation",
                              "Grant expiry must be an ISO-8601 timestamp") from None
        if parsed.tzinfo is None:
            raise DomainFault(422, "QQ_GRANT_EXPIRY_INVALID", "validation",
                              "Grant expiry must include a timezone")
        parsed = parsed.astimezone(timezone.utc)
        now = datetime.now(timezone.utc)
        if parsed <= now:
            raise DomainFault(422, "QQ_GRANT_EXPIRY_INVALID", "validation",
                              "Grant expiry must be in the future")
        return parsed.isoformat().replace("+00:00", "Z"), parsed

    @staticmethod
    def _view(row: Any) -> dict[str, Any]:
        expired = bool(row["expires_at"] and row["expires_at"] <= utc_now())
        status = "EXPIRED" if expired and row["status"] == "ACTIVE" else row["status"]
        return {
            "grant_id": row["grant_id"], "endpoint_id": row["endpoint_id"],
            "recipient_type": row["recipient_kind"], "recipient_id": row["recipient_ref"],
            "allowed_kinds": json.loads(row["allowed_part_kinds_json"]),
            "auto_reply": bool(row["auto_reply_allowed"]), "status": status,
            "version": int(row["version"]), "expires_at": row["expires_at"],
            "reason": row["reason"], "test_scope": row["test_scope"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "usable": status == "ACTIVE",
        }

    def _row(self, tx: Any, principal: Principal, grant_id: str) -> Any:
        row = tx.execute("SELECT * FROM qq_recipient_grants WHERE grant_id=? AND owner_scope=?",
                         (grant_id, principal.owner_scope)).fetchone()
        if row is None:
            raise DomainFault(404, "QQ_RECIPIENT_GRANT_NOT_FOUND", "not_found",
                              "QQ recipient grant was not found")
        return row

    @staticmethod
    def _hash(action: str, payload: dict[str, Any]) -> str:
        raw = json.dumps([action, payload], sort_keys=True, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _prior(self, tx: Any, principal: Principal, request_id: str,
               request_hash: str) -> dict[str, Any] | None:
        row = tx.execute(
            "SELECT request_hash,result_json FROM qq_recipient_grant_requests "
            "WHERE owner_scope=? AND request_id=?", (principal.owner_scope, request_id)).fetchone()
        if row is None:
            return None
        if row["request_hash"] != request_hash:
            raise DomainFault(409, "IDEMPOTENCY_CONFLICT", "conflict",
                              "request_id was already used for different input")
        return json.loads(row["result_json"])

    def create(self, principal: Principal, request_id: str, body: dict[str, Any],
               expected_version: int = 0) -> dict[str, Any]:
        allowed = {"endpoint_id", "recipient_type", "recipient_id", "allowed_kinds",
                   "auto_reply", "expires_at", "reason", "test_scope"}
        if set(body) != allowed:
            raise DomainFault(422, "VALIDATION_ERROR", "validation", "Grant input is not closed")
        if body["recipient_type"] != "group":
            raise DomainFault(422, "QQ_GRANT_RECIPIENT_TYPE_INVALID", "validation",
                              "Only explicit QQ group recipients are supported")
        recipient_id = str(body["recipient_id"])
        if re.fullmatch(r"[0-9]{1,32}", recipient_id) is None:
            raise DomainFault(422, "QQ_GRANT_RECIPIENT_INVALID", "validation",
                              "Recipient must be one explicit numeric group id")
        kinds = body["allowed_kinds"]
        if (not isinstance(kinds, list) or not kinds or len(kinds) != len(set(kinds))
                or any(not isinstance(item, str) or item not in _KINDS for item in kinds)):
            raise DomainFault(422, "QQ_GRANT_KIND_INVALID", "validation",
                              "allowed_kinds must be a unique explicit supported list")
        if type(body["auto_reply"]) is not bool:
            raise DomainFault(422, "VALIDATION_ERROR", "validation",
                              "auto_reply must be boolean")
        reason, test_scope = body["reason"], body["test_scope"]
        if (not isinstance(reason, str) or not 1 <= len(reason) <= 500
                or not isinstance(test_scope, str) or not 1 <= len(test_scope) <= 200):
            raise DomainFault(422, "VALIDATION_ERROR", "validation",
                              "reason and test_scope must be bounded non-empty strings")
        expires_at, _ = self._parse_expiry(body["expires_at"])
        endpoint_id = str(body["endpoint_id"])
        endpoint = self.control.get_endpoint(principal, endpoint_id)
        if endpoint["data"].get("kind") != "qq" or endpoint["status"] != "PUBLISHED":
            raise DomainFault(422, "QQ_ENDPOINT_REQUIRED", "validation",
                              "A published owner-scoped QQ Endpoint is required")
        if type(expected_version) is not int or expected_version < 0:
            raise DomainFault(422, "VALIDATION_ERROR", "validation", "expected_version is invalid")
        request_hash = self._hash("create", {**body, "expected_version": expected_version,
                                               "recipient_id": recipient_id,
                                               "allowed_kinds": sorted(kinds),
                                               "expires_at": expires_at})
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            prior = self._prior(tx, principal, request_id, request_hash)
            if prior is not None:
                tx.rollback(); return prior
            existing = tx.execute(
                "SELECT * FROM qq_recipient_grants WHERE owner_scope=? AND endpoint_id=? "
                "AND recipient_kind='group' AND recipient_ref=?",
                (principal.owner_scope, endpoint_id, recipient_id)).fetchone()
            now = utc_now()
            if existing is not None and not (existing["status"] == "REVOKED"
                                              or (existing["expires_at"] and existing["expires_at"] <= now)):
                tx.rollback(); raise DomainFault(409, "QQ_RECIPIENT_GRANT_EXISTS", "conflict",
                                                  "A current grant for this explicit recipient already exists")
            actual_version = int(existing["version"]) if existing is not None else 0
            if expected_version != actual_version:
                tx.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                                  "QQ recipient grant version changed")
            if existing is None:
                grant_id, version, event = new_id("qq-grant"), 0, "qq.recipient_grant_created"
                tx.execute(
                    "INSERT INTO qq_recipient_grants(grant_id,owner_scope,endpoint_id,recipient_kind,"
                    "recipient_ref,allowed_part_kinds_json,mentions_all_allowed,auto_reply_allowed,max_parts,"
                    "max_bytes,status,version,expires_at,created_at,updated_at,reason,test_scope) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (grant_id, principal.owner_scope, endpoint_id, "group", recipient_id,
                     json.dumps(sorted(kinds)), 0, int(body["auto_reply"]), 16, 50_000_000, "DRAFT", version,
                     expires_at, now, now, reason, test_scope))
            else:
                grant_id, version, event = existing["grant_id"], int(existing["version"]) + 1, "qq.recipient_grant_redrafted"
                tx.execute(
                    "UPDATE qq_recipient_grants SET allowed_part_kinds_json=?,mentions_all_allowed=0,"
                    "auto_reply_allowed=?,max_parts=16,max_bytes=50000000,status='DRAFT',version=?,"
                    "expires_at=?,updated_at=?,reason=?,test_scope=? WHERE grant_id=? AND owner_scope=?",
                    (json.dumps(sorted(kinds)), int(body["auto_reply"]), version, expires_at, now, reason, test_scope,
                     grant_id, principal.owner_scope))
            row = self._row(tx, principal, grant_id); result = self._view(row)
            self.store._append_event(tx, f"qq-recipient-grant:{grant_id}",
                                     event, principal.principal_id,
                                     {"grant_id": grant_id, "endpoint_id": endpoint_id,
                                      "recipient_type": "group", "recipient_id": recipient_id,
                                      "version": version, "status": "DRAFT", "request_id": request_id,
                                      "allowed_kinds": sorted(kinds), "auto_reply": body["auto_reply"],
                                      "expires_at": expires_at, "reason": reason, "test_scope": test_scope})
            tx.execute("INSERT INTO qq_recipient_grant_requests VALUES(?,?,?,?,?,?,?)",
                       (principal.owner_scope, request_id, "create", request_hash, grant_id,
                        json.dumps(result, ensure_ascii=False), now))
            tx.commit(); return result

    def list(self, principal: Principal) -> list[dict[str, Any]]:
        with self.store.connect() as tx:
            rows = tx.execute("SELECT * FROM qq_recipient_grants WHERE owner_scope=? "
                              "ORDER BY updated_at DESC,grant_id", (principal.owner_scope,)).fetchall()
        return [self._view(row) for row in rows]

    def get(self, principal: Principal, grant_id: str) -> dict[str, Any]:
        with self.store.connect() as tx:
            return self._view(self._row(tx, principal, grant_id))

    def transition(self, principal: Principal, grant_id: str, action: str,
                   request_id: str, expected_version: int) -> dict[str, Any]:
        if action not in {"enable", "revoke"}:
            raise ValueError("invalid grant transition")
        request_hash = self._hash(action, {"grant_id": grant_id,
                                           "expected_version": expected_version})
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            prior = self._prior(tx, principal, request_id, request_hash)
            if prior is not None:
                tx.rollback(); return prior
            row = self._row(tx, principal, grant_id)
            if int(row["version"]) != expected_version:
                tx.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                                  "QQ recipient grant version changed")
            if action == "enable":
                if row["status"] != "DRAFT" or row["expires_at"] <= utc_now():
                    tx.rollback(); raise DomainFault(422, "QQ_GRANT_NOT_ENABLEABLE", "validation",
                                                      "Only an unexpired draft grant can be enabled")
                status, event = "ACTIVE", "qq.recipient_grant_enabled"
            else:
                if row["status"] == "REVOKED":
                    tx.rollback(); raise DomainFault(422, "QQ_GRANT_ALREADY_REVOKED", "validation",
                                                      "Grant is already revoked")
                status, event = "REVOKED", "qq.recipient_grant_revoked"
            now = utc_now(); version = expected_version + 1
            tx.execute("UPDATE qq_recipient_grants SET status=?,version=?,updated_at=? "
                       "WHERE grant_id=? AND owner_scope=? AND version=?",
                       (status, version, now, grant_id, principal.owner_scope, expected_version))
            result = self._view(self._row(tx, principal, grant_id))
            self.store._append_event(tx, f"qq-recipient-grant:{grant_id}", event,
                                     principal.principal_id,
                                     {"grant_id": grant_id, "version": version, "status": status,
                                      "request_id": request_id})
            tx.execute("INSERT INTO qq_recipient_grant_requests VALUES(?,?,?,?,?,?,?)",
                       (principal.owner_scope, request_id, action, request_hash, grant_id,
                        json.dumps(result, ensure_ascii=False), now))
            tx.commit(); return result
