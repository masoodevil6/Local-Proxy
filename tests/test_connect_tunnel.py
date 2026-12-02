"""آزمون‌های CONNECT tunnel با socketهای محلی."""

import io
import logging
import select
import socket
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from local_proxy._socket_io import CancelledIO, SocketReader, SocketWriter
from local_proxy.config import load_config
from local_proxy.connect_tunnel import (_read_response_head_with_deadline,
                                        _read_upstream_response, _write_all,
                                        handle_connect_tunnel)
from local_proxy.connect_tunnel import _relay
from local_proxy.headers import RequestHead, read_request_head


def receive_head(sock):
    data = bytearray()
    while not data.endswith(b"\r\n\r\n"):
        part = sock.recv(1)
        if not part:
            break
        data.extend(part)
    return bytes(data)


def receive_exact(sock, length):
    data = bytearray()
    while len(data) < length:
        part = sock.recv(length - len(data))
        if not part:
            break
        data.extend(part)
    return bytes(data)


class ConnectTunnelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load_config(Path(__file__).resolve().parents[1] / "config.example.toml")

    def setUp(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(2)
        self.listener.settimeout(2)
        self.addCleanup(self.listener.close)
        self.client, self.proxy = socket.socketpair()
        self.client.settimeout(3)
        self.proxy.setblocking(False)
        self.addCleanup(self.client.close)
        self.addCleanup(self.proxy.close)
        limits = replace(self.base.limits, stream_buffer_bytes=128, max_header_bytes=8192)
        timeouts = replace(self.base.timeouts, upstream_connect_seconds=1,
                           upstream_io_seconds=0.5, tunnel_idle_seconds=2)
        self.config = replace(self.base,
                              upstream=replace(self.base.upstream, host="127.0.0.1",
                                               port=self.listener.getsockname()[1]),
                              limits=limits, timeouts=timeouts)
        self.reader = SocketReader(self.proxy, 0.5, 128)
        self.logger = logging.Logger(f"connect-test-{id(self)}")
        self.logger.addHandler(logging.NullHandler())
        self.errors = []
        self.request = RequestHead("CONNECT", "example.com:443", "HTTP/1.1",
                                   (("Host", "example.com:443"),
                                    ("Proxy-Authorization", "must-not-forward"),
                                    ("X-Private", "must-not-forward")))

    def start_tunnel(self, request=None, cancel=None):
        def run():
            try:
                handle_connect_tunnel(self.proxy, self.reader, request or self.request,
                                      self.config, self.logger, "tunnel-test", cancel=cancel)
            except Exception as exc:
                self.errors.append(exc)
        thread = threading.Thread(target=run, name="connect-tunnel-test")
        thread.start()
        return thread

    def accept_upstream(self):
        upstream, _ = self.listener.accept()
        upstream.settimeout(3)
        return upstream

    def assert_connect_request(self, upstream):
        request = receive_head(upstream)
        self.assertIn(b"CONNECT example.com:443 HTTP/1.1\r\n", request)
        self.assertIn(b"Host: example.com:443\r\n", request)
        self.assertNotIn(b"Connection: close\r\n", request)
        self.assertNotIn(b"Connection:", request)
        self.assertNotIn(b"Proxy-Authorization", request)
        self.assertNotIn(b"X-Private", request)
        self.assertNotIn(b"Content-Length", request)
        self.assertNotIn(b"Transfer-Encoding", request)
        return request

    def finish(self, thread):
        thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.errors, [])
        self.assertTrue(self.proxy.fileno() >= 0)

    def assert_success_status(self, status):
        cancel = threading.Event()
        thread = self.start_tunnel(cancel=cancel)
        upstream = self.accept_upstream()
        with upstream:
            self.assert_connect_request(upstream)
            upstream.sendall(f"HTTP/1.1 {status} Tunnel\r\n\r\n".encode())
            self.assertEqual(receive_head(self.client),
                             f"HTTP/1.1 {status} Tunnel\r\n\r\n".encode())
            cancel.set()
            self.assertEqual(self.client.recv(1), b"")
        self.finish(thread)

    def test_success_status_200(self):
        self.assert_success_status(200)

    def test_success_status_201(self):
        self.assert_success_status(201)

    def test_success_status_299(self):
        self.assert_success_status(299)

    def test_host_without_port_uses_port_from_connect_target(self):
        self.request = replace(
            self.request,
            headers=(("Host", "EXAMPLE.COM"),
                     ("Proxy-Authorization", "must-not-forward"),
                     ("X-Private", "must-not-forward")),
        )
        self.assert_success_status(200)

    def test_disallowed_port_does_not_connect_upstream(self):
        self.config = replace(self.config, connect=replace(self.config.connect, allowed_ports=()))
        thread = self.start_tunnel()
        self.assertIn(b"HTTP/1.1 403 Forbidden", receive_head(self.client))
        self.finish(thread)
        self.assertEqual(select.select([self.listener], [], [], 0)[0], [])

    def test_invalid_request_is_rejected_without_upstream_connection(self):
        request = RequestHead("GET", "http://example.com/", "HTTP/1.1", (("Host", "example.com"),))
        thread = self.start_tunnel(request)
        self.assertIn(b"HTTP/1.1 400 Bad Request", receive_head(self.client))
        self.finish(thread)
        self.assertEqual(select.select([self.listener], [], [], 0)[0], [])

    def test_non_2xx_and_407_are_replaced_with_local_502(self):
        for status in (403, 407):
            with self.subTest(status=status):
                thread = self.start_tunnel()
                upstream = self.accept_upstream()
                self.assert_connect_request(upstream)
                upstream.sendall(f"HTTP/1.1 {status} Denied\r\nX-Secret: hidden\r\n"
                                 "Content-Length: 4\r\n\r\nbody".encode())
                with upstream:
                    response = receive_head(self.client)
                    self.assertIn(b"HTTP/1.1 502 Bad Gateway", response)
                    self.assertNotIn(b"X-Secret", response)
                    self.assertNotIn(b"Denied", response)
                    self.assertNotIn(b"body", response)
                    self.assertEqual(upstream.recv(1), b"")
                self.finish(thread)

    def test_incomplete_and_invalid_upstream_response_map_to_502(self):
        for payload in (b"HTTP/1.1 200", b"not a status line\r\n\r\n"):
            with self.subTest(payload=payload):
                thread = self.start_tunnel()
                upstream = self.accept_upstream()
                self.assert_connect_request(upstream)
                upstream.sendall(payload)
                upstream.close()
                self.assertIn(b"HTTP/1.1 502 Bad Gateway", receive_head(self.client))
                self.finish(thread)

    def test_upstream_response_header_limit_maps_to_502(self):
        self.config = replace(self.config, limits=replace(self.config.limits, max_header_bytes=48))
        thread = self.start_tunnel()
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        upstream.sendall(b"HTTP/1.1 200 OK\r\nX-Large: " + b"a" * 80 + b"\r\n\r\n")
        self.assertIn(b"HTTP/1.1 502 Bad Gateway", receive_head(self.client))
        upstream.close()
        self.finish(thread)

    def test_upstream_response_timeout_maps_to_504(self):
        self.config = replace(self.config, timeouts=replace(self.config.timeouts,
                                                            upstream_io_seconds=0.15))
        thread = self.start_tunnel()
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        self.assertIn(b"HTTP/1.1 504 Gateway Timeout", receive_head(self.client))
        upstream.close()
        self.finish(thread)

    def test_aggregate_response_head_timeout_maps_to_504(self):
        with patch("local_proxy.connect_tunnel._read_upstream_response",
                   side_effect=TimeoutError("absolute upstream deadline expired")):
            thread = self.start_tunnel()
            upstream = self.accept_upstream()
            self.assert_connect_request(upstream)
            self.assertIn(b"HTTP/1.1 504 Gateway Timeout", receive_head(self.client))
            upstream.close()
            self.finish(thread)

    def test_2xx_framing_headers_are_removed_and_extra_bytes_are_relayed(self):
        thread = self.start_tunnel()
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n"
                         b"Transfer-Encoding: chunked\r\nConnection: X-Remove\r\n"
                         b"X-Remove: hidden\r\nX-Keep: one\r\n\r\nUPSTREAM")
        response = receive_head(self.client)
        self.assertIn(b"HTTP/1.1 200 OK", response)
        self.assertNotIn(b"Content-Length", response)
        self.assertNotIn(b"Transfer-Encoding", response)
        self.assertNotIn(b"X-Remove", response)
        self.assertIn(b"X-Keep: one", response)
        self.assertEqual(receive_exact(self.client, 8), b"UPSTREAM")
        self.client.sendall(b"CLIENT")
        self.assertEqual(receive_exact(upstream, 6), b"CLIENT")
        self.client.shutdown(socket.SHUT_WR)
        self.assertEqual(upstream.recv(1), b"")
        upstream.sendall(b"LAST")
        upstream.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_exact(self.client, 4), b"LAST")
        self.assertEqual(self.client.recv(1), b"")
        upstream.close()
        self.finish(thread)

    def test_informational_responses_are_filtered_and_101_is_rejected(self):
        thread = self.start_tunnel()
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        upstream.sendall(b"HTTP/1.1 100 Continue\r\nContent-Length: 2\r\n\r\n"
                         b"HTTP/1.1 103 Early Hints\r\nConnection: X-Remove\r\n"
                         b"X-Remove: hidden\r\nLink: </a>\r\n\r\n"
                         b"HTTP/1.1 200 OK\r\n\r\n")
        first = receive_head(self.client)
        self.assertIn(b"103 Early Hints", first)
        self.assertNotIn(b"100 Continue", first)
        self.assertNotIn(b"X-Remove", first)
        self.assertIn(b"Link: </a>", first)
        second = receive_head(self.client)
        self.assertIn(b"200 OK", second)
        self.client.shutdown(socket.SHUT_WR)
        upstream.shutdown(socket.SHUT_WR)
        self.client.recv(1)
        upstream.close()
        self.finish(thread)

    def test_101_is_rejected_without_forwarding_upgrade(self):
        thread = self.start_tunnel()
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        upstream.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: secret\r\n\r\n")
        response = receive_head(self.client)
        self.assertIn(b"HTTP/1.1 502 Bad Gateway", response)
        self.assertNotIn(b"101 Switching", response)
        self.assertNotIn(b"Upgrade", response)
        self.assertEqual(upstream.recv(1), b"")
        upstream.close()
        self.finish(thread)

    def test_informational_response_limit(self):
        thread = self.start_tunnel()
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        upstream.sendall(b"HTTP/1.1 100 Continue\r\n\r\n" * 101)
        self.assertIn(b"HTTP/1.1 502 Bad Gateway", receive_head(self.client))
        upstream.close()
        self.finish(thread)

    def test_prefetched_client_bytes_are_delivered_before_later_bytes(self):
        self.client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\nFIRST")
        parsed = read_request_head(self.reader, self.config.limits)
        self.assertEqual(parsed.method, "CONNECT")
        self.assertEqual(bytes(self.reader._buffer), b"FIRST")
        thread = self.start_tunnel(parsed)
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        self.assertIn(b"200 OK", receive_head(self.client))
        self.client.sendall(b"SECOND")
        self.assertEqual(receive_exact(upstream, 11), b"FIRSTSECOND")
        self.client.shutdown(socket.SHUT_WR)
        self.assertEqual(upstream.recv(1), b"")
        upstream.shutdown(socket.SHUT_WR)
        self.assertEqual(self.client.recv(1), b"")
        upstream.close()
        self.finish(thread)

    def test_prefetched_upstream_bytes_follow_success_head(self):
        thread = self.start_tunnel()
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\nTLS-START")
        self.assertEqual(receive_head(self.client), b"HTTP/1.1 200 OK\r\n\r\n")
        self.assertEqual(receive_exact(self.client, 9), b"TLS-START")
        self.client.shutdown(socket.SHUT_WR)
        self.assertEqual(upstream.recv(1), b"")
        upstream.shutdown(socket.SHUT_WR)
        self.assertEqual(self.client.recv(1), b"")
        upstream.close()
        self.finish(thread)

    def test_large_bidirectional_payload_and_client_half_close(self):
        size = 256 * 1024
        client_payload = bytes((index * 17) % 251 for index in range(size))
        upstream_payload = bytes((index * 29) % 253 for index in range(size))
        thread = self.start_tunnel()
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        upstream.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
        upstream.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self.assertIn(b"200 Connection Established", receive_head(self.client))
        received = []
        server_errors = []
        def server_half():
            try:
                received.append(receive_exact(upstream, size))
                upstream.sendall(upstream_payload)
                upstream.shutdown(socket.SHUT_WR)
            except Exception as exc:
                server_errors.append(exc)
        server = threading.Thread(target=server_half)
        server.start()
        self.client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024)
        self.client.sendall(client_payload)
        self.client.shutdown(socket.SHUT_WR)
        echoed = receive_exact(self.client, size)
        self.assertEqual(echoed, upstream_payload)
        self.assertEqual(self.client.recv(1), b"")
        server.join(3)
        self.assertFalse(server.is_alive())
        self.assertEqual(server_errors, [])
        self.assertEqual(received, [client_payload])
        upstream.close()
        self.finish(thread)

    def test_upstream_half_close_keeps_client_to_upstream_direction_open(self):
        thread = self.start_tunnel()
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\nREPLY")
        self.assertIn(b"200 OK", receive_head(self.client))
        self.assertEqual(receive_exact(self.client, 5), b"REPLY")
        upstream.shutdown(socket.SHUT_WR)
        self.assertEqual(self.client.recv(1), b"")
        self.client.sendall(b"REQUEST")
        self.assertEqual(receive_exact(upstream, 7), b"REQUEST")
        self.client.shutdown(socket.SHUT_WR)
        self.assertEqual(upstream.recv(1), b"")
        upstream.close()
        self.finish(thread)

    def test_idle_timeout_and_cancellation_end_relay(self):
        self.config = replace(self.config, timeouts=replace(self.config.timeouts,
                                                            tunnel_idle_seconds=0.2))
        cancel = threading.Event()
        thread = self.start_tunnel(cancel=cancel)
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        self.assertIn(b"200 OK", receive_head(self.client))
        cancel.set()
        self.assertEqual(self.client.recv(1), b"")
        upstream.close()
        self.finish(thread)

    def test_connect_write_failure_still_closes_upstream(self):
        from local_proxy import connect_tunnel
        closed = threading.Event()
        original_connect = connect_tunnel._connect_upstream
        original_write_all = connect_tunnel._write_all
        class ObservedSocket:
            def __init__(self, wrapped):
                self.wrapped = wrapped
            def __getattr__(self, name):
                return getattr(self.wrapped, name)
            def close(self):
                self.wrapped.close()
                closed.set()
        def fail_write(writer, data, deadline=None):
            if writer.socket is self.proxy:
                return original_write_all(writer, data, deadline)
            raise OSError("forced request write failure")
        with patch("local_proxy.connect_tunnel._connect_upstream",
                   side_effect=lambda config, cancel: ObservedSocket(original_connect(config, cancel))), \
             patch("local_proxy.connect_tunnel._write_all", side_effect=fail_write):
            thread = self.start_tunnel()
            upstream = self.accept_upstream()
            self.assertTrue(closed.wait(1))
            self.assertIn(b"HTTP/1.1 502 Bad Gateway", receive_head(self.client))
            upstream.close()
            self.finish(thread)

    def test_half_close_failure_shuts_client_and_closes_upstream(self):
        from local_proxy import connect_tunnel
        original_connect = connect_tunnel._connect_upstream
        closed = threading.Event()
        class ShutdownFailure:
            def __init__(self, wrapped):
                self.wrapped = wrapped
            def __getattr__(self, name):
                return getattr(self.wrapped, name)
            def shutdown(self, how):
                if how == socket.SHUT_WR:
                    raise OSError("forced shutdown failure")
                return self.wrapped.shutdown(how)
            def close(self):
                self.wrapped.close()
                closed.set()
        with patch("local_proxy.connect_tunnel._connect_upstream",
                   side_effect=lambda config, cancel: ShutdownFailure(original_connect(config, cancel))):
            thread = self.start_tunnel()
            upstream = self.accept_upstream()
            self.assert_connect_request(upstream)
            upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            self.assertIn(b"200 OK", receive_head(self.client))
            self.client.shutdown(socket.SHUT_WR)
            self.assertEqual(self.client.recv(1), b"")
            self.assertTrue(closed.wait(1))
            upstream.close()
            self.finish(thread)

    def test_upstream_idle_timeout_uses_configured_deadline(self):
        self.config = replace(self.config, timeouts=replace(self.config.timeouts,
                                                            upstream_io_seconds=0.12))
        thread = self.start_tunnel()
        upstream = self.accept_upstream()
        self.assert_connect_request(upstream)
        self.assertIn(b"HTTP/1.1 504 Gateway Timeout", receive_head(self.client))
        upstream.close()
        self.finish(thread)

    def test_relay_partial_write_blocking_io_and_backpressure(self):
        class FakeReader:
            def take_buffered(self, max_bytes):
                return b""

        class FakeSocket:
            def __init__(self, incoming=()):
                self.incoming = list(incoming)
                self.sent = bytearray()
                self.send_calls = []
                self.shutdown_calls = []
            def recv(self, size):
                data = self.incoming.pop(0)
                return data[:size]
            def send(self, data):
                self.send_calls.append(bytes(data))
                if len(self.send_calls) == 1 and self is upstream:
                    raise BlockingIOError()
                count = min(2, len(data))
                self.sent.extend(data[:count])
                return count
            def shutdown(self, how):
                self.shutdown_calls.append(how)

        client = FakeSocket((b"abcd", b""))
        upstream = FakeSocket((b"",))
        selections = []
        def controlled_select(readers, writers, exceptional, timeout):
            selections.append((tuple(readers), tuple(writers)))
            if len(selections) == 1:
                return [client], [], []
            if len(selections) in (2, 3):
                self.assertNotIn(client, readers, "full queue must stop source reads")
                return [], [upstream], []
            if len(selections) == 4:
                self.assertIn(client, readers)
                return [client], [upstream], []
            return [upstream], [], []

        with patch("local_proxy.connect_tunnel.select.select", side_effect=controlled_select):
            _relay(client, FakeReader(), upstream, FakeReader(), 4, 5, None)
        self.assertEqual(bytes(upstream.sent), b"abcd")
        self.assertEqual(upstream.send_calls[:3], [b"abcd", b"abcd", b"cd"])
        self.assertIn(socket.SHUT_WR, upstream.shutdown_calls)
        self.assertIn(socket.SHUT_WR, client.shutdown_calls)

    def test_relay_idle_deadline_is_not_extended_without_progress(self):
        class FakeReader:
            def take_buffered(self, max_bytes):
                return b""
        class FakeSocket:
            pass
        client = FakeSocket()
        upstream = FakeSocket()
        clock = [0.0]
        calls = []
        def no_progress(readers, writers, exceptional, timeout):
            calls.append(timeout)
            clock[0] += 0.15
            return [], [], []
        with patch("local_proxy.connect_tunnel.time.monotonic", side_effect=lambda: clock[0]), \
             patch("local_proxy.connect_tunnel.select.select", side_effect=no_progress):
            with self.assertRaises(TimeoutError):
                _relay(client, FakeReader(), upstream, FakeReader(), 8, 0.2, None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls, [0.1, 0.05000000000000002])

    def test_relay_failure_after_success_does_not_write_replacement_status(self):
        with patch("local_proxy.connect_tunnel._relay", side_effect=OSError("relay read failed")):
            thread = self.start_tunnel()
            upstream = self.accept_upstream()
            self.assert_connect_request(upstream)
            upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            self.assertIn(b"HTTP/1.1 200 OK", receive_head(self.client))
            self.assertEqual(self.client.recv(1), b"")
            upstream.close()
            self.finish(thread)

    def test_relay_timeout_after_success_does_not_write_replacement_status(self):
        with patch("local_proxy.connect_tunnel._relay",
                   side_effect=TimeoutError("tunnel idle timeout")):
            thread = self.start_tunnel()
            upstream = self.accept_upstream()
            self.assert_connect_request(upstream)
            upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            response = receive_head(self.client)
            self.assertIn(b"HTTP/1.1 200 OK", response)
            self.assertNotIn(b"504 Gateway Timeout", response)
            self.assertEqual(self.client.recv(1), b"")
            upstream.close()
            self.finish(thread)

    def test_partial_connect_write_keeps_one_absolute_deadline(self):
        from local_proxy import connect_tunnel

        clock = [0.0]
        class PartialSocket:
            def gettimeout(self):
                return 0.0
            def send(self, data):
                clock[0] += 0.4
                return min(2, len(data))

        sock = PartialSocket()
        deadlines = []
        class ObservedWriter(SocketWriter):
            def write_with_deadline(self, data, deadline):
                deadlines.append(deadline)
                return super().write_with_deadline(data, deadline)

        writer = ObservedWriter(sock, 10)
        select_calls = []
        def ready(readers, writers, exceptional, timeout):
            select_calls.append(timeout)
            return [], [sock], []

        with patch("local_proxy._socket_io.time.monotonic", side_effect=lambda: clock[0]), \
             patch("local_proxy._socket_io.select.select", side_effect=ready):
            with self.assertRaises(TimeoutError):
                _write_all(writer, b"abcdefgh", deadline=1.0)
        self.assertEqual(len(select_calls), 3)
        self.assertEqual(select_calls, [0.1, 0.1, 0.1])
        self.assertEqual(deadlines, [1.0, 1.0, 1.0])

    def test_select_polling_and_blocking_io_do_not_extend_deadline(self):
        clock = [0.0]
        class WouldBlockSocket:
            def __init__(self):
                self.send_calls = 0
            def gettimeout(self):
                return 0.0
            def send(self, data):
                self.send_calls += 1
                raise BlockingIOError()

        sock = WouldBlockSocket()
        select_calls = []
        def ready(readers, writers, exceptional, timeout):
            select_calls.append(timeout)
            clock[0] += 0.4
            return [], [sock], []

        with patch("local_proxy._socket_io.time.monotonic", side_effect=lambda: clock[0]), \
             patch("local_proxy._socket_io.select.select", side_effect=ready):
            with self.assertRaises(TimeoutError):
                SocketWriter(sock, 10).write_with_deadline(b"request", 1.0)
        self.assertEqual(len(select_calls), 3)
        self.assertEqual(sock.send_calls, 2)
        self.assertTrue(all(0 < timeout <= 0.1 for timeout in select_calls))

    def test_multiline_response_head_uses_one_deadline(self):
        from local_proxy import _socket_io
        from local_proxy import connect_tunnel

        clock = [0.0]
        class LineSocket:
            def __init__(self):
                self.lines = [b"HTTP/1.1 200 OK\r\n", b"X-Test: value\r\n",
                              b"X-Second: value\r\n", b"\r\n"]
            def gettimeout(self):
                return 0.0
            def recv(self, size):
                clock[0] += 0.3
                return self.lines.pop(0) if self.lines else b""

        sock = LineSocket()
        reader = SocketReader(sock, 0.5, 128)
        with patch.object(_socket_io.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(_socket_io.select, "select", return_value=([sock], [], [])):
            with self.assertRaises(TimeoutError):
                _read_response_head_with_deadline(reader, self.config.limits, 1.0)
        self.assertEqual(clock[0], 1.2)

    def test_multiple_informational_heads_share_response_deadline(self):
        from local_proxy import _socket_io

        clock = [0.0]
        class LineSocket:
            def __init__(self):
                self.lines = [
                    b"HTTP/1.1 100 Continue\r\n", b"\r\n",
                    b"HTTP/1.1 103 Early Hints\r\n", b"Link: </a>\r\n", b"\r\n",
                    b"HTTP/1.1 100 Continue\r\n", b"\r\n",
                    b"HTTP/1.1 200 OK\r\n", b"\r\n",
                ]
            def gettimeout(self):
                return 0.0
            def recv(self, size):
                clock[0] += 0.15
                return self.lines.pop(0) if self.lines else b""

        sock = LineSocket()
        reader = SocketReader(sock, 0.2, 128)
        forwarded = []
        with patch.object(_socket_io.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(_socket_io.select, "select", return_value=([sock], [], [])):
            with self.assertRaises(TimeoutError):
                _read_upstream_response(reader, self.config.limits, 1.0, forwarded.append)
        self.assertEqual([head.status for head in forwarded], [103])
        self.assertEqual(clock[0], 1.05)

    def test_take_buffered_is_bounded_and_never_reads_socket(self):
        class NoReadSocket:
            def gettimeout(self):
                return 0.0
            def recv(self, size):
                raise AssertionError("take_buffered must not read the socket")
        reader = SocketReader(NoReadSocket(), 1, 8)
        reader._buffer.extend(b"abcdef")
        self.assertEqual(reader.take_buffered(2), b"ab")
        self.assertEqual(reader.take_buffered(3), b"cde")
        self.assertEqual(reader.take_buffered(8), b"f")
        for invalid in (0, -1, True, 1.5, "2"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                reader.take_buffered(invalid)

    def test_cancelled_relay_with_prefetched_data_exits_before_socket_io(self):
        class FakeReader:
            def __init__(self):
                self.buffer = b"pending"
            def take_buffered(self, max_bytes):
                data, self.buffer = self.buffer[:max_bytes], self.buffer[max_bytes:]
                return data
        class NoSocketIO:
            pass
        event = threading.Event()
        event.set()
        with patch("local_proxy.connect_tunnel.select.select",
                   side_effect=AssertionError("cancel should precede select")):
            with self.assertRaises(CancelledIO):
                _relay(NoSocketIO(), FakeReader(), NoSocketIO(), FakeReader(), 8, 1, event)

    def test_connect_timeout_maps_to_504(self):
        from local_proxy import connect_tunnel
        with patch("local_proxy.connect_tunnel._connect_upstream", side_effect=TimeoutError):
            thread = self.start_tunnel()
            self.assertIn(b"HTTP/1.1 504 Gateway Timeout", receive_head(self.client))
            self.finish(thread)


if __name__ == "__main__":
    unittest.main()
