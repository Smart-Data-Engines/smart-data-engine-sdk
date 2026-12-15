# Session opening with one catalogue read per binding

Opening a session checks the schema and write generation of each table on the map.
The built-in PostgreSQL and ClickHouse adapters can fetch metadata for multiple
tables in a single pass per binding. They still validate each table. The measurements
below count the client statements for the entire session open and close.

For **200 groups on one binding**, the Python client issued **8 statements on
PostgreSQL** (previously 2,402) and **5 on ClickHouse** (previously 2,002).
The new counts held at 1, 10 and 200 groups on both hosts. Opening larger maps
still takes longer because the client has more metadata to read and validate.

## Workload and scope

Each group has a source and a copy on the same binding, with a write generation
under format contract 4. Each table contains a key, a value and a timestamp.
PostgreSQL resolves the declared `timestamptz` against the type spelling in the
catalogue. The new implementation reuses that comparison across tables during
one check. These maps have no ClickHouse data-skipping indexes. Other type
combinations, indexes and extra bindings can change the statement count.

We used the same [Python driver script](measure_open.py) for all three variants.

* **before** uses `c7c6683da28d696062c4dfc4e8653734b41b6424`.
* **after** uses `3de78dd94883da586770ee289b81ea9b0b499135`.
* **control** uses the second revision through a wrapper that hides the catalogue
  method. The client must fall back to checking each table individually. All
  control counts matched the first revision.

Each invocation prepares its own schema, warms up with one open and then times
five calls to `Session(...).close()` on the existing operator connection.
Schema preparation and the warm-up are outside the timed interval. The script
counts calls to psycopg's `Cursor.execute` and to ClickHouse Connect's `query`
and `command` methods. CPU is process time in the Python client. It excludes
the database server. Wall time includes the client waiting for the server.

For each engine and size we ran **before, after, control** twice in that order.
Each row reports the minimum and maximum across ten calls, rounded to 0.1 ms.
The two hosts ran separate series on 15 December 2026 with dedicated local
PostgreSQL 16.15 and ClickHouse 26.9.12.8 processes over loopback. Each host
had four vCPUs. A five-second idle check preceded setup and another preceded
the series. Compare variants within one host. The runtime versions and processors
differ across hosts.

| Architecture | EC2 type | OS | Python | psycopg | ClickHouse Connect |
| --- | --- | --- | --- | --- | --- |
| aarch64 | m9g.xlarge | Amazon Linux 2023 | 3.13.15 | 3.3.10 | 1.14.0 |
| x86_64 | m8a.xlarge | Ubuntu 26.04 | 3.14.4 | 3.3.10 | 1.14.0 |

## Observations

At 200 groups the ClickHouse checks took 74.0–76.1 ms on Arm and 57.9–59.3 ms
on x86. The slowest of the new opens took less time than the fastest baseline
on each host at this size, for both engines. With a single group the PostgreSQL
ranges overlap. The lower statement count alone does not guarantee a shorter
open for every map.

### aarch64

| Engine | Groups | Method | Statements per open | Wall time (ms) | Client CPU (ms) |
| --- | ---: | --- | ---: | ---: | ---: |
| PostgreSQL | 1 | before | 14 | 1.5–2.2 | 0.4–0.5 |
| PostgreSQL | 1 | after | 8 | 1.4–1.9 | 0.4–0.6 |
| PostgreSQL | 1 | control | 14 | 1.5–2.5 | 0.4–0.6 |
| PostgreSQL | 10 | before | 122 | 9.0–10.2 | 3.2–3.9 |
| PostgreSQL | 10 | after | 8 | 4.5–5.1 | 1.5–1.6 |
| PostgreSQL | 10 | control | 122 | 8.7–9.7 | 3.3–4.0 |
| PostgreSQL | 200 | before | 2402 | 175.4–250.0 | 69.3–71.5 |
| PostgreSQL | 200 | after | 8 | 87.0–119.9 | 46.2–47.9 |
| PostgreSQL | 200 | control | 2402 | 245.6–252.5 | 68.7–71.6 |
| ClickHouse | 1 | before | 12 | 13.4–13.9 | 4.4–4.6 |
| ClickHouse | 1 | after | 5 | 6.1–6.4 | 2.1–2.3 |
| ClickHouse | 1 | control | 12 | 13.5–13.9 | 4.5–4.6 |
| ClickHouse | 10 | before | 102 | 114.3–118.0 | 36.9–39.3 |
| ClickHouse | 10 | after | 5 | 9.2–9.6 | 3.5–4.0 |
| ClickHouse | 10 | control | 102 | 115.4–117.4 | 37.3–38.8 |
| ClickHouse | 200 | before | 2002 | 2472.8–2503.1 | 766.7–783.6 |
| ClickHouse | 200 | after | 5 | 74.0–76.1 | 35.1–36.5 |
| ClickHouse | 200 | control | 2002 | 2476.3–2496.7 | 764.9–779.7 |

### x86_64

| Engine | Groups | Method | Statements per open | Wall time (ms) | Client CPU (ms) |
| --- | ---: | --- | ---: | ---: | ---: |
| PostgreSQL | 1 | before | 14 | 1.5–2.3 | 0.5–0.6 |
| PostgreSQL | 1 | after | 8 | 1.5–1.7 | 0.4–0.5 |
| PostgreSQL | 1 | control | 14 | 1.5–2.4 | 0.5–0.6 |
| PostgreSQL | 10 | before | 122 | 7.7–8.5 | 3.3–3.7 |
| PostgreSQL | 10 | after | 8 | 3.6–3.8 | 1.4–1.5 |
| PostgreSQL | 10 | control | 122 | 7.4–8.5 | 3.4–3.9 |
| PostgreSQL | 200 | before | 2402 | 142.6–234.8 | 67.6–75.3 |
| PostgreSQL | 200 | after | 8 | 54.5–79.2 | 34.1–34.6 |
| PostgreSQL | 200 | control | 2402 | 230.1–239.2 | 69.4–76.3 |
| ClickHouse | 1 | before | 12 | 13.5–13.8 | 4.1–4.2 |
| ClickHouse | 1 | after | 5 | 6.1–6.2 | 1.9–2.1 |
| ClickHouse | 1 | control | 12 | 13.6–14.0 | 4.1–4.5 |
| ClickHouse | 10 | before | 102 | 114.8–116.2 | 33.8–35.0 |
| ClickHouse | 10 | after | 5 | 8.6–9.9 | 3.2–4.3 |
| ClickHouse | 10 | control | 102 | 114.7–117.8 | 33.7–35.6 |
| ClickHouse | 200 | before | 2002 | 2363.7–2378.2 | 679.8–689.0 |
| ClickHouse | 200 | after | 5 | 57.9–59.3 | 28.2–28.6 |
| ClickHouse | 200 | control | 2002 | 2368.0–2387.0 | 680.1–692.4 |

## Reproduce the checks

Run `sha256sum -c SHA256SUMS` and `python3 verify.py` in this directory.
The checker reads [all observations](observations.json), checks completeness,
order and statement counts, and reproduces both tables. The JSON retains
the change in host CPU ticks and steal ticks over each invocation.
Local paths and connection details are omitted.

To repeat a cell, use a checkout of the second revision for the test helpers
and one checkout per library revision. Use the same Python environment with
the `signed,postgres,clickhouse,dev` extras throughout. Set `SDE_POSTGRES_DSN`
and `SDE_CLICKHOUSE_DSN` for disposable test servers. The fixture creates
temporary logins and namespaces, so it needs an administrator on each test server.
Set `SDE_SDK_TREE` to the absolute path of the second checkout and `BASE` to the
first. Run the following from this directory, changing the engine and size for
each cell. Repeat the three commands in order for the second round.

```sh
PYTHONPATH="$BASE/python/src" SDE_MEASURE_BY_TABLE=0 python3 measure_open.py postgres 200 5
PYTHONPATH="$SDE_SDK_TREE/python/src" SDE_MEASURE_BY_TABLE=0 python3 measure_open.py postgres 200 5
PYTHONPATH="$SDE_SDK_TREE/python/src" SDE_MEASURE_BY_TABLE=1 python3 measure_open.py postgres 200 5
```

This timing record covers Python. The three libraries have independent live
tests for statement counts, failure handling and the order of refusals in
[Python](../../../python/tests/test_catalogue_read_live.py),
[TypeScript](../../../typescript/tests/catalogue-read.live.test.ts) and
[C++](../../../cpp/tests/live/test_catalogue_read.cpp).
