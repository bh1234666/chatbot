"""Validated Dream suggestions delegate to the original Control Artifact owner.

Cleanup only retires expired operational circuits and obsolete derived indexes.
No business records, files, or immutable shared blobs are removed here.
"""
from __future__ import annotations
import hashlib
import json
from types import SimpleNamespace
from .artifact_wal import fingerprint, recovery_descriptor, reservation_snapshot
from .domain import DomainFault, scope_contains, utc_now

STORAGE_CATEGORIES = frozenset({'workspace_cleanup', 'artifact_wal_recovery'})


class DreamStorageMaintenanceBridge:
    def __init__(self, store, control):
        if control is None or control.store is not store:
            raise ValueError('Original Control Artifact owner is not bound')
        self.store, self.control = store, control

    def validate(self, connection, work, category):
        current = connection.execute('SELECT * FROM maintenance_work WHERE maintenance_id=?',
            (work['maintenance_id'],)).fetchone()
        definition = connection.execute('SELECT * FROM maintenance_definitions WHERE definition_id=?',
            (work['definition_id'],)).fetchone()
        lease = connection.execute('SELECT * FROM resource_leases WHERE lease_id=?',
            (work['lease_id'],)).fetchone()
        grant = None if lease is None else connection.execute('SELECT * FROM resource_grants WHERE grant_id=?',
            (lease['grant_id'],)).fetchone()
        pool = 'dream-pool:' + self.store.deployment_id
        fence = connection.execute('SELECT current_fencing FROM dream_resource_fences WHERE resource_key=?',
            (pool,)).fetchone()
        policy = connection.execute('SELECT version,data_json FROM resource_policy WHERE deployment_id=?',
            (self.store.deployment_id,)).fetchone()
        scheduled = connection.execute("SELECT actor_id,payload_json FROM domain_events WHERE stream_id=? "
            "AND event_type='maintenance.scheduled' ORDER BY stream_seq LIMIT 1",
            ('maintenance:' + work['maintenance_id'],)).fetchone()
        actor = None if scheduled is None else connection.execute(
            "SELECT * FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",
            (scheduled['actor_id'], work['owner_scope'])).fetchone()
        scheduled_payload = {} if scheduled is None else json.loads(scheduled['payload_json'])
        if (actor is None or 'system.operator' not in json.loads(actor['capabilities_json'])
                or any(scheduled_payload.get(key) != work[key] for key in ('definition_id', 'definition_version', 'target_scope'))
                or not scope_contains(work['owner_scope'], work['target_scope'])):
            raise DomainFault(403, 'DREAM_STORAGE_AUTHORITY_REVOKED', 'authorization',
                              'Original maintenance operator authority is unavailable')
        if (current is None or current['status'] != 'RUNNING'
                or any(current[k] != work[k] for k in ('activation_epoch', 'lease_id', 'fencing_token',
                    'owner_scope', 'target_scope', 'definition_id', 'definition_version'))
                or definition is None or definition['category'] != category
                or definition['version'] != work['definition_version'] or not definition['is_dream']
                or definition['status'] not in {'ENABLED', 'PUBLISHED'}
                or json.loads(definition['payload_json']).get('enabled') is False
                or lease is None or lease['status'] != 'ACTIVE' or lease['expires_at'] <= utc_now()
                or lease['owner_scope'] != work['owner_scope']
                or lease['holder'] != 'maintenance:' + work['maintenance_id']
                or lease['fencing_token'] != work['fencing_token']
                or fence is None or fence[0] != work['fencing_token']
                or grant is None or grant['status'] != 'ACTIVE'
                or grant['owner_scope'] != work['owner_scope'] or grant['capability'] != 'maintenance.dream'
                or json.loads(grant['selector_json']) != {'pool': pool}
                or json.loads(grant['amount_json']) != {'slots': 1}
                or policy is None or grant['policy_version'] != policy['version']
                or not grant['policy_json'] or hashlib.sha256(grant['policy_json'].encode()).hexdigest() != grant['policy_hash']
                or json.loads(grant['policy_json']) != json.loads(policy['data_json'])):
            raise DomainFault(409, 'DREAM_STORAGE_FENCED', 'concurrency',
                              'Original maintenance resource grant, lease, definition or policy changed')
        # A view of a real persisted actor, not a new Principal/database identity.
        return SimpleNamespace(principal_id=actor['principal_id'], owner_scope=actor['owner_scope'])

    def _snapshot(self, connection, table, record_id, scope):
        if table == 'artifact_writes':
            return reservation_snapshot(connection, record_id, scope)
        if table == 'maintenance_circuits':
            row = connection.execute('SELECT * FROM maintenance_circuits WHERE definition_id=? AND target_scope=?',
                (record_id, scope)).fetchone()
            return None if row is None else dict(row)
        if table == 'artifact_search_index':
            row = connection.execute('SELECT * FROM artifact_search_index WHERE artifact_id=? AND owner_scope=?',
                (record_id, scope)).fetchone()
            if row is None: return None
            source = connection.execute('SELECT * FROM artifacts WHERE artifact_id=? AND owner_scope=?',
                (record_id, scope)).fetchone()
            return {'index': dict(row), 'source': None if source is None else dict(source)}
        raise ValueError('Unsupported storage maintenance table')

    def _eligible(self, connection, work, table, snapshot):
        scopes = [row[0] for row in connection.execute(
            "SELECT target_scope FROM maintenance_work WHERE maintenance_id<>? "
            "AND status IN ('WAITING','RUNNING','PAUSED')", (work['maintenance_id'],))]
        scopes += [row[0] for row in connection.execute(
            "SELECT owner_scope FROM operations WHERE kind<>'maintenance' "
            "AND status NOT IN ('completed','failed','canceled','unknown')")]
        if any(scope_contains(scope, work['target_scope']) or scope_contains(work['target_scope'], scope)
               for scope in scopes): return False
        if table == 'maintenance_circuits':
            return snapshot['expires_at'] <= utc_now()
        source, index = snapshot['source'], snapshot['index']
        return (source is None or source['status'] != 'COMMITTED'
            or source['version'] != index['source_version'] or source['blob_hash'] != index['source_hash'])

    def project_inputs(self, connection, work, category):
        # Projection is read-only; authority and all source conditions are checked
        # again inside the original commit transaction, including caller fixtures.
        scope = work['target_scope']
        if not scope_contains(work['owner_scope'], scope): raise ValueError('Foreign storage maintenance scope')
        records = []
        if category == 'artifact_wal_recovery':
            records = [('artifact_writes', row[0]) for row in connection.execute(
                "SELECT reservation_id FROM artifact_writes WHERE owner_scope=? AND status<>'COMMITTED' "
                'ORDER BY reservation_id', (scope,))]
        elif category == 'workspace_cleanup':
            records = [('maintenance_circuits', row[0]) for row in connection.execute(
                'SELECT definition_id FROM maintenance_circuits WHERE target_scope=? ORDER BY definition_id', (scope,))]
            records += [('artifact_search_index', row[0]) for row in connection.execute(
                'SELECT artifact_id FROM artifact_search_index WHERE owner_scope=? ORDER BY artifact_id', (scope,))]
        result = []
        for table, record_id in records:
            snapshot = self._snapshot(connection, table, record_id, scope)
            if category == 'workspace_cleanup' and not self._eligible(connection, work, table, snapshot): continue
            result.append({'id': record_id, 'table': table, 'source_snapshot': snapshot,
                           'source_fingerprint': fingerprint(snapshot)})
        return result

    def consume(self, connection, work, category, facts, previous):
        if not connection.in_transaction: raise RuntimeError('Storage owner transaction is required')
        principal = self.validate(connection, work, category)
        receipts = list(previous.get('storage_receipts') or [])
        seen = {(item['table'], item['id']) for item in receipts}
        for fact in facts:
            table, operation = fact.get('table'), fact.get('operation')
            if table == 'dream_task_idempotency': continue
            allowed = {'artifact_writes'} if category == 'artifact_wal_recovery' else {
                'maintenance_circuits', 'artifact_search_index'}
            if table not in allowed: raise ValueError('Dream storage emitted an unsupported effect table')
            key = fact.get('key') or {}
            record_id = key.get('id')
            if key.get('owner_scope') != work['target_scope'] or not isinstance(record_id, str):
                raise ValueError('Dream storage fact has a foreign target')
            if (table, record_id) in seen: continue
            expected_operation = 'RECOVER_ARTIFACT_WRITE' if table == 'artifact_writes' else 'DELETE_WHERE_VERSION'
            if operation != expected_operation: raise ValueError('Unsupported storage maintenance operation')
            expected = (fact.get('values') or {}).get('source_snapshot')
            if not isinstance(expected, dict) or (fact.get('preconditions') or {}).get('source_fingerprint') != fingerprint(expected):
                raise ValueError('Storage maintenance snapshot is missing or inconsistent')
            actual = self._snapshot(connection, table, record_id, work['target_scope'])
            result = {'state': 'RETAINED', 'reason': 'source_changed'}
            if actual == expected:
                self.validate(connection, work, category)
                if table == 'artifact_writes':
                    result = self.control.recover_artifact_write(connection, principal, actual,
                        lambda: self.validate(connection, work, category))
                elif self._eligible(connection, work, table, actual):
                    # Exact source equality above plus BEGIN IMMEDIATE is the CAS.
                    if table == 'maintenance_circuits':
                        deleted = connection.execute('DELETE FROM maintenance_circuits WHERE definition_id=? AND target_scope=?',
                            (record_id, work['target_scope'])).rowcount
                    else:
                        deleted = connection.execute('DELETE FROM artifact_search_index WHERE artifact_id=? AND owner_scope=?',
                            (record_id, work['target_scope'])).rowcount
                    if deleted != 1: raise ValueError('Storage cleanup source changed during commit')
                    result = {'state': 'DELETED', 'reason': 'expired_transient_or_obsolete_derived'}
                else: result = {'state': 'RETAINED', 'reason': 'current_or_active_work'}
            receipt = {'table': table, 'id': record_id, **result}
            if table == 'artifact_writes':
                descriptor = recovery_descriptor(expected)
                receipt['original_producer'] = None if descriptor is None else descriptor.get('producer')
            receipts.append(receipt); seen.add((table, record_id))
            self.store._append_event(connection, 'maintenance:' + work['maintenance_id'],
                'maintenance.storage_result', principal.principal_id, receipt)
        return {'storage_receipts': receipts,
                'storage_completion_semantics': 'candidate_processing_only',
                'storage_processed_items': len(receipts),
                'storage_recovered_items': sum(item['state'] == 'RECOVERED' for item in receipts),
                'storage_deleted_items': sum(item['state'] == 'DELETED' for item in receipts),
                'storage_retained_items': sum(item['state'] == 'RETAINED' for item in receipts)}
