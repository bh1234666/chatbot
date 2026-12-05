"""Linux OS port for the original 009 process owner; no Agent/SQL state here.

Hard limits use a delegated cgroup-v2 subtree. Bubblewrap exposes one project,
read-only runtime files and a private procfs. Kernel task and aggregate-memory
limits are intentionally stricter than Windows process/per-process limits.
"""
from __future__ import annotations
import functools
import json
import os
from pathlib import Path
import signal
import subprocess as _subprocess
import sys
import threading
import time
import uuid

_LOCAL = threading.local()
_CONFIG = None
_FAULT = None
_MANAGER = 'native009-manager'
_PORT = Path(__file__).resolve().parent
_APP = _PORT.parent

def _error(code, message):
    if _FAULT is not None:
        return _FAULT(503, code, 'dependency', message)
    return RuntimeError(code + ': ' + message)

def _write(path, value):
    Path(path).write_text(str(value), encoding='ascii')

def _own_cgroup():
    for line in Path('/proc/self/cgroup').read_text().splitlines():
        if line.startswith('0::'):
            return Path('/sys/fs/cgroup') / line[3:].lstrip('/')
    raise _error('LINUX_CGROUP_V2_REQUIRED', 'Unified cgroup v2 is required')

def _prepare(cgroup_root=None):
    if sys.platform != 'linux':
        raise _error('LINUX_PLATFORM_REQUIRED', 'This port requires Linux')
    own = _own_cgroup().resolve()
    root = Path(cgroup_root).resolve() if cgroup_root else (own.parent if own.name == _MANAGER else own)
    if own != root and own != root / _MANAGER:
        raise _error('LINUX_CGROUP_SCOPE_INVALID', 'Cgroup root is not this service delegation')
    if root == Path('/sys/fs/cgroup'):
        raise _error('LINUX_CGROUP_SCOPE_INVALID', 'Global cgroup root cannot be delegated by this port')
    if not Path('/usr/bin/bwrap').is_file():
        raise _error('LINUX_BWRAP_REQUIRED', 'Bubblewrap is required for the process boundary')
    required = {'cpu', 'memory', 'pids'}
    available = set((root / 'cgroup.controllers').read_text().split())
    if not required.issubset(available):
        raise _error('LINUX_CGROUP_CONTROLLERS_MISSING', 'cpu, memory and pids delegation is required')
    manager = root / _MANAGER
    manager.mkdir(exist_ok=True)
    if own != manager:
        _write(manager / 'cgroup.procs', os.getpid())
    _write(root / 'cgroup.subtree_control', '+cpu +memory +pids')
    jobs = root / 'native009-jobs'
    jobs.mkdir(exist_ok=True)
    _write(jobs / 'cgroup.subtree_control', '+cpu +memory +pids')
    return {'root': root, 'jobs': jobs, 'bwrap': '/usr/bin/bwrap'}

def _safe_env():
    # An allowlist, not a list of known secret names. No API, DSH, proxy,
    # credential, PYTHONPATH or LD_PRELOAD variables enter process tools.
    return {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
            'LC_ALL': 'C.UTF-8', 'HOME': '/tmp', 'TMPDIR': '/tmp',
            'PYTHONDONTWRITEBYTECODE': '1'}

def _mounts(project, argv):
    args = ['/usr/bin/bwrap', '--unshare-user', '--unshare-pid', '--unshare-ipc',
            '--unshare-uts', '--unshare-net', '--unshare-cgroup', '--as-pid-1',
            '--die-with-parent', '--new-session', '--cap-drop', 'ALL',
            '--clearenv']
    for k, v in _safe_env().items():
        args += ['--setenv', k, v]
    for name in ('usr', 'lib', 'lib64', 'bin', 'sbin'):
        p = Path('/') / name
        if p.is_symlink():
            args += ['--symlink', os.readlink(p), str(p)]
        elif p.exists():
            args += ['--ro-bind', str(p), str(p)]
    for p in ('/etc/ld.so.cache', '/etc/ld.so.conf', '/etc/ld.so.conf.d',
              '/etc/ssl/certs', '/etc/localtime', '/etc/nsswitch.conf'):
        if Path(p).exists():
            args += ['--ro-bind', p, p]
    # Read-only code/dependency runtime; never bind the data, run or private dirs.
    for p in (_APP / 'venv', _APP / 'vendor'):
        if p.exists():
            args += ['--ro-bind', str(p), str(p)]
    exe = Path(str(argv[0]))
    if exe.is_absolute():
        environments = _APP / 'data' / 'python-environments'
        try:
            rel = exe.resolve().relative_to(environments.resolve())
            chosen = environments / rel.parts[0]
            if (chosen / 'pyvenv.cfg').exists():
                args += ['--ro-bind', str(chosen), str(chosen)]
        except (ValueError, IndexError, OSError):
            pass
    args += ['--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp',
             '--bind', str(project), str(project)]
    return args

class LinuxJob:
    def __init__(self, limits):
        if _CONFIG is None:
            raise _error('LINUX_PORT_NOT_READY', 'Linux execution port has not been installed')
        root = getattr(_LOCAL, 'project', None)
        if root is None:
            raise _error('LINUX_PROJECT_BOUNDARY_REQUIRED', 'Original process owner supplied no project')
        self.project = Path(root).resolve(strict=True)
        allowed = Path('/var/lib/run009/workspaces').resolve(strict=True)
        if self.project == allowed or not self.project.is_relative_to(allowed):
            raise _error('LINUX_PROJECT_BOUNDARY_INVALID', 'Process project must be one managed workspace')
        self.limits = dict(limits)
        self.group = _CONFIG['jobs'] / ('job-' + uuid.uuid4().hex)
        self.group.mkdir()
        self.handle = str(self.group)
        self.terminated = False
        self.termination_reason = None
        self.process = None
        self._closed = threading.Event()
        self._seen_pids = set()
        self._peak_observed = 0
        self._usage_cache = None
        self._monitor = None
        try:
            mb = int(limits.get('max_ram_mb', 0))
            pids = int(limits.get('max_processes', 0))
            cores = float(limits.get('max_cpu_cores', 0))
            if mb < 0 or pids < 0 or cores < 0:
                raise ValueError('Negative resource limit')
            # Namespace setup and the bwrap monitor consume kernel tasks too.
            if pids and pids < 2:
                raise _error('LINUX_PID_POLICY_TOO_SMALL', 'Namespace isolation requires a task ceiling of at least two')
            _write(self.group / 'memory.max', mb * 1024 * 1024 if mb else 'max')
            _write(self.group / 'memory.swap.max', 0)
            _write(self.group / 'memory.oom.group', 1)
            _write(self.group / 'pids.max', pids if pids else 'max')
            _write(self.group / 'cpu.max', f'{max(1000, int(cores * 100000))} 100000' if cores else 'max 100000')
            if not (self.group / 'cgroup.kill').exists():
                raise _error('LINUX_CGROUP_KILL_REQUIRED', 'Atomic descendant cancellation requires cgroup.kill')
            _LOCAL.job = self
        except BaseException:
            self.group.rmdir()
            raise

    def _start(self, argv, kwargs):
        if self.terminated:
            raise _error('PROCESS_FENCED_BEFORE_START', 'Original owner revoked process authority before launch')
        if kwargs.get('shell'):
            raise _error('LINUX_SHELL_MODE_DENIED', 'Original argv execution is required')
        cwd = Path(kwargs.get('cwd') or self.project).resolve(strict=True)
        if not cwd.is_relative_to(self.project):
            raise _error('LINUX_CWD_BOUNDARY_INVALID', 'Working directory is outside the original project')
        bwrap = _mounts(self.project, argv) + ['--chdir', str(cwd), '--'] + list(argv)
        command = [sys.executable, '-I', str(_PORT / 'launcher.py'), str(self.group), '--'] + bwrap
        kwargs = dict(kwargs)
        kwargs.pop('creationflags', None)
        kwargs.pop('preexec_fn', None)
        kwargs['start_new_session'] = True
        kwargs['env'] = _safe_env()
        self.process = _subprocess.Popen(command, **kwargs)
        _LOCAL.job = None
        return self.process

    def assign(self, process):
        if process is not self.process:
            raise _error('LINUX_PROCESS_IDENTITY_INVALID', 'Process was not launched by this job')
        if self.terminated:
            self.terminate()
            raise _error('PROCESS_FENCED_BEFORE_START', 'Original owner revoked process authority before assignment')
        # The trusted launcher joins the already limited cgroup before bwrap
        # or any user executable starts. No threaded preexec_fn is used.
        self._monitor = threading.Thread(target=self._watch, name='native009-job-meter', daemon=True)
        self._monitor.start()

    def _read_stats(self):
        def table(name):
            try:
                return {k: int(v) for k, v in (line.split() for line in (self.group / name).read_text().splitlines())}
            except FileNotFoundError:
                return {}
        def number(name):
            try:
                return int((self.group / name).read_text().strip())
            except (FileNotFoundError, ValueError):
                return 0
        try:
            pids = {int(x) for x in (self.group / 'cgroup.procs').read_text().split()}
        except FileNotFoundError:
            pids = set()
        self._seen_pids.update(pids)
        peak = number('memory.peak')
        self._peak_observed = max(self._peak_observed, peak)
        return table('cpu.stat'), table('memory.events'), table('pids.events'), number('pids.current'), number('pids.peak')

    def _watch(self):
        while not self._closed.wait(.05):
            try:
                cpu, _, _, _, _ = self._read_stats()
                seconds = float(self.limits.get('max_duration_seconds', 0))
                if seconds and cpu.get('user_usec', 0) >= seconds * 1_000_000:
                    self.termination_reason = 'job_user_cpu_time_hard_limit'
                    self.terminate()
                    return
            except OSError:
                return

    def terminate(self, code=137):
        self.terminated = True
        if self.group.exists():
            try:
                _write(self.group / 'cgroup.kill', 1)
            except FileNotFoundError:
                pass
        if self.process is not None and self.process.poll() is None:
            # Also covers a trusted launcher aborted before it joined cgroup.
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def usage(self):
        if self._usage_cache is not None:
            return self._usage_cache
        cpu, memory, pids, active, peak_tasks = self._read_stats()
        cores = float(self.limits.get('max_cpu_cores', 0))
        return {'producer': 'os', 'platform': 'linux-cgroup-v2+bubblewrap',
            'peak_job_memory_bytes': self._peak_observed,
            'peak_process_memory_bytes': self._peak_observed,
            'job_user_time_100ns': cpu.get('user_usec', 0) * 10,
            'job_kernel_time_100ns': cpu.get('system_usec', 0) * 10,
            'total_processes': len(self._seen_pids), 'active_processes': active,
            'terminated_processes': None,
            'memory_events': memory, 'pids_events': pids, 'peak_kernel_tasks': peak_tasks,
            'termination_reason': self.termination_reason,
            'measurement_semantics': {'peak_process_memory_bytes': 'aggregate cgroup peak, conservative upper bound, not exact per-process peak',
                'total_processes': 'sampled host pids, lower bound, not cumulative kernel fork count',
                'active_processes': 'kernel tasks including namespace monitor',
                'terminated_processes': 'unavailable; not fabricated'},
            'enforced_limits': {'max_ram_mb': int(self.limits.get('max_ram_mb', 0)),
                'max_cpu_cores': cores, 'cpu_hard_cap_percent': cores / max(1, os.cpu_count() or 1) * 100 if cores else None,
                'max_processes': int(self.limits.get('max_processes', 0)),
                'max_duration_seconds': int(self.limits.get('max_duration_seconds', 0)),
                'memory_scope': 'aggregate job, stricter than Windows per-process',
                'process_scope': 'all kernel tasks including bwrap, stricter than Windows process count',
                'duration_scope': 'original communicate wall timeout plus aggregate user CPU time guard'}}

    def close(self):
        if self._usage_cache is not None:
            return
        self.terminate()
        self._closed.set()
        if self._monitor is not None and self._monitor is not threading.current_thread():
            self._monitor.join(timeout=1)
        self._usage_cache = self.usage()
        for _ in range(50):
            try:
                self.group.rmdir()
                self.handle = None
                return
            except OSError:
                time.sleep(.02)
        raise _error('LINUX_JOB_DRAIN_FAILED', 'The job cgroup did not drain')

class SubprocessPort:
    CREATE_NEW_PROCESS_GROUP = 0
    def __getattr__(self, name):
        return getattr(_subprocess, name)
    def Popen(self, argv, *args, **kwargs):
        if args:
            raise _error('LINUX_PROCESS_ARGUMENTS_INVALID', 'Keyword process configuration is required')
        job = getattr(_LOCAL, 'job', None)
        if job is None:
            raise _error('LINUX_JOB_REQUIRED', 'Process dispatch requires the original job owner')
        return job._start(argv, kwargs)

def install(execution_module, *, cgroup_root=None):
    """Install once at application bootstrap; return OS readiness evidence."""
    global _CONFIG, _FAULT
    _FAULT = execution_module.DomainFault
    if getattr(execution_module, '_native009_linux_port', False):
        return {'ready': True, 'installed': True, 'cgroup_root': str(_CONFIG['root'])}
    _CONFIG = _prepare(cgroup_root)
    original = execution_module.ToolDispatcher._process
    @functools.wraps(original)
    def owned_process(self, principal, handle_id, *args, **kwargs):
        previous = getattr(_LOCAL, 'project', None)
        _LOCAL.project = self._project_root_for_handle(principal, handle_id)
        try:
            return original(self, principal, handle_id, *args, **kwargs)
        finally:
            _LOCAL.project = previous
            _LOCAL.job = None
    execution_module.WindowsJob = LinuxJob
    execution_module.subprocess = SubprocessPort()
    execution_module.ToolDispatcher._process = owned_process
    execution_module._native009_linux_port = True
    return {'ready': True, 'installed': True, 'cgroup_root': str(_CONFIG['root']),
            'controllers': ['cpu', 'memory', 'pids'], 'sandbox': 'bubblewrap-private-pid-project-only',
            'network': 'isolated; use original dedicated fetch/environment owners',
            'source_patch': 'none; explicit platform ports replace OS dependencies only'}
