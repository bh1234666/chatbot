from __future__ import annotations

import argparse
import contextlib
import signal
import threading

import uvicorn
from uvicorn.server import HANDLED_SIGNALS


class BackendServer(uvicorn.Server):
    """Uvicorn server whose handled shutdown signal remains a clean exit."""

    async def startup(self, sockets=None):
        self.draining = threading.Event()
        # Scope state is shallow-copied per request; a shared Event reaches
        # already open SSE connections when server shutdown begins.
        self.lifespan.state["afv2_draining"] = self.draining
        await super().startup(sockets=sockets)

    async def shutdown(self, sockets=None):
        self.draining.set()
        await super().shutdown(sockets=sockets)

    @contextlib.contextmanager
    def capture_signals(self):
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        original = {sig: signal.signal(sig, self.handle_exit) for sig in HANDLED_SIGNALS}
        try:
            yield
        finally:
            for sig, handler in original.items():
                signal.signal(sig, handler)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    args = parser.parse_args()
    from native009.local_startup import load_application

    config = uvicorn.Config(
        load_application(), host=args.host, port=args.port, access_log=False,
        timeout_graceful_shutdown=5,
    )
    server = BackendServer(config)
    server.run()
    # Uvicorn logs lifespan failures without raising from run(). Propagate
    # those original owner failures to Supervisor's clean-exit gate.
    lifespan = getattr(server, "lifespan", None)
    lifespan_failed = any(getattr(lifespan, flag, False) for flag in (
        "startup_failed", "shutdown_failed", "error_occured"))
    return 0 if server.started and not server.force_exit and not lifespan_failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
