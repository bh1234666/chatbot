"""Native conversation policy and material adapters for the existing QQ effect owner.

This module never owns a send loop. Native slots retain conversation correlation;
QQDeliveryApplication and SupervisedQQProviderWorker own all physical attempts.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
from typing import Callable

from .qq_delivery import QQDeliveryError, _hash, _now


@dataclass(frozen=True, slots=True)
class QQMaterializedPart:
    logical_kind: str
    payload_json: str
    visible_text: str
    artifact_ids: tuple[str, ...] = ()

    @classmethod
    def message(cls, segments, visible_text, artifact_ids=(), *, private_origin_group_id=None, delay_before_seconds=0.0):
        # Materialization occurs after the native Artifact owner has resolved
        # refs. Freeze exact segment bytes; do not re-render +1 at dispatch.
        frozen = json.loads(json.dumps(segments, ensure_ascii=False, allow_nan=False))
        if not isinstance(frozen, list) or not frozen:
            raise QQDeliveryError('VALIDATION_ERROR', 'native QQ message is empty')
        blobs = {}
        for segment in frozen:
            if (type(segment) is not dict or set(segment) != {'type', 'data'}
                    or segment['type'] not in {'text', 'at', 'reply', 'face', 'image', 'record'}
                    or type(segment['data']) is not dict):
                raise QQDeliveryError('VALIDATION_ERROR', 'native QQ segment is unsupported')
            if segment['type'] in {'image', 'record'}:
                path = Path(segment['data'].get('file', ''))
                if not path.is_absolute() or not path.is_file():
                    raise QQDeliveryError('POLICY_DENIED', 'native media staging is absent')
                blobs[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        kind = 'voice' if any(s['type'] == 'record' for s in frozen) else 'text'
        route = {'private_origin_group_id': private_origin_group_id} if private_origin_group_id else {}
        if type(delay_before_seconds) not in {int, float} or not 0 <= delay_before_seconds <= 10:
            raise QQDeliveryError('VALIDATION_ERROR', 'native message delay is outside bounds')
        if delay_before_seconds:
            route['delay_before_seconds'] = float(delay_before_seconds)
        return cls(kind, json.dumps({'kind': 'native_message', 'segments': frozen, 'blobs': blobs, **route},
            ensure_ascii=False, sort_keys=True, separators=(',', ':')), str(visible_text), tuple(artifact_ids))

    @classmethod
    def action(cls, action, parameters, visible_text, *, private_origin_group_id=None):
        route = {'private_origin_group_id': private_origin_group_id} if private_origin_group_id else {}
        payload = {'kind': 'native_action', 'action': action, 'parameters': parameters, 'blobs': {}, **route}
        return cls('text', json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
                   str(visible_text), ())

    @classmethod
    def file(cls, item):
        path = Path(item['provider_safe_ref'])
        if not path.is_absolute() or not path.is_file():
            raise QQDeliveryError('POLICY_DENIED', 'native file staging is absent')
        return cls('file', json.dumps({'kind': 'native_file', 'provider_safe_ref': str(path),
            'display_name': str(item['display_name']),
            'blobs': {str(path): hashlib.sha256(path.read_bytes()).hexdigest()}},
            ensure_ascii=False, sort_keys=True, separators=(',', ':')),
            '[文件:' + str(item['display_name']) + ']', (str(item['artifact_id']),))


@dataclass(frozen=True, slots=True)
class NativeQQAuthorization:
    """A trusted native owner port, never a model/user supplied permission flag."""
    store: object
    owner_scope: str
    handle_id: str
    emission_id: str
    endpoint_id: str
    group_id: str
    validate_source: Callable
    user_id: str | None = None
    private_origin_group_id: str | None = None
    endpoint_version: int = field(init=False)

    def __post_init__(self):
        if bool(self.group_id) == bool(self.user_id):
            raise QQDeliveryError('POLICY_DENIED','native QQ emission must have exactly one recipient')
        with self.store.connect() as tx:
            endpoint=tx.execute('SELECT version FROM endpoints WHERE endpoint_id=?',(self.endpoint_id,)).fetchone()
        if endpoint is None:
            raise QQDeliveryError('NOT_FOUND','native QQ endpoint is absent',404)
        object.__setattr__(self,'endpoint_version',int(endpoint['version']))

    @property
    def recipient_kind(self):
        return 'group' if self.group_id else 'private'

    @property
    def recipient_ref(self):
        return self.group_id or self.user_id

    @property
    def policy_ref(self):
        return 'native-emission:' + _hash([self.owner_scope, self.handle_id, self.emission_id])

    def authorized(self, principal, operation):
        return principal.owner_scope == self.owner_scope and operation == 'dispatch'

    def endpoint(self, principal, endpoint_id):
        if principal.owner_scope != self.owner_scope or endpoint_id != self.endpoint_id:
            raise QQDeliveryError('FORBIDDEN', 'native QQ endpoint authority differs', 403)
        with self.store.connect() as tx:
            row = tx.execute('SELECT version,status FROM endpoints WHERE endpoint_id=?', (endpoint_id,)).fetchone()
        if row is None:
            raise QQDeliveryError('NOT_FOUND', 'native QQ endpoint is absent', 404)
        if int(row['version']) != self.endpoint_version:
            raise QQDeliveryError('VERSION_CONFLICT','native QQ endpoint changed',409)
        return dict(row)

    def validate(self, tx, principal, row):
        if (principal.owner_scope != self.owner_scope or row['owner_scope'] != self.owner_scope
                or row['authorization_source'] != 'native_conversation'
                or row['policy_decision_ref'] != self.policy_ref or row['source_ref'] != self.handle_id
                or row['endpoint_id'] != self.endpoint_id or row['recipient_kind'] != self.recipient_kind
                or row['recipient_ref'] != self.recipient_ref or row['approval_ref'] is not None
                or not self.validate_source(tx)):
            raise QQDeliveryError('POLICY_DENIED', 'native QQ emission fence is stale')

    def validate_material(self, payload):
        origin = payload.get('private_origin_group_id')
        if origin is not None and (self.group_id or origin != self.private_origin_group_id):
            raise QQDeliveryError('POLICY_DENIED', 'private origin differs from source authorization')
        if payload.get('kind') in {'native_message', 'native_action'} and origin != self.private_origin_group_id:
            raise QQDeliveryError('POLICY_DENIED', 'private origin was lost from protected material')
        if payload.get('kind') not in {'native_message', 'native_file', 'native_action'}:
            raise QQDeliveryError('POLICY_DENIED', 'native authorization cannot dispatch explicit material')
        blobs=payload.get('blobs')
        if type(blobs) is not dict:
            raise QQDeliveryError('POLICY_DENIED','native media evidence is absent')
        if payload['kind']=='native_action':
            from backend.qq_action_tools import validate_action
            validate_action(payload.get('action'), payload.get('parameters'))
            if blobs:
                raise QQDeliveryError('POLICY_DENIED', 'native actions cannot carry unverified media')
        elif payload['kind']=='native_message':
            delay = payload.get('delay_before_seconds', 0.0)
            if type(delay) not in {int, float} or not 0 <= delay <= 10:
                raise QQDeliveryError('POLICY_DENIED', 'native message delay is outside bounds')
            segments=payload.get('segments')
            if type(segments) is not list or not segments:
                raise QQDeliveryError('POLICY_DENIED','native message segments are absent')
            paths=set()
            allowed={'text':{'text'},'at':{'qq'},'reply':{'id'},'face':{'id'},
                'image':{'file','sub_type'},'record':{'file'}}
            for segment in segments:
                kind=segment.get('type') if type(segment) is dict else None
                data=segment.get('data') if type(segment) is dict else None
                if (kind not in allowed or set(segment)!={'type','data'} or type(data) is not dict
                        or not data or set(data)-allowed[kind]):
                    raise QQDeliveryError('POLICY_DENIED','native segment shape differs')
                if kind in {'image','record'}:
                    paths.add(data.get('file'))
            if paths!=set(blobs):
                raise QQDeliveryError('POLICY_DENIED','native media references differ from verified blobs')
        elif set(blobs)!={payload.get('provider_safe_ref')}:
            raise QQDeliveryError('POLICY_DENIED','native file differs from verified blob')
        for path, expected in payload.get('blobs', {}).items():
            source = Path(path)
            if not source.is_absolute() or not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != expected:
                raise QQDeliveryError('POLICY_DENIED', 'native staging changed before dispatch')


class NativeOneBotProvider:
    """Single-effect transport adapter; durable claims/receipts belong to QQ worker."""
    def __init__(self, surfaces):
        self.surfaces = surfaces

    def dispatch_part(self, command):
        payload = command.protected_payload
        message_id = file_id = None
        outcome = 'applied'
        try:
            if payload['kind'] == 'native_message':
                send = (self.surfaces._send_onebot_group_text if command.recipient_kind == 'group'
                    else self.surfaces._send_onebot_private_text)
                origin = payload.get('private_origin_group_id')
                if origin is not None and command.recipient_kind != 'private':
                    raise QQDeliveryError('POLICY_DENIED', 'private origin cannot authorize a group send')
                message_id = send(command.endpoint_id, command.recipient_ref, payload['segments'],
                    **({'origin_group_id': origin} if origin else {}))
            elif payload['kind'] == 'native_file':
                upload = (self.surfaces._upload_onebot_group_file if command.recipient_kind == 'group'
                    else self.surfaces._upload_onebot_private_file)
                file_id = upload(command.endpoint_id,
                    command.recipient_ref, payload['provider_safe_ref'], payload['display_name'])
            elif payload['kind'] == 'native_action':
                from backend.qq_action_tools import provider_request, message_identity
                action, parameters = provider_request(payload, command.recipient_kind, command.recipient_ref)
                data = self.surfaces._call_onebot(command.endpoint_id, action, parameters, require_ack=True)
                message_id = str(data['message_id']) if data.get('message_id') is not None else None
                if payload['action'] != 'poke' and not message_identity(message_id):
                    raise QQDeliveryError('QQ_PROVIDER_ACK_INVALID', 'QQ action confirmation has no message identity')
            else:
                raise QQDeliveryError('POLICY_DENIED', 'native transport material differs')
        except Exception as exc:
            if getattr(exc, 'code', None) not in {'QQ_SEND_CONFIRMED_NOT_APPLIED', 'QQ_REPLY_TEXT_TOO_LONG'}:
                raise
            outcome = 'confirmed_not_applied'
        return {'outcome': outcome, 'attempt_id': command.attempt_id, 'delivery_id': command.delivery_id,
            'part_id': command.part_id, 'request_hash': command.request_hash,
            'fencing_token': command.fencing_token, 'provider_action': command.provider_action,
            'external_message_id': message_id, 'external_file_id': file_id,
            'raw_response_hash': _hash([command.request_hash, outcome, message_id, file_id]),
            'segment_types': ([s['type'] for s in payload['segments']] if payload['kind'] == 'native_message'
                              else [payload['action']] if payload['kind'] == 'native_action' else ['file']),
            'target_group': command.recipient_ref if command.recipient_kind == 'group' else None,
            'target_user': command.recipient_ref if command.recipient_kind == 'private' else None, 'observed_at': _now()}

    def query_receipt(self, command):
        raise QQDeliveryError('PROVIDER_UNAVAILABLE', 'native exact receipt query is not configured', 503)
