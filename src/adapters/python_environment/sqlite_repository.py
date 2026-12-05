from __future__ import annotations
import json,sqlite3
from contextlib import nullcontext
from pathlib import Path
from src.domain.python_environment.model import *

class SQLitePythonEnvironmentRepository:
    def __init__(self,path:Path,*,write_lock=None):
        self.write_lock=write_lock;self.db=sqlite3.connect(path,check_same_thread=False)
        with self._locked():self.db.execute("PRAGMA foreign_keys=ON");self.db.executescript('''CREATE TABLE IF NOT EXISTS python_base_environments(deployment_id TEXT PRIMARY KEY,payload TEXT NOT NULL);CREATE TABLE IF NOT EXISTS python_environments(deployment_id TEXT NOT NULL,owner_scope TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(deployment_id,owner_scope));CREATE TABLE IF NOT EXISTS python_environment_receipts(receipt_id TEXT PRIMARY KEY,payload TEXT NOT NULL);CREATE TABLE IF NOT EXISTS python_execution_receipts(receipt_id TEXT PRIMARY KEY,payload TEXT NOT NULL);''')
    def _locked(self):return self.write_lock if self.write_lock is not None else nullcontext()
    def _write(self,sql,args):
        with self._locked():
            try:self.db.execute("BEGIN IMMEDIATE");self.db.execute(sql,args);self.db.commit()
            except Exception:self.db.rollback();raise
    def close(self): self.db.close()
    def read(self,deployment_id,owner_scope):
        row=self.db.execute("SELECT payload FROM python_environments WHERE deployment_id=? AND owner_scope=?",(deployment_id,owner_scope)).fetchone()
        if not row:return None
        v=json.loads(row[0]);r=PythonRuntimeIdentity(**v.pop("runtime"));v["runtime"]=r;v["status"]=EnvironmentStatus(v["status"]);v["updated_at"]=__import__('datetime').datetime.fromisoformat(v["updated_at"]);return PythonEnvironmentState(**v)
    def save(self,v):
        p={k:getattr(v,k) for k in v.__dataclass_fields__};p["runtime"]={k:getattr(v.runtime,k) for k in v.runtime.__dataclass_fields__};p["status"]=v.status.value;p["updated_at"]=v.updated_at.isoformat();self._write("INSERT OR REPLACE INTO python_environments VALUES(?,?,?)",(v.deployment_id,v.owner_scope,json.dumps(p)))
    def save_if_unchanged(self,v,expected_payload,*,connection):
        if not connection.in_transaction:raise ValueError("Environment activation requires original transaction")
        row=connection.execute("SELECT payload FROM python_environments WHERE deployment_id=? AND owner_scope=?",(v.deployment_id,v.owner_scope)).fetchone()
        if (row[0] if row else None)!=expected_payload:raise RuntimeError("owner environment generation changed")
        p={k:getattr(v,k) for k in v.__dataclass_fields__};p["runtime"]={k:getattr(v.runtime,k) for k in v.runtime.__dataclass_fields__};p["status"]=v.status.value;p["updated_at"]=v.updated_at.isoformat()
        connection.execute("INSERT OR REPLACE INTO python_environments VALUES(?,?,?)",(v.deployment_id,v.owner_scope,json.dumps(p)))
    def read_base(self,deployment_id):
        row=self.db.execute("SELECT payload FROM python_base_environments WHERE deployment_id=?",(deployment_id,)).fetchone()
        if not row:return None
        v=json.loads(row[0]);v["runtime"]=PythonRuntimeIdentity(**v["runtime"]);v["status"]=EnvironmentStatus(v["status"]);v["updated_at"]=__import__('datetime').datetime.fromisoformat(v["updated_at"]);return PythonBaseEnvironmentState(**v)
    def save_base(self,v):
        p={k:getattr(v,k) for k in v.__dataclass_fields__};p["runtime"]={k:getattr(v.runtime,k) for k in v.runtime.__dataclass_fields__};p["status"]=v.status.value;p["updated_at"]=v.updated_at.isoformat();self._write("INSERT OR REPLACE INTO python_base_environments VALUES(?,?)",(v.deployment_id,json.dumps(p)))
    def _save(self,table,v):
        p={k:(getattr(v,k).value if isinstance(getattr(v,k),EnvironmentStatus) else getattr(v,k).isoformat() if hasattr(getattr(v,k),'isoformat') else getattr(v,k)) for k in v.__dataclass_fields__};self._write(f"INSERT OR REPLACE INTO {table} VALUES(?,?)",(v.receipt_id,json.dumps(p)))
    def save_receipt(self,v):self._save("python_environment_receipts",v)
    def save_execution(self,v):self._save("python_execution_receipts",v)

class SQLiteAcceptedDependencyLockAdapter:
    """Accepted-lock registry; registration is an owner/admin operation outside the service."""
    def __init__(self,path:Path,*,registration_authority_port,clock,write_lock=None):
        if registration_authority_port is None or clock is None:raise ValueError("registration authority and clock required")
        self.authority=registration_authority_port;self.clock=clock;self.write_lock=write_lock;self.db=sqlite3.connect(path,check_same_thread=False)
        with self._locked():self.db.executescript("CREATE TABLE IF NOT EXISTS accepted_dependency_locks(owner_scope TEXT NOT NULL,lock_ref TEXT NOT NULL,lock_sha256 TEXT NOT NULL,payload TEXT NOT NULL,revision INTEGER NOT NULL,status TEXT NOT NULL,PRIMARY KEY(owner_scope,lock_ref));CREATE TABLE IF NOT EXISTS accepted_dependency_lock_receipts(receipt_id TEXT PRIMARY KEY,idempotency_key TEXT UNIQUE NOT NULL,owner_scope TEXT NOT NULL,lock_ref TEXT NOT NULL,lock_sha256 TEXT NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL)");self.db.commit()
    def _locked(self):return self.write_lock if self.write_lock is not None else nullcontext()
    def close(self):self.db.close()
    def register_accepted(self,*,authority_ref,owner_scope,lock_ref,lock,lock_sha256,expected_revision,idempotency_key):
        if lock.lock_sha256!=lock_sha256:raise PermissionError("registration lock hash substitution")
        fact=self.authority.authorize_registration(authority_ref,owner_scope=owner_scope,lock_ref=lock_ref,lock_sha256=lock_sha256,expected_revision=expected_revision,idempotency_key=idempotency_key)
        if self.clock()>=fact.deadline:raise PermissionError("registration authority expired")
        with self._locked():
            try:
                self.db.execute("BEGIN IMMEDIATE");prior=self.db.execute("SELECT payload FROM accepted_dependency_lock_receipts WHERE idempotency_key=?",(idempotency_key,)).fetchone()
                if prior:
                    receipt=json.loads(prior[0])
                    if (receipt["owner_scope"],receipt["lock_ref"],receipt["lock_sha256"],receipt["expected_revision"])!=(owner_scope,lock_ref,lock.lock_sha256,expected_revision):raise PermissionError("idempotency substitution")
                    self.db.rollback();return receipt
                row=self.db.execute("SELECT revision FROM accepted_dependency_locks WHERE owner_scope=? AND lock_ref=?",(owner_scope,lock_ref)).fetchone();actual=0 if row is None else row[0]
                if actual!=expected_revision:raise RuntimeError("accepted lock stale revision")
                payload=json.dumps([{"requirement":x.requirement,"import_name":x.import_name,"artifact_sha256":x.artifact_sha256,"source_ref":x.source_ref} for x in lock.entries],sort_keys=True,separators=(",",":"));revision=actual+1
                if row is None:self.db.execute("INSERT INTO accepted_dependency_locks VALUES(?,?,?,?,?,?)",(owner_scope,lock_ref,lock.lock_sha256,payload,revision,"ACTIVE"))
                else:self.db.execute("UPDATE accepted_dependency_locks SET lock_sha256=?,payload=?,revision=?,status='ACTIVE' WHERE owner_scope=? AND lock_ref=? AND revision=?",(lock.lock_sha256,payload,revision,owner_scope,lock_ref,actual))
                receipt={"receipt_id":digest((authority_ref,idempotency_key,revision)),"owner_scope":owner_scope,"lock_ref":lock_ref,"lock_sha256":lock.lock_sha256,"expected_revision":expected_revision,"revision":revision};encoded=json.dumps(receipt,sort_keys=True);self.db.execute("INSERT INTO accepted_dependency_lock_receipts VALUES(?,?,?,?,?,?,?)",(receipt["receipt_id"],idempotency_key,owner_scope,lock_ref,lock.lock_sha256,revision,encoded));self.db.commit();return receipt
            except Exception:self.db.rollback();raise
    def resolve_exact(self,owner_scope,lock_ref,expected_hash):
        row=self.db.execute("SELECT lock_sha256,payload FROM accepted_dependency_locks WHERE owner_scope=? AND lock_ref=? AND status='ACTIVE'",(owner_scope,lock_ref)).fetchone()
        if not row or row[0].upper()!=expected_hash.upper():raise PermissionError("accepted lock mismatch")
        entries=tuple(DependencyLockEntry(**x) for x in json.loads(row[1]));return DependencyLock(entries,row[0])
