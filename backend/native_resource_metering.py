"""Measured logical payload sizes; no network-byte or token estimation."""
import json
import hashlib
from contextvars import ContextVar
from datetime import datetime, timezone

SERIALIZATION = 'logical-json-utf8:ensure_ascii=false,sort_keys=true,separators=comma-colon:v1'
_UNSET = object()
_BOUNDED_DISPATCH = ContextVar('original_bounded_dispatch_entry', default=None)


def serialized_size(value):
    try:
        return len(json.dumps(value, ensure_ascii=False, sort_keys=True,
                              separators=(',', ':'), allow_nan=False).encode('utf-8'))
    except (TypeError, ValueError, UnicodeError):
        return None  # Unsupported payloads have unknown size, never zero.


def serialized_hash(value):
    try:
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
            separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()
    except (TypeError, ValueError, UnicodeError):
        return None


def model_measurement(scope, handle, epoch, response):
    return {'owner_scope': scope, 'handle_id': handle, 'activation_epoch': epoch,
            'serialization': SERIALIZATION,
            'input_admission': response.get('_native_input_admission'),
            'input_bytes': response.get('_native_logical_input_bytes'),
            'output_bytes': serialized_size({'content': response.get('content'),
                                            'tool_calls': response.get('tool_calls') or []})}


def attach_model_input(response, messages, tools, *, input_bytes=_UNSET):
    return {**response, '_native_logical_input_bytes': (serialized_size({'messages': messages, 'tools': tools})
                                                     if input_bytes is _UNSET else input_bytes)}


def attach_model_admission(response, admission):
    return {**response, '_native_input_admission': admission} if admission else response


def admit_model_input(runtime, context, messages, tools, *, input_bytes=_UNSET, call_id=None):
    """Atomically admit known logical bytes into the original CMP-08 ledger.

    Call once before the logical complete entry (including signature fallback).
    Returned replayed=True is a receipt reread, NEVER authorization to redispatch.
    Unconfigured/non-Runtime entries retain their original behavior.
    """
    from types import SimpleNamespace
    from uuid import uuid4
    from . import runtime_ownership
    from .domain import DomainFault
    from src.domain.agent_runtime.errors import PolicyDenied
    from src.domain.generic_capabilities.control.model import LogicalModelInputUsage
    store = runtime.store
    handle = context.get('operation_id')
    claim = runtime_ownership.current(store, handle) if handle else None
    if claim is None or getattr(store, 'native_runtime_router', None) is None:
        return None
    # A missing dimension admits no ledger work. Observe the current policy
    # without joining every model call to the single SQLite writer queue.
    # Do not cache this decision: enabling a dimension affects the next entry.
    with store.connect() as tx:
        policy = tx.execute('SELECT data_json FROM resource_policy WHERE deployment_id=?',
                            (store.deployment_id,)).fetchone()
        if 'input_bytes' not in json.loads(policy[0]).get('generic_budget_limits', {}):
            return None
    # The configured path still rereads policy and fences in its admission
    # transaction; a policy change while waiting cannot use the earlier limits.
    with store._write_lock, store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        policy = tx.execute('SELECT data_json FROM resource_policy WHERE deployment_id=?',
                            (store.deployment_id,)).fetchone()
        limits = json.loads(policy[0]).get('generic_budget_limits', {})
        if 'input_bytes' not in limits:
            return None
        if context.get('owner_scope', claim['owner_scope']) != claim['owner_scope']:
            raise DomainFault(409, 'GENERIC_RUNTIME_FENCE_STALE', 'concurrency', 'Model input scope differs')
        owner, task, claim = _bounded_owner(store, SimpleNamespace(owner_scope=claim['owner_scope']), handle, tx)
        payload = {'messages': messages, 'tools': tools}
        amount = serialized_size(payload)
        if amount is None or (input_bytes is not _UNSET and input_bytes != amount):
            raise DomainFault(409, 'RESOURCE_BUDGET_PAUSED', 'resource',
                'Logical model input bytes are unknown or differ from the admitted payload',
                details={'dimension': 'input_bytes', 'dispatch_started': False})
        # Even empty messages/tools serialize a nonempty envelope; raw zero/None
        # supplied by a caller cannot disguise that known charge.
        identity = bounded_work_ref(handle, claim['activation_epoch'], 'model_input', call_id or str(uuid4()))
        binding = {'handle': handle, 'epoch': claim['activation_epoch'],
                   'payload_hash': hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                       separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()}
        owner.generic_budget_measure(task, connection=tx)
        state = owner._generic_budget_snapshot(tx, task)
        prior = state['reservations'].get(identity)
        observed = (datetime.fromisoformat(prior['usage']['observed_at']) if prior
                    else datetime.now(timezone.utc))
        usage = LogicalModelInputUsage(identity, task.task_id, task.owner_scope, identity,
            'model_input', (('input_bytes', amount),), observed)
        try:
            receipt = owner.generic_budget_reserve(task, expected=state, usage=usage, connection=tx,
                                                  model_input_binding=binding)
            current = owner._generic_budget_snapshot(tx, task)
            owner.generic_budget_settle(task, expected=current, reservation_ref=receipt,
                                        actual_usage=usage, connection=tx)
            if prior is None:
                current = owner._generic_budget_snapshot(tx, task)
                for field in ('metered_totals', 'measurement_charged_totals'):
                    current[field]['input_bytes'] = current[field].get('input_bytes', 0) + amount
                owner._generic_budget_commit(tx, task, current, current)
            tx.commit()
        except PolicyDenied as exc:
            raise DomainFault(409, 'RESOURCE_BUDGET_PAUSED', 'resource', str(exc),
                retryable=True, details={'dimension': 'input_bytes', 'dispatch_started': False}) from exc
    return {'usage_id': identity, 'receipt': receipt, **binding, 'input_bytes': amount,
            'replayed': prior is not None}


def observe_advisory(runtime, context, response, messages, tools, *, input_bytes=_UNSET):
    handle = context.get('operation_id')
    if not handle:
        return response
    with runtime.store.connect() as tx:
        row = tx.execute('SELECT owner_scope,activation_epoch FROM runtime_checkpoints WHERE handle_id=?',
                         (handle,)).fetchone()
    if row is not None:
        enriched = attach_model_input(response, messages, tools, input_bytes=input_bytes)
        runtime.store.runtime_event(handle, 'model.responded', str(context.get('principal_id') or 'runtime-metering'),
            {'surface': 'advisory', 'model_request_id': response.get('model_request_id'),
             'usage': response.get('usage') or {},
             'native_metering': model_measurement(row['owner_scope'], handle, row['activation_epoch'], enriched)})
    return response


def tool_measurement(store, scope, handle, attempt, tool, call, result, retry, *, input_bytes=_UNSET):
    with store.connect() as tx:
        row = tx.execute('SELECT activation_epoch FROM runtime_checkpoints WHERE owner_scope=? '
                         'AND handle_id=?', (scope, handle)).fetchone()
    return {'owner_scope': scope, 'handle_id': handle,
            'activation_epoch': row['activation_epoch'] if row else None,
            'attempt_id': attempt, 'tool_id': tool, 'retry_after_failure': retry,
            'call_id': call.get('id'),
            'budget_entry_rejected': ((result.get('content') or {}).get('error') or {}).get('code') == 'RESOURCE_BUDGET_PAUSED',
            'serialization': SERIALIZATION,
            'input_bytes': serialized_size(call.get('function') or {}) if input_bytes is _UNSET else input_bytes,
            'input_payload_hash': serialized_hash(call.get('function') or {}),
            'output_bytes': serialized_size(result)}


def current_bounded_dispatch(store):
    value = _BOUNDED_DISPATCH.get()
    return value if value and value['database_path'] == str(store.db_path) else None


def dispatch_bounded_entry(dispatcher, principal, handle, call, callback):
    from . import runtime_ownership
    from .domain import Runtime
    claim = runtime_ownership.current(dispatcher.store, handle)
    if claim is None or getattr(dispatcher.store, 'native_runtime_router', None) is None:
        return callback()
    active = current_bounded_dispatch(dispatcher.store)
    if active and active['handle'] == handle and active['call_id'] == call.get('id'):
        return callback()  # Original alias delegates to its producer in the same entry.
    store = dispatcher.store
    with store._write_lock, store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        row = tx.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE owner_scope=? AND handle_id=?',
            (principal.owner_scope, handle)).fetchone()
        retry = bool(row and (json.loads(row[0]).get('failure_counts') or {}).get(Runtime._tool_signature(call), 0))
        units = ['invocation'] + (['retry'] if retry else [])
        # Reserve the entire known entry atomically. A denied retry must not
        # consume invocation or publish a dispatch intent.
        works = [reserve_bounded_work(store, principal, handle, dimension, call.get('id'),
            call.get('function') or {}, connection=tx, include_input=dimension == 'invocation') for dimension in units]
        for work in works:
            settle_bounded_work(work, connection=tx, dispatched=True)
        tx.commit()
    token = _BOUNDED_DISPATCH.set({'database_path': str(store.db_path), 'handle': handle,
        'call_id': call.get('id'), 'activation_epoch': claim['activation_epoch']})
    try:
        return callback()
    finally:
        _BOUNDED_DISPATCH.reset(token)


def bounded_work_ref(handle, epoch, dimension, key):
    """Identity of an original work entry, never a new executable invocation."""
    material = json.dumps([handle, epoch, dimension, key], separators=(',', ':'))
    return 'bounded-work:' + hashlib.sha256(material.encode()).hexdigest()


def _bounded_owner(store, principal, handle, tx, *, allow_unbound=False):
    from . import runtime_ownership
    from .domain import DomainFault
    claim = runtime_ownership.current(store, handle)
    if claim is None and allow_unbound:
        return None  # Non-Runtime entry has no task budget to fabricate.
    if (claim is None or claim['owner_scope'] != principal.owner_scope or
            not runtime_ownership.matches(store, tx, claim)):
        raise DomainFault(409, 'GENERIC_RUNTIME_FENCE_STALE', 'concurrency',
                          'Bounded work requires its current original Runtime claim')
    router = getattr(store, 'native_runtime_router', None)
    if router is None:
        if allow_unbound:
            return None
        raise DomainFault(503, 'GENERIC_BUDGET_UNAVAILABLE', 'dependency',
                          'Original cumulative budget owner is unavailable')
    owner = router.for_scope(principal.owner_scope).production_runtime.adapter
    parent, visited = handle, set()
    while parent not in visited:
        visited.add(parent)
        row = tx.execute('SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?',
            (store.deployment_id, principal.owner_scope, parent)).fetchone()
        if row is not None:
            return owner, owner.runtime._task_from(row), claim
        ancestor = tx.execute("SELECT h.parent_operation_id FROM helpers h JOIN helper_activations a "
            "ON a.helper_id=h.helper_id WHERE h.owner_scope=? AND "
            "(?='helper-operation-'||h.helper_id||'-'||a.activation_id OR "
            "?='helper-operation-'||h.helper_id) LIMIT 1", (principal.owner_scope, parent, parent)).fetchone()
        if ancestor is None:
            break
        parent = ancestor[0]
    if allow_unbound:
        return None
    raise DomainFault(409, 'GENERIC_BUDGET_UNAVAILABLE', 'resource',
                      'Original task or helper parent budget is unavailable')


def reserve_bounded_work(store, principal, handle, dimension, key, payload, *, connection, include_input=False):
    """Reserve one configured unit before an original owner admits its work.

    The caller owns this transaction and must commit the original entry/intent
    with its receipt, or roll back. Counts are not extra concurrency slots: the
    original task/process/helper owner still owns concurrency and leases.
    """
    from .domain import DomainFault
    from src.domain.agent_runtime.errors import PolicyDenied
    from src.domain.generic_capabilities.control.model import ResourceUsageDelta
    tx = connection
    policy = tx.execute('SELECT data_json FROM resource_policy WHERE deployment_id=?',
                        (store.deployment_id,)).fetchone()
    limits = json.loads(policy[0]).get('generic_budget_limits', {})
    if dimension not in {'validation', 'invocation', 'retry', 'provider_job', 'background_process'}:
        raise ValueError('bounded work dimension is not an entry count')
    if include_input and dimension != 'invocation':
        raise ValueError('logical tool input belongs to its original invocation entry')
    bound = _bounded_owner(store, principal, handle, tx, allow_unbound=dimension not in limits)
    if bound is None:
        return None
    owner, task, claim = bound
    identity = bounded_work_ref(handle, claim['activation_epoch'], dimension, key)
    payload_hash = serialized_hash(payload)
    input_amount = serialized_size(payload) if include_input and 'input_bytes' in limits else None
    if payload_hash is None or (include_input and 'input_bytes' in limits and input_amount is None):
        raise DomainFault(409, 'RESOURCE_BUDGET_PAUSED', 'resource', 'Original entry logical input is not serializable',
                          details={'dimension': 'input_bytes', 'dispatch_started': False})
    state = owner._generic_budget_snapshot(tx, task)
    prior = state['reservations'].get(identity)
    if prior:
        if prior.get('entry_payload_hash') != payload_hash:
            raise DomainFault(409, 'GENERIC_BUDGET_IDENTITY_CONFLICT', 'conflict',
                              'Original bounded work identity has different content')
        observed = datetime.fromisoformat(prior['usage']['observed_at'])
    else:
        observed = datetime.now(timezone.utc)
    units = {dimension: 1}
    if prior:
        # Legacy invocation receipts contain only their base count. A receipt
        # reread is not new admission: preserve its old units and later observed
        # bytes, rather than retroactively inventing a held byte reservation.
        units = dict(prior['usage']['charged_units'])
    elif input_amount is not None:
        units['input_bytes'] = input_amount
    usage = ResourceUsageDelta(identity, task.task_id, task.owner_scope,
        identity, dimension, tuple(sorted(units.items())), observed)
    try:
        receipt = owner.generic_budget_reserve(task, expected=state, usage=usage,
            connection=tx, count_only=True)
    except PolicyDenied as exc:
        raise DomainFault(409, 'RESOURCE_BUDGET_PAUSED', 'resource', str(exc),
            retryable=True, details={'dimension': dimension, 'dispatch_started': False}) from exc
    current = owner._generic_budget_snapshot(tx, task)
    if not prior:
        current['reservations'][identity]['entry_payload_hash'] = payload_hash
        current['reservations'][identity]['entry_binding'] = {
            'handle': handle, 'epoch': claim['activation_epoch'], 'dimension': dimension, 'key': key}
        owner._generic_budget_commit(tx, task, current, current)
    return {'owner': owner, 'task': task, 'usage': usage, 'receipt': receipt,
            'handle': handle, 'principal': principal, 'store': store}


def settle_bounded_work(work, *, connection, dispatched):
    """Retain admitted work even on failure/UNKNOWN; release only confirmed unused."""
    if work is None:
        return
    owner, usage = work['owner'], work['usage']
    task_row = connection.execute('SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?',
        (owner.deployment_id, owner.owner_scope, work['task'].task_id)).fetchone()
    task = owner.runtime._task_from(task_row)
    state = owner._generic_budget_snapshot(connection, task)
    previous = state['reservations'][usage.usage_id]['state']
    owner.generic_budget_settle(task, expected=state, reservation_ref=work['receipt'],
        actual_usage=usage if dispatched else None, connection=connection)
    if previous == 'RESERVED' and dispatched:
        current = owner._generic_budget_snapshot(connection, task)
        for dimension, amount in usage.charged_units:
            current['metered_totals'][dimension] = current['metered_totals'].get(dimension, 0) + amount
            current['measurement_charged_totals'][dimension] = current['measurement_charged_totals'].get(dimension, 0) + amount
        owner._generic_budget_commit(connection, task, current, current)


def admit_bounded_entry(store, principal, handle, dimension, key, payload):
    """Count an actual synchronous owner entry, not successful side effects."""
    from . import runtime_ownership
    # Only an unbound, unconfigured entry is empty. Runtime-bound entries still
    # inherit the original task's finite count budget when no override exists.
    if runtime_ownership.current(store, handle) is None:
        with store.connect() as tx:
            policy = tx.execute('SELECT data_json FROM resource_policy WHERE deployment_id=?',
                                (store.deployment_id,)).fetchone()
            limits = json.loads(policy[0]).get('generic_budget_limits', {})
            if dimension not in {'validation', 'invocation', 'retry', 'provider_job', 'background_process'}:
                raise ValueError('bounded work dimension is not an entry count')
            if dimension not in limits:
                return None
    with store._write_lock, store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        work = reserve_bounded_work(store, principal, handle, dimension, key, payload, connection=tx)
        settle_bounded_work(work, connection=tx, dispatched=True)
        tx.commit()
    return work


def install_metering(runtime, router):
    """Bind final observation to the existing Runtime terminal observer."""
    if getattr(runtime, '_native_metering_installed', False):
        return
    runtime._native_metering_installed = True

    def project(tx, handle):
        row = tx.execute('SELECT owner_scope FROM operations WHERE handle_id=?', (handle,)).fetchone()
        if row is None:
            return
        scope = row['owner_scope']
        # Child helper usage rolls up to its original parent AgentTask.
        visited = set()
        while handle not in visited:
            visited.add(handle)
            task_row = tx.execute('SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?',
                (runtime.store.deployment_id, scope, handle)).fetchone()
            if task_row is not None:
                owner = router.for_scope(scope).production_runtime.adapter
                owner.generic_budget_measure(owner.runtime._task_from(task_row), connection=tx)
                return
            parent = tx.execute("SELECT h.parent_operation_id FROM helpers h JOIN helper_activations a ON a.helper_id=h.helper_id "
                "WHERE h.owner_scope=? AND (?='helper-operation-'||h.helper_id||'-'||a.activation_id OR "
                "?='helper-operation-'||h.helper_id) LIMIT 1", (scope, handle, handle)).fetchone()
            if parent is None:
                return
            handle = parent[0]

    runtime.store.native_usage_event_projector = project

    def terminal(handle):
        with runtime.store.connect() as tx:
            row = tx.execute('SELECT owner_scope FROM operations WHERE handle_id=?', (handle,)).fetchone()
        if row is None:
            return
        owner = router.for_scope(row['owner_scope']).production_runtime.adapter
        task = owner.runtime.read_task(handle)
        if task is not None:
            owner.generic_budget_measure(task)

    runtime.add_terminal_observer(terminal)
