"""Measure wall time, process CPU time and statement counts while opening a session.

Run measure_open.py <postgres|clickhouse> <groups> <runs> with the environment
from README.md. Each group has one entity, a source and a copy on one binding,
a timestamp column and a write generation under format contract 4. Set up the
schema once and warm up before the measured opens. Print one JSON object with
the observations and the path of the imported library.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from typing import Any

TREE = os.environ["SDE_SDK_TREE"]
sys.path.insert(1, TREE + "/python/tests")

from test_runtime_privileges_live import runtime_roles  # noqa: E402

# isort: split
import sde  # noqa: E402

PROJECT = "7" * 32
SHAPE = {
    "postgres": {"id": "bigint", "value": "integer", "at": "timestamptz"},
    "clickhouse": {"id": "Int64", "value": "Int32", "at": "DateTime64(6, 'UTC')"},
}
dialect, groups, runs = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])

with runtime_roles(dialect) as roles:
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
        layout = {"tables": {entity: table}, "columns": {entity: SHAPE[dialect]}}
        return {"engine": "e", "id": ident, "layout": layout}

    body = {
        "contract": 4,
        "project_id": PROJECT,
        "model_version": model.version,
        "map_version": 1,
        "groups": {
            name: {
                "write_epoch": 1,
                "source": material(f"{name}@source", name, f"t_{name.lower()}"),
                "derived": [
                    {**material(f"{name}@copy", name, f"c_{name.lower()}"), "lag_budget_ms": 60000}
                ],
                "also_write": [f"{name}@copy"],
            }
            for name in names
        },
    }
    placement = sde.load_map(body, model=model)
    engine = roles.operator

    class ByTable:
        """Hide the catalogue method for the per-table control."""

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            if name == "catalogue":
                raise AttributeError(name)
            return getattr(self._inner, name)

    by_table = os.environ.get("SDE_MEASURE_BY_TABLE") == "1"
    engines = {"e": ByTable(engine) if by_table else engine}
    sde.prepare_schema(model, placement, engines, project_id=PROJECT)
    sde.Session(model, placement, engines, project_id=PROJECT).close()  # warm-up

    sent = [0]
    if dialect == "postgres":
        import psycopg

        real_execute = psycopg.Cursor.execute

        def execute(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
            sent[0] += 1
            return real_execute(self, query, *args, **kwargs)

        psycopg.Cursor.execute = execute  # type: ignore[method-assign]
    else:
        client = engine._cx
        real_query, real_command = client.query, client.command

        def query(sql: str, *args: Any, **kwargs: Any) -> Any:
            sent[0] += 1
            return real_query(sql, *args, **kwargs)

        def command(sql: str, *args: Any, **kwargs: Any) -> Any:
            sent[0] += 1
            return real_command(sql, *args, **kwargs)

        client.query, client.command = query, command

    opens = []
    for _ in range(runs):
        before = sent[0]
        w0, c0 = time.perf_counter(), time.process_time()
        sde.Session(model, placement, engines, project_id=PROJECT).close()
        opens.append(
            {
                "wall_ms": round((time.perf_counter() - w0) * 1000, 1),
                "cpu_ms": round((time.process_time() - c0) * 1000, 1),
                "statements": sent[0] - before,
            }
        )
    print(
        json.dumps(
            {
                "library": sde.__file__,
                "by_table": by_table,
                "dialect": dialect,
                "groups": groups,
                "tables": 2 * groups,
                "opens": opens,
                "load": os.getloadavg(),
            }
        )
    )
