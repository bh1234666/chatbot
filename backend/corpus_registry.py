"""Independent read-only registry for audited L2/L3 Persona corpora."""
from __future__ import annotations
import hashlib, json, os, re, sqlite3, threading, time
from pathlib import Path
from contextlib import ExitStack, closing, contextmanager
from typing import Any
from .domain import DomainFault, Principal, Store, new_id, scope_contains, utc_now
from .corpus_context import contextualize_hits, exact_short_hits, supports_context, literal_query_hits
from .corpus_behavior import retrieve_behavior_examples, retrieve_expression_examples
from .corpus_integrity import CorpusDigestMismatch, CorpusSnapshots, verified_corpus_digests, check_corpus_read_stop, corpus_read_stopping


class _HandoffCorpusPreflight:
    """Ephemeral registry-issued authority; never persisted or caller-supplied JSON."""
    def __init__(self, principal, catalog, roots, rows):
        from .r2_handoff import sha
        self.thread = threading.current_thread()
        self.principal = (principal.principal_id, principal.principal_type,
                          principal.owner_scope, tuple(principal.capabilities))
        self.catalog_sha256 = sha(catalog)
        self.roots = roots
        self.rows = rows


class CorpusRegistry:
    MODES={"none","default","custom"}; TIERS={"L2","L3"}; FORMATS={"jsonl","sqlite_fts"}
    def __init__(self,store:Store,allowed_roots:list[str]|None=None):
        self.store=store; roots=allowed_roots or [x for x in os.environ.get("AFV2_CORPUS_ALLOWED_ROOTS","").split(os.pathsep) if x]
        self.allowed_roots=tuple(Path(x).resolve() for x in roots)
        self.snapshots = CorpusSnapshots(store.data_dir / "corpus-runtime-snapshots")
        self._handoff_preflight_guard = threading.Lock()
        self._handoff_preflights = set()
        self._handoff_preflight_local = threading.local()
        with store.connect() as cx: cx.executescript("""
        CREATE TABLE IF NOT EXISTS corpus_registry_v2(
          corpus_id TEXT NOT NULL,owner_scope TEXT NOT NULL,version INTEGER NOT NULL,tier TEXT NOT NULL,
          path TEXT NOT NULL,format TEXT NOT NULL,sha256 TEXT NOT NULL,record_count INTEGER NOT NULL,
          deidentification_status TEXT NOT NULL,identity_confidence TEXT NOT NULL,status TEXT NOT NULL,
          enabled INTEGER NOT NULL,is_default INTEGER NOT NULL,archive_id TEXT,group_id TEXT,fts_path TEXT,
          fts_sha256 TEXT,health_json TEXT NOT NULL,description TEXT NOT NULL,created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,PRIMARY KEY(corpus_id,version));
        CREATE INDEX IF NOT EXISTS idx_corpus_v2_active ON corpus_registry_v2(owner_scope,status,enabled,is_default,tier);
        CREATE TABLE IF NOT EXISTS corpus_selection_events_v2(
          event_id TEXT PRIMARY KEY,handle_id TEXT,owner_scope TEXT NOT NULL,archive_id TEXT,group_id TEXT,
          persona_id TEXT,corpus_mode TEXT NOT NULL,corpus_id TEXT,version INTEGER,tier TEXT,
          citation_json TEXT NOT NULL,latency_ms INTEGER NOT NULL,degraded INTEGER NOT NULL,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS corpus_registration_requests_v2(
          owner_scope TEXT NOT NULL,request_id TEXT NOT NULL,request_hash TEXT NOT NULL,
          corpus_id TEXT NOT NULL,version INTEGER NOT NULL,result_json TEXT NOT NULL,
          created_at TEXT NOT NULL,PRIMARY KEY(owner_scope,request_id));
        """)
    @staticmethod
    def _admin(p:Principal):
        if not p.is_operator and "persona.manage" not in p.capabilities: raise DomainFault(403,"CORPUS_ADMIN_REQUIRED","authorization","Corpus management capability is required")
    def _allowed(self,p:Path)->bool:
        p=p.resolve(); return bool(self.allowed_roots) and any(p==r or r in p.parents for r in self.allowed_roots)
    @staticmethod
    def _sha(p:Path)->str:
        return verified_corpus_digests.sha256(p)
    def _runtime_row(self, row, resources):
        """Read the registered bytes from a protected snapshot, or verify uncached."""
        check_corpus_read_stop()
        projected = dict(row)
        try:
            for field, hash_field in (("path", "sha256"), ("fts_path", "fts_sha256")):
                if not row[field]:
                    continue
                check_corpus_read_stop()
                source = Path(row[field]).resolve()
                if not self._allowed(source):
                    return None
                try:
                    verified = resources.enter_context(self.snapshots.acquire(source, row[hash_field]))
                    projected["_snapshot_" + field] = True
                except CorpusDigestMismatch:
                    return None
                except OSError:
                    # Unsupported protection or resource limits retain the
                    # original full-verification path without cached claims.
                    if self._sha(source) != row[hash_field]:
                        return None
                    verified = source
                    projected["_snapshot_" + field] = False
                projected[field] = str(verified)
            check_corpus_read_stop()
            return projected
        except OSError:
            return None
    @staticmethod
    def _runtime_fts_uri(row):
        # The protected base file is immutable. Ignore untrusted sibling WAL
        # or journal files rather than allowing them to change query results.
        mode = "?mode=ro&immutable=1" if row.get("_snapshot_fts_path") else "?mode=ro"
        return Path(row["fts_path"]).resolve().as_uri() + mode
    def _validate_activation(self, row):
        """Management always verifies original bytes; runtime snapshots cannot mask edits."""
        for field, hash_field in (("path", "sha256"), ("fts_path", "fts_sha256")):
            if not row[field]:
                continue
            path = Path(row[field]).resolve()
            if not self._allowed(path) or not path.is_file() or self._sha(path) != row[hash_field]:
                raise DomainFault(409, "CORPUS_HASH_MISMATCH", "conflict", "Corpus bytes no longer match this version")
        if row["fts_path"] and not self._fts(Path(row["fts_path"]))["healthy"]:
            raise DomainFault(409, "CORPUS_FTS_UNHEALTHY", "conflict", "Corpus index is not healthy")
    @staticmethod
    def _fts(p:Path|None)->dict[str,Any]:
        if not p or not p.is_file(): return {"healthy":False,"reason":"FTS_NOT_FOUND","tables":[]}
        try:
            with closing(sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True)) as cx: tables=[r[0] for r in cx.execute("SELECT name FROM sqlite_master WHERE type='table' AND lower(name) LIKE '%fts%'")]
            return {"healthy":bool(tables),"reason":None if tables else "FTS_TABLE_NOT_FOUND","tables":tables[:20]}
        except sqlite3.Error as e: return {"healthy":False,"reason":type(e).__name__,"tables":[]}
    @staticmethod
    def _scope(p:Principal,b:dict[str,Any])->str:
        s=b.get("owner_scope") or p.owner_scope
        if not isinstance(s,str) or not scope_contains(p.owner_scope,s): raise DomainFault(403,"CORPUS_SCOPE_DENIED","authorization","Corpus scope is outside principal scope")
        return s
    def register(self,p:Principal,b:dict[str,Any])->dict[str,Any]:
        self._admin(p); tier=str(b.get("tier") or "").upper(); fmt=str(b.get("format") or "")
        if tier not in self.TIERS: raise DomainFault(403 if tier=="L1" else 422,"CORPUS_L1_FORBIDDEN" if tier=="L1" else "CORPUS_TIER_INVALID","authorization" if tier=="L1" else "validation","Only deidentified L2/L3 corpora may be registered")
        if fmt not in self.FORMATS: raise DomainFault(422,"CORPUS_FORMAT_INVALID","validation","format must be jsonl or sqlite_fts")
        path=Path(str(b.get("path") or "")).resolve()
        if not self._allowed(path): raise DomainFault(403,"CORPUS_PATH_NOT_ALLOWED","authorization","Corpus path is outside whitelist")
        if not path.is_file(): raise DomainFault(404,"CORPUS_FILE_NOT_FOUND","not_found","Corpus file was not found")
        deid=str(b.get("deidentification_status") or "")
        if deid not in {"deidentified","audited_deidentified"}: raise DomainFault(422,"CORPUS_DEIDENTIFICATION_REQUIRED","validation","Corpus must be audited as deidentified")
        confidence=str(b.get("identity_confidence") or "unknown")
        if confidence not in {"unknown","low","medium","high"}: raise DomainFault(422,"CORPUS_IDENTITY_CONFIDENCE_INVALID","validation","identity_confidence is invalid")
        sha=self._sha(path)
        if b.get("sha256") and str(b["sha256"]).upper()!=sha: raise DomainFault(422,"CORPUS_HASH_MISMATCH","validation","sha256 does not match source")
        fts=Path(str(b["fts_path"])).resolve() if b.get("fts_path") else None
        if fts and not self._allowed(fts): raise DomainFault(403,"CORPUS_PATH_NOT_ALLOWED","authorization","FTS path is outside whitelist")
        health=self._fts(fts) if fts else {"healthy":fmt=="jsonl","reason":None,"tables":[]}
        if fmt=="jsonl":
            with path.open("r",encoding="utf-8") as stream: count=sum(1 for line in stream if line.strip())
        else: count=0
        request_id=b.get("idempotency_key") or b.get("request_id")
        if not isinstance(request_id,str) or not request_id or len(request_id)>128: raise DomainFault(422,"IDEMPOTENCY_KEY_REQUIRED","validation","request_id or Idempotency-Key is required")
        expected=b.get("expected_version")
        if type(expected) is not int or expected<0: raise DomainFault(422,"EXPECTED_VERSION_REQUIRED","validation","expected_version is required")
        payload={k:v for k,v in b.items() if k not in {"request_id","idempotency_key"}}
        request_hash=hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False,separators=(",",":"),default=str).encode("utf-8")).hexdigest()
        cid=str(b.get("corpus_id") or new_id("corpus")); scope=self._scope(p,b); now=utc_now()
        with self.store._write_lock,self.store.connect() as cx:
            cx.execute("BEGIN IMMEDIATE")
            prior=cx.execute("SELECT request_hash,result_json FROM corpus_registration_requests_v2 WHERE owner_scope=? AND request_id=?",(scope,request_id)).fetchone()
            if prior:
                if prior["request_hash"]!=request_hash:
                    cx.rollback(); raise DomainFault(409,"IDEMPOTENCY_CONFLICT","conflict","request_id or Idempotency-Key was already used for different input")
                result=json.loads(prior["result_json"]); cx.rollback(); return result
            actual=int(cx.execute("SELECT COALESCE(MAX(version),0) FROM corpus_registry_v2 WHERE corpus_id=? AND owner_scope=?",(cid,scope)).fetchone()[0])
            if expected!=actual:
                cx.rollback(); raise DomainFault(409,"VERSION_CONFLICT","conflict","Corpus version changed")
            version=actual+1
            cx.execute("UPDATE corpus_registry_v2 SET status='SUPERSEDED',enabled=0,updated_at=? WHERE corpus_id=? AND owner_scope=? AND status='ACTIVE'",(now,cid,scope))
            cx.execute("INSERT INTO corpus_registry_v2 VALUES("+",".join("?"*21)+")",(cid,scope,version,tier,str(path),fmt,sha,count,deid,confidence,"ACTIVE",int(b.get("enabled") is not False),int(b.get("default") is True),b.get("archive_id"),b.get("group_id"),str(fts) if fts else None,self._sha(fts) if fts and fts.is_file() else None,json.dumps(health),str(b.get("description") or "")[:1000],now,now))
            row=cx.execute("SELECT * FROM corpus_registry_v2 WHERE corpus_id=? AND owner_scope=? AND version=?",(cid,scope,version)).fetchone(); result=self._view(row)
            cx.execute("INSERT INTO corpus_registration_requests_v2 VALUES(?,?,?,?,?,?,?)",(scope,request_id,request_hash,cid,version,json.dumps(result,ensure_ascii=False),now))
            self.store._append_event(cx,f"corpus:{cid}","corpus.registered",p.principal_id,{"corpus_id":cid,"version":version,"request_id":request_id,"tier":tier,"sha256":sha})
            cx.commit(); return result
    @staticmethod
    def _view(r): return {"corpus_id":r["corpus_id"],"version":r["version"],"tier":r["tier"],"path":r["path"],"format":r["format"],"sha256":r["sha256"],"record_count":r["record_count"],"deidentification_status":r["deidentification_status"],"identity_confidence":r["identity_confidence"],"status":r["status"],"enabled":bool(r["enabled"]),"default":bool(r["is_default"]),"archive_id":r["archive_id"],"group_id":r["group_id"],"fts_path":r["fts_path"],"fts_sha256":r["fts_sha256"],"health":json.loads(r["health_json"]),"description":r["description"]}
    @staticmethod
    def _candidate_order(r, principal_scope:str):
        owner=str(r["owner_scope"] or "").rstrip("/"); principal=principal_scope.rstrip("/")
        scope_distance=abs(len(owner.split("/"))-len(principal.split("/")))
        return (0 if r["tier"]=="L2" else 1,
                -int(bool(r["archive_id"])), -int(bool(r["group_id"])), scope_distance,
                str(r["corpus_id"]), -int(r["version"]))
    def list(self,p:Principal):
        with self.store.connect() as cx: rows=cx.execute("SELECT * FROM corpus_registry_v2 WHERE owner_scope=? ORDER BY corpus_id,version",(p.owner_scope,)).fetchall()
        return [self._view(r) for r in rows]
    def get(self,p:Principal,cid:str,version:int|None=None):
        with self.store.connect() as cx: r=cx.execute("SELECT * FROM corpus_registry_v2 WHERE corpus_id=? AND owner_scope=? AND (? IS NULL OR version=?) ORDER BY version DESC LIMIT 1",(cid,p.owner_scope,version,version)).fetchone()
        if not r: raise DomainFault(404,"CORPUS_NOT_FOUND","not_found","Corpus was not found")
        return self._view(r)
    def health(self,p:Principal,cid:str):
        started=time.monotonic()
        with self.store.connect() as cx: r=cx.execute("SELECT * FROM corpus_registry_v2 WHERE corpus_id=? AND owner_scope=? AND status='ACTIVE' ORDER BY version DESC LIMIT 1",(cid,p.owner_scope)).fetchone()
        if not r: raise DomainFault(404,"CORPUS_NOT_FOUND","not_found","Active corpus was not found")
        v=self._view(r); path=Path(v["path"]); actual=self._sha(path) if path.is_file() else None; fts_path=Path(v["fts_path"]) if v.get("fts_path") else None; fts=self._fts(fts_path) if fts_path else v["health"]
        fts_hash_matches=(not fts_path or (fts_path.is_file() and self._sha(fts_path)==v.get("fts_sha256")))
        return {**v,"healthy":actual==v["sha256"] and bool(fts.get("healthy")) and fts_hash_matches,"source_hash_matches":actual==v["sha256"],"fts_hash_matches":fts_hash_matches,"fts_health":fts,"latency_ms":int((time.monotonic()-started)*1000)}
    def set_enabled(self,p:Principal,cid:str,enabled:bool):
        self._admin(p)
        with self.store._write_lock,self.store.connect() as cx:
            r=cx.execute("SELECT * FROM corpus_registry_v2 WHERE corpus_id=? AND owner_scope=? AND status='ACTIVE'",(cid,p.owner_scope)).fetchone()
            if not r: raise DomainFault(404,"CORPUS_NOT_FOUND","not_found","Active corpus was not found")
            if enabled: self._validate_activation(r)
            cx.execute("UPDATE corpus_registry_v2 SET enabled=?,updated_at=? WHERE corpus_id=? AND owner_scope=? AND version=?",(int(enabled),utc_now(),cid,p.owner_scope,r["version"])); cx.commit()
        return self.get(p,cid,r["version"])
    def rollback(self,p:Principal,cid:str,version:int):
        self._admin(p)
        with self.store._write_lock,self.store.connect() as cx:
            r=cx.execute("SELECT * FROM corpus_registry_v2 WHERE corpus_id=? AND owner_scope=? AND version=?",(cid,p.owner_scope,version)).fetchone()
            if not r: raise DomainFault(404,"CORPUS_VERSION_NOT_FOUND","not_found","Corpus version was not found")
            self._validate_activation(r)
            cx.execute("UPDATE corpus_registry_v2 SET status='SUPERSEDED',enabled=0,updated_at=? WHERE corpus_id=? AND owner_scope=? AND status='ACTIVE'",(utc_now(),cid,p.owner_scope)); cx.execute("UPDATE corpus_registry_v2 SET status='ACTIVE',enabled=1,updated_at=? WHERE corpus_id=? AND owner_scope=? AND version=?",(utc_now(),cid,p.owner_scope,version)); cx.commit()
        return self.get(p,cid,version)
    def persona_context(self,p:Principal,mode:str,cid:str|None=None,archive_id:str|None=None,group_id:str|None=None):
        if mode not in self.MODES: raise DomainFault(422,"CORPUS_MODE_INVALID","validation","corpus_mode must be none, default, or custom")
        if mode=="none": return {"mode":"none","corpus_id":None,"version":None,"source_tiers":[],"method":"disabled","isolation":"persona/archive/group","identity_confidence":"unknown"}
        with self.store.connect() as cx:
            if mode=="custom":
                if not cid: raise DomainFault(422,"CUSTOM_CORPUS_ID_REQUIRED","validation","custom mode requires corpus_id")
                rows=cx.execute("SELECT * FROM corpus_registry_v2 WHERE corpus_id=? AND status='ACTIVE' AND enabled=1",(cid,)).fetchall()
            else: rows=cx.execute("SELECT * FROM corpus_registry_v2 WHERE status='ACTIVE' AND enabled=1 AND is_default=1 ORDER BY CASE tier WHEN 'L2' THEN 0 ELSE 1 END").fetchall()
        rows=[r for r in rows if scope_contains(r["owner_scope"],p.owner_scope) or scope_contains(p.owner_scope,r["owner_scope"])]
        rows=[r for r in rows if (not r["archive_id"] or (archive_id and r["archive_id"]==archive_id)) and (not r["group_id"] or (group_id and r["group_id"]==group_id))]
        rows.sort(key=lambda row:self._candidate_order(row,p.owner_scope))
        if not rows: return {"mode":mode,"corpus_id":cid,"version":None,"source_tiers":[],"method":"L2-first; L3-on-demand","isolation":"persona/archive/group","identity_confidence":"unknown","degraded":True}
        r=rows[0]; return {"mode":mode,"corpus_id":r["corpus_id"],"version":r["version"],"source_tiers":sorted({x["tier"] for x in rows}),"method":"L2-first; L3-on-demand","isolation":"persona/archive/group","identity_confidence":r["identity_confidence"],"deidentification_status":r["deidentification_status"],"degraded":False}
    @staticmethod
    def _participation_context(connection, p, archive_id):
        archive = connection.execute("SELECT * FROM qq_archives WHERE archive_id=?", (archive_id,)).fetchone()
        if not archive or not scope_contains(archive["owner_scope"], p.owner_scope):
            return None
        persona = connection.execute(
            "SELECT corpus_context_json FROM persona_records_v2 WHERE persona_id=? AND version=? "
            "UNION ALL SELECT corpus_context_json FROM persona_published_versions_v2 WHERE persona_id=? AND version=? LIMIT 1",
            (archive["persona_id"], archive["persona_version"], archive["persona_id"], archive["persona_version"])).fetchone()
        binding = json.loads(persona[0] or "{}") if persona else {}
        if not isinstance(binding, dict) or binding.get("mode") not in {"default", "custom"}:
            return None
        return archive, binding

    def _participation_expression_items(self, p, archive, group_id, binding, evidence, *, message=None):
        """Make already-selected original examples selectable, not mandatory wording."""
        from .r2_handoff import sha
        if not isinstance(evidence, dict) or evidence.get("schema") != "persona-behavior-evidence/v1":
            return []
        citation = evidence.get("citation")
        examples = evidence.get("examples")
        if not isinstance(citation, dict) or not isinstance(examples, list) or not 1 <= len(examples) <= 4:
            return []
        ids = [item.get("example_id") for item in examples if isinstance(item, dict)]
        if (len(ids) != len(examples) or any(not isinstance(i, str) or not i for i in ids)
                or len(set(ids)) != len(ids) or ids != citation.get("example_ids")
                or citation.get("partition") != "train" or citation.get("tier") != "L3"
                or citation.get("selection_role") != "participation_behavior"):
            return []
        try:
            with self.store.connect() as db:
                row = db.execute("SELECT * FROM corpus_registry_v2 WHERE corpus_id=? AND version=?",
                    (citation.get("corpus_id"), citation.get("version"))).fetchone()
            if (row is None or row["status"] != "ACTIVE" or row["enabled"] != 1
                    or row["tier"] != "L3" or row["format"] != "sqlite_fts"
                    or row["archive_id"] != archive["archive_id"] or row["group_id"] != str(group_id)
                    or not scope_contains(row["owner_scope"], p.owner_scope)
                    or row["sha256"] != citation.get("sha256")
                    or row["fts_sha256"] != row["sha256"] or row["fts_path"] != row["path"]
                    or (binding["mode"] == "custom" and row["corpus_id"] != binding.get("corpus_id"))):
                return []
            bound = {key: row[key] for key in ("corpus_id", "version", "owner_scope", "sha256",
                "fts_sha256", "archive_id", "group_id", "tier")}
            items = []
            with ExitStack() as resources:
                verified = self._runtime_row(row, resources)
                if verified is None:
                    return []
                with closing(sqlite3.connect(self._runtime_fts_uri(verified), uri=True)) as db:
                    db.set_progress_handler(corpus_read_stopping, 1000)
                    try:
                        style = retrieve_expression_examples(db, message) if message else None
                    except sqlite3.Error:
                        check_corpus_read_stop()
                        style = None  # Missing expression index does not change participation evidence.
                    # Participation windows retain their original observation
                    # role. A miss (including pure media) must not promote an
                    # unrelated surface-shape window into an expression match.
                    if not style:
                        return []
                    style_basis = style["retrieval_basis"]
                    source_observations = style.get("source_observations", {})
                    if not isinstance(source_observations, dict):
                        source_observations = {}
                    selected_examples, selection_bases, seen_sequences, size = [], {}, set(), 0
                    for example in style["examples"]:
                        observed = example["observed_next"]
                        signature = tuple(event["text"] for event in [*example["context"], observed])
                        if (not observed["content_known"] or not observed["text"].strip()
                                or example["example_id"] in selection_bases or signature in seen_sequences):
                            continue
                        characters = len(json.dumps(example, ensure_ascii=False))
                        if len(selected_examples) >= 4 or size + characters > 7000:
                            continue
                        selected_examples.append(example)
                        selection_bases[example["example_id"]] = style_basis
                        seen_sequences.add(signature)
                        size += characters
                    ids = [item["example_id"] for item in selected_examples]
                    for example_id in ids:
                        check_corpus_read_stop()
                        retrieval_basis = selection_bases[example_id]
                        source = db.execute("SELECT example_json FROM behavior_examples "
                            "WHERE example_id=? AND partition='train'", (example_id,)).fetchone()
                        if source is None:
                            return []
                        sample = json.loads(source[0])
                        events = [{key: event[key] for key in
                            ("speaker_alias", "offset_seconds", "text", "content_known", "source_ordinal")}
                            for event in [*sample["context"], sample["observed_next"]]]
                        original = {"example_id": example_id, "context": events[:-1], "observed_next": events[-1]}
                        # Never trust an input dictionary as the registered original text.
                        if original != next(item for item in selected_examples if item["example_id"] == example_id):
                            return []
                        observation = source_observations.get(example_id)
                        if not isinstance(observation, dict):
                            observation = {"reply_target": "unknown",
                                           "observation_role": "context_observation"}
                        interpretation = (
                            "Optional source expression context. Metadata locates the matched source message; "
                            "it does not establish a reply, invitation, addressee, identity, fact, or experience. "
                            "observed_next is context observation only; use fitting tone, rhythm, and stopping point. "
                            "Source metadata: "
                            + json.dumps(observation, ensure_ascii=False, sort_keys=True)
                        )
                        text = json.dumps({"original_expression_example": original,
                            "interpretation": interpretation}, ensure_ascii=False)
                        selected_citation = {"corpus_id": row["corpus_id"], "version": row["version"],
                            "tier": "L3", "chunk_id": example_id, "partition": "train",
                            "selection_role": "optional_original_expression", "retrieval_basis": retrieval_basis}
                        item = {"citation": selected_citation, "text": text, "registry_binding": bound}
                        item["ref"] = "behavior:" + sha(item)
                        items.append(item)
            return items
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            check_corpus_read_stop()
            return []

    def select_handoff_catalog(self, p, archive_id, group_id, message, handle_id, *, participation_evidence=None):
        """Freeze the actual registered selection, not a new semantic approval."""
        from .r2_handoff import sha
        with self.store.connect() as db:
            context = self._participation_context(db, p, archive_id)
        if context is None:
            return {"items": [], "bindings": [], "context": {"mode": "none", "context": [], "citations": []}}
        archive, binding = context
        selection = self.select_runtime(p, {"message": message, "corpus_query_text": message,
            "channel": "qq", "_automatic_style_catalog": True, "corpus_mode": binding["mode"], "corpus_id": binding.get("corpus_id"),
            "persona_id": archive["persona_id"], "envelope": {"archive_id": archive_id, "group": group_id}}, handle_id)
        items, bindings = [], []
        with self.store.connect() as db:
            for citation, text in zip(selection.get("citations", []), selection.get("context", [])):
                row = db.execute("SELECT * FROM corpus_registry_v2 WHERE corpus_id=? AND version=?",
                    (citation["corpus_id"], citation["version"])).fetchone()
                if row is None:
                    raise DomainFault(409, "R2_HANDOFF_CORPUS_STALE", "concurrency", "Selected corpus disappeared")
                bound = {key: row[key] for key in ("corpus_id", "version", "owner_scope", "sha256", "fts_sha256",
                    "archive_id", "group_id", "tier")}
                item = {"citation": citation, "text": text, "registry_binding": bound}
                item["ref"] = "behavior:" + sha(item)
                items.append(item)
                if bound not in bindings: bindings.append(bound)
        for item in self._participation_expression_items(p, archive, group_id, binding, participation_evidence, message=message):
            if item["ref"] not in {existing["ref"] for existing in items}:
                items.append(item)
                if item["registry_binding"] not in bindings:
                    bindings.append(item["registry_binding"])
        return {"items": items, "bindings": bindings, "context": selection,
                "persona": {"archive_id": archive_id, "persona_id": archive["persona_id"],
                            "persona_version": archive["persona_version"], "binding": binding},
                "approval_basis": "published_registry_and_verified_bytes_not_new_semantic_review"}

    @staticmethod
    def _handoff_row_key(row, bound):
        # File location/format are not in the older frozen registry binding.
        # Recheck them too; a preflight must not authorize a newly pointed file.
        fields = set(bound) | {'path', 'fts_path', 'format', 'status', 'enabled'}
        return tuple((key, row[key]) for key in sorted(fields))

    @staticmethod
    def _handoff_row_matches(p, row, bound):
        return (row is not None and row['status'] == 'ACTIVE' and row['enabled'] == 1
                and all(row[key] == value for key, value in bound.items())
                and (scope_contains(row['owner_scope'], p.owner_scope)
                     or scope_contains(p.owner_scope, row['owner_scope'])))

    @contextmanager
    def preflight_handoff_catalog(self, p, catalog):
        """Acquire live verified bytes outside storage admission; pin until exit."""
        if self.store._write_lock._is_owned():
            raise RuntimeError('Corpus preflight must precede writer admission')
        check_corpus_read_stop()
        bindings = catalog.get('bindings', [])
        with self.store.connect() as db:
            db.execute('BEGIN')
            rows = [db.execute('SELECT * FROM corpus_registry_v2 WHERE corpus_id=? AND version=?',
                    (bound['corpus_id'], bound['version'])).fetchone() for bound in bindings]
        if any(not self._handoff_row_matches(p, row, bound) for row, bound in zip(rows, bindings)):
            yield None
            return
        roots = self.allowed_roots
        with ExitStack() as resources:
            available = True
            try:
                for row in rows:
                    for field, hash_field in (('path', 'sha256'), ('fts_path', 'fts_sha256')):
                        if not row[field]:
                            continue
                        source = Path(row[field]).resolve()
                        if not self._allowed(source):
                            available = False
                            break
                        resources.enter_context(self.snapshots.pin_verified_bytes(source, row[hash_field]))
                    if not available:
                        break
            except OSError:
                # Protection/bytes unavailable: use the original stale-corpus
                # path, never fall back to hashing an unpinned source in writer.
                available = False
            if not available:
                yield None
                return
            proof = _HandoffCorpusPreflight(p, catalog, roots, tuple(
                self._handoff_row_key(row, bound) for row, bound in zip(rows, bindings)))
            active = getattr(self._handoff_preflight_local, 'proofs', None)
            if active is None:
                active = self._handoff_preflight_local.proofs = []
            with self._handoff_preflight_guard:
                self._handoff_preflights.add(proof)
            try:
                active.append(proof)
                yield proof
            finally:
                if proof in active:
                    active.remove(proof)
                with self._handoff_preflight_guard:
                    self._handoff_preflights.discard(proof)

    def _current_handoff_preflight(self, p, catalog, preflight):
        from .r2_handoff import sha
        if preflight is None:
            # A deferred owner callback borrows its caller's live file leases.
            # Match only this thread's short commit scope, never a prior verdict.
            for candidate in reversed(getattr(self._handoff_preflight_local, 'proofs', ())):
                current = self._current_handoff_preflight(p, catalog, candidate)
                if current is not None:
                    return current
            return None
        if type(preflight) is not _HandoffCorpusPreflight:
            return None
        with self._handoff_preflight_guard:
            if preflight not in self._handoff_preflights:
                return None
        valid = (preflight.thread is threading.current_thread()
                and preflight.principal == (p.principal_id, p.principal_type, p.owner_scope, tuple(p.capabilities))
                and preflight.catalog_sha256 == sha(catalog)
                and preflight.roots == self.allowed_roots)
        return preflight if valid else None

    def validate_handoff_catalog(self, p, catalog, connection, *, preflight=None, allow_file_io=True):
        """Validate frozen exact bytes without running corpus retrieval again."""
        check_corpus_read_stop()
        pinned = preflight is not None or not allow_file_io or self.store._write_lock._is_owned()
        if catalog.get('bindings') and pinned:
            preflight = self._current_handoff_preflight(p, catalog, preflight)
            if preflight is None:
                return False
        persona = catalog.get("persona")
        if persona:
            current = self._participation_context(connection, p, persona["archive_id"])
            if (current is None or current[0]["persona_id"] != persona["persona_id"]
                    or current[0]["persona_version"] != persona["persona_version"] or current[1] != persona["binding"]):
                return False
        with ExitStack() as resources:
            for index, bound in enumerate(catalog.get("bindings", [])):
                row = connection.execute("SELECT * FROM corpus_registry_v2 WHERE corpus_id=? AND version=?",
                    (bound["corpus_id"], bound["version"])).fetchone()
                if not self._handoff_row_matches(p, row, bound):
                    return False
                if pinned:
                    if self._handoff_row_key(row, bound) != preflight.rows[index]:
                        return False
                elif self._runtime_row(row, resources) is None:
                    return False
        return True

    def select_participation_l2(self, p: Principal, archive_id: str, group_id: str):
        """Same corpus owner and protected bytes for the patrol's stable L2 view."""
        if not archive_id or not group_id:
            return []
        entries = []
        try:
            with self.store.connect() as connection:
                connection.execute("BEGIN")
                context = self._participation_context(connection, p, archive_id)
                if context is None:
                    return []
                _, binding = context
                rows = connection.execute(
                    "SELECT * FROM corpus_registry_v2 WHERE status='ACTIVE' AND enabled=1 AND tier='L2' "
                    "AND archive_id=? AND group_id=? ORDER BY version DESC,corpus_id",
                    (archive_id, group_id)).fetchall()
                rows = [row for row in rows if scope_contains(row['owner_scope'], p.owner_scope)
                    and (row['is_default'] if binding['mode']=='default'
                         else row['corpus_id']==binding.get('corpus_id'))][:2]
            with ExitStack() as resources:
                for row in rows:
                    verified = self._runtime_row(row, resources)
                    if verified is None:
                        continue
                    if verified['format']=='jsonl':
                        with Path(verified['path']).open(encoding='utf-8') as stream:
                            for line in stream:
                                if len(entries)>=8:
                                    break
                                try:
                                    item=json.loads(line)
                                except (ValueError, TypeError):
                                    continue
                                summary=str(item.get('summary') or '').strip() if isinstance(item,dict) else ''
                                if summary:
                                    entries.append(summary[:2000])
                    elif verified['format']=='sqlite_fts' and verified['fts_path']:
                        with closing(sqlite3.connect(self._runtime_fts_uri(verified),uri=True)) as db:
                            records=db.execute("SELECT summary FROM chunks ORDER BY confidence DESC,chunk_id LIMIT ?",
                                               (8-len(entries),)).fetchall()
                        entries.extend(str(item[0]).strip()[:2000] for item in records if str(item[0] or '').strip())
                    if len(entries)>=8:
                        break
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            # An optional corpus cannot disable participation or required tools.
            return []
        return entries

    def select_participation(self, p: Principal, archive_id: str, group_id: str,
                             message: str, *, adjacent_repeat: bool, handle_id: str | None = None):
        with ExitStack() as resources:
            return self._select_participation(p, archive_id, group_id, message,
                adjacent_repeat=adjacent_repeat, handle_id=handle_id, resources=resources)

    def _select_participation(self, p, archive_id, group_id, message, *,
                              adjacent_repeat, handle_id, resources):
        """Read an explicitly Archive/group-bound behavior corpus before deciding to speak."""
        started = time.monotonic()
        if not archive_id or not group_id:
            return None
        try:
            with self.store.connect() as cx:
                cx.execute("BEGIN")
                context = self._participation_context(cx, p, archive_id)
                if context is None:
                    return None
                archive, binding = context
                rows = cx.execute("SELECT * FROM corpus_registry_v2 WHERE status='ACTIVE' AND enabled=1 "
                    "AND tier='L3' AND format='sqlite_fts' AND archive_id=? AND group_id=? ORDER BY version DESC,corpus_id",
                    (archive_id, group_id)).fetchall()
            for row in rows:
                if not scope_contains(row["owner_scope"], p.owner_scope):
                    continue
                if binding["mode"] == "custom" and row["corpus_id"] != binding.get("corpus_id"):
                    continue
                path = Path(row["path"]).resolve()
                if (not self._allowed(path) or not path.is_file() or not row["fts_path"]
                        or Path(row["fts_path"]).resolve() != path
                        or row["fts_sha256"] != row["sha256"]):
                    continue
                verified_row = self._runtime_row(row, resources)
                if verified_row is None:
                    continue
                path = Path(verified_row["fts_path"])
                with closing(sqlite3.connect(self._runtime_fts_uri(verified_row), uri=True)) as db:
                    evidence = retrieve_behavior_examples(db, message, adjacent_repeat=adjacent_repeat)
                if not evidence or not evidence["examples"]:
                    continue
                citation = {"corpus_id": row["corpus_id"], "version": row["version"], "tier": "L3",
                            "sha256": row["sha256"], "shape": evidence["shape"],
                            "example_ids": [item["example_id"] for item in evidence["examples"]],
                            "selection_role": "participation_behavior", "partition": "train"}
                latency = int((time.monotonic() - started) * 1000)
                if handle_id:
                    with self.store.connect() as cx:
                        cx.execute("INSERT INTO corpus_selection_events_v2 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                            new_id("corpus-selection"), handle_id, p.owner_scope, archive_id, group_id,
                            archive["persona_id"], binding["mode"], row["corpus_id"], row["version"], "L3",
                            json.dumps([citation]), latency, 0, utc_now()))
                return {**evidence, "citation": citation, "retrieval_latency_ms": latency}
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            # Optional corpus evidence cannot disable ordinary participation or tools.
            return None
        return None

    def query_operation_corpus(self, principal, handle_id, tier, query):
        """Query existing registered sources using only the admitted QQ owner."""
        if tier not in {"L2", "L3"}:
            raise DomainFault(422, "RETRIEVAL_DOMAIN_INVALID", "validation", "Unsupported corpus tier")
        with self.store.connect() as connection:
            context = self.store.operation_execution_context(principal.owner_scope, handle_id, connection=connection)
            if (context is None or context.principal is None
                    or context.principal.principal_id != principal.principal_id
                    or context.principal.principal_type != principal.principal_type):
                raise DomainFault(403, "RETRIEVAL_DOMAIN_SCOPE_REQUIRED", "authorization",
                                  "QQ corpus query requires the admitted operation actor")
            state = connection.execute("SELECT checkpoint_json FROM interrupt_handle_state WHERE handle_id=? AND owner_scope=?",
                                       (handle_id, principal.owner_scope)).fetchone()
            inbox = connection.execute("SELECT endpoint_id,bot_identity,payload_json FROM qq_inbox WHERE handle_id=? AND owner_scope=?",
                                       (handle_id, principal.owner_scope)).fetchone()
            try:
                binding = json.loads(state[0])["interrupt_runtime"]["input_lifecycle"]["binding"] if state else {}
                payload = json.loads(inbox["payload_json"]) if inbox else {}
                if (binding.get("channel") != "qq" or binding.get("owner_scope") != principal.owner_scope
                        or binding.get("conversation_id") != context.conversation_id or inbox is None
                        or binding.get("endpoint_id") != inbox["endpoint_id"]
                        or str(binding.get("bot_identity")) != str(inbox["bot_identity"])
                        or not binding.get("group_id") or str(binding["group_id"]) != str(payload.get("group_id"))):
                    raise ValueError("QQ source binding differs")
                resolved = self._participation_context(connection, principal, binding["archive_id"])
                if resolved is None or resolved[0]["status"] != "ACTIVE":
                    raise ValueError("Archive corpus access is disabled")
                archive, mode = resolved
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                raise DomainFault(403, "RETRIEVAL_DOMAIN_SCOPE_REQUIRED", "authorization",
                                  "QQ corpus query requires its active Archive and group binding") from exc
            rows = connection.execute("SELECT * FROM corpus_registry_v2 WHERE status='ACTIVE' AND enabled=1 AND tier=? "
                                      "AND (?='default' AND is_default=1 OR ?='custom' AND corpus_id=?)",
                                      (tier, mode["mode"], mode["mode"], mode.get("corpus_id"))).fetchall()
            rows = [row for row in rows if (scope_contains(row["owner_scope"], principal.owner_scope)
                    or scope_contains(principal.owner_scope, row["owner_scope"]))
                    and (not row["archive_id"] or row["archive_id"] == binding["archive_id"])
                    and (not row["group_id"] or str(row["group_id"]) == str(binding["group_id"]))]
        # A healthy target tier with no matching text is not an unavailable domain.
        # Validate availability separately so L2 fallback cannot hide a broken L3 source.
        with ExitStack() as resources:
            ready = False
            for row in rows:
                verified = self._runtime_row(row, resources)
                if verified is None or not verified.get("fts_path"):
                    continue
                try:
                    with closing(sqlite3.connect(self._runtime_fts_uri(verified), uri=True)) as db:
                        db.execute("SELECT c.chunk_id,c.title,c.summary,c.confidence FROM chunks_fts f "
                                   "JOIN chunks c ON c.chunk_id=f.chunk_id LIMIT 0")
                    ready = True
                    break
                except sqlite3.Error:
                    continue
            if not ready:
                raise DomainFault(503, "RETRIEVAL_DOMAIN_NOT_READY", "dependency",
                                  "The bound registered corpus tier is unavailable", retryable=True)
            body = {"channel": "qq", "archive_id": binding["archive_id"], "group_id": str(binding["group_id"]),
                    "persona_id": archive["persona_id"], "corpus_mode": mode["mode"],
                    "corpus_id": mode.get("corpus_id"), "corpus_query_text": query,
                    "message": query, "corpus_instance_needed": tier == "L3",
                    "corpus_query_match": "literal_first" if tier == "L3" else "lexical"}
            result = self._select_runtime(principal, body, handle_id, resources)
        if len(result.get("context", [])) != len(result.get("citations", [])):
            raise DomainFault(503, "RETRIEVAL_DOMAIN_NOT_READY", "dependency", "Corpus citation alignment is unavailable")
        return result

    def select_runtime(self,p:Principal,b:dict[str,Any],handle_id:str|None=None):
        check_corpus_read_stop()
        # Every QQ automatic entry keeps its authored query while giving the
        # retrieved material only an expression role. Explicit operation lookup
        # calls the private owner below and retains its literal query semantics.
        if b.get("channel") == "qq":
            b = {**b, "_automatic_style_catalog": True}
        with ExitStack() as resources:
            return self._select_runtime(p, b, handle_id, resources)

    def _select_runtime(self, p, b, handle_id, resources):
        started=time.monotonic(); mode=str(b.get("corpus_mode") or "none"); envelope=b.get("envelope") if isinstance(b.get("envelope"),dict) else {}; archive_id=b.get("archive_id") or envelope.get("archive_id"); group_id=b.get("group_id") or envelope.get("group") or envelope.get("group_id"); base=self.persona_context(p,mode,b.get("corpus_id"),archive_id,str(group_id) if group_id else None); contexts=[]; citations=[]; degraded=bool(base.get("degraded"))
        from .corpus_query import runtime_corpus_query
        query=runtime_corpus_query(b)
        automatic_style=b.get("_automatic_style_catalog") is True
        conversation_recall=any(marker in query for marker in
            ("刚才","之前","前面","我问过","我说过","你记得","还记得","昨晚那个","这个群见过"))
        # QQ corpus material already has the original expression-only role.
        # Remembering a fact still uses current history/Memory, but temporal
        # wording must not switch off the Persona's unrelated expression aid.
        expression_only=b.get('channel')=='qq'
        selection_reason=("persona_expression_reference" if expression_only else
            "conversation_history_priority" if conversation_recall else "corpus_relevance")
        if mode!="none" and not degraded and (expression_only or not conversation_recall):
            with self.store.connect() as cx: rows=cx.execute("SELECT * FROM corpus_registry_v2 WHERE status='ACTIVE' AND enabled=1 AND (?='default' AND is_default=1 OR ?='custom' AND corpus_id=?) ORDER BY CASE tier WHEN 'L2' THEN 0 ELSE 1 END",(mode,mode,b.get("corpus_id"))).fetchall()
            rows=[r for r in rows if scope_contains(r["owner_scope"],p.owner_scope) or scope_contains(p.owner_scope,r["owner_scope"])]
            rows=[r for r in rows if (not r["archive_id"] or (archive_id and r["archive_id"]==archive_id)) and (not r["group_id"] or (group_id and r["group_id"]==str(group_id)))]
            rows=[verified for row in rows if (verified := self._runtime_row(row, resources)) is not None]
            rows.sort(key=lambda row:self._candidate_order(row,p.owner_scope))
            identifiers=[x for x in re.findall(r"[A-Za-z0-9_]{3,}",query) if not x.isdigit()]
            terms=[]
            if identifiers: terms=list(dict.fromkeys(identifiers))[:8]
            else:
                for part in re.findall(r"[\u3400-\u9fff]{2,}",query):
                    if len(part)>4: terms.extend(part[i:i+2] for i in range(len(part)-1))
                    else: terms.append(part)
                terms=list(dict.fromkeys(terms))[:16]
            def query_fts(row, exact_phrases=None, search_terms=None, raw_query=None, require_all=False):
                check_corpus_read_stop()
                active_terms=list(search_terms or terms)
                if not row: return []
                try:
                    with closing(sqlite3.connect(self._runtime_fts_uri(row),uri=True)) as db:
                        db.row_factory=sqlite3.Row
                        db.set_progress_handler(corpus_read_stopping, 1000)
                        contextual = supports_context(db)
                        if contextual:
                            exact = exact_short_hits(db, query if raw_query is None else raw_query,
                                strip_rendered_qq_markers=not (
                                    b.get("channel") == "qq" and isinstance(b.get("corpus_query_text"), str)))
                            if exact:
                                return contextualize_hits(db, exact)
                        if b.get("corpus_query_match") == "literal_first" and row.get("tier") == "L3":
                            literal = literal_query_hits(db, b.get("corpus_query_text"))
                            if literal:
                                return contextualize_hits(db, literal) if contextual else literal
                        if not active_terms:
                            return []
                        table="chunks_fts"
                        mixed_parts=re.findall(r"[\u3400-\u9fff]{2,}",query)
                        if identifiers and mixed_parts and require_all and search_terms is None:
                            # A Latin identifier alone is not the intent of a mixed-language
                            # style query. Keep Chinese context while retaining every identifier.
                            if db.execute("SELECT 1 FROM sqlite_master WHERE name='chunks_fts_trigram' "
                                          "AND type='table'").fetchone():
                                table="chunks_fts_trigram"
                            fragments=list(dict.fromkeys(
                                fragment for part in mixed_parts
                                for fragment in ([part] if len(part)==2 else
                                                 [part[i:i+3] for i in range(len(part)-2)])))
                            if len(fragments)>16:
                                fragments=[fragments[i*(len(fragments)-1)//15] for i in range(16)]
                            expression=" AND ".join('"'+part.replace('"','')+'"' for part in active_terms)
                            predicate=" OR ".join(
                                "instr(COALESCE(c.title,'')||char(10)||COALESCE(c.summary,''),?)>0"
                                for _ in fragments)
                            hits=db.execute(
                                f"SELECT c.chunk_id,c.title,c.summary,c.confidence FROM {table} f "
                                f"JOIN chunks c ON c.chunk_id=f.chunk_id WHERE {table} MATCH ? "
                                f"AND ({predicate}) ORDER BY bm25({table}) LIMIT 6",
                                (expression,*fragments)).fetchall()
                            return contextualize_hits(db,hits) if contextual else hits
                        chinese_parts=re.findall(r"[\u3400-\u9fff]{3,}",query if raw_query is None else raw_query)
                        if not identifiers and chinese_parts and db.execute(
                                "SELECT 1 FROM sqlite_master WHERE name='chunks_fts_trigram' AND type='table'").fetchone():
                            table="chunks_fts_trigram"
                            active_terms=list(dict.fromkeys(
                                part[i:i+3] for part in chinese_parts for i in range(len(part)-2)))
                            if len(active_terms)>16:
                                # Cover the whole request, not only its opening phrase.
                                active_terms=[active_terms[i*(len(active_terms)-1)//15] for i in range(16)]
                        for phrase in exact_phrases or []:
                            clean=phrase.replace('"','').strip()
                            if len(clean)<4: continue
                            exact=db.execute(f"SELECT c.chunk_id,c.title,c.summary,c.confidence FROM {table} f JOIN chunks c ON c.chunk_id=f.chunk_id WHERE {table} MATCH ? ORDER BY bm25({table}) LIMIT 6",('"'+clean+'"',)).fetchall()
                            if exact: return contextualize_hits(db, exact) if contextual else exact
                        # For automatic Chinese expression lookup, a related
                        # source phrase need not repeat every authored trigram.
                        # Mixed identifiers still retain their Chinese context
                        # constraint above; explicit factual lookup is unchanged.
                        operator=" AND " if (require_all and not automatic_style) or (identifiers and search_terms is None) else " OR "
                        expression=operator.join(
                            ('"'+part[:-1].replace('"','')+'"*') if part.endswith("*")
                            else ('"'+part.replace('"','')+'"')
                            for part in active_terms)
                        hits=db.execute(f"SELECT c.chunk_id,c.title,c.summary,c.confidence FROM {table} f JOIN chunks c ON c.chunk_id=f.chunk_id WHERE {table} MATCH ? ORDER BY bm25({table}) LIMIT 6",(expression,)).fetchall()
                        if contextual:
                            hits = contextualize_hits(db, hits)
                    return hits
                except sqlite3.Error:
                    check_corpus_read_stop()
                    return []
            l2_candidates=[r for r in rows if r["tier"]=="L2" and r["fts_path"]]
            selected=l2_candidates[0] if l2_candidates else None; hits=[]; supplemental=[]
            for candidate in l2_candidates:
                candidate_hits=query_fts(candidate)
                if candidate_hits:
                    selected=candidate; hits=candidate_hits; break
            if not hits and selected is not None:
                try:
                    with closing(sqlite3.connect(self._runtime_fts_uri(selected),uri=True)) as db:
                        db.row_factory=sqlite3.Row
                        db.set_progress_handler(corpus_read_stopping, 1000)
                        hits=db.execute(
                            "SELECT chunk_id,title,summary,confidence FROM chunks "
                            "ORDER BY confidence DESC,chunk_id LIMIT 4").fetchall()
                except sqlite3.Error:
                    check_corpus_read_stop()
                    hits=[]
            colloquial_quote=(any(word in query for word in ("咋说","怎么说","咋讲","怎么讲"))
                              and any(word in query for word in ("之前","以前","群里","有人","谁","那句","这句","那个","来着")))
            needs_l3=(not automatic_style and (bool(b.get("corpus_instance_needed"))
                      or any(word in query for word in ("实例","例子","原话","具体说法"))
                      or colloquial_quote))
            if needs_l3:
                phrase_query=re.sub(r"(?:群里|之前|以前|有没有|有人|谁|说过|提过|咋说(?:的)?|怎么说(?:的)?|咋讲(?:的)?|怎么讲(?:的)?|那句|这句|原话|具体说法|具体例子|实例|例子|啥样|是什么|那个|哪句|那话|吗|呢|来着)","",query)
                exact_phrases=[part for part in re.findall(r"[\u3400-\u9fff]{4,}",phrase_query)]
                l3_terms=[]
                for part in re.findall(r"[\u3400-\u9fff]{2,}",phrase_query):
                    if len(part)>=4: l3_terms.extend(part[i:i+2]+"*" for i in range(len(part)-1))
                    else: l3_terms.append(part+("*" if len(part)<4 else ""))
                l3_terms=list(dict.fromkeys(l3_terms))[:12]
                for l3 in (r for r in rows if r["tier"]=="L3" and r["fts_path"]):
                    l3_hits=query_fts(l3,exact_phrases,l3_terms or None,phrase_query)
                    if l3_hits:
                        selected=l3; hits=l3_hits; break
            elif query:
                # L2 supplies the stable aggregate voice.  A small, relevant
                # L3 sample supplies natural phrasing for ordinary social
                # turns as soft evidence; it is never a factual memory or a
                # template that must be copied.
                for l3 in (r for r in rows if r["tier"]=="L3" and r["fts_path"]):
                    l3_hits=query_fts(l3,require_all=True)
                    if automatic_style:
                        # Keep complete source windows and a small bounded
                        # expression supplement; never truncate a source into
                        # a misleading complete-looking utterance.
                        style_hits=[]; style_size=0
                        for hit in l3_hits:
                            characters=len(str(hit["title"] or ""))+len(str(hit["summary"] or ""))
                            if len(style_hits) >= 2 or style_size+characters > 7000:
                                continue
                            style_hits.append(hit); style_size+=characters
                    else:
                        style_hits=l3_hits[:6 if any(item.get("context_window") for item in l3_hits
                                                   if isinstance(item,dict)) else 2]
                    if style_hits:
                        if hits:
                            supplemental=[(l3,item) for item in style_hits]
                        else:
                            selected, hits = l3, style_hits
                        break
            for hit in hits:
                contexts.append(str(hit["title"] or "")+"\n"+str(hit["summary"] or "")); citations.append({"corpus_id":selected["corpus_id"],"version":selected["version"],"tier":selected["tier"],"chunk_id":hit["chunk_id"],"confidence":hit["confidence"]})
            for source,hit in supplemental:
                contexts.append(str(hit["title"] or "")+"\n"+str(hit["summary"] or "")); citations.append({"corpus_id":source["corpus_id"],"version":source["version"],"tier":source["tier"],"chunk_id":hit["chunk_id"],"confidence":hit["confidence"]})
            if not contexts: degraded=True
        latency=int((time.monotonic()-started)*1000); result={**base,"corpus_id":selected["corpus_id"] if citations else base.get("corpus_id"),"version":selected["version"] if citations else base.get("version"),"source_tier":citations[0]["tier"] if citations else None,"selected_source_tiers":list(dict.fromkeys(item["tier"] for item in citations)),"citations":citations,"context":contexts,"latency_ms":latency,"degraded":degraded,"selection_reason":selection_reason}
        if expression_only:
            result.update(usage_role='expression_reference_only',is_conversation_memory=False)
        check_corpus_read_stop()
        if handle_id:
            with self.store._write_lock, self.store.connect() as cx:
                cx.execute("INSERT INTO corpus_selection_events_v2 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(new_id("corpus-selection"),handle_id,p.owner_scope,archive_id,str(group_id) if group_id else None,b.get("persona_id"),mode,result.get("corpus_id"),result.get("version"),citations[0]["tier"] if citations else None,json.dumps(citations,ensure_ascii=False),latency,int(degraded),utc_now())); cx.commit()
        return result
