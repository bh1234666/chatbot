"""Shared communication decisions over original input, classifier and control owners.

Channel adapters supply source validation and source settlement only. This module
creates no worker, task store, queue, provider loop or execution authority.
"""
from __future__ import annotations

import hashlib
import json

from src.application.agent_runtime.mailbox_classifier import ProductionTaskMailboxClassifier
from src.domain.agent_runtime import (ActiveTaskBinding, ParticipantConversationKey,
    MailboxClassificationRequest, MailboxIntent, TypedMailboxDecision)
from src.domain.agent_runtime.errors import StaleFence, ContractMismatch
from .domain import DomainFault
from .input_control import OperationInputControlAdapter
from .interrupt_runtime import DurableInterruptService


def prepare_message_context(store, interrupts, principal, source_handle):
    source = interrupts.communication_snapshot(principal, source_handle, source_only=True)
    route = source['window'].get('communication_route') or {}
    if route.get('kind') in {'QUERY', 'UNROUTED', 'STANDALONE_REPLY'}:
        committed = communication_render_projection(store, source_handle, principal=principal)
        public = ({'progress': committed['progress'], 'active_task_available': committed['progress'] is not None}
                  if committed['kind'] == 'QUERY' else
                  {'standalone_reply': committed, 'active_task_available': False} if committed['kind'] == 'STANDALONE_REPLY' else
                  {'unrouted': committed, 'active_task_available': False})
        return {'public': public, 'native': {'source': source, 'active': None},
                'committed_route': {'kind': committed['kind']}}
    before = interrupts.communication_snapshot(principal, source_handle)
    progress = interrupts.read_active_progress(principal, source_handle)
    continue_available = can_continue_checkpoint(store, principal, before)
    if interrupts.communication_snapshot(principal, source_handle) != before:
        raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Communication read changed', retryable=True)
    public = {'progress': progress, 'active_task_available': before['active'] is not None,
              'continue_available': continue_available,
              'active_input_phase': before['active']['window']['phase'] if before['active'] else None}
    if before.get('target_unavailable'):
        public['target_unavailable'] = before['target_unavailable']
    return {'public': public, 'native': before}


def _binding(store, native):
    source, active = native['source'], native['active']
    binding = source['window']['binding']
    key = ParticipantConversationKey(deployment_id=store.deployment_id,
        owner_scope=binding['owner_scope'], channel_kind=binding['channel'],
        endpoint_id=binding['endpoint_id'] or binding['channel'],
        conversation_kind='group' if binding['group_id'] else 'private',
        conversation_id=(binding['group_id'] or binding['participant_id']) if binding['channel'] == 'qq'
            else binding['conversation_id'], participant_id=binding['participant_id'])
    if active is None:
        return key, None
    return key, ActiveTaskBinding(participant_key=key, task_id=active['handle_id'],
        goal_revision=active['intent_revision'], task_revision=active['window']['version'],
        activation_epoch=active['window']['activation_epoch'],
        lease_epoch=_active_generation(active), fencing_token=_active_generation(active),
        next_queue_sequence=active['next_queue_sequence'])


def _active_generation(active):
    return (active['lease']['fencing_token'] if 'lease' in active
            else active['execution_ownership']['activation_epoch'])


def valid_proposal(proposal, *, allow_continue=True):
    """Pure shape check shared by preparation diagnostics and original commit."""
    return (type(proposal) is dict and (
            set(proposal) == {'kind'} and (proposal['kind'] in {'QUERY', 'STANDALONE_REPLY'} or
                proposal['kind'] == 'CONTINUE' and allow_continue) or
            set(proposal) == {'kind', 'intent'} and proposal['kind'] == 'MAILBOX'
            and isinstance(proposal['intent'], str) and proposal['intent'] in {item.value for item in MailboxIntent} or
            set(proposal) == {'kind','intent','control'} and proposal['kind']=='MAILBOX'
            and proposal['intent']=='CANCEL' and type(proposal['control']) is str
            and proposal['control'] in {'PAUSE','CANCEL'}))


def commit_message_route(store, runtime, principal, row, context, proposal, message, envelope, conversation_id,
                         *, adapter, execution_control=None):
    interrupts = runtime.interrupt_service
    proposal_valid = valid_proposal(proposal,allow_continue=callable(getattr(adapter,'continue_work',None)))
    if type(context) is not dict or type(context.get('native')) is not dict:
        raise DomainFault(409, 'COMMUNICATION_ROUTE_INVALID', 'concurrency', 'Original communication snapshot is missing', retryable=True)
    native = context['native']
    source = native['source']
    adapter.validate_source(principal, row, source, message, envelope, conversation_id)
    request_hash = hashlib.sha256(json.dumps({'proposal': proposal if proposal_valid else {'invalid_decision': True}, 'source': source['source_sha256'],
        'message': message, 'envelope': envelope}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    persisted_kind = (source['window'].get('communication_route') or {}).get('kind')
    if persisted_kind == 'STANDALONE_REPLY':
        if proposal != {'kind': 'STANDALONE_REPLY'}:
            raise DomainFault(409, 'COMMUNICATION_ROUTE_REUSED', 'conflict', 'Committed reply cannot be reclassified')
        communication_render_projection(store, row['handle_id'], principal=principal)
        return {'kind': 'STANDALONE_REPLY'}
    if persisted_kind == 'UNROUTED':
        projection = communication_render_projection(store, row['handle_id'], principal=principal)
        if projection['kind'] != 'UNROUTED':
            raise DomainFault(409, 'COMMUNICATION_ROUTE_REUSED', 'conflict', 'Committed outcome changed')
        return {'kind': 'UNFULFILLED'}
    if (source['window'].get('communication_route') or {}).get('kind') == 'QUERY':
        if proposal != {'kind': 'QUERY'}:
            raise DomainFault(409, 'COMMUNICATION_ROUTE_REUSED', 'conflict', 'Committed query cannot be reclassified')
        query_render_projection(store, row['handle_id'], principal=principal)
        return {'kind': 'QUERY'}
    receipt = interrupts.communication_receipt(principal, row['handle_id'], request_hash)
    if receipt is not None:
        if receipt['kind'] == 'STANDALONE_REPLY':
            communication_render_projection(store, row['handle_id'], principal=principal)
            return {'kind': 'STANDALONE_REPLY'}
        if receipt['kind'] == 'UNROUTED':
            communication_render_projection(store, row['handle_id'], principal=principal)
            return {'kind': 'UNFULFILLED'}
        if receipt['kind'] == 'QUERY':
            query_render_projection(store, row['handle_id'], principal=principal)
            return {'kind': 'QUERY'}
        if receipt.get('intent') == 'NEW_WORK' and receipt.get('state') == 'WAITING':
            return adapter.promote_work(store, interrupts, principal, row)
        if receipt.get('intent') == 'NEW_WORK':
            raise DomainFault(409, 'COMMUNICATION_ROUTE_REUSED', 'conflict', 'Work already admitted; recover through original Runtime')
        if receipt.get('intent') == 'CANCEL' and native.get('active'):
            OperationInputControlAdapter(store, interrupts, getattr(runtime, 'dispatcher', None), execution_control=execution_control).apply_communication_cancel(principal, native['active']['handle_id'])
        return {'kind': 'SETTLED'}
    def unrouted(reason_code):
        interrupts.commit_unrouted_message(principal, row['handle_id'], source, reason_code, request_hash)
        return {'kind': 'UNFULFILLED'}
    if not proposal_valid:
        return unrouted('R2_DECISION_UNRESOLVED')
    if proposal['kind'] == 'STANDALONE_REPLY':
        interrupts.commit_communication_route(principal, row['handle_id'], native,
            {'kind': 'STANDALONE_REPLY', 'request_hash': request_hash,
             'task_input_applied': False, 'new_task_created': False})
        return {'kind': 'STANDALONE_REPLY'}
    if native.get('target_unavailable'):
        if interrupts.communication_snapshot(principal, row['handle_id']) != native:
            raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Unavailable target proof changed', retryable=True)
        return unrouted('TARGET_UNAVAILABLE')
    route = {**proposal, 'request_hash': request_hash}
    if proposal['kind'] == 'QUERY':
        # Re-read from the original public owner; never persist caller-supplied progress.
        fresh = prepare_message_context(store, interrupts, principal, row['handle_id'])
        if fresh['native'] != native:
            raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Query decision changed', retryable=True)
        route['progress'] = fresh['public']['progress']
        interrupts.commit_communication_route(principal, row['handle_id'], native, route)
        return {'kind': 'QUERY'}

    if proposal['kind'] == 'CONTINUE':
        if not adapter.can_continue(store, principal, native):
            return unrouted('TARGET_UNAVAILABLE')
        route['target_handle_id'] = native['active']['handle_id']
        def resume(db, snapshot, committed):
            adapter.continue_work(store, runtime, principal, row['handle_id'], snapshot, committed, db)
        interrupts.commit_communication_route(principal, row['handle_id'], native, route, consume=resume)
        runtime.recover(route['target_handle_id'])
        return {'kind': 'SETTLED'}

    current = interrupts.communication_snapshot(principal, row['handle_id'])
    if current['active'] is None and proposal['intent'] != 'NEW_WORK':
        return unrouted('TARGET_UNAVAILABLE')
    if (current['active'] is not None and proposal['intent'] in {'APPEND', 'STEER', 'REPLACE'}
            and current['active']['window']['phase'] not in {'PREPARING', 'DECIDING', 'EXECUTING'}):
        return unrouted('TARGET_UNAVAILABLE')
    if current != native:
        raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Mailbox decision became stale', retryable=True)
    key, active = _binding(store, native)
    class NativeQuery:
        def find_active_task(self, participant_key):
            current_key, current = _binding(store, interrupts.communication_snapshot(principal, row['handle_id']))
            return current if current_key == participant_key else None
    class TypedDecision:
        def classify_mailbox(self, model_input):
            return TypedMailboxDecision(intent=MailboxIntent(proposal['intent']),
                reason_code='NATIVE_R2_COMMUNICATION', confidence=1.0, source='TYPED_LLM')
    classifier = ProductionTaskMailboxClassifier(active_tasks=NativeQuery(), llm_classifier=TypedDecision(), mailbox=None)
    request = MailboxClassificationRequest(participant_key=key, observation_id=row['handle_id'],
        content_ref=adapter.source_ref(row['handle_id']), payload_hash=source['source_sha256'],
        client_message_id=envelope['client_message_id'], classifier_facts=({'message': message},))
    try:
        if active is None:
            if proposal['intent'] != 'NEW_WORK':
                return unrouted('TARGET_UNAVAILABLE')
            decision = classifier.classify_without_active_task(request)
        else:
            decision = classifier.classify_for_active(request, active)
    except (StaleFence, ContractMismatch) as exc:
        raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', str(exc), retryable=True) from exc
    route['intent'] = decision.intent.value
    if decision.intent == MailboxIntent.CANCEL:
        route['control_classification'] = ({'PAUSE':'stop','CANCEL':'abort'}[proposal['control']]
            if 'control' in proposal else adapter.control_classification(store, interrupts, principal, row))
    if decision.intent == MailboxIntent.NEW_WORK:
        route['state'] = 'WAITING'

    def consume(db, snapshot, committed):
        if decision.intent == MailboxIntent.NEW_WORK:
            adapter.wait_work(store, interrupts, principal, row, message, envelope, conversation_id, db)
            return
        target = snapshot['active']['handle_id']
        if decision.intent != MailboxIntent.ACK:
            classification, mode = {
                MailboxIntent.APPEND: ('supplement', 'append'), MailboxIntent.STEER: ('change_goal', 'steer'),
                MailboxIntent.REPLACE: ('supplement', 'replace_constraints'), MailboxIntent.CANCEL: (route.get('control_classification', 'abort'), 'steer'),
            }[decision.intent]
            interrupts.enqueue(principal, target, {'message': message,
                'client_message_id': envelope['client_message_id'], 'classification': classification,
                'mode': mode, 'envelope': envelope}, connection=db)
        adapter.settle_source(store, principal, row, target, message, envelope, conversation_id, db,
                               interrupts=interrupts, classification='ack_only' if decision.intent == MailboxIntent.ACK else 'followup')
    interrupts.commit_communication_route(principal, row['handle_id'], native, route, consume=consume)
    if decision.intent == MailboxIntent.NEW_WORK:
        return adapter.promote_work(store, interrupts, principal, row)
    if decision.intent == MailboxIntent.CANCEL:
        OperationInputControlAdapter(store, interrupts, getattr(runtime, 'dispatcher', None), execution_control=execution_control).apply_communication_cancel(principal, active.task_id)
    return {'kind': 'SETTLED'}


def query_render_projection(store, handle_id, *, principal=None):
    return DurableInterruptService.query_render_projection(store, handle_id, principal=principal)


def can_continue_checkpoint(store, principal, snapshot, *, connection=None):
    """Read original suspended checkpoint authority for either ingress adapter."""
    from contextlib import nullcontext
    active=snapshot.get('active')
    if active is None or active['window']['phase']!='SUSPENDED':return False
    target=active['handle_id']
    with (nullcontext(connection) if connection is not None else store.connect()) as db:
        row=db.execute('SELECT o.status,o.error_json,c.activation_epoch FROM operations o '
            'JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope '
            'WHERE o.handle_id=? AND o.owner_scope=?',(target,principal.owner_scope)).fetchone()
        if (row is None or row['activation_epoch']!=active['window']['activation_epoch']
                or not (row['status']=='partial' or row['status']=='waiting'
                    and json.loads(row['error_json'] or '{}').get('code')=='RUNTIME_INPUT_STOPPED')):return False
        return not db.execute("SELECT 1 FROM tool_executions WHERE handle_id=? AND owner_scope=? "
            "AND status IN ('INTENT','DISPATCHED','LOST','UNKNOWN') LIMIT 1",(target,principal.owner_scope)).fetchone()


def communication_render_projection(store, handle_id, *, principal=None):
    return DurableInterruptService.communication_render_projection(store, handle_id, principal=principal)
