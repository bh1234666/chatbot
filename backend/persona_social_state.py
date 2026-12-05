from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import re
from typing import Any

from .domain import DomainFault, Principal, Store, new_id, utc_now


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,199}")
_GROUP = re.compile(r"[0-9]{1,32}")
_MAX_GROUP_DELTA = 0.15
_MAX_RELATION_DELTA = 0.10
_BASELINE = 0.5
_HALF_LIFE_SECONDS = 7 * 86400
_DYNAMICS_FIELDS = ("emotional_stability", "reactivity", "recovery", "belief_persistence",
                    "update_threshold", "relationship_plasticity", "expression_intensity",
                    "conflict_tolerance")
_DEFAULT_DYNAMICS = {"emotional_stability": .8, "reactivity": .35, "recovery": .65,
                     "belief_persistence": .8, "update_threshold": .15,
                     "relationship_plasticity": .25, "expression_intensity": .4,
                     "conflict_tolerance": .7}


class PersonaSocialStateService:
    """Versioned social experience state with exact owner/persona/channel identity."""

    def __init__(self, store: Store) -> None:
        self.store = store
        from .persona_evolution import ArchivePersonaExperience
        self.archives = ArchivePersonaExperience(store, self)

    @staticmethod
    def dynamics_contract() -> dict[str, Any]:
        stable = PersonaSocialStateService.normalize_dynamics(
            {"version": 1, "parameters": dict(_DEFAULT_DYNAMICS)})
        human = PersonaSocialStateService.normalize_dynamics({"version": 1, "parameters": {
            "emotional_stability": .35, "reactivity": .8, "recovery": .4,
            "belief_persistence": .55, "update_threshold": .08,
            "relationship_plasticity": .65, "expression_intensity": .75,
            "conflict_tolerance": .45}})
        return {"schema_version": 1, "fields": {name: {"type": "number", "minimum": 0.0,
                                                       "maximum": 1.0}
                                                   for name in _DYNAMICS_FIELDS},
                "default": stable,
                "presets": {"stable_assistant": stable, "human_like": human},
                "persona_parameter_mapping": {
                    "emotional_stability": "emotional_stability",
                    "reactivity": "event_sensitivity",
                    "recovery": "recovery_rate",
                    "belief_persistence": "belief_persistence",
                    "update_threshold": "belief_update_threshold",
                    "relationship_plasticity": "relationship_plasticity",
                    "expression_intensity": "expression_intensity",
                    "conflict_tolerance": "conflict_tolerance"},
                "fingerprint_algorithm": "sha256(canonical version+parameters)"}

    @staticmethod
    def normalize_dynamics(value: dict[str, Any] | None) -> dict[str, Any]:
        source = ({"version": 1, "parameters": dict(_DEFAULT_DYNAMICS)} if value is None else value)
        if (not isinstance(source, dict) or not {"version", "parameters"} <= set(source)
                or set(source) - {"version", "parameters", "fingerprint"}
                or type(source["version"]) is not int or source["version"] < 1
                or not isinstance(source["parameters"], dict)
                or set(source["parameters"]) != set(_DYNAMICS_FIELDS)):
            raise DomainFault(422, "PERSONA_DYNAMICS_INVALID", "validation",
                              "Persona dynamics schema is not closed")
        parameters: dict[str, float] = {}
        for name in _DYNAMICS_FIELDS:
            item = source["parameters"][name]
            if (type(item) not in {int, float} or isinstance(item, bool)
                    or not math.isfinite(float(item)) or not 0 <= float(item) <= 1):
                raise DomainFault(422, "PERSONA_DYNAMICS_INVALID", "validation",
                                  f"Persona dynamics {name} is outside bounds")
            parameters[name] = float(item)
        material = json.dumps({"version": source["version"], "parameters": parameters},
                              sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(material.encode()).hexdigest()
        if source.get("fingerprint") is not None and source["fingerprint"] != fingerprint:
            raise DomainFault(409, "PERSONA_DYNAMICS_FINGERPRINT_MISMATCH", "conflict",
                              "Persona dynamics fingerprint differs from its parameters")
        return {"version": source["version"], "parameters": parameters, "fingerprint": fingerprint}

    @staticmethod
    def _identity(persona_id: str, group_id: str, user_id: str | None = None) -> None:
        if not isinstance(persona_id, str) or _ID.fullmatch(persona_id) is None:
            raise DomainFault(422, "PERSONA_STATE_ID_INVALID", "validation", "persona_id is invalid")
        if not isinstance(group_id, str) or _GROUP.fullmatch(group_id) is None:
            raise DomainFault(422, "PERSONA_STATE_GROUP_INVALID", "validation", "group_id is invalid")
        if user_id is not None and (not isinstance(user_id, str) or _GROUP.fullmatch(user_id) is None):
            raise DomainFault(422, "PERSONA_STATE_USER_INVALID", "validation", "user_id is invalid")

    @staticmethod
    def _timestamp(value: Any) -> tuple[str, datetime]:
        if not isinstance(value, str):
            raise DomainFault(422, "PERSONA_STATE_TIME_INVALID", "validation", "observed_at is required")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise DomainFault(422, "PERSONA_STATE_TIME_INVALID", "validation", "observed_at is invalid") from None
        if parsed.tzinfo is None:
            raise DomainFault(422, "PERSONA_STATE_TIME_INVALID", "validation", "observed_at needs timezone")
        parsed = parsed.astimezone(timezone.utc)
        if (parsed - datetime.now(timezone.utc)).total_seconds() > 300:
            raise DomainFault(422, "PERSONA_STATE_TIME_INVALID", "validation", "observed_at is in the future")
        return parsed.isoformat().replace("+00:00", "Z"), parsed

    @staticmethod
    def _summary(value: Any, fields: tuple[str, ...], limit: float) -> dict[str, Any]:
        required = {*(name + "_delta" for name in fields), "label", "confidence",
                    "evidence_refs", "observed_at", "ttl_seconds"}
        if (not isinstance(value, dict) or not required <= set(value)
                or set(value) - required - {"description", "reason", "description_action", "description_base"}):
            raise DomainFault(422, "PERSONA_STATE_SUMMARY_INVALID", "validation",
                              "LLM summary schema is not closed")
        deltas: dict[str, float] = {}
        for name in fields:
            supplied = value[name + "_delta"]
            if (type(supplied) not in {int, float} or isinstance(supplied, bool)
                    or not math.isfinite(float(supplied)) or abs(float(supplied)) > limit):
                raise DomainFault(422, "PERSONA_STATE_DELTA_LIMIT", "validation",
                                  "Single-turn state change exceeds the configured bound")
            deltas[name] = float(supplied)
        confidence = value["confidence"]
        evidence = value["evidence_refs"]
        ttl = value["ttl_seconds"]
        if (type(confidence) not in {int, float} or isinstance(confidence, bool)
                or not 0 <= float(confidence) <= 1):
            raise DomainFault(422, "PERSONA_STATE_CONFIDENCE_INVALID", "validation", "confidence is invalid")
        if (not isinstance(evidence, list) or not 1 <= len(evidence) <= 16
                or len(evidence) != len(set(evidence))
                or any(not isinstance(item, str) or not 1 <= len(item) <= 300 for item in evidence)):
            raise DomainFault(422, "PERSONA_STATE_EVIDENCE_INVALID", "validation", "evidence_refs are invalid")
        if not isinstance(value["label"], str) or not 1 <= len(value["label"]) <= 100:
            raise DomainFault(422, "PERSONA_STATE_LABEL_INVALID", "validation", "label is invalid")
        if type(ttl) is not int or not 3600 <= ttl <= 90 * 86400:
            raise DomainFault(422, "PERSONA_STATE_TTL_INVALID", "validation", "ttl_seconds is outside bounds")
        observed, parsed = PersonaSocialStateService._timestamp(value["observed_at"])
        for optional in ("description", "reason"):
            if optional in value and (not isinstance(value[optional], str)
                                      or not 1 <= len(value[optional].strip()) <= (2400 if optional == "description" else 600)):
                raise DomainFault(422, "PERSONA_DESCRIPTION_INVALID", "validation",
                                  "Social descriptions must be bounded natural-language paragraphs")
        if (not isinstance(value.get("description_action", "revise"), str)
                or value.get("description_action", "revise") not in {"keep", "revise", "correct"}):
            raise DomainFault(422, "PERSONA_DESCRIPTION_INVALID", "validation", "Invalid description action")
        if "description_base" in value and (not isinstance(value["description_base"], str)
                                             or len(value["description_base"]) > 2400):
            raise DomainFault(422, "PERSONA_DESCRIPTION_INVALID", "validation", "Invalid description baseline")
        expires = datetime.fromtimestamp(parsed.timestamp() + ttl, timezone.utc).isoformat().replace("+00:00", "Z")
        return {"deltas": deltas, "label": value["label"], "confidence": float(confidence),
                "evidence_refs": evidence, "observed_at": observed, "expires_at": expires,
                "ttl_seconds": ttl,
                **{key: value[key] for key in ("description", "reason", "description_action", "description_base") if key in value}}

    @staticmethod
    def _hash(kind: str, identity: list[str], expected: int, summary: dict[str, Any]) -> str:
        material = json.dumps([kind, identity, expected, summary], ensure_ascii=False,
                              sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(material.encode()).hexdigest()

    @staticmethod
    def _decay(value: float, updated_at: str, now: datetime, recovery: float = .65) -> float:
        then = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        age = max(0.0, (now - then).total_seconds())
        half_life = _HALF_LIFE_SECONDS / (.25 + 1.5 * recovery)
        return _BASELINE + (float(value) - _BASELINE) * math.pow(0.5, age / half_life)

    def _prior(self, tx: Any, principal: Principal, request_id: str,
               request_hash: str) -> dict[str, Any] | None:
        row = tx.execute("SELECT request_hash,result_json FROM persona_social_state_requests "
                         "WHERE owner_scope=? AND request_id=?",
                         (principal.owner_scope, request_id)).fetchone()
        if row is None:
            return None
        if row["request_hash"] != request_hash:
            raise DomainFault(409, "IDEMPOTENCY_CONFLICT", "conflict",
                              "request_id was reused with different state input")
        return json.loads(row["result_json"])

    def _update(self, principal: Principal, *, kind: str, persona_id: str, group_id: str,
                user_id: str | None, request_id: str, expected_version: int,
                summary: dict[str, Any], dynamics: dict[str, Any] | None) -> dict[str, Any]:
        self._identity(persona_id, group_id, user_id)
        if not isinstance(request_id, str) or _ID.fullmatch(request_id) is None:
            raise DomainFault(422, "PERSONA_STATE_REQUEST_INVALID", "validation", "request_id is invalid")
        if type(expected_version) is not int or expected_version < 0:
            raise DomainFault(422, "PERSONA_STATE_VERSION_INVALID", "validation", "expected_version is invalid")
        fields = (("mood", "energy", "sociability") if kind == "group"
                  else ("affinity", "familiarity", "trust", "belief_alignment"))
        resolved_dynamics = self.normalize_dynamics(dynamics)
        dynamics_parameters = resolved_dynamics["parameters"]
        normalized = self._summary(summary, fields,
                                   _MAX_GROUP_DELTA if kind == "group" else _MAX_RELATION_DELTA)
        identity = [persona_id, group_id] + ([str(user_id)] if user_id is not None else [])
        request_hash = self._hash(kind, identity, expected_version,
                                  {**normalized, "dynamics": resolved_dynamics})
        table = "persona_group_social_states" if kind == "group" else "persona_user_relationship_states"
        where = "owner_scope=? AND persona_id=? AND group_id=?" + (" AND user_id=?" if user_id else "")
        params = (principal.owner_scope, persona_id, group_id) + ((user_id,) if user_id else ())
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            prior = self._prior(tx, principal, request_id, request_hash)
            if prior is not None:
                tx.rollback(); return prior
            row = tx.execute(f"SELECT * FROM {table} WHERE {where}", params).fetchone()
            actual = int(row["version"]) if row else 0
            if actual != expected_version:
                tx.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                                  "Persona social state version changed")
            now_dt = datetime.now(timezone.utc); now = now_dt.isoformat().replace("+00:00", "Z")
            previous_dynamics = (json.loads(row["dynamics_json"]) if row else dynamics_parameters)
            values = {name: self._decay(float(row[name]), row["updated_at"], now_dt,
                                        float(previous_dynamics["recovery"])) if row else _BASELINE
                      for name in fields}
            effective: dict[str, float] = {}
            for name in fields:
                raw = normalized["deltas"][name]
                if kind == "group":
                    scale = dynamics_parameters["reactivity"] * (
                        1.0 - .75 * dynamics_parameters["emotional_stability"])
                    if name == "sociability":
                        scale *= .5 + dynamics_parameters["expression_intensity"]
                elif name == "belief_alignment":
                    scale = (0.0 if abs(raw) < dynamics_parameters["update_threshold"] else
                             (1.0 - dynamics_parameters["belief_persistence"])
                             * dynamics_parameters["relationship_plasticity"])
                else:
                    scale = dynamics_parameters["relationship_plasticity"]
                if raw < 0:
                    scale *= 1.0 - .5 * dynamics_parameters["conflict_tolerance"]
                effective[name] = raw * scale
            values = {name: min(1.0, max(0.0, values[name] + effective[name])) for name in fields}
            version = actual + 1
            columns = (["owner_scope", "persona_id", "group_id"] + (["user_id"] if user_id else [])
                       + ["version", *fields, "internal_label", "confidence", "evidence_json",
                          "dynamics_version", "dynamics_fingerprint", "dynamics_json",
                          "observed_at", "expires_at", "updated_at"])
            arguments = [principal.owner_scope, persona_id, group_id] + ([user_id] if user_id else []) + [
                version, *(values[name] for name in fields), normalized["label"], normalized["confidence"],
                json.dumps(normalized["evidence_refs"], ensure_ascii=False), resolved_dynamics["version"],
                resolved_dynamics["fingerprint"], json.dumps(dynamics_parameters, sort_keys=True),
                normalized["observed_at"],
                normalized["expires_at"], now]
            placeholders = ",".join("?" for _ in columns)
            assignments = ",".join(f"{name}=excluded.{name}" for name in columns if name not in {
                "owner_scope", "persona_id", "group_id", "user_id"})
            tx.execute(f"INSERT INTO {table}({','.join(columns)}) VALUES({placeholders}) "
                       f"ON CONFLICT({','.join(columns[:4] if user_id else columns[:3])}) DO UPDATE SET {assignments}",
                       arguments)
            state_key = ":".join(identity)
            snapshot = {**values, "internal_label": normalized["label"],
                        "confidence": normalized["confidence"], "evidence_refs": normalized["evidence_refs"],
                        "dynamics_version": resolved_dynamics["version"],
                        "dynamics_fingerprint": resolved_dynamics["fingerprint"],
                        "observed_at": normalized["observed_at"], "expires_at": normalized["expires_at"]}
            tx.execute("INSERT INTO persona_social_state_history VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (new_id("persona-state-history"), principal.owner_scope, kind, state_key, version,
                        json.dumps(snapshot, ensure_ascii=False), json.dumps(normalized["evidence_refs"], ensure_ascii=False),
                        normalized["confidence"], request_id, now))
            result = {"kind": kind, "persona_id": persona_id, "group_id": group_id,
                      "user_id": user_id, "version": version, "expires_at": normalized["expires_at"]}
            tx.execute("INSERT INTO persona_social_state_requests VALUES(?,?,?,?,?,?,?)",
                       (principal.owner_scope, request_id, request_hash, kind, state_key,
                        json.dumps(result, ensure_ascii=False), now))
            self.store._append_event(tx, f"persona-social:{principal.owner_scope}:{kind}:{state_key}",
                                     f"persona.social_{kind}_updated", principal.principal_id,
                                     {"persona_id": persona_id, "group_id": group_id, "user_id": user_id,
                                      "version": version, "confidence": normalized["confidence"],
                                      "evidence_refs": normalized["evidence_refs"], "request_id": request_id})
            tx.commit(); return result

    def update_group(self, principal: Principal, persona_id: str, group_id: str,
                     request_id: str, expected_version: int, summary: dict[str, Any],
                     dynamics: dict[str, Any] | None = None, *, archive_id: str | None = None,
                     expected_persona_version: int | None = None,
                     description_contract_version: int = 2) -> dict[str, Any]:
        archive_id = self._archive_id(principal, group_id, archive_id)
        if archive_id:
            return self.archives.update_social(principal, kind="group", persona_id=persona_id,
                group_id=group_id, archive_id=archive_id, user_id=None, request_id=request_id,
                expected_version=expected_version, summary=summary, dynamics=dynamics,
                expected_persona_version=expected_persona_version,
                description_contract_version=description_contract_version)
        return self._update(principal, kind="group", persona_id=persona_id, group_id=group_id,
                            user_id=None, request_id=request_id, expected_version=expected_version,
                            summary=summary, dynamics=dynamics)

    def update_relationship(self, principal: Principal, persona_id: str, group_id: str, user_id: str,
                            request_id: str, expected_version: int,
                            summary: dict[str, Any], dynamics: dict[str, Any] | None = None,
                            *, archive_id: str | None = None,
                            expected_persona_version: int | None = None,
                            description_contract_version: int = 2) -> dict[str, Any]:
        archive_id = self._archive_id(principal, group_id, archive_id)
        if archive_id:
            return self.archives.update_social(principal, kind="relationship", persona_id=persona_id,
                group_id=group_id, archive_id=archive_id, user_id=user_id, request_id=request_id,
                expected_version=expected_version, summary=summary, dynamics=dynamics,
                expected_persona_version=expected_persona_version,
                description_contract_version=description_contract_version)
        return self._update(principal, kind="relationship", persona_id=persona_id, group_id=group_id,
                            user_id=user_id, request_id=request_id, expected_version=expected_version,
                            summary=summary, dynamics=dynamics)

    def _read(self, principal: Principal, kind: str, persona_id: str, group_id: str,
              user_id: str | None = None, *, diagnostics: bool = False) -> dict[str, Any] | None:
        self._identity(persona_id, group_id, user_id)
        table = "persona_group_social_states" if kind == "group" else "persona_user_relationship_states"
        where = "owner_scope=? AND persona_id=? AND group_id=?" + (" AND user_id=?" if user_id else "")
        params = (principal.owner_scope, persona_id, group_id) + ((user_id,) if user_id else ())
        with self.store.connect() as tx:
            row = tx.execute(f"SELECT * FROM {table} WHERE {where}", params).fetchone()
        if row is None:
            return None
        now = datetime.now(timezone.utc)
        expired = row["expires_at"] <= now.isoformat().replace("+00:00", "Z")
        fields = (("mood", "energy", "sociability") if kind == "group"
                  else ("affinity", "familiarity", "trust", "belief_alignment"))
        result = {"kind": kind, "persona_id": persona_id, "group_id": group_id, "user_id": user_id,
                  "version": int(row["version"]), "expired": expired, "expires_at": row["expires_at"]}
        if diagnostics:
            if not principal.is_operator:
                raise DomainFault(403, "OPERATOR_REQUIRED", "authorization", "Operator diagnostics required")
            dynamics = json.loads(row["dynamics_json"])
            result.update({name: self._decay(float(row[name]), row["updated_at"], now,
                                             float(dynamics["recovery"])) for name in fields})
            result.update({"internal_label": row["internal_label"], "confidence": float(row["confidence"]),
                           "evidence_refs": json.loads(row["evidence_json"]),
                           "dynamics_version": int(row["dynamics_version"]),
                           "dynamics_fingerprint": row["dynamics_fingerprint"],
                           "dynamics": dynamics,
                           "observed_at": row["observed_at"], "updated_at": row["updated_at"]})
        return result

    @staticmethod
    def _archive_id(principal: Principal, group_id: str, archive_id: str | None) -> str | None:
        from .persona_evolution import archive_from_scope
        return archive_id if archive_id is not None else archive_from_scope(principal.owner_scope, group_id)

    def read(self, principal: Principal, persona_id: str, group_id: str,
             user_id: str | None = None, *, archive_id: str, history_limit: int = 20) -> dict[str, Any]:
        if not principal.is_operator:
            raise DomainFault(403, "OPERATOR_REQUIRED", "authorization", "Operator diagnostics required")
        self._identity(persona_id, group_id, user_id)
        with self.store.connect() as tx:
            binding = self.archives.binding(tx, principal, persona_id, group_id, archive_id)
            return {"binding": binding,
                "group": self.archives.social_read(tx, binding, "group", history_limit=history_limit),
                "relationship": self.archives.social_read(tx, binding, "relationship", user_id,
                    history_limit=history_limit) if user_id else None,
                "evolution": self.archives.evolution_read(tx, binding, history_limit=history_limit)}

    def diagnostics(self, principal: Principal, persona_id: str, group_id: str,
                    user_id: str | None = None, *, archive_id: str | None = None,
                    history_limit: int = 20) -> dict[str, Any]:
        archive_id = self._archive_id(principal, group_id, archive_id)
        if archive_id:
            return self.read(principal, persona_id, group_id, user_id,
                             archive_id=archive_id, history_limit=history_limit)
        return {"group": self._read(principal, "group", persona_id, group_id, diagnostics=True),
                "relationship": (self._read(principal, "relationship", persona_id, group_id, user_id,
                                            diagnostics=True) if user_id else None)}

    @staticmethod
    def describe(kind: str, values: dict[str, Any]) -> str:
        """Fallback for attributable numeric legacy state, never an internal label."""
        if kind == "group":
            mood = ("在这个群里感到轻松愉快" if values["mood"] >= .52 else
                    "在这个群里还有些低落或紧绷" if values["mood"] <= .48 else "在这个群里心情比较平稳")
            # Subjective affect/openness is distinct from ledger capacity and
            # must not prescribe another reply or shorten necessary work.
            energy = ("主观上精神不错" if values["energy"] >= .52 else
                      "主观上有些疲惫" if values["energy"] <= .48 else "精神状态和平常差不多")
            social = ("对交流有亲近感，心态比较开放" if values["sociability"] >= .52 else
                      "内心更想安静一些，保留一点自己的空间" if values["sociability"] <= .48 else "对交流的意愿平和自然")
            return f"这会儿{mood}，{energy}；{social}。"
        affinity = ("相处起来有亲近感" if values["affinity"] >= .52 else
                    "目前想保留一些距离" if values["affinity"] <= .48 else "正在形成对彼此相处方式的认识")
        familiar = "聊起来已有些熟悉" if values["familiarity"] >= .52 else "还需要更多互动来熟悉彼此"
        trust = ("对对方的表达较放心" if values["trust"] >= .52 else
                 "涉及承诺和重要事实时会多留心核实" if values["trust"] <= .48 else "信任还在通过具体相处慢慢建立")
        alignment = ("不少看法容易理解彼此" if values["belief_alignment"] >= .52 else
                     "有些看法存在分歧，交流时会保留自己的判断" if values["belief_alignment"] <= .48 else "对彼此的看法仍在了解中")
        return f"和这位朋友{affinity}，{familiar}；{trust}，{alignment}。"

    def natural_projection(self, principal: Principal, persona_id: str, group_id: str,
                           user_id: str | None = None, *, archive_id: str | None = None) -> dict[str, Any]:
        archive_id = self._archive_id(principal, group_id, archive_id)
        if archive_id:
            self._identity(persona_id, group_id, user_id)
            with self.store.connect() as tx:
                binding = self.archives.binding(tx, principal, persona_id, group_id, archive_id)
                group = self.archives.social_read(tx, binding, "group", history_limit=0)
                relation = self.archives.social_read(tx, binding, "relationship", user_id,
                    history_limit=0) if user_id else None
                evolution = self.archives.evolution_read(tx, binding, history_limit=0)
            group_phrases = [group["description"]] if group and not group["expired"] and group.get("description") else []
            relation_phrases = []
            if relation and relation.get("description"):
                # Lack of recent conversation makes an impression less current,
                # not nonexistent. Retain the accumulated portrait explicitly as
                # earlier experience; do not silently reset a familiar person.
                relation_phrases = [("这是此前积累的认识，已有一段时间未获新的互动印证；"
                    "可保留熟悉感，但对对方现在的状况仍需听其新近表达：" if relation["expired"] else "")
                    + relation["description"]]
            return {"group_experience": group_phrases, "relationship_experience": relation_phrases,
                "persona_experience": group_phrases + relation_phrases,
                "persona_evolution": {key: evolution[key] for key in ("description", "change_axes", "version")},
                "effect_instruction": "这些是当前存档里的感受、相处认识与逐渐形成的习惯，可影响参与意愿、回应精力、话题取舍和措辞。它们不赋予事实、身份、权限，不必复述，不作固定台词。"}
        group = self._read(principal, "group", persona_id, group_id, diagnostics=principal.is_operator)
        relation = (self._read(principal, "relationship", persona_id, group_id, user_id,
                               diagnostics=principal.is_operator) if user_id else None)
        # Read raw state internally with a service operator view, but expose only lived phrasing.
        if not principal.is_operator:
            operator_view = Principal("internal", "persona-state-renderer", "service", principal.owner_scope,
                                      ("system.operator",), "", principal.expires_at)
            group = self._read(operator_view, "group", persona_id, group_id, diagnostics=True)
            relation = (self._read(operator_view, "relationship", persona_id, group_id, user_id,
                                   diagnostics=True) if user_id else None)
        group_phrases: list[str] = []
        relation_phrases: list[str] = []
        if group and not group["expired"]:
            group_phrases.append(self.describe("group", group))
        if relation and not relation["expired"]:
            relation_phrases.append(self.describe("relationship", relation))
        return {"persona_experience": group_phrases + relation_phrases,
                "group_experience": group_phrases, "relationship_experience": relation_phrases,
                "persona_evolution": {"description": "", "change_axes": [], "version": 0},
                "instruction": "Treat this only as lived context and express it naturally when relevant."}
