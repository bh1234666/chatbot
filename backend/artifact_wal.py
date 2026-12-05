"""Control-owned recovery of interrupted immutable Artifact metadata commits."""
from __future__ import annotations
import hashlib
import json
import re
from .domain import DomainFault, scope_contains, utc_now


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def reservation_snapshot(connection, reservation_id, owner_scope):
    row=connection.execute('SELECT * FROM artifact_writes WHERE reservation_id=? AND owner_scope=?',
        (reservation_id,owner_scope)).fetchone()
    if row is None:return None
    events=connection.execute("SELECT event_id,actor_id,payload_json FROM domain_events WHERE stream_id=? "
        "AND event_type='artifact.reserved' ORDER BY stream_seq",('artifact:'+row['artifact_id'],)).fetchall()
    if len(events)!=1:return {'write':dict(row),'reservation':None}
    return {'write':dict(row),'reservation':dict(events[0])}


def recovery_descriptor(snapshot):
    event=snapshot.get('reservation')
    if event is None:return None
    data=json.loads(event['payload_json'])
    value=data.get('recovery_descriptor')
    if not isinstance(value,dict) or data.get('recovery_descriptor_hash')!=fingerprint(value):return None
    return value


def is_direct_upload(descriptor):
    return (descriptor.get('derived') is False and descriptor.get('producer') == 'file.upload'
            and descriptor.get('parent_ref') is None and descriptor.get('transform') is None)


def _payload(descriptor):
    value = {key: descriptor[key] for key in ('artifact_id', 'owner_scope', 'blob_hash', 'size', 'media_type',
        'display_name', 'created_at', 'producer', 'parent_ref', 'transform', 'reservation_id', 'fencing_token')}
    value.update(version=1, status='COMMITTED', retention='scope_policy')
    return value


def _exact_committed(connection, snapshot, descriptor):
    row = snapshot['write']
    artifact = connection.execute('SELECT * FROM artifacts WHERE artifact_id=?', (row['artifact_id'],)).fetchone()
    metadata = connection.execute('SELECT * FROM artifact_metadata WHERE artifact_id=?', (row['artifact_id'],)).fetchone()
    events = connection.execute("SELECT actor_id,payload_json FROM domain_events WHERE stream_id=? "
        "AND event_type='artifact.committed'", ('artifact:' + row['artifact_id'],)).fetchall()
    expected = _payload(descriptor)
    return bool(row['status'] == 'COMMITTED' and row['actual_bytes'] == descriptor['size']
        and artifact is not None and all(artifact[key] == expected[key] for key in artifact.keys())
        and metadata is not None and all(metadata[key] == expected[key] for key in metadata.keys())
        and len(events) == 1 and events[0]['actor_id'] == descriptor['principal_id']
        and json.loads(events[0]['payload_json']) == expected)


def recover_write(control, connection, principal, snapshot, validate_fence):
    return commit_upload_write(control, connection, principal, snapshot, validate_fence, recovering=True)


def commit_upload_write(control, connection, principal, snapshot, validate_fence=None, *,
                        recovering=False, expected_descriptor=None):
    """One original Control metadata commit for writer and verified-blob recovery.

    A published immutable blob is a complete byte fact, not evidence of writer
    death. WRITING and ABANDONED may complete the same intent; its original writer
    adopts only that exact committed identity. No process liveness is inferred.
    """
    if not connection.in_transaction:
        raise RuntimeError('Artifact upload commit needs the original owner transaction')
    if validate_fence is not None: validate_fence()
    if snapshot is None: raise DomainFault(409, 'ARTIFACT_FENCED', 'concurrency', 'Artifact reservation is unavailable')
    row = snapshot['write']
    current = reservation_snapshot(connection, row['reservation_id'], row['owner_scope'])
    if current != snapshot: raise DomainFault(409, 'ARTIFACT_FENCED', 'concurrency', 'Artifact reservation changed')
    descriptor = recovery_descriptor(snapshot)
    if descriptor is None:
        if recovering: return {'state': 'RETAINED', 'reason': 'recovery_descriptor_unavailable'}
        raise DomainFault(409, 'ARTIFACT_RECOVERY_INVALID', 'storage', 'Original upload descriptor is unavailable')
    if expected_descriptor is not None and descriptor != expected_descriptor:
        raise DomainFault(409, 'ARTIFACT_RECOVERY_INVALID', 'storage', 'Original upload intent differs')
    if not is_direct_upload(descriptor):
        return {'state': 'RETAINED', 'reason': 'original_derived_owner_required' if descriptor.get('derived') is not False
                else 'original_business_owner_required'}
    required = {'schema', 'artifact_id', 'reservation_id', 'owner_scope', 'principal_id', 'blob_hash', 'size',
        'display_name', 'media_type', 'producer', 'parent_ref', 'transform', 'derived', 'fencing_token', 'created_at'}
    if set(descriptor) != required or descriptor['schema'] != 'control-artifact-recovery/v1':
        if recovering: return {'state': 'RETAINED', 'reason': 'recovery_descriptor_incomplete_or_unsupported'}
        raise DomainFault(409, 'ARTIFACT_RECOVERY_INVALID', 'storage', 'Artifact recovery descriptor is not exact')
    if (descriptor['artifact_id'] != row['artifact_id'] or descriptor['reservation_id'] != row['reservation_id']
            or descriptor['owner_scope'] != row['owner_scope'] or not scope_contains(principal.owner_scope, row['owner_scope'])
            or descriptor['fencing_token'] != row['fencing_token'] or descriptor['size'] != row['expected_bytes']
            or descriptor['created_at'] != row['created_at'] or descriptor['principal_id'] != snapshot['reservation']['actor_id']
            or not recovering and descriptor['principal_id'] != principal.principal_id):
        raise DomainFault(409, 'ARTIFACT_RECOVERY_INVALID', 'storage', 'Artifact upload identity differs')
    if recovering:
        original = connection.execute("SELECT * FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",
            (descriptor['principal_id'], row['owner_scope'])).fetchone()
        if original is None:
            raise DomainFault(403, 'ARTIFACT_RECOVERY_ACTOR_UNAVAILABLE', 'authorization', 'Original Artifact actor is inactive')
    digest, size, name = descriptor['blob_hash'], descriptor['size'], descriptor['display_name']
    if (not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest) or type(size) is not int
            or not 0 < size <= 64 * 1024 * 1024 or not isinstance(name, str) or not name
            or '/' in name or chr(92) in name or name in {'.', '..'}):
        raise DomainFault(409, 'ARTIFACT_RECOVERY_INVALID', 'storage', 'Artifact upload byte identity is invalid')
    try:
        control._verify_artifact_blob(digest, size)
    except DomainFault as exc:
        if recovering and exc.code in {'ARTIFACT_BLOB_UNAVAILABLE', 'ARTIFACT_HASH_MISMATCH'}:
            reason = 'immutable_upload_blob_unavailable' if exc.code == 'ARTIFACT_BLOB_UNAVAILABLE' else 'immutable_upload_blob_hash_mismatch'
            return {'state': 'RETAINED', 'reason': reason, 'error_code': exc.code}
        raise
    if validate_fence is not None: validate_fence()
    if row['status'] == 'COMMITTED':
        if _exact_committed(connection, snapshot, descriptor):
            return {'state': 'ADOPTED', 'artifact_id': row['artifact_id'], 'reservation_id': row['reservation_id']}
        raise DomainFault(409, 'ARTIFACT_RECOVERY_INVALID', 'storage', 'Committed upload differs from original intent')
    if row['status'] not in {'WRITING', 'ABANDONED'}:
        return {'state': 'RETAINED', 'reason': 'original_upload_terminal'}
    if connection.execute('SELECT 1 FROM artifacts WHERE artifact_id=?', (row['artifact_id'],)).fetchone():
        raise DomainFault(409, 'ARTIFACT_RECOVERY_INVALID', 'storage', 'Uncommitted upload has conflicting Artifact metadata')
    current_used, additional = control._artifact_disk_charge(connection, row['owner_scope'], digest, size)
    policy = connection.execute('SELECT data_json FROM resource_policy WHERE deployment_id=?',
        (control.store.deployment_id,)).fetchone()
    if policy is None or (additional and current_used + additional > int(json.loads(policy[0])['max_disk_mb']) * 1024 * 1024):
        raise DomainFault(403, 'ARTIFACT_QUOTA_EXCEEDED', 'resource', 'Artifact upload exceeds current disk quota')
    now, artifact_id = utc_now(), row['artifact_id']
    connection.execute('INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?,?)', (artifact_id, row['owner_scope'], 1,
        'COMMITTED', digest, size, descriptor['media_type'], name, row['created_at']))
    connection.execute('INSERT INTO artifact_metadata VALUES(?,?,?,?,?)', (artifact_id, descriptor['producer'],
        descriptor['parent_ref'], descriptor['transform'], 'scope_policy'))
    changed = connection.execute("UPDATE artifact_writes SET status='COMMITTED',actual_bytes=?,completed_at=? "
        'WHERE reservation_id=? AND owner_scope=? AND status=? AND fencing_token=?',
        (size, now, row['reservation_id'], row['owner_scope'], row['status'], row['fencing_token'])).rowcount
    if changed != 1: raise DomainFault(409, 'ARTIFACT_FENCED', 'concurrency', 'Artifact upload reservation changed')
    event_id = control.store._append_event(connection, 'artifact:' + artifact_id, 'artifact.committed',
        descriptor['principal_id'], _payload(descriptor), correlation_id=artifact_id)
    connection.execute('INSERT INTO artifact_projection VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
        artifact_id, row['owner_scope'], 1, 'COMMITTED', digest, size, descriptor['media_type'], name, row['created_at'],
        descriptor['producer'], descriptor['parent_ref'], descriptor['transform'], 'scope_policy', event_id))
    if recovering:
        control.store._append_event(connection, 'artifact:' + artifact_id, 'artifact.write_recovered', principal.principal_id,
            {'artifact_id': artifact_id, 'reservation_id': row['reservation_id'], 'original_actor_id': descriptor['principal_id'],
             'descriptor_hash': fingerprint(descriptor), 'blob_rewritten': False, 'from_status': row['status'],
             'basis': 'verified_immutable_upload_bytes'}, correlation_id=artifact_id)
    return {'state': 'RECOVERED' if recovering else 'COMMITTED', 'artifact_id': artifact_id,
            'reservation_id': row['reservation_id']}
