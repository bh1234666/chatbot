from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any

from .media_preparation_io import current_media_io


class LocalUmiOCRProviderError(RuntimeError):
    pass


def _run_preparation_process(argv, *, timeout, stop_event, **kwargs):
    """Drain only this invocation's process tree, including inherited pipes."""
    if stop_event.is_set():
        raise LocalUmiOCRProviderError("OCR preparation canceled")
    job = process = None
    try:
        if os.name == "nt":
            # Assign while suspended so the adapter cannot start a child before
            # it belongs to the existing Windows Job implementation. No new
            # resource limits or changes to a long-lived OCR service.
            from .execution import WindowsJob
            job = WindowsJob({})
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x4
        else:
            kwargs["start_new_session"] = True
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
        if job is not None:
            import ctypes
            from ctypes import wintypes
            job.assign(process)
            resume = ctypes.WinDLL("ntdll").NtResumeProcess
            resume.argtypes, resume.restype = [wintypes.HANDLE], ctypes.c_long
            if resume(wintypes.HANDLE(process._handle)) != 0:
                raise LocalUmiOCRProviderError("OCR process could not resume")
        deadline = time.monotonic() + timeout
        while True:
            if stop_event.is_set():
                raise LocalUmiOCRProviderError("OCR preparation canceled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            try:
                stdout, stderr = process.communicate(timeout=min(.1, remaining))
                return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                pass
    finally:
        try:
            if process is not None:
                if job is not None:
                    job.terminate()
                else:
                    import signal
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        finally:
            try:
                if process is not None:
                    if process.poll() is None:
                        process.kill()
                    # communicate joins Python's pipe readers too. Killing the
                    # owned tree above closes all inherited writer handles.
                    process.communicate()
                if job is not None:
                    while job.usage()["active_processes"]:
                        time.sleep(.01)
            finally:
                if job is not None:
                    job.close()


class LocalUmiOCRProvider:
    @staticmethod
    def supports(endpoint: Any, configuration: dict[str, Any]) -> bool:
        return (str(endpoint["address"]) == "loopback://umiocr"
                or configuration.get("provider") == "local_umiocr")

    @staticmethod
    def recognize(payload: dict[str, Any], configuration: dict[str, Any]) -> dict[str, Any]:
        source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
        encoded = source.get("content_base64")
        if not isinstance(encoded, str):
            raise LocalUmiOCRProviderError("OCR source content is missing")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise LocalUmiOCRProviderError("OCR source content is invalid") from exc
        if not content or len(content) > 64 * 1024 * 1024:
            raise LocalUmiOCRProviderError("OCR source size is outside bounds")
        runtime = Path(str(configuration.get("runtime_path") or "")).resolve(strict=True)
        script = Path(str(configuration.get("script_path") or "")).resolve(strict=True)
        if not runtime.is_file() or not script.is_file():
            raise LocalUmiOCRProviderError("OCR runtime or adapter script is unavailable")
        media_type = str(source.get("media_type") or "application/octet-stream")
        # Keep the real image suffix.  In particular, QQ frequently labels
        # animated stickers as image/gif (even when the display name ends in
        # .jpg).  Passing those bytes through as ``.bin`` made the bundled
        # Umi adapter take its generic decoder path and intermittently fail.
        suffix = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
                  "image/gif": ".gif", "image/bmp": ".bmp", "image/tiff": ".tiff"}.get(media_type, ".bin")
        timeout = max(5.0, min(float(configuration.get("timeout_seconds", 180)), 600.0))
        # Managed deployments can omit PATH. PySide2 requires the key even
        # though the interpreter and adapter are invoked by absolute paths.
        environment = dict(os.environ)
        environment["PATH"] = environment.get("PATH") or os.defpath
        environment["PYTHONIOENCODING"] = "utf-8"
        with tempfile.TemporaryDirectory(prefix="afv2-ocr-") as temporary:
            source_path = Path(temporary) / ("source" + suffix)
            source_path.write_bytes(content)
            argv = [str(runtime), str(script), str(source_path)]
            options = dict(encoding="utf-8", errors="replace", env=environment,
                creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
            owner = current_media_io()
            if owner is None:
                completed = subprocess.run(argv, capture_output=True, timeout=timeout,
                                           check=False, **options)
            else:
                completed = _run_preparation_process(argv, timeout=timeout,
                    stop_event=owner["stop_event"], **options)
        first = (completed.stdout or "").strip().splitlines()
        if completed.returncode != 0 or not first:
            raise LocalUmiOCRProviderError(
                f"OCR process failed ({completed.returncode}): {(completed.stderr or '')[-300:]}")
        try:
            result = json.loads(first[0])
        except json.JSONDecodeError as exc:
            raise LocalUmiOCRProviderError("OCR adapter returned invalid JSON") from exc
        text = result.get("text") if isinstance(result, dict) else None
        # An image with no readable text is a valid OCR outcome, not a broken
        # service.  Preserve it as an empty result so callers can fall back to
        # vision/normal image handling instead of entering recovery loops.
        if result.get("ok") is not True or not isinstance(text, str):
            raise LocalUmiOCRProviderError(str(result.get("error") or "OCR returned no text"))
        score = result.get("score")
        quality = float(score) if isinstance(score, (int, float)) else 1.0
        return {"text": text, "quality": max(0.0, min(quality, 1.0)),
                "engine": "umiocr", "usage": {"input_bytes": len(content)}}


__all__ = ["LocalUmiOCRProvider", "LocalUmiOCRProviderError"]
