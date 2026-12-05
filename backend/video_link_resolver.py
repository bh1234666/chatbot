"""Resolve public Bilibili video pages through the ordinary checked HTTP port.

No cookies, credentials, subprocess downloader or private transport are accepted.
The response identifies media; page text is never treated as video evidence.
"""
import json
import re
import urllib.parse
import urllib.request

from .domain import DomainFault


def is_bilibili_url(url):
    host = (urllib.parse.urlparse(url).hostname or '').lower()
    return host in {'b23.tv', 'www.b23.tv', 'bilibili.com', 'www.bilibili.com', 'm.bilibili.com'}


def _read(dispatcher, url, deadline, *, referer=None):
    dispatcher._public_http_target(url, getattr(dispatcher, 'public_dns_json_url', ''))
    headers = {'User-Agent': dispatcher._FETCH_USER_AGENT, 'Accept': 'application/json,text/html'}
    if referer:
        headers['Referer'] = referer
    raw, final, _, _, _ = dispatcher._read_search_response(
        urllib.request.Request(url, headers=headers), deadline, max_bytes=1024 * 1024)
    if len(raw) > 1024 * 1024:
        raise DomainFault(413, 'VIDEO_RESOLUTION_TOO_LARGE', 'validation', 'Video metadata exceeds one MiB')
    return raw, final


def _api(dispatcher, endpoint, params, deadline, referer):
    raw, _ = _read(dispatcher, 'https://api.bilibili.com' + endpoint + '?' +
                   urllib.parse.urlencode(params), deadline, referer=referer)
    try:
        response = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise DomainFault(503, 'VIDEO_RESOLUTION_INVALID', 'dependency', 'Video service did not return valid metadata') from None
    if not isinstance(response, dict) or response.get('code') != 0 or not isinstance(response.get('data'), dict):
        code = response.get('code') if isinstance(response, dict) else None
        raise DomainFault(422, 'VIDEO_UNAVAILABLE_OR_LOGIN_REQUIRED', 'dependency',
            'Public video metadata is unavailable; login, region, removal or service restrictions may apply',
            details={'provider': 'bilibili', 'provider_code': code})
    return response['data']


def resolve_bilibili(dispatcher, url, deadline):
    """Return a complete progressive public stream, or a precise refusal.

    Public low quality avoids requiring account credentials. Multi-segment/DASH,
    previews, live streams and login-only pages are not presented as full video.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname in {'b23.tv', 'www.b23.tv'}:
        _, url = _read(dispatcher, url, deadline)
        parsed = urllib.parse.urlparse(url)
    if (parsed.hostname or '').lower() not in {'bilibili.com', 'www.bilibili.com', 'm.bilibili.com'}:
        raise DomainFault(422, 'VIDEO_LINK_UNSUPPORTED', 'validation', 'Short link did not resolve to a Bilibili video page')
    match = re.fullmatch(r'/video/(BV[0-9A-Za-z]{10}|av[0-9]+)/*', parsed.path)
    if not match:
        raise DomainFault(422, 'VIDEO_LINK_UNSUPPORTED', 'validation', 'Only Bilibili BV/av video pages are supported; live, series and login pages require another source')
    identity = match.group(1)
    params = {'bvid': identity} if identity.startswith('BV') else {'aid': identity[2:]}
    page_values = urllib.parse.parse_qs(parsed.query).get('p', ['1'])
    try:
        page = int(page_values[0])
    except (ValueError, TypeError):
        raise DomainFault(422, 'VIDEO_PAGE_INVALID', 'validation', 'Video page index must be a positive integer') from None
    canonical = 'https://www.bilibili.com/video/' + identity + ('?p=' + str(page) if page != 1 else '')
    metadata = _api(dispatcher, '/x/web-interface/view', params, deadline, canonical)
    pages = metadata.get('pages')
    if not isinstance(pages, list) or not 1 <= page <= len(pages) or not isinstance(pages[page - 1], dict):
        raise DomainFault(422, 'VIDEO_PAGE_INVALID', 'validation', 'Requested video part is not available')
    cid = pages[page - 1].get('cid')
    if type(cid) is not int or cid <= 0:
        raise DomainFault(503, 'VIDEO_RESOLUTION_INVALID', 'dependency', 'Video part has no valid media identity')
    play = _api(dispatcher, '/x/player/playurl', {**params, 'cid': cid, 'qn': 16,
        'fnval': 0, 'fnver': 0, 'fourk': 0}, deadline, canonical)
    if play.get('is_preview'):
        raise DomainFault(422, 'VIDEO_PREVIEW_ONLY', 'dependency', 'Only a preview is publicly available; provide an authorized video file')
    streams = play.get('durl')
    if not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict):
        raise DomainFault(422, 'VIDEO_STREAM_UNSUPPORTED', 'dependency', 'No single complete public progressive stream is available; segmented/DASH streams are not downloaded')
    stream = streams[0]
    target = stream.get('url')
    dispatcher._public_http_target(target, getattr(dispatcher, 'public_dns_json_url', ''))
    # Fixed service headers are permitted only for the actual provider CDN.
    host = (urllib.parse.urlparse(target).hostname or '').lower()
    if not (host.endswith('.bilivideo.com') or host.endswith('.bilivideo.cn') or host.endswith('.bilibili.com')):
        raise DomainFault(422, 'VIDEO_STREAM_UNSUPPORTED', 'dependency', 'Video service returned an unsupported CDN destination')
    if type(stream.get('size')) is int and stream['size'] > 64 * 1024 * 1024:
        raise DomainFault(413, 'DOWNLOAD_TOO_LARGE', 'resource', 'Public video stream exceeds the 64 MiB download limit')
    return {'url': target, 'referer': canonical, 'display_name': identity + '-p' + str(page) + '.mp4',
        'provider': 'bilibili', 'page_url': canonical,
        'title': metadata.get('title', '')[:500] if isinstance(metadata.get('title'), str) else '',
        'cid': cid, 'page': page, 'quality': play.get('quality'),
        'duration_seconds': pages[page - 1].get('duration'), 'complete_public_stream': True}
