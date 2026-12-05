"""Project source handoff and explicit retrieval-index helper orchestration."""
from __future__ import annotations
from dataclasses import asdict
from typing import Mapping
from src.domain.projects import *
from .ports import *

class ProjectAgentHelperService:
    def __init__(self,*,unit_of_work:ProjectUnitOfWorkPort,artifacts:ImmutableArtifactPort,
                 classification:RetrievalClassificationDecisionPort,source_feed:RetrievalSourceFeedPort,
                 helpers:SpecializedHelperPort,build_tool:BuildIndexToolPort,clock:ProjectClockPort,
                 audit:ProjectAuditPort|None=None,policy:LargeDocumentPolicy|None=None)->None:
        if any(value is None for value in (unit_of_work,artifacts,classification,source_feed,helpers,build_tool,clock)):
            raise ValidationError("all project helper spec ports are required")
        self._uow=unit_of_work; self._artifacts=artifacts; self._classification=classification
        self._feed=source_feed; self._helpers=helpers; self._tool=build_tool; self._clock=clock
        self._audit=audit; self._policy=policy or LargeDocumentPolicy()

    def _now(self): return exact_time(self._clock.now(),"clock.now")
    @staticmethod
    def _response(job:HelperBuildJob)->JobResponse:
        values={"job_id":job.job_id,"helper_id":job.helper_id,"state":job.state.value,"version":job.version,
            "deployment_id":job.deployment_id,"owner_scope":job.owner_scope.value,"source_id":job.source.source_id,
            "result_resource_id":job.result_resource_id,"citation_refs":job.citation_refs}
        return JobResponse(**values,fingerprint=canonical_hash(values))
    @staticmethod
    def _registered(source:ImmutableProjectSource,feed_receipt:str)->JobResponse:
        values={"job_id":stable_id("handoff",source.source_id),"helper_id":"automatic-source-feed",
            "state":"registered","version":1,"deployment_id":source.deployment_id,"owner_scope":source.owner_scope.value,
            "source_id":source.source_id,"result_resource_id":feed_receipt,"citation_refs":()}
        return JobResponse(**values,fingerprint=canonical_hash(values))
    @staticmethod
    def _replay(tx,principal,key,operation,resource_id,request_hash):
        prior=tx.idempotency(principal_id=principal.principal_id,key=key)
        if prior is None: return None
        if type(prior) is not IdempotencyRecord or not prior.matches(principal=principal,operation=operation,resource_id=resource_id,request_hash=request_hash):
            raise IdempotencyConflict()
        return prior.response
    @staticmethod
    def _project(tx,principal,project_id,workspace_root_id):
        authority=tx.project_authority(deployment_id=principal.deployment_id,owner_scope=principal.owner_scope,project_id=project_id)
        if authority is None or authority.get("workspace_root_id")!=workspace_root_id or authority.get("status")!="active": raise PermissionDenied()
        return authority
    @staticmethod
    def _decision_hash(value:ClassificationDecisionRequest)->str:
        return canonical_hash({name:(item.value if isinstance(item,Enum) else item.value if type(item) is OwnerScope else item)
            for name,item in asdict(value).items()})
    @staticmethod
    def _assert_decision(request:ClassificationDecisionRequest,receipt:ClassificationDecisionReceipt)->None:
        if type(receipt) is not ClassificationDecisionReceipt or receipt.request_hash!=ProjectAgentHelperService._decision_hash(request) or (
            receipt.deployment_id,receipt.owner_scope,receipt.project_id,receipt.domain_id,receipt.source_id,receipt.correlation_id)!=(
            request.deployment_id,request.owner_scope,request.project_id,request.domain_id,request.source_id,request.correlation_id):
            raise VersionConflict("authoritative classification receipt identity mismatch")
    @staticmethod
    def _assert_artifact(receipt:ArtifactVerificationReceipt,*,principal,project_id,workspace_root_id,artifact_id,artifact_version,immutable_ref,content_hash)->None:
        if type(receipt) is not ArtifactVerificationReceipt or (receipt.deployment_id,receipt.owner_scope,receipt.project_id,
            receipt.workspace_root_id,receipt.artifact_id,receipt.artifact_version,receipt.immutable_ref,receipt.content_hash)!=(
            principal.deployment_id,principal.owner_scope,project_id,workspace_root_id,artifact_id,artifact_version,immutable_ref,content_hash):
            raise PermissionDenied()

    def register_project_document(self,*,principal:Principal,project_id:str,workspace_root_id:str,artifact_id:str,
        artifact_version:int,immutable_ref:str,content_hash:str,mime:str,byte_count:int,estimated_tokens:int,pages:int,
        estimated_chunks:int,domain_id:str,correlation_id:str,idempotency_key:str,index_policy_id:str="default",
        deadline_ms:int=3_600_000)->JobResponse:
        principal.require(principal.deployment_id,principal.owner_scope,"projects.write")
        proposed,reasons=self._policy.classify(byte_count=byte_count,estimated_tokens=estimated_tokens,pages=pages,
            estimated_chunks=estimated_chunks,mime=mime)
        source_id=stable_id("src",principal.deployment_id,principal.owner_scope.value,project_id,artifact_id,artifact_version,content_hash)
        decision_request=ClassificationDecisionRequest(principal.deployment_id,principal.owner_scope,project_id,domain_id,
            source_id,correlation_id,byte_count,estimated_tokens,pages,estimated_chunks,mime,self._policy.byte_threshold,
            self._policy.token_threshold,self._policy.page_threshold,self._policy.chunk_threshold,proposed,self._policy.version,reasons)
        request_hash=canonical_hash({"operation":"project_document.register","decision_request":self._decision_hash(decision_request),
            "workspace_root_id":workspace_root_id,"artifact_id":artifact_id,"artifact_version":artifact_version,
            "immutable_ref":immutable_ref,"content_hash":content_hash,"index_policy_id":index_policy_id,"deadline_ms":deadline_ms})
        with self._uow as tx:
            self._project(tx,principal,project_id,workspace_root_id)
            replay=self._replay(tx,principal,idempotency_key,"project_document.register",source_id,request_hash)
            if replay is not None: return replay
            verification=self._artifacts.verify(deployment_id=principal.deployment_id,owner_scope=principal.owner_scope,
                project_id=project_id,workspace_root_id=workspace_root_id,artifact_id=artifact_id,
                artifact_version=artifact_version,immutable_ref=immutable_ref,content_hash=content_hash)
            self._assert_artifact(verification,principal=principal,project_id=project_id,workspace_root_id=workspace_root_id,
                artifact_id=artifact_id,artifact_version=artifact_version,immutable_ref=immutable_ref,content_hash=content_hash)
            decision=self._classification.decide(decision_request); self._assert_decision(decision_request,decision)
            source=ImmutableProjectSource(source_id,project_id,principal.deployment_id,principal.owner_scope,domain_id,
                workspace_root_id,artifact_id,artifact_version,immutable_ref,content_hash,mime,byte_count,estimated_tokens,
                pages,estimated_chunks,decision.decision,decision.policy_version,decision.reasons,correlation_id)
            feed={"event_id":stable_id("evt",source_id,artifact_version),"event_version":1,"deployment_id":principal.deployment_id,
                "owner_scope":principal.owner_scope.value,"domain_id":domain_id,"source_id":source_id,"source_kind":"project_document",
                "source_version":artifact_version,"content_hash":content_hash,"operation":"committed","watermark":artifact_version,
                "correlation_id":correlation_id,"operation_id":"","event_type":"project.document.committed","tool_id":"",
                "event_sequence":0,"record_hash":content_hash,"retention_state":"retained","classification_request_hash":decision.request_hash,
                "classification_decision":decision.decision.value,"classification_policy_version":decision.policy_version,
                "classification_reasons":decision.reasons,"byte_count":byte_count,"estimated_tokens":estimated_tokens,"pages":pages,
                "estimated_chunks":estimated_chunks,"byte_threshold":self._policy.byte_threshold,"token_threshold":self._policy.token_threshold,
                "page_threshold":self._policy.page_threshold,"chunk_threshold":self._policy.chunk_threshold}
            feed_receipt=self._feed.publish(feed); exact_string(feed_receipt,"feed_receipt",500)
            tx.save_classification_decision(decision)
            if decision.decision is Classification.ORDINARY:
                response=self._registered(source,feed_receipt)
                tx.save_idempotency(IdempotencyRecord(principal.principal_id,principal.deployment_id,principal.owner_scope,
                    idempotency_key,"project_document.register",source_id,request_hash,response))
                tx.append_event(stream_id=f"project:{project_id}",event_type="project.source.handed_off",correlation_id=correlation_id,
                    fields={"source_id":source_id,"decision_id":decision.decision_id,"explicit_builder":False})
                tx.commit(); return response
            helper_id=stable_id("helper",source_id,"retrieval_index_builder"); job_id=stable_id("job",source_id,idempotency_key,"build_index")
            task=BuildIndexTask(correlation_id,source_id,artifact_version,domain_id,index_policy_id,0,1,0,0,deadline_ms)
            handoff={"deployment_id":principal.deployment_id,"owner_scope":principal.owner_scope.value,"project_id":project_id,
                "domain_id":domain_id,"workspace_root_id":workspace_root_id,"artifact_id":artifact_id,"artifact_version":artifact_version,
                "immutable_ref":immutable_ref,"content_hash":content_hash,"source_id":source_id,"correlation_id":correlation_id,
                "feed_receipt":feed_receipt,"canonical_workspace_root":verification.canonical_workspace_root,
                "canonical_artifact_path":verification.canonical_artifact_path}
            handoff_hash=canonical_hash(handoff); now=self._now()
            job=HelperBuildJob(job_id,helper_id,principal.deployment_id,principal.owner_scope,project_id,source,verification,
                feed_receipt,handoff_hash,task,JobState.QUEUED,EffectState.NONE,1,1,0,0,1,None,None,None,None,(),now,now)
            helper_request=self._helper_request(job,"create",idempotency_key)
            self._assert_helper(helper_request,self._helpers.create(helper_request))
            tx.save_job_cas(expected=None,replacement=job); response=self._response(job)
            tx.save_idempotency(IdempotencyRecord(principal.principal_id,principal.deployment_id,principal.owner_scope,
                idempotency_key,"project_document.register",source_id,request_hash,response))
            tx.append_event(stream_id=f"project-helper:{job_id}",event_type="project.index_helper.queued",correlation_id=correlation_id,
                fields={"job_id":job_id,"source_id":source_id,"decision_id":decision.decision_id,"policy_version":decision.policy_version})
            tx.commit(); return response

    def publish_ordinary_source(self,*,principal:Principal,fields:Mapping[str,str|int|bool])->str:
        required={"event_id","event_version","deployment_id","owner_scope","domain_id","source_id","source_kind","source_version",
            "content_hash","operation","watermark","correlation_id","operation_id","event_type","tool_id","event_sequence","record_hash","retention_state"}
        if type(fields) is not dict or set(fields)!=required: raise ValidationError("ordinary source feed must match PORT-RAG-01 exactly")
        if fields.get("source_kind") not in {"memory_record","knowledge_artifact","tool_log"}: raise ValidationError("ordinary automatic source kind is invalid")
        if fields.get("deployment_id")!=principal.deployment_id or fields.get("owner_scope")!=principal.owner_scope.value: raise PermissionDenied()
        principal.require(principal.deployment_id,principal.owner_scope,"projects.write")
        if fields["source_kind"]=="tool_log" and any(not fields[key] for key in ("operation_id","event_type","tool_id","correlation_id","record_hash")): raise ValidationError("raw tool-log feed requires exact immutable identities")
        return self._feed.publish(fields)

    @staticmethod
    def _helper_request(job:HelperBuildJob,operation:str,key:str,*,expected_job:HelperBuildJob|None=None,
                        checkpoint_hash:str|None=None)->SpecializedHelperRequest:
        verified=job.artifact_verification
        prior=expected_job or job
        return SpecializedHelperRequest(operation,key,job.job_id,job.helper_id,job.deployment_id,job.owner_scope,
            job.project_id,job.source.domain_id,job.source.source_id,job.source.correlation_id,job.feed_receipt,
            job.source.workspace_root_id,job.source.artifact_id,job.source.artifact_version,job.source.immutable_ref,
            job.source.content_hash,verified.canonical_workspace_root,verified.canonical_artifact_path,job.artifact_handoff_hash,
            job.tool_task,prior.guard,job.guard,job.state,job.effect_state,job.result_resource_id,job.citation_refs,
            prior.lease_holder,prior.lease_expires_at,checkpoint_hash)
    @staticmethod
    def _assert_helper(request:SpecializedHelperRequest,receipt:SpecializedHelperReceipt)->None:
        if type(receipt) is not SpecializedHelperReceipt or not receipt.accepted or (
            receipt.operation,receipt.request_hash,receipt.job_id,receipt.helper_id,receipt.deployment_id,receipt.owner_scope,
            receipt.source_id,receipt.correlation_id)!=(request.operation,request.request_hash,request.job_id,request.helper_id,
            request.deployment_id,request.owner_scope,request.source_id,request.correlation_id):
            raise VersionConflict("specialized helper receipt identity mismatch")
    def _helper_call(self,action:str,request:SpecializedHelperRequest)->SpecializedHelperReceipt:
        return getattr(self._helpers,action)(request)

    def claim(self,*,principal:Principal,job_id:str,expected:Guard,idempotency_key:str,lease_holder:str,lease_expires_at)->JobResponse:
        return self._transition(principal,job_id,expected,JobState.CLAIMED,"claim",idempotency_key,"project.index_helper.claimed",lease_holder=lease_holder,lease_expires_at=lease_expires_at)
    def start(self,*,principal:Principal,job_id:str,expected:Guard,idempotency_key:str,lease_holder:str)->JobResponse:
        return self._transition(principal,job_id,expected,JobState.RUNNING,"run",idempotency_key,"project.index_helper.started",
            worker_lease_holder=lease_holder,require_active_lease=True)
    def cancel(self,*,principal:Principal,job_id:str,expected:Guard,idempotency_key:str,lease_holder:str|None=None)->JobResponse:
        return self._transition(principal,job_id,expected,JobState.CANCELED,"terminal",idempotency_key,
            "project.index_helper.canceled",worker_lease_holder=lease_holder,authoritative_cancel=True,
            effect_state=EffectState.UNKNOWN)
    def checkpoint(self,*,principal:Principal,job_id:str,expected:Guard,checkpoint_hash:str,idempotency_key:str,lease_holder:str)->JobResponse:
        return self._transition(principal,job_id,expected,JobState.CHECKPOINTED,"checkpoint",idempotency_key,
            "project.index_helper.checkpointed",worker_lease_holder=lease_holder,require_active_lease=True,
            checkpoint_hash=checkpoint_hash)
    def retry(self,*,principal:Principal,job_id:str,expected:Guard,idempotency_key:str)->JobResponse:
        with self._uow as tx: current=tx.job(job_id)
        if current is None or current.state is not JobState.FAILED or current.effect_state is not EffectState.CONFIRMED_NOT_APPLIED or current.attempt>=5: raise VersionConflict("job is not safely retryable")
        return self._transition(principal,job_id,expected,JobState.QUEUED,"create",idempotency_key,"project.index_helper.retried",effect_state=EffectState.NONE)
    def _transition(self,principal,job_id,expected,target,action,idempotency_key,event_type,*,
                    worker_lease_holder=None,require_active_lease=False,authoritative_cancel=False,
                    _with_replay=False,**kwargs):
        if type(expected) is not Guard: raise ValidationError("expected guard is required")
        operation=f"project.index_helper.{action}"
        request_hash=canonical_hash({"operation":operation,"job_id":job_id,"expected":asdict(expected),"target":target.value,
            "checkpoint_hash":kwargs.get("checkpoint_hash"),"lease_holder":kwargs.get("lease_holder"),
            "lease_expires_at":kwargs.get("lease_expires_at").isoformat() if kwargs.get("lease_expires_at") else None,
            "effect_state":kwargs.get("effect_state").value if kwargs.get("effect_state") else None,
            "worker_lease_holder":worker_lease_holder})
        with self._uow as tx:
            replay=self._replay(tx,principal,idempotency_key,operation,job_id,request_hash)
            if replay is not None: return (replay,True) if _with_replay else replay
            job=tx.job(job_id)
            if job is None: raise VersionConflict("job not found")
            principal.require(job.deployment_id,job.owner_scope,"projects.write")
            now=self._now()
            lease_required=require_active_lease or authoritative_cancel and job.state is not JobState.QUEUED
            if lease_required and (type(worker_lease_holder) is not str or worker_lease_holder!=job.lease_holder
                    or job.lease_expires_at is None or job.lease_expires_at<=now):
                raise VersionConflict("active helper lease holder required")
            changed=job.transition(target,expected,now,**kwargs)
            helper_request=self._helper_request(changed,action,idempotency_key,expected_job=job,
                checkpoint_hash=changed.checkpoint_hash)
            receipt=self._helper_call(action,helper_request); self._assert_helper(helper_request,receipt)
            if authoritative_cancel:
                if receipt.effect_state is EffectState.CONFIRMED_NOT_APPLIED:
                    changed=job.transition(JobState.CANCELED,expected,now,effect_state=EffectState.CONFIRMED_NOT_APPLIED)
                else:
                    changed=job.transition(JobState.UNKNOWN,expected,now,
                        checkpoint_hash=kwargs.get("checkpoint_hash") or canonical_hash({"job_id":job_id,"cancel_effect":receipt.effect_state.value}),
                        effect_state=receipt.effect_state)
            elif target in (JobState.SUCCEEDED,JobState.FAILED,JobState.UNKNOWN,JobState.CANCELED) and receipt.effect_state is not changed.effect_state:
                raise VersionConflict("helper terminal effect mismatch")
            tx.save_job_cas(expected=job,replacement=changed); response=self._response(changed)
            tx.save_idempotency(IdempotencyRecord(principal.principal_id,principal.deployment_id,principal.owner_scope,
                idempotency_key,operation,job_id,request_hash,response))
            actual_event_type="project.index_helper.cancel_unknown" if authoritative_cancel and changed.state is JobState.UNKNOWN else event_type
            tx.append_event(stream_id=f"project-helper:{job_id}",event_type=actual_event_type,correlation_id=job.source.correlation_id,
                fields={"job_id":job_id,"version":changed.version,"state":changed.state.value,"request_hash":request_hash})
            tx.commit(); return (response,False) if _with_replay else response

    @staticmethod
    def _result_matches(job:HelperBuildJob,result:BuildIndexResult)->bool:
        task=job.tool_task
        return type(result) is BuildIndexResult and (result.job_id,result.helper_id,result.deployment_id,result.owner_scope,
            result.project_id,result.domain_id,result.source_id,result.correlation_id,result.request_id,result.expected_version,
            result.expected_activation_epoch,result.expected_lease_epoch,result.fencing_token,result.source_version,
            result.index_policy_id,result.deadline_ms,result.feed_receipt,result.workspace_root_id,result.artifact_id,
            result.artifact_version,result.immutable_ref,result.content_hash,result.artifact_handoff_hash)==(
            job.job_id,job.helper_id,job.deployment_id,job.owner_scope,job.project_id,job.source.domain_id,
            job.source.source_id,job.source.correlation_id,task.request_id,task.expected_version,task.expected_activation_epoch,
            task.expected_lease_epoch,task.fencing_token,task.source_version,task.index_policy_id,task.deadline_ms,
            job.feed_receipt,job.source.workspace_root_id,job.source.artifact_id,job.source.artifact_version,
            job.source.immutable_ref,job.source.content_hash,job.artifact_handoff_hash)
    @staticmethod
    def _tool_request_hash(job:HelperBuildJob,handoff:Mapping[str,str|int])->str:
        return canonical_hash({"job_id":job.job_id,"helper_id":job.helper_id,"deployment_id":job.deployment_id,
            "owner_scope":job.owner_scope.value,"project_id":job.project_id,"domain_id":job.source.domain_id,
            "source_id":job.source.source_id,"correlation_id":job.source.correlation_id,"feed_receipt":job.feed_receipt,
            "artifact_handoff_hash":job.artifact_handoff_hash,"artifact_handoff":handoff,"task":asdict(job.tool_task)})
    def invoke_claimed_build(self,*,principal:Principal,job_id:str,expected:Guard,idempotency_key:str,lease_holder:str)->JobResponse:
        start_key=stable_id("idem",idempotency_key,"start"); terminal_key=stable_id("idem",idempotency_key,"terminal")
        running,replayed=self._transition(principal,job_id,expected,JobState.RUNNING,"run",start_key,
            "project.index_helper.started",worker_lease_holder=lease_holder,require_active_lease=True,_with_replay=True)
        if replayed: return running
        with self._uow as tx: job=tx.job(job_id)
        if job is None or job.state is not JobState.RUNNING or running.version!=job.version: raise VersionConflict()
        verified=job.artifact_verification
        handoff={"deployment_id":job.deployment_id,"owner_scope":job.owner_scope.value,"project_id":job.project_id,
            "domain_id":job.source.domain_id,"source_id":job.source.source_id,"correlation_id":job.source.correlation_id,
            "workspace_root_id":job.source.workspace_root_id,"artifact_id":job.source.artifact_id,
            "artifact_version":job.source.artifact_version,"immutable_ref":job.source.immutable_ref,
            "content_hash":job.source.content_hash,"feed_receipt":job.feed_receipt,
            "canonical_workspace_root":verified.canonical_workspace_root,"canonical_artifact_path":verified.canonical_artifact_path}
        if canonical_hash(handoff)!=job.artifact_handoff_hash: raise VersionConflict("artifact handoff hash changed")
        tool_request_hash=self._tool_request_hash(job,handoff)
        try:
            result=self._tool.invoke(job.tool_task,job_id=job.job_id,helper_id=job.helper_id,deployment_id=job.deployment_id,
                owner_scope=job.owner_scope,project_id=job.project_id,domain_id=job.source.domain_id,
                source_id=job.source.source_id,correlation_id=job.source.correlation_id,feed_receipt=job.feed_receipt,
                artifact_handoff_hash=job.artifact_handoff_hash,tool_request_hash=tool_request_hash,
                artifact_handoff=handoff)
            if not self._result_matches(job,result) or result.tool_request_hash!=tool_request_hash:
                raise ValidationError("build-index tool result identity mismatch")
        except Exception as exc:
            checkpoint_hash=canonical_hash({"job_id":job_id,"guard":asdict(job.guard),"exception_type":type(exc).__name__,"effect":"unknown"})
            return self._transition(principal,job_id,job.guard,JobState.UNKNOWN,"terminal",terminal_key,
                "project.index_helper.unknown",worker_lease_holder=lease_holder,require_active_lease=True,
                checkpoint_hash=checkpoint_hash,effect_state=EffectState.UNKNOWN)
        return self._transition(principal,job_id,job.guard,result.state,"terminal",terminal_key,
            f"project.index_helper.{result.state.value}",worker_lease_holder=lease_holder,require_active_lease=True,
            checkpoint_hash=result.checkpoint_hash,
            result_resource_id=result.result_resource_id,citation_refs=result.citation_refs,effect_state=result.effect_state)

    def recover(self,*,principal:Principal,jobs:tuple[HelperBuildJob,...],limit:int=100)->tuple[JobResponse,...]:
        exact_int(limit,"limit",1,100)
        if type(jobs) is not tuple or len(jobs)>limit: raise ValidationError("recovery batch exceeds limit")
        now=self._now(); results=[]
        for supplied in jobs:
            if type(supplied) is not HelperBuildJob: raise ValidationError("recovery job is not closed")
            principal.require(supplied.deployment_id,supplied.owner_scope,"projects.write")
            if supplied.state not in (JobState.CLAIMED,JobState.RUNNING,JobState.CHECKPOINTED) or supplied.lease_expires_at is None or supplied.lease_expires_at>now: continue
            with self._uow as tx: current=tx.job(supplied.job_id)
            if current!=supplied: continue
            key=stable_id("recover",supplied.job_id,supplied.lease_epoch); request_hash=canonical_hash({"operation":"reconcile","job_id":supplied.job_id,"guard":asdict(supplied.guard)})
            request=self._helper_request(supplied,"reconcile",key,checkpoint_hash=supplied.checkpoint_hash)
            receipt=self._helpers.reconcile(request); self._assert_helper(request,receipt)
            effect=receipt.effect_state
            target=JobState.FAILED if effect is EffectState.CONFIRMED_NOT_APPLIED else JobState.UNKNOWN
            if effect is EffectState.APPLIED: effect=EffectState.UNKNOWN
            try:
                results.append(self._transition(principal,supplied.job_id,supplied.guard,target,"terminal",key,
                    "project.index_helper.recovered",checkpoint_hash=supplied.checkpoint_hash or canonical_hash({"job_id":supplied.job_id,"recovery":"lease_expired"}),effect_state=effect))
            except VersionConflict: continue
        return tuple(results)
