"""Authenticate settled attempts without claiming that an attempt succeeded."""
import json

from .native_tool_evidence import verified_tool_exchange


def _artifact(connection, owner_scope, reference):
    if not isinstance(reference, str) or not reference.startswith('artifact:'):
        return None
    return connection.execute(
        "SELECT a.*,m.parent_ref,m.transform FROM artifacts a JOIN artifact_projection p "
        "ON p.artifact_id=a.artifact_id AND p.owner_scope=a.owner_scope AND p.version=a.version "
        "AND p.blob_hash=a.blob_hash AND p.status='COMMITTED' "
        "LEFT JOIN artifact_metadata m ON m.artifact_id=a.artifact_id "
        "WHERE a.artifact_id=? AND a.owner_scope=? AND a.status='COMMITTED'",
        (reference[9:], owner_scope)).fetchone()


def _video_outputs(connection, handle_id, owner_scope, source_ref, source, content, receipts):
    """Bind this derivation's receipt, original video and current task outputs."""
    if (source is None or not str(source['media_type']).startswith('video/')
            or content.get('source_ref') != source_ref
            or content.get('source_version') != source['version']
            or content.get('source_hash') != source['blob_hash']):
        return None
    frames = content.get('frame_artifacts')
    audio = content.get('audio_artifact')
    if (not isinstance(frames, list) or len(frames) > 20
            or any(not isinstance(ref, str) or not ref.startswith('artifact:') for ref in frames)
            or audio is not None and (not isinstance(audio, str) or not audio.startswith('artifact:'))):
        return None
    refs = frames + ([audio] if audio is not None else [])
    if not refs or len(set(refs)) != len(refs) or len(receipts) != 1:
        return None
    receipt = receipts[0]
    expected = {'intent': 'media.video_extract', 'outcome': 'derived', 'operation_id': handle_id,
        'source_artifact': source_ref, 'source_version': source['version'],
        'source_sha256': source['blob_hash'], 'artifact_refs': refs,
        'sampling_window_seconds': content.get('sampling_window_seconds'),
        'frame_interval_seconds': content.get('frame_interval_seconds')}
    if not isinstance(receipt, dict) or any(receipt.get(key) != value for key, value in expected.items()):
        return None
    outputs = content.get('artifacts')
    if (not isinstance(outputs, list) or len(outputs) != len(refs)
            or any(not isinstance(item, dict) for item in outputs)
            or {item.get('artifact_ref') for item in outputs} != set(refs)):
        return None
    for ref in refs:
        kind = 'frames' if ref in frames else 'audio'
        artifact = _artifact(connection, owner_scope, ref)
        if (artifact is None or artifact['parent_ref'] != source_ref + '@' + str(source['version'])
                or artifact['media_type'] != ('image/jpeg' if kind == 'frames' else 'audio/wav')
                or artifact['transform'] != ('video_extract_' + kind + ':' + source_ref + '@'
                    + str(source['version']) + ':sha256:' + source['blob_hash'])):
            return None
        output = next(item for item in outputs if item['artifact_ref'] == ref)
        if any(output.get(key) != artifact[key] for key in ('blob_hash', 'size', 'media_type')):
            return None
    return set(refs)


def paired_read_result_verified(connection, handle_id, owner_scope, fact):
    """Use the original atomic owner, then authenticate actual Artifact refs.

    The dispatcher owns effect classification. Its read/derivation classes may
    report a known failed method without adding a success obligation. Processes,
    mutations and helpers still require their respective durable effect owner.
    """
    from backend.execution import ToolDispatcher
    if (fact.get('status') not in {'ok', 'failed', 'canceled'}
            or fact.get('side_effect_state') not in {'NOT_DISPATCHED', 'RECEIPT_PRESENT'}
            or fact.get('execution_id')
            or ToolDispatcher._tool_support_projection(fact.get('tool_id'))['effect_class']
                not in {'read_only', 'external_read', 'derived_artifact'}):
        return False
    exchange = verified_tool_exchange(connection, handle_id, owner_scope, fact)
    if exchange is None:
        return False
    raw = (exchange['call'].get('function') or {}).get('arguments')
    try:
        arguments = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return fact.get('status') != 'ok' and fact.get('side_effect_state') == 'NOT_DISPATCHED'
    if not isinstance(arguments, dict):
        return False
    source_ref = arguments.get('source_artifact')
    source = _artifact(connection, owner_scope, source_ref) if source_ref else None
    if source_ref and source is None:
        # A genuine rejected lookup can describe missing input, not success.
        return fact.get('status') != 'ok' and fact.get('side_effect_state') == 'NOT_DISPATCHED'
    for receipt in fact.get('receipts') or []:
        if not isinstance(receipt, dict):
            return False
        if receipt.get('source_sha256') and (source is None or source['blob_hash'] != receipt['source_sha256']):
            return False
        if receipt.get('attempt_id'):
            # A nested external provider effect still has its own admission
            # and durable receipt; the paired document result cannot replace it.
            from backend.native_external_evidence import external_fact_verified
            from .native_workgraph import NativeWorkGraphPort
            effect = connection.execute('SELECT capability FROM external_attempts WHERE attempt_id=? AND owner_scope=?',
                (receipt['attempt_id'], owner_scope)).fetchone()
            epoch = NativeWorkGraphPort._external_observation_epoch(connection, handle_id, owner_scope, fact)
            if effect is None or epoch is None or not external_fact_verified(connection, handle_id, owner_scope,
                    {**fact, 'tool_id': effect['capability'], 'receipts': [receipt], 'status': receipt.get('status')},
                    admitted_activation_epoch=epoch, allow_confirmed_failure=receipt.get('status') == 'failed'):
                return False
    content = exchange['result'].get('content') or {}
    video_refs = None
    if fact.get('tool_id') == 'media.video_extract' and (
            fact.get('status') == 'ok' or content.get('frame_artifacts') or content.get('audio_artifact')):
        video_refs = _video_outputs(connection, handle_id, owner_scope, source_ref, source, content,
                                    fact.get('receipts') or [])
        if video_refs is None:
            return False
    refs = set(item['artifact_ref'] for item in exchange['projection'].get('artifacts') or []
               if isinstance(item, dict) and isinstance(item.get('artifact_ref'), str))
    refs.update(video_refs or ())
    for key in ('text_artifact', 'audio_artifact', 'binary_artifact', 'artifact_ref'):
        if isinstance(content.get(key), str):
            refs.add(content[key])
    for ref in refs:
        artifact = _artifact(connection, owner_scope, ref)
        if artifact is None:
            return False
        if (source_ref and ref != source_ref
                and ToolDispatcher._tool_support_projection(fact['tool_id'])['effect_class'] == 'derived_artifact'
                and artifact['parent_ref'] != source_ref and not (video_refs is not None and ref in video_refs)):
            return False
        for item in exchange['projection'].get('artifacts') or []:
            if isinstance(item, dict) and item.get('artifact_ref') == ref and any(
                    item.get(key) is not None and item[key] != artifact[key]
                    for key in ('blob_hash', 'size', 'media_type')):
                return False
    return True


def authorization_terminal_verified(connection, handle_id, owner_scope, observed):
    """Only the original never-granted authorization owner proves no dispatch."""
    fact = observed.get('fact') or {}
    if (fact.get('status') != 'waiting' or fact.get('side_effect_state') != 'NOT_DISPATCHED'
            or fact.get('execution_id') or fact.get('receipts')
            or fact.get('error_code') != 'PROCESS_AUTHORIZATION_PENDING'):
        return False
    exchange = verified_tool_exchange(connection, handle_id, owner_scope, fact)
    if exchange is None:
        return False
    rows = connection.execute('SELECT * FROM process_authorization_requests WHERE handle_id=? AND owner_scope=? '
        'AND tool_call_id=?', (handle_id, owner_scope, fact.get('call_id'))).fetchall()
    if len(rows) != 1:
        return False
    request = rows[0]
    if (request['status'] not in {'EXPIRED', 'REJECTED', 'CANCELED'}
            or any(request[key] for key in ('approval_id', 'grant_id', 'lease_id'))
            or json.loads(request['tool_call_json']) != exchange['call']):
        return False
    event = connection.execute("SELECT payload_json FROM domain_events WHERE stream_id=? AND event_type=?",
        ('authorization:' + request['request_id'], 'process.authorization_' + request['status'].lower())).fetchone()
    if event is None or any(json.loads(event[0]).get(key) != value for key, value in
            {'request_id': request['request_id'], 'handle_id': handle_id}.items()):
        return False
    # No approval/grant ever issued, and no execution with this call's original
    # idempotency key may have escaped the authorization boundary.
    from backend.domain import digest
    rows = connection.execute('SELECT idempotency_key FROM tool_executions WHERE handle_id=? AND owner_scope=?',
        (handle_id, owner_scope)).fetchall()
    key_hash = (fact.get('argument_manifest') or {}).get('idempotency_key_sha256')
    return bool(key_hash) and all(digest(row[0]) != key_hash for row in rows)
