"""F3 DDL object interfaces; statements are declared, never applied here."""

import hashlib
import json
from collections.abc import Mapping

GENERIC_PROCESS_HANDLES = (
    "CREATE TABLE IF NOT EXISTS generic_process_handles ("
    "deployment_id TEXT NOT NULL,owner_scope TEXT NOT NULL,"
    "process_handle_id TEXT NOT NULL,process_lease_ref TEXT NOT NULL,"
    "process_identity_hash TEXT NOT NULL,argv_hash TEXT NOT NULL,"
    "cwd_ref TEXT NOT NULL,environment_ref_set_hash TEXT NOT NULL,"
    "stdout_artifact_ref TEXT,stderr_artifact_ref TEXT,"
    "state TEXT NOT NULL CHECK(state IN ('PENDING','STARTING','RUNNING',"
    "'CHECKPOINTED','STOPPING','EXITED','FAILED','CANCELLED','UNKNOWN',"
    "'CLEANING','CLOSED')),activation_epoch INTEGER NOT NULL,"
    "lease_epoch INTEGER NOT NULL,fencing_token INTEGER NOT NULL,"
    "checkpoint_ref TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
    "PRIMARY KEY(deployment_id,owner_scope,process_handle_id));"
)

GENERIC_PROCESS_OBSERVATIONS = (
    "CREATE TABLE IF NOT EXISTS generic_process_observations ("
    "deployment_id TEXT NOT NULL,owner_scope TEXT NOT NULL,"
    "process_handle_id TEXT NOT NULL,sequence INTEGER NOT NULL,"
    "observation_type TEXT NOT NULL,state TEXT NOT NULL,receipt_ref TEXT,"
    "evidence_ref TEXT,occurred_at TEXT NOT NULL,"
    "PRIMARY KEY(deployment_id,owner_scope,process_handle_id,sequence));"
)

DDL_OBJECTS = {
    "generic_process_handles": GENERIC_PROCESS_HANDLES,
    "generic_process_observations": GENERIC_PROCESS_OBSERVATIONS,
}

DDL_OWNER = "CMP-06"
DDL_LOGICAL_OWNER = "CMP06_PROCESS_OWNER"

DDL_FINGERPRINT = "37c5800c8b1f0df279c40ccf3e49582e502a8ec3607b261062135350ce666ae9"


def ddl_fingerprint(ddl_objects: Mapping[str, str] = DDL_OBJECTS) -> str:
    """Return the stable digest of the declared object names and statements."""
    material = json.dumps(sorted(ddl_objects.items()), separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def assert_ddl_fingerprint(ddl_objects: Mapping[str, str] = DDL_OBJECTS) -> None:
    """Fail closed when the declaration differs from the reviewed baseline."""
    actual = ddl_fingerprint(ddl_objects)
    if actual != DDL_FINGERPRINT:
        raise RuntimeError("F3 DDL fingerprint mismatch")
