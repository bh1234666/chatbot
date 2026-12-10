"""Join an accepted R2 decision with its live, bounded R3 speech view.

Store only the scoped supply hash and decision ids in the checkpoint.
No copied speech and no promotion to an accepted user input or tool receipt.
"""
from copy import deepcopy
import json
from .qq_final_utterance import sha
from .qq_memory_source_supply import _owned, KIND
from src.application.context_sources import SOURCE_KEY

def review_links(prepared, messages, handle, owner, attribution):
    bound = prepared.get('memory_decision_binding')
    if not bound or not owner or bound.get('content_plan_sha256') != sha(prepared.get('content_plan')):
        return None
    turn = attribution.get('current_turn') or {}
    sender, group, archive = (turn.get(key) for key in ('sender_qq','group_id','archive_id'))
    if not all((sender,group,archive)):
        return None
    found = [m for m in messages if _owned(m,handle)]
    if len(found)!=1:
        return None
    marker=found[0][SOURCE_KEY]
    scope=marker.get('scope') or {}
    if (scope.get('handle_id')!=handle or scope.get('owner_scope')!=owner or scope.get('sender_qq')!=sender
            or (marker.get('reread') or {}).get('owner')!=KIND):
        return None
    block=json.loads(found[0]['content']).get('memory_source_supply')
    if not isinstance(block,dict) or sha([scope,block])!=bound['catalog_sha256']:
        return None
    accepted={r['source_ref']:r for r in bound['decisions'] if r['status'] in ('relevant','cancelled')}
    if not accepted:
        return None
    raw = {r['record_id']:r for r in attribution['request_context']['records']}
    history = {r['source_ref']:r for r in attribution['history'] if r.get('kind')=='participant_message'}
    decisions=[]; later=[]; skipped=False
    for row in block.get('records',[]):
        ref=row.get('source_ref')
        matched=accepted.get(ref)
        if not matched and row.get('selection')!='subsequent_same_author_speech':
            continue
        h=history.get(ref) or {}
        r=raw.get(h.get('record_id')) or {}
        if (row.get('sender_qq')!=sender or row.get('group_id')!=group or row.get('archive_id')!=archive
                or row.get('valid_for_action') is False or not row.get('source_sha256') or not row.get('message_id')
                or r.get('kind')!='participant_message' or r.get('speaker_qq')!=sender
                or r.get('message_ids')!=[str(row['message_id'])] or r.get('text')!=row.get('text')
                or h.get('text')!=r['text'] or (h.get('speaker') or {}).get('qq')!=sender):
            skipped=True
            continue
        if matched:
            decisions.append({'record_id':r['record_id'],'status':matched['status'],'point_ids':deepcopy(matched['point_ids'])})
        else:
            later.append(r['record_id'])
    if not decisions:
        return None
    return {'decisions':decisions,'later_same_author_record_ids':later,
        'partial_history':bool(skipped or block.get('omitted_for_budget') or
            any(p.get('has_more') for p in block.get('pages',[])) or
            any(r.get('text_truncated') for r in block.get('records',[]))),
        'scope':'Historical speech only. Later speech may be unrelated or cancel an earlier request. '
                'A decision is the preparer\'s interpretation, not evidence of completion, current state or permission to act.'}
