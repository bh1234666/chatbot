"""Requirement functions owned and invoked by the original NativeWorkGraphPort.

No execution loop, scheduler, provider call, independent transaction owner or
schema lives here. Persistence uses the original WorkPlan/graph/event owners.
"""
from dataclasses import asdict
import json

from backend.goal_requirements import (arguments_match, render_output_values,
    review_instruction, source_hash, validate_requirements, validate_review)
from src.domain.agent_runtime import AgentWorkPlanProposal, EffectOutcome, ToolObservation, canonical_hash
from src.domain.agent_runtime.errors import ContractMismatch


def snapshot(port, connection, task_id):
    task = connection.execute('SELECT t.* FROM agent_tasks t JOIN agent_task_execution_bindings b '
        'ON b.deployment_id=t.deployment_id AND b.owner_scope=t.owner_scope AND b.task_id=t.task_id '
        "WHERE t.deployment_id=? AND t.owner_scope=? AND t.task_id=? AND b.mode='GOAL' AND b.execution_owner='native'",
        (port.adapter.deployment_id, port.adapter.owner_scope, task_id)).fetchone()
    if task is None or not task['goal_id']:
        return None
    goal = connection.execute('SELECT objective_json FROM persistent_goal_revisions WHERE deployment_id=? '
        'AND owner_scope=? AND goal_id=? AND revision=?',
        (task['deployment_id'], task['owner_scope'], task['goal_id'], task['goal_revision'])).fetchone()
    if goal is None:
        raise ContractMismatch('original goal requirement source is unavailable')
    source = json.loads(goal['objective_json'])['objective']
    proposed = []
    event = connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
        "AND event_type IN ('agent_runtime.requirements_proposed','agent_runtime.requirements_source_revised') "
        "AND json_extract(payload_json,'$.goal_revision')=? ORDER BY stream_seq DESC LIMIT 1",
        (task_id, task['goal_revision'])).fetchone()
    if event is not None:
        payload = json.loads(event[0])
        if payload['owner_scope'] != task['owner_scope'] or payload['source_sha256'] != source_hash(payload['source_text']):
            raise ContractMismatch('original requirement source identity differs')
        source, proposed = payload['source_text'], payload['requirements']
    review = connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
        "AND event_type='agent_runtime.requirements_reviewed' AND json_extract(payload_json,'$.goal_revision')=? "
        'ORDER BY stream_seq DESC LIMIT 1', (task_id, task['goal_revision'])).fetchone()
    reviewed = json.loads(review[0]) if review is not None else None
    if reviewed is not None and (reviewed['source_sha256'] != source_hash(source) or reviewed['owner_scope'] != task['owner_scope']):
        raise ContractMismatch('requirement review no longer binds the current source')
    if reviewed is not None:
        try:
            requirements = validate_review({'source_sha256':reviewed['source_sha256'],
                'requirements':reviewed['requirements']}, source, proposed)
            identity = canonical_hash({'task_id':task_id,'goal_revision':task['goal_revision'],
                'source_sha256':source_hash(source),'requirements':requirements})
            if reviewed['graph_id'] != 'graph:native-requirements-'+identity:
                raise ValueError('requirement proposal no longer matches its original graph identity')
            proposal = AgentWorkPlanProposal(**reviewed['proposal'])
            if (proposal.proposal_id != 'native-requirements-'+identity or proposal.task_id != task_id
                    or proposal.goal_revision != task['goal_revision'] or proposal.summary != source
                    or len(proposal.node_proposals) != len(requirements)):
                raise ValueError('requirement WorkPlanProposal identity differs')
            for requirement, node in zip(requirements, proposal.node_proposals):
                if (node['node_id'] != requirement['id'] or node['purpose'] != requirement['source_quote']
                        or node['kind'] != 'native_requirement'):
                    raise ValueError('requirement work node differs from the original source proposal')
        except (ValueError, TypeError, KeyError) as exc:
            raise ContractMismatch(str(exc)) from exc
    return {'task': dict(task), 'source_text': source, 'requirements': proposed, 'review': reviewed}


def propose(port, connection, task_id, source, requirements, principal_id):
    state = snapshot(port, connection, task_id)
    if state is None:
        return
    if source != state['source_text']:
        raise ContractMismatch('R2 requirement source differs from the original goal')
    proposed = validate_requirements(requirements, source) if requirements is not None else []
    port.store._append_event(connection, f'chain:{task_id}', 'agent_runtime.requirements_proposed', principal_id,
        {'owner_scope': port.adapter.owner_scope, 'task_id': task_id, 'goal_revision': state['task']['goal_revision'],
         'source_text': source, 'source_sha256': source_hash(source), 'requirements': proposed,
         'semantic_status': 'R2_PROPOSAL_NOT_COMPLETION_PROOF'}, correlation_id=task_id)


def instruction(port, task_id):
    with port.store.connect() as connection:
        state = snapshot(port, connection, task_id)
        observed = evaluate(port, connection, task_id, None) if state is not None and state['review'] is not None else None
    if state is None:
        return None
    if state['review'] is None:
        return {**review_instruction(state['source_text'], state['requirements']), 'needs_review': True}
    return {'needs_review':False, 'source_text':state['source_text'],
        'source_sha256':source_hash(state['source_text']), 'requirements':state['review']['requirements'],
        'observed_requirement_ids':list(observed.get('matched') or {}),
        'instruction':'These are the original durable requirements. Continue missing work; do not repeat '
            'already observed inputs. For exact deterministic reporting return only '
            '{"goal_output_bindings":[all output_value requirement ids in their accepted order]}. '
            'The original output path resolves actual values and aggregates; do not guess values '
            'or append a free-text answer. Unverified requirements remain incomplete; '
            'do not claim the GOAL is complete or replace its requirements with a subset.'}


def revise_source(port, connection, task_id, actor_id, message, replaces_goal, source_input_id):
    """Called before the original input owner advances its goal revision."""
    state = snapshot(port, connection, task_id)
    if state is None:
        return
    source = message if replaces_goal else state['source_text'] + '\n' + message
    proposed = [] if replaces_goal else ((state['review'] or {}).get('requirements') or state['requirements'])
    source_row = connection.execute('SELECT * FROM interrupt_queue WHERE interrupt_id=? AND handle_id=? AND owner_scope=?',
        (source_input_id, task_id, port.adapter.owner_scope)).fetchone()
    if source_row is None:
        raise ContractMismatch('goal requirements revision has no original accepted input')
    port.store._append_event(connection, f'chain:{task_id}', 'agent_runtime.requirements_source_revised', actor_id,
        {'task_id': task_id, 'owner_scope': port.adapter.owner_scope,
         'goal_revision': state['task']['goal_revision'] + 1, 'source_text': source,
         'source_sha256': source_hash(source), 'requirements': proposed,
         'source_input_ref': 'native-input:' + source_input_id,
         'source_input_request_hash': source_row['request_hash'], 'replaces_goal': bool(replaces_goal),
         'prior_source_sha256': source_hash(state['source_text'])}, correlation_id=task_id)


def accept_response(port, task_id, activation_epoch, response):
    """Validate first R3 proposal before any original model tool dispatch."""
    with port.store._write_lock, port.store.connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        state = snapshot(port, connection, task_id)
        if state is None or state['review'] is not None:
            return response
        task = state['task']
        if task['activation_epoch'] != activation_epoch or task['state'] != 'RUNNING':
            raise ContractMismatch('requirement review task activation is stale')
        try:
            value = json.loads(response.get('content') or '')
            if type(value) is not dict or set(value) != {'goal_requirements_review'}:
                raise ValueError('first GOAL execution response needs its source requirement review')
            reviewed = validate_review(value['goal_requirements_review'], state['source_text'], state['requirements'])
        except (TypeError, ValueError) as exc:
            raise ContractMismatch(str(exc)) from exc
        identity = canonical_hash({'task_id': task_id, 'goal_revision': task['goal_revision'],
            'source_sha256': source_hash(state['source_text']), 'requirements': reviewed})
        proposal = AgentWorkPlanProposal(proposal_id='native-requirements-'+identity, task_id=task_id,
            goal_revision=task['goal_revision'], base_graph_version=0, plan_kind='native-source-requirements',
            summary=state['source_text'], node_proposals=tuple({'node_id': r['id'], 'purpose': r['source_quote'],
                'kind': 'native_requirement', 'capability_id': r['predicate'].get('tool_id'),
                'input_refs': ('source:sha256:'+source_hash(state['source_text']),),
                'dependencies': tuple(r['predicate'].get('dependencies') or ()),
                'expected_observations': ('deterministic_requirement_evidence',)} for r in reviewed),
            assumptions=('Semantic R2/R3 requirement proposal, not formal completeness proof',),
            requested_capabilities=tuple(sorted({r['predicate']['tool_id'] for r in reviewed if r['predicate']['kind']=='tool_observation'})),
            model_turn_id=response.get('model_request_id') or 'native-model-requirements:'+identity)
        graph = port.adapter.validate_and_commit(proposal, connection=connection)
        actor = port.adapter._operation_context_for_task(task_id).principal.principal_id
        port.store._append_event(connection, f'chain:{task_id}', 'agent_runtime.requirements_reviewed', actor,
            {'task_id': task_id, 'owner_scope': task['owner_scope'], 'goal_revision': task['goal_revision'],
             'source_text': state['source_text'], 'source_sha256': source_hash(state['source_text']),
             'requirements': reviewed, 'graph_id': graph.graph_id, 'graph_version': graph.version,
             'activation_epoch': activation_epoch, 'proposal': asdict(proposal)}, correlation_id=task_id)
        connection.execute('UPDATE agent_tasks SET graph_id=?,version=version+1 WHERE task_id=? AND owner_scope=?',
            (graph.graph_id, task_id, task['owner_scope']))
    return {**response, 'content': ''}


def observation_candidates(port, connection, state):
    task = state['task']; candidates = []
    plans = connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
        "AND event_type='agent_runtime.native_plan_committed' AND json_extract(payload_json,'$.goal_revision')=?",
        (task['task_id'], task['goal_revision'])).fetchall()
    observations = connection.execute("SELECT event_id,payload_json FROM domain_events WHERE correlation_id=? "
        "AND event_type='agent_runtime.native_tool_observed'", (task['task_id'],)).fetchall()
    by_node = {}
    for row in observations:
        event = json.loads(row['payload_json'])
        by_node[(event.get('graph_id'), event.get('node_id'))] = (row['event_id'], event)
    for row in plans:
        plan = json.loads(row[0])
        if plan['owner_scope'] != task['owner_scope']:
            continue
        for index, call in enumerate(plan['tool_calls']):
            seen = by_node.get((plan['graph_id'], f'call-{index}'))
            if seen is None:
                continue
            event_id, event = seen; fact = event['fact']
            node = connection.execute('SELECT state,result_ref FROM agent_work_nodes WHERE deployment_id=? '
                'AND owner_scope=? AND graph_id=? AND graph_version=? AND node_id=?',
                (task['deployment_id'], task['owner_scope'], plan['graph_id'], plan['graph_version'], f'call-{index}')).fetchone()
            if node is None or node['state'] != 'SUCCEEDED' or node['result_ref'] != 'native-tool-event:'+event_id:
                continue
            if (event.get('owner_scope') != task['owner_scope'] or fact.get('call_id') != call.get('id')
                    or not port.durable_fact(connection, task['task_id'], task['owner_scope'], fact)):
                continue
            identity = port.lifecycle.native.dispatcher.resolve_tool_identity(call['function']['name'])
            canonical = identity.get('canonical_tool_id') or call['function']['name']
            if canonical != fact.get('tool_id'):
                continue
            content = event.get('observed_content')
            content_verified = content is not None and any(r.get('content_sha256') == canonical_hash(content)
                and r.get('kind') == 'read_observation' for r in fact.get('receipts') or [])
            candidates.append({'event_id': event_id, 'call': call, 'tool_id': canonical,
                'fact': fact, 'content': content if content_verified else None})
    return candidates


def evaluate(port, connection, task_id, output):
    state = snapshot(port, connection, task_id)
    if state is None:
        return {'applicable': False, 'complete': True, 'missing': []}
    if state['review'] is None:
        return {'applicable': True, 'complete': False, 'missing': ['requirements_review_missing']}
    reviewed = state['review']; candidates = observation_candidates(port, connection, state)
    matched = {}; contents = {}; missing = []
    for requirement in reviewed['requirements']:
        if requirement['predicate']['kind'] != 'tool_observation':
            continue
        found = next((c for c in candidates if arguments_match(requirement, c['call'], c['tool_id'])), None)
        if found is None:
            missing.append(requirement['id'])
        else:
            matched[requirement['id']] = found
            if found['content'] is not None:
                contents[requirement['id']] = found['content']
    try:
        exact_output = output is not None and output == render_output_values(reviewed['requirements'], contents)
    except (ValueError, TypeError, KeyError, IndexError):
        exact_output = False
    output_requirements = []
    for requirement in reviewed['requirements']:
        predicate = requirement['predicate']
        if predicate['kind'] == 'unverified':
            missing.append(requirement['id'])
        elif predicate['kind'] == 'output_value':
            if not exact_output:
                missing.append(requirement['id'])
            else:
                output_requirements.append(requirement['id'])
    return {'applicable': True, 'complete': not missing, 'missing': missing,
        'review': reviewed, 'matched': matched, 'outputs': output_requirements,
        'output_sha256': source_hash(output) if isinstance(output, str) else None}


def bind_output_response(port, task_id, activation_epoch, response):
    if response.get('tool_calls'):
        return response
    try:
        content = json.loads(response.get('content') or '')
    except (ValueError, TypeError):
        return response
    if type(content) is not dict or 'goal_output_bindings' not in content:
        return response
    with port.store._write_lock, port.store.connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        state = snapshot(port, connection, task_id)
        if state is None or state['review'] is None or state['task']['activation_epoch'] != activation_epoch:
            raise ContractMismatch('goal output has no current original requirement review')
        if state['task']['state'] != 'RUNNING':
            return response
        reviewed = state['review']; expected = [r['id'] for r in reviewed['requirements'] if r['predicate']['kind']=='output_value']
        if set(content) != {'goal_output_bindings'} or content['goal_output_bindings'] != expected or not expected:
            raise ContractMismatch('goal output must bind exactly all original output requirements')
        observed = evaluate(port, connection, task_id, None)
        contents = {identity:found['content'] for identity,found in observed.get('matched',{}).items() if found['content'] is not None}
        try:
            output = render_output_values(reviewed['requirements'], contents)
        except (ValueError, TypeError, KeyError, IndexError):
            # Missing observations remain an original completion gap. They are
            # neither guessed values nor a new execution/transport failure.
            return response
        actor = port.adapter._operation_context_for_task(task_id).principal.principal_id
        port.store._append_event(connection, f'chain:{task_id}', 'agent_runtime.goal_output_bound', actor,
            {'task_id':task_id,'owner_scope':port.adapter.owner_scope,'goal_revision':reviewed['goal_revision'],
             'source_sha256':reviewed['source_sha256'],'output_requirement_ids':expected,
             'output_sha256':source_hash(output),'model_request_id':response.get('model_request_id'),
             'model_binding_sha256':source_hash(response['content'])},correlation_id=task_id)
    return {**response,'content':output}


def settle(port, connection, task_id, output):
    """Deterministic evidence updates inside original outcome transaction only."""
    result = evaluate(port, connection, task_id, output)
    if not result['applicable'] or not result.get('review'):
        return result
    if not connection.in_transaction:
        raise ContractMismatch('requirement settlement needs original completion transaction')
    review = result['review']; actor = port.adapter._operation_context_for_task(task_id).principal.principal_id
    for identity, found in result['matched'].items():
        observation = ToolObservation(observation_id='native-tool-event:'+found['event_id'],
            intent_id=found['fact']['call_id'], attempt_id=found['fact']['attempt_id'], outcome=EffectOutcome.APPLIED,
            output_refs=(), evidence_refs=tuple(found['fact'].get('evidence_refs') or ()),
            usage={}, error=None, receipt_hash=canonical_hash(found['fact']))
        port.adapter.apply_observation(review['graph_id'], review['graph_version'], identity, observation, connection=connection)
    for identity in result['outputs']:
        event_id = port.store._append_event(connection, f'chain:{task_id}', 'agent_runtime.requirement_output_verified', actor,
            {'task_id': task_id, 'owner_scope': port.adapter.owner_scope, 'goal_revision': review['goal_revision'],
             'graph_id': review['graph_id'], 'requirement_id': identity, 'output_sha256': result['output_sha256'],
             'source_sha256': review['source_sha256']}, correlation_id=task_id)
        observation = ToolObservation(observation_id='native-requirement-output:'+event_id,
            intent_id=identity, attempt_id=event_id, outcome=EffectOutcome.APPLIED,
            output_refs=(), evidence_refs=(), usage={}, error=None, receipt_hash=result['output_sha256'])
        port.adapter.apply_observation(review['graph_id'], review['graph_version'], identity, observation, connection=connection)
    return result


def verify_graph(port, connection, *, task_id, graph_id, graph_version, goal_revision, output=None):
    state = snapshot(port, connection, task_id)
    if state is None or state['review'] is None or state['review']['graph_id'] != graph_id:
        return None
    review = state['review']
    if review['graph_version'] != graph_version or review['goal_revision'] != goal_revision:
        return False
    # Output nodes are checked against the actual completion candidate by
    # settle/evaluate in NativeTaskOutcomePort, not by a free-standing graph read.
    checked = evaluate(port, connection, task_id, output)
    nodes = connection.execute('SELECT * FROM agent_work_nodes WHERE deployment_id=? AND owner_scope=? '
        'AND graph_id=? AND graph_version=?', (port.adapter.deployment_id, port.adapter.owner_scope, graph_id, graph_version)).fetchall()
    if len(nodes) != len(review['requirements']) or any(n['state'] != 'SUCCEEDED' for n in nodes):
        return False
    by_id = {r['id']: r for r in review['requirements']}
    for node in nodes:
        requirement = by_id.get(node['node_id'])
        if requirement is None or requirement['predicate']['kind'] == 'unverified':
            return False
        if requirement['predicate']['kind'] == 'tool_observation':
            found = checked['matched'].get(node['node_id'])
            if found is None or node['result_ref'] != 'native-tool-event:'+found['event_id']:
                return False
        else:
            reference = str(node['result_ref'] or '')
            if not reference.startswith('native-requirement-output:'):
                return False
            row = connection.execute("SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
                "AND event_type='agent_runtime.requirement_output_verified'", (reference.split(':', 1)[1], task_id)).fetchone()
            if row is None:
                return False
            witness = json.loads(row[0])
            if (witness['source_sha256'] != review['source_sha256'] or witness['goal_revision'] != goal_revision
                    or witness['requirement_id'] != node['node_id'] or witness['owner_scope'] != port.adapter.owner_scope):
                return False
    return True
