"""Authenticate image observations against the original persisted tool exchange."""
import hashlib
import json


def _hash(value, *, compact=False, sort=False):
    options = {'ensure_ascii': False, 'sort_keys': sort}
    if compact:
        options['separators'] = (',', ':')
    return hashlib.sha256(json.dumps(value, **options).encode('utf-8')).hexdigest()


def image_fact_observation(connection, handle_id, owner_scope, fact):
    """No new observation or effect: read the current publication snapshot.

    image.describe already returns its own receipt, so the common executor does
    not generate a read_observation receipt.  Its original call/result owner is
    Store.record_tool_exchange_compaction(retain_for_reference=True), including
    the paired source hash and milestone; an ok ToolFact alone is not proof.
    """
    if (fact.get('tool_id') != 'image.describe' or fact.get('status') != 'ok'
            or fact.get('owner_scope') != owner_scope or not fact.get('attempt_id')
            or not fact.get('call_id') or fact.get('side_effect_state') != 'RECEIPT_PRESENT'):
        return None
    contract = connection.execute('SELECT revision FROM task_contracts WHERE handle_id=? AND owner_scope=?',
                                  (handle_id, owner_scope)).fetchone()
    if contract is None or contract['revision'] != fact.get('contract_revision'):
        return None
    receipts = fact.get('receipts')
    if not isinstance(receipts, list) or len(receipts) != 1 or not isinstance(receipts[0], dict):
        return None
    receipt = receipts[0]
    ref = receipt.get('source_artifact')
    if (receipt.get('intent') != 'image.describe' or receipt.get('outcome') != 'observed'
            or not isinstance(ref, str) or not ref.startswith('artifact:')
            or not any(receipt.get(key) == 'completed' for key in ('vision_status', 'ocr_status'))):
        return None
    artifact = connection.execute(
        "SELECT a.blob_hash,a.media_type FROM artifacts a JOIN artifact_projection p "
        "ON p.artifact_id=a.artifact_id AND p.owner_scope=a.owner_scope AND p.version=a.version "
        "AND p.blob_hash=a.blob_hash AND p.status='COMMITTED' WHERE a.artifact_id=? "
        "AND a.owner_scope=? AND a.status='COMMITTED'", (ref[9:], owner_scope)).fetchone()
    if (artifact is None or artifact['blob_hash'] != receipt.get('source_sha256')
            or not str(artifact['media_type']).startswith('image/')):
        return None
    rows = connection.execute(
        'SELECT * FROM context_compactions WHERE handle_id=? AND owner_scope=? '
        "AND json_extract(result_json,'$.attempt_id')=? AND json_extract(result_json,'$.call_id')=?",
        (handle_id, owner_scope, fact['attempt_id'], fact['call_id'])).fetchall()
    matches = []
    for row in rows:
        try:
            call = json.loads(row['call_json'])
            result = json.loads(row['result_json'])
            projection = json.loads(row['projection_json'])
            if not all(isinstance(item, dict) for item in (call, result, projection)):
                continue
            function = call.get('function') or {}
            arguments = function.get('arguments')
            arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
            if (not isinstance(arguments, dict) or arguments.get('source_artifact') != ref
                    or call.get('id') != fact['call_id']
                    or projection.get('preparation_only') is not None
                    or projection.get('call_result_atomic') is not True
                    or projection.get('canonical_tool_id') != 'image.describe'
                    or result.get('canonical_tool_id') != 'image.describe'
                    or any(result.get(key) != fact.get(key) for key in
                        ('call_id', 'attempt_id', 'owner_scope', 'contract_revision', 'status',
                         'receipts', 'side_effect_state'))):
                continue
            pair_hash = _hash({'call': call, 'result': result}, compact=True)
            if (row['source_pair_hash'] != pair_hash or projection.get('source_pair_hash') != pair_hash
                    or projection.get('call_sha256') != _hash(call, sort=True)
                    or projection.get('result_sha256') != _hash(result, sort=True)):
                continue
            from backend.domain import Runtime
            if (fact.get('receipt_manifest') != Runtime._safe_receipt_manifest(result)
                    or fact.get('argument_manifest') != Runtime._safe_argument_manifest(call, result)):
                continue
            content = result.get('content') or {}
            if (content.get('source_ref') != ref or content.get('media_type') != artifact['media_type']
                    or content.get('source_status') != receipt.get('source_status')
                    or any((content.get(component) or {}).get('status') != receipt.get(component + '_status')
                           for component in ('vision', 'ocr'))):
                continue
            milestone = connection.execute(
                "SELECT 1 FROM domain_events WHERE stream_id=? AND correlation_id=? "
                "AND event_type='milestone.context_compaction' "
                "AND json_extract(payload_json,'$.compaction_id')=? "
                "AND json_extract(payload_json,'$.source_pair_hash')=? "
                "AND json_extract(payload_json,'$.call_result_atomic')=1 LIMIT 1",
                ('chain:' + handle_id, handle_id, row['compaction_id'], pair_hash)).fetchone()
            if milestone is not None:
                matches.append({'result': result, 'projection': projection})
        except (TypeError, ValueError, AttributeError):
            continue
    return matches[0] if len(matches) == 1 else None


def image_fact_verified(connection, handle_id, owner_scope, fact):
    return image_fact_observation(connection, handle_id, owner_scope, fact) is not None
