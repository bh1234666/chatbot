"""Supervised, durable QQ delivery application boundary for API-235..API-240.

Acceptance commits policy, one-shot consent, resource/fencing facts, ordered
parts, provider-effect intents and outbox records.  This module never calls a
provider; a separately supervised worker must claim the fenced outbox later.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import uuid
from typing import Any


class QQDeliveryError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 422) -> None:
        super().__init__(message); self.code = code; self.status = status


PREVIEW_FIELDS = frozenset({"expected_endpoint_version", "recipient", "reply_to",
    "mentions", "parts", "client_delivery_id", "approval_id"})
ACCEPT_FIELDS = PREVIEW_FIELDS | {"source_output_id"}
CANCEL_FIELDS = frozenset({"expected_version", "command_id", "reason"})
RECOVER_FIELDS = frozenset({"expected_version", "command_id", "strategy"})
PART_FIELDS = {
    "text": frozenset({"kind", "text"}),
    "image": frozenset({"kind", "artifact_id", "alt_text"}),
    "file": frozenset({"kind", "artifact_id", "display_name"}),
    "voice": frozenset({"kind", "artifact_id", "text_fallback_artifact_id"}),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _hash(value: Any) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _exact(value: Any, fields: frozenset[str], name: str) -> dict[str, Any]:
    if type(value) is not dict or not set(value) <= fields:
        raise QQDeliveryError("VALIDATION_ERROR", f"{name} contains undeclared fields")
    return value


def _idempotency_scope(principal, api_id: str, endpoint_id: str, key: str) -> str:
    return f"qq:{api_id}:{_hash([principal.owner_scope, endpoint_id, key])}"


def _validate_artifact_content(tx, deployment_id, owner_scope, payload):
    """Read the original Artifact authority in the existing admission transaction."""
    from src.adapters.sqlite.artifact_derivation import artifact_content_visible
    kind = payload.get('kind')
    if kind == 'message':
        for part in payload['parts']:
            _validate_artifact_content(tx, deployment_id, owner_scope, part)
        return
    native = kind in {'native_message', 'native_file', 'native_action'}
    identities = payload.get('artifact_ids', []) if native else ([payload.get('artifact_id')] if kind != 'text' else [])
    if type(identities) not in {list, tuple} or any(type(i) is not str or not i for i in identities):
        raise QQDeliveryError('POLICY_DENIED', 'QQ Artifact identity is absent')
    hashes = set()
    for identity in identities:
        row = tx.execute('SELECT blob_hash,size FROM artifacts WHERE artifact_id=? AND owner_scope=?',
            (identity, owner_scope)).fetchone()
        if (row is None or not artifact_content_visible(tx, deployment_id, owner_scope, identity,
                content_hash=row['blob_hash'], byte_count=int(row['size']))):
            raise QQDeliveryError('POLICY_DENIED', 'QQ Artifact content authority is unavailable')
        hashes.add(row['blob_hash'])
    expected = set(payload.get('blobs', {}).values()) if native else ({payload.get('artifact_hash')} if identities else set())
    if hashes != expected:
        raise QQDeliveryError('POLICY_DENIED', 'QQ Artifact identities differ from frozen media bytes')


class QQDeliveryApplication:
    automatic_real_provider_calls = 0

    def __init__(self, store, control) -> None:
        self.store = store; self.control = control

    @staticmethod
    def _sender(principal) -> None:
        if "risk.external_write.qq" not in principal.capabilities:
            raise QQDeliveryError("FORBIDDEN", "QQ outbound permission is absent", 403)

    @staticmethod
    def _operator(principal) -> None:
        if not principal.is_operator:
            raise QQDeliveryError("FORBIDDEN", "QQ recovery requires operator authority", 403)

    def _endpoint(self, principal, endpoint_id: str, expected_version: int | None = None) -> dict[str, Any]:
        endpoint = self.control.get_endpoint(principal, endpoint_id)
        configuration = endpoint["data"].get("configuration") or {}
        if endpoint["data"].get("kind") != "qq" or endpoint["status"] != "PUBLISHED":
            raise QQDeliveryError("PROVIDER_UNAVAILABLE", "published QQ endpoint is unavailable", 503)
        if expected_version is not None and endpoint["version"] != expected_version:
            raise QQDeliveryError("VERSION_CONFLICT", "QQ endpoint version changed", 409)
        if configuration.get("outbound_enabled") is not True:
            raise QQDeliveryError("POLICY_DENIED", "QQ outbound is not enabled", 422)
        return endpoint

    def _material(self, principal, endpoint_id: str, body: dict[str, Any], fields: frozenset[str]):
        _exact(body, fields, "QQ delivery")
        required = {"expected_endpoint_version", "recipient", "parts", "client_delivery_id"}
        if required - set(body) or type(body["expected_endpoint_version"]) is not int or body["expected_endpoint_version"] < 0:
            raise QQDeliveryError("VALIDATION_ERROR", "QQ delivery identity is incomplete")
        client_id = body["client_delivery_id"]
        if type(client_id) is not str or not 8 <= len(client_id) <= 200:
            raise QQDeliveryError("VALIDATION_ERROR", "client_delivery_id is invalid")
        recipient = body["recipient"]
        if type(recipient) is not dict or recipient.get("kind") not in {"group", "private"}:
            raise QQDeliveryError("VALIDATION_ERROR", "recipient is invalid")
        recipient_field = "group_id" if recipient["kind"] == "group" else "user_id"
        allowed_recipient = {"kind", recipient_field} | ({"conversation_group_id"} if recipient["kind"] == "private" else set())
        if set(recipient) - allowed_recipient or re.fullmatch(r"[0-9]{1,32}", str(recipient.get(recipient_field, ""))) is None:
            raise QQDeliveryError("VALIDATION_ERROR", "recipient identity is not normalized")
        recipient_id = str(recipient[recipient_field]); mentions = body.get("mentions") or []
        if type(mentions) is not list or len(mentions) > 64 or len(set(mentions)) != len(mentions) or any(
                type(value) is not str or re.fullmatch(r"[0-9]{1,32}", value) is None for value in mentions):
            raise QQDeliveryError("VALIDATION_ERROR", "mentions are invalid")
        parts = body["parts"]
        if type(parts) is not list or not 1 <= len(parts) <= 64:
            raise QQDeliveryError("VALIDATION_ERROR", "QQ parts are outside bounds")
        normalized = []
        with self.store.connect() as tx:
            tx.execute('BEGIN')
            source_output_id = body.get("source_output_id")
            if source_output_id is not None:
                if type(source_output_id) is not str or not source_output_id or len(source_output_id) > 200:
                    raise QQDeliveryError("VALIDATION_ERROR", "source_output_id is invalid")
                source_output = tx.execute(
                    "SELECT status FROM output_validations WHERE output_id=? AND owner_scope=?",
                    (source_output_id, principal.owner_scope),
                ).fetchone()
                if source_output is None or source_output["status"] not in {"VALIDATED", "POLISHED"}:
                    raise QQDeliveryError(
                        "POLICY_DENIED", "automatic reply requires an owner-scoped validated output"
                    )
            reply_to = body.get("reply_to")
            if reply_to is not None:
                if type(reply_to) is not str or re.fullmatch(r"[0-9]{1,32}", reply_to) is None:
                    raise QQDeliveryError("VALIDATION_ERROR", "reply_to is invalid")
                observed = tx.execute(
                    "SELECT owner_scope,payload_json FROM qq_inbox WHERE endpoint_id=? AND message_key=?",
                    (endpoint_id, reply_to),
                ).fetchall()
                matched = False
                for candidate in observed:
                    owner = str(candidate["owner_scope"])
                    if not (owner == principal.owner_scope or owner.startswith(principal.owner_scope + "/")):
                        continue
                    try:
                        raw = json.loads(candidate["payload_json"] or "{}")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
                    if str(raw.get("group_id") or "") == recipient_id:
                        matched = True; break
                if not matched:
                    raise QQDeliveryError("POLICY_DENIED", "reply target was not observed on this endpoint")
            for index, part in enumerate(parts):
                kind = part.get("kind") if type(part) is dict else None
                required_part = {"kind", "text"} if kind == "text" else {"kind", "artifact_id"}
                if (kind not in PART_FIELDS or not required_part <= set(part)
                        or not set(part) <= PART_FIELDS[kind]):
                    raise QQDeliveryError("VALIDATION_ERROR", "QQ part schema is not closed")
                if kind == "text":
                    text = part["text"]
                    if type(text) is not str or not 1 <= len(text) <= 200_000:
                        raise QQDeliveryError("VALIDATION_ERROR", "text part is invalid")
                    protected = {"kind": kind, "text": text,
                                 "mentions": list(mentions), "reply_to": reply_to}
                else:
                    artifact_id = part["artifact_id"]
                    row = tx.execute("SELECT blob_hash,status,owner_scope FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
                    if row is None or row["owner_scope"] != principal.owner_scope or row["status"] != "COMMITTED":
                        raise QQDeliveryError("POLICY_DENIED", "artifact is not an owner-scoped committed value")
                    protected = {"kind": kind, "artifact_id": artifact_id, "artifact_hash": row["blob_hash"]}
                    for key in PART_FIELDS[kind] - {"kind", "artifact_id"}:
                        protected[key] = part.get(key)
                _validate_artifact_content(tx, self.store.deployment_id, principal.owner_scope, protected)
                normalized.append({"part_id": f"part-{index:03d}", "protected": protected,
                                   "payload_hash": _hash(protected)})
        endpoint = self._endpoint(principal, endpoint_id, body["expected_endpoint_version"])
        canonical = {"endpoint_id": endpoint_id, "endpoint_version": endpoint["version"],
            "recipient": recipient, "reply_to": body.get("reply_to"), "mentions": mentions,
            "parts": [item["protected"] for item in normalized], "render_policy_version": "qq-render-v1"}
        return endpoint, recipient, recipient_id, tuple(normalized), _hash(canonical)

    def _authority(self, tx, principal, endpoint_id: str, endpoint_version: int,
                   recipient: dict[str, Any], payload_hash: str,
                   parts: tuple[dict[str, Any], ...], mentions: list[str], approval_id: str | None,
                   *, automatic_reply: bool, consume: bool):
        for item in parts:
            _validate_artifact_content(tx, self.store.deployment_id, principal.owner_scope, item['protected'])
        recipient_id = str(recipient.get("group_id") or recipient.get("user_id")); kind = recipient["kind"]
        grant = tx.execute("SELECT * FROM qq_recipient_grants WHERE owner_scope=? AND endpoint_id=? AND recipient_kind=? "
            "AND recipient_ref=? AND status='ACTIVE'", (principal.owner_scope, endpoint_id, kind, recipient_id)).fetchone()
        if grant is not None and (not grant["expires_at"] or grant["expires_at"] <= _now()):
            grant = None
        allowed_kinds = set(json.loads(grant["allowed_part_kinds_json"])) if grant is not None else set()
        part_kinds = {item["protected"]["kind"] for item in parts}
        total_bytes = sum(len(json.dumps(item["protected"], ensure_ascii=False).encode("utf-8")) for item in parts)
        if (grant is None or len(parts) > int(grant["max_parts"]) or total_bytes > int(grant["max_bytes"])
                or not part_kinds <= allowed_kinds or ("all" in mentions and not bool(grant["mentions_all_allowed"]))):
            raise QQDeliveryError("POLICY_DENIED", "active recipient grant is absent")
        if automatic_reply and not bool(grant["auto_reply_allowed"]):
            raise QQDeliveryError("POLICY_DENIED", "recipient grant does not permit automatic replies")
        if approval_id is None:
            if consume:
                raise QQDeliveryError("POLICY_DENIED", "fresh one-shot human consent is required")
            return grant["grant_id"], None, None, None
        approval = tx.execute("SELECT * FROM approvals WHERE approval_id=? AND owner_scope=?", (approval_id, principal.owner_scope)).fetchone()
        if approval is None or approval["status"] != "ACTIVE" or int(approval["version"]) != 0:
            raise QQDeliveryError("POLICY_DENIED", "human consent is absent, stale or already consumed")
        data = json.loads(approval["data_json"])
        recipient_hash = _hash({"kind": kind, "recipient_id": recipient_id})
        if (data.get("capability") != "risk.external_write.qq" or data.get("endpoint_id") != endpoint_id
                or data.get("endpoint_version") != endpoint_version
                or data.get("recipient_hash") != recipient_hash or data.get("payload_hash") != payload_hash
                or data.get("one_shot") is not True or data.get("harmless_text_only") is not True
                or data.get("supervisor_principal_id") != principal.principal_id
                or type(data.get("expires_at")) is not str or data["expires_at"] <= _now()):
            raise QQDeliveryError("POLICY_DENIED", "human consent identity does not match this delivery")
        lease_id, fence = data.get("lease_id"), data.get("fencing_token")
        lease = tx.execute("SELECT l.*,g.capability,g.status grant_status FROM resource_leases l JOIN resource_grants g "
            "ON g.grant_id=l.grant_id WHERE l.lease_id=? AND l.owner_scope=?", (lease_id, principal.owner_scope)).fetchone()
        if (lease is None or lease["status"] != "ACTIVE" or lease["grant_status"] != "ACTIVE"
                or lease["capability"] != "risk.external_write.qq" or int(lease["fencing_token"]) != fence
                or lease["expires_at"] <= _now()):
            raise QQDeliveryError("POLICY_DENIED", "active QQ resource lease/fence is absent")
        if consume:
            changed = tx.execute("UPDATE approvals SET status='CONSUMED',version=version+1 WHERE approval_id=? "
                "AND owner_scope=? AND status='ACTIVE' AND version=0", (approval_id, principal.owner_scope)).rowcount
            if changed != 1:
                raise QQDeliveryError("VERSION_CONFLICT", "human consent was consumed concurrently", 409)
        return grant["grant_id"], approval_id, lease_id, int(fence)

    @staticmethod
    def _redacted(recipient: dict[str, Any]) -> str:
        value = str(recipient.get("group_id") or recipient.get("user_id"))
        return f"{recipient['kind']}:***{value[-4:]}"

    def preview(self, principal, endpoint_id: str, idempotency_key: str, body: dict[str, Any]) -> dict[str, Any]:
        self._sender(principal)
        endpoint, recipient, _, parts, payload_hash = self._material(principal, endpoint_id, body, PREVIEW_FIELDS)
        request_hash=_hash(["API-235",endpoint_id,idempotency_key,body,payload_hash])
        storage_key = _idempotency_scope(principal, "API-235", endpoint_id, idempotency_key)
        preview_id="qq-preview-" + _hash([principal.owner_scope,endpoint_id,idempotency_key,payload_hash])[:40]
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            prior=tx.execute("SELECT request_hash,handle_id FROM idempotency WHERE principal_id=? AND key=?",
                             (principal.principal_id,storage_key)).fetchone()
            if prior is not None:
                if prior["request_hash"]!=request_hash: raise QQDeliveryError("IDEMPOTENCY_CONFLICT","key changed request",409)
                stored=tx.execute("SELECT result_json FROM operations WHERE handle_id=?",(prior["handle_id"],)).fetchone()
                tx.rollback();return json.loads(stored["result_json"])
            policy_ref, approval_ref, lease_id, fence = self._authority(
                tx, principal, endpoint_id, endpoint["version"], recipient, payload_hash, parts,
                body.get("mentions") or [],
                body.get("approval_id"), automatic_reply=False, consume=False)
            response={"kind":"qq_delivery_preview", "version":endpoint["version"],
            "preview_id":preview_id,
            "recipient_redacted":self._redacted(recipient), "part_count":len(parts), "payload_hash":payload_hash,
            "policy":{"allowed":True,"policy_ref":policy_ref,"resource_lease_id":lease_id,"fencing_token":fence},
            "approval":{"required":True,"approval_ref":approval_ref,"one_shot":True},
            "rate":{"allowed":True,"automatic_real_provider_calls":0}}
            now=_now();tx.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)",
                (preview_id,principal.owner_scope,"qq.delivery.preview","completed","",json.dumps(response,separators=(",",":")),None,None,now,now))
            tx.execute("INSERT INTO idempotency VALUES(?,?,?,?)",(principal.principal_id,storage_key,request_hash,preview_id));tx.commit()
        return response

    def accept(self, principal, endpoint_id: str, idempotency_key: str, body: dict[str, Any]) -> dict[str, Any]:
        self._sender(principal)
        endpoint, recipient, recipient_id, parts, payload_hash = self._material(principal, endpoint_id, body, ACCEPT_FIELDS)
        staged_parts: dict[int, tuple[str, str]] = {}
        blob_root = self.control.blob_root.resolve()
        for index, part in enumerate(parts):
            protected = part["protected"]
            if protected["kind"] == "text":
                continue
            blob_path = (blob_root / protected["artifact_hash"][:2] / protected["artifact_hash"]).resolve()
            if (not blob_path.is_relative_to(blob_root) or not blob_path.is_file()
                    or hashlib.sha256(blob_path.read_bytes()).hexdigest() != protected["artifact_hash"]):
                raise QQDeliveryError("POLICY_DENIED", "committed Artifact blob is unavailable or changed")
            staged_parts[index] = (str(blob_path), str(protected.get("display_name") or protected["artifact_id"]))
        now = _now(); request_hash = _hash(["API-236", endpoint_id, idempotency_key, body, payload_hash])
        storage_key = _idempotency_scope(principal, "API-236", endpoint_id, idempotency_key)
        delivery_id = "qq-delivery-" + _hash([principal.owner_scope, endpoint_id, idempotency_key])[:40]
        handle_id = "qq-handle-" + _hash([delivery_id, "accept"])[:40]
        response = {"kind":"qq_delivery_handle","version":1,"delivery_id":delivery_id,"handle_id":handle_id,
            "status_url":f"/api/qq/{endpoint_id}/deliveries/{delivery_id}","accepted_at":now,"state":"QUEUED"}
        combined_group_message = (recipient["kind"] == "group" and len(parts) > 1
            and {item["protected"]["kind"] for item in parts} <= {"text", "image"}
            and {item["protected"]["kind"] for item in parts} == {"text", "image"})
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            prior = tx.execute("SELECT request_hash,handle_id FROM idempotency WHERE principal_id=? AND key=?",
                               (principal.principal_id, storage_key)).fetchone()
            if prior is not None:
                if prior["request_hash"] != request_hash: raise QQDeliveryError("IDEMPOTENCY_CONFLICT", "key changed request", 409)
                stored = tx.execute("SELECT result_json FROM operations WHERE handle_id=?", (prior["handle_id"],)).fetchone()
                tx.rollback(); return json.loads(stored["result_json"])
            policy_ref, approval_ref, lease_id, fence = self._authority(
                tx, principal, endpoint_id, endpoint["version"], recipient, payload_hash, parts,
                body.get("mentions") or [],
                body.get("approval_id"), automatic_reply=body.get("source_output_id") is not None,
                consume=True)
            consent = json.loads(tx.execute(
                "SELECT data_json FROM approvals WHERE approval_id=? AND owner_scope=?",
                (approval_ref, principal.owner_scope)).fetchone()["data_json"])
            tx.execute("INSERT INTO qq_deliveries(delivery_id,owner_scope,endpoint_id,version,source_kind,source_ref,idempotency_key,payload_hash,recipient_kind,recipient_ref,reply_to_ref,status,policy_decision_ref,approval_ref,part_count,created_at,updated_at,terminal_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (delivery_id,principal.owner_scope,endpoint_id,1,
                 "agent_output" if body.get("source_output_id") is not None else "operator_compose",
                 body.get("source_output_id"),
                 idempotency_key,payload_hash,recipient["kind"],recipient_id,body.get("reply_to"),"QUEUED",
                 policy_ref,approval_ref,len(parts),now,now,None,handle_id,None))
            for index, part in enumerate(parts):
                part_id=f"{delivery_id}:part:{index}"; protected=part["protected"]
                tx.execute("INSERT INTO qq_delivery_parts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (part_id,delivery_id,index,protected["kind"],json.dumps(protected,ensure_ascii=False),part["payload_hash"],
                     None,"QUEUED",None,None,now,now))
                if index in staged_parts:
                    provider_safe_ref, display_name = staged_parts[index]
                    stage_id = "qq-stage-" + _hash([delivery_id, part_id, protected["artifact_id"],
                                                     protected["artifact_hash"]])[:40]
                    tx.execute(
                        "INSERT INTO qq_delivery_staging(stage_id,owner_scope,delivery_id,part_id,artifact_id,"
                        "provider_safe_ref,content_hash,status,expires_at,created_at,updated_at,display_name) "
                        "VALUES(?,?,?,?,?,?,?,'READY',?,?,?,?)",
                        (stage_id, principal.owner_scope, delivery_id, part_id, protected["artifact_id"],
                         provider_safe_ref, protected["artifact_hash"], consent["expires_at"], now, now,
                         display_name))
                    tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,"
                        "event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (str(uuid.uuid4()), principal.owner_scope, delivery_id, part_id, None,
                         "delivery.staging.ready", json.dumps({"stage_id": stage_id,
                         "artifact_id": protected["artifact_id"], "content_hash": protected["artifact_hash"],
                         "display_name": display_name, "status": "READY"}, separators=(",", ":")),
                         now, handle_id, None))
                if combined_group_message and index != 0:
                    continue
                attempt_id=f"{delivery_id}:attempt:{index}:1"
                business_key=f"{delivery_id}:combined" if combined_group_message else f"{delivery_id}:{index}"
                request_part_hash=_hash([payload_hash,"combined" if combined_group_message else index,
                                         lease_id,fence,endpoint["version"]])
                provider_action="send_group_msg" if combined_group_message else f"send_{protected['kind']}"
                tx.execute("INSERT INTO qq_delivery_attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (attempt_id,principal.owner_scope,endpoint_id,delivery_id,part_id,1,business_key,
                     provider_action,request_part_hash,"INTENT",now,None,None,None,"after_condition"))
                tx.execute("INSERT INTO qq_outbox(outbox_id,owner_scope,endpoint_id,delivery_id,part_id,attempt_no,status,available_at,lease_id,fencing_token,claimed_at,dispatched_at,completed_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"outbox-{uuid.uuid4().hex}",principal.owner_scope,endpoint_id,delivery_id,part_id,1,"READY",now,
                     lease_id,fence,None,None,None,now))
                tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,"
                    "event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()),principal.owner_scope,delivery_id,part_id,attempt_id,
                     "delivery.attempt.intent",json.dumps({"attempt_no":1,"business_key":business_key,
                     "provider_action":provider_action,"request_hash":request_part_hash,
                     "status":"INTENT","retry_class":"after_condition"},separators=(",",":")),
                     now,handle_id,None))
            tx.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)",
                (handle_id,principal.owner_scope,"qq.delivery.accept","accepted",response["status_url"],
                 json.dumps(response,separators=(",",":")),None,None,now,now))
            tx.execute("INSERT INTO idempotency VALUES(?,?,?,?)",(principal.principal_id,storage_key,request_hash,handle_id))
            tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (str(uuid.uuid4()),principal.owner_scope,delivery_id,None,None,"delivery.queued",
                 json.dumps({"part_count":len(parts),"policy_ref":policy_ref,"approval_ref":approval_ref,
                     "resource_lease_id":lease_id,"fencing_token":fence},separators=(",",":")),now,handle_id,None))
            tx.commit()
        return response

    def accept_native(self, principal, authorization, parts, *, project=None):
        """Accept native material into the same durable effect owner as API output."""
        from .qq_native_delivery import NativeQQAuthorization, QQMaterializedPart
        if type(authorization) is not NativeQQAuthorization or not authorization.authorized(principal, 'dispatch'):
            raise QQDeliveryError('FORBIDDEN','native QQ owner authority is absent',403)
        if not parts or any(type(part) is not QQMaterializedPart for part in parts):
            raise QQDeliveryError('VALIDATION_ERROR','native QQ material is not typed')
        endpoint=authorization.endpoint(principal,authorization.endpoint_id)
        payload_hash=_hash([part.payload_json for part in parts])
        identity=authorization.policy_ref
        delivery_id='qq-delivery-'+_hash([principal.owner_scope,identity])[:40]
        now=_now()
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            source={'owner_scope':principal.owner_scope,'policy_decision_ref':identity,
                'source_ref':authorization.handle_id,'endpoint_id':authorization.endpoint_id,
                'recipient_kind':authorization.recipient_kind,'recipient_ref':authorization.recipient_ref,'approval_ref':None,
                'authorization_source':'native_conversation'}
            authorization.validate(tx,principal,source)
            prior=tx.execute('SELECT payload_hash FROM qq_deliveries WHERE delivery_id=?',(delivery_id,)).fetchone()
            if prior is not None:
                if prior['payload_hash']!=payload_hash:
                    raise QQDeliveryError('IDEMPOTENCY_CONFLICT','native material changed for the same emission',409)
                tx.rollback()
                return delivery_id
            tx.execute('INSERT INTO qq_deliveries(delivery_id,owner_scope,endpoint_id,version,source_kind,source_ref,idempotency_key,payload_hash,recipient_kind,recipient_ref,reply_to_ref,status,policy_decision_ref,approval_ref,part_count,created_at,updated_at,terminal_at,correlation_id,causation_id,authorization_source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (delivery_id,principal.owner_scope,authorization.endpoint_id,1,'agent_output',
                 authorization.handle_id,identity,payload_hash,authorization.recipient_kind,authorization.recipient_ref,None,
                 'QUEUED',identity,None,len(parts),now,now,None,authorization.handle_id,None,'native_conversation'))
            for index,part in enumerate(parts):
                payload=json.loads(part.payload_json)
                authorization.validate_material(payload)
                payload['visible_text']=part.visible_text
                payload['artifact_ids']=list(part.artifact_ids)
                _validate_artifact_content(tx,self.store.deployment_id,principal.owner_scope,payload)
                part_id=f'{delivery_id}:part:{index}'
                attempt_id=f'{delivery_id}:attempt:{index}:1'
                business_key=f'{delivery_id}:{index}'
                request_hash=_hash([payload_hash,index,identity,endpoint['version']])
                action=('send_native_message' if payload['kind']=='native_message'
                        else 'native_' + payload['action'] if payload['kind']=='native_action' else 'upload_native_file')
                tx.execute('INSERT INTO qq_delivery_parts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    (part_id,delivery_id,index,part.logical_kind,json.dumps(payload,ensure_ascii=False),
                     _hash(payload),None,'QUEUED',None,None,now,now))
                tx.execute('INSERT INTO qq_delivery_attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (attempt_id,principal.owner_scope,authorization.endpoint_id,delivery_id,part_id,1,
                     business_key,action,request_hash,'INTENT',now,None,None,None,'never'))
                tx.execute('INSERT INTO qq_outbox(outbox_id,owner_scope,endpoint_id,delivery_id,part_id,attempt_no,status,available_at,lease_id,fencing_token,claimed_at,dispatched_at,completed_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    ('outbox-'+uuid.uuid4().hex,principal.owner_scope,authorization.endpoint_id,
                     delivery_id,part_id,1,'READY',now,None,1,None,None,None,now))
                tx.execute('INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (str(uuid.uuid4()),principal.owner_scope,delivery_id,part_id,attempt_id,
                     'delivery.attempt.intent',json.dumps({'source':'native_conversation','request_hash':request_hash,
                     'emission_id':authorization.emission_id,'policy_ref':identity}),now,authorization.handle_id,None))
            if project is not None:
                project(tx,delivery_id)
            tx.commit()
        return delivery_id

    def _view(self, principal, endpoint_id: str, delivery_id: str) -> dict[str, Any]:
        with self.store.connect() as tx:
            row=tx.execute("SELECT * FROM qq_deliveries WHERE delivery_id=? AND endpoint_id=? AND owner_scope=?",
                           (delivery_id,endpoint_id,principal.owner_scope)).fetchone()
            if row is None: raise QQDeliveryError("NOT_FOUND","QQ delivery was not found",404)
            parts=tx.execute("SELECT part_id,part_index,kind,status,external_message_id,external_file_id FROM qq_delivery_parts WHERE delivery_id=? ORDER BY part_index",(delivery_id,)).fetchall()
            attempts=tx.execute("SELECT status,retry_class FROM qq_delivery_attempts WHERE delivery_id=? "
                                "ORDER BY part_id",(delivery_id,)).fetchall()
            evidence=tx.execute("SELECT a.part_id,r.outcome,json_extract(r.public_json,'$.provider_action') "
                "provider_action,r.external_message_id,r.external_file_id,r.raw_response_hash,r.observed_at "
                "FROM qq_delivery_receipts r JOIN qq_delivery_attempts a ON a.attempt_id=r.attempt_id "
                "WHERE a.delivery_id=? ORDER BY r.observed_at",(delivery_id,)).fetchall()
        receipt_by_part={item["part_id"]:{"outcome":item["outcome"],"provider_action":item["provider_action"],
            "external_message_id":item["external_message_id"],"external_file_id":item["external_file_id"],
            "raw_response_hash":item["raw_response_hash"],"observed_at":item["observed_at"]} for item in evidence}
        unknown=any(item["status"]=="UNKNOWN" for item in attempts)
        return {"kind":"qq_delivery","version":int(row["version"]),"delivery_id":delivery_id,"status":row["status"],
            "endpoint_id":endpoint_id,"recipient_redacted":self._redacted({"kind":row["recipient_kind"],
                "group_id":row["recipient_ref"] if row["recipient_kind"]=="group" else None,
                "user_id":row["recipient_ref"] if row["recipient_kind"]=="private" else None}),
            "part_count":int(row["part_count"]),"parts":[{"part_id":p["part_id"],"index":p["part_index"],
                "kind":p["kind"],"status":p["status"],"external_message_id":p["external_message_id"],
                "external_file_id":p["external_file_id"],"receipt":receipt_by_part.get(p["part_id"])} for p in parts],"created_at":row["created_at"],
            "updated_at":row["updated_at"],"terminal_at":row["terminal_at"],"policy_ref":row["policy_decision_ref"],
            "approval_ref":row["approval_ref"],"recovery":{"unknown":unknown,"blind_resend":False,
                "allowed":["query_receipt","mark_reconciled"] if unknown else []}}

    def get(self, principal, endpoint_id: str, delivery_id: str) -> dict[str, Any]:
        return self._view(principal,endpoint_id,delivery_id)

    def list(self, principal, endpoint_id: str, cursor: str | None, limit: int,
             status: str | None, recipient_kind: str | None) -> dict[str, Any]:
        if type(limit) is not int or not 1<=limit<=200 or recipient_kind not in {None,"group","private"}:
            raise QQDeliveryError("VALIDATION_ERROR","delivery page filter is invalid")
        try: offset=int(cursor or 0)
        except (TypeError,ValueError): raise QQDeliveryError("VALIDATION_ERROR","cursor is invalid") from None
        if offset<0: raise QQDeliveryError("VALIDATION_ERROR","cursor is invalid")
        clauses=["owner_scope=?","endpoint_id=?"];params=[principal.owner_scope,endpoint_id]
        if status is not None: clauses.append("status=?");params.append(status)
        if recipient_kind is not None: clauses.append("recipient_kind=?");params.append(recipient_kind)
        with self.store.connect() as tx:
            ids=tx.execute("SELECT delivery_id FROM qq_deliveries WHERE "+" AND ".join(clauses)+
                " ORDER BY created_at,delivery_id LIMIT ? OFFSET ?",(*params,limit+1,offset)).fetchall()
        items=[]
        for row in ids[:limit]:
            item=self._view(principal,endpoint_id,row["delivery_id"]);item.pop("kind",None);items.append(item)
        return {"kind":"qq_delivery_page","version":1,"items":items,
                "next_cursor":str(offset+limit) if len(ids)>limit else None}

    def cancel(self, principal, endpoint_id: str, delivery_id: str, idempotency_key: str,
               body: dict[str, Any]) -> dict[str, Any]:
        self._sender(principal); _exact(body,CANCEL_FIELDS,"cancel delivery")
        if ({"expected_version","command_id"}-set(body) or type(body["expected_version"]) is not int
                or type(body["command_id"]) is not str or not 8<=len(body["command_id"])<=200):
            raise QQDeliveryError("VALIDATION_ERROR","cancel identity is incomplete")
        request_hash=_hash(["API-239",endpoint_id,delivery_id,idempotency_key,body])
        storage_key = _idempotency_scope(principal, "API-239", endpoint_id, idempotency_key)
        response={"kind":"qq_delivery_handle","version":body["expected_version"]+1,"delivery_id":delivery_id,
            "handle_id":body["command_id"],"status_url":f"/api/qq/{endpoint_id}/deliveries/{delivery_id}","state":"CANCEL_REQUESTED"}
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            prior=tx.execute("SELECT request_hash,handle_id FROM idempotency WHERE principal_id=? AND key=?",
                             (principal.principal_id,storage_key)).fetchone()
            if prior is not None:
                if prior["request_hash"]!=request_hash: raise QQDeliveryError("IDEMPOTENCY_CONFLICT","key changed request",409)
                stored=tx.execute("SELECT result_json FROM operations WHERE handle_id=?",(prior["handle_id"],)).fetchone()
                tx.rollback();return json.loads(stored["result_json"])
            row=tx.execute("SELECT * FROM qq_deliveries WHERE delivery_id=? AND endpoint_id=? AND owner_scope=?",
                           (delivery_id,endpoint_id,principal.owner_scope)).fetchone()
            if row is None: raise QQDeliveryError("NOT_FOUND","QQ delivery was not found",404)
            if int(row["version"])!=body["expected_version"]: raise QQDeliveryError("VERSION_CONFLICT","delivery version changed",409)
            now=_now()
            cancellable=tx.execute(
                "SELECT p.part_id,o.outbox_id FROM qq_delivery_parts p JOIN qq_outbox o ON o.part_id=p.part_id "
                "JOIN qq_delivery_attempts h ON h.part_id=p.part_id AND h.attempt_no=o.attempt_no "
                "WHERE p.delivery_id=? AND o.status IN ('READY','CLAIMED') AND o.dispatched_at IS NULL "
                "AND h.status='INTENT'",(delivery_id,)).fetchall()
            cancelled=[]
            for item in cancellable:
                tx.execute("UPDATE qq_outbox SET status='CANCELLED',completed_at=? WHERE outbox_id=? AND status IN ('READY','CLAIMED')",
                           (now,item["outbox_id"]))
                tx.execute("UPDATE operations SET status='cancelled',updated_at=? WHERE kind LIKE "
                           "'qq.supervised.%' AND status='claimed' AND result_json LIKE ?",
                           (now,f'%\"outbox_id\":\"{item["outbox_id"]}\"%'))
                tx.execute("UPDATE qq_delivery_parts SET status='CANCELLED',updated_at=? WHERE part_id=?",
                           (now,item["part_id"]))
                cancelled.append(item["part_id"])
            if cancelled:
                bundled = tx.execute(
                    "SELECT 1 FROM qq_delivery_attempts WHERE delivery_id=? AND provider_action='send_group_msg'",
                    (delivery_id,)).fetchone()
                if bundled is not None:
                    tx.execute("UPDATE qq_delivery_parts SET status='CANCELLED',updated_at=? "
                               "WHERE delivery_id=? AND status='QUEUED'", (now, delivery_id))
                    cancelled = [item[0] for item in tx.execute(
                        "SELECT part_id FROM qq_delivery_parts WHERE delivery_id=?", (delivery_id,)).fetchall()]
            part_states={item[0] for item in tx.execute(
                "SELECT status FROM qq_delivery_parts WHERE delivery_id=?",(delivery_id,)).fetchall()}
            if part_states == {"CANCELLED"}: aggregate="CANCELLED"
            elif "UNKNOWN" in part_states: aggregate="UNKNOWN"
            elif "APPLIED" in part_states or "CANCELLED" in part_states: aggregate="PARTIALLY_APPLIED"
            else: aggregate=row["status"]
            terminal=now if aggregate in {"CANCELLED","DELIVERED","FAILED"} else row["terminal_at"]
            tx.execute("UPDATE qq_deliveries SET status=?,version=version+1,updated_at=?,terminal_at=? WHERE delivery_id=?",
                       (aggregate,now,terminal,delivery_id))
            tx.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)",(body["command_id"],principal.owner_scope,
                "qq.delivery.cancel","accepted",response["status_url"],json.dumps(response,separators=(",",":")),None,None,now,now))
            tx.execute("INSERT INTO idempotency VALUES(?,?,?,?)",(principal.principal_id,storage_key,request_hash,body["command_id"]))
            tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (str(uuid.uuid4()),principal.owner_scope,delivery_id,None,None,"delivery.cancel_requested",
                 json.dumps({"cancelled_part_count":len(cancelled),"preserved_part_count":int(row["part_count"])-len(cancelled)},separators=(",",":")),
                 now,body["command_id"],None));tx.commit()
        return response

    def recover(self, principal, endpoint_id: str, delivery_id: str, idempotency_key: str,
                body: dict[str, Any]) -> dict[str, Any]:
        self._operator(principal); _exact(body,RECOVER_FIELDS,"recover delivery")
        endpoint = self._endpoint(principal, endpoint_id)
        if ({"expected_version","command_id","strategy"}-set(body) or type(body["expected_version"]) is not int
                or type(body["command_id"]) is not str or not 8<=len(body["command_id"])<=200
                or body["strategy"] not in {"query_receipt","mark_reconciled","retry_confirmed_not_applied"}):
            raise QQDeliveryError("VALIDATION_ERROR","recovery identity is invalid")
        request_hash=_hash(["API-240",endpoint_id,delivery_id,idempotency_key,body])
        storage_key = _idempotency_scope(principal, "API-240", endpoint_id, idempotency_key)
        response={"kind":"qq_delivery_handle","version":body["expected_version"]+1,"delivery_id":delivery_id,
            "handle_id":body["command_id"],"status_url":f"/api/qq/{endpoint_id}/deliveries/{delivery_id}","state":"RECOVERING"}
        with self.store._write_lock,self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            prior=tx.execute("SELECT request_hash,handle_id FROM idempotency WHERE principal_id=? AND key=?",
                             (principal.principal_id,storage_key)).fetchone()
            if prior is not None:
                if prior["request_hash"]!=request_hash: raise QQDeliveryError("IDEMPOTENCY_CONFLICT","key changed request",409)
                stored=tx.execute("SELECT result_json FROM operations WHERE handle_id=?",(prior["handle_id"],)).fetchone()
                tx.rollback();return json.loads(stored["result_json"])
            row=tx.execute("SELECT * FROM qq_deliveries WHERE delivery_id=? AND endpoint_id=? AND owner_scope=?",(delivery_id,endpoint_id,principal.owner_scope)).fetchone()
            if row is None: raise QQDeliveryError("NOT_FOUND","QQ delivery was not found",404)
            if int(row["version"])!=body["expected_version"]: raise QQDeliveryError("VERSION_CONFLICT","delivery version changed",409)
            latest=tx.execute("SELECT * FROM qq_delivery_attempts WHERE delivery_id=? ORDER BY part_id",
                              (delivery_id,)).fetchall()
            if not latest:
                raise QQDeliveryError("OUTCOME_UNKNOWN","delivery has no authoritative attempts",409)
            now=_now(); changed_parts=0
            if body["strategy"]=="query_receipt":
                if not any(item["status"] in {"DISPATCHED","UNKNOWN"} for item in latest):
                    raise QQDeliveryError("OUTCOME_UNKNOWN","no part requires provider receipt query",409)
                configuration=endpoint["data"].get("configuration") or {}
                exact_query_supported=(type(configuration.get("query_delivery_action")) is str
                    and bool(configuration["query_delivery_action"]))
                for item in latest:
                    if item["status"] not in {"DISPATCHED","UNKNOWN"}:
                        continue
                    if tx.execute("SELECT 1 FROM qq_delivery_receipts WHERE attempt_id=? AND outcome!='unknown'",(item["attempt_id"],)).fetchone():
                        continue
                    target_hash=_hash([row["recipient_kind"],row["recipient_ref"]])
                    fence=tx.execute("SELECT * FROM qq_delivery_transport_fences WHERE attempt_id=? AND attempt_no=?",
                        (item["attempt_id"],item["attempt_no"])).fetchone()
                    if fence is None:
                        dispatch_fence_id="qq-dispatch-fence-"+_hash([item["attempt_id"],int(item["attempt_no"]),item["business_key"],item["request_hash"],"legacy-unknown"])[:32]
                        prior_outbox=tx.execute("SELECT fencing_token FROM qq_outbox WHERE part_id=? AND attempt_no=?",
                            (item["part_id"],item["attempt_no"])).fetchone()
                        if prior_outbox is None:
                            raise QQDeliveryError("OUTCOME_UNKNOWN","exact QQ transport identity is absent",409)
                        tx.execute("INSERT INTO qq_delivery_transport_fences VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (item["attempt_id"],int(item["attempt_no"]),principal.owner_scope,endpoint_id,delivery_id,item["part_id"],item["business_key"],item["request_hash"],dispatch_fence_id,body["command_id"],int(prior_outbox["fencing_token"]),target_hash,item["provider_action"],"UNKNOWN",None,None,None,now,now))
                    else:
                        dispatch_fence_id=fence["dispatch_fence_id"]
                        if (fence["owner_scope"]!=principal.owner_scope or fence["endpoint_id"]!=endpoint_id
                                or fence["delivery_id"]!=delivery_id or fence["part_id"]!=item["part_id"]
                                or fence["business_key"]!=item["business_key"] or fence["request_hash"]!=item["request_hash"]
                                or fence["target_hash"]!=target_hash):
                            raise QQDeliveryError("OUTCOME_UNKNOWN","QQ transport fence identity is ambiguous",409)
                    reconciliation_id="qq-reconcile-"+_hash([item["attempt_id"],int(item["attempt_no"]),item["business_key"],item["request_hash"]])[:36]
                    job_status="PENDING" if exact_query_supported else "MANUAL_REVIEW"
                    inserted=tx.execute("INSERT INTO qq_delivery_reconciliation_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(attempt_id,attempt_no) DO NOTHING",
                        (reconciliation_id,principal.owner_scope,endpoint_id,delivery_id,item["part_id"],item["attempt_id"],int(item["attempt_no"]),item["business_key"],item["request_hash"],dispatch_fence_id,target_hash,job_status,endpoint["version"] if exact_query_supported else None,None,0,None,0,now,"exact_query_unsupported" if not exact_query_supported else None,now,now)).rowcount
                    changed_parts+=inserted
                    if not inserted:
                        changed_parts+=tx.execute(
                            "UPDATE qq_delivery_reconciliation_jobs SET status=?,query_capability_version=?,"
                            "claim_id=NULL,claim_expires_at=NULL,available_at=?,last_error=?,updated_at=? "
                            "WHERE attempt_id=? AND attempt_no=? AND status IN ('UNKNOWN','MANUAL_REVIEW') "
                            "AND business_key=? AND request_hash=?",
                            (job_status,endpoint['version'] if exact_query_supported else None,now,
                             None if exact_query_supported else 'exact_query_unsupported',now,
                             item['attempt_id'],item['attempt_no'],item['business_key'],item['request_hash'])).rowcount
                    tx.execute("UPDATE qq_delivery_attempts SET status='UNKNOWN',observed_at=COALESCE(observed_at,?),retry_class='unknown_side_effect' WHERE attempt_id=? AND attempt_no=? AND status IN ('DISPATCHED','UNKNOWN')",
                        (now,item["attempt_id"],item["attempt_no"]))
                    tx.execute("UPDATE qq_delivery_parts SET status='UNKNOWN',updated_at=? WHERE part_id=?",(now,item["part_id"]))
            elif body["strategy"]=="mark_reconciled":
                evidence=tx.execute(
                    "SELECT e.* FROM qq_delivery_events e WHERE e.delivery_id=? "
                    "AND e.event_type='delivery.reconciliation.evidence' AND NOT EXISTS(SELECT 1 "
                    "FROM qq_delivery_events c WHERE c.delivery_id=e.delivery_id "
                    "AND c.event_type='delivery.reconciliation.consumed' AND c.causation_id=e.event_id) "
                    "ORDER BY e.seq",
                    (delivery_id,)).fetchall()
                if not evidence:
                    approval=tx.execute("SELECT * FROM approvals WHERE approval_id=? AND owner_scope=?",
                                        (body["command_id"],principal.owner_scope)).fetchone()
                    fact=json.loads(approval["data_json"]) if approval is not None else {}
                    attempt=next((item for item in latest if item["attempt_id"]==fact.get("attempt_id")),None)
                    if (approval is None or approval["status"]!="ACTIVE" or int(approval["version"])!=0
                            or fact.get("capability")!="risk.external_write.qq.reconcile"
                            or fact.get("delivery_id")!=delivery_id or fact.get("endpoint_id")!=endpoint_id
                            or fact.get("supervisor_principal_id")!=principal.principal_id
                            or fact.get("outcome") not in {"applied","confirmed_not_applied"}
                            or type(fact.get("proof_hash")) is not str or len(fact["proof_hash"])!=64
                            or attempt is None or attempt["status"]!="UNKNOWN"
                            or int(attempt["attempt_no"])!=int(fact.get("attempt_no",-1))
                            or fact.get("request_hash")!=attempt["request_hash"]
                            or fact.get("expires_at","")<=now):
                        raise QQDeliveryError("OUTCOME_UNKNOWN","authoritative reconciliation evidence is absent",409)
                    changed=tx.execute("UPDATE approvals SET status='CONSUMED',version=version+1 "
                        "WHERE approval_id=? AND owner_scope=? AND status='ACTIVE' AND version=0",
                        (body["command_id"],principal.owner_scope)).rowcount
                    if changed!=1: raise QQDeliveryError("VERSION_CONFLICT","reconciliation consent changed",409)
                    evidence_id=str(uuid.uuid4())
                    tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,"
                        "event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (evidence_id,principal.owner_scope,delivery_id,attempt["part_id"],attempt["attempt_id"],
                         "delivery.reconciliation.evidence",json.dumps({"outcome":fact["outcome"],
                         "attempt_no":int(attempt["attempt_no"]),"request_hash":attempt["request_hash"],
                         "provider_action":attempt["provider_action"],"raw_response_hash":fact["proof_hash"].lower(),
                         "observed_at":now,"external_message_id":fact.get("external_message_id"),
                         "external_file_id":fact.get("external_file_id"),"source":"human_reconciliation"},
                         separators=(",",":")),now,body["command_id"],body["command_id"]))
                    evidence=tx.execute("SELECT * FROM qq_delivery_events WHERE event_id=?",(evidence_id,)).fetchall()
                if not evidence:
                    raise QQDeliveryError("OUTCOME_UNKNOWN","authoritative reconciliation evidence is absent",409)
                for item in evidence:
                    fact=json.loads(item["public_json"])
                    state={"applied":"APPLIED","confirmed_not_applied":"CONFIRMED_NOT_APPLIED",
                           "unknown":"UNKNOWN"}[fact["outcome"]]
                    retry_class="safe" if state=="CONFIRMED_NOT_APPLIED" else "never" if state=="APPLIED" else "unknown_side_effect"
                    tx.execute("UPDATE qq_delivery_attempts SET status=?,observed_at=?,retry_class=? WHERE attempt_id=?",
                               (state,fact["observed_at"],retry_class,item["attempt_id"]))
                    tx.execute("UPDATE qq_delivery_parts SET status=?,external_message_id=?,external_file_id=?,updated_at=? WHERE part_id=?",
                               (state,fact.get("external_message_id"),fact.get("external_file_id"),now,item["part_id"]))
                    if fact.get("provider_action") == "send_group_msg":
                        tx.execute("UPDATE qq_delivery_parts SET status=?,external_message_id=?,"
                                   "external_file_id=?,updated_at=? WHERE delivery_id=?",
                                   (state,fact.get("external_message_id"),fact.get("external_file_id"),
                                    now,delivery_id))
                    tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,"
                        "event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (str(uuid.uuid4()),principal.owner_scope,delivery_id,item["part_id"],item["attempt_id"],
                         "delivery.reconciliation.consumed",json.dumps({"evidence_event_id":item["event_id"]},
                         separators=(",",":")),now,body["command_id"],item["event_id"]))
                    changed_parts+=1
            else:
                retryable=[item for item in latest if item["status"]=="CONFIRMED_NOT_APPLIED"
                           and item["retry_class"] in {"safe","after_condition"}]
                if not retryable or any(item["status"]=="UNKNOWN" for item in latest):
                    raise QQDeliveryError("OUTCOME_UNKNOWN","retry requires authoritative confirmed-not-applied effects",409)
                approval=tx.execute("SELECT * FROM approvals WHERE approval_id=? AND owner_scope=?",
                                    (row["approval_ref"],principal.owner_scope)).fetchone()
                approval_data=json.loads(approval["data_json"]) if approval is not None else {}
                if (approval is None or approval["status"]!="CONSUMED" or int(approval["version"])!=1
                        or approval_data.get("endpoint_id")!=endpoint_id
                        or approval_data.get("endpoint_version")!=endpoint["version"]
                        or approval_data.get("payload_hash")!=row["payload_hash"]
                        or approval_data.get("expires_at","")<=now):
                    raise QQDeliveryError("POLICY_DENIED","retry supervision authority is stale")
                for item in retryable:
                    receipt=tx.execute("SELECT outcome,public_json FROM qq_delivery_receipts WHERE attempt_id=?",(item["attempt_id"],)).fetchone()
                    fence=tx.execute("SELECT * FROM qq_delivery_transport_fences WHERE attempt_id=? AND attempt_no=?",(item["attempt_id"],item["attempt_no"])).fetchone()
                    evidence=tx.execute("SELECT public_json FROM qq_delivery_events WHERE attempt_id=? AND event_type='delivery.reconciliation.evidence' ORDER BY seq DESC LIMIT 1",(item["attempt_id"],)).fetchone()
                    evidence_fact=json.loads(evidence["public_json"]) if evidence is not None else {}
                    authoritative=((receipt is not None and receipt["outcome"]=="confirmed_not_applied")
                        or (fence is not None and fence["state"]=="CONFIRMED_NOT_APPLIED"
                            and fence["request_hash"]==item["request_hash"] and fence["business_key"]==item["business_key"]
                            and type(fence["proof_hash"]) is str and len(fence["proof_hash"])==64)
                        or (evidence_fact.get("outcome")=="confirmed_not_applied"
                            and evidence_fact.get("request_hash")==item["request_hash"]
                            and int(evidence_fact.get("attempt_no",-1))==int(item["attempt_no"])
                            and type(evidence_fact.get("raw_response_hash")) is str
                            and len(evidence_fact["raw_response_hash"])==64))
                    if not authoritative:
                        raise QQDeliveryError("OUTCOME_UNKNOWN","retry lacks an authoritative confirmed-not-applied fence",409)
                    attempt_no=int(item["attempt_no"])+1
                    if attempt_no>3:
                        raise QQDeliveryError("OUTCOME_UNKNOWN","bounded QQ retry budget is exhausted",409)
                    attempt_id=item["attempt_id"]
                    prior_outbox=tx.execute("SELECT lease_id,fencing_token FROM qq_outbox WHERE part_id=? ORDER BY attempt_no DESC LIMIT 1",
                                            (item["part_id"],)).fetchone()
                    lease=tx.execute("SELECT l.*,g.status grant_status,g.capability FROM resource_leases l "
                        "JOIN resource_grants g ON g.grant_id=l.grant_id WHERE l.lease_id=? AND l.owner_scope=?",
                        (prior_outbox["lease_id"],principal.owner_scope)).fetchone()
                    if (lease is None or lease["status"]!="ACTIVE" or lease["grant_status"]!="ACTIVE"
                            or lease["capability"]!="risk.external_write.qq"
                            or int(lease["fencing_token"])!=int(prior_outbox["fencing_token"])
                            or lease["expires_at"]<=now):
                        raise QQDeliveryError("POLICY_DENIED","retry resource lease or fence is stale")
                    receipt=tx.execute("SELECT * FROM qq_delivery_receipts WHERE attempt_id=?",
                                       (attempt_id,)).fetchone()
                    if receipt is not None:
                        tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,"
                            "event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (str(uuid.uuid4()),principal.owner_scope,delivery_id,item["part_id"],attempt_id,
                             "delivery.receipt.archived",json.dumps(dict(receipt),separators=(",",":")),now,
                             body["command_id"],receipt["receipt_id"]))
                        tx.execute("DELETE FROM qq_delivery_receipts WHERE attempt_id=?",(attempt_id,))
                    changed=tx.execute("UPDATE qq_delivery_attempts SET attempt_no=?,status='INTENT',intent_at=?,"
                        "dispatched_at=NULL,observed_at=NULL,error_code=NULL,retry_class='after_condition' "
                        "WHERE attempt_id=? AND attempt_no=? AND status='CONFIRMED_NOT_APPLIED'",
                        (attempt_no,now,attempt_id,attempt_no-1)).rowcount
                    if changed!=1:
                        raise QQDeliveryError("VERSION_CONFLICT","QQ retry was scheduled concurrently",409)
                    tx.execute("INSERT INTO qq_outbox(outbox_id,owner_scope,endpoint_id,delivery_id,part_id,attempt_no,status,available_at,lease_id,fencing_token,claimed_at,dispatched_at,completed_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f"outbox-{uuid.uuid4().hex}",principal.owner_scope,endpoint_id,delivery_id,item["part_id"],
                         attempt_no,"READY",now,prior_outbox["lease_id"],prior_outbox["fencing_token"],None,None,None,now))
                    tx.execute("UPDATE qq_delivery_parts SET status='QUEUED',updated_at=? WHERE part_id=?",
                               (now,item["part_id"]))
                    if item["provider_action"] == "send_group_msg":
                        tx.execute("UPDATE qq_delivery_parts SET status='QUEUED',updated_at=? WHERE delivery_id=?",
                                   (now,delivery_id))
                    tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,"
                        "event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (str(uuid.uuid4()),principal.owner_scope,delivery_id,item["part_id"],attempt_id,
                         "delivery.attempt.intent",json.dumps({"attempt_no":attempt_no,
                         "business_key":item["business_key"],"provider_action":item["provider_action"],
                         "request_hash":item["request_hash"],"status":"INTENT",
                         "retry_class":"after_condition"},separators=(",",":")),now,
                         body["command_id"],None))
                    changed_parts+=1
            delivery_state=("RECOVERING" if body["strategy"]=="query_receipt" and exact_query_supported
                else "UNKNOWN" if body["strategy"]=="query_receipt" else "RECOVERING")
            if body["strategy"]=="mark_reconciled":
                part_states={item[0] for item in tx.execute(
                    "SELECT status FROM qq_delivery_parts WHERE delivery_id=?",(delivery_id,)).fetchall()}
                delivery_state=("DELIVERED" if part_states=={"APPLIED"} else "UNKNOWN" if "UNKNOWN" in part_states
                    else "PARTIALLY_APPLIED" if "APPLIED" in part_states else "FAILED"
                    if part_states <= {"CONFIRMED_NOT_APPLIED","PRE_DISPATCH_FAILED"} else "RECOVERING")
            tx.execute("UPDATE qq_deliveries SET status=?,version=version+1,updated_at=?,terminal_at=? WHERE delivery_id=?",
                (delivery_state,now,now if delivery_state in {"DELIVERED","FAILED"} else None,delivery_id))
            response["state"]=delivery_state
            tx.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)",(body["command_id"],principal.owner_scope,
                "qq.delivery.recover","accepted",response["status_url"],json.dumps(response,separators=(",",":")),None,None,now,now))
            tx.execute("INSERT INTO idempotency VALUES(?,?,?,?)",(principal.principal_id,storage_key,request_hash,body["command_id"]))
            tx.execute("INSERT INTO qq_delivery_events(event_id,owner_scope,delivery_id,part_id,attempt_id,event_type,public_json,occurred_at,correlation_id,causation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (str(uuid.uuid4()),principal.owner_scope,delivery_id,None,None,"delivery.recovering",
                 json.dumps({"strategy":body["strategy"],"changed_part_count":changed_parts},separators=(",",":")),
                 now,body["command_id"],None));tx.commit()
        return response


__all__ = ["QQDeliveryApplication", "QQDeliveryError"]
