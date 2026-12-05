"""Offline local process adapter with tree cleanup and base mutation detection."""
import hashlib,os,subprocess
from pathlib import Path
from src.application.python_environment.ports import ManagedProcessReceipt
def tree_hash(path):
    root=Path(path)
    if not root.exists():return hashlib.sha256(b"ABSENT").hexdigest().upper()
    h=hashlib.sha256()
    for p in sorted(x for x in root.rglob("*") if x.is_file()):h.update(p.relative_to(root).as_posix().encode());h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest().upper()
class LocalManagedPythonProcess:
    def __init__(self,controlled_env):self.env=controlled_env
    def run(self,request):
        before=tree_hash(request.base_path) if request.base_path else None
        flags=getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0)
        p=subprocess.Popen(request.argv,cwd=getattr(request,"cwd",None),env=self.env(),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,creationflags=flags)
        timed=False;confirmed=True
        try:out,err=p.communicate(timeout=request.timeout_seconds)
        except subprocess.TimeoutExpired:
            timed=True
            try:
                killed=subprocess.run(["taskkill","/T","/F","/PID",str(p.pid)],capture_output=True,timeout=10)
                p.wait(timeout=5);confirmed=p.poll() is not None and killed.returncode==0
            except Exception:
                try:p.kill();p.wait(timeout=5);confirmed=p.poll() is not None
                except Exception:confirmed=False
            out,err=p.communicate() if confirmed else ("","process tree termination unconfirmed")
        after=tree_hash(request.base_path) if request.base_path else None
        mutated=before is not None and before!=after
        outcome="UNKNOWN_BASE_MUTATION" if mutated else "TIMED_OUT_CLEANED" if timed and confirmed else "UNKNOWN_CLEANUP" if timed else "COMPLETED"
        return ManagedProcessReceipt(p.returncode if p.returncode is not None else -1,out,err,timed,f"local-tree-cleanup:{p.pid}",confirmed,before,after,outcome,request.authority.fingerprint)
