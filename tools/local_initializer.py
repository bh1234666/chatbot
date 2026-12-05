"""Deployment-local environment/provider initialization before Backend launch."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import sys
from typing import Any, Callable


LOCAL_CONFIG_NAME = "local-environment.json"
EFFECTIVE_CONFIG_NAME = "effective-local-config.json"
STATE_NAME = "local-initialization-state.json"


def _context_window_override() -> int | None:
    """Read the launch-time context window override without silent fallback."""
    raw = os.environ.get("AFV2_MODEL_CONTEXT_WINDOW_TOKENS")
    if raw is None or raw == "":
        return None
    if not raw.isdecimal():
        raise ValueError("AFV2_MODEL_CONTEXT_WINDOW_TOKENS must be a positive integer")
    value = int(raw)
    if value <= max(1, value * 5 // 100) + 4096:
        raise ValueError("AFV2_MODEL_CONTEXT_WINDOW_TOKENS leaves no input budget")
    return value


def _image_understanding_overrides() -> dict[str, Any]:
    strategy = os.environ.get("AFV2_IMAGE_UNDERSTANDING_STRATEGY", "none").lower()
    default_pool = ("deepseek" if os.environ.get("AFV2_MODEL_API_KEY")
                    and "deepseek" in os.environ.get("AFV2_MODEL_BASE_URL", "https://api.deepseek.com").lower()
                    else "disabled")
    pool = os.environ.get("AFV2_VISION_PROVIDER_POOL", default_pool).lower()
    if strategy not in {"none", "ocr-only", "vision-supplement"}:
        raise ValueError("AFV2_IMAGE_UNDERSTANDING_STRATEGY must be none, ocr-only, or vision-supplement")
    if pool not in {"disabled", "deepseek", "claude", "gpt"}:
        raise ValueError("AFV2_VISION_PROVIDER_POOL must be disabled, deepseek, claude, or gpt")
    model = os.environ.get("AFV2_VISION_MODEL", "")
    return {"strategy": strategy, "vision_provider_pool": pool,
            "gpt_vision_state": "deferred",
            "vision_base_url": os.environ.get(
                "AFV2_VISION_BASE_URL",
                os.environ.get("AFV2_MODEL_BASE_URL", "https://api.deepseek.com") if pool in {"deepseek", "claude"} else ""),
            "vision_model": model,
            "vision_api_key_env": os.environ.get("AFV2_VISION_API_KEY_ENV", "AFV2_MODEL_API_KEY"),
            "vision_timeout_seconds": 30, "vision_max_bytes": 10 * 1024 * 1024,
            "vision_max_images": 4,
            "vision_allowed_mime_types": ["image/jpeg", "image/png", "image/webp", "image/gif"]}


def _background_media_overrides() -> dict[str, Any]:
    def integer(name: str, default: int, minimum: int, maximum: int) -> int:
        raw = os.environ.get(name, str(default))
        if not raw.lstrip("-").isdecimal():
            raise ValueError(f"{name} must be an integer")
        value = int(raw)
        if not minimum <= value <= maximum:
            raise ValueError(f"{name} is outside bounds")
        return value
    strategy = os.environ.get("AFV2_BACKGROUND_MEDIA_STRATEGY", "vision-supplement").lower()
    if strategy not in {"ocr-only", "vision-supplement"}:
        raise ValueError("AFV2_BACKGROUND_MEDIA_STRATEGY must be ocr-only or vision-supplement")
    return {
        "enabled": os.environ.get("AFV2_BACKGROUND_MEDIA_ENABLED", "true").lower() in {"1", "true", "yes"},
        "idle_only": os.environ.get("AFV2_BACKGROUND_MEDIA_IDLE_ONLY", "true").lower() in {"1", "true", "yes"},
        "priority": integer("AFV2_BACKGROUND_MEDIA_PRIORITY", 10, -100, 100),
        "max_concurrency": integer("AFV2_BACKGROUND_MEDIA_MAX_CONCURRENCY", 1, 1, 4),
        "queue_limit": integer("AFV2_BACKGROUND_MEDIA_QUEUE_LIMIT", 32, 1, 256),
        "budget_per_hour": integer("AFV2_BACKGROUND_MEDIA_BUDGET_PER_HOUR", 0, 0, 256),
        "daily_job_budget": integer("AFV2_BACKGROUND_MEDIA_DAILY_JOB_BUDGET", 100, 0, 10000),
        "daily_token_budget": integer("AFV2_BACKGROUND_MEDIA_DAILY_TOKEN_BUDGET", 100000, 0, 100000000),
        "max_tokens_per_job": integer("AFV2_BACKGROUND_MEDIA_MAX_TOKENS_PER_JOB", 8000, 256, 100000),
        "ttl_seconds": integer("AFV2_BACKGROUND_MEDIA_TTL_SECONDS", 3600, 60, 7 * 86400),
        "strategy": strategy,
        "file_content_enabled": os.environ.get("AFV2_BACKGROUND_FILE_CONTENT_ENABLED", "false").lower()
                                in {"1", "true", "yes"},
    }


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _canonical(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest().upper()


def _domain_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), default=str
    ).encode()).hexdigest().upper()


def _tree_hash(path: Path) -> str:
    digest = hashlib.sha256()
    if not path.exists():
        return hashlib.sha256(b"ABSENT").hexdigest().upper()
    for member in sorted(item for item in path.rglob("*") if item.is_file()):
        digest.update(member.relative_to(path).as_posix().encode())
        digest.update(hashlib.sha256(member.read_bytes()).digest())
    return digest.hexdigest().upper()


def _merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def _reject_secret_literals(value: Any, path: str = "config") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            sensitive = any(token in normalized for token in
                            ("password", "token", "api_key", "private_key", "secret"))
            # Numeric model sizing/budget fields contain the word ``token``
            # but never carry authentication material.
            if normalized in {"context_window_tokens", "context_safety_tokens",
                              "input_budget_tokens", "max_output_tokens",
                              "provider_context_window_tokens", "input_output_reserve_tokens", "token_estimator",
                              "daily_token_budget", "max_tokens_per_job"}:
                sensitive = False
            reference = normalized.endswith(("_env", "_ref", "_purpose"))
            if sensitive and not reference and item not in (None, ""):
                raise ValueError(f"local-only secret at {path}.{key} must be an env/ref")
            _reject_secret_literals(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_secret_literals(item, f"{path}[{index}]")


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", "utf-8")
    temporary.replace(path)


def _publish_live_base(data_dir: Path, deployment_id: str,
                       runtime: dict[str, Any], lock_sha: str,
                       active: Path, tree_sha256: str) -> dict[str, Any]:
    identity = runtime["identity"]
    runtime_payload = {
        "executable_path": runtime["path"],
        "version": identity[0],
        "architecture": identity[1],
        "executable_sha256": runtime["executable_sha256"],
    }
    runtime_fingerprint = _domain_digest(tuple(runtime_payload.values()))
    base_fingerprint = _domain_digest((runtime_fingerprint, lock_sha))
    database = data_dir / "agent-framework.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS python_base_environments("
            "deployment_id TEXT PRIMARY KEY,payload TEXT NOT NULL)")
        row = connection.execute(
            "SELECT payload FROM python_base_environments WHERE deployment_id=?",
            (deployment_id,)).fetchone()
        generation = 1
        if row:
            try:
                generation = int(json.loads(row[0]).get("generation", 0)) + 1
            except (ValueError, TypeError):
                generation = 1
        payload = {
            "deployment_id": deployment_id,
            "base_fingerprint": base_fingerprint,
            "runtime": runtime_payload,
            "base_requirements_sha256": lock_sha,
            "active_tree_sha256": tree_sha256,
            "status": "READY",
            "generation": generation,
            "environment_path": str(active),
            "detail_code": "LOCAL_INITIALIZER_READY",
            "updated_at": __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc).isoformat(),
        }
        connection.execute(
            "INSERT OR REPLACE INTO python_base_environments VALUES(?,?)",
            (deployment_id, json.dumps(payload)))
        connection.commit()
    finally:
        connection.close()
    return {"database": str(database), "deployment_id": deployment_id,
            "base_fingerprint": base_fingerprint, "generation": generation,
            "active_tree_sha256": tree_sha256}


def _paths(configuration: dict[str, Any], package_root: Path) -> tuple[Path, ...]:
    values: list[Path] = []
    deployment_root = configuration.get("deployment_root")
    if isinstance(deployment_root, str) and deployment_root:
        values.append(Path(deployment_root))
    for item in configuration.get("tool_roots") or []:
        if isinstance(item, str) and item:
            values.append(Path(item))
    return tuple(path.resolve() if path.is_absolute() else (package_root / path).resolve()
                 for path in values)


def _discover(name: str, configured: str | None, roots: tuple[Path, ...],
              relative_candidates: tuple[str, ...],
              explicit_candidates: tuple[str, ...] = ()) -> Path | None:
    candidates = []
    if configured:
        candidates.append(Path(configured))
    candidates.extend(Path(item) for item in explicit_candidates)
    for root in roots:
        candidates.extend(root / candidate for candidate in relative_candidates)
    found = shutil.which(name)
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved.is_file():
            return resolved
    return None


def _prefer_complete_napcat(candidate: Path | None, roots: tuple[Path, ...]) -> Path | None:
    """Prefer a runnable NapCat shell over a boot-only directory."""
    def complete(path: Path) -> bool:
        parent = path.parent
        return path.is_file() and (parent / "QQ.exe").is_file() and (parent / "versions").is_dir()

    if candidate is not None and complete(candidate):
        return candidate
    alternatives: list[Path] = []
    for root in roots:
        alternatives.extend(root.glob("napcat/NapCat.*.Shell/NapCatWinBootMain.exe"))
        alternatives.extend(root.glob("NapCat/NapCat.*.Shell/NapCatWinBootMain.exe"))
    complete_candidates = []
    for path in alternatives:
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if complete(resolved) and resolved not in complete_candidates:
            complete_candidates.append(resolved)
    if complete_candidates:
        return sorted(complete_candidates, key=lambda path: path.parent.name, reverse=True)[0]
    return candidate


def _napcat_web_ui_url(launcher: Path) -> str | None:
    """Discover only the non-secret loopback location; never copy WebUI tokens."""
    for path in sorted(launcher.parent.glob(
            "versions/*/resources/app/napcat/config/webui.json"), reverse=True):
        try:
            document = json.loads(path.read_text(encoding="utf-8-sig"))
            port = int(document.get("port", 0))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
        if document.get("disableWebUI") is not True and 1 <= port <= 65535:
            return f"http://127.0.0.1:{port}"
    return None


def _compatible_local_root(package_root: Path) -> Path:
    markers = (".venv", "mingw64", "umi-ocr", "mineru", "ominvioce",
               "ominivoice", "napcat")
    for candidate in (package_root, *package_root.parents):
        if sum((candidate / marker).exists() for marker in markers) >= 2:
            return candidate.resolve()
    return package_root.parent.resolve()


def _local_discovery(package_root: Path) -> dict[str, tuple[str, ...]]:
    path = package_root / "local-discovery.json"
    if not path.is_file():
        return {}
    document = json.loads(path.read_text("utf-8"))
    if document.get("schema") != "agent-framework.local-discovery/v1":
        raise ValueError("local-discovery schema differs")
    allowed = {"schema", "python", "compiler", "umiocr", "ocr", "mineru",
               "tts", "napcat", "qq", "secrets"}
    if set(document) - allowed:
        raise ValueError("local-discovery contains an unknown provider")
    result: dict[str, tuple[str, ...]] = {}
    for name, record in document.items():
        if name == "schema":
            continue
        if not isinstance(record, dict) or set(record) - {
                "mode", "candidates", "path_ref", "values"}:
            raise ValueError("local-discovery provider record differs")
        if name == "secrets":
            values = record.get("values") or {}
            if (not isinstance(values, dict)
                    or any(not isinstance(value, str)
                           or not (value.startswith("${") and value.endswith("}"))
                           for value in values.values())):
                raise ValueError("local-discovery secrets must be references")
            continue
        candidates = record.get("candidates") or []
        if not isinstance(candidates, list) or any(
                not isinstance(item, str) or not item for item in candidates):
            raise ValueError("local-discovery candidates must be path strings")
        ref = record.get("path_ref")
        if ref is not None:
            if not isinstance(ref, str) or not ref or any(
                    token in ref for token in ("/", "\\", ":", " ")):
                raise ValueError("local-discovery path_ref must name an environment variable")
            referenced = os.environ.get(ref)
            if referenced:
                candidates.insert(0, referenced)
        _reject_secret_literals(record, "local-discovery." + name)
        result[name] = tuple(candidates)
    return result


def _default_runner(argv: list[str], timeout: float = 10) -> tuple[int, str]:
    completed = subprocess.run(
        argv, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=timeout, check=False,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    return completed.returncode, completed.stdout.decode("utf-8", errors="replace")[:8192]


def _observe_executable(path: Path | None, version_args: list[str],
                        runner: Callable[[list[str], float], tuple[int, str]]) -> dict[str, Any]:
    if path is None:
        return {"ready": False, "path": None, "executable_sha256": None,
                "version": None, "reason": "not_found"}
    try:
        code, version = runner([str(path), *version_args], 10)
    except (OSError, subprocess.SubprocessError):
        code, version = -1, ""
    return {
        "ready": code == 0,
        "path": str(path),
        "executable_sha256": _sha(path),
        "version": version.strip(),
        "reason": None if code == 0 else "version_probe_failed",
    }


def _observe_discovery(path: Path | None) -> dict[str, Any]:
    """Record file identity only; never launch optional OCR/TTS/QQ providers."""
    if path is None:
        return {"ready": False, "path": None, "executable_sha256": None,
                "discovery_only": True, "reason": "not_found"}
    return {"ready": True, "path": str(path), "executable_sha256": _sha(path),
            "discovery_only": True, "reason": None}


def _apply_discovered_qq(effective: dict[str, Any], providers: dict[str, Any]) -> None:
    """Expose a discovered local NapCat safely without starting or logging it in."""
    napcat = providers.get("napcat") if isinstance(providers, dict) else None
    if not isinstance(napcat, dict) or napcat.get("ready") is not True or not napcat.get("path"):
        return
    launcher = Path(str(napcat["path"])).resolve()
    web_ui_url = _napcat_web_ui_url(launcher)
    defaults = effective.setdefault("qq_defaults", {})
    defaults.update({
        "enabled": True,
        "address": str(defaults.get("address") or "http://127.0.0.1:5700"),
        "launch_mode": "external",
        "ingress_mode": str(defaults.get("ingress_mode") or "callback"),
        # Discovery must not silently turn off an explicitly configured QQ
        # delivery path.  A fresh/local configuration still defaults to the
        # safe disabled value created by ``prepare_local_config``; an operator
        # who enabled outbound delivery keeps that choice after NapCat is
        # discovered.
        "outbound_enabled": defaults.get("outbound_enabled", False) is True,
        "max_text_part_length": int(defaults.get("max_text_part_length", 1500)),
        "request_timeout_seconds": int(defaults.get("request_timeout_seconds", 10)),
        "voice_request_timeout_seconds": int(defaults.get("voice_request_timeout_seconds", 60)),
        "login_ui_url": str(defaults.get("login_ui_url") or web_ui_url or "") or None,
    })
    effective["qq_local_login"] = {
        "enabled": True,
        "launcher_path": str(launcher),
        "executable_path": str(launcher),
        "discovery_root": str(launcher.parent.parent if launcher.parent.name.lower() == "bootmain"
                               else launcher.parent),
        "web_ui_url": web_ui_url,
    }


@dataclass(frozen=True)
class InitializationResult:
    config_path: Path
    state: dict[str, Any]
    skipped: bool


def initialize_local_environment(
    package_root: Path, data_dir: Path, release_config_path: Path, *,
    runner: Callable[[list[str], float], tuple[int, str]] = _default_runner,
) -> InitializationResult:
    package_root, data_dir = package_root.resolve(), data_dir.resolve()
    release = json.loads(release_config_path.read_text("utf-8"))
    local_path = data_dir / LOCAL_CONFIG_NAME
    local = json.loads(local_path.read_text("utf-8")) if local_path.is_file() else {}
    _reject_secret_literals(local)
    effective = _merge(release, local)
    if os.environ.get('AFV2_SPECIALIST_ONLY_PROFILE') == '1':
        effective.setdefault('tool_mounts', {}).update({'speech.tts': False, 'media.ocr': False})
    mounts = effective.get('tool_mounts') or {}
    for tool_id, names in (('speech.tts', ('tts',)), ('media.ocr', ('umiocr', 'mineru'))):
        if mounts.get(tool_id) is False:
            providers = effective.setdefault('local_initialization', {}).setdefault('providers', {})
            for name in names:
                providers[name] = {'enabled': False}
    pool_reference = release.get("model_pool")
    if pool_reference is not None:
        # The deployment pool owns model identity and sizing, including after
        # local overlays are merged. Stale local provider settings cannot win.
        from tools.model_pool import load_pool, project_config
        if not isinstance(pool_reference, dict) or not isinstance(pool_reference.get("path"), str):
            raise ValueError("model_pool.path must name the deployment model pool")
        pool_path = Path(pool_reference["path"])
        if not pool_path.is_absolute():
            pool_path = release_config_path.parent / pool_path
        pool = load_pool(pool_path)
        effective = project_config(effective, pool)
        effective["model_pool"] = {"path": str(pool_path.resolve()), "selected": pool["selected"]}
    else:
        context_override = _context_window_override()
        effective.setdefault("model", {})["context_window_tokens"] = (
            context_override if context_override is not None
            else int((effective.get("model") or {}).get("context_window_tokens", 400_000))
        )
    settings = effective.get("local_initialization") or {}
    if settings.get("enabled") is not True:
        resolved_path = release_config_path.resolve()
        if pool_reference is not None:
            resolved_path = data_dir / EFFECTIVE_CONFIG_NAME
            _atomic_json(resolved_path, effective)
        return InitializationResult(resolved_path,
                                    {"status": "DISABLED", "providers": {}}, True)

    roots = _paths(settings, package_root)
    overrides = settings.get("overrides") or {}
    explicit = {key: tuple(value) for key, value in
                (settings.get("discovery_candidates") or {}).items()
                if isinstance(value, list)}
    runtime_path = _discover(
        "python", overrides.get("python"), (*roots, package_root),
        (".venv/Scripts/python.exe", ".venv/bin/python",
         "runtime/python.exe", "runtime/python", "python.exe", "bin/python",
         "Scripts/python.exe"), explicit.get("python", ()),
    )
    runtime = _observe_executable(
        runtime_path, ["-I", "-c",
        "import json,platform;print(json.dumps([platform.python_version(),platform.machine()]))"],
        runner,
    )
    if runtime["ready"]:
        try:
            runtime["identity"] = json.loads(runtime["version"])
        except (ValueError, TypeError):
            runtime["ready"], runtime["reason"] = False, "identity_probe_invalid"

    base = settings.get("python_base") or {}
    lock_value = base.get("lock_path") or "requirements.txt"
    lock_path = Path(lock_value)
    lock_path = lock_path.resolve() if lock_path.is_absolute() else (package_root / lock_path).resolve()
    lock_sha = _sha(lock_path) if lock_path.is_file() else None
    base_mode = base.get("mode", "disabled")
    base_state = {"mode": base_mode, "lock_path": str(lock_path),
                  "lock_sha256": lock_sha, "ready": False, "path": None}
    input_fingerprint = _canonical({
        "runtime_path": runtime.get("path"),
        "runtime_sha256": runtime.get("executable_sha256"),
        "runtime_identity": runtime.get("identity"),
        "base_lock_sha256": lock_sha,
        "settings": settings,
    })
    state_path = data_dir / STATE_NAME
    prior = json.loads(state_path.read_text("utf-8")) if state_path.is_file() else {}
    prior_receipt_ref = (prior.get("base") or {}).get("receipt_ref")
    prior_receipt = None
    if isinstance(prior_receipt_ref, str):
        receipt_path = Path(prior_receipt_ref)
        if receipt_path.is_file():
            try:
                prior_receipt = json.loads(receipt_path.read_text("utf-8"))
            except (OSError, ValueError):
                prior_receipt = None
    if (prior.get("input_fingerprint") == input_fingerprint
            and prior.get("status") == "READY"
            and isinstance(prior_receipt, dict)
            and prior_receipt.get("runtime_executable_sha256") == runtime.get("executable_sha256")
            and prior_receipt.get("base_lock_sha256") == lock_sha
            and prior_receipt.get("status") == "COMPLETED"):
        prior["skipped"] = True
        _apply_discovered_qq(effective, prior.get("providers") or {})
        effective_path = data_dir / EFFECTIVE_CONFIG_NAME
        _atomic_json(effective_path, effective)
        return InitializationResult(effective_path, prior, True)
    if base_mode in {"sync", "wheelhouse"} and runtime["ready"] and lock_sha:
        wheelhouse = base.get("wheelhouse")
        wheelhouse_path = (Path(wheelhouse).resolve() if isinstance(wheelhouse, str)
                           and Path(wheelhouse).is_absolute() else
                           (package_root / wheelhouse).resolve() if isinstance(wheelhouse, str)
                           and wheelhouse else None)
        if base_mode == "wheelhouse" and (wheelhouse_path is None or not wheelhouse_path.is_dir()):
            base_state["reason"] = "wheelhouse_missing"
        else:
            runtime_fingerprint = _domain_digest((
                runtime.get("path"), runtime["identity"][0], runtime["identity"][1],
                runtime.get("executable_sha256")))
            base_fingerprint = _domain_digest((runtime_fingerprint, lock_sha))
            active = data_dir / "python-environments" / "base" / base_fingerprint
            target = active / "site-packages"
            target.mkdir(parents=True, exist_ok=True)
            argv = [str(runtime_path), "-m", "pip", "install", "--upgrade",
                    "--target", str(target), "-r", str(lock_path)]
            if wheelhouse_path is not None:
                argv[5:5] = ["--no-index", "--find-links", str(wheelhouse_path)]
            code, output = runner(argv, 300)
            receipt = {
                "schema": "agent-framework-v2-python-base-install-receipt/v1",
                "status": "COMPLETED" if code == 0 else "FAILED",
                "runtime_path": str(runtime_path),
                "runtime_executable_sha256": runtime.get("executable_sha256"),
                "runtime_identity": runtime.get("identity"),
                "base_lock_path": str(lock_path),
                "base_lock_sha256": lock_sha,
                "base_fingerprint": base_fingerprint,
                "target_path": str(target),
                "argv_sha256": _canonical(argv),
                "installer_output_sha256": _canonical(output),
                "exit_code": code,
                "network_policy": "OFFLINE_WHEELHOUSE" if wheelhouse_path is not None
                                  else "CONFIGURED_PIP_INDEX",
            }
            tree_sha256 = _tree_hash(active)
            live_state = (_publish_live_base(
                data_dir, str(effective.get("deployment_id", "local-standard")),
                runtime, lock_sha, active, tree_sha256) if code == 0 else None)
            receipt["live_base_state"] = live_state
            receipt_path = data_dir / "python-initialization-receipts" / (
                base_fingerprint + ".json")
            _atomic_json(receipt_path, receipt)
            base_state.update(ready=code == 0, path=str(active),
                              reason=None if code == 0 else "offline_install_failed",
                              installer_output_sha256=_canonical(output),
                              receipt_ref=str(receipt_path),
                              receipt_sha256=_sha(receipt_path))
    elif base_mode == "disabled":
        # The packaged runtime is already authoritative; no secondary package
        # environment was requested, so this optional phase is satisfied.
        base_state.update(ready=runtime["ready"], reason=None if runtime["ready"] else "runtime_not_ready")
    elif base_mode == "existing-runtime":
        base_state["reason"] = "existing_runtime_has_no_lock_install_receipt"

    provider_config = settings.get("providers") or {}
    discoveries: dict[str, Any] = {}
    definitions = {
        "umiocr": ("Umi-OCR.exe", (
            "umi-ocr/Umi-OCR_Paddle_v2.1.5/Umi-OCR.exe",
            "umi-ocr/Umi-OCR.exe", "umi-ocr/UmiOCR.exe",
            "Umi-OCR.exe", "UmiOCR/Umi-OCR.exe")),
        "mineru": ("mineru", (
            "mineru/py310/Scripts/mineru.exe", "mineru/mineru.exe",
            "mineru/bin/mineru.exe", "mineru/bin/mineru", "mineru.exe",
            "bin/mineru.exe", "bin/mineru")),
        "napcat": ("NapCatWinBootMain.exe", (
            "napcat/bootmain/NapCatWinBootMain.exe",
            "napcat/NapCatWinBootMain.exe", "napcat/napcat.exe",
            "NapCat/NapCatWinBootMain.exe", "NapCatWinBootMain.exe")),
    }
    for provider, (command, relative) in definitions.items():
        configured = provider_config.get(provider) or {}
        if configured.get("enabled") is not True:
            discoveries[provider] = {"enabled": False, "ready": False, "path": None}
            continue
        alias = "ocr" if provider == "umiocr" else "qq" if provider == "napcat" else provider
        path = _discover(command, overrides.get(provider), roots, relative,
                         explicit.get(provider, explicit.get(alias, ())))
        if provider == "napcat":
            path = _prefer_complete_napcat(path, roots)
        discoveries[provider] = {"enabled": True, **_observe_discovery(path)}

    tts_config = provider_config.get("tts") or {}
    if tts_config.get("enabled") is True:
        entrypoint = _discover(
            "tts_headless.py", overrides.get("tts"), roots,
            ("ominvioce/tts_headless.py", "ominivoice/tts_headless.py",
             "tts_headless.py"), explicit.get("tts", ()))
        project = entrypoint.parent if entrypoint else None
        interpreter = (_discover(
            "python", overrides.get("tts_python"),
            ((project,) if project else ()) + roots,
            ("python/python.exe", "python/bin/python", ".venv/Scripts/python.exe",
             ".venv/bin/python")) if project else None)
        discoveries["tts"] = {
            "enabled": True, "ready": bool(entrypoint and interpreter),
            "provider_type": "python_cli_project",
            "entrypoint": str(entrypoint) if entrypoint else None,
            "entrypoint_sha256": _sha(entrypoint) if entrypoint else None,
            "interpreter": str(interpreter) if interpreter else None,
            "interpreter_sha256": _sha(interpreter) if interpreter else None,
            "discovery_only": True,
            "reason": None if entrypoint and interpreter
                      else "python_cli_project_not_found",
            "endpoint": {
                "kind": "tts", "address": "loopback://omnivoice",
                "launch_mode": "external",
                "status": "REGISTERED" if entrypoint and interpreter else "NOT_READY",
                "probe": {"reachable": bool(entrypoint and interpreter),
                          "state": "online" if entrypoint and interpreter else "offline"},
                "configuration": {
                    "provider": "local_omnivoice",
                    "interpreter": str(interpreter) if interpreter else "",
                    "entrypoint": str(entrypoint) if entrypoint else "",
                    "timeout_seconds": int(tts_config.get("timeout_seconds", 900)),
                    "max_transcript_characters": int(
                        tts_config.get("max_transcript_characters", 8000)),
                    "dependency_probe_timeout_seconds": int(
                        tts_config.get("dependency_probe_timeout_seconds", 30)),
                    "design_instruct": str(tts_config.get("design_instruct")
                                           or "female, young adult, moderate pitch"),
                    "voice_profiles": tts_config.get("voice_profiles") or {},
                },
            },
        }
    else:
        discoveries["tts"] = {"enabled": False, "ready": False, "path": None}

    compiler = provider_config.get("compiler") or {}
    if compiler.get("enabled") is True:
        compiler_candidates = explicit.get("compiler", ())
        gcc = _discover("gcc", overrides.get("gcc"), roots,
                        ("mingw64/bin/gcc.exe", "mingw64/bin/gcc",
                         "bin/gcc.exe", "bin/gcc", "gcc.exe"),
                        tuple(item for item in compiler_candidates
                              if Path(item).name.lower() in {"gcc", "gcc.exe"}))
        gpp = _discover("g++", overrides.get("gpp"), roots,
                        ("mingw64/bin/g++.exe", "mingw64/bin/g++",
                         "bin/g++.exe", "bin/g++", "g++.exe"),
                        tuple(item for item in compiler_candidates
                              if Path(item).name.lower() in {"g++", "g++.exe"}))
        c_observation = _observe_executable(gcc, ["--version"], runner)
        cpp_observation = _observe_executable(gpp, ["--version"], runner)
        ready = c_observation["ready"] and cpp_observation["ready"]
        discoveries["compiler"] = {
            "enabled": True, "ready": ready, "c": c_observation, "cpp": cpp_observation,
            "endpoint": {
                "kind": "compiler", "address": "loopback://mingw",
                "launch_mode": "external", "status": "REGISTERED" if ready else "NOT_READY",
                "probe": {"reachable": ready, "state": "online" if ready else "offline"},
                "configuration": {
                    "provider": "local_mingw",
                    "c_compiler_path": str(gcc) if gcc else "",
                    "cpp_compiler_path": str(gpp) if gpp else "",
                },
            },
        }
    else:
        discoveries["compiler"] = {"enabled": False, "ready": False, "path": None}

    material = {
        "runtime": runtime, "base": base_state, "providers": discoveries,
        "settings": settings,
    }
    fingerprint = _canonical(material)
    state = {
        "schema": "agent-framework-v2-local-initialization/v1",
        "status": "READY" if runtime["ready"] and base_state["ready"] else "NOT_READY",
        "fingerprint": fingerprint,
        "input_fingerprint": input_fingerprint,
        "runtime": runtime,
        "base": base_state,
        "providers": discoveries,
        "skipped": False,
    }
    _apply_discovered_qq(effective, discoveries)
    _atomic_json(state_path, state)
    effective_path = data_dir / EFFECTIVE_CONFIG_NAME
    _atomic_json(effective_path, effective)
    return InitializationResult(effective_path, state, False)


def prepare_local_config(package_root: Path, data_dir: Path) -> Path:
    package_root, data_dir = package_root.resolve(), data_dir.resolve()
    parent = package_root.parent
    local_root = _compatible_local_root(package_root)
    discovery = _local_discovery(package_root)
    tool_roots = [item for item in os.environ.get("AFV2_LOCAL_TOOL_ROOTS", "").split(os.pathsep)
                  if item]
    if not tool_roots:
        tool_roots = [str(local_root), str(local_root / "tools"),
                      str(parent / "tools"), str(parent)]
    overrides = {
        key: os.environ.get(env_name, "")
        for key, env_name in {
            "python": "AFV2_LOCAL_PYTHON",
            "gcc": "AFV2_LOCAL_GCC",
            "gpp": "AFV2_LOCAL_GPP",
            "umiocr": "AFV2_LOCAL_UMIOCR",
            "mineru": "AFV2_LOCAL_MINERU",
            "tts": "AFV2_LOCAL_TTS",
            "napcat": "AFV2_LOCAL_NAPCAT",
        }.items()
    }
    optional_providers_enabled = os.environ.get("AFV2_DISABLE_OPTIONAL_PROVIDERS") not in {
        "1", "true", "TRUE", "yes", "YES"}
    local = {
        "model": {
            "mode": "external" if os.environ.get("AFV2_MODEL_API_KEY") else "disabled",
            "base_url": os.environ.get("AFV2_MODEL_BASE_URL", "https://api.deepseek.com")
                        if os.environ.get("AFV2_MODEL_API_KEY") else "",
            "model": os.environ.get("AFV2_MODEL_NAME", "")
                     if os.environ.get("AFV2_MODEL_API_KEY") else "",
            "api_key_env": "AFV2_MODEL_API_KEY",
            "context_window_tokens": _context_window_override() or 400_000,
        },
        "persona_corpora": {
            "allowed_roots": [str(Path(item).resolve()) for item in
                              os.environ.get("AFV2_CORPUS_ALLOWED_ROOTS", "").split(os.pathsep) if item],
            "policy": "read-only L2-first; L3-on-demand; L1-forbidden",
        },
        "image_understanding": _image_understanding_overrides(),
        "background_media_understanding": _background_media_overrides(),
        "local_initialization": {
            "enabled": True,
            "deployment_root": str(local_root),
            "tool_roots": tool_roots,
            "overrides": overrides,
            "discovery_candidates": {key: list(value)
                                      for key, value in discovery.items()},
            "python_base": {
                "mode": "wheelhouse" if os.environ.get("AFV2_LOCAL_WHEELHOUSE") else "sync",
                "lock_path": "requirements.txt",
                "wheelhouse": os.environ.get("AFV2_LOCAL_WHEELHOUSE", ""),
            },
            "providers": {
                "compiler": {"enabled": True},
                "umiocr": {"enabled": optional_providers_enabled},
                "mineru": {"enabled": optional_providers_enabled},
                "tts": {"enabled": optional_providers_enabled},
                "napcat": {"enabled": optional_providers_enabled,
                           "secret_ref_env": "AFV2_NAPCAT_SECRET_REF"},
            },
        },
        "qq_defaults": {"enabled": optional_providers_enabled,
                        "outbound_enabled": False,
                        "voice_request_timeout_seconds": 60},
        "qq_local_login": {"enabled": False},
    }
    _reject_secret_literals(local)
    path = data_dir / LOCAL_CONFIG_NAME
    _atomic_json(path, local)
    return path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "initialize"))
    parser.add_argument("--package-root", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        path = prepare_local_config(args.package_root, args.data_dir)
        print(json.dumps({"prepared": True, "local_config": str(path)}))
        return 0
    config = args.config or args.package_root / "config.example.json"
    result = initialize_local_environment(args.package_root, args.data_dir, config)
    print(json.dumps({"status": result.state["status"], "skipped": result.skipped,
                      "effective_config": str(result.config_path)}, sort_keys=True))
    return 0 if result.state["status"] in {"READY", "DISABLED"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
