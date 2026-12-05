"""Source checks for explicit QQ work inside the original input transaction."""
import hashlib
import json
from .domain import DomainFault, runtime_authored_text


def validate(store, connection, principal, handle_id, body):
    if not connection.in_transaction:
        raise ValueError('QQ native admission must join the original handoff transaction')
    proposal=body.get('_qq_execution_request')
    if (type(proposal) is not dict or set(proposal)!={'mode'} or type(proposal.get('mode')) is not str
            or proposal.get('mode') not in {'TASK','GOAL'}):
        raise DomainFault(422,'QQ_TASK_MODE_INVALID','validation','Explicit QQ work mode proposal is invalid')
    row=connection.execute('SELECT i.*,o.conversation_id,o.status operation_status,o.kind FROM qq_inbox i '
        'JOIN operations o ON o.handle_id=i.handle_id AND o.owner_scope=i.owner_scope WHERE i.handle_id=? AND i.owner_scope=?',
        (handle_id,principal.owner_scope)).fetchone()
    decision=connection.execute('SELECT * FROM qq_patrol_decisions WHERE handle_id=? AND owner_scope=?',
        (handle_id,principal.owner_scope)).fetchone()
    state=connection.execute('SELECT checkpoint_json FROM interrupt_handle_state WHERE handle_id=? AND owner_scope=?',
        (handle_id,principal.owner_scope)).fetchone()
    window=((json.loads(state[0]).get('interrupt_runtime') or {}).get('input_lifecycle') or {}) if state else {}
    admitted = window.get('admitted_principal') or {}
    if (admitted.get('principal_id') != principal.principal_id
            or admitted.get('principal_type') != principal.principal_type
            or admitted.get('owner_scope') != principal.owner_scope
            or set(admitted.get('capabilities') or []) != set(principal.capabilities)):
        raise DomainFault(403,'QQ_TASK_PRINCIPAL_INVALID','authorization','QQ work requires the original admitted principal')
    claim=body.get('_qq_input_claim') or {}
    if (row is None or row['kind']!='qq.inbound' or row['operation_status']!='accepted'
            or row['conversation_id']!=body.get('conversation_id') or body.get('channel')!='qq'
            or decision is None or decision['action']!='REPLY'
            or window.get('communication_role','work')!='work' or window.get('phase')!='EXECUTING'
            or window.get('activation_epoch')!=claim.get('activation_epoch')):
        raise DomainFault(409,'QQ_TASK_SOURCE_INVALID','concurrency','Explicit QQ work has no current accepted source')
    context=json.loads(decision['context_json']);fence=context.get('execution_request_fence') or {}
    if (context.get('execution_request')!=proposal or not all(fence.get(k)==claim.get(k)
            for k in ('activation_epoch','input_version','model_input_seq'))
            or (context.get('engagement_context') or {}).get('explicit_invite') is not True):
        raise DomainFault(409,'QQ_TASK_PROPOSAL_STALE','concurrency','QQ work proposal differs from the current addressed R2 decision')
    binding=window.get('binding') or {};payload=json.loads(row['payload_json'] or '{}')
    sender=str(payload.get('user_id') or (payload.get('sender') or {}).get('user_id') or '')
    if (payload.get('recalled') is True or sender!=str(decision['sender_qq'])
            or sender!=binding.get('participant_id') or str(row['bot_identity'])==sender
            or binding.get('endpoint_id')!=row['endpoint_id'] or binding.get('bot_identity')!=row['bot_identity']
            or binding.get('conversation_id')!=row['conversation_id']):
        raise DomainFault(403,'QQ_TASK_SOURCE_INVALID','authorization','QQ work participant source differs')
    from .qq_input_admission import replied_to_known_bot
    parts=payload.get('message') if isinstance(payload.get('message'),list) else []
    addressed={str((p.get('data') or {}).get('qq')) for p in parts if isinstance(p,dict) and p.get('type')=='at'}
    reply=next((str((p.get('data') or {}).get('id')) for p in parts if isinstance(p,dict) and p.get('type')=='reply'),None)
    group=str(payload.get('group_id') or '')
    if group:
        from .qq_input_admission import participation_binding
        endpoint = connection.execute('SELECT owner_scope,status,configuration_json FROM endpoints WHERE endpoint_id=?',
            (row['endpoint_id'],)).fetchone()
        participation = participation_binding(connection,row['endpoint_id'],group,endpoint['owner_scope']) if endpoint else None
        archive = connection.execute('SELECT owner_scope,status,persona_id FROM qq_archives WHERE archive_id=?',
            (binding.get('archive_id'),)).fetchone()
        if (binding.get('group_id') != group or endpoint is None or endpoint['status'] != 'PUBLISHED'
                or participation is None or participation['active_archive_id'] != binding.get('archive_id')
                or archive is None or archive['status'] != 'ACTIVE' or archive['owner_scope'] != participation['owner_scope']
                or archive['persona_id'] != participation['active_persona_id']
                or principal.owner_scope != f"{endpoint['owner_scope']}/qq:{row['endpoint_id']}:{row['bot_identity']}/group:{group}/archive:{binding.get('archive_id')}"):
            raise DomainFault(403,'QQ_TASK_BINDING_INVALID','authorization','QQ group Archive authorization changed before admission')
    if not group:
        from .qq_private_binding import resolve
        endpoint = connection.execute('SELECT owner_scope FROM endpoints WHERE endpoint_id=?',(row['endpoint_id'],)).fetchone()
        private = resolve(connection,row['endpoint_id'],endpoint['owner_scope'],sender) if endpoint else None
        if (private is None or private['active_archive_id'] != binding.get('archive_id')
                or binding.get('group_id') != '' or principal.principal_type != 'service'
                or principal.owner_scope != f"{endpoint['owner_scope']}/qq:{row['endpoint_id']}:{row['bot_identity']}/private:{sender}/archive:{binding.get('archive_id')}/participant:{sender}"):
            raise DomainFault(403,'QQ_PRIVATE_AUTHORIZATION_REQUIRED','authorization','Private native task requires its published Archive authorization')
    if group and str(row['bot_identity']) not in addressed and not replied_to_known_bot(store,row,reply,group):
        raise DomainFault(403,'QQ_TASK_NOT_ADDRESSED','authorization','Explicit QQ task requires its current bot-addressed source')
    route=window.get('communication_route') or {}
    if route and not (route.get('kind')=='MAILBOX' and route.get('intent')=='NEW_WORK' and route.get('state')=='WORK'):
        raise DomainFault(409,'QQ_TASK_COMMUNICATION_ONLY','concurrency','Communication source is not new work')
    objective=runtime_authored_text(body)
    from .qq_effective_input import project
    effective = project(connection, principal.owner_scope, handle_id, body, window=window)
    expected_client = f"qq:{row['endpoint_id']}:{row['bot_identity']}:{row['message_key']}"
    if (effective is None or objective != effective['task_authored_text'].strip()
            or body.get('client_message_id') != expected_client):
        raise DomainFault(409,'QQ_TASK_INPUT_INVALID','concurrency','QQ work objective differs from the original admitted sources')
    media = [item for item in payload.get('media') or [] if isinstance(item, dict)]
    media.extend((part.get('data') or {}) for part in parts if isinstance(part, dict)
        and part.get('type') in {'image','file','record','video'})
    source_refs = {item.get('artifact_ref') for item in media if item.get('artifact_ref')}
    refs = body.get('attachments')
    if refs is None:refs = []
    if type(refs) is not list or any(not isinstance(ref,str) or ref not in source_refs for ref in refs):
        raise DomainFault(403,'QQ_TASK_ATTACHMENT_INVALID','authorization','QQ native input reference has no original media source')
    if not isinstance(objective,str) or not objective.strip():
        raise DomainFault(422,'QQ_TASK_OBJECTIVE_INVALID','validation','Explicit work requires its accepted user objective')
    return {'mode':proposal['mode'],'objective':objective,'client_message_id':body['client_message_id'],
        'source_handle_id':handle_id,'decision_id':decision['decision_id'],'activation_epoch':claim['activation_epoch'],
        'source_sha256':hashlib.sha256(row['payload_json'].encode()).hexdigest()}
