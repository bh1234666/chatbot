"""Exact API-256 application adapter exported for the HTTP composition owner."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Mapping, Protocol


API256_FIELDS = frozenset({
    "request_id", "query_text", "query_intent", "domains", "top_k",
    "per_domain_limit", "metadata_filter", "tree_selector", "generation_policy",
    "exact_generations", "retrieval_mode", "allow_degraded_full_text",
    "minimum_score", "context_budget_tokens", "deadline_ms",
})
METADATA_FIELDS = frozenset({"operation_id", "event_type", "correlation_id",
                             "tool_id", "source_ids", "source_kinds"})
TREE_FIELDS = frozenset({"root_node_id", "parent_node_id", "max_depth",
                         "include_ancestors", "include_children"})
RESPONSE_FIELDS = frozenset({"contract_version", "request_id", "data"})
DATA_FIELDS = frozenset({"kind", "query_id", "version", "state", "deployment_id",
                         "owner_scope", "requested_domains", "index_snapshots", "mode",
                         "hits", "domain_counts", "degraded_reasons", "truncated", "fingerprint"})
SNAPSHOT_FIELDS = frozenset({"domain_id", "index_id", "index_generation", "index_version",
                             "source_watermark", "embedding_fingerprint"})
HIT_FIELDS = frozenset({"rank", "result_kind", "domain_id", "index_id", "index_generation",
                        "index_version", "source_id", "source_version", "source_hash", "chunk_id",
                        "chunk_hash", "source_span", "vector_score", "lexical_score", "fusion_score",
                        "redacted_preview", "citation_refs", "raw_fact", "memory_tree", "explanation"})
CITATION_FIELDS = frozenset({"citation_id", "source_id", "source_version", "content_hash",
                             "chunk_id", "chunk_hash", "span"})
SPAN_FIELDS = frozenset({"kind", "encoding", "start", "end_exclusive", "span_hash"})
COUNT_FIELDS = frozenset({"domain_id", "count"})


class RAGContractError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class RAGQueryTransactionPort(Protocol):
    def execute(self, *, principal_id: str, owner_scope: str,
                idempotency_key: str, request: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class RAGReadyExecutionResult:
    hits: tuple[dict[str, Any], ...]
    mode: str
    degraded_reasons: tuple[str, ...]
    truncated: bool

    def __post_init__(self) -> None:
        if (type(self.hits) is not tuple or self.mode not in
                {"vector", "hybrid", "tree_navigation"}
                or type(self.degraded_reasons) is not tuple
                or self.degraded_reasons or type(self.truncated) is not bool):
            raise RAGContractError("DEPENDENCY_UNAVAILABLE",
                                   "ready query execution result is not exact")


class RAGReadyQueryExecutionPort(Protocol):
    def execute_ready(self, transaction: Any, *, principal_id: str,
                      owner_scope: str, authorized: Any,
                      request: dict[str, Any],
                      snapshots: tuple[dict[str, Any], ...]) -> RAGReadyExecutionResult: ...


def _closed(value: Any, fields: frozenset[str], name: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != fields:
        raise RAGContractError("VALIDATION_ERROR", f"{name} must be an exact closed object")
    return value


def _text(value: Any, name: str, minimum: int, maximum: int, nullable: bool = False) -> str | None:
    if nullable and value is None:
        return None
    if type(value) is not str or not minimum <= len(value) <= maximum:
        raise RAGContractError("VALIDATION_ERROR", f"{name} is outside bounds")
    return value


def _integer(value: Any, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise RAGContractError("VALIDATION_ERROR", f"{name} is outside bounds")
    return value


def validate_api256_request(value: Any) -> dict[str, Any]:
    body = _closed(value, API256_FIELDS, "API-256 request")
    _text(body["request_id"], "request_id", 1, 128)
    _text(body["query_text"], "query_text", 1, 200_000)
    if body["query_intent"] not in {"semantic", "exact_tool_log", "memory_tree_navigation"}:
        raise RAGContractError("VALIDATION_ERROR", "query_intent is invalid")
    domains = body["domains"]
    if (type(domains) is not list or not 1 <= len(domains) <= 32
            or len(set(domains)) != len(domains)):
        raise RAGContractError("VALIDATION_ERROR", "domains must be nonempty and unique")
    for item in domains:
        _text(item, "domain", 1, 80)
    _integer(body["top_k"], "top_k", 1, 50)
    _integer(body["per_domain_limit"], "per_domain_limit", 1, 1000)
    metadata = _closed(body["metadata_filter"], METADATA_FIELDS, "metadata_filter")
    for name in ("operation_id", "event_type", "correlation_id", "tool_id"):
        _text(metadata[name], name, 0, 200, nullable=True)
    for name, maximum in (("source_ids", 200), ("source_kinds", 4)):
        items = metadata[name]
        if type(items) is not list or len(items) > maximum or len(set(items)) != len(items):
            raise RAGContractError("VALIDATION_ERROR", f"{name} is invalid")
    for item in metadata["source_ids"]:
        _text(item, "source_id", 1, 200)
    allowed_kinds = {"memory_record", "knowledge_artifact", "tool_log", "project_document"}
    if not set(metadata["source_kinds"]) <= allowed_kinds:
        raise RAGContractError("VALIDATION_ERROR", "source_kinds is invalid")
    tree = _closed(body["tree_selector"], TREE_FIELDS, "tree_selector")
    _text(tree["root_node_id"], "root_node_id", 0, 200, nullable=True)
    _text(tree["parent_node_id"], "parent_node_id", 0, 200, nullable=True)
    _integer(tree["max_depth"], "max_depth", 0, 32)
    if type(tree["include_ancestors"]) is not bool or type(tree["include_children"]) is not bool:
        raise RAGContractError("VALIDATION_ERROR", "tree flags must be boolean")
    if body["generation_policy"] not in {"active_ready", "exact"}:
        raise RAGContractError("VALIDATION_ERROR", "generation_policy is invalid")
    exact = body["exact_generations"]
    if type(exact) is not list or len(exact) > 32 or len(set(exact)) != len(exact):
        raise RAGContractError("VALIDATION_ERROR", "exact_generations is invalid")
    for item in exact:
        _text(item, "exact_generation", 1, 200)
    if ((body["generation_policy"] == "exact") != bool(exact)):
        raise RAGContractError("VALIDATION_ERROR", "exact generation selection is inconsistent")
    if body["retrieval_mode"] not in {"hybrid", "vector"}:
        raise RAGContractError("VALIDATION_ERROR", "retrieval_mode is invalid")
    if type(body["allow_degraded_full_text"]) is not bool:
        raise RAGContractError("VALIDATION_ERROR", "allow_degraded_full_text must be boolean")
    if type(body["minimum_score"]) not in {int, float} or body["minimum_score"] < 0:
        raise RAGContractError("VALIDATION_ERROR", "minimum_score is invalid")
    _integer(body["context_budget_tokens"], "context_budget_tokens", 1, 50_000)
    _integer(body["deadline_ms"], "deadline_ms", 100, 300_000)
    return body


def validate_api256_response(value: Any, request_id: str) -> dict[str, Any]:
    envelope = _closed(value, RESPONSE_FIELDS, "API-256 response")
    if envelope["contract_version"] != "1.0" or envelope["request_id"] != request_id:
        raise RAGContractError("VALIDATION_ERROR", "response envelope identity is invalid")
    data = _closed(envelope["data"], DATA_FIELDS, "API-256 data")
    if data["kind"] != "retrieval_query_result" or data["state"] not in {"succeeded", "degraded"}:
        raise RAGContractError("VALIDATION_ERROR", "response state is invalid")
    if type(data["index_snapshots"]) is not list or not 1 <= len(data["index_snapshots"]) <= 32:
        raise RAGContractError("VALIDATION_ERROR", "response requires a fixed index snapshot")
    for snapshot in data["index_snapshots"]:
        _closed(snapshot, SNAPSHOT_FIELDS, "index snapshot")
        _text(snapshot["domain_id"], "snapshot domain", 1, 80)
        _text(snapshot["index_id"], "snapshot index", 1, 200)
        _integer(snapshot["index_generation"], "index_generation", 1, 2**63 - 1)
        _integer(snapshot["index_version"], "index_version", 1, 2**63 - 1)
        _integer(snapshot["source_watermark"], "source_watermark", 0, 2**63 - 1)
        _text(snapshot["embedding_fingerprint"], "embedding_fingerprint", 64, 64)
    if type(data["hits"]) is not list or len(data["hits"]) > 50:
        raise RAGContractError("VALIDATION_ERROR", "hits are outside bounds")
    for hit in data["hits"]:
        _closed(hit, HIT_FIELDS, "retrieval hit")
        span = _closed(hit["source_span"], SPAN_FIELDS, "source span")
        if span["kind"] not in {"byte", "page"} or span["encoding"] != "UTF-8":
            raise RAGContractError("VALIDATION_ERROR", "source span is invalid")
        refs = hit["citation_refs"]
        if type(refs) is not list or not 1 <= len(refs) <= 16:
            raise RAGContractError("VALIDATION_ERROR", "citation refs are outside bounds")
        for ref in refs:
            _closed(ref, CITATION_FIELDS, "citation ref")
            _closed(ref["span"], SPAN_FIELDS, "citation span")
            if (ref["source_id"] != hit["source_id"] or ref["source_version"] != hit["source_version"]
                    or ref["content_hash"] != hit["source_hash"] or ref["chunk_id"] != hit["chunk_id"]
                    or ref["chunk_hash"] != hit["chunk_hash"] or ref["span"] != hit["source_span"]):
                raise RAGContractError("VALIDATION_ERROR", "citation ref does not close the hit authority")
    if type(data["domain_counts"]) is not list or len(data["domain_counts"]) > 32:
        raise RAGContractError("VALIDATION_ERROR", "domain counts are outside bounds")
    for count in data["domain_counts"]:
        _closed(count, COUNT_FIELDS, "domain count")
        _text(count["domain_id"], "count domain", 1, 80)
        _integer(count["count"], "domain count", 0, 2**63 - 1)
    _text(data["fingerprint"], "result fingerprint", 64, 64)
    return envelope


@dataclass(frozen=True, slots=True)
class API256Adapter:
    transaction: RAGQueryTransactionPort

    def handle(self, *, principal_id: str, owner_scope: str,
               headers: Mapping[str, str], body: Any) -> dict[str, Any]:
        expected = {"X-Contract-Version", "X-CSRF-Token", "Idempotency-Key"}
        selected = {name: headers.get(name) for name in expected}
        if selected["X-Contract-Version"] != "1.0":
            raise RAGContractError("VALIDATION_ERROR", "X-Contract-Version must be 1.0")
        _text(selected["X-CSRF-Token"], "X-CSRF-Token", 16, 256)
        key = _text(selected["Idempotency-Key"], "Idempotency-Key", 8, 200)
        request = validate_api256_request(body)
        response = self.transaction.execute(principal_id=principal_id, owner_scope=owner_scope,
                                            idempotency_key=key, request=request)
        return validate_api256_response(response, request["request_id"])


@dataclass(frozen=True, slots=True)
class API258CitationAdapter:
    transaction: Any

    def handle(self, *, principal_id: str, owner_scope: str,
               headers: Mapping[str, str], citation_id: str,
               include_preview: bool, max_preview_chars: int,
               request_id: str) -> dict[str, Any]:
        if headers.get("X-Contract-Version") != "1.0":
            raise RAGContractError("VALIDATION_ERROR", "X-Contract-Version must be 1.0")
        _text(citation_id, "citation_id", 1, 200)
        _text(request_id, "request_id", 1, 128)
        if type(include_preview) is not bool:
            raise RAGContractError("VALIDATION_ERROR", "include_preview must be boolean")
        _integer(max_preview_chars, "max_preview_chars", 0, 4000)
        data = self.transaction.resolve_citation(
            principal_id=principal_id, owner_scope=owner_scope,
            citation_id=citation_id, correlation_id=request_id,
            include_preview=include_preview, max_preview_chars=max_preview_chars)
        return {"contract_version": "1.0", "request_id": request_id, "data": data}


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
