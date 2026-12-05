from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .domain import DomainFault, Principal, Store, new_id, scope_contains, utc_now


_QQ_LOG_CATEGORIES = frozenset({
    "transport", "inbox", "delivery", "group", "persona", "control", "diagnostic",
})
_QQ_DOMAIN_EVENTS = frozenset({
    "inbound.received", "inbox.processing", "inbox.followup_merged", "inbox.media_waiting",
    "inbox.terminal", "delivery.intent_committed", "delivery.dispatched", "delivery.sent",
    "delivery.failed", "delivery.unknown", "participant.joined", "participant.left",
    "conversation.group_channel_binding_updated", "conversation.group_admin_policy_updated",
    "persona.binding_created", "persona.binding_activated",
})
_SAFE_EVENT_FIELDS = frozenset({
    "action", "archive_id", "binding_id", "bot_identity", "business_key", "channel",
    "endpoint_id", "external_message_id", "fencing_token", "group_id", "handle_id",
    "http_status", "message_key", "outcome", "part_count", "part_index", "payload_hash",
    "persona_id", "persona_version", "reason", "retryable", "state", "status", "version",
    "watermark", "blind_resend", "receipt_present", "secret_stored", "secret_replaced",
})
_LOGIN_STATES = frozenset({
    "PROCESS_STOPPED", "PROCESS_STARTED", "NAPCAT_READY", "QQ_LOGGED_OUT", "QR_PENDING",
    "DEVICE_CONFIRMATION", "QQ_LOGGED_IN", "EXPIRED", "FAILED", "UNVERIFIED",
})

# Local freshness policy, not a claim about NapCat's configured interval.
# A connected socket alone cannot indefinitely refresh account verification.
QQ_ACCOUNT_OBSERVATION_MAX_AGE_SECONDS = 90


def _safe_event_payload(value: Any) -> dict[str, Any]:
    """Keep only non-secret, clause-useful QQ observation fields."""
    if not isinstance(value, dict):
        return {}
    result: dict[str, Any] = {}
    for key, item in value.items():
        normalized = str(key).lower().replace("-", "_")
        if normalized not in _SAFE_EVENT_FIELDS:
            continue
        if isinstance(item, (str, int, float, bool)) or item is None:
            result[normalized] = item
    return result


class QQAdminService:
    """QQ-specific Archive, group, botctl and transport administration.

    This service is deliberately separate from the generic Endpoint surface.  It
    never returns Persona secret material and never labels an unobserved account
    as online.  The only remote login calls made here are the real OneBot actions
    ``get_status`` and ``get_login_info``; QR/device login remains in NapCat's own
    UI unless a deployment explicitly configures a controlled login UI URL.
    """

    def __init__(self, store: Store, surfaces: Any, personas: Any, *,
                 local_login: dict[str, Any] | None = None, instance_nonce: str = ""):
        self.store = store
        self.surfaces = surfaces
        surfaces.qq_admin = self
        self.personas = personas
        self.control = surfaces.control
        self.local_login = dict(local_login or {})
        self.instance_nonce = instance_nonce
        self._local_process: subprocess.Popen | None = None
        self._local_error: dict[str, Any] | None = None
        from .archive_token_funding import ArchiveTokenFunding
        self.token_funding = ArchiveTokenFunding(store)
        with self.store.connect() as connection:
            connection.executescript("""
            CREATE TABLE IF NOT EXISTS qq_archives(
              archive_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,version INTEGER NOT NULL,
              status TEXT NOT NULL,name TEXT NOT NULL,persona_id TEXT NOT NULL,
              persona_version INTEGER NOT NULL,persona_fingerprint TEXT NOT NULL,
              last_summary TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS qq_group_archives(
              group_id TEXT NOT NULL,archive_id TEXT NOT NULL,owner_scope TEXT NOT NULL,
              persona_label TEXT NOT NULL,is_active INTEGER NOT NULL,created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,PRIMARY KEY(group_id,archive_id));
            CREATE INDEX IF NOT EXISTS idx_qq_group_archives_owner
              ON qq_group_archives(owner_scope,group_id,is_active);
            CREATE TABLE IF NOT EXISTS qq_archive_assignments(
              archive_id TEXT PRIMARY KEY,group_id TEXT NOT NULL,owner_scope TEXT NOT NULL,
              assigned_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS qq_admin_settings(
              owner_scope TEXT PRIMARY KEY,version INTEGER NOT NULL,current_archive_id TEXT,
              admin_group_id TEXT,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS qq_control_events(
              seq INTEGER PRIMARY KEY AUTOINCREMENT,event_id TEXT UNIQUE NOT NULL,
              owner_scope TEXT NOT NULL,category TEXT NOT NULL,event_type TEXT NOT NULL,
              level TEXT NOT NULL,group_id TEXT,archive_id TEXT,endpoint_id TEXT,
              public_json TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_qq_control_events_owner
              ON qq_control_events(owner_scope,seq DESC);
            CREATE TABLE IF NOT EXISTS qq_login_observations(
              endpoint_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,state TEXT NOT NULL,
              process_started INTEGER NOT NULL,napcat_ready INTEGER NOT NULL,
              onebot_connected INTEGER NOT NULL DEFAULT 0,qq_logged_in INTEGER NOT NULL,
              bot_identity TEXT,last_error TEXT,
              observed_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS qq_local_login_launches(
              endpoint_id TEXT PRIMARY KEY,owner_scope TEXT NOT NULL,instance_nonce TEXT NOT NULL,
              launcher_path TEXT NOT NULL,launcher_pid INTEGER NOT NULL,started_at TEXT NOT NULL,
              ownership TEXT NOT NULL,last_exit_code INTEGER,last_error TEXT,
              provider_pids_json TEXT NOT NULL DEFAULT '[]',
              provider_paths_json TEXT NOT NULL DEFAULT '[]');
            """)
            login_columns = {row["name"] for row in connection.execute(
                "PRAGMA table_info(qq_login_observations)").fetchall()}
            if "onebot_connected" not in login_columns:
                connection.execute(
                    "ALTER TABLE qq_login_observations ADD COLUMN onebot_connected INTEGER NOT NULL DEFAULT 0")
            launch_columns = {row["name"] for row in connection.execute(
                "PRAGMA table_info(qq_local_login_launches)").fetchall()}
            if "provider_pids_json" not in launch_columns:
                connection.execute(
                    "ALTER TABLE qq_local_login_launches ADD COLUMN provider_pids_json TEXT NOT NULL DEFAULT '[]'")
            if "provider_paths_json" not in launch_columns:
                connection.execute(
                    "ALTER TABLE qq_local_login_launches ADD COLUMN provider_paths_json TEXT NOT NULL DEFAULT '[]'")
            connection.execute(
                "INSERT OR IGNORE INTO qq_archive_assignments(archive_id,group_id,owner_scope,assigned_at) "
                "SELECT archive_id,MIN(group_id),owner_scope,MIN(created_at) FROM qq_group_archives "
                "GROUP BY archive_id,owner_scope")

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name != "nt":
            return False
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        try:
            return bool(ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)

    @staticmethod
    def _matching_processes(executable: Path) -> list[int]:
        if os.name != "nt" or not executable.is_file():
            return []
        import ctypes
        from ctypes import wintypes

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

        kernel32 = ctypes.windll.kernel32
        snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
        if snapshot in (0, ctypes.c_void_p(-1).value):
            return []
        target = os.path.normcase(str(executable.resolve()))
        result: list[int] = []
        entry = PROCESSENTRY32W(); entry.dwSize = ctypes.sizeof(entry)
        try:
            more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                pid = int(entry.th32ProcessID)
                handle = kernel32.OpenProcess(0x1000, False, pid)
                if handle:
                    try:
                        size = wintypes.DWORD(32768)
                        buffer = ctypes.create_unicode_buffer(size.value)
                        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                            if os.path.normcase(buffer.value) == target:
                                result.append(pid)
                    finally:
                        kernel32.CloseHandle(handle)
                more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snapshot)
        return sorted(result)

    @staticmethod
    def _process_snapshot() -> dict[int, dict[str, Any]]:
        """Return a read-only Windows process snapshot with verified image paths."""
        if os.name != "nt":
            return {}
        import ctypes
        from ctypes import wintypes

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

        kernel32 = ctypes.windll.kernel32
        snapshot_handle = kernel32.CreateToolhelp32Snapshot(0x2, 0)
        if snapshot_handle in (0, ctypes.c_void_p(-1).value):
            return {}
        result: dict[int, dict[str, Any]] = {}
        entry = PROCESSENTRY32W(); entry.dwSize = ctypes.sizeof(entry)
        try:
            more = kernel32.Process32FirstW(snapshot_handle, ctypes.byref(entry))
            while more:
                pid = int(entry.th32ProcessID)
                image_path = None
                handle = kernel32.OpenProcess(0x1000, False, pid)
                if handle:
                    try:
                        size = wintypes.DWORD(32768)
                        buffer = ctypes.create_unicode_buffer(size.value)
                        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                            image_path = buffer.value
                    finally:
                        kernel32.CloseHandle(handle)
                result[pid] = {"pid": pid, "parent_pid": int(entry.th32ParentProcessID),
                               "name": entry.szExeFile, "path": image_path}
                more = kernel32.Process32NextW(snapshot_handle, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snapshot_handle)
        return result

    @staticmethod
    def _is_descendant(snapshot: dict[int, dict[str, Any]], pid: int, ancestor_pid: int) -> bool:
        seen: set[int] = set()
        current = pid
        while current > 0 and current not in seen:
            seen.add(current)
            row = snapshot.get(current)
            if not row:
                return False
            parent = int(row.get("parent_pid") or 0)
            if parent == ancestor_pid:
                return True
            current = parent
        return False

    @staticmethod
    def _provider_entry(entry: dict[str, Any], discovery_root: Path, executable: Path) -> bool:
        path_text = str(entry.get("path") or "")
        if not path_text:
            return False
        try:
            image = Path(path_text).resolve(strict=True)
            root = discovery_root.resolve(strict=True)
        except OSError:
            return False
        try:
            inside_root = os.path.normcase(os.path.commonpath((str(image), str(root)))) == os.path.normcase(str(root))
        except ValueError:
            inside_root = False
        exact = False
        if executable.is_file():
            try:
                exact = os.path.normcase(str(image)) == os.path.normcase(str(executable.resolve()))
            except OSError:
                exact = False
        allowed_names = {"napcatwinbootmain.exe", "qq.exe", "node.exe"}
        return exact or (inside_root and image.name.lower() in allowed_names)

    def _owned_provider_processes(self, launcher_pid: int, *,
                                  exclude: set[int] | None = None) -> list[dict[str, Any]]:
        snapshot = self._process_snapshot()
        discovery_root = Path(str(self.local_login.get("discovery_root") or ""))
        executable = Path(str(self.local_login.get("executable_path") or ""))
        excluded = exclude or set()
        rows = []
        for pid, entry in snapshot.items():
            if pid in excluded or not self._provider_entry(entry, discovery_root, executable):
                continue
            if pid == launcher_pid or self._is_descendant(snapshot, pid, launcher_pid):
                rows.append(entry)
        return sorted(rows, key=lambda item: int(item["pid"]))

    @staticmethod
    def _visible_windows(pid: int) -> list[dict[str, Any]]:
        if os.name != "nt" or pid <= 0:
            return []
        import ctypes
        from ctypes import wintypes
        windows: list[dict[str, Any]] = []
        user32 = ctypes.windll.user32
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        @callback_type
        def visit(hwnd, _):
            owner_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
            if owner_pid.value == pid and user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                title = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, title, length + 1)
                windows.append({"handle": int(hwnd), "title": title.value[:256], "visible": True})
            return True

        user32.EnumWindows(visit, 0)
        return windows

    @staticmethod
    def _loopback_ui_reachable(url: Any) -> tuple[bool, str | None]:
        if not isinstance(url, str) or not url:
            return False, "NAPCAT_LOGIN_UI_NOT_CONFIGURED"
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or
                not parsed.hostname or parsed.hostname.lower() not in {"127.0.0.1", "localhost", "::1"} or
                parsed.username or parsed.password or parsed.query or parsed.fragment):
            return False, "NAPCAT_LOGIN_UI_DENIED"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            with socket.create_connection((parsed.hostname, port), timeout=1):
                return True, None
        except OSError as exc:
            return False, type(exc).__name__

    def _local_launch_view(self, endpoint_id: str) -> dict[str, Any]:
        launcher = Path(str(self.local_login.get("launcher_path") or ""))
        executable = Path(str(self.local_login.get("executable_path") or ""))
        enabled = self.local_login.get("enabled") is True and launcher.is_file()
        row = None
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT * FROM qq_local_login_launches WHERE endpoint_id=?", (endpoint_id,)).fetchone()
        pid = int(row["launcher_pid"]) if row else 0
        launcher_alive = self._pid_alive(pid)
        snapshot = self._process_snapshot()
        try:
            stored_provider_pids = [int(value) for value in json.loads(row["provider_pids_json"] or "[]")] if row else []
        except (TypeError, ValueError, json.JSONDecodeError):
            stored_provider_pids = []
        discovery_root = Path(str(self.local_login.get("discovery_root") or ""))
        providers = [snapshot[value] for value in stored_provider_pids
                     if value in snapshot and self._provider_entry(snapshot[value], discovery_root, executable)]
        provider_pids = [int(item["pid"]) for item in providers]
        active = bool(provider_pids)
        all_provider_pids = [item["pid"] for item in snapshot.values()
                             if self._provider_entry(item, discovery_root, executable)]
        external_provider_pids = sorted(set(all_provider_pids) - set(provider_pids))
        exit_code = None
        if self._local_process is not None and self._local_process.pid == pid:
            exit_code = self._local_process.poll()
            launcher_alive = exit_code is None
        windows = [window for provider_pid in provider_pids for window in self._visible_windows(provider_pid)]
        error = self._local_error
        if row and row["last_error"]:
            error = {"code": "NAPCAT_LOCAL_START_FAILED", "message": row["last_error"]}
        return {
            "available": enabled,
            "launcher_path": str(launcher.resolve()) if enabled else str(launcher),
            "executable_path": str(executable.resolve()) if executable.is_file() else None,
            "process_started": active,
            "launcher_pid": pid or None,
            "launcher_alive": launcher_alive,
            "provider_pids": provider_pids,
            "provider_processes": [{"pid": item["pid"], "name": item["name"], "path": item["path"]}
                                   for item in providers],
            "external_provider_pids": external_provider_pids,
            "visible_windows": windows,
            "visible_window_count": len(windows),
            "owned_by_deployment": bool(row and row["ownership"] == "inherited_deployment_job" and active),
            "ownership": row["ownership"] if row else None,
            "started_at": row["started_at"] if row else None,
            "exit_code": exit_code if exit_code is not None else (row["last_exit_code"] if row else None),
            "error": error,
            "action_hint": "在已打开的 NapCat/QQ 窗口扫码或完成设备确认" if active else
                           "点击“启动 NapCat/QQ 并登录”重试",
        }

    def start_local_login(self, principal: Principal, endpoint_id: str) -> dict[str, Any]:
        self._qq_endpoint(principal, endpoint_id)
        current = self._local_launch_view(endpoint_id)
        if current["process_started"]:
            return {**current, "reused": True, "login_state": "UNVERIFIED", "cache": "no-store"}
        launcher = Path(str(self.local_login.get("launcher_path") or ""))
        discovery_root = Path(str(self.local_login.get("discovery_root") or ""))
        try:
            resolved = launcher.resolve(strict=True)
            root = discovery_root.resolve(strict=True)
            if resolved.suffix.lower() not in {".bat", ".exe"} or root not in resolved.parents:
                raise ValueError("launcher is outside the configured NapCat discovery root")
            flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
            if resolved.suffix.lower() == ".exe" and os.name == "nt":
                utf8_launcher = Path(__file__).resolve().parent.parent / "tools" / "launch_napcat_utf8.bat"
                if not utf8_launcher.is_file():
                    raise RuntimeError("Packaged UTF-8 NapCat launcher is missing")
                command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "call",
                           str(utf8_launcher), str(resolved)]
            else:
                command = ([str(resolved)] if resolved.suffix.lower() == ".exe" else
                           [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "call", str(resolved)])
            before = self._process_snapshot()
            preexisting = {pid for pid, entry in before.items()
                           if self._provider_entry(entry, root, Path(str(self.local_login.get("executable_path") or "")))}
            self._local_process = subprocess.Popen(command, cwd=str(resolved.parent), env=os.environ.copy(),
                                                   creationflags=flags, close_fds=False)
            started_at = utc_now()
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "INSERT INTO qq_local_login_launches(endpoint_id,owner_scope,instance_nonce,launcher_path,"
                    "launcher_pid,started_at,ownership,last_exit_code,last_error,provider_pids_json,provider_paths_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(endpoint_id) DO UPDATE SET owner_scope=excluded.owner_scope,"
                    "instance_nonce=excluded.instance_nonce,launcher_path=excluded.launcher_path,"
                    "launcher_pid=excluded.launcher_pid,started_at=excluded.started_at,"
                    "ownership=excluded.ownership,last_exit_code=NULL,last_error=NULL,"
                    "provider_pids_json='[]',provider_paths_json='[]'",
                    (endpoint_id, principal.owner_scope, self.instance_nonce, str(resolved),
                     self._local_process.pid, started_at, "inherited_deployment_job", None, None, "[]", "[]"))
                self._event(connection, principal, "control", "qq.local_login_requested",
                            endpoint_id=endpoint_id, data={"endpoint_id": endpoint_id,
                                                           "status": "LAUNCHING"})
                connection.commit()
            self._local_error = None
            deadline = time.monotonic() + float(self.local_login.get("provider_start_timeout_seconds") or 15.0)
            providers: list[dict[str, Any]] = []
            while time.monotonic() < deadline:
                providers = self._owned_provider_processes(self._local_process.pid, exclude=preexisting)
                if providers:
                    break
                code = self._local_process.poll()
                if code is not None:
                    raise RuntimeError(f"NapCat launcher exited before a provider process started (exit={code})")
                time.sleep(.2)
            if not providers:
                raise RuntimeError("NapCat launcher remained alive but no owned NapCat/QQ provider process was observed")
            # A boot stub can exist briefly and then exit before QQ/NapCat is
            # usable.  Do not publish that transient PID as PROCESS_STARTED.
            stabilization_deadline = time.monotonic() + 1.2
            while time.monotonic() < stabilization_deadline:
                providers = self._owned_provider_processes(self._local_process.pid, exclude=preexisting)
                launcher_code = self._local_process.poll()
                provider_pids_now = {int(item["pid"]) for item in providers}
                if not providers or (launcher_code is not None and provider_pids_now == {self._local_process.pid}):
                    raise RuntimeError(
                        f"NapCat provider exited during startup stabilization (exit={launcher_code})")
                time.sleep(.2)
            provider_pids = [int(item["pid"]) for item in providers]
            provider_paths = [str(item["path"]) for item in providers]
            if os.name == "nt":
                console_helper = Path(__file__).resolve().parent.parent / "tools" / "set_napcat_console_utf8.py"
                try:
                    console_result = subprocess.run(
                        [sys.executable, str(console_helper), str(self._local_process.pid)],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000), timeout=5)
                    console_utf8 = console_result.returncode == 0
                except (OSError, subprocess.TimeoutExpired):
                    console_utf8 = False
            else:
                console_utf8 = None
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE qq_local_login_launches SET provider_pids_json=?,provider_paths_json=?,last_error=NULL "
                    "WHERE endpoint_id=?",
                    (json.dumps(provider_pids), json.dumps(provider_paths), endpoint_id))
                self._event(connection, principal, "control", "qq.local_login_started",
                            endpoint_id=endpoint_id, data={"endpoint_id": endpoint_id,
                                                           "status": "PROCESS_STARTED",
                                                           "console_utf8": console_utf8})
                connection.commit()
            view = self._local_launch_view(endpoint_id)
            return {**view, "reused": False, "login_state": "UNVERIFIED", "cache": "no-store"}
        except (OSError, ValueError, RuntimeError) as exc:
            code = self._local_process.poll() if self._local_process is not None else None
            failed_launcher_pid = self._local_process.pid if self._local_process is not None else 0
            if self._local_process is not None and self._local_process.poll() is None:
                self._local_process.terminate()
                try:
                    self._local_process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self._local_process.kill()
                    self._local_process.wait(timeout=2)
            if code is None and self._local_process is not None:
                code = self._local_process.poll()
            self._local_error = {"code": "NAPCAT_LOCAL_START_FAILED", "type": type(exc).__name__,
                                 "message": str(exc), "exit_code": code,
                                 "launcher_path": str(launcher), "launcher_pid": failed_launcher_pid}
            with self.store._write_lock, self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "INSERT INTO qq_local_login_launches(endpoint_id,owner_scope,instance_nonce,launcher_path,"
                    "launcher_pid,started_at,ownership,last_exit_code,last_error,provider_pids_json,provider_paths_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(endpoint_id) DO UPDATE SET last_exit_code=excluded.last_exit_code,"
                    "last_error=excluded.last_error,provider_pids_json='[]',provider_paths_json='[]'",
                    (endpoint_id, principal.owner_scope, self.instance_nonce, str(launcher), failed_launcher_pid,
                     utc_now(), "not_started", code, str(exc), "[]", "[]"))
                self._event(connection, principal, "diagnostic", "qq.local_login_failed", level="ERROR",
                            endpoint_id=endpoint_id, data={"endpoint_id": endpoint_id, "status": "FAILED"})
                connection.commit()
            raise DomainFault(503, "NAPCAT_LOCAL_START_FAILED", "dependency",
                              f"NapCat launcher failed: {exc}", retryable=True,
                              details={"launcher_path": str(launcher), "launcher_pid": failed_launcher_pid,
                                       "exit_code": code})

    @staticmethod
    def _group_id(group_id: str) -> str:
        group_id = str(group_id).strip()
        if not group_id.isdigit():
            raise DomainFault(422, "QQ_GROUP_ID_INVALID", "validation", "QQ group id must be numeric")
        return group_id

    @staticmethod
    def _in_scope(owner_scope: str, principal: Principal) -> bool:
        return scope_contains(principal.owner_scope, owner_scope) or scope_contains(owner_scope, principal.owner_scope)

    def _event(self, connection, principal: Principal, category: str, event_type: str,
               *, level: str = "INFO", group_id: str | None = None,
               archive_id: str | None = None, endpoint_id: str | None = None,
               data: dict[str, Any] | None = None) -> None:
        if category not in _QQ_LOG_CATEGORIES:
            raise ValueError("invalid QQ event category")
        safe = _safe_event_payload(data or {})
        connection.execute(
            "INSERT INTO qq_control_events(event_id,owner_scope,category,event_type,level,group_id,"
            "archive_id,endpoint_id,public_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (new_id("qq-event"), principal.owner_scope, category, event_type, level, group_id,
             archive_id, endpoint_id, json.dumps(safe, ensure_ascii=False), utc_now()))

    @staticmethod
    def _archive_view(row) -> dict[str, Any]:
        return {
            "id": row["archive_id"], "archive_id": row["archive_id"],
            "version": row["version"], "status": row["status"], "name": row["name"],
            "persona": {"stable_id": row["persona_id"], "version": row["persona_version"],
                        "fingerprint": row["persona_fingerprint"]},
            "last_summary": row["last_summary"], "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _archive_row(self, connection, principal: Principal, archive_id: str):
        row = connection.execute(
            "SELECT * FROM qq_archives WHERE archive_id=? AND owner_scope=?",
            (archive_id, principal.owner_scope)).fetchone()
        if not row:
            raise DomainFault(404, "QQ_ARCHIVE_NOT_FOUND", "not_found", "QQ Archive was not found")
        return row

    def archives(self, principal: Principal) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT a.*,x.group_id assigned_group_id FROM qq_archives a "
                "LEFT JOIN qq_archive_assignments x ON x.archive_id=a.archive_id "
                "WHERE a.owner_scope=? AND a.status='ACTIVE' "
                "ORDER BY a.updated_at DESC,a.archive_id", (principal.owner_scope,)).fetchall()
            settings = connection.execute(
                "SELECT current_archive_id FROM qq_admin_settings WHERE owner_scope=?",
                (principal.owner_scope,)).fetchone()
        current = settings["current_archive_id"] if settings else None
        return [{**self._archive_view(row), "group_id": row["assigned_group_id"],
                 "is_current": row["archive_id"] == current} for row in rows]

    def archive_get(self, principal: Principal, archive_id: str, *,
                    include_memory_revisions: bool = False, before_revision: int | None = None,
                    revision_limit: int = 20) -> dict[str, Any]:
        if (type(revision_limit) is not int or not 1 <= revision_limit <= 50
                or (before_revision is not None and (type(before_revision) is not int or before_revision < 1))):
            raise DomainFault(422, "QQ_ARCHIVE_REVISION_QUERY_INVALID", "validation", "Invalid revision page bounds")
        with self.store.connect() as connection:
            archive = self._archive_row(connection, principal, archive_id)
            result = self._archive_view(archive)
            if not include_memory_revisions:
                return result
            rows = connection.execute(
                "SELECT * FROM qq_archive_memory_revisions WHERE archive_id=? AND owner_scope=? "
                "AND (? IS NULL OR sequence<?) ORDER BY sequence DESC LIMIT ?",
                (archive_id, principal.owner_scope, before_revision, before_revision, revision_limit + 1)).fetchall()
            items = []
            for row in rows[:revision_limit]:
                items.append({
                    "sequence": row["sequence"], "revision_id": row["revision_id"],
                    "previous_revision_id": row["previous_revision_id"], "recorded_at": row["recorded_at"],
                    "before_memory": row["before_memory"], "after_memory": row["after_memory"],
                    "before_snapshot_status": ("SUPERSEDED_SNAPSHOT" if row["before_memory"] != row["after_memory"] else "UNCHANGED_SNAPSHOT"),
                    "change_reason": row["change_reason"], "reason_source": row["reason_source"],
                    "source_batch": json.loads(row["source_batch_json"]),
                    "original_record_retained": True, "valid_for_action": False,
                    "explanation": "Historical summary revision, not verified facts or an execution receipt. Superseded snapshot does not mean every fact in it was revoked.",
                })
            more = len(rows) > revision_limit
            result["memory_revisions"] = {"items": items, "has_more": more,
                "next_before_revision": items[-1]["sequence"] if more else None,
                "history_boundary": "Only updates recorded after revision tracking was installed; earlier discarded revisions cannot be reconstructed."}
            return result

    def _ensure_archive_persona_binding(self, connection, principal: Principal, archive_id: str,
                                        persona: dict[str, Any]) -> None:
        """Create an active, version-pinned binding without exposing its secret."""
        binding_id = f"binding:qq:archive:{archive_id}"
        now = utc_now()
        existing = connection.execute(
            "SELECT binding_id FROM persona_channel_bindings_v2 WHERE binding_id=?", (binding_id,)).fetchone()
        if existing:
            return
        connection.execute(
            "INSERT INTO persona_channel_bindings_v2 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (binding_id, principal.owner_scope, 1, "ACTIVE", persona["stable_id"], persona["version"],
             "qq", principal.owner_scope, archive_id, 100, "qq-archive-binding", now, now))
        self.store._append_event(
            connection, f"persona-binding:{binding_id}", "persona.binding_activated",
            principal.principal_id, {"binding_id": binding_id, "persona_id": persona["stable_id"],
                                     "persona_version": persona["version"], "channel": "qq",
                                     "archive_id": archive_id})

    def archive_create(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            raise DomainFault(422, "QQ_ARCHIVE_NAME_REQUIRED", "validation", "Archive name is required")
        persona_id = str(body.get("persona_id") or self.personas.manifest.get("qq", {}).get("stable_id") or "default-qq-chat-bot")
        persona = self.personas.get(principal, persona_id)
        if persona.get("status") != "PUBLISHED":
            raise DomainFault(409, "QQ_PERSONA_NOT_PUBLISHED", "conflict",
                              "Archive requires a published Persona version")
        requested_version = body.get("persona_version", persona["version"])
        if requested_version != persona["version"]:
            raise DomainFault(409, "QQ_PERSONA_VERSION_STALE", "conflict",
                              "Archive Persona version is not the currently published version")
        archive_id, now = new_id("qq-archive"), utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO qq_archives VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (archive_id, principal.owner_scope, 0, "ACTIVE", name.strip(), persona["stable_id"],
                 persona["version"], persona["fingerprint"], "", now, now))
            self._ensure_archive_persona_binding(connection, principal, archive_id, persona)
            connection.execute(
                "INSERT INTO qq_admin_settings VALUES(?,0,?,NULL,?) "
                "ON CONFLICT(owner_scope) DO UPDATE SET version=qq_admin_settings.version+1,"
                "current_archive_id=excluded.current_archive_id,updated_at=excluded.updated_at",
                (principal.owner_scope, archive_id, now))
            self._event(connection, principal, "persona", "qq.archive_created", archive_id=archive_id,
                        data={"archive_id": archive_id, "persona_id": persona["stable_id"],
                              "persona_version": persona["version"], "status": "ACTIVE"})
            self.store._append_event(connection, f"qq-archive:{archive_id}", "qq.archive_created",
                                     principal.principal_id, {"archive_id": archive_id,
                                                              "persona_id": persona["stable_id"],
                                                              "persona_version": persona["version"]})
            connection.commit()
        return self.archive_get(principal, archive_id)

    def _default_archive(self, principal: Principal) -> str:
        rows = self.archives(principal)
        if rows:
            current = next((row for row in rows if row["is_current"]), None)
            selected = current or rows[0]
            manifest_persona_id = str(self.personas.manifest.get("qq", {}).get("stable_id") or "")
            if (selected["persona"]["stable_id"] == "default-qq-chat-bot"
                    and manifest_persona_id and manifest_persona_id != "default-qq-chat-bot"):
                persona = self.personas.get(principal, manifest_persona_id)
                if persona.get("status") == "PUBLISHED":
                    archive_id, now = selected["archive_id"], utc_now()
                    with self.store._write_lock, self.store.connect() as connection:
                        connection.execute("BEGIN IMMEDIATE")
                        connection.execute(
                            "UPDATE qq_archives SET name=?,persona_id=?,persona_version=?,"
                            "persona_fingerprint=?,updated_at=? WHERE archive_id=? AND owner_scope=?",
                            (persona["name"], persona["stable_id"], persona["version"],
                             persona["fingerprint"], now, archive_id, principal.owner_scope))
                        connection.execute(
                            "UPDATE qq_group_archives SET persona_label=?,updated_at=? "
                            "WHERE archive_id=? AND owner_scope=?",
                            (persona["name"], now, archive_id, principal.owner_scope))
                        binding_id = f"binding:qq:archive:{archive_id}"
                        connection.execute(
                            "UPDATE persona_channel_bindings_v2 SET persona_id=?,persona_version=?,"
                            "version=version+1,updated_at=? WHERE binding_id=? AND owner_scope=?",
                            (persona["stable_id"], persona["version"], now,
                             binding_id, principal.owner_scope))
                        for table in ("group_controls", "group_memberships"):
                            rows_with_binding = connection.execute(
                                f"SELECT rowid,channel_binding_json FROM {table}"
                            ).fetchall()
                            for bound in rows_with_binding:
                                try:
                                    binding = json.loads(bound["channel_binding_json"] or "{}")
                                except (TypeError, ValueError, json.JSONDecodeError):
                                    continue
                                if binding.get("active_archive_id") != archive_id:
                                    continue
                                binding["active_persona_id"] = persona["stable_id"]
                                binding["persona_version"] = persona["version"]
                                connection.execute(
                                    f"UPDATE {table} SET channel_binding_json=? WHERE rowid=?",
                                    (json.dumps(binding, ensure_ascii=False), bound["rowid"]))
                        self.store._append_event(
                            connection, f"qq-archive:{archive_id}", "qq.archive_persona_repaired",
                            principal.principal_id, {"archive_id": archive_id,
                                "persona_id": persona["stable_id"],
                                "persona_version": persona["version"]})
                        connection.commit()
                    return archive_id
            return selected["archive_id"]
        default_persona = self.personas.manifest.get("qq", {})
        return self.archive_create(principal, {
            "name": str(default_persona.get("name") or "QQ 人设"),
            "persona_id": str(default_persona.get("stable_id") or "default-qq-chat-bot"),
        })["archive_id"]

    def ensure_default_archive(self, principal: Principal) -> dict[str, Any]:
        """Return the current Archive, creating the built-in default on first use."""
        archive_id = self._default_archive(principal)
        return self.archive_get(principal, archive_id)

    def groups(self, principal: Principal) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            memberships = connection.execute(
                "SELECT * FROM group_memberships WHERE owner_scope=? ORDER BY updated_at DESC,group_id",
                (principal.owner_scope,)).fetchall()
            settings = connection.execute(
                "SELECT admin_group_id FROM qq_admin_settings WHERE owner_scope=?",
                (principal.owner_scope,)).fetchone()
            result = []
            for membership in memberships:
                group_id = membership["group_id"]
                controls = connection.execute(
                    "SELECT * FROM group_controls WHERE group_id=?", (group_id,)).fetchone()
                links = connection.execute(
                    "SELECT ga.*,a.name,a.persona_id,a.persona_version,a.persona_fingerprint,a.last_summary "
                    "FROM qq_group_archives ga JOIN qq_archive_assignments x "
                    "ON x.archive_id=ga.archive_id AND x.group_id=ga.group_id "
                    "JOIN qq_archives a ON a.archive_id=ga.archive_id "
                    "WHERE ga.group_id=? AND ga.owner_scope=? AND a.status='ACTIVE' ORDER BY ga.is_active DESC,a.updated_at DESC",
                    (group_id, principal.owner_scope)).fetchall()
                archives = [{"archive_id": row["archive_id"], "name": row["name"],
                             "persona_label": row["persona_label"], "is_active": bool(row["is_active"]),
                             "persona": {"stable_id": row["persona_id"], "version": row["persona_version"],
                                         "fingerprint": row["persona_fingerprint"]},
                             "last_summary": row["last_summary"]} for row in links]
                binding = json.loads(controls["channel_binding_json"]) if controls else {}
                result.append({
                    "group_id": group_id, "version": membership["version"],
                    "status": membership["status"], "participate": membership["status"] == "JOINED",
                    "is_admin": bool(settings and settings["admin_group_id"] == group_id),
                    "active_archive_id": binding.get("active_archive_id"),
                    "active_persona_id": binding.get("active_persona_id"),
                    "endpoint_id": binding.get("endpoint_id"), "archives": archives,
                    "updated_at": membership["updated_at"],
                })
        return result

    def group_info(self, principal: Principal, group_id: str) -> dict[str, Any]:
        group_id = self._group_id(group_id)
        match = next((row for row in self.groups(principal) if row["group_id"] == group_id), None)
        if not match:
            raise DomainFault(404, "QQ_GROUP_NOT_FOUND", "not_found", "QQ group was not found")
        return match

    @staticmethod
    def _interaction_policy(value: dict[str, Any] | None = None) -> dict[str, Any]:
        source = value or {}
        policy = {
            "reply_mode": str(source.get("reply_mode") or "patrol"),
            "patrol_enabled": source.get("patrol_enabled", True) is True,
            "cooldown_seconds": int(source.get("cooldown_seconds", 0)),
            "daily_limit": int(source.get("daily_limit", 0)),
            "mention_strategy": "llm",
            "feedback_mode": "social",
            "background_media_understanding": source.get("background_media_understanding", True) is True,
            "background_media_idle_only": source.get("background_media_idle_only", True) is True,
            "background_media_priority": int(source.get("background_media_priority", 10)),
            "background_media_max_concurrency": int(source.get("background_media_max_concurrency", 1)),
            "background_media_queue_limit": int(source.get("background_media_queue_limit", 32)),
            "background_media_budget_per_hour": int(source.get("background_media_budget_per_hour", 0)),
            "background_media_daily_job_budget": int(source.get("background_media_daily_job_budget", 0)),
            "background_media_daily_token_budget": int(source.get("background_media_daily_token_budget", 0)),
            "background_media_max_tokens_per_job": int(source.get("background_media_max_tokens_per_job", 8000)),
            "background_media_ttl_seconds": int(source.get("background_media_ttl_seconds", 3600)),
            "background_media_strategy": str(source.get("background_media_strategy") or "vision-supplement"),
            "background_file_content_enabled": source.get("background_file_content_enabled") is True,
            "background_media_budget_scope": str(source.get("background_media_budget_scope")
                                                 or "owner_scope+endpoint_id+archive_id"),
        }
        if policy["reply_mode"] not in {"mention_only", "patrol"}:
            raise DomainFault(422, "QQ_REPLY_MODE_INVALID", "validation", "QQ reply mode is invalid")
        if not 0 <= policy["cooldown_seconds"] <= 86400 or not 0 <= policy["daily_limit"] <= 1000:
            raise DomainFault(422, "QQ_PATROL_LIMIT_INVALID", "validation", "QQ patrol bounds are invalid")
        if policy["mention_strategy"] not in {"llm", "sender", "none"}:
            raise DomainFault(422, "QQ_MENTION_STRATEGY_INVALID", "validation", "QQ mention strategy is invalid")
        if policy["feedback_mode"] not in {"off", "milestones", "social"}:
            raise DomainFault(422, "QQ_FEEDBACK_MODE_INVALID", "validation", "QQ feedback mode is invalid")
        if not (1 <= policy["background_media_max_concurrency"] <= 4
                and 1 <= policy["background_media_queue_limit"] <= 256
                and 0 <= policy["background_media_budget_per_hour"] <= 256
                and -100 <= policy["background_media_priority"] <= 100
                and 0 <= policy["background_media_daily_job_budget"] <= 10000
                and 0 <= policy["background_media_daily_token_budget"] <= 100000000
                and 256 <= policy["background_media_max_tokens_per_job"] <= 100000
                and 60 <= policy["background_media_ttl_seconds"] <= 7 * 86400):
            raise DomainFault(422, "QQ_BACKGROUND_PERCEPTION_LIMIT_INVALID", "validation",
                              "QQ background perception bounds are invalid")
        if policy["background_media_strategy"] not in {"ocr-only", "vision-supplement"}:
            raise DomainFault(422, "QQ_BACKGROUND_PERCEPTION_STRATEGY_INVALID", "validation",
                              "QQ background perception strategy is invalid")
        if policy["background_media_budget_scope"] != "owner_scope+endpoint_id+archive_id":
            raise DomainFault(422, "QQ_BACKGROUND_PERCEPTION_BUDGET_SCOPE_INVALID", "validation",
                              "QQ background perception budget scope is fixed per owner, endpoint and archive")
        if policy["reply_mode"] != "patrol":
            policy["patrol_enabled"] = False
            policy["feedback_mode"] = "off"
        return policy

    def interaction_policy_get(self, principal: Principal, group_id: str) -> dict[str, Any]:
        global_policy = group_id in {"global", "__global__"}
        resolved_group_id = "__global__" if global_policy else self._group_id(group_id)
        if not global_policy:
            self.group_info(principal, resolved_group_id)
        with self.store.connect() as connection:
            row = connection.execute("SELECT version,admin_policy_json FROM group_controls WHERE group_id=?",
                                     (resolved_group_id,)).fetchone()
        return {"group_id": "global" if global_policy else resolved_group_id,
                "scope": "all_joined_qq_groups" if global_policy else "group",
                "version": int(row["version"]) if row else 0,
                "policy": self._interaction_policy(json.loads(row["admin_policy_json"] or "{}") if row else {})}

    def interaction_policy_update(self, principal: Principal, group_id: str,
                                  body: dict[str, Any]) -> dict[str, Any]:
        global_policy = group_id in {"global", "__global__"}
        group_id = "__global__" if global_policy else self._group_id(group_id)
        if not global_policy:
            self.group_info(principal, group_id)
        expected = body.get("expected_version")
        policy = self._interaction_policy(body.get("policy") if isinstance(body.get("policy"), dict) else {})
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM group_controls WHERE group_id=?", (group_id,)).fetchone()
            actual = int(row["version"]) if row else 0
            if expected != actual:
                connection.rollback(); raise DomainFault(409, "QQ_POLICY_VERSION_CONFLICT", "conflict",
                                                          "QQ interaction policy version changed")
            binding = json.loads(row["channel_binding_json"] or "{}") if row else {}
            now = utc_now()
            connection.execute(
                "INSERT INTO group_controls VALUES(?,?,?,?,?) ON CONFLICT(group_id) DO UPDATE SET "
                "version=excluded.version,admin_policy_json=excluded.admin_policy_json,updated_at=excluded.updated_at",
                (group_id, actual + 1, json.dumps(binding), json.dumps(policy), now))
            self.store._append_event(connection, f"group:{group_id}",
                                     "conversation.group_admin_policy_updated", principal.principal_id,
                                     {"group_id": group_id, "version": actual + 1})
            connection.commit()
        return {"group_id": "global" if global_policy else group_id,
                "scope": "all_joined_qq_groups" if global_policy else "group",
                "version": actual + 1, "policy": policy}

    @staticmethod
    def _project_binding_view(row) -> dict[str, Any]:
        return {key: row[key] for key in (
            "binding_id", "owner_scope", "endpoint_id", "group_id", "archive_id",
            "persona_id", "persona_version", "project_id", "version", "status",
            "created_at", "updated_at", "revoked_at", "reason")}

    def _active_project_binding(self, connection, principal: Principal, group_id: str):
        self.surfaces._require_qq_project_bridge_schema(connection)
        rows = connection.execute(
            "SELECT * FROM qq_project_bindings WHERE owner_scope=? AND group_id=? AND status='ACTIVE'",
            (principal.owner_scope, group_id)).fetchall()
        if len(rows) > 1:
            raise DomainFault(409, "QQ_PROJECT_BINDING_AMBIGUOUS", "conflict",
                              "QQ group has multiple active project bindings")
        return rows[0] if rows else None

    def project_binding_get(self, principal: Principal, group_id: str) -> dict[str, Any]:
        group_id = self._group_id(group_id)
        with self.store.connect() as connection:
            row = self._active_project_binding(connection, principal, group_id)
        if row is None:
            raise DomainFault(404, "QQ_PROJECT_BINDING_NOT_FOUND", "not_found",
                              "Active QQ project binding was not found")
        return self._project_binding_view(row)

    def project_binding_activate(self, principal: Principal, group_id: str,
                                 body: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group_id(group_id)
        expected = body.get("expected_version")
        if type(expected) is not int or expected < 0 or not isinstance(body.get("project_id"), str):
            raise DomainFault(422, "QQ_PROJECT_BINDING_INVALID", "validation",
                              "expected_version and project_id are required")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.surfaces._require_qq_project_bridge_schema(connection)
            memberships = connection.execute(
                "SELECT channel_binding_json FROM group_memberships WHERE group_id=? AND owner_scope=? "
                "AND status='JOINED'", (group_id, principal.owner_scope)).fetchall()
            if len(memberships) != 1:
                connection.rollback(); raise DomainFault(409, "QQ_GROUP_BINDING_STALE", "conflict",
                                                          "QQ group participation binding is unavailable")
            channel = json.loads(memberships[0]["channel_binding_json"] or "{}")
            endpoint_id = str(channel.get("endpoint_id") or "")
            archive_id = str(channel.get("active_archive_id") or "")
            persona_id = str(channel.get("active_persona_id") or "")
            persona_version = channel.get("persona_version")
            if (not endpoint_id or not archive_id or not persona_id or type(persona_version) is not int
                    or any(body.get(key) not in (None, value) for key, value in (
                        ("endpoint_id", endpoint_id), ("archive_id", archive_id),
                        ("persona_id", persona_id), ("persona_version", persona_version)))):
                connection.rollback(); raise DomainFault(409, "QQ_GROUP_BINDING_STALE", "conflict",
                                                          "Requested identity is not the active QQ binding")
            endpoint = connection.execute(
                "SELECT status,owner_scope FROM endpoints WHERE endpoint_id=? AND kind='qq'",
                (endpoint_id,)).fetchone()
            archive = connection.execute(
                "SELECT status,owner_scope,persona_id,persona_version FROM qq_archives WHERE archive_id=?",
                (archive_id,)).fetchone()
            project_id = body["project_id"].strip()
            project = connection.execute(
                "SELECT status,owner_scope FROM projects WHERE project_id=?", (project_id,)).fetchone()
            if (endpoint is None or endpoint["status"] != "PUBLISHED" or endpoint["owner_scope"] != principal.owner_scope
                    or archive is None or archive["status"] != "ACTIVE" or archive["owner_scope"] != principal.owner_scope
                    or archive["persona_id"] != persona_id or int(archive["persona_version"]) != persona_version
                    or project is None or project["status"] != "ACTIVE" or project["owner_scope"] != principal.owner_scope):
                connection.rollback(); raise DomainFault(409, "QQ_PROJECT_BINDING_STALE", "conflict",
                                                          "QQ project binding target is stale")
            current = self._active_project_binding(connection, principal, group_id)
            if current is not None:
                if int(current["version"]) != expected:
                    connection.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                                              "QQ project binding version changed")
                if (current["endpoint_id"], current["archive_id"], current["persona_id"],
                        int(current["persona_version"]), current["project_id"]) == (
                            endpoint_id, archive_id, persona_id, persona_version, project_id):
                    connection.rollback(); return self._project_binding_view(current)
                connection.execute(
                    "UPDATE qq_project_bindings SET status='REVOKED',version=version+1,revoked_at=?,"
                    "reason='replaced',updated_at=? WHERE binding_id=? AND version=? AND status='ACTIVE'",
                    (utc_now(), utc_now(), current["binding_id"], expected))
            elif expected != 0:
                connection.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                                          "QQ project binding does not exist at this version")
            now, binding_id = utc_now(), new_id("qq-project-binding")
            connection.execute(
                "INSERT INTO qq_project_bindings(binding_id,owner_scope,endpoint_id,group_id,archive_id,"
                "persona_id,persona_version,project_id,version,status,created_at,updated_at,revoked_at,reason) "
                "VALUES(?,?,?,?,?,?,?,?,1,'ACTIVE',?,?,NULL,NULL)",
                (binding_id, principal.owner_scope, endpoint_id, group_id, archive_id, persona_id,
                 persona_version, project_id, now, now))
            self.store._append_event(connection, f"qq-project-binding:{binding_id}",
                "qq.project_binding_activated", principal.principal_id,
                {"binding_hash": hashlib.sha256(binding_id.encode()).hexdigest(), "binding_version": 1,
                 "project_hash": hashlib.sha256(project_id.encode()).hexdigest(),
                 "context_hash": hashlib.sha256(
                     f"{principal.owner_scope}|{endpoint_id}|{group_id}|{archive_id}|{persona_id}|{persona_version}".encode()
                 ).hexdigest()})
            row = connection.execute("SELECT * FROM qq_project_bindings WHERE binding_id=?",
                                     (binding_id,)).fetchone()
            connection.commit()
        return self._project_binding_view(row)

    def _invalidate_project_bindings(self, connection, principal: Principal,
                                     group_id: str, reason: str) -> int:
        names = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('qq_project_bindings','qq_project_delegations')").fetchall()}
        if names != {"qq_project_bindings", "qq_project_delegations"}:
            return 0
        rows = connection.execute(
            "SELECT binding_id,version FROM qq_project_bindings WHERE owner_scope=? AND group_id=? "
            "AND status='ACTIVE'", (principal.owner_scope, group_id)).fetchall()
        now = utc_now()
        for row in rows:
            connection.execute(
                "UPDATE qq_project_bindings SET status='REVOKED',version=version+1,revoked_at=?,reason=?,"
                "updated_at=? WHERE binding_id=? AND version=? AND status='ACTIVE'",
                (now, reason, now, row["binding_id"], row["version"]))
            connection.execute(
                "UPDATE qq_project_delegations SET status='CANCELLED',updated_at=? WHERE binding_id=? "
                "AND binding_version=? AND status='REQUESTED'", (now, row["binding_id"], row["version"]))
            self.store._append_event(connection, f"qq-project-binding:{row['binding_id']}",
                "qq.project_binding_revoked", principal.principal_id,
                {"binding_hash": hashlib.sha256(str(row["binding_id"]).encode()).hexdigest(),
                 "binding_version": int(row["version"]) + 1,
                 "reason_hash": hashlib.sha256(reason.encode()).hexdigest()})
        return len(rows)

    def project_binding_revoke(self, principal: Principal, group_id: str,
                               expected_version: int) -> dict[str, Any]:
        group_id = self._group_id(group_id)
        if type(expected_version) is not int:
            raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation",
                              "expected_version is required")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._active_project_binding(connection, principal, group_id)
            if row is None:
                connection.rollback(); raise DomainFault(404, "QQ_PROJECT_BINDING_NOT_FOUND", "not_found",
                                                          "Active QQ project binding was not found")
            if int(row["version"]) != expected_version:
                connection.rollback(); raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                                                          "QQ project binding version changed")
            self._invalidate_project_bindings(connection, principal, group_id, "operator_revoked")
            revoked = connection.execute("SELECT * FROM qq_project_bindings WHERE binding_id=?",
                                         (row["binding_id"],)).fetchone()
            connection.commit()
        return self._project_binding_view(revoked)

    def group_join(self, principal: Principal, group_id: str, body: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group_id(group_id)
        archive_id = str(body.get("archive_id") or self._default_archive(principal))
        endpoint_id = body.get("endpoint_id")
        if not endpoint_id:
            with self.store.connect() as connection:
                default_endpoint = connection.execute(
                    "SELECT endpoint_id FROM endpoints WHERE owner_scope=? AND kind='qq' "
                    "AND status='PUBLISHED' ORDER BY updated_at DESC LIMIT 1",
                    (principal.owner_scope,)).fetchone()
            endpoint_id = default_endpoint["endpoint_id"] if default_endpoint else None
        if not endpoint_id:
            raise DomainFault(422, "QQ_ENDPOINT_REQUIRED", "validation",
                              "Join requires a published QQ Endpoint")
        endpoint = self.control.get_endpoint(principal, str(endpoint_id))
        if endpoint["data"].get("kind") != "qq" or endpoint["status"] != "PUBLISHED":
            raise DomainFault(422, "QQ_ENDPOINT_REQUIRED", "validation",
                              "Endpoint must be a published QQ Endpoint")
        now = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            archive = self._archive_row(connection, principal, archive_id)
            assigned = connection.execute(
                "SELECT group_id FROM qq_archive_assignments WHERE archive_id=? AND owner_scope=?",
                (archive_id, principal.owner_scope)).fetchone()
            if assigned and assigned["group_id"] != group_id:
                connection.rollback(); raise DomainFault(
                    409, "QQ_ARCHIVE_ALREADY_ASSIGNED", "conflict",
                    "Archive is a complete virtual person and is already assigned to another QQ group")
            connection.execute(
                "INSERT OR IGNORE INTO qq_archive_assignments VALUES(?,?,?,?)",
                (archive_id, group_id, principal.owner_scope, now))
            membership = connection.execute(
                "SELECT * FROM group_memberships WHERE group_id=? AND principal_id=?",
                (group_id, principal.principal_id)).fetchone()
            if membership and membership["owner_scope"] != principal.owner_scope:
                connection.rollback(); raise DomainFault(403, "QQ_GROUP_SCOPE_DENIED", "authorization",
                                                          "QQ group belongs to another scope")
            if membership and membership["status"] == "JOINED":
                try:
                    current_binding = json.loads(membership["channel_binding_json"])
                except (TypeError, ValueError):
                    current_binding = {}
                if (current_binding.get("active_archive_id") == archive_id
                        and current_binding.get("endpoint_id") == endpoint_id):
                    if assigned:
                        connection.rollback()
                    else:
                        connection.commit()
                    return self.group_info(principal, group_id)
            version = membership["version"] + 1 if membership and membership["status"] != "JOINED" else (
                membership["version"] if membership else 0)
            binding = {"channel": "qq", "endpoint_id": endpoint_id,
                       "active_archive_id": archive_id, "active_persona_id": archive["persona_id"],
                       "persona_version": archive["persona_version"]}
            connection.execute(
                "INSERT INTO group_memberships VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(group_id,principal_id) "
                "DO UPDATE SET version=excluded.version,status='JOINED',channel_binding_json=excluded.channel_binding_json,"
                "updated_at=excluded.updated_at",
                (group_id, principal.principal_id, principal.owner_scope, version, "JOINED",
                 json.dumps(binding), now, now))
            connection.execute(
                "INSERT INTO qq_group_archives VALUES(?,?,?,?,?,?,?) ON CONFLICT(group_id,archive_id) "
                "DO UPDATE SET is_active=1,persona_label=excluded.persona_label,updated_at=excluded.updated_at",
                (group_id, archive_id, principal.owner_scope, archive["name"], 1, now, now))
            connection.execute(
                "UPDATE qq_group_archives SET is_active=0,updated_at=? WHERE group_id=? AND owner_scope=? AND archive_id<>?",
                (now, group_id, principal.owner_scope, archive_id))
            control = connection.execute("SELECT * FROM group_controls WHERE group_id=?", (group_id,)).fetchone()
            policy = json.loads(control["admin_policy_json"]) if control else {}
            control_version = (control["version"] + 1) if control else 1
            connection.execute(
                "INSERT INTO group_controls VALUES(?,?,?,?,?) ON CONFLICT(group_id) DO UPDATE SET "
                "version=excluded.version,channel_binding_json=excluded.channel_binding_json,updated_at=excluded.updated_at",
                (group_id, control_version, json.dumps(binding), json.dumps(policy), now))
            connection.execute(
                "INSERT INTO qq_admin_settings VALUES(?,0,?,NULL,?) ON CONFLICT(owner_scope) DO UPDATE SET "
                "version=qq_admin_settings.version+1,current_archive_id=excluded.current_archive_id,updated_at=excluded.updated_at",
                (principal.owner_scope, archive_id, now))
            self.store._append_event(connection, f"group:{group_id}:participant:{principal.principal_id}",
                                     "participant.joined", principal.principal_id,
                                     {"group_id": group_id, "version": version, "archive_id": archive_id})
            self._event(connection, principal, "group", "qq.group_joined", group_id=group_id,
                        archive_id=archive_id, endpoint_id=str(endpoint_id) if endpoint_id else None,
                        data={"group_id": group_id, "archive_id": archive_id,
                              "persona_id": archive["persona_id"], "version": version})
            connection.commit()
        return self.group_info(principal, group_id)

    def group_switch(self, principal: Principal, group_id: str, body: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group_id(group_id)
        archive_id = str(body.get("archive_id") or "")
        if not archive_id:
            raise DomainFault(422, "QQ_ARCHIVE_REQUIRED", "validation", "archive_id is required")
        now = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            membership = connection.execute(
                "SELECT * FROM group_memberships WHERE group_id=? AND principal_id=? AND owner_scope=?",
                (group_id, principal.principal_id, principal.owner_scope)).fetchone()
            if not membership or membership["status"] != "JOINED":
                connection.rollback(); raise DomainFault(409, "QQ_GROUP_NOT_JOINED", "conflict",
                                                          "Join the group before switching Archive")
            self._invalidate_project_bindings(connection, principal, group_id, "archive_or_persona_switched")
            archive = self._archive_row(connection, principal, archive_id)
            assigned = connection.execute(
                "SELECT group_id FROM qq_archive_assignments WHERE archive_id=? AND owner_scope=?",
                (archive_id, principal.owner_scope)).fetchone()
            if assigned and assigned["group_id"] != group_id:
                connection.rollback(); raise DomainFault(
                    409, "QQ_ARCHIVE_ALREADY_ASSIGNED", "conflict",
                    "Archive is a complete virtual person and cannot be moved between QQ groups")
            connection.execute("INSERT OR IGNORE INTO qq_archive_assignments VALUES(?,?,?,?)",
                               (archive_id, group_id, principal.owner_scope, now))
            link = connection.execute(
                "SELECT archive_id FROM qq_group_archives WHERE group_id=? AND archive_id=? AND owner_scope=?",
                (group_id, archive_id, principal.owner_scope)).fetchone()
            if not link:
                connection.execute("INSERT INTO qq_group_archives VALUES(?,?,?,?,?,?,?)",
                                   (group_id, archive_id, principal.owner_scope, archive["name"], 0, now, now))
            connection.execute("UPDATE qq_group_archives SET is_active=(archive_id=?),updated_at=? "
                               "WHERE group_id=? AND owner_scope=?",
                               (archive_id, now, group_id, principal.owner_scope))
            control = connection.execute("SELECT * FROM group_controls WHERE group_id=?", (group_id,)).fetchone()
            binding = json.loads(control["channel_binding_json"]) if control else {}
            binding.update({"channel": "qq", "active_archive_id": archive_id,
                            "active_persona_id": archive["persona_id"],
                            "persona_version": archive["persona_version"]})
            policy = json.loads(control["admin_policy_json"]) if control else {}
            version = (control["version"] + 1) if control else 1
            connection.execute(
                "INSERT INTO group_controls VALUES(?,?,?,?,?) ON CONFLICT(group_id) DO UPDATE SET "
                "version=excluded.version,channel_binding_json=excluded.channel_binding_json,updated_at=excluded.updated_at",
                (group_id, version, json.dumps(binding), json.dumps(policy), now))
            connection.execute("UPDATE group_memberships SET version=version+1,channel_binding_json=?,updated_at=? "
                               "WHERE group_id=? AND principal_id=?",
                               (json.dumps(binding), now, group_id, principal.principal_id))
            connection.execute(
                "INSERT INTO qq_admin_settings VALUES(?,0,?,NULL,?) ON CONFLICT(owner_scope) DO UPDATE SET "
                "version=qq_admin_settings.version+1,current_archive_id=excluded.current_archive_id,updated_at=excluded.updated_at",
                (principal.owner_scope, archive_id, now))
            self._event(connection, principal, "persona", "qq.archive_activated", group_id=group_id,
                        archive_id=archive_id, data={"group_id": group_id, "archive_id": archive_id,
                                                     "persona_id": archive["persona_id"],
                                                     "persona_version": archive["persona_version"]})
            self.store._append_event(connection, f"group:{group_id}", "conversation.group_channel_binding_updated",
                                     principal.principal_id, {"version": version, "archive_id": archive_id,
                                                              "persona_id": archive["persona_id"]})
            connection.commit()
        return self.group_info(principal, group_id)

    def group_leave(self, principal: Principal, group_id: str, body: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group_id(group_id)
        expected = body.get("expected_version")
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM group_memberships WHERE group_id=? AND principal_id=? AND owner_scope=?",
                (group_id, principal.principal_id, principal.owner_scope)).fetchone()
            if not row:
                connection.rollback(); raise DomainFault(404, "QQ_GROUP_NOT_FOUND", "not_found", "QQ group was not found")
            if row["status"] != "JOINED" or expected not in {None, row["version"]}:
                connection.rollback(); raise DomainFault(409, "VERSION_OR_STATE_CONFLICT", "conflict",
                                                          "QQ group cannot leave from this version/state")
            self._invalidate_project_bindings(connection, principal, group_id, "group_left")
            now, version = utc_now(), row["version"] + 1
            connection.execute("UPDATE group_memberships SET version=?,status='LEFT',updated_at=? "
                               "WHERE group_id=? AND principal_id=?", (version, now, group_id, principal.principal_id))
            self._event(connection, principal, "group", "qq.group_left", group_id=group_id,
                        data={"group_id": group_id, "version": version})
            self.store._append_event(connection, f"group:{group_id}:participant:{principal.principal_id}",
                                     "participant.left", principal.principal_id,
                                     {"group_id": group_id, "version": version})
            connection.commit()
        return self.group_info(principal, group_id)

    def set_admin_group(self, principal: Principal, group_id: str, body: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group_id(group_id)
        enabled = body.get("enabled", True) is True
        group = self.group_info(principal, group_id)
        if enabled and group["status"] != "JOINED":
            raise DomainFault(409, "QQ_ADMIN_GROUP_NOT_JOINED", "conflict", "Admin group must be joined")
        now = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            settings = connection.execute(
                "SELECT * FROM qq_admin_settings WHERE owner_scope=?", (principal.owner_scope,)).fetchone()
            current_archive = settings["current_archive_id"] if settings else None
            admin_group = group_id if enabled else None
            version = (settings["version"] + 1) if settings else 0
            connection.execute("INSERT INTO qq_admin_settings VALUES(?,?,?,?,?) ON CONFLICT(owner_scope) DO UPDATE "
                               "SET version=excluded.version,admin_group_id=excluded.admin_group_id,updated_at=excluded.updated_at",
                               (principal.owner_scope, version, current_archive, admin_group, now))
            control = connection.execute("SELECT * FROM group_controls WHERE group_id=?", (group_id,)).fetchone()
            binding = json.loads(control["channel_binding_json"]) if control else {}
            policy = {"botctl_enabled": enabled, "administrators": [f"group:{group_id}"] if enabled else [],
                      "commands": ["create", "list", "switch", "join", "leave", "info", "recent", "admin"]
                      if enabled else []}
            control_version = (control["version"] + 1) if control else 1
            connection.execute(
                "INSERT INTO group_controls VALUES(?,?,?,?,?) ON CONFLICT(group_id) DO UPDATE SET "
                "version=excluded.version,admin_policy_json=excluded.admin_policy_json,updated_at=excluded.updated_at",
                (group_id, control_version, json.dumps(binding), json.dumps(policy), now))
            self._event(connection, principal, "control", "qq.admin_group_changed", group_id=group_id,
                        data={"group_id": group_id, "status": "ENABLED" if enabled else "DISABLED",
                              "version": version})
            self.store._append_event(connection, f"group:{group_id}", "conversation.group_admin_policy_updated",
                                     principal.principal_id, {"version": control_version, "status": enabled})
            connection.commit()
        return self.group_info(principal, group_id)

    def recent(self, principal: Principal, group_id: str, limit: int = 15) -> list[dict[str, Any]]:
        group_id = self._group_id(group_id)
        self.group_info(principal, group_id)
        limit = max(1, min(int(limit), 100))
        rows: list[dict[str, Any]] = []
        with self.store.connect() as connection:
            inbox = connection.execute(
                "SELECT i.endpoint_id,i.bot_identity,i.message_key,i.handle_id,i.status,i.watermark,i.received_at,"
                "o.status operation_status,p.action patrol_action,p.reason patrol_reason "
                "FROM qq_inbox i JOIN operations o ON o.handle_id=i.handle_id "
                "LEFT JOIN qq_patrol_decisions p ON p.handle_id=i.handle_id "
                "WHERE i.owner_scope LIKE ? ORDER BY i.received_at DESC LIMIT ?",
                (principal.owner_scope + "/%", limit * 5)).fetchall()
            for row in inbox:
                stored = connection.execute("SELECT payload_json FROM qq_inbox WHERE handle_id=?", (row["handle_id"],)).fetchone()
                try:
                    payload = json.loads(stored["payload_json"] or "{}")
                except (TypeError, ValueError):
                    payload = {}
                if str(payload.get("group_id") or "") != group_id:
                    continue
                rows.append({"time": row["received_at"], "group_id": group_id,
                             "endpoint_id": row["endpoint_id"], "bot_identity": row["bot_identity"],
                             "message_key": row["message_key"], "handle_id": row["handle_id"],
                             "watermark": row["watermark"], "inbox_status": row["status"],
                             "operation_status": row["operation_status"],
                             "patrol_action": row["patrol_action"],
                             "patrol_reason": row["patrol_reason"]})
                if len(rows) >= limit:
                    break
        return rows

    @staticmethod
    def _monitor_message_text(payload: dict[str, Any], limit: int = 500) -> str:
        from .monitor_projection import safe_text
        segments = payload.get("message")
        if not isinstance(segments, list):
            return safe_text(str(payload.get("raw_message") or "").strip(), limit)
        parts: list[str] = []
        labels = {"image": "[图片]", "record": "[语音]", "video": "[视频]", "file": "[文件]",
                  "face": "[表情]", "reply": "[回复]"}
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            kind = str(segment.get("type") or "")
            data = segment.get("data") if isinstance(segment.get("data"), dict) else {}
            if kind == "text":
                parts.append(str(data.get("text") or ""))
            elif kind == "at":
                parts.append("@" + str(data.get("qq") or ""))
            elif kind in labels:
                parts.append(labels[kind])
        return safe_text(" ".join(part.strip() for part in parts if part.strip()), limit)

    def active_monitor(self, principal: Principal) -> dict[str, Any]:
        """Project live operations and expose actual incomplete outcomes separately.

        ``partial`` is a durable checkpoint state, not an executing state.  QQ
        failed automatic repair is a failure, not an unregistered recovery wait.
        """
        from .monitor_projection import safe_text
        with self.store.connect() as connection:
            rows = connection.execute(
                # Only these states represent work that can still be claimed or
                # is currently executing.  `partial` is handled below as a
                # separate recovery list and is deliberately excluded here.
                "SELECT * FROM operations WHERE (owner_scope=? OR substr(owner_scope,1,length(?)+1)=?||'/') "
                "AND status IN ('accepted','queued','running','waiting') "
                "AND (status='accepted' OR EXISTS (SELECT 1 FROM qq_turn_leases l "
                "WHERE l.handle_id=operations.handle_id AND l.status='ACTIVE')) "
                "ORDER BY updated_at DESC LIMIT 1000",
                (principal.owner_scope, principal.owner_scope, principal.owner_scope)).fetchall()
            partial_rows = connection.execute(
                "SELECT * FROM operations WHERE (owner_scope=? OR substr(owner_scope,1,length(?)+1)=?||'/') "
                "AND (status='partial' OR (status='failed' AND kind IN ('chat','qq.inbound'))) "
                "ORDER BY updated_at DESC LIMIT 1000",
                (principal.owner_scope, principal.owner_scope, principal.owner_scope)).fetchall()
            windows: dict[str, dict[str, Any]] = {}
            for row in rows:
                # A worker can crash or lose its lease without changing the
                # durable operation row. Do not present an hours-old
                # accepted/waiting row as a live conversation window.
                try:
                    active_max_age = max(60, int(os.environ.get(
                        "AFV2_MONITOR_ACTIVE_MAX_AGE_SECONDS", "3600")))
                except (TypeError, ValueError):
                    active_max_age = 3600
                try:
                    updated = datetime.fromisoformat(
                        str(row["updated_at"] or "").replace("Z", "+00:00"))
                    if updated.tzinfo is None:
                        updated = updated.replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - updated).total_seconds() > active_max_age:
                        continue
                except (TypeError, ValueError, OverflowError):
                    continue
                if row["status"] in {"running", "waiting"}:
                    lease = connection.execute(
                        "SELECT issued_at FROM qq_turn_leases WHERE handle_id=? AND status='ACTIVE'",
                        (row["handle_id"],)).fetchone()
                    try:
                        issued = datetime.fromisoformat(
                            str(lease["issued_at"] if lease else "").replace("Z", "+00:00"))
                        if issued.tzinfo is None:
                            issued = issued.replace(tzinfo=timezone.utc)
                        if (datetime.now(timezone.utc) - issued).total_seconds() > active_max_age:
                            continue
                    except (TypeError, ValueError, OverflowError):
                        continue
                inbox = connection.execute(
                    "SELECT payload_json FROM qq_inbox WHERE handle_id=?", (row["handle_id"],)).fetchone()
                payload: dict[str, Any] = {}
                if inbox:
                    try:
                        payload = json.loads(inbox["payload_json"] or "{}")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        payload = {}
                if payload.get("group_id") is not None:
                    group_id = str(payload["group_id"])
                    sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
                    participant_id = str(payload.get("user_id") or "unknown")
                    participant_name = str(sender.get("card") or sender.get("nickname") or participant_id)
                    context_id, context_kind = "qq-group:" + group_id, "qq_group"
                    title = str(payload.get("group_name") or f"QQ群 {group_id}")
                    subtitle = "QQ群 " + group_id
                    incoming = self._monitor_message_text(payload)
                    source = "QQ"
                elif row["conversation_id"]:
                    conversation = connection.execute(
                        "SELECT data_json FROM conversations WHERE conversation_id=?", (row["conversation_id"],)).fetchone()
                    try:
                        conversation_data = json.loads(conversation["data_json"] or "{}") if conversation else {}
                    except (TypeError, ValueError, json.JSONDecodeError):
                        conversation_data = {}
                    account = connection.execute(
                        "SELECT a.identity_id,w.alias FROM local_conversation_accounts a "
                        "LEFT JOIN local_workspace_identities w ON w.identity_id=a.identity_id "
                        "WHERE a.conversation_id=? ORDER BY a.created_at DESC LIMIT 1",
                        (row["conversation_id"],)).fetchone()
                    message = connection.execute(
                        "SELECT content FROM local_agent_messages WHERE handle_id=? AND role='user' "
                        "ORDER BY created_at DESC LIMIT 1", (row["handle_id"],)).fetchone()
                    checkpoint = connection.execute(
                        "SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=?", (row["handle_id"],)).fetchone()
                    try:
                        checkpoint_value = json.loads(checkpoint["checkpoint_json"] or "{}") if checkpoint else {}
                    except (TypeError, ValueError, json.JSONDecodeError):
                        checkpoint_value = {}
                    checkpoint_body = checkpoint_value.get("body") if isinstance(checkpoint_value.get("body"), dict) else {}
                    participant_id = str(account["identity_id"] if account else principal.principal_id)
                    participant_name = str(account["alias"] if account and account["alias"] else "本地用户")
                    context_id, context_kind = "conversation:" + row["conversation_id"], "browser_conversation"
                    title = str(conversation_data.get("title") or "本地 Agent 对话")
                    subtitle = "浏览器对话 " + row["conversation_id"][-8:]
                    incoming = safe_text(message["content"] if message else checkpoint_body.get("message"), 500)
                    source = "浏览器"
                else:
                    participant_id, participant_name = "system", "系统任务"
                    context_id, context_kind = "system:" + str(row["kind"]), "system"
                    title, subtitle = str(row["kind"]), "后端系统操作"
                    incoming, source = str(row["kind"]), "系统"
                checkpoint = connection.execute(
                    "SELECT stage FROM runtime_checkpoints WHERE handle_id=?", (row["handle_id"],)).fetchone()
                window = windows.setdefault(context_id, {
                    "context_id": context_id, "context_kind": context_kind,
                    "title": title, "subtitle": subtitle, "updated_at": row["updated_at"],
                    "active_operation_count": 0, "participants": {},
                })
                window["active_operation_count"] += 1
                participant = window["participants"].setdefault(participant_id, {
                    "participant_id": participant_id, "display_name": participant_name,
                    "source": source, "active_operations": [],
                })
                participant["active_operations"].append({
                    "handle_id": row["handle_id"], "kind": row["kind"], "status": row["status"],
                    "stage": checkpoint["stage"] if checkpoint else None,
                    "input": incoming, "created_at": row["created_at"], "updated_at": row["updated_at"],
                })
            result = []
            for window in windows.values():
                window["participants"] = list(window["participants"].values())
                window["participant_count"] = len(window["participants"])
                result.append(window)
        result.sort(key=lambda item: item["updated_at"], reverse=True)
        dialogs: list[dict[str, Any]] = []
        for window in result:
            for participant in window["participants"]:
                for operation in participant["active_operations"]:
                    dialogs.append({
                        **operation,
                        "context_id": window["context_id"],
                        "context_kind": window["context_kind"],
                        "context_title": window["title"],
                        "context_subtitle": window["subtitle"],
                        "participant_id": participant["participant_id"],
                        "participant_name": participant["display_name"],
                        "source": participant["source"],
                    })
        dialogs.sort(key=lambda item: item["updated_at"], reverse=True)

        # Keep recovery records visible for diagnosis without counting them as
        # active dialogs.  Parse only the persisted error envelope; no history
        # is mutated or discarded by the monitor read model.
        stalled: list[dict[str, Any]] = []
        # ``partial`` rows are durable audit records and can live for ever in
        # the database.  The monitor's recovery panel, however, is a live
        # view; showing yesterday's stalled OCR attempts makes it look as if
        # old conversations are still waiting.  Keep the records untouched
        # and only project recent rows (override for operators that need a
        # longer window).
        try:
            recovery_max_age = max(0, int(os.environ.get(
                "AFV2_MONITOR_RECOVERY_MAX_AGE_SECONDS", "21600")))
        except (TypeError, ValueError):
            recovery_max_age = 21600
        now = datetime.now(timezone.utc)
        for row in partial_rows:
            response_finished = self.store.committed_nonfulfillment(row['handle_id'], row['owner_scope'])
            disposition = (json.loads(row['result_json'] or '{}').get('nonfulfillment') or {}).get('disposition')
            awaiting_input = response_finished and disposition == 'needs_input'
            if response_finished and not awaiting_input:
                continue
            with self.store.connect() as db:
                checkpoint = db.execute("SELECT activation_epoch FROM runtime_checkpoints WHERE handle_id=?", (row['handle_id'],)).fetchone()
            continuation_epoch = checkpoint['activation_epoch'] if checkpoint else None
            if recovery_max_age:
                try:
                    stamp = str(row["updated_at"] or "").replace("Z", "+00:00")
                    updated = datetime.fromisoformat(stamp)
                    if updated.tzinfo is None:
                        updated = updated.replace(tzinfo=timezone.utc)
                    if (now - updated).total_seconds() > recovery_max_age:
                        continue
                except (TypeError, ValueError, OverflowError):
                    # An unparsable timestamp is not safe to present as live.
                    continue
            error: dict[str, Any] = {}
            try:
                value = json.loads(row["error_json"] or "{}")
                if isinstance(value, dict):
                    error = value
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
            details = error.get("details") if isinstance(error.get("details"), dict) else {}
            repair = details.get("active_repair") if isinstance(details.get("active_repair"), dict) else {}
            diagnostic = details.get('diagnostic') if isinstance(details.get('diagnostic'), dict) else {}
            # Preserve old durable rows, but do not pretend an exhausted reply
            # has a scheduled recovery. No historical message is replayed here.
            legacy_internal_failure = error.get('code') in {
                'AGENT_PROGRESS_STALLED', 'MODEL_PAYLOAD_BUDGET_EXCEEDED',
                'NATIVE_TASK_CONTRACT_INCOMPLETE'}
            failed = row['status'] == 'failed' or legacy_internal_failure or details.get('recovery_exhausted') is True
            stalled.append({
                "handle_id": row["handle_id"],
                "kind": row["kind"],
                "status": row['status'],
                "stage": "awaiting_input" if awaiting_input else "failed" if failed else "recovery_required",
                "activation_epoch": continuation_epoch,
                "can_continue": not failed and row['kind'] == 'qq.inbound' and continuation_epoch is not None and principal.is_operator,
                "reason_code": "INPUT_REQUIRED" if awaiting_input else error.get("code") or "PARTIAL_RECOVERY_REQUIRED",
                "reason": (json.loads(row["result_json"])["output"] if awaiting_input else error.get("message")) or "任务已暂停，等待恢复策略或人工继续",
                "tool_id": repair.get("tool_id"),
                "recovery_turns": details.get('render_rejections', details.get('automatic_recovery_attempts', repair.get("recovery_turns", 0))),
                "recovery_rejections": repair.get("recovery_rejections", 0),
                "conversation_id": row["conversation_id"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            })
        return {
            "observed_at": utc_now(),
            "dialog_count": len(dialogs),
            "operation_count": len(dialogs),
            "dialogs": dialogs,
            "stalled_count": sum(item['stage'] == 'recovery_required' for item in stalled),
            "stalled": [item for item in stalled if item['stage'] == 'recovery_required'],
            "failed_count": sum(item['stage'] == 'failed' for item in stalled),
            "failed": [item for item in stalled if item['stage'] == 'failed'],
            "awaiting_input": [item for item in stalled if item['stage'] == 'awaiting_input'],
        }

    def continuation_principal(self, principal: Principal, handle_id: str):
        """Authorize control as the actual admin, retaining the task execution identity."""
        with self.store.connect() as db:
            row = db.execute("SELECT owner_scope,kind FROM operations WHERE handle_id=?", (handle_id,)).fetchone()
        if row is None or row['kind'] != 'qq.inbound':
            return None
        if (principal.principal_type not in {'user', 'operator'} or not principal.is_operator
                or not scope_contains(principal.owner_scope, row['owner_scope'])):
            raise DomainFault(403, 'QQ_CONTROL_FORBIDDEN', 'authorization', 'Native QQ continuation requires its scoped operator')
        return Principal(principal.session_id, principal.principal_id, principal.principal_type,
            row['owner_scope'], principal.capabilities, principal.csrf_token, principal.expires_at)

    def continue_operation(self, principal: Principal, handle_id: str, body: dict):
        from .input_control import OperationInputControlAdapter
        scoped = self.continuation_principal(principal, handle_id)
        if scoped is None:
            raise DomainFault(409, 'CONTINUE_KIND_UNSUPPORTED', 'conflict', 'Native QQ operation is required')
        runtime = self.surfaces.runtime
        return OperationInputControlAdapter(self.store, runtime.interrupt_service, runtime.dispatcher).resume_execution(
            scoped, handle_id, body, runtime)

    def monitor_operation(self, principal: Principal, handle_id: str) -> dict[str, Any]:
        from .monitor_projection import event_view, object_value, public_value, safe_text, saved_result_loader, tool_views
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT * FROM operations WHERE handle_id=? AND (owner_scope=? OR substr(owner_scope,1,length(?)+1)=?||'/')",
                (handle_id, principal.owner_scope, principal.owner_scope, principal.owner_scope)).fetchone()
            if not row:
                raise DomainFault(404, "MONITOR_OPERATION_NOT_FOUND", "not_found", "Active operation was not found")
            checkpoint = connection.execute(
                "SELECT activation_epoch,stage,updated_at,checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?",
                (handle_id, row['owner_scope'])).fetchone()
            # Long-running operations must show the latest events, not the first 128 forever.
            event_rows = connection.execute(
                'SELECT seq,event,data_json,created_at FROM operation_events WHERE handle_id=? ORDER BY seq DESC LIMIT 128',
                (handle_id,)).fetchall()
            background_rows = []
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_background_search'").fetchone():
                # Metadata only, under the authorized operation's exact scope.
                # Never load execution tokens or the background result body.
                background_rows = [dict(item) for item in connection.execute(
                    'SELECT ticket_id,call_id,status,foreground_deferred,reason,updated_at '
                    'FROM runtime_background_search WHERE owner_scope=? AND handle_id=? '
                    'ORDER BY updated_at DESC,ticket_id DESC LIMIT 256',
                    (row['owner_scope'], handle_id)).fetchall()]
        checkpoint_value = object_value(checkpoint['checkpoint_json']) if checkpoint else {}
        preparation = None
        if not checkpoint and row['status'] not in {'completed','failed','canceled','unknown'}:
            with self.store.connect() as connection:
                prep_row = connection.execute(
                    'SELECT activation_epoch,updated_at,checkpoint_json FROM interrupt_handle_state WHERE handle_id=? AND owner_scope=?',
                    (handle_id, row['owner_scope'])).fetchone()
            if prep_row:
                try:
                    prep_value = json.loads(prep_row['checkpoint_json'] or '{}')
                    lifecycle = prep_value.get('interrupt_runtime', {}).get('input_lifecycle', {})
                    advisory = prep_value.get('_preparation_advisory', {})
                    phase = lifecycle.get('phase')
                    if phase in {'DECIDING', 'PREPARING', 'COLLECTING', 'READY', 'ACCEPTED'}:
                        preparation = {'phase': phase, 'activation_epoch': prep_row['activation_epoch'],
                            'updated_at': prep_row['updated_at'],
                            **{key: advisory.get(key) for key in ('model_calls','tool_calls','handoff_format_repairs','preparation_reasoning_strength')}}
                except (TypeError, ValueError, AttributeError):
                    pass
        scoped = Principal(principal.session_id, principal.principal_id, principal.principal_type,
                           row["owner_scope"], principal.capabilities, principal.csrf_token, principal.expires_at)
        events = [event_view({'seq': event['seq'], 'event': event['event'],
                             'created_at': event['created_at'], 'data': object_value(event['data_json'])})
                  for event in reversed(event_rows)]
        attempts = self.store.operation_tool_attempts(scoped, handle_id, 128)
        try:
            result = json.loads(row["result_json"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            result = {}
        model_calls = [public_value({key: call.get(key) for key in ("iteration", "model", "latency_ms", "stage")})
                       for call in (result.get("model_calls") or checkpoint_value.get('model_calls') or [])
                       if isinstance(call, dict)]
        with self.store.connect() as connection:
            inbox = connection.execute("SELECT payload_json FROM qq_inbox WHERE handle_id=?", (handle_id,)).fetchone()
            message = connection.execute(
                "SELECT content FROM local_agent_messages WHERE handle_id=? AND role='user' ORDER BY created_at DESC LIMIT 1",
                (handle_id,)).fetchone()
        input_text, source = "", "系统"
        if inbox:
            try:
                input_text = self._monitor_message_text(json.loads(inbox["payload_json"] or "{}"), 12000)
            except (TypeError, ValueError, json.JSONDecodeError):
                input_text = ""
            source = "QQ"
        elif message or checkpoint:
            checkpoint_message = ""
            if checkpoint:
                try:
                    checkpoint_value = json.loads(checkpoint["checkpoint_json"] or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    checkpoint_value = {}
                checkpoint_body = checkpoint_value.get("body") if isinstance(checkpoint_value.get("body"), dict) else {}
                checkpoint_message = str(checkpoint_body.get("message") or "")
            input_text = safe_text(message["content"] if message else checkpoint_message, 12000)
            source = "QQ" if row['kind'].startswith('qq.') else "浏览器" if message or row['kind'] == 'chat' else "系统"
        return {
            "handle_id": handle_id,
            "kind": row["kind"],
            "source": source,
            "status": row["status"],
            "stage": checkpoint["stage"] if checkpoint else ("qq_preparation:" + preparation["phase"].lower() if preparation else None), "preparation": preparation,
            "activation_epoch": checkpoint["activation_epoch"] if checkpoint else (preparation["activation_epoch"] if preparation else None),
            "created_at": row["created_at"],
            "updated_at": max(row["updated_at"], checkpoint['updated_at'] if checkpoint else '', preparation['updated_at'] if preparation else '', events[-1]['created_at'] if events else ''),
            "conversation_id": row["conversation_id"],
            "input": input_text,
            "output": safe_text(result.get("output"), 12000),
            "error": public_value(object_value(row['error_json'])),
            "delivery": public_value(result.get("delivery")) if isinstance(result.get("delivery"), dict) else None,
            "model_calls": model_calls,
            "events": events,
            "tool_attempts": tool_views(checkpoint_value, attempts, load_saved=saved_result_loader(self.store, scoped, handle_id), background_rows=background_rows),
        }

    def events(self, principal: Principal, *, category: str | None = None,
               level: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if category and category not in _QQ_LOG_CATEGORIES:
            raise DomainFault(422, "QQ_LOG_CATEGORY_INVALID", "validation", "Unknown QQ log category")
        limit = max(1, min(int(limit), 500))
        result: list[dict[str, Any]] = []
        with self.store.connect() as connection:
            query = "SELECT * FROM qq_control_events WHERE owner_scope=?"
            params: list[Any] = [principal.owner_scope]
            if category:
                query += " AND category=?"; params.append(category)
            if level:
                query += " AND level=?"; params.append(level.upper())
            query += " ORDER BY created_at DESC,seq DESC LIMIT ?"; params.append(limit)
            for row in connection.execute(query, params).fetchall():
                result.append({"id": row["event_id"], "time": row["created_at"],
                               "channel": "qq", "category": row["category"],
                               "level": row["level"], "event": row["event_type"],
                               "group_id": row["group_id"], "archive_id": row["archive_id"],
                               "endpoint_id": row["endpoint_id"], "data": json.loads(row["public_json"])})
            event_categories = {event: (
                "inbox" if event.startswith("inbox.") or event == "inbound.received" else
                "delivery" if event.startswith("delivery.") else
                "group" if event.startswith("participant.") or "group_" in event else "persona")
                for event in _QQ_DOMAIN_EVENTS}
            event_levels = {event: "ERROR" if event.endswith(("failed", "unknown")) else "INFO"
                            for event in _QQ_DOMAIN_EVENTS}
            selected_events = sorted(event for event in _QQ_DOMAIN_EVENTS
                                     if (not category or category == event_categories[event])
                                     and (not level or level.upper() == event_levels[event]))
            domain_rows = []
            if selected_events:
                # Apply visibility and filters before LIMIT; unrelated traffic must
                # not hide this owner's latest events or force full ID-table reads.
                domain_rows = connection.execute(
                    "SELECT d.event_id,d.stream_id,d.event_type,d.payload_json,d.occurred_at "
                    "FROM domain_events d WHERE d.event_type IN (%s) AND ("
                    "EXISTS (SELECT 1 FROM endpoints e WHERE e.owner_scope=? AND e.kind='qq' "
                    "AND substr(d.stream_id,1,length(e.endpoint_id)+10)='inbox:qq:'||e.endpoint_id||':') OR "
                    "EXISTS (SELECT 1 FROM qq_deliveries q WHERE d.stream_id='delivery:'||q.delivery_id "
                    "AND (q.owner_scope=? OR substr(q.owner_scope,1,length(?)+1)=?||'/')) OR "
                    "EXISTS (SELECT 1 FROM group_memberships g WHERE g.owner_scope=? "
                    "AND (d.stream_id='group:'||g.group_id "
                    "OR substr(d.stream_id,1,length(g.group_id)+7)='group:'||g.group_id||':')) OR "
                    "EXISTS (SELECT 1 FROM persona_records_v2 p WHERE p.owner_scope=? "
                    "AND d.stream_id='persona:'||p.persona_id) OR "
                    "EXISTS (SELECT 1 FROM qq_archives a WHERE a.owner_scope=? "
                    "AND (d.stream_id='persona:'||a.persona_id "
                    "OR d.stream_id='persona-binding:binding:qq:archive:'||a.archive_id))) "
                    "ORDER BY d.occurred_at DESC,d.event_id DESC LIMIT ?" %
                    ",".join("?" for _ in selected_events),
                    (*selected_events, *((principal.owner_scope,) * 7), limit)).fetchall()
            for row in domain_rows:
                event = row["event_type"]
                event_category = event_categories[event]
                try:
                    payload = _safe_event_payload(json.loads(row["payload_json"]))
                except (TypeError, ValueError):
                    payload = {}
                event_level = event_levels[event]
                result.append({"id": row["event_id"], "time": row["occurred_at"], "channel": "qq",
                               "category": event_category, "level": event_level, "event": event,
                               "group_id": payload.get("group_id"), "archive_id": payload.get("archive_id"),
                               "endpoint_id": payload.get("endpoint_id"), "data": payload})
        result.sort(key=lambda item: (item["time"], item["id"]), reverse=True)
        return result[:limit]

    def revoke_suspended_message(self, principal, endpoint_id, handle_id, body, *, input_control):
        if not principal.is_operator:
            raise DomainFault(403, 'FORBIDDEN', 'authorization', 'QQ administration requires an operator')
        self._qq_endpoint(principal, endpoint_id)
        return input_control.revoke_suspended_message(principal, endpoint_id, handle_id, body)

    def _qq_endpoint(self, principal: Principal, endpoint_id: str) -> dict[str, Any]:
        endpoint = self.control.get_endpoint(principal, endpoint_id)
        if endpoint["data"].get("kind") != "qq":
            raise DomainFault(422, "QQ_ENDPOINT_REQUIRED", "validation", "Endpoint kind must be qq")
        return endpoint

    def _onebot(self, endpoint: dict[str, Any], action: str) -> dict[str, Any]:
        if (getattr(self.control, "qq_observation_only", False)
                and action not in {"get_status", "get_login_info"}):
            raise DomainFault(403, "QQ_OUTBOUND_DISABLED", "authorization",
                              "QQ observation mode permits only login/status reads")
        data = endpoint["data"]
        configuration = data.get("configuration") or {}
        base = str(configuration.get("http_api_url") or data.get("address") or "").rstrip("/")
        if not base:
            raise OSError("QQ endpoint address is empty")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        purpose = configuration.get("outbound_secret_purpose")
        if purpose:
            try:
                headers["Authorization"] = "Bearer " + self.control.resolve_secret(str(purpose))
            except DomainFault as exc:
                if exc.code != "SECRET_NOT_CONFIGURED":
                    raise
        request = urllib.request.Request(base + "/" + action.lstrip("/"), data=b"{}",
                                         headers=headers, method="POST")
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        opener = urllib.request.build_opener(NoRedirect())
        with opener.open(request, timeout=float(configuration.get("request_timeout_seconds", 10))) as response:
            if response.status != 200:
                raise OSError(f"HTTP {response.status}")
            decoded = json.loads(response.read(256 * 1024).decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ValueError("OneBot response is not an object")
        return decoded

    def login_status(self, principal: Principal, endpoint_id: str, *, refresh: bool = True) -> dict[str, Any]:
        refresh_started_at = utc_now()
        endpoint = self._qq_endpoint(principal, endpoint_id)
        configuration = endpoint["data"].get("configuration") or {}
        mode = endpoint["data"].get("launch_mode")
        state, process_started, napcat_ready, qq_logged_in = "UNVERIFIED", False, False, False
        bot_identity = last_error = None
        evidence = {"onebot_get_status": False, "onebot_get_login_info": False, "onebot_online": None,
                    "web_ui_reachable": False}
        local_launch = self._local_launch_view(endpoint_id)
        if local_launch["process_started"]:
            process_started, state = True, "PROCESS_STARTED"
            web_ui_url = configuration.get("login_ui_url") or self.local_login.get("web_ui_url")
            web_ui_ready, _ = self._loopback_ui_reachable(web_ui_url)
            if web_ui_ready:
                napcat_ready, evidence["web_ui_reachable"], state = True, True, "NAPCAT_READY"
        managed_process_active = False
        if mode == "managed":
            with self.store.connect() as connection:
                process = connection.execute(
                    "SELECT status FROM managed_endpoint_processes WHERE endpoint_id=?", (endpoint_id,)).fetchone()
            managed_process_active = bool(process and process["status"] == "ACTIVE")
        if mode == "disabled":
            state = "PROCESS_STOPPED"
        elif refresh:
            try:
                status = self._onebot(endpoint, "get_status")
                if (status.get('status') != 'ok' or type(status.get('retcode')) is not int
                        or status['retcode'] != 0):
                    raise DomainFault(502, 'QQ_STATUS_FAILED', 'provider', 'OneBot status read did not succeed')
                evidence["onebot_get_status"] = True
                napcat_ready = True
                status_data = status.get("data") if isinstance(status.get("data"), dict) else {}
                online = status_data.get('online')
                evidence['onebot_online'] = online if type(online) is bool else None
                raw_hint = json.dumps(status_data, ensure_ascii=False).lower()
                if any(token in raw_hint for token in ("device_confirmation", "device-confirmation", "confirm_device")):
                    state = "DEVICE_CONFIRMATION"
                elif any(token in raw_hint for token in ("qr_pending", "qrcode", "qr_code")):
                    state = "QR_PENDING"
                elif "expired" in raw_hint:
                    state = "EXPIRED"
                else:
                    state = "NAPCAT_READY"
                try:
                    login = self._onebot(endpoint, "get_login_info")
                    if (login.get('status') != 'ok' or type(login.get('retcode')) is not int
                            or login['retcode'] != 0):
                        raise DomainFault(502, 'QQ_LOGIN_INFO_FAILED', 'provider', 'OneBot account read did not succeed')
                    login_data = login.get("data") if isinstance(login.get("data"), dict) else {}
                    user_id = login_data.get("user_id")
                    evidence["onebot_get_login_info"] = True
                    if user_id not in (None, "", 0, "0"):
                        # NapCat retains this identity after KickedOffLine. It
                        # identifies the account, not its current online state.
                        bot_identity = str(user_id)
                        configured_identity = str(configuration.get('bot_identity') or '')
                        if configured_identity and bot_identity != configured_identity:
                            state, last_error = 'UNVERIFIED', 'QQ_ACCOUNT_IDENTITY_MISMATCH'
                        elif online is True:
                            qq_logged_in, state = True, "QQ_LOGGED_IN"
                        elif state not in {"QR_PENDING", "DEVICE_CONFIRMATION", "EXPIRED"}:
                            state = "QQ_LOGGED_OUT" if online is False else "UNVERIFIED"
                    elif state not in {"QR_PENDING", "DEVICE_CONFIRMATION", "EXPIRED"}:
                        state = "QQ_LOGGED_OUT"
                except (DomainFault, OSError, urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
                        ValueError, json.JSONDecodeError) as exc:
                    last_error = exc.code if isinstance(exc, DomainFault) else type(exc).__name__
                    if state == "NAPCAT_READY":
                        state = "QQ_LOGGED_OUT" if online is False else "UNVERIFIED"
            except (DomainFault, OSError, urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
                    ValueError, json.JSONDecodeError) as exc:
                state = "NAPCAT_READY" if napcat_ready else "PROCESS_STARTED" if process_started else "FAILED"
                last_error = exc.code if isinstance(exc, DomainFault) else type(exc).__name__
        if state not in _LOGIN_STATES:
            state = "FAILED"
        observed_at = utc_now()
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute('SELECT * FROM qq_login_observations WHERE endpoint_id=?', (endpoint_id,)).fetchone()
            try:
                newer = bool(current and datetime.fromisoformat(current['observed_at'].replace('Z', '+00:00')) >=
                             datetime.fromisoformat(refresh_started_at.replace('Z', '+00:00')))
            except (TypeError, ValueError):
                newer = False
            if newer:
                # HTTP reads occur outside the write transaction. A heartbeat
                # committed meanwhile wins over this older in-flight refresh.
                state, qq_logged_in = current['state'], bool(current['qq_logged_in'])
                bot_identity, last_error, observed_at = current['bot_identity'], current['last_error'], current['observed_at']
                process_started, napcat_ready = bool(current['process_started']), bool(current['napcat_ready'])
                evidence['superseded_by_newer_observation'] = True
                evidence['onebot_online'] = True if qq_logged_in else False if state == 'QQ_LOGGED_OUT' else None
            else:
                connection.execute(
                    "INSERT INTO qq_login_observations(endpoint_id,owner_scope,state,process_started,napcat_ready,"
                    "onebot_connected,qq_logged_in,bot_identity,last_error,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(endpoint_id) DO UPDATE SET "
                    "owner_scope=excluded.owner_scope,state=excluded.state,process_started=excluded.process_started,"
                    "napcat_ready=excluded.napcat_ready,onebot_connected=excluded.onebot_connected,"
                    "qq_logged_in=excluded.qq_logged_in,bot_identity=excluded.bot_identity,"
                    "last_error=excluded.last_error,observed_at=excluded.observed_at",
                    (endpoint_id, principal.owner_scope, state, int(process_started), int(napcat_ready),
                     int(evidence["onebot_get_status"]), int(qq_logged_in), bot_identity, last_error, observed_at))
                self._event(connection, principal, "transport" if napcat_ready else "diagnostic",
                            "qq.login_observed", level="INFO" if state == "QQ_LOGGED_IN" else "ERROR" if state == "FAILED" else "INFO",
                            endpoint_id=endpoint_id, data={"endpoint_id": endpoint_id, "state": state,
                                                           "bot_identity": bot_identity, "status": state})
            connection.commit()
        login_ui = configuration.get("login_ui_url")
        return {"endpoint_id": endpoint_id, "state": state, "process_started": process_started,
                "napcat_ready": napcat_ready, "qq_logged_in": qq_logged_in,
                "bot_identity": bot_identity, "last_error": last_error, "observed_at": observed_at,
                "verification": "VERIFIED" if qq_logged_in else "UNVERIFIED",
                "evidence": {**evidence, "managed_adapter_active": managed_process_active},
                "local_launcher": local_launch, "login_control": {
                    "mode": "external_napcat_ui" if login_ui else
                            "native_window" if local_launch["available"] else "unavailable",
                    "open_ui_available": bool(login_ui) or local_launch["available"],
                    "start_local_available": local_launch["available"],
                    "embedded_qr_available": False,
                    "note": "OneBot只用于状态和账号回读；扫码/设备确认由已打开的真实NapCat/QQ窗口承担。",
                }}

    def observe_heartbeat(self, endpoint_id: str, payload: dict[str, Any], *, transport='websocket') -> dict[str, Any]:
        """Consume an authenticated original ingress heartbeat into its login row.

        A positive heartbeat refreshes a previously verified same-account login;
        it cannot invent login verification or revive a confirmed logged-out row.
        """
        status = payload.get('status') if isinstance(payload.get('status'), dict) else {}
        online = status.get('online')
        identity = payload.get('self_id')
        if (type(online) is not bool or isinstance(identity, bool) or
                not str(identity or '').isdigit() or int(identity) <= 0):
            raise DomainFault(422, 'QQ_HEARTBEAT_INVALID', 'validation', 'Heartbeat online and account identity are required')
        identity = str(identity)
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            endpoint = connection.execute("SELECT * FROM endpoints WHERE endpoint_id=? AND kind='qq' AND status='PUBLISHED'",
                                          (endpoint_id,)).fetchone()
            if endpoint is None or endpoint['launch_mode'] == 'disabled':
                raise DomainFault(409, 'QQ_ENDPOINT_UNAVAILABLE', 'dependency', 'Heartbeat endpoint is not published')
            prior = connection.execute('SELECT * FROM qq_login_observations WHERE endpoint_id=?', (endpoint_id,)).fetchone()
            configuration = json.loads(endpoint['configuration_json'] or '{}')
            configured = str(configuration.get('bot_identity') or '')
            expected = configured or (str(prior['bot_identity'] or '') if prior else '')
            if not expected or identity != expected:
                raise DomainFault(409, 'QQ_HEARTBEAT_IDENTITY_MISMATCH', 'authorization', 'Heartbeat account differs from the original binding')
            verified = bool(online and prior and prior['owner_scope'] == endpoint['owner_scope'] and
                            prior['qq_logged_in'] and str(prior['bot_identity']) == identity)
            state = 'QQ_LOGGED_IN' if verified else 'QQ_LOGGED_OUT' if not online else 'UNVERIFIED'
            observed = utc_now()
            connection.execute('INSERT INTO qq_login_observations(endpoint_id,owner_scope,state,process_started,napcat_ready,'
                'onebot_connected,qq_logged_in,bot_identity,last_error,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(endpoint_id) DO UPDATE SET owner_scope=excluded.owner_scope,state=excluded.state,'
                'napcat_ready=excluded.napcat_ready,onebot_connected=excluded.onebot_connected,qq_logged_in=excluded.qq_logged_in,'
                'bot_identity=excluded.bot_identity,last_error=excluded.last_error,observed_at=excluded.observed_at',
                (endpoint_id, endpoint['owner_scope'], state, int(prior['process_started']) if prior else 0,
                 1, 1, int(verified), identity, 'QQ_ACCOUNT_OFFLINE' if not online else None, observed))
            connection.commit()
        return {'endpoint_id': endpoint_id, 'state': state, 'qq_logged_in': verified,
                'bot_identity': identity, 'onebot_online': online, 'observed_at': observed,
                'verification': 'VERIFIED' if verified else 'UNVERIFIED', 'transport': transport}

    def login_ui_access(self, principal: Principal, endpoint_id: str) -> dict[str, Any]:
        endpoint = self._qq_endpoint(principal, endpoint_id)
        url = ((endpoint["data"].get("configuration") or {}).get("login_ui_url") or
               self.local_login.get("web_ui_url"))
        if not isinstance(url, str) or not url:
            local_launch = self._local_launch_view(endpoint_id)
            if not local_launch["available"]:
                raise DomainFault(409, "NAPCAT_LOCAL_INSTALLATION_NOT_FOUND", "configuration",
                                  "未发现本机NapCat安装；请确认部署根目录旁的napcat安装仍存在")
            return {"endpoint_id": endpoint_id, "url": None,
                    "mode": "native_window", "reachable": local_launch["process_started"],
                    "error": None if local_launch["process_started"] else "NAPCAT_PROCESS_NOT_STARTED",
                    "expires": "provider-controlled", "cache": "no-store",
                    "login_state": "UNVERIFIED", "local_launcher": local_launch,
                    "instruction": "请在已打开的NapCat/QQ窗口中扫码或完成设备确认；本页只回读真实登录状态。"}
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.hostname.lower() not in {
                "127.0.0.1", "localhost", "::1"}:
            raise DomainFault(403, "NAPCAT_LOGIN_UI_DENIED", "authorization",
                              "NapCat login UI must be an explicitly configured loopback URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise DomainFault(422, "NAPCAT_LOGIN_UI_CREDENTIAL_DENIED", "validation",
                              "Persisted login UI URL cannot contain credentials, query parameters, or fragments")
        # Only the non-secret UI location is persisted. Any provider credential
        # is entered inside NapCat and is never handled by this product. Probe
        # only the configured loopback socket; never infer QQ login from it.
        reachable, error = self._loopback_ui_reachable(url)
        if not reachable and self.login_qr_path(principal, endpoint_id, required=False) is not None:
            return {"endpoint_id": endpoint_id, "url": f"/api/qq-admin/login/{endpoint_id}/qr",
                    "mode": "native_qr", "reachable": True, "error": None,
                    "expires": "provider-controlled", "cache": "no-store",
                    "login_state": "QR_PENDING",
                    "instruction": "请使用手机QQ扫描此二维码；二维码由本机NapCat生成。"}
        return {"endpoint_id": endpoint_id, "url": url, "mode": "web_ui", "reachable": reachable,
                "error": error, "expires": "provider-controlled", "cache": "no-store",
                "login_state": "UNVERIFIED"}

    def login_qr_path(self, principal: Principal, endpoint_id: str, *,
                      required: bool = True) -> Path | None:
        self._qq_endpoint(principal, endpoint_id)
        launch = self._local_launch_view(endpoint_id)
        root = Path(str(self.local_login.get("discovery_root") or ""))
        candidates = sorted(root.glob("versions/*/resources/app/napcat/cache/qrcode.png"),
                            key=lambda path: path.stat().st_mtime if path.is_file() else 0,
                            reverse=True)
        qr = next((path for path in candidates if path.is_file() and path.stat().st_size > 0), None)
        if launch.get("process_started") and qr is not None:
            return qr.resolve()
        if required:
            raise DomainFault(404, "NAPCAT_QR_NOT_READY", "not_found",
                              "NapCat login QR is not ready")
        return None

    def logout(self, principal: Principal, endpoint_id: str) -> dict[str, Any]:
        endpoint = self._qq_endpoint(principal, endpoint_id)
        configuration = endpoint["data"].get("configuration") or {}
        action = configuration.get("logout_action_path")
        if not isinstance(action, str) or not action.strip():
            raise DomainFault(409, "NAPCAT_LOGOUT_UNAVAILABLE", "configuration",
                              "This NapCat installation has no verified remote logout action; use its QQ window")
        self._onebot(endpoint, action.strip("/"))
        with self.store.connect() as connection:
            self._event(connection, principal, "control", "qq.logout_requested", endpoint_id=endpoint_id,
                        data={"endpoint_id": endpoint_id, "status": "REQUESTED"})
        return self.login_status(principal, endpoint_id, refresh=True)

    def summary(self, principal: Principal) -> dict[str, Any]:
        endpoints = [row for row in self.control.list_endpoints(principal)
                     if row["data"].get("kind") == "qq"]
        with self.store.connect() as connection:
            observations = connection.execute(
                "SELECT * FROM qq_login_observations WHERE owner_scope=? ORDER BY observed_at DESC",
                (principal.owner_scope,)).fetchall()
            transport_table=connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_transport_state'").fetchone()
            transports={row['endpoint_id']:dict(row) for row in connection.execute(
                "SELECT t.* FROM qq_transport_state t JOIN endpoints e ON e.endpoint_id=t.endpoint_id WHERE e.owner_scope=? AND e.kind='qq'",
                (principal.owner_scope,)).fetchall()} if transport_table else {}
        endpoint_ids={endpoint['id'] for endpoint in endpoints}
        by_endpoint = {row["endpoint_id"]: {
            "endpoint_id": row["endpoint_id"], "state": row["state"],
            "process_started": bool(row["process_started"]), "napcat_ready": bool(row["napcat_ready"]),
            "onebot_connected": bool(row["onebot_connected"]),
            "qq_logged_in": bool(row["qq_logged_in"]), "bot_identity": row["bot_identity"],
            "last_error": row["last_error"], "observed_at": row["observed_at"],
            "verification": "VERIFIED" if row["qq_logged_in"] else "UNVERIFIED",
        } for row in observations if row['endpoint_id'] in endpoint_ids}
        for endpoint in endpoints:
            endpoint_id = endpoint["id"]
            observation = by_endpoint.setdefault(endpoint_id, {
                "endpoint_id": endpoint_id, "state": "UNVERIFIED", "process_started": False,
                "napcat_ready": False, "onebot_connected": False,
                "qq_logged_in": False, "bot_identity": None,
                "last_error": None, "observed_at": None, "verification": "UNVERIFIED",
            })
            local_launch = self._local_launch_view(endpoint_id)
            observation["local_launcher"] = local_launch
            if local_launch["process_started"]:
                observation["process_started"] = True
                configuration = endpoint["data"].get("configuration") or {}
                web_ui_url = configuration.get("login_ui_url") or self.local_login.get("web_ui_url")
                web_ui_ready, _ = self._loopback_ui_reachable(web_ui_url)
                if web_ui_ready:
                    observation["napcat_ready"] = True
                if not observation["qq_logged_in"]:
                    observation["state"] = "NAPCAT_READY" if observation["napcat_ready"] else "PROCESS_STARTED"
            elif not observation["onebot_connected"] and not observation["qq_logged_in"]:
                observation["process_started"] = False
                observation["napcat_ready"] = False
                observation["state"] = "FAILED" if observation["last_error"] else "PROCESS_STOPPED"
            transport=transports.get(endpoint_id)
            configuration=endpoint['data'].get('configuration') or {}
            requires_socket=configuration.get('ingress_mode')=='websocket'
            if (transport is not None or requires_socket or endpoint['status']!='PUBLISHED'
                    or endpoint['data'].get('launch_mode')=='disabled'):
                current=transport or {'state':'UNOBSERVED','mode':'websocket','last_error':None,'last_observed_at':None,'bot_identity':None,'session_identity':None}
                if requires_socket and current.get('state') == 'ACTIVE':
                    from .qq_transport import INGRESS_LIVENESS_SECONDS
                    try:
                        stamp = datetime.fromisoformat(str(current.get('last_observed_at') or '').replace('Z', '+00:00'))
                        age = (datetime.now(timezone.utc) - stamp).total_seconds()
                        fresh_transport = 0 <= age < INGRESS_LIVENESS_SECONDS
                    except (ValueError, TypeError):
                        fresh_transport = False
                    if not fresh_transport:
                        current = {**current, 'state': 'STALE', 'last_error': 'QQ_INGRESS_OBSERVATION_STALE'}
                active=(current.get('state')=='ACTIVE' and endpoint['status']=='PUBLISHED'
                    and endpoint['data'].get('launch_mode')!='disabled'
                    and (not requires_socket or current.get('mode')=='websocket'))
                observation['transport']={key:current.get(key) for key in ('state','mode','last_error','last_observed_at','bot_identity')}
                observation['onebot_connected']=active
                if not active:
                    # Login success is historical account evidence. It cannot
                    # override the current original ingress owner's disconnect.
                    observation['qq_logged_in']=False
                    observation['verification']='UNVERIFIED'
                    observation['state']=current.get('state') or 'UNOBSERVED'
                    observation['last_error']=current.get('last_error')
                elif current.get('bot_identity') and observation.get('bot_identity') and str(current['bot_identity'])!=str(observation['bot_identity']):
                    observation['qq_logged_in']=False
                    observation['verification']='UNVERIFIED'
                    observation['state']='ONEBOT_CONNECTED'
        now = datetime.now(timezone.utc)
        for observation in by_endpoint.values():
            try:
                stamp = datetime.fromisoformat(str(observation.get('observed_at') or '').replace('Z', '+00:00'))
                age = (now - stamp).total_seconds()
            except (TypeError, ValueError):
                age = None
            fresh = age is not None and 0 <= age <= QQ_ACCOUNT_OBSERVATION_MAX_AGE_SECONDS
            observation['account_observation_fresh'] = fresh
            observation['account_observation_max_age_seconds'] = QQ_ACCOUNT_OBSERVATION_MAX_AGE_SECONDS
            if observation['qq_logged_in'] and not fresh:
                observation['qq_logged_in'] = False
                observation['verification'] = 'UNVERIFIED'
                observation['state'] = 'UNVERIFIED'
                observation['last_error'] = 'QQ_ACCOUNT_OBSERVATION_STALE'
        lifecycle = {
            "provider_process_started": any(item["process_started"] for item in by_endpoint.values()),
            "napcat_ready": any(item["napcat_ready"] for item in by_endpoint.values()),
            "onebot_connected": any(item["onebot_connected"] for item in by_endpoint.values()),
            "account_verified": any(item["qq_logged_in"] for item in by_endpoint.values()),
        }
        lifecycle["phase"] = ("QQ_LOGGED_IN" if lifecycle["account_verified"] else
                              "ONEBOT_CONNECTED" if lifecycle["onebot_connected"] else
                              "NAPCAT_READY" if lifecycle["napcat_ready"] else
                              "PROCESS_STARTED" if lifecycle["provider_process_started"] else
                              "PROCESS_STOPPED")
        lifecycle["readiness"] = ("ready" if lifecycle["account_verified"] and lifecycle['onebot_connected'] else
                                  "pending" if lifecycle["provider_process_started"] else "degraded")
        return {"channel": "qq", "connection": "CONNECTED" if lifecycle["account_verified"] else "NOT_CONNECTED",
                "verification": "VERIFIED" if lifecycle["account_verified"] else "UNVERIFIED",
                "lifecycle": lifecycle,
                "observation_only": bool(getattr(self.control, 'qq_observation_only', False)),
                "endpoints": [{"id": endpoint["id"], "version": endpoint["version"],
                               "status": endpoint["status"], "launch_mode": endpoint["data"]["launch_mode"],
                               "address": endpoint["data"].get("address"),
                               "observation": by_endpoint[endpoint["id"]]} for endpoint in endpoints],
                "groups": len(self.groups(principal)), "archives": len(self.archives(principal))}
