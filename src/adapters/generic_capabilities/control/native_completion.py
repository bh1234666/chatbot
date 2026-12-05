"""Read and revalidate original native completion witnesses; never publish proof."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime
import json

from src.domain.agent_runtime import CompletionProof, canonical_hash
from src.domain.agent_runtime.errors import ContractMismatch
from src.domain.generic_capabilities.control.model import (
    CapabilityCompletionEvidenceMap, ControlContractError,
)
from src.adapters.sqlite.v5_runtime.native_outcomes import resolve_native_outcome_ref
from .native_inventory import NativeCancellationInventory


class NativeCompletionOwner:
    def __init__(self, runtime, principal, cancellations):
        self.runtime, self.store = runtime, runtime.store
        self.principal, self.cancellations = principal, cancellations
        self.inventory = NativeCancellationInventory(runtime, principal)

    def _current(self, tx, task_id, fence):
        fence.assert_exact(self.cancellations._watermark(tx, task_id))
        if fence.task_id != task_id:
            raise ControlContractError('completion task fence differs')

    def _proof(self, tx, task_id, fence):
        self._current(tx, task_id, fence)
        task = tx.execute('SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?',
            (self.store.deployment_id, self.principal.owner_scope, task_id)).fetchone()
        if not task or not task['completion_proof_ref']:
            return None
        row = tx.execute('SELECT * FROM agent_completion_proofs WHERE deployment_id=? AND owner_scope=? '
            'AND task_id=? AND proof_id=?', (self.store.deployment_id, self.principal.owner_scope,
            task_id, task['completion_proof_ref'])).fetchone()
        if row is None:
            return None
        values = json.loads(row['proof_json'])
        for name in ('criterion_evaluation_refs', 'settled_node_refs', 'effect_receipt_refs', 'resource_closure_refs'):
            values[name] = tuple(values[name])
        values['created_at'] = datetime.fromisoformat(values['created_at'].replace('Z', '+00:00'))
        proof = CompletionProof(**values)  # Original domain verifies the full preimage.
        if (proof.proof_hash != row['proof_hash'] or proof.proof_id != task['completion_proof_ref']
                or proof.task_id != task_id or proof.goal_id != task['goal_id']
                or proof.goal_revision != (task['goal_revision'] or 0)):
            return None
        references = (*proof.criterion_evaluation_refs, *proof.settled_node_refs,
            *proof.effect_receipt_refs, *proof.resource_closure_refs, proof.output_validation_ref,
            proof.authority_snapshot_ref, proof.budget_snapshot_ref)
        resolved = {ref: resolve_native_outcome_ref(tx, ref, deployment_id=self.store.deployment_id,
            owner_scope=self.principal.owner_scope, task_id=task_id) for ref in references}
        if any(value is None for value in resolved.values()):
            return None
        event_ids = {ref.removeprefix('native-outcome:').partition('#')[0] for ref in references}
        if len(event_ids) != 1:
            return None
        witness_row = tx.execute("SELECT payload_json FROM domain_events WHERE event_id=? "
            "AND event_type='agent_runtime.native_completion_evidence' AND correlation_id=?",
            (next(iter(event_ids)), task_id)).fetchone()
        witness = json.loads(witness_row['payload_json'])
        if (witness['activation_epoch'] != fence.activation_epoch or witness['goal_revision'] != task['goal_revision']
                or witness['task_id'] != task_id or witness['owner_scope'] != self.principal.owner_scope):
            return None
        operation = tx.execute('SELECT status,result_json FROM operations WHERE handle_id=? AND owner_scope=?',
            (task_id, self.principal.owner_scope)).fetchone()
        checkpoint = tx.execute('SELECT activation_epoch,checkpoint_json FROM runtime_checkpoints '
            'WHERE handle_id=? AND owner_scope=?', (task_id, self.principal.owner_scope)).fetchone()
        if operation is None or operation['status'] != 'completed' or checkpoint is None:
            return None
        if checkpoint['activation_epoch'] != fence.activation_epoch:
            return None
        result = json.loads(operation['result_json'] or '{}')
        completed_tools = json.loads(checkpoint['checkpoint_json'])['completed_tools']
        output = result.get('output')
        if not isinstance(output, str):
            return None
        evaluation = self.store.evaluate_completion(task_id, output, completed_tools, proof_connection=tx)
        validation = resolved[proof.output_validation_ref]
        if (evaluation.get('completed') is not True or evaluation['facts'].get('durable_tool_integrity') is not True
                or validation['output_hash'] != evaluation['output_hash']
                or validation['contract_revision'] != evaluation['contract_revision']
                or canonical_hash(validation['native_proof']) != canonical_hash(evaluation['facts']['completion_proof'])
                or canonical_hash(witness['criteria']['native_results']) != canonical_hash(evaluation['criteria'])):
            return None
        admission = tx.execute("SELECT event_id,payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type IN ('agent_runtime.task_admitted','agent_runtime.execution_contract_revised') "
            'ORDER BY stream_seq DESC LIMIT 1', (task_id,)).fetchone()
        if admission is None or admission['event_id'] != witness['admission_event_ref']:
            return None
        declared = json.loads(admission['payload_json']).get('execution_contract')
        authority = resolved[proof.authority_snapshot_ref]
        actor = tx.execute('SELECT status,capabilities_json FROM principals WHERE principal_id=? AND owner_scope=?',
            (authority['principal_id'], self.principal.owner_scope)).fetchone()
        if (not actor or actor['status'] != 'ACTIVE' or authority['owner_scope'] != self.principal.owner_scope
                or authority['capabilities_hash'] != canonical_hash(json.loads(actor['capabilities_json']))
                or authority['execution_contract_hash'] != canonical_hash(declared)):
            return None
        resolver = getattr(self.store, 'native_outcome_resolver', None)
        owner = resolver(self.principal.owner_scope, task_id) if callable(resolver) else None
        if owner is None or owner.graph_evidence is None:
            return None
        graph_rows = tx.execute('SELECT g.* FROM agent_work_graphs g WHERE deployment_id=? AND owner_scope=? '
            'AND task_id=? AND goal_revision=? AND version=(SELECT MAX(v.version) FROM agent_work_graphs v '
            'WHERE v.deployment_id=g.deployment_id AND v.owner_scope=g.owner_scope AND v.graph_id=g.graph_id) '
            'ORDER BY graph_id', (self.store.deployment_id, self.principal.owner_scope, task_id,
            task['goal_revision'])).fetchall()
        if {(r['graph_id'], r['version']) for r in graph_rows} != {
                (g['graph_id'], g['version']) for g in witness['graph']['graphs']}:
            return None
        for graph in graph_rows:
            if not owner.graph_evidence.verify_settled(tx, deployment_id=self.store.deployment_id,
                    owner_scope=self.principal.owner_scope, task_id=task_id,
                    goal_revision=task['goal_revision'], graph_id=graph['graph_id'],
                    graph_version=graph['version'], activation_epoch=fence.activation_epoch):
                return None
        verified_tools = [item for item in completed_tools if item.get('tool_id') != 'conversation.progress_intent'
            and int(item.get('contract_revision', 1)) == int(evaluation['contract_revision'])
            and item.get('status') == 'ok' and owner.graph_evidence.durable_fact(tx, task_id,
                self.principal.owner_scope, item)]
        effects = [{'tool_id': item.get('tool_id'), 'attempt_id': item.get('attempt_id'),
            'status': item.get('status'), 'receipt_hash': canonical_hash(item['receipts'])}
            for item in verified_tools if item.get('tool_id') != 'agent.delegate' and item.get('receipts')]
        if canonical_hash(effects) != canonical_hash(witness['effects']):
            return None
        budget = resolved[proof.budget_snapshot_ref]
        usage = tx.execute('SELECT model_turns,tool_calls,helpers,cost_units,revision FROM agent_runtime_budget_usage '
            'WHERE deployment_id=? AND owner_scope=? AND task_id=?',
            (self.store.deployment_id, self.principal.owner_scope, task_id)).fetchone()
        if (usage is None or dict(usage) != budget['consumed']
                or json.loads(task['budget_json'])['budget'] != budget['limits']):
            return None
        if task['goal_id']:
            goal = tx.execute('SELECT current_revision,state FROM persistent_goals WHERE deployment_id=? '
                'AND owner_scope=? AND goal_id=?',
                (self.store.deployment_id, self.principal.owner_scope, task['goal_id'])).fetchone()
            if not goal or goal['current_revision'] != task['goal_revision'] or goal['state'] != 'COMPLETED':
                return None
        handles, _ = self.inventory.handles(tx, task_id)
        resource_witness = witness['resource_closure']
        if set(resource_witness['operation_ids']) != handles:
            return None
        leases = self._leases(tx, handles)
        if (any(row['status'] == 'ACTIVE' for row in leases)
                or canonical_hash(sorted([dict(row) for row in leases], key=lambda row: row['lease_id'])) !=
                   canonical_hash(sorted(resource_witness['leases'], key=lambda row: row['lease_id']))):
            return None
        return {'proof': proof, 'witness': witness, 'evaluation': evaluation, 'task': task}

    def _leases(self, tx, handles):
        handles = sorted(handles)
        slots = ','.join('?' for _ in handles)
        return tx.execute('SELECT l.lease_id,l.status,l.fencing_token,g.grant_id '
            'FROM resource_leases l JOIN resource_grants g ON g.grant_id=l.grant_id AND g.owner_scope=l.owner_scope '
            'WHERE l.owner_scope=? AND g.owner_scope=? AND '
            f"(json_extract(g.selector_json,'$.task_id') IN ({slots}) OR "
            f"json_extract(g.selector_json,'$.handle_id') IN ({slots}) OR "
            f'l.lease_id IN (SELECT lease_id FROM tool_executions WHERE owner_scope=? AND handle_id IN ({slots})) OR '
            f'l.lease_id IN (SELECT lease_id FROM process_authorization_requests WHERE owner_scope=? AND handle_id IN ({slots})))',
            (self.principal.owner_scope, self.principal.owner_scope, *handles, *handles,
             self.principal.owner_scope, *handles, self.principal.owner_scope, *handles)).fetchall()

    def _effects(self, tx, task_id, fence):
        self._current(tx, task_id, fence)
        handles, _ = self.inventory.handles(tx, task_id)
        outcomes = {}
        for handle in handles:
            actions = self.store.uncertainty_response_facts(handle, self.principal.owner_scope,
                connection=tx)['actions_with_evidence']
            for action in actions['confirmed_completed_actions']:
                outcomes[action['evidence_ref']] = 'APPLIED'
            for action in actions['unknown_actions']:
                outcomes[action['evidence_ref']] = 'UNKNOWN'
            for row in tx.execute('SELECT execution_id,status,receipt_json FROM tool_executions '
                    'WHERE owner_scope=? AND handle_id=?', (self.principal.owner_scope, handle)):
                ref = 'execution:' + row['execution_id']
                # A failed process with a committed execution receipt still ran;
                # failed task semantics must not erase that applied effect.
                receipt = json.loads(row['receipt_json'] or '{}')
                outcomes[ref] = 'APPLIED' if row['status'] == 'COMPLETED' and receipt.get('receipts') else 'UNKNOWN'
            # Include workspace intents that have not yet earned a validated
            # completed receipt; absence from the renderer is not closure.
            from backend.domain import digest
            for row in tx.execute('SELECT idempotency_key FROM workspace_write_intents WHERE owner_scope=? '
                    'AND handle_id=?', (self.principal.owner_scope, handle)):
                outcomes.setdefault('workspace-effect:' + digest(row['idempotency_key']), 'UNKNOWN')
            for event_id, attempts in self.inventory.provider_attempts(tx, handle):
                if not attempts:
                    outcomes['event:' + event_id] = 'UNKNOWN'
                for attempt in attempts:
                    ref = 'external:' + attempt['attempt_id']
                    receipt = json.loads(attempt['receipt_json'] or '{}')
                    error = json.loads(attempt['error_json'] or '{}')
                    if (attempt['status'] == 'COMPLETED' and receipt.get('attempt_id') == attempt['attempt_id']
                            and receipt.get('endpoint_id') == attempt['endpoint_id'] and receipt.get('status') == 'ok'):
                        outcomes[ref] = 'APPLIED'
                    elif attempt['status'] == 'FAILED' and error.get('confirmed') is True:
                        outcomes[ref] = 'CONFIRMED_NOT_APPLIED'
                    else:
                        outcomes[ref] = 'UNKNOWN'
        return tuple(sorted(outcomes.items()))

    def current_effect_outcomes(self, *, task_id, fence):
        with closing(self.store.connect()) as tx:
            tx.execute('BEGIN')
            return self._effects(tx, task_id, fence)

    def current_evidence_refs(self, *, task_id, owner_scope, fence):
        if owner_scope != self.principal.owner_scope:
            raise ControlContractError('completion evidence scope differs')
        proof = self.read_current_proof(task_id=task_id, fence=fence)
        return () if proof is None else tuple(sorted((*proof.criterion_evaluation_refs, *proof.settled_node_refs)))

    def current_validated_output_refs(self, *, task_id, owner_scope, fence):
        if owner_scope != self.principal.owner_scope:
            raise ControlContractError('completion output scope differs')
        proof = self.read_current_proof(task_id=task_id, fence=fence)
        return () if proof is None else (proof.output_validation_ref,)

    def read_evidence_map(self, *, task_id, fence):
        with closing(self.store.connect()) as tx:
            tx.execute('BEGIN')
            snapshot = self._validated_snapshot(tx, task_id, fence)
            effects = self._effects(tx, task_id, fence)
            handles, _ = self.inventory.handles(tx, task_id)
            active_leases = tuple('lease:' + row['lease_id'] for row in self._leases(tx, handles)
                                 if row['status'] == 'ACTIVE')
        # In-memory original process/provider handles cannot be inferred from
        # durable rows. Read the actual owner and reject a concurrent task fence.
        resources = self.runtime.dispatcher.handle_resource_state(self.principal, task_id)
        self._current_fence(task_id, fence)
        proof = snapshot['proof'] if snapshot is not None else None
        open_refs = set(active_leases)
        if not resources['quiescent']:
            open_refs.add('operation:' + task_id)
        evidence = CapabilityCompletionEvidenceMap(task_id, self.principal.owner_scope, fence,
            tuple(sorted((*proof.criterion_evaluation_refs, *proof.settled_node_refs))) if proof else (),
            tuple(ref for ref, status in effects if status != 'UNKNOWN'),
            tuple(ref for ref, status in effects if status == 'UNKNOWN'),
            proof.resource_closure_refs if proof and not open_refs else (), tuple(sorted(open_refs)),
            (proof.output_validation_ref,) if proof else (), (), (), None, None, None)
        if proof is not None:
            evidence = replace(evidence, completion_proof_ref=proof.proof_id,
                completion_proof_hash=proof.proof_hash, proof_binding_hash=evidence.binding_hash)
        return evidence

    def _current_fence(self, task_id, fence):
        with closing(self.store.connect()) as tx:
            self._current(tx, task_id, fence)

    def validate_completion_proof(self, evidence, fence):
        try:
            if evidence.owner_scope != self.principal.owner_scope or evidence.fence != fence:
                return False
            current = self.read_evidence_map(task_id=evidence.task_id, fence=fence)
            return (current == evidence and current.completion_proof_ref is not None
                and not current.unknown_effect_refs and not current.open_resource_refs
                and current.proof_binding_hash == current.binding_hash)
        except (ControlContractError, ContractMismatch, KeyError, TypeError, ValueError):
            return False

    def read_current_proof(self, *, task_id, fence):
        """A validated original proof, or None; no read path creates evidence."""
        with closing(self.store.connect()) as tx:
            tx.execute('BEGIN')
            snapshot = self._validated_snapshot(tx, task_id, fence)
            return None if snapshot is None else snapshot['proof']

    def _validated_snapshot(self, tx, task_id, fence):
        try:
            return self._proof(tx, task_id, fence)
        except ControlContractError:
            raise
        except (ContractMismatch, KeyError, TypeError, ValueError):
            return None
