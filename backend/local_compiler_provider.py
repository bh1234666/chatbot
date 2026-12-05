from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import tempfile
from typing import Any


class LocalCompilerProviderError(ValueError):
    pass


class LocalMinGWCompilerProvider:
    """Bounded loopback compiler. Produced binaries are returned, never executed."""

    _NAMES = {"c": "gcc.exe", "cpp": "g++.exe"}
    _OPTIMIZATION = {"-O0", "-O1", "-O2", "-O3", "-Os", "-Og", "-Ofast"}
    _COMMON = {"-g", "-Wall", "-Wextra", "-Werror", "-pedantic", "-pipe"}
    _C_STANDARDS = re.compile(r"^-std=(?:c89|c90|c99|c11|c17|c18|c23|gnu89|gnu90|gnu99|gnu11|gnu17|gnu18|gnu23)$")
    _CPP_STANDARDS = re.compile(r"^-std=(?:c\+\+|gnu\+\+)(?:98|03|11|14|17|20|23|26)$")

    @classmethod
    def supports(cls, endpoint: Any, configuration: dict[str, Any]) -> bool:
        address = str(endpoint["address"] or "")
        return address == "loopback://mingw" or configuration.get("provider") == "local_mingw"

    @classmethod
    def discover(cls, language: str, configuration: dict[str, Any]) -> dict[str, Any]:
        if language not in cls._NAMES:
            raise LocalCompilerProviderError("unsupported language")
        configured = configuration.get(f"{language}_compiler_path") or configuration.get("compiler_path")
        candidates = ([Path(configured)] if isinstance(configured, str) and configured else [])
        for root_key in ("deployment_root", "tool_root"):
            root = configuration.get(root_key)
            if isinstance(root, str) and root:
                candidates.extend((Path(root, "bin", cls._NAMES[language]),
                                   Path(root, cls._NAMES[language])))
        legacy = configuration.get("legacy_discovery_paths") or []
        if isinstance(legacy, dict):
            item = legacy.get(language)
            if isinstance(item, str) and item:
                candidates.append(Path(item))
        elif isinstance(legacy, list):
            expected_names = {cls._NAMES[language].lower(),
                              cls._NAMES[language].removesuffix(".exe").lower()}
            candidates.extend(Path(item) for item in legacy
                              if isinstance(item, str) and item
                              and Path(item).name.lower() in expected_names)
        found = shutil.which("gcc" if language == "c" else "g++")
        if found:
            candidates.append(Path(found))
        for candidate in candidates:
            try:
                resolved = candidate.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if resolved.is_file():
                observation = cls._observe(resolved)
                observation_ready = bool(observation["version"] and observation["target"])
                material = {
                    "executable_sha256": cls._fingerprint(resolved),
                    "version": observation["version"],
                    "target": observation["target"],
                }
                return {
                    "provider": "local_mingw",
                    "language": language,
                    "ready": observation_ready,
                    "path": str(resolved),
                    "executable_sha256": material["executable_sha256"],
                    "version": observation["version"],
                    "target": observation["target"],
                    "fingerprint_sha256": hashlib.sha256(
                        json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest().upper(),
                    "reason": None if observation_ready else "toolchain_observation_failed",
                }
        return {
            "provider": "local_mingw",
            "language": language,
            "ready": False,
            "path": None,
            "fingerprint_sha256": None,
            "reason": "compiler_not_found",
        }

    @staticmethod
    def _fingerprint(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest().upper()

    @staticmethod
    def _observation_command(path: Path, argument: str) -> str:
        try:
            result = subprocess.run(
                [str(path), argument], shell=False, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5, check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return result.stdout.decode("utf-8", errors="replace").strip()[:8192]

    @classmethod
    def _observe(cls, path: Path) -> dict[str, str]:
        return {"version": cls._observation_command(path, "--version"),
                "target": cls._observation_command(path, "-dumpmachine")}

    @classmethod
    def _options(cls, values: Any, language: str) -> list[str]:
        if not isinstance(values, list) or len(values) > 32:
            raise LocalCompilerProviderError("compiler options must be a bounded list")
        result: list[str] = []
        for value in values:
            if (not isinstance(value, str) or not value or "\x00" in value
                    or value.startswith("@") or value in {"-o", "-c", "-E", "-S"}
                    or (value not in cls._COMMON and value not in cls._OPTIMIZATION
                        and not (cls._C_STANDARDS.fullmatch(value) if language == "c"
                                 else cls._CPP_STANDARDS.fullmatch(value)))):
                raise LocalCompilerProviderError("compiler option is not allowed")
            result.append(value)
        return result

    @classmethod
    def compile(cls, payload: dict[str, Any], configuration: dict[str, Any]) -> dict[str, Any]:
        language = payload.get("language")
        if language not in cls._NAMES:
            raise LocalCompilerProviderError("unsupported language")
        if payload.get("cancel_requested") is True:
            return {"exit_code": None, "diagnostics": ["cancelled_before_dispatch"],
                    "toolchain": {"provider": "local_mingw", "language": language,
                                  "observation": "skipped_due_to_cancellation"},
                    "cancelled": True,
                    "cleanup_receipt": {"attempted": False, "method": "not_started",
                                        "confirmed_terminated": True,
                                        "temporary_directory_cleanup": "not_created"}}
        readiness = cls.discover(str(language), configuration)
        if not readiness["ready"]:
            return {"exit_code": None, "diagnostics": ["compiler_not_ready"],
                    "toolchain": readiness, "readiness": readiness}
        if payload.get("target", "native") != "native":
            raise LocalCompilerProviderError("local MinGW supports only the native target")
        source = payload.get("source") or {}
        try:
            content = base64.b64decode(source["content_base64"], validate=True)
        except (KeyError, TypeError, ValueError) as exc:
            raise LocalCompilerProviderError("source payload is invalid") from exc
        expected = source.get("sha256")
        if not isinstance(expected, str) or hashlib.sha256(content).hexdigest().lower() != expected.lower():
            raise LocalCompilerProviderError("source fingerprint differs")
        maximum_source = int(configuration.get("max_source_bytes", 2 * 1024 * 1024))
        maximum_output = int(configuration.get("max_output_bytes", 16 * 1024 * 1024))
        maximum_diagnostics = int(configuration.get("max_diagnostic_bytes", 1024 * 1024))
        timeout = min(max(float(configuration.get("timeout_seconds", 30)), 0.1), 300.0)
        if not content or len(content) > maximum_source:
            raise LocalCompilerProviderError("source budget exceeded")
        options = cls._options(payload.get("options") or [], str(language))
        suffix = ".c" if language == "c" else ".cpp"
        with tempfile.TemporaryDirectory(prefix="afv2-compile-") as temporary:
            source_path = Path(temporary, "source" + suffix)
            output_path = Path(temporary, "output.exe")
            source_path.write_bytes(content)
            argv = [readiness["path"], str(source_path), *options, "-o", str(output_path)]
            process = cls._spawn(
                argv, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=((subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
                               if os.name == "nt" else 0),
                start_new_session=os.name != "nt",
            )
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                cleanup = cls._terminate_tree(process)
                return {"exit_code": None, "diagnostics": ["compiler_timeout"],
                        "toolchain": readiness, "readiness": readiness, "timed_out": True,
                        "cleanup_receipt": cleanup}
            diagnostic_bytes = (stdout + stderr)[:maximum_diagnostics]
            diagnostics = diagnostic_bytes.decode("utf-8", errors="replace").splitlines()
            response: dict[str, Any] = {
                "exit_code": process.returncode,
                "diagnostics": diagnostics,
                "toolchain": readiness,
                "readiness": readiness,
                "argv_shell": False,
                "output_executed": False,
            }
            if process.returncode == 0 and output_path.is_file():
                output = output_path.read_bytes()
                if len(output) > maximum_output:
                    raise LocalCompilerProviderError("compiler output budget exceeded")
                response["output_base64"] = base64.b64encode(output).decode("ascii")
                response["output_sha256"] = hashlib.sha256(output).hexdigest().upper()
                if payload.get("run") is True:
                    expected_codes = payload.get("expected_exit_codes") or [0]
                    if (not isinstance(expected_codes, list) or not expected_codes
                            or len(expected_codes) > 16 or not all(isinstance(code, int) for code in expected_codes)):
                        raise LocalCompilerProviderError("expected exit codes are invalid")
                    run_environment = os.environ.copy()
                    run_environment["PATH"] = str(Path(readiness["path"]).parent) + os.pathsep + run_environment.get("PATH", "")
                    runner = cls._spawn(
                        [str(output_path)], shell=False, cwd=temporary, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        env=run_environment,
                        creationflags=((subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
                                       if os.name == "nt" else 0),
                        start_new_session=os.name != "nt",
                    )
                    try:
                        run_stdout, run_stderr = runner.communicate(timeout=timeout)
                        response["run"] = {
                            "exit_code": runner.returncode,
                            "expected_exit_codes": expected_codes,
                            "exit_code_expected": runner.returncode in expected_codes,
                            "stdout": run_stdout[:maximum_diagnostics].decode("utf-8", errors="replace"),
                            "stderr": run_stderr[:maximum_diagnostics].decode("utf-8", errors="replace"),
                            "timed_out": False,
                        }
                    except subprocess.TimeoutExpired:
                        cleanup = cls._terminate_tree(runner)
                        response["run"] = {"exit_code": None, "expected_exit_codes": expected_codes,
                                           "exit_code_expected": False, "stdout": "", "stderr": "",
                                           "timed_out": True, "cleanup_receipt": cleanup}
                    response["output_executed"] = True
            return response

    @staticmethod
    def _spawn(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        return subprocess.Popen(argv, **kwargs)

    @staticmethod
    def _terminate_tree(process: subprocess.Popen[bytes]) -> dict[str, Any]:
        attempted = True
        method = "killpg"
        try:
            if os.name == "nt":
                method = "taskkill_tree"
                subprocess.run(
                    ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                    shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, timeout=5, check=False,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (OSError, subprocess.TimeoutExpired, ProcessLookupError):
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
        return {"attempted": attempted, "method": method,
                "confirmed_terminated": process.poll() is not None,
                "temporary_directory_cleanup": "context_exit"}


def initialize_loopback_compiler_endpoint(configuration: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a publishable Endpoint draft plus current local readiness; no global composition side effect."""
    config = dict(configuration or {})
    config["provider"] = "local_mingw"
    c = LocalMinGWCompilerProvider.discover("c", config)
    cpp = LocalMinGWCompilerProvider.discover("cpp", config)
    return {
        "endpoint": {
            "kind": "compiler",
            "address": "loopback://mingw",
            "launch_mode": "external",
            "configuration": config,
        },
        "manifest": {
            "provider": "local_mingw",
            "capabilities": ["compile.c", "compile.cpp"],
            "readiness": {"ready": c["ready"] and cpp["ready"], "c": c, "cpp": cpp},
        },
    }
