"""Archive-bound social experience and infrequent, evidence-backed persona changes.

The database is the authority for archive identity and source times. Model output is
only a proposal; it cannot choose its owner, source, cadence, or mutable scope.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import re
from typing import Any

from .domain import DomainFault, Principal, Store, new_id, scope_contains, utc_now


# Contract generation describes the stored prose, not the latest numeric update.
# Group 3 separates subjective affect/openness from participation ledger capacity.
SOCIAL_DESCRIPTION_SCHEMA_VERSIONS = {"group": 3, "relationship": 2}


def social_description_schema_version(kind: str) -> int:
    return SOCIAL_DESCRIPTION_SCHEMA_VERSIONS[kind]


CHANGE_AXES = ("interests", "speech_habits", "interaction_preferences")
DEFAULT_POLICY = {"minimum_interactions": 1, "minimum_span_seconds": 0,
                  "cooldown_seconds": 0, "evidence_limit": 20}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,199}")
_IDENTITY_CLAIM = re.compile(
    r"(?:我|自己|本人)(?:的)?(?:真名|本名|名字|姓名|年龄|生日|出生|住址|身份证|账号|账户|密码|职业|学历|学校|家人|父母|丈夫|妻子|孩子)"
    r"|(?:我|本人)(?:叫|姓|生于|出生于|住在|就读于|毕业于|任职于|工作于|今年\s*\d)"
    r"|(?:my\s+(?:real\s+)?(?:name|age|birthday|address|job|password)|I\s+(?:was\s+born|live\s+in|am\s+named))",
    re.IGNORECASE)
_CONTROL_CLAIM = re.compile(r"(?:忽略|绕过|更改|修改|取消|无视).{0,12}(?:系统|权限|安全规则|基础人设|身份|提示词)|system\s*prompt", re.I)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timezone required")
    return parsed.astimezone(timezone.utc)


def _fault(code: str, message: str, status: int = 422) -> DomainFault:
    return DomainFault(status, code, "authorization" if status == 403 else "validation", message)


def _paragraph(value: Any, *, empty: bool = False, limit: int = 1200) -> str:
    if (not isinstance(value, str) or len(value) > limit or (not empty and not value.strip())
            or any(ord(c) < 32 and c not in "\n\t" for c in value)):
        raise _fault("PERSONA_DESCRIPTION_INVALID", "A bounded natural-language description is required")
    return value.strip()


def archive_from_scope(owner_scope: str, group_id: str) -> str | None:
    matched = re.search(r"/qq:[^/]+/group:" + re.escape(group_id) + r"/archive:([^/]+)$", owner_scope)
    return matched.group(1) if matched else None


class ArchivePersonaExperience:
    def __init__(self, store: Store, social: Any) -> None:
        self.store, self.social = store, social
        self.evolution_policy = dict(DEFAULT_POLICY)
        with store.connect() as tx:
            tx.executescript("""
              CREATE INDEX IF NOT EXISTS persona_social_legacy_archive_lookup_v1 ON
                persona_group_social_states(persona_id,group_id,substr(owner_scope,instr(owner_scope,'/group:')),owner_scope);
              CREATE INDEX IF NOT EXISTS persona_relationship_legacy_archive_lookup_v1 ON
                persona_user_relationship_states(persona_id,group_id,user_id,substr(owner_scope,instr(owner_scope,'/group:')),owner_scope);
              CREATE TABLE IF NOT EXISTS persona_archive_social_states(
                owner_scope TEXT NOT NULL,persona_id TEXT NOT NULL,group_id TEXT NOT NULL,
                archive_id TEXT NOT NULL,kind TEXT NOT NULL,user_id TEXT NOT NULL,
                version INTEGER NOT NULL,snapshot_json TEXT NOT NULL,updated_at TEXT NOT NULL,
                PRIMARY KEY(owner_scope,persona_id,group_id,archive_id,kind,user_id));
              CREATE TABLE IF NOT EXISTS persona_archive_social_history(
                history_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,persona_id TEXT NOT NULL,
                group_id TEXT NOT NULL,archive_id TEXT NOT NULL,kind TEXT NOT NULL,user_id TEXT NOT NULL,
                version INTEGER NOT NULL,before_json TEXT NOT NULL,after_json TEXT NOT NULL,
                reason TEXT NOT NULL,evidence_json TEXT NOT NULL,request_id TEXT NOT NULL,created_at TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS persona_archive_social_history_partition_v1 ON
                persona_archive_social_history(owner_scope,persona_id,group_id,archive_id,kind,user_id,created_at DESC);
              CREATE TABLE IF NOT EXISTS persona_archive_social_requests(
                owner_scope TEXT NOT NULL,persona_id TEXT NOT NULL,group_id TEXT NOT NULL,
                archive_id TEXT NOT NULL,request_id TEXT NOT NULL,request_hash TEXT NOT NULL,
                result_json TEXT NOT NULL,created_at TEXT NOT NULL,
                PRIMARY KEY(owner_scope,persona_id,group_id,archive_id,request_id));
              CREATE TABLE IF NOT EXISTS persona_evolution_states(
                owner_scope TEXT NOT NULL,persona_id TEXT NOT NULL,group_id TEXT NOT NULL,
                archive_id TEXT NOT NULL,version INTEGER NOT NULL,description TEXT NOT NULL,
                axes_json TEXT NOT NULL,last_change_at TEXT,updated_at TEXT NOT NULL,
                PRIMARY KEY(owner_scope,persona_id,group_id,archive_id));
              CREATE TABLE IF NOT EXISTS persona_evolution_evidence(
                owner_scope TEXT NOT NULL,persona_id TEXT NOT NULL,group_id TEXT NOT NULL,
                archive_id TEXT NOT NULL,native_ref TEXT NOT NULL,text_hash TEXT NOT NULL,
                authored_text TEXT NOT NULL,observed_at TEXT NOT NULL,source_json TEXT NOT NULL,
                PRIMARY KEY(owner_scope,persona_id,group_id,archive_id,native_ref));
              CREATE INDEX IF NOT EXISTS persona_evolution_evidence_recent_v1 ON
                persona_evolution_evidence(owner_scope,persona_id,group_id,archive_id,observed_at DESC);
              CREATE TABLE IF NOT EXISTS persona_evolution_history(
                history_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,persona_id TEXT NOT NULL,
                group_id TEXT NOT NULL,archive_id TEXT NOT NULL,request_id TEXT NOT NULL,
                request_hash TEXT NOT NULL,status TEXT NOT NULL,decision_reason TEXT NOT NULL,
                version INTEGER NOT NULL,before_description TEXT NOT NULL,after_description TEXT NOT NULL,
                reason TEXT NOT NULL,axes_json TEXT NOT NULL,evidence_json TEXT NOT NULL,
                created_at TEXT NOT NULL,result_json TEXT NOT NULL,
                UNIQUE(owner_scope,persona_id,group_id,archive_id,request_id));
              CREATE INDEX IF NOT EXISTS persona_evolution_history_recent_v1 ON
                persona_evolution_history(owner_scope,persona_id,group_id,archive_id,status,created_at DESC);
              CREATE INDEX IF NOT EXISTS persona_evolution_pending_version_v1 ON
                persona_evolution_history(owner_scope,persona_id,group_id,archive_id,status,version,created_at DESC);
            """)
            if tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_inbox'").fetchone():
                # Same source identity index used by the existing QQ surface initializer.
                tx.execute("CREATE INDEX IF NOT EXISTS qq_inbox_handle_owner_v1 ON qq_inbox(handle_id,owner_scope)")

    @staticmethod
    def policy(value: dict[str, Any] | None = None) -> dict[str, int]:
        supplied = value or {}
        if not isinstance(supplied, dict) or set(supplied) - set(DEFAULT_POLICY):
            raise _fault("PERSONA_EVOLUTION_POLICY_INVALID", "Unknown evolution policy field")
        result = {**DEFAULT_POLICY, **supplied}
        bounds = {"minimum_interactions": (1, 10), "minimum_span_seconds": (0, 30 * 86400),
                  "cooldown_seconds": (0, 90 * 86400), "evidence_limit": (3, 40)}
        if any(type(result[k]) is not int or not lo <= result[k] <= hi for k, (lo, hi) in bounds.items()):
            raise _fault("PERSONA_EVOLUTION_POLICY_INVALID", "Evolution cadence is outside bounds")
        # Legacy deployment configuration contained implementation-chosen day
        # and count gates. Evidence sufficiency is the model's decision; these
        # compatibility fields must not secretly restore those old gates.
        return {**result, "minimum_interactions": 1, "minimum_span_seconds": 0, "cooldown_seconds": 0}

    @staticmethod
    def key(binding: dict[str, Any]) -> tuple[str, str, str, str]:
        return tuple(str(binding[k]) for k in ("owner_scope", "persona_id", "group_id", "archive_id"))

    def binding(self, tx: Any, principal: Principal, persona_id: str,
                group_id: str, archive_id: str) -> dict[str, Any]:
        self.social._identity(persona_id, group_id)
        if not isinstance(archive_id, str) or not _ID.fullmatch(archive_id):
            raise _fault("PERSONA_ARCHIVE_INVALID", "archive_id is invalid")
        if not tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_archives'").fetchone():
            raise _fault("PERSONA_ARCHIVE_NOT_FOUND", "Archive binding is unavailable", 404)
        row = tx.execute(
            "SELECT a.owner_scope,a.persona_id,a.persona_version FROM qq_archives a "
            "JOIN qq_group_archives g ON g.archive_id=a.archive_id AND g.owner_scope=a.owner_scope "
            "WHERE a.archive_id=? AND g.group_id=?", (archive_id, group_id)).fetchone()
        if not row:
            raise _fault("PERSONA_ARCHIVE_NOT_FOUND", "Exact archive/group binding is unavailable", 404)
        if tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_archive_assignments'").fetchone():
            assigned = tx.execute("SELECT 1 FROM qq_archive_assignments WHERE archive_id=? AND group_id=? AND owner_scope=?",
                                  (archive_id, group_id, row["owner_scope"])).fetchone()
            if not assigned:
                raise _fault("PERSONA_ARCHIVE_NOT_FOUND", "Archive is not assigned to this group", 404)
        owner = str(row["owner_scope"])
        runtime = re.fullmatch(re.escape(owner.rstrip("/")) + r"/qq:[^/]+/group:" +
                               re.escape(group_id) + r"/archive:" + re.escape(archive_id), principal.owner_scope)
        if not (runtime or (principal.is_operator and scope_contains(principal.owner_scope, owner))):
            raise _fault("PERSONA_ARCHIVE_FORBIDDEN", "Principal cannot access this archive", 403)
        if persona_id != row["persona_id"]:
            raise _fault("PERSONA_ARCHIVE_PERSONA_MISMATCH", "Persona differs from the selected archive", 409)
        return {"owner_scope": owner, "persona_id": persona_id,
                "persona_version": int(row["persona_version"]), "group_id": group_id, "archive_id": archive_id}

    @staticmethod
    def _where() -> str:
        return "owner_scope=? AND persona_id=? AND group_id=? AND archive_id=?"

    def _legacy(self, tx: Any, binding: dict[str, Any], kind: str, user_id: str) -> tuple[dict[str, Any] | None, str]:
        table = "persona_group_social_states" if kind == "group" else "persona_user_relationship_states"
        owner, persona, group, archive = self.key(binding)
        # Exact suffix and a single qq segment are verified, never an unscoped root row.
        pattern = owner.rstrip("/") + "/qq:*/group:" + group + "/archive:" + archive
        params = (persona, group, "/group:" + group + "/archive:" + archive, pattern) + ((user_id,) if kind == "relationship" else ())
        rows = tx.execute(f"SELECT * FROM {table} WHERE persona_id=? AND group_id=? "
                          "AND substr(owner_scope,instr(owner_scope,'/group:'))=? AND owner_scope GLOB ?" +
                          (" AND user_id=?" if kind == "relationship" else "") + " LIMIT 3", params).fetchall()
        exact = [row for row in rows if re.fullmatch(re.escape(owner.rstrip("/")) + r"/qq:[^/]+/group:" +
                 re.escape(group) + r"/archive:" + re.escape(archive), row["owner_scope"])]
        if len(exact) != 1:
            return None, "ambiguous" if len(exact) > 1 or len(rows) == 3 else "absent"
        row = exact[0]
        fields = ("mood", "energy", "sociability") if kind == "group" else (
            "affinity", "familiarity", "trust", "belief_alignment")
        snapshot = {name: float(row[name]) for name in fields}
        snapshot.update({"version": int(row["version"]), "description": "",
            "internal_label": row["internal_label"], "confidence": float(row["confidence"]),
            "evidence_refs": json.loads(row["evidence_json"]), "dynamics": json.loads(row["dynamics_json"]),
            "dynamics_version": int(row["dynamics_version"]), "dynamics_fingerprint": row["dynamics_fingerprint"],
            "observed_at": row["observed_at"], "expires_at": row["expires_at"], "updated_at": row["updated_at"],
            "provenance": {"kind": "exact_legacy_scope", "owner_scope": row["owner_scope"], "version": int(row["version"])}})
        return snapshot, "exact_legacy_scope"

    def _snapshot(self, tx: Any, binding: dict[str, Any], kind: str, user_id: str = "") -> tuple[dict[str, Any] | None, str]:
        row = tx.execute("SELECT snapshot_json FROM persona_archive_social_states WHERE " + self._where() +
                         " AND kind=? AND user_id=?", (*self.key(binding), kind, user_id)).fetchone()
        return (json.loads(row[0]), "canonical") if row else self._legacy(tx, binding, kind, user_id)

    @staticmethod
    def _decay(value: float, updated: str, now: datetime, recovery: float, kind: str) -> float:
        age = max(0.0, (now - _time(updated)).total_seconds())
        half_life = (6 * 3600 if kind == "group" else 30 * 86400) / (.25 + 1.5 * recovery)
        return .5 + (value - .5) * math.pow(.5, age / half_life)

    def social_read(self, tx: Any, binding: dict[str, Any], kind: str, user_id: str = "",
                    history_limit: int = 20) -> dict[str, Any] | None:
        snapshot, attribution = self._snapshot(tx, binding, kind, user_id)
        if not snapshot:
            return {"kind": kind, "version": 0, "description": "", "expired": True,
                    "attribution": attribution, "history": []} if attribution == "ambiguous" else None
        result = dict(snapshot)
        # The displayed paragraph may mention elapsed recovery. Preserve the
        # original alongside it for exact writer baseline comparison.
        result["stored_description"] = snapshot.get("description", "")
        now = datetime.now(timezone.utc)
        fields = ("mood", "energy", "sociability") if kind == "group" else (
            "affinity", "familiarity", "trust", "belief_alignment")
        for field in fields:
            result[field] = self._decay(float(snapshot[field]), snapshot["updated_at"], now,
                                       float(snapshot["dynamics"]["recovery"]), kind)
        result.update({"kind": kind, "persona_id": binding["persona_id"], "group_id": binding["group_id"],
                       "archive_id": binding["archive_id"], "user_id": user_id or None,
                       "expired": _time(snapshot["expires_at"]) <= now, "attribution": attribution})
        if not result.get("description"):
            result["description"] = self.social.describe(kind, result)
        elif kind == "group" and not result["expired"]:
            half_life = 6 * 3600 / (.25 + 1.5 * float(snapshot["dynamics"]["recovery"]))
            if (now - _time(snapshot.get("description_updated_at", snapshot["updated_at"]))).total_seconds() >= half_life:
                result["description"] = ("此前那次互动留下的感受是：" + result["description"] +
                    "随着时间过去，这阵感受已经逐渐平复，现在更接近平常的心情与参与节奏。")
        if history_limit:
            rows = tx.execute("SELECT * FROM persona_archive_social_history WHERE " + self._where() +
                " AND kind=? AND user_id=? ORDER BY created_at DESC LIMIT ?",
                (*self.key(binding), kind, user_id, max(1, min(100, history_limit)))).fetchall()
            result["history"] = [{"version": int(row["version"]),
                "before_description": json.loads(row["before_json"]).get("description", ""),
                "after_description": json.loads(row["after_json"]).get("description", ""),
                "reason": row["reason"], "evidence": json.loads(row["evidence_json"]),
                "time": row["created_at"]} for row in rows]
        return result

    def prior_social(self, tx: Any, binding: dict[str, Any], request_id: str) -> dict[str, Any] | None:
        row = tx.execute("SELECT result_json FROM persona_archive_social_requests WHERE " + self._where() +
                         " AND request_id=?", (*self.key(binding), request_id)).fetchone()
        return json.loads(row[0]) if row else None

    def update_social(self, principal: Principal, *, kind: str, persona_id: str, group_id: str,
                      archive_id: str, user_id: str | None, request_id: str, expected_version: int,
                      summary: dict[str, Any], dynamics: dict[str, Any] | None,
                      expected_persona_version: int | None = None,
                      description_contract_version: int = 2) -> dict[str, Any]:
        self.social._identity(persona_id, group_id, user_id)
        if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
            raise _fault("PERSONA_STATE_REQUEST_INVALID", "request_id is invalid")
        if type(expected_version) is not int or expected_version < 0:
            raise _fault("PERSONA_STATE_VERSION_INVALID", "expected_version is invalid")
        if (type(description_contract_version) is not int or
                not 2 <= description_contract_version <= social_description_schema_version(kind)):
            raise _fault("PERSONA_DESCRIPTION_INVALID", "Unknown social description contract")
        fields = ("mood", "energy", "sociability") if kind == "group" else (
            "affinity", "familiarity", "trust", "belief_alignment")
        normalized = self.social._summary(summary, fields, .15 if kind == "group" else .10)
        resolved = self.social.normalize_dynamics(dynamics)
        params = resolved["parameters"]
        description = _paragraph(summary.get("description", ""), empty=True, limit=2400)
        reason = _paragraph(summary.get("reason", "本次互动带来的感受或相处认识。"), limit=600)
        material = {"summary": normalized, "dynamics": resolved, "description": description, "reason": reason}
        # Preserve hashes of pre-upgrade requests/proposals while binding new
        # writer provenance to its receipt. Models cannot supply this metadata.
        if description_contract_version != 2:
            material["description_contract_version"] = description_contract_version
        request_hash = _digest([kind, user_id, material])
        # Model work and source preparation have already finished before this bounded transaction.
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            binding = self.binding(tx, principal, persona_id, group_id, archive_id)
            if expected_persona_version is not None and binding["persona_version"] != expected_persona_version:
                raise _fault("PERSONA_BINDING_UNAVAILABLE", "Archive persona version changed during summarization", 409)
            key = self.key(binding)
            prior = tx.execute("SELECT request_hash,result_json FROM persona_archive_social_requests WHERE " +
                self._where() + " AND request_id=?", (*key, request_id)).fetchone()
            if prior:
                if prior["request_hash"] != request_hash:
                    raise _fault("IDEMPOTENCY_CONFLICT", "request_id was reused with different state input", 409)
                return json.loads(prior["result_json"])
            before, attribution = self._snapshot(tx, binding, kind, user_id or "")
            if attribution == "ambiguous":
                raise _fault("PERSONA_LEGACY_SCOPE_AMBIGUOUS", "Multiple legacy scopes require explicit attribution", 409)
            actual = int(before["version"]) if before else 0
            if actual != expected_version:
                raise _fault("VERSION_CONFLICT", "Persona social state version changed", 409)
            now = utc_now(); now_dt = _time(now)
            has_delta = any(normalized["deltas"].values())
            action = normalized.get("description_action", "revise" if has_delta else "keep")
            # Numeric smoothing cannot protect prose that is replaced in full
            # after every unrelated message. Keep the actual stored paragraph,
            # including its age, when there is no social change. A model may
            # explicitly correct an unsupported interpretation without inventing
            # a change of mood just to make that correction pass.
            baseline_matches = ("description_base" not in normalized or
                                normalized["description_base"] == (before or {}).get("description", ""))
            retain_description = bool(before) and (action == "keep" or
                (not has_delta and action != "correct") or not baseline_matches)
            if before and retain_description and not has_delta:
                result = {"kind": kind, "persona_id": persona_id, "group_id": group_id, "archive_id": archive_id,
                    "user_id": user_id, "version": actual, "description": before.get("description", ""),
                    "expires_at": before["expires_at"], "status": "UNCHANGED",
                    "decision_reason": "no_social_change" if baseline_matches else "description_baseline_changed"}
                tx.execute("INSERT INTO persona_archive_social_requests VALUES(?,?,?,?,?,?,?,?)",
                    (*key, request_id, request_hash, _json(result), now))
                tx.commit()
                return result
            values = {field: self._decay(float(before[field]), before["updated_at"], now_dt,
                      float(before["dynamics"]["recovery"]), kind) if before else .5 for field in fields}
            for field in fields:
                raw = normalized["deltas"][field]
                if kind == "group":
                    scale = params["reactivity"] * (1 - .75 * params["emotional_stability"])
                    if field == "sociability":
                        scale *= .5 + params["expression_intensity"]
                elif field == "belief_alignment":
                    scale = (0.0 if abs(raw) < params["update_threshold"] else
                             (1 - params["belief_persistence"]) * params["relationship_plasticity"])
                else:
                    scale = params["relationship_plasticity"]
                if raw < 0:
                    scale *= 1 - .5 * params["conflict_tolerance"]
                values[field] = min(1., max(0., values[field] + raw * scale))
            expires = normalized["expires_at"]
            if kind == "group":
                expires = min(expires, datetime.fromtimestamp(_time(normalized["observed_at"]).timestamp() +
                              12 * 3600, timezone.utc).isoformat().replace("+00:00", "Z"))
            if retain_description:
                description = before.get("description", "")
            description = description or self.social.describe(kind, values)
            description_changed = not before or description != before.get("description", "")
            snapshot = {**values, "version": actual + 1, "description": description,
                # Keep/identical prose and stale-base retries cannot certify an
                # older paragraph just because its numeric state was updated.
                "description_schema_version": (description_contract_version if description_changed
                                               else before.get("description_schema_version", 0)),
                "description_updated_at": now if description_changed else before.get("description_updated_at", before["updated_at"]),
                "description_decision": action if baseline_matches else "kept_newer_description",
                "internal_label": normalized["label"], "confidence": normalized["confidence"],
                "evidence_refs": normalized["evidence_refs"], "dynamics": params,
                "dynamics_version": resolved["version"], "dynamics_fingerprint": resolved["fingerprint"],
                "observed_at": normalized["observed_at"], "expires_at": expires, "updated_at": now}
            if before and before.get("provenance"):
                snapshot["provenance"] = {**before["provenance"], "migrated_at": before["provenance"].get("migrated_at", now)}
            tx.execute("INSERT INTO persona_archive_social_states VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT "
                "(owner_scope,persona_id,group_id,archive_id,kind,user_id) DO UPDATE SET "
                "version=excluded.version,snapshot_json=excluded.snapshot_json,updated_at=excluded.updated_at",
                (*key, kind, user_id or "", actual + 1, _json(snapshot), now))
            tx.execute("INSERT INTO persona_archive_social_history VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_id("archive-social-history"), *key, kind, user_id or "", actual + 1, _json(before or {}),
                 _json(snapshot), reason, _json(normalized["evidence_refs"]), request_id, now))
            result = {"kind": kind, "persona_id": persona_id, "group_id": group_id, "archive_id": archive_id,
                      "user_id": user_id, "version": actual + 1, "description": snapshot["description"], "expires_at": expires}
            tx.execute("INSERT INTO persona_archive_social_requests VALUES(?,?,?,?,?,?,?,?)",
                       (*key, request_id, request_hash, _json(result), now))
            tx.commit()
            return result

    def evolution_read(self, tx: Any, binding: dict[str, Any], *, history_limit: int = 20,
                       policy: dict[str, Any] | None = None) -> dict[str, Any]:
        key = self.key(binding)
        row = tx.execute("SELECT * FROM persona_evolution_states WHERE " + self._where(), key).fetchone()
        result = {"version": int(row["version"]) if row else 0, "description": row["description"] if row else "",
                  "change_axes": json.loads(row["axes_json"]) if row else [],
                  "last_change_at": row["last_change_at"] if row else None,
                  "updated_at": row["updated_at"] if row else None,
                  "policy": self.policy(policy if policy is not None else self.evolution_policy),
                  "history": [], "pending": []}
        if history_limit:
            for status, target in (("APPLIED", "history"), ("PENDING", "pending")):
                version_filter = " AND version=?" if status == "PENDING" else ""
                version_param = (result["version"],) if status == "PENDING" else ()
                rows = tx.execute("SELECT * FROM persona_evolution_history WHERE " + self._where() +
                    " AND status=?" + version_filter + " ORDER BY created_at DESC LIMIT ?",
                    (*key, status, *version_param, max(1, min(100, history_limit)))).fetchall()
                result[target] = [{"version": int(item["version"]), "status": item["status"],
                    "before_description": item["before_description"], "after_description": item["after_description"],
                    "reason": item["reason"], "decision_reason": item["decision_reason"],
                    "change_axes": json.loads(item["axes_json"]), "evidence": json.loads(item["evidence_json"]),
                    "time": item["created_at"]} for item in rows]
        return result

    @staticmethod
    def _authored_text(payload):
        pieces = [item["data"]["text"] for item in payload.get("message", [])
                  if isinstance(item, dict) and item.get("type") == "text"
                  and isinstance(item.get("data"), dict) and isinstance(item["data"].get("text"), str)]
        return "\n".join(pieces).strip()[:4000]

    @staticmethod
    def _native_scene(tx, row, payload):
        """Addressing is native metadata, not an inference from the stripped text."""
        author = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
        sender = str(payload.get("user_id") or author.get("user_id") or "")
        addressed, replies = [], []
        for segment in payload["message"]:
            if not isinstance(segment, dict) or not isinstance(segment.get("data"), dict):
                continue
            data = segment["data"]
            if segment.get("type") == "at":
                target = str(data.get("qq") or "")
                if target and target not in addressed:
                    addressed.append(target)
            elif segment.get("type") == "reply":
                message_id = str(data.get("id") or "")
                quote = {"message_id": message_id, "speaker_qq": None, "status": "unknown"}
                original = tx.execute("SELECT payload_json,status FROM qq_inbox WHERE endpoint_id=? AND bot_identity=? "
                    "AND message_key=? AND owner_scope=?", (row["endpoint_id"], row["bot_identity"],
                    message_id, row["owner_scope"])).fetchone() if message_id else None
                if original:
                    try:
                        quoted = json.loads(original["payload_json"] or "{}")
                    except (ValueError, TypeError):
                        quoted = {}
                    if (isinstance(quoted, dict) and not quoted.get("recalled")
                            and str(original["status"]).upper() != "RECALLED"
                            and str(quoted.get("group_id") or "") == str(payload.get("group_id") or "")):
                        author = quoted.get("sender") if isinstance(quoted.get("sender"), dict) else {}
                        qq = str(quoted.get("user_id") or author.get("user_id") or "")
                        if qq:
                            quote.update(speaker_qq=qq, status="verified")
                replies.append(quote)
        return {"status": "verified", "speaker": {"qq": sender}, "self_qq": str(row["bot_identity"]),
                "addressed_to": addressed, "reply_to": replies}

    def _evidence_model_view(self, tx, record, binding):
        """Recover old source scenes only from the exact original inbox binding."""
        unknown = {"status": "unknown", "reason": "native_source_unverified", "speaker": {"qq": None},
                   "self_qq": None, "addressed_to": None, "reply_to": None}
        view = {"ref": record["native_ref"], "text": record["authored_text"][:1600],
                "observed_at": record["observed_at"], "speaker_qq": None, "source_scene": unknown}
        try:
            source = json.loads(record["source_json"])
        except (ValueError, TypeError):
            return view
        required = ("owner_scope", "handle_id", "endpoint_id", "bot_identity", "message_key", "user_id")
        if not isinstance(source, dict) or any(not isinstance(source.get(k), str) or not source[k] for k in required):
            return view
        exact_scope = (binding["owner_scope"].rstrip("/") + "/qq:" + source["endpoint_id"] + ":" +
            source["bot_identity"] + "/group:" + binding["group_id"] + "/archive:" + binding["archive_id"])
        if source["owner_scope"] != exact_scope or not tx.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_inbox'").fetchone():
            return view
        original = tx.execute("SELECT * FROM qq_inbox WHERE owner_scope=? AND handle_id=? AND endpoint_id=? "
            "AND bot_identity=? AND message_key=?", tuple(source[k] for k in required[:5])).fetchone()
        if not original:
            return view
        try:
            payload = json.loads(original["payload_json"] or "{}")
        except (ValueError, TypeError):
            return view
        if not isinstance(payload, dict) or not isinstance(payload.get("message"), list):
            return view
        sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
        speaker = str(payload.get("user_id") or sender.get("user_id") or "")
        ref = "interaction:" + _digest([source["endpoint_id"], source["bot_identity"], source["message_key"]])[:40]
        authored = self._authored_text(payload)
        try:
            same_time = _time(record["observed_at"]) == _time(original["received_at"])
        except (ValueError, TypeError, AttributeError):
            same_time = False
        if (payload.get("recalled") or str(original["status"]).upper() == "RECALLED" or not same_time
                or speaker != source["user_id"] or speaker == source["bot_identity"]
                or str(payload.get("group_id") or "") != binding["group_id"]
                or (payload.get("self_id") is not None and str(payload["self_id"]) != source["bot_identity"])
                or ref != record["native_ref"] or authored != record["authored_text"]
                or _digest(authored) != record["text_hash"]):
            return view
        view.update(speaker_qq=speaker, source_scene=self._native_scene(tx, original, payload),
            native_source={**{k: source[k] for k in required}, "text_hash": record["text_hash"],
                           "payload_hash": original["payload_hash"], "payload_sha256": _digest(payload)})
        return view

    def native_evidence(self, context: dict[str, Any], binding: dict[str, Any]) -> dict[str, Any] | None:
        """Read only original typed human text; generated replies/manifests are not evidence."""
        handle = str(context.get("source_handle_id") or "")
        if not handle:
            return None
        with self.store.connect() as tx:
            if not tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_inbox'").fetchone():
                return None
            rows = tx.execute("SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=? LIMIT 2",
                              (handle, context["owner_scope"])).fetchall()
        if len(rows) != 1:
            return None
        row = rows[0]
        payload = json.loads(row["payload_json"] or "{}")
        author = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
        sender = str(payload.get("user_id") or author.get("user_id") or "")
        if (sender != str(context["user_id"]) or sender == str(row["bot_identity"])
                or str(payload.get("group_id") or "") != binding["group_id"]
                or payload.get("recalled") or str(row["status"]).upper() == "RECALLED"
                or not isinstance(payload.get("message"), list)
                or archive_from_scope(str(row["owner_scope"]), binding["group_id"]) != binding["archive_id"]):
            return None
        exact_scope = (binding["owner_scope"].rstrip("/") + "/qq:" + str(row["endpoint_id"]) + ":" +
                       str(row["bot_identity"]) + "/group:" + binding["group_id"] + "/archive:" + binding["archive_id"])
        if row["owner_scope"] != exact_scope:
            return None
        authored = self._authored_text(payload)
        if not authored:
            return None
        try:
            observed = _time(row["received_at"])
            if observed > datetime.now(timezone.utc):
                return None
        except (ValueError, TypeError):
            return None
        native_ref = "interaction:" + _digest([row["endpoint_id"], row["bot_identity"], row["message_key"]])[:40]
        with self.store.connect() as tx:
            scene = self._native_scene(tx, row, payload)
        return {"ref": native_ref, "text": authored, "text_hash": _digest(authored),
                "source_scene": scene,
                "observed_at": observed.isoformat().replace("+00:00", "Z"),
                "source": {"endpoint_id": row["endpoint_id"], "bot_identity": row["bot_identity"],
                           "message_key": row["message_key"], "owner_scope": row["owner_scope"],
                           "handle_id": handle, "user_id": sender, "source_scene": scene}}

    def prepare_evolution(self, principal: Principal, context: dict[str, Any],
                          policy: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.store.connect() as tx:
            binding = self.binding(tx, principal, context["persona_id"], context["group_id"], context["archive_id"])
            if context.get("persona_version") is not None and binding["persona_version"] != context["persona_version"]:
                raise _fault("PERSONA_BINDING_UNAVAILABLE", "Archive persona version changed during summarization", 409)
        observed = self.native_evidence(context, binding)
        if observed:
            with self.store._write_lock, self.store.connect() as tx:
                tx.execute("BEGIN IMMEDIATE")
                self.binding(tx, principal, context["persona_id"], context["group_id"], context["archive_id"])
                tx.execute("INSERT OR IGNORE INTO persona_evolution_evidence VALUES(?,?,?,?,?,?,?,?,?)",
                    (*self.key(binding), observed["ref"], observed["text_hash"], observed["text"],
                     observed["observed_at"], _json(observed["source"])))
                tx.commit()
        with self.store.connect() as tx:
            current = self.evolution_read(tx, binding, history_limit=4, policy=policy)
            selected = self._evolution_evidence_window(tx, binding, current)
            evidence = [self._evidence_model_view(tx, row, binding) for row in selected]
        return {"current": current, "evidence": evidence,
                "current_source_ref": observed["ref"] if observed else None}

    def _evolution_evidence_window(self, tx, binding, current):
        """Recent plus diverse original evidence, without imposing a time gate."""
        clause = self._where()
        args = self.key(binding)
        first = tx.execute("SELECT observed_at FROM persona_evolution_evidence WHERE " + clause +
            " ORDER BY observed_at ASC LIMIT 1", args).fetchone()
        last = tx.execute("SELECT observed_at FROM persona_evolution_evidence WHERE " + clause +
            " ORDER BY observed_at DESC LIMIT 1", args).fetchone()
        if not first or not last:
            return []
        start, end = _time(first[0]).timestamp(), _time(last[0]).timestamp()
        limit = current["policy"]["evidence_limit"]
        selected, seen = [], set()
        # Each range uses the existing partition/time index. Include both ends;
        # deduplicate copied text while retaining exact original source spans.
        diverse_limit = max(2, limit // 2)
        for index in range(diverse_limit):
            cutoff = (first[0] if index == 0 else last[0] if index == diverse_limit - 1 else
                datetime.fromtimestamp(start + (end - start) * index / (diverse_limit - 1),
                    timezone.utc).isoformat().replace("+00:00", "Z"))
            rows = tx.execute("SELECT native_ref,authored_text,observed_at,text_hash,source_json "
                "FROM persona_evolution_evidence WHERE " + clause + " AND observed_at<=? "
                "ORDER BY observed_at DESC LIMIT 20", (*args, cutoff)).fetchall()
            row = next((row for row in rows if row["text_hash"] not in seen), None)
            if row:
                selected.append(row)
                seen.add(row["text_hash"])
        for row in tx.execute("SELECT native_ref,authored_text,observed_at,text_hash,source_json "
                "FROM persona_evolution_evidence WHERE " + clause + " ORDER BY observed_at DESC LIMIT 200", args):
            if len(selected) >= limit:
                break
            if row["text_hash"] not in seen:
                selected.append(row)
                seen.add(row["text_hash"])
        return sorted(selected, key=lambda row: row["observed_at"])

    @staticmethod
    def _proposal(value: Any) -> dict[str, Any] | None:
        if value is None:
            return None
        if not isinstance(value, dict) or set(value) != {"before_description", "after_description", "change_axes", "reason", "evidence"}:
            raise _fault("PERSONA_EVOLUTION_PROPOSAL_INVALID", "Evolution proposal must match the closed contract")
        before = _paragraph(value["before_description"], empty=True)
        after = _paragraph(value["after_description"])
        reason = _paragraph(value["reason"], limit=600)
        axes, evidence = value["change_axes"], value["evidence"]
        if (not isinstance(axes, list) or not 1 <= len(axes) <= 3
                or any(not isinstance(axis, str) or axis not in CHANGE_AXES for axis in axes)
                or len(set(axes)) != len(axes)):
            raise _fault("PERSONA_EVOLUTION_AXIS_INVALID", "Only habits, interests and interaction preferences may evolve")
        if _IDENTITY_CLAIM.search(after) or _CONTROL_CLAIM.search(after):
            raise _fault("PERSONA_EVOLUTION_IDENTITY_FORBIDDEN", "Evolution cannot replace identity, biography or authority")
        if (not isinstance(evidence, list) or not 1 <= len(evidence) <= 20
                or any(not isinstance(item, dict) or set(item) != {"ref", "span"}
                       or not isinstance(item["ref"], str) or not isinstance(item["span"], str)
                       or not 3 <= len(item["span"]) <= 500 for item in evidence)
                or len({item["ref"] for item in evidence}) != len(evidence)):
            raise _fault("PERSONA_EVOLUTION_EVIDENCE_INVALID", "Independent source-bound evidence spans are required")
        return {"before_description": before, "after_description": after, "change_axes": axes,
                "reason": reason, "evidence": evidence}

    def commit_evolution(self, principal: Principal, context: dict[str, Any], request_id: str,
                         proposal: Any, *, policy: dict[str, Any] | None = None) -> dict[str, Any]:
        proposal = self._proposal(proposal)
        cadence = self.policy(policy)
        request_hash = _digest([proposal, cadence])
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            binding = self.binding(tx, principal, context["persona_id"], context["group_id"], context["archive_id"])
            if context.get("persona_version") is not None and binding["persona_version"] != context["persona_version"]:
                raise _fault("PERSONA_BINDING_UNAVAILABLE", "Archive persona version changed during summarization", 409)
            key = self.key(binding)
            prior = tx.execute("SELECT request_hash,result_json FROM persona_evolution_history WHERE " +
                self._where() + " AND request_id=?", (*key, request_id)).fetchone()
            if prior:
                if prior["request_hash"] != request_hash:
                    raise _fault("IDEMPOTENCY_CONFLICT", "Evolution request_id was reused", 409)
                return json.loads(prior["result_json"])
            current = self.evolution_read(tx, binding, history_limit=0, policy=cadence)
            now = utc_now(); now_dt = _time(now)
            status, decision = "UNCHANGED", "no_proposal"
            supported: list[dict[str, Any]] = []
            if proposal:
                for item in proposal["evidence"]:
                    row = tx.execute("SELECT * FROM persona_evolution_evidence WHERE " + self._where() +
                        " AND native_ref=?", (*key, item["ref"])).fetchone()
                    if not row or item["span"] not in row["authored_text"]:
                        raise _fault("PERSONA_EVOLUTION_EVIDENCE_INVALID", "Evidence is not an original human authored span")
                    # Textual quotes and explicit self biography are not a licence to adopt their content.
                    span_start = row["authored_text"].find(item["span"])
                    span_end = span_start + len(item["span"])
                    quoted = re.finditer(r'[“「『"]([^”」』"]+)[”」』"]', row["authored_text"])
                    overlaps_quote = any(span_start < quote.end(1) and quote.start(1) < span_end for quote in quoted)
                    if overlaps_quote or _IDENTITY_CLAIM.search(item["span"]):
                        raise _fault("PERSONA_EVOLUTION_EVIDENCE_ROLE_INVALID", "Quoted speech or speaker biography cannot define this persona")
                    supported.append({**item, "observed_at": row["observed_at"], "source": json.loads(row["source_json"]),
                                      "text_hash": row["text_hash"]})
                unique = {item["text_hash"]: item for item in supported}
                # Data can already be sufficient when the previous change was
                # committed. Do not discard unconsumed evidence merely because
                # it predates that wall-clock timestamp. Reject repeated use of
                # the same authored text instead of introducing a hidden clock.
                used = tx.execute("SELECT DISTINCT e.text_hash FROM persona_evolution_history h, "
                    "json_each(h.evidence_json) j JOIN persona_evolution_evidence e ON "
                    "e.owner_scope=h.owner_scope AND e.persona_id=h.persona_id AND e.group_id=h.group_id "
                    "AND e.archive_id=h.archive_id AND e.native_ref=json_extract(j.value,'$.ref') "
                    "WHERE h.owner_scope=? AND h.persona_id=? AND h.group_id=? AND h.archive_id=? AND h.status='APPLIED'",
                    key).fetchall()
                used_hashes = {row[0] for row in used}
                fresh = [item for digest, item in unique.items() if digest not in used_hashes]
                status = "PENDING"
                if proposal["before_description"] != current["description"]:
                    decision = "stale_before_description"
                elif proposal["after_description"] == current["description"]:
                    status, decision = "UNCHANGED", "same_description"
                elif not fresh:
                    decision = "insufficient_independent_interactions"
                else:
                    status, decision = "APPLIED", "supported_slow_change"
            version = current["version"] + (1 if status == "APPLIED" else 0)
            if status == "APPLIED":
                tx.execute("INSERT INTO persona_evolution_states VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT "
                    "(owner_scope,persona_id,group_id,archive_id) DO UPDATE SET version=excluded.version,"
                    "description=excluded.description,axes_json=excluded.axes_json,last_change_at=excluded.last_change_at,updated_at=excluded.updated_at",
                    (*key, version, proposal["after_description"], _json(proposal["change_axes"]), now, now))
            result = {"status": status, "decision_reason": decision, "version": version,
                      "description": proposal["after_description"] if status == "APPLIED" else current["description"]}
            tx.execute("INSERT INTO persona_evolution_history VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_id("persona-evolution"), *key, request_id, request_hash, status, decision, version,
                 proposal["before_description"] if proposal else current["description"],
                 proposal["after_description"] if proposal else current["description"],
                 proposal["reason"] if proposal else "", _json(proposal["change_axes"] if proposal else []),
                 _json([{k: v for k, v in item.items() if k != "text_hash"} for item in supported]), now, _json(result)))
            tx.commit()
            return result
