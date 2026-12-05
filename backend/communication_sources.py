"""Read-only channel proofs for the original durable input owner.

QQ owns inbox/turn leases; Web owns accepted chat identity and Runtime execution
ownership. Neither adapter grants execution, allocates work or starts a worker.
"""
from copy import deepcopy
import hashlib
import json

from .domain import DomainFault
from . import runtime_ownership

ACTIVE = {'accepted', 'queued', 'running', 'waiting', 'partial'}


def pending_reply_context(store, connection, principal, active):
    """Observe one original QQ work owner for semantic message routing only.

    No model-supplied selector, unclaimed-source adoption, dispatch or new owner.
    Delivery projections are states, never a blanket assertion of no effects.
    """
    from .qq_effective_input import project
    from .qq_timeline import provider_message_ids
    binding = active['window']['binding']
    if binding['channel'] != 'qq':
        return None
    handle = active['handle_id']
    current = source(store, connection, handle, active['window'], target=True)
    if current['source_sha256'] != active['source_sha256']:
        raise DomainFault(409, 'PROGRESS_FENCE_STALE', 'concurrency', 'Original reply source changed', retryable=True)
    effective = project(connection, principal.owner_scope, handle, {}, window=active['window'])
    if effective is None:
        raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Original reply input is unavailable')
    inputs = [effective['root_input'], *effective['accepted_inputs']]
    selected = inputs if len(inputs) <= 16 else [inputs[0], *inputs[-15:]]
    authored = []
    for item in selected:
        envelope = item['envelope']
        text = item['authored_text']
        authored.append({'source_handle_id': item['source_handle_id'], 'message_id': item['message_id'],
            'source_sha256': item['source_sha256'], 'sender_qq': envelope['sender_qq'],
            'group_id': envelope['group'], 'addressed_to': envelope['addressed_to'],
            'reply_to': envelope['reply_to'], 'authored_text': text[:1200],
            'authored_text_truncated': len(text) > 1200})
    receipt = store.committed_r2_handoff(principal, handle, connection=connection)
    committed = None
    if receipt is not None:
        committed = {'handoff_id': receipt['handoff_id'], 'receipt_sha256': receipt['receipt_sha256'],
            'acts': [{key: deepcopy(act[key]) for key in ('kind', 'target_source_ids', 'communicative_intent') if key in act}
                     for act in receipt['proposal']['acts']],
            'authority': 'verified_original_owner_plan_observed_only'}
    # Include aliased native final dispatch handles only through their original
    # source_handle_id, with the same original endpoint/group/archive/owner.
    final_rows = connection.execute(
        'SELECT handle_id,status,provider_message_id,updated_at FROM qq_runtime_deliveries '
        'WHERE owner_scope=? AND endpoint_id=? AND group_id=? AND archive_id=? '
        "AND (handle_id=? OR json_extract(plan_json,'$.source_handle_id')=?) ORDER BY updated_at DESC LIMIT 17",
        (principal.owner_scope, binding['endpoint_id'], binding['group_id'], binding['archive_id'], handle, handle)).fetchall()
    feedback_columns = {row[1] for row in connection.execute('PRAGMA table_info(qq_runtime_feedback)')}
    progress_rows = []
    if feedback_columns:
        recorded = 'COALESCE(updated_at,created_at)' if 'updated_at' in feedback_columns else 'created_at'
        # Historical rows lack owner_scope; the already-verified native source
        # binds their handle. New emission rows additionally carry owner_scope.
        own = " AND (emission_key IS NULL OR owner_scope=?)" if 'emission_key' in feedback_columns else ''
        values = (handle, principal.owner_scope) if own else (handle,)
        progress_rows = connection.execute('SELECT feedback_id,status,provider_message_id,'+recorded+
            ' recorded_at FROM qq_runtime_feedback WHERE handle_id=?'+own+
            ' ORDER BY '+recorded+' DESC LIMIT 17', values).fetchall()
    final = [{'handle_id': row['handle_id'], 'status': row['status'],
              'recorded_at': row['updated_at'], 'provider_message_ids': provider_message_ids(row['provider_message_id'])}
             for row in final_rows[:16]]
    progress = [{'feedback_id': row['feedback_id'], 'status': row['status'],
                 'recorded_at': row['recorded_at'], 'provider_message_ids': provider_message_ids(row['provider_message_id'])}
                for row in progress_rows[:16]]
    return {'schema': 'qq.active-reply-context.v1', 'authored_inputs': authored,
        'omitted_input_count': len(inputs)-len(selected), 'focus_source_id': effective['focus_source_id'],
        'committed_communication': committed,
        'terminal_delivery': {'records': final, 'records_truncated': len(final_rows)>16,
                              'observation': 'recorded_projection' if final else 'no_record_observed'},
        'progress_delivery': {'records': progress, 'records_truncated': len(progress_rows)>16},
        'authority': 'routing_observation_only',
        'instruction': 'These are the existing task inputs, its verified plan if committed, and separate delivery records. '
            'Use the current author, addressee, meaning and these pending inputs to choose the original communication route. '
            'A plan is not a reply the user has seen. APPLIED/PARTIALLY_APPLIED record confirmed effects; '
            'DISPATCHING/UNKNOWN may already have effects, QUEUED is only a queue state, and no record does not prove nothing was sent. '
            'Progress delivery and terminal reply delivery are distinct. Do not claim effects or retry from these observations. '
            'These facts do not force merging or silence and grant no source adoption, quotation, act target or execution authority.'}


def sha(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def role(connection, owner_scope, handle_id):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='interrupt_handle_state'").fetchone():
        return 'work'
    state = connection.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?',
                               (owner_scope, handle_id)).fetchone()
    window = (json.loads(state[0]).get('interrupt_runtime') or {}).get('input_lifecycle') if state else None
    return 'message' if window and window.get('communication_role') == 'message' else 'work'


def web_payload(connection, owner_scope, handle_id, window):
    proof = window.get('accepted_source') or {}
    authority = window.get('admitted_principal') or {}
    binding = window['binding']
    row = connection.execute('SELECT * FROM operations WHERE handle_id=? AND owner_scope=?',
                              (handle_id, owner_scope)).fetchone()
    identity = connection.execute('SELECT request_hash FROM idempotency WHERE principal_id=? AND key=? AND handle_id=?',
        (authority.get('principal_id'), proof.get('client_message_id'), handle_id)).fetchone()
    received = connection.execute("SELECT actor_id,payload_json FROM domain_events WHERE stream_id=? AND event_type='inbound.received' ORDER BY stream_seq LIMIT 1",
                                  ('chain:' + handle_id,)).fetchone()
    received_payload = json.loads(received['payload_json']) if received else {}
    native_web = False
    if row is not None and row['kind'] == 'agent_runtime_task':
        admission = connection.execute("SELECT e.payload_json,b.deployment_id FROM domain_events e JOIN agent_task_execution_bindings b "
            "ON b.task_id=e.correlation_id AND b.owner_scope=? AND b.execution_owner='native' "
            "WHERE e.stream_id=? AND e.event_type='agent_runtime.task_admitted' ORDER BY e.stream_seq LIMIT 1",
            (owner_scope, 'chain:' + handle_id)).fetchone()
        admitted = json.loads(admission[0]) if admission else {}
        native_web = (admitted.get('owner_scope') == owner_scope
            and admission is not None and admitted.get('deployment_id') == admission['deployment_id']
            and admitted.get('conversation_id') == binding['conversation_id']
            and admitted.get('task_id') == handle_id
            and (admitted.get('principal') or {}).get('principal_id') == authority.get('principal_id')
            and admitted.get('objective') == proof.get('message')
            and admitted.get('web_admission') == {'client_message_id': proof.get('client_message_id'),
                                                'request_hash': proof.get('request_hash')})
    if (row is None or not (row['kind'] == 'chat' or native_web) or binding['channel'] != 'web-local-agent'
            or row['conversation_id'] != binding['conversation_id'] or binding['owner_scope'] != owner_scope
            or binding['participant_id'] != authority.get('principal_id') or authority.get('owner_scope') != owner_scope
            or not isinstance(proof.get('message'), str) or not proof['message'].strip()
            or identity is None or identity[0] != proof.get('request_hash')
            or received is None or received['actor_id'] != authority.get('principal_id')
            or received_payload.get('message_hash') != sha(proof['message'])
            or received_payload.get('conversation_id') != binding['conversation_id']):
        raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Original accepted Web source differs')
    return canonical(proof)



def legacy_web_work_payload(connection, owner_scope, handle_id, window):
    """Read a historical target's original request proof; never admit a source."""
    def unavailable():
        return DomainFault(409, 'LEGACY_WEB_SOURCE_UNPROVEN', 'concurrency',
                           'Original historical Web work source cannot be proven')
    binding = window.get('binding') or {}
    authority = window.get('admitted_principal') or {}
    row = connection.execute('SELECT * FROM operations WHERE handle_id=? AND owner_scope=?',
                             (handle_id, owner_scope)).fetchone()
    saved = connection.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                               (handle_id, owner_scope)).fetchone()
    try:
        checkpoint = json.loads(saved[0]) if saved else {}
        body = checkpoint.get('body') or {}
        principal = checkpoint.get('principal') or {}
        if not isinstance(body, dict) or not isinstance(principal, dict):
            raise unavailable()
        client_id, message = body.get('client_message_id'), body.get('message')
        if (row is None or row['kind'] != 'chat' or window.get('communication_role', 'work') != 'work'
                or 'accepted_source' in window or binding.get('channel') != 'web-local-agent'
                or body.get('channel') not in {None, 'web', 'web-local-agent'}
                or any(binding.get(key) for key in ('endpoint_id', 'bot_identity', 'archive_id', 'group_id'))
                or binding.get('owner_scope') != owner_scope or authority.get('owner_scope') != owner_scope
                or principal != authority or binding.get('participant_id') != authority.get('principal_id')
                or not isinstance(authority.get('principal_id'), str) or not authority['principal_id']
                or row['conversation_id'] != binding.get('conversation_id')
                or body.get('conversation_id') != row['conversation_id']
                or not isinstance(message, str) or not message.strip()
                or not isinstance(client_id, str) or not client_id):
            raise unavailable()
        identity = connection.execute('SELECT request_hash FROM idempotency WHERE principal_id=? AND key=? AND handle_id=?',
            (authority['principal_id'], client_id, handle_id)).fetchone()
        # Compare the full original request. Do not strip fields or use body
        # identity/capability claims to manufacture an accepted request.
        request_hash = sha(json.dumps(body, ensure_ascii=False, sort_keys=True))
        received = connection.execute("SELECT event_id,actor_id,payload_json FROM domain_events WHERE stream_id=? "
            "AND correlation_id=? AND event_type='inbound.received' ORDER BY stream_seq", ('chain:' + handle_id, handle_id)).fetchall()
        event = received[0] if len(received) == 1 else None
        payload = json.loads(event['payload_json']) if event else {}
        if (identity is None or identity[0] != request_hash or event is None
                or event['actor_id'] != authority['principal_id']
                or payload.get('message_hash') != sha(message)
                or payload.get('conversation_id') != row['conversation_id']):
            raise unavailable()
    except (ValueError, TypeError, AttributeError, KeyError):
        raise unavailable() from None
    proof = {'kind': 'legacy_web_work_read_proof', 'message': message, 'client_message_id': client_id,
             'request_hash': request_hash, 'received_event_id': event['event_id'],
             'conversation_id': row['conversation_id'], 'principal_id': authority['principal_id']}
    return canonical(proof), client_id


def execution(store, connection, handle_id, window, *, waiting=False, paused=False):
    row = runtime_ownership.read(store, connection, handle_id)
    if waiting and not runtime_ownership.live(row):
        return None
    released_pause = paused and row is not None and row['status'] == 'RELEASED'
    if (not (runtime_ownership.live(row) or released_pause) or row['owner_scope'] != window['binding']['owner_scope']
            or row['activation_epoch'] != window['activation_epoch']):
        raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Original Runtime ownership is unavailable', retryable=True)
    # Heartbeat timestamps/version renew independently of this execution generation.
    return {key: row[key] for key in ('handle_id', 'deployment_id', 'owner_scope', 'activation_epoch', 'owner_id', 'execution_token', 'status')}


def native_task_target(store, connection, handle_id, window):
    """Read a typed task's existing admission; never create a chat-source proof."""
    binding = window['binding']
    if not store.native_task_owned(handle_id, binding['owner_scope'], connection=connection):
        raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Target is not original native work')
    context = store.operation_execution_context(binding['owner_scope'], handle_id, connection=connection)
    admitted = window.get('admitted_principal') or {}
    if (context is None or context.principal is None
            or context.principal.principal_id != binding['participant_id']
            or context.principal.principal_id != admitted.get('principal_id')
            or context.principal.principal_type != admitted.get('principal_type')
            or context.principal.owner_scope != admitted.get('owner_scope')
            or context.conversation_id != binding['conversation_id']
            or context.activation_epoch != window['activation_epoch']
            or window.get('communication_role', 'work') != 'work'):
        raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Typed task participant binding differs')
    event = connection.execute("SELECT event_id,payload_json FROM domain_events WHERE stream_id=? "
        "AND event_type='agent_runtime.task_admitted' ORDER BY stream_seq LIMIT 1", ('chain:' + handle_id,)).fetchone()
    row = connection.execute('SELECT status FROM operations WHERE handle_id=? AND owner_scope=?',
        (handle_id,binding['owner_scope'])).fetchone()
    if event is None or row is None or row[0] not in ACTIVE:
        raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Typed task is no longer available')
    return {'handle_id': handle_id, 'window': deepcopy(window),
        'source_sha256': sha(canonical({'event_id': event['event_id'], 'admission': json.loads(event['payload_json'])})),
        'execution_ownership': execution(store, connection, handle_id, window, paused=row[0] in {'waiting','partial'}),
        'message_key': 'native-task-admission:' + event['event_id']}


def source(store, connection, handle_id, window, *, waiting=False, target=False):
    binding = window['binding']
    if target and binding['channel'] == 'web-local-agent':
        operation = connection.execute('SELECT kind FROM operations WHERE handle_id=? AND owner_scope=?',
            (handle_id,binding['owner_scope'])).fetchone()
        if operation is not None and operation[0] == 'agent_runtime_task':
            try:
                return native_task_target(store, connection, handle_id, window)
            except DomainFault as exc:
                if exc.code not in {'COMMUNICATION_SOURCE_INVALID', 'COMMUNICATION_FENCE_STALE',
                                    'OPERATION_CONTEXT_INVALID', 'OPERATION_SCOPE_MISMATCH'}:
                    raise
                raise DomainFault(409, 'NATIVE_TYPED_TARGET_UNPROVEN', 'concurrency',
                    'Original typed task authority is unavailable') from exc
    if binding['channel'] == 'web-local-agent':
        if target and 'accepted_source' not in window and window.get('communication_role', 'work') == 'work':
            payload, message_key = legacy_web_work_payload(connection, binding['owner_scope'], handle_id, window)
        else:
            payload = web_payload(connection, binding['owner_scope'], handle_id, window)
            message_key = window['accepted_source']['client_message_id']
        row = connection.execute('SELECT status FROM operations WHERE handle_id=?', (handle_id,)).fetchone()
        if row[0] not in ACTIVE:
            raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Original Web source is terminal')
        return {'handle_id': handle_id, 'window': deepcopy(window), 'source_sha256': sha(payload),
                'execution_ownership': execution(store, connection, handle_id, window, waiting=waiting,
                                                 paused=target and row[0] in {'waiting', 'partial'}),
                'message_key': message_key}
    from .interrupt_runtime import DurableInterruptService
    row = connection.execute('SELECT i.*,o.status operation_status,o.conversation_id,o.kind FROM qq_inbox i '
        'JOIN operations o ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope '
        'WHERE i.handle_id=? AND i.owner_scope=?', (handle_id, binding['owner_scope'])).fetchone()
    payload = json.loads(row['payload_json'] or '{}') if row else {}
    sender = payload.get('sender') if isinstance(payload.get('sender'), dict) else {}
    if (row is None or row['kind'] != 'qq.inbound' or binding['channel'] != 'qq'
            or row['operation_status'] not in ACTIVE or row['conversation_id'] != binding['conversation_id']
            or row['endpoint_id'] != binding['endpoint_id'] or row['bot_identity'] != binding['bot_identity']
            or str(payload.get('user_id') or sender.get('user_id') or '') != binding['participant_id']
            or str(payload.get('group_id') or '') != binding['group_id'] or payload.get('recalled') is True
            or binding['participant_id'] == binding['bot_identity']):
        raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Original message attribution differs')
    if target and row['operation_status'] in {'waiting','partial'} and window.get('phase')=='SUSPENDED':
        return {'handle_id':handle_id,'window':deepcopy(window),
            'execution_ownership':execution(store,connection,handle_id,window,paused=True),
            'source_sha256':sha(row['payload_json']),'message_key':row['message_key'],'watermark':row['watermark']}
    own = qq_lease(connection, binding['owner_scope'], DurableInterruptService.input_resource_key(window, handle_id), handle_id)
    if not waiting and (own is None or row['turn_resource'] != own['resource_key'] or row['turn_fencing'] != own['fencing_token']):
        raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Original message lease is unavailable', retryable=True)
    return {'handle_id': handle_id, 'window': deepcopy(window), 'lease': own,
            'source_sha256': sha(row['payload_json']), 'message_key': row['message_key'], 'watermark': row['watermark']}


def qq_lease(connection, owner_scope, resource, handle_id=None):
    row = connection.execute('SELECT l.*,f.current_fencing FROM qq_turn_leases l '
        'JOIN qq_turn_fences f ON f.resource_key=l.resource_key '
        "WHERE l.resource_key=? AND l.owner_scope=? AND l.status='ACTIVE'", (resource, owner_scope)).fetchone()
    if row is not None and (row['fencing_token'] != row['current_fencing'] or handle_id and row['handle_id'] != handle_id):
        raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Communication lease changed', retryable=True)
    return dict(row) if row else None


def work_handles(connection, owner_scope, conversation_id, participant_id, *, exclude=None):
    """All original same-actor Web work, including an admission not yet claimed."""
    rows = connection.execute("SELECT o.handle_id FROM operations o JOIN domain_events e ON e.stream_id='chain:'||o.handle_id "
        "AND e.event_type='inbound.received' AND e.actor_id=? WHERE o.owner_scope=? AND o.conversation_id=? "
        "AND o.kind='chat' AND o.status IN ('accepted','queued','running','waiting','partial')",
        (participant_id, owner_scope, conversation_id)).fetchall()
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='agent_task_execution_bindings' AND type='table'").fetchone():
        rows = list(rows) + list(connection.execute(
            "SELECT o.handle_id FROM operations o JOIN agent_task_execution_bindings b ON b.task_id=o.handle_id "
            "AND b.owner_scope=o.owner_scope AND b.execution_owner='native' JOIN domain_events e ON e.stream_id='chain:'||o.handle_id "
            "AND e.event_type='agent_runtime.task_admitted' WHERE o.owner_scope=? AND o.conversation_id=? "
            "AND o.kind='agent_runtime_task' AND o.status IN ('accepted','queued','running','waiting','partial') "
            "AND json_extract(e.payload_json,'$.principal.principal_id')=? "
            "AND json_extract(e.payload_json,'$.owner_scope')=o.owner_scope "
            "AND json_extract(e.payload_json,'$.deployment_id')=b.deployment_id",
            (owner_scope,conversation_id,participant_id)))
    return sorted({row[0] for row in rows if row[0] != exclude and role(connection, owner_scope, row[0]) == 'work'})


def target_handle(connection, binding, source_handle):
    if binding['channel'] == 'web-local-agent':
        handles = work_handles(connection, binding['owner_scope'], binding['conversation_id'], binding['participant_id'], exclude=source_handle)
        # An ambiguous conversation never authorizes an arbitrary mailbox target.
        return handles[0] if len(handles) == 1 else None
    from .interrupt_runtime import DurableInterruptService
    row = qq_lease(connection, binding['owner_scope'], DurableInterruptService.input_resource_key({'binding': binding}, source_handle))
    if row:return row['handle_id']
    from .qq_input_admission import suspended_execution_handles
    handles=suspended_execution_handles(connection,binding,exclude=source_handle)
    return handles[0] if len(handles)==1 else None


def fence(source):
    if source['window']['binding']['channel'] == 'qq':
        return {'source_fencing_token': source['lease']['fencing_token']}
    return {'source_execution_ownership': deepcopy(source['execution_ownership'])}


def fence_matches(route, source):
    return all(route.get(key) == value for key, value in fence(source).items())
