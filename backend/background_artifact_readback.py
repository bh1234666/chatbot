"""Bounded file readback for the existing perception owner; no work admission.

Queued owner events pin the original actor and source revision. Every recall
reads the original Artifact owner again, so a manifest never owns copied text.
"""
from datetime import datetime, timezone
import json

from .domain import DomainFault, Principal, future


def capture_file_bindings(control, principal, snapshot):
    bindings = []
    if control is None:
        return bindings
    for item in snapshot.get('media') or []:
        if not isinstance(item, dict) or item.get('kind') != 'file':
            continue
        ref = item.get('artifact_ref')
        if not isinstance(ref, str) or not ref.startswith('artifact:'):
            continue
        try:
            row, _ = control.artifact(principal, ref[9:])
        except DomainFault:
            continue
        bindings.append({'artifact_ref': ref, 'version': row['version'],
            'content_hash': row['blob_hash'], 'byte_count': row['size'], 'media_type': row['media_type']})
    return bindings


def _authority(store, connection, job_id):
    row = connection.execute('SELECT * FROM qq_background_perception_jobs WHERE job_id=?', (job_id,)).fetchone()
    if (row is None or row['status'] not in {'RUNNING', 'COMPLETED'}
            or datetime.fromisoformat(row['expires_at']) <= datetime.now(timezone.utc)
            or not json.loads(row['configuration_json']).get('file_content_enabled')):
        raise LookupError('Background file observation is no longer active')
    event = connection.execute("SELECT actor_id,payload_json FROM domain_events "
        "WHERE stream_id=? AND event_type='dream.perception_queued' ORDER BY stream_seq LIMIT 1",
        ('dream-perception:' + job_id,)).fetchone()
    if event is None:
        raise LookupError('Original perception admission is unavailable')
    payload = json.loads(event['payload_json'])
    if any(payload.get(key) != row[key] for key in
            ('endpoint_id', 'bot_identity', 'group_id', 'archive_id', 'message_key')):
        raise LookupError('Original perception admission binding changed')
    actor = connection.execute('SELECT * FROM principals WHERE principal_id=? AND owner_scope=?',
        (event['actor_id'], row['owner_scope'])).fetchone()
    if actor is None or actor['status'] != 'ACTIVE':
        raise LookupError('Original perception actor is no longer active')
    permissions = tuple(json.loads(actor['capabilities_json']))
    if not {'artifact.read', 'system.operator'}.intersection(permissions):
        raise LookupError('Original perception actor cannot read artifacts')
    principal = Principal('perception-readback:' + job_id, actor['principal_id'], actor['principal_type'],
        actor['owner_scope'], permissions, '', future(1))
    bindings = {value['artifact_ref']: value for value in payload.get('file_content_bindings') or []
        if isinstance(value, dict) and value.get('artifact_ref') in (payload.get('artifact_refs') or [])}
    return principal, bindings


def _same_source(row, bound):
    return (row['version'], row['blob_hash'], row['size'], row['media_type']) == (
        bound['version'], bound['content_hash'], bound['byte_count'], bound['media_type'])


def _original_text_terminal(store, principal, bound):
    """Project exact original text-plan outcomes without scheduling or retrying."""
    from src.adapters.sqlite.v5_runtime.artifact_workflow import _proposal
    with store.connect() as connection:
        rows = connection.execute(
            "SELECT e.state,e.proposal_hash,e.step_summary_json,p.proposal_json "
            "FROM artifact_executions e JOIN plan_proposals p ON p.proposal_id=e.proposal_id "
            "WHERE p.artifact_id=? AND json_extract(p.proposal_json,'$.owner_scope')=? "
            "ORDER BY e.updated_at DESC LIMIT 33",
            (bound['artifact_ref'][9:], principal.owner_scope)).fetchall()
    if len(rows) > 32:
        return None  # A bounded view cannot prove all relevant attempts ended.
    states = []
    for row in rows:
        envelope = json.loads(row['proposal_json'])
        proposal = _proposal(envelope['proposal'])
        execution = json.loads(row['step_summary_json'])
        if (proposal.proposal_hash != row['proposal_hash']
                or execution.get('owner_scope') != principal.owner_scope
                or execution.get('proposal_hash') != row['proposal_hash']
                or execution.get('state') != row['state']
                or 'document_text' not in proposal.goal.desired_effects):
            continue
        refs = [ref for step in proposal.steps for ref in step.input_refs]
        if not refs or any((ref.artifact_id, ref.owner_scope, ref.revision, ref.content_hash, ref.size_bytes) != (
                bound['artifact_ref'][9:], principal.owner_scope, bound['version'],
                'sha256:' + bound['content_hash'], bound['byte_count']) for ref in refs):
            continue
        states.append(row['state'])
    if not states or any(state not in {'FAILED', 'CANCELLED', 'PARTIAL', 'SUCCEEDED'} for state in states):
        return None
    state = ('partial' if 'PARTIAL' in states else 'unavailable' if 'SUCCEEDED' in states
             else 'failed' if 'FAILED' in states else 'canceled')
    return {'content_processed': False, 'content_processing_status': state,
            'content_processing_reason': 'ORIGINAL_ARTIFACT_TEXT_' + state.upper()}


def _read_file(store, control, principal, bound, *, include_text):
    source_id = bound['artifact_ref'][9:]
    source, _ = control.artifact(principal, source_id)
    if not _same_source(source, bound):
        raise LookupError('Original file revision changed')
    media = str(source['media_type']).lower().split(';', 1)[0].strip()
    identity = source_id
    completed_result = None
    if media not in {'text/plain', 'text/markdown', 'text/csv', 'text/tab-separated-values'}:
        if (media != 'application/pdf' and not media.startswith('image/')
                and not media.startswith('application/vnd.openxmlformats-officedocument.')):
            return {'content_processed': False, 'content_processing_status': 'unsupported',
                'content_processing_reason': 'BACKGROUND_FILE_MEDIA_UNSUPPORTED'}
        # Only a completed original transform with this exact source can supply
        # text. A metadata parent tag or a prepared derivation is not completion.
        with store.connect() as connection:
            rows = connection.execute("SELECT d.artifact_id,d.ref_json,e.execution_id,e.result_refs_json "
                "FROM artifact_derivations d JOIN artifact_transform_intents i ON i.intent_id=d.intent_id "
                "AND i.deployment_id=d.deployment_id AND i.owner_scope=d.owner_scope "
                "JOIN artifact_executions e ON e.execution_id=i.execution_id "
                "WHERE d.deployment_id=? AND d.owner_scope=? AND e.state='SUCCEEDED' "
                "AND EXISTS (SELECT 1 FROM json_each(d.ref_json,'$.parent_refs') p "
                "WHERE json_extract(p.value,'$.artifact_id')=?) ORDER BY d.created_at DESC LIMIT 16",
                (store.deployment_id, principal.owner_scope, source_id)).fetchall()
        identity = None
        from src.adapters.sqlite.artifact_derivation import artifact_ref
        for row in rows:
            ref = json.loads(row['ref_json'])
            parents = ref.get('parent_refs') or []
            if (ref.get('media_claims') != ['text/plain'] or len(parents) != 1
                    or parents[0].get('artifact_id') != source_id
                    or parents[0].get('revision') != bound['version']
                    or parents[0].get('content_hash') != 'sha256:' + bound['content_hash']
                    or artifact_ref(ref) not in tuple(artifact_ref(value) for value in json.loads(row['result_refs_json']))):
                continue
            identity = row['artifact_id']
            completed_result = (row['execution_id'], artifact_ref(ref))
            break
        if identity is None:
            terminal = _original_text_terminal(store, principal, bound)
            if terminal is not None:
                return terminal
            return {'content_processed': False, 'content_processing_status': 'waiting',
                'content_processing_reason': 'ORIGINAL_ARTIFACT_TEXT_PENDING'}
    output, _ = control.artifact(principal, identity)
    if output['size'] > 4 * 1024 * 1024:
        return {'content_processed': False, 'content_processing_status': 'unsupported',
            'content_processing_reason': 'BACKGROUND_FILE_READ_BOUND_EXCEEDED'}
    _, content = control.read_artifact(principal, identity)
    text = content.decode('utf-8-sig')
    # Recheck both originals after the blob read; a mutation during read cannot
    # turn an old snapshot into a current content observation.
    current, _ = control.artifact(principal, source_id)
    current_output, _ = control.artifact(principal, identity)
    if not _same_source(current, bound) or (current_output['blob_hash'], current_output['version']) != (
            output['blob_hash'], output['version']):
        raise LookupError('Artifact changed during file readback')
    if completed_result is not None:
        with store.connect() as connection:
            completion = connection.execute('SELECT state,result_refs_json FROM artifact_executions WHERE execution_id=?',
                (completed_result[0],)).fetchone()
        if (completion is None or completion['state'] != 'SUCCEEDED'
                or completed_result[1] not in tuple(artifact_ref(value) for value in json.loads(completion['result_refs_json']))):
            raise LookupError('Original Artifact completion changed during readback')
    return {'content_processed': True, 'content_processing_status': 'completed',
        'text_artifact_ref': 'artifact:' + identity, 'text_content_hash': output['blob_hash'],
        'text_truncated': len(text) > 4000, **({'text': text[:4000]} if include_text else {})}


def read_background_files(store, control, job_id, files, *, include_text=False):
    results = []
    with store._write_lock:
        try:
            with store.connect() as connection:
                principal, bindings = _authority(store, connection, job_id)
        except (LookupError, ValueError, KeyError, TypeError):
            principal, bindings = None, {}
        for item in files:
            if not isinstance(item, dict) or not item.get('content_processing_requested'):
                results.append(item)
                continue
            # Clear every previously sampled content field before current reads.
            clean = {key: value for key, value in item.items() if key in {
                'artifact_ref', 'name', 'media_type', 'content_processing_requested'}}
            state = {'content_processed': False, 'content_processing_status': 'unavailable',
                'content_processing_reason': 'ORIGINAL_FILE_AUTHORITY_UNAVAILABLE'}
            bound = bindings.get(item.get('artifact_ref'))
            if principal is not None and bound is not None and control is not None:
                try:
                    state = _read_file(store, control, principal, bound, include_text=include_text)
                    with store.connect() as connection:
                        after, after_bindings = _authority(store, connection, job_id)
                    if (after.principal_id != principal.principal_id or after_bindings != bindings):
                        raise LookupError('Original perception authority changed during readback')
                except (DomainFault, LookupError, ValueError, KeyError, TypeError):
                    state = {'content_processed': False, 'content_processing_status': 'unavailable',
                        'content_processing_reason': 'ORIGINAL_FILE_AUTHORITY_UNAVAILABLE'}
            elif str(item.get('media_type') or '').startswith(('audio/', 'video/')):
                state = {'content_processed': False, 'content_processing_status': 'unsupported',
                    'content_processing_reason': 'BACKGROUND_FILE_MEDIA_UNSUPPORTED'}
            results.append({**clean, **state})
    return results
