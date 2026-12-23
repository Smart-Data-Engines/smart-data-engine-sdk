# Smart Data Engine — client libraries

[![check](https://github.com/Smart-Data-Engines/smart-data-engine-sdk/actions/workflows/ci.yml/badge.svg)](https://github.com/Smart-Data-Engines/smart-data-engine-sdk/actions/workflows/ci.yml)
[![CodeQL](https://github.com/Smart-Data-Engines/smart-data-engine-sdk/actions/workflows/codeql.yml/badge.svg)](https://github.com/Smart-Data-Engines/smart-data-engine-sdk/actions/workflows/codeql.yml)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Node 18+](https://img.shields.io/badge/node-18%2B-blue.svg)](https://nodejs.org/)

Declare your data model. We decide which database engine each part of it lives in, how it is laid out
there, and when it should move — and move it while your application keeps running.

Your code never names a table or an engine. That absence is the product: it is what lets the physical
schema change underneath you without touching a line of your code.

```python
from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID
import sde

@sde.entity
class User:
    id: UUID
    email: str

    class Meta:
        pii = ["email"]

@sde.entity
class Order:
    id: UUID
    user: sde.Ref[User]
    total: Annotated[Decimal, sde.precision(12, 2)]
    created_at: datetime

    class Meta:
        residency = "EU"

@sde.entity
class Event:
    id: UUID
    name: str
    at: datetime

model = sde.build_model(User, Order, Event)
print(model.version)
```

This prints `2058b939ede6b13c`. The TypeScript example produces the same model version.

`User` and `Order` are related, so they are placed together and get a row store. `Event` is joined to
nothing, so it is free to go somewhere built for it. That split — the transactional core in one
engine, the stream nobody joins in another — is the decision most applications get wrong once, at the
start, and never revisit, because moving a live table is a project rather than a decision.

## Status

**Early.** What works today is the whole path, end to end: declaration, canonical model and version,
colocation groups, operation shapes, placement maps with signature verification, routing, hashed
identifiers, telemetry aggregated into a window document, schema rendered as a value, participation
in a migration that runs while the application serves traffic, query plans read back from a live
server, and **four engine adapters** across the libraries — PostgreSQL, ClickHouse, Elasticsearch and the
[orderbook engine](https://github.com/Smart-Data-Engines/low-cost-and-low-latency-orderbook-dbengine).
The first three create a schema or index and read and write through it.

Two engines is the first point at which any of this means anything. Between a row store and a column
store lies the decision most applications get wrong once, at the start, and never revisit; with one
adapter there was nothing to choose between.

The orderbook engine stores L2 depth in a shape fixed in its own C++ source, so there is no
`CREATE TABLE` to send it and the relationship inverts: for PostgreSQL and ClickHouse you declare a
model and we choose the physical schema, and here the engine has already chosen. A group either *is*
that shape or it cannot be placed there, and `sde.ORDERBOOK_SHAPE` is the shape.

Three differences from a general-purpose store are named rather than smoothed over, because a client
planning around this engine needs to know which promises it does not make. It has no transactions.
It does not enforce a key — two writes with the same one both persist, measured, so a read by key
**refuses** when it finds two rather than answering with one of them. And its unit of work is an
update of N depth levels rather than a row, because `level` is a price's index inside an update and
not a column the write API accepts; a single-row write can therefore only produce level 0, and any
other value is refused rather than stored at 0 with the read disagreeing with the write.
`save_many` writes whole updates instead, and `scan` pages one book in key order although the engine
answers in arrival order. [The orderbook adapter](docs/orderbook.md) describes both modes - in-process
and over TCP with credentials and TLS - and every refusal.

Smoothing any of those over had only bad forms. Mapping a client's field names onto the engine's
would mean guessing which declared field is the price from what it is called, and reasoning from a
name is what this library refuses everywhere else.

The PostgreSQL and ClickHouse adapters share an agreement test. `save()` the same value
through both adapters, read it back from each, and the two results have to be equal — in content *and*
in Python type. That test found two divergences the moment it existed: a naive `datetime` landed in
PostgreSQL as 12:00 and in ClickHouse as 10:00, and a `timestamptz` came back timezone-aware from one
engine and naive from the other, so the same field read from the two could not even be compared. Both
are fixed; the test is `python/tests/test_engine_agreement.py`, it needs both servers, and CI fails if
it skipped.

Migration works, and it was built last on purpose: one lost row ends a product like this, so it came
after three checkpoints and with a test that deliberately drops writes in order to prove the
verification notices. The work on the data is in these libraries rather than in the control plane,
because copying and comparing rows means reading them — `sde.backfill` and `sde.verify` — and what
crosses the boundary is counters, never rows. Verification is a gate rather than a report: reads are
not switched to a copy that does not match.
The Python [local cutover operator](docs/local-cutover.md) adds durable execution and crash recovery
for signed generation-bearing packets, including native access changes for existing Python and
TypeScript processes. [Staging](docs/staging.md) creates successive fresh copies while preserving
the source and local recovery history; controller handoff and workload qualification are separate.
`sde-operator backfill` fills a copy while the application keeps writing, so that the cutover's
write pause compares the two and repairs what differs
[instead of copying the group](docs/local-cutover.md#filling-the-copy-before-the-pause).
A design that only changes indexes - adds, removes or replaces them - is carried out
[in place](docs/in-place-index.md), on the live tables and without pausing a write, instead of
through a copy.
[Leaving](docs/departure.md) needs no export: `sde-operator depart` lists what the library and its
operator left in your engines - write fences, which refuse your own code's writes, and bookkeeping -
and removes it, never a row.
[Erasing a person's data](docs/erasure.md) - a request under Article 17 of the GDPR - is
`sde-operator erase`: it finds every table of the map in force that holds the entity, deletes the
keys' rows from the copies and then the source, counts again, and keeps a receipt that names no key.
[Every statement the libraries and the operator can send to your engines](docs/engine-statements.md)
is listed by engine, with who sends it and when, and a test holds the list to the source.
The opt-in [workload qualification](docs/cutover-qualification.md) runs installed Python and npm
artifacts under mixed traffic and checks scheduled latency, native recovery and acknowledged values.
[Session lifetime](docs/session-lifecycle.md) defines borrowed/owned connections and transaction
ownership for concurrent applications.
The [Weather starter](docs/weather-starter.md) provides a local setup, restricted runtime clients in
Python/TypeScript, measured telemetry, operator handoffs and an ownership-checked reset. It ships in the
current releases, [`smart-data-engine-sdk` 0.3.0](https://pypi.org/project/smart-data-engine-sdk/0.3.0/)
and [`@smart-data-engines/sde` 0.3.0](https://www.npmjs.com/package/@smart-data-engines/sde/v/0.3.0).
Read the [upgrade guide](docs/upgrading.md) before updating from 0.2.0.


What does not exist yet is a library in any other language than these three: `java/` and `rust/`
are the next two and neither directory is here. The day one of them appears, the test over this page fails until the row
below has been rewritten.

| Library | Tier | Status |
|---|---|---|
| [`python/`](python/) | 0, 1 and 2 for PostgreSQL, ClickHouse, Elasticsearch and the orderbook engine, plus hashing | reference implementation |
| [`typescript/`](typescript/) | 0, 1 and 2 for PostgreSQL, ClickHouse, Elasticsearch and the orderbook engine, plus hashing | passes the same vectors, byte for byte |
| [`cpp/`](cpp/) | 0, 1 and 2 for PostgreSQL, ClickHouse and the orderbook engine, plus hashing | passes every vector of its tiers; built from source with CMake |
| `java/`, `rust/`, then C#, Go, Kotlin, PHP, Ruby | — | contributions welcome; the contract now has three implementations, which is what made it safe to invite them |

That qualification used to say something different, and the change is the point of it. Until
6 September 2026 the `telemetry/`, `schema/` and `migration/` vector sets named in
`docs/format-contract.md` §10 **did not exist**, so Tier 1 and Tier 2 were backed by the reference
implementation's own tests and by slices against real servers — which verifies that it works, not
that a second implementation would agree with it. That cost nothing while one library claimed those
tiers, and the paragraph said what would happen on the day a second one did: *the vectors come
before the claim does*. TypeScript reached Tier 2 on that day, so all three sets were written first.

Closing the gap found five defects in the implementation that had claimed those tiers unchecked, and
that is the honest argument for the whole exercise. Each is described in the contract, with the
family that found it.

The table above is this repository's layout. The list of what each library *supports*, and who fixes
it when it breaks, is [`docs/implementations.md`](docs/implementations.md), and that is the one to
read before depending on any of it.

## What you declare, and what you do not

You declare entities, relations, and four invariants. Everything else about storage is ours.

The four exist because no amount of watching traffic reveals them:

| Declaration | Why traffic cannot tell us |
|---|---|
| `atomic_with` | that two entities must commit together is a business rule, not a pattern |
| `residency` | where data may legally live is not visible in a query |
| `pii` | which column is personal data determines retention and what may be denormalised |
| `cost_ceiling` | your budget is not in your workload |

If a future feature needs a fifth declaration, that is a change to what the product promises rather
than a new configuration option, and it will be argued about as one.

## Open core, stated plainly

These libraries are Apache-2.0 and free. The **control plane** — the placement planner, the scoring
model, the migration orchestrator — is private, and that is the part you pay for.

Your choice of adapter determines who processes the records. The native adapters connect to
the database endpoints you configure. A [hosted API adapter](docs/failure-semantics.md) sends
records to the service that handles those requests. Its gateway and authorization service
must also be available.

### Three things you can verify in the SDK

- **Routing is local.** [The router](python/src/sde/routing.py) chooses a destination from
  your placement map. With native connections, applications can keep using that map during
  a control plane outage.
- **Telemetry carries no values.** An operation shape is assembled from the structure of a call, not
  from a query string, so there is nowhere for a value to come from. Compare that with the SQL route,
  where you receive a string full of literals and strip them out with a parser you hope is complete.
  The one thing it reads from your engine is its catalogue - how many bytes each group's tables
  occupy, when you call `measure_storage()` ([runtime roles](docs/runtime-roles.md)) - and a byte
  count is not a row.
- **It works without an account.** You can load a hand-written unsigned map locally.
  Database connections still require the credentials and network access your engines expect.

What is refused is a map that *claims* to be ours, by carrying a signature, when there is no key to
check the claim against. An unverifiable claim is worse than no claim.

One more refusal is worth knowing about, because it means the library keeps a little state. A
signature says a document is authentic and says nothing about whether it is current — a signed map
for version 3 verifies correctly forever. So a **signed** map is refused if it is older than one
already applied against your engines, and remembering which one that was needs a table:
`sde_map_state`, append-only, in your own engines, holding a map version and a timestamp and nothing
else. Equal is fine; restarting is ordinary. `session.rollback_protection` says whether it is in
force, because a guarantee whose state you cannot read is one you have to take on trust — and for an
engine whose schema is fixed in its own source there is nowhere to keep it, so the answer there is
`unavailable` rather than a pretence. An **unsigned** map is never checked: it is your document, and
in the no-account mode this costs nothing, creates nothing and queries nothing.

## The one hard rule across four languages

Four libraries computing the same model version is not a nice property, it is the difference between a
working product and a broken one. If Python and Java disagree, the same model arrives at the control
plane as two models, gets two placements, and half a fleet writes to a different set of tables.
Nothing about that fails at compile time.

So the encoding is specified at the byte level in [`docs/format-contract.md`](docs/format-contract.md)
— UTF-8, keys NFC-normalised then sorted by code point, no insignificant whitespace, minimal escaping,
no float literals, a closed type vocabulary so that `Decimal` and `BigDecimal` land on the same bytes.
And [`conformance/`](conformance/) holds the vectors — **687 of them, in fifteen families** — that every
library runs in its own test runner, so a divergence is a red test for whoever caused it rather than
an operation written to the wrong engine in production.

`conformance/vectors/model/001-single-entity` was written by hand from the document rather than
generated, which makes it the one vector that proves the document says enough to implement from. So
was every vector under `conformance/vectors/canonical/`.

### What the second implementation found

Writing TypeScript against the contract, rather than translating Python into it, found a divergence
worth the entire exercise. JavaScript compares strings by UTF-16 code unit; the contract requires code
point order. Those agree for everything in the Basic Multilingual Plane, so no test written with Latin
or CJK identifiers can see the difference — and they disagree above U+FFFF, where an astral character
is a surrogate pair starting at 0xD800 and therefore sorts *before* U+E000 instead of after. One field
name like that and two libraries produce two versions of one model.

Then mutation testing found that the first vector written for it did not actually cover the bug. Every
object key in the model IR is fixed ASCII, so swapping the object-key comparator for a naive sort
passed the whole suite; field names reach the IR as array elements, through a different comparator. The
`canonical/` vectors exist to close that, and both call sites are now verified by deliberately breaking
them and watching the suite go red.

### What the third implementation found

The same experiment, done deliberately: on 6 September 2026 a Tier 0 library was written in **Go**,
from the contract and the vectors alone, to find out whether that document really is sufficient to
implement from without asking us. All 49 vectors passed on the first run, so the encoding half of the
claim held. Everything the vectors did not reach did not: **six defects in these two libraries**, the
worst of them a placement map whose groups were validated in the document's own key order, so one
document refused differently depending on how a JSON parser handed the keys over — and the vector
that was supposed to cover it failed in Go, whose maps iterate in a randomised order, in 5 of 20 runs.

Eleven vectors came out of it. The Go code did not: it was a measurement, not a library, and a fourth
implementation nobody keeps working is worse for a client than none.
[`docs/implementing.md`](docs/implementing.md) has the findings, the order to build a library in, and
a table of what each language does to you. [`docs/implementations.md`](docs/implementations.md) is the
list of which libraries exist, what each one really does, and who fixes it when it breaks.

### What the fourth implementation found

The same experiment one day later and one tier further up: **Rust**, Tier 0 *and* Tier 1 *and*
Tier 2, from the contract and the vectors alone. The day before, those two upper tiers had gained
vectors for the first time, and a claim is worth auditing on its first day rather than its
hundredth. Two hundred and thirty-four assertions, one red — and the red one was a misreading of a
refusal rather than a defect in it.

Rust was not chosen only for having no library here. Its traits are dispatched **statically**, so a
capability cannot be a missing method, and the reference answers "can this engine keep the
bookkeeping" by looking for members. That question does not exist in this language, which is what
makes it the one that finds the assumption. Java, C# and Go with non-optional interfaces have the
same shape, and the capability has to be data on the value — which §7 of the contract already
required.

**Ten findings, and the worst of them was an escaper.** ClickHouse reads a backslash inside a
backtick-quoted identifier as an escape introducer; this library escaped the backtick and left the
backslash alone. A field named `` `a\nb` `` therefore reached the server as a column called `a`, a
newline and `b` — a different name, accepted in silence — while `` `back\slash` `` survives
untouched, which is what makes the defect look absent. It was measured by reading the name back out
of `system.columns`, because the statement is accepted either way. No vector in `schema/` carried a
delimiter inside an identifier, so the escaping could be removed in its entirety and the family
stayed green. PostgreSQL is the reverse — it doubles the quote, leaves the backslash literal, and
backslash-escaping the quote there is a *syntax error* — so there is no escaper for the two dialects
to share.

Two of the ten were defects in a live test rather than in a library, and both were about reach: one
statement of the `schema/` family had **never executed**, because an earlier vector had created a
table of that name and `CREATE TABLE IF NOT EXISTS` never parsed the body, and the test stopped at
"the server accepted it", which a wrong escaper passes. The rest are in
[`docs/implementing.md`](docs/implementing.md), including two percentile conventions in one document,
zero-row results from *failed* reads averaged into cardinality, and `partition_by` — in the format
from the beginning, emitted by the control plane, rendered by nobody, and now refused on both sides.

The Rust code was a measurement too, and it is not in this repository either, for the same reason
the Go code is not.

### What the fifth implementation found

**C++** began at Tier 0 with hashing on 6 October 2026. Today [`cpp/`](cpp/) supports Tier 2
for PostgreSQL, ClickHouse and the orderbook engine. The
reference's source was open while it was written, because a library that must give the same answers
and the same messages on documents the vectors never show it is a port of behaviour, not only of the
contract.

Every vector of its tier passed. What it found is where the reference's behaviour is an accident of
its runtime rather than a rule. A materialisation id written as `true` is the string `"True"` in
Python and `"true"` in TypeScript, so one map names two different copies. A lag budget written as a
string is accepted by both. And seven rules no vector can see - a mutation removing each one left
every vector green, among them a write routed at a copy rather than the source. Each of those is a
rule of the contract now, refused alike by all three libraries with a vector of its own; the list is
in [`docs/implementing.md`](docs/implementing.md#the-third-implementation-c).

## What happens when something fails

[`docs/failure-semantics.md`](docs/failure-semantics.md), one row per failure: the engine not
listening, a host that accepts the socket and says nothing, a connection cut under an operation, a
write during a migration, a map from the wrong model, us being unreachable, your subscription
lapsing. Each row says what your call does, what is retried, what can be lost, and which test pins
it. Written before the first sale rather than after the first incident, and two of the three
connection failures it documents turned out to be defects rather than gaps: neither adapter bounded
opening a connection, so a silent host hung the caller's request path.

## Getting started

```bash
cd python && python -m venv .venv && .venv/bin/pip install -e '.[dev,signed,postgres]' && cd ..
cd typescript && npm install && cd ..
make pg-up && make check
```

`make check` runs all three languages; the C++ library needs CMake, Ninja, OpenSSL 3 and utf8proc
([`cpp/README.md`](cpp/README.md)). It does not stop at the first failure across them on purpose: if
Python and TypeScript have both drifted, you want to see both, because the fix is usually in the
contract rather than in either library.

The integration slices run against real servers rather than fakes. A fake would agree with whatever
this library believes about types, quoting and transactions, which is exactly the set of beliefs
worth checking.

The orderbook slices are split rather than waived. That engine's server and shared library are
built from C++, so they cannot run wherever the other suites do. Everything the
adapter *decides* happens before the client library is called and is tested against fakes, which run
everywhere:
- the shape check, the level refusal and the refusal on a duplicate key;
- the sequence number over TCP and the ranges of what the engine stores;
- updates in a batch, and pages in key order.

What a fake cannot check is whether the engine still behaves as measured. The CI job `orderbook`
builds the engine at the commit `.github/orderbook-engine.txt` pins and asserts those measurements
against it in both of its modes, in-process and over TCP, plain and with credentials and TLS. It also
runs one scenario on all three engines, a staging, a cutover and an index build between PostgreSQL and
ClickHouse beside a group on the orderbook. It fails if any of them was skipped. Running them locally
is described in [the adapter's page](docs/orderbook.md).

If the engine changes, those files fail and the fakes stop describing something true — which is the
failure mode a fake normally hides.

## Contributing

[`CONTRIBUTING.md`](CONTRIBUTING.md), and the short version: read the format contract, pass the Tier 0
vectors in your own runner, be honest about which tier you reach, and write an API that is idiomatic in
your language rather than Python transliterated.

## Licence

Apache-2.0. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).

Batch operations: [logical bulk writes](docs/bulk-writes.md) document `save_many` / `saveMany`,
bounds, source/copy ordering and uncertain outcomes.

[Logical reads and exact summaries](docs/logical-reads.md) cover scan, count and summarize,
including portable keyset pages, typed values and explicit failure semantics.

Engine credentials and verified TLS configuration: [connection guide](docs/engine-connections.md).

[What works with what](docs/compatibility.md): the engine versions the suites run against, the
drivers, and the map contracts and signed packets each release reads. [Upgrading](docs/upgrading.md)
says, release by release, what can make a working application fail and what to do about it.

Physical design (placement map contract 5): [key order, ClickHouse partitions and index
methods](docs/physical-design.md) - what a map can declare, how it renders, how the result is read
back from each engine's catalogue, and why provisioning refuses a difference a running session only
reports.

A group on an engine that cannot fence writes (placement map contract 6):
[generation-bearing maps](docs/generation-maps.md) - a group on the orderbook engine next to groups on
PostgreSQL, ClickHouse and Elasticsearch, which still move, while it stays where it was placed.
