"""چرخهٔ عمر listener و workerهای اتصال‌های client."""

from __future__ import annotations

import logging
import select
import socket
import threading
import time
import uuid

from ._socket_io import SocketReader
from .connect_tunnel import handle_connect_tunnel
from .headers import RequestHead
from .http_forward import forward_http_transaction
from .models import ProxyConfig


class ProxyServer:
    """سرور محلی تک‌درخواست‌به‌ازای‌هر‌اتصال با سقف worker قابل تنظیم."""

    _ACCEPT_POLL_SECONDS = 0.1
    _REJECT_WRITE_SECONDS = 0.2
    _SHUTDOWN_GRACE_SECONDS = 30.0
    _FORCED_JOIN_SECONDS = 2.0

    def __init__(self, config: ProxyConfig, logger: logging.Logger) -> None:
        self.config = config
        self.logger = logger
        self._stop_accepting = threading.Event()
        self._cancel = threading.Event()
        self._slots = threading.BoundedSemaphore(config.application.max_connections)
        self._registry_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._workers: dict[threading.Thread, socket.socket] = {}
        self._listener: socket.socket | None = self._bind_listener(config.server.host,
                                                                    config.server.port)
        self._serve_thread: threading.Thread | None = None
        self._shutdown_started = False

    @staticmethod
    def _bind_listener(host: str, port: int) -> socket.socket:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                       flags=socket.AI_PASSIVE)
        last_error: OSError | None = None
        for family, kind, proto, _, address in addresses:
            listener = socket.socket(family, kind, proto)
            try:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(address)
                listener.listen()
                listener.setblocking(False)
                return listener
            except OSError as exc:
                last_error = exc
                try:
                    listener.close()
                except OSError:
                    pass
        if last_error is not None:
            raise last_error
        raise OSError("no listening address available")

    @property
    def address(self) -> tuple:
        """آدرس واقعی listener؛ برای port صفر در آزمون‌ها نیز قابل استفاده است."""
        listener = self._listener
        if listener is None:
            raise RuntimeError("server listener is closed")
        return listener.getsockname()

    def serve_forever(self) -> None:
        """اتصال‌ها را می‌پذیرد تا زمان درخواست shutdown."""
        with self._registry_lock:
            if self._serve_thread is not None:
                raise RuntimeError("server is already serving")
            self._serve_thread = threading.current_thread()

        while not self._stop_accepting.is_set():
            listener = self._listener
            if listener is None:
                break
            try:
                readable, _, exceptional = select.select(
                    [listener], [], [listener], self._ACCEPT_POLL_SECONDS)
            except (OSError, ValueError) as exc:
                if self._stop_accepting.is_set():
                    break
                self.logger.error("accept_wait_failed", extra={"error_type": type(exc).__name__})
                raise
            if self._stop_accepting.is_set():
                break
            if exceptional:
                self.logger.error("listener_failed")
                break
            if not readable:
                continue
            try:
                client_socket, _ = listener.accept()
            except BlockingIOError:
                continue
            except (OSError, ValueError) as exc:
                if self._stop_accepting.is_set():
                    break
                self.logger.error("accept_failed", extra={"error_type": type(exc).__name__})
                continue
            self._dispatch(client_socket)

    def _dispatch(self, client_socket: socket.socket) -> None:
        request_id = uuid.uuid4().hex
        with self._registry_lock:
            stopping = self._shutdown_started or self._stop_accepting.is_set()
        if stopping:
            self.logger.info("client_rejected", extra={"request_id": request_id,
                                                        "reason": "shutdown"})
            self._close_client(client_socket, request_id)
            return

        try:
            client_socket.setblocking(False)
        except OSError as exc:
            self.logger.info("client_rejected", extra={"request_id": request_id,
                                                        "reason": "socket_setup",
                                                        "error_type": type(exc).__name__})
            self._close_client(client_socket, request_id)
            return

        if not self._slots.acquire(blocking=False):
            with self._registry_lock:
                stopping = self._shutdown_started or self._stop_accepting.is_set()
            if stopping:
                self.logger.info("client_rejected", extra={"request_id": request_id,
                                                            "reason": "shutdown"})
                self._close_client(client_socket, request_id)
                return
            self.logger.info("client_rejected", extra={"request_id": request_id,
                                                        "reason": "capacity"})
            self._send_capacity_response(client_socket)
            self._close_client(client_socket, request_id)
            return

        worker = None
        start_error: Exception | None = None
        stopping = False
        with self._registry_lock:
            if self._shutdown_started or self._stop_accepting.is_set():
                stopping = True
            else:
                try:
                    worker = threading.Thread(target=self._worker,
                                              args=(client_socket, request_id),
                                              name=f"local-proxy-{request_id}", daemon=True)
                    self._workers[worker] = client_socket
                    worker.start()
                except Exception as exc:
                    if worker is not None:
                        self._workers.pop(worker, None)
                    start_error = exc
        if stopping:
            self._slots.release()
            self.logger.info("client_rejected", extra={"request_id": request_id,
                                                        "reason": "shutdown"})
            self._close_client(client_socket, request_id)
            return
        if start_error is not None:
            self._slots.release()
            self.logger.error("worker_start_failed", extra={"request_id": request_id,
                                                              "error_type": type(start_error).__name__})
            self._close_client(client_socket, request_id)

    def _worker(self, client_socket: socket.socket, request_id: str) -> None:
        try:
            reader = SocketReader(client_socket, self.config.timeouts.client_read_seconds,
                                  self.config.limits.stream_buffer_bytes, self._cancel)
            request = forward_http_transaction(client_socket, reader, self.config,
                                               self.logger, request_id, cancel=self._cancel)
            if request is not None:
                if not isinstance(request, RequestHead):
                    raise TypeError("HTTP handler returned an invalid CONNECT request")
                handle_connect_tunnel(client_socket, reader, request, self.config,
                                      self.logger, request_id, cancel=self._cancel)
        except Exception as exc:
            self.logger.error("worker_failed", extra={"request_id": request_id,
                                                       "error_type": type(exc).__name__})
        finally:
            try:
                self._close_client(client_socket, request_id)
            finally:
                try:
                    with self._registry_lock:
                        self._workers.pop(threading.current_thread(), None)
                finally:
                    self._slots.release()

    def _send_capacity_response(self, client_socket: socket.socket) -> None:
        response = (b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n")
        view = memoryview(response)
        deadline = time.monotonic() + self._REJECT_WRITE_SECONDS
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                _, writable, exceptional = select.select([], [client_socket],
                                                           [client_socket], remaining)
                if exceptional or not writable:
                    return
                count = client_socket.send(view)
            except (OSError, ValueError):
                return
            if count <= 0 or count > len(view):
                return
            view = view[count:]

    def _close_client(self, client_socket: socket.socket, request_id: str) -> None:
        try:
            client_socket.close()
        except Exception as exc:
            self.logger.error("client_close_failed", extra={"request_id": request_id,
                                                              "error_type": type(exc).__name__})

    def shutdown(self) -> None:
        """توقف پذیرش، مهلت طبیعی ۳۰ثانیه‌ای و سپس cancellation اتصال‌های باقیمانده."""
        with self._shutdown_lock:
            with self._registry_lock:
                if self._shutdown_started:
                    return
                self._shutdown_started = True
                self._stop_accepting.set()
                listener, self._listener = self._listener, None
                serve_thread = self._serve_thread
            if listener is not None:
                try:
                    listener.close()
                except Exception as exc:
                    self.logger.error("listener_close_failed",
                                      extra={"error_type": type(exc).__name__})
            if serve_thread is not None and serve_thread is not threading.current_thread():
                try:
                    serve_thread.join(self._ACCEPT_POLL_SECONDS * 2)
                except Exception as exc:
                    self.logger.error("accept_thread_join_failed",
                                      extra={"error_type": type(exc).__name__})

            grace_deadline = time.monotonic() + self._SHUTDOWN_GRACE_SECONDS
            while True:
                with self._registry_lock:
                    workers = tuple(self._workers)
                if not workers:
                    if serve_thread is not None and serve_thread is not threading.current_thread():
                        try:
                            serve_thread.join(self._ACCEPT_POLL_SECONDS * 2)
                        except Exception as exc:
                            self.logger.error("accept_thread_join_failed",
                                              extra={"error_type": type(exc).__name__})
                    return
                remaining = grace_deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    workers[0].join(min(remaining, self._ACCEPT_POLL_SECONDS))
                except Exception as exc:
                    self.logger.error("worker_join_failed", extra={"error_type": type(exc).__name__})

            self.logger.info("shutdown_grace_expired")
            self._cancel.set()
            with self._registry_lock:
                remaining_workers = tuple(self._workers.items())
            for _, client_socket in remaining_workers:
                try:
                    client_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                except Exception as exc:
                    self.logger.error("client_shutdown_failed",
                                      extra={"error_type": type(exc).__name__})
                self._close_client(client_socket, "")

            final_deadline = time.monotonic() + self._FORCED_JOIN_SECONDS
            for worker, _ in remaining_workers:
                if worker is threading.current_thread():
                    continue
                remaining = final_deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    worker.join(remaining)
                except Exception as exc:
                    self.logger.error("worker_final_join_failed",
                                      extra={"error_type": type(exc).__name__})
            if serve_thread is not None and serve_thread is not threading.current_thread():
                try:
                    serve_thread.join(self._ACCEPT_POLL_SECONDS * 2)
                except Exception as exc:
                    self.logger.error("accept_thread_join_failed",
                                      extra={"error_type": type(exc).__name__})

