"""Catalogue failure boundaries that don't require a particular server's error timing."""

from types import SimpleNamespace
from unittest.mock import Mock

import psycopg
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from sde.engines.clickhouse import ClickHouseEngine
from sde.engines.postgres import PostgresEngine
from sde.generation import _catalogue_reader


def postgres(error: Exception, *, broken: bool = False, closed: bool = False) -> PostgresEngine:
    engine = PostgresEngine("postgresql:///test")
    engine._conn = SimpleNamespace(
        info=SimpleNamespace(transaction_status=psycopg.pq.TransactionStatus.IDLE),
        broken=broken,
        closed=closed,
    )
    engine._catalogue = Mock(side_effect=error)
    return engine


@pytest.mark.parametrize(
    "error",
    [
        psycopg.OperationalError("read failed"),
        psycopg.InterfaceError("driver error"),
        psycopg.DataError("unrelated decode failure"),
        psycopg.errors.AdminShutdown(),
        psycopg.errors.QueryCanceled(),
        psycopg.errors.ConnectionFailure(),
    ],
)
def test_the_first_connection_or_driver_error_is_the_one_the_caller_gets(error) -> None:
    with pytest.raises(type(error)) as caught:
        postgres(error).catalogue(["reading"])
    assert caught.value is error


@pytest.mark.parametrize(("broken", "closed"), [(True, True), (False, True)])
def test_a_statement_refusal_cannot_be_retried_on_a_dead_connection(broken, closed) -> None:
    error = psycopg.errors.InsufficientPrivilege("read refused and connection closed")
    with pytest.raises(type(error)) as caught:
        postgres(error, broken=broken, closed=closed).catalogue(["reading"])
    assert caught.value is error


def test_a_refused_statement_on_a_good_connection_still_allows_table_checks() -> None:
    assert postgres(psycopg.errors.InsufficientPrivilege()).catalogue(["reading"]) is None
    # psycopg rejects text with NUL when adapting the array, before sending any SQL.
    with pytest.raises(psycopg.DataError) as caught:
        psycopg.adapt.Transformer().as_literal(['"a"', '"b\0c"'])
    assert caught.value.sqlstate is None
    assert postgres(caught.value).catalogue(["a", "b\0c"]) is None


def test_an_open_transaction_never_sees_a_catalogue_statement() -> None:
    engine = postgres(AssertionError("unexpected statement"))
    engine._conn.info.transaction_status = psycopg.pq.TransactionStatus.INTRANS
    assert engine.catalogue(["reading"]) is None


def test_only_the_unmodified_declaring_class_reads_the_catalogue(monkeypatch) -> None:
    class Inherited(PostgresEngine):
        pass

    engine = PostgresEngine("postgresql:///test")
    assert _catalogue_reader(engine) == engine.catalogue
    assert _catalogue_reader(Inherited("postgresql:///test")) is None
    with monkeypatch.context() as instance:
        instance.setattr(engine, "write_fence", Mock())
        assert _catalogue_reader(engine) is None
    monkeypatch.setattr(PostgresEngine, "validate_schema", lambda *_: ())
    assert _catalogue_reader(engine) is None


@pytest.mark.parametrize("error", [DatabaseError("Code: 394. cancelled"), OSError("read failed")])
def test_clickhouse_cancellation_and_transport_errors_stop_the_check(error) -> None:
    engine = ClickHouseEngine("clickhouse://localhost/db")
    engine._client = SimpleNamespace(query=Mock(side_effect=error))
    with pytest.raises(type(error)) as caught:
        engine.catalogue(["reading"])
    assert caught.value is error
    engine._client.query.assert_called_once()


def test_a_refused_clickhouse_statement_leaves_no_state_on_the_adapter() -> None:
    engine = ClickHouseEngine("clickhouse://localhost/db")
    engine._client = SimpleNamespace(query=Mock(side_effect=DatabaseError("Code: 396. limit")))
    before = vars(engine).copy()
    assert engine.catalogue(["reading"]) is None
    assert vars(engine) == before


def test_only_a_refused_index_read_falls_back_to_each_layout() -> None:
    engine = ClickHouseEngine("clickhouse://localhost/db")
    engine._client = SimpleNamespace(query=Mock(return_value=SimpleNamespace(result_rows=[])))
    read = engine.catalogue(["reading"])
    assert read is not None
    engine._client.query.side_effect = DatabaseError("Code: 396. result limit")
    assert read.skipping_indices() is None
    assert read.skipping_indices() is None
    assert engine._client.query.call_count == 4
