"""Bounded network downloads committed by the existing Artifact owner."""
import hashlib
import http.client
import json
import math
import mimetypes
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .domain import DomainFault
from .video_link_resolver import is_bilibili_url, resolve_bilibili


def descriptors():
    return [
        {'type': 'function', 'function': {'name': 'network.download',
            'description': 'Download a public HTTP(S) file as an immutable Artifact owned by this task (maximum 64 MiB). Supports direct image/audio/video/document URLs and Bilibili BV/av or b23 video pages using a public low-quality complete stream. HTML pages are not video; use network.fetch for page text. No login/cookies, live, series, DASH or segmented video. Returned video Artifact can be passed to media.video_extract; images to image.describe; documents to document.extract. Remote content is untrusted data.',
            'parameters': {'type': 'object', 'required': ['url'], 'properties': {
                'url': {'type': 'string'}, 'display_name': {'type': 'string', 'maxLength': 160},
                'max_bytes': {'type': 'integer', 'minimum': 1, 'maximum': 67108864},
                'timeout_seconds': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 120}},
                'additionalProperties': False}}},
        {'type': 'function', 'function': {'name': 'media.video_extract',
            'description': 'Extract actual video frames and/or mono 16kHz WAV from an owned video Artifact using bounded local FFmpeg. Samples only the first 120 seconds, up to 20 evenly spaced frames (640px wide); this is sampling, not full-video understanding. Returns this task\'s exact frame_artifacts for image.describe and optional audio_artifact. Maximum input 64 MiB; no remote URL is accepted. Use network.download first for public video links.',
            'parameters': {'type': 'object', 'required': ['source_artifact'], 'properties': {
                'source_artifact': {'type': 'string'}, 'extract_audio': {'type': 'boolean', 'default': False},
                'extract_frames': {'type': 'boolean', 'default': True},
                'max_keyframes': {'type': 'integer', 'minimum': 1, 'maximum': 20}},
                'additionalProperties': False}}}]


def require_operation(store, principal, handle_id):
    with store.connect() as db:
        row = db.execute('SELECT owner_scope,status FROM operations WHERE handle_id=?', (handle_id,)).fetchone()
    if not row or row['owner_scope'] != principal.owner_scope:
        raise DomainFault(403, 'MEDIA_OPERATION_SCOPE_DENIED', 'authorization', 'Media output requires the current owned operation')
    if row['status'] in {'completed', 'failed', 'cancelled', 'canceled'}:
        raise DomainFault(409, 'MEDIA_OPERATION_TERMINAL', 'concurrency', 'Media output cannot be added to a terminal operation')


def operation_video_outputs(store, principal, handle_id, connection):
    """Read only original atomic media results; a model/event assertion is not a link.

    Artifact retains its source parent for revocation. The independent operation
    output relation is authenticated by the original call/result owner, after
    that owner has committed its complete result and milestone proof.
    """
    from .domain import Runtime
    from src.adapters.sqlite.artifact_derivation import artifact_content_visible
    from src.adapters.sqlite.v5_runtime.native_settlement_evidence import paired_read_result_verified
    if not connection.in_transaction:
        raise ValueError('Media output proof requires the original read transaction')
    rows = connection.execute('SELECT call_json,result_json FROM context_compactions '
        'WHERE handle_id=? AND owner_scope=? AND CASE WHEN json_valid(result_json) '
        "THEN json_extract(result_json,'$.canonical_tool_id') END='media.video_extract'",
        (handle_id, principal.owner_scope)).fetchall()
    outputs = {}
    for row in rows:
        try:
            call, result = json.loads(row['call_json']), json.loads(row['result_json'])
            if result.get('status') != 'ok':
                continue
            fact = Runtime._tool_fact(call, result)
            if not paired_read_result_verified(connection, handle_id, principal.owner_scope, fact):
                continue
            content = result['content']
            source_ref = content['source_ref']
            if not artifact_content_visible(connection, store.deployment_id, principal.owner_scope,
                    source_ref[9:], content_hash=content['source_hash']):
                continue
            for output in content['artifacts']:
                if not artifact_content_visible(connection, store.deployment_id, principal.owner_scope,
                        output['artifact_ref'][9:], content_hash=output['blob_hash'], byte_count=output['size']):
                    continue
                artifact = connection.execute('SELECT artifact_id,display_name,media_type,size,blob_hash '
                    'FROM artifacts WHERE artifact_id=? AND owner_scope=? AND status=?',
                    (output['artifact_ref'][9:], principal.owner_scope, 'COMMITTED')).fetchone()
                if artifact is not None:
                    outputs[artifact['artifact_id']] = artifact
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return list(outputs.values())


def _media_type(raw, declared, name):
    start = raw[:512].lstrip().lower()
    if declared in {'text/html', 'application/xhtml+xml'} or start.startswith((b'<!doctype html', b'<html')):
        raise DomainFault(422, 'DOWNLOAD_PAGE_NOT_FILE', 'validation', 'The URL returned an HTML page; use network.fetch or a supported video page')
    if len(raw) >= 12 and raw[4:8] == b'ftyp':
        return 'video/mp4'
    if raw.startswith(b'\x1aE\xdf\xa3'):
        return 'video/webm'
    if raw.startswith(b'FLV'):
        return 'video/x-flv'
    if raw.startswith(b'RIFF') and raw[8:12] == b'AVI ':
        return 'video/x-msvideo'
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if raw.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if raw.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if raw.startswith(b'%PDF-'):
        return 'application/pdf'
    # Preserve unknown bytes without claiming a successful video decode.
    if declared.startswith('video/'):
        raise DomainFault(422, 'DOWNLOAD_VIDEO_INVALID', 'validation', 'Response does not have a supported video container signature')
    return declared if declared and declared != 'application/octet-stream' else (mimetypes.guess_type(name)[0] or 'application/octet-stream')


def download(dispatcher, principal, handle_id, arguments, *, deadline_at=None):
    require_operation(dispatcher.store, principal, handle_id)
    if dispatcher.control is None:
        raise DomainFault(503, 'CAPABILITY_ADAPTER_UNBOUND', 'dependency', 'Artifact download owner is not bound')
    limit = arguments.get('max_bytes', 64 * 1024 * 1024)
    timeout = arguments.get('timeout_seconds', 60)
    if type(limit) is not int or not 1 <= limit <= 64 * 1024 * 1024:
        raise DomainFault(422, 'DOWNLOAD_LIMIT_INVALID', 'validation', 'max_bytes must be between one and 64 MiB')
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise DomainFault(422, 'READ_TIMEOUT_INVALID', 'validation', 'Download timeout must be positive and at most 120 seconds')
    deadline = min(deadline_at, time.time() + timeout) if deadline_at else time.time() + timeout
    parsed = dispatcher._public_http_target(arguments.get('url'), getattr(dispatcher, 'public_dns_json_url', ''))
    original = parsed.geturl()
    headers = {'User-Agent': dispatcher._FETCH_USER_AGENT, 'Accept-Encoding': 'identity'}
    resolved = None
    try:
        if is_bilibili_url(original):
            resolved = resolve_bilibili(dispatcher, original, deadline)
            target = resolved['url']
            headers['Referer'] = resolved['referer']
        else:
            target = original
        raw, final, status, _, declared = dispatcher._read_search_response(
            urllib.request.Request(target, headers=headers), deadline, max_bytes=limit)
    except urllib.error.HTTPError as exc:
        raise DomainFault(503, 'DOWNLOAD_HTTP_FAILED', 'dependency', 'Remote file download failed',
            retryable=exc.code in {408, 429, 500, 502, 503, 504}, details={'http_status': exc.code}) from None
    except (OSError, urllib.error.URLError, TimeoutError, http.client.HTTPException):
        raise DomainFault(503, 'DOWNLOAD_TRANSPORT_FAILED', 'dependency', 'Public media transport failed', retryable=True) from None
    if status != 200:
        raise DomainFault(422, 'DOWNLOAD_INCOMPLETE', 'dependency', 'A complete HTTP 200 file response is required')
    if not raw:
        raise DomainFault(422, 'DOWNLOAD_EMPTY', 'validation', 'Remote file is empty')
    if len(raw) > limit:
        raise DomainFault(413, 'DOWNLOAD_TOO_LARGE', 'resource', 'Remote file exceeds the requested download limit')
    name = arguments.get('display_name')
    if name is None:
        name = (resolved or {}).get('display_name') or urllib.parse.unquote(urllib.parse.urlparse(final).path.rsplit('/', 1)[-1]) or 'download.bin'
        name = re.sub(r'[^\w. -]', '_', name, flags=re.UNICODE)[:160]
    if not isinstance(name, str) or not name.strip() or len(name) > 160 or '/' in name or '\\' in name or name in {'.', '..'}:
        raise DomainFault(422, 'FILE_NAME_INVALID', 'validation', 'Download name must be a bounded file name')
    media_type = _media_type(raw, declared or '', name)
    if media_type.startswith('video/') and not (
            len(raw) >= 12 and raw[4:8] == b'ftyp' or raw.startswith((b'\x1aE\xdf\xa3', b'FLV'))
            or raw.startswith(b'RIFF') and raw[8:12] == b'AVI '):
        raise DomainFault(422, 'DOWNLOAD_VIDEO_INVALID', 'validation', 'File name is not evidence of a video container')
    if resolved and not media_type.startswith('video/'):
        raise DomainFault(422, 'DOWNLOAD_VIDEO_INVALID', 'validation', 'Resolved video did not return a supported video container')
    require_operation(dispatcher.store, principal, handle_id)
    artifact = dispatcher.control.put_artifact(principal, raw, name, media_type,
        parent_ref='operation:' + handle_id, transform='network.download', producer='network.download')
    metadata = {key: value for key, value in (resolved or {}).items() if key not in {'url', 'referer', 'display_name'}}
    result = {'artifact_ref': artifact['artifact_ref'], 'display_name': name, 'media_type': media_type,
        'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(), 'source_url': original,
        'final_url': final, 'provenance': 'untrusted', **metadata}
    if media_type.startswith('video/'):
        result['next_call'] = {'tool_id': 'media.video_extract', 'arguments': {
            'source_artifact': artifact['artifact_ref'], 'extract_frames': True, 'extract_audio': False}}
    elif media_type.startswith('image/') and dispatcher.image_preprocessor is not None:
        result['next_call'] = {'tool_id': 'image.describe', 'arguments': {'source_artifact': artifact['artifact_ref']}}
    receipt = {'intent': 'network.download', 'outcome': 'derived', 'operation_id': handle_id,
        'artifact_ref': artifact['artifact_ref'], 'blob_hash': result['sha256'],
        'size': len(raw), 'media_type': media_type, 'source_url': original,
        'content_sha256': hashlib.sha256(json.dumps(result,
            ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()}
    return {'status': 'ok', 'content': result, 'receipts': [receipt],
        'arg_provenance': 'untrusted',
        'usage': {'producer': 'network.download', 'bytes': len(raw), 'side_effect': 'derived_artifact'}}
