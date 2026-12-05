"""Bounded FFmpeg extraction shared by the existing tool and perception owners."""
from pathlib import Path
import subprocess
import tempfile
import time

from .domain import DomainFault


# Remote inputs belong to the checked network owner. A local Artifact must not
# turn an HLS/concat playlist into an implicit network or arbitrary-file reader.
_LOCAL_CONTAINER_OPTIONS = ['-protocol_whitelist', 'file,pipe', '-format_whitelist',
                            'mov,matroska,webm,avi,flv,mpegts,ogg']


def _run(command, cancel, timeout=60):
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=errors,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if cancel is not None and cancel.is_set():
                    raise ValueError('VIDEO_EXTRACTION_CANCELED')
                if time.monotonic() >= deadline:
                    raise ValueError('VIDEO_EXTRACTION_TIMEOUT')
                time.sleep(.05)
            if process.returncode:
                raise ValueError('VIDEO_STREAM_UNAVAILABLE_OR_INVALID')
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def extract_video(control, principal, source_ref, *, audio=True, frames=True,
                  max_frames=3, cancel=None, handle_id=None):
    if handle_id is not None:
        from .media_fetch import require_operation
        require_operation(control.store, principal, handle_id)
    if not isinstance(source_ref, str) or not source_ref.startswith('artifact:'):
        raise ValueError('VIDEO_SOURCE_REQUIRED')
    source, path = control.artifact(principal, source_ref[9:])
    if not str(source['media_type']).startswith('video/'):
        raise ValueError('VIDEO_SOURCE_REQUIRED')
    if source['size'] > 64 * 1024 * 1024:
        raise ValueError('VIDEO_SOURCE_SIZE_LIMIT')
    # Do not attribute extracted pixels to a metadata hash if the underlying
    # immutable blob is missing or corrupt. Artifact remains the byte owner.
    control.read_artifact(principal, source_ref[9:])
    candidates = [p / 'ominvioce/python/ffmpeg/bin/ffmpeg.exe'
                  for p in Path(__file__).resolve().parents]
    ffmpeg = next((p for p in candidates if p.is_file()), None)
    if ffmpeg is None:
        raise ValueError('FFMPEG_UNAVAILABLE')
    if cancel is not None and cancel.is_set():
        raise ValueError('VIDEO_EXTRACTION_CANCELED')
    max_frames = max(1, min(20, int(max_frames)))
    duration = 120.0
    probe = ffmpeg.with_name('ffprobe.exe')
    if probe.is_file():
        try:
            observed = subprocess.run([str(probe), '-v', 'error', *_LOCAL_CONTAINER_OPTIONS, '-show_entries',
                'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=5, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if observed.returncode == 0:
                duration = max(.01, min(120.0, float(observed.stdout)))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    interval = max(.01, duration / max_frames)
    bound = (source['version'], source['blob_hash'], source['size'])
    result = {'source_ref': source_ref, 'source_version': bound[0],
              'source_hash': bound[1], 'frame_artifacts': [], 'errors': [],
              'sampling_window_seconds': duration, 'frame_interval_seconds': interval}
    with tempfile.TemporaryDirectory(prefix='afv2-video-') as directory:
        root = Path(directory)
        products = []
        streams = []
        if audio:
            streams.append(('audio', ['-map', '0:a:0', '-ac', '1', '-ar', '16000',
                '-c:a', 'pcm_s16le', str(root / 'audio.wav')]))
        if frames:
            streams.append(('frames', ['-map', '0:v:0', '-vf',
                f'fps=1/{interval}:start_time=0:round=up,scale=640:-2', '-frames:v', str(max_frames),
                str(root / 'frame-%03d.jpg')]))
        for kind, args in streams:
            if cancel is not None and cancel.is_set():
                raise ValueError('VIDEO_EXTRACTION_CANCELED')
            try:
                _run([str(ffmpeg), '-nostdin', '-v', 'error', *_LOCAL_CONTAINER_OPTIONS, '-i', str(path),
                      '-t', '120', '-threads', '2', *args], cancel)
                products.extend((p, kind) for p in sorted(root.glob(
                    'audio.wav' if kind == 'audio' else 'frame-*.jpg')))
            except (OSError, ValueError) as exc:
                if cancel is not None and cancel.is_set():
                    raise
                result['errors'].append({'stream': kind, 'reason': str(exc)})
        for output, kind in products:
            latest, _ = control.artifact(principal, source_ref[9:])
            if (latest['version'], latest['blob_hash'], latest['size']) != bound:
                raise ValueError('VIDEO_SOURCE_REVISION_CHANGED')
            if cancel is not None and cancel.is_set():
                raise ValueError('VIDEO_EXTRACTION_CANCELED')
            if not output.stat().st_size or output.stat().st_size > 16 * 1024 * 1024:
                result['errors'].append({'stream': kind, 'reason': 'VIDEO_OUTPUT_SIZE_LIMIT'})
                continue
            if handle_id is not None:
                require_operation(control.store, principal, handle_id)
            artifact = control.put_artifact(principal, output.read_bytes(), output.name,
                'audio/wav' if kind == 'audio' else 'image/jpeg',
                parent_ref=source_ref + '@' + str(bound[0]),
                transform=('video_extract_' + kind + ':' + source_ref + '@' + str(bound[0])
                           + ':sha256:' + bound[1] if handle_id is not None
                           else 'video_extract_' + kind), producer='video_extract:ffmpeg')
            if kind == 'audio':
                result['audio_artifact'] = artifact['artifact_ref']
            else:
                result['frame_artifacts'].append(artifact['artifact_ref'])
    result['frame_count'] = len(result['frame_artifacts'])
    result['status'] = 'ok' if result.get('audio_artifact') or result['frame_artifacts'] else 'degraded'
    return result
