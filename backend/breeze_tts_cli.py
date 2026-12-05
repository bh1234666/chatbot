"""Offline Breeze TTS 2 JSON-stdin adapter, run by its bundled interpreter."""
from __future__ import annotations

import contextlib
import json
import math
from pathlib import Path
import re
import sys
import time


def text_chunks(text: str, maximum: int = 160) -> list[str]:
    # Keep punctuation and event tags intact; never silently cut a long script.
    units = re.findall(r'\[[^\]\n]*\]|\([^\)\n]*\)|.', text, re.DOTALL)
    chunks, current = [], ''
    for unit in units:
        if len(current) + len(unit) > maximum and current:
            chunks.append(current)
            current = ''
        current += unit
        if len(current) >= maximum // 2 and unit in '。！？.!?\n':
            chunks.append(current)
            current = ''
    if current:
        chunks.append(current)
    return [chunk for chunk in chunks if chunk.strip()]


def synthesize(request: dict, session=None) -> dict:
    import numpy as np
    import soundfile as sf
    from breeze_infer.runtime import load_runtime, resolve_device, set_all_seeds, update_generation_config_for_breeze
    from breeze_infer.templates import get_template, prepare_inputs, select_template_name
    from models.fast_streaming import FastBreezeStreamingRuntime, FastStreamingConfig

    text = request.get('text')
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Text is required')
    instruction = str(request.get('instruct') or '').strip()
    ref_audio, ref_text = request.get('ref_audio'), str(request.get('ref_text') or '').strip()
    if bool(ref_audio) != bool(ref_text):
        raise ValueError('Reference audio and its exact transcript must be supplied together')
    if ref_audio and not Path(ref_audio).is_file():
        raise ValueError('Reference audio does not exist')
    cfg = request.get('cfg_scale')
    cfg = float(cfg if cfg is not None else (4.0 if instruction else 1.0))
    if not math.isfinite(cfg) or not 0 < cfg <= 10:
        raise ValueError('cfg_scale must be finite and in (0, 10]')
    if ref_audio and not instruction and cfg != 1:
        raise ValueError('Pure voice cloning requires cfg_scale=1')
    seed = request.get('seed')
    seed = 42 if seed is None else seed
    model_dir = Path(request['model_dir']).resolve(strict=True)
    if session is None:
        tokenizer, model, audio_tokenizer = load_runtime(
            model_dir, device=resolve_device(), attn_implementation='eager')
        update_generation_config_for_breeze(model)
        runtime = FastBreezeStreamingRuntime(model, audio_tokenizer, FastStreamingConfig(
            max_new_tokens=1500, max_seq_len=2048, fast_all=False,
            repetition_penalty=1.1), tokenizer=tokenizer)
    else:
        tokenizer, model, audio_tokenizer = session.tokenizer, session.model, session.audio_tokenizer
        runtime = session.runtime
    output = Path(request['output']).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    chunks = text_chunks(text)
    frames = 0
    with sf.SoundFile(output, mode='w', samplerate=runtime.sample_rate,
                      channels=1, subtype='PCM_16') as stream:
        for index, part in enumerate(chunks):
            item = {'id': f'speech-{index}', 'text': part, 'speaker': 'S0'}
            if instruction:
                item['instruction'] = instruction
            if ref_audio:
                item.update(ref_audio_path=str(ref_audio), ref_text=ref_text)
            set_all_seeds(seed)
            inputs = prepare_inputs(tokenizer, audio_tokenizer, model, [item],
                get_template(select_template_name(item)), guidance_scale=cfg,
                guidance_scale_ref=None, guidance_scale_ins=None)
            part_frames = 0
            generated_tokens = 0
            def observe_token(frame):
                nonlocal generated_tokens
                generated_tokens += 1
            for chunk in runtime.iter_audio_chunks(inputs, request_id=item['id'], seed=seed,
                                                    token_observer=observe_token):
                audio = np.asarray(chunk.audio, dtype=np.float32)
                if not np.isfinite(audio).all():
                    raise ValueError('Model generated nonfinite audio')
                stream.write(np.clip(audio, -1, 1))
                part_frames += audio.size
            if not part_frames:
                raise ValueError('Model returned an empty audio segment')
            if generated_tokens >= runtime.config.max_new_tokens:
                raise ValueError('Model reached its per-segment context limit; use shorter text segments')
            frames += part_frames
    return {'ok': True, 'paths': [str(output)], 'sample_rate': runtime.sample_rate,
            'duration_seconds': frames / runtime.sample_rate, 'segments': len(chunks)}


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='strict')
    if '--worker' in sys.argv:
        from breeze_tts_engine import worker_main
        return worker_main()
    try:
        request = json.load(sys.stdin)
        vendor = Path(request['vendor_root']).resolve(strict=True)
        sys.path.insert(0, str(vendor))
        started = time.monotonic()
        # Imported model libraries can print banners; stdout remains a JSON protocol.
        with contextlib.redirect_stdout(sys.stderr):
            if '--probe' in sys.argv:
                import torch
                import soundfile
                from breeze_infer.runtime import load_runtime
                from models.fast_streaming import FastBreezeStreamingRuntime
                if not torch.cuda.is_available():
                    raise RuntimeError('CUDA is unavailable for this local deployment')
                result = {'ok': True, 'cuda': True}
            else:
                result = synthesize(request)
        result['latency_ms'] = int((time.monotonic() - started) * 1000)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        import traceback
        traceback.print_exc(file=sys.stderr)
        print(json.dumps({'ok': False, 'error': f'{type(exc).__name__}: {exc}'}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
