"""Same-host control communication permit, independent of the business database.

Only the existing Supervisor renews a permit after observing its exact Backend.
The file contains process identities, not credentials or task state.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import tempfile
import time

SCHEMA = 'afv2.supervisor-control-permit.v1'
TTL_SECONDS = 35.0
PATH_ENV = 'AFV2_SUPERVISOR_CHANNEL_PATH'


class SupervisorChannelUnavailable(OSError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__('Supervisor control communication is unavailable: ' + reason)


def write_permit(path, *, supervisor_pid, backend_pid, instance_nonce, deployment_id,
                 now=None):
    """Atomically replace one observation; a torn write never becomes a permit."""
    path = Path(path)
    value = {'schema': SCHEMA, 'supervisor_pid': supervisor_pid, 'backend_pid': backend_pid,
        'instance_nonce': instance_nonce, 'deployment_id': deployment_id,
        'observed_monotonic': time.monotonic() if now is None else now}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                prefix=path.name + '.', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, separators=(',', ':'))
            stream.flush()
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return value


class SupervisorChannel:
    def __init__(self, path, *, supervisor_pid, backend_pid, instance_nonce, deployment_id,
                 clock=None):
        self.path = Path(path)
        self.identity = {'supervisor_pid': supervisor_pid, 'backend_pid': backend_pid,
            'instance_nonce': instance_nonce, 'deployment_id': deployment_id}
        self.clock = clock or time.monotonic

    @classmethod
    def from_environment(cls):
        path = os.environ.get(PATH_ENV)
        if not path:
            return None
        try:
            supervisor_pid = int(os.environ.get('AFV2_SUPERVISOR_PID', ''))
        except ValueError:
            supervisor_pid = 0
        return cls(path, supervisor_pid=supervisor_pid, backend_pid=os.getpid(),
            instance_nonce=os.environ.get('AFV2_INSTANCE_NONCE', ''),
            deployment_id=os.environ.get('AFV2_DEPLOYMENT_ID', ''))

    def check(self):
        try:
            if (self.identity['supervisor_pid'] <= 0 or self.identity['backend_pid'] <= 0
                    or not self.identity['instance_nonce'] or not self.identity['deployment_id']):
                raise SupervisorChannelUnavailable('identity_not_configured')
            with self.path.open('r', encoding='utf-8') as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise SupervisorChannelUnavailable('permit_invalid')
            value = json.loads(raw)
            if (not isinstance(value, dict) or value.get('schema') != SCHEMA
                    or any(value.get(key) != expected for key, expected in self.identity.items())):
                raise SupervisorChannelUnavailable('identity_mismatch')
            observed = value.get('observed_monotonic')
            if type(observed) not in (int, float) or not math.isfinite(observed):
                raise SupervisorChannelUnavailable('permit_invalid')
            age = self.clock() - observed
            if not 0 <= age < TTL_SECONDS:
                raise SupervisorChannelUnavailable('permit_expired')
            return value
        except SupervisorChannelUnavailable:
            raise
        except (OSError, ValueError, TypeError) as exc:
            raise SupervisorChannelUnavailable('permit_unreadable') from exc
