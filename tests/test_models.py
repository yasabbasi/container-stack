from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from container_stack import models
from container_stack.models import TableError

ROOT = Path(__file__).resolve().parent.parent
BASE = """
[caps]
session = 1.0
day = 2.0
month = 3.0

[limits]
max_tokens = 10
body_bytes = 20
inflight = 1

[[models]]
name = "m"
enabled = true
host = "api.example.com"
credential = "c"
paths = ["/a", "/b"]
unpriced = ["/b"]
body_keys = ["model"]
betas = []
tool_types = ["custom"]
source_types = ["text"]

[models.prices]
input_tokens = 1
output_tokens = 2
cache_read_input_tokens = 3
ephemeral_5m_input_tokens = 4
ephemeral_1h_input_tokens = 5

[[models]]
name = "m"
enabled = false
host = "other.example.com"
credential = "g"
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "models.toml"
    path.write_text(text)
    return path


def edited(tmp_path: Path, old: str, new: str) -> Path:
    assert old in BASE, old
    return write(tmp_path, BASE.replace(old, new, 1))


def test_a_small_table_loads(tmp_path: Path) -> None:
    table = models.load(write(tmp_path, BASE))
    assert table.caps.session == Decimal("1.0") and table.limits.inflight == 1
    assert table.model.host == "api.example.com" and table.model.paths == ("/a", "/b")
    assert table.model.prices["ephemeral_1h_input_tokens"] == Decimal(5)


def test_the_repo_table_loads() -> None:
    table = models.load(ROOT / "models.toml")
    assert table.model.name == "claude-opus-5-5"
    assert table.caps.session == Decimal("3.75")
    assert table.model.prices["cache_read_input_tokens"] == Decimal("0.20")


def test_the_result_is_frozen(tmp_path: Path) -> None:
    table = models.load(write(tmp_path, BASE))
    with pytest.raises(AttributeError):
        table.model.host = "x"  # type: ignore[misc]


def test_invalid_toml_is_refused(tmp_path: Path) -> None:
    with pytest.raises(TableError, match="TOML"):
        models.load(write(tmp_path, BASE + "\n[caps\n"))


@pytest.mark.parametrize(
    ("old", "new", "match"),
    [
        ("[caps]\n", "extra = 1\n[caps]\n", "table: extra"),
        ("month = 3.0\n", "month = 3.0\nyear = 4.0\n", "caps: year"),
        ("inflight = 1\n", "inflight = 1\nretries = 1\n", "limits: retries"),
        ('credential = "c"\n', 'credential = "c"\nregion = "x"\n', r"models\[0\]: region"),
        ('credential = "g"\n', 'credential = "g"\nregion = "x"\n', r"models\[1\]: region"),
        ("month = 3.0\n", "", "caps: month"),
        ("session = 1.0", "session = 0", "caps: session"),
        ("session = 1.0", 'session = "1"', "caps: session"),
        ("session = 1.0", "session = 2.5", "caps: session"),
        ("day = 2.0", "day = 3.5", "caps: day"),
        ("inflight = 1\n", "", "limits: inflight"),
        ("max_tokens = 10", "max_tokens = 1.5", "limits: max_tokens"),
        ("max_tokens = 10", "max_tokens = 0", "limits: max_tokens"),
        ("max_tokens = 10", "max_tokens = true", "limits: max_tokens"),
        ("enabled = true", "enabled = false", "enabled"),
        ("enabled = false", "enabled = true", "enabled"),
        ("betas = []\n", "", r"models\[0\]: betas"),
        ('paths = ["/a", "/b"]', "paths = []", r"models\[0\]: paths"),
        ('paths = ["/a", "/b"]', 'paths = ["a", "/b"]', r"models\[0\]: paths"),
        ('unpriced = ["/b"]', 'unpriced = ["/c"]', r"models\[0\]: unpriced"),
        ('host = "api.example.com"', 'host = "api.example.com/x"', r"models\[0\]: host"),
        ('host = "api.example.com"', 'host = ""', r"models\[0\]: host"),
        ('credential = "c"', 'credential = ""', r"models\[0\]: credential"),
        ("betas = []", 'betas = [""]', r"models\[0\]: betas"),
        ('tool_types = ["custom"]', "tool_types = [1]", r"models\[0\]: tool_types"),
        ('source_types = ["text"]', 'source_types = "text"', r"models\[0\]: source_types"),
        ("input_tokens = 1\n", "", r"models\[0\].prices: input_tokens"),
        ("input_tokens = 1\n", "input_tokens = 1\nweb_search = 1\n", r"prices: web_search"),
        ("output_tokens = 2", "output_tokens = 0", r"models\[0\].prices: output_tokens"),
        ("output_tokens = 2", 'output_tokens = "2"', r"models\[0\].prices: output_tokens"),
        ("month = 3.0", "month = inf", "caps: month"),
        ("month = 3.0", "month = nan", "caps: month"),
        ("output_tokens = 2", "output_tokens = inf", r"models\[0\].prices: output_tokens"),
        ("output_tokens = 2", "output_tokens = nan", r"models\[0\].prices: output_tokens"),
        ('credential = "g"\n', "", r"models\[1\]: credential"),
        ('credential = "g"\n', 'credential = "g"\npaths = "/a"\n', r"models\[1\]: paths"),
        ('credential = "g"\n', 'credential = "g"\nprices = 1\n', r"models\[1\]: prices"),
    ],
)
def test_a_mistake_is_refused(tmp_path: Path, old: str, new: str, match: str) -> None:
    with pytest.raises(TableError, match=match):
        models.load(edited(tmp_path, old, new))


def test_a_switched_off_row_is_checked_for_type_only(tmp_path: Path) -> None:
    extra = 'credential = "g"\npaths = ["no-slash"]\nbetas = [""]\n'
    assert models.load(edited(tmp_path, 'credential = "g"\n', extra)).model.credential == "c"


def repo_row() -> models.Model:
    return models.load(ROOT / "models.toml").model


def test_the_worked_example_costs_exactly_the_hand_sum() -> None:
    usage = {
        "input_tokens": 1000,
        "output_tokens": 500,
        "cache_read_input_tokens": 10000,
        "cache_creation_input_tokens": 2000,
        "cache_creation": {"ephemeral_5m_input_tokens": 2000, "ephemeral_1h_input_tokens": 0},
    }
    assert models.cost(repo_row(), usage) == Decimal("0.026")


def test_cache_writes_without_a_split_are_priced_at_one_hour() -> None:
    assert models.cost(repo_row(), {"cache_creation_input_tokens": 1000}) == Decimal("0.008")


def test_missing_counters_count_as_zero() -> None:
    assert models.cost(repo_row(), {}) == 0


def test_null_counters_count_as_zero_and_null_mappings_as_absent() -> None:
    usage = {
        "input_tokens": None,
        "cache_creation_input_tokens": 1000,
        "cache_creation": None,
        "iterations": None,
    }
    assert models.cost(repo_row(), usage) == Decimal("0.008")
    split = {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": None}
    assert models.cost(repo_row(), {"cache_creation": split}) == Decimal("0.005")


def test_cache_writes_the_split_misses_are_priced_at_one_hour() -> None:
    usage = {
        "cache_creation_input_tokens": 3000,
        "cache_creation": {"ephemeral_5m_input_tokens": 2000},
    }
    assert models.cost(repo_row(), usage) == Decimal("0.018")


def test_iterations_replace_the_top_level_counters() -> None:
    usage = {
        "input_tokens": 999999,
        "iterations": [{"input_tokens": 1000}, {"output_tokens": 100}],
    }
    assert models.cost(repo_row(), usage) == Decimal("0.006")


@pytest.mark.parametrize(
    "usage",
    [
        [],
        {"input_tokens": -1},
        {"input_tokens": 1.5},
        {"input_tokens": True},
        {"input_tokens": "1"},
        {"cache_creation": {"ephemeral_5m_input_tokens": -1}},
        {"cache_creation": []},
        {"iterations": [1]},
        {"iterations": [{"output_tokens": -1}]},
    ],
)
def test_a_bad_usage_is_refused(usage: Any) -> None:
    with pytest.raises(TableError):
        models.cost(repo_row(), usage)


def test_main_prints_the_enabled_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MODELS_FILE", str(write(tmp_path, BASE)))
    assert models.main([]) == 0
    out = capsys.readouterr().out
    assert "api.example.com" in out and "inflight" in out and "month" in out


def test_main_reads_the_repo_table_when_unset(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MODELS_FILE", raising=False)
    monkeypatch.chdir(ROOT)
    assert models.main([]) == 0
    assert "claude-opus-5-5" in capsys.readouterr().out


def test_main_reports_a_bad_table_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MODELS_FILE", str(write(tmp_path, "[caps\n")))
    assert models.main([]) == 1
    assert "TOML" in capsys.readouterr().err
