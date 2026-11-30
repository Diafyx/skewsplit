"""The README's recipe for splitting a dominant value with a second column (ADR 0005).

The recipe plans the second column for the rows of the dominant value, with
the value's predicate as the filter (spec section 18), and joins each of its
predicates to the value's predicate with AND. These tests run it in Python and
on the command line, and check that every row matches exactly one predicate of
the combined list.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg import sql

from skewsplit import cli, postgres

if TYPE_CHECKING:
    from integration.conftest import Database
    from skewsplit.postgres.planning import Method

README = Path(__file__).parents[3] / "README.md"
TABLE = "second_column"
ROWS = 10000
PARTITIONS = 8
# 5900 rows at the dominant value 42: every row of the 6000 with g % 10 < 6,
# except the 100 where customer_id is NULL. created_at is NULL in 200 of them.
VALUE = '"customer_id" = 42'
VALUE_ROWS = 5900
NULL_SECOND = 200
SETUP = (
    "CREATE TABLE {t} (customer_id integer, created_at date) WITH (autovacuum_enabled = false)",
    (
        "INSERT INTO {t} SELECT"
        " CASE WHEN g % 100 = 0 THEN NULL WHEN g % 10 < 6 THEN 42 ELSE g END,"
        " CASE WHEN g % 50 = 1 THEN NULL ELSE date '2026-01-01' + g % 365 END"
        " FROM generate_series(1, 10000) AS g"
    ),
    "ANALYZE {t}",
)
# The README's jq filter, which puts the second plan's predicates, joined to
# the value's, in place of the value's predicate.
JQ_FILTER = (
    '.predicates |= map(if .sql == "\\"customer_id\\" = 42" then ($inner[0].predicates[]'
    ' | .sql = "\\"customer_id\\" = 42 AND " + .sql) else . end)'
)


@pytest.fixture(scope="module")
def table(database: Database) -> str:
    with psycopg.connect(database.dsn, autocommit=True) as admin:
        name = sql.Identifier(database.schema, TABLE)
        for statement in SETUP:
            admin.execute(sql.SQL(statement).format(t=name))
    return f"{database.schema}.{TABLE}"


def combined(dsn: str, table: str, method: Method | None = None) -> tuple[list[str], int]:
    """The README's Python recipe; returns the predicates and how many the value got."""
    plan = postgres.plan(dsn, table, "customer_id", PARTITIONS)
    predicates = []
    joined = 0
    for part in plan.parts:
        if part.kind != "value":
            predicates.append(part.sql)
            continue
        shares = max(2, part.estimated_rows * PARTITIONS // plan.total_rows)
        if method == "hash":
            inner = postgres.plan(dsn, table, "created_at", shares, method="hash", where=part.sql)
        else:
            inner = postgres.plan(
                dsn, table, "created_at", shares, strategy="sample", where=part.sql
            )
        predicates += [f"{part.sql} AND {predicate}" for predicate in inner.predicates]
        joined += len(inner.predicates)
    return predicates, joined


@pytest.mark.parametrize("method", ["range", "hash"])
def test_every_row_matches_exactly_one_combined_predicate(
    database: Database, table: str, method: Method
) -> None:
    predicates, joined = combined(database.dsn, table, method)
    found = postgres.verify(database.dsn, table, "customer_id", predicates, counts=True)
    assert found.ok, found
    assert found.total_rows == ROWS
    assert found.predicate_rows is not None
    rows = dict(zip(predicates, found.predicate_rows))
    split = {sql: count for sql, count in rows.items() if sql.startswith(f"{VALUE} AND ")}
    # The value's one predicate became several, which hold all of its rows.
    assert VALUE not in rows
    assert len(split) == joined
    assert joined >= 3
    assert sum(split.values()) == VALUE_ROWS
    assert split[f'{VALUE} AND "created_at" IS NULL'] == NULL_SECOND
    if method == "range":
        # Ranges over distinct dates: no range of the value is empty.
        assert min(split.values()) > 0


def test_the_command_line_recipe_verifies(
    capsys: pytest.CaptureFixture[str], database: Database, table: str, tmp_path: Path
) -> None:
    assert f"jq --slurpfile inner inner.json '{JQ_FILTER}'" in README.read_text(encoding="utf-8")
    common = ["--dsn", database.dsn, "--table", table, "--format", "json"]
    for name, argv in {
        "plan.json": ["--column", "customer_id", "--partitions", str(PARTITIONS)],
        "inner.json": [
            *("--column", "created_at", "--partitions", "4"),
            *("--strategy", "sample", "--where", VALUE),
        ],
    }.items():
        assert cli.main(["plan", *common, *argv]) == cli.OK
        (tmp_path / name).write_text(capsys.readouterr().out, encoding="utf-8")
    jq = shutil.which("jq")
    assert jq is not None, "the README's recipe needs jq"
    arguments = [jq, "--slurpfile", "inner", "inner.json", JQ_FILTER, "plan.json"]
    joined = subprocess.run(  # noqa: S603 -- jq with the README's filter
        arguments, cwd=tmp_path, capture_output=True, check=True, text=True, timeout=60
    )
    (tmp_path / "combined.json").write_text(joined.stdout, encoding="utf-8")
    plan: Any = json.loads(joined.stdout)
    sqls = [predicate["sql"] for predicate in plan["predicates"]]
    assert VALUE not in sqls
    assert sum(sql.startswith(f"{VALUE} AND ") for sql in sqls) >= 3
    argv = ["verify", "--dsn", database.dsn, "--table", table, "--plan"]
    code = cli.main([*argv, str(tmp_path / "combined.json"), "--counts"])
    out = capsys.readouterr().out
    assert code == cli.OK, out
    assert out.startswith(f"OK: each of the {ROWS} rows of ")
