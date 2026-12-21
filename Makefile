# CI calls these same targets, so no test command exists only in YAML.
#
#   make check      what a PR runs, minus PostgreSQL and Spark (needs uv, and
#                   rustup with cargo-nextest and cargo-llvm-cov)
#   make check-all  every job that can run locally
#
# py-integration, spark-e2e and bench need a PostgreSQL server or Spark with
# Java. They run in GitHub Actions only; locally they stop with a message.

SHELL := bash
.SHELLFLAGS := -euo pipefail -c
.DEFAULT_GOAL := check
MAKEFLAGS += --no-builtin-rules

# The Python used for local runs and for the lint job. CI overrides it per leg.
PYTHON ?= 3.15
UV_RUN := uv run --frozen --python $(PYTHON)
# The repository scripts use the standard library only and need no project sync.
SCRIPT := uv run --no-project --python $(PYTHON) python
REPORTS := reports
CORE := python/src/skewsplit/core
LOWEST_VENV := .venv-lowest
# Generated Markdown, such as the changelogs release-please writes, is not
# linted: see .gitattributes.
MD_PATHSPEC := ':(attr:!linguist-generated)*.md'
MD_FILES = $(shell git ls-files $(MD_PATHSPEC))
# The branch that diff coverage, changed-file link checks and pr-size compare
# against. CI sets it to the pull request's base.
COMPARE ?= origin/main
# zizmor's online audits need GH_TOKEN; CI clears this to run them.
ZIZMOR_FLAGS ?= --offline
# The Rust crate. Its commands run inside rust/, where rustup finds
# rust-toolchain.toml. RUST_TOOLCHAIN=msrv uses the minimum supported version,
# rust-version in rust/Cargo.toml, instead.
RUST_MSRV := $(shell sed -n 's/^rust-version = "\(.*\)"$$/\1/p' rust/Cargo.toml)
RUST_TOOLCHAIN ?=
CARGO := cd rust && cargo$(if $(filter msrv,$(RUST_TOOLCHAIN)), +$(RUST_MSRV))
RUST_VERSION := $(shell sed -n 's/^version = "\(.*\)"$$/\1/p' rust/Cargo.toml)
# --allow-dirty lets make rust-package run before a commit. release.yml clears
# it, so a release is packaged from a clean checkout, as cargo publish needs.
RUST_PACKAGE_FLAGS ?= --allow-dirty

.PHONY: check check-all lint check-filters py-unit coverage packaging rust-package docs py-lowest \
	py-integration spark-e2e pgjdbc pgjdbc-key pr-size pr-hygiene check-fixtures conformance py-conformance \
	rust-conformance differential property mutation rust-mutation links bench-core bench rust-lint rust-test rust-coverage \
	rust-fuzz rust-msrv clean

check: lint py-unit coverage rust-test rust-coverage packaging docs

check-all: check py-lowest conformance

# ruff, mypy, spelling, workflow audits, the issue forms and Dependabot config
# against their schemas, the golden fixtures, and the Rust crate. mypy also
# checks the >>> examples of the docstrings and the Markdown files, written out
# as modules.
lint: check-filters check-fixtures rust-lint
	$(UV_RUN) ruff check
	$(UV_RUN) ruff format --check
	$(UV_RUN) mypy
	$(SCRIPT) scripts/extract_examples.py $(REPORTS)/examples python/src $(MD_FILES)
	$(UV_RUN) mypy $(REPORTS)/examples
	$(UV_RUN) typos
	$(UV_RUN) actionlint
	$(UV_RUN) zizmor $(ZIZMOR_FLAGS) .github
	$(UV_RUN) check-jsonschema --builtin-schema vendor.github-issue-forms \
		.github/ISSUE_TEMPLATE/bug_report.yml .github/ISSUE_TEMPLATE/feature_request.yml \
		.github/ISSUE_TEMPLATE/task.yml
	$(UV_RUN) check-jsonschema --builtin-schema vendor.github-issue-config \
		.github/ISSUE_TEMPLATE/config.yml
	$(UV_RUN) check-jsonschema --builtin-schema vendor.dependabot .github/dependabot.yml

# Formatting, clippy with every warning an error (the lints are in
# rust/Cargo.toml), and the API docs with broken links as errors. The fuzz
# targets in rust/fuzz, a crate of their own, get the same formatting and
# clippy checks on stable Rust, so they build whenever the crate changes.
rust-lint:
	$(CARGO) fmt --check
	$(CARGO) clippy --all-targets --locked -- -D warnings
	$(CARGO) doc --no-deps --locked
	cd rust/fuzz && cargo fmt --check
	cd rust/fuzz && cargo clippy --locked -- -D warnings
rust-lint: export RUSTDOCFLAGS := -D warnings

# The tests with cargo-nextest, which writes JUnit XML, then the doc tests,
# which nextest does not run.
rust-test:
	mkdir -p $(REPORTS)
	$(CARGO) nextest run --locked --profile ci
	cp rust/target/nextest/ci/junit.xml $(REPORTS)/junit-rust.xml
	$(CARGO) test --doc --locked

# The A13 gates for the crate, measured with cargo-llvm-cov: 100% of the lines
# of the library, which is the core (the binary, src/main.rs, is the CLI), at
# least 95% of the crate's lines, and 100% of the lines changed since
# $(COMPARE). Stable Rust measures no branch coverage yet. The core gate counts
# uncovered lines, which must be none: a percentage of a library with no lines
# yet would be 0 of 0, which cargo-llvm-cov fails.
#
# The core gate leaves out the property tests (tests/properties.rs): their
# inputs are random, so a line that only they reach would pass or fail by
# chance. Each run removes the coverage data of the one before.
rust-coverage:
	mkdir -p $(REPORTS)
	$(CARGO) llvm-cov nextest --locked --profile ci -E 'not binary(properties)' --ignore-filename-regex 'src/main\.rs$$' --fail-uncovered-lines 0
	$(CARGO) llvm-cov nextest --locked --profile ci --lcov --output-path ../$(REPORTS)/rust.lcov
	$(CARGO) llvm-cov report --fail-under-lines 95
	$(UV_RUN) diff-cover $(REPORTS)/rust.lcov --compare-branch=$(COMPARE) --fail-under=100

# Fuzz the array text reader (rust/fuzz/fuzz_targets/pg_array.rs) for
# FUZZ_SECONDS with cargo-fuzz and libFuzzer, from the dictionary of its tokens.
# It needs Rust nightly and cargo-fuzz; nightly.yml runs it for 10 minutes. A
# crashing input is saved in rust/fuzz/artifacts/pg_array/.
FUZZ_SECONDS ?= 60
rust-fuzz:
	cd rust/fuzz && cargo +nightly fuzz run pg_array -- \
		-max_total_time=$(FUZZ_SECONDS) -dict=pg_array.dict

# Print the minimum supported Rust version, for CI to install it.
rust-msrv:
	@echo $(RUST_MSRV)

# Every tracked file must match a group in .github/filters.yml.
check-filters:
	$(SCRIPT) scripts/check_filters.py

# The golden fixtures against their schema, then against the rules of the spec
# that need no planner. CI runs this in the lint job, on every pull request.
check-fixtures:
	$(UV_RUN) check-jsonschema --check-metaschema spec/schema/fixture.schema.json
	$(UV_RUN) check-jsonschema --schemafile spec/schema/fixture.schema.json spec/fixtures/*.json
	$(UV_RUN) check-jsonschema --check-metaschema spec/schema/pg-array.schema.json
	$(UV_RUN) check-jsonschema --schemafile spec/schema/pg-array.schema.json \
		spec/fixtures/pg-array/*.json
	$(UV_RUN) check-jsonschema --check-metaschema spec/schema/pg-stats.schema.json
	$(UV_RUN) check-jsonschema --schemafile spec/schema/pg-stats.schema.json \
		spec/fixtures/pg-stats/*.json
	$(UV_RUN) check-jsonschema --check-metaschema spec/schema/sample.schema.json
	$(UV_RUN) check-jsonschema --schemafile spec/schema/sample.schema.json \
		spec/fixtures/sample/*.json
	$(UV_RUN) check-jsonschema --check-metaschema spec/schema/hash.schema.json
	$(UV_RUN) check-jsonschema --schemafile spec/schema/hash.schema.json \
		spec/fixtures/hash/*.json
	$(SCRIPT) scripts/check_fixtures.py

# Unit and property tests with coverage data. Run from a clean data file so a
# stale run cannot hide missing lines. CI sets COVERAGE_FILE per leg.
# The tests need only the test group. The default dev group adds the lint
# tools, whose dependencies include C extensions (twine needs cffi on Linux)
# that may not build yet on the prerelease Python the canary tests.
py-unit:
	mkdir -p $(REPORTS)
	rm -f .coverage .coverage.*
	$(UV_RUN) --no-default-groups --group test coverage run -m pytest --junitxml=$(REPORTS)/junit-py-unit.xml

# The A13 gates: 100% line and branch coverage for the pure core, at least 95%
# for the whole package, and 100% of the lines changed since $(COMPARE).
# CI downloads the data from every py-unit leg first; combine merges it.
coverage:
	mkdir -p $(REPORTS)
	if compgen -G '.coverage.*' >/dev/null; then $(UV_RUN) coverage combine; fi
	$(UV_RUN) coverage report --include='$(CORE)/*' --fail-under=100
	$(UV_RUN) coverage report
	$(UV_RUN) coverage xml
	$(UV_RUN) diff-cover $(REPORTS)/coverage.xml --compare-branch=$(COMPARE) --fail-under=100

# Build the sdist and wheel, check their metadata and contents, then install
# the wheel into a clean environment and run it. The crate first, with
# make rust-package.
packaging: rust-package
	rm -rf dist .venv-smoke
	uv build --package skewsplit --out-dir dist
	$(UV_RUN) twine check --strict dist/*
	$(UV_RUN) check-wheel-contents dist/*.whl
	$(SCRIPT) scripts/check_dist.py dist
	uv venv --quiet --python $(PYTHON) .venv-smoke
	uv pip install --quiet --python .venv-smoke dist/*.whl
	.venv-smoke/bin/skewsplit --version
	.venv-smoke/bin/python -c 'import skewsplit; print(skewsplit.__version__)'
	rm -rf .venv-smoke

# The crate as crates.io would receive it: cargo package writes it to
# rust/target/package and builds it from the package alone, then
# scripts/check_crate.py lists the files and checks them against include.
# Last, cargo publish --dry-run runs the checks before an upload and stops;
# --no-verify skips building the same package again. The old .crate is
# removed first, so only this run's can pass the check.
RUST_CRATE := rust/target/package/skewsplit-$(RUST_VERSION).crate
rust-package:
	rm -f $(RUST_CRATE)
	$(CARGO) package --locked $(RUST_PACKAGE_FLAGS)
	$(SCRIPT) scripts/check_crate.py $(RUST_CRATE)
	$(CARGO) publish --dry-run --locked --no-verify $(RUST_PACKAGE_FLAGS)

# Markdown lint, the >>> examples in every Markdown file (pytest exits 5 when a
# run finds no examples, which is fine), relative links everywhere, and
# external links in the Markdown files changed since $(COMPARE).
docs:
	mkdir -p $(REPORTS)
	$(UV_RUN) pymarkdown --config .pymarkdown.json scan $(MD_FILES)
	$(UV_RUN) pytest -m '' -p no:randomly --doctest-glob='*.md' \
		--junitxml=$(REPORTS)/junit-docs.xml $(MD_FILES) || [[ $$? -eq 5 ]]
	$(SCRIPT) scripts/check_links.py $(MD_FILES)
	changed=$$(git diff --name-only --diff-filter=d $(COMPARE)... -- $(MD_PATHSPEC)); \
	if [[ -n "$$changed" ]]; then $(SCRIPT) scripts/check_links.py --external $$changed; fi

# The golden fixtures in spec/fixtures/ against both implementations. CI runs
# each in a leg of the conformance job.
conformance: py-conformance rust-conformance

# The Python core: the golden fixtures and the spec invariants, with the ci
# Hypothesis profile (ten times the examples of a plain run).
# HYPOTHESIS_PROFILE=nightly or fuzz searches longer.
HYPOTHESIS_PROFILE ?= ci
py-conformance:
	mkdir -p $(REPORTS)
	HYPOTHESIS_PROFILE=$(HYPOTHESIS_PROFILE) $(UV_RUN) pytest -m conformance \
		--junitxml=$(REPORTS)/junit-conformance.xml

# The Rust crate: the golden fixtures it has ported (rust/tests/fixtures.rs) and
# the invariants (rust/tests/properties.rs), with as many cases as
# $(HYPOTHESIS_PROFILE) gives Python. make rust-test runs them with the dev count.
rust-conformance:
	mkdir -p $(REPORTS)
	$(CARGO) nextest run --locked --profile ci -E 'binary(fixtures) | binary(properties)'
	cp rust/target/nextest/ci/junit.xml $(REPORTS)/junit-conformance-rust.xml
rust-conformance: export PROPTEST_PROFILE := $(HYPOTHESIS_PROFILE)

# The Rust command line against the Python core on random inputs
# (python/tests/differential), with $(HYPOTHESIS_PROFILE). It builds the
# release binary first. SEED=N gives the run a seed, so that nightly.yml's run
# can be repeated with the seed in its log. When the outputs differ, the
# smallest input is written to $(REPORTS)/differential/difference.json.
differential:
	mkdir -p $(REPORTS)
	rm -f $(REPORTS)/differential/difference.json
	$(CARGO) build --locked --release --bin skewsplit
	SKEWSPLIT_RUST_BIN="$(CURDIR)/rust/target/release/skewsplit" HYPOTHESIS_PROFILE=$(HYPOTHESIS_PROFILE) \
		$(UV_RUN) pytest -m differential --junitxml=$(REPORTS)/junit-differential.xml \
		$(if $(SEED),--hypothesis-seed=$(SEED)) python/tests/differential

# The property tests in PROPERTY_TESTS with $(HYPOTHESIS_PROFILE). nightly.yml
# runs all of them with the nightly profile, and each parser's with fuzz.
PROPERTY_TESTS ?= python/tests/property
property:
	mkdir -p $(REPORTS)
	HYPOTHESIS_PROFILE=$(HYPOTHESIS_PROFILE) $(UV_RUN) pytest -m property \
		--junitxml=$(REPORTS)/junit-property.xml $(PROPERTY_TESTS)

# Mutation testing of the core with mutmut, which nightly.yml runs. mutmut runs
# from python/, where its config is (see python/pyproject.toml), and starts
# from a clean mutants/ so no result of an earlier run is reused. Fails when
# fewer than MUTATION_MIN percent of the tested mutants are killed. From
# python/, the current project is the skewsplit workspace member, which has no
# default groups, so the test tools need --group dev as well.
MUTATION_MIN ?= 90
MUTMUT := cd python && $(UV_RUN) --group dev --group mutation mutmut
mutation:
	mkdir -p $(REPORTS)
	rm -rf python/mutants
	$(MUTMUT) run
	$(MUTMUT) export-cicd-stats
	cp python/mutants/mutmut-cicd-stats.json $(REPORTS)/mutation.json
	$(MUTMUT) results > $(CURDIR)/$(REPORTS)/mutation-survivors.txt
	$(SCRIPT) scripts/mutation_score.py --min $(MUTATION_MIN) $(REPORTS)/mutation.json

# Mutation testing of the crate's library with cargo-mutants and
# cargo-nextest, which nightly.yml runs in 4 shards. The binary, src/main.rs,
# is the command line that tests/cli.rs tests, and is not mutated.
#
# cargo-mutants copies only the crate, and the tests read ../spec, so the files
# of rust/ and spec/ that git tracks or would add are copied to
# $(RUST_MUTANTS)/tree and mutated in place there: the working tree is never
# changed. SHARD=k/n tests the kth of n shares, from 0, and leaves the score
# to the caller. cargo-mutants exits 2 when a mutant is missed and 3 when one
# times out, which the score counts; it fails the target on anything else,
# such as tests that fail before any mutant.
RUST_MUTANTS := $(REPORTS)/rust-mutation
rust-mutation:
	rm -rf $(RUST_MUTANTS)
	mkdir -p $(RUST_MUTANTS)/tree
	git ls-files -z --cached --others --exclude-standard rust spec | tar --null -T - -cf - | tar -xf - -C $(RUST_MUTANTS)/tree
	cd $(RUST_MUTANTS)/tree/rust && cargo mutants --in-place --exclude src/main.rs --test-tool nextest \
		--cargo-arg=--locked $(if $(SHARD),--shard $(SHARD)) --output $(CURDIR)/$(RUST_MUTANTS) \
		|| { status=$$?; test $$status -eq 2 -o $$status -eq 3; }
	$(if $(SHARD),,$(SCRIPT) scripts/mutation_score.py --tool cargo-mutants --min $(MUTATION_MIN) \
		$(RUST_MUTANTS)/mutants.out/outcomes.json)

# Every link in every Markdown file, external ones included, which nightly.yml
# runs. The docs target requests only those in the files a change touches.
links:
	$(SCRIPT) scripts/check_links.py --external $(MD_FILES)

# Time the planner micro-benchmarks. CI reports them and never gates on them.
bench-core:
	mkdir -p $(REPORTS)
	$(UV_RUN) pytest -m '' -p no:randomly --benchmark-enable \
		--benchmark-json=$(REPORTS)/benchmark-core.json python/tests/unit/test_planner_benchmarks.py

# The PostgreSQL JDBC driver that bench and spark-e2e give Spark, from Maven
# Central and checked by hash. Dependabot cannot see it, so its version and
# hash are pinned here only.
#
# make pgjdbc puts it in PGJDBC_JAR. A jar already there is used after its hash
# is checked, so a run downloads it only when it is missing. A download is
# checked before it takes the jar's name. With PGJDBC_DOWNLOAD=no, as ci.yml's
# spark-e2e legs pass with the jar from its pgjdbc job, a missing jar is an
# error instead of a request to Maven Central, which has refused some of many
# parallel downloads. curl retries every error. ci.yml's pgjdbc job and
# bench.yml cache the jar under the name that make pgjdbc-key prints.
PGJDBC_VERSION := 42.7.14
PGJDBC_SHA256 := 73914527305a40cce504b0d3d90b23caf565136912d607ae8ae7c5895512332c
PGJDBC_URL := https://repo1.maven.org/maven2/org/postgresql/postgresql/$(PGJDBC_VERSION)/postgresql-$(PGJDBC_VERSION).jar
PGJDBC_JAR := .pgjdbc/postgresql-$(PGJDBC_VERSION).jar
PGJDBC_DOWNLOAD ?= yes
pgjdbc:
	mkdir -p $(dir $(PGJDBC_JAR))
	if [[ ! -f $(PGJDBC_JAR) ]]; then \
		if [[ "$(PGJDBC_DOWNLOAD)" != yes ]]; then echo "$(PGJDBC_JAR) is missing"; exit 1; fi; \
		curl -fsSL --retry 5 --retry-all-errors -o $(PGJDBC_JAR).part $(PGJDBC_URL); \
		echo "$(PGJDBC_SHA256)  $(PGJDBC_JAR).part" | sha256sum --check --strict; \
		mv $(PGJDBC_JAR).part $(PGJDBC_JAR); \
	fi
	echo "$(PGJDBC_SHA256)  $(PGJDBC_JAR)" | sha256sum --check --strict

# Print the name of the driver's entry in the Actions cache. It changes with the
# version and the hash, so a new driver never meets an old jar.
pgjdbc-key:
	@echo pgjdbc-$(PGJDBC_VERSION)-$(PGJDBC_SHA256)

# The Spark benchmark (bench/README.md): build the skewed table, plan
# skewsplit's predicates with the package in the project environment, read the
# table in each way, and write $(REPORTS)/bench/ (RESULTS.md, the README
# headline and the per-task chart from Spark's event log). PySpark goes into its
# own environment from bench/requirements.txt, checked by hash, and Spark gets
# the driver above.
BENCH_ROWS ?= 15000000
BENCH_PARTITIONS ?= 16
BENCH_RUNS ?= 3
BENCH_PYTHON := 3.14
BENCH_VENV := .venv-bench
bench:
	@if [[ -z "$${PGHOST:-}" || -z "$${JAVA_HOME:-}" ]]; then \
		echo "bench needs PostgreSQL and Java (set PGHOST and JAVA_HOME). It runs in CI only."; \
		exit 1; \
	fi
	[[ "$(BENCH_ROWS)$(BENCH_PARTITIONS)$(BENCH_RUNS)" =~ ^[0-9]+$$ ]]
	mkdir -p $(REPORTS)
	rm -rf $(BENCH_VENV)
	uv venv --quiet --python $(BENCH_PYTHON) $(BENCH_VENV)
	uv pip install --quiet --python $(BENCH_VENV) --require-hashes -r bench/requirements.txt
	$(MAKE) --no-print-directory pgjdbc
	psql -v rows=$(BENCH_ROWS) -f bench/skewed_table.sql
	$(UV_RUN) python bench/plan.py --partitions $(BENCH_PARTITIONS) $(REPORTS)/bench-plans
	mkdir -p $(REPORTS)/spark-events
	$(BENCH_VENV)/bin/python bench/run.py --jdbc-jar $(PGJDBC_JAR) \
		--plans $(REPORTS)/bench-plans --event-log $(REPORTS)/spark-events \
		--partitions $(BENCH_PARTITIONS) --runs $(BENCH_RUNS) $(REPORTS)/bench.json
	$(SCRIPT) bench/bench_report.py $(REPORTS)/bench.json $(REPORTS)/spark-events $(REPORTS)/bench

# The oldest allowed versions of every direct dependency, in a separate
# environment so uv.lock is never touched.
py-lowest:
	rm -rf $(LOWEST_VENV)
	uv venv --quiet --python $(PYTHON) $(LOWEST_VENV)
	uv pip install --quiet --python $(LOWEST_VENV) --resolution lowest-direct \
		--group test -e python
	mkdir -p $(REPORTS)
	$(LOWEST_VENV)/bin/python -m pytest -p no:cacheprovider \
		--junitxml=$(REPORTS)/junit-py-lowest.xml

py-integration:
	@if [[ -z "$${SKEWSPLIT_PG_DSN:-}" ]]; then \
		echo "py-integration needs PostgreSQL (set SKEWSPLIT_PG_DSN). It runs in CI only."; \
		exit 1; \
	fi
	mkdir -p $(REPORTS)
	$(UV_RUN) coverage run -m pytest -m integration --junitxml=$(REPORTS)/junit-py-integration.xml

# The Spark tests (python/tests/spark/) with one Spark line, SPARK, in an
# environment of their own: the locked project and test tools, then PySpark
# from python/tests/spark/pyspark-$(SPARK)/requirements.txt, checked by hash.
SPARK ?= 4.3
SPARK_VENV := .venv-spark
SPARK_REQUIREMENTS := python/tests/spark/pyspark-$(SPARK)/requirements.txt
# What uv pip installs PySpark from. canary.yml passes a release that is not
# pinned yet, such as SPARK_INSTALL=pyspark==4.4.0.dev1, which has no hash.
SPARK_INSTALL ?= --require-hashes -r $(SPARK_REQUIREMENTS)
spark-e2e:
	@if [[ -z "$${SKEWSPLIT_PG_DSN:-}" || -z "$${JAVA_HOME:-}" ]]; then \
		echo "spark-e2e needs PostgreSQL and Java (set SKEWSPLIT_PG_DSN and JAVA_HOME). It runs in CI only."; \
		exit 1; \
	fi
	mkdir -p $(REPORTS)
	rm -rf $(SPARK_VENV)
	UV_PROJECT_ENVIRONMENT=$(SPARK_VENV) uv sync --frozen --quiet --python $(PYTHON)
	uv pip install --quiet --python $(SPARK_VENV) $(SPARK_INSTALL)
	$(MAKE) --no-print-directory pgjdbc
	SKEWSPLIT_SPARK=$(SPARK) SKEWSPLIT_PGJDBC_JAR=$(abspath $(PGJDBC_JAR)) \
		$(SPARK_VENV)/bin/python -m pytest -m spark --junitxml=$(REPORTS)/junit-spark-e2e.xml

# The size label for the changes since $(COMPARE). PR_BODY names a file with
# the pull request description, which a size/XXL change must justify.
PR_BODY ?=
pr-size:
	$(SCRIPT) scripts/pr_size.py $(COMPARE) HEAD $(PR_BODY)

# The pull request rules, checked against the event that started the workflow.
# Needs GITHUB_EVENT_PATH, GITHUB_REPOSITORY and GH_TOKEN, so it runs in CI only.
pr-hygiene:
	$(SCRIPT) scripts/pr_hygiene.py

clean:
	rm -rf dist $(REPORTS) .coverage .coverage.* .venv-smoke $(LOWEST_VENV) $(BENCH_VENV) $(SPARK_VENV) .pgjdbc \
		.mypy_cache .pytest_cache .ruff_cache .hypothesis .benchmarks python/mutants rust/target
