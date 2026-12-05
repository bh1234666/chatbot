"""Opt-in DNS-over-HTTPS recovery for a local proxy's synthetic DNS addresses.

Only DNS data travels through the system proxy. Callers still connect to the
validated public sockaddr, retaining HTTP Host and TLS hostname verification.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict


_cache: OrderedDict = OrderedDict()
_lock = threading.Lock()
SYNTHETIC_NETWORK = ipaddress.ip_network("198.18.0.0/15")


def is_synthetic(address: str) -> bool:
    return ipaddress.ip_address(address) in SYNTHETIC_NETWORK


def resolve_public_dns(host: str, port: int, endpoint: str) -> list[tuple]:
    """Return only public A records, or raise; never use the synthetic address."""
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Public DNS endpoint must be a configured HTTPS URL")
    # A literal synthetic destination is not a domain to resolve elsewhere.
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("DNS recovery cannot authorize an IP literal")
    key = (endpoint, host.lower().rstrip("."))
    with _lock:
        cached = _cache.get(key)
        if cached and cached[0] > time.monotonic():
            _cache.move_to_end(key)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in cached[1]]

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            raise ValueError("Public DNS endpoint redirected")

    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query = [(k, v) for k, v in query if k not in {"name", "type"}]
    url = urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(
        query + [("name", key[1]), ("type", "A")])) )
    request = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=8) as response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError("Public DNS response exceeds 64 KiB")
    data = json.loads(raw)
    if data.get("Status") != 0:
        raise ValueError("Public DNS resolution failed")
    questions = data.get("Question") or []
    if isinstance(questions, dict):
        questions = [questions]
    if not any(q.get("name", "").lower().rstrip(".") == key[1] and q.get("type") == 1
               for q in questions):
        raise ValueError("Public DNS response does not match the requested host")
    records = data.get("Answer") or []
    addresses, ttl = [], 300
    for record in records:
        ttl = min(ttl, max(0, int(record.get("TTL", 0))))
        if record.get("type") != 1:
            continue
        ip = ipaddress.ip_address(record["data"])
        if ip.version != 4 or not ip.is_global or ip.is_multicast:
            raise ValueError("Public DNS returned a non-public address")
        if str(ip) not in addresses:
            addresses.append(str(ip))
    if not addresses:
        raise ValueError("Public DNS returned no public A records")
    with _lock:
        _cache[key] = (time.monotonic() + ttl, addresses)
        _cache.move_to_end(key)
        while len(_cache) > 128:
            _cache.popitem(last=False)
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in addresses]
