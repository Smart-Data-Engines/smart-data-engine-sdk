"""PostgreSQL adapter.

Two rules run through everything here, and both come straight from the requirements rather than
from taste.

**A failed write is reported, never worked around.** No retry into another engine, no swallowing,
no "eventually consistent" story invented on the spot. If the source engine for a group will not
take the write, the client's code finds out (:class:`~sde.errors.EngineError`). The library
swallows its *own* internal problems - routing, telemetry - because a bug of ours must not take
down someone's application, but a write that did not happen is not our internal problem and
reporting success for it would be the single worst thing this library could do.

**Identifiers are quoted, always.** Not for injection - identifiers come from the placement map,
not from user input - but because entity names may contain non-ASCII characters, and an unquoted
identifier in PostgreSQL is folded to lower case in a way that is lossy for some of them.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any

from .._usage import UsageGate, guarded
from ..bulk import batch_columns
from ..errors import EngineError, MigrationRefused
from ..explain import (
    Cost,
    QueryPlan,
    QueryPlanRefused,
    postgres_findings,
)
from ..generation import EPOCH_COLUMN
from ..layout import POSTGRES_TYPES
from ..logging import log
from ..migration import key_columns, same_width
from ..ownership import copy_refusal, owned_copy_marker
from ..physical import DeclaredTable, PhysicalFinding, declared_tables
from ..placement import BACKFILL_TABLE, WATERMARK_TABLE, PhysicalLayout
from ..query import ReadColumn, ReadPlan, read_row, read_sql, summary_sql
from ..schema import QUOTE, copy_statements, schema_statements
from ..write_fence import FenceMetadata, WriteFence
from ._transport import loopback
from ._write_fences import PostgresFences, postgres_fence_metadata

__all__ = ["PostgresEngine"]


# Bound from the one definition in sde.schema, so that DDL and DML cannot disagree about
# how an identifier is escaped.
_quote = QUOTE["postgres"]


# Seconds. Not a guess about networks: this bounds *opening* a connection, which either completes
# in milliseconds on a healthy link or is not going to complete. Ten seconds leaves room for a
# saturated cross-region hop and still fails long before a request timeout that a caller sets. It
# is a default rather than a rule - a `connect_timeout` in the DSN wins - and it exists because the
# alternative, measured, is a call that never returns.
CONNECT_TIMEOUT_SECONDS = 10

_PARAMETERS = 60_000
"""The most values one statement binds here. The protocol's count of them is 16 bits, so a chunk of
20 000 rows of four columns does not fit one statement, and is sent as several."""


# What fixes a table whose text columns predate the reads' collation, in the
# sde.schema.text_collation event. Both measured on 15.19: the ALTER rewrites no table, and holds
# ACCESS EXCLUSIVE on it until every index on the column is rebuilt.
_TEXT_COLLATION_REMEDY = (
    'a staging into a fresh copy, whose text columns are created COLLATE "C"; or, by an '
    'administrator, ALTER COLUMN ... TYPE text COLLATE "C", which rebuilds the column\'s indexes '
    "under an exclusive lock on the table"
)


def _float32_loader() -> type:
    """A ``real`` read as the float32 it is, exactly, as ClickHouse and Elasticsearch return one.

    PostgreSQL's text is the shortest decimal that rounds back to the stored float32 - ``0.1`` for
    the float32 nearest 0.1 - and parsed as a double that is another number than the float32
    itself, ``0.10000000149011612``. The two engines' copies of one value then compared unequal,
    so a group with a float32 column never verified between them. Rounding the parsed double to
    float32 gives the stored value back; the text round-trips, so nothing else changes.
    """
    from psycopg.adapt import Loader

    class Float32Loader(Loader):
        def load(self, data: Any) -> float:
            single: float = struct.unpack("<f", struct.pack("<f", float(bytes(data))))[0]
            return single

    return Float32Loader


def _refuse_plaintext_elsewhere(psycopg: Any, dsn: str) -> None:
    """Refuse a connection that may leave the machine with no stated TLS policy.

    libpq's default, ``sslmode=prefer``, encrypts only when the server offers it and verifies
    nobody, and the Node driver's default is no TLS at all: neither is anybody's decision. So a DSN
    reaching a host other than the loopback or a Unix socket must say ``sslmode`` - in the string or
    as ``PGSSLMODE`` - and any value counts, ``disable`` included, because then a person said it
    (specs/secure-connections). ``PGHOST`` and ``PGHOSTADDR`` are read as libpq reads them when the
    string names no host. A string psycopg cannot parse is left to ``connect``, which reports it as
    before.
    """
    import os

    try:
        params = psycopg.conninfo.conninfo_to_dict(dsn)
    except Exception:
        return
    if params.get("sslmode") or os.environ.get("PGSSLMODE"):
        return
    hosts = str(params.get("host") or os.environ.get("PGHOST") or "").split(",")
    addresses = str(params.get("hostaddr") or os.environ.get("PGHOSTADDR") or "").split(",")
    remote = [
        name
        for name in (*hosts, *addresses)
        if name and not name.startswith(("/", "@")) and not loopback(name)
    ]
    if remote:
        raise EngineError(
            "a PostgreSQL connection to a host other than the loopback needs a TLS policy in the "
            "DSN: sslmode=verify-full (with sslrootcert for a private CA), or sslmode=disable if "
            "plaintext is intended"
        )


# `pg_attribute` rather than `information_schema`, for `format_type`: the canonical spelling
# *including* the modifier, which is the whole reason the schema check can compare types.
_COLUMNS_IN_SCHEMA = (
    "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod) "
    "FROM pg_attribute a "
    "JOIN pg_class c ON c.oid = a.attrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND c.relname = ANY(%s) "
    "AND a.attnum > 0 AND NOT a.attisdropped"
)
_INDEXES_IN_SCHEMA = (
    "SELECT t.relname, ic.relname, i.indisprimary, am.amname, "
    "ARRAY(SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY k(num, pos) "
    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.num "
    "ORDER BY k.pos), "
    "i.indpred IS NULL AND i.indexprs IS NULL AND i.indnkeyatts = i.indnatts, "
    "i.indisunique, i.indisvalid AND i.indisready, "
    "ARRAY(SELECT coalesce(co.collname, '') FROM unnest(i.indcollation) "
    "WITH ORDINALITY k(oid, pos) LEFT JOIN pg_collation co ON co.oid = k.oid "
    "ORDER BY k.pos) "
    "FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid "
    "JOIN pg_class t ON t.oid = i.indrelid JOIN pg_am am ON am.oid = ic.relam "
    "JOIN pg_namespace n ON n.oid = t.relnamespace "
    "WHERE n.nspname = current_schema() AND t.relname = ANY(%s)"
)


class PostgresEngine:
    """A thin adapter over psycopg. Deliberately thin: it executes decisions, it makes none."""

    dialect = "postgres"

    def __init__(self, dsn: str) -> None:
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - depends on the install extra
            raise EngineError(
                "the PostgreSQL adapter needs the 'postgres' extra: "
                "pip install 'smart-data-engine-sdk[postgres]'. "
                "The core library has no dependencies, because it goes into your application and "
                "every dependency here would be one you inherit."
            ) from exc
        self._psycopg = psycopg
        _refuse_plaintext_elsewhere(psycopg, dsn)
        self._dsn = dsn
        self._conn: Any = None
        self._usage = UsageGate()
        self._unusable = False
        self._whole_answers = False

    # --- connection ------------------------------------------------------------------------

    @guarded
    def connect(self) -> None:
        """Open the connection, with a bound on how long that may take.

        Measured before this bound existed: a host that accepts the TCP connection and never
        answers hung the call **for as long as the test was willing to wait**, because libpq has no
        default ``connect_timeout`` and neither did we. That is not an exotic case - it is a
        firewall that accepts, a load balancer with no healthy backend, a server mid-restart - and
        without a bound it happens inside the caller's request path with nothing to time out.

        The default is only applied when the caller has not chosen one. A ``connect_timeout`` in
        the DSN is their decision about their own network and this must not override it. A choice
        is the key, read as libpq reads the DSN: until 7 October 2026 the word anywhere in the text
        counted, and an application name that contained it left the connect unbounded.
        """
        if self._conn is not None and self._unusable:
            raise EngineError(
                "transaction completion was uncertain; close() then connect() before reuse"
            )
        if self._conn is None:
            options: dict[str, Any] = {}
            try:
                if "connect_timeout" not in self._psycopg.conninfo.conninfo_to_dict(self._dsn):
                    options["connect_timeout"] = CONNECT_TIMEOUT_SECONDS
                self._conn = self._psycopg.connect(self._dsn, autocommit=True, **options)
                self._conn.adapters.register_loader("float4", _float32_loader())
                self._unusable = False
            except Exception as exc:
                raise EngineError(f"could not connect to PostgreSQL: {exc}") from exc
            if self._whole_answers:
                self._row_security_off()

    def whole_answers(self) -> None:
        """Make a read that a row-level security policy would narrow an error, on this adapter.

        For an operator's adapter, and called by the local operator on each one it is given. A
        policy that applies to the operator's login - a table with ``FORCE ROW LEVEL SECURITY``
        owned by it, or one it only has grants on - answers it some of the table's rows and no
        error: measured on PostgreSQL 15, 10 rows of 100. An operator that copies and compares a
        table would move the rows it was shown and call the copy complete. With
        ``row_security = off`` PostgreSQL refuses such a statement instead (``query would be
        affected by row-level security policy``), a read and a write alike.

        It holds for this adapter's connection now and for every connection it opens later. A
        session of the application never calls this: a policy on a runtime login is the client's
        own decision about what that login sees.
        """
        self._whole_answers = True
        if self._conn is not None:
            self._row_security_off()

    def _row_security_off(self) -> None:
        try:
            self._conn.execute("SET row_security = off")
        except Exception as exc:
            raise EngineError(
                f"could not turn row_security off for the operator's connection: {exc}"
            ) from exc

    @guarded
    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> PostgresEngine:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def _cx(self) -> Any:
        if self._unusable:
            raise EngineError(
                "transaction completion was uncertain; close() then connect() before reuse"
            )
        if self._conn is None:
            raise EngineError("not connected; call connect() first")
        return self._conn

    def _explain(self, exc: Exception) -> str:
        """The driver's message, plus the one sentence it cannot know to add.

        Measured: cut the connection under a live session and the first failing call reports what
        the server said ("terminating connection due to administrator command"), which is right.
        **Every call after it reports "the connection is closed"** - true, unhelpful, and the point
        at which a reader needs to be told that this library holds the connection it was handed and
        does not reopen it. Reconnecting is one line and it is the caller's, because a library that
        silently reconnected would also silently retry, and requirement 6.4 allows a retry only for
        an operation known to be idempotent.
        """
        message = str(exc)
        if self._conn is not None and getattr(self._conn, "closed", False):
            message += (
                ". The connection is gone and this library does not reopen one it was handed: "
                "call close() then connect() on the engine, or hand the session a new one. "
                "Nothing was retried, so no write reached the engine twice."
            )
        return message

    def write_fence(self, table: str, *, project_id: str) -> WriteFence:
        """DDL capability; use a dedicated connection separate from application traffic."""
        return WriteFence(PostgresFences(self._cx), table, project_id=project_id)

    # --- schema ----------------------------------------------------------------------------

    @guarded
    def ensure_schema(
        self, layout: PhysicalLayout, *, keys: Mapping[str, Sequence[str]]
    ) -> tuple[PhysicalFinding, ...]:
        """Create what is missing, change nothing that exists.

        Idempotent on purpose: an application restarting must not reapply DDL, and two instances
        starting at once must not race. Anything beyond creation - altering a column, dropping an
        index - is a migration, which is the orchestrator's job and carries a safety
        classification. A library that quietly altered a live column would be doing the one thing
        this product promises never to do without a rollback path.
        """
        tables = [
            statement
            for statement in schema_statements(layout, keys=keys, dialect=self.dialect)
            if statement.startswith("CREATE TABLE ")
        ]
        self._execute(tables)
        self._verify_schema(layout)
        # Indexes only on tables whose key is the declared one. A table with another primary key
        # belongs to another design - an older map, or somebody else - and this map's refusal is
        # coming. `CREATE INDEX` without CONCURRENTLY blocks that table's writes while it builds, so
        # running it first would be a refused operation that still stopped the client's writes.
        blocked = {
            finding.table
            for finding in self._physical_findings(layout, keys)
            if finding.aspect == "primary key"
        }
        applicable = replace(
            layout,
            indexes=tuple(
                index
                for index in layout.indexes
                if layout.tables.get(str(index["entity"])) not in blocked
            ),
        )
        indexes = [
            statement
            for statement in schema_statements(applicable, keys=keys, dialect=self.dialect)
            if statement.startswith("CREATE INDEX ")
        ]
        self._execute(indexes)
        log("sde.schema.applied", engine=self.dialect, statements=len(tables) + len(indexes))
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
        there is created - ``CREATE TABLE`` without ``IF NOT EXISTS`` - and marked with ``COMMENT
        ON TABLE`` in the same transaction. A table that is there is this copy's only if it carries
        its mark; one without it is refused before anything is written to it. ``CREATE TABLE IF
        NOT EXISTS`` took any table of the name and shape as the copy, and every path that writes to
        a copy - a backfill, a repair, an emptying refill, an erasure - then wrote to a table the
        client had for something else (format contract §7r). Then what :meth:`ensure_schema` does.
        """
        from psycopg import errors as pg_errors

        for entity, table in sorted(layout.tables.items()):
            found = self._mark(table)
            if found is None:
                one = replace(layout, tables={entity: table})
                create, comment = copy_statements(
                    one, keys=keys, dialect=self.dialect, project_id=project_id, group=group
                )
                try:
                    with self._cx.transaction():
                        self._cx.execute(create)
                        self._cx.execute(comment)
                except pg_errors.DuplicateTable:
                    pass  # created meanwhile; the mark below says whose it is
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
        quoted = {_quote(name): name for name in names}
        with self._cx.cursor() as cur:
            # A server is its system identifier and the start of its postmaster: servers cloned
            # from one data directory share the identifier, and their OIDs come from one counter.
            cur.execute(
                "SELECT c.system_identifier::text || '@' || to_char(pg_postmaster_start_time() "
                "AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US'), d.oid::text "
                "FROM pg_control_system() c CROSS JOIN pg_database d "
                "WHERE d.datname = current_database()"
            )
            server, database = (str(value) for value in cur.fetchall()[0])
            cur.execute(
                "SELECT q.name, c.oid::text, obj_description(c.oid, 'pg_class') "
                "FROM unnest(%s::text[]) AS q(name) JOIN pg_class c ON c.oid = to_regclass(q.name)",
                [sorted(quoted)],
            )
            rows = cur.fetchall()
        for name, oid, comment in rows:
            found[quoted[str(name)]] = (
                frozenset({("postgres", server, database, str(oid))}),
                None if comment is None else str(comment),
            )
        return found

    def _mark(self, table: str) -> tuple[str, str | None] | None:
        """A table's object id and its comment, or ``None`` when no table has the name.

        Looked for where ``CREATE TABLE`` puts it, in ``current_schema()``, by its name, as
        TypeScript and C++ do. Resolved through the search path instead, the mark of a copy in a
        later schema was taken for one ``ensure_schema`` then made unmarked in the first. A name
        longer than 63 bytes is compared as PostgreSQL truncates it, so the table is found; the
        check of its columns, which reads it by the whole name, then refuses it in all three.
        """
        with self._cx.cursor() as cur:
            cur.execute(
                "SELECT c.oid::text, obj_description(c.oid, 'pg_class') FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = current_schema() AND c.relname = %s AND c.relkind = 'r'",
                [table],
            )
            rows = cur.fetchall()
        if not rows:
            return None
        return str(rows[0][0]), None if rows[0][1] is None else str(rows[0][1])

    def _execute(self, statements: Sequence[str]) -> None:
        with self._cx.cursor() as cur:
            for statement in statements:
                try:
                    cur.execute(statement)
                except Exception as exc:
                    raise EngineError(f"schema statement failed: {statement}: {exc}") from exc

    @guarded
    def catalogue(self, tables: Sequence[str]) -> PostgresCatalogue | None:
        """One read of the catalogue for ``tables``, for the check of a session's write
        generations (format contract §7c): what it checks of each - its columns, its indexes, its
        write fence - in five statements whatever their number, where a check by table sent five
        a table. Each name is resolved as the check by table resolves it: a fence through the
        search path, the schema in ``current_schema()``. A value the check holds for one call and
        this adapter never keeps: any other read here asks the engine again.

        None when a statement of the read is refused for itself, with the connection as it was - a
        name that cannot be sent as text, say - and the check then reads table by table, so the
        refusal meets it where it met it; and None inside an application transaction, which a
        refused statement would abort. A connection that fails (SQLSTATE class 08, or the
        connection broken), or a statement cancelled (class 57), raises as the first statement of
        the check by table raised it."""
        if self._cx.info.transaction_status != self._psycopg.pq.TransactionStatus.IDLE:
            return None
        names = sorted(set(tables))
        quoted = {_quote(name): name for name in names}
        try:
            return self._catalogue(names, quoted)
        except self._psycopg.Error as exc:
            state = exc.sqlstate or ""
            # A local driver failure can precede a change in connection status. The
            # one expected pre-send refusal is psycopg adapting a name with NUL.
            if not state and not (
                isinstance(exc, self._psycopg.DataError) and any("\0" in name for name in names)
            ):
                raise
            if self._cx.broken or self._cx.closed or state.startswith(("08", "57")):
                raise
            return None

    def _catalogue(self, names: list[str], quoted: dict[str, str]) -> PostgresCatalogue:
        with self._cx.cursor() as cur:
            cur.execute(
                "SELECT q.name, c.oid::text, c.relkind, EXISTS (SELECT 1 FROM pg_inherits i "
                "WHERE i.inhrelid=c.oid OR i.inhparent=c.oid) FROM unnest(%s::text[]) AS q(name) "
                "JOIN pg_class c ON c.oid = to_regclass(q.name)",
                [sorted(quoted)],
            )
            kinds = {quoted[str(row[0])]: tuple(row[1:]) for row in cur.fetchall()}
            cur.execute(
                "SELECT q.name, a.atttypid='bigint'::regtype, a.attnotnull, a.attgenerated, "
                "pg_get_expr(d.adbin,d.adrelid) FROM unnest(%s::text[]) AS q(name) "
                "JOIN pg_attribute a ON a.attrelid = to_regclass(q.name) "
                "LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum "
                "WHERE a.attname=%s AND NOT a.attisdropped",
                [sorted(quoted), EPOCH_COLUMN],
            )
            epochs: dict[str, list[tuple[Any, ...]]] = {}
            for row in cur.fetchall():
                epochs.setdefault(quoted[str(row[0])], []).append(tuple(row[1:]))
            cur.execute(
                "SELECT q.name, con.conname, pg_get_constraintdef(con.oid) "
                "FROM unnest(%s::text[]) AS q(name) "
                "JOIN pg_constraint con ON con.conrelid = to_regclass(q.name) "
                "WHERE con.contype='c'",
                [sorted(quoted)],
            )
            constraints: dict[str, list[tuple[Any, ...]]] = {}
            for row in cur.fetchall():
                constraints.setdefault(quoted[str(row[0])], []).append(tuple(row[1:]))
            cur.execute(_COLUMNS_IN_SCHEMA, [names])
            columns = [tuple(row) for row in cur.fetchall()]
            cur.execute(_INDEXES_IN_SCHEMA, [names])
            indexes = [tuple(row) for row in cur.fetchall()]
        return PostgresCatalogue(
            engine=self,
            names=frozenset(names),
            kinds=kinds,
            epochs=epochs,
            constraints=constraints,
            columns=columns,
            indexes=indexes,
        )

    @guarded
    def validate_schema(
        self, layout: PhysicalLayout, *, keys: Mapping[str, Sequence[str]] | None = None
    ) -> tuple[PhysicalFinding, ...]:
        """Check the existing physical columns without issuing DDL; report the physical design."""
        self._verify_schema(layout)
        return () if keys is None else self._physical_findings(layout, keys)

    # The read of the catalogue this class declares, for the methods it declares it for
    # (sde.generation._catalogue_reader): a subclass does not inherit it, and a method patched on
    # the class is not one of these.
    _READS_ITS_CATALOGUE = (catalogue, validate_schema, write_fence)

    def _physical_findings(
        self,
        layout: PhysicalLayout,
        keys: Mapping[str, Sequence[str]],
        catalogue: PostgresCatalogue | None = None,
    ) -> tuple[PhysicalFinding, ...]:
        """Primary key order and each declared index's method and columns, from ``pg_index``.

        ``CREATE INDEX IF NOT EXISTS ... USING brin`` keeps an existing B-tree of that name -
        measured - so the method is read back rather than assumed from the statement that ran.
        An index with a predicate, an expression or INCLUDE columns is not the index a layout
        declares, however its name reads.

        Nor is a unique one, which refuses writes a layout never refuses, or one that is not valid
        and ready. The last is what an interrupted ``CREATE INDEX CONCURRENTLY`` leaves behind -
        measured, 15.19: the index stays in the catalogue with ``indisvalid`` and ``indisready``
        false, the planner never uses it, and ``CREATE INDEX CONCURRENTLY IF NOT EXISTS`` over it
        succeeds with only a notice. Reading the name, method and columns alone reported such a
        leftover as the declared index.
        """
        declared = declared_tables(layout, keys)
        if not declared:
            return ()
        tables = [entry.table for entry in declared]
        if catalogue is not None and catalogue.names >= set(tables):
            rows: Sequence[Any] = [row for row in catalogue.indexes if row[0] in tables]
        else:
            with self._cx.cursor() as cur:
                cur.execute(_INDEXES_IN_SCHEMA, [tables])
                rows = cur.fetchall()
        primary: dict[str, tuple[str, ...]] = {}
        primary_index: dict[str, str] = {}
        indexes: dict[str, dict[str, tuple[str, tuple[str, ...], bool, bool, bool]]] = {}
        # Each key column's collation, for the indexes whose columns are plain and all key columns
        # - every primary key and every index a layout declares. Elsewhere an expression has a
        # collation and no attribute, and the two lists would not line up.
        collations: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {}
        for table, index, is_primary, method, columns, simple, unique, usable, collated in rows:
            names = tuple(str(column) for column in columns)
            if simple:
                collations[(str(table), str(index))] = tuple(
                    zip(names, (str(collation) for collation in collated), strict=False)
                )
            if is_primary:
                primary[str(table)] = names
                primary_index[str(table)] = str(index)
            else:
                indexes.setdefault(str(table), {})[str(index)] = (
                    str(method),
                    names,
                    bool(simple),
                    bool(unique),
                    bool(usable),
                )
        self._log_text_collation(layout, declared, primary_index, collations)
        findings: list[PhysicalFinding] = []
        for entry in declared:
            found_key = primary.get(entry.table)
            if found_key != entry.key:
                findings.append(
                    PhysicalFinding(
                        entry.table,
                        "primary key",
                        repr(list(entry.key)),
                        "absent" if found_key is None else repr(list(found_key)),
                    )
                )
            for index in entry.indexes:
                wanted = f"{index.method} on {list(index.columns)}"
                got = indexes.get(entry.table, {}).get(index.name)
                if got is None:
                    findings.append(
                        PhysicalFinding(entry.table, f"index {index.name}", wanted, "absent")
                    )
                    continue
                method, columns, simple, unique, usable = got
                if (
                    method != index.method
                    or columns != index.columns
                    or not simple
                    or unique
                    or not usable
                ):
                    shape = "" if simple else " with a predicate, expression or INCLUDE"
                    if unique:
                        shape += ", unique"
                    if not usable:
                        shape += ", not valid (an unfinished concurrent build)"
                    findings.append(
                        PhysicalFinding(
                            entry.table,
                            f"index {index.name}",
                            wanted,
                            f"{method} on {list(columns)}{shape}",
                        )
                    )
        return tuple(findings)

    def _log_text_collation(
        self,
        layout: PhysicalLayout,
        declared: Sequence[DeclaredTable],
        primary: Mapping[str, str],
        collations: Mapping[tuple[str, str], tuple[tuple[str, str], ...]],
    ) -> None:
        """Name a primary key or declared index whose text column the library's reads cannot use.

        Every scan, count and summary compares text as ``("x" COLLATE "C")``, and the planner uses
        an index only in the predicate's own collation. A table created before 2 October 2026, when
        the DDL began to declare text columns ``COLLATE "C"``, keeps the default one, and with it
        a primary key no read of this library can use - measured, a scan by a text key's prefix
        read the whole table. Not a finding: a finding is refused where a table is provisioned and
        before an operation starts, and this table is right to provision and to build an index on,
        since the build renders the column with the reads' collation.

        An index the map does not declare is left out. A client who added one outside SDE did so
        for their own SQL, in whatever collation that SQL compares.
        """
        text = {
            table: {
                column
                for column, kind in layout.columns.get(entity, {}).items()
                if kind == POSTGRES_TYPES["string"]
            }
            for entity, table in layout.tables.items()
        }
        for entry in declared:
            names = [primary[entry.table]] if entry.table in primary else []
            names += sorted(index.name for index in entry.indexes)
            for name in names:
                stale = [
                    column
                    for column, collation in collations.get((entry.table, name), ())
                    if column in text.get(entry.table, set()) and collation != "C"
                ]
                if stale:
                    log(
                        "sde.schema.text_collation",
                        table=entry.table,
                        index=name,
                        columns=stale,
                        remedy=_TEXT_COLLATION_REMEDY,
                    )

    def _verify_schema(
        self, layout: PhysicalLayout, catalogue: PostgresCatalogue | None = None
    ) -> None:
        """Check that what exists is what the map describes, because IF NOT EXISTS does not.

        `CREATE TABLE IF NOT EXISTS` accepts a table of that name whatever shape it is in, so a
        table left over from something else - an older map, another application, a hand-run
        migration - is silently kept and the first insert fails with `column "at" does not exist`.
        That error names a column and not the cause, and it arrives in the client's request path
        rather than at startup.

        A **missing** column is refused: writes through this map cannot work. An **extra** column
        is logged and allowed - a client may have added one outside SDE, the map does not name it,
        writes are unaffected, and refusing would make this library an obstacle to work it has no
        opinion about.

        **Types as well as names, since 7 September 2026, and the reason the earlier version
        checked names only was a true statement about the wrong catalogue.** It read
        `information_schema.data_type`, which reports `numeric` for a `numeric(8,2)` column, and
        concluded that comparing types would report differences that are not differences.
        `pg_catalog.format_type(atttypid, atttypmod)` reports the canonical type *with* its
        modifier - measured against every type this library renders, eleven of thirteen come back
        as the exact string we wrote, and the two that do not are the timestamp aliases, which the
        server itself will resolve for us.

        What that cost while it was names-only, measured: a table whose `at` column is **`text`**
        where the map says `timestamptz` passed this check and was reported as a good schema.
        """
        expected = {
            table: dict(layout.columns.get(entity, {}))
            for entity, table in sorted(layout.tables.items())
        }
        if not expected:
            return

        if catalogue is not None and catalogue.names >= set(expected):
            rows: Sequence[Any] = [row for row in catalogue.columns if row[0] in expected]
        else:
            with self._cx.cursor() as cur:
                cur.execute(_COLUMNS_IN_SCHEMA, [sorted(expected)])
                rows = cur.fetchall()
        found: dict[str, dict[str, str]] = {}
        for table_name, column_name, column_type in rows:
            found.setdefault(str(table_name), {})[str(column_name)] = str(column_type)

        for table, columns in sorted(expected.items()):
            actual = found.get(table)
            if actual is None:
                raise EngineError(
                    f"{table!r} does not exist after applying the schema. The statement reported "
                    f"success, so this is a permissions or search_path problem rather than a bad "
                    f"map."
                )
            missing = sorted(set(columns) - set(actual))
            if missing:
                raise EngineError(
                    f"{table!r} already existed with a different shape: the map needs {missing} "
                    f"and the table has {sorted(actual)}. `CREATE TABLE IF NOT EXISTS` keeps "
                    f"whatever is there, so this table came from somewhere else - an older map, "
                    f"another application, a migration run by hand. Refusing here rather than at "
                    f"the first insert, which would fail in your request path with an error naming "
                    f"a column and not the cause."
                )
            for column, declared in sorted(columns.items()):
                reported = actual[column]
                if (
                    self._same_type(declared, reported)
                    if catalogue is None
                    else catalogue.same_type(declared, reported)
                ):
                    continue
                raise EngineError(
                    f"{table}.{column} is {reported!r} and this map declares it {declared!r}. "
                    f"`CREATE TABLE IF NOT EXISTS` keeps a table of that name whatever shape it "
                    f"is in, and this library never alters a column's type - so the table came "
                    f"from somewhere else, or from a map that rendered this column differently. "
                    f"Refusing rather than writing into it: a type that differs is either a write "
                    f"that fails in your request path or, worse, one that succeeds and hands the "
                    f"value back as something else."
                )
            # The generation column is the library's own, added by provisioning for a map with
            # write generations: naming it fired the event on every start of such a deployment.
            extra = sorted(set(actual) - set(columns) - {EPOCH_COLUMN})
            if extra:
                log("sde.schema.extra_columns", table=table, columns=extra)

    def _same_type(self, declared: str, reported: str) -> bool:
        """Whether two PostgreSQL type spellings denote the same type. Asked of the server.

        Literal first, because that is the answer for every type this library renders except the
        two timestamps. When it fails, the server is asked - `to_regtype` resolves an alias to the
        type it names, so `timestamptz` and `timestamp with time zone` come back equal without this
        module holding a table of aliases that could fall behind the renderer.

        **A modifier makes a literal mismatch a real one.** `to_regtype` discards modifiers, so
        `numeric(12,2)` and `numeric(8,2)` would both resolve to `numeric` and a precision change
        would read as agreement. That is the one difference this check exists to catch, so a
        parenthesis on either side ends the question here.
        """
        if declared == reported:
            return True
        if "(" in declared or "(" in reported:
            return False
        with self._cx.cursor() as cur:
            cur.execute("SELECT to_regtype(%s)::text, to_regtype(%s)::text", [declared, reported])
            row = cur.fetchone()
        return bool(row is not None and row[0] is not None and row[0] == row[1])

    # --- data ------------------------------------------------------------------------------

    @guarded
    def explain_plan(self, sql: str) -> QueryPlan:
        """Plan an analyst's query without running it, inside a read-only transaction.

        Requirement 19.4. Two ``EXPLAIN``s in one transaction: ``FORMAT JSON`` for the numbers and
        the node types, and the plain one for the text a person reads - the engine's own rendering
        rather than mine, because a plan reformatted by us is a plan whose wording somebody will
        compare against the documentation and not find.

        ``SET TRANSACTION READ ONLY``, and a **corrected** account of what it is for. The first
        version of this docstring said planning could reach a write, because constant folding
        evaluates immutable functions - ``EXPLAIN SELECT 1/0`` raises at plan time - so an
        immutable function that lied about being immutable would run. Measured: it cannot.
        PostgreSQL refuses the write itself, with *"INSERT is not allowed in a non-volatile
        function"*, in a read-only transaction and outside one alike. And a ``VOLATILE`` function
        is not folded at all. So **planning cannot write, and the read-only transaction guards
        against nothing reachable through ``EXPLAIN`` today.**

        It is kept, and the reason is an edit inside this block rather than a query outside it. One
        word - ``ANALYZE`` - turns either statement below into an execution, and with the
        transaction read-only that mistake fails loudly instead of running an analyst's
        data-modifying CTE. A guard whose present hazard is zero and whose future hazard is one
        keyword is worth a statement.

        ``force_rollback=True`` has **no observable effect through EXPLAIN** and is kept for the
        same reason one level along: it covers what read-only does not - a temporary table, a
        ``SET LOCAL``, an advisory lock - none of which anything here creates today. Said plainly
        rather than counted as a tested guarantee, because a mutation of it changes no output and
        a mutation that changes no output is not one.

        What gets reported is the transaction, not a claim about the query: this library has no SQL
        parser and cannot say it checked the SQL.
        """
        with self._cx.transaction(force_rollback=True) as _tx, self._cx.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            # Read it back, because a statement that says nothing does not mean something
            # happened - the lesson three GitHub API endpoints taught this project by returning
            # 200 and changing nothing. It also turns this guard from unverifiable into checked:
            # without the read-back, deleting the line above changes no observable behaviour, so
            # nothing could fail when somebody did.
            cursor.execute("SHOW transaction_read_only")
            state = cursor.fetchone()
            if not state or str(state[0]).strip().lower() != "on":
                raise EngineError(
                    f"this connection would not go read-only for planning: "
                    f"transaction_read_only is {state[0] if state else 'unreadable'!r}. Refusing "
                    f"to plan anything: requirement 19.2 keeps this product out of the data path, "
                    f"and the one keyword between EXPLAIN and execution is ANALYZE - measured, an "
                    f"EXPLAIN (ANALYZE) of a write runs in a read-write transaction and is "
                    f"refused in a read-only one."
                )
            try:
                # One statement, by the extended protocol. Without parameters psycopg sends a
                # statement by the simple protocol, where PostgreSQL runs every statement of the
                # string: a query of `SELECT 1; COMMIT; DELETE ...` ended the read-only transaction
                # and deleted in a new, read-write one, and the plan came back as if nothing had
                # happened (SDE-97, measured). The extended protocol takes one statement and
                # refuses a string of several before any of them runs; `binary=True` is what
                # makes psycopg use it for a statement without parameters.
                cursor.execute(f"EXPLAIN (FORMAT JSON) {sql}", binary=True)
                raw = cursor.fetchone()
                cursor.execute(f"EXPLAIN {sql}", binary=True)
                text = tuple(str(row[0]) for row in cursor.fetchall())
            except Exception as exc:
                # The refusal *is* the validation. Re-raised with the engine's own wording,
                # because the case requirement 19.4 exists for - a column our map says exists
                # and this database says does not - is one where the engine names the column
                # and any summary of ours would lose it.
                raise QueryPlanRefused(
                    f"{self.dialect} would not plan this query: {exc} Nothing was executed. "
                    f"This is what validating against a live engine means: the control plane "
                    f"checked the query against the schema it authored, and this is the schema "
                    f"that exists."
                ) from exc
        if not raw or not raw[0]:
            raise QueryPlanRefused(
                f"{self.dialect} returned no plan for this query and did not say why"
            )
        node = dict(raw[0][0]).get("Plan") or {}
        return QueryPlan(
            engine=self.dialect,
            dialect=self.dialect,
            plan=text or ("(the engine returned an empty plan)",),
            cost=Cost(
                units="PostgreSQL planner cost units",
                basis=(
                    "arbitrary units, not seconds and not rows. The figure depends on this "
                    "machine and on this database's planner settings (seq_page_cost, "
                    "random_page_cost, the cost constants), so it is comparable between two plans "
                    "on this database and meaningless against a number from anywhere else. "
                    "plan_rows is the planner's estimate of rows returned, from statistics that "
                    "are as fresh as the last ANALYZE."
                ),
                values={
                    "total_cost": str(node.get("Total Cost", "")),
                    "startup_cost": str(node.get("Startup Cost", "")),
                    "plan_rows": str(node.get("Plan Rows", "")),
                    "plan_width": str(node.get("Plan Width", "")),
                    "root_node": str(node.get("Node Type", "")),
                },
            ),
            findings=postgres_findings(node),
            read_only_enforced=(
                "SET TRANSACTION READ ONLY, one statement sent by the extended protocol - a query "
                "of several is refused before any of them runs - and the transaction is rolled "
                "back. PostgreSQL refuses a write in such a transaction whatever the statement "
                "looks like - measured: a data-modifying CTE fails with 'cannot execute SELECT in "
                "a read-only transaction'."
            ),
        )

    @guarded
    def insert(self, table: str, values: Mapping[str, Any]) -> None:
        if not values:
            raise EngineError("nothing to insert")
        cols = sorted(values)
        placeholders = ", ".join(["%s"] * len(cols))
        sql = (
            f"INSERT INTO {_quote(table)} ({', '.join(_quote(c) for c in cols)}) "
            f"VALUES ({placeholders})"
        )
        try:
            with self._cx.cursor() as cur:
                cur.execute(sql, [values[c] for c in cols])
        except Exception as exc:
            # Surfaced, not swallowed and not rerouted. See the module docstring.
            log("sde.write.failed", table=table, error=type(exc).__name__)
            raise EngineError(f"insert into {table} failed: {self._explain(exc)}") from exc

    @guarded
    def insert_many(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """One ordinary INSERT; unlike copy_in, a conflicting key is an error."""
        cols = batch_columns(rows)
        if not cols:
            return
        from psycopg.types.json import Jsonb

        placeholders = ", ".join(f"({', '.join(['%s'] * len(cols))})" for _ in rows)
        sql = (
            f"INSERT INTO {_quote(table)} ({', '.join(_quote(c) for c in cols)}) "
            f"VALUES {placeholders}"
        )
        params = [
            Jsonb(row[c]) if isinstance(row[c], (dict, list)) else row[c]
            for row in rows for c in cols
        ]
        try:
            with self._cx.cursor() as cur:
                cur.execute(sql, params)
        except Exception as exc:
            log("sde.write.failed", table=table, error=type(exc).__name__)
            raise EngineError(f"batch insert into {table} failed: {self._explain(exc)}") from exc

    @guarded
    def get(self, table: str, key: Mapping[str, Any]) -> dict[str, Any] | None:
        where = " AND ".join(f"{_quote(c)} = %s" for c in sorted(key))
        sql = f"SELECT * FROM {_quote(table)} WHERE {where}"
        try:
            with self._cx.cursor() as cur:
                cur.execute(sql, [key[c] for c in sorted(key)])
                row = cur.fetchone()
                if row is None:
                    return None
                names = [d.name for d in cur.description or ()]
                return dict(zip(names, row, strict=True))
        except Exception as exc:
            raise EngineError(f"select from {table} failed: {self._explain(exc)}") from exc

    # --- rollback protection ------------------------------------------------------------------
    #
    # Two methods that satisfy `sde.watermark.WatermarkStore`, which is a separate optional
    # protocol rather than part of `Engine`: adding these to `Engine` would break every adapter
    # anybody has written, for a capability our own orderbook engine cannot provide.

    @guarded
    def map_watermark(self) -> int | None:
        """The highest map version applied against this engine, creating the table if missing.

        Existing bookkeeping needs only read privileges. CREATE IF NOT EXISTS still checks schema
        CREATE permission even when the table exists, so test existence through the catalog first.
        Lazy creation remains available for legacy callers; prepare_schema creates signed-map
        bookkeeping with the operator connection before restricted runtime credentials are used.
        """
        try:
            with self._cx.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", [WATERMARK_TABLE])
                existing = cur.fetchone()
                if existing is None:
                    raise EngineError("watermark catalog lookup returned no result")
                if existing[0] is None:
                    cur.execute(
                        f"CREATE TABLE IF NOT EXISTS {_quote(WATERMARK_TABLE)} ("
                        f"{_quote('map_version')} bigint NOT NULL, "
                        f"{_quote('model_version')} text NOT NULL, "
                        f"{_quote('seen_at')} timestamptz NOT NULL DEFAULT now())"
                    )
                cur.execute(f"SELECT max({_quote('map_version')}) FROM {_quote(WATERMARK_TABLE)}")
                row = cur.fetchone()
        except Exception as exc:
            raise EngineError(f"reading {WATERMARK_TABLE} failed: {self._explain(exc)}") from exc
        if row is None or row[0] is None:
            return None
        return int(row[0])

    @guarded
    def record_map_version(self, version: int, *, model_version: str) -> None:
        """Append. Never update, so there is nothing to contend over and nothing to lose.

        The timestamp comes from the engine's own `now()` rather than from this process: an audit
        column wants the clock of the thing being audited, and this library reading a clock is a
        thing its tests would then have to work around.
        """
        try:
            with self._cx.cursor() as cur:
                cur.execute(
                    f"INSERT INTO {_quote(WATERMARK_TABLE)} "
                    f"({_quote('map_version')}, {_quote('model_version')}) VALUES (%s, %s)",
                    [version, model_version],
                )
        except Exception as exc:
            raise EngineError(
                f"recording a map version in {WATERMARK_TABLE} failed: {exc}"
            ) from exc

    @guarded
    def select_rows(self, table: str, plan: ReadPlan) -> list[dict[str, Any]]:
        params: list[Any] = []
        def parameter(value: Any) -> str:
            params.append(value)
            return "%s"
        statement = read_sql(table, plan, dialect=self.dialect, parameter=parameter)
        try:
            with self._cx.cursor() as cursor:
                cursor.execute(statement, params)
                names = [column.name for column in cursor.description or ()]
                return [read_row(plan.columns, dict(zip(names, row, strict=True)))
                        for row in cursor.fetchall()]
        except Exception as exc:
            raise EngineError(f"logical scan of {table} failed: {self._explain(exc)}") from exc

    @guarded
    def count_rows(self, table: str, plan: ReadPlan) -> int:
        params: list[Any] = []
        def parameter(value: Any) -> str:
            params.append(value)
            return "%s"
        statement = read_sql(table, plan, dialect=self.dialect, parameter=parameter, count=True)
        try:
            with self._cx.cursor() as cursor:
                cursor.execute(statement, params)
                row = cursor.fetchone()
                if row is None:
                    raise EngineError("count query returned no result")
                return int(row[0])
        except Exception as exc:
            raise EngineError(f"logical count of {table} failed: {self._explain(exc)}") from exc

    @guarded
    def summarize_rows(
        self, table: str, plan: ReadPlan, column: ReadColumn,
    ) -> Mapping[str, Any]:
        params: list[Any] = []
        def parameter(value: Any) -> str:
            params.append(value)
            return "%s"
        statement = summary_sql(table, plan, column, dialect=self.dialect, parameter=parameter)
        try:
            with self._cx.cursor() as cursor:
                cursor.execute(statement, params)
                names = [item.name for item in cursor.description or ()]
                row = cursor.fetchone()
                if row is None:
                    raise EngineError("summary query returned no result")
                return dict(zip(names, row, strict=True))
        except Exception as exc:
            raise EngineError(f"logical summary of {table} failed: {self._explain(exc)}") from exc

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
        params: list[Any] = []
        if low is not None:
            clauses.append(f"{_quote(column)} >= %s")
            params.append(low)
        if high is not None:
            clauses.append(f"{_quote(column)} < %s")
            params.append(high)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        order = f" ORDER BY {_quote(column)}"
        cap = ""
        if limit is not None:
            cap = " LIMIT %s"
            params.append(limit)
        sql = f"SELECT * FROM {_quote(table)}{where}{order}{cap}"
        try:
            with self._cx.cursor() as cur:
                cur.execute(sql, params)
                names = [d.name for d in cur.description or ()]
                return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
        except Exception as exc:
            raise EngineError(f"range select from {table} failed: {exc}") from exc

    @guarded
    def storage_sizes(self, tables: Sequence[str]) -> dict[str, tuple[int, int]]:
        """Each table's bytes and its secondary index bytes, from the catalogue. Numbers only.

        ``pg_total_relation_size`` - the table, its TOAST and every index - and the indexes other
        than the primary key, one statement for every table named. A name the connection does not
        resolve is absent from the answer rather than a zero: a missing table is not an empty one.
        A login with nothing but SELECT and INSERT on the table reads the same numbers as the
        administrator (measured on PostgreSQL 15), so this needs no grant of its own.
        """
        if not tables:
            return {}
        sql = (
            "SELECT t.name, pg_total_relation_size(r.oid), "
            "COALESCE((SELECT sum(pg_relation_size(i.indexrelid)) FROM pg_index i "
            "WHERE i.indrelid = r.oid AND NOT i.indisprimary), 0) "
            "FROM unnest(%s::text[]) AS t(name) "
            "JOIN pg_class r ON r.oid = to_regclass(quote_ident(t.name))"
        )
        try:
            with self._cx.cursor() as cursor:
                cursor.execute(sql, [list(tables)])
                return {
                    str(name): (int(total), int(secondary))
                    for name, total, secondary in cursor.fetchall()
                }
        except Exception as exc:
            raise EngineError(f"storage sizes could not be read: {self._explain(exc)}") from exc

    @guarded
    def count(self, table: str) -> int:
        try:
            with self._cx.cursor() as cur:
                cur.execute(f"SELECT count(*) FROM {_quote(table)}")
                row = cur.fetchone()
                return int(row[0]) if row else 0
        except Exception as exc:
            raise EngineError(f"count on {table} failed: {exc}") from exc

    # --- migration ------------------------------------------------------------------------------
    #
    # Five methods that satisfy `sde.migration.Migratable`, which like `WatermarkStore` is a
    # separate optional protocol. Same reason: our own orderbook engine cannot offer any of them -
    # its schema is fixed in its own source and it has nowhere to keep a marker - and an engine that
    # cannot take part in a migration should be a named refusal rather than a broken adapter.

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
        """Rows in key order, strictly after one key and up to another inclusive.

        Row-value comparison - ``(a, b) > (%s, %s)`` - rather than a hand-rolled disjunction over
        the key's columns. The disjunction is where composite-key pagination goes wrong, and it goes
        wrong by skipping rows.

        The bounds are asymmetric on purpose. ``after`` is exclusive because it is a resume point:
        the row it names has been dealt with. ``upto`` is inclusive because it names the last row of
        a chunk read from somewhere else, and that row is one this range has to include.
        """
        cols = key_columns(order, table)
        clauses: list[str] = []
        params: list[Any] = []
        tuple_expr = f"({', '.join(_quote(c) for c in cols)})"
        if after is not None:
            same_width(after, cols, "after")
            clauses.append(f"{tuple_expr} > ({', '.join(['%s'] * len(cols))})")
            params.extend(after)
        if upto is not None:
            same_width(upto, cols, "upto")
            clauses.append(f"{tuple_expr} <= ({', '.join(['%s'] * len(cols))})")
            params.extend(upto)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cap = ""
        if limit is not None:
            cap = " LIMIT %s"
            params.append(int(limit))
        sql = f"SELECT * FROM {_quote(table)}{where} ORDER BY {tuple_expr}{cap}"
        try:
            with self._cx.cursor() as cur:
                cur.execute(sql, params)
                names = [d.name for d in cur.description or ()]
                return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
        except Exception as exc:
            raise EngineError(f"key range select from {table} failed: {exc}") from exc

    @guarded
    def nth_key(self, table: str, order: Sequence[str], *, position: int) -> tuple[Any, ...] | None:
        """The key of the ``position``-th row in key order, one-based, or None if there is no such
        row.

        An ``OFFSET`` scan, which is the expensive kind of query, and it is here because it is paid
        **once per resume** rather than once per chunk. See :mod:`sde.migration` for why the marker
        is a row count and not a key.
        """
        cols = key_columns(order, table)
        if position < 1:
            raise EngineError(f"position is one-based; {position} is not a row")
        projection = ", ".join(_quote(c) for c in cols)
        sql = f"SELECT {projection} FROM {_quote(table)} ORDER BY ({projection}) OFFSET %s LIMIT 1"
        try:
            with self._cx.cursor() as cur:
                cur.execute(sql, [position - 1])
                row = cur.fetchone()
        except Exception as exc:
            raise EngineError(f"reading row {position} of {table} failed: {exc}") from exc
        return None if row is None else tuple(row)

    @guarded
    def copy_in(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert rows, skipping any whose key is already there.

        ``ON CONFLICT DO NOTHING`` is what makes a backfill chunk **idempotent**, and idempotence is
        what makes it resumable: the marker is written after the chunk, so a crash in between costs
        a recopy and never a lost row. Without it the recopy would be a primary-key violation and
        the safe failure mode would become the loud one.

        The bare form, with no conflict target, so it covers the primary key and any unique index
        the layout asked for. Naming the key here would mean deriving it a second time, and two
        derivations of one key is how they come to disagree.

        Returns nothing on purpose. PostgreSQL can say how many rows it actually wrote and
        ClickHouse cannot, so a count here would mean different things in different engines - and
        the caller needs "how much of the source have I consumed", which it already knows.

        The chunk goes in by ``COPY`` first, and by the conflict form only when that is refused for
        a key already there. The conflict form is a speculative insertion for every row: measured
        on PostgreSQL 15, about 24 us a row against 7-8 us for ``COPY``, and most of a cutover's
        pause when a group moved into PostgreSQL (``docs/qualification/cutover-limits``). A
        ``COPY`` is one statement, so a conflict anywhere in the chunk writes none of it, and the
        conflict form then writes exactly what it always wrote. The first attempt is a transaction
        of its own, or a savepoint inside the caller's, so a refusal leaves the caller's open.

        A ``dict`` or ``list`` is a ``json`` value and goes as one, as ``insert_many`` sends it.
        Until 7 November 2026 it did not: psycopg adapts neither by default, so a group with a
        ``json`` field could not be copied from PostgreSQL into PostgreSQL.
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
        from psycopg.types.json import Jsonb

        values = [
            [Jsonb(row[c]) if isinstance(row[c], (dict, list)) else row[c] for c in cols]
            for row in rows
        ]
        columns = ", ".join(_quote(c) for c in cols)
        errors = self._psycopg.errors
        try:
            statement = f"COPY {_quote(table)} ({columns}) FROM STDIN"
            with self._cx.transaction(), self._cx.cursor() as cur, cur.copy(statement) as copy:
                for value in values:
                    copy.write_row(value)
            return
        except (errors.UniqueViolation, errors.ExclusionViolation):
            pass  # A key is there already: the conflict form below skips it and writes the rest.
        except Exception as exc:
            log("sde.write.failed", table=table, error=type(exc).__name__)
            raise EngineError(f"copying {len(rows)} rows into {table} failed: {exc}") from exc
        # In statements of at most ``_PARAMETERS`` values, and in one transaction, as the one
        # statement was: a chunk of 20 000 rows of four columns is past the 65535 a statement binds.
        step = max(1, _PARAMETERS // len(cols))
        try:
            with self._cx.transaction(), self._cx.cursor() as cur:
                for start in range(0, len(values), step):
                    batch = values[start : start + step]
                    placeholders = ", ".join(
                        f"({', '.join(['%s'] * len(cols))})" for _ in batch
                    )
                    cur.execute(
                        f"INSERT INTO {_quote(table)} ({columns}) VALUES {placeholders} "
                        f"ON CONFLICT DO NOTHING",
                        [value for row in batch for value in row],
                    )
        except Exception as exc:
            log("sde.write.failed", table=table, error=type(exc).__name__)
            raise EngineError(f"copying {len(rows)} rows into {table} failed: {exc}") from exc

    @guarded
    def upsert_in(
        self, table: str, rows: Sequence[Mapping[str, Any]], *, key: Sequence[str]
    ) -> None:
        """Write rows, replacing the row of any key that is already there.

        What a cutover's repair writes into the copy when it repairs only what differs: a row the
        copy lacks, and a row it holds with another value. ``copy_in`` cannot do the second - it
        leaves the row that is there - and nothing here deletes a row to make room for one.

        The conflict target is the key, named, where ``copy_in`` names none: an update needs to
        know which row it replaces. Every other column is set from the new row, the write
        generation among them, so a replaced row carries the generation of the operation that
        replaced it. A statement holds at most ``_PARAMETERS`` values, under the protocol's 65535.
        """
        if not rows:
            return
        cols = sorted(rows[0])
        for row in rows:
            if sorted(row) != cols:
                raise EngineError(
                    f"upsert_in into {table} was given rows with different columns "
                    f"({cols} and {sorted(row)}). A chunk comes from one table, so this is a "
                    f"caller assembling it from two."
                )
        keys = key_columns(key, table)
        if not set(keys) <= set(cols):
            raise EngineError(
                f"upsert_in into {table} was given rows without their key {list(keys)}"
            )
        from psycopg.types.json import Jsonb

        columns = ", ".join(_quote(c) for c in cols)
        target = ", ".join(_quote(c) for c in keys)
        updates = ", ".join(
            f"{_quote(c)} = EXCLUDED.{_quote(c)}" for c in cols if c not in keys
        )
        if not updates:
            raise EngineError(
                f"upsert_in into {table} was given rows of their key alone: there is nothing "
                f"of such a row to replace, and copy_in writes the ones that are missing"
            )
        step = max(1, _PARAMETERS // len(cols))
        try:
            with self._cx.transaction(), self._cx.cursor() as cur:
                for start in range(0, len(rows), step):
                    batch = rows[start : start + step]
                    placeholders = ", ".join(
                        f"({', '.join(['%s'] * len(cols))})" for _ in batch
                    )
                    sql = (
                        f"INSERT INTO {_quote(table)} ({columns}) VALUES {placeholders} "
                        f"ON CONFLICT ({target}) DO UPDATE SET {updates}"
                    )
                    cur.execute(
                        sql,
                        [
                            Jsonb(row[c]) if isinstance(row[c], (dict, list)) else row[c]
                            for row in batch
                            for c in cols
                        ],
                    )
        except Exception as exc:
            log("sde.write.failed", table=table, error=type(exc).__name__)
            raise EngineError(
                f"writing {len(rows)} rows over {table} failed: {self._explain(exc)}"
            ) from exc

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
        """Rows that carry one write generation, in key order, strictly after one key.

        A table at a generation admits a write of that generation only, an update included, so
        the rows that carry an operation's own generation are the rows it wrote or changed, and
        every other row is as it was before. A cutover reads its copy by this to compare what it
        repaired. A sequential scan: nothing indexes the generation, and its answer is the few
        rows a repair wrote.
        """
        cols = key_columns(order, table)
        tuple_expr = f"({', '.join(_quote(c) for c in cols)})"
        clauses = [f"{_quote(EPOCH_COLUMN)} = %s"]
        params: list[Any] = [int(epoch)]
        if after is not None:
            same_width(after, cols, "after")
            clauses.append(f"{tuple_expr} > ({', '.join(['%s'] * len(cols))})")
            params.extend(after)
        cap = ""
        if limit is not None:
            cap = " LIMIT %s"
            params.append(int(limit))
        sql = (
            f"SELECT * FROM {_quote(table)} WHERE {' AND '.join(clauses)} "
            f"ORDER BY {tuple_expr}{cap}"
        )
        try:
            with self._cx.cursor() as cur:
                cur.execute(sql, params)
                names = [d.name for d in cur.description or ()]
                return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
        except Exception as exc:
            raise EngineError(
                f"select of one generation from {table} failed: {self._explain(exc)}"
            ) from exc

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
        """Rows whose write generation is below one, in key order, strictly after one key.

        Once a group's generation was advanced every write carries the new one, so the rows below
        it were written before the advance and have not changed since. A settle reads the source
        whole to compare those rows with the copy, and a read that must have reached every one of
        them ends with this answering none after its last key: no new row can be one of them,
        however fast the application writes. A sequential scan, as ``stamped_range``.
        """
        cols = key_columns(order, table)
        tuple_expr = f"({', '.join(_quote(c) for c in cols)})"
        clauses = [f"{_quote(EPOCH_COLUMN)} < %s"]
        params: list[Any] = [int(epoch)]
        if after is not None:
            same_width(after, cols, "after")
            clauses.append(f"{tuple_expr} > ({', '.join(['%s'] * len(cols))})")
            params.extend(after)
        cap = ""
        if limit is not None:
            cap = " LIMIT %s"
            params.append(int(limit))
        sql = (
            f"SELECT * FROM {_quote(table)} WHERE {' AND '.join(clauses)} "
            f"ORDER BY {tuple_expr}{cap}"
        )
        try:
            with self._cx.cursor() as cur:
                cur.execute(sql, params)
                names = [d.name for d in cur.description or ()]
                return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
        except Exception as exc:
            raise EngineError(
                f"select of earlier generations from {table} failed: {self._explain(exc)}"
            ) from exc

    @guarded
    def rows_for_keys(
        self, table: str, order: Sequence[str], keys: Sequence[Sequence[Any]]
    ) -> list[dict[str, Any]]:
        """The rows of these keys, those that exist, in no promised order.

        One statement for a set of keys where ``get`` is one for each: what a comparison reads
        when it knows which keys it wants and they are few among many.
        """
        cols = key_columns(order, table)
        for key in keys:
            same_width(key, cols, "a key")
        tuple_expr = f"({', '.join(_quote(c) for c in cols)})"
        step = max(1, _PARAMETERS // len(cols))
        found: list[dict[str, Any]] = []
        try:
            with self._cx.cursor() as cur:
                for start in range(0, len(keys), step):
                    batch = keys[start : start + step]
                    marks = ", ".join(f"({', '.join(['%s'] * len(cols))})" for _ in batch)
                    cur.execute(
                        f"SELECT * FROM {_quote(table)} WHERE {tuple_expr} IN ({marks})",
                        [value for key in batch for value in key],
                    )
                    names = [d.name for d in cur.description or ()]
                    found.extend(dict(zip(names, row, strict=True)) for row in cur.fetchall())
        except Exception as exc:
            raise EngineError(
                f"select by keys from {table} failed: {self._explain(exc)}"
            ) from exc
        return found

    @guarded
    def backfill_marker(self, *, materialization: str, entity: str) -> int:
        """How many rows of this entity have been copied into this engine. Zero if none.

        `max()` over an append-only table, exactly like the map watermark, and for the same reason:
        no row to update, nothing to contend over, and identical semantics in an engine with no
        unique constraint. A stale row can never lower the marker.
        """
        try:
            with self._cx.cursor() as cur:
                cur.execute(
                    f"CREATE TABLE IF NOT EXISTS {_quote(BACKFILL_TABLE)} ("
                    f"{_quote('materialization')} text NOT NULL, "
                    f"{_quote('entity')} text NOT NULL, "
                    f"{_quote('rows_copied')} bigint NOT NULL, "
                    f"{_quote('at')} timestamptz NOT NULL DEFAULT now())"
                )
                cur.execute(
                    f"SELECT max({_quote('rows_copied')}) FROM {_quote(BACKFILL_TABLE)} "
                    f"WHERE {_quote('materialization')} = %s AND {_quote('entity')} = %s",
                    [materialization, entity],
                )
                row = cur.fetchone()
        except Exception as exc:
            raise EngineError(f"reading {BACKFILL_TABLE} failed: {exc}") from exc
        if row is None or row[0] is None:
            return 0
        return int(row[0])

    @guarded
    def record_backfill_marker(self, *, materialization: str, entity: str, rows: int) -> None:
        """Append the new marker. Never update, so an interrupted run leaves a readable trail."""
        try:
            with self._cx.cursor() as cur:
                cur.execute(
                    f"INSERT INTO {_quote(BACKFILL_TABLE)} ({_quote('materialization')}, "
                    f"{_quote('entity')}, {_quote('rows_copied')}) VALUES (%s, %s, %s)",
                    [materialization, entity, int(rows)],
                )
        except Exception as exc:
            raise EngineError(
                f"recording backfill progress in {BACKFILL_TABLE} failed: {exc}"
            ) from exc

    # --- transactions ----------------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[PostgresEngine]:
        """One engine, one transaction, that engine's semantics.

        There is no distributed transaction here and there will not be one. A client needing two
        entities to commit together declares that, and the planner puts them in the same group and
        therefore the same engine - so the requirement turns into a placement constraint instead
        of a two-phase commit. That is the trade this product makes, and it is why this method is
        four lines rather than a subsystem.
        """
        with self._usage.transaction() as scope:
            cx = self._cx
            status = self._psycopg.pq.TransactionStatus
            parent = scope.parent
            nested = parent is not None and parent.gate is self._usage
            expected = status.INTRANS if nested else status.IDLE
            body_error: BaseException | None = None
            try:
                with cx.transaction():
                    try:
                        yield self
                        self._usage.idle()
                        if cx.info.transaction_status == status.INERROR:
                            raise EngineError(
                                "the transaction is aborted and cannot be reported as committed"
                            )
                        scope.active = False
                    except BaseException as exc:
                        scope.active = False
                        body_error = exc
                        raise
            except BaseException as exc:
                if body_error is None:
                    self._unusable = True
                    raise EngineError(
                        "transaction completion was uncertain; close() then connect() before reuse"
                    ) from exc
                raise
            finally:
                try:
                    if cx.info.transaction_status != expected:
                        self._unusable = True
                except Exception:
                    self._unusable = True


@dataclass(frozen=True)
class PostgresCatalogue:
    """What one read of the catalogue says of a set of tables, for the check of an opening session
    (format contract §7c): each table's columns, indexes and fence, read once (:meth:`
    PostgresEngine.catalogue`). It answers as the engine's own checks do, from these rows; a table
    it was not asked for is checked against the engine."""

    engine: PostgresEngine
    names: frozenset[str]
    kinds: Mapping[str, tuple[Any, ...]]
    """By name, through the search path: ``oid, relkind, inherits``."""
    epochs: Mapping[str, Sequence[tuple[Any, ...]]]
    """By name: the write epoch column's ``bigint, NOT NULL, generated, default``."""
    constraints: Mapping[str, Sequence[tuple[Any, ...]]]
    """By name: each CHECK constraint's ``name, definition``."""
    columns: Sequence[tuple[Any, ...]]
    """In ``current_schema()``: ``table, column, type`` of each column."""
    indexes: Sequence[tuple[Any, ...]]
    """In ``current_schema()``: each index's row, as the schema check reads it."""
    types: dict[tuple[str, str], bool] = field(default_factory=dict, compare=False)
    """The server's answer to each pair of type spellings asked: a ``timestamptz`` column is
    reported as ``timestamp with time zone``, and asking once a column was a statement a table."""

    def same_type(self, declared: str, reported: str) -> bool:
        """:meth:`PostgresEngine._same_type`, asked of the server once a pair in this read."""
        pair = (declared, reported)
        if pair not in self.types:
            self.types[pair] = self.engine._same_type(declared, reported)
        return self.types[pair]

    def validate_schema(
        self, layout: PhysicalLayout, *, keys: Mapping[str, Sequence[str]] | None = None
    ) -> tuple[PhysicalFinding, ...]:
        """What :meth:`PostgresEngine.validate_schema` answers for ``layout``, from this read."""
        with self.engine._usage.operation():
            self.engine._verify_schema(layout, catalogue=self)
            return (
                () if keys is None else self.engine._physical_findings(layout, keys, catalogue=self)
            )

    def fence_metadata(self, table: str) -> FenceMetadata:
        """What the table's fence backend answers for ``table``, from this read."""
        backend = PostgresFences(self.engine._cx)  # refuses a connection that is not autocommit
        if table not in self.names:
            with self.engine._usage.operation():
                return backend.metadata(table)
        kind = self.kinds.get(table)
        rows = [] if kind is None else [kind]
        ordinary = kind is not None and kind[1] == "r" and not kind[2]
        return postgres_fence_metadata(
            rows,
            self.epochs.get(table, []) if ordinary else [],
            self.constraints.get(table, []) if ordinary else [],
        )
