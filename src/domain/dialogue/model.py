"""Closed DialogueContext values; dependency execution is declared through application ports."""
from __future__ import annotations
from dataclasses import asdict,dataclass,replace
from datetime import datetime, timezone
from enum import Enum
import hashlib, json, math, re
from typing import Any

class DialogueError(Exception):
    def __init__(self,code:str,message:str)->None: super().__init__(message); self.code=code
class ValidationError(DialogueError):
    def __init__(self,message:str)->None: super().__init__("DIALOGUE_VALIDATION",message)
class PermissionDenied(DialogueError):
    def __init__(self)->None: super().__init__("DIALOGUE_FORBIDDEN","dialogue authority denied")
class VersionConflict(DialogueError):
    def __init__(self,message:str="dialogue guard mismatch")->None: super().__init__("DIALOGUE_CONFLICT",message)
class IdempotencyConflict(DialogueError):
    def __init__(self)->None: super().__init__("DIALOGUE_IDEMPOTENCY_CONFLICT","idempotency identity changed")

def text(value:Any,name:str,maximum:int=500)->str:
    if type(value) is not str or not 1<=len(value)<=maximum: raise ValidationError(f"{name} outside bounds")
    return value
def integer(value:Any,name:str,minimum:int=0,maximum:int|None=None)->int:
    if type(value) is not int or value<minimum or maximum is not None and value>maximum: raise ValidationError(f"{name} outside bounds")
    return value
def digest(value:Any,name:str)->str:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}",value) is None: raise ValidationError(f"{name} must be lowercase sha256")
    return value
def instant(value:Any,name:str)->datetime:
    if type(value) is not datetime or value.tzinfo is None: raise ValidationError(f"{name} must be aware")
    return value.astimezone(timezone.utc)
def canonical_hash(value:Any)->str:
    try: encoded=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    except (TypeError,ValueError) as exc: raise ValidationError("non-canonical value") from exc
    return hashlib.sha256(encoded).hexdigest()

@dataclass(frozen=True,slots=True)
class OwnerScope:
    value:str
    def __post_init__(self)->None: text(self.value,"owner_scope")
    def contains(self,other:"OwnerScope")->bool: return type(other) is OwnerScope and (self.value==other.value or other.value.startswith(self.value+"/"))
@dataclass(frozen=True,slots=True)
class DialoguePrincipal:
    principal_id:str; deployment_id:str; owner_scope:OwnerScope; domains:frozenset[str]; permissions:frozenset[str]
    def __post_init__(self)->None:
        text(self.principal_id,"principal_id"); text(self.deployment_id,"deployment_id",64)
        if type(self.owner_scope) is not OwnerScope or type(self.domains) is not frozenset or type(self.permissions) is not frozenset: raise ValidationError("principal is not closed")
        if not self.domains or len(self.domains)>32: raise ValidationError("principal domains invalid")
    def require(self,permission:str,domains:tuple[str,...])->None:
        if permission not in self.permissions or any(domain not in self.domains for domain in domains): raise PermissionDenied()
@dataclass(frozen=True,slots=True)
class Guard:
    version:int; activation_epoch:int; lease_epoch:int; fencing_token:int
    def __post_init__(self)->None:
        for name in self.__slots__: integer(getattr(self,name),name)

class ContextState(str,Enum): READY="ready"; MODEL_RUNNING="model_running"; COMPLETED="completed"; INTERRUPTED="interrupted"; UNKNOWN="unknown"
class EvidenceKind(str,Enum): RETRIEVED_EVIDENCE="retrieved_evidence"; RAW_EXACT_LOG="raw_exact_log"; MEMORY_TREE_SUMMARY="memory_tree_summary"

@dataclass(frozen=True,slots=True)
class SourceSpan:
    kind:str; start:int; end_exclusive:int; span_hash:str
    def __post_init__(self)->None:
        if self.kind not in {"byte","character","line","page","chunk"}: raise ValidationError("source span kind invalid")
        integer(self.start,"span.start"); integer(self.end_exclusive,"span.end",1)
        if self.end_exclusive<=self.start: raise ValidationError("source span empty")
        digest(self.span_hash,"span_hash")

@dataclass(frozen=True,slots=True)
class ContextBudget:
    max_tokens:int; max_characters:int; max_hits:int; per_domain_limit:int
    def __post_init__(self)->None:
        integer(self.max_tokens,"max_tokens",1,100_000); integer(self.max_characters,"max_characters",1,1_000_000)
        integer(self.max_hits,"max_hits",1,256); integer(self.per_domain_limit,"per_domain_limit",1,50)

@dataclass(frozen=True,slots=True)
class QueryToolRequest:
    request_id:str; conversation_id:str; deployment_id:str; owner_scope:OwnerScope; domain_id:str
    query_text:str; query_hash:str; permission_snapshot_id:str; minimum_score:float; limit:int; context_version:int
    request_hash:str
    def __post_init__(self)->None:
        for name in ("request_id","conversation_id","deployment_id","domain_id","query_text"): text(getattr(self,name),name,4000)
        if type(self.owner_scope) is not OwnerScope: raise ValidationError("query owner invalid")
        digest(self.query_hash,"query_hash"); digest(self.permission_snapshot_id,"permission_snapshot_id")
        if self.query_hash!=hashlib.sha256(self.query_text.encode()).hexdigest(): raise ValidationError("query hash mismatch")
        if type(self.minimum_score) is not float or not math.isfinite(self.minimum_score) or not 0.0<=self.minimum_score<=1.0: raise ValidationError("minimum score invalid")
        integer(self.limit,"limit",1,50); integer(self.context_version,"context_version")
        digest(self.request_hash,"request_hash")

@dataclass(frozen=True,slots=True)
class RetrievalHit:
    hit_id:str; deployment_id:str; owner_scope:OwnerScope; domain_id:str; source_id:str; source_kind:str
    source_version:int; source_hash:str; index_generation:int; index_version:int; permission_snapshot_id:str
    span:SourceSpan; citation_id:str; fusion_score:float; vector_score:float|None; lexical_score:float|None
    ranking_method:str; provenance_hash:str
    def __post_init__(self)->None:
        for name in ("hit_id","deployment_id","domain_id","source_id","source_kind","citation_id","ranking_method"): text(getattr(self,name),name)
        if type(self.owner_scope) is not OwnerScope or type(self.span) is not SourceSpan: raise ValidationError("hit closed types invalid")
        integer(self.source_version,"source_version",1); integer(self.index_generation,"index_generation",1); integer(self.index_version,"index_version",1)
        digest(self.source_hash,"source_hash"); digest(self.permission_snapshot_id,"permission_snapshot_id"); digest(self.provenance_hash,"provenance_hash")
        for value in (self.fusion_score,self.vector_score,self.lexical_score):
            if value is not None and (type(value) is not float or not math.isfinite(value)): raise ValidationError("hit score invalid")
@dataclass(frozen=True,slots=True)
class QueryToolReceipt:
    request_id:str; request_hash:str; deployment_id:str; owner_scope:OwnerScope; domain_id:str
    permission_snapshot_id:str; hits:tuple[RetrievalHit,...]; receipt_hash:str
    def __post_init__(self)->None:
        for name in ("request_id","deployment_id","domain_id"): text(getattr(self,name),name)
        if type(self.owner_scope) is not OwnerScope or type(self.hits) is not tuple or len(self.hits)>50: raise ValidationError("query receipt invalid")
        digest(self.request_hash,"request_hash"); digest(self.permission_snapshot_id,"permission_snapshot_id"); digest(self.receipt_hash,"receipt_hash")
        if any(type(hit) is not RetrievalHit for hit in self.hits): raise ValidationError("query receipt hit type invalid")

@dataclass(frozen=True,slots=True)
class AuthorityReceipt:
    deployment_id:str; owner_scope:OwnerScope; domain_id:str; source_id:str; source_version:int; source_hash:str
    index_generation:int; index_version:int; permission_snapshot_id:str; citation_id:str|None; span:SourceSpan|None
    tree_version:int|None; queryable:bool; receipt_hash:str
    def __post_init__(self)->None:
        for name in ("deployment_id","domain_id","source_id"): text(getattr(self,name),name)
        if type(self.owner_scope) is not OwnerScope or type(self.queryable) is not bool: raise ValidationError("authority receipt invalid")
        integer(self.source_version,"source_version",1); integer(self.index_generation,"index_generation"); integer(self.index_version,"index_version")
        digest(self.source_hash,"source_hash"); digest(self.permission_snapshot_id,"permission_snapshot_id"); digest(self.receipt_hash,"receipt_hash")
        if self.citation_id is not None: text(self.citation_id,"citation_id")
        if self.span is not None and type(self.span) is not SourceSpan: raise ValidationError("authority span invalid")
        if (self.citation_id is None)!=(self.span is None): raise ValidationError("authority citation and span incomplete")
        if self.tree_version is not None: integer(self.tree_version,"tree_version",1)

@dataclass(frozen=True,slots=True)
class AuthorityRef:
    domain_id:str; source_id:str; source_version:int; source_hash:str; index_generation:int; index_version:int
    permission_snapshot_id:str; citation_id:str|None=None; span:SourceSpan|None=None; tree_version:int|None=None
    def __post_init__(self)->None:
        text(self.domain_id,"authority.domain"); text(self.source_id,"authority.source"); integer(self.source_version,"authority.source_version",1)
        digest(self.source_hash,"authority.source_hash"); integer(self.index_generation,"authority.generation"); integer(self.index_version,"authority.index_version"); digest(self.permission_snapshot_id,"authority.permission")
        if self.citation_id is not None: text(self.citation_id,"authority.citation")
        if self.span is not None and type(self.span) is not SourceSpan: raise ValidationError("authority span invalid")
        if (self.citation_id is None)!=(self.span is None): raise ValidationError("authority citation and span incomplete")
        if self.tree_version is not None: integer(self.tree_version,"authority.tree_version",1)

@dataclass(frozen=True,slots=True)
class CitationReceipt:
    citation_id:str; hit_id:str; deployment_id:str; owner_scope:OwnerScope; domain_id:str; source_id:str
    source_version:int; source_hash:str; index_generation:int; index_version:int; permission_snapshot_id:str
    span:SourceSpan; content:str; token_count:int; content_hash:str; receipt_hash:str
    def __post_init__(self)->None:
        for name in ("citation_id","hit_id","deployment_id","domain_id","source_id","content"): text(getattr(self,name),name,100_000)
        if type(self.owner_scope) is not OwnerScope or type(self.span) is not SourceSpan: raise ValidationError("citation receipt invalid")
        integer(self.source_version,"source_version",1); integer(self.index_generation,"index_generation",1); integer(self.index_version,"index_version",1); integer(self.token_count,"token_count",1,100_000)
        digest(self.source_hash,"source_hash"); digest(self.permission_snapshot_id,"permission_snapshot_id"); digest(self.content_hash,"content_hash"); digest(self.receipt_hash,"receipt_hash")
        if self.content_hash!=hashlib.sha256(self.content.encode()).hexdigest(): raise ValidationError("citation content hash mismatch")

@dataclass(frozen=True,slots=True)
class MemoryContextItem:
    item_id:str; kind:EvidenceKind; deployment_id:str; owner_scope:OwnerScope; domain_id:str
    permission_snapshot_id:str; content:str; token_count:int; content_hash:str
    sources:tuple[tuple[str,int,str],...]; tree_version:int|None=None
    def __post_init__(self)->None:
        text(self.item_id,"item_id"); text(self.deployment_id,"deployment_id",64); text(self.domain_id,"domain_id"); text(self.content,"content",100_000)
        if type(self.owner_scope) is not OwnerScope: raise ValidationError("memory owner invalid")
        digest(self.permission_snapshot_id,"permission_snapshot_id")
        if type(self.kind) is not EvidenceKind or self.kind not in (EvidenceKind.RAW_EXACT_LOG,EvidenceKind.MEMORY_TREE_SUMMARY): raise ValidationError("memory context label invalid")
        integer(self.token_count,"token_count",1,100_000); digest(self.content_hash,"content_hash")
        if self.content_hash!=hashlib.sha256(self.content.encode()).hexdigest(): raise ValidationError("memory content hash mismatch")
        if type(self.sources) is not tuple or not self.sources: raise ValidationError("memory sources invalid")
        for source in self.sources:
            if type(source) is not tuple or len(source)!=3: raise ValidationError("memory source identity invalid")
            text(source[0],"memory.source_id"); integer(source[1],"memory.source_version",1); digest(source[2],"memory.source_hash")
        if self.kind is EvidenceKind.MEMORY_TREE_SUMMARY: integer(self.tree_version,"tree_version",1)
        elif self.tree_version is not None: raise ValidationError("raw exact log cannot claim tree version")

@dataclass(frozen=True,slots=True)
class DialogueContextItem:
    item_id:str; kind:EvidenceKind; domain_id:str; content:str; token_count:int; content_hash:str
    source_id:str; source_version:int; source_hash:str; span:SourceSpan|None; citation_id:str|None
    fusion_score:float|None; vector_score:float|None; lexical_score:float|None; ranking_method:str|None
    provenance_hash:str; authority_refs:tuple[AuthorityRef,...]; tree_version:int|None
    authority_chain_hash:str; order:int
    def __post_init__(self)->None:
        for name in ("item_id","domain_id","content","source_id"): text(getattr(self,name),name,100_000)
        if type(self.kind) is not EvidenceKind: raise ValidationError("context item kind invalid")
        integer(self.token_count,"token_count",1,100_000); integer(self.source_version,"source_version",1); integer(self.order,"order")
        digest(self.content_hash,"content_hash"); digest(self.source_hash,"source_hash"); digest(self.provenance_hash,"provenance_hash"); digest(self.authority_chain_hash,"authority_chain_hash")
        if self.content_hash!=hashlib.sha256(self.content.encode()).hexdigest(): raise ValidationError("context item content hash mismatch")
        if type(self.authority_refs) is not tuple or not self.authority_refs: raise ValidationError("context authority refs absent")
        for ref in self.authority_refs:
            if type(ref) is not AuthorityRef or ref.domain_id!=self.domain_id: raise ValidationError("context item authority domain mismatch")
        if self.kind is EvidenceKind.RETRIEVED_EVIDENCE:
            if type(self.span) is not SourceSpan or self.citation_id is None or self.ranking_method is None or len(self.authority_refs)!=1: raise ValidationError("retrieved evidence metadata absent")
            ref=self.authority_refs[0]
            if (self.domain_id,self.source_id,self.source_version,self.source_hash,self.citation_id,self.span)!=(ref.domain_id,ref.source_id,ref.source_version,ref.source_hash,ref.citation_id,ref.span): raise ValidationError("retrieved display and authority citation/span mismatch")
            if ref.tree_version is not None or self.tree_version is not None: raise ValidationError("retrieved evidence cannot claim tree version")
        else:
            if self.span is not None or self.citation_id is not None or any(value is not None for value in (self.fusion_score,self.vector_score,self.lexical_score,self.ranking_method)): raise ValidationError("memory aggregation cannot claim citation or score authority")
            if self.source_id!=f"memory:{self.item_id}" or self.source_hash!=self.content_hash: raise ValidationError("memory display aggregation identity mismatch")
            if self.kind is EvidenceKind.RAW_EXACT_LOG:
                if self.tree_version is not None or any(ref.tree_version is not None for ref in self.authority_refs) or self.source_version!=max(ref.source_version for ref in self.authority_refs): raise ValidationError("raw log aggregation version mismatch")
            elif self.tree_version is None or self.source_version!=self.tree_version or any(ref.tree_version!=self.tree_version for ref in self.authority_refs): raise ValidationError("memory tree aggregation version mismatch")
        chain={"item_id":self.item_id,"kind":self.kind.value,"domain_id":self.domain_id,"content_hash":self.content_hash,
            "token_count":self.token_count,"source_id":self.source_id,"source_version":self.source_version,
            "source_hash":self.source_hash,"span":asdict(self.span) if self.span else None,"citation_id":self.citation_id,
            "fusion_score":self.fusion_score,"vector_score":self.vector_score,"lexical_score":self.lexical_score,
            "ranking_method":self.ranking_method,"tree_version":self.tree_version,"authority_refs":[asdict(ref) for ref in self.authority_refs]}
        if self.authority_chain_hash!=canonical_hash(chain): raise ValidationError("display and current-authority chain hash mismatch")

@dataclass(frozen=True,slots=True)
class DialogueContext:
    context_id:str; conversation_id:str; deployment_id:str; owner_scope:OwnerScope; domains:tuple[str,...]
    permission_snapshot_id:str; query_hash:str; items:tuple[DialogueContextItem,...]; citation_ids:tuple[str,...]
    token_count:int; character_count:int; truncated:bool; state:ContextState; version:int; activation_epoch:int
    lease_epoch:int; fencing_token:int; fingerprint:str; created_at:datetime; updated_at:datetime
    def __post_init__(self)->None:
        for name in ("context_id","conversation_id","deployment_id"): text(getattr(self,name),name)
        if type(self.owner_scope) is not OwnerScope or type(self.domains) is not tuple or not self.domains or len(set(self.domains))!=len(self.domains): raise ValidationError("context scope invalid")
        digest(self.permission_snapshot_id,"permission_snapshot_id"); digest(self.query_hash,"query_hash")
        if type(self.items) is not tuple or any(type(item) is not DialogueContextItem for item in self.items): raise ValidationError("context items invalid")
        if tuple(item.order for item in self.items)!=tuple(range(len(self.items))): raise ValidationError("context order invalid")
        if type(self.citation_ids) is not tuple or len(set(self.citation_ids))!=len(self.citation_ids): raise ValidationError("context citations invalid")
        if any(ref.permission_snapshot_id!=self.permission_snapshot_id for item in self.items for ref in item.authority_refs): raise ValidationError("context permission and authority snapshot mismatch")
        for name in ("token_count","character_count","version","activation_epoch","lease_epoch","fencing_token"): integer(getattr(self,name),name)
        if type(self.truncated) is not bool or type(self.state) is not ContextState: raise ValidationError("context state invalid")
        digest(self.fingerprint,"fingerprint"); instant(self.created_at,"created_at"); instant(self.updated_at,"updated_at")
        facts={"context_id":self.context_id,"conversation_id":self.conversation_id,"deployment_id":self.deployment_id,
            "owner_scope":self.owner_scope.value,"domains":self.domains,"permission_snapshot_id":self.permission_snapshot_id,
            "query_hash":self.query_hash,"items":[{"item_id":item.item_id,"kind":item.kind.value,
                "domain_id":item.domain_id,"content_hash":item.content_hash,"token_count":item.token_count,
                "source_id":item.source_id,"source_version":item.source_version,
                "source_hash":item.source_hash,"span":asdict(item.span) if item.span else None,
                "citation_id":item.citation_id,"fusion_score":item.fusion_score,"vector_score":item.vector_score,
                "lexical_score":item.lexical_score,"ranking_method":item.ranking_method,
                "provenance_hash":item.provenance_hash,"tree_version":item.tree_version,
                "authority_refs":[asdict(ref) for ref in item.authority_refs],
                "authority_chain_hash":item.authority_chain_hash,"order":item.order}
                for item in self.items],"citations":self.citation_ids,"tokens":self.token_count,
            "characters":self.character_count,"truncated":self.truncated}
        if self.fingerprint!=canonical_hash(facts): raise ValidationError("dialogue context fingerprint mismatch")
    @property
    def guard(self)->Guard: return Guard(self.version,self.activation_epoch,self.lease_epoch,self.fencing_token)
    def transition(self,state:ContextState,expected:Guard,now:datetime)->"DialogueContext":
        if expected!=self.guard: raise VersionConflict()
        return replace(self,state=state,version=self.version+1,updated_at=instant(now,"now"))

@dataclass(frozen=True,slots=True)
class OperationResponse:
    resource_id:str; state:str; version:int; fingerprint:str
    def __post_init__(self)->None: text(self.resource_id,"resource_id"); text(self.state,"state"); integer(self.version,"version",1); digest(self.fingerprint,"fingerprint")
@dataclass(frozen=True,slots=True)
class ModelRequest:
    request_id:str; conversation_id:str; context_id:str; context_version:int; context_fingerprint:str
    deployment_id:str; owner_scope:OwnerScope; permission_snapshot_id:str; items:tuple[DialogueContextItem,...]
    request_hash:str
    def __post_init__(self)->None:
        for name in ("request_id","conversation_id","context_id","deployment_id"): text(getattr(self,name),name)
        integer(self.context_version,"context_version",1); digest(self.context_fingerprint,"context_fingerprint")
        digest(self.permission_snapshot_id,"permission_snapshot_id"); digest(self.request_hash,"request_hash")
        if type(self.owner_scope) is not OwnerScope or type(self.items) is not tuple or any(type(item) is not DialogueContextItem for item in self.items): raise ValidationError("model request invalid")
@dataclass(frozen=True,slots=True)
class ModelReceipt:
    request_id:str; request_hash:str; context_id:str; context_version:int; context_fingerprint:str
    output_text:str; output_hash:str; state:ContextState; receipt_hash:str
    def __post_init__(self)->None:
        for name in ("request_id","context_id","output_text"): text(getattr(self,name),name,100_000)
        digest(self.request_hash,"request_hash"); integer(self.context_version,"context_version",1)
        digest(self.context_fingerprint,"context_fingerprint"); digest(self.output_hash,"output_hash"); digest(self.receipt_hash,"receipt_hash")
        if self.output_hash!=hashlib.sha256(self.output_text.encode()).hexdigest() or self.state not in (ContextState.COMPLETED,ContextState.UNKNOWN): raise ValidationError("model receipt invalid")
@dataclass(frozen=True,slots=True)
class IdempotencyRecord:
    principal_id:str; deployment_id:str; owner_scope:OwnerScope; context_id:str; key:str; operation:str
    resource_id:str; request_hash:str; response:DialogueContext|ModelReceipt|OperationResponse
    def __post_init__(self)->None:
        for name in ("principal_id","deployment_id","context_id","key","operation","resource_id"): text(getattr(self,name),name)
        digest(self.request_hash,"request_hash")
        if type(self.owner_scope) is not OwnerScope or type(self.response) not in (DialogueContext,ModelReceipt,OperationResponse): raise ValidationError("idempotency response invalid")
