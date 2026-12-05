"""Keep a reviewed managed proxy's transport rotation out of provider identity.

The anchor preserves bindings created before this migration. It is not a generic
loopback alias: both the original launch receipt and the pinned proxy source must
agree. Actual model/classification changes remain part of the binding digest.
"""
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit


def launch_identity_fields(launch, root, data_dir):
    result = {key: launch.get(key) for key in (
        'mode', 'base_url', 'model', 'provider_classification')}
    pool_identity = launch.get('pool_identity')
    if (isinstance(pool_identity, dict) and set(pool_identity) == {'route_sha256'}
            and isinstance(pool_identity['route_sha256'], str)
            and len(pool_identity['route_sha256']) == 64
            and all(char in '0123456789abcdef' for char in pool_identity['route_sha256'])):
        # The pool owns upstream route + credential reference. A launch-owned
        # loopback proxy port is transport, never the provider's identity.
        result['base_url'] = 'model-pool://' + pool_identity['route_sha256']
        return result
    root, data_dir = Path(root).resolve(), Path(data_dir).resolve()
    spec_path = root / 'backend/managed_proxy_identity.json'
    receipt_path = root.parent / 'PROCESS-RECEIPT.json'
    if not spec_path.exists() or not receipt_path.exists():
        return result
    spec = json.loads(spec_path.read_text('utf-8'))
    receipt = json.loads(receipt_path.read_text('utf-8'))
    actual = urlsplit(str(launch.get('base_url') or ''))
    anchor = urlsplit(spec['anchor_base_url'])
    if (Path(receipt.get('product', '')).resolve() != root
            or Path(receipt.get('data_dir', '')).resolve() != data_dir
            or actual.scheme != 'http' or actual.hostname != '127.0.0.1'
            or actual.port != receipt.get('proxy_port')
            or actual.path != anchor.path or actual.query or actual.fragment
            or actual.username or actual.password):
        return result
    source = (root / spec['source']).resolve()
    if (not source.is_relative_to(root) or spec.get('service') != 'afv2-deepseek-tool-proxy'
            or hashlib.sha256(source.read_bytes()).hexdigest() != spec['source_sha256']):
        raise ValueError('Managed model proxy provenance changed; review its provider identity before recovery')
    result['base_url'] = spec['anchor_base_url']
    return result
