"""هماهنگی یک transaction برای درخواست HTTP از طریق upstream proxy."""

import errno
import logging
import select
import socket
import sys
import threading
import time
from typing import BinaryIO, Protocol, runtime_checkable
from urllib.parse import urlsplit

from ._socket_io import CancelledIO, SocketReader, SocketWriter
from .headers import (HTTPHeadError, RequestHead, filter_hop_by_hop, read_request_head,
                      read_response_head, request_body_framing, response_body_framing)
from .models import ProxyConfig
from .routing import InvalidUrlError, route_url
from .streaming import BodyFramingError, stream_body


@runtime_checkable
class _CancellableReader(Protocol):
    socket: socket.socket
    cancel: "_CancellationSignal | None"
    failure: OSError | None

    def read(self, size: int = -1) -> bytes: ...
    def readline(self, size: int = -1) -> bytes: ...


class _CancellationSignal(Protocol):
    def is_set(self) -> bool: ...
    def wait(self, timeout: float | None = None) -> bool: ...


class _CancellationGroup:
    """Event-like OR of cancellation sources, polled without a helper thread."""

    __slots__ = ("_events",)

    def __init__(self, events: tuple[_CancellationSignal, ...]):
        self._events = events

    def is_set(self) -> bool:
        return any(event.is_set() for event in self._events)

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            if deadline is None:
                pause = 0.02
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self.is_set()
                pause = min(0.02, remaining)
            self._events[0].wait(pause)
        return True


def _combine_cancel(*events: _CancellationSignal | None) -> _CancellationSignal | None:
    unique = tuple({id(event): event for event in events if event is not None}.values())
    if not unique:
        return None
    if len(unique) == 1:
        return unique[0]
    return _CancellationGroup(unique)


class _TransactionError(Exception):
    def __init__(self, status: int):
        self.status = status


_REASONS = {400: "Bad Request", 408: "Request Timeout", 417: "Expectation Failed",
            431: "Request Header Fields Too Large", 500: "Internal Server Error",
            501: "Not Implemented", 502: "Bad Gateway", 504: "Gateway Timeout"}


def _write_all(writer: SocketWriter, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        count = writer.write(remaining)
        if count <= 0 or count > len(remaining):
            raise OSError("socket write failed")
        remaining = remaining[count:]


def _head(start: str, headers: tuple[tuple[str, str], ...]) -> bytes:
    return (start + "\r\n" + "".join(f"{name}: {value}\r\n" for name, value in headers)
            + "\r\n").encode("latin-1")


def _connect(config: ProxyConfig, cancel: _CancellationSignal | None = None) -> socket.socket:
    if cancel is not None and cancel.is_set():
        raise CancelledIO()
    deadline = time.monotonic() + config.timeouts.upstream_connect_seconds
    last_error = None
    addresses = socket.getaddrinfo(config.upstream.host, config.upstream.port, type=socket.SOCK_STREAM)
    if cancel is not None and cancel.is_set():
        raise CancelledIO()
    for family, kind, proto, _, address in addresses:
        if cancel is not None and cancel.is_set():
            raise CancelledIO()
        if time.monotonic() >= deadline:
            raise TimeoutError("upstream connect timed out")
        sock = socket.socket(family, kind, proto)
        try:
            sock.setblocking(False)
            result = sock.connect_ex(address)
            if result not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY,
                              getattr(errno, "WSAEWOULDBLOCK", 10035)):
                raise OSError(result, "upstream connect failed")
            if result:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise CancelledIO()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("upstream connect timed out")
                    poll = min(remaining, 0.1) if cancel is not None else remaining
                    _, writable, exceptional = select.select([], [sock], [sock], poll)
                    if cancel is not None and cancel.is_set():
                        raise CancelledIO()
                    if time.monotonic() >= deadline:
                        raise TimeoutError("upstream connect timed out")
                    if exceptional:
                        raise OSError("upstream connect failed")
                    if writable:
                        error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if error:
                            raise OSError(error, "upstream connect failed")
                        break
            if cancel is not None and cancel.is_set():
                raise CancelledIO()
            return sock
        except CancelledIO:
            sock.close()
            raise
        except OSError as exc:
            sock.close()
            last_error = exc
            if isinstance(exc, TimeoutError):
                raise
    if last_error is not None:
        raise last_error
    raise OSError("no upstream address")


def _filtered(headers, framing, *, host=None, metadata_length=None):
    result = [(name, value) for name, value in filter_hop_by_hop(headers)
              if name.lower() not in ("content-length", "transfer-encoding")
              and (host is None or name.lower() not in ("host", "expect"))]
    if host is not None:
        result.append(("Host", host))
    if metadata_length is not None:
        result.append(("Content-Length", metadata_length))
    elif framing.kind == "content_length":
        result.append(("Content-Length", str(framing.length)))
    elif framing.kind == "chunked":
        result.append(("Transfer-Encoding", "chunked"))
    result.append(("Connection", "close"))
    return tuple(result)


def _upload_status(error: Exception, reader: _CancellableReader) -> int:
    if isinstance(error, BodyFramingError):
        return 400
    if reader.failure is error:
        return 408 if isinstance(error, TimeoutError) else 400
    return 504 if isinstance(error, TimeoutError) else 502


def forward_http_transaction(client_socket: socket.socket, client_reader: BinaryIO,
                             config: ProxyConfig, logger: logging.Logger,
                             request_id: str, *,
                             cancel: threading.Event | None = None) -> RequestHead | None:
    """یک درخواست HTTP را منتقل می‌کند یا CONNECT را به caller واگذار می‌کند."""
    reader: _CancellableReader = client_reader
    if (not isinstance(reader, _CancellableReader) or reader.socket is not client_socket or
            client_socket.gettimeout() != 0.0):
        raise ValueError("client requires its own nonblocking SocketReader")
    original_cancel = reader.cancel
    client_writer = SocketWriter(client_socket, config.timeouts.client_read_seconds, cancel)
    upstream = None
    upload_thread = None
    upload_cancel = threading.Event()
    upload_failed = threading.Event()
    lock = threading.Lock()
    decision = {"value": None, "error": None, "bytes": 0}
    join_attempted = False
    main_join_failed = False
    stage = "request"
    failure_code = None
    request_diagnostics: dict[str, object] = {}
    started = time.monotonic()
    logger.info("request_started", extra={"request_id": request_id})
    try:
        request_cancel = _combine_cancel(original_cancel, cancel)
        if request_cancel is not original_cancel:
            reader.cancel = request_cancel
        try:
            request = read_request_head(reader, config.limits,
                                        diagnostics=request_diagnostics)
            if request.method == "CONNECT":
                return request
            routing = route_url(config, request.target)
            framing = request_body_framing(request.method, request.headers)
            filter_hop_by_hop(request.headers)
            expectations = [value for name, value in request.headers if name.lower() == "expect"]
            if expectations and (len(expectations) != 1 or expectations[0].lower() != "100-continue"):
                failure_code = "unsupported_expectation"
                raise _TransactionError(417)
            if framing.trailer_declared:
                failure_code = "request_trailer_unsupported"
                raise _TransactionError(501)
        except HTTPHeadError as exc:
            failure_code = exc.failure_code
            raise _TransactionError(exc.status_code) from exc
        except CancelledIO:
            raise
        except InvalidUrlError as exc:
            failure_code = "invalid_http_url"
            raise _TransactionError(400) from exc
        except TimeoutError as exc:
            failure_code = "request_read_timeout"
            raise _TransactionError(408) from exc
        except OSError as exc:
            failure_code = "request_io_error"
            raise _TransactionError(400) from exc

        if routing.route is not None:
            logger.info("route_matched", extra={"request_id": request_id,
                        "profile_name": routing.profile_name, "route_index": routing.route_index})
        stage = "upstream_connect"
        try:
            upstream = (_connect(config) if cancel is None else _connect(config, cancel))
            upstream_writer = SocketWriter(
                upstream, config.timeouts.upstream_io_seconds,
                _combine_cancel(upload_cancel, cancel),
            )
            upstream_reader = SocketReader(upstream, config.timeouts.upstream_io_seconds,
                                           config.limits.stream_buffer_bytes,
                                           _combine_cancel(upload_failed, cancel))
            authority = urlsplit(routing.target_url).netloc
            headers = _filtered(request.headers, framing, host=authority)
            _write_all(upstream_writer, _head(f"{request.method} {routing.target_url} HTTP/1.1", headers))
        except CancelledIO:
            raise
        except TimeoutError as exc:
            raise _TransactionError(504) from exc
        except (OSError, HTTPHeadError) as exc:
            raise _TransactionError(502) from exc
        if expectations:
            _write_all(client_writer, b"HTTP/1.1 100 Continue\r\n\r\n")

        reader.cancel = _combine_cancel(upload_cancel, original_cancel, cancel)
        reader.failure = None

        def upload():
            try:
                count = stream_body(reader, upstream_writer, framing, config.limits)
                with lock:
                    decision["bytes"] = count
            except CancelledIO:
                pass
            except Exception as exc:
                with lock:
                    if decision["value"] is None:
                        decision["value"] = "upload_failed"
                        decision["error"] = exc
                        upload_failed.set()

        upload_thread = threading.Thread(target=upload, name=f"proxy-upload-{request_id}")
        upload_thread.start()
        stage = "upstream_response"
        informationals = 0
        try:
            while True:
                response = read_response_head(upstream_reader, config.limits)
                framing_headers = response.headers
                if response.informational:
                    framing_headers = tuple((name, value) for name, value in response.headers
                                            if name.lower() not in ("content-length", "transfer-encoding"))
                response_framing = response_body_framing(request.method, response.status, framing_headers)
                if response_framing.trailer_declared:
                    raise _TransactionError(502)
                if response.informational:
                    informationals += 1
                    if informationals > 100 or response.status == 101:
                        raise _TransactionError(502)
                    if response.status != 100:
                        response_headers = tuple(
                            (name, value) for name, value in filter_hop_by_hop(response.headers)
                            if name.lower() not in ("content-length", "transfer-encoding")
                        )
                        _write_all(client_writer, _head(f"HTTP/1.1 {response.status} {response.reason}", response_headers))
                    continue
                metadata = None
                if request.method == "HEAD" or response.status == 304:
                    metadata = next((value for name, value in response.headers
                                     if name.lower() == "content-length"), None)
                response_headers = _filtered(response.headers, response_framing, metadata_length=metadata)
                with lock:
                    if decision["value"] == "upload_failed":
                        raise _TransactionError(_upload_status(decision["error"], reader))
                    decision["value"] = "final"
                upload_cancel.set()
                break
        except CancelledIO as exc:
            if cancel is not None and cancel.is_set():
                raise
            with lock:
                error = decision["error"]
            raise _TransactionError(_upload_status(error, reader) if error else 502) from exc
        except (HTTPHeadError, BodyFramingError) as exc:
            raise _TransactionError(502) from exc
        except TimeoutError as exc:
            raise _TransactionError(504) from exc
        except OSError as exc:
            raise _TransactionError(502) from exc

        join_attempted = True
        try:
            upload_thread.join(2.0)
        except Exception:
            main_join_failed = True
            raise
        if upload_thread.is_alive():
            raise RuntimeError("upload thread did not terminate")
        stage = "client_response"
        _write_all(client_writer, _head(f"HTTP/1.1 {response.status} {response.reason}", response_headers))
        upstream_reader.cancel = cancel
        count = stream_body(upstream_reader, client_writer, response_framing, config.limits)
        logger.info("response_completed", extra={"request_id": request_id, "status": response.status,
                    "request_bytes": decision["bytes"], "response_bytes": count,
                    "duration_seconds": time.monotonic() - started})
    except CancelledIO:
        logger.info("request_cancelled", extra={"request_id": request_id, "stage": stage})
    except Exception as exc:
        status = exc.status if isinstance(exc, _TransactionError) else 500
        log_fields: dict[str, object] = {
            "request_id": request_id,
            "stage": stage,
            "status": status,
        }
        if stage == "request":
            log_fields["failure_code"] = failure_code or "unclassified_request_error"
            log_fields.update(request_diagnostics)
        logger.info("request_failed", extra=log_fields)
        if decision["value"] != "final":
            try:
                _write_all(client_writer, _head(f"HTTP/1.1 {status} {_REASONS[status]}",
                                                (("Content-Length", "0"), ("Connection", "close"))))
            except (OSError, CancelledIO):
                pass
        if main_join_failed or (isinstance(exc, RuntimeError) and upload_thread is not None
                                and upload_thread.is_alive()):
            raise
    finally:
        upload_cancel.set()
        try:
            if upload_thread is not None and not join_attempted and upload_thread.is_alive():
                join_attempted = True
                upload_thread.join(2.0)
        except Exception:
            logger.exception("upload_cleanup_failed", extra={"request_id": request_id})
        try:
            if upstream is not None:
                upstream.close()
        except Exception:
            logger.exception("upstream_cleanup_failed", extra={"request_id": request_id})
        if upload_thread is not None and upload_thread.is_alive():
            logger.error("upload_thread_still_running", extra={"request_id": request_id})
            try:
                client_socket.shutdown(socket.SHUT_RDWR)
            except Exception:
                logger.exception("client_shutdown_failed", extra={"request_id": request_id})
            try:
                upload_thread.join(2.0)
            except Exception:
                logger.exception("upload_cleanup_failed", extra={"request_id": request_id})
        if upload_thread is None or not upload_thread.is_alive():
            try:
                reader.cancel = original_cancel
            except Exception:
                logger.exception("reader_cleanup_failed", extra={"request_id": request_id})
        else:
            if sys.exc_info()[0] is None:
                raise RuntimeError("upload thread did not terminate")
    return None
