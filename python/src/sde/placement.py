"""The placement map: where every group lives, and where every operation goes.

The map is the only instruction this library takes from outside. It says which engine holds each
group, what the physical layout there is, and - optionally - which materialisation each operation
shape should be routed to. Because it decides where data is written, it is the one input that
refuses rather than degrades: a bad signature, a mismatched model version or an unknown contract
version all stop the library from starting.

Two things about signing are worth stating plainly, because open-sourcing the library changes how
they read.

Publishing this code does not weaken the map. The public key lives here, the private key lives in
the control plane, and a reader seeing that maps are verified is reassured rather than informed of a
weakness. A signature is not a secret.

And a map with no signature at all is a *valid* map. That is the no-account mode: write a map by
hand, point the library at it, and everything works with no key, no account and no network. It is a
documented, supported way to use this library rather than a gap - which is also the honest answer to
anyone asking what happens if they stop paying us. What is refused is the middle case: a map that
carries a signature, thereby claiming to come from us, when we have no key to check that claim
against.
"""

from __future__ import annotations

import base64
import hashlib
import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, Final, NoReturn, TypeVar

from .canonical import CanonicalError, canonical_bytes
from .errors import MapError
from .generation import DRAIN_TABLE, EPOCH_COLUMN, MAX_EPOCH, json_numbers
from .logging import log
from .model import LogicalModel
from .physical import (
    PHYSICAL_DESIGN_SINCE,
    check_against_model,
    parse_indexes,
    parse_key_order,
    parse_partition_by,
    physical_name_refusal,
)

__all__ = [
    "BACKFILL_TABLE",
    "RESERVED_TABLES",
    "GroupPlacement",
    "Materialization",
    "PhysicalLayout",
    "PlacementMap",
    "load_map",
]


@dataclass(frozen=True)
class PhysicalLayout:
    """What the group looks like inside one engine.

    This is ours to choose and ours to change, which is the entire reason the client's code never
    names a table. Everything here is derived by the planner and simply obeyed by the library.
    """

    tables: Mapping[str, str]
    columns: Mapping[str, Mapping[str, str]]
    indexes: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    partition_by: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    """Entity -> ``{"field", "granularity"}``, contract 5. See :mod:`sde.physical`."""
    key_order: Mapping[str, Sequence[str]] = field(default_factory=dict)
    """Entity -> its key columns in physical order, contract 5. Absent: the declared order."""

    def table_for(self, entity: str) -> str:
        try:
            return self.tables[entity]
        except KeyError:
            raise MapError(
                f"the layout has no table for {entity!r}. The map claims to place a group that "
                "contains this entity, so this is a defect in the map rather than something the "
                "library can work around."
            ) from None


@dataclass(frozen=True)
class Materialization:
    """One physical copy of a group in one engine."""

    id: str
    engine: str
    layout: PhysicalLayout
    lag_budget_ms: int | None = None

    @property
    def is_source(self) -> bool:
        return self.lag_budget_ms is None


@dataclass(frozen=True)
class GroupPlacement:
    group: str
    source: Materialization
    derived: tuple[Materialization, ...] = ()
    also_write: tuple[Materialization, ...] = ()
    """Derived copies that writes are **also** sent to, additionally and never authoritatively.

    This is how a migration reaches the library, and the reason there is no phase name anywhere in
    the map. A library does not need to know what ``DUAL_WRITE`` means; it needs to know where
    writes go and where reads go, and both of those were already things a map says. Putting the
    phase in the document as well would be a second representation of a fact the fan-out and the
    routing table already carry - and a signed document with two representations of one fact is one
    that can contradict itself.

    Empty for every map that is not mid-migration, and the key is absent rather than empty then, for
    the reason ``partition_by`` is: absent says "not doing this", and an empty list says "considered
    and chose none", which is a stronger claim and a false one.
    """

    write_epoch: int | None = None

    def all(self) -> tuple[Materialization, ...]:
        return (self.source, *self.derived)

    def by_id(self, mat_id: str) -> Materialization:
        for mat in self.all():
            if mat.id == mat_id:
                return mat
        raise MapError(
            f"group {self.group!r} has no materialisation {mat_id!r}, but the routing table points "
            "at it. The map is internally inconsistent."
        )


@dataclass(frozen=True)
class PlacementMap:
    contract: int
    model_version: str
    map_version: int
    groups: Mapping[str, GroupPlacement]
    routing: Mapping[str, str]
    signed: bool
    verified_with: str | None = None
    """Which of the caller's public keys verified this map, by the caller's own name for it.

    ``None`` for an unsigned map and also for one verified against a bare key, where there was no
    name to report; :attr:`signed` tells those apart. A default is allowed here because this field
    is *reported* and never acted on - nothing routes or writes differently because of it - unlike
    the dialect in a materialisation plan, which has no default precisely because a wrong one
    produces a document that verifies and cannot be applied.

    Public because a rotation needs it. Adding a key is safe and reversible; **removing** one is
    the irreversible half, and a client cannot know when the old key is safe to drop without
    seeing which key the maps they are actually receiving were signed with.
    """

    project_id: str | None = None
    fingerprint: str | None = field(default=None, init=False)

    def placement_of(self, group: str) -> GroupPlacement:
        try:
            return self.groups[group]
        except KeyError:
            raise MapError(
                f"no placement for group {group!r}. Every group in the model needs one: a group "
                "with "
                "nowhere to live is not a slow path, it is an unanswerable operation."
            ) from None


MAP_CONTRACT = 6
"""The placement map's format version, which is not the IR's - see :data:`sde.model.CONTRACT`.

Six since 2 October 2026, for a group that carries **no write generation** (:data:`UNFENCED_SINCE`):
a group whose engine cannot fence writes - our own orderbook engine - in a map whose other groups
are generation-bearing. Contracts 4 and 5 require ``write_epoch`` in every group, so a contract-5
library refuses such a document whole, which is the right answer: it would refuse to open a session
on it anyway, since its engine has no fences to check.

Five since 23 September 2026, for the physical design vocabulary (:mod:`sde.physical`): the order
of a key, a time partition, and index methods. An earlier library would ignore ``"method": "brin"``
and build a B-tree from the same document, which is a loosening and therefore a bump. A contract-5
library reads contracts 1 to 4 with their meaning unchanged, and refuses the new keys in them.

Two was for ``also_write``, which a contract-1 library would ignore while a contract-2 one honours
it: the same document, two different sets of engines written to, and the difference decided by
which version happens to be installed. That is a loosening, and section 11 of the contract says a
loosening bumps the number.

Three since 7 September 2026, and the reason is not a new key. The rendered ClickHouse timestamp
moved from `DateTime64(3)` to `DateTime64(6)` so that it matches PostgreSQL, which changed what
this library believes the two dialects keep - and therefore whether it accepts a `also_write` map
between them. A contract-2 library refuses a fan-out that a contract-3 one performs, on the same
document, which is the loosening section 11 says bumps the number.
"""

UNFENCED_SINCE = 6
"""The contract from which a group's ``write_epoch`` may be **absent**, and what absence means.

Absent: this group's writes carry no generation, because its engine cannot fence them. Not ``null``,
which is refused like any other value that is not a positive safe integer - a canonical document has
no values that stand in for a missing key. Two rules come with it, one here and one in the session:

- **The group has only a source.** A maintained copy and a fan-out exist only through a migration,
  and a migration needs the generations this group does not carry, so ``derived`` and
  ``also_write`` in such a group are refused at load. That is checkable from the document alone.
- **Its engine has no fences, and a generation-bearing group's engine has them.** A map names
  engines by name and carries no dialect, so this is answerable only where the adapters are, and
  :func:`sde.generation.validate_generations` refuses both mismatches when a session opens.

Contract 6 keeps everything contract 5 reads, physical design included.
"""

ALSO_WRITE_SINCE = 2
"""The contract that introduced ``also_write``.

A document declaring an earlier contract and carrying the key is refused. That is a *tightening* -
no bump - and it exists because of who makes the mistake: a producer that grew the key and forgot to
raise the number, which is exactly what happened on the control-plane side of the very change that
added it. Honouring the key anyway would mean an old library ignoring the fan-out while a new one
performs it, on the same document.
"""

MAP_CONTRACT_FLOOR = 1
"""The oldest map format this library still reads.

**Backwards compatible, forwards strict**, and the asymmetry is knowledge rather than kindness: we
know exactly what contract 1 was, and every contract-1 document is a valid contract-2 one with a key
absent - which reads as "no dual write", a complete and correct meaning. What came *after* this
library cannot be known, so a higher number is refused rather than interpreted, which is the case
the original message argued for.

The alternative - strict equality, as this library did until contract 2 - couples a library upgrade
to a control-plane action: a client would have to be issued a new map before they could start. For
the no-account mode that is worse than inconvenient, because there is nobody to issue them one and
the promise was that hand-writing a map is enough.
"""

WATERMARK_TABLE = "sde_map_state"
"""The table this library keeps its map bookkeeping in - see :mod:`sde.watermark`.

Defined here rather than there because the reservation is a property of the map format, and because
``watermark.py`` imports this module: a layout naming this table is refused when the map is loaded.

A client entity called ``SdeMapState`` would derive this table name from the model, and the refusal
below catches that too - at map load, which for a map we issue means at issuance, since `issue()`
parses its own output with this parser. The message names the fix, which is to rename the entity.
"""

BACKFILL_TABLE = "sde_backfill_state"
"""The table this library keeps its backfill progress in - see :mod:`sde.migration`.

The second of these, and the reason the refusal below is written over a set rather than over one
name: a bookkeeping table whose name is not reserved is a table a client's model can collide with,
and the collision is silent in the direction that matters - we would read their rows as progress and
write progress into their table.
"""

RESERVED_TABLES: Mapping[str, str] = {
    WATERMARK_TABLE: (
        "the highest map version applied against an engine, which is what stops an older map "
        "from being loaded over a newer one"
    ),
    BACKFILL_TABLE: (
        "how many rows of each entity a migration has copied into an engine, which is what lets "
        "an interrupted backfill resume instead of starting over"
    ),
}
"""Table names this library owns, and what each one holds.

A mapping rather than a set so the refusal can say what the collision would break. "This name is
reserved" sends the reader to our source; "this name holds the backfill marker" tells them why
their entity cannot have it.
"""

_AUTO = object()


def _layout(raw: Mapping[str, Any], where: str, *, contract: int) -> PhysicalLayout | object:
    """Parse a layout, or report that it asked to be derived.

    ``{"auto": true}`` is what makes a hand-written map a few lines rather than a full schema
    written out by hand. Without it the no-account mode from requirement 12.5 would be technically
    true and practically unusable, which is the same as not having it.

    It derives a **PostgreSQL** layout, always, and that is a limit rather than a default worth
    changing quietly. A layout has no dialect in it and the map names an engine by *name*, not by
    dialect - deliberately, since reasoning from an engine's name is what this library refuses
    everywhere - so there is nothing here from which the right dialect could be known. A
    hand-written map for ClickHouse or for the orderbook engine therefore needs an explicit layout,
    and both of those engines refuse a PostgreSQL-derived one rather than applying it: ClickHouse
    because it carries indexes it has no B-tree for, the orderbook engine because the table is not
    the one name its storage has. Fails closed, in other words, but the message names the symptom.
    Making ``auto`` dialect-aware means a new key in a signed document, which is a loosening of the
    format and so a contract bump in every language at once - see section 11.
    """
    if not isinstance(raw, dict):
        raise MapError(f"{where}: layout must be an object")
    if raw.get("auto") is True:
        if len(raw) != 1:
            raise MapError(
                f"{where}: a layout is either auto or explicit, not both. Two sources of truth for "
                "a "
                "schema is how a column ends up existing in one place and not the other."
            )
        return _AUTO
    tables = raw.get("tables")
    if not isinstance(tables, dict) or not tables:
        raise MapError(
            f"{where}: layout needs a non-empty 'tables' mapping entity -> table name, "
            'or {"auto": true} to have one derived from the model'
        )
    # Names, in name order (format contract §8a). `str(table)` used to read a number as a table
    # name here and TypeScript compared it as it was, so `5` was a table in one library and not in
    # the other - found by the C++ library, which has to give a value a type to read it at all.
    for entity in sorted(tables):
        table = tables[entity]
        if not isinstance(table, str) or not table:
            raise MapError(f"{where}: tables[{entity!r}] must be a table name, not {table!r}")
        refusal = physical_name_refusal(table)
        if refusal:
            raise MapError(f"{where}: tables[{entity!r}]: {refusal}")
    for name, holds in RESERVED_TABLES.items():
        reserved = sorted(entity for entity, table in tables.items() if str(table) == name)
        if reserved:
            raise MapError(
                f"{where}: {reserved} would be stored in a table called {name!r}, which this "
                f"library keeps its own bookkeeping in - {holds}. A client table under that name "
                f"would be read as bookkeeping and written to as bookkeeping. Rename the table; "
                f"the name is yours to choose everywhere else."
            )
    columns = _columns(raw.get("columns"), where)
    if contract < PHYSICAL_DESIGN_SINCE:
        # Before contract 5 `partition_by` had no meaning, and the refusal is the whole point: the
        # key was parsed, emitted by the control plane when non-empty, and **no renderer ever
        # applied it** - a layout declaring it produced an unpartitioned table and said nothing.
        # A contract-4 document may not start meaning something by it now (`errors/037`).
        if raw.get("partition_by"):
            raise MapError(
                f"{where}: this layout declares partition_by in a document declaring map contract "
                f"{contract}, where no library renders it - the table would be created "
                f"unpartitioned and nothing would say so. Partitioning is map contract "
                f"{PHYSICAL_DESIGN_SINCE}; remove the key or raise the contract."
            )
        if "key_order" in raw:
            raise MapError(
                f"{where}: key_order is map contract {PHYSICAL_DESIGN_SINCE} and this document "
                f"declares {contract}. A library of that contract would ignore it and order the "
                f"key as declared, so one document would build two different tables."
            )
        key_order: dict[str, tuple[str, ...]] = {}
        partition_by: dict[str, dict[str, str]] = {}
    else:
        key_order = parse_key_order(raw.get("key_order", {}), where, tables=tables)
        partition_by = parse_partition_by(raw.get("partition_by", {}), where, tables=tables)
    return PhysicalLayout(
        tables=dict(tables),
        columns=columns,
        indexes=parse_indexes(
            raw.get("indexes"), where, tables=tables, columns=columns, contract=contract
        ),
        partition_by=partition_by,
        key_order=key_order,
    )


def _columns(raw: Any, where: str) -> dict[str, dict[str, str]]:
    """Entity -> column -> the engine's type name, or nothing.

    `raw.get("columns") or {}` read `false` and `[]` as no columns, `dict(v)` turned a list of pairs
    into columns and crashed on a string, and TypeScript took whatever arrived. Refused now, in name
    order, with the contract's error.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise MapError(
            f"{where}: columns maps an entity to an object of column name -> type, not {raw!r}"
        )
    out: dict[str, dict[str, str]] = {}
    for entity in sorted(raw):
        types = raw[entity]
        if not isinstance(types, dict):
            raise MapError(
                f"{where}: columns[{entity!r}] must be an object of column name -> type, not "
                f"{types!r}"
            )
        for column in sorted(types):
            kind = types[column]
            refusal = physical_name_refusal(column)
            if refusal:
                raise MapError(f"{where}: columns[{entity!r}]: {refusal}")
            if not isinstance(kind, str) or not kind:
                raise MapError(
                    f"{where}: columns[{entity!r}][{column!r}] must be a type name, not {kind!r}"
                )
        out[entity] = dict(types)
    return out


def _lag_budget(lag: Any, where: str) -> int:
    """A non-negative integral number. `int(lag)` truncated `1.5`, read `"30000"` and `True`, and
    TypeScript's `Number(lag)` read some of those another way."""
    integral = (isinstance(lag, int) and not isinstance(lag, bool)) or (
        isinstance(lag, float) and lag.is_integer()
    )
    if not integral or lag < 0:
        raise MapError(
            f"{where}: lag_budget_ms must be a non-negative integer number of milliseconds, not "
            f"{lag!r}"
        )
    return int(lag)


def _also_write(
    raw: Any,
    where: str,
    *,
    contract: int,
    source: Materialization,
    derived: tuple[Materialization, ...],
) -> tuple[Materialization, ...]:
    """The derived copies writes are additionally sent to. Four refusals, each with its failure.

    Validated here rather than at the first write, for the reason the routing table was moved here:
    a map is a document handed over once and obeyed for months, so a defect in it should be found
    when it arrives and not by the request that happens to touch it. During a migration that request
    is a write, and the failure mode is a write that goes to one engine when the map says two.
    """
    if raw is None:
        return ()
    if contract < ALSO_WRITE_SINCE:
        raise MapError(
            f"{where}: this map declares format contract {contract} and uses 'also_write', which "
            f"contract {ALSO_WRITE_SINCE} introduced. Refused rather than honoured, and the reason "
            f"is who makes this mistake: a producer that grew the key and forgot to raise the "
            f"number. Honouring it would mean a contract-1 library ignoring the fan-out while a "
            f"contract-2 one performs it - the same document, two sets of engines written to - "
            f"which is the whole failure the version exists to prevent."
        )
    if not isinstance(raw, list) or not raw:
        raise MapError(
            f"{where}: 'also_write' is a non-empty list of materialisation ids, or absent. Absent "
            f"means writes go to the source alone; an empty list would be a claim that fan-out was "
            f"considered and none chosen, which is a stronger thing to say and not what the "
            f"planner means when it omits the key."
        )
    by_id = {m.id: m for m in derived}
    out: list[Materialization] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str):
            raise MapError(f"{where}: 'also_write' holds materialisation ids, not {entry!r}")
        if entry == source.id:
            raise MapError(
                f"{where}: 'also_write' names the source {entry!r}. The source is where writes "
                f"already land - listing it would either write the row twice or read as though the "
                f"source were somehow optional, and both are worse than the refusal."
            )
        if entry in seen:
            raise MapError(
                f"{where}: 'also_write' names {entry!r} twice. Two identical fan-out targets is "
                f"either a duplicated row or a document nobody meant to write."
            )
        if entry not in by_id:
            raise MapError(
                f"{where}: 'also_write' names {entry!r}, which is not a derived materialisation of "
                f"this group. It has {sorted(by_id)}. A fan-out target that does not exist is a "
                f"write with nowhere to go, and during a migration that is a row the copy never "
                f"receives."
            )
        seen.add(entry)
        out.append(by_id[entry])
    return tuple(out)


def _materialization(
    raw: Mapping[str, Any], where: str, *, source: bool, contract: int
) -> Materialization:
    if not isinstance(raw, dict):
        raise MapError(f"{where}: expected an object")
    for required in ("id", "engine", "layout"):
        if required not in raw:
            raise MapError(f"{where}: materialisation is missing {required!r}")
    lag = raw.get("lag_budget_ms")
    if source and lag is not None:
        raise MapError(
            f"{where}: the source materialisation cannot have a lag budget. The source is where "
            "writes land, so it is by definition not behind anything."
        )
    if not source and lag is None:
        raise MapError(
            f"{where}: a derived materialisation needs lag_budget_ms. Without it nobody - not the "
            "client, not the monitoring - can tell whether it is healthy or hours behind."
        )
    layout = _layout(raw["layout"], where, contract=contract)
    # Strings, not `str(...)`: `str(True)` is "True" here and `String(true)` is "true" in
    # TypeScript, so one map named two different copies in two libraries.
    if not isinstance(raw["id"], str):
        raise MapError(f"{where}: a materialisation id is a string, not {raw['id']!r}")
    if not isinstance(raw["engine"], str):
        raise MapError(f"{where}: an engine is named by a string, not {raw['engine']!r}")
    return Materialization(
        id=raw["id"],
        engine=raw["engine"],
        layout=layout,  # type: ignore[arg-type]
        lag_budget_ms=None if lag is None else _lag_budget(lag, where),
    )


# P-256 (secp256r1), for telling a point on the curve from 65 bytes that are not one without
# needing the 'signed' extra: y^2 = x^3 - 3x + b over the field of P256_P (SEC 2, section 2.4.2).
P256_P: Final = 2**256 - 2**224 + 2**192 + 2**96 - 1
P256_B: Final = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
P256_N: Final = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _key_problem(value: bytes) -> str | None:
    """Why ``value`` is not a public key a map is verified with, or ``None`` when it is one: 32
    bytes of Ed25519, or 65 bytes of an uncompressed SEC1 point on P-256 (ES256)."""
    if len(value) == 32:
        return None
    if len(value) != 65:
        return (
            f"{len(value)} bytes and an Ed25519 public key is 32, a P-256 public key (an "
            f"uncompressed SEC1 point) 65"
        )
    if value[0] != 4:
        return (
            f"65 bytes whose first is 0x{value[0]:02x}: a P-256 key is an uncompressed point, "
            f"whose first byte is 0x04"
        )
    x, y = int.from_bytes(value[1:33], "big"), int.from_bytes(value[33:], "big")
    if x >= P256_P or y >= P256_P or (y * y - (x * x * x - 3 * x + P256_B)) % P256_P != 0:
        return "65 bytes that are not a point on P-256"
    return None


def _key_alg(value: bytes) -> str:
    return "ed25519" if len(value) == 32 else "es256"


def _key_set(public_key: bytes | Mapping[str, bytes]) -> tuple[tuple[str, bytes], ...]:
    """Normalise what the caller supplied into named keys, refusing what cannot be a key.

    A bare ``bytes`` is the ordinary case and keeps the empty name, because the caller gave us no
    name to report back. A mapping is the rotation case, and the names are the caller's own: what a
    rotation runbook needs is not a key but something to *remove*, and "remove k1" is only an
    instruction if k1 is what they wrote in their configuration.

    A key of the wrong length is refused here rather than left to fail verification. It is the
    client's configuration, and a rotation that silently did not take effect - because the new key
    was pasted a byte short - is the failure mode this whole mechanism exists to avoid. Before this
    it raised a bare ``ValueError`` out of ``load_map`` on the application's start path.
    """
    pairs: tuple[tuple[str, bytes], ...]
    if isinstance(public_key, (bytes, bytearray)):
        pairs = (("", bytes(public_key)),)
    else:
        if not public_key:
            raise MapError(
                "an empty set of public keys was supplied. That is not the no-account mode - a map "
                "with no signature is - it is a configuration that can verify nothing. Pass the "
                "keys, or load an unsigned map."
            )
        pairs = tuple(sorted((str(k), bytes(v)) for k, v in public_key.items()))
    for name, value in pairs:
        problem = _key_problem(value)
        if problem is not None:
            raise MapError(
                f"the public key {name or '(unnamed)'!r} is {problem}. Refused here rather than at "
                f"verification: a key pasted a byte short would look like a map that does not "
                f"verify, and the two have completely different fixes."
            )
    return pairs


def _p1363_low_s(value: bytes) -> bool:
    """Whether ``value`` is an ES256 signature in the one form a map's takes: r and s, 32 bytes
    each, both in [1, n), and s at most n/2 - so that a document has one signature, as in
    Ed25519."""
    if len(value) != 64:
        return False
    r, s = int.from_bytes(value[:32], "big"), int.from_bytes(value[32:], "big")
    return 0 < r < P256_N and 0 < s <= P256_N // 2


def _verify_es256(key: bytes, value: bytes, payload: bytes) -> None:
    """Raise ``InvalidSignature`` unless ``value`` is ``key``'s ECDSA P-256 SHA-256 signature."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), key)
    der = encode_dss_signature(int.from_bytes(value[:32], "big"), int.from_bytes(value[32:], "big"))
    public.verify(der, payload, ec.ECDSA(hashes.SHA256()))


def _verify_signature(
    raw: Mapping[str, Any],
    public_key: bytes | Mapping[str, bytes],
    *,
    contract: int | None = None,
) -> str | None:
    """Verify, and report **which** of the caller's keys did it.

    Returns the caller's own name for the key that verified, or ``None`` when a bare key was
    supplied and there was no name to report. That does not collide with an unsigned map:
    :attr:`PlacementMap.signed` tells those two apart, and one field meaning two things is how a
    value ends up standing for four (see the coordinator's three-state answer in the engine).

    **Every key is tried, and ``key_id`` only decides the order.** The signature block is excluded
    from the signed payload in its entirety, so ``key_id`` is not covered by the signature and
    anybody can edit it. Making it authoritative would therefore be trusting an attacker's
    annotation; making it *authenticated* would mean changing what the payload is, which recomputes
    every signature ever issued and is a contract bump in every language at once. As an ordering it
    costs nothing to be wrong about: a bad hint makes verification try the keys in a worse order
    and reach the same answer.

    The cost of accepting a set is real and belongs written down here rather than in a document:
    **an old key verifies for as long as the client keeps it.** This library has no clock - it is
    never told when a map was issued, and reads the wall clock exactly once in the whole package -
    so it cannot expire a key, and that same absence is what makes "you stop paying and nothing
    breaks" true. Revocation is therefore the client removing a key from their own configuration,
    which is why the id that verified is reported: a client who cannot see which key is in use
    cannot know when the old one is safe to drop.
    """
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:  # pragma: no cover - depends on the install extra
        raise MapError(
            "this map is signed, but signature verification needs the 'signed' extra: "
            "pip install 'smart-data-engine-sdk[signed]'. The base install stays dependency-free "
            "on purpose, because a library that goes into someone's application should not drag in "
            "cryptography unless it is actually verifying something."
        ) from exc

    signature = raw["signature"]
    alg = signature.get("alg") if isinstance(signature, dict) else None
    if alg not in ("ed25519", "es256"):
        raise MapError("only ed25519 and es256 signatures are understood")
    try:
        value = base64.b64decode(signature["value"], validate=True)
    except Exception as exc:
        raise MapError("the signature is not valid base64") from exc
    if alg == "es256" and not _p1363_low_s(value):
        raise MapError(
            "an es256 signature is r and s, 32 bytes each (IEEE P1363), with both above zero and "
            "below the order of P-256 and s in its lower half: one map, one signature"
        )

    claimed = signature.get("key_id")
    claimed = str(claimed) if isinstance(claimed, str) else None
    supplied = _key_set(public_key)
    # A key of one algorithm never verifies a signature of the other: try the map's alone.
    keys = tuple(pair for pair in supplied if _key_alg(pair[1]) == alg)
    if not keys:
        raise MapError(
            f"the map is signed with {alg} and none of the {len(supplied)} key(s) supplied is an "
            f"{'Ed25519' if alg == 'ed25519' else 'ES256 (P-256)'} key: a signature with no key to "
            f"check it is refused, as an unverifiable claim"
        )
    if claimed is None:
        ordered = list(keys)
    else:
        hinted = [pair for pair in keys if pair[0] == claimed]
        ordered = hinted + [pair for pair in keys if pair[0] != claimed]

    # A placement map passes its contract and gets the map's canonical rules; a signed packet
    # envelope (cutover, staging, index build) has its own number rules and keeps the encoder's.
    payload = (
        canonical_bytes({k: v for k, v in raw.items() if k != "signature"})
        if contract is None
        else _canonical_payload(raw, contract=contract, signed=True)
    )
    for name, key in ordered:
        try:
            if alg == "ed25519":
                Ed25519PublicKey.from_public_bytes(key).verify(value, payload)
            else:
                _verify_es256(key, value, payload)
        except InvalidSignature:
            continue
        return name or None

    tried = [name or "(unnamed)" for name, _ in ordered]
    raise MapError(
        f"the map's signature does not verify against any of the {len(ordered)} key(s) supplied "
        f"({tried}); the map says it was signed with {claimed!r}. This is refused rather than "
        f"warned about: the map decides where your data is written. If a rotation is in progress, "
        f"the key named above is the one to add - and while both are configured, maps signed with "
        f"either are accepted."
    )


def load_map(
    raw: Mapping[str, Any],
    *,
    model: LogicalModel | None = None,
    public_key: bytes | Mapping[str, bytes] | None = None,
    require_signature: bool = False,
) -> PlacementMap:
    """Parse and validate a placement map, and put the outcome on the record either way.

    ``model`` is optional only so that the conformance vectors can exercise parsing on its own; in
    an application it is always passed, because a map for a different model version has to be
    refused rather than half-applied.

    Both outcomes are logged, and the pair is the point. Until this wrapper existed the only line
    a map load produced was ``sde.map.unsigned``, which fired **only** when the map had no
    signature - so the one thing this library said about a map was said exclusively to clients
    without an account. That is the shape requirement 12.6 forbids, arrived at from the other
    direction: not a complaint anybody wrote, but a line that exists in one mode because nobody
    wrote the other one.

    So the event is the same in both modes and the mode is a **field**. That is what the closed
    vocabulary is for - structured fields, and no interpolated values in the event name - and it
    means the account-free mode emits no event the account mode does not. ``forward_only`` is the
    single thing that actually differs; the sentence explaining it lives on
    :attr:`Session.rollback_protection`, where a client can read it rather than grep for it.

    A refusal is logged too, because ``MapError`` reaches the application while the log reaches the
    operator, and those are different people at four in the morning. Its ``reason`` is the
    engine-facing message, which in this library is always about structure - contract versions,
    model versions, group, engine, table and materialisation names - and never about a value: there
    is no code path by which one of the client's rows reaches a map.
    """
    try:
        placement = _parse_map(
            raw, model=model, public_key=public_key, require_signature=require_signature
        )
    except MapError as exc:
        log("sde.map.rejected", error=type(exc).__name__, reason=str(exc)[:200])
        raise
    log(
        "sde.map.loaded",
        model_version=placement.model_version,
        map_version=placement.map_version,
        signed=placement.signed,
        forward_only=placement.signed,
        key=placement.verified_with,
    )
    return placement


_SAFE = 2**53 - 1


def _unsafe_integer(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return abs(value) > _SAFE
    if isinstance(value, dict):
        return any(_unsafe_integer(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_unsafe_integer(item) for item in value)
    return False


def _canonical_payload(raw: Mapping[str, Any], *, contract: int, signed: bool) -> bytes:
    """The bytes a signature covers and a fingerprint hashes: the map without its signature.

    From contract 4 a document's numbers are safe integers (section 7d): JavaScript reads anything
    past 2^53 - 1 as a nearby double, so one document would be signed over one number and read as
    another. This library encoded any integer, TypeScript refused them, and a signed map with no
    canonical form left both loaders as their encoder's error rather than a map error.
    """
    payload = {key: value for key, value in raw.items() if key != "signature"}
    try:
        if contract >= 4 and _unsafe_integer(payload):
            raise CanonicalError("an integer outside the safe range of 2^53 - 1")
        return canonical_bytes(payload)
    except CanonicalError as exc:
        if contract >= 4:
            raise MapError("contract 4 requires a canonically encodable placement map") from exc
        if signed:
            raise MapError(
                "this map is signed and its payload has no canonical form, so no signature over "
                f"it can verify: {exc}"
            ) from exc
        raise


def _require_canonical_text(value: Any) -> None:
    """Reject ambiguous identifiers; normalizing here could silently choose another SQL object."""
    if isinstance(value, str):
        if value != unicodedata.normalize("NFC", value) or any(
            0xD800 <= ord(char) <= 0xDFFF for char in value
        ):
            raise MapError(
                "placement map payload strings and member names must be Unicode scalar text in NFC"
            )
    elif isinstance(value, dict):
        for key, child in value.items():
            _require_canonical_text(key)
            _require_canonical_text(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _require_canonical_text(child)


def _parse_map(
    raw: Mapping[str, Any],
    *,
    model: LogicalModel | None = None,
    public_key: bytes | Mapping[str, bytes] | None = None,
    require_signature: bool = False,
) -> PlacementMap:
    """The parse itself. Separate so that the reporting above wraps every refusal in it, including
    the ones added later by somebody who has not read this file."""
    if not isinstance(raw, dict):
        raise MapError("a placement map is an object")

    raw = deepcopy(dict(raw))
    candidate = raw.get("contract")
    if isinstance(candidate, (int, float)) and candidate >= 4:
        raw = json_numbers(raw)
    contract = raw.get("contract")
    if not isinstance(contract, int) or isinstance(contract, bool):
        raise MapError(
            f"this map declares format contract {contract!r}, which is not a version number. "
            f"This library reads {MAP_CONTRACT_FLOOR} to {MAP_CONTRACT}."
        )
    if contract > MAP_CONTRACT:
        raise MapError(
            f"this map declares format contract {contract} and this library implements "
            f"{MAP_CONTRACT}. Refusing rather than guessing: a version this library does not know "
            f"may say something with a key it has never heard of, and the difference between two "
            f"contract versions is exactly the kind of thing that would otherwise be interpreted "
            f"as a missing field meaning zero. Upgrade the library."
        )
    if contract < MAP_CONTRACT_FLOOR:
        raise MapError(
            f"this map declares format contract {contract} and the oldest this library still "
            f"reads is {MAP_CONTRACT_FLOOR}."
        )

    # Signatures/fingerprints normalize text, whereas database identifiers preserve its bytes.
    # The instruction payload must already have the canonical spelling. The signature block is
    # excluded: its key_id is an unauthenticated hint and cannot change the selected instruction.
    _require_canonical_text({key: value for key, value in raw.items() if key != "signature"})

    project_id = raw.get("project_id") if contract >= 4 else None
    if contract >= 4 and (
        not isinstance(project_id, str) or re.fullmatch("[0-9a-f]{32}", project_id) is None
    ):
        raise MapError("contract 4 requires a 32-digit lowercase hexadecimal project_id")
    if contract < 4 and "project_id" in raw:
        raise MapError("project_id requires placement map contract 4")

    model_version = raw.get("model_version")
    if not isinstance(model_version, str) or not model_version:
        raise MapError("the map does not say which model version it is for")
    if model is not None and model.version != model_version:
        raise MapError(
            f"this map is for model version {model_version} and your declared model is "
            f"{model.version}. Something changed in your entities; ask for a new map rather than "
            "running against this one, because the difference cannot be guessed."
        )

    map_version = raw.get("map_version")
    if not isinstance(map_version, int) or isinstance(map_version, bool) or map_version < 1:
        raise MapError(
            f"this map declares map_version {map_version!r}, which is not a version number. It "
            "used to be read as int(document.get('map_version', 0)), so a document without one "
            "loaded as version 0 - and this is the number that decides whether an older map is "
            "being replayed over a newer one against the client's own engines."
        )

    signature_present = "signature" in raw and raw["signature"] is not None
    if require_signature and not signature_present:
        raise MapError("a signature was required and this map has none")
    if signature_present:
        if public_key is None:
            raise MapError(
                "this map is signed, which is a claim that it came from us, and no public key was "
                "provided to check that claim. Either pass the key, or use an unsigned map - an "
                "unsigned map is a supported mode, an unverifiable claim is not."
            )
        verified_with = _verify_signature(raw, public_key, contract=contract)
    else:
        verified_with = None

    groups_raw = raw.get("groups")
    if not isinstance(groups_raw, dict) or not groups_raw:
        raise MapError("the map places no groups")

    groups: dict[str, GroupPlacement] = {}
    # By name, not in the document's order. A map with two defects has to refuse the same way in
    # every language (format-contract §8a): `errors/019` carries a reserved table name in one group
    # and an auto-plus-explicit layout in another, and it pinned the first only because that group
    # is written earlier in the file and both of our runtimes iterate an object in insertion order.
    # A third implementation in Go, whose maps iterate in a randomised order, failed that vector in
    # 5 of 20 runs. The routing loop below has sorted since it was written; this one had not.
    for name in sorted(groups_raw):
        body = groups_raw[name]
        where = f"group {name!r}"
        if not isinstance(body, dict) or "source" not in body:
            raise MapError(f"{where}: needs a 'source' materialisation")
        epoch = body.get("write_epoch") if contract >= 4 else None
        unfenced = contract >= UNFENCED_SINCE and "write_epoch" not in body
        if contract >= 4 and not unfenced and (
            type(epoch) is not int or not 1 <= epoch <= MAX_EPOCH
        ):
            raise MapError(
                f"{where}: contract 4 requires a positive safe write_epoch"
                if contract < UNFENCED_SINCE
                else f"{where}: contract {contract} requires a positive safe write_epoch, or no "
                f"write_epoch key for a group whose engine cannot fence writes"
            )
        if contract < 4 and "write_epoch" in body:
            raise MapError(f"{where}: write_epoch requires placement map contract 4")
        if unfenced and ("derived" in body or "also_write" in body):
            raise MapError(
                f"{where}: a group without a write generation has only a source. A maintained "
                f"copy and a fan-out exist only through a migration, and a migration needs the "
                f"write generations this group does not carry."
            )
        source = _materialization(body["source"], f"{where}.source", source=True, contract=contract)
        derived_raw = body.get("derived")
        if derived_raw is not None and not isinstance(derived_raw, list):
            raise MapError(f"{where}: 'derived' is a list of materialisations, not {derived_raw!r}")
        derived = tuple(
            _materialization(d, f"{where}.derived[{i}]", source=False, contract=contract)
            for i, d in enumerate(derived_raw or ())
        )
        ids = [m.id for m in (source, *derived)]
        if len(set(ids)) != len(ids):
            raise MapError(f"{where}: two materialisations share an id")

        groups[name] = GroupPlacement(
            write_epoch=epoch,
            group=name,
            source=source,
            derived=derived,
            also_write=_also_write(
                body.get("also_write"),
                where,
                contract=contract,
                source=source,
                derived=derived,
            ),
        )

    routing = raw.get("routing") or {}
    if not isinstance(routing, dict):
        raise MapError("'routing' must be a mapping from shape id to materialisation id")

    if model is not None:
        model_groups = {g.name: g for g in _model_groups(model)}
        missing = sorted(set(model_groups) - set(groups))
        if missing:
            raise MapError(
                f"the map does not place these groups: {missing}. Every group in the model needs a "
                "home before anything can run."
            )
        # And the other direction. Checking only one of the two is how a map placing a group this
        # model does not have reached `model_groups[name]` below and came out as a bare KeyError -
        # a library exception with no explanation, on the path whose entire job is to explain.
        unknown = sorted(set(groups) - set(model_groups))
        if unknown:
            raise MapError(
                f"the map places groups this model does not have: {unknown}. The model version "
                "matched, so this is not a stale map: the two sides derived colocation groups "
                "differently, and a group nobody declared has no entities to hold."
            )
        groups = {
            name: _resolve_auto(placement, model, model_groups[name])
            for name, placement in groups.items()
        }
        for name in sorted(groups):
            _refuse_shadowing(groups[name])
        _refuse_a_table_named_twice(groups, contract=contract)
        declared = {entity.name for entity in model.entities}
        for name in sorted(groups):
            _check_physical(groups[name], model, declared)
        _check_routing_targets(routing, groups, model)
    elif any(m.layout is _AUTO for p in groups.values() for m in p.all()):
        raise MapError(
            'a layout asked to be derived with {"auto": true}, but no model was supplied to derive '
            "it from. Pass model= to load_map()."
        )
    else:
        # Explicit layouts have their tables without a model, so a copy that is the source under
        # another name is as visible here. TypeScript refused it without a model and this library
        # did not; both refuse it now, after coverage and in name order (format contract §8a).
        for name in sorted(groups):
            _refuse_shadowing(groups[name])
        _refuse_a_table_named_twice(groups, contract=contract)
        _check_routing_targets(routing, groups, None)

    if contract >= 4:
        for spot in groups.values():
            for materialization in spot.all():
                if any(
                    EPOCH_COLUMN in fields for fields in materialization.layout.columns.values()
                ):
                    raise MapError("the write-epoch column is reserved for the SDK")
                if DRAIN_TABLE in materialization.layout.tables.values():
                    raise MapError("the write-fence drain log is reserved for the SDK")

    try:
        fingerprint = hashlib.sha256(
            _canonical_payload(raw, contract=contract, signed=False)
        ).hexdigest()
    except CanonicalError:
        # An unsigned legacy map may carry noncanonical annotations. Preserve its old behavior;
        # the optional bound-verification protocol refuses a map it cannot fingerprint.
        fingerprint = None

    frozen_groups = _FrozenDict({name: _freeze_group(spot) for name, spot in groups.items()})
    result = PlacementMap(
        project_id=project_id,
        contract=contract,
        model_version=model_version,
        map_version=map_version,
        groups=frozen_groups,
        routing=_FrozenDict({str(k): str(v) for k, v in routing.items()}),
        signed=signature_present,
        verified_with=verified_with,
    )
    object.__setattr__(result, "fingerprint", fingerprint)
    return result


def check_layout_entities(
    layout: PhysicalLayout, where: str, declared: Collection[str]
) -> None:
    """Check all owners against the whole model, including columns without a table."""
    for name in sorted(set(layout.tables) | set(layout.columns)):
        if name not in declared:
            raise MapError(f"{where}: layout names unknown entity {name!r}")


def _check_physical(
    placement: GroupPlacement, model: LogicalModel, declared: set[str]
) -> None:
    """The physical design rules that need the model: key permutations and partitions on the key.

    Materialisations in document order within the group, entities in name order within a layout -
    the same ordering §8a gives every other refusal, so one document refuses the same way in every
    language.
    """
    for material in placement.all():
        layout = material.layout
        where = f"group {placement.group!r}: {material.id!r}"
        check_layout_entities(layout, where, declared)
        for entity in sorted(set(layout.key_order) | set(layout.partition_by)):
            spec = model.entity(entity)
            check_against_model(
                where,
                entity=entity,
                key=spec.key,
                field_types={declared.name: declared.type for declared in spec.fields},
                key_order=layout.key_order.get(entity),
                partition=layout.partition_by.get(entity),
            )


def _refuse_shadowing(placement: GroupPlacement) -> None:
    """Refuse a derived copy that is secretly the source.

    Two materialisations of one group in the same engine must not name the same tables. Found by a
    test rather than by thinking: with an auto layout on both, the source and a derived copy derive
    identical table names, so a copy placed in the same engine simply *is* the source. Reads would
    appear to work, the lag would always measure zero, and the second copy would exist only in the
    map. Refused rather than warned about, precisely because it looks like it works.

    Checked after auto layouts are resolved, since before that there are no table names to compare.
    """
    source_tables = set(placement.source.layout.tables.values())
    for candidate in placement.derived:
        if candidate.engine != placement.source.engine:
            continue
        shared = sorted(source_tables & set(candidate.layout.tables.values()))
        if shared:
            raise MapError(
                f"group {placement.group!r}: materialisation {candidate.id!r} is in the same "
                "engine "
                f"as the source and reuses its tables {shared}. That is not a copy of the group, "
                "it is the original with a second name in the map, so its lag would always read as "
                "zero and a read routed to it would silently be a read of the source."
            )


def _refuse_a_table_named_twice(groups: Mapping[str, GroupPlacement], *, contract: int) -> None:
    """From contract 4, refuse a copy's table that the map names for anything else too.

    A copy's table holds that copy alone. Named by another materialisation as well - one group's
    copy named like another group's source or copy - the application's writes, a backfill, a
    cutover's refill and an erasure meant for the one land in the other, and the copy's mark (format
    contract §7r) cannot tell them apart, since both are this project's. Found by an independent
    review: a forged map named one group's source as another group's copy, and that group's
    backfill and erasure rewrote and deleted the first group's rows. Two sources naming one table
    are left as they were: a source is taken as the map names it, and the maps of contracts 1 and
    2 list every entity's table in every group. Groups in name order, within a group the
    materialisations in document order, within one the entities in name order; the second naming
    is the one refused (§8a).
    """
    if contract < 4:
        return
    seen: dict[tuple[str, str], tuple[str, str, str, bool]] = {}
    for name in sorted(groups):
        placement = groups[name]
        for material in placement.all():
            copy = material is not placement.source
            for entity, table in sorted(material.layout.tables.items()):
                here = (name, material.id, entity, copy)
                first = seen.setdefault((material.engine, table), here)
                if first != here and (first[3] or copy):
                    raise MapError(
                        f"table {table!r} of engine {material.engine!r} is named twice in the "
                        f"map: by group {first[0]!r}, materialisation {first[1]!r} (entity "
                        f"{first[2]!r}), and by group {name!r}, materialisation {material.id!r} "
                        f"(entity {entity!r}). A copy's table holds that copy alone: named for "
                        "something else too, the writes, a backfill, a refill and an erasure meant "
                        "for the one land in the other, and the copy's mark cannot tell them apart."
                    )


def _resolve_auto(placement: GroupPlacement, model: LogicalModel, group: Any) -> GroupPlacement:
    """Fill in any layout that asked to be derived.

    Derivation lives in :mod:`sde.layout` and is the boring total function from a model to a schema
    that stores it. The interesting choices - indexes worth their cost, partitioning, a second
    materialisation - are the planner's and are not in this repository.
    """
    from .layout import default_layout

    def fill(mat: Materialization) -> Materialization:
        if mat.layout is not _AUTO:
            return mat
        return Materialization(
            id=mat.id,
            engine=mat.engine,
            layout=default_layout(model, group),
            lag_budget_ms=mat.lag_budget_ms,
        )

    # `replace` rather than a fresh GroupPlacement, and this is a fix rather than a preference.
    # Reconstructing it listed the fields that existed when it was written, so `also_write` was
    # dropped here the moment it was added: the map parsed, the fan-out came back empty, and writes
    # went to one engine while the signed document said two. Silently, on the write path, during a
    # migration - the worst failure this feature has. It is the third time in this project that a
    # value has been computed and lost at a boundary (`provisional`, then `basis`), so the shape of
    # the fix matters more than the fix: with `replace`, a field added later travels whether or not
    # anybody remembers this function.
    return replace(
        placement,
        source=fill(placement.source),
        derived=tuple(fill(m) for m in placement.derived),
        also_write=tuple(fill(m) for m in placement.also_write),
    )


def _model_groups(model: LogicalModel) -> tuple[Any, ...]:
    # Imported late: groups imports model, and model must not import groups.
    from .groups import colocation_groups

    return colocation_groups(model)


def _model_shapes(model: LogicalModel) -> tuple[Any, ...]:
    # Late for the same reason: shapes imports groups, which imports model.
    from .shapes import enumerate_shapes

    return enumerate_shapes(model)


def _check_routing_targets(
    routing: Mapping[str, Any],
    groups: Mapping[str, GroupPlacement],
    model: LogicalModel | None,
) -> None:
    """Every routing entry must name a materialisation that exists, in the shape's own group.

    This used to be checked in ``GroupPlacement.by_id`` - that is, at the first read that routed
    through the broken entry. Deferring it there turns a mistake in a document we hand over into an
    error inside the client's request path, at a moment nobody can predict: only the shapes routing
    through that entry fail, so a staging run that never issues those operations is green and the
    map looks applied. Everything here is decidable at load, so it is decided at load.

    Two levels, because ``model`` is optional. Without a model: the target has to be an id declared
    somewhere in this map. With one: it has to be declared in the group the shape belongs to, which
    is the check that matters - ids are only unique *within* a group, so a target that exists in
    some other group would otherwise read the entity out of a copy that does not hold it.
    """
    declared = {name: {m.id for m in placement.all()} for name, placement in groups.items()}
    everywhere = {mat_id for ids in declared.values() for mat_id in ids}

    for shape_id, target in sorted(routing.items()):
        if not isinstance(target, str):
            raise MapError(
                f"the routing entry for shape {shape_id!r} is not a materialisation id. Routing "
                "maps a shape id to one id, and anything else is a table nobody can look up."
            )
        if target not in everywhere:
            raise MapError(
                f"the routing table sends shape {shape_id!r} to materialisation {target!r}, and no "
                f"group in this map declares one with that id. The map is internally inconsistent: "
                f"declared ids are {sorted(everywhere)}."
            )

    if model is None:
        return

    from .shapes import SOURCE_ONLY_KINDS, WRITE_KINDS  # late, like _model_shapes

    shapes = {shape.id: shape for shape in _model_shapes(model)}
    for shape_id, target in sorted(routing.items()):
        shape = shapes.get(shape_id)
        if shape is None:
            raise MapError(
                f"the routing table has an entry for shape {shape_id!r}, and this model does not "
                "produce that shape. The model version matched, so the two sides enumerated shapes "
                "differently - which is the divergence that puts one library's write in a table "
                "another library never looks at."
            )
        if shape.kind in SOURCE_ONLY_KINDS:
            raise MapError(
                f"the routing table has an entry for shape {shape_id!r}, a {shape.kind} on "
                f"{shape.entity}. A {shape.kind} always goes to the group's source, and a library "
                f"that predates the kind refuses this entry as a shape it does not know - so this "
                f"one refuses it too, and one stored map means the same thing to both."
            )
        if target not in declared.get(shape.group, frozenset()):
            raise MapError(
                f"the routing table sends shape {shape_id!r} - which belongs to group "
                f"{shape.group!r} - to materialisation {target!r}, which that group does not "
                f"declare. Materialisation ids are unique only within a group, so this would read "
                f"{shape.entity} out of a copy that does not hold it."
            )
        if shape.kind in WRITE_KINDS and target != groups[shape.group].source.id:
            # The control plane refuses to issue this (`issue`); a hand-written map met nothing.
            raise MapError(
                f"the routing table sends shape {shape_id!r}, a {shape.kind}, to {target!r}, "
                "which is not the source. Writes go to the source whatever this table says, so an "
                "entry like this one is a planner that believes something untrue."
            )


_K = TypeVar("_K")
_V = TypeVar("_V")


class _FrozenDict(dict[_K, _V]):
    """Read-only through normal mapping operations, while retaining JSON/dict compatibility."""

    @staticmethod
    def _deny(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise TypeError("a loaded placement map is immutable; load a new document")

    __setitem__ = _deny
    __delitem__ = _deny
    clear = _deny
    pop = _deny
    popitem = _deny
    setdefault = _deny
    update = _deny
    __ior__ = _deny

    def __deepcopy__(self, _memo: dict[int, Any]) -> _FrozenDict[_K, _V]:
        return self


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return _FrozenDict({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _freeze_group(spot: GroupPlacement) -> GroupPlacement:
    materials = {}
    for material in spot.all():
        layout = material.layout
        materials[material.id] = replace(
            material,
            layout=replace(
                layout,
                tables=_freeze(dict(layout.tables)),
                columns=_freeze(dict(layout.columns)),
                indexes=_freeze(layout.indexes),
                partition_by=_freeze(dict(layout.partition_by)),
                key_order=_freeze(dict(layout.key_order)),
            ),
        )
    return replace(
        spot,
        source=materials[spot.source.id],
        derived=tuple(materials[mat.id] for mat in spot.derived),
        also_write=tuple(materials[mat.id] for mat in spot.also_write),
    )
