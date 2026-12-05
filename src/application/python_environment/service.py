"""Owner-isolated Python environments. Registry exposure is staged, not composed."""
from __future__ import annotations
from dataclasses import replace
from datetime import datetime,timezone
import hashlib,json,os,platform,shutil,subprocess,sys
from pathlib import Path
from src.domain.python_environment.model import *
from src.application.python_environment.ports import ProvisionProcessRequest,PythonProcessRequest

CAPABILITIES={"environment.inspect","environment.initialize","environment.provision","environment.readiness","environment.release","python.execute"}
class EnvironmentToolRegistry:
    """Staged module-local registry; no backend/runtime composition is claimed."""
    def __init__(self):self._tools={}
    def register(self,tool_id,handler):
        if tool_id not in CAPABILITIES or not callable(handler):raise ValueError("undeclared environment tool")
        self._tools[tool_id]=handler
    def resolve(self,tool_id):return self._tools.get(tool_id)
    def mounted(self):return tuple(sorted(self._tools))

class PythonEnvironmentService:
    def __init__(self,repository,*,deployment_root:Path,requirements_path:Path,authority_port,accepted_lock_port,cancel_budget_port,wheelhouse:Path|None=None,trusted_index_url:str|None=None,runtime_python:str|None=None,installer_python:str|None=None,provision_process=None,python_process=None,base_import_probes=(),clock=lambda:datetime.now(timezone.utc)):
        if wheelhouse is not None and trusted_index_url is not None:raise ValueError("choose wheelhouse or trusted index")
        if provision_process is None or python_process is None:raise ValueError("managed provision_process and python_process ports are required")
        if authority_port is None or accepted_lock_port is None or cancel_budget_port is None:raise ValueError("authoritative authority, accepted lock and cancel/budget ports are required")
        self.repository=repository;self.deployment_root=deployment_root.resolve();self.requirements_path=requirements_path.resolve();self.wheelhouse=wheelhouse.resolve() if wheelhouse else None;self.trusted_index_url=trusted_index_url;self.runtime_python=runtime_python or sys.executable;self.installer_python=installer_python or self.runtime_python;self.base_import_probes=tuple(base_import_probes);self.clock=clock;self.provision_process=provision_process;self.python_process=python_process;self.authority_port=authority_port;self.accepted_lock_port=accepted_lock_port;self.cancel_budget_port=cancel_budget_port
    def _authority(self,authority_ref,*,deployment_id,owner_scope,operation,selector,lock_hash):
        return self.authority_port.authorize_current(authority_ref,deployment_id=deployment_id,owner_scope=owner_scope,operation=operation,environment_selector=selector,dependency_lock_hash=lock_hash)
    def _dispatch(self,port,request,operation):
        fact=request.authority;self.authority_port.assert_current(fact);self.cancel_budget_port.assert_not_cancelled(fact);reservation=self.cancel_budget_port.reserve(fact,operation)
        try:receipt=port.run(request)
        except BaseException as exc:
            self.cancel_budget_port.fail(reservation,exc);raise
        if receipt.authority_fingerprint!=fact.fingerprint:
            error=PermissionError("process receipt authority mismatch");self.cancel_budget_port.fail(reservation,error);raise error
        self.cancel_budget_port.consume(reservation,receipt);return receipt
    def runtime_identity(self,authority,executable=None):
        p=Path(executable or self.runtime_python).resolve();probe=self._dispatch(self.provision_process,ProvisionProcessRequest((str(p),"-I","-c","import json,platform;print(json.dumps([platform.python_version(),platform.machine()]))"),"",(),None,authority,15,None),"runtime.identity_probe")
        if probe.exit_code:raise RuntimeError("runtime python probe failed")
        version,arch=json.loads(probe.stdout);return PythonRuntimeIdentity(str(p),version,arch,hashlib.sha256(p.read_bytes()).hexdigest().upper())
    @staticmethod
    def _controlled_env():
        keep=("SYSTEMROOT","WINDIR","TEMP","TMP","PATH","PATHEXT","COMSPEC","LANG","LC_ALL");env={k:os.environ[k] for k in keep if k in os.environ};env.update(PYTHONNOUSERSITE="1",PYTHONDONTWRITEBYTECODE="1",PIP_DISABLE_PIP_VERSION_CHECK="1",PIP_NO_INPUT="1");return env
    @staticmethod
    def _tree_hash(path):
        root=Path(path);h=hashlib.sha256()
        if not root.exists():return hashlib.sha256(b"ABSENT").hexdigest().upper()
        for p in sorted(x for x in root.rglob("*") if x.is_file()):h.update(p.relative_to(root).as_posix().encode());h.update(hashlib.sha256(p.read_bytes()).digest())
        return h.hexdigest().upper()
    def _validate_base(self,deployment_id):
        base=self.repository.read_base(deployment_id)
        if base and base.status is EnvironmentStatus.READY and self._tree_hash(base.environment_path)!=base.active_tree_sha256:
            base=replace(base,status=EnvironmentStatus.STALE,detail_code="BASE_TREE_MUTATED",updated_at=self.clock());self.repository.save_base(base)
        return base
    def _installer_ready(self,runtime,authority):
        try:
            pip=self._dispatch(self.provision_process,ProvisionProcessRequest((self.installer_python,"-m","pip","--version"),"",(),runtime,authority,15,None),"installer.pip_probe")
            probe=self._dispatch(self.provision_process,ProvisionProcessRequest((self.installer_python,"-I","-c","import json,platform;print(json.dumps([platform.python_version(),platform.machine()]))"),"",(),runtime,authority,15,None),"installer.identity_probe")
            version,arch=json.loads(probe.stdout)
            return pip.exit_code==0 and probe.exit_code==0 and version.split('.')[:2]==runtime.version.split('.')[:2] and arch==runtime.architecture
        except (OSError,subprocess.SubprocessError,ValueError,json.JSONDecodeError):return False
    def ensure_base_initialized(self,*,deployment_id,authority_ref):
        now=self.clock();lock_hash=hashlib.sha256(self.requirements_path.read_bytes()).hexdigest().upper();authority=self._authority(authority_ref,deployment_id=deployment_id,owner_scope="deployment/system",operation="environment.initialize",selector="base:"+deployment_id,lock_hash=lock_hash);runtime=self.runtime_identity(authority);fingerprint=digest((runtime.fingerprint,lock_hash));current=self._validate_base(deployment_id)
        if current and current.base_fingerprint==fingerprint and current.status is EnvironmentStatus.READY and Path(current.environment_path,"site-packages").is_dir():return current
        generation=1 if current is None else current.generation+1;base_root=self.deployment_root/"base";active=base_root/fingerprint;staging=base_root/("staging-"+fingerprint[:16]);state=PythonBaseEnvironmentState(deployment_id,fingerprint,runtime,lock_hash,digest("PROVISIONING"),EnvironmentStatus.PROVISIONING,generation,str(staging),"PROVISIONING",now);self.repository.save_base(state)
        if not self._installer_ready(runtime,authority):
            failed=replace(state,status=EnvironmentStatus.FAILED,detail_code="INSTALLER_UNAVAILABLE",updated_at=self.clock());self.repository.save_base(failed);return failed
        try:
            shutil.rmtree(staging,ignore_errors=True);target=staging/"site-packages";target.mkdir(parents=True)
            cmd=[self.installer_python,"-m","pip","install","--target",str(target),"-r",str(self.requirements_path)]
            if self.wheelhouse:cmd += ["--no-index","--find-links",str(self.wheelhouse)]
            elif self.trusted_index_url:cmd += ["--index-url",self.trusted_index_url]
            else:raise RuntimeError("base installation requires wheelhouse or trusted index")
            receipt=self._dispatch(self.provision_process,ProvisionProcessRequest(tuple(cmd),str(target),self.base_import_probes,runtime,authority,300,None),"base.install")
            if receipt.timed_out or receipt.exit_code:raise RuntimeError("base pip install failed: "+receipt.stderr[-1000:])
            probe="import sys;sys.path.insert(0,"+repr(str(target))+");"+";".join(f"import {x}" for x in self.base_import_probes)
            receipt=self._dispatch(self.provision_process,ProvisionProcessRequest((runtime.executable_path,"-I","-c",probe),str(target),self.base_import_probes,runtime,authority,30,None),"base.probe")
            if receipt.exit_code:raise RuntimeError("base import probe failed")
            if active.exists():active.replace(base_root/("quarantine-"+fingerprint[:16]+"-g"+str(generation)))
            staging.replace(active)
            for path in sorted(active.rglob("*"),reverse=True):
                try:path.chmod(0o555 if path.is_dir() else 0o444)
                except OSError:pass
            ready=replace(state,status=EnvironmentStatus.READY,environment_path=str(active),active_tree_sha256=self._tree_hash(active),detail_code="READY",updated_at=self.clock());self.repository.save_base(ready);return ready
        except Exception:
            shutil.rmtree(staging,ignore_errors=True);failed=replace(state,status=EnvironmentStatus.FAILED,detail_code="BASE_INSTALL_FAILED",updated_at=self.clock());self.repository.save_base(failed);return failed
    def _inspect(self,*,deployment_id,owner_scope,owner_lock_sha256):
        base=hashlib.sha256(self.requirements_path.read_bytes()).hexdigest().upper();base_state=self._validate_base(deployment_id);current=self.repository.read(deployment_id,owner_scope);p=Path(self.runtime_python).resolve();runtime_unchanged=bool(base_state and Path(base_state.runtime.executable_path)==p and p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest().upper()==base_state.runtime.executable_sha256);runtime=base_state.runtime if base_state else current.runtime if current else None;expected=digest((runtime.fingerprint,base,owner_lock_sha256.upper())) if runtime else ""
        return {"runtime":runtime,"base_requirements_sha256":base,"base_state":base_state,"base_probe_ready":bool(runtime_unchanged and base_state and base_state.base_fingerprint==digest((runtime.fingerprint,base)) and base_state.status is EnvironmentStatus.READY),"owner_lock_sha256":owner_lock_sha256.upper(),"current":current,"initialization_required":not runtime_unchanged or current is None or current.initialization_key!=expected}
    def inspect(self,*,deployment_id,owner_scope,lock_ref,expected_lock_sha256,authority_ref):
        lock=self.accepted_lock_port.resolve_exact(owner_scope,lock_ref,expected_lock_sha256);safe=hashlib.sha256(owner_scope.encode()).hexdigest()[:24];fact=self._authority(authority_ref,deployment_id=deployment_id,owner_scope=owner_scope,operation="environment.inspect",selector="pyenv:"+safe,lock_hash=lock.lock_sha256);self.authority_port.assert_current(fact);self.cancel_budget_port.assert_not_cancelled(fact);return self._inspect(deployment_id=deployment_id,owner_scope=owner_scope,owner_lock_sha256=lock.lock_sha256)
    def provision(self,*,deployment_id,owner_scope,lock_ref,expected_lock_sha256,authority_ref):
        now=self.clock();safe=hashlib.sha256(owner_scope.encode()).hexdigest()[:24];selector="pyenv:"+safe;dependency_lock=self.accepted_lock_port.resolve_exact(owner_scope,lock_ref,expected_lock_sha256);owner_lock_sha256=dependency_lock.lock_sha256;authority=self._authority(authority_ref,deployment_id=deployment_id,owner_scope=owner_scope,operation="environment.provision",selector=selector,lock_hash=owner_lock_sha256)
        base_state=self._validate_base(deployment_id);info=self._inspect(deployment_id=deployment_id,owner_scope=owner_scope,owner_lock_sha256=owner_lock_sha256);current=info["current"]
        expected_base=digest((info["runtime"].fingerprint,info["base_requirements_sha256"]))
        if base_state is None or base_state.status is not EnvironmentStatus.READY or base_state.base_fingerprint!=expected_base:raise RuntimeError("BASE_INITIALIZATION_REQUIRED")
        if current and not info["initialization_required"] and current.status is EnvironmentStatus.READY:
            r=EnvironmentReceipt(digest((selector,"unchanged")),"environment.provision",deployment_id,owner_scope,selector,current.initialization_key,False,current.status,"UNCHANGED",now);self.repository.save_receipt(r);return r
        owner_root=(self.deployment_root/"owners"/safe).resolve();active=owner_root/"active";staging=owner_root/("staging-"+digest((now.isoformat(),owner_lock_sha256))[:16]);generation=1 if current is None else current.generation+1
        state=PythonEnvironmentState(deployment_id,owner_scope,selector,info["runtime"],info["base_requirements_sha256"],owner_lock_sha256.upper(),EnvironmentStatus.PROVISIONING,generation,str(staging),now);self.repository.save(state)
        try:
            staging.mkdir(parents=True);target=staging/"site-packages";target.mkdir();packages=tuple(x.requirement for x in dependency_lock.entries);imports=tuple(x.import_name for x in dependency_lock.entries)
            if packages:
                cmd=[self.installer_python,"-m","pip","install","--target",str(target)]
                if self.wheelhouse:cmd += ["--no-index","--find-links",str(self.wheelhouse)]
                elif self.trusted_index_url:cmd += ["--index-url",self.trusted_index_url]
                else:raise RuntimeError("additional packages require wheelhouse or trusted index")
                receipt=self._dispatch(self.provision_process,ProvisionProcessRequest(tuple(cmd+list(packages)),str(target),imports,info["runtime"],authority,120,str(Path(base_state.environment_path))),"owner.install")
                if receipt.outcome=="UNKNOWN_BASE_MUTATION":self._mark_base_stale(deployment_id)
                if receipt.timed_out or receipt.exit_code or receipt.outcome=="UNKNOWN_BASE_MUTATION":raise RuntimeError("pip install failed or base mutated: "+receipt.stderr[-1000:])
            probe="import sys;sys.path.insert(0,"+repr(str(target))+");"+";".join("__import__("+repr(x)+")" for x in imports)
            receipt=self._dispatch(self.provision_process,ProvisionProcessRequest((info["runtime"].executable_path,"-I","-c",probe),str(target),imports,info["runtime"],authority,30,str(Path(base_state.environment_path))),"owner.probe")
            if receipt.outcome=="UNKNOWN_BASE_MUTATION":self._mark_base_stale(deployment_id)
            if receipt.exit_code or receipt.outcome=="UNKNOWN_BASE_MUTATION":raise RuntimeError("owner import probe failed or base mutated")
            (staging/"owner-lock.json").write_text(json.dumps({"packages":packages,"lock_sha256":owner_lock_sha256.upper()},sort_keys=True),encoding="utf-8")
            backup=owner_root/"previous";shutil.rmtree(backup,ignore_errors=True)
            if active.exists():active.replace(backup)
            staging.replace(active);shutil.rmtree(backup,ignore_errors=True)
            state=replace(state,status=EnvironmentStatus.READY,environment_path=str(active),updated_at=self.clock());self.repository.save(state);r=EnvironmentReceipt(digest((selector,state.initialization_key,generation)),"environment.provision",deployment_id,owner_scope,selector,state.initialization_key,True,state.status,"INITIALIZED",self.clock());self.repository.save_receipt(r);return r
        except Exception:
            shutil.rmtree(staging,ignore_errors=True);failed=replace(state,status=EnvironmentStatus.FAILED,updated_at=self.clock());self.repository.save(failed);self.repository.save_receipt(EnvironmentReceipt(digest((selector,"failed",generation)),"environment.provision",deployment_id,owner_scope,selector,failed.initialization_key,True,failed.status,"PROVISION_FAILED",self.clock()));raise
    def _readiness(self,*,deployment_id,owner_scope,owner_lock_sha256):
        i=self._inspect(deployment_id=deployment_id,owner_scope=owner_scope,owner_lock_sha256=owner_lock_sha256);s=i["current"];ready=bool(i["base_probe_ready"] and s and s.status is EnvironmentStatus.READY and not i["initialization_required"] and Path(s.environment_path,"site-packages").is_dir());return EnvironmentReadiness(ready,s.status if s else EnvironmentStatus.ABSENT,s.environment_id if s else None,() if ready else ("INITIALIZATION_OR_IMPORT_PROBE_REQUIRED",))
    def readiness(self,*,deployment_id,owner_scope,lock_ref,expected_lock_sha256,authority_ref):
        lock=self.accepted_lock_port.resolve_exact(owner_scope,lock_ref,expected_lock_sha256);safe=hashlib.sha256(owner_scope.encode()).hexdigest()[:24];fact=self._authority(authority_ref,deployment_id=deployment_id,owner_scope=owner_scope,operation="environment.readiness",selector="pyenv:"+safe,lock_hash=lock.lock_sha256);self.authority_port.assert_current(fact);self.cancel_budget_port.assert_not_cancelled(fact);return self._readiness(deployment_id=deployment_id,owner_scope=owner_scope,owner_lock_sha256=lock.lock_sha256)
    def _mark_base_stale(self,deployment_id):
        base=self.repository.read_base(deployment_id)
        if base:self.repository.save_base(replace(base,status=EnvironmentStatus.STALE,detail_code="BASE_TREE_MUTATED",updated_at=self.clock()))
    def release(self,*,deployment_id,owner_scope,authority_ref):
        now=self.clock();s=self.repository.read(deployment_id,owner_scope)
        if s is None:raise RuntimeError("environment absent")
        authority=self._authority(authority_ref,deployment_id=deployment_id,owner_scope=owner_scope,operation="environment.release",selector=s.environment_id,lock_hash=s.owner_lock_sha256);self.authority_port.assert_current(authority);self.cancel_budget_port.assert_not_cancelled(authority);shutil.rmtree(Path(s.environment_path),ignore_errors=True);released=replace(s,status=EnvironmentStatus.RELEASED,updated_at=now);self.repository.save(released);r=EnvironmentReceipt(digest((s.environment_id,"release",now.isoformat())),"environment.release",deployment_id,owner_scope,s.environment_id,s.initialization_key,True,released.status,"RELEASED",now);self.repository.save_receipt(r);return r
    def execute(self,*,deployment_id,owner_scope,lock_ref,expected_lock_sha256,code,authority_ref,timeout_seconds=10):
        now=self.clock();dependency_lock=self.accepted_lock_port.resolve_exact(owner_scope,lock_ref,expected_lock_sha256);s=self.repository.read(deployment_id,owner_scope);selector=s.environment_id if s else "absent";authority=self._authority(authority_ref,deployment_id=deployment_id,owner_scope=owner_scope,operation="python.execute",selector=selector,lock_hash=dependency_lock.lock_sha256)
        if not self._readiness(deployment_id=deployment_id,owner_scope=owner_scope,owner_lock_sha256=dependency_lock.lock_sha256).ready:raise RuntimeError("python environment not ready")
        s=self.repository.read(deployment_id,owner_scope);base=self.repository.read_base(deployment_id);overlay=str(Path(s.environment_path)/"site-packages");base_packages=str(Path(base.environment_path)/"site-packages");bootstrap="import sys;sys.path[:0]="+repr([overlay,base_packages])+";exec("+repr(code)+",{'__name__':'__main__'})";receipt=self._dispatch(self.python_process,PythonProcessRequest((s.runtime.executable_path,"-I","-c",bootstrap),s.environment_path,authority,timeout_seconds,base.environment_path),"python.execute")
        if receipt.outcome=="UNKNOWN_BASE_MUTATION":self._mark_base_stale(deployment_id);raise RuntimeError("shared base mutation detected")
        r=PythonExecutionReceipt(digest((s.environment_id,code,now.isoformat())),s.environment_id,owner_scope,receipt.exit_code,receipt.stdout[-65536:],receipt.stderr[-65536:],digest(code),s.runtime.executable_sha256,now);self.repository.save_execution(r);return r
