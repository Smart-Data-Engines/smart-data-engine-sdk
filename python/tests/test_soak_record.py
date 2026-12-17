"""Reconcile the published numeric tables without opening a network connection."""

import csv
import hashlib
import json
from itertools import product
from pathlib import Path

from qualification import soak_summary as judge

ROOT = Path(__file__).resolve().parents[2] / "docs" / "qualification" / "library-soak"
LANGUAGES = ("cpp", "python", "typescript")
ENGINES = ("postgres", "clickhouse")
WORKERS = {f"{lang}-{engine}" for lang, engine in product(LANGUAGES, ENGINES)}
OPS = ("write", "get", "scan", "count")
KINDS = ("restart", "crash", "freeze", "reset", "refuse", "partition")


def rows(filename: str) -> list[dict[str, str]]:
    with (ROOT / filename).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def test_record_files_and_controls() -> None:
    lines = (ROOT / "SHA256SUMS").read_text().splitlines()
    files = ("faults.csv", "hourly.csv", "mutations.json", "resources.csv", "summary.json")
    assert lines == [hashlib.sha256((ROOT / f).read_bytes()).hexdigest() + "  " + f for f in files]
    report = json.loads((ROOT / "summary.json").read_bytes())
    assert report["elapsed_ns"] >= 24 * judge.HOUR_NS
    assert report["passed"] and report["period_ms"] == 100
    assert set(report["workers"]) == WORKERS
    checks = json.loads((ROOT / "mutations.json").read_bytes())
    assert checks["revision"] == report["build_commit"]
    assert all(r["detected_as_expected"] for r in checks["results"])
    assert [r["name"] for r in checks["results"] if not r["failed"]] == [
        "baseline",
        "CONTROL the number of breaches kept",
        "restored",
    ]
    assert sum(bool(r["failed"]) for r in checks["results"]) == 26


def test_all_hours_reconcile_with_the_worker_and_write_oracle() -> None:
    report = json.loads((ROOT / "summary.json").read_bytes())
    hours = rows("hourly.csv")
    assert len(hours) == len(WORKERS) * 24 * 2 * len(OPS)
    assert {(r["worker"], int(r["hour"]), r["state"], r["op"]) for r in hours} == set(
        product(WORKERS, range(24), ("quiet", "fault"), OPS)
    )
    for r in hours:
        assert (
            int(r["duration_samples"]) == int(r["delay_samples"]) == int(r["ok"]) + int(r["errors"])
        )
    for name in WORKERS:
        worker = report["workers"][name]
        assert (
            worker["exit_code"]
            == worker["failed_checks"]
            == worker["unnamed_errors"]
            == worker["stuck_operations"]
            == 0
        )
        data = [r for r in hours if r["worker"] == name]
        for op in OPS:
            assert sum(int(r["ok"]) for r in data if r["op"] == op) == worker["totals"][op]
        oracle = worker["oracle"]
        assert oracle["passed"] and oracle["breach_count"] == 0
        assert oracle["acknowledged"] == oracle["acknowledged_present"] == worker["totals"]["write"]
        assert oracle["failed"] == oracle["failed_present"] + oracle["failed_absent"]
        assert oracle["failed"] == sum(int(r["errors"]) for r in data if r["op"] == "write")
        assert sum(int(r["errors"]) for r in data) == worker["totals"]["error_EngineError"]
        assert worker["quiet_skipped"] == sum(
            int(r["skipped"]) for r in data if r["state"] == "quiet"
        )
        drift = judge.drift(
            [
                dict(
                    r,
                    hour=int(r["hour"]),
                    duration_samples=int(r["duration_samples"]),
                    duration_p99_ms=float(r["duration_p99_ms"]),
                )
                for r in data
            ]
        )
        assert {d["op"] for d in drift if d["passed"]} == set(OPS)
        assert max(d["ratio"] for d in drift) == worker["p99_max_ratio"]
    for total, column in (
        ("completed", "ok"),
        ("errors", "errors"),
        ("unavailable", "unavailable"),
        ("skipped", "skipped"),
    ):
        assert sum(int(r[column]) for r in hours) == report[total]


def test_each_fault_and_resource_window_is_accounted_for() -> None:
    report = json.loads((ROOT / "summary.json").read_bytes())
    observations = rows("faults.csv")
    assert len(observations) == report["recovery_observations"] == 213
    cycle = list(product(KINDS, ENGINES))
    faults = []
    for index in range(report["fault_count"]):
        group = [r for r in observations if int(r["fault"]) == index]
        kind, engine = cycle[index % len(cycle)]
        assert {row["worker"] for row in group} == {f"{lang}-{engine}" for lang in LANGUAGES}
        assert {row["kind"] for row in group} == {kind}
        [(start, end)] = {(int(row["start_ns"]), int(row["end_ns"])) for row in group}
        assert (faults[-1]["end"] if faults else 0) <= start < end <= report["elapsed_ns"]
        faults.append(dict(start=start, end=end, engine=engine, kind=kind))
    assert len(faults) == 71
    outcomes = []
    for row in observations:
        language, engine = row["worker"].split("-")
        errors = int(row["errors"])
        assert bool(row["first_error_s"]) == bool(errors)
        outcomes.append(
            dict(
                kind=row["kind"],
                language=language,
                engine=engine,
                errors=errors,
                error_classes=["EngineError"] if errors else [],
                all_named=True,
                stuck=0,
                first_error_s=float(row["first_error_s"]) if errors else None,
                longest_operation_s=float(row["longest_reported_s"])
                if row["longest_reported_s"]
                else None,
                recovery_s=float(row["recovery_s"]),
            )
        )
    assert judge.fault_table(outcomes) == report["fault_ranges"]
    assert sum(r["errors"] for r in outcomes) == report["errors"]
    assert (
        max(r["recovery_s"] for r in outcomes) == report["max_recovery_s"] <= judge.RECOVERY_BOUND_S
    )
    samples = rows("resources.csv")
    for name in WORKERS:
        language, engine = name.split("-")
        process = judge.Process(name, language, engine, [], [], None, 0)
        series = [
            {
                "t": int(row["elapsed_ns"]),
                "processes": {
                    name: {key: int(row[name + "_" + key]) for key in ("rss_kib", "fds", "threads")}
                },
            }
            for row in samples
        ]
        used = judge.resources(
            judge.Run(0, report["elapsed_ns"], 24, faults, series, [process]), process
        )
        assert used["rss"]["passed"] and used["descriptors_passed"]
        worker = report["workers"][name]
        for field in ("threads", "peak_descriptors", "peak_rss_kib"):
            assert used[field] == worker[field]
        for field, value in worker["rss_kib"].items():
            assert used["rss"][field] == value
        assert [(d["fault_start"], d["before"], d["settled"]) for d in used["descriptors"]] == [
            (int(r["start_ns"]), int(r["fds_before"]), int(r["fds_settled"]))
            for r in observations
            if r["worker"] == name
        ]
