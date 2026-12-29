"""In-process test servers: an HTTPS origin and an HTTP CONNECT proxy with optional basic auth.

They run in threads so both async httpx tests and the bash cert script can use them.
Docker isn't needed, which keeps these tests runnable anywhere.
"""

from __future__ import annotations

import base64
import select
import socket
import socketserver
import ssl
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class _ThreadingServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


@contextmanager
def https_origin(cert_chain: Path, key: Path, body: bytes = b"hello from origin") -> Iterator[int]:
    """A tiny HTTPS server on 127.0.0.1 that answers every request with 200 + ``body``."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert_chain), str(key))

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            try:
                conn = ctx.wrap_socket(self.request, server_side=True)
            except (ssl.SSLError, OSError):
                return  # e.g. openssl s_client hanging up after the handshake
            try:
                conn.settimeout(5)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    data += chunk
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
            except OSError:
                pass
            finally:
                conn.close()

    srv = _ThreadingServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


class ConnectProxy:
    """HTTP CONNECT proxy. Records the targets it tunnelled to."""

    def __init__(self, username: str | None = None, password: str | None = None) -> None:
        self.username = username
        self.password = password
        self.tunnels: list[str] = []
        self.rejected: int = 0
        self._srv: _ThreadingServer | None = None

    @property
    def port(self) -> int:
        assert self._srv is not None
        return self._srv.server_address[1]

    def _authorized(self, headers: dict[str, str]) -> bool:
        if self.username is None:
            return True
        value = headers.get("proxy-authorization", "")
        if not value.lower().startswith("basic "):
            return False
        try:
            user, _, pwd = base64.b64decode(value[6:]).decode().partition(":")
        except Exception:
            return False
        return user == self.username and pwd == self.password

    def start(self) -> "ConnectProxy":
        proxy = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                sock: socket.socket = self.request
                sock.settimeout(10)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = sock.recv(4096)
                    if not chunk:
                        return
                    data += chunk
                head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
                lines = head.split("\r\n")
                method, target, _ = lines[0].split(" ", 2)
                headers = {}
                for line in lines[1:]:
                    k, _, v = line.partition(":")
                    headers[k.strip().lower()] = v.strip()
                if method != "CONNECT":
                    sock.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
                    return
                if not proxy._authorized(headers):
                    proxy.rejected += 1
                    sock.sendall(
                        b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                        b'Proxy-Authenticate: Basic realm="test"\r\nContent-Length: 0\r\n\r\n'
                    )
                    return
                host, _, port = target.rpartition(":")
                try:
                    upstream = socket.create_connection((host.strip("[]"), int(port)), timeout=10)
                except OSError:
                    sock.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                    return
                proxy.tunnels.append(target)
                sock.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                socks = [sock, upstream]
                try:
                    while True:
                        r, _, _ = select.select(socks, [], [], 10)
                        if not r:
                            break
                        for s in r:
                            chunk = s.recv(65536)
                            if not chunk:
                                return
                            (upstream if s is sock else sock).sendall(chunk)
                except OSError:
                    pass
                finally:
                    upstream.close()

        self._srv = _ThreadingServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()
