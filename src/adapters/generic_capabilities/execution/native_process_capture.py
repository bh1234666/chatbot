"""Capture F3 declarations from an already-authorized native process dispatch.

This module does not authorize, execute, schedule or retry anything. The original
process owner persists its result in the existing intent transaction.
"""
from datetime import datetime, timezone
import hashlib
from pathlib import Path

from backend import runtime_ownership
from src.domain.generic_capabilities.execution import (
    ExecutionContractError, ProcessHandle, ProcessState, canonical_hash,
)
from .native_process_ports import _encode


def capture_authorized_process(store, principal, task_id, execution_id, argv, cwd, lease):
    if not store.native_task_owned(task_id):
        return None
    claim = runtime_ownership.current(store, task_id)
    if claim is None or claim["owner_scope"] != principal.owner_scope:
        raise ExecutionContractError("typed process capture requires the original Runtime executor")
    with store.connect() as tx:
        if not runtime_ownership.matches(store, tx, claim):
            raise ExecutionContractError("typed process capture executor is stale")
        task = tx.execute("SELECT state,activation_epoch FROM agent_tasks WHERE task_id=? "
                          "AND deployment_id=? AND owner_scope=?",
                          (task_id, store.deployment_id, principal.owner_scope)).fetchone()
        actual_lease = tx.execute("SELECT * FROM resource_leases WHERE lease_id=? AND owner_scope=?",
                                 (lease["lease_id"], principal.owner_scope)).fetchone()
    if (task is None or task["state"] != "RUNNING" or
            task["activation_epoch"] != claim["activation_epoch"] or actual_lease is None or
            actual_lease["status"] != "ACTIVE" or
            actual_lease["fencing_token"] != lease["fencing_token"] or
            actual_lease["expires_at"] != lease["expires_at"]):
        raise ExecutionContractError("original process task or resource authority changed before capture")
    now = datetime.now(timezone.utc)
    if datetime.fromisoformat(actual_lease["expires_at"].replace("Z", "+00:00")) <= now:
        raise ExecutionContractError("original process lease expired before capture")
    declared_argv = tuple(argv)
    fence = actual_lease["fencing_token"]
    handle = ProcessHandle(
        process_handle_id=execution_id, deployment_id=store.deployment_id,
        owner_scope=principal.owner_scope, process_lease_ref=actual_lease["lease_id"],
        process_identity_hash=hashlib.sha256(Path(argv[0]).read_bytes()).hexdigest(),
        argv=declared_argv, argv_hash=canonical_hash(declared_argv),
        cwd_ref=str(Path(cwd or Path.cwd()).resolve()), environment_refs=(),
        environment_ref_set_hash=canonical_hash(()), shell_interpolation=False,
        shell_authority_ref=None, stdin_mode="NONE", stdout_artifact_ref=None,
        stderr_artifact_ref=None, timeout_ms=int(lease["policy"]["max_duration_seconds"] * 1000),
        process_tree_policy="OWNED_TREE", checkpoint_policy="NONE", cleanup_policy="ON_TERMINAL",
        state=ProcessState.PENDING, activation_epoch=claim["activation_epoch"],
        lease_epoch=fence, fencing_token=fence, cancellation_epoch=0,
        checkpoint_ref=None, cleanup_evidence=None, created_at=now, updated_at=now)
    return _encode(handle)
