# skewsplit

[![CI](https://github.com/Diafyx/skewsplit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Diafyx/skewsplit/actions/workflows/ci.yml?query=branch%3Amain)
[![Python 3.9 to 3.15](https://img.shields.io/badge/python-3.9%20to%203.15-3776ab)](#supported-versions)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/Diafyx/skewsplit/badge)](https://scorecard.dev/viewer/?uri=github.com/Diafyx/skewsplit)

skewsplit reads a database column's distribution and gives Spark balanced,
index-friendly partition predicates for its JDBC reader, together with a
report of the skew that remains.

> **Status: early development (pre-alpha).** The API can change in any 0.x
> release. The roadmap is in the
> [milestones](https://github.com/Diafyx/skewsplit/milestones).

## Benchmark

Reading a skewed table of 15,000,000 rows from PostgreSQL into Spark, in 16 partitions:

| Column | Method | Largest task | Slowest task | Whole read |
|--------|--------|-------------:|-------------:|-----------:|
| `customer_id` | default bounds | 83% of the rows | 11.9 s | 11.9 s |
| `customer_id` | hash-mod | 10% of the rows | 4.6 s | 15.3 s |
| `customer_id` | skewsplit statistics | 7% of the rows | 2.9 s | 12.0 s |
| `customer_id` | skewsplit sample | 7% of the rows | 3.0 s | 12.0 s |
| `created_at` | default bounds | 62% of the rows | 7.8 s | 13.8 s |
| `created_at` | hash-mod | 6% of the rows | 4.6 s | 18.7 s |
| `created_at` | skewsplit statistics | 7% of the rows | 2.9 s | 11.2 s |
| `created_at` | skewsplit sample | 6% of the rows | 2.7 s | 11.1 s |

![Each task's duration, by method](bench/tasks.svg)

Measured by [this run of the Bench workflow](https://github.com/Diafyx/skewsplit/actions/runs/45030759209); the setup and every number are in [bench/RESULTS.md](bench/RESULTS.md).

The table, the methods, and how to reproduce the run are in
[bench/README.md](bench/README.md). A nightly run compares skewsplit's slowest
task with this one.

## The problem

Spark's JDBC reader splits a table by `lowerBound`, `upperBound` and
`numPartitions` into ranges of equal *width*. Real columns are rarely uniform:
a few ranges get most of the rows, one task runs for an hour while the others
finish in seconds, and `NULL` rows end up in the first partition or are lost
to a hand-written filter. Spark's other option, a `predicates` list with one
`WHERE` clause per partition, avoids this, but someone has to write those
clauses.

## How it works

skewsplit writes those clauses. It:

- reads the column's statistics (for PostgreSQL, `pg_stats`: most common values
  and an equi-depth histogram), so planning does not scan the table, or, when
  they are missing or out of date, a sample of the table, which the database
  counts so that only one row per value reaches skewsplit, or, when accuracy
  matters more than planning time, exact quantiles of every row;
- plans ranges of roughly equal *row counts* that the database can answer from
  an index on the column, or, for a column of a type without a usable order,
  hash predicates, which read the whole table for every partition;
- gives `NULL` rows their own `col IS NULL` predicate, and gives a value that
  is too frequent to split its own `col = value` predicate, with a warning;
- reports the estimated skew of the plan, where the estimate came from and how
  fresh the statistics are;
- verifies a plan in one scan: every row is matched by exactly one predicate.

The predicates match every row exactly once whatever the data, even when the
statistics are wrong; only the balance depends on them.

**The output contains real values from the column**: split points and frequent
values. Treat plans, reports, generated code and logs like the data they
describe.

## Install

```sh
pip install "skewsplit[postgres]"
```

The `postgres` extra installs psycopg, which also needs libpq: add
`psycopg[binary]` if your system has none. Without the extra, skewsplit has no
dependencies and plans from a distribution you give it.

## Quick start

Plan a read of `public.orders` split on `customer_id`, from the column's
statistics:

```python
from skewsplit import postgres

plan = postgres.plan("host=db dbname=shop user=reader", "public.orders", "customer_id", 16)
print(plan.report)
df = spark.read.jdbc(url, "public.orders", predicates=plan.predicates, properties=properties)
```

Spark runs one task per predicate. `url` and `properties` are your JDBC URL and
connection properties, as for any `spark.read.jdbc`.

The planner itself needs no database. Here it plans 4 partitions for a column
with 100 NULL rows, the value 42 in 500 rows, the value 7 in 60, and 400 more
rows spread from 1 to 1000:

```python
>>> import skewsplit
>>> plan = skewsplit.plan(
...     {
...         "column": "customer_id",
...         "type": "int4",
...         "null_rows": 100,
...         "mcv": [{"value": "7", "rows": 60}, {"value": "42", "rows": 500}],
...         "histogram": {"bounds": ["1", "250", "500", "750", "1000"], "rows": 400},
...     },
...     4,
... )
>>> plan.predicates
['"customer_id" IS NULL', '"customer_id" < 42', '"customer_id" = 42', '"customer_id" > 42 AND "customer_id" < 520', '"customer_id" >= 520']
>>> print(plan.report)
customer_id (int4): 1060 estimated rows, 4 of 4 partitions plus one for NULL, skew score 1.887
rows  predicate
 100  "customer_id" IS NULL
  76  "customer_id" < 42
 500  "customer_id" = 42
 192  "customer_id" > 42 AND "customer_id" < 520
 192  "customer_id" >= 520
warning dominant_value: 42 holds 500 rows, at least one partition's share; it cannot be split further on this column
>>> plan.skew_score
1.887

```

The skew score is the largest predicate's rows over an even share, the total
rows divided by the partitions: 1.0 is perfect balance. Here the value 42 alone
holds almost twice an even share.

`to_pyspark()` and `to_scala()` give the code that reads the table with these
predicates, ready to paste:

```python
>>> print(plan.to_pyspark())
# skewsplit: 4 of 4 partitions plus one for NULL, with an estimated skew score of 1.887
# spark, url, table and properties are yours: the session, the JDBC URL, the table,
# and the connection properties such as the user and password.
predicates = [
    '"customer_id" IS NULL',
    '"customer_id" < 42',
    '"customer_id" = 42',
    '"customer_id" > 42 AND "customer_id" < 520',
    '"customer_id" >= 520',
]
df = spark.read.jdbc(url, table, predicates=predicates, properties=properties)

```

## Python API

These names, the `__all__` of `skewsplit` and `skewsplit.postgres`, are the
API. The planner's input and output are defined in the [spec](spec/SPEC.md).

| Name | What it is |
|------|------------|
| `skewsplit.plan(distribution, partitions)` | Plans from a distribution you already have: the input of spec section 1, without `partitions` |
| `skewsplit.hash_plan(counts, partitions)` | Plans hash predicates from a column's name, type and NULL and non-NULL rows: the input of spec section 16, without `partitions` |
| `skewsplit.Plan` | A plan. `predicates` is the list of SQL conditions that `spark.read.jdbc` takes, `report` the skew report as text, and `to_dict()` and `to_json()` the output of spec section 10. `to_pyspark()` and `to_scala()` give code that reads a table with the predicates. `parts` has each predicate with its estimated rows, and `skew_score` and `warnings` are as in the spec |
| `skewsplit.Predicate`, `skewsplit.Bound`, `skewsplit.PlanWarning` | The parts of a plan |
| `skewsplit.SpecError` | Invalid input, with the `code` of spec section 9 |
| `skewsplit.postgres.plan(conn_or_dsn, table, column, partitions)` | Plans from the column's statistics in `pg_stats`, without scanning the table. With `strategy="sample"`, from a sample of the table instead; `sample_rows`, `max_sample_rows` and `seed` set it up. With `strategy="exact"`, from every row. With `strategy="auto"`, from the statistics when they are fresh and a sample otherwise, or hash predicates for a column ranges cannot split; `source["auto"]` says which and why. With `method="hash"`, hash predicates for a column of any type instead of ranges. `statement_timeout_ms` bounds each query of any strategy, and `where` plans a filtered read |
| `skewsplit.postgres.distribution(conn_or_dsn, table, column)` | The distribution that `plan` reads, as `skewsplit.plan` takes it. It takes the same options |
| `skewsplit.postgres.verify(conn_or_dsn, table, column, predicates)` | Scans the table once and returns a `Verification`: `ok` is true if every row matches exactly one predicate |
| `skewsplit.postgres.verify_plan(conn_or_dsn, table, plan)` | Verifies a plan, and reports each predicate's actual rows next to its estimate |
| `skewsplit.postgres.Verification` | What `verify` found |
| `skewsplit.postgres.CatalogError`, `skewsplit.postgres.CatalogErrorCode` | The table or column cannot be planned, with a `code` such as `statistics_missing` |

`skewsplit.postgres` needs the `postgres` extra, which installs psycopg.
`conn_or_dsn` is a libpq connection string or an open psycopg connection,
which is left open and as it was.

## Command line

```text
skewsplit plan   --table T --column C --partitions N [--method range|hash]
                 [--format text|json|pyspark|scala]
skewsplit verify --table T (--plan FILE | --column C --partitions N [--method range|hash])
                 [--counts] [--statement-timeout-ms MS] [--format text|json]
skewsplit stats  --table T --column C [--partitions N]

every command: [--dsn DSN] [--where SQL]

planning options of plan, stats, and verify without --plan:
  [--strategy statistics|sample|exact|auto] [--sample-rows N] [--max-sample-rows N] [--seed N]
  [--statement-timeout-ms MS]
```

- `plan` prints the predicates and the skew report, the plan as JSON, or
  PySpark or Scala code that reads the table with the predicates.
- `verify` scans the table once to check that every row matches exactly one
  predicate: those of a plan that `plan --format json` wrote (`--plan -`
  reads it from standard input), or of a new plan. `--counts` also counts the
  rows of each predicate, one query each, for the actual skew.
- `stats` prints the column's distribution as JSON, which `skewsplit.plan`
  takes. With `--partitions`, it is the complete planner input of the spec.

By default, planning reads `pg_stats`. When the statistics are missing or out
of date, `--strategy sample` reads a sample of the table instead, as spec
section 14 describes:

- the planner's row estimate sets the share to sample, for about
  `--sample-rows` rows (30000 by default, what `ANALYZE` reads);
- a table that small is read whole; up to ten times larger, `TABLESAMPLE
  BERNOULLI` picks rows one by one but reads every page; larger still,
  `TABLESAMPLE SYSTEM` reads only that share of the pages;
- `--max-sample-rows` (ten times `--sample-rows` by default) caps the rows
  the sample reads, and the database counts them by value, so only one row per
  distinct value reaches skewsplit;
- `--seed` makes the sample the same on every run while the table does not
  change.

The report says how many rows the sample read and how long planning took.

`--strategy exact` reads every row instead, as spec section 15 describes, for
when accuracy matters more than planning time:

- values with at least a ten-thousandth of the rows get their exact counts,
  from `GROUP BY ... HAVING`;
- `percentile_disc` reads the bounds of a histogram of up to 10000 buckets
  over the other rows, so a range reads within two buckets, a five-thousandth
  of those rows, of its estimate, and a table of fewer than 10000 rows is
  planned exactly;
- **it scans the whole table three times and sorts the column**, so on a large
  table it takes far longer than the other strategies. Set
  `--statement-timeout-ms` to bound each query.

`--strategy auto` chooses the cheapest strategy that gives a plan to trust, as
spec section 17 describes, and the report's second line says which and why:

| When | Strategy |
|------|----------|
| The column's type is not one ranges split, and `--method range` was not given | hash predicates |
| The table was never analyzed, or `pg_stats` has nothing on the column | sample |
| More than a tenth of the rows changed since `ANALYZE` | sample |
| PostgreSQL does not count the changes, as for a partitioned table | sample |
| Otherwise | statistics |

It never chooses `exact`. `--sample-rows`, `--max-sample-rows` and `--seed`
apply when it reads a sample.

### Filtered reads

To read part of a table, such as the last 90 days, give the filter with
`--where` (`where=` in Python), as spec section 18 describes. The sample,
exact and hash strategies then plan for the rows it keeps, and `verify`
checks only those rows. `pg_stats` describes the whole table, so the
statistics strategy warns `filter_ignored`, and `auto` reads a sample.

**The filter is SQL from you, and skewsplit runs it as it is.** Pass only text
you trust, never input from a user of your program. skewsplit runs it in a
read-only transaction, as one statement, so a `;` cannot start another one.
That is a guard against mistakes, not against a hostile filter.

Spark's read must apply the same filter:

```python
where = "created_at >= now() - interval '90 days'"
plan = postgres.plan(dsn, "public.orders", "customer_id", 16, strategy="sample", where=where)
predicates = [f"({predicate}) AND ({where})" for predicate in plan.predicates]
df = spark.read.jdbc(url, "public.orders", predicates=predicates, properties=properties)
```

Or read from a subquery that applies it, with the plan's predicates unchanged:
`spark.read.jdbc(url, f"(SELECT * FROM public.orders WHERE {where}) AS t", ...)`.

For a column with the statistics of the quick start, `plan` prints:

```text
$ skewsplit plan --table public.orders --column customer_id --partitions 4
customer_id (int4): 1060 estimated rows, 4 of 4 partitions plus one for NULL, skew score 1.887
rows  predicate
 100  "customer_id" IS NULL
  76  "customer_id" < 42
 500  "customer_id" = 42
 192  "customer_id" > 42 AND "customer_id" < 520
 192  "customer_id" >= 520
warning dominant_value: 42 holds 500 rows, at least one partition's share; it cannot be split further on this column
```

Each command connects with `--dsn`, a libpq connection string or URI, or
without it with the `PG*` environment variables. Keep a password in
`PGPASSWORD` or `~/.pgpass` rather than on the command line, where other users
can see it. Error messages hide the password of `--dsn` and of `PGPASSWORD`,
and never quote a `--dsn` that is not valid.

| Exit code | Meaning |
|-----------|---------|
| 0 | Success |
| 1 | `verify` found rows that match no predicate, or more than one |
| 2 | The command line is wrong, or `skewsplit[postgres]` is not installed |
| 3 | The column cannot be planned (for example, it has no statistics), or the plan file is not valid |
| 4 | The database could not be reached, or a query failed or timed out |

## When to use hash-mod instead

The usual alternative splits on a hash of the column, one predicate per
remainder. `--method hash` (`method="hash"` in Python) plans it, as spec
section 16 describes:

```text
"session_id" IS NULL
((pg_catalog.hashtextextended("session_id"::text, 0) % 16) + 16) % 16 = 0
...
((pg_catalog.hashtextextended("session_id"::text, 0) % 16) + 16) % 16 = 15
```

It works on a column of any type and needs no statistics: planning counts the
rows with one query. But **no index can serve a hash predicate, so every
partition reads the whole table**, and the plan always warns `full_scans`.
Prefer it when:

- the column's type is not one ranges support (see below), such as `boolean` or
  `jsonb`;
- the table has no statistics you can trust, you cannot run `ANALYZE`, and a
  sample (`--strategy sample`) would cost too much;
- the table is small enough that reading it once per partition costs nothing.

The estimates assume every value has the same number of rows. Neither method
can split a value that holds more rows than a partition should: every row of
that value hashes to the same partition, too. Split on another column, such
as the primary key, instead. `verify --counts` shows the real sizes.

The hash is of the value's text, so every partition's query must produce the
same text for the same value. For most types it always does, but the text of
`timestamptz` depends on the session's `TimeZone`, which the PostgreSQL JDBC
driver takes from each executor's JVM. For such a column, fix the time zone
in the JDBC URL, for example `?options=-c%20TimeZone=UTC`. Spec section 16
lists the settings that matter.

## Splitting a dominant value

A dominant value gets a single predicate, such as `"customer_id" = 42`, and
the warning `dominant_value`. Its task reads all of the value's rows, so it is
often the slowest of the read. No predicate on `customer_id` alone can split
it, but another column can, such as `created_at`
([ADR 0005](docs/adr/0005-dominant-value-second-column.md)):

1. Plan the second column for the value's rows only, with the value's
   predicate as the filter (see [Filtered reads](#filtered-reads)). Use
   `strategy="sample"` or `"exact"`: `pg_stats` describes the whole table and
   ignores the filter. `method="hash"` works for a second column of any type.
2. In place of the value's predicate, read with the value's predicate joined
   by `AND` to each predicate of the second plan, its NULL predicate included.
3. Check the combined list with `verify` and counts.

Every row of the value still matches exactly one predicate: the second plan's
NULL predicate takes the rows where `created_at` is NULL, and no predicate has
an `OR` that `AND` could change.

The planner shows the join without a database. Here the 500 rows of the value
42, from the quick start, are planned on `created_on`, which is NULL in 20 of
them:

```python
>>> value = next(part for part in plan.parts if part.kind == "value")
>>> inner = skewsplit.plan(
...     {
...         "column": "created_on",
...         "type": "date",
...         "null_rows": 20,
...         "mcv": [],
...         "histogram": {"bounds": ["2026-01-01", "2026-07-01", "2027-01-01"], "rows": 480},
...     },
...     2,
... )
>>> for predicate in inner.predicates:
...     print(f"{value.sql} AND {predicate}")
"customer_id" = 42 AND "created_on" IS NULL
"customer_id" = 42 AND "created_on" < '2026-07-01'::date
"customer_id" = 42 AND "created_on" >= '2026-07-01'::date

```

On the table, for every dominant value of the plan:

```python
from skewsplit import postgres

dsn, table, partitions = "host=db dbname=shop user=reader", "public.orders", 16
plan = postgres.plan(dsn, table, "customer_id", partitions)
predicates = []
for part in plan.parts:
    if part.kind != "value":
        predicates.append(part.sql)
        continue
    # About as many predicates as the value has partitions' shares of rows.
    shares = max(2, part.estimated_rows * partitions // plan.total_rows)
    inner = postgres.plan(dsn, table, "created_at", shares, strategy="sample", where=part.sql)
    predicates += [f"{part.sql} AND {predicate}" for predicate in inner.predicates]
found = postgres.verify(dsn, table, "customer_id", predicates, counts=True)
assert found.ok, found
df = spark.read.jdbc(url, table, predicates=predicates, properties=properties)
```

On the command line, `jq` joins the two JSON plans, here for the value 42:

```sh
skewsplit plan --table public.orders --column customer_id --partitions 16 --format json > plan.json
skewsplit plan --table public.orders --column created_at --partitions 4 --strategy sample --where '"customer_id" = 42' --format json > inner.json
jq --slurpfile inner inner.json '.predicates |= map(if .sql == "\"customer_id\" = 42" then ($inner[0].predicates[] | .sql = "\"customer_id\" = 42 AND " + .sql) else . end)' plan.json > combined.json
skewsplit verify --table public.orders --plan combined.json --counts
```

`combined.json` then holds the predicates to read with. The read has more
tasks than `--partitions`: the value's one predicate became several. The
combined plan has no estimates of its own, apart from each predicate's, so
`verify --counts` measures its real sizes and skew.

## Text columns

Ranges split `text`, `varchar` and `char(n)` columns in byte order, the order
of the `C` collation ([ADR 0007](docs/adr/0007-text-ranges.md)). What that
means for a column depends on its collation:

- **It sorts by bytes**: `C`, `POSIX`, `C.UTF-8`, `pg_c_utf8` or `ucs_basic`.
  The predicates are plain, such as `"code" >= 'K'`, every strategy works, and
  the column's own index serves them.
- **Any other collation**, such as `en_US.UTF-8` or an ICU locale, which is the
  default of most databases. The predicates choose the order themselves:
  `"code" COLLATE "C" >= 'K'`. `pg_stats` keeps the statistics in the column's
  own order, so `--strategy statistics`, the default, fails with
  `collation_not_bytes`. Plan with `--strategy auto`, `sample` or `exact`.

The index of a column in another collation cannot serve predicates with
`COLLATE "C"`. Without one that can, each partition reads the whole table, as
with hash predicates, and the plan warns `collation_index_missing`. Create it
with:

```sql
CREATE INDEX CONCURRENTLY ON public.orders (code COLLATE "C");
```

To find the collation of a column, run `\d public.orders` in `psql`; an empty
one is the database's default, which `\l` shows.

Every split point is a value from the column, so a plan contains whole texts,
however long they are.

A `char(n)` column (`bpchar`) works the same way, with one difference.
PostgreSQL pads its values with spaces and compares them without the spaces at
their ends, so `'GB'` and `'GB '` are one value. The plan has the type `bpchar`,
its values have no trailing spaces, and their order is the byte order of the
values without them ([ADR 0010](docs/adr/0010-char-ranges.md)). Its index has
the same rule: create it on `(code COLLATE "C")` for a column in another
collation.

## Limitations

- **Statistics.** A plan from `pg_stats` is as balanced as the statistics are
  accurate:
  - a range can read up to two histogram buckets more or fewer rows than its
    estimate;
  - on a large table, `ANALYZE` reads a sample, and the sampling error comes on
    top. A higher statistics target (`ALTER TABLE ... ALTER COLUMN ... SET
    STATISTICS`, then `ANALYZE`) gives a finer histogram;
  - when more than a tenth of the rows changed since the last `ANALYZE`, the
    plan warns `stale_statistics`. Run `ANALYZE` and plan again, or plan from
    a sample.

  A plan from a sample has its sampling error. `TABLESAMPLE SYSTEM` takes
  whole pages, so on a column whose values follow the order of the rows on
  disk, such as an increasing key, a larger `--sample-rows` helps more than it
  seems to. The predicates still match every row exactly once, and
  `skewsplit verify` checks that on the real table, with `--counts` the actual
  skew too. `--strategy exact` has no sampling error, but its estimates are
  only as accurate as at the time it read the table.
- **Dominant values.** A value with at least one partition's share of the rows
  gets its own `col = value` predicate and the warning `dominant_value`. No
  plan on this column can make that partition smaller, but a second column
  can ([Splitting a dominant value](#splitting-a-dominant-value)). With too few
  partitions to give it a predicate of its own, the warning is
  `dominant_value_not_isolated`.
- **NULL rows** always get their own predicate. When they hold more than one
  partition's share, the plan warns `nulls_exceed_share`.
- **Types.** Ranges split `smallint`, `integer`, `bigint`, `real`,
  `double precision`, `numeric`, `date`, `timestamp`, `timestamptz`, `uuid`,
  which they split on its full 128-bit value, and `text`, `varchar` and
  `char(n)` in a UTF-8 database ([Text columns](#text-columns)). For a
  `numeric` without a declared scale, the planner takes the most digits after
  the point among the values it reads; when values are too large for that, it
  splits them by their order alone, as for `text`
  ([ADR 0009](docs/adr/0009-numeric-without-scale.md)). A column of a domain,
  such as `CREATE DOMAIN order_id AS bigint`, is split as the domain's base
  type, also through a domain over another domain: with the domain's
  `numeric` scale or `char(n)` length, and with its collation unless the
  column has a `COLLATE` of its own. The plan names the base type, such as
  `int8`, and its predicates compare the column as that type, so a `CHECK`
  constraint on the domain changes nothing. Any other type, such
  as `citext`, `name` or `boolean`, is the error `unsupported_type`, unless you
  plan hash predicates with `--method hash`, which work on any type.
- **Floats.** `NaN`, `Infinity` and `-Infinity` are left out of the estimates,
  with the warning `special_values_left_out`, as for `numeric`; the predicates
  still read their rows. Inside a histogram bucket the estimate spreads rows
  evenly over the float's bits, which is close to evenly over the logarithm of
  the value, so a split point inside a wide bucket can land far from its
  middle ([ADR 0006](docs/adr/0006-float-ranges.md)).
- **Tables.** Tables, partitioned tables, materialized views and foreign
  tables, in PostgreSQL only. The role needs `SELECT` on the column, and no
  row-level security may apply to it: otherwise `pg_stats` hides the
  statistics, and planning fails with `permission_denied`. The sample and
  exact strategies check the same. PostgreSQL cannot apply `TABLESAMPLE` to a
  foreign table, so the sample strategy fails on one larger than the sample
  size, with PostgreSQL's error.

## Supported versions

<!-- supported-versions:start -->
| Component | Versions | Notes |
|-----------|----------|-------|
| Python | 3.9 to 3.15 | 3.9 and 3.10 stay supported for Amazon EMR and AWS Glue users |
| Spark | 3.5, 4.1, 4.2, 4.3 | 4.0 reaches end of life on 23 November 2026 and is not tested |
| Python for Spark | 3.9 to 3.11 for Spark 3.5; 3.10 to 3.14 for 4.1 and 4.2; 3.11 to 3.14 for 4.3 | The Pythons each PySpark line supports; no PySpark line supports 3.15 yet |
| Java (for Spark) | 17 for Spark 3.5; 17 and 21 for Spark 4.x | Spark 3.5 does not support Java 21 |
| PostgreSQL | 15 to 19 | 14 reached end of life on 12 November 2026; 19 was released on 19 November 2026 |
| Operating systems | Linux, macOS, Windows | Database and Spark tests run on Linux |

Support for a version is dropped only in a minor release, announced in the
changelog one release ahead.
<!-- supported-versions:end -->

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Everyone taking part follows the
[Code of Conduct](CODE_OF_CONDUCT.md). To report a vulnerability, see
[SECURITY.md](SECURITY.md).

## License

[Apache License 2.0](LICENSE).
