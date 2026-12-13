"""Admit bounded local document work through the existing Artifact and RAG owners.

Called by the original Dream loop before it reserves a maintenance slot. The
original Artifact worker performs effects; maintenance progress only holds receipts.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json

from backend.domain import DomainFault, Principal, future, utc_now
from backend.dream_retrieval import DreamRetrievalMaintenanceBridge
from src.domain.artifacts import AuthorizationState, GoalSpec
from src.application.retrieval.commands import MutationContext, SourceMaintenanceCommand
from src.adapters.sqlite.rag_maintenance_dependencies import (
    SQLiteObservationBridge, SQLiteRetrievalMaintenanceTransaction,
    build_transaction_bound_rag_maintenance_uow)


CONTENT_CATEGORIES = frozenset({'file_pdf_index', 'file_image_index', 'file_office_index', 'file_media_index'})


class DocumentAdmissionWaiting(RuntimeError):
    pass


class DocumentAdmissionTerminal(RuntimeError):
    pass


def validate_maintenance_origin(connection, goal, *, principal_id, owner_scope):
    """The persisted proposal carries an origin fence, never additional authority."""
    constraints = dict(goal.get('constraints') or {})
    origin = constraints.get('maintenance_origin')
    if origin is None:
        return
    if not isinstance(origin, (list, tuple)) or len(origin) != 3:
        raise DocumentAdmissionWaiting('Artifact maintenance origin is malformed')
    work_id, epoch, actor_id = origin
    row = connection.execute('SELECT * FROM maintenance_work WHERE maintenance_id=?', (work_id,)).fetchone()
    event = connection.execute("SELECT actor_id FROM domain_events WHERE stream_id=? "
        "AND event_type='maintenance.scheduled' ORDER BY stream_seq LIMIT 1", ('maintenance:' + work_id,)).fetchone()
    definition = None if row is None else connection.execute(
        'SELECT status,payload_json FROM maintenance_definitions WHERE definition_id=?', (row['definition_id'],)).fetchone()
    if (row is None or row['status'] not in {'WAITING', 'RUNNING'} or row['activation_epoch'] != epoch
            or row['owner_scope'] != owner_scope or row['target_scope'] != owner_scope
            or event is None or event['actor_id'] != actor_id or actor_id != principal_id
            or definition is None or definition['status'] not in {'ENABLED', 'PUBLISHED'}
            or json.loads(definition['payload_json'] or '{}').get('enabled') is False):
        raise DocumentAdmissionWaiting('Artifact maintenance origin was canceled, superseded or disabled')


class DreamArtifactContentBridge:
    def __init__(self, standard, router, control):
        self.standard, self.store, self.router, self.control = standard, standard.store, router, control
        self._ocr_scopes = {}

    def _image_ready(self, scope):
        # Scheduling hint only: the original actor, provider and artifact guards
        # are still re-resolved by _advance_item before any extraction.
        if scope not in self._ocr_scopes:
            from src.adapters.capabilities.document_content import (
                LocalDocumentProviderUnavailable, local_ocr_endpoint, model_ocr_ready)
            ready = model_ocr_ready(getattr(self.router, 'dependencies', {}).get('model_ocr'))
            if not ready:
                try:
                    local_ocr_endpoint(self.store.db_path, scope)
                    ready = True
                except LocalDocumentProviderUnavailable:
                    pass
            self._ocr_scopes[scope] = ready
        return self._ocr_scopes[scope]

    def refresh_image_scopes(self, stop_event=None, *, deferred_scopes=()):
        # Check once per owner per source scan, never once per image per turn.
        # Keep deferred scopes until they can replay original committed events.
        previous = self._ocr_scopes
        # A skipped image has no candidate or job yet. Retain that signal
        # across short-lived workers until replay itself has been checkpointed.
        previous.update(dict.fromkeys(deferred_scopes, False))
        self._ocr_scopes = {}
        with self.store.connect() as db:
            pending = db.execute(
                "SELECT DISTINCT target_scope FROM maintenance_work "
                "WHERE status='WAITING' AND definition_id='dream.file-searchability' "
                "UNION SELECT target_scope FROM maintenance_candidates "
                "WHERE status='CANDIDATE' AND definition_id='dream.file-searchability'").fetchall()
        scopes = {scope for scope, ready in previous.items() if not ready}
        pending_scopes = {row[0] for row in pending}
        scopes.update(pending_scopes)
        for scope in scopes:
            if stop_event is not None and stop_event.is_set():
                return
            ready = self._image_ready(scope)
            if ready and previous.get(scope) is False:
                # Reuse the normal source-version, visibility and watermark checks.
                self.standard._dream_artifact_cursor = 0
            if scope not in pending_scopes or (ready and previous.get(scope) is True):
                continue
            self._schedule_image_scope(scope, ready, stop_event)

    def _schedule_image_scope(self, scope, ready, stop_event):
        # Only the one-source, automatically keyed jobs that have never reached
        # a plan may sleep. Preserve direct requests, active work and any item
        # that may need execution readback after a crash (even a lost receipt).
        now = utc_now()
        with self.store.write_admission(stop_event) as admitted:
            if not admitted:
                return
            with self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('''
                    UPDATE maintenance_work SET next_eligible_at=?
                    WHERE status='WAITING' AND definition_id='dream.file-searchability'
                      AND owner_scope=? AND target_scope=? AND attempt=0 AND activation_epoch=1
                      AND lease_id IS NULL AND fencing_token IS NULL
                      AND ((? AND next_eligible_at>?) OR
                           (NOT ? AND (next_eligible_at IS NULL OR next_eligible_at<=?)))
                      AND json_extract(progress_json,'$.request_idempotency_key')='artifact-content:'||watermark
                      AND json_extract(progress_json,'$.input_items[0].source_event_id') IS NOT NULL
                      AND json_array_length(progress_json,'$.input_items')=1
                      AND json_extract(progress_json,'$.control_action') IS NULL
                      AND json_extract(progress_json,'$.content_terminal') IS NULL
                      AND json_extract(progress_json,'$.content_receipts') IS NULL
                      AND json_extract(progress_json,'$.content_plan_attempts') IS NULL
                      AND json_extract(progress_json,'$.content_completed_items') IS NULL
                      AND json_extract(progress_json,'$.content_ready') IS NOT 1
                      AND ((json_extract(progress_json,'$.content_inputs') IS NULL
                            AND json_extract(progress_json,'$.content_wait_reason') IS NULL) OR
                           (json_extract(progress_json,'$.content_error_type')='DocumentAdmissionWaiting'
                            AND json_extract(progress_json,'$.content_wait_reason')=
                                'Real local parser/OCR cannot satisfy the document text goal'))
                ''', (now if ready else future(360), scope, scope, ready, now, ready, now))
                db.commit()

    def unavailable_image_scopes(self):
        return [scope for scope, ready in self._ocr_scopes.items() if not ready]

    @staticmethod
    def _natural_expiry(connection, grant, lease):
        if lease is None or datetime.fromisoformat(lease['expires_at']) > datetime.now(timezone.utc):
            return False
        if grant['status'] == lease['status'] == 'ACTIVE':
            return True
        if grant['status'] != 'REVOKED' or lease['status'] != 'REVOKED':
            return False
        for kind, identity in (('lease', lease['lease_id']), ('grant', grant['grant_id'])):
            event = connection.execute('SELECT actor_id,payload_json FROM domain_events WHERE stream_id=? '
                'AND event_type=? ORDER BY stream_seq DESC LIMIT 1',
                (kind + ':' + identity, 'resource.' + kind + '_revoked')).fetchone()
            payload = {} if event is None else json.loads(event['payload_json'])
            if (event is None or event['actor_id'] != 'system:recovery' or payload.get('reason') != 'expired'
                    or payload.get(kind + '_id') != identity):
                return False
            if kind == 'lease' and payload.get('fencing_token') != lease['fencing_token']:
                return False
        return True

    def admit_source_event(self, event, item, scope, *, stop_event=None):
        if stop_event is not None and stop_event.is_set():
            return False
        from .document_extraction import DocumentExtractionAdapter
        media = str(item['mime_type']).lower()
        definition_id = ('dream.file-pdf-index' if media == 'application/pdf' else
            'dream.file-office-index' if DocumentExtractionAdapter.office_type(media) else
            'dream.file-searchability' if media.startswith('image/') else None)
        if definition_id is None or (definition_id == 'dream.file-searchability' and not self._image_ready(scope)):
            return False
        with self.store.connect() as connection:
            definition = connection.execute('SELECT * FROM maintenance_definitions WHERE definition_id=?',
                (definition_id,)).fetchone()
            if (definition is None or definition['status'] != 'ENABLED'
                    or json.loads(definition['payload_json'] or '{}').get('enabled') is False):
                return False
            row = connection.execute('SELECT * FROM principals WHERE principal_id=? AND owner_scope=?',
                (event['actor_id'], scope)).fetchone()
        actor = Principal('dream-document-event:' + event['event_id'], event['actor_id'],
            row['principal_type'] if row else 'service', scope,
            tuple(json.loads(row['capabilities_json'])) if row and row['status'] == 'ACTIVE' else (), '', future(5))
        identity = hashlib.sha256(json.dumps([scope, item['artifact_id'], item['version'],
            item['content_hash']], separators=(',', ':')).encode()).hexdigest()
        if stop_event is not None and stop_event.is_set():
            return False
        self.standard.maintenance_evaluate(actor, {'definition_id': definition_id, 'target_scope': scope,
            'expected_version': definition['version'], 'watermark': identity,
            'idempotency_key': 'artifact-content:' + identity, 'defer_execution': True,
            'trigger_fact': {'source': 'artifact_owner_events', 'watermark': identity,
                'items': [{**item, 'source_event_id': event['event_id']}]}})
        return True

    def retry_candidates(self, *, stop_event=None):
        # Reuse durable maintenance candidates and the current definition/circuit
        # policy. A deferred scope cannot prevent another scope's admission.
        if stop_event is not None and stop_event.is_set():
            return 0
        with self.store.connect() as connection:
            rows = connection.execute("SELECT c.*,d.version AS current_definition_version FROM maintenance_candidates c "
                "JOIN maintenance_definitions d ON d.definition_id=c.definition_id "
                "WHERE c.status='CANDIDATE' AND c.definition_id IN ('dream.file-pdf-index','dream.file-searchability','dream.file-office-index') "
                "AND (c.definition_id<>'dream.file-searchability' OR c.target_scope NOT IN (SELECT value FROM json_each(?))) "
                "AND d.status='ENABLED' AND NOT EXISTS (SELECT 1 FROM maintenance_circuits x "
                "WHERE x.definition_id=c.definition_id AND x.target_scope=c.target_scope AND x.status='OPEN' AND x.expires_at>?) "
                'ORDER BY c.created_at,c.candidate_id LIMIT 128',
                (json.dumps(self.unavailable_image_scopes()), utc_now())).fetchall()
        scheduled = 0
        for candidate in rows:
            if stop_event is not None and stop_event.is_set():
                break
            # Each candidate retains the original writer fence, but queued QQ
            # writers may run between candidates. Stop cancels only unstarted work.
            with self.store.write_admission(stop_event) as admitted:
                if not admitted:
                    break
                fact = json.loads(candidate['fact_json'])
                if fact.get('source') != 'artifact_owner_events':
                    continue
                try:
                    items = fact.get('items') or []
                    with self.store.connect() as connection:
                        current_definition = connection.execute('SELECT version,status FROM maintenance_definitions WHERE definition_id=?',
                            (candidate['definition_id'],)).fetchone()
                        if current_definition is None or current_definition['status'] != 'ENABLED':
                            raise DocumentAdmissionWaiting('Content definition is no longer enabled')
                        event = None if len(items) != 1 else connection.execute(
                            "SELECT actor_id,payload_json FROM domain_events WHERE event_id=? AND event_type='artifact.committed'",
                            (items[0].get('source_event_id'),)).fetchone()
                        original = connection.execute("SELECT actor_id FROM domain_events WHERE stream_id=? "
                            "AND event_type='maintenance.candidate_created' ORDER BY stream_seq LIMIT 1",
                            ('maintenance-candidate:' + candidate['candidate_id'],)).fetchone()
                        if (event is None or original is None or event['actor_id'] != original['actor_id']
                                or json.loads(event['payload_json']).get('owner_scope') != candidate['target_scope']):
                            raise DocumentAdmissionWaiting('Original content candidate actor event is unavailable')
                        row = connection.execute('SELECT * FROM principals WHERE principal_id=? AND owner_scope=?',
                            (event['actor_id'], candidate['target_scope'])).fetchone()
                    actor = Principal('dream-content-candidate:' + candidate['candidate_id'], event['actor_id'],
                        row['principal_type'] if row else 'service', candidate['target_scope'],
                        tuple(json.loads(row['capabilities_json'])) if row and row['status'] == 'ACTIVE' else (), '', future(5))
                    if stop_event is not None and stop_event.is_set():
                        break
                    self.standard.maintenance_trigger(actor, {'definition_id': candidate['definition_id'],
                        'target_scope': candidate['target_scope'], 'expected_version': current_definition['version'],
                        'watermark': candidate['watermark'], 'idempotency_key': 'artifact-content:' + candidate['watermark'],
                        'defer_execution': True, 'trigger_fact': fact})
                    scheduled += 1
                except (DomainFault, DocumentAdmissionWaiting) as exc:
                    # The candidate stays CANDIDATE and retains the exact source fact.
                    # Expose the deferral through its original event stream.
                    with self.store.connect() as connection:
                        stream = 'maintenance-candidate:' + candidate['candidate_id']
                        payload = {'reason': str(exc), 'code': getattr(exc, 'code', type(exc).__name__)}
                        prior = connection.execute("SELECT payload_json FROM domain_events WHERE stream_id=? "
                            "AND event_type='maintenance.content_admission_deferred' ORDER BY stream_seq DESC LIMIT 1", (stream,)).fetchone()
                        if prior is None or json.loads(prior[0]) != payload:
                            self.store._append_event(connection, stream, 'maintenance.content_admission_deferred',
                                'agent:dream', payload)
                            connection.commit()
        return scheduled

    def _current(self, connection, work):
        row = connection.execute('SELECT * FROM maintenance_work WHERE maintenance_id=?',
            (work['maintenance_id'],)).fetchone()
        if (row is None or row['status'] != 'WAITING' or row['activation_epoch'] != work['activation_epoch']
                or row['target_scope'] != work['target_scope']):
            raise DocumentAdmissionWaiting('Maintenance activation is no longer current')
        definition = connection.execute('SELECT status,payload_json FROM maintenance_definitions WHERE definition_id=?',
            (row['definition_id'],)).fetchone()
        if (definition is None or definition['status'] not in {'ENABLED', 'PUBLISHED'}
                or json.loads(definition['payload_json'] or '{}').get('enabled') is False):
            raise DocumentAdmissionWaiting('Maintenance definition is no longer enabled')
        return row

    def _actor(self, connection, work):
        row = connection.execute("SELECT p.* FROM domain_events e JOIN principals p ON p.principal_id=e.actor_id "
            "WHERE e.stream_id=? AND e.event_type='maintenance.scheduled' AND p.owner_scope=? AND p.status='ACTIVE' "
            'ORDER BY e.stream_seq LIMIT 1', ('maintenance:' + work['maintenance_id'], work['target_scope'])).fetchone()
        if row is None or work['target_scope'] != work['owner_scope']:
            raise DocumentAdmissionWaiting('Original maintenance actor is unavailable in the exact target scope')
        capabilities = tuple(json.loads(row['capabilities_json']))
        if 'system.operator' not in capabilities and not {'artifact.read', 'artifact.derive'} <= set(capabilities):
            raise DocumentAdmissionWaiting('Original actor lacks artifact.read or artifact.derive')
        return Principal('dream-document:' + work['maintenance_id'], row['principal_id'], row['principal_type'],
            row['owner_scope'], capabilities, '', future(5))

    def _save(self, work, fields):
        with self.store._write_lock, self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            current = self._current(connection, work)
            progress = json.loads(current['progress_json'] or '{}')
            if all(progress.get(key) == value for key, value in fields.items()):
                connection.rollback()
                return
            progress.update(fields)
            connection.execute('UPDATE maintenance_work SET progress_json=?,updated_at=? WHERE maintenance_id=?',
                (json.dumps(progress, ensure_ascii=False), utc_now(), work['maintenance_id']))
            connection.commit()

    def _release(self, actor, grant):
        lease = grant['lease']
        with self.store.connect() as connection:
            current = connection.execute('SELECT status FROM resource_leases WHERE lease_id=?',
                (lease['lease_id'],)).fetchone()
        if current and current['status'] == 'ACTIVE':
            self.control.release_lease(actor, lease['lease_id'],
                {'expected_status': 'ACTIVE', 'fencing_token': lease['fencing_token']})

    def _release_finished_inspection(self, actor, inspection_id):
        with self.store.connect() as connection:
            rows = connection.execute("SELECT g.*,l.lease_id,l.fencing_token,l.holder FROM resource_grants g "
                "JOIN resource_leases l ON l.grant_id=g.grant_id WHERE g.owner_scope=? "
                "AND g.capability='artifact.inspect' AND l.status='ACTIVE'", (actor.owner_scope,)).fetchall()
        for row in rows:
            if (json.loads(row['selector_json']).get('maintenance_inspection_id') == inspection_id
                    and row['holder'] == actor.principal_id):
                self._release(actor, {'grant': dict(row), 'lease': dict(row)})

    def validate_completion(self, connection, work):
        progress = json.loads(work['progress_json'] or '{}')
        receipts, inputs = progress.get('content_receipts') or [], progress.get('content_inputs') or []
        if progress.get('content_ready') is not True or len(receipts) != len(inputs):
            raise DocumentAdmissionWaiting('Content owner receipts do not cover the admitted source snapshot')
        self._actor(connection, work)
        retrieval = getattr(self.standard.memory_retrieval, 'retrieval', None)
        if inputs:
            DreamRetrievalMaintenanceBridge(self.store, retrieval)._principal(
                connection, work, 'memory', 'retrieval_incremental')
        for item, receipt in zip(inputs, receipts):
            if any(item[key] != receipt[key] for key in ('artifact_id', 'version', 'content_hash')):
                raise DocumentAdmissionWaiting('Content receipt differs from its admitted original Artifact')
            original = connection.execute('SELECT * FROM artifacts WHERE artifact_id=? AND owner_scope=?',
                (item['artifact_id'], work['target_scope'])).fetchone()
            if receipt.get('content_outcome') == 'NO_EXTRACTABLE_TEXT':
                execution = connection.execute('SELECT * FROM artifact_executions WHERE execution_id=?',
                    (receipt['execution_id'],)).fetchone()
                value = json.loads(execution['step_summary_json']) if execution else {}
                intents = connection.execute('SELECT intent_json FROM artifact_transform_intents '
                    'WHERE execution_id=? AND owner_scope=?',
                    (receipt['execution_id'], work['target_scope'])).fetchall()
                evidence = [json.loads(row['intent_json']) for row in intents]
                if (original is None or original['status'] != 'COMMITTED'
                        or original['version'] != item['version'] or original['blob_hash'] != item['content_hash']
                        or execution is None or execution['state'] != 'PARTIAL'
                        or value.get('owner_scope') != work['target_scope'] or value.get('result_refs')
                        or value.get('terminal_reason') != 'NO_EXTRACTABLE_TEXT'
                        or not any(intent.get('error_code') == 'NO_EXTRACTABLE_TEXT'
                            and intent.get('state') == 'PERSISTED' and not intent.get('output_refs')
                            and len(intent.get('input_refs', [])) == 1
                            and intent['input_refs'][0]['artifact_id'] == item['artifact_id']
                            and intent['input_refs'][0]['content_hash'] == 'sha256:' + item['content_hash']
                            for intent in evidence)):
                    raise DocumentAdmissionWaiting('No-text observation has no matching original owner evidence')
                continue
            output = connection.execute('SELECT * FROM artifacts WHERE artifact_id=? AND owner_scope=?',
                (receipt['derived_artifact_id'], work['target_scope'])).fetchone()
            execution = connection.execute('SELECT * FROM artifact_executions WHERE execution_id=?',
                (receipt['execution_id'],)).fetchone()
            source = connection.execute('SELECT * FROM retrieval_sources WHERE source_id=? AND owner_scope=?',
                (receipt['retrieval_source_id'], work['target_scope'])).fetchone()
            if (original is None or original['status'] != 'COMMITTED' or original['version'] != item['version']
                    or original['blob_hash'] != item['content_hash'] or output is None or output['status'] != 'COMMITTED'
                    or output['blob_hash'] != receipt['text_hash'] or execution is None or execution['state'] != 'SUCCEEDED'
                    or source is None or source['status'] != 'active' or source['source_ref'] != output['artifact_id']
                    or source['content_hash'] != output['blob_hash']):
                raise DocumentAdmissionWaiting('Content publication no longer has current committed owner evidence')
            value = json.loads(execution['step_summary_json'])
            refs = value.get('result_refs') or []
            if (value.get('owner_scope') != work['target_scope'] or len(refs) != 1
                    or refs[0]['artifact_id'] != output['artifact_id']
                    or not refs[0]['parent_refs'] or refs[0]['parent_refs'][0]['artifact_id'] != original['artifact_id']):
                raise DocumentAdmissionWaiting('Content output does not descend from the admitted original Artifact')
        return len(receipts)

    def _grant(self, work, actor, capability, selector, amount):
        # Exact deduplication and creation stay under the same original fence.
        # Projection replay is synchronous after releasing this outer lock.
        result = None
        created = False
        try:
            with self.store._write_lock:
                with self.store.connect() as connection:
                    self._current(connection, work)
                    candidates = connection.execute('SELECT * FROM resource_grants WHERE owner_scope=? AND capability=? ORDER BY issued_at,rowid',
                        (actor.owner_scope, capability)).fetchall()
                    matching = [row for row in candidates if json.loads(row['selector_json']) == selector]
                    if matching:
                        row = matching[-1]
                        lease = connection.execute("SELECT * FROM resource_leases WHERE grant_id=? ORDER BY issued_at DESC LIMIT 1",
                            (row['grant_id'],)).fetchone()
                        expired = self._natural_expiry(connection, row, lease)
                        # Inspection cleanup releases its consumable budget even
                        # when inspection/persistence fails. A still-current owner
                        # may request a NEW policy-checked read grant; never revive
                        # the released lease or apply this to execution authority.
                        released_read = False
                        if (capability == 'artifact.inspect' and lease is not None
                                and row['status'] == lease['status'] == 'RELEASED'
                                and lease['holder'] == actor.principal_id):
                            event = connection.execute("SELECT actor_id,payload_json FROM domain_events "
                                "WHERE stream_id=? AND event_type='resource.grant_released' "
                                "ORDER BY stream_seq DESC LIMIT 1", ('grant:' + row['grant_id'],)).fetchone()
                            payload = json.loads(event['payload_json']) if event else {}
                            released_read = bool(event and event['actor_id'] == actor.principal_id
                                and payload.get('grant_id') == row['grant_id']
                                and payload.get('lease_id') == lease['lease_id']
                                and payload.get('reason') == 'explicit_release')
                        if (lease is None or lease['holder'] != actor.principal_id
                                or not expired and not released_read and (row['status'] != 'ACTIVE' or lease['status'] != 'ACTIVE')):
                            raise DocumentAdmissionWaiting('Original Artifact resource grant is no longer active')
                        if not expired and row['status'] == lease['status'] == 'ACTIVE':
                            result = {'grant': dict(row), 'lease': dict(lease)}
                        elif capability != 'artifact.inspect':
                            raise DocumentAdmissionWaiting('Expired execution grant needs a fresh bounded original plan')
                if result is None:
                    result = self.control.create_grant(actor, {'scope': actor.owner_scope, 'capability': capability,
                        'selector': selector, 'amount': amount, 'priority': 0, 'lease_minutes': 5},
                        _defer_projection=True)
                    created = True
                with self.store.connect() as connection:
                    self._current(connection, work)
        except Exception:
            if created and result is not None:
                # Exact original lease/token CAS; a newer grant is never released.
                self._release(actor, result)
            raise
        # Reuse after an earlier rebuild failure also repairs the projection.
        self.control.rebuild_control_projections()
        return result

    def advance(self, work, definition):
        """One bounded admission/readback pass; no owner worker is called here."""
        try:
            if definition['category'] == 'file_media_index':
                raise DocumentAdmissionWaiting('No real local extraction capability is implemented for this media category')
            with self.store.connect() as connection:
                current = self._current(connection, work)
                actor = self._actor(connection, current)
                progress = json.loads(current['progress_json'] or '{}')
            inputs = progress.get('content_inputs')
            if inputs is None:
                inputs = progress.get('input_items')
                if inputs is None:
                    inputs = self.standard._project_dream_inputs(work, definition)
                # Retain a finite original snapshot. Subsequent source events get
                # their own original-owner admission rather than expanding this job.
                self._save(work, {'content_inputs': inputs})
            receipts = list(progress.get('content_receipts') or [])
            if len(receipts) < len(inputs):
                item = inputs[len(receipts)]
                receipt = self._advance_item(work, actor, item)
                if receipt is None:
                    self._save(work, {'content_wait_reason': 'Original Artifact or retrieval worker is pending'})
                    return False
                receipts.append(receipt)
                self._save(work, {'content_receipts': receipts, 'content_completed_items': len(receipts)})
            ready = len(receipts) == len(inputs)
            self._save(work, {'content_ready': ready, 'content_wait_reason': None if ready else 'More source items remain'})
            return ready
        except DocumentAdmissionTerminal as exc:
            self._save(work, {'content_ready': False, 'content_terminal': str(exc)})
            return True
        except Exception as exc:
            # Missing capabilities/authority/quota are recoverable owner states,
            # never metadata-only success or a fabricated authorization.
            try:
                self._save(work, {'content_ready': False, 'content_wait_reason': str(exc),
                    'content_error_type': type(exc).__name__})
            except DocumentAdmissionWaiting:
                pass
            return False

    def _advance_item(self, work, actor, item):
        scope = work['target_scope']
        attempt_key = hashlib.sha256(json.dumps([item['artifact_id'], item['version'],
            item['content_hash']], separators=(',', ':')).encode()).hexdigest()
        with self.store.connect() as connection:
            progress = json.loads(self._current(connection, work)['progress_json'] or '{}')
        attempts = dict(progress.get('content_plan_attempts') or {})
        attempt = int(attempts.get(attempt_key, 0))
        identity = hashlib.sha256(json.dumps([work['maintenance_id'], work['activation_epoch'],
            item['artifact_id'], item['version'], item['content_hash'], attempt], separators=(',', ':')).encode()).hexdigest()[:40]
        bundle = self.router.for_scope(scope)
        handlers, uow = bundle.artifact_handlers, bundle.artifact_workflow
        artifact = handlers._artifact_resolver(item['artifact_id'], item['version'], item['content_hash'], scope)
        from src.adapters.capabilities.document_content import local_ocr_endpoint, LocalDocumentProviderUnavailable, DOCUMENT_INSPECTION_REVISION, model_ocr_ready
        from backend.document_extraction import DocumentExtractionAdapter
        providers = {'parser': DocumentExtractionAdapter().readiness(), 'inspection_revision': DOCUMENT_INSPECTION_REVISION}
        model_enabled = model_ocr_ready(self.router.dependencies.get('model_ocr'))
        providers['model_ocr'] = model_enabled
        try:
            endpoint, _ = local_ocr_endpoint(self.store.db_path, scope)
            providers['ocr'] = (endpoint['endpoint_id'], endpoint['version'], endpoint['configuration_json'])
        except LocalDocumentProviderUnavailable:
            providers['ocr'] = None
        provider_version = hashlib.sha256(json.dumps(providers, sort_keys=True).encode()).hexdigest()[:12]
        inspection_id, proposal_id, execution_id = ('dream-inspect-' + identity + '-' + provider_version,
            'dream-proposal-' + identity, 'dream-execution-' + identity)
        with self.store.connect() as connection:
            self._current(connection, work)
            if item.get('source_event_id'):
                source_event = connection.execute("SELECT actor_id,payload_json FROM domain_events "
                    "WHERE event_id=? AND event_type='artifact.committed'", (item['source_event_id'],)).fetchone()
                payload = {} if source_event is None else json.loads(source_event['payload_json'])
                if (source_event is None or source_event['actor_id'] != actor.principal_id
                        or payload.get('owner_scope') != scope or payload.get('artifact_id') != artifact.artifact_id
                        or payload.get('version') != artifact.revision
                        or payload.get('blob_hash') != artifact.content_hash.removeprefix('sha256:')):
                    raise DocumentAdmissionWaiting('Automatic document input differs from its original committed actor event')
            # Reuse the original retrieval authority resolver before costly work.
            retrieval = getattr(self.standard.memory_retrieval, 'retrieval', None)
            retrieval_actor = DreamRetrievalMaintenanceBridge(self.store, retrieval)._principal(
                connection, work, 'memory', 'retrieval_incremental')
        with uow as tx:
            execution = tx.execution(execution_id, owner_scope=scope)
            proposal = tx.proposal(proposal_id, owner_scope=scope)
            inspection = tx.inspection(inspection_id, owner_scope=scope)
        if proposal is not None:
            with self.store.connect() as connection:
                intents = connection.execute('SELECT COUNT(*) FROM artifact_transform_intents WHERE execution_id=?',
                    (execution_id,)).fetchone()[0]
                grants = connection.execute("SELECT g.grant_id,l.lease_id "
                    "FROM resource_grants g JOIN resource_leases l ON l.grant_id=g.grant_id "
                    "JOIN authorization_decisions a ON a.authorization_id=json_extract(g.selector_json,'$.authorization_id') "
                    'WHERE a.proposal_id=? AND g.owner_scope=?', (proposal_id, scope)).fetchall()
                expiry = []
                for identifiers in grants:
                    grant = connection.execute('SELECT * FROM resource_grants WHERE grant_id=?', (identifiers['grant_id'],)).fetchone()
                    lease = connection.execute('SELECT * FROM resource_leases WHERE lease_id=?', (identifiers['lease_id'],)).fetchone()
                    natural = self._natural_expiry(connection, grant, lease)
                    expiry.append((natural, not natural and (grant['status'] != 'ACTIVE' or lease['status'] != 'ACTIVE')))
            now = datetime.now(timezone.utc)
            expired = now >= proposal.bounds.deadline_at or any(item[0] for item in expiry)
            stopped = any(item[1] for item in expiry)
            if expired and not intents and not (execution and execution.result_refs) and not stopped:
                if attempt + 1 >= proposal.bounds.max_plan_attempts:
                    raise DocumentAdmissionTerminal('Local document plan attempts exhausted without dispatch')
                if execution is not None:
                    from src.domain.artifacts import ExecutionState
                    handlers._execution.terminate(execution_id=execution_id, owner_scope=scope,
                        state=ExecutionState.FAILED, reason='expired_without_dispatch', now=now,
                        require_undispatched=True)
                attempts[attempt_key] = attempt + 1
                self._save(work, {'content_plan_attempts': attempts,
                    'content_wait_reason': 'Expired plan had no transform intent; current owner policy will reauthorize'})
                return None
        if execution is None:
            if inspection is None:
                # The resolver's immutable source size is the required read budget.
                # A fixed 4 MiB request can never inspect a larger admitted file.
                inspection_bytes = max(4 * 1024 * 1024, artifact.size_bytes)
                grant = self._grant(work, actor, 'artifact.inspect',
                    {'artifact_id': artifact.artifact_id, 'maintenance_inspection_id': inspection_id},
                    {'inspection_bytes': inspection_bytes})
                try:
                    now = datetime.now(timezone.utc); deadline = now + timedelta(seconds=60)
                    limit = handlers._inspection_budgets.consume(budget_ref=grant['grant']['grant_id'],
                        owner_scope=scope, requested_bytes=inspection_bytes, deadline=deadline)
                    inspection = handlers._inspection.inspect(artifact=artifact, requested_signals=('*',),
                        catalog=handlers._catalog.snapshot(owner_scope=scope), byte_limit=limit,
                        deadline=deadline, inspection_id=inspection_id, created_at=now)
                    with self.store._write_lock:
                        with self.store.connect() as connection:
                            self._current(connection, work)
                        with uow as tx:
                            tx.save_inspection(inspection); tx.commit()
                finally:
                    self._release(actor, grant)
            self._release_finished_inspection(actor, inspection_id)
            if proposal is None:
                permissions = tuple(sorted({'artifact.derive', 'artifact.read'} |
                    ({'media.ocr'} if 'media.ocr' in actor.capabilities or 'system.operator' in actor.capabilities else set())))
                goal = GoalSpec(goal_id='dream-document-' + identity, desired_effects=('document_text',), quality_floor=(),
                    constraints=(('allowed_data_egress', ('CONTENT','NONE') if model_enabled else ('NONE',)),
                        ('allowed_permissions', permissions), ('locality', 'ANY' if model_enabled else 'LOCAL_ONLY'),
                        ('maintenance_origin', (work['maintenance_id'], work['activation_epoch'], actor.principal_id))))
                proposal = handlers._planner.propose(artifact=artifact, goal=goal, inspection=inspection,
                    catalog=handlers._catalog.snapshot(owner_scope=scope), proposal_id=proposal_id,
                    deadline=datetime.now(timezone.utc)+timedelta(minutes=5), cost_ceiling=10000)
                if not proposal.steps or proposal.known_limitations:
                    if any(signal.signal_type == 'document.local_ocr_ready' and signal.value is False
                           for signal in inspection.signals):
                        from src.adapters.capabilities.document_content import local_ocr_endpoint, LocalDocumentProviderUnavailable
                        try:
                            local_ocr_endpoint(self.store.db_path, scope)
                        except LocalDocumentProviderUnavailable:
                            pass
                        else:
                            if attempt + 1 >= proposal.bounds.max_plan_attempts:
                                raise DocumentAdmissionTerminal('Local document inspection attempts exhausted')
                            attempts[attempt_key] = attempt + 1
                            self._save(work, {'content_plan_attempts': attempts,
                                'content_wait_reason': 'Published local OCR requires a fresh original inspection'})
                            return None
                    raise DocumentAdmissionWaiting('Real local parser/OCR cannot satisfy the document text goal')
                with self.store._write_lock:
                    with self.store.connect() as connection:
                        self._current(connection, work)
                    with uow as tx:
                        tx.save_proposal(proposal, owner_scope=scope); tx.commit()
            decision = handlers._authorization.authorize(proposal=proposal,
                supplied_proposal_hash=proposal.proposal_hash, principal_id=actor.principal_id, owner_scope=scope,
                policy_context_ref='maintenance:' + work['maintenance_id'], now=datetime.now(timezone.utc))
            fresh_decision = decision
            with uow as tx:
                previous = tx.authorization(decision.authorization_id, owner_scope=scope)
                if previous is None:
                    tx.save_authorization(decision); tx.commit()
                else:
                    decision = previous
            if (decision.decision is AuthorizationState.DENIED
                    and fresh_decision.decision is AuthorizationState.AUTHORIZED):
                if attempt + 1 >= proposal.bounds.max_plan_attempts:
                    raise DocumentAdmissionTerminal('Local document policy plan attempt bound exhausted')
                attempts[attempt_key] = attempt + 1
                self._save(work, {'content_plan_attempts': attempts})
                return None
            if decision.decision is not AuthorizationState.AUTHORIZED:
                raise DocumentAdmissionWaiting('Original Artifact policy did not authorize local extraction')
            manifests = [handlers._catalog.get(owner_scope=scope, capability_id=step.capability_id,
                version=step.capability_version, snapshot_revision=proposal.catalog_snapshot) for step in proposal.steps]
            if any(manifest is None for manifest in manifests):
                raise DocumentAdmissionWaiting('Exact local document manifests are no longer available')
            ceiling = self._grant(work, actor, 'artifact.execute', {'authorization_id': decision.authorization_id},
                {'cpu_cores': max(1, *(manifest.cost.cpu_units for manifest in manifests)),
                 'ram_mb': max(64, *(max(manifest.cost.memory_mb, manifest.runtime.max_memory_mb) for manifest in manifests)),
                 'processes': 2 if 'media.ocr' in decision.grants else 1, 'duration_seconds': 120})
            try:
                with self.store._write_lock:
                    with self.store.connect() as connection:
                        self._current(connection, work)
                    execution, _ = handlers._execution.start(authorization=decision, proposal=proposal,
                        resource_ceiling_ref=ceiling['grant']['grant_id'], execution_id=execution_id,
                        consumer_id='maintenance:' + work['maintenance_id'], now=datetime.now(timezone.utc))
            except Exception:
                self._release(actor, ceiling)
                raise
        if execution.state.value == 'PARTIAL' and execution.terminal_reason == 'NO_EXTRACTABLE_TEXT':
            return {'artifact_id': artifact.artifact_id, 'version': artifact.revision,
                'content_hash': artifact.content_hash.removeprefix('sha256:'),
                'execution_id': execution_id, 'content_outcome': 'NO_EXTRACTABLE_TEXT',
                'content_ready': False, 'inspection_complete': True}
        if execution.state.value != 'SUCCEEDED':
            if execution.state.value in {'FAILED', 'PARTIAL', 'CANCELLED'}:
                raise DocumentAdmissionTerminal('Original Artifact worker ended ' + execution.state.value
                    + ': ' + str(execution.terminal_reason or 'verified document text was not completed'))
            return None
        if len(execution.result_refs) != 1:
            raise DocumentAdmissionWaiting('Document execution has no single immutable derived text result')
        output = execution.result_refs[0]
        # Current original input and committed derived Artifact are both re-resolved.
        handlers._artifact_resolver(artifact.artifact_id, artifact.revision, artifact.content_hash, scope)
        output = handlers._artifact_resolver(output.artifact_id, output.revision, output.content_hash, scope)
        if output.media_claims != ('text/plain',) or output.parent_refs != (artifact,):
            raise DocumentAdmissionWaiting('Derived document text provenance differs from the original source')
        request_id = 'dream-document-source-' + identity
        with self.store._write_lock:
            with self.store.connect() as connection:
                self._current(connection, work)
                DreamRetrievalMaintenanceBridge(self.store, retrieval)._principal(
                    connection, work, 'memory', 'retrieval_incremental')
                prior = connection.execute('SELECT version FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? '
                    'AND domain_id=? AND source_ref=?',
                    (self.store.deployment_id, scope, 'memory', output.artifact_id)).fetchone()
            # Source creation remains with the existing registration owner; the
            # maintenance transaction adapter deliberately only updates sources.
            registered = retrieval.register_source(actor, {'request_id': request_id,
                'source_kind': 'knowledge_artifact', 'source_ref': output.artifact_id, 'source_version': 1,
                'domain_id': 'memory', 'content_hash': output.content_hash.removeprefix('sha256:'),
                'byte_count': output.size_bytes, 'mime': 'text/plain', 'estimated_tokens': output.size_bytes//3,
                'pages': 0, 'estimated_chunks': max(1, output.size_bytes//1000),
                'expected_version': 0 if prior is None else int(prior['version'])})
            source_id = registered['resource_id']
            with self.store.connect() as connection:
                connection.execute('BEGIN IMMEDIATE')
                self._current(connection, work)
                retrieval_actor = DreamRetrievalMaintenanceBridge(self.store, retrieval)._principal(
                    connection, work, 'memory', 'retrieval_incremental')
                source = SQLiteRetrievalMaintenanceTransaction(connection, self.store.deployment_id).source(source_id)
                if source.state.value != 'active':
                    service = retrieval.maintenance_service.with_unit_of_work(
                        build_transaction_bound_rag_maintenance_uow(self.store, connection, defer_commit=True),
                        audit=SQLiteObservationBridge(self.store, transaction=connection))
                    context = MutationContext(retrieval_actor, request_id, request_id, source_id, source.guard)
                    service.admit_source_maintenance(SourceMaintenanceCommand(context, source_id, source.kind,
                        source.source_version, source.visible_watermark, source.content_hash, 'incremental'))
                connection.commit()
        with self.store.connect() as connection:
            source = connection.execute('SELECT * FROM retrieval_sources WHERE source_id=? AND owner_scope=?',
                (source_id, scope)).fetchone()
            jobs = connection.execute('SELECT status FROM retrieval_jobs WHERE source_id=? AND owner_scope=?',
                (source_id, scope)).fetchall()
        if source['status'] != 'active' or not jobs or any(row['status'] != 'succeeded' for row in jobs):
            return None
        return {'artifact_id': artifact.artifact_id, 'version': artifact.revision,
            'content_hash': artifact.content_hash.removeprefix('sha256:'), 'execution_id': execution_id,
            'derived_artifact_id': output.artifact_id, 'text_hash': output.content_hash.removeprefix('sha256:'),
            'retrieval_source_id': source_id, 'content_ready': True}
