"""DialogueContext orchestration over closed retrieval, memory, authority and model ports."""
from __future__ import annotations
from dataclasses import asdict,replace
import hashlib
from src.domain.dialogue import *
from .ports import *

class DialogueContextService:
    def __init__(self,*,unit_of_work:DialogueUnitOfWorkPort,query_tool:DomainQueryToolPort,
                 citation_tool:CitationToolPort,authority:CurrentAuthorityPort,memory:DialogueMemoryPort,
                 model:DialogueModelPort,interrupts:DialogueInterruptPort,clock:DialogueClockPort)->None:
        if any(value is None for value in (unit_of_work,query_tool,citation_tool,authority,memory,model,interrupts,clock)):
            raise ValidationError("all dialogue spec ports are required")
        self._uow=unit_of_work; self._query=query_tool; self._citations=citation_tool; self._authority_port=authority
        self._memory=memory; self._model=model; self._interrupts=interrupts; self._clock=clock
    def _now(self): return instant(self._clock.now(),"clock.now")
    @staticmethod
    def _stable(prefix:str,*parts)->str: return f"{prefix}-{canonical_hash(parts)[:40]}"
    @staticmethod
    def _replay(tx,principal,key,operation,resource_id,request_hash):
        prior=tx.idempotency(principal_id=principal.principal_id,deployment_id=principal.deployment_id,
            owner_scope=principal.owner_scope.value,context_id=resource_id,key=key)
        if prior is None: return None
        if (type(prior) is not IdempotencyRecord or prior.principal_id!=principal.principal_id
                or prior.deployment_id!=principal.deployment_id or prior.owner_scope!=principal.owner_scope
                or prior.context_id!=resource_id or prior.key!=key or prior.operation!=operation
                or prior.resource_id!=resource_id or prior.request_hash!=request_hash):
            raise IdempotencyConflict()
        return prior.response
    @staticmethod
    def _query_request(*,principal,conversation_id,domain_id,query_text,query_hash,permission_snapshot_id,
                       minimum_score,limit,context_version)->QueryToolRequest:
        request_id=DialogueContextService._stable("query",conversation_id,domain_id,query_hash,permission_snapshot_id,context_version)
        values={"request_id":request_id,"conversation_id":conversation_id,"deployment_id":principal.deployment_id,
            "owner_scope":principal.owner_scope.value,"domain_id":domain_id,"query_hash":query_hash,
            "permission_snapshot_id":permission_snapshot_id,"minimum_score":minimum_score,"limit":limit,
            "context_version":context_version}
        return QueryToolRequest(request_id,conversation_id,principal.deployment_id,principal.owner_scope,domain_id,
            query_text,query_hash,permission_snapshot_id,minimum_score,limit,context_version,canonical_hash(values))
    @staticmethod
    def _assert_query(request:QueryToolRequest,receipt:QueryToolReceipt)->None:
        if type(receipt) is not QueryToolReceipt or (receipt.request_id,receipt.request_hash,receipt.deployment_id,
            receipt.owner_scope,receipt.domain_id,receipt.permission_snapshot_id)!=(request.request_id,request.request_hash,
            request.deployment_id,request.owner_scope,request.domain_id,request.permission_snapshot_id):
            raise VersionConflict("TOOL-RAG-02 receipt identity mismatch")
    def _authority(self,principal,domain_id,source_id,source_version,source_hash,generation,index_version,
                   permission_snapshot_id,citation_id=None,span=None,tree_version=None):
        receipt=self._authority_port.revalidate(principal=principal,domain_id=domain_id,source_id=source_id,
            source_version=source_version,source_hash=source_hash,index_generation=generation,index_version=index_version,
            permission_snapshot_id=permission_snapshot_id,citation_id=citation_id,span=span,tree_version=tree_version)
        if type(receipt) is not AuthorityReceipt or not receipt.queryable or (receipt.deployment_id,receipt.owner_scope,
            receipt.domain_id,receipt.source_id,receipt.source_version,receipt.source_hash,receipt.index_generation,
            receipt.index_version,receipt.permission_snapshot_id,receipt.citation_id,receipt.span,receipt.tree_version)!=(principal.deployment_id,principal.owner_scope,domain_id,
            source_id,source_version,source_hash,generation,index_version,permission_snapshot_id,citation_id,span,tree_version):
            raise PermissionDenied()
        return receipt
    def _citation(self,principal,hit:RetrievalHit)->CitationReceipt:
        self._authority(principal,hit.domain_id,hit.source_id,hit.source_version,hit.source_hash,
            hit.index_generation,hit.index_version,hit.permission_snapshot_id,hit.citation_id,hit.span,None)
        receipt=self._citations.citation(principal=principal,hit=hit)
        if type(receipt) is not CitationReceipt or (receipt.citation_id,receipt.hit_id,receipt.deployment_id,
            receipt.owner_scope,receipt.domain_id,receipt.source_id,receipt.source_version,receipt.source_hash,
            receipt.index_generation,receipt.index_version,receipt.permission_snapshot_id,receipt.span)!=(hit.citation_id,
            hit.hit_id,hit.deployment_id,hit.owner_scope,hit.domain_id,hit.source_id,hit.source_version,hit.source_hash,
            hit.index_generation,hit.index_version,hit.permission_snapshot_id,hit.span):
            raise VersionConflict("TOOL-RAG-03 citation identity mismatch")
        return receipt
    @staticmethod
    def _retrieved_item(hit:RetrievalHit,citation:CitationReceipt)->DialogueContextItem:
        provenance=canonical_hash({"query_hit":hit.provenance_hash,"citation_receipt":citation.receipt_hash,
            "scores":[hit.fusion_score,hit.vector_score,hit.lexical_score],"ranking_method":hit.ranking_method})
        ref=AuthorityRef(hit.domain_id,hit.source_id,hit.source_version,hit.source_hash,hit.index_generation,
            hit.index_version,hit.permission_snapshot_id,hit.citation_id,hit.span,None)
        chain={"item_id":hit.hit_id,"kind":EvidenceKind.RETRIEVED_EVIDENCE.value,"domain_id":hit.domain_id,
            "content_hash":citation.content_hash,"token_count":citation.token_count,"source_id":hit.source_id,
            "source_version":hit.source_version,"source_hash":hit.source_hash,"span":asdict(hit.span),
            "citation_id":hit.citation_id,"fusion_score":hit.fusion_score,"vector_score":hit.vector_score,
            "lexical_score":hit.lexical_score,"ranking_method":hit.ranking_method,"tree_version":None,
            "authority_refs":[asdict(ref)]}
        return DialogueContextItem(item_id=hit.hit_id,kind=EvidenceKind.RETRIEVED_EVIDENCE,domain_id=hit.domain_id,
            content=citation.content,token_count=citation.token_count,content_hash=citation.content_hash,
            source_id=hit.source_id,source_version=hit.source_version,source_hash=hit.source_hash,span=hit.span,
            citation_id=hit.citation_id,fusion_score=hit.fusion_score,vector_score=hit.vector_score,
            lexical_score=hit.lexical_score,ranking_method=hit.ranking_method,provenance_hash=provenance,
            authority_refs=(ref,),tree_version=None,authority_chain_hash=canonical_hash(chain),order=0)
    def _memory_item(self,principal:DialoguePrincipal,value:MemoryContextItem)->DialogueContextItem:
        if value.deployment_id!=principal.deployment_id or value.owner_scope!=principal.owner_scope: raise PermissionDenied()
        refs=[]
        for source_id,source_version,source_hash in value.sources:
            self._authority(principal,value.domain_id,source_id,source_version,source_hash,0,0,
                value.permission_snapshot_id,None,None,value.tree_version)
            refs.append(AuthorityRef(value.domain_id,source_id,source_version,source_hash,0,0,
                value.permission_snapshot_id,None,None,value.tree_version))
        source_version=value.tree_version or max(source[1] for source in value.sources)
        chain={"item_id":value.item_id,"kind":value.kind.value,"domain_id":value.domain_id,
            "content_hash":value.content_hash,"token_count":value.token_count,"source_id":f"memory:{value.item_id}",
            "source_version":source_version,"source_hash":value.content_hash,"span":None,"citation_id":None,
            "fusion_score":None,"vector_score":None,"lexical_score":None,"ranking_method":None,
            "authority_refs":[asdict(ref) for ref in refs],"tree_version":value.tree_version}
        return DialogueContextItem(item_id=value.item_id,kind=value.kind,domain_id=value.domain_id,content=value.content,
            token_count=value.token_count,content_hash=value.content_hash,source_id=f"memory:{value.item_id}",
            source_version=source_version,source_hash=value.content_hash,
            span=None,citation_id=None,fusion_score=None,vector_score=None,lexical_score=None,ranking_method=None,
            provenance_hash=canonical_hash({"kind":value.kind.value,"content_hash":value.content_hash,
                "sources":value.sources,"tree_version":value.tree_version}),authority_refs=tuple(refs),
            tree_version=value.tree_version,authority_chain_hash=canonical_hash(chain),order=0)

    def build_context(self,*,principal:DialoguePrincipal,conversation_id:str,query_text:str,domains:tuple[str,...],
                      permission_snapshot_id:str,budget:ContextBudget,idempotency_key:str,correlation_id:str,
                      minimum_score:float=0.0,context_version:int=0)->DialogueContext:
        text(conversation_id,"conversation_id"); text(query_text,"query_text",4000); text(correlation_id,"correlation_id")
        if type(domains) is not tuple or not domains or len(domains)>32 or len(set(domains))!=len(domains): raise ValidationError("explicit query domains invalid")
        for domain in domains: text(domain,"domain_id",80)
        principal.require("retrieval.query",domains); digest(permission_snapshot_id,"permission_snapshot_id")
        if type(budget) is not ContextBudget: raise ValidationError("context budget required")
        if type(minimum_score) is not float: raise ValidationError("minimum score must be exact float")
        query_hash=hashlib.sha256(query_text.encode()).hexdigest()
        request_hash=canonical_hash({"operation":"dialogue.context.build","conversation_id":conversation_id,
            "deployment_id":principal.deployment_id,"owner_scope":principal.owner_scope.value,"domains":domains,
            "permission_snapshot_id":permission_snapshot_id,"query_hash":query_hash,"budget":asdict(budget),
            "minimum_score":minimum_score,"context_version":context_version})
        context_id=self._stable("context",conversation_id,request_hash)
        with self._uow as tx:
            replay=self._replay(tx,principal,idempotency_key,"dialogue.context.build",context_id,request_hash)
            if replay is not None:
                if type(replay) is not DialogueContext: raise IdempotencyConflict()
                return replay
            if tx.context(deployment_id=principal.deployment_id,owner_scope=principal.owner_scope.value,
                    context_id=context_id) is not None: raise VersionConflict("context identity already exists")
            retrieved=[]
            for domain in domains:
                request=self._query_request(principal=principal,conversation_id=conversation_id,domain_id=domain,
                    query_text=query_text,query_hash=query_hash,permission_snapshot_id=permission_snapshot_id,
                    minimum_score=minimum_score,limit=budget.per_domain_limit,context_version=context_version)
                receipt=self._query.query(request); self._assert_query(request,receipt)
                for hit in receipt.hits:
                    if (hit.deployment_id,hit.owner_scope,hit.domain_id,hit.permission_snapshot_id)!=(principal.deployment_id,
                            principal.owner_scope,domain,permission_snapshot_id) or hit.fusion_score<minimum_score:
                        raise PermissionDenied()
                    retrieved.append(self._retrieved_item(hit,self._citation(principal,hit)))
            memories=self._memory.context_items(principal=principal,conversation_id=conversation_id,domains=domains,
                permission_snapshot_id=permission_snapshot_id)
            if type(memories) is not tuple: raise ValidationError("memory context must be tuple")
            if any(type(item) is not MemoryContextItem or item.domain_id not in domains
                    or item.permission_snapshot_id!=permission_snapshot_id for item in memories):
                raise PermissionDenied()
            memory_items=[self._memory_item(principal,item) for item in memories]
            retrieved.sort(key=lambda item:(-(item.fusion_score or 0.0),item.domain_id,item.source_id,
                item.source_version,item.span.start if item.span else 0,item.item_id))
            memory_items.sort(key=lambda item:(0 if item.kind is EvidenceKind.RAW_EXACT_LOG else 2,item.domain_id,item.item_id))
            ordered=memory_items+retrieved
            selected=[]; seen=set(); tokens=characters=0; truncated=False
            for item in ordered:
                span_key=(item.span.kind,item.span.start,item.span.end_exclusive,item.span.span_hash) if item.span else None
                dedup=(item.kind.value,item.domain_id,item.source_id,item.source_version,item.source_hash,
                    span_key,item.citation_id,tuple(canonical_hash(asdict(ref)) for ref in item.authority_refs))
                if dedup in seen: continue
                if len(selected)>=budget.max_hits or tokens+item.token_count>budget.max_tokens or characters+len(item.content)>budget.max_characters:
                    truncated=True; continue
                seen.add(dedup); selected.append(replace(item,order=len(selected))); tokens+=item.token_count; characters+=len(item.content)
            citation_ids=tuple(item.citation_id for item in selected if item.citation_id is not None)
            facts={"context_id":context_id,"conversation_id":conversation_id,"deployment_id":principal.deployment_id,
                "owner_scope":principal.owner_scope.value,"domains":domains,"permission_snapshot_id":permission_snapshot_id,
                "query_hash":query_hash,"items":[{"item_id":item.item_id,"kind":item.kind.value,
                    "domain_id":item.domain_id,"content_hash":item.content_hash,"token_count":item.token_count,
                    "source_id":item.source_id,"source_version":item.source_version,
                    "source_hash":item.source_hash,"span":asdict(item.span) if item.span else None,
                    "citation_id":item.citation_id,"fusion_score":item.fusion_score,"vector_score":item.vector_score,
                    "lexical_score":item.lexical_score,"ranking_method":item.ranking_method,
                    "provenance_hash":item.provenance_hash,"tree_version":item.tree_version,
                    "authority_refs":[asdict(ref) for ref in item.authority_refs],
                    "authority_chain_hash":item.authority_chain_hash,"order":item.order}
                    for item in selected],
                "citations":citation_ids,"tokens":tokens,"characters":characters,"truncated":truncated}
            now=self._now(); context=DialogueContext(context_id,conversation_id,principal.deployment_id,principal.owner_scope,
                domains,permission_snapshot_id,query_hash,tuple(selected),citation_ids,tokens,characters,truncated,
                ContextState.READY,1,1,0,0,canonical_hash(facts),now,now)
            tx.save_context_cas(expected=None,replacement=context)
            tx.save_idempotency(IdempotencyRecord(principal.principal_id,principal.deployment_id,principal.owner_scope,
                context_id,idempotency_key,"dialogue.context.build",context_id,request_hash,context))
            tx.append_event(stream_id=f"dialogue:{conversation_id}",event_type="dialogue.context.ready",
                correlation_id=correlation_id,fields={"context_id":context_id,"version":1,"item_count":len(selected),
                "citation_count":len(citation_ids),"token_count":tokens,"character_count":characters,"truncated":truncated})
            tx.commit(); return context

    def _revalidate_context(self,principal:DialoguePrincipal,context:DialogueContext)->None:
        if context.deployment_id!=principal.deployment_id or context.owner_scope!=principal.owner_scope: raise PermissionDenied()
        principal.require("retrieval.query",context.domains)
        for item in context.items:
            for ref in item.authority_refs:
                self._authority(principal,ref.domain_id,ref.source_id,ref.source_version,ref.source_hash,
                    ref.index_generation,ref.index_version,ref.permission_snapshot_id,ref.citation_id,ref.span,ref.tree_version)
    def invoke_model(self,*,principal:DialoguePrincipal,context_id:str,expected:Guard,request_id:str,
                     idempotency_key:str,correlation_id:str)->ModelReceipt|OperationResponse:
        operation="dialogue.model.invoke"; request_hash=canonical_hash({"operation":operation,"context_id":context_id,
            "expected":asdict(expected),"request_id":request_id,"deployment_id":principal.deployment_id,
            "owner_scope":principal.owner_scope.value})
        with self._uow as tx:
            context=tx.context(deployment_id=principal.deployment_id,owner_scope=principal.owner_scope.value,context_id=context_id)
            if context is None: raise VersionConflict()
            if context.deployment_id!=principal.deployment_id or context.owner_scope!=principal.owner_scope: raise PermissionDenied()
            replay=self._replay(tx,principal,idempotency_key,operation,context_id,request_hash)
            if replay is not None:
                if type(replay) not in (ModelReceipt,OperationResponse): raise IdempotencyConflict()
                return replay
            if context.guard!=expected or context.state is not ContextState.READY: raise VersionConflict()
            self._revalidate_context(principal,context)
            if self._interrupts.interrupted(conversation_id=context.conversation_id,context_id=context_id):
                interrupted=context.transition(ContextState.INTERRUPTED,expected,self._now())
                response=OperationResponse(context_id,interrupted.state.value,interrupted.version,
                    canonical_hash({"context_id":context_id,"state":interrupted.state.value,"version":interrupted.version}))
                tx.save_context_cas(expected=context,replacement=interrupted); tx.save_idempotency(IdempotencyRecord(
                    principal.principal_id,principal.deployment_id,principal.owner_scope,context_id,idempotency_key,operation,context_id,request_hash,response))
                tx.append_event(stream_id=f"dialogue:{context.conversation_id}",event_type="dialogue.model.interrupted",
                    correlation_id=correlation_id,fields={"context_id":context_id,"version":interrupted.version})
                tx.commit(); return response
            model_hash=canonical_hash({"request_id":request_id,"context_id":context_id,"context_version":context.version,
                "context_fingerprint":context.fingerprint,"permission_snapshot_id":context.permission_snapshot_id,
                "items":[item.provenance_hash for item in context.items]})
            model_request=ModelRequest(request_id,context.conversation_id,context_id,context.version,context.fingerprint,
                context.deployment_id,context.owner_scope,context.permission_snapshot_id,context.items,model_hash)
            running=context.transition(ContextState.MODEL_RUNNING,expected,self._now())
            try: receipt=self._model.complete(model_request)
            except Exception:
                unknown=running.transition(ContextState.UNKNOWN,running.guard,self._now())
                response=OperationResponse(context_id,unknown.state.value,unknown.version,
                    canonical_hash({"context_id":context_id,"state":"unknown","version":unknown.version}))
                tx.save_context_cas(expected=context,replacement=unknown); tx.save_idempotency(IdempotencyRecord(
                    principal.principal_id,principal.deployment_id,principal.owner_scope,context_id,idempotency_key,operation,context_id,request_hash,response))
                tx.append_event(stream_id=f"dialogue:{context.conversation_id}",event_type="dialogue.model.unknown",
                    correlation_id=correlation_id,fields={"context_id":context_id,"version":unknown.version})
                tx.commit(); return response
            if type(receipt) is not ModelReceipt or (receipt.request_id,receipt.request_hash,receipt.context_id,
                    receipt.context_version,receipt.context_fingerprint)!=(request_id,model_hash,context_id,context.version,context.fingerprint):
                unknown=running.transition(ContextState.UNKNOWN,running.guard,self._now())
                response=OperationResponse(context_id,unknown.state.value,unknown.version,
                    canonical_hash({"context_id":context_id,"state":"unknown","version":unknown.version,
                        "reason":"model_receipt_invalid"}))
                tx.save_context_cas(expected=context,replacement=unknown); tx.save_idempotency(IdempotencyRecord(
                    principal.principal_id,principal.deployment_id,principal.owner_scope,context_id,idempotency_key,operation,context_id,request_hash,response))
                tx.append_event(stream_id=f"dialogue:{context.conversation_id}",event_type="dialogue.model.unknown",
                    correlation_id=correlation_id,fields={"context_id":context_id,"version":unknown.version,
                        "reason":"model_receipt_invalid"})
                tx.commit(); return response
            interrupted_after=self._interrupts.interrupted(conversation_id=context.conversation_id,context_id=context_id)
            final_state=ContextState.INTERRUPTED if interrupted_after else receipt.state
            completed=running.transition(final_state,running.guard,self._now())
            response=OperationResponse(context_id,completed.state.value,completed.version,
                canonical_hash({"context_id":context_id,"state":completed.state.value,"version":completed.version})) if interrupted_after else receipt
            tx.save_context_cas(expected=context,replacement=completed); tx.save_idempotency(IdempotencyRecord(
                principal.principal_id,principal.deployment_id,principal.owner_scope,context_id,idempotency_key,operation,context_id,request_hash,response))
            tx.append_event(stream_id=f"dialogue:{context.conversation_id}",event_type=f"dialogue.model.{final_state.value}",
                correlation_id=correlation_id,fields={"context_id":context_id,"version":completed.version,
                "output_hash":receipt.output_hash,"context_fingerprint":context.fingerprint})
            tx.commit(); return response

    def interrupt(self,*,principal:DialoguePrincipal,context_id:str,expected:Guard,idempotency_key:str,
                  correlation_id:str)->OperationResponse:
        operation="dialogue.context.interrupt"; request_hash=canonical_hash({"operation":operation,"context_id":context_id,
            "expected":asdict(expected),"principal_id":principal.principal_id})
        with self._uow as tx:
            context=tx.context(deployment_id=principal.deployment_id,owner_scope=principal.owner_scope.value,context_id=context_id)
            if context is None: raise VersionConflict()
            if context.deployment_id!=principal.deployment_id or context.owner_scope!=principal.owner_scope: raise PermissionDenied()
            replay=self._replay(tx,principal,idempotency_key,operation,context_id,request_hash)
            if replay is not None:
                if type(replay) is not OperationResponse: raise IdempotencyConflict()
                return replay
            if context.state in (ContextState.COMPLETED,ContextState.INTERRUPTED): raise VersionConflict()
            principal.require("dialogue.interrupt",context.domains)
            changed=context.transition(ContextState.INTERRUPTED,expected,self._now())
            response=OperationResponse(context_id,changed.state.value,changed.version,
                canonical_hash({"context_id":context_id,"state":changed.state.value,"version":changed.version}))
            tx.save_context_cas(expected=context,replacement=changed); tx.save_idempotency(IdempotencyRecord(
                principal.principal_id,principal.deployment_id,principal.owner_scope,context_id,idempotency_key,operation,context_id,request_hash,response))
            tx.append_event(stream_id=f"dialogue:{context.conversation_id}",event_type="dialogue.context.interrupted",
                correlation_id=correlation_id,fields={"context_id":context_id,"version":changed.version})
            tx.commit(); return response
