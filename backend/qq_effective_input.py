"""Read-only projections of the existing native QQ input owner.

The inbox and interrupt journal remain authoritative. This module creates no
state owner: projections live in the existing runtime checkpoint/delivery plan
and are checked against their native sources at each side-effect boundary.
"""
from copy import deepcopy
import hashlib
import json

from .corpus_query import qq_corpus_query_text


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def _source(connection, owner_scope, handle_id, queue_seq, root_binding, envelope=None):
    row = connection.execute("SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?",
                             (handle_id, owner_scope)).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload_json"])
    if payload.get("recalled") is True:
        return None
    group = str(payload.get("group_id") or "")
    if (row["endpoint_id"] != root_binding["endpoint_id"]
            or str(row["bot_identity"]) != root_binding["bot_identity"]
            or group != root_binding["group"]):
        return None
    sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    from .qq_inbound_content import event_context, shared_cards, wallet_observation
    event = event_context(payload, row['payload_hash'])
    from .funding_update_events import event_for as funding_event_for
    event = funding_event_for(connection, row) or event
    sender_id = event['actor_id'] if event else str(payload.get("user_id") or sender.get("user_id") or "unknown")
    metadata = {"endpoint_id": row["endpoint_id"], "bot_identity": str(row["bot_identity"]),
                "group": group, "sender": sender_id, "sender_qq": sender_id,
                "sender_name": str(sender.get("card") or sender.get("nickname") or "未提供"),
                "message_id": str(payload.get("message_id") or row["message_key"]),
                "sent_at": payload.get("time"), "received_at": row["received_at"],
                "watermark": int(row["watermark"]),
                "message_kinds": [part.get("type") for part in payload.get("message") or [] if isinstance(part, dict)],
                "addressed_to": [], "reply_to": None}
    if event is not None:
        metadata['native_event'] = event
        metadata['message_id'] = str(row['message_key'])
        metadata['message_kinds'] = ['native_event']
    if (cards := shared_cards(payload)):
        metadata['shared_cards'] = cards
    if (wallet := wallet_observation(payload, row['payload_hash'])):
        metadata['wallet_observation'] = wallet
    for segment in ([] if metadata.get('native_event') else payload.get("message") or []):
        if not isinstance(segment, dict):
            continue
        data = segment.get("data") or {}
        if segment.get("type") == "at" and data.get("qq") is not None:
            metadata["addressed_to"].append(str(data["qq"]))
        elif segment.get("type") == "reply":
            metadata["reply_to"] = str(data.get("id") or data.get("message_id") or "") or None
    if payload.get("addressed_bot") is True and not metadata.get('native_event'):
        metadata["addressed_to"].append(root_binding["bot_identity"])
    # Source-resolution results belong to the admitted exact envelope. They
    # cannot change native identity, addressing, timestamp or source ownership.
    if isinstance(envelope, dict) and str(envelope.get("message_id") or "") == metadata["message_id"]:
        for key in ("archive_id", "reply_source_status", "current_media_source_status",
                    "current_media_failures", "media_artifacts", "replied_to_bot"):
            if key in envelope:
                metadata[key] = deepcopy(envelope[key])
    legacy_text = str(payload.get("raw_message") or payload.get("text")
                      or (payload.get("message") if isinstance(payload.get("message"), str) else "") or "")
    return {"source_handle_id": handle_id, "queue_seq": queue_seq,
            "message_id": metadata["message_id"], "watermark": metadata["watermark"],
            "source_sha256": hashlib.sha256(row["payload_json"].encode()).hexdigest(),
            "authored_text": qq_corpus_query_text(payload, legacy_text),
            "message_kinds": metadata['message_kinds'],
            "envelope": metadata}


def project(connection, owner_scope, handle_id, body, *, window=None, through_queue_seq=None):
    """Derive ordered task inputs; observation-only rows never become focus.

Only native sources already settled through qq_followups can supplement the
root. Calling this before an R2 adoption returns only the already-owned set;
R2 still receives unowned observations separately through its existing port.
"""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_inbox'").fetchone():
        return None
    row = connection.execute("SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?",
                             (handle_id, owner_scope)).fetchone()
    if row is None:
        return None
    root_payload = json.loads(row["payload_json"])
    binding = {"owner_scope": owner_scope, "handle_id": handle_id,
               "endpoint_id": row["endpoint_id"], "bot_identity": str(row["bot_identity"]),
               "group": str(root_payload.get("group_id") or "")}
    root = _source(connection, owner_scope, handle_id, 0, binding, body.get("envelope"))
    if root is None:
        return None
    rows = (connection.execute("SELECT * FROM interrupt_queue WHERE owner_scope=? AND handle_id=? ORDER BY queue_seq",
                               (owner_scope, handle_id)).fetchall()
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='interrupt_queue'").fetchone() else [])
    if through_queue_seq is not None:
        rows = [item for item in rows if int(item["queue_seq"]) <= through_queue_seq]
    accepted = []
    seen = {handle_id}
    for item in rows:
        if item["classification"] not in {"supplement", "change_goal"}:
            continue
        payload = json.loads(item["payload_json"])
        envelope = payload.get("envelope") or {}
        source = connection.execute(
            "SELECT q.handle_id FROM qq_inbox q JOIN qq_followups f ON f.followup_handle_id=q.handle_id "
            "AND f.owner_scope=q.owner_scope WHERE f.active_handle_id=? AND q.owner_scope=? "
            "AND q.endpoint_id=? AND q.bot_identity=? AND q.message_key=?",
            (handle_id, owner_scope, binding["endpoint_id"], binding["bot_identity"],
             str(envelope.get("message_id") or ""))).fetchone()
        if source is None or source["handle_id"] in seen:
            continue
        current = _source(connection, owner_scope, source["handle_id"], int(item["queue_seq"]), binding, envelope)
        if current is None:
            continue
        addressing = current["envelope"]
        # An accepted journal entry cannot launder a message explicitly sent
        # to somebody else into the current bot's reply target.
        if (addressing["addressed_to"] or addressing["reply_to"]) and not (
                binding["bot_identity"] in addressing["addressed_to"] or addressing.get("replied_to_bot") is True):
            continue
        current["classification"] = item["classification"]
        current["mode"] = item["mode"]
        accepted.append(current)
        seen.add(current["source_handle_id"])
    inputs = [root, *accepted]
    active_inputs = inputs
    for index, item in enumerate(inputs):
        if item.get("classification") == "change_goal" or item.get("mode") == "replace_constraints":
            active_inputs = inputs[index:]
    excluded = []
    observations = []
    for item in rows:
        if item["classification"] != "observation":
            continue
        observation_payload = json.loads(item["payload_json"])
        observed = observation_payload.get("native_observation") or {}
        source_id = observed.get("source_handle_id")
        if not source_id or source_id in seen:
            continue
        source = _source(connection, owner_scope, source_id, int(item["queue_seq"]), binding,
                         observation_payload.get("envelope"))
        if source is not None:
            excluded.append({key: source[key] for key in ("source_handle_id", "message_id", "watermark")})
            observations.append({"source_handle_id": source_id, "queue_seq": int(item["queue_seq"]),
                "message_id": source["message_id"], "watermark": source["watermark"],
                "message": source["authored_text"], "message_kinds": source["message_kinds"],
                "envelope": source["envelope"], "task_input": False,
                "act_target_eligible": False, "quote_target_eligible": False})
    focus = inputs[-1]
    fence = {"activation_epoch": (window or {}).get("activation_epoch"),
             "model_input_seq": max((int(item["queue_seq"]) for item in rows), default=0)}
    value = {"version": 1, "binding": binding, "input_fence": fence,
             "root_input": root, "accepted_inputs": accepted,
             "unadopted_observations": excluded,
             "observation_context": observations,
             "focus_source_id": focus["source_handle_id"],
             "context_watermark": max(item["watermark"] for item in inputs),
             "authored_query_text": focus["authored_text"],
             "task_authored_text": "\n".join(item["authored_text"] for item in active_inputs if item["authored_text"])}
    value["projection_sha256"] = _hash(value)
    return value


def focus(projection):
    if not isinstance(projection, dict):
        return None
    return next((item for item in [projection["root_input"], *projection["accepted_inputs"]]
                 if item["source_handle_id"] == projection["focus_source_id"]), None)


def pending_observations(connection, projection, *, limit=12):
    """Same-group context through the accepted source; never adopts a task."""
    if not projection:
        return []
    binding = projection["binding"]
    excluded = {projection["root_input"]["source_handle_id"]}
    excluded.update(v["source_handle_id"] for v in projection["accepted_inputs"])
    excluded.update(v["source_handle_id"] for v in projection.get("unadopted_observations", []))
    # Drive from live operation identities. A watermark-first inbox walk would
    # traverse every terminal source whenever fewer than limit remain pending.
    # The QQ schema owner installs both indexes. Pin the inbox handle lookup:
    # its scope/watermark index otherwise looks attractive even inside this
    # loop and would rescan the archive for each live operation.
    rows = connection.execute(
        "SELECT q.handle_id,q.payload_json,q.watermark,q.received_at "
        "FROM operations o INDEXED BY operations_qq_pending_v1 "
        "CROSS JOIN qq_inbox q INDEXED BY qq_inbox_handle_owner_v1 ON o.handle_id=q.handle_id "
        "AND o.owner_scope=q.owner_scope WHERE q.endpoint_id=? AND q.bot_identity=? AND q.owner_scope=? "
        "AND CAST(json_extract(q.payload_json,'$.group_id') AS TEXT)=? AND q.watermark<? "
        "AND COALESCE(json_extract(q.payload_json,'$.recalled'),0)!=1 "
        "AND o.status IN ('accepted','queued','running','waiting') ORDER BY q.watermark DESC LIMIT ?",
        (binding["endpoint_id"], binding["bot_identity"], binding["owner_scope"], binding["group"],
         projection["context_watermark"], max(1, int(limit)) + len(excluded))).fetchall()
    return list(reversed([dict(row) for row in rows if row["handle_id"] not in excluded][:limit]))


def target(projection, *, act_source_ids=None):
    """Resolve a legal act target; multiple selected targets imply no auto-quote."""
    if not projection:
        return None
    inputs = {item["source_handle_id"]: item
              for item in [projection["root_input"], *projection["accepted_inputs"]]}
    receipt = {"version": 1, "binding": projection["binding"],
               "input_fence": projection["input_fence"],
               "projection_sha256": projection["projection_sha256"]}
    if act_source_ids is not None:
        chosen = list(dict.fromkeys(act_source_ids))
        if len(chosen) != 1 or chosen[0] not in inputs:
            return {**receipt, "source_handle_id": None}
        current = inputs[chosen[0]]
    else:
        current = focus(projection)
    return {**receipt,
            "sender_qq": current["envelope"]["sender_qq"], "sent_at": current["envelope"]["sent_at"],
            **{key: current[key] for key in ("source_handle_id", "queue_seq", "message_id", "source_sha256")}}


def validate_target(connection, owner_scope, handle_id, body, receipt, *, window=None):
    if not isinstance(receipt, dict):
        return False
    current = project(connection, owner_scope, handle_id, body, window=window)
    if not current or receipt.get("projection_sha256") != current["projection_sha256"]:
        return False
    return target(current, act_source_ids=[receipt.get("source_handle_id")]) == receipt


def deduplicate_history(history, projection):
    """Keep the current tail as the single display of exact admitted messages."""
    if not projection:
        return history
    identities = {(str(item["envelope"]["group"]), str(item["message_id"]))
                  for item in [projection["root_input"], *projection["accepted_inputs"]]}
    identities.update((str(projection["binding"]["group"]), str(item["message_id"]))
                      for item in projection.get("unadopted_observations", []))
    result = []
    for message in history:
        metadata = {}
        if message.get("role") == "user":
            try:
                metadata = json.loads(str(message.get("content") or "").split("\n", 1)[0]).get("qq_message") or {}
            except (ValueError, TypeError, AttributeError):
                pass
        if (str(metadata.get("group_id")), str(metadata.get("message_id"))) not in identities:
            result.append(message)
    return result
