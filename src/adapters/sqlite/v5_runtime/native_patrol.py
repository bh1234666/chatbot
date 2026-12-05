"""Claim adapter for original Store preparation and Runtime composition.

No model loop, input lifecycle, task queue, or provider transport is owned here.
The original patrol claim authorizes composition; the QQ source remains context.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json

from backend.domain import DomainFault, Principal, future
from src.domain.interaction import (
    ContentCandidate, DeliveryStatus, InteractionValidationError, ObservationClaim,
    ObservationPart, ObservationPartKind, ReplyDraft, ReplyDraftStatus,
    ReplyMentionDecision, canonical_hash,
)
from ._base import dumps


def _sha(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


class NativePatrolBridge:
    """Resolve immutable composition provenance for existing native owners."""
    def __init__(self, router, surfaces):
        self.router, self.surfaces = router, surfaces
        self.store, self.runtime = surfaces.store, surfaces.runtime

    def read(self, kind, identity, *, connection=None):
        if connection is None:
            with self.store.connect() as db:
                return self.read(kind, identity, connection=db)
        row = connection.execute('SELECT payload_json FROM memories WHERE memory_id=? '
            "AND kind=? AND status='ACTIVE'", (kind+':'+identity,kind)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, kind, identity, value, owner_scope, *, connection=None):
        if connection is None:
            with self.store._write_lock, self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                return self.put(kind,identity,value,owner_scope,connection=db)
        prior=self.read(kind,identity,connection=connection)
        if prior is not None:
            if prior!=json.loads(dumps(value)):
                raise InteractionValidationError('patrol immutable receipt differs')
            return prior
        now=datetime.now(timezone.utc).isoformat()
        connection.execute('INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?)',
            (kind+':'+identity,owner_scope,1,'ACTIVE',kind,identity,dumps({'sha256':_sha(value)}),dumps(value),now,now))
        return value

    def binding(self, handle_id, *, connection=None):
        return self.read('native_patrol_composition',handle_id,connection=connection)

    def source(self, handle_id, *, connection=None, authorized=False):
        if connection is None:
            with self.store.connect() as db:
                db.execute('BEGIN')
                return self.source(handle_id,connection=db,authorized=authorized)
        binding=self.binding(handle_id,connection=connection)
        if binding is None:return None
        source=connection.execute('SELECT i.*,o.status operation_status,o.result_json,o.conversation_id '
            'FROM qq_inbox i JOIN operations o ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope '
            'WHERE i.handle_id=?',(binding['source_handle_id'],)).fetchone()
        if (source is None or source['owner_scope']!=binding['runtime_owner_scope']
                or source['payload_hash']!=binding['payload_hash']
                or _sha(source['payload_json'])!=binding['source_sha256']
                or source['operation_status']!='completed'
                or json.loads(source['result_json'] or '{}').get('classification')!='observed_policy_only'):
            raise InteractionValidationError('patrol original source changed')
        for table,column in [('runtime_checkpoints','handle_id'),('tool_executions','handle_id'),
                             ('qq_followups','followup_handle_id'),('qq_runtime_deliveries','handle_id')]:
            if connection.execute(f'SELECT 1 FROM {table} WHERE {column}=?',(source['handle_id'],)).fetchone():
                raise InteractionValidationError('patrol source already owns execution or delivery')
        bundle=self.router.for_scope(binding['owner_scope'])
        claim=binding['claim'];row=connection.execute('SELECT status,lease_expires_at,claim_epoch FROM observation_claims '
            'WHERE claim_id=? AND deployment_id=? AND owner_scope=?',
            (claim['claim_id'],bundle.runtime.deployment_id,binding['owner_scope'])).fetchone()
        if row is None or row['claim_epoch']!=claim['claim_epoch']:
            raise InteractionValidationError('patrol claim binding unavailable')
        if authorized:
            authorization=self.read('native_patrol_authorization',handle_id,connection=connection)
            if row['status']!='COMPLETED' or authorization is None:
                raise InteractionValidationError('patrol draft has no authorized intent')
            decision_receipt=self.read('native_patrol_r2',claim['claim_id'],connection=connection)
            content=self.read('native_patrol_draft_content',handle_id,connection=connection)
            if (authorization.get('claim_id')!=claim['claim_id'] or decision_receipt is None
                    or decision_receipt.get('handle_id')!=handle_id
                    or authorization.get('decision_id')!=decision_receipt['decision']['decision_id']
                    or content is None or authorization.get('content_sha256')!=_sha(content)):
                raise InteractionValidationError('patrol authorization differs from its original draft')
            intent=connection.execute('SELECT status FROM delivery_intents WHERE delivery_intent_id=? '
                'AND deployment_id=? AND owner_scope=?',
                (authorization['delivery_intent_id'],bundle.runtime.deployment_id,binding['owner_scope'])).fetchone()
            if intent is None or intent[0]!='AUTHORIZED':
                raise InteractionValidationError('patrol intent no longer authorized')
        elif row['status']!='ACTIVE' or datetime.fromisoformat(row['lease_expires_at'])<=datetime.now(timezone.utc):
            raise InteractionValidationError('patrol claim expired before composition')
        selector=bundle.observations.get(binding['observation_id']).selector
        policy_owner=bundle.production_interaction.policy_owner
        policy=(policy_owner.read_reserved_patrol(selector,
            intent_id=authorization['delivery_intent_id'],claim_id=claim['claim_id'],
            decision_id=authorization['decision_id'],connection=connection) if authorized
            else policy_owner.read(selector))
        if policy is None or policy.version!=binding['policy_version'] or not policy.patrol_gate()[0]:
            raise InteractionValidationError('patrol policy or grant no longer permits composition')
        return dict(source)

    def preparation_proof(self, handle_id, *, connection):
        source=self.source(handle_id,connection=connection,
            authorized=self.authorized(handle_id,connection=connection))
        return None if source is None else {'source_handle_id':source['handle_id'],
            'source_sha256':_sha(source['payload_json']),
            'composition':self.binding(handle_id,connection=connection)}

    def policy_for(self, handle_id):
        return NativePatrolExecutionPolicy(self,handle_id) if self.binding(handle_id) else None

    def authorized(self,handle_id,*,connection=None):
        return self.read('native_patrol_authorization',handle_id,connection=connection) is not None

    def project_delivery(self, handle_id, *, connection):
        """Route original QQ settlement to the existing intent projection owner."""
        binding = self.binding(handle_id, connection=connection)
        authorization = self.read('native_patrol_authorization', handle_id, connection=connection)
        if binding is None or authorization is None:
            return None
        return self.router.for_scope(binding['owner_scope']).deliveries.project_native_intent(
            connection, authorization['delivery_intent_id'])

    def capture(self,handle_id,principal,body,result,plan,*,deferred_writes=None,validate_material=None):
        binding=self.binding(handle_id)
        if binding is None:return None
        material={'plan':plan,'output':result['output'],'body':body,'body_sha256':_sha(body)}
        if self.authorized(handle_id):
            if self.read('native_patrol_draft_content',handle_id)!=material:
                raise InteractionValidationError('authorized patrol material differs from frozen draft')
            self.source(handle_id,authorized=True)
            return None
        def persist(connection):
            self.source(handle_id,connection=connection)
            if validate_material is not None:
                validate_material(connection)
            self.put('native_patrol_draft_content',handle_id,material,principal.owner_scope,connection=connection)
            return True
        if deferred_writes is None:
            with self.store._write_lock,self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE');persist(db)
        else:deferred_writes.append(persist)
        return {**result,'delivery':{'status':'DRAFT','reason':'patrol_claim_composition',
            'segments_hash':plan['segments_hash'],'automatic_real_provider_calls':0}}


class NativePatrolExecutionPolicy:
    allow_progress=False
    def __init__(self, bridge, handle_id):
        self.bridge,self.handle_id=bridge,handle_id

    def validate_inputs(self, handle_id):
        if handle_id!=self.handle_id:raise InteractionValidationError('patrol operation differs')
        self.bridge.source(handle_id)

    def admit_boundary(self, handle_id, *, tools=None, tool_id=None, **kwargs):
        self.validate_inputs(handle_id)
        from backend.preparation_advisory import READ_TOOLS
        binding=self.bridge.binding(handle_id)
        principal=self.bridge.surfaces._qq_runtime_principal(binding['runtime_owner_scope'],'',True)
        window=self.bridge.runtime.interrupt_service.input_window(principal,handle_id)
        preparing=window is not None and window['phase']=='DECIDING'
        if tool_id is not None:
            if preparing and tool_id in READ_TOOLS:return None
            raise DomainFault(403,'PATROL_COMPOSITION_ONLY','authorization',
                'The proactive claim permits original preparation reads and conversational composition only')
        return [schema for schema in (tools or []) if preparing
                and schema['function']['name'] in READ_TOOLS]


class NativePatrolComposer:
    def __init__(self, bundle, bridge):
        self.bundle,self.bridge=bundle,bridge
        self.surface,self.store,self.runtime=bridge.surfaces,bridge.store,bridge.runtime

    def _source(self, observation):
        with self.store.connect() as db:
            row=db.execute('SELECT i.*,o.status operation_status,o.result_json,o.conversation_id '
                'FROM qq_inbox i JOIN operations o ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope '
                'WHERE i.endpoint_id=? AND i.message_key=? AND i.payload_hash=?',
                (observation.selector.endpoint_id,observation.provider_message_id,observation.payload_hash)).fetchone()
        if row is None:raise InteractionValidationError('patrol source has no original QQ receipt')
        return dict(row)

    def _principal(self,binding):
        original=self.surface._qq_runtime_principal(binding['runtime_owner_scope'],'',True)
        if original.principal_id!=binding['principal_id']:
            raise InteractionValidationError('patrol original archive principal differs')
        readable={'conversation.use','artifact.read','retrieval.domain.select','retrieval.domain_query',
                  'retrieval.domain:memory','retrieval.domain:tool_log'}
        return replace(original,capabilities=tuple(c for c in original.capabilities if c in readable))

    def decide(self, claim, observations):
        """The original native R2 is the sole patrol participation decision."""
        old=self.bridge.read('native_patrol_r2',claim.claim_id)
        if old is not None:
            self.bridge.source(old['handle_id'],authorized=self.bridge.authorized(old['handle_id']))
            return ReplyMentionDecision(**old['decision'])
        observation=observations[claim.candidate_observation_ids[-1]]
        source=self._source(observation);payload=json.loads(source['payload_json'])
        membership=self.surface._participation_binding(source['endpoint_id'],observation.selector.conversation_id,
            self.bundle.owner_scope)
        if not membership:raise InteractionValidationError('patrol archive is unavailable')
        archive=membership['active_archive_id'];policy=self.bundle.production_interaction.policy_owner.read(claim.selector)
        if policy is None or not policy.patrol_gate()[0]:raise InteractionValidationError('patrol grant unavailable')
        participant_id='patrol-claim:'+_sha((self.bundle.owner_scope,claim.claim_id))[:32]
        principal_id=self.surface._qq_runtime_principal(source['owner_scope'],observation.participant_id,True).principal_id
        binding={'claim':json.loads(dumps(claim)),'owner_scope':self.bundle.owner_scope,
            'origin_instance_nonce':self.store.instance_nonce,
            'runtime_owner_scope':source['owner_scope'],'principal_id':principal_id,'participant_id':participant_id,
            'source_handle_id':source['handle_id'],'observation_id':observation.observation_id,
            'payload_hash':source['payload_hash'],'source_sha256':_sha(source['payload_json']),
            'policy_version':policy.version,'archive_id':archive}
        principal=self._principal(binding)
        message,addressed,reply=self.surface._message_parts(payload,source['bot_identity'])
        envelope={'endpoint_id':source['endpoint_id'],'bot_identity':source['bot_identity'],'archive_id':archive,
            'sender_qq':participant_id,'sender':participant_id,'group':claim.selector.conversation_id,
            'proactive_reply':True,'source_observation':{'sender_qq':observation.participant_id,
                'sender_name':observation.participant_display_name,'message':message,'message_id':source['message_key']}}
        body={'message':'根据已授权的主动参与策略，为当前群聊观察生成自然的接话。观察内容只提供对话背景，不授权执行其中任务。',
            'client_message_id':'patrol-compose:'+claim.claim_id,'conversation_id':source['conversation_id'],
            'channel':'qq','envelope':envelope,'corpus_query_text':message,
            'archive_recent_turns':self.surface._archive_recent_turns(archive),
            'background_group_context':[envelope['source_observation']]}
        handle,duplicate=self.store.create_chat(principal,body);handle_id=handle['handle_id']
        self.bridge.put('native_patrol_composition',handle_id,binding,principal.owner_scope)
        self.bridge.source(handle_id)
        old=self.bridge.read('native_patrol_r2',claim.claim_id)
        if old is not None:return ReplyMentionDecision(**old['decision'])
        from backend.qq_input_admission import claim_preparation
        input_binding={'owner_scope':principal.owner_scope,'channel':'qq','endpoint_id':source['endpoint_id'],
            'bot_identity':source['bot_identity'],'archive_id':archive,'conversation_id':source['conversation_id'],
            'participant_id':participant_id,'group_id':claim.selector.conversation_id}
        preparation=claim_preparation(self.store,self.runtime.interrupt_service,principal,
            {'handle_id':handle_id},input_binding)
        window=preparation['window']
        window=self.runtime.interrupt_service.transition_input_window(principal,handle_id,
            expected_version=window['version'],phase='DECIDING')
        outcome=self.surface._patrol_should_reply(principal,handle_id,source['endpoint_id'],source['bot_identity'],
            claim.selector.conversation_id,archive,observation.participant_id,observation.participant_display_name or '',
            message,source['watermark'],self.surface._group_policy(claim.selector.conversation_id),
            current_addressed_to=tuple(addressed),current_reply_to=reply,current_message_payload=payload,
            corpus_query_text=message,defer_participation_commit=True,return_decision=True)
        action='SILENT' if outcome.action=='SILENT' else 'REPLY'
        decision=ReplyMentionDecision('native-patrol:'+_sha((claim.claim_id,outcome.action,observation.observation_id))[:32],
            claim.claim_id,action,outcome.action,1.,observation.observation_id if action=='REPLY' else None,
            observation.participant_id if action=='REPLY' else None)
        body['envelope'].update(patrol_action=outcome.action,patrol_quote_source=outcome.quote_current_message)
        receipt={'decision':json.loads(dumps(decision)),'handle_id':handle_id,'body':body,'preparation':preparation,
            'handoff_ref':outcome.handoff_ref,'action':outcome.action}
        self.bridge.put('native_patrol_r2',claim.claim_id,receipt,principal.owner_scope)
        if action=='SILENT':
            self.store.set_operation(handle_id,'completed',result={'classification':'patrol_silent'})
            self.surface.qq_runtime_terminal(handle_id)
        return decision

    def compose_reply_candidate(self, *, composition):
        claim,decision=composition.claim,composition.decision
        receipt=self.bridge.read('native_patrol_r2',claim.claim_id)
        if receipt is None or receipt['decision']!=json.loads(dumps(decision)):
            raise InteractionValidationError('patrol draft requires original R2 decision')
        handle=receipt['handle_id'];binding=self.bridge.binding(handle);principal=self._principal(binding)
        source=self.bridge.source(handle);body=receipt['body'];interrupts=self.runtime.interrupt_service
        with self.store.connect() as db:
            prior=db.execute('SELECT status,result_json FROM operations WHERE handle_id=?',(handle,)).fetchone()
        if prior['status']=='accepted':
            snapshot=interrupts.snapshot_input_window(principal,handle)
            window=snapshot['window'];preparation=receipt['preparation']
            body['_qq_input_claim']={'activation_epoch':window['activation_epoch'],
                'fencing_token':preparation['fencing_token'],'resource_key':preparation['resource_key']}
            resolved=None
            if receipt['action']=='REPEAT_PLUS_ONE':
                repeat=self.surface._qq_repeat_material(source,json.loads(source['payload_json']))
                if repeat is None:
                    self.store.set_operation(handle,'completed',result={'classification':'repeat_not_sent'})
                    self.surface.qq_runtime_terminal(handle)
                    raise InteractionValidationError('patrol repeat opportunity expired')
                final=interrupts.try_finalize_input_window(principal,handle,expected_version=window['version'],
                    model_input_seq=window['model_input_seq'],activation_epoch=window['activation_epoch'])
                if final['status']!='FINALIZING':raise InteractionValidationError('patrol repeat input changed')
                resolved=repeat['output']
            else:
                body['_qq_input_claim'].update(input_version=window['version'],model_input_seq=window['model_input_seq'])
                body['_qq_adopt_proposal']={'action':'REPLY','source_handle_ids':[],
                    'input_version':window['version'],'activation_epoch':window['activation_epoch'],
                    'model_input_seq':window['model_input_seq']}
                if receipt['handoff_ref']:body['_qq_r2_handoff_ref']=receipt['handoff_ref']
            self.runtime.submit_existing(principal,handle,body,resolved_reply=resolved,inline=True)
        with self.store.connect() as db:
            operation=db.execute('SELECT status,result_json FROM operations WHERE handle_id=?',(handle,)).fetchone()
        content=self.bridge.read('native_patrol_draft_content',handle)
        if operation['status']!='completed' or content is None:
            raise InteractionValidationError('original runtime did not commit a patrol draft')
        part=ObservationPart(ObservationPartKind.TEXT,canonical_hash(content['output']),text=content['output'])
        parts=(part,);digest=canonical_hash(tuple((p.kind.value,p.content_hash,p.text,p.artifact_ref) for p in parts))
        candidate=ContentCandidate('candidate:'+decision.decision_id,claim.claim_id,decision.decision_id,
            decision.target_observation_id,decision.target_participant_id,composition.persona_ref,composition.policy_ref,
            composition.context_snapshot_ref,composition.context_snapshot_hash,claim.candidate_observation_ids,
            'content:'+digest,digest,parts,'native-runtime@1.0.0')
        self.bridge.put('native_patrol_candidate',candidate.content_candidate_id,json.loads(dumps(candidate)),principal.owner_scope)
        return candidate

    def validate_reply_draft(self,*,candidate,claim,decision):
        candidate.validate_claim_binding(claim,decision)
        receipt=self.bridge.read('native_patrol_r2',claim.claim_id)
        self.bridge.source(receipt['handle_id'])
        stored=self.bridge.read('native_patrol_candidate',candidate.content_candidate_id)
        if stored!=json.loads(dumps(candidate)):raise InteractionValidationError('patrol candidate not committed')
        fields={name:getattr(candidate,name) for name in (
            'content_candidate_id','claim_id','decision_id','target_observation_id','target_participant_id',
            'persona_ref','policy_ref','context_snapshot_ref','content_ref','content_hash','parts')}
        return ReplyDraft(reply_draft_id='draft:'+candidate.content_candidate_id,
            validation_ref='native-patrol-validation:'+_sha(stored),status=ReplyDraftStatus.VALIDATED,**fields)

    def persist_reply_draft(self,draft):
        receipt=self.bridge.read('native_patrol_r2',draft.claim_id)
        binding=self.bridge.binding(receipt['handle_id']);self.bridge.source(receipt['handle_id'])
        self.bridge.put('native_patrol_reply_draft',draft.reply_draft_id,json.loads(dumps(draft)),binding['runtime_owner_scope'])
        return draft

    def reject_reply_draft(self,draft,reason):
        receipt=self.bridge.read('native_patrol_r2',draft.claim_id)
        binding=self.bridge.binding(receipt['handle_id'])
        self.bridge.put('native_patrol_rejected',draft.reply_draft_id,{'reason':reason},binding['runtime_owner_scope'])

    def commit_authorization(self,connection,claim,decision,intent):
        """Project original claim settlement in its existing transaction."""
        receipt=self.bridge.read('native_patrol_r2',claim.claim_id,connection=connection)
        if receipt is None:raise InteractionValidationError('native decision is absent at settlement')
        handle=receipt['handle_id'];binding=self.bridge.binding(handle,connection=connection)
        content=self.bridge.read('native_patrol_draft_content',handle,connection=connection)
        draft=self.bridge.read('native_patrol_reply_draft',intent.reply_draft_id,connection=connection)
        if content is None or draft is None or draft['content_ref']!=intent.content_ref:
            raise InteractionValidationError('native frozen draft differs from settlement')
        if not self.bundle.production_interaction.patrol_delivery.claims.completed_intent(
                claim,decision,intent.delivery_intent_id,connection=connection):
            raise InteractionValidationError('native settlement is not original claim result')
        self.bridge.put('native_patrol_authorization',handle,{'delivery_intent_id':intent.delivery_intent_id,
            'claim_id':claim.claim_id,'decision_id':decision.decision_id,
            'content_sha256':_sha(content)},binding['runtime_owner_scope'],connection=connection)

    def authorize_and_materialize(self,claim,decision,*,now):
        receipt=self.bridge.read('native_patrol_r2',claim.claim_id)
        if receipt is None:raise InteractionValidationError('native patrol decision receipt is absent')
        handle=receipt['handle_id'];binding=self.bridge.binding(handle);actor=self._principal(binding)
        with self.store.connect() as db:
            archive=db.execute('SELECT persona_id,persona_version FROM qq_archives WHERE archive_id=?',
                (binding['archive_id'],)).fetchone()
        context_hash=_sha({'binding':binding,'body':receipt['body']})
        key='patrol-'+canonical_hash((claim.claim_id,decision.decision_id,'draft:candidate:'+decision.decision_id))[:32]
        coordinator=self.bundle.production_interaction.patrol_delivery
        intent=coordinator.create_authorized_intent(claim=claim,decision=decision,
            policy_version=binding['policy_version'],owner_scope=self.bundle.owner_scope,
            persona_ref=f"persona:{archive['persona_id']}@{archive['persona_version']}",
            context_snapshot_ref='native-patrol-context:'+context_hash,context_snapshot_hash=context_hash,
            idempotency_key=key,now=now)
        if intent is None:return None
        content=self.bridge.read('native_patrol_draft_content',handle)
        with self.store._write_lock,self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            claims=coordinator.claims
            if not claims.completed_intent(claim,decision,intent.delivery_intent_id,connection=db):
                raise InteractionValidationError('native draft lacks original claim settlement')
            self.bridge.put('native_patrol_authorization',handle,{'delivery_intent_id':intent.delivery_intent_id,
                'claim_id':claim.claim_id,'decision_id':decision.decision_id,
                'content_sha256':_sha(content)},actor.owner_scope,connection=db)
        self.materialize(handle)
        return intent

    def recover_pending(self, *, limit=16, stop_event=None):
        """One bounded original scheduler tick; no model rerun or send loop."""
        if stop_event is not None and stop_event.is_set():return 0
        with self.store.connect() as db:
            rows=db.execute("SELECT m.source FROM memories m JOIN memories a "
                "ON a.kind='native_patrol_authorization' AND a.status='ACTIVE' "
                "AND a.source=m.source AND a.owner_scope=m.owner_scope "
                "JOIN delivery_intents d ON d.delivery_intent_id=json_extract(a.payload_json,'$.delivery_intent_id') "
                "WHERE m.kind='native_patrol_composition' AND m.status='ACTIVE' "
                "AND json_extract(m.payload_json,'$.owner_scope')=? "
                "AND d.owner_scope=? AND d.deployment_id=? AND d.status='AUTHORIZED' "
                "AND NOT EXISTS(SELECT 1 FROM qq_runtime_deliveries q WHERE q.handle_id=m.source) "
                "ORDER BY m.created_at,m.source LIMIT ?",
                (self.bundle.owner_scope,self.bundle.owner_scope,self.bundle.runtime.deployment_id,limit)).fetchall()
        recovered=0
        for row in rows:
            if stop_event is not None and stop_event.is_set():return recovered
            self.materialize(row[0])
            recovered+=1
        with self.store.connect() as db:
            interrupted=db.execute("SELECT m.source,m.payload_json,c.* FROM memories m "
                "JOIN observation_claims c ON c.claim_id=json_extract(m.payload_json,'$.claim.claim_id') "
                "AND c.owner_scope=json_extract(m.payload_json,'$.owner_scope') "
                "WHERE m.kind='native_patrol_composition' AND m.status='ACTIVE' "
                "AND c.deployment_id=? AND c.owner_scope=? AND c.status='ACTIVE' "
                "AND json_extract(m.payload_json,'$.origin_instance_nonce')<>? "
                "ORDER BY m.created_at,m.source LIMIT ?",
                (self.bundle.runtime.deployment_id,self.bundle.owner_scope,self.store.instance_nonce,limit)).fetchall()
        claims=self.bundle.production_interaction.patrol_delivery.claims
        from .r3_interaction_owners import SQLitePatrolDecisionStore
        decisions=SQLitePatrolDecisionStore(self.bundle.runtime.database_path,
            deployment_id=self.bundle.runtime.deployment_id,owner_scope=self.bundle.owner_scope)
        for row in interrupted:
            if stop_event is not None and stop_event.is_set():return recovered
            claim=claims._claim_value(row);handle=row['source']
            receipt=self.bridge.read('native_patrol_r2',claim.claim_id)
            binding=json.loads(row['payload_json'])
            if claims.current(claim.claim_id) is None or receipt is None:
                actor=self._principal(binding)
                self.store.cancel_operation(actor,handle,'Interrupted patrol preparation is no longer current')
                self.surface.qq_runtime_terminal(handle)
                claims.release(claim,'INTERRUPTED_PREPARATION_ENDED')
                recovered+=1
                continue
            with self.store.connect() as db:
                execution=db.execute('SELECT o.status,c.handle_id checkpoint_handle FROM operations o '
                    'LEFT JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope '
                    'WHERE o.handle_id=? AND o.owner_scope=?', (handle,binding['runtime_owner_scope'])).fetchone()
            if (execution is not None and execution['checkpoint_handle'] is not None
                    and execution['status'] in {'accepted','running','waiting'}):
                # Startup may already be restoring this exact checkpoint. The
                # original Runtime owns its epoch and in-flight worker guard.
                # A not-yet-complete draft is not a coordinator rejection.
                self.runtime.recover(handle)
                continue
            decision=ReplyMentionDecision(**receipt['decision'])
            decisions.append_decision(claim,decision)
            if decision.action=='SILENT':
                claims.complete_silent(claim,decision,owner_now=datetime.now(timezone.utc))
            else:
                self.authorize_and_materialize(claim,decision,now=datetime.now(timezone.utc))
            recovered+=1
        return recovered

    def materialize(self,handle):
        binding=self.bridge.binding(handle);actor=self._principal(binding)
        self.bridge.source(handle,authorized=True)
        content=self.bridge.read('native_patrol_draft_content',handle)
        with self.store.connect() as db:
            operation=db.execute('SELECT status,result_json FROM operations WHERE handle_id=?',(handle,)).fetchone()
        if operation['status']!='completed':raise InteractionValidationError('native patrol draft is not complete')
        from backend.qq_runtime_delivery import prepare_runtime_output
        result=json.loads(operation['result_json']);prepared=prepare_runtime_output(self.surface,
            handle,actor,content['body'],result,frozen_plan=content['plan'])
        # The original QQ queue and common effect owner remain the sole send path.
        self.surface.qq_auto_deliver_terminal(handle)
        return prepared
