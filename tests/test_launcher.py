import dataclasses
import json
import os
import socket
import stat
import threading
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
INTERNAL = {"Internal": True, "Containers": {"a1": {"Name": "model-proxy"}}}


class Process:
    """Stands in for a docker process; a held one runs until end() is called."""

    def __init__(self, out: bytes = b"", code: int = 0, held: bool = False) -> None:
        out_read, self.out_write = os.pipe()
        err_read, self.err_write = os.pipe()
        self.stdout = os.fdopen(out_read, "rb")
        self.stderr = os.fdopen(err_read, "rb")
        self.returncode: int | None = None
        self.ended = threading.Event()
        os.write(self.out_write, out)
        if not held:
            self.end(code)

    def end(self, code: int) -> None:
        if self.returncode is None:
            os.close(self.out_write)
            os.close(self.err_write)
            self.returncode = code
            self.ended.set()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self) -> int | None:
        self.ended.wait(5)
        return self.returncode

    def communicate(self) -> tuple[bytes, bytes]:
        with self.stdout, self.stderr:
            return self.stdout.read(), self.stderr.read()


class Docker:
    """Records every docker call and answers it without Docker."""

    def __init__(self, network: Any = None, held: bool = True) -> None:
        self.network = [INTERNAL] if network is None else network
        self.held = held
        self.calls: list[list[str]] = []
        self.started = threading.Event()
        self.run = Process()
        self.on_run: Any = None

    def __call__(self, args: list[str]) -> Process:
        self.calls.append(args)
        if args[:2] == ["network", "inspect"]:
            return Process(json.dumps(self.network).encode())
        if args[0] == "ps":
            return Process(b"old1\nold2\n")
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
    "argv", [[], "claude", [1], ["claude", "a\0b"], ["/bin/sh"], ["$(x)"], ["a b"]]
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
    assert docker.calls[-2:] == [["stop", "--time", "10", name], ["rm", "--force", name]]
    assert sorted(served.free) == [0, 1]
    assert list(tmp_path.iterdir()) == []


def test_a_job_past_its_time_is_stopped_and_reports_124(docker: Docker, tmp_path: Path) -> None:
    jobs = repo()
    quick = dataclasses.replace(jobs.kinds["session"], seconds=0.05)
    served = serving(tmp_path, dataclasses.replace(jobs, kinds={"session": quick}))
    replies = send(served, request()).rest()
    name = docker.name()
    assert replies[-1] == {"exit": 124}
    assert docker.calls[-2:] == [["stop", "--time", "10", name], ["rm", "--force", name]]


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
    assert path.read_text() == "" and stat.S_IMODE(path.stat().st_mode) == 0o660


class Listener:
    """Stands in for a Unix socket: bind makes a file, accept hands out queued connections."""

    def __init__(self, family: int, waiting: list[socket.socket] | None = None) -> None:
        self.family, self.waiting = family, waiting or []
        self.bound: list[str] = []
        self.listening = False

    def bind(self, path: str) -> None:
        self.bound.append(path)
        Path(path).touch(mode=0o777)

    def listen(self) -> None:
        self.listening = True

    def accept(self) -> tuple[socket.socket, str]:
        if not self.waiting:
            raise OSError("no more connections")
        return self.waiting.pop(0), ""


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
