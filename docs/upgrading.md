# Upgrading

One section for each release that can make a working application fail or answer differently, with
who is affected and what to do. The [changelog](../CHANGELOG.md) has the whole account of each
change and the evidence behind it; this page is the part you act on. Each item names the changelog
entry it comes from, and `python/tests/test_upgrading.py` holds the two together: an entry the
changelog marks as breaking has to be named here, and a title named here has to be in the changelog.

What a release of which number may change is in
[`compatibility.md`](compatibility.md#what-a-release-may-change). The page starts at 0.2.0: what
changed before it is in the changelog alone.

## From 0.3.0 to the next release

### Check placement maps before rollout

This change affects Python, TypeScript and C++ applications that use a layout
with undeclared entities or PostgreSQL identifiers over 63 UTF-8 bytes.
A session can now refuse a map that previously opened even if the application
never created its own schema. Installing the library leaves existing tables
and data unchanged.

1. Load each active map with the model used by the application. Check the
   owners in both `tables` and `columns` on sources and copies. If a name is
   absent from the model, have the issuer regenerate the map with the correct
   model. Keep the signature and forward-only checks in place.
2. Check the table, column and index names for every PostgreSQL binding.
   Count UTF-8 bytes before SQL quoting. Include names generated from the
   model and columns named by indexes. A name of exactly 63 bytes is valid.
   The [format contract](format-contract.md) describes the checks.
3. Compare the intended destinations with the database catalogue. PostgreSQL
   may have shortened older names. If names overlap, pause affected writes
   and verify which data belongs to each destination before planning a repair.
   Use distinct, short names in a reviewed schema migration and issue a matching
   map. Avoid shortening names blindly or editing a signed document in place.
4. Rehearse schema rendering and session startup with the intended adapters
   in staging. Verify sources and copies before resuming the rollout. A change
   to TypeScript's Unicode comparison can also change which invalid generation
   is reported first when several checks fail.

See the changelog entry *Placement validation in Python, TypeScript and C++*.

## From 0.2.0 to 0.3.0

`smart-data-engine-sdk` 0.3.0 and `@smart-data-engines/sde` 0.3.0, after 0.2.0 of both: a minor,
since they refuse input that 0.2.0 accepted.

**What does not change.** Both read placement maps of contracts 1 to 6 and the signed packets of the
same protocols as 0.2.0 does ([`compatibility.md`](compatibility.md#maps-and-signed-packets)). No `schema/`
vector that 0.2.0 passed has changed, so the tables the library creates on PostgreSQL and ClickHouse
are the ones it created before. Nothing is rewritten in your engines by installing the new version.

**During a rollout** services on 0.2.0 and on the new version open the same map and the same
tables. What differs between them is listed below: which connection strings, values and keys each
one refuses, and how a `float32` field reads.

### Connection strings

**Plain transport to a host other than the loopback is refused unless the connection string says
so.** Affected: every deployment whose engine is on another host and whose DSN does not mention TLS.
The adapter refuses before it connects, and the message names the setting.

| Engine | Use TLS | Or state plaintext, on a network you trust |
|---|---|---|
| PostgreSQL | `sslmode=verify-full` | `sslmode=disable`, or `PGSSLMODE=disable` in the environment |
| ClickHouse | `https://`, `clickhouses://` or `secure=true` | `secure=false` |
| the orderbook engine | `tls=on`, with `ca=` for a private CA | `tls=off` |

A PostgreSQL DSN with any `sslmode` is accepted, since the decision is written down. With several
hosts in one DSN, every one outside the loopback needs it. The loopback is `localhost`, 127.0.0.0/8,
`::1`, and 127.0.0.0/8 mapped into IPv6; an address with a zone (`::1%lo`) is not one. A PostgreSQL
Unix socket also counts. Given field by field rather than as a DSN, an orderbook engine whose `tls`
is left out is refused the same way: pass `tls=False` (`tls: false`) or turn it on.
The table for every engine is in
[`engine-connections.md`](engine-connections.md#plaintext-only-when-the-dsn-says-so).

Changelog: *Changed, and it may break a configuration: plaintext to a host other than the loopback
only when the DSN says so* and *Changed, and it may break a configuration: the orderbook engine's
connection states its TLS too*.

**An `orderbook://` DSN is read by one grammar.** Affected: a DSN written by hand with characters a
URL parser used to tolerate. Each is refused with a message naming the part:
- a space, a control character or a character beyond ASCII, raw: percent-encode it. A trailing
  newline is refused, not trimmed;
- a `#` anywhere: a `#` in a secret is `%23`;
- an identity outside `[A-Za-z0-9_.:-]{1,64}`, a `%` without two hexadecimal digits, or credentials
  that are not UTF-8;
- a host that is not a name of letters, digits, `.`, `-` and `_` or a bracketed IPv6 address without
  a zone, and port 0;
- a timeout that is not decimal digits from 0.001 to 2147483.647 seconds: `inf`, `1e3`, `.5`, `1_0`;
- an empty `ca`, and a `ca` together with `verify=off`.

Changelog: *Changed: the orderbook DSN is read by one grammar in every library*.

**A ClickHouse account under a `readonly=1` profile, used from TypeScript,** has to allow one more
setting. The adapter pins `output_format_json_quote_denormals` on every JSON exchange, beside the
three it already pinned, and a profile that fixes them has to fix the fourth to the same value
([`engine-connections.md`](engine-connections.md)).

Changelog: *Fixed: NaN is NaN when a copy is verified, and TypeScript reads it back from ClickHouse*.

**A ClickHouse account with a limit under `break`, or with a `limit`, an `offset` or a result
filter in its profile,** was answered part of a result and no error, and the library returned it as
the whole. Every statement now says that a limit is an error and that none of those applies
([`engine-connections.md`](engine-connections.md#clickhouse-an-answer-is-whole-or-an-error)). An
account nobody configured notices nothing, and neither does a `readonly=1` account with the
server's own values. Two accounts do:
- one whose profile fixes a setting to another value - a `CONST` constraint, or `readonly=1` beside
  `result_overflow_mode = 'break'` - is refused when it connects, by the setting's name. Set the
  value for the account, or let it change the setting;
- one whose limits the application reaches gets the server's error (`Limit for result exceeded`,
  `Timeout exceeded`) where it got the first part of an answer. Raise the limit, or read less at
  once.

Changelog: *Fixed: an answer ClickHouse cut short is an error, in every library*.

**TypeScript sends a ClickHouse statement as the request's body, not in the URL.** Nothing to do in
the application. A proxy or a firewall rule that read the `query` parameter of the URL now sees none
for a read: the statement, with the values it filters on, is in the body.

Changelog: *Fixed: TypeScript sent each ClickHouse statement in the URL, values included*.

### Values you write

**A value its field's type does not hold is refused before any engine is called.** Affected: code
that relied on a driver's or an engine's conversion. Until now each engine answered such a value in
its own way: rounded, truncated, wrapped or stored as another day. The refusal is a
`ModelPlanningError` naming the entity, the field, the type and what does not fit, never the value.
- A Python `float`, or a TypeScript `number` with a fraction, for a `decimal` field: pass a
  `Decimal`, or the decimal as text.
- A decimal with more fractional digits than its column, or past its precision: round it yourself,
  to the scale the model declares.
- A boolean for an integer field, and text for a number: pass the number.
- A `datetime` (Python) or a `Date` (TypeScript) for a `date` field: pass the day.
- An integer outside its type, a date that does not exist (`2026-02-30`), and a number a `float32`
  field would round to an infinity or to zero.

A `json` field is not checked. From TypeScript, `NaN` and the infinities are now written to
ClickHouse as those values; the `null` JSON has for them had been stored as NULL, or as 0 in a
required column.

Changelog: *Fixed: a value its field's type does not hold is refused before any engine*.

**Text holds no U+0000.** Affected: an application that stored a zero character in a `string` field
on ClickHouse. PostgreSQL's `text` cannot hold one, so such a group could not be moved there. A row
with one is refused before any engine, and so is a filter. Binary data with a zero byte belongs in a
`bytes` field.

Changelog: *Changed: text holds no U+0000*.

**A day or an instant outside the server's range is refused.** Affected: rows dated before 1900 or
after 2299 written to ClickHouse 24.8, which stored them moved to the nearer end of its range
without an error. A session now refuses such a row with `EngineError` before it writes to any
engine, the copies included, and a migration refuses a chunk its target cannot hold. ClickHouse 26.9
holds the contract's whole range. Rows stored before the upgrade keep the day they were moved to:
look for them at the two ends of the range, 1900-01-01 and 2299-12-31.

Changelog: *Fixed: a day or an instant outside the server's range is refused before it is sent*.

### Values you read

**A point read's key is held to the rules of a written row.** Affected: `Session.get` with a key
value in another form than its field's type, which the engines used to convert and each differently:
text for an integer key, `1.234` for a `decimal(12,2)` key, a boolean for an integer. The call is
refused with `ModelPlanningError` before any engine. Pass the key as the type the model declares.

Changelog: *Changed: a point read's key is held to a written row's rules*.

**A `float32` field reads as the float32 it holds.** Affected: code that compares a value read from
a `float32` field with a literal, or prints it. PostgreSQL in Python, and PostgreSQL and ClickHouse
in TypeScript, returned the shortest decimal that rounds back to the stored float32: `0.1`. They now
return the stored value exactly, as Python's ClickHouse adapter already did: `0.10000000149011612`.
Stored values are unchanged. A `float64` field reads as before.

Changelog: *Fixed: a float32 reads as the float32 it is, from every engine and in both languages.*

**A decimal or a timestamp given as text in a filter is read by one rule.** Affected: text with
unusual whitespace or an unusual offset. Around a decimal, Unicode's `White_Space` is trimmed and
nothing else: Python no longer trims U+001C to U+001F, TypeScript no longer trims U+FEFF and now
trims U+0085. A timestamp's offset part past 59 (`+10:60`) and `24:00` are refused.

Changelog: *Tightened: one rule for a read value written as text*.

**An entity the model does not declare is refused in one way.** Affected: code that catches the old
error. `save`, `save_many` and `get` naming such an entity raise `ModelPlanningError`
(`this model has no entity '<name>'`); in Python, `get` used to raise a bare `KeyError`.

Changelog: *Fixed: an entity the model does not declare is refused in one way*.

### Maps and declarations written by hand

A map issued by the control plane is not affected by any item here. A model is, by the last.

**A model and a map have the shapes the contract writes.** Affected: a hand-written declaration or
map that relied on a coercion. Each is refused at load with the rule it breaks, alike in every
library. In a declaration: `nullable` that is not a boolean, `residency` that is not a string, a
relation that is not three strings, atomic groups that overlap or have one member, a `cost_ceiling`
that is not `{amount, currency}` strings. In a map: a materialisation that is not an object or whose
`id` or `engine` is not a string, a lag budget that is not a non-negative integer, layout tables and
columns that are not names and types, `derived` that is not a list, empty `groups`, an uppercase
`project_id`, a write shape routed at a copy, and a signature value that is not base64.

Changelog: *Tightened: a model and a map have the shapes the contract writes*.

**A temporal column keeps its field's zone.** Affected: a hand-written layout that gives a
`timestamptz` field a column type without a zone, or a `timestamp` field one with a zone. A session
refuses such a layout when it opens, with `MapError`, since one row read as two types. Write the
column type the library renders: for ClickHouse `DateTime64(6, 'UTC')` for a `timestamptz` field.

Changelog: *Fixed: a temporal column keeps its field's zone*.

**No name holds `%`, `{` or `}`, and a column type is one the grammar reads.** Affected: a model
whose entity, field or relation name holds one of the three, refused when it is declared
(`DeclarationError`), since those names become table and column names; a hand-written map naming a
table, a column or an index with one, refused when it loads (`MapError`); and a hand-written layout
whose column type the grammar of the [format contract §7a](format-contract.md#what-a-layout-may-name-and-spell)
does not read - a clause after the type such as `DEFAULT`, `CODEC` or `COLLATE`, or a word of
neither vocabulary - refused before a statement is rendered (`EngineError`). Write the type as the
library renders it. A name has to change: for data already stored under it, that is a migration
of its table or column.

Changelog: *Fixed: a map cannot put a statement of its own choosing into a client's engine*.

**A map below contract 4 is refused where a project is configured.** Affected: a service that
configures its project (`project_id`) and opens a session or prepares a schema on a map of contract
1, 2 or 3 - a hand-written one, or one an earlier control plane issued before write generations.
Such a map carries no project and no write generation, so it cannot be told from a forged map of an
older contract, which would reach any table of its shape; the session, `prepare_schema` or
`sde.departure` refuses it with `MigrationRefused` (`carries no project and no write generation`)
before any statement of its own. Either load a map of contract 4 or later, which the control plane issues with the
project, or leave the project out of that service's configuration: without one the map is taken as
before. Verifying a copy against a request (format contract §7b) binds the configured project, so
it runs on contract 4 or later.

Changelog: *Fixed: a map below contract 4 is refused where a project is configured*.

### A write fence's backend of your own

**A write fence's backend has one more operation.** Affected: a `FenceBackend` implemented outside
the library; the library's own, for PostgreSQL, ClickHouse and Elasticsearch, have it. An epoch
change and a barrier's release call `change_constraints` (Python, C++) or `changeConstraints`
(TypeScript) with the constraints to add, as name and predicate, and the names to drop. Implement
it: the adds, then the drops, in one statement where your engine has one, and as idempotent as your
`add_constraint` and `drop_constraint` are.

Changelog: *Changed: a generation change, and a barrier's release, are one change of each table*.

### Messages, events and alerts

Affected: an alert or a script that matches on a message's text or counts an event.
- `sde.schema.extra_columns` no longer names `__sde_write_epoch`, the library's own column, so an
  alert on that event stops firing at every start of a deployment with write generations. A column
  you add is still named.
- A ClickHouse transport failure names the classes of its causes:
  `ClickHouse transport failed (ProtocolError <- RemoteDisconnected); …`.
- A staging, a cutover or an index build that finds a newer map on an engine names the engine
  binding and both versions.
- In Python, a refused staging packet says "staging" where it said "cutover".
- In Python, the orderbook adapter refuses a write with no connection with
  `not connected; call connect() first`, where it reported a write whose outcome was unknown.

Changelog: *Fixed: `sde.schema.extra_columns` named the library's own generation column*, *Fixed: a
ClickHouse request is not sent on a connection the server is closing, and a transport failure names
its causes*, *Changed: an operation a newer map overtook says where and which versions.*, *Fixed: a
staging packet's refusals name a staging* and *Fixed: the orderbook adapter's connection, as the C++
port found it*.

### Marked breaking in the changelog, and nothing to do from 0.2.0

*New: the local operator moves a group onto Elasticsearch and off it* is breaking only for maps that
place a group on Elasticsearch without a write generation. Elasticsearch is not in 0.2.0, and no
release wrote such a map.

### A copy provisioned before

**A copy's table carries its creator's mark, and the operator writes to no other.** Affected: a
deployment whose map has a copy - the initial handoff of [`local-cutover.md`](local-cutover.md)
provisions one - made by `prepare_schema` before this release. Its tables have no mark, so
`prepare_schema`, every operator command that writes to the copy and every session of the map refuse
it, by name - a session when it opens, so make the copy again before the application's library is
upgraded. It holds only rows of its source. The simplest way is to stage a new copy
([staging](staging.md)): its tables are created marked, under new names, and its backfill starts
from nothing. To keep the map you have, make sure the table is the copy you provisioned, then drop
it, delete the copy's backfill progress - the rows (in Elasticsearch, documents) of
`sde_backfill_state` in the copy's engine whose `materialization` is the copy's id; left there, a backfill would count the new copy as filled and
copy nothing - and run `prepare_schema`, which creates the table marked. A source is taken as
before, and so is a copy a staging created
([format contract §7r](format-contract.md#7r-a-copys-table-carries-its-creators-mark)).

An engine adapter of your own that holds a copy of a group with a write generation implements
`ensure_copy` (Python, C++) or `ensureCopy` (TypeScript), the protocol `MarksCopies`: create the
tables `copy_statements` / `copyStatements` gives - without `IF NOT EXISTS`, the mark in the
statement that creates each - and refuse a table of the name whose mark `owned_copy_marker` /
`ownedCopyMarker` does not take (in C++, `sde/ownership.hpp`). Without it, `prepare_schema` refuses
such a copy, by name, before any statement. It also says what each name of a map reaches -
`table_facts` (Python), `tableFacts` (TypeScript, `ReadsTableFacts`) or `ReadsTableFacts` (C++):
each name's table as the adapter's statements reach it, by an identity that is the same however it
is reached, and the mark it carries. Without it a session refuses a map with a copy on its engine,
when it opens.

A map you write by hand, of contract 4 or later, may not name a copy's table for anything else too
- another group's source or copy, or another entity of the copy: `load_map` refuses it.
Nor may two groups' sources be one table, or one table hold two entities of a group's source, by
one name or by two engine names bound to one database: a session and `prepare_schema` refuse a
source's table another name of the map reaches, and so does the operator's erasure. A source on an
engine whose adapter does not say what its names reach is not held to this.

`sde.backfill` (Python) takes a session only: a call with an `InspectionContext` or another view of
a map is refused, since only a session read the marks of the map's tables when it opened. Open a
session on the map and pass it.

Upgrade the operator (`sde-operator`, Python) first, before the application's library. A source an
earlier operator's cutover made from a staged copy carries the staging's mark (`sde.stage1`), and a
session of this release refuses it (`carries a staging's mark`): it cannot be told from a staged copy
a forged map names as a source. With the upgraded operator, before the library is upgraded, run
`sde-operator --project-dir <dir> --config <file> mark-sources`
([local cutover](local-cutover.md#a-source-an-earlier-cutover-left-with-the-stagings-mark)). It
writes the source's mark on each such source the project's records show was promoted - a stage
completed for the group the map in force gives the table to, and a cutover of that group completed
with success - whatever the application has added to the table since, a trigger or a dependent view
included. It names every source it leaves with a copy's or a staging's mark, with the reason, and
every binding it is not bound to, and exits 1 while there is one: a session of this release would
refuse each source left, so find where each came from before the library is upgraded, and bind the
operator to every engine of the map. A copy an earlier staging marked is still taken as a copy.

A copy marked by this release's `prepare_schema` and then made the source by an earlier operator's
cutover keeps the copy's mark, and a session of this release refuses that source; `mark-sources`
leaves it. Only a staging's mark names a stage, whose receipt in the project's records says which
group it was prepared for; a copy's mark names no record the operator could check. That is why the
operator goes first.

C++: a session keeps its own copies of the model and the map it opened on. A map loaded into the
same variable afterwards does not reach it - open a new session for a new map, as before; the
model and the map need not outlive the session any more.

Changelog: *Fixed: a copy's table is one the library created and marked, and the operator writes to
no other*, *Fixed: a session reads the marks of its map's tables when it opens* and *Fixed: a
staging's mark names its group, and no copy's or staging's mark is taken on a source*.

### After the upgrade

Open a session on each service's map in a staging environment first: every refusal above that a map,
a layout or a connection string can cause happens when the session opens or when the engine is
constructed, before a row is read or written. The refusals of a value and of a key happen at the
call that passes it, so they need the application's own tests. The local operator's commands work as they
did. This release adds `advance`, `backfill`, `depart`, `erase`, `mark-sources` and
`settle`. The configuration gains two optional keys,
`chunk_rows` and `repair` ([`local-cutover.md`](local-cutover.md)). A cutover repairs a copy that
`backfill` filled by the rows that differ, where it refilled every copy whole; `repair: "refill"`
keeps the earlier behaviour, and the receipt is the same either way.
