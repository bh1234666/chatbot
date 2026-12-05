"""Independent SQLite owner adapter for scoped capability-mount records."""

from __future__ import annotations

import json
import sqlite3

from src.domain.generic_capabilities.catalog.scoped_mount import (
    MountGrantCeiling, MountScope, MountState, ScopedCapabilityMount, ScopedMountError,
)


SCOPED_MOUNT_DDL = """
CREATE TABLE IF NOT EXISTS generic_scoped_capability_mounts (
  owner_scope TEXT NOT NULL,
  mount_id TEXT NOT NULL,
  capability_id TEXT NOT NULL,
  capability_version TEXT NOT NULL,
  deployed_capability_ref TEXT NOT NULL,
  explicit_user_request_ref TEXT NOT NULL,
  authority_ref TEXT NOT NULL,
  workspace_scope TEXT,
  mount_scope TEXT NOT NULL CHECK (mount_scope IN ('OWNER','WORKSPACE')),
  state TEXT NOT NULL CHECK (state IN ('ACTIVE','DISABLED','RETIRED')),
  grant_ceiling_json TEXT NOT NULL,
  revision INTEGER NOT NULL CHECK (revision >= 1),
  PRIMARY KEY (owner_scope, mount_id),
  CHECK ((mount_scope = 'WORKSPACE' AND workspace_scope IS NOT NULL) OR
         (mount_scope <> 'WORKSPACE' AND workspace_scope IS NULL))
)
"""


class SqliteScopedMountRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.connection.execute(SCOPED_MOUNT_DDL)

    @staticmethod
    def _mount(row: tuple[object, ...]) -> ScopedCapabilityMount:
        return ScopedCapabilityMount(
            owner_scope=str(row[0]), mount_id=str(row[1]), capability_id=str(row[2]),
            capability_version=str(row[3]), deployed_capability_ref=str(row[4]),
            explicit_user_request_ref=str(row[5]), authority_ref=str(row[6]),
            workspace_scope=None if row[7] is None else str(row[7]),
            mount_scope=MountScope(str(row[8])), state=MountState(str(row[9])),
            grant_ceiling=MountGrantCeiling(**json.loads(str(row[10]))), revision=int(row[11]),
        )

    def create(self, mount: ScopedCapabilityMount) -> ScopedCapabilityMount:
        try:
            with self.connection:
                self.connection.execute(
                    "INSERT INTO generic_scoped_capability_mounts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (mount.owner_scope, mount.mount_id, mount.capability_id,
                     mount.capability_version, mount.deployed_capability_ref,
                     mount.explicit_user_request_ref, mount.authority_ref,
                     mount.workspace_scope, mount.mount_scope.value, mount.state.value,
                     json.dumps({
                         "capability_ids": mount.grant_ceiling.capability_ids,
                         "permissions": mount.grant_ceiling.permissions,
                         "effect_classes": mount.grant_ceiling.effect_classes,
                         "resource_budget": mount.grant_ceiling.resource_budget,
                         "deadline_epoch_ms": mount.grant_ceiling.deadline_epoch_ms,
                     }, separators=(",", ":")), mount.revision),
                )
        except sqlite3.IntegrityError as exc:
            raise ScopedMountError("mount identity already exists or violates persistence contract") from exc
        return mount

    def read(self, *, owner_scope: str, mount_id: str) -> ScopedCapabilityMount | None:
        row = self.connection.execute(
            "SELECT * FROM generic_scoped_capability_mounts WHERE owner_scope=? AND mount_id=?",
            (owner_scope, mount_id),
        ).fetchone()
        return None if row is None else self._mount(row)

    def update(self, mount: ScopedCapabilityMount, *, expected_revision: int) -> ScopedCapabilityMount:
        with self.connection:
            cursor = self.connection.execute(
                "UPDATE generic_scoped_capability_mounts SET state=?, revision=? "
                "WHERE owner_scope=? AND mount_id=? AND revision=?",
                (mount.state.value, mount.revision, mount.owner_scope, mount.mount_id, expected_revision),
            )
        if cursor.rowcount != 1:
            raise ScopedMountError("mount update lost its revision race")
        return mount

    def active_for_owner(self, *, owner_scope: str) -> tuple[ScopedCapabilityMount, ...]:
        rows = self.connection.execute(
            "SELECT * FROM generic_scoped_capability_mounts WHERE owner_scope=? AND state='ACTIVE' "
            "ORDER BY mount_id", (owner_scope,),
        ).fetchall()
        return tuple(self._mount(row) for row in rows)
