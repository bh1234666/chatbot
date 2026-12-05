"""Durable, per-operation interrupt inbox and checkpoint reducer.

The service is deliberately independent of HTTP and worker lifecycle code.  An
application port may enqueue commands, while the operation worker periodically
calls :meth:`merge_pending_into_checkpoint`.  Both sides use SQLite as the
authority, so a backend restart cannot lose an accepted interrupt.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import uuid
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from .domain import DomainFault, Principal, project_task_intent, utc_now
from .r2_handoff import PRIVATE_KEYS


INTERRUPT_KINDS = frozenset({"supplement", "change_goal", "stop", "abort", "continue", "observation"})
_ACTIVE_OPERATION_STATES = frozenset({"accepted", "queued", "running", "waiting", "partial"})
_QUEUE_STATES = frozenset({"PENDING", "APPLIED"})
_INPUT_OPEN_PHASES = frozenset({"PREPARING", "DECIDING", "EXECUTING"})
_INPUT_PHASES = _INPUT_OPEN_PHASES | {"FINALIZING", "CLOSED", "SUSPENDED"}
_INPUT_BINDING_KEYS = frozenset({"owner_scope", "channel", "endpoint_id", "bot_identity",
                               "archive_id", "conversation_id", "participant_id", "group_id"})


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalize_message(message: Any) -> str:
    if not isinstance(message, str) or not message.strip():
        raise DomainFault(422, "INTERRUPT_MESSAGE_REQUIRED", "validation",
                          "A non-empty interrupt message is required")
    normalized = message.strip()
    if len(normalized.encode("utf-8")) > 64 * 1024:
        raise DomainFault(422, "INTERRUPT_MESSAGE_TOO_LARGE", "validation",
                          "The interrupt message exceeds 64 KiB")
    return normalized


class DurableInterruptService:
    """SQLite-backed interrupt queue scoped by operation handle and owner."""

    def __init__(self, store: Any):
        self.store = store
        self._initialize()

    @contextmanager
    def _input_transaction(self, connection=None, *, read_only=False):
        """Join an owner transaction without committing or rolling it back."""
        if connection is not None:
            if not connection.in_transaction:
                raise ValueError("An existing input-owner transaction is required")
            yield connection
            return
        if read_only:
            with self.store.connect() as current:
                current.execute("PRAGMA query_only=ON")
                current.execute("BEGIN")
                try:
                    yield current
                finally:
                    current.rollback()
            return
        with self.store._write_lock, self.store.connect() as current:
            current.execute("BEGIN IMMEDIATE")
            try:
                yield current
                current.commit()
            except BaseException:
                current.rollback()
                raise

    @staticmethod
    def _input_integer(value, name: str) -> int:
        if type(value) is not int or value < 0:
            raise DomainFault(422, "INPUT_WINDOW_INVALID", "validation", name + " must be a nonnegative integer")
        return value

    def _input_document(self, connection, principal, handle_id, *, read_only=False):
        self._assert_owned_operation(connection, principal, handle_id)
        if read_only:
            row = connection.execute("SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
                                     (principal.owner_scope, handle_id)).fetchone()
            if row is None:
                raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Preparation state is absent")
        else:
            row = self._ensure_handle_state(connection, principal.owner_scope, handle_id)
        document = json.loads(row["checkpoint_json"])
        return document, (document.get("interrupt_runtime") or {}).get("input_lifecycle")

    def _save_input_window(self, connection, principal, handle_id, document, window):
        document.setdefault("interrupt_runtime", {})["input_lifecycle"] = deepcopy(window)
        connection.execute("UPDATE interrupt_handle_state SET checkpoint_json=?,updated_at=? "
                           "WHERE owner_scope=? AND handle_id=?",
                           (_canonical_json(document), utc_now(), principal.owner_scope, handle_id))
        self._audit(connection, principal, handle_id, None, "input_window.transitioned", {
            "phase": window["phase"], "version": window["version"],
            "activation_epoch": window["activation_epoch"], "model_input_seq": window["model_input_seq"]})
        return deepcopy(window)

    @staticmethod
    def input_resource_key(window: dict, handle_id: str) -> str:
        """Resolve the original lease identity from an owner-read input window.

        A message is an independently admitted communication operation, not a
        second identity for the participant and not ownership of their task.
        """
        binding = window["binding"]
        role = window.get("communication_role", "work")
        if role not in {"work", "message"}:
            raise DomainFault(409, "INPUT_OWNER_MISMATCH", "conflict", "Unknown communication role")
        if role == "message":
            return f"conversation_message:{binding['conversation_id']}:{binding['participant_id']}:{handle_id}"
        return f"conversation_turn:{binding['conversation_id']}:{binding['participant_id']}"

    def read_active_progress(self, principal: Principal, source_handle: str, *, limit: int = 32) -> dict | None:
        """Read the original participant task; never append input or claim work.

        The native source handle is the only selector. Model-supplied task IDs
        and participant keys cannot widen this communication read.
        """
        if type(limit) is not int or not 1 <= limit <= 64:
            raise DomainFault(422, 'PROGRESS_LIMIT_INVALID', 'validation', 'Progress limit must be 1..64')

        def snapshot():
            return self.communication_snapshot(principal, source_handle)

        before = snapshot()
        if before['active'] is None:
            return None
        target = before['active']['handle_id']
        attempts = self.store.operation_tool_attempts(principal, target, limit=limit)
        reply_context = None
        if before['active']['window']['binding']['channel'] == 'qq':
            from .communication_sources import pending_reply_context
            try:
                with self.store.connect() as connection:
                    connection.execute('BEGIN')
                    reply_context = pending_reply_context(self.store, connection, principal, before['active'])
            except (sqlite3.Error, json.JSONDecodeError) as exc:
                # Optional conversational detail must not replace existing progress
                # or hide original ownership/fence failures (DomainFault).
                logging.getLogger(__name__).warning('active_reply_context omitted: %s', type(exc).__name__)
        if snapshot() != before:
            raise DomainFault(409, 'PROGRESS_FENCE_STALE', 'concurrency', 'Task changed while reading progress', retryable=True)
        # Keep the original public attempt owner; omit arguments, raw output,
        # internal messages and reasoning from this R2 communication projection.
        visible = ('attempt_id', 'canonical_tool_id', 'status', 'side_effect_state',
                   'error_class', 'error_code', 'recovered', 'started_ns', 'completed_ns')
        return {'task_id': target, 'status': before['active']['status'], 'phase': before['active']['window']['phase'],
                'activation_epoch': before['active']['window']['activation_epoch'],
                'input_version': before['active']['window']['version'],
                **({'fencing_token': before['active']['lease']['fencing_token']} if 'lease' in before['active'] else {}),
                'attempts': [{key: item.get(key) for key in visible} for item in attempts],
                **({'pending_reply_context': reply_context} if reply_context is not None else {}),
                'authority': 'progress_snapshot_only', 'captured_at': utc_now()}

    @staticmethod
    def assert_communication_success_allowed(connection, handle_id, owner_scope):
        """A committed unrouted outcome cannot be converted to task success."""
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='interrupt_handle_state'").fetchone():
            return
        row = connection.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE handle_id=? AND owner_scope=?',
                                 (handle_id, owner_scope)).fetchone()
        window = (json.loads(row[0]).get('interrupt_runtime') or {}).get('input_lifecycle') if row else None
        if (window and window.get('communication_role') == 'message'
                and (window.get('communication_route') or {}).get('kind') == 'UNROUTED'):
            raise DomainFault(409, 'COMMUNICATION_NONFULFILLMENT_REQUIRED', 'runtime',
                              'An unrouted message must finish through the original nonfulfillment owner')

    @staticmethod
    def communication_render_projection(store, handle_id, *, principal=None):
        """Only an owner-committed message outcome grants read-only rendering."""
        with store.connect() as db:
            db.execute('BEGIN')
            state = db.execute('SELECT owner_scope,checkpoint_json FROM interrupt_handle_state WHERE handle_id=?', (handle_id,)).fetchone()
            if state is None:
                return None
            window = (json.loads(state['checkpoint_json']).get('interrupt_runtime') or {}).get('input_lifecycle')
            if not window or window.get('communication_role', 'work') != 'message':
                return None
            authority = window.get('admitted_principal') or {}
            if principal is not None and (principal.owner_scope != state['owner_scope']
                    or principal.principal_id != authority.get('principal_id')):
                raise DomainFault(403, 'COMMUNICATION_SOURCE_INVALID', 'authorization', 'Query execution principal differs')
            route = window.get('communication_route') or {}
            from . import communication_sources
            source = communication_sources.source(store, db, handle_id, window)
            valid_route = (route.get('kind') == 'STANDALONE_REPLY' and route.get('task_input_applied') is False
                       and route.get('new_task_created') is False or
                       route.get('kind') == 'QUERY' and 'progress' in route or
                           route.get('kind') == 'UNROUTED'
                           and route.get('reason_code') in {'TARGET_UNAVAILABLE', 'R2_DECISION_UNRESOLVED'}
                           and route.get('task_input_applied') is False and route.get('new_task_created') is False)
            if (not valid_route or not route.get('request_hash')
                    or window['phase'] not in (_INPUT_OPEN_PHASES | {'FINALIZING'})
                    or not communication_sources.fence_matches(route, source)
                    or route.get('activation_epoch') != window['activation_epoch']
                    or route.get('source_sha256') != source['source_sha256']
                    or authority.get('owner_scope') != state['owner_scope'] or not authority.get('principal_id')):
                raise DomainFault(409, 'COMMUNICATION_ROUTE_INVALID', 'concurrency', 'Message has no current committed query authority', retryable=True)
            if route['kind'] == 'STANDALONE_REPLY':
                return {'kind': 'STANDALONE_REPLY', 'task_input_applied': False, 'new_task_created': False,
                        'authority': 'committed_current_message_only'}
            if route['kind'] == 'QUERY':
                return {'kind': 'QUERY', 'progress': deepcopy(route['progress']), 'authority': 'committed_query_snapshot_only'}
            return {'kind': 'UNROUTED', 'reason_code': route['reason_code'],
                    'task_input_applied': False, 'new_task_created': False,
                    'authority': 'committed_unrouted_source_only'}

    @staticmethod
    def query_render_projection(store, handle_id, *, principal=None):
        projection = DurableInterruptService.communication_render_projection(store, handle_id, principal=principal)
        if projection is not None and projection['kind'] != 'QUERY':
            raise DomainFault(409, 'COMMUNICATION_ROUTE_INVALID', 'concurrency', 'Committed outcome is not a query')
        return projection

    def communication_snapshot(self, principal, source_handle, *, connection=None, waiting=False, source_only=False):
        """Project native input/lease generations; never invent a task record."""
        if connection is None:
            with self.store.connect() as db:
                db.execute('BEGIN')
                return self.communication_snapshot(principal, source_handle, connection=db,
                                                   waiting=waiting, source_only=source_only)
        db = connection
        window = self.input_window(principal, source_handle, connection=db)
        if (window is None or window.get('communication_role') != 'message'
                or window['phase'] not in (_INPUT_OPEN_PHASES | ({'SUSPENDED'} if waiting else set()))
                or (window.get('admitted_principal') or {}).get('principal_id') != principal.principal_id
                or self._effective_state(db, principal.owner_scope, source_handle) != 'RUNNING'):
            raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Message input authority differs')
        binding = window['binding']

        from . import communication_sources
        source = communication_sources.source(self.store, db, source_handle, window, waiting=waiting)
        if source_only:
            return source
        target = communication_sources.target_handle(db, binding, source_handle)
        active = None
        if target:
            operation = db.execute('SELECT status FROM operations WHERE owner_scope=? AND handle_id=?',
                                   (principal.owner_scope, target)).fetchone()
            if operation and operation[0] in _ACTIVE_OPERATION_STATES:
                task = self.input_window(principal, target, connection=db)
                if (task is None or task['binding'] != binding or task.get('communication_role', 'work') != 'work'):
                    raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Original work owner differs', retryable=True)
                try:
                    task_source = communication_sources.source(self.store, db, target, task, target=True)
                except DomainFault as exc:
                    if exc.code not in {'LEGACY_WEB_SOURCE_UNPROVEN', 'NATIVE_TYPED_TARGET_UNPROVEN'}:
                        raise
                    return {'source': source, 'active': None,
                            'target_unavailable': {'reason_code': exc.code}}
                state = db.execute('SELECT intent_revision FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?',
                                   (principal.owner_scope, target)).fetchone()
                sequence = db.execute('SELECT COALESCE(MAX(queue_seq),0)+1 FROM interrupt_queue WHERE owner_scope=? AND handle_id=?',
                                      (principal.owner_scope, target)).fetchone()[0]
                active = {**task_source, 'intent_revision': state[0], 'next_queue_sequence': sequence, 'status': operation[0]}
        return {'source': source, 'active': active}

    @staticmethod
    def _communication_source_fence(source):
        from .communication_sources import fence
        return fence(source)

    def rebind_runtime_communication(self, principal, source_handle):
        """Renew only the source proof after original Runtime recovery admission."""
        from . import runtime_ownership, communication_sources
        with self._input_transaction() as db:
            document, window = self._input_document(db, principal, source_handle)
            route = (window or {}).get('communication_route') or {}
            if (not window or window['binding']['channel'] not in {'web-local-agent', 'qq'}
                    or window.get('communication_role') != 'message' or route.get('kind') not in {'QUERY', 'UNROUTED', 'STANDALONE_REPLY'}):
                return
            runtime_ownership.assert_current(self.store, db, source_handle, epoch=window['activation_epoch'])
            if window['binding']['channel'] == 'qq':
                # Runtime recovery renews its execution token and input epoch,
                # while the finished inbox worker released its separate message
                # lease. Rebind both original owners in this transaction before
                # asking the read-only projection for a current source proof.
                resource = self.input_resource_key(window, source_handle)
                lease = communication_sources.qq_lease(db, principal.owner_scope, resource, source_handle)
                if lease is None:
                    context = runtime_ownership.current(self.store, source_handle)
                    authority = window.get('admitted_principal') or {}
                    if (context is None or not runtime_ownership.matches(self.store, db, context)
                            or context['activation_epoch'] != window['activation_epoch']
                            or any(authority.get(key) != getattr(principal, key) for key in
                                ('owner_scope', 'principal_id', 'principal_type'))):
                        raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency',
                            'Original admitted Runtime recovery is unavailable', retryable=True)
                    prior = self.communication_snapshot(principal, source_handle, source_only=True,
                        connection=db, waiting=True)
                    if prior['source_sha256'] != route.get('source_sha256') or not route.get('request_hash'):
                        raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency',
                            'Recovered message source changed')
                    from .qq_input_admission import claim_execution_continuation
                    claim_execution_continuation(self.store, principal, source_handle, window['binding'],
                        connection=db, communication_role='message')
            source = self.communication_snapshot(principal, source_handle, source_only=True, connection=db)
            if route.get('source_sha256') != source['source_sha256'] or not route.get('request_hash'):
                raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Recovered message source changed')
            window = {**window, 'version': window['version'] + 1, 'communication_route': {
                **route, **communication_sources.fence(source), 'activation_epoch': window['activation_epoch']}, 'updated_at': utc_now()}
            self._save_input_window(db, principal, source_handle, document, window)

    def rebind_communication_query(self, principal, source_handle, *, connection):
        """Recover a committed query at the original admission lease boundary."""
        window = self.input_window(principal, source_handle, connection=connection)
        route = (window or {}).get('communication_route') or {}
        if not window or window.get('communication_role') != 'message' or route.get('kind') not in {'QUERY', 'UNROUTED', 'STANDALONE_REPLY'}:
            return window
        source = self.communication_snapshot(principal, source_handle, connection=connection, source_only=True)
        valid_route = (route.get('kind') == 'STANDALONE_REPLY' and route.get('task_input_applied') is False
                       and route.get('new_task_created') is False or
                       route.get('kind') == 'QUERY' and 'progress' in route or
                       route.get('kind') == 'UNROUTED' and route.get('task_input_applied') is False
                       and route.get('new_task_created') is False
                       and route.get('reason_code') in {'TARGET_UNAVAILABLE', 'R2_DECISION_UNRESOLVED'})
        if (route.get('source_sha256') != source['source_sha256'] or not valid_route
                or not route.get('request_hash') or window['phase'] not in {'PREPARING', 'DECIDING'}):
            raise DomainFault(409, 'COMMUNICATION_ROUTE_INVALID', 'concurrency', 'Committed query source cannot be recovered')
        if connection.execute('SELECT 1 FROM runtime_checkpoints WHERE owner_scope=? AND handle_id=?',
                              (principal.owner_scope, source_handle)).fetchone():
            raise DomainFault(409, 'COMMUNICATION_ROUTE_INVALID', 'concurrency', 'Query execution recovery belongs to Runtime')
        document, window = self._input_document(connection, principal, source_handle)
        route = {**route, 'activation_epoch': window['activation_epoch'],
                 'source_fencing_token': source['lease']['fencing_token']}
        window = {**window, 'communication_route': route, 'version': window['version'] + 1, 'updated_at': utc_now()}
        return self._save_input_window(connection, principal, source_handle, document, window)

    def commit_unrouted_message(self, principal, source_handle, source_snapshot, reason_code, request_hash):
        """Commit failure to route a validated message, with no target-side write."""
        if reason_code not in {'TARGET_UNAVAILABLE', 'R2_DECISION_UNRESOLVED'}:
            raise DomainFault(422, 'COMMUNICATION_ROUTE_INVALID', 'validation', 'Unrouted reason is not closed')
        with self._input_transaction() as db:
            current = self.communication_snapshot(principal, source_handle, connection=db, source_only=True)
            if current != source_snapshot:
                raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Unrouted source became stale', retryable=True)
            if current['window'].get('communication_route') is not None:
                raise DomainFault(409, 'COMMUNICATION_ROUTE_REUSED', 'conflict', 'Message already has a committed outcome')
            document, window = self._input_document(db, principal, source_handle)
            route = {'kind': 'UNROUTED', 'reason_code': reason_code, 'task_input_applied': False,
                     'new_task_created': False, 'request_hash': request_hash,
                     'source_sha256': current['source_sha256'], **self._communication_source_fence(current),
                     'activation_epoch': window['activation_epoch']}
            window = {**window, 'communication_route': route, 'version': window['version'] + 1, 'updated_at': utc_now()}
            self._save_input_window(db, principal, source_handle, document, window)
            return deepcopy(route)

    def commit_communication_route(self, principal, source_handle, snapshot, route, *, consume=None):
        """CAS the original route and optional mailbox/source settlement together."""
        with self._input_transaction() as db:
            standalone = route.get('kind') == 'STANDALONE_REPLY'
            if standalone:
                if (set(route) != {'kind', 'request_hash', 'task_input_applied', 'new_task_created'}
                        or route.get('task_input_applied') is not False or route.get('new_task_created') is not False
                        or consume is not None):
                    raise DomainFault(422, 'COMMUNICATION_ROUTE_INVALID', 'validation', 'Standalone reply cannot apply work')
                self._assert_communication_work_policy(db, principal, source_handle)
                current = {'source': self.communication_snapshot(principal, source_handle, connection=db, source_only=True)}
                snapshot = {'source': snapshot['source']}
            else:
                current = self.communication_snapshot(principal, source_handle, connection=db)
            prior = current['source']['window'].get('communication_route')
            if prior is not None:
                if prior.get('request_hash') == route.get('request_hash'):
                    return deepcopy(prior)
                raise DomainFault(409, 'COMMUNICATION_ROUTE_REUSED', 'conflict', 'Message already has another route')
            if current != snapshot:
                raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Communication decision became stale', retryable=True)
            if route.get('kind') == 'MAILBOX' and route.get('intent') == 'NEW_WORK':
                self._assert_communication_work_policy(db, principal, source_handle)
            document, window = self._input_document(db, principal, source_handle)
            route = {**deepcopy(route), 'source_sha256': current['source']['source_sha256'],
                     **self._communication_source_fence(current['source']),
                     'activation_epoch': window['activation_epoch']}
            window = {**window, 'communication_route': route, 'version': window['version'] + 1, 'updated_at': utc_now()}
            self._save_input_window(db, principal, source_handle, document, window)
            if consume is not None:
                consume(db, current, route)
            return deepcopy(route)

    @staticmethod
    def _assert_communication_work_policy(connection, principal, source_handle):
        admission = connection.execute('SELECT payload_json FROM domain_events WHERE stream_id=? '
            "AND event_type='qq.normalized_observation_admitted' ORDER BY stream_seq DESC LIMIT 1",
            (f'operation:{source_handle}',)).fetchone()
        if admission is not None and json.loads(admission[0]).get('activation_permitted') is not True:
            raise DomainFault(403, 'COMMUNICATION_NEW_WORK_NOT_AUTHORIZED', 'authorization',
                              'Original QQ admission permits no new task activation')

    def wait_communication_work(self, principal, source_handle, *, connection):
        """Keep the original inbox as the only scheduler of a capacity waiter."""
        window = self.input_window(principal, source_handle, connection=connection)
        route = (window or {}).get('communication_route') or {}
        if (window is None or window.get('communication_role') != 'message'
                or route.get('kind') != 'MAILBOX' or route.get('intent') != 'NEW_WORK' or route.get('state') != 'WAITING'):
            raise DomainFault(409, 'COMMUNICATION_ROUTE_INVALID', 'concurrency', 'No committed new-work decision')
        self.transition_input_window(principal, source_handle, expected_version=window['version'], phase='SUSPENDED', connection=connection)
        if window['binding']['channel'] == 'web-local-agent':
            from .local_agent import enqueue_accepted_communication
            enqueue_accepted_communication(self.store, principal, source_handle, window, connection)
            return
        connection.execute("UPDATE qq_turn_leases SET status='RELEASED',released_at=? WHERE handle_id=? AND owner_scope=? AND status='ACTIVE'",
                           (utc_now(), source_handle, principal.owner_scope))

        connection.execute("UPDATE qq_inbox SET status='ACCEPTED',updated_at=? WHERE handle_id=? AND owner_scope=?",
                           (utc_now(), source_handle, principal.owner_scope))

    def settle_communication_source(self, principal, source_handle, target, *, classification, connection):
        """Close the accepted Web message in the same mailbox CAS transaction."""
        from .runtime_ownership import assert_current
        window = self.input_window(principal, source_handle, connection=connection)
        assert_current(self.store, connection, source_handle, epoch=window['activation_epoch'])
        result = {'conversation_id': window['binding']['conversation_id'], 'classification': classification}
        if classification != 'ack_only':
            result['merged_into_handle'] = target
        connection.execute("UPDATE operations SET status='completed',result_json=?,error_json=NULL,updated_at=? WHERE handle_id=? AND owner_scope=?",
                           (json.dumps(result), utc_now(), source_handle, principal.owner_scope))
        self.transition_input_window(principal, source_handle, expected_version=window['version'], phase='CLOSED', connection=connection)
        self.store._append_public_event(connection, source_handle, 'done', result, principal.principal_id)
        self.store._append_event(connection, 'chain:' + source_handle, 'input.communication_settled', principal.principal_id,
                                 result, correlation_id=source_handle)

    def communication_receipt(self, principal, source_handle, request_hash):
        """Replay only the same committed native-source decision after settlement."""
        with self.store.connect() as db:
            window = self.input_window(principal, source_handle, connection=db)
            route = (window or {}).get('communication_route')
            if route is None:
                return None
            if window['binding']['channel'] == 'web-local-agent':
                from .communication_sources import web_payload
                payload = web_payload(db, principal.owner_scope, source_handle, window)
            else:
                row = db.execute('SELECT payload_json FROM qq_inbox WHERE owner_scope=? AND handle_id=?',
                                 (principal.owner_scope, source_handle)).fetchone()
                payload = row[0] if row else None
            if (route.get('request_hash') != request_hash or payload is None
                    or route.get('source_sha256') != _sha256(payload)
                    or (window.get('admitted_principal') or {}).get('principal_id') != principal.principal_id):
                raise DomainFault(409, 'COMMUNICATION_ROUTE_REUSED', 'conflict', 'Committed route identity differs')
            return deepcopy(route)

    def promote_web_communication(self, principal, source_handle, *, connection):
        from .communication_sources import web_payload, work_handles
        from . import runtime_ownership
        document, window = self._input_document(connection, principal, source_handle)
        route = (window or {}).get('communication_route') or {}
        if (not window or window['binding']['channel'] != 'web-local-agent'
                or window.get('communication_role') != 'message' or window['phase'] != 'SUSPENDED'
                or route.get('kind') != 'MAILBOX' or route.get('intent') != 'NEW_WORK' or route.get('state') != 'WAITING'
                or (window.get('admitted_principal') or {}).get('principal_id') != principal.principal_id):
            raise DomainFault(409, 'COMMUNICATION_ROUTE_INVALID', 'concurrency', 'No original Web work waiter')
        payload = web_payload(connection, principal.owner_scope, source_handle, window)
        if route.get('source_sha256') != _sha256(payload):
            raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Waiting source changed')
        if runtime_ownership.live(runtime_ownership.read(self.store, connection, source_handle)):
            raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency', 'Message worker has not settled', retryable=True)
        if work_handles(connection, principal.owner_scope, window['binding']['conversation_id'], principal.principal_id, exclude=source_handle):
            raise DomainFault(409, 'CONVERSATION_OPERATION_ACTIVE', 'conflict', 'Original work remains active')
        window = {**window, 'communication_role': 'work', 'phase': 'PREPARING', 'version': window['version'] + 1,
                  'activation_epoch': window['activation_epoch'] + 1, 'communication_route': {**route, 'state': 'WORK'}, 'updated_at': utc_now()}
        self._save_input_window(connection, principal, source_handle, document, window)
        connection.execute("UPDATE operations SET status='accepted',updated_at=? WHERE handle_id=? AND owner_scope=? AND status='waiting'",
                           (utc_now(), source_handle, principal.owner_scope))

    def reconsider_standalone_work(self, principal, source_handle, diagnostic, *, activation_epoch):
        """Correct an unsent accepted execution promise through original work admission.

        The independent review owns the semantic decision. This owner verifies
        its exact request/epoch proof and original capacity, never infers work
        from a keyword or gives execution tools to a communication-only reply.
        """
        if (diagnostic.get('code') != 'RENDER_EXECUTION_OBLIGATION_GAP'
                or diagnostic.get('review_owner') != 'claim_entailment'):
            return None
        from . import runtime_ownership, communication_sources, qq_persona_render
        from .qq_effective_input import project
        from .qq_input_admission import replied_to_known_bot
        with self._input_transaction() as db:
            document, window = self._input_document(db, principal, source_handle)
            route = (window or {}).get('communication_route') or {}
            if (not window or window['binding']['channel'] != 'qq'
                    or window.get('communication_role') != 'message'
                    or route.get('kind') != 'STANDALONE_REPLY'):
                return None
            def reject(message):
                raise DomainFault(409, 'COMMUNICATION_EXECUTION_RECONSIDERATION_INVALID',
                    'concurrency', message, retryable=True)
            current = runtime_ownership.current(self.store, source_handle)
            authority = window.get('admitted_principal') or {}
            if (current is None or not runtime_ownership.matches(self.store, db, current)
                    or current['activation_epoch'] != activation_epoch
                    or window['activation_epoch'] != activation_epoch
                    or window['phase'] != 'EXECUTING'
                    or self._effective_state(db, principal.owner_scope, source_handle) != 'RUNNING'
                    or any(authority.get(key) != getattr(principal, key) for key in
                        ('owner_scope', 'principal_id', 'principal_type'))
                    or set(authority.get('capabilities') or []) != set(principal.capabilities)):
                reject('Original execution worker or input authority changed')
            checkpoint = db.execute('SELECT activation_epoch,checkpoint_json FROM runtime_checkpoints '
                'WHERE handle_id=? AND owner_scope=?', (source_handle, principal.owner_scope)).fetchone()
            saved = json.loads(checkpoint['checkpoint_json']) if checkpoint else {}
            prepared = (saved.get('progress_state') or {}).get(qq_persona_render.STATE_KEY) or {}
            obligation = diagnostic.get('execution_obligation') or {}
            projection = obligation.get('source_projection') or {}
            execution = obligation.get('execution_state') or {}
            expected = {'owner_scope': principal.owner_scope, 'handle_id': source_handle,
                'input_sha256': prepared.get('input_sha256'),
                'evidence_sha256': prepared.get('evidence_sha256'), 'activation_epoch': activation_epoch}
            if (checkpoint is None or checkpoint['activation_epoch'] != activation_epoch
                    or any(not isinstance(expected[key], str) or not expected[key] for key in
                        ('input_sha256', 'evidence_sha256'))
                    or obligation.get('claim_id') not in {'outgoing:delivery-fulfillment', 'preparation:delivery-fulfillment'}
                    or projection.get('check_kind') != 'delivery_fulfillment'
                    or execution.get('binding') != expected or execution.get('completed_tool_count') != 0
                    or execution.get('work_state') != 'finalizing_current_reply'
                    or execution.get('durable_continuation') is not None
                    or saved.get('completed_tools')):
                reject('Independent execution review does not match the current unsent preparation')
            from . import qq_claim_entailment as entailment
            review = prepared.get(entailment.STATE_KEY) or {}
            result, review_error = entailment.parse(review.get('response') or {}, review)
            original_claim = next((item for item in (review.get('input') or {}).get('claims') or []
                if item.get('claim_id') == obligation.get('claim_id')), None)
            checked = next((item for item in (result or {}).get('checks') or []
                if item.get('claim_id') == obligation.get('claim_id')), None)
            if (review_error is not None or original_claim != projection or checked is None
                    or checked.get('failure_kind') != 'unfulfilled_execution'
                    or checked.get('supported') is not False
                    or checked.get('source_spans') != obligation.get('source_spans')
                    or ((review.get('input') or {}).get('delivery_context') or {}).get('execution_state') != execution):
                reject('Execution diagnostic is not the original parsed independent review')
            source = communication_sources.source(self.store, db, source_handle, window)
            if (route.get('source_sha256') != source['source_sha256']
                    or route.get('activation_epoch') != activation_epoch
                    or not communication_sources.fence_matches(route, source) or not route.get('request_hash')):
                reject('Original communication source fence changed')
            effective = project(db, principal.owner_scope, source_handle, saved.get('body') or {}, window=window)
            inputs = [effective['root_input'], *(effective.get('accepted_inputs') or [])] if effective else []
            originals = {'input:' + item['source_handle_id']: item for item in inputs}
            supports = {row.get('record_id'): row for row in projection.get('support_sources') or []
                if isinstance(row, dict) and row.get('kind') == 'original_input'}
            anchored = False
            for anchor in obligation.get('source_spans') or []:
                if not isinstance(anchor, dict):
                    continue
                native = originals.get(anchor.get('record_id'))
                support = supports.get(anchor.get('record_id'))
                if (native and support and native['envelope']['sender_qq'] == window['binding']['participant_id']
                        and support.get('speaker_qq') == native['envelope']['sender_qq'] == anchor.get('speaker_qq')
                        and support.get('text') == native['authored_text']
                        and isinstance(anchor.get('span'), str) and anchor['span'].strip()
                        and anchor['span'] in native['authored_text']):
                    anchored = True
            if not anchored:
                reject('Execution obligation lacks the original same-participant request anchor')
            row = db.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                (source_handle, principal.owner_scope)).fetchone()
            payload = json.loads(row['payload_json'])
            parts = payload.get('message') if isinstance(payload.get('message'), list) else []
            addressed = {str((part.get('data') or {}).get('qq')) for part in parts
                if isinstance(part, dict) and part.get('type') == 'at'}
            reply = next((str((part.get('data') or {}).get('id')) for part in parts
                if isinstance(part, dict) and part.get('type') == 'reply'), None)
            if (window['binding']['group_id'] and row['bot_identity'] not in addressed
                    and not replied_to_known_bot(self.store, row, reply, window['binding']['group_id'])):
                reject('Original source does not address the bot for execution admission')
            self._assert_communication_work_policy(db, principal, source_handle)
            # Even failed/unknown attempts and canceled deliveries retain their
            # original owner. This path is only for a wholly unsent, effect-free
            # communication proposal, not reconciliation of work already done.
            for table in ('tool_executions', 'qq_runtime_deliveries', 'qq_runtime_feedback'):
                if db.execute('SELECT 1 FROM ' + table + ' WHERE handle_id=? AND owner_scope=? LIMIT 1',
                        (source_handle, principal.owner_scope)).fetchone():
                    reject('An original tool or delivery owner already holds effects')
            if db.execute('SELECT 1 FROM workspace_write_intents WHERE handle_id=? AND owner_scope=? LIMIT 1',
                    (source_handle, principal.owner_scope)).fetchone():
                reject('Original workspace write owner already holds effects')
            if db.execute('SELECT 1 FROM qq_deliveries WHERE owner_scope=? AND (source_ref=? OR correlation_id=?) LIMIT 1',
                    (principal.owner_scope, source_handle, source_handle)).fetchone():
                reject('An original delivery intent already exists')
            revised = {**route, 'kind': 'MAILBOX', 'intent': 'NEW_WORK', 'state': 'WAITING',
                'reconsidered_from': 'STANDALONE_REPLY', 'reconsideration_code': diagnostic['code']}
            window = {**window, 'communication_route': revised, 'version': window['version'] + 1, 'updated_at': utc_now()}
            self._save_input_window(db, principal, source_handle, document, window)
            result = self.promote_waiting_message(principal, source_handle, connection=db, runtime_epoch=activation_epoch)
            if result['kind'] != 'WORK':
                raise DomainFault(409, 'QQ_PARTICIPANT_BUSY', 'concurrency',
                    'Original work capacity is occupied; retain this accepted operation', retryable=True)
            self.store._append_event(db, 'chain:' + source_handle, 'input.communication_execution_reconsidered',
                principal.principal_id, {'activation_epoch': activation_epoch, 'original_route': route,
                    'diagnostic': deepcopy(diagnostic), 'source_sha256': source['source_sha256'],
                    'same_operation': True, 'new_task_created': False}, correlation_id=source_handle)
            return result

    def request_standalone_tools(self, principal, source_handle, request, *, activation_epoch):
        """Admit the original unsent R2 request through the existing work owner.

        The caller verifies the effective authorized catalog; this owner verifies
        the saved response and native source before changing only the original
        operation's route. A model request creates no capabilities or file grants.
        """
        from . import runtime_ownership, communication_sources
        from .qq_effective_input import project
        from .qq_input_admission import replied_to_known_bot

        def reject(message):
            raise DomainFault(409, 'COMMUNICATION_TOOL_REQUEST_INVALID',
                'concurrency', message, retryable=True)

        if (type(request) is not dict
                or set(request) != {'tool_ids', 'reason', 'source_quote', 'source_handle_id'}
                or request.get('source_handle_id') != source_handle
                or type(request.get('tool_ids')) is not list or not request['tool_ids']
                or len(request['tool_ids']) > 32
                or any(type(tool) is not str or not tool.strip() or len(tool) > 200 for tool in request['tool_ids'])
                or len(set(request['tool_ids'])) != len(request['tool_ids'])
                or any(type(request.get(key)) is not str or not request[key].strip()
                    for key in ('reason', 'source_quote'))
                or any(len(request[key]) > 4000 for key in ('reason', 'source_quote'))):
            reject('Tool request must identify exact tools and the original source quote')
        with self._input_transaction() as db:
            document, window = self._input_document(db, principal, source_handle)
            route = (window or {}).get('communication_route') or {}
            promoted = bool(window and window.get('communication_role') == 'work'
                and route.get('kind') == 'MAILBOX' and route.get('intent') == 'NEW_WORK'
                and route.get('state') == 'WORK' and route.get('reconsidered_from') == 'STANDALONE_REPLY'
                and route.get('reconsideration_code') == 'R2_TOOL_ACCESS_REQUEST')
            if (not window or window['binding']['channel'] != 'qq'
                    or not (promoted or window.get('communication_role') == 'message'
                        and route.get('kind') == 'STANDALONE_REPLY')):
                reject('Only the original standalone message can request work tools')
            current = runtime_ownership.current(self.store, source_handle)
            authority = window.get('admitted_principal') or {}
            if (current is None or not runtime_ownership.matches(self.store, db, current)
                    or current['activation_epoch'] != activation_epoch
                    or window['activation_epoch'] != activation_epoch
                    or window['phase'] != 'EXECUTING'
                    or self._effective_state(db, principal.owner_scope, source_handle) != 'RUNNING'
                    or any(authority.get(key) != getattr(principal, key) for key in
                        ('owner_scope', 'principal_id', 'principal_type'))
                    or set(authority.get('capabilities') or []) != set(principal.capabilities)):
                reject('Original runtime worker or admitted authority changed')
            checkpoint = db.execute('SELECT activation_epoch,checkpoint_json FROM runtime_checkpoints '
                'WHERE handle_id=? AND owner_scope=?', (source_handle, principal.owner_scope)).fetchone()
            saved = json.loads(checkpoint['checkpoint_json']) if checkpoint else {}
            recorded = (saved.get('progress_state') or {}).get('tool_access_request') or {}
            response = recorded.get('response')
            if (checkpoint is None or checkpoint['activation_epoch'] != activation_epoch
                    or recorded.get('activation_epoch') != activation_epoch
                    or recorded.get('request') != request or type(response) is not dict
                    or response.get('tool_calls') or saved.get('completed_tools')):
                reject('Tool request is not the current saved R2 control response')
            duplicate_keys = []
            def closed_pairs(items):
                result = {}
                for key, value in items:
                    if key in result:
                        duplicate_keys.append(key)
                    result[key] = value
                return result
            try:
                control = json.loads(response.get('content'), object_pairs_hook=closed_pairs)
            except (TypeError, ValueError):
                reject('Tool request response must contain the exact control envelope')
            if duplicate_keys or control != {'preparation_request': request}:
                reject('Tool request response does not match the saved request')
            if not promoted:
                # A committed admission must remain recoverable when a provider
                # or tool is later disabled. Its receipt returns only the current
                # original work claim; fresh dispatch still owns tool authority.
                for tool in request['tool_ids']:
                    registered = db.execute('SELECT status,schema_json FROM tool_registry WHERE tool_id=?', (tool,)).fetchone()
                    if registered is None or registered['status'] != 'ENABLED':
                        reject('Requested tool is not an enabled canonical registry tool')
                    alias = json.loads(registered['schema_json']).get('x_native_alias')
                    if alias is not None and (type(alias) is not dict or alias.get('owner_scope') != principal.owner_scope):
                        reject('Requested tool alias belongs to another owner')
            source = communication_sources.source(self.store, db, source_handle, window)
            if (route.get('source_sha256') != source['source_sha256'] or not route.get('request_hash')
                    or not promoted and (route.get('activation_epoch') != activation_epoch
                        or not communication_sources.fence_matches(route, source))):
                reject('Original communication source fence changed')
            effective = project(db, principal.owner_scope, source_handle, saved.get('body') or {}, window=window)
            native = (effective or {}).get('root_input') or {}
            if (native.get('source_handle_id') != source_handle
                    or (native.get('envelope') or {}).get('sender_qq') != window['binding']['participant_id']
                    or request['source_quote'] not in str(native.get('authored_text') or '')):
                reject('Tool request quote is not the original same-participant input')
            row = db.execute('SELECT * FROM qq_inbox WHERE handle_id=? AND owner_scope=?',
                (source_handle, principal.owner_scope)).fetchone()
            if row is None:
                reject('Original native message is unavailable')
            payload = json.loads(row['payload_json'])
            parts = payload.get('message') if isinstance(payload.get('message'), list) else []
            addressed = {str((part.get('data') or {}).get('qq')) for part in parts
                if isinstance(part, dict) and part.get('type') == 'at'}
            reply = next((str((part.get('data') or {}).get('id')) for part in parts
                if isinstance(part, dict) and part.get('type') == 'reply'), None)
            if (window['binding']['group_id'] and row['bot_identity'] not in addressed
                    and not replied_to_known_bot(self.store, row, reply, window['binding']['group_id'])):
                reject('Original source does not address the bot for tool admission')
            self._assert_communication_work_policy(db, principal, source_handle)
            if promoted:
                previous = db.execute("SELECT actor_id,payload_json FROM domain_events WHERE stream_id=? "
                    "AND correlation_id=? AND event_type='input.communication_tools_requested' ORDER BY stream_seq DESC LIMIT 1",
                    ('chain:' + source_handle, source_handle)).fetchone()
                receipt = json.loads(previous['payload_json']) if previous else {}
                original_route = receipt.get('original_route') or {}
                if (previous is None or previous['actor_id'] != principal.principal_id
                        or receipt.get('request') != request
                        or receipt.get('source_sha256') != source['source_sha256']
                        or original_route.get('source_sha256') != source['source_sha256']
                        or original_route.get('request_hash') != route.get('request_hash')
                        or original_route.get('kind') != 'STANDALONE_REPLY'
                        or type(receipt.get('activation_epoch')) is not int
                        or receipt['activation_epoch'] > activation_epoch):
                    reject('Promoted request lacks the exact original admission receipt')
                lease = source['lease']
                if (lease['handle_id'] != source_handle
                        or lease['resource_key'] != self.input_resource_key(window, source_handle)):
                    reject('Promoted request does not own the current work lease')
                return {'kind': 'WORK', 'claim': {'resource_key': lease['resource_key'],
                    'fencing_token': lease['fencing_token'], 'window': deepcopy(window),
                    'target_handle_id': source_handle}}
            for table in ('tool_executions', 'workspace_write_intents', 'qq_runtime_deliveries', 'qq_runtime_feedback'):
                if db.execute('SELECT 1 FROM ' + table + ' WHERE handle_id=? AND owner_scope=? LIMIT 1',
                        (source_handle, principal.owner_scope)).fetchone():
                    reject('An original tool, write or delivery owner already holds effects')
            if db.execute('SELECT 1 FROM qq_deliveries WHERE owner_scope=? AND (source_ref=? OR correlation_id=?) LIMIT 1',
                    (principal.owner_scope, source_handle, source_handle)).fetchone():
                reject('An original delivery intent already exists')
            revised = {**route, 'kind': 'MAILBOX', 'intent': 'NEW_WORK', 'state': 'WAITING',
                'reconsidered_from': 'STANDALONE_REPLY', 'reconsideration_code': 'R2_TOOL_ACCESS_REQUEST'}
            window = {**window, 'communication_route': revised, 'version': window['version'] + 1, 'updated_at': utc_now()}
            self._save_input_window(db, principal, source_handle, document, window)
            result = self.promote_waiting_message(principal, source_handle, connection=db, runtime_epoch=activation_epoch)
            if result['kind'] != 'WORK':
                raise DomainFault(409, 'QQ_PARTICIPANT_BUSY', 'concurrency',
                    'Original work capacity is occupied; retain the saved tool request', retryable=True)
            self.store._append_event(db, 'chain:' + source_handle, 'input.communication_tools_requested',
                principal.principal_id, {'activation_epoch': activation_epoch, 'original_route': route,
                    'request': deepcopy(request), 'source_sha256': source['source_sha256'],
                    'same_operation': True, 'new_task_created': False}, correlation_id=source_handle)
            return result

    def promote_waiting_message(self, principal, source_handle, *, connection=None, runtime_epoch=None):
        """Move the existing message operation to the original capacity-one work lease."""
        from .qq_input_admission import claim_execution_continuation
        with self._input_transaction(connection) as db:
            document, window = self._input_document(db, principal, source_handle)
            route = (window or {}).get('communication_route') or {}
            if route.get('kind') != 'MAILBOX' or route.get('intent') != 'NEW_WORK' or route.get('state') != 'WAITING':
                raise DomainFault(409, 'COMMUNICATION_ROUTE_INVALID', 'concurrency', 'Message is not waiting for new work')
            if runtime_epoch is not None:
                from . import runtime_ownership
                current = runtime_ownership.current(self.store, source_handle)
                if (current is None or not runtime_ownership.matches(self.store, db, current)
                        or current['activation_epoch'] != runtime_epoch or window['activation_epoch'] != runtime_epoch
                        or route.get('reconsidered_from') != 'STANDALONE_REPLY'):
                    raise DomainFault(409, 'COMMUNICATION_FENCE_STALE', 'concurrency',
                        'Original Runtime work promotion authority changed', retryable=True)
            try:
                # Validate only this source here. Target-side errors must never
                # be mistaken for a permanent refusal of the waiting message.
                source = self.communication_snapshot(principal, source_handle, connection=db,
                                                     waiting=True, source_only=True)
                if route.get('source_sha256') != source['source_sha256']:
                    raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Waiting message source changed')
                self._assert_communication_work_policy(db, principal, source_handle)
            except DomainFault as exc:
                from .input_control import OperationInputControlAdapter
                if OperationInputControlAdapter(self.store, self).reject_waiting_preparation(
                        principal, source_handle, expected_window=window, fault=exc, connection=db):
                    return {'kind': 'SETTLED', 'rejected': True}
                raise
            # A suspended task remains an addressable communication target for
            # queries/continuation after releasing its work lease. It does not
            # occupy capacity for an already committed, independent NEW_WORK.
            # Check the original capacity owner in this same write transaction;
            # do not use the semantic routing snapshot to decide admission.
            from .communication_sources import qq_lease
            resource = self.input_resource_key({'binding': window['binding']}, source_handle)
            if qq_lease(db, principal.owner_scope, resource) is not None:
                return {'kind': 'WAITING'}
            old_resource = self.input_resource_key(window, source_handle)
            db.execute("UPDATE qq_turn_leases SET status='RELEASED',released_at=? WHERE resource_key=? "
                       "AND owner_scope=? AND handle_id=? AND status='ACTIVE'", (utc_now(), old_resource, principal.owner_scope, source_handle))
            claim = claim_execution_continuation(self.store, principal, source_handle, window['binding'],
                                                connection=db, communication_role='work')
            window = {**window, 'communication_role': 'work', 'phase': 'PREPARING' if runtime_epoch is None else 'EXECUTING',
                      'version': window['version'] + 1, 'activation_epoch': window['activation_epoch'] + (runtime_epoch is None),
                      'communication_route': {**route, 'state': 'WORK'}, 'updated_at': utc_now()}
            self._save_input_window(db, principal, source_handle, document, window)
            return {'kind': 'WORK', 'claim': {**claim, 'window': window, 'target_handle_id': source_handle}}

    def admit_web_input(self, principal, handle_id, body, *, activation_epoch=1, connection=None):
        """Classify admission from original same-actor work, never a request role."""
        from .communication_sources import work_handles
        binding = {'owner_scope': principal.owner_scope, 'channel': 'web-local-agent',
            'endpoint_id': '', 'bot_identity': '', 'archive_id': '',
            'conversation_id': str(body['conversation_id']), 'participant_id': principal.principal_id, 'group_id': ''}
        with self._input_transaction(connection) as db:
            prior = self.input_window(principal, handle_id, connection=db)
            if prior is not None:
                return prior
            request_hash = _sha256(json.dumps(body, sort_keys=True, ensure_ascii=False))
            identity = db.execute('SELECT request_hash FROM idempotency WHERE principal_id=? AND key=? AND handle_id=?',
                (principal.principal_id, body.get('client_message_id'), handle_id)).fetchone()
            if identity is None or identity[0] != request_hash:
                raise DomainFault(409, 'COMMUNICATION_SOURCE_INVALID', 'concurrency', 'Accepted Web request identity differs')
            role = 'message' if work_handles(db, principal.owner_scope, binding['conversation_id'],
                                            principal.principal_id, exclude=handle_id) else 'work'
            return self.admit_input_window(principal, handle_id, binding=binding,
                activation_epoch=activation_epoch, connection=db, communication_role=role,
                accepted_source={'message': body['message'], 'client_message_id': body['client_message_id'],
                    'attachments': deepcopy(body.get('attachments') or []), 'request_hash': request_hash})

    def admit_input_window(self, principal: Principal, handle_id: str, *, binding: dict,
                           phase: str = "PREPARING", activation_epoch: int = 0,
                           connection=None, communication_role: str = "work", accepted_source=None) -> dict:
        """Open the existing operation's input lifecycle, without a ready checkpoint."""
        if (type(binding) is not dict or set(binding) != _INPUT_BINDING_KEYS
                or any(type(v) is not str for v in binding.values())
                or any(not binding[k] for k in ("owner_scope", "channel", "conversation_id", "participant_id"))
                or binding["owner_scope"] != principal.owner_scope
                or binding["channel"] == "qq" and bool(binding["endpoint_id"]) != bool(binding["bot_identity"])):
            raise DomainFault(422, "INPUT_BINDING_INVALID", "validation", "Input binding must have the exact owner and identity fields")
        if phase not in _INPUT_OPEN_PHASES:
            raise DomainFault(422, "INPUT_WINDOW_INVALID", "validation", "Initial input phase must be open")
        if communication_role not in {"work", "message"}:
            raise DomainFault(422, "INPUT_WINDOW_INVALID", "validation", "Invalid communication role")
        self._input_integer(activation_epoch, "activation_epoch")
        with self._input_transaction(connection) as db:
            inbound = None
            if binding["channel"] == "qq" and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_inbox'").fetchone():
                inbound = db.execute("SELECT endpoint_id,bot_identity,payload_json,owner_scope FROM qq_inbox WHERE handle_id=?",
                                     (handle_id,)).fetchone()
                if inbound is not None:
                    payload = json.loads(inbound[2] or "{}")
                    sender = str(payload.get("user_id") or (payload.get("sender") or {}).get("user_id") or "unknown")
                    if (binding["endpoint_id"] != inbound[0] or binding["bot_identity"] != inbound[1]
                            or binding["owner_scope"] != inbound[3] or binding["participant_id"] != sender
                            or binding["group_id"] != str(payload.get("group_id") or "")):
                        raise DomainFault(409, "INPUT_OWNER_MISMATCH", "conflict", "Native QQ binding differs from its durable observation")
            if communication_role == "message" and inbound is None and not (
                    binding['channel'] == 'web-local-agent' and accepted_source is not None):
                raise DomainFault(409, "INPUT_OWNER_MISMATCH", "conflict", "Independent message requires its original QQ observation")
            document, prior = self._input_document(db, principal, handle_id)
            if self._effective_state(db, principal.owner_scope, handle_id) != "RUNNING":
                raise DomainFault(409, "INPUT_WINDOW_CLOSED", "conflict", "Stopped operation cannot admit preparation")
            if prior is not None:
                if prior["binding"] != binding or prior.get("communication_role", "work") != communication_role:
                    raise DomainFault(409, "INPUT_OWNER_MISMATCH", "conflict", "Operation already has another input owner")
                return deepcopy(prior)  # Duplicate admission never reopens or resets a window.
            operation = db.execute("SELECT status FROM operations WHERE handle_id=? AND owner_scope=?",
                                   (handle_id, principal.owner_scope)).fetchone()
            if operation["status"] not in _ACTIVE_OPERATION_STATES:
                raise DomainFault(409, "INPUT_WINDOW_CLOSED", "conflict", "Terminal operation cannot open an input window")
            window = {"schema_version": 1, "phase": phase, "version": 1,
                      "activation_epoch": activation_epoch, "model_input_seq": 0,
                      "admitted_principal": {"principal_id": principal.principal_id,
                          "principal_type": principal.principal_type, "owner_scope": principal.owner_scope,
                          "capabilities": list(principal.capabilities)},
                      "binding": dict(binding), "updated_at": utc_now()}
            if communication_role == "message":
                window["communication_role"] = "message"
            if accepted_source is not None:
                from .communication_sources import web_payload
                window['accepted_source'] = deepcopy(accepted_source)
                web_payload(db, principal.owner_scope, handle_id, window)
            return self._save_input_window(db, principal, handle_id, document, window)

    @staticmethod
    def preparation_queue_matches_snapshot(connection, principal, handle_id, model_input_seq):
        """New optional observations do not supersede already accepted inputs."""
        DurableInterruptService._input_integer(model_input_seq, "model_input_seq")
        # Indexed high-watermark and suffix existence preserve the same fence
        # without rescanning every previously accepted input on every check.
        row = connection.execute(
            "SELECT COALESCE((SELECT MAX(queue_seq) FROM interrupt_queue "
            "WHERE owner_scope=? AND handle_id=?),0)>=? AND NOT EXISTS("
            "SELECT 1 FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND queue_seq>? "
            "AND NOT (classification='observation' AND status='PENDING'))",
            (principal.owner_scope, handle_id, model_input_seq,
             principal.owner_scope, handle_id, model_input_seq)).fetchone()
        return bool(row[0])

    def preparation_advisory_progress(self, principal, handle_id, snapshot, dependency_sha256,
                                     timeout_seconds, *, mutation=None, read_only=False):
        """Read checks use a WAL snapshot; reservations retain original write fences."""
        import time
        if read_only and mutation is not None:
            raise ValueError("A read-only progress check cannot mutate")
        with self._input_transaction(read_only=read_only) as db:
            document, window = self._input_document(db, principal, handle_id, read_only=read_only)
            if (window is None or window["phase"] != "DECIDING"
                    or any(window[key] != snapshot[key] for key in ("version", "activation_epoch", "model_input_seq"))
                    or not self.preparation_queue_matches_snapshot(db, principal, handle_id, snapshot["model_input_seq"])
                    or self._effective_state(db, principal.owner_scope, handle_id) != "RUNNING"
                    or db.execute("SELECT 1 FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND status='PENDING' "
                                  "AND classification IN ('stop','abort','continue')", (principal.owner_scope, handle_id)).fetchone()):
                raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Advisory preparation changed")
            binding = window["binding"]
            if binding["channel"] == "qq":
                resource = self.input_resource_key(window, handle_id)
                if not db.execute("SELECT 1 FROM qq_turn_leases l JOIN qq_turn_fences f ON f.resource_key=l.resource_key "
                    "WHERE l.resource_key=? AND l.handle_id=? AND l.owner_scope=? AND l.status='ACTIVE' "
                    "AND l.fencing_token=f.current_fencing", (resource, handle_id, principal.owner_scope)).fetchone():
                    raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Advisory lease changed")
            if read_only:
                state = document.get("_preparation_advisory")
                if (not isinstance(state, dict) or state.get("dependency_sha256") != dependency_sha256
                        or (timeout_seconds is None and state.get("time_policy") != "model_progress")):
                    return None  # Caller initializes/resets under the original write owner.
                return deepcopy(state)
            state = document.setdefault("_preparation_advisory", {"deadline": time.time() + timeout_seconds if timeout_seconds is not None else None,
                "model_calls": 0, "tool_calls": 0, "final_calls": 0, "failure_counts": {}})
            if timeout_seconds is None:
                state["deadline"] = None
                state["time_policy"] = "model_progress"
            if state.get("dependency_sha256") != dependency_sha256:
                state.update({"dependency_sha256": dependency_sha256, "exchanges": []})
            before_rounds = state.get('model_calls', 0) + state.get('final_calls', 0)
            if mutation is not None:
                mutation(state)
            round_delta = state.get('model_calls', 0) + state.get('final_calls', 0) - before_rounds
            if binding.get('channel') == 'qq' and round_delta > 0:
                from .qq_participation_stamina import record_rounds
                record_rounds(self.store, db, principal, handle_id, binding, round_delta)
            db.execute("UPDATE interrupt_handle_state SET checkpoint_json=?,updated_at=? WHERE owner_scope=? AND handle_id=?",
                       (_canonical_json(document), utc_now(), principal.owner_scope, handle_id))
            return deepcopy(state)

    def preparation_advisory_usage(self, principal, handle_id, snapshot):
        """Read counters for this preparation snapshot without reserving work."""
        with self.store.connect() as db:
            db.execute("BEGIN")
            self._assert_owned_operation(db, principal, handle_id)
            row = db.execute("SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
                             (principal.owner_scope, handle_id)).fetchone()
            document = json.loads(row[0]) if row else {}
            window = (document.get("interrupt_runtime") or {}).get("input_lifecycle") or {}
            state = document.get("_preparation_advisory") or {}
            binding = {key: snapshot[key] for key in ("version", "activation_epoch", "model_input_seq")}
            if (any(window.get(key) != value for key, value in binding.items())
                    or (window.get("admitted_principal") or {}).get("principal_id") != principal.principal_id
                    or state.get("snapshot") != binding):
                return None
            return {"model_calls": state["model_calls"], "tool_reads": state["tool_calls"],
                    "final_calls": state["final_calls"], "evidence_scope": "R2_private_pending_owner_commit"}

    def preparation_handoff_state(self, principal, handle_id, snapshot, mutation, *, connection=None, read_only=False):
        """Store reference-only handoff drafts inside the existing preparation owner."""
        with self._input_transaction(connection, read_only=read_only) as db:
            document, window = self._input_document(db, principal, handle_id, read_only=read_only)
            if (window is None or window["phase"] != "DECIDING"
                    or any(window[key] != snapshot[key] for key in ("version", "activation_epoch", "model_input_seq"))
                    or not self.preparation_queue_matches_snapshot(db, principal, handle_id, snapshot["model_input_seq"])
                    or (window.get("admitted_principal") or {}).get("principal_id") != principal.principal_id
                    or self._effective_state(db, principal.owner_scope, handle_id) != "RUNNING"
                    or db.execute("SELECT 1 FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND status='PENDING' "
                        "AND classification IN ('stop','abort','continue')", (principal.owner_scope, handle_id)).fetchone()):
                raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Handoff preparation changed")
            binding = window["binding"]
            resource = self.input_resource_key(window, handle_id)
            if not db.execute("SELECT 1 FROM qq_turn_leases l JOIN qq_turn_fences f ON f.resource_key=l.resource_key "
                "WHERE l.resource_key=? AND l.handle_id=? AND l.owner_scope=? AND l.status='ACTIVE' "
                "AND l.fencing_token=f.current_fencing", (resource, handle_id, principal.owner_scope)).fetchone():
                raise DomainFault(409, "INPUT_WINDOW_STALE", "concurrency", "Handoff preparation lease changed")
            result = mutation(document, window, db)
            if read_only:
                return deepcopy(result)
            db.execute("UPDATE interrupt_handle_state SET checkpoint_json=?,updated_at=? WHERE owner_scope=? AND handle_id=?",
                (_canonical_json(document), utc_now(), principal.owner_scope, handle_id))
            return deepcopy(result)

    def input_window(self, principal: Principal, handle_id: str, *, connection=None) -> dict | None:
        def read(db):
            self._assert_owned_operation(db, principal, handle_id)
            row = db.execute("SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
                             (principal.owner_scope, handle_id)).fetchone()
            return deepcopy((json.loads(row[0]).get("interrupt_runtime") or {}).get("input_lifecycle")) if row else None
        if connection is not None:
            return read(connection)
        with self.store.connect() as db:
            return read(db)

    def accepted_input(self, principal: Principal, handle_id: str, client_message_id: str,
                       *, connection=None) -> dict | None:
        def read(db):
            self._assert_owned_operation(db, principal, handle_id)
            row = db.execute("SELECT * FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND client_message_id=?",
                             (principal.owner_scope, handle_id, client_message_id)).fetchone()
            if row is not None:
                self._check_input_admission(db, principal, handle_id, None, json.loads(row["payload_json"]))
            return self._queue_view(row, duplicate=True) if row else None
        if connection is not None:
            return read(connection)
        with self.store.connect() as db:
            return read(db)

    def applied_inputs_after(self, principal: Principal, handle_id: str, sequence: int,
                             *, connection=None) -> list[dict]:
        self._input_integer(sequence, "sequence")
        def read(db):
            self._assert_owned_operation(db, principal, handle_id)
            return [self._queue_view(row) for row in db.execute(
                "SELECT * FROM interrupt_queue WHERE owner_scope=? AND handle_id=? "
                "AND status='APPLIED' AND queue_seq>? AND classification IN ('supplement','change_goal') ORDER BY queue_seq",
                (principal.owner_scope, handle_id, sequence)).fetchall()]
        if connection is not None:
            return read(connection)
        with self.store.connect() as db:
            return read(db)

    def input_dispatch_allowed(self, principal: Principal, handle_id: str, activation_epoch: int,
                               *, connection=None) -> bool:
        def read(db):
            window = self.input_window(principal, handle_id, connection=db)
            if window is None:
                return True
            pending_control = db.execute("SELECT 1 FROM interrupt_queue WHERE owner_scope=? AND handle_id=? "
                                         "AND status='PENDING' AND classification IN ('stop','abort','continue') LIMIT 1",
                                         (principal.owner_scope, handle_id)).fetchone()
            return bool(window["activation_epoch"] == activation_epoch
                        and window["phase"] in {"EXECUTING", "FINALIZING"}
                        and self._effective_state(db, principal.owner_scope, handle_id) == "RUNNING"
                        and pending_control is None)
        if connection is not None:
            return read(connection)
        with self.store.connect() as db:
            return read(db)

    def input_control_state(self, principal: Principal, handle_id: str, *, connection=None) -> dict:
        """Read control intent without changing its execution/recovery owner."""
        def read(db):
            self._assert_owned_operation(db, principal, handle_id)
            latest = db.execute("SELECT classification,status,queue_seq FROM interrupt_queue WHERE owner_scope=? "
                                "AND handle_id=? AND classification IN ('stop','abort','continue') ORDER BY queue_seq DESC LIMIT 1",
                                (principal.owner_scope, handle_id)).fetchone()
            row = db.execute("SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
                             (principal.owner_scope, handle_id)).fetchone()
            runtime = (json.loads(row[0]).get("interrupt_runtime") or {}) if row else {}
            return {"state": self._effective_state(db, principal.owner_scope, handle_id),
                    "latest_control": dict(latest) if latest else None,
                    "settled_control_seq": int(runtime.get("settled_control_seq", 0)),
                    "window": self.input_window(principal, handle_id, connection=db)}
        if connection is not None:
            return read(connection)
        with self.store.connect() as db:
            return read(db)

    def acknowledge_input_control(self, principal: Principal, handle_id: str, queue_seq: int,
                                  *, connection=None) -> None:
        """Commit application settlement with the same journal transaction."""
        self._input_integer(queue_seq, "queue_seq")
        with self._input_transaction(connection) as db:
            document, _ = self._input_document(db, principal, handle_id)
            if not db.execute("SELECT 1 FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND queue_seq=? "
                              "AND status='APPLIED' AND classification IN ('stop','abort','continue')",
                              (principal.owner_scope, handle_id, queue_seq)).fetchone():
                raise DomainFault(409, "INPUT_WINDOW_STALE", "conflict", "Only an applied control can be settled")
            runtime = document.setdefault("interrupt_runtime", {})
            runtime["settled_control_seq"] = max(int(runtime.get("settled_control_seq", 0)), queue_seq)
            db.execute("UPDATE interrupt_handle_state SET checkpoint_json=?,updated_at=? WHERE owner_scope=? AND handle_id=?",
                       (_canonical_json(document), utc_now(), principal.owner_scope, handle_id))

    def snapshot_input_window(self, principal: Principal, handle_id: str, *, phase: str = "DECIDING",
                              expected_version: int | None = None, activation_epoch: int | None = None,
                              connection=None) -> dict:
        """Bind all accepted inputs to a proposal snapshot; do not mark them APPLIED."""
        with self._input_transaction(connection) as db:
            _, marker = self._input_document(db, principal, handle_id)
            if marker is None:
                raise DomainFault(409, "INPUT_WINDOW_STALE", "conflict", "Input window is not admitted")
            rows = db.execute("SELECT * FROM interrupt_queue WHERE owner_scope=? AND handle_id=? ORDER BY queue_seq",
                              (principal.owner_scope, handle_id)).fetchall()
            latest = int(rows[-1]["queue_seq"]) if rows else 0
            window = self.transition_input_window(principal, handle_id,
                expected_version=marker["version"] if expected_version is None else expected_version,
                phase=phase, activation_epoch=activation_epoch, model_input_seq=latest, connection=db)
            return {"window": window, "entries": [self._queue_view(row) for row in rows], "latest_queue_seq": latest}

    def transition_input_window(self, principal: Principal, handle_id: str, *, expected_version: int,
                                phase: str, activation_epoch: int | None = None,
                                model_input_seq: int | None = None, connection=None) -> dict:
        """CAS an existing window; finalization must use the queue-aware method."""
        self._input_integer(expected_version, "expected_version")
        if phase not in _INPUT_PHASES or phase == "FINALIZING":
            raise DomainFault(422, "INPUT_WINDOW_INVALID", "validation", "Use try_finalize_input_window for finalization")
        if activation_epoch is not None:
            self._input_integer(activation_epoch, "activation_epoch")
        if model_input_seq is not None:
            self._input_integer(model_input_seq, "model_input_seq")
        with self._input_transaction(connection) as db:
            document, prior = self._input_document(db, principal, handle_id)
            if prior is None or prior["version"] != expected_version:
                raise DomainFault(409, "INPUT_WINDOW_STALE", "conflict", "Input window version differs")
            if phase in _INPUT_OPEN_PHASES and self._effective_state(db, principal.owner_scope, handle_id) != "RUNNING":
                raise DomainFault(409, "INPUT_WINDOW_CLOSED", "conflict", "Stopped operation cannot reopen its input window")
            allowed = {"PREPARING": {"PREPARING", "DECIDING", "EXECUTING", "SUSPENDED", "CLOSED"},
                       "DECIDING": {"PREPARING", "DECIDING", "EXECUTING", "SUSPENDED", "CLOSED"},
                       "EXECUTING": {"EXECUTING", "SUSPENDED", "CLOSED"},
                       "FINALIZING": {"CLOSED", "SUSPENDED"}, "CLOSED": set(), "SUSPENDED": {"CLOSED"}}
            if phase not in allowed[prior["phase"]]:
                raise DomainFault(409, "INPUT_WINDOW_CLOSED", "conflict", "Input window transition is not allowed")
            epoch = prior["activation_epoch"] if activation_epoch is None else activation_epoch
            sequence = prior["model_input_seq"] if model_input_seq is None else model_input_seq
            maximum = db.execute("SELECT COALESCE(MAX(queue_seq),0) FROM interrupt_queue WHERE owner_scope=? AND handle_id=?",
                                 (principal.owner_scope, handle_id)).fetchone()[0]
            if epoch < prior["activation_epoch"] or sequence < prior["model_input_seq"] or sequence > maximum:
                raise DomainFault(409, "INPUT_WINDOW_STALE", "conflict", "Input epoch or model sequence is stale or uncommitted")
            window = {**prior, "phase": phase, "version": prior["version"] + 1,
                      "activation_epoch": epoch, "model_input_seq": sequence, "updated_at": utc_now()}
            if phase == "SUSPENDED":
                window["resume_phase"] = "EXECUTING" if prior["phase"] in {"EXECUTING", "FINALIZING"} else "PREPARING"
            return self._save_input_window(db, principal, handle_id, document, window)

    def try_finalize_input_window(self, principal: Principal, handle_id: str, *, expected_version: int,
                                  model_input_seq: int, activation_epoch: int, connection=None) -> dict:
        """Atomically fence append against a proposal's actual input watermark."""
        for key, value in (("expected_version", expected_version), ("model_input_seq", model_input_seq),
                           ("activation_epoch", activation_epoch)):
            self._input_integer(value, key)
        with self._input_transaction(connection) as db:
            document, prior = self._input_document(db, principal, handle_id)
            if prior is None or prior["version"] != expected_version or prior["activation_epoch"] != activation_epoch:
                raise DomainFault(409, "INPUT_WINDOW_STALE", "conflict", "Input window fence differs")
            if prior["phase"] not in _INPUT_OPEN_PHASES:
                raise DomainFault(409, "INPUT_WINDOW_CLOSED", "conflict", "Input window is not open")
            op = db.execute("SELECT status FROM operations WHERE owner_scope=? AND handle_id=?",
                            (principal.owner_scope, handle_id)).fetchone()
            if op[0] not in _ACTIVE_OPERATION_STATES:
                raise DomainFault(409, "INPUT_WINDOW_CLOSED", "conflict", "Terminal operation cannot finalize new output")
            if self._effective_state(db, principal.owner_scope, handle_id) != "RUNNING":
                raise DomainFault(409, "INPUT_WINDOW_CLOSED", "conflict", "Stopped operation cannot finalize a reply")
            if (model_input_seq != prior["model_input_seq"]
                    or not self.preparation_queue_matches_snapshot(db, principal, handle_id, model_input_seq)):
                return {"status": "INPUT_CHANGED", "window": deepcopy(prior)}
            window = {**prior, "phase": "FINALIZING", "version": prior["version"] + 1,
                      "model_input_seq": model_input_seq, "updated_at": utc_now()}
            return {"status": "FINALIZING", "window": self._save_input_window(db, principal, handle_id, document, window)}

    def resume_input_window(self, principal: Principal, handle_id: str, *, expected_version: int,
                            activation_epoch: int, phase: str = "EXECUTING",
                            confirmed_not_dispatched: bool = False, connection=None) -> dict:
        """Explicit recovery fence; admission itself never reopens a closed window."""
        self._input_integer(expected_version, "expected_version")
        self._input_integer(activation_epoch, "activation_epoch")
        if phase not in _INPUT_OPEN_PHASES:
            raise DomainFault(422, "INPUT_WINDOW_INVALID", "validation", "Recovery phase must be open")
        with self._input_transaction(connection) as db:
            document, prior = self._input_document(db, principal, handle_id)
            if prior is None or prior["version"] != expected_version or activation_epoch <= prior["activation_epoch"]:
                raise DomainFault(409, "INPUT_WINDOW_STALE", "conflict", "Recovery requires a new activation epoch")
            op = db.execute("SELECT status FROM operations WHERE owner_scope=? AND handle_id=?",
                            (principal.owner_scope, handle_id)).fetchone()
            if (prior["phase"] == "CLOSED" or op[0] not in {"accepted", "running", "waiting"}
                    or self._effective_state(db, principal.owner_scope, handle_id) != "RUNNING"):
                raise DomainFault(409, "INPUT_WINDOW_CLOSED", "conflict", "Operation is not authorized for recovery")
            feedback_columns = {r[1] for r in db.execute('PRAGMA table_info(qq_runtime_feedback)')}
            if 'owner_scope' in feedback_columns and db.execute(
                    "SELECT 1 FROM qq_runtime_feedback WHERE owner_scope=? AND handle_id=? "
                    "AND (status IN ('INTENT','DISPATCHING','UNKNOWN') OR (status='PARTIALLY_APPLIED' AND COALESCE(json_extract(receipt_json,'$.delivery.unresolved_effect'),1)=1)) LIMIT 1",
                    (principal.owner_scope,handle_id)).fetchone():
                raise DomainFault(409,'INPUT_EFFECT_UNRESOLVED','conflict','Progress effect must be reconciled before recovery reopening')
            if prior["phase"] == "FINALIZING":
                if confirmed_not_dispatched is not True:
                    raise DomainFault(409, "INPUT_EFFECT_UNRESOLVED", "conflict", "Finalization requires non-dispatch evidence")
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if ("qq_runtime_deliveries" in tables and db.execute(
                    "SELECT 1 FROM qq_runtime_deliveries WHERE owner_scope=? AND handle_id=? "
                    "AND status NOT IN ('REJECTED','NOT_APPLIED','CANCELED') LIMIT 1",
                    (principal.owner_scope, handle_id)).fetchone()):
                    raise DomainFault(409, "INPUT_EFFECT_UNRESOLVED", "conflict", "QQ delivery must be reconciled before reopening")
                if db.execute("SELECT 1 FROM tool_executions WHERE owner_scope=? AND handle_id=? "
                              "AND status IN ('DISPATCHED','LOST','UNKNOWN') LIMIT 1",
                              (principal.owner_scope, handle_id)).fetchone():
                    raise DomainFault(409, "INPUT_EFFECT_UNRESOLVED", "conflict", "Tool effect must be reconciled before reopening")
            window = {**prior, "phase": phase, "version": prior["version"] + 1,
                      "activation_epoch": activation_epoch, "updated_at": utc_now()}
            return self._save_input_window(db, principal, handle_id, document, window)

    def _check_input_admission(self, connection, principal, handle_id, classification, payload, *, continuation_wake_receipt=None):
        row = connection.execute("SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
                                 (principal.owner_scope, handle_id)).fetchone()
        marker = (json.loads(row[0]).get("interrupt_runtime") or {}).get("input_lifecycle") if row else None
        if marker is None:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_inbox'").fetchone():
                return
            inbound = connection.execute("SELECT i.endpoint_id,i.bot_identity,i.payload_json FROM qq_inbox i "
                                         "JOIN operations o ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope "
                                         "WHERE i.handle_id=? AND i.owner_scope=? AND o.kind='qq.inbound'",
                                         (handle_id, principal.owner_scope)).fetchone()
            if inbound is None:
                return
            source = json.loads(inbound["payload_json"] or "{}")
            archive = (principal.owner_scope.rsplit("/archive:", 1)[1].split("/", 1)[0]
                       if "/archive:" in principal.owner_scope else "")
            binding = {"channel": "qq", "endpoint_id": str(inbound["endpoint_id"]),
                       "bot_identity": str(inbound["bot_identity"]), "archive_id": archive,
                       "participant_id": str(source.get("user_id") or (source.get("sender") or {}).get("user_id") or "unknown"),
                       "group_id": str(source.get("group_id") or "")}
        else:
            binding = marker["binding"]
        envelope = payload.get("envelope")
        if continuation_wake_receipt is not None:
            from .continuation_control import validate_wake_control
            control=validate_wake_control(self.store,connection,principal,handle_id,continuation_wake_receipt)
            if (classification!='continue' or payload.get('continuation_wake_control')!=control
                    or isinstance(envelope,dict)):
                raise DomainFault(403,'CONTINUATION_WAKE_RECEIPT_INVALID','authorization','Wake receipt only admits its internal continue')
        elif binding["channel"] == "qq":
            if not isinstance(envelope, dict):
                # QQ Archive principals carry system.operator for tools; that
                # capability must never turn an unbound group input into its owner's command.
                if principal.principal_type not in {"user", "operator"} or not principal.is_operator:
                    raise DomainFault(403, "INPUT_OWNER_MISMATCH", "authorization", "QQ input requires participant attribution")
            else:
                sender = str(envelope.get("sender_qq") or envelope.get("sender") or "")
                if sender != binding["participant_id"] or str(envelope.get("group") or "") != binding["group_id"]:
                    raise DomainFault(403, "INPUT_OWNER_MISMATCH", "authorization", "QQ input belongs to another participant or group")
                for key in ("endpoint_id", "bot_identity", "archive_id"):
                    if ((binding["endpoint_id"] and binding[key] and key not in envelope)
                            or key in envelope and str(envelope[key] or "") != binding[key]):
                        raise DomainFault(403, "INPUT_OWNER_MISMATCH", "authorization", "QQ input binding differs")
        elif principal.principal_id != binding["participant_id"]:
            raise DomainFault(403, "INPUT_OWNER_MISMATCH", "authorization", "Input belongs to another participant")
        if marker is None:
            return  # Native attribution is checked even before lifecycle admission.
        suspended_runnable = (marker["phase"] == "SUSPENDED"
                              and self._effective_state(connection, principal.owner_scope, handle_id) == "RUNNING")
        if (classification in {"supplement", "change_goal", "observation"}
                and marker["phase"] not in _INPUT_OPEN_PHASES and not suspended_runnable):
            raise DomainFault(409, "INPUT_WINDOW_CLOSED", "conflict", "Input finalization has closed this task's append window")

    def _initialize(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS interrupt_handle_state(
          owner_scope TEXT NOT NULL,
          handle_id TEXT NOT NULL,
          runtime_state TEXT NOT NULL,
          activation_epoch INTEGER NOT NULL,
          intent_revision INTEGER NOT NULL,
          constraint_revision INTEGER NOT NULL,
          last_queue_seq INTEGER NOT NULL,
          checkpoint_json TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY(owner_scope,handle_id));
        CREATE TABLE IF NOT EXISTS interrupt_queue(
          interrupt_id TEXT PRIMARY KEY,
          owner_scope TEXT NOT NULL,
          handle_id TEXT NOT NULL,
          client_message_id TEXT NOT NULL,
          request_hash TEXT NOT NULL,
          queue_seq INTEGER NOT NULL,
          classification TEXT NOT NULL,
          mode TEXT NOT NULL,
          message TEXT NOT NULL,
          payload_json TEXT NOT NULL,
          status TEXT NOT NULL,
          applied_at TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          UNIQUE(owner_scope,handle_id,client_message_id),
          UNIQUE(owner_scope,handle_id,queue_seq));
        CREATE INDEX IF NOT EXISTS idx_interrupt_queue_pending
          ON interrupt_queue(owner_scope,handle_id,status,queue_seq);
        CREATE TABLE IF NOT EXISTS interrupt_audit(
          event_id TEXT PRIMARY KEY,
          owner_scope TEXT NOT NULL,
          handle_id TEXT NOT NULL,
          interrupt_id TEXT,
          event_type TEXT NOT NULL,
          actor_id TEXT NOT NULL,
          payload_json TEXT NOT NULL,
          created_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_interrupt_audit_handle
          ON interrupt_audit(owner_scope,handle_id,created_at,event_id);
        """
        with self.store._write_lock, self.store.connect() as connection:
            connection.executescript(schema)
            from .qq_recovery import install_indexes
            install_indexes(connection)

    @staticmethod
    def classify(message: str, *, mode: str | None = None,
                 requested: str | None = None) -> str:
        """Classify a user command, preferring an explicit validated intent."""
        text = _normalize_message(message)
        explicit = str(requested or "").strip().lower().replace("-", "_")
        aliases = {
            "append": "supplement", "steer": "change_goal",
            "replace_constraints": "supplement", "pause": "stop",
            "cancel": "abort", "resume": "continue",
        }
        explicit = aliases.get(explicit, explicit)
        if explicit:
            if explicit not in INTERRUPT_KINDS:
                raise DomainFault(422, "INTERRUPT_CLASSIFICATION_INVALID", "validation",
                                  "classification must be supplement, change_goal, stop, abort, or continue")
            return explicit
        normalized_mode = str(mode or "").strip().lower()
        if normalized_mode in {"append", "replace_constraints"}:
            return "supplement"
        if normalized_mode == "steer":
            return "change_goal"

        folded = " ".join(text.casefold().split())
        compact = folded.strip("。.!！?？,，;； ")
        abort_exact = {"abort", "cancel", "cancel task", "放弃", "取消", "取消任务", "终止任务", "彻底终止"}
        stop_exact = {"stop", "pause", "stop now", "pause now", "停止", "暂停", "先停", "先暂停", "不要继续"}
        continue_exact = {"continue", "resume", "go on", "继续", "恢复", "接着做", "继续执行"}
        if compact in abort_exact:
            return "abort"
        if compact in stop_exact:
            return "stop"
        if compact in continue_exact:
            return "continue"
        goal_markers = ("change the goal", "new goal", "instead,", "instead ", "改目标", "目标改为",
                        "改成", "换成", "转而", "不要做这个，做", "不要做这个,做")
        if any(marker in folded for marker in goal_markers):
            return "change_goal"
        return "supplement"

    def enqueue(self, principal: Principal, handle_id: str,
                body: dict[str, Any], *, connection=None, continuation_wake_receipt=None) -> dict[str, Any]:
        """Atomically accept or deduplicate one interrupt command."""
        if not isinstance(body, dict):
            raise DomainFault(422, "INTERRUPT_BODY_INVALID", "validation", "The request body must be an object")
        if not isinstance(handle_id, str) or not handle_id.strip():
            raise DomainFault(422, "HANDLE_ID_REQUIRED", "validation", "handle_id is required")
        handle_id = handle_id.strip()
        message = _normalize_message(body.get("message"))
        client_id = body.get("client_message_id")
        if not isinstance(client_id, str) or not client_id.strip():
            raise DomainFault(422, "CLIENT_MESSAGE_ID_REQUIRED", "validation",
                              "client_message_id is required for durable deduplication")
        client_id = client_id.strip()
        if len(client_id) > 256:
            raise DomainFault(422, "CLIENT_MESSAGE_ID_TOO_LARGE", "validation",
                              "client_message_id exceeds 256 characters")
        if "_native_task" in body:
            raise DomainFault(422, "INTERRUPT_BODY_INVALID", "validation", "Native task input metadata is server-owned")
        mode = str(body.get("mode") or "append").strip().lower()
        if mode not in {"append", "steer", "replace_constraints"}:
            raise DomainFault(422, "INTERRUPT_MODE_INVALID", "validation",
                              "mode must be append, steer, or replace_constraints")
        classification = self.classify(message, mode=body.get("mode"),
                                       requested=body.get("classification") or body.get("action"))
        payload = {key: value for key, value in body.items()
                   if key not in {"message", "client_message_id", "classification", "action", "mode"}}
        request_material = {"message": message, "client_message_id": client_id,
                            "classification": classification, "mode": mode, "payload": payload}
        request_hash = _sha256(_canonical_json(request_material))
        now = utc_now()

        with self._input_transaction(connection) as connection:
            if classification == "observation":
                from .qq_input_admission import durable_observation_source
                window = self.input_window(principal, handle_id, connection=connection)
                ref = payload.get("native_observation") or {}
                if window is None or type(ref) is not dict:
                    raise DomainFault(409, "INPUT_WINDOW_CLOSED", "concurrency", "Observation window is closed")
                source = durable_observation_source(connection, principal, handle_id, window["binding"], ref.get("source_handle_id"))
                if (message != source["message"] or payload.get("envelope") != source["envelope"]
                        or ref != {key: source[key] for key in ("source_handle_id", "source_sha256", "adoptable")}):
                    raise DomainFault(403, "INPUT_OBSERVATION_INVALID", "authorization", "Observation must match its durable source")
            duplicate = connection.execute(
                "SELECT * FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND client_message_id=?",
                (principal.owner_scope, handle_id, client_id)).fetchone()
            if duplicate:
                if duplicate["request_hash"] != request_hash:
                    raise DomainFault(409, "CLIENT_MESSAGE_ID_REUSED", "conflict",
                                      "client_message_id was already used with a different interrupt")
                self._check_input_admission(connection, principal, handle_id, None, payload,
                    continuation_wake_receipt=continuation_wake_receipt)
                result = self._queue_view(duplicate, duplicate=True)
                return result

            operation = connection.execute(
                "SELECT status FROM operations WHERE handle_id=? AND owner_scope=?",
                (handle_id, principal.owner_scope)).fetchone()
            if not operation:
                raise DomainFault(404, "OPERATION_NOT_FOUND", "not_found", "Operation handle not found")
            self._check_input_admission(connection, principal, handle_id, classification, payload,
                continuation_wake_receipt=continuation_wake_receipt)
            if classification == "observation" and window["phase"] not in {"PREPARING", "DECIDING"}:
                raise DomainFault(409, "INPUT_WINDOW_CLOSED", "concurrency", "Observation window is closed")
            effective_state = self._effective_state(connection, principal.owner_scope, handle_id)
            if effective_state == "ABORTED":
                raise DomainFault(409, "OPERATION_ABORTED", "conflict",
                                  "An aborted operation cannot accept another interrupt")
            unknown_reconcile_requested = (
                operation["status"] == "unknown" and principal.is_operator
                and payload.get("operator_retry_approval") is True)
            if (classification == "continue" and effective_state != "STOPPED"
                    and operation["status"] not in {"waiting", "partial", "failed", "canceled"}
                    and not unknown_reconcile_requested):
                raise DomainFault(409, "OPERATION_NOT_STOPPED", "conflict",
                                  "Continue requires a durable stopped or PARTIAL checkpoint")
            if classification != "continue" and operation["status"] not in _ACTIVE_OPERATION_STATES:
                raise DomainFault(409, "OPERATION_NOT_ACTIVE", "conflict",
                                  "Only an active operation can accept this interrupt")

            task_binding = self.store.native_task_input_binding(handle_id, principal.owner_scope, connection=connection)
            if task_binding is not None:
                payload["_native_task"] = {**task_binding, "principal_id": principal.principal_id,
                    "participant_scope": principal.owner_scope}
            row = connection.execute(
                "SELECT COALESCE(MAX(queue_seq),0)+1 AS next_seq FROM interrupt_queue "
                "WHERE owner_scope=? AND handle_id=?", (principal.owner_scope, handle_id)).fetchone()
            queue_seq = int(row["next_seq"])
            interrupt_id = f"interrupt-{uuid.uuid4()}"
            connection.execute(
                "INSERT INTO interrupt_queue VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (interrupt_id, principal.owner_scope, handle_id, client_id, request_hash, queue_seq,
                 classification, mode, message, _canonical_json(payload), "PENDING", None, now, now))
            document, marker = self._input_document(connection, principal, handle_id)
            if marker is not None and not (classification == "observation" and marker["phase"] == "DECIDING"):
                marker = {**marker, "version": marker["version"] + 1, "updated_at": now}
                self._save_input_window(connection, principal, handle_id, document, marker)
            self._audit(connection, principal, handle_id, interrupt_id, "interrupt.accepted",
                        {"queue_seq": queue_seq, "classification": classification, "mode": mode,
                         "client_message_id_hash": _sha256(client_id)})
            if classification == "supplement" and mode == "append":
                self._audit(connection, principal, handle_id, interrupt_id, "inbox.appended",
                            {"queue_seq": queue_seq, "message_hash": _sha256(message),
                             "merged_into_active_turn": True})
            row = connection.execute("SELECT * FROM interrupt_queue WHERE interrupt_id=?", (interrupt_id,)).fetchone()
            return self._queue_view(row)

    def list_queue(self, principal: Principal, handle_id: str, *,
                   status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Return queue entries in stable per-handle order."""
        limit = max(1, min(int(limit), 500))
        params: list[Any] = [principal.owner_scope, handle_id]
        query = "SELECT * FROM interrupt_queue WHERE owner_scope=? AND handle_id=?"
        if status is not None:
            status = status.upper()
            if status not in _QUEUE_STATES:
                raise DomainFault(422, "INTERRUPT_STATUS_INVALID", "validation", "status must be PENDING or APPLIED")
            query += " AND status=?"
            params.append(status)
        query += " ORDER BY queue_seq LIMIT ?"
        params.append(limit)
        with self.store.connect() as connection:
            self._assert_owned_operation(connection, principal, handle_id)
            return [self._queue_view(row) for row in connection.execute(query, params).fetchall()]

    def settle_control_entry(self, principal: Principal, handle_id: str,
                             queue_seq: int, *, connection=None) -> dict[str, Any]:
        """Apply one exact stop/abort via the original reducer, preserving FIFO.

        Cancellation must not consume unrelated queued user input. A preceding
        pending entry therefore defers settlement to the regular Runtime loop.
        """
        with self._input_transaction(connection) as tx:
            self._assert_owned_operation(tx, principal, handle_id)
            row = tx.execute('SELECT * FROM interrupt_queue WHERE owner_scope=? '
                'AND handle_id=? AND queue_seq=?',
                (principal.owner_scope, handle_id, queue_seq)).fetchone()
            facts = {'handle_id': handle_id, 'control_sequence': queue_seq, 'settled': False}
            if row is None:
                return {**facts, 'reason': 'control_entry_missing'}
            facts.update(interrupt_id=row['interrupt_id'], classification=row['classification'])
            if row['classification'] not in {'stop', 'abort'}:
                return {**facts, 'reason': 'control_requires_original_runtime_transition'}
            if row['status'] == 'APPLIED':
                return {**facts, 'settled': True, 'original_status': 'APPLIED'}
            first = tx.execute("SELECT queue_seq FROM interrupt_queue WHERE owner_scope=? "
                "AND handle_id=? AND status='PENDING' ORDER BY queue_seq LIMIT 1",
                (principal.owner_scope, handle_id)).fetchone()
            if first is None or first['queue_seq'] != queue_seq:
                return {**facts, 'reason': 'preceding_input_requires_runtime_consumption'}
            result = self.merge_pending_into_checkpoint(principal, handle_id, limit=1, connection=tx)
            applied = tx.execute('SELECT status FROM interrupt_queue WHERE interrupt_id=?',
                                 (row['interrupt_id'],)).fetchone()
            return {**facts, 'settled': applied['status'] == 'APPLIED',
                    'original_status': applied['status'], 'actions': result['actions']}

    def merge_pending_into_checkpoint(self, principal: Principal, handle_id: str,
                                      checkpoint: dict[str, Any] | None = None,
                                      *, limit: int = 50, connection=None) -> dict[str, Any]:
        """Reduce pending commands into a restart-safe checkpoint in one transaction."""
        if checkpoint is not None and not isinstance(checkpoint, dict):
            raise DomainFault(422, "CHECKPOINT_INVALID", "validation", "checkpoint must be an object")
        limit = max(1, min(int(limit), 100))
        if connection is None and checkpoint is None:
            # An idle consumer has nothing to reduce or persist. Keep ownership,
            # queue emptiness and durable state in one read-only WAL snapshot;
            # another handle's writer must not delay this read. A newly arriving
            # command is still fenced by the original dispatch/finalize owner.
            with self._input_transaction(read_only=True) as reader:
                self._assert_owned_operation(reader, principal, handle_id)
                pending = reader.execute(
                    "SELECT 1 FROM interrupt_queue WHERE owner_scope=? AND handle_id=? "
                    "AND status='PENDING' LIMIT 1", (principal.owner_scope, handle_id)).fetchone()
                if pending is None:
                    state = reader.execute(
                        "SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
                        (principal.owner_scope, handle_id)).fetchone()
                    if state is not None:
                        merged = self._merge_checkpoint_documents(json.loads(state["checkpoint_json"]), {})
                        runtime = merged["interrupt_runtime"]
                        runtime["pending_count"] = 0
                        runtime["updated_at"] = utc_now()
                        # runtime_checkpoints.body is only used when applying
                        # pending entries below; it never enriches an idle merge.
                        return {"checkpoint": {key: value for key, value in merged.items() if key not in PRIVATE_KEYS},
                                "actions": [], "applied_count": 0, "pending_count": 0}
            # Pending work, or a missing durable row, enters the existing write
            # owner and re-reads everything after obtaining writer admission.
        with self._input_transaction(connection) as connection:
            self._assert_owned_operation(connection, principal, handle_id)
            state = self._ensure_handle_state(connection, principal.owner_scope, handle_id)
            persisted = json.loads(state["checkpoint_json"])
            merged = self._merge_checkpoint_documents(persisted, checkpoint or {})
            runtime_checkpoint = connection.execute(
                "SELECT checkpoint_json FROM runtime_checkpoints "
                "WHERE handle_id=? AND owner_scope=?",
                (handle_id, principal.owner_scope)).fetchone()
            runtime_body = {}
            if runtime_checkpoint:
                runtime_document = json.loads(runtime_checkpoint["checkpoint_json"])
                if isinstance(runtime_document.get("body"), dict):
                    runtime_body = runtime_document["body"]
            rows = connection.execute(
                "SELECT * FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND status='PENDING' "
                "ORDER BY queue_seq LIMIT ?", (principal.owner_scope, handle_id, limit)).fetchall()
            actions: list[dict[str, Any]] = []
            for row in rows:
                merged, action = self._apply_entry(merged, row)
                actions.append(action)
                now = utc_now()
                original_body = merged.get("body") or runtime_body
                project_bound = bool(original_body.get("project_id"))
                project_mutation, project_verification = (
                    project_task_intent(row["message"])
                    if row["classification"] in {"supplement", "change_goal"} else (False, False))
                revises_goal = (row["classification"] == "change_goal" or
                                (row["classification"] == "supplement"
                                 and row["mode"] == "replace_constraints"))
                adds_project_obligation = project_bound and (
                    project_mutation or project_verification)
                from .domain import Runtime
                from .deliverable_contract import creation_criteria, revise_creation_criteria
                source_contract = (Runtime._delivery_contract({
                    "message": row["message"], "channel": original_body.get("channel", "web"),
                    "project_id": original_body.get("project_id")})
                    if row["classification"] in {"supplement", "change_goal"} else {})
                adds_creation_obligation = bool(creation_criteria(source_contract))
                if revises_goal or adds_project_obligation or adds_creation_obligation:
                    contract = connection.execute(
                        "SELECT revision,criteria_json FROM task_contracts "
                        "WHERE handle_id=? AND owner_scope=?",
                        (handle_id, principal.owner_scope)).fetchone()
                    if contract:
                        new_revision = int(contract["revision"]) + 1
                        criteria = json.loads(contract["criteria_json"])
                        prior_criteria = deepcopy(criteria)
                        criteria = revise_creation_criteria(criteria, source_contract, replace=revises_goal)
                        criterion_ids = {item.get("id") for item in criteria
                                         if isinstance(item, dict)}
                        added = []
                        if project_bound and project_mutation and "project_changed" not in criterion_ids:
                            criteria.append({"id": "project_changed", "kind": "deterministic"})
                            added.append("project_changed")
                        if (project_bound and project_verification
                                and "project_verification_passed" not in criterion_ids):
                            criteria.append({"id": "project_verification_passed",
                                             "kind": "deterministic"})
                            added.append("project_verification_passed")
                        from .completion_advice import mark_new_inference
                        criteria = mark_new_inference(prior_criteria, criteria, source_contract)
                        connection.execute(
                            "UPDATE task_contracts SET revision=?,criteria_json=?,status='ACTIVE' "
                            "WHERE handle_id=? AND owner_scope=? AND revision=?",
                            (new_revision, json.dumps(criteria, ensure_ascii=False),
                             handle_id, principal.owner_scope, contract["revision"]))
                        self.store.ensure_task_contract(handle_id, principal.owner_scope, source_contract, connection=connection)
                        criteria = json.loads(connection.execute("SELECT criteria_json FROM task_contracts WHERE handle_id=? AND owner_scope=?",
                            (handle_id, principal.owner_scope)).fetchone()[0])
                        if self.store.native_task_owned(handle_id,principal.owner_scope,connection=connection):
                            revise_native = getattr(self.store,"native_contract_revision",None)
                            if revise_native is None:
                                raise DomainFault(503,"TASK_EXECUTION_BINDING_UNAVAILABLE","runtime","Native task contract owner is unavailable")
                            revise_native(connection,task_id=handle_id,owner_scope=principal.owner_scope,
                                actor_id=principal.principal_id,source_input_id=row["interrupt_id"],
                                message=row["message"],replaces_goal=revises_goal,native_contract_revision=new_revision)
                        self.store._append_event(
                            connection, f"chain:{handle_id}", "contract.revised", principal.principal_id,
                            {"contract_revision": new_revision, "classification": row["classification"],
                             "mode": row["mode"], "interrupt_id": row["interrupt_id"],
                             "criteria_added": added,
                             "creation_requirements_changed": criteria != prior_criteria,
                             "prior_revision_evidence_fenced": True},
                            correlation_id=handle_id)
                connection.execute(
                    "UPDATE interrupt_queue SET status='APPLIED',applied_at=?,updated_at=? "
                    "WHERE interrupt_id=? AND status='PENDING'", (now, now, row["interrupt_id"]))
                self._audit(connection, principal, handle_id, row["interrupt_id"], "interrupt.applied",
                            {"queue_seq": row["queue_seq"], "classification": row["classification"],
                             "activation_epoch": merged["interrupt_runtime"]["activation_epoch"]})

            runtime = merged.setdefault("interrupt_runtime", {})
            runtime["pending_count"] = int(connection.execute(
                "SELECT COUNT(*) FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND status='PENDING'",
                (principal.owner_scope, handle_id)).fetchone()[0])
            runtime["updated_at"] = utc_now()
            connection.execute(
                "UPDATE interrupt_handle_state SET runtime_state=?,activation_epoch=?,intent_revision=?,"
                "constraint_revision=?,last_queue_seq=?,checkpoint_json=?,updated_at=? "
                "WHERE owner_scope=? AND handle_id=?",
                (runtime["state"], int(runtime["activation_epoch"]), int(runtime["intent_revision"]),
                 int(runtime["constraint_revision"]), int(runtime["last_queue_seq"]),
                 _canonical_json(merged), runtime["updated_at"], principal.owner_scope, handle_id))
            return {"checkpoint": {key: value for key, value in merged.items() if key not in PRIVATE_KEYS}, "actions": actions,
                    "applied_count": len(actions), "pending_count": runtime["pending_count"]}

    def recovery_checkpoint(self, principal: Principal, handle_id: str,
                            checkpoint: dict[str, Any] | None = None) -> dict[str, Any]:
        """Merge the durable interrupt snapshot into a worker's recovered checkpoint."""
        if checkpoint is not None and not isinstance(checkpoint, dict):
            raise DomainFault(422, "CHECKPOINT_INVALID", "validation", "checkpoint must be an object")
        with self.store.connect() as connection:
            self._assert_owned_operation(connection, principal, handle_id)
            row = connection.execute(
                "SELECT * FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
                (principal.owner_scope, handle_id)).fetchone()
            pending = int(connection.execute(
                "SELECT COUNT(*) FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND status='PENDING'",
                (principal.owner_scope, handle_id)).fetchone()[0])
            applied_entries = [{
                "interrupt_id": item["interrupt_id"], "queue_seq": int(item["queue_seq"]),
                "classification": item["classification"], "mode": item["mode"],
                "message": item["message"], "payload": json.loads(item["payload_json"]),
                "created_at": item["created_at"],
            } for item in connection.execute(
                "SELECT * FROM interrupt_queue WHERE owner_scope=? AND handle_id=? "
                "AND status='APPLIED' AND classification IN ('supplement','change_goal') "
                "ORDER BY queue_seq", (principal.owner_scope, handle_id)).fetchall()]
        durable = json.loads(row["checkpoint_json"]) if row else {}
        merged = self._merge_checkpoint_documents(durable, checkpoint or {})
        runtime = merged.setdefault("interrupt_runtime", {})
        messages = merged.get("messages")
        if isinstance(messages, list):
            delivered = {int(value) for value in merged.get("interrupt_delivered_queue_seqs") or []
                         if isinstance(value, int) or isinstance(value, str) and value.isdigit()}
            # One existing user turn can represent at most one queue entry.
            # Assistant drafts, tool text and substring overlap are not receipts.
            existing_inputs = [str(item.get("content") or "") for item in messages
                               if isinstance(item, dict) and item.get("role") == "user"]
            original_body = merged.get("body") or {}
            if isinstance(original_body, dict) and isinstance(original_body.get("message"), str):
                original = self.store.qq_attributed_message(
                    original_body["message"], original_body.get("envelope"))
                if original in existing_inputs:
                    existing_inputs.remove(original)
            replayed = []
            for entry in applied_entries:
                if not isinstance(entry, dict) or entry.get("classification") not in {
                        "supplement", "change_goal"}:
                    continue
                sequence = int(entry.get("queue_seq", -1))
                message = str(entry.get("message") or "")
                payload = entry.get("payload") or {}
                envelope = payload.get("envelope") if isinstance(payload.get("envelope"), dict) else None
                matched_index = None
                for index, content in enumerate(existing_inputs):
                    header, separator, text = content.partition("\n")
                    try:
                        metadata = json.loads(header)
                    except (ValueError, TypeError):
                        metadata = None
                    metadata = metadata if isinstance(metadata, dict) else {}
                    binding = metadata.get("runtime_interrupt_input")
                    if isinstance(binding, dict):
                        matched = (binding.get("handle_id") == handle_id
                                   and binding.get("queue_seq") == sequence
                                   and separator and text == message)
                    elif envelope is not None:
                        attributed = metadata.get("qq_message")
                        if isinstance(attributed, dict) and envelope.get("message_id") is not None:
                            matched = (str(attributed.get("message_id")) == str(envelope["message_id"])
                                       and str(attributed.get("sender_qq")) == str(envelope.get("sender_qq") or envelope.get("sender") or "unknown")
                                       and attributed.get("group_id") == envelope.get("group")
                                       and separator and text == message)
                        else:
                            matched = content == self.store.qq_attributed_message(message, envelope)
                    else:
                        # Compatibility for legacy local checkpoints without
                        # queue bindings; exact whole user turns only.
                        matched = content in {message, self.store.qq_attributed_message(message, {})}
                    if matched:
                        matched_index = index
                        break
                if matched_index is not None:
                    existing_inputs.pop(matched_index)
                if sequence in delivered or matched_index is not None:
                    delivered.add(sequence)
                    continue
                content = (self.store.qq_attributed_message(message, {
                    **envelope, "interrupt_handle_id": handle_id, "queue_seq": sequence})
                    if envelope is not None else message)
                messages.append({"role": "user", "content": content})
                delivered.add(sequence)
                replayed.append(sequence)
            merged["interrupt_delivered_queue_seqs"] = sorted(value for value in delivered if value >= 0)
            if replayed:
                runtime["replayed_queue_seqs"] = replayed
        runtime["pending_count"] = pending
        runtime["restart_recovered"] = bool(row or pending)
        return {"checkpoint": {key: value for key, value in merged.items() if key not in PRIVATE_KEYS}, "pending_count": pending,
                "resume_allowed": runtime.get("state", "RUNNING") == "RUNNING",
                "abort_required": runtime.get("state") == "ABORTED"}

    def state(self, principal: Principal, handle_id: str) -> dict[str, Any]:
        with self.store.connect() as connection:
            self._assert_owned_operation(connection, principal, handle_id)
            row = connection.execute(
                "SELECT * FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
                (principal.owner_scope, handle_id)).fetchone()
            counts = {item["status"]: int(item["count"]) for item in connection.execute(
                "SELECT status,COUNT(*) AS count FROM interrupt_queue WHERE owner_scope=? AND handle_id=? GROUP BY status",
                (principal.owner_scope, handle_id)).fetchall()}
        if not row:
            return {"handle_id": handle_id, "state": "RUNNING", "activation_epoch": 0,
                    "intent_revision": 0, "constraint_revision": 0,
                    "queue_counts": {"PENDING": counts.get("PENDING", 0), "APPLIED": counts.get("APPLIED", 0)}}
        return {"handle_id": handle_id, "state": row["runtime_state"],
                "activation_epoch": int(row["activation_epoch"]),
                "intent_revision": int(row["intent_revision"]),
                "constraint_revision": int(row["constraint_revision"]),
                "last_queue_seq": int(row["last_queue_seq"]),
                "queue_counts": {"PENDING": counts.get("PENDING", 0), "APPLIED": counts.get("APPLIED", 0)},
                "updated_at": row["updated_at"]}

    def audit(self, principal: Principal, handle_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.store.connect() as connection:
            self._assert_owned_operation(connection, principal, handle_id)
            rows = connection.execute(
                "SELECT * FROM interrupt_audit WHERE owner_scope=? AND handle_id=? "
                "ORDER BY created_at,event_id LIMIT ?", (principal.owner_scope, handle_id, limit)).fetchall()
        return [{"event_id": row["event_id"], "handle_id": row["handle_id"],
                 "interrupt_id": row["interrupt_id"], "event_type": row["event_type"],
                 "actor_id": row["actor_id"], "data": json.loads(row["payload_json"]),
                 "created_at": row["created_at"]} for row in rows]

    def _effective_state(self, connection: sqlite3.Connection, owner_scope: str, handle_id: str) -> str:
        row = connection.execute(
            "SELECT runtime_state FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
            (owner_scope, handle_id)).fetchone()
        state = row["runtime_state"] if row else "RUNNING"
        controls = connection.execute(
            "SELECT classification FROM interrupt_queue WHERE owner_scope=? AND handle_id=? AND status='PENDING' "
            "AND classification IN ('stop','abort','continue') ORDER BY queue_seq",
            (owner_scope, handle_id)).fetchall()
        for control in controls:
            state = {"stop": "STOPPED", "abort": "ABORTED", "continue": "RUNNING"}[control["classification"]]
        return state

    def _ensure_handle_state(self, connection: sqlite3.Connection, owner_scope: str,
                             handle_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
            (owner_scope, handle_id)).fetchone()
        if row:
            return row
        now = utc_now()
        empty = {"interrupt_runtime": {"state": "RUNNING", "activation_epoch": 0,
                 "intent_revision": 0, "constraint_revision": 0, "last_queue_seq": 0,
                 "applied": [], "updated_at": now}}
        connection.execute(
            "INSERT INTO interrupt_handle_state VALUES(?,?,?,?,?,?,?,?,?)",
            (owner_scope, handle_id, "RUNNING", 0, 0, 0, 0, _canonical_json(empty), now))
        return connection.execute(
            "SELECT * FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
            (owner_scope, handle_id)).fetchone()

    @staticmethod
    def _merge_checkpoint_documents(durable: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
        merged = deepcopy(current)
        for private_key in PRIVATE_KEYS:
            merged.pop(private_key, None)
        for key, value in durable.items():
            if key == "interrupt_runtime":
                continue
            merged.setdefault(key, deepcopy(value))
        durable_runtime = deepcopy(durable.get("interrupt_runtime") or {})
        current_runtime = deepcopy(current.get("interrupt_runtime") or {})
        runtime = {**current_runtime, **durable_runtime}
        # Worker snapshots have no authority to invent or restore an old
        # lifecycle marker after a newer durable finalization.
        if "input_lifecycle" not in durable_runtime:
            runtime.pop("input_lifecycle", None)
        runtime.setdefault("state", "RUNNING")
        runtime.setdefault("activation_epoch", 0)
        runtime.setdefault("intent_revision", 0)
        runtime.setdefault("constraint_revision", 0)
        runtime.setdefault("last_queue_seq", 0)
        runtime.setdefault("applied", [])
        merged["interrupt_runtime"] = runtime
        return merged

    def _apply_entry(self, checkpoint: dict[str, Any], row: sqlite3.Row) -> tuple[dict[str, Any], dict[str, Any]]:
        merged = deepcopy(checkpoint)
        runtime = merged.setdefault("interrupt_runtime", {})
        classification, mode = row["classification"], row["mode"]
        entry = {"interrupt_id": row["interrupt_id"], "queue_seq": int(row["queue_seq"]),
                 "classification": classification, "mode": mode, "message": row["message"],
                 "payload": json.loads(row["payload_json"]), "created_at": row["created_at"]}
        # Observation-only inputs never enter the renderer's durable applied
        # content. Their immutable rows remain available to preparation R2.
        if classification != "observation":
            runtime.setdefault("applied", []).append(entry)
        runtime["applied"] = runtime.get("applied", [])[-100:]
        runtime["last_queue_seq"] = int(row["queue_seq"])
        runtime.setdefault("state", "RUNNING")
        runtime.setdefault("activation_epoch", 0)
        runtime.setdefault("intent_revision", 0)
        runtime.setdefault("constraint_revision", 0)
        action: dict[str, Any] = {"classification": classification, "queue_seq": int(row["queue_seq"])}

        if classification == "observation":
            action["context_only"] = True
        elif classification == "supplement":
            if mode == "replace_constraints":
                runtime["constraint_revision"] = int(runtime["constraint_revision"]) + 1
                revision = {**entry, "revision": runtime["constraint_revision"]}
                runtime.setdefault("constraint_revisions", []).append(revision)
                action.update({"merge": "replace_constraints", "constraint_revision": revision["revision"]})
            else:
                runtime.setdefault("supplements", []).append(entry)
                action["merge"] = "current_turn"
        elif classification == "change_goal":
            runtime["intent_revision"] = int(runtime["intent_revision"]) + 1
            revision = {**entry, "revision": runtime["intent_revision"]}
            runtime.setdefault("goal_revisions", []).append(revision)
            action.update({"contract_action": "revise_or_branch", "intent_revision": revision["revision"]})
        elif classification == "stop":
            runtime["state"] = "STOPPED"
            runtime["stopped_at"] = utc_now()
            runtime["resume_required"] = True
            action.update({"save_checkpoint": True, "release_authority": True, "stop_dispatch": True})
        elif classification == "continue":
            runtime["state"] = "RUNNING"
            runtime["activation_epoch"] = int(runtime["activation_epoch"]) + 1
            runtime["resumed_at"] = utc_now()
            runtime["resume_required"] = False
            action.update({"resume_same_intent": True, "activation_epoch": runtime["activation_epoch"]})
        elif classification == "abort":
            runtime["state"] = "ABORTED"
            runtime["aborted_at"] = utc_now()
            runtime["resume_required"] = False
            action.update({"terminate": True, "release_authority": True,
                           "revoke_transient_overlays": True, "stop_dispatch": True})
        marker = runtime.get("input_lifecycle")
        if marker is not None and classification in {"stop", "abort", "continue"}:
            if classification == "continue":
                runtime["activation_epoch"] = max(int(runtime["activation_epoch"]), marker["activation_epoch"] + 1)
            resume_phase = ("PREPARING" if marker["phase"] in {"PREPARING", "DECIDING"}
                            else "EXECUTING" if marker["phase"] in {"EXECUTING", "FINALIZING"}
                            else marker.get("resume_phase", "EXECUTING"))
            runtime["input_lifecycle"] = {
                **marker, "phase": {"stop": "SUSPENDED", "abort": "CLOSED", "continue": resume_phase}[classification],
                "resume_phase": resume_phase,
                "version": marker["version"] + 1,
                "activation_epoch": max(marker["activation_epoch"], int(runtime["activation_epoch"])),
                "updated_at": utc_now()}
        runtime["updated_at"] = utc_now()
        return merged, action

    @staticmethod
    def _assert_owned_operation(connection: sqlite3.Connection, principal: Principal,
                                handle_id: str) -> None:
        if not connection.execute("SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?",
                                  (handle_id, principal.owner_scope)).fetchone():
            raise DomainFault(404, "OPERATION_NOT_FOUND", "not_found", "Operation handle not found")

    def _audit(self, connection: sqlite3.Connection, principal: Principal, handle_id: str,
               interrupt_id: str | None, event_type: str, payload: dict[str, Any]) -> str:
        event_id = str(uuid.uuid4())
        connection.execute(
            "INSERT INTO interrupt_audit VALUES(?,?,?,?,?,?,?,?)",
            (event_id, principal.owner_scope, handle_id, interrupt_id, event_type,
             principal.principal_id, _canonical_json(payload), utc_now()))
        append = getattr(self.store, "_append_event", None)
        if callable(append):
            append(connection, f"chain:{handle_id}", event_type, principal.principal_id,
                   {"interrupt_id": interrupt_id, **payload}, correlation_id=handle_id)
        return event_id

    @staticmethod
    def _queue_view(row: sqlite3.Row, *, duplicate: bool = False) -> dict[str, Any]:
        return {"interrupt_id": row["interrupt_id"], "handle_id": row["handle_id"],
                "client_message_id": row["client_message_id"], "queue_seq": int(row["queue_seq"]),
                "classification": row["classification"], "mode": row["mode"],
                "message": row["message"], "payload": json.loads(row["payload_json"]),
                "status": row["status"], "applied_at": row["applied_at"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "deduplicated": duplicate}


__all__ = ["DurableInterruptService", "INTERRUPT_KINDS"]
