from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from websockets.sync.client import connect

from .domain import DomainFault, new_id, utc_now

INGRESS_LIVENESS_SECONDS = 90
log = logging.getLogger(__name__)


class QQWebSocketHost:
    """Persistent NapCat-style WebSocket ingress with reconnect and durable watermarks."""

    def __init__(self, surfaces):
        self.surfaces = surfaces
        self.store = surfaces.store
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._workers: dict[str, threading.Thread] = {}
        self._generation: dict[str, int] = {}
        self._coordinator = threading.Thread(target=self._coordinate, name="qq-websocket-host", daemon=True)

    def start(self) -> None:
        with self._lock:
            if not self._stop.is_set() and self._coordinator.ident is None:
                self._coordinator.start()

    def request_stop(self) -> None:
        with self._lock:
            self._stop.set()

    def close(self, timeout: float = 3.0) -> None:
        self.request_stop()
        deadline = time.monotonic() + max(0.0, timeout)
        with self._lock:
            workers = [self._coordinator, *self._workers.values()]
        for worker in workers:
            if worker.ident is not None and worker is not threading.current_thread():
                worker.join(max(0.0, deadline - time.monotonic()))
        undrained = [worker.name for worker in workers if worker.is_alive()]
        if undrained:
            raise DomainFault(503, "QQ_TRANSPORT_DRAIN_TIMEOUT", "lifecycle",
                              "QQ transport workers are still running",
                              details={"undrained": undrained})

    def request_reconnect(self, endpoint_id: str) -> None:
        with self._lock:
            self._generation[endpoint_id] = self._generation.get(endpoint_id, 0) + 1

    def _coordinate(self) -> None:
        while not self._stop.is_set():
            with self.store.connect() as connection:
                rows = connection.execute(
                    "SELECT endpoint_id,configuration_json FROM endpoints WHERE kind='qq' AND status='PUBLISHED'"
                ).fetchall()
            for row in rows:
                configuration = json.loads(row["configuration_json"])
                if configuration.get("ingress_mode") != "websocket":
                    continue
                endpoint_id = row["endpoint_id"]
                with self._lock:
                    if self._stop.is_set():
                        return
                    worker = self._workers.get(endpoint_id)
                    if worker and worker.is_alive():
                        continue
                    worker = threading.Thread(target=self._run_endpoint, args=(endpoint_id,),
                                              name=f"qq-websocket-{endpoint_id}", daemon=True)
                    self._workers[endpoint_id] = worker
                    worker.start()
            self._stop.wait(1)

    def _endpoint(self, endpoint_id: str) -> tuple[dict[str, Any], int] | None:
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT configuration_json,status FROM endpoints WHERE endpoint_id=? AND kind='qq'", (endpoint_id,)
            ).fetchone()
        if not row or row["status"] != "PUBLISHED":
            return None
        configuration = json.loads(row["configuration_json"])
        if configuration.get("ingress_mode") != "websocket":
            return None
        with self._lock:
            generation = self._generation.get(endpoint_id, 0)
        return configuration, generation

    def _state(self, endpoint_id: str, state: str, bot: str | None, error: str | None,
               session_identity: str | None, reconnect_increment: int = 0) -> None:
        with self.store.connect() as connection:
            previous = connection.execute(
                "SELECT watermark,reconnect_count FROM qq_transport_state WHERE endpoint_id=?", (endpoint_id,)
            ).fetchone()
            watermark = previous["watermark"] if previous else 0
            reconnects = (previous["reconnect_count"] if previous else 0) + reconnect_increment
            connection.execute(
                "INSERT INTO qq_transport_state VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(endpoint_id) DO UPDATE SET "
                "mode=excluded.mode,state=excluded.state,bot_identity=excluded.bot_identity,watermark=excluded.watermark,"
                "last_error=excluded.last_error,last_observed_at=excluded.last_observed_at,"
                "session_identity=excluded.session_identity,reconnect_count=excluded.reconnect_count",
                (endpoint_id, "websocket", state, bot, watermark, error, utc_now(), session_identity, reconnects),
            )

    def _run_endpoint(self, endpoint_id: str) -> None:
        delay = 0.25
        while not self._stop.is_set():
            current = self._endpoint(endpoint_id)
            if not current:
                return
            configuration, generation = current
            address = configuration.get("websocket_url") or configuration.get("event_address")
            bot = str(configuration.get("bot_identity") or "") or None
            if not isinstance(address, str) or not address.startswith(("ws://", "wss://")):
                self._state(endpoint_id, "OFFLINE", bot, "websocket_address_invalid", None)
                return
            headers: dict[str, str] = {}
            purpose = configuration.get("websocket_secret_purpose")
            if purpose:
                try:
                    headers["Authorization"] = "Bearer " + self.surfaces.control.resolve_secret(purpose)
                except DomainFault:
                    self._state(endpoint_id, "OFFLINE", bot, "websocket_secret_unavailable", None)
                    return
            session_identity = f"websocket:{new_id('session')}"
            try:
                with connect(address, additional_headers=headers or None, open_timeout=5, close_timeout=1) as socket:
                    self._state(endpoint_id, "ACTIVE", bot, None, session_identity)
                    delay = 0.25
                    last_accepted = time.monotonic()
                    while not self._stop.is_set():
                        with self._lock:
                            if self._generation.get(endpoint_id, 0) != generation:
                                break
                        try:
                            frame = socket.recv(timeout=1)
                        except TimeoutError:
                            if time.monotonic() - last_accepted >= INGRESS_LIVENESS_SECONDS:
                                raise DomainFault(503, 'QQ_INGRESS_OBSERVATION_STALE', 'dependency',
                                    'No accepted event or heartbeat arrived within the ingress liveness window', retryable=True)
                            continue
                        if self._stop.is_set():
                            break
                        raw = frame.encode("utf-8") if isinstance(frame, str) else bytes(frame)
                        try:
                            self.surfaces.qq_websocket_frame(endpoint_id, raw)
                            last_accepted = time.monotonic()
                        except DomainFault as exc:
                            log.warning('QQ ingress rejected frame: endpoint=%s code=%s', endpoint_id, exc.code)
                            if exc.status >= 500:
                                raise
                            continue
            except Exception as exc:
                self._state(endpoint_id, "RECONNECTING", bot, getattr(exc, 'code', None) or type(exc).__name__, None, reconnect_increment=1)
                self._stop.wait(delay)
                delay = min(delay * 2, 5)
                continue
            self._state(endpoint_id, "RECONNECTING", bot, None, None, reconnect_increment=1)
            self._stop.wait(0.1)
