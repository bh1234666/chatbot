"""Closed public Artifact workflow identities and resolvable result metadata."""
from __future__ import annotations
from typing import Any, Mapping


def _object(properties):
    return {'type': 'object', 'additionalProperties': False,
            'properties': properties, 'required': list(properties)}


_TEXT = {'type': 'string'}
_INT = {'type': 'integer', 'minimum': 0}
_HASH = {'type': 'string', 'pattern': '[a-f0-9]{64}'}
_IDENTITY_KEYS = ('artifact_id', 'revision', 'content_hash', 'owner_scope')
_IDENTITY = _object({key: _INT if key == 'revision' else _TEXT for key in _IDENTITY_KEYS})
_REF = _object({**_IDENTITY['properties'],
    'media_claims': {'type': 'array', 'items': _TEXT},
    'size_bytes': {'type': ['integer', 'null'], 'minimum': 0},
    'labels': {'type': 'object'},
    'parent_refs': {'type': 'array', 'items': _IDENTITY}})


def declare_artifact_readback(row: dict[str, Any]) -> None:
    additions = {
        'API-277': {'inspection_id': _TEXT},
        'API-278': {'proposal_id': _TEXT, 'proposal_hash': _HASH},
        'API-279': {'authorization_id': _TEXT, 'authorization_hash': _HASH},
        'API-280': {'execution_id': _TEXT},
        'API-281': {'result_refs': {'type': 'array', 'items': _REF},
                    'terminal_reason': {'type': ['string', 'null']}},
    }.get(row['contract_id'])
    if additions:
        data = row['response']['schema']['properties']['data']
        data['properties'].update(additions)
        data['required'] = list(dict.fromkeys([*data['required'], *additions]))


def public_artifact_result(result: Mapping[str, Any]) -> dict[str, Any]:
    # Direct outputs retain immutable identity and media metadata. Parent identities
    # are independently resolvable; internal workflow checkpoints are not public.
    refs = []
    for item in result['result_refs']:
        refs.append({**{key: item[key] for key in _IDENTITY_KEYS},
            'media_claims': list(item['media_claims']), 'size_bytes': item['size_bytes'],
            'labels': dict(item['labels']),
            'parent_refs': [{key: parent[key] for key in _IDENTITY_KEYS}
                            for parent in item['parent_refs']]})
    return {**result, 'result_refs': refs}
