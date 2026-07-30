from __future__ import annotations

import logging
import os
import ssl
from http.server import ThreadingHTTPServer
from typing import Any


log = logging.getLogger("webmeet.tls")


def _bounded_number(
    name: str,
    default: str,
    minimum: float,
    maximum: float,
) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError as exc:
        raise RuntimeError(f"{name} 必须是数字") from exc
    if value < minimum or value > maximum:
        raise RuntimeError(
            f"{name} 必须在 {minimum:g} 到 {maximum:g} 之间"
        )
    return value


TLS_HANDSHAKE_TIMEOUT = _bounded_number(
    "TLS_HANDSHAKE_TIMEOUT",
    "5",
    1,
    30,
)
WEB_CLIENT_TIMEOUT = _bounded_number(
    "WEB_CLIENT_TIMEOUT",
    "60",
    5,
    600,
)
WEB_LISTEN_BACKLOG = int(
    _bounded_number(
        "WEB_LISTEN_BACKLOG",
        "128",
        16,
        1024,
    )
)


class ThreadedTLSHTTPServer(ThreadingHTTPServer):
    """HTTP server that performs TLS handshakes inside worker threads.

    Wrapping the listening socket makes SSLSocket.accept() perform the TLS
    handshake before ThreadingMixIn can dispatch the connection. One client
    that never finishes its handshake can then block every later request.
    This server accepts raw TCP first and limits each handshake independently.
    """

    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True
    request_queue_size = WEB_LISTEN_BACKLOG

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: Any,
        *,
        tls_context: ssl.SSLContext | None = None,
        bind_and_activate: bool = True,
    ):
        self.tls_context = tls_context
        self.tls_handshake_timeout = TLS_HANDSHAKE_TIMEOUT
        self.client_timeout = WEB_CLIENT_TIMEOUT
        super().__init__(
            server_address,
            request_handler_class,
            bind_and_activate=bind_and_activate,
        )

    def process_request_thread(self, request, client_address):
        active_request = request
        if self.tls_context is not None:
            try:
                request.settimeout(self.tls_handshake_timeout)
                active_request = self.tls_context.wrap_socket(
                    request,
                    server_side=True,
                    do_handshake_on_connect=False,
                )
                active_request.do_handshake()
                active_request.settimeout(self.client_timeout)
            except (OSError, ssl.SSLError) as exc:
                log.debug(
                    "TLS handshake rejected from %s: %s",
                    client_address[0],
                    exc,
                )
                try:
                    active_request.close()
                except OSError:
                    pass
                if active_request is not request:
                    try:
                        request.close()
                    except OSError:
                        pass
                return
        else:
            try:
                active_request.settimeout(self.client_timeout)
            except OSError:
                pass

        super().process_request_thread(
            active_request,
            client_address,
        )
