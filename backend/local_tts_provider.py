from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from typing import Any
import wave


class LocalTTSProviderError(RuntimeError):
    pass


class LocalOmniVoiceTTSProvider:
    """Bounded adapter for the deployment-local OmniVoice JSON-stdin CLI."""

    _readiness_lock = threading.Lock()
    _readiness_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
    _readiness_clock = staticmethod(time.monotonic)
    _synthesis_lock = threading.Lock()
    provider_id = 'local_omnivoice'
    engine = 'omnivoice'
    model = 'k2-fsa/OmniVoice'
    _ENGLISH_DESIGN_ITEMS = frozenset({
        "american accent", "australian accent", "british accent", "canadian accent",
        "child", "chinese accent", "elderly", "female", "high pitch", "indian accent",
        "japanese accent", "korean accent", "low pitch", "male", "middle-aged",
        "moderate pitch", "portuguese accent", "russian accent", "teenager",
        "very high pitch", "very low pitch", "whisper", "young adult",
    })

    @staticmethod
    def supports(endpoint: Any, configuration: dict[str, Any]) -> bool:
        return (str(endpoint["address"]) == "loopback://omnivoice"
                or configuration.get("provider") == "local_omnivoice")

    @staticmethod
    def _environment(configuration: dict[str, Any]) -> dict[str, str]:
        # Supervisor environments may deliberately omit PATH. The local audio
        # adapter must still locate its own bundled codec, including at import.
        environment = dict(os.environ)
        interpreter = Path(str(configuration.get("interpreter") or "")).resolve()
        entrypoint = Path(str(configuration.get("entrypoint") or "")).resolve()
        candidates = (interpreter.parent / "ffmpeg" / "bin",
                      entrypoint.parent / "python" / "ffmpeg" / "bin")
        paths = list(dict.fromkeys(str(path) for path in candidates if path.is_dir()))
        paths.append(environment.get("PATH") or os.defpath)
        environment.update(PATH=os.pathsep.join(paths), PYTHONIOENCODING="utf-8")
        return environment

    @classmethod
    def readiness(cls, configuration: dict[str, Any]) -> dict[str, Any]:
        interpreter = Path(str(configuration.get("interpreter") or ""))
        entrypoint = Path(str(configuration.get("entrypoint") or ""))
        snapshot_root = Path(str(configuration.get("model_snapshot_root") or (
            entrypoint.parent / "_cache" / "huggingface" / "hub" /
            "models--k2-fsa--OmniVoice" / "snapshots")))
        snapshots = tuple(sorted(item.name for item in snapshot_root.iterdir() if item.is_dir())) \
            if snapshot_root.is_dir() else ()
        files_present = interpreter.is_file() and entrypoint.is_file()
        cache_key = (
            str(interpreter), interpreter.stat().st_mtime_ns if interpreter.is_file() else None,
            str(entrypoint), entrypoint.stat().st_mtime_ns if entrypoint.is_file() else None,
            str(snapshot_root), snapshots,
        )
        dependency_ready = False
        reason = None
        negative_ttl = max(0.0, min(float(configuration.get(
            "readiness_negative_cache_ttl_seconds", 5.0)), 300.0))
        force_refresh = configuration.get("force_readiness_refresh") is True
        if not files_present:
            reason = "LOCAL_TTS_FILES_MISSING"
        elif not snapshots:
            reason = "LOCAL_TTS_MODEL_SNAPSHOT_MISSING"
        else:
            with cls._readiness_lock:
                cached = cls._readiness_cache.get(cache_key)
            if cached is not None:
                public_cached = {key: value for key, value in cached.items()
                                 if key != "_cached_at_monotonic"}
                cached_age = max(0.0, cls._readiness_clock()
                                 - float(cached.get("_cached_at_monotonic", 0.0)))
                if (not force_refresh and (public_cached.get("ready") is True
                                           or cached_age < negative_ttl)):
                    return public_cached
            probe = (
                "import os,sys;root=sys.argv[1];os.chdir(root);sys.path.insert(0,root);"
                "import torch,torchaudio,omnivoice;print('LOCAL_TTS_DEPENDENCIES_READY')"
            )
            try:
                completed = subprocess.run(
                    [str(interpreter), "-c", probe, str(entrypoint.parent)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=max(5.0, min(float(configuration.get(
                        "dependency_probe_timeout_seconds", 30)), 120.0)),
                    encoding="utf-8", errors="replace",
                    env={**cls._environment(configuration),
                         "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
                    creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
                    check=False,
                )
                dependency_ready = (completed.returncode == 0
                                    and "LOCAL_TTS_DEPENDENCIES_READY" in completed.stdout)
                if not dependency_ready:
                    reason = "LOCAL_TTS_DEPENDENCY_PROBE_FAILED"
            except (OSError, subprocess.TimeoutExpired, ValueError):
                reason = "LOCAL_TTS_DEPENDENCY_PROBE_FAILED"
        result = {
            "ready": files_present and bool(snapshots) and dependency_ready,
            "interpreter_present": interpreter.is_file(),
            "entrypoint_present": entrypoint.is_file(),
            "offline_model_snapshot_present": bool(snapshots),
            "dependencies_ready": dependency_ready,
            "network_required": False,
            "speech_transcription_supported": False,
            "reason": reason,
        }
        if files_present and snapshots:
            with cls._readiness_lock:
                cls._readiness_cache[cache_key] = {
                    **result, "_cached_at_monotonic": cls._readiness_clock()}
        return result

    @classmethod
    def _design_instruct(cls, value: Any) -> str | None:
        if value in (None, ""):
            return None
        if not isinstance(value, str):
            raise LocalTTSProviderError("TTS voice design instruction is invalid")
        items = tuple(item.strip().lower() for item in value.split(",") if item.strip())
        if not items or any(item not in cls._ENGLISH_DESIGN_ITEMS for item in items):
            raise LocalTTSProviderError("TTS voice design instruction is not supported")
        return ", ".join(dict.fromkeys(items))

    @classmethod
    def synthesize(cls, payload: dict[str, Any], configuration: dict[str, Any]) -> dict[str, Any]:
        # Both explicit tools and automatic replies share this GPU admission.
        with cls._synthesis_lock:
            return cls._synthesize(payload, configuration)

    @staticmethod
    def _extra_request(payload: dict[str, Any], configuration: dict[str, Any]) -> dict[str, Any]:
        return {}

    @classmethod
    def _run_request(cls, request, configuration, interpreter, entrypoint, timeout):
        if cls.provider_id == 'local_omnivoice':
            from .resident_tts import resident_tts
            resident_tts.park()
        try:
            completed = subprocess.run(
                [str(interpreter), str(entrypoint), '--json-stdin'],
                input=json.dumps(request, ensure_ascii=False), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                encoding='utf-8', errors='replace', env=cls._environment(configuration),
                creationflags=(subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0), check=False)
        except subprocess.TimeoutExpired as exc:
            raise LocalTTSProviderError('TTS process timed out') from exc
        result = None
        for line in reversed((completed.stdout or '').strip().splitlines()):
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict):
                result = candidate
                break
        if completed.returncode != 0 or not isinstance(result, dict) or result.get('ok') is not True:
            detail = ((result or {}).get('error') or (completed.stderr or '')[-500:]
                      or f'process exited {completed.returncode}')
            raise LocalTTSProviderError(f'TTS process failed: {detail}')
        return result

    @classmethod
    def _synthesize(cls, payload: dict[str, Any], configuration: dict[str, Any]) -> dict[str, Any]:
        transcript = payload.get("transcript")
        maximum = max(1, min(int(configuration.get("max_transcript_characters", 8000)), 50000))
        if not isinstance(transcript, str) or not transcript.strip():
            raise LocalTTSProviderError("TTS transcript is missing")
        if len(transcript) > maximum:
            raise LocalTTSProviderError("TTS transcript exceeds one synthesis request; split the script into segments")
        if str(payload.get("format") or "wav").lower() != "wav":
            raise LocalTTSProviderError(f"local {cls.engine} supports only WAV output")

        interpreter = Path(str(configuration.get("interpreter") or "")).resolve(strict=True)
        entrypoint = Path(str(configuration.get("entrypoint") or "")).resolve(strict=True)
        if not interpreter.is_file() or not entrypoint.is_file():
            raise LocalTTSProviderError("TTS interpreter or adapter script is unavailable")

        profile_ref = str(payload.get("voice_profile_ref") or "default")
        profiles = configuration.get("voice_profiles") or {}
        profile = profiles.get(profile_ref) if isinstance(profiles, dict) else None
        default_alias = profile_ref in {"default", "voice:default"} or profile_ref.startswith("default-")
        if profile is None and not default_alias:
            raise LocalTTSProviderError("TTS voice profile is not configured")
        profile = profile if isinstance(profile, dict) else {}
        prosody = payload.get("prosody") if isinstance(payload.get("prosody"), dict) else {}
        instruct = cls._design_instruct(
            profile.get("instruct") or configuration.get("design_instruct"))
        ref_audio = profile.get("ref_audio") or None
        if instruct is None and ref_audio is None:
            raise LocalTTSProviderError("TTS voice profile has no local voice design or clone reference")
        seed = profile.get("seed")
        if seed is not None and (type(seed) is not int or not 0 <= seed <= 0xFFFFFFFF):
            raise LocalTTSProviderError("TTS voice seed is outside bounds")
        request: dict[str, Any] = {
            "text": transcript,
            "language": payload.get("language") or None,
            "instruct": instruct,
            "ref_audio": ref_audio,
            "ref_text": profile.get("ref_text") or None,
            "seed": seed,
            "voice_identity": profile.get("voice_identity"),
            "voice_version": profile.get("voice_version"),
        }
        request.update(cls._extra_request(payload, configuration))
        if "speed" in prosody:
            speed = float(prosody["speed"])
            if not 0.25 <= speed <= 4.0:
                raise LocalTTSProviderError("TTS speed is outside bounds")
            request["speed"] = speed
        if "duration" in prosody:
            duration = float(prosody["duration"])
            if not 0.1 <= duration <= 3600.0:
                raise LocalTTSProviderError("TTS duration is outside bounds")
            request["duration"] = duration

        timeout = max(30.0, min(float(configuration.get("timeout_seconds", 900)), 3600.0))
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="afv2-tts-") as temporary:
            output = Path(temporary) / "speech.wav"
            request["output"] = str(output)
            result = cls._run_request(request, configuration, interpreter, entrypoint, timeout)
            paths = result.get("paths")
            generated = Path(str(paths[0])).resolve() if isinstance(paths, list) and paths else output.resolve()
            if generated != output.resolve() or not generated.is_file():
                raise LocalTTSProviderError("TTS adapter returned an unexpected output path")
            audio = generated.read_bytes()
            if len(audio) > int(configuration.get("max_output_bytes", 128 * 1024 * 1024)):
                raise LocalTTSProviderError("TTS output budget exceeded")
            try:
                with wave.open(str(generated), "rb") as stream:
                    frames, rate = stream.getnframes(), stream.getframerate()
                    duration_seconds = frames / rate if rate else 0.0
            except (OSError, wave.Error) as exc:
                raise LocalTTSProviderError("TTS output is not a valid WAV file") from exc
        if not audio or duration_seconds <= 0:
            raise LocalTTSProviderError("TTS output is empty")
        return {
            "audio_base64": base64.b64encode(audio).decode("ascii"),
            "codec": "wav",
            "duration_seconds": round(duration_seconds, 3),
            "engine": cls.engine,
            "model": cls.model,
            "latency_ms": int((time.monotonic() - started) * 1000),
            **({'runtime': result['runtime']} if isinstance(result.get('runtime'), dict) else {}),
            "usage": {"input_characters": len(transcript), "output_bytes": len(audio)},
        }


def select_local_tts_provider(endpoint: Any, configuration: dict[str, Any]):
    from .breeze_tts_provider import LocalBreezeTTSProvider
    for provider in (LocalBreezeTTSProvider, LocalOmniVoiceTTSProvider):
        if provider.supports(endpoint, configuration):
            return provider
    return None


__all__ = ["LocalOmniVoiceTTSProvider", "LocalTTSProviderError", "select_local_tts_provider"]
