"""آزمون‌های lifecycle سرور با socketهای محلی و handlerهای کنترل‌شده."""

import io
import json
import logging
import socket
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from local_proxy._socket_io import SocketReader
from local_proxy.config import load_config
from local_proxy.headers import RequestHead, read_request_head
from local_proxy.logging_config import JsonFormatter
from local_proxy.server import ProxyServer


def receive_head(sock):
    data = bytearray()
    while not data.endswith(b"\r\n\r\n"):
        part = sock.recv(1)
        if not part:
            break
        data.extend(part)
    return bytes(data)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load_config(Path(__file__).resolve().parents[1] / "config.example.toml")

    def setUp(self):
        self.logger = logging.Logger(f"server-test-{id(self)}")
        self.logger.addHandler(logging.NullHandler())
        self.server = None
        self.accept_thread = None

    def make_server(self, max_connections=4, upstream_port=None):
        config = replace(
            self.base,
            server=replace(self.base.server, host="127.0.0.1", port=0),
            upstream=(replace(self.base.upstream, host="127.0.0.1", port=upstream_port)
                      if upstream_port is not None else self.base.upstream),
            application=replace(self.base.application, max_connections=max_connections),
            timeouts=replace(self.base.timeouts, client_read_seconds=0.5),
        )
        self.server = ProxyServer(config, self.logger)
        self.server._SHUTDOWN_GRACE_SECONDS = 0.05
        return self.server

    def start_server(self):
        self.accept_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.accept_thread.start()

    def connect_client(self):
        client = socket.create_connection(self.server.address, timeout=2)
        client.settimeout(2)
        self.addCleanup(client.close)
        return client

    def wait_event(self, event):
        self.assertTrue(event.wait(2), "server test synchronization timed out")

    def assert_client_closed(self, client):
        try:
            self.assertEqual(client.recv(1), b"")
        except OSError:
            # Windows may report a reset when the peer closes with unread client bytes.
            pass

    def assert_slot_released(self, server):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if server._slots.acquire(blocking=False):
                server._slots.release()
                return
            threading.Event().wait(0.01)
        self.fail("worker did not release its connection slot")

    def tearDown(self):
        if self.server is not None:
            self.server.shutdown()
        if self.accept_thread is not None:
            self.accept_thread.join(1)

    def test_http_handler_parses_once_and_server_closes_client_socket(self):
        server = self.make_server()
        self.start_server()
        calls = []
        socket_open_during_handler = []

        def fake_forward(sock, reader, config, logger, request_id, *, cancel):
            calls.append((sock, reader, request_id, cancel))
            self.assertIsInstance(reader, SocketReader)
            self.assertIs(cancel, server._cancel)
            parsed = read_request_head(reader, config.limits)
            self.assertEqual(parsed.method, "GET")
            socket_open_during_handler.append(sock.fileno() >= 0)
            return None

        with patch("local_proxy.server.forward_http_transaction", side_effect=fake_forward):
            client = self.connect_client()
            client.sendall(b"GET http://example.test/ HTTP/1.1\r\nHost: example.test\r\n\r\n")
            self.assert_client_closed(client)
        self.assertEqual(len(calls), 1)
        self.assertTrue(socket_open_during_handler[0])
        self.assert_slot_released(server)

    def test_connect_handoff_reuses_reader_and_preserves_prefetched_bytes(self):
        server = self.make_server()
        self.start_server()
        observed = {}

        class PreloadedReader(SocketReader):
            def __init__(self, sock, timeout, buffer_size, cancel=None):
                super().__init__(sock, timeout, buffer_size, cancel)
                self._buffer.extend(
                    b"CONNECT example.test:443 HTTP/1.1\r\nHost: example.test\r\n\r\n"
                    b"\x16TLS!"
                )

        def fake_forward(sock, reader, config, logger, request_id, *, cancel):
            observed["reader"] = reader
            return read_request_head(reader, config.limits)

        def fake_tunnel(sock, reader, request, config, logger, request_id, *, cancel):
            observed["same_reader"] = reader is observed["reader"]
            observed["same_socket"] = sock.fileno() >= 0
            observed["request"] = request
            observed["prefetched"] = reader.take_buffered(5)
            observed["cancel"] = cancel

        with patch("local_proxy.server.SocketReader", PreloadedReader), \
             patch("local_proxy.server.forward_http_transaction", side_effect=fake_forward), \
             patch("local_proxy.server.handle_connect_tunnel", side_effect=fake_tunnel):
            client = self.connect_client()
            client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\nHost: example.test\r\n\r\n")
            self.assert_client_closed(client)

        self.assertTrue(observed["same_reader"])
        self.assertTrue(observed["same_socket"])
        self.assertEqual(observed["request"].method, "CONNECT")
        self.assertEqual(observed["prefetched"], b"\x16TLS!")
        self.assertIs(observed["cancel"], server._cancel)

    def test_capacity_rejection_returns_503_without_starting_second_worker(self):
        server = self.make_server(max_connections=1)
        self.start_server()
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def holding_forward(sock, reader, config, logger, request_id, *, cancel):
            calls.append(request_id)
            entered.set()
            release.wait(2)
            return None

        with patch("local_proxy.server.forward_http_transaction", side_effect=holding_forward):
            first = self.connect_client()
            second = self.connect_client()
            first.sendall(b"x")
            self.wait_event(entered)
            response = bytearray()
            while not response.endswith(b"\r\n\r\n"):
                response.extend(second.recv(128))
            self.assertIn(b"503 Service Unavailable", response)
            self.assertEqual(len(calls), 1)
            release.set()
            self.assert_client_closed(first)
        self.assert_slot_released(server)

    def test_worker_start_failure_closes_socket_and_releases_slot(self):
        server = self.make_server(max_connections=1)
        self.start_server()
        real_start = threading.Thread.start

        def fail_worker(thread):
            if thread.name.startswith("local-proxy-"):
                raise RuntimeError("injected start failure")
            return real_start(thread)

        with patch.object(threading.Thread, "start", fail_worker):
            client = self.connect_client()
            self.assertEqual(client.recv(1), b"")
        self.assert_slot_released(server)
        with server._registry_lock:
            self.assertEqual(server._workers, {})

    def test_worker_exception_releases_slot_and_registry(self):
        server = self.make_server(max_connections=1)
        self.start_server()

        def fail_worker(*args, **kwargs):
            raise RuntimeError("injected handler failure")

        with patch("local_proxy.server.forward_http_transaction", side_effect=fail_worker):
            client = self.connect_client()
            client.sendall(b"x")
            self.assert_client_closed(client)
        self.assert_slot_released(server)
        with server._registry_lock:
            self.assertEqual(server._workers, {})

    def test_accept_shutdown_race_does_not_leak_slot_or_client(self):
        server = self.make_server(max_connections=1)
        dispatch_entered = threading.Event()
        continue_dispatch = threading.Event()
        original_dispatch = server._dispatch

        def delayed_dispatch(client_socket):
            dispatch_entered.set()
            continue_dispatch.wait(2)
            original_dispatch(client_socket)

        server._dispatch = delayed_dispatch
        self.start_server()
        client = self.connect_client()
        self.wait_event(dispatch_entered)
        shutdown_thread = threading.Thread(target=server.shutdown)
        shutdown_thread.start()
        shutdown_thread.join(1)
        self.assertFalse(shutdown_thread.is_alive())
        continue_dispatch.set()
        self.assertEqual(client.recv(1), b"")
        self.accept_thread.join(1)
        self.assertFalse(self.accept_thread.is_alive())
        self.assertTrue(server._slots.acquire(blocking=False))
        server._slots.release()

    def test_dispatch_after_shutdown_closes_without_503_or_worker(self):
        server = self.make_server(max_connections=1)
        server.shutdown()
        peer, accepted = socket.socketpair()
        peer.settimeout(1)
        self.addCleanup(peer.close)
        self.addCleanup(accepted.close)

        with patch("local_proxy.server.threading.Thread") as thread_factory:
            server._dispatch(accepted)
            thread_factory.assert_not_called()

        self.assertEqual(peer.recv(1), b"")
        self.assertTrue(server._slots.acquire(blocking=False))
        server._slots.release()
        with server._registry_lock:
            self.assertEqual(server._workers, {})

    def test_shutdown_racing_dispatch_releases_slot_without_worker_or_503(self):
        server = self.make_server(max_connections=1)
        peer, accepted = socket.socketpair()
        peer.settimeout(1)
        self.addCleanup(peer.close)
        self.addCleanup(accepted.close)
        underlying_slots = server._slots
        acquire_entered = threading.Event()
        continue_acquire = threading.Event()

        class GatedSlots:
            def acquire(self, blocking=False):
                acquire_entered.set()
                if not continue_acquire.wait(2):
                    raise AssertionError("dispatch semaphore gate timed out")
                return underlying_slots.acquire(blocking=blocking)

            def release(self):
                underlying_slots.release()

        server._slots = GatedSlots()
        dispatch_errors = []

        def dispatch():
            try:
                server._dispatch(accepted)
            except Exception as exc:
                dispatch_errors.append(exc)

        dispatch_thread = threading.Thread(target=dispatch)
        dispatch_thread.start()
        self.wait_event(acquire_entered)
        server.shutdown()

        try:
            with patch("local_proxy.server.threading.Thread") as thread_factory:
                continue_acquire.set()
                dispatch_thread.join(2)
                self.assertFalse(dispatch_thread.is_alive())
                thread_factory.assert_not_called()
        finally:
            continue_acquire.set()

        self.assertEqual(dispatch_errors, [])
        self.assertEqual(peer.recv(1), b"")
        self.assertTrue(underlying_slots.acquire(blocking=False))
        underlying_slots.release()
        with server._registry_lock:
            self.assertEqual(server._workers, {})

    def test_shutdown_cancellation_reaches_http_handler(self):
        server = self.make_server(max_connections=1)
        server._SHUTDOWN_GRACE_SECONDS = 0.01
        self.start_server()
        entered = threading.Event()
        cancelled = threading.Event()

        def wait_for_cancel(sock, reader, config, logger, request_id, *, cancel):
            entered.set()
            if cancel.wait(2):
                cancelled.set()
            return None

        with patch("local_proxy.server.forward_http_transaction", side_effect=wait_for_cancel):
            client = self.connect_client()
            client.sendall(b"x")
            self.wait_event(entered)
            server.shutdown()
        self.assertTrue(cancelled.is_set())
        self.assertTrue(server._cancel.is_set())
        self.assert_client_closed(client)

    def test_shutdown_cancellation_reaches_connect_tunnel(self):
        server = self.make_server(max_connections=1)
        server._SHUTDOWN_GRACE_SECONDS = 0.01
        self.start_server()
        entered = threading.Event()
        cancelled = threading.Event()
        request = RequestHead("CONNECT", "example.test:443", "HTTP/1.1",
                              (("Host", "example.test:443"),))

        def handoff(sock, reader, config, logger, request_id, *, cancel):
            return request

        def wait_tunnel(sock, reader, request, config, logger, request_id, *, cancel):
            entered.set()
            if cancel.wait(2):
                cancelled.set()

        with patch("local_proxy.server.forward_http_transaction", side_effect=handoff), \
             patch("local_proxy.server.handle_connect_tunnel", side_effect=wait_tunnel):
            client = self.connect_client()
            client.sendall(b"x")
            self.wait_event(entered)
            server.shutdown()
        self.assertTrue(cancelled.is_set())
        self.assertTrue(server._cancel.is_set())
        self.assert_client_closed(client)

    def test_malformed_request_is_mapped_before_dispatch(self):
        server = self.make_server()
        self.start_server()
        client = self.connect_client()
        client.sendall(b"not an HTTP request\r\n\r\n")
        response = bytearray()
        while not response.endswith(b"\r\n\r\n"):
            part = client.recv(256)
            if not part:
                break
            response.extend(part)
        self.assertIn(b"400 Bad Request", response)
        self.assert_client_closed(client)

    def test_rejected_connect_is_logged_before_tunnel_dispatch(self):
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        handler.setFormatter(JsonFormatter())
        self.logger.addHandler(handler)
        server = self.make_server()
        self.start_server()
        with patch("local_proxy.server.handle_connect_tunnel") as tunnel:
            client = self.connect_client()
            client.sendall(
                b"CONNECT dl.google.com:443 HTTP/1.1\r\n"
                b"Host: other.example\r\n"
                b"Authorization: fake-secret\r\n\r\n"
            )
            response = receive_head(client)
            self.assertIn(b"HTTP/1.1 400 Bad Request", response)
            self.assert_client_closed(client)
            tunnel.assert_not_called()
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        failure = next(record for record in records if record["event"] == "request_failed")
        self.assertEqual(failure["failure_code"], "connect_authority_mismatch")
        self.assertEqual(failure["method"], "CONNECT")
        self.assertEqual(failure["target_kind"], "connect_authority")
        self.assertEqual(failure["host_count"], 1)
        self.assertFalse(failure["host_port_present"])
        self.assertTrue(failure["connect_authority_port_present"])
        self.assertEqual(failure["authority_comparison"], "mismatch")
        self.assertNotIn("connect_started", [record["event"] for record in records])
        rendered = output.getvalue()
        self.assertNotIn("dl.google.com", rendered)
        self.assertNotIn("other.example", rendered)
        self.assertNotIn("fake-secret", rendered)

    def test_real_http_transaction_closes_its_upstream_and_server_closes_client(self):
        upstream_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        upstream_listener.bind(("127.0.0.1", 0))
        upstream_listener.listen(1)
        upstream_listener.settimeout(2)
        self.addCleanup(upstream_listener.close)
        server = self.make_server(upstream_port=upstream_listener.getsockname()[1])
        self.start_server()
        client = self.connect_client()
        client.sendall(b"GET http://example.test/path HTTP/1.1\r\nHost: example.test\r\n\r\n")
        upstream, _ = upstream_listener.accept()
        with upstream:
            upstream.settimeout(2)
            self.assertIn(b"GET http://example.test/path HTTP/1.1", receive_head(upstream))
            upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            response = receive_head(client)
            self.assertIn(b"200 OK", response)
            self.assertEqual(client.recv(2), b"ok")
            self.assertEqual(upstream.recv(1), b"")
        self.assert_client_closed(client)


if __name__ == "__main__":
    unittest.main()
