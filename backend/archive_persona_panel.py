"""Operator read view for one Persona / group / Archive state branch."""
from .archive_warm_memory import read_warm_context
from .domain import DomainFault


def read_archive_persona_state(store, qq_admin, social_service, principal, archive_id, user_id=None):
    if not principal.is_operator:
        raise DomainFault(403, 'OPERATOR_REQUIRED', 'authorization', 'Operator state view required')
    if user_id is not None and (not isinstance(user_id, str) or not user_id.isascii()
                               or not user_id.isdigit() or not 1 <= len(user_id) <= 32):
        raise DomainFault(422, 'QQ_MEMBER_ID_INVALID', 'validation', 'Member QQ id must be numeric')
    archive = qq_admin.archive_get(principal, archive_id)
    with store.connect() as tx:
        assignment = tx.execute('SELECT group_id FROM qq_archive_assignments '
            'WHERE archive_id=? AND owner_scope=?', (archive_id, principal.owner_scope)).fetchone()
        persona = tx.execute('SELECT name FROM persona_published_versions_v2 WHERE owner_scope=? AND persona_id=? AND version=?',
            (principal.owner_scope, archive['persona']['stable_id'], archive['persona']['version'])).fetchone()
        archive['persona']['name'] = persona['name'] if persona else archive['persona']['stable_id']
        archive['group_id'] = str(assignment['group_id']) if assignment else None
        warm = (read_warm_context(tx, owner_scope=principal.owner_scope,
            persona_id=archive['persona']['stable_id'], group_id=archive['group_id'], archive_id=archive_id)
            if assignment else None)
    social = (social_service.read(principal, archive['persona']['stable_id'], archive['group_id'],
                                  user_id, archive_id=archive_id) if assignment else None)
    return {'archive': archive, 'user_id': user_id, 'social': social,
            'warm_memory': warm, 'long_term_memory': archive['last_summary']}
