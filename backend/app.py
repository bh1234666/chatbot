from __future__ import annotations

import asyncio
import base64
import contextlib
from contextvars import ContextVar
from datetime import datetime, timezone
from email import policy as email_policy
from email.parser import BytesParser
import hashlib
from http.cookies import SimpleCookie
import json
import os
import re
import socket
import secrets
import sys
import uuid
import logging
from pathlib import Path
from typing import Any

from fastapi import Cookie, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException
from migrations import MIGRATIONS

from .domain import DomainFault, ModelAdapter, Principal, Runtime, Store, future, scope_contains, utc_now
from .control import ControlServices
from .execution import ToolDispatcher
from .environment_composition import LiveEnvironmentComposition
from .local_agent import LocalAgentApplicationPort
from .persona import PersonaApplicationPort, redact_public
from .prompting import PromptApplicationPort
from .helper_management import HelperApplicationPort
from .interrupt_runtime import DurableInterruptService
from .output_validation import OutputValidationPort, REQUIRED_FACT_FIELDS
from .qq_admin import QQAdminService
from .readiness import qq_identity_ready
from .recipient_grants import RecipientGrantService
from .persona_social_state import PersonaSocialStateService
from .persona_social_writer import PersonaSocialStateWriter
from .standard import StandardServices
from .memory_retrieval import MemoryRetrievalBridge
from .retrieval_tool import RetrievalToolBridge
from .corpus_registry import CorpusRegistry
from .image_preprocessing import ImagePreprocessingAdapter
from .persona_experience import PersonaExperienceAdapter
from .rotating_behavior_advisor import RotatingBehaviorAdvisor
from .surfaces import StandardSurfaces
from src.application.shared.composition import (ApplicationServices,
    V5ApplicationServices, build_application_runtime, composition_readiness)
from src.application.shared.v5_facade import V5ApplicationFacade, V5ExportBinding
from src.application.shared.component_registry import (ALLOWED_DEPENDENCIES, AuthorityIdentity,
    PortObservation)
from src.application.shared.dependency_runtime import (DependencyRoute,
    build_dependency_runtime, rag_http_dependency_route, rag_runtime_dependency_routes)
from src.application.shared.qq_delivery import QQDeliveryApplication, QQDeliveryError
from src.application.shared.qq_worker import (SupervisedOneBotProvider,
    SupervisedQQProviderWorker, qq_provider_authorized)
from src.application.shared.rag_maintenance_dependencies import build_rag_maintenance_dependencies
from src.application.shared.rag_security import build_rag_security_service
from src.application.shared.rag_transaction import RAGContractError
from src.domain.security import PermissionDenied as RAGPermissionDenied
from src.application.shared.retrieval_hub import RetrievalHub
from src.adapters.http.closed_route_registry import (load_closed_http_contract_registry,
    verify_closed_public_routes)
from src.adapters.http.contract_middleware import ClosedContractMiddleware
from src.adapters.http.contract_response import ClosedHandlerResponseFactory
from src.adapters.http.rag_maintenance import RAGRuntimeHTTPFacade
from src.adapters.http.v5_callback_auth import V5CallbackAuthenticator
from src.adapters.http.v5_routes import register_v5_routes
from src.adapters.sqlite.rag_maintenance import (SQLiteRAGReadyQueryExecutionAdapter,
    build_rag_schema3_capability_probe)
from src.adapters.sqlite.rag_runtime_ports import build_rag_runtime_ports
from src.adapters.sqlite.rag_transaction import (build_api256_adapter,
    build_api258_citation_adapter, SQLiteTrustedOriginAdapter)
from src.adapters.sqlite.v5_runtime import (
    ControlResourceLease, SQLiteArtifactContent, SQLiteArtifactPolicy,SQLiteArtifactInspectionBudget,
    SQLiteArtifactResolver, SQLiteGoalSpecResolver, SQLiteRuntimeSupport,
    SQLitePatrolClaims, ModelPatrolDecision, build_v5_sqlite_router,
)
from src.domain.shared.contracts import CONTRACT_VERSION, SharedContractError
from src.domain.retrieval import RetrievalError


ROOT = Path(os.environ.get("AFV2_ROOT", Path(__file__).resolve().parents[1])).resolve()
DOMAIN_SOURCE = (ROOT / "backend" / "domain.py").resolve()
RUNTIME_SOURCE_IDENTITY = {
    "module": "backend.domain",
    "path": str(DOMAIN_SOURCE),
    "sha256": hashlib.sha256(DOMAIN_SOURCE.read_bytes()).hexdigest().upper(),
}
DATA_DIR = Path(os.environ.get("AFV2_DATA_DIR", ROOT / "data")).resolve()
CONFIG_PATH = Path(os.environ.get("AFV2_CONFIG", DATA_DIR / "config.json")).resolve()
CONFIG = json.loads(CONFIG_PATH.read_text("utf-8"))
_agent_runtime_config = CONFIG.get("agent_runtime", {})
if not isinstance(_agent_runtime_config, dict):
    raise ValueError("agent_runtime must be an object")
EXECUTION_OWNER = _agent_runtime_config.get("execution_owner", "native")
if EXECUTION_OWNER != "native":
    raise ValueError("agent_runtime.execution_owner must be native; migrate legacy configuration to native")

# The local initializer installs the shared base dependency set into a
# fingerprinted, deployment-owned target.  Keep bundled packages authoritative
# and append only the verified initialized target so optional document/media
# adapters can import dependencies absent from the compact embedded runtime.
_local_state_path = DATA_DIR / "local-initialization-state.json"
if _local_state_path.is_file():
    try:
        _local_state = json.loads(_local_state_path.read_text("utf-8"))
        _base_path = Path(str((_local_state.get("base") or {}).get("path") or "")).resolve()
        _site_packages = (_base_path / "site-packages").resolve()
        _base_root = (DATA_DIR / "python-environments" / "base").resolve()
        if (_local_state.get("status") == "READY"
                and (_local_state.get("base") or {}).get("ready") is True
                and _site_packages.is_dir()
                and _site_packages.is_relative_to(_base_root)):
            sys.path.append(str(_site_packages))
    except (OSError, ValueError, TypeError):
        pass
PERSONA_PATH = ROOT / "personas.json"
INSTANCE_NONCE = os.environ.get("AFV2_INSTANCE_NONCE", uuid.uuid4().hex)
DEPLOYMENT_ID = str(CONFIG.get("deployment_id", "local-standard"))
COOKIE_NAME = "afv2_" + hashlib.sha256(
    f"{DEPLOYMENT_ID}|{os.environ.get('AFV2_HOST', '127.0.0.1')}|{os.environ.get('AFV2_PORT', '')}".encode()
).hexdigest()[:16]


def observe_optional_cache(configuration: dict[str, Any]) -> dict[str, Any]:
    cache = configuration.get("cache") or {}
    if cache.get("mode") != "redis":
        return {"state": "disabled", "critical": False, "fallback": "process_memory+sqlite"}
    try:
        parsed = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(str(cache.get("url", "")))
        with socket.create_connection((parsed.hostname or "127.0.0.1", parsed.port or 6379), timeout=.5) as connection:
            connection.sendall(b"*1\r\n$4\r\nPING\r\n")
            response = connection.recv(64)
        ready = response.startswith(b"+PONG")
        return {"state": "ready" if ready else "degraded", "critical": False,
                "protocol_observed": ready, "fallback": "process_memory+sqlite"}
    except OSError as exc:
        return {"state": "degraded", "critical": False, "reason": type(exc).__name__,
                "fallback": "process_memory+sqlite", "authoritative_store": "sqlite"}


CACHE_OBSERVATION = observe_optional_cache(CONFIG)
store = Store(DATA_DIR, DEPLOYMENT_ID, INSTANCE_NONCE)
with store.connect() as _closed_replay_connection:
    _closed_replay_connection.execute("""
        CREATE TABLE IF NOT EXISTS closed_http_mutation_replays(
          owner_scope TEXT NOT NULL,route_key TEXT NOT NULL,request_id TEXT NOT NULL,
          request_hash TEXT NOT NULL,status TEXT NOT NULL,response_json TEXT,created_at TEXT NOT NULL,
          PRIMARY KEY(owner_scope,route_key,request_id))
    """)
    _closed_replay_connection.commit()
model = ModelAdapter(CONFIG)
MODEL_OBSERVATION: dict[str, Any] = {
    "ready": False, "state": "pending" if model.configured else "disabled",
    "observed_at": utc_now(), "reason": "probe_pending" if model.configured else "model_not_configured",
    "probe_status": "PENDING" if model.configured else "DISABLED", "attempt": 0,
}
MODEL_PROBE_GENERATION = 0
MODEL_PROBE_TASK: asyncio.Task | None = None
V5_BACKGROUND_TASK: asyncio.Task | None = None
V5_SCHEDULER_TASKS: dict[str, asyncio.Task] = {}
BACKGROUND_TASKS_BY_LOOP: dict[int, tuple[asyncio.Task | None, asyncio.Task | None]] = {}
V5_SCHEDULER_OBSERVATION: dict[str, Any] = {
    "state": "pending", "ticks": 0, "last_error": None,
    "artifact_owner_scopes": 0, "interaction": None}
MODEL_PROBE_WAKE = asyncio.Event()
control = ControlServices(store, qq_observation_only=CONFIG.get("qq_observation_only") is True)
from .launch_provider_identity import launch_identity_fields
_launch_model = CONFIG.get("model") if isinstance(CONFIG.get("model"), dict) else {}
if model.configured:
    _launch_identity = launch_identity_fields(_launch_model, ROOT, DATA_DIR)
    model.bind_transport_identity({
        "endpoint_id": "endpoint:launch-config:" + hashlib.sha256(json.dumps(
            _launch_identity, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()[:24],
        "endpoint_version": 0, "configuration_revision": 0,
        "endpoint_kind": "model", "launch_mode": "external",
        "provider_classification": (_launch_model.get("provider_classification")
            if _launch_model.get("provider_classification") in {
                "REAL_PROVIDER", "LOOPBACK_MOCK_PROVIDER", "DISABLED"}
            else "UNCLASSIFIED_EXTERNAL"),
        "requested_model": str(_launch_model.get("model") or "unavailable"),
    })
image_preprocessor = ImagePreprocessingAdapter(control, CONFIG)
from urllib.parse import urlsplit
if ((CONFIG.get('image_understanding') or {}).get('vision_follow_model_proxy') is True
        and urlsplit(str(model.config.get('base_url') or '')).hostname in {'127.0.0.1', 'localhost', '::1'}):
    model.bind_balance_store(store)
    model.balance_guard.bind_launch_proxy([model.config, image_preprocessor.config], DEPLOYMENT_ID)
persona_experience = PersonaExperienceAdapter()
speech_transcriber_config = (CONFIG.get("background_media_understanding") or {}).get("speech_transcription") or {}
from .local_speech_transcriber import ExternalASR
speech_transcriber = (ExternalASR(store, control, speech_transcriber_config)
                      if speech_transcriber_config.get("enabled") is True else None)
QQ_DEFAULTS = CONFIG.get("qq_defaults") if isinstance(CONFIG.get("qq_defaults"), dict) else None
from .qq_reply_policy import bind_reply_defaults
bind_reply_defaults(store, QQ_DEFAULTS)
if QQ_DEFAULTS and QQ_DEFAULTS.get("enabled") is True:
    with store.connect() as seed_connection:
        qq_exists = seed_connection.execute("SELECT 1 FROM endpoints WHERE kind='qq' LIMIT 1").fetchone()
    if not qq_exists:
        seed_principal = Principal("config-seed", "system:config", "operator",
                                   f"deployment/{DEPLOYMENT_ID}", ("system.operator",), "", future(60))
        seeded = control.create_endpoint(seed_principal, {
            "kind": "qq", "address": str(QQ_DEFAULTS.get("address") or "http://127.0.0.1:5700"),
            "launch_mode": str(QQ_DEFAULTS.get("launch_mode") or "external"),
            "configuration": {
                "ingress_mode": str(QQ_DEFAULTS.get("ingress_mode") or "callback"),
                "websocket_url": QQ_DEFAULTS.get("websocket_url"),
                "bot_identity": QQ_DEFAULTS.get("bot_identity"),
                "login_ui_url": QQ_DEFAULTS.get("login_ui_url"),
                "callback_secret_purpose": QQ_DEFAULTS.get("callback_secret_purpose"),
                "outbound_secret_purpose": QQ_DEFAULTS.get("outbound_secret_purpose"),
                "max_text_part_length": int(QQ_DEFAULTS.get("max_text_part_length", 1500)),
                "request_timeout_seconds": int(QQ_DEFAULTS.get("request_timeout_seconds", 10)),
                "voice_request_timeout_seconds": int(QQ_DEFAULTS.get("voice_request_timeout_seconds", 60)),
                "outbound_enabled": (QQ_DEFAULTS.get("outbound_enabled") is True
                                     and not control.qq_observation_only),
                "default_persona_id": "default-qq-assistant-v1",
            }})
        seeded = control.mutate_endpoint(seed_principal, seeded["id"],
                                         {"expected_version": seeded["version"]}, "validate")
        control.mutate_endpoint(seed_principal, seeded["id"],
                                {"expected_version": seeded["version"]}, "publish")
from .qq_observation_mode import apply_before_ingress
apply_before_ingress(control)
published_model = control.published_endpoint("model")
if published_model:
    # A deployment entry generated from the launch-time environment is the
    # authoritative main-dialogue provider.  A stale persisted Endpoint may
    # fill an absent deployment model, but cannot silently disable it.
    use_published_main = not model.configured
    if use_published_main:
        model.reconfigure(published_model)
    published_configuration = (published_model.get("data") or {}).get("configuration") or {}
    if use_published_main or (image_preprocessor.config["provider_pool"] != "main"
            and any(key in published_configuration for key in (
                "strategy", "vision_provider_pool", "vision_base_url", "vision_model"))):
        image_preprocessor.reconfigure(published_model, model.config)

def trusted_origin_domain_resolver(*, principal: Principal, operation_id: str,
                                   execution_id: str, tool_id: str) -> str:
    """Resolve only the exact active owner-scoped authoritative tool-log domain."""
    with store._write_lock, store.connect() as tx:
        tx.execute("BEGIN IMMEDIATE")
        now = utc_now()
        tx.execute("INSERT OR IGNORE INTO retrieval_domains VALUES(?,?,?,?,?,?,?,?)",
                   (store.deployment_id, principal.owner_scope, "tool_log", 1,
                    "active", json.dumps({"tool_origin_write": True}), now, now))
        rows=tx.execute("SELECT domain_id,policy_json FROM retrieval_domains WHERE deployment_id=? "
            "AND owner_scope=? AND domain_id='tool_log' AND status='active' ORDER BY domain_id",
            (store.deployment_id,principal.owner_scope)).fetchall()
        tx.commit()
    if len(rows)!=1:
        raise DomainFault(409,"TRUSTED_ORIGIN_DOMAIN_UNAVAILABLE","dependency",
                          "Exact active tool-log domain authority is unavailable")
    policy=json.loads(rows[0]["policy_json"])
    if type(policy) is not dict or policy.get("tool_origin_write",True) is not True:
        raise DomainFault(403,"TRUSTED_ORIGIN_DOMAIN_DENIED","authorization",
                          "Tool-log domain policy denies origin production")
    return str(rows[0]["domain_id"])

dispatcher = ToolDispatcher(store, control,
    trusted_origin_domain_resolver=trusted_origin_domain_resolver,
    public_network=CONFIG.get("public_network"), image_preprocessor=image_preprocessor)

from .generic_invocation_owner import NativeCalculatorInvocations
dispatcher.generic_invocations = NativeCalculatorInvocations(dispatcher)
dispatcher.generic_invocations.initialize()

def image_ocr_transport(*, principal: Principal, source_ref: str, content: bytes,
                        media_type: str, timeout_seconds: float) -> dict[str, Any]:
    """Adapt the existing OCR capability without merging its facts with vision."""
    if image_preprocessor.config.get("provider_pool") == "main":
        if not (principal.is_operator or "media.ocr" in principal.capabilities):
            raise DomainFault(403, "FORBIDDEN", "authorization", "OCR permission required")
        return image_preprocessor.transcribe(content, media_type, timeout_seconds)
    result = dispatcher.external.execute(principal, "media.ocr", {
        "source_artifact": source_ref, "tier": "balanced", "layout": True,
        "idempotency_key": "image-understanding:" + hashlib.sha256(content).hexdigest(),
    })
    payload = result.get("content") or {}
    text_ref = payload.get("text_artifact")
    if result.get("status") != "ok" or not isinstance(text_ref, str):
        return {"text": None, "confidence": None, "source_model": None,
                "degraded_reason": str(payload.get("reason") or result.get("status") or "ocr_unavailable")}
    _, text_content = control.read_artifact(principal, text_ref.split(":", 1)[1])
    return {"text": text_content.decode("utf-8", errors="replace"),
            "confidence": payload.get("quality"), "source_model": "configured-ocr-endpoint"}

from .specialist_only_profile import forbidden_tool
if not forbidden_tool("media.ocr"):
    image_preprocessor.bind_ocr(image_ocr_transport)
environment = LiveEnvironmentComposition(
    store, control, dispatcher, deployment_root=DATA_DIR / "python-environments",
    requirements_path=ROOT / "requirements.txt",
    runtime_python=str(Path(CONFIG.get("runtime_python") or sys.executable)),
    installer_python=str(Path(CONFIG.get("installer_python") or os.environ.get("AFV2_INSTALLER_PYTHON") or sys.executable)),
    wheelhouse=CONFIG.get("python_wheelhouse"), trusted_index_url=CONFIG.get("python_trusted_index_url"))
dispatcher.environment = environment
standard = StandardServices(store, artifact_recovery_control=control, defer_worker=True)
personas = PersonaApplicationPort(store, DEPLOYMENT_ID, PERSONA_PATH)
corpus_configuration = CONFIG.get("persona_corpora") if isinstance(CONFIG.get("persona_corpora"), dict) else {}
corpora = CorpusRegistry(store, corpus_configuration.get("allowed_roots") or None)
store.corpus_registry = corpora
prompts = PromptApplicationPort(store)
helpers = dispatcher.helpers
interrupts = DurableInterruptService(store)
outputs = OutputValidationPort(store)
rag_runtime_ports = build_rag_runtime_ports(store)
from backend.semantic_embedding import LocalModelEmbeddingBridge
semantic_embedding = LocalModelEmbeddingBridge(control)
semantic_embedding.probe()
api256_adapter = build_api256_adapter(store, ready_query=SQLiteRAGReadyQueryExecutionAdapter(embedding=semantic_embedding))
api258_citation_adapter = build_api258_citation_adapter(store)
rag_maintenance_dependencies = build_rag_maintenance_dependencies(
    store, authorization=rag_runtime_ports["security"], embedding=semantic_embedding)
from dataclasses import replace as _replace_rag_dependencies
from backend.context_archive_parser import ContextArchiveParser
rag_maintenance_dependencies = _replace_rag_dependencies(rag_maintenance_dependencies,
    parser=ContextArchiveParser(store, rag_maintenance_dependencies.parser))
trusted_origin = SQLiteTrustedOriginAdapter(store)
retrieval = RetrievalHub(store, api256_adapter=api256_adapter,
    trusted_origin=trusted_origin,
    maintenance_service=rag_maintenance_dependencies.build_service())
dispatcher.retrieval_bridge = RetrievalToolBridge(store, retrieval, api256_adapter)
standard.memory_retrieval = MemoryRetrievalBridge(
    store, control, retrieval, api256_adapter)
dispatcher.memory_service = standard
from backend.context_history_rag import ContextHistoryRAGBridge
store.context_history_rag = ContextHistoryRAGBridge(store, control, retrieval, api256_adapter)
store.context_history_rag.start()
standard.corpus_registry = corpora

def runtime_account_memory(principal: Principal, body: dict[str, Any]) -> list[dict[str, Any]]:
    account_id = body.get("local_account_id")
    query = str(body.get("message") or "").strip()
    if not isinstance(account_id, str) or not account_id or not query:
        return []
    try:
        candidates = standard.memory_retrieval.search(principal, query, 50)
    except DomainFault:
        return []
    if not candidates:
        return []
    placeholders = ",".join("?" for _ in candidates)
    with store.connect() as connection:
        allowed = {row[0] for row in connection.execute(
            "SELECT memory_id FROM local_account_memories WHERE identity_id=? AND owner_scope=? "
            f"AND memory_id IN ({placeholders})", (account_id, principal.owner_scope, *candidates)).fetchall()}
    return [{"memory_id": memory_id, "kind": memory["data"]["kind"],
             "payload": memory["data"]["payload"]}
            for memory_id in candidates if memory_id in allowed
            for memory in [standard.memory_get(principal, memory_id)]][:8]


def selected_account_memory_ids(principal: Principal) -> set[str] | None:
    """Bound local-operator memory views to the selected workspace account.

    Non-operator principals use the generic owner-scoped memory API and have no
    local workspace identity to select.
    """
    if not principal.is_operator:
        return None
    account_id = local_port.selected_account_id(principal)
    with store.connect() as connection:
        return {str(row[0]) for row in connection.execute(
            "SELECT memory_id FROM local_account_memories WHERE identity_id=? AND owner_scope=?",
            (account_id, principal.owner_scope)).fetchall()}


def assert_selected_account_memory(principal: Principal, memory_id: str) -> None:
    allowed = selected_account_memory_ids(principal)
    if allowed is not None and memory_id not in allowed:
        raise DomainFault(404, "MEMORY_NOT_FOUND", "not_found",
                          "Memory is outside the selected account")
dispatcher.trusted_origin_indexer = retrieval.maintain_tool_log
rag_http_runtime = RAGRuntimeHTTPFacade(
    retrieval_adapter=retrieval,
    query_adapter=api256_adapter,
    citation_adapter=api258_citation_adapter,
    maintenance=rag_maintenance_dependencies,
)
rag_security = build_rag_security_service(store)
qq_delivery = QQDeliveryApplication(store, control)
qq_worker = SupervisedQQProviderWorker(store, control)
surfaces = StandardSurfaces(store, control, dispatcher, corpus_registry=corpora)
surfaces.bind_behavior_advisor(RotatingBehaviorAdvisor(
    CONFIG.get("rotating_behavior_advisor") or {}))
surfaces.bind_image_preprocessor(image_preprocessor,
                                 CONFIG.get("background_media_understanding") or {},
                                 speech_transcriber=speech_transcriber)
surfaces.bind_persona_experience(persona_experience)
qq_admin = QQAdminService(store, surfaces, personas,
                          local_login=CONFIG.get("qq_local_login") or {},
                          instance_nonce=INSTANCE_NONCE)
from .balance_awareness import BalanceAwareness
store.balance_awareness = BalanceAwareness(store, CONFIG, config_path=CONFIG_PATH,
                                         model_configuration=lambda: model.config)
recipient_grants = RecipientGrantService(store, control)
persona_social_state = PersonaSocialStateService(store)
surfaces.bind_persona_social_state(persona_social_state)


def runtime_provider_identity(_principal: Principal) -> dict[str, Any]:
    endpoint = control.published_endpoint("model")
    if not endpoint or CONFIG.get("model_pool"):
        launch = CONFIG.get("model") if isinstance(CONFIG.get("model"), dict) else {}
        if not model.configured:
            raise DomainFault(503, "PROVIDER_PROVENANCE_UNAVAILABLE", "dependency",
                              "No model Provider identity is available", retryable=True)
        launch_identity = launch_identity_fields(launch, ROOT, DATA_DIR)
        return {
            "endpoint_id": "endpoint:launch-config:" + hashlib.sha256(json.dumps(
                launch_identity, ensure_ascii=False, sort_keys=True,
                separators=(",", ":")).encode()).hexdigest()[:24],
            "endpoint_version": 0, "configuration_revision": 0,
            "endpoint_kind": "model", "launch_mode": "external",
            "provider_classification": (launch.get("provider_classification")
                if launch.get("provider_classification") in {
                    "REAL_PROVIDER", "LOOPBACK_MOCK_PROVIDER", "DISABLED"}
                else "UNCLASSIFIED_EXTERNAL"),
            "requested_model": str(launch.get("model") or "unavailable"),
        }
    data = endpoint.get("data") or {}
    configuration = data.get("configuration") or {}
    activation = data.get("activation") or {}
    classification = configuration.get("provider_classification")
    if classification not in {"REAL_PROVIDER", "LOOPBACK_MOCK_PROVIDER", "DISABLED"}:
        classification = "UNCLASSIFIED_EXTERNAL"
    requested_model = configuration.get("model") or configuration.get("model_id")
    if not isinstance(requested_model, str) or not requested_model:
        requested_model = str(model.public_identity().get("model_id") or "unavailable")
    return {
        "endpoint_id": str(endpoint["id"]), "endpoint_version": int(endpoint["version"]),
        "configuration_revision": max(0, int(activation.get("revision") or 0)),
        "endpoint_kind": "model", "launch_mode": str(data.get("launch_mode") or "external"),
        "provider_classification": classification, "requested_model": requested_model,
    }


runtime = Runtime(store, model, dispatcher, persona_resolver=personas, prompt_port=prompts,
                  interrupt_service=interrupts, memory_resolver=runtime_account_memory,
                  corpus_registry=corpora, image_preprocessor=image_preprocessor,
                  persona_experience_adapter=persona_experience,
                  provider_identity_resolver=runtime_provider_identity)
from backend.generic_process_adapter import GenericProcessAdapter
from backend.generic_helper_adapter import GenericHelperAdapter
runtime.generic_process = GenericProcessAdapter(store, dispatcher, runtime)
runtime.generic_helpers = GenericHelperAdapter(store, dispatcher.helpers, runtime)
runtime.max_parallel_tools = max(1, min(
    int((CONFIG.get("agent_runtime") or {}).get("max_parallel_tools", 1)), 8))
_configured_effort = (CONFIG.get("model") or {}).get("reasoning_effort")
if isinstance(_configured_effort, dict):
    runtime.reasoning_effort = {
        **runtime.reasoning_effort,
        **{key: (value if value in {"low", "high", "max", "disabled"} else None)
           for key, value in _configured_effort.items() if key in {"qq", "web-local-agent"}}}
persona_social_writer = PersonaSocialStateWriter(
    store, model, persona_social_state, CONFIG.get("persona_social_state_writer") or {},
    completion=runtime.advisory_complete)
surfaces.bind_persona_social_writer(persona_social_writer)


def v5_service_principal(owner_scope: str, actor: str) -> Principal:
    return Principal(f"service:{actor}", actor, "service", owner_scope,
                     ("system.operator", "artifact.read", "artifact.derive"), "", future(5))


def v5_helper_runner(assignment: Any, principal: Principal) -> dict[str, Any]:
    """Bound local helper handoff; the runtime adapter commits its evidence durably."""
    return {"facts": ({"helper_id": assignment.helper_id,
                       "node_id": assignment.node_id,
                       "principal_id": principal.principal_id},),
            "artifact_refs": (), "limitations": ()}


v5_artifact_content = SQLiteArtifactContent(
    store.db_path, control.blob_root, v5_service_principal, control)
v5_sqlite_router = build_v5_sqlite_router(
    store.db_path, deployment_id=DEPLOYMENT_ID,
    model_ocr=image_preprocessor if image_preprocessor.config.get("provider_pool") == "main" else None,
    artifact_content=v5_artifact_content,
    artifact_policy=SQLiteArtifactPolicy(store.db_path),
    artifact_resources=ControlResourceLease(control, v5_service_principal),
    inspection_budgets=SQLiteArtifactInspectionBudget(store.db_path),
    artifact_resolver=SQLiteArtifactResolver(store.db_path),
    goal_resolver=SQLiteGoalSpecResolver(store.db_path, DEPLOYMENT_ID),
    runtime_support_factory=lambda owner_scope: SQLiteRuntimeSupport(
        store.db_path, DEPLOYMENT_ID, owner_scope),
    patrol_claim_factory=lambda owner_scope: SQLitePatrolClaims(
        store.db_path, DEPLOYMENT_ID, owner_scope),
    patrol_decisions=ModelPatrolDecision(store.db_path, model),
    model=model, dispatcher=dispatcher, control=control,
    output_validation=outputs, principal_resolver=v5_service_principal,
    helper_runner=v5_helper_runner,
)
standard.bind_artifact_content(v5_sqlite_router, control)
v5_default_bundle = v5_sqlite_router.for_scope(f"deployment/{DEPLOYMENT_ID}")
v5_facade = V5ApplicationFacade(V5ExportBinding(
    runtime=v5_default_bundle.runtime_handlers,
    runtime_start=v5_default_bundle.production_runtime.handlers,
    artifacts=v5_default_bundle.artifact_handlers,
    interaction=v5_default_bundle.interaction_handlers,
    persistence=v5_sqlite_router,
))


def downgrade_model_after_terminal_failure(handle_id: str) -> None:
    """Record a task failure without disabling unrelated model requests."""
    with store.connect() as connection:
        row = connection.execute(
            "SELECT kind,status,error_json FROM operations WHERE handle_id=?", (handle_id,)
        ).fetchone()
    if not row or row["kind"] not in {"agent", "chat", "local-agent", "qq.inbound", "qq-inbound"}:
        return
    error = json.loads(row["error_json"]) if row["error_json"] else {}
    code = str(error.get("code") or "")
    if row["status"] not in {"waiting", "partial", "failed"} or code not in {
            "MODEL_HTTP_ERROR", "MODEL_PROTOCOL_ERROR", "MODEL_EMPTY_RESPONSE", "MODEL_TIMEOUT"}:
        return
    # A task's context/protocol/timeout failure does not disprove readiness
    # of every other request. The original independent probe owns readiness.
    diagnostic = {"operation_id": handle_id, "error_code": code, "observed_at": utc_now()}
    MODEL_OBSERVATION["last_task_failure"] = diagnostic
    record_model_probe("model.task_failure_observed", diagnostic)


runtime.add_terminal_observer(downgrade_model_after_terminal_failure)
local_port = LocalAgentApplicationPort(store, dispatcher, runtime,
                                       allowed_roots=CONFIG.get("local_workspace_allowed_roots") or [])
def resume_bound_continuation(principal, handle_id, body, *, continuation_wake_receipt=None):
    store.operation(principal, handle_id)  # Original visibility authorization.
    with store.connect() as connection:
        operation = connection.execute('SELECT kind FROM operations WHERE handle_id=? AND owner_scope=?',
            (handle_id, principal.owner_scope)).fetchone()
    if operation is not None and operation['kind'] == 'qq.inbound':
        from .input_control import OperationInputControlAdapter
        return OperationInputControlAdapter(store, runtime.interrupt_service, dispatcher).resume_execution(
            principal, handle_id, body, runtime, continuation_wake_receipt=continuation_wake_receipt)
    return local_port.continue_operation(principal, handle_id, body)

runtime.continuation_resume_port = resume_bound_continuation
surfaces.bind_local_agent(local_port)
# Bind persisted native owners before recovery, including future authenticated scopes.
v5_sqlite_router.bind_native_execution(runtime, local_port)
composition_authority = AuthorityIdentity(DEPLOYMENT_ID, f"deployment/{DEPLOYMENT_ID}")


rag_schema3_probe = build_rag_schema3_capability_probe(store)


_STORAGE_HEALTH_SNAPSHOT: ContextVar[dict[str, Any] | None] = ContextVar(
    "storage_health_snapshot", default=None)


def storage_health_observation() -> dict[str, Any]:
    """Reuse only this health call's write probe; dependency checks stay live."""
    snapshot = _STORAGE_HEALTH_SNAPSHOT.get()
    if snapshot is None:
        return store.storage_observation(wait_seconds=0.25)
    if "storage" not in snapshot:
        snapshot["storage"] = store.storage_observation(wait_seconds=0.25)
    return dict(snapshot["storage"])


def dependency_ready_probe(component_id: str) -> PortObservation:
    """Probe the live public capability used by a dependency route; never assume ready."""
    try:
        if component_id == "CMP-02":
            view = storage_health_observation()
            return PortObservation(view.get("ready") is True, "STORAGE_READY" if view.get("ready") is True else "STORAGE_NOT_READY")
        if component_id == "CMP-04":
            schemas = dispatcher.schemas()
            return PortObservation(type(schemas) is list and bool(schemas),
                                   "TOOL_CATALOG_READY" if schemas else "TOOL_CATALOG_EMPTY")
        if component_id in {"CMP-05", "CMP-08"}:
            view = control.policy()
            ready = type(view) is dict and type(view.get("version")) is int
            return PortObservation(ready, "CONTROL_POLICY_READY" if ready else "CONTROL_POLICY_NOT_READY")
        if component_id == "CMP-07":
            view = rag_http_runtime.readiness()
            ready = type(view) is dict and view.get("migration_ready") is True
            return PortObservation(ready, "RETRIEVAL_SCHEMA_READY" if ready else "RETRIEVAL_NOT_READY")
        if component_id == "CMP-10":
            return rag_schema3_probe()
        if component_id in {"CMP-09", "CMP-11"}:
            view = storage_health_observation()
            service = prompts if component_id == "CMP-09" else outputs
            method = "binding_get" if component_id == "CMP-09" else "get"
            ready = view.get("ready") is True and callable(getattr(service, method, None))
            return PortObservation(ready, f"{component_id}_READY" if ready else f"{component_id}_NOT_READY")
    except Exception as exc:
        return PortObservation(False, f"{component_id}_{type(exc).__name__.upper()}")
    return PortObservation(False, f"{component_id}_PROBE_UNAVAILABLE")


dependency_services = {
    "CMP-02": (store, ("operation",)),
    "CMP-04": (dispatcher, ("tool_get",)),
    "CMP-05": (control, ("get_endpoint",)),
    "CMP-07": (retrieval, ("source",)),
    "CMP-08": (control, ("policy",)),
    "CMP-09": (prompts, ("binding_get",)),
    "CMP-10": (rag_runtime_ports["security"], ("authorize_query",)),
    "CMP-11": (outputs, ("get",)),
}
dependency_routes = {
    edge: DependencyRoute(dependency_services[edge[1]][0], dependency_services[edge[1]][1],
                          f"{edge[1]}_DEPENDENCY_UNAVAILABLE",
                          lambda component_id=edge[1]: dependency_ready_probe(component_id))
    for edge in ALLOWED_DEPENDENCIES
}
dependency_routes.update(rag_runtime_dependency_routes(rag_runtime_ports, rag_schema3_probe))
dependency_routes[("CMP-01", "CMP-07")] = rag_http_dependency_route(
    rag_http_runtime, lambda: dependency_ready_probe("CMP-07"))
dependency_runtime = build_dependency_runtime(
    authority=composition_authority, routes=dependency_routes)
application_runtime = build_application_runtime(
    authority=composition_authority,
    services=ApplicationServices(dialogue=runtime, operation=store, helper=helpers,
        tool=(dispatcher, rag_runtime_ports["trusted_origin_commit"]), endpoint=control,
        deployment=control, retrieval=(rag_http_runtime,
            rag_runtime_ports["observability"]),
        resource=control, prompt_persona=prompts,
        security=(rag_security, rag_runtime_ports["security"]),
        storage_output=(outputs, rag_runtime_ports["storage"])),
    dependency_runtime=dependency_runtime,
    v5_services=V5ApplicationServices(
        agent_runtime=v5_default_bundle.runtime_handlers,
        capability_artifact=v5_default_bundle.artifact_handlers,
        interaction=v5_default_bundle.interaction_handlers,
        persistence=v5_sqlite_router, facade=v5_facade),
)
component_registry = application_runtime.registry
PERSONA_SOCIAL_WRITER_RECOVERY = persona_social_writer.recover()
surfaces.bind_runtime(runtime, recover=False)
v5_sqlite_router.bind_native_interaction(surfaces)
standard.bind_runtime(runtime)
standard.start_worker()
from .model_balance import settle_recorded_failures
BALANCE_RECOVERY_OBSERVATION = settle_recorded_failures(runtime)
from .startup_recovery import StartupRecoveryGate
STARTUP_RECOVERY = StartupRecoveryGate(runtime.recover, surfaces.recover_qq_inbox)
STARTUP_RECOVERY.tick()
RECOVERY_OBSERVATION = STARTUP_RECOVERY.runtime
QQ_RECOVERY_OBSERVATION = STARTUP_RECOVERY.qq

app = FastAPI(title="Agent Framework V2", docs_url=None, redoc_url=None, openapi_url=None)


def _install_asyncio_disconnect_filter() -> None:
    """Drop only benign Windows Proactor pipe disconnect callbacks.

    A client closing a local HTTP/pipe connection can arrive after the
    response has completed.  Python's Windows Proactor loop reports that
    close from ``_call_connection_lost`` through the loop exception handler.
    Keep the filter narrow so real transport and application failures still
    use the normal asyncio handler.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if getattr(loop, "_afv2_disconnect_filter_installed", False):
        return
    previous_handler = loop.get_exception_handler()
    logger = logging.getLogger(__name__)

    def handle_exception(current_loop: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        handle = str(context.get("handle") or "")
        if (
            isinstance(exc, ConnectionResetError)
            and "_ProactorBasePipeTransport._call_connection_lost" in handle
        ):
            logger.debug("suppressed closed client pipe during connection_lost: %s", exc)
            return
        if previous_handler is not None:
            previous_handler(current_loop, context)
        else:
            current_loop.default_exception_handler(context)

    loop.set_exception_handler(handle_exception)
    setattr(loop, "_afv2_disconnect_filter_installed", True)
closed_http_registry = load_closed_http_contract_registry()
closed_handler_responses = ClosedHandlerResponseFactory(closed_http_registry)
closed_contract_boundary = ClosedContractMiddleware(
    closed_http_registry,
    lambda request: current_principal(request.cookies.get("afv2_session")),
    closed_handler_responses,
)


def record_model_probe(event_type: str, payload: dict[str, Any], stop_event=None) -> None:
    """Persist only structural probe telemetry; prompts and credentials are excluded."""
    with store.write_admission(stop_event) as admitted:
        if not admitted:
            return
        with store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            store._append_event(connection, f"model-probe:{DEPLOYMENT_ID}", event_type, "system:model-probe",
                                {key: value for key, value in payload.items()
                                 if key in {"attempt", "generation", "state", "reason", "latency_ms", "probe_status"}})
            connection.commit()


async def _run_model_probe_io(function, *args, stop_event=None):
    # The probe owns its admitted blocking call until it actually exits.
    # Cancelling to_thread directly would detach a still-writing DB/provider worker.
    pending = asyncio.create_task(asyncio.to_thread(function, *args))
    canceled = False
    while True:
        try:
            result = await asyncio.shield(pending)
            break
        except asyncio.CancelledError:
            canceled = True
            if stop_event is not None:
                stop_event.set()
            if pending.done():
                result = pending.result()
                break
    if canceled:
        raise asyncio.CancelledError
    return result


async def model_probe_loop() -> None:
    import threading
    import time
    loop = asyncio.get_running_loop()
    if model.balance_guard is not None:
        model.balance_guard.wake_probe = lambda: loop.call_soon_threadsafe(MODEL_PROBE_WAKE.set)
    # This signal belongs to this existing probe task, never to a later loop.
    stop_event = threading.Event()
    attempt = 0
    retry_seconds = max(.2, float(os.environ.get("AFV2_MODEL_PROBE_RETRY_SECONDS", "5")))
    healthy_seconds = max(2.0, float(os.environ.get("AFV2_MODEL_PROBE_HEALTHY_SECONDS", "600")))
    while True:
        generation = MODEL_PROBE_GENERATION
        if not model.configured:
            MODEL_OBSERVATION.clear(); MODEL_OBSERVATION.update({
                "ready": False, "state": "disabled", "observed_at": utc_now(),
                "reason": "model_not_configured", "probe_status": "DISABLED", "attempt": attempt,
            })
            MODEL_PROBE_WAKE.clear(); await MODEL_PROBE_WAKE.wait(); continue
        attempt += 1
        previous_ready = MODEL_OBSERVATION.get("ready") is True
        started_at = utc_now()
        MODEL_OBSERVATION.update({
            "ready": previous_ready, "state": "probing" if previous_ready else "pending",
            "observed_at": started_at, "reason": "probe_pending", "probe_status": "PENDING",
            "attempt": attempt, "generation": generation,
        })
        await _run_model_probe_io(record_model_probe, "model.probe_started", MODEL_OBSERVATION.copy(),
                                 stop_event, stop_event=stop_event)
        if generation != MODEL_PROBE_GENERATION:
            continue
        # The probe only needs to prove the tool-calling contract; sending the
        # full published schema every minute was the single largest idle token
        # consumer of the deployment.
        probe_schemas = dispatcher.schemas()
        probe_schemas = ([schema for schema in probe_schemas
                          if schema.get("function", {}).get("name") == "python.calculate"]
                         or probe_schemas[:1])
        result = await _run_model_probe_io(model.probe, probe_schemas, stop_event=stop_event)
        if generation != MODEL_PROBE_GENERATION:
            continue
        MODEL_OBSERVATION.clear(); MODEL_OBSERVATION.update({
            **result, "probe_status": "READY" if result.get("ready") else
            "TIMEOUT" if result.get("reason") == "MODEL_TIMEOUT" else "ERROR",
            "attempt": attempt, "generation": generation, "started_at": started_at,
        })
        await _run_model_probe_io(record_model_probe,
                                 "model.probe_succeeded" if result.get("ready") else "model.probe_failed",
                                 MODEL_OBSERVATION.copy(), stop_event, stop_event=stop_event)
        MODEL_PROBE_WAKE.clear()
        balance_state = model.balance_guard.state(model.config) if model.balance_guard else {}
        if balance_state.get('blocked'):
            probe_delay = max(.2, balance_state['next_probe_at'] - time.time())
        else:
            probe_delay = healthy_seconds if result.get('ready') else retry_seconds
        try:
            await asyncio.wait_for(MODEL_PROBE_WAKE.wait(),
                                   timeout=probe_delay)
        except asyncio.TimeoutError:
            pass


def request_model_probe(reason: str = "configuration_changed") -> None:
    global MODEL_PROBE_GENERATION
    previous_attempt = int(MODEL_OBSERVATION.get("attempt", 0))
    MODEL_PROBE_GENERATION += 1
    MODEL_OBSERVATION.clear(); MODEL_OBSERVATION.update({
        "ready": False, "state": "pending", "observed_at": utc_now(), "reason": reason,
        "probe_status": "PENDING", "attempt": previous_attempt,
        "generation": MODEL_PROBE_GENERATION,
    })
    MODEL_PROBE_WAKE.set()


async def v5_background_scheduler_loop() -> None:
    """Drive the existing owners with at most one in-flight tick per owner."""
    import threading
    stop = threading.Event()
    tasks = V5_SCHEDULER_TASKS
    lanes = {name: {"state": "pending", "ticks": 0, "last_error": None,
                    "in_flight": False} for name in ("artifact", "interaction", "retrieval", "continuation", "public_projection", "archive_summary", "qq_delivery", "funding_updates")}
    archive_due = {}
    archive_ids = set()
    from .archive_summary_scheduler import (
        discovery as summary_discovery, drain as summary_drain, run_owned_summary_call)
    V5_SCHEDULER_OBSERVATION.update(lanes=lanes, workers_joined=False, undrained=[])

    def harvest(name, task):
        if name.startswith('archive-summary:'):
            archive_id = name.split(':', 1)[1]
            try:
                result = task.result()
            except Exception as exc:
                result = {'state': 'failed', 'pending': True, 'retry_after_seconds': 30,
                          'error': type(exc).__name__}
            retry = float(result.get('retry_after_seconds') or 0)
            if result.get('state') == 'collecting':
                retry = min(5., retry)
            elif result.get('state') in {'already_active', 'model_unavailable'}:
                retry = max(5., retry)
            archive_due[archive_id] = asyncio.get_running_loop().time() + max(.5, retry)
            V5_SCHEDULER_OBSERVATION['archive_summary_last_result'] = {
                'archive_id': archive_id, **result}
            return
        lane = lanes[name]
        lane["in_flight"] = False
        lane["ticks"] += 1
        try:
            result = task.result()
            if name == 'archive_summary':
                archive_ids.clear()
                archive_ids.update(result.get('archive_ids') or [])
            if name == "artifact":
                V5_SCHEDULER_OBSERVATION["artifact_owner_scopes"] = len(result)
            V5_SCHEDULER_OBSERVATION[name] = result
            failed = (name == "artifact" and any(item.get("failures") for item in result)) or (
                isinstance(result, dict) and (
                bool(result.get("failures")) or result.get("state") in {
                    "degraded", "blocked", "waiting_provider", "failed"}))
            lane.update(state="degraded" if failed else "ready",
                        last_error="owner_reported_failure" if failed else None)
        except Exception as exc:
            lane.update(state="degraded", last_error=type(exc).__name__)

    def run_tick(name):
        # A saturated executor may start later than the coordinating loop.
        # Read time in the actual owner call so its lease starts from that point.
        observed = datetime.now(timezone.utc)
        if stop.is_set():
            return () if name == "artifact" else {"state": "stopped"}
        if name == 'archive_summary':
            return summary_discovery(surfaces, stop)
        if name.startswith('archive-summary:'):
            return summary_drain(surfaces, name.split(':', 1)[1], stop)
        if name == "public_projection":
            public = store.refresh_public_sse_projection(stop_event=stop)
            conversation = store.refresh_conversation_projection(stop_event=stop)
            return {**public, 'conversation': conversation,
                    'state': 'degraded' if conversation.get('consistent') is False else public.get('state', 'ready')}
        if name == "artifact":
            return v5_sqlite_router.artifact_scheduler_tick(now=observed, stop_event=stop)
        if name == "interaction":
            return v5_sqlite_router.interaction_scheduler_tick(now=observed, stop_event=stop)
        if name == "continuation":
            startup = STARTUP_RECOVERY.tick()
            if not STARTUP_RECOVERY.ready:
                return {'state': 'blocked', 'dependency': 'supervisor_control_channel', 'startup': startup}
            return runtime.continuation_scheduler_tick(stop_event=stop)
        if name == 'qq_delivery':
            from .qq_runtime_delivery import recover_queued
            return recover_queued(surfaces, stop_event=stop)
        if name == 'funding_updates':
            from .funding_update_events import recover
            return recover(surfaces, stop_event=stop)
        return retrieval.consume_queued_rebuilds(limit=1, stop_event=stop)

    try:
        while True:
            for name in lanes:
                task = tasks.get(name)
                if task is not None and task.done():
                    harvest(name, task)
                    del tasks[name]
                if name not in tasks:
                    tasks[name] = asyncio.create_task(asyncio.to_thread(run_tick, name),
                                                      name="afv2-" + name + "-tick")
                    lanes[name]["in_flight"] = True
            # Each archive owns one active call and one coalesced durable window.
            # Each admitted call owns its executor so slow summaries cannot
            # occupy the shared foreground/health/lane pool. These wrappers
            # still join the same shutdown drain as the original lanes.
            for name, task in tuple(tasks.items()):
                if name.startswith('archive-summary:') and task.done():
                    harvest(name, task)
                    del tasks[name]
            for archive_id in tuple(archive_due):
                if archive_id not in archive_ids and 'archive-summary:' + archive_id not in tasks:
                    del archive_due[archive_id]
            for archive_id in archive_ids:
                name = 'archive-summary:' + archive_id
                if name not in tasks and asyncio.get_running_loop().time() >= archive_due.get(archive_id, 0):
                    tasks[name] = asyncio.create_task(run_owned_summary_call(run_tick, name), name='afv2-' + name)
            errors = {name: lane["last_error"] for name, lane in lanes.items()
                      if lane["state"] == "degraded"}
            V5_SCHEDULER_OBSERVATION.update(
                state="degraded" if errors else "ready" if all(
                    lane["state"] == "ready" for lane in lanes.values()) else "pending",
                ticks=int(V5_SCHEDULER_OBSERVATION["ticks"]) + 1,
                last_error=errors or None)
            await asyncio.sleep(.5)
    finally:
        stop.set()
        V5_SCHEDULER_OBSERVATION["state"] = "draining"
        # Canceling an asyncio wrapper cannot stop its Python thread. Keep the
        # wrappers alive and wait only for the already admitted owner calls.
        budget = max(.1, min(300., float(os.environ.get("AFV2_SCHEDULER_DRAIN_SECONDS", "30"))))
        if tasks:
            await asyncio.wait(tuple(tasks.values()), timeout=budget)
        for name, task in tuple(tasks.items()):
            if task.done():
                harvest(name, task)
                del tasks[name]
        undrained = list(tasks)
        V5_SCHEDULER_OBSERVATION.update(
            state="undrained" if undrained else "stopped",
            workers_joined=not undrained, undrained=undrained)
        if undrained:
            # Keep references for diagnosis and forbid a second scheduler owner.
            raise RuntimeError("background owner drain timed out: " + ", ".join(undrained))


@app.on_event("startup")
async def start_background_model_probe() -> None:
    global MODEL_PROBE_TASK, V5_BACKGROUND_TASK
    _install_asyncio_disconnect_filter()
    if V5_SCHEDULER_TASKS and not BACKGROUND_TASKS_BY_LOOP:
        raise RuntimeError("previous background owner has not drained")
    loop_key = id(asyncio.get_running_loop())
    if BACKGROUND_TASKS_BY_LOOP:
        # One process owns one model-probe/scheduler pair. Concurrent in-process
        # TestClient lifespans share it instead of rebinding global asyncio Events.
        BACKGROUND_TASKS_BY_LOOP[loop_key] = (None, None)
        return
    MODEL_PROBE_TASK = asyncio.create_task(model_probe_loop(), name="afv2-model-probe")
    V5_BACKGROUND_TASK = asyncio.create_task(
        v5_background_scheduler_loop(), name="afv2-v5-artifact-scheduler")
    BACKGROUND_TASKS_BY_LOOP[loop_key] = (MODEL_PROBE_TASK, V5_BACKGROUND_TASK)
    from .speech.registry import speech_modules
    speech_modules.start(store)


@app.on_event("shutdown")
async def close_external_transports() -> None:
    global MODEL_PROBE_TASK, V5_BACKGROUND_TASK
    current = BACKGROUND_TASKS_BY_LOOP.pop(id(asyncio.get_running_loop()), None)
    if not BACKGROUND_TASKS_BY_LOOP:
        from .speech.registry import speech_modules
        await asyncio.to_thread(speech_modules.close)
    model_task, v5_task = current if current is not None else (None, None)
    drain_error = None
    undrained = []
    runtime_owner = getattr(surfaces, "runtime", None)
    for owner_name, owner in (("surfaces", surfaces), ("runtime", runtime_owner), ("standard", standard),
                              ("corpora", corpora.snapshots)):
        stop_owner = getattr(owner, "request_stop", None)
        if callable(stop_owner):
            try:
                await asyncio.to_thread(stop_owner)
            except Exception as exc:
                undrained.extend((getattr(exc, "details", None) or {}).get("undrained") or [owner_name])
                if drain_error is None:
                    drain_error = exc
    # Notify both existing background owners before waiting for either drain.
    # The probe's cancellation signals its lock admission fence immediately;
    # its already admitted I/O remains owned until the await below completes.
    if model_task:
        model_task.cancel()
    if v5_task:
        v5_task.cancel()
        try:
            await v5_task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if drain_error is None:
                drain_error = exc
    if model_task:
        try:
            await model_task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            undrained.append("model_probe")
            if drain_error is None:
                drain_error = exc
    if V5_BACKGROUND_TASK is v5_task:
        V5_BACKGROUND_TASK = None
    if MODEL_PROBE_TASK is model_task:
        MODEL_PROBE_TASK = None
    undrained.extend(V5_SCHEDULER_OBSERVATION.get("undrained", []))
    owners = [("surfaces", surfaces.close)]
    runtime_close = getattr(runtime_owner, "close", None)
    if callable(runtime_close):
        owners.append(("runtime", runtime_close))
    owners.extend((("standard", standard.close), ("corpora", corpora.snapshots.close)))
    for owner_name, close_owner in owners:
        try:
            await asyncio.to_thread(close_owner)
        except Exception as exc:
            undrained.extend((getattr(exc, "details", None) or {}).get("undrained")
                             or [owner_name])
            if drain_error is None:
                drain_error = exc
    if not BACKGROUND_TASKS_BY_LOOP:
        try:
            # Some durable background owners can still finish after Runtime's
            # stop. Reclaim idle handles without fencing their final writes.
            storage_retirement = await asyncio.to_thread(store.retire_connection_cache)
            if storage_retirement["active_leases"]:
                undrained.append("storage_connections")
        except Exception as exc:
            undrained.append("storage_connections")
            if drain_error is None:
                drain_error = exc
    shutdown_marker = os.environ.get("AFV2_SHUTDOWN_MARKER")
    if shutdown_marker:
        Path(shutdown_marker).write_text(
            json.dumps({"pid": os.getpid(), "workers_joined": drain_error is None and not undrained,
                        "undrained": sorted(set(undrained))}), encoding="utf-8")
    if drain_error is not None:
        raise drain_error


@app.middleware("http")
async def deployment_cookie_isolation(request: Request, call_next):
    # Browsers do not scope cookies by port. Map a deployment+listener-specific
    # cookie into the stable internal adapter name before FastAPI binds inputs.
    raw = request.headers.get("cookie", "")
    parsed = SimpleCookie()
    parsed.load(raw)
    if COOKIE_NAME in parsed and "afv2_session" not in parsed:
        mapped = raw + ("; " if raw else "") + "afv2_session=" + parsed[COOKIE_NAME].value
        headers = [(key, value) for key, value in request.scope["headers"] if key.lower() != b"cookie"]
        headers.append((b"cookie", mapped.encode("latin-1")))
        request.scope["headers"] = headers
        request.__dict__.pop("_headers", None)
        request.__dict__.pop("_cookies", None)
    return await closed_contract_boundary.dispatch(request, call_next)


def trace_id(request: Request) -> str:
    bound = closed_handler_responses.request_id()
    if bound is not None:
        return bound
    supplied = request.headers.get("X-Request-ID", "")
    return supplied if supplied and len(supplied) <= 128 else uuid.uuid4().hex


def success(data: Any, status_code: int = 200, meta: dict[str, Any] | None = None) -> JSONResponse:
    public_data = redact_public(data)
    if closed_handler_responses.request_id() is None:
        payload: dict[str, Any] = {"data": public_data}
        if meta is not None:
            payload["meta"] = redact_public(meta)
        return JSONResponse(payload, status_code=status_code)
    if meta is not None:
        public_data = {"items": public_data, "meta": redact_public(meta)}
    return closed_handler_responses.success(public_data, status=status_code)


def error_response(request: Request, status: int, code: str, category: str, message: str,
                   retryable: bool = False, details: Any = None) -> JSONResponse:
    matched_contract = closed_http_registry.match(request.method, request.url.path)
    if (matched_contract is not None and closed_handler_responses.request_id() is not None):
        contract, _ = matched_contract
        public_code = {401: "AUTH_REQUIRED", 403: "FORBIDDEN", 404: "NOT_FOUND",
                       409: "VERSION_CONFLICT", 422: "VALIDATION_ERROR",
                       429: "RESOURCE_LIMIT", 503: "DEPENDENCY_UNAVAILABLE",
                       504: "DEADLINE_EXCEEDED"}.get(status)
        if ((status, code) not in contract.errors and public_code is not None
                and (status, public_code) in contract.errors):
            code = public_code
        public_details = redact_public(details) if type(details) is dict else None
        return closed_handler_responses.error(
            status=status, code=code, message=message,
            retryable=retryable, details=public_details)
    error: dict[str, Any] = {"code": code, "category": category, "message": message,
                            "retryable": retryable, "trace_id": trace_id(request)}
    if details is not None:
        error["details"] = redact_public(details)
    return JSONResponse({"error": error}, status_code=status)


@app.exception_handler(DomainFault)
async def domain_fault_handler(request: Request, exc: DomainFault) -> JSONResponse:
    return error_response(request, exc.status, exc.code, exc.category, exc.message,
                          exc.retryable, exc.details)


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return error_response(request, 422, "REQUEST_INVALID", "validation", "Request validation failed",
                          details=exc.errors())


@app.exception_handler(StarletteHTTPException)
async def http_handler(request: Request, exc: StarletteHTTPException) -> Response:
    if exc.status_code == 404 and request.url.path.startswith("/api"):
        return error_response(request, 404, "ROUTE_NOT_FOUND", "not_found", "API route was not found")
    return error_response(request, exc.status_code, "HTTP_ERROR", "transport", str(exc.detail))


async def json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        raise DomainFault(422, "JSON_INVALID", "validation", "Request body must be valid JSON") from None
    if not isinstance(body, dict):
        raise DomainFault(422, "JSON_OBJECT_REQUIRED", "validation", "Request body must be an object")
    return body


def closed_headers(request: Request, principal: Principal, *, mutation: bool) -> str | None:
    if request.headers.get("X-Contract-Version") != CONTRACT_VERSION:
        raise DomainFault(422, "VALIDATION_ERROR", "validation", "X-Contract-Version must be 1.0")
    if not mutation:
        return None
    enforce_csrf(request, principal)
    key = request.headers.get("Idempotency-Key", "")
    if not 8 <= len(key) <= 200:
        raise DomainFault(422, "VALIDATION_ERROR", "validation", "Idempotency-Key is required")
    return key


def closed_success(request: Request, data: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return closed_handler_responses.success(redact_public(data), status=status_code)


def closed_command_body(body: dict[str, Any]) -> tuple[str, int | None, dict[str, Any]]:
    if set(body) - {"request_id", "expected_version", "input"} or set(body) < {"request_id", "input"}:
        raise DomainFault(422, "VALIDATION_ERROR", "validation", "Command body is not closed")
    request_id, expected, value = body["request_id"], body.get("expected_version"), body["input"]
    try:
        uuid.UUID(request_id)
    except (TypeError, ValueError, AttributeError):
        raise DomainFault(422, "VALIDATION_ERROR", "validation", "request_id must be a UUID") from None
    if expected is not None and (type(expected) is not int or expected < 0):
        raise DomainFault(422, "VALIDATION_ERROR", "validation", "expected_version is invalid")
    if type(value) is not dict or len(value) > 12:
        raise DomainFault(422, "VALIDATION_ERROR", "validation", "input must be a bounded object")
    return request_id, expected, value


def closed_configuration_input(value: dict[str, Any]) -> dict[str, Any]:
    """Translate the generic closed command input into a domain payload."""
    nested = value.get("configuration")
    if isinstance(nested, dict):
        result = {key: item for key, item in value.items() if key != "configuration"}
        if set(result) & set(nested):
            raise DomainFault(422, "VALIDATION_ERROR", "validation",
                              "configuration cannot override command input fields")
        result.update(nested)
        return result
    return dict(value)


def closed_mutation_once(principal: Principal, route_key: str, request_id: str,
                         command: dict[str, Any], operation, *,
                         retain_domain_fault: bool = False) -> tuple[dict[str, Any], bool]:
    """Persist a request-id fence before owner mutation, then replay its exact result."""
    request_hash = hashlib.sha256(json.dumps(
        command, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with store._write_lock:
        with store.connect() as connection:
            prior = connection.execute(
                "SELECT request_hash,status,response_json FROM closed_http_mutation_replays "
                "WHERE owner_scope=? AND route_key=? AND request_id=?",
                (principal.owner_scope, route_key, request_id)).fetchone()
            if prior is not None:
                if not secrets.compare_digest(prior["request_hash"], request_hash):
                    raise DomainFault(409, "IDEMPOTENCY_CONFLICT", "conflict",
                                      "request_id was reused with different input")
                if prior["status"] != "COMMITTED" or not prior["response_json"]:
                    raise DomainFault(409, "IDEMPOTENCY_OUTCOME_UNKNOWN", "conflict",
                                      "The prior mutation outcome is fenced and requires reconciliation")
                return json.loads(prior["response_json"]), True
            connection.execute(
                "INSERT INTO closed_http_mutation_replays VALUES(?,?,?,?, 'PENDING',NULL,?)",
                (principal.owner_scope, route_key, request_id, request_hash, utc_now()))
            connection.commit()
        try:
            result = operation()
        except DomainFault:
            if not retain_domain_fault:
                with store.connect() as connection:
                    connection.execute(
                        "DELETE FROM closed_http_mutation_replays WHERE owner_scope=? AND route_key=? "
                        "AND request_id=? AND status='PENDING'",
                        (principal.owner_scope, route_key, request_id))
                    connection.commit()
            raise
        if not isinstance(result, dict):
            raise DomainFault(503, "DEPENDENCY_UNAVAILABLE", "dependency",
                              "Mutation owner returned an invalid result", retryable=False)
        with store.connect() as connection:
            changed = connection.execute(
                "UPDATE closed_http_mutation_replays SET status='COMMITTED',response_json=? "
                "WHERE owner_scope=? AND route_key=? AND request_id=? AND status='PENDING'",
                (json.dumps(result, ensure_ascii=False), principal.owner_scope,
                 route_key, request_id)).rowcount
            connection.commit()
        if changed != 1:
            raise DomainFault(409, "IDEMPOTENCY_OUTCOME_UNKNOWN", "conflict",
                              "Mutation result could not be committed to its replay fence")
        return result, False


def closed_resource(kind: str, resource: dict[str, Any], *, resource_id: str,
                    version: int, state: str) -> dict[str, Any]:
    return {"kind": kind, "version": max(0, int(version)),
            "resource_id": resource_id, "state": state,
            "attributes": resource}


def qq_delivery_guard(call):
    try:
        return call()
    except QQDeliveryError as exc:
        category = "authorization" if exc.status == 403 else "not_found" if exc.status == 404 else "conflict" if exc.status == 409 else "policy" if exc.code == "POLICY_DENIED" else "validation"
        raise DomainFault(exc.status, exc.code, category, str(exc)) from None


def run_supervised_qq(principal: Principal, delivery_id: str, operation: str) -> None:
    """One bounded provider pass, reachable only as an explicit operator request successor."""
    if not qq_provider_authorized(principal, operation):
        return
    return qq_worker.run_delivery(principal,delivery_id,operation,
        SupervisedOneBotProvider(control,principal))


def current_principal(session_cookie: str | None) -> Principal:
    return store.session(session_cookie)


def enforce_csrf(request: Request, principal: Principal) -> None:
    supplied = request.headers.get("X-CSRF-Token", "")
    if not supplied or not __import__("secrets").compare_digest(supplied, principal.csrf_token):
        raise DomainFault(403, "CSRF_INVALID", "authorization", "CSRF token is missing or invalid")


def operator(principal: Principal) -> None:
    if not principal.is_operator:
        raise DomainFault(403, "OPERATOR_REQUIRED", "authorization", "Operator capability is required")


def endpoint_manager(principal: Principal) -> None:
    if not principal.is_operator and "endpoint.manage" not in principal.capabilities:
        raise DomainFault(403, "ENDPOINT_MANAGER_REQUIRED", "authorization",
                          "Endpoint management capability is required")


def persona_manager(principal: Principal) -> None:
    if not principal.is_operator and "persona.manage" not in principal.capabilities:
        raise DomainFault(403, "PERSONA_ADMIN_REQUIRED", "authorization",
                          "Persona management capability is required")


v5_callback_authenticator = V5CallbackAuthenticator(
    deployment_id=DEPLOYMENT_ID, connect=store.connect,
    secret_resolver=control.resolve_secret)


async def authenticate_v5_callback(request: Request, raw: bytes) -> dict[str, Any]:
    authenticated = dict(v5_callback_authenticator.authenticate(
        method=request.method, canonical_path=request.url.path,
        channel_kind=str(request.path_params["channel_kind"]),
        endpoint_id=str(request.path_params["endpoint_id"]),
        headers=request.headers, raw=raw))
    # The signature covers the public transport envelope; provider bytes have a
    # separate hash. Keep both bindings instead of authenticating caller-normalized fields.
    from src.domain.interaction import ProviderCallbackEnvelope
    try:
        body = json.loads(raw.decode("utf-8"))
        envelope = ProviderCallbackEnvelope(str(body.get("provider_payload_base64") or ""),
            str(body.get("provider_content_type") or ""), str(body.get("payload_hash") or "").lower(),
            body.get("provider_event_hint"))
        provider_bytes = envelope.decoded_bytes()
        if hashlib.sha256(provider_bytes).hexdigest() != envelope.payload_hash:
            raise ValueError("authenticated provider payload hash differs")
        protected_raw = json.loads(provider_bytes.decode("utf-8"))
        if type(protected_raw) is not dict:
            raise ValueError("authenticated provider payload must be an object")
    except (ValueError, TypeError, KeyError) as exc:
        raise DomainFault(422, "VALIDATION_ERROR", "validation", "Provider callback envelope is invalid") from exc
    server_raw_ref = (f"callback-raw:{authenticated['endpoint_id']}:"
                      f"{authenticated['nonce_hash']}")
    bundle = v5_sqlite_router.for_scope(str(authenticated["owner_scope"]))
    bundle.production_interaction.raw_payloads.stage_authenticated(
        endpoint_id=str(authenticated["endpoint_id"]), raw_ref=server_raw_ref,
        payload_hash=envelope.payload_hash, raw=protected_raw)
    authenticated["raw_ref"] = server_raw_ref
    authenticated["request_hash"] = authenticated["payload_hash"]
    authenticated["payload_hash"] = envelope.payload_hash
    authenticated["provider_payload_base64"] = envelope.provider_payload_base64
    authenticated["provider_content_type"] = envelope.provider_content_type
    return authenticated


def guard_v5_browser_mutation(request: Request, principal: Principal) -> None:
    enforce_csrf(request, principal)


V5_REGISTERED_CONTRACTS = register_v5_routes(
    app, registry=closed_http_registry, facade=v5_facade,
    principal_resolver=lambda request: current_principal(
        request.cookies.get("afv2_session")),
    browser_mutation_guard=guard_v5_browser_mutation,
    callback_authenticator=authenticate_v5_callback,
    response_builder=lambda request, data, status:
        closed_handler_responses.success(data, status=status),
)


@app.get("/api/health/live")
async def health_live(request: Request) -> JSONResponse:
    payload = {"kind": "health", "version": 1,
        "resource_id": DEPLOYMENT_ID, "state": "live", "attributes": {
            "instance_nonce": INSTANCE_NONCE, "runtime_source": RUNTIME_SOURCE_IDENTITY}}
    return (closed_success(request, payload) if closed_handler_responses.request_id() is not None
            else success(payload))


@app.get("/api/health/ready")
async def health_ready() -> JSONResponse:
    return await asyncio.to_thread(_health_ready_snapshot)


@app.get("/api/health/control")
async def health_control() -> JSONResponse:
    """Answer the original Supervisor without storage, provider or task IO.

    A ready projection can be slow while business owners drain. This endpoint
    proves that this exact backend still services its control event loop; it
    does not certify task progress or provider readiness.
    """
    return success({"kind": "supervisor_control", "version": 1,
        "resource_id": DEPLOYMENT_ID, "state": "live", "attributes": {
            "deployment_id": DEPLOYMENT_ID, "instance_nonce": INSTANCE_NONCE,
            "backend_pid": os.getpid(), "control_plane_alive": True}})


def _health_ready_snapshot() -> JSONResponse:
    token = _STORAGE_HEALTH_SNAPSHOT.set({})
    try:
        return _health_ready_snapshot_contents()
    finally:
        _STORAGE_HEALTH_SNAPSHOT.reset(token)


def _health_ready_snapshot_contents() -> JSONResponse:
    model_probe_ready = bool(MODEL_OBSERVATION["ready"])
    from .supervisor_channel import SupervisorChannel, SupervisorChannelUnavailable
    channel = SupervisorChannel.from_environment()
    supervisor_control = {'managed': channel is not None, 'ready': True, 'reason': None}
    if channel is not None:
        try:
            channel.check()
        except SupervisorChannelUnavailable as exc:
            supervisor_control.update(ready=False, reason=exc.reason)
    storage_observation = storage_health_observation()
    # This computes a dirty checksum on a read snapshot, never under writer
    # admission; health cannot mistake an older cached snapshot for live data.
    projection = store.public_sse_observation()
    conversation_projection = store.conversation_projection_observation()
    with store.connect() as connection:
        artifact_projection = connection.execute(
            "SELECT * FROM projection_state WHERE projection_id='artifact'").fetchone()
        resource_projection = connection.execute(
            "SELECT * FROM projection_state WHERE projection_id='resource'").fetchone()
    recovery_pending = runtime.recovery_pending
    recovery_ready = recovery_pending == 0 and STARTUP_RECOVERY.ready
    projection_ready = bool(
        projection and projection["source_count"] == projection["public_count"]
        and conversation_projection
        and conversation_projection["source_count"] == conversation_projection["public_count"]
        and conversation_projection.get('consistent') is True
        and artifact_projection and artifact_projection["source_count"] == artifact_projection["public_count"]
        and resource_projection and resource_projection["source_count"] == resource_projection["public_count"]
    )
    composition_check = control.composition_self_check()
    typed_composition = dict(composition_readiness(component_registry))
    v5_readiness = dict(v5_facade.readiness())
    # The facade/router summary intentionally omits per-bundle causes.  Startup
    # gating must use the concrete default deployment bundle so optional absent
    # providers are distinguishable from broken configured providers.
    v5_bundle_readiness = dict(v5_default_bundle.readiness())
    runtime_detail = dict(v5_bundle_readiness.get("agent_runtime") or {})
    interaction_detail = dict(v5_bundle_readiness.get("interaction_coordinator") or {})
    missing_v5 = tuple(runtime_detail.get("missing_or_rejected") or ())
    runtime_gate_ready = (runtime_detail.get("ready") is True or
                          (not model.configured and missing_v5 == ("model_turn",)))
    pinned_endpoints = int(interaction_detail.get("pinned_endpoint_count") or 0)
    missing_interaction_ports = tuple(interaction_detail.get("missing_ports") or ())
    missing_bot_identity = tuple(interaction_detail.get("missing_bot_identity") or ())
    # A discovered but unbound QQ transport is optional for local web chat.
    # A discovered unpinned transport is optional, but an explicitly enabled
    # QQ configuration must already identify the bot before setup is truthful.
    configured_qq_identity_ready = qq_identity_ready(
        QQ_DEFAULTS, pinned_endpoints, missing_bot_identity)
    interaction_gate_ready = (interaction_detail.get("ready") is True or
                              (pinned_endpoints == 0 and not missing_interaction_ports))
    interaction_gate_ready = interaction_gate_ready and configured_qq_identity_ready
    v5_gate_ready = bool(
        v5_bundle_readiness.get("migration_ready") is True
        and v5_bundle_readiness.get("handler_exports_ready") is True
        and v5_bundle_readiness.get("production_dependencies_bound") is True
        and (v5_bundle_readiness.get("artifact_worker") or {}).get("ready") is True
        and runtime_gate_ready and interaction_gate_ready)
    typed_gate_ready=typed_composition.get("ready") is True or typed_composition.get("state") in {"ready","READY"}
    core_ready = (recovery_ready and projection_ready and composition_check["valid"]
                  and storage_observation["ready"]
                  and len(V5_REGISTERED_CONTRACTS) == 35 and v5_gate_ready and typed_gate_ready)
    public_chat_ready = model_probe_ready and core_ready and supervisor_control['ready']
    traffic_gate_open = (core_ready and supervisor_control['ready']
                         and (model_probe_ready if model.configured else True))
    state = ("not_ready" if not traffic_gate_open else "ready" if public_chat_ready else "degraded")
    optional_provider_status = control.optional_capability_status()
    from .speech.registry import speech_modules
    tts_status = next((item for item in optional_provider_status if item.get("id") == "tts"),
                      {"id": "tts", "status": "disabled", "reason": "no_published_endpoint"})
    published_model_view = control.published_endpoint("model")
    model_identity = model.public_identity()
    if published_model_view:
        model_identity.update({"endpoint_id": published_model_view["id"],
                               "endpoint_version": published_model_view["version"],
                               "configuration_revision": (published_model_view.get("data") or {}).get("activation", {}).get("revision")})
    readiness = {
        "status": state,
        "instance_nonce": INSTANCE_NONCE,
        "deployment_id": DEPLOYMENT_ID,
        "runtime_source": RUNTIME_SOURCE_IDENTITY,
        "control_plane_ready": True,
        "supervisor_control": supervisor_control,
        "public_chat_ready": public_chat_ready,
        "traffic_gate_open": traffic_gate_open,
        "model_identity": model_identity,
        "vision_identity": image_preprocessor.public_identity(),
        "provider_readiness": {
            "independent": True,
            "main_dialogue": {"configured": model.configured,
                              "ready": MODEL_OBSERVATION.get("ready") is True,
                              "state": MODEL_OBSERVATION.get("state")},
            "image_perception": image_preprocessor.public_identity(),
            "speech_synthesis": {
                "configured": tts_status.get("endpoint_id") is not None,
                "ready": tts_status.get("status") == "ready",
                "state": tts_status.get("status"),
                "provider": tts_status.get('provider'),
                "endpoint_id": tts_status.get("endpoint_id"),
                "runtime": speech_modules.status(),
            },
            "speech_transcription": {
                "configured": surfaces.background_perception.speech_transcriber is not None,
                "ready": (surfaces.background_perception.speech_transcriber is not None
                         and getattr(surfaces.background_perception.speech_transcriber, 'root', None) is not None),
                "state": ("ready" if (surfaces.background_perception.speech_transcriber is not None
                                     and getattr(surfaces.background_perception.speech_transcriber, 'root', None) is not None)
                         else "degraded" if surfaces.background_perception.speech_transcriber is not None
                         else "disabled"),
                "reason": (None if (surfaces.background_perception.speech_transcriber is not None
                                   and getattr(surfaces.background_perception.speech_transcriber, 'root', None) is not None)
                          else "speech_model_not_found" if surfaces.background_perception.speech_transcriber is not None
                          else "no_speech_transcription_provider_configured"),
                "provider": "local_sensevoice" if surfaces.background_perception.speech_transcriber is not None else None,
            },
        },
        "persona_social_state": {"ready": True, "schema_version": 1,
                                 "dynamics_versioned": True,
                                 "projection": "natural_persona_experience",
                                 "writer": persona_social_writer.readiness(),
                                 "writer_recovery": PERSONA_SOCIAL_WRITER_RECOVERY},
        "v5_optional_provider_gate": {
            "ready": v5_gate_ready,
            "runtime_ready": runtime_gate_ready,
            "model_configured": model.configured,
            "missing_runtime_ports": missing_v5,
            "interaction_ready": interaction_gate_ready,
            "pinned_endpoint_count": pinned_endpoints,
            "missing_interaction_ports": missing_interaction_ports,
            "missing_bot_identity": missing_bot_identity,
        },
        "recovery": {"ready": recovery_ready, "pending": recovery_pending, **RECOVERY_OBSERVATION,
                     'startup': dict(STARTUP_RECOVERY.observation)},
        "managed_execution_recovery": dispatcher.recovery_observation,
        "lease_recovery": control.lease_recovery_observation,
        "qq_recovery": QQ_RECOVERY_OBSERVATION,
        "projection": dict(projection) if projection else {"projection_id": "public_sse", "status": "missing"},
        "critical_projections": [dict(item) for item in
                                 (projection, conversation_projection, artifact_projection, resource_projection) if item],
        "components": [
            {"id": "event-store", "status": "ready" if storage_observation["ready"] else "not_ready",
             "critical": True, "observation": storage_observation},
            {"id": "resource-authority", "status": "ready", "critical": True},
            {"id": "critical-projection", "status": "ready" if projection_ready else "not_ready", "critical": True},
            {"id": "composition-manifest", "status": "ready" if composition_check["valid"] else "not_ready",
             "critical": True, "observation": composition_check},
            {"id": "v5-agent-runtime", "status": "ready" if v5_gate_ready else "not_ready",
             "critical": True, "observation": {
                 "raw_facade": v5_readiness,
                 "raw_bundle": v5_bundle_readiness,
                 "optional_provider_gate": {
                     "ready": v5_gate_ready,
                     "model_optional_absent": not model.configured and missing_v5 == ("model_turn",),
                     "interaction_optional_absent": pinned_endpoints == 0
                         and not missing_interaction_ports,
                 }},
             "reason": ("optional model/channel providers absent; all required V5 owners ready"
                        if v5_gate_ready and v5_bundle_readiness.get("ready") is not True
                        else "required production composition")},
            {"id": "model", "status": MODEL_OBSERVATION["state"], "critical": model.configured,
             "observation": MODEL_OBSERVATION},
            {"id": "cache", "status": CACHE_OBSERVATION["state"], "critical": False,
             "observation": CACHE_OBSERVATION},
        ] + optional_provider_status,
        "composition": {
            "gateway": "fastapi-http-sse", "runtime": "unified-runtime", "context": "context-manager-v1",
            "model": "external-openai-compatible" if public_chat_ready else "external-not-ready" if model.configured else "disabled",
            "output": "semantic-output-v1", "event_store": "sqlite-event-store",
            "qq_ingress": "callback-and-persistent-websocket-host",
            "continuation": "sqlite-fenced-continuation-v1",
            "maintenance": "preemptible-dream-scheduler-v1",
            "external_capabilities": "endpoint-backed-ocr-tts-compiler-v1",
            "manifest": control.composition_manifest(),
            "self_check": composition_check,
            "specification_5": {
                "public_api_count": 304,
                "migration_version": MIGRATIONS[-1].to_version,
                "migration_range": f"{MIGRATIONS[0].migration_id}..{MIGRATIONS[-1].migration_id}",
                "v5_api_range": "API-260..API-315",
                "v5_registered_count": len(V5_REGISTERED_CONTRACTS),
                "v5": v5_readiness,
                "typed_registry": typed_composition,
                "rag": rag_http_runtime.readiness(),
            },
        },
    }
    return success({"kind": "health", "version": 1,
                    "resource_id": DEPLOYMENT_ID, "state": state,
                    "attributes": readiness})


@app.get("/api/tools")
async def tool_catalog(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    rows = dispatcher.tool_catalog(principal)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})

@app.get("/api/environments/python")
async def python_environment_state(lock_ref: str, expected_lock_sha256: str, authority_ref: str,
                                   afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    return success(environment.execute(principal,"http:environment.inspect","environment.inspect",{"lock_ref":lock_ref,"expected_lock_sha256":expected_lock_sha256,"authority_ref":authority_ref})["content"])

@app.post("/api/environments/python:initialize")
async def python_environment_initialize(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal);enforce_csrf(request,principal);body=await json_body(request)
    return success(environment.execute(principal,"http:environment.initialize","environment.initialize",body)["content"])

@app.post("/api/environments/python:provision")
async def python_environment_provision(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);enforce_csrf(request,principal);body=await json_body(request)
    return success(environment.execute(principal,"http:environment.provision","environment.provision",body)["content"])

@app.post("/api/environments/python:release")
async def python_environment_release(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);enforce_csrf(request,principal);body=await json_body(request)
    return success(environment.execute(principal,"http:environment.release","environment.release",body)["content"])

@app.post("/api/environment-locks")
async def python_environment_lock_register(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);enforce_csrf(request,principal);return success(environment.register_lock(principal,await json_body(request)),status_code=201)

@app.get("/api/environment-locks/{lock_ref}")
async def python_environment_lock_get(lock_ref: str, expected_lock_sha256: str,
                                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(environment.lock(current_principal(afv2_session),lock_ref,expected_lock_sha256))

@app.get("/api/scoped-mounts")
async def scoped_mounts(workspace_scope: str | None = None, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    with store.connect() as db:
        rows=db.execute("SELECT owner_scope,mount_id,capability_id,capability_version,deployed_capability_ref,workspace_scope,mount_scope,state,revision FROM generic_scoped_capability_mounts WHERE owner_scope=? AND (workspace_scope IS NULL OR workspace_scope=?) ORDER BY mount_id",(principal.owner_scope,workspace_scope)).fetchall()
    return success([dict(row) for row in rows])

@app.post("/api/scoped-mounts/{mount_id}:disable")
async def scoped_mount_disable(request: Request,mount_id: str,afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);enforce_csrf(request,principal);body=await json_body(request);expected=body.get("expected_revision")
    with store._write_lock,store.connect() as db:
        changed=db.execute("UPDATE generic_scoped_capability_mounts SET state='DISABLED',revision=revision+1 WHERE owner_scope=? AND mount_id=? AND revision=? AND state='ACTIVE'",(principal.owner_scope,mount_id,expected)).rowcount
        if changed!=1:raise DomainFault(409,"SCOPED_MOUNT_REVISION_CONFLICT","conflict","Mount is missing, inactive, or stale")
        row=db.execute("SELECT * FROM generic_scoped_capability_mounts WHERE owner_scope=? AND mount_id=?",(principal.owner_scope,mount_id)).fetchone()
    return success(dict(row))


@app.get("/api/tools/{tool_id}")
async def tool_get(tool_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    return success(dispatcher.tool_get(tool_id, principal))


@app.get("/api/tools/{tool_id}/health")
async def tool_health(tool_id: str, scope: str | None = None,
                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    return success(dispatcher.tool_health_view(principal, tool_id, scope))


@app.post("/api/tools/{tool_id}:probe", status_code=202)
async def tool_probe(request: Request, tool_id: str,
                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(dispatcher.probe_tool(principal, tool_id, body.get("expected_version"), body.get("scope")),
                   status_code=202)


async def tool_action(request: Request, session_cookie: str | None, tool_id: str, action: str) -> JSONResponse:
    principal = current_principal(session_cookie); operator(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    mapped = "reset-health" if action == "recover" else action
    return success(dispatcher.mutate_tool(principal, tool_id,
                                          {"action": mapped, "expected_version": body.get("expected_version")}))


@app.post("/api/tools/{tool_id}:enable")
async def tool_enable(request: Request, tool_id: str,
                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await tool_action(request, afv2_session, tool_id, "enable")


@app.post("/api/tools/{tool_id}:disable")
async def tool_disable(request: Request, tool_id: str,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await tool_action(request, afv2_session, tool_id, "disable")


@app.post("/api/tools/{tool_id}:recover", status_code=202)
async def tool_recover(request: Request, tool_id: str,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await tool_action(request, afv2_session, tool_id, "recover")


@app.post("/api/auth/bootstrap")
async def auth_bootstrap(request: Request) -> JSONResponse:
    body = await json_body(request)
    _, _, command = closed_command_body(body)
    configuration = command.get("configuration")
    if type(configuration) is not dict:
        raise DomainFault(422, "VALIDATION_ERROR", "validation",
                          "input.configuration is required")
    host = request.client.host if request.client else ""
    try:
        issued = store.bootstrap(str(configuration.get("instance_nonce", "")),
                                 host in {"127.0.0.1", "::1", "localhost"})
    except DomainFault as exc:
        if exc.code != "BOOTSTRAP_ALREADY_CONSUMED":
            raise
        # API-010 declares the public 409 as VERSION_CONFLICT. Preserve the
        # internal cause only as bounded details so closed-contract middleware
        # does not turn a normal re-entry path into an opaque 503.
        raise DomainFault(409, "VERSION_CONFLICT", "conflict",
                          "Local bootstrap was already consumed", retryable=True,
                          details={"reason": exc.code}) from None
    return success(
        {"kind": "auth", "version": 1, "state": "credential_issued",
         "attributes": issued}, status_code=202)


@app.post("/api/auth/local-reentry")
async def auth_local_reentry(request: Request) -> JSONResponse:
    body = await json_body(request)
    host = request.client.host if request.client else ""
    supplied = str(body.get("proof", ""))
    configured = os.environ.get("AFV2_LOCAL_REENTRY_PROOF", "")
    if (host not in {"127.0.0.1", "::1", "localhost"} or not configured
            or not secrets.compare_digest(supplied, configured)):
        raise DomainFault(403, "LOCAL_REENTRY_PROOF_INVALID", "authorization",
                          "Local browser re-entry proof is invalid")
    return success(store.local_reentry())


@app.post("/api/auth/local-reentry/request")
async def auth_local_reentry_request(request: Request) -> JSONResponse:
    """Recover a persisted local operator from the product's own loopback page.

    This is deliberately unavailable cross-origin: JSON POST, exact Origin,
    same-origin Fetch Metadata, loopback peer and current instance nonce must
    all agree. It issues only a short-lived one-time exchange credential.
    """
    body = await json_body(request)
    host = request.client.host if request.client else ""
    origin = request.headers.get("origin", "")
    expected_origin = f"{request.url.scheme}://{request.url.netloc}"
    fetch_site = request.headers.get("sec-fetch-site", "")
    supplied_nonce = str(body.get("instance_nonce", ""))
    if (host not in {"127.0.0.1", "::1", "localhost"}
            or origin != expected_origin or fetch_site not in {"same-origin", "none"}
            or not secrets.compare_digest(supplied_nonce, store.instance_nonce)):
        raise DomainFault(403, "LOCAL_REENTRY_ORIGIN_INVALID", "authorization",
                          "Local operator recovery requires the current same-origin loopback page")
    return success(store.local_reentry())


async def exchange_response(request: Request) -> JSONResponse:
    body = await json_body(request)
    _, _, command = closed_command_body(body)
    configuration = command.get("configuration")
    if type(configuration) is not dict:
        raise DomainFault(422, "VALIDATION_ERROR", "validation",
                          "input.configuration is required")
    credential = configuration.get("credential")
    deployment_id = configuration.get("deployment_id")
    if not isinstance(credential, str) or not isinstance(deployment_id, str):
        raise DomainFault(422, "AUTH_EXCHANGE_INVALID", "validation", "credential and deployment_id are required")
    principal, token = store.exchange(credential, deployment_id)
    response = success(
        {"kind": "auth", "version": 1, "state": "authenticated",
         "attributes": principal.view()}, status_code=202)
    response.set_cookie(COOKIE_NAME, token, httponly=True, samesite="strict", secure=False,
                        max_age=8 * 60 * 60, path="/")
    return response


@app.post("/api/auth/exchange")
async def auth_exchange(request: Request) -> JSONResponse:
    return await exchange_response(request)


@app.post("/api/auth/invitations/exchange")
async def invitation_exchange(request: Request) -> JSONResponse:
    return await exchange_response(request)


@app.get("/api/auth/session")
async def auth_session(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(current_principal(afv2_session).view())


@app.post("/api/auth/logout")
async def auth_logout(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    enforce_csrf(request, principal)
    store.logout(principal)
    response = success({"revoked": True})
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@app.post("/api/auth/invitations")
async def invitation_issue(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    enforce_csrf(request, principal)
    return success(store.issue_invitation(principal, await json_body(request)))


@app.post("/api/conversations")
async def conversation_create(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    enforce_csrf(request, principal)
    return success(store.create_conversation(principal, await json_body(request)))


@app.get("/api/conversations")
async def conversation_list(status: str | None = None, limit: int = 50,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    rows = store.list_conversations(principal, status, limit)
    selected_rows = []
    for row in rows:
        if row["data"].get("channel_binding") == "web-local-agent":
            try:
                local_port.conversation_account_id(principal, row["id"])
            except DomainFault as exc:
                if exc.code == "LOCAL_CONVERSATION_NOT_FOUND":
                    continue
                raise
        selected_rows.append(row)
    rows = selected_rows
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/conversations/{conversation_id}")
async def conversation_get(conversation_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    conversation = store.get_conversation(principal, conversation_id)
    if conversation["data"].get("channel_binding") == "web-local-agent":
        local_port.conversation_account_id(principal, conversation_id)
    return success(conversation)


async def conversation_transition(request: Request, session_cookie: str | None,
                                  conversation_id: str, action: str) -> JSONResponse:
    principal = current_principal(session_cookie)
    enforce_csrf(request, principal)
    conversation = store.get_conversation(principal, conversation_id)
    if conversation["data"].get("channel_binding") == "web-local-agent":
        local_port.conversation_account_id(principal, conversation_id)
    body = await json_body(request)
    expected = body.get("expected_version")
    if not isinstance(expected, int) or expected < 0:
        raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
    return success(store.transition_conversation(principal, conversation_id, expected, action))


@app.post("/api/conversations/{conversation_id}:archive")
async def conversation_archive(request: Request, conversation_id: str,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await conversation_transition(request, afv2_session, conversation_id, "archive")


@app.post("/api/conversations/{conversation_id}:restore")
async def conversation_restore(request: Request, conversation_id: str,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await conversation_transition(request, afv2_session, conversation_id, "restore")


@app.delete("/api/conversations/{conversation_id}", status_code=202)
async def conversation_delete(request: Request, conversation_id: str,
                              afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    conversation = store.get_conversation(principal, conversation_id)
    if conversation["data"].get("channel_binding") == "web-local-agent":
        local_port.conversation_account_id(principal, conversation_id)
    body = await json_body(request)
    expected = body.get("expected_version")
    if not isinstance(expected, int):
        raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
    return success(store.delete_conversation(principal, conversation_id, expected), status_code=202)


@app.post("/api/conversations:cleanup", status_code=202)
async def conversation_cleanup(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(store.cleanup_conversations(principal, await json_body(request)), status_code=202)


@app.post("/api/chat", status_code=202)
async def chat_submit(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    enforce_csrf(request, principal)
    store.assert_storage_ready()
    if runtime.recovery_pending:
        raise DomainFault(503, "RECOVERY_IN_PROGRESS", "availability", "Runtime recovery is still in progress", retryable=True)
    body = await json_body(request)
    original_request_body = dict(body)
    if not body.get("conversation_id"):
        conversation = local_port.create_conversation(
            principal, {"title": str(body.get("message") or "新对话")[:80]}, request_body=body)
        body["conversation_id"] = conversation["id"]
    if not body.get("project_id"):
        project = local_port.ensure_conversation_project(
            principal, body["conversation_id"])
        body["project_id"] = project["id"]
        body["temporary_project"] = True
    body["local_account_id"] = local_port.conversation_account_id(
        principal, body["conversation_id"])
    handle, _ = runtime.submit(principal, body, request_body=original_request_body)
    return success(handle, status_code=202)


@app.post("/api/chat/{handle_id}/interrupt", status_code=202)
async def chat_interrupt(request: Request, handle_id: str,
                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await local_operation_action(request, afv2_session, handle_id, "interrupt")


@app.post("/api/chat/{handle_id}/abort", status_code=202)
async def chat_abort(request: Request, handle_id: str,
                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await local_operation_action(request, afv2_session, handle_id, "abort")


@app.post("/api/chat/{handle_id}/followups", status_code=202)
async def chat_followup(request: Request, handle_id: str,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    body = await json_body(request)
    mode = body.get("mode", "append")
    if mode not in {"append", "steer", "replace_constraints"}:
        raise DomainFault(422, "FOLLOWUP_MODE_INVALID", "validation", "Follow-up mode is invalid")
    if mode == "steer":
        body["classification"] = "change_goal"
    return await local_operation_action(request, afv2_session, handle_id, "interrupt", body)


@app.post("/api/chat/{handle_id}:continue", status_code=202)
async def chat_continue(request: Request, handle_id: str,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    body = await json_body(request)
    principal = current_principal(afv2_session)
    expected_epoch = body.get("expected_activation_epoch")
    if qq_admin.continuation_principal(principal, handle_id) is not None:
        enforce_csrf(request, principal)
        return success(qq_admin.continue_operation(principal, handle_id, body), status_code=202)
    current_epoch = interrupts.state(principal, handle_id)["activation_epoch"]
    if not isinstance(expected_epoch, int):
        raise DomainFault(422, "EXPECTED_ACTIVATION_EPOCH_REQUIRED", "validation",
                          "expected_activation_epoch is required")
    if expected_epoch != current_epoch:
        raise DomainFault(409, "ACTIVATION_EPOCH_CONFLICT", "conflict",
                          "expected_activation_epoch is stale")
    if not body.get("client_message_id") and isinstance(body.get("client_command_id"), str):
        body["client_message_id"] = body["client_command_id"]
    body.setdefault("continuation_action", "resume_checkpoint")
    return await local_operation_action(request, afv2_session, handle_id, "continue", body)


@app.get("/api/operations/{handle_id}")
async def operation_get(request: Request, handle_id: str, cursor: str | None = None, limit: int = 50,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    operation = store.operation(current_principal(afv2_session), handle_id)
    if closed_handler_responses.request_id() is not None:
        return closed_success(request, {"kind": "operations", "version": 1,
            "resource_id": handle_id, "state": str(operation.get("status", "unknown")),
            "handle_id": handle_id, "status_url": str(operation.get("status_url") or ""),
            "events_url": f"/api/operations/{handle_id}/events", "attributes": operation})
    return success(operation)


@app.get("/api/operations/{handle_id}/trace")
async def operation_trace(handle_id: str,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(store.operation_trace(current_principal(afv2_session), handle_id))


@app.get("/api/operations/{handle_id}/tool-attempts")
async def operation_tool_attempts(request: Request, handle_id: str, limit: int = 100,
                                  afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    rows = store.operation_tool_attempts(principal, handle_id, limit)
    if closed_handler_responses.request_id() is not None:
        closed_headers(request, principal, mutation=False)
        operation = store.operation(principal, handle_id)
        items = [closed_resource(
            "tool-attempts", row, resource_id=str(row["attempt_id"]), version=1,
            state=str(row.get("status") or "unknown")) for row in rows]
        return closed_success(request, {
            "kind": "tool_attempts", "version": 1, "resource_id": handle_id,
            "state": str(operation.get("status") or "unknown"),
            "items": items, "next_cursor": None})
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/operations/{handle_id}/provider-observations")
async def operation_provider_observations(request: Request, handle_id: str,
                                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    closed_headers(request, principal, mutation=False)
    result = store.provider_observations(principal, handle_id)
    return closed_success(request, closed_resource(
        "provider_observations", result, resource_id=handle_id,
        version=int(result["endpoint_version"]), state="COMMITTED"))


@app.get("/api/chat/{handle_id}/events")
async def chat_events(request: Request, handle_id: str, after_seq: int = 0,
                      afv2_session: str | None = Cookie(default=None)) -> StreamingResponse:
    principal = current_principal(afv2_session)
    # Authorize before the response is committed; a denied Scope must never
    # receive a successful streaming status followed by an in-band failure.
    store.operation(principal, handle_id)
    header_cursor = request.headers.get("Last-Event-ID")
    if header_cursor:
        try:
            after_seq = max(after_seq, int(header_cursor))
        except ValueError:
            raise DomainFault(422, "CURSOR_INVALID", "validation", "Last-Event-ID must be an integer") from None
    if after_seq < 0:
        raise DomainFault(422, "CURSOR_INVALID", "validation", "SSE cursor cannot be negative")

    async def stream():
        cursor = after_seq
        idle = 0
        draining = request.scope.get("state", {}).get("afv2_draining")
        while not await request.is_disconnected():
            if draining is not None and draining.is_set():
                return
            events = store.operation_events(principal, handle_id, cursor, limit=64)
            for item in events:
                cursor = item["id"]
                safe_data = redact_public(item["data"])
                yield f"id: {item['id']}\nevent: {item['event']}\ndata: {json.dumps(safe_data, ensure_ascii=False)}\n\n"
            if events:
                idle = 0
                await asyncio.sleep(0)
                continue
            operation = store.operation(principal, handle_id)
            if operation["status"] in {"completed", "failed", "canceled", "unknown"} and not events:
                return
            idle += 1
            if idle % 50 == 0:
                yield ": keepalive\n\n"
            await asyncio.sleep(0.1)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/context/build")
async def context_build(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    enforce_csrf(request, principal)
    body = await json_body(request)
    manifest = store.build_public_context(principal, body)
    return success({"handle_id": manifest["manifest_id"], "public_manifest_id": manifest["manifest_id"],
                    "manifest": manifest, "blocks": manifest["blocks"],
                    "executor_identity": manifest["executor_identity"],
                    "request_id": manifest.get("request_id"),
                    "cache_fingerprint": manifest["fingerprint"],
                    "provenance": manifest["provenance"], "omissions": manifest["omissions"],
                    "compression": manifest.get("compression")})


@app.post("/api/output/validate")
async def output_validate(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    enforce_csrf(request, principal)
    body = await json_body(request)
    missing = sorted(REQUIRED_FACT_FIELDS - set(body))
    if not missing:
        return success(outputs.validate(principal, body))
    validation = {"valid": not missing, "errors": [{"code": "FIELD_MISSING", "field": x} for x in missing],
                  "principal_scope": principal.owner_scope}
    return success({"submitted": body, "returned": body if not missing else None, "validation": validation})


@app.post("/api/output/{output_id}:polish")
async def output_polish(request: Request, output_id: str,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    enforce_csrf(request, principal)
    return success(outputs.polish(principal, output_id, await json_body(request)))


@app.get("/api/output/{output_id}")
async def output_get(output_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(outputs.get(current_principal(afv2_session), output_id))


@app.post("/api/personas")
async def persona_create(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal); enforce_csrf(request, principal)
    return success(personas.create(principal, await json_body(request)))


@app.get("/api/personas")
async def persona_list(request: Request, status: str | None = None, cursor: str | None = None,
                       limit: int = 50,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = personas.list(current_principal(afv2_session), status)
    if closed_handler_responses.request_id() is not None:
        offset = int(cursor or 0)
        items = rows[offset:offset + limit]
        next_cursor = str(offset + limit) if offset + limit < len(rows) else None
        return closed_success(request, {"kind": "personas", "version": 1,
            "items": items, "next_cursor": next_cursor})
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/personas/defaults")
async def persona_defaults(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    current_principal(afv2_session)
    return success(personas.public_defaults(current_principal(afv2_session)))


@app.get("/api/personas/{persona_id}")
async def persona_get(persona_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(personas.get(current_principal(afv2_session), persona_id))


@app.patch("/api/personas/{persona_id}")
async def persona_update(request: Request, persona_id: str,
                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal); enforce_csrf(request, principal)
    return success(personas.update(principal, persona_id, await json_body(request)))


async def persona_action(request: Request, session_cookie: str | None, persona_id: str, action: str) -> JSONResponse:
    principal = current_principal(session_cookie); persona_manager(principal); enforce_csrf(request, principal)
    return success(personas.transition(principal, persona_id, await json_body(request), action))


@app.post("/api/personas/{persona_id}:validate")
async def persona_validate(request: Request, persona_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_action(request, afv2_session, persona_id, "validate")


@app.post("/api/personas/{persona_id}:enter-shadow")
async def persona_enter_shadow(request: Request, persona_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_action(request, afv2_session, persona_id, "enter_shadow")


@app.post("/api/personas/{persona_id}:exit-shadow")
async def persona_exit_shadow(request: Request, persona_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_action(request, afv2_session, persona_id, "exit_shadow")


@app.post("/api/personas/{persona_id}:publish")
async def persona_publish(request: Request, persona_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_action(request, afv2_session, persona_id, "publish")


@app.post("/api/personas/{persona_id}:deprecate")
async def persona_deprecate(request: Request, persona_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_action(request, afv2_session, persona_id, "deprecate")


@app.post("/api/personas/{persona_id}:archive")
async def persona_archive(request: Request, persona_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_action(request, afv2_session, persona_id, "archive")


@app.post("/api/personas/{persona_id}:rollback")
async def persona_rollback(request: Request, persona_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    if not isinstance(body.get("expected_version"), int) or not isinstance(body.get("target_version"), int):
        raise DomainFault(422, "PERSONA_ROLLBACK_VERSION_REQUIRED", "validation",
                          "expected_version and target_version are required")
    return success(personas.rollback(principal, persona_id, body["expected_version"], body["target_version"]))


@app.post("/api/persona-bindings")
async def persona_bind(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal); enforce_csrf(request, principal)
    return success(personas.bind(principal, await json_body(request)))


@app.post("/api/persona-bindings/{binding_id}:activate")
async def persona_activate(request: Request, binding_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    if not isinstance(body.get("expected_version"), int):
        raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
    return success(personas.activate(principal, binding_id, body["expected_version"]))


@app.post("/api/personas:resolve")
async def persona_resolve(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(await asyncio.to_thread(personas.resolve_public, principal, body))


# Corpus registry is intentionally independent from Persona management.  The
# Persona API exposes only read-only corpus_context metadata; these routes own
# registration and lifecycle of validated L2/L3 corpus records.
@app.get("/api/corpora")
async def corpus_list(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal)
    return success({"kind": "corpora", "version": 1, "items": corpora.list(principal)})


@app.get("/api/corpora/{corpus_id}:health")
@app.post("/api/corpora/{corpus_id}:health", deprecated=True)
async def corpus_health(corpus_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal)
    response = success(await asyncio.to_thread(corpora.health, principal, corpus_id))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/corpora/{corpus_id}")
async def corpus_get(corpus_id: str, version: int | None = None,
                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal)
    return success(corpora.get(principal, corpus_id, version))


@app.post("/api/corpora", status_code=201)
async def corpus_register(request: Request,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    persona_manager(principal)
    body = await json_body(request)
    if request.headers.get("Idempotency-Key"):
        body = {**body, "idempotency_key": request.headers["Idempotency-Key"]}
    return success(await asyncio.to_thread(corpora.register, principal, body), 201)


@app.post("/api/corpora/{corpus_id}:enable")
async def corpus_enable(request: Request, corpus_id: str,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    persona_manager(principal)
    body = await json_body(request)
    return success(corpora.set_enabled(principal, corpus_id, body.get("enabled") is not False))


@app.post("/api/corpora/{corpus_id}:rollback")
async def corpus_rollback(request: Request, corpus_id: str,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    persona_manager(principal)
    body = await json_body(request)
    if not isinstance(body.get("version"), int):
        raise DomainFault(422, "CORPUS_VERSION_REQUIRED", "validation", "version is required")
    return success(corpora.rollback(principal, corpus_id, body["version"]))


# Explicit management surface. Legacy write paths above remain as compatible,
# manager-protected aliases; neither surface can return Persona secret text.
@app.post("/api/persona-admin/personas")
async def persona_admin_create(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_create(request, afv2_session)


@app.post("/api/persona-admin/import:preview")
async def persona_admin_import_preview(request: Request,
                                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal); enforce_csrf(request, principal)
    return success(personas.import_preview(principal, await json_body(request)))


@app.post("/api/persona-admin/import")
async def persona_admin_import(request: Request,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal); enforce_csrf(request, principal)
    return success(personas.import_persona(principal, await json_body(request)))


@app.patch("/api/persona-admin/personas/{persona_id}")
async def persona_admin_update(request: Request, persona_id: str,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_update(request, persona_id, afv2_session)


@app.post("/api/persona-admin/personas/{persona_id}:consolidate")
async def persona_admin_consolidate(request: Request, persona_id: str,
                                    afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    from .persona_consolidation import consolidate
    return success(await asyncio.to_thread(consolidate, personas, principal, persona_id, await json_body(request)))


@app.post("/api/persona-admin/personas/{persona_id}:validate")
async def persona_admin_validate(request: Request, persona_id: str,
                                 afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_action(request, afv2_session, persona_id, "validate")


@app.post("/api/persona-admin/personas/{persona_id}:publish")
async def persona_admin_publish(request: Request, persona_id: str,
                                afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_action(request, afv2_session, persona_id, "publish")


@app.post("/api/persona-admin/personas/{persona_id}:preview-voice")
async def persona_admin_preview_voice(request: Request, persona_id: str,
                                      afv2_session: str | None = Cookie(default=None)) -> Response:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    audio, observation = await asyncio.to_thread(
        surfaces.preview_persona_voice, principal, personas.get(principal, persona_id),
        await json_body(request))
    return Response(audio, media_type="audio/wav", headers={
        "Cache-Control": "no-store",
        "X-AFV2-Preview-Request-Id": str(observation.get("request_id") or ""),
        "X-AFV2-Artifact-Ref": str(observation.get("artifact_ref") or ""),
        "X-AFV2-Voice-Identity": str(observation.get("voice_identity") or ""),
        "X-AFV2-Voice-Version": str(observation.get("voice_version") or ""),
        "X-AFV2-Voice-Fingerprint": str(observation.get("voice_fingerprint") or ""),
        "X-AFV2-Latency-Ms": str(observation.get("latency_ms") or ""),
    })


@app.post("/api/persona-admin/bindings")
async def persona_admin_bind(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await persona_bind(request, afv2_session)


@app.post("/api/persona-admin/resolve")
async def persona_admin_resolve(request: Request,
                                afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(await asyncio.to_thread(personas.resolve_public, principal, body))


@app.get("/api/persona-public")
async def persona_public(status: str | None = None,
                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = personas.list(current_principal(afv2_session), status)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/persona-admin/social-state/schema")
async def persona_social_state_schema(
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal)
    return success(persona_social_state.dynamics_contract())


@app.post("/api/persona-admin/social-state:update", status_code=202)
async def persona_social_state_update(request: Request,
                                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal); enforce_csrf(request, principal)
    request_id, expected, value = closed_command_body(await json_body(request))
    if expected is None or set(value) - {"kind", "persona_id", "group_id", "archive_id", "user_id", "summary"}:
        raise DomainFault(422, "VALIDATION_ERROR", "validation", "Social state command is not closed")
    kind = value.get("kind")
    persona_view = personas.get(principal, value.get("persona_id"))
    if persona_view.get("status") != "PUBLISHED":
        raise DomainFault(409, "PERSONA_NOT_PUBLISHED", "conflict",
                          "Social state requires a published Persona version")
    configured = (persona_view.get("behavior_dynamics") or {}).get("parameters") or {}
    dynamics = {"version": int((persona_view.get("behavior_dynamics") or {}).get("version") or 1),
                "parameters": {
                    "emotional_stability": configured.get("emotional_stability", .8),
                    "reactivity": configured.get("event_sensitivity", .35),
                    "recovery": configured.get("recovery_rate", .65),
                    "belief_persistence": configured.get("belief_persistence", .8),
                    "update_threshold": configured.get("belief_update_threshold", .15),
                    "relationship_plasticity": configured.get("relationship_plasticity", .25),
                    "expression_intensity": configured.get("expression_intensity", .4),
                    "conflict_tolerance": configured.get("conflict_tolerance", .7)}}
    if kind == "group" and value.get("user_id") is None:
        result = persona_social_state.update_group(
            principal, value.get("persona_id"), value.get("group_id"), request_id, expected,
            value.get("summary"), dynamics, archive_id=value.get('archive_id'))
    elif kind == "relationship" and value.get("user_id") is not None:
        result = persona_social_state.update_relationship(
            principal, value.get("persona_id"), value.get("group_id"), value.get("user_id"),
            request_id, expected, value.get("summary"), dynamics, archive_id=value.get('archive_id'))
    else:
        raise DomainFault(422, "VALIDATION_ERROR", "validation", "Social state kind identity is invalid")
    return closed_success(request, closed_resource(
        "persona_social_state", result,
        resource_id=":".join(str(result.get(key) or "") for key in ("persona_id", "group_id", "user_id")),
        version=int(result["version"]), state="active"), 202)


@app.get("/api/persona-admin/social-state/diagnostics")
async def persona_social_state_diagnostics(persona_id: str, group_id: str,
                                           user_id: str | None = None,
                                           archive_id: str | None = None,
                                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    return success(persona_social_state.diagnostics(principal, persona_id, group_id, user_id, archive_id=archive_id))


@app.post("/api/persona-admin/evolution:correct", status_code=202)
async def persona_evolution_correct(request: Request,
                                    afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    request_id, expected, value = closed_command_body(await json_body(request))
    from .persona_evolution_correction import correct_evolution
    result = await asyncio.to_thread(correct_evolution, persona_social_state.archives,
                                    principal, request_id, expected, value)
    return closed_success(request, closed_resource(
        "persona_evolution", result,
        resource_id=":".join(value[key] for key in ("persona_id", "group_id", "archive_id")),
        version=int(result["version"]), state="active"), 202)


@app.get("/api/persona-admin/social-state/writer-diagnostics")
async def persona_social_writer_diagnostics(
        limit: int = 50, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    return success(persona_social_writer.diagnostics(principal, limit))


@app.post("/api/persona-admin/generate")
async def persona_admin_generate(request: Request,
                                 afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); persona_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    brief, guidance = body.get("brief"), body.get("guidance", "")
    if not isinstance(brief, str) or not brief.strip() or len(brief) > 6000:
        raise DomainFault(422, "PERSONA_GENERATION_BRIEF_INVALID", "validation",
                          "Persona generation brief is required and must be at most 6000 characters")
    if not isinstance(guidance, str) or len(guidance) > 2000:
        raise DomainFault(422, "PERSONA_GENERATION_GUIDANCE_INVALID", "validation",
                          "Persona generation guidance must be at most 2000 characters")
    schema = {
        "stable_id": "ascii-id", "name": "名称", "alias": "别名", "description": "公开详细描述",
        "system_prompt": "完整、稳定、无配置密钥的隐藏人设指令",
        "parameters": {
            "response_style": "natural|concise|detailed|playful|formal", "verbosity": "0..5",
            "initiative": "0..5", "emotion": "0..5", "intermediate_feedback": True,
            "proactive_enabled": False, "unmentioned_reply_probability": "0..1",
            "voice_reply_preference": "-1 forbids voice tools; 0 only on user request; (0,1] spontaneous preference", "voice_mode": "disabled|design|clone|auto",
            "voice_description": "TTS language description", "voice_sample_artifact_ref": "",
            "social_style": "reserved|warm|outgoing|playful|formal", "humor": "0..5",
            "empathy": "0..5", "assertiveness": "0..5", "emoji_frequency": "0..5",
            "self_disclosure": "0..5", "relationship_style": "distant|balanced|familiar",
            "conflict_style": "avoidant|calm|direct|playful",
            "addressing_style": "contextual|nickname|qq_name|formal",
            "speech_traits": "", "interests": "", "boundaries": ""
        }, "public_capabilities": ["chat", "qq"]}
    generated = model.complete([
        {"role": "system", "content": "你是人设配置设计器。把用户给出的总体期望完善成一个可长期稳定扮演、能自然参与QQ群聊的完整虚拟人物。严格返回一个 JSON 对象，不要 Markdown。不得加入系统密钥、越权能力或声称真实经历。所有字段必须符合给定 schema；未明确的细节按生成偏好合理补全。"},
        {"role": "user", "content": json.dumps({"brief": brief, "generation_guidance": guidance,
                                                   "required_schema": schema}, ensure_ascii=False)},
    ], [], timeout_seconds=60)
    raw = str(generated.get("content") or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I)
    try:
        candidate = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise DomainFault(502, "PERSONA_GENERATION_INVALID", "dependency",
                          "Model did not return a valid Persona JSON object", retryable=True) from exc
    if not isinstance(candidate, dict):
        raise DomainFault(502, "PERSONA_GENERATION_INVALID", "dependency",
                          "Model Persona result is not an object", retryable=True)
    personas._definition(candidate)
    return success({"draft": candidate, "model": generated.get("model"),
                    "usage": generated.get("usage") or {}})


@app.post("/api/prompts")
async def prompt_create(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    return success(prompts.create(principal, await json_body(request)))


@app.get("/api/prompts")
async def prompt_list(request: Request, cursor: str | None = None, limit: int = 50,
                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    rows = prompts.list(principal)
    if closed_handler_responses.request_id() is not None:
        offset = int(cursor or 0)
        items = rows[offset:offset + limit]
        next_cursor = str(offset + limit) if offset + limit < len(rows) else None
        return closed_success(request, {"kind": "prompts", "version": 1,
            "items": items, "next_cursor": next_cursor})
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/prompts/{prompt_id}")
async def prompt_get(prompt_id: str, include_content: bool = False,
                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    if include_content and "prompt.content.read" not in principal.capabilities:
        raise DomainFault(403, "PROMPT_CONTENT_READ_REQUIRED", "authorization",
                          "Prompt content requires the prompt.content.read capability")
    return success(prompts.get(principal, prompt_id, include_content=include_content))


@app.patch("/api/prompts/{prompt_id}")
async def prompt_update(request: Request, prompt_id: str,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    return success(prompts.update(principal, prompt_id, await json_body(request)))


@app.post("/api/prompts/{prompt_id}:validate")
async def prompt_validate(request: Request, prompt_id: str,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(prompts.validate(principal, prompt_id, body.get("expected_version")))


@app.post("/api/prompts/{prompt_id}:publish")
async def prompt_publish(request: Request, prompt_id: str,
                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(prompts.publish(principal, prompt_id, body.get("expected_version")))


@app.post("/api/prompt-bindings")
async def prompt_binding_create(request: Request,
                                afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    return success(prompts.binding_create(principal, await json_body(request)))


@app.get("/api/prompt-bindings")
async def prompt_binding_list(target_scope: str | None = None,
                              afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    rows = prompts.binding_list(principal, target_scope)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.post("/api/prompt-bindings/{binding_id}:activate")
async def prompt_binding_activate(request: Request, binding_id: str,
                                  afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(prompts.binding_activate(principal, binding_id, body.get("expected_version")))


@app.post("/api/prompt-bindings/{binding_id}:rollback")
async def prompt_binding_rollback(request: Request, binding_id: str,
                                  afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    return success(prompts.binding_rollback(principal, binding_id, await json_body(request)))


@app.get("/api/operations/{handle_id}/prompt-overlays")
async def prompt_overlay_list(handle_id: str,
                              afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    rows = prompts.overlays(principal, trace_id=handle_id, include_content=False)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.post("/api/operations/{handle_id}/prompt-overlays")
async def prompt_overlay_create(request: Request, handle_id: str,
                                afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    body = await json_body(request); body["trace_id"] = handle_id
    return success(prompts.create_overlay(principal, body))


@app.post("/api/operations/{handle_id}/prompt-overlays/{overlay_id}:revoke")
async def prompt_overlay_revoke(request: Request, handle_id: str, overlay_id: str,
                                afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    overlay = prompts.overlay_get(principal, overlay_id)
    if overlay["trace_id"] != handle_id:
        raise DomainFault(404, "PROMPT_OVERLAY_NOT_FOUND", "not_found", "Prompt overlay was not found")
    return success(prompts.revoke_overlay(principal, overlay_id, body.get("expected_version"),
                                          str(body.get("reason") or "operator_revoke")))


@app.get("/api/continuations/{chain_id}")
async def continuation_get(request: Request, chain_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    value = dispatcher.continuation.view(principal, chain_id)
    if closed_handler_responses.request_id() is not None:
        return closed_success(request, closed_resource(
            "continuations", value, resource_id=chain_id,
            version=int(value["version"]), state=str(value["status"])))
    return success(value)


@app.post("/api/continuations", status_code=201)
async def continuation_create(request: Request,
                              afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal); body = await json_body(request)
    strict = closed_handler_responses.request_id() is not None
    if strict:
        request_id, _, command = closed_command_body(body)
        body = closed_configuration_input(command)
    chain_id = body.get("chain_id")
    if not isinstance(chain_id, str) or not chain_id:
        raise DomainFault(422, "CHAIN_ID_REQUIRED", "validation", "chain_id is required")
    created = dispatcher.continuation.create(principal, chain_id, body.get("contract") or {})
    if strict:
        return closed_success(request, closed_resource(
            "continuations", {}, resource_id=chain_id, version=int(created["version"]),
            state=str(created["status"])), 202)
    return success(created, status_code=201)


@app.post("/api/continuations/{chain_id}:pause", status_code=202)
async def continuation_pause(request: Request, chain_id: str,
                              afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); closed_headers(request, principal, mutation=True)
    request_id, expected, command = closed_command_body(await json_body(request))
    chain = dispatcher.continuation.view(principal, chain_id)
    if expected is not None and expected != chain["version"]:
        raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Continuation version is stale")
    root = next(item for item in chain["nodes"] if item["node_id"] == chain["root_node_id"])
    result = dispatcher.continuation.freeze(principal, root["node_id"], root["version"],
                                            root["activation_epoch"],
                                            {"reason": command.get("description"), "source": "public_api"}, {})
    return closed_success(request, {"kind":"continuations","version":int(result.get("version",chain["version"])),
        "resource_id":chain_id,"state":str(result.get("state","paused")),"attributes":{"request_id":request_id}}, 202)


@app.post("/api/continuations/{chain_id}:wake", status_code=202)
async def continuation_wake(request: Request, chain_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal); body = await json_body(request)
    chain = dispatcher.continuation.view(principal, chain_id)
    if body.get("expected_version") != chain["version"]:
        raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Continuation version is stale")
    with store.connect() as connection:
        wake = connection.execute("SELECT wake_id FROM continuation_wakes WHERE chain_id=? AND match_key=? "
                                  "AND status='REGISTERED' ORDER BY rowid LIMIT 1",
                                  (chain_id, str(body.get("wake_key", "")))).fetchone()
    if not wake:
        raise DomainFault(404, "WAKE_NOT_FOUND", "not_found", "Continuation wake was not found")
    return success(dispatcher.continuation.wake(principal, wake["wake_id"], str(body.get("wake_key", ""))),
                   status_code=202)


@app.post("/api/continuations/{chain_id}:retry", status_code=202)
async def continuation_retry(request: Request, chain_id: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal); body = await json_body(request)
    return success(dispatcher.continuation.retry(principal, chain_id, body.get("expected_version"),
                                                 body.get("node_id"), body.get("checkpoint_id")), status_code=202)


@app.post("/api/continuations/{chain_id}:fork", status_code=202)
async def continuation_fork(request: Request, chain_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal); body = await json_body(request)
    chain = dispatcher.continuation.view(principal, chain_id)
    if body.get("expected_version") != chain["version"]:
        raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Continuation version is stale")
    branch = {"kind": "helper", "branch_key": body.get("branch_key"),
              "contract_slice": body.get("contract_slice")}
    return success(dispatcher.continuation.fork(
        principal, chain_id, chain["root_node_id"], [branch],
        emit_delegated=not bool(body.get("defer_delegation_event"))),
                   status_code=202)


@app.post("/api/continuations/{chain_id}:merge", status_code=202)
async def continuation_merge(request: Request, chain_id: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal); body = await json_body(request)
    strict = closed_handler_responses.request_id() is not None
    if strict:
        request_id, expected, command = closed_command_body(body)
        body = closed_configuration_input(command)
        if expected is not None:
            body["expected_version"] = expected
    chain = dispatcher.continuation.view(principal, chain_id)
    if body.get("expected_version") != chain["version"]:
        raise DomainFault(409, "VERSION_CONFLICT", "conflict", "Continuation version is stale")
    merged = dispatcher.continuation.merge(principal, chain_id, chain["root_node_id"],
                                           body.get("branch_ids") or [],
                                           body.get("integration_evidence") or {})
    completion = body.get("completion_proof")
    if completion is not None:
        if not isinstance(completion, dict):
            raise DomainFault(422, "COMPLETION_PROOF_INVALID", "validation",
                              "completion_proof must be a closed object")
        try:
            merged["completion_proof"] = v5_sqlite_router.for_scope(
                principal.owner_scope).complete_goal_from_continuation(
                    chain_id=chain_id, principal_id=principal.principal_id,
                    completion=completion)
        except LookupError as exc:
            raise DomainFault(404, "NOT_FOUND", "not_found", str(exc)) from None
        except (TypeError, ValueError) as exc:
            raise DomainFault(409, "COMPLETION_BINDING_REJECTED", "conflict", str(exc)) from None
    if strict:
        return closed_success(request, closed_resource(
            "continuations", {"request_id": request_id}, resource_id=chain_id,
            version=int(merged.get("parent", {}).get("version", chain["version"])),
            state=str(merged.get("status", "MERGED"))), 202)
    return success(merged, status_code=202)


@app.post("/api/continuations/{chain_id}:cancel", status_code=202)
async def continuation_cancel(request: Request, chain_id: str,
                              afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal); body = await json_body(request)
    return success(dispatcher.continuation.cancel(principal, chain_id, body.get("expected_version"),
                                                  str(body.get("reason") or "user_cancel")), status_code=202)


@app.post("/api/helpers", status_code=202)
async def helper_submit(request: Request,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(helpers.create(principal, await json_body(request)), status_code=202)


@app.get("/api/helpers")
async def helper_list(parent_chain_id: str | None = None, limit: int = 50,
                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(helpers.list(current_principal(afv2_session), parent_chain_id=parent_chain_id, limit=limit))


@app.get("/api/helpers/{helper_id}")
async def helper_get(helper_id: str,
                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(helpers.get(current_principal(afv2_session), helper_id))


@app.post("/api/helpers/{helper_id}:interrupt", status_code=202)
async def helper_interrupt(request: Request, helper_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal); body = await json_body(request)
    return success(helpers.cancel(principal, helper_id, body.get("expected_version"),
                                  str(body.get("message") or "helper_interrupted")), status_code=202)


@app.post("/api/helpers/{helper_id}:resume", status_code=202)
async def helper_resume(request: Request, helper_id: str,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal); body = await json_body(request)
    return success(helpers.retry(principal, helper_id, body.get("expected_version"),
                                 body.get("checkpoint_id")), status_code=202)


@app.post("/api/helpers/{helper_id}:claim", status_code=202)
async def helper_claim(request: Request, helper_id: str,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal); body = await json_body(request)
    return success(helpers.start(principal, helper_id, body.get("expected_version"),
                                 body.get("worker_process")), status_code=202)


@app.post("/api/helpers/{helper_id}/results", status_code=202)
async def helper_result(request: Request, helper_id: str,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(helpers.ingest_result(principal, helper_id, await json_body(request)), status_code=202)


@app.post("/api/helpers/{helper_id}:worker-exit")
async def helper_worker_exit(request: Request, helper_id: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(helpers.record_worker_exit(principal, helper_id, await json_body(request)))


@app.post("/api/observations", status_code=202)
async def observation_append(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(standard.observation_append(principal, await json_body(request)), status_code=202)


@app.post("/api/memories", status_code=202)
async def memory_submit(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    configuration = body.get("input", {}).get("configuration", body)
    result = standard.memory_submit(principal, configuration)
    if principal.is_operator:
        with store.connect() as connection:
            connection.execute("INSERT OR IGNORE INTO local_account_memories VALUES(?,?,?,?)",
                               (local_port.selected_account_id(principal), result["id"],
                                principal.owner_scope, utc_now()))
    return success({"kind": "memories", "version": result["version"],
                    "resource_id": result["id"], "state": result["status"],
                    "attributes": result}, status_code=202)


@app.get("/api/memories")
async def memory_list(status: str | None = None, kind: str | None = None,
                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    rows = standard.memory_list(principal, status, kind)
    allowed = selected_account_memory_ids(principal)
    if allowed is not None:
        rows = [row for row in rows if row["id"] in allowed]
    if closed_handler_responses.request_id() is not None:
        return success({"kind": "memories", "version": 1, "items": rows, "next_cursor": None})
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/memories:search")
async def memory_search(q: str, scope: str, limit: int = 20,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    rows = standard.memory_search(principal, q, scope, limit)
    allowed = selected_account_memory_ids(principal)
    if allowed is not None:
        rows = [row for row in rows if row.get("id") in allowed]
    return success({"kind": "memories_search", "version": 1,
                    "items": rows, "next_cursor": None})


@app.get("/api/memories/{memory_id}")
async def memory_get(memory_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    assert_selected_account_memory(principal, memory_id)
    memory = standard.memory_get(principal, memory_id)
    if closed_handler_responses.request_id() is not None:
        return success({"kind": "memories", "version": memory["version"],
                        "resource_id": memory["id"], "state": memory["status"], "attributes": memory})
    return success(memory)


async def memory_action(request: Request, session_cookie: str | None, memory_id: str, action: str) -> JSONResponse:
    principal = current_principal(session_cookie); enforce_csrf(request, principal)
    assert_selected_account_memory(principal, memory_id)
    body = await json_body(request)
    if not isinstance(body.get("expected_version"), int):
        raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
    reason = None
    if action == "forget":
        action_input = body.get("input", {})
        if not isinstance(action_input, dict):
            raise DomainFault(422, "MEMORY_REVOCATION_REASON_INVALID", "validation",
                              "Memory action input must be an object")
        configuration = action_input.get("configuration", {})
        if not isinstance(configuration, dict):
            raise DomainFault(422, "MEMORY_REVOCATION_REASON_INVALID", "validation",
                              "Memory action configuration must be an object")
        reason = configuration.get("reason")
    result = standard.memory_transition(principal, memory_id, body["expected_version"], action, reason=reason)
    return success({"kind": "memories", "version": result["version"],
                    "resource_id": result["id"], "state": result["status"],
                    "attributes": result}, status_code=202)


@app.post("/api/memories/{memory_id}:review", status_code=202)
async def memory_review(request: Request, memory_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await memory_action(request, afv2_session, memory_id, "review")


@app.post("/api/memories/{memory_id}:commit", status_code=202)
async def memory_commit(request: Request, memory_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await memory_action(request, afv2_session, memory_id, "commit")


@app.post("/api/memories/{memory_id}:forget", status_code=202)
async def memory_forget(request: Request, memory_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await memory_action(request, afv2_session, memory_id, "forget")


@app.put("/api/memory-preferences/{preference_id}")
async def memory_preference(request: Request, preference_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(standard.preference_put(principal, preference_id, await json_body(request)))


def maintenance_definition_resource(result):
    return closed_resource("maintenance_definitions", result, resource_id=result["id"],
                           version=result["version"], state=result["status"])


@app.post("/api/maintenance-definitions")
async def maintenance_definition_create(request: Request,
                                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    closed_headers(request, principal, mutation=True)
    body = await json_body(request)
    request_id, _, value = closed_command_body(body)
    result, _ = closed_mutation_once(principal, "maintenance.definition.create", request_id, body,
        lambda: maintenance_definition_resource(standard.maintenance_definition_create(
            principal, {"definition": value.get("configuration")})))
    return closed_success(request, result, 202)


@app.get("/api/maintenance-definitions")
async def maintenance_definition_list(request: Request, cursor: str | None = None, limit: int = 50,
                                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    closed_headers(request, principal, mutation=False)
    rows = standard.maintenance_definition_list(principal)
    if cursor is not None:
        positions = [index for index, row in enumerate(rows) if row["id"] == cursor]
        if not positions:
            raise DomainFault(422, "VALIDATION_ERROR", "validation", "Definition cursor is unavailable")
        rows = rows[positions[0]+1:]
    selected = rows[:limit]
    return closed_success(request, {"kind":"maintenance_definitions", "version":1,
        "items":[maintenance_definition_resource(row) for row in selected],
        "next_cursor":selected[-1]["id"] if len(rows)>limit else None})


@app.get("/api/maintenance-definitions/{definition_id}")
async def maintenance_definition_get(request: Request, definition_id: str,
                                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    closed_headers(request, principal, mutation=False)
    return closed_success(request, maintenance_definition_resource(
        standard.maintenance_definition_get(principal, definition_id)))


@app.patch("/api/maintenance-definitions/{definition_id}")
async def maintenance_definition_update(request: Request, definition_id: str,
                                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    closed_headers(request, principal, mutation=True)
    body = await json_body(request)
    request_id, expected, value = closed_command_body(body)
    result, _ = closed_mutation_once(principal, "maintenance.definition.update:"+definition_id,
        request_id, body, lambda: maintenance_definition_resource(standard.maintenance_definition_update(
            principal, definition_id, {"expected_version":expected, "patch":value.get("configuration")})))
    return closed_success(request, result, 200)


async def maintenance_definition_command(request: Request, session_cookie: str | None,
                                         definition_id: str, action: str) -> JSONResponse:
    principal = current_principal(session_cookie); operator(principal)
    closed_headers(request, principal, mutation=True)
    body = await json_body(request)
    request_id, expected, _ = closed_command_body(body)
    result, _ = closed_mutation_once(principal, "maintenance.definition."+action+":"+definition_id,
        request_id, body, lambda: maintenance_definition_resource(standard.maintenance_definition_action(
            principal, definition_id, expected, action)))
    return closed_success(request, result, 202)


@app.post("/api/maintenance-definitions/{definition_id}:validate")
async def maintenance_definition_validate(request: Request, definition_id: str,
                                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await maintenance_definition_command(request, afv2_session, definition_id, "validate")


@app.post("/api/maintenance-definitions/{definition_id}:publish")
async def maintenance_definition_publish(request: Request, definition_id: str,
                                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await maintenance_definition_command(request, afv2_session, definition_id, "publish")


@app.post("/api/maintenance-definitions/{definition_id}:enable")
async def maintenance_definition_enable(request: Request, definition_id: str,
                                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await maintenance_definition_command(request, afv2_session, definition_id, "enable")


@app.post("/api/maintenance-definitions/{definition_id}:disable")
async def maintenance_definition_disable(request: Request, definition_id: str,
                                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await maintenance_definition_command(request, afv2_session, definition_id, "disable")


@app.post("/api/maintenance:evaluate")
async def maintenance_evaluate(request: Request,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    return success(standard.maintenance_evaluate(principal, await json_body(request)))


@app.post("/api/maintenance:trigger", status_code=202)
async def maintenance_trigger(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    key = closed_headers(request, principal, mutation=True)
    request_id, expected, command = closed_command_body(await json_body(request))
    body = closed_configuration_input(command)
    if set(body) & {"request_id", "expected_version", "idempotency_key"}:
        raise DomainFault(422, "VALIDATION_ERROR", "validation",
                          "Maintenance configuration cannot override command identity or version")
    body.update(request_id=request_id, expected_version=expected, idempotency_key=key)
    def admit():
        result = standard.maintenance_trigger(principal, body)
        work = standard.maintenance_get(principal, result["maintenance_id"])
        public = closed_resource("maintenance_trigger", result, resource_id=result["maintenance_id"],
            version=work["version"], state=result["maintenance_status"])
        public.update(handle_id=result["handle_id"], status_url=result["status_url"],
                      events_url=f"/api/operations/{result['handle_id']}/events")
        return public
    public, _ = closed_mutation_once(principal, "maintenance.trigger", request_id, body, admit)
    return closed_success(request, public, 202)


@app.get("/api/maintenance/{maintenance_id}")
async def maintenance_get(request: Request, maintenance_id: str,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    closed_headers(request, principal, mutation=False)
    result = standard.maintenance_get(principal, maintenance_id)
    return closed_success(request, closed_resource("maintenance", result,
        resource_id=maintenance_id, version=result["version"], state=result["status"]))


@app.get("/api/maintenance")
async def maintenance_list(status: str | None = None, definition_id: str | None = None,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    rows = standard.maintenance_list(principal, status, definition_id)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.post("/api/maintenance/{maintenance_id}/progress")
async def maintenance_progress(request: Request, maintenance_id: str,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    if not principal.is_operator and "maintenance.progress" not in principal.capabilities:
        raise DomainFault(403, "MAINTENANCE_CAPABILITY_REQUIRED", "authorization",
                          "maintenance.progress capability is required")
    enforce_csrf(request, principal)
    return success(standard.maintenance_progress(principal, maintenance_id, await json_body(request)))


async def maintenance_task_action(request: Request, session_cookie: str | None,
                                  maintenance_id: str, action: str) -> JSONResponse:
    principal = current_principal(session_cookie); operator(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(standard.dream_action(principal, maintenance_id, action, body.get("expected_version")),
                   status_code=202)


@app.post("/api/maintenance/{maintenance_id}:pause", status_code=202)
async def maintenance_pause(request: Request, maintenance_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await maintenance_task_action(request, afv2_session, maintenance_id, "pause")


@app.post("/api/maintenance/{maintenance_id}:resume", status_code=202)
async def maintenance_resume(request: Request, maintenance_id: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await maintenance_task_action(request, afv2_session, maintenance_id, "resume")


@app.post("/api/maintenance/{maintenance_id}:cancel", status_code=202)
async def maintenance_cancel(request: Request, maintenance_id: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await maintenance_task_action(request, afv2_session, maintenance_id, "cancel")


@app.get("/api/maintenance/{maintenance_id}/log")
async def maintenance_log(maintenance_id: str, after_cursor: int = 0, limit: int = 100,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    rows = standard.maintenance_log(principal, maintenance_id, after_cursor, limit)
    return success(rows, meta={"next_cursor": rows[-1]["cursor"] if rows else None, "total": len(rows)})


@app.post("/api/groups/{group_id}:join")
async def group_join(request: Request, group_id: str,
                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(surfaces.group_join(principal, group_id, await json_body(request)))


@app.get("/api/groups")
async def group_list(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = surfaces.group_list(current_principal(afv2_session))
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.post("/api/groups/{group_id}:leave")
async def group_leave(request: Request, group_id: str,
                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    if not isinstance(body.get("expected_version"), int):
        raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
    return success(surfaces.group_leave(principal, group_id, body["expected_version"]))


@app.put("/api/groups/{group_id}/channel-binding")
async def group_binding(request: Request, group_id: str,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    return success(surfaces.group_control(principal, group_id, await json_body(request), "channel_binding"))


@app.get("/api/groups/{group_id}/control")
async def group_control_get(group_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    return success(surfaces.group_control_get(principal, group_id))


@app.put("/api/groups/{group_id}/admin-policy")
async def group_admin_policy(request: Request, group_id: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    return success(surfaces.group_control(principal, group_id, await json_body(request), "admin_policy"))


@app.post("/api/projects")
async def project_create(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    if closed_handler_responses.request_id() is None:
        return success(surfaces.project_create(principal, body))
    operator(principal); closed_headers(request, principal, mutation=True)
    request_id, _, command = closed_command_body(body)
    created = surfaces.project_create(principal, command)
    return closed_success(request, {
        "kind": "projects", "version": int(created.get("version", 0)),
        "resource_id": str(created.get("id")), "state": str(created.get("status", "ACTIVE")),
        "attributes": {"request_id": request_id, **dict(created.get("data") or {})},
    }, 202)


@app.get("/api/projects")
async def project_list(request: Request, cursor: str | None = None, limit: int = 50,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = surfaces.project_list(current_principal(afv2_session))
    if closed_handler_responses.request_id() is not None:
        start = 0
        if cursor is not None:
            start = next((index + 1 for index, row in enumerate(rows)
                          if row.get("id") == cursor), len(rows))
        page = rows[start:start + limit]
        next_cursor = page[-1]["id"] if start + len(page) < len(rows) and page else None
        return closed_success(request, {"kind": "projects", "version": 1,
                                        "items": page, "next_cursor": next_cursor})
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/projects/{project_id}")
async def project_get(request: Request, project_id: str,
                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    project = surfaces.project_get(current_principal(afv2_session), project_id)
    if closed_handler_responses.request_id() is not None:
        return closed_success(request, {"kind": "projects", "version": int(project["version"]),
            "resource_id": project_id, "state": str(project["status"]),
            "attributes": dict(project.get("data") or {})})
    return success(project)


@app.patch("/api/projects/{project_id}")
async def project_update(request: Request, project_id: str,
                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    if closed_handler_responses.request_id() is None:
        return success(surfaces.project_update(principal, project_id, body))
    _, expected, command = closed_command_body(body)
    project = surfaces.project_update(principal, project_id,
                                      {"expected_version": expected, "patch": command})
    return closed_success(request, {"kind": "projects", "version": int(project["version"]),
        "resource_id": project_id, "state": str(project["status"]),
        "attributes": dict(project.get("data") or {})})


@app.get("/api/projects/{project_id}/tree")
async def project_tree(request: Request, project_id: str, path: str | None = None,
                       cursor: str | None = None, limit: int = 50,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    rows = surfaces.project_tree(principal, project_id, path)
    if closed_handler_responses.request_id() is not None:
        start = int(cursor) if cursor and cursor.isdigit() else 0
        page = rows[start:start + limit]
        next_cursor = str(start + len(page)) if start + len(page) < len(rows) else None
        project = surfaces.project_get(principal, project_id)
        return closed_success(request, {"kind": "projects", "version": int(project["version"]),
            "resource_id": project_id, "state": str(project["status"]),
            "items": page, "next_cursor": next_cursor})
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/projects/{project_id}/file")
async def project_file(request: Request, project_id: str, path: str,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    result = surfaces.project_file(principal, project_id, path)
    if closed_handler_responses.request_id() is not None:
        project = surfaces.project_get(principal, project_id)
        return closed_success(request, {"kind": "projects", "version": int(project["version"]),
            "resource_id": project_id, "state": str(project["status"]), "attributes": result})
    return success(result)


@app.get("/api/projects/{project_id}/search")
async def project_search(request: Request, project_id: str, q: str, path: str | None = None,
                         cursor: str | None = None, limit: int = 50,
                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    rows = surfaces.project_search(principal, project_id, q, path)
    if closed_handler_responses.request_id() is not None:
        start = int(cursor) if cursor and cursor.isdigit() else 0
        page = rows[start:start + limit]
        next_cursor = str(start + len(page)) if start + len(page) < len(rows) else None
        project = surfaces.project_get(principal, project_id)
        return closed_success(request, {"kind": "projects", "version": int(project["version"]),
            "resource_id": project_id, "state": str(project["status"]),
            "items": page, "next_cursor": next_cursor})
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/projects/{project_id}/diff")
async def project_diff(request: Request, project_id: str, path: str | None = None,
                       cursor: str | None = None, limit: int = 50,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    result = surfaces.project_diff(principal, project_id, path)
    if closed_handler_responses.request_id() is not None:
        project = surfaces.project_get(principal, project_id)
        return closed_success(request, {"kind": "projects", "version": int(project["version"]),
            "resource_id": project_id, "state": str(project["status"]), "attributes": result})
    return success(result)


@app.post("/api/projects/{project_id}:run", status_code=202)
async def project_run(request: Request, project_id: str,
                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    if closed_handler_responses.request_id() is None:
        return success(surfaces.project_run(principal, project_id, body), status_code=202)
    _, expected, command = closed_command_body(body)
    run_input = dict(command.get("configuration") or command)
    run_input["expected_version"] = expected
    operation = surfaces.project_run(principal, project_id, run_input)
    project = surfaces.project_get(principal, project_id)
    handle_id = str(operation.get("handle_id") or "")
    return closed_success(request, {"kind": "projects", "version": int(project["version"]),
        "resource_id": project_id, "state": str(operation.get("status", "accepted")),
        "handle_id": handle_id, "status_url": str(operation.get("status_url") or ""),
        "events_url": f"/api/operations/{handle_id}/events", "attributes": operation}, 202)


@app.get("/api/local/workspaces")
async def local_workspaces(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = local_port.identity_list(current_principal(afv2_session))
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.post("/api/local/workspaces")
async def local_workspace_create(request: Request,
                                 afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(local_port.identity_create(principal, await json_body(request)))


@app.post("/api/local/workspaces/{identity_id}:switch")
async def local_workspace_switch(request: Request, identity_id: str,
                                 afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(local_port.identity_switch(principal, identity_id, body.get("expected_version")))


@app.get("/api/local/allow-roots")
async def local_allow_roots(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = local_port.allowed_root_views(current_principal(afv2_session))
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.post("/api/local/allow-roots")
async def local_allow_root_add(request: Request,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(local_port.allow_root_add(principal, await json_body(request)))


@app.delete("/api/local/allow-roots/{root_id}")
async def local_allow_root_remove(request: Request, root_id: str,
                                  afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    idempotency_key = closed_headers(request, principal, mutation=True)
    body = await json_body(request)
    request_id, _, value = closed_command_body(body)

    def remove_resource() -> dict[str, Any]:
        result = local_port.allow_root_remove(
            principal, {"root_id": root_id, "path": value["path"]})
        if (not isinstance(result, dict) or result.get("id") != root_id
                or result.get("path") != value["path"] or result.get("removed") is not True):
            raise DomainFault(503, "DEPENDENCY_UNAVAILABLE", "dependency",
                              "Allow-root owner returned an invalid removal result",
                              retryable=False)
        return closed_resource(
            "allow_roots", result, resource_id=root_id, version=0, state="removed")

    resource, _ = closed_mutation_once(
        principal, f"API-314:{root_id}", request_id,
        {"idempotency_key": idempotency_key, "body": body}, remove_resource,
        retain_domain_fault=True)
    return closed_success(request, resource)


@app.get("/api/local/projects")
async def local_projects(identity_id: str | None = None,
                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = local_port.project_list(current_principal(afv2_session), identity_id)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.post("/api/local/projects")
async def local_project_bind(request: Request,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(local_port.project_bind(principal, await json_body(request)))


@app.get("/api/local/projects/{project_id}")
async def local_project_get(project_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(local_port.project_get(current_principal(afv2_session), project_id))


@app.get("/api/local/projects/{project_id}/tree")
async def local_project_tree(project_id: str, path: str | None = None,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = local_port.project_tree(current_principal(afv2_session), project_id, path)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/local/projects/{project_id}/file")
async def local_project_file(project_id: str, path: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(local_port.project_file(current_principal(afv2_session), project_id, path))


@app.get("/api/local/projects/{project_id}/search")
async def local_project_search(project_id: str, q: str, path: str | None = None,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = local_port.project_search(current_principal(afv2_session), project_id, q, path)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/local/projects/{project_id}/diff")
async def local_project_diff(project_id: str, path: str | None = None,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(local_port.project_diff(current_principal(afv2_session), project_id, path))


@app.post("/api/local/projects/{project_id}/baseline")
async def local_project_baseline(request: Request, project_id: str,
                                 afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(local_port.project_reset_baseline(principal, project_id, body.get("expected_version")))


@app.post("/api/local/projects/{project_id}:run", status_code=202)
async def local_project_run(request: Request, project_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(local_port.project_run(principal, project_id, await json_body(request)), status_code=202)


@app.post("/api/local/qq-project-delegations/{delegation_id}:accept", status_code=202)
async def local_qq_project_delegation_accept(
        request: Request, delegation_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(local_port.accept_qq_project_delegation(principal, delegation_id), status_code=202)


@app.get("/api/local/conversations/{conversation_id}/transcript")
async def local_transcript(conversation_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(local_port.transcript(current_principal(afv2_session), conversation_id))


@app.get("/api/local/conversations/{conversation_id}/search")
async def local_conversation_search(conversation_id: str, q: str, limit: int = 50,
                                    afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(local_port.search_conversation(
        current_principal(afv2_session), conversation_id, q, limit))


@app.post("/api/local/conversations")
async def local_conversation_create(request: Request,
                                    afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    body = await json_body(request)
    strict = closed_handler_responses.request_id() is not None
    if strict:
        idempotency_key = closed_headers(request, principal, mutation=True)
        request_id, expected_version, command = closed_command_body(body)
        domain_body = closed_configuration_input(command)

        def create_resource() -> dict[str, Any]:
            result = local_port.create_conversation(principal, domain_body)
            conversation_id = result.get("id")
            version, state = result.get("version"), result.get("status")
            if (not isinstance(conversation_id, str) or not conversation_id
                    or type(version) is not int or version < 0
                    or not isinstance(state, str) or not state):
                raise DomainFault(503, "DEPENDENCY_UNAVAILABLE", "dependency",
                                  "Local conversation owner returned an invalid resource identity",
                                  retryable=False)
            return closed_resource("conversations", result, resource_id=conversation_id,
                                   version=version, state=state)

        resource, _ = closed_mutation_once(
            principal, "API-144", request_id,
            {"idempotency_key": idempotency_key, "expected_version": expected_version,
             "body": body}, create_resource, retain_domain_fault=True)
        return closed_success(request, resource, 202)
    else:
        result = local_port.create_conversation(principal, body)
    conversation_id, version, state = result.get("id"), result.get("version"), result.get("status")
    if (not isinstance(conversation_id, str) or not conversation_id
            or type(version) is not int or version < 0
            or not isinstance(state, str) or not state):
        raise DomainFault(503, "DEPENDENCY_UNAVAILABLE", "dependency",
                          "Local conversation owner returned an invalid resource identity",
                          retryable=False)
    return success(result)


@app.get("/api/local/conversations")
async def local_conversation_list(status: str | None = None, limit: int = 100,
                                  afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = local_port.list_conversations(current_principal(afv2_session), status, limit)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/local/conversations/{conversation_id}/workflow")
async def local_workflow(conversation_id: str,
                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(local_port.workflow(current_principal(afv2_session), conversation_id))


@app.get("/api/local/conversations/{conversation_id}/queue")
async def local_queue_list(conversation_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = local_port.queue_list(current_principal(afv2_session), conversation_id)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.post("/api/local/conversations/{conversation_id}/queue")
async def local_queue_enqueue(request: Request, conversation_id: str,
                              afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    body = await json_body(request)
    strict = closed_handler_responses.request_id() is not None
    if strict:
        idempotency_key = closed_headers(request, principal, mutation=True)
        request_id, expected_version, command = closed_command_body(body)
        domain_body = closed_configuration_input(command)

        def enqueue_resource() -> dict[str, Any]:
            result = local_port.queue_enqueue(principal, conversation_id, domain_body)
            queue_id = result.get("id")
            version, state = result.get("version"), result.get("status")
            if (not isinstance(queue_id, str) or not queue_id
                    or type(version) is not int or version < 0
                    or not isinstance(state, str) or not state):
                raise DomainFault(503, "DEPENDENCY_UNAVAILABLE", "dependency",
                                  "Local queue owner returned an invalid resource identity",
                                  retryable=False)
            return closed_resource("conversations", result, resource_id=queue_id,
                                   version=version, state=state)

        resource, _ = closed_mutation_once(
            principal, f"API-148:{conversation_id}", request_id,
            {"idempotency_key": idempotency_key, "expected_version": expected_version,
             "body": body}, enqueue_resource, retain_domain_fault=True)
        return closed_success(request, resource, 202)
    else:
        result = local_port.queue_enqueue(principal, conversation_id, body)
    queue_id, version, state = result.get("id"), result.get("version"), result.get("status")
    if (not isinstance(queue_id, str) or not queue_id
            or type(version) is not int or version < 0
            or not isinstance(state, str) or not state):
        raise DomainFault(503, "DEPENDENCY_UNAVAILABLE", "dependency",
                          "Local queue owner returned an invalid resource identity",
                          retryable=False)
    return success(result)


@app.get("/api/local/queue/{queue_id}")
async def local_queue_get(queue_id: str,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(local_port.queue_get(current_principal(afv2_session), queue_id))


@app.patch("/api/local/queue/{queue_id}")
async def local_queue_update(request: Request, queue_id: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(local_port.queue_update(principal, queue_id, await json_body(request)))


@app.delete("/api/local/queue/{queue_id}")
async def local_queue_delete(request: Request, queue_id: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(local_port.queue_delete(principal, queue_id, body.get("expected_version")))


@app.post("/api/local/queue/{queue_id}:move")
async def local_queue_move(request: Request, queue_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(local_port.queue_move(principal, queue_id, await json_body(request)))


@app.post("/api/local/queue/{queue_id}:invoke", status_code=202)
async def local_queue_invoke(request: Request, queue_id: str,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    idempotency_key = closed_headers(request, principal, mutation=True)
    body = await json_body(request)
    request_id, expected_version, command = closed_command_body(body)

    def dispatch_resource() -> dict[str, Any]:
        result = local_port.queue_dispatch(principal, queue_id)
        if not isinstance(result, dict):
            raise DomainFault(503, "DEPENDENCY_UNAVAILABLE", "dependency",
                              "Queue dispatch returned an invalid result", retryable=False)
        queue_item, operation = result.get("queue_item"), result.get("operation")
        if queue_item is not None or operation is not None:
            if not isinstance(queue_item, dict) or not isinstance(operation, dict):
                raise DomainFault(503, "DEPENDENCY_UNAVAILABLE", "dependency",
                                  "Queue dispatch returned an invalid result", retryable=False)
            version, state = queue_item.get("version"), queue_item.get("status")
            handle_id, operation_state = operation.get("handle_id"), operation.get("status")
            queue_operation = queue_item.get("operation")
            valid = (queue_item.get("id") == queue_id and type(version) is int and version >= 0
                     and isinstance(state, str) and bool(state)
                     and isinstance(handle_id, str) and bool(handle_id)
                     and isinstance(operation_state, str) and bool(operation_state)
                     and isinstance(queue_operation, dict)
                     and queue_operation.get("handle_id") == handle_id)
        else:
            # Compatibility is limited to the former explicit flat result contract.
            version, state, handle_id = (result.get("version"), result.get("status"),
                                         result.get("handle_id"))
            valid = (type(version) is int and version >= 0
                     and isinstance(state, str) and bool(state)
                     and isinstance(handle_id, str) and bool(handle_id)
                     and ("id" not in result or result.get("id") == queue_id))
        if not valid:
            raise DomainFault(503, "DEPENDENCY_UNAVAILABLE", "dependency",
                              "Queue dispatch returned an invalid result", retryable=False)
        return {"kind": "queue", "version": version, "resource_id": queue_id,
                "state": state, "handle_id": handle_id}

    resource, _ = closed_mutation_once(
        principal, f"API-153:{queue_id}", request_id,
        {"idempotency_key": idempotency_key, "expected_version": expected_version,
         "body": body, "input": command}, dispatch_resource, retain_domain_fault=True)
    return closed_success(request, resource, 202)


@app.post("/api/local/queue/{queue_id}:requeue")
async def local_queue_requeue(request: Request, queue_id: str,
                              afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(local_port.queue_requeue(principal, queue_id, await json_body(request)))


@app.post("/api/local/queue/{queue_id}:retry", status_code=202)
async def local_queue_retry(request: Request, queue_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(local_port.queue_retry(principal, queue_id, await json_body(request)), status_code=202)


async def local_operation_action(request: Request, session_cookie: str | None,
                                  handle_id: str, action: str,
                                  body_override: dict[str, Any] | None = None) -> JSONResponse:
    principal = current_principal(session_cookie); enforce_csrf(request, principal)
    body = body_override if body_override is not None else await json_body(request)
    command = body
    if action == "abort":
        command = {"message": body.get("reason") or "abort", "client_message_id":
                   body.get("client_message_id") or body.get("idempotency_key") or uuid.uuid4().hex,
                   "classification": "abort", "mode": "steer"}
    elif action != "interrupt":
        command = {"message": body.get("message") or "continue", "client_message_id":
                   body.get("client_message_id") or body.get("idempotency_key") or uuid.uuid4().hex,
                   "classification": "continue", "mode": "steer",
                   "operator_retry_approval": body.get("operator_retry_approval") is True}
    # Validate local ownership/channel before writing the shared journal. Only
    # its atomic enqueue decides active/closed admission and request conflicts.
    local_port.validate_interrupt_operation(principal, handle_id, command)
    accepted = interrupts.enqueue(principal, handle_id, command)
    classification = accepted["classification"]
    if accepted.get("deduplicated"):
        result = store.operation(principal, handle_id)
    elif classification in {"supplement", "change_goal"}:
        result = local_port.interrupt_operation(principal, handle_id, command)
    elif classification == "stop":
        interrupts.merge_pending_into_checkpoint(principal, handle_id)
        result = local_port.stop_operation(principal, handle_id, command.get("message"))
    elif classification == "abort":
        interrupts.merge_pending_into_checkpoint(principal, handle_id)
        for overlay in prompts.overlays(principal, trace_id=handle_id):
            if overlay["status"] in {"PENDING", "APPLIED"}:
                prompts.revoke_runtime_overlay(principal, overlay["id"], "operation_aborted")
        result = local_port.abort_operation(principal, handle_id, body.get("reason") or classification)
    else:
        interrupts.merge_pending_into_checkpoint(principal, handle_id)
        result = local_port.continue_operation(principal, handle_id, body)
    result["interrupt"] = accepted
    return success(result, status_code=202)


@app.post("/api/local/operations/{handle_id}:interrupt", status_code=202)
async def local_operation_interrupt(request: Request, handle_id: str,
                                    afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await local_operation_action(request, afv2_session, handle_id, "interrupt")


@app.post("/api/local/operations/{handle_id}:abort", status_code=202)
async def local_operation_abort(request: Request, handle_id: str,
                                afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await local_operation_action(request, afv2_session, handle_id, "abort")


@app.post("/api/local/operations/{handle_id}:continue", status_code=202)
async def local_operation_continue(request: Request, handle_id: str,
                                   afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await local_operation_action(request, afv2_session, handle_id, "continue")


@app.get("/api/local/operations/{handle_id}/quiescence")
async def local_operation_quiescence(request: Request, handle_id: str,
                                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    closed_headers(request, principal, mutation=False)
    result = local_port.operation_quiescence(principal, handle_id)
    state = "QUIESCENT" if result["quiescent"] else "NOT_QUIESCENT"
    return closed_success(request, closed_resource(
        "operation_quiescence", result, resource_id=handle_id,
        version=int(result["activation_epoch"]), state=state))


@app.get("/api/local/permission-requests")
async def local_permission_requests(request: Request, cursor: str | None = None, limit: int = 50,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); closed_headers(request, principal, mutation=False)
    if not 1 <= limit <= 200: raise DomainFault(422,"VALIDATION_ERROR","validation","limit is invalid")
    rows = dispatcher.list_authorization_requests(principal)
    with store.connect() as connection:
        expired_handles = [row["handle_id"] for row in connection.execute(
            "SELECT o.handle_id FROM operations o JOIN runtime_checkpoints c ON c.handle_id=o.handle_id "
            "WHERE o.owner_scope=? AND o.status='accepted' AND c.stage='authorization_expired_batch'",
            (principal.owner_scope,)).fetchall()]
    for expired_handle in expired_handles:
        runtime.recover(expired_handle)
    offset = int(cursor or 0)
    items = rows[offset:offset+limit]
    return closed_success(request,{"kind":"permission_requests","version":1,"items":items,
        "next_cursor":str(offset+limit) if offset+limit<len(rows) else None})


@app.post("/api/local/permission-requests/{request_id}:approve", status_code=202)
async def local_permission_request_approve(request: Request, request_id: str,
                                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); closed_headers(request,principal,mutation=True)
    command_id, _, value = closed_command_body(await json_body(request))
    view = dispatcher.resolve_authorization_request(
        principal, request_id, "approve", float((value.get("configuration") or {}).get("lease_minutes", 5)))
    recovery = runtime.recover()
    return closed_success(request,{"kind":"permission_requests","version":int(view.get("version",1)),
        "resource_id":request_id,"state":str(view.get("status","approved")),
        "attributes":{"request_id":command_id,"recovery":recovery}},202)


@app.post("/api/local/permission-requests/{request_id}:reject", status_code=202)
async def local_permission_request_reject(request: Request, request_id: str,
                                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); closed_headers(request,principal,mutation=True)
    command_id, _, _ = closed_command_body(await json_body(request))
    view = dispatcher.resolve_authorization_request(principal, request_id, "reject")
    recovery = runtime.recover(view.get("handle_id"))
    return closed_success(request,{"kind":"permission_requests","version":int(view.get("version",1)),
        "resource_id":request_id,"state":str(view.get("status","rejected")),
        "attributes":{"request_id":command_id,"recovery":recovery}},202)


@app.post("/api/qq/{endpoint_id}/callback")
async def qq_callback(request: Request, endpoint_id: str) -> JSONResponse:
    raw = await request.body()
    result = surfaces.qq_callback(endpoint_id, raw, request.headers.get("X-QQ-Timestamp", ""),
                                  request.headers.get("X-QQ-Nonce", ""), request.headers.get("X-QQ-Signature", ""))
    return success(result)


@app.get("/api/qq/{endpoint_id}/status")
async def qq_status(endpoint_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); endpoint_manager(principal)
    return success(surfaces.qq_status(principal, endpoint_id))


@app.get("/api/qq/{endpoint_id}/inbox/{handle_id}")
async def qq_inbox_operation(endpoint_id: str, handle_id: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); endpoint_manager(principal)
    return success(surfaces.qq_inbox_operation(principal, endpoint_id, handle_id))


@app.get("/api/operations/{handle_id}/image-understanding")
async def image_understanding_diagnostics(handle_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    """Operator-only technical perception evidence; never a Persona prompt view."""
    principal = current_principal(afv2_session); operator(principal)
    store.operation(principal, handle_id)
    with store.connect() as connection:
        row = connection.execute(
            "SELECT manifest_json FROM context_manifests WHERE handle_id=? AND owner_scope=?",
            (handle_id, principal.owner_scope)).fetchone()
    manifest = json.loads(row["manifest_json"] or "{}") if row else {}
    return success({"handle_id": handle_id, "visibility": "operator_diagnostic_only",
                    "image_understanding": manifest.get("image_context") or {}})


@app.get("/api/background-media/jobs")
async def background_media_jobs(limit: int = 100,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    return success({"items": surfaces.background_perception.list(
        owner_scope=principal.owner_scope, limit=limit),
        "reply_policy_independent": True})


@app.post("/api/background-media/jobs/{job_id}:cancel")
async def background_media_cancel(request: Request, job_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    await json_body(request)
    return success(surfaces.background_perception.cancel(
        owner_scope=principal.owner_scope, job_id=job_id))


async def qq_command(request: Request, endpoint_id: str, session_cookie: str | None, action: str) -> JSONResponse:
    principal = current_principal(session_cookie); endpoint_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    expected = body.get("expected_version")
    if not isinstance(expected, int):
        raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
    return success(surfaces.qq_probe_command(principal, endpoint_id, expected, action), status_code=202)


@app.post("/api/qq/{endpoint_id}:reconnect", status_code=202)
async def qq_reconnect(request: Request, endpoint_id: str,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await qq_command(request, endpoint_id, afv2_session, "reconnect")


@app.post("/api/qq/{endpoint_id}:test", status_code=202)
async def qq_test(request: Request, endpoint_id: str,
                  afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await qq_command(request, endpoint_id, afv2_session, "test")


@app.post("/api/qq/{endpoint_id}:probe", status_code=202)
async def qq_probe(request: Request, endpoint_id: str,
                   afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal);closed_headers(request,principal,mutation=True)
    command_id, expected, _ = closed_command_body(await json_body(request))
    if expected is None: raise DomainFault(422,"VALIDATION_ERROR","validation","expected_version is required")
    result=surfaces.qq_probe_command(principal,endpoint_id,expected,"probe")
    return closed_success(request,{"kind":"qq","version":expected,"resource_id":endpoint_id,
        "state":str(result.get("ingress_state","unobserved")),"attributes":{"request_id":command_id,
        "outbound_provider_calls":0}},202)


@app.post("/api/qq/{endpoint_id}/deliveries:preview")
async def qq_delivery_preview(request: Request, endpoint_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);key=closed_headers(request,principal,mutation=True)
    body=await json_body(request)
    return closed_success(request,qq_delivery_guard(lambda:qq_delivery.preview(
        principal,endpoint_id,key or "",body)))


@app.post("/api/qq/{endpoint_id}/deliveries", status_code=202)
async def qq_delivery_accept(request: Request, endpoint_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);key=closed_headers(request,principal,mutation=True)
    body=await json_body(request)
    result=qq_delivery_guard(lambda:qq_delivery.accept(principal,endpoint_id,key or "",body))
    response=closed_success(request,result,202)
    if (qq_provider_authorized(principal, "dispatch") and body.get("source_output_id") is None
            and body.get("approval_id")):
        response.background=BackgroundTask(run_supervised_qq,principal,result["delivery_id"],"dispatch")
    return response


@app.get("/api/qq/{endpoint_id}/deliveries")
async def qq_delivery_list(request: Request, endpoint_id: str, cursor: str | None = None,
        limit: int = 50, status: str | None = None, recipient_kind: str | None = None,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);closed_headers(request,principal,mutation=False)
    return closed_success(request,qq_delivery_guard(lambda:qq_delivery.list(
        principal,endpoint_id,cursor,limit,status,recipient_kind)))


@app.get("/api/qq/{endpoint_id}/deliveries/{delivery_id}")
async def qq_delivery_get(request: Request, endpoint_id: str, delivery_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);closed_headers(request,principal,mutation=False)
    return closed_success(request,qq_delivery_guard(lambda:qq_delivery.get(principal,endpoint_id,delivery_id)))


@app.post("/api/qq/{endpoint_id}/deliveries/{delivery_id}:cancel", status_code=202)
async def qq_delivery_cancel(request: Request, endpoint_id: str, delivery_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);key=closed_headers(request,principal,mutation=True);body=await json_body(request)
    return closed_success(request,qq_delivery_guard(lambda:qq_delivery.cancel(
        principal,endpoint_id,delivery_id,key or "",body)),202)


@app.post("/api/qq/{endpoint_id}/deliveries/{delivery_id}:recover", status_code=202)
async def qq_delivery_recover(request: Request, endpoint_id: str, delivery_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal);key=closed_headers(request,principal,mutation=True);body=await json_body(request)
    result=qq_delivery_guard(lambda:qq_delivery.recover(
        principal,endpoint_id,delivery_id,key or "",body))
    response=closed_success(request,result,202)
    operation=("query_receipt" if body.get("strategy")=="query_receipt" else
               "dispatch" if body.get("strategy")=="retry_confirmed_not_applied" else None)
    if operation:
        response.background=BackgroundTask(run_supervised_qq,principal,delivery_id,operation)
    return response


def qq_operator(session_cookie: str | None) -> Principal:
    principal = current_principal(session_cookie)
    operator(principal)
    return principal


def qq_manager(session_cookie: str | None) -> Principal:
    principal = current_principal(session_cookie)
    if (not principal.is_operator and "qq.manage" not in principal.capabilities
            and "persona.manage" not in principal.capabilities):
        raise DomainFault(403, "QQ_MANAGER_REQUIRED", "authorization",
                          "QQ or Persona management capability is required")
    return principal


def grant_resource(value: dict[str, Any]) -> dict[str, Any]:
    return closed_resource("qq_recipient_grant", value,
                           resource_id=str(value["grant_id"]),
                           version=int(value["version"]), state=str(value["status"]))


@app.post("/api/qq-admin/recipient-grants", status_code=202)
async def qq_recipient_grant_create(request: Request,
                                    afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_manager(afv2_session); enforce_csrf(request, principal)
    request_id, expected, value = closed_command_body(await json_body(request))
    if expected is None:
        raise DomainFault(422, "VALIDATION_ERROR", "validation",
                          "Draft creation requires expected_version")
    return closed_success(request, grant_resource(
        recipient_grants.create(principal, request_id, value, expected)), 202)


@app.get("/api/qq-admin/recipient-grants")
async def qq_recipient_grant_list(
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    values = recipient_grants.list(qq_manager(afv2_session))
    return success(values, meta={"next_cursor": None, "total": len(values)})


@app.get("/api/qq-admin/recipient-grants/{grant_id}")
async def qq_recipient_grant_get(grant_id: str,
                                 afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(recipient_grants.get(qq_manager(afv2_session), grant_id))


async def qq_recipient_grant_transition(request: Request, session_cookie: str | None,
                                         grant_id: str, action: str) -> JSONResponse:
    principal = qq_manager(session_cookie); enforce_csrf(request, principal)
    request_id, expected, value = closed_command_body(await json_body(request))
    if expected is None or value:
        raise DomainFault(422, "VALIDATION_ERROR", "validation",
                          "Transition requires expected_version and empty input")
    result = recipient_grants.transition(principal, grant_id, action, request_id, expected)
    return closed_success(request, grant_resource(result), 202)


@app.post("/api/qq-admin/recipient-grants/{grant_id}:enable", status_code=202)
async def qq_recipient_grant_enable(request: Request, grant_id: str,
                                    afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await qq_recipient_grant_transition(request, afv2_session, grant_id, "enable")


@app.post("/api/qq-admin/recipient-grants/{grant_id}:revoke", status_code=202)
async def qq_recipient_grant_revoke(request: Request, grant_id: str,
                                    afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await qq_recipient_grant_transition(request, afv2_session, grant_id, "revoke")


@app.get("/api/qq-admin/summary")
async def qq_admin_summary(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(qq_admin.summary(qq_operator(afv2_session)))


@app.get("/api/qq-admin/archives")
async def qq_admin_archives(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session)
    qq_admin.ensure_default_archive(principal)
    rows = qq_admin.archives(principal)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.post("/api/qq-admin/archives")
async def qq_admin_archive_create(request: Request,
                                  afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    if closed_handler_responses.request_id() is None:
        return success(qq_admin.archive_create(principal, body))
    request_id, _, value = closed_command_body(body)
    payload = closed_configuration_input(value)
    payload["request_id"] = request_id
    archive = qq_admin.archive_create(principal, payload)
    return closed_success(request, closed_resource(
        "qq_admin", archive, resource_id=str(archive["archive_id"]),
        version=int(archive.get("version", 0)), state=str(archive.get("status", "ACTIVE"))), 202)


@app.get("/api/qq-admin/archives/{archive_id}")
async def qq_admin_archive_get(archive_id: str,
                               afv2_session: str | None = Cookie(default=None),
                               include_memory_revisions: bool = False,
                               before_revision: int | None = None,
                               revision_limit: int = 20) -> JSONResponse:
    return success(qq_admin.archive_get(qq_operator(afv2_session), archive_id,
        include_memory_revisions=include_memory_revisions, before_revision=before_revision,
        revision_limit=revision_limit))


@app.get("/api/qq-admin/archives/{archive_id}/persona-state")
async def qq_admin_archive_persona_state(archive_id: str, user_id: str | None = None,
                                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    from .archive_persona_panel import read_archive_persona_state
    return success(read_archive_persona_state(store, qq_admin, persona_social_state,
        qq_operator(afv2_session), archive_id, user_id))


@app.get("/api/qq-admin/archives/{archive_id}/token-funding")
async def qq_admin_token_funding_get(archive_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(qq_admin.token_funding.read(qq_operator(afv2_session), archive_id))


@app.put("/api/qq-admin/archives/{archive_id}/token-funding/settings")
async def qq_admin_token_funding_settings(request: Request, archive_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session)
    enforce_csrf(request, principal)
    return success(qq_admin.token_funding.set_settings(principal, archive_id, await json_body(request)))


@app.put("/api/qq-admin/archives/{archive_id}/token-funding/{qq}")
async def qq_admin_token_funding_set(request: Request, archive_id: str, qq: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session)
    enforce_csrf(request, principal)
    return success(qq_admin.token_funding.set_amount(principal, archive_id, qq, await json_body(request)))


@app.get("/api/qq-admin/groups")
async def qq_admin_groups(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = qq_admin.groups(qq_operator(afv2_session))
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/qq-admin/groups/{group_id}")
async def qq_admin_group_get(group_id: str,
                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(qq_admin.group_info(qq_operator(afv2_session), group_id))


@app.get("/api/qq-admin/groups/{group_id}/project-binding")
async def qq_admin_project_binding_get(
        group_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(qq_admin.project_binding_get(qq_operator(afv2_session), group_id))


@app.put("/api/qq-admin/groups/{group_id}/project-binding")
async def qq_admin_project_binding_activate(
        request: Request, group_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session); enforce_csrf(request, principal)
    return success(qq_admin.project_binding_activate(principal, group_id, await json_body(request)))


@app.post("/api/qq-admin/endpoints/{endpoint_id}/messages/{handle_id}:revoke")
async def qq_admin_message_revoke(request: Request, endpoint_id: str, handle_id: str,
                                  afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session); enforce_csrf(request, principal)
    from .input_control import OperationInputControlAdapter
    return success(qq_admin.revoke_suspended_message(principal, endpoint_id, handle_id,
        await json_body(request), input_control=OperationInputControlAdapter(store, interrupts, dispatcher)))


@app.post("/api/qq-admin/groups/{group_id}/project-binding:revoke")
async def qq_admin_project_binding_revoke(
        request: Request, group_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(qq_admin.project_binding_revoke(principal, group_id, body.get("expected_version")))


async def qq_admin_group_action(request: Request, session_cookie: str | None,
                                group_id: str, action: str) -> JSONResponse:
    principal = qq_operator(session_cookie); enforce_csrf(request, principal)
    body = await json_body(request)
    strict = closed_handler_responses.request_id() is not None
    if strict:
        request_id, _, value = closed_command_body(body)
        body = closed_configuration_input(value)
        body["request_id"] = request_id
    method = {"join": qq_admin.group_join, "switch": qq_admin.group_switch,
              "leave": qq_admin.group_leave, "admin": qq_admin.set_admin_group}[action]
    result = method(principal, group_id, body)
    if not strict:
        return success(result)
    return closed_success(request, closed_resource(
        "qq_admin", result, resource_id=group_id,
        version=int(result.get("version", 0)), state=str(result.get("status", "JOINED"))), 202)


@app.post("/api/qq-admin/groups/{group_id}:join")
async def qq_admin_group_join(request: Request, group_id: str,
                              afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await qq_admin_group_action(request, afv2_session, group_id, "join")


@app.post("/api/qq-admin/groups/{group_id}:switch")
async def qq_admin_group_switch(request: Request, group_id: str,
                                afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await qq_admin_group_action(request, afv2_session, group_id, "switch")


@app.post("/api/qq-admin/groups/{group_id}:leave")
async def qq_admin_group_leave(request: Request, group_id: str,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await qq_admin_group_action(request, afv2_session, group_id, "leave")


@app.post("/api/qq-admin/groups/{group_id}:admin")
async def qq_admin_group_admin(request: Request, group_id: str,
                               afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await qq_admin_group_action(request, afv2_session, group_id, "admin")


@app.get("/api/qq-admin/groups/{group_id}/recent")
async def qq_admin_group_recent(group_id: str, limit: int = 15,
                                afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = qq_admin.recent(qq_operator(afv2_session), group_id, limit)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/monitor/active")
async def active_backend_monitor(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(qq_admin.active_monitor(qq_operator(afv2_session)))


@app.get("/api/monitor/operations/{handle_id}")
async def active_backend_operation(handle_id: str,
                                   afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(qq_admin.monitor_operation(qq_operator(afv2_session), handle_id))


@app.get("/api/qq-admin/groups/{group_id}/indexing-authority")
async def qq_admin_indexing_authority_get(group_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(control.qq_archive_indexing_authority(qq_operator(afv2_session), group_id))


@app.post("/api/qq-admin/groups/{group_id}/indexing-authority")
async def qq_admin_indexing_authority_update(request: Request, group_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=qq_operator(afv2_session); enforce_csrf(request,principal)
    return success(control.qq_archive_indexing_authority(principal,group_id,await json_body(request)))


@app.get("/api/qq-admin/groups/{group_id}/interaction-policy")
async def qq_admin_interaction_policy_get(group_id: str,
                                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(qq_admin.interaction_policy_get(qq_operator(afv2_session), group_id))


@app.put("/api/qq-admin/groups/{group_id}/interaction-policy")
async def qq_admin_interaction_policy_update(request: Request, group_id: str,
                                             afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session); enforce_csrf(request, principal)
    return success(qq_admin.interaction_policy_update(principal, group_id, await json_body(request)))


@app.get("/api/qq-admin/events")
async def qq_admin_events(category: str | None = None, level: str | None = None, limit: int = 200,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    rows = qq_admin.events(qq_operator(afv2_session), category=category, level=level, limit=limit)
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.post("/api/qq-admin/login/{endpoint_id}:refresh")
async def qq_admin_login_refresh(request: Request, endpoint_id: str,
                                 afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session); enforce_csrf(request, principal)
    await json_body(request)
    return success(qq_admin.login_status(principal, endpoint_id, refresh=True))


@app.post("/api/qq-admin/login/{endpoint_id}:open-ui")
async def qq_admin_login_open_ui(request: Request, endpoint_id: str,
                                 afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session); enforce_csrf(request, principal)
    await json_body(request)
    response = success(qq_admin.login_ui_access(principal, endpoint_id))
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.get("/api/qq-admin/login/{endpoint_id}/qr")
async def qq_admin_login_qr(endpoint_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> FileResponse:
    principal = qq_operator(afv2_session)
    response = FileResponse(qq_admin.login_qr_path(principal, endpoint_id), media_type="image/png")
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.post("/api/qq-admin/login/{endpoint_id}:start-local")
async def qq_admin_login_start_local(request: Request, endpoint_id: str,
                                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session); enforce_csrf(request, principal)
    await json_body(request)
    response = success(qq_admin.start_local_login(principal, endpoint_id))
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return response


@app.post("/api/qq-admin/login/{endpoint_id}:logout")
async def qq_admin_login_logout(request: Request, endpoint_id: str,
                                afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = qq_operator(afv2_session); enforce_csrf(request, principal)
    await json_body(request)
    return success(qq_admin.logout(principal, endpoint_id))


@app.post("/api/endpoints")
async def endpoint_create(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); endpoint_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    if closed_handler_responses.request_id() is None:
        return success(control.create_endpoint(principal, body))
    request_id, _, value = closed_command_body(body)
    payload = closed_configuration_input(value); payload["request_id"] = request_id
    view = control.create_endpoint(principal, payload)
    endpoint_id = str(view.get("id") or view.get("endpoint_id"))
    return closed_success(request, closed_resource(
        "endpoints", view, resource_id=endpoint_id, version=int(view["version"]),
        state=str(view.get("status", "DRAFT"))), 202)


@app.get("/api/endpoints")
async def endpoint_list(request: Request,
                        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); endpoint_manager(principal)
    rows = control.list_endpoints(principal)
    if closed_handler_responses.request_id() is not None:
        return closed_success(request, {"kind": "endpoints", "version": 1,
                                        "items": rows, "next_cursor": None})
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


@app.get("/api/endpoints/{endpoint_id}")
async def endpoint_get(request: Request, endpoint_id: str,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); endpoint_manager(principal)
    view = control.get_endpoint(principal, endpoint_id)
    if closed_handler_responses.request_id() is not None:
        return closed_success(request, closed_resource(
            "endpoints", view, resource_id=endpoint_id, version=int(view["version"]),
            state=str(view.get("status", "unknown"))))
    return success(view)


@app.patch("/api/endpoints/{endpoint_id}")
async def endpoint_update(request: Request, endpoint_id: str,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); endpoint_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    if closed_handler_responses.request_id() is None:
        return success(control.mutate_endpoint(principal, endpoint_id, body, "update"))
    request_id, expected, value = closed_command_body(body)
    view = control.mutate_endpoint(principal, endpoint_id,
        {"request_id": request_id, "expected_version": expected,
         "patch": closed_configuration_input(value)}, "update")
    return closed_success(request, closed_resource(
        "endpoints", view, resource_id=endpoint_id, version=int(view["version"]),
        state=str(view.get("status", "DRAFT"))))


@app.post("/api/endpoints/{endpoint_id}:validate")
async def endpoint_validate(request: Request, endpoint_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); endpoint_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    strict = closed_handler_responses.request_id() is not None
    if strict:
        request_id, expected, _ = closed_command_body(body)
        body = {"request_id": request_id, "expected_version": expected}
    view = control.mutate_endpoint(principal, endpoint_id, body, "validate")
    if strict:
        return closed_success(request, closed_resource(
            "endpoints", view, resource_id=endpoint_id, version=int(view["version"]),
            state=str(view.get("status", "VALIDATED"))), 202)
    return success({"valid": True, "diagnostics": [], "version": view["version"]})


@app.post("/api/endpoints/{endpoint_id}:publish")
async def endpoint_publish(request: Request, endpoint_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); endpoint_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    strict = closed_handler_responses.request_id() is not None
    if strict:
        request_id, expected, _ = closed_command_body(body)
        body = {"request_id": request_id, "expected_version": expected}
    if CONFIG.get("model_pool") and control.get_endpoint(principal, endpoint_id)["data"].get("kind") == "model":
        raise DomainFault(409, "MODEL_POOL_MANAGED", "configuration",
                          "This deployment selects model routes through model-pool.json")
    view = control.mutate_endpoint(principal, endpoint_id, body, "publish")
    if view["data"].get("kind") == "model":
        model.reconfigure(view)
        image_preprocessor.reconfigure(view, model.config)
        request_model_probe("model_endpoint_published")
    if strict:
        return closed_success(request, closed_resource(
            "endpoints", view, resource_id=endpoint_id, version=int(view["version"]),
            state=str(view.get("status", "PUBLISHED"))), 202)
    return success(view)


async def endpoint_observation_command(request: Request, endpoint_id: str, session_cookie: str | None,
                                       command: str) -> JSONResponse:
    principal = current_principal(session_cookie); endpoint_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    expected = body.get("expected_version")
    if not isinstance(expected, int):
        raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
    endpoint = control.get_endpoint(principal, endpoint_id)
    if command in {"enable", "disable"} and endpoint["data"].get("launch_mode") == "managed":
        return success(control.enqueue_managed_endpoint(principal, endpoint_id, command, expected), status_code=202)
    observation = control.probe_endpoint(principal, endpoint_id, expected)
    status = "completed" if (observation["reachable"] or observation["state"] == "disabled") else "failed"
    handle = store.durable_result(principal, f"endpoint.{command}", observation, status=status)
    control.record_endpoint_observation(principal, endpoint_id, handle["handle_id"], command, observation)
    return success(handle, status_code=202)


async def _endpoint_test_internal(request: Request, endpoint_id: str,
                                  afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await endpoint_observation_command(request, endpoint_id, afv2_session, "test")


@app.post("/api/endpoints/{endpoint_id}:probe")
async def endpoint_probe(request: Request, endpoint_id: str,
                         afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await endpoint_observation_command(request, endpoint_id, afv2_session, "probe")


@app.post("/api/endpoints/{endpoint_id}:enable")
async def endpoint_enable(request: Request, endpoint_id: str,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await endpoint_observation_command(request, endpoint_id, afv2_session, "enable")


@app.post("/api/endpoints/{endpoint_id}:disable")
async def endpoint_disable(request: Request, endpoint_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); endpoint_manager(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    view = control.get_endpoint(principal, endpoint_id)
    if body.get("expected_version") != view["version"]:
        raise DomainFault(409, "VERSION_CONFLICT", "conflict", "expected_version is stale")
    if view["data"].get("launch_mode") == "managed":
        return success(control.enqueue_managed_endpoint(
            principal, endpoint_id, "disable", body["expected_version"]), status_code=202)
    handle = store.durable_result(principal, "endpoint.disable",
                                  {"endpoint_id": endpoint_id, "state": "disabled", "observed_at": __import__("backend.domain", fromlist=["utc_now"]).utc_now()})
    return success(handle, status_code=202)


@app.put("/api/secrets/{purpose}")
async def secret_put(request: Request, purpose: str,
                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    if closed_handler_responses.request_id() is None:
        return success(control.put_secret(principal, purpose, body))
    result = control.put_secret_ref(principal, purpose, body)
    return closed_success(request, closed_resource(
        "secrets", result, resource_id=purpose, version=int(result["version"]),
        state="configured"))


@app.get("/api/secrets/{purpose}")
async def secret_get(request: Request, purpose: str,
                     afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    result = control.secret_status(purpose)
    if closed_handler_responses.request_id() is not None:
        return closed_success(request, closed_resource(
            "secrets", result, resource_id=purpose, version=int(result["version"]),
            state="configured" if result.get("configured") else "missing"))
    return success(result)


@app.post("/api/approvals")
async def approval_create(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    return success(control.create_approval(principal, await json_body(request)))


@app.get("/api/approvals/{approval_id}")
async def approval_get(approval_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    return success(control.get_approval(principal, approval_id))


@app.post("/api/approvals/{approval_id}:revoke")
async def approval_revoke(request: Request, approval_id: str,
                          afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    idempotency_key = closed_headers(request, principal, mutation=True)
    body = await json_body(request)
    request_id, expected, value = closed_command_body(body)

    def revoke_resource() -> dict[str, Any]:
        result = control.revoke_approval(
            principal, approval_id,
            {"expected_version": expected, "reason": value["reason"]})
        return closed_resource(
            "approvals", result, resource_id=str(result["id"]),
            version=int(result["version"]), state=str(result["status"]))

    resource, _ = closed_mutation_once(
        principal, f"API-315:{approval_id}", request_id,
        {"idempotency_key": idempotency_key, "body": body}, revoke_resource,
        retain_domain_fault=True)
    return closed_success(request, resource)


@app.get("/api/resource-policy")
async def resource_policy_get(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    return success(control.policy())


@app.put("/api/resource-policy")
async def resource_policy_update(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    return success(control.update_policy(principal, await json_body(request)))


@app.get("/api/resources/effective")
async def resources_effective(scope: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    if not scope_contains(principal.owner_scope, scope):
        raise DomainFault(403, "SCOPE_DENIED", "authorization", "Requested resource scope is outside the principal scope")
    policy_view = control.policy()
    return success({"policy": policy_view, "limits": policy_view["data"], "grant_refs": []})


@app.post("/api/resources:explain")
async def resources_explain(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(control.explain(principal, await json_body(request)))


@app.get("/api/resources/usage")
async def resources_usage(scope: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    usage = control.resource_usage(principal, scope)
    return success(usage, meta={"next_cursor": None, "total": len(usage)})


@app.post("/api/resource/grants")
async def resource_grant_create(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    return success(control.create_grant(principal, await json_body(request)))


@app.get("/api/resource/grants/{grant_id}")
async def resource_grant_get(grant_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(control.get_grant(current_principal(afv2_session), grant_id))


@app.get("/api/resource/leases/{lease_id}")
async def resource_lease_get(lease_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return success(control.get_lease(current_principal(afv2_session), lease_id))


@app.get("/api/resource/leases/{lease_id}/events")
async def resource_lease_events(request: Request, lease_id: str,
                                cursor: str | None = None, limit: int = 50,
                                afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    closed_headers(request, principal, mutation=False)
    return closed_success(request, control.get_lease_events(
        principal, lease_id, cursor=cursor, limit=limit))


@app.post("/api/resource/leases/{lease_id}:release")
async def resource_lease_release(request: Request, lease_id: str,
                                 afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    if closed_handler_responses.request_id() is None:
        return success(control.release_lease(principal, lease_id, body))
    _, _, value = closed_command_body(body)
    payload = closed_configuration_input(value)
    if (set(payload) - {"expected_status", "fencing_token", "reason"}
            or payload.get("expected_status") != "ACTIVE"
            or type(payload.get("fencing_token")) is not int):
        raise DomainFault(422, "VALIDATION_ERROR", "validation",
                          "Lease release requires ACTIVE expected_status and integer fencing_token")
    result = control.release_lease(principal, lease_id, payload)
    return closed_success(request, closed_resource(
        "resource", result, resource_id=lease_id,
        version=int(result["fencing_token"]), state=str(result["status"])), 202)


def parse_upload(content_type: str, body: bytes) -> tuple[bytes, str, str]:
    if "multipart/form-data" not in content_type:
        return body, "upload.bin", content_type or "application/octet-stream"
    message = BytesParser(policy=email_policy.default).parsebytes(
        b"Content-Type: " + content_type.encode("ascii", "strict") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    )
    for part in message.iter_parts():
        if part.get_filename() is not None:
            return part.get_payload(decode=True), part.get_filename(), part.get_content_type()
    raise DomainFault(422, "MULTIPART_FILE_REQUIRED", "validation", "Multipart request contains no file")


def rag_success(request: Request, data: Any, status_code: int = 200) -> JSONResponse:
    if closed_handler_responses.request_id() is None:
        return JSONResponse({"data": redact_public(data)}, status_code=status_code)
    return closed_handler_responses.success(redact_public(data), status=status_code)


def rag_dependency_pending() -> None:
    raise DomainFault(503, "RETRIEVAL_DEPENDENCY_NOT_READY", "dependency",
                      "The retrieval provider/worker port is not integrated", retryable=True)


def rag_guard(call):
    try:
        return call()
    except RAGPermissionDenied:
        raise DomainFault(403, "FORBIDDEN", "retrieval", "Permission denied") from None
    except SharedContractError as exc:
        message = str(exc)
        status = 404 if "not found" in message else 409 if "conflict" in message or "mismatch" in message else 422
        code = "NOT_FOUND" if status == 404 else "VERSION_CONFLICT" if status == 409 else "VALIDATION_ERROR"
        raise DomainFault(status, code, "retrieval", message) from None
    except RAGContractError as exc:
        status = 403 if exc.code == "FORBIDDEN" else 409 if exc.code in {"VERSION_CONFLICT","IDEMPOTENCY_CONFLICT"} else 422
        raise DomainFault(status, exc.code, "retrieval", str(exc)) from None
    except RetrievalError as exc:
        status = (403 if exc.code == "RETRIEVAL_FORBIDDEN" else 404
                  if exc.code == "RETRIEVAL_NOT_FOUND" else 409
                  if exc.code in {"RETRIEVAL_VERSION_CONFLICT", "RETRIEVAL_STATE_CONFLICT",
                                  "RETRIEVAL_IDEMPOTENCY_CONFLICT"} else 503
                  if exc.code == "RETRIEVAL_PROVIDER_CONTRACT_ERROR" else 422)
        code = ("FORBIDDEN" if status == 403 else "NOT_FOUND" if status == 404
                else "IDEMPOTENCY_CONFLICT" if exc.code == "RETRIEVAL_IDEMPOTENCY_CONFLICT"
                else "VERSION_CONFLICT" if status == 409 else "DEPENDENCY_UNAVAILABLE"
                if status == 503 else "VALIDATION_ERROR")
        raise DomainFault(status, code, "retrieval", exc.message, exc.retryable) from None


@app.post("/api/retrieval/sources", status_code=202)
async def retrieval_source_register(request: Request,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal);enforce_csrf(request,principal)
    body=await json_body(request)
    return rag_success(request,rag_guard(lambda:application_runtime.rag.register_source(
        principal=principal,body=body)),202)


@app.get("/api/retrieval/sources")
async def retrieval_source_list(request: Request,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    return rag_success(request,{"kind":"retrieval_sources","version":1,
        "items":application_runtime.rag.sources(principal=principal),"next_cursor":None})


@app.get("/api/retrieval/sources/{source_id}")
async def retrieval_source_get(request: Request,source_id:str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    return rag_success(request,rag_guard(lambda:application_runtime.rag.source(
        principal=principal,source_id=source_id)))


@app.delete("/api/retrieval/sources/{source_id}",status_code=202)
async def retrieval_source_delete(request: Request,source_id:str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal)
    key=closed_headers(request,principal,mutation=True);body=await json_body(request)
    return rag_success(request,rag_guard(lambda:application_runtime.rag.maintenance(
        "delete_source",principal_id=principal.principal_id,owner_scope=principal.owner_scope,
        resource_id=source_id,idempotency_key=key or "",body=body)),202)


@app.post("/api/retrieval/sources/{source_id}:refresh",status_code=202)
async def retrieval_source_refresh(request: Request,source_id:str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal)
    key=closed_headers(request,principal,mutation=True);body=await json_body(request)
    # Replays retain their public DTO but still require current source/domain authority.
    rag_guard(lambda:application_runtime.rag.authorize_source_refresh(
        principal_id=principal.principal_id,owner_scope=principal.owner_scope,
        source_id=source_id,correlation_id=body["request_id"]))
    result,_=closed_mutation_once(principal,"retrieval.source.refresh:"+source_id,
        key or "", {"principal_id":principal.principal_id,"body":body},
        lambda:rag_guard(lambda:application_runtime.rag.maintenance(
            "refresh_source",principal_id=principal.principal_id,owner_scope=principal.owner_scope,
            resource_id=source_id,idempotency_key=key or "",body=body)))
    return rag_success(request,result,202)


@app.post("/api/retrieval/indexes:build",status_code=202)
async def retrieval_index_build(request: Request,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal);enforce_csrf(request,principal)
    body=await json_body(request)
    return rag_success(request,rag_guard(lambda:application_runtime.rag.build_index(
        principal=principal,body=body)),202)


@app.get("/api/retrieval/indexes")
async def retrieval_index_list(request: Request,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    return rag_success(request,{"kind":"retrieval_indexes","version":1,
        "items":application_runtime.rag.indexes(principal=principal),"next_cursor":None})


@app.get("/api/retrieval/indexes/{index_id}")
async def retrieval_index_get(request: Request,index_id:str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    return rag_success(request,rag_guard(lambda:application_runtime.rag.index(
        principal=principal,index_id=index_id)))


@app.post("/api/retrieval/indexes/{index_id}:rebuild",status_code=202)
async def retrieval_index_rebuild(request: Request,index_id:str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal)
    key=closed_headers(request,principal,mutation=True);body=await json_body(request)
    return rag_success(request,rag_guard(lambda:application_runtime.rag.maintenance(
        "rebuild_index",principal_id=principal.principal_id,owner_scope=principal.owner_scope,
        resource_id=index_id,idempotency_key=key or "",body=body)),202)


@app.post("/api/retrieval/indexes/{index_id}:compact",status_code=202)
async def retrieval_index_compact(request: Request,index_id:str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal)
    key=closed_headers(request,principal,mutation=True);body=await json_body(request)
    return rag_success(request,rag_guard(lambda:application_runtime.rag.maintenance(
        "compact_index",principal_id=principal.principal_id,owner_scope=principal.owner_scope,
        resource_id=index_id,idempotency_key=key or "",body=body)),202)


@app.get("/api/retrieval/jobs")
async def retrieval_job_list(request: Request,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    return rag_success(request,{"kind":"retrieval_jobs","version":1,
        "items":application_runtime.rag.jobs(principal=principal),"next_cursor":None})


@app.get("/api/retrieval/jobs/{job_id}")
async def retrieval_job_get(request: Request,job_id:str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    return rag_success(request,rag_guard(lambda:application_runtime.rag.job(
        principal=principal,job_id=job_id)))


@app.post("/api/retrieval/jobs/{job_id}:cancel",status_code=202)
async def retrieval_job_cancel(request: Request,job_id:str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal)
    key=closed_headers(request,principal,mutation=True);body=await json_body(request)
    return rag_success(request,rag_guard(lambda:application_runtime.rag.maintenance(
        "cancel_job",principal_id=principal.principal_id,owner_scope=principal.owner_scope,
        resource_id=job_id,idempotency_key=key or "",body=body)),202)


@app.post("/api/retrieval/jobs/{job_id}:retry",status_code=202)
async def retrieval_job_retry(request: Request,job_id:str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);operator(principal)
    key=closed_headers(request,principal,mutation=True);body=await json_body(request)
    return rag_success(request,rag_guard(lambda:application_runtime.rag.maintenance(
        "retry_job",principal_id=principal.principal_id,owner_scope=principal.owner_scope,
        resource_id=job_id,idempotency_key=key or "",body=body)),202)


@app.post("/api/retrieval/query")
async def retrieval_query(request: Request,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session);enforce_csrf(request,principal);body=await json_body(request)
    envelope=rag_guard(lambda:application_runtime.rag.query(
        principal_id=principal.principal_id,owner_scope=principal.owner_scope,
        headers=request.headers,body=body))
    return closed_handler_responses.exact_envelope(envelope,status=200)


@app.get("/api/retrieval/domains")
async def retrieval_domain_list(request: Request,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    return rag_success(request,{"kind":"retrieval_domains","version":1,
        "items":application_runtime.rag.domains(principal=principal),"next_cursor":None})


@app.post("/api/retrieval/domains/{domain_id}:select")
async def retrieval_domain_select(request: Request, domain_id: str,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    body = await json_body(request)
    if set(body) != {"expected_version", "enabled"}:
        raise DomainFault(422, "VALIDATION_ERROR", "validation", "Domain selection body is closed")
    return success(control.select_retrieval_domain(principal, domain_id,
        body["expected_version"], body["enabled"]))


@app.get("/api/retrieval/permissions")
async def retrieval_permissions_get(request: Request,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    return success(control.read_retrieval_permissions(principal))


@app.post("/api/retrieval/permissions")
async def retrieval_permissions_set(request: Request,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal); enforce_csrf(request, principal)
    return success(control.set_retrieval_permission(principal, await json_body(request)))


@app.get("/api/retrieval/citations/{citation_id}")
async def retrieval_citation_get(request: Request,citation_id:str,include_preview:bool,
        max_preview_chars:int,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    envelope=rag_guard(lambda:application_runtime.rag.citation(
        principal_id=principal.principal_id,owner_scope=principal.owner_scope,
        headers=request.headers,citation_id=citation_id,include_preview=include_preview,
        max_preview_chars=max_preview_chars,request_id=trace_id(request)))
    return closed_handler_responses.exact_envelope(envelope,status=200)


@app.get("/api/retrieval/readiness")
async def retrieval_readiness(request: Request,
        afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal=current_principal(afv2_session)
    return rag_success(request,application_runtime.rag.readiness(
        principal_id=principal.principal_id,owner_scope=principal.owner_scope))


@app.post("/api/capabilities/register")
async def capability_register(request: Request,
                              afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    """Register a new generic capability for external dispatch."""
    principal = current_principal(afv2_session)
    operator(principal)
    enforce_csrf(request, principal)
    body = await json_body(request)

    from .generic_capability_lifecycle import NativeCapabilityLifecycle
    return success(NativeCapabilityLifecycle(dispatcher).register(principal, body), status_code=201)


@app.put("/api/capabilities/{capability_id}/provider")
async def capability_configure_provider(request: Request, capability_id: str,
                                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    """Configure external provider endpoint for a capability."""
    principal = current_principal(afv2_session)
    operator(principal)
    enforce_csrf(request, principal)
    body = await json_body(request)

    from .generic_capability_lifecycle import NativeCapabilityLifecycle
    return success(NativeCapabilityLifecycle(dispatcher).configure_provider(principal, capability_id, body))


@app.delete("/api/capabilities/{capability_id}")
async def capability_delete(request: Request, capability_id: str,
                           afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    """Disable admission while retaining original effects and invocation history."""
    principal = current_principal(afv2_session)
    operator(principal)
    enforce_csrf(request, principal)

    body = await json_body(request)
    from .generic_capability_lifecycle import NativeCapabilityLifecycle
    return success(NativeCapabilityLifecycle(dispatcher).disable(principal, capability_id, body))


@app.post("/api/files")
async def file_upload(request: Request, conversation_id: str | None = None,
                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    if conversation_id:
        local_port.transcript(principal, conversation_id)
    body = await request.body()
    content, name, media_type = parse_upload(request.headers.get("content-type", ""), body)
    artifact = control.put_artifact(principal, content, name, media_type,
                                    producer="file.upload.attachment" if conversation_id else "file.upload")
    if conversation_id:
        artifact_id = artifact["artifact_ref"].split(":", 1)[1]
        with store.connect() as connection:
            connection.execute("INSERT OR IGNORE INTO local_conversation_artifacts VALUES(?,?,?,?,?)",
                               (conversation_id, artifact_id, principal.owner_scope,
                                "input_attachment", utc_now()))
    return success(artifact)


@app.get("/api/files")
async def file_list(conversation_id: str | None = None,
                    afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    if conversation_id:
        local_port.transcript(principal, conversation_id)
        rows = control.list_artifacts(principal, conversation_id)
    else:
        rows = control.list_artifacts(principal)
        if principal.is_operator:
            selected = local_port.selected_account_id(principal)
            with store.connect() as connection:
                allowed = {row["artifact_id"] for row in connection.execute(
                    "SELECT DISTINCT a.artifact_id FROM local_conversation_artifacts a "
                    "JOIN local_conversation_accounts c ON c.conversation_id=a.conversation_id "
                    "AND c.owner_scope=a.owner_scope WHERE a.owner_scope=? AND c.identity_id=?",
                    (principal.owner_scope, selected)).fetchall()}
            rows = [row for row in rows if row.get("id") in allowed]
    return success(rows, meta={"next_cursor": None, "total": len(rows)})


def selected_account_artifact_call(principal: Principal, artifact_id: str, operation):
    """Run one Artifact operation inside the operator's selected local account.

    Local accounts intentionally share the authenticated owner's scope, so the
    Artifact store alone cannot distinguish them.  Keep the selection read,
    relationship check, and operation under the same mutation lock: otherwise
    another browser tab can switch accounts between authorization and preview
    or deletion.  Non-operator callers retain the ordinary owner-scope policy.
    """
    if not principal.is_operator:
        return operation()
    with store._write_lock:
        selected = local_port.selected_account_id(principal)
        with store.connect() as connection:
            allowed = connection.execute(
                "SELECT 1 FROM local_conversation_artifacts a JOIN local_conversation_accounts c "
                "ON c.conversation_id=a.conversation_id AND c.owner_scope=a.owner_scope "
                "WHERE a.artifact_id=? AND a.owner_scope=? AND c.identity_id=? LIMIT 1",
                (artifact_id, principal.owner_scope, selected)).fetchone()
        if not allowed:
            raise DomainFault(404, "ARTIFACT_NOT_FOUND", "not_found",
                              "Artifact is outside the selected account")
        return operation()


@app.post("/api/projections/artifact:rebuild")
async def artifact_projection_rebuild(
        request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    operator(principal)
    body = await json_body(request)
    artifact_id = body.get("artifact_id")
    if not isinstance(artifact_id, str) or not artifact_id:
        raise DomainFault(422, "ARTIFACT_ID_REQUIRED", "validation", "artifact_id is required")
    return success(control.rebuild_projection_target(principal, "artifact", artifact_id))


@app.get("/api/files/{artifact_id}")
async def file_get(request: Request, artifact_id: str,
                   afv2_session: str | None = Cookie(default=None)) -> Response:
    principal = current_principal(afv2_session)
    row, content = selected_account_artifact_call(
        principal, artifact_id, lambda: control.read_artifact(principal, artifact_id))
    etag = '"' + row["blob_hash"] + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    headers = {"ETag": etag, "Accept-Ranges": "bytes", "Content-Disposition": f"attachment; filename*=UTF-8''{__import__('urllib.parse').parse.quote(row['display_name'])}"}
    range_header = request.headers.get("range")
    if range_header and range_header.startswith("bytes="):
        try:
            start_text, end_text = range_header[6:].split("-", 1)
            start = int(start_text or 0); end = int(end_text) if end_text else len(content) - 1
            if start < 0 or end < start or start >= len(content):
                raise ValueError
        except ValueError:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{len(content)}"})
        end = min(end, len(content) - 1)
        headers["Content-Range"] = f"bytes {start}-{end}/{len(content)}"
        return Response(content[start:end + 1], status_code=206, media_type=row["media_type"], headers=headers)
    return Response(content, media_type=row["media_type"], headers=headers)


@app.post("/api/files/{artifact_id}:preview", status_code=202)
async def file_preview(request: Request, artifact_id: str,
                       afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    return success(selected_account_artifact_call(
        principal, artifact_id,
        lambda: control.preview_artifact(principal, artifact_id, body)), status_code=202)


@app.delete("/api/files/{artifact_id}", status_code=202)
async def file_delete(request: Request, artifact_id: str,
                      afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    expected = body.get("expected_version")
    if not isinstance(expected, int):
        raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "expected_version is required")
    return success(selected_account_artifact_call(
        principal, artifact_id,
        lambda: control.delete_artifact(principal, artifact_id, expected)), status_code=202)


@app.post("/api/tts-samples/{sample_id}:revoke")
async def tts_sample_revoke(request: Request, sample_id: str,
                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    """Revoke the actual sample Artifact through its existing owner."""
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    expected = body.get("expected_version")
    if type(expected) is not int or expected < 1:
        raise DomainFault(422, "EXPECTED_VERSION_REQUIRED", "validation", "Sample Artifact expected_version is required")
    now = utc_now()
    with store.connect() as connection:
        rows = connection.execute(
            "SELECT l.artifact_id,l.authority FROM tts_sample_lineage l "
            "JOIN artifacts a ON a.artifact_id=l.artifact_id "
            "WHERE l.sample_id=? AND l.revoked=0 AND a.owner_scope=?",
            (sample_id, principal.owner_scope)).fetchall()
        if not rows:
            raise DomainFault(404, "TTS_SAMPLE_NOT_FOUND", "not_found", "TTS sample not found or already revoked")
        # Verify authority: only the generating principal can revoke
        if not all(row["authority"] == principal.principal_id for row in rows):
            raise DomainFault(403, "TTS_SAMPLE_REVOKE_FORBIDDEN", "authorization",
                             "Only the authority principal can revoke this sample")
    selected_account_artifact_call(principal, sample_id,
        lambda: control.delete_artifact(principal, sample_id, expected))
    # Descendant visibility follows the original Artifact parent/version chain.
    with store._write_lock, store.connect() as connection:
        revoked_count = connection.execute(
            "UPDATE tts_sample_lineage SET revoked=1,revoked_at=? "
            "WHERE sample_id=? AND revoked=0 AND authority=? AND artifact_id IN "
            "(SELECT artifact_id FROM artifacts WHERE owner_scope=?)",
            (now, sample_id, principal.principal_id, principal.owner_scope)).rowcount
    return success({"sample_id": sample_id, "revoked_count": revoked_count, "revoked_at": now})


@app.get("/api/tts/runtime")
async def tts_runtime_status(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    from .speech.registry import speech_modules
    return success(speech_modules.status())


@app.get("/api/tts-samples/{sample_id}")
async def tts_sample_get(sample_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    """Get TTS sample lineage information by sample_id."""
    principal = current_principal(afv2_session)
    with store.connect() as connection:
        rows = connection.execute(
            "SELECT l.* FROM tts_sample_lineage l JOIN artifacts a ON a.artifact_id=l.artifact_id "
            "WHERE l.sample_id=? AND a.owner_scope=? AND l.authority=?",
            (sample_id, principal.owner_scope, principal.principal_id)).fetchall()
        if not rows:
            raise DomainFault(404, "TTS_SAMPLE_NOT_FOUND", "not_found", "TTS sample not found")
        # Return lineage for all artifacts with this sample_id
        return success({"sample_id": sample_id, "artifacts": [dict(row) for row in rows]})


def scheduler_observation_projection() -> dict[str, Any]:
    """Expose owner tick diagnostics, never owner results or error messages."""
    observation = V5_SCHEDULER_OBSERVATION
    names = ("artifact", "interaction", "retrieval", "continuation", "public_projection")
    states = {"pending", "ready", "degraded", "draining", "undrained", "stopped"}

    def state(value):
        return value if isinstance(value, str) and value in states else "unknown"

    def ticks(value):
        return value if type(value) is int and value >= 0 else 0

    def error_type(value):
        if value is None:
            return None
        # The loop stores exception class names or this fixed owner marker.
        # Never expose messages, result dictionaries, or arbitrary long text.
        if (isinstance(value, str) and 0 < len(value) <= 96
                and value.isascii() and value.isidentifier()):
            return value
        return "unclassified_error"

    source = observation.get("lanes")
    source = source if isinstance(source, dict) else {}
    lanes = {}
    for name in names:
        lane = source.get(name)
        lane = lane if isinstance(lane, dict) else {}
        lanes[name] = {"state": state(lane.get("state")),
                       "ticks": ticks(lane.get("ticks")),
                       "in_flight": lane.get("in_flight") is True,
                       "last_error": error_type(lane.get("last_error"))}
    errors = {name: lane["last_error"] for name, lane in lanes.items()
              if lane["last_error"] is not None}
    return {"state": state(observation.get("state")),
            "ticks": ticks(observation.get("ticks")),
            "last_error": errors or None, "lanes": lanes}


@app.get("/api/deployment")
async def deployment_status(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    operator(principal)
    health_response = await health_ready()
    health_data = json.loads(bytes(health_response.body).decode("utf-8"))["data"]
    health = health_data.get("attributes", health_data)
    setup_ready = (not model.configured and health["status"] == "degraded"
                   and health["traffic_gate_open"] and not health["public_chat_ready"])
    normal_ready = (model.configured and health["status"] == "ready"
                    and health["traffic_gate_open"] and health["public_chat_ready"])
    backend_readiness = "ready" if normal_ready else "degraded" if setup_ready else "not_ready"
    deployment_mode = "normal" if model.configured else "setup"
    with store.connect() as connection:
        version = int(connection.execute("SELECT value FROM metadata WHERE key='deployment_version'").fetchone()[0])
    supervisor_state = {}
    state_path = DATA_DIR / "supervisor-state.json"
    if state_path.exists():
        try:
            candidate = json.loads(state_path.read_text("utf-8"))
            if candidate.get("instance_nonce") == INSTANCE_NONCE:
                supervisor_state = candidate
        except (OSError, ValueError):
            supervisor_state = {}
    supervisor_present = bool(supervisor_state.get("supervisor_pid"))
    qq_summary = qq_admin.summary(principal)
    qq_lifecycle = qq_summary.get("lifecycle") or {}
    qq_connected = bool(qq_lifecycle.get("account_verified"))
    qq_onebot_connected = bool(qq_lifecycle.get("onebot_connected"))
    qq_napcat_ready = bool(qq_lifecycle.get("napcat_ready"))
    qq_provider_started = bool(qq_lifecycle.get("provider_process_started"))
    qq_configured = bool(qq_summary.get("endpoints"))
    components = [
        {"id": "Supervisor", "desired_state": "running",
         "actual_state": "running" if supervisor_present else "unobserved",
         "readiness": backend_readiness if supervisor_present else "not_ready",
         "pid": supervisor_state.get("supervisor_pid"), "image": supervisor_state.get("supervisor_image"),
         "start_time": supervisor_state.get("supervisor_started_at"), "ownership": supervisor_state.get("ownership")},
        {"id": "Backend", "desired_state": "running", "actual_state": "running", "readiness": backend_readiness,
         "pid": supervisor_state.get("backend_pid") or os.getpid(),
         "image": supervisor_state.get("backend_image") or str(Path(__import__('sys').executable).resolve()),
         "start_time": supervisor_state.get("started_at"), "instance_nonce": INSTANCE_NONCE,
         "ownership": supervisor_state.get("ownership")},
        {"id": "Frontend", "desired_state": "running", "actual_state": "running",
         "readiness": "ready" if health["control_plane_ready"] else "not_ready",
         "presentation": "normal" if normal_ready else "setup" if setup_ready else "diagnostic"},
        {"id": "QQ Endpoint", "desired_state": "running" if qq_configured else "disabled",
         "actual_state": "connected" if qq_connected else "onebot_connected" if qq_onebot_connected else
                         "napcat_ready" if qq_napcat_ready else
                         "process_started" if qq_provider_started else "not_connected" if qq_configured else "disabled",
         "readiness": qq_lifecycle.get("readiness", "degraded") if qq_configured else "disabled",
         "observation": {"connection": qq_summary.get("connection"),
                         "verification": qq_summary.get("verification"),
                         "lifecycle": qq_lifecycle,
                         "endpoint_count": len(qq_summary.get("endpoints") or []),
                         "groups": qq_summary.get("groups", 0), "archives": qq_summary.get("archives", 0)}},
        {"id": "External Endpoint", "desired_state": "external" if model.configured else "disabled",
         "actual_state": MODEL_OBSERVATION["state"], "readiness": "ready" if MODEL_OBSERVATION["ready"] else "degraded",
         "observation": MODEL_OBSERVATION},
    ]
    manifest = control.composition_manifest()
    components.extend({"id": binding["binding_id"], "desired_state": binding["launch_mode"],
                       "actual_state": binding["status"],
                       "readiness": "ready" if binding["status"] == "ACTIVE" else "degraded",
                       "endpoint_id": binding["endpoint_id"], "endpoint_version": binding["endpoint_version"]}
                      for binding in manifest["bindings"])
    payload = {"deployment": {"id": DEPLOYMENT_ID, "mode": deployment_mode},
                    "components": components, "readiness": backend_readiness,
                    "status": health["status"], "public_chat_ready": health["public_chat_ready"],
                    "traffic_gate_open": health["traffic_gate_open"], "recovery": health["recovery"],
                    "critical_projections": health["critical_projections"],
                    "scheduler_observation": scheduler_observation_projection(),
                    "version": version, "composition": manifest,
                    "composition_self_check": health["composition"]["self_check"]}
    if closed_handler_responses.request_id() is not None:
        payload = closed_resource("deployment", payload, resource_id=DEPLOYMENT_ID,
                                  version=version, state=health["status"])
    return success(payload)


async def deployment_command(request: Request, session_cookie: str | None, action: str) -> JSONResponse:
    principal = current_principal(session_cookie); operator(principal); enforce_csrf(request, principal)
    view = control.enqueue_deployment(principal, action, await json_body(request))
    # Make restart interruption durable while the current backend is still
    # alive.  The supervisor may otherwise complete a graceful shutdown after
    # the Dream worker has already committed its short task.
    if action == "restart":
        standard._checkpoint_running_dream_work()
    response = success(view, status_code=202)
    response.background = BackgroundTask(control.acknowledge_deployment_response,
                                         principal, view["handle_id"])
    return response


@app.post("/api/deployment:start", status_code=202)
async def deployment_start(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await deployment_command(request, afv2_session, "start")


@app.post("/api/deployment:stop", status_code=202)
async def deployment_stop(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await deployment_command(request, afv2_session, "stop")


@app.post("/api/deployment:restart", status_code=202)
async def deployment_restart(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    return await deployment_command(request, afv2_session, "restart")


@app.get("/api/deployment/commands/by-command-id/{command_id}")
async def deployment_command_by_command_id(request: Request, command_id: str,
                                            afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    if closed_handler_responses.request_id() is None:
        return success(control.deployment_by_command_id(principal, command_id))
    transition = control.deployment_restart_transition_by_command_id(principal, command_id)
    return closed_success(request, closed_resource(
        "deployment_restart_transition", transition, resource_id=command_id,
        version=int(transition["deployment_version_after"]), state="READY"))


@app.get("/api/deployment/commands/{handle_id}")
async def deployment_command_get(request: Request, handle_id: str,
                                 afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    if closed_handler_responses.request_id() is None:
        return success(store.operation(principal, handle_id))
    transition = control.deployment_restart_transition_by_handle(principal, handle_id)
    return closed_success(request, closed_resource(
        "deployment_restart_transition", transition,
        resource_id=str(transition["command_id"]),
        version=int(transition["deployment_version_after"]), state="READY"))


@app.get("/api/deployment/components/{component_id}/logs")
async def deployment_logs(component_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); operator(principal)
    allowed = {"Backend", "Frontend", "QQ Endpoint", "External Endpoint"}
    if component_id not in allowed:
        raise DomainFault(404, "COMPONENT_NOT_FOUND", "not_found", "Deployment component was not found")
    with store.connect() as connection:
        if component_id == "QQ Endpoint":
            endpoint_ids = [row[0] for row in connection.execute("SELECT endpoint_id FROM endpoints WHERE kind='qq'")]
            candidates = connection.execute(
                "SELECT event_id,stream_id,event_type,actor_id,occurred_at,payload_json "
                "FROM domain_events ORDER BY occurred_at DESC LIMIT 1500").fetchall()
            rows = [row for row in candidates if (
                row["event_type"].startswith("qq.")
                or row["stream_id"].startswith(("inbox:qq:", "qq:", "group:"))
                or row["event_type"].startswith(("participant.", "conversation.group_"))
                or any(endpoint_id in row["stream_id"] or endpoint_id in row["payload_json"]
                       for endpoint_id in endpoint_ids))][:250]
        else:
            prefixes = {
                "Backend": ("model.%", "tool.%", "execution.%", "chain.%", "context.%"),
                "Frontend": ("deployment.frontend_%", "auth.%", "session.%"),
                "External Endpoint": ("external.%", "config.composition_%"),
            }[component_id]
            clauses = " OR ".join("event_type LIKE ?" for _ in prefixes)
            rows = connection.execute(
                f"SELECT event_id,stream_id,event_type,actor_id,occurred_at,payload_json FROM domain_events "
                f"WHERE {clauses} ORDER BY occurred_at DESC LIMIT 250", prefixes).fetchall()
    logs = [{"id": row["event_id"], "stream": row["stream_id"], "level": "ERROR" if any(
             token in row["event_type"] for token in ("failed", "denied", "unknown")) else "INFO",
             "event": row["event_type"], "actor": row["actor_id"], "time": row["occurred_at"],
             "data": json.loads(row["payload_json"])} for row in rows]
    return success(logs, meta={"next_cursor": None, "total": len(logs)})


@app.get("/api/metrics")
async def metrics_get(afv2_session: str | None = Cookie(default=None)) -> Response:
    principal = current_principal(afv2_session)
    operator(principal)
    body = "# TYPE agent_framework_up gauge\nagent_framework_up 1\n"
    return Response(body, media_type="application/openmetrics-text; version=1.0.0; charset=utf-8")


@app.get("/", response_class=HTMLResponse)
async def frontend() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "local-agent.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'"})


@app.get("/local-agent", response_class=HTMLResponse)
async def local_agent_frontend() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "local-agent.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'"})


@app.get("/local-agent/chat", response_class=HTMLResponse)
async def local_agent_chat_frontend() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "local-agent.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'"})


@app.get("/local-agent/workspace", response_class=HTMLResponse)
async def local_agent_workspace_frontend() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "local-agent-workspace.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'"})


@app.get("/local-agent/settings", response_class=HTMLResponse)
async def local_agent_settings_frontend() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "local-agent-settings.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'"})


@app.get("/local-agent/monitor", response_class=HTMLResponse)
async def local_agent_monitor_frontend() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "local-agent-monitor.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'"})


@app.get("/active-monitor", response_class=HTMLResponse)
async def active_backend_monitor_frontend() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "local-agent-monitor.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'"})


@app.get("/qq-control", response_class=HTMLResponse)
async def qq_control_frontend() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "qq-control.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; media-src 'self' blob:"})


@app.get("/qq-login-window", response_class=HTMLResponse)
async def qq_login_window_frontend() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "qq-login-window.html", media_type="text/html; charset=utf-8",
                        headers={"Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'none'; frame-ancestors 'none'", "Cache-Control": "no-store"})


@app.get("/local-agent.js")
async def local_agent_js() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "local-agent.js", media_type="text/javascript; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/i18n.js")
async def shared_i18n_js() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "i18n.js", media_type="text/javascript; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/qq-control.js")
async def qq_control_js() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "qq-control.js", media_type="text/javascript; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/archive-persona-state.js")
async def archive_persona_state_js() -> FileResponse:
    return FileResponse(ROOT / 'frontend' / 'archive-persona-state.js',
        media_type='text/javascript; charset=utf-8', headers={'Cache-Control': 'no-cache'})


@app.get("/archive-token-funding.js")
async def archive_token_funding_js() -> FileResponse:
    return FileResponse(ROOT / 'frontend' / 'archive-token-funding.js',
        media_type='text/javascript; charset=utf-8', headers={'Cache-Control': 'no-cache'})


@app.get("/qq-login-window.js")
async def qq_login_window_js() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "qq-login-window.js", media_type="text/javascript; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/app.js")
async def frontend_js() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "app.js", media_type="text/javascript; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/styles.css")
async def frontend_css() -> FileResponse:
    return FileResponse(ROOT / "frontend" / "styles.css", media_type="text/css; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.post("/api/generic/invocations")
async def generic_invocation_create(request: Request, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session); enforce_csrf(request, principal)
    body = await json_body(request)
    if dispatcher.generic_invocations is None:
        raise DomainFault(501, "GENERIC_INVOCATIONS_UNAVAILABLE", "configuration", "Generic invocations are not enabled")
    capability_id = body.get("capability_id")
    arguments = body.get("arguments")
    task_id = body.get("task_id")
    call_id = body.get("call_id")
    if not capability_id or not isinstance(arguments, dict) or not task_id or not call_id:
        raise DomainFault(422, "GENERIC_INVOCATION_PARAMS_INVALID", "validation", "Required: capability_id, arguments, task_id, call_id")
    if capability_id != "python.calculate":
        raise DomainFault(422, "CAPABILITY_NOT_SUPPORTED", "validation", "Only python.calculate is supported")
    tool_call = {"id": call_id}
    committed = dispatcher.generic_invocations.execute_calculator_invocation(
        principal, task_id, tool_call, arguments)
    return success(committed, status_code=201)


@app.get("/api/generic/invocations/{invocation_id}")
async def generic_invocation_get(invocation_id: str, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    if dispatcher.generic_invocations is None:
        raise DomainFault(501, "GENERIC_INVOCATIONS_UNAVAILABLE", "configuration", "Generic invocations are not enabled")
    invocation = dispatcher.generic_invocations.read(principal, invocation_id)
    if invocation is None:
        raise DomainFault(404, "INVOCATION_NOT_FOUND", "not_found", "Invocation not found or not authorized")
    with store.connect() as connection:
        row = connection.execute(
            "SELECT created_at FROM native_generic_invocations WHERE deployment_id=? AND owner_scope=? AND invocation_id=?",
            (store.deployment_id, principal.owner_scope, invocation_id)).fetchone()
    return success({
        "invocation_id": invocation["invocation_id"],
        "state": invocation["state"],
        "task_id": invocation["task_id"],
        "call_id": invocation["call_id"],
        "activation_epoch": invocation["activation_epoch"],
        "result": invocation.get("result"),
        "created_at": row["created_at"] if row else None
    })


@app.get("/api/generic/catalog")
async def generic_catalog_get(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    if dispatcher.generic_invocations is None:
        raise DomainFault(501, "GENERIC_INVOCATIONS_UNAVAILABLE", "configuration", "Generic invocations are not enabled")
    bindings = dispatcher.generic_invocations.catalog(principal)
    return success({"bindings": bindings, "count": len(bindings)})


@app.get("/api/generic/observations")
async def generic_observations_get(invocation_id: str | None = None, afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    principal = current_principal(afv2_session)
    if dispatcher.generic_invocations is None:
        raise DomainFault(501, "GENERIC_INVOCATIONS_UNAVAILABLE", "configuration", "Generic invocations are not enabled")
    observations = dispatcher.generic_invocations.observations(principal, invocation_id)
    return success({"observations": observations, "count": len(observations)})


@app.get("/api/generic/readiness")
async def generic_readiness_get(afv2_session: str | None = Cookie(default=None)) -> JSONResponse:
    current_principal(afv2_session)
    if dispatcher.generic_invocations is None:
        raise DomainFault(501, "GENERIC_INVOCATIONS_UNAVAILABLE", "configuration", "Generic invocations are not enabled")
    return success(dispatcher.generic_invocations.readiness())


from src.adapters.generic_capabilities.native_http import NativeGenericLifecycleHttp
from src.adapters.generic_capabilities.execution.native_composition import install_native_execution
from src.adapters.http.generic_lifecycle_binding import bind_native_generic_lifecycle

runtime.generic_lifecycle = NativeGenericLifecycleHttp(runtime)
install_native_execution(runtime)
bind_native_generic_lifecycle(
    app, runtime.generic_lifecycle, current_principal=current_principal,
    json_body=json_body, enforce_csrf=enforce_csrf, success=success,
    closed_mutation_once=closed_mutation_once)

_declared_public_paths = {contract.path for contract in closed_http_registry.contracts}
verify_closed_public_routes(
    (method, route.path)
    for route in app.routes
    if getattr(route, "path", "") in _declared_public_paths
    for method in sorted(set(getattr(route, "methods", set())) & {"GET", "POST", "PUT", "PATCH", "DELETE"})
)
