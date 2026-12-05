"""Accepted Web input adapter; decisions run in the original Runtime worker."""
import json

from . import communication
from .domain import DomainFault


def validate_source(principal, row, source, message, envelope, conversation_id):
    window = source['window']
    proof = window.get('accepted_source') or {}
    if (row['handle_id'] != source['handle_id'] or row['owner_scope'] != principal.owner_scope
            or window['binding']['channel'] != 'web-local-agent'
            or window['binding']['participant_id'] != principal.principal_id
            or conversation_id != window['binding']['conversation_id']
            or message != proof.get('message') or envelope != {'client_message_id': proof.get('client_message_id')}):
        raise DomainFault(403, 'COMMUNICATION_SOURCE_INVALID', 'authorization', 'Web route differs from accepted source')


def source_ref(handle_id):
    return f'operation-input:{handle_id}'


def control_classification(store, interrupts, principal, row):
    # Natural cancellation keeps its typed semantic meaning; explicit stop is
    # still submitted through the original stop endpoint/control owner.
    return 'abort'


def settle_source(store, principal, row, target, message, envelope, conversation_id, connection,
                  *, interrupts, classification):
    interrupts.settle_communication_source(principal, row['handle_id'], target,
                                         classification=classification, connection=connection)


def wait_work(store, interrupts, principal, row, message, envelope, conversation_id, connection):
    interrupts.wait_communication_work(principal, row['handle_id'], connection=connection)


def promote_work(store, interrupts, principal, row):
    # Original local queue will dispatch this same source after work is terminal.
    return {'kind': 'WAITING'}


def prepare(runtime, principal, handle_id, body):
    service = runtime.interrupt_service
    window = service.input_window(principal, handle_id) if service is not None else None
    if not window or window['binding']['channel'] != 'web-local-agent' or window.get('communication_role') != 'message':
        return None
    route = window.get('communication_route') or {}
    if route.get('kind') in {'QUERY', 'UNROUTED', 'STANDALONE_REPLY'}:
        communication.communication_render_projection(runtime.store, handle_id, principal=principal)
        return {'kind': route['kind'] if route['kind'] != 'UNROUTED' else 'UNFULFILLED'}
    if route.get('kind') == 'MAILBOX':
        return {'kind': 'WAITING' if route.get('state') == 'WAITING' else 'SETTLED'}
    snapshot = service.snapshot_input_window(principal, handle_id, phase='DECIDING')['window']
    context = communication.prepare_message_context(runtime.store, service, principal, handle_id)
    proof = snapshot['accepted_source']
    response = runtime.advisory_complete([
        {'role': 'system', 'content': (
            'Decide how this new message relates to the independently active work. '
            'Use {"kind":"STANDALONE_REPLY"} for ordinary conversation independent of any task; this cannot perform or confirm cancellation, changes or new work. '
            'Return only a JSON object: {"kind":"QUERY"} for questions about its progress or current state, '
            'or {"kind":"CONTINUE"} to resume the same paused or partial work using its existing checkpoint, '
            'or {"kind":"MAILBOX","intent":"APPEND|STEER|REPLACE|CANCEL|NEW_WORK|ACK"}, choosing one intent. '
            'APPEND adds relevant context; STEER changes the goal; REPLACE replaces constraints; '
            'CANCEL ends the work; NEW_WORK is an independent task; ACK is acknowledgement requiring no task input. '
            'For a pause request, use {"kind":"MAILBOX","intent":"CANCEL","control":"PAUSE"}; '
            'for ending work permanently use control:"CANCEL". Only CANCEL intent may carry control; '
            'PAUSE preserves the checkpoint for a later CONTINUE, while CANCEL cannot be resumed. '
            'Use the original progress facts below; do not infer a task id or author authority. '
            'This is a routing decision, not the final response. Read tools are available if needed.')},
        {'role': 'system', 'content': json.dumps(context['public'], ensure_ascii=False)},
        {'role': 'user', 'content': proof['message']},
    ], preparation_context={'principal': principal, 'handle_id': handle_id, 'snapshot': snapshot},
       options={'response_format': 'json_object'}, audit_context={'operation_id': handle_id}, timeout_seconds=25)
    try:
        proposal = json.loads(response.get('content') or '')
    except (ValueError, TypeError):
        proposal = None
    from . import web_communication
    return communication.commit_message_route(runtime.store, runtime, principal,
        {'handle_id': handle_id, 'owner_scope': principal.owner_scope}, context, proposal,
        proof['message'], {'client_message_id': proof['client_message_id']}, window['binding']['conversation_id'],
        adapter=web_communication, execution_control=getattr(runtime, 'local_agent_port', None))


def can_continue(store, principal, snapshot, *, connection=None):
    return communication.can_continue_checkpoint(store,principal,snapshot,connection=connection)


def continue_work(store, runtime, principal, source_handle, snapshot, route, connection):
    if not can_continue(store, principal, snapshot, connection=connection):
        raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Original continuation target is no longer resumable')
    local = getattr(runtime, 'local_agent_port', None)
    if local is None:
        raise DomainFault(503, 'COMMUNICATION_CONTROL_UNAVAILABLE', 'dependency', 'Original continuation owner unavailable', retryable=True)
    target = snapshot['active']['handle_id']
    source = snapshot['source']['window']['accepted_source']
    command = {'message': source['message'], 'client_message_id': source['client_message_id'],
        'classification': 'continue', 'mode': 'steer', 'attachments': source.get('attachments') or [],
        'expected_activation_epoch': snapshot['active']['window']['activation_epoch']}
    runtime.interrupt_service.enqueue(principal, target, command, connection=connection)
    reduced = runtime.interrupt_service.merge_pending_into_checkpoint(principal, target, connection=connection)
    while reduced['pending_count']:
        reduced = runtime.interrupt_service.merge_pending_into_checkpoint(principal, target, connection=connection)
    local.continue_operation(principal, target, command, _connection=connection, _communication_source=source_handle)
    runtime.interrupt_service.settle_communication_source(principal, source_handle, target,
        classification='followup', connection=connection)
