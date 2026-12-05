"""Bounded inert F2 adapters. They perform no plugin, provider, network or artifact effect."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping
from src.application.generic_capabilities.invocation.ports import DDL_OBJECTS
from src.domain.generic_capabilities.invocation import *


class InMemoryInvocationRepository:
    ddl_objects = DDL_OBJECTS
    def __init__(self) -> None:
        self.validations={}; self.authorities={}; self.invocations={}; self.intents={}
        self.attempts={}; self.results={}; self.artifact_sets={}; self.observations={}
        self.events={}; self.receipts={}; self.error_rows={}; self.effects={}
        self.reconciliations={}; self.artifact_publications={}
        self.dispatch_idempotency={}
    def save_validation(self,p,d): self.validations[d.validation_id]=(p,d)
    def validation(self,k): return self.validations.get(k)
    def save_authority(self,v): self.authorities[v.authority_decision_ref]=v
    def authority(self,k): return self.authorities.get(k)
    def claim_dispatch_idempotency(self, *, owner_scope, validation_id,
                                   authority_decision_ref, idempotency_key,
                                   request_hash, invocation_id):
        key=(owner_scope,validation_id,authority_decision_ref,idempotency_key)
        prior=self.dispatch_idempotency.get(key)
        if prior is None:
            self.dispatch_idempotency[key]=(request_hash,invocation_id,None)
            return None
        prior_hash,prior_invocation,prior_intent=prior
        if prior_hash!=request_hash or prior_invocation!=invocation_id:
            raise InvocationContractError("dispatch idempotency conflict")
        if prior_intent is not None: return prior_intent
        existing=self.intents.get(prior_invocation)
        if existing is not None: return existing
        raise InvocationContractError("dispatch idempotency claim is pending")
    def bind_dispatch_idempotency(self, *, owner_scope, validation_id,
                                  authority_decision_ref, idempotency_key,
                                  request_hash, intent):
        key=(owner_scope,validation_id,authority_decision_ref,idempotency_key)
        if self.dispatch_idempotency.get(key)!=(request_hash,intent.invocation_id,None):
            raise InvocationContractError("dispatch idempotency binding differs")
        self.dispatch_idempotency[key]=(request_hash,intent.invocation_id,intent)
    def commit_dispatch(self,i,intent,a,effect):
        if i.invocation_id in self.invocations: raise InvocationContractError("idempotency conflict")
        self.invocations[i.invocation_id]=i; self.intents[i.invocation_id]=intent
        self.attempts[a.attempt_id]=a
        if effect is not None: self.effects[effect.effect_id]=effect
        self.events[i.invocation_id]=[{"sequence":1,"state":i.state.value}]
    def invocation(self,k): return self.invocations.get(k)
    def intent(self,k): return self.intents.get(k)
    def save_invocation(self,v):
        self.invocations[v.invocation_id]=v
        self.events.setdefault(v.invocation_id,[]).append(
            {"sequence":len(self.events.get(v.invocation_id,()))+1,"state":v.state.value})
    def save_result(self,v,artifact_set,artifact_publication_ref):
        prior=self.results.get(v.result_id)
        if prior is not None and prior!=v: raise InvocationContractError("result identity conflict")
        self.results[v.result_id]=v
        if artifact_set is not None:
            self.artifact_sets[artifact_set.result_set_id]=artifact_set
            self.artifact_publications[artifact_set.result_set_id]=artifact_publication_ref
    def result(self,k): return self.results.get(k)
    def receipt(self,invocation_id,receipt_id): return self.receipts.get((invocation_id,receipt_id))
    def effect_receipt(self,invocation_id,receipt_ref): return self.receipts.get((invocation_id,receipt_ref))
    def progress(self,invocation_id):
        rows=tuple(self.events.get(invocation_id,()))[:200]
        return rows,(None if len(rows)==len(self.events.get(invocation_id,())) else str(rows[-1]["sequence"]))
    def errors(self,invocation_id): return tuple(self.error_rows.get(invocation_id,()))
    def save_observation(self,v): self.observations[v.observation_id]=v
    def save_reconciliation(self,value,receipt,invocation):
        self.reconciliations[value.reconciliation_id]=(value,receipt)
        self.receipts[(invocation.invocation_id,receipt.receipt_ref)]=receipt
        self.save_invocation(invocation)


class InertCatalogView:
    def __init__(self, bindings: tuple[CatalogInvocationBinding,...]):
        self.bindings={(x.view_fingerprint,x.capability_id,x.capability_version,x.input_schema_hash):x for x in bindings}
    def resolve_invocation_binding(self, **kwargs):
        return self.bindings.get((kwargs["view_fingerprint"],kwargs["capability_id"],
                                  kwargs["capability_version"],kwargs["input_schema_hash"]))


class InertSchemaValidator:
    def validate_and_default(self, *, schema_hash, arguments_ref, arguments_hash):
        return arguments_ref,arguments_hash,()
    def validate_result(self, *, schema_hash, result):
        return () if schema_hash==result.output_schema_hash else ("stale_output_schema",)


class InertAuthorityBudget:
    def authorize(self, *, validation, principal_ref, policy_snapshot_ref,
                  budget_snapshot_ref, requested_effect_hash, idempotency_key, now):
        return CapabilityAuthorityBinding(
            "authority:"+validation.validation_id,validation.validation_id,
            AuthorityDecision.AUTHORIZED,principal_ref,policy_snapshot_ref,budget_snapshot_ref,
            requested_effect_hash,"reservation:"+validation.validation_id,now)


class InertDispatchScheduler:
    provider_effect_count=0
    def __init__(self): self.scheduled=[]
    def schedule(self,intent): self.scheduled.append(intent); return "schedule:"+intent.intent_id


class InertArtifactResultSetOwner:
    provider_effect_count=0
    def validate_and_publish(self,value): return "artifact-result-set:"+value.result_set_id


class InertEffectOwner:
    provider_effect_count=0
    def reconcile(self,value):
        return EffectReceiptBinding(value.receipt_ref,value.effect_id,value.outcome,
                                    (value.authoritative_evidence_ref,),value.evidence_hash,value.reconciled_at)


class InertObservationAdmission:
    provider_effect_count=0
    def __init__(self): self.values=[]
    def admit(self,value): self.values.append(value); return "admitted:"+value.observation_id


EXPECTED_INVOCATION_BINDINGS={
    "catalog":("CatalogViewPort","CMP-11",("resolve_invocation_binding",)),
    "schemas":("CanonicalSchemaValidationPort","CMP-04",("validate_and_default","validate_result")),
    "authority":("AuthorityBudgetPort","CMP-10/CMP-08",("authorize",)),
    "scheduler":("DispatchSchedulePort","CMP-06",("schedule",)),
    "artifacts":("ArtifactResultSetOwnerPort","CMP-11",("validate_and_publish",)),
    "effects":("EffectOwnerPort","CMP-04",("reconcile",)),
    "observations":("ToolObservationAdmissionPort","CMP-02",("admit",)),
    "repository":("InvocationRepositoryPort","CMP-04",(
        "save_validation","validation","save_authority","authority",
        "claim_dispatch_idempotency","bind_dispatch_idempotency","commit_dispatch",
        "invocation","intent","save_invocation","save_result","result","receipt",
        "effect_receipt","progress","errors","save_observation","save_reconciliation")),
}


def invocation_binding_schema_hash(slot):
    port_id,owner,methods=EXPECTED_INVOCATION_BINDINGS[slot]
    return canonical_hash((slot,port_id,owner,"5.1.0",methods))


@dataclass(frozen=True,slots=True)
class InvocationOwnerBinding:
    slot:str; owner_component_id:str; port_id:str; version:str
    schema_hash:str; ready:bool; instance:object


class InvocationOwnerReadiness:
    required=tuple(EXPECTED_INVOCATION_BINDINGS)
    def __init__(self,bindings:Mapping[str,InvocationOwnerBinding]): self.bindings=dict(bindings)
    def readiness(self):
        states=[];rejected=[]
        for slot in self.required:
            binding=self.bindings.get(slot);port_id,owner,methods=EXPECTED_INVOCATION_BINDINGS[slot]
            missing=methods if binding is None else tuple(
                name for name in methods if not callable(getattr(binding.instance,name,None)))
            mismatches=("missing",) if binding is None else tuple(name for name,actual,expected in (
                ("slot",binding.slot,slot),("owner_component_id",binding.owner_component_id,owner),
                ("port_id",binding.port_id,port_id),("version",binding.version,"5.1.0"),
                ("schema_hash",binding.schema_hash,invocation_binding_schema_hash(slot)),
                ("ready",binding.ready,True)) if actual!=expected)
            accepted=binding is not None and not missing and not mismatches
            states.append({"slot":slot,"owner_component_id":None if binding is None else binding.owner_component_id,
                           "port_id":None if binding is None else binding.port_id,
                           "version":None if binding is None else binding.version,
                           "schema_hash":None if binding is None else binding.schema_hash,
                           "ready":accepted,"missing_methods":missing,"identity_mismatches":mismatches})
            if not accepted: rejected.append(slot)
        return {"ready":not rejected,"state":"READY" if not rejected else "NOT_READY",
                "bindings":tuple(states),"rejected_bindings":tuple(rejected),
                "ddl_interface":DDL_OBJECTS}
