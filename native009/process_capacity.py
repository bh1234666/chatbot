"""V2 candidate: explicit published no-hardware-quota mode, caller Python timeout.

No installation occurs on import. Native owners still create every approval,
grant, lease, intent, execution, receipt and completion proof.
"""
from contextvars import ContextVar
from copy import deepcopy
import functools
import hashlib
import inspect
import json
from pathlib import Path
import textwrap

VERSION = 'native009.process-capacity.v3'
HARDWARE = 'native009_process_hardware_limits'
TIMEOUT = 'native009_python_timeout_from_request'
AUTO_MARKER = '_native009_auto_python_timeout'
HARDWARE_DIMENSIONS = {'ram_mb','cpu_cores','processes','disk_mb'}
PINS = {
    'execution': '27521cb0968e061c6e4627fa51796ac889a6592c81d7aafd4a7e8614e6d92c38',
    'control': '2ec89a20b8a4a9de7220d0d566f0c9c48de547d2e427f0a056841bc0df18c666',
    'linux_job': '39dc9c4ee4fbf40c5507fcc78c9e0d8325b0d3b860e6a2bce328b6aa37dad062',
    'artifact_wal': 'ea8628dfe48aaa947eb9412921bc09654adb3801d334399f8ee270886a5290a2',
}
_AUTO = ContextVar('native009_exact_auto_python_grant', default=None)


def hardware_unlimited(policy):
    return isinstance(policy,dict) and policy.get(HARDWARE) is False


def _fingerprint(body):
    return json.dumps(body,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def _trusted_auto(control, principal, body, policy):
    return (policy.get(TIMEOUT) is True and body.get('capability') == 'process.run'
        and _AUTO.get() == (id(control),principal.owner_scope,_fingerprint(body)))


def skip_dimension(control, principal, body, policy, dimension):
    if hardware_unlimited(policy) and dimension in HARDWARE_DIMENSIONS:
        return True
    return dimension == 'duration_seconds' and _trusted_auto(control,principal,body,policy)


def lease_ceiling(control, principal, body, policy):
    if _trusted_auto(control,principal,body,policy):
        duration=(body.get('amount') or {}).get('duration_seconds')
        if type(duration) is int and duration > 0:
            return max(5.0,(duration+15)/60)
    return 5.0


def python_timeout(dispatcher, arguments):
    from backend.domain import DomainFault
    value=arguments.get('timeout_seconds',30)
    if type(value) is not int or value < 1:
        raise DomainFault(422,'PYTHON_TIMEOUT_INVALID','validation',
                          'timeout_seconds must be a positive integer')
    policy=dispatcher.control.policy()['data']
    if policy.get(TIMEOUT) is True:
        return value
    return max(1,min(value,120))


def create_python_grant(control, principal, body):
    """Only the patched original Python owner calls this process-local scope."""
    policy=control.policy()['data']
    if policy.get(TIMEOUT) is not True:
        return control.create_grant(principal,body)
    exact=deepcopy(body)
    exact['amount'][AUTO_MARKER]=True
    token=_AUTO.set((id(control),principal.owner_scope,_fingerprint(exact)))
    try:
        return control.create_grant(principal,exact)
    finally:
        _AUTO.reset(token)


def quota_exceeded(policy, used, additional):
    return not hardware_unlimited(policy) and bool(additional) and used+additional > int(policy['max_disk_mb'])*1024*1024


def _check(module,key):
    if hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest() != PINS[key]:
        raise RuntimeError('Original process capacity source differs: '+key)


def _compile(module, function, replacements, additions=None):
    source=textwrap.dedent(inspect.getsource(function))
    for old,new in replacements.items():
        if source.count(old) != 1:
            raise RuntimeError('Original owner method shape differs: '+function.__name__+': '+old)
        source=source.replace(old,new)
    namespace={**module.__dict__,**(additions or {})}
    exec(compile(source,__file__+':'+function.__name__,'exec'),namespace)
    return namespace[function.__name__]


def build_candidates(execution,control,artifact_wal):
    for module,key in [(execution,'execution'),(control,'control'),(artifact_wal,'artifact_wal')]:_check(module,key)
    additions={'_native009_python_timeout':python_timeout,'_native009_python_grant':create_python_grant,
        '_native009_skip_dimension':skip_dimension,'_native009_lease_ceiling':lease_ceiling,
        '_native009_hardware_unlimited':hardware_unlimited,'_native009_quota_exceeded':quota_exceeded}
    basic=_compile(execution,execution.ToolDispatcher._execute_basic_python,{
        'timeout = max(1, min(int(arguments.get("timeout_seconds", 30)), 120))':
            'timeout = _native009_python_timeout(self, arguments)',
        '"expires_at": future(3), "expected_version": 0})':
            '"expires_at": future(max(3, (timeout + 74) // 60 + 1)), "expected_version": 0})',
        'issued = self.control.create_grant(principal, {':
            'issued = _native009_python_grant(self.control, principal, {',
    },additions)
    grant=_compile(control,control.ControlServices.create_grant,{
        'for asked, limit in mapping.items():':
            'for asked, limit in mapping.items():\n'
            '            if _native009_skip_dimension(self, principal, body, policy_view["data"], asked):\n'
            '                continue',
        'not 0.02 <= float(lease_minutes) <= 5:':
            'not 0.02 <= float(lease_minutes) <= _native009_lease_ceiling(self, principal, body, policy_view["data"]):',
        'per_scope_limit = max(1, max_concurrency // 2)':
            'per_scope_limit = max(1, min(max_concurrency, int(policy_view["data"].get("native009_process_scope_concurrency", max_concurrency // 2))))',
    },additions)
    explain=_compile(control,control.ControlServices.explain,{
        'for asked, limit in mapping.items():':
            'for asked, limit in mapping.items():\n'
            '        if _native009_hardware_unlimited(policy) and asked in {"ram_mb","cpu_cores","processes","disk_mb"}:\n'
            '            continue',
    },additions)
    put=_compile(control,control.ControlServices.put_artifact,{
        'if additional_bytes and used_bytes + additional_bytes > quota_bytes:':
            'if _native009_quota_exceeded(policy_view["data"], used_bytes, additional_bytes):',
        'if current_additional and current_used + current_additional > current_quota:':
            'if _native009_quota_exceeded(current_policy["data"], current_used, current_additional):',
    },additions)
    commit=_compile(artifact_wal,artifact_wal.commit_upload_write,{
        "if policy is None or (additional and current_used + additional > int(json.loads(policy[0])['max_disk_mb']) * 1024 * 1024):":
            "if policy is None or _native009_quota_exceeded(json.loads(policy[0]), current_used, additional):",
    },additions)
    original_effective=execution.ToolDispatcher._effective_process_policy
    def effective(policy,amount):
        value=original_effective(policy,amount)
        if hardware_unlimited(policy):
            for key in ['max_ram_mb','max_cpu_cores','max_processes','max_disk_mb']:value[key]=0
            value['hardware_limits_enforced']=False
            value['hardware_limits_owner']='explicit original published resource policy'
        if policy.get(TIMEOUT) is True and amount.get(AUTO_MARKER) is True:
            timeout=amount.get('duration_seconds')
            if type(timeout) is not int or timeout < 1:raise RuntimeError('Invalid original Python timeout grant')
            value['max_duration_seconds']=timeout
        return value
    original_publish=control.ControlServices.update_policy
    @functools.wraps(original_publish)
    def publish(self,principal,body):
        from backend.domain import DomainFault
        patch=body.get('patch') or body.get('payload') or {}
        for key in [HARDWARE,TIMEOUT]:
            if key in patch and type(patch[key]) is not bool:
                raise DomainFault(422,'RESOURCE_POLICY_INVALID','validation',key+' must be an explicit boolean')
        scope_cap=patch.get("native009_process_scope_concurrency")
        if scope_cap is not None and (type(scope_cap) is not int or not 1 <= scope_cap <= 32):
            raise DomainFault(422,'RESOURCE_POLICY_INVALID','validation','native009_process_scope_concurrency must be 1..32')
        result=original_publish(self,principal,body)
        for key in [HARDWARE,TIMEOUT]:
            if key in patch and result['data'].get(key) is not patch[key]:
                raise RuntimeError('Original policy owner did not retain explicit process policy: '+key)
        return result
    return {'basic':basic,'grant':grant,'explain':explain,'effective':effective,
            'publish':publish,'put_artifact':put,'commit_upload_write':commit}


def install():
    from backend import execution,control,artifact_wal
    if getattr(execution.ToolDispatcher,'_native009_process_capacity_v2',False):return metadata()
    c=build_candidates(execution,control,artifact_wal)
    execution.ToolDispatcher._execute_basic_python=c['basic']
    execution.ToolDispatcher._effective_process_policy=staticmethod(c['effective'])
    control.ControlServices.create_grant=c['grant']
    control.ControlServices.explain=c['explain']
    control.ControlServices.update_policy=c['publish']
    control.ControlServices.put_artifact=c['put_artifact']
    artifact_wal.commit_upload_write=c['commit_upload_write']
    execution.ToolDispatcher._native009_process_capacity_v2=True
    return metadata()


def metadata():
    return {'version':VERSION,'policy_flags':{HARDWARE:False,TIMEOUT:True},
            'activation':'explicit policy publication required; existing grant snapshots stay unchanged',
            'python_timeout':'caller positive integer; no 120/285 clamp in published caller-timeout mode',
            'auto_python_lease':'exact trusted grant scope, requested timeout +15s; ordinary leases remain <=5min',
            'gpu_policy_changed':False,'concurrency_scope_fencing_and_success_owners_preserved':True}


def install_linux(linux_job):
    _check(linux_job,'linux_job')
    klass=linux_job.LinuxJob
    if getattr(klass,'_native009_process_capacity_v2',False):return
    original_init,original_usage=klass.__init__,klass.usage
    @functools.wraps(original_init)
    def initialize(self,limits):
        original_init(self,limits)
        if limits.get('hardware_limits_enforced') is False:
            linux_job._write(self.group/'memory.swap.max','max')
    watch=_compile(linux_job,klass._watch,{
        "if seconds and cpu.get('user_usec', 0) >= seconds * 1_000_000:":
            "if self.limits.get('hardware_limits_enforced') is not False and seconds and cpu.get('user_usec', 0) >= seconds * 1_000_000:",
    })
    @functools.wraps(original_usage)
    def usage(self):
        value=original_usage(self)
        if self.limits.get('hardware_limits_enforced') is False:
            value=deepcopy(value)
            value['enforced_limits']['hardware_limits_enforced']=False
            value['enforced_limits']['max_disk_mb']=0
            value['enforced_limits']['duration_scope']='original requested wall timeout only; no aggregate CPU-time quota'
        return value
    klass.__init__,klass._watch,klass.usage=initialize,watch,usage
    klass._native009_process_capacity_v2=True
