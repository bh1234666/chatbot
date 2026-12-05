"""Indexed wake hints for the original QQ input and work-admission owners.

No input is settled or promoted here. The original inbox remains durable and
``promote_waiting_message`` rechecks identity, policy, controls and its lease.
"""
from __future__ import annotations

import json


_WINDOW = "$.interrupt_runtime.input_lifecycle"
_WAITING = f"""
    json_extract(checkpoint_json,'{_WINDOW}.phase')='SUSPENDED'
    AND json_extract(checkpoint_json,'{_WINDOW}.binding.channel')='qq'
    AND json_extract(checkpoint_json,'{_WINDOW}.communication_role')='message'
    AND json_extract(checkpoint_json,'{_WINDOW}.communication_route.kind')='MAILBOX'
    AND json_extract(checkpoint_json,'{_WINDOW}.communication_route.intent')='NEW_WORK'
    AND json_extract(checkpoint_json,'{_WINDOW}.communication_route.state')='WAITING'
"""


def install_indexes(connection):
    """Install after interrupt tables exist, independently of surface order."""
    connection.execute("CREATE INDEX IF NOT EXISTS qq_observation_target_v1 "
        "ON interrupt_queue(handle_id,"
        "json_extract(payload_json,'$.native_observation.source_handle_id'),owner_scope) "
        "WHERE classification='observation'")
    connection.execute("CREATE INDEX IF NOT EXISTS qq_observation_source_v1 "
        "ON interrupt_queue(owner_scope,client_message_id,created_at,handle_id) "
        "WHERE classification='observation'")
    connection.execute(f"CREATE INDEX IF NOT EXISTS qq_waiting_work_v1 "
        f"ON interrupt_handle_state(owner_scope,"
        f"json_extract(checkpoint_json,'{_WINDOW}.binding.conversation_id'),"
        f"json_extract(checkpoint_json,'{_WINDOW}.binding.participant_id'),updated_at,handle_id) "
        f"WHERE {_WAITING}")


def input_window(document):
    return (json.loads(document or '{}').get('interrupt_runtime') or {}).get('input_lifecycle')


def is_waiting_work(window):
    route = (window or {}).get('communication_route') or {}
    return bool(window and window.get('phase') == 'SUSPENDED'
        and window.get('binding', {}).get('channel') == 'qq'
        and window.get('communication_role') == 'message'
        and route.get('kind') == 'MAILBOX' and route.get('intent') == 'NEW_WORK'
        and route.get('state') == 'WAITING')


def next_waiting_work(store, interrupts, handle_id):
    """Select one oldest source for a released original capacity-one resource.

    Wake hints never reserve capacity. A concurrent claimant can win; the
    existing admission transaction will then leave this source WAITING.
    """
    with store.connect() as db:
        db.execute('BEGIN')
        row = db.execute('SELECT o.owner_scope,s.checkpoint_json FROM operations o '
            'JOIN interrupt_handle_state s ON s.owner_scope=o.owner_scope AND s.handle_id=o.handle_id '
            'WHERE o.handle_id=?', (handle_id,)).fetchone()
        window = input_window(row['checkpoint_json']) if row else None
        binding = (window or {}).get('binding') or {}
        if binding.get('channel') != 'qq':
            return None
        resource = interrupts.input_resource_key({'binding': binding}, handle_id)
        # Match promotion's capacity predicate. Even a terminal/paused owner
        # must release its lease before a wake hint can admit another task;
        # otherwise the source immediately wakes itself into another WAITING.
        active = db.execute("SELECT 1 FROM qq_turn_leases "
            "WHERE resource_key=? AND owner_scope=? AND status='ACTIVE'",
            (resource, row['owner_scope'])).fetchone()
        if active:
            return None
        # The partial index contains only durable committed NEW_WORK waiters;
        # completed history and other participants do not enter this search.
        waiter = db.execute(f"SELECT s.handle_id FROM interrupt_handle_state s "
            "JOIN operations o ON o.handle_id=s.handle_id AND o.owner_scope=s.owner_scope "
            "JOIN qq_inbox i ON i.handle_id=s.handle_id AND i.owner_scope=s.owner_scope "
            f"WHERE {_WAITING} AND s.owner_scope=? "
            f"AND json_extract(checkpoint_json,'{_WINDOW}.binding.conversation_id')=? "
            f"AND json_extract(checkpoint_json,'{_WINDOW}.binding.participant_id')=? "
            "AND o.status='accepted' AND i.status IN ('ACCEPTED','PROCESSING') "
            "AND NOT EXISTS(SELECT 1 FROM runtime_checkpoints c WHERE c.handle_id=s.handle_id) "
            "ORDER BY s.updated_at,s.handle_id LIMIT 1",
            (row['owner_scope'], binding['conversation_id'], binding['participant_id'])).fetchone()
        return waiter['handle_id'] if waiter else None


def terminal_inbox_is_settled(store, handle_id, *, has_interrupts):
    """Avoid a writer transaction for a duplicate terminal callback.

    The actual settlement still repeats these checks under its original writer
    transaction; this is only the already-settled read fast path.
    """
    with store.connect() as db:
        db.execute('BEGIN')
        row = db.execute("SELECT i.* FROM qq_inbox i JOIN operations o "
            "ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope WHERE i.handle_id=? "
            "AND o.status IN ('completed','failed','canceled','unknown','partial')",
            (handle_id,)).fetchone()
        if row is None or row['status'] != 'TERMINAL':
            return False
        if row['turn_resource'] and db.execute("SELECT 1 FROM qq_turn_leases WHERE resource_key=? "
                "AND owner_scope=? AND handle_id=? AND fencing_token=? AND status='ACTIVE'",
                (row['turn_resource'], row['owner_scope'], handle_id, row['turn_fencing'])).fetchone():
            return False
        if has_interrupts:
            state = db.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?',
                (row['owner_scope'], handle_id)).fetchone()
            window = input_window(state['checkpoint_json']) if state else None
            if window and window['phase'] not in {'CLOSED', 'SUSPENDED'}:
                return False
        return True
