"""One honest system notice through the existing QQ effect outbox; no models."""
import hashlib
import json

from .domain import scope_contains, utc_now

STAGE = 'runtime.failure_notice'
CODE = 'RUNTIME_RECONCILIATION_REQUIRED'
KIND = 'runtime_reconciliation_paused'
TEXT = '这条我暂时没处理成功，已暂停自动重试，避免继续消耗；需要管理员检查后再恢复。'


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':')).encode()).hexdigest()


def _snapshot(surface, db, handle_id):
    """Read the original task, human input and current route in one transaction."""
    from .model_balance import is_abandoned
    from .qq_inbound_content import event_context
    from .qq_input_admission import participation_binding
    from .qq_persona_render import source_hash
    stopped = getattr(surface, '_activation_stopped', None)
    if stopped is not None and stopped.is_set():
        return None
    operation = db.execute('SELECT * FROM operations WHERE handle_id=?', (handle_id,)).fetchone()
    if (operation is None or operation['kind'] != 'qq.inbound' or operation['status'] != 'partial'
            or is_abandoned(db, handle_id)):
        return None
    error = json.loads(operation['error_json'] or '{}')
    if error.get('code') != CODE:
        return None
    checkpoint = db.execute('SELECT * FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
        (handle_id, operation['owner_scope'])).fetchone()
    if checkpoint is None or checkpoint['stage'] != 'reconciliation_required':
        return None
    saved = json.loads(checkpoint['checkpoint_json'])
    if (saved.get('retry') or {}).get('allowed') is not False:
        return None
    body = saved.get('body') or {}
    envelope = body.get('envelope') or {}
    if body.get('channel') != 'qq':
        return None
    source = db.execute('SELECT i.*,e.configuration_json,e.status endpoint_status,e.owner_scope endpoint_owner '
        'FROM qq_inbox i JOIN endpoints e ON e.endpoint_id=i.endpoint_id '
        'WHERE i.handle_id=? AND i.owner_scope=?', (handle_id, operation['owner_scope'])).fetchone()
    if source is None or source['endpoint_status'] != 'PUBLISHED':
        return None
    payload = json.loads(source['payload_json'] or '{}')
    configuration = json.loads(source['configuration_json'] or '{}')
    group, sender = str(payload.get('group_id') or ''), str(payload.get('user_id') or '')
    allowed_groups = configuration.get('allowed_groups') or []
    if (payload.get('post_type') != 'message' or payload.get('message_type') != 'group'
            or not group or not sender or sender == str(source['bot_identity'])
            or not payload.get('message_id') or payload.get('recalled') is True
            or event_context(payload) is not None or configuration.get('outbound_enabled') is not True
            or str(configuration.get('bot_identity') or source['bot_identity']) != str(source['bot_identity'])
            or allowed_groups and group not in {str(value) for value in allowed_groups}):
        return None
    binding = participation_binding(db, source['endpoint_id'], group, source['endpoint_owner'])
    if not binding:
        return None
    archive = db.execute('SELECT owner_scope,status FROM qq_archives WHERE archive_id=?',
        (binding['active_archive_id'],)).fetchone()
    if (archive is None or archive['status'] != 'ACTIVE'
            or not scope_contains(archive['owner_scope'], operation['owner_scope'])
            or not operation['owner_scope'].endswith('/archive:' + binding['active_archive_id'])
            or envelope.get('archive_id') != binding['active_archive_id']
            or envelope.get('endpoint_id') != source['endpoint_id']
            or str(envelope.get('group') or '') != group
            or str(envelope.get('message_id') or '') != str(payload['message_id'])
            or str(envelope.get('sender_qq') or '') != sender
            or str(envelope.get('bot_identity') or '') != str(source['bot_identity'])):
        return None
    control = db.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?',
        (operation['owner_scope'], handle_id)).fetchone()
    if control is None:
        return None
    lifecycle = (json.loads(control[0]).get('interrupt_runtime') or {})
    if lifecycle.get('state') in {'STOPPED', 'ABORTED'}:
        return None
    window = lifecycle.get('input_lifecycle') or {}
    if not window or window.get('activation_epoch') != checkpoint['activation_epoch']:
        return None
    if db.execute("SELECT 1 FROM interrupt_queue WHERE owner_scope=? AND handle_id=? "
            "AND status='PENDING' AND classification!='observation' LIMIT 1",
            (operation['owner_scope'], handle_id)).fetchone():
        return None
    return {'owner_scope': operation['owner_scope'], 'endpoint_id': source['endpoint_id'],
        'archive_id': binding['active_archive_id'], 'group_id': group, 'message_id': str(payload['message_id']),
        'activation_epoch': checkpoint['activation_epoch'], 'source_sha256': digest(payload),
        'input_sha256': source_hash(body), 'error_sha256': digest(error),
        'window': {key: window.get(key) for key in ('version', 'phase', 'model_input_seq', 'activation_epoch')}}


def queue_notice(surface, handle_id, *, stop_event=None):
    stop_event = stop_event or getattr(surface, '_activation_stopped', None)
    with surface.store.write_admission(stop_event) as admitted, surface.store.connect() as db:
        if not admitted:
            return None
        db.execute('BEGIN IMMEDIATE')
        try:
            fence = _snapshot(surface, db, handle_id)
        except (ValueError, TypeError, KeyError):
            return None
        if fence is None or stop_event is not None and stop_event.is_set():
            return None
        identity = 'qq-system-notice-' + digest([fence['owner_scope'], handle_id, KIND])[:40]
        prior = db.execute('SELECT feedback_id FROM qq_runtime_feedback WHERE feedback_id=?', (identity,)).fetchone()
        if prior:
            return identity
        plan = {'schema': 'qq.runtime-failure-notice.v1', 'system_status_notice': KIND,
            'source_handle_id': handle_id, 'artifacts': [], 'mention_targets': [],
            'reply_to_message_id': fence['message_id'], 'segments_hash': digest([TEXT]), 'text_parts': [TEXT]}
        result = {'output': TEXT, 'system_status_notice': KIND, 'task_completed': False,
            'automatic_real_provider_calls': 0}
        now = utc_now()
        db.execute('INSERT INTO qq_runtime_feedback(feedback_id,handle_id,stage,status,message_hash,message_text,'
            'provider_message_id,error_code,created_at,owner_scope,endpoint_id,group_id,archive_id,emission_key,'
            'activation_epoch,fence_json,plan_json,result_json,receipt_json,mention_json,updated_at) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (identity, handle_id, STAGE, 'QUEUED', hashlib.sha256(TEXT.encode()).hexdigest(), TEXT,
             None, CODE, now, fence['owner_scope'], fence['endpoint_id'], fence['group_id'], fence['archive_id'],
             KIND, fence['activation_epoch'], json.dumps(fence), json.dumps(plan, ensure_ascii=False),
             json.dumps(result, ensure_ascii=False), '{}', '[]', now))
        surface.store._append_event(db, 'chain:' + handle_id, 'qq.runtime_failure_notice_committed',
            'runtime-status', {'emission_id': identity, 'notice_kind': KIND, 'task_completed': False},
            correlation_id=handle_id)
        return identity


def recover_missing(surface, *, stop_event=None):
    """Close the checkpoint-to-observer crash window on the existing recovery tick."""
    with surface.store.connect() as db:
        handles = [row[0] for row in db.execute(
            "SELECT o.handle_id FROM operations o WHERE o.status='partial' AND o.kind='qq.inbound' "
            "AND CASE WHEN json_valid(o.error_json) THEN json_extract(o.error_json,'$.code') END=? "
            "AND NOT EXISTS(SELECT 1 FROM qq_runtime_feedback f WHERE f.handle_id=o.handle_id "
            "AND f.owner_scope=o.owner_scope AND f.stage=?) ORDER BY o.updated_at LIMIT 32", (CODE, STAGE))]
    for handle_id in handles:
        if stop_event is not None and stop_event.is_set():
            break
        queue_notice(surface, handle_id, stop_event=stop_event)


def valid_notice(surface, db, row):
    if row['stage'] != STAGE:
        return False
    try:
        fence = _snapshot(surface, db, row['handle_id'])
        plan = json.loads(row['plan_json'] or '{}')
        result = json.loads(row['result_json'] or '{}')
        return bool(fence and fence == json.loads(row['fence_json'] or '{}')
            and row['owner_scope'] == fence['owner_scope'] and row['endpoint_id'] == fence['endpoint_id']
            and row['group_id'] == fence['group_id'] and row['archive_id'] == fence['archive_id']
            and row['activation_epoch'] == fence['activation_epoch']
            and row['message_text'] == TEXT and row['message_hash'] == hashlib.sha256(TEXT.encode()).hexdigest()
            and plan.get('system_status_notice') == KIND and plan.get('artifacts') == []
            and plan.get('text_parts') == [TEXT] and plan.get('mention_targets') == []
            and plan.get('reply_to_message_id') == fence['message_id']
            and result.get('output') == TEXT and result.get('task_completed') is False
            and result.get('system_status_notice') == KIND)
    except (ValueError, TypeError, KeyError):
        return False
