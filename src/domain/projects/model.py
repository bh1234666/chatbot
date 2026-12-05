"""Pure project/helper retrieval orchestration values for CMP-03."""
from __future__ import annotations
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
import hashlib, json, re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

class ProjectError(Exception):
    def __init__(self, code:str, message:str)->None: super().__init__(message); self.code=code; self.message=message
class ValidationError(ProjectError):
    def __init__(self,message:str)->None: super().__init__("PROJECT_VALIDATION_ERROR",message)
class PermissionDenied(ProjectError):
    def __init__(self)->None: super().__init__("PROJECT_FORBIDDEN","project helper permission denied")
class VersionConflict(ProjectError):
    def __init__(self,message:str="project helper guard mismatch")->None: super().__init__("PROJECT_VERSION_CONFLICT",message)
class IdempotencyConflict(ProjectError):
    def __init__(self)->None: super().__init__("PROJECT_IDEMPOTENCY_CONFLICT","idempotency identity changed")

def exact_string(value:Any,name:str,maximum:int=200)->str:
    if type(value) is not str or not 1<=len(value)<=maximum: raise ValidationError(f"{name} is outside bounds")
    return value
def exact_int(value:Any,name:str,minimum:int=0,maximum:int|None=None)->int:
    if type(value) is not int or value<minimum or maximum is not None and value>maximum: raise ValidationError(f"{name} is outside bounds")
    return value
def exact_hash(value:Any,name:str)->str:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}",value) is None: raise ValidationError(f"{name} must be lowercase SHA-256")
    return value
def exact_time(value:Any,name:str)->datetime:
    if type(value) is not datetime or value.tzinfo is None: raise ValidationError(f"{name} must be aware")
    return value.astimezone(timezone.utc)
def canonical_hash(value:Any)->str:
    try: body=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)
    except (TypeError,ValueError) as exc: raise ValidationError("value is not finite JSON") from exc
    return hashlib.sha256(body.encode()).hexdigest()
def stable_id(prefix:str,*parts:Any)->str: return f"{exact_string(prefix,'prefix',32)}-{canonical_hash(parts)[:40]}"
def canonical_contains(root:str,candidate:str)->bool:
    """Compare canonical absolute paths by segments, never string prefix."""
    exact_string(root,"canonical_workspace_root",1000); exact_string(candidate,"canonical_artifact_path",1000)
    path_type=PureWindowsPath if re.match(r"^[A-Za-z]:[\\/]",root) else PurePosixPath
    root_path,candidate_path=path_type(root),path_type(candidate)
    if not root_path.is_absolute() or not candidate_path.is_absolute(): return False
    if any(part in (".","..") for part in root_path.parts+candidate_path.parts): return False
    try: relative=candidate_path.relative_to(root_path)
    except ValueError: return False
    return bool(relative.parts)

@dataclass(frozen=True,slots=True)
class OwnerScope:
    value:str
    def __post_init__(self)->None:
        exact_string(self.value,"owner_scope",500)
        if self.value.endswith("/") or "//" in self.value: raise ValidationError("owner scope is not canonical")
    def contains(self,other:"OwnerScope")->bool: return type(other) is OwnerScope and (self.value==other.value or other.value.startswith(self.value+"/"))
@dataclass(frozen=True,slots=True)
class Principal:
    principal_id:str; deployment_id:str; owner_scope:OwnerScope; capabilities:frozenset[str]
    def __post_init__(self)->None:
        exact_string(self.principal_id,"principal_id"); exact_string(self.deployment_id,"deployment_id",64)
        if type(self.owner_scope) is not OwnerScope or type(self.capabilities) is not frozenset: raise ValidationError("principal fields use undeclared types")
    def require(self,deployment_id:str,owner_scope:OwnerScope,capability:str)->None:
        if self.deployment_id!=deployment_id or not self.owner_scope.contains(owner_scope) or capability not in self.capabilities: raise PermissionDenied()
@dataclass(frozen=True,slots=True)
class Guard:
    version:int; activation_epoch:int; lease_epoch:int; fencing_token:int
    def __post_init__(self)->None:
        for name in self.__slots__: exact_int(getattr(self,name),name)

class SourceKind(str,Enum):
    PROJECT_DOCUMENT="project_document"; MEMORY_RECORD="memory_record"; KNOWLEDGE_ARTIFACT="knowledge_artifact"; TOOL_LOG="tool_log"
class Classification(str,Enum): ORDINARY="ordinary"; INDEX_REQUIRED="index_required"
class JobState(str,Enum):
    QUEUED="queued"; CLAIMED="claimed"; RUNNING="running"; CHECKPOINTED="checkpointed"; SUCCEEDED="succeeded"; FAILED="failed"; UNKNOWN="unknown"; CANCELED="canceled"
class EffectState(str,Enum): NONE="none"; CONFIRMED_NOT_APPLIED="confirmed_not_applied"; APPLIED="applied"; UNKNOWN="unknown"
TRANSITIONS={
    JobState.QUEUED:frozenset((JobState.CLAIMED,JobState.UNKNOWN,JobState.CANCELED)),
    JobState.CLAIMED:frozenset((JobState.RUNNING,JobState.FAILED,JobState.UNKNOWN,JobState.CANCELED)),
    JobState.RUNNING:frozenset((JobState.CHECKPOINTED,JobState.SUCCEEDED,JobState.FAILED,JobState.UNKNOWN,JobState.CANCELED)),
    JobState.CHECKPOINTED:frozenset((JobState.RUNNING,JobState.FAILED,JobState.UNKNOWN,JobState.CANCELED)),
    JobState.FAILED:frozenset((JobState.QUEUED,)),}

@dataclass(frozen=True,slots=True)
class LargeDocumentPolicy:
    version:int=1; byte_threshold:int=5_242_880; token_threshold:int=100_000; page_threshold:int=200; chunk_threshold:int=1_000; complex_classes:tuple[str,...]=()
    def classify(self,*,byte_count:int,estimated_tokens:int,pages:int,estimated_chunks:int,mime:str)->tuple[Classification,tuple[str,...]]:
        values=(("BYTES",byte_count,self.byte_threshold),("TOKENS",estimated_tokens,self.token_threshold),("PAGES",pages,self.page_threshold),("CHUNKS",estimated_chunks,self.chunk_threshold))
        reasons=tuple(name for name,value,threshold in values if exact_int(value,name.lower())>=threshold); exact_string(mime,"mime")
        if mime in self.complex_classes: reasons+=("COMPLEX_CLASS",)
        return (Classification.INDEX_REQUIRED if reasons else Classification.ORDINARY),reasons

@dataclass(frozen=True,slots=True)
class ClassificationDecisionRequest:
    deployment_id:str; owner_scope:OwnerScope; project_id:str; domain_id:str; source_id:str; correlation_id:str
    byte_count:int; estimated_tokens:int; pages:int; estimated_chunks:int; mime:str
    byte_threshold:int; token_threshold:int; page_threshold:int; chunk_threshold:int
    proposed_decision:Classification; proposed_policy_version:int; proposed_reasons:tuple[str,...]
    def __post_init__(self)->None:
        for name in ("deployment_id","project_id","domain_id","source_id","correlation_id","mime"): exact_string(getattr(self,name),name)
        if type(self.owner_scope) is not OwnerScope or type(self.proposed_decision) is not Classification: raise ValidationError("classification request is not closed")
        for name in ("byte_count","estimated_tokens","pages","estimated_chunks","byte_threshold","token_threshold","page_threshold","chunk_threshold","proposed_policy_version"): exact_int(getattr(self,name),name)
        _reasons(self.proposed_reasons)
@dataclass(frozen=True,slots=True)
class ClassificationDecisionReceipt:
    decision_id:str; request_hash:str; deployment_id:str; owner_scope:OwnerScope; project_id:str; domain_id:str
    source_id:str; correlation_id:str; decision:Classification; policy_version:int; reasons:tuple[str,...]
    def __post_init__(self)->None:
        for name in ("decision_id","deployment_id","project_id","domain_id","source_id","correlation_id"): exact_string(getattr(self,name),name)
        exact_hash(self.request_hash,"request_hash"); exact_int(self.policy_version,"policy_version",1)
        if type(self.owner_scope) is not OwnerScope or type(self.decision) is not Classification: raise ValidationError("classification receipt is not closed")
        _reasons(self.reasons)
def _reasons(value:Any)->None:
    if type(value) is not tuple or len(set(value))!=len(value): raise ValidationError("classification reasons must be a unique tuple")
    for reason in value: exact_string(reason,"classification_reason",64)

@dataclass(frozen=True,slots=True)
class ArtifactVerificationReceipt:
    deployment_id:str; owner_scope:OwnerScope; project_id:str; workspace_root_id:str; artifact_id:str; artifact_version:int
    immutable_ref:str; content_hash:str; canonical_workspace_root:str; canonical_artifact_path:str
    def __post_init__(self)->None:
        for name in ("deployment_id","project_id","workspace_root_id","artifact_id","immutable_ref"): exact_string(getattr(self,name),name,500)
        if type(self.owner_scope) is not OwnerScope: raise ValidationError("artifact owner scope invalid")
        exact_int(self.artifact_version,"artifact_version",1); exact_hash(self.content_hash,"content_hash")
        if self.immutable_ref!=f"artifact:{self.artifact_id}@{self.artifact_version}#sha256:{self.content_hash}": raise ValidationError("artifact reference is not exact")
        if not canonical_contains(self.canonical_workspace_root,self.canonical_artifact_path): raise ValidationError("artifact is outside canonical workspace root")

@dataclass(frozen=True,slots=True)
class ImmutableProjectSource:
    source_id:str; project_id:str; deployment_id:str; owner_scope:OwnerScope; domain_id:str; workspace_root_id:str
    artifact_id:str; artifact_version:int; immutable_ref:str; content_hash:str; mime:str; byte_count:int
    estimated_tokens:int; pages:int; estimated_chunks:int; classification:Classification; classification_policy_version:int
    classification_reasons:tuple[str,...]; correlation_id:str
    def __post_init__(self)->None:
        for name,maximum in (("source_id",200),("project_id",200),("deployment_id",64),("domain_id",80),("workspace_root_id",200),("artifact_id",200),("immutable_ref",500),("mime",200),("correlation_id",200)): exact_string(getattr(self,name),name,maximum)
        if type(self.owner_scope) is not OwnerScope or type(self.classification) is not Classification: raise ValidationError("source scope or classification invalid")
        exact_hash(self.content_hash,"content_hash"); exact_int(self.artifact_version,"artifact_version",1)
        if self.immutable_ref!=f"artifact:{self.artifact_id}@{self.artifact_version}#sha256:{self.content_hash}": raise ValidationError("source reference must exactly match artifact authority")
        for name in ("byte_count","estimated_tokens","pages","estimated_chunks","classification_policy_version"): exact_int(getattr(self,name),name)
        _reasons(self.classification_reasons)

@dataclass(frozen=True,slots=True)
class BuildIndexTask:
    request_id:str; source_id:str; source_version:int; domain_id:str; index_policy_id:str; expected_version:int
    expected_activation_epoch:int; expected_lease_epoch:int; fencing_token:int; deadline_ms:int
    def __post_init__(self)->None:
        exact_string(self.request_id,"request_id",128); exact_string(self.source_id,"source_id"); exact_int(self.source_version,"source_version",1); exact_string(self.domain_id,"domain_id",80); exact_string(self.index_policy_id,"index_policy_id")
        for name in ("expected_version","expected_activation_epoch","expected_lease_epoch","fencing_token"): exact_int(getattr(self,name),name)
        exact_int(self.deadline_ms,"deadline_ms",100,3_600_000)

@dataclass(frozen=True,slots=True)
class SpecializedHelperRequest:
    operation:str; idempotency_key:str; job_id:str; helper_id:str; deployment_id:str; owner_scope:OwnerScope
    project_id:str; domain_id:str; source_id:str; correlation_id:str; feed_receipt:str; workspace_root_id:str
    artifact_id:str; artifact_version:int; immutable_ref:str; content_hash:str; canonical_workspace_root:str
    canonical_artifact_path:str; artifact_handoff_hash:str
    tool_task:BuildIndexTask; guard:Guard; replacement_guard:Guard; state:JobState; effect_state:EffectState
    result_resource_id:str|None=None; citation_refs:tuple[str,...]=(); lease_holder:str|None=None
    lease_expires_at:datetime|None=None; checkpoint_hash:str|None=None
    request_hash:str=field(init=False)
    def __post_init__(self)->None:
        for name in ("operation","idempotency_key","job_id","helper_id","deployment_id","project_id","domain_id","source_id","correlation_id","feed_receipt","workspace_root_id","artifact_id","immutable_ref"): exact_string(getattr(self,name),name,500)
        exact_int(self.artifact_version,"artifact_version",1); exact_hash(self.content_hash,"content_hash")
        if self.immutable_ref!=f"artifact:{self.artifact_id}@{self.artifact_version}#sha256:{self.content_hash}": raise ValidationError("helper artifact reference is not exact")
        if not canonical_contains(self.canonical_workspace_root,self.canonical_artifact_path): raise ValidationError("helper artifact is outside canonical workspace root")
        exact_hash(self.artifact_handoff_hash,"artifact_handoff_hash")
        if type(self.owner_scope) is not OwnerScope or type(self.tool_task) is not BuildIndexTask or type(self.guard) is not Guard or type(self.replacement_guard) is not Guard or type(self.state) is not JobState or type(self.effect_state) is not EffectState: raise ValidationError("specialized helper request is not closed")
        if self.result_resource_id is not None: exact_string(self.result_resource_id,"result_resource_id",500)
        validate_citations(self.citation_refs)
        if self.lease_holder is not None: exact_string(self.lease_holder,"lease_holder")
        if self.lease_expires_at is not None: exact_time(self.lease_expires_at,"lease_expires_at")
        if self.checkpoint_hash is not None: exact_hash(self.checkpoint_hash,"checkpoint_hash")
        values={"operation":self.operation,"idempotency_key":self.idempotency_key,"job_id":self.job_id,
            "helper_id":self.helper_id,"deployment_id":self.deployment_id,"owner_scope":self.owner_scope.value,
            "project_id":self.project_id,"domain_id":self.domain_id,"source_id":self.source_id,
            "correlation_id":self.correlation_id,"feed_receipt":self.feed_receipt,
            "workspace_root_id":self.workspace_root_id,"artifact_id":self.artifact_id,
            "artifact_version":self.artifact_version,"immutable_ref":self.immutable_ref,"content_hash":self.content_hash,
            "canonical_workspace_root":self.canonical_workspace_root,"canonical_artifact_path":self.canonical_artifact_path,
            "artifact_handoff_hash":self.artifact_handoff_hash,"tool_task":asdict(self.tool_task),
            "guard":asdict(self.guard),"replacement_guard":asdict(self.replacement_guard),"state":self.state.value,
            "effect_state":self.effect_state.value,"result_resource_id":self.result_resource_id,
            "citation_refs":self.citation_refs,"lease_holder":self.lease_holder,
            "lease_expires_at":self.lease_expires_at.isoformat() if self.lease_expires_at else None,
            "checkpoint_hash":self.checkpoint_hash}
        object.__setattr__(self,"request_hash",canonical_hash(values))
@dataclass(frozen=True,slots=True)
class SpecializedHelperReceipt:
    operation:str; request_hash:str; job_id:str; helper_id:str; deployment_id:str; owner_scope:OwnerScope
    source_id:str; correlation_id:str; accepted:bool; effect_state:EffectState
    def __post_init__(self)->None:
        for name in ("operation","job_id","helper_id","deployment_id","source_id","correlation_id"): exact_string(getattr(self,name),name)
        exact_hash(self.request_hash,"request_hash")
        if type(self.owner_scope) is not OwnerScope or type(self.accepted) is not bool or type(self.effect_state) is not EffectState: raise ValidationError("specialized helper receipt is not closed")

def validate_citations(value:Any)->tuple[str,...]:
    if type(value) is not tuple or len(value)>256 or len(set(value))!=len(value): raise ValidationError("citation refs must be a unique bounded tuple")
    for ref in value:
        exact_string(ref,"citation_ref",500)
        if not ref.startswith("citation:"): raise ValidationError("citation ref type is invalid")
    return value
@dataclass(frozen=True,slots=True)
class BuildIndexResult:
    job_id:str; helper_id:str; deployment_id:str; owner_scope:OwnerScope; project_id:str; domain_id:str; source_id:str
    correlation_id:str; request_id:str; expected_version:int; expected_activation_epoch:int; expected_lease_epoch:int
    fencing_token:int; source_version:int; index_policy_id:str; deadline_ms:int; feed_receipt:str; workspace_root_id:str
    artifact_id:str; artifact_version:int; immutable_ref:str; content_hash:str; artifact_handoff_hash:str
    tool_request_hash:str; state:JobState; effect_state:EffectState; result_resource_id:str|None
    citation_refs:tuple[str,...]; checkpoint_hash:str
    def __post_init__(self)->None:
        for name in ("job_id","helper_id","deployment_id","project_id","domain_id","source_id","correlation_id","request_id","index_policy_id","feed_receipt","workspace_root_id","artifact_id","immutable_ref"): exact_string(getattr(self,name),name,500)
        if type(self.owner_scope) is not OwnerScope or self.state not in (JobState.SUCCEEDED,JobState.FAILED,JobState.UNKNOWN): raise ValidationError("build result is not closed terminal state")
        if type(self.effect_state) is not EffectState: raise ValidationError("build effect state invalid")
        for name in ("expected_version","expected_activation_epoch","expected_lease_epoch","fencing_token"): exact_int(getattr(self,name),name)
        exact_int(self.source_version,"source_version",1); exact_int(self.artifact_version,"artifact_version",1)
        exact_int(self.deadline_ms,"deadline_ms",100,3_600_000); exact_hash(self.content_hash,"content_hash")
        exact_hash(self.artifact_handoff_hash,"artifact_handoff_hash"); exact_hash(self.tool_request_hash,"tool_request_hash")
        if self.immutable_ref!=f"artifact:{self.artifact_id}@{self.artifact_version}#sha256:{self.content_hash}": raise ValidationError("build result artifact reference is not exact")
        exact_hash(self.checkpoint_hash,"checkpoint_hash"); validate_citations(self.citation_refs)
        if self.result_resource_id is not None: exact_string(self.result_resource_id,"result_resource_id",500)
        if self.state is JobState.SUCCEEDED and (self.effect_state is not EffectState.APPLIED or self.result_resource_id is None): raise ValidationError("successful build result must be applied and addressable")
        if self.state is JobState.FAILED and self.effect_state is not EffectState.CONFIRMED_NOT_APPLIED: raise ValidationError("failed build must confirm no effect")
        if self.state is JobState.UNKNOWN and self.effect_state is not EffectState.UNKNOWN: raise ValidationError("unknown build must retain unknown effect")

@dataclass(frozen=True,slots=True)
class HelperBuildJob:
    job_id:str; helper_id:str; deployment_id:str; owner_scope:OwnerScope; project_id:str; source:ImmutableProjectSource
    artifact_verification:ArtifactVerificationReceipt; feed_receipt:str; artifact_handoff_hash:str; tool_task:BuildIndexTask; state:JobState; effect_state:EffectState
    version:int; activation_epoch:int; lease_epoch:int; fencing_token:int; attempt:int; lease_holder:str|None
    lease_expires_at:datetime|None; checkpoint_hash:str|None; result_resource_id:str|None; citation_refs:tuple[str,...]
    created_at:datetime; updated_at:datetime
    def __post_init__(self)->None:
        for name in ("job_id","helper_id","deployment_id","project_id","feed_receipt"): exact_string(getattr(self,name),name,500)
        if type(self.owner_scope) is not OwnerScope or type(self.source) is not ImmutableProjectSource or type(self.artifact_verification) is not ArtifactVerificationReceipt or type(self.tool_task) is not BuildIndexTask or type(self.state) is not JobState or type(self.effect_state) is not EffectState: raise ValidationError("job closed values invalid")
        if self.deployment_id!=self.source.deployment_id or self.owner_scope!=self.source.owner_scope or self.project_id!=self.source.project_id or self.source.classification is not Classification.INDEX_REQUIRED or self.tool_task.source_id!=self.source.source_id or self.tool_task.source_version!=self.source.artifact_version or self.tool_task.domain_id!=self.source.domain_id or self.artifact_verification.deployment_id!=self.deployment_id or self.artifact_verification.owner_scope!=self.owner_scope or self.artifact_verification.project_id!=self.project_id or self.artifact_verification.workspace_root_id!=self.source.workspace_root_id or self.artifact_verification.artifact_id!=self.source.artifact_id or self.artifact_verification.artifact_version!=self.source.artifact_version or self.artifact_verification.immutable_ref!=self.source.immutable_ref or self.artifact_verification.content_hash!=self.source.content_hash: raise ValidationError("explicit build job identity or classification mismatch")
        exact_hash(self.artifact_handoff_hash,"artifact_handoff_hash")
        for name in ("version","activation_epoch","lease_epoch","fencing_token"): exact_int(getattr(self,name),name)
        exact_int(self.attempt,"attempt",1,5); exact_time(self.created_at,"created_at"); exact_time(self.updated_at,"updated_at")
        if self.lease_holder is not None: exact_string(self.lease_holder,"lease_holder")
        if self.lease_expires_at is not None: exact_time(self.lease_expires_at,"lease_expires_at")
        if (self.lease_holder is None)!=(self.lease_expires_at is None): raise ValidationError("lease identity is incomplete")
        if self.checkpoint_hash is not None: exact_hash(self.checkpoint_hash,"checkpoint_hash")
        if self.result_resource_id is not None: exact_string(self.result_resource_id,"result_resource_id",500)
        validate_citations(self.citation_refs)
    @property
    def guard(self)->Guard: return Guard(self.version,self.activation_epoch,self.lease_epoch,self.fencing_token)
    def transition(self,target:JobState,expected:Guard,now:datetime,*,lease_holder:str|None=None,lease_expires_at:datetime|None=None,checkpoint_hash:str|None=None,result_resource_id:str|None=None,citation_refs:tuple[str,...]=(),effect_state:EffectState|None=None)->"HelperBuildJob":
        if expected!=self.guard or target not in TRANSITIONS.get(self.state,frozenset()): raise VersionConflict()
        if target is JobState.CLAIMED:
            exact_string(lease_holder,"lease_holder"); exact_time(lease_expires_at,"lease_expires_at")
            if lease_expires_at<=exact_time(now,"now"): raise ValidationError("claim lease must expire in the future")
        elif lease_holder is not None or lease_expires_at is not None: raise ValidationError("only claim may replace lease identity")
        if target in (JobState.RUNNING,JobState.CHECKPOINTED) and (self.lease_holder is None
                or self.lease_expires_at is None or self.lease_expires_at<=exact_time(now,"now")):
            raise VersionConflict("active helper lease required")
        if checkpoint_hash is not None: exact_hash(checkpoint_hash,"checkpoint_hash")
        new_version=self.version+1; new_lease=self.lease_epoch+(1 if target is JobState.CLAIMED else 0); new_fence=self.fencing_token+(1 if target is JobState.CLAIMED else 0); new_task=self.tool_task
        if target is JobState.RUNNING: new_task=replace(new_task,expected_version=new_version,expected_activation_epoch=self.activation_epoch,expected_lease_epoch=new_lease,fencing_token=new_fence)
        clear=target in (JobState.SUCCEEDED,JobState.FAILED,JobState.UNKNOWN,JobState.CANCELED,JobState.QUEUED)
        return replace(self,state=target,effect_state=effect_state or self.effect_state,version=new_version,lease_epoch=new_lease,fencing_token=new_fence,attempt=self.attempt+(1 if target is JobState.QUEUED else 0),lease_holder=None if clear else (lease_holder or self.lease_holder),lease_expires_at=None if clear else (lease_expires_at or self.lease_expires_at),checkpoint_hash=checkpoint_hash or self.checkpoint_hash,result_resource_id=result_resource_id or self.result_resource_id,citation_refs=citation_refs or self.citation_refs,tool_task=new_task,updated_at=exact_time(now,"now"))

@dataclass(frozen=True,slots=True)
class JobResponse:
    job_id:str; helper_id:str; state:str; version:int; deployment_id:str; owner_scope:str; source_id:str
    result_resource_id:str|None; citation_refs:tuple[str,...]; fingerprint:str
    def __post_init__(self)->None:
        for name in ("job_id","helper_id","deployment_id","owner_scope","source_id"): exact_string(getattr(self,name),name,500)
        if self.state not in {item.value for item in JobState}|{"registered"}: raise ValidationError("response state invalid")
        exact_int(self.version,"version",1); validate_citations(self.citation_refs); exact_hash(self.fingerprint,"fingerprint")
        if self.result_resource_id is not None: exact_string(self.result_resource_id,"result_resource_id",500)
        values={"job_id":self.job_id,"helper_id":self.helper_id,"state":self.state,"version":self.version,"deployment_id":self.deployment_id,"owner_scope":self.owner_scope,"source_id":self.source_id,"result_resource_id":self.result_resource_id,"citation_refs":self.citation_refs}
        if self.fingerprint!=canonical_hash(values): raise ValidationError("response fingerprint mismatch")
@dataclass(frozen=True,slots=True)
class IdempotencyRecord:
    principal_id:str; deployment_id:str; owner_scope:OwnerScope; key:str; operation:str; resource_id:str; request_hash:str; response:JobResponse
    def __post_init__(self)->None:
        for name in ("principal_id","deployment_id","key","operation","resource_id"): exact_string(getattr(self,name),name,500)
        exact_hash(self.request_hash,"request_hash")
        if type(self.owner_scope) is not OwnerScope or type(self.response) is not JobResponse: raise ValidationError("idempotency record is not closed")
    def matches(self,*,principal:Principal,operation:str,resource_id:str,request_hash:str)->bool:
        return self.principal_id==principal.principal_id and self.deployment_id==principal.deployment_id and self.owner_scope==principal.owner_scope and self.operation==operation and self.resource_id==resource_id and self.request_hash==request_hash
