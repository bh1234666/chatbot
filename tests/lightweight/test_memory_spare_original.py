"""Public read path: fit one intact incoming match without moving the cursor."""
import json

import pytest

from backend.control import ControlServices
from backend.conversation_memory import ConversationMemoryAdapter
from backend.domain import DomainFault, Principal, Store, future, utc_now
from backend.execution import ToolDispatcher
from backend.surfaces import StandardSurfaces


@pytest.mark.parametrize("order", ["oldest", "newest"])
@pytest.mark.parametrize("terms", [True, False])
def test_complete_match_in_unused_timeline_space(tmp_path, order, terms):
    store = Store(tmp_path, "example", "isolated")
    dispatcher = ToolDispatcher(store)
    StandardSurfaces(store, ControlServices(store), dispatcher)
    actor = Principal("session", "alice", "user", "owner/qq:ep:bot/group:g/archive:a",
                      ("retrieval.domain_query", "retrieval.domain:memory"), "", future(10))
    conv = store.create_conversation(actor, {"title": "g", "channel": "qq"})["id"]
    now = utc_now()

    def add(db, wm, text, sender="alice", owner=None, recalled=False, reply=None):
        scope = owner or actor.owner_scope
        handle = "op-" + str(wm)
        payload = dict(user_id=sender, group_id="g", message_id=str(wm), time=1000+wm,
                       message=[dict(type="text", data=dict(text=text))], recalled=recalled)
        output = {"output": reply, "delivery": {"status": "APPLIED", "visible_output": reply}} if reply else {}
        db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (handle, scope, "qq.inbound", "completed", "/op", json.dumps(output), None, conv, now, now))
        db.execute("INSERT INTO qq_inbox(endpoint_id,bot_identity,message_key,nonce,owner_scope,handle_id,"
                   "status,payload_hash,watermark,received_at,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   ("ep", "bot", str(wm), str(wm), scope, handle, "TERMINAL", "hash", wm, now, json.dumps(payload)))
        if reply:
            db.execute("INSERT INTO qq_runtime_deliveries(handle_id,owner_scope,endpoint_id,group_id,user_id,"
                       "archive_id,output_hash,status,mention_json,provider_message_id,created_at,updated_at)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (handle, scope, "ep", "g", sender, "a", "hash", "APPLIED", "[]", "[]", now, now))

    def pos(n):
        return n if order == "oldest" else 99 - n

    text = "Cargo ledger signed at the north dock."
    with store.connect() as db:
        db.execute("INSERT INTO qq_archives VALUES('a','owner',0,'ACTIVE','archive','persona',1,"
                   "'fingerprint','',?,?)", (now, now))
        db.execute("INSERT INTO qq_conversations VALUES('ep','bot','group:g:archive:a',?,?)", (conv, actor.owner_scope))
        add(db, 100, "current")
        add(db, 101, text + " future")
        for n in range(1, 10):
            add(db, pos(n), "cargo ledger " + str(n) + "x"*750, reply="z"*1100)
        add(db, pos(10), text + " withdrawn", recalled=True)
        add(db, pos(11), text + " foreign", owner="other")
        add(db, pos(12), text + " different sender", sender="bob")
        add(db, pos(13), text + "\0hidden")
        add(db, pos(14), "reply match only", reply=text)
        add(db, pos(15), text)

    def read(args):
        return dispatcher.execute(actor, "op-100", {"id": "read", "type": "function",
            "function": {"name": "memory.retrieve", "arguments": json.dumps(args)}})["content"]

    args = dict(query="cargo ledger", sender_qq="alice", order=order, limit=18)
    if terms:
        args.update(query="ledger cargo", match_mode="all_terms")
    page = read(args)
    hit = page["distinct_original"]
    offer = {k: page[k] for k in ("distinct_original", "distinct_original_scope")}
    encoded = json.dumps([*page["items"], offer], ensure_ascii=False)
    assert len(encoded) <= page["item_content_budget_chars"]
    assert hit["sender_qq"] == "alice" and hit["watermark"] == pos(15)
    assert hit["offset"] == 0 and not hit["text_truncated"] and hit["text"] == text
    reread = read({"source_ref": hit["source_ref"]})
    assert reread["text"] == text and reread["source_sha256"] == hit["source_sha256"]
    last = page["items"][-1]["watermark"]
    assert page["next_call"]["arguments"]["after_watermark" if order == "oldest" else "before_watermark"] == last
    assert "distinct_original" not in read(dict(args, limit=2))
    # The next source after the requested window is cursor lookahead only.
    assert "distinct_original" not in read(dict(args, limit=10))
    result = {"status": "ok", "content": page}
    adapter = ConversationMemoryAdapter(store)
    adapter.assert_result_current(actor, "op-100", result)
    with store.connect() as db:
        db.execute("UPDATE qq_inbox SET payload_json=json_set(payload_json,'$.recalled',json('true')) "
                   "WHERE watermark=?", (pos(15),))
    with pytest.raises(DomainFault) as exc:
        adapter.assert_result_current(actor, "op-100", result)
    assert exc.value.code == "MEMORY_SOURCE_REVOKED"
    after = read(args)
    assert "distinct_original" not in after and after["items"] == page["items"]
    assert after["next_call"] == page["next_call"]
