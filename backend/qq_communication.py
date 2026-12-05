"""QQ identity and inbox settlement adapter for the shared communication owner."""
from __future__ import annotations
import json
from .domain import DomainFault
from . import communication
from .communication import prepare_message_context, query_render_projection, communication_render_projection
from .qq_input_admission import settle_followup_source, native_control_classification


def validate_source(principal, row, source, message, envelope, conversation_id):
    binding = source['window']['binding']
    expected = {'endpoint_id': binding['endpoint_id'], 'bot_identity': binding['bot_identity'],
                'archive_id': binding['archive_id'], 'client_message_id':
                f"qq:{binding['endpoint_id']}:{binding['bot_identity']}:{source['message_key']}"}
    if (row['handle_id'] != source['handle_id'] or row['owner_scope'] != principal.owner_scope
            or conversation_id != binding['conversation_id'] or not isinstance(envelope, dict)
            or any(str(envelope.get(key) or '') != value for key, value in expected.items())
            or str(envelope.get('sender_qq') or envelope.get('sender') or '') != binding['participant_id']
            or str(envelope.get('group') or '') != binding['group_id']
            or not isinstance(message, str) or not message.strip()):
        raise DomainFault(403, 'COMMUNICATION_SOURCE_INVALID', 'authorization', 'Route source differs from admitted message')


def control_classification(store, interrupts, principal, row):
    with store.connect() as db:
        original = db.execute('SELECT payload_json FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                              (row['handle_id'], principal.owner_scope)).fetchone()
    control = native_control_classification(interrupts, json.loads(original[0]), '')
    return 'stop' if control == 'stop' else 'abort'


def source_ref(handle_id):
    return f'qq-inbox:{handle_id}'


def settle_source(*args, **kwargs):
    return settle_followup_source(*args, **kwargs)


def wait_work(store, interrupts, principal, row, message, envelope, conversation_id, connection):
    interrupts.wait_communication_work(principal, row['handle_id'], connection=connection)


def promote_work(store, interrupts, principal, row):
    return interrupts.promote_waiting_message(principal, row['handle_id'])


def commit_message_route(store, runtime, principal, row, context, proposal, message, envelope, conversation_id,
                         *, execution_control=None):
    import sys
    return communication.commit_message_route(store, runtime, principal, row, context, proposal,
        message, envelope, conversation_id, adapter=sys.modules[__name__], execution_control=execution_control)


def resume_waiting_message(store, runtime, principal, row):
    window = runtime.interrupt_service.input_window(principal, row['handle_id'])
    route = (window or {}).get('communication_route') or {}
    if window and window.get('communication_role') == 'message' and route.get('kind') == 'MAILBOX' and route.get('intent') == 'NEW_WORK' and route.get('state') == 'WAITING':
        return promote_work(store, runtime.interrupt_service, principal, row)
    return None


def can_continue(store, principal, snapshot, *, connection=None):
    return communication.can_continue_checkpoint(store,principal,snapshot,connection=connection)


def continue_work(store, runtime, principal, source_handle, snapshot, route, connection):
    if not can_continue(store,principal,snapshot,connection=connection):
        raise DomainFault(409,'COMMUNICATION_FENCE_STALE','concurrency','Original QQ checkpoint is no longer resumable')
    source=connection.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
        (source_handle,principal.owner_scope)).fetchone()
    binding=snapshot['source']['window']['binding']
    from .corpus_query import qq_corpus_query_text
    message=qq_corpus_query_text(json.loads(source['payload_json']),'').strip()
    envelope={'endpoint_id':binding['endpoint_id'],'bot_identity':binding['bot_identity'],
        'sender':binding['participant_id'],'sender_qq':binding['participant_id'],'group':binding['group_id'] or None,
        'archive_id':binding['archive_id'],'client_message_id':f"qq:{source['endpoint_id']}:{source['bot_identity']}:{source['message_key']}"}
    from .input_control import OperationInputControlAdapter
    OperationInputControlAdapter(store,runtime.interrupt_service,getattr(runtime,'dispatcher',None)).resume_execution(
        principal,snapshot['active']['handle_id'],{'message':message,'client_message_id':envelope['client_message_id'],
            'envelope':envelope,'expected_activation_epoch':snapshot['active']['window']['activation_epoch']},runtime,
        source=source,_connection=connection,_communication_source=source_handle)
