"""An opening session reads the catalogue once a binding (format contract §7c), live.

The fence state and the schema of every table of the groups with a write generation are read in a
number of statements that does not depend on how many tables there are, with the same answers and
the same first refusal as the check table by table, and the read stays with the check: the adapter
keeps nothing of it.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import pytest
from test_runtime_privileges_live import runtime_roles

import sde
from sde.engines.clickhouse import ClickHouseEngine
from sde.placement import WATERMARK_TABLE
from sde.write_fence import EPOCH_COLUMN

PROJECT = "7" * 32
# A timestamp too: PostgreSQL reports `timestamptz` as `timestamp with time zone`, and the check
# asks the server whether the two spellings are one type.
SHAPE = {
    "postgres": {"id": "bigint", "value": "integer", "at": "timestamptz"},
    "clickhouse": {"id": "Int64", "value": "Int32", "at": "DateTime64(6, 'UTC')"},
}


def _map(
    dialect: str, groups: int, tag: str, *, indexed: bool = False
) -> tuple[sde.LogicalModel, sde.PlacementMap]:
    """Each group a source and a copy on one binding, `e`, with a write generation; ``indexed``,
    a map of contract 5 whose every table declares an index on ``value``."""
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
        layout: dict[str, Any] = {"tables": {entity: table}, "columns": {entity: SHAPE[dialect]}}
        if indexed:
            index: dict[str, Any] = {
                "entity": entity,
                "name": f"{table}_value",
                "columns": ["value"],
            }
            if dialect == "clickhouse":
                index.update(method="minmax", granularity=1)
            layout["indexes"] = [index]
        return {"engine": "e", "id": ident, "layout": layout}

    body = {
        "contract": 5 if indexed else 4,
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


@pytest.mark.parametrize("indexed", [False, True], ids=["no-indexes", "indexes"])
@pytest.mark.parametrize("dialect", ["postgres", "clickhouse"])
def test_an_opening_reads_the_catalogue_in_as_many_statements_for_one_group_as_for_twenty(
    dialect: str, indexed: bool
) -> None:
    """With an index declared on every table too: ClickHouse reads its data-skipping indexes once
    a read of the catalogue, not once a layout."""
    counts = {}
    with runtime_roles(dialect) as roles:
        engine = roles.operator
        for groups in (1, 4, 20):
            model, placement = _map(dialect, groups, f"n{groups}", indexed=indexed)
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


@pytest.mark.parametrize("dialect", ["postgres", "clickhouse"])
def test_a_wrapper_a_subclass_and_a_method_replaced_are_checked_through_their_own(
    dialect: str,
) -> None:
    """Only an adapter of the library's own, as it is, reads its catalogue. A wrapper that
    delegates through ``__getattr__``, a subclass and a ``validate_schema`` replaced on the
    instance are each checked through their own ``validate_schema``, as before; the adapter as it
    is opens, the control."""
    with runtime_roles(dialect) as roles:
        engine = roles.operator
        model, placement = _map(dialect, 2, "w")
        sde.prepare_schema(model, placement, {"e": engine}, project_id=PROJECT)

        def refusing(layout: Any, *, keys: Any = None) -> Any:
            raise sde.EngineError("the client's own check")

        class Wrapper:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def validate_schema(self, layout: Any, *, keys: Any = None) -> Any:
                return refusing(layout, keys=keys)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        original = type(engine)

        class Subclass(original):  # type: ignore[valid-type, misc]
            def validate_schema(self, layout: Any, *, keys: Any = None) -> Any:
                return refusing(layout, keys=keys)

        with pytest.raises(sde.EngineError, match="the client's own check"):
            sde.Session(model, placement, {"e": Wrapper(engine)}, project_id=PROJECT)
        engine.__class__ = Subclass
        try:
            with pytest.raises(sde.EngineError, match="the client's own check"):
                sde.Session(model, placement, {"e": engine}, project_id=PROJECT)
        finally:
            engine.__class__ = original
        engine.validate_schema = refusing
        try:
            with pytest.raises(sde.EngineError, match="the client's own check"):
                sde.Session(model, placement, {"e": engine}, project_id=PROJECT)
        finally:
            del engine.validate_schema
        sde.Session(model, placement, {"e": engine}, project_id=PROJECT).close()


def test_a_name_the_server_cannot_take_leaves_the_first_refusal_to_the_group_before_it() -> None:
    """PostgreSQL takes no NUL in text, and a map may name a table with one: only the server refuses
    it. The read of the catalogue names every table of the binding at once and cannot be made, so
    the check goes table by table, and group A, whose generation is not the one provisioned, is
    refused before group B's name is sent, as it was."""
    with runtime_roles("postgres") as roles:
        engine = roles.operator
        sde.clear_registry()
        model = sde.build_model(
            *(
                sde.entity(type(name, (), {"__annotations__": {"id": int, "value": sde.Int32}}))
                for name in ("A", "B")
            )
        )
        shape = {"id": "bigint", "value": "integer"}

        def placed(tables: dict[str, str], epochs: dict[str, int]) -> sde.PlacementMap:
            groups = {
                name: {
                    "write_epoch": epochs[name],
                    "source": {
                        "engine": "e",
                        "id": f"{name}@source",
                        "layout": {"tables": {name: tables[name]}, "columns": {name: shape}},
                    },
                }
                for name in ("A", "B")
            }
            body = {"contract": 4, "project_id": PROJECT, "model_version": model.version,
                    "map_version": 1, "groups": groups}
            return sde.load_map(body, model=model)

        sde.prepare_schema(
            model, placed({"A": "nul_a", "B": "nul_b"}, {"A": 1, "B": 1}), {"e": engine},
            project_id=PROJECT,
        )
        session_map = placed({"A": "nul_a", "B": "nul_b\x00x"}, {"A": 2, "B": 1})

        class ByTable:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        refusals = []
        for engines in ({"e": engine}, {"e": ByTable(engine)}):
            with pytest.raises(sde.MigrationRefused) as refused:
                sde.Session(model, session_map, engines, project_id=PROJECT)
            refusals.append(str(refused.value))
        assert refusals[0] == refusals[1]
        assert refusals[0].startswith("the write generation for A is not active"), refusals[0]


def test_a_login_whose_answers_are_limited_opens_as_it_did() -> None:
    """A ClickHouse login whose profile caps the rows of an answer: every statement of the library
    makes that an error rather than a shorter answer (format contract §7o). The cap is above what
    connecting reads (the server's settings), and below the read of the catalogue, which answers a
    row a column of every table of the binding at once; so the check goes table by table, where no
    statement answers more than a table's columns, and the session opens as it did."""
    root = ClickHouseEngine(os.environ["SDE_CLICKHOUSE_DSN"])
    with runtime_roles("clickhouse") as roles, root:
        cap = int(root._cx.query("SELECT count() FROM system.settings").result_rows[0][0]) + 100
        width = cap // 40 + 5  # 40 tables of `width` columns and the epoch's: over the cap
        sde.clear_registry()
        names = [f"G{n:03d}" for n in range(20)]
        fields: dict[str, Any] = {"id": int, **{f"f{n:03d}": sde.Int32 for n in range(width)}}
        model = sde.build_model(
            *(sde.entity(type(name, (), {"__annotations__": dict(fields)})) for name in names)
        )
        columns = {"id": "Int64", **{f"f{n:03d}": "Int32" for n in range(width)}}

        def material(ident: str, entity: str, table: str) -> dict[str, Any]:
            layout = {"tables": {entity: table}, "columns": {entity: columns}}
            return {"engine": "e", "id": ident, "layout": layout}

        body = {
            "contract": 4,
            "project_id": PROJECT,
            "model_version": model.version,
            "map_version": 1,
            "groups": {
                name: {
                    "write_epoch": 1,
                    "source": material(f"{name}@source", name, f"cap_t_{name.lower()}"),
                    "derived": [
                        {
                            **material(f"{name}@copy", name, f"cap_c_{name.lower()}"),
                            "lag_budget_ms": 60000,
                        }
                    ],
                    "also_write": [f"{name}@copy"],
                }
                for name in names
            },
        }
        placement = sde.load_map(body, model=model)
        sde.prepare_schema(model, placement, {"e": roles.operator}, project_id=PROJECT)
        for spot in placement.groups.values():
            for each in spot.all():
                for table in each.layout.tables.values():
                    roles.grant(table)
        roles.grant(WATERMARK_TABLE)
        root._cx.command(f"ALTER USER {roles.username} SETTINGS max_result_rows = {cap}")
        with ClickHouseEngine(roles.runtime._dsn) as capped:
            with pytest.raises(Exception, match="396"):  # the cap is in force: the control
                capped._cx.query(
                    "SELECT name FROM system.columns WHERE database = currentDatabase()"
                )
            engines: dict[str, Any] = {"e": capped}
            sde.Session(model, placement, engines, project_id=PROJECT).close()
