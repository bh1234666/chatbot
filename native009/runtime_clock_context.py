"""Refresh factual time and helper state at native GOAL model boundaries.

This is a provider-only tail, not a timer, deadline parser or stop mechanism.
The checkpoint and its original user/tool message order are unchanged.
"""
from datetime import datetime, timezone
import functools
import json
if __package__:
    from .workflow_feedback import observation as workflow_observation
else:
    from workflow_feedback import observation as workflow_observation


INSTRUCTION = (
    'This is a fresh runtime observation, not a new user requirement or permission. '
    'Interpret timing constraints in the accepted request against the supplied clock; '
    'elapsed wall time includes pauses and is not CPU time. Reassess priorities now, '
    'including whether to deliver the best existing result or explain an unresolved issue. '
    'Prefer the next useful, inspectable work step over a large speculative closed loop, '
    'so subsequent observations and user input can inform the next decision. '
    'Preserve successful work; do not repeat tests merely to clear a control-call graph. '
    'A helper waiting or exhausting its own budget is a method limitation, not proof '
    'that the user objective is impossible or that its work succeeded. Decide whether '
    'to use existing verified alternatives, pursue the concrete missing work, or '
    'communicate a specific blocker. Do not invent success or silently discard an '
    'explicitly required independent check. This observation never ends the task.')


def observation(runtime, context, *, now=None, messages=None):
    if context.get('stage') != 'runtime_execution':
        return None
    handle = context.get('operation_id') or context.get('handle_id')
    owner = context.get('owner_scope')
    if not handle or not owner:
        return None
    with runtime.store.connect() as tx:
        task = tx.execute('SELECT o.created_at,t.goal_id FROM operations o JOIN agent_tasks t '
            'ON t.task_id=o.handle_id AND t.owner_scope=o.owner_scope '
            'WHERE o.handle_id=? AND o.owner_scope=?', (handle, owner)).fetchone()
        if task is None or not task['goal_id']:
            return None
        workflow = workflow_observation(tx, handle, owner, messages=messages)
        helpers = []
        for row in tx.execute('SELECT helper_id,status,checkpoint_json FROM helpers '
                'WHERE parent_operation_id=? AND owner_scope=? ORDER BY helper_id', (handle, owner)):
            checkpoint = json.loads(row['checkpoint_json'] or '{}')
            error = checkpoint.get('error') or {}
            helpers.append({'helper_id': row['helper_id'], 'status': row['status'],
                'error_code': error.get('code'), 'error_message': str(error.get('message') or '')[:600],
                'work_success_not_implied': row['status'] != 'SUCCEEDED'})
    now = now or datetime.now(timezone.utc)
    created = datetime.fromisoformat(task['created_at'].replace('Z', '+00:00'))
    return {'now_utc': now.isoformat(), 'task_created_at_utc': task['created_at'],
        'elapsed_wall_seconds': max(0, round((now-created).total_seconds(), 3)),
        'helpers': helpers, 'workflow': workflow, 'instruction': INSTRUCTION}


def install():
    from backend.domain import Runtime
    from src.application.context_sources import sourced_message
    if getattr(Runtime, '_native009_boundary_clock', False):
        return
    original = Runtime._model_complete

    @functools.wraps(original)
    def complete(self, messages, tools, audit_context, *, options=None):
        context = audit_context or {}
        value = observation(self, context, messages=messages)
        if value is not None:
            tail = sourced_message({'role': 'system', 'content': json.dumps(
                {'runtime_execution_observation': value}, ensure_ascii=False)},
                kind='runtime_execution_observation',
                source_ref='operation:'+(context.get('operation_id') or context['handle_id'])+':boundary-clock',
                trust='platform_authority')
            messages = [*messages, tail]
        return original(self, messages, tools, audit_context, options=options)

    Runtime._model_complete = complete
    Runtime._native009_boundary_clock = True
