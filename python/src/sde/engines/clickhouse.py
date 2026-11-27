"""ClickHouse adapter.

The second engine, and the reason there is a product at all: between PostgreSQL and ClickHouse
lies the decision clients get wrong once, at the start, and never revisit. With one adapter the
planner chooses from a set of size one.

Three things here are genuinely different from the PostgreSQL adapter, and none of them is a
detail. Each is a place where "the same operation" means something else because the engine is
different, and the product's position is that such a difference must be *stated* rather than
smoothed over.

**A naive datetime is UTC. Always, explicitly, here.**

A fix for a divergence that was measured rather than imagined. `datetime(2026, 8, 27, 12, 0)` with
no tzinfo, written through this library:

- into PostgreSQL `timestamptz`, it arrives as ``12:00:00+00:00`` - into ClickHouse
``DateTime64(3, 'UTC')`` with the driver left to its own devices, it arrived as
  ``10:00:00`` - because `clickhouse-connect` reads a naive datetime as *local* time and converts

Two hours apart, from one call, in one library, with no error anywhere. After a migration from one
engine to the other every timestamp in the client's analytics would shift by the offset of
whichever machine happened to write the row. So naive datetimes are given `timezone.utc` before
they reach the driver, which is what the PostgreSQL path already does in effect. If you mean a
different zone, pass an aware datetime and it is respected.

**There are no transactions, and this adapter says so instead of pretending.**

`transaction()` raises. Not a no-op context manager: a caller who believes they are in a
transaction and is not has been lied to at the worst possible moment. A client who needs two
entities to commit together declares that, and the planner then places them in the same group and
therefore the same engine - the requirement becomes a placement constraint. This method existing
and refusing is how that constraint is discovered at the point of use rather than inferred from a
rollback that never happened.

**Keys are not enforced, so the table is a `ReplacingMergeTree` and point reads use `FINAL`.**

A MergeTree does not enforce uniqueness on its `ORDER BY`. So a second `save()` of the same key
does not raise the way PostgreSQL's primary key does - and that divergence cannot be removed, only
chosen. Plain `MergeTree` would leave two rows and make every aggregate over that group quietly
wrong; `ReplacingMergeTree` keeps the newest and collapses the rest at merge time. Of the two,
"the newest row for a key wins" is something a client can reason about. `FINAL` on point reads and
counts is what makes the collapse visible immediately rather than eventually, and it is not free -
which is the trade, stated.

The residue is worth naming plainly, because a client will meet it: in PostgreSQL, saving the same
key twice is an error; here it is an overwrite. That belongs in a placement decision rather than
in an adapter, and there is no declaration for it yet.
"""

from __future__ import annotations

import datetime as _dt
import math
import os
import re
import ssl
import stat
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from importlib.metadata import version
from types import MappingProxyType
from typing import Any, Final, cast
from urllib.parse import parse_qsl, urlencode

from .._usage import UsageGate, guarded
from ..bulk import batch_columns
from ..errors import EngineError, MigrationRefused, ResourceBusy, ResourceClosed
from ..explain import (
    Cost,
    QueryPlan,
    QueryPlanRefused,
    replacing_merge_tree_finding,
)
from ..generation import EPOCH_COLUMN
from ..logging import log
from ..migration import key_columns, same_width
from ..ownership import copy_refusal, owned_copy_marker
from ..physical import (
    PhysicalFinding,
    declared_tables,
    parse_identifier_list,
    parse_partition_key,
)
from ..placement import BACKFILL_TABLE, WATERMARK_TABLE, PhysicalLayout
from ..query import ReadColumn, ReadPlan, read_row, read_sql, summary_sql
from ..schema import QUOTE, copy_statements, schema_statements
from ..temporal_range import RANGE_SQL, TemporalRange, from_engine_text
from ..write_fence import FenceMetadata, WriteFence
from ._clickhouse_connection import (
    CONNECT_TIMEOUT_SECONDS as CONNECT_TIMEOUT_SECONDS,
)
from ._clickhouse_connection import (
    HANDSHAKE_TIMEOUT_SECONDS as HANDSHAKE_TIMEOUT_SECONDS,
)
from ._clickhouse_connection import (
    ConnectionParameters,
    parse_dsn,
)
from ._storage import STORAGE_COLUMNS
from ._write_fences import ClickHouseFences, clickhouse_fence_metadata

__all__ = ["STORAGE_COLUMNS", "ClickHouseEngine"]


# Bound from the one definition in sde.schema, so that DDL and DML cannot disagree about
# how an identifier is escaped.
_quote = QUOTE["clickhouse"]


def _as_utc(value: Any) -> Any:
    """A naive datetime is UTC. See the module docstring for the measurement behind this."""
    if isinstance(value, _dt.datetime) and value.tzinfo is None:
        return value.replace(tzinfo=_dt.UTC)
    return value


def _query_parameter(name: str, value: Any, parameters: dict[str, Any]) -> str:
    """Bind a scalar without letting the driver's datetime formatter discard its fraction.

    The plain datetime formatter emits seconds. Use a bound string and an explicit UTC
    DateTime64 conversion for temporal comparisons, independent of the driver's formatting zone.
    Data values still go through the driver's parameter binding; none are interpolated into SQL.
    """
    placeholder = f"%({name})s"
    if isinstance(value, _dt.datetime):
        utc = _as_utc(value).astimezone(_dt.UTC)
        parameters[name] = utc.replace(tzinfo=None).isoformat(" ", timespec="microseconds")
        return f"toDateTime64({placeholder}, 6, 'UTC')"
    parameters[name] = value
    return placeholder


def _row(names: Sequence[str], types: Sequence[Any], row: Sequence[Any]) -> dict[str, Any]:
    """One result row as a dict, with the timezone put back on values that had one in the schema.

    The write side of this module makes a naive datetime UTC. Without this, the read side would
    not give it back: `clickhouse-connect` returns a *naive* datetime for a `DateTime64(3, 'UTC')`
    column, while psycopg returns an aware one for a `timestamptz`. So the same entity read from
    the two engines produces two datetimes that Python refuses to compare - ``can't compare
    offset-naive and offset-aware datetimes`` - which is a `TypeError` in a client's code that
    appears on the day a group is moved and not before.

    The column type carries the zone, so it is read from there rather than assumed: a column
    declared with a timezone yields aware values, one declared without yields naive, which is
    exactly the distinction the neutral vocabulary makes between `timestamptz` and `timestamp`.
    """
    out: dict[str, Any] = {}
    for name, column_type, value in zip(names, types, row, strict=True):
        zone = getattr(column_type, "tzinfo", None)
        if zone is not None and isinstance(value, _dt.datetime) and value.tzinfo is None:
            value = value.replace(tzinfo=zone)
        out[name] = value
    return out


_KEYS_A_STATEMENT = 500
_KEY_TEXT_A_STATEMENT = 64_000
"""The bounds of one ``rows_for_keys`` statement: keys, and characters of their values."""

UNANNOUNCED_IDLE_LIMIT = 5.0
"""Seconds a connection may stay idle and be reused when the server announces no keep-alive
timeout: half of ClickHouse's default of 10 s."""

_KEEP_ALIVE_TIMEOUT = re.compile(r"(?:^|[\s,;])timeout\s*=\s*(\d+)", re.IGNORECASE)

WHOLE_ANSWERS: Final[Mapping[str, str]] = MappingProxyType(
    {
        **{
            f"{limit}_overflow_mode": "throw"
            for limit in (
                "distinct", "group_by", "join", "read", "result", "set", "sort", "timeout",
                "transfer",
            )
        },
        "read_overflow_mode_leaf": "throw",
        "timeout_overflow_mode_leaf": "throw",
        "limit": "0",
        "offset": "0",
        "additional_table_filters": "{}",
        "additional_result_filter": "",
    }
)
"""What every statement of this adapter says with it, whatever its login's settings say.

ClickHouse ends an answer early and raises nothing when a limit is reached under an overflow mode
of ``break``: measured on 24.8 and 26.9, a login with ``max_result_rows`` and
``result_overflow_mode = 'break'`` was answered 48 193 and 20 000 rows of 200 000, and one with a
small ``max_execution_time`` and ``timeout_overflow_mode = 'break'`` nothing at all, a count
included. A profile's ``limit``, ``offset`` and ``additional_result_filter`` shorten an answer the
same way. This library takes an answer without an error for the whole answer - a count, a page of
a scan, a comparison of two copies - so it says ``throw``, and no limit and no filter of the
profile's, with every statement. A limit is then an error, as it is for a login nobody configured.

A login that is read-only, or whose setting is constrained, cannot say so: where its own value is
the one here the server accepts the statement as it is (measured, ``readonly = 1`` included), and
where it is not the server refuses the first statement by the setting's name.
``docs/qualification/whole-answers`` has the measurements.
"""

_WHOLE_ANSWERS_QUERY: Final = urlencode(WHOLE_ANSWERS)


def _saying_whole_answers(url: str) -> str:
    """A request's URL with ``WHOLE_ANSWERS`` after whatever it carried.

    Here and not in the driver's settings: the driver drops or refuses a setting by a process-wide
    option of its own, and reads which ones a login may send from an answer that is itself one the
    login's settings can cut. A statement that already says one of them with the value here keeps
    it, once; one that says another value is refused - which of two values the server would take
    is not something to find out in production.
    """
    head, _, query = url.partition("?")
    if head.endswith("/ping"):
        return url
    said = _WHOLE_ANSWERS_QUERY
    carried = "&" + query
    if any(f"&{name}=" in carried for name in WHOLE_ANSWERS):
        already = dict(parse_qsl(query, keep_blank_values=True))
        for name, value in WHOLE_ANSWERS.items():
            if already.get(name, value) != value:
                raise EngineError(
                    f"a ClickHouse statement cannot set {name} to {already[name]!r}: this adapter "
                    f"sends it as {value!r} with every statement, so that a limit of the login's "
                    f"is an error and not a shorter answer"
                )
        said = urlencode({n: v for n, v in WHOLE_ANSWERS.items() if n not in already})
        if not said:
            return url
    return f"{head}?{query}&{said}" if query else f"{head}?{said}"

_now = time.monotonic


def _idle_limit(response: Any) -> float:
    """Half the keep-alive timeout a response announces, or ``UNANNOUNCED_IDLE_LIMIT``."""
    headers = getattr(response, "headers", None)
    announced = headers.get("Keep-Alive") if headers is not None else None
    found = _KEEP_ALIVE_TIMEOUT.search(announced) if isinstance(announced, str) else None
    return int(found.group(1)) / 2 if found else UNANNOUNCED_IDLE_LIMIT


class _NoReplayTransport:
    """Keep the driver's TLS/proxy pool but forbid ambiguous transport replay for this client.

    clickhouse-connect retries RemoteDisconnected even when its retry count is zero. In a live
    probe that error followed an accepted INSERT: the driver replayed it and returned success.
    Translate transport errors before that retry handler, and disable urllib3's own retry layer.
    The shared pool is never patched; only this client's reference is wrapped.

    A pool the client owns is also kept from sending on a connection the server is closing.
    ClickHouse closes a kept-alive connection the keep-alive timeout it announces after its
    response (``Keep-Alive: timeout=10``; measured on 24.8: 10.006-10.009 s). urllib3 checks a
    pooled connection for the server's FIN before it reuses it, so a request sent after the FIN
    arrives goes on a new connection. One sent while the FIN is on its way is never read, and
    without a replay it fails with an outcome unknown: 3 of 360 requests sent within 30 ms of the
    edge did. Once half the announced timeout has passed since the last response, the pool's idle
    connections are closed before the request, which goes on a new one. Nothing is replayed.
    """

    def __init__(self, pool: Any, *, owned: bool = False) -> None:
        self.pool = pool
        self._owned = owned
        self._answered_at: float | None = None
        self._idle_limit = UNANNOUNCED_IDLE_LIMIT

    def __getattr__(self, name: str) -> Any:
        return getattr(self.pool, name)

    # The driver keys pool-expiration bookkeeping by manager. Preserve that identity instead of
    # registering a new shared-pool owner on every connection (and clearing its active sockets).
    def __hash__(self) -> int:
        return hash(self.pool)

    def __eq__(self, other: object) -> bool:
        return self.pool is (other.pool if isinstance(other, _NoReplayTransport) else other)

    def request(self, method: str, url: str, **options: Any) -> Any:
        from urllib3.exceptions import HTTPError

        options["retries"] = False
        options["redirect"] = False
        url = _saying_whole_answers(url)
        answered_at = self._answered_at
        if self._owned and answered_at is not None and _now() - answered_at >= self._idle_limit:
            self.pool.clear()
        try:
            response = self.pool.request(method, url, **options)
        except HTTPError as exc:
            raise EngineError(
                f"ClickHouse transport failed ({_causes(exc)}); the operation was not replayed and "
                f"its outcome may be unknown"
            ) from exc
        self._answered_at = _now()
        self._idle_limit = _idle_limit(response)
        return response


def _causes(error: BaseException) -> str:
    """The classes of a transport failure and of what caused it, outermost first, and only them.

    The messages stay out: urllib3's carry the URL, and a reader's error can carry what the server
    sent. The classes are what tells a connection the server had already closed
    (``RemoteDisconnected``) from one refused or timed out, and ``connect`` drops the chain itself:
    a reconnect failed in CI with "transport failed" and nothing else, and its log could not say
    why. urllib3 keeps the inner error in its arguments
    (``ProtocolError("Connection aborted.", RemoteDisconnected(...))``), so a step looks there
    before ``__cause__`` and ``__context__``.
    """
    names: list[str] = []
    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        names.append(type(cause).__name__)
        nested = [part for part in cause.args if isinstance(part, BaseException)]
        steps = (*nested, cause.__cause__, cause.__context__)
        cause = next((step for step in steps if step is not None), None)
    return " <- ".join(names)


_SETTING_REFUSED = re.compile(
    r"Code: (?:164|452)\b.*?(?:Cannot modify '(\w+)' setting|Setting (\w+) should not be changed)",
    re.DOTALL,
)


def _refused_for_itself(error: BaseException) -> bool:
    """Whether the server refused a statement of a read for itself: a code of its own, other than
    a statement cancelled (394). A transport that failed carries none, and a usage gate's refusal
    is the library's."""
    if isinstance(error, (ResourceBusy, ResourceClosed)):
        return False
    code = _server_code(error)
    return code is not None and code != 394


def _server_code(error: BaseException) -> int | None:
    """The ClickHouse error code in a driver's failure, if the server sent one. A number, so it
    can be said where the server's text cannot: 516 is a wrong password, 396 a limit on a result
    that this login's first statements reach."""
    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        found = re.search(r"\bCode: (\d{1,5})\b", str(cause))
        if found is not None:
            return int(found.group(1))
        cause = cause.__cause__ or cause.__context__
    return None


def _setting_the_login_cannot_send(error: BaseException) -> str | None:
    """Which of ``WHOLE_ANSWERS`` the server refused to take from this login, if that is the error.

    The server names the setting (codes 164 ``READONLY`` and 452 ``SETTING_CONSTRAINT_VIOLATION``,
    the same text on 24.8 and 26.9). Only a name this adapter itself sends comes back, so nothing
    of the server's text or the URL reaches the message built from it.
    """
    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        found = _SETTING_REFUSED.search(str(cause))
        if found is not None:
            name = found.group(1) or found.group(2)
            return name if name in WHOLE_ANSWERS else None
        cause = cause.__cause__ or cause.__context__
    return None


MIN_CLICKHOUSE_CONNECT = "1.7.2"


def _require_driver_version(installed: str) -> None:
    parts = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\.post\d+)?", installed)
    if parts is None or tuple(int(part) for part in parts.groups()) < tuple(
        int(part) for part in MIN_CLICKHOUSE_CONNECT.split(".")
    ):
        raise EngineError(
            f"ClickHouse requires stable clickhouse-connect >= {MIN_CLICKHOUSE_CONNECT}; "
            f"installed {installed}. Older drivers do not meet the timestamp and structured "
            "error-code contract. Install the SDK clickhouse extra in this environment."
        )


MAX_CA_BYTES = 1024 * 1024


def _ca_context(path: str | None) -> ssl.SSLContext | None:
    """Read and qualify private per-client trust before creating any driver connection."""
    if path is None:
        return None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_CA_BYTES:
                raise ValueError("CA must be a bounded regular file")
            pieces: list[bytes] = []
            size = 0
            while size <= MAX_CA_BYTES:
                piece = os.read(fd, min(65536, MAX_CA_BYTES + 1 - size))
                if not piece:
                    break
                pieces.append(piece)
                size += len(piece)
            payload = b"".join(pieces)
        finally:
            os.close(fd)
        if not payload or len(payload) > MAX_CA_BYTES:
            raise ValueError("CA must be nonempty and at most 1 MiB")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=payload.decode("ascii"))
        if not context.cert_store_stats()["x509"]:
            raise ValueError("empty CA store")
        return context
    except (OSError, ValueError, UnicodeError):
        raise EngineError(
            "ClickHouse CA file must contain readable valid PEM certificates within 1 MiB"
        ) from None


def _connect_client(parameters: ConnectionParameters) -> Any:
    from clickhouse_connect.driver.httpclient import HttpClient
    from clickhouse_connect.driver.query import TzSource
    from urllib3 import Timeout

    context = _ca_context(parameters.ca_cert)

    class GuardedHttpClient(HttpClient):
        def _init_common_settings(self, tz_source: TzSource) -> None:
            # HttpClient calls this after constructing its native pool/backend and before the
            # initial version/settings exchange. Change only this client's pool reference.
            try:
                from clickhouse_connect.driver.httputil import (
                    default_pool_manager,
                    get_pool_manager,
                )

                if not self._owns_pool_manager and self.http is default_pool_manager():
                    # The shared pool handed a new client a connection another client had left
                    # idle, which the server could be closing as the request went out. A pool of
                    # this client's own, from the driver's factory with its defaults, which the
                    # driver closes with the client.
                    self.http = get_pool_manager()
                    self._owns_pool_manager = True
                    self._backend.owns_pool_manager = True
                self.http = cast(Any, _NoReplayTransport(self.http, owned=self._owns_pool_manager))
                self.timeout = Timeout(
                    connect=parameters.connect_timeout, read=parameters.send_receive_timeout
                )
                if context is not None:
                    if not self._owns_pool_manager:
                        raise EngineError("The driver did not create an isolated CA pool")
                    # The native factory owns this pool; pin the already validated CA bytes so
                    # later sockets do not reread a changed path. Never alter the shared pool.
                    pool_options = self.http.connection_pool_kw
                    pool_options["ssl_context"] = context
                    pool_options.pop("ca_certs", None)
                super()._init_common_settings(tz_source)
            except BaseException as exc:
                try:
                    self.close()
                except BaseException:
                    exc.add_note("ClickHouse client cleanup also failed after startup.")
                raise

    # Driver 1.7.2 coerces timeout inputs to integers before constructing its backend. Positive
    # placeholders permit construction; the scoped hook installs the exact requested fractions
    # before I/O. The URI itself is never reparsed or used as an arbitrary kwargs channel.
    host = f"[{parameters.host}]" if ":" in parameters.host else parameters.host
    return GuardedHttpClient(
        interface=parameters.interface,
        host=host,
        port=parameters.port,
        username=parameters.username,
        password=parameters.password,
        database=parameters.database,
        verify=True,
        ca_cert=parameters.ca_cert,
        query_retries=0,
        connect_timeout=math.ceil(parameters.connect_timeout),
        send_receive_timeout=math.ceil(parameters.send_receive_timeout),
    )


_UNREAD: Final = object()
"""A connection whose server range has not been read yet; ``None`` is a range read as whole."""


_NIL_UUID: Final = "00000000-0000-0000-0000-000000000000"


class ClickHouseEngine:
    """A thin adapter over clickhouse-connect. Executes decisions, makes none."""

    dialect = "clickhouse"

    def __init__(self, dsn: str) -> None:
        self._connection = parse_dsn(dsn)
        try:
            import clickhouse_connect  # noqa: F401 -- validate the optional driver extra
        except ImportError as exc:  # pragma: no cover - depends on the install extra
            raise EngineError(
                "the ClickHouse adapter needs the 'clickhouse' extra: "
                "pip install 'smart-data-engine-sdk[clickhouse]'. "
                "The core library has no dependencies, because it goes into your application and "
                "every dependency here would be one you inherit."
            ) from exc
        _require_driver_version(version("clickhouse-connect"))
        self._dsn = dsn
        self._client: Any = None
        self._range: TemporalRange | object | None = _UNREAD
        self._usage = UsageGate()

    # --- connection ------------------------------------------------------------------------

    @guarded
    def connect(self) -> None:
        """Open the client, with a bound on how long that may take.

        Same measurement as the PostgreSQL adapter, and the same absence: a host that accepts the
        connection and never answers hung for as long as the test would wait. Here the reason is
        one layer up - the TCP connect succeeds, so ``connect_timeout`` never fires, and what is
        left is ``send_receive_timeout``, whose driver default is 300 seconds.

        Both are transport timers, with distinct defaults for opening and the initial exchange.
        Exact caller-supplied seconds survive the driver's integer constructor coercion. Socket
        inactivity is not an absolute query deadline: progress received from a long-running query
        can keep that exchange alive under the driver's existing transport behavior.
        """
        if self._client is None:
            try:
                self._client = _connect_client(self._connection)
            except EngineError as exc:
                raise EngineError("could not connect to ClickHouse: " + str(exc)) from None
            except Exception as exc:
                fixed = _setting_the_login_cannot_send(exc)
                if fixed is not None:
                    raise EngineError(
                        f"this ClickHouse login's {fixed} is not {WHOLE_ANSWERS[fixed]!r} and the "
                        f"login may not change it, so the server could end its answers early "
                        f"without an error. This library sends {fixed}={WHOLE_ANSWERS[fixed]!r} "
                        f"with every statement and the server refused that: set it so for the "
                        f"login, or let the login change it"
                    ) from None
                # Driver/parser exceptions may echo URL, credentials or server content, so only
                # their classes are named, and the server's error code, which is a number. The
                # connection error conveys no proof of rollback and never weakens TLS to retry.
                code = _server_code(exc)
                raise EngineError(
                    "could not connect to ClickHouse with the configured transport "
                    f"({_causes(exc)}{'' if code is None else f'; ClickHouse error code {code}'})"
                ) from None

    @guarded
    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
        # A server may be upgraded between two connections, and its range with it.
        self._range = _UNREAD

    def whole_answers(self) -> None:
        """What the local operator asks of each adapter it is given, and here there is nothing to
        switch on: every statement of this adapter, an application's too, already says that a
        limit is an error and that no limit or filter of the profile's applies
        (``WHOLE_ANSWERS``). A row policy is another matter, which no setting turns into an error:
        the operator refuses a table that has one (``NativeOperator.identity``).
        """

    def __enter__(self) -> ClickHouseEngine:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def _cx(self) -> Any:
        if self._client is None:
            raise EngineError("not connected; call connect() first")
        return self._client

    @property
    @guarded
    def temporal_range(self) -> TemporalRange | None:
        """The days and instants this server holds, or ``None`` for the contract's whole range.

        Read from the server once per connection (:data:`sde.temporal_range.RANGE_SQL`): ClickHouse
        24.8 holds ``Date32`` and ``DateTime64`` from 1900-01-01 to 2299-12-31 and moves a value
        outside to the nearer end without an error, and 26.9 holds the whole range. A session
        refuses a row outside it before writing (format contract section 8b).
        """
        if self._range is _UNREAD:
            try:
                answer = self._cx.query(RANGE_SQL).result_rows[0]
            except EngineError:
                raise
            except Exception as exc:
                raise EngineError(f"could not read this server's date range: {exc}") from exc
            self._range = from_engine_text(*(str(part) for part in answer))
        return cast("TemporalRange | None", self._range)

    def write_fence(self, table: str, *, project_id: str) -> WriteFence:
        """DDL capability; use a dedicated connection separate from application traffic."""
        return WriteFence(ClickHouseFences(self._cx), table, project_id=project_id)

    # --- schema ----------------------------------------------------------------------------

    @guarded
    def ensure_schema(
        self, layout: PhysicalLayout, *, keys: Mapping[str, Sequence[str]]
    ) -> tuple[PhysicalFinding, ...]:
        """Create what is missing, change nothing that exists.

        `ORDER BY` is the declared key, in declared order. That order is positional and carries
        meaning: it decides which prefixes of the key can prune granules, so sorting it would
        change the physical performance of the table while leaving the map looking identical.

        Data-skipping indexes, when a layout declares them (map contract 5), are part of the
        `CREATE TABLE` statement: `IF NOT EXISTS` never adds one to a table that already exists.

        Returns how existing tables differ from the declared physical design - sort key, partition,
        indexes - without refusing: the caller decides whether a difference is a refusal (a person
        provisioning a map) or a report (a running session). Columns and types still refuse here.
        """
        statements = schema_statements(layout, keys=keys, dialect=self.dialect)

        for statement in statements:
            try:
                self._cx.command(statement)
            except Exception as exc:
                raise EngineError(f"schema statement failed: {statement}: {exc}") from exc
        log("sde.schema.applied", engine=self.dialect, statements=len(statements))
        self._verify_schema(layout)
        return self._physical_findings(layout, keys)

    @guarded
    def ensure_copy(
        self,
        layout: PhysicalLayout,
        *,
        keys: Mapping[str, Sequence[str]],
        project_id: str,
        group: str,
    ) -> tuple[PhysicalFinding, ...]:
        """A copy's tables: created here and marked, or found with the mark they were made with.

        Each table's mark is :func:`sde.ownership.copy_marker` of the project, the group and the
        table; a staging's mark on the copy it named is the copy's too. A table that is not
        there is created by one ``CREATE TABLE`` without ``IF NOT EXISTS``, whose ``COMMENT`` is
        the mark, so no moment holds the table without it. A table that is there is this copy's
        only if it carries its mark; one without it is refused before anything is written to it
        (format contract §7r). Then what :meth:`ensure_schema` does.
        """
        for entity, table in sorted(layout.tables.items()):
            found = self._mark(table)
            if found is None:
                one = replace(layout, tables={entity: table})
                (create,) = copy_statements(
                    one, keys=keys, dialect=self.dialect, project_id=project_id, group=group
                )
                try:
                    self._cx.command(create)
                except Exception as exc:
                    if "already exists" not in str(exc).lower():
                        raise EngineError(
                            f"creating the copy's table {table!r} failed: {exc}"
                        ) from exc
                found = self._mark(table)
            if found is None or not owned_copy_marker(project_id, group, table, found[1]):
                raise MigrationRefused(copy_refusal(table, None if found is None else found[1]))
        return self.ensure_schema(layout, keys=keys)

    @guarded
    def table_facts(
        self, tables: Sequence[str]
    ) -> dict[str, tuple[frozenset[tuple[str, ...]], str | None]]:
        """Each name's table as this connection's statements reach it: its identity and its mark.

        For the check of a map's tables (format contract §7r): a copy's table carries its own
        mark, a source carries no copy's, and no two names of the map reach one table - two engine
        names bound to one database included, which only the identities can tell. One look-up of
        the catalogue for all the names; a name that reaches no table has no keys and no mark.
        """
        names = sorted(set(tables))
        found: dict[str, tuple[frozenset[tuple[str, ...]], str | None]] = {
            name: (frozenset(), None) for name in names
        }
        if not names:
            return found
        server, database, database_name = (
            str(value)
            for value in self._cx.query(
                "SELECT toString(serverUUID()), toString(uuid), name FROM system.databases "
                "WHERE name = currentDatabase()"
            ).result_rows[0]
        )
        rows = self._cx.query(
            "SELECT name, toString(uuid), comment FROM system.tables "
            "WHERE database = currentDatabase() AND has({names:Array(String)}, name)",
            parameters={"names": names},
        ).result_rows
        for name, uuid, comment in rows:
            # A database that is not Atomic gives every table the nil uuid: there the name is it.
            key = str(uuid) if str(uuid) != _NIL_UUID else f"{database_name}.{name}"
            found[str(name)] = (
                frozenset({("clickhouse", server, database, key)}),
                str(comment) or None,
            )
        return found

    def _mark(self, table: str) -> tuple[str, str] | None:
        """A table's uuid and its comment (empty when it has none), or ``None`` without a table."""
        rows = self._cx.query(
            "SELECT toString(uuid), comment FROM system.tables "
            "WHERE database = currentDatabase() AND name = {table:String}",
            parameters={"table": table},
        ).result_rows
        if not rows:
            return None
        return str(rows[0][0]), str(rows[0][1])

    @guarded
    def validate_schema(
        self, layout: PhysicalLayout, *, keys: Mapping[str, Sequence[str]] | None = None
    ) -> tuple[PhysicalFinding, ...]:
        """Check the existing physical columns without issuing DDL; report the physical design."""
        self._verify_schema(layout)
        return () if keys is None else self._physical_findings(layout, keys)

    @guarded
    def catalogue(self, tables: Sequence[str]) -> ClickHouseCatalogue | None:
        """One read of the catalogue for ``tables``, for the check of a session's write
        generations (format contract §7c): what it checks of each - its columns, its sort and
        partition keys, its write fence - in three statements whatever their number, where a check
        by table sent five a table. A value the check holds for one call and this adapter never
        keeps: any other read here asks the engine again.

        Three statements, and a fourth once a layout declares an index (``skipping_indices``).
        None when the server refuses a statement of the read for itself - a login whose profile
        limits the rows of an answer, a table whose definition ``formatQuery`` cannot parse: the
        check then reads table by table, and the refusal meets it where it met it. A transport that
        fails, or a statement cancelled (code 394), raises as the first statement of the check by
        table raised it."""
        names = sorted(set(tables))
        try:
            database = self._cx.query(
                "SELECT engine FROM system.databases WHERE name = currentDatabase()"
            ).result_rows
            described = self._cx.query(
                "SELECT name, toString(uuid), engine, formatQuery(create_table_query), "
                "sorting_key, partition_key FROM system.tables "
                "WHERE database = currentDatabase() AND has({names:Array(String)}, name)",
                parameters={"names": names},
            ).result_rows
            columns = self._cx.query(
                "SELECT table, name, type, default_kind, default_expression FROM system.columns "
                "WHERE database = currentDatabase() AND has({names:Array(String)}, table)",
                parameters={"names": names},
            ).result_rows
        except Exception as exc:
            if _refused_for_itself(exc):
                return None
            raise
        by_table: dict[str, list[tuple[str, str, str, str]]] = {}
        for table, name, kind, default_kind, default_expression in columns:
            by_table.setdefault(str(table), []).append(
                (str(name), str(kind), str(default_kind), str(default_expression))
            )
        return ClickHouseCatalogue(
            engine=self,
            names=frozenset(names),
            database=tuple(tuple(row) for row in database),
            tables={str(row[0]): tuple(row[1:]) for row in described},
            columns=by_table,
        )

    # The read of the catalogue this class declares, for the methods it declares it for
    # (sde.generation._catalogue_reader): a subclass does not inherit it, and a method patched on
    # the class is not one of these.
    _READS_ITS_CATALOGUE = (catalogue, validate_schema, write_fence)

    def _physical_findings(
        self,
        layout: PhysicalLayout,
        keys: Mapping[str, Sequence[str]],
        catalogue: ClickHouseCatalogue | None = None,
    ) -> tuple[PhysicalFinding, ...]:
        """Sort key, partition and data-skipping indexes as the catalogue reports them.

        The catalogue formats expressions, so they are parsed into names rather than compared as
        strings we predict (:func:`sde.physical.parse_identifier_list`). A key or partition the
        parser does not understand is reported as it stands - an expression we cannot read is not
        evidence that the table matches.
        """
        declared = declared_tables(layout, keys)
        if not declared:
            return ()
        tables = [entry.table for entry in declared]
        if catalogue is not None and catalogue.names >= set(tables):
            described = [
                (name, row[3], row[4]) for name, row in catalogue.tables.items() if name in tables
            ]
        else:
            described = self._cx.query(
                "SELECT name, sorting_key, partition_key FROM system.tables "
                "WHERE database = currentDatabase() AND name IN %(tables)s",
                parameters={"tables": tables},
            ).result_rows
        keys_found = {str(name): (str(sort), str(part)) for name, sort, part in described}
        present: dict[str, dict[str, tuple[str, str, int]]] = {}
        unreadable = ""
        indexed = sorted(entry.table for entry in declared if entry.indexes)
        # Read only when something is declared. `system.tables` and `system.columns` are filtered
        # by the login's own table privileges, so a restricted runtime login reads them without a
        # grant; `system.data_skipping_indices` needs an explicit one (measured, 24.8: code 497).
        # Reading it for every table would have made every session of an existing deployment
        # fail to start after an upgrade, for a check about performance.
        if indexed:
            try:
                read = (
                    catalogue.skipping_indices()
                    if catalogue is not None and catalogue.names >= set(indexed)
                    else None
                )
                if read is not None:
                    index_rows: Sequence[Any] = [row for row in read if row[0] in indexed]
                else:
                    index_rows = self._cx.query(
                        "SELECT table, name, type_full, expr, granularity "
                        "FROM system.data_skipping_indices "
                        "WHERE database = currentDatabase() AND table IN %(tables)s",
                        parameters={"tables": indexed},
                    ).result_rows
            except Exception as exc:
                if getattr(exc, "code", None) != 497:
                    raise
                # Unverified, not matching: a running session reports this and goes on; a person
                # provisioning refuses on it, because "could not look" is not "looked and agreed".
                unreadable = (
                    "unverified: this login cannot read system.data_skipping_indices "
                    "(GRANT SELECT ON system.data_skipping_indices to verify it)"
                )
                index_rows = []
            for table_name, index_name, type_full, expr, granularity in index_rows:
                present.setdefault(str(table_name), {})[str(index_name)] = (
                    str(type_full),
                    str(expr),
                    int(granularity),
                )
        findings: list[PhysicalFinding] = []
        for entry in declared:
            if entry.table not in keys_found:
                continue  # _verify_schema has already refused a missing table
            sorting, partition = keys_found[entry.table]
            try:
                found_key: tuple[str, ...] | str = parse_identifier_list(sorting)
            except ValueError:
                found_key = repr(sorting)
            if found_key != entry.key:
                findings.append(
                    PhysicalFinding(entry.table, "sort key", repr(list(entry.key)), str(found_key))
                )
            try:
                found_partition: tuple[str, str] | str | None = parse_partition_key(partition)
            except ValueError:
                found_partition = repr(partition)
            if found_partition != entry.partition:
                findings.append(
                    PhysicalFinding(
                        entry.table, "partition", str(entry.partition), str(found_partition)
                    )
                )
            for index in entry.indexes:
                got = present.get(entry.table, {}).get(index.name)
                wanted = (
                    f"{index.type_full} on {list(index.columns)} granularity {index.granularity}"
                )
                if got is None:
                    findings.append(
                        PhysicalFinding(
                            entry.table, f"index {index.name}", wanted, unreadable or "absent"
                        )
                    )
                    continue
                type_full, expr, granularity = got
                try:
                    columns: tuple[str, ...] | str = parse_identifier_list(expr)
                except ValueError:
                    columns = repr(expr)
                if (
                    type_full != index.type_full
                    or columns != index.columns
                    or granularity != index.granularity
                ):
                    findings.append(
                        PhysicalFinding(
                            entry.table,
                            f"index {index.name}",
                            wanted,
                            f"{type_full} on {columns} granularity {granularity}",
                        )
                    )
        return tuple(findings)

    def _verify_schema(
        self, layout: PhysicalLayout, catalogue: ClickHouseCatalogue | None = None
    ) -> None:
        """The same check as the PostgreSQL adapter, for the same reason.

        `CREATE TABLE IF NOT EXISTS` keeps whatever table is already there, so a leftover from an
        older map is accepted in silence and the first insert fails naming a column rather than
        the cause. Missing columns are refused, extra ones are logged: a client may have added one
        outside SDE and the map has no opinion about it.

        **Types too, and here they need no normalising at all.** Measured against every type this
        library renders: `system.columns.type` returns the exact string we wrote, down to the space
        in `Decimal(12, 2)` and the quotes in `DateTime64(6, 'UTC')`. So the comparison is literal,
        and it is literal on purpose - a renderer that started emitting a different spelling of the
        same type would fail this check, which is the right way round for a document we sign.
        """
        expected = {
            table: dict(layout.columns.get(entity, {}))
            for entity, table in sorted(layout.tables.items())
        }
        if not expected:
            return

        if catalogue is not None and catalogue.names >= set(expected):
            rows: Sequence[Any] = [
                (table, name, kind)
                for table in sorted(expected)
                for name, kind, _, _ in catalogue.columns.get(table, [])
            ]
        else:
            rows = self._cx.query(
                "SELECT table, name, type FROM system.columns "
                "WHERE database = currentDatabase() AND table IN %(tables)s",
                parameters={"tables": sorted(expected)},
            ).result_rows
        found: dict[str, dict[str, str]] = {}
        for table_name, column_name, column_type in rows:
            found.setdefault(str(table_name), {})[str(column_name)] = str(column_type)

        for table, columns in sorted(expected.items()):
            actual = found.get(table)
            if actual is None:
                raise EngineError(
                    f"{table!r} does not exist after applying the schema. The statement reported "
                    f"success, so this is a permissions or database-selection problem rather "
                    f"than a bad map."
                )
            missing = sorted(set(columns) - set(actual))
            if missing:
                raise EngineError(
                    f"{table!r} already existed with a different shape: the map needs "
                    f"{missing} and the table has {sorted(actual)}. `CREATE TABLE IF NOT "
                    f"EXISTS` keeps whatever "
                    f"is there, so this table came from somewhere else. Refusing here rather than "
                    f"at the first insert, which would fail in your request path with an error "
                    f"naming a column and not the cause."
                )
            for column, declared in sorted(columns.items()):
                reported = actual[column]
                if reported == declared:
                    continue
                raise EngineError(
                    f"{table}.{column} is {reported!r} and this map declares it {declared!r}. "
                    f"`CREATE TABLE IF NOT EXISTS` keeps a table of that name whatever shape it "
                    f"is in, and this library never alters a column's type - so the table came "
                    f"from somewhere else, or from a map that rendered this column differently. "
                    f"Refusing rather than writing into it: with a timestamp the difference is "
                    f"usually precision, and a write that succeeds and comes back rounded is "
                    f"worse than one that fails."
                )
            # The generation column is the library's own, added by provisioning for a map with
            # write generations: naming it fired the event on every start of such a deployment.
            extra = sorted(set(actual) - set(columns) - {EPOCH_COLUMN})
            if extra:
                log("sde.schema.extra_columns", table=table, columns=extra)


    # --- data ------------------------------------------------------------------------------

    @guarded
    def explain_plan(self, sql: str) -> QueryPlan:
        """Plan an analyst's query without running it, with ``readonly=1`` on every statement.

        Requirement 19.4. Four questions to the server, all under ``readonly=1`` - which ClickHouse
        refuses a mutation under (code 164) and which leaves the rest working, both halves
        measured, because a write protection that also blocked the measurement would be one nobody
        would keep switched on.

        The plan tree, ``EXPLAIN ESTIMATE`` for the numbers, ``EXPLAIN QUERY TREE`` for the table
        names, and ``system.tables`` for each table's engine.

        **The third question exists because of a measurement that broke the obvious design.** The
        table names came from ``EXPLAIN ESTIMATE`` first, and for ``SELECT count() FROM t`` that
        returns **no rows at all** - ClickHouse answers a trivial count from part metadata and
        reads nothing, so there is no table in the estimate. That is precisely the query where
        9.7's hazard is worst: a count over a ``ReplacingMergeTree`` without ``FINAL`` returns the
        uncollapsed number. So the one query that most needs the warning was the one the estimate
        could not see. ``EXPLAIN QUERY TREE`` names every table in the join tree whatever the read
        optimisation does.
        """
        settings = {"readonly": 1}
        # Read it back. Same reason as the PostgreSQL side: without this, dropping the setting
        # changes nothing observable - nothing EXPLAIN does would write - so the guard would be
        # unverifiable and its removal silent.
        confirmed = self._cx.query("SELECT getSetting('readonly')", settings=settings)
        answer = confirmed.result_rows[0][0] if confirmed.result_rows else None
        if int(answer or 0) < 1:
            raise EngineError(
                f"this server would not accept readonly=1 for planning: getSetting('readonly') "
                f"came back {answer!r}. Refusing to plan anything: requirement 19.2 keeps this "
                f"product out of the data path, and readonly=1 is the whole of what stops a "
                f"statement here from writing - measured, it refuses a mutation with code 164 and "
                f"still answers EXPLAIN ESTIMATE."
            )
        try:
            tree = self._cx.query(f"EXPLAIN {sql}", settings=settings)
            plan = tuple(str(row[0]) for row in tree.result_rows)
            estimate = self._cx.query(f"EXPLAIN ESTIMATE {sql}", settings=settings)
        except Exception as exc:
            raise QueryPlanRefused(
                f"{self.dialect} would not plan this query: {exc} Nothing was executed. This is "
                f"what validating against a live engine means: the control plane checked the query "
                f"against the schema it authored, and this is the schema that exists."
            ) from exc

        columns = list(estimate.column_names)
        rows = [dict(zip(columns, row, strict=False)) for row in estimate.result_rows]
        values: dict[str, str] = {}
        for name in ("parts", "rows", "marks"):
            if name in columns:
                values[name] = str(sum(int(row.get(name) or 0) for row in rows))
        values["tables"] = str(len(rows))

        named = self._tables_in(sql, settings=settings) or [
            # The estimate's own names, as a fallback for a server whose analyzer does not answer
            # EXPLAIN QUERY TREE. Both parts come from the answer rather than from this
            # connection's default database: a query can read a table elsewhere, and the default
            # would name the wrong one quietly, because system.tables would simply find nothing.
            (str(row.get("table", "")), str(row.get("database", "")))
            for row in rows
            if row.get("table") and row.get("database")
        ]
        engines: list[tuple[str, str]] = []
        for table, database in named:
            try:
                answer = self._cx.query(
                    "SELECT engine FROM system.tables WHERE database = {db:String} "
                    "AND name = {tb:String}",
                    parameters={"db": database, "tb": table},
                    settings=settings,
                )
            except Exception:  # pragma: no cover - a client without system.tables access
                # Not fatal and not silent: the plan is still worth having, and the finding this
                # would have produced is a property of the table rather than of the query, so its
                # absence costs a warning rather than a guarantee.
                continue
            for row in answer.result_rows:
                engines.append((table, str(row[0])))

        return QueryPlan(
            engine=self.dialect,
            dialect=self.dialect,
            plan=plan or ("(the engine returned an empty plan)",),
            cost=Cost(
                units="parts, rows and marks to read",
                basis=(
                    "real counts rather than arbitrary units, and coarse below one granule: a "
                    "mark covers 8192 rows by default, so a small table reports every row and one "
                    "mark whether or not the key filter prunes anything - measured on a "
                    "thousand-row table. The figures are what the primary key can rule out before "
                    "reading, so they move when the query filters on a key prefix and not when it "
                    "filters on anything else. Zero across the board means the engine reads "
                    "nothing at all: a trivial count() is answered from part metadata, and the "
                    "estimate correctly reports no rows read - which is not the same as a query "
                    "that returns nothing."
                ),
                values=values,
            ),
            findings=replacing_merge_tree_finding(engines),
            read_only_enforced=(
                "every statement sent with readonly=1. ClickHouse refuses a mutation under it "
                "(code 164, READONLY) and still answers EXPLAIN ESTIMATE - both measured. There "
                "is no transaction here to roll back, which is the same absence transaction() "
                "refuses rather than pretends about."
            ),
        )

    def _tables_in(self, sql: str, *, settings: Mapping[str, Any]) -> list[tuple[str, str]]:
        """Every table the query reads, from the analyzer's own tree. ``(table, database)`` pairs.

        A regex over ``EXPLAIN QUERY TREE`` output, which is the engine's own rendering and could
        change between versions. The cost of that is a **missing** warning rather than a wrong one:
        the finding this feeds is a property of a table, so losing it costs an analyst a sentence
        and costs no guarantee. Worth having anyway, because the alternative loses it for the one
        query where it matters most - see :meth:`explain_plan`.
        """
        import re

        try:
            tree = self._cx.query(f"EXPLAIN QUERY TREE {sql}", settings=dict(settings))
        except Exception as exc:
            # No pragma here any more, and that is the point. The marker that used to say "no test
            # comes here" sat one line above a log() call whose event name was missing from the
            # vocabulary, and log() raised on an unknown name - so the graceful path was the one
            # that crashed, in the client's process, on an older server.
            log("sde.explain.no_query_tree", reason=str(exc)[:120])
            return []
        found: list[tuple[str, str]] = []
        for row in tree.result_rows:
            for match in re.finditer(r"table_name:\s*(\S+)", str(row[0])):
                qualified = match.group(1)
                database, _, table = qualified.rpartition(".")
                if table and (table, database) not in found:
                    found.append((table, database))
        return found

    @guarded
    def insert(self, table: str, values: Mapping[str, Any]) -> None:
        if not values:
            raise EngineError("nothing to insert")
        cols = sorted(values)
        row = [_as_utc(values[c]) for c in cols]
        try:
            self._cx.insert(_quote(table), [row], column_names=cols)
        except Exception as exc:
            # Surfaced, not swallowed and not rerouted, as in the PostgreSQL adapter. A write that
            # did not happen is not our internal problem to absorb.
            log("sde.write.failed", table=table, error=type(exc).__name__)
            raise EngineError(f"insert into {table} failed: {exc}") from exc

    @guarded
    def insert_many(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """One native batch; no promise of cross-block transactional atomicity."""
        cols = batch_columns(rows)
        if not cols:
            return
        data = [[_as_utc(row[c]) for c in cols] for row in rows]
        try:
            self._cx.insert(_quote(table), data, column_names=cols)
        except Exception as exc:
            log("sde.write.failed", table=table, error=type(exc).__name__)
            raise EngineError(f"batch insert into {table} failed: {exc}") from exc

    @guarded
    def storage_sizes(self, tables: Sequence[str]) -> dict[str, tuple[int, int]]:
        """Each table's bytes and its secondary index bytes, from active parts. Numbers only.

        One statement: ``system.tables`` says which of the names exist - readable by a runtime
        login without any grant, and only for its own tables - and ``system.parts`` what their
        active parts occupy, which needs the column grant in :data:`STORAGE_COLUMNS`. An empty
        table has no parts and reads 0 bytes; a missing one is absent from the answer, because a
        missing table is not an empty one.
        """
        if not tables:
            return {}
        sql = (
            "SELECT t.name, sum(p.bytes_on_disk), "
            "sum(p.secondary_indices_compressed_bytes + p.secondary_indices_marks_bytes) "
            "FROM system.tables AS t LEFT JOIN ("
            "SELECT table, bytes_on_disk, secondary_indices_compressed_bytes, "
            "secondary_indices_marks_bytes FROM system.parts "
            "WHERE active AND database = currentDatabase()"
            ") AS p ON p.table = t.name "
            "WHERE t.database = currentDatabase() AND t.name IN {tables:Array(String)} "
            "GROUP BY t.name"
        )
        try:
            rows = self._cx.query(
                sql, parameters={"tables": list(tables)}, settings={"join_use_nulls": 0}
            ).result_rows
        except Exception as exc:
            raise EngineError(f"storage sizes could not be read: {exc}") from exc
        return {str(name): (int(total), int(secondary)) for name, total, secondary in rows}

    @guarded
    def get(self, table: str, key: Mapping[str, Any]) -> dict[str, Any] | None:
        """One row by key, with `FINAL` so a superseded row is never returned.

        Without `FINAL` a key that has been saved twice returns whichever duplicate the scan
        reaches first until a merge happens - which is to say, nondeterministically the old value.
        Paying for `FINAL` on a point read is the cheaper half of that trade.
        """
        parameters: dict[str, Any] = {}
        where = " AND ".join(
            f"{_quote(column)} = {_query_parameter(f'key_{index}', key[column], parameters)}"
            for index, column in enumerate(sorted(key))
        )
        sql = f"SELECT * FROM {_quote(table)} FINAL WHERE {where} LIMIT 1"
        try:
            result = self._cx.query(sql, parameters=parameters)
        except Exception as exc:
            raise EngineError(f"select from {table} failed: {exc}") from exc
        if not result.result_rows:
            return None
        return _row(result.column_names, result.column_types, result.result_rows[0])

    # --- rollback protection ------------------------------------------------------------------
    #
    # Append-only and `max()`, which is what makes this identical in both engines: no key to
    # enforce, no row to update, nothing for this engine's lack of a unique constraint to spoil.

    @guarded
    def map_watermark(self) -> int | None:
        """The highest map version applied against this engine, creating the table if missing.

        A plain `MergeTree` is right here, and it is the one place in this adapter where that is
        true without qualification: the table is append-only by design and the answer is an
        aggregate, so there are no duplicates to collapse and no reason to pay for `FINAL`.
        """
        try:
            existing = self._cx.query(f"EXISTS TABLE {_quote(WATERMARK_TABLE)}").result_rows
            if not existing or existing[0][0] not in (0, 1):
                raise EngineError("watermark catalog lookup returned no presence result")
            if existing[0][0] == 0:
                self._cx.command(
                    f"CREATE TABLE IF NOT EXISTS {_quote(WATERMARK_TABLE)} ("
                    f"{_quote('map_version')} Int64, "
                    f"{_quote('model_version')} String, "
                    f"{_quote('seen_at')} DateTime64(3, 'UTC') DEFAULT now64(3, 'UTC')) "
                    f"ENGINE = MergeTree ORDER BY ({_quote('map_version')})"
                )
            result = self._cx.query(
                f"SELECT max({_quote('map_version')}) FROM {_quote(WATERMARK_TABLE)}"
            )
        except Exception as exc:
            raise EngineError(f"reading {WATERMARK_TABLE} failed: {exc}") from exc
        if not result.result_rows or result.result_rows[0][0] is None:
            return None
        highest = int(result.result_rows[0][0])
        # An empty MergeTree answers max() with 0 rather than with null, so zero here means either
        # "no map has been applied" or "map version 0 has been". Map version 0 is what this library
        # reads when a hand-written map omits the field, and a hand-written map is unsigned - so it
        # never reaches this path. Reported as absent, which is the honest reading of the two.
        return highest if highest > 0 else None

    @guarded
    def record_map_version(self, version: int, *, model_version: str) -> None:
        try:
            self._cx.insert(
                WATERMARK_TABLE,
                [[version, model_version]],
                column_names=["map_version", "model_version"],
            )
        except Exception as exc:
            raise EngineError(
                f"recording a map version in {WATERMARK_TABLE} failed: {exc}"
            ) from exc

    @guarded
    def select_rows(self, table: str, plan: ReadPlan) -> list[dict[str, Any]]:
        parameters: dict[str, Any] = {}
        def parameter(value: Any) -> str:
            return _query_parameter(f"read_{len(parameters)}", value, parameters)
        statement = read_sql(table, plan, dialect=self.dialect, parameter=parameter)
        try:
            result = self._cx.query(statement, parameters=parameters)
            rows = [_row(result.column_names, result.column_types, row)
                    for row in result.result_rows]
            for row in rows:
                for column in plan.columns:
                    value = row[column.name]
                    if value is not None and column.type in ("timestamp", "timestamptz"):
                        instant = (
                            value.replace(tzinfo=_dt.UTC)
                            if value.tzinfo is None else value.astimezone(_dt.UTC)
                        )
                        row[column.name] = (
                            instant.replace(tzinfo=None) if column.type == "timestamp" else instant
                        )
            return [read_row(plan.columns, row) for row in rows]
        except Exception as exc:
            raise EngineError(f"logical scan of {table} failed: {exc}") from exc

    @guarded
    def count_rows(self, table: str, plan: ReadPlan) -> int:
        parameters: dict[str, Any] = {}
        def parameter(value: Any) -> str:
            return _query_parameter(f"read_{len(parameters)}", value, parameters)
        statement = read_sql(table, plan, dialect=self.dialect, parameter=parameter, count=True)
        try:
            result = self._cx.query(statement, parameters=parameters)
            if not result.result_rows:
                raise EngineError("count query returned no result")
            return int(result.result_rows[0][0])
        except Exception as exc:
            raise EngineError(f"logical count of {table} failed: {exc}") from exc

    @guarded
    def summarize_rows(
        self, table: str, plan: ReadPlan, column: ReadColumn,
    ) -> Mapping[str, Any]:
        parameters: dict[str, Any] = {}
        def parameter(value: Any) -> str:
            return _query_parameter(f"read_{len(parameters)}", value, parameters)
        statement = summary_sql(table, plan, column, dialect=self.dialect, parameter=parameter)
        try:
            result = self._cx.query(statement, parameters=parameters)
            if not result.result_rows:
                raise EngineError("summary query returned no result")
            return dict(zip(result.column_names, result.result_rows[0], strict=True))
        except Exception as exc:
            raise EngineError(f"logical summary of {table} failed: {exc}") from exc

    @guarded
    def range(
        self,
        table: str,
        column: str,
        *,
        low: Any = None,
        high: Any = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: dict[str, Any] = {}
        if low is not None:
            bound = _query_parameter("low", low, parameters)
            clauses.append(f"{_quote(column)} >= {bound}")
        if high is not None:
            bound = _query_parameter("high", high, parameters)
            clauses.append(f"{_quote(column)} < {bound}")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cap = ""
        if limit is not None:
            cap = " LIMIT %(limit)s"
            parameters["limit"] = int(limit)
        sql = f"SELECT * FROM {_quote(table)} FINAL{where} ORDER BY {_quote(column)}{cap}"
        try:
            result = self._cx.query(sql, parameters=parameters)
        except Exception as exc:
            raise EngineError(f"range select from {table} failed: {exc}") from exc
        return [_row(result.column_names, result.column_types, row) for row in result.result_rows]

    @guarded
    def count(self, table: str) -> int:
        """`FINAL` here too, so this counts entities rather than stored rows.

        The two differ between a save and the next merge. A count that drifts and then settles is
        worse than a slower count, because it makes a test flaky and a dashboard untrustworthy in
        the same way.
        """
        try:
            result = self._cx.query(f"SELECT count() FROM {_quote(table)} FINAL")
        except Exception as exc:
            raise EngineError(f"count on {table} failed: {exc}") from exc
        if not result.result_rows:
            # An empty table counts as one row holding 0. No row at all was measured twice, and
            # both times the table held rows: a statement cut off by time under ``break``, and a
            # profile's ``offset``. It was read as 0 until 14 November 2026.
            raise EngineError(f"count on {table} was answered no row at all")
        return int(result.result_rows[0][0])

    # --- migration ------------------------------------------------------------------------------
    #
    # `sde.migration.Migratable`, the same optional protocol the PostgreSQL adapter satisfies. Two
    # things are different here and neither is smoothed over: reads take `FINAL`, because a key
    # saved twice is an overwrite in this engine rather than an error, and `copy_in` has no
    # conflict clause to write - the collapse *is* the idempotence.

    @guarded
    def key_range(
        self,
        table: str,
        order: Sequence[str],
        *,
        after: Sequence[Any] | None = None,
        upto: Sequence[Any] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Rows in key order, strictly after one key and up to another inclusive, with `FINAL`.

        `FINAL` is what makes keyset pagination correct here rather than merely fast enough. Without
        it a key saved twice returns two rows until a merge happens, and the next page starts
        strictly after that key - so one of the duplicates is read and the other is not, which for a
        backfill means copying a row this engine considers superseded.
        """
        cols = key_columns(order, table)
        clauses: list[str] = []
        parameters: dict[str, Any] = {}
        tuple_expr = f"({', '.join(_quote(c) for c in cols)})"
        if after is not None:
            same_width(after, cols, "after")
            bound = [
                _query_parameter(f"after_{index}", value, parameters)
                for index, value in enumerate(after)
            ]
            clauses.append(f"{tuple_expr} > ({', '.join(bound)})")
        if upto is not None:
            same_width(upto, cols, "upto")
            bound = [
                _query_parameter(f"upto_{index}", value, parameters)
                for index, value in enumerate(upto)
            ]
            clauses.append(f"{tuple_expr} <= ({', '.join(bound)})")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cap = ""
        if limit is not None:
            cap = " LIMIT %(row_limit)s"
            parameters["row_limit"] = int(limit)
        sql = f"SELECT * FROM {_quote(table)} FINAL{where} ORDER BY {tuple_expr}{cap}"
        try:
            result = self._cx.query(sql, parameters=parameters)
        except Exception as exc:
            raise EngineError(f"key range select from {table} failed: {exc}") from exc
        return [_row(result.column_names, result.column_types, row) for row in result.result_rows]

    def key_stream(
        self,
        table: str,
        order: Sequence[str],
        *,
        chunk_rows: int,
        after: Sequence[Any] | None = None,
    ) -> Iterator[list[dict[str, Any]]]:
        """Every row in key order, with `FINAL`, as the chunks of one statement's answer. With
        ``after``, the rows strictly after that key: where a backfill that stopped goes on from.

        ``key_range`` with a limit is one statement a chunk, and under `FINAL` each of them merges
        the table's parts again from its starting key to find its 1000 rows: measured on 24.8 on a
        table of 900 000, from 8 ms near the table's end to 31 ms at its start, against 7 ms for a
        range bounded at both ends. The more rows after the starting key, the longer, so a table
        read whole in key order - a cutover's pass over its frozen source - cost more than in
        proportion to its size, and it was most of the pass: those 900 000 rows took 22 s by
        chunks and 1.6 s by one statement, which merges once.

        The stream holds a connection, and this adapter's lease, until it is read to its end or
        closed, so a caller that stops early closes it. The rows are the server's answer to one
        statement at one moment, which for a frozen table is the table.

        **The end of the stream is not proof of the end of the table.** A login whose settings cap
        a result and say ``break`` was answered the first part and no error: measured on 24.8,
        106 497 rows of 200 000 under ``max_result_rows = 50000``
        (``docs/qualification/cutover-repair``). Every statement of this adapter says ``throw``
        since (``WHOLE_ANSWERS``), so that login is answered the server's error. A read by chunks
        continues from the last key it was given; this has nothing to continue from, whatever
        ends it early, so a caller that needs every row still holds what it read to ``count``, as
        a cutover's pass does.
        """
        cols = key_columns(order, table)
        if chunk_rows < 1:
            raise EngineError(f"a key stream of {table} in chunks of {chunk_rows} rows has none")
        tuple_expr = f"({', '.join(_quote(c) for c in cols)})"
        parameters: dict[str, Any] = {}
        where = ""
        if after is not None:
            same_width(after, cols, "after")
            bound = [
                _query_parameter(f"after_{index}", value, parameters)
                for index, value in enumerate(after)
            ]
            where = f" WHERE {tuple_expr} > ({', '.join(bound)})"
        sql = f"SELECT * FROM {_quote(table)} FINAL{where} ORDER BY {tuple_expr}"
        with self._usage.operation():
            try:
                with self._cx.query_row_block_stream(sql, parameters=parameters) as blocks:
                    names = blocks.source.column_names
                    types = blocks.source.column_types
                    pending: list[dict[str, Any]] = []
                    for block in blocks:
                        for row in block:
                            pending.append(_row(names, types, row))
                            if len(pending) == chunk_rows:
                                yield pending
                                pending = []
                    if pending:
                        yield pending
            except Exception as exc:
                raise EngineError(f"key stream of {table} failed: {exc}") from exc

    @guarded
    def stamped_range(
        self,
        table: str,
        order: Sequence[str],
        *,
        epoch: int,
        after: Sequence[Any] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Rows that carry one write generation, in key order, strictly after one key, with `FINAL`.

        A table at a generation admits an insert of that generation only, and a changed row here
        is an inserted one, so the rows whose newest version carries an operation's own generation
        are the rows it wrote, and every other row is as it was before. A cutover reads its copy by
        this to compare what it repaired.
        """
        cols = key_columns(order, table)
        tuple_expr = f"({', '.join(_quote(c) for c in cols)})"
        parameters: dict[str, Any] = {"write_epoch": int(epoch)}
        clauses = [f"{_quote(EPOCH_COLUMN)} = %(write_epoch)s"]
        if after is not None:
            same_width(after, cols, "after")
            bound = [
                _query_parameter(f"after_{index}", value, parameters)
                for index, value in enumerate(after)
            ]
            clauses.append(f"{tuple_expr} > ({', '.join(bound)})")
        cap = ""
        if limit is not None:
            cap = " LIMIT %(row_limit)s"
            parameters["row_limit"] = int(limit)
        sql = (
            f"SELECT * FROM {_quote(table)} FINAL WHERE {' AND '.join(clauses)} "
            f"ORDER BY {tuple_expr}{cap}"
        )
        try:
            result = self._cx.query(sql, parameters=parameters)
        except Exception as exc:
            raise EngineError(f"select of one generation from {table} failed: {exc}") from exc
        return [_row(result.column_names, result.column_types, row) for row in result.result_rows]

    @guarded
    def earlier_range(
        self,
        table: str,
        order: Sequence[str],
        *,
        epoch: int,
        after: Sequence[Any] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Rows whose newest version carries a write generation below one, in key order, strictly
        after one key, with `FINAL`.

        Once a group's generation was advanced every insert carries the new one, so a key whose
        newest version is below it was written before the advance and has not changed since. A
        settle reads the source whole to compare those rows with the copy, and a read that must
        have reached every one of them ends with this answering none after its last key: no new
        row can be one of them, however fast the application writes.
        """
        cols = key_columns(order, table)
        tuple_expr = f"({', '.join(_quote(c) for c in cols)})"
        parameters: dict[str, Any] = {"write_epoch": int(epoch)}
        clauses = [f"{_quote(EPOCH_COLUMN)} < %(write_epoch)s"]
        if after is not None:
            same_width(after, cols, "after")
            bound = [
                _query_parameter(f"after_{index}", value, parameters)
                for index, value in enumerate(after)
            ]
            clauses.append(f"{tuple_expr} > ({', '.join(bound)})")
        cap = ""
        if limit is not None:
            cap = " LIMIT %(row_limit)s"
            parameters["row_limit"] = int(limit)
        sql = (
            f"SELECT * FROM {_quote(table)} FINAL WHERE {' AND '.join(clauses)} "
            f"ORDER BY {tuple_expr}{cap}"
        )
        try:
            result = self._cx.query(sql, parameters=parameters)
        except Exception as exc:
            raise EngineError(f"select of earlier generations from {table} failed: {exc}") from exc
        return [_row(result.column_names, result.column_types, row) for row in result.result_rows]

    @guarded
    def rows_for_keys(
        self, table: str, order: Sequence[str], keys: Sequence[Sequence[Any]]
    ) -> list[dict[str, Any]]:
        """The rows of these keys, those that exist, in no promised order, with `FINAL`.

        One statement for a set of keys where ``get`` is one for each. The keys are part of the
        statement's text, which the server bounds (``max_query_size``, 256 KiB by default), so a
        large set goes as several statements of at most ``_KEYS_A_STATEMENT`` keys and about
        ``_KEY_TEXT_A_STATEMENT`` characters of them each.
        """
        cols = key_columns(order, table)
        for key in keys:
            same_width(key, cols, "a key")
        tuple_expr = f"({', '.join(_quote(c) for c in cols)})"
        found: list[dict[str, Any]] = []
        start = 0
        while start < len(keys):
            parameters: dict[str, Any] = {}
            marks: list[str] = []
            size = 0
            while start < len(keys) and len(marks) < _KEYS_A_STATEMENT and (
                not marks or size < _KEY_TEXT_A_STATEMENT
            ):
                key = keys[start]
                bound = [
                    _query_parameter(f"key_{len(marks)}_{index}", value, parameters)
                    for index, value in enumerate(key)
                ]
                marks.append(f"({', '.join(bound)})")
                size += sum(len(str(value)) for value in key)
                start += 1
            sql = f"SELECT * FROM {_quote(table)} FINAL WHERE {tuple_expr} IN ({', '.join(marks)})"
            try:
                result = self._cx.query(sql, parameters=parameters)
            except Exception as exc:
                raise EngineError(f"select by keys from {table} failed: {exc}") from exc
            found.extend(
                _row(result.column_names, result.column_types, row) for row in result.result_rows
            )
        return found

    @guarded
    def nth_key(
        self, table: str, order: Sequence[str], *, position: int
    ) -> tuple[Any, ...] | None:
        """The key of the ``position``-th row in key order, one-based, or None if there is none."""
        cols = key_columns(order, table)
        if position < 1:
            raise EngineError(f"position is one-based; {position} is not a row")
        projection = ", ".join(_quote(c) for c in cols)
        sql = (
            f"SELECT {projection} FROM {_quote(table)} FINAL ORDER BY ({projection}) "
            f"LIMIT 1 OFFSET %(skip)s"
        )
        try:
            result = self._cx.query(sql, parameters={"skip": position - 1})
        except Exception as exc:
            raise EngineError(f"reading row {position} of {table} failed: {exc}") from exc
        if not result.result_rows:
            return None
        row = _row(result.column_names, result.column_types, result.result_rows[0])
        return tuple(row[column] for column in cols)

    @guarded
    def copy_in(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert rows. Duplicates are collapsed by the table rather than rejected by it.

        There is no `ON CONFLICT` to write and none is needed: the tables this library creates here
        are `ReplacingMergeTree` ordered by the key, so a row copied twice leaves two parts that
        collapse to the newest at merge time and read as one under `FINAL`. That is the same
        idempotence the PostgreSQL path gets from a conflict clause, arrived at from the opposite
        direction - and it is why a recopied chunk is free in both engines.
        """
        if not rows:
            return
        cols = sorted(rows[0])
        for row in rows:
            if sorted(row) != cols:
                raise EngineError(
                    f"copy_in into {table} was given rows with different columns "
                    f"({cols} and {sorted(row)}). A chunk comes from one table, so this is a "
                    f"caller assembling it from two."
                )
        data = [[_as_utc(row[c]) for c in cols] for row in rows]
        try:
            self._cx.insert(_quote(table), data, column_names=cols)
        except Exception as exc:
            log("sde.write.failed", table=table, error=type(exc).__name__)
            raise EngineError(f"copying {len(rows)} rows into {table} failed: {exc}") from exc

    def upsert_in(
        self, table: str, rows: Sequence[Mapping[str, Any]], *, key: Sequence[str]
    ) -> None:
        """Write rows, replacing the row of any key that is already there.

        ``copy_in`` already is that here: the table is a `ReplacingMergeTree` ordered by the key,
        so an inserted row is the newest version of its key and the one every read under `FINAL`
        returns. The method exists so that a cutover's repair asks every engine the same thing,
        and so that the key it names is checked to be in the rows it gives.
        """
        if rows and not set(key_columns(key, table)) <= set(rows[0]):
            raise EngineError(
                f"upsert_in into {table} was given rows without their key {list(key)}"
            )
        self.copy_in(table, rows)

    @guarded
    def backfill_marker(self, *, materialization: str, entity: str) -> int:
        """How many rows of this entity have been copied into this engine. Zero if none.

        A plain `MergeTree` and `max()`, as the map watermark is - append-only by design, so there
        are no duplicates to collapse and no reason to pay for `FINAL`. The quirk that needed a
        comment there is harmless here: an empty aggregate answers 0 rather than null, and 0 is
        exactly what "nothing has been copied" means, so the two readings coincide.
        """
        try:
            self._cx.command(
                f"CREATE TABLE IF NOT EXISTS {_quote(BACKFILL_TABLE)} ("
                f"{_quote('materialization')} String, "
                f"{_quote('entity')} String, "
                f"{_quote('rows_copied')} Int64, "
                f"{_quote('at')} DateTime64(3, 'UTC') DEFAULT now64(3, 'UTC')) "
                f"ENGINE = MergeTree ORDER BY ({_quote('materialization')}, {_quote('entity')})"
            )
            result = self._cx.query(
                f"SELECT max({_quote('rows_copied')}) FROM {_quote(BACKFILL_TABLE)} "
                f"WHERE {_quote('materialization')} = %(m)s AND {_quote('entity')} = %(e)s",
                parameters={"m": materialization, "e": entity},
            )
        except Exception as exc:
            raise EngineError(f"reading {BACKFILL_TABLE} failed: {exc}") from exc
        if not result.result_rows or result.result_rows[0][0] is None:
            return 0
        return int(result.result_rows[0][0])

    @guarded
    def record_backfill_marker(self, *, materialization: str, entity: str, rows: int) -> None:
        """Append the new marker. Never update, so an interrupted run leaves a readable trail."""
        try:
            self._cx.insert(
                BACKFILL_TABLE,
                [[materialization, entity, int(rows)]],
                column_names=["materialization", "entity", "rows_copied"],
            )
        except Exception as exc:
            raise EngineError(
                f"recording backfill progress in {BACKFILL_TABLE} failed: {exc}"
            ) from exc

    # --- transactions ----------------------------------------------------------------------

    def transaction(self) -> Iterator[ClickHouseEngine]:
        """Refuses. There is no transaction here to give you.

        A no-op context manager would be the friendlier signature and the worse library: the
        caller would believe a group of writes was atomic, and would find out otherwise from the
        state of the data rather than from an exception.

        The way out is not a flag. Declare the atomicity - `atomic_with` on the entity - and the
        planner is then obliged to place those entities in one group, and one group is one engine,
        so it will not be this one.

        Not decorated with `@contextmanager`, unlike the PostgreSQL one. A decorated generator
        would need a `yield` after the `raise` to keep the type honest, and that statement is
        unreachable - `mypy --strict` says so, correctly. A plain method that raises fails at the
        call, which is one frame earlier and reads better in a traceback.
        """
        raise EngineError(
            "ClickHouse has no multi-statement transactions, so this adapter will not pretend to "
            "start one. If these writes have to commit together, declare it: `atomic_with` on the "
            "entities makes them one colocation group, one group is one engine, and the planner is "
            "then not permitted to put them here. A silent no-op context manager would let the "
            "writes proceed and let you believe they were atomic."
        )


@dataclass(frozen=True)
class ClickHouseCatalogue:
    """What one read of the catalogue says of a set of tables, for the check of an opening session
    (format contract §7c): each table's columns, keys and fence, read once (:meth:`
    ClickHouseEngine.catalogue`). It answers as the engine's own checks do, from these rows; a
    table it was not asked for is checked against the engine."""

    engine: ClickHouseEngine
    names: frozenset[str]
    database: tuple[tuple[Any, ...], ...]
    tables: Mapping[str, tuple[Any, ...]]
    """By name: ``uuid, engine, create_table_query, sorting_key, partition_key``."""
    columns: Mapping[str, Sequence[tuple[str, str, str, str]]]
    """By table: ``name, type, default_kind, default_expression`` of each column."""
    indices: dict[str, Any] = field(default_factory=dict, compare=False)
    """``system.data_skipping_indices`` of every table of the read, once a layout that declares
    an index asks (`skipping_indices`): its rows, or what reading them raised."""

    def skipping_indices(self) -> Sequence[tuple[Any, ...]] | None:
        """The data-skipping indexes of every table of this read, read the first time a layout
        that declares one asks: once a read, where a check by table read them once a layout.

        Code 497, a login without the grant, is raised to each layout that asks, as each statement
        of a check by table raised it. None when the server refuses the statement for itself
        otherwise - a limit on its answer: each layout then reads its own, as before. A transport
        that fails, or the statement cancelled, raises."""
        if not self.indices:
            try:
                self.indices["rows"] = self.engine._cx.query(
                    "SELECT table, name, type_full, expr, granularity "
                    "FROM system.data_skipping_indices "
                    "WHERE database = currentDatabase() AND has({names:Array(String)}, table)",
                    parameters={"names": sorted(self.names)},
                ).result_rows
            except Exception as exc:
                if _server_code(exc) == 497:
                    self.indices["error"] = exc
                elif _refused_for_itself(exc):
                    self.indices["by layout"] = True
                else:
                    raise
        if "error" in self.indices:
            raise self.indices["error"]
        if "by layout" in self.indices:
            return None
        rows: Sequence[tuple[Any, ...]] = self.indices["rows"]
        return rows

    def validate_schema(
        self, layout: PhysicalLayout, *, keys: Mapping[str, Sequence[str]] | None = None
    ) -> tuple[PhysicalFinding, ...]:
        """What :meth:`ClickHouseEngine.validate_schema` answers for ``layout``, from this read."""
        with self.engine._usage.operation():
            self.engine._verify_schema(layout, catalogue=self)
            return (
                () if keys is None else self.engine._physical_findings(layout, keys, catalogue=self)
            )

    def fence_metadata(self, table: str) -> FenceMetadata:
        """What the table's fence backend answers for ``table``, from this read."""
        if table not in self.names:
            with self.engine._usage.operation():
                return ClickHouseFences(self.engine._cx).metadata(table)
        row = self.tables.get(table)
        rows = [] if row is None else [row[:3]]
        epoch = [
            (kind, default_kind, default_expression)
            for name, kind, default_kind, default_expression in self.columns.get(table, [])
            if name == EPOCH_COLUMN
        ]
        return clickhouse_fence_metadata(self.database, rows, epoch)
