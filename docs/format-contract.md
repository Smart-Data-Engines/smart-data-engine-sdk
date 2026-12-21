# The format contract

Contract version: **1** (see `conformance/contract-version.txt`)

This document is meant to be sufficient to write a new SDE library from, in any language, without
asking us anything. If it is not, that is a bug in this document and worth reporting as one.

Everything here is pinned by `conformance/vectors`, and
`conformance/vectors/model/001-single-entity` was written by hand from these rules rather than
generated from an implementation — so it is the one vector that proves this document says enough.

## Why this exists

Four libraries computing the same model version is not a nice property, it is the difference between
a working product and a broken one. If Python computes `model_version` differently from Java, the
same declared model arrives at the control plane as two models, gets two placements, and the two
halves of a client's fleet write to two different sets of tables. Nothing about that fails at compile
time and nothing about it looks wrong in a log.

So the parts that have to agree are specified at the byte level, and the parts that do not are left
to each language's taste.

## 1. Canonical encoding

The canonical form of any structure is JSON, restricted so that exactly one byte string is possible
for a given value.

1. **UTF-8, no byte order mark.**
2. **Object keys are NFC-normalised, then sorted by Unicode code point.** In that order. Sorting
   first would place `e` + U+0301 under `e` and the composed `é` at U+00E9, which are different
   positions for what must be the same key.

   **By code point, which is not the same as your language's default string comparison.** JavaScript,
   Java and C# all compare strings by UTF-16 code unit. For anything in the Basic Multilingual Plane
   the two orders agree, so the difference is invisible in any test written with Latin or even CJK
   identifiers. Above U+FFFF they diverge: an astral character is a surrogate pair starting at
   0xD800, so UTF-16 order places every emoji and every CJK extension character *before* U+E000
   while code point order places them after. One such field name would hash differently in two
   libraries, the control plane would see two models, and nothing would fail until half a fleet was
   writing to the wrong tables. This was found by writing the second implementation, which is the
   argument for writing it early: `conformance/vectors/canonical/001-key-order-by-code-point` and
   `model/004-astral-identifier` exist so it cannot come back.
3. **No insignificant whitespace.** `{"a":1,"b":[2,3]}`. No space after `:` or `,`, no newlines, no
   trailing newline.
4. **Every string value is NFC-normalised.**
5. **Escaping is minimal and exhaustive.** Escape only:
   - `"` as `\"`
   - `\` as `\\`
   - U+0008 `\b`, U+0009 `\t`, U+000A `\n`, U+000C `\f`, U+000D `\r`
   - any other code point below U+0020 as `\u00xx`, lowercase hex
   Everything else is emitted as raw UTF-8. In particular **do not** escape non-ASCII characters,
   `/`, U+2028 or U+2029. Several widely used JSON writers do escape some of those; any of them would
   change the hash.
6. **No floating point values.** Integers are JSON numbers; anything fractional is a decimal string.
   A language whose JSON writer emits `1.0` for an integral float must not be used as-is.
   *Note the distinction:* a field may have type `float64`. The IR records the type's *name*, which is
   a string. There is no float literal anywhere in the encoding.
7. **Integers are the shortest decimal form.** No `+`, no exponent, no leading zeros. A language with
   64-bit integers must reject a value it cannot represent rather than truncate it.
8. **Object keys are unique after normalisation.** Two keys that differ only in composition are the
   same key, and a structure containing both is an error rather than a last-one-wins.

Arrays are not this layer's concern: whoever builds the structure sorts where order carries no
meaning, and records an explicit index where it does.

## 2. Identifiers

```
model_version = lowercase_hex(sha256(canonical_bytes(ir)))[:16]
shape.id      = lowercase_hex(sha256(canonical_bytes(shape)))[:16]
```

Sixteen hex characters, which is the first eight bytes of the digest.

## 2a. Hashed identifiers

A client may replace every identifier in their model with a keyed digest, so that we never see that
they have an entity called `patient_diagnosis`. The salt stays on their infrastructure and is never
serialised into anything — not a model, not a telemetry window, not a support attachment.

Hashing is optional. Its **bytes are not**: a client can run one service on the Python library and
another on the TypeScript one against the same model, and if the two derive different digests they
compute different `model_version` values and each refuses the other's placement map. So a library that
offers hashing at all must derive it exactly like this:

```
digest(salt, parts)  = lowercase_hex(hmac_sha256(salt, join(nfc(parts), U+0000)))[:12]

entity   E           -> "e_" + digest(salt, [E])
field    F of E      -> "f_" + digest(salt, [E, F])
relation R on E      -> "r_" + digest(salt, [E, R])
```

Five details, each of which a port can get wrong while every ASCII test still passes:

- **NFC before the HMAC, not after.** §1 normalises before emitting bytes, which is why two libraries
  that declare `Zamówienie` in different normal forms agree on the model version. Hashing the raw name
  throws that guarantee away and nothing in an English-only test suite notices.
- **U+0000 as the separator, not concatenation.** `("User", "id")` joined without one collides with
  `("Use", "rid")`. Unlikely is not a guarantee when the consequence is two fields sharing one column.
- **The prefix is outside the HMAC.** It labels a digest for whoever reads a table name; it is not part
  of the message. A field of `A` named `B` and a relation on `A` named `B` therefore share a digest and
  differ only by prefix, which is intended.
- **Twelve hex characters**, i.e. 48 bits — half the length of a `model_version`, because these appear
  in table names. A collision would merge two entities into one, so it is **checked and refused**, never
  merged.
- **Fields and relations are hashed with their entity.** The same field name on two entities must give
  two digests, or we learn that both have a field called `email` without being able to read the name —
  the structural leak hashing exists to close.

A seventh detail, for a port rather than for the arithmetic: **the container holding the name map
must not reserve any identifier.** A JavaScript object literal inherits `Object.prototype`, so
`map["__proto__"] = digest` is silently a no-op and reading it back yields the prototype — and
`map[source] ?? {}` returns `Object.prototype` rather than falling through, so the next write pollutes
every object in the process. Our TypeScript library had exactly that while Python, whose `dict` has no
reserved keys, was correct: one model, two languages, a correct answer in one and a corrupt one in the
other. `conformance/vectors/hashing/003-reserved-object-keys` pins the digests for `__proto__`,
`constructor`, `toString` and `valueOf` so no port can lose it. Whatever a language's equivalent hazard
is — a case-insensitive map, a map that forbids an empty key, a name colliding with a built-in — that
vector is what finds it.

A sixth detail, added after it went wrong here rather than in advance: **the salt is a byte string,
and where a library reads it from a file it reads the file verbatim.** No trimming, no whitespace
handling, no text decoding. This is part of the contract and not an implementation choice, because a
Python service and a Node service in one deployment share one salt file and must derive the same
digests from it. Our Python library called `.strip()` on the file, "to tolerate a trailing newline",
which removes six byte *values* — space, tab, LF, CR, `U+000B`, `U+000C` — so a random 32-byte salt
was silently shortened about 5% of the time. The process that generated the salt then used all 32
bytes and every later process used the remainder: one client, one declared model, **two model
versions**. A library that wants to accept a hand-written salt has to define an encoding for the file
(hex or base64) and say so; it must not guess by stripping.

The contract version is **not** bumped for this. Nothing in the derivation above changed; the rule was
always implied by "the salt", and the fix makes one implementation produce the answer the document
already specified. The consequence for an affected client is worth saying plainly all the same: if your
salt happened to begin or end with one of those six bytes, your `model_version` changes when you
upgrade, and you need a new map — the same thing that happens when a salt is replaced, and for the same
reason.

What is **not** hashed, and why:

| Not hashed | Because |
|---|---|
| `residency` | a jurisdiction, and a hard placement constraint; a hashed constraint is unenforceable |
| `cost_ceiling` | a number and a currency |
| types, keys, nullability | the physical schema is derived from them, and none of them is a name |

Two consequences a client has to be told rather than left to discover:

- **Hashing is a model change, not a setting.** A group is named after its alphabetically first member
  and a shape id includes group and entity names, so the IR differs, the version differs, and the
  existing map is refused. Switching hashing on requires a new map.
- **The client's own tables get opaque names** like `e_9c1f2a7b3d40`, because the physical layout comes
  from a map keyed by hashed names. For a regulated deployment that is the point; elsewhere it is a real
  cost, which is why this is off unless asked for.

## 3. The neutral type vocabulary

No language's own type names reach the IR. Each library maps its host language onto this closed set:

```
bool
int32  int64
float32  float64
decimal(p,s)
string  bytes  uuid
date  timestamp  timestamptz
json
```

`decimal` is written `decimal(12,2)` — precision, comma, scale, **no spaces**. Precision and scale are
both required: a decimal without them is not a storable type in any engine we place data in, and
letting the engine choose would make the physical schema depend on something the model never said.

`timestamp` has no zone; `timestamptz` has one.

A host type with no mapping is an error. Do not guess. If a language has an obvious-looking type that
maps ambiguously — Python's `datetime`, which may or may not carry a zone — pick a default, document
it in that library's own documentation, and provide an explicit way to ask for the other one. The
Python library maps `datetime` to `timestamptz` and offers `sde.Timestamp` for the naive form.

### 3.1 The other direction: an engine need not map every neutral type

The vocabulary above is what a *model* may say. What an engine can store is a separate question, and
the two are allowed to differ — a neutral type an engine cannot hold **faithfully** must be left
unmapped rather than approximated.

The rule is one sentence: **an engine adapter that cannot round-trip a neutral type does not map it,
and the effect is a placement constraint rather than a lossy column.** Deriving a layout raises, the
planner therefore cannot put a group containing such a field in that engine, and the refusal happens
where a map is built rather than where a value is read.

Two live examples, and the point of naming them here is that both look like they work:

- **`bytes` in ClickHouse.** A `String` column stores the bytes correctly — `hex()` and `length()` on
  the server confirm it. The *read* is what fails: the driver decodes the column to text, cannot decode
  bytes that are not valid UTF-8, and returns their hex representation as a string. Nothing
  distinguishes a binary `String` column from a text one on the way back, so no adapter can correct it.
- **`json` in ClickHouse.** PostgreSQL returns a parsed object; a ClickHouse `String` returns the
  original text. The field would change type in the host language when its group moved, which is the
  one thing a placement change must never do.

- **`timestamp` in ClickHouse, until 7 September 2026.** The other two are limits of a driver; this
  one was ours. `DateTime64(3)` round-trips a millisecond faithfully and PostgreSQL keeps six digits,
  so the type was *mapped* and the two engines still disagreed — which this rule does not catch,
  because it asks whether one engine round-trips a value and not whether two agree about it. The
  consequence surfaced as a copy that changed every row silently. Both render `DateTime64(6)` now.
  **The rule above has a companion, and this is it: where the product copies between two engines,
  a type has to round-trip *and* the two spellings have to hold the same thing.** The reason the
  first version said three is worth keeping: it was chosen against ClickHouse's plain `DateTime`,
  which is second-resolution, rather than against the engine standing beside it.

The host representation must preserve the same precision as the SQL type. TypeScript previously
read both six-digit timestamp types into millisecond-resolution `Date` values: a backfill lost
microseconds and verification still passed because both readers discarded them. Its adapters now
use an exact `Timestamp` value; [the API and cross-language live tests](timestamps.md) describe the
repair. Agreement between two reads is insufficient unless the reader preserves the stored value.

Both `bytes` and `json` are unmapped today, and that costs real capability — an event payload in a column store is a
natural thing to want. It costs less than a client discovering after a migration that a checksum no
longer matches, or that a field is now a string. The way out of either is a decision about what the
neutral type promises on the way *back*, made once and implemented in every adapter together.

**A library's tier is per engine, and "supported" means round-trips.** A library that maps a type by
storing something adjacent to it has not implemented that type.

## 4. The IR

```jsonc
{
  "contract": 1,
  "entities": [                     // sorted by name
    {
      "name": "Event",
      "fields": [                   // sorted by name
        {"name": "at", "nullable": false, "type": "timestamptz"}
      ],
      "key": [                      // order matters, so it is explicit
        {"field": "tenant", "position": 0},
        {"field": "id", "position": 1}
      ],
      "pii": [],                    // sorted; always present, possibly empty
      "residency": null             // string or null
    }
  ],
  "relations": [                    // sorted by (from, name, to)
    {"from": "Order", "name": "user", "to": "User"}
  ],
  "atomic": [["Order", "Payment"]], // each group sorted; the list of groups sorted
  "cost_ceiling": null              // or {"amount": "500.00", "currency": "EUR"}
}
```

Three rules worth restating because they are the ones an implementer gets wrong:

**Nothing depends on declaration order.** The order a client happened to write their entities in is
not part of their model, so it must not reach the hash.

**Sort where the IR is built, not where it is called from.** "Sorted by name" above means sorted by the
name that appears *in the IR*, and the sorting belongs to whatever constructs these bytes — not to the
caller who happens to hand it a sorted list. The distinction is invisible until a second caller shows
up. Ours was hashing (§2a): it rebuilds each entity with digests for names while keeping the original
sequence, so one library's field arrays came out ordered by the *real* names. Alphabetical order of
hidden names is a small amount of exactly what hashing hides, and no library that had never seen those
names could reproduce the bytes. One implementation sorted inside the constructor and one trusted its
callers; both passed their own suites for months, and the shared vector is what made them disagree out
loud.

**Composite key order is recorded, not implied.** `(tenant, id)` and `(id, tenant)` are different
keys and different models. Recording that as an explicit `position` rather than as array order means
a reader never has to know which arrays in this document are load-bearing.

`atomic` is merged and transitive before it is written. `atomic_with` is symmetric even when declared
on one side, and if A is atomic with B and B with C then all three commit together — there is nothing
else a single engine's transaction could deliver.

## 4a. The neutral declaration form

The IR above is what a library *produces*. This is the JSON it is produced **from**, and until this
section was written the format was defined only by example — by whatever the conformance vectors
happened to contain. That was a real gap rather than a tidiness one: `conformance/vectors/**/model.json`
is the only input every implementation shares, so a library that reads it differently computes a
different `model_version` from the same file and the vectors cannot see it, because a vector asserting
a refusal passes whatever model was built on the way to the refusal.

It is also not only a test format. The control plane stores a client's declared model in exactly this
shape and rebuilds it to issue every map, so a rule invented here reaches a client's physical schema.

```jsonc
{
  "entities": [
    {
      "name": "Order",                                   // required
      "fields": [                                        // required, non-empty
        {"name": "id", "type": "uuid"},                  // nullable defaults to false
        {"name": "note", "type": "string", "nullable": true}
      ],
      "key": ["tenant", "id"],                           // required, non-empty, order is the key's
      "pii": ["email"],                                  // optional; absent means none
      "residency": "EU"                                  // optional; absent means null
    }
  ],
  "relations": [{"name": "user", "from": "Order", "to": "User"}],   // optional
  "atomic": [["Order", "Payment"]],                                 // optional
  "cost_ceiling": {"amount": "500.00", "currency": "EUR"}           // optional; absent means null
}
```

**No key is ever invented.** Both of our libraries used to default an absent `key` to `["id"]`, which
is the one thing §3 forbids in the neighbouring case — "a host type with no mapping is an error, do
not guess" — and it had two costs. A third implementation reading the vectors could not know the rule
existed, so it produced a keyless model and a different `model_version` for the same document with
nothing failing. And a client who omits the key would be issued a map for a model with a primary key
they never declared, on a table our layout then creates with it. Python spelled the default `or` and
TypeScript spelled it `??`, which differ on exactly one input: `"key": []` invented a key in one
language and stayed keyless in the other. One declaration, two model versions, and the vectors were
silent because no vector declares an empty key.

Eight refusals, all `DeclarationError`, and all of them tightenings under §11:

1. a model declares at least one entity;
2. an entity declares at least one field — an entity that stores nothing cannot be placed;
3. entity names are unique within a model. Names reach the IR and the colocation graph, and a
   duplicate makes "which entity is this" unanswerable in a document whose whole job is to answer it;
4. field names are unique within an entity, or the layout has two columns of one name and the refusal
   arrives from the client's engine at `CREATE TABLE`;
5. `key` is present, non-empty, written as a **list of field names** rather than in the IR's form
   (`errors/036` — see the paragraph below), names fields of its own entity, and names each of
   them once. A key is
   what makes a row addressable, migratable and verifiable: §12's backfill compares rows by it, so an
   entity without one is a group that cannot be moved, and that would be discovered during the
   migration rather than when the model was declared;
6. `pii` names fields of its own entity. This one is not cosmetic — a `pii` entry that is not a field
   silently protects nothing, and §7 says the exclusion of personal data from a derived copy is meant
   to be *readable* in the library rather than taken on trust;
7. `relations` has at most one entry per (`from`, `name`), and every `from` and `to` is a declared
   entity;
8. no entity, field or relation name holds `%`, `{` or `}` - each entity's name, then its fields',
   entity by entity, then the relations'. They become table and column names - a field's as it is,
   an entity's in snake case, a relation's before a key field's - and §7a says why a physical name
   cannot hold them (`errors/147`, `148`, `149`). Refused with the model rather than when a map
   derived from it loads: the map would be refused there too, and a layout a library derives itself
   is never loaded as a map.

**And every value has the shape this section writes, or the document is refused.** The two libraries
coerced a value of another shape, or failed with their runtime's own error rather than this one, and
the third library - which has to give a value a type before it can read it - met each of those. One
value read two ways is one declaration with two model versions, so each is a refusal now, with the
message fragment every library gives (`errors/121` and `084`-`088`):

- `nullable` is `true` or `false`. Python read it as truthy and TypeScript as `=== true`, so `1` made
  a field optional in one library and required in the other;
- `residency` is a string or null;
- `relations` is a list, and each relation an object of three strings, `name`, `from` and `to`. A
  missing `to` was a `KeyError` in one library and a lookup of `undefined` in the other;
- `atomic` is a list of groups, each a list of **two or more distinct** entity names, and **no
  entity is in two groups**. Section 4 merges atomicity transitively; a document whose groups overlap
  is refused rather than merged, because the loaders copied groups into the IR as written - another
  `model_version` than the same atomicity declared as one group, which is what a library's own
  `neutral_declaration` writes;
- `cost_ceiling` is exactly `{"amount", "currency"}`, both strings - for the decorator path as well,
  which checked only that the two keys were there.

A field and a relation on one entity **may** share a name, and the rule that would have refused it
was written and then deleted: §2a says the digest collision between them is intended, and
`hashing/003-reserved-object-keys` declares exactly that shape. It is legal because a relation does
not reach a layout under its own name — it reaches it as `<relation>_<target key field>` — so there
is no column for it to collide with. The TypeScript library used to refuse it in `buildModel`, so the
model that vector pins could not be declared through that library's own front door; the check is
gone.

**The IR is not this document, and the difference is one key.** They are close enough to be
confused: an IR entity has `name`, `fields`, `pii` and `residency` in the same places, and differs
where a key is written — `[{"field": "id", "position": 0}]` there, because array order is not
load-bearing anywhere else in the IR, and `["id"]` here, because that is what a person writes. Three
of our own control-plane tests handed the IR over as a declaration and nothing noticed for weeks,
because nothing read the stored document back. A library that offers a way *out* of its own model
type — ours are `neutral_declaration()` and `neutralDeclaration()` — spares a client writing their
model twice, and the confusion is worth a named refusal rather than whatever a dictionary lookup
raises: `errors/036`.

These are enforced where the IR is assembled rather than at each front door. Both libraries had some
of them on the decorator path and not on the loader path, so the vectors ran a weaker validator than
any application does — which is the suite's own failure mode written down in §10: a vector that
passes without reaching the code it describes takes the place of one that would have.

## 5. Colocation groups

A group is a connected component of the graph whose vertices are entities and whose edges are:

- every relation, in either direction
- every declared atomicity

The group's name is its alphabetically first member. Groups are returned sorted by name.

Group identity is only meaningful within one model version. Changing membership changes the model,
which changes its version.

## 6. Operation shapes

```jsonc
{
  "group": "Event",
  "kind": "point_read",
  "entity": "Event",
  "fields": ["id"],       // sorted
  "target": null          // the other entity, for relation_walk; null otherwise
}
```

`kind` is one of `point_read`, `range_read`, `aggregate`, `full_scan`, `relation_walk`, `write`,
`bulk_write`, `search`.

Enumeration, per entity: one `point_read` on the key, one `write`, one `bulk_write`, one `full_scan`,
one `aggregate`, and one `range_read` per field whose type is ordered — `int32`, `int64`, `float32`,
`float64`, `decimal(...)`, `date`, `timestamp`, `timestamptz`. One `search`, with no fields, when the
entity has a field of type `string`: which fields a call looked in is the window's to report (§6a,
`searched_on`), as a filter is. Per relation: one `relation_walk` from the source entity, with the
relation name in `fields` and the target in `target`.

Ranges over `string` and `uuid` are not enumerated. They are legal in every engine and almost never
what anybody means.

Shapes are returned sorted by `(group, entity, kind, fields, target)` — by that tuple rather than by
identifier, so that a human reading a placement map sees related shapes together instead of scattered
by hash.

**A shape never contains a value.** It is assembled from the structure of an operation and never sees
the arguments, which is what makes telemetry safe by construction rather than by redaction.

## 6a. The telemetry window document

This is what a Tier 1 library hands over: one document describing one window of traffic, aggregated
**in the client's process**. Nothing here is sent by a library — `docs/observability.md` says so and
a test measures it — so this section describes a document a client produces and gives us, in the
same sense §4a describes the one they declare.

It is written down for the same reason §4a was. Until this section existed the format was defined
only by example, by whatever `conformance/vectors/telemetry/` happened to contain, and that is a
real gap rather than a tidiness one: the control plane parses this document to score a placement, so
two libraries disagreeing about a field name or a denominator hand the planner different features
for identical traffic and nothing raises. A third implementation reconstructed all of it from four
vectors, which worked, and found two rules that were undetermined while doing it.

**It is the one document not bound by §1.** §1 rejects floating point outright because a float's
textual form differs between languages, and this document is almost entirely floats. It is not
signed, not hashed and never compared for equality, so that rule does not bind it. What makes it
comparable is narrower: **every number in it is either a ratio of two integers or a bucket edge
divided by a million**, and IEEE 754 requires division to be correctly rounded, so two languages
compute the same double even where they would print it differently.

**It carries no clock**, which is what makes it deterministic. Two of its features would need a
duration and both are declared unmeasurable instead.

```jsonc
{
  "model_version": "1ff3e78b85e2ec40",   // the model this traffic was measured against
  "complete": true,                       // false if a window was evicted; see dropped_windows
  "dropped_windows": 0,                   // windows a full buffer discarded, oldest first
  "groups": {                             // only groups that saw traffic
    "Event": {
      "calls": 15,
      "read_write_ratio": 2.75,
      "shape_mix": {"point_read": 0.4, "write": 0.2},
      "latency_p50_ms": 0.004,
      "latency_p99_ms": 2.048,
      "result_cardinality_p50": 3.0,
      "result_cardinality_p99": 4100.0,
      "pk_access_share": 0.4,
      "has_time_dimension": true,
      "distinct_shapes": 7,
      "error_share": 0.06666666666666667,
      "missing": ["total_bytes"],          // sorted; see below
      "complete": true,
      "shapes": [                          // what each operation shape measured; see below
        {"id": "834b905754a4f5db", "entity": "Event", "kind": "point_read", "fields": ["id"],
         "calls": 6, "errors": 1, "rows": 5, "latency_p50_ms": 0.002, "latency_p99_ms": 0.064}
      ],
      "copies": [                          // optional, absent when the group has no derived copy
        {"group": "Event", "materialization": "Event@ch", "writes": 3, "failures": 1,
         "lag_p50_ms": 0.008, "lag_p99_ms": 1.024, "complete": false}
      ]
    }
  }
}
```

**A group with no traffic is not in the document at all** — a document lists what was observed. A
caller reporting on every group asks for its features directly and gets the measurements whose
answer is zero (`calls`, `shape_mix`, `distinct_shapes`) with everything else in `missing`, and
`no_traffic` named there as the reason. `telemetry/004`.

| Field | How it is derived |
|---|---|
| `calls` | operations recorded for the group, failures included |
| `read_write_ratio` | reads ÷ writes. **Omitted** when there are no writes, because the alternative is a division; `shape_mix` still carries the fact |
| `shape_mix` | per §6 `kind`, that kind's calls ÷ `calls`. Only kinds with traffic appear |
| `latency_p50_ms`, `latency_p99_ms` | the **upper edge** of the bucket the percentile falls in, in milliseconds |
| `result_cardinality_p50`, `result_cardinality_p99` | percentiles over the **mean rows per call of each read shape** — one sample per shape, not per call. Omitted when no read shape has a successful call |
| `pk_access_share` | `point_read` calls ÷ `calls` |
| `has_time_dimension` | whether any entity of the group declares a field of type `date`, `timestamp` or `timestamptz`. By **type**, never by name: a `created_at` of type `string` is not one |
| `distinct_shapes` | distinct shape identifiers seen, failures included |
| `error_share` | failed calls ÷ `calls` |
| `time_filtered_share` | calls whose filter bounded a field of a time **type** by a range or compared one by equality (from the same names `filtered_on` reports) ÷ `calls`. A measured 0 for a group with no field of a time type. **Unknown** when a read that takes a `where` did not report its filters in an entity with a time field - except a `range_read`, whose shape names the field it bounded (`telemetry/015`, `016`) |
| `total_bytes` | the latest storage sample the group took **in this window**: everything its tables occupy on the source materialisation, indexes included |
| `index_to_table_ratio` | that sample's secondary index bytes (indexes other than the one enforcing the key) ÷ its remaining bytes. Unknown when the remainder is 0 |
| `daily_growth_bytes` | from the oldest storage sample kept (the recorder keeps a group's samples for a day, across windows) to the window's latest, when they are at least an hour apart: the change × one day ÷ the span, in integers, **truncated toward zero**; may be negative |
| `write_burstiness` | `M × S ÷ W`: the rows of the busiest whole second of the window written by successful writes, the window's whole seconds - at least 1, and at least one past the last second written in - and every such row. Unknown when no row was written |
| `missing` | sorted names of every field above whose value is unknown, plus `no_traffic` when there was none |
| `complete` | whether this group's own measurement is whole |

**`missing` is derived from the values, never written by hand.** It exists so a reader never has to
infer absence from a null, and the planner treats unknown and zero as opposite evidence. A hand-written
list was wrong by one the day a sixth field was added, which is why it is derived.

**The sizes come from the engine's catalogue, read on the client's side.** `Session.measure_storage()`
reads each group's source materialisation - one catalogue statement per engine: PostgreSQL's
`pg_total_relation_size` and its non-primary indexes, ClickHouse's active `system.parts`,
Elasticsearch's `_stats` of each index's primary shards with no secondary index beside the store -
and records a sample per group; `Recorder.record_storage()` takes one directly. A sample belongs to the window in
which it was recorded, by the recorder's own state rather than by comparing clock readings. A size is
a number about the customer's storage, never a row. The two features that need time use the
recorder's clock: growth is projected to a day only from samples at least an hour apart, because a
day projected from seconds is a number with no basis, and burstiness counts the rows of each whole
second of the window. Each is an integer or a ratio of two integers, like everything else here, so
`telemetry/011`-`014` pin them in both languages with a clock the case injects.

### Shapes

`shapes` says what each operation shape of the group measured, and it is the one place in this
document that names **fields**: the group's features report that 62% of its calls were range reads,
and only these entries say which field they ranged over - the fact a key order or a partition is
chosen from. Still no values: a shape is the structure of a call (§6), and the fields are the
model's own field names, digests when the client hashes them.

| Field | How it is derived |
|---|---|
| `id` | the §6 shape identifier the operation was recorded under |
| `entity`, `kind`, `fields` | **from the model's own enumeration** of that identifier, never from what the recorder was told |
| `target` | the relation's target entity, on a `relation_walk` only; absent on every other kind rather than null |
| `calls` | operations recorded for the shape, failures included |
| `errors` | failed calls |
| `rows` | the total the calls returned or wrote, as the recorder was given it: a bulk write counts its rows, a failed call counts none |
| `latency_p50_ms`, `latency_p99_ms` | the shape's own histogram, by the rules below |
| `examined` | on a `search` only: the rows its calls checked, which are the candidates their engine supplied. Next to `rows` it is what the searches cost where they ran: an engine with a text index supplies rows that hold the tokens, one without supplies rows in key order (§7l) |
| `searched_on` | on a `search` only: one entry per combination of `fields` the calls looked in (sorted), with its `calls`, in code point order; the entries' calls add up to the shape's. Never the text |
| `filtered_on` | for a read that takes a `where` - `range_read`, `full_scan`, `aggregate` - what its calls filtered on: one entry per combination of `equal` (the fields compared by equality, sorted) and `range` (the field a range bounded, **absent** when none), with its `calls`, in code point order of `equal` then `range`; the entries' calls add up to the shape's. Absent on a shape whose operations take no filter |

`filtered_on` exists because one shape can want two layouts. A range read over `at` is the same
shape whether or not the query also fixed `station` by equality - `(station, at)` serves the one and
`(at, station)` the other - and an aggregate over a time range is the same shape as one over the
whole table. An entry with an empty `equal` and no `range` is calls that filtered on nothing,
which is a statement; an absent `filtered_on` means the operation cannot filter. Names only,
never values. `telemetry/010`.

Entries appear only for shapes with traffic, in the model's enumeration order - by entity, kind,
fields and target, in code point order - and the section is absent rather than empty. **An
identifier the model does not enumerate is refused**, not described: a window serialised against
the model it measured cannot contain one, because the model version is a digest over the model, so
the refusal only answers a recorder driven directly, which would otherwise describe a field nobody
declared. `telemetry/009` pins a group with two ranged fields, a relation walk and a bulk write.

A reader that predates this section ignores it, because the control plane discards unknown fields
of a group, and a reader of this section treats its absence as "not reported", never as "no
traffic by field". Neither direction changes the meaning of the rest of the document.

### The histogram

Twenty-five buckets, the first one every duration below a microsecond and the last one clamped:

```
bucket(ns) = 0                                  if ns / 1000 == 0
             min(24, 1 + floor(log2(ns / 1000)))  otherwise      // integer division
edge(i)    = 1000 * 2^i nanoseconds                              // reported in milliseconds
```

The index is arithmetic and not a logarithm, and the reason is not that a logarithm is wrong here:
`telemetry/002` pins the three rows around every power of two and a `log2` passes all of them,
because the libms available are exact at a power of two. A property no output can distinguish is not
one a vector can hold, so both reference libraries check it over their own source instead and say
so. What the integer form has is no libm in it at all.

### One rank rule for the whole document

A percentile is **nearest-rank**: the smallest sample that at least `fraction` of the data is not
above — index `ceil(fraction × n) − 1` of the ordered sample, and for the histogram the first
bucket whose cumulative count reaches `fraction × n`.

That sentence is here because the two percentiles in this document used to disagree. The histogram
took the ceiling and the cardinality took the floor, and the two coincide on every sample set with
an odd count — which every case in `telemetry/` had — so one document carried two conventions and
nothing could see it. They differ exactly when `fraction × n` is an integer: two samples at p50.
`telemetry/007`.

**A failed call counts in the histogram and not in the cardinality**, and the two answers have
different reasons rather than one convention. A failure took time, so dropping it would flatter a
window precisely when an engine is in trouble. It returned no rows because it failed rather than
because the data is sparse, so averaging that zero in understates what a read of that shape
returns — and `error_share` already carries the failure rate, so smearing it into a second feature
puts one fact in two places. `telemetry/008`.

### Copies

A `copies` entry is what a derived copy's write cost and health look like from the client's process,
and there is exactly one thing to know about it: **a fan-out is not a shape.** It is not an
operation the application asked for, so recording it as a write would move `read_write_ratio` and
`shape_mix` — the features a placement is scored on — *because a copy exists*, and the same
application would look twice as write-heavy under a map with a copy. `writes` counts every attempt,
`failures` the ones that did not land, `complete` is `failures == 0`, and the lag percentiles come
out of the same histogram as everything else. Entries are sorted by materialisation.

`complete` on a copy is what a lag figure hides: **a copy missing a thousand rows can have an
excellent p99.** Both are reported for that reason.

### Refusing a model it did not measure

Serialising a window needs exactly one fact from a model — whether a group carries a time
dimension — and reading it from a different model would attach that fact to the wrong groups and
claim `has_time_dimension: false` for a group that has one. False is a claim. So a window refuses to
be serialised against a model whose version is not the one it recorded, rather than defaulting: this
document is what a placement decision is adjudicated against years later. The error class is not
part of the contract, because this is a caller's mistake rather than a document a library was
handed; the message is. `telemetry/006`.

## 7. The placement map

```jsonc
{
  "contract": 2,
  "model_version": "54a50916f4326096",
  "map_version": 1,
  "groups": {
    "Event": {
      "source": {
        "id": "Event@pg",
        "engine": "pg-main",
        "layout": {"auto": true}
      },
      "derived": [
        {
          "id": "Event@ch",
          "engine": "ch-1",
          "layout": {"tables": {"Event": "event"}, "columns": {}},
          "lag_budget_ms": 30000
        }
      ],
      "also_write": ["Event@ch"]   // optional; absent for every map that is not mid-migration
    }
  },
  "routing": {"<shape id>": "<materialisation id>"},
  "signature": {"alg": "ed25519", "key_id": "k1", "value": "<base64>"}   // or "alg": "es256"
}
```

**`contract` here is the map's own version, and it is not the IR's.** The IR carries a `contract`
too and it is still `1`: nothing about the IR changed when the map gained `also_write`. One counter
for two artefacts means every artefact's version moves when any one of them changes - and because
`contract` is *inside* the IR and `model_version` is a digest of the IR, bumping one number for a
key in a different document would give every client a new model version, invalidate every issued map
and re-bless every model vector. The evidence that the split is right is `model/001-single-entity`,
the hand-written vector whose digest CI pins: adding `also_write` does not move it.

A library reads **`MAP_CONTRACT_FLOOR` through `MAP_CONTRACT`**, which today is 1 through 6.
Backwards compatible, forwards strict, and the asymmetry is knowledge rather than kindness: every
contract-1 document is a valid contract-2 one with a key absent, which reads as "no dual write" -
a complete meaning. What came *after* a library cannot be known, so a higher number is refused
rather than interpreted. Strict equality, which is what contract 1 required, coupled a library
upgrade to a control-plane action - and in the no-account mode there is nobody to issue a new map,
so it would have broken the promise that hand-writing one is enough.

**The two directions are two refusals and they name different numbers**, which is worth saying
because a library that merges them into one message about the range fails `errors/006`. Too new
names the **ceiling**: the document is from after this library and the ceiling is the fact that
matters. Too old names the **floor**: the oldest it still reads. A single message naming
`1 through 2` names both and tells the reader neither of the two things they came for, and a third
implementation wrote exactly that.

Rules a library must enforce, all of them refusals rather than warnings, because this document decides
where data is written:

- `contract` is in the range the library reads, `MAP_CONTRACT_FLOOR` through `MAP_CONTRACT`, and
  refused outside it in either direction (above). This bullet said "equal, not at least" until
  6 October 2026, two contracts after the range replaced equality.
- `model_version` must equal the version of the declared model. A mismatch is refused, never
  reconciled.
- `map_version` must be present and a positive integer. Both libraries used to read it as
  `int(document.get("map_version", 0))`, so a document without one loaded as version **0** — and this
  is the number the forward-only rule below compares against a watermark in the client's own engine.
  A map that forgot to say which version it is cannot be the one that decides whether an older map is
  being replayed.
- Exactly one `source` per group. It must **not** carry `lag_budget_ms`: the source is where writes
  land, so it is not behind anything.
- Every `derived` materialisation **must** carry `lag_budget_ms`. Without it nobody can tell a healthy
  copy from one that is hours behind.
- Materialisation ids are unique within a group.
- **Every value has the shape this section writes** (`errors/089`-`097`), found when a third library
  had to give each one a type before it could read it. The two before it coerced or failed with their
  runtime's own error, and `str(True)` is `"True"` in Python where `String(true)` is `"true"` in
  JavaScript, so a materialisation id written as `true` named two different copies:
  - a group's `source` and each `derived` entry is an object, and `derived` is a list or absent;
  - a materialisation's `id` and `engine` are strings;
  - `lag_budget_ms` is an integer of milliseconds, zero or more;
  - a layout's `tables` map an entity to a non-empty table name, and its `columns`, when present and
    not null, map an entity to an object of column name to non-empty type name.
- `groups` is a non-empty object (`errors/108`): a map that places nothing is refused, with a model
  or without one.
- Every group in the model must be placed.
- With a model, every owner in `tables` and `columns` must name a declared entity,
  including on copies (`errors/152`, `errors/153`). The check uses the entire model
  because early contracts allowed a layout to include other groups' tables.
  Explicit maps loaded without a model are checked when the session binds one.
- **No group may be placed that the model does not have.** The converse of the rule above, and it
  needs saying separately: checking one direction reads as checking both. Python fell through to a
  lookup on the model's groups and raised a bare `KeyError`; TypeScript accepted the map in silence.
  One missing rule, two languages, two different wrong answers.
- `layout` is either explicit or `{"auto": true}`, never both.
- **`{"auto": true}` derives a PostgreSQL layout, in every implementation.** A layout carries no
  dialect and a materialisation names its engine by *name* rather than by dialect — deliberately,
  since reasoning about an engine from its name is what these libraries refuse everywhere — so there
  is nothing in the document from which the right dialect could be derived. A hand-written map for
  another engine needs an explicit layout. Both non-PostgreSQL engines refuse a PostgreSQL-derived
  layout rather than applying it, so this fails closed; the message names a symptom, not the cause.
  Making `auto` dialect-aware means a new key in a signed document, which by §11 is a loosening and
  therefore a contract bump in every language at once.
- **An engine may impose its own schema rather than accepting one.** The orderbook engine stores L2
  depth in a shape fixed in its own source, so there is no DDL to send it and the relationship
  inverts: a group either *is* that shape or it cannot be placed there. Nothing in this document
  changes for such an engine — a layout for it is an ordinary explicit layout, with the engine's own
  table name and the engine's own column names — and that is the point. An implementation that only
  reads maps needs no knowledge of it. One that applies them needs to know that rendering the DDL
  for such a layout yields **no statements**, and that "no statements" there means "nothing to run"
  rather than "no tables in this layout". The Python library separates the two with
  `schema_is_fixed(dialect)`; an implementation may spell it differently, since it never reaches a
  byte of the format.
- `routing` is optional. A shape with no entry routes to the source. Absent, null, `false`, `0` and
  an empty list or object all say "no routing", as they always did; anything else must be an object
  (`errors/109`).
- **A copy may not be the source under another name.** A derived materialisation in the source's
  engine may not reuse any of the source's tables: its lag would always read zero, and a read routed
  to it would silently be a read of the source (`errors/101`). Checked whenever the tables are known
  - after `{"auto": true}` layouts are derived, with a model, and on explicit layouts without one -
  where Python had checked it only with a model and TypeScript before the copies' fan-out.
- **From contract 4, a copy's table is named by nothing else in the map.** A table one engine holds
  for a derived copy may not be named by another materialisation too - a source or a copy, of any
  group - nor for another entity of the same copy (`errors/151`). Names are compared as the map
  spells them. The PostgreSQL byte limit is enforced once the dialect is known (§7a).
  The operator also checks native identities (§7r). Named twice, the application's
  writes, a backfill, a cutover's refill and an erasure meant for the one land in the other, and the
  copy's mark (§7r) cannot tell them apart, since both are this project's. Two sources naming one
  table are left as they were: a source is taken as the map names it, and the maps of contracts 1
  and 2 list every entity's table in every group. Found by an independent review, where a forged map
  named one group's source as another group's copy and that group's backfill and erasure rewrote
  and deleted the first group's rows.
- **A derived materialisation is meant to carry an explicit layout.** `auto` derives the *normalised*
  layout, which is the source's shape - so a derived copy asking for it is a second copy of the source
  in another engine, paying for storage and lag to answer questions the source already answers. The
  libraries accept it nonetheless - in the source's own engine it is refused as the source under
  another name, above - and the control plane never writes `auto` at all. Until 6 October 2026 this
  bullet said "never", as a rule a library enforces, and no library did. What a derived
  materialisation is *for* is a different physical shape, and the
  Python library derives one with `denormalized_layout()`: one wide table at the root entity's grain,
  with intra-group relations flattened in under `<relation>_<field>` - the same convention the foreign
  key uses, so a client reading their own analytical table knows where a column came from.
- **A field declared as personal data is excluded from that wide table unless explicitly allowed for
  that field.** Requirement 5.5, and the rule lives in the derivation rather than in whatever builds
  the map: an analytical materialisation is a second copy in a different engine with different access
  controls, so "your personal data is not copied there" is worth being able to *read* in the library
  rather than take on trust. It fails closed - an empty allowance excludes every declared field, on
  the root as well as on the inlined side - and reports what it left out, because an analyst finding
  no `email` column has to be able to tell a decision from missing data. An implementation may spell
  the allowance differently; nothing about it reaches a byte of this format, since the map carries
  only the resulting layout.
- **Every `routing` value must name a materialisation of the shape's own group**, and every key must
  be a shape this model produces. Checked when the map is loaded, not when the shape is first
  routed — see §8.
- **A write shape is never routed at a copy** (`errors/100`). Section 8 sends `write` and
  `bulk_write` to the source before the table is consulted, so an entry sending one elsewhere can only
  be a planner that believes something untrue. The control plane refuses to issue such an entry; a
  library refuses to load one, when it has the model that says which shapes are writes. An entry
  naming the source says nothing new and is accepted.

### Signing

The signature is Ed25519 (`"alg": "ed25519"`) or ECDSA over P-256 with SHA-256 (`"alg": "es256"`)
over `canonical_bytes(map without the "signature" key)`. Its value is 64 bytes in both, base64: an
Ed25519 signature, or r and s of 32 bytes each, big-endian (IEEE P1363, as JWS and a KMS give it),
with both in [1, n) and s in the lower half of the order, s ≤ n/2, so that a map has one signature
as it has in Ed25519. A public key is 32 bytes of Ed25519 or a P-256 point uncompressed (SEC1, 65
bytes, `04 ‖ X ‖ Y`); the algorithm of a key is its form. A map's `alg` decides which of the keys
supplied are tried, and nothing else: a key of one algorithm never verifies a signature of the
other, and a map signed with an algorithm none of the keys supplied has is refused, as a signature
with no key to check it is. Any other `alg` is refused by name (`only ed25519 and es256 signatures
are understood`). The same holds for the signature of a packet's envelope (§7b onward).

Three cases, and the middle one is the one to get right:

| Map | Key available | Result |
|---|---|---|
| unsigned | — | **accepted**: this is the no-account mode |
| signed | yes | verify; refuse on failure |
| signed | no | **refused** |

An unsigned map is valid. Hand-write one, point a library at it, and everything works with no key, no
account and no network — that is a supported mode, not a loophole, and it is the honest answer to a
client asking what happens if they stop paying us. What is refused is a map that *claims* to come from
us, by carrying a signature, when there is no key to check the claim against. An unverifiable claim is
worse than no claim.

Publishing the library does not weaken any of this. The public key is in the library, the private key
is in the control plane, and a signature was never a secret.

#### `key_id`, and why a library takes a *set* of public keys

A library accepts **either one public key or several under names of the caller's choosing**. The
several-keys form is what makes rotating the signing key possible without breaking anybody: while
both are configured, maps signed with either verify, so the two sides do not have to change in the
same second. Our signing key is never overwritten — doing that silently would invalidate every map
in the field and the libraries would rightly refuse to start — and the client's side is a
configuration change in their own deployment.

A library reports back **which** of the caller's keys verified the map. That is not decoration:
adding a key is safe and reversible, removing one is not, and a client cannot know when the old key
is safe to drop without seeing which key the maps they are actually receiving were signed with.

`key_id` in the signature block **orders the attempts and decides nothing**. Every configured key is
tried. The reason is in the definition above: the signature covers
`canonical_bytes(map without the "signature" key)`, so the whole signature block — `key_id`
included — is *outside* what is signed, and anybody can edit it. A library that treated it as
authoritative would refuse a perfectly good map on the strength of an attacker's annotation.
Authenticating it would mean changing what the payload is, which recomputes every signature ever
issued and is a bump in every language at once, for no gain: as an ordering, being wrong about
`key_id` costs one failed verification and reaches the same answer.

Two refusals belong to the caller's configuration rather than to the document, and are raised before
verification is attempted:

| Configuration | Result |
|---|---|
| a public key that is neither 32 bytes nor 65 | **refused**, naming the key and its length |
| 65 bytes that are not an uncompressed point on P-256 | **refused**, naming the key |
| an empty set of keys | **refused**: this is not the no-account mode, it is a configuration that can verify nothing |

Both exist because of what the alternative looks like. A key pasted a byte short would otherwise
present as "this map does not verify" — identical to a map from the wrong source, and with a
completely different fix.

**What this does not give you is expiry.** A library is never told when a map was issued (section
7 has no date in it anywhere) and has no clock to compare one against, so it cannot stop trusting a
key on its own: **an old key verifies for as long as the client keeps it.** Revocation is therefore
the client removing a key from their configuration, and a rotation forced by a compromised key is
that same act done urgently rather than an overlap — the two are different runbooks and the
difference is the order of the steps. This is the same absence that makes "you stop paying and
nothing breaks" true, and it is not a gap to be closed later.

None of this is a change to the document. The bytes a producer writes are the same; the
`signature` block is unchanged, `key_id` was already in it, and a library that ignores `key_id`
entirely still reads every map correctly. Section 11's rule is about what a *document* may say — so
this is neither a tightening nor a loosening, and the contract version does not move.

### Forward only: a signed map is never accepted below one already applied

A signature says a document is authentic. It says nothing about whether it is current, and it cannot:
a signed map for version 3 verifies correctly forever. So replacing a client's map file with an older
signed one loads cleanly, routes writes to the previous placement, and **nothing protests**. Today
that costs a stale schema. Once migration state travels in the map, it costs writes - a library
reverted from dual-write to single-write mid-migration drops exactly the rows the migration exists
not to drop.

Refusing it needs the one thing this library otherwise does not have: **memory**. It lives in the
client's own engines, in a reserved table:

| Name | `sde_map_state` |
|---|---|
| Columns | `map_version` (int64), `model_version` (string), `seen_at` (timestamp, engine default) |
| Writes | **append-only**; the watermark is `max(map_version)` |
| Created | on first read, by the adapter, if it is missing |

`sde_map_state` is **reserved**: a layout naming it is refused when the map is loaded, in every
language. That refusal is a parsing rule, so it belongs here rather than in an adapter - a rule that
holds in one runtime and not the other is one map with two meanings, which is what this document
exists to prevent. Vector: `errors/019-layout-names-the-reserved-bookkeeping-table`.

There is now a second reserved name, and the pair is why the refusal is written over a table of them
rather than over one string:

| Name | `sde_backfill_state` |
|---|---|
| Columns | `materialization` (string), `entity` (string), `rows_copied` (int64), `at` (timestamp, engine default) |
| Writes | **append-only**; the marker is `max(rows_copied)` per (`materialization`, `entity`) |
| Created | on first read, by the adapter, if it is missing |
| Scope | one row count per fan-out target per entity - see the migration section below |

Vector: `errors/025-layout-names-the-reserved-backfill-table`. A reserved name a client's model can
collide with is a collision that fails silently in the direction that matters: their rows read as
progress, our progress written into their table. Both reservations are tightenings and neither is a
version bump.

Four rules, and the first two are what make the mechanism safe rather than merely present:

- **append-only, watermark is `max()`.** No update, no key to enforce, no row to contend over - and
  therefore identical semantics in an engine with a primary key and in one without, which is the
  engine this design was shaped by. A stale row can never lower the bar;
- **every participating engine is written, and the watermark is the maximum over all of them.**
  Losing an engine cannot lose the protection and a lagging one cannot weaken it;
- **an engine that cannot keep the bookkeeping does not take part, and that is reported.** An engine
  whose schema is fixed in its own source has nowhere to put a table. A client whose only engine is
  one of those has no rollback protection and cannot have any; the honest maximum is to say so where
  it can be read, which is why the check's state is public rather than internal;
- **only signed maps are checked.** An unsigned map is the client's own document, and replacing it
  with another is the no-account mode working as documented. In that mode this mechanism does
  nothing at all: no table, no query, no cost.

Equal is accepted - restarting a process against the same map is the ordinary case - and only
strictly lower is refused. The escape for a legitimate rollback is to clear the bookkeeping, and the
refusal says so; it is deliberately not a parameter, because a parameter named `allow_rollback` is
set once during an incident and left set.

**Not part of the byte contract, and the distinction matters.** Nothing above changes an encoding or
a document, so there is no version bump: the reservation is a *tightening* of a refusal (section 11),
and the bookkeeping is behaviour in a runtime that has engine adapters. A runtime with none - the
TypeScript one today - implements the reservation and nothing else, which is the whole of what a
Tier 0 library can do here.

### The backfill marker: a row count, and never a key

The `also_write` key below says where a copy goes. What says how much of it has arrived is one
integer per (fan-out target, entity), and the choice of an integer over "the last key copied" is the
one decision in a migration a future language port must not get wrong.

A key marker resumes exactly and needs a **codec**: every type a key can be has to survive a round
trip through whatever column the marker table has, in every language that grows an adapter. The
failure mode of a lossy round trip is a resume point *past* rows that were never copied, which is
silent data loss - and it would be data loss that one language has and another does not, which is
precisely the divergence this document exists to prevent. A row count has no codec and cannot fail
that way: resuming means asking the source for the key of row *N*, and if rows have been inserted
below that point since, row *N* is now earlier than it was, so the backfill redoes work. Every error
in that derivation points at recopying.

Recopying is free because two further rules hold each other up:

- **the chunk is written before the marker moves.** A crash between them costs a recopy; the other
  order costs the chunk, permanently;
- **the copy is idempotent, using the target's own key semantics.** `ON CONFLICT DO NOTHING` where
  there is a primary key, a `ReplacingMergeTree` collapsing under `FINAL` where there is not. An
  engine that can offer neither cannot be a fan-out target, and that is a named refusal rather than
  a silent skip.

Two consequences a port should not have to rediscover. The marker is **never a key value**, so it
never appears in a log line either - a log is the last place a client's own data should turn up. And
a source with fewer rows than the marker claims were copied **refuses**: rows left the source outside
the library, so the marker describes a table that no longer exists.

**A limitation, stated rather than left to be found.** The watermark is per engine, and this format
has no field naming which stream of maps a document belongs to. An engine shared by two independent
map streams would therefore have the higher one refusing the lower. The fix is a separate database
per stream, which a shared engine wants anyway; inventing a stream identifier would mean a new key in
a signed document, which is a loosening and so a bump in every language at once.

### `also_write`: where a write goes, additionally

Optional, a non-empty list of materialisation ids within the group, absent when there is no fan-out.
This is how a **migration** reaches a library, and the reason no phase name appears anywhere in a
map.

A library does not need to know what `DUAL_WRITE` means. It needs to know where writes go and where
reads go, and both of those were already things a map says - so a migration is a map with one more
key, and the library starts writing to two engines because it was handed a new document rather than
because something called it. Putting the phase in the map as well would be a second representation
of a fact the fan-out and the routing table already carry, and a signed document with two
representations of one fact is one that can contradict itself.

Four refusals, validated **when the map loads** rather than at the first write. A map is handed over
once and obeyed for months, so a defect in it belongs at arrival and not at the request that happens
to touch it - and during a migration that request is a write, whose failure mode is a row that goes
to one engine when the document says two.

| Shape | Refused because | Vector |
|---|---|---|
| names the source | the source is where writes already land; listing it either writes the row twice or reads as though the source were optional | `errors/020` |
| names an id that is not a derived copy of the group | a fan-out target that does not exist is a write with nowhere to go, and during a migration that is a row the copy never receives | `errors/021` |
| an empty list | absent means "writes go to the source alone"; empty would claim fan-out was considered and none chosen, which is a stronger thing to say | `errors/022` |
| names the same copy twice | a duplicated row, or a document nobody meant to write | `errors/023` |
| present in a map declaring contract 1 | a key from a later contract in an earlier document. Refused because of *who* makes this mistake: a producer that grew the key and forgot to raise the number | `errors/024` |

That last one is a **tightening**, so no bump, and it is worth its own line because it caught a real
producer: the control plane emitted the IR's contract number into the map, so its first dual-write
map declared 1 and carried the key. The library refused it, which is the only reason this paragraph
is not a bug report.

Two properties the format does **not** state and a runtime must: a write to an `also_write` copy is
**additional and never authoritative**, and its failure does not interrupt the caller. That is
behaviour rather than encoding, so it lives with the runtimes that have engine adapters; a Tier 0
runtime implements the parsing and the four refusals and nothing else. `routing/002-dual-write-fan-out`
pins the parse in both, and its cases assert the thing most likely to go wrong quietly: a **write
shape still resolves to the source**.

#### A fifth refusal, and it cannot be made at load

A Tier 2 runtime refuses one more shape, and where it refuses is forced by this format rather than
chosen: **a fan-out into a dialect that stores fewer sub-second digits than the source, or into one
this library holds no precision facts about.**

The second half of that sentence is the reachable one, and the history matters more than the rule.
Until 7 September 2026 PostgreSQL kept six sub-second digits for `timestamp` and `timestamptz` and
ClickHouse kept three, so a copy between them changed essentially every row — an ordinary "now"
carries microseconds — and changed them **silently**, because the insert succeeds and the value
comes back different. Measured on live servers: `09:30:15.123456` written once came back unchanged
from PostgreSQL and as `09:30:15.123` from ClickHouse, with no error on either side.

**Then the pair was removed rather than kept refused.** The three digits were a choice this project
made, and it had been made against a comparison with ClickHouse's plain `DateTime`, which is
second-resolution — true, and the wrong comparison, because the engine standing beside it in the
same product keeps six. Keeping the refusal instead would have meant that no group with a time
column could have a ClickHouse copy at all, which is the shape this product is sold on. Both
dialects render six now (§3.1, §7a), and **no pair of the three dialects shipped here truncates**.

What is left is a ratchet, and it will fire on the day somebody writes a fourth adapter: a neutral
type with no precision recorded for one of the two dialects refuses rather than being guessed at. A
type nobody classified is a type nobody checked.

The refusal cannot be made while reading the document. **A map names engines by name and carries no
dialect** — deliberately, because a name is the client's and reasoning from it is refused
everywhere here — so at load time the question has no answer. The earliest door that can answer it
is the one holding the adapters, which is where a session is built. So a Tier 2 runtime raises
`MigrationRefused` there, and `errors/` gains a third stage for it: `session`.

Three things about it are pinned, and the two positives are what make the refusal mean anything:

| Shape | Answer | Vector |
|---|---|---|
| a copy into a dialect with no precision facts recorded | refused, and **before any engine is touched** | `errors/038` |
| both engines of one dialect, a `timestamptz` column | opens, and the row reaches both | `migration/020` |
| PostgreSQL source, ClickHouse copy — the central shape | opens, since both keep six digits | `migration/021` |

`errors/038` carries an empty `calls.json` and that is the load-bearing half. A map that can never
work must not create a table or issue a query on the way to being rejected; a runtime that gathered
the watermarks first and refused afterwards would give the same answer with the price already paid,
which is the defect `migration/001` was written for in the other direction.

**The table is not what protects an existing table, and this is worth knowing before writing an
adapter.** The rule above reads what a *dialect* keeps. What a client's table actually holds is a
different fact, and it is checked where it can be read: since the same day, both adapters compare
the column types the server reports against the ones the layout declares, after applying the schema
(§7a). That is what makes a change to a rendered type safe — a table left at three digits by an
older map is refused by name rather than written into.


## 7a. The DDL a layout renders

A Tier 2 library turns a layout into statements. They are **bytes a server receives**, so two
libraries have to produce the same ones: a client running two languages against one model would
otherwise end up with two physical schemas, which is the failure §4a's `model_version` exists to
prevent one level up. `schema/` compares them exactly.

Written down here for the reason §6a is: until this section existed the statements were defined by
whatever the vectors happened to contain, and a third implementation reconstructed them from ten
cases. That worked, and it also found that the escaping rule was not pinned by any of them.

**The layout is the authority on type spelling and this renderer never translates one.** A
layout's `columns` already carry dialect types — the planner put them there — so rendering supplies
syntax and nothing else. `schema/002` is the case that says so out loud: it renders a ClickHouse
layout with the `postgres` dialect and expects `DateTime64(6, 'UTC')` to come out unchanged. A
renderer that mapped neutral types to dialect types would pass every other case in the family and
fail that one, and it would be a second copy of the type mapping to keep in step with the planner's.

### What a layout may name and spell

A map is the control plane's, signed, and every library checks what it says before any of it reaches
an engine. Two parts of a layout reach statements in ways quoting does not cover, and an
independent review of the libraries, made as a compromised control plane would use them, showed
both on 20 November 2026.

**A physical name holds no `%`, `{` or `}`.** A table, a column and an index name are quoted, and
quoting makes a name safe for the server, not for what reads a statement before it. Three readers
did. The Python ClickHouse driver formats the whole text of a statement that has parameters with
`%`, so a table called `payment%(k0_0).0s` became `payment` - another table - in a deletion by key.
`{name:Type}` is a ClickHouse server-side parameter. And an Elasticsearch path is percent-decoded,
so an index called `%5fall` addressed `_all`. A map naming one is refused when it loads, `MapError`
with `a physical name cannot contain %, { or }`, at the table, the column, the index or an index's
column (`errors/144`, `145`, `146`, `150`); and since a model's names become physical ones, a model
naming one is refused when it is declared (§4a, the eighth refusal).

**A column type is read by one grammar before it is rendered.** The renderer neither quotes nor
translates a type (above), so a type is the one part of a statement a layout writes as it is. Every
library reads it first, with the same grammar, and refuses anything else with `EngineError` and
`is not a column type this library renders` (`schema/021`, `schema/022`, `schema/023`):

- at most 128 characters, all of them tokens, the first a word (the vectors hold 129; exactly 128,
  which no type of the two vocabularies reaches without spaces its server drops, is held by each
  library's own tests);
- a **word** is an ASCII letter followed by ASCII letters and digits, and is one of the vocabularies
  below: a PostgreSQL word compared in lowercase, as PostgreSQL reads it, and a ClickHouse word as
  it is spelled;
- a **number** is ASCII digits, and a **zone** is single quotes around ASCII letters, digits, `_`,
  `/`, `+` and `-`;
- `(` and `)` balance and nest at most four deep, a comma stands only inside them, and spaces stand
  anywhere.

| Vocabulary | Words |
|---|---|
| PostgreSQL | `bigint bool boolean bytea char character date decimal double float4 float8 int int2 int4 int8 integer interval json jsonb numeric precision real smallint text time timestamp timestamptz timetz uuid varchar varying with without zone` |
| ClickHouse | `Array Bool Date Date32 DateTime DateTime64 Decimal Decimal128 Decimal256 Decimal32 Decimal64 FixedString Float32 Float64 IPv4 IPv6 Int128 Int16 Int256 Int32 Int64 Int8 LowCardinality Nullable String UInt128 UInt16 UInt256 UInt32 UInt64 UInt8 UUID` |

The grammar knows no more of a statement's dialect than the renderer does (`schema/002`): it takes
every type either vocabulary spells, and nothing a column definition carries after its type -
`DEFAULT`, `MATERIALIZED`, `CODEC`, `TTL` or `COLLATE` are not words of it. Before this, a layout
naming `uuid, "x" int); DROP TABLE "victim"; --` rendered that statement whole, and PostgreSQL runs
several statements sent as one simple query; a ClickHouse type `String DEFAULT currentUser()` would
have run an expression on every insert. Every PostgreSQL and ClickHouse type a library derives
from the neutral types (§3), and every one in the vectors, is within the grammar; a test of the
reference holds both, and holds the vocabularies of the three libraries and of this table equal.
Elasticsearch and the orderbook engine spell a layout's types their own way, and no statement
carries them as text: an index mapping is a JSON document, and the orderbook engine's schema is
fixed.

### Order

| What | Order |
|---|---|
| tables | code point order of the **entity** name, not the document's key order (`schema/012`) |
| columns | code point order of the column name (`schema/003`, `schema/009`) |
| the key | **the order the model declared**, never sorted — `(tenant, id)` and `(id, tenant)` are different keys (§4) — or, from map contract 5, the layout's `key_order` for that entity, which is a permutation of the declared key (§7i) |
| indexes | code point order of the index name; each index's columns in the order the layout gives |

**The index row was written before any renderer obeyed it.** Both reference renderers emitted
indexes in the document's order until 23 September 2026, and no vector carried two indexes, so the
rule and the code disagreed with nothing to notice. `schema/016` and `schema/017` list their
indexes out of order on purpose.

Reading either order off the document is the mistake to avoid, and it is not hypothetical: the
compatibility view below read its column order off the layout on the stated grounds that the
document was sorted, and it is not, because a foreign-key column is appended per relation. Every
entity with a relation had a view and a table listing the same columns two ways.

### Identifiers

**The two dialects escape differently and there is no escaper to share.** Both rules are measured
against the servers this repository tests against, by creating the table and reading the name back
out of the catalogue rather than by asking whether the statement was accepted:

| Dialect | Delimiter | Escape |
|---|---|---|
| `postgres` | `"` | the delimiter is **doubled**. A backslash, a backtick and an apostrophe are literal, and backslash-escaping the delimiter is a *syntax error* |
| `clickhouse` | `` ` `` | the delimiter **and the backslash** take a backslash escape. A double quote and an apostrophe are literal |

The ClickHouse backslash is the half that had been missing and the way it fails is worth knowing:
inside a backtick-quoted identifier that lexer reads a backslash as an escape introducer, so a field
called `a\nb` reaches the server as a column called `a`, a newline and `b` — a different name,
accepted in silence. A backslash before a letter the lexer does not know (`back\slash`) survives
untouched, which is exactly what makes the defect look absent. `schema/011` pins both dialects, and
nothing in the family carried a delimiter at all before it: the escaping could be deleted outright
and every schema vector stayed green.

### Text in PostgreSQL carries the reads' collation

**A `text` column renders as `"x" text COLLATE "C"`, and a text column of an index as
`("x" COLLATE "C")`, whatever the index's method.** The layout still says `text`. The collation is
syntax the renderer supplies, like the quotes, so no map, `model_version` or signature changes with
it. It is there for the reads. A scan, count or summary compares and orders text by code point
([logical reads](logical-reads.md)). PostgreSQL spells that `("x" COLLATE "C")`; ClickHouse gets it
by comparing bytes. And PostgreSQL uses an index for a predicate only when the predicate's
collation is the index's, compared by identity: a column of the default collation is not `"C"` to
the planner, even in a database whose `datcollate` is `C`.

Until 2 October 2026 every renderer wrote `"x" text`. So no index on a text column, primary keys
included, served a single read of either library, and no test had ever looked at a read's plan.
A general test found it: an agent decided a B-tree, the operator built it under traffic, and the
scans it was decided for took 131 ms before it and 131 ms after it. Measured on PostgreSQL 15.19 with
200 000 rows:

| Scan | Default collation | With `COLLATE "C"` |
|---|---|---|
| one station of a `(station, at)` key | whole table, 27 ms over 1 471 buffers | the primary key, 0.103 ms over 54 |
| by a text column with a B-tree | whole table, 20.7 ms over 1 537 | the index, 0.18 ms over 10 |

`schema/003`, `010`, `011`, `012`, `014` and `017` carry the bytes, and `017` has a text column in
an index.

The index half is written separately from the table half on purpose. An index on a table an earlier
library created names the collation itself, so it serves the reads without the table moving. That
holds whether the index comes from `CREATE INDEX IF NOT EXISTS` at provisioning or from the
operator's [in-place build](in-place-index.md). The table's own primary key cannot be repaired
that way. What a runtime says about it is under the next heading.

### What the server holds afterwards

**A Tier 2 runtime verifies the columns it just applied, by name *and by type*.** `CREATE TABLE IF
NOT EXISTS` accepts a table of that name whatever shape it is in, so a leftover from an older map,
another application or a hand-run migration is kept in silence — and the first write then fails in
the client's request path with an error naming a column rather than the cause.

Types were left out of this check until 7 September 2026, on a stated reason that was a true
observation about the wrong catalogue: PostgreSQL's `information_schema.data_type` reports `numeric`
for a `numeric(8,2)` column, so comparing against it would flag differences that are not
differences. `pg_catalog.format_type(atttypid, atttypmod)` reports the canonical type *with* its
modifier. Measured against every type this document defines, eleven of thirteen come back as the
exact string the renderer wrote and the two that do not are the timestamp aliases, which the server
resolves itself through `to_regtype`. ClickHouse needs no resolution at all: `system.columns.type`
returns the rendered string exactly, down to the space in `Decimal(12, 2)`.

What the omission cost, measured: a table whose `at` column was **`text`** where the map said
`timestamptz` passed the check and was reported as a good schema.

Two rules for an implementer:

- compare **literally first**. That is the answer for every type here except an alias, and it is the
  only comparison that catches a modifier changing — `numeric(12,2)` against `numeric(8,2)`, which
  an alias resolver collapses to `numeric` on both sides and calls equal;
- resolve an alias by **asking the server**, not from a table in your library. A table of alias
  spellings is a second copy of the renderer, and the day the renderer learns a type it will be a
  copy that disagrees.

A missing column is refused. An **extra** column is not: a client may have added one outside SDE,
the map does not name it, and refusing would make the library an obstacle to work it has no opinion
about.

**The physical design is read back too, and whether a difference refuses depends on who asked.**
`CREATE TABLE IF NOT EXISTS` keeps a table whatever its sort key or partition, and PostgreSQL's
`CREATE INDEX IF NOT EXISTS ... USING brin` keeps an existing B-tree of that name - both measured. So
a Tier 2 runtime reads the primary-key order and each declared index's method and columns
(PostgreSQL, `pg_index`) or the sort key, partition key and declared data-skipping indexes
(ClickHouse, `system.tables` and `system.data_skipping_indices`) and compares them with the layout.
**Provisioning refuses a difference**, naming the table, the aspect and both values, because that is
where a person can act. **A running session only reports it**, because the rows are the same rows
whatever the design and a difference in performance must not become an outage. Two rules for an
implementer:

- **parse the catalogue, do not predict it.** ClickHouse 24.8 formats `sorting_key` with bare names
  where they match `[A-Za-z_][A-Za-z0-9_]*` - including `select` and `order` - and backtick-quotes the
  rest, `null` included, with `\` escaping `\` and `` ` ``. A string comparison against what the
  renderer would have written turns a correct table into a refusal the day the server's formatting
  changes; an expression the parser does not understand is reported as it stands, never as a match;
- **do not make a runtime login need a new grant for a check about performance.** ClickHouse filters
  `system.tables` and `system.columns` by the login's own table privileges, but
  `system.data_skipping_indices` needs an explicit grant (code 497). Read it only when a table
  declares an index, and report a declared index a login cannot read as *unverified*, not absent. The
  first version read it unconditionally, and every restricted session of an existing deployment
  would have stopped starting.

**A text column's collation is not a physical difference, and an index the reads cannot use is
named instead.** A PostgreSQL table created before 2 October 2026 keeps the default collation on its
text columns. `format_type` reports `text` either way and the rows are right; what it lacks is an
index the reads can use, starting with its primary key. A difference would be refused where the
table is provisioned and before any operation on it. That includes the in-place build that adds an
index the reads *can* use. So the reference library reads the collations of the primary key and of
each declared index from `pg_index.indcollation`. For each such index with a text column whose
collation is not `C`, it logs `sde.schema.text_collation`, naming the table, the index, those columns
and the remedy. An index the client added outside SDE is not named, because it serves the client's
own SQL in whatever collation that SQL uses. The TypeScript library has no output channel
([observability](observability.md)) and says nothing. Two remedies, both measured on PostgreSQL
15.19:

- a staging into a fresh copy, which this renderer creates with the collation, and the cutover to it;
- `ALTER TABLE ... ALTER COLUMN "x" TYPE text COLLATE "C"`, run by an administrator. It does not
  rewrite the table (`relfilenode` unchanged), but it rebuilds every index on the column under
  `ACCESS EXCLUSIVE` on the table, so each read and write of that table waits until it commits.
  Afterwards the column check passes and the scan by the key's prefix uses the primary key.

And one about order: PostgreSQL indexes are built **after** the table's key is confirmed. A table
whose primary key is not the declared one belongs to another design and its refusal is coming, and
`CREATE INDEX` without `CONCURRENTLY` blocks the table's writes while it builds - so building first
would be a refused operation that still stopped the client's writes. Measured on the first version,
which did exactly that.

### Statements

```sql
-- postgres
CREATE TABLE IF NOT EXISTS "order" ("id" uuid, "tenant" uuid, PRIMARY KEY ("tenant", "id"))
CREATE INDEX IF NOT EXISTS "payment_order_idx" ON "payment" ("order_tenant", "order_id")

-- clickhouse
CREATE TABLE IF NOT EXISTS `order` (`id` UUID, `tenant` UUID)
  ENGINE = ReplacingMergeTree ORDER BY (`tenant`, `id`)
```

Every statement is idempotent, and that is not decoration: a statement that is correct once is a
deployment that works until the first restart. The `schema/` statements are executed against a real
PostgreSQL and a real ClickHouse **twice each** for that reason.

**PostgreSQL identifiers.** The portable limit for a physical table, column or
index name is 63 bytes in UTF-8, measured before SQL quoting. The PostgreSQL
renderer raises `EngineError` above that limit. A session applies the same
bound to each source and derived layout assigned to a PostgreSQL adapter,
including index columns and implicit columns from the model. It raises
`MapError` before the first engine call, even on maps without generations.
An engine alias is insufficient to identify its dialect. ClickHouse retains
its own rules. See `schema/025` through `schema/029`, `errors/154` through
`errors/159` and `migration/240`. These stricter checks do not change signed
bytes or the contract number (§11).

Other renderer refusals include the following.

- **an index whose method the dialect does not have.** ClickHouse has no B-tree and no BRIN — its
  primary index is `ORDER BY` — so a `btree` or `brin` index (and every index written before map
  contract 5, which means `btree`) is refused there, and PostgreSQL refuses the ClickHouse
  data-skipping methods. A layout carrying such an index is a valid document that signs and loads
  correctly, because a map carries no dialect; this is where it stops being applicable, which is why
  the control plane asks a library rather than reimplementing the answer (`schema/016`, `schema/017`);
- **a layout with no columns for an entity it names a table for** — there is nothing to create;
- **a key naming a column the layout does not have** — the `PRIMARY KEY` or `ORDER BY` would name a
  column that is not in the table;
- **no key for a table** — a table without one cannot be addressed, migrated or verified (§4a.5).

And two further cases:

- **`partition_by` renders only in ClickHouse, and only from map contract 5.** Before contract 5 the
  key was parsed, emitted by the control plane when non-empty, and applied by no renderer, so a
  document declaring it below 5 is refused at load (`errors/037`) - a storage decision silently
  dropped out of a signed document is the worst of the three available answers. From contract 5 it
  is the closed `{field, granularity}` object of §7i, rendered as `PARTITION BY toDate|toYYYYMM|toYear`
  of a key column. PostgreSQL refuses it by name: declarative partitioning there needs every
  partition created before a row can arrive, a lifecycle this product does not manage
  (`schema/018`). A fixed-schema engine refuses any physical design - key order, partition or
  indexes - rather than rendering nothing for it, because "nothing" is only the right answer when
  nothing was asked for;
- **an engine whose schema is fixed in its own source renders no statements at all**, and "no
  statements" there means "nothing to run" rather than "no tables in this layout". The two answers
  are different questions and a library needs both, so they are separate calls: "render this
  layout" and "does this engine take DDL from us". They also refuse an unknown dialect
  *differently* — "there is no DDL for that dialect" against "that is not a dialect" — because the
  questions are different (`schema/005`).

### Compatibility views

A view on the **target**, under the table name the group had in the engine it left, so hand-written
SQL naming the old table keeps working across a migration. It renders on the target because a view
cannot cross engines: the old table is in the old engine and no dialect here can select from another
server.

The column list is sorted the same way `CREATE TABLE` sorts it — a view exists for hand-written SQL
alone, so a view and a table listing one table's columns in two orders is the whole defect this
sort was written to fix. The two dialects differ in two places, both measured:

| Dialect | Opening | Select |
|---|---|---|
| `postgres` | `CREATE OR REPLACE VIEW` — it has **no** `CREATE VIEW IF NOT EXISTS`, which is a syntax error there | plain |
| `clickhouse` | `CREATE VIEW IF NOT EXISTS` | `... FROM \`t\` FINAL` |

`FINAL` is the part that costs money if it is missed: a query moved verbatim onto a
`ReplacingMergeTree` counts a row written twice under one key twice, until a background merge
collapses it. Measured with merges stopped: two rows against one.

A table can also have **no** view, and each reason is reported rather than skipped: the old name and
the new one are the same (the dialect moved, not the name), the source layout gives no old name at
all, or the engine imposes its own schema and has nowhere to put one. `schema/008` is the
name-did-not-move case and `schema/013` is the one where it did — and before `013` existed those two
answers were the same input for ClickHouse, so a library refusing every ClickHouse view passed.

### A temporal column keeps its field's zone

**A session refuses a layout whose temporal column does not keep its field's zone.** A scan reads a
value by its field's type, and a read by key by its column's. So a `timestamptz` field in a column
without a zone, or a `timestamp` field in one with a zone, read one row as two types: aware in a scan
and naive by key, or the other way round. Measured on ClickHouse 24.8 on 7 October 2026 (finding 27
of the C++ port). No renderer spells a column so, but a hand-written layout can.

The rule reads a zone out of the spelling and translates nothing. Spaces are spaces only and digits
are ASCII `0`-`9`, because `\s` and `\d` match more in some languages than in others:

| Dialect | Carries a zone | Carries none |
|---|---|---|
| `clickhouse` | `DateTime64(p, 'zone')`, `DateTime('zone')` | `DateTime64(p)`, `DateTime` |
| `postgres` | `timestamptz`, `timestamptz(p)`, `timestamp(p) with time zone` | `timestamp`, `timestamp(p)`, `timestamp(p) without time zone` |
| `elasticsearch` | `long/timestamptz` | `long/timestamp` |

- **ClickHouse** is read exactly as written, inside one `Nullable(...)` too, with spaces allowed
  around each argument.
- **PostgreSQL** is read in any ASCII case. `(p)` may be absent, and the words are separated by one
  or more spaces.
- **Any other spelling, or another dialect, is not judged by this rule.** A copy on an engine the
  library has no facts for keeps whatever its layout says, as `errors/038`'s does.

The rule needs the engine's dialect, which a map does not carry, so it runs when a session opens,
before any engine is called (§8a, the session stage). `errors/125`-`130` pin it in all three
dialects, both directions, a nullable column, and two defects named by field order.
`migration/021`'s ClickHouse copy said `DateTime64(3)` for a `timestamptz` field, from before
ClickHouse rendered six digits. It says `DateTime64(6, 'UTC')` now, the spelling the library renders.

## 7b. Verification requests and bound reports

A controller records a verification request in the history of the migration **before** a client
compares the copies. A successful count is not evidence about a particular migration until it is
bound to that request. Request protocol `1` is independent of the IR and map contracts: neither
existing encoding changes, and an unbound verification report retains its previous shape.

The request has exactly these fields; unknown or missing fields are refused:

| Field | Meaning |
|---|---|
| `protocol` | integer `1` |
| `request_id` | 32 lowercase hexadecimal digits; an unpredictable, fresh id for this comparison round |
| `project_id` | 32 lowercase hexadecimal digits, supplied independently in the client's local enrollment configuration |
| `model_version` | the map's 16-digit model digest |
| `map_version` | positive safe integer, at most 2^53 − 1 |
| `map_fingerprint` | 64 lowercase hex digits: SHA-256 of the canonical map document with the entire `signature` member removed |
| `group` | the group being compared |
| `source` | exactly `{ "engine": "...", "id": "..." }`, naming the source materialization |
| `targets` | nonempty array of the same engine/id pairs, naming every `also_write` target; unique ids, no source id, sorted by engine then id by code point |
| `requested_at` | ISO time: `YYYY-MM-DDTHH:mm:ss`, optional one to six fractional digits, then `Z` or numeric `±HH:MM` offset |
| `requires_signature` | boolean; the signature status of the map the requester used |

Names are nonempty strings. Integral JSON numbers such as `1.0` normalize to integers; booleans,
fractions and unsafe integers do not. Times require a valid calendar date and an offset, and do
not accept leap seconds or submicrosecond precision. The requester uses a new id for each round,
never reuses an id already in that migration's history, and persists it before requesting work.
The id is not a credential.

The SDK compares the request with its **locally configured** project, requested group, session
model and loaded map before reading any rows for the comparison. It must not learn its project id
from this request. Matching versions alone are insufficient: different layouts or routing at the
same version have different fingerprints. Signature values and the untrusted `key_id` hint do not
change a fingerprint. A mismatched signature requirement is also refused.

A loaded map is a snapshot of its input and immutable through normal mapping operations, including
nested layouts and indexes. Mutating a layout after the fingerprint was computed previously allowed
a verifier to read another table while reporting the old fingerprint. Constructing a new map by
copying a loaded object does not establish verified provenance; load and validate the new document.
Noncanonical annotations on a legacy unsigned map retain the old load behavior, but such a map has
no fingerprint and cannot be used for this optional protocol.

A bound report adds `request`, the exact request record, to the existing counts and `at`. It still
contains no row keys, row values or difference details. Its timestamp cannot predate the request;
a verifier clock behind the controller produces a named refusal. There is no guessed maximum age:
request identity provides causality and the controller compares the complete request against the
current one in the migration history. A renewed request or a changed current map invalidates the
old result. Old unbound reports can be read for historical purposes but cannot authorize a new
managed cutover.

The request is metadata, not authority to change routing. The SDK reads the map it already holds,
and the controller accepts a result only for its own stored request. This binds a comparison to
one round; it **does not prove** that writes arriving after comparison reached the copy. Writer
coordination is a separate requirement before production cutover.

The shared `migration/` vectors with `verification.json` exercise this protocol, on maps of
contract 4: the request binds a locally configured project, and a map below contract 4 is refused
where one is configured (§7r). `030` alone keeps a map of contract 2 and no project, the one session
that still opens without a project, which verification refuses itself (`no project_id`). Where the
file has `engine_generations`, give its engines those write fences and the copy marks the map
implies (§7r), as for `generation.json`; then open a session using that file's optional
`project_id`, decode its `request` **inside** the expected-error assertion and call verification
with its group, `at` and `chunk_rows`. Compare `report`, `matched` and the full `calls.json`
sequence, or require the stated error and message. A refused binding performs no comparison calls;
signed-session startup calls remain distinct from comparison calls. A session's model is compared
with its map's when a session of contract 4 opens, so verification's own comparison of the
request's model with the session's (`names another session model`) is reached by no session now;
the rule stays, for an implementation whose session does not compare them.

## 7c. Native write-fence protocol

The provisioning primitive is specified in [write-fences.md](write-fences.md#stored-protocol).
Constraint names, epoch limits, predicate meaning, barrier retirement, state records and DDL call
ordering are shared across SDKs. `migration/046`–`061` pin that protocol using `fencing.json` and a
recording backend; unlike row-migration cases, these fixtures need no `model.json` or `map.json`.
The primitive does not itself authorize a placement change. Session integration and the complete
cutover gate must supply the remaining guarantees described in that document.

**A change of the call ordering, 19 November 2026.** An epoch's bounds, and a barrier's release,
are each one call of the backend, `["change", table, adds, drops]`: the adds as `[name, predicate]`
pairs, then the names dropped. An engine with a statement for it sends one: an `ALTER TABLE` of
several clauses, or one write of a pipeline. They had been two adds and two drops, and a release an
add and a drop, and `migration/046`, `051`, `054` and `055` changed with them. Neither number moves:
no IR or map contains a DDL call, and the constraints a fence ends with are the same either way.

## 7d. Generation-bearing placement maps

Map contract 4 requires root `project_id` and a positive safe `write_epoch` in every group. Their
wire meaning, JSON-number normalization before signing/fingerprinting, reserved names, native
validation and Session/copy behavior are specified in [generation-maps.md](generation-maps.md).
Earlier map contracts remain readable in their legacy mode. A document's declared version must
match the fields it carries; a reader's newest supported version is not a producer's implicit
schema choice. The generation primitive is not the final cutover authorization gate. From contract
6 a group may carry no generation at all, for an engine that cannot fence writes (§7k).

## 7e. Exact verification under native barriers

The client-side operation and metadata-only result protocol are specified in
[frozen-verification.md](frozen-verification.md). It drains native INSERT barriers, compares logical
content plus stable counts, and rechecks table identity and its holds. It neither activates a map
nor permits releasing those holds. `migration/071`–`078` pin the result and the combined barrier/
data-read trace. The ordinary live verification record retains its existing meaning.

### The same value

Verification, live or under barriers, compares each source row with its copy column by column, and
a column differs when the copy does not hold the same value. Two values are the same when they are
equal, and two rules for floats say what equal means:
- **NaN is the same as NaN.** A float admits NaN (§8b), and every engine here stores it and reads it
  back as itself. Compared by the host's `==`, under which NaN equals nothing, a copy holding every
  NaN of its source differed on each of them: measured on 1 November 2026 on PostgreSQL 15 and
  ClickHouse 24.8, a group with a NaN in a float column never verified in the reference or in C++,
  in any of the four directions.
- **A zero is the same as a zero of either sign.** ClickHouse writes a part whose column is mostly
  zeros sparsely and reads a negative zero back as zero (24.8), and the JSON it answers in writes
  one as `0`. No copy can be held to the sign of a zero, so a library does not promise to keep it.

NaN and the infinities are not the same as anything else, null included. These rules live in each
library's tests rather than in a vector: the `migration/` fixtures are JSON, which has no NaN.

## 8. Routing

**The routing table is validated when the map is loaded.** It used to be validated at the first read
that routed through a broken entry, which is the worse of the two places: a map is a document handed
over and applied, so an inconsistency that only surfaces when one particular shape is issued fails
inside the client's request path at a moment nobody can predict — and a run that never issues those
operations is green while the map looks applied. Nothing in the check needs runtime information, so
nothing in it waits for runtime.

Two levels, because the model is optional at load:

| Model | Checked |
|---|---|
| absent | the target is an id declared somewhere in this map |
| present | the target is declared in **the group the shape belongs to**, and the key is a shape this model produces |

The second is the one that matters. Materialisation ids are unique only *within* a group, so a target
that exists in some other group is not evidence of anything — routing a shape at another group's copy
reads the entity out of a table that does not hold it, which is a wrong answer rather than an error. A
routing key that is not a shape of this model is a divergence too: the model version already matched,
so the two sides enumerated shapes differently, and that is how one library's write lands in a table
another library never looks at.

Four conditions, then a lookup:

1. `write` and `bulk_write` go to the source. Always, before anything else is consulted.
2. `search` goes to the source, always (§7l).
3. An operation inside a transaction that has already written goes to the source.
4. An operation that asked for no staleness goes to the source.
5. Otherwise: `routing[shape.id]`, and the source if there is no entry.

Conditions 2 to 4 are correctness rather than policy — a derived copy is behind by design, so it
cannot show a write the caller just made, and a search over it would miss rows nobody could tell
were missing.

**A routing entry for a `search` shape is refused at load**, even one naming the source, while an
entry for a write is accepted and ignored. The asymmetry is §11's rule and not a preference: a
library that predates the kind refuses an entry for a shape it does not enumerate, so a library that
knows the kind refuses the same document, and one stored map loads, or does not, in both. Everything else is a lookup, which is the point: decisions
need telemetry, a cost model and an explanation, and reimplementing that judgement four times and
keeping the four identical forever is not a plan.

## 8a. The order a refusal comes in

A document can have two defects. Which one a library reports has to be the same everywhere, or one
document has two meanings again — this time in the message rather than in the routing, which is the
half of a library a person actually reads during an incident.

This is not hypothetical and it was not free. `errors/019-layout-names-the-reserved-bookkeeping-table`
carries **two** defects: a reserved table name in the layout of group `Event`, and a layout that is
both `auto` and explicit in group `Order`. It pins the first one, and it did so only because `Event`
happens to be written earlier in the file and both of our languages iterate an object in insertion
order. A third implementation in Go, whose maps are deliberately iterated in a randomised order,
failed that vector in **5 of 20 runs** — a conformance suite that is flaky against correct code,
which is the shape of test that teaches people to press the button again.

So the order is fixed, and it is fixed by name rather than by document order. Nothing in either list
depends on how the caller's JSON parser preserves keys.

**The model stage:**

1. every field's type is in the vocabulary (§3);
2. every relation's `from` and `to` is a declared entity, and every atomicity names declared
   entities — references before constraints, because a name that points nowhere makes every later
   check about a thing that is not there;
3. the eight refusals of §4a, in the order they are written there.

**The map stage:**

1. the document is an object; `contract` is in range; every string of the payload is NFC scalar
   text (§7f); from contract 4 the `project_id`; `model_version` matches; `map_version` is a
   positive integer;
2. `require_signature`, then the signature itself: the block and its `alg`, its value as base64, the
   configured keys (an empty set, a key of the wrong length), the payload's canonical form, then
   verification. Before the structure, deliberately: a document whose origin cannot be established
   is not worth a detailed reading, and the refusal a client needs is the one about the key rather
   than the one about the seventh group;
3. `groups` is a non-empty object; then every group, **in name order**, and within a group: its
   shape and `source`, the write generation, the source, then the derived copies in document order
   (an array's order is the document's), then id uniqueness, then `also_write`. Within one
   materialisation: its shape and its `id`, `engine` and `layout` keys, the lag budget's presence,
   the layout, and then the values of `id`, `engine` and the lag budget. Within the layout: its
   tables as names, each entity in name order, then the reserved table names, then the columns in
   name order, then - below contract 5 - `partition_by` before `key_order`, and from contract 5
   `key_order`, then `partition_by`, each entity in name order, then `indexes` in document order
   (§7i);
4. the shape of `routing`, when it says anything;
5. with a model, group coverage, both directions (§7); without one, a layout asking to be derived;
6. a copy that is the source under another name, groups in name order; then, from contract 4,
   a copy's table named by another materialisation too, or for two entities of the copy: groups in
   name order, materialisations in document order, entities in name order, the second naming
   refused (§7);
7. with a model, visit groups in name order and materialisations in document order.
   Within each layout, check table and column owners in entity name order, then
   apply the physical design rules (§7i) in entity name order, checking the key
   permutation before the partition rules for each entity.
8. `routing`, entries **in shape-id order**: every value a declared id, and then, with a model,
   every key a shape of this model, its target in the shape's own group, and a write shape's target
   the source;
9. from contract 4, the reserved write-epoch column and drain table (§7d);
10. from contract 4, the payload's canonical form, safe integers included (§7d).

Three of these orderings were different in the TypeScript library until the third library chose
between the two, and each has a case with two defects: coverage before a layout is derived
(`errors/110`), the shape of `routing` before coverage (`errors/111`), and the configured keys before
the payload is encoded (`errors/112`).

**The session stage** — Tier 2 only, and it exists because §7's fifth `also_write` refusal needs the
adapters:

1. every engine the map names has an adapter (`EngineError`);
2. visit groups in name order and materialisations in document order. For each,
   check entity references, then the PostgreSQL identifier limit if applicable,
   then temporal zones (§7a) in entity and field name order (`MapError`).
3. the fan-out precision rule: groups **in name order**, within a group the `also_write` copies in
   document order, within a copy the entities **in name order** (`MigrationRefused`);
4. the forward-only check (§7, *Forward only*), after, from contract 4, the write generations
   (§7d) and the marks of the map's tables (§7r): groups in name order, materialisations in
   document order, entities in name order, the marks before the names (`MigrationRefused`).

Generation checks visit groups and the physical table names within each
materialisation in Unicode code point order. `migration/238` and `migration/239`
distinguish that order from sorting UTF-16 code units by arranging two
different refusals.

Two of those three orderings are not new rules and are written down here only so nobody has to
re-derive them: groups are already sorted by name by §5, and a group's members with them, so the
first two levels follow from the model rather than from this list. Both reference implementations
sort the entities again at this point, and **that second sort cannot be tested** — measured, by
removing it in each language and watching every vector stay green, because no input the loader can
produce is unsorted. It is kept as a local statement of a rule whose source is one module away, and
it is recorded here as unmutatable rather than left to look like coverage.

What *is* a choice is **3 before 4**: a map that can never work must not create a bookkeeping table
or issue a query before it is rejected. `errors/038` pins that with an empty call list, and it is a
signed map for that reason — against an unsigned one the forward-only check does nothing at all, so
an unsigned case would stay green whichever way round the two were run.


Both libraries already sorted the routing entries and neither sorted the groups, which is how a rule
gets half-applied: the reason for sorting was understood in one loop and read as a detail in the
other.


## 8b. A row the model does not allow

**A library refuses a write the model does not allow before it calls any engine.** A field is
required when it is declared without `nullable` (§4a), and every key field is required whatever it
declares. A row is refused when:

1. it carries a field its entity does not declare: `<Entity> declares no field <field>`;
2. it leaves out a required field: `<Entity>.<field> is required and this row leaves it out`;
3. it gives a required field null: `<Entity>.<field> is required and this row gives it null`;
4. it gives a field a value its type does not hold: `<Entity>.<field> is <type> and this row gives
   it <what>`, below.

The checks run in that order, and each names the first offending field in code-point order (§1).
Names are the client's, with hashed identifiers too (§2a). A batch is refused whole, before anything
is sent: its rows are checked in order and the message begins `row <i>: `, zero-based. A batch whose
rows leave out a required field or carry an undeclared one keeps its earlier refusal, `batch fields
must be declared and include the key and all non-nullable fields`. The write-generation column of
§7d is not an undeclared field in a map with generations: it is refused there as reserved.

Before 2 October 2026 neither library checked a row's values against the declaration, and the
engines answered for it, each in its own way. Measured on PostgreSQL 15 and ClickHouse 24.8:
- PostgreSQL stored NULL in a required field;
- ClickHouse stored a value nobody wrote - `0` for an integer the row left out, `""` for a string;
- ClickHouse's driver refused a null with a message about a column type.

The same model meant different things on different engines, and moving a group would have changed
which. `errors/078`-`082` pin the refusals at the `write` stage: a session is open on a valid map, one
accepted write comes first, and `calls.json` holds that write and nothing of the refused one.

### A value its type holds

A value other than null is admitted in a form a filter value of the same type takes
([logical reads](logical-reads.md)), and its type must hold it. `<what>` never contains the value:
a refusal is logged, and the value is the client's.

| Type | A value it admits | `<what>` when it does not |
|---|---|---|
| `bool` | a boolean | `a value that is not a boolean` |
| `int32`, `int64` | an integer the type holds; where every number is binary floating point, a safe integer or the host's big integer | `a value that is not an integer`, `an integer outside int32` (`int64`) |
| `float32`, `float64` | a number, NaN and the infinities included, each read back as itself; the sign of a zero is not kept (§7e). `float32` refuses a finite number it rounds to an infinity, or one that is not zero and that it rounds to zero | `a value that is not a number`, `a number outside float32` (and `float64`, for an integer past it where integers are unbounded) |
| `decimal(p,s)` | an exact decimal: an integer, decimal text, or the host's decimal type; finite; at most `s` fractional digits once trailing zeros are dropped, and at most `p-s` integer digits | `a value that is not an exact decimal`, `more than <s> fractional digits`, `more than <p-s> integer digits` |
| `string` | text of Unicode scalar values other than U+0000 | `a value that is not text`, `text holding U+0000` |
| `bytes` | the host's bytes | `a value that is not bytes` |
| `uuid` | UUID text, 8-4-4-4-12 hexadecimal digits in either case, or the host's UUID type | `a value that is not a UUID` |
| `date` | `YYYY-MM-DD` text of a day that exists, or the host's date type | `a value that is not a date` |
| `timestamp`, `timestamptz` | ISO 8601 text with at most six fractional digits and an optional offset, or the host's timestamp types; UTC years 0001 to 9999 | `a value that is not a timestamp` |
| `json` | not checked | |

**Text holds no U+0000.** It is a Unicode scalar value, and PostgreSQL's `text` cannot hold it, where
ClickHouse stores it. Measured from the reference on 1 November 2026: PostgreSQL's driver refused a
save holding one, ClickHouse kept the text, and a copy of such a group from ClickHouse to PostgreSQL
stopped at the chunk holding it, after 2 of 5 rows. A filter on it was refused by one engine's driver
and answered by the other. A string filter refuses it too (`query/029`), `errors/137`-`139` pin
the write's refusal, and `errors/143` a point read's key. Binary data that holds a zero byte is
`bytes`.

Decimal text has one grammar: an optional sign, digits with an optional point and fraction (or a
point and a fraction), an optional exponent, and white space around it ignored. A binary floating
point number is not an exact decimal, whatever it prints as. Text past the reference's own decimal
limits - an adjusted exponent above 999999999999999999, or an exponent below -1999999999999999997 -
is not an exact decimal either: its `Decimal()` refuses it, and the libraries agree. A value with
too many digits on both sides of the point is refused for its fractional digits.

**A value reaches the engine in the form a filter gets**, one form per type, so that every adapter
receives the same thing:
- a decimal given as text or as the host's decimal type is written at its column's scale in plain
  notation. `1.230` and `123E-2` become `1.23` in a `decimal(12,2)`, `1E+3` becomes `1000.00` and
  `-0.00` becomes `0.00`. An integer stays the integer it was;
- a timestamp is its instant in UTC, and in a timezone-free field its UTC wall time: an offset is
  converted, and text without one is UTC;
- a UUID is lower case, and a date is its day.

`migration/200` pins these forms; its tables write them as the `query/` vectors write the same
values. `errors/113`-`120` pin the refusals at the `write` stage.

Before 7 October 2026 a value went to the driver as the application gave it. Measured through
`Session.save` on PostgreSQL 15 and ClickHouse 24.8, from both libraries:
- a decimal with more fractional digits than its column was rounded by PostgreSQL and truncated by
  ClickHouse;
- a decimal past its precision was stored by the reference's ClickHouse driver with a digit changed;
- an integer outside int32 wrapped to the opposite sign in ClickHouse from TypeScript;
- `NaN` was stored as NaN by PostgreSQL and reached ClickHouse as 0.00 from TypeScript;
- ClickHouse stored 2026-02-30 as 2026-03-02, and a timestamp made from a number or from words;
- PostgreSQL dropped the offset of a timestamp written to a timezone-free column, and ClickHouse
  refused it.

### A point read's key

**A point read's key is held to the same rules as a written row's.** `get` takes exactly its
entity's key (§8a), and before any engine is called each of its values is checked as point 3 and
point 4 check a written value, in code-point order of the fields: a key value is never null, and it
is a value its field's type holds. The refusal is `ModelPlanningError`, worded as a write's with
`this key` for `this row`: `<Entity>.<field> is required and this key gives it null`, or
`<Entity>.<field> is <type> and this key gives it <what>`. A key then reaches the engine in the form
a filter gets, so `1.230` finds the row that a write of `1.230` stored as `1.23`.

Before 31 October 2026 a key went to the engine as the application gave it, and each engine
answered for it in its own way. Measured through `Session.get` from both libraries, on PostgreSQL 15
and ClickHouse 24.8, for a row stored with the key `{code: 1.23, id: 7}` (`decimal(12,2)`, `int64`):

| Key given | PostgreSQL | ClickHouse |
|---|---|---|
| `code` `1.234` | no row | **the row**: the parameter read at the column's scale |
| `id` `true` | an engine error | no row |
| `id` `"7"`, `code` as a binary float | the row | the row |
| `id` null | no row | no row |

So one call found a row on one engine and none on the other, and moving the group changed which. The
orderbook adapters disagreed the same way: the reference read a time given as text with `int()` and
found the row, and TypeScript answered "no row" (finding 34 of the C++ port). `errors/131`-`136` pin
the refusals at the `write` stage, each with a `get` as its refused step.

### A day or an instant an engine holds

The contract admits a date and a timestamp from year 0001 to 9999 in UTC, and an engine may hold
fewer. ClickHouse 24.8 holds `Date32` and `DateTime64` from 1900-01-01 to 2299-12-31, and moves a
value outside to the nearer end without an error. Measured on 1 November 2026, through `VALUES` and
`JSONEachRow` alike: 1800-01-01 was stored as 1900-01-01, and 2500-06-01 12:00 as 2299-12-31 12:00.
The server's `date_time_overflow_behavior='throw'` did not apply to an insert. A binary insert, as
the reference's driver and the C++ library's RowBinary write, kept the raw value instead: read back
in binary it was 1800-01-01, and the server's own `toString` read the same row as 2299-12-31. One
stored value, two readings by reader. ClickHouse 26.9 holds the whole range.

So the range is the server's, and an adapter reads it from the server once per connection: a
conversion moves a value as an insert does, so converting the contract's ends gives the server's.

```sql
SELECT toString(toDate32('0001-01-01')), toString(toDate32('9999-12-31')),
       toString(toDateTime64('0001-01-01 00:00:00', 6, 'UTC')),
       toString(toDateTime64('9999-12-31 23:59:59.999999', 6, 'UTC'))
```

A session refuses, before any engine is called, a row whose `date`, `timestamp` or `timestamptz`
field is outside the range of an engine its write goes to: the engine the write is routed to and
each `also_write` copy. That way no copy is written before another refuses. It is an `EngineError`,
a limit of the engine rather than of the model, with no value in it:
`<engine> holds a date from 1900-01-01 to 2299-12-31, and this row gives <Entity>.<field> one
outside it; nothing was sent`. A timestamp is `a timestamp` and is described by the same days, and a
batch's refusal begins `row <i>: `. A migration refuses a chunk its target cannot hold
(`MigrationRefused`) before writing any of it, where a copy would otherwise change the value and
verification would find it only after the whole group had been copied. An engine whose server holds
the whole range, PostgreSQL among them, has no range. `errors/140`-`142` pin the session's
refusals with an engine set that declares ClickHouse 24.8's range (`temporal_range` in
`engines.json`).

## 8c. A book stream

A Tier 2 library with the orderbook engine offers a **book stream**: one book - one symbol on one
exchange - written as whole sides or as their changes. The engine applies an update by price (its
#233): each level sets the quantity of its price, a quantity of 0 removes the price, and a price the
update does not name stays. `MREPLACE` replaces a side whole, removing every price the update does
not name. A stream sends a whole side as `MREPLACE` and changes as an ordinary update, and the rules
below decide which, so that two libraries writing the same book send the same updates. `books/`
pins them, and §10 says how to run it.

- **A difference** (the `diff` cases of `books/`) between two whole sides is a quantity of 0 for every price the
  first holds and the second does not, then every price the second holds that the first does not,
  or holds with another quantity or count. Each part goes best first: bids from the highest price,
  asks from the lowest. The removals go first because the engine applies an update in its order and
  a full side has no room for a new price until they are applied. A whole side lists each price
  once, none with a quantity of 0, or it is refused.
- **Two modes.** `full` sends every side whole. `incremental` sends the difference against the side
  it last sent, or changes as the application gives them - an exchange's diff stream - removals
  first, then the rest, each best first and each price once. A removal of a price the stream does
  not hold is sent too: the engine may hold it.
- **An incremental stream sends a side whole** the first time it sends it, after a send that failed,
  when the side's resync is due, and when the whole side has fewer levels than its changes. A resync
  is due after `updates` updates of the side since it was last sent whole, or `seconds` of the policy
  clock since then, whichever comes first; `0` turns a clause off. An update that changes nothing is
  not sent, and it counts towards the resync.
- **Depth.** A side holds at most the engine's 1000 prices. A whole side deeper than that is
  refused, and a side that changes made deeper is sent whole as its best 1000.
- **Time.** A side's times never go back: an update earlier than the last one accepted for its side
  is refused, because the engine's history applies updates in time order and its live book in the
  order they arrive. An update without a time takes the machine's clock, never earlier than the
  side's last; an explicit resync without a time takes the side's last.
- **A refused call sends nothing and changes nothing.**

Neither number in §11 moves for this family: no IR and no map contains what a stream sends.

## 8d. An entity the model does not declare

**A write or a point read of an entity the model does not declare is refused before anything else
is looked up.** `save`, `save_many` and `get` naming one raise `ModelPlanningError` with
`this model has no entity '<name>'`, the name as the caller gave it, before any operation shape is
looked up and before any engine is called. With hashed identifiers (§2a) such a name has no hash, and
the refusal is the same. A query names its entity inside the query and is refused as a query.

Before 31 October 2026 the three libraries refused the same calls in five ways. Python and C++ said
of a write that the model admits no write on that entity, and TypeScript that it has no write of it:
a name typed wrong read as an operation the model forgot to shape. For `get`, Python raised a bare
`KeyError` from the model's lookup, C++ a `DeclarationError`, and TypeScript the words above. With
hashed identifiers Python and C++ raised the name map's `DeclarationError` for every call.
`errors/122`-`124` pin the refusal at the `write` stage, for `save`, `save_many` and `get`: the
session is open on a valid map, and an accepted write comes first, so the recorded calls show that
the refused step reached no engine. A `get` step in a `write`-stage case is only ever a refused one.

## 9. Capability tiers

An implementation declares which tier it reaches, and "supported" has to mean the same thing across
languages or the word is worthless.

| Tier | What it covers | Vectors |
|---|---|---|
| 0 | model → IR → version; shape enumeration and ids; map parsing, signature, refusals; routing; error semantics | `model/`, `routing/`, `errors/` |
| 1 | telemetry: measurement, window aggregation, local buffering | `telemetry/` |
| 2 | schema creation, logical read plans/exact summaries, and participation in migration (dual write); with the orderbook engine, its DSN (§7n), and book streams (§8c) where offered; with the Elasticsearch engine, its documents (§7m); with `Session.search`, its rule (§7l) | `schema/`, `migration/`, `query/`; `dsn/`, `books/`, `documents/`, `search/` |
| 3 | ergonomics: framework integrations, async variants, pooling | — |

Tier 0 is not optional. An implementation that does not pass the Tier 0 vectors is not an SDE
library, whoever wrote it.

**Four Tier 2 families go with a capability as well as the tier.** `dsn/` is required of a Tier 2
library with the orderbook engine; `books/` of one that offers book streams, which need that engine
too; `documents/` of one with the Elasticsearch engine; and `search/` of one that offers
`Session.search`. A library declares each capability, as it declares hashing below, and its vectors
check the claim. Python and TypeScript have all four. The C++ library has the orderbook engine, so
`dsn/`, and none of the other three yet ([`implementations.md`](implementations.md)). An orderbook
adapter without book streams still reads and writes a book, and a library that has one says so
rather than claiming the streams.

**Name hashing (§2a) is orthogonal to the tiers.** It is a mode, not a level: a Tier 0 library may
omit it entirely and still be complete, and a Tier 3 library may not have it. What is not optional is
agreement — a library that offers hashing must pass `hashing/`, because a client running two languages
against one model needs both to derive the same digests or each refuses the other's map. Declared
separately from the tier, for the same reason "supported" has to mean one thing: a library that says
"Tier 0 + hashing" is making a claim the vectors can check.

## 10. Running the vectors

There are fifteen kinds:

| Kind | What it pins |
|---|---|
| `model/` | a neutral declaration, and the exact IR bytes, version, groups and shapes it must produce |
| `query/` | normalized bounded read plans and exact numeric-summary output bytes; query values remain local |
| `routing/` | a map plus cases: `(shape, in a write transaction?, needs freshness?)` to materialisation |
| `errors/` | which error, and at what stage it must be raised — `model`, `map`, `session` or `write` |
| `canonical/` | a value fed straight to the encoder, and the exact bytes |
| `hashing/` | a salt, a model, and every digest §2a must derive from them |
| `signature/` | which of the caller's keys verified a signed map, or which refusal it must raise |
| `schema/` | the DDL a layout renders, per dialect, and the compatibility view beside it |
| `telemetry/` | a window document, compared parsed rather than as bytes — see below |
| `migration/` | taking part in a migration: the record a gate reads **and** the calls that produced it |
| `books/` | a side's difference, and what a book stream sends on a clock - whole sides and changes, with their times - or refuses |
| `search/` | the tokens of a text, and whether a row matches a query in its chosen fields - or the refusal of a query with no token |
| `documents/` | a row as an Elasticsearch document - its `_id` and `_source` - or the refusal of a value the index would not keep exactly |
| `dsn/` | an orderbook DSN, and what it says - host, port, credentials, TLS and timeout - or its refusal, which never contains the secret |
| `marks/` | a mark read on a table, and whether it makes the table a group's copy in a project, and whether a table carrying it may be a source |

This table said "five" and listed five for as long as there were nine, with the other four argued
in the prose below it. Nothing counted them, which is the failure mode of a number about our own
artefacts; `test_implementer_documents.py` derives both the count and the rows from the tree now.


**Every set named in the tier table exists.** That sentence replaces one that listed what was
missing, and the history is worth keeping because §9 makes a tier claim into something the vectors
can check, and for a while that was false: `telemetry/`, `schema/` and `migration/` were named in
the tier table and were not written. The paragraph that admitted it also said what would close it —
*the vectors are written before a second claim is accepted, not after* — and on 6 September 2026 a
second library reached Tier 2, so all three were written first. Reading them in that order is the
cheapest way to see what a tier means.

The gap cost nothing while one library claimed those tiers, and closing it found five defects in the
one that did. Each is described with the family that found it.

`schema/` is worth reading for what writing it found: the DDL renderer and the compatibility-view
renderer listed one table's columns in two different orders, because the view read the order off the
layout document on the stated grounds that the document was already sorted — and it is not, since a
foreign-key column is appended per relation. The test meant to hold that property used a fixture
with no relations. Both renderings are sorted by name now, `schema/009` feeds a document whose
columns are deliberately reversed so that removing either sort changes a different string, and every
statement in the family is executed against a real PostgreSQL and a real ClickHouse **twice** —
because every statement here claims to be idempotent, and one that is correct once is a deployment
that works until the first restart.

`telemetry/` was written the same day and for the same reason, and it is the one family whose
expectations are compared **parsed rather than as bytes**. That is an exception to §1, which rejects
floating point outright because a float's textual form differs between languages — and a window
document is almost entirely floats. It is not signed, not hashed and never compared for equality, so
the rule does not bind it; what makes the family checkable is narrower and is the sentence to
remember: **every number in a window is either a ratio of two integers or a bucket edge divided by a
million**, and IEEE 754 requires division to be correctly rounded, so two languages compute the same
double even where they would print it differently. The document also carries no clock, which is what
makes it deterministic.

Two findings came out of writing it, and the second is about a mechanism rather than about code.
The reference had **no serialiser for the window at all** — it measured traffic and the walkthrough
typed the resulting document in by hand, so every client in every language would have written their
own and two clients of one model would have produced two documents from identical traffic. And
`missing`, the set that exists so a reader never has to infer absence from a null, was a
hand-written list of four names against a feature vector with five unknown fields; it is derived
from the values now. The set of kinds that count as **writes** is pinned by `telemetry/001`, which
records one operation of every kind: removing `bulk_write` from it survived its first mutation
because no vector had ever recorded one.

`migration/` is the last of the three and the only family whose cases pin **the calls a library
makes** as well as the answer it reaches. That is not thoroughness: a library that arrived at the
same counts by scanning the whole table and filtering in memory would satisfy every number here and
be unusable against a real one, so the sequence is the part that says *how*. It also makes the
shared fixture self-checking — an in-memory engine lives in each library's `testing` package rather
than in each runner, because a runner that writes its own is a runner whose fixture can be the thing
that differs, and a red vector would then say "one of two tables disagreed".

The case worth reading first is `001`, whose expected call list is **empty**. The no-account mode
promises no table, no query and no cost, and the TypeScript port gathered every engine's watermark
and *then* noticed the map was unsigned — the right answer, with the promise broken, which is the
one shape of defect a record of the decision cannot show.

**An `errors/` case pins the message, not only the class.** Its `match` field is a substring that
the refusal's own text must contain, compared literally and case-sensitively. That makes diagnostics
part of this contract, which is deliberate and was earned: a refusal of an incompatible contract
version once rendered a literal `{CONTRACT}` in Python and the number in TypeScript, and no vector
reached it because the suite compared encodings and that path produces only a diagnostic. A library
may say more than `match` and in any language it likes; it may not say less. Literally means
literally: until 6 October 2026 both reference runners compiled `match` as a regular expression,
four write-stage cases were written for that (`Thing\.amount`), and the C++ runner, comparing as
this paragraph says, could not pass them. The cases say `Thing.amount` now and every runner compares
a substring.

An `errors/` case carries a `stage`. `model` cases feed `model.json` to the model builder; `map`
cases build the model **first, outside the assertion**, then feed `map.json` to the map loader with
the options in `load` (`require_signature`, `public_key`). That ordering is the point: a vector whose
model was broken by accident would otherwise throw at the model stage and satisfy an assertion that
looks only at the class and the message — a failure at the wrong stage entirely, which is the bug
`stage` exists to catch. A runner that meets a stage it does not implement **fails**; it does not
skip. A stage nobody runs is a rule nobody checks.

The `map` stage exists because there was no shared coverage of §7 at all. Every refusal there — each
one deciding where a client's data gets written — was checked in the reference implementation's own
tests and in nothing the two libraries share. The cost showed up as a message that rendered a literal
`{CONTRACT}` in one language and the version number in the other: a lost `f` prefix on a continuation
line inside an implicitly concatenated string, invisible in review because the group reads as one
string, and invisible to the vectors because they compare encodings and this path produces only a
diagnostic.

`hashing/` is only run by a library that offers hashing, and skipping it has to be visible: an
implementation that quietly runs zero of these while claiming to support the mode is the failure the
vectors exist to make impossible. One of its cases carries an identifier in two Unicode normal forms,
which is the case that fails if a port hashes before normalising — the defect that section exists to
name.

`canonical/` is the newest and the most instructive. It exists because a mutation that should have
failed did not: every object key in the model IR is fixed ASCII, so no model vector reaches the
object-key comparator, and swapping code point ordering for a naive sort passed the entire suite.
Field names do reach the IR - as array elements, through a different comparator. Two call sites, one
covered, and the gap was invisible until somebody deliberately broke the code to see what noticed.

Every expectation under `canonical/` is written by hand from this document, which also makes those
vectors the check on whether this document is complete.

Each library reads `conformance/vectors/**` in its own test runner. Four things matter:

- **Compare `ir.json` as bytes.** Parsing it first and comparing structures would pass two libraries
  that agree on the structure and disagree on key order or normalisation, which is exactly the failure
  these vectors exist to catch.
- **Build the model from `model.json`.** Every library needs a small loader for the neutral form. It is
  a requirement, not a convenience: without it the vectors could not be shared, and unshared vectors
  verify nothing.
- **Check the stage of an error, not only its type.** A library that raises the right error when a
  query runs, rather than when the model is built, has a different bug that a type-only assertion
  cannot see.
- **Fail loudly if you ran zero vectors.** A green suite that found no files is worse than a red one.
- **Break your own code and check that this suite notices.** A vector that passes without reaching
  the code it describes takes the place of one that would have. This is not general advice; it is how
  the `canonical/` vectors came to exist.

## 11. Changing this document

A vector is frozen once committed. Changing one is changing the contract, and every library declares
which version it implements. There is no quiet fix — a vector that was wrong was a contract that was
wrong, and somebody may have a stored placement map that depends on it.

**Which number moves depends on which document the vector pins, and this paragraph is a correction.**
The rule here used to say "bump `conformance/contract-version.txt`" for any vector change, which was
right when every vector embedded the IR and stopped being right when `schema/` was added on
6 September 2026. That number is the **IR's**, and the IR carries it *inside itself* — so bumping it
recomputes every `model_version` and invalidates every map in the field. Doing that for a change to
rendered DDL, which appears in neither document, would be the most expensive possible way to record
the smallest kind of change.

So: a vector that changes what the **IR** encodes moves `contract-version.txt`. A vector that changes
what a **placement map** means moves the map's own number. A vector that changes only the **DDL a
layout renders** moves neither — no stored artefact contains it, it is derived from a map plus a
dialect at apply time, and what protects a client whose table was created by the older rendering is
not a version number but the type check in §7a, which names the table and both types.

Map contract 5 (23 September 2026) is the plain case of the rule: three keys that an earlier library
would ignore - most sharply `"method": "brin"`, which a contract-4 library reads as a B-tree - so the
same document would build different tables depending on which library applied it. The IR number did
not move and no `model_version` changed.

The one that is easy to get wrong: a change to what a library *does* with a map moves the map's
number even when no key changes. Equalising the ClickHouse timestamp precision changed which
`also_write` maps a library accepts — a contract-2 library refuses a fan-out a contract-3 one
performs, on the same document — so the map contract went to 3 with no new key anywhere.

The window document is a third kind, and neither number moves for it. On 26 September 2026
`telemetry/` began to pin five features that every window had listed in `missing` - storage size,
index share, daily growth, the time-filtered share and write burstiness (`telemetry/011`-`014`,
and the earlier cases recomputed). No IR and no map contains a window; a reader that predates the
change knows these fields already, because they were always in the schema; and a window from an
older library still says what it did not measure, in `missing`, which is the whole compatibility
promise of that set.

**There are two numbers, and they move independently.** `conformance/contract-version.txt` is the
**IR's**, which is what the vectors embed and what `model_version` is a digest of. The placement map
has its own, because the two documents change for different reasons and a single counter makes every
`model_version` move when a key is added to a map. Splitting them was itself a change to this
document and is recorded here rather than in a commit message.

**A library reads a range, not one number: the versions it implements and every earlier one it can
still read.** Forwards it is strict, because what came after cannot be known. Backwards it is not,
because it can: an older document is one this library once produced, and reading it is a matter of
knowing which keys were absent. A library that grows a key must therefore state what its absence
means - for `also_write`, "writes go to the source alone" - and that sentence is the whole of
backwards compatibility. When there is a version whose absence cannot be given a meaning, the floor
moves and that is a contract change like any other.

**Tightening a refusal is not a format change. Loosening one is.** Adding a rule that refuses a
document which was already internally inconsistent does not make `contract: 1` ambiguous — it makes
the two libraries agree, which is the whole point of the number. Dropping a refusal does: an older
library would reject what a newer one accepts, and then the meaning of a stored map depends on which
version happens to be installed. That is the same failure as `{"auto": true}` deciding table names
from the installed library, and it is refused for the same reason. Both directions get vectors either
way, because the argument above is only trustworthy if the newly refused shapes are written down.

If your library cannot reproduce a byte this document requires, the first hypothesis should be that
**this document is wrong** — that it wrote down what one language happens to do rather than something
language-neutral. That has already happened once: the rule "no floating point anywhere" conflated the
encoding with the type system, and had to be split into "no float literals in the encoding" and
"`float64` is a perfectly good field type".

## 7f. Canonical text in placement instructions

A placement-map payload must already contain NFC-normalized Unicode scalar strings in every
string value and object member name, recursively. Unpaired surrogate code units/code points and
non-NFC text are refused with `MapError` at map load, before returning instructions. This applies
to signed and unsigned maps at every supported map contract version. The top-level `signature`
block is outside the payload; its `key_id` remains a non-authoritative lookup hint.

The canonical encoder in §1 continues to normalize strings for canonical bytes. A map loader must
**refuse**, not normalize and continue: database object names retain their exact spelling, so two
spellings that canonical encoding makes equal can identify different physical tables or engine
bindings. Renaming an existing physical object is a separate operator action. Canonical producer
output, its signatures, and the fingerprint scheme remain unchanged.

`signature/009`–`014` pair a canonical signed map with noncanonical variants of the very same signed
payload, plus a key-hint control. Their payload and signature are derived independently of the SDKs.
`errors/050`–`051` cover invalid Unicode scalar text. [Map identifier compatibility](map-identifiers.md)
describes the upgrade boundary.

## 7g. Signed local cutover packet

[The cutover packet protocol](cutover-packets.md) defines the exact envelope, signed map
candidates, verification binding, scope checks and E/E+1/E+2 generation schedule. Protocol 1 moves
a group to another engine binding; protocol 2 relayouts it within its own binding, and each refuses
the other's shape. Its loader is a pure authorization boundary; it does not reserve versions,
execute a migration or activate a map. `migration/079`–`098` and `140`–`142` pin the shared packet
acceptance/refusal rules. Copying a parsed object does
not copy loader provenance, and the current-map check includes signed admission mode as well as
the canonical payload fingerprint.


## 7h. Signed materialization staging packet

[Staging protocols 1 and 2](staging.md) authorize one fresh maintained copy while retaining the
exact source, write generation and routing - in another engine binding (protocol 1, a move) or in
the source's own (protocol 2, a relayout). Both SDKs validate the signed packet, map binding and
portable physical names. `migration/099`–`121`, `138` and `139` pin these shared rules; the Python
local operator executes creation, recovery and - before the decision `prepared` - abandonment.
Loading an authorization does not activate its prepared map.


## 7i. Physical design (map contract 5)

A layout may carry three keys beyond tables and column types. All are optional and absence means
exactly what every earlier map meant; the full description, including what is deliberately outside
the vocabulary and why, is [physical design](physical-design.md).

| Key | Shape | Rules checkable from the document | Rules that need the model |
|---|---|---|---|
| `key_order` | entity -> non-empty list of distinct column names | the entity has a table in this layout | a **permutation** of the entity's declared key (`errors/052`-`054`) |
| `partition_by` | entity -> exactly `{"field", "granularity"}`, granularity `day`, `month` or `year` | the entity has a table; no other keys (`errors/058`, `059`) | the field is **in the key** and is `date` or `timestamptz` (`errors/055`-`057`) |
| `indexes[].method` | `btree`, `brin` (PostgreSQL); `minmax`, `set`, `bloom_filter` (ClickHouse); absent = `btree` | granularity 1-1024 for the three data-skipping methods and absent otherwise, one column each; `max_rows` 1-65536 for `set` and absent otherwise; columns exist in the layout; names unique; no other keys (`errors/060`-`070`) | - |

The structural index rules apply to every map contract - an index without columns used to surface as
a bare `KeyError` from a renderer, in the client's process - and are a tightening. The new keys in a
document declaring contract 4 or less are refused rather than ignored (`errors/037`, `071`, `072`):
a contract-4 library would build a B-tree where a contract-5 one builds BRIN, from one document.

**Two rules here are about data, not performance, and both were measured before they were written.**
A partition follows the key: `ReplacingMergeTree` collapses rows of one key only inside one
partition, so partitioned on a column outside the key, two writes of one key stayed two rows after
`OPTIMIZE ... FINAL` (ClickHouse 24.8; the suites re-measure it on every run). And `timestamp`
without a zone is not a partition field: its ClickHouse column carries no zone, so the partition a
value falls into follows the server's configured timezone, and a reconfigured server would put one
key in two partitions - the same duplicate by another road. `date` and `timestamptz`
(`DateTime64(6, 'UTC')`) depend on no configuration.

A renderer without the model repeats the key half of both rules against the keys it is given, so a
map loaded without its model still cannot render a key order that drops a column or a partition off
the key. The DDL is pinned by `schema/014`-`018`. A staging packet's prepared map may raise the
contract from 4 to 5 - the fresh copy is where a physical design first appears - and may not lower it
(`migration/133`-`135`); a cutover packet's three candidates share one contract (`migration/136`,
`137`).


## 7j. Signed in-place index build packet

[In-place index builds](in-place-index.md) authorize a change to the indexes of the tables a
group's source already uses, with no copy and no cutover: the exact signed map in force and a next
map that differs from it only by its indexes, under the same write generation. Protocol 1 keeps
every index in force, in order, and adds at least one after them, named
`sde_i_<index_id>_<position>`. Protocol 2 removes at least one index in force - each one whose name
the next map no longer carries - keeps the others byte for byte in their order, and adds new ones
after them under the same naming rule, possibly none. The prepared map may raise the contract from
4 to 5 and may not lower it. Both SDKs load and validate the packet; `migration/143`-`187` pin its
acceptances and one refusal per rule, each refusal with the message fragment both libraries give.
The Python local operator executes the build, the removals after its decision, its recovery and its
abandonment. Loading an authorization builds nothing and activates no map.


## 7k. A group without a write generation (map contract 6)

From contract 6 a group may leave `write_epoch` out. Absent means that the group's writes carry no
generation, because its engine cannot fence them; our own orderbook engine is that engine. The rest
of the document, physical design included, reads as in contract 5. Contracts 4 and 5 still require
a generation in every group (`errors/077`), so a contract-5 library refuses a contract-6 document
whole - which is right, since it would refuse to open a session on such a group anyway. `errors/006`
declares 7 now.

**Rules checkable from the document, at load:**
- absence is the only spelling: `"write_epoch": null` is refused like any other value that is not a
  positive safe integer (`errors/074`);
- such a group has only a source. `derived` and `also_write` are refused, even as an empty list,
  because a maintained copy and a fan-out exist only through a migration and a migration cuts off
  old writers by the generation this group does not carry (`errors/075`, `076`).

**Rules that need the adapters, when a session opens** - a map names its engines and carries no
dialect. A group without a generation on an engine that has write fences is refused, and so, as
before, is a group with one on an engine that has none (`migration/190`, `191`). A session writes
the first group without the generation column and stamps the others as before (`migration/188`).
The column stays reserved in every group of the map, because a read strips it from every row such
a map returns (`migration/189`). Schema preparation applies the same rule before it creates
anything.

A signed contract-6 map reports write generations only for the groups that carry one
(`signature/015`).

**Packets.** No staging, cutover or in-place index build can act on such a group or raise a map to
contract 6, since no such group can appear through one. Each carries the group byte for byte when it
acts on another (`migration/192`-`199`). A generation advance (§7p) has nothing to advance in such
a group, carries it the same way and cannot give it a generation (`migration/226`-`228`). The
Python local operator needs no binding for an engine that hosts only such groups, refuses one
offered for it, and reads none of its tables.

## 7l. Search

`Session.search(entity, text, fields, after, limit, max_examined)` returns the rows of an entity
whose chosen text fields hold every token of `text`, in key order, a page at a time. It is a filter,
not a ranking: the answer is a set of rows this section determines, so it is the same in every engine
and in every language.

**The rule.**
- A **token** is a maximal run of code points, in the text normalised to NFC, whose general category
  is a letter (`L*`) or a number (`N*`). Everything else separates tokens: spaces, punctuation, `_`,
  `-`, `'`, symbols, and combining marks NFC did not compose.
- Two tokens **match** when they are equal after each code point is replaced by its simple lower-case
  mapping: one code point for one, without context. Where a language's lower-casing of one code
  point gives more than one, the code point stays as it is, except `U+0130`, whose simple mapping is
  `i`. That is the simple mapping of the Unicode Character Database, which Java's
  `Character.toLowerCase` also gives. `ß` stays `ß`, so `strasse` does not match `Straße`: this is
  equality without case, not linguistics.
- A row **matches** when every token of the query matches some token of some chosen field. A field
  that is null holds no token.

Categories and mappings come from the runtime's own Unicode database, so a code point assigned in a
version one runtime knows and another does not can tokenise differently. The vectors use code points
assigned by Unicode 1.1.

**The engine supplies candidates, the library decides.** The rule is applied to every row before it
is returned. An engine with a text index supplies rows its index says hold every token. An engine
without one supplies rows in key order, a page at a time, and is never given a text predicate:
PostgreSQL's `lower()` under the `C` collation changes ASCII only, the Kelvin sign is a letter whose
lower case is `k`, and a candidate an engine wrongly leaves out is a wrong answer nobody would see.

**The page.**
- `fields` are the entity's `string` fields to look in, all of them when absent.
- `limit` is 1 to 1000. `max_examined`, 1 to 1,000,000 and 100,000 when absent, is the most rows
  one call checks.
- `after` is a position in key order, exactly as for a scan.
- The call stops when the page holds `limit` rows or `max_examined` rows have been checked. The
  next position is the key of the last row checked when anything is left after it, and absent
  only when nothing is. A page cut short by the bound has fewer rows than the limit and still a
  position: a short page is not the last page.
- A search reads the group's source, always (§8).

**Refused before any engine is asked:**
- a query with no token;
- `fields` empty, not a list, or naming a field the entity does not declare or one whose type is
  not `string`;
- an entity with no `string` field;
- `limit` or `max_examined` outside its range, and `after` that is not exactly the key.

**Telemetry.** One `search` shape per entity that has a `string` field, with no fields (§6). The
window reports the rows the calls examined and the fields they looked in (§6a). The text of a query
is never recorded.

**Which number moves: neither.** The IR is unchanged, so `contract-version.txt` stays. A map means
what it meant: a library that predates the kind refuses a routing entry for a shape it does not
enumerate, and one that knows the kind refuses the same entry (§8). The only vector files that
changed are `shapes.json` in `model/002`-`004`, and only by the `search` shapes they gained. Every
existing identifier is unchanged.

`search/001`-`014` pin the rule. A library runs them without an engine, from `case.json`: a
`tokens` case gives the tokens of a text, and a `match` case gives the folded, sorted, distinct
tokens of a query and whether a row matches it in the chosen fields, or the refusal of a query
without a token.

## 7m. Elasticsearch: an index per entity, a document per row

Dialect `elasticsearch`. A group placed there is held whole: writes, reads by key, bounded scans,
exact counts and searches (§7l), with an index of its own supplying a search's candidates. It has
no transactions. It has write generations (below), so the local operator copies a group onto it and
off it as on the SQL engines.

**Column types.** A layout's column type is the Elasticsearch type, followed by `/` and the neutral
type when the native type alone does not say how to read the value back.

| Neutral | Column type | Kept as |
|---|---|---|
| `bool` | `boolean` | `true` or `false` |
| `int32`, `int64` | `integer`, `long` | the integer |
| `float32` | `float` | the nearest float32, as a number; NaN, infinity and a value past the largest float32 are refused |
| `float64` | `double` | the number; NaN and infinity are refused |
| `string` | `keyword` | the text exactly as written, at most 32,766 UTF-8 bytes; a lone surrogate is refused |
| `uuid` | `keyword/uuid` | lowercase canonical text |
| `date` | `date` | `YYYY-MM-DD`, mapped with `"format": "strict_date"` |
| `timestamp`, `timestamptz` | `long/timestamp`, `long/timestamptz` | microseconds since the epoch; a naive value counted as UTC |
| `decimal(p,s)`, `p ≤ 18` | `long/decimal(p,s)` | the value times `10^s`, refused rather than rounded |

A `float` field is indexed as a float32 and its `_source` is returned as written, so the library
writes the float32 (`documents/009`, `010`): the value a filter compares is then the value a read
returns, as from PostgreSQL's `real` and ClickHouse's `Float32`. A decimal is scaled with integer
arithmetic: a caller's decimal context, which rounds, has no say (`decimal.getcontext()` in Python).

`bytes`, `json` and a decimal of more than eighteen digits have no column type, so a group with one
cannot be laid out here (`can_store`). An entity's index name is its table name, which has to be a
valid index name - lowercase, none of `\ / * ? " < > | , #`, space or `:`, not starting with `-`,
`_` or `+`, at most 255 bytes - or the layout is refused. No layout here carries a key order, a
partition or an index: every field is indexed already.

**The mapping** (`schema/019`, `020`). One statement per entity, in code point order of the entity
name: the canonical JSON (§1) of `{"index": name, "mappings": m}`, where `m` is

- `"dynamic": "strict"`;
- `"_meta": {"sde": {"entity": entity, "key": [the key in declared order]}}`;
- `"properties"`: each column as `{"type": native}`, with `"format": "strict_date"` on a date and
  `"meta": {"sde_type": neutral}` where the column type has one; and, when the entity has a
  `keyword` column, `"__sde_tokens": {"properties": {column: {"type": "keyword"}}}` for each.

`_meta.sde` may carry one key more, the index's mark (§7r): `stage`, the creation marker of the
staging that created the index, `sde.stage2.<project id>.<stage id>.<16 hex digits>.<16 hex
digits>` - or, from a staging of an earlier release, `sde.stage1.<project id>.<stage id>.<16 hex
digits>` - written in the request that creates it; `copy`, the mark of a copy `prepare_schema`
created; or `source`, the mark a cutover writes in place of either. A reader accepts one of those
keys in its form beside the rendered mapping, and anything else under `_meta.sde` is a mapping this
library would not create.

A key column of a float type is refused - an `_id` needs exact bytes - as are a column whose name is
empty, contains a dot or starts with `__sde_`, and a column type outside the table above. Creating
an index that exists is the `IF NOT EXISTS` of the other dialects: the adapter then compares the
existing mapping with this one and refuses a difference, because Elasticsearch changes no field in
place. The comparison is of the whole mapping, as values, every time an adapter first reads an
index - not of each field's type alone. A `normalizer`, a `null_value`, an `ignore_above`, a token
field mapped as `text` or a disabled `_source` would each change an answer while every type still
matched; and an index whose `_meta` names another entity is another entity's.

**A document** (`documents/`). Its `_source` holds every column of the index - `null` where the row
has none - as the table above keeps it, and `__sde_tokens` holds, for each `keyword` column with a
value, its tokens by §7l: distinct, in code point order. A token is one term, so a token longer than
32,766 UTF-8 bytes is refused before anything is sent, although its text may be shorter: NFC and the
fold can lengthen a text (`documents/011`). Its `_id` is the SHA-256, in lowercase hexadecimal, of
its key values as stored, in declared key order, each framed as

```text
tag (one byte) || length (four bytes, big-endian) || payload
s: the UTF-8 of a text exactly as stored
i: the decimal digits of an integer, after a `-` when it is negative (an instant before 1970)
b: true or false
```

Not the canonical encoding: §1 normalises text to NFC, and two keys that differ only in how an
accent is composed are two rows in every other engine, so they are two documents here
(`documents/003`, `004`, and `012` for a negative key). A second save of a key replaces the first
(`newest_wins`).

**Reads.** By key: the document under its `_id`, checked to hold that key. A page: a `bool` filter
of `term` for equality, `must_not exists` for null and `range` for a bound, sorted by the plan's
order with `"missing": "_last"`. The position of a page is a filter, not `search_after`, built as
the SQL dialects build theirs: for each order column with a value, equality on the columns before
it and, on it, beyond the value or null. So the engine's own sort values never stand in for a
value. A count is `_count` over the same filter. A search adds, for each query token, a `term` on
the token field of some chosen field. No other text predicate is ever sent, so no analyzer of the
engine's is in any answer. Summaries are refused: Elasticsearch aggregates in double precision.

A bound on a decimal column is a question about the column, not a value to store: with more
fractional digits than the scale, `>= v` and `< v` both become their bound at the ceiling of
`v × 10^s` - `>= 0.005` on a scale of 2 is `>= 0.01` - and an equality matches nothing. A bound whose
`v × 10^s` is at least `10^p` in magnitude becomes `±10^p`, past every value the column holds, and
an equality with it matches nothing. That is what PostgreSQL and ClickHouse answer, where it was a
refusal.

Every search is sent with `allow_partial_search_results=false`, and an answer with `"timed_out":
true` or a failed shard is refused, a count's too. A page missing a shard's rows would move the
position past them for good, and a count would not be exact.

**Writes** return once a search and a scan can see them (`refresh=wait_for`), which waits for the
index's refresh, a second by default. A read by key sees a write at once. A batch is one `_bulk`
request and is not atomic: on a refusal, the error says how many documents were written and how
many refused, and never which values. A refused single write names the engine's error type, never
its reason, which can quote the document's value.

**Write generations.** A group on Elasticsearch carries a generation like a group on any other
engine with fences (§7d), and a contract-6 map that leaves it out is refused, as §7k says of every
engine that has them. Its fence is the protocol of `write-fences.md` in the index's final pipeline,
with a write block as the drain. The generation is a `long` field beside the layout's, written into
every document and returned in no row. It is no part of the `_id` (`documents/014`), and the whole
mapping a reader compares may have exactly that one field more.

**A copy between engines.** A migration reads in key order, a key never null, with the position as
a filter as a page's is, in searches of a thousand documents. A row read for a copy carries its
generation, as `SELECT *` does in SQL. A copy is a `_bulk` of `create` actions, visible to a search
on return (`refresh=true`). A document already there is refused with 409 and kept, so a chunk
copied twice changes nothing: `ON CONFLICT DO NOTHING`, not an overwrite. A barrier's drain refreshes
the index (`write-fences.md`), because a copy and a comparison read by searching.

**The bookkeeping** is two indexes, read before anything creates them, so a login that only reads
and writes them needs no `create_index`. An index of either name with another mapping is refused:
- `sde_map_state`: `dynamic: strict`, `map_version` a `long`, `model_version` a `keyword`, a document
  per map version applied, the watermark the largest;
- `sde_backfill_state`: `dynamic: strict`, `materialization` and `entity` as `keyword`, `rows_copied`
  a `long`, a document per chunk copied, the marker the largest for its copy and entity.

Neither has a column the engine fills by default, so neither keeps `seen_at` or `at`. An index is
cluster-wide, so the cluster is the namespace the SQL engines' database is: one stream of maps per
cluster, and a copy's marker named by its materialization id across the cluster. The control plane
names every staged copy afresh (`stage-<id>`), and a hand-written map that reuses an id for a new
copy resumes from the old marker - which the cutover's repair, rebuilding the copy whole, does not
depend on.

**The size** of an index is its primary shards' store, read from `_stats` with `ignore_unavailable`:
an index that does not exist is absent from the answer rather than a zero, and an alias is never
measured under its name. A size that came back from fewer primary shards than the index's
`number_of_shards` is refused, because an unassigned primary counts as neither a success nor a
failure in `_shards`. Its secondary index bytes are 0, because an index keeps none beside its
store, so a window's `index_to_table_ratio` is a measured 0. The read takes the index privilege
`monitor` ([`runtime-roles.md`](runtime-roles.md)); without it the size is unknown, `refused`.

**Which number moves: neither.** No IR and no map contains a mapping or a document; `schema/019`,
`020` and `documents/` are new, and no existing vector changed. The second review's `documents/009`
to `013` changed no earlier case either.

## 7n. The orderbook engine's DSN

A deployment keeps its connections in environment variables, and the orderbook engine's is one line:

```text
orderbook://[identity:secret@]host:port[/][?name=value[&name=value...]]
```

Every library reads it by the grammar below and by no URL parser, rule by rule in this order, and
refuses it with `EngineError` at the first rule it breaks (`dsn/`). Until 31 October 2026 each
library read it with its language's URL parser, and those disagree exactly where a DSN is written
by hand. WHATWG's turns the host `0x7f.1` into `127.0.0.1`, which a TLS check then compares with the
certificate in place of the name the DSN gave. Python's `float()` reads `timeout=1_0` as ten seconds
and `timeout=inf` as forever, which no socket can wait (findings 29 and 32 of the C++ port). A
refusal names the part that is wrong and never repeats the DSN, which carries the secret: it may
quote a parameter's name as written, never a value.

1. **Printable ASCII.** Every character is one of `!` to `~`, U+0021 to U+007E. A space, a control
   character and a character beyond ASCII are written percent-encoded, as in any URL, and a
   trailing newline read from a file is refused rather than trimmed.
2. **The scheme.** The DSN starts with `orderbook://`, in any ASCII case.
3. **No fragment.** No `#` anywhere: one in a secret is written `%23`.
4. **The parts.** The authority runs from after `//` to the first `/` or `?`, the path from that
   `/` to the first `?`, and the query from the first `?` to the end.
5. **The credentials.** When the authority holds an `@`, what comes before its last `@` is
   `identity:secret`, split at the first `:`, and both halves are non-empty. Each is
   percent-decoded: `%` and two hexadecimal digits, in either case, is a byte, a `%` without them is
   refused, and the bytes have to be UTF-8. The identity is 1 to 64 characters of
   `[A-Za-z0-9_.:-]`, the identities the server's `--auth-secret-file` takes; a `:` in it is written
   `%3A`. The secret may be any text. It answers the server's challenge and is never sent.
6. **The host.** Either an IPv6 address in brackets, by RFC 3986's `IPv6address`: groups of one to
   four hexadecimal digits, at most one `::`, an IPv4 address of decimal octets without leading
   zeros allowed in the last 32 bits, and no zone. Or a name of `A`-`Z`, `a`-`z`, `0`-`9`, `.`, `-`
   and `_`. Either is kept in lower case and otherwise as written, without IPv4 normalisation, IDNA
   or compression. A library connects to the name the DSN gives, and a TLS check compares the
   certificate with that name.
7. **The port.** A `:` after the host, then decimal digits with a value from 1 to 65535. Leading
   zeros are allowed.
8. **The path.** Nothing, or `/` alone. Local mode takes a data directory, never a DSN.
9. **The parameters, left to right.** The query is split at `&` and an empty piece is skipped. A
   piece is `name=value`, split at its first `=`; a piece without one has an empty value. Name and
   value are decoded as in rule 5, after `+` is read as a space, as a form is. For each piece in
   turn:
   - a name that does not decode is refused, quoted as written;
   - a name other than `tls`, `ca`, `verify` and `timeout` is refused, quoted as written;
   - a name given twice is refused;
   - a value that does not decode is refused;
   - `tls` and `verify` are `on` or `off`, exactly;
   - `ca` names a file: it is not empty and holds no U+0000;
   - `timeout` is a number of seconds in decimal digits, with or without a fraction after one `.`,
     whose nearest double is from 0.001 to 2147483.647 inclusive: the range in which every library's
     socket waits as long as it is asked, and no less. `inf`, `1e3`, `.5`, `5.`, `1_0`, a sign and a
     digit beyond ASCII are refused.
10. **Settings that would do nothing**, refused in this order: `ca` without `tls=on`, `verify=off`
    without `tls=on`, and `ca` with `verify=off`, a trust anchor nothing consults.

What the DSN leaves out is the default: no credentials, `tls=off`, `verify=on`, no CA file, and 10
seconds. Whether an engine may then connect in plaintext is not the grammar's question: every
library's adapter refuses, when it is constructed, a DSN to a host other than the loopback that does
not say `tls` at all ([engine connections](engine-connections.md#plaintext-only-when-the-dsn-says-so)).
The vectors below read what a DSN says, remote hosts without `tls` included, and they still do.

A library that also takes a connection field by field holds the fields to the same rules: an
identity of the server's characters, a timeout in the same range, and the same three settings that
would do nothing. Whether a library reads the CA file when the engine is constructed or when it
connects is its own choice. Either way, a file it cannot read is refused before anything is sent.

**The vectors** (`dsn/`). Each `case.json` gives a DSN and either what it says - `host`, `port`,
`identity`, `secret`, `tls`, `ca`, `verify` and `timeout`, with `null` for what it does not say - or
`refused`: a literal substring of the refusal and, where the DSN has a secret, that secret, which the
refusal must not contain. A timeout is compared as the double it is.

**Which number moves: neither.** No IR and no map carries a DSN. `dsn/` is new, and no other vector
changed.

## 7o. An answer without an error is the whole answer

A count, a page of a scan, a row read back and the comparison of two copies all take an engine's
answer without an error for the whole answer. Where an engine can hand back part of one and say
nothing, a library makes that an error, in every implementation.

**ClickHouse.** A login's settings can end an answer early without an error: a limit reached under
an overflow mode of `break`, and a profile's own `limit`, `offset` or `additional_result_filter`.
Every statement a library sends, a write's too, carries these settings:

| Setting | Value |
|---|---|
| `distinct_overflow_mode`, `group_by_overflow_mode`, `join_overflow_mode`, `read_overflow_mode`, `read_overflow_mode_leaf`, `result_overflow_mode`, `set_overflow_mode`, `sort_overflow_mode`, `timeout_overflow_mode`, `timeout_overflow_mode_leaf`, `transfer_overflow_mode` | `throw` |
| `limit`, `offset` | `0` |
| `additional_table_filters` | `{}` |
| `additional_result_filter` | empty |

A limit is then the server's error. A login that may not send a setting and whose own value is
another is refused by the server, by the setting's name (codes 164 and 452), and the library says
so when it connects; one whose own value is the one above is accepted, a read-only login included.
The eleven modes are every `*overflow_mode*` setting of ClickHouse 24.8 and 26.9, which a test of
each library holds to the server it runs against.

Three more answers are errors:
- **A `count()` answered no row at all.** An empty table counts as one row holding 0.
- **An answer that carries the server's error after its first rows.** A statement can fail once
  the status has been sent. Under `FORMAT JSON` ClickHouse 24.8 then answers HTTP 200 with a valid
  document, its rows so far in `data` and an `exception` member beside them; a library that reads
  JSON refuses a document with that member, and one that ends in the error's text instead.
- **An answer the server stops sending.** ClickHouse 26.9 cuts the body in the same case. The read
  fails; what had arrived is not returned.

**Elasticsearch** has its part of this rule in §7m: `allow_partial_search_results=false`, and a
timed-out answer or a failed shard refused. **PostgreSQL** ends a statement it cannot finish with an
error. What narrows a read there without one is a row-level security policy, which is a property
of a login and of an operator's choice of tables, and outside this contract
([`local-cutover.md`](local-cutover.md)).

Measured in [`qualification/whole-answers`](qualification/whole-answers/README.md).

## 7p. Signed generation-advance packet

[A generation advance](generation-advance.md) authorizes one change of one number: the exact signed
map in force and a next map that is the first with a newer version and one group's write generation
raised by exactly one. The group's source, maintained copies and `also_write`, every other group,
routing and every other top-level attribute are the same bytes in both. From then on a row of the
group that still carries an earlier generation has not been written through a library since, which
is the mark a later comparison can start from.

The envelope is `kind: "sde-advance"`, `protocol` 1, `advance_id`, `project_id`, `group`,
`pause_budget_ms`, `before`, `after` and `signature`, signed and fingerprinted as the other packets
are. Both maps are contract 4 or later with every layout written out. A group without a write
generation (§7k) cannot be advanced.

The three libraries load and validate the packet; `migration/201`-`230` pin three acceptances and a
refusal for each rule, each with the fragment of the message every library gives. Loading one
executes nothing, publishes no map and advances no watermark. The Python local operator executes
the advance, its recovery and its abandonment before the decision.

**Which number moves: neither.** The packet has a protocol of its own and no IR or map changed: a
library that predates it has no loader for it and reads every map as before.

## 7q. A map in a packet carries no `auto`

Every signed packet - cutover (§7g), staging (§7h), index build (§7j), generation advance (§7p) -
requires its maps to write every layout out, because an operator acts on the tables the maps name
and a derived layout is derived by whichever library loads the map. The rule is on the member, not
on its value: a layout that carries `auto` is refused, whatever `auto` says.

It used to be on the value, and that was not one rule. The three older loaders refused a layout
whose `auto` the loading library called true, and an empty array is true in JavaScript and is not
in Python: a map with `"auto": []` beside a layout written out was taken by the Python and C++
loaders and refused by the TypeScript ones (measured on the same signed packets, before the
change). `migration/224`, `225` and `231`-`236` hold the rule for each packet with the value the
languages disagreed on, `[]`, and one they agreed on, `false`.

**Which number moves: neither.** A refusal was tightened and none was dropped (§11): a map with an
`auto` member that is not `true` was never one a control plane wrote, and for the value the
libraries disagreed on, one of the three refused the packet already.

## 7r. A copy's table carries its creator's mark

A copy is the table the library and the operator write to beside a group's source: an application
writes each row to it, a backfill and a settle write over its rows, a cutover repairs it or empties
and refills it, and an erasure deletes from it. A map names that table, and a map is the control
plane's word. So a table is a copy because the library created it as one and marked it, not because
a map names it: a map naming a copy like a table the client already has, of the same shape - another
group's, or one outside SDE - would otherwise have that table written over.

**The mark.** `prepare_schema` writes, on each table of a copy of a group that carries a write
generation (§7d), in the statement that creates the table:

```
sde.copy1.<project_id>.<sha256(group)[:16]>.<sha256(table)[:16]>
```

`project_id` is the locally configured project (§7d), the group is the colocation group's name, and
each digest is of the name's UTF-8 bytes, in lowercase hexadecimal. Where it is written:

| Engine | Where | How |
|---|---|---|
| PostgreSQL | the table's comment | `CREATE TABLE …` and `COMMENT ON TABLE … IS '<mark>'` in one transaction |
| ClickHouse | the table's comment | `CREATE TABLE … COMMENT '<mark>'` |
| Elasticsearch | `mappings._meta.sde.copy` | in the `PUT /<index>` that creates the index |

A staging (§7h) marks the copy it creates
`sde.stage2.<project_id>.<stage_id>.<sha256(group)[:16]>.<sha256(table)[:16]>` and names it
`sde_m_<stage_id>_<NNNNNN>`; that mark makes the table a copy too. A staging of an earlier release
wrote `sde.stage1.<project_id>.<stage_id>.<sha256(table)[:16]>`, without the group.

**After a cutover.** A copy's mark says the library created the table as a copy, and left on a
table a cutover made the source it would go on saying so: a later map could name that table, which
now holds the application's rows, as a copy again, and the operator would empty or refill it. So the
cutover that makes a copy the source writes, after its decision and before it publishes the map,
in place of the copy's or the staging's mark,

```
sde.source1.<project_id>.<sha256(group)[:16]>.<sha256(table)[:16]>
```

It is written in PostgreSQL with `COMMENT ON TABLE`, in ClickHouse with `ALTER TABLE … MODIFY
COMMENT`, and in Elasticsearch as `mappings._meta.sde.source`, the rest of `_meta.sde` kept as it
was. A table that carries a source's mark is never taken for a copy. A library reading an
Elasticsearch index's mapping accepts `_meta.sde.source` of that form beside the entity and the key.

**Whose it is.** A table is a copy of group G in project P when its mark is the `copy1` mark of P, G
and its name; the `stage2` mark of P, the stage in its name, G and its name; or the `stage1` mark of
P, the stage in its name, and its name, which names no group. The operator, which keeps each staging
it completed, also checks that the stage was for G. A copy's or a staging's mark - `copy1`,
`stage1` or `stage2`, of any project and group - is never taken on a source.

**What each side does.**

- `prepare_schema` creates a copy's table without `IF NOT EXISTS`, with its mark. A table of the
  name that carries the copy's mark is taken, as on a second run; one without it, or with another
  mark, is refused, with `MigrationRefused` and `is not one this library created for it`, before any
  statement writes to it - its write generation (§7c) included. A source is taken as before.
- The operator reads the mark of each copy table before a backfill, a settle, a cutover and an
  erasure write to it, and refuses the same way. It also looks up, once a command and once a
  binding, the table every name of the map reaches through the binding of its engine, and refuses
  a copy that another name reaches: two engine names bound to one database, or an Elasticsearch
  alias, name one table twice where `load_map` sees two. An erasure, which deletes from sources
  too, refuses a source's table another name reaches - another group's, or another entity's of its
  own group - the same way, before anything is deleted.
- A copy provisioned before this section existed carries no mark and is refused; it is made
  again. A mark is never written on an existing table: it would say the library created what a map
  merely named, and the name is the one thing in a map a library cannot check.
- From contract 4 a map that names a copy's table for anything else too - another group's source
  or copy - is refused when it loads (§7, `errors/151`). The mark cannot refuse it: the table is
  this project's, and one of the two namings is its own.
- **A session reads the marks of its map's tables when it opens.** A session of a map with write
  generations - and its `ensure_schema` - reads every table of its groups with a write generation
  through the binding of its engine (`table_facts`: each name's table as the session's statements
  reach it, by identity, and the mark it carries; one look-up of the catalogue a binding in
  PostgreSQL and ClickHouse, two requests a name in Elasticsearch; a name the adapter gives no
  answer for reaches no table), and refuses before it writes, with `MigrationRefused`: a copy's
  table without its own mark (`is not one this library created for it`); a source's table with a
  copy's mark (`carries a copy's mark`) or a staging's (`carries a staging's mark`): a copy becomes
  the source only through a cutover, which writes a source's mark in its place; and a copy's or a
  source's table another
  name of the map reaches - another group's, or another entity's of its own group (`two names of
  the map reach this one`: two groups' sources of one table would take both groups' rows, and an
  erasure of one subject would delete the other's). Groups in name order, materialisations in
  document order, entities in name order; the marks before the names. `prepare_schema` refuses the
  same: before its first statement for the sources already there, and after its last for every
  table, the copies where it created them - before it, a copy's name may reach a table of a later
  schema of the search path, where the copy is not created. `sde.backfill` writes through a session
  only, so only to copies its session read; another view of a map is refused. A copy on an engine
  whose adapter cannot read marks is refused; a source there is taken, as sources are, and is not
  held to the rule of names. A PostgreSQL table's identity is the server's system identifier, the
  start of its postmaster, the database and the table: two servers cloned from one data directory
  share the identifier and hand out object ids from one counter.
- **A source an earlier cutover left with a staging's mark.** A cutover of an operator before this
  section left the staging's mark (`stage1`) on the staged copy it made the source, and a session
  refuses that source: it cannot tell it from a staged copy a forged map names as one. The
  operator's `mark-sources` writes the source's mark on each source of the map in force that
  carries a `stage1` mark exactly as the stage in it writes it, where the project's records hold
  that stage completed for the group the map gives the table to and a cutover of that group
  completed with success. It reads the table's identity again before it writes - and leaves a
  table in a ClickHouse database that is not Atomic, which has none to read - and asks nothing else
  of the table that a cutover asks: a mark moves no row and no authority. Every other source of a
  group with a write generation that carries a copy's or a staging's mark is left as it is and
  named, with the reason, as is each binding of those groups the operator is not bound to; the
  command exits 1 while one is.
- What is not closed yet:
  - A `stage1` mark names no group, so a session and `prepare_schema` take it on a table of a staged
    copy's name for any group, where the operator checks the stage's group in its own records. A
    staging of this release writes `stage2`.
  - A source's mark of another group is taken: a group renamed in the model keeps its source.
  - A source no other name of the map reaches, without a copy's or a staging's mark, is taken as
    the map names it - a table of the client's from before SDE is one - so a map naming as a group's
    source a table the client keeps for something else, of the group's shape, reaches it.
  - A mark says who created a table to a reader who trusts the engine's own rights over it. In
    PostgreSQL a comment needs the table's owner, and in ClickHouse the right to alter it; in
    Elasticsearch a key that may write documents to an index may also update its mapping, `_meta`
    included, so there the application's own key can write any mark.
- **A map below contract 4 is refused where a project is configured.** Such a map carries no
  project and no write generation, so neither a fence nor a mark applies to it: a session, its
  `ensure_schema`, `prepare_schema` and `sde.departure` with a project configured refuse it with
  `MigrationRefused` (`carries no project and no write generation`) before any schema, fence, mark,
  watermark or data statement - an adapter that connects when it is constructed has asked its own
  settings by then - and so does `sde.backfill`, which writes through a session. Without a project
  such a map is taken as it always was. The operator takes no map below contract 4, and the
  verification protocol (§7b), which binds a locally configured project, runs on contract 4 or later
  (`migration/022` to `045`, but `030`). Vector: `migration/237`.

Vectors: `schema/024` pins, for each dialect, the statements that create a copy's tables with their
marks - the mark included, so its computation is held with them - and a case of the schema family
carries the project and group of the copy in `copy`. `marks/001` pins where each mark is taken: as a
group's copy in a project, and on a source.
