"""Read native repeat image identity from the existing artifact owner projection."""
from .qq_repeat import repeat_message_segments


def repeat_image_artifacts(connection, owner_scope, *payloads):
    refs = dict.fromkeys(part['data']['artifact_ref']
        for payload in payloads if isinstance(payload, dict)
        for part in repeat_message_segments(payload) or []
        if part['type'] == 'image')
    artifacts = {}
    for ref in refs:
        row = connection.execute(
            "SELECT artifact_id,display_name,media_type,size,blob_hash FROM artifact_projection "
            "WHERE artifact_id=? AND owner_scope=? AND status='COMMITTED' AND media_type LIKE 'image/%'",
            (ref.split(':', 1)[1], owner_scope)).fetchone()
        if row:
            artifacts[ref] = {'artifact_ref': ref, **dict(row)}
    return artifacts
