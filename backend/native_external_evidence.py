"""Authenticate external receipts against original task admission and effect rows."""
import json
from .generic_provider_owner import KINDS, _hash, admitted_provider_kind


def external_fact_verified(connection, handle_id, owner_scope, fact, *, admitted_activation_epoch=None,
                           allow_confirmed_failure=False):
    capability = fact.get('tool_id')
    receipts = fact.get('receipts')
    if capability not in KINDS or not isinstance(receipts, list) or not receipts:
        return False
    checkpoint = connection.execute('SELECT activation_epoch FROM runtime_checkpoints '
        'WHERE handle_id=? AND owner_scope=?', (handle_id, owner_scope)).fetchone()
    if checkpoint is None:
        return False
    epoch = checkpoint['activation_epoch'] if admitted_activation_epoch is None else admitted_activation_epoch
    if type(epoch) is not int or epoch < 1 or epoch > checkpoint['activation_epoch']:
        return False
    admissions = connection.execute("SELECT actor_id,payload_json FROM domain_events WHERE stream_id=? "
        "AND correlation_id=? AND event_type='generic.external_provider_admitted'",
        ('chain:' + handle_id, handle_id)).fetchall()
    seen = set()
    failed = allow_confirmed_failure and fact.get('status') == 'failed'
    for receipt in receipts:
        if not isinstance(receipt, dict) or not receipt.get('attempt_id') or receipt['attempt_id'] in seen:
            return False
        seen.add(receipt['attempt_id'])
        attempt = connection.execute('SELECT * FROM external_attempts WHERE attempt_id=? AND owner_scope=? '
            'AND capability=?', (receipt['attempt_id'], owner_scope, capability)).fetchone()
        if attempt is None:
            return False
        if failed:
            # The original external owner stores confirmed failures in
            # error_json and returns this exact minimal receipt. UNKNOWN has
            # a different durable status and cannot become a settled failure.
            error = json.loads(attempt['error_json'] or '{}')
            if (attempt['status'] != 'FAILED' or error.get('confirmed') is not True
                    or receipt != {'status': 'failed', 'attempt_id': attempt['attempt_id'], 'error': error}):
                return False
        elif (attempt['status'] != 'COMPLETED' or not attempt['receipt_json']
              or json.loads(attempt['receipt_json']) != receipt or receipt.get('status') != 'ok'
              or receipt.get('endpoint_id') != attempt['endpoint_id']):
            return False
        bound = False
        for admission in admissions:
            value = json.loads(admission['payload_json'])
            pin = value.get('provider_pin') or {}
            if (value.get('activation_epoch') != epoch
                    or value.get('idempotency_key_hash') != _hash(attempt['idempotency_key'])
                    or value.get('payload_hash') != attempt['payload_hash']
                    or pin.get('principal_scope') != owner_scope or pin.get('capability') != capability
                    or pin.get('principal_id') != admission['actor_id']
                    or pin.get('endpoint_id') != attempt['endpoint_id']
                    or (not failed and pin.get('version') != receipt.get('endpoint_version'))
                    or not admitted_provider_kind(capability, pin.get('kind'), pin.get('status'), pin.get('endpoint_id'))
                    or pin.get('launch_mode') == 'disabled'
                    or pin.get('fingerprint') != _hash({k:v for k,v in pin.items() if k != 'fingerprint'})):
                continue
            task = connection.execute('SELECT deployment_id FROM agent_tasks WHERE task_id=? AND owner_scope=?',
                (handle_id, owner_scope)).fetchone()
            if task is not None and pin.get('deployment_id') != task['deployment_id']:
                continue
            if pin.get('owner_scope') not in {owner_scope, 'deployment/' + str(pin.get('deployment_id'))}:
                continue
            bound = True
            break
        if not bound:
            return False
    return True
