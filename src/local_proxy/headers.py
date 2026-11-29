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

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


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
        raise HTTPHeadError("اندازه HTTP head بیش از حد مجاز است", 431)
    if not line.endswith(b"\r\n") or b"\r" in line[:-2] or b"\n" in line[:-2]:
        raise HTTPHeadError("خط HTTP باید با CRLF پایان یابد")
    return line


def _read_head(reader: BinaryIO, limits: LimitsConfig) -> tuple[bytes, Headers]:
    remaining = limits.max_header_bytes
    first = _read_line(reader, remaining)
    remaining -= len(first)
    headers = []
    while True:
        line = _read_line(reader, remaining)
        remaining -= len(line)
        if line == b"\r\n":
            return first[:-2], tuple(headers)
        if len(headers) >= limits.max_header_count:
            raise HTTPHeadError("تعداد headerها بیش از حد مجاز است", 431)
        raw = line[:-2]
        if raw.startswith((b" ", b"\t")):
            raise HTTPHeadError("خط ادامه header مجاز نیست")
        name, separator, value = raw.partition(b":")
        if not separator or not _TOKEN.fullmatch(name):
            raise HTTPHeadError("نام header معتبر نیست")
        if any((byte < 32 and byte != 9) or byte == 127 for byte in value):
            raise HTTPHeadError("مقدار header معتبر نیست")
        headers.append((name.decode("ascii"), value.strip(b" \t").decode("latin-1")))


def _validate_connect_target(target: bytes) -> tuple[str, int]:
    try:
        authority = target.decode("ascii")
        if authority.startswith("["):
            closing = authority.find("]")
            if closing < 0 or authority[closing + 1:closing + 2] != ":":
                raise ValueError
            host = authority[1:closing]
            if "%" in host:
                raise ValueError
            host = str(ipaddress.IPv6Address(host))
            port = authority[closing + 2:]
        else:
            host, separator, port = authority.partition(":")
            if not separator or not host:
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
        if not re.fullmatch(r"[0-9]+", port, flags=re.ASCII):
            raise ValueError
        significant_port = port.lstrip("0")
        if not significant_port or len(significant_port) > 5 or int(significant_port) > 65535:
            raise ValueError
        return host, int(significant_port)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPHeadError("CONNECT authority معتبر نیست") from exc


def read_request_head(reader: BinaryIO, limits: LimitsConfig) -> RequestHead:
    """یک HTTP/1.1 request head را از reader دودویی می‌خواند."""
    line, headers = _read_head(reader, limits)
    parts = line.split(b" ")
    if len(parts) != 3 or not _TOKEN.fullmatch(parts[0]):
        raise HTTPHeadError("request line معتبر نیست")
    raw_method, target, version = parts
    if version != b"HTTP/1.1":
        raise HTTPHeadError("نسخه HTTP پشتیبانی نمی‌شود")
    method = raw_method.decode("ascii")
    if method not in _METHODS:
        raise HTTPHeadError("method پشتیبانی نمی‌شود", 501)
    if method == "CONNECT":
        target_authority = _validate_connect_target(target)
    elif not target.startswith(b"http://") or not target[7:].split(b"/", 1)[0].split(b"?", 1)[0]:
        raise HTTPHeadError("request-target باید absolute HTTP URL باشد")
    if any(byte <= 32 or byte >= 127 for byte in target):
        raise HTTPHeadError("request-target معتبر نیست")
    host_values = [value for name, value in headers if name.lower() == "host"]
    if len(host_values) != 1 or not host_values[0]:
        raise HTTPHeadError("یک header معتبر Host لازم است")
    if method == "CONNECT":
        try:
            host_authority = host_values[0].encode("ascii")
        except UnicodeEncodeError as exc:
            raise HTTPHeadError("CONNECT Host معتبر نیست") from exc
        if target_authority != _validate_connect_target(host_authority):
            raise HTTPHeadError("CONNECT Host با request-target مطابقت ندارد")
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
        raise HTTPHeadError("framing نامعتبر یا تکراری است")
    if lengths:
        if not re.fullmatch(r"[0-9]+", lengths[0], flags=re.ASCII):
            raise HTTPHeadError("Content-Length معتبر نیست")
        if len(lengths[0]) > _MAX_CONTENT_LENGTH_DIGITS:
            raise HTTPHeadError("Content-Length بیش از حد مجاز است")
        try:
            length = int(lengths[0])
        except ValueError as exc:
            raise HTTPHeadError("Content-Length معتبر نیست") from exc
        return BodyFraming("content_length", length, trailer)
    if encodings:
        if encodings[0].lower() != "chunked":
            raise HTTPHeadError("Transfer-Encoding پشتیبانی نمی‌شود")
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
            raise HTTPHeadError("framing برای این status مجاز نیست")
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
                    raise HTTPHeadError("Connection معتبر نیست") from exc
                if not _TOKEN.fullmatch(encoded):
                    raise HTTPHeadError("Connection معتبر نیست")
                connection_names.add(token.lower())
    removed = _HOP_BY_HOP | connection_names
    return tuple((name, value) for name, value in headers if name.lower() not in removed)
