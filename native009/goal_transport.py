"""Authenticated presentation adapter; original native owners control tasks/goals."""

def install(app, bridge):
    native = bridge['native']
    fault = bridge['DomainFault']

    def read(actor, handle):
        runtime = native.v5_sqlite_router.for_scope(actor.owner_scope).runtime_handlers
        task = runtime.api_261_read_task(handle)
        if task is None or not task.goal_id:
            raise fault(404, 'NATIVE_GOAL_NOT_FOUND', 'not_found', 'This native task has no persistent goal')
        goal = runtime.api_270_read_goal(task.goal_id)
        if goal is None:
            raise fault(409, 'NATIVE_GOAL_MISSING', 'conflict', 'The original goal owner has no current revision')
        operation = native.store.operation(actor, handle)
        state = task.state.value
        error = operation.get('error') or {}
        if goal.state.value == 'COMPLETED':
            phase = 'complete'
        elif goal.state.value == 'PAUSED' or state in {'PAUSED', 'PAUSING'} or error.get('code') in {'USER_STOPPED', 'RUNTIME_INPUT_STOPPED'}:
            phase = 'paused'
        elif goal.state.value in {'BLOCKED', 'WAITING_INPUT', 'WAITING_EXTERNAL', 'CANCELED', 'CANCELING'} or state in {
                'WAITING_INPUT', 'WAITING_APPROVAL', 'PARTIAL', 'UNKNOWN', 'FAILED', 'CANCELED', 'COMPLETED'}:
            phase = 'blocked'
        else:
            phase = 'active'
        result = operation.get('result') or {}
        return {'handle_id': handle, 'goal_id': goal.goal_id, 'goal_revision': goal.revision,
                'task_version': task.version, 'task_state': state, 'goal_state': goal.state.value,
                'objective': goal.objective, 'phase': phase, 'max_model_turns': goal.budget.max_model_turns,
                'status': operation['status'], 'response_finished': result.get('response_finished'),
                'task_completed': result.get('task_completed'), 'completion_proof_ref': task.completion_proof_ref,
                'blocked_reason': str(error.get('message') or ('原生目标等待确认或继续：' + state))}

    @app.get('/v1/runs/{handle}/goal')
    def get_goal(handle: str, session_id: str):
        actor = bridge['require_handle'](session_id, handle)
        return bridge['clean'](read(actor, handle))

    @app.post('/v1/runs/{handle}/goal')
    def control_goal(handle: str, body: dict):
        request_id = bridge['request_identity'](body)
        with bridge['LOCK']:
            actor = bridge['require_handle'](body.get('session_id'), handle, write=True)
            current = read(actor, handle)
            if body.get('goal_id') != current['goal_id'] or body.get('goal_revision') != current['goal_revision']:
                raise fault(409, 'NATIVE_GOAL_STALE', 'conflict', 'Native goal revision changed; refresh before retrying')
            version = body.get('task_version')
            if type(version) is not int or version != current['task_version']:
                raise fault(409, 'NATIVE_TASK_STALE', 'conflict', 'Native task revision changed; refresh before retrying')
            runtime = native.v5_sqlite_router.for_scope(actor.owner_scope).runtime_handlers
            action = body.get('action')
            if action == 'pause':
                runtime.api_264_pause_task(handle, version)
            elif action == 'resume':
                runtime.api_265_resume_task(handle, version)
            elif action == 'clear':
                if current['task_state'] not in {'CANCELED', 'COMPLETED', 'FAILED'}:
                    runtime.api_266_cancel_task(handle, version)
            elif action == 'edit':
                objective = body.get('objective')
                if not isinstance(objective, str) or not objective.strip() or len(objective) > 1_000_000:
                    raise fault(422, 'NATIVE_GOAL_INVALID', 'validation', 'A bounded nonempty objective is required')
                bridge['operation_action'](actor, handle, {'message': objective.strip(),
                    'client_message_id': request_id, 'classification': 'change_goal', 'mode': 'steer'}, 'interrupt')
            else:
                raise fault(422, 'NATIVE_GOAL_ACTION_INVALID', 'validation', 'Unsupported native goal action')
            return bridge['clean'](read(actor, handle))

    return read
