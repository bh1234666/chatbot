"""Immutable embedding identity of an existing retrieval index generation."""
from __future__ import annotations

import json

from src.domain.retrieval import ValidationError, canonical_hash, stable_id


MODEL_FIELDS = ("provider_id", "model_id", "model_version", "normalization", "dimensions")
FIXTURE = {"provider_id": "local-deterministic", "model_id": "hash16",
           "model_version": "det-hash16-v1", "normalization": "l2", "dimensions": 16}
FIXTURE_FINGERPRINT = canonical_hash([FIXTURE[key] for key in MODEL_FIELDS])


def embedding_fingerprint(identity):
    return canonical_hash([identity[key] for key in MODEL_FIELDS])


def read_index_identity(tx, row):
    scope = tuple(row[key] for key in ("deployment_id", "owner_scope", "domain_id", "index_id", "generation"))
    binding = tx.execute("SELECT identity_json FROM retrieval_index_embedding_identities "
        "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND index_id=? AND generation=?", scope).fetchone()
    if binding is None:
        # Exact historical fixture recognition is a compatibility identity,
        # never a fallback for an unknown model that happens to have 16 dims.
        if row["embedding_fingerprint"] != FIXTURE_FINGERPRINT or row["dimensions"] != 16:
            raise ValidationError("retrieval generation has no persisted embedding identity")
        identity = {**FIXTURE, "parser_policy_version": "parser-v1", "chunk_policy_version": "chunk-v1",
            "namespace": stable_id("ns", *scope[:3], int(row["generation"]))}
    else:
        identity = json.loads(binding[0])
    expected = {*MODEL_FIELDS, "parser_policy_version", "chunk_policy_version", "namespace"}
    if (type(identity) is not dict or set(identity) != expected
            or identity["dimensions"] != row["dimensions"]
            or embedding_fingerprint(identity) != row["embedding_fingerprint"]):
        raise ValidationError("persisted embedding identity differs from index generation")
    return identity


def save_index_identity(tx, index):
    scope = (index.deployment_id, index.owner_scope.value, index.domain_id, index.index_id, index.generation)
    identity = {key: getattr(index, key) for key in (*MODEL_FIELDS,
        "parser_policy_version", "chunk_policy_version", "namespace")}
    serialized = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    row = tx.execute("SELECT embedding_fingerprint,dimensions FROM retrieval_indexes "
        "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND index_id=? AND generation=?", scope).fetchone()
    if (row is None or row["embedding_fingerprint"] != embedding_fingerprint(identity)
            or row["dimensions"] != identity["dimensions"]):
        raise ValidationError("embedding identity cannot change within a generation")
    existing = tx.execute("SELECT identity_json FROM retrieval_index_embedding_identities "
        "WHERE deployment_id=? AND owner_scope=? AND domain_id=? AND index_id=? AND generation=?", scope).fetchone()
    if existing is not None:
        if json.loads(existing[0]) != identity:
            raise ValidationError("embedding identity cannot change within a generation")
        return
    tx.execute("INSERT INTO retrieval_index_embedding_identities VALUES(?,?,?,?,?,?)", scope + (serialized,))
