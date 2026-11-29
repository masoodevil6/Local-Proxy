"""آزمون‌های End-to-End با ProxyServer و upstreamهای واقعی loopback."""

import logging
import select
import socket
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from local_proxy._socket_io import SocketReader
from local_proxy.config import load_config
from local_proxy.server import ProxyServer


def _listener():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(3)
    return listener


def _recv_head(sock):
    data = bytearray()
    marker = b"\r\n\r\n"
    while marker not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise EOFError("connection closed before HTTP head completed")
        data.extend(chunk)
        if len(data) > 131072:
            raise AssertionError("test peer received an unexpectedly large HTTP head")
    end = data.index(marker) + len(marker)
    return bytes(data[:end]), bytes(data[end:])


def _recv_exact(sock, size, initial=b""):
    data = bytearray(initial)
    while len(data) < size:
        chunk = sock.recv(min(65536, size - len(data)))
        if not chunk:
            raise EOFError(f"connection closed after {len(data)} of {size} bytes")
        data.extend(chunk)
    return bytes(data[:size]), bytes(data[size:])


def _recv_to_eof(sock, initial=b""):
    data = bytearray(initial)
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return bytes(data)
        data.extend(chunk)


def _header_value(head, wanted):
    for line in head.split(b"\r\n")[1:]:
        if b":" not in line:
            continue
        name, value = line.split(b":", 1)
        if name.strip().lower() == wanted.lower().encode("ascii"):
            return value.strip()
    return None


def _read_request(sock):
    head, extra = _recv_head(sock)
    raw_length = _header_value(head, "content-length")
    length = int(raw_length) if raw_length is not None else 0
    body, remainder = _recv_exact(sock, length, extra)
    return head, body, remainder


def _read_response(sock):
    head, extra = _recv_head(sock)
    raw_length = _header_value(head, "content-length")
    length = int(raw_length) if raw_length is not None else 0
    body, remainder = _recv_exact(sock, length, extra)
    return head, body, remainder


def _status(head):
    return int(head.split(b"\r\n", 1)[0].split(b" ", 2)[1])


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_config = load_config(
            Path(__file__).resolve().parents[1] / "config.example.toml"
        )

    def setUp(self):
        self.logger = logging.Logger(f"e2e-{id(self)}")
        self.logger.addHandler(logging.NullHandler())
        self.server = None
        self.accept_thread = None

    def make_server(self, upstream_port, *, max_connections=4, upstream_io=2.0,
                    tunnel_idle=2.0, stream_buffer=512, allowed_ports=None,
                    shutdown_grace=0.05):
        base = self.base_config
        config = replace(
            base,
            server=replace(base.server, host="127.0.0.1", port=0),
            upstream=replace(base.upstream, host="127.0.0.1", port=upstream_port),
            application=replace(base.application, max_connections=max_connections),
            timeouts=replace(base.timeouts, client_read_seconds=2.0,
                             upstream_connect_seconds=1.0,
                             upstream_io_seconds=upstream_io,
                             tunnel_idle_seconds=tunnel_idle),
            limits=replace(base.limits, stream_buffer_bytes=stream_buffer),
            connect=(replace(base.connect, allowed_ports=allowed_ports)
                     if allowed_ports is not None else base.connect),
        )
        self.server = ProxyServer(config, self.logger)
        self.server._SHUTDOWN_GRACE_SECONDS = shutdown_grace
        self.accept_thread = threading.Thread(
            target=self.server.serve_forever, name="e2e-proxy-accept", daemon=True
        )
        self.accept_thread.start()

        def stop_server():
            self.server.shutdown()
            self.accept_thread.join(2)
            self.assertFalse(self.accept_thread.is_alive(), "ProxyServer accept thread leaked")

        self.addCleanup(stop_server)
        return self.server

    def make_client(self):
        client = socket.create_connection(self.server.address, timeout=3)
        client.settimeout(3)
        self.addCleanup(client.close)
        return client

    def make_upstream_listener(self):
        listener = _listener()
        self.addCleanup(listener.close)
        return listener

    def accept_upstream(self, listener):
        upstream, _ = listener.accept()
        upstream.settimeout(3)
        self.addCleanup(upstream.close)
        return upstream

    def assert_client_eof(self, client):
        try:
            self.assertEqual(client.recv(1), b"")
        except ConnectionResetError:
            # Windows can report RST when the peer closes with unread client data.
            pass

    def wait_slot_released(self):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.server._slots.acquire(blocking=False):
                self.server._slots.release()
                return
            threading.Event().wait(0.005)
        self.fail("ProxyServer worker did not release max_connections slot")

    def wait_worker_count(self, count):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.server._registry_lock:
                if len(self.server._workers) == count:
                    return
            threading.Event().wait(0.005)
        self.fail(f"ProxyServer worker count did not reach {count}")

    def wait_workers_empty(self):
        self.wait_worker_count(0)

    def test_http_route_rewrite_streams_body_and_closes_single_request_connection(self):
        listener = self.make_upstream_listener()
        self.make_server(listener.getsockname()[1])
        client = self.make_client()
        first = (
            b"POST http://dl.google.com/android/repository/package.zip?channel=stable HTTP/1.1\r\n"
            b"Host: dl.google.com\r\nX-Allowed: preserved\r\n"
            b"Proxy-Authorization: must-not-forward\r\nContent-Length: 4\r\n\r\nDATA"
        )
        second = b"GET http://second.invalid/ HTTP/1.1\r\nHost: second.invalid\r\n\r\n"
        real_getaddrinfo = socket.getaddrinfo

        def local_only_resolution(host, *args, **kwargs):
            self.assertEqual(host, "127.0.0.1", "origin resolution/direct connection attempted")
            return real_getaddrinfo(host, *args, **kwargs)

        with patch("local_proxy.http_forward.socket.getaddrinfo",
                   side_effect=local_only_resolution):
            client.sendall(first + second)
            upstream = self.accept_upstream(listener)
            with upstream:
                request_head, request_body, remainder = _read_request(upstream)
                self.assertEqual(
                    request_head.split(b"\r\n", 1)[0],
                    b"POST http://redirector.gvt1.com/edgedl/android/repository/package.zip?channel=stable HTTP/1.1",
                )
                self.assertEqual(_header_value(request_head, "host"), b"redirector.gvt1.com")
                self.assertIn(b"X-Allowed: preserved", request_head)
                self.assertIsNone(_header_value(request_head, "proxy-authorization"))
                self.assertEqual(request_body, b"DATA")
                self.assertEqual(remainder, b"")
                self.assertEqual(upstream.getpeername()[0], "127.0.0.1")

                upstream.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n"
                    b"X-Response: preserved\r\n\r\nHELLO"
                )
                response_head, response_body, extra = _read_response(client)
                self.assertEqual(_status(response_head), 200)
                self.assertEqual(response_body, b"HELLO")
                self.assertEqual(extra, b"")
                self.assertEqual(_header_value(response_head, "x-response"), b"preserved")
                self.assertEqual(upstream.recv(1), b"")

        self.assert_client_eof(client)
        self.wait_workers_empty()
        listener.setblocking(False)
        with self.assertRaises(BlockingIOError):
            listener.accept()
        self.wait_slot_released()

    def test_http_upstream_disconnect_before_response_maps_to_502_and_releases_slot(self):
        listener = self.make_upstream_listener()
        self.make_server(listener.getsockname()[1])
        client = self.make_client()
        client.sendall(b"GET http://origin.invalid/resource HTTP/1.1\r\nHost: origin.invalid\r\n\r\n")
        upstream = self.accept_upstream(listener)
        _read_request(upstream)
        upstream.close()
        response_head, body, _ = _read_response(client)
        self.assertEqual(_status(response_head), 502)
        self.assertEqual(body, b"")
        self.assert_client_eof(client)
        self.wait_workers_empty()
        self.wait_slot_released()

    def test_http_upstream_response_timeout_maps_to_504_and_closes_upstream(self):
        listener = self.make_upstream_listener()
        self.make_server(listener.getsockname()[1], upstream_io=0.2)
        client = self.make_client()
        client.sendall(b"GET http://origin.invalid/slow HTTP/1.1\r\nHost: origin.invalid\r\n\r\n")
        upstream = self.accept_upstream(listener)
        with upstream:
            _read_request(upstream)
            response_head, body, _ = _read_response(client)
            self.assertEqual(_status(response_head), 504)
            self.assertEqual(body, b"")
            self.assertEqual(upstream.recv(1), b"")
        self.assert_client_eof(client)
        self.wait_workers_empty()
        self.wait_slot_released()

    def test_http_truncated_final_body_closes_without_replacement_response(self):
        listener = self.make_upstream_listener()
        self.make_server(listener.getsockname()[1])
        client = self.make_client()
        client.sendall(b"GET http://origin.invalid/truncated HTTP/1.1\r\nHost: origin.invalid\r\n\r\n")
        upstream = self.accept_upstream(listener)
        with upstream:
            _read_request(upstream)
            upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nok")
            upstream.shutdown(socket.SHUT_WR)
            response_head, initial = _recv_head(client)
            self.assertEqual(_status(response_head), 200)
            observed = _recv_to_eof(client, initial)
            self.assertEqual(observed, b"ok")
        self.wait_workers_empty()
        self.wait_slot_released()

    def test_capacity_503_and_worker_slot_reuse_after_completion(self):
        listener = self.make_upstream_listener()
        server = self.make_server(listener.getsockname()[1], max_connections=1)
        first = self.make_client()
        first.sendall(b"GET http://one.invalid/ HTTP/1.1\r\nHost: one.invalid\r\n\r\n")
        upstream_one = self.accept_upstream(listener)
        _read_request(upstream_one)

        second = self.make_client()
        second.sendall(b"GET http://two.invalid/ HTTP/1.1\r\nHost: two.invalid\r\n\r\n")
        rejected_head, rejected_body, _ = _read_response(second)
        self.assertEqual(_status(rejected_head), 503)
        self.assertEqual(rejected_body, b"")
        self.assert_client_eof(second)
        listener.setblocking(False)
        with self.assertRaises(BlockingIOError):
            listener.accept()
        listener.settimeout(3)

        upstream_one.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\none")
        first_head, first_body, _ = _read_response(first)
        self.assertEqual(_status(first_head), 200)
        self.assertEqual(first_body, b"one")
        self.assert_client_eof(first)
        self.assertEqual(upstream_one.recv(1), b"")
        upstream_one.close()
        self.wait_slot_released()

        third = self.make_client()
        third.sendall(b"GET http://three.invalid/ HTTP/1.1\r\nHost: three.invalid\r\n\r\n")
        upstream_three = self.accept_upstream(listener)
        with upstream_three:
            request_head, _, _ = _read_request(upstream_three)
            self.assertIn(b"GET http://three.invalid/ HTTP/1.1", request_head)
            upstream_three.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")
            third_head, _ = _recv_head(third)
            self.assertEqual(_status(third_head), 204)
        self.assert_client_eof(third)
        self.assertIs(server, self.server)
        self.wait_workers_empty()
        self.wait_slot_released()

    def test_shutdown_cancels_http_request_head_and_releases_worker(self):
        listener = self.make_upstream_listener()
        self.make_server(listener.getsockname()[1], shutdown_grace=0.02)
        client = self.make_client()
        client.sendall(b"GET http://origin.invalid/ HTTP/1.1\r\nHost: origin.invalid\r\nX-Pending:")
        self.wait_worker_count(1)
        self.server.shutdown()
        self.assert_client_eof(client)
        self.assertTrue(self.server._cancel.is_set())
        self.assertEqual(self.server._workers, {})
        self.assertTrue(self.server._slots.acquire(blocking=False))
        self.server._slots.release()
        listener.setblocking(False)
        with self.assertRaises(BlockingIOError):
            listener.accept()

    def test_connect_prefetch_bidirectional_large_payload_and_half_close(self):
        listener = self.make_upstream_listener()
        upstream_port = listener.getsockname()[1]
        server = self.make_server(upstream_port, stream_buffer=128, tunnel_idle=3)
        client_prefetch = b"CLIENT-PREFETCH:"
        upstream_prefetch = b"UPSTREAM-PREFETCH:"
        prefetched = {"client": threading.Event(), "upstream": threading.Event()}
        snapshots = {}
        snapshots_lock = threading.Lock()

        class PrefetchingReader(SocketReader):
            def __init__(self, sock, timeout, buffer_size, cancel=None):
                super().__init__(sock, timeout, buffer_size, cancel)
                self.kind = "upstream" if sock.getpeername()[1] == upstream_port else "client"
                self._primed = False

            def readline(self, size=-1):
                line = super().readline(size)
                self._observe_prefetch(line, time.monotonic() + 2)
                return line

            def readline_with_deadline(self, size, deadline):
                line = super().readline_with_deadline(size, deadline)
                self._observe_prefetch(line, deadline)
                return line

            def _observe_prefetch(self, line, deadline):
                if line == b"\r\n" and not self._primed:
                    self._primed = True
                    if not self._buffer:
                        data = self._receive(deadline)
                        if data:
                            self._buffer.extend(data)
                    with snapshots_lock:
                        snapshots[self.kind] = bytes(self._buffer)
                    prefetched[self.kind].set()

        real_getaddrinfo = socket.getaddrinfo

        def local_only_resolution(host, *args, **kwargs):
            self.assertEqual(host, "127.0.0.1", "CONNECT attempted direct origin resolution")
            return real_getaddrinfo(host, *args, **kwargs)

        with patch("local_proxy.connect_tunnel.socket.getaddrinfo",
                   side_effect=local_only_resolution), \
             patch("local_proxy.server.SocketReader", PrefetchingReader), \
             patch("local_proxy.connect_tunnel.SocketReader", PrefetchingReader):
            client = self.make_client()
            client.sendall(
                b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n"
                + client_prefetch
            )
            upstream = self.accept_upstream(listener)
            with upstream:
                connect_head, early_bytes = _recv_head(upstream)
                self.assertEqual(connect_head.split(b"\r\n", 1)[0],
                                 b"CONNECT example.com:443 HTTP/1.1")
                self.assertEqual(_header_value(connect_head, "host"), b"example.com:443")
                self.assertIsNone(_header_value(connect_head, "connection"))
                self.assertIsNone(_header_value(connect_head, "proxy-authorization"))
                self.assertIsNone(_header_value(connect_head, "content-length"))
                self.assertIsNone(_header_value(connect_head, "transfer-encoding"))
                self.assertEqual(early_bytes, b"")
                self.assertTrue(prefetched["client"].wait(2))
                self.assertTrue(snapshots["client"].startswith(client_prefetch))
                readable, _, _ = select.select([upstream], [], [], 0.05)
                self.assertEqual(readable, [], "tunnel bytes sent before upstream 2xx")

                upstream.sendall(
                    b"HTTP/1.1 200 Connection Established\r\n"
                    b"Content-Length: 999\r\nTransfer-Encoding: chunked\r\n"
                    b"Connection: X-Remove\r\nX-Remove: hidden\r\nX-Keep: yes\r\n\r\n"
                    + upstream_prefetch
                )
                response_head, initial_tunnel_bytes = _recv_head(client)
                self.assertEqual(_status(response_head), 200)
                self.assertIsNone(_header_value(response_head, "content-length"))
                self.assertIsNone(_header_value(response_head, "transfer-encoding"))
                self.assertIsNone(_header_value(response_head, "connection"))
                self.assertIsNone(_header_value(response_head, "x-remove"))
                self.assertEqual(_header_value(response_head, "x-keep"), b"yes")
                self.assertTrue(prefetched["upstream"].wait(2))
                self.assertTrue(snapshots["upstream"].startswith(upstream_prefetch))
                client_data, client_remainder = _recv_exact(
                    client, len(upstream_prefetch), initial_tunnel_bytes
                )
                self.assertEqual(client_data, upstream_prefetch)

                client_payload = bytes(range(256)) * 40 + b"tail"
                sender_errors = []

                def send_client_payload():
                    try:
                        client.sendall(client_payload)
                        client.shutdown(socket.SHUT_WR)
                    except Exception as exc:
                        sender_errors.append(exc)

                sender = threading.Thread(target=send_client_payload, daemon=True)
                sender.start()
                received_client, _ = _recv_exact(
                    upstream, len(client_prefetch) + len(client_payload), early_bytes
                )
                self.assertEqual(received_client, client_prefetch + client_payload)
                self.assertEqual(upstream.recv(1), b"")
                sender.join(2)
                self.assertFalse(sender.is_alive())
                self.assertEqual(sender_errors, [])

                upstream_payload = b"R" * 8193
                upstream.sendall(upstream_payload)
                upstream.shutdown(socket.SHUT_WR)
                received_upstream, _ = _recv_exact(
                    client, len(upstream_payload), client_remainder
                )
                self.assertEqual(received_upstream, upstream_payload)
                self.assertEqual(client.recv(1), b"")
                self.assertEqual(upstream.recv(1), b"")

        self.wait_workers_empty()
        self.wait_slot_released()

    def test_connect_upstream_eof_keeps_client_to_upstream_half_open(self):
        listener = self.make_upstream_listener()
        self.make_server(listener.getsockname()[1])
        client = self.make_client()
        client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        upstream = self.accept_upstream(listener)
        with upstream:
            _recv_head(upstream)
            upstream.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            response_head, initial = _recv_head(client)
            self.assertEqual(_status(response_head), 200)
            self.assertEqual(initial, b"")

            upstream.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv(1), b"")
            later_client_data = b"client-write-after-upstream-eof"
            client.sendall(later_client_data)
            self.assertEqual(_recv_exact(upstream, len(later_client_data))[0], later_client_data)
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(upstream.recv(1), b"")

        self.wait_slot_released()

    def test_connect_disallowed_port_returns_403_without_upstream_connection(self):
        listener = self.make_upstream_listener()
        self.make_server(listener.getsockname()[1], allowed_ports=(443,))
        client = self.make_client()
        client.sendall(b"CONNECT example.com:80 HTTP/1.1\r\nHost: example.com:80\r\n\r\n")
        response_head, body, _ = _read_response(client)
        self.assertEqual(_status(response_head), 403)
        self.assertEqual(body, b"")
        self.assert_client_eof(client)
        readable, _, _ = select.select([listener], [], [], 0.05)
        self.assertEqual(readable, [], "disallowed CONNECT reached configured upstream")
        self.wait_slot_released()

    def test_connect_non_2xx_becomes_local_502_without_upstream_body_or_headers(self):
        listener = self.make_upstream_listener()
        self.make_server(listener.getsockname()[1])
        client = self.make_client()
        client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        upstream = self.accept_upstream(listener)
        with upstream:
            request_head, _, _ = _read_request(upstream)
            self.assertIsNone(_header_value(request_head, "connection"))
            upstream.sendall(
                b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                b"Proxy-Authenticate: Basic realm=secret\r\nContent-Length: 6\r\n\r\nsecret"
            )
            response_head, body, _ = _read_response(client)
            self.assertEqual(_status(response_head), 502)
            self.assertEqual(body, b"")
            self.assertIsNone(_header_value(response_head, "proxy-authenticate"))
        self.assert_client_eof(client)
        self.wait_slot_released()

    def test_connect_idle_timeout_closes_tunnel_and_upstream(self):
        listener = self.make_upstream_listener()
        self.make_server(listener.getsockname()[1], tunnel_idle=0.15)
        client = self.make_client()
        client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        upstream = self.accept_upstream(listener)
        with upstream:
            _recv_head(upstream)
            upstream.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            response_head, _ = _recv_head(client)
            self.assertEqual(_status(response_head), 200)
            self.assertEqual(client.recv(1), b"")
            self.assertEqual(upstream.recv(1), b"")
        self.wait_slot_released()

    def test_shutdown_cancels_connect_relay_and_server_closes_client(self):
        listener = self.make_upstream_listener()
        self.make_server(listener.getsockname()[1], tunnel_idle=30, shutdown_grace=0.02)
        client = self.make_client()
        client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        upstream = self.accept_upstream(listener)
        with upstream:
            _recv_head(upstream)
            upstream.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            response_head, _ = _recv_head(client)
            self.assertEqual(_status(response_head), 200)
            self.server.shutdown()
            self.assertTrue(self.server._cancel.is_set())
            self.assertEqual(upstream.recv(1), b"")
        self.assert_client_eof(client)
        self.assertEqual(self.server._workers, {})
        self.assertTrue(self.server._slots.acquire(blocking=False))
        self.server._slots.release()


if __name__ == "__main__":
    unittest.main()
