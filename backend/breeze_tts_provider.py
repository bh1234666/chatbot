"""Breeze-specific validation over the common offline WAV subprocess transport."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import subprocess
from typing import Any

from .local_tts_provider import LocalOmniVoiceTTSProvider, LocalTTSProviderError


class LocalBreezeTTSProvider(LocalOmniVoiceTTSProvider):
    provider_id = 'local_breeze'
    engine = 'breeze_tts_2'
    model = 'MediaTek-Research/Breeze-TTS-2'
    capabilities = {
        'languages': ['zh', 'en'], 'output_formats': ['wav'], 'sample_rate': 24000,
        'voice_design': True, 'voice_clone': True, 'voice_direction': True,
        'reference_transcript_required': True, 'natural_language_prosody': True,
        'events': ['[笑]', '[咳嗽]', '[清嗓子]', '[叹气]', '(laugh)', '(cough)', '(clears throat)', '(sigh)'],
        'streaming_transport': False,
    }

    @staticmethod
    def supports(endpoint, configuration):
        return str(endpoint['address']) == 'loopback://breeze' or configuration.get('provider') == 'local_breeze'

    @staticmethod
    def _environment(configuration):
        environment = {**LocalOmniVoiceTTSProvider._environment(configuration),
                       'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1', 'PYTHONUTF8': '1'}
        # Torch cache initialization calls getpass.getuser(), but the supervisor
        # strips account environment variables. Recover only this process identity.
        if os.name == 'nt' and not any(environment.get(key) for key in ('LOGNAME', 'USER', 'LNAME', 'USERNAME')):
            environment['USERNAME'] = os.getlogin()
        return environment

    @classmethod
    def readiness(cls, configuration):
        paths = {name: Path(str(configuration.get(name) or '')) for name in
                 ('interpreter', 'entrypoint', 'model_dir', 'vendor_root')}
        files = [paths['interpreter'], paths['entrypoint'], paths['model_dir']/'config.json',
                 paths['model_dir']/'audio_tokenizer/config.json', paths['vendor_root']/'breeze_infer/runtime.py']
        weights = list(paths['model_dir'].glob('*.safetensors'))
        codec_weights = list((paths['model_dir']/'audio_tokenizer').glob('*.safetensors'))
        present = all(path.is_file() for path in files) and bool(weights) and bool(codec_weights)
        key = ('breeze', *((str(p), p.stat().st_mtime_ns if p.is_file() else None) for p in files + weights + codec_weights))
        with cls._readiness_lock:
            cached = cls._readiness_cache.get(key)
        if cached and not configuration.get('force_readiness_refresh') and (
                cached['ready'] or cls._readiness_clock()-cached['_cached_at_monotonic'] < 5):
            return {k: v for k, v in cached.items() if k != '_cached_at_monotonic'}
        ready, reason = False, 'LOCAL_TTS_FILES_MISSING'
        if present:
            try:
                process = subprocess.run([str(paths['interpreter']), str(paths['entrypoint']), '--probe'],
                    input=json.dumps({'vendor_root': str(paths['vendor_root'])}),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
                    timeout=60, env={**cls._environment(configuration), 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'},
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0, check=False)
                ready = process.returncode == 0 and json.loads(process.stdout.strip().splitlines()[-1]).get('ok') is True
            except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
                ready = False
            reason = None if ready else 'LOCAL_TTS_DEPENDENCY_PROBE_FAILED'
        result = {'ready': ready, 'provider': cls.provider_id, 'model': cls.model,
            'interpreter_present': paths['interpreter'].is_file(), 'entrypoint_present': paths['entrypoint'].is_file(),
            'offline_model_snapshot_present': present, 'dependencies_ready': ready,
            'network_required': False, 'speech_transcription_supported': False,
            'features': cls.capabilities, 'reason': reason}
        with cls._readiness_lock:
            cls._readiness_cache[key] = {**result, '_cached_at_monotonic': cls._readiness_clock()}
        return result

    @classmethod
    def _design_instruct(cls, value: Any):
        if value in (None, ''):
            return None
        if not isinstance(value, str) or len(value) > 4000:
            raise LocalTTSProviderError('Breeze instruction must be text up to 4000 characters')
        return value.strip() or None

    @staticmethod
    def _extra_request(payload, configuration):
        return {'model_dir': str(configuration['model_dir']), 'vendor_root': str(configuration['vendor_root']),
                'cfg_scale': (payload.get('prosody') or {}).get('cfg_scale')}

    @classmethod
    def _run_request(cls, request, configuration, interpreter, entrypoint, timeout):
        if not configuration.get('resident', True):
            return super()._run_request(request, configuration, interpreter, entrypoint, timeout)
        from .resident_tts import resident_tts, WorkerLost
        try:
            result = resident_tts.perform(configuration, cls._environment(configuration),
                                          'synthesize', request=request)
        except (WorkerLost, OSError) as exc:
            raise LocalTTSProviderError(str(exc)) from exc
        if result.get('ok') is not True:
            raise LocalTTSProviderError(f"TTS worker failed: {result.get('error')}")
        return result

    @classmethod
    def _synthesize(cls, payload, configuration):
        prosody = dict(payload.get('prosody') or {})
        if set(prosody) - {'instruction', 'cfg_scale', 'seed'}:
            raise LocalTTSProviderError('Breeze accepts prosody.instruction, cfg_scale and seed; describe pace/emotion in instruction, not numeric speed/duration')
        if payload.get('language') and str(payload['language']).lower() not in {'zh', 'en', 'zh-cn', 'zh-tw', 'chinese', 'english', 'auto'}:
            raise LocalTTSProviderError('Breeze TTS 2 supports Chinese and English')
        cfg = prosody.get('cfg_scale')
        if cfg is not None and (type(cfg) not in {int, float} or not math.isfinite(cfg) or not 0 < cfg <= 10):
            raise LocalTTSProviderError('Breeze cfg_scale must be in (0, 10]')
        ref = str(payload.get('voice_profile_ref') or 'default')
        profiles = dict(configuration.get('voice_profiles') or {})
        if ref not in profiles and ref not in {'default', 'voice:default'} and not ref.startswith('default-'):
            raise LocalTTSProviderError('TTS voice profile is not configured')
        profile = dict(profiles.get(ref) or {})
        ref_audio, ref_text = profile.get('ref_audio'), profile.get('ref_text')
        if bool(ref_audio) != bool(ref_text):
            raise LocalTTSProviderError('Breeze cloning requires a reference audio Artifact and its exact reference_transcript')
        direction = cls._design_instruct(prosody.get('instruction'))
        base = cls._design_instruct(profile.get('instruct') or (None if ref_audio else configuration.get('design_instruct')))
        profile['instruct'] = '\n'.join(item for item in (base, direction) if item) or None
        if not ref_audio and not profile['instruct']:
            profile['instruct'] = '自然清晰的声音。'
        if ref_audio and not profile['instruct'] and cfg not in (None, 1):
            raise LocalTTSProviderError('Pure voice cloning requires cfg_scale=1')
        if 'seed' in prosody:
            profile['seed'] = prosody['seed']
        profiles[ref] = profile
        return super()._synthesize(payload, {**configuration, 'design_instruct': None, 'voice_profiles': profiles})
