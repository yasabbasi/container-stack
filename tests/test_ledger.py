import json
import os
import threading
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from container_stack import cli, ledger
from container_stack.ledger import Ledger, LedgerError

NOON = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
CAPS = {"session": 3.75, "day": 10.00, "month": 44.00}


def test_add_creates_the_folder_and_appends_one_line(tmp_path: Path) -> None:
    folder = tmp_path / "missing" / "ledger"
    Ledger(folder).add("job-1", Decimal("0.125"), NOON)
    lines = (folder / "2026-11.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in lines] == [
        {"time": "2026-11-15T12:00:00+00:00", "job": "job-1", "usd": "0.125"}
    ]


def test_add_names_the_file_for_the_utc_month(tmp_path: Path) -> None:
    east = timezone(timedelta(hours=2))
    Ledger(tmp_path).add("job-1", Decimal("1"), datetime(2026, 12, 1, 1, 0, tzinfo=east))
    assert [p.name for p in tmp_path.iterdir()] == ["2026-11.jsonl"]


def test_add_refuses_a_time_without_a_zone(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Ledger(tmp_path).add("job-1", Decimal("1"), datetime(2026, 11, 15))


def test_add_refuses_a_negative_amount(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Ledger(tmp_path).add("job-1", Decimal("-1"), NOON)


def test_add_writes_once_to_a_file_opened_for_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[int] = []
    written: list[bytes] = []
    real_open, real_write = os.open, os.write

    def spy_open(path: str, flags: int, mode: int = 0o777) -> int:
        fd = real_open(path, flags, mode)
        opened.append(flags)
        return fd

    def spy_write(fd: int, data: bytes) -> int:
        written.append(bytes(data))
        return real_write(fd, data)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "write", spy_write)
    Ledger(tmp_path).add("job-1", Decimal("2.5"), NOON)
    monkeypatch.undo()
    assert len(opened) == 1 and opened[0] & os.O_APPEND
    assert len(written) == 1 and written[0].endswith(b"\n")


def test_spent_sums_the_job_the_day_and_the_month(tmp_path: Path) -> None:
    book = Ledger(tmp_path)
    book.add("job-1", Decimal("0.10"), NOON)
    book.add("job-2", Decimal("0.20"), NOON)
    book.add("job-1", Decimal("0.30"), NOON - timedelta(days=1))
    assert book.spent("job-1", NOON) == (Decimal("0.40"), Decimal("0.30"), Decimal("0.60"))
    assert all(isinstance(total, Decimal) for total in book.spent("job-1", NOON))


def test_spent_is_zero_with_no_ledger_file(tmp_path: Path) -> None:
    assert Ledger(tmp_path / "none").spent("job-1", NOON) == (Decimal(0),) * 3


def test_spent_splits_at_the_month_boundary(tmp_path: Path) -> None:
    book = Ledger(tmp_path)
    before = datetime(2026, 11, 30, 23, 59, tzinfo=UTC)
    after = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    book.add("job-1", Decimal("1.00"), before)
    book.add("job-1", Decimal("2.00"), after)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-11.jsonl", "2026-12.jsonl"]
    assert book.spent("job-1", before) == (Decimal("1.00"),) * 3
    assert book.spent("job-1", after) == (Decimal("2.00"),) * 3


def test_fifty_threads_adding_at_once_lose_nothing(tmp_path: Path) -> None:
    book = Ledger(tmp_path)
    start = threading.Barrier(50)

    def add(n: int) -> None:
        start.wait()
        book.add(f"job-{n}", Decimal("0.01"), NOON)

    threads = [threading.Thread(target=add, args=(n,)) for n in range(50)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len((tmp_path / "2026-11.jsonl").read_text().splitlines()) == 50
    assert book.spent("job-7", NOON) == (Decimal("0.01"), Decimal("0.50"), Decimal("0.50"))


def test_refusal_is_empty_below_every_cap(tmp_path: Path) -> None:
    book = Ledger(tmp_path)
    book.add("job-1", Decimal("3.74"), NOON)
    assert book.refusal(CAPS, "job-1", NOON) == ""


@pytest.mark.parametrize(
    ("spends", "cap"),
    [
        ([("job-1", "3.75", 0)], "session cap of $3.75"),
        ([("job-2", "3.00", 0), ("job-3", "3.00", 0), ("job-4", "4.00", 0)], "day cap of $10"),
        ([("job-2", "3.00", d) for d in range(1, 15)] + [("job-3", "2", 0)], "month cap of $44"),
        ([("job-1", "50", 0)], "session cap of $3.75"),
        ([("job-2", "50", 0)], "day cap of $10"),
    ],
)
def test_refusal_names_the_first_cap_reached(
    tmp_path: Path, spends: list[tuple[str, str, int]], cap: str
) -> None:
    book = Ledger(tmp_path)
    for job, usd, days_back in spends:
        book.add(job, Decimal(usd), NOON - timedelta(days=days_back))
    reason = book.refusal(CAPS, "job-1", NOON)
    assert cap in reason
    assert "\n" not in reason


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        "[]",
        '{"time": "2026-11-15T12:00:00+00:00", "job": "job-1"}',
        '{"time": "2026-11-15T12:00:00+00:00", "usd": "1"}',
        '{"job": "job-1", "usd": "1"}',
        '{"time": "yesterday", "job": "job-1", "usd": "1"}',
        '{"time": "2026-11-15T12:00:00+00:00", "job": "job-1", "usd": "abc"}',
        '{"time": "2026-11-15T12:00:00+00:00", "job": "job-1", "usd": "NaN"}',
        '{"time": "2026-11-15T12:00:00+00:00", "job": "job-1", "usd": 1.5}',
        '{"time": "2026-11-15T12:00:00+00:00", "job": "job-1", "usd": "-1"}',
    ],
)
def test_an_unreadable_line_refuses_with_its_place(tmp_path: Path, bad: str) -> None:
    book = Ledger(tmp_path)
    book.add("job-1", Decimal("1"), NOON)
    with (tmp_path / "2026-11.jsonl").open("a") as file:
        file.write(bad + "\n")
    for check in (lambda: book.spent("job-1", NOON), lambda: book.refusal(CAPS, "job-1", NOON)):
        with pytest.raises(LedgerError, match=r"2026-11\.jsonl.*line 2"):
            check()


def test_main_prints_the_day_and_the_month(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    book = Ledger(tmp_path)
    book.add("job-1", Decimal("1.25"), NOON)
    book.add("job-1", Decimal("2.00"), NOON - timedelta(days=1))
    monkeypatch.setenv("LEDGER_DIR", str(tmp_path))
    monkeypatch.setattr(ledger, "now", lambda: NOON)
    assert ledger.main([]) == 0
    assert capsys.readouterr().out == "day 1.25\nmonth 3.25\n"


def test_main_without_the_setting_names_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LEDGER_DIR", raising=False)
    assert ledger.main([]) == 2
    assert "LEDGER_DIR" in capsys.readouterr().err


def test_the_cli_runs_the_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LEDGER_DIR", str(tmp_path))
    monkeypatch.setattr(ledger, "now", lambda: NOON)
    assert "ledger" in cli.parts()
    assert cli.main(["ledger"]) == 0
    assert capsys.readouterr().out == "day 0\nmonth 0\n"
