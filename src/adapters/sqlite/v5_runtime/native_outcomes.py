"""Typed task outcomes published inside the existing native completion transaction.

This adapter never schedules work, dispatches effects, commits a transaction or
writes a second operation terminal state. Its witnesses are native owner facts.
"""
from __future__ import annotations

import json
import hashlib
from datetime import datetime, timezone
from typing import Any

from src.domain.agent_runtime import Budget, BudgetUsage, CompletionProof, canonical_hash
from src.domain.agent_runtime.errors import ContractMismatch
from ._base import dumps


class NativeTaskOutcomePort:
    def __init__(self, store, deployment_id: str, graph_evidence=None, goal_owner=None):
        self.store = store
        self.deployment_id = deployment_id
        self.graph_evidence = graph_evidence
        self.goal_owner = goal_owner

    def _admitted_contract(self, connection, handle_id, owner_scope):
        task = connection.execute(
            'SELECT t.*,b.mode FROM agent_tasks t JOIN agent_task_execution_bindings b '
            'ON b.deployment_id=t.deployment_id AND b.owner_scope=t.owner_scope AND b.task_id=t.task_id '
            "WHERE t.deployment_id=? AND t.owner_scope=? AND t.task_id=? AND b.execution_owner='native'",
            (self.deployment_id, owner_scope, handle_id)).fetchone()
        if task is None or task['mode'] == 'DIRECT':
            return task, None, None
        admission = connection.execute(
            "SELECT event_id,payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type IN ('agent_runtime.task_admitted','agent_runtime.execution_contract_revised') "
            'ORDER BY stream_seq DESC LIMIT 1',
            (handle_id,)).fetchone()
        declared = json.loads(admission['payload_json']).get('execution_contract') if admission else None
        return task, admission, declared

    def context_contract(self, connection, handle_id, owner_scope):
        """Read the same admitted contract used at publication; no completion claim."""
        task, admission, declared = self._admitted_contract(connection, handle_id, owner_scope)
        if task is None or task['mode'] == 'DIRECT':
            return None
        return {'task_id': handle_id, 'event_id': admission['event_id'] if admission else None,
                'execution_contract': declared,
                'meaning': 'Only blocking criteria in this admitted execution contract require completion evidence. '
                    'Nonblocking criteria are guidance for the primary model. Mode alone creates no obligation '
                    'to call a tool; explicit requested effects still require their original success evidence.'}

    def publish(self, connection, *, handle_id: str, owner_scope: str,
                actor_id: str, activation_epoch: int, output: str,
                completed_tools: list[dict[str, Any]], result: dict[str, Any],
                evaluation: dict[str, Any]) -> dict[str, Any] | None:
        return self._outcome(connection, handle_id=handle_id, owner_scope=owner_scope,
            actor_id=actor_id, activation_epoch=activation_epoch, output=output,
            completed_tools=completed_tools, result=result, evaluation=evaluation)

    def preview(self, connection, *, handle_id: str, owner_scope: str,
                actor_id: str, activation_epoch: int, output: str,
                completed_tools: list[dict[str, Any]], result: dict[str, Any],
                evaluation: dict[str, Any]) -> dict[str, Any] | None:
        """Read the publish verdict in the caller transaction, without producing proof."""
        return self._outcome(connection, handle_id=handle_id, owner_scope=owner_scope,
            actor_id=actor_id, activation_epoch=activation_epoch, output=output,
            completed_tools=completed_tools, result=result, evaluation=evaluation, _preview=True)

    def _outcome(self, connection, *, handle_id: str, owner_scope: str,
                actor_id: str, activation_epoch: int, output: str,
                completed_tools: list[dict[str, Any]], result: dict[str, Any],
                evaluation: dict[str, Any], _preview: bool = False) -> dict[str, Any] | None:
        if not connection.in_transaction:
            raise ContractMismatch('native outcome publication needs the original owner transaction')
        task, admission, declared = self._admitted_contract(connection, handle_id, owner_scope)
        if task is None or task['mode'] == 'DIRECT':
            return None
        if task['mode'] not in {'TASK', 'GOAL', 'AUTO'}:
            raise ContractMismatch('native task outcome mode is undeclared')
        if int(task['activation_epoch']) != activation_epoch:
            raise ContractMismatch('native outcome activation is stale')

        if not isinstance(declared, dict):
            return self._pending('durable_execution_contract_missing')
        if declared.get('effective_mode') == 'DIRECT':
            return None
        if (declared.get('effective_mode') != task['mode']
                or declared.get('goal_id') != task['goal_id']
                or declared.get('goal_revision') != task['goal_revision']):
            return self._pending('execution_contract_revision_differs')
        selection = evaluation.get('selected_artifact_refs')
        verified = self.store.evaluate_completion(
            handle_id, output, completed_tools, proof_connection=connection,
            selected_artifact_refs=selection)
        if selection is not None:
            # The commit owner records explicit empty selections as well as
            # nonempty manifests. Revalidate that same semantic input before
            # comparing the complete snapshot; never drop the field or weaken
            # the equality check to make an inconsistent proof pass.
            verified['selected_artifact_refs'] = list(selection)
        if canonical_hash(verified) != canonical_hash(evaluation):
            raise ContractMismatch('native evaluation differs from the current owner snapshot')
        # The native owner already performs receipt validation in this exact
        # publication snapshot. Do not substitute model judgment or ref presence.
        if evaluation.get('completed') is not True:
            return self._pending('native_completion_criteria_unsatisfied')
        facts = evaluation.get('facts') or {}
        native_proof = facts.get('completion_proof') or {}
        if (native_proof.get('task_id') != handle_id or native_proof.get('owner_scope') != owner_scope
                or native_proof.get('output_hash') != evaluation.get('output_hash')
                or native_proof.get('contract_revision') != evaluation.get('contract_revision')
                or evaluation.get('output_hash') != hashlib.sha256(output.encode('utf-8')).hexdigest()):
            raise ContractMismatch('native completion witness binding differs')
        reasons = []
        if task['mode'] == 'GOAL' and (self.goal_owner is None
                or self.goal_owner.owner_scope != owner_scope
                or self.goal_owner.deployment_id != self.deployment_id):
            reasons.append('original_goal_owner_unbound')
        if task['mode'] == 'GOAL':
            current_goal = connection.execute(
                'SELECT current_revision,state FROM persistent_goals WHERE deployment_id=? '
                'AND owner_scope=? AND goal_id=?',
                (self.deployment_id, owner_scope, task['goal_id'])).fetchone()
            if (current_goal is None or current_goal['current_revision'] != task['goal_revision']
                    or current_goal['state'] != 'ACTIVE'):
                reasons.append('current_goal_not_active_or_revision_differs')
        if facts.get('durable_tool_integrity') is not True:
            reasons.append('native_tool_receipts_not_verified')
        tools = [item for item in completed_tools
                 if item.get('tool_id') != 'conversation.progress_intent'
                 and int(item.get('contract_revision', 1)) == int(evaluation['contract_revision'])]
        verified_tools = [item for item in tools if item.get('status') == 'ok'
            and self.graph_evidence is not None
            and self.graph_evidence.durable_fact(connection, handle_id, owner_scope, item)]
        supported = {
            'tool_or_helper': bool(verified_tools),
            'output': bool(facts.get('non_empty_output')),
            'interpretation': bool(facts.get('non_empty_output')),
            'artifact': bool(facts.get('downloadable_artifact_committed')),
            'workspace_change': bool(facts.get('project_changed')),
        }
        criteria = declared.get('criteria') or []
        if not criteria:
            reasons.append('declared_criteria_missing')
        for criterion in criteria:
            if (criterion.get('evaluator_id') != 'sqlite-evidence-v1'
                    or criterion.get('predicate_version') != '1'
                    or criterion.get('goal_revision') != task['goal_revision']):
                reasons.append('criterion_contract_unsupported:' + str(criterion.get('criterion_id')))
                continue
            kinds = criterion.get('required_evidence_kinds') or []
            if criterion.get('blocking') is not False and (
                    not kinds or not all(supported.get(kind, False) for kind in kinds)):
                reasons.append('criterion_evidence_unsatisfied:' + str(criterion.get('criterion_id')))
        if declared.get('human_acceptance_required'):
            reasons.append('human_acceptance_receipt_not_bound')
        # Traverse only original helper/activation records and real child
        # operations. Old activations are included because their leases can
        # outlive an interrupted parent; no generated handoff supplies IDs.
        operations = connection.execute(
            "WITH RECURSIVE owned(handle_id) AS (SELECT ? UNION SELECT o.handle_id "
            'FROM owned p JOIN helpers h ON h.parent_operation_id=p.handle_id AND h.owner_scope=? '
            'JOIN helper_activations a ON a.helper_id=h.helper_id '
            "JOIN operations o ON o.owner_scope=h.owner_scope AND o.kind='helper' "
            "AND o.handle_id IN ('helper-operation-'||h.helper_id||'-'||a.activation_id,"
            "'helper-operation-'||h.helper_id)) SELECT handle_id FROM owned ORDER BY handle_id",
            (handle_id, owner_scope)).fetchall()
        operation_ids = [row['handle_id'] for row in operations]
        placeholders = ','.join('?' for _ in operation_ids)
        leases = connection.execute(
            'SELECT l.lease_id,l.status,l.fencing_token,g.grant_id,g.selector_json '
            'FROM resource_leases l JOIN resource_grants g ON g.grant_id=l.grant_id AND g.owner_scope=l.owner_scope '
            'WHERE l.owner_scope=? AND g.owner_scope=? AND '
            f"(json_extract(g.selector_json,'$.task_id') IN ({placeholders}) "
            f"OR json_extract(g.selector_json,'$.handle_id') IN ({placeholders}) "
            f'OR l.lease_id IN (SELECT lease_id FROM tool_executions WHERE owner_scope=? AND handle_id IN ({placeholders})) '
            f'OR l.lease_id IN (SELECT lease_id FROM process_authorization_requests WHERE owner_scope=? AND handle_id IN ({placeholders})))',
            (owner_scope, owner_scope, *operation_ids, *operation_ids, owner_scope, *operation_ids,
             owner_scope, *operation_ids)).fetchall()
        if any(row['status'] == 'ACTIVE' for row in leases):
            reasons.append('task_resource_lease_still_active')
        graph = None
        nodes = []
        graph_snapshots = []
        settlement_diagnostics = []
        existing_graph = connection.execute(
            'SELECT graph_id FROM agent_work_graphs WHERE deployment_id=? AND owner_scope=? '
            'AND task_id=? AND goal_revision=? LIMIT 1',
            (self.deployment_id, owner_scope, handle_id, task['goal_revision'])).fetchone()
        if existing_graph is not None and not task['graph_id']:
            reasons.append('work_graph_task_projection_missing')
        if task['graph_id']:
            graph = connection.execute(
                'SELECT * FROM agent_work_graphs WHERE deployment_id=? AND owner_scope=? '
                'AND task_id=? AND graph_id=? ORDER BY version DESC LIMIT 1',
                (self.deployment_id, owner_scope, handle_id, task['graph_id'])).fetchone()
            if graph is None or int(graph['goal_revision']) != int(task['goal_revision']):
                reasons.append('work_graph_revision_differs')
            else:
                graphs = connection.execute(
                    'SELECT g.* FROM agent_work_graphs g WHERE deployment_id=? AND owner_scope=? '
                    'AND task_id=? AND goal_revision=? AND version=(SELECT MAX(v.version) '
                    'FROM agent_work_graphs v WHERE v.deployment_id=g.deployment_id '
                    'AND v.owner_scope=g.owner_scope AND v.graph_id=g.graph_id) ORDER BY graph_id',
                    (self.deployment_id, owner_scope, handle_id, task['goal_revision'])).fetchall()
                for planned in graphs:
                    planned_nodes = connection.execute(
                        'SELECT node_id,state,result_ref FROM agent_work_nodes WHERE deployment_id=? '
                        'AND owner_scope=? AND graph_id=? AND graph_version=? ORDER BY node_id',
                        (self.deployment_id, owner_scope, planned['graph_id'], planned['version'])).fetchall()
                    # Only the original graph owner can validate receipts or an
                    # evidenced supersession; status/ref presence is insufficient.
                    if self.graph_evidence is None:
                        reasons.append('work_graph_evidence_owner_unbound')
                    elif not self.graph_evidence.verify_settled(connection,
                            deployment_id=self.deployment_id, owner_scope=owner_scope,
                            task_id=handle_id, goal_revision=task['goal_revision'],
                            graph_id=planned['graph_id'], graph_version=planned['version'],
                            activation_epoch=activation_epoch):
                        reasons.append('work_graph_results_not_verified:' + planned['graph_id'])
                        diagnose = getattr(self.graph_evidence, 'settlement_diagnostics', None)
                        if callable(diagnose):
                            settlement_diagnostics.extend(diagnose(connection,
                                deployment_id=self.deployment_id, owner_scope=owner_scope,
                                task_id=handle_id, goal_revision=task['goal_revision'],
                                graph_id=planned['graph_id'], graph_version=planned['version'],
                                activation_epoch=activation_epoch))
                    graph_snapshots.append({'graph_id': planned['graph_id'],
                        'version': planned['version'], 'nodes': [dict(node) for node in planned_nodes]})
        if reasons:
            return {'state': 'PARTIAL', 'completion_proof_ref': None, 'reasons': reasons,
                    'settlement_diagnostics': settlement_diagnostics}
        actor = connection.execute(
            'SELECT status,capabilities_json FROM principals WHERE principal_id=? AND owner_scope=?',
            (actor_id, owner_scope)).fetchone()
        if actor is None or actor['status'] != 'ACTIVE':
            return self._pending('current_principal_authority_unavailable')
        usage = connection.execute(
            'SELECT model_turns,tool_calls,helpers,cost_units,revision FROM agent_runtime_budget_usage '
            'WHERE deployment_id=? AND owner_scope=? AND task_id=?',
            (self.deployment_id, owner_scope, handle_id)).fetchone()
        if usage is None:
            return self._pending('task_budget_usage_witness_missing')
        budget_envelope = json.loads(task['budget_json'])
        budget = Budget(**budget_envelope['budget']).retire_automatic_default(budget_envelope['task_kind'])
        consumed = BudgetUsage(**{name: usage[name] for name in BudgetUsage.__slots__})
        if not budget.contains(consumed):
            return self._pending('task_budget_ceiling_exceeded')
        if _preview:
            return {'state': 'READY', 'completion_proof_ref': None, 'reasons': []}
        graph_version = int(graph['version']) if graph is not None else 0
        proof_id = 'proof:' + canonical_hash({
            'deployment_id': self.deployment_id, 'owner_scope': owner_scope, 'task_id': handle_id,
            'activation_epoch': activation_epoch, 'goal_revision': task['goal_revision'],
            'graph_version': graph_version, 'native_proof': native_proof})[:32]
        prior = connection.execute(
            'SELECT proof_hash FROM agent_completion_proofs WHERE deployment_id=? AND owner_scope=? '
            'AND task_id=? AND proof_id=?',
            (self.deployment_id, owner_scope, handle_id, proof_id)).fetchone()
        if prior is not None:
            return {'state': 'COMPLETED', 'completion_proof_ref': proof_id,
                    'proof_hash': prior['proof_hash'], 'reasons': []}
        effects = [{'tool_id': item.get('tool_id'), 'attempt_id': item.get('attempt_id'),
                    'status': item.get('status'), 'receipt_hash': canonical_hash(item['receipts'])}
                   for item in verified_tools if item.get('tool_id') != 'agent.delegate' and item.get('receipts')]
        witness = {
            'schema_version': 1, 'deployment_id': self.deployment_id, 'owner_scope': owner_scope,
            'task_id': handle_id, 'goal_id': task['goal_id'], 'goal_revision': task['goal_revision'],
            'activation_epoch': activation_epoch, 'admission_event_ref': admission['event_id'],
            'criteria': {'declared': criteria, 'native_results': evaluation['criteria'],
                         'native_requirements_hash': native_proof['requirements_hash']},
            'effects': effects,
            'output_validation': {'contract_revision': evaluation['contract_revision'],
                                  'output_hash': evaluation['output_hash'], 'native_proof': native_proof},
            'resource_closure': {'active_task_lease_count': 0,
                'operation_ids': operation_ids,
                'leases': [{key: row[key] for key in ('lease_id', 'status', 'fencing_token', 'grant_id')}
                           for row in leases]},
            'authority': {'principal_id': actor_id, 'owner_scope': owner_scope,
                          'status': actor['status'],
                          'capabilities_hash': canonical_hash(json.loads(actor['capabilities_json'])),
                          'execution_contract_hash': canonical_hash(declared)},
            'budget': {'limits': {name: getattr(budget, name) for name in Budget.__slots__},
                'original_admission_limits': budget_envelope['budget'], 'consumed': dict(usage)},
            'graph': {'graph_id': task['graph_id'], 'version': graph_version,
                      'graphs': graph_snapshots},
        }
        event_id = self.store._append_event(connection, f'chain:{handle_id}',
            'agent_runtime.native_completion_evidence', actor_id, witness, correlation_id=handle_id)
        prefix = 'native-outcome:' + event_id + '#'
        created_at = datetime.now(timezone.utc)
        values = dict(proof_id=proof_id, scope='GOAL' if task['mode'] == 'GOAL' else 'TASK',
            goal_id=task['goal_id'], goal_revision=int(task['goal_revision']), task_id=handle_id,
            graph_version=graph_version, criterion_evaluation_refs=(prefix + 'criteria',),
            settled_node_refs=(prefix + 'graph',) if graph is not None else (),
            effect_receipt_refs=(prefix + 'effects',) if effects else (),
            resource_closure_refs=(prefix + 'resource_closure',),
            output_validation_ref=prefix + 'output_validation', delivery_ref=None,
            authority_snapshot_ref=prefix + 'authority', budget_snapshot_ref=prefix + 'budget',
            created_at=created_at)
        proof = CompletionProof(**values, proof_hash=canonical_hash(values))
        connection.execute('INSERT INTO agent_completion_proofs '
            '(deployment_id,owner_scope,proof_id,scope,goal_id,goal_revision,task_id,graph_version,'
            'proof_json,proof_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (self.deployment_id, owner_scope, proof.proof_id, proof.scope, proof.goal_id,
             proof.goal_revision, handle_id, graph_version, dumps(proof), proof.proof_hash,
             created_at.isoformat()))
        changed = connection.execute(
            'UPDATE agent_tasks SET completion_proof_ref=? WHERE deployment_id=? AND owner_scope=? '
            'AND task_id=? AND activation_epoch=?',
            (proof_id, self.deployment_id, owner_scope, handle_id, activation_epoch)).rowcount
        if changed != 1:
            raise ContractMismatch('native proof lost its task activation fence')
        if task['mode'] == 'GOAL':
            self.goal_owner.transition_goal(task['goal_id'], task['goal_revision'],
                                            'COMPLETED', connection=connection)
        return {'state': 'COMPLETED', 'completion_proof_ref': proof_id,
                'proof_hash': proof.proof_hash, 'reasons': []}

    @staticmethod
    def _pending(reason: str) -> dict[str, Any]:
        return {'state': 'PARTIAL', 'completion_proof_ref': None, 'reasons': [reason]}


def resolve_native_outcome_ref(connection, reference: str, *, deployment_id: str,
                               owner_scope: str, task_id: str) -> dict[str, Any] | list | None:
    """Resolve a specific committed witness without broad memory/receipt search."""
    if not isinstance(reference, str) or not reference.startswith('native-outcome:'):
        return None
    identity, separator, field = reference.removeprefix('native-outcome:').partition('#')
    if not separator or field not in {
            'criteria', 'effects', 'output_validation', 'resource_closure', 'authority', 'budget', 'graph'}:
        return None
    row = connection.execute(
        "SELECT payload_json FROM domain_events WHERE event_id=? AND correlation_id=? "
        "AND event_type='agent_runtime.native_completion_evidence'", (identity, task_id)).fetchone()
    if row is None:
        return None
    value = json.loads(row['payload_json'])
    if (value.get('deployment_id') != deployment_id or value.get('owner_scope') != owner_scope
            or value.get('task_id') != task_id):
        return None
    return value.get(field)
