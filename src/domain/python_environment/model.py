"""Closed Python environment identities and receipts."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import hashlib, json, re

_HASH=re.compile(r"^[0-9a-fA-F]{64}$")
def digest(value: object)->str:
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest().upper()
def text(v,name):
    if type(v) is not str or not v or len(v)>4096: raise ValueError(f"{name} invalid")
    return v
def hash_value(v,name):
    if type(v) is not str or not _HASH.fullmatch(v): raise ValueError(f"{name} invalid")
    return v.upper()

class EnvironmentStatus(str,Enum):
    ABSENT="ABSENT"; PROVISIONING="PROVISIONING"; READY="READY"; STALE="STALE"; FAILED="FAILED"; RELEASED="RELEASED"

@dataclass(frozen=True,slots=True)
class PythonRuntimeIdentity:
    executable_path:str; version:str; architecture:str; executable_sha256:str
    def __post_init__(self):
        text(self.executable_path,"executable_path");text(self.version,"version");text(self.architecture,"architecture");hash_value(self.executable_sha256,"executable_sha256")
    @property
    def fingerprint(self): return digest((self.executable_path,self.version,self.architecture,self.executable_sha256))

@dataclass(frozen=True,slots=True)
class DependencyLockEntry:
    requirement:str; import_name:str; artifact_sha256:str|None=None; source_ref:str|None=None
    def __post_init__(self):
        text(self.requirement,"requirement");text(self.import_name,"import_name")
        if self.artifact_sha256 is not None:hash_value(self.artifact_sha256,"artifact_sha256")
        if self.source_ref is not None:text(self.source_ref,"source_ref")

@dataclass(frozen=True,slots=True)
class DependencyLock:
    entries:tuple[DependencyLockEntry,...]; lock_sha256:str
    def __post_init__(self):
        if type(self.entries) is not tuple or tuple(sorted(self.entries,key=lambda x:x.requirement))!=self.entries or len({x.requirement for x in self.entries})!=len(self.entries):raise ValueError("dependency lock entries not canonical")
        material=tuple((x.requirement,x.import_name,x.artifact_sha256,x.source_ref) for x in self.entries)
        if hash_value(self.lock_sha256,"lock_sha256")!=digest(material):raise ValueError("dependency lock hash substitution")
    @classmethod
    def create(cls,entries):
        values=tuple(sorted(entries,key=lambda x:x.requirement));return cls(values,digest(tuple((x.requirement,x.import_name,x.artifact_sha256,x.source_ref) for x in values)))

@dataclass(frozen=True,slots=True)
class EnvironmentAuthority:
    approval_ref:str; resource_grant_ref:str; lease_ref:str; deployment_id:str
    owner_scope:str; capability:str; environment_selector:str; resource_version:int
    activation_epoch:int; lease_epoch:int; fencing_token:int; expires_at:datetime
    def __post_init__(self):
        for n in ("approval_ref","resource_grant_ref","lease_ref","deployment_id",
                  "owner_scope","capability","environment_selector"): text(getattr(self,n),n)
        if any(type(getattr(self,n)) is not int or getattr(self,n)<1 for n in ("resource_version","activation_epoch","lease_epoch","fencing_token")): raise ValueError("authority fence invalid")
        if type(self.expires_at) is not datetime or self.expires_at.tzinfo is None: raise ValueError("expires_at invalid")
    def assert_current(self,current:"EnvironmentAuthority",now:datetime,*,deployment_id:str,
                       owner_scope:str,capability:str,environment_selector:str):
        if (self!=current or (self.deployment_id,self.owner_scope,self.capability,self.environment_selector)!=(deployment_id,owner_scope,capability,environment_selector)
                or now.astimezone(timezone.utc)>=self.expires_at.astimezone(timezone.utc)): raise PermissionError("approval/grant/lease/fence or environment scope stale")

@dataclass(frozen=True,slots=True)
class PythonEnvironmentState:
    deployment_id:str; owner_scope:str; environment_id:str; runtime:PythonRuntimeIdentity
    base_requirements_sha256:str; owner_lock_sha256:str; status:EnvironmentStatus
    generation:int; environment_path:str; updated_at:datetime
    def __post_init__(self):
        for n in ("deployment_id","owner_scope","environment_id","environment_path"): text(getattr(self,n),n)
        hash_value(self.base_requirements_sha256,"base_requirements_sha256");hash_value(self.owner_lock_sha256,"owner_lock_sha256")
        if type(self.runtime) is not PythonRuntimeIdentity or type(self.status) is not EnvironmentStatus or type(self.generation) is not int or self.generation<1: raise ValueError("environment state invalid")
    @property
    def initialization_key(self): return digest((self.runtime.fingerprint,self.base_requirements_sha256,self.owner_lock_sha256))

@dataclass(frozen=True,slots=True)
class PythonBaseEnvironmentState:
    deployment_id:str; base_fingerprint:str; runtime:PythonRuntimeIdentity
    base_requirements_sha256:str; active_tree_sha256:str; status:EnvironmentStatus; generation:int
    environment_path:str; detail_code:str; updated_at:datetime
    def __post_init__(self):
        text(self.deployment_id,"deployment_id");hash_value(self.base_fingerprint,"base_fingerprint");hash_value(self.base_requirements_sha256,"base_requirements_sha256");hash_value(self.active_tree_sha256,"active_tree_sha256");text(self.environment_path,"environment_path");text(self.detail_code,"detail_code")

@dataclass(frozen=True,slots=True)
class EnvironmentReceipt:
    receipt_id:str; operation:str; deployment_id:str; owner_scope:str; environment_id:str
    initialization_key:str; changed:bool; status:EnvironmentStatus; detail_code:str; recorded_at:datetime

@dataclass(frozen=True,slots=True)
class EnvironmentReadiness:
    ready:bool; status:EnvironmentStatus; environment_id:str|None; reasons:tuple[str,...]

@dataclass(frozen=True,slots=True)
class PythonExecutionReceipt:
    receipt_id:str; environment_id:str; owner_scope:str; exit_code:int; stdout:str; stderr:str
    command_sha256:str; executable_sha256:str; recorded_at:datetime
