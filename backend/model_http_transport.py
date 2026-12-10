"""Cancelable urllib transport for the original model request owner.

No worker, retry, registry, or task state lives here. The caller's existing
provider canceler signals this transport and unregisters only after it exits.
"""
import http.client
import hashlib
import io
import json
import os
import socket
import errno
import ssl
import select
import threading
import time
import urllib.request


class CompletionRoute:
    """One credential/URL snapshot and wire encoder for native model requests."""
    def __init__(self, config):
        self.url = config['base_url'].rstrip('/') + '/chat/completions'
        self._key = os.getenv(config.get('api_key_env', 'AFV2_MODEL_API_KEY'), '')

    @property
    def credential_digest(self):
        return hashlib.sha256(self._key.encode()).hexdigest()

    @property
    def authenticated(self):
        return bool(self._key)

    def headers(self, request_id, context):
        headers = {'Content-Type':'application/json', 'X-AFV2-Model-Request-Id':request_id}
        if self._key:
            headers['Authorization'] = 'Bearer ' + self._key
        for header, key in (('X-AFV2-Conversation-Id','conversation_id'),
                            ('X-AFV2-Operation-Id','operation_id'), ('X-AFV2-Iteration','iteration')):
            if context.get(key) is not None:
                headers[header] = str(context[key])[:200]
        return headers

    def request(self, body, headers):
        payload = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        return urllib.request.Request(self.url, data=payload, headers=headers, method='POST')


class ModelResponseTooLarge(Exception):
    """The original HTTP entity exceeded its configured receive bound."""
    def __init__(self, limit, received_bytes, declared_bytes=None):
        super().__init__('Model HTTP response exceeded the configured body byte limit')
        self.limit = limit
        self.received_bytes = received_bytes
        self.declared_bytes = declared_bytes


class ModelHTTPTransport:
    def __init__(self, cancel_event, *, handlers=(), control_channel=None):
        self.cancel_event = cancel_event
        if control_channel is None:
            from .supervisor_channel import SupervisorChannel
            control_channel = SupervisorChannel.from_environment()
        self.control_channel = control_channel
        self.control_error = None
        self._control_stop = threading.Event()
        self._control_monitor = None
        self._lock = threading.Lock()
        self._sockets = []
        transport = self

        class ResponseReader(io.RawIOBase):
            def __init__(self, sock, raw, deadline):
                self.sock, self.raw, self.deadline = sock, raw, deadline

            def readable(self):
                return True

            def readinto(self, buffer):
                while True:
                    transport._check_canceled()
                    remaining = transport._deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('Model response exhausted original request timeout')
                    self.sock.settimeout(min(.1, remaining))
                    try:
                        return self.sock.recv_into(buffer)
                    except socket.timeout:
                        # Poll this same socket, preserving the BufferedReader's
                        # partial header/body. Never restart the HTTP request.
                        continue

            def close(self):
                try:
                    # CONNECT uses an HTTP response before TLS on this same
                    # socket. Do not leak the polling interval into handshake.
                    try:
                        self.sock.settimeout(max(.001, self.deadline - time.monotonic()))
                    except OSError:
                        pass
                    self.raw.close()
                finally:
                    super().close()

        class ResponseSocket:
            def __init__(self, sock):
                self.sock = sock

            def makefile(self, mode):
                raw = self.sock.makefile(mode, buffering=0)
                return io.BufferedReader(ResponseReader(self.sock, raw, transport._deadline))

        class HTTPResponse(http.client.HTTPResponse):
            def __init__(self, sock, *args, **kwargs):
                super().__init__(ResponseSocket(sock), *args, **kwargs)

        class ConnectionMixin:
            response_class = HTTPResponse
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._create_connection = transport._connect_tcp

            def connect(self):
                super().connect()
                # HTTPS replaces the raw socket during TLS negotiation.
                transport._bind(self.sock)

        class HTTPConnection(ConnectionMixin, http.client.HTTPConnection):
            pass

        class HTTPSConnection(ConnectionMixin, http.client.HTTPSConnection):
            def connect(self):
                # Retain the stdlib TCP/proxy CONNECT path, then register the
                # TLS socket before negotiation. wrap_socket otherwise detaches
                # the registered raw socket and blocks before the new one is bound.
                http.client.HTTPConnection.connect(self)
                self.sock = self._context.wrap_socket(self.sock,
                    server_hostname=self._tunnel_host or self.host,
                    do_handshake_on_connect=False)
                transport._bind(self.sock)
                self.sock.setblocking(False)
                try:
                    while True:
                        transport.check_deadline()
                        try:
                            self.sock.do_handshake()
                            break
                        except ssl.SSLWantReadError:
                            select.select([self.sock], [], [], min(.1,
                                max(0, transport._deadline - time.monotonic())))
                        except ssl.SSLWantWriteError:
                            select.select([], [self.sock], [], min(.1,
                                max(0, transport._deadline - time.monotonic())))
                finally:
                    self.sock.settimeout(max(.001, transport._deadline-time.monotonic()))

        class HTTPHandler(urllib.request.HTTPHandler):
            def http_open(self, request):
                return self.do_open(HTTPConnection, request)

        class HTTPSHandler(urllib.request.HTTPSHandler):
            def do_open(self, http_class, request, **kwargs):
                # Let the installed stdlib supply its supported TLS arguments
                # and verified context. Only substitute our observed connection.
                return super().do_open(HTTPSConnection, request, **kwargs)

        # Standard urllib proxy, redirect, HTTP-error, and TLS validation
        # handlers are retained; only connection socket observation changes.
        self._opener = urllib.request.build_opener(HTTPHandler(), HTTPSHandler(), *handlers)

    def _connect_tcp(self, address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
        # Register before connecting. A blocking create_connection otherwise
        # hides its socket from the original cancellation owner until too late.
        self.check_deadline()
        host, port = address
        addresses = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        error = None
        pending = {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY,
                   10035, 10036, 10037}  # WinSock nonblocking connect states.
        for family, kind, proto, _, target in addresses:
            self.check_deadline()
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                self._bind(sock)
                if source_address:
                    sock.bind(source_address)
                sock.setblocking(False)
                code = sock.connect_ex(target)
                if code not in pending and code not in {0, errno.EISCONN, 10056}:
                    raise OSError(code, 'TCP connection failed')
                while code in pending:
                    self.check_deadline()
                    _, writable, failed = select.select([], [sock], [sock],
                        min(.1, max(0, self._deadline-time.monotonic())))
                    if writable or failed:
                        code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if code:
                            raise OSError(code, 'TCP connection failed')
                        break
                self.check_deadline()
                sock.settimeout(max(.001, self._deadline-time.monotonic()))
                return sock
            except OSError as exc:
                error = exc
                if sock is not None:
                    sock.close()
        if error is not None:
            raise error
        raise OSError('getaddrinfo returned no addresses')

    def _check_canceled(self):
        if self.cancel_event.is_set():
            raise OSError('Original model request canceled')

    @staticmethod
    def _shutdown(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            # Already closed sockets are terminal. The request owner still
            # must observe exit before removing its original registry entry.
            pass

    def _bind(self, sock):
        if sock is None:
            return
        with self._lock:
            self._sockets.append(sock)
            canceled = self.cancel_event.is_set()
        if canceled:
            self._shutdown(sock)
            sock.close()
            self._check_canceled()

    def cancel(self):
        self.cancel_event.set()
        with self._lock:
            sockets = tuple(self._sockets)
        # shutdown wakes an outstanding header/body read. Avoid buffered
        # response.close here: it may wait for the reader's internal lock.
        for sock in sockets:
            self._shutdown(sock)

    def _check_control_channel(self):
        if self.control_channel is None:
            return
        from .supervisor_channel import SupervisorChannelUnavailable
        try:
            self.control_channel.check()
        except SupervisorChannelUnavailable as exc:
            self.control_error = exc
            self.cancel()
            raise

    def _start_control_monitor(self):
        self._check_control_channel()
        if self.control_channel is None or self._control_monitor is not None:
            return

        def observe():
            from .supervisor_channel import SupervisorChannelUnavailable
            while not self._control_stop.wait(.25):
                try:
                    self._check_control_channel()
                except SupervisorChannelUnavailable:
                    return

        self._control_monitor = threading.Thread(target=observe,
            name='afv2-model-control-channel', daemon=True)
        self._control_monitor.start()

    def stop_control_monitor(self):
        self._control_stop.set()
        monitor = self._control_monitor
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(timeout=1.0)

    def open(self, request, *, timeout, initial_timeout=None):
        self._start_control_monitor()
        self._check_canceled()
        self._idle_timeout = timeout
        # First provider progress may include queueing/prefill latency. Only a
        # real decoded stream progress event switches back to caller idle time.
        initial_timeout = timeout if initial_timeout is None else initial_timeout
        self._deadline = time.monotonic() + initial_timeout
        return self._opener.open(request, timeout=initial_timeout)

    def check_deadline(self):
        self._check_canceled()
        if time.monotonic() >= self._deadline:
            raise TimeoutError('Model response exhausted original request timeout')

    def read_body(self, response, *, max_bytes=None):
        """Bound cumulative entity bytes, including chunked/no-length bodies.

        This is neither decoded model output size nor provider token usage.
        None preserves the existing unbounded-byte policy and its read deadline.
        """
        self.check_deadline()
        if max_bytes is None:
            body = response.read()
            self.check_deadline()
            return body
        if type(max_bytes) is not int or not 1 <= max_bytes <= 2**63 - 1:
            raise ValueError('Model response body limit must be a positive integer')
        try:
            declared = int(response.headers.get('Content-Length', ''))
        except (TypeError, ValueError):
            declared = None
        if declared is not None and declared < 0:
            declared = None
        if declared is not None and declared > max_bytes:
            self.cancel()
            raise ModelResponseTooLarge(max_bytes, 0, declared)
        body = bytearray()
        while True:
            self.check_deadline()
            # Read one sentinel byte beyond the cap to detect a missing or
            # misleading length. Never allocate the entire remote body first.
            chunk = response.read(min(65536, max_bytes - len(body) + 1))
            self.check_deadline()
            if not chunk:
                return bytes(body)
            received = len(body) + len(chunk)
            if received > max_bytes:
                self.cancel()
                raise ModelResponseTooLarge(max_bytes, received, declared)
            body.extend(chunk)

    def stream_progress(self):
        self._check_canceled()
        self._deadline = time.monotonic() + self._idle_timeout

    def read_completion(self, response, *, max_bytes=None):
        if 'text/event-stream' not in str(response.headers.get('Content-Type', '')).lower():
            import json
            return json.loads(self.read_body(response, max_bytes=max_bytes).decode('utf-8'))
        from tools.completion_stream import collect_completion, CompletionTooLarge
        try:
            return collect_completion(response, progress=self.stream_progress, max_bytes=max_bytes)
        except CompletionTooLarge as exc:
            self.cancel()
            raise ModelResponseTooLarge(exc.limit, exc.received) from None
