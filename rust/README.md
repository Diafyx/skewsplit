# skewsplit (Rust)

The Rust port of [skewsplit](https://github.com/Diafyx/skewsplit), which plans
balanced, index-friendly JDBC partition predicates for Spark from a column's
distribution.

> **Status: the core is complete; the API can still change before 1.0.**
> The library has the range planner and the hash planner, which give byte for
> byte the plans of the Python package, with the value codecs, the input
> checks, JSON as Python reads and writes it, PostgreSQL's array text, and the
> planner input from PostgreSQL's statistics or from a sample of a column. The
> command line plans ranges or hash predicates from a JSON file. Reading the
> database stays in the [Python package](https://pypi.org/project/skewsplit/),
> by design: see ADR 0003 in
> [`docs/adr`](https://github.com/Diafyx/skewsplit/tree/main/docs/adr).

Both implementations follow the same behaviour spec,
[`spec/SPEC.md`](https://github.com/Diafyx/skewsplit/blob/main/spec/SPEC.md),
and pass the same golden fixtures.

## Install

Each release from 0.1.0 is on crates.io:

```sh
cargo install skewsplit --locked
```

The GitHub Release of each version (`rust-vX.Y.Z`) has the command line built
for Linux (x86_64 and arm64, with no dependencies), macOS (Intel and Apple
silicon) and Windows. Its build provenance shows that the repository's release
workflow built it:

```sh
gh attestation verify skewsplit-0.1.0-x86_64-unknown-linux-musl.tar.gz --repo Diafyx/skewsplit
```

## Command line

`skewsplit plan` plans from a column's distribution in a JSON file (spec
section 1), as `skewsplit stats` of the Python package writes it. It doesn't
connect to PostgreSQL, and won't: the crate has no dependencies, and reading
the database, verify mode and choosing a strategy stay in the Python package.

```sh
skewsplit stats --table orders --column customer_id > stats.json  # the Python package
skewsplit plan --stats stats.json --partitions 8 --format pyspark
```

The input is exactly one of:

- `--stats FILE`, the distribution of spec section 1;
- `--pg-stats FILE`, one `pg_stats` row with its table's `reltuples`, as the
  texts PostgreSQL prints (spec section 13);
- `--sample FILE`, each distinct value of a sample with its number of sampled
  rows (spec section 14);
- `--hash FILE`, the column's NULL rows and other rows (spec section 16),
  which gives hash predicates instead of ranges.

FILE is `-` for standard input. `--pg-stats` and `--sample` are converted to
the input of `--stats` as the Python package converts them, and then planned.
[The spec](https://github.com/Diafyx/skewsplit/blob/main/spec/SPEC.md) has
their fields, and `spec/fixtures/pg-stats`, `spec/fixtures/sample` and
`spec/fixtures/hash` have examples.

Hash predicates work for a column of any type, such as `boolean` or `jsonb`,
but no index can serve them, so every partition reads the whole table. One query
gives the two counts:

```sql
SELECT count(*) - count(session_id) AS null_rows, count(session_id) AS non_null_rows FROM sessions;
```

```sh
echo '{"column": "session_id", "type": "uuid", "null_rows": 10, "non_null_rows": 1000}' > counts.json
skewsplit plan --hash counts.json --partitions 16
```

- `--partitions N` replaces the file's `partitions`, and is needed if the file
  has none, as `skewsplit stats` writes it without `--partitions`.
- `--format` is `text`, the skew report (the default), `json`, the plan of
  spec section 10, or `pyspark` or `scala`, code that reads the table with the
  predicates. Each is what the Python package's `skewsplit plan` prints for
  the same distribution, byte for byte.

The exit code is 0 on success, 1 if the output could not be written, 2 for a
wrong command line, and 3 if the input cannot be read or the column cannot be
planned. The output contains real values from the column: treat it like the
data.

## Library

The library plans in your own Rust code. Build the input of spec section 1
with `InputBuilder`, or read it from JSON with `json::parse` and plan it
with `planner::plan`:

```rust
use skewsplit::{inputs::InputBuilder, planner::plan_input};

let input = InputBuilder::new("customer_id", "int4", 4)
    .null_rows(100)
    .common_value("42", 500)
    .histogram(["1", "250", "500", "750", "1000"], 400)
    .build()?;
let plan = plan_input(&input);
let predicates: Vec<&str> = plan.predicates(); // for Spark's JDBC reader
println!("{}", plan.report());
```

Values are text as PostgreSQL prints them. `build` checks the input as spec
section 9 says, and returns a `SpecError` with the section's error code.
A plan is also JSON (`Plan::to_json`), the skew report (`Plan::report`), and
PySpark or Scala code (`Plan::to_pyspark`, `Plan::to_scala`). `hashing`
plans hash predicates for a column of another type, and `pgstats` and
`sample` build the input from PostgreSQL's statistics or from a sample. The
API can still change before 1.0. The
[documentation on docs.rs](https://docs.rs/skewsplit) has an example for
each module.

## Supported Rust versions

The minimum supported Rust version is 1.95. It is always a stable release at
least six months old, and is raised only in a minor release.

## Development

From the repository root, with [rustup](https://rustup.rs/),
[cargo-nextest](https://nexte.st/) and
[cargo-llvm-cov](https://github.com/taiki-e/cargo-llvm-cov) installed:

```sh
make rust-lint      # cargo fmt, clippy and rustdoc, with warnings as errors
make rust-test      # the tests with cargo-nextest, then the doc tests
make rust-coverage  # the tests with coverage, and the coverage gates
```

A test that runs for more than 2 minutes is stopped and fails as `TIMEOUT`, and
a property test after 15 minutes. The limits are in `rust/.config/nextest.toml`.
They don't apply to the doc tests, which nextest doesn't run.

The property tests in `tests/properties.rs` run 100 cases each. Set
`PROPTEST_PROFILE` to `ci` for 1000, `nightly` for 20000 or `fuzz` for 100000.
A failing case is shrunk and printed, and its seed is saved in
`tests/properties.proptest-regressions`, to commit with the fix. Their inputs
are random, so the gate of 100% of the library's lines counts the other tests
only: a line that only a property test reaches needs a test of its own.

`tests/cli/python-outputs.json` holds what the Python command line prints for
the planner inputs of the fixtures, in each format, and `tests/fixtures.rs`
checks that this command line prints the same. After a change to the output,
write the file again from the repository root:

```sh
SKEWSPLIT_WRITE_CLI_OUTPUTS=1 uv run --frozen pytest python/tests/unit/test_conformance.py
```

The array text reader has a fuzz target in `fuzz/`, a crate of its own that
`make rust-lint` checks. Running it needs Rust nightly and
[cargo-fuzz](https://github.com/rust-fuzz/cargo-fuzz):

```sh
rustup toolchain install nightly --profile minimal
cargo install cargo-fuzz --locked
make rust-fuzz FUZZ_SECONDS=60   # from the repository root
```

A crashing input is saved in `fuzz/artifacts/pg_array/`. The nightly workflow
fuzzes for 10 minutes and uploads any crash.

## License

Apache-2.0
