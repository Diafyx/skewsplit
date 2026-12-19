# 8. The Python package keeps its pure Python core

- Status: accepted
- Date: 2026-12-19

## Context

The planner exists twice: `skewsplit.core` in Python, about 1,900 lines, and
the library of the Rust crate, about 5,000 lines with its tests and comments.
Both follow the [spec](../../spec/SPEC.md) and pass the same fixtures byte for
byte, and the nightly `make differential` compares them on random inputs. So
every change of the spec is written twice: uuid columns (ADR 0004) and float
columns (ADR 0006) were, and text columns (ADR 0007) will be.

A Python package can call Rust through an extension module, built with PyO3
and maturin. One core would end the double work, but it changes how the
package is built and installed.

**Installation.** The package is one wheel of pure Python, with no runtime
dependencies, for Python 3.9 and later on any platform. ADR 0001 chose this
because the package runs next to PySpark, on platforms such as EMR and Glue
that pin old Python versions and restrict what can be installed. An extension
module needs a wheel for each operating system and processor, and on Linux for
glibc and musl. Where no wheel fits, pip builds from source, which needs a
Rust toolchain.

**Release.** The release workflow builds one Python wheel, attests it, writes
its SBOM, and installs it from TestPyPI on three operating systems before it
publishes it to PyPI. With an extension module it would do this for every
platform's wheel.

**Speed.** We timed both on the same inputs on one Linux machine with Python
3.15. The Python time is from the JSON text of the input to the JSON text of
the plan, inside a running process. The Rust time is the whole command, with
its start and its reading of the file. Both gave the same bytes. Each time is
the median:

| Input | Python | Rust command |
|-------|-------:|-------------:|
| 4 partitions, 2 common values | 0.5 ms | 3.6 ms |
| 100 partitions, 100 common values | 5 ms | 1.6 ms |
| 1,000 partitions, 1,000 common values | 55 ms | 21 ms |
| 10,000 partitions, 10,000 common values: the spec's limits | 650 ms | 247 ms |

The Rust times of the last two rows varied by more than a factor of two
between runs. That does not change the conclusion: a faster core can save at
most the Python time, which is under a second at the spec's limits and about
5 ms for a plan of 100 partitions. A plan is made once per read, before Spark
reads the table, and a plan from a database also waits for its queries.

We compared three options.

**A. Keep the pure Python core.**

- One wheel installs wherever Python 3.9 or later runs, as today.
- The Python core keeps its 100% coverage, its mutation testing and its
  property tests, and a Python user can read and debug the whole planner.
- Every change of the spec is still written twice, and the fixtures and the
  differential run must keep the two equal.

**B. Replace it with the Rust core.**

- One core to write, test and review, and no differential run.
- A wheel for each platform, a source build that needs Rust, and a larger
  release workflow.
- The spec would have one implementation. Today a mistake in one core shows
  up as a difference from the other; with one core, only the fixtures and the
  tests could find it.

**C. Keep the Python core, and offer the Rust core as an optional extra.**

- The default installation does not change, and planning can be faster for
  those who install the extra.
- Both cores must still be written. The platform wheels and their releases are
  added on top, and every Python test must run with each core.

## Decision

Option A. The Python package keeps its pure Python core, and does not use the
Rust crate.

The gain in speed is too small to notice next to the read that follows, and
the cost falls on installation, which ADR 0001 put first. Option C costs more
than either of the others and does not remove the double work.

## Consequences

- The package stays one pure Python wheel with no runtime dependencies. ADR
  0001 does not change.
- A change of the spec goes to both cores in one pull request, with fixtures
  that both pass. `make conformance` and the nightly `make differential` stay,
  and a difference between the cores is a bug in one of them or a gap in the
  spec.
- The Rust crate is for Rust programs and for its command line, which plans
  from files (ADR 0003).
- A new ADR revisits this if planning becomes slow enough to notice, for
  example because the spec's limits grow by a factor of ten or more, or if
  keeping the two cores equal costs more than building platform wheels would.
  The `core-bench` job of CI reports the Python planner's times.
