"""Start job containers exactly as jobs.toml describes them: container-stack launcher."""

import codecs
import contextlib
import json
import os
import re
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

KEYS = {"image", "seconds", "worktree", "net", "announce", "command", "like", "args"}
REQUIRED = sorted(KEYS - {"command", "like"})
PLACEHOLDER = re.compile(r"\{(worktree|network|address)\}")
NAME = r"[a-z0-9][a-z0-9-]*"
PROGRAM = re.compile(r"[A-Za-z0-9._-]+")
LABEL = "container-stack.job"
LIMIT = 4_000_000


class JobsError(Exception):
    """jobs.toml holds something the launcher will not run."""


@dataclass(frozen=True)
class Kind:
    name: str
    image: str
    seconds: float
    worktree: bool
    net: str
    announce: bool
    command: list[str] | None
    args: list[str]


@dataclass(frozen=True)
class Table:
    peers: dict[str, str]
    slots: list[dict[str, dict[str, str]]]
    kinds: dict[str, Kind]


@dataclass(frozen=True)
class Job:
    kind: Kind
    worktree: str
    argv: list[str]


def words(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(word, str) for word in value)


def kind_from(name: str, kinds: dict[str, Any], peers: dict[str, str], settings: Any) -> Kind:
    given = kinds[name]
    for key in sorted(set(given) - KEYS):
        raise JobsError(f"kind {name}: {key} is not a key jobs.toml describes")
    values = dict(given)
    if "like" in given:
        base = kinds.get(given["like"])
        if not isinstance(base, dict) or "like" in base:
            raise JobsError(f"kind {name}: like must name a kind without like")
        values = {key: value for key, value in {**base, **given}.items() if key != "like"}
    for key in REQUIRED:
        if key not in values:
            raise JobsError(f"kind {name}: {key} is missing")
    if not settings.get(values["image"]):
        raise JobsError(f"kind {name}: image setting {values['image']} is not set")
    if values["net"] not in peers:
        raise JobsError(f"kind {name}: net {values['net']} is not in peers")
    seconds = values["seconds"]
    if isinstance(seconds, bool) or not isinstance(seconds, int | float) or seconds <= 0:
        raise JobsError(f"kind {name}: seconds must be above zero")
    if not words(values["args"]) or "command" in values and not words(values["command"]):
        raise JobsError(f"kind {name}: args and command must be lists of strings")
    for arg in values["args"]:
        if "{" in PLACEHOLDER.sub("", arg):
            raise JobsError(f"kind {name}: args holds an unknown placeholder in {arg}")
    command = values.get("command")
    return Kind(
        name, settings[values["image"]], seconds, values["worktree"] is True, values["net"],
        values["announce"] is True, command and list(command), list(values["args"]),
    )  # fmt: skip


def load(path: str | Path, settings: Mapping[str, str]) -> Table:
    """Read jobs.toml, fill each like and return the peers, the slots and the kinds."""
    data = tomllib.loads(Path(path).read_text())
    for key in sorted(set(data) - {"peers", "slots", "kinds"}):
        raise JobsError(f"jobs.toml: {key} is not a key jobs.toml describes")
    peers, slots, kinds = data.get("peers", {}), data.get("slots", []), data.get("kinds", {})
    for number, slot in enumerate(slots, 1):
        for peer in peers:
            net = slot.get(peer) if isinstance(slot, dict) else None
            if not (isinstance(net, dict) and words([net.get("network"), net.get("address")])):
                raise JobsError(f"slot {number}: {peer} needs a network and an address")
    return Table(peers, slots, {name: kind_from(name, kinds, peers, settings) for name in kinds})


def accept(request: Any, table: Table, work_root: str) -> Job | str:
    """Return the job a decoded request asks for, or a one-line refusal."""
    if not isinstance(request, dict) or set(request) != {"kind", "worktree", "argv"}:
        return "a request is an object with exactly kind, worktree and argv"
    kind = table.kinds.get(request["kind"]) if isinstance(request["kind"], str) else None
    if kind is None:
        return "unknown kind"
    worktree, argv = request["worktree"], request["argv"]
    pattern = re.escape(work_root.rstrip("/")) + rf"/{NAME}/\.worktrees/{NAME}"
    if kind.worktree and not (isinstance(worktree, str) and re.fullmatch(pattern, worktree)):
        return f"worktree must be {work_root.rstrip('/')}/<name>/.worktrees/<name>"
    if not kind.worktree and worktree is not None:
        return f"worktree must be null for {kind.name}"
    if kind.command is not None:
        if argv not in ([], kind.command):
            return f"argv must be empty for {kind.name}"
        return Job(kind, worktree or "", kind.command)
    if not (words(argv) and argv and PROGRAM.fullmatch(argv[0])) or any("\0" in w for w in argv):
        return "argv must be a list of strings whose first word is a program name"
    return Job(kind, worktree or "", argv)


def command(job: Job, slot: dict[str, dict[str, str]], name: str) -> list[str]:
    """The docker run command line for a job in a slot."""
    values = {"worktree": job.worktree, **slot[job.kind.net]}
    args = [PLACEHOLDER.sub(lambda found: values[found[1]], arg) for arg in job.kind.args]
    run = ["docker", "run", "--rm", "--name", name, "--label", f"{LABEL}={job.kind.name}"]
    return [*run, *args, job.kind.image, *job.argv]


def docker(args: list[str]) -> subprocess.Popen[bytes]:
    """Start one docker command; the launcher reaches Docker only through here."""
    pipe = subprocess.PIPE
    return subprocess.Popen(["docker", *args], stdin=subprocess.DEVNULL, stdout=pipe, stderr=pipe)


def ask(args: list[str]) -> tuple[int, bytes]:
    process = docker(args)
    out, _ = process.communicate()
    return process.returncode, out


def network_refusal(network: str, peer: str) -> str | None:
    code, out = ask(["network", "inspect", network])
    with contextlib.suppress(ValueError, TypeError, AttributeError):
        (info,) = json.loads(out) if code == 0 else []
        names = sorted(found["Name"] for found in (info.get("Containers") or {}).values())
        if info.get("Internal") is True and names == [peer]:
            return None
    return f"network {network} is not internal with only {peer} on it"


def send(conn: socket.socket, lock: threading.Lock, message: dict[str, Any]) -> None:
    with lock, contextlib.suppress(OSError):
        conn.sendall(json.dumps(message).encode() + b"\n")


def pump(conn: socket.socket, lock: threading.Lock, stream: IO[bytes], name: str) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    with stream:
        while chunk := os.read(stream.fileno(), 65536):
            if text := decoder.decode(chunk):
                send(conn, lock, {"stream": name, "data": text})
    if text := decoder.decode(b"", final=True):
        send(conn, lock, {"stream": name, "data": text})


def watch(conn: socket.socket, process: subprocess.Popen[bytes], seconds: float) -> str:
    deadline = time.monotonic() + seconds
    while process.poll() is None:
        left = deadline - time.monotonic()
        if left <= 0:
            return "timeout"
        try:
            ready, _, _ = select.select([conn], [], [], min(left, 0.1))
            if ready and not conn.recv(65536):
                return "closed"
        except OSError:
            return "closed"
    return "exit"


def stream(
    conn: socket.socket,
    lock: threading.Lock,
    process: subprocess.Popen[bytes],
    name: str,
    seconds: float,
) -> None:
    assert process.stdout and process.stderr
    pumps = [
        threading.Thread(target=pump, args=(conn, lock, output, label))
        for output, label in ((process.stdout, "stdout"), (process.stderr, "stderr"))
    ]
    for thread in pumps:
        thread.start()
    ended = "closed"
    try:
        ended = watch(conn, process, seconds)
    finally:
        if ended != "exit":
            ask(["stop", "--time", "10", name])
            ask(["rm", "--force", name])
        code = process.wait()
        for thread in pumps:
            thread.join()
    if ended != "closed":
        send(conn, lock, {"exit": 124 if ended == "timeout" else code})


class Launcher:
    """Runs at most one job per slot, each exactly as its kind describes."""

    def __init__(self, table: Table, work_root: str, sessions: Path) -> None:
        self.table, self.work_root, self.sessions = table, work_root, sessions
        self.free = list(range(len(table.slots)))
        self.lock = threading.Lock()

    def start(self, path: str) -> socket.socket:
        """Remove old jobs and announcements and listen on the Unix socket at path."""
        _, out = ask(["ps", "--all", "--quiet", "--filter", f"label={LABEL}"])
        if ids := out.decode().split():
            ask(["rm", "--force", *ids])
        for entry in self.sessions.iterdir():
            entry.unlink()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        listener = socket.socket(socket.AF_UNIX)
        umask = os.umask(0o117)
        try:
            listener.bind(path)
        finally:
            os.umask(umask)
        os.chmod(path, 0o660)
        listener.listen()
        return listener

    def serve(self, listener: socket.socket) -> None:
        """Serve each connection on a thread of its own."""
        while True:
            conn, _ = listener.accept()
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn: socket.socket) -> None:
        """Answer one connection with a refusal or the output and exit of its job."""
        lock = threading.Lock()
        with conn:
            if refusal := self.respond(conn, lock):
                send(conn, lock, {"refused": refusal})

    def respond(self, conn: socket.socket, lock: threading.Lock) -> str | None:
        line = bytearray()
        while b"\n" not in line[-65536:] and len(line) <= LIMIT:
            try:
                chunk = conn.recv(65536)
            except OSError:
                return None
            if not chunk:
                return None
            line += chunk
        if b"\n" not in line or line.index(b"\n") > LIMIT:
            return f"a request line is at most {LIMIT} bytes"
        try:
            job = accept(json.loads(line[: line.index(b"\n")]), self.table, self.work_root)
        except ValueError:
            return "a request is one line of JSON"
        if isinstance(job, str):
            return job
        with self.lock:
            slot = self.free.pop(0) if self.free else None
        if slot is None:
            return "every slot is taken"
        try:
            return self.run(conn, lock, job, slot)
        finally:
            with self.lock:
                self.free.append(slot)

    def run(self, conn: socket.socket, lock: threading.Lock, job: Job, slot: int) -> str | None:
        net = self.table.slots[slot][job.kind.net]
        if refusal := network_refusal(net["network"], self.table.peers[job.kind.net]):
            return refusal
        name = f"container-stack-{job.kind.name}-{secrets.token_hex(6)}"
        announced = self.sessions / net["address"] if job.kind.announce else None
        try:
            if announced:
                temporary = self.sessions / f".{name}"
                temporary.write_text(name)
                os.replace(temporary, announced)
            process = docker(command(job, self.table.slots[slot], name)[1:])
            stream(conn, lock, process, name, job.kind.seconds)
        finally:
            if announced:
                announced.unlink(missing_ok=True)
        return None


def main(argv: list[str]) -> int:
    """Serve job requests on LAUNCHER_SOCKET until stopped."""
    env = os.environ
    if missing := [
        name for name in ("WORK_ROOT", "SESSIONS_DIR", "LAUNCHER_SOCKET") if not env.get(name)
    ]:
        print(f"launcher: set {', '.join(missing)}", file=sys.stderr)
        return 2
    try:
        table = load(env.get("JOBS_FILE") or "jobs.toml", env)
    except (JobsError, OSError, tomllib.TOMLDecodeError) as error:
        print(f"launcher: {error}", file=sys.stderr)
        return 2
    served = Launcher(table, env["WORK_ROOT"], Path(env["SESSIONS_DIR"]))
    served.serve(served.start(env["LAUNCHER_SOCKET"]))
    return 0
