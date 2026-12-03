"""What the model-proxy forwards, what it refuses, and what a reply cost."""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from container_stack.models import MILLION, Model, Table, TableError, cost

KEPT = ("anthropic-version", "anthropic-beta", "content-type", "user-agent", "x-app")
LINE_MAX = 1_000_000
PLAIN_MAX = 16_000_000
Headers = Iterable[tuple[str, str]]


@dataclass(frozen=True)
class Allowed:
    path: str
    priced: bool
    stream: bool
    max_tokens: int | None
    body: bytes


@dataclass(frozen=True)
class Refusal:
    status: int
    reason: str


def shown(value: Any) -> str:
    return repr(value)[:100]


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise KeyError(key)
        result[key] = value
    return result


def bad_constant(name: str) -> None:
    raise ValueError(name)


def decode(body: bytes) -> dict[str, Any] | Refusal:
    try:
        data = json.loads(body.decode(), object_pairs_hook=unique, parse_constant=bad_constant)
    except KeyError as error:
        return Refusal(400, f"key {shown(error.args[0])} is repeated")
    except ValueError, RecursionError:
        data = None
    if not isinstance(data, dict):
        return Refusal(400, "body is not one JSON object")
    return data


def content_rules(data: dict[str, Any], row: Model) -> Refusal | None:
    found = [data.get("system"), data.get("messages")]
    while found:
        value = found.pop()
        if isinstance(value, list):
            found += value
        if not isinstance(value, dict):
            continue
        if "file_id" in value:
            return Refusal(403, "key 'file_id' is not allowed")
        if "source" in value:
            source = value["source"]
            kind = source.get("type") if isinstance(source, dict) else None
            if kind not in row.source_types:
                return Refusal(403, f"source type {shown(kind)} is not allowed")
        tool_use = value.get("type") == "tool_use"
        found += [item for key, item in value.items() if not (tool_use and key == "input")]
    return None


def body_rules(
    data: dict[str, Any], priced: bool, headers: list[tuple[str, str]], table: Table
) -> Refusal | None:
    row = table.model
    for key in data:
        if key not in row.body_keys:
            return Refusal(400, f"key {shown(key)} is not allowed")
    if data.get("model") != row.name:
        return Refusal(403, f"model {shown(data.get('model'))} is not allowed")
    limit = data.get("max_tokens")
    if priced and (type(limit) is not int or not 1 <= limit <= table.limits.max_tokens):
        return Refusal(400, f"max_tokens {shown(limit)} is not from 1 to {table.limits.max_tokens}")
    for name, value in headers:
        if name.lower() == "anthropic-beta":
            for beta in value.split(","):
                if beta.strip() not in row.betas:
                    return Refusal(400, f"anthropic-beta {shown(beta.strip())} is not allowed")
    for key, kind in (("messages", list), ("tools", list), ("stream", bool)):
        if key in data and not isinstance(data[key], kind):
            return Refusal(400, f"{key} must be a {kind.__name__}")
    for tool in data.get("tools", []):
        if not isinstance(tool, dict):
            return Refusal(403, f"tool {shown(tool)} is not an object")
        if tool.get("type", "custom") not in row.tool_types:
            return Refusal(403, f"tool type {shown(tool.get('type'))} is not allowed")
    return content_rules(data, row)


def check(
    method: str, target: str, headers: Headers, body: bytes, table: Table
) -> Allowed | Refusal:
    """What to forward for one call, or why it is refused."""
    headers = list(headers)
    path, mark, query = target.partition("?")
    if method != "POST":
        return Refusal(405, f"method {shown(method)} is not allowed")
    if path not in table.model.paths:
        return Refusal(404, f"path {shown(path)} is not allowed")
    if mark and query != "beta=true":
        return Refusal(400, f"query {shown(query)} is not allowed")
    for name, _ in headers:
        if name.lower() in ("content-encoding", "transfer-encoding"):
            return Refusal(415, f"header {name} is not allowed")
    if len(body) > table.limits.body_bytes:
        return Refusal(413, f"body is over {table.limits.body_bytes} bytes")
    data = decode(body)
    if isinstance(data, Refusal):
        return data
    priced = path not in table.model.unpriced
    try:
        refusal = body_rules(data, priced, headers, table)
        written = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
    except Exception:
        return Refusal(400, "body could not be checked")
    if refusal:
        return refusal
    stream = data.get("stream") is True
    return Allowed(path, priced, stream, data["max_tokens"] if priced else None, written)


def outgoing(headers: Headers, token: str, host: str, length: int) -> list[tuple[str, str]]:
    """The headers to send upstream for one call; ValueError if a kept value is unsafe."""
    own = [
        ("Host", host),
        ("Authorization", f"Bearer {token}"),
        ("Content-Length", str(length)),
        ("Accept-Encoding", "identity"),
        ("Connection", "close"),
    ]
    kept = [(name, value) for name, value in headers if name.lower() in KEPT]
    for name, value in kept:
        if any(char < " " or char == "\x7f" for char in value):
            raise ValueError(f"header {name} holds a control character")
    return own + kept


def merged(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    result = dict(old)
    for key, value in new.items():
        if value is None and key in result:
            continue
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            value = merged(result[key], value)
        result[key] = value
    return result


def parsed(line: bytes) -> Any:
    try:
        return json.loads(line)
    except ValueError, RecursionError:
        return None


class Meter:
    """Reads the usage out of a reply as it passes."""

    def __init__(self) -> None:
        self.buffer = b""
        self.dropping = False
        self.plain: bool | None = None
        self.found: dict[str, Any] | None = None
        self.model: Any = None
        self.complete = False

    def feed(self, chunk: bytes) -> None:
        """Take the next bytes of the reply, cut at any point."""
        if self.plain is None and chunk.strip():
            self.plain = chunk.lstrip().startswith(b"{")
        if self.plain and self.dropping:
            return
        lines = [self.buffer + chunk] if self.plain else (self.buffer + chunk).split(b"\n")
        self.buffer = lines.pop()
        for line in lines:
            if not self.dropping and line.startswith(b"data:"):
                self.event(parsed(line[5:]))
            self.dropping = False
        if len(self.buffer) > (PLAIN_MAX if self.plain else LINE_MAX):
            self.buffer, self.dropping = b"", True

    def event(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        if data.get("type") == "message_start" and isinstance(data.get("message"), dict):
            self.model = data["message"].get("model", self.model)
            self.merge(data["message"].get("usage"))
        elif data.get("type") == "message_delta" and isinstance(data.get("usage"), dict):
            self.merge(data["usage"])
            self.complete = True

    def merge(self, usage: Any) -> None:
        if isinstance(usage, dict):
            self.found = merged(self.found or {}, usage)

    def usage(self) -> dict[str, Any] | None:
        """The usage mapping read so far, or None."""
        if self.plain and not self.dropping:
            data = parsed(self.buffer)
            usage = data.get("usage") if isinstance(data, dict) else None
            if isinstance(usage, dict):
                self.model = data.get("model")
                return usage
            return None
        return self.found


def charge(table: Table, meter: Meter, status: int, max_tokens: int | None) -> Decimal:
    """The dollars one reply costs; max_tokens is None on an unpriced path."""
    if max_tokens is None or not 200 <= status <= 299:
        return Decimal(0)
    usage = meter.usage()
    try:
        spent = cost(table.model, usage)
    except TableError:
        return table.caps.session
    if meter.plain or meter.complete:
        return spent
    return spent + max_tokens * table.model.prices["output_tokens"] / MILLION
