"""Bound repair work by unchanged task evidence, rather than task lifetime.

The journal belongs to the original operation checkpoint. Model wording, review
tokens, worker epochs and retry timers are not progress. New accepted input,
contract revisions and actual execution receipts are. Exhaustion preserves the
task and receipts for a reviewed continuation; it never approves an answer.
"""
from copy import deepcopy
import hashlib
import json
import re


KEY = 'runtime_backedges'
CODE = 'RUNTIME_RECONCILIATION_REQUIRED'
RECONCILE_AT = 3
SAME_FAILURE_LIMIT = 6
REVISION_FAILURE_LIMIT = 12


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(',', ':'), default=str).encode('utf-8')).hexdigest()


def _content_hashes(value):
    # result_sha256/receipt_sha256 hash envelopes containing execution IDs,
    # clocks, PID and usage. They are explicitly not stable content evidence.
    fields = ('sha256', 'content_sha256', 'file_hash', 'source_sha256',
        'stdout_sha256', 'stderr_sha256', 'new_sha256', 'before_sha256', 'after_sha256')
    return {key: value[key].lower() for key in fields
        if isinstance(value.get(key), str) and re.fullmatch(r'[0-9a-fA-F]{64}', value[key])}


def _tool_material(row):
    """Project semantic evidence, never the identity of a new attempt.

    Failed/no-effect/UNKNOWN attempts remain in the original checkpoint but
    cannot mint new repair budgets. Successful repeated reads are a set of
    observations; a new page/content hash adds material, a new PID does not.
    """
    if (row.get('status') != 'ok' or str(row.get('side_effect_state') or '').upper() in {
            'UNKNOWN', 'CONFIRMED_NOT_APPLIED', 'CONFIRMED_NO_EFFECT', 'NOT_DISPATCHED', 'NOT_APPLIED'}
            or str(row.get('receipt_outcome') or '').lower() in {
                'failed', 'unknown', 'confirmed_not_applied', 'not_applied', 'not_executed', 'skipped'}):
        return None
    tool = row.get('canonical_tool_id') or row.get('tool_id')
    if tool in {'conversation.progress_intent', 'continuation.resume'}:
        return None
    observations = []
    for receipt in row.get('receipts') or []:
        if not isinstance(receipt, dict):
            continue
        if (tool == 'memory.retrieve' and receipt.get('kind') == 'read_observation'
                and receipt.get('observation_scope') == 'empty_archive_page'):
            continue
        hashes = _content_hashes(receipt)
        if hashes and receipt.get('outcome') in {None, 'success', 'completed', 'observed'}:
            observations.append({**hashes, **{key: deepcopy(receipt[key]) for key in (
                'kind', 'intent', 'outcome', 'path', 'source_artifact', 'exit_code',
                'argv_sha256', 'cwd_sha256', 'deleted', 'existed') if key in receipt}})
    # Some adapters persist a content manifest without the full receipt. Only
    # explicitly content-bound fields are usable, never its envelope digests.
    manifest = row.get('receipt_manifest') or {}
    if isinstance(manifest, dict) and (hashes := _content_hashes(manifest)):
        observations.append(hashes)
    cas = row.get('workspace_cas') or {}
    if isinstance(cas, dict):
        hashes = _content_hashes(cas)
        if hashes:
            observations.append({'workspace_cas': {**hashes, **{key: deepcopy(cas[key])
                for key in ('operation', 'path') if key in cas}}})
    for snapshot in row.get('snapshot_refs') or []:
        if isinstance(snapshot, dict) and (hashes := _content_hashes(snapshot)):
            observations.append({'snapshot': {**hashes, **{key: deepcopy(snapshot[key])
                for key in ('kind', 'path') if key in snapshot}}})
    references = sorted({ref for ref in row.get('evidence_refs') or [] if isinstance(ref, str)
        and (re.fullmatch(r'artifact:[A-Za-z0-9_.:/-]+', ref)
             or re.fullmatch(r'(?:file|workspace_listing):sha256:[0-9a-f]{64}', ref))})
    if not observations and not references:
        return None
    # Argument identity scopes a real observation; arguments without successful
    # content/effect evidence cannot create progress by themselves.
    arguments = row.get('argument_manifest') or {}
    arguments = arguments if isinstance(arguments, dict) else {}
    arguments = {key: deepcopy(arguments[key]) for key in (
        'path', 'argv', 'cwd', 'source_artifact_sha256') if key in arguments}
    return {'tool': tool, 'arguments': arguments,
        'observations': sorted({_hash(value) for value in observations}), 'references': references}


def revision(body, completed_tools, contract_revision=None):
    """Ignore unadopted group chatter and ownership/clock-only changes."""
    projection = body.get('_qq_effective_input') or {}
    inputs = []
    for row in [projection.get('root_input'), *(projection.get('accepted_inputs') or [])]:
        if not isinstance(row, dict):
            continue
        envelope = row.get('envelope') or {}
        inputs.append({key: deepcopy(row[key]) for key in (
            'source_handle_id', 'authored_text', 'message_kinds') if key in row} | {
            'envelope': {key: deepcopy(envelope[key]) for key in (
                'sender_qq', 'group', 'message_id', 'reply_to', 'media_artifacts') if key in envelope}})
    facts = sorted({_hash(material) for row in completed_tools if isinstance(row, dict)
        and (material := _tool_material(row)) is not None})
    return _hash({'message': body.get('message'), 'inputs': inputs,
        'envelope': {key: deepcopy((body.get('envelope') or {})[key]) for key in (
            'sender_qq', 'group', 'message_id', 'reply_to', 'archive_id')
            if key in (body.get('envelope') or {})},
        'delivery': body.get('_delivery_contract'), 'contract_revision': contract_revision,
        'execution_receipts': facts})


def observe(progress, body, completed_tools, diagnostic, *, owner, contract_revision=None):
    """Return continue/reconcile/hold for one real rejected transition.

    A distinct observed receipt is acknowledged once. Replaying the same stale
    diagnostic does not manufacture a revision or erase the repair budget.
    """
    old = progress.get(KEY) or {}
    contract = contract_revision if contract_revision is not None else old.get('contract_revision')
    material = revision(body, completed_tools, contract)
    receipts = sorted({_hash({key: row.get(key) for key in (
        'text', 'message_ids', 'in_response_to')})
        for row in diagnostic.get('newly_visible_replies') or [] if isinstance(row, dict)})
    known = set(old.get('acknowledged_receipts') or [])
    newly_acknowledged = set(receipts) - known
    known.update(receipts)
    changed = old.get('material_revision') != material or bool(newly_acknowledged)
    counts = {} if changed else dict(old.get('failures') or {})
    # Free-form reasons and draft hashes are proposals, not independent defects.
    defect = _hash({'owner': owner, 'code': diagnostic.get('code'),
        'field': diagnostic.get('field'), 'criterion': diagnostic.get('criterion_id')})
    counts[defect] = int(counts.get(defect, 0)) + 1
    total = 1 if changed else int(old.get('revision_backedges', 0)) + 1
    repeated = counts[defect]
    action = ('hold' if repeated >= SAME_FAILURE_LIMIT or total >= REVISION_FAILURE_LIMIT else
        'reconcile' if repeated == RECONCILE_AT or total == SAME_FAILURE_LIMIT else 'continue')
    state = {'schema': 'runtime.backedges.v1', 'material_revision': material,
        'contract_revision': contract, 'revision_backedges': total,
        'lifetime_backedges': int(old.get('lifetime_backedges', 0)) + 1,
        'failures': counts, 'acknowledged_receipts': sorted(known),
        'last_owner': owner, 'last_code': diagnostic.get('code'),
        'action': action, 'automatic_approval': False}
    progress[KEY] = state
    return {'action': action, 'material_revision': material, 'same_defect_backedges': repeated,
        'revision_backedges': total, 'material_progress': changed,
        'new_receipts_acknowledged': len(newly_acknowledged), 'owner': owner,
        'diagnostic_code': diagnostic.get('code'), 'automatic_approval': False}


def reconciliation_instruction(observation):
    return {'observation': observation,
        'required_action': 'Reconcile the current accepted request, original evidence catalog, '
            'frozen content contract and exact reviewer objection. Identify whether the defect '
            'belongs to preparation, expression, review protocol or source projection; correct '
            'that owner instead of changing correct facts to satisfy a broken projection. '
            'Use review_response with concrete original evidence to resolve or dispute the '
            'objection. Preserve all completed tool receipts and UNKNOWN effects. Do not repeat '
            'the same draft or introduce irrelevant tool work to reset this guard. No retry '
            'count authorizes approval, abandonment, invented completion or a different task.'}


def dependency_retry(error):
    """Actual availability waits use their existing owner and backoff policy."""
    # A timed-out/failed HTTP attempt may already be billed; probing it again
    # is paid work, not an independent cheap dependency observation.
    return error.get('code') in {'MODEL_BALANCE_EXHAUSTED', 'RESOURCE_BUDGET_PAUSED',
        'SUPERVISOR_CONTROL_UNAVAILABLE'}
