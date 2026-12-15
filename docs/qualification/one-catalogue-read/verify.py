"""Reproduce the session opening table from the individual observations."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

ENGINES = ("postgres", "clickhouse")
SIZES = (1, 10, 200)
VARIANTS = ("before", "after", "control")


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def table(data: list[dict[str, Any]]) -> str:
    """Check all cells before publishing ranges. Preserve the order of the runs."""
    required = [
        (engine, groups, sequence, variant)
        for engine in ENGINES
        for groups in SIZES
        for sequence in (0, 1)
        for variant in VARIANTS
    ]
    actual = [(r["dialect"], r["groups"], r["round"], r["variant"]) for r in data]
    require(actual == required, "expected two complete series in the recorded order")
    counts: dict[tuple[str, int, str], int] = {}
    lines = [
        "| Engine | Groups | Method | Statements per open | Wall time (ms) | Client CPU (ms) |",
        "| --- | ---: | --- | ---: | ---: | ---: |",
    ]
    for row in data:
        require(row["tables"] == 2 * row["groups"], "wrong number of tables")
        require(len(row["opens"]) == 5, "incomplete sample")
        for one in row["opens"]:
            require(type(one["statements"]) is int and one["statements"] > 0, "missing count")
            for metric in ("wall_ms", "cpu_ms"):
                value = one[metric]
                require(
                    type(value) in (float, int) and math.isfinite(value) and value > 0,
                    "invalid duration",
                )

    for engine in ENGINES:
        label = "PostgreSQL" if engine == "postgres" else "ClickHouse"
        for n in SIZES:
            for variant in VARIANTS:
                key = (engine, n, variant)
                opens = [
                    one
                    for row in data
                    if (row["dialect"], row["groups"], row["variant"]) == key
                    for one in row["opens"]
                ]
                num = {one["statements"] for one in opens}
                require(len(num) == 1, f"statement counts differ in {key}")
                counts[key] = num.pop()
                spans = []
                for metric in ("wall_ms", "cpu_ms"):
                    values = [one[metric] for one in opens]
                    spans.append(f"{min(values):.1f}\N{EN DASH}{max(values):.1f}")
                lines.append(
                    f"| {label} | {n} | {variant} | {counts[key]} | {spans[0]} | {spans[1]} |"
                )
            require(counts[engine, n, "before"] == counts[engine, n, "control"], "control mismatch")
            require(counts[engine, n, "after"] < counts[engine, n, "before"], "no reduction")
        require(len({counts[engine, n, "after"] for n in SIZES}) == 1, "count grew with map size")
    return "\n".join(lines)


if __name__ == "__main__":
    folder = Path(__file__).resolve().parent
    records = json.loads((folder / "observations.json").read_text(encoding="utf-8"))
    require(set(records) == {"aarch64", "x86_64"}, "expected both host series")
    text = (folder / "README.md").read_text(encoding="utf-8")
    for machine in ("aarch64", "x86_64"):
        rendered = table(records[machine])
        require(f"### {machine}\n\n{rendered}" in text, f"{machine} table differs")
        print(machine, rendered, sep="\n")
