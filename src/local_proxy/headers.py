"""Parsing محدود HTTP head و تعیین framing بدون خواندن body.

ورودی parser یک buffered reader دودویی با متد readline(size) است؛ همان
reader باید برای خواندن body نیز استفاده شود.
"""

import ipaddress
import re
from dataclasses import dataclass
from typing import BinaryIO, Literal

from .models import LimitsConfig


Headers = tuple[tuple[str, str], ...]
_TOKEN = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_METHODS = frozenset(("GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "CONNECT"))
_MAX_CONTENT_LENGTH_DIGITS = 19
_HOP_BY_HOP = frozenset((
    "connection", "keep-alive", "proxy-connection", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
))


class HTTPHeadError(ValueError):
    """خطای head با status پیشنهادی برای request client."""

    def __init__(self, message: str, status_code: int = 400, *,
                 failure_code: str = "invalid_http_head"):
        super().__init__(message)
        self.status_code = status_code
        self.failure_code = failure_code


@dataclass(frozen=True, slots=True)
class RequestHead:
    method: str
    target: str
    version: str
    headers: Headers


@dataclass(frozen=True, slots=True)
class ResponseHead:
    version: str
    status: int
    reason: str
    headers: Headers

    @property
    def informational(self) -> bool:
        return 100 <= self.status < 200


@dataclass(frozen=True, slots=True)
class BodyFraming:
    kind: Literal["none", "content_length", "chunked", "close_delimited"]
    length: int | None
    trailer_declared: bool


def _read_line(reader: BinaryIO, remaining: int) -> bytes:
    line = reader.readline(remaining + 1)
    if len(line) > remaining:
        raise HTTPHeadError("اندازه HTTP head بیش از حد مجاز است", 431,
                            failure_code="head_size_limit")
    if not line.endswith(b"\r\n") or b"\r" in line[:-2] or b"\n" in line[:-2]:
        raise HTTPHeadError("خط HTTP باید با CRLF پایان یابد",
                            failure_code="invalid_line_ending")
    return line


def _has_explicit_port(authority: bytes) -> bool:
    if authority.startswith(b"["):
        closing = authority.find(b"]")
        return closing >= 0 and authority[closing + 1:closing + 2] == b":"
    return authority.count(b":") == 1


def _record_request_line(line: bytes, diagnostics: dict[str, object]) -> None:
    parts = line.split(b" ")
    raw_method = parts[0] if parts else b""
    diagnostics["method"] = (raw_method.decode("ascii")
                              if raw_method in {method.encode("ascii") for method in _METHODS}
                              else "other")
    diagnostics["http_version"] = (
        "HTTP/1.1" if len(parts) >= 3 and parts[2] == b"HTTP/1.1"
        else "other" if len(parts) >= 3 else None
    )
    raw_target = parts[1] if len(parts) >= 2 else b""
    if raw_method == b"CONNECT":
        diagnostics["target_kind"] = "connect_authority"
        diagnostics["connect_authority_port_present"] = _has_explicit_port(raw_target)
        diagnostics["authority_comparison"] = "unknown"
    elif raw_target.startswith(b"http://"):
        diagnostics["target_kind"] = "absolute_http"
        diagnostics["authority_comparison"] = "not_applicable"
    elif raw_target.startswith(b"https://"):
        diagnostics["target_kind"] = "absolute_https"
        diagnostics["authority_comparison"] = "not_applicable"
    elif len(parts) >= 2:
        diagnostics["target_kind"] = "other"
        diagnostics["authority_comparison"] = "not_applicable"


def _read_head(reader: BinaryIO, limits: LimitsConfig,
               diagnostics: dict[str, object] | None = None) -> tuple[bytes, Headers]:
    remaining = limits.max_header_bytes
    first = _read_line(reader, remaining)
    if diagnostics is not None:
        _record_request_line(first[:-2], diagnostics)
    remaining -= len(first)
    headers = []
    while True:
        line = _read_line(reader, remaining)
        remaining -= len(line)
        if line == b"\r\n":
            return first[:-2], tuple(headers)
        if len(headers) >= limits.max_header_count:
            raise HTTPHeadError("تعداد headerها بیش از حد مجاز است", 431,
                                failure_code="header_count_limit")
        raw = line[:-2]
        if raw.startswith((b" ", b"\t")):
            raise HTTPHeadError("خط ادامه header مجاز نیست",
                                failure_code="obsolete_line_folding")
        name, separator, value = raw.partition(b":")
        if not separator or not _TOKEN.fullmatch(name):
            raise HTTPHeadError("نام header معتبر نیست", failure_code="invalid_header_name")
        if any((byte < 32 and byte != 9) or byte == 127 for byte in value):
            raise HTTPHeadError("مقدار header معتبر نیست", failure_code="invalid_header_value")
        if diagnostics is not None and name.lower() == b"host":
            host_count = int(diagnostics.get("host_count", 0)) + 1
            diagnostics["host_count"] = host_count
            diagnostics["host_port_present"] = (
                _has_explicit_port(value.strip(b" \t")) if host_count == 1 else None
            )
        headers.append((name.decode("ascii"), value.strip(b" \t").decode("latin-1")))


def _parse_connect_authority(authority: str, *, allow_missing_port: bool
                             ) -> tuple[str, int | None]:
    """Parse a CONNECT authority or its Host authority form without network I/O."""
    if authority.startswith("["):
        closing = authority.find("]")
        if closing < 0:
            raise ValueError
        host = authority[1:closing]
        suffix = authority[closing + 1:]
        if suffix == "" and allow_missing_port:
            port_text = None
        elif suffix.startswith(":") and suffix.count(":") == 1:
            port_text = suffix[1:]
        else:
            raise ValueError
        if "%" in host:
            raise ValueError
        host = str(ipaddress.IPv6Address(host))
    else:
        colon_count = authority.count(":")
        if colon_count == 0 and allow_missing_port:
            host = authority
            port_text = None
        elif colon_count == 1:
            host, port_text = authority.split(":", 1)
        else:
            raise ValueError
        if not host:
            raise ValueError
        try:
            host = str(ipaddress.IPv4Address(host))
        except ValueError:
            bare = host[:-1] if host.endswith(".") else host
            labels = bare.split(".")
            if (all(char in "0123456789." for char in host) or len(bare) > 253 or
                any(not label or len(label) > 63 or not re.fullmatch(
                    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?", label
                ) for label in labels)):
                raise ValueError
            host = host.lower()

    if port_text is None:
        return host, None
    if not re.fullmatch(r"[0-9]+", port_text, flags=re.ASCII):
        raise ValueError
    significant_port = port_text.lstrip("0")
    if not significant_port or len(significant_port) > 5 or int(significant_port) > 65535:
        raise ValueError
    return host, int(significant_port)


def _validate_connect_target(target: bytes, *,
                             failure_code: str = "invalid_connect_authority") -> tuple[str, int]:
    try:
        host, port = _parse_connect_authority(target.decode("ascii"), allow_missing_port=False)
        if port is None:
            raise ValueError
        return host, port
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPHeadError("CONNECT authority معتبر نیست",
                            failure_code=failure_code) from exc


def _validate_connect_host(authority: bytes, *,
                           failure_code: str = "invalid_connect_host"
                           ) -> tuple[str, int | None]:
    """Validate CONNECT's Host authority, whose port is optional under HTTP/1.1."""
    try:
        return _parse_connect_authority(authority.decode("ascii"), allow_missing_port=True)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPHeadError("CONNECT Host معتبر نیست",
                            failure_code=failure_code) from exc


def read_request_head(reader: BinaryIO, limits: LimitsConfig, *,
                      diagnostics: dict[str, object] | None = None) -> RequestHead:
    """یک HTTP/1.1 request head را از reader دودویی می‌خواند."""
    if diagnostics is not None:
        diagnostics.update({
            "method": None,
            "http_version": None,
            "target_kind": None,
            "host_count": 0,
            "host_port_present": None,
            "connect_authority_port_present": None,
            "authority_comparison": "unknown",
        })
    line, headers = _read_head(reader, limits, diagnostics)
    parts = line.split(b" ")
    if len(parts) != 3 or not _TOKEN.fullmatch(parts[0]):
        raise HTTPHeadError("request line معتبر نیست", failure_code="invalid_request_line")
    raw_method, target, version = parts
    if version != b"HTTP/1.1":
        raise HTTPHeadError("نسخه HTTP پشتیبانی نمی‌شود",
                            failure_code="unsupported_http_version")
    method = raw_method.decode("ascii")
    if method not in _METHODS:
        raise HTTPHeadError("method پشتیبانی نمی‌شود", 501,
                            failure_code="unsupported_method")
    if method == "CONNECT":
        try:
            target_authority = _validate_connect_target(target)
        except HTTPHeadError:
            if diagnostics is not None:
                diagnostics["authority_comparison"] = "invalid"
            raise
    elif not target.startswith(b"http://") or not target[7:].split(b"/", 1)[0].split(b"?", 1)[0]:
        raise HTTPHeadError("request-target باید absolute HTTP URL باشد",
                            failure_code="unsupported_request_target_form")
    if any(byte <= 32 or byte >= 127 for byte in target):
        raise HTTPHeadError("request-target معتبر نیست",
                            failure_code="invalid_request_target_characters")
    host_values = [value for name, value in headers if name.lower() == "host"]
    if diagnostics is not None:
        diagnostics["host_count"] = len(host_values)
        diagnostics["host_port_present"] = (
            _has_explicit_port(host_values[0].encode("latin-1")) if len(host_values) == 1 else None
        )
    if len(host_values) != 1 or not host_values[0]:
        code = "host_count_invalid" if len(host_values) != 1 else "host_value_empty"
        raise HTTPHeadError("یک header معتبر Host لازم است", failure_code=code)
    if method == "CONNECT":
        try:
            host_authority = host_values[0].encode("ascii")
        except UnicodeEncodeError as exc:
            if diagnostics is not None:
                diagnostics["authority_comparison"] = "invalid"
            raise HTTPHeadError("CONNECT Host معتبر نیست",
                                failure_code="invalid_connect_host") from exc
        try:
            parsed_host_authority = _validate_connect_host(host_authority)
        except HTTPHeadError:
            if diagnostics is not None:
                diagnostics["authority_comparison"] = "invalid"
            raise
        host_matches = parsed_host_authority[0] == target_authority[0]
        port_matches = (parsed_host_authority[1] is None or
                        parsed_host_authority[1] == target_authority[1])
        if not host_matches or not port_matches:
            if diagnostics is not None:
                diagnostics["authority_comparison"] = "mismatch"
            raise HTTPHeadError("CONNECT Host با request-target مطابقت ندارد",
                                failure_code="connect_authority_mismatch")
        if diagnostics is not None:
            diagnostics["authority_comparison"] = "match"
    return RequestHead(method, target.decode("ascii"), version.decode("ascii"), headers)


def read_response_head(reader: BinaryIO, limits: LimitsConfig) -> ResponseHead:
    """یک HTTP/1.1 response head را از reader دودویی می‌خواند."""
    line, headers = _read_head(reader, limits)
    parts = line.split(b" ", 2)
    if len(parts) != 3 or parts[0] != b"HTTP/1.1" or not re.fullmatch(rb"[1-5][0-9]{2}", parts[1]):
        raise HTTPHeadError("status line معتبر نیست")
    reason = parts[2]
    if any((byte < 32 and byte != 9) or byte == 127 for byte in reason):
        raise HTTPHeadError("reason phrase معتبر نیست")
    return ResponseHead("HTTP/1.1", int(parts[1]), reason.decode("latin-1"), headers)


def _body_framing(headers: Headers) -> BodyFraming:
    lengths = [value for name, value in headers if name.lower() == "content-length"]
    encodings = [value for name, value in headers if name.lower() == "transfer-encoding"]
    trailer = any(name.lower() == "trailer" for name, _ in headers)
    if len(lengths) > 1 or len(encodings) > 1 or (lengths and encodings):
        raise HTTPHeadError("framing نامعتبر یا تکراری است",
                            failure_code="ambiguous_body_framing")
    if lengths:
        if not re.fullmatch(r"[0-9]+", lengths[0], flags=re.ASCII):
            raise HTTPHeadError("Content-Length معتبر نیست",
                                failure_code="invalid_content_length")
        if len(lengths[0]) > _MAX_CONTENT_LENGTH_DIGITS:
            raise HTTPHeadError("Content-Length بیش از حد مجاز است",
                                failure_code="content_length_digit_limit")
        try:
            length = int(lengths[0])
        except ValueError as exc:
            raise HTTPHeadError("Content-Length معتبر نیست",
                                failure_code="invalid_content_length") from exc
        return BodyFraming("content_length", length, trailer)
    if encodings:
        if encodings[0].lower() != "chunked":
            raise HTTPHeadError("Transfer-Encoding پشتیبانی نمی‌شود",
                                failure_code="unsupported_transfer_encoding")
        return BodyFraming("chunked", None, trailer)
    return BodyFraming("none", None, trailer)


def request_body_framing(method: str, headers: Headers) -> BodyFraming:
    """framing درخواست را بدون توجه به نام method تعیین می‌کند."""
    return _body_framing(headers)


def response_body_framing(method: str, status: int, headers: Headers) -> BodyFraming:
    """framing پاسخ را با لحاظ method و status تعیین می‌کند."""
    framing = _body_framing(headers)
    if 100 <= status < 200 or status == 204:
        if framing.kind != "none":
            raise HTTPHeadError("framing برای این status مجاز نیست",
                                failure_code="forbidden_response_framing")
        return framing
    if method == "HEAD" or status == 304:
        return BodyFraming("none", None, framing.trailer_declared)
    if framing.kind == "none":
        return BodyFraming("close_delimited", None, framing.trailer_declared)
    return framing


def filter_hop_by_hop(headers: Headers) -> Headers:
    """headerهای hop-by-hop را با حفظ ترتیب سایر موارد حذف می‌کند."""
    connection_names = set()
    for name, value in headers:
        if name.lower() == "connection":
            for item in value.split(","):
                token = item.strip(" \t")
                try:
                    encoded = token.encode("ascii")
                except UnicodeEncodeError as exc:
                    raise HTTPHeadError("Connection معتبر نیست",
                                        failure_code="invalid_connection_header") from exc
                if not _TOKEN.fullmatch(encoded):
                    raise HTTPHeadError("Connection معتبر نیست",
                                        failure_code="invalid_connection_header")
                connection_names.add(token.lower())
    removed = _HOP_BY_HOP | connection_names
    return tuple((name, value) for name, value in headers if name.lower() not in removed)
