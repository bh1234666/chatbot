"""Independent process-governance guard.

This module deliberately has no dependency on the database, HTTP layer or
control services.  Callers submit an argv/cwd intent before spawning a process;
the guard validates the intent, records the live child, and can inspect/reap or
force-stop it.  Semantic task/tool authorization remains in the runtime; this
module is the common process-level enforcement point used by both runtime and
Supervisor.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Callable, Iterable


class ProcessGuardError(ValueError):
    """Raised when a process intent violates the process boundary."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass
class ProcessRecord:
    key: str
    pid: int
    executable: str
    argv: tuple[str, ...]
    cwd: str | None
    owner: str | None
    purpose: str
    network_intent: bool
    started_at: float
    status: str = "running"
    returncode: int | None = None


_WINDOWS_ABSOLUTE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]:[\\/][^\s\"'&|<>;,)]+)")
_POSIX_ABSOLUTE = re.compile(r"(?<![:/\w.])(/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.@+-]+)+)")
_REDIRECT = re.compile(r">{1,2}\s*([^\s&|<>;]+)")
_NETWORK_MARKERS = re.compile(
    r"(?i)(?:\bcurl(?:\.exe)?\b|\bwget(?:\.exe)?\b|\b(?:git)(?:\.exe)?\s+(?:clone|fetch|pull|push)\b|"
    r"\binvoke-(?:webrequest|restmethod)\b|\bftp(?:\.exe)?\b|\bssh(?:\.exe)?\b)"
)
_DANGEROUS_MARKERS = re.compile(
    r"(?i)(?:\b(?:format|diskpart|shutdown|logoff|taskkill|tskill|reg(?:\.exe)?|runas|schtasks|"
    r"takeown|icacls|cacls|bcdedit|vssadmin|wmic)\b|\b(?:del|erase|rmdir|rd)\s+/[sq])"
)
_DANGEROUS_EXECUTABLES = {
    "format", "diskpart", "shutdown", "poweroff", "halt", "reboot", "logoff",
    "taskkill", "tskill", "reg", "runas", "schtasks", "takeown", "icacls",
    "cacls", "bcdedit", "vssadmin", "wmic", "mkfs", "dd",
}
_NULL_SINKS = {"/dev/null", "nul", "con"}
_PY_DANGEROUS_TEXT = re.compile(
    r"(?i)(?:\b(?:shutdown|poweroff|reboot|logoff|taskkill|tskill|format|diskpart|runas|schtasks|"
    r"takeown|icacls|cacls|bcdedit|vssadmin|wmic)\b|"
    r"\b(?:os\.(?:system|popen|remove|unlink)|shutil\.(?:rmtree|move)|"
    r"pathlib\.(?:Path\.)?(?:unlink|rmdir)|subprocess\.(?:run|Popen|call)\s*\([^\n)]*shell\s*=\s*True)"
    r")")


def _inside(path: Path, roots: Iterable[Path]) -> bool:
    for root in roots:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            continue
    return False


class ProcessGuard:
    """Single process-level review, census, cleanup and kill facility."""

    def __init__(self, audit: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._audit = audit
        self._lock = threading.RLock()
        self._records: dict[str, ProcessRecord] = {}
        self._processes: dict[str, subprocess.Popen[Any]] = {}

    @staticmethod
    def inspect_intent(argv: list[str] | tuple[str, ...], cwd: str | Path | None = None,
                       *, allowed_roots: Iterable[str | Path] = (), purpose: str = "process",
                       allow_shell: bool = True) -> dict[str, Any]:
        if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(v, str) for v in argv):
            raise ProcessGuardError("PROCESS_ARGV_INVALID", "argv must be a non-empty string array")
        if any("\x00" in value for value in argv):
            raise ProcessGuardError("PROCESS_ARGV_INVALID", "argv contains a NUL byte")
        executable = shutil.which(argv[0]) or argv[0]
        executable_path = Path(executable).expanduser()
        try:
            executable_path = executable_path.resolve(strict=True)
        except OSError as exc:
            raise ProcessGuardError("PROCESS_EXECUTABLE_NOT_FOUND", "executable was not found",
                                    details={"requested": argv[0]}) from exc
        cwd_path: Path | None = None
        if cwd is not None:
            try:
                cwd_path = Path(cwd).expanduser().resolve(strict=True)
            except OSError as exc:
                raise ProcessGuardError("PROCESS_CWD_INVALID", "process cwd does not exist") from exc
            if not cwd_path.is_dir():
                raise ProcessGuardError("PROCESS_CWD_INVALID", "process cwd is not a directory")
        roots = tuple(Path(root).expanduser().resolve() for root in allowed_roots if root)
        if cwd_path is not None and roots and not _inside(cwd_path, roots):
            raise ProcessGuardError("PROCESS_CWD_OUTSIDE_ROOT", "process cwd is outside the allowed root")

        stem = executable_path.name.casefold()
        executable_stem = re.sub(r"\.(?:exe|com|cmd|bat|ps1)$", "", stem)
        if executable_stem in _DANGEROUS_EXECUTABLES:
            raise ProcessGuardError(
                "PROCESS_DANGEROUS_OPERATION", "the requested executable is restricted by the process guard",
                details={"purpose": purpose, "executable": executable_stem})
        is_shell = stem in {"cmd.exe", "powershell.exe", "pwsh.exe", "sh", "bash", "zsh"}
        command_text = " ".join(argv[1:])
        if is_shell and not allow_shell:
            raise ProcessGuardError("PROCESS_SHELL_DENIED", "shell execution is not allowed for this process intent")
        if is_shell and _DANGEROUS_MARKERS.search(command_text):
            raise ProcessGuardError("PROCESS_DANGEROUS_OPERATION", "shell payload contains a restricted operation",
                                    details={"purpose": purpose})

        referenced: list[str] = []
        for matcher in (_WINDOWS_ABSOLUTE, _POSIX_ABSOLUTE):
            referenced.extend(match.group(1) for match in matcher.finditer(command_text))
        outside = []
        for raw in referenced:
            if raw.casefold() in _NULL_SINKS:
                continue
            try:
                candidate = Path(raw).expanduser().resolve(strict=False)
            except (OSError, RuntimeError):
                continue
            if roots and not _inside(candidate, roots):
                outside.append(raw)
        redirects_outside: list[str] = []
        for match in _REDIRECT.finditer(command_text):
            raw = match.group(1).strip('"\'')
            if raw.casefold() in _NULL_SINKS:
                continue
            if roots:
                try:
                    if not _inside(Path(raw).expanduser().resolve(strict=False), roots):
                        redirects_outside.append(raw)
                except (OSError, RuntimeError):
                    redirects_outside.append(raw)
        if outside or redirects_outside:
            raise ProcessGuardError(
                "PROCESS_PATH_OUTSIDE_ROOT", "process command references a path outside the allowed root",
                details={"paths": outside[:16], "redirects": redirects_outside[:16]})
        network_intent = bool(_NETWORK_MARKERS.search(" ".join(argv)))
        return {"executable": str(executable_path), "argv": list(argv),
                "cwd": str(cwd_path) if cwd_path else None, "purpose": purpose,
                "shell": is_shell, "network_intent": network_intent,
                "allowed_roots": [str(root) for root in roots]}

    @staticmethod
    def inspect_script_text(script_text: str, *, path: str | None = None) -> dict[str, Any]:
        """Review generated Python source for obvious destructive execution.

        This is a narrow preflight, not a replacement for the runtime guard:
        normal computation, file reads and bounded writes remain allowed.  A
        script containing an explicit destructive command or shell=True is
        rejected before it can be written/executed.
        """
        text = str(script_text or "")
        match = _PY_DANGEROUS_TEXT.search(text)
        if match:
            raise ProcessGuardError(
                "PROCESS_DANGEROUS_OPERATION",
                "Python source contains a restricted destructive operation",
                details={"path": path, "marker": match.group(0)[:120]})
        return {"decision": "allow", "path": path, "script_bytes": len(text.encode("utf-8"))}

    def review(self, argv: list[str] | tuple[str, ...], cwd: str | Path | None = None, *,
               allowed_roots: Iterable[str | Path] = (), purpose: str = "process",
               allow_shell: bool = True, owner: str | None = None) -> dict[str, Any]:
        decision = self.inspect_intent(argv, cwd, allowed_roots=allowed_roots,
                                       purpose=purpose, allow_shell=allow_shell)
        decision.update({"decision": "allow", "owner": owner, "reviewed_at": time.time()})
        self._emit({"event": "process.reviewed", **decision})
        return decision

    def register(self, process: subprocess.Popen[Any], *, key: str, argv: list[str] | tuple[str, ...],
                 cwd: str | Path | None = None, owner: str | None = None,
                 purpose: str = "process", network_intent: bool | None = None) -> ProcessRecord:
        record = ProcessRecord(key=str(key), pid=int(process.pid), executable=str(argv[0]),
                               argv=tuple(argv), cwd=str(cwd) if cwd else None, owner=owner,
                               purpose=purpose, network_intent=bool(network_intent), started_at=time.time())
        with self._lock:
            self._records[record.key] = record
            self._processes[record.key] = process
        self._emit({"event": "process.registered", **asdict(record)})
        return record

    def poll(self, key: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            records = [self._records[key]] if key in self._records else list(self._records.values()) if key is None else []
            for record in records:
                if record.status == "running":
                    process = self._processes.get(record.key)
                    if process is not None:
                        result = process.poll()
                        if result is not None:
                            record.status, record.returncode = "exited", int(result)
            return [asdict(record) for record in records]

    def forget(self, key: str) -> None:
        with self._lock:
            self._records.pop(key, None)
            self._processes.pop(key, None)

    def terminate(self, key: str, *, force: bool = True) -> bool:
        with self._lock:
            record = self._records.get(key)
            process = self._processes.get(key)
        if record is None:
            return False
        try:
            if process is not None and process.poll() is not None:
                record.status, record.returncode = "exited", int(process.returncode)
                return False
            if os.name == "nt":
                subprocess.run(["taskkill.exe", "/PID", str(record.pid), "/T", "/F" if force else "/T"],
                               capture_output=True, timeout=10, check=False)
            else:
                os.kill(record.pid, signal.SIGKILL if force else signal.SIGTERM)
            record.status = "terminated"
            record.returncode = -9 if force else -15
            self._emit({"event": "process.terminated", **asdict(record), "force": force})
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    def reap(self, *, include_exited: bool = True) -> int:
        self.poll()
        with self._lock:
            stale = [key for key, record in self._records.items()
                     if record.status != "running" or include_exited and record.status == "exited"]
            for key in stale:
                self._records.pop(key, None)
                self._processes.pop(key, None)
            return len(stale)

    def snapshot(self) -> list[dict[str, Any]]:
        return self.poll()

    def _emit(self, event: dict[str, Any]) -> None:
        if self._audit is not None:
            try:
                self._audit(event)
            except Exception:
                pass
