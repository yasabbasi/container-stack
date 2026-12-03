import dataclasses
import json
import os
import signal
import socket
import stat
import subprocess
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest

from container_stack import launcher

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = {"SESSION_IMAGE": "session@sha256:abc"}
WORK = "/srv/work"
TREE = f"{WORK}/task-agent/.worktrees/issue-7"
BASE = """
[peers]
session = "model-proxy"

[[slots]]
session = { network = "net-1", address = "10.0.0.2" }

[kinds.session]
image = "SESSION_IMAGE"
seconds = 60
worktree = true
net = "session"
announce = true
args = ["--network", "{network}", "--ip", "{address}", "--workdir", "{worktree}"]

[kinds.probe]
like = "session"
command = ["probe"]
"""
TWIN = '[[slots]]\nsession = {{ network = "{net}", address = "{ip}" }}\n\n[kinds.session]'
INTERNAL = {"Internal": True, "Containers": {"a1": {"Name": "model-proxy"}}}
PS = ["ps", "--all", "--filter", "label=container-stack.job", "--format", "{{.Names}}"]


class Process:
    """Stands in for a docker process; a held one runs until end() is called."""

    def __init__(
        self, out: bytes = b"", code: int = 0, held: bool = False, err: bytes = b""
    ) -> None:
        out_read, self.out_write = os.pipe()
        err_read, self.err_write = os.pipe()
        self.stdout = os.fdopen(out_read, "rb")
        self.stderr = os.fdopen(err_read, "rb")
        self.returncode: int | None = None
        self.ended = threading.Event()
        os.write(self.out_write, out)
        os.write(self.err_write, err)
        if not held:
            self.end(code)

    def kill(self) -> None:
        self.end(-9)

    def end(self, code: int) -> None:
        if self.returncode is None:
            os.close(self.out_write)
            os.close(self.err_write)
            self.returncode = code
            self.ended.set()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int | None:
        self.ended.wait(5)
        return self.returncode

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        with self.stdout, self.stderr:
            return self.stdout.read(), self.stderr.read()


class Hung(Process):
    """A docker process that never finishes on its own."""

    def __init__(self) -> None:
        super().__init__(held=True)

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        if self.returncode is None:
            raise subprocess.TimeoutExpired("docker", timeout or 0)
        return super().communicate()


class Docker:
    """Records every docker call and answers it without Docker."""

    def __init__(self, network: Any = None, held: bool = True) -> None:
        self.network = [INTERNAL] if network is None else network
        self.held = held
        self.calls: list[list[str]] = []
        self.started = threading.Event()
        self.run = Process()
        self.on_run: Any = None
        self.on_call: Any = None
        self.lives = 0
        self.errors: dict[str, bytes] = {}
        self.hung: set[str] = set()
        self.others: list[str] = []

    def __call__(self, args: list[str]) -> Process:
        self.calls.append(args)
        if self.on_call:
            self.on_call(args)
        if args[0] in self.hung:
            return Hung()
        if args[0] in self.errors:
            return Process(err=self.errors[args[0]], code=1)
        if args[:2] == ["network", "inspect"]:
            return Process(json.dumps(self.network).encode())
        if args == PS:
            self.lives -= 1
            names = [other.format(name=self.name()) for other in self.others]
            names += [self.name()] * (self.lives >= 0)
            return Process("".join(f"{name}\n" for name in names).encode())
        if args[0] == "ps" and args[-1].startswith("label="):
            return Process(b"old1\nold2\n")
        if args == ["rm", "--force", "old1", "old2"]:
            self.run.end(137)
        if args[0] == "run":
            if self.on_run:
                self.on_run(args)
            self.run = Process(b"done\n", held=self.held)
            self.started.set()
            return self.run
        if args[0] == "stop":
            self.run.end(137)
        return Process()

    def name(self) -> str:
        (run,) = [call for call in self.calls if call[0] == "run"]
        return run[run.index("--name") + 1]


def table(text: str, tmp: Path) -> launcher.Table:
    path = tmp / "jobs.toml"
    path.write_text(text)
    return launcher.load(path, SETTINGS)


def repo() -> launcher.Table:
    return launcher.load(ROOT / "jobs.toml", SETTINGS)


def request(kind: str = "session", worktree: Any = TREE, argv: Any = None) -> dict[str, Any]:
    return {"kind": kind, "worktree": worktree, "argv": ["claude", "-p"] if argv is None else argv}


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> Docker:
    fake = Docker()
    monkeypatch.setattr(launcher, "docker", fake)
    monkeypatch.setattr(launcher, "RETRY", 0)
    return fake


class Client:
    """One connection to a launcher over a socket pair, served on its own thread."""

    def __init__(self, served: launcher.Launcher, line: bytes) -> None:
        server, self.sock = socket.socketpair()
        self.thread = threading.Thread(target=served.handle, args=(server,), daemon=True)
        self.thread.start()
        self.sock.sendall(line)
        self.reader = self.sock.makefile("rb")

    def next(self) -> Any:
        return json.loads(self.reader.readline())

    def rest(self) -> list[Any]:
        lines = [json.loads(line) for line in self.reader]
        self.thread.join(5)
        return lines


def send(served: launcher.Launcher, body: Any) -> Client:
    return Client(served, json.dumps(body).encode() + b"\n")


def serving(tmp_path: Path, jobs: launcher.Table | None = None) -> launcher.Launcher:
    return launcher.Launcher(jobs or repo(), WORK, tmp_path)


def test_the_repo_table_loads_and_probe_is_filled_from_session() -> None:
    jobs = repo()
    assert set(jobs.kinds) == {"session", "probe", "prepare"}
    assert jobs.peers == {"session": "model-proxy", "index": "index-proxy"}
    assert len(jobs.slots) == 2
    session, probe = jobs.kinds["session"], jobs.kinds["probe"]
    assert probe.args == session.args and probe.net == "session" and probe.announce
    assert probe.image == "session@sha256:abc" and probe.seconds == 300
    assert probe.command == ["container-stack", "probe"] and session.command is None


@pytest.mark.parametrize(
    ("old", "new", "words"),
    [
        ("worktree = true", 'worktree = true\ncolour = "red"', ["session", "colour"]),
        ('net = "session"\n', "", ["session", "net"]),
        ('image = "SESSION_IMAGE"', 'image = "OTHER_IMAGE"', ["session", "OTHER_IMAGE"]),
        ('net = "session"', 'net = "index"', ["session", "net"]),
        ("seconds = 60", "seconds = 0", ["session", "seconds"]),
        ('command = ["probe"]', 'command = ["probe"]\nseconds = -1', ["probe", "seconds"]),
        ('"{worktree}"]', '"{home}"]', ["session", "args"]),
        (
            '{ network = "net-1", address = "10.0.0.2" }',
            '{ network = "net-1" }',
            ["slot", "session"],
        ),
        ('"--network", "{network}", ', "", ["session", "args", "--network"]),
        ('"--network", "{network}"', '"--network", "x", "--label", "{network}"', ["args"]),
        ('address = "10.0.0.2" }', 'address = "10.0.0.2", mac = "x" }', ["slot 1", "mac"]),
        ("[kinds.session]", f"{TWIN.format(net='net-1', ip='10.0.0.3')}", ["slot 2", "net-1"]),
        ("[kinds.session]", f"{TWIN.format(net='net-2', ip='10.0.0.2')}", ["slot 2", "10.0.0.2"]),
    ],
)
def test_a_bad_table_is_refused_naming_the_kind_and_the_key(
    old: str, new: str, words: list[str], tmp_path: Path
) -> None:
    assert old in BASE
    with pytest.raises(launcher.JobsError) as error:
        table(BASE.replace(old, new), tmp_path)
    assert all(word in str(error.value) for word in words), error.value


def test_a_good_request_becomes_a_job() -> None:
    job = launcher.accept(request(), repo(), WORK)
    assert isinstance(job, launcher.Job)
    assert (job.kind.name, job.worktree, job.argv) == ("session", TREE, ["claude", "-p"])


@pytest.mark.parametrize(
    "body",
    [
        [],
        "session",
        {"kind": "session", "worktree": TREE},
        {**request(), "image": "evil"},
    ],
)
def test_a_request_of_the_wrong_shape_is_refused(body: Any) -> None:
    assert isinstance(launcher.accept(body, repo(), WORK), str)


@pytest.mark.parametrize("kind", ["pipeline", ["session"], None])
def test_an_unknown_kind_is_refused(kind: Any) -> None:
    assert "kind" in str(launcher.accept(request(kind=kind), repo(), WORK))


@pytest.mark.parametrize(
    "worktree",
    [
        f"{WORK}/a/.worktrees/b,readonly",
        f"{WORK}/../x/.worktrees/b",
        f"{TREE}/",
        f"{WORK}/A/.worktrees/b",
        f"{WORK}/-a/.worktrees/b",
        f"{WORK}/a/b/.worktrees/c",
        "/elsewhere/a/.worktrees/b",
        f"{TREE}\n",
        7,
        None,
    ],
)
def test_a_worktree_outside_the_pattern_is_refused(worktree: Any) -> None:
    assert "worktree" in str(launcher.accept(request(worktree=worktree), repo(), WORK))


def test_a_kind_with_a_command_takes_none_or_its_own() -> None:
    jobs, own = repo(), ["uv", "sync", "--locked", "--quiet"]
    for argv in ([], own):
        job = launcher.accept(request("prepare", argv=argv), jobs, WORK)
        assert isinstance(job, launcher.Job) and job.argv == own
    assert isinstance(launcher.accept(request("prepare", argv=["sh"]), jobs, WORK), str)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        "claude",
        [1],
        ["claude", "a\0b"],
        ["/bin/sh"],
        ["$(x)"],
        ["a b"],
        ["claude", "\ud800"],
        ["claude", "x" * 131_072],
        ["claude", "é" * 65_536],
    ],
)
def test_a_bad_command_line_is_refused(argv: Any) -> None:
    assert isinstance(launcher.accept(request(argv=argv), repo(), WORK), str)


def test_the_command_fills_the_placeholders_and_puts_the_request_after_the_image() -> None:
    jobs = repo()
    job = launcher.accept(request(argv=["--privileged", "-v", "/:/host"]), jobs, WORK)
    assert isinstance(job, launcher.Job)
    line = launcher.command(job, jobs.slots[1], "job-1")
    image = line.index("session@sha256:abc")
    assert line[:7] == [
        "docker", "run", "--rm", "--name", "job-1", "--label", "container-stack.job=session"
    ]  # fmt: skip
    assert line[image + 1 :] == ["--privileged", "-v", "/:/host"]
    assert "--network" in line and line[line.index("--network") + 1] == "stack-session-2"
    assert line[line.index("--ip") + 1] == "10.89.2.11"
    assert line[line.index("--workdir") + 1] == TREE
    filled = [
        arg.replace("{network}", "stack-session-2")
        .replace("{address}", "10.89.2.11")
        .replace("{worktree}", TREE)
        for arg in jobs.kinds["session"].args
    ]
    assert line[7:image] == filled


def test_output_is_passed_on_as_it_arrives_and_ends_with_the_exit(
    docker: Docker, tmp_path: Path
) -> None:
    served = serving(tmp_path)
    client = send(served, request())
    assert docker.started.wait(5)
    assert client.next() == {"stream": "stdout", "data": "done\n"}
    os.write(docker.run.err_write, b"warn")
    assert client.next() == {"stream": "stderr", "data": "warn"}
    docker.run.end(3)
    assert client.rest() == [{"exit": 3}]
    assert sorted(served.free) == [0, 1]


def test_a_request_while_every_slot_is_taken_is_refused(docker: Docker, tmp_path: Path) -> None:
    served = serving(tmp_path)
    served.free.clear()
    assert send(served, request()).rest() == [{"refused": "every slot is taken"}]
    assert docker.calls == []


@pytest.mark.parametrize(
    "network",
    [
        [{**INTERNAL, "Internal": False}],
        [{"Internal": True, "Containers": {}}],
        [{"Internal": True, "Containers": {"a": {"Name": "model-proxy"}, "b": {"Name": "x"}}}],
        [{"Internal": True, "Containers": {"a": {"Name": "index-proxy"}}}],
        [{"Internal": True, "Containers": {"a": {"Name": "x-model-proxy"}}}],
        [{"Internal": "true", "Containers": {"a": {"Name": "model-proxy"}}}],
        [INTERNAL, INTERNAL],
        [{"Internal": True, "Containers": {"a": {"Id": "a"}}}],
        [],
        "nonsense",
    ],
)
def test_a_network_that_is_not_internal_and_held_by_its_peer_alone_is_refused(
    network: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = Docker(network=network)
    monkeypatch.setattr(launcher, "docker", fake)
    served = serving(tmp_path)
    (reply,) = send(served, request()).rest()
    assert "stack-session-" in reply["refused"]
    assert [call[0] for call in fake.calls] == ["network"]
    assert sorted(served.free) == [0, 1]


def test_a_failed_network_inspect_is_refused_with_dockers_message(
    docker: Docker, tmp_path: Path
) -> None:
    docker.errors["network"] = b"Error: network stack-session-1 not found"
    (reply,) = send(serving(tmp_path), request()).rest()
    assert "network stack-session-1 not found" in reply["refused"]
    assert "internal" not in reply["refused"]


def test_a_docker_call_past_its_time_limit_is_a_failure(docker: Docker, tmp_path: Path) -> None:
    docker.hung.add("network")
    (reply,) = send(serving(tmp_path), request()).rest()
    assert "time" in reply["refused"] and "internal" not in reply["refused"]


@pytest.mark.parametrize("trouble", ["start", "sessions"])
def test_any_error_while_serving_becomes_a_refusal(
    trouble: str, docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(args: list[str]) -> None:
        raise FileNotFoundError("docker not found")

    served = serving(tmp_path)
    if trouble == "start":
        docker.on_run = fail
    else:
        served.sessions = tmp_path / "missing"
    (reply,) = send(served, request()).rest()
    assert "refused" in reply
    assert sorted(served.free) == [0, 1]


def test_json_nested_too_deep_is_refused(docker: Docker, tmp_path: Path) -> None:
    (reply,) = Client(serving(tmp_path), b"[" * 1_000_000 + b"\n").rest()
    assert "refused" in reply


def test_the_network_checked_is_the_one_for_the_kind(docker: Docker, tmp_path: Path) -> None:
    docker.held = False
    docker.network = [{"Internal": True, "Containers": {"a": {"Name": "index-proxy"}}}]
    replies = send(serving(tmp_path), request("prepare", argv=[])).rest()
    assert replies[-1] == {"exit": 0}
    assert docker.calls[0] == ["network", "inspect", "stack-index-1"]


def test_an_announced_job_is_named_in_place_before_it_starts_and_removed_after(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    renamed: list[tuple[str, str, int]] = []
    replace = os.replace

    def record(source: Any, target: Any) -> None:
        renamed.append((str(source), str(target), len(docker.calls)))
        replace(source, target)

    monkeypatch.setattr(os, "replace", record)
    seen: list[str] = []
    docker.on_run = lambda args: seen.append((tmp_path / "10.89.1.11").read_text())
    client = send(serving(tmp_path), request())
    assert docker.started.wait(5)
    (source, target, calls) = renamed[0]
    assert source != target and target == str(tmp_path / "10.89.1.11") and calls == 1
    assert seen == [docker.name()]
    docker.run.end(0)
    client.rest()
    assert list(tmp_path.iterdir()) == []


def test_a_job_that_is_not_announced_writes_no_file(docker: Docker, tmp_path: Path) -> None:
    docker.held = False
    docker.network = [{"Internal": True, "Containers": {"a": {"Name": "index-proxy"}}}]
    docker.on_run = lambda args: seen.append(list(tmp_path.iterdir()))
    seen: list[list[Path]] = []
    send(serving(tmp_path), request("prepare", argv=[])).rest()
    assert seen == [[]]


def test_closing_the_connection_stops_and_removes_the_container(
    docker: Docker, tmp_path: Path
) -> None:
    served = serving(tmp_path)
    client = send(served, request())
    assert docker.started.wait(5)
    client.reader.close()
    client.sock.close()
    client.thread.join(5)
    name = docker.name()
    assert docker.calls[-3:] == [["stop", "-t", "10", name], ["rm", "--force", name], PS]
    assert docker.run.returncode == -9
    assert sorted(served.free) == [0, 1]
    assert list(tmp_path.iterdir()) == []


def test_a_client_gone_before_the_container_exists_still_ends_the_job(
    docker: Docker, tmp_path: Path
) -> None:
    docker.errors["stop"] = b"Error: No such container"
    served = serving(tmp_path)
    client = send(served, request())
    client.sock.shutdown(socket.SHUT_WR)
    assert docker.started.wait(5)
    assert not any("exit" in line for line in client.rest())
    name = docker.name()
    assert docker.calls[-3:] == [["stop", "-t", "10", name], ["rm", "--force", name], PS]
    assert docker.run.returncode == -9
    assert sorted(served.free) == [0, 1] and list(tmp_path.iterdir()) == []


def test_a_container_that_outlives_docker_run_is_removed_before_the_exit(
    docker: Docker, tmp_path: Path
) -> None:
    docker.held, docker.lives = False, 2
    seen: list[list[Path]] = []
    docker.on_call = lambda args: seen.append(list(tmp_path.iterdir()))
    served = serving(tmp_path)
    replies = send(served, request()).rest()
    name = docker.name()
    stop, rm = ["stop", "-t", "10", name], ["rm", "--force", name]
    assert docker.calls[2:] == [rm, PS, stop, rm, PS, stop, rm, PS]
    assert all(seen[2:]) and replies[-1] == {"exit": 0}
    assert sorted(served.free) == [0, 1] and list(tmp_path.iterdir()) == []


def test_a_failed_stop_or_rm_is_reported_once_and_retried_a_second_later(
    docker: Docker,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(launcher, "RETRY", 1.0)
    monkeypatch.setattr(
        launcher, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=slept.append)
    )
    docker.held, docker.lives = False, 1
    docker.errors["rm"] = b"Error: removal already in progress"
    send(serving(tmp_path), request()).rest()
    assert [call[0] for call in docker.calls[2:]] == ["rm", "ps", "stop", "rm", "ps"]
    assert capsys.readouterr().err.count("removal already in progress") == 1
    assert slept == [1.0]


def test_only_a_container_listed_by_its_exact_name_is_still_there(
    docker: Docker, tmp_path: Path
) -> None:
    docker.held, docker.others = False, ["{name}0", "old-{name}", "{name} "]
    replies = send(serving(tmp_path), request()).rest()
    assert docker.calls[2:] == [["rm", "--force", docker.name()], PS]
    assert replies[-1] == {"exit": 0}


def test_the_slot_and_announcement_are_freed_before_the_exit_is_sent(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, seen = serving(tmp_path), []
    send_line = launcher.Reply.send

    def record(self: launcher.Reply, message: dict[str, Any]) -> None:
        if "exit" in message:
            seen.append((sorted(served.free), list(tmp_path.iterdir())))
        send_line(self, message)

    monkeypatch.setattr(launcher.Reply, "send", record)
    docker.held = False
    assert send(served, request()).rest()[-1] == {"exit": 0}
    assert seen == [([0, 1], [])]


class Unstartable(threading.Thread):
    """A thread the system has no room to start."""

    def start(self) -> None:
        raise RuntimeError("can't start new thread")


def test_a_pump_that_fails_to_start_still_stops_and_removes_the_container(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker.on_run = lambda args: monkeypatch.setattr(threading, "Thread", Unstartable)
    served = serving(tmp_path)
    (reply,) = send(served, request()).rest()
    name = docker.name()
    assert "refused" in reply
    assert docker.calls[-3:] == [["stop", "-t", "10", name], ["rm", "--force", name], PS]
    assert docker.run.returncode == -9
    assert sorted(served.free) == [0, 1] and list(tmp_path.iterdir()) == []


def test_a_job_past_its_time_is_stopped_and_reports_124(docker: Docker, tmp_path: Path) -> None:
    jobs = repo()
    quick = dataclasses.replace(jobs.kinds["session"], seconds=0.05)
    served = serving(tmp_path, dataclasses.replace(jobs, kinds={"session": quick}))
    replies = send(served, request()).rest()
    name = docker.name()
    assert replies[-1] == {"exit": 124}
    assert docker.calls[-3:] == [["stop", "-t", "10", name], ["rm", "--force", name], PS]


class Stalled:
    """A server end of a connection whose every send times out."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock

    def __getattr__(self, name: str) -> Any:
        return getattr(self.sock, name)

    def __enter__(self) -> Stalled:
        return self

    def __exit__(self, *exc: object) -> None:
        self.sock.close()

    def sendall(self, data: bytes) -> None:
        raise TimeoutError("timed out")


def test_a_stalled_send_counts_as_a_disconnect(docker: Docker, tmp_path: Path) -> None:
    served = serving(tmp_path)
    server, client = socket.socketpair()
    client.sendall(json.dumps(request()).encode() + b"\n")
    served.handle(Stalled(server))  # type: ignore[arg-type]
    assert docker.calls[-3][:3] == ["stop", "-t", "10"]
    assert sorted(served.free) == [0, 1]
    client.close()


def test_sends_have_a_time_limit(docker: Docker, tmp_path: Path) -> None:
    docker.held = False
    timeouts: list[float | None] = []
    server, client = socket.socketpair()
    docker.on_run = lambda args: timeouts.append(server.gettimeout())
    client.sendall(json.dumps(request()).encode() + b"\n")
    serving(tmp_path).handle(server)
    assert timeouts == [launcher.SEND_SECONDS]
    client.close()


def test_a_request_that_takes_too_long_to_arrive_is_refused(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launcher, "READ_SECONDS", 0.05)
    (reply,) = Client(serving(tmp_path), b'{"kind": ').rest()
    assert "refused" in reply and docker.calls == []


def test_a_request_line_over_the_limit_is_refused(docker: Docker, tmp_path: Path) -> None:
    client = Client(serving(tmp_path), b"x" * 4_000_001)
    (reply,) = client.rest()
    assert "4000000" in reply["refused"]
    assert docker.calls == []


def test_a_request_that_is_not_json_is_refused(docker: Docker, tmp_path: Path) -> None:
    assert "refused" in Client(serving(tmp_path), b"{nope\n").rest()[0]


def test_start_clears_old_jobs_and_listens_with_mode_0660(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "10.89.1.11").write_text("old")
    path = tmp_path / "launcher.sock"
    path.write_text("stale")
    monkeypatch.setattr(launcher, "socket", types.SimpleNamespace(socket=Listener, AF_UNIX=1))
    listener: Any = launcher.Launcher(repo(), WORK, sessions).start(str(path))
    assert docker.calls == [
        ["ps", "--all", "--quiet", "--filter", "label=container-stack.job"],
        ["rm", "--force", "old1", "old2"],
    ]
    assert list(sessions.iterdir()) == []
    assert listener.family == 1 and listener.bound == [str(path)] and listener.listening
    assert listener.umask == 0o117
    assert path.read_text() == "" and stat.S_IMODE(path.stat().st_mode) == 0o660


@pytest.mark.parametrize("failing", ["ps", "rm"])
def test_start_fails_when_docker_cannot_clean_up(
    failing: str, docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker.errors[failing] = b"Cannot connect to the Docker daemon"
    monkeypatch.setattr(launcher, "socket", types.SimpleNamespace(socket=Listener, AF_UNIX=1))
    with pytest.raises(launcher.DockerError, match="Cannot connect"):
        launcher.Launcher(repo(), WORK, tmp_path).start(str(tmp_path / "launcher.sock"))
    assert not (tmp_path / "launcher.sock").exists()


def test_sigterm_removes_jobs_then_announcements_then_exits(docker: Docker, tmp_path: Path) -> None:
    (tmp_path / "10.89.1.11").write_text("job")
    seen: list[list[Path]] = []
    docker.on_call = lambda args: seen.append(list(tmp_path.iterdir()))
    with pytest.raises(SystemExit):
        serving(tmp_path).terminate(signal.SIGTERM, None)
    assert docker.calls == [
        ["ps", "--all", "--quiet", "--filter", "label=container-stack.job"],
        ["rm", "--force", "old1", "old2"],
    ]
    assert all(seen) and list(tmp_path.iterdir()) == []


def test_sigterm_ends_running_jobs_without_an_exit_and_waits_for_their_slots(
    docker: Docker, tmp_path: Path
) -> None:
    served = serving(tmp_path)
    client = send(served, request())
    assert docker.started.wait(5)
    with pytest.raises(SystemExit):
        served.terminate(signal.SIGTERM, None)
    assert sorted(served.free) == [0, 1]
    assert not any("exit" in line for line in client.rest())


def test_a_request_during_sigterm_is_refused(docker: Docker, tmp_path: Path) -> None:
    served = serving(tmp_path)
    served.stopping.set()
    (reply,) = send(served, request()).rest()
    assert "stopping" in reply["refused"] and docker.calls == []


def test_a_sigterm_while_a_job_is_prepared_keeps_it_from_starting(
    docker: Docker, tmp_path: Path
) -> None:
    served = serving(tmp_path)
    docker.on_call = lambda args: served.stopping.set()
    assert send(served, request()).rest() == [{"refused": "the launcher is stopping"}]
    assert [call[0] for call in docker.calls] == ["network"]
    assert sorted(served.free) == [0, 1] and list(tmp_path.iterdir()) == []


class Listener:
    """Stands in for a Unix socket: bind makes a file, accept hands out queued connections."""

    def __init__(self, family: int, waiting: list[socket.socket] | None = None) -> None:
        self.family, self.waiting = family, waiting or []
        self.bound: list[str] = []
        self.listening = False
        self.accepts = 0
        self.umask = -1

    def bind(self, path: str) -> None:
        self.bound.append(path)
        self.umask = os.umask(0o022)
        os.umask(self.umask)
        Path(path).touch(mode=0o777)

    def listen(self) -> None:
        self.listening = True

    def accept(self) -> tuple[socket.socket, str]:
        self.accepts += 1
        if not self.waiting:
            raise OSError("no more connections")
        return self.waiting.pop(0), ""


def test_at_most_16_connections_are_open(docker: Docker, tmp_path: Path) -> None:
    served = serving(tmp_path)
    for _ in range(16):
        assert served.open.acquire(blocking=False)
    assert not served.open.acquire(blocking=False)
    listener = Listener(1)
    errors: list[OSError] = []

    def serve() -> None:
        try:
            served.serve(listener)  # type: ignore[arg-type]
        except OSError as error:
            errors.append(error)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    time.sleep(0.05)
    assert listener.accepts == 0
    served.open.release()
    thread.join(5)
    assert listener.accepts == 1


def test_a_finished_connection_frees_its_place(docker: Docker, tmp_path: Path) -> None:
    served, (client, server) = serving(tmp_path), socket.socketpair()
    with pytest.raises(OSError, match="no more connections"):
        served.serve(Listener(1, [server]))  # type: ignore[arg-type]
    client.sendall(b"[]\n")
    assert "refused" in json.loads(client.makefile("rb").readline())
    for _ in range(16):
        assert served.open.acquire(timeout=1)
    client.close()


def test_each_connection_is_served_on_its_own_thread(docker: Docker, tmp_path: Path) -> None:
    (idle, idle_server), (busy, busy_server) = socket.socketpair(), socket.socketpair()
    with pytest.raises(OSError, match="no more connections"):
        serving(tmp_path).serve(Listener(1, [idle_server, busy_server]))  # type: ignore[arg-type]
    busy.sendall(b"[]\n")
    assert "refused" in json.loads(busy.makefile("rb").readline())
    idle.close()
    busy.close()


def test_main_names_the_missing_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("WORK_ROOT", "SESSIONS_DIR", "LAUNCHER_SOCKET", "JOBS_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SESSIONS_DIR", "/srv/sessions")
    assert launcher.main([]) == 2
    err = capsys.readouterr().err
    assert "WORK_ROOT" in err and "LAUNCHER_SOCKET" in err and "SESSIONS_DIR" not in err


def test_main_reads_jobs_toml_by_default_and_names_a_missing_image_setting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("WORK_ROOT", "SESSIONS_DIR", "LAUNCHER_SOCKET"):
        monkeypatch.setenv(name, "/srv/x")
    monkeypatch.delenv("JOBS_FILE", raising=False)
    monkeypatch.delenv("SESSION_IMAGE", raising=False)
    monkeypatch.chdir(ROOT)
    assert launcher.main([]) == 2
    assert "SESSION_IMAGE" in capsys.readouterr().err


def ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name, value in {**SETTINGS, "WORK_ROOT": WORK, "SESSIONS_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LAUNCHER_SOCKET", str(tmp_path / "launcher.sock"))
    monkeypatch.setenv("JOBS_FILE", str(ROOT / "jobs.toml"))


def test_main_fails_when_docker_cannot_be_reached(
    docker: Docker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ready(monkeypatch, tmp_path)
    docker.errors["ps"] = b"Cannot connect to the Docker daemon"
    assert launcher.main([]) == 1
    assert "Cannot connect" in capsys.readouterr().err


def test_main_stops_on_sigterm(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(monkeypatch, tmp_path)
    handlers: list[Any] = []
    monkeypatch.setattr(launcher.Launcher, "start", lambda self, path: None)
    monkeypatch.setattr(launcher.Launcher, "serve", lambda self, listener: None)
    monkeypatch.setattr(signal, "signal", lambda number, handler: handlers.append(handler))
    assert launcher.main([]) == 0
    (handler,) = handlers
    assert handler.__func__ is launcher.Launcher.terminate
