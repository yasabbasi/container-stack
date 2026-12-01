import socket
import threading
from collections.abc import Iterator

import pytest

from container_stack import index_proxy

HOSTS = ["pypi.org", "files.pythonhosted.org"]


def head(line: str) -> bytes:
    return f"{line}\r\nHost: x\r\n\r\n".encode()


def test_an_allowed_host_is_returned() -> None:
    assert index_proxy.target(head("CONNECT pypi.org:443 HTTP/1.1"), HOSTS) == "pypi.org"


def test_hosts_are_compared_without_case() -> None:
    assert index_proxy.target(head("CONNECT PyPI.org:443 HTTP/1.1"), HOSTS) == "pypi.org"


@pytest.mark.parametrize("method", ["GET", "POST", "connect"])
def test_a_method_other_than_connect_is_refused(method: str) -> None:
    status = index_proxy.target(head(f"{method} pypi.org:443 HTTP/1.1"), HOSTS)
    assert status.startswith("HTTP/1.1 405 ")


@pytest.mark.parametrize(
    "authority",
    [
        "pypi.org:80",
        "pypi.org:0443",
        "example.com:443",
        "pypi.org.:443",
        "evil.pypi.org:443",
        "user@pypi.org:443",
        "151.101.0.223:443",
        "[::1]:443",
    ],
)
def test_a_port_or_host_outside_the_list_is_refused(authority: str) -> None:
    status = index_proxy.target(head(f"CONNECT {authority} HTTP/1.1"), HOSTS)
    assert status.startswith("HTTP/1.1 403 ")


def test_an_ip_address_is_refused_even_when_listed() -> None:
    status = index_proxy.target(head("CONNECT 10.0.0.1:443 HTTP/1.1"), ["10.0.0.1"])
    assert status.startswith("HTTP/1.1 403 ")


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"CONNECT\r\n\r\n",
        b"CONNECT pypi.org HTTP/1.1\r\n\r\n",
        b"CONNECT pypi.org:https HTTP/1.1\r\n\r\n",
        b"CONNECT :443 HTTP/1.1\r\n\r\n",
        b"CONNECT pypi.org:443 SPDY/3\r\n\r\n",
        b"CONNECT  pypi.org:443 HTTP/1.1\r\n\r\n",
        b"CONNECT pypi\x00.org:443 HTTP/1.1\r\n\r\n",
        b"CONNECT p\xffpi.org:443 HTTP/1.1\r\n\r\n",
    ],
)
def test_a_head_that_cannot_be_parsed_is_refused(raw: bytes) -> None:
    assert index_proxy.target(raw, HOSTS).startswith("HTTP/1.1 400 ")


class Upstream:
    def __init__(self) -> None:
        self.asked: list[tuple[str, int]] = []
        self.far: socket.socket | None = None

    def connect(self, address: tuple[str, int]) -> socket.socket:
        self.asked.append(address)
        near, self.far = socket.socketpair()
        return near


def failing_connect(address: tuple[str, int]) -> socket.socket:
    raise OSError("unreachable")


@pytest.fixture
def pair() -> Iterator[tuple[socket.socket, socket.socket]]:
    ours, theirs = socket.socketpair()
    ours.settimeout(5)
    yield ours, theirs
    ours.close()


def run(theirs: socket.socket, connect: object) -> threading.Thread:
    thread = threading.Thread(target=index_proxy.serve, args=(theirs, HOSTS, connect))
    thread.start()
    return thread


def read_all(sock: socket.socket) -> bytes:
    data = b""
    while chunk := sock.recv(4096):
        data += chunk
    return data


def test_an_allowed_tunnel_carries_bytes_both_ways(
    pair: tuple[socket.socket, socket.socket], capsys: pytest.CaptureFixture[str]
) -> None:
    ours, theirs = pair
    upstream = Upstream()
    thread = run(theirs, upstream.connect)
    ours.sendall(head("CONNECT pypi.org:443 HTTP/1.1") + b"early")
    assert ours.recv(4096) == b"HTTP/1.1 200 Connection Established\r\n\r\n"
    assert upstream.far is not None
    upstream.far.settimeout(5)
    assert upstream.far.recv(4096) == b"early"
    ours.sendall(b"ping")
    assert upstream.far.recv(4096) == b"ping"
    upstream.far.sendall(b"pong")
    assert ours.recv(4096) == b"pong"
    upstream.far.close()
    assert ours.recv(4096) == b""
    thread.join(5)
    assert not thread.is_alive()
    assert upstream.asked == [("pypi.org", 443)]
    assert capsys.readouterr().err == "pypi.org allowed\n"


@pytest.mark.parametrize(
    ("line", "code"),
    [
        ("GET pypi.org:443 HTTP/1.1", "405"),
        ("CONNECT pypi.org:22 HTTP/1.1", "403"),
        ("CONNECT example.com:443 HTTP/1.1", "403"),
        ("CONNECT pypi.org HTTP/1.1", "400"),
    ],
)
def test_a_refused_request_gets_the_status_and_is_closed(
    pair: tuple[socket.socket, socket.socket],
    capsys: pytest.CaptureFixture[str],
    line: str,
    code: str,
) -> None:
    ours, theirs = pair
    upstream = Upstream()
    thread = run(theirs, upstream.connect)
    ours.sendall(head(line))
    assert read_all(ours).startswith(f"HTTP/1.1 {code} ".encode())
    thread.join(5)
    assert upstream.asked == []
    assert capsys.readouterr().err.endswith(f" {code}\n")


def test_an_oversized_head_is_refused(
    pair: tuple[socket.socket, socket.socket], capsys: pytest.CaptureFixture[str]
) -> None:
    ours, theirs = pair
    thread = run(theirs, failing_connect)
    ours.sendall(b"CONNECT pypi.org:443 HTTP/1.1\r\nX: " + b"a" * 9000)
    assert read_all(ours).startswith(b"HTTP/1.1 431 ")
    thread.join(5)
    assert capsys.readouterr().err == "- 431\n"


def test_a_slow_head_times_out(
    pair: tuple[socket.socket, socket.socket],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(index_proxy, "HEAD_SECONDS", 0.05)
    ours, theirs = pair
    thread = run(theirs, failing_connect)
    ours.sendall(b"CONNECT pypi.org:443")
    assert read_all(ours).startswith(b"HTTP/1.1 408 ")
    thread.join(5)
    assert capsys.readouterr().err == "- 408\n"


def test_a_failed_connect_gives_502(
    pair: tuple[socket.socket, socket.socket], capsys: pytest.CaptureFixture[str]
) -> None:
    ours, theirs = pair
    thread = run(theirs, failing_connect)
    ours.sendall(head("CONNECT pypi.org:443 HTTP/1.1"))
    assert read_all(ours).startswith(b"HTTP/1.1 502 ")
    thread.join(5)
    assert capsys.readouterr().err == "pypi.org 502\n"


def test_the_log_drops_control_characters(
    pair: tuple[socket.socket, socket.socket], capsys: pytest.CaptureFixture[str]
) -> None:
    ours, theirs = pair
    thread = run(theirs, failing_connect)
    ours.sendall(b"CONNECT evil\x1b[2J\n.com:443 HTTP/1.1\r\nSecret: s3\r\n\r\n")
    assert read_all(ours).startswith(b"HTTP/1.1 400 ")
    thread.join(5)
    assert capsys.readouterr().err == "evil[2J.com 400\n"


def test_an_empty_host_list_is_an_error_at_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("INDEX_HOSTS", " , ")
    assert index_proxy.main([]) == 2
    assert "INDEX_HOSTS" in capsys.readouterr().err
