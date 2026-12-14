"""Replay a complete synthetic worker set without changing its original reports."""

import csv
from dataclasses import replace
from pathlib import Path

import pytest
from qualification import soak_replay as replay
from qualification import soak_summary as summary
from qualification import soak_traffic as traffic


def fixture(folder: Path) -> summary.Run:
    run = summary.Run(zero=0, end=summary.HOUR_NS, hours=1, faults=[], samples=[])
    for language in traffic.LANGUAGES:
        for engine in ("postgres", "clickhouse"):
            run.processes.append(
                summary.Process(
                    name=f"{language}-{engine}",
                    language=language,
                    engine=engine,
                    minutes=[],
                    events=[],
                    done={"attempted": 1, "highest_acked": 0, "failed": [1]},
                    exit_code=0,
                )
            )
        order = traffic.order(language, 0)
        fills = traffic.fills(language, 0)
        for key, items in (
            ("orders", [order]),
            ("fills", fills),
            ("readings", traffic.batch(language, 0)),
        ):
            with (folder / f"{language}-{key}.csv").open("w", newline="") as output:
                csv.writer(output).writerows(
                    [item[name] for name in replay.COLUMNS[key]] for item in items
                )
        (folder / f"{language}-copies.csv").touch()
    return run


def test_replay_preserves_original_and_allows_absent_failed_writes(tmp_path: Path) -> None:
    run = fixture(tmp_path)
    result = replay.evaluate(run, tmp_path, orders=3, fills=6, readings=60)
    assert result["integrity"] == "passed"
    assert len(result["verdicts"]) == 6
    assert all(v["failed_absent"] == 1 for v in result["verdicts"].values())
    assert all(p.oracle is None for p in run.processes)
    assert not (tmp_path / "oracle.json").exists()


def test_replay_keeps_duration_failures_separate_from_integrity(tmp_path: Path) -> None:
    run = fixture(tmp_path)
    run.end = 1
    result = replay.evaluate(run, tmp_path, orders=3, fills=6, readings=60)
    assert result["integrity"] == "passed"
    assert result["breaches"] and "ended after" in result["breaches"][0]


def test_complete_writes_cannot_erase_a_workers_memory_breach(tmp_path: Path) -> None:
    run = fixture(tmp_path)
    run.hours = 3
    run.end = 3 * summary.HOUR_NS
    for hour, rss in [(1, 80_000), (2, 100_000)]:
        time = hour * summary.HOUR_NS + summary.MINUTE_NS
        worker = {"rss_kib": rss, "threads": 2, "fds": 7}
        run.samples.append(
            {"t": time, "boottime": time, "processes": {"typescript-clickhouse": worker}}
        )
    report = replay.evaluate(run, tmp_path, orders=3, fills=6, readings=60)
    assert report["integrity"] == "passed"
    assert report["breaches"] == ["typescript-clickhouse: RSS grew past its bound"]


def test_replay_preserves_physical_and_logical_failures(tmp_path: Path) -> None:
    run = fixture(tmp_path)
    time = traffic.reading("cpp", 0)["at"]
    (tmp_path / "cpp-copies.csv").write_text(f'"{time}",3\n')
    fills = tmp_path / "python-fills.csv"
    fills.write_text(fills.read_text().splitlines(keepends=True)[0] * 2)
    orders = tmp_path / "typescript-orders.csv"
    orders.write_text(orders.read_text().replace("100.12345678", "100.12345679"))
    report = replay.evaluate(run, tmp_path, orders=3, fills=6, readings=62)
    assert report["integrity"] == "failed"
    findings = report["verdicts"]
    assert findings["cpp-clickhouse"]["breaches"][0]["kind"] == "written twice"
    assert findings["python-postgres"]["acknowledged_present"] == 0
    assert findings["typescript-postgres"]["breaches"][0]["kind"] == "value differs"


@pytest.mark.parametrize("problem", ["order", "fill", "reading", "copy", "short", "missing"])
def test_a_partial_export_cannot_pass(tmp_path: Path, problem: str) -> None:
    run = fixture(tmp_path)
    if problem == "missing":
        run.processes.pop()
    elif problem == "short":
        (tmp_path / "cpp-orders.csv").write_text("one,column\n")
    elif problem == "copy":
        (tmp_path / "python-copies.csv").write_text(f"{traffic.BASE},1\n")
    with pytest.raises(ValueError):
        replay.evaluate(
            run,
            tmp_path,
            orders=3 + (problem == "order"),
            fills=6 + (problem == "fill"),
            # With one worker missing the remaining rows still balance. Only
            # checking the original worker set can detect the omission here.
            readings=40 if problem == "missing" else 60 + (problem == "reading"),
        )


@pytest.mark.parametrize(
    "changes", [{"done": None}, {"exit_code": 1}, {"oracle": {"passed": True}}]
)
def test_replay_needs_original_completed_workers(tmp_path: Path, changes: dict) -> None:
    run = fixture(tmp_path)
    run.processes[0] = replace(run.processes[0], **changes)
    with pytest.raises(ValueError):
        replay.evaluate(run, tmp_path, orders=3, fills=6, readings=60)


@pytest.mark.parametrize(
    "invalid",
    [
        {"attempted": False},
        {"highest_acked": 2},
        {"failed": [1, 1]},
        {"failed": [0]},
        {"failed": [-1]},
        {"failed": [2]},
    ],
)
def test_inconsistent_write_numbers_are_rejected(tmp_path: Path, invalid: dict) -> None:
    run = fixture(tmp_path)
    record = run.processes[0].done
    assert record is not None
    record.update(invalid)
    with pytest.raises(ValueError, match="write numbers"):
        replay.evaluate(run, tmp_path, orders=3, fills=6, readings=60)
