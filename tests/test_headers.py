"""آزمون parsing و framing بدون شبکه."""

import io
import unittest
from dataclasses import FrozenInstanceError
from unittest.mock import patch

from local_proxy.headers import (
    BodyFraming, HTTPHeadError, RequestHead, ResponseHead, filter_hop_by_hop,
    read_request_head, read_response_head, request_body_framing, response_body_framing,
)
from local_proxy.models import LimitsConfig


class HeadParsingTests(unittest.TestCase):
    def setUp(self):
        self.limits = LimitsConfig(4096, 100, 128)

    def request(self, value, limits=None, *, diagnostics=None):
        return read_request_head(io.BytesIO(value), limits or self.limits,
                                 diagnostics=diagnostics)

    def response(self, value, limits=None):
        return read_response_head(io.BytesIO(value), limits or self.limits)

    def test_valid_request_and_preserved_duplicates(self):
        reader = io.BytesIO(b"GET http://example.com/a?x=1 HTTP/1.1\r\nHost: example.com\r\nX-Test: one\r\nx-test:\t two \t\r\n\r\nBODY")
        head = read_request_head(reader, self.limits)
        self.assertEqual(head, RequestHead("GET", "http://example.com/a?x=1", "HTTP/1.1",
                                         (("Host", "example.com"), ("X-Test", "one"), ("x-test", "two"))))
        self.assertEqual(reader.read(), b"BODY")
        with self.assertRaises(FrozenInstanceError):
            head.method = "POST"

    def test_valid_methods(self):
        for method in (b"GET", b"HEAD", b"POST", b"PUT", b"DELETE", b"OPTIONS"):
            with self.subTest(method=method):
                head = self.request(method + b" http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
                self.assertEqual(head.method, method.decode("ascii"))

    def test_invalid_request_lines(self):
        lines = (b"GET /relative HTTP/1.1", b"GET https://example.com/ HTTP/1.1",
                 b"GET http:///path HTTP/1.1", b"GET  http://example.com/ HTTP/1.1",
                 b"GET\thttp://example.com/ HTTP/1.1", b"G@T http://example.com/ HTTP/1.1",
                 b"GET http://example.com/ HTTP/1.0", b"GET http://example.com/",
                 b"GET http://example.com/\xff HTTP/1.1", b"GET http://example.com/\x00 HTTP/1.1")
        for line in lines:
            with self.subTest(line=line), self.assertRaises(HTTPHeadError):
                self.request(line + b"\r\nHost: example.com\r\n\r\n")

    def test_request_failure_codes_are_stable(self):
        cases = (
            (b"broken\r\n\r\n", "invalid_request_line"),
            (b"GET http://example.com/ HTTP/1.0\r\nHost: example.com\r\n\r\n",
             "unsupported_http_version"),
            (b"GET https://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n",
             "unsupported_request_target_form"),
            (b"GET http://example.com/\xff HTTP/1.1\r\nHost: example.com\r\n\r\n",
             "invalid_request_target_characters"),
            (b"GET http://example.com/ HTTP/1.1\nHost: example.com\r\n\r\n",
             "invalid_line_ending"),
            (b"GET http://example.com/ HTTP/1.1\r\nBad Name: x\r\n\r\n",
             "invalid_header_name"),
            (b"GET http://example.com/ HTTP/1.1\r\nX: bad\x01value\r\n\r\n",
             "invalid_header_value"),
            (b"GET http://example.com/ HTTP/1.1\r\n folded\r\n\r\n",
             "obsolete_line_folding"),
            (b"CONNECT example.com HTTP/1.1\r\nHost: example.com\r\n\r\n",
             "invalid_connect_authority"),
            (b"GET http://example.com/ HTTP/1.1\r\n\r\n",
             "host_count_invalid"),
            (b"GET http://example.com/ HTTP/1.1\r\nHost: a\r\nhost: b\r\n\r\n",
             "host_count_invalid"),
            (b"GET http://example.com/ HTTP/1.1\r\nHost:\r\n\r\n",
             "host_value_empty"),
            (b"CONNECT example.com:443 HTTP/1.1\r\nHost: [bad]\r\n\r\n",
             "invalid_connect_host"),
            (b"CONNECT example.com:443 HTTP/1.1\r\nHost: other.example:443\r\n\r\n",
             "connect_authority_mismatch"),
        )
        for request, expected_code in cases:
            with self.subTest(failure_code=expected_code):
                with self.assertRaises(HTTPHeadError) as caught:
                    self.request(request)
                self.assertEqual(caught.exception.failure_code, expected_code)

    def test_connect_failure_metadata_contains_structure_only(self):
        diagnostics = {}
        request = (b"CONNECT example.com:443 HTTP/1.1\r\n"
                   b"Host: other.example\r\nAuthorization: confidential\r\n\r\n")
        with self.assertRaises(HTTPHeadError) as caught:
            self.request(request, diagnostics=diagnostics)
        self.assertEqual(caught.exception.failure_code, "connect_authority_mismatch")
        self.assertEqual(diagnostics, {
            "method": "CONNECT",
            "http_version": "HTTP/1.1",
            "target_kind": "connect_authority",
            "host_count": 1,
            "host_port_present": False,
            "connect_authority_port_present": True,
            "authority_comparison": "mismatch",
        })
        self.assertNotIn("other.example", repr(diagnostics))
        self.assertNotIn("confidential", repr(diagnostics))

    def test_connect_authority_comparison_metadata(self):
        matching = {}
        self.request(b"CONNECT example.com:443 HTTP/1.1\r\nHost: EXAMPLE.COM:0443\r\n\r\n",
                     diagnostics=matching)
        self.assertEqual(matching["authority_comparison"], "match")
        mismatching = {}
        request = b"CONNECT example.com:443 HTTP/1.1\r\nHost: other.example:443\r\n\r\n"
        with self.assertRaises(HTTPHeadError):
            self.request(request, diagnostics=mismatching)
        self.assertEqual(mismatching["authority_comparison"], "mismatch")

    def test_unsupported_method_has_501(self):
        for method, target in ((b"PATCH", b"/relative"), (b"get", b"http://example.com/")):
            with self.subTest(method=method), self.assertRaises(HTTPHeadError) as caught:
                self.request(method + b" " + target + b" HTTP/1.1\r\nHost: example.com\r\n\r\n")
            self.assertEqual(caught.exception.status_code, 501)

    def test_connect_authorities(self):
        for target in (b"example.com:443", b"[2001:db8::1]:443", b"192.0.2.1:65535"):
            with self.subTest(target=target):
                head = self.request(b"CONNECT " + target + b" HTTP/1.1\r\nHost: " + target + b"\r\n\r\n")
                self.assertEqual(head.method, "CONNECT")
                self.assertEqual(head.target, target.decode("ascii"))

    def test_invalid_connect_authorities(self):
        for target in (b"example.com", b"example.com:", b":443", b"example.com:0",
                       b"example.com:65536", b"example.com:abc", b"example.com:443:1",
                       b"user@example.com:443", b"example.com/path:443", b"*.example:443",
                       b"[2001:db8::1", b"[2001:db8::1]", b"[bad::address]:443",
                       b"[2001:db8::1]extra:443", b"2001:db8::1:443", b"[fe80::1%1]:443",
                       b"999.999.999.999:443", b"example.com:443?x", b"example.com:443#x"):
            with self.subTest(target=target), self.assertRaises(HTTPHeadError) as caught:
                self.request(b"CONNECT " + target + b" HTTP/1.1\r\nHost: example.com\r\n\r\n")
            self.assertEqual(caught.exception.status_code, 400)

    def test_connect_parsing_does_not_call_routing(self):
        with patch("local_proxy.routing.route_url", side_effect=AssertionError("routing called")) as route:
            head = self.request(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        self.assertEqual(head.method, "CONNECT")
        route.assert_not_called()

    def test_connect_host_equivalence(self):
        cases = ((b"example.com:443", b"example.com:443"),
                 (b"ExAmPlE.CoM:443", b"eXaMpLe.cOm:443"),
                 (b"192.0.2.1:443", b"192.0.2.1:443"),
                 (b"[2001:db8::1]:443", b"[2001:0DB8:0:0:0:0:0:1]:443"),
                 (b"example.com:000443", b"EXAMPLE.COM:0443"))
        for target, host in cases:
            with self.subTest(target=target, host=host):
                head = self.request(b"CONNECT " + target + b" HTTP/1.1\r\nHost: " + host + b"\r\n\r\n")
                self.assertEqual(head.target, target.decode("ascii"))
                self.assertEqual(head.headers, (("Host", host.decode("ascii")),))

    def test_connect_host_without_port_matches_target_hostname(self):
        cases = ((b"example.com:443", b"EXAMPLE.COM"),
                 (b"192.0.2.1:443", b"192.0.2.1"),
                 (b"[2001:db8::1]:443", b"[2001:0DB8:0:0:0:0:0:1]"))
        for target, host in cases:
            with self.subTest(target=target, host=host):
                head = self.request(b"CONNECT " + target + b" HTTP/1.1\r\nHost: " +
                                    host + b"\r\n\r\n")
                self.assertEqual(head.target, target.decode("ascii"))

    def test_connect_host_mismatch_or_invalid(self):
        for host in (b"other.example:443", b"other.example", b"example.com:444",
                     b"user@example.com:443", b"example.com:abc", b"[bad]:443",
                     b"example.com:0", b"example.com:65536", b"example.com:443/path",
                     b"example.com.:443", b"example.com:443\xff"):
            with self.subTest(host=host), self.assertRaises(HTTPHeadError) as caught:
                self.request(b"CONNECT example.com:443 HTTP/1.1\r\nHost: " + host + b"\r\n\r\n")
            self.assertEqual(caught.exception.status_code, 400)

    def test_connect_requires_exactly_one_host(self):
        for headers in (b"", b"Host:\r\n", b"Host: example.com:443\r\nhost: example.com:443\r\n"):
            with self.subTest(headers=headers), self.assertRaises(HTTPHeadError) as caught:
                self.request(b"CONNECT example.com:443 HTTP/1.1\r\n" + headers + b"\r\n")
            self.assertEqual(caught.exception.status_code, 400)

    def test_http11_requires_one_host(self):
        for headers in (b"", b"Host:\r\n", b"Host: a\r\nhost: b\r\n"):
            with self.subTest(headers=headers), self.assertRaises(HTTPHeadError):
                self.request(b"GET http://example.com/ HTTP/1.1\r\n" + headers + b"\r\n")

    def test_valid_response_and_informational(self):
        reader = io.BytesIO(b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\nLink: </b>\r\n\r\nHTTP/1.1 200 OK\r\n\r\nbody")
        first = read_response_head(reader, self.limits)
        second = read_response_head(reader, self.limits)
        self.assertEqual(first, ResponseHead("HTTP/1.1", 103, "Early Hints", (("Link", "</a>"), ("Link", "</b>"))))
        self.assertTrue(first.informational)
        self.assertFalse(second.informational)
        self.assertEqual(reader.read(), b"body")

    def test_invalid_status_lines(self):
        for line in (b"HTTP/1.0 200 OK", b"HTTP/1.1 99 reason", b"HTTP/1.1 200", b"HTTP/1.1 200 bad\x00reason",
                     b"HTTP/1.1 000 bad", b"HTTP/1.1 2a0 bad", b"HTTP/1.1  200 OK"):
            with self.subTest(line=line), self.assertRaises(HTTPHeadError):
                self.response(line + b"\r\n\r\n")

    def test_response_status_range(self):
        for status in (100, 200, 304, 404, 500, 599):
            with self.subTest(status=status):
                head = self.response(f"HTTP/1.1 {status} reason\r\n\r\n".encode("ascii"))
                self.assertEqual(head.status, status)
        for status in ("099", "600", "999"):
            with self.subTest(status=status), self.assertRaises(HTTPHeadError):
                self.response(f"HTTP/1.1 {status} reason\r\n\r\n".encode("ascii"))

    def test_header_name_and_value_validation(self):
        for header in (b"Bad Name: x", b"Name : x", b": value", b"No-Delimiter", b"X: bad\x00value",
                       b"X: bad\x7fvalue", b"X: bad\x01value", b" X: folded", b"\tcontinued"):
            with self.subTest(header=header), self.assertRaises(HTTPHeadError):
                self.response(b"HTTP/1.1 200 OK\r\n" + header + b"\r\n\r\n")
        result = self.response(b"HTTP/1.1 200 OK\r\nX: \t\xff\t\r\n\r\n")
        self.assertEqual(result.headers, (("X", "ÿ"),))

    def test_crlf_required(self):
        for data in (b"HTTP/1.1 200 OK\n\n", b"HTTP/1.1 200 OK\r\nX: value\n\n",
                     b"HTTP/1.1 200 OK\r\nX: a\rb\r\n\r\n", b"HTTP/1.1 200 OK\r\nX: value\r\n",
                     b"HTTP/1.1 200 OK\r\n\r"):
            with self.subTest(data=data), self.assertRaises(HTTPHeadError):
                self.response(data)

    def test_header_count_limit(self):
        data = b"HTTP/1.1 200 OK\r\nX: 1\r\nY: 2\r\n\r\n"
        self.assertEqual(len(self.response(data, LimitsConfig(100, 2, 1)).headers), 2)
        with self.assertRaises(HTTPHeadError) as caught:
            self.response(data, LimitsConfig(100, 1, 1))
        self.assertEqual(caught.exception.status_code, 431)

    def test_total_head_bytes_limit(self):
        data = b"HTTP/1.1 200 OK\r\nX: 1\r\n\r\n"
        self.assertEqual(self.response(data, LimitsConfig(len(data), 2, 1)).status, 200)
        with self.assertRaises(HTTPHeadError) as caught:
            self.response(data, LimitsConfig(len(data) - 1, 2, 1))
        self.assertEqual(caught.exception.status_code, 431)


class FramingTests(unittest.TestCase):
    def test_content_length_digit_limit(self):
        value = "9" * 19
        self.assertEqual(request_body_framing("POST", (("Content-Length", value),)).length, int(value))
        for value in ("9" * 20, "0" * 5000):
            with self.subTest(digits=len(value)), patch("local_proxy.headers.int", create=True) as conversion:
                with self.assertRaises(HTTPHeadError) as caught:
                    request_body_framing("POST", (("Content-Length", value),))
                self.assertEqual(caught.exception.status_code, 400)
                self.assertEqual(caught.exception.failure_code, "content_length_digit_limit")
                conversion.assert_not_called()

    def test_response_content_length(self):
        self.assertEqual(response_body_framing("GET", 200, (("Content-Length", "12"),)),
                         BodyFraming("content_length", 12, False))

    def test_response_chunked(self):
        self.assertEqual(response_body_framing("GET", 200, (("Transfer-Encoding", "chunked"),)),
                         BodyFraming("chunked", None, False))

    def test_duplicate_trailers_preserved(self):
        limits = LimitsConfig(4096, 100, 128)
        for start, parse in ((b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\n", read_request_head),
                             (b"HTTP/1.1 200 OK\r\n", read_response_head)):
            with self.subTest(start=start):
                head = parse(io.BytesIO(start + b"Trailer: Digest\r\ntrailer: Checksum\r\n\r\n"), limits)
                self.assertEqual(head.headers[-2:], (("Trailer", "Digest"), ("trailer", "Checksum")))
                framing = (request_body_framing("POST", head.headers) if isinstance(head, RequestHead)
                           else response_body_framing("GET", 200, head.headers))
                self.assertTrue(framing.trailer_declared)

    def test_content_length(self):
        for value, expected in (("0", 0), ("0012", 12)):
            with self.subTest(value=value):
                self.assertEqual(request_body_framing("POST", (("Content-Length", value),)),
                                 BodyFraming("content_length", expected, False))
        for value in ("-1", "+1", "", "1, 1", "1.0", "１２", "1 2"):
            with self.subTest(value=value), self.assertRaises(HTTPHeadError):
                request_body_framing("POST", (("Content-Length", value),))
        with self.assertRaises(HTTPHeadError) as caught:
            request_body_framing("POST", (("Content-Length", "-1"),))
        self.assertEqual(caught.exception.failure_code, "invalid_content_length")
        with self.assertRaises(HTTPHeadError) as caught:
            request_body_framing("POST", (("Content-Length", "1"), ("content-length", "1")))
        self.assertEqual(caught.exception.failure_code, "ambiguous_body_framing")

    def test_transfer_encoding(self):
        self.assertEqual(request_body_framing("PUT", (("Transfer-Encoding", "ChUnKeD"),)),
                         BodyFraming("chunked", None, False))
        for value in ("gzip", "gzip, chunked", "chunked, chunked", "", "chunked;foo=bar"):
            with self.subTest(value=value), self.assertRaises(HTTPHeadError):
                request_body_framing("PUT", (("Transfer-Encoding", value),))
        with self.assertRaises(HTTPHeadError) as caught:
            request_body_framing("PUT", (("Transfer-Encoding", "gzip"),))
        self.assertEqual(caught.exception.failure_code, "unsupported_transfer_encoding")
        with self.assertRaises(HTTPHeadError):
            request_body_framing("PUT", (("Transfer-Encoding", "chunked"), ("transfer-encoding", "chunked")))

    def test_transfer_encoding_with_content_length_rejected(self):
        headers = (("Transfer-Encoding", "chunked"), ("Content-Length", "0"))
        for operation in (lambda: request_body_framing("POST", headers),
                          lambda: response_body_framing("GET", 200, headers),
                          lambda: response_body_framing("HEAD", 200, headers)):
            with self.assertRaises(HTTPHeadError):
                operation()

    def test_bodyless_and_close_delimited(self):
        self.assertEqual(request_body_framing("DELETE", ()), BodyFraming("none", None, False))
        self.assertEqual(response_body_framing("GET", 200, ()), BodyFraming("close_delimited", None, False))
        self.assertEqual(response_body_framing("HEAD", 200, (("Content-Length", "20"),)), BodyFraming("none", None, False))
        self.assertEqual(response_body_framing("GET", 304, (("Content-Length", "20"),)), BodyFraming("none", None, False))
        for status in (100, 103, 204):
            with self.subTest(status=status):
                self.assertEqual(response_body_framing("GET", status, ()), BodyFraming("none", None, False))
                with self.assertRaises(HTTPHeadError):
                    response_body_framing("GET", status, (("Content-Length", "0"),))

    def test_trailer_detection(self):
        self.assertEqual(request_body_framing("POST", (("Trailer", "Digest"), ("Transfer-Encoding", "chunked"))),
                         BodyFraming("chunked", None, True))
        self.assertEqual(response_body_framing("GET", 200, (("Trailer", "Digest"),)),
                         BodyFraming("close_delimited", None, True))
        self.assertTrue(response_body_framing("HEAD", 200, (("Trailer", "Digest"),)).trailer_declared)

    def test_hop_by_hop_and_connection_tokens(self):
        headers = (("X-Keep", "1"), ("Connection", " Foo, BAR "), ("foo", "remove"),
                   ("Set-Cookie", "a"), ("BAR", "remove"), ("connection", "Other"),
                   ("other", "remove"), ("Transfer-Encoding", "chunked"), ("TE", "trailers"),
                   ("Proxy-Authorization", "secret"), ("Trailer", "Digest"), ("Upgrade", "websocket"),
                   ("Keep-Alive", "x"), ("Proxy-Connection", "x"), ("Proxy-Authenticate", "x"),
                   ("Set-Cookie", "b"), ("X-Keep", "2"))
        self.assertEqual(filter_hop_by_hop(headers), (("X-Keep", "1"), ("Set-Cookie", "a"),
                                                     ("Set-Cookie", "b"), ("X-Keep", "2")))
        for value in ("foo,,bar", "", "bad name", "café"):
            with self.subTest(value=value), self.assertRaises(HTTPHeadError):
                filter_hop_by_hop((("Connection", value),))
        with self.assertRaises(HTTPHeadError) as caught:
            filter_hop_by_hop((("Connection", "bad name"),))
        self.assertEqual(caught.exception.failure_code, "invalid_connection_header")
