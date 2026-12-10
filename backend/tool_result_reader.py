"""Read complete tool observations through their existing task-scoped owners."""
from __future__ import annotations

from contextlib import nullcontext, contextmanager
from contextvars import ContextVar
import hashlib
import json
import re
import secrets
from urllib.parse import urlsplit

from .domain import DomainFault


# Scoped to one original provider call; no process-wide document/count cache.
document_delivery_projector = ContextVar("document_delivery_projector", default=None)


def _interval_union(intervals, total):
    merged = []
    for start, end in sorted((a, b) for a, b in intervals
                             if type(a) is int and type(b) is int and 0 <= a < b <= total):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _interval_gaps(intervals, total):
    gaps, cursor = [], 0
    for start, end in intervals:
        if start > cursor:
            gaps.append([cursor, start])
        cursor = end
    if cursor < total:
        gaps.append([cursor, total])
    return gaps


class DocumentDeliveryProjection:
    """Derive facts from original successful model events and exact wire text.

    Reading a snapshot here verifies authorization/coordinates, not delivery.
    Only matching text already present in provider messages contributes ranges.
    """
    def __init__(self, store, principal, handle_id):
        self.reader, self.principal, self.handle_id = ToolResultReader(store), principal, handle_id
        self.snapshots = {}  # Per-call verification memo, discarded on return.
        self.prior = []
        self._prior_loaded = False

    def _load_prior(self):
        if self._prior_loaded:
            return
        self._prior_loaded = True
        with self.reader.store.connect() as tx:
            if tx.execute("SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?",
                          (self.handle_id, self.principal.owner_scope)).fetchone() is None:
                return
            for row in tx.execute("SELECT json_extract(payload_json,'$.document_delivery_observations') "
                    "FROM domain_events WHERE stream_id=? AND event_type='model.responded' "
                    "AND json_array_length(payload_json,'$.document_delivery_observations')>0 ORDER BY stream_seq",
                    ("chain:" + self.handle_id,)):
                self.prior.extend(json.loads(row[0]))

    def _snapshot(self, source, expected):
        key = (source, expected)
        if key not in self.snapshots:
            try:
                self.snapshots[key] = self.reader.read(self.principal, self.handle_id,
                    {"source_ref": source, "expected_sha256": expected,
                     "view": "fetched_document", "max_chars": 1}, _projection_snapshot=True)
            except DomainFault:
                self.snapshots[key] = None
        return self.snapshots[key]

    def __call__(self, messages):
        documents, current = {}, {}
        for message in messages:
            if message.get("role") != "tool":
                continue
            try:
                value = json.loads(message.get("content") or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(value, dict) or value.get("status") != "ok":
                continue
            content = value.get("content") or {}
            saved = value.get("fetched_document") or {}
            if not isinstance(content, dict) or not isinstance(saved, dict):
                continue
            if content.get("format") == "fetched_document_text":
                source, expected = content.get("source_ref"), content.get("source_sha256")
                document_hash = content.get("document_sha256")
            elif saved:
                pointer = (saved.get("next_call") or {}).get("arguments") or {}
                source, expected = pointer.get("source_ref"), pointer.get("expected_sha256")
                document_hash = saved.get("document_sha256")
            else:
                continue
            if not all(isinstance(x, str) for x in (source, expected, document_hash)):
                continue
            snapshot = self._snapshot(source, expected)
            if snapshot is None or snapshot["text_sha256"] != document_hash:
                continue
            key = (source, expected, document_hash)
            documents[key] = len(snapshot["text"])
            text, offset = content.get("text"), content.get("offset")
            # Elision markers, rewritten text, missing/failed finds and link
            # pages cannot establish delivery of their original source span.
            if (isinstance(text, str) and text and type(offset) is int and offset >= 0
                    and snapshot["text"][offset:offset + len(text)] == text):
                current.setdefault(key, []).append([offset, offset + len(text)])
        # Ordinary chat needs no historical document scan. A current source
        # revives only its own old interval facts, never old document bodies.
        if not documents:
            return None, []
        self._load_prior()
        historical = {}
        for item in self.prior:
            if not isinstance(item, dict):
                continue
            source, expected, document_hash = (item.get(name) for name in
                ("source_ref", "source_sha256", "document_sha256"))
            if not all(isinstance(x, str) for x in (source, expected, document_hash)):
                continue
            key = (source, expected, document_hash)
            if key not in documents:
                continue
            historical.setdefault(key, []).extend(item.get("intervals") or [])
        facts, observations = [], []
        for key, total in documents.items():
            source, expected, document_hash = key
            visible = _interval_union(current.get(key, []), total)
            previous = _interval_union(historical.get(key, []), total)
            combined = _interval_union(previous + visible, total)
            gaps = _interval_gaps(combined, total)
            identity = {"source_ref": source, "source_sha256": expected,
                        "document_sha256": document_hash}
            if visible:
                observations.append({**identity, "intervals": visible})
            facts.append({**identity, "total_chars": total,
                "current_request_visible_intervals": visible[:32],
                "previous_successful_request_delivered_intervals": previous[:32],
                "delivered_intervals_including_current_request": combined[:32],
                "interval_lists_truncated": any(len(x) > 32 for x in (visible, previous, combined, gaps)),
                "current_request_visible_complete": not _interval_gaps(visible, total),
                "delivered_complete_including_current_request": not gaps,
                "delivered_chars_including_current_request": sum(b-a for a,b in combined),
                "missing_intervals_including_current_request": gaps[:32],
                "next_unread_call": (fetched_document_read_call(source, expected,
                    gaps[0][0], min(12000, gaps[0][1]-gaps[0][0])) if gaps else None)})
        report = ({"saved_document_delivery": facts[:16], "documents_truncated": len(facts) > 16,
            "scope": "current_exact_provider_text_and_recorded_successful_requests_for_this_task",
            "meaning": "Delivery is not comprehension or verification. Previous delivery is not current visibility. Missing historical observations are conservatively uncounted. Reader has_more describes only its cursor, not whole-document coverage."} if facts else None)
        return report, observations


@contextmanager
def document_delivery_context(store, principal, handle_id):
    token = document_delivery_projector.set(DocumentDeliveryProjection(store, principal, handle_id))
    try:
        yield
    finally:
        document_delivery_projector.reset(token)


def tool_result_read_descriptor():
    return {"type": "function", "function": {
        "name": "tool.result.read",
        "description": "Read another page of a saved tool result from this task. Use the exact source_ref and expected_sha256 provided by a prior observation. This reads existing evidence; it does not repeat the original tool or turn unknown effects into success.",
        "parameters": {"type": "object", "additionalProperties": False,
            "required": ["source_ref", "expected_sha256"], "properties": {
                "source_ref": {"type": "string", "maxLength": 240},
                "expected_sha256": {"type": "string", "pattern": "^[a-fA-F0-9]{64}$"},
                "view": {"type": "string", "enum": ["tool_result_json", "fetched_document", "fetched_document_links"],
                    "description": "Use fetched_document only with the saved-document next_call from an original fetch; offsets then address that immutable text snapshot, not JSON or a new HTTP request. fetched_document_links uses separate links_offset/max_links array coordinates for saved links."},
                "find": {"type": "string", "minLength": 1, "maxLength": 512,
                    "description": "For fetched_document only: find a literal phrase, case-insensitively, at or after offset in the saved text. Returns original text coordinates; no network request. Use this to locate another passage without fetching the URL again."},
                "links_offset": {"type": "integer", "minimum": 0},
                "max_links": {"type": "integer", "minimum": 1, "maximum": 40},
                "offset": {"type": "integer", "minimum": 0},
                "max_chars": {"type": "integer", "minimum": 1, "maximum": 12000}}}}}


def result_read_call(source_ref, expected_sha256, offset=0, max_chars=12000):
    return {"tool_id": "tool.result.read", "arguments": {
        "source_ref": source_ref, "expected_sha256": expected_sha256,
        "offset": offset, "max_chars": max_chars}}


def fetched_document_snapshot(result):
    """Validate only the known internal snapshot; never expose arbitrary private fields."""
    document = result.get("_fetched_document")
    if not isinstance(document, dict):
        return None
    version = document.get("version")
    fields = {"version", "text", "url", "media_type", "text_sha256"}
    if version == 2:
        fields |= {"links", "links_sha256"}
    if (result.get("status") != "ok"
            or set(document) != fields
            or type(version) is not int or version not in (1, 2)
            or not isinstance(document.get("text"), str)
            or not isinstance(document.get("url"), str)
            or not isinstance(document.get("media_type"), str)
            or not isinstance(document.get("text_sha256"), str)
            or not re.fullmatch(r"[a-fA-F0-9]{64}", document["text_sha256"])):
        return None
    actual = hashlib.sha256(document["text"].encode("utf-8")).hexdigest()
    if not secrets.compare_digest(actual, document["text_sha256"].lower()):
        return None
    if version == 2:
        links = document["links"]
        if (not isinstance(links, list) or not isinstance(document["links_sha256"], str)
                or not re.fullmatch(r"[a-fA-F0-9]{64}", document["links_sha256"])):
            return None
        for link in links:
            if (not isinstance(link, dict) or set(link) != {"url", "text"}
                    or not isinstance(link["url"], str) or not isinstance(link["text"], str)):
                return None
            try:
                parsed = urlsplit(link["url"])
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    return None
            except ValueError:
                return None
        digest = hashlib.sha256(json.dumps(links, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        if not secrets.compare_digest(digest, document["links_sha256"].lower()):
            return None
    return document


def fetched_document_links_call(source_ref, expected_sha256, links_offset=0, max_links=40):
    return {"tool_id": "tool.result.read", "arguments": {
        "source_ref": source_ref, "expected_sha256": expected_sha256,
        "view": "fetched_document_links", "links_offset": links_offset, "max_links": max_links}}


def apply_saved_fetch_links_view(view, result, projection):
    """Update only model projection after the existing owner persists immutable evidence."""
    document_view = saved_fetched_document_view(result, projection)
    if not document_view:
        return
    view["fetched_document"] = document_view
    content = view.get("content")
    if isinstance(content, dict) and isinstance(content.get("next_call"), dict):
        prior = content["next_call"].get("arguments") or {}
        offset = prior.get("offset", 0)
        if type(offset) is int and offset >= 0:
            saved = document_view["next_call"]["arguments"]
            call = fetched_document_read_call(saved["source_ref"], saved["expected_sha256"],
                                             offset, min(12000, prior.get("max_chars", 12000)))
            if prior.get("find"):
                call["arguments"]["find"] = prior["find"]
            view["content"] = content = {**content, "next_call": call}
    if "links" in document_view and isinstance(content, dict) and isinstance(content.get("next_links_call"), dict):
        prior = content["next_links_call"].get("arguments") or {}
        offset = prior.get("links_offset")
        if type(offset) is int and offset >= 0:
            call = document_view["links"]["next_call"]
            view["content"] = {**content, "next_links_call": fetched_document_links_call(
                call["arguments"]["source_ref"], call["arguments"]["expected_sha256"], offset)}


def fetched_document_read_call(source_ref, expected_sha256, offset=0, max_chars=12000):
    call = result_read_call(source_ref, expected_sha256, offset, max_chars)
    call["arguments"]["view"] = "fetched_document"
    return call


def saved_fetched_document_view(result, projection):
    """Original compaction owner calls this only after persistence succeeds."""
    document = fetched_document_snapshot(result)
    if (document is None or not projection or not projection.get("compaction_id")
            or (projection.get("canonical_tool_id") or projection.get("tool_id")) != "network.fetch"):
        return None
    view = {"url": document["url"], "document_sha256": document["text_sha256"],
        "total_chars": len(document["text"]), "trust": "untrusted_saved_observation",
        "scope": "snapshot_of_this_fetch_not_current_remote_page",
        "reading_guidance": "Use next_call with optional find to locate another phrase in this saved text, or offset to page it. Saved links have their own next_call. Fetch the URL again only when a fresh remote observation is needed. A passage supports only what it states; distinguish your inferences from source guarantees.",
        "next_call": fetched_document_read_call("context-compaction:" + projection["compaction_id"],
            projection["result_sha256"])}
    if document["version"] == 2:
        view["links"] = {"total_links": len(document["links"]), "links_sha256": document["links_sha256"],
            "next_call": fetched_document_links_call("context-compaction:" + projection["compaction_id"], projection["result_sha256"])}
    return view


class ToolResultReader:
    def __init__(self, store):
        self.store = store

    def read(self, principal, handle_id, arguments, *, connection=None, _source_chain=(),
             _projection_snapshot=False):
        allowed = {"source_ref", "expected_sha256", "offset", "max_chars", "view", "links_offset", "max_links", "find"}
        if not isinstance(arguments, dict) or set(arguments) - allowed:
            self._invalid()
        source = arguments.get("source_ref")
        if source in _source_chain or len(_source_chain)>=32:
            self._missing()
        expected = arguments.get("expected_sha256")
        offset, size = arguments.get("offset", 0), arguments.get("max_chars", 12000)
        if (not isinstance(source, str) or len(source) > 240
                or not isinstance(expected, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected)
                or type(offset) is not int or not 0 <= offset <= 2**63 - 1
                or type(size) is not int or not 1 <= size <= 12000):
            self._invalid()
        view = arguments.get("view", "tool_result_json")
        if view not in ("tool_result_json", "fetched_document", "fetched_document_links"):
            self._invalid()
        needle = arguments.get("find")
        if "find" in arguments and (view != "fetched_document" or type(needle) is not str
                                     or not 1 <= len(needle) <= 512):
            self._invalid()
        links_offset, max_links = arguments.get("links_offset", 0), arguments.get("max_links", 40)
        if view == "fetched_document_links":
            if ("offset" in arguments or "max_chars" in arguments
                    or type(links_offset) is not int or not 0 <= links_offset <= 2**63 - 1
                    or type(max_links) is not int or not 1 <= max_links <= 40):
                self._invalid()
        elif "links_offset" in arguments or "max_links" in arguments:
            self._invalid()
        kind, _, source_id = source.partition(":")
        if kind not in {"context-compaction", "tool-attempt"} or not source_id:
            self._invalid()
        borrowed = connection is not None
        if borrowed and not connection.in_transaction:
            self._invalid()
        with (nullcontext(connection) if borrowed else self.store.connect()) as tx:
            if not borrowed:
                tx.execute("BEGIN")
            # The current handle is supplied by the execution owner, never by
            # tool arguments. Sharing an owner does not permit cross-task reads.
            if tx.execute("SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?",
                          (handle_id, principal.owner_scope)).fetchone() is None:
                self._missing()
            if kind == "context-compaction":
                row = tx.execute("SELECT result_json,projection_json FROM context_compactions "
                    "WHERE compaction_id=? AND handle_id=? AND owner_scope=?",
                    (source_id, handle_id, principal.owner_scope)).fetchone()
                if row is None:
                    self._missing()
                result = self._object(row["result_json"])
                actual = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                projection = self._object(row["projection_json"])
                preparation = projection.get("preparation_only")
                transferred = self.store.committed_r2_handoff(principal, handle_id, connection=tx) if preparation is not None else None
                transfer_admitted = bool(transferred and any(item.get("compaction_id") == source_id
                    and item.get("result_sha256") == actual for item in transferred.get("evidence", [])))
                if preparation is not None and not transfer_admitted:
                    state_row = tx.execute("SELECT checkpoint_json FROM interrupt_handle_state WHERE owner_scope=? AND handle_id=?",
                        (principal.owner_scope, handle_id)).fetchone()
                    state = self._object(state_row[0]) if state_row else {}
                    window = (state.get("interrupt_runtime") or {}).get("input_lifecycle") or {}
                    advisory = state.get("_preparation_advisory") or {}
                    if (window.get("phase") != "DECIDING"
                            or (window.get("admitted_principal") or {}).get("principal_id") != principal.principal_id
                            or any(window.get(key) != (advisory.get("snapshot") or {}).get(key)
                                   for key in ("version", "activation_epoch", "model_input_seq"))
                            or preparation.get("dependency_sha256") != advisory.get("dependency_sha256")
                            or source_id not in {item.get("compaction_id") for item in advisory.get("exchanges", [])}):
                        self._missing()
                    for proof in advisory.get("source_proofs", []):
                        native = tx.execute("SELECT payload_json FROM qq_inbox WHERE handle_id=? AND owner_scope=?",
                            (proof["handle_id"], principal.owner_scope)).fetchone()
                        current = hashlib.sha256(json.dumps(native[0] if native else None, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                        if not secrets.compare_digest(current, proof["payload_sha256"]):
                            self._missing()
                if not secrets.compare_digest(actual, str(projection.get("result_sha256") or "")):
                    self._changed()
                source_status = result.get("status", "unknown")
                source_tool = projection.get("canonical_tool_id") or projection.get("tool_id")
            else:
                row = tx.execute("SELECT receipt_json,payload_hash,status,capability FROM external_attempts "
                    "WHERE attempt_id=? AND owner_scope=?", (source_id, principal.owner_scope)).fetchone()
                if row is None or not row["receipt_json"]:
                    self._missing()
                actual = hashlib.sha256(row["receipt_json"].encode()).hexdigest()
                result = self._object(row["receipt_json"])
                binding = result.get("_runtime_binding")
                if (not isinstance(binding, dict) or binding.get("task_id") != handle_id
                        or binding.get("owner_scope") != principal.owner_scope
                        or binding.get("intent_id") != source_id
                        or binding.get("payload_hash") != row["payload_hash"]
                        or not binding.get("attempt_id")):
                    self._missing()
                source_status = row["status"]
                source_tool = row["capability"]
        if not secrets.compare_digest(actual.lower(), expected.lower()):
            self._changed()
        revocation=None
        if source_tool == 'memory.retrieve':
            from .conversation_memory import ConversationMemoryAdapter
            try:
                revocation=ConversationMemoryAdapter(self.store).assert_result_current(
                    principal, handle_id, result, connection=connection)
            except DomainFault as exc:
                revocation=(exc.details or {}).get('revocation')
                if exc.code!='MEMORY_SOURCE_REVOKED' or not revocation:raise
        elif source_tool == 'tool.result.read':
            parent=result.get('content') or {}
            if source_status == 'ok' and (not isinstance(parent,dict) or not parent.get('source_ref') or not parent.get('source_sha256')):
                self._missing()
            if isinstance(parent,dict) and parent.get('source_ref') and parent.get('source_sha256'):
                checked=self.read(principal,handle_id,{'source_ref':parent['source_ref'],
                    'expected_sha256':parent['source_sha256'],'max_chars':1},connection=connection,
                    _source_chain=(*_source_chain,source))
                from .corpus_expression_role import is_expression
                if is_expression(checked):
                    result = {**result, '_corpus_expression_only': True}
                revocation=(checked.get('content') or {}).get('source_revocation')
        if view in ("fetched_document", "fetched_document_links"):
            document = fetched_document_snapshot(result)
            if (document is None or source_tool != "network.fetch"
                    or source_status not in ({"ok"} if kind == "context-compaction" else {"APPLIED"})):
                self._changed()
            if _projection_snapshot:
                # Internal projection only, after the original task/hash/source
                # checks. Never exposed in the tool argument vocabulary.
                return document
            if view == "fetched_document_links":
                if document["version"] != 2:
                    self._changed()
                links = document["links"]
                end = min(links_offset + max_links, len(links))
                next_call = fetched_document_links_call(source, expected, end, max_links) if end < len(links) else None
                return {"status": "ok", "content": {
                    "source_ref": source, "source_sha256": actual, "source_status": source_status,
                    "document_sha256": document["text_sha256"], "links_sha256": document["links_sha256"],
                    "url": document["url"], "format": "fetched_document_links",
                    "trust": "tool_output_untrusted_data",
                    "evidence_status": "read_of_saved_fetch_snapshot_not_new_request",
                    "links": links[links_offset:end], "links_offset": links_offset, "total_links": len(links),
                    "has_more": next_call is not None, "next_links_call": next_call}}
            text = document["text"]
            search = {}
            if needle is not None:
                # Literal regex preserves original Unicode coordinates: a
                # case-folded copy may expand characters and shift offsets.
                match = re.compile(re.escape(needle), re.IGNORECASE).search(text, offset)
                search = {"find": needle, "search_from": offset, "found": match is not None,
                          "match_offset": match.start() if match else None,
                          "match_end": match.end() if match else None}
                if match is None:
                    offset = len(text)
                else:
                    offset = match.start()
            end = min(offset + size, len(text))
            next_call = fetched_document_read_call(source, expected, end, size) if end < len(text) else None
            return {"status": "ok", "content": {
                "source_ref": source, "source_sha256": actual, "source_status": source_status,
                "document_sha256": document["text_sha256"], "url": document["url"],
                "media_type": document["media_type"], "format": "fetched_document_text",
                "trust": "tool_output_untrusted_data",
                "evidence_status": "read_of_saved_fetch_snapshot_not_new_request",
                "text": text[offset:end], "offset": offset, "total_chars": len(text), **search,
                "has_more": next_call is not None, "next_call": next_call}}
        # The digest verifies the complete persisted result. Offsets address
        # the public JSON representation only, never private execution bindings.
        public_result = {key: value for key, value in result.items() if not key.startswith("_")}
        text = json.dumps(public_result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        end = min(offset + size, len(text))
        next_call = result_read_call(source, expected, end, size) if end < len(text) else None
        from .corpus_expression_role import is_expression, public_role
        return {"status": "ok", **({'_corpus_expression_only': True} if is_expression(result) else {}), "content": {
            **public_role(result),
            "source_ref": source, "source_sha256": actual, "source_status": source_status,
            **({'source_revocation':revocation,'valid_for_action':False,'original_record_retained':True} if revocation else {}),
            "trust": "tool_output_untrusted_data", "format": "tool_result_json",
            "evidence_status": "read_of_existing_observation_not_new_execution",
            "text": text[offset:end], "offset": offset, "total_chars": len(text),
            "has_more": next_call is not None, "next_call": next_call}}

    @staticmethod
    def _object(raw):
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            ToolResultReader._changed()
        if not isinstance(value, dict):
            ToolResultReader._changed()
        return value

    @staticmethod
    def _invalid():
        raise DomainFault(422, "TOOL_RESULT_QUERY_INVALID", "validation", "Invalid saved tool result query")

    @staticmethod
    def _missing():
        raise DomainFault(404, "TOOL_RESULT_SOURCE_NOT_FOUND", "not_found", "Saved tool result is unavailable in this task")

    @staticmethod
    def _changed():
        raise DomainFault(409, "TOOL_RESULT_HASH_MISMATCH", "conflict", "Saved tool result no longer matches the supplied evidence")
