"""Lexical observations inform the model; they do not declare user obligations.

The in-process delivery type distinguishes the Runtime producer from plain
caller/API dictionaries. Serialized markers alone never prove that provenance.
"""
from copy import deepcopy
import json
import re


SCHEMA = 'runtime.lexical-completion-advice.v1'
ORIGIN = {'schema': SCHEMA, 'producer': 'runtime_lexical_inference', 'role': 'advisory'}


class InferredDelivery(dict):
    """Only the Runtime's lexical producer constructs this transient type."""


def inferred_delivery(value):
    return InferredDelivery({**value, 'inference': deepcopy(ORIGIN)})


def is_advisory(criterion):
    return criterion.get('advisory_origin') == ORIGIN


def known_implicit_attempt_closed(fact):
    """Known failure is feedback, not success; caller must verify owner evidence.

    This pure classification grants no authenticity. Store/native owners still
    verify the original invocation, receipts and absence of unresolved effects.
    """
    if (fact.get('contract_requirement') != 'implicit'
            or fact.get('status') not in {'failed', 'canceled'}):
        return False
    state = fact.get('side_effect_state')
    receipts = fact.get('receipts') or []
    if state == 'NOT_DISPATCHED':
        return not fact.get('execution_id') and not receipts
    if state != 'RECEIPT_PRESENT' or not receipts:
        return False
    def unsettled(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if (key in {'status', 'outcome', 'side_effect_state'} and isinstance(item, str)
                        and item.casefold() in {'unknown', 'dispatched', 'pending', 'running', 'waiting', 'intent', 'lost'}):
                    return True
                if isinstance(item, (dict, list)) and unsettled(item):
                    return True
        elif isinstance(value, list):
            return any(unsettled(item) for item in value)
        return False
    terminal = {'failed', 'failure', 'canceled', 'cancelled', 'completed', 'success', 'ok',
                'denied', 'rejected', 'aborted', 'terminated'}
    return (all(isinstance(receipt, dict) and any(
                str(receipt.get(key) or '').casefold() in terminal for key in ('status', 'outcome'))
                for receipt in receipts) and not unsettled(receipts))


def as_advice(criteria, *, explicit_ids=()):
    result = deepcopy(criteria)
    for criterion in result:
        key = criterion['id']
        if key in explicit_ids or key in {'non_empty_output', 'exact_output'}:
            continue
        if key == 'required_tool_receipts':
            hint = int(criterion.get('minimum_successful_count') or 0)
            if hint:
                criterion['advisory_minimum_successful_count'] = hint
            criterion['minimum_successful_count'] = 0
            criterion['advisory_attempts_origin'] = deepcopy(ORIGIN)
            # Receipt authenticity remains hard even when no tool was required.
            continue
        criterion['advisory_origin'] = deepcopy(ORIGIN)
    return result


def delivery_criteria(delivery, *, inferred=False):
    from .deliverable_contract import creation_criteria
    delivery = delivery if isinstance(delivery, dict) else {}
    criteria = [{'id': 'non_empty_output', 'kind': 'deterministic'},
                {'id': 'required_tool_receipts', 'kind': 'deterministic',
                 'minimum_successful_count': int(delivery.get('tools_required') is True)}]
    for flag, key in [('execution_requested', 'requested_execution_succeeded'),
                      ('verification_requested', 'project_verification_passed'),
                      ('image_output_requested', 'image_output_committed')]:
        if delivery.get(flag) is True:
            item = {'id': key, 'kind': 'deterministic'}
            if key == 'project_verification_passed':
                item['command_requirements'] = []
            criteria.append(item)
    if (delivery.get('downloadable_artifact_requested') is True
            or delivery.get('workspace_write_requested') is True and delivery.get('channel') == 'qq'):
        criteria.append({'id': 'downloadable_artifact_committed', 'kind': 'deterministic'})
    criteria.extend(creation_criteria(delivery))
    return as_advice(criteria) if inferred else criteria


def chat_criteria(body, *, legacy=False):
    """Keep exact old inference available solely to identify its owned history."""
    from .domain import (affirmative_request_text, project_task_intent,
                         requested_project_verifications, runtime_authored_text)
    delivery = body.get('_delivery_contract') if isinstance(body.get('_delivery_contract'), dict) else {}
    criteria = delivery_criteria(delivery)
    if body.get('contract_profile') == 'conversation_chain':
        criteria = [item for item in criteria if item['id'] != 'required_tool_receipts']
    message = str(body.get('message') or '')
    intent = message.lower()
    mutation, verification = project_task_intent(runtime_authored_text(body))
    if body.get('project_id') and mutation:
        criteria.append({'id': 'project_changed', 'kind': 'deterministic',
                         'evidence_policy': 'material_non_diagnostic_workspace_diff'})
    # create_chat historically added the verification predicate only for a project.
    criteria = [item for item in criteria if item['id'] != 'project_verification_passed']
    if body.get('project_id') and (verification or delivery.get('verification_requested') is True):
        criteria.append({'id': 'project_verification_passed', 'kind': 'deterministic',
                         'command_requirements': list(requested_project_verifications(message))})
    if body.get('attachments'):
        explicit_ocr = bool(re.search(r'(?<![a-z])ocr(?![a-z])',
            affirmative_request_text(runtime_authored_text(body)).lower()))
        from .specialist_only_profile import forbidden_tool
        if explicit_ocr and not forbidden_tool('media.ocr'):
            criteria.append({'id': 'ocr_completed', 'kind': 'deterministic'})
        elif any(marker in intent for marker in ('图片', '图像', '附件', '文档', 'image', 'photo',
                '识别文字', '提取文字', '读取文字', '读出文字', 'read the text', 'extract text')):
            criteria.append({'id': 'artifact_inspected', 'kind': 'deterministic'})
    from .specialist_only_profile import forbidden_tool
    if not forbidden_tool('speech.tts') and body.get('tts_capability_ready') is True and any(marker in intent for marker in (
            '合成为语音', '合成语音', '转成语音', '转换为语音', '文字转语音',
            'text to speech', 'text-to-speech', 'tts')):
        criteria.append({'id': 'audio_synthesized', 'kind': 'deterministic'})
    if any(marker in intent for marker in ('编译产物双运行验收', '编译产物协议验收', 'compiler artifact acceptance')):
        criteria.extend([{'id': 'committed_executable_artifact', 'kind': 'deterministic'},
                         {'id': 'verified_execution_receipt', 'kind': 'deterministic'}])
    if legacy:
        return criteria
    explicit_ids = (() if isinstance(delivery, InferredDelivery) else
                    {item['id'] for item in delivery_criteria(delivery)})
    return as_advice(criteria, explicit_ids=explicit_ids)


def _same_criteria(left, right):
    """Ordering changed between admission/ensure; predicates must be exact."""
    def normalized(items):
        return sorted(json.dumps(item, ensure_ascii=False, sort_keys=True) for item in items)
    return normalized(left) == normalized(right)


def _registered_qq_origin(connection, handle_id, owner_scope, body):
    """Prove the old internal producer through its original registered ingress.

    A checkpoint containing a dictionary is not enough: a plain API declaration
    can have exactly the same shape as Runtime inference.  Only the registered
    QQ path is migrated without a persisted producer marker.
    """
    envelope = body.get('envelope') or {}
    if body.get('channel') != 'qq' or not isinstance(envelope, dict):
        return False
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'qq_inbox' not in tables:
        return False
    inbox = connection.execute('SELECT endpoint_id,bot_identity,message_key FROM qq_inbox '
        'WHERE handle_id=? AND owner_scope=?', (handle_id, owner_scope)).fetchall()
    expected = (str(envelope.get('endpoint_id') or ''), str(envelope.get('bot_identity') or ''),
                str(envelope.get('message_id') or ''))
    if not all(expected) or len(inbox) != 1 or tuple(str(inbox[0][key]) for key in (
            'endpoint_id', 'bot_identity', 'message_key')) != expected:
        return False
    for row in connection.execute("SELECT payload_json FROM domain_events WHERE correlation_id=? "
            "AND event_type='agent_runtime.task_admitted'", (handle_id,)):
        admission = json.loads(row[0]); source = admission.get('qq_admission') or {}
        if (admission.get('principal_registered') is True and admission.get('task_id') == handle_id
                and admission.get('owner_scope') == owner_scope
                and source.get('source_handle_id') == handle_id
                and source.get('client_message_id') == body.get('client_message_id')
                and source.get('decision_id') and source.get('source_sha256')):
            return True
    return False


def owned_legacy_inference(connection, handle_id, owner_scope, current, delivery):
    """Recognize an unrevised original Runtime checkpoint, never arbitrary criteria."""
    from .domain import Runtime
    if (current['revision'] != 1 or current['status'] != 'ACTIVE'
            or connection.execute("SELECT 1 FROM domain_events WHERE correlation_id=? "
                "AND event_type='contract.revised' LIMIT 1", (handle_id,)).fetchone()):
        return False
    row = connection.execute('SELECT c.checkpoint_json,o.kind,o.status FROM runtime_checkpoints c '
        'JOIN operations o ON o.handle_id=c.handle_id AND o.owner_scope=c.owner_scope '
        'WHERE c.handle_id=? AND c.owner_scope=?', (handle_id, owner_scope)).fetchone()
    if row is None or row['kind'] not in {'chat', 'qq.inbound', 'agent_runtime_task'} or row['status'] not in {
            'accepted', 'queued', 'running', 'waiting', 'partial'}:
        return False
    try:
        checkpoint = json.loads(row['checkpoint_json'])
        body = checkpoint.get('body') or {}
        saved = body.get('_delivery_contract')
        if (not isinstance(saved, dict) or saved != delivery
                or (checkpoint.get('principal') or {}).get('owner_scope') != owner_scope
                or any(key in body for key in ('criteria', 'declared_criteria', 'completion_criteria'))):
            return False
        generated = Runtime._delivery_contract(body)
        # Rules are explanatory prose, not obligation identity. Compare every
        # semantic field, reject unknown caller fields, and require an old marker.
        semantic = lambda value: {key: item for key, item in value.items() if key not in {'rules', 'inference'}}
        if semantic(saved) != semantic(generated):
            return False
        persisted = json.loads(current['criteria_json'])
        # A manually extended or exact-output contract cannot match either
        # complete original owner-generated predicate set.
        expected = [delivery_criteria(saved), chat_criteria(body, legacy=True)]
        # A marker supplied in a plain dictionary is not a producer proof.
        # Current stamped criteria are created by the owner; old unstamped
        # predicates additionally need their original registered QQ ingress.
        stamped = (saved.get('inference') == ORIGIN and any(
            (is_advisory(item) or item.get('advisory_attempts_origin') == ORIGIN)
            for item in persisted) and any(
            _same_criteria(persisted, as_advice(candidate)) for candidate in expected))
        # Native admission has its own server-owned execution binding. JSON
        # checkpoint round trips erase InferredDelivery's transient Python type;
        # recognize only this exact unrevised owner-generated predicate set.
        native = False
        if row['kind'] == 'agent_runtime_task' and saved.get('inference') == ORIGIN:
            binding = connection.execute("SELECT 1 FROM agent_task_execution_bindings "
                "WHERE task_id=? AND owner_scope=? AND execution_owner='native'",
                (handle_id,owner_scope)).fetchone()
            admission = connection.execute("SELECT payload_json FROM domain_events "
                "WHERE correlation_id=? AND event_type='agent_runtime.task_admitted'",
                (handle_id,)).fetchall()
            native = bool(binding and any(
                (json.loads(item[0]).get('task_id') == handle_id
                 and json.loads(item[0]).get('owner_scope') == owner_scope
                 and json.loads(item[0]).get('principal_registered') is True)
                for item in admission) and any(
                    _same_criteria(persisted,candidate) for candidate in expected))
        return stamped or native or (_registered_qq_origin(connection, handle_id, owner_scope, body)
            and any(_same_criteria(persisted, candidate) for candidate in expected))
    except (TypeError, ValueError, KeyError):
        return False


def merge_criteria(persisted, incoming, delivery, *, inferred):
    """New lexical advice cannot weaken an existing explicit predicate."""
    from .deliverable_contract import revise_creation_criteria
    result = deepcopy(persisted)
    by_id = {item['id']: item for item in result}
    for item in incoming:
        old = by_id.get(item['id'])
        if old is None:
            result.append(deepcopy(item)); by_id[item['id']] = result[-1]
        elif item['id'] == 'required_tool_receipts':
            old['minimum_successful_count'] = max(int(old.get('minimum_successful_count') or 0),
                                                  int(item.get('minimum_successful_count') or 0))
            if item.get('advisory_minimum_successful_count'):
                old['advisory_minimum_successful_count'] = item['advisory_minimum_successful_count']
            if not inferred:
                old.pop('advisory_attempts_origin', None)
        elif not inferred and is_advisory(old):
            old.pop('advisory_origin', None)
    if inferred:
        eligible = [item for item in result if is_advisory(item)]
        revised = as_advice(revise_creation_criteria(eligible, delivery or {}))
        for item in revised:
            if item['id'] not in by_id:
                result.append(item); by_id[item['id']] = item
            elif is_advisory(by_id[item['id']]):
                by_id[item['id']].update(item)
    else:
        result = revise_creation_criteria(result, delivery or {})
    return result


def mark_new_inference(previous, revised, delivery):
    """Interrupt owner marks only newly inferred predicates, not old declarations."""
    if not isinstance(delivery, InferredDelivery):
        return revised
    old_ids = {item['id'] for item in previous}
    return [as_advice([item])[0] if item['id'] not in old_ids else item for item in revised]
