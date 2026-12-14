"""Re-evaluate complete offline exports of the six synthetic soak workers.

This uses the original traffic, value oracle and summary thresholds. It never writes
to the run directory. The caller supplies independent table counts including all
stations and accounts, and keeps the replay distinct from the original verdict.
"""

from __future__ import annotations

import csv
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from . import soak_oracle as oracle
from . import soak_summary as summary
from . import soak_traffic as traffic

COLUMNS = {
    "orders": ("account", "id", "placed_at", "price", "qty", "side"),
    "fills": ("account", "at", "id", "order_id", "price", "qty"),
    "readings": oracle.READING_COLUMNS,
    "copies": ("at", "copies"),
}


def _utc(text: str) -> datetime:
    time = datetime.fromisoformat(text)
    return time.replace(tzinfo=UTC) if time.tzinfo is None else time.astimezone(UTC)


def _rows(
    directory: Path, language: str, kind: str, counts: Counter[str]
) -> Iterator[dict[str, Any]]:
    """One CSV record per row, no header. Preserve decimals and microseconds."""
    fields = COLUMNS[kind]
    with (directory / f"{language}-{kind}.csv").open(encoding="utf-8", newline="") as stream:
        for record in csv.reader(stream, strict=True):
            row: dict[str, Any] = dict(zip(fields, record, strict=True))
            for field, text in row.items():
                if field in ("at", "placed_at"):
                    row[field] = _utc(text)
                elif field in ("id", "order_id"):
                    row[field] = UUID(text)
                elif field in ("price", "qty", "celsius"):
                    row[field] = Decimal(text)
                elif field in ("humidity", "copies"):
                    row[field] = int(text)
            counts[kind] += 1
            yield row


def _record(worker: summary.Process) -> oracle.Record:
    done = worker.done
    if done is None or worker.exit_code != 0 or worker.oracle is not None:
        raise ValueError("expected a completed worker without an existing verdict")
    last, high, failures = done["attempted"], done["highest_acked"], done["failed"]
    if (
        type(last) is not int
        or type(high) is not int
        or not 0 <= high <= last
        or not isinstance(failures, list)
        or any(type(n) is not int or not 0 <= n <= last for n in failures)
        or len(failures) != len(set(failures))
        or high in failures
    ):
        raise ValueError("inconsistent worker write numbers")
    return oracle.Record(last, high, set(failures))


def evaluate(
    run: summary.Run, directory: Path, *, orders: int, fills: int, readings: int
) -> dict[str, Any]:
    """Judge one completed run. Reject incomplete evidence instead of assuming missing rows."""
    expected = {(lang, engine) for lang in traffic.LANGUAGES for engine in traffic.CYCLES}
    actual = {(worker.language, worker.engine) for worker in run.processes}
    if run.live or actual != expected or len(run.processes) != len(expected):
        raise ValueError("expected all six completed soak workers")
    counts: Counter[str] = Counter()
    verdicts = {}
    judged = []
    for worker in run.processes:
        lang = worker.language
        if worker.name != f"{lang}-{worker.engine}":
            raise ValueError("worker identity mismatch")
        record = _record(worker)
        if worker.engine == "postgres":
            verdict = oracle.judge_orders(
                lang,
                record,
                _rows(directory, lang, "orders", counts),
                _rows(directory, lang, "fills", counts),
            )
        else:
            copies = {}
            for row in _rows(directory, lang, "copies", counts):
                number = traffic.reading_number(row)
                if number in copies or row["copies"] < 2:
                    raise ValueError("invalid physical copy count")
                copies[number] = row["copies"]
                counts["extra"] += row["copies"] - 1
            verdict = oracle.judge_readings(
                lang, record, _rows(directory, lang, "readings", counts), copies
            )
        result = verdict.as_dict()
        verdicts[worker.name] = result
        judged.append(replace(worker, oracle=result))

    if (counts["orders"], counts["fills"], counts["readings"] + counts["extra"]) != (
        orders,
        fills,
        readings,
    ):
        raise ValueError("worker exports and independent physical counts disagree")
    report = summary.summarise(replace(run, processes=judged))
    return {
        "kind": "offline-replay",
        "integrity": "passed" if all(v["passed"] for v in verdicts.values()) else "failed",
        "verdicts": verdicts,
        "breaches": report["breaches"],
    }
