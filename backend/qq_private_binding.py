"""Read published endpoint authorization; this adapter owns no identity registry."""
import json


def validate_configuration(connection, owner_scope, config):
    archive_id=config.get('private_archive_id')
    if not archive_id:return
    from .domain import DomainFault
    archive=connection.execute('SELECT owner_scope,status FROM qq_archives WHERE archive_id=?',(archive_id,)).fetchone()
    if archive is None or archive['owner_scope']!=owner_scope or archive['status']!='ACTIVE':
        raise DomainFault(403,'QQ_PRIVATE_ARCHIVE_UNAUTHORIZED','authorization','私聊 Archive 必须属于当前账号且处于启用状态')


def resolve(connection, endpoint_id, endpoint_owner, sender):
    endpoint = connection.execute('SELECT owner_scope,status,configuration_json FROM endpoints WHERE endpoint_id=?',
        (endpoint_id,)).fetchone()
    if endpoint is None or endpoint['owner_scope'] != endpoint_owner or endpoint['status'] != 'PUBLISHED':
        return None
    config = json.loads(endpoint['configuration_json'])
    archive_id = config.get('private_archive_id')
    allowed = config.get('allowed_private_users')
    if (not isinstance(archive_id,str) or not archive_id or type(allowed) is not list
            or str(sender) not in {str(item) for item in allowed}):
        return None
    archive = connection.execute('SELECT archive_id,owner_scope,status FROM qq_archives WHERE archive_id=?',
        (archive_id,)).fetchone()
    if archive is None or archive['owner_scope'] != endpoint_owner or archive['status'] != 'ACTIVE':
        return None
    return {'active_archive_id':archive_id,'endpoint_id':endpoint_id,'private_user_id':str(sender)}


def reply_binding(connection, endpoint_id, endpoint_owner, sender):
    """A callback participant may receive conversation text without task authority."""
    endpoint = connection.execute('SELECT owner_scope,status,configuration_json FROM endpoints WHERE endpoint_id=?',
        (endpoint_id,)).fetchone()
    if endpoint is None or endpoint['owner_scope'] != endpoint_owner or endpoint['status'] != 'PUBLISHED':
        return None
    config = json.loads(endpoint['configuration_json']);allowed = config.get('allowed_private_users') or []
    if allowed and str(sender) not in {str(item) for item in allowed}:
        return None
    return resolve(connection,endpoint_id,endpoint_owner,sender) or {
        'active_archive_id':None,'endpoint_id':endpoint_id,'private_user_id':str(sender)}


def execution_admission_facts(requested_mode):
    """Facts for original R3 expression; never a prewritten visible response."""
    return {
        'code':'QQ_PRIVATE_EXECUTION_CONFIGURATION_REQUIRED',
        'requested_mode':requested_mode,
        'native_task_created':False,
        'execution_authorized':False,
        'reason':'No published private Archive authorization binds this participant.',
        'configuration_requirements':{
            'owner':'endpoint administrator',
            'private_archive_id':'ACTIVE Archive owned by the endpoint owner',
            'allowed_private_users':'explicitly includes the current QQ sender',
            'endpoint_status':'validate and publish after configuration'},
        'next_action':'After the administrator configures authorization, the user may resend the task.'}
