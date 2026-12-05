"""Live backend composition for the accepted Python-environment module."""
from __future__ import annotations
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime,timezone,timedelta
import hashlib,json,os,sys,threading,uuid
from pathlib import Path
from types import SimpleNamespace

from .domain import DomainFault,Principal,Store,future,utc_now
from src.adapters.python_environment import (ExistingOwnerEnvironmentControlAdapter,
    SQLiteAcceptedDependencyLockAdapter,SQLitePythonEnvironmentRepository)
from src.adapters.python_environment.local_process import tree_hash
from src.application.python_environment import PythonEnvironmentService
from src.application.python_environment.ports import ManagedProcessReceipt
from src.domain.python_environment.model import DependencyLock,DependencyLockEntry
from src.adapters.generic_capabilities.catalog.sqlite_scoped_mounts import SCOPED_MOUNT_DDL

def _dt(value):return datetime.fromisoformat(str(value).replace("Z","+00:00"))
class _StoreOwners:
    def __init__(self,store):
        self.store=store;self.local=threading.local()
        with store.connect() as db:
            db.executescript("""CREATE TABLE IF NOT EXISTS environment_budget_accounts(
              budget_ref TEXT NOT NULL,owner_scope TEXT NOT NULL,limits_json TEXT NOT NULL,
              operation_quota INTEGER NOT NULL,duration_quota_ms INTEGER NOT NULL,
              consumed_operations INTEGER NOT NULL,consumed_duration_ms INTEGER NOT NULL,
              revision INTEGER NOT NULL,updated_at TEXT NOT NULL,
              PRIMARY KEY(budget_ref,owner_scope));
            CREATE TABLE IF NOT EXISTS environment_budget_reservations(
              reservation_ref TEXT PRIMARY KEY,budget_ref TEXT NOT NULL,owner_scope TEXT NOT NULL,
              operation TEXT NOT NULL,status TEXT NOT NULL,reserved_at TEXT NOT NULL,
              deadline TEXT NOT NULL,consumed_at TEXT,terminal_at TEXT,
              elapsed_ms INTEGER,receipt_json TEXT);""")
            columns={row[1] for row in db.execute("PRAGMA table_info(environment_budget_reservations)")}
            if "terminal_at" not in columns:db.execute("ALTER TABLE environment_budget_reservations ADD COLUMN terminal_at TEXT")
    def resolve(self,ref):
        with self.store.connect() as db:row=db.execute("SELECT * FROM approvals WHERE approval_id=? AND status='ACTIVE'",(ref,)).fetchone()
        if not row:raise PermissionError("environment approval unavailable")
        intent=json.loads(row["data_json"]);intent.setdefault("owner_scope",row["owner_scope"]);intent.setdefault("grant_revision",int(row["version"]));intent["deadline"]=_dt(intent["deadline"]);self.local.intent=intent;return intent
    def _intent(self):
        value=getattr(self.local,"intent",None)
        if value is None:raise PermissionError("authority intent context absent")
        return value
    def resolve_current(self,ref):
        intent=self._intent()
        with self.store.connect() as db:
            if ref==intent["grant_ref"]:
                row=db.execute("SELECT * FROM resource_grants WHERE grant_id=?",(ref,)).fetchone()
                if not row:raise PermissionError("grant unavailable")
                selector=json.loads(row["selector_json"]);amount=json.loads(row["amount_json"])
                if row["owner_scope"]!=intent["owner_scope"] or row["capability"]!=intent["capability"] or selector.get("environment_selector")!=intent["environment_selector"] or selector.get("dependency_lock_hash")!=intent["dependency_lock_hash"] or amount!=intent["limits"]:raise PermissionError("grant relation mismatch")
                return {**{k:intent[k] for k in ("deployment_id","owner_scope","operation","capability","environment_selector","dependency_lock_hash","budget_ref","cancel_ref","grant_ref","lease_ref","limits")},"status":row["status"],"revision":int(intent["grant_revision"]),"resource_version":int(row["policy_version"]),"expires_at":_dt(intent["grant_expires_at"])}
            row=db.execute("SELECT * FROM resource_leases WHERE lease_id=?",(ref,)).fetchone()
            if not row or row["grant_id"]!=intent["grant_ref"]:raise PermissionError("lease unavailable")
            return {**{k:intent[k] for k in ("deployment_id","owner_scope","operation","capability","environment_selector","dependency_lock_hash","budget_ref","cancel_ref","grant_ref","lease_ref","limits")},"status":row["status"],"resource_version":int(intent["resource_version"]),"lease_epoch":int(intent["lease_epoch"]),"fencing_token":int(row["fencing_token"]),"expires_at":_dt(row["expires_at"])}
    def current(self,deployment_id,owner_scope):
        intent=self._intent()
        with self.store.connect() as db:row=db.execute("SELECT fencing_token FROM resource_leases WHERE lease_id=? AND owner_scope=? AND status='ACTIVE'",(intent["lease_ref"],owner_scope)).fetchone()
        if not row:raise PermissionError("fence unavailable")
        return int(row[0])
    def assert_not_cancelled(self,ref):
        if not ref:return
        with self.store.connect() as db:row=db.execute("SELECT status FROM operations WHERE handle_id=?",(ref,)).fetchone()
        if row and row[0] in {"canceled","aborted","failed"}:raise RuntimeError("environment operation cancelled")
    def reserve(self,budget_ref,operation,limits,deadline):
        now=datetime.now(timezone.utc);intent=self._intent()
        if now>=deadline or deadline!=intent["deadline"]:raise RuntimeError("environment budget deadline expired or stale")
        if budget_ref!=intent["budget_ref"] or limits!=intent["limits"]:raise PermissionError("environment budget binding mismatch")
        processes=int(limits.get("processes",0));duration_ms=int(limits.get("duration_seconds",0))*1000
        if processes<1 or duration_ms<1:raise PermissionError("environment budget quota unavailable")
        reservation=f"environment-budget:{budget_ref}:{operation}:{uuid.uuid4()}";encoded=json.dumps(limits,sort_keys=True,separators=(",",":"));now_text=now.isoformat()
        with self.store._write_lock,self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            account=db.execute("SELECT * FROM environment_budget_accounts WHERE budget_ref=? AND owner_scope=?",(budget_ref,intent["owner_scope"])).fetchone()
            if account is None:
                db.execute("INSERT INTO environment_budget_accounts VALUES(?,?,?,?,?,?,?,?,?)",(budget_ref,intent["owner_scope"],encoded,processes,duration_ms,0,0,1,now_text));consumed_operations=consumed_duration=0
            else:
                if account["limits_json"]!=encoded or int(account["operation_quota"])!=processes or int(account["duration_quota_ms"])!=duration_ms:
                    db.rollback();raise PermissionError("environment budget quota substitution")
                consumed_operations=int(account["consumed_operations"]);consumed_duration=int(account["consumed_duration_ms"])
            active=int(db.execute("SELECT COUNT(*) FROM environment_budget_reservations WHERE budget_ref=? AND owner_scope=? AND status='RESERVED' AND deadline>?",(budget_ref,intent["owner_scope"],now_text)).fetchone()[0])
            if active>=processes or consumed_duration>=duration_ms:
                db.rollback();raise RuntimeError("environment cumulative budget exhausted")
            db.execute("UPDATE environment_budget_reservations SET status='EXPIRED' WHERE budget_ref=? AND owner_scope=? AND status='RESERVED' AND deadline<=?",(budget_ref,intent["owner_scope"],now_text))
            db.execute("INSERT INTO environment_budget_reservations(reservation_ref,budget_ref,owner_scope,operation,status,reserved_at,deadline,consumed_at,terminal_at,elapsed_ms,receipt_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",(reservation,budget_ref,intent["owner_scope"],operation,"RESERVED",now_text,deadline.isoformat(),None,None,None,None));db.commit()
        return reservation
    def consume(self,reservation_ref,receipt):
        now=datetime.now(timezone.utc);receipt_value={name:getattr(receipt,name) for name in ("exit_code","timed_out","cleanup_receipt_ref","confirmed_terminated","outcome") if hasattr(receipt,name)}
        with self.store._write_lock,self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE");row=db.execute("SELECT * FROM environment_budget_reservations WHERE reservation_ref=? AND status='RESERVED'",(reservation_ref,)).fetchone()
            if row is None:db.rollback();raise PermissionError("environment budget reservation unavailable")
            elapsed=max(1000,int((now-_dt(row["reserved_at"])).total_seconds()*1000))
            changed=db.execute("UPDATE environment_budget_reservations SET status='CONSUMED',consumed_at=?,terminal_at=?,elapsed_ms=?,receipt_json=? WHERE reservation_ref=? AND status='RESERVED'",(now.isoformat(),now.isoformat(),elapsed,json.dumps(receipt_value,sort_keys=True,default=str),reservation_ref)).rowcount
            if changed!=1:db.rollback();raise PermissionError("environment budget reservation stale")
            db.execute("UPDATE environment_budget_accounts SET consumed_operations=consumed_operations+1,consumed_duration_ms=consumed_duration_ms+?,revision=revision+1,updated_at=? WHERE budget_ref=? AND owner_scope=?",(elapsed,now.isoformat(),row["budget_ref"],row["owner_scope"]));db.commit()
    def fail(self,reservation_ref,error):
        now=datetime.now(timezone.utc)
        with self.store._write_lock,self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE");row=db.execute("SELECT * FROM environment_budget_reservations WHERE reservation_ref=? AND status='RESERVED'",(reservation_ref,)).fetchone()
            if row is None:db.rollback();raise PermissionError("environment budget reservation unavailable")
            elapsed=max(1,int((now-_dt(row["reserved_at"])).total_seconds()*1000));receipt={"outcome":"FAILED_BEFORE_RECEIPT","failure_class":type(error).__name__,"reservation_released":True}
            changed=db.execute("UPDATE environment_budget_reservations SET status='FAILED',terminal_at=?,elapsed_ms=?,receipt_json=? WHERE reservation_ref=? AND status='RESERVED'",(now.isoformat(),elapsed,json.dumps(receipt,sort_keys=True),reservation_ref)).rowcount
            if changed!=1:db.rollback();raise PermissionError("environment budget reservation stale")
            db.execute("UPDATE environment_budget_accounts SET revision=revision+1,updated_at=? WHERE budget_ref=? AND owner_scope=?",(now.isoformat(),row["budget_ref"],row["owner_scope"]));db.commit()

class _RegistrationAuthority:
    def __init__(self,store,clock):self.store,self.clock=store,clock
    def authorize_registration(self,authority_ref,**expected):
        with self.store.connect() as db:row=db.execute("SELECT owner_scope,status,data_json FROM approvals WHERE approval_id=?",(authority_ref,)).fetchone()
        if not row or row["status"]!="ACTIVE":raise PermissionError("lock registration approval unavailable")
        data=json.loads(row["data_json"])
        if row["owner_scope"]!=expected["owner_scope"] or any(data.get(k)!=v for k,v in expected.items()):raise PermissionError("lock registration authority mismatch")
        deadline=_dt(data["expires_at"])
        if self.clock()>=deadline:raise PermissionError("lock registration approval expired")
        return SimpleNamespace(deadline=deadline)

class ManagedJobEnvironmentProcessPort:
    def __init__(self,dispatcher,control,authority,*,binding_hook=None):
        self.dispatcher,self.control,self.authority,self.binding_hook=dispatcher,control,authority,binding_hook;self.local=threading.local()
        with control.store._write_lock,control.store.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS environment_managed_children(child_id TEXT PRIMARY KEY,parent_authority_fingerprint TEXT NOT NULL,parent_authority_ref TEXT NOT NULL,parent_grant_ref TEXT NOT NULL,parent_lease_ref TEXT NOT NULL,parent_fencing_token INTEGER NOT NULL,parent_owner_scope TEXT NOT NULL,parent_operation TEXT NOT NULL,parent_selector TEXT NOT NULL,parent_lock_hash TEXT NOT NULL,parent_deadline TEXT NOT NULL,child_approval_ref TEXT NOT NULL,child_grant_ref TEXT NOT NULL,child_lease_ref TEXT NOT NULL,child_selector_json TEXT NOT NULL,child_limits_json TEXT NOT NULL,status TEXT NOT NULL,created_at TEXT NOT NULL,terminal_at TEXT,parent_grant_expires_at TEXT,parent_lease_expires_at TEXT,child_approval_expires_at TEXT,child_lease_expires_at TEXT)")
            columns={row[1] for row in db.execute("PRAGMA table_info(environment_managed_children)")}
            for name in ("parent_grant_expires_at","parent_lease_expires_at","child_approval_expires_at","child_lease_expires_at"):
                if name not in columns:db.execute(f"ALTER TABLE environment_managed_children ADD COLUMN {name} TEXT")
    @contextmanager
    def context(self,principal,handle_id):
        old=getattr(self.local,"value",None);self.local.value=(principal,handle_id)
        try:yield
        finally:self.local.value=old
    def run(self,request):
        context=getattr(self.local,"value",None)
        if context is None:raise RuntimeError("managed environment process context absent")
        principal,handle_id=context;fact=request.authority;self.authority.assert_current(fact)
        if principal.owner_scope!=fact.owner_scope and not principal.is_operator:raise PermissionError("managed child principal differs from parent owner")
        required=("ram_mb","cpu_cores","processes","duration_seconds","disk_mb","gpu");parent_limits=dict(fact.limits)
        if set(parent_limits)!=set(required):raise PermissionError("managed child requires closed parent limit set")
        if any(type(parent_limits[k]) is not int or parent_limits[k]<0 for k in required[:-1]) or type(parent_limits["gpu"]) is not bool:raise PermissionError("parent limits invalid")
        now=datetime.now(timezone.utc);child_expiry=min(fact.deadline,fact.grant_expires_at,fact.lease_expires_at,now+timedelta(seconds=request.timeout_seconds+.5));remaining=(child_expiry-now).total_seconds()
        if remaining<1.3:raise PermissionError("parent expiry too short for minimum managed lease")
        argv=list(request.argv);target=str(Path(argv[0]).resolve(strict=True));cwd=getattr(request,"cwd",None);selector={"target":target,"cwd":cwd,"project_root":None,"argv":[target,*argv[1:]]};amount={"ram_mb":min(256,parent_limits["ram_mb"]),"cpu_cores":min(1,parent_limits["cpu_cores"]),"processes":min(4,parent_limits["processes"]),"duration_seconds":min(request.timeout_seconds,parent_limits["duration_seconds"],max(1,int(remaining-.5))),"disk_mb":min(256,parent_limits["disk_mb"]),"gpu":False}
        if any(amount[k]>parent_limits[k] for k in required[:-1]) or (amount["gpu"] and not parent_limits["gpu"]):raise PermissionError("managed child limits exceed parent")
        approval_id=grant_id=lease_id=child_id=None
        try:
            approval=self.control.create_approval(principal,{"capability":"process.run","subject_ref":target,"scope":principal.owner_scope,"expires_at":child_expiry.isoformat(),"expected_version":0});approval_id=approval["id"]
            lease_minutes=max(.02,min(5,(remaining-.5)/60));issued=self.control.create_grant(principal,{"scope":principal.owner_scope,"capability":"process.run","selector":selector,"amount":amount,"priority":0,"lease_minutes":lease_minutes});lease=issued["lease"];grant_id=issued["grant"]["grant_id"];lease_id=lease["lease_id"]
            actual_lease_expiry=_dt(lease["expires_at"])
            if actual_lease_expiry>child_expiry:raise PermissionError("child lease exceeds parent expiry")
            child_id="environment-child:"+str(uuid.uuid4())
            if self.binding_hook:self.binding_hook()
            self.authority.assert_current(fact)
            binding=(child_id,fact.fingerprint,fact.authority_ref,fact.grant_ref,fact.lease_ref,fact.fencing_token,fact.owner_scope,fact.operation,fact.environment_selector,fact.dependency_lock_hash,fact.deadline.isoformat(),approval_id,grant_id,lease_id,json.dumps(selector,sort_keys=True),json.dumps(amount,sort_keys=True),"ACTIVE",utc_now(),None,fact.grant_expires_at.isoformat(),fact.lease_expires_at.isoformat(),child_expiry.isoformat(),actual_lease_expiry.isoformat())
            with self.control.store._write_lock,self.control.store.connect() as db:db.execute("BEGIN IMMEDIATE");db.execute("INSERT INTO environment_managed_children VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",binding);db.commit()
            before=tree_hash(request.base_path) if request.base_path else None
            result=self.dispatcher.execute_managed_environment(principal,handle_id,{"argv":selector["argv"],"cwd":cwd,"target":target,"idempotency_key":"pyenv:"+hashlib.sha256((fact.fingerprint+child_id).encode()).hexdigest(),"expected_exit_codes":list(range(-255,256)),"approval_id":approval_id,"resource_grant_id":grant_id,"lease_id":lease_id,"fencing_token":lease["fencing_token"]});raw=result["receipts"][0]
        finally:self._compensate(child_id,approval_id,grant_id,lease_id)
        after=tree_hash(request.base_path) if request.base_path else None;mutated=before is not None and before!=after;timed=raw["termination_reason"]=="duration_hard_limit";outcome="UNKNOWN_BASE_MUTATION" if mutated else "TIMED_OUT_CLEANED" if timed else "COMPLETED"
        return ManagedProcessReceipt(int(raw["exit_code"]),result.get("_transient_stdout","") ,result.get("_transient_stderr","") ,timed,child_id,True,before,after,outcome,fact.fingerprint)
    def _compensate(self,child_id,approval_id,grant_id,lease_id):
        if not any((child_id,approval_id,grant_id,lease_id)):return
        with self.control.store._write_lock,self.control.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if child_id:db.execute("UPDATE environment_managed_children SET status='TERMINAL',terminal_at=? WHERE child_id=? AND status='ACTIVE'",(utc_now(),child_id))
            if lease_id:db.execute("UPDATE resource_leases SET status='REVOKED',fencing_token=fencing_token+1 WHERE lease_id=? AND status='ACTIVE'",(lease_id,))
            if grant_id:db.execute("UPDATE resource_grants SET status='REVOKED' WHERE grant_id=? AND status='ACTIVE'",(grant_id,))
            if approval_id:db.execute("UPDATE approvals SET status='REVOKED',version=version+1 WHERE approval_id=? AND status='ACTIVE'",(approval_id,))
            db.commit()

class LiveEnvironmentComposition:
    def __init__(self,store,control,dispatcher,*,deployment_root,requirements_path,runtime_python,installer_python,wheelhouse=None,trusted_index_url=None):
        self.store,self.control,self.dispatcher=store,control,dispatcher
        from .owner_python_packages import OwnerPythonPackages
        self.owner_packages = OwnerPythonPackages(self)
        with store.connect() as db:db.execute(SCOPED_MOUNT_DDL)
        clock=lambda:datetime.now(timezone.utc);owners=_StoreOwners(store);self.authority=ExistingOwnerEnvironmentControlAdapter(authority_owner=owners,grant_owner=owners,lease_owner=owners,fence_owner=owners,cancel_owner=owners,budget_owner=owners,clock=clock);self.locks=SQLiteAcceptedDependencyLockAdapter(store.db_path,registration_authority_port=_RegistrationAuthority(store,clock),clock=clock,write_lock=store._write_lock);self.repository=SQLitePythonEnvironmentRepository(store.db_path,write_lock=store._write_lock);self.process=ManagedJobEnvironmentProcessPort(dispatcher,control,self.authority);self.service=PythonEnvironmentService(self.repository,deployment_root=Path(deployment_root),requirements_path=Path(requirements_path),wheelhouse=Path(wheelhouse) if wheelhouse else None,trusted_index_url=trusted_index_url,runtime_python=runtime_python,installer_python=installer_python,authority_port=self.authority,accepted_lock_port=self.locks,cancel_budget_port=self.authority,provision_process=self.process,python_process=self.process)
    def execute(self,principal,handle_id,tool_id,args):
        if tool_id=="environment.initialize" and not principal.is_operator:raise DomainFault(403,"ENVIRONMENT_INITIALIZE_DENIED","authorization","Only an operator may initialize the deployment base")
        if tool_id == "environment.provision" and "packages" in args:
            if any(name in args for name in ("lock_ref", "expected_lock_sha256", "authority_ref")):
                raise DomainFault(422, "ENVIRONMENT_ARGUMENT_INVALID", "validation", "Use packages or explicit accepted-lock references, not both")
            value = self.owner_packages.provision(principal, handle_id, args)
            return {"status":"ok", "content":value, "receipts":[], "usage":{"producer":"managed-owner-packages", "side_effect":"owner-scoped"}}
        if tool_id in {"environment.inspect", "environment.readiness"} and not args:
            return {"status":"ok", "content":self.owner_packages.inspect(principal), "receipts":[], "usage":{"side_effect":"read-only"}}
        kw={"deployment_id":self.store.deployment_id,"owner_scope":principal.owner_scope}
        try:
            with self.process.context(principal,handle_id):
                if tool_id=="environment.initialize":value=self.service.ensure_base_initialized(deployment_id=self.store.deployment_id,authority_ref=args["authority_ref"])
                elif tool_id=="environment.inspect":value=self.service.inspect(**kw,lock_ref=args["lock_ref"],expected_lock_sha256=args["expected_lock_sha256"],authority_ref=args["authority_ref"])
                elif tool_id=="environment.readiness":value=self.service.readiness(**kw,lock_ref=args["lock_ref"],expected_lock_sha256=args["expected_lock_sha256"],authority_ref=args["authority_ref"])
                elif tool_id=="environment.provision":value=self.service.provision(**kw,lock_ref=args["lock_ref"],expected_lock_sha256=args["expected_lock_sha256"],authority_ref=args["authority_ref"])
                elif tool_id=="environment.release":value=self.service.release(**kw,authority_ref=args["authority_ref"])
                else:value=self.service.execute(**kw,lock_ref=args["lock_ref"],expected_lock_sha256=args["expected_lock_sha256"],code=args["code"],authority_ref=args["authority_ref"],timeout_seconds=int(args.get("timeout_seconds",10)))
        except (KeyError,ValueError) as exc:raise DomainFault(422,"ENVIRONMENT_ARGUMENT_INVALID","validation",str(exc)) from None
        except PermissionError as exc:raise DomainFault(403,"ENVIRONMENT_AUTHORITY_DENIED","authorization",str(exc)) from None
        except RuntimeError as exc:raise DomainFault(409,"ENVIRONMENT_NOT_READY","conflict",str(exc),retryable=True) from None
        return {"status":"ok","content":self._json(value),"receipts":[],"usage":{"producer":"managed-windows-job","side_effect":"owner-scoped"}}
    def register_lock(self,principal,body):
        owner=str(body.get("owner_scope") or principal.owner_scope)
        if owner!=principal.owner_scope and not principal.is_operator:raise DomainFault(403,"LOCK_OWNER_DENIED","authorization","Cannot register another owner's lock")
        entries=tuple(DependencyLockEntry(**x) for x in body["entries"]);lock=DependencyLock.create(entries);return self.locks.register_accepted(authority_ref=body["authority_ref"],owner_scope=owner,lock_ref=body["lock_ref"],lock=lock,lock_sha256=body["lock_sha256"],expected_revision=int(body["expected_revision"]),idempotency_key=body["idempotency_key"])
    def lock(self,principal,lock_ref,expected_hash):return self._json(self.locks.resolve_exact(principal.owner_scope,lock_ref,expected_hash))
    @classmethod
    def _json(cls,value):
        if hasattr(value,"__dataclass_fields__"):return {k:cls._json(v) for k,v in asdict(value).items()}
        if isinstance(value,(list,tuple)):return [cls._json(x) for x in value]
        if isinstance(value,(datetime,)):return value.isoformat()
        if hasattr(value,"value"):return value.value
        if isinstance(value,dict):return {k:cls._json(v) for k,v in value.items()}
        return value
