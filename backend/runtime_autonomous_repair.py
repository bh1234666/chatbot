"""Change recovery strategy on the original durable operation, never approve it.

The backedge journal is retained. A worker gets one changed recovery activation
after a durable delay; restarting does not renew the unchanged-evidence budget.
"""
from datetime import datetime, timedelta, timezone
import json

KEY = 'autonomous_repair'
CODE = 'RUNTIME_AUTONOMOUS_REPAIR_REQUIRED'
VERSION = 'runtime.autonomous-repair.v1'
STRATEGIES = (
    ('reuse_candidate', 'Reuse the saved preparation/render candidate and successful tool receipts. '
        'Apply local representation normalization, then the original strict parser and review. '
        'Do not regenerate valid task content or repeat completed tools.'),
    ('compact_protocol_repair', 'Repair only the malformed response representation with the compact, '
        'tool-free protocol repair owner. Preserve its meaning and exact source bindings. '
        'Run the original parser and independent review; protocol repair never approves content.'),
    ('replan_from_receipts', 'Replan the remaining defective stage from the accepted request and original '
        'successful receipts. Identify and correct the failing preparation, expression or source '
        'projection. Use a different method, preserving valid work; never repeat an uncertain effect.'),
)


def advance(checkpoint, progress, error, *, now=None):
    """Persist the next strategy; no task input, receipt or budget is rewritten."""
    from .runtime_backedges import KEY as BACKEDGES
    previous = progress.get(KEY) or (checkpoint.get('progress_state') or {}).get(KEY) or {}
    attempt = int(previous.get('attempt', 0)) + 1
    index = (attempt - 1) % len(STRATEGIES)
    name, instruction = STRATEGIES[index]
    delay = min(300.0, 2.0 * 2 ** min(8, attempt - 1))
    # Discovering that a local-only strategy has no candidate is a transition,
    # not another failed paid attempt. Move to its untried successor promptly;
    # a model/transport failure still retains the durable retry backoff.
    details = error.get('details') or {}
    local_transition = (error.get('code') == CODE
        and details.get('concrete_strategy_exhausted') is True
        and details.get('strategy') == previous.get('strategy') == 'compact_protocol_repair'
        and name == 'replan_from_receipts')
    if local_transition:
        delay = .05
    now = now or datetime.now(timezone.utc)
    journal = {'schema': VERSION, 'attempt': attempt, 'strategy': name,
        'strategy_index': index, 'strategy_version': 1,
        'material_revision': (progress.get(BACKEDGES) or {}).get('material_revision'),
        'original_error_code': error.get('code'), 'not_before': (now + timedelta(seconds=delay)).isoformat(),
        'automatic_approval': False, 'instruction': instruction,
        'local_strategy_transition': local_transition}
    progress[KEY] = journal
    checkpoint['progress_state'] = progress
    checkpoint['automatic_recovery_not_before'] = journal['not_before']
    checkpoint['retry'] = {'allowed': True, 'automatic': True, 'reason': CODE}
    transcript = list(checkpoint.get('messages') or [])
    # Replace our own strategy guidance only; original task messages stay intact.
    transcript = [row for row in transcript if not (row.get('role') == 'system'
        and isinstance(row.get('content'), str) and '"runtime_autonomous_repair"' in row['content'])]
    transcript.append({'role': 'system', 'content': json.dumps({'runtime_autonomous_repair': {
        **journal, 'instruction': instruction + ' Continue the same unfinished task automatically. '
        'A retry count is not permission, evidence, success or user cancellation. '
        'Retain UNKNOWN fences and all resource/financial limits.'}}, ensure_ascii=False)})
    checkpoint['messages'] = transcript
    return {**error, 'code': CODE, 'retryable': True, 'details': {
        **(error.get('details') or {}), 'original_error_code': error.get('code'),
        'automatic_recovery': True, 'task_preserved': True, 'repair_strategy': name,
        'repair_attempt': attempt, 'next_retry_at': journal['not_before']}}
