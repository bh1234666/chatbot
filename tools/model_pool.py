"""Load and project the deployment's explicit model pool.

Model names, provider routes, capacities and provider compatibility options belong
in model-pool.json. This module deliberately contains no model registry.
"""
from __future__ import annotations

from copy import deepcopy
import json
import hashlib
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

POOL_FILENAME = 'model-pool.json'
MODEL_FIELDS = frozenset({
    'model', 'context_window_tokens', 'provider_context_window_tokens',
    'max_output_tokens', 'probe_timeout_seconds', 'normalize_json_fence',
    'context_safety_tokens', 'input_output_reserve_tokens', 'token_estimator',
    'timeout_seconds', 'stream_initial_timeout_seconds', 'transport_retry_attempts',
    'structured_output', 'response_body_max_bytes', 'context_reserve', 'authorized_context_cache',
})
REQUIRED_MODEL_FIELDS = frozenset({
    'model', 'context_window_tokens', 'provider_context_window_tokens', 'max_output_tokens',
})
DEPRECATED_MODEL_FIELDS = frozenset({'input_budget_tokens'})


def _positive_integer(value, field):
    if type(value) is not int or value <= 0:
        raise ValueError(field + ' must be a positive integer')


def validate_pool(pool):
    if not isinstance(pool, dict) or type(pool.get('version')) is not int or pool['version'] != 1:
        raise ValueError('model-pool.json must have version 1')
    profiles = pool.get('profiles')
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError('model-pool.json requires nonempty profiles')
    if not isinstance(pool.get('selected'), str) or pool['selected'] not in profiles:
        raise ValueError('model-pool.json selected profile does not exist')
    for name, profile in profiles.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(profile, dict):
            raise ValueError('Invalid model pool profile')
        upstream = profile.get('upstream_url')
        try:
            parsed = urlsplit(upstream) if isinstance(upstream, str) else None
            valid = (parsed and not any(character.isspace() for character in upstream)
                     and parsed.scheme == 'https'
                     and parsed.hostname and not parsed.username and not parsed.password
                     and not parsed.query and not parsed.fragment
                     and parsed.path.endswith('/chat/completions'))
            if parsed:
                parsed.port
        except ValueError:
            valid = False
        if not valid:
            raise ValueError('Invalid upstream_url for pool profile ' + name)
        secret = profile.get('secret_env')
        if not isinstance(secret, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', secret):
            raise ValueError('secret_env must name an environment variable')
        model = profile.get('model')
        if not isinstance(model, dict) or not REQUIRED_MODEL_FIELDS.issubset(model):
            raise ValueError('Pool profile ' + name + ' is missing explicit model capacities')
        if any(key in model for key in ('base_url', 'api_key', 'api_key_env', 'secret_env')):
            raise ValueError('Model pool routes and credentials must use profile fields')
        if 'input_budget_tokens' in model:
            raise ValueError('input_budget_tokens is derived from model capacity and reserves')
        if set(model) - MODEL_FIELDS:
            raise ValueError('Unsupported model pool fields: ' + ', '.join(sorted(set(model) - MODEL_FIELDS)))
        if not isinstance(model['model'], str) or not model['model'].strip():
            raise ValueError('Pool model identifier must be nonempty')
        for key in ('context_window_tokens', 'provider_context_window_tokens', 'max_output_tokens'):
            _positive_integer(model[key], key)
        if model['context_window_tokens'] > model['provider_context_window_tokens']:
            raise ValueError('Configured context exceeds provider context capacity')
        if model['max_output_tokens'] > model['provider_context_window_tokens']:
            raise ValueError('Maximum output exceeds provider context capacity')
        if 'input_output_reserve_tokens' in model:
            _positive_integer(model['input_output_reserve_tokens'], 'input_output_reserve_tokens')
        if 'context_safety_tokens' in model and (type(model['context_safety_tokens']) is not int
                                                or model['context_safety_tokens'] < 0):
            raise ValueError('context_safety_tokens must be a nonnegative integer')
        if 'token_estimator' in model and model['token_estimator'] != 'utf8_upper_bound':
            raise ValueError('Unknown token_estimator in model pool')
        for key in ('probe_timeout_seconds', 'timeout_seconds', 'stream_initial_timeout_seconds'):
            timeout = model.get(key)
            if timeout is not None and (type(timeout) not in (int, float)
                                        or not math.isfinite(timeout) or timeout <= 0):
                raise ValueError(key + ' must be finite and positive')
        for key in ('response_body_max_bytes', 'transport_retry_attempts'):
            if model.get(key) is not None:
                _positive_integer(model[key], key)
        if 'authorized_context_cache' in model and type(model['authorized_context_cache']) is not bool:
            raise ValueError('authorized_context_cache must be a boolean')
        if model.get('authorized_context_cache') and not model.get('context_reserve'):
            raise ValueError('authorized_context_cache requires an explicit context reserve')
        if 'context_reserve' in model:
            from src.application.context_reserve import parse_context_reserve
            parse_context_reserve(model['context_reserve'])
        if 'structured_output' in model and not isinstance(model['structured_output'], dict):
            raise ValueError('structured_output must be an object')
        if 'normalize_json_fence' in model and type(model['normalize_json_fence']) is not bool:
            raise ValueError('normalize_json_fence must be a boolean')
        reserve = model.get('input_output_reserve_tokens', max(1, model['context_window_tokens'] // 20))
        if (min(reserve, model['max_output_tokens']) + model.get('context_safety_tokens', 4096)
                >= model['context_window_tokens']):
            raise ValueError('Model context capacity must exceed output reserve and safety allowance')
    return pool


def load_pool(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError('Explicit model pool is required: ' + str(path))
    return validate_pool(json.loads(path.read_text('utf-8-sig')))


def selected_profile(deployment):
    pool = load_pool(Path(deployment) / POOL_FILENAME)
    return deepcopy(pool['profiles'][pool['selected']])


def project_config(config, pool):
    """Project all pool-owned fields, retaining local proxy and unrelated settings."""
    validate_pool(pool)
    profile = pool['profiles'][pool['selected']]
    result = deepcopy(config)
    model = result.setdefault('model', {})
    owned = set(MODEL_FIELDS | DEPRECATED_MODEL_FIELDS)
    for entry in pool['profiles'].values():
        owned.update(entry['model'])
    for key in owned:
        model.pop(key, None)
    model.update(deepcopy(profile['model']))
    route = json.dumps({key: profile[key] for key in ('upstream_url', 'secret_env')},
                       sort_keys=True, separators=(',', ':')).encode('utf8')
    model['pool_identity'] = {'route_sha256': hashlib.sha256(route).hexdigest()}
    image = result.setdefault('image_understanding', {})
    # Image perception and OCR use the selected main model and its route.
    # Ignore historical per-profile vision overrides during projection.
    image.update(vision_model=model['model'],
                 vision_provider_pool='main',
                 vision_api_key_env=model.get('api_key_env', 'AFV2_MODEL_API_KEY'),
                 vision_follow_model_proxy=True)
    if model.get('base_url'):
        image['vision_base_url'] = model['base_url']
    else:
        image.pop('vision_base_url', None)
    return result
