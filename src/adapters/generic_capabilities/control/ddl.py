"""F4 CMP-02 DDL object interfaces; statements are declared, never applied."""

import hashlib
import json
from collections.abc import Mapping

GENERIC_CANCEL_SCOPES = (
    "CREATE TABLE IF NOT EXISTS generic_cancel_scopes ("
    "deployment_id TEXT NOT NULL,owner_scope TEXT NOT NULL,"
    "cancel_scope_id TEXT NOT NULL,task_id TEXT NOT NULL,"
    "task_revision INTEGER NOT NULL,goal_revision INTEGER NOT NULL,"
    "activation_epoch INTEGER NOT NULL,cancellation_watermark INTEGER NOT NULL,"
    "cause TEXT NOT NULL,state TEXT NOT NULL,target_refs_json TEXT NOT NULL,"
    "requested_at TEXT NOT NULL,closed_at TEXT,"
    "PRIMARY KEY(deployment_id,owner_scope,cancel_scope_id));"
)

GENERIC_CANCEL_ACKNOWLEDGEMENTS = (
    "CREATE TABLE IF NOT EXISTS generic_cancel_acknowledgements ("
    "deployment_id TEXT NOT NULL,owner_scope TEXT NOT NULL,"
    "cancel_scope_id TEXT NOT NULL,target_ref TEXT NOT NULL,"
    "target_owner TEXT NOT NULL,outcome TEXT NOT NULL CHECK(outcome IN ("
    "'ACKNOWLEDGED','CONFIRMED_NOT_APPLIED','APPLIED','UNKNOWN')),"
    "receipt_ref TEXT NOT NULL,observed_at TEXT NOT NULL,"
    "PRIMARY KEY(deployment_id,owner_scope,cancel_scope_id,target_ref));"
)

DDL_OBJECTS = {
    "generic_cancel_scopes": GENERIC_CANCEL_SCOPES,
    "generic_cancel_acknowledgements": GENERIC_CANCEL_ACKNOWLEDGEMENTS,
}

DDL_OWNER = "CMP-02"
DDL_LOGICAL_OWNER = "CMP02_CANCEL_OWNER"
DDL_APPLICATION_AUTHORIZED = False

DDL_FINGERPRINT = "de34f0f43ef6f055db87c064c3b1e042b43f92fd1ec65916f2be600ea9fb88ed"


def ddl_fingerprint(ddl_objects: Mapping[str, str] = DDL_OBJECTS) -> str:
    """Return the stable digest of the declared object names and statements."""
    material = json.dumps(sorted(ddl_objects.items()), separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def assert_ddl_fingerprint(ddl_objects: Mapping[str, str] = DDL_OBJECTS) -> None:
    """Fail closed when the declaration differs from the reviewed baseline."""
    actual = ddl_fingerprint(ddl_objects)
    if actual != DDL_FINGERPRINT:
        raise RuntimeError("F4 DDL fingerprint mismatch")
