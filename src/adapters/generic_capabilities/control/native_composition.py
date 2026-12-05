"""Production cancellation entry over original Store and six resource owners.

Budget and completion are original-owner adapters. Supplemental budget readiness
is reported separately from binding those implementations.
"""
from datetime import datetime, timezone
import hashlib
import json
import secrets
from backend.domain import DomainFault, utc_now
from backend.native_cancellation import NativeCancellationRepository
from src.application.generic_capabilities.control.api import CapabilityCancellationApi
from src.application.generic_capabilities.control.service import GenericControlCoordinator
from src.domain.generic_capabilities.control.model import ControlContractError
from .native_inventory import NativeCancellationInventory
from .native_targets import NativeHelperCancellationPort, NativeProcessCancellationPort
from .native_other_targets import (NativeCapabilityCancellationPort, NativeMailboxCancellationPort,
    NativeModelCancellationPort, NativeProviderCancellationPort)


class CancellationAdmissionRejected(DomainFault):
    """A definitive rejection before the original cancellation mutation."""


class NativeCancellationAuthority:
    def __init__(self, runtime, principal):
        self.store, self.principal = runtime.store, principal

    def authorize_cancel(self, *, principal_ref, csrf_token, invocation_id, idempotency_key):
        if (principal_ref != self.principal.principal_id or not csrf_token
                or not secrets.compare_digest(csrf_token, self.principal.csrf_token)
                or self.principal.expires_at <= utc_now()):
            return False
        with self.store.connect() as tx:
            principal = tx.execute('SELECT owner_scope,status FROM principals WHERE principal_id=?',
                                  (principal_ref,)).fetchone()
            operation = tx.execute('SELECT 1 FROM operations WHERE owner_scope=? AND handle_id=?',
                                  (self.principal.owner_scope, invocation_id)).fetchone()
        return bool(principal and principal['status'] == 'ACTIVE'
                    and principal['owner_scope'] == self.principal.owner_scope and operation)


class NativeCancellationComposition:
    def __init__(self, runtime, principal):
        self.runtime, self.principal = runtime, principal
        self.inventory = NativeCancellationInventory(runtime, principal)
        self.repository = NativeCancellationRepository(runtime, principal, inventory=self.inventory)
        self.capability = NativeCapabilityCancellationPort(runtime, principal, self.repository)
        self.authority = NativeCancellationAuthority(runtime, principal)
        from .native_budget import NativeBudgetControlPort
        from .native_completion import NativeCompletionOwner
        self.budget = NativeBudgetControlPort(runtime, principal, self.repository)
        self.completion = NativeCompletionOwner(runtime, principal, self.repository)
        self._coordinator = GenericControlCoordinator(
            budget=self.budget, cancellations=self.repository,
            mailbox=NativeMailboxCancellationPort(runtime, principal, self.repository),
            model=NativeModelCancellationPort(runtime, principal, self.repository),
            capability=self.capability,
            helper=NativeHelperCancellationPort(runtime, principal, self.repository),
            process=NativeProcessCancellationPort(runtime, principal, self.repository),
            provider=NativeProviderCancellationPort(runtime, principal, self.repository),
            completion=self.completion, evidence_outputs=self.completion, effect_inventory=self.completion)
        self._api = CapabilityCancellationApi(coordinator=self._coordinator,
            capability=self.capability, authority=self.authority)

    def context(self, invocation_id):
        return self.capability.read_cancel_context(invocation_id)

    def evaluate_completion(self, task_id):
        fence = self.repository.current_watermark(task_id)
        if fence is None:
            raise ControlContractError('original completion task is unavailable')
        evidence = self.completion.read_evidence_map(task_id=task_id, fence=fence)
        return self._coordinator.evaluate_completion(evidence=evidence, current_fence=fence,
            now=datetime.now(timezone.utc))

    def readiness(self, task_id=None):
        ports = {'cancellation': self.repository, 'authority': self.authority,
            'budget': self.budget, 'completion': self.completion,
            'evidence_outputs': self.completion, 'effect_inventory': self.completion,
            **{name.lower(): owner for name, owner in self._coordinator._targets.items()}}
        states = [{'slot': name, 'implementation': type(owner).__module__ + '.' + type(owner).__name__,
                   'bound': True, 'ready': True, 'reasons': []} for name, owner in sorted(ports.items())]
        budget_state = next(row for row in states if row['slot'] == 'budget')
        budget_state.update(ready=False, reasons=['supplemental_dimensions_not_fully_metered'],
            original_metered_dimensions=['model_turns', 'tool_calls', 'helpers', 'cost_units'])
        try:
            budget_state['owner_readiness'] = self.budget.readiness()
        except Exception as exc:
            budget_state['reasons'].append('original_budget_readiness_unavailable:' + type(exc).__name__)
        if task_id is not None:
            try:
                _, _, snapshot = self.budget._read(self.budget.reference(task_id))
                budget_state['configured_supplemental_dimensions'] = sorted(
                    key for key, value in snapshot['quota'].items() if value > 0)
                budget_state['disabled_supplemental_dimensions'] = sorted(
                    key for key, value in snapshot['quota'].items() if value == 0)
            except Exception as exc:
                budget_state['reasons'].append('original_budget_snapshot_unavailable:' + type(exc).__name__)
        if not callable(getattr(self.runtime.store, 'native_outcome_resolver', None)):
            for row in states:
                if row['slot'] in {'completion', 'evidence_outputs'}:
                    row.update(ready=False, reasons=['original_outcome_owner_unbound'])
        return {'full_control_ready': all(row['ready'] for row in states),
                'cancellation_ready': all(row['ready'] for row in states
                    if row['slot'] not in {'budget', 'completion', 'evidence_outputs', 'effect_inventory'}),
                'slots': states}

    def cancel(self, invocation_id, body, request_id):
        try:
            context = self.context(invocation_id)
        except DomainFault as exc:
            raise CancellationAdmissionRejected(exc.status, exc.code, exc.category,
                exc.message, retryable=exc.retryable, details=exc.details) from None
        if context is None:
            raise CancellationAdmissionRejected(404, 'NOT_FOUND', 'not_found', 'Admitted Generic task was not found')
        expected = body.get('expected_invocation_revision', context.invocation_revision)
        watermark = body.get('cancellation_watermark', context.fence.cancellation_watermark)
        if (type(expected) is not int or expected != context.invocation_revision
                or type(watermark) is not int or watermark != context.fence.cancellation_watermark):
            raise CancellationAdmissionRejected(409, 'VERSION_CONFLICT', 'conflict', 'Original task cancellation binding is stale')
        if not self.authority.authorize_cancel(principal_ref=self.principal.principal_id,
                csrf_token=self.principal.csrf_token, invocation_id=invocation_id, idempotency_key=request_id):
            raise CancellationAdmissionRejected(403, 'FORBIDDEN', 'authorization', 'Current cancellation authority is required')
        # Preserve the original HTTP owner ordering: stop new Runtime dispatch
        # before propagating to processes/helpers/model/provider resources.
        with self.runtime.store._write_lock:
            try:
                context.fence.assert_exact(self.repository.current_watermark(invocation_id))
            except ControlContractError as exc:
                raise CancellationAdmissionRejected(409, 'VERSION_CONFLICT', 'conflict', str(exc)) from None
            self.runtime.store.cancel_operation(self.principal, invocation_id, body.get('reason', 'generic_cancel'))
            # The original canceled event advances agent_tasks.version through
            # its native projection. Bind that committed successor revision;
            # never reuse the caller's pre-transition revision as a live fence.
            canceled_context = self.context(invocation_id)
            if canceled_context is None:
                raise DomainFault(409, 'VERSION_CONFLICT', 'conflict', 'Canceled task owner is unavailable')
        try:
            result = self._api.cancel(invocation_id=invocation_id, contract_version='1.1',
                idempotency_key=request_id, csrf_token=self.principal.csrf_token,
                principal_ref=self.principal.principal_id, request_id=request_id,
                body={'expected_invocation_revision': canceled_context.invocation_revision,
                      'cancellation_watermark': canceled_context.fence.cancellation_watermark,
                      'reason_code': 'generic_cancel'}, owner_now=datetime.now(timezone.utc))
        except ControlContractError as exc:
            raise DomainFault(409, 'VERSION_CONFLICT', 'conflict', str(exc)) from None
        return {'invocation_id': invocation_id,
            'operation': self.runtime.store.operation(self.principal, invocation_id),
            'resources': self.runtime.dispatcher.handle_resource_state(self.principal, invocation_id),
            'cancellation': result['data'], 'cancellation_contract_version': result['contract_version'],
            'requested_task_revision': expected, 'cancellation_task_revision': canceled_context.invocation_revision}


def cancellation_mutation_once(store, principal, route_key, request_id, command, operation):
    """Use the original HTTP replay ledger without holding its lock during IO."""
    request_hash = hashlib.sha256(json.dumps(command, ensure_ascii=False, sort_keys=True,
        separators=(',', ':')).encode()).hexdigest()
    with store._write_lock, store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        prior = tx.execute('SELECT request_hash,status,response_json FROM closed_http_mutation_replays '
            'WHERE owner_scope=? AND route_key=? AND request_id=?',
            (principal.owner_scope, route_key, request_id)).fetchone()
        if prior is not None:
            if not secrets.compare_digest(prior['request_hash'], request_hash):
                raise DomainFault(409, 'IDEMPOTENCY_CONFLICT', 'conflict', 'Request input differs')
            if prior['status'] != 'COMMITTED' or not prior['response_json']:
                raise DomainFault(409, 'IDEMPOTENCY_OUTCOME_UNKNOWN', 'conflict',
                    'Cancellation is in progress or requires reconciliation')
            saved = json.loads(prior['response_json'])
            if set(saved) == {'cancellation_admission_rejected'}:
                raise CancellationAdmissionRejected(**saved['cancellation_admission_rejected'])
            return saved, True
        tx.execute("INSERT INTO closed_http_mutation_replays VALUES(?,?,?,?, 'PENDING',NULL,?)",
            (principal.owner_scope, route_key, request_id, request_hash, utc_now()))
    # Preserve PENDING on interruption or partial propagation. Never erase an
    # uncertain cancellation effect and run it again under the same request.
    rejection = None
    try:
        result = operation()
    except CancellationAdmissionRejected as exc:
        rejection = exc
        result = {'cancellation_admission_rejected': {key: getattr(exc, key)
            for key in ('status', 'code', 'category', 'message', 'retryable', 'details')}}
    if not isinstance(result, dict):
        raise DomainFault(503, 'DEPENDENCY_UNAVAILABLE', 'dependency', 'Invalid cancellation owner result')
    with store._write_lock, store.connect() as tx:
        tx.execute('BEGIN IMMEDIATE')
        changed = tx.execute("UPDATE closed_http_mutation_replays SET status='COMMITTED',response_json=? "
            "WHERE owner_scope=? AND route_key=? AND request_id=? AND request_hash=? AND status='PENDING'",
            (json.dumps(result, ensure_ascii=False), principal.owner_scope, route_key, request_id,
             request_hash)).rowcount
        if changed != 1:
            raise DomainFault(409, 'IDEMPOTENCY_OUTCOME_UNKNOWN', 'conflict',
                'Cancellation result could not be committed')
    if rejection is not None:
        raise rejection
    return result, False
