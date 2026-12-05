"""Access paths owned by the existing QQ surface schema initializer."""
from __future__ import annotations

import sqlite3


def ensure_stamina_indexes(connection: sqlite3.Connection) -> None:
    """Scope exact output accounting without truncating its event history."""
    for table, identity in (('qq_runtime_deliveries', 'handle_id'),
                            ('qq_runtime_feedback', 'feedback_id')):
        required = {'owner_scope', 'endpoint_id', 'group_id', 'archive_id',
                    'created_at', 'status', identity}
        columns = {row[1] for row in connection.execute('PRAGMA table_info(' + table + ')')}
        if not required <= columns:
            continue  # Original progress owner may still be upgrading its columns.
        connection.execute('CREATE INDEX IF NOT EXISTS ' + table + '_stamina_scope_v1 ON '
            + table + '(owner_scope,endpoint_id,group_id,archive_id,created_at,' + identity + ') '
            + "WHERE status IN ('APPLIED','PARTIALLY_APPLIED')")


def ensure_hot_path_indexes(connection: sqlite3.Connection) -> None:
    """Add non-unique indexes without changing rows or transaction ownership.

    Handle lookups run in ingress/control/finalization transactions.  Their cost
    must not grow with unrelated historical inbox payloads or released leases.
    Recovery runs after terminal transitions as well as on startup, so its index
    contains only rows that the existing recovery owner can act on.
    """
    connection.execute(
        "CREATE INDEX IF NOT EXISTS qq_inbox_handle_owner_v1 "
        "ON qq_inbox(handle_id,owner_scope)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS qq_turn_leases_handle_owner_status_v1 "
        "ON qq_turn_leases(handle_id,owner_scope,status)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS qq_inbox_recovery_pending_v1 "
        "ON qq_inbox(status,handle_id) WHERE status IN ('ACCEPTED','PROCESSING')"
    )
    # History filters and sorts metadata. Keep the current recall predicate in
    # this access path so each older source need not reload its full payload.
    connection.execute(
        "CREATE INDEX IF NOT EXISTS qq_inbox_history_visible_v1 "
        "ON qq_inbox(endpoint_id,bot_identity,owner_scope,"
        "CAST(json_extract(payload_json,'$.group_id') AS TEXT),watermark,handle_id,received_at) "
        "WHERE COALESCE(json_extract(payload_json,'$.recalled'),0)!=1"
    )
    # The scoped inbox is the outer loop; handle first covers its lookup without
    # visiting the operation's potentially large result JSON record.
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_history_ready_v1 "
        "ON operations(handle_id,owner_scope,conversation_id,status,kind,created_at) "
        "WHERE result_json IS NOT NULL"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_qq_pending_v1 "
        "ON operations(owner_scope,handle_id) "
        "WHERE status IN ('accepted','queued','running','waiting')"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_history_incomplete_v1 "
        "ON operations(owner_scope,conversation_id,handle_id) "
        "WHERE status IN ('partial','unknown') AND result_json IS NOT NULL"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_patrol_open_v1 "
        "ON operations(owner_scope,created_at DESC,handle_id) "
        "WHERE status NOT IN ('completed','failed','canceled','unknown')"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_qq_inflight_v1 "
        "ON operations(owner_scope,conversation_id,handle_id) "
        "WHERE status IN ('accepted','queued','running','waiting','partial')"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_qq_participation_open_v1 "
        "ON operations(owner_scope,handle_id) "
        "WHERE status NOT IN ('completed','failed','canceled','cancelled','unknown')"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS qq_patrol_handle_owner_created_v1 "
        "ON qq_patrol_decisions(handle_id,owner_scope,created_at)"
    )
    # The cast matches the source lookup used by recent context. Consumers keep
    # their original uncast equality too, preserving source identity semantics.
    connection.execute(
        "CREATE INDEX IF NOT EXISTS qq_deliveries_source_lookup_v1 "
        "ON qq_runtime_deliveries("
        "CAST(COALESCE(json_extract(plan_json,'$.source_handle_id'),handle_id) AS TEXT),owner_scope,status)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS qq_feedback_visible_status_v1 "
        "ON qq_runtime_feedback(status,handle_id)"
    )
    # Historical read-only projections can still expose the legacy progress
    # schema. The original surface initializer adds these columns first.
    feedback_columns = {row[1] for row in connection.execute('PRAGMA table_info(qq_runtime_feedback)')}
    if 'owner_scope' in feedback_columns:
        connection.execute(
            "CREATE INDEX IF NOT EXISTS qq_feedback_handle_owner_v1 "
            "ON qq_runtime_feedback(handle_id,owner_scope)"
        )
    if {'owner_scope', 'plan_json'} <= feedback_columns:
        connection.execute(
            "CREATE INDEX IF NOT EXISTS qq_feedback_source_lookup_v1 "
            "ON qq_runtime_feedback("
            "CAST(COALESCE(json_extract(plan_json,'$.source_handle_id'),handle_id) AS TEXT),owner_scope,status)"
        )
    # The existing recovery observer need only visit actual partial QQ tasks.
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_qq_partial_notice_v1 "
        "ON operations(updated_at,handle_id,owner_scope) "
        "WHERE status='partial' AND kind='qq.inbound'"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_monitor_incomplete_v1 "
        "ON operations(updated_at DESC,owner_scope,handle_id,status,kind) "
        "WHERE status='partial' OR (status='failed' AND kind IN ('chat','qq.inbound'))"
    )
    # Final addressing needs the latest eight observations and the latest
    # observation of every sender. Sort metadata in its native scope and cover
    # operation membership without reading large result transcripts.
    connection.execute(
        "CREATE INDEX IF NOT EXISTS qq_inbox_addressing_recent_v1 ON qq_inbox("
        "endpoint_id,bot_identity,owner_scope,CAST(json_extract(payload_json,'$.group_id') AS TEXT),"
        "received_at DESC,watermark DESC,handle_id) "
        "WHERE COALESCE(json_extract(payload_json,'$.recalled'),0)!=1"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS qq_inbox_addressing_sender_v1 ON qq_inbox("
        "endpoint_id,bot_identity,owner_scope,CAST(json_extract(payload_json,'$.group_id') AS TEXT),"
        "json_extract(payload_json,'$.user_id'),received_at DESC,watermark DESC,handle_id) "
        "WHERE COALESCE(json_extract(payload_json,'$.recalled'),0)!=1"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_addressing_membership_v1 "
        "ON operations(handle_id,owner_scope,conversation_id)"
    )
    ensure_stamina_indexes(connection)
