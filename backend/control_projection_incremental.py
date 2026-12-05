"""Incremental replay of appended control events, fenced by the durable revision.

The cache is disposable. Any unaccounted change (including a peer rebuild,
source edit/deletion, policy change or public-row corruption) requires the
existing full replay. Only a committed, revision-matched replay updates it.
"""
from __future__ import annotations

import json


EVENT_TYPES = (
    "artifact.snapshot", "artifact.committed", "artifact.deleted",
    "resource.grant_snapshot", "resource.grant_issued", "resource.grant_released",
    "resource.grant_revoked", "resource.lease_snapshot", "resource.lease_released",
    "resource.lease_revoked",
)


def install_pending_events(connection):
    connection.execute("CREATE TABLE IF NOT EXISTS control_projection_pending "
                       "(event_id TEXT PRIMARY KEY)")
    connection.execute("CREATE TABLE IF NOT EXISTS control_projection_pending_artifacts "
                       "(artifact_id TEXT PRIMARY KEY)")
    kinds = ",".join("'" + kind + "'" for kind in EVENT_TYPES)
    connection.execute(
        "CREATE TRIGGER IF NOT EXISTS control_projection_pending_insert "
        "AFTER INSERT ON domain_events WHEN NEW.event_type IN (" + kinds + ") "
        "BEGIN INSERT OR IGNORE INTO control_projection_pending VALUES(NEW.event_id); END")
    # Direct-upload WAL recovery publishes its artifact row in the same commit.
    # Track and recheck that row, rather than treating it as an unexplained edit.
    connection.execute(
        "CREATE TRIGGER IF NOT EXISTS control_projection_pending_artifact_insert "
        "AFTER INSERT ON artifact_projection BEGIN INSERT OR IGNORE INTO "
        "control_projection_pending_artifacts VALUES(NEW.artifact_id); END")
    # SQLite REPLACE can implicitly delete another row without DELETE triggers
    # when recursive_triggers is off (the default). Fence the old authoritative
    # row before either INSERT or UPDATE, including an unrelated new event type.
    # Each EXISTS uses an existing PK/unique index, rather than scanning history.
    conflicts = " OR ".join(
        "EXISTS(SELECT 1 FROM domain_events WHERE " + predicate +
        " AND event_type IN (" + kinds + "))" for predicate in (
            "event_id=NEW.event_id", "stream_id=NEW.stream_id AND stream_seq=NEW.stream_seq",
            "rowid=NEW.rowid"))
    for action in ('INSERT', 'UPDATE'):
        connection.execute(
            "CREATE TRIGGER IF NOT EXISTS control_projection_replace_" + action.lower() +
            " BEFORE " + action + " ON domain_events WHEN " + conflicts + " BEGIN "
            "UPDATE control_projection_revision SET revision=revision+1 WHERE singleton=1; END")
    # The artifact journal accounts for inserts, not implicit deletion of a
    # different row through an explicit rowid. Fence public-row replacement too.
    connection.execute(
        "CREATE TRIGGER IF NOT EXISTS control_projection_artifact_replace_insert "
        "BEFORE INSERT ON artifact_projection WHEN "
        "EXISTS(SELECT 1 FROM artifact_projection WHERE artifact_id=NEW.artifact_id) OR "
        "EXISTS(SELECT 1 FROM artifact_projection WHERE rowid=NEW.rowid) BEGIN "
        "UPDATE control_projection_revision SET revision=revision+1 WHERE singleton=1; END")


def event_key(row):
    return row["occurred_at"], row["event_id"]


def targets(row):
    payload = json.loads(row["payload_json"])
    kind = row["event_type"]
    result = []
    if kind.startswith("artifact."):
        result.append(("artifact_projection", payload.get("artifact_id")))
    if kind.startswith("resource.grant_"):
        result.append(("resource_grant_projection", payload.get("grant_id")))
    if kind.startswith("resource.lease_") or kind == "resource.grant_issued":
        result.append(("resource_lease_projection", payload.get("lease_id")))
    # Legacy non-text keys retain the full replay's SQLite coercion behavior.
    if any(identity and not isinstance(identity, str) for _, identity in result):
        raise ValueError("non-text control target requires full replay")
    return [(table, identity) for table, identity in result if identity]


class ControlProjectionCache:
    @classmethod
    def from_snapshot(cls, snapshot, plan):
        value = cls()
        value.revision = None
        value.source_ids = set(snapshot["sources"])
        value.groups = {}
        value.first_artifact = {}
        value.last_event = None
        value.policy = snapshot["policy"]
        value.expected = {table: dict(rows) for table, rows in snapshot["projections"].items()}
        try:
            for row in snapshot["sources"].values():
                value._add_row(row, value.groups, value.first_artifact)
                value.last_event = max(value.last_event or event_key(row), event_key(row))
        except ValueError:
            return None
        for table, _, deleted, changed in plan["changes"]:
            for (identity,) in deleted:
                value.expected[table].pop(identity, None)
            value.expected[table].update((row[0], row) for row in changed)
        return value

    @staticmethod
    def _add_row(row, groups, first):
        for target in targets(row):
            groups.setdefault(target, {})[row["event_id"]] = row
            if target[0] == "artifact_projection" and row["event_type"] in {
                    "artifact.snapshot", "artifact.committed"}:
                identity = target[1]
                first[identity] = min(first.get(identity, event_key(row)), event_key(row))

    def result(self):
        return {"artifact_count": len(self.expected["artifact_projection"]),
                "resource_count": len(self.expected["resource_grant_projection"])
                                  + len(self.expected["resource_lease_projection"])}

    def appended_rows(self, connection, revision):
        pending = connection.execute("SELECT event_id FROM control_projection_pending").fetchall()
        artifacts = connection.execute("SELECT artifact_id FROM control_projection_pending_artifacts").fetchall()
        # Every source insertion increments the existing cross-process revision.
        # Any other change makes this equality fail; never infer safety from IDs
        # or timestamps alone, and never accept a replaced existing event.
        if revision != self.revision + len(pending) + len(artifacts):
            return None
        if any(row[0] in self.source_ids for row in pending):
            return None
        rows = connection.execute(
            "SELECT e.* FROM control_projection_pending p "
            "JOIN domain_events e ON e.event_id=p.event_id").fetchall()
        if len(rows) != len(pending) or any(row["event_type"] not in EVENT_TYPES for row in rows):
            return None
        current_artifacts = {row[0]: tuple(row) for row in connection.execute(
            "SELECT a.* FROM control_projection_pending_artifacts p "
            "JOIN artifact_projection a ON a.artifact_id=p.artifact_id").fetchall()}
        if len(current_artifacts) != len(artifacts):
            return None
        return rows, current_artifacts

    def stage(self, control, appended):
        rows, current_artifacts = appended
        groups, first_updates = {}, {}
        try:
            for row in rows:
                self._add_row(row, groups, first_updates)
        except ValueError:
            return None
        for identity in current_artifacts:
            groups.setdefault(("artifact_projection", identity), {})
        affected = {table: set() for table in self.expected}
        sources = {}
        for target, new_rows in groups.items():
            table, identity = target
            affected[table].add(identity)
            sources.update(self.groups.get(target, {}))
            sources.update(new_rows)
        snapshot = {"sources": sources, "policy": self.policy, "states": (),
                    "projections": {table: {identity: self.expected[table][identity]
                        for identity in identities if identity in self.expected[table]}
                        for table, identities in affected.items()}}
        snapshot['projections']['artifact_projection'].update(current_artifacts)
        plan = control._control_projection_plan(snapshot)
        changes, expected_updates = [], {table: {} for table in affected}
        for table, columns, deleted, changed in plan["changes"]:
            # grant_issued contributes both a grant and a lease. A replay of one
            # target must not reset its untouched counterpart to that old event.
            deleted = tuple(row for row in deleted if row[0] in affected[table])
            changed = tuple(row for row in changed if row[0] in affected[table])
            changes.append((table, columns, deleted, changed))
            expected_updates[table].update((identity, None) for (identity,) in deleted)
            expected_updates[table].update((row[0], row) for row in plan['_expected_rows'][table]
                                            if row[0] in affected[table])
        counts = {table: len(current) + sum(
            (1 if identity not in current and row is not None else
             -1 if identity in current and row is None else 0)
            for identity, row in expected_updates[table].items())
            for table, current in self.expected.items()}
        first = dict(self.first_artifact)
        for identity, key in first_updates.items():
            first[identity] = min(first.get(identity, key), key)
        artifact_watermark = None
        if first:
            identity = max(first, key=first.__getitem__)
            item = expected_updates["artifact_projection"].get(
                identity, self.expected["artifact_projection"].get(identity))
            if item is not None:
                artifact_watermark = item[-1]
        last_event = max([event_key(row) for row in rows] +
                         ([self.last_event] if self.last_event is not None else []), default=None)
        artifact_count = counts["artifact_projection"]
        resource_count = counts["resource_grant_projection"] + counts["resource_lease_projection"]
        plan.update(changes=changes, states=(
            ("artifact", artifact_count, artifact_watermark),
            ("resource", resource_count, last_event[1] if last_event else None)),
            result={"artifact_count": artifact_count, "resource_count": resource_count})
        return plan, {"groups": groups, "first": first, "last": last_event,
                      "expected": expected_updates, "ids": [row["event_id"] for row in rows]}

    def accept(self, delta, revision):
        for target, rows in delta["groups"].items():
            self.groups.setdefault(target, {}).update(rows)
        for table, values in delta["expected"].items():
            for identity, row in values.items():
                if row is None:
                    self.expected[table].pop(identity, None)
                else:
                    self.expected[table][identity] = row
        self.first_artifact = delta["first"]
        self.last_event = delta["last"]
        self.source_ids.update(delta["ids"])
        self.revision = revision
