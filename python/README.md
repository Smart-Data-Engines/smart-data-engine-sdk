# sde — Smart Data Engine client library for Python

Declare your data model. We decide which database engine each part of it lives in, how it is laid out
there, and when it should move — and move it while your application keeps running.

Your code never names a table or an engine. That absence is the point: it is what lets the physical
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

## What you declare, and what you do not

You declare entities, relations, and four invariants. Everything else about storage is ours to
decide.

The four exist because no amount of watching traffic reveals them:

| Declaration | Why traffic cannot tell us |
|---|---|
| `atomic_with` | that two entities must commit together is a business rule, not a pattern |
| `residency` | where data may legally live is not visible in a query |
| `pii` | which column is personal data determines retention and what may be denormalised |
| `cost_ceiling` | your budget is not in your workload |

Anything beyond those four and the list of engines you have available would be us handing work back
to you, which is the opposite of what this is for.

## Where your data goes

**Native connections.** The library looks up the destination locally in `routing.py`.
With a valid placement map, the native adapters can read and write through your database
connections while the controller is offline.

**Hosted API connections.** An adapter that sends records to an HTTPS service depends
on that service and its authorization checks. An API key grants access to the API.
Keep it in the application backend.

**SDK telemetry.** The library aggregates operation shapes and counts locally. It leaves
row values out of the telemetry window. Hosting providers can separately measure resource
use on their own servers.

## It works without an account

You can load a hand-written placement map locally. Your database still controls access
to its records.

```python
placement = sde.load_map(json.load(open("placement.json")), model=model)
```

An unsigned map is valid. A *signed* map with no key to verify it is not, because a signature is a
claim that it came from us and an unverifiable claim is worse than no claim. This mode is supported
and tested, not tolerated — it is also the honest answer to what happens if you stop paying us.

## Install

```bash
pip install smart-data-engine-sdk              # core, no dependencies at all
pip install 'smart-data-engine-sdk[signed]'    # verify maps we signed
pip install 'smart-data-engine-sdk[postgres]'  # PostgreSQL engine driver
```

The core has no runtime dependencies. This library goes into your application, so every dependency
would be one you inherit and a version conflict you might have to resolve.

**The distribution is `smart-data-engine-sdk` and the import is `sde`, and neither half of that is a
preference.** `sde` alone is taken on PyPI by somebody else, and renaming the import to a
squatting-adjacent misspelling is worse for you than a distribution name that differs from it. The
obvious distribution name, `smart-data-engine`, is *refused by PyPI*: it answers 400, "the name is
too similar to an existing project". The project is `smartdata-engine`, registered by somebody else
with zero releases — PyPI compares names after stripping `._-` and folding `l`/`i` to `1` and `o` to
`0`, and both reduce to `smartdataeng1ne`. The suffix changes the reduction, and it matches the
repository name, which is the consistency worth having regardless.

Published to PyPI on 12 September 2026. Until then this section was the one instruction in this
repository that was knowingly untrue, and it carried a warning saying so; the warning is gone because
the commands work.

## Conformance

Everything in `canonical.py`, `model.py`, `shapes.py` and `routing.py` implements a cross-language
contract, pinned by vectors in `../conformance/vectors`. The Python, TypeScript, Java and Rust
libraries run the same vectors in their own test runners, so a divergence is a red test for whoever
caused it rather than an operation written to the wrong engine in production.

If you are porting this to another language, `docs/format-contract.md` is meant to be sufficient on
its own. If it is not, that is a bug in the document.

## Licence

Apache-2.0.

## Bound migration verification

Managed cutover uses a `VerificationRequest` from the controller. Configure `Session(...,
project_id=...)` from your local enrollment manifest, load the request with
`VerificationRequest.from_record`, and pass it to `verify(..., request=request)`. The returned
`as_record()` includes the request and counts, while row-level differences remain local.
See [the request protocol](../docs/format-contract.md#7b-verification-requests-and-bound-reports).
Loaded placement maps are immutable; load a new document when their layout or routing changes.

Batch operations: [logical bulk writes](../docs/bulk-writes.md) document `save_many` / `saveMany`,
bounds, source/copy ordering and uncertain outcomes.

[Logical reads and exact summaries](../docs/logical-reads.md) cover scan, count and summarize,
including portable keyset pages, typed values and explicit failure semantics.

## Local Weather starter

The [Weather starter](https://github.com/Smart-Data-Engines/smart-data-engine-sdk/blob/main/docs/weather-starter.md)
is part of this package, as the `sde-weather` command. It exercises logical operations with
restricted runtime credentials, and it includes local setup, telemetry, operator handoffs and an
ownership-checked reset.

Engine credentials and verified TLS configuration: [connection guide](../docs/engine-connections.md).
