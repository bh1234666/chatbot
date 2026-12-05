"""QQ ingress adapter for the shared task/input owners.

This module owns no queue or task state. It joins the existing Store transaction
when binding a QQ turn or settling an observation accepted by the input owner.
"""
from __future__ import annotations

import hashlib
import json
import re

from .domain import DomainFault, utc_now


def participation_binding(connection, endpoint_id, group_id, endpoint_owner_scope):
    """Read the original group membership policy on the caller's connection."""
    if not group_id:
        return None
    rows = connection.execute(
        "SELECT owner_scope,channel_binding_json FROM group_memberships WHERE group_id=? AND status='JOINED'",
        (group_id,)).fetchall()
    for row in rows:
        try:
            binding = json.loads(row['channel_binding_json'] or '{}')
        except (TypeError,ValueError,json.JSONDecodeError):
            continue
        if (binding.get('endpoint_id') == endpoint_id and binding.get('active_archive_id')
                and binding.get('active_persona_id') and (row['owner_scope'] == endpoint_owner_scope
                    or endpoint_owner_scope.startswith(row['owner_scope'] + '/'))):
            return {**binding,'owner_scope':row['owner_scope']}
    return None


def durable_observation_source(connection, principal, target, binding, source_handle):
    """Resolve a plain-text candidate from native owners, never caller metadata."""
    from .model_balance import is_abandoned
    if is_abandoned(connection, source_handle) or is_abandoned(connection, target):
        raise DomainFault(409, 'INPUT_OBSERVATION_INVALID', 'concurrency', 'Abandoned replies cannot be adopted')
    row = connection.execute(
        "SELECT i.*,o.conversation_id,o.status operation_status,o.result_json operation_result_json FROM qq_inbox i JOIN operations o "
        "ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope WHERE i.handle_id=?",
        (source_handle,)).fetchone()
    original = connection.execute("SELECT watermark FROM qq_inbox WHERE handle_id=? AND owner_scope=?",
                                  (target, principal.owner_scope)).fetchone()
    if (row is None or original is None or source_handle == target
            or row["owner_scope"] != principal.owner_scope
            or row["conversation_id"] != binding["conversation_id"]
            or row["endpoint_id"] != binding["endpoint_id"] or row["bot_identity"] != binding["bot_identity"]
            or int(row["watermark"]) <= int(original[0])):
        raise DomainFault(409, "INPUT_OBSERVATION_INVALID", "concurrency", "Observation source binding differs")
    payload = json.loads(row["payload_json"] or "{}")
    sender_data = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    sender = str(payload.get("user_id") or sender_data.get("user_id") or "")
    if (payload.get("recalled") is True or str(payload.get("group_id") or "") != binding["group_id"]
            or sender != binding["participant_id"] or sender == binding["bot_identity"]):
        raise DomainFault(409, "INPUT_OBSERVATION_INVALID", "concurrency", "Observation participant or group differs")
    parts = payload.get("message")
    addressed, reply_to, unprepared = [], None, bool(payload.get("media"))
    if isinstance(parts, list):
        texts = []
        for part in parts:
            if not isinstance(part, dict) or part.get("type") not in {"text", "at", "reply"}:
                unprepared = True
                continue
            data = part.get("data") if isinstance(part.get("data"), dict) else {}
            if part["type"] == "text": texts.append(str(data.get("text") or ""))
            elif part["type"] == "at": addressed.append(str(data.get("qq") or ""))
            else: reply_to = str(data.get("id") or data.get("message_id") or "") or None
        message = "".join(texts).strip()
    else:
        message = str(payload.get("raw_message") or payload.get("text") or parts or "").strip()
        if "[CQ:" in message:
            message = re.sub(r"\[CQ:[^\]]*\]", "[尚未解析的消息片段]", message)
            unprepared = True
    if not message and (unprepared or reply_to):
        message = "[后续消息包含尚未准备的媒体或引用]"
    if not message:
        raise DomainFault(409, "INPUT_OBSERVATION_UNPREPARED", "concurrency", "Observation has no prepared plain text")
    if payload.get("addressed_bot") is True: addressed.append(binding["bot_identity"])
    envelope = {"endpoint_id": row["endpoint_id"], "bot_identity": row["bot_identity"],
        "archive_id": binding["archive_id"], "sender_qq": sender, "sender": sender,
        "sender_name": str(sender_data.get("card") or sender_data.get("nickname") or "未提供")[:200],
        "group": binding["group_id"], "message_id": str(payload.get("message_id") or row["message_key"]),
        "watermark": int(row["watermark"]), "sent_at": payload.get("time"),
        "addressed_to": list(dict.fromkeys(addressed)), "reply_to": reply_to,
        "current_media_source_status": "unprepared" if unprepared else "not_applicable",
        "reply_source_status": "unresolved" if reply_to else "not_applicable",
        "client_message_id": f"qq:{row['endpoint_id']}:{row['bot_identity']}:{row['message_key']}"}
    return {"row": row, "message": message, "envelope": envelope,
            "source_handle_id": source_handle,
            "adoptable": not unprepared and reply_to is None
                         and all(value == binding["bot_identity"] for value in addressed),
            "source_sha256": hashlib.sha256(str(row["payload_json"]).encode()).hexdigest()}


def observe_preparation(store, interrupts, principal, source_handle, target):
    """Observe without merging or terminating the source operation."""
    with store._write_lock, store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        window = interrupts.input_window(principal, target, connection=db)
        if window is None or window["phase"] not in {"PREPARING", "DECIDING"}:
            return False
        try:
            source = durable_observation_source(db, principal, target, window["binding"], source_handle)
            if source["row"]["operation_status"] != "accepted": return False
            interrupts.enqueue(principal, target, {"message": source["message"],
                "client_message_id": "observation:" + source["envelope"]["client_message_id"],
                "classification": "observation", "mode": "append", "envelope": source["envelope"],
                "native_observation": {key: source[key] for key in ("source_handle_id", "source_sha256", "adoptable")}},
                connection=db)
        except DomainFault as exc:
            if exc.code in {"INPUT_OBSERVATION_UNPREPARED", "INPUT_OBSERVATION_INVALID",
                            "INPUT_WINDOW_CLOSED", "INPUT_WINDOW_STALE"}:
                db.rollback()
                return False
            raise
        db.commit()
    return True



def preparation_observation_disposition(store, interrupts, principal, source_handle, *, connection=None):
    """Release an offered input once the owner cannot select it in this decision.

    Original durable observations remain evidence, never a source disposition.
    Recheck inside the independent claim transaction before admitting providers.
    """
    if connection is None:
        with store.connect() as db:
            db.execute('BEGIN')
            return preparation_observation_disposition(store, interrupts, principal, source_handle, connection=db)
    db = connection
    row = db.execute("SELECT i.*,o.status operation_status,o.result_json operation_result_json "
        "FROM qq_inbox i JOIN operations o ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope "
        "WHERE i.handle_id=? AND i.owner_scope=?", (source_handle, principal.owner_scope)).fetchone()
    if row is None:
        return None
    client_id = f"observation:qq:{row['endpoint_id']}:{row['bot_identity']}:{row['message_key']}"
    prior = db.execute("SELECT q.handle_id,q.payload_json,q.queue_seq,o.status FROM interrupt_queue q "
        "LEFT JOIN operations o ON o.handle_id=q.handle_id AND o.owner_scope=q.owner_scope "
        "WHERE q.owner_scope=? AND q.client_message_id=? AND q.classification='observation' "
        "ORDER BY q.created_at,q.handle_id", (principal.owner_scope, client_id)).fetchall()
    source_hash = hashlib.sha256(str(row['payload_json']).encode()).hexdigest()
    matching = [item for item in prior if
        (json.loads(item['payload_json']).get('native_observation') or {}).get('source_handle_id') == source_handle
        and (json.loads(item['payload_json']).get('native_observation') or {}).get('source_sha256') == source_hash]
    if not matching:
        return None
    if not source_independently_claimable(db, {'source_handle_id':source_handle,'row':row}):
        return {'status':'INELIGIBLE'}
    for item in matching:
        window = interrupts.input_window(principal, item['handle_id'], connection=db)
        if (item['status'] not in {'completed','failed','canceled'} or window is None or window['phase'] != 'CLOSED'):
            # Media, unresolved quotes and foreign mentions cannot be adopted
            # by this owner even before its model decision. Resolve that fact
            # from the native payload and current binding, not queued metadata.
            if window is not None:
                try:
                    source = durable_observation_source(
                        db, principal, item['handle_id'], window['binding'], source_handle)
                except DomainFault:
                    source = None
                if (source is not None and source['source_sha256'] == source_hash
                        and source['adoptable'] is False):
                    continue
            # A late observation outside an already frozen R2 catalogue cannot
            # be selected by that decision. Claim it independently now; the
            # existing claim transaction and adoption guards arbitrate races.
            frozen = db.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?',
                (principal.owner_scope, item['handle_id'])).fetchone()
            catalog = (json.loads(frozen[0]).get('_r2_handoff_catalog') or {}) if frozen else {}
            scoped = catalog.get('source_scope')
            late = (window is not None and window['phase'] == 'DECIDING'
                and catalog.get('catalog_id') and isinstance(scoped, list)
                and catalog.get('snapshot') == {k:window[k] for k in ('version','activation_epoch','model_input_seq')}
                and item['queue_seq'] > window['model_input_seq']
                and source_handle not in scoped)
            settled = (window is not None and window['phase'] in {'EXECUTING','FINALIZING'}
                and item['status'] in {'accepted','running'})
            if not late and not settled:
                return {'status':'WAITING','target_handle_id':item['handle_id']}
    return {'status':'INDEPENDENT'}


def source_independently_claimable(connection, source):
    source_id = source["source_handle_id"]
    from .model_balance import is_abandoned
    if is_abandoned(connection, source_id):
        return False
    row = source['row']
    eligible = row['operation_status'] == 'accepted'
    if row['operation_status'] == 'completed':
        # An observation-only ingress has finished receiving context, not
        # executed a task. Its original admission may still authorize an
        # existing task to select that context. No general terminal operation
        # or already rendered message receives this exception.
        result = json.loads(row['operation_result_json'] or '{}')
        admission_row = connection.execute("SELECT payload_json FROM domain_events WHERE stream_id=? "
            "AND event_type='qq.normalized_observation_admitted' ORDER BY stream_seq DESC LIMIT 1",
            ('operation:' + source_id,)).fetchone()
        admission = json.loads(admission_row[0]) if admission_row else {}
        eligible = (result.get('classification') == 'observed_policy_only'
            and result.get('automatic_real_provider_calls') == 0
            and admission.get('activation_permitted') is False
            and admission.get('active_input_permitted') is True
            and bool(admission.get('decision_id')))
    state = connection.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE handle_id=?',
                               (source_id,)).fetchone()
    lifecycle = ((json.loads(state[0]).get('interrupt_runtime') or {}).get('input_lifecycle') or {}) if state else {}
    return (eligible and lifecycle.get('communication_role') != 'message'
        and not connection.execute("SELECT 1 FROM qq_turn_leases WHERE handle_id=? AND status='ACTIVE'", (source_id,)).fetchone()
        and not connection.execute("SELECT 1 FROM runtime_checkpoints WHERE handle_id=?", (source_id,)).fetchone()
        and not connection.execute("SELECT 1 FROM qq_followups WHERE followup_handle_id=?", (source_id,)).fetchone()
        and not connection.execute("SELECT 1 FROM qq_runtime_deliveries WHERE handle_id=?", (source_id,)).fetchone()
        and not connection.execute("SELECT 1 FROM tool_executions WHERE handle_id=?", (source_id,)).fetchone())


def observation_decision_candidates(store, interrupts, principal, target, entries):
    """Refresh source availability for R2; its journal is not live authority."""
    candidates = []
    with store.connect() as db:
        db.execute("BEGIN")
        window = interrupts.input_window(principal, target, connection=db) if interrupts else None
        for entry in entries:
            if entry["classification"] != "observation": continue
            ref = (entry.get("payload") or {}).get("native_observation") or {}
            candidate = {"queue_seq": entry["queue_seq"], "source_handle_id": ref.get("source_handle_id"),
                "adoptable": False, "source_status": "unavailable",
                "attributed_message": "[观察来源已变更或不可用]", "authority": "context_only_not_an_accepted_task"}
            if window is not None:
                try:
                    source = durable_observation_source(db, principal, target, window["binding"], ref.get("source_handle_id"))
                    if source["source_sha256"] == ref.get("source_sha256") and source["message"] == entry["message"]:
                        candidate.update({"adoptable": bool(source["adoptable"] and source_independently_claimable(db, source)),
                            "source_status": source["envelope"]["current_media_source_status"],
                            "attributed_message": store.qq_attributed_message(source["message"], source["envelope"])})
                except DomainFault:
                    pass
            candidates.append(candidate)
    return candidates


def validate_preparation_sources(store, interrupts, principal, target, proposal, connection):
    """Read the native claim candidates; validation never adopts a source."""
    if not connection.in_transaction:
        raise ValueError("Adoption must join the operation handoff transaction")
    ids = proposal.get("source_handle_ids", [])
    if (proposal.get("action") != "REPLY" or type(ids) is not list
            or any(not isinstance(value, str) or not value for value in ids) or len(set(ids)) != len(ids)):
        raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Invalid source adoption proposal")
    window = interrupts.input_window(principal, target, connection=connection)
    if (window is None or window["phase"] != "DECIDING"
            or window["version"] != proposal.get("input_version")
            or window["activation_epoch"] != proposal.get("activation_epoch")
            or window["model_input_seq"] != proposal.get("model_input_seq")):
        raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Source adoption decision is stale")
    maximum = proposal["model_input_seq"]
    if not interrupts.preparation_queue_matches_snapshot(connection, principal, target, maximum):
        raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Unseen input arrived before adoption")
    observed = {}
    for entry in connection.execute("SELECT queue_seq,payload_json,message FROM interrupt_queue WHERE owner_scope=? "
            "AND handle_id=? AND classification='observation' AND queue_seq<=?",
            (principal.owner_scope, target, maximum)).fetchall():
        value = json.loads(entry["payload_json"])
        ref = value.get("native_observation") or {}
        observed[ref.get("source_handle_id")] = (entry, ref)
    sources = []
    for source_id in ids:
        if source_id not in observed:
            raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Source was not visible in the decision snapshot")
        source = durable_observation_source(connection, principal, target, window["binding"], source_id)
        entry, ref = observed[source_id]
        envelope = source["envelope"]
        if (not source["adoptable"] or source["source_sha256"] != ref.get("source_sha256") or source["message"] != entry["message"]
                or not source_independently_claimable(connection, source)
                or envelope["reply_to"] is not None
                or any(value != envelope["bot_identity"] for value in envelope["addressed_to"])):
            raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Source is no longer independently claimable")
        sources.append((source, int(entry["queue_seq"])))
    return sources, window


def adopt_preparation_sources(store, interrupts, principal, target, proposal, connection):
    """Join the existing ready-checkpoint/operation handoff transaction."""
    sources, window = validate_preparation_sources(store, interrupts, principal, target, proposal, connection)
    receipts = []
    for source, observation_seq in sources:
        envelope = {**source["envelope"], "adopted_from_observation_seq": observation_seq}
        accepted = interrupts.enqueue(principal, target, {"message": source["message"],
            "client_message_id": envelope["client_message_id"], "classification": "supplement",
            "mode": "append", "envelope": envelope}, connection=connection)
        settle_followup_source(store, principal, source["row"], target, source["message"], envelope,
                               window["binding"]["conversation_id"], connection)
        receipts.append({"source_handle_id": source["source_handle_id"], "source_sha256": source["source_sha256"],
                         "observation_seq": observation_seq, "supplement_seq": accepted["queue_seq"]})
    return receipts


def input_binding(principal, row, conversation_id, sender, group, archive_id):
    return {"owner_scope": principal.owner_scope, "channel": "qq",
            "endpoint_id": str(row["endpoint_id"]), "bot_identity": str(row["bot_identity"]),
            "archive_id": str(archive_id or ""), "conversation_id": conversation_id,
            "participant_id": sender, "group_id": group or ""}


def native_control_classification(interrupts, payload, fallback):
    """Classify native text without renderer-added mention/reply annotations."""
    parts = payload.get('message')
    text = (''.join(str((part.get('data') or {}).get('text') or '') for part in parts if part.get('type') == 'text')
        if isinstance(parts, list) and all(isinstance(part, dict) and part.get('type') in {'text','at','reply'} for part in parts)
        else fallback)
    return interrupts.classify(text) if text.strip() else 'supplement'


def is_task_followup(message, *, addressed_bot, addressed_to, reply_to, group, interrupts):
    if group and not addressed_bot and (addressed_to or reply_to):
        return False
    control = interrupts.classify(message) if interrupts is not None and message.strip() else None
    return bool(addressed_bot or control in {"stop", "abort", "continue", "change_goal"}
                or re.search(r"^(?:再|还要|另外|顺便|继续|接着|补充|改成|更正|等等|还有|also\b|and\b|continue\b|instead\b)",
                             message.strip(), re.IGNORECASE))


def replied_to_known_bot(store, row, reply_to, group):
    """Resolve already-known reply identity without provider calls during admission."""
    if not reply_to:
        return False
    with store.connect() as db:
        source = db.execute(
            "SELECT payload_json FROM qq_inbox WHERE endpoint_id=? AND bot_identity=? AND owner_scope=? "
            "AND message_key=? AND COALESCE(CAST(json_extract(payload_json,'$.group_id') AS TEXT),'')=? "
            "AND COALESCE(json_extract(payload_json,'$.recalled'),0)!=1",
            (row["endpoint_id"], row["bot_identity"], row["owner_scope"], str(reply_to), group)).fetchone()
        if source:
            payload = json.loads(source["payload_json"] or "{}")
            if str(payload.get("user_id") or (payload.get("sender") or {}).get("user_id") or "") == str(row["bot_identity"]):
                return True
        deliveries = db.execute(
            "SELECT d.provider_message_id FROM qq_runtime_deliveries d JOIN qq_inbox i ON i.handle_id=COALESCE(json_extract(d.plan_json,'$.source_handle_id'),d.handle_id) AND i.owner_scope=d.owner_scope "
            "WHERE d.endpoint_id=? AND d.group_id=? AND d.owner_scope=? AND i.bot_identity=? "
            "AND d.status IN ('APPLIED','PARTIALLY_APPLIED') ORDER BY d.updated_at DESC",
            (row["endpoint_id"], group, row["owner_scope"], row["bot_identity"])).fetchall()
        from .qq_timeline import progress_receipts
        deliveries = list(deliveries) + progress_receipts(db,row['owner_scope'],endpoint_id=row['endpoint_id'],
            group_id=group,bot_identity=row['bot_identity'])
        for delivered in deliveries:
            try:
                ids = json.loads(delivered["provider_message_id"] or "[]")
            except (TypeError, ValueError):
                continue
            if isinstance(ids, list) and str(reply_to) in {str(value) for value in ids}:
                return True
    return False


def resumable_preparation(store, interrupts, principal, binding):
    resource = f"conversation_turn:{binding['conversation_id']}:{binding['participant_id']}"
    with store.connect() as db:
        row = db.execute(
            "SELECT l.handle_id,l.fencing_token,i.endpoint_id,i.bot_identity,i.payload_json,o.conversation_id "
            "FROM qq_turn_leases l JOIN operations o "
            "ON o.handle_id=l.handle_id AND o.owner_scope=l.owner_scope "
            "JOIN qq_inbox i ON i.handle_id=o.handle_id AND i.owner_scope=o.owner_scope "
            "WHERE l.resource_key=? AND l.owner_scope=? AND o.status='partial' "
            "AND NOT EXISTS(SELECT 1 FROM runtime_checkpoints c WHERE c.handle_id=l.handle_id)",
            (resource, principal.owner_scope)).fetchone()
        if row is None:
            return None
        window = interrupts.input_window(principal, row["handle_id"], connection=db)
        if window is None:
            payload = json.loads(row["payload_json"] or "{}")
            sender = str(payload.get("user_id") or (payload.get("sender") or {}).get("user_id") or "")
            if (row["conversation_id"] != binding["conversation_id"]
                    or row["endpoint_id"] != binding["endpoint_id"] or row["bot_identity"] != binding["bot_identity"]
                    or sender != binding["participant_id"] or str(payload.get("group_id") or "") != binding["group_id"]):
                return None
        elif (window["binding"] != binding or window["phase"] != "SUSPENDED"
              or window.get("resume_phase") not in {"PREPARING", "DECIDING"}):
            return None
        return {"target_handle_id": row["handle_id"], "fencing_token": row["fencing_token"],
                "resource_key": resource, "window": None}


def resumable_execution(store, interrupts, principal, binding, *, answer_only=False):
    """Find only the same participant's latest suspended native execution."""
    with store.connect() as db:
        rows = db.execute("SELECT o.handle_id,c.activation_epoch FROM operations o "
            "JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope "
            "WHERE o.owner_scope=? AND o.conversation_id=? AND o.kind='qq.inbound' "
            "AND o.status='partial' ORDER BY o.updated_at DESC", (principal.owner_scope,
            binding['conversation_id'])).fetchall()
        for row in rows:
            window = interrupts.input_window(principal, row['handle_id'], connection=db)
            finished = store.committed_nonfulfillment(row['handle_id'], principal.owner_scope, connection=db)
            result = db.execute('SELECT result_json FROM operations WHERE handle_id=?', (row['handle_id'],)).fetchone()
            disposition = (json.loads(result[0] or '{}').get('nonfulfillment') or {}).get('disposition')
            awaiting_input = finished and disposition == 'needs_input'
            if window is None and not answer_only and not finished:
                native = db.execute('SELECT endpoint_id,bot_identity,payload_json FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                    (row['handle_id'], principal.owner_scope)).fetchone()
                payload = json.loads(native['payload_json'] or '{}') if native else {}
                if (native and native['endpoint_id'] == binding['endpoint_id'] and native['bot_identity'] == binding['bot_identity']
                        and str(payload.get('user_id') or (payload.get('sender') or {}).get('user_id') or '') == binding['participant_id']
                        and str(payload.get('group_id') or '') == binding['group_id']):
                    return dict(row)
            if (window and window['binding'] == binding and window['phase'] == 'SUSPENDED'
                    and (awaiting_input if answer_only else not finished or awaiting_input)):
                return dict(row)
    return None


def suspended_execution_handles(connection, binding, *, exclude=None):
    """Read original suspended QQ checkpoints with exact participant binding."""
    rows=connection.execute("SELECT o.handle_id,c.activation_epoch,s.checkpoint_json FROM operations o "
        "JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope "
        "JOIN interrupt_handle_state s ON s.handle_id=o.handle_id AND s.owner_scope=o.owner_scope "
        "WHERE o.owner_scope=? AND o.conversation_id=? AND o.kind='qq.inbound' AND o.status IN ('partial','waiting')",
        (binding['owner_scope'],binding['conversation_id'])).fetchall()
    handles=[]
    for row in rows:
        window=(json.loads(row['checkpoint_json']).get('interrupt_runtime') or {}).get('input_lifecycle') or {}
        if (row['handle_id']!=exclude and window.get('binding')==binding and window.get('phase')=='SUSPENDED'
                and window.get('communication_role','work')=='work' and window.get('activation_epoch')==row['activation_epoch']):
            handles.append(row['handle_id'])
    return handles


def claim_execution_continuation(store, principal, handle_id, binding, *, connection,
                                 communication_role):
    """Existing QQ lease owner reacquires a suspended execution without stealing a turn."""
    db = connection
    from .interrupt_runtime import DurableInterruptService
    # The caller owns the validated lifecycle window. A resumed message keeps
    # its message lease; only the explicit NEW_WORK owner chooses work here.
    resource = DurableInterruptService.input_resource_key(
        {'binding': binding, 'communication_role': communication_role}, handle_id)
    active = db.execute("SELECT handle_id,status FROM qq_turn_leases WHERE resource_key=?", (resource,)).fetchone()
    if active and active['status'] == 'ACTIVE' and active['handle_id'] != handle_id:
        raise DomainFault(409, 'QQ_PARTICIPANT_BUSY', 'concurrency', 'Another task owns this participant turn')
    db.execute("INSERT OR IGNORE INTO qq_turn_fences VALUES(?,0)", (resource,))
    fencing = int(db.execute("SELECT current_fencing+1 FROM qq_turn_fences WHERE resource_key=?", (resource,)).fetchone()[0])
    db.execute("UPDATE qq_turn_fences SET current_fencing=? WHERE resource_key=?", (fencing, resource))
    db.execute("INSERT INTO qq_turn_leases VALUES(?,?,?,?,?,?,NULL) ON CONFLICT(resource_key) DO UPDATE SET "
        "handle_id=excluded.handle_id,owner_scope=excluded.owner_scope,fencing_token=excluded.fencing_token,"
        "status='ACTIVE',issued_at=excluded.issued_at,released_at=NULL",
        (resource, handle_id, principal.owner_scope, fencing, 'ACTIVE', utc_now()))
    db.execute("UPDATE qq_inbox SET status='RUNNING',turn_resource=?,turn_fencing=?,updated_at=? "
        "WHERE handle_id=? AND owner_scope=?", (resource, fencing, utc_now(), handle_id, principal.owner_scope))
    store._append_event(db, f'resource:{resource}', 'resource.lease_issued', principal.principal_id,
        {'handle_id': handle_id, 'fencing_token': fencing, 'capacity': 1})
    return {'resource_key': resource, 'fencing_token': fencing}


def claim_preparation(store, interrupts, principal, row, binding, *, allow_new_root=True,
                      independent_message=False, stop_event=None, after_observation=False):
    """Return the current participant task; register new roots before providers.

    An existing task keeps its delivery fence until terminal settlement. Late
    observations remain in qq_inbox for its normal recovery scheduler.
    """
    handle_id = row["handle_id"]
    role = "message" if independent_message else "work"
    resource = interrupts.input_resource_key({"binding": binding, "communication_role": role}, handle_id)
    with store.write_admission(stop_event) as admitted:
        if not admitted:
            return None
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if after_observation:
                disposition = preparation_observation_disposition(
                    store, interrupts, principal, handle_id, connection=db)
                if not independent_message or not disposition or disposition['status'] != 'INDEPENDENT':
                    return None
            active = db.execute(
                "SELECT l.handle_id,l.fencing_token,o.status FROM qq_turn_leases l "
                "JOIN operations o ON o.handle_id=l.handle_id AND o.owner_scope=l.owner_scope "
                "WHERE l.resource_key=? AND l.status='ACTIVE'", (resource,)).fetchone()
            if active and active["handle_id"] != handle_id and active["status"] not in {
                    "completed", "failed", "canceled", "unknown", "partial"}:
                return {"target_handle_id": str(active["handle_id"]), "window": None,
                        "fencing_token": int(active["fencing_token"]), "resource_key": resource}
            if not allow_new_root:
                work = (db.execute(
                    "SELECT l.handle_id FROM qq_turn_leases l JOIN operations o ON o.handle_id=l.handle_id "
                    "AND o.owner_scope=l.owner_scope JOIN qq_turn_fences f ON f.resource_key=l.resource_key "
                    "WHERE l.resource_key=? AND l.owner_scope=? AND l.status='ACTIVE' "
                    "AND l.fencing_token=f.current_fencing AND o.status IN ('accepted','queued','running','waiting')",
                    (interrupts.input_resource_key({'binding': binding}, handle_id), principal.owner_scope)).fetchone()
                    if independent_message else None)
                work_window = interrupts.input_window(principal, work['handle_id'], connection=db) if work else None
                if work_window is None or work_window['binding'] != binding:
                    db.rollback()
                    return None
            window = interrupts.admit_input_window(
                principal, handle_id, binding=binding, connection=db, communication_role=role)
            if window["phase"] not in {"PREPARING", "DECIDING"}:
                # Recovery of execution/finalization belongs to Runtime/outbox.
                return None
            window = interrupts.resume_input_window(principal, handle_id,
                expected_version=window["version"], activation_epoch=window["activation_epoch"] + 1,
                phase="PREPARING", connection=db)
            db.execute("INSERT OR IGNORE INTO qq_turn_fences VALUES(?,0)", (resource,))
            fencing = int(db.execute("SELECT current_fencing+1 FROM qq_turn_fences "
                                     "WHERE resource_key=?", (resource,)).fetchone()[0])
            db.execute("UPDATE qq_turn_fences SET current_fencing=? WHERE resource_key=?",
                       (fencing, resource))
            db.execute("INSERT INTO qq_turn_leases VALUES(?,?,?,?,?,?,NULL) "
                       "ON CONFLICT(resource_key) DO UPDATE SET handle_id=excluded.handle_id,"
                       "owner_scope=excluded.owner_scope,fencing_token=excluded.fencing_token,"
                       "status='ACTIVE',issued_at=excluded.issued_at,released_at=NULL",
                       (resource, handle_id, principal.owner_scope, fencing, "ACTIVE", utc_now()))
            store._append_event(db, f"resource:{resource}", "resource.lease_issued",
                                principal.principal_id,
                                {"handle_id": handle_id, "fencing_token": fencing, "capacity": 1})
            db.execute("UPDATE qq_inbox SET turn_resource=?,turn_fencing=?,updated_at=? "
                       "WHERE handle_id=?", (resource, fencing, utc_now(), handle_id))
            window = interrupts.rebind_communication_query(principal, handle_id, connection=db)
            db.commit()
    return {"target_handle_id": handle_id, "window": window,
            "fencing_token": fencing, "resource_key": resource}


def append_observation(store, runtime, principal, row, target, message, envelope, conversation_id):
    """Commit the journal append and observation settlement together."""
    interrupts = getattr(runtime, "interrupt_service", None)
    if interrupts is None and not runtime.enqueue_followup(target, message, envelope, principal):
        return False
    with store._write_lock, store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            if interrupts is not None:
                interrupts.enqueue(principal, target, {
                    "message": message, "client_message_id": envelope["client_message_id"],
                    "mode": "append", "classification": native_control_classification(interrupts, json.loads(row["payload_json"] or "{}"), message), "envelope": envelope,
                }, connection=db)
        except DomainFault as exc:
            if exc.code in {"INPUT_WINDOW_CLOSED", "INPUT_WINDOW_STALE", "INPUT_OWNER_MISMATCH",
                            "OPERATION_NOT_ACTIVE", "OPERATION_ABORTED"}:
                db.rollback()
                return False
            raise
        settle_followup_source(store, principal, row, target, message, envelope, conversation_id, db)
        db.commit()
    return True


def settle_followup_source(store, principal, row, target, message, envelope, conversation_id, db,
                           *, interrupts=None, classification='followup'):
    """The existing QQ source-settlement owner, shared by explicit and R2 claims."""
    prior = db.execute("SELECT active_handle_id,owner_scope FROM qq_followups WHERE followup_handle_id=?",
                       (row["handle_id"],)).fetchone()
    if prior is not None:
        if prior["active_handle_id"] != target or prior["owner_scope"] != principal.owner_scope:
            raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Source already belongs to another task")
        return
    now = utc_now()
    result = {"conversation_id": conversation_id, "classification": classification}
    if classification != 'ack_only':
        result['merged_into_handle'] = target
        db.execute("INSERT OR IGNORE INTO qq_followups VALUES(?,?,?,?,?,?,?)",
                   (target, row["handle_id"], principal.owner_scope,
                    hashlib.sha256(message.encode()).hexdigest(), json.dumps(envelope), "MERGED", now))
    db.execute("UPDATE qq_inbox SET status='TERMINAL',updated_at=? WHERE handle_id=? AND owner_scope=?",
               (now, row["handle_id"], principal.owner_scope))
    db.execute("UPDATE operations SET status='completed',result_json=?,updated_at=? WHERE handle_id=? AND owner_scope=?",
               (json.dumps(result), now, row["handle_id"], principal.owner_scope))
    if interrupts is not None:
        source_window = interrupts.input_window(principal, row['handle_id'], connection=db)
        if source_window and source_window.get('communication_role') == 'message':
            interrupts.transition_input_window(principal, row['handle_id'],
                expected_version=source_window['version'], phase='CLOSED', connection=db)
            db.execute("UPDATE qq_turn_leases SET status='RELEASED',released_at=? "
                "WHERE handle_id=? AND owner_scope=? AND status='ACTIVE'", (now, row['handle_id'], principal.owner_scope))
    store._append_public_event(db, row["handle_id"], "done", result, principal.principal_id)
    stream = f"inbox:qq:{row['endpoint_id']}:{row['bot_identity']}"
    store._append_event(db, stream, "inbox.ack_settled" if classification == 'ack_only' else "inbox.followup_merged", principal.principal_id,
                        {"active_handle_id": target, "followup_handle_id": row["handle_id"],
                         "conversation_id": conversation_id})
    store._append_event(db, stream, "inbox.terminal", principal.principal_id,
                        {"handle_id": row["handle_id"], "outcome": "ack_only" if classification == 'ack_only' else "merged"})


def advance_response_delivery(store, principal, handle_id, *, awaiting_input, connection):
    """Retain the previous response receipt in the existing immutable journal before a new response."""
    columns={r[1] for r in connection.execute('PRAGMA table_info(qq_runtime_feedback)')}
    if 'owner_scope' in columns and connection.execute(
            "SELECT 1 FROM qq_runtime_feedback WHERE owner_scope=? AND handle_id=? AND (status IN ('INTENT','DISPATCHING','UNKNOWN') OR (status='PARTIALLY_APPLIED' AND COALESCE(json_extract(receipt_json,'$.delivery.unresolved_effect'),1)=1)) LIMIT 1",
            (principal.owner_scope,handle_id)).fetchone():
        raise DomainFault(409,'INPUT_EFFECT_UNRESOLVED','conflict','Progress effect must settle before continuation')
    row = connection.execute('SELECT * FROM qq_runtime_deliveries WHERE handle_id=? AND owner_scope=?',
        (handle_id, principal.owner_scope)).fetchone()
    if row is None:
        return
    allowed = {'REJECTED','NOT_APPLIED','CONFIRMED_NOT_APPLIED','CANCELED','CANCELLED','DISABLED'}
    if awaiting_input:
        allowed.add('APPLIED')
    if row['status'] not in allowed:
        raise DomainFault(409, 'INPUT_EFFECT_UNRESOLVED', 'conflict', 'The previous response delivery must settle before continuation')
    store._append_event(connection, f'chain:{handle_id}', 'qq.response_delivery_archived', principal.principal_id,
        {'delivery': dict(row)}, correlation_id=handle_id)
    connection.execute("UPDATE qq_runtime_deliveries SET status='CONTINUED',updated_at=? WHERE handle_id=? AND owner_scope=?",
        (utc_now(), handle_id, principal.owner_scope))


def continuation_input_bindings(store, principal, source, connection):
    """Resolve only original admitted QQ media slots for checkpoint continuation."""
    if not connection.in_transaction:
        raise ValueError('QQ continuation inputs require the original transaction')
    if source is None:
        return []
    row=connection.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
        (source['handle_id'],principal.owner_scope)).fetchone()
    if row is None or any(row[key]!=source[key] for key in ('endpoint_id','bot_identity','message_key','owner_scope')):
        raise DomainFault(409,'QQ_CONTINUE_INPUT_SOURCE_INVALID','concurrency','Original QQ attachment source changed')
    payload=json.loads(row['payload_json'])
    if payload.get('recalled') is True:
        raise DomainFault(403,'QQ_CONTINUE_INPUT_SOURCE_INVALID','authorization','Original QQ attachment source was recalled')
    media=list(payload.get('media') or [])
    media.extend((item.get('data') or {}) for item in payload.get('message') or []
        if isinstance(item,dict) and item.get('type') in {'image','file','record','video'})
    refs=[]
    for index,item in enumerate(media):
        reference=item.get('artifact_ref') if isinstance(item,dict) else None
        if reference is None:
            continue
        if not isinstance(reference,str) or not reference.startswith('artifact:'):
            raise DomainFault(403,'QQ_CONTINUE_ATTACHMENT_INVALID','authorization','QQ continuation reference is invalid')
        bound=connection.execute("SELECT m.artifact_id,m.source_hash,a.blob_hash FROM qq_inbox_media m "
            "JOIN artifacts a ON a.artifact_id=m.artifact_id AND a.owner_scope=? AND a.status='COMMITTED' "
            "WHERE m.endpoint_id=? AND m.bot_identity=? AND m.message_key=? AND m.media_index=? AND m.status='COMMITTED'",
            (principal.owner_scope,row['endpoint_id'],row['bot_identity'],row['message_key'],index)).fetchone()
        if (bound is None or reference!='artifact:'+bound['artifact_id'] or bound['source_hash']!=bound['blob_hash']):
            raise DomainFault(403,'QQ_CONTINUE_ATTACHMENT_INVALID','authorization','QQ attachment differs from its original media slot')
        if reference not in refs:refs.append(reference)
    from src.adapters.sqlite.v5_runtime.native_inputs import NativeInputReferencePort
    return NativeInputReferencePort(store).resolve(refs,principal.owner_scope,connection=connection)
