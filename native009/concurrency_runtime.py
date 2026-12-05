"""Bind native helper execution to the existing 8/default, 32/maximum coordinator.

The native owners still admit budgets, create/claim helpers, execute children,
fence recovery and validate handoffs. Only the missing scheduling seam is added.
"""
from concurrent.futures import ThreadPoolExecutor
import functools
import inspect
import json
import os
import textwrap
from pathlib import Path

VERSION = 'native009.coordinator-binding.v1'


def effective_child_limit(child, parent):
    # None is the original Budget owner's unbounded parent, not zero and not a
    # comparable integer. Preserve the child's explicit/default finite budget.
    return child if parent is None else min(child, parent)


def configured_parallelism():
    path = os.environ.get('AFV2_CONFIG')
    value = (json.loads(Path(path).read_text()).get('agent_runtime') or {}).get('max_helpers', 8) if path else 8
    if type(value) is not int or not 1 <= value <= 32:
        raise ValueError('agent_runtime.max_helpers must be an integer in 1..32')
    return value


def run_admitted(self, assignments, runner):
    """Schedule already owner-admitted native helpers without a second budget debit."""
    from src.domain.agent_runtime.errors import ResourceLimit
    assignments = tuple(assignments)
    if len(assignments) > self.max_parallel:
        raise ResourceLimit('helper proposal exceeds coordinator concurrency budget')
    with ThreadPoolExecutor(max_workers=self.max_parallel, thread_name_prefix='v5-helper') as pool:
        return tuple(pool.map(runner, assignments))


def coordinator_for(runtime, owner_scope):
    resolve = getattr(runtime, 'native009_helper_coordinator_resolver', None)
    if not callable(resolve):
        raise RuntimeError('Original helper coordinator resolver is not bound')
    return resolve(owner_scope)


def install():
    from src.application.agent_runtime.services import HelperCoordinator
    from src.adapters.agent_runtime_coordinator.coordinator import ProductionAgentRuntimeCoordinator
    from src.adapters.sqlite.v5_runtime.native_execution import NativeExecutionLifecycle
    from backend import helper_execution
    from backend.domain import DomainFault
    if getattr(HelperCoordinator, '_native009_bound', False):
        return {'version': VERSION, 'max_helpers': configured_parallelism()}

    from src.adapters.generic_capabilities.execution import native_process_ports
    source = textwrap.dedent(inspect.getsource(native_process_ports.pin_helper_budget_lineage))
    old = 'min(child_budget.get(dimension, default), parent_budget[dimension])'
    if source.count(old) != 1:
        raise RuntimeError('Original helper budget lineage source differs')
    source = source.replace(old, '_native009_effective_child_limit(child_budget.get(dimension, default), parent_budget[dimension])')
    namespace = {**native_process_ports.__dict__, '_native009_effective_child_limit': effective_child_limit}
    exec(compile(source, __file__+':pin_helper_budget_lineage', 'exec'), namespace)
    native_process_ports.pin_helper_budget_lineage = namespace['pin_helper_budget_lineage']

    original_init = ProductionAgentRuntimeCoordinator.__init__
    @functools.wraps(original_init)
    def initialize(self, ports, **kwargs):
        kwargs.setdefault('max_helpers', configured_parallelism())
        original_init(self, ports, **kwargs)
    ProductionAgentRuntimeCoordinator.__init__ = initialize
    HelperCoordinator.run_admitted = run_admitted

    original_boundary = NativeExecutionLifecycle.admit_boundary
    @functools.wraps(original_boundary)
    def boundary(self, task_id, *, tools=None, tool_id=None, helper_count=0):
        if tool_id == 'agent.delegate':
            coord = coordinator_for(self.native, self.adapter.owner_scope)
            if helper_count > coord.max_parallel:
                # Reject before original helper creation or budget consumption.
                raise DomainFault(422, 'HELPER_PARALLEL_LIMIT', 'validation',
                    'Split this delegation into batches no larger than the configured coordinator limit',
                    details={'requested': helper_count, 'max_helpers': coord.max_parallel})
        return original_boundary(self, task_id, tools=tools, tool_id=tool_id, helper_count=helper_count)
    NativeExecutionLifecycle.admit_boundary = boundary

    original_run = helper_execution.run_delegated_helpers
    @functools.wraps(original_run)
    def native_helpers(runtime, principal, parent_handle_id, delegation_result):
        from backend import runtime_ownership
        content = delegation_result.get('content') or {}
        views = content.get('helpers') or []
        if not views:
            return original_run(runtime, principal, parent_handle_id, delegation_result)
        coord = coordinator_for(runtime, principal.owner_scope)
        claim = runtime_ownership.current(runtime.store, parent_handle_id)
        def one(view):
            token = runtime_ownership.activate(claim)
            try:
                # A one-helper invocation uses the original lifecycle unchanged.
                return original_run(runtime, principal, parent_handle_id,
                    {**delegation_result, 'content': {**content, 'helpers': [view]}})['content']['helper_results']
            finally:
                runtime_ownership.deactivate(token)
        runtime.store.runtime_event(parent_handle_id, 'runtime.helper_coordinator_dispatched', principal.principal_id,
            {'coordinator': 'HelperCoordinator', 'max_parallel': coord.max_parallel,
             'helper_count': len(views), 'helper_ids': [v['helper_id'] for v in views]})
        results = [item for batch in coord.run_admitted(views, one) for item in batch]
        return {**delegation_result, 'content': {**content, 'helper_results': results}}
    helper_execution.run_delegated_helpers = native_helpers
    HelperCoordinator._native009_bound = True
    return {'version': VERSION, 'max_helpers': configured_parallelism(), 'maximum_supported': 32}


def bind(application):
    application.runtime.native009_helper_coordinator_resolver = lambda scope: (
        application.v5_sqlite_router.for_scope(scope).production_runtime.coordinator.helpers)
    return {'version': VERSION, 'max_helpers': configured_parallelism()}
