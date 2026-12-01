"""The model-proxy's spend ledger: one append-only JSON-lines file per UTC month."""

import json
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path


class LedgerError(Exception):
    """A ledger line that can't be read; calls must be refused."""


def now() -> datetime:
    """The current time in UTC."""
    return datetime.now(UTC)


def _utc(when: datetime) -> datetime:
    if when.tzinfo is None:
        raise ValueError("the time has no zone")
    return when.astimezone(UTC)


def _read(path: Path, number: int, line: str) -> tuple[datetime, str, Decimal]:
    try:
        record = json.loads(line)
        if not isinstance(record, dict) or not isinstance(record.get("usd"), str):
            raise ValueError("not a record with an amount string")
        job, usd = record["job"], Decimal(record["usd"])
        if not isinstance(job, str) or not usd.is_finite() or usd < 0:
            raise ValueError(f"bad job or amount {record['usd']!r}")
        return _utc(datetime.fromisoformat(record["time"])), job, usd
    except (ValueError, KeyError, TypeError, InvalidOperation) as error:
        raise LedgerError(f"{path} line {number}: {error}") from error


class Ledger:
    """What each model call cost, kept in a folder."""

    def __init__(self, folder: str | Path) -> None:
        self.folder = Path(folder)

    def _file(self, when: datetime) -> Path:
        return self.folder / f"{when:%Y-%m}.jsonl"

    def add(self, job: str, usd: Decimal, when: datetime) -> None:
        """Append one call's cost."""
        when = _utc(when)
        if not usd.is_finite() or usd < 0:
            raise ValueError(f"bad amount {usd}")
        line = json.dumps({"time": when.isoformat(), "job": job, "usd": str(usd)}) + "\n"
        self.folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._file(when), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)

    def spent(self, job: str, when: datetime) -> tuple[Decimal, Decimal, Decimal]:
        """The job's, the UTC day's and the UTC month's sums for the month of `when`."""
        when = _utc(when)
        path = self._file(when)
        totals = [Decimal(0)] * 3
        if not path.exists():
            return totals[0], totals[1], totals[2]
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            time, owner, usd = _read(path, number, line)
            totals[0] += usd if owner == job else 0
            totals[1] += usd if time.date() == when.date() else 0
            totals[2] += usd
        return totals[0], totals[1], totals[2]

    def refusal(self, caps: Mapping[str, object], job: str, when: datetime) -> str:
        """Why the next call must be refused, or "" while every sum is below its cap."""
        for name, total in zip(("session", "day", "month"), self.spent(job, when), strict=True):
            cap = Decimal(str(caps[name]))
            if total >= cap:
                return f"the {name} cap of ${cap} has been reached: ${total} spent"
        return ""


def main(argv: list[str]) -> int:
    """Print today's and this month's sums for the folder in LEDGER_DIR."""
    folder = os.environ.get("LEDGER_DIR")
    if not folder:
        print("missing setting: LEDGER_DIR", file=sys.stderr)
        return 2
    _, day, month = Ledger(folder).spent("", now())
    print(f"day {day}\nmonth {month}")
    return 0
