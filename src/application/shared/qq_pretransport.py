"""Original QQ effect-ledger proof helpers; no queue, provider or execution loop."""
import json
from .qq_delivery import _hash


def native_pretransport_proof(tx, delivery_id, owner_scope):
    delivery = tx.execute('SELECT * FROM qq_deliveries WHERE delivery_id=? AND owner_scope=?',
                          (delivery_id, owner_scope)).fetchone()
    if delivery is None or delivery['authorization_source'] != 'native_conversation':
        return None
    parts = tx.execute('SELECT * FROM qq_delivery_parts WHERE delivery_id=? ORDER BY part_index',
                       (delivery_id,)).fetchall()
    if not parts or len(parts) != delivery['part_count']:
        return None
    pending, materials = [], []
    try:
        for index, part in enumerate(parts):
            payload = json.loads(part['payload_ref'])
            if part['part_index'] != index or part['payload_hash'] != _hash(payload):
                return None
            if not isinstance(payload.get('visible_text'), str) or not isinstance(payload.get('artifact_ids'), list):
                return None
            material = {k:v for k,v in payload.items() if k not in {'visible_text','artifact_ids'}}
            materials.append(json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(',', ':')))
            attempts = tx.execute('SELECT * FROM qq_delivery_attempts WHERE part_id=?', (part['part_id'],)).fetchall()
            if len(attempts) != 1:
                return None
            attempt = attempts[0]
            if (attempt['owner_scope'] != owner_scope or attempt['delivery_id'] != delivery_id
                    or attempt['endpoint_id'] != delivery['endpoint_id'] or attempt['attempt_no'] != 1
                    or attempt['business_key'] != f'{delivery_id}:{index}'):
                return None
            receipts = tx.execute('SELECT * FROM qq_delivery_receipts WHERE attempt_id=?', (attempt['attempt_id'],)).fetchall()
            if receipts:
                if (len(receipts) != 1 or receipts[0]['outcome'] != 'applied'
                        or receipts[0]['owner_scope'] != owner_scope
                        or attempt['status'] != 'APPLIED' or part['status'] != 'APPLIED'):
                    return None
                receipt = json.loads(receipts[0]['public_json'])
                if any(receipt.get(k) != attempt[k] for k in ('attempt_no','business_key','request_hash')):
                    return None
                continue
            if (attempt['status'] != 'INTENT' or attempt['dispatched_at'] is not None
                    or attempt['observed_at'] is not None or part['status'] != 'QUEUED'):
                return None
            outboxes = tx.execute('SELECT * FROM qq_outbox WHERE part_id=? AND attempt_no=?',
                                  (part['part_id'], attempt['attempt_no'])).fetchall()
            if len(outboxes) != 1:
                return None
            outbox = outboxes[0]
            if (outbox['owner_scope'] != owner_scope or outbox['delivery_id'] != delivery_id
                    or outbox['endpoint_id'] != delivery['endpoint_id']
                    or outbox['dispatched_at'] is not None or outbox['completed_at'] is not None):
                return None
            intents = tx.execute("SELECT public_json FROM qq_delivery_events WHERE attempt_id=? AND event_type='delivery.attempt.intent'",
                                 (attempt['attempt_id'],)).fetchall()
            if len(intents) != 1:
                return None
            intent = json.loads(intents[0][0])
            if (intent.get('source') != 'native_conversation' or intent.get('request_hash') != attempt['request_hash']
                    or intent.get('policy_ref') != delivery['policy_decision_ref']):
                return None
            fence = tx.execute('SELECT * FROM qq_delivery_transport_fences WHERE attempt_id=? AND attempt_no=?',
                               (attempt['attempt_id'], attempt['attempt_no'])).fetchone()
            if fence is not None:
                if (fence['state'] != 'PREPARED' or any(fence[k] is not None for k in
                        ('transport_started_at','acknowledged_at','proof_hash'))
                        or any(fence[k] != attempt[k] for k in ('attempt_id','attempt_no','owner_scope','endpoint_id','delivery_id','part_id','business_key','request_hash','provider_action'))
                        or fence['fencing_token'] != outbox['fencing_token']
                        or fence['target_hash'] != _hash([delivery['recipient_kind'],delivery['recipient_ref']])):
                    return None
            if outbox['status'] == 'READY':
                if any(outbox[k] is not None for k in ('claim_id','claimed_at','claim_owner','claim_expires_at')):
                    return None
                if fence is None:
                    if outbox['claim_epoch'] != 0 or outbox['fencing_token'] != 1:
                        return None
                else:
                    if fence['claim_id'] != '':
                        return None
                    rearmed = tx.execute("SELECT public_json FROM qq_delivery_events WHERE attempt_id=? AND event_type='delivery.native.pretransport_rearmed' ORDER BY occurred_at DESC LIMIT 1",
                                         (attempt['attempt_id'],)).fetchone()
                    if rearmed is None or json.loads(rearmed[0]).get('fencing_token') != outbox['fencing_token']:
                        return None
            elif outbox['status'] == 'CLAIMED':
                if fence is None or fence['claim_id'] != outbox['claim_id']:
                    return None
                claim = tx.execute('SELECT status,result_json FROM operations WHERE handle_id=? AND owner_scope=?',
                                   (outbox['claim_id'],owner_scope)).fetchone()
                if claim is None or claim['status'] != 'claimed':
                    return None
                facts = json.loads(claim['result_json'])
                if (facts.get('authorization_source') != 'native_conversation' or facts.get('operation') != 'dispatch'
                        or any(facts.get(k) != attempt[k] for k in ('attempt_id','attempt_no','request_hash'))
                        or any(facts.get(k) != outbox[k] for k in ('claim_id','claim_epoch','fencing_token','outbox_id'))
                        or facts.get('expires_at') != outbox['claim_expires_at']
                        or facts.get('dispatch_fence_id') != fence['dispatch_fence_id']):
                    return None
            else:
                return None
            pending.append({'attempt':dict(attempt),'outbox':dict(outbox),'fence':dict(fence) if fence else None})
    except (ValueError, TypeError, KeyError):
        return None
    if not pending or _hash(materials) != delivery['payload_hash']:
        return None
    return {'delivery':dict(delivery),'pending':pending}
