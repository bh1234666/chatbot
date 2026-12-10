"""Per-call access to the original QQ preparation I/O cancellation owner.

The context is copied separately into each temporary image/OCR worker. It never
reconfigures the shared providers or changes requests outside this preparation.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import urllib.request


_CURRENT = ContextVar("qq_media_preparation_io", default=None)


@contextmanager
def media_preparation_io(read_response, stop_event, *, operation_id=None):
    token = _CURRENT.set({"read_response": read_response, "stop_event": stop_event,
                          "operation_id": operation_id})
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current_media_io():
    return _CURRENT.get()


@contextmanager
def open_media_request(request, *, timeout, model_completion=False):
    owner = current_media_io()
    if owner is None:
        if model_completion:
            from threading import Event
            from .model_http_transport import ModelHTTPTransport
            transport = ModelHTTPTransport(Event())
            try:
                with transport.open(request, timeout=timeout) as response:
                    yield response
            finally:
                transport.stop_control_monitor()
            return
        with urllib.request.urlopen(request, timeout=timeout) as response:
            yield response
        return
    if owner["stop_event"].is_set():
        raise InterruptedError("QQ media preparation stopped")
    try:
        with owner["read_response"](request, timeout=timeout) as response:
            yield response
    except Exception as exc:
        # The original surface rejects newly registering reads during stop.
        # Keep the external provider's existing UNKNOWN receipt handling.
        if getattr(exc, "code", None) == "RUNTIME_STOPPING":
            raise InterruptedError("QQ media preparation stopped") from exc
        raise
