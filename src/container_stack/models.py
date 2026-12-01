"""Read and check models.toml, and price a reply: container-stack models."""

import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

CAPS = ("session", "day", "month")
LIMITS = ("max_tokens", "body_bytes", "inflight")
LISTS = ("paths", "unpriced", "body_keys", "betas", "tool_types", "source_types")
PRICES = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "ephemeral_5m_input_tokens",
    "ephemeral_1h_input_tokens",
)
NEEDED = ("name", "enabled", "host", "credential")
ROW = (*NEEDED, *LISTS, "prices")
MILLION = Decimal(1_000_000)


class TableError(Exception):
    """The model table, or a reply's usage, is not what it must be."""


@dataclass(frozen=True)
class Caps:
    session: Decimal
    day: Decimal
    month: Decimal


@dataclass(frozen=True)
class Limits:
    max_tokens: int
    body_bytes: int
    inflight: int


@dataclass(frozen=True)
class Model:
    name: str
    host: str
    credential: str
    paths: tuple[str, ...]
    unpriced: tuple[str, ...]
    body_keys: tuple[str, ...]
    betas: tuple[str, ...]
    tool_types: tuple[str, ...]
    source_types: tuple[str, ...]
    prices: Mapping[str, Decimal]


@dataclass(frozen=True)
class Table:
    caps: Caps
    limits: Limits
    model: Model


def known(where: str, table: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(table, dict):
        raise TableError(f"{where} must be a table")
    for key in table:
        if key not in keys:
            raise TableError(f"{where}: {key} is not a key this table may have")
    return table


def needed(where: str, table: dict[str, Any], keys: tuple[str, ...]) -> None:
    for key in keys:
        if key not in table:
            raise TableError(f"{where}: {key} is missing")


def positive(where: str, key: str, value: Any, whole: bool = False) -> Any:
    kinds = (int,) if whole else (int, Decimal)
    finite = not isinstance(value, Decimal) or value.is_finite()
    if isinstance(value, bool) or not isinstance(value, kinds) or not finite or value <= 0:
        kind = "a whole number" if whole else "a number"
        raise TableError(f"{where}: {key} must be {kind} above zero")
    return value if whole else Decimal(value)


def typed(where: str, row: dict[str, Any]) -> None:
    for key, value in row.items():
        if key == "enabled":
            ok = isinstance(value, bool)
        elif key in LISTS:
            ok = isinstance(value, list) and all(isinstance(item, str) for item in value)
        elif key == "prices":
            ok = isinstance(value, dict)
        else:
            ok = isinstance(value, str)
        if not ok:
            raise TableError(f"{where}: {key} has the wrong type")


def model(where: str, row: dict[str, Any]) -> Model:
    needed(where, row, ROW)
    for key in LISTS:
        if not all(row[key]):
            raise TableError(f"{where}: {key} must hold only non-empty strings")
    if not row["paths"] or not all(path.startswith("/") for path in row["paths"]):
        raise TableError(f"{where}: paths must be at least one path starting with /")
    if not set(row["unpriced"]) <= set(row["paths"]):
        raise TableError(f"{where}: unpriced holds a path that is not in paths")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", row["host"]):
        raise TableError(f"{where}: host may hold only letters, digits, dots and hyphens")
    if not row["credential"]:
        raise TableError(f"{where}: credential is empty")
    prices = known(f"{where}.prices", row["prices"], PRICES)
    needed(f"{where}.prices", prices, PRICES)
    return Model(
        name=row["name"],
        host=row["host"],
        credential=row["credential"],
        **{key: tuple(row[key]) for key in LISTS},
        prices=MappingProxyType(
            {key: positive(f"{where}.prices", key, prices[key]) for key in PRICES}
        ),
    )


def load(path: str | Path) -> Table:
    """Read the model table at path, or raise TableError naming the first mistake."""
    try:
        with open(path, "rb") as file:
            data = tomllib.load(file, parse_float=Decimal)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise TableError(f"{path} is not a readable TOML file: {error}") from error
    known("table", data, ("caps", "limits", "models"))
    needed("table", data, ("caps", "limits", "models"))
    caps_table = known("caps", data["caps"], CAPS)
    needed("caps", caps_table, CAPS)
    caps = Caps(**{key: positive("caps", key, caps_table[key]) for key in CAPS})
    if caps.session > caps.day:
        raise TableError("caps: session is above day")
    if caps.day > caps.month:
        raise TableError("caps: day is above month")
    limits_table = known("limits", data["limits"], LIMITS)
    needed("limits", limits_table, LIMITS)
    limits = Limits(**{key: positive("limits", key, limits_table[key], True) for key in LIMITS})
    if not isinstance(data["models"], list):
        raise TableError("table: models must be a list of rows")
    enabled = []
    for index, row in enumerate(data["models"]):
        where = f"models[{index}]"
        known(where, row, ROW)
        needed(where, row, NEEDED)
        typed(where, row)
        if row["enabled"]:
            enabled.append((where, row))
    if len(enabled) != 1:
        raise TableError(f"models: {len(enabled)} rows are enabled, not exactly one")
    return Table(caps, limits, model(*enabled[0]))


def count(usage: Mapping[str, Any], key: str) -> int:
    value = usage.get(key)
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TableError(f"usage: {key} must be a whole number of 0 or more")
    return value


def tokens_cost(prices: Mapping[str, Decimal], usage: Any) -> Decimal:
    if not isinstance(usage, Mapping):
        raise TableError("usage must be a mapping")
    total = sum((count(usage, key) * prices[key] for key in PRICES[:3]), start=Decimal(0))
    written = count(usage, "cache_creation_input_tokens")
    split = usage.get("cache_creation")
    if split is None:
        split = {}
    if not isinstance(split, Mapping):
        raise TableError("usage: cache_creation must be a mapping")
    parts = {key: count(split, key) for key in PRICES[3:]}
    unsplit = max(written - sum(parts.values()), 0)
    total += sum((parts[key] * prices[key] for key in PRICES[3:]), Decimal(0))
    return total + unsplit * prices["ephemeral_1h_input_tokens"]


def cost(row: Model, usage: Any) -> Decimal:
    """The dollars a reply cost, from its usage mapping."""
    if isinstance(usage, Mapping) and usage.get("iterations") is not None:
        entries = usage["iterations"]
        if not isinstance(entries, list):
            raise TableError("usage: iterations must be a list")
        total = sum((tokens_cost(row.prices, entry) for entry in entries), Decimal(0))
    else:
        total = tokens_cost(row.prices, usage)
    return total / MILLION


def main(argv: list[str]) -> int:
    """Check the table named by MODELS_FILE and print what it allows."""
    try:
        table = load(os.environ.get("MODELS_FILE") or "models.toml")
    except TableError as error:
        print(error, file=sys.stderr)
        return 1
    caps, limits = table.caps, table.limits
    print(f"model {table.model.name} at {table.model.host}")
    print(f"caps session {caps.session} day {caps.day} month {caps.month}")
    print(
        f"limits max_tokens {limits.max_tokens} body_bytes {limits.body_bytes}"
        f" inflight {limits.inflight}"
    )
    return 0
