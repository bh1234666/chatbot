"""Read-only, evidence-bound guidance; never rewrites or dispatches a call."""
import hashlib
import json
import re

SHA256 = re.compile(r'^[0-9a-fA-F]{64}$')


def repair_note(fact, exchange):
    """Use only the original runtime's pre-dispatch workspace errors.

    The caller authenticates the atomic exchange. Model-authored strings,
    subprocess output and arbitrary repair text cannot become new instructions.
    """
    if (fact.get('tool_id') != 'workspace.write' or fact.get('status') != 'failed'
            or fact.get('recovered') or not isinstance(exchange, dict)):
        return None
    result, call = exchange.get('result') or {}, exchange.get('call') or {}
    content = result.get('content') or {}
    if not isinstance(content, dict):
        return None
    error = content.get('error') or {}
    if not isinstance(error, dict):
        return None
    code = error.get('code')
    if (code not in {'WORKSPACE_EXPECTATION_REQUIRED', 'WORKSPACE_FILE_CONFLICT', 'IDEMPOTENCY_CONFLICT'}
            or code != fact.get('error_code') or result.get('status') != 'failed'
            or result.get('driver') != 'workspace-native'
            or result.get('side_effect_state') != 'NOT_DISPATCHED'
            or result.get('call_id') != fact.get('call_id')
            or result.get('attempt_id') != fact.get('attempt_id')
            or result.get('canonical_tool_id') != 'workspace.write'):
        return None
    try:
        arguments = json.loads((call.get('function') or {}).get('arguments') or '{}')
    except (TypeError, ValueError):
        return None
    if not isinstance(arguments, dict) or not isinstance(arguments.get('path'), str):
        return None
    path = arguments['path']
    # Paths are labels, not instructions. Do not suggest a different path.
    note = {'attempt_id':fact['attempt_id'], 'call_id':fact['call_id'],
        'tool_id':'workspace.write', 'path':path, 'error_code':code,
        'effect_of_this_attempt':'not_dispatched',
        'execution':'guidance_only; the model must choose and submit a new valid call',
        'call_identity_sha256':hashlib.sha256(json.dumps(arguments,sort_keys=True,
            ensure_ascii=False,separators=(',',':')).encode()).hexdigest()}
    if code == 'IDEMPOTENCY_CONFLICT':
        note['next_step'] = ('This key already identifies a different payload. Inspect the existing '
            'receipt/file if the outcome is unclear. Use a new key for a genuinely different '
            'request; an identical retry must preserve its original key and payload. '
            'Changing the key does not repair missing CAS fields.')
        return note
    details = error.get('details') or {}
    if not isinstance(details, dict) or details.get('path') != path:
        return None
    if code == 'WORKSPACE_FILE_CONFLICT':
        note['next_step'] = ('The file state changed. Inspect the current file and reconcile the '
            'intended edit with concurrent changes before deciding what to write. Never simply '
            'replace the expected hash with the new hash or recreate a deleted file.')
        return note
    expected_absent = arguments.get('expected_absent') is True
    expected_hash = arguments.get('expected_sha256')
    observed_hash = details.get('observed_sha256')
    if expected_absent and expected_hash is not None:
        note['next_step'] = ('Both CAS alternatives were supplied. Decide whether the intended '
            'operation is create or replace/delete, then supply exactly that alternative; '
            'do not infer permission to overwrite an existing file.')
    elif expected_hash is not None:
        note['next_step'] = ('A version was expected but the target is absent or the expectation '
            'is invalid. Inspect that discrepancy; do not silently convert the edit into create.')
    elif expected_absent and observed_hash is not None:
        note['next_step'] = ('The intended create found an existing file. Inspect it and reconcile '
            'the collision rather than converting the create into an overwrite.')
    elif observed_hash is None and details.get('expected_absent') is False:
        note['required_argument_edits'] = {'set':{'expected_absent':True}, 'remove':['expected_sha256']}
        note['next_step'] = ('The original owner observed this path absent. If create is still '
            'intended, explicitly include expected_absent=true and a fresh idempotency_key '
            'with the intended content. CAS will still reject a concurrent create. '
            'Changing only the idempotency_key repeats the same missing-field error.')
    elif isinstance(observed_hash,str) and SHA256.fullmatch(observed_hash):
        note['observed_sha256'] = observed_hash
        note['next_step'] = ('The target exists. Inspect its content and confirm the intended '
            'replacement before supplying this observed hash as expected_sha256 with a fresh '
            'key. CAS still rejects a later change; do not invent or auto-refresh the hash.')
    else:
        note['next_step'] = 'Inspect the original CAS error and choose the correct expectation; no safe automatic edit is inferred.'
    return note


def collect(tx, handle, owner, facts, *, verify=None, byte_budget=6000):
    candidates = [f for f in facts if f.get('tool_id')=='workspace.write'
        and f.get('status')=='failed' and not f.get('recovered')
        and f.get('owner_scope')==owner and f.get('error_code') in
        {'WORKSPACE_EXPECTATION_REQUIRED','WORKSPACE_FILE_CONFLICT','IDEMPOTENCY_CONFLICT'}]
    notes, used, omitted = [], 0, 0
    if candidates and verify is None:
        from src.adapters.sqlite.v5_runtime.native_tool_evidence import verified_tool_exchange
        verify = verified_tool_exchange
    for fact in reversed(candidates):
        pair = verify(tx,handle,owner,fact)
        note = repair_note(fact,pair)
        if note is None:
            continue
        size = len(json.dumps(note,ensure_ascii=False).encode())
        if used+size > byte_budget:
            omitted += 1
            continue
        used += size
        notes.append(note)
    notes.reverse()
    return {'notes':notes, 'omitted_for_context_bytes':omitted,
        'authority':'Original tool availability, permissions, CAS, idempotency and completion checks still apply.'}
