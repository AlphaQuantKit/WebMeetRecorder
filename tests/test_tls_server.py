import sys
import unittest
import threading
import time
from pathlib import Path
from unittest.mock import Mock


APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from tls_server import ThreadedTLSHTTPServer


class FakeSocket:
    def __init__(self, handshake_error=None):
        self.handshake_error = handshake_error
        self.timeouts = []
        self.closed = False
        self.handshakes = 0

    def settimeout(self, value):
        self.timeouts.append(value)

    def do_handshake(self):
        self.handshakes += 1
        if self.handshake_error:
            raise self.handshake_error

    def close(self):
        self.closed = True


class BlockingHandshakeSocket(FakeSocket):
    def __init__(self, started, release):
        super().__init__()
        self.started = started
        self.release = release

    def do_handshake(self):
        self.handshakes += 1
        self.started.set()
        self.release.wait(timeout=2)


class FakeTLSContext:
    def __init__(self, wrapped):
        self.wrapped = wrapped
        self.calls = []

    def wrap_socket(self, request, **options):
        self.calls.append((request, options))
        return self.wrapped


def make_server(context):
    server = object.__new__(ThreadedTLSHTTPServer)
    server.tls_context = context
    server.tls_handshake_timeout = 5
    server.client_timeout = 60
    server.finish_request = Mock()
    server.shutdown_request = Mock()
    server.handle_error = Mock()
    return server


class ThreadedTLSHTTPServerTests(unittest.TestCase):
    def test_slow_handshake_does_not_block_request_dispatch(self):
        started = threading.Event()
        release = threading.Event()
        completed = threading.Event()
        raw = FakeSocket()
        secure = BlockingHandshakeSocket(started, release)
        server = make_server(FakeTLSContext(secure))
        server.finish_request.side_effect = (
            lambda _request, _address: completed.set()
        )

        before = time.monotonic()
        server.process_request(raw, ("203.0.113.19", 49999))
        dispatch_seconds = time.monotonic() - before

        self.assertTrue(started.wait(timeout=1))
        self.assertLess(dispatch_seconds, 0.2)
        self.assertFalse(completed.is_set())
        release.set()
        self.assertTrue(completed.wait(timeout=1))

    def test_tls_handshake_runs_with_explicit_timeout(self):
        raw = FakeSocket()
        secure = FakeSocket()
        context = FakeTLSContext(secure)
        server = make_server(context)

        server.process_request_thread(raw, ("203.0.113.20", 50000))

        self.assertEqual([5], raw.timeouts)
        self.assertEqual(1, secure.handshakes)
        self.assertEqual([60], secure.timeouts)
        self.assertFalse(
            context.calls[0][1]["do_handshake_on_connect"]
        )
        server.finish_request.assert_called_once_with(
            secure,
            ("203.0.113.20", 50000),
        )
        server.shutdown_request.assert_called_once_with(secure)

    def test_incomplete_tls_client_is_closed_without_dispatch(self):
        raw = FakeSocket()
        secure = FakeSocket(TimeoutError("handshake timeout"))
        server = make_server(FakeTLSContext(secure))

        server.process_request_thread(raw, ("203.0.113.21", 50001))

        self.assertTrue(secure.closed)
        self.assertTrue(raw.closed)
        server.finish_request.assert_not_called()
        server.shutdown_request.assert_not_called()

    def test_plain_http_still_uses_worker_timeout(self):
        raw = FakeSocket()
        server = make_server(None)

        server.process_request_thread(raw, ("127.0.0.1", 50002))

        self.assertEqual([60], raw.timeouts)
        server.finish_request.assert_called_once_with(
            raw,
            ("127.0.0.1", 50002),
        )


if __name__ == "__main__":
    unittest.main()
