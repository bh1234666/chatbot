"""A source-bound view of the existing review conversation, not an approval gate."""
from copy import deepcopy

REVIEWER_REPAIR_CODES = frozenset({'RENDER_PROTOCOL_INVALID', 'RENDER_ATTRIBUTION_REVIEW_INVALID',
    'RENDER_TOOL_REQUEST_REJECTED', 'RENDER_NOT_FINISHED', 'RENDER_LITERAL_CHANGED'})

def review_exchange(dialogue, prepared, escalation):
    """Link objections and preparation claims without declaring them resolved."""
    escalation = escalation or {}
    required = list(dict.fromkeys(escalation.get('required_review_ids') or []))
    rows = []
    for entry in dialogue or []:
        diagnostic = entry.get('diagnostic') or {}
        rows.append({'review_id': entry.get('review_id'),
            'input_sha256': entry.get('input_sha256'),
            'prepared_text_sha256': entry.get('prepared_text_sha256'),
            'lane': 'reviewer_repair' if diagnostic.get('code') in REVIEWER_REPAIR_CODES else 'content_review',
            'diagnostic': deepcopy(diagnostic),
            'preparation_response_to_prior_objections': deepcopy(entry.get('preparation_response')),
            'responds_to_review_ids': list(entry.get('responds_to_review_ids') or []),
            'requires_current_response': entry.get('review_id') in required})
    return {'schema': 'qq.review-exchange.v1', 'objections': rows,
        'current_input_sha256': prepared.get('input_sha256'),
        'current_prepared_text_sha256': prepared.get('text_sha256') or prepared.get('prepared_text_sha256'),
        'current_preparation_response': deepcopy(prepared.get('review_response')),
        'response_targets': required, 'review_token': escalation.get('review_token'),
        'automatic_approval': False,
        'response_is_verified_evidence': False,
        'instruction': 'Read the preparation response against its identified objections and original sources. '
            'A response is a claim to assess, not proof that an objection is resolved. Withdraw unsupported '
            'objections; fix reviewer protocol errors yourself. Keep actual unresolved content defects explicit.'}

def enrich_review_entry(entry, prepared):
    return {**entry, 'input_sha256': prepared.get('input_sha256'),
        'responds_to_review_ids': list((prepared.get('review_escalation') or {}).get('required_review_ids') or [])}
