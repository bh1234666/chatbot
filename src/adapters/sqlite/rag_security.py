"""Concrete SQLite authority adapters for the public RAGSecurityService.

All decisions are derived from committed Store rows.  Caller booleans, labels,
prefixes and supplied receipts are never accepted as authority.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import uuid
from typing import Any
from contextlib import contextmanager

from src.application.shared.rag_security import RAGSecurityService
from src.domain.security.model import IdentityEnvelope, OwnerScope, PermissionDenied, PrincipalIdentity
from src.domain.security.rag import (
    IndexJobDemand,
    IndexJobLimits,
    ProviderTrustEvidence,
    ProviderTrustExpectation,
    RAGAuditFact,
    RAGDeniedAuditFact,
    RetrievalAuthority,
    RetrievalResourceKind,
    RetrievalResourceSnapshot,
    RetrievalTool,
    canonical_hash,
)


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise PermissionDenied()
    return parsed.astimezone(timezone.utc)


def _json(value: str, *, name: str) -> dict[str, Any]:
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError) as exc:
        raise PermissionDenied() from exc
    if type(decoded) is not dict:
        raise PermissionDenied()
    return decoded


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _principal_row(tx: sqlite3.Connection, principal: PrincipalIdentity,
                   deployment_id: str) -> tuple[sqlite3.Row, frozenset[str]]:
    if (type(principal) is not PrincipalIdentity
            or principal.identity.deployment_id != deployment_id):
        raise PermissionDenied()
    row = tx.execute("SELECT * FROM principals WHERE principal_id=? AND status='ACTIVE'",
                     (principal.principal_id,)).fetchone()
    if row is None or row["owner_scope"] != principal.identity.owner_scope.value:
        raise PermissionDenied()
    try:
        raw = json.loads(row["capabilities_json"])
    except (TypeError, ValueError) as exc:
        raise PermissionDenied() from exc
    if (type(raw) is not list or not raw
            or any(type(item) is not str or not item for item in raw)):
        raise PermissionDenied()
    capabilities = frozenset(raw)
    # The request principal may omit authority but can never add it.
    if not principal.capabilities <= capabilities:
        raise PermissionDenied()
    return row, capabilities


def source_artifact_visible(transaction, deployment_id: str, owner_scope: str, source_id: str) -> bool:
    """Source visibility follows the original Artifact ancestor authority."""
    source = transaction.execute('SELECT source_kind,source_ref,content_hash,byte_count,domain_id,classification_json FROM retrieval_sources '
        'WHERE deployment_id=? AND owner_scope=? AND source_id=?',
        (deployment_id, owner_scope, source_id)).fetchone()
    if source is None: return False
    if source['source_kind'] == 'tool_log': return True
    tree = (json.loads(source['classification_json']).get('_source_identity') or {}).get('memory_tree')
    if tree is None and source['source_kind'] == 'memory_record':
        # Source registration can already exist when a memory commit is interrupted. Only
        # artifacts produced by the Memory owner require its live binding; generic RAG
        # memory records keep the original Artifact authority contract.
        metadata = transaction.execute("SELECT producer FROM artifact_metadata WHERE artifact_id=?",
                                       (source['source_ref'],)).fetchone()
        if metadata and metadata[0] == 'memory-rag-maintenance':
            current = transaction.execute("SELECT 1 FROM memory_retrieval_bindings b JOIN memories m "
                "ON m.owner_scope=b.owner_scope AND m.memory_id=b.memory_id WHERE b.owner_scope=? "
                "AND b.source_id=? AND b.artifact_id=? AND b.status='ACTIVE' AND m.status='COMMITTED'",
                (owner_scope,source_id,source['source_ref'])).fetchone()
            if not current:
                return False
    if tree is not None:
        from pathlib import Path
        from src.domain.retrieval import MemoryTreeIdentity, ValidationError
        from src.domain.storage import RetrievalNamespace, OwnerScope
        from src.domain.storage.errors import StorageError
        from src.adapters.sqlite.repository import SQLiteStorageUnitOfWork
        try:
            identity = MemoryTreeIdentity(**tree)
            namespace = RetrievalNamespace(deployment_id, OwnerScope(owner_scope), source['domain_id'])
            with SQLiteStorageUnitOfWork(Path('.'), connection=transaction) as tx:
                if tx.memory_tree_version(namespace=namespace) != identity.tree_version:
                    return False
                row = transaction.execute("SELECT data_json FROM kb_nodes WHERE owner_scope=? AND node_id=? "
                    "AND producer='retrieval-memory-tree'", (owner_scope, identity.node_id)).fetchone()
                if row is None: return False
                data = json.loads(row['data_json'])
                if (data.get('deployment_id') != deployment_id or data.get('domain_id') != source['domain_id']
                        or data.get('tree_version') != identity.tree_version
                        or data.get('root_node_id') != identity.root_node_id
                        or data.get('stale') or data.get('ineligible')
                        or data.get('summary_artifact_ref') != 'artifact:' + source['source_ref']
                        or data.get('summary_hash') != source['content_hash']): return False
                citations = str(data.get('citation_ids', '')).split('\n')
                if len(citations) != identity.source_citation_count: return False
                for citation_id in citations:
                    dependency = transaction.execute("SELECT s.classification_json FROM retrieval_citations c "
                        "JOIN retrieval_sources s ON s.deployment_id=c.deployment_id AND s.owner_scope=c.owner_scope "
                        "AND s.domain_id=c.domain_id AND s.source_id=c.source_id WHERE c.deployment_id=? "
                        "AND c.owner_scope=? AND c.domain_id=? AND c.citation_id=?",
                        (deployment_id, owner_scope, source['domain_id'], citation_id)).fetchone()
                    if dependency is None or (json.loads(dependency['classification_json']).get('_source_identity') or {}).get('memory_tree'):
                        return False
                    if tx.retrieval_citation(namespace=namespace, citation_id=citation_id) is None: return False
        except (ValueError, TypeError, KeyError, RuntimeError, ValidationError, StorageError):
            return False
    from src.adapters.sqlite.artifact_derivation import artifact_content_visible
    return artifact_content_visible(transaction, deployment_id, owner_scope, source['source_ref'],
        content_hash=source['content_hash'], byte_count=source['byte_count'])


class _TransactionBound:
    def __init__(self, store, transaction: sqlite3.Connection | None = None) -> None:
        self._store = store
        self._transaction = transaction

    @contextmanager
    def _connection(self):
        if self._transaction is not None:
            yield self._transaction
        else:
            with self._store.connect() as connection:
                yield connection


class SQLiteRetrievalPermissionAdapter(_TransactionBound):
    def __init__(self, store, clock: SystemSecurityClockAdapter,
                 transaction: sqlite3.Connection | None = None) -> None:
        super().__init__(store, transaction)
        self._clock = clock

    def authority(self, principal: PrincipalIdentity, tool: RetrievalTool,
                  domains: tuple[str, ...], resource_id: str) -> RetrievalAuthority:
        if (type(tool) is not RetrievalTool or type(domains) is not tuple
                or not 1 <= len(domains) <= 32 or len(set(domains)) != len(domains)
                or any(type(item) is not str or not 1 <= len(item) <= 80 for item in domains)
                or type(resource_id) is not str or not resource_id):
            raise PermissionDenied()
        with self._connection() as tx:
            row, capabilities = _principal_row(tx, principal, self._store.deployment_id)
            required = {"retrieval.domain.select", tool.value,
                        *(f"retrieval.domain:{domain}" for domain in domains)}
            if not required <= capabilities:
                raise PermissionDenied()
            placeholders = ",".join("?" for _ in domains)
            active = tx.execute(
                f"SELECT domain_id FROM retrieval_domains WHERE deployment_id=? AND owner_scope=? "
                f"AND status='active' AND domain_id IN ({placeholders})",
                (self._store.deployment_id, row["owner_scope"], *domains)).fetchall()
            if {item["domain_id"] for item in active} != set(domains):
                raise PermissionDenied()
            if not self._resource_exists(tx, row["owner_scope"], tool, resource_id, domains):
                raise PermissionDenied()
            snapshot = _digest({"principal": dict(row), "capabilities": sorted(capabilities),
                                "tool": tool.value, "domains": domains,
                                "resource_id": resource_id})
        identity = IdentityEnvelope(self._store.deployment_id,
            OwnerScope(row["owner_scope"]), principal.identity.correlation_id, resource_id)
        return RetrievalAuthority(identity, tool, domains, snapshot, 1,
                                  self._clock.now() + timedelta(minutes=5))

    def _resource_exists(self, tx, owner_scope, tool, resource_id, domains) -> bool:
        if tool is RetrievalTool.BUILD_INDEX:
            row = tx.execute("SELECT 1 FROM retrieval_sources WHERE deployment_id=? AND owner_scope=? "
                             "AND source_id=? AND domain_id IN (" + ",".join("?" for _ in domains) + ") "
                             "AND status NOT IN ('tombstoned','deleted')",
                             (self._store.deployment_id, owner_scope, resource_id, *domains)).fetchone()
        elif tool is RetrievalTool.DOMAIN_QUERY:
            row = tx.execute("SELECT 1 FROM retrieval_indexes WHERE deployment_id=? AND owner_scope=? "
                             "AND index_id=? AND domain_id IN (" + ",".join("?" for _ in domains) + ") "
                             "AND active=1 AND status='ready'",
                             (self._store.deployment_id, owner_scope, resource_id, *domains)).fetchone()
        else:
            row = tx.execute("SELECT 1 FROM retrieval_citations WHERE deployment_id=? AND owner_scope=? "
                             "AND citation_id=? AND domain_id IN (" + ",".join("?" for _ in domains) + ")",
                             (self._store.deployment_id, owner_scope, resource_id, *domains)).fetchone()
        return row is not None


class SQLiteRetrievalCurrentStateAdapter(_TransactionBound):
    def __init__(self, store, transaction: sqlite3.Connection | None = None) -> None:
        super().__init__(store, transaction)

    def current(self, principal: PrincipalIdentity, kind: RetrievalResourceKind,
                resource_id: str) -> RetrievalResourceSnapshot:
        if type(kind) is not RetrievalResourceKind or type(resource_id) is not str or not resource_id:
            raise PermissionDenied()
        with self._connection() as tx:
            row, capabilities = _principal_row(tx, principal, self._store.deployment_id)
            if kind is RetrievalResourceKind.SOURCE:
                facts = self._source(tx, row["owner_scope"], resource_id)
            elif kind is RetrievalResourceKind.INDEX:
                facts = self._index(tx, row["owner_scope"], resource_id)
            elif kind is RetrievalResourceKind.CHUNK:
                facts = self._chunk(tx, row["owner_scope"], resource_id)
            else:
                facts = self._citation(tx, row["owner_scope"], resource_id)
            domain_capability = f"retrieval.domain:{facts['domain_id']}"
            current_permission = ("retrieval.domain.select" in capabilities
                                  and domain_capability in capabilities)
            classification = _json(facts["classification_json"], name="classification")
            retention = classification.get("retention_state", "retained")
            if retention not in {"retained", "retention_limited", "tombstoned", "deleted"}:
                raise PermissionDenied()
            current_permission = (current_permission
                                  and classification.get("permission_state", "granted")
                                      in {"granted", "authorized", "allowed"}
                                  and classification.get("read_allowed", True) is True)
            if kind is not RetrievalResourceKind.INDEX:
                current_permission = current_permission and source_artifact_visible(
                    tx, self._store.deployment_id, row["owner_scope"], facts["source_id"])
            tombstoned = facts["source_status"] in {"tombstoned", "deleted"}
            identity = IdentityEnvelope(self._store.deployment_id,
                OwnerScope(row["owner_scope"]), principal.identity.correlation_id, resource_id)
            return RetrievalResourceSnapshot(
                identity, kind, facts["domain_id"], int(facts["resource_version"]),
                facts["source_id"], int(facts["source_version"]), facts["source_hash"],
                facts.get("index_id"), facts.get("index_generation"), facts.get("index_version"),
                facts.get("chunk_id"), facts.get("chunk_hash"), facts.get("citation_id"),
                facts.get("span_hash"), facts["state"], retention, tombstoned,
                current_permission)

    def _source(self, tx, owner, resource_id):
        row = tx.execute("SELECT s.*,s.version resource_version,s.content_hash source_hash,"
                         "s.status source_status,s.status state FROM retrieval_sources s "
                         "WHERE s.deployment_id=? AND s.owner_scope=? AND s.source_id=?",
                         (self._store.deployment_id, owner, resource_id)).fetchone()
        if row is None or int(row["visible_watermark"]) != int(row["source_version"]):
            raise PermissionDenied()
        return dict(row)

    def _index(self, tx, owner, resource_id):
        row = tx.execute(
            "SELECT i.domain_id,i.index_id,i.generation index_generation,i.version index_version,"
            "i.version resource_version,i.status state,s.source_id,s.source_version,"
            "s.content_hash source_hash,s.status source_status,s.classification_json "
            "FROM retrieval_indexes i JOIN retrieval_chunks c ON c.deployment_id=i.deployment_id "
            "AND c.owner_scope=i.owner_scope AND c.domain_id=i.domain_id AND c.index_id=i.index_id "
            "AND c.generation=i.generation JOIN retrieval_sources s ON s.deployment_id=c.deployment_id "
            "AND s.owner_scope=c.owner_scope AND s.domain_id=c.domain_id AND s.source_id=c.source_id "
            "WHERE i.deployment_id=? AND i.owner_scope=? AND i.index_id=? AND i.active=1 "
            "AND i.status='ready' AND s.status='active' AND s.source_version=c.source_version "
            "AND s.visible_watermark=s.source_version "
            "ORDER BY c.source_id,c.ordinal LIMIT 1",
            (self._store.deployment_id, owner, resource_id)).fetchone()
        if row is None:
            raise PermissionDenied()
        return dict(row)

    def _chunk(self, tx, owner, resource_id):
        row = tx.execute(
            "SELECT c.domain_id,c.index_id,c.generation index_generation,i.version index_version,"
            "1 resource_version,c.chunk_id,c.text_hash chunk_hash,c.span_json,c.status state,"
            "s.source_id,s.source_version,s.content_hash source_hash,s.status source_status,"
            "s.classification_json FROM retrieval_chunks c JOIN retrieval_indexes i ON "
            "i.deployment_id=c.deployment_id AND i.owner_scope=c.owner_scope AND i.domain_id=c.domain_id "
            "AND i.index_id=c.index_id AND i.generation=c.generation JOIN retrieval_sources s ON "
            "s.deployment_id=c.deployment_id AND s.owner_scope=c.owner_scope AND s.domain_id=c.domain_id "
            "AND s.source_id=c.source_id WHERE c.deployment_id=? AND c.owner_scope=? AND c.chunk_id=? "
            "AND i.active=1 AND i.status='ready' AND c.status='active' AND s.source_version=c.source_version",
            (self._store.deployment_id, owner, resource_id)).fetchone()
        if row is None:
            raise PermissionDenied()
        facts = dict(row)
        facts["span_hash"] = _json(row["span_json"], name="span").get("span_hash")
        return facts

    def _citation(self, tx, owner, resource_id):
        citation = tx.execute(
            "SELECT c.*,q.index_snapshot_json,s.status source_status,"
            "s.classification_json,s.content_hash source_hash,s.source_version current_source_version,"
            "s.visible_watermark FROM retrieval_citations c JOIN retrieval_queries q ON "
            "q.deployment_id=c.deployment_id AND q.owner_scope=c.owner_scope AND q.query_id=c.query_id "
            "JOIN retrieval_sources s ON s.deployment_id=c.deployment_id "
            "AND s.owner_scope=c.owner_scope AND s.domain_id=c.domain_id AND s.source_id=c.source_id "
            "WHERE c.deployment_id=? AND c.owner_scope=? AND c.citation_id=?",
            (self._store.deployment_id, owner, resource_id)).fetchone()
        if citation is None:
            raise PermissionDenied()
        try:
            snapshots = json.loads(citation["index_snapshot_json"])
        except (TypeError, ValueError) as exc:
            raise PermissionDenied() from exc
        if type(snapshots) is not list:
            raise PermissionDenied()
        matches = [item for item in snapshots if type(item) is dict
                   and item.get("domain_id") == citation["domain_id"]]
        if len(matches) != 1:
            raise PermissionDenied()
        snapshot = matches[0]
        index_id = snapshot.get("index_id")
        generation = snapshot.get("index_generation")
        index = tx.execute(
            "SELECT version,status,active FROM retrieval_indexes WHERE deployment_id=? "
            "AND owner_scope=? AND domain_id=? AND index_id=? AND generation=?",
            (self._store.deployment_id, owner, citation["domain_id"],
             index_id, generation)).fetchone()
        chunk = tx.execute(
            "SELECT text_hash,span_json,status FROM retrieval_chunks WHERE deployment_id=? "
            "AND owner_scope=? AND domain_id=? AND index_id=? AND generation=? "
            "AND chunk_id=? AND source_id=? AND source_version=?",
            (self._store.deployment_id, owner, citation["domain_id"], index_id,
             generation, citation["chunk_id"], citation["source_id"],
             citation["source_version"])).fetchone()
        if (index is None or chunk is None or index["status"] != "ready"
                or int(index["active"]) != 1 or chunk["status"] != "active"
                or citation["source_status"] != "active"
                or int(citation["current_source_version"]) != int(citation["source_version"])
                or int(citation["visible_watermark"]) != int(citation["source_version"])
                or citation["source_hash"] != citation["content_hash"]
                or chunk["span_json"] != citation["span_json"]):
            raise PermissionDenied()
        facts = dict(citation)
        facts.update({"index_id": index_id, "index_generation": int(generation),
                      "index_version": int(index["version"]), "resource_version": 1,
                      "chunk_hash": chunk["text_hash"], "state": "active"})
        facts["span_hash"] = _json(citation["span_json"], name="span").get("span_hash")
        return facts


class SQLiteRetrievalProviderTrustAdapter(_TransactionBound):
    """Trusts only an exact committed endpoint plus deployment egress policy."""

    def __init__(self, store, clock: SystemSecurityClockAdapter,
                 transaction: sqlite3.Connection | None = None) -> None:
        super().__init__(store, transaction)
        self._clock = clock

    def evidence(self, principal: PrincipalIdentity,
                 expected: ProviderTrustExpectation) -> ProviderTrustEvidence:
        if type(expected) is not ProviderTrustExpectation:
            raise PermissionDenied()
        with self._connection() as tx:
            row, _ = _principal_row(tx, principal, self._store.deployment_id)
            endpoint = tx.execute("SELECT * FROM endpoints WHERE endpoint_id=? AND owner_scope=? "
                                  "AND version=? AND status='published' AND kind='model'",
                                  (expected.endpoint_id, row["owner_scope"],
                                   expected.endpoint_version)).fetchone()
            policy = tx.execute("SELECT version,data_json FROM resource_policy WHERE deployment_id=?",
                                (self._store.deployment_id,)).fetchone()
            if endpoint is None or policy is None:
                raise PermissionDenied()
            configuration = _json(endpoint["configuration_json"], name="endpoint configuration")
            security = configuration.get("rag_security")
            deployment_policy = _json(policy["data_json"], name="resource policy").get(
                "retrieval_provider_policy")
            if type(security) is not dict or type(deployment_policy) is not dict:
                raise PermissionDenied()
            exact = {"provider_ref": expected.provider_ref, "model": expected.model,
                     "model_version": expected.model_version, "dimensions": expected.dimensions,
                     "normalization": expected.normalization,
                     "data_egress_class": expected.data_egress_class,
                     "capability_receipt_hash": expected.capability_receipt_hash}
            if any(security.get(name) != value for name, value in exact.items()):
                raise PermissionDenied()
            allowed_endpoints = deployment_policy.get("allowed_endpoint_ids")
            allowed_classes = deployment_policy.get("allowed_data_egress_classes")
            if (type(allowed_endpoints) is not list or expected.endpoint_id not in allowed_endpoints
                    or type(allowed_classes) is not list
                    or expected.data_egress_class not in allowed_classes):
                raise PermissionDenied()
            receipt = security.get("last_verified_receipt")
            if type(receipt) is not dict:
                raise PermissionDenied()
            verified_at = _utc(receipt.get("verified_at"))
            expires_at = _utc(receipt.get("expires_at"))
            if self._clock.now() < verified_at or self._clock.now() >= expires_at:
                raise PermissionDenied()
            if (receipt.get("request_fingerprint") != expected.request_fingerprint
                    or receipt.get("capability_receipt_hash") != expected.capability_receipt_hash):
                raise PermissionDenied()
            mode = security.get("mode")
            is_local = mode == "local_deterministic"
            provider_trusted = (is_local or endpoint["limit_enforced"] == 1)
            egress_allowed = (is_local or deployment_policy.get("remote_egress_enabled") is True)
            fingerprint = security.get("provider_model_fingerprint")
            if type(fingerprint) is not str or len(fingerprint) != 64:
                raise PermissionDenied()
            return ProviderTrustEvidence(
                expected.endpoint_id, expected.endpoint_version, expected.provider_ref,
                expected.model, expected.model_version, expected.dimensions,
                expected.normalization, expected.data_egress_class,
                expected.request_fingerprint, expected.capability_receipt_hash,
                fingerprint, mode, receipt.get("capability_ready") is True,
                provider_trusted, egress_allowed, receipt.get("finite_values") is True,
                receipt.get("receipt_verified") is True, expires_at)


class SQLiteRetrievalQuotaAdapter(_TransactionBound):
    """Reads bounded limits and live demand from resource/retrieval authority."""

    _LIMIT_FIELDS = ("max_active_jobs", "max_queued_jobs", "max_source_bytes",
                     "max_chunks", "max_embedding_batch", "max_attempts",
                     "max_deadline_ms")

    def __init__(self, store, clock: SystemSecurityClockAdapter,
                 transaction: sqlite3.Connection | None = None) -> None:
        super().__init__(store, transaction)
        self._clock = clock

    def limits(self, principal: PrincipalIdentity, domains: tuple[str, ...], job_id: str,
               permission_snapshot_id: str, authorization_version: int) -> IndexJobLimits:
        with self._connection() as tx:
            row, _ = _principal_row(tx, principal, self._store.deployment_id)
            policy = tx.execute("SELECT version,data_json FROM resource_policy WHERE deployment_id=?",
                                (self._store.deployment_id,)).fetchone()
            if policy is None:
                raise PermissionDenied()
            limits = _json(policy["data_json"], name="resource policy").get("retrieval_limits")
            if type(limits) is not dict or set(self._LIMIT_FIELDS) - set(limits):
                raise PermissionDenied()
            values = [limits[name] for name in self._LIMIT_FIELDS]
        identity = IdentityEnvelope(self._store.deployment_id, OwnerScope(row["owner_scope"]),
                                    principal.identity.correlation_id, job_id)
        return IndexJobLimits(identity, job_id, domains, permission_snapshot_id,
                              authorization_version, int(policy["version"]), *values)

    def query_limits(self, principal: PrincipalIdentity) -> tuple[int, dict[str, int]]:
        """Return authoritative bounded API-256 limits from resource policy."""
        with self._connection() as tx:
            _principal_row(tx, principal, self._store.deployment_id)
            policy = tx.execute("SELECT version,data_json FROM resource_policy WHERE deployment_id=?",
                                (self._store.deployment_id,)).fetchone()
            if policy is None:
                raise PermissionDenied()
            limits = _json(policy["data_json"], name="resource policy").get(
                "retrieval_query_limits")
            required = {"max_top_k", "max_context_budget_tokens", "max_deadline_ms"}
            if (type(limits) is not dict or set(limits) != required
                    or any(type(limits[name]) is not int or limits[name] < 1 for name in required)):
                raise PermissionDenied()
            return int(policy["version"]), dict(limits)

    def demand(self, principal: PrincipalIdentity, domains: tuple[str, ...], job_id: str,
               permission_snapshot_id: str, authorization_version: int) -> IndexJobDemand:
        with self._connection() as tx:
            row, capabilities = _principal_row(tx, principal, self._store.deployment_id)
            policy = tx.execute("SELECT version FROM resource_policy WHERE deployment_id=?",
                                (self._store.deployment_id,)).fetchone()
            job = tx.execute("SELECT * FROM retrieval_jobs WHERE deployment_id=? AND owner_scope=? "
                             "AND job_id=? AND domain_id IN (" + ",".join("?" for _ in domains) + ")",
                             (self._store.deployment_id, row["owner_scope"], job_id, *domains)).fetchone()
            if job is None or policy is None:
                raise PermissionDenied()
            counts = tx.execute("SELECT SUM(CASE WHEN status IN ('leased','running') THEN 1 ELSE 0 END),"
                                "SUM(CASE WHEN status='queued' THEN 1 ELSE 0 END) FROM retrieval_jobs "
                                "WHERE deployment_id=? AND owner_scope=?",
                                (self._store.deployment_id, row["owner_scope"])).fetchone()
            source = None
            if job["source_id"]:
                source = tx.execute("SELECT byte_count FROM retrieval_sources WHERE deployment_id=? "
                                    "AND owner_scope=? AND source_id=?",
                                    (self._store.deployment_id, row["owner_scope"],
                                     job["source_id"])).fetchone()
            checkpoint = _json(job["checkpoint_json"], name="job checkpoint")
            deadline = max(0, int((_utc(job["deadline_at"]) - self._clock.now()).total_seconds() * 1000))
            cancel_requested = job["status"] == "cancel_requested"
            cancel_authorized = ("retrieval.admin" in capabilities
                                 or "retrieval.index.write" in capabilities)
        identity = IdentityEnvelope(self._store.deployment_id, OwnerScope(row["owner_scope"]),
                                    principal.identity.correlation_id, job_id)
        return IndexJobDemand(identity, job_id, domains, permission_snapshot_id,
            authorization_version, int(policy["version"]), int(counts[0] or 0),
            int(counts[1] or 0), int(source["byte_count"] if source else 0),
            int(checkpoint.get("estimated_chunks", 0)),
            int(checkpoint.get("embedding_batch", 0)), int(job["attempt"]), deadline,
            cancel_requested, cancel_authorized)


class SQLiteRetrievalSecurityAuditAdapter(_TransactionBound):
    """Persists one closed redacted decision event before returning a receipt."""

    def __init__(self, store, transaction: sqlite3.Connection | None = None) -> None:
        super().__init__(store, transaction)

    def append(self, fact: RAGAuditFact) -> str:
        if type(fact) is not RAGAuditFact:
            raise PermissionDenied()
        payload = {"audit_id": fact.audit_id, "deployment_id": fact.identity.deployment_id,
                   "owner_scope": fact.identity.owner_scope.value,
                   "resource_id": fact.identity.resource_id, "action": fact.action,
                   "decision": fact.decision, "reason_codes": list(fact.reason_codes),
                   "domains": list(fact.domains),
                   "permission_snapshot_id": fact.permission_snapshot_id,
                   "resource_fingerprint": fact.resource_fingerprint,
                   "provider_fingerprint": fact.provider_fingerprint,
                   "quota_fingerprint": fact.quota_fingerprint}
        return self._persist(fact.audit_id, fact.identity.correlation_id,
                             fact.occurred_at, "security.rag_decision", payload)

    def append_denial(self, fact: RAGDeniedAuditFact) -> str:
        if type(fact) is not RAGDeniedAuditFact:
            raise PermissionDenied()
        payload = {"audit_id": fact.audit_id, "deployment_id": fact.identity.deployment_id,
                   "owner_scope": fact.identity.owner_scope.value,
                   "resource_id": fact.identity.resource_id, "action": fact.action,
                   "decision": "denied", "reason_code": fact.reason_code,
                   "domains": list(fact.domains),
                   "request_fingerprint": fact.request_fingerprint}
        return self._persist(fact.audit_id, fact.identity.correlation_id,
                             fact.occurred_at, "security.rag_denied", payload)

    def _persist(self, audit_id, correlation_id, occurred_at, event_type, payload):
        if payload["deployment_id"] != self._store.deployment_id:
            raise PermissionDenied()
        public_json = _canonical(payload)
        forbidden = ("query_text", "source_text", "normalized_text", "vector",
                     "provider_body", "secret", "credential", "token")
        if any(name in public_json.lower() for name in forbidden):
            raise PermissionDenied()
        stream_id = "security-rag:" + payload["owner_scope"]
        if self._transaction is not None:
            return self._persist_in_transaction(
                self._transaction, audit_id, correlation_id, occurred_at,
                event_type, payload, public_json, stream_id)
        with self._store._write_lock, self._store.connect() as tx:
            tx.execute("BEGIN IMMEDIATE")
            receipt = self._persist_in_transaction(
                tx, audit_id, correlation_id, occurred_at, event_type,
                payload, public_json, stream_id)
            tx.commit()
            return receipt

    def _persist_in_transaction(self, tx, audit_id, correlation_id, occurred_at,
                                event_type, payload, public_json, stream_id):
        existing = tx.execute("SELECT event_id,payload_json FROM domain_events WHERE event_id=?",
                              (audit_id,)).fetchone()
        if existing is not None:
            if existing["payload_json"] != public_json:
                raise PermissionDenied()
            return audit_id
        seq = int(tx.execute("SELECT COALESCE(MAX(stream_seq),0)+1 FROM domain_events "
                             "WHERE stream_id=?", (stream_id,)).fetchone()[0])
        tx.execute("INSERT INTO domain_events VALUES(?,?,?,?,?,?,?,?,?)",
                   (audit_id, stream_id, seq, event_type, "1.0", correlation_id,
                    "system:rag-security", occurred_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                    public_json))
        return audit_id


class SystemSecurityClockAdapter:
    """Runtime-owned UTC clock; request data cannot override it."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


def _build_rag_security_service(store) -> RAGSecurityService:
    required = ("connect", "deployment_id", "_write_lock")
    if store is None or any(not hasattr(store, name) for name in required):
        raise PermissionDenied()
    clock = SystemSecurityClockAdapter()
    return RAGSecurityService._from_sqlite_authority(
        permissions=SQLiteRetrievalPermissionAdapter(store, clock),
        current_state=SQLiteRetrievalCurrentStateAdapter(store),
        provider_trust=SQLiteRetrievalProviderTrustAdapter(store, clock),
        quotas=SQLiteRetrievalQuotaAdapter(store, clock),
        audit=SQLiteRetrievalSecurityAuditAdapter(store),
        clock=clock)


def build_transaction_bound_rag_security_service(
        store, transaction: sqlite3.Connection) -> RAGSecurityService:
    """Bind all six adapters, including audit, to one caller-owned transaction."""
    from backend.storage_connections import unwrap_connection
    transaction = unwrap_connection(transaction)
    if type(transaction) is not sqlite3.Connection or not transaction.in_transaction:
        raise PermissionDenied()
    clock = SystemSecurityClockAdapter()
    return RAGSecurityService._from_sqlite_authority(
        permissions=SQLiteRetrievalPermissionAdapter(store, clock, transaction),
        current_state=SQLiteRetrievalCurrentStateAdapter(store, transaction),
        provider_trust=SQLiteRetrievalProviderTrustAdapter(store, clock, transaction),
        quotas=SQLiteRetrievalQuotaAdapter(store, clock, transaction),
        audit=SQLiteRetrievalSecurityAuditAdapter(store, transaction),
        clock=clock)


def build_rag_security_service(store) -> RAGSecurityService:
    """Adapter-level alias for A; application-level factory is preferred."""
    return _build_rag_security_service(store)


__all__ = [
    "SQLiteRetrievalPermissionAdapter",
    "SQLiteRetrievalCurrentStateAdapter",
    "SQLiteRetrievalProviderTrustAdapter",
    "SQLiteRetrievalQuotaAdapter",
    "SQLiteRetrievalSecurityAuditAdapter",
    "SystemSecurityClockAdapter",
    "build_rag_security_service",
    "build_transaction_bound_rag_security_service",
]
