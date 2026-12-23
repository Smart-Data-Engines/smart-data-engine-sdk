"""Review the first 0.2.1 release candidate against saved PyPI and npm metadata.

Run with the development environment. The two arguments are the package
documents downloaded from the public registries. No network access, Git
writes, workflow outputs or publishing credentials are needed.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from typing import Any

from npm_dist_tag import Refused, parse
from packaging.version import Version
from release_tag import manifest_version

ROOT = Path(__file__).resolve().parents[1]
PYTHON = "smart-data-engine-sdk"
NPM = "@smart-data-engines/sde"
BASE = "0.2.0"
DEFAULT = "0.3.0"
CHANNEL = "maintenance-0-2-rc"


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise Refused(reason)


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def read(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise Refused("expected an object")
    return data


def review(pypi: dict[str, Any], npm: dict[str, Any]) -> dict[str, Any]:
    py_version, _ = manifest_version("python")
    ts_version, _ = manifest_version("typescript")
    require((py_version, ts_version) == ("0.2.1rc1", "0.2.1-rc.1"), "unexpected candidate pair")
    with (ROOT / "python/pyproject.toml").open("rb") as stream:
        require(tomllib.load(stream)["project"]["name"] == PYTHON, "wrong Python manifest")
    lock = read(ROOT / "typescript/package-lock.json")
    for entry in (read(ROOT / "typescript/package.json"), lock, lock["packages"][""]):
        require(entry["name"] == NPM and entry["version"] == ts_version, "inconsistent npm build")

    info = pypi["info"]
    releases = pypi["releases"]
    require(info["name"] == PYTHON and info["version"] == DEFAULT, "check the PyPI default")
    require(isinstance(releases, dict), "expected a PyPI release listing")
    for stable in (BASE, DEFAULT):
        files = releases[stable]
        require(
            isinstance(files, list) and any(f["yanked"] is False for f in files),
            "missing active release files",
        )
    for key, files in releases.items():
        require(isinstance(files, list), "bad PyPI file list")
        version = Version(key)
        require(version <= Version(DEFAULT), "newer PyPI release needs review")
        if version.release[:2] == (0, 2):
            require(version <= Version(BASE), "maintenance version already occupied on PyPI")

    require(npm["name"] == NPM, "wrong npm package")
    versions, tags = npm["versions"], npm["dist-tags"]
    require(isinstance(versions, dict) and isinstance(tags, dict), "expected npm metadata")
    require(BASE in versions and tags["latest"] == DEFAULT, "check the npm base and default")
    require(CHANNEL not in tags, "the first candidate channel already exists")
    for version_id, record in versions.items():
        require(version_id.isascii() and version_id == version_id.strip(), "bad npm version")
        core, _ = parse(version_id)
        require(record["name"] == NPM and record["version"] == version_id, "npm version mismatch")
        if core[:2] == (0, 2):
            require(core[2] == 0, "maintenance version already occupied on npm")
        require(core <= (0, 3, 0), "newer npm release needs review")
    for target in tags.values():
        require(isinstance(target, str) and target in versions, "dangling npm tag")
    return {
        "mode": "review-only",
        "python": py_version,
        "npm": ts_version,
        "proposed_dist_tag": CHANNEL,
        "unchanged": {k: tags[k] for k in ("latest", "next") if k in tags},
    }


def main(args: list[str]) -> int:
    if len(args) != 2:
        print("usage: maintenance_preview.py PYPI_JSON NPM_JSON", file=sys.stderr)
        return 2
    try:
        result = review(read(Path(args[0])), read(Path(args[1])))
    except Refused as exc:
        print(f"preview refused: {exc}", file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        print("preview refused: incomplete or malformed snapshot", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
