import http.client
import socket
import select
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlsplit, urlunsplit

UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = 18080
LOCAL_PORT = 18081

class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_CONNECT(self):
        try:
            upstream = socket.create_connection(
                (UPSTREAM_HOST, UPSTREAM_PORT), timeout=20
            )
            request = (
                f"CONNECT {self.path} HTTP/1.1\r\n"
                f"Host: {self.path}\r\n"
                "Proxy-Connection: Keep-Alive\r\n\r\n"
            )
            upstream.sendall(request.encode("ascii"))

            response = b""
            while b"\r\n\r\n" not in response:
                chunk = upstream.recv(4096)
                if not chunk:
                    break
                response += chunk

            self.connection.sendall(response)

            if b" 200 " not in response.split(b"\r\n", 1)[0]:
                upstream.close()
                return

            sockets = [self.connection, upstream]
            while True:
                readable, _, exceptional = select.select(
                    sockets, [], sockets, 300
                )
                if exceptional or not readable:
                    break
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    destination = upstream if source is self.connection else self.connection
                    destination.sendall(data)
        except Exception as e:
            print("CONNECT error:", e)
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    def do_GET(self):
        self.forward()

    def do_HEAD(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def do_PUT(self):
        self.forward()

    def do_DELETE(self):
        self.forward()

    def do_OPTIONS(self):
        self.forward()

    def forward(self):
        try:
            original = urlsplit(self.path)

            if not original.scheme or not original.netloc:
                self.send_error(400, "Absolute URL required")
                return

            target = self.path

            if (
                original.hostname == "dl.google.com"
                and original.path.startswith("/android/repository/")
            ):
                target = urlunsplit((
                    "http",
                    "redirector.gvt1.com",
                    "/edgedl" + original.path,
                    original.query,
                    ""
                ))
                print("REWRITE:", self.path, "->", target)

            conn = http.client.HTTPConnection(
                UPSTREAM_HOST, UPSTREAM_PORT, timeout=90
            )

            headers = {
                key: value for key, value in self.headers.items()
                if key.lower() not in (
                    "connection", "proxy-connection",
                    "keep-alive", "transfer-encoding"
                )
            }
            headers["Connection"] = "close"

            body = None
            if self.command in ("POST", "PUT"):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else None

            conn.request(self.command, target, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()

            self.send_response(response.status, response.reason)

            for key, value in response.getheaders():
                if key.lower() not in (
                    "connection", "transfer-encoding",
                    "keep-alive", "content-length"
                ):
                    self.send_header(key, value)

            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()

            if self.command != "HEAD":
                self.wfile.write(data)

            conn.close()

        except Exception as e:
            print("HTTP error:", e)
            self.send_error(502, str(e))

    def log_message(self, fmt, *args):
        print(fmt % args)

server = ThreadingHTTPServer(("127.0.0.1", LOCAL_PORT), ProxyHandler)
print(f"Local proxy listening on 127.0.0.1:{LOCAL_PORT}")
print(f"Upstream proxy: {UPSTREAM_HOST}:{UPSTREAM_PORT}")
server.serve_forever()