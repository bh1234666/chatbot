"""Atomic derivation bindings inside the existing Artifact owner's write transaction."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Callable

from src.domain.artifacts import ArtifactRef


def artifact_ref(value: dict[str, Any]) -> ArtifactRef:
    labels = value.get("labels", {})
    return ArtifactRef(
        artifact_id=value["artifact_id"], revision=value["revision"],
        content_hash=value["content_hash"], media_claims=tuple(value["media_claims"]),
        owner_scope=value["owner_scope"], size_bytes=value.get("size_bytes"),
        parent_refs=tuple(artifact_ref(item) for item in value.get("parent_refs", ())),
        labels=tuple(sorted(labels.items())) if isinstance(labels, dict)
        else tuple(tuple(item) for item in labels))


@dataclass(frozen=True)
class DerivedArtifactWrite:
    owner_scope: str
    parents: tuple[ArtifactRef, ...]
    media_claims: tuple[str, ...]
    labels: tuple[tuple[str, str], ...]
    expected_hash: str
    authority_guard: Callable[[Any], None] | None = None

    @property
    def intent_id(self) -> str:
        values = [value for key, value in self.labels if key == "transform_intent"]
        if len(values) != 1 or not isinstance(values[0], str) or not values[0]:
            raise ValueError("derived artifact requires one persisted transform intent")
        return values[0]

    def ref(self, artifact_id: str, size: int) -> ArtifactRef:
        return ArtifactRef(artifact_id, 1, self.expected_hash, self.media_claims,
                           self.owner_scope, size, self.parents, self.labels)

    def validate(self, connection, deployment_id: str, owner_scope: str,
                 digest: str, size: int) -> ArtifactRef | None:
        """Fence identity and parents before bytes, and again in the commit transaction."""
        if self.owner_scope != owner_scope or self.expected_hash != "sha256:" + digest:
            raise ValueError("derived artifact owner or output hash mismatch")
        if self.authority_guard is not None:
            self.authority_guard(connection)
        candidate = self.ref("validation", size)
        if not candidate.parent_refs or any(ref.owner_scope != owner_scope for ref in self.parents):
            raise ValueError("derived artifact parents must belong to the bound owner")
        if len(dict(self.labels)) != len(self.labels):
            raise ValueError("derived artifact labels must be unique")
        row = connection.execute(
            "SELECT intent_json FROM artifact_transform_intents "
            "WHERE deployment_id=? AND owner_scope=? AND intent_id=?",
            (deployment_id, owner_scope, self.intent_id)).fetchone()
        if row is None:
            raise ValueError("derived artifact transform intent is not persisted")
        intent = json.loads(row["intent_json"])
        inputs = tuple(artifact_ref(value) for value in intent["input_refs"])
        if (inputs != self.parents or dict(self.labels).get("capability") !=
                intent["capability_id"] + "@" + intent["capability_version"]):
            raise ValueError("derived artifact differs from persisted transform intent")
        for parent in self.parents:
            current = connection.execute(
                "SELECT blob_hash,size FROM artifacts WHERE artifact_id=? AND owner_scope=? "
                "AND version=? AND status='COMMITTED'",
                (parent.artifact_id, owner_scope, parent.revision)).fetchone()
            if (current is None or parent.content_hash != "sha256:" + current["blob_hash"]
                    or parent.size_bytes is not None and parent.size_bytes != current["size"]):
                raise ValueError("derived artifact parent revision is unavailable")
        prior = find_derivation(connection, deployment_id, owner_scope, intent_id=self.intent_id)
        if prior is not None and prior != self.ref(prior.artifact_id, size):
            raise ValueError("transform intent already owns a different derived artifact")
        return prior

    def commit(self, connection, deployment_id: str, artifact_id: str,
               size: int, created_at: str) -> None:
        connection.execute(
            "INSERT INTO artifact_derivations "
            "(artifact_id,deployment_id,owner_scope,intent_id,ref_json,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (artifact_id, deployment_id, self.owner_scope, self.intent_id,
             json.dumps(self.ref(artifact_id, size).canonical_value(), ensure_ascii=False,
                        sort_keys=True, separators=(",", ":")), created_at))


def find_derivation(connection, deployment_id: str, owner_scope: str, *,
                    intent_id: str | None = None, artifact_id: str | None = None) -> ArtifactRef | None:
    if (intent_id is None) == (artifact_id is None):
        raise ValueError("exactly one derivation identity is required")
    row = connection.execute(
        "SELECT d.ref_json,a.artifact_id,a.owner_scope,a.version,a.blob_hash,a.size,a.status "
        "FROM artifact_derivations d JOIN artifacts a ON a.artifact_id=d.artifact_id "
        "WHERE d.deployment_id=? AND d.owner_scope=? AND "
        + ("d.intent_id=?" if intent_id is not None else "d.artifact_id=?"),
        (deployment_id, owner_scope, intent_id if intent_id is not None else artifact_id)).fetchone()
    if row is None:
        return None
    ref = artifact_ref(json.loads(row["ref_json"]))
    if (row["status"] != "COMMITTED" or ref.artifact_id != row["artifact_id"]
            or ref.owner_scope != owner_scope or row["owner_scope"] != owner_scope
            or ref.revision != row["version"] or ref.content_hash != "sha256:" + row["blob_hash"]
            or ref.size_bytes != row["size"]):
        raise LookupError("persisted derived artifact revision is unavailable")
    return ref


def artifact_lineage_visible(connection, deployment_id: str, owner_scope: str, artifact_id: str,
                             *, content_hash: str | None = None, byte_count: int | None = None,
                             _content_authority: bool = False) -> bool:
    """Read current original Artifact/derivation/intent rows in the caller transaction.

    The iterative walk admits shared DAG parents, rejects cycles and missing or
    foreign revisions, and never creates a visibility projection or repair job.
    """
    try:
        typed = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifact_derivations'").fetchone()
        active, complete = set(), set()
        stack = [(artifact_id, None, False)]
        while stack:
            identity, expected, leaving = stack.pop()
            if leaving:
                active.remove(identity); complete.add(identity); continue
            if identity in active: return False
            row = connection.execute('SELECT * FROM artifacts WHERE artifact_id=?', (identity,)).fetchone()
            if row is None or row['owner_scope'] != owner_scope or row['status'] != 'COMMITTED': return False
            if expected is not None and (expected.owner_scope != owner_scope or expected.artifact_id != identity
                    or expected.revision != row['version'] or expected.content_hash != 'sha256:' + row['blob_hash']
                    or expected.size_bytes is not None and expected.size_bytes != row['size']): return False
            if identity == artifact_id and (content_hash is not None and content_hash.removeprefix('sha256:') != row['blob_hash']
                    or byte_count is not None and byte_count != row['size']): return False
            metadata = connection.execute('SELECT * FROM artifact_metadata WHERE artifact_id=?', (identity,)).fetchone()
            if metadata is None: return False
            if (_content_authority and metadata['producer'] == 'memory-tree'
                    and not _memory_tree_content_visible(connection, deployment_id, owner_scope, row, metadata)):
                return False
            derived = connection.execute('SELECT * FROM artifact_derivations WHERE artifact_id=?', (identity,)).fetchone() if typed else None
            parents = []
            if derived is not None:
                if derived['deployment_id'] != deployment_id or derived['owner_scope'] != owner_scope: return False
                ref = artifact_ref(json.loads(derived['ref_json']))
                if (ref.artifact_id != identity or ref.owner_scope != owner_scope or ref.revision != row['version']
                        or ref.content_hash != 'sha256:' + row['blob_hash'] or ref.size_bytes != row['size']
                        or not ref.parent_refs or expected is not None and ref != expected): return False
                intent = connection.execute('SELECT intent_json FROM artifact_transform_intents '
                    'WHERE deployment_id=? AND owner_scope=? AND intent_id=?',
                    (deployment_id, owner_scope, derived['intent_id'])).fetchone()
                if intent is None: return False
                intent_value = json.loads(intent['intent_json'])
                if tuple(artifact_ref(item) for item in intent_value['input_refs']) != ref.parent_refs: return False
                if dict(ref.labels).get('transform_intent') != derived['intent_id']: return False
                if dict(ref.labels).get('capability') != intent_value['capability_id'] + '@' + intent_value['capability_version']: return False
                parents = [(parent.artifact_id, parent) for parent in ref.parent_refs]
            else:
                if metadata['transform'] == 'v5-capability-workflow' or expected is not None and expected.parent_refs: return False
            legacy_parent = metadata['parent_ref']
            if isinstance(legacy_parent, str) and legacy_parent.startswith('artifact:'):
                parts = legacy_parent[9:].rsplit('@', 1)
                parent_id = parts[0]
                parent_version = int(parts[1]) if len(parts) == 2 else None
                if parents:
                    if not any(parent_id == value.artifact_id and (parent_version is None or parent_version == value.revision)
                               for _,value in parents): return False
                else:
                    parent = connection.execute('SELECT version FROM artifacts WHERE artifact_id=? AND owner_scope=?',
                        (parent_id, owner_scope)).fetchone()
                    if parent is None or parent_version is not None and parent_version != parent['version']: return False
                    parents = [(parent_id, None)]
            if identity in complete: continue
            active.add(identity); stack.append((identity, None, True))
            stack.extend((parent_id, parent, False) for parent_id,parent in parents)
        return True
    except (ValueError, TypeError, KeyError, LookupError, AttributeError, RecursionError):
        return False


def _memory_tree_content_visible(connection, deployment_id, owner_scope, artifact, metadata):
    """Read the original committed tree proof; prepared Artifact bytes grant no authority."""
    from pathlib import Path
    from src.adapters.sqlite.repository import SQLiteStorageUnitOfWork
    from src.domain.storage import RetrievalNamespace, OwnerScope
    from src.domain.storage.errors import StorageError
    try:
        transform = metadata['transform']
        if not isinstance(transform, str) or not transform.startswith('memory-tree:'):
            return False
        node_id = transform.removeprefix('memory-tree:')
        row = connection.execute("SELECT data_json FROM kb_nodes WHERE owner_scope=? AND node_id=? "
            "AND producer='retrieval-memory-tree'", (owner_scope, node_id)).fetchone()
        if row is None:
            return False
        proof = json.loads(row['data_json'])
        if (proof.get('deployment_id') != deployment_id
                or proof.get('summary_artifact_ref') != 'artifact:' + artifact['artifact_id']
                or proof.get('summary_hash') != artifact['blob_hash']):
            return False
        # Retired tree navigation is not itself content revocation. Every original
        # citation must still be readable even for an archived summary revision.
        namespace = RetrievalNamespace(deployment_id, OwnerScope(owner_scope), proof['domain_id'])
        citations = proof['citation_ids'].split('\n')
        if not 1 <= len(citations) <= 10000 or len(set(citations)) != len(citations):
            return False
        registrations = connection.execute("SELECT classification_json FROM retrieval_sources WHERE deployment_id=? "
            "AND owner_scope=? AND domain_id=? AND source_ref=? AND source_kind='memory_record' "
            "AND content_hash=? AND byte_count=?", (deployment_id, owner_scope, namespace.domain_id,
                artifact['artifact_id'], artifact['blob_hash'], artifact['size'])).fetchall()
        if len(registrations) != 1:
            return False
        identity = (json.loads(registrations[0]['classification_json']).get('_source_identity') or {}).get('memory_tree')
        expected_identity = {'node_id': node_id, 'root_node_id': proof['root_node_id'],
            'parent_node_id': proof['parent_node_id'] or None, 'depth': proof['depth'],
            'tree_version': proof['tree_version'], 'rebuild_watermark': proof['rebuild_watermark'],
            'source_citation_count': len(citations)}
        if identity != expected_identity:
            return False
        with SQLiteStorageUnitOfWork(Path('.'), connection=connection) as tx:
            for citation_id in citations:
                source = connection.execute("SELECT s.* FROM retrieval_citations c JOIN retrieval_sources s "
                    "ON s.deployment_id=c.deployment_id AND s.owner_scope=c.owner_scope "
                    "AND s.domain_id=c.domain_id AND s.source_id=c.source_id WHERE c.deployment_id=? "
                    "AND c.owner_scope=? AND c.domain_id=? AND c.citation_id=?",
                    (deployment_id, owner_scope, namespace.domain_id, citation_id)).fetchone()
                if source is None or (json.loads(source['classification_json']).get('_source_identity') or {}).get('memory_tree'):
                    return False
                if source['source_kind'] == 'memory_record':
                    binding = connection.execute("SELECT 1 FROM memory_retrieval_bindings b JOIN memories m "
                        "ON m.memory_id=b.memory_id AND m.owner_scope=b.owner_scope WHERE b.source_id=? "
                        "AND b.owner_scope=? AND b.status='ACTIVE' AND m.status='COMMITTED'",
                        (source['source_id'], owner_scope)).fetchone()
                    if binding is None:
                        return False
                if tx.retrieval_citation(namespace=namespace, citation_id=citation_id) is None:
                    return False
        return True
    except (ValueError, TypeError, KeyError, LookupError, StorageError):
        return False


def artifact_content_visible(connection, deployment_id: str, owner_scope: str, artifact_id: str,
                             *, content_hash: str | None = None, byte_count: int | None = None) -> bool:
    """Original Artifact read authority, including all tree-summary ancestor dependencies."""
    return artifact_lineage_visible(connection, deployment_id, owner_scope, artifact_id,
        content_hash=content_hash, byte_count=byte_count, _content_authority=True)
