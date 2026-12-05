"""Methods of the original Continuation owner for exact Runtime associations.

No scheduler, resource allocator, model caller, or replacement operation lives
here. Eligibility is stored on the original node binding, not another queue.
"""
import json
import hashlib

from .domain import DomainFault, new_id, utc_now, future
from . import runtime_ownership


class ContinuationRecoveryMethods:
    def abandon_runtime_reply(self, principal, handle_id, *, connection):
        """Settle original continuation associations after input-owner abandonment."""
        from .model_balance import is_abandoned
        if not connection.in_transaction or not is_abandoned(connection, handle_id):
            raise ValueError('Original abandonment transaction is required')
        binding = self._runtime_binding(connection, handle_id)
        if binding is None:
            return
        if binding['owner_scope'] != principal.owner_scope:
            raise DomainFault(403, 'OPERATION_SCOPE_MISMATCH', 'authorization', 'Continuation owner differs')
        now = utc_now()
        connection.execute("UPDATE continuation_nodes SET state='FAILED',version=version+1,result_json=?,updated_at=? "
            'WHERE node_id=? AND owner_scope=?', (json.dumps({'original_operation_id': handle_id,
                'original_operation_status': 'failed', 'reply_abandoned': True}), now, binding['node_id'], principal.owner_scope))
        connection.execute("UPDATE continuation_runtime_bindings SET status='TERMINAL',version=version+1,recovery_reason=?,updated_at=? "
            'WHERE node_id=?', ('MODEL_BALANCE_EXHAUSTED', now, binding['node_id']))
        connection.execute("UPDATE continuation_wakes SET status='CANCELED' WHERE node_id=? AND status='REGISTERED'",
            (binding['node_id'],))

    def _runtime_binding(self, connection, handle_id):
        return connection.execute('SELECT * FROM continuation_runtime_bindings WHERE deployment_id=? AND handle_id=?',
            (self.store.deployment_id,handle_id)).fetchone()

    def revoke_suspended_runtime(self, principal, handle_id, reason, *, connection):
        """Close the original quiescent message chain inside its input-owner transaction."""
        if not connection.in_transaction or not principal.is_operator:
            raise DomainFault(403, 'CONTINUATION_REVOCATION_DENIED', 'authorization', 'Original operator transaction is required')
        binding = self._runtime_binding(connection, handle_id)
        if binding is None:
            raise DomainFault(409, 'CONTINUATION_REVOCATION_UNBOUND', 'conflict', 'Original runtime binding is required')
        chain = self._chain(principal, binding['chain_id'], connection=connection)
        node = self._node(principal, binding['node_id'], connection=connection)
        contract = json.loads(chain['contract_json'])
        operation = connection.execute('SELECT kind,status FROM operations WHERE handle_id=? AND owner_scope=?',
            (handle_id, principal.owner_scope)).fetchone()
        ownership = runtime_ownership.read(self.store, connection, handle_id)
        if (operation is None or operation['kind'] != 'qq.inbound' or operation['status'] not in {'partial', 'waiting'}
                or binding['owner_scope'] != principal.owner_scope or binding['status'] != 'WAITING'
                or chain['status'] != 'ACTIVE' or node['state'] != 'WAITING'
                or node['chain_id'] != chain['chain_id'] or chain['root_node_id'] != node['node_id']
                or node['activation_epoch'] != binding['node_activation_epoch']
                or node['wake_id'] != binding['wake_id']
                or contract.get('source') != 'original_runtime_operation' or contract.get('operation_id') != handle_id
                or ownership is None or ownership['status'] != 'RELEASED'
                or ownership['owner_scope'] != binding['owner_scope']
                or ownership['execution_token'] != binding['execution_token']
                or ownership['activation_epoch'] != binding['runtime_activation_epoch']):
            raise DomainFault(409, 'CONTINUATION_REVOCATION_CONFLICT', 'conflict', 'Original suspended runtime chain changed')
        # A branched or shared chain requires its own task control, never this message action.
        if (connection.execute('SELECT 1 FROM continuation_nodes WHERE chain_id=? AND node_id<>? LIMIT 1',
                (chain['chain_id'], node['node_id'])).fetchone()
                or connection.execute('SELECT 1 FROM continuation_runtime_bindings WHERE chain_id=? AND node_id<>? LIMIT 1',
                (chain['chain_id'], node['node_id'])).fetchone()
                or connection.execute("SELECT 1 FROM runtime_execution_ownership WHERE handle_id=? AND status='ACTIVE'", (handle_id,)).fetchone()
                or connection.execute("SELECT 1 FROM tool_executions WHERE handle_id=? AND owner_scope=? AND status IN ('INTENT','DISPATCHED','LOST','UNKNOWN') LIMIT 1",
                (handle_id, principal.owner_scope)).fetchone()):
            raise DomainFault(409, 'CONTINUATION_REVOCATION_ACTIVE', 'conflict', 'Related work or unresolved tool effects require original owner review')
        wakes = connection.execute("SELECT * FROM continuation_wakes WHERE chain_id=? AND status='REGISTERED'", (chain['chain_id'],)).fetchall()
        if (not any(w['wake_id'] == binding['wake_id'] and w['registered_epoch'] == node['activation_epoch'] for w in wakes)
                or any(w['node_id'] != node['node_id'] or w['kind'] != 'execution_owner' for w in wakes)):
            raise DomainFault(409, 'CONTINUATION_REVOCATION_CONFLICT', 'conflict', 'Original registered execution wake changed')
        now = utc_now()
        connection.execute("UPDATE continuation_chains SET status='CANCELED',version=version+1,updated_at=? WHERE chain_id=?", (now, chain['chain_id']))
        connection.execute("UPDATE continuation_nodes SET state='CANCELED',version=version+1,updated_at=? WHERE node_id=?", (now, node['node_id']))
        connection.execute("UPDATE continuation_runtime_bindings SET status='TERMINAL',version=version+1,recovery_reason=?,updated_at=? WHERE node_id=?",
            ('message_revoked: ' + reason, now, node['node_id']))
        connection.execute("UPDATE continuation_wakes SET status='CANCELED' WHERE chain_id=? AND status='REGISTERED'", (chain['chain_id'],))
        receipt = {'chain_id': chain['chain_id'], 'node_id': node['node_id'], 'status': 'CANCELED',
            'binding_status': 'TERMINAL', 'canceled_wake_ids': [w['wake_id'] for w in wakes], 'reason': reason,
            'prior_recovery_reason': binding['recovery_reason'], 'original_work_completed': False}
        self.store._append_event(connection, 'chain:' + chain['chain_id'], 'chain.canceled', principal.principal_id,
            {'reason': reason, 'source': 'qq.message_revoked', 'operation_id': handle_id,
             'version': chain['version'] + 1, 'receipt': receipt}, correlation_id=handle_id)
        return receipt

    def bind_runtime_operation(self, principal, handle_id, claim):
        context=self.store.operation_execution_context(principal.owner_scope,handle_id)
        if (context is None or context.principal is None
                or context.principal.principal_id!=principal.principal_id
                or context.principal.principal_type!=principal.principal_type):
            raise DomainFault(403,'CONTINUATION_OPERATION_UNBOUND','authorization','Original admitted actor is required')
        with self.store.connect() as connection:
            existing=self._runtime_binding(connection,handle_id)
        if existing is None:
            # New random chain, produced only by actual Runtime admission. An
            # arbitrary public chain_id/contract.operation_id is never adopted.
            chain=self.create(principal,new_id('runtime-chain'),{'revision':1,
                'source':'original_runtime_operation','operation_id':handle_id})
            node_id,chain_id=chain['root_node_id'],chain['chain_id']
        else:
            node_id,chain_id=existing['node_id'],existing['chain_id']
        with self.store._write_lock,self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if not runtime_ownership.matches(self.store,connection,claim):
                raise DomainFault(409,'OPERATION_COMMIT_FENCE_STALE','concurrency','Runtime ownership changed before binding')
            node=connection.execute('SELECT * FROM continuation_nodes WHERE node_id=? AND owner_scope=?',
                (node_id,principal.owner_scope)).fetchone()
            prior=self._runtime_binding(connection,handle_id)
            if prior and (prior['principal_id']!=principal.principal_id or prior['owner_scope']!=principal.owner_scope):
                raise DomainFault(403,'CONTINUATION_BINDING_DENIED','authorization','Binding actor changed')
            if prior and prior['execution_token']==claim['execution_token'] and node['state']=='RUNNING':
                connection.rollback();return dict(prior)
            if node is None or node['state']!='READY':
                raise DomainFault(409,'CONTINUATION_NOT_READY','concurrency','Original node must be ready before new execution')
            now=utc_now()
            connection.execute("UPDATE continuation_nodes SET state='RUNNING',version=version+1,attempt=attempt+1,updated_at=? "
                "WHERE node_id=? AND owner_scope=? AND version=? AND state='READY'",(now,node_id,principal.owner_scope,node['version']))
            if prior is None:
                connection.execute('INSERT INTO continuation_runtime_bindings VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (node_id,chain_id,self.store.deployment_id,principal.owner_scope,handle_id,principal.principal_id,
                     principal.principal_type,1,node['activation_epoch'],claim['activation_epoch'],claim['execution_token'],
                     'BOUND',None,None,now,now))
            else:
                connection.execute("UPDATE continuation_runtime_bindings SET version=version+1,node_activation_epoch=?,"
                    "runtime_activation_epoch=?,execution_token=?,status='BOUND',updated_at=? WHERE node_id=?",
                    (node['activation_epoch'],claim['activation_epoch'],claim['execution_token'],now,node_id))
            self.store._append_event(connection,'chain:'+chain_id,'continuation.runtime_bound',principal.principal_id,
                {'node_id':node_id,'operation_id':handle_id,'node_activation_epoch':node['activation_epoch'],
                 'runtime_activation_epoch':claim['activation_epoch'],'binding_version':1 if prior is None else prior['version']+1},
                correlation_id=handle_id)
            connection.commit()
            return dict(self._runtime_binding(connection,handle_id))

    def _freeze_runtime_binding(self, connection, binding, node, checkpoint, reason, *, ready=False):
        now=utc_now();epoch=int(node['activation_epoch'])+1
        wake_id=new_id('wake');key='runtime:'+binding['handle_id']+':'+str(epoch)
        payload={'source':'original_runtime_checkpoint','operation_id':binding['handle_id'],
            'runtime_activation_epoch':binding['runtime_activation_epoch'],
            'checkpoint_sha256':hashlib.sha256(json.dumps(checkpoint,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
            'reason':reason,'resume_required':True,'wake_key':key}
        connection.execute("INSERT INTO continuation_wakes VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
            (wake_id,binding['chain_id'],node['node_id'],'execution_owner',key,1,None,key,
             'FIRED' if ready else 'REGISTERED',epoch))
        connection.execute('UPDATE continuation_nodes SET state=?,version=version+1,activation_epoch=?,checkpoint_json=?,wake_id=?,updated_at=? '
            'WHERE node_id=? AND owner_scope=? AND version=? AND activation_epoch=?',
            ('READY' if ready else 'WAITING',epoch,json.dumps(payload),wake_id,now,node['node_id'],binding['owner_scope'],node['version'],node['activation_epoch']))
        connection.execute("UPDATE continuation_runtime_bindings SET status=?,version=version+1,node_activation_epoch=?,"
            "wake_id=?,recovery_reason=?,updated_at=? WHERE node_id=? AND version=?",
            ('READY' if ready else 'WAITING',epoch,wake_id,reason,now,node['node_id'],binding['version']))
        connection.execute('UPDATE continuation_chains SET version=version+1,updated_at=? WHERE chain_id=? AND owner_scope=?',
            (now,binding['chain_id'],binding['owner_scope']))
        self.store._append_event(connection,'chain:'+binding['chain_id'],'node.ready' if ready else 'node.waiting',
            binding['principal_id'],{'node_id':node['node_id'],'operation_id':binding['handle_id'],
                'activation_epoch':epoch,'reason':reason,'wake_id':wake_id,'user_contract_completed':False},
            correlation_id=binding['handle_id'])

    def settle_runtime_operation(self, handle_id, claim):
        with self.store._write_lock,self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            binding=self._runtime_binding(connection,handle_id)
            if binding is None or binding['execution_token']!=claim['execution_token']:
                connection.rollback();return
            if not runtime_ownership.matches(self.store,connection,claim):
                connection.rollback();return
            operation=connection.execute('SELECT * FROM operations WHERE handle_id=? AND owner_scope=?',
                (handle_id,binding['owner_scope'])).fetchone()
            node=connection.execute('SELECT * FROM continuation_nodes WHERE node_id=?',(binding['node_id'],)).fetchone()
            checkpoint=connection.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                (handle_id,binding['owner_scope'])).fetchone()
            if node is None or node['state']!='RUNNING':
                connection.rollback();return
            if operation['status'] in ('partial','waiting'):
                self._freeze_runtime_binding(connection,binding,node,json.loads(checkpoint[0]) if checkpoint else {},'operation_waiting')
            elif operation['status'] in ('completed','failed','canceled','unknown'):
                # Copy authoritative terminal state only, never infer completion.
                state={'completed':'SUCCEEDED','failed':'FAILED','canceled':'CANCELED','unknown':'WAITING'}[operation['status']]
                connection.execute('UPDATE continuation_nodes SET state=?,version=version+1,result_json=?,updated_at=? WHERE node_id=?',
                    (state,json.dumps({'original_operation_id':handle_id,'original_operation_status':operation['status']}),utc_now(),node['node_id']))
                connection.execute("UPDATE continuation_runtime_bindings SET status=?,version=version+1,recovery_reason=?,updated_at=? WHERE node_id=?",
                    ('UNRESOLVED' if operation['status']=='unknown' else 'TERMINAL',
                     'unknown_side_effect' if operation['status']=='unknown' else None,utc_now(),node['node_id']))
            connection.commit()

    def admit_autonomous_repairs(self, handle_id=None):
        """Migrate retired internal holds using their exact original owner.

        An internal reconciliation hold is not a user stop. No continuation
        input is fabricated, and ambiguous effects remain fenced by their owner.
        """
        from . import runtime_autonomous_repair as repair
        from .runtime_backedges import CODE as old_code
        from .model_balance import is_abandoned
        admitted = []
        with self.store._write_lock, self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            query = ("SELECT o.handle_id,o.owner_scope,o.kind,o.error_json,c.activation_epoch,c.checkpoint_json "
                "FROM operations o JOIN runtime_checkpoints c ON c.handle_id=o.handle_id "
                "AND c.owner_scope=o.owner_scope WHERE o.status='partial' "
                "AND json_extract(o.error_json,'$.code')=? AND c.stage='reconciliation_required'")
            parameters = (old_code,)
            if handle_id is not None:
                query += ' AND o.handle_id=?'
                parameters += (handle_id,)
            for operation in db.execute(query, parameters).fetchall():
                handle = operation['handle_id']
                binding = self._runtime_binding(db, handle)
                lease = runtime_ownership.read(self.store, db, handle)
                if (binding is None or lease is None or is_abandoned(db, handle)
                        or runtime_ownership.live(lease) or lease['status'] == 'REVOKED'
                        or binding['owner_scope'] != operation['owner_scope']
                        or lease['owner_scope'] != binding['owner_scope']
                        or lease['execution_token'] != binding['execution_token']
                        or lease['activation_epoch'] != binding['runtime_activation_epoch']
                        or operation['activation_epoch'] != binding['runtime_activation_epoch']):
                    continue
                node = db.execute('SELECT * FROM continuation_nodes WHERE node_id=? AND owner_scope=?',
                    (binding['node_id'], binding['owner_scope'])).fetchone()
                chain = db.execute('SELECT * FROM continuation_chains WHERE chain_id=? AND owner_scope=?',
                    (binding['chain_id'], binding['owner_scope'])).fetchone()
                contract = json.loads(chain['contract_json']) if chain else {}
                if (node is None or node['state'] != 'WAITING' or binding['status'] != 'WAITING'
                        or binding['recovery_reason'] != 'operation_waiting'
                        or node['activation_epoch'] != binding['node_activation_epoch']
                        or node['wake_id'] != binding['wake_id']
                        or chain is None or chain['status'] != 'ACTIVE'
                        or node['chain_id'] != binding['chain_id']
                        or contract.get('source') != 'original_runtime_operation'
                        or contract.get('operation_id') != handle):
                    continue
                if operation['kind'] == 'helper':
                    from .helper_management import HelperApplicationPort
                    if not HelperApplicationPort.native_recovery_authorized(self.store, db, handle):
                        continue
                checkpoint = json.loads(operation['checkpoint_json'])
                original = checkpoint.get('principal') or {}
                if any(original.get(field) != binding[field] for field in
                        ('owner_scope', 'principal_id', 'principal_type')):
                    continue
                control = db.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE handle_id=? AND owner_scope=?',
                    (handle, binding['owner_scope'])).fetchone()
                state = (json.loads(control[0]).get('interrupt_runtime') or {}) if control else {}
                stopped = db.execute("SELECT 1 FROM interrupt_queue WHERE handle_id=? AND owner_scope=? "
                    "AND status='PENDING' AND classification IN ('stop','abort') LIMIT 1",
                    (handle, binding['owner_scope'])).fetchone()
                effects = db.execute("SELECT 1 FROM tool_executions WHERE handle_id=? AND owner_scope=? "
                    "AND status IN ('INTENT','DISPATCHED','LOST','UNKNOWN') LIMIT 1",
                    (handle, binding['owner_scope'])).fetchone()
                uncertain = any(not isinstance(row, dict) or row.get('status') == 'unknown'
                    or row.get('side_effect_state') == 'UNKNOWN'
                    for row in checkpoint.get('completed_tools') or [])
                if (state.get('state') != 'RUNNING' or stopped or effects or uncertain
                        or self.store.committed_nonfulfillment(handle, binding['owner_scope'], connection=db)):
                    continue
                progress = checkpoint.setdefault('progress_state', {})
                error = repair.advance(checkpoint, progress, json.loads(operation['error_json']))
                checkpoint['automatic_recovery_attempts'] = max(1, int(checkpoint.get('automatic_recovery_attempts', 0)))
                db.execute("UPDATE runtime_checkpoints SET stage='automatic_recovery',checkpoint_json=? "
                    'WHERE handle_id=? AND owner_scope=? AND activation_epoch=?',
                    (json.dumps(checkpoint, ensure_ascii=False), handle, binding['owner_scope'], operation['activation_epoch']))
                db.execute("UPDATE operations SET status='waiting',error_json=?,updated_at=? "
                    "WHERE handle_id=? AND owner_scope=? AND status='partial'",
                    (json.dumps(error, ensure_ascii=False), utc_now(), handle, binding['owner_scope']))
                self._freeze_runtime_binding(db, binding, node, checkpoint, 'operation_waiting')
                self.store._append_event(db, 'chain:' + handle, 'runtime.autonomous_repair_admitted',
                    binding['principal_id'], {**progress[repair.KEY], 'original_epoch': operation['activation_epoch'],
                        'original_execution_token': binding['execution_token']}, correlation_id=handle)
                self.store._append_public_event(db, handle, 'waiting', {'reason': repair.CODE,
                    'automatic_recovery': True, 'task_preserved': True,
                    'next_retry_at': progress[repair.KEY]['not_before']}, binding['principal_id'])
                admitted.append({'handle_id': handle, 'not_before': progress[repair.KEY]['not_before']})
            db.commit()
        return admitted

    def prepare_operation_recovery(self, handle_id, *, connection=None, admitted_resume=False):
        """Original owner checks exact expired token; maintenance only requests it."""
        def prepare(db):
            from .model_balance import is_abandoned
            if is_abandoned(db, handle_id):
                return 'terminal'
            binding=self._runtime_binding(db,handle_id)
            if binding is None:return 'unbound'
            operation=db.execute('SELECT * FROM operations WHERE handle_id=? AND owner_scope=?',
                (handle_id,binding['owner_scope'])).fetchone()
            node=db.execute('SELECT * FROM continuation_nodes WHERE node_id=? AND owner_scope=?',
                (binding['node_id'],binding['owner_scope'])).fetchone()
            lease=runtime_ownership.read(self.store,db,handle_id)
            if (operation is None or node is None or lease is None
                    or lease['owner_scope']!=binding['owner_scope']
                    or lease['execution_token']!=binding['execution_token']
                    or lease['activation_epoch']!=binding['runtime_activation_epoch']):return 'unresolved'
            if runtime_ownership.live(lease):return 'active'
            if lease['status']=='REVOKED':return 'unresolved'
            if operation['kind']=='helper':
                from .helper_management import HelperApplicationPort
                if not HelperApplicationPort.native_recovery_authorized(self.store,db,handle_id):
                    return 'original_helper_owner_required'
            admitted_partial = False
            if operation['status']=='partial' and admitted_resume:
                # A committed continue may outlive the caller that applies it.
                # The original input owner, not the partial status alone,
                # authorizes recovery across that crash boundary.
                control = db.execute("SELECT classification FROM interrupt_queue WHERE handle_id=? AND owner_scope=? "
                    "AND status='APPLIED' AND classification IN ('stop','abort','continue') ORDER BY queue_seq DESC LIMIT 1",
                    (handle_id,binding['owner_scope'])).fetchone()
                input_state = db.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE handle_id=? AND owner_scope=?',
                    (handle_id,binding['owner_scope'])).fetchone()
                state = (json.loads(input_state[0]).get('interrupt_runtime') or {}) if input_state else {}
                admitted_partial = (json.loads(operation['error_json'] or '{}').get('code')=='RUNTIME_INPUT_STOPPED'
                    and control is not None and control[0]=='continue' and state.get('state')=='RUNNING')
            if operation['status'] not in ('accepted','running','waiting') and not admitted_partial:
                return 'unresolved' if operation['status']=='unknown' else 'not_eligible'
            if db.execute("SELECT 1 FROM tool_executions WHERE handle_id=? AND owner_scope=? AND status IN ('INTENT','DISPATCHED','LOST','UNKNOWN') LIMIT 1",
                    (handle_id,binding['owner_scope'])).fetchone():
                return 'unknown_effect'
            if (operation['status'] == 'accepted' and node['state'] == 'FAILED'
                    and binding['status'] == 'TERMINAL' and lease['status'] == 'RELEASED'):
                checkpoint = db.execute('SELECT activation_epoch,stage,checkpoint_json FROM runtime_checkpoints '
                    'WHERE handle_id=? AND owner_scope=?', (handle_id, binding['owner_scope'])).fetchone()
                proof = db.execute("SELECT 1 FROM domain_events WHERE stream_id=? "
                    "AND event_type='runtime.retired_budget_failure_resumed' "
                    "AND json_extract(payload_json,'$.original_epoch')=?",
                    ('chain:' + handle_id, binding['runtime_activation_epoch'])).fetchone()
                continued = db.execute("SELECT 1 FROM domain_events WHERE stream_id=? "
                    "AND event_type='continuation.requested' AND json_extract(payload_json,'$.activation_epoch')=?",
                    ('chain:' + handle_id, checkpoint['activation_epoch'] if checkpoint else -1)).fetchone()
                control = db.execute("SELECT classification FROM interrupt_queue WHERE handle_id=? AND owner_scope=? "
                    "AND classification IN ('stop','abort','continue') ORDER BY queue_seq DESC LIMIT 1",
                    (handle_id, binding['owner_scope'])).fetchone()
                if (checkpoint and checkpoint['stage'] == 'continuation_requested' and proof and continued
                        and checkpoint['activation_epoch'] > binding['runtime_activation_epoch']
                        and control and control['classification'] == 'continue'
                        and not self.store.committed_nonfulfillment(handle_id, binding['owner_scope'], connection=db)):
                    self._freeze_runtime_binding(db, binding, node, json.loads(checkpoint['checkpoint_json']),
                        'retired_default_quota_continuation', ready=True)
                    return 'ready'
            from .tool_health_backoff import recovery_state
            backoff=recovery_state(self.store,db,handle_id)
            if backoff['state']=='waiting':
                return 'tool_health_backoff_wait'
            if backoff['state']=='blocked':
                return 'unresolved'
            if backoff['state']=='ready' and node['state']=='WAITING' and binding['status']=='WAITING':
                checkpoint=db.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                    (handle_id,binding['owner_scope'])).fetchone()
                self._freeze_runtime_binding(db,binding,node,json.loads(checkpoint[0]),'tool_health_backoff_expired',ready=True)
                return 'ready'
            if (operation['status']=='waiting' and node['state']=='WAITING'
                    and binding['status']=='WAITING' and binding['recovery_reason']=='operation_waiting'):
                # Runtime already authorized recovery of this same model call.
                # Settling the old worker froze the node; its existing timer or
                # scheduler must be able to consume that authorization again.
                checkpoint=db.execute('SELECT activation_epoch,stage,checkpoint_json FROM runtime_checkpoints '
                    'WHERE handle_id=? AND owner_scope=?',(handle_id,binding['owner_scope'])).fetchone()
                error=json.loads(operation['error_json'] or '{}')
                saved=json.loads(checkpoint['checkpoint_json']) if checkpoint else {}
                retry=saved.get('retry') or {}
                attempts=saved.get('automatic_recovery_attempts')
                # The scheduler and a restarted backend must respect the same
                # durable delay as the in-process timer, without an attempt cap.
                due=saved.get('automatic_recovery_not_before')
                if due is not None:
                    from datetime import datetime
                    try:
                        if datetime.fromisoformat(due.replace('Z','+00:00'))>runtime_ownership.observed_now():
                            return 'unresolved'
                    except (AttributeError,TypeError,ValueError):
                        return 'unresolved'
                control=db.execute('SELECT checkpoint_json FROM interrupt_handle_state '
                    'WHERE handle_id=? AND owner_scope=?',(handle_id,binding['owner_scope'])).fetchone()
                control_state=(json.loads(control[0]).get('interrupt_runtime') or {}) if control else {}
                pending_stop=db.execute("SELECT 1 FROM interrupt_queue WHERE handle_id=? AND owner_scope=? "
                    "AND status='PENDING' AND classification IN ('stop','abort') LIMIT 1",
                    (handle_id,binding['owner_scope'])).fetchone()
                legacy_transport = (error.get('category') == 'dependency'
                    and error.get('code') in {'MODEL_HTTP_ERROR','MODEL_TIMEOUT','MODEL_PROTOCOL_ERROR',
                        'MODEL_EMPTY_RESPONSE','PERSONA_IDENTITY_REWRITE_INVALID'})
                authorized_retry = retry.get('automatic') is True or legacy_transport
                if (checkpoint is not None and checkpoint['stage'] in {'waiting', 'automatic_recovery'}
                        and checkpoint['activation_epoch']==binding['runtime_activation_epoch']
                        and authorized_retry and error.get('retryable') is True
                        and retry.get('allowed') is True and retry.get('reason')==error['code']
                        and type(attempts) is int and attempts>=1
                        and control_state.get('state')=='RUNNING' and pending_stop is None
                        and not self.store.committed_nonfulfillment(handle_id,binding['owner_scope'],connection=db)):
                    self._freeze_runtime_binding(db,binding,node,saved,'authorized_runtime_retry',ready=True)
                    return 'ready'
            # An executable approval is an exact original-owner resume receipt.
            # It resumes only its still-waiting call, never a generic waiting task.
            if (operation['status']=='waiting' and node['state']=='WAITING'
                    and binding['status']=='WAITING'
                    and json.loads(operation['error_json'] or '{}').get('code')=='PROCESS_AUTHORIZATION_PENDING'):
                checkpoint=db.execute('SELECT activation_epoch,stage,checkpoint_json FROM runtime_checkpoints '
                    'WHERE handle_id=? AND owner_scope=?',(handle_id,binding['owner_scope'])).fetchone()
                saved=json.loads(checkpoint['checkpoint_json']) if checkpoint else {}
                pending=saved.get('pending_authorization') or {}
                request=db.execute('SELECT * FROM process_authorization_requests WHERE request_id=? '
                    'AND handle_id=? AND owner_scope=?',
                    (pending.get('request_id'),handle_id,binding['owner_scope'])).fetchone()
                control=db.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE handle_id=? AND owner_scope=?',
                    (handle_id,binding['owner_scope'])).fetchone()
                state=(json.loads(control[0]).get('interrupt_runtime') or {}) if control else {}
                stopping=db.execute("SELECT 1 FROM interrupt_queue WHERE handle_id=? AND owner_scope=? "
                    "AND status='PENDING' AND classification IN ('stop','abort') LIMIT 1",
                    (handle_id,binding['owner_scope'])).fetchone()
                if (checkpoint and checkpoint['stage']=='authorization_approved'
                        and checkpoint['activation_epoch']==binding['runtime_activation_epoch']
                        and pending.get('status')=='APPROVED' and request and request['status']=='APPROVED'
                        and saved.get('pending_tool_call')==json.loads(request['tool_call_json'])
                        and all(pending.get(key)==request[column] for key,column in
                            [('approval_id','approval_id'),('grant_id','grant_id'),('lease_id','lease_id'),('fencing_token','fencing_token')])
                        and state.get('state')=='RUNNING' and stopping is None
                        and not self.store.committed_nonfulfillment(handle_id,binding['owner_scope'],connection=db)):
                    # Dispatcher revalidates executable identity, grant, lease and
                    # fencing at execution. Recovery retains that original call.
                    self._freeze_runtime_binding(db,binding,node,saved,'process_authorization_approved',ready=True)
                    return 'ready'
            if node['state']=='READY' and binding['status'] in ('READY','CONSUMING'):return 'ready'
            if (operation['status']=='accepted' or admitted_resume) and node['state']=='WAITING' and binding['status']=='WAITING':
                # The original authenticated continue owner already admitted
                # this operation. Preserve that entry, as well as public wake.
                checkpoint=db.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                    (handle_id,binding['owner_scope'])).fetchone()
                if checkpoint is None:return 'unresolved'
                self._freeze_runtime_binding(db,binding,node,json.loads(checkpoint['checkpoint_json']),
                    'original_resume_admitted',ready=True)
                return 'ready'
            if node['state']!='RUNNING' or binding['status']!='BOUND':return 'not_eligible'
            checkpoint=db.execute('SELECT activation_epoch,checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                (handle_id,binding['owner_scope'])).fetchone()
            if checkpoint is None:return 'unresolved'
            if checkpoint['activation_epoch']!=binding['runtime_activation_epoch']:
                # A quick explicit resume may commit before the old model
                # exits and settles its RUNNING continuation. Only that
                # original admission's durable epoch-fencing event permits
                # this transfer; an arbitrary newer checkpoint does not.
                proof = db.execute("SELECT 1 FROM domain_events WHERE stream_id=? "
                    "AND event_type='runtime.execution_ownership_superseded' "
                    "AND json_extract(payload_json,'$.previous_activation_epoch')=? "
                    "AND json_extract(payload_json,'$.activation_epoch')=? LIMIT 1",
                    ('chain:'+handle_id, binding['runtime_activation_epoch'],
                     checkpoint['activation_epoch'])).fetchone()
                if operation['status']!='accepted' or lease['status']!='RELEASED' or proof is None:
                    return 'unresolved'
                self._freeze_runtime_binding(db,binding,node,json.loads(checkpoint['checkpoint_json']),
                    'original_resume_admitted',ready=True)
                return 'ready'
            self._freeze_runtime_binding(db,binding,node,json.loads(checkpoint['checkpoint_json']),
                'execution_ownership_expired',ready=True)
            return 'ready'
        if connection is not None:return prepare(connection)
        with self.store._write_lock,self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE');result=prepare(db);db.commit();return result

    def maintenance_recovery_suggestions(self, connection, target_scope):
        # Called only after Standard validated its own current Dream lease in
        # the transaction. No raw RUNNING continuation scan is permitted.
        rows=connection.execute("SELECT b.handle_id FROM continuation_runtime_bindings b LEFT JOIN runtime_execution_ownership o "
            "ON o.handle_id=b.handle_id AND o.deployment_id=b.deployment_id WHERE b.deployment_id=? AND b.owner_scope=? "
            "AND b.status IN ('BOUND','READY','CONSUMING') ORDER BY CASE WHEN o.status='ACTIVE' "
            "AND julianday(o.expires_at)<=julianday(?) THEN 0 WHEN b.status IN ('READY','CONSUMING') THEN 1 ELSE 2 END, "
            "b.updated_at LIMIT 32",(self.store.deployment_id,target_scope,utc_now())).fetchall()
        return {row['handle_id']:self.prepare_operation_recovery(row['handle_id'],connection=connection) for row in rows}

    def eligible_runtime_recoveries(self, limit=16):
        with self.store.connect() as connection:
            return [dict(row) for row in connection.execute("SELECT b.* FROM continuation_runtime_bindings b "
                "JOIN continuation_nodes n ON n.node_id=b.node_id AND n.owner_scope=b.owner_scope "
                "WHERE b.deployment_id=? AND b.status IN ('READY','CONSUMING') AND n.state='READY' ORDER BY b.updated_at LIMIT ?",
                (self.store.deployment_id,limit)).fetchall()]

    def inspect_expired_runtime_bindings(self, limit=16, *, stop_event=None):
        with self.store.connect() as connection:
            rows=connection.execute("SELECT b.handle_id,b.version FROM continuation_runtime_bindings b "
                "JOIN runtime_execution_ownership o ON o.handle_id=b.handle_id AND o.deployment_id=b.deployment_id "
                "LEFT JOIN runtime_checkpoints c ON c.handle_id=b.handle_id AND c.owner_scope=b.owner_scope "
                "WHERE b.deployment_id=? AND b.status IN ('BOUND','WAITING','READY','CONSUMING') "
                "AND (b.status='BOUND' OR (b.status='WAITING' AND "
                "(c.stage='tool_health_backoff' OR (c.stage IN ('waiting','automatic_recovery') AND "
                "json_extract(c.checkpoint_json,'$.automatic_recovery_attempts')>=1)))) "
                "AND (o.status='RELEASED' OR (o.status='ACTIVE' "
                "AND julianday(o.expires_at)<=julianday(?))) ORDER BY b.updated_at LIMIT ?",
                (self.store.deployment_id,runtime_ownership.timestamp(runtime_ownership.observed_now()),limit)).fetchall()
        results={}
        for row in rows:
            with self.store.write_admission(stop_event) as admitted:
                if not admitted:
                    break
                with self.store.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    results[row['handle_id']]=self.prepare_operation_recovery(row['handle_id'],connection=db)
                    # An unresolved prefix must not starve eligible later bindings.
                    db.execute("UPDATE continuation_runtime_bindings SET updated_at=?,version=version+1 "
                        "WHERE handle_id=? AND version=? AND status IN ('BOUND','WAITING')",
                        (utc_now(),row['handle_id'],row['version']))
                    db.commit()
        return results

    def rearm_expired_runtime_wake(self, handle_id):
        from .continuation_control import observed_now
        from datetime import datetime
        with self.store._write_lock,self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            binding=self._runtime_binding(db,handle_id)
            if binding is None or binding['status'] not in ('READY','CONSUMING'):return False
            node=db.execute('SELECT * FROM continuation_nodes WHERE node_id=?',(binding['node_id'],)).fetchone()
            operation=db.execute('SELECT status FROM operations WHERE handle_id=? AND owner_scope=?',
                (handle_id,binding['owner_scope'])).fetchone()
            lease=runtime_ownership.read(self.store,db,handle_id)
            event=db.execute("SELECT payload_json FROM domain_events WHERE stream_id=? AND event_type='wake.fired' "
                "AND json_extract(payload_json,'$.wake_id')=? ORDER BY stream_seq DESC LIMIT 1",
                ('chain:'+binding['chain_id'],binding['wake_id'])).fetchone()
            if (node is None or node['state']!='READY' or operation is None or operation['status'] not in ('waiting','partial')
                    or lease is None or runtime_ownership.live(lease) or lease['status']=='REVOKED'
                    or lease['execution_token']!=binding['execution_token'] or event is None):return False
            receipt=(json.loads(event[0]).get('runtime_control') or {})
            try:
                if datetime.fromisoformat(receipt['expires_at'].replace('Z','+00:00'))>observed_now():return False
            except (KeyError,TypeError,ValueError):return False
            checkpoint=db.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                (handle_id,binding['owner_scope'])).fetchone()
            if checkpoint is None:return False
            self._freeze_runtime_binding(db,binding,node,json.loads(checkpoint[0]),'explicit_wake_receipt_expired')
            db.commit();return True

    def inspect_waiting_web_work(self, runtime, *, stop_event=None, limit=16):
        """Capacity wakes for admitted Web NEW_WORK use the original queue owner."""
        port = getattr(runtime, 'local_agent_port', None)
        if port is None:
            return []
        with self.store.connect() as db:
            rows = db.execute("SELECT b.*,q.queue_id,q.conversation_id FROM continuation_runtime_bindings b "
                "JOIN continuation_nodes n ON n.node_id=b.node_id AND n.owner_scope=b.owner_scope "
                "JOIN local_message_queue q ON q.handle_id=b.handle_id AND q.owner_scope=b.owner_scope "
                "JOIN operations o ON o.handle_id=b.handle_id AND o.owner_scope=b.owner_scope "
                "WHERE b.deployment_id=? AND b.status='WAITING' AND n.state='WAITING' "
                "AND q.status='QUEUED' AND o.kind='chat' AND o.status='waiting' ORDER BY q.position,q.created_at",
                (self.store.deployment_id,)).fetchall()
        results = []
        admitted = 0
        for row in rows:
            if admitted >= limit or stop_event is not None and stop_event.is_set():
                break
            try:
                context = self.store.operation_execution_context(row['owner_scope'], row['handle_id'])
                if (context is None or context.principal is None
                        or context.principal.principal_id != row['principal_id']
                        or context.principal.principal_type != row['principal_type']):
                    continue
                with self.store.connect() as db:
                    from .communication_sources import work_handles
                    if runtime_ownership.live(runtime_ownership.read(self.store, db, row['handle_id'])):
                        continue
                    if work_handles(db, row['owner_scope'], row['conversation_id'], row['principal_id'], exclude=row['handle_id']):
                        continue
                port.queue_dispatch(context.principal, row['queue_id'], continuation_owned=True)
                admitted += 1
                results.append({'state': 'admitted', 'operation_id': row['handle_id']})
            except DomainFault as exc:
                results.append({'state': 'waiting', 'operation_id': row['handle_id'], 'reason': exc.code})
        return results

    def reconcile_native_cancellations(self, runtime, *, stop_event=None, limit=16):
        """Existing patrol observes late receipts; it never resumes canceled work."""
        from .native_cancellation import NativeCancellationRepository
        from src.adapters.generic_capabilities.control.native_inventory import NativeCancellationInventory
        from src.domain.generic_capabilities.control.model import ControlContractError
        with self.store.connect() as tx:
            rows = tx.execute("SELECT e.rowid ordinal,e.payload_json FROM domain_events e "
                "WHERE e.event_type='generic.cancel_scope_committed' "
                "AND json_extract(e.payload_json,'$.scope.state')='UNKNOWN_RECONCILIATION_REQUIRED' "
                "AND NOT EXISTS (SELECT 1 FROM domain_events newer WHERE newer.rowid>e.rowid "
                "AND newer.event_type='generic.cancel_scope_committed' AND "
                "json_extract(newer.payload_json,'$.cancel_scope_id')=json_extract(e.payload_json,'$.cancel_scope_id') "
                "AND json_extract(newer.payload_json,'$.owner_scope')=json_extract(e.payload_json,'$.owner_scope')) "
                "ORDER BY e.rowid").fetchall()
        cursor = getattr(self, '_native_cancellation_cursor', 0)
        ordered = [row for row in rows if row['ordinal'] > cursor] + [row for row in rows if row['ordinal'] <= cursor]
        results = []
        for row in ordered[:max(1, min(int(limit), 128))]:
            if stop_event is not None and stop_event.is_set():
                break
            self._native_cancellation_cursor = row['ordinal']
            value = json.loads(row['payload_json']); task_id = value['scope']['fence']['task_id']
            context = self.store.operation_execution_context(value['owner_scope'], task_id)
            if context is None or context.principal is None:
                results.append({'cancel_scope_id': value['cancel_scope_id'], 'reason': 'original_actor_unavailable'})
                continue
            principal = context.principal
            try:
                repository = NativeCancellationRepository(runtime, principal,
                    inventory=NativeCancellationInventory(runtime, principal))
                with self.store.write_admission(stop_event) as admitted:
                    if not admitted:
                        break
                    results.append(repository.reconcile(value['cancel_scope_id']))
            except (DomainFault, ControlContractError) as exc:
                results.append({'cancel_scope_id': value['cancel_scope_id'], 'reason': str(exc),
                                'state': 'UNKNOWN_RECONCILIATION_REQUIRED'})
        return results

    def consume_runtime_ready(self, runtime, *, stop_event=None, limit=16):
        for admitted in self.admit_autonomous_repairs():
            from datetime import datetime
            delay = max(0.01, (datetime.fromisoformat(admitted['not_before'])
                - runtime_ownership.observed_now()).total_seconds())
            runtime._schedule_recovery_timer(admitted['handle_id'], delay,
                'afv2-runtime-recovery:' + admitted['handle_id'])
        queued = self.inspect_waiting_web_work(runtime, stop_event=stop_event, limit=limit)
        self.inspect_expired_runtime_bindings(limit, stop_event=stop_event)
        cancellations = self.reconcile_native_cancellations(runtime, stop_event=stop_event, limit=limit)
        results=[]
        for binding in self.eligible_runtime_recoveries(limit):
            if stop_event is not None and stop_event.is_set():break
            context=self.store.operation_execution_context(binding['owner_scope'],binding['handle_id'])
            if (context is None or context.principal is None or context.principal.principal_id!=binding['principal_id']
                    or context.principal.principal_type!=binding['principal_type']):
                results.append({'state':'unresolved','reason':'original_actor_unavailable'});continue
            principal=context.principal
            with self.store.write_admission(stop_event) as admitted:
                if not admitted:
                    break
                with self.store.connect() as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    current=self._runtime_binding(connection,binding['handle_id'])
                    lease=runtime_ownership.read(self.store,connection,binding['handle_id'])
                    operation=connection.execute('SELECT status,kind FROM operations WHERE handle_id=? AND owner_scope=?',
                        (binding['handle_id'],binding['owner_scope'])).fetchone()
                    if (current is None or current['version']!=binding['version']
                            or runtime_ownership.live(lease) or operation is None):
                        connection.rollback();continue
                    if operation['status'] not in ('accepted','running','waiting','partial'):
                        connection.rollback();continue
                    connection.execute("UPDATE continuation_runtime_bindings SET status='CONSUMING',version=version+1,updated_at=? "
                        "WHERE node_id=? AND version=?",(utc_now(),binding['node_id'],binding['version']))
                    connection.commit()
            try:
                if operation['status']=='partial' or (operation['status']=='waiting' and current['recovery_reason']=='explicit_wake'):
                    resume=getattr(runtime,'continuation_resume_port',None)
                    if resume is None:
                        results.append({'state':'unresolved','reason':'original_resume_port_unbound'});continue
                    with self.store.connect() as db:
                        wake_event=db.execute("SELECT event_id FROM domain_events WHERE stream_id=? AND event_type='wake.fired' "
                            "AND json_extract(payload_json,'$.wake_id')=? ORDER BY stream_seq DESC LIMIT 1",
                            ('chain:'+binding['chain_id'],binding['wake_id'])).fetchone()
                    result=resume(principal,binding['handle_id'],{
                        'client_message_id':'continuation-wake:'+str(binding['wake_id']),
                        'expected_activation_epoch':context.activation_epoch,
                        'message':'Resume the bound task from its persisted checkpoint.'},
                        continuation_wake_receipt=wake_event['event_id'] if wake_event else None)
                else:
                    port = getattr(runtime, 'local_agent_port', None)
                    resumed = (operation['status'] == 'accepted' and port is not None
                               and port.resume_dispatched_communication(principal, binding['handle_id']))
                    if not resumed:
                        result=runtime.recover(binding['handle_id'])
                results.append({'state':'consumed','operation_id':binding['handle_id']})
            except DomainFault as exc:
                rearmed=(exc.code=='CONTINUATION_WAKE_RECEIPT_INVALID'
                    and self.rearm_expired_runtime_wake(binding['handle_id']))
                results.append({'state':'waiting' if rearmed else 'unresolved','operation_id':binding['handle_id'],
                    'reason':exc.code,'fresh_wake_required':bool(rearmed)})
        return {'state':'ready','inspected':len(results),'items':results,'queue_admissions':queued,
                'cancellation_reconciliations':cancellations}

    def record_runtime_wake(self, connection, node_id, node_epoch, wake_id, principal):
        # Public wake has already passed the original node/scope/epoch checks.
        binding=connection.execute('SELECT * FROM continuation_runtime_bindings WHERE node_id=? AND owner_scope=?',
            (node_id,principal.owner_scope)).fetchone()
        if binding is None:return {}
        if not connection.execute('SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?',
                (binding['handle_id'],principal.owner_scope)).fetchone():
            raise DomainFault(404,'OPERATION_NOT_FOUND','not_found','Original controlled operation is unavailable')
        connection.execute("UPDATE continuation_runtime_bindings SET status='READY',node_activation_epoch=?,wake_id=?,"
            "version=version+1,recovery_reason='explicit_wake',updated_at=? WHERE node_id=? AND status='WAITING'",
            (node_epoch,wake_id,utc_now(),node_id))
        return {'runtime_control':{'operation_id':binding['handle_id'],'owner_scope':principal.owner_scope,
            'node_activation_epoch':node_epoch,'runtime_activation_epoch':binding['runtime_activation_epoch'],
            'execution_token_sha256':hashlib.sha256(binding['execution_token'].encode()).hexdigest(),
            'expires_at':future(10),'waker_type':principal.principal_type}}
