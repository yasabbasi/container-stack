"""Tunnel to the package index hosts on port 443 and refuse everything else."""

import contextlib
import ipaddress
import os
import select
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterable

HEAD_SECONDS = 10.0
HEAD_BYTES = 8192
IDLE_SECONDS = 120.0
MAX_CONNECTIONS = 32
DEFAULT_HOSTS = "pypi.org,files.pythonhosted.org"
REASONS = {
    400: "Bad Request",
    403: "Forbidden",
    405: "Method Not Allowed",
    408: "Request Timeout",
    431: "Request Header Fields Too Large",
    502: "Bad Gateway",
}

Connect = Callable[[tuple[str, int]], socket.socket]


def _status(code: int) -> str:
    return f"HTTP/1.1 {code} {REASONS[code]}"


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def target(head: bytes, hosts: Iterable[str]) -> str:
    """The host to tunnel to, or the status line to refuse the request with."""
    try:
        line = head.split(b"\r\n", 1)[0].decode("ascii")
    except UnicodeDecodeError:
        return _status(400)
    parts = line.split(" ")
    if len(parts) != 3 or not all(parts) or not line.isprintable():
        return _status(400)
    method, authority, version = parts
    if not version.startswith("HTTP/1."):
        return _status(400)
    if method != "CONNECT":
        return _status(405)
    host, _, port = authority.rpartition(":")
    if not host or not port.isdigit():
        return _status(400)
    allowed = {name.lower() for name in hosts}
    refused = "@" in host or host.endswith(".") or _is_ip(host)
    if port != "443" or host.lower() not in allowed or refused:
        return _status(403)
    return host.lower()


def _asked(head: bytes) -> str:
    parts = head.split(b"\r\n", 1)[0].split(b" ")
    authority = parts[1].decode("latin-1") if len(parts) > 1 else ""
    return "".join(c for c in authority.rpartition(":")[0] if c.isprintable()) or "-"


def _log(asked: str, result: str) -> None:
    print(f"{asked} {result}", file=sys.stderr, flush=True)


def _refuse(client: socket.socket, asked: str, status: str) -> None:
    _log(asked, status.split(" ")[1])
    with contextlib.suppress(OSError):
        client.sendall(f"{status}\r\n\r\n".encode())


def _read_head(client: socket.socket) -> tuple[bytes, bytes] | int:
    deadline = time.monotonic() + HEAD_SECONDS
    data = b""
    while b"\r\n\r\n" not in data:
        if len(data) > HEAD_BYTES:
            return 431
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 408
        client.settimeout(remaining)
        try:
            chunk = client.recv(4096)
        except TimeoutError:
            return 408
        if not chunk:
            return 400
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    if len(head) + 4 > HEAD_BYTES:
        return 431
    return head + b"\r\n\r\n", rest


def _pipe(a: socket.socket, b: socket.socket) -> None:
    peers = {a: b, b: a}
    for sock in peers:
        sock.settimeout(IDLE_SECONDS)
    with contextlib.suppress(OSError):
        while True:
            ready, _, _ = select.select(list(peers), [], [], IDLE_SECONDS)
            if not ready:
                return
            for sock in ready:
                data = sock.recv(65536)
                if not data:
                    return
                peers[sock].sendall(data)


def serve(client: socket.socket, hosts: Iterable[str], connect: Connect) -> None:
    """Answer one client: refuse it, or tunnel it to an allowed host until either side stops."""
    with client:
        read = _read_head(client)
        if isinstance(read, int):
            _refuse(client, "-", _status(read))
            return
        head, rest = read
        asked = _asked(head)
        host = target(head, hosts)
        if host.startswith("HTTP/"):
            _refuse(client, asked, host)
            return
        try:
            upstream = connect((host, 443))
        except OSError:
            _refuse(client, asked, _status(502))
            return
        _log(asked, "allowed")
        with upstream, contextlib.suppress(OSError):
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                upstream.sendall(rest)
            _pipe(client, upstream)


def _connect(address: tuple[str, int]) -> socket.socket:
    return socket.create_connection(address, timeout=HEAD_SECONDS)


def main(argv: list[str]) -> int:
    """Listen for tunnel requests to the hosts in INDEX_HOSTS."""
    if argv:
        print("usage: container-stack index-proxy", file=sys.stderr)
        return 2
    port = int(os.environ.get("INDEX_PROXY_PORT", "3128"))
    names = os.environ.get("INDEX_HOSTS", DEFAULT_HOSTS).split(",")
    hosts = [name.strip().lower() for name in names if name.strip()]
    if not hosts:
        print("index-proxy: INDEX_HOSTS names no host", file=sys.stderr)
        return 2
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def handle(client: socket.socket) -> None:
        try:
            serve(client, hosts, _connect)
        finally:
            slots.release()

    with socket.create_server(("", port)) as server:
        while True:
            slots.acquire()
            client, _ = server.accept()
            threading.Thread(target=handle, args=(client,), daemon=True).start()
