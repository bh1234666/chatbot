"""Explicit operator consolidation; retain publications and archive identity."""
from __future__ import annotations

import hashlib
import json

from .domain import DomainFault, new_id, utc_now


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _schema(tx):
    tx.execute("""CREATE TABLE IF NOT EXISTS persona_consolidations_v1(
        duplicate_id TEXT PRIMARY KEY,target_id TEXT NOT NULL,owner_scope TEXT NOT NULL,
        request_id TEXT NOT NULL,request_hash TEXT NOT NULL,backup_json TEXT NOT NULL,
        result_json TEXT NOT NULL,created_at TEXT NOT NULL,
        UNIQUE(owner_scope,request_id))""")


def _has_table(tx, table):
    return tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def _preserve_context(tx, owner, persona_id, archives, backup, now):
    ids = {r['archive_id'] for r in archives}
    for table in ('group_controls', 'group_memberships'):
        if not _has_table(tx, table):
            continue
        rows = tx.execute(f'SELECT rowid,channel_binding_json FROM {table}').fetchall()
        for row in rows:
            binding = json.loads(row['channel_binding_json'] or '{}')
            if binding.get('active_archive_id') not in ids or binding.get('active_persona_id') != persona_id:
                continue
            backup.setdefault(table, []).append(dict(row))
            binding['persona_version'] = 1
            tx.execute(f'UPDATE {table} SET channel_binding_json=? WHERE rowid=?', (_json(binding), row['rowid']))
    if not _has_table(tx, 'qq_archive_warm_context'):
        return
    for row in tx.execute('SELECT * FROM qq_archive_warm_context WHERE owner_scope=? AND persona_id=?', (owner, persona_id)).fetchall():
        if row['archive_id'] not in ids:
            continue
        backup.setdefault('warm_context', []).append(dict(row))
        revision = new_id('persona-merge-context')
        tx.execute('INSERT INTO qq_archive_warm_revisions(revision_id,owner_scope,persona_id,group_id,archive_id,persona_version,'
            'previous_revision_id,before_context_json,after_context_json,before_sources_json,after_sources_json,change_reason,reason_source,recorded_at,'
            'before_coverage_json,after_coverage_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (revision, owner, persona_id, row['group_id'], row['archive_id'], 1, row['revision_id'],
             row['context_json'], row['context_json'], row['sources_json'], row['sources_json'],
             'Operator consolidated the same persona into v1; memory and its sources are unchanged',
             'persona.consolidated', now, row['coverage_json'], row['coverage_json']))
        # Preserve source freshness; a merge is not a new conversational observation.
        tx.execute('UPDATE qq_archive_warm_context SET persona_version=1,version=version+1,revision_id=? '
                   'WHERE owner_scope=? AND persona_id=? AND group_id=? AND archive_id=?',
                   (revision, owner, persona_id, row['group_id'], row['archive_id']))


def restore_managed_default(port):
    """An explicit merge supersedes the bundled seed on every later boot."""
    duplicate = str((port.manifest.get("qq") or {}).get("stable_id") or "default-qq-chat-bot")
    with port.store._write_lock, port.store.connect() as tx:
        _schema(tx)
        merged = tx.execute("SELECT * FROM persona_consolidations_v1 WHERE duplicate_id=? AND owner_scope=?",
                            (duplicate, port.deployment_scope)).fetchone()
        if not merged:
            return False
        row = tx.execute("SELECT * FROM persona_records_v2 WHERE persona_id=? AND owner_scope=?",
                         (merged["target_id"], port.deployment_scope)).fetchone()
        if not row:
            raise RuntimeError("Consolidated QQ persona is missing; bundled seed cannot replace it")
        # Active bindings remain the authority, including a later explicit draft.
        binding = tx.execute("SELECT * FROM persona_channel_bindings_v2 WHERE binding_id=?",
                             ("binding:qq:builtin-default",)).fetchone()
        if not binding or binding["persona_id"] != row["persona_id"]:
            raise RuntimeError("Consolidated QQ default binding is missing")
        port.manifest['qq'] = {**port.manifest['qq'], 'stable_id': row['persona_id'],
                               'version': binding['persona_version'], 'name': row['name'], 'alias': row['alias']}
    return True


def consolidate(port, principal, persona_id, body):
    port._require_admin(principal)
    keys = {"request_id", "expected_version", "duplicate_id", "duplicate_expected_version",
            "description", "system_prompt"}
    if (not isinstance(body, dict) or set(body) != keys
            or not isinstance(body["request_id"], str) or not 8 <= len(body["request_id"]) <= 128
            or type(body["expected_version"]) is not int
            or type(body["duplicate_expected_version"]) is not int
            or not isinstance(body["duplicate_id"], str) or body["duplicate_id"] == persona_id):
        raise DomainFault(422, "PERSONA_MERGE_INVALID", "validation", "Exact merge versions and definition are required")
    duplicate_id = body["duplicate_id"]
    digest = hashlib.sha256(_json([persona_id, body]).encode()).hexdigest()
    with port.store._write_lock, port.store.connect() as tx:
        tx.execute("BEGIN IMMEDIATE")
        _schema(tx)
        previous = tx.execute("SELECT * FROM persona_consolidations_v1 WHERE owner_scope=? AND request_id=?",
                              (principal.owner_scope, body["request_id"])).fetchone()
        if previous:
            if previous["request_hash"] != digest:
                raise DomainFault(409, "IDEMPOTENCY_CONFLICT", "conflict", "Merge request changed")
            return json.loads(previous["result_json"])
        rows = [tx.execute("SELECT * FROM persona_records_v2 WHERE persona_id=? AND owner_scope=?",
                           (identity, principal.owner_scope)).fetchone() for identity in (persona_id, duplicate_id)]
        if any(row is None for row in rows):
            raise DomainFault(404, "PERSONA_NOT_FOUND", "not_found", "Both owned personas must exist")
        current, duplicate = rows
        if any(row["status"] != "PUBLISHED" for row in rows) or (
                current["version"], duplicate["version"]) != (body["expected_version"], body["duplicate_expected_version"]):
            raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Merge requires both exact published versions")
        if (persona_id == (port.manifest.get("local_agent") or {}).get("stable_id")
                or duplicate_id != (port.manifest.get("qq") or {}).get("stable_id")):
            raise DomainFault(422, "PERSONA_MERGE_INVALID", "validation", "Only an unused QQ seed can be consolidated")
        if tx.execute("SELECT 1 FROM persona_published_versions_v2 WHERE persona_id=? AND version=1", (persona_id,)).fetchone():
            raise DomainFault(409, "PERSONA_VERSION_OCCUPIED", "conflict", "Publication v1 already exists and cannot be overwritten")
        # Do not silently transfer another persona's memories, relationships or voice.
        for table in ("qq_archives", "persona_archive_social_states", "persona_evolution_states",
                      "persona_group_social_states", "persona_user_relationship_states"):
            if tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                if tx.execute(f"SELECT 1 FROM {table} WHERE persona_id=? LIMIT 1", (duplicate_id,)).fetchone():
                    raise DomainFault(409, "PERSONA_MERGE_HAS_EXPERIENCE", "conflict", "Duplicate has separate experience; explicit reconciliation is required")
        definition = {"description": body["description"], "system_prompt": body["system_prompt"]}
        name, alias, description, parameters, capabilities, secret = port._definition(definition, current)
        bindings = [dict(r) for r in tx.execute("SELECT * FROM persona_channel_bindings_v2 WHERE persona_id IN (?,?)", (persona_id, duplicate_id))]
        if any(r["owner_scope"] != principal.owner_scope or r["channel"] != "qq" for r in bindings):
            raise DomainFault(409, "PERSONA_MERGE_SCOPE_CONFLICT", "conflict", "Bindings must belong to the exact QQ owner")
        archives = [dict(r) for r in tx.execute("SELECT * FROM qq_archives WHERE persona_id=?", (persona_id,))]
        if any(r["owner_scope"] != principal.owner_scope for r in archives):
            raise DomainFault(409, "PERSONA_MERGE_SCOPE_CONFLICT", "conflict", "Archives must belong to the exact owner")
        if _has_table(tx, 'qq_archive_summary_windows') and tx.execute(
                'SELECT 1 FROM qq_archive_summary_windows WHERE owner_scope=? AND persona_id=? AND pending=1 LIMIT 1',
                (principal.owner_scope, persona_id)).fetchone():
            raise DomainFault(409, 'PERSONA_MERGE_MEMORY_BUSY', 'concurrency', 'Wait for pending archive memory before consolidation', retryable=True)
        backup = {"personas": [dict(r) for r in rows], "bindings": bindings, "archives": archives}
        for row in rows:
            port._save_published(tx, row)
        now = utc_now()
        fingerprint = port._definition_fingerprint(name, alias, description, parameters, capabilities, secret)
        tx.execute("UPDATE persona_records_v2 SET version=1,description=?,secret_prompt=?,source_fingerprint=?,updated_at=? WHERE persona_id=?",
                   (description, secret, fingerprint, now, persona_id))
        merged = tx.execute("SELECT * FROM persona_records_v2 WHERE persona_id=?", (persona_id,)).fetchone()
        port._save_published(tx, merged)
        tx.execute("UPDATE persona_channel_bindings_v2 SET persona_id=?,persona_version=1,version=version+1,updated_at=? WHERE persona_id IN (?,?)",
                   (persona_id, now, persona_id, duplicate_id))
        tx.execute("UPDATE qq_archives SET persona_version=1,persona_fingerprint=?,version=version+1,updated_at=? WHERE persona_id=? AND owner_scope=?",
                   (port._fingerprint(merged), now, persona_id, principal.owner_scope))
        _preserve_context(tx, principal.owner_scope, persona_id, archives, backup, now)
        tx.execute("DELETE FROM persona_records_v2 WHERE persona_id=? AND owner_scope=?", (duplicate_id, principal.owner_scope))
        result = {"persona": port._public_view(merged), "merged_id": duplicate_id,
                  "archives_preserved": len(archives), "bindings_updated": len(bindings), "request_id": body["request_id"]}
        tx.execute("INSERT INTO persona_consolidations_v1 VALUES(?,?,?,?,?,?,?,?)",
                   (duplicate_id, persona_id, principal.owner_scope, body["request_id"], digest, _json(backup), _json(result), now))
        port.store._append_event(tx, "persona:"+persona_id, "persona.consolidated", principal.principal_id,
                                {k: v for k, v in result.items() if k != "persona"})
        tx.commit()
        port.manifest['qq'] = {**port.manifest['qq'], 'stable_id': persona_id, 'version': 1,
                               'name': merged['name'], 'alias': merged['alias']}
        return result
