"""Authenticate completed control calls without claiming their child work succeeded.

Control-call settlement and evidence of successful delegated work are distinct.
This module never mutates a graph, helper, task or receipt.
"""
import json

from .native_tool_evidence import verified_tool_exchange


def settled_control_call(connection, handle_id, owner_scope, fact):
    if (fact.get('tool_id') not in {'agent.delegate', 'continuation.resume'}
            or fact.get('status') != 'ok' or fact.get('execution_id')
            or fact.get('side_effect_state') != 'NOT_DISPATCHED'
            or fact.get('receipts')):
        return False
    exchange = verified_tool_exchange(connection, handle_id, owner_scope, fact)
    if exchange is None:
        return False
    try:
        arguments = json.loads(exchange['call']['function']['arguments'])
    except (KeyError, TypeError, ValueError):
        return False
    content = exchange['result'].get('content')
    if not isinstance(arguments, dict) or not isinstance(content, dict):
        return False
    chain_id = content.get('chain_id')
    chain = connection.execute('SELECT owner_scope FROM continuation_chains WHERE chain_id=?',
                               (chain_id,)).fetchone()
    if chain is None or chain['owner_scope'] != owner_scope:
        return False
    if fact['tool_id'] == 'continuation.resume':
        # Only view is a read. Mutating commands retain their original owner
        # validation; a saved response is not proof of their requested effects.
        return (arguments.get('action') == 'view'
                and arguments.get('chain_id') == chain_id
                and (chain_id == handle_id or connection.execute(
                    'SELECT 1 FROM helpers WHERE parent_operation_id=? AND owner_scope=? '
                    'AND parent_chain_id=?', (handle_id, owner_scope, chain_id)).fetchone() is not None))

    created, handoffs = content.get('helpers'), content.get('helper_results')
    branches = arguments.get('branches')
    if (not isinstance(created, list) or not created or not isinstance(handoffs, list)
            or not isinstance(branches, list) or len(created) != len(branches)
            or len(handoffs) != len(created)
            or any(not isinstance(item, dict) for item in created + handoffs)):
        return False
    ids = [item.get('helper_id') for item in created]
    if (not all(isinstance(item, str) and item for item in ids)
            or not all(isinstance(item.get('helper_id'), str) for item in handoffs)
            or len(set(ids)) != len(ids)
            or set(ids) != {item.get('helper_id') for item in handoffs}):
        return False
    observation = connection.execute(
        "SELECT payload_json FROM domain_events WHERE correlation_id=? "
        "AND event_type='tool.helper_observation_committed' "
        "AND json_extract(payload_json,'$.attempt_id')=? "
        "AND json_extract(payload_json,'$.call_id')=?",
        (handle_id, fact['attempt_id'], fact['call_id'])).fetchall()
    if len(observation) != 1:
        return False
    saved = json.loads(observation[0]['payload_json'])
    if (saved.get('owner_scope') != owner_scope
            or saved.get('contract_revision') != fact.get('contract_revision')
            or saved.get('tool_id') != 'agent.delegate' or saved.get('status') != 'ok'
            or saved.get('helper_results') != handoffs):
        return False
    settled = {'SUCCEEDED', 'FAILED', 'PARTIAL', 'WAITING', 'RECOVERABLE', 'CANCELED'}
    for view in created:
        helper = connection.execute('SELECT * FROM helpers WHERE helper_id=? AND owner_scope=? '
            'AND parent_operation_id=?', (view['helper_id'], owner_scope, handle_id)).fetchone()
        result = next(item for item in handoffs if item['helper_id'] == view['helper_id'])
        if (helper is None or helper['status'] not in settled or result.get('status') not in settled
                or helper['parent_chain_id'] != chain_id
                or helper['parent_node_id'] != view.get('parent_node_id')
                or json.loads(helper['contract_slice_json']) != view.get('contract_slice')):
            return False
        original = connection.execute('SELECT status FROM helper_activations WHERE helper_id=? '
            'AND activation_id=?', (view['helper_id'], result.get('current_activation_id'))).fetchone()
        if original is None or original['status'] == 'RUNNING':
            return False
        # A known waiting method is not successful work. It may be replaced by
        # independent task evidence, but a live/uncertain child cannot disappear
        # behind an old admission snapshot.
        child_ids = connection.execute('SELECT activation_id,status FROM helper_activations '
            'WHERE helper_id=?', (view['helper_id'],)).fetchall()
        for activation in child_ids:
            if activation['status'] == 'RUNNING':
                return False
            child_ids = ('helper-operation-'+view['helper_id']+'-'+activation['activation_id'],
                         'helper-operation-'+view['helper_id'])
            for child in connection.execute('SELECT status FROM operations WHERE handle_id IN (?,?) '
                    'AND owner_scope=? AND kind=\'helper\'', (*child_ids, owner_scope)):
                if child['status'] in {'accepted', 'queued', 'running', 'unknown'}:
                    return False
    return True
