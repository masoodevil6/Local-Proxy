"""آزمون transaction با socket محلی واقعی و بدون upstream خارجی."""

import io
import json
import logging
import select
import socket
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from local_proxy._socket_io import CancelledIO, SocketReader, SocketWriter
from local_proxy.config import load_config
from local_proxy.http_forward import forward_http_transaction
from local_proxy.logging_config import JsonFormatter
from local_proxy.streaming import BodyFramingError


def receive_head(sock):
    data = bytearray()
    while not data.endswith(b"\r\n\r\n"):
        part = sock.recv(1)
        if not part:
            break
        data.extend(part)
    return bytes(data)


class ForwardIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load_config(Path(__file__).resolve().parents[1] / "config.example.toml")

    def setUp(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.listener.settimeout(3)
        self.addCleanup(self.listener.close)
        self.client, self.proxy = socket.socketpair()
        self.client.settimeout(3)
        self.proxy.setblocking(False)
        self.addCleanup(self.client.close)
        self.addCleanup(self.proxy.close)
        self.config = replace(self.base, upstream=replace(self.base.upstream, host="127.0.0.1",
                                                          port=self.listener.getsockname()[1]),
                              timeouts=replace(self.base.timeouts, client_read_seconds=1,
                                               upstream_connect_seconds=1, upstream_io_seconds=1))
        self.reader = SocketReader(self.proxy, 1, 4096)
        self.messages = io.StringIO()
        self.logger = logging.Logger("forward-test")
        self.logger.setLevel(logging.INFO)
        self.logger.addHandler(logging.StreamHandler(self.messages))
        self.errors = []
        self.results = []

    def start_proxy(self, cancel=None):
        def run():
            try:
                self.results.append(forward_http_transaction(self.proxy, self.reader, self.config,
                                                             self.logger, "test", cancel=cancel))
            except Exception as exc:
                self.errors.append(exc)
        thread = threading.Thread(target=run)
        thread.start()
        return thread

    def finish(self, thread):
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.errors, [])
        self.assertFalse(any(item.name == "proxy-upload-test" for item in threading.enumerate()))

    def test_cancellation_while_reading_request_head_sends_no_response(self):
        cancel = threading.Event()
        cancel.set()
        thread = self.start_proxy(cancel)
        self.finish(thread)
        self.assertEqual(self.results, [None])
        readable, _, _ = select.select([self.client], [], [], 0)
        self.assertEqual(readable, [])
        self.assertIsNone(self.reader.cancel)

    def test_cancellation_during_upstream_connect_sends_no_502(self):
        from local_proxy import http_forward

        cancel = threading.Event()
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")

        def cancel_connect(config, signal):
            signal.set()
            raise CancelledIO()

        with patch.object(http_forward, "_connect", side_effect=cancel_connect):
            thread = self.start_proxy(cancel)
            self.finish(thread)
        self.assertEqual(self.results, [None])
        readable, _, _ = select.select([self.client], [], [], 0)
        self.assertEqual(readable, [])

    def test_cancellation_during_upstream_request_write_sends_no_502(self):
        from local_proxy import http_forward

        cancel = threading.Event()
        upstream, upstream_peer = socket.socketpair()
        upstream.setblocking(False)
        self.addCleanup(upstream_peer.close)
        original_write = SocketWriter.write
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")

        def cancel_upstream_write(writer, data):
            if writer.socket is upstream:
                cancel.set()
                raise CancelledIO()
            return original_write(writer, data)

        with patch.object(http_forward, "_connect", return_value=upstream), \
             patch.object(SocketWriter, "write", cancel_upstream_write):
            thread = self.start_proxy(cancel)
            self.finish(thread)
        self.assertEqual(self.results, [None])
        readable, _, _ = select.select([self.client], [], [], 0)
        self.assertEqual(readable, [])

    def test_cancellation_after_resolver_returns_sends_no_502(self):
        from local_proxy import http_forward

        cancel = threading.Event()
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")

        def resolver(*args, **kwargs):
            cancel.set()
            return []

        with patch.object(http_forward.socket, "getaddrinfo", side_effect=resolver) as getaddrinfo:
            thread = self.start_proxy(cancel)
            self.finish(thread)
        getaddrinfo.assert_called_once()
        self.assertEqual(self.results, [None])
        readable, _, _ = select.select([self.client], [], [], 0)
        self.assertEqual(readable, [])

    def test_cancellation_before_dns_does_not_resolve_or_create_socket(self):
        from local_proxy.http_forward import _connect

        cancel = threading.Event()
        cancel.set()
        with patch("local_proxy.http_forward.socket.getaddrinfo") as getaddrinfo, \
             patch("local_proxy.http_forward.socket.socket") as socket_factory:
            with self.assertRaises(CancelledIO):
                _connect(self.config, cancel)
        getaddrinfo.assert_not_called()
        socket_factory.assert_not_called()

    def test_rejected_connect_logs_safe_parser_diagnostics(self):
        from local_proxy import http_forward

        output = io.StringIO()
        diagnostic_logger = logging.Logger("diagnostic-forward-test")
        diagnostic_logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(output)
        handler.setFormatter(JsonFormatter())
        diagnostic_logger.addHandler(handler)
        self.logger = diagnostic_logger
        self.client.sendall(
            b"CONNECT dl.google.com:443 HTTP/1.1\r\n"
            b"Host: other.example\r\n"
            b"Authorization: fake-secret\r\n"
            b"Cookie: fake-cookie\r\n\r\n"
        )
        with patch.object(http_forward, "_connect") as connect:
            thread = self.start_proxy()
            self.finish(thread)
            connect.assert_not_called()

        response = receive_head(self.client)
        self.assertIn(b"HTTP/1.1 400 Bad Request", response)
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        failure = next(record for record in records if record["event"] == "request_failed")
        self.assertEqual(failure["stage"], "request")
        self.assertEqual(failure["status"], 400)
        self.assertEqual(failure["failure_code"], "connect_authority_mismatch")
        self.assertEqual(failure["method"], "CONNECT")
        self.assertEqual(failure["http_version"], "HTTP/1.1")
        self.assertEqual(failure["target_kind"], "connect_authority")
        self.assertEqual(failure["host_count"], 1)
        self.assertFalse(failure["host_port_present"])
        self.assertTrue(failure["connect_authority_port_present"])
        self.assertEqual(failure["authority_comparison"], "mismatch")
        rendered = output.getvalue()
        for secret in ("dl.google.com", "other.example", "fake-secret", "fake-cookie", "CONNECT "):
            self.assertNotIn(secret, rendered)

    def test_invalid_absolute_url_logs_fixed_failure_code_without_url(self):
        from local_proxy import http_forward

        output = io.StringIO()
        diagnostic_logger = logging.Logger("diagnostic-url-test")
        diagnostic_logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(output)
        handler.setFormatter(JsonFormatter())
        diagnostic_logger.addHandler(handler)
        self.logger = diagnostic_logger
        self.client.sendall(
            b"GET http://example.com/private?token=do-not-log%ZZ HTTP/1.1\r\n"
            b"Host: example.com\r\n\r\n"
        )
        with patch.object(http_forward, "_connect") as connect:
            thread = self.start_proxy()
            self.finish(thread)
            connect.assert_not_called()

        response = receive_head(self.client)
        self.assertIn(b"HTTP/1.1 400 Bad Request", response)
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        failure = next(record for record in records if record["event"] == "request_failed")
        self.assertEqual(failure["failure_code"], "invalid_http_url")
        self.assertEqual(failure["method"], "GET")
        self.assertEqual(failure["target_kind"], "absolute_http")
        rendered = output.getvalue()
        for secret in ("example.com", "/private", "token=", "do-not-log"):
            self.assertNotIn(secret, rendered)

    def test_get_routing_and_response_content_length(self):
        self.client.sendall(b"GET http://dl.google.com/android/repository/a?secret=token HTTP/1.1\r\n"
                            b"Host: dl.google.com\r\nConnection: X-Remove\r\nX-Remove: yes\r\n"
                            b"X-Keep: a\r\nX-Keep: b\r\nAuthorization: hidden\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            upstream.settimeout(2)
            request = receive_head(upstream)
            self.assertIn(b"GET http://redirector.gvt1.com/edgedl/android/repository/a?secret=token HTTP/1.1", request)
            self.assertIn(b"Host: redirector.gvt1.com\r\n", request)
            self.assertNotIn(b"X-Remove", request)
            self.assertEqual(request.count(b"X-Keep:"), 2)
            upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            result = receive_head(self.client)
            self.assertIn(b"Content-Length: 2\r\n", result)
            self.assertEqual(self.client.recv(2), b"ok")
        self.finish(thread)
        self.assertIn("request_started", self.messages.getvalue())
        self.assertIn("route_matched", self.messages.getvalue())
        self.assertIn("response_completed", self.messages.getvalue())
        self.assertNotIn("secret", self.messages.getvalue())
        self.assertNotIn("hidden", self.messages.getvalue())

    def test_post_content_length_and_expect_informational(self):
        self.client.sendall(b"POST http://example.com/a HTTP/1.1\r\nHost: example.com\r\n"
                            b"Content-Length: 4\r\nExpect: 100-continue\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            upstream.settimeout(2)
            self.assertNotIn(b"Expect:", receive_head(upstream))
            self.assertEqual(receive_head(self.client), b"HTTP/1.1 100 Continue\r\n\r\n")
            self.client.sendall(b"data")
            self.assertEqual(upstream.recv(4), b"data")
            upstream.sendall(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 103 Early Hints\r\n"
                             b"Connection: X-Remove\r\nX-Remove: yes\r\nLink: </a>\r\n\r\n"
                             b"HTTP/1.1 204 No Content\r\n\r\n")
            hints = receive_head(self.client)
            self.assertIn(b"103 Early Hints", hints)
            self.assertNotIn(b"X-Remove", hints)
            self.assertIn(b"204 No Content", receive_head(self.client))
        self.finish(thread)

    def test_chunked_request_and_response(self):
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\n"
                            b"Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            upstream.settimeout(2)
            self.assertIn(b"Transfer-Encoding: chunked", receive_head(upstream))
            reader = upstream.makefile("rb")
            self.assertEqual(reader.readline(), b"3\r\n")
            self.assertEqual(reader.read(3), b"abc")
            self.assertEqual(reader.read(7), b"\r\n0\r\n\r\n")
            upstream.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n\r\n")
            self.assertIn(b"Transfer-Encoding: chunked", receive_head(self.client))
            response = bytearray()
            while not response.endswith(b"0\r\n\r\n"):
                response.extend(self.client.recv(1024))
            self.assertEqual(bytes(response), b"2\r\nok\r\n0\r\n\r\n")
            reader.close()
        self.finish(thread)

    def test_close_delimited_response(self):
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\nbody")
        self.assertIn(b"Connection: close", receive_head(self.client))
        self.assertEqual(self.client.recv(4), b"body")
        self.finish(thread)

    def test_early_final_cancels_upload(self):
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 100\r\n\r\na")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            upstream.sendall(b"HTTP/1.1 413 Too Large\r\nContent-Length: 0\r\n\r\n")
            self.assertIn(b"413 Too Large", receive_head(self.client))
        self.finish(thread)

    def test_upload_failure_wakes_response_reader(self):
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\na")
        self.client.shutdown(socket.SHUT_WR)
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            self.assertIn(b"400 Bad Request", receive_head(self.client))
        self.finish(thread)

    def test_upload_failure_wins_before_final_response(self):
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\na")
        self.client.shutdown(socket.SHUT_WR)
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            self.assertIn(b"400 Bad Request", receive_head(self.client))
        self.finish(thread)

    def test_final_wins_before_upload_failure(self):
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\na")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            upstream.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            self.assertIn(b"403 Forbidden", receive_head(self.client))
            self.client.shutdown(socket.SHUT_WR)
        self.finish(thread)

    def test_unsupported_expect_rejected_before_connect(self):
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nExpect: other\r\n\r\n")
        thread = self.start_proxy()
        self.assertIn(b"417 Expectation Failed", receive_head(self.client))
        self.finish(thread)

    def test_request_trailer_rejected(self):
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\n"
                            b"Transfer-Encoding: chunked\r\nTrailer: Digest\r\n\r\n")
        thread = self.start_proxy()
        self.assertIn(b"501 Not Implemented", receive_head(self.client))
        self.finish(thread)

    def test_upstream_upgrade_rejected(self):
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            upstream.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
            self.assertIn(b"502 Bad Gateway", receive_head(self.client))
        self.finish(thread)

    def test_too_many_informational_responses(self):
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            upstream.sendall(b"HTTP/1.1 100 Continue\r\n\r\n" * 101)
            self.assertIn(b"502 Bad Gateway", receive_head(self.client))
        self.finish(thread)

    def test_client_read_timeout(self):
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\na")
        self.config = replace(self.config, timeouts=replace(self.config.timeouts, upstream_io_seconds=3))
        self.reader.timeout = 0.15
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            self.assertIn(b"408 Request Timeout", receive_head(self.client))
        self.finish(thread)

    def test_upstream_timeout(self):
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            self.assertIn(b"504 Gateway Timeout", receive_head(self.client))
        self.finish(thread)

    def test_shutdown_cancellation_before_final_sends_no_error_response(self):
        cancel = threading.Event()
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        thread = self.start_proxy(cancel)
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            cancel.set()
            self.finish(thread)
            readable, _, _ = select.select([self.client], [], [], 0)
            self.assertEqual(readable, [])

    def test_shutdown_cancellation_after_final_never_sends_replacement(self):
        cancel = threading.Event()
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        thread = self.start_proxy(cancel)
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nx")
            self.assertIn(b"200 OK", receive_head(self.client))
            self.assertEqual(self.client.recv(1), b"x")
            cancel.set()
            self.finish(thread)
            readable, _, _ = select.select([self.client], [], [], 0)
            self.assertEqual(readable, [])

    def test_shutdown_cancels_response_body_read_and_closes_upstream(self):
        cancel = threading.Event()
        self.config = replace(
            self.config,
            timeouts=replace(self.config.timeouts, upstream_io_seconds=30.0),
        )
        read_waiting = threading.Event()
        read_lock = threading.Lock()
        upstream_read_calls = 0
        original_read = SocketReader.read

        def observed_read(reader, size=-1):
            nonlocal upstream_read_calls
            if reader.socket is not self.proxy:
                with read_lock:
                    upstream_read_calls += 1
                    if upstream_read_calls >= 2:
                        read_waiting.set()
            return original_read(reader, size)

        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        with patch.object(SocketReader, "read", observed_read):
            thread = self.start_proxy(cancel)
            upstream, _ = self.listener.accept()
            with upstream:
                upstream.settimeout(2)
                receive_head(upstream)
                upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc")
                self.assertIn(b"200 OK", receive_head(self.client))
                self.assertEqual(self.client.recv(3), b"abc")
                self.assertTrue(read_waiting.wait(2), "response reader did not block on remaining body")

                cancel.set()
                self.finish(thread)
                self.assertEqual(upstream.recv(1), b"")

        readable, _, _ = select.select([self.client], [], [], 0)
        self.assertEqual(readable, [])

    def test_response_body_streams_normally_without_external_cancellation(self):
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ndata")
            self.assertIn(b"200 OK", receive_head(self.client))
            self.assertEqual(self.client.recv(4), b"data")
        self.finish(thread)

    def test_redirect_is_forwarded(self):
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            upstream.sendall(b"HTTP/1.1 302 Found\r\nLocation: http://other.example/\r\nContent-Length: 0\r\n\r\n")
            head = receive_head(self.client)
            self.assertIn(b"302 Found", head)
            self.assertIn(b"Location: http://other.example/", head)
        self.finish(thread)

    def check_bodyless(self, method, status):
        self.client.sendall(f"{method} http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n".encode())
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            metadata = b"" if status == 204 else b"Content-Length: 7\r\n"
            upstream.sendall(f"HTTP/1.1 {status} OK\r\n".encode() + metadata + b"\r\n")
            head = receive_head(self.client)
            self.assertEqual(b"Content-Length: 7" in head, status != 204)
        self.finish(thread)

    def test_head_response(self):
        self.check_bodyless("HEAD", 200)

    def test_304_response(self):
        self.check_bodyless("GET", 304)

    def test_204_response(self):
        self.check_bodyless("GET", 204)

    def test_304_transfer_encoding_metadata_removed(self):
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            upstream.sendall(b"HTTP/1.1 304 Not Modified\r\nTransfer-Encoding: chunked\r\n\r\n")
            response = receive_head(self.client)
            self.assertIn(b"304 Not Modified", response)
            self.assertNotIn(b"Transfer-Encoding", response)
        self.finish(thread)

    def test_connect_handoff_preserves_prefetched_bytes(self):
        self.client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\nHELLO")
        thread = self.start_proxy()
        self.finish(thread)
        self.assertEqual(self.results[0].method, "CONNECT")
        self.assertEqual(bytes(self.reader._buffer), b"HELLO")
        self.assertEqual(self.reader.read(5), b"HELLO")

    def test_informational_removes_framing_and_connection_headers(self):
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        thread = self.start_proxy()
        upstream, _ = self.listener.accept()
        with upstream:
            receive_head(upstream)
            upstream.sendall(b"HTTP/1.1 103 Early Hints\r\nX-Keep: one\r\nContent-Length: 8\r\n"
                             b"Transfer-Encoding: chunked\r\nConnection: X-Remove\r\n"
                             b"X-Remove: yes\r\nX-Keep: two\r\n\r\n"
                             b"HTTP/1.1 204 No Content\r\n\r\n")
            hints = receive_head(self.client)
            self.assertNotIn(b"Content-Length", hints)
            self.assertNotIn(b"Transfer-Encoding", hints)
            self.assertNotIn(b"X-Remove", hints)
            self.assertLess(hints.index(b"X-Keep: one"), hints.index(b"X-Keep: two"))
            self.assertIn(b"204 No Content", receive_head(self.client))
        self.finish(thread)

    def test_final_with_stuck_upload_never_sends_error_response(self):
        release = threading.Event()
        entered = threading.Event()
        from local_proxy import http_forward
        original = http_forward.stream_body
        def blocked_upload(reader, writer, framing, limits):
            if threading.current_thread().name == "proxy-upload-test":
                entered.set()
                release.wait(10)
                return 0
            return original(reader, writer, framing, limits)
        self.addCleanup(release.set)
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\n")
        with patch("local_proxy.http_forward.stream_body", side_effect=blocked_upload):
            thread = self.start_proxy()
            upstream, _ = self.listener.accept()
            with upstream:
                receive_head(upstream)
                self.assertTrue(entered.wait(1))
                upstream.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(self.errors), 1)
                self.assertIsInstance(self.errors[0], RuntimeError)
                self.client.settimeout(0.2)
                self.assertEqual(self.client.recv(1024), b"")
                self.assertIsNotNone(self.reader.cancel)
                self.assertTrue(self.reader.cancel.is_set())
            release.set()
            for item in threading.enumerate():
                if item.name == "proxy-upload-test":
                    item.join(2)

    def test_cleanup_attempts_close_and_restores_reader_after_join_error(self):
        from local_proxy import http_forward
        real_connect = http_forward._connect
        real_join = threading.Thread.join
        closed = threading.Event()
        class CloseFailure:
            def __init__(self, wrapped):
                self.wrapped = wrapped
            def __getattr__(self, name):
                return getattr(self.wrapped, name)
            def close(self):
                self.wrapped.close()
                closed.set()
                raise OSError("close failed")
        def broken_join(thread, timeout=None):
            if thread.name == "proxy-upload-test":
                real_join(thread, timeout)
                raise OSError("join failed")
            return real_join(thread, timeout)
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        with patch("local_proxy.http_forward._connect", side_effect=lambda config: CloseFailure(real_connect(config))), \
             patch.object(threading.Thread, "join", broken_join):
            thread = self.start_proxy()
            upstream, _ = self.listener.accept()
            with upstream:
                receive_head(upstream)
                upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertTrue(closed.is_set())
                self.assertIsNone(self.reader.cancel)
                self.client.settimeout(0.2)
                with self.assertRaises(TimeoutError):
                    self.client.recv(1024)
                self.assertIn("upstream_cleanup_failed", self.messages.getvalue())

    def test_cleanup_join_exception_does_not_skip_close(self):
        from local_proxy import http_forward
        real_connect = http_forward._connect
        real_join = threading.Thread.join
        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()
        class ObservedSocket:
            def __init__(self, wrapped):
                self.wrapped = wrapped
            def __getattr__(self, name):
                return getattr(self.wrapped, name)
            def close(self):
                self.wrapped.close()
                closed.set()
        def upload(reader, writer, framing, limits):
            entered.set()
            release.wait(3)
            return 0
        def failing_join(thread, timeout=None):
            if thread.name == "proxy-upload-test":
                release.set()
                real_join(thread, timeout)
                raise OSError("cleanup join failed")
            return real_join(thread, timeout)
        self.addCleanup(release.set)
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\n")
        with patch("local_proxy.http_forward._connect", side_effect=lambda config: ObservedSocket(real_connect(config))), \
             patch("local_proxy.http_forward.stream_body", side_effect=upload), \
             patch.object(threading.Thread, "join", failing_join):
            thread = self.start_proxy()
            upstream, _ = self.listener.accept()
            with upstream:
                receive_head(upstream)
                self.assertTrue(entered.wait(1))
                upstream.sendall(b"invalid response\r\n\r\n")
                self.assertIn(b"502 Bad Gateway", receive_head(self.client))
                self.finish(thread)
                self.assertTrue(closed.is_set())
                self.assertIsNone(self.reader.cancel)
                self.assertIn("upload_cleanup_failed", self.messages.getvalue())

    def test_main_join_error_propagates_after_upload_stops(self):
        from local_proxy import http_forward
        real_connect = http_forward._connect
        real_join = threading.Thread.join
        join_error = OSError("main join failed")
        closed = threading.Event()
        original_cancel = threading.Event()
        self.reader.cancel = original_cancel
        class ObservedSocket:
            def __init__(self, wrapped):
                self.wrapped = wrapped
            def __getattr__(self, name):
                return getattr(self.wrapped, name)
            def close(self):
                self.wrapped.close()
                closed.set()
        def failing_join(thread, timeout=None):
            if thread.name == "proxy-upload-test":
                real_join(thread, timeout)
                if thread.is_alive():
                    raise AssertionError("upload thread did not stop")
                raise join_error
            return real_join(thread, timeout)
        self.client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        with patch("local_proxy.http_forward._connect", side_effect=lambda config: ObservedSocket(real_connect(config))), \
             patch.object(threading.Thread, "join", failing_join):
            thread = self.start_proxy()
            upstream, _ = self.listener.accept()
            with upstream:
                receive_head(upstream)
                upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(self.errors), 1)
                self.assertIs(self.errors[0], join_error)
                self.assertTrue(closed.is_set())
                self.assertIs(self.reader.cancel, original_cancel)
                self.client.settimeout(0.2)
                with self.assertRaises(TimeoutError):
                    self.client.recv(1024)

    def test_main_join_error_propagates_after_shutdown_and_second_join(self):
        from local_proxy import http_forward
        real_connect = http_forward._connect
        real_join = threading.Thread.join
        join_error = OSError("main join failed while upload active")
        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()
        joins = []
        original_cancel = threading.Event()
        self.reader.cancel = original_cancel
        class ObservedSocket:
            def __init__(self, wrapped):
                self.wrapped = wrapped
            def __getattr__(self, name):
                return getattr(self.wrapped, name)
            def close(self):
                self.wrapped.close()
                closed.set()
        def blocked_upload(reader, writer, framing, limits):
            entered.set()
            release.wait(5)
            return 0
        def failing_join(thread, timeout=None):
            if thread.name != "proxy-upload-test":
                return real_join(thread, timeout)
            joins.append(timeout)
            if len(joins) == 1:
                raise join_error
            release.set()
            return real_join(thread, timeout)
        self.addCleanup(release.set)
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\n")
        with patch("local_proxy.http_forward._connect", side_effect=lambda config: ObservedSocket(real_connect(config))), \
             patch("local_proxy.http_forward.stream_body", side_effect=blocked_upload), \
             patch.object(threading.Thread, "join", failing_join):
            thread = self.start_proxy()
            upstream, _ = self.listener.accept()
            with upstream:
                receive_head(upstream)
                self.assertTrue(entered.wait(1))
                upstream.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(self.errors), 1)
                self.assertIs(self.errors[0], join_error)
                self.assertEqual(joins, [2.0, 2.0])
                self.assertTrue(closed.is_set())
                self.assertIs(self.reader.cancel, original_cancel)
                self.assertEqual(self.client.recv(1024), b"")

    def test_reader_restored_only_after_upload_stops_during_cleanup(self):
        from local_proxy import http_forward
        original_stream = http_forward.stream_body
        entered = threading.Event()
        release = threading.Event()
        def blocked_upload(reader, writer, framing, limits):
            if threading.current_thread().name == "proxy-upload-test":
                entered.set()
                release.wait(8)
                return 0
            return original_stream(reader, writer, framing, limits)
        self.addCleanup(release.set)
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\n")
        with patch("local_proxy.http_forward.stream_body", side_effect=blocked_upload):
            thread = self.start_proxy()
            upstream, _ = self.listener.accept()
            with upstream:
                receive_head(upstream)
                self.assertTrue(entered.wait(1))
                upstream.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                self.assertEqual(self.client.recv(1), b"")
                self.assertTrue(thread.is_alive())
                self.assertIsNotNone(self.reader.cancel)
                self.assertTrue(self.reader.cancel.is_set())
                release.set()
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertIsNone(self.reader.cancel)
                self.assertEqual(len(self.errors), 1)
                self.assertIsInstance(self.errors[0], RuntimeError)

    def test_cleanup_preserves_primary_error_with_join_close_and_setter_failures(self):
        from local_proxy import http_forward
        real_connect = http_forward._connect
        real_join = threading.Thread.join
        primary_error = RuntimeError("primary join error")
        entered = threading.Event()
        release = threading.Event()
        close_attempted = threading.Event()
        joins = []
        class FailingReader(SocketReader):
            def __init__(self, *args):
                self.fail_restore = False
                super().__init__(*args)
            @property
            def cancel(self):
                return self._cancel
            @cancel.setter
            def cancel(self, value):
                if self.fail_restore and value is None:
                    raise ValueError("restore failed")
                self._cancel = value
        class CloseFailure:
            def __init__(self, wrapped):
                self.wrapped = wrapped
            def __getattr__(self, name):
                return getattr(self.wrapped, name)
            def close(self):
                close_attempted.set()
                self.wrapped.close()
                raise OSError("close failed")
        def upload(reader, writer, framing, limits):
            entered.set()
            release.wait(8)
            return 0
        def failing_join(thread, timeout=None):
            if thread.name != "proxy-upload-test":
                return real_join(thread, timeout)
            joins.append(timeout)
            if len(joins) == 1:
                raise primary_error
            release.set()
            real_join(thread, timeout)
            raise OSError("cleanup join failed")
        self.reader = FailingReader(self.proxy, 1, 4096)
        self.reader.fail_restore = True
        self.addCleanup(release.set)
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\n")
        with patch("local_proxy.http_forward._connect", side_effect=lambda config: CloseFailure(real_connect(config))), \
             patch("local_proxy.http_forward.stream_body", side_effect=upload), \
             patch.object(threading.Thread, "join", failing_join):
            thread = self.start_proxy()
            upstream, _ = self.listener.accept()
            with upstream:
                receive_head(upstream)
                self.assertTrue(entered.wait(1))
                upstream.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(self.errors, [primary_error])
                self.assertEqual(joins, [2.0, 2.0])
                self.assertTrue(close_attempted.is_set())
                self.assertTrue(self.reader.cancel.is_set())
                self.assertEqual(self.client.recv(1024), b"")
                self.assertIn("upstream_cleanup_failed", self.messages.getvalue())
                self.assertIn("upload_cleanup_failed", self.messages.getvalue())
                self.assertIn("reader_cleanup_failed", self.messages.getvalue())

    def test_synchronized_upload_and_final_decision(self):
        from local_proxy import http_forward
        real_stream = http_forward.stream_body
        real_response = http_forward.read_response_head
        barrier = threading.Barrier(2)
        def synchronized_upload(reader, writer, framing, limits):
            if threading.current_thread().name == "proxy-upload-test":
                barrier.wait(2)
                raise BodyFramingError("invalid body")
            return real_stream(reader, writer, framing, limits)
        def synchronized_response(reader, limits):
            response = real_response(reader, limits)
            barrier.wait(2)
            return response
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\n")
        with patch("local_proxy.http_forward.stream_body", side_effect=synchronized_upload), \
             patch("local_proxy.http_forward.read_response_head", side_effect=synchronized_response):
            thread = self.start_proxy()
            upstream, _ = self.listener.accept()
            with upstream:
                receive_head(upstream)
                upstream.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                head = receive_head(self.client)
                self.assertTrue(b"400 Bad Request" in head or b"403 Forbidden" in head, head)
                self.finish(thread)
                self.client.settimeout(0.15)
                with self.assertRaises(TimeoutError):
                    self.client.recv(1024)

    def test_synchronized_upload_failure_registered_before_final(self):
        from local_proxy import http_forward
        real_response = http_forward.read_response_head
        def await_failure(reader, limits):
            if not reader.cancel.wait(2):
                raise AssertionError("upload failure was not registered")
            return real_response(reader, limits)
        def failed_upload(reader, writer, framing, limits):
            raise BodyFramingError("invalid body")
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\n")
        with patch("local_proxy.http_forward.stream_body", side_effect=failed_upload), \
             patch("local_proxy.http_forward.read_response_head", side_effect=await_failure):
            thread = self.start_proxy()
            upstream, _ = self.listener.accept()
            with upstream:
                receive_head(upstream)
                upstream.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                self.assertIn(b"400 Bad Request", receive_head(self.client))
            self.finish(thread)

    def test_synchronized_final_registered_before_upload_failure(self):
        from local_proxy import http_forward
        real_stream = http_forward.stream_body
        upload_entered = threading.Event()
        def delayed_failure(reader, writer, framing, limits):
            if threading.current_thread().name == "proxy-upload-test":
                upload_entered.set()
                if not reader.cancel.wait(2):
                    raise AssertionError("final response was not selected")
                raise BodyFramingError("late upload failure")
            return real_stream(reader, writer, framing, limits)
        self.client.sendall(b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 3\r\n\r\n")
        with patch("local_proxy.http_forward.stream_body", side_effect=delayed_failure):
            thread = self.start_proxy()
            upstream, _ = self.listener.accept()
            with upstream:
                receive_head(upstream)
                self.assertTrue(upload_entered.wait(1))
                upstream.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                self.assertIn(b"403 Forbidden", receive_head(self.client))
            self.finish(thread)


class AdapterTests(unittest.TestCase):
    def test_deadline_checked_after_select_before_recv_and_send(self):
        class FakeSocket:
            def gettimeout(self):
                return 0.0
            def recv(self, size):
                raise AssertionError("recv after deadline")
            def send(self, data):
                raise AssertionError("send after deadline")
        sock = FakeSocket()
        for writing in (False, True):
            with self.subTest(writing=writing):
                clock = [0.0]
                def select_ready(*args):
                    clock[0] = 2.0
                    return ([], [sock], []) if writing else ([sock], [], [])
                with patch("local_proxy._socket_io.time.monotonic", side_effect=lambda: clock[0]), \
                     patch("local_proxy._socket_io.select.select", side_effect=select_ready):
                    with self.assertRaises(TimeoutError):
                        if writing:
                            SocketWriter(sock, 1).write(b"x")
                        else:
                            SocketReader(sock, 1, 4).read(1)

    def test_blocking_io_retry_preserves_deadline(self):
        clock = [0.0]
        class FakeSocket:
            def gettimeout(self):
                return 0.0
            def send(self, data):
                clock[0] = 0.8
                raise BlockingIOError()
        sock = FakeSocket()
        waits = []
        def select_ready(readers, writers, exceptional, timeout):
            waits.append(timeout)
            if len(waits) == 2:
                clock[0] = 1.1
            return [], [sock], []
        with patch("local_proxy._socket_io.time.monotonic", side_effect=lambda: clock[0]), \
             patch("local_proxy._socket_io.select.select", side_effect=select_ready):
            with self.assertRaises(TimeoutError):
                SocketWriter(sock, 1).write(b"x")
        self.assertEqual(len(waits), 2)

    def test_cancellation_after_select_prevents_recv(self):
        event = threading.Event()
        class FakeSocket:
            def gettimeout(self):
                return 0.0
            def recv(self, size):
                raise AssertionError("recv after cancellation")
        sock = FakeSocket()
        def ready(*args):
            event.set()
            return [sock], [], []
        with patch("local_proxy._socket_io.select.select", side_effect=ready):
            with self.assertRaises(CancelledIO):
                SocketReader(sock, 1, 4, event).read(1)

    def test_cancellation_precedes_buffer_and_readiness(self):
        client, peer = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(peer.close)
        client.setblocking(False)
        event = threading.Event()
        reader = SocketReader(client, 1, 32, event)
        writer = SocketWriter(client, 1, event)
        peer.sendall(b"abc\nmore")
        self.assertEqual(reader.readline(20), b"abc\n")
        event.set()
        with self.assertRaises(CancelledIO):
            reader.read(4)
        with self.assertRaises(CancelledIO):
            writer.write(b"x")
        event.clear()
        self.assertEqual(reader.read(4), b"more")

    def test_read_timeout_and_write_independent(self):
        client, peer = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(peer.close)
        client.setblocking(False)
        reader = SocketReader(client, 0.15, 32)
        writer = SocketWriter(client, 1)
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            reader.read(1)
        self.assertLess(time.monotonic() - start, 0.7)
        self.assertEqual(writer.write(b"x"), 1)
        self.assertEqual(peer.recv(1), b"x")

    def test_select_readiness_race_and_partial_write(self):
        class FakeSocket:
            def __init__(self):
                self.calls = 0
            def gettimeout(self):
                return 0.0
            def send(self, data):
                self.calls += 1
                if self.calls == 1:
                    raise BlockingIOError()
                return 1
        sock = FakeSocket()
        with patch("local_proxy._socket_io.select.select", return_value=([], [sock], [])):
            self.assertEqual(SocketWriter(sock, 1).write(b"abc"), 1)
        self.assertEqual(sock.calls, 2)

    def test_cancellation_after_select_before_send(self):
        event = threading.Event()
        class FakeSocket:
            def gettimeout(self):
                return 0.0
            def send(self, data):
                raise AssertionError("send after cancellation")
        sock = FakeSocket()
        def ready(*args):
            event.set()
            return [], [sock], []
        with patch("local_proxy._socket_io.select.select", side_effect=ready):
            with self.assertRaises(CancelledIO):
                SocketWriter(sock, 1, event).write(b"x")
