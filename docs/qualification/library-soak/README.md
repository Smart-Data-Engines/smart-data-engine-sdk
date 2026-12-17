# A day of SDK traffic through 71 database and network faults

**The 0.3.0 candidate passed this x86 run on 15–16 December 2026.** All
1,669,282 acknowledged writes were present with the expected values. Of the
23 writes that returned an error, 18 were also present. The remaining five
were absent. An application deciding whether to resend a write needs to
reconcile its outcome first.

Six application processes ran for 86,400.0002 seconds on the monotonic clock.
They completed 5,136,625 operations successfully. There were 174 operation
errors, all reported through the SDK error hierarchy. The schedule also
recorded 30,921 late slots skipped and 16,285 slots unavailable during
reconnection. Each of the 213 worker/fault observations met the 60-second
recovery criterion. The longest measured return **after a fault ended** was
233 ms. Some faults themselves lasted 45 seconds.

## What ran

The [source used to build the artifacts](https://github.com/Smart-Data-Engines/smart-data-engine-sdk/commit/f0f75b43d3e5f6772a4abcf91c61ebc51f302a2d)
differs from [the release candidate](https://github.com/Smart-Data-Engines/smart-data-engine-sdk/commit/d990add7c37e76efd2e0f87e662187cf39eb1247)
only under the three test directories. The day reused the wheel, npm package,
installed C++ libraries and consumer from the preceding short run. Their
SHA-256 digests are in [summary.json](summary.json). The digests identify
these builds. A registry build requires its own verification.

| Component | Configuration |
|---|---|
| Host | AMD EPYC 9R45, 4 vCPUs, about 15 GiB RAM, 100 GiB block volume, Ubuntu 26.04, kernel 7.0.0-1018-aws |
| Databases | Dedicated local PostgreSQL 16.15 and ClickHouse 26.9.12.8 processes behind loopback TCP proxies |
| Clients | Python 3.14.4, TypeScript on Node 22.22.1 and installed C++ libraries, one process per language per database |
| Authorization | Signed placement map, write generation and restricted application login for each engine |
| Schedule | One slot every 100 ms per process. Missed slots over one period late are skipped. The worker reconnects after an error and continues with subsequent slots. |

Each 20-slot PostgreSQL cycle schedules nine writes, nine key reads, a scan
and a count. Every third write number, starting at zero, is a transaction
with one order and two distinct fills. Each ClickHouse cycle schedules four
20-reading batches, fourteen key reads, one scan and one count. The unit
in the write results is an operation, including a transaction or batch as
one unit. After the workers stopped, the verification code used independent
database connections to regenerate expected values, check keys and compare
the rows. No partial transaction, partial batch or conflicting value was found.
The physical-copy check on ClickHouse covers copies still observable at
verification time. Merges may have happened earlier.

| Client | Engine | Acknowledged and present | Writes returning errors | Of those, present | Quiet RSS, hours 2 → 24 (KiB) | Limit (KiB) | Peak FDs | Largest p99 ratio |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| Python | PostgreSQL | 385,150 | 3 | 2 | 55,996 → 72,016 | 72,380 | 7 | 1.091 |
| TypeScript | PostgreSQL | 385,150 | 3 | 1 | 76,316 → 78,536 | 92,700 | 22 | 1.091 |
| C++ | PostgreSQL | 385,152 | 2 | 1 | 18,540 → 18,576 | 34,924 | 6 | 1.189 |
| Python | ClickHouse | 171,275 | 7 | 6 | 56,060 → 60,420 | 72,444 | 6 | 1.297 |
| TypeScript | ClickHouse | 171,277 | 4 | 4 | 88,354 → 97,876 | 104,738 | 22 | 1.189 |
| C++ | ClickHouse | 171,278 | 4 | 2 | 18,388 → 18,488 | 34,772 | 7 | 1.297 |

## Reading the results

The coordinator injected one fault every 20 minutes, leaving time after the
last fault. Each combination ran six times except the ClickHouse partition,
which ran five times. [faults.csv](faults.csv) has one row for each affected
worker at each fault. Its times are relative to the common schedule start,
with UTC clock readings alongside them. The 36 grouped ranges are in the
summary. A blank first error means there was none. A zero is an observed
delay rounded to milliseconds. The longest reported duration covers logged
errors and operations taking at least a second. Recovery uses the first
success after the last operation error, measured from the end of the fault
and floored at zero. A worker with no error scores zero.

| Fault | What happened in this run |
|---|---|
| Graceful restart | Every affected worker saw an engine error. The longest return was 233 ms. |
| Process crash and restart | Every affected worker saw an engine error. Acknowledged data survived the day. |
| Frozen server, 45 s | PostgreSQL calls waited about 45 s. ClickHouse calls in Python and C++ hit the receive inactivity bound around 15 s. TypeScript waited for the response. |
| Connection reset | PostgreSQL workers observed errors. On ClickHouse some resets fell between requests without an operation error. |
| Refused connections, 45 s | Each worker saw an operation error. Connection attempts that failed before an operation could start are counted separately as unavailable slots. |
| Stalled connections, then reset | PostgreSQL calls waited until the reset. ClickHouse recorded first errors around 15 s in Python and C++ and around 30 s in TypeScript. These timings describe this transport and server combination. |

See [connection settings](../../engine-connections.md) and
[failure semantics](../../failure-semantics.md). A query deadline and an
inactivity timeout have different effects. No SDK call here retried an
ambiguous write. The load generator managed reconnection.

The [hourly results](hourly.csv) group whole minute buckets by their start
hour. A bucket that overlaps a fault or the following two minutes is marked
as affected, even for the other engine. Duration and schedule delay are
separate histograms. Percentiles and maxima are upper bucket boundaries
with eight buckets per doubling. For each operation the drift check compares
the best quiet p99 of the last three qualifying hours against the second
hour. The limit is a factor of two. There were 50 skipped slots in quiet
minutes across the three PostgreSQL workers and none in the ClickHouse
workers. No operation error occurred in a quiet minute.

The [resource samples](resources.csv) cover the workload interval at roughly
ten-second intervals and immediately before faults. The descriptor check
compares the lowest settled count after each fault with the highest count
in the preceding quiet interval. All 213 comparisons passed. Median quiet
RSS may grow by the larger of 10% or 16 MiB. Python on PostgreSQL finished
only 364 KiB inside that limit. The largest late rise coincided with the
last refusal window. One passing run cannot establish a long-term memory
bound or explain the rise. These are stability observations at the stated
load, with no capacity or availability guarantee.

## Review and reproduction

The original coordinator exited successfully. Its summary was reproduced
from the original records before the two reporting fixes. The published
tables retain four first-error times rounded to zero and include 3,010
successes in the initial partial minute buckets. Workers opened these
buckets before the shared start and began serving operations at that start.
The fixes change only four grouped timing ranges and the first hour's
quiet statistics. The original totals, write verdicts, subsequent hours,
thresholds and overall result are unchanged.

[mutations.json](mutations.json) records the pre-run test of the harness.
All 26 adverse changes were detected. The baseline, neutral change and
restored source passed. The two reporting fixes have separate regression
tests in [test_soak_summary.py](../../../python/tests/test_soak_summary.py).
The public tables contain numeric measurements and verdicts. They omit
application values, connection settings, driver messages and machine identities.
The checks below reconcile the published tables, including all 1,152 hourly
rows, against the worker totals and the resource and fault criteria. They
cannot rerun the independent database reads after the databases are gone.

From the repository root with the development environment installed, run

```sh
(cd docs/qualification/library-soak && sha256sum -c SHA256SUMS)
cd python
.venv/bin/python -m pytest -q tests/test_soak_record.py tests/test_soak_summary.py
```

For a new measurement on an isolated Linux test host, use a fresh private
directory, PostgreSQL and ClickHouse server binaries and the Python, Node
and C++ build prerequisites. For new runs, the coordinator creates independent
random credentials for the two instances. The private ClickHouse instance
reads its password from the child process environment. The
[configuration](https://clickhouse.com/docs/operations/configuration-files)
omits it from preprocessed files. Keep process environments private and
start the server through the coordinator. This setup change came after the
recorded run. The client workload and acceptance criteria are unchanged.
Keep all runtime files private. A short rehearsal uses `--short` in place
of `--hours 24` and a separate run directory.

```sh
umask 077
export PYTHONPATH="$PWD/python/tests"
work=$(mktemp -d "$HOME/soak.XXXXXXXX")
python/.venv/bin/python -m qualification.soak_artifacts --out "$work/artifacts"
python/.venv/bin/python -m qualification.soak --run "$work/day" --hours 24 \
    --artifacts "$work/artifacts/artifacts.json" --period-ms 100 \
    --pg-bin /usr/lib/postgresql/16/bin --clickhouse /usr/bin/clickhouse
```
