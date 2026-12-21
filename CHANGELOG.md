# Changelog

The Python and TypeScript libraries are released separately, one tag per language: `python-v*` to
PyPI and `typescript-v*` to npm ([`docs/publishing.md`](docs/publishing.md) §5). The C++ library is
not released yet; it is built from this repository. A shared version number does not make them
agree. What does is the conformance suite and
[`conformance/contract-version.txt`](conformance/contract-version.txt).

## Unreleased

**Placement validation in Python, TypeScript and C++** ([upgrade guide](docs/upgrading.md)).
**Breaking** for maps with undeclared owners or overlong PostgreSQL names.
Table and column owners in a model-bound layout must be declared entities.
PostgreSQL sessions and DDL reject
table, column and index identifiers exceeding 63 UTF-8 bytes. Check generated
names as well as explicit layouts before upgrading. Compare the full table and
index inventory with the approved map before renaming anything. Keep writes
paused if ownership is unclear. Other dialects retain their own naming policies.

**TypeScript generation checks.** Sessions now check groups and tables in Unicode
code point order, matching Python and C++ when several generations are invalid.

**Fixed: the C++ ClickHouse adapter did not hear a progress header when it arrived, on libcurl
8.18.0 and later** (C++;
[`docs/qualification/libcurl-held-headers/`](docs/qualification/libcurl-held-headers/README.md)).
`send_receive_timeout` bounds silence, and the adapter counted silence from libcurl's header and
body callbacks. From 8.18.0 libcurl hands a header line on only when the next line begins, so a
progress header that arrived alone was not heard until something followed it. Against ClickHouse
itself nothing was seen to go wrong: it sends its status line with its first progress header, and
every later arrival hands on the header before it. An answer paced otherwise was given up on
while it was arriving, and the suite's own test of the keep-alive failed 2 runs in 30 on that
libcurl. Silence is counted on the socket now, which is what the option is documented to bound
and what the reference's driver bounds.

**Changed: the C++ library holds the no-account mode's silence with a test** (C++). Every event the
no-account mode emits, the account mode emits too. The test runs the same work on a hand-written
unsigned map and on the same document signed: the unsigned run says `sde.map.loaded` and
`sde.schema.applied`, and the signed run says those and `sde.map.forward_only`. The reference holds
the same claim live, and the TypeScript library has no output channel.

**Added: book streams in the C++ library** (C++; [`docs/format-contract.md`](docs/format-contract.md)
§8c). `sde/books.hpp` has `sde::BookStream`, `sde::book_diff` and `sde::ordered_changes`, the
reference's rules for a stream's modes, resync, depth and times, and `books/` holds them to the
same sends as Python and TypeScript. `Session::book_stream` and `Session::book_at` work over the
orderbook adapter, which replaces a side whole (`MREPLACE`), sends changes as an update by price, and
reads a book as of a moment. A server without `replace_side` is refused before anything is sent or
read. The library declares `BOOK_STREAMS`, and a live test walks a book in both modes and reads it
back after every step.

**Fixed: the C++ library's PostgreSQL adapter read a `real` as the decimal its text names** (C++,
decision 42 of the port's findings). The server's shortest text for the float nearest 1.1 is `1.1`,
and the adapter parsed it as a double, so it read 1.1: another number than the one stored, and
another than its ClickHouse adapter reads for the same value from RowBinary. It parses a `real` as
a float now and widens it exactly, to 1.100000023841858, as the reference and TypeScript have read
every engine's float32 since #139. A `double precision` column is read as before. It never reached
a release.

**Measured: what the C++ library costs per operation** ([`docs/implementing.md`](docs/implementing.md#measuring-your-overhead)).
Requirement 3.5 gives the library one percent of an operation. Measured in C++ for the first time,
a point read through the session cost 0.64 µs at the median built optimised, 2.5% of the cheapest
round trip C++ makes: every call copied and sorted its key and found its shape, group, route,
engine and table by name. The session now decides each entity's point read once, when it opens:
0.11-0.12 µs without telemetry, 0.37-0.47% of that floor (break-even 11-12 µs), and 0.24 µs with a
recorder, 0.09% of a PostgreSQL point read. CI judges both on an optimised build. It never reached
a release.

**New: the trading example in C++** ([`cpp/examples/trading/trading.cpp`](cpp/examples/trading/trading.cpp)).
[`examples/trading`](examples/trading/README.md) - book depth on the orderbook engine, orders and
fills on PostgreSQL, market trades on ClickHouse, through one signed map - as a C++ program with the
Python program's commands, arguments and traffic. In the `orderbook` CI job, under both sanitizers,
it provisions the three engines; the reference reads back every row of its run, every field, and
it reads back every row of the reference's; and its telemetry window of the traffic is the
reference's, call for call, but for timings and sizes.

**New: the orderbook adapter in the C++ library** ([`cpp/README.md`](cpp/README.md),
[`docs/orderbook.md`](docs/orderbook.md#from-c)). `sde::OrderbookEngine`, over our engine's own
text protocol on TCP or TLS 1.3, which the library speaks itself, as TypeScript does, in a target of
its own, `sde::orderbook`, over OpenSSL; the engine's library is never linked. It is the reference's
adapter, decision for decision: the fixed shape and key, a single write at level 0, batches as the
engine's updates pipelined 64 at a time, the sequence number left to the server, pages of one book
in key order from windows of time, two rows with one key refused, count and summary refused by
name. Its DSN is read as the reference reads it, compared on 280,000 DSNs, and its words are the
reference's and those of the engine's Python client the reference puts into its own.
- The protocol: the greeting, the AUTH challenge answered with HMAC-SHA256 - the secret never goes
  on the wire - PUSH lines skipped, commands pipelined, and an exchange that does not finish closes
  the connection with its reason for every later call. Every wait is bounded by the DSN's timeout of
  silence. TLS 1.3 at least, the DSN's CA the one trust anchor, the certificate bound to the host by
  name with SNI or by address without it.
- Its tests run against a fake engine and a TLS server in the process, and its slice against the
  pinned `ob_tcp_server`, plain and with credentials and TLS, with one book written here and read by
  the reference, and the other way round.
- Two decisions differed from the reference until #122 brought it to both: a write with no
  connection is refused before anything is sent, and `connect()` opens a new connection after an
  exchange closed the old one. The reference client's IPv4-only sockets and a timeout it accepts and
  cannot wait for are findings in [`docs/implementing.md`](docs/implementing.md#the-orderbook-adapter-over-the-engines-own-protocol).
- Fixed on the way, in the C++ library: Python's `float()` of text, which the DSN's timeout is,
  stripped U+001C to U+001F, which CPython keeps, and read a number past the double range as an
  infinity or zero by the sign of its exponent rather than its size. Neither reached a release.

**Fixed in the C++ library, and found in all three: a ClickHouse 26.5 or later catalogue read as
another design.** From 26.5 ClickHouse keeps the parentheses of a single expression written in
them, so the one-column sort key every library renders as `ORDER BY (id)` reads back `(id)` where
26.4 and earlier read `id` - measured on nine releases from 24.8 to 26.9. Every table the libraries
create there read as differing from its design: a session reported a physical mismatch, and
provisioning, staging and a copy under a new generation refused. The C++ catalogue reader takes one
pair of parentheses around a whole list, and its live suite passes against 26.5 and runs in CI
against a current release beside the LTS. The Python and TypeScript libraries take the same
reading since 0.2.0 (#116); the finding is in [`docs/implementing.md`](docs/implementing.md#the-clickhouse-adapter-against-the-reference-on-one-server).

**New: the ClickHouse adapter in the C++ library** ([`cpp/README.md`](cpp/README.md)).
`sde::ClickHouseEngine`, over ClickHouse's HTTP interface through libcurl, in a target of its own,
`sde::clickhouse`, so an application that places nothing in ClickHouse carries no libcurl. It is the
reference's adapter, method for method: schema with the catalogue's check and the physical design's
findings, writes and batches, logical reads, counts and exact summaries, the forward-only
bookkeeping, the migration operations, write barriers - a constraint and a drain bound to the
table's UUID - storage sizes, and TLS against the CA the URI names, read once and pinned. Its
connection URI is parsed as the reference parses it, rule for rule and message for message,
compared on 102,000 URIs.
- An exchange is one POST on a connection of its own, never reused: a failed one is reported with
  its outcome unknown and never sent again, measured against a proxy that drops the answer to an
  accepted insert. The statement is the body, never part of a URL.
- Rows travel in `RowBinaryWithNamesAndTypes` both ways, so a date of year 1 or 9999 is the date it
  was. A value its column cannot hold is refused before anything is sent. The reference's driver
  stored `Decimal("1.239")` in a `Decimal(12, 2)` as 1.23 - PostgreSQL rounds the same save to 1.24
  - and `Decimal("12345678901.23")` as 12345678901.20, without a word, until §8b point 4 refused a
  value its type does not hold in every library. It still stores an enum name its type does not
  declare as 0, and cuts a moment's fraction a column does not keep, in tables only a hand-written
  map names: recorded in [`docs/implementing.md`](docs/implementing.md).
- Its live tests are the reference's ClickHouse slice, each message captured from the reference
  against the same server; what the reference runs against both engines with one body runs here
  with one body for each adapter built - copies in every direction, write generations, the frozen
  comparison, the bookkeeping, and the two engines agreeing on one value. CI runs them against a
  ClickHouse server at both compiler floors and under the sanitizers.
- Fixed on the way, in the C++ library: a PostgreSQL size the catalogue refused was reported as
  `failed` rather than `refused`, because the session looked for the SQLSTATE in a message that
  never carries it.

**New: the PostgreSQL adapter in the C++ library** ([`cpp/README.md`](cpp/README.md)).
`sde::PostgresEngine`, over libpq, in a target of its own, `sde::postgres`: the core still links no
network library, and an application that places nothing in PostgreSQL carries no libpq. It is the
reference's adapter, method for method - schema with the catalogue's check of columns and types and
the physical findings, writes and batches, logical reads, counts and exact summaries, transactions
with savepoints, the forward-only bookkeeping, the migration operations, native write fences and
storage sizes - and TLS is the DSN's, verified by libpq. With it, `sde::prepare_schema`: what a
person provisioning a map runs before the application opens it, since from contract 4 a session
creates nothing.
- Its live tests are the reference's PostgreSQL slice, ported, and every message they compare was
  captured from the reference against the same server. They run against a real server in CI, and
  fail rather than skip there without one.
- Fixed in the C++ library on the way: `sde::PhysicalFinding::to_string` was declared and defined
  nowhere, so calling it failed to link; `Session::ensure_schema` did not emit
  `sde.schema.physical_mismatch`, which the reference emits there; and `sde::LOG_EVENTS` named two
  events nothing emits and lacked three the adapter does - a test now holds it to the code.

**New: migration participation and signed packets in the C++ library, Tier 2**
([`cpp/README.md`](cpp/README.md)). `sde::backfill` copies a group's rows to the copies its map fans
writes out to, chunk first and marker after, and resumes; `sde::verify` compares them with the
source and confirms every missing row with a point read. `sde::VerificationRequest` binds a
comparison to its request, project, map and group, and `sde::verify_frozen` compares under named
write barriers. `sde::load_cutover_plan`, `sde::load_staging_plan` and `sde::load_index_plan` decode
and authorise the signed packets of §7g, §7h and §7j without executing anything.
- Every `migration/` vector passes, so the library claims Tier 2: the vectors. Which engines it
  reaches is the engines cell of [`docs/implementations.md`](docs/implementations.md), separately,
  and an engine enters it when its adapter round-trips.
- The three packet loaders were compared with the reference's on 102,384 signed packets, made
  by changing every accepted packet vector at each of its paths and in random pairs and signing them
  again. Outside three named classes, recorded in [`docs/implementing.md`](docs/implementing.md),
  the outcome, fingerprint, record and message were the same in every case.
- A staging refusal names a staging. The reference's helpers it shares with the cutover packet say
  "cutover" ("cutover stage_id must be ..."), and no vector pins those messages; this library takes
  TypeScript's wording, and the reference's is a finding.

**New: the session in the C++ library** ([`cpp/README.md`](cpp/README.md)). `sde::Session` opens
against `sde::Engine`s with the reference's checks. It writes and batches, fans writes out to copies
after the commit, reads by key and by plan, and keeps a transaction to one group. It stamps and
checks write generations, holds `sde::WriteFence`s and refuses a signed map that goes backwards. An
adapter's optional abilities are data on the value (`Engine::capabilities()`). The in-memory engine
of the `migration/` vectors is `sde::testing::MemoryEngine`, in a target of its own.
- It passes the session and write stages of `errors/` and the `migration/` cases of fences,
  generations, batches, fan-out and the forward-only check. The tier stays 1 until backfill and
  verification.
- A log sink that throws can no longer fail a map load; the C++ loader called it unguarded.

**New: values, DDL and read plans in the C++ library, the first part of Tier 2**
([`cpp/README.md`](cpp/README.md)). `sde::Value` holds one host type per neutral type, with an exact
`sde::Decimal` and microsecond timestamps. `sde::schema_statements` renders a layout's DDL and
`sde::compatibility_views` the views on a target. `sde::plan_read` checks a read and normalises its
values; `sde::numeric_summary` computes an exact summary, with the mean rounded half to even.
- It passes every `schema/` and `query/` vector; the library stays at Tier 1 until it takes part in
  a migration.
- Its answers were compared with the reference's own on 240,000 random inputs. The comparison
  found text the two other libraries read in two ways: the whitespace around a decimal, an offset
  part past 59, and 24:00. Each now has one rule, held by `query/024`-`028`, which this library
  takes as well.
- `sde::QueryRefused` is a `sde::ModelPlanningError`, as in the reference, and `sde::schema_is_fixed`
  refuses a dialect it does not know rather than answering `false`.

**New: telemetry in the C++ library, Tier 1** ([`cpp/README.md`](cpp/README.md)). `sde::Recorder`
measures operations by shape and rolls windows, and `Window::as_record` writes the §6a document; every
`telemetry/` vector passes. The recorder takes no lock on an operation's path: a window is a block of
atomic counters, swapped at a roll that waits for the writes begun on the old block. Its concurrency
is tested under ThreadSanitizer in CI.

**New: a C++ library, Tier 0 with hashing** ([`cpp/README.md`](cpp/README.md)). It declares models
and computes their versions and shapes, reads and writes the neutral declaration, loads placement
maps of contracts 1 to 6 with their signatures and key sets, and routes operations. It has no
engine adapters yet. It is built with CMake from this repository (GCC 12 or Clang 16 at the oldest,
OpenSSL 3, utf8proc) and is on no package registry.
- It passes every vector of its tier.
- Where the other two libraries coerce a value or fail with their runtime's own error, it refuses
  with the contract's. Those inputs are listed in
  [`docs/implementing.md`](docs/implementing.md#the-third-implementation-c), to become rules in every
  library.
- Four required checks join the ruleset, nineteen in all: `cpp (gcc-12)`, `cpp (clang-16)`,
  `cpp-sanitizers` and CodeQL's `analyze (c-cpp)`.

## `smart-data-engine-sdk` 0.3.0 and `@smart-data-engines/sde` 0.3.0

Since 0.2.0: Elasticsearch in both libraries and under the local operator, search, and book
streams and books by price; erasing a person's data (`sde.erasure`, `sde-operator erase`) and
leaving (`sde.departure`, `sde-operator depart`); a cutover that fills the copy before its pause,
settles it while the application writes and advances a group's write generation, so a pause no
longer copies the group; a copy's table that is one the library created and marked, a session that
reads its map's marks, a staging's mark that names its group and a map below contract 4 refused
where a project is configured; maps and signed packets signed with ES256; every statement sent to
your engines on one page, an operation hook and events; and each release with a bill of materials
it audits before anything leaves the build. A minor rather than a patch: several entries refuse
input 0.2.0 accepted, and [`docs/upgrading.md`](docs/upgrading.md#from-020-to-030) says what to do
for each.

**Fixed: a map below contract 4 is refused where a project is configured** (all three libraries;
[format contract §7r](docs/format-contract.md#7r-a-copys-table-carries-its-creators-mark)). A map
of contract 1 to 3 carries no project and no write generation, so neither a write fence nor a
copy's mark applies to it, and the libraries took it as before also where a project was configured:
a forged map of an older contract directed the application's writes - a session's fan-out, and
`sde.backfill` through it - to any table of its shape, around every check of the marks. A session,
its `ensure_schema`, `prepare_schema` and `sde.departure` with a project configured now refuse such
a map (`carries no project and no write generation`) before any schema, fence, mark, watermark or
data statement; without a project it is taken as before. The verification-request vectors
`migration/022` to `045`, which bind a configured project, are on contract 4 with the write fences
of a provisioned deployment (`engine_generations`): their engine calls are the ones they were, and
each request and report names the new map's fingerprint; `030` keeps its map of contract 2 and no
project, where verification refuses itself. New vector `migration/237`. The Weather starter says a
bootstrap or an active map below contract 4 as its own refusal, as before. **Breaking** for a
service with a project configured that loads a map below contract 4 ([upgrading](docs/upgrading.md)).

**Added: maps and signed packets may be signed with ES256** (all three libraries;
[format contract](docs/format-contract.md) §7, *Signing*; vectors `signature/016` to `029`). Beside
Ed25519, a map or packet may carry `"alg": "es256"`: ECDSA over P-256 with SHA-256, the signature r
and s of 32 bytes each (IEEE P1363, as JWS and a cloud KMS give it) with s in the lower half of the
order, so that a map has one signature as it has in Ed25519. A trusted key is 32 bytes of Ed25519 or
65 of an uncompressed P-256 point, and a key's algorithm is its form: a key of one algorithm never
verifies a signature of the other, and a map signed with an algorithm none of the keys supplied has
is refused as one with no key to check it. A key of 65 bytes that is not a point on the curve, or a
compressed one, is refused by name, as a key of any other length is. This lets a control plane sign
with a key held in a hardware security module that has no Ed25519. Maps signed with Ed25519 load as
before; an earlier release refuses a map signed with ES256 by its algorithm, so a project's maps
move to ES256 only once every library that reads them understands it. The Weather starter takes a
P-256 key in its bootstrap as well.

**Fixed: a staging's mark names its group, and no copy's or staging's mark is taken on a
source** (all three libraries, and the operator;
[format contract §7r](docs/format-contract.md#7r-a-copys-table-carries-its-creators-mark)). A
staging marked the copy it created with its project, stage and table name, but no group, so a
session and `prepare_schema` took one group's staged copy as another group's copy. And a session
took a source's table that carried a staging's mark, so a forged map could name a staged copy as a
source - another group's, or its own group's without the cutover - and the application's writes
went into it. Both were found by independent reviews of copy ownership. A staging now writes
`sde.stage2.<project>.<stage>.<sha256(group)[:16]>.<sha256(table)[:16]>`, taken only as that
group's copy; a session and `prepare_schema` refuse a source's table with a copy's or a staging's
mark (`carries a staging's mark`). A copy an earlier staging marked `sde.stage1` is still taken as a
copy. An Elasticsearch index carries one mark at most, a string: two under `_meta.sde`, which no
library writes, were read in an order that differed between Python and TypeScript, and are now
refused by name. New vectors `marks/001`. **Breaking** for a source an earlier operator's cutover
made from a staged copy: it carries the staging's mark, and a session of this release refuses it
until `sde-operator mark-sources` writes the source's mark in its place. It does so where the
project's records show the stage completed for the group the map in force gives the table to and a
cutover of that group completed with success, whatever the table carries since - a trigger, a
dependent view, a pipeline - and names every source it leaves with a copy's or a staging's mark,
with the reason, and every binding it is not bound to, exiting 1 while there is one
([upgrading](docs/upgrading.md)).

**Fixed: a session reads the marks of its map's tables when it opens** (all three libraries;
[format contract §7r](docs/format-contract.md#7r-a-copys-table-carries-its-creators-mark)). The
operator read a copy's mark before it wrote to a copy, and the application's session - its fan-out,
and `sde.backfill` through it - did not, so a forged map could still direct the application's writes
to a table of the project of a copy's shape: a marked copy a previous map named as another group's
source, or a copy that a second engine name bound to the same database reaches as another group's
table, which `prepare_schema` marked and took both ways. A session of a map with write generations
now reads the tables of its groups with a write generation through its bindings when it opens, and
refuses before it writes a copy's table without its own mark, a source's table with a copy's mark
(`sde.copy1`), and a copy's or a source's table another name of the map reaches - another
group's, or another entity's of its own group; `prepare_schema` refuses the same, before its first
statement for the sources and after its last for every table. Two groups' sources reaching one
table, or two entities of a group named for one table, would have mixed their rows, and the
operator's erasure, which deletes from sources too, now refuses such a source before anything is
deleted. Found by the second independent review of copy ownership; a third review of this change
found the rule of entities, the cloned PostgreSQL servers and the two items below.
**Breaking** for a copy made before copies were marked, which a session now refuses too (make it
again before the application's library is upgraded), for an adapter of your own holding a copy,
which says what each name reaches, and for a call of `sde.backfill` with anything but a session -
an `InspectionContext` reads no mark and is refused ([upgrading](docs/upgrading.md)). In C++ a
session now keeps its own copies of the model and the map: it held references, so a map loaded into
the same variable later took over an open session without any of its checks, and left the reads it
had prepared pointing into freed memory.

**Changed: the pause of a cutover after a settle reads both sides' rows since the advance beside
each other** (Python; [`docs/local-cutover.md`](docs/local-cutover.md#settling-before-the-pause),
record [`docs/qualification/cutover-settled/`](docs/qualification/cutover-settled/README.md)). It
compared each row written since the generation advance by looking it up by its key on the other side
- the source's rows in the copy, then the copy's in the source - a statement for every thousand
rows, each of which ClickHouse answers with `FINAL` over the keys. It now reads the rows that carry
the generation on both sides, each side by pages in its own key order, and compares them side by
side: a row is looked up by its key only where the other side did not show it, which is a row the
copy lacks, one a settle wrote under the generation, a key the source lacks, or one the two engines
order otherwise (a UUID on ClickHouse). Where both sides hold the same rows under the generation and
both orders agree, the pause looks up no row at all. Measured with two million rows and 100 000
written since the settle: the pause from PostgreSQL into ClickHouse took 6.1 to 6.2 s where it took
10.3 to 11.1 s, the other way 5.0 to 8.1 s where it took 8.5 to 9.4 s
([record](docs/qualification/cutover-settled/README.md)). What the pause guarantees, its record and
its refusals are the same. A verification's `chunks_compared` counts the pages the pause read on
both sides, as before; where the pause repaired rows it now also counts the copy's pages it read
before the repair, which the second pass did not see again (ten rows the copy held otherwise, in
pages of five: 4 pages where it was 2).

**Changed: the security policy has targets, a disclosure rule and a support window**
([`SECURITY.md`](SECURITY.md)). After the acknowledgement within three working days: an assessment
within ten, and a fixed release within 14, 30 or 90 days of confirming a critical, high or medium
vulnerability (CVSS v3.1), a low one in the next regular release; an advisory when the fix is on
the registry, with credit, and a statement on research in good faith. The previous minor release
of each library gets security fixes for 6 months after its successor. And where an erasure's
receipt stays: with you, never deleted by the operator and never taken by the control plane
([erasure](docs/erasure.md#keeping-the-receipt)).

**Fixed: a copy's table is one the library created and marked, and the operator writes to no
other** (all three libraries' `prepare_schema`, and the operator;
[format contract §7r](docs/format-contract.md#7r-a-copys-table-carries-its-creators-mark)).
`prepare_schema` created a copy's tables with `CREATE TABLE IF NOT EXISTS`, so a map naming a copy
like a table you already had, of the same shape - another group's, or one outside SDE - made that
table the copy, and the operator then wrote over its rows (`backfill`, `settle`), emptied and
refilled it (a cutover's refill) and deleted rows from it (`erase`). Now `prepare_schema` creates a
copy's table with its mark - `sde.copy1.<project>.<group>.<table>`, as a comment in PostgreSQL and
ClickHouse and in the index mapping's `_meta` in Elasticsearch, in the statement that creates it -
and refuses a table of the copy's name without it before anything is written to it. Every operator
path that writes to a copy reads the mark first, accepting a staging's on the copy that staging
created for the same group, and refuses a copy that another name of the map reaches through its
bindings: two engine names bound to one database, or an alias. A cutover that makes a copy the
source writes a source's mark in place of the copy's, so no later map takes that table, which now
holds your application's rows, for a copy again. A source is taken as before: it is often your own
table from before SDE. From contract 4, a map naming a copy's table for anything else
too - another group's source or copy - is refused when it loads (`errors/151`), since the mark
cannot tell two namings of one project apart. What is not closed yet, and §7r says so: the
application's session and `sde.backfill` do not read the marks or look names up through the
bindings, and `prepare_schema` does not look them up either; `prepare_schema` takes a staging's mark
without the stage's group; and a map below contract 4 is taken without fences or marks, as before,
also where a project is configured. Found by an independent review of `sde-operator`, and
the fix reviewed again. **Breaking** for a copy provisioned before this release: it has no mark, and
is made again ([upgrading](docs/upgrading.md)); for an adapter of your own that holds such a copy,
which implements `ensure_copy`; and for a map written by hand that names a copy's table twice.

**Fixed: a map cannot put a statement of its own choosing into a client's engine** (all three
libraries; [format contract §7a](docs/format-contract.md#what-a-layout-may-name-and-spell)).
Two parts of a map reach statements in ways quoting did not cover. A physical name - a table, a
column, an index - holding `%`, `{` or `}`: the Python ClickHouse driver formats the whole text of a
statement that has parameters with `%`, so a table called `payment%(k0_0).0s` became `payment` in a
deletion by key; `{name:Type}` is a ClickHouse server-side parameter; and an Elasticsearch path is
percent-decoded, so an index called `%5fall` addressed `_all`. A map naming one is now refused when
it loads, and so is a model whose entity, field or relation name holds one, since those become table
and column names. And a column type, which the renderer writes as the layout spells it: a layout naming
`uuid, "x" int); DROP TABLE "victim"; --` rendered that statement whole, and PostgreSQL runs several
statements in one simple query. A type is now read first by one grammar - words of two vocabularies,
digits, spaces, zones in single quotes, parentheses four deep and commas inside them - and anything
else is refused before a statement is rendered. Every PostgreSQL and ClickHouse type the libraries
derive, and every one in the conformance vectors, is within it. The shared vectors `errors/144` to `150` and `schema/021` to
`023` hold the rules. Found by an independent review of the libraries as a compromised control plane
would use them: a signed map carries the control plane's word, and what it says is checked here
before it reaches your engine. **Breaking** for a model or a hand-written map with such a name, and
for a hand-written map with such a type.

**Fixed: `sde.explain()` on PostgreSQL plans one statement and runs none of it** (Python;
[`engine-statements.md`](docs/engine-statements.md#postgresql)). The query to plan comes from the
control plane, and it went to PostgreSQL by the simple query protocol - psycopg's choice for a
statement without parameters - where every statement of the string runs. A query of
`SELECT 1; COMMIT; DELETE FROM payment; DROP TABLE audit_log; SELECT 1` ended the read-only
transaction, and the rest ran in a new, read-write one: measured on PostgreSQL, the table was emptied
and the other dropped while `explain` returned an ordinary plan and reported that writing was
prevented. The query now goes as one statement by the extended protocol, which refuses a string of
several before any of them runs, and the refusal says so. ClickHouse was not affected: each statement
there carries `readonly=1`, and its HTTP interface takes one statement. The TypeScript and C++
libraries have no `explain`. Found by an independent review of the libraries as a compromised control
plane would use them.

**Changed: Python's canonical encoder writes a string with nothing to escape without walking it**
(`sde.canonical`). A string with no control character, quote or backslash - most names,
identifiers and instants - is its own characters between quotes, and the character loop that
decides that is now skipped for it: 2.0 against 0.5 µs for an eight-letter name, 13.6 against 0.9 µs
for 64 letters. The bytes are the same; the canonical vectors and a test of every code point to
U+2FFF against the loop hold them. Found where the control plane spends its time: re-encoding
journal entries when it validates its state.

**Fixed: TypeScript waits for a ClickHouse answer that is slow to begin, as documented, on Node 19
and later** ([`docs/engine-connections.md`](docs/engine-connections.md#clickhouse-the-same-connection-intent-in-python-typescript-and-c)).
Reading past the handshake is unbounded unless the DSN sets `send_receive_timeout`, and a request
that set no timeout took the socket timeout of Node's global agent, 5 seconds from Node 19: an
answer that took longer than that to begin - a server that stalled, or an aggregation whose first
rows are a long way off - failed with `no answer within undefined ms`. Each request now says
unbounded itself. Found by the soak of the three libraries under injected faults, which saw the
TypeScript process alone fail 5 seconds into a frozen ClickHouse.

**Added: a session's operation hook, in all three libraries** ([`docs/observability.md`](docs/observability.md#the-operation-hook)).
A session given a hook calls it once for every operation it completes - the method, the entity and
group in your own names, the shape, the engine, the materialization that served it, how long it
took, how many rows it moved and how it ended - and with nothing the operation carried: no key, no
row, no filter, no statement and no error message. A whole transaction is a record of its own. A
hook that raises changes nothing about the operation. The library depends on no tracing package;
the page shows an OpenTelemetry bridge of a few lines in each language, which each library's tests
run. [`docs/alerts.md`](docs/alerts.md) says which events and which numbers deserve an alert.

**Added: TypeScript says its events, through a sink you pass** ([`docs/observability.md`](docs/observability.md#the-event-vocabulary)).
The C++ library's vocabulary but `sde.schema.text_collation`: maps loaded and refused, the rollback
check, the schema applied and differing from its design, extra columns, failed writes, a copy's
divergence, backfill progress, orderbook flushes and storage sizes that could not be read. Without
a sink it says nothing, as before.

**Changed: a generation change, and a barrier's release, are one change of each table** (all three
libraries; [`docs/write-fences.md`](docs/write-fences.md#stored-protocol), record
[`docs/qualification/fence-in-one-statement/`](docs/qualification/fence-in-one-statement/README.md)).
An advance installed a table's new bounds and removed the old ones in four statements, and a
release recorded its barrier as completed and dropped its hold in two. Each is now one: an `ALTER
TABLE` of several clauses on PostgreSQL and ClickHouse, one write of the pipeline on
Elasticsearch, and the old constraints give way to the new at one instant. On ClickHouse an `ALTER`
writes and syncs the table's metadata, and the sync is most of its time. Measured on a laptop with
ClickHouse 24.8, a fence's advance took 33 to 43 ms against 62 to 70 ms with the disk quiet, and
50 to 58 ms against 137 to 153 ms beside a process writing and syncing (medians of five runs); its
worst round there, 330 ms against 3.75 s. The constraints a fence ends with, and its refusals, are
the same; the shared vectors `migration/046`, `051`, `054` and `055` record the new call (format
contract §7c). **Breaking** for a write fence's backend implemented outside the library: it needs
`change_constraints` (Python, C++) or `changeConstraints` (TypeScript).

**Added: each release attests a CycloneDX bill of materials beside every file it publishes**
([`docs/publishing.md` §5.6](docs/publishing.md#56-the-bill-of-materials-of-each-artefact)).
The Python bill describes a fresh environment holding the built wheel with every extra a client may
choose, and carries the wheel's own SHA-256; the npm bill is `npm sbom`'s. The publishing job
attests each with `actions/attest` before the upload, and `gh attestation verify --predicate-type
https://cyclonedx.org/bom` reads it back. Nothing in the libraries changes.

**Added: each release audits what its bill of materials names, before anything leaves the build**
([`docs/publishing.md` §5.6](docs/publishing.md#56-the-bill-of-materials-of-each-artefact)).
Every change is audited already; an advisory published between the merge and the tag now stops
the release too. Python: `pip-audit --strict` over the bill's distributions, pinned, resolving
nothing of its own. npm: `npm audit --omit=dev --audit-level=high`. Nothing in the libraries
changes.

**Added: `sde-operator settle`, and a cutover's pause over the rows written since the advance**
(Python; [`docs/local-cutover.md`](docs/local-cutover.md#settling-before-the-pause)). After a
generation advance a row below the map's generation has not been written since, on the source or
on the copy. A settle compares those rows while the application keeps writing, writes over a copy
row that differs as a fan-out would, and keeps a record of what it settled. A cutover from the same
map then reads, under its pause, only the rows that carry the generation, on both sides, and
compares under the final barriers as before. The walk of a settle ends on a statement that finds
no row below the generation after its last key, so it ends however fast the application writes.
Another map, an erasure or a replaced table voids the record, and the cutover compares the whole
group, as before. Measured on a laptop: a group of two million rows paused 2.3 to 2.6 s from
PostgreSQL into ClickHouse and 1.0 to 1.4 s the other way, against 15.3 and 14.0 to 14.1 s after a
backfill alone, and one of four million 4.0 and 1.8 s; what still grows with the group, and with
the rows written since the advance, is in
[`docs/qualification/cutover-settled/`](docs/qualification/cutover-settled/README.md).
- The operator's state keeps the records under storage contract 7, which an earlier operator
  refuses whole.
- The PostgreSQL and ClickHouse adapters read the rows below a generation after a key
  (`earlier_range`).

**Fixed: one signed packet, two verdicts - a map in a packet carries no `auto`, whatever the member
says** (Python, TypeScript, C++; format contract §7q). A staging, a cutover and an index build
refuse a map whose layout is left to be derived. They asked whether the value of `auto` was one the
language calls true, and an empty array is that in JavaScript and not in Python: a packet whose
map had `"auto": []` beside a layout written out was loaded by the Python and C++ libraries and
refused by the TypeScript one. The member is refused now, in every loader and whatever it says, as
the generation advance had it from the start. No control plane writes such a map; `migration/231`-`236`
hold the rule.

**Added: a signed packet that advances one group's write generation** (Python, TypeScript, C++;
[`docs/generation-advance.md`](docs/generation-advance.md), format contract §7p). The map in force
and the map that follows it, which is the first with a newer version and one group's generation
raised by one: the same engines, tables, copies and routes, byte for byte. A row of the group that
still carries an earlier generation has then not been written through a library since, which is
the mark a later change will let a cutover start from, so that its pause stops growing with the
group. `load_advance_plan` / `loadAdvancePlan` / `sde::load_advance_plan` validate the packet by
the same rules, pinned by `migration/201`-`230`.
- **`sde-operator advance --plan`** executes it (Python): a barrier on the source's tables and then
  on each copy's, the next generation behind it, the next map published, the barrier lifted. No
  row is read and no grant changes hands. The group's writes wait from the first barrier to the
  last release, which the packet's pause budget bounds.
- **It has two ends.** Until its decision, an interruption followed by `resume`, and a spent
  budget, lift its barrier and leave the map in force; from the decision on `resume` completes
  it, because a write fence cannot lower a generation.
- The operator's state keeps the history of advances under storage contract 6, which an earlier
  operator refuses whole.

**Changed: a backfill reads a ClickHouse source by one statement** (Python;
[`docs/qualification/backfill-by-a-stream/`](docs/qualification/backfill-by-a-stream/README.md)).
`sde.backfill`, and `sde-operator backfill` with it, read the source a statement a chunk: the next
rows after the last key copied. Under `FINAL` ClickHouse answers that by merging the table's parts
again from the key, so a table read whole cost more than in proportion to its size. It is read by
one statement now, from where the last run stopped: measured on the record's laptop, one run of
each side by side, 4 million rows into PostgreSQL in 61 s where they took 248 s, and 200 000 in
4.3 s where they took 8.9 s. A run that stops is continued by the next as before, from its marker.
A row written while the statement runs is not in it - it is the fan-out's, as a row above the
marker always was. A PostgreSQL source is read as before.

**Fixed: an answer ClickHouse cut short is an error, in every library** (Python, TypeScript, C++;
[`docs/engine-connections.md`](docs/engine-connections.md#clickhouse-an-answer-is-whole-or-an-error),
format contract §7o). ClickHouse ends an answer early and raises nothing for a login whose
settings say `break` at a limit, or carry a `limit`, an `offset` or an `additional_result_filter`
of their own, and the libraries returned what came back as the whole answer: a scan, a count, the
comparison a cutover decides by. Measured on 24.8 and 26.9
([`docs/qualification/whole-answers/`](docs/qualification/whole-answers/README.md)): 48 193 and
20 000 rows of 200 000 under `max_result_rows` with `result_overflow_mode = 'break'`, a count of
120 000 under a cap on rows read, and nothing at all, a count included, under a time cap.
- **Every statement now says so**: eleven overflow modes set to `throw`, `limit` and `offset` to
  `0`, and the two filters empty. A limit is the server's error.
- **A login that may not say so and whose own value is another is refused when it connects**, by
  the setting's name. One whose own values are these is accepted, a `readonly=1` login included.
- **A `count()` answered no row at all is an error.** It was read as 0.
- **Breaking** for a ClickHouse account whose profile fixes one of these settings to another value,
  which is now refused, and for one whose limits the application reaches under `break`, which now
  gets the server's error where it got the first part of an answer.

**Fixed: TypeScript took the first rows of a ClickHouse answer for the answer when the statement
failed after it began** (TypeScript). A statement can fail once the status has been sent: a limit
under the server's own mode, a timeout, a cancelled query. ClickHouse 24.8 then answers HTTP 200
with a valid JSON document, the rows so far in `data` and an `exception` member beside them, and
the adapter read `data`: measured, 5000 rows of 20 000 returned with no error. ClickHouse 26.9 cuts
the body instead, and the read never ended, nothing listening for an answer that stops. An answer
that carries an exception, or ends in the server's error as text, is that error now, and an answer
the server stops sending fails the read. The Python library's driver and the C++ library ask the
server to hold an answer until the statement ends, and were not affected.

**Changed: the operator does not read through a row policy** (Python). A table with a ClickHouse
row policy or with PostgreSQL row-level security was already refused where a cutover, a staging,
an index build or an erasure takes its identity; a backfill takes it too now, and tests hold the
refusals, which none did. The operator's PostgreSQL connections are opened with
`row_security = off`, so a policy that appears later makes a read PostgreSQL's error and not some
of the table. New on [the statement page](docs/engine-statements.md): `SET row_security = off`.

**Changed: a cutover's pause no longer copies the group** (Python;
[`docs/local-cutover.md`](docs/local-cutover.md#filling-the-copy-before-the-pause)). A staging
creates a copy and copies nothing, so the cutover that followed copied the whole group inside its
write pause: it emptied the copy, refilled it from the frozen source and compared every value.
- **`sde-operator backfill`** fills the copy before the pause, while the application keeps writing.
  It is the library's `sde.backfill` on the operator's logins, under the project lock, and a run
  that stops is continued by the next one.
- **The pause then repairs what differs.** It reads the frozen source and the copy side by side and
  writes over the rows that differ - a row a session on the earlier map wrote, a fan-out that
  failed - reading each back. Under its final barriers it compares every row of the copy that
  carries the cutover's own write generation, and both counts. The copy admits a write of that
  generation only while it is repaired, so a row carrying another is as it was when the pass
  compared it: the same guarantee as the whole comparison, and the page says why and what it
  assumes. Nothing is emptied and no row is deleted.
- **It goes back to the refill by itself** for a copy that was never filled, for an engine that
  cannot be written over (Elasticsearch), for a copy holding a key the source lacks, when a row it
  wrote could not be read back, and when its pass read another number of rows than the source
  counts. `repair` in the operator's configuration is `diff` when absent, and `refill` is the
  cutover as it was.
- **The signed packet and the receipt do not change.** A control plane that predates this accepts
  the receipt, and the local record of a completed plan says which way its copy was repaired.

Measured on the record's laptop, side by side with the refill
([`docs/qualification/cutover-repair/`](docs/qualification/cutover-repair/README.md)): a move of
200 000 rows from ClickHouse into PostgreSQL paused 2.2-2.6 s where it paused 11.5-11.9 s, and one
out of PostgreSQL 2.5-3.5 s where it paused 8.1-10.6 s. Three million rows fitted a 30 s budget in
each direction, where about 450 000 did from ClickHouse and about 900 000 the other way; four
million did not, and were aborted with the source as it was. New on
[the statement page](docs/engine-statements.md): `INSERT ... ON CONFLICT (...) DO UPDATE SET ...` on
PostgreSQL, sent by the operator.

**Changed: the operator reads a ClickHouse table in key order by one statement** (Python). A table
read whole in key order was read by one statement a chunk, and under `FINAL` each of them merged
the table's parts again from its starting key: measured on 24.8 on a table of 900 000 rows, from
8 ms for 1000 rows near the table's end to 31 ms at its start. The more rows after the key, the
longer, so the whole table cost more than in proportion to its size: 22.2 s by chunks and 1.6 s
by one statement. The adapter's new `key_stream` is that statement, and a cutover's repair reads its
source and its copy by it. `key_range`, and a backfill, which has to be able to stop and continue,
are unchanged.

**Fixed: `copy_in` into PostgreSQL sends a large chunk's conflict form as several statements**
(Python). A statement binds at most 65535 values. A chunk that met a key already there was sent
again as one `INSERT ... ON CONFLICT DO NOTHING`, which a chunk of 20 000 rows of four columns is
past: a resumed `sde.backfill(chunk_rows=20000)` of such a table failed at the chunk it recopied.
It is sent as several statements in one transaction now.

**Added: what works with what, and what to do when upgrading** (Python, TypeScript, C++).
[`docs/compatibility.md`](docs/compatibility.md) lists the engine versions the suites run against,
the drivers each library takes, the map contracts and signed packets each release reads, and what a
release of which number may change. [`docs/upgrading.md`](docs/upgrading.md) takes the changes since
0.2.0 that can make a working application fail or answer differently, and says who is affected and
what to do: connection strings, values written and read, hand-written maps, and messages an alert
may match. Two tests hold them. `test_compatibility.py` compares the first page with the CI
workflow, the packaging metadata and the three libraries' constants. `test_upgrading.py` requires
the second to cite every entry here that warns it breaks something, and to cite no title this
changelog does not have.

**Measured: the libraries against the orderbook engine's release 0.1.0** (Python, TypeScript, C++;
[`docs/qualification/orderbook-release-0.1.0/`](docs/qualification/orderbook-release-0.1.0/README.md)).
The suites run against the engine at a pinned commit that is newer than its only release, so
nothing said what a client who installs the release gets. Against a server built from the tag
`v0.1.0`, over TCP, every case of each library's slice passes, with credentials and TLS, and
Python does so with the client PyPI serves. A book stream and a book as of a moment are refused by
name there, in all three: they need a server that announces `replace_side`, which came after 0.1.0.

**Added: the orderbook engine's Python client is the extra `orderbook`** (Python).
`pip install 'smart-data-engine-sdk[orderbook]'` installs `orderbook-dbengine` from PyPI, where the
engine's client has been since 18 October 2026. The adapter's message for a missing client, the
README and `docs/orderbook.md` still said it was not there. It is the client alone: local mode also
needs the engine's shared library, built from its source and named by `OB_LIB_PATH`. The
`orderbook` CI job runs the TCP slices on the extra's floor, `orderbook-dbengine==0.1.0`, in an
environment of its own, and the dependency audit installs the extra with the others.

**Fixed: a book stream on a client older than its server is refused by name** (Python). The
engine's 0.1.0 client has no `replace_side`. Against a server that announces the capability, the
adapter asked only the server, and a stream's first update was an `AttributeError`. A session now
refuses the stream before anything is sent, naming the client, and so does a replacement of a side
sent through the adapter. An update by price and a book as of a moment need nothing that client
lacks, and work on it.

**Changed, and it may break a configuration: the orderbook engine's connection states its TLS too**
(Python, TypeScript, C++). An `orderbook://` DSN to a host other than the loopback that does not say
`tls` at all is refused when the engine is constructed, as PostgreSQL's and ClickHouse's already
are: `tls=on`, with `ca` for a private CA, or `tls=off` if plaintext is intended. Given field by
field, leaving `tls` out is the same unstated default. The grammar is unchanged and its shared
vectors still read remote hosts without `tls`: the rule is the adapter's, run after the grammar and
after every rule about a value, so a setting that would do nothing is still named first
([`docs/engine-connections.md`](docs/engine-connections.md#plaintext-only-when-the-dsn-says-so)).

**Added: the operator's chunk, in its configuration** (Python). `chunk_rows`, optional in
`local-operator.json`, is how many rows a cutover's repair and frozen comparison move at once: 1000
when absent, as before, and at most 20 000. A larger chunk makes fewer round trips inside the pause,
and at 5000 the measured pause of a 200 000-row move was a third to a half shorter, so a larger group
fits the same budget. It also holds more rows in memory at once, so a group of wide rows keeps the
default ([`docs/local-cutover.md`](docs/local-cutover.md)). A value outside the bounds is refused
before anything connects.

**Added: erasing a person's data - `sde.erasure` and `sde-operator erase`** (Python). The library
never deletes a row, so a client honouring a request to erase a person's data ran SQL by hand and
had to know where the copies were. `sde-operator erase --entity E --key '{...}'` lists every table of
the map in force that holds the entity - the source and each copy, the one a migration is filling
included - with the rows of the keys in each, and changes nothing. With `--execute` it deletes them,
copies first, then counts every table again: `erased`, or `incomplete` with exit code 1 when
something wrote a key again meanwhile. ClickHouse deletes by a mutation with `mutations_sync = 2`,
which removes the rows from the parts rather than masking them; Elasticsearch by `_id`. It takes no
write barrier and runs under the project lock, refused beside an unfinished staging, cutover or index
build. A table outside the map - a source a move retired - is listed with its matching rows and the
statement that would delete them, and left alone. The receipt, also kept as `erasures/<id>.json`,
names no key: each is an HMAC-SHA-256 under a secret that stays in the project directory
([`docs/erasure.md`](docs/erasure.md)). The statement guard now also reads a statement that writes
inside `WITH`, which it took for a read.

**Changed: a move into PostgreSQL pauses writes for about half as long** (Python). The operator's
repair - refilling the copy from the frozen source inside a cutover's pause - wrote each chunk with
`INSERT ... ON CONFLICT DO NOTHING`, whose speculative insertion cost about 24 µs a row more than a
`COPY`. `copy_in` now sends a chunk by `COPY` and uses the conflict form only when a key is already
there, so a resumed backfill still recopies its last chunk harmlessly. On the record's laptop a move
from ClickHouse to PostgreSQL went from 87-97 to 46-58 µs a row: about 450 000 rows of a narrow group
fit a 30 s budget instead of 300 000. A move out of PostgreSQL is unchanged. The record measures both
directions, where the pause goes and what a group that does not fit does
([`docs/qualification/cutover-limits/`](docs/qualification/cutover-limits/README.md)), and
[`docs/local-cutover.md`](docs/local-cutover.md) has the numbers. `COPY … (…) FROM STDIN` is on
[the statement page](docs/engine-statements.md), and its guard now reads a `COPY`, which it did
not.

**Fixed: a group with a `json` field is copied from PostgreSQL into PostgreSQL** (Python).
`copy_in` passed a `json` value read from PostgreSQL to psycopg as the `dict` or `list` it is, and
psycopg adapts neither by default, so a relayout of such a group within PostgreSQL failed at its
first chunk. It is sent as JSON now, as `insert_many` sends it. `test_postgres_copy_in_live.py`
writes every neutral type through `copy_in` and through `insert_many` and compares the two as the
server prints them.

**Fixed: a `json` value that is an array is saved on PostgreSQL** (TypeScript). `pg` sends a
JavaScript array as a PostgreSQL array literal, which a `jsonb` column refuses, so an entity whose
`json` field held an array, `[]` included, could not be saved on PostgreSQL at all: `save`,
`saveMany` and a backfill's copy each failed with `invalid input syntax for type json`. An object
was saved, and the Python library saved both. A row's array now goes as the JSON text an object
already goes as. Query parameters keep their arrays. Nothing that was saved before changes. The
live tests write arrays through `insert`, `insertMany`, `copyIn` and a session, and read them back
as arrays.

**Changed, and it may break a configuration: plaintext to a host other than the loopback only when
the DSN says so** (Python, TypeScript, C++). Until now, a PostgreSQL DSN with no `sslmode` used the
driver's default. For libpq that is `prefer`, which verifies nobody; for `pg` in Node it is no TLS
at all. A plain `clickhouse://` or `http://` DSN went unencrypted to any host. Now a connection to a
host other than the loopback or a Unix socket needs the decision written down, and the adapter
refuses before it connects. The table is in
[`docs/engine-connections.md`](docs/engine-connections.md#plaintext-only-when-the-dsn-says-so). To
keep a plaintext connection on a network you trust, say so:
- PostgreSQL: `sslmode=disable`, or `PGSSLMODE=disable`;
- ClickHouse: `?secure=false`.

Better, use TLS: `sslmode=verify-full`, or `https`/`clickhouses`. Elasticsearch already refused
plaintext outside the loopback. Its rule is now the one all three libraries share, which also reads
an IPv4-mapped loopback address by its IPv4 part on every runtime. The orderbook engine's DSN follows the same rule: see the entry above.

**Added: every statement sent to your engines, on one page** (Python, TypeScript, C++).
[`docs/engine-statements.md`](docs/engine-statements.md) lists, by engine, every statement the
libraries and the local operator can send that changes something, with who sends it and when. The
test `test_engine_statements.py` reads the Python source as a syntax tree and renders each statement
with `…` for the parts the code fills in. It fails on a form the page does not list, and on a listed
form the source no longer sends. For TypeScript and C++, which assemble statements in pieces, it
reads how each statement begins, and it accepts only openings from the rows the application and
provisioning send. Some Python call sites now write their statements out where they send them, so
that they can be read there: a cutover's grants, a copy's refresh and delete-by-query, the fence
pipeline's requests, and the requests that write an index, a map version and a backfill marker.
Nothing they send changed. `SECURITY.md` gains the operator's scope and a statement of supported
versions.

**Added: leaving - `sde.departure` and `sde-operator depart`** (Python). A table of a group that
carries a write generation refuses a write without one, and a client's own code writes none. So a
client who stopped using the library had its own INSERTs refused until somebody dropped constraints
that no document listed. `sde.departure` reads PostgreSQL, ClickHouse and Elasticsearch through the
operator's login and lists everything the library and its operator left there: fences, the
generation column, bookkeeping and tables a drain left detached. It renders the statements that
remove them as plain text: `release` lets an ordinary write in, and `cleanup` drops the column and
the bookkeeping. `sde-operator depart` prints them, `--execute` runs the release and `--cleanup` the
rest. It never releases or drops a table outside the map in force or of another project, and it
refuses while an operation holds a table. `sde.departure_script` renders the same release from a map
alone. The live tests write on the raw connection without a generation: refused under the fence,
which is the control, then accepted after the listed text has run ([`docs/departure.md`](docs/departure.md)).

**Changed: TypeScript holds the account-free mode against live engines too** (TypeScript).
`no-account.live.test.ts` covers the import and the full operation set on PostgreSQL and ClickHouse,
on a hand-written unsigned map, and every connection the library attempts is to one of the client's
own engines. The instrument wraps `net.Socket.prototype.connect` before the library is imported, and
a connection the test makes itself is the control that it sees one. The reference holds the same
claim with an interpreter audit hook. Until now TypeScript checked only the static import closure.

**Changed: TypeScript holds the whole of the no-expiry promise with tests** (TypeScript). After #164 it
named every wall-clock read. Now it also holds the other three halves the reference holds:
- the map parser reads no key that could hold a date, read from `placement.ts`'s syntax tree;
- a date written into a map by hand changes nothing it routes or lays out;
- the full operation set runs against PostgreSQL with the clock a year forward, on a hand-written,
  unsigned map (`no-expiry.live.test.ts`).

**Fixed: the wall clock decides nothing in any library, and TypeScript holds it with a test too**
(Python, TypeScript). The promise that the library has no expiry is checked by reading the code.
Python and C++ held it with a test, and TypeScript did not. TypeScript's orderbook wire timed its waits by
`Date.now()`, so a wait could end at once or not for an hour when the system's clock moved. It waits
on the monotonic clock now. `typescript/tests/no-expiry.test.ts` reads the source as TypeScript and
names every wall-clock read with what it stamps, and finds none compared with anything. Python's guard counted
calls by name and passed over a clock passed rather than called: the book stream's
`wall_clock_ns=time.time_ns`, which the C++ port's guard found in its own stream. It sees one now,
and names both reads: a verification report's stamp, and a book stream's update given no time.

**Fixed: TypeScript's ClickHouse adapter left a listener on its socket after every request**
(TypeScript). Node's global agent keeps sockets alive from Node 19, so one socket serves request after
request, and each request added an `error` listener to it that stayed. One engine's socket held 52
after 50 requests, measured, and Node warned of a leak after eleven: memory that grew with every query
of a long-lived application. A request's listeners now come off when it ends, and a live test counts
them after thirty requests.

**Fixed: a ClickHouse request is not sent on a connection the server is closing, and a transport
failure names its causes** (Python). ClickHouse closes a kept-alive connection once the
keep-alive timeout it announces has passed since its response: 10 s by default, and measured on
24.8 at 10.006 to 10.009 s. A request sent while that close was on its way was never read, and
since nothing is replayed it failed with
`ClickHouse transport failed; the operation was not replayed and its outcome may be unknown`: 3 of
360 requests sent within 30 ms of the edge did. Clients without a CA of their own shared the
driver's default pool, so a client connecting after a pause took a connection another one had left
idle. Each client has a pool of its own now, from the driver's factory. A connection is not reused
once half the announced timeout has passed since the last response, or 5 s when none is announced:
the request goes on a new connection, and nothing is replayed. A transport failure names the
classes of its causes, outermost first, and none of their text, which carries the URL:
`ClickHouse transport failed (ProtocolError <- RemoteDisconnected); …`. So does a connection the
driver could not open.

**Fixed: a day or an instant outside the server's range is refused before it is sent** (Python,
TypeScript, C++; [`docs/format-contract.md`](docs/format-contract.md) §8b, "A day or an instant an
engine holds"). ClickHouse 24.8 holds `Date32` and `DateTime64` from 1900-01-01 to 2299-12-31, and
moved a value outside to the nearer end without an error: 1800-01-01 was stored as 1900-01-01, and
2500-06-01 12:00 as 2299-12-31 12:00. ClickHouse 26.9 holds the contract's whole range. Each
ClickHouse adapter reads its server's range once per connection (`temporal_range`,
`temporalRange()`). A session refuses, with `EngineError`, a row outside the range of any engine its
write goes to, the `also_write` copies included, before writing to any. A migration refuses a chunk
its target cannot hold (`MigrationRefused`), where verification found the change only after the
whole group had been copied. `errors/140`-`142` pin it, with an engine set that declares 24.8's
range. Decision 43 of the C++ port.

**Changed: text holds no U+0000** (Python, TypeScript, C++;
[`docs/format-contract.md`](docs/format-contract.md) §8b). PostgreSQL's `text` cannot hold U+0000,
and ClickHouse stores it. Measured from the reference: PostgreSQL's driver refused a save holding
one, ClickHouse kept the text, and a copy of such a group from ClickHouse to PostgreSQL stopped at
the chunk holding it, after 2 of 5 rows. A row is refused before any engine with
`<Entity>.<field> is string and this row gives it text holding U+0000`, and a string filter with
`QueryRefused`. **Breaking** for an application that stored U+0000 in text on ClickHouse or
Elasticsearch: binary data with a zero byte is `bytes`. `errors/137`-`139`, `errors/143` (a point
read's key) and `query/029` pin it.
Decision 44 of the C++ port.

**Fixed: NaN is NaN when a copy is verified, and TypeScript reads it back from ClickHouse**
(Python, TypeScript, C++; [`docs/format-contract.md`](docs/format-contract.md) §7e, "The same
value"). Measured on PostgreSQL 15 and ClickHouse 24.8. The reference and C++ compared a copy with
`==`, under which NaN equals nothing, so a group with a NaN in a float column never verified in any
direction, from copies that held every NaN. TypeScript read a point read and a key range from
ClickHouse as JSON, which writes NaN and the infinities as `null`: `get` returned null, a copy from
PostgreSQL never verified, and a copy from ClickHouse to PostgreSQL stored NULL for each of them and
verified as matched. Verification now takes NaN as NaN, and a zero as a zero of either sign, in
every library: ClickHouse reads a negative zero back as zero from a part it wrote sparsely, so no
copy can be held to the sign of a zero. TypeScript pins `output_format_json_quote_denormals` on
every JSON exchange, as C++ does, and refuses a null in a float column that cannot hold one.
**Breaking** for a ClickHouse account whose `readonly=1` profile fixes the three output settings
TypeScript already pinned: it has to set the fourth too
([`docs/engine-connections.md`](docs/engine-connections.md)). Decision 41 of the C++ port.

**Changed: a point read's key is held to a written row's rules** (Python, TypeScript, C++;
[`docs/format-contract.md`](docs/format-contract.md) §8b, "A point read's key"). `Session.get`
refuses a key value that is null, or one its field's type does not hold, with `ModelPlanningError`
in a written row's words (`this key` for `this row`), before any engine is called, and gives the
engine the key in the form a filter gets. A key went to the engine as the application gave it, and
the engines answered for it differently: measured from both libraries, `1.234` for a
`decimal(12,2)` key found no row on PostgreSQL and the row stored as `1.23` on ClickHouse, and a
boolean for an `int64` key was an engine error on one and no row on the other. **Breaking** for a
call that relied on an engine's conversion, such as text for an integer key, which both engines
found. `errors/131`-`136` pin it. Finding 34 of the C++ port: the orderbook adapters read a time
given as text differently, and through a session they now refuse it alike.

**Changed: the orderbook DSN is read by one grammar in every library** (Python, TypeScript and C++;
format contract §7n, [`docs/orderbook.md`](docs/orderbook.md)). Each library read it with its
language's URL parser, and those disagree exactly where a DSN is written by hand. WHATWG's turned the
host `0x7f.1` into `127.0.0.1`, which a TLS check then compared with the certificate. Python's
`float()` read `timeout=1_0` as ten seconds and `timeout=inf` as forever, which failed at the first
socket. The contract now writes the grammar out rule by rule, and the new `dsn/`
vectors hold all three libraries to it, written by hand rather than computed by a library. A DSN
any library accepted before may now be refused, always with a message naming the part:
- a space, a control character or a character beyond ASCII, raw: percent-encode it. A trailing
  newline is refused rather than trimmed;
- a `#` anywhere, an empty fragment included: a `#` in a secret is `%23`;
- an identity outside the server's `[A-Za-z0-9_.:-]{1,64}`, which could never authenticate, and a
  `%` without two hexadecimal digits or bytes that are not UTF-8 in the credentials;
- a host other than a name of letters, digits, `.`, `-` and `_` or a bracketed IPv6 address
  without a zone; port 0;
- a timeout other than decimal digits from 0.001 to 2147483.647 seconds - `inf`, `1e3`, `.5`,
  `1_0` - the range in which every library's socket waits as long as it is asked;
- an empty `ca`, or one holding a NUL, and a `ca` with `verify=off` (Python refused it at connect,
  in its engine client's words).

The constructors take the same rules field by field: the identity, a port from 1 to 65535, the
timeout's range (in milliseconds in TypeScript: 1 to 2147483647), and a CA file with verification
off. Findings 29 and 32 of the C++ port.

**Fixed: a temporal column keeps its field's zone** (Python, TypeScript, C++;
[`docs/format-contract.md`](docs/format-contract.md) §7a). A scan reads a value by its field's type,
and a read by key by its column's. A hand-written layout that gave a `timestamptz` field a column
without a zone, or a `timestamp` field one with a zone, therefore read one row as two types: aware in
a scan and naive by key, or the other way round. Measured on ClickHouse 24.8, and PostgreSQL has the
same two types. A session now refuses such a layout when it opens, with `MapError`, before any engine
is called: by the dialect's spelling of the column type, which the contract writes out for
ClickHouse, PostgreSQL and Elasticsearch. A spelling the rule does not read, or a dialect the library
has no facts for, is left alone. `errors/125`-`130` pin it. `migration/021`'s ClickHouse copy says
`DateTime64(6, 'UTC')` now, the spelling the library renders, where it said `DateTime64(3)` from
before ClickHouse rendered six digits. Finding 27 of the C++ port.

**Fixed: a staging packet's refusals name a staging** (Python, TypeScript). The reference's staging
loader shared its helpers with the cutover packet's, and they named a cutover unless told otherwise:
a staging packet was refused with "cutover stage_id must be ...", "cutover signature must be an
object" and "cutover staging authorization must be an object". TypeScript and C++ said "staging".
TypeScript also said "the group entities" where Python and C++ say "the group's entities". The 24
refused staging vectors named only the class; each now names its refusal too, so the words cannot
drift apart again. Finding 11 of the C++ port.

**Fixed: an entity the model does not declare is refused in one way** (Python, TypeScript, C++;
[`docs/format-contract.md`](docs/format-contract.md) §8d). `save`, `save_many` and `get` naming one
raise `ModelPlanningError`: `this model has no entity '<name>'`, before any operation shape is looked
up and before any engine is called. The three libraries refused these calls in five ways: Python
raised a bare `KeyError` from `get`, a write named a shape the model does not have, and with hashed
identifiers Python and C++ raised a `DeclarationError`. A query still refuses an undeclared entity as
a query. `errors/122`-`124` pin it, and a `write`-stage case may now have a `get` as its refused
step. Finding 9 of the C++ port.

**Fixed: a value its field's type does not hold is refused before any engine** (both libraries,
[`docs/format-contract.md`](docs/format-contract.md#a-value-its-type-holds) §8b). A row's values
went to the driver as the application gave them, and each engine answered for them in its own way.
Measured through `Session.save` on PostgreSQL 15 and ClickHouse 24.8:
- a decimal with more fractional digits than its column was rounded by PostgreSQL and truncated by
  ClickHouse, from both libraries;
- a decimal past its precision was stored by Python's ClickHouse driver with a digit changed;
- from TypeScript, ClickHouse wrapped an integer outside int32 to the opposite sign and stored
  `NaN` in a decimal column as 0.00;
- ClickHouse stored 2026-02-30 as 2026-03-02, and a timestamp made from a number or from words;
- ClickHouse stored the infinity or the zero a `float32` rounds a value to, where PostgreSQL
  refused it.

A value now takes a form a filter of its type takes, and its type must hold it. The refusal names
the field, the type and what does not fit, never the value. The value reaches the engine in one
form per type: a decimal at its column's scale, a timestamp as its UTC instant, a UUID in lower case.
Shared vectors: `errors/113`-`120` and `migration/200`.
- **Breaking** for code that relied on a driver's conversion:
  - a Python `float`, or a TypeScript `number` with a fraction, for a decimal field: pass a
    `Decimal` or decimal text;
  - a boolean for an integer field, and text for a number;
  - a `Date` (TypeScript) or a `datetime` (Python) for a `date` field: pass the day.
- TypeScript writes `NaN` and the infinities to ClickHouse as those values. JSON has no token for
  them, and ClickHouse had stored the `null` it got as NULL, or as 0 in a required column.
- Maps, DDL and stored data do not change. A `json` field is not checked.

**The C++ library refuses a value its field's type does not hold, as the other two do**
([`docs/format-contract.md`](docs/format-contract.md) §8b, point 4). The check comes before any
engine is called, and each admitted value goes on in the form a read plan gives it: a decimal at
its column's scale, a timestamp as its UTC instant. The vectors `errors/113`-`120` and
`migration/200` hold it in all three libraries. Its ClickHouse adapter had already refused a
decimal past its column; now the session refuses it first, in the contract's words.

**Fixed: TypeScript's orderbook reader judged an answer by its first sixteen bytes** (TypeScript).
It waited for sixteen bytes before deciding whether they began an answer. A row a subscription
pushed in front of an answer, longer than that and still arriving, was refused as an answer the
client could not read. A few bytes that began no answer were waited on until the timeout. It now
decides by what an answer can begin with: it waits while the bytes are on their way to one, a
pushed row included, and refuses at once when they cannot be. Finding 35 of the C++ port.

**Fixed: TypeScript's orderbook adapter accepted a symbol with a character that does not print**
([`docs/orderbook.md`](docs/orderbook.md)). It refused whitespace and controls, but not a zero-width
space, a bidirectional mark, a byte-order mark or private use. Two books that printed alike were
then two addresses. It refuses what the reference's `str.isprintable()` refuses now, by Unicode
category. Compared over every code point, the only difference left is Unicode's version: Node 18
knows 15.1, Python 3.12 knows 15.0. Finding 33 of the C++ port.

**Fixed: the orderbook adapter's connection, as the C++ port found it** (Python,
[`docs/orderbook.md`](docs/orderbook.md)).
- A write with no connection was reported as a write that may have been stored. The adapter read
  its connection inside the write's own `try`, so `insert` before `connect()` answered that the
  engine did not confirm the write and logged `sde.write.failed`. `insert_many` failed with an
  `AttributeError`, and after a lost connection it reported an unknown outcome for updates never
  sent. Both now refuse with `not connected; call connect() first`, before anything is sent, as
  TypeScript does.
- `connect()` kept a connection the engine's client had closed. After an exchange that does not
  finish, the client closes its connection and says why on every later call, and `connect()`
  returned at once because a client was set. It pings the connection now and replaces a closed one.

**Fixed: `sde.schema.extra_columns` named the library's own generation column** (Python). The event
is for a column added outside SDE. From contract 4 a table carries `__sde_write_epoch`, which
provisioning adds for a map with write generations, and every schema check named it. An alert on the
event fired on every start of every such deployment, about a column that is ours. A column a client
adds is still named.

**Fixed: TypeScript sent each ClickHouse statement in the URL, values included** (TypeScript,
[`docs/engine-connections.md`](docs/engine-connections.md#clickhouse-the-same-connection-intent-in-python-and-typescript)).
A point read's statement holds its key, and a scan's, a count's and a summary's the values they
filter on. A URL is what a proxy or a load balancer between the application and ClickHouse logs, and
the server caps its length (`http_max_uri_size`). The statement is now the request's body, as
Python's driver sends it. An INSERT's rows stay the body, under a statement in the URL that names the
table and the columns and holds no value. Nothing the server answers or stores changes.
- Measured on ClickHouse 24.8 and 26.9 in the server's own log of request URIs: a get, a scan and
  a count put their value in three URLs before, and in none now. Python's put it in none.
- The port of the adapter to C++ found it.

**Tightened: one rule for a read value written as text** (both libraries,
[`docs/logical-reads.md`](docs/logical-reads.md#values-written-as-text)). A decimal or a timestamp
given as text in a filter, a bound or a position is read alike in every library, with a vector for
each case (`query/024`-`028`):
- around a decimal, Unicode's `White_Space` is accepted and nothing else. Python stops stripping
  U+001C-U+001F; TypeScript stops stripping U+FEFF and starts stripping U+0085;
- a timestamp keeps ISO 8601's ranges in every part. Python refuses an offset part past 59, which
  it used to fold into the total (`+10:60` was eleven hours), and `24:00`, which CPython 3.14 reads
  as the next midnight.

**Tightened: a model and a map have the shapes the contract writes** (both libraries,
[`docs/format-contract.md`](docs/format-contract.md) §4a, §7, §8a). Writing the C++ library found
values the two libraries read two ways, or failed on with their runtime's own error. Each is refused
now, alike in all three, with a vector (`errors/084`-`112` and `121`, `routing/004`):
- in a declaration: `nullable` that is not a boolean; `residency` that is not a string; a relation
  that is not three strings; atomic groups that overlap, repeat a member or have one; a
  `cost_ceiling` that is not exactly `{amount, currency}` strings, from either front door;
- in a map:
  - a materialisation that is not an object, or whose `id` or `engine` is not a string;
  - a lag budget that is not a non-negative integer;
  - layout tables and columns that are not names and types;
  - `derived` that is not a list, and `groups` that is empty;
  - `routing` that is a non-empty non-object;
  - an uppercase `project_id`;
  - from contract 4, an integer past 2^53 - 1;
  - a signed map with no canonical form, now a map error rather than the encoder's.
- in routing: a write shape routed at a copy, which the control plane already refused to issue;
- a copy in the source's engine reusing its tables is refused without a model too, and Python and
  TypeScript refuse it at one point (§8a);
- a signature value is base64 as Python 3.12 reads it. TypeScript decoded any value and refused
  later, as a signature that does not verify.

A hand-written map or declaration that relied on a coercion is refused with the rule it breaks.
Every runner compares a vector's `match` literally, as §10 says; four write-stage cases had been
written for regular expressions.

**Fixed: a PostgreSQL DSN that only mentioned `connect_timeout` lost the connect bound** (Python,
[`docs/failure-semantics.md`](docs/failure-semantics.md)). The 10-second default was applied only
when the text `connect_timeout` was absent from the DSN, so `?application_name=connect_timeout_probe`
left a host that accepts and stays silent holding the call: still waiting after 20 seconds. The
adapter now reads the DSN's keys as libpq does, and a `connect_timeout` key still wins.

**Changed: an operation a newer map overtook says where and which versions.** A staging, a cutover
or an index build that finds a newer map on one of its engines refused with "a newer map was
adopted" and nothing else, so an operator had to read this library to find which engine held which
map. The product loop of a move onto Elasticsearch met it on a test cluster carrying another
stream of maps. The refusal now names the engine binding, the version it records and the version
the operation was prepared from - the control plane's numbers, never the client's data - and on
Elasticsearch adds that a cluster keeps one stream of maps whatever project wrote them (format
contract 7m). After a durable decision the same refusal is the cause beneath the error that asks
for a resume.

**New: a group's size on Elasticsearch.** `Session.measure_storage()` / `measureStorage()` read
nothing there, so a window of a group on Elasticsearch never knew its `total_bytes`, its
`index_to_table_ratio` or its growth, and a decision to move it off had no evidence of what the copy
would cost. The product loop of a move onto Elasticsearch found it. Both adapters now read each
index's bytes on its primary shards from `_stats` - one request per engine, with
`ignore_unavailable`, so a missing index is absent rather than a zero and an alias is never measured
under its name. An index keeps no secondary index beside its store, so the ratio is a measured 0.
- **It needs the index privilege `monitor`**, an optional grant in the key's role
  ([`docs/runtime-roles.md`](docs/runtime-roles.md)). Without it the answer is a 403, and the size is
  unknown with the reason `refused`, as on ClickHouse without its `system.parts` grant. The local
  operator admits it.
- The adapter's error carries the status beneath it (`HttpStatus`), which is how the session tells
  `refused` from `failed`; never the engine's text.
- A size from fewer primary shards than the index's `number_of_shards` is refused (second review).
  An unassigned primary counts as neither a success nor a failure in `_shards`, so the sum came
  back short of it with nothing to say so.

**Fixed: a float32 reads as the float32 it is, from every engine and in both languages.**
PostgreSQL's text for a `real` - and ClickHouse's JSON, which the TypeScript adapter reads - is the
shortest decimal that rounds back to the stored value: `0.1` for the float32 nearest 0.1. Parsed,
that is another double than the float32 itself, `0.10000000149011612`, which the Python ClickHouse
adapter and both Elasticsearch adapters return. So one stored value read differently by engine, and
a group with a float32 column never verified between two of them. The first copy from PostgreSQL to
Elasticsearch found it.
- Python's PostgreSQL adapter and TypeScript's PostgreSQL and ClickHouse adapters - reads by key
  and TypeScript's ClickHouse scans alike - now return the float32 exactly. Stored values are
  unchanged; a read that returned `0.1` returns `0.10000000149011612`.
- Exactly, rather than the shortest decimal most of them gave, because every library can widen alike
  and only the engines' own formatter prints alike: PostgreSQL and ClickHouse print 2^87 as
  `1.5474251e+26`, where the first precision that round-trips gives `1.54742505e+26`.
- The agreement tests write `0.1` to a float32 column, not `0.5`, which every engine read alike.

**New: the local operator moves a group onto Elasticsearch and off it** - breaking for maps
written since #134, which no release contained. A group there carries a write generation: the
library keeps the write-fence protocol in the index's own final pipeline, with a write block and a
refresh as the drain ([`docs/write-fences.md`](docs/write-fences.md)). Staging, the frozen
comparison and the cutover then take it like a group on any other engine
([`docs/local-cutover.md`](docs/local-cutover.md#elasticsearch-access-by-blocks)).
- **Access moves by blocks, not grants.** An API key's privileges are fixed when it is made, so
  nothing is revoked from one login. The side a decision retires is blocked for reads for good and
  keeps the holds that block its writes, against the runtime, an unknown login and the
  administrator's own search alike. The pause refuses writes and leaves the frozen data readable.
- **Runtime keys are qualified through `_has_privileges`.** No `manage`, `all`, `write`,
  `delete_index` or `delete` on their indexes, no cluster privilege that rewrites a fence,
  `read_pipeline`, and the fresh `sde_m_*` names covered in advance, because the operator grants
  nothing. A key holds `index`, not `write`: a delete runs no ingest pipeline, where an index or an
  update runs the final one (measured on 9.5.5), so a key that may delete goes past the fence.
  A role can also name an action and none of those privileges. So the operator asks by action, too,
  and refuses the update of an index's settings, which lifts a block. It also refuses the cluster
  actions that write or delete a pipeline, restore a snapshot, or write a role, a role mapping, a
  user or a password. The operator's own login reads the cluster's identity (`monitor`).
- **Both adapters copy and compare in key order** (`key_range`, `nth_key`, `count`, `copy_in`,
  backfill markers in `sde_backfill_state`), so `backfill` and `verify` work between Elasticsearch
  and the SQL engines in both languages. A copy is `create`: a document already there stays.
- `sde_map_state` and `sde_backfill_state` are read before anything creates them, so a runtime key
  needs no `create_index`, and one under another mapping is refused.
- A staging's index carries its creation marker in `_meta.sde.stage`, which every reader accepts
  (§7m). A relayout and an in-place index build on Elasticsearch are refused by name.
- A contract-6 map that leaves the generation out for an Elasticsearch group is now refused, as for
  every engine with fences. No released version wrote one, and such a map is issued again with
  one.
- Both libraries render the same fence pipeline, pinned by `conformance/fence-processors.json`, and
  a fence one library provisions is read by the other in the live tests.
- **Fixed after a second review, in both languages**
  ([`docs/write-fences.md`](docs/write-fences.md)):
  - Releasing the last hold lifts the block first, then rewrites the pipeline. In the other order
    an interruption between the two requests left a block with no hold to say whose it was. No
    retry lifted it, a resume refused, and the index of a published map stayed closed to its
    writes. What is left now is the hold, still refusing every write a runtime key can make, which
    a retry or a resume removes.
  - A fence whose pipeline is not the index's `final_pipeline` enforces nothing, and read as in
    force. It reads as an interrupted setup now, closed, and `resume_prepare` sets the pipeline
    again. A pipeline-level `on_failure` would index every write the processor refuses, so a
    pipeline carrying one is refused.
  - Elasticsearch answers an `if_version` conflict with a 400 reading "version conflict", not a
    409, so another executor's change to a fence came back as an engine error. Both are refused as
    another executor's.

**New: Elasticsearch in the TypeScript library** (`@smart-data-engines/sde/engines/elasticsearch`).
The same engine in the same layout as the Python adapter, with the mapping and the documents held
byte for byte by the shared vectors. Integers past 2^53 stay exact in both directions: responses are
parsed with them as `bigint` and requests write a `bigint` as its digits. A live slice writes with
one library and reads with the other, both ways. `searchEngine` lets an adapter refuse a search by
name, as the orderbook engine now does in both languages.

**New: `examples/book-stream/`**, Python and TypeScript. One exchange feed is sent to the orderbook
engine whole and as its changes. The book the engine composes is read back at every tenth step and
compared with the feed's own. Both halves send the same updates, and the `orderbook` CI job runs them.

**The orderbook engine's pin moves to `31b4390`**, which has its #244 and #245. In local mode:
- `flush()` keeps the engine open, where it closed it and opened it again.
- A flush after a write syncs before its checkpoint: 2.48-2.74 ms median after one row, on an
  i3-7100U.
- A process that ends without a flush or a close loses none of its writes, because the engine
  replays its WAL when it opens.

**New: Elasticsearch in the Python library** ([`docs/format-contract.md` §7m](docs/format-contract.md#7m-elasticsearch-an-index-per-entity-a-document-per-row)).
`sde.engines.elasticsearch.ElasticsearchEngine` holds a group in Elasticsearch 9: an index per
entity with a strict mapping, a document per row under its key's digest, writes, reads by key,
bounded scans, exact counts and `Session.search` from a text index of the library's own.
- Every value comes back as written: microseconds in a `long` for both instants, a decimal of up
  to eighteen digits times `10^scale`. `bytes`, `json` and wider decimals are refused at layout.
- The tokens a search matches are computed by the library and kept beside each text field, so the
  engine's analyzer decides nothing: `Session.search` reads only the rows that hold the tokens.
- No transactions, no summaries and no write generations: a group placed here is not moved.
- The transport is the standard library's, with TLS verified against `ca_cert`; plain HTTP is
  accepted to a loopback address only. `make es-up` starts one with its own CA and prints the DSN.
- `conformance/vectors/documents/` is the suite's thirteenth family: a row's `_id` and `_source`.
  `schema/019` and `020` pin the mapping. The TypeScript library renders both byte for byte.
- **Fixed after a second review, in both languages** (§7m):
  - A decimal no longer depends on the caller's decimal context. At a precision of ten, Python
    stored an eighteen-digit value rounded, and two keys shared one `_id`.
  - A `float` field keeps the float32 the engine indexes, so a filter and a read agree. A value
    past the largest float32 is refused before sending.
  - A search, a page, a count and the watermark refuse an answer some shard did not contribute to.
  - An index's whole mapping is compared, not only each field's type. A `normalizer` or a disabled
    `_source` changed answers while every type matched.
  - A token longer than one term and a lone surrogate are refused before sending, and a refused
    write names the engine's error type, never a reason that can quote the value.
  - A decimal bound with more digits than the column is answered as PostgreSQL answers it.
  - TypeScript keeps the sign of `-0.0`, and prints no credentials through `inspect` or `JSON`.
  - Both languages refuse the same DSNs. TypeScript had connected `:secret@` without the secret.
  - `documents/009` to `013` pin the float32, the token, the negative key and the surrogate.

**New: search, Python and TypeScript** ([`docs/logical-reads.md`](docs/logical-reads.md#search)).
`Session.search` returns the rows whose chosen text fields hold every token of a query, a page in
key order. The library applies one rule to every row - tokens of letters and digits after NFC,
matched without case one code point for one - so the answer is the same on every engine.
- On PostgreSQL and ClickHouse the library reads rows in key order and checks each one, at most
  `max_examined` rows a call. An engine's own `lower()` or collation never decides an answer.
- A search always reads the group's source. A map that routes a `search` shape is refused at load:
  a library that predates the kind refuses it as an unknown shape, so this one refuses it too.
- §6 enumerates one `search` shape for each entity with a `string` field, and the C++ library
  enumerates it as well. The window reports `examined` and `searched_on` for it, never the text.
- `conformance/vectors/search/` is the suite's twelfth family, with `routing/003`, `errors/083` and
  `telemetry/017` beside it, and [`format-contract.md` §7l](docs/format-contract.md#7l-search)
  states the rule. Neither the IR's number nor the map's moves: `model/002`-`004` gained their
  `search` shapes in `shapes.json`, and every existing identifier is unchanged.
- `QueryRefused` in TypeScript declares `name` as a `string`, so that `SearchRefused` can extend it.

**New: book streams and books by price, Python and TypeScript** ([`docs/orderbook.md`](docs/orderbook.md#books-by-price)).
`Session.book_stream` sends one book of the orderbook engine either whole, each side as `MREPLACE`,
or as its changes, with a whole side at the first send, after a failed one and at every resync.
`Session.book_at` reads the book the engine composes from them at an instant.
- Both need an orderbook engine that reads updates by price and announces `replace_side` (its #233),
  and refuse one that does not before sending or reading anything. The pinned engine is one.
- `conformance/vectors/books/` is the suite's eleventh family, and
  [`format-contract.md` §8c](docs/format-contract.md#8c-a-book-stream) states its rules. Neither the
  IR's number nor the map's moves: no IR and no map contains what a stream sends.
- `Session.save_many` writes updates by price on such an engine too: an update of a book's top
  levels leaves in it the prices that dropped out of them, unless it removes them with a quantity of 0.

## `smart-data-engine-sdk` 0.2.0 and `@smart-data-engines/sde` 0.2.0

Published on 10 October 2026, each tag on its first run of the release workflow, with attestations
on PyPI and provenance on npm. On npm it is `latest`.

Our own L2 orderbook engine becomes the third engine of both libraries, under placement map
contract 6. On the way there, a design evaluation and a general test of the whole product on a test
host found defects that are fixed here:
- rows the model forbids reached the engines;
- the library's reads used no index on a text column;
- the local operator refused to work beside a ClickHouse administrator.

Both libraries also work with ClickHouse 26.5 and later, where the released ones refused a table
with a one-column key right after creating it.

**Why 0.2.0 and not a patch.** Both libraries change things a caller depends on. The version number
has to say so to version ranges: npm's `^0.1.0` and pip's `~=0.1.1` both stop below 0.2.0, so an
application moves on when it decides to (§5.1 of [`docs/publishing.md`](docs/publishing.md)). What
changes for a caller:
- **A row the model does not allow is refused before any engine.** PostgreSQL used to store NULL in a
  required field, and ClickHouse stored `0` or `""` for one left out. Such a write now raises.
- **`sde.fixed_schema_mismatch` takes a required `nullable` argument** (Python).
- **A contract-6 map is refused by 0.1.x**, and a group on the orderbook engine needs one.
- **PostgreSQL tables are created with text columns `COLLATE "C"`.** A table created by 0.1.x keeps
  its collation, and Python names it with the remedy.
- **The operator counts a ClickHouse administrator only with the whole `ACCESS MANAGEMENT` group**
  (Python). A partial revoke of anything in it leaves no administrator, on 24.8 too, where such a
  user was admitted before.

**Fixed: ClickHouse 26.5 and later** (both libraries; the operator's two are Python's). From 26.5
the server reports three things in a new form, and each reader took the new form for something
else. Measured on 24.8, 26.5 and 26.9, and the key on nine releases:
- **A one-column key.** The libraries create it as `ORDER BY (id)`, and `system.tables.sorting_key`
  reads it back as `(id)`, where 24.8 to 26.4 read `id`; a list of two or more reads `a, b` on all of
  them. The catalogue reader refused the parentheses, so every table with a one-column key read as
  another design. Provisioning refused even the table it had just created, and so did everything
  that verifies a design: staging, a cutover, an index build. A running session reported it. Now
  one pair of parentheses around the whole of a key, an index's expression or a partition key is
  read as what is inside it, and only a list of names, or one function of one name, may be there.
- **An index built in place** (`sde-operator index`). The server records the materialization as
  `(MATERIALIZE INDEX <name>)` where 24.8 records `MATERIALIZE INDEX <name>`, and the operator looked
  for the second. So on 26.5 a build never saw its materialization finish: it waited out the signed
  budget and asked for recovery, and every resume started another materialization. Removing an
  index left an unfinished materialization of it running. Both forms are matched now.
- **An administrator beside the operator** (staging and cutover,
  [`docs/runtime-roles.md`](docs/runtime-roles.md#the-operators-login-and-the-principals-beside-it)).
  A user with a direct global `ACCESS MANAGEMENT` is admitted there. From 26.5 the server lists that
  grant member by member, because seven of its members are granted per user name, and the operator
  looked for the single row of 24.8. So on a current server it found no administrator and refused
  every staging and cutover beside one, naming the server's own `default` user. Now the whole group
  counts, as `system.privileges` defines it, however it is listed. A partial revoke of anything in it
  leaves no administrator, on 24.8 too, where such a user was admitted before.

CI runs the live slices of both libraries against ClickHouse 26.9 as well as the 24.8 LTS, on the
newest Python and the newest Node. The first was found by a checkpoint of the C++ library's engine
adapters against a current server, and the other two by running this suite against one.

**Fixed: the local operator beside the engine's administrator** (Python,
[`docs/runtime-roles.md`](docs/runtime-roles.md#the-operators-login-and-the-principals-beside-it)).
On ClickHouse the operator refused every operation when the server's administrator was not its own
login. It took the administrator's global grants for an undeclared grantee of the tables.
- A user with a direct global `ACCESS MANAGEMENT` is now admitted, as a PostgreSQL superuser always
  was and as `docs/local-cutover.md` promised.
- An in-place index build no longer refuses any other grantee, because it moves no authority.
- Staging and cutover still refuse anyone else covering a table, a role or a monitoring login with
  `SELECT ON *.*` among them. The refusal now names the principal and its grants.

A general test on 2 October 2026 found it: the first build was refused beside the administrator.
No test had run an operator that was not the administrator; now staging, cutover and a build do.

**Fixed: the library's own reads use the engines' indexes** (both libraries,
[`docs/format-contract.md`](docs/format-contract.md) §7a). On PostgreSQL every scan, count and
summary compares text as `("x" COLLATE "C")`, but the library created text columns in the default
collation, and every index on them with it, primary keys included. The planner uses an index only in
the predicate's own collation, so none of them served a read. Measured on 200 000 rows, a scan of one
station of a `(station, at)` key read the whole table in 27 ms; now it reads the key in 0.103 ms. On
ClickHouse a UUID equality was `toString(id) = ...` and read 25 of 25 granules; now it compares
natively and reads 1. A general test found it: a B-tree an agent decided, and the operator built
under traffic, left the scans it was decided for at 131 ms, before it and after it.
- PostgreSQL text columns are created `COLLATE "C"`. So is a text column in every index: built at
  provisioning, in place, or on a staged copy. Six `schema/` vectors carry the new bytes. Maps, model
  versions and signatures do not change.
- A table created before this release keeps its collation. An index built on it now serves the
  reads, but its primary key still cannot. Python logs `sde.schema.text_collation` for the primary key
  and for each declared index in that state, with the remedy. Either stage a fresh copy, or have an
  administrator run `ALTER COLUMN ... TYPE text COLLATE "C"`, which holds an exclusive lock on the
  table while its indexes rebuild.
- An in-place build resumed after an upgrade builds again an index of its own that an earlier library
  left without the collation.
- `python/tests/test_index_use_live.py` and `typescript/tests/index-use.live.test.ts` ask each engine's
  planner for the plan of the exact statement the library sent. Point `get` already used plain
  equality on both engines and was not affected.

**Fixed: a row the model does not allow is refused before any engine** (both libraries,
[`docs/format-contract.md`](docs/format-contract.md) §8b). `Session.save` refuses a field its entity
does not declare, a required field left out, and a required field given null. In TypeScript
`undefined` is refused like null. `Session.save_many` / `saveMany` refuses a null in a required field,
naming the row. A field is required when it is declared without `nullable`, and a key field always is.
Until now the engines answered for the library, each its own way, measured on PostgreSQL 15 and
ClickHouse 24.8:
- PostgreSQL stored NULL in a required field;
- ClickHouse stored a value nobody wrote: `0` for an integer left out, `""` for a string;
- ClickHouse's driver refused a null with a message about a column type.

A new `write` stage in the shared error vectors, `errors/078`-`082`, holds the refusal in both
runners. In each, one accepted write comes first, and the refused one must reach no engine. With
hashed identifiers, Python's refusal of an undeclared field now reads `declares no field`, as in
TypeScript. Rows stored before this release are unchanged.

**Changed: which fields may be null is part of the orderbook shape.** `sde.fixed_schema_mismatch`
takes a required `nullable` argument, which `sde.group_nullable(model, group)` derives. A model
declares `sequence_number` nullable and no other field (`sde.ORDERBOOK_NULLABLE`), and
`default_layout` refuses anything else. Both kinds of mismatch used to pass and then could not be
written, on an engine a group can never move off:
- a nullable `quantity`;
- a required `sequence_number`, which the server assigns.

The engine facts say so: `fixed_shape.nullable` and `fixed_shape.assigned_by_server`. A caller of
`fixed_schema_mismatch` must now pass `nullable`, and a call without it fails rather than returning
half an answer.

**Fixed: an orderbook read refuses a value outside the model's types** (both libraries). An engine
before `c1f14c0` read a stored quantity of 2^60 - 1 back as 2^64 - 1, and the adapters returned it as
an `int64`. Now the read is refused, naming the field.

**The orderbook adapter over TCP** (`smart-data-engine-sdk`, [`docs/orderbook.md`](docs/orderbook.md)).
- **Credentials, TLS and a timeout**, and an `orderbook://` DSN.
- **A chosen sequence number is refused before sending.** The server numbers every update itself.
  The current server refuses a chosen number, and an older one discarded it, so the row read back
  disagreed with the row written.
- **`Session.save_many` writes whole updates.**
- **`Session.scan` pages one book in key order** although the engine answers in arrival order.
- **`count` and `summarize` are refused by name.**
- **Values the engine cannot store are refused with the field named**, before anything is sent.

A new CI job, `orderbook`, builds the engine at a pinned commit and runs every orderbook slice
in-process and over TCP, plain and with credentials and TLS.

**Placement map contract 6: a group without a write generation** (both libraries,
[`docs/format-contract.md`](docs/format-contract.md) §7k).
- **A group may leave `write_epoch` out** when its engine cannot fence writes, as the orderbook
  engine cannot. Such a group has only a source, and `null` is not absence. A contract-5 library
  refuses the whole document.
- **A session checks the engine against the map, both ways.** It refuses such a group on an engine
  with write fences, and a group with a generation on an engine without them. Its writes carry no
  generation column, and the column stays reserved.
- **No staging, cutover or in-place index build acts on such a group**, and each carries it
  unchanged. The local operator needs no binding for its engine and refuses one.
- New vectors: `errors/074`-`077`, `migration/188`-`199`, `signature/015`. `errors/006` now declares
  contract 7.

**The orderbook adapter in TypeScript** (`@smart-data-engines/sde/engines/orderbook`,
[`docs/orderbook.md`](docs/orderbook.md)). It speaks the engine's TCP protocol itself, with
credentials and TLS, and makes the reference's decisions with its refusals. That covers whole
updates in batches of 64, pages in key order from an engine that answers in arrival order, the
server's sequence number, and count and summarize refused by name. A TypeScript session can now
open on a map with an orderbook group. As in Python, a count's or a summary's refusal now comes from
the adapter's own reason (`countRefusal`, `summaryRefusal`), before the call is timed.

**A trading firm's application on three engines** ([`examples/trading/`](examples/trading/)). Depth
on the orderbook, orders and fills on PostgreSQL and trades on ClickHouse, from one contract-6 map.
It provisions, writes and verifies every row from Python, and its TypeScript half reads what the
Python half wrote. CI runs it on all three engines.

**The orderbook engine pin is `9f55e84`**, past the engine's #198. A quantity of exactly 2^60 - 1
used to read back as 2^64 - 1, and every later quantity in its segment as 0. Both libraries' slices
now read the edges of the quantity range back.

**`sde.engine_facts(dialect)`** (Python): what each engine can and cannot do, as data. It covers the
schema (derived, or the fixed orderbook shape), transactions, the key, write generations, the write
unit, the reads, and what an orderbook scan needs. The control plane gives it to the model that
decides placement. Each fact is tested against its adapter and engine.

## `smart-data-engine-sdk` 0.1.1

Published on 28 September 2026, on the first run of `python-v0.1.1`, with attestations.

A patch release of the Python library alone. `@smart-data-engines/sde` has no 0.1.1. Of what it
ships, only the version field has changed since 0.1.0, to a development version. One tag per
language keeps an otherwise identical package from going out under a new number (§5.1 of
[`docs/publishing.md`](docs/publishing.md)).

**Fixed.** Resume and abandonment of a PostgreSQL in-place index build
used to read the catalogue while the interrupted statement was still running. A deadline or a
killed operator ends the client, not its `CREATE INDEX CONCURRENTLY`. Recovery then either raced
that statement's commit and failed with "tuple concurrently updated", or dropped the index it was
finishing. Both now wait for the statement to end, then keep what it finished
([`docs/in-place-index.md`](docs/in-place-index.md)).

## `smart-data-engine-sdk` 0.1.0 and `@smart-data-engines/sde` 0.1.0

Published on 27 September 2026, each tag on its first run of the release workflow, with attestations
on PyPI and provenance on npm. On npm it is `latest`.

The first final release. The libraries are the release candidates below: apart from the version
itself, nothing in `python/src`, `typescript/src` or `typescript/bin` changed after `python-v0.1.0rc1`
and `typescript-v0.1.0-rc.1`.
The candidates were verified from the registries before this number was set:
- the registries' artefacts are the ones the release gate checked;
- the PyPI package runs the library's suite;
- the npm package's signatures and provenance verify;
- both compute the same model version;
- the Weather starter ran end to end from the registries.

Two things changed around the libraries:
- the release workflow checks the registry for longer than its cache (#95), and says why npm
  refused a publish if it does (#96);
- the documents describe a released SDK (#96).

## `smart-data-engine-sdk` 0.1.0rc1 and `@smart-data-engines/sde` 0.1.0-rc.1

Published on 27 September 2026. These are the first release candidates published through the
release workflow, with attestations on PyPI and provenance on npm. They cover everything since
`0.1.0.dev0`, the development release that claimed the PyPI name on 12 September 2026.

**Runtimes.** Python 3.11 to 3.14 and Node 18 to 26, every version tested in CI
([`docs/platforms.md`](docs/platforms.md)).

**Placement maps and moving data.**
- Map contract 5 carries a physical design for each group: key order, a time partition, and indexes
  from a closed vocabulary. It is checked against the engine's own catalogue
  ([`docs/physical-design.md`](docs/physical-design.md)).
- Write generations are enforced by the engine. Migration verification is bound to the project, the
  immutable map and the group.
- The local operator, `sde-operator`, handles all copy and index work:
  - it executes and recovers signed cutovers;
  - it stages fresh copies, also within one engine;
  - it builds, removes and replaces indexes in place, without a copy or a write pause;
  - it abandons a staging that cannot finish.

**Sessions.**
- Both languages have bounded batch writes, point reads, keyset scans, counts and exact numeric
  summaries.
- Session and transaction ownership.
- Verified TLS to both engines ([`docs/engine-connections.md`](docs/engine-connections.md)).
- Values keep their precision. Timestamps keep their microseconds in TypeScript reads and in
  ClickHouse parameters from Python, and ClickHouse JSON numbers stay exact.

**Telemetry.** The window document reports three things:
- each operation's shape;
- the fields each read filtered on, by name only;
- the group's size, index share, daily growth, time-filtered share and write burstiness
  (`Session.measure_storage()` / `session.measureStorage()`), as numbers only.

**The Weather starter.** `sde-weather` (Python) and `sde-weather-ts` make up a local, recoverable
customer starter ([`docs/weather-starter.md`](docs/weather-starter.md)):
- restricted runtime credentials;
- point, analytics, fleet and alerts workloads;
- operator handoffs;
- an ownership-checked reset.

**Releasing.** A release is a per-language tag, behind a gate, artefact checks and OIDC publishing
with no stored credential. The npm dist-tag is chosen from what the registry already holds.
