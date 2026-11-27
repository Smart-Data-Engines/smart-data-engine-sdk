"""An opening session reads the catalogue once a binding (format contract §7c), live.

The fence state and the schema of every table of the groups with a write generation are read in a
number of statements that does not depend on how many tables there are, with the same answers and
the same first refusal as the check table by table, and the read stays with the check: the adapter
keeps nothing of it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import pytest
from test_runtime_privileges_live import runtime_roles

import sde
from sde.write_fence import EPOCH_COLUMN

PROJECT = "7" * 32
# A timestamp too: PostgreSQL reports `timestamptz` as `timestamp with time zone`, and the check
# asks the server whether the two spellings are one type.
SHAPE = {
    "postgres": {"id": "bigint", "value": "integer", "at": "timestamptz"},
    "clickhouse": {"id": "Int64", "value": "Int32", "at": "DateTime64(6, 'UTC')"},
}


def _map(dialect: str, groups: int, tag: str) -> tuple[sde.LogicalModel, sde.PlacementMap]:
    sde.clear_registry()
    names = [f"G{n:03d}" for n in range(groups)]
    classes = [
        sde.entity(
            type(name, (), {"__annotations__": {"id": int, "value": sde.Int32, "at": datetime}})
        )
        for name in names
    ]
    model = sde.build_model(*classes)

    def material(ident: str, entity: str, table: str) -> dict[str, Any]:
        return {
            "engine": "e",
            "id": ident,
            "layout": {"tables": {entity: table}, "columns": {entity: SHAPE[dialect]}},
        }

    body = {
        "contract": 4,
        "project_id": PROJECT,
        "model_version": model.version,
        "map_version": 1,
        "groups": {
            name: {
                "write_epoch": 1,
                "source": material(f"{name}@source", name, f"{tag}_t_{name.lower()}"),
                "derived": [
                    {
                        **material(f"{name}@copy", name, f"{tag}_c_{name.lower()}"),
                        "lag_budget_ms": 60000,
                    }
                ],
                "also_write": [f"{name}@copy"],
            }
            for name in names
        },
    }
    return model, sde.load_map(body, model=model)


@contextmanager
def _counted(dialect: str, engine: Any) -> Iterator[list[str]]:
    """Every statement ``engine`` sends while the block runs."""
    sent: list[str] = []
    if dialect == "postgres":
        import psycopg

        real = psycopg.Cursor.execute

        def execute(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
            sent.append(str(query))
            return real(self, query, *args, **kwargs)

        psycopg.Cursor.execute = execute  # type: ignore[method-assign]
        try:
            yield sent
        finally:
            psycopg.Cursor.execute = real  # type: ignore[method-assign]
    else:
        client = engine._cx
        query, command = client.query, client.command

        def counted_query(sql: str, *args: Any, **kwargs: Any) -> Any:
            sent.append(sql)
            return query(sql, *args, **kwargs)

        def counted_command(sql: str, *args: Any, **kwargs: Any) -> Any:
            sent.append(sql)
            return command(sql, *args, **kwargs)

        client.query, client.command = counted_query, counted_command
        try:
            yield sent
        finally:
            client.query, client.command = query, command


@pytest.mark.parametrize("dialect", ["postgres", "clickhouse"])
def test_an_opening_reads_the_catalogue_in_as_many_statements_for_one_group_as_for_twenty(
    dialect: str,
) -> None:
    counts = {}
    with runtime_roles(dialect) as roles:
        engine = roles.operator
        for groups in (1, 4, 20):
            model, placement = _map(dialect, groups, f"n{groups}")
            sde.prepare_schema(model, placement, {"e": engine}, project_id=PROJECT)
            with _counted(dialect, engine) as sent:
                sde.Session(model, placement, {"e": engine}, project_id=PROJECT).close()
            counts[groups] = len(sent)
    assert counts[1] == counts[4] == counts[20], counts


@pytest.mark.parametrize("dialect", ["postgres", "clickhouse"])
def test_the_first_refusal_and_its_text_are_the_check_by_table_s(dialect: str) -> None:
    """Two tables a session refuses - one whose write epoch column has another definition, one with
    no fence - in two groups: the first in name order is refused, in the same words as the check
    table by table says it."""
    with runtime_roles(dialect) as roles:
        engine = roles.operator
        model, placement = _map(dialect, 3, "f")
        sde.prepare_schema(model, placement, {"e": engine}, project_id=PROJECT)
        conflicted, unfenced = "f_c_g001", "f_t_g002"
        quote = '"' if dialect == "postgres" else "`"
        if dialect == "postgres":
            engine._cx.execute(
                f"ALTER TABLE {quote}{conflicted}{quote} ALTER COLUMN {EPOCH_COLUMN} DROP DEFAULT"
            )
            engine._cx.execute(f"DROP TABLE {quote}{unfenced}{quote}")
            engine._cx.execute(
                f"CREATE TABLE {quote}{unfenced}{quote} (id bigint, value integer, at timestamptz)"
            )
        else:
            engine._cx.command(
                f"ALTER TABLE {quote}{conflicted}{quote} MODIFY COLUMN {EPOCH_COLUMN} Int64 "
                f"DEFAULT 1"
            )
            engine._cx.command(f"DROP TABLE {quote}{unfenced}{quote} SYNC")
            engine._cx.command(
                f"CREATE TABLE {quote}{unfenced}{quote} (id Int64, value Int32, "
                f"at DateTime64(6, 'UTC')) ENGINE = MergeTree ORDER BY id"
            )
        with pytest.raises(sde.MigrationRefused) as by_catalogue:
            sde.Session(model, placement, {"e": engine}, project_id=PROJECT)

        class ByTable:
            """The same adapter without a catalogue read: the check goes table by table."""

            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                if name == "catalogue":
                    raise AttributeError(name)
                return getattr(self._inner, name)

        with pytest.raises(sde.MigrationRefused) as by_table:
            sde.Session(model, placement, {"e": ByTable(engine)}, project_id=PROJECT)
        assert str(by_catalogue.value) == str(by_table.value)
        assert "incompatible definition" in str(by_catalogue.value)


@pytest.mark.parametrize("dialect", ["postgres", "clickhouse"])
def test_the_read_stays_with_the_check_and_a_fence_reads_the_engine_afterwards(
    dialect: str,
) -> None:
    with runtime_roles(dialect) as roles:
        engine = roles.operator
        model, placement = _map(dialect, 2, "s")
        sde.prepare_schema(model, placement, {"e": engine}, project_id=PROJECT)
        before = dict(vars(engine))
        sde.Session(model, placement, {"e": engine}, project_id=PROJECT).close()
        assert set(vars(engine)) == set(before)
        assert not any(
            "catalogue" in type(value).__name__.lower() for value in vars(engine).values()
        )
        with _counted(dialect, engine) as sent:
            state = engine.write_fence("s_t_g000", project_id=PROJECT).state()
        assert state.complete and sent, "a fence after the opening asks the engine"
