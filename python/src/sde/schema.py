"""DDL as a value, not as a side effect.

The statements that create a group's tables used to exist only inside ``ensure_schema``, built and
executed in the same breath. That made them impossible to read without a database and impossible to
show to anybody - which matters, because "here is the schema we chose for you" is one of the things
the control plane hands a client, and the only honest way to produce it is to ask the library that
would apply it. Rebuilding the DDL at the other end would be a second implementation of the type
mapping, the quoting and the key handling, and two implementations of one thing is the failure the
byte contract exists to prevent.

So this module is pure: a layout and a set of keys in, statements out, no connection anywhere. It
lives outside ``sde.engines`` deliberately. That package is the part of the library that opens
connections - the control plane's import allowlist refuses it by name for exactly that reason - and
rendering DDL needs a driver about as much as printing a receipt needs a bank.

Being a pure function also makes it the natural home for the `schema/` conformance vectors, which
section 10 of the format contract records as missing. Two libraries that agree on the map and
disagree on the DDL place the same entity in tables with different columns.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from .canonical import canonical_str
from .errors import EngineError
from .layout import DIALECTS, FIXED_SCHEMA, POSTGRES_TYPES, index_name_refusal
from .physical import (
    CLICKHOUSE_METHODS,
    POSTGRES_METHODS,
    effective_key,
    index_method,
    partition_expression,
)
from .placement import PhysicalLayout

POSTGRES_IDENTIFIER_ERROR = "PostgreSQL identifier exceeds 63 UTF-8 bytes"


def postgres_name_too_long(name: str) -> bool:
    # Count the raw identifier, before doubling quotes for SQL.
    return len(name.encode("utf-8")) > 63


def postgres_layout_too_long(layout: PhysicalLayout, implicit: Iterable[str]) -> bool:
    """Check explicit and model-derived names even if the session skips DDL."""
    return (
        any(map(postgres_name_too_long, layout.tables.values()))
        or any(postgres_name_too_long(c) for fields in layout.columns.values() for c in fields)
        or any(
            postgres_name_too_long(str(name))
            for index in layout.indexes
            for name in (index["name"], *index["columns"])
        )
        or any(map(postgres_name_too_long, implicit))
    )


def _quote_ansi(identifier: str) -> str:
    if postgres_name_too_long(identifier):
        raise EngineError(POSTGRES_IDENTIFIER_ERROR)
    return '"' + identifier.replace('"', '""') + '"'


def _quote_backtick(identifier: str) -> str:
    r"""Backticks, with a backslash escape for the backtick **and for the backslash**.

    ClickHouse accepts double quotes too. Backticks are the idiomatic form and, more usefully, they
    make a generated statement obviously ClickHouse when it turns up in a log next to a PostgreSQL
    one.

    **Doubling the backtick alone was not enough and the missing half was the backslash.** Inside a
    backtick-quoted identifier this lexer reads ``\X`` as an escape, so a field a client called
    ``a\nb`` reached the server as a column called ``a``, a newline, ``b`` - a different name,
    accepted without a word. Measured against the ClickHouse this repository tests against, reading
    the name back out of ``system.columns`` rather than trusting that the statement was accepted:
    ``a\nb`` left raw creates the two-line name, ``a\\nb`` creates the one the model declared, and
    ``back\slash`` survives untouched because ``\s`` is not an escape the lexer knows - which is
    exactly what made the defect look absent.

    PostgreSQL is the other way round: a backslash is literal inside ``"..."`` and doubling the
    quote is the whole rule, and backslash-escaping the quote there is a *syntax error* (measured).
    So the two dialects genuinely differ and there is no escaper to share, which is why this
    mapping has two.

    One pass rather than two ``replace`` calls, because the order of two would matter: escaping the
    backtick first and the backslash afterwards turns ``a\`b`` into ``a\\`b``, whose backslash the
    lexer eats and whose backtick then closes the identifier early. A single pass cannot be
    sequenced wrongly. ``schema/011`` pins both dialects, and the live schema test runs them
    against real servers and reads the names back out of the catalogue.
    """
    escaped = "".join("\\" + c if c in "\\`" else c for c in identifier)
    return f"`{escaped}`"


# Quoting is a property of the dialect rather than of DDL, and it is here because this is the only
# module that needs more than one dialect at a time. The adapters bind their own from this mapping
# instead of keeping a copy: two implementations of an escaping rule is how one of them ends up
# missing the doubling.
QUOTE: Mapping[str, Callable[[str], str]] = {
    "postgres": _quote_ansi,
    "clickhouse": _quote_backtick,
}


def _columns_and_key(
    layout: PhysicalLayout, entity: str, keys: Mapping[str, Sequence[str]]
) -> tuple[Mapping[str, str], list[str]]:
    cols = layout.columns.get(entity, {})
    if not cols:
        raise EngineError(f"the layout gives no columns for {entity!r}")
    key = list(keys.get(entity, ()))
    if not key:
        raise EngineError(f"no key for {entity!r}; a table without one cannot be addressed")
    return cols, key


POSTGRES_TEXT_COLLATION = 'COLLATE "C"'
"""The collation of every PostgreSQL text column and index column this library creates.

The library's reads compare and order text by code point (§7a) - what ClickHouse does with bytes -
and say so on every text column they touch: ``(col COLLATE "C")``. PostgreSQL uses an index only
for an expression of the index's own collation, and matches collations by identity, so a column
created with the default collation - even in a database whose default is ``C`` - had a primary key
and indexes no scan, count or summary of this library could use. Measured on 2 October 2026: a
B-tree an agent decided and the operator built served none of the reads it was decided for, and a
scan by a text key's prefix read the whole table.
"""


POSTGRES_TYPE_WORDS: Final = frozenset(
    {
        "bigint", "bool", "boolean", "bytea", "char", "character", "date", "decimal", "double",
        "float4", "float8", "int", "int2", "int4", "int8", "integer", "interval", "json", "jsonb",
        "numeric", "precision", "real", "smallint", "text", "time", "timestamp", "timestamptz",
        "timetz", "uuid", "varchar", "varying", "with", "without", "zone",
    }
)  # fmt: skip
"""Words a column type may be spelled with, compared in lowercase (format contract §7a)."""

CLICKHOUSE_TYPE_WORDS: Final = frozenset(
    {
        "Array", "Bool", "Date", "Date32", "DateTime", "DateTime64", "Decimal", "Decimal128",
        "Decimal256", "Decimal32", "Decimal64", "FixedString", "Float32", "Float64", "IPv4", "IPv6",
        "Int128", "Int16", "Int256", "Int32", "Int64", "Int8", "LowCardinality", "Nullable",
        "String", "UInt128", "UInt16", "UInt256", "UInt32", "UInt64", "UInt8", "UUID",
    }
)  # fmt: skip
"""Words a column type may be spelled with, compared as they are spelled (format contract §7a)."""

_TYPE_TOKEN: Final = re.compile(r"[A-Za-z][A-Za-z0-9]*|[0-9]+|'[A-Za-z0-9_/+-]*'|[(), ]")


def column_type_refusal(kind: str) -> str | None:
    """Why ``kind`` is not a column type this library renders, or ``None``.

    A type is the one part of a statement the renderer does not quote: it writes the layout's
    spelling as it is, and does not read which dialect it is in (§7a, ``schema/002``). So it is read
    first by a grammar every library shares - words of the two vocabularies above, ASCII digits,
    spaces, zones in single quotes, parentheses at most four deep and commas only inside them - and
    anything else is refused. Until 20 November 2026 a layout naming
    ``uuid, "x" int); DROP TABLE "victim"; --`` rendered that statement whole.
    """
    tokens = _TYPE_TOKEN.findall(kind)
    valid = bool(tokens) and "".join(tokens) == kind and len(kind) <= 128
    valid = valid and tokens[0][0].isalpha()
    depth = 0
    for token in tokens:
        if token[0].isalpha():
            known = token.lower() in POSTGRES_TYPE_WORDS or token in CLICKHOUSE_TYPE_WORDS
            valid = valid and known
        elif token == "(":
            depth += 1
            valid = valid and depth <= 4
        elif token == ")":
            depth -= 1
            valid = valid and depth >= 0
        elif token == ",":
            valid = valid and depth > 0
    if valid and depth == 0:
        return None
    return (
        f"{kind!r} is not a column type this library renders: a type is spelled with the words of "
        "its vocabulary, digits, spaces, zones in single quotes, parentheses and, inside them, "
        "commas"
    )


def _rendered_type(column: str, kind: str) -> str:
    refusal = column_type_refusal(kind)
    if refusal:
        raise EngineError(f"column {column!r}: {refusal}")
    return kind


def _postgres_column(column: str, kind: str) -> str:
    kind = _rendered_type(column, kind)
    collation = f" {POSTGRES_TEXT_COLLATION}" if kind == POSTGRES_TYPES["string"] else ""
    return f"{_quote_ansi(column)} {kind}{collation}"


def _sorted_indexes(layout: PhysicalLayout) -> list[Mapping[str, Any]]:
    """Indexes in code point order of their name (§7a), whatever order the document gave."""
    return sorted(layout.indexes, key=lambda index: str(index["name"]))


def _postgres_statements(
    layout: PhysicalLayout, keys: Mapping[str, Sequence[str]]
) -> tuple[str, ...]:
    if postgres_layout_too_long(layout, ()):
        raise EngineError(POSTGRES_IDENTIFIER_ERROR)
    if layout.partition_by:
        raise EngineError(
            f"the layout partitions {sorted(layout.partition_by)} and PostgreSQL partitioning is "
            f"not rendered by this library: every partition would have to exist before a row "
            f"arrived, which is a lifecycle this product does not manage. An unpartitioned table "
            f"under a map that says otherwise would be a silent drop, so this refuses."
        )
    statements: list[str] = []
    for entity, table in sorted(layout.tables.items()):
        cols, key = _columns_and_key(layout, entity, keys)
        ordered = effective_key(
            f"table {table!r}",
            entity=entity,
            key=key,
            key_order=layout.key_order,
            error=EngineError,
        )
        defs = ", ".join(_postgres_column(c, t) for c, t in sorted(cols.items()))
        pk = ", ".join(_quote_ansi(c) for c in ordered)
        statements.append(
            f"CREATE TABLE IF NOT EXISTS {_quote_ansi(table)} ({defs}, PRIMARY KEY ({pk}))"
        )

    for index in _sorted_indexes(layout):
        index_table = layout.tables.get(str(index["entity"]))
        if index_table is None:
            continue
        columns = layout.columns.get(str(index["entity"]), {})
        statements.append(
            f"CREATE INDEX IF NOT EXISTS {postgres_index_target(index, index_table, columns)}"
        )
    return tuple(statements)


def postgres_index_target(
    index: Mapping[str, Any], table: str, columns: Mapping[str, str]
) -> str:
    """``<name> ON <table> [USING <method>] (<columns>)``: what every PostgreSQL index DDL shares.

    One function for the index a new table gets, the one an in-place build adds concurrently and
    the one a staged copy gets, because two renderings of one index are how a build creates
    something other than what its map declares.

    ``columns`` is the entity's layout columns, so a text column is rendered with the reads'
    collation (``POSTGRES_TEXT_COLLATION``). On a table this library created that repeats the
    column's own; on a table an earlier library created, whose text columns have the default
    collation, it is what makes the index usable by the library's scans at all.
    """
    method = index_method(index)
    if method not in POSTGRES_METHODS:
        raise EngineError(
            f"index {index['name']!r} is a {method} index, which is a ClickHouse data-skipping "
            f"index; PostgreSQL has {list(POSTGRES_METHODS)}. This map was designed for "
            f"another dialect."
        )
    index_cols = ", ".join(
        _quote_ansi(str(c))
        + (f" {POSTGRES_TEXT_COLLATION}" if columns.get(str(c)) == POSTGRES_TYPES["string"] else "")
        for c in index["columns"]
    )
    # A B-tree has no USING clause, as no index did before map contract 5 named a method.
    using = "" if method == "btree" else f"USING {method} "
    return f"{_quote_ansi(str(index['name']))} ON {_quote_ansi(table)} {using}({index_cols})"


def _skip_index_type(index: Mapping[str, Any]) -> str:
    method = index_method(index)
    return f"set({index['max_rows']})" if method == "set" else method


def clickhouse_index_clause(index: Mapping[str, Any]) -> str:
    """``INDEX <name> <column> TYPE <type> GRANULARITY <n>``, inside CREATE TABLE or after ADD.

    ``CREATE TABLE`` declares an index with this clause and ``ALTER TABLE ... ADD`` takes the same
    one, so an in-place build and a new table cannot disagree about what the index is.
    """
    if index_method(index) not in CLICKHOUSE_METHODS:
        raise EngineError(
            f"index {index['name']!r} is not a ClickHouse data-skipping index; this engine has "
            f"{list(CLICKHOUSE_METHODS)}"
        )
    indexed = list(index["columns"])
    if len(indexed) != 1:
        raise EngineError(
            f"the data-skipping index {index['name']!r} must summarise exactly one column"
        )
    (column,) = indexed
    return (
        f"INDEX {_quote_backtick(str(index['name']))} {_quote_backtick(str(column))} "
        f"TYPE {_skip_index_type(index)} GRANULARITY {index['granularity']}"
    )


def _clickhouse_statements(
    layout: PhysicalLayout, keys: Mapping[str, Sequence[str]]
) -> tuple[str, ...]:
    legacy = [index for index in layout.indexes if index_method(index) not in CLICKHOUSE_METHODS]
    if legacy:
        raise EngineError(
            f"the layout carries {len(legacy)} index definitions and this engine has no "
            f"B-tree to put them in. A ClickHouse index is a data-skipping index with a type and a "
            f"granularity, so this map was built for another dialect."
        )
    statements: list[str] = []
    for entity, table in sorted(layout.tables.items()):
        cols, key = _columns_and_key(layout, entity, keys)
        missing = [column for column in key if column not in cols]
        if missing:
            raise EngineError(
                f"the key of {entity!r} names columns the layout does not have: {missing}. In "
                f"ClickHouse the key becomes ORDER BY, so this would produce a table that cannot "
                f"be created rather than one with a missing constraint."
            )
        where = f"table {table!r}"
        # ORDER BY is the key, in declared order unless the layout gives a physical order. That
        # order is positional and carries meaning: it decides which prefixes of the key can prune
        # granules, so sorting it would change the table's performance behind an identical map.
        ordered = effective_key(
            where, entity=entity, key=key, key_order=layout.key_order, error=EngineError
        )
        partition = partition_expression(
            where,
            entity=entity,
            key=key,
            partition=layout.partition_by.get(entity),
            error=EngineError,
        )
        parts = [
            f"{_quote_backtick(c)} {_rendered_type(c, t)}"
            for c, t in sorted(cols.items())
        ]
        # Indexes inline: `CREATE TABLE IF NOT EXISTS` never adds one to an existing table, and a
        # separate ALTER would be a mutation over every existing part.
        for index in _sorted_indexes(layout):
            if str(index["entity"]) == entity:
                parts.append(clickhouse_index_clause(index))
        partition_clause = (
            ""
            if partition is None
            else f"PARTITION BY {partition[0]}({_quote_backtick(partition[1])}) "
        )
        order = ", ".join(_quote_backtick(c) for c in ordered)
        statements.append(
            f"CREATE TABLE IF NOT EXISTS {_quote_backtick(table)} ({', '.join(parts)}) "
            f"ENGINE = ReplacingMergeTree {partition_clause}ORDER BY ({order})"
        )
    return tuple(statements)


def _no_statements(layout: PhysicalLayout, keys: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    """No DDL, because this engine's schema is not ours to create.

    An empty tuple rather than a raise, and the difference matters. "Run nothing" is the *correct*
    action for a caller preparing a fixed-schema engine: the storage exists the moment the engine
    opens its data directory, and the client's obligation is that their model matches the shape -
    which ``default_layout`` has already enforced by the time a layout exists to render.

    Raising would push the branch out to every caller, which is the shape of the defect this module
    was extracted to remove. What the empty tuple loses is the *explanation*, and
    :func:`schema_is_fixed` supplies that to anybody printing one - the control plane's placement
    report does, because "here is the schema we chose for you: (nothing)" needs a sentence after it.
    """
    if layout.key_order or layout.partition_by or layout.indexes:
        raise EngineError(
            "this engine's schema is fixed in its own source, so a physical design - key order, "
            "partition or indexes - cannot be applied to it. A map that declared one and got the "
            "fixed table anyway would be a storage decision silently dropped."
        )
    return ()


TOKENS_FIELD: Final = "__sde_tokens"
"""Where a document keeps the search tokens of each text field (format contract 7l).

An object with one keyword array per `keyword` field, computed by the library at write: the tokens
of the field's text, distinct and sorted. The engine's own analyzer is not used, because it does
not normalise to NFC - a decomposed accent would be cut into two tokens, and the row would never be
a candidate for the word it spells - and the library's rule is the answer anyway. The field is the
library's and is stripped from every row read back, as the write generation column is elsewhere.
"""

_ELASTICSEARCH_TYPES = frozenset(
    {"boolean", "integer", "long", "float", "double", "keyword", "keyword/uuid", "date",
     "long/timestamp", "long/timestamptz"}
)
_ELASTICSEARCH_DECIMAL = re.compile(r"long/decimal\(([1-9]|1[0-8]),([0-9]|1[0-8])\)")


def elasticsearch_property(kind: str) -> dict[str, Any]:
    """The mapping of one column: its Elasticsearch type, and the neutral type when that is needed
    to read the value back - the two halves of a layout's column type (``long/timestamptz``)."""
    decimal = _ELASTICSEARCH_DECIMAL.fullmatch(kind)
    if kind not in _ELASTICSEARCH_TYPES and (
        decimal is None or int(decimal.group(2)) > int(decimal.group(1))
    ):
        raise EngineError(
            f"{kind!r} is not a column type this library maps in Elasticsearch: it maps "
            f"{sorted(_ELASTICSEARCH_TYPES)} and long/decimal(p,s) up to eighteen digits"
        )
    native, _, neutral = kind.partition("/")
    field: dict[str, Any] = {"type": native}
    if native == "date":
        # Only `yyyy-MM-dd`: the default format would also take an instant, and a date that was an
        # instant somewhere else is a day off somewhere.
        field["format"] = "strict_date"
    if neutral:
        field["meta"] = {"sde_type": neutral}
    return field


def elasticsearch_mapping(
    layout: PhysicalLayout, entity: str, keys: Mapping[str, Sequence[str]]
) -> dict[str, Any]:
    """The index mapping of one entity: strict, every column typed, the key and the token fields."""
    cols, key = _columns_and_key(layout, entity, keys)
    absent = [column for column in key if column not in cols]
    if absent:
        raise EngineError(
            f"the key of {entity!r} names columns the layout does not have: {absent}. A "
            f"document's _id is derived from its key, so it could not be addressed."
        )
    floating = [column for column in key if cols[column] in ("float", "double")]
    if floating:
        raise EngineError(
            f"the key of {entity!r} has a floating-point field {floating}: a document's _id is "
            f"derived from its key's exact bytes (contract 7m), and a float has none to agree on"
        )
    properties: dict[str, Any] = {}
    tokens: dict[str, Any] = {}
    for column, kind in sorted(cols.items()):
        if not column or column.startswith("__sde_") or "." in column:
            raise EngineError(
                f"{column!r} cannot be a field of an Elasticsearch document: a dot names an object "
                f"path, and names starting with __sde_ are the library's own"
            )
        properties[column] = elasticsearch_property(kind)
        if kind == "keyword":
            tokens[column] = {"type": "keyword"}
    if tokens:
        properties[TOKENS_FIELD] = {"properties": tokens}
    return {
        "_meta": {"sde": {"entity": entity, "key": list(key)}},
        "dynamic": "strict",
        "properties": properties,
    }


def _elasticsearch_statements(
    layout: PhysicalLayout, keys: Mapping[str, Sequence[str]]
) -> tuple[str, ...]:
    """One index per entity, as the canonical JSON of what creates it.

    A statement here is a document rather than SQL: ``{"index": name, "mappings": {...}}``, which
    the adapter sends as ``PUT /name``. Canonical, so that two libraries render the same bytes and
    the vectors can pin them as they pin DDL. Creating an index that exists is refused by the
    engine, which the adapter treats as the ``IF NOT EXISTS`` of the other dialects and follows by
    comparing what exists with this.
    """
    if layout.key_order or layout.partition_by or layout.indexes:
        raise EngineError(
            "Elasticsearch takes no physical design from a map - key order, partition or indexes "
            "- because every field it maps is indexed and a document has no key order. A map "
            "that declared one and got the plain index would be a storage decision silently "
            "dropped."
        )
    statements = []
    for entity in sorted(layout.tables):
        index = layout.tables[entity]
        refusal = index_name_refusal(index)
        if refusal is not None:
            raise EngineError(f"{index!r} cannot be an Elasticsearch index: {refusal}")
        mapping = elasticsearch_mapping(layout, entity, keys)
        statements.append(canonical_str({"index": index, "mappings": mapping}))
    return tuple(statements)


_BY_DIALECT = {
    "postgres": _postgres_statements,
    "clickhouse": _clickhouse_statements,
    "orderbook": _no_statements,
    "elasticsearch": _elasticsearch_statements,
}

# A dialect this library types columns for and cannot render DDL for would be a map it can build and
# not apply, so the two lists have to be the same list.
assert set(_BY_DIALECT) == set(DIALECTS), sorted(set(_BY_DIALECT) ^ set(DIALECTS))

# Quoting is not the same list, and the exception is named rather than absorbed: a fixed-schema
# engine never has an identifier of ours to escape. It emits no DDL, and its query language takes
# the symbol and the exchange as string *literals* rather than identifiers. A no-op quoting function
# entered here to satisfy a symmetry would look usable and silently escape nothing the day somebody
# reached for it.
#
# Elasticsearch is the other named exception: it takes no SQL. Its identifiers travel as JSON keys
# and as one path segment of a URL, which the index-name rule (`index_name_refusal`) keeps safe.
_QUOTED = set(DIALECTS) - FIXED_SCHEMA - {"elasticsearch"}
assert set(QUOTE) == _QUOTED, sorted(set(QUOTE) ^ _QUOTED)


def schema_is_fixed(dialect: str) -> bool:
    """Whether this engine imposes its own schema, so an empty statement list means "nothing to do".

    The one public way to tell that apart from "no tables in this layout". A caller that never asks
    still behaves correctly - creating nothing is right - but a caller *reporting* what the client
    must do has a different sentence to write, and guessing which by testing the dialect string
    would put the set of fixed-schema engines in two places.
    """
    if dialect not in _BY_DIALECT:
        raise EngineError(
            f"unknown dialect {dialect!r}; this library renders {sorted(_BY_DIALECT)}. Answering "
            f"False would say 'that engine takes DDL from us' about an engine it has never heard "
            f"of."
        )
    return dialect in FIXED_SCHEMA


def schema_statements(
    layout: PhysicalLayout, *, keys: Mapping[str, Sequence[str]], dialect: str
) -> tuple[str, ...]:
    """The statements that would create this layout, in the order they must run.

    Idempotent by construction - every statement is ``IF NOT EXISTS`` - because an application
    restarting must not reapply DDL and two instances starting at once must not race. Anything
    beyond creation is a migration, which carries a rollback path and a safety classification, and a
    library that quietly altered a live column would be doing the one thing this product promises
    never to do without one.

    An unknown dialect raises. Falling back to ANSI would emit a statement that looks right, runs on
    the wrong engine, and creates a table with the wrong storage semantics.
    """
    try:
        build = _BY_DIALECT[dialect]
    except KeyError:
        raise EngineError(
            f"no DDL for dialect {dialect!r}; this library renders "
            f"{sorted(_BY_DIALECT)}. Refusing rather than falling back to ANSI: a statement that "
            f"looks right on the wrong engine creates a table with the wrong storage semantics."
        ) from None
    return build(layout, keys)


@dataclass(frozen=True)
class CompatibilityViews:
    """What can stand under a table's old name after a group has moved, and what cannot.

    Requirement 19.7 of the product specification: during a migration's grace period a view stays
    under the old table name, so a query somebody wrote by hand - outside the entity API, against
    the physical schema - does not fail in the second of the switch. It is removed with the source
    when the period ends.

    ``not_possible`` is the field worth reading, because in this library's engine set it is usually
    the populated one, and the reasons are structural rather than missing work:

    - **The two engines call the table the same thing.** A layout's table name is derived from the
      entity name and nothing else, so ``postgres`` and ``clickhouse`` agree on it. There is no old
      name for a view to occupy - the name is not what moved. What moved is the dialect, and the
      sentence says so.
    - **The engine imposes its own schema.** A fixed-schema engine takes no DDL from us at all, so
      there is nowhere to put a view. Its table name *is* different, which is exactly the case a
      view would help with, and it is the case that cannot have one.

    So the honest output is often "no view, here is why, and here is what the query has to become",
    and that is a better artefact than an empty tuple: a caller who gets nothing back cannot tell
    "nothing needed" from "nothing thought about".
    """

    create: tuple[str, ...]
    """Statements to run on the **target** when reads switch, in order."""
    drop: tuple[str, ...]
    """Statements to run when the source is dropped, so the view goes with what it replaced."""
    not_possible: tuple[tuple[str, str], ...]
    """``(entity, why)`` for each table that cannot have one. Sorted by entity."""

    @property
    def complete(self) -> bool:
        """Whether every table of the group got one. False is ordinary - see the class docstring."""
        return not self.not_possible



def copy_statements(
    layout: PhysicalLayout,
    *,
    keys: Mapping[str, Sequence[str]],
    dialect: str,
    project_id: str,
    group: str,
) -> tuple[str, ...]:
    """What creates a copy's tables with their creator's mark (format contract §7r).

    Table by table in code point order of the entity, as :func:`schema_statements` orders them:
    PostgreSQL ``CREATE TABLE …`` - without ``IF NOT EXISTS``, since a table of the name is not
    taken for a copy - and ``COMMENT ON TABLE … IS '<mark>'``, which the adapter runs in one
    transaction; ClickHouse one ``CREATE TABLE … COMMENT '<mark>'``; Elasticsearch the index's
    document with ``_meta.sde.copy``. The mark is :func:`sde.ownership.copy_marker`: fixed ASCII,
    so it is written between quotes as it is. Indexes are not here: a copy's PostgreSQL indexes are
    the ones :func:`schema_statements` gives, created after its tables.
    """
    from .ownership import copy_marker

    if dialect in FIXED_SCHEMA:
        raise EngineError(
            f"a copy in {dialect} has no table to create: the engine's schema is fixed (§7a)"
        )
    out: list[str] = []
    for entity, table in sorted(layout.tables.items()):
        mark = copy_marker(project_id, group, table)
        single = replace(
            layout,
            tables={entity: table},
            columns={entity: layout.columns[entity]} if entity in layout.columns else {},
            partition_by={entity: layout.partition_by[entity]}
            if entity in layout.partition_by
            else {},
            key_order={entity: layout.key_order[entity]} if entity in layout.key_order else {},
            indexes=tuple(
                index
                for index in layout.indexes
                if dialect == "clickhouse" and str(index["entity"]) == entity
            ),
        )
        (statement,) = (
            s
            for s in schema_statements(single, keys=keys, dialect=dialect)
            if dialect == "elasticsearch" or s.startswith("CREATE TABLE ")
        )
        if dialect == "postgres":
            out.append(statement.replace("CREATE TABLE IF NOT EXISTS ", "CREATE TABLE ", 1))
            out.append(f"COMMENT ON TABLE {_quote_ansi(table)} IS '{mark}'")
        elif dialect == "clickhouse":
            create = statement.replace("CREATE TABLE IF NOT EXISTS ", "CREATE TABLE ", 1)
            out.append(f"{create} COMMENT '{mark}'")
        else:
            document = json.loads(statement)
            document["mappings"]["_meta"]["sde"]["copy"] = mark
            out.append(canonical_str(document))
    return tuple(out)

def compatibility_views(
    layout: PhysicalLayout, *, was: Mapping[str, str], dialect: str
) -> CompatibilityViews:
    """Views on the target under the table names the group had in the engine it left.

    ``layout`` is the group's layout in the target and ``was`` is entity name to the table name it
    had in the source - both from :func:`~sde.layout.default_layout`, one per dialect, so the two
    names come from the same derivation the DDL uses rather than from a caller's memory of it.

    **A view cannot cross engines, and that is why this renders on the target.** The old table is
    in the old engine; no dialect here has a way to select from another server, and the one
    PostgreSQL function that could - ``dblink`` - is refused by the control plane's read-only gate
    by name. So what this offers is for the case where somebody re-points their tool at the new
    engine and their SQL still says the old table name.

    Columns are listed rather than ``SELECT *``, so the view names exactly what the map names: a
    column added to the table later does not silently appear in a view somebody's query is
    counting on the shape of. They are listed **sorted by name, exactly as ``CREATE TABLE`` sorts
    them** - a view whose columns came out in a different order would break anything reading them
    by position, which is most of what a hand-written query does with ``SELECT *``.

    **That sort is a fix, and the sentence it replaced was false.** This function used to list the
    columns in the layout document's own order, on the stated grounds that the order was already
    sorted and a second sort would be a duplicated guarantee. It is not sorted:
    :func:`~sde.layout._neutral_columns` returns declared fields first and then a foreign-key
    column per relation, and says so in its own docstring. So for any entity with a relation - the
    ordinary case - the view listed its columns in one order and its table declared them in
    another, and a query moved verbatim onto the view read them by position and got different
    values. The test that was meant to hold this used a fixture with no relations, which is why it
    passed: a check whose fixture cannot reach the case reports on something else. Found by writing
    the ``schema/`` vectors, and ``schema/009`` now feeds a document whose columns are deliberately
    out of order, so removing either sort changes a different string and neither can hide behind
    the other.

    For ClickHouse the view reads ``FINAL``, and that is the substance rather than a detail. The
    table is a ``ReplacingMergeTree``, so a plain read returns rows the declared key should have
    collapsed until a background merge happens - which means a hand-written query moved verbatim
    to the target returns numbers that are too big, silently, and gets no error to notice. A view
    that quietly reproduced that would be worse than no view.
    """
    if dialect not in _BY_DIALECT:
        raise EngineError(
            f"no compatibility view for dialect {dialect!r}; this library renders "
            f"{sorted(_BY_DIALECT)}."
        )
    if dialect in FIXED_SCHEMA:
        return CompatibilityViews(
            create=(),
            drop=(),
            not_possible=tuple(
                (
                    entity,
                    f"{dialect} imposes its own schema and accepts no DDL from this library, so "
                    f"there is nowhere to put a view. Its table is {layout.tables.get(entity)!r} "
                    f"and the old name was {was.get(entity)!r}: a query naming the old one has to "
                    f"be edited.",
                )
                for entity in sorted(layout.tables)
            ),
        )

    if dialect == "elasticsearch":
        # A group can arrive here by a move, but a query written by hand against a SQL table is
        # not one an index can answer under the old name: there is no view to keep it working.
        return CompatibilityViews(
            create=(),
            drop=(),
            not_possible=tuple(
                (
                    entity,
                    f"Elasticsearch takes no SQL, so a view of a SQL table has no equivalent "
                    f"here. Its index is {layout.tables.get(entity)!r} and the old name was "
                    f"{was.get(entity)!r}: a query naming the old one has to be rewritten.",
                )
                for entity in sorted(layout.tables)
            ),
        )

    quote = QUOTE[dialect]
    # Idempotent like every statement `schema_statements` renders, and the two dialects spell that
    # differently - measured against both servers rather than assumed. PostgreSQL has no
    # `CREATE VIEW IF NOT EXISTS`: it is a syntax error, and the first draft of this function had
    # one. `CREATE OR REPLACE VIEW` is idempotent there and running it twice is a no-op.
    opening = "CREATE OR REPLACE VIEW" if dialect == "postgres" else "CREATE VIEW IF NOT EXISTS"
    final = " FINAL" if dialect == "clickhouse" else ""
    create: list[str] = []
    drop: list[str] = []
    not_possible: list[tuple[str, str]] = []
    for entity, table in sorted(layout.tables.items()):
        old = was.get(entity)
        if old is None:
            not_possible.append(
                (
                    entity,
                    f"the source layout gives no table for {entity!r}, so there is no old name to "
                    f"stand in for.",
                )
            )
            continue
        if old == table:
            not_possible.append(
                (
                    entity,
                    f"both engines call this table {table!r}, so the name is not what moved - the "
                    f"dialect is."
                    + (
                        f" A query moved here verbatim must read `FROM {quote(table)} FINAL`: the "
                        f"table is a ReplacingMergeTree, so without it a row written twice "
                        f"under one key is counted twice until a background merge collapses it - "
                        f"measured, two rows against one."
                        if dialect == "clickhouse"
                        else ""
                    ),
                )
            )
            continue
        cols = layout.columns.get(entity, {})
        if not cols:
            raise EngineError(f"the layout gives no columns for {entity!r}")
        # Sorted by name, which is what `CREATE TABLE` does. See the docstring: reading this order
        # off the document instead was wrong, and wrong in a way one fixture could not show.
        selected = ", ".join(quote(column) for column in sorted(cols))
        create.append(f"{opening} {quote(old)} AS SELECT {selected} FROM {quote(table)}{final}")
        drop.append(f"DROP VIEW IF EXISTS {quote(old)}")
    return CompatibilityViews(
        create=tuple(create), drop=tuple(drop), not_possible=tuple(not_possible)
    )
