"""انتقال مرحله‌ای body با اعتبارسنجی framing."""

import re
from typing import BinaryIO

from .headers import BodyFraming
from .models import LimitsConfig

__all__ = ("stream_body",)

_TOKEN = rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
_QUOTED = rb'"(?:[\t !#-\[\]-~\x80-\xff]|\\[\t -~\x80-\xff])*"'
_CHUNK_LINE = re.compile(
    rb"([0-9A-Fa-f]+)(?:[ \t]*;[ \t]*" + _TOKEN
    + rb"(?:[ \t]*=[ \t]*(?:" + _TOKEN + rb"|" + _QUOTED + rb"))?)*"
)


class BodyFramingError(ValueError):
    """خطا در framing ورودی body."""


def _write_all(writer: BinaryIO, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        count = writer.write(remaining)
        if type(count) is not int or count <= 0 or count > len(remaining):
            raise OSError("writer returned an invalid byte count")
        remaining = remaining[count:]


def _read_exact(reader: BinaryIO, length: int) -> bytes:
    data = bytearray()
    while len(data) < length:
        part = reader.read(length - len(data))
        if not part:
            raise BodyFramingError("unexpected EOF in body framing")
        if len(part) > length - len(data):
            raise OSError("reader returned too many bytes")
        data.extend(part)
    return bytes(data)


def _stream_exact(reader: BinaryIO, writer: BinaryIO, length: int,
                  buffer_size: int, chunked: bool = False) -> int:
    remaining = length
    while remaining:
        size = min(remaining, buffer_size)
        data = reader.read(size)
        if not data:
            raise BodyFramingError("unexpected EOF in body")
        if len(data) > size:
            raise OSError("reader returned too many bytes")
        if chunked:
            _write_all(writer, f"{len(data):x}\r\n".encode("ascii"))
        _write_all(writer, data)
        if chunked:
            _write_all(writer, b"\r\n")
        remaining -= len(data)
    return length


def _stream_chunked(reader: BinaryIO, writer: BinaryIO, limits: LimitsConfig) -> int:
    total = 0
    while True:
        line = reader.readline(limits.max_header_bytes + 1)
        if len(line) > limits.max_header_bytes:
            raise BodyFramingError("chunk metadata exceeds limit")
        if not line.endswith(b"\r\n"):
            raise BodyFramingError("incomplete chunk-size line")
        match = _CHUNK_LINE.fullmatch(line[:-2])
        if match is None:
            raise BodyFramingError("invalid chunk-size or extension")
        digits = match.group(1).lstrip(b"0")
        if len(digits) > 16:
            raise BodyFramingError("chunk size exceeds limit")
        size = int(digits, 16) if digits else 0
        if not size:
            if _read_exact(reader, 2) != b"\r\n":
                raise BodyFramingError("trailers are not supported")
            _write_all(writer, b"0\r\n\r\n")
            return total
        total += _stream_exact(reader, writer, size, limits.stream_buffer_bytes, True)
        if _read_exact(reader, 2) != b"\r\n":
            raise BodyFramingError("invalid chunk data terminator")


def stream_body(reader: BinaryIO, writer: BinaryIO, framing: BodyFraming,
                limits: LimitsConfig) -> int:
    """body را منتقل می‌کند و تعداد byteهای decode‌شده را برمی‌گرداند."""
    if (type(limits.stream_buffer_bytes) is not int or limits.stream_buffer_bytes <= 0 or
            type(limits.max_header_bytes) is not int or limits.max_header_bytes <= 0):
        raise ValueError("stream limits must be positive integers")
    if framing.kind == "content_length":
        if type(framing.length) is not int or framing.length < 0:
            raise ValueError("invalid content length")
    elif framing.kind not in ("none", "chunked", "close_delimited") or framing.length is not None:
        raise ValueError("invalid body framing")
    if framing.trailer_declared:
        raise BodyFramingError("trailers are not supported")
    if framing.kind == "none":
        return 0
    if framing.kind == "content_length":
        return _stream_exact(reader, writer, framing.length, limits.stream_buffer_bytes)
    if framing.kind == "chunked":
        return _stream_chunked(reader, writer, limits)
    total = 0
    while True:
        data = reader.read(limits.stream_buffer_bytes)
        if not data:
            return total
        if len(data) > limits.stream_buffer_bytes:
            raise OSError("reader returned too many bytes")
        _write_all(writer, data)
        total += len(data)
