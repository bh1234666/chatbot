"""Execution ownership facts belonging to Store/Runtime, never resource grants.

This module contains transaction helpers only. It starts no thread, owns no
scheduler, allocates no capability and consumes no resource quota.
"""
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import secrets


_CURRENT = ContextVar('original_runtime_execution_ownership', default=None)
LEASE_SECONDS = 30.0
HEARTBEAT_SECONDS = 5.0


def observed_now():
    return datetime.now(timezone.utc)


def timestamp(value):
    return value.isoformat().replace('+00:00', 'Z')


def activate(context):
    return _CURRENT.set(context)


def deactivate(token):
    _CURRENT.reset(token)


def current(store, handle_id):
    context = _CURRENT.get()
    return context if context and context['database_path']==str(store.db_path) and context['handle_id']==handle_id else None


def live(row, now=None):
    if row is None or row['status']!='ACTIVE':
        return False
    try:
        return datetime.fromisoformat(row['expires_at'].replace('Z','+00:00')) > (now or observed_now())
    except (TypeError, ValueError):
        # Invalid ownership evidence is unresolved, never proof of expiry.
        return True


def read(store, connection, handle_id):
    row=connection.execute('SELECT * FROM runtime_execution_ownership WHERE handle_id=? AND deployment_id=?',
        (handle_id,store.deployment_id)).fetchone()
    return dict(row) if row else None


def claim(store, connection, handle_id, actor_id, epoch, owner_id):
    """Join the original accepted→RUNNING transaction and capture its exact token."""
    from .domain import DomainFault
    now=observed_now(); previous=read(store,connection,handle_id)
    if live(previous,now):
        return None
    operation=connection.execute('SELECT owner_scope FROM operations WHERE handle_id=?', (handle_id,)).fetchone()
    if operation is None:
        raise DomainFault(404,'OPERATION_NOT_FOUND','not_found','Original operation is unavailable')
    token=secrets.token_hex(24)
    connection.execute('INSERT INTO runtime_execution_ownership VALUES(?,?,?,?,?,?,?,?,?,?,?) '
        'ON CONFLICT(handle_id) DO UPDATE SET activation_epoch=excluded.activation_epoch,owner_id=excluded.owner_id,'
        'execution_token=excluded.execution_token,status=excluded.status,version=runtime_execution_ownership.version+1,'
        'acquired_at=excluded.acquired_at,heartbeat_at=excluded.heartbeat_at,expires_at=excluded.expires_at',
        (handle_id,store.deployment_id,operation['owner_scope'],epoch,owner_id,token,'ACTIVE',1,
         timestamp(now),timestamp(now),timestamp(now+timedelta(seconds=LEASE_SECONDS))))
    store._append_event(connection,'chain:'+handle_id,'runtime.execution_ownership_claimed',actor_id,
        {'activation_epoch':epoch,'owner_id':owner_id,'ownership_version':1 if previous is None else previous['version']+1,
         'expires_at':timestamp(now+timedelta(seconds=LEASE_SECONDS))},correlation_id=handle_id)
    # A crash after the claim but before _run binds must not strand the old
    # binding token. Transfer only the original READY node in this same CAS.
    connection.execute("UPDATE continuation_runtime_bindings SET execution_token=?,runtime_activation_epoch=?,"
        "version=version+1,updated_at=? WHERE handle_id=? AND owner_scope=? AND status IN ('READY','CONSUMING') "
        "AND EXISTS(SELECT 1 FROM continuation_nodes n WHERE n.node_id=continuation_runtime_bindings.node_id "
        "AND n.owner_scope=continuation_runtime_bindings.owner_scope AND n.state='READY')",
        (token,epoch,timestamp(now),handle_id,operation['owner_scope']))
    return {**read(store,connection,handle_id),'database_path':str(store.db_path)}


def matches(store, connection, context, *, allow_expired=False):
    row=read(store,connection,context['handle_id'])
    return bool(row and (allow_expired or live(row)) and row['status']=='ACTIVE'
        and all(row[key]==context[key] for key in ('owner_scope','activation_epoch','owner_id','execution_token')))


def assert_current(store, connection, handle_id, *, epoch=None):
    """A worker's captured token must still own every checkpoint/result write."""
    from .domain import DomainFault
    context=current(store,handle_id)
    if context is None:
        return  # Management/recovery commands retain their existing owners.
    if not matches(store,connection,context) or epoch is not None and epoch!=context['activation_epoch']:
        raise DomainFault(409,'OPERATION_COMMIT_FENCE_STALE','concurrency',
            'The original execution ownership token or activation expired',retryable=False)


def renew(store, context):
    now=observed_now()
    with store._write_lock,store.connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        if not matches(store,connection,context):
            connection.rollback();return False
        operation=connection.execute('SELECT status FROM operations WHERE handle_id=? AND owner_scope=?',
            (context['handle_id'],context['owner_scope'])).fetchone()
        if operation is None or operation['status'] not in ('accepted','running','waiting'):
            connection.rollback();return False
        connection.execute('UPDATE runtime_execution_ownership SET heartbeat_at=?,expires_at=?,version=version+1 '
            'WHERE handle_id=? AND execution_token=?',
            (timestamp(now),timestamp(now+timedelta(seconds=LEASE_SECONDS)),context['handle_id'],context['execution_token']))
        connection.commit();return True


def release(store, context):
    with store._write_lock,store.connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        connection.execute("UPDATE runtime_execution_ownership SET status='RELEASED',version=version+1 WHERE handle_id=? "
            "AND execution_token=? AND activation_epoch=? AND status='ACTIVE'",
            (context['handle_id'],context['execution_token'],context['activation_epoch']))
        connection.commit()


def fence_for_admitted_resume(store, connection, handle_id, owner_scope, epoch, actor_id):
    """Fence the prior worker in the original explicit resume transaction.

    This releases write authority, not transport resources. A late worker may
    still exit, but its captured token cannot publish into the new activation.
    """
    from .domain import DomainFault
    if not connection.in_transaction:
        raise ValueError('resume fencing requires the original transaction')
    row = connection.execute("SELECT o.status,c.activation_epoch FROM operations o "
        "JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope "
        "WHERE o.handle_id=? AND o.owner_scope=?", (handle_id, owner_scope)).fetchone()
    if row is None or row['status'] != 'accepted' or row['activation_epoch'] != epoch:
        raise DomainFault(409, 'RUNTIME_RESUME_FENCE_STALE', 'concurrency',
                          'Explicit resume admission changed')
    previous = read(store, connection, handle_id)
    if previous is None or previous['status'] != 'ACTIVE':
        return
    if previous['owner_scope'] != owner_scope or previous['activation_epoch'] >= epoch:
        raise DomainFault(409, 'RUNTIME_RESUME_FENCE_STALE', 'concurrency',
                          'Resume cannot replace current or newer execution authority')
    connection.execute("UPDATE runtime_execution_ownership SET status='RELEASED',version=version+1 "
        "WHERE handle_id=? AND execution_token=? AND status='ACTIVE'",
        (handle_id, previous['execution_token']))
    store._append_event(connection, 'chain:' + handle_id, 'runtime.execution_ownership_superseded',
        actor_id, {'previous_activation_epoch': previous['activation_epoch'],
                   'activation_epoch': epoch, 'reason': 'explicit_resume_admitted'}, correlation_id=handle_id)
