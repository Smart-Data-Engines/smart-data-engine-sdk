"""Offline checks for the 0.2 maintenance rehearsal. No registry or Git writes."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

import sde

ROOT = Path(__file__).resolve().parents[2]
PYTHON = "0.2.1rc1"
NPM = "0.2.1-rc.1"
PACKAGE = "@smart-data-engines/sde"


def test_candidate_pair_matches_the_manifests_and_the_lock() -> None:
    assert sde.__version__ == PYTHON
    manifest = json.loads((ROOT / "typescript/package.json").read_text())
    lock = json.loads((ROOT / "typescript/package-lock.json").read_text())
    for entry in (manifest, lock, lock["packages"][""]):
        assert entry["name"] == PACKAGE
        assert entry["version"] == NPM
    with (ROOT / "python/pyproject.toml").open("rb") as stream:
        assert tomllib.load(stream)["project"]["name"] == "smart-data-engine-sdk"


def snapshots() -> tuple[dict[str, Any], dict[str, Any]]:
    versions = ["0.1.0", "0.2.0", "0.3.0"]
    python = {
        "info": {"name": "smart-data-engine-sdk", "version": "0.3.0"},
        "releases": {v: [{"yanked": False}] for v in versions},
    }
    npm = {
        "name": PACKAGE,
        "versions": {v: {"name": PACKAGE, "version": v} for v in versions},
        "dist-tags": {"latest": "0.3.0", "next": "0.3.0"},
    }
    return python, npm


def run(tmp_path: Path, python: Any, npm: Any) -> subprocess.CompletedProcess[str]:
    files = [tmp_path / "pypi.json", tmp_path / "npm.json"]
    for path, data in zip(files, (python, npm), strict=True):
        path.write_text(json.dumps(data), encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-B", str(ROOT / "tools/maintenance_preview.py"), *files],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        cwd=tmp_path,
    )


def test_review_only_and_the_ordinary_tag_policy_still_refuses(tmp_path: Path) -> None:
    python, npm = snapshots()
    process = run(tmp_path, python, npm)
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout) == {
        "mode": "review-only",
        "python": PYTHON,
        "npm": NPM,
        "proposed_dist_tag": "maintenance-0-2-rc",
        "unchanged": {"latest": "0.3.0", "next": "0.3.0"},
    }
    assert "tag=" not in process.stdout
    ordinary = subprocess.run(
        [
            sys.executable,
            "-IB",
            str(ROOT / "tools/npm_dist_tag.py"),
            NPM,
            json.dumps(list(npm["versions"])),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert ordinary.returncode == 1
    assert "lower than 0.3.0" in ordinary.stderr
    assert not ordinary.stdout


@pytest.mark.parametrize(
    "change",
    [
        "wrong-python",
        "wrong-npm",
        "wrong-member",
        "wrong-version",
        "no-base",
        "no-tags",
        "moved-latest",
        "unknown-next",
        "occupied-channel",
        "python-alias",
        "python-newer",
        "python-yanked",
        "npm-newer",
        "npm-build",
        "npm-candidate",
        "invalid-semver",
        "bad-shape",
        "missing-stable",
        "bad-tag",
        "moved-python",
        "npm-base-missing",
        "non-ascii",
        "new-stable",
        "no-release-list",
        "version-eol",
    ],
)
def test_inconsistent_or_obsolete_snapshot_fails_without_a_plan(
    change: str, tmp_path: Path
) -> None:
    python, npm = snapshots()
    if change == "wrong-python":
        python["info"]["name"] = "other"
    elif change == "wrong-npm":
        npm["name"] = "other"
    elif change == "wrong-member":
        npm["versions"]["0.2.0"]["name"] = "other"
    elif change == "wrong-version":
        npm["versions"]["0.2.0"]["version"] = "0.3.0"
    elif change == "no-base":
        del python["releases"]["0.2.0"]
    elif change == "no-tags":
        del npm["dist-tags"]
    elif change == "moved-latest":
        npm["dist-tags"]["latest"] = "0.2.0"
    elif change == "unknown-next":
        npm["dist-tags"]["next"] = "0.4.0-rc.1"
    elif change == "occupied-channel":
        npm["dist-tags"]["maintenance-0-2-rc"] = "0.2.0"
    elif change == "python-alias":
        python["releases"]["0.2.1c1"] = []
    elif change == "python-newer":
        python["releases"]["0.2.2"] = [{"yanked": False}]
    elif change == "python-yanked":
        python["releases"]["0.3.0"][0]["yanked"] = True
    elif change == "missing-stable":
        python["releases"]["0.3.0"] = []
    elif change == "bad-tag":
        npm["dist-tags"]["next"] = []
    elif change == "moved-python":
        python["info"]["version"] = "0.3.1"
    elif change == "npm-base-missing":
        del npm["versions"]["0.2.0"]
    elif change == "no-release-list":
        python["releases"] = None
    elif change == "bad-shape":
        npm["versions"] = []
    else:
        version = {
            "npm-newer": "0.2.1-rc.2",
            "npm-build": NPM + "+build",
            "npm-candidate": NPM,
            "invalid-semver": "0.2.1-rc.01",
            "non-ascii": "0.0.1\u0660",
            "new-stable": "0.4.0",
            "version-eol": "0.1.1\n",
        }[change]
        npm["versions"][version] = {"name": PACKAGE, "version": version}
    result = run(tmp_path, python, npm)
    assert result.returncode == 1, result.stderr
    assert "preview refused" in result.stderr
    assert not result.stdout


def test_duplicate_registry_keys_fail_before_the_review(tmp_path: Path) -> None:
    python, npm = snapshots()
    pypi_file, npm_file = tmp_path / "pypi.json", tmp_path / "npm.json"
    pypi_file.write_text(json.dumps(python), encoding="utf-8")
    npm_file.write_text('{"name":"other",' + json.dumps(npm)[1:], encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "tools/maintenance_preview.py"),
            pypi_file,
            npm_file,
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        cwd=tmp_path,
    )
    assert result.returncode == 1
    assert "duplicate JSON key" in result.stderr
    assert not result.stdout
