"""On-demand packages for the existing managed Python execution owner."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import shutil
import threading
import uuid

from packaging.requirements import Requirement, InvalidRequirement
from packaging.utils import canonicalize_name

from .domain import DomainFault, future, utc_now
from . import runtime_ownership
from src.domain.python_environment.model import (
    DependencyLock, DependencyLockEntry, EnvironmentStatus, PythonEnvironmentState,
    PythonRuntimeIdentity,
)


def _failure(code, message):
    return DomainFault(409, code, "environment", message, retryable=True)


class OwnerPythonPackages:
    def __init__(self, composition):
        self.composition = composition
        self.store, self.control = composition.store, composition.control
        self.dispatcher = composition.dispatcher
        self._guard = threading.Lock()
        self._owners = {}

    def _mutex(self, owner):
        with self._guard:
            return self._owners.setdefault(owner, threading.RLock())

    def _root(self, owner):
        root = self.composition.service.deployment_root.resolve() / "owners"
        return root / hashlib.sha256(owner.encode()).hexdigest()[:24]

    def _state(self, principal):
        state = self.composition.repository.read(self.store.deployment_id, principal.owner_scope)
        if state is None:
            return None
        path = Path(state.environment_path).resolve()
        if not path.is_relative_to(self._root(principal.owner_scope).resolve()):
            raise _failure("ENVIRONMENT_PATH_INVALID", "Owner environment path differs from its scope")
        return state

    def _ready(self, principal):
        state = self._state(principal)
        if state is None or state.status is not EnvironmentStatus.READY:
            return state, False
        executable = Path(sys.executable).resolve()
        ready = (Path(state.runtime.executable_path).resolve() == executable
                 and state.runtime.executable_sha256 == hashlib.sha256(executable.read_bytes()).hexdigest().upper()
                 and state.base_requirements_sha256 == self._requirements_hash()
                 and (Path(state.environment_path) / "site-packages").is_dir())
        if ready:
            self._entries(state)
        return state, ready

    def _requirements_hash(self):
        return hashlib.sha256(self.composition.service.requirements_path.read_bytes()).hexdigest().upper()

    def inspect(self, principal):
        state, ready = self._ready(principal)
        return {"ready": ready, "status": (state.status.value if ready or state.status is not EnvironmentStatus.READY else "STALE") if state else "ABSENT",
                "owner_scope": principal.owner_scope,
                "environment_id": state.environment_id if state else None,
                "generation": state.generation if state else None,
                "packages": self._entries(state) if state else [],
                "reasons": [] if ready else ["OWNER_OVERLAY_ABSENT_OR_RUNTIME_CHANGED"]}

    def _entries(self, state):
        manifest = Path(state.environment_path) / "owner-lock.json"
        if not manifest.is_file():
            raise _failure("ENVIRONMENT_LOCK_MISSING", "Owner environment manifest is missing")
        data = json.loads(manifest.read_text(encoding="utf-8"))
        entries = [DependencyLockEntry(**entry) for entry in data["entries"]]
        if DependencyLock.create(entries).lock_sha256 != state.owner_lock_sha256:
            raise _failure("ENVIRONMENT_LOCK_CHANGED", "Owner environment manifest differs from accepted lock")
        return data["entries"]

    def argv(self, principal, script, extra):
        state, ready = self._ready(principal)
        target = str(Path(sys.executable).resolve(strict=True))
        if state is None or state.status is EnvironmentStatus.RELEASED:
            return [target, "-I", str(script), *extra]
        if not ready:
            raise _failure("ENVIRONMENT_NOT_READY", "Provision the owner packages again after the runtime change")
        self._entries(state)
        overlay = str(Path(state.environment_path) / "site-packages")
        bootstrap = ("import sys,runpy;sys.path.insert(0," + repr(overlay) + ");"
                     "sys.argv=" + repr([str(script), *extra]) + ";runpy.run_path(" + repr(str(script)) + ",run_name='__main__')")
        return [target, "-I", "-c", bootstrap]

    def _run(self, principal, handle, argv, cwd, key, timeout=120):
        target = str(Path(argv[0]).resolve(strict=True))
        selector = {"target": target, "cwd": str(cwd), "project_root": None, "argv": argv}
        policy = self.control.policy()["data"]
        timeout = min(timeout, int(policy["max_duration_seconds"]))
        amount = {"ram_mb": min(512, int(policy["max_ram_mb"])), "cpu_cores": 1,
                  "processes": min(4, int(policy["max_processes"])), "duration_seconds": timeout,
                  "disk_mb": min(512, int(policy["max_disk_mb"])), "gpu": False}
        approval = grant = lease = None
        try:
            approval = self.control.create_approval(principal, {"capability": "process.run", "subject_ref": target,
                "scope": principal.owner_scope, "expires_at": future(5), "expected_version": 0})["id"]
            issued = self.control.create_grant(principal, {"scope": principal.owner_scope, "capability": "process.run",
                "selector": selector, "amount": amount, "priority": 0, "lease_minutes": min(5, timeout / 60 + .5)})
            grant, lease = issued["grant"]["grant_id"], issued["lease"]
            result = self.dispatcher.execute_managed_environment(principal, handle, {"argv": argv, "cwd": str(cwd),
                "target": target, "idempotency_key": key, "expected_exit_codes": [0], "approval_id": approval,
                "resource_grant_id": grant, "lease_id": lease["lease_id"], "fencing_token": lease["fencing_token"]})
            if result.get("status") != "ok":
                unknown = result.get("status") == "unknown" or any(r.get("outcome") == "unknown" for r in result.get("receipts", []))
                raise DomainFault(409, "ENVIRONMENT_PACKAGE_PROCESS_UNKNOWN" if unknown else "ENVIRONMENT_PACKAGE_PROCESS_FAILED",
                    "uncertainty" if unknown else "environment", "Package process did not succeed: " +
                    str(result.get('_transient_stderr') or result.get('content') or 'see original process receipt')[-4000:], retryable=not unknown,
                    details={"installation_generation_preserved": True, "process_result": result})
            return result
        finally:
            # Same transient managed-process authority lifecycle as python.execute.
            with self.store._write_lock, self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if lease:
                    db.execute("UPDATE resource_leases SET status='REVOKED',fencing_token=fencing_token+1 WHERE lease_id=? AND status='ACTIVE'", (lease["lease_id"],))
                if grant:
                    db.execute("UPDATE resource_grants SET status='REVOKED' WHERE grant_id=? AND status='ACTIVE'", (grant,))
                if approval:
                    db.execute("UPDATE approvals SET status='REVOKED',version=version+1 WHERE approval_id=? AND status='ACTIVE'", (approval,))
                db.commit()

    def provision(self, principal, handle, args):
        packages = args.get("packages")
        if not isinstance(packages, list) or not packages or len(packages) > 32:
            raise DomainFault(422, "ENVIRONMENT_PACKAGES_INVALID", "validation", "packages must contain 1 to 32 package specifications")
        requested = {}
        for item in packages:
            if not isinstance(item, dict) or set(item) != {"requirement", "import_name"}:
                raise DomainFault(422, "ENVIRONMENT_PACKAGES_INVALID", "validation", "Each package needs requirement and import_name")
            try:
                requirement = Requirement(item["requirement"])
            except (InvalidRequirement, TypeError):
                raise DomainFault(422, "ENVIRONMENT_PACKAGES_INVALID", "validation", "Invalid package requirement") from None
            if requirement.url or requirement.marker or not isinstance(item["import_name"], str) or not all(p.isidentifier() for p in item["import_name"].split('.')):
                raise DomainFault(422, "ENVIRONMENT_PACKAGES_INVALID", "validation", "Use registry package specifications and dotted Python import names; URLs, paths and markers are not accepted")
            requested[canonicalize_name(requirement.name)] = {"requirement": str(requirement), "import_name": item["import_name"]}
        with self._mutex(principal.owner_scope):
            claim = runtime_ownership.current(self.store, handle)
            if claim is None or claim['owner_scope'] != principal.owner_scope:
                raise _failure("ENVIRONMENT_RUNTIME_REQUIRED", "On-demand installation needs the current accepted Runtime task")
            with self.store.connect() as db:
                snapshot = db.execute("SELECT payload FROM python_environments WHERE deployment_id=? AND owner_scope=?", (self.store.deployment_id, principal.owner_scope)).fetchone()
                expected_payload = snapshot[0] if snapshot else None
            current = self._state(principal)
            if current and (not expected_payload or json.loads(expected_payload)['generation'] != current.generation):
                raise _failure("ENVIRONMENT_GENERATION_CHANGED", "Owner environment changed; retry with the current package set")
            merged = {}
            if current and current.status is EnvironmentStatus.READY:
                merged = {canonicalize_name(Requirement(x["requirement"]).name): x for x in self._entries(current)}
            merged.update(requested)
            lock = DependencyLock.create(tuple(DependencyLockEntry(**item) for item in merged.values()))
            if current and current.owner_lock_sha256 == lock.lock_sha256 and self._ready(principal)[1]:
                return {**self.inspect(principal), "changed": False}
            lock_ref = "owner-packages:" + lock.lock_sha256
            key = hashlib.sha256((principal.owner_scope + lock_ref).encode()).hexdigest()
            approval = self.control.create_approval(principal, {"capability": "environment.provision", "subject_ref": lock_ref,
                "scope": principal.owner_scope, "expires_at": future(5), "expected_version": 0,
                "owner_scope": principal.owner_scope, "lock_ref": lock_ref, "lock_sha256": lock.lock_sha256,
                "expected_revision": 0, "idempotency_key": key})
            try:
                self.composition.locks.register_accepted(authority_ref=approval["id"], owner_scope=principal.owner_scope,
                    lock_ref=lock_ref, lock=lock, lock_sha256=lock.lock_sha256, expected_revision=0, idempotency_key=key)
            finally:
                self.control.revoke_approval(principal, approval["id"], {"expected_version": 0, "reason": "Accepted package lock registration complete"})
            root = self._root(principal.owner_scope).resolve()
            root.mkdir(parents=True, exist_ok=True)
            stage = (root / ("generation-" + uuid.uuid4().hex)).resolve()
            if not stage.is_relative_to(root):
                raise _failure("ENVIRONMENT_PATH_INVALID", "Owner generation escaped environment root")
            target = stage / "site-packages"
            target.mkdir(parents=True)
            installer = str(Path(self.composition.service.installer_python).resolve(strict=True))
            argv = [installer, "-I", "-m", "pip", "--python", str(Path(sys.executable).resolve()), "--isolated", "install", "--no-cache-dir", "--disable-pip-version-check",
                    "--only-binary=:all:", "--target", str(target)]
            service = self.composition.service
            if service.wheelhouse:
                argv += ["--no-index", "--find-links", str(service.wheelhouse)]
            elif service.trusted_index_url:
                argv += ["--index-url", service.trusted_index_url]
            else:
                argv += ["--index-url", "https://pypi.org/simple"]
            argv += [item.requirement for item in lock.entries]
            run_id = uuid.uuid4().hex
            try:
                receipts = self._run(principal, handle, argv, stage, "packages-install:" + run_id)
                executable = str(Path(sys.executable).resolve(strict=True))
                probe = "import sys,importlib,json,importlib.metadata;sys.path.insert(0," + repr(str(target)) + ");" + ";".join("importlib.import_module(" + repr(x.import_name) + ")" for x in lock.entries)
                probe += ";print(json.dumps({d.metadata['Name']:d.version for d in importlib.metadata.distributions(path=[" + repr(str(target)) + "])}))"
                checked = self._run(principal, handle, [executable, "-I", "-c", probe], stage, "packages-probe:" + run_id, 30)
                versions = {canonicalize_name(k):v for k,v in json.loads(checked['_transient_stdout'].splitlines()[-1]).items()}
                for entry in lock.entries:
                    requirement = Requirement(entry.requirement)
                    version = versions.get(canonicalize_name(requirement.name))
                    if version is None or not requirement.specifier.contains(version, prereleases=True):
                        self._remove_generation(principal.owner_scope, stage)
                        raise _failure('ENVIRONMENT_VERSION_MISMATCH', 'Installed owner distribution does not meet its requested version')
                (stage / "owner-lock.json").write_text(json.dumps({"entries": [dict(requirement=x.requirement, import_name=x.import_name, artifact_sha256=x.artifact_sha256, source_ref=x.source_ref) for x in lock.entries]}, sort_keys=True), encoding="utf-8")
            except DomainFault as exc:
                # A generation is private and unpublished. Remove it only when
                # the original managed receipt proves every child terminated.
                result = (getattr(exc, 'details', None) or {}).get('process_result') or {}
                receipts_ = result.get('receipts') or []
                if (exc.code != 'ENVIRONMENT_PACKAGE_PROCESS_UNKNOWN' and receipts_
                        and all(r.get('usage', {}).get('active_processes') == 0 for r in receipts_)
                        and result.get('status') != 'unknown'):
                    self._remove_generation(principal.owner_scope, stage)
                raise
            try:
                runtime = PythonRuntimeIdentity(executable, sys.version.split()[0], __import__('platform').machine(), hashlib.sha256(Path(executable).read_bytes()).hexdigest().upper())
                state = PythonEnvironmentState(self.store.deployment_id, principal.owner_scope, "pyenv:" + root.name,
                    runtime, self._requirements_hash(), lock.lock_sha256, EnvironmentStatus.READY,
                    current.generation + 1 if current else 1, str(stage), datetime.now(timezone.utc))
                with self.store._write_lock, self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT o.status,c.activation_epoch,c.stage FROM operations o JOIN runtime_checkpoints c ON c.handle_id=o.handle_id AND c.owner_scope=o.owner_scope WHERE o.handle_id=? AND o.owner_scope=?", (handle, principal.owner_scope)).fetchone()
                    if (not runtime_ownership.matches(self.store, db, claim) or row is None or row['status'] != 'running'
                            or row['activation_epoch'] != claim['activation_epoch'] or row['stage'] in {'paused','cancelled','completed','failed','stopped'}):
                        raise _failure("ENVIRONMENT_OPERATION_TERMINATED", "Owner installation was canceled; prior environment preserved")
                    accepted = db.execute("SELECT 1 FROM accepted_dependency_locks WHERE owner_scope=? AND lock_ref=? AND lock_sha256=? AND status='ACTIVE'", (principal.owner_scope, lock_ref, lock.lock_sha256)).fetchone()
                    if not accepted:
                        raise _failure("ENVIRONMENT_LOCK_CHANGED", "Accepted package lock changed before activation")
                    self.composition.repository.save_if_unchanged(state, expected_payload, connection=db)
                    db.commit()
            except BaseException:
                # All install/probe children are terminated here. CAS refusal
                # never leaves an unpublished successful generation behind.
                observed = self.composition.repository.read(self.store.deployment_id, principal.owner_scope)
                if observed is None or Path(observed.environment_path).resolve() != stage:
                    try:self._remove_generation(principal.owner_scope, stage)
                    except OSError:pass
                raise
            self._collect_old_generations(principal, handle, stage)
            return {**self.inspect(principal), "changed": True, "installation_receipts": receipts.get("receipts", [])}

    def _remove_generation(self, owner, path):
        root = self._root(owner).resolve()
        path = Path(path).resolve()
        if not path.is_relative_to(root) or path.parent != root or not path.name.startswith('generation-'):
            raise _failure('ENVIRONMENT_CLEANUP_SCOPE', 'Generation cleanup target is outside its original owner')
        if path.exists():
            shutil.rmtree(path)

    def _collect_old_generations(self, principal, handle, active):
        # Commit activation before deleting anything; a rollback must never
        # restore a pointer to an already removed previous generation.
        with self.store._write_lock, self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT payload FROM python_environments WHERE deployment_id=? AND owner_scope=?', (self.store.deployment_id, principal.owner_scope)).fetchone()
            busy = db.execute("SELECT 1 FROM runtime_execution_ownership WHERE owner_scope=? AND status='ACTIVE' AND handle_id<>? LIMIT 1", (principal.owner_scope, handle)).fetchone()
            unresolved = db.execute("SELECT 1 FROM tool_executions WHERE owner_scope=? AND status NOT IN ('COMPLETED','FAILED','CANCELED') LIMIT 1", (principal.owner_scope,)).fetchone()
            if row and Path(json.loads(row[0])['environment_path']).resolve() == active and not busy and not unresolved:
                for prior in self._root(principal.owner_scope).glob('generation-*'):
                    if prior.resolve() != active and (prior / 'owner-lock.json').is_file():
                        try:self._remove_generation(principal.owner_scope, prior)
                        except OSError:pass  # A held file stays for the next safe collection.
            db.commit()
