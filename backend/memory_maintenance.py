"""Durable admission from the Memory owner to the original Retrieval and Dream owners."""
from __future__ import annotations

import hashlib
import json
import threading
from .domain import Principal, future, utc_now


class MemoryMaintenance:
    def __init__(self, bridge):
        self.bridge, self.store = bridge, bridge.store
        self.lock = threading.RLock()
        with self.store._write_lock, self.store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            new = not tx.execute("SELECT 1 FROM sqlite_master WHERE name='memory_index_work'").fetchone()
            tx.execute("""CREATE TABLE IF NOT EXISTS memory_index_work(
                owner_scope TEXT, memory_id TEXT, actor_id TEXT NOT NULL, event_id TEXT NOT NULL,
                operation TEXT NOT NULL, next_at TEXT NOT NULL DEFAULT '', error TEXT,
                PRIMARY KEY(owner_scope,memory_id))""")
            tx.execute("""CREATE TABLE IF NOT EXISTS memory_tree_changes(
                owner_scope TEXT PRIMARY KEY, actor_id TEXT NOT NULL, event_id TEXT NOT NULL,
                next_at TEXT NOT NULL DEFAULT '', error TEXT)""")
            if new:
                # Adopt pre-upgrade events in commit order, including a replacement later forgotten.
                for event in tx.execute("""SELECT m.owner_scope,m.memory_id,e.* FROM domain_events e
                    JOIN memories m ON e.stream_id='memory:'||m.memory_id
                    WHERE e.event_type IN ('memory.committed','memory.forgotten') ORDER BY e.rowid"""):
                    self.record(tx, event['owner_scope'], event['memory_id'], event['actor_id'],
                                event['event_id'], 'commit' if event['event_type']=='memory.committed' else 'forget')
            tx.commit()

    @staticmethod
    def record(tx, scope, identity, actor, event, operation):
        items = [(identity, 'index' if operation == 'commit' else 'remove')]
        if operation == 'commit':
            old = tx.execute("SELECT old_memory_id FROM memory_supersessions WHERE owner_scope=? AND new_memory_id=?",
                             (scope, identity)).fetchone()
            if old:
                items.append((old[0], 'remove'))
        for target, action in items:
            tx.execute("INSERT OR REPLACE INTO memory_index_work VALUES(?,?,?,?,?,'',NULL)",
                       (scope, target, actor, event, action))
            if action == 'remove':
                tx.execute("UPDATE memory_retrieval_bindings SET status='REMOVING' WHERE owner_scope=? "
                           "AND memory_id=? AND status!='REMOVED'", (scope, target))
        tx.execute("INSERT OR REPLACE INTO memory_tree_changes VALUES(?,?,?,'',NULL)", (scope, actor, event))

    def actor(self, tx, row, admin=False):
        p = tx.execute("SELECT * FROM principals WHERE principal_id=? AND owner_scope=? AND status='ACTIVE'",
                       (row['actor_id'], row['owner_scope'])).fetchone()
        caps = set(json.loads(p['capabilities_json'])) if p else set()
        required = {'retrieval.write','retrieval.domain.select','retrieval.domain:memory'}
        if admin:
            required.add('retrieval.admin')
        if not required <= caps:
            raise PermissionError('Original memory actor no longer has retrieval authority')
        return Principal('', p['principal_id'], p['principal_type'], p['owner_scope'], tuple(sorted(caps)), '', future(1))

    def apply(self, standard, scope, memory_id, *, foreground=False):
        with self.lock:
            with self.store.connect() as tx:
                row = tx.execute("SELECT * FROM memory_index_work WHERE owner_scope=? AND memory_id=?",
                                 (scope, memory_id)).fetchone()
            if not row:
                return True
            try:
                with self.store.connect() as tx:
                    actor = self.actor(tx, row, admin=row['operation']=='remove')
                memory = standard.memory_get(actor, memory_id)
                if row['operation'] == 'index':
                    if memory['status'] != 'COMMITTED':
                        return False
                    complete = self.bridge.ensure_source(actor, memory, foreground=foreground)
                else:
                    self.bridge.removed(actor, memory_id)
                    complete = True
                reason = None if complete else 'waiting_index'
            except Exception as exc:
                complete, reason = False, type(exc).__name__
            with self.store.connect() as tx:
                key = (scope, memory_id, row['event_id'])
                if complete:
                    tx.execute("DELETE FROM memory_index_work WHERE owner_scope=? AND memory_id=? AND event_id=?", key)
                else:
                    tx.execute("UPDATE memory_index_work SET error=?,next_at=? WHERE owner_scope=? AND memory_id=? "
                               "AND event_id=?", (reason, future(.25), *key))
            return complete

    def scan(self, standard):
        with self.store.connect() as tx:
            pending = tx.execute("SELECT owner_scope,memory_id FROM memory_index_work WHERE next_at<=? "
                                 "ORDER BY next_at,rowid LIMIT 8", (utc_now(),)).fetchall()
        for row in pending:
            if standard._automatic_dream_stopping(): return
            # An HTTP caller may be waiting on its embedding provider. The scheduler
            # must remain stoppable and free to service previously admitted Dream work.
            if not self.lock.acquire(blocking=False):
                break
            try:
                self.apply(standard, *row)
            finally:
                self.lock.release()
        with self.store.connect() as tx:
            changes = tx.execute("SELECT * FROM memory_tree_changes t WHERE next_at<=? AND NOT EXISTS "
                "(SELECT 1 FROM memory_index_work i WHERE i.owner_scope=t.owner_scope) ORDER BY next_at,rowid LIMIT 8",
                (utc_now(),)).fetchall()
        for row in changes:
            if standard._automatic_dream_stopping(): return
            scope, event = row['owner_scope'], row['event_id']
            try:
                with self.store.connect() as tx:
                    actor = self.actor(tx,row,admin=True)
                    definition = tx.execute("SELECT version FROM maintenance_definitions WHERE definition_id="
                                            "'dream.memory-tree-rebuild'").fetchone()
                    if tx.execute("SELECT 1 FROM maintenance_work WHERE target_scope=? AND definition_id="
                                  "'dream.memory-tree-rebuild' AND status IN ('WAITING','RUNNING','PAUSED') LIMIT 1",
                                  (scope,)).fetchone():
                        continue
                    # The builder checks every original source, including tool logs. Never admit an
                    # incomplete snapshot while the retrieval owner is still preparing a source.
                    if tx.execute("""SELECT 1 FROM retrieval_sources s WHERE deployment_id=? AND owner_scope=?
                        AND source_kind IN ('memory_record','tool_log') AND status NOT IN ('tombstoned','deleted')
                        AND json_extract(classification_json,'$._source_identity.memory_tree') IS NULL
                        AND (status!='active' OR (source_kind='memory_record' AND NOT EXISTS(
                          SELECT 1 FROM memory_retrieval_bindings b JOIN memories m USING(owner_scope,memory_id)
                          WHERE b.owner_scope=s.owner_scope AND b.source_id=s.source_id
                          AND b.status='ACTIVE' AND m.status='COMMITTED'))) LIMIT 1""",
                        (self.store.deployment_id, scope)).fetchone():
                        raise ValueError('Waiting for current original retrieval sources')
                watermark = hashlib.sha256(json.dumps([self.store.deployment_id,scope,'memory',event]).encode()).hexdigest()
                standard.maintenance_trigger(actor, {'definition_id':'dream.memory-tree-rebuild','target_scope':scope,
                    'expected_version':definition['version'],'watermark':watermark,
                    'idempotency_key':'memory-tree:'+watermark,'defer_execution':True})
                with self.store.connect() as tx:
                    tx.execute("DELETE FROM memory_tree_changes WHERE owner_scope=? AND event_id=?", (scope,event))
            except Exception as exc:
                with self.store.connect() as tx:
                    tx.execute("UPDATE memory_tree_changes SET next_at=?,error=? WHERE owner_scope=? AND event_id=?",
                               (future(.25), type(exc).__name__, scope,event))
