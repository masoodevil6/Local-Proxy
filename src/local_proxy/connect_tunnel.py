"""مدیریت CONNECT از طریق upstream proxy و relay دوطرفهٔ TCP."""

import errno
import logging
import select
import socket
import threading
import time
from ._socket_io import CancelledIO, SocketReader, SocketWriter
from .headers import (HTTPHeadError, RequestHead, _validate_connect_host,
                      _validate_connect_target,
                      filter_hop_by_hop, read_response_head)
from .models import ProxyConfig

_POLL_SECONDS = 0.1
_REASONS = {400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway", 504: "Gateway Timeout"}


def _write_all(writer: SocketWriter, data: bytes, deadline: float | None = None) -> None:
    remaining = memoryview(data)
    while remaining:
        if deadline is None:
            count = writer.write(remaining)
        else:
            count = writer.write_with_deadline(remaining, deadline)
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0 or count > len(remaining):
            raise OSError("socket write failed")
        remaining = remaining[count:]


class _DeadlineReader:
    """Adapt SocketReader to keep one absolute deadline across a parsed head."""

    __slots__ = ("_reader", "_deadline")

    def __init__(self, reader: SocketReader, deadline: float):
        self._reader = reader
        self._deadline = deadline

    def readline(self, size: int = -1) -> bytes:
        return self._reader.readline_with_deadline(size, self._deadline)


def _read_response_head_with_deadline(reader: SocketReader, limits, deadline: float):
    return read_response_head(_DeadlineReader(reader, deadline), limits)


def _read_upstream_response(reader: SocketReader, limits, deadline: float, forward_informational):
    informationals = 0
    while True:
        response = _read_response_head_with_deadline(reader, limits, deadline)
        if not response.informational:
            return response
        informationals += 1
        if response.status == 101 or informationals > 100:
            raise HTTPHeadError("پاسخ informational پشتیبانی نمی‌شود")
        if response.status != 100:
            forward_informational(response)


def _head(status: int, reason: str, headers: tuple[tuple[str, str], ...]) -> bytes:
    fields = "".join(f"{name}: {value}\r\n" for name, value in headers)
    return f"HTTP/1.1 {status} {reason}\r\n{fields}\r\n".encode("latin-1")


def _authority(request: RequestHead) -> tuple[str, int, str]:
    if request.method != "CONNECT" or request.version != "HTTP/1.1":
        raise HTTPHeadError("درخواست CONNECT معتبر نیست")
    try:
        target_bytes = request.target.encode("ascii")
    except UnicodeEncodeError as exc:
        raise HTTPHeadError("CONNECT authority معتبر نیست") from exc
    target_host, target_port = _validate_connect_target(target_bytes)
    hosts = [value for name, value in request.headers if name.lower() == "host"]
    if len(hosts) != 1:
        raise HTTPHeadError("یک header معتبر Host لازم است")
    try:
        host, port = _validate_connect_host(hosts[0].encode("ascii"))
    except (UnicodeEncodeError, HTTPHeadError) as exc:
        raise HTTPHeadError("CONNECT Host معتبر نیست") from exc
    if host != target_host or (port is not None and port != target_port):
        raise HTTPHeadError("CONNECT Host با request-target مطابقت ندارد")
    host_text = f"[{target_host}]" if ":" in target_host else target_host
    return target_host, target_port, f"{host_text}:{target_port}"


def _connect_upstream(config: ProxyConfig, cancel: threading.Event | None) -> socket.socket:
    deadline = time.monotonic() + config.timeouts.upstream_connect_seconds
    addresses = socket.getaddrinfo(config.upstream.host, config.upstream.port,
                                   type=socket.SOCK_STREAM)
    last_error = None
    for family, kind, proto, _, address in addresses:
        if cancel is not None and cancel.is_set():
            raise CancelledIO()
        if time.monotonic() >= deadline:
            raise TimeoutError("upstream connect timed out")
        sock = socket.socket(family, kind, proto)
        try:
            sock.setblocking(False)
            result = sock.connect_ex(address)
            pending = (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY,
                       getattr(errno, "WSAEWOULDBLOCK", 10035),
                       getattr(errno, "WSAEINPROGRESS", 10036))
            if result not in (0, *pending):
                raise OSError(result, "upstream connect failed")
            if result:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise CancelledIO()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("upstream connect timed out")
                    _, writable, exceptional = select.select(
                        [], [sock], [sock], min(remaining, _POLL_SECONDS))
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
            return sock
        except CancelledIO:
            sock.close()
            raise
        except OSError as exc:
            sock.close()
            if isinstance(exc, TimeoutError):
                raise
            last_error = exc
    if last_error is not None:
        raise last_error
    raise OSError("no upstream address")


def _relay(client_socket: socket.socket, client_reader: SocketReader,
           upstream_socket: socket.socket, upstream_reader: SocketReader,
           buffer_size: int, idle_seconds: float, cancel: threading.Event | None) -> None:
    to_upstream = bytearray()
    to_client = bytearray()
    client_prefetch = True
    upstream_prefetch = True
    client_eof = False
    upstream_eof = False
    upstream_write_closed = False
    client_write_closed = False
    idle_deadline = time.monotonic() + idle_seconds

    while True:
        if cancel is not None and cancel.is_set():
            raise CancelledIO()

        if client_prefetch and len(to_upstream) < buffer_size:
            available = buffer_size - len(to_upstream)
            data = client_reader.take_buffered(available)
            to_upstream.extend(data)
            if len(data) < available:
                client_prefetch = False
        if upstream_prefetch and len(to_client) < buffer_size:
            available = buffer_size - len(to_client)
            data = upstream_reader.take_buffered(available)
            to_client.extend(data)
            if len(data) < available:
                upstream_prefetch = False

        if client_eof and not to_upstream and not upstream_write_closed:
            upstream_socket.shutdown(socket.SHUT_WR)
            upstream_write_closed = True
        if upstream_eof and not to_client and not client_write_closed:
            client_socket.shutdown(socket.SHUT_WR)
            client_write_closed = True
        if client_eof and upstream_eof and not to_upstream and not to_client:
            return

        remaining = idle_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("CONNECT tunnel idle timeout")

        readers = []
        writers = []
        if not client_eof and not client_prefetch and len(to_upstream) < buffer_size:
            readers.append(client_socket)
        if not upstream_eof and not upstream_prefetch and len(to_client) < buffer_size:
            readers.append(upstream_socket)
        if to_upstream and not upstream_write_closed:
            writers.append(upstream_socket)
        if to_client and not client_write_closed:
            writers.append(client_socket)

        readable, writable, exceptional = select.select(
            readers, writers, [client_socket, upstream_socket], min(remaining, _POLL_SECONDS))
        if cancel is not None and cancel.is_set():
            raise CancelledIO()
        if time.monotonic() >= idle_deadline:
            raise TimeoutError("CONNECT tunnel idle timeout")
        if exceptional:
            raise OSError("CONNECT tunnel socket failed")

        progressed = False
        for source in readable:
            try:
                data = source.recv(min(buffer_size, buffer_size -
                                       (len(to_upstream) if source is client_socket else len(to_client))))
            except BlockingIOError:
                continue
            if data:
                if source is client_socket:
                    to_upstream.extend(data)
                else:
                    to_client.extend(data)
                progressed = True
            elif source is client_socket:
                client_eof = True
            else:
                upstream_eof = True

        for destination in writable:
            pending = to_upstream if destination is upstream_socket else to_client
            if not pending:
                continue
            try:
                count = destination.send(pending)
            except BlockingIOError:
                continue
            if count <= 0 or count > len(pending):
                raise OSError("CONNECT tunnel write failed")
            del pending[:count]
            progressed = True

        if progressed:
            idle_deadline = time.monotonic() + idle_seconds


def handle_connect_tunnel(
    client_socket: socket.socket,
    client_reader: SocketReader,
    request: RequestHead,
    config: ProxyConfig,
    logger: logging.Logger,
    request_id: str,
    *,
    cancel: threading.Event | None = None,
) -> None:
    """CONNECT را از upstream proxy می‌گیرد و پس از موفقیت TCP را relay می‌کند."""
    if (not isinstance(client_reader, SocketReader) or client_reader.socket is not client_socket or
            client_socket.gettimeout() != 0.0):
        raise ValueError("client requires its own nonblocking SocketReader")
    upstream = None
    final_started = False
    stage = "validate"
    client_writer = SocketWriter(client_socket, config.timeouts.tunnel_idle_seconds)
    logger.info("connect_started", extra={"request_id": request_id})

    def send_final(status: int, reason: str, headers: tuple[tuple[str, str], ...] = ()) -> None:
        nonlocal final_started
        final_started = True
        _write_all(client_writer, _head(status, reason, headers))

    def send_error(status: int) -> None:
        send_final(status, _REASONS[status],
                   (("Content-Length", "0"), ("Connection", "close")))

    try:
        try:
            _, port, authority = _authority(request)
        except HTTPHeadError:
            send_error(400)
            logger.info("connect_failed", extra={"request_id": request_id, "status": 400})
            return
        if port not in config.connect.allowed_ports:
            send_error(403)
            logger.info("connect_failed", extra={"request_id": request_id, "status": 403})
            return

        stage = "upstream_connect"
        upstream = _connect_upstream(config, cancel)
        upstream_writer = SocketWriter(upstream, config.timeouts.upstream_io_seconds, cancel)
        upstream_reader = SocketReader(upstream, config.timeouts.upstream_io_seconds,
                                       config.limits.stream_buffer_bytes, cancel)

        connect_request = (
            f"CONNECT {authority} HTTP/1.1\r\n"
            f"Host: {authority}\r\n"
            "\r\n"
        ).encode("ascii")
        stage = "upstream_request"
        request_deadline = time.monotonic() + config.timeouts.upstream_io_seconds
        _write_all(upstream_writer, connect_request, request_deadline)

        stage = "upstream_response"
        response_deadline = time.monotonic() + config.timeouts.upstream_io_seconds

        def forward_informational(response):
            headers = tuple((name, value) for name, value in filter_hop_by_hop(response.headers)
                            if name.lower() not in ("content-length", "transfer-encoding"))
            _write_all(client_writer, _head(response.status, response.reason, headers))

        response = _read_upstream_response(upstream_reader, config.limits,
                                           response_deadline, forward_informational)

        if not 200 <= response.status <= 299:
            send_error(502)
            logger.info("connect_failed", extra={"request_id": request_id, "status": 502,
                                                   "upstream_status": response.status})
            return

        headers = tuple((name, value) for name, value in filter_hop_by_hop(response.headers)
                        if name.lower() not in ("content-length", "transfer-encoding"))
        send_final(response.status, response.reason, headers)
        logger.info("connect_established", extra={"request_id": request_id,
                                                    "upstream_status": response.status})
        stage = "relay"
        _relay(client_socket, client_reader, upstream, upstream_reader,
               config.limits.stream_buffer_bytes, config.timeouts.tunnel_idle_seconds, cancel)
        logger.info("connect_completed", extra={"request_id": request_id})
        return
    except CancelledIO:
        logger.info("connect_cancelled", extra={"request_id": request_id, "stage": stage})
        if final_started:
            _shutdown_client(client_socket, logger, request_id)
    except TimeoutError as exc:
        logger.info("connect_failed", extra={"request_id": request_id, "stage": stage,
                                               "status": 504})
        if not final_started:
            _try_error(send_error, 504, logger, request_id)
        else:
            _shutdown_client(client_socket, logger, request_id)
    except (OSError, HTTPHeadError, ValueError) as exc:
        status = 400 if stage == "validate" else 502
        logger.info("connect_failed", extra={"request_id": request_id, "stage": stage,
                                               "status": status, "error_type": type(exc).__name__})
        if not final_started:
            _try_error(send_error, status, logger, request_id)
        else:
            _shutdown_client(client_socket, logger, request_id)
    except Exception as exc:
        logger.exception("connect_failed", extra={"request_id": request_id, "stage": stage,
                                                   "error_type": type(exc).__name__})
        if not final_started:
            _try_error(send_error, 502, logger, request_id)
        else:
            _shutdown_client(client_socket, logger, request_id)
    finally:
        if upstream is not None:
            try:
                upstream.close()
            except Exception:
                logger.exception("connect_upstream_close_failed", extra={"request_id": request_id})


def _try_error(send_error, status: int, logger: logging.Logger, request_id: str) -> None:
    try:
        send_error(status)
    except Exception:
        logger.exception("connect_error_response_failed", extra={"request_id": request_id,
                                                                   "status": status})


def _shutdown_client(client_socket: socket.socket, logger: logging.Logger, request_id: str) -> None:
    try:
        client_socket.shutdown(socket.SHUT_RDWR)
    except Exception:
        logger.exception("connect_client_shutdown_failed", extra={"request_id": request_id})
