"""Original model, mailbox, external effect and tool cancellation owners."""
import json
from .native_inventory import NativeCancellationInventory
from .native_targets import _NativeTarget
from src.domain.generic_capabilities.control.model import (
    CancelAcknowledgementOutcome as Outcome, ControlContractError,
)


class _OwnedTarget(_NativeTarget):
    def _handles(self, tx, request):
        return NativeCancellationInventory(self.runtime, self.principal).handles(
            tx, request.fence.task_id)[0]

    def _handle(self, handle, request):
        with self.store.connect() as tx:
            if handle not in self._handles(tx, request):
                raise ControlContractError('cancellation target is not owned by this task')
        return handle


class NativeModelCancellationPort(_OwnedTarget):
    kind = 'MODEL'

    def cancel(self, *, target_ref, request):
        self._current(request)
        prior = self._prior(target_ref, request)
        if prior is not None:
            return prior
        handle = self._handle(target_ref.removeprefix('model:'), request)
        dispatcher = self.runtime.dispatcher
        signaled = dispatcher._cancel_provider_for_handle(handle)
        with dispatcher._provider_cancel_lock:
            pending = len(dispatcher._provider_cancelers.get(handle, ()))
        return self._record(target_ref, request, Outcome.UNKNOWN if pending else Outcome.ACKNOWLEDGED,
            {'handle_id': handle, 'cancel_signals': signaled, 'active_provider_requests': pending})


class NativeProviderCancellationPort(_OwnedTarget):
    kind = 'PROVIDER'

    def cancel(self, *, target_ref, request):
        self._current(request)
        prior = self._prior(target_ref, request)
        if prior is not None:
            return prior
        event_id = target_ref.removeprefix('provider-admission:')
        matches = None
        with self.store.connect() as tx:
            inventory = NativeCancellationInventory(self.runtime, self.principal)
            for handle in self._handles(tx, request):
                for admission, attempts in inventory.provider_attempts(tx, handle):
                    if admission == event_id:
                        matches = attempts
        if matches is None:
            raise ControlContractError('provider admission is not owned by this task')
        # The original external owner offers no safe hard cancellation. Its
        # committed receipt is authoritative; a closed socket cannot prove that
        # the remote side effect did not occur.
        outcome = Outcome.UNKNOWN
        if matches and all(row['status'] == 'COMPLETED' for row in matches):
            outcome = Outcome.APPLIED
        elif matches and all(row['status'] == 'FAILED' and
                json.loads(row['error_json'] or '{}').get('confirmed') is True for row in matches):
            outcome = Outcome.CONFIRMED_NOT_APPLIED
        return self._record(target_ref, request, outcome,
            {'admission_event_id': event_id, 'attempts': [
                {'attempt_id': row['attempt_id'], 'status': row['status']} for row in matches],
             'hard_cancel_supported': False})


class NativeCapabilityCancellationPort(_OwnedTarget):
    kind = 'CAPABILITY'

    def read_cancel_context(self, invocation_id):
        """HTTP invocation identity is the original admitted Runtime task."""
        from src.application.generic_capabilities.control.ports import InvocationCancellationContext
        with self.store.connect() as tx:
            admitted = tx.execute("SELECT 1 FROM domain_events WHERE stream_id=? "
                "AND event_type='generic.runtime_invocation_admitted' "
                "AND json_extract(payload_json,'$.owner_scope')=? LIMIT 1",
                ('chain:' + invocation_id, self.principal.owner_scope)).fetchone()
            if admitted is None:
                return None
            fence = self.cancellations._watermark(tx, invocation_id)
            if fence is None:
                return None
            targets = NativeCancellationInventory(self.runtime, self.principal)(
                tx, invocation_id, 'TASK_CANCEL', fence)
            return InvocationCancellationContext(invocation_id, self.principal.owner_scope,
                fence.task_revision, fence, targets)

    def _invocation(self, target_ref, request):
        with self.store.connect() as tx:
            row = tx.execute('SELECT * FROM native_generic_invocations WHERE deployment_id=? '
                'AND owner_scope=? AND invocation_id=?', (self.store.deployment_id,
                self.principal.owner_scope, target_ref.removeprefix('invocation:'))).fetchone()
            if row is None or row['task_id'] not in self._handles(tx, request):
                raise ControlContractError('capability invocation is not owned by this task')
        facts = {}
        if row['state'] != 'SUCCEEDED':
            facts = self.runtime.dispatcher.interrupt_handle_resources(self.principal,
                row['task_id'], mode='cancel', reason=request.reason_code)
        return self._record(target_ref, request,
            Outcome.APPLIED if row['state'] == 'SUCCEEDED' else Outcome.UNKNOWN,
            {'invocation_id': row['invocation_id'], 'original_state': row['state'], 'owner_receipt': facts})

    def cancel(self, *, target_ref, request):
        self._current(request)
        prior = self._prior(target_ref, request)
        if prior is not None:
            return prior
        if target_ref.startswith('invocation:'):
            return self._invocation(target_ref, request)
        execution = target_ref.removeprefix('execution:')
        with self.store.connect() as tx:
            row = tx.execute('SELECT * FROM tool_executions WHERE execution_id=? AND owner_scope=?',
                             (execution, self.principal.owner_scope)).fetchone()
            if row is None or row['handle_id'] not in self._handles(tx, request):
                raise ControlContractError('capability execution is not owned by this task')
        if row['tool_id'] == 'process.run':
            raise ControlContractError('process execution requires its PROCESS owner')
        facts = {}
        if row['status'] != 'COMPLETED':
            facts = self.runtime.dispatcher.interrupt_handle_resources(self.principal,
                row['handle_id'], mode='cancel', reason=request.reason_code)
            with self.store.connect() as tx:
                row = tx.execute('SELECT * FROM tool_executions WHERE execution_id=?', (execution,)).fetchone()
        # Generic tool failure is not evidence that external side effects did
        # not occur. Only a committed completed execution closes this target.
        outcome = Outcome.APPLIED if row['status'] == 'COMPLETED' else Outcome.UNKNOWN
        return self._record(target_ref, request, outcome,
            {'execution_id': execution, 'original_status': row['status'], 'owner_receipt': facts})


class NativeMailboxCancellationPort(_OwnedTarget):
    kind = 'MAILBOX'

    def cancel(self, *, target_ref, request):
        self._current(request)
        prior = self._prior(target_ref, request)
        if prior is not None:
            return prior
        handle, sequence = target_ref.removeprefix('mailbox:').rsplit(':', 1)
        self._handle(handle, request)
        sequence = int(sequence)
        with self.store.connect() as tx:
            expected = request.fence.cancellation_watermark if handle == request.fence.task_id else tx.execute(
                "SELECT COALESCE(MAX(queue_seq),0) FROM interrupt_queue WHERE owner_scope=? "
                "AND handle_id=? AND classification IN ('stop','abort','change_goal','continue')",
                (self.principal.owner_scope, handle)).fetchone()[0]
        if sequence != expected:
            raise ControlContractError('mailbox control sequence differs from cancellation scope')
        if not sequence:
            return self._record(target_ref, request, Outcome.CONFIRMED_NOT_APPLIED,
                {'handle_id': handle, 'control_sequence': 0, 'control_entry_present': False})
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute('BEGIN IMMEDIATE')
            request.fence.assert_exact(self.cancellations._watermark(tx, request.fence.task_id))
            facts = self.runtime.interrupt_service.settle_control_entry(
                self.principal, handle, sequence, connection=tx)
        outcome = Outcome.ACKNOWLEDGED if facts['settled'] else Outcome.UNKNOWN
        return self._record(target_ref, request, outcome, facts)
