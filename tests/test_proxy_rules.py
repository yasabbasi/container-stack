import json
from decimal import Decimal
from types import MappingProxyType
from typing import Any

import pytest

from container_stack import cli, models
from container_stack.proxy_rules import Allowed, Meter, Refusal, charge, check, outgoing

ROW = models.Model(
    name="m",
    host="api.example.com",
    credential="c",
    paths=("/v1/messages", "/v1/messages/count_tokens"),
    unpriced=("/v1/messages/count_tokens",),
    body_keys=("model", "max_tokens", "messages", "system", "tools", "stream"),
    betas=("beta-one",),
    tool_types=("custom",),
    source_types=("base64", "content"),
    prices=MappingProxyType({key: Decimal(index + 1) for index, key in enumerate(models.PRICES)}),
)
TABLE = models.Table(
    models.Caps(Decimal(1), Decimal(2), Decimal(3)),
    models.Limits(max_tokens=10, body_bytes=300, inflight=1),
    ROW,
)
GOOD = {"model": "m", "max_tokens": 5}


def run(
    body: Any = GOOD,
    method: str = "POST",
    target: str = "/v1/messages",
    headers: list[tuple[str, str]] | None = None,
) -> Allowed | Refusal:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return check(method, target, headers or [], raw, TABLE)


def refused(result: Allowed | Refusal, status: int, word: str) -> None:
    assert isinstance(result, Refusal)
    assert (result.status, word in result.reason, "\n" in result.reason) == (status, True, False)


def test_a_good_body_is_allowed_and_written_again() -> None:
    result = run(
        b'{"model": "m",  "max_tokens": 5, "stream": true}', target="/v1/messages?beta=true"
    )
    assert result == Allowed(
        "/v1/messages", True, True, 5, b'{"model":"m","max_tokens":5,"stream":true}'
    )


def test_an_unpriced_path_needs_no_max_tokens() -> None:
    result = run({"model": "m"}, target="/v1/messages/count_tokens")
    assert result == Allowed("/v1/messages/count_tokens", False, False, None, b'{"model":"m"}')


@pytest.mark.parametrize(
    ("kwargs", "status", "word"),
    [
        ({"method": "GET"}, 405, "GET"),
        ({"target": "/v1/other"}, 404, "/v1/other"),
        ({"target": "/v1/messages?beta=false"}, 400, "beta=false"),
        ({"target": "/v1/messages?"}, 400, "query"),
        ({"headers": [("content-encoding", "gzip")]}, 415, "content-encoding"),
        ({"headers": [("Transfer-Encoding", "chunked")]}, 415, "Transfer-Encoding"),
        ({"body": b" " * 301}, 413, "300"),
        ({"body": b"[]"}, 400, "object"),
        ({"body": b"{"}, 400, "object"),
        ({"body": b'{"a": NaN}'}, 400, "object"),
        ({"body": b'{"model": "m", "model": "m"}'}, 400, "model"),
        ({"body": b'{"messages": [{"x": {"deep": 1, "deep": 2}}]}'}, 400, "deep"),
        ({"body": {"model": "m", "extra": 1}}, 400, "extra"),
        ({"body": {"model": "n"}}, 403, "'n'"),
        ({"body": {"model": "m"}}, 400, "max_tokens"),
        ({"body": {"model": "m", "max_tokens": 0}}, 400, "max_tokens"),
        ({"body": {"model": "m", "max_tokens": 11}}, 400, "11"),
        ({"body": {"model": "m", "max_tokens": 5.0}}, 400, "max_tokens"),
        ({"body": {"model": "m", "max_tokens": True}}, 400, "max_tokens"),
        ({"headers": [("anthropic-beta", "beta-one,beta-two")]}, 400, "beta-two"),
        ({"headers": [("anthropic-beta", "beta-one"), ("Anthropic-Beta", "x")]}, 400, "'x'"),
        ({"body": {**GOOD, "tools": ["t"]}}, 403, "tool"),
        ({"body": {**GOOD, "tools": [{"type": "web_fetch"}]}}, 403, "web_fetch"),
    ],
)
def test_a_call_is_refused(kwargs: dict[str, Any], status: int, word: str) -> None:
    refused(run(**kwargs), status, word)


def test_a_tool_with_no_type_counts_as_custom() -> None:
    assert isinstance(run({**GOOD, "tools": [{"name": "t", "input_schema": {}}]}), Allowed)


def test_a_source_in_a_message_is_refused() -> None:
    block = {"type": "image", "source": {"type": "url", "url": "u"}}
    refused(run({**GOOD, "messages": [{"content": [block]}]}), 403, "url")


def test_a_source_in_the_system_prompt_is_refused() -> None:
    refused(run({**GOOD, "system": [{"source": {"type": "file"}}]}), 403, "file")


def test_a_source_hidden_in_a_tool_result_is_refused() -> None:
    inner = {"type": "document", "source": {"type": "content", "content": [{"source": {}}]}}
    body = {**GOOD, "messages": [{"content": [{"type": "tool_result", "content": [inner]}]}]}
    refused(run(body), 403, "source")


def test_tool_input_and_the_tools_list_are_not_searched() -> None:
    url = {"source": {"type": "url"}}
    block = {"type": "tool_use", "input": {"content": [url]}}
    body = {**GOOD, "messages": [{"content": [block]}], "tools": [{"input_schema": url}]}
    assert isinstance(run(body), Allowed)


def test_outgoing_keeps_only_the_listed_headers() -> None:
    caller = [
        ("Anthropic-Version", "v"),
        ("anthropic-beta", "b"),
        ("Content-Type", "t"),
        ("User-Agent", "u"),
        ("X-App", "a"),
        ("Authorization", "Bearer token-two"),
        ("x-api-key", "token-three"),
        ("Host", "elsewhere"),
        ("Content-Length", "9"),
    ]
    assert outgoing(caller, "token-one", "api.example.com", 12) == [
        ("Host", "api.example.com"),
        ("Authorization", "Bearer token-one"),
        ("Content-Length", "12"),
        ("Accept-Encoding", "identity"),
        ("Connection", "close"),
        ("Anthropic-Version", "v"),
        ("anthropic-beta", "b"),
        ("Content-Type", "t"),
        ("User-Agent", "u"),
        ("X-App", "a"),
    ]


STREAM = (
    b"event: message_start\r\n"
    b'data: {"type":"message_start","message":{"model":"m",'
    b'"usage":{"input_tokens":3,"output_tokens":1,"cache_read_input_tokens":2}}}\r\n\r\n'
    b"event: ping\ndata: {}\n\n"
)
DELTA = b'data: {"type":"message_delta","usage":{"output_tokens":7,"input_tokens":null}}\n\n'
STREAM += DELTA


def test_a_stream_cut_mid_line_is_read() -> None:
    meter = Meter()
    for start in range(0, len(STREAM), 5):
        meter.feed(STREAM[start : start + 5])
    assert meter.usage() == {"input_tokens": 3, "output_tokens": 7, "cache_read_input_tokens": 2}
    assert meter.model == "m"


def test_a_plain_reply_is_read() -> None:
    meter = Meter()
    meter.feed(b' {"model": "m", "usage": ')
    meter.feed(b'{"output_tokens": 4}}')
    assert (meter.usage(), meter.model) == ({"output_tokens": 4}, "m")


def test_a_long_line_is_dropped() -> None:
    meter = Meter()
    meter.feed(b'data: {"type":"message_delta","usage":{"output_tokens":1}}' + b" " * 1_000_000)
    meter.feed(b"\n" + DELTA)
    assert meter.usage() == {"output_tokens": 7, "input_tokens": None}


def test_no_usage_reads_as_none() -> None:
    meter = Meter()
    meter.feed(b"data: not json\n\n")
    assert meter.usage() is None


def test_charge_is_zero_unpriced_or_failed() -> None:
    meter = Meter()
    meter.feed(b'{"usage": {"output_tokens": 1000000}}')
    assert charge(TABLE, meter, 200, None) == 0
    assert charge(TABLE, meter, 500, 10) == 0


def test_charge_prices_the_usage() -> None:
    meter = Meter()
    meter.feed(b'{"usage": {"output_tokens": 1000000}}')
    assert charge(TABLE, meter, 200, 10) == Decimal(2)


def test_charge_without_usage_prices_max_tokens_as_output() -> None:
    assert charge(TABLE, Meter(), 200, 500_000) == Decimal(1)


def test_only_modules_with_main_are_parts() -> None:
    assert "proxy-rules" not in cli.parts()
    assert "models" in cli.parts()
