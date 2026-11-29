"""ورودی و خروجی محدود و قابل لغو برای socket غیرمسدودشونده."""

import select
import socket
import time
from threading import Event

_POLL_SECONDS = 0.1


class CancelledIO(Exception):
    """عملیات پس از انتخاب نتیجهٔ دیگر متوقف شده است."""


def _wait(sock: socket.socket, write: bool, deadline: float, cancel: Event | None) -> None:
    while True:
        if cancel is not None and cancel.is_set():
            raise CancelledIO()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("socket I/O timed out")
        readable, writable, exceptional = select.select(
            [] if write else [sock], [sock] if write else [], [sock], min(remaining, _POLL_SECONDS)
        )
        if cancel is not None and cancel.is_set():
            raise CancelledIO()
        if time.monotonic() >= deadline:
            raise TimeoutError("socket I/O timed out")
        if exceptional:
            raise OSError("socket I/O failed")
        if readable or writable:
            return


class SocketReader:
    """reader با buffer محدود؛ مالک socket نیست."""

    def __init__(self, sock: socket.socket, timeout: float, buffer_size: int,
                 cancel: Event | None = None):
        if sock.gettimeout() != 0.0 or timeout <= 0 or buffer_size <= 0:
            raise ValueError("nonblocking socket and positive limits required")
        self.socket = sock
        self.timeout = timeout
        self.buffer_size = buffer_size
        self.cancel = cancel
        self._buffer = bytearray()
        self.failure = None

    def _check(self):
        if self.cancel is not None and self.cancel.is_set():
            raise CancelledIO()

    def take_buffered(self, max_bytes: int) -> bytes:
        """حداکثر max_bytes بایت از buffer داخلی را بدون socket I/O برمی‌دارد."""
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        count = min(max_bytes, len(self._buffer))
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    def _receive(self, deadline: float) -> bytes:
        while True:
            self._check()
            _wait(self.socket, False, deadline, self.cancel)
            self._check()
            if time.monotonic() >= deadline:
                raise TimeoutError("socket I/O timed out")
            try:
                return self.socket.recv(self.buffer_size)
            except BlockingIOError:
                continue

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            raise ValueError("a bounded read size is required")
        self._check()
        if not size:
            return b""
        try:
            if not self._buffer:
                self._buffer.extend(self._receive(time.monotonic() + self.timeout))
            self._check()
            data = bytes(self._buffer[:size])
            del self._buffer[:size]
            return data
        except OSError as exc:
            self.failure = exc
            raise

    def readline(self, size: int = -1) -> bytes:
        if size < 0:
            raise ValueError("a bounded line size is required")
        self._check()
        if not size:
            return b""
        deadline = time.monotonic() + self.timeout
        result = bytearray()
        try:
            while len(result) < size:
                self._check()
                if not self._buffer:
                    data = self._receive(deadline)
                    if not data:
                        break
                    self._buffer.extend(data)
                self._check()
                count = min(len(self._buffer), size - len(result))
                newline = self._buffer.find(b"\n", 0, count)
                if newline >= 0:
                    count = newline + 1
                result.extend(self._buffer[:count])
                del self._buffer[:count]
                if newline >= 0:
                    break
            return bytes(result)
        except OSError as exc:
            self.failure = exc
            raise

    def readline_with_deadline(self, size: int, deadline: float) -> bytes:
        """Read one line under a caller-owned absolute monotonic deadline."""
        if size < 0:
            raise ValueError("a bounded line size is required")
        self._check()
        if not size:
            return b""
        result = bytearray()
        try:
            while len(result) < size:
                self._check()
                if time.monotonic() >= deadline:
                    raise TimeoutError("socket I/O timed out")
                if not self._buffer:
                    data = self._receive(deadline)
                    if time.monotonic() >= deadline:
                        raise TimeoutError("socket I/O timed out")
                    if not data:
                        break
                    self._buffer.extend(data)
                self._check()
                if time.monotonic() >= deadline:
                    raise TimeoutError("socket I/O timed out")
                count = min(len(self._buffer), size - len(result))
                newline = self._buffer.find(b"\n", 0, count)
                if newline >= 0:
                    count = newline + 1
                result.extend(self._buffer[:count])
                del self._buffer[:count]
                if newline >= 0:
                    break
            if time.monotonic() >= deadline:
                raise TimeoutError("socket I/O timed out")
            return bytes(result)
        except OSError as exc:
            self.failure = exc
            raise


class SocketWriter:
    """writer بدون buffer خروجی و بدون مالکیت socket."""

    def __init__(self, sock: socket.socket, timeout: float, cancel: Event | None = None):
        if sock.gettimeout() != 0.0 or timeout <= 0:
            raise ValueError("nonblocking socket and positive timeout required")
        self.socket = sock
        self.timeout = timeout
        self.cancel = cancel

    def write(self, data) -> int:
        deadline = time.monotonic() + self.timeout
        while True:
            _wait(self.socket, True, deadline, self.cancel)
            if self.cancel is not None and self.cancel.is_set():
                raise CancelledIO()
            if time.monotonic() >= deadline:
                raise TimeoutError("socket I/O timed out")
            try:
                return self.socket.send(data)
            except BlockingIOError:
                continue

    def write_with_deadline(self, data, deadline: float) -> int:
        """Write once using a caller-owned absolute monotonic deadline."""
        while True:
            _wait(self.socket, True, deadline, self.cancel)
            if self.cancel is not None and self.cancel.is_set():
                raise CancelledIO()
            if time.monotonic() >= deadline:
                raise TimeoutError("socket I/O timed out")
            try:
                count = self.socket.send(data)
            except BlockingIOError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError("socket I/O timed out")
            return count
