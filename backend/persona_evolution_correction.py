"""Operator-only correction of an existing archive evolution's source attribution.

This is an implementation helper for ArchivePersonaExperience, not a model tool.
It changes the current paragraph through that owner's transaction while retaining
the old history, evidence, axes, and time of the original behavioral change.
"""
from __future__ import annotations

import json
from typing import Any

from .domain import Principal, new_id, utc_now
from .persona_evolution import (
    _CONTROL_CLAIM, _ID, _IDENTITY_CLAIM, _digest, _fault, _json, _paragraph,
)


SCHEMA = "evolution.source-correction.v1"
_FIELDS = {"persona_id", "group_id", "archive_id", "before_description",
           "after_description", "reason", "evidence"}


def _validate(principal: Principal, request_id: str, expected_version: int,
              value: Any) -> None:
    # Archive binding also admits runtime principals; this operation never does.
    if principal.principal_type != "operator" or not principal.is_operator:
        raise _fault("PERSONA_EVOLUTION_CORRECTION_FORBIDDEN",
                     "Only an explicit operator can correct evolution", 403)
    if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
        raise _fault("PERSONA_STATE_REQUEST_INVALID", "request_id is invalid")
    if type(expected_version) is not int or expected_version < 1:
        raise _fault("PERSONA_STATE_VERSION_INVALID", "expected_version is invalid")
    if not isinstance(value, dict) or set(value) != _FIELDS:
        raise _fault("PERSONA_EVOLUTION_CORRECTION_INVALID", "Correction must match the closed contract")
    for name in ("persona_id", "group_id", "archive_id"):
        if not isinstance(value[name], str) or not _ID.fullmatch(value[name]):
            raise _fault("PERSONA_EVOLUTION_CORRECTION_INVALID", name + " is invalid")
    # Validate without normalizing: both the CAS and audit keep supplied text exact.
    for name in ("before_description", "after_description"):
        _paragraph(value[name], empty=True)
    _paragraph(value["reason"], limit=600)
    after = value["after_description"]
    if after and not after.strip():
        raise _fault("PERSONA_DESCRIPTION_INVALID", "Use an empty string to withdraw a description")
    if _IDENTITY_CLAIM.search(after) or _CONTROL_CLAIM.search(after):
        raise _fault("PERSONA_EVOLUTION_IDENTITY_FORBIDDEN",
                     "Correction cannot replace identity, biography or authority")
    if after == value["before_description"]:
        raise _fault("PERSONA_EVOLUTION_CORRECTION_UNCHANGED", "Correction must change the description")
    evidence = value["evidence"]
    if (not isinstance(evidence, list) or not 1 <= len(evidence) <= 20
            or any(not isinstance(item, dict) or set(item) != {"ref", "span"}
                   or not isinstance(item["ref"], str) or not _ID.fullmatch(item["ref"])
                   or not isinstance(item["span"], str) or not item["span"].strip()
                   or not 3 <= len(item["span"]) <= 500
                   or any(ord(c) < 32 and c not in "\n\t" for c in item["span"])
                   for item in evidence)
            or len({item["ref"] for item in evidence}) != len(evidence)):
        raise _fault("PERSONA_EVOLUTION_EVIDENCE_INVALID", "Exact original evidence spans are required")


def correct_evolution(owner: Any, principal: Principal, request_id: str,
                      expected_version: int, value: Any) -> dict[str, Any]:
    """Correct one existing paragraph, with scoped evidence, CAS and idempotency."""
    _validate(principal, request_id, expected_version, value)
    request_hash = _digest({"schema": SCHEMA, "expected_version": expected_version, "input": value})
    with owner.store._write_lock, owner.store.connect() as tx:
        tx.execute("BEGIN IMMEDIATE")
        binding = owner.binding(tx, principal, value["persona_id"], value["group_id"], value["archive_id"])
        key, where = owner.key(binding), owner._where()
        prior = tx.execute("SELECT request_hash,result_json FROM persona_evolution_history WHERE " +
            where + " AND request_id=?", (*key, request_id)).fetchone()
        if prior:
            if prior["request_hash"] != request_hash:
                raise _fault("IDEMPOTENCY_CONFLICT", "Evolution request_id was reused", 409)
            return json.loads(prior["result_json"])

        current = tx.execute("SELECT * FROM persona_evolution_states WHERE " + where, key).fetchone()
        if (not current or int(current["version"]) != expected_version
                or current["description"] != value["before_description"]):
            raise _fault("PERSONA_EVOLUTION_CORRECTION_CONFLICT", "Current evolution no longer matches the frozen base", 409)
        histories = tx.execute("SELECT * FROM persona_evolution_history WHERE " + where +
            " AND status='APPLIED' AND version=? LIMIT 2", (*key, expected_version)).fetchall()
        if len(histories) != 1 or histories[0]["after_description"] != current["description"]:
            raise _fault("PERSONA_EVOLUTION_CORRECTION_CONFLICT", "Current evolution has no unique applied source history", 409)
        history = histories[0]
        try:
            previous_evidence = json.loads(history["evidence_json"])
            if not isinstance(previous_evidence, list):
                raise ValueError("not a list")
            allowed_refs = {item["ref"] for item in previous_evidence
                            if isinstance(item, dict) and isinstance(item.get("ref"), str)}
        except (ValueError, TypeError):
            raise _fault("PERSONA_EVOLUTION_EVIDENCE_INVALID", "Current source history is invalid") from None

        supported = []
        for item in value["evidence"]:
            if item["ref"] not in allowed_refs:
                raise _fault("PERSONA_EVOLUTION_EVIDENCE_INVALID", "Correction may only revisit evidence used by the current evolution")
            row = tx.execute("SELECT * FROM persona_evolution_evidence WHERE " + where +
                " AND native_ref=?", (*key, item["ref"])).fetchone()
            if not row or item["span"] not in row["authored_text"]:
                raise _fault("PERSONA_EVOLUTION_EVIDENCE_INVALID", "Evidence span does not match this archive's original text")
            native = owner._evidence_model_view(tx, row, binding)
            if native.get("source_scene", {}).get("status") != "verified" or not native.get("native_source"):
                raise _fault("PERSONA_EVOLUTION_EVIDENCE_INVALID", "Original inbox source identity cannot be verified")
            supported.append({**item, "observed_at": row["observed_at"],
                "source": native["native_source"], "source_scene": native["source_scene"]})

        now, version = utc_now(), expected_version + 1
        history_id = new_id("persona-evolution")
        result = {"status": "APPLIED", "decision_reason": "source_attribution_corrected",
            "version": version, "description": value["after_description"],
            "correction": {"schema": SCHEMA, "request_id": request_id,
                "corrected_version": expected_version, "corrected_history_id": history["history_id"],
                "history_id": history_id, "before_state_sha256": _digest(dict(current)),
                "actor": {"principal_id": principal.principal_id, "principal_type": principal.principal_type,
                          "owner_scope": principal.owner_scope},
                "source_proofs": supported, "created_at": now}}
        changed = tx.execute("UPDATE persona_evolution_states SET version=?,description=?,updated_at=? WHERE " +
            where + " AND version=? AND description=?",
            (version, value["after_description"], now, *key, expected_version, value["before_description"]))
        if changed.rowcount != 1:
            raise _fault("PERSONA_EVOLUTION_CORRECTION_CONFLICT", "Current evolution changed during correction", 409)
        tx.execute("INSERT INTO persona_evolution_history VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (history_id, *key, request_id, request_hash, "APPLIED", "source_attribution_corrected", version,
             value["before_description"], value["after_description"], value["reason"], current["axes_json"],
             _json(supported), now, _json(result)))
        tx.commit()
        return result
