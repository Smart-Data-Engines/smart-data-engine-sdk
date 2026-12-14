"""A failed judgement must leave the private databases available for inspection."""

import argparse
import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import test_runtime_privileges_live as fixtures
from qualification import soak, soak_oracle, soak_traffic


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
