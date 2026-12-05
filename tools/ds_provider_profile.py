"""Switch an explicitly configured deployment model pool.

Run with the deployment stopped. This never starts services or probes providers.
The historical filename and public entry points remain for launcher compatibility.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path

_spec = importlib.util.spec_from_file_location('_deployment_model_pool', Path(__file__).with_name('model_pool.py'))
_pool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_pool)
CONFIGS = ('config.json', 'profiles/specialist-only/config.json')


def read_selection(deployment):
    return _pool.load_pool(Path(deployment) / _pool.POOL_FILENAME)


def load_secret(env_path, key):
    values = []
    for line in Path(env_path).read_text('utf-8-sig').splitlines():
        name, sep, value = line.strip().partition('=')
        if sep and name.strip() == key:
            values.append(value.strip().strip('"').strip("'"))
    if len(values) != 1 or not values[0]:
        raise ValueError(key + ' must occur exactly once with a nonempty value')
    return values[0]


def snapshot(config):
    """Return model configuration for callers retaining a pre-switch backup."""
    return {key: deepcopy(config.get(key, {})) for key in ('model', 'image_understanding')}


def project(config, selection, relative_config=None):
    return _pool.project_config(config, selection)


def _atomic(path, raw):
    temporary = path.with_name(path.name + '.switch-tmp')
    try:
        with temporary.open('wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def switch(deployment, name):
    deployment = Path(deployment).resolve()
    lock = deployment / '.ds-provider-switch.lock'
    with lock.open('x'):
        pass
    try:
        pool = read_selection(deployment)
        if name not in pool['profiles']:
            raise ValueError('Unknown model pool profile: ' + str(name))
        paths = [deployment / relative for relative in CONFIGS]
        marker = deployment / _pool.POOL_FILENAME
        originals = {path: path.read_bytes() for path in [*paths, marker]}
        configs = {relative: json.loads(originals[path].decode('utf-8-sig'))
                   for relative, path in zip(CONFIGS, paths)}
        selection = deepcopy(pool)
        selection['selected'] = name
        updates = {deployment / relative: project(config, selection, relative)
                   for relative, config in configs.items()}
        updates[marker] = selection
        changed = []
        try:
            for path, value in updates.items():
                raw = (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf8')
                _atomic(path, raw)
                changed.append(path)
        except BaseException:
            for path in reversed(changed):
                _atomic(path, originals[path])
            raise
        return {'selected': name, 'upstream_url': selection['profiles'][name]['upstream_url'],
                'restart_required': True}
    finally:
        lock.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deployment', type=Path, required=True)
    parser.add_argument('provider', help='Profile key in deployment/model-pool.json')
    args = parser.parse_args()
    print(json.dumps(switch(args.deployment, args.provider)))


if __name__ == '__main__':
    main()
