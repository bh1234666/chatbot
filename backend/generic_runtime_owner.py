"""Generic effectful calls through the original Runtime tool boundary.

No loop, scheduler, ledger, retry count, process or helper executor is owned here.
The caller must pass the existing Runtime failure counts and captured claim.
"""
from contextlib import closing
import json
from .domain import DomainFault
from . import runtime_ownership


class NativeRuntimeInvocations:
    CAPABILITIES = frozenset({'process.run', 'agent.delegate'})

    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store

    def execute(self, principal, task_id, capability_id, arguments, *, call_id,
                failure_counts, dispatch_deadline=None, helper_resume=None):
        if capability_id not in self.CAPABILITIES:
            raise DomainFault(422, 'GENERIC_CAPABILITY_UNSUPPORTED', 'validation',
                              'Capability is not bound to this original owner')
        if type(arguments) is not dict or type(failure_counts) is not dict:
            raise DomainFault(422, 'GENERIC_RUNTIME_INPUT_INVALID', 'validation',
                              'Original arguments and failure-count context are required')
        if type(call_id) is not str or not call_id or len(call_id) > 200:
            raise DomainFault(422, 'GENERIC_CALL_ID_REQUIRED', 'validation', 'Original call identity is required')
        claim = runtime_ownership.current(self.store, task_id)
        if claim is None or claim['owner_scope'] != principal.owner_scope:
            raise DomainFault(409, 'GENERIC_RUNTIME_REQUIRED', 'concurrency', 'Original Runtime claim is required')
        with closing(self.store.connect()) as tx:
            runtime_ownership.assert_current(self.store, tx, task_id)
        # _execute_for_model admits the parent policy budget, checkpoints the
        # helper fork atomically, runs original native children and consumes
        # their structured handoffs. It also records normal durable tool facts.
        return self.runtime._execute_for_model(principal, task_id, {
            'id': call_id, 'type': 'function', 'function': {
                'name': capability_id, 'arguments': json.dumps(arguments, ensure_ascii=False)}},
            failure_counts, dispatch_deadline=dispatch_deadline, helper_resume=helper_resume)
