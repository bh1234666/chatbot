"""Authoritative control and managed-process seams."""
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from src.domain.python_environment.model import DependencyLock,PythonRuntimeIdentity,digest
@dataclass(frozen=True,slots=True)
class AuthorityFact:
    authority_ref:str;deployment_id:str;owner_scope:str;operation:str;environment_selector:str
    dependency_lock_hash:str;grant_ref:str;lease_ref:str;fencing_token:int;cancel_ref:str
    budget_ref:str;limits:tuple[tuple[str,int],...];deadline:datetime;capability:str
    grant_revision:int;resource_version:int;lease_epoch:int;grant_expires_at:datetime;lease_expires_at:datetime
    @property
    def fingerprint(self):return digest(tuple(getattr(self,n) for n in self.__dataclass_fields__))
class EnvironmentAuthorityPort(Protocol):
    def authorize_current(self,authority_ref:str,*,deployment_id:str,owner_scope:str,operation:str,environment_selector:str,dependency_lock_hash:str)->AuthorityFact:...
    def assert_current(self,fact:AuthorityFact)->None:...
class AcceptedDependencyLockPort(Protocol):
    def resolve_exact(self,owner_scope:str,lock_ref:str,expected_hash:str)->DependencyLock:...
class AcceptedLockRegistrationAuthorityPort(Protocol):
    def authorize_registration(self,authority_ref:str,*,owner_scope:str,lock_ref:str,lock_sha256:str,expected_revision:int,idempotency_key:str):...
class CancelBudgetPort(Protocol):
    def reserve(self,fact:AuthorityFact,operation:str)->str:...
    def assert_not_cancelled(self,fact:AuthorityFact)->None:...
    def consume(self,reservation_ref:str,receipt:"ManagedProcessReceipt")->None:...
    def fail(self,reservation_ref:str,error:BaseException)->None:...
@dataclass(frozen=True,slots=True)
class ProvisionProcessRequest:
    argv:tuple[str,...];target_path:str;imports:tuple[str,...];runtime:PythonRuntimeIdentity|None
    authority:AuthorityFact;timeout_seconds:int;base_path:str|None
@dataclass(frozen=True,slots=True)
class PythonProcessRequest:
    argv:tuple[str,...];cwd:str;authority:AuthorityFact;timeout_seconds:int;base_path:str
@dataclass(frozen=True,slots=True)
class ManagedProcessReceipt:
    exit_code:int;stdout:str;stderr:str;timed_out:bool;cleanup_receipt_ref:str
    confirmed_terminated:bool;base_tree_before:str|None;base_tree_after:str|None;outcome:str;authority_fingerprint:str
class ProvisionProcessPort(Protocol):
    def run(self,request:ProvisionProcessRequest)->ManagedProcessReceipt:...
class PythonProcessPort(Protocol):
    def run(self,request:PythonProcessRequest)->ManagedProcessReceipt:...
