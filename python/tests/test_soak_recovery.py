"""A failed judgement must leave the private databases available for inspection."""

import argparse
import json
import os
import secrets
from contextlib import ExitStack
from pathlib import Path
from stat import S_IMODE
from unittest.mock import MagicMock
from xml.etree import ElementTree

import pytest
import test_runtime_privileges_live as fixtures
from qualification import soak, soak_oracle, soak_traffic
from qualification.soak_engines import PrivateClickHouse


def test_private_clickhouse_keeps_its_password_out_of_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    password = secrets.token_hex(16)
    directory = tmp_path / "clickhouse"
    engine = PrivateClickHouse(directory, Path("clickhouse"), 18123, 19000, password)
    engine.initialise()
    users = directory / "users.xml"
    assert S_IMODE(directory.stat().st_mode) == 0o700
    assert S_IMODE(users.stat().st_mode) == 0o600
    assert password not in users.read_text()
    user = ElementTree.parse(users).find("users/default")
    assert user is not None and user.findtext("networks/ip") == "127.0.0.1"
    (credential,) = [node for node in user if node.tag.startswith("password")]
    assert credential.tag == "password" and credential.text is None
    assert credential.get("hide_in_preprocessed") == "true"
    name = credential.attrib["from_env"]
    monkeypatch.setenv(name, "parent-value")
    monkeypatch.setenv("SDE_POSTGRES_DSN", "unrelated")
    monkeypatch.setenv("SDE_CLICKHOUSE_DSN", "unrelated")
    launch = MagicMock()
    monkeypatch.setattr(engine.server, "launch", launch)
    monkeypatch.setattr(engine, "_answers", lambda: True)
    for action in (engine.start, engine.restart):
        action()
        command, env = launch.call_args.args
        assert password not in " ".join(command)
        assert env[name] == password
        assert "SDE_POSTGRES_DSN" not in env and "SDE_CLICKHOUSE_DSN" not in env
    assert launch.call_count == 2
    assert os.environ[name] == "parent-value"


def test_private_engines_have_separate_run_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for engine in (soak.PrivatePostgres, soak.PrivateClickHouse):
        monkeypatch.setattr(engine, "initialise", lambda self: None)
        monkeypatch.setattr(engine, "start", lambda self: None)
    monkeypatch.setattr(soak, "free_port", lambda: 18080)
    monkeypatch.setattr(soak, "Proxy", MagicMock())
    # Restore the fixture DSNs even when the caller supplied neither of them.
    for name in ("SDE_POSTGRES_DSN", "SDE_CLICKHOUSE_DSN"):
        monkeypatch.setenv(name, "parent-value")
    args = argparse.Namespace(run=tmp_path, pg_bin=Path("postgres"), clickhouse=Path("clickhouse"))
    trial = soak.Soak(args)
    trial.start_engines()
    pg = trial.engines["postgres"]
    ch = trial.engines["clickhouse"]
    assert isinstance(pg, soak.PrivatePostgres) and isinstance(ch, soak.PrivateClickHouse)
    assert pg.password and ch.password and pg.password != ch.password


@pytest.mark.parametrize("private", [False, True])
def test_only_the_soak_owns_the_engines_after_a_failed_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private: bool
) -> None:
    # Exercise both real fixture exits. ClickHouse reconnects for cleanup, so a restart
    # during the soak does not prevent the fixture from dropping the evidence.
    pg = MagicMock()
    ch = MagicMock()
    pg.return_value.__enter__.return_value._dsn = "postgresql://test:test@localhost/db"
    pg.return_value._dsn = "postgresql://test:test@localhost/db"
    monkeypatch.setattr(fixtures, "PostgresEngine", pg)
    monkeypatch.setattr(fixtures, "ClickHouseEngine", ch)
    monkeypatch.setenv("SDE_POSTGRES_DSN", "postgresql://test:test@localhost/db")
    monkeypatch.setenv("SDE_CLICKHOUSE_DSN", "clickhouse://test:test@localhost/db")
    monkeypatch.setattr(fixtures.sde, "prepare_schema", MagicMock())
    monkeypatch.setattr(fixtures.sde, "LocalCutover", MagicMock())
    run = soak.Soak(argparse.Namespace(run=tmp_path))
    with pytest.raises(RuntimeError, match="judge failed"), ExitStack() as stack:
        if private:
            run.enter_project(stack, "clickhouse", soak_traffic.CLICKHOUSE_DECLARATION)
        else:
            stack.enter_context(soak.project(tmp_path / "ordinary", "clickhouse"))
        raise RuntimeError("judge failed")

    pg.return_value.close.assert_called_once()
    ch.return_value.close.assert_called_once()
    sql = pg.return_value.__enter__.return_value._cx.execute.call_args_list
    commands = ch.return_value.__enter__.return_value._cx.command.call_args_list
    assert any("DROP DATABASE" in call.args[0] for call in commands) == (not private)
    assert any("DROP SCHEMA" in str(call.args[0]) for call in sql) == (not private)
    assert any("DROP ROLE" in str(call.args[0]) for call in sql) == (not private)
    assert any("DROP USER" in call.args[0] for call in commands) == (not private)


@pytest.mark.parametrize("failure", ["judge", "write", "summary", "stop", "keep", None])
def test_only_complete_reports_allow_removing_the_private_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    directory = tmp_path / "run"
    run = soak.Soak(
        argparse.Namespace(
            run=directory,
            short=False,
            hours=0,
            fault_every_s=1200,
            fault_seconds=45,
            period_ms=100,
            python=None,
            npm=None,
            cpp_worker=None,
            artifacts=None,
            keep_engines=failure == "keep",
        )
    )
    engine = MagicMock(port=1234)
    engine.version.return_value = "test"
    if failure == "stop":
        engine.stop.side_effect = RuntimeError("stop")
    run.engines["clickhouse"] = engine
    data = directory / "engines" / "clickhouse" / "data"
    monkeypatch.setattr(soak, "machine", lambda: {})
    monkeypatch.setattr(soak, "_first_line", lambda _: "test")
    monkeypatch.setattr(soak.signal, "signal", MagicMock())
    monkeypatch.setattr(run, "start_engines", lambda: data.mkdir(parents=True))
    monkeypatch.setattr(
        run,
        "enter_project",
        lambda _, name, __: {"roles": {name: argparse.Namespace(namespace="fixture_" + name)}},
    )
    for fn in ("launch", "wait_until", "sample", "sampler"):
        monkeypatch.setattr(run, fn, MagicMock())
    # Supply both engines, as in the actual coordinator.
    run.engines["postgres"] = MagicMock(port=1235)
    run.engines["postgres"].version.return_value = "test"
    monkeypatch.setattr(
        run,
        "judge",
        MagicMock(
            return_value={}, side_effect=RuntimeError("judge") if failure == "judge" else None
        ),
    )
    monkeypatch.setattr(soak.summary, "load", lambda _: None)
    monkeypatch.setattr(
        soak.summary,
        "summarise",
        MagicMock(
            return_value={"passed": True, "breaches": []},
            side_effect=RuntimeError("summary") if failure == "summary" else None,
        ),
    )
    original = Path.write_text

    def interrupted(path: Path, text: str) -> int:
        if path.name.startswith("oracle"):
            original(path, "{")
            raise OSError("write")
        return original(path, text)

    if failure == "write":
        monkeypatch.setattr(Path, "write_text", interrupted)
    if failure in ("judge", "write", "summary"):
        with pytest.raises((RuntimeError, OSError), match=failure):
            run.run()
        assert data.is_dir()
        if failure == "write":
            assert not (directory / "oracle.json").exists()
    else:
        assert run.run() == 0
        assert data.exists() == (failure in ("stop", "keep"))
    engine.stop.assert_called_once()
    meta = json.loads((directory / "run.json").read_text())
    assert meta["engines"]["clickhouse"]["namespace"] == "fixture_clickhouse"


def test_oracle_streams_close_even_if_a_block_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    import clickhouse_connect

    def broken():
        yield tuple(soak_traffic.reading("python", 0).values())
        raise RuntimeError("interrupted stream")

    client = MagicMock()
    first, second = MagicMock(), MagicMock()
    first.__enter__.return_value = iter([(soak_traffic.BASE, 3)])
    second.__enter__.return_value = broken()
    client.query_rows_stream.side_effect = [first, second]
    monkeypatch.setattr(clickhouse_connect, "get_client", lambda **_: client)
    with (
        pytest.raises(RuntimeError, match="interrupted stream"),
        soak_oracle.read_clickhouse("clickhouse://localhost/db", "db", "python") as (rows, copies),
    ):
        assert copies == {0: 3}
        soak_oracle.judge_readings("python", soak_oracle.Record(0, 0), rows, copies)
    first.__exit__.assert_called_once()
    second.__exit__.assert_called_once()
    client.close.assert_called_once()
    physical, logical = client.query_rows_stream.call_args_list
    assert "FINAL" not in physical.args[0]
    assert "FINAL" in logical.args[0]
    for call in (physical, logical):
        assert call.kwargs["parameters"] == {"station": "soak-python"}
        assert call.kwargs["settings"]["max_threads"] == 1
        assert call.kwargs["settings"]["max_block_size"] <= 8192
