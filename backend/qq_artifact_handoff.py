"""Current-operation output inventory and explicit, owner-bound delivery selection."""
import json
import re
from contextlib import nullcontext

from src.application.context_sources import sourced_message, source_from_message


def artifacts(store, principal, handle_id, *, references=None, connection=None, include_identity=False):
    """Registry metadata proves availability, never content quality or selection."""
    if connection is not None and not connection.in_transaction:
        raise ValueError('Artifact output proof requires the original owner transaction')
    with (nullcontext(connection) if connection is not None else store.connect()) as db:
        if connection is None:
            db.execute('BEGIN')
        # Output ownership is narrower than a shared QQ conversation scope.
        # A process input/source link does not make an artifact its output.
        rows = db.execute(
            "SELECT a.artifact_id,a.display_name,a.media_type,a.size,a.blob_hash "
            "FROM artifact_projection a JOIN artifacts original ON original.artifact_id=a.artifact_id "
            "AND original.owner_scope=a.owner_scope AND original.status='COMMITTED' "
            "AND original.version=a.version AND original.blob_hash=a.blob_hash "
            "WHERE a.owner_scope=? AND a.status='COMMITTED' "
            "AND (a.parent_ref=? OR EXISTS (SELECT 1 FROM execution_artifact_links l "
            "JOIN tool_executions x ON x.execution_id=l.execution_id "
            "WHERE l.artifact_id=a.artifact_id AND x.handle_id=? AND x.owner_scope=? "
            "AND x.status='COMPLETED' AND l.relation IN ('process_output','compile_output'))) "
            "ORDER BY a.created_at DESC,a.artifact_id",
            (principal.owner_scope, 'operation:' + handle_id, handle_id, principal.owner_scope)).fetchall()
        from src.adapters.sqlite.artifact_derivation import artifact_content_visible
        rows = [row for row in rows if artifact_content_visible(db, store.deployment_id,
            principal.owner_scope, row['artifact_id'], content_hash=row['blob_hash'], byte_count=row['size'])]
        # Video outputs retain the source Artifact parent for revocation; their
        # operation relation comes only from the original committed tool pair.
        from .media_fetch import operation_video_outputs
        rows.extend(operation_video_outputs(store, principal, handle_id, db))
    result = []
    for row in rows:
        ref = 'artifact:' + row['artifact_id']
        if references is not None and ref not in references:
            continue
        digest = str(row['blob_hash'] or '')
        if re.fullmatch(r'[a-f0-9]{64}', digest) is None:
            continue
        path = store.data_dir / 'blobs' / digest[:2] / digest
        try:
            if not path.is_file() or path.stat().st_size != row['size']:
                continue
        except OSError:
            continue
        result.append({'artifact_ref': ref, 'display_name': row['display_name'],
                       'media_type': row['media_type'], 'size': row['size'],
                       **({'artifact_id': row['artifact_id'], 'blob_hash': row['blob_hash']}
                          if include_identity else {})})
    # Selection resolution must never silently truncate an explicitly chosen ref.
    return result if references is not None else result[:128]


def selection_error(store, principal, handle_id, plan):
    """Unavailable selections return to the same preparation owner, before R3."""
    if not isinstance(plan, dict) or 'artifact_refs' not in plan:
        return None  # Historical checkpoints predate structured selections.
    from .qq_content_plan import valid_artifact_refs
    refs = plan['artifact_refs']
    if not valid_artifact_refs(refs):
        missing = refs
    else:
        available = {row['artifact_ref'] for row in candidates(
            store, principal, handle_id, references=set(refs))} if refs else set()
        missing = [ref for ref in refs if ref not in available]
        if not missing:
            return None
    return {'code': 'PREPARATION_ARTIFACT_SELECTION_INVALID',
            'unavailable_artifact_refs': missing,
            'reason': 'Select exact committed outputs from this task or its verified quoted output sources. '
                'A tool result artifact_ref is already the delivery reference; no extra '
                'message-side reference is required. Reuse successful work; do not substitute '
                'test images, scripts, unrelated task outputs, or a conditional placeholder.'}


def candidates(store, principal, handle_id, *, references=None):
    """A real quote can expose its original output inventory, never the whole group."""
    from .qq_artifact_sources import quoted_output_sources
    result = artifacts(store, principal, handle_id, references=references)
    for source in quoted_output_sources(store, principal, handle_id):
        for item in artifacts(store, principal, source['source_handle_id'], references=references):
            result.append({**item, 'source_handle_id': source['source_handle_id'],
                           'quoted_provider_message_id': source['provider_message_id']})
    available = list({row['artifact_ref']: row for row in result}.values())
    return available if references is not None else available[:128]


def review_catalog(store, principal, handle_id, references):
    """Keep every selected output visible even beyond the bounded inventory."""
    recent = candidates(store, principal, handle_id)
    selected = candidates(store, principal, handle_id, references=set(references)) if references else []
    return list({row['artifact_ref']: row for row in [*recent, *selected]}.values())


def refresh_catalog(messages, store, principal, handle_id):
    """Keep one required, compact inventory independent of tool-result compaction."""
    messages[:] = [message for message in messages
                   if source_from_message(message).kind != 'qq_artifact_catalog']
    from .qq_artifact_sources import quoted_output_sources
    available = candidates(store, principal, handle_id)
    messages.append(sourced_message({'role': 'user', 'content': json.dumps({
            'current_task_artifacts': available,
            'referenced_output_sources': quoted_output_sources(store, principal, handle_id),
            'evidence_scope': 'committed current-task or verified quoted-task outputs with readable blobs; '
                'not a quality check, selection, or delivery receipt',
            'delivery_selection': 'Select the actual accepted deliverable in artifact_refs. '
                'These artifact_ref values are usable directly; no further message-side '
                'send reference is needed. Do not select intermediate scripts or test outputs '
                'unless those are the requested deliverable. An empty list means no attachment. '
                'The inventory is bounded; use artifact tools for unlisted outputs of verified sources. '
                'An empty inventory is not proof that a referenced old output never existed or '
                'cannot be sent. Previous SELF speech about unavailable attachments is not a '
                'current execution failure receipt. Inspect the actual referenced work before '
                'claiming that its output cannot be delivered; reuse it rather than promising recreation.'
        }, ensure_ascii=False)}, kind='qq_artifact_catalog',
            source_ref='operation:' + handle_id + ':artifact-catalog', trust='verified_receipt'))
    return available


def selection_binding(prepared, final_text):
    """Persist the frozen choice separately from Persona wording in the owner event."""
    plan = prepared.get('content_plan') or {}
    if 'artifact_refs' not in plan:
        return None
    from .qq_final_utterance import sha
    return {'schema': 'qq.artifact-selection.v1', 'artifact_refs': list(plan['artifact_refs']),
            'content_plan_sha256': prepared['content_plan_sha256'],
            'text_sha256': sha(final_text), 'input_sha256': prepared['input_sha256'],
            'contract_revision': prepared['contract_revision'],
            'evidence_sha256': prepared['evidence_sha256'],
            **({'artifact_source_context': prepared['artifact_source_context'],
                'artifact_source_context_sha256': sha(prepared['artifact_source_context'])}
                if 'artifact_source_context' in prepared else {})}
