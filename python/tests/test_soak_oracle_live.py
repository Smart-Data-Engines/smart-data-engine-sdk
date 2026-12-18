"""Bound the cost of counting physical copies and check the driver's logical row stream."""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest
from qualification import soak_traffic as traffic
from qualification.soak_oracle import (
    DUPLICATES_SETTINGS,
    DUPLICATES_SQL,
    READING_COLUMNS,
    Record,
    judge_readings,
    read_clickhouse,
)

DSN = os.environ.get("SDE_CLICKHOUSE_DSN")
ROWS = 4_000_000
BUDGET = {"max_memory_usage": 128 * 1024 * 1024}
# The original statement grouped all keys at once. Keep it as a negative control.
FIRST_DAY = (
    "SELECT at, count() FROM weather_reading WHERE station = {station:String} "
    "GROUP BY at HAVING count() > 1"
)


def _client(database: str | None = None) -> Any:
    import clickhouse_connect

    assert DSN is not None
    parts = urlsplit(DSN)
    return clickhouse_connect.get_client(
        host=parts.hostname or "127.0.0.1",
        port=parts.port or 8123,
        username=unquote(parts.username or "default"),
        password=unquote(parts.password or ""),
        database=database or "default",
        send_receive_timeout=600,
    )


@pytest.mark.skipif(DSN is None, reason="set SDE_CLICKHOUSE_DSN to a ClickHouse server")
def test_the_copies_of_four_million_keys_are_counted_in_a_small_memory_budget() -> None:
    database = "soak_oracle_" + uuid4().hex[:12]
    admin = _client()
    admin.command(f"CREATE DATABASE {database}")
    try:
        client = _client(database)
        client.command(
            "CREATE TABLE weather_reading (station String, at DateTime64(6, 'UTC'), "
            "celsius Decimal(8, 2), humidity Int64, id UUID) ENGINE = MergeTree "
            "ORDER BY (station, at)"
        )
        start = "toDateTime64('2026-11-19 11:00:00', 6, 'UTC')"
        # Interleaved keys from several parts exercise the merge of the count streams.
        for offset in range(8):
            client.command(
                f"INSERT INTO weather_reading SELECT 'soak-python', "
                f"{start} + toIntervalMillisecond(8 * number + {offset}), "
                f"1.5, 50, generateUUIDv4() FROM numbers({ROWS // 8})"
            )
        # One key written twice, in a part of its own: what the count is for.
        client.command(
            f"INSERT INTO weather_reading SELECT 'soak-python', "
            f"{start} + toIntervalMillisecond(7), 1.5, 50, generateUUIDv4()"
        )
        station = {"station": "soak-python"}
        found = client.query(
            DUPLICATES_SQL, parameters=station, settings={**DUPLICATES_SETTINGS, **BUDGET}
        ).result_rows
        assert [count for _at, count in found] == [2]
        # The negative control must keep all groups in memory. ClickHouse 26.9
        # can spill at a fraction of available memory even with the byte threshold
        # disabled. The 24.8 server does not recognize the ratio setting.
        no_spill = {**BUDGET, "max_bytes_before_external_group_by": 0}
        ratio = "max_bytes_ratio_before_external_group_by"
        if ratio in client.server_settings:
            no_spill[ratio] = 0
        with pytest.raises(Exception, match=r"MEMORY_LIMIT_EXCEEDED|memory limit"):
            client.query(FIRST_DAY, parameters=station, settings=no_spill)
    finally:
        admin.command(f"DROP DATABASE IF EXISTS {database} SYNC")


@pytest.mark.skipif(DSN is None, reason="set SDE_CLICKHOUSE_DSN to a ClickHouse server")
def test_read_back_values_across_blocks_and_isolate_stations() -> None:
    assert DSN is not None
    database = "soak_stream_" + uuid4().hex[:12]
    admin = _client()
    admin.command(f"CREATE DATABASE {database}")
    try:
        client = _client(database)
        try:
            client.command(
                "CREATE TABLE weather_reading (station String, at DateTime64(6, 'UTC'), "
                "celsius Decimal(8, 2), humidity Int64, id UUID) ENGINE = ReplacingMergeTree "
                "ORDER BY (station, at)"
            )
            record = Record(attempted=500, highest_acked=500, failed={2})
            readings = [
                row for batch in range(501) if batch != 2 for row in traffic.batch("python", batch)
            ]
            readings.extend(traffic.batch("cpp", 0))
            client.insert(
                "weather_reading",
                [tuple(row[k] for k in READING_COLUMNS) for row in readings],
                column_names=READING_COLUMNS,
            )
            with read_clickhouse(DSN, database, "python") as (rows, copies):
                verdict = judge_readings("python", record, rows, copies)
            assert verdict.breach_count == 0
            assert verdict.acknowledged_present == 500
            assert verdict.failed_absent == 1
        finally:
            client.close()
    finally:
        admin.command(f"DROP DATABASE IF EXISTS {database} SYNC")
        admin.close()
