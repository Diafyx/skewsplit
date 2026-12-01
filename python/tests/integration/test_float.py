"""float4 and float8 columns split into ranges, with every strategy (spec section 2, ADR 0006)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg import sql

from skewsplit.core.codecs import codec_for
from skewsplit.postgres.planning import plan
from skewsplit.postgres.verify import verify

if TYPE_CHECKING:
    from integration.conftest import Database
    from skewsplit.postgres.planning import Strategy

TABLE = "float_values"
ROWS = 30000
NULL_ROWS = 300
# 0 and -0, which PostgreSQL treats as equal: 38 of every 100 rows.
ZERO_ROWS = 11400
# NaN, Infinity and -Infinity: 300 rows each, with no ordinal.
SPECIAL_ROWS = 900
PARTITIONS = 8
STRATEGIES: tuple[Strategy, ...] = ("statistics", "sample", "exact", "auto")
COLUMNS = {"r": "float4", "d": "float8"}
# Texts at the edges of PostgreSQL's layout, a tie of two shortest texts
# (33539.0625 and 2097152.25 as a float4), values whose nearest short text is
# exactly halfway to a neighbour, which PostgreSQL never prints (724435968
# and 54954088 as a float4, 6.91e21 and 3.3e22 as a float8), then the limits
# of each type.
EDGES = (
    "0.0001",
    "0.00001",
    "99999",
    "100000",
    "999999",
    "1000000",
    "123456.7",
    "100000000000000",
    "1000000000000000",
    "123456789012345.6",
    "33539.0625",
    "2097152.25",
    "724435968",
    "54954088",
    "6.91e21",
    "3.3e22",
    "0.1",
    "-2.5",
)
LIMITS = {
    "float4": ("1e-45", "1.17549435e-38", "3.4028235e38", "-3.4028235e38"),
    "float8": ("5e-324", "2.2250738585072014e-308", "1.7976931348623157e308", "-1e-45"),
}


@pytest.fixture(scope="module")
def table(database: Database) -> str:
    """30000 rows of a real and a double precision column, the same values in both.

    300 rows are NULL, 900 are NaN, Infinity or -Infinity, and 11400 are 0 or
    -0, a dominant value. The other 17400 spread from 1e-10 to 1e10 in size,
    with both signs. At statistics target 100, ANALYZE reads every row.
    """
    value = (
        "CASE WHEN g % 100 = 0 THEN NULL"
        " WHEN g % 100 = 1 THEN 'NaN'"
        " WHEN g % 100 = 2 THEN 'Infinity'"
        " WHEN g % 100 = 3 THEN '-Infinity'"
        " WHEN g % 5 < 2 THEN CASE WHEN g % 2 = 0 THEN '-0' ELSE '0' END"
        " ELSE (CASE WHEN g % 3 = 0 THEN -1 ELSE 1 END"
        " * power(10::float8, (g % 997) / 50.0 - 10))::text END"
    )
    with psycopg.connect(database.dsn, autocommit=True) as admin:
        admin.execute("SET default_statistics_target = 100")
        names = {"t": sql.Identifier(database.schema, TABLE), "value": sql.SQL(value)}
        for statement in (
            "CREATE TABLE {t} (r real, d double precision) WITH (autovacuum_enabled = false)",
            (
                "INSERT INTO {t} SELECT v::real, v::double precision"
                " FROM (SELECT {value} AS v FROM generate_series(1, 30000) AS g) AS s"
            ),
            # The inserts reach the statistics system before ANALYZE, which
            # then counts no change since: auto finds the statistics fresh.
            "SELECT pg_stat_force_next_flush()",
            "CREATE INDEX ON {t} (r)",
            "CREATE INDEX ON {t} (d)",
            "ANALYZE {t}",
            "SELECT pg_stat_force_next_flush()",
        ):
            admin.execute(sql.SQL(statement).format(**names))
    return f"{database.schema}.{TABLE}"


def scans(database: Database, column: str, predicate: str) -> list[str]:
    """The plan nodes of a partition's query when sequential scans are discouraged."""
    query = sql.SQL("EXPLAIN (FORMAT JSON) SELECT {} FROM {} WHERE {}").format(
        sql.Identifier(column), sql.Identifier(database.schema, TABLE), sql.SQL(predicate)
    )
    with psycopg.connect(database.dsn) as conn:
        conn.execute("SET LOCAL enable_seqscan = off")
        row = conn.execute(query).fetchone()
    assert row is not None
    found, nodes = [], [row[0][0]["Plan"]]
    while nodes:
        node = nodes.pop()
        found.append(node["Node Type"])
        nodes += node.get("Plans", [])
    return found


@pytest.mark.parametrize("column", list(COLUMNS))
@pytest.mark.parametrize("strategy", STRATEGIES)
def test_every_strategy_splits_a_float_column_into_ranges(
    database: Database, table: str, column: str, strategy: Strategy
) -> None:
    result = plan(database.dsn, table, column, PARTITIONS, strategy=strategy)
    source: Any = result.source
    if strategy == "auto":
        chosen = (source["auto"]["strategy"], source["auto"]["reason"])
        assert chosen == ("statistics", "statistics_fresh")
    assert "special_values_left_out" in [warning["code"] for warning in source["warnings"]]
    kinds = [part.kind for part in result.parts]
    assert kinds[0] == "null"
    assert kinds.count("value") == 1
    assert set(kinds) == {"null", "range", "value"}
    value = f"'0'::{COLUMNS[column]}"
    assert f'"{column}" = {value}' in result.predicates
    found = verify(database.dsn, table, column, result.predicates, counts=True)
    # Every row matches exactly one predicate: NaN, the infinities and -0 too.
    assert found.ok, found
    assert found.total_rows == ROWS
    assert found.predicate_rows is not None
    counted = dict(zip(kinds, found.predicate_rows))
    assert (counted["null"], counted["value"]) == (NULL_ROWS, ZERO_ROWS)
    ranges = sum(rows for kind, rows in zip(kinds, found.predicate_rows) if kind == "range")
    assert ranges == ROWS - NULL_ROWS - ZERO_ROWS


@pytest.mark.parametrize("column", list(COLUMNS))
def test_exact_quantiles_count_the_special_values(
    database: Database, table: str, column: str
) -> None:
    result = plan(database.dsn, table, column, PARTITIONS, strategy="exact")
    source: Any = result.source
    assert source["unestimated_rows"] == SPECIAL_ROWS


@pytest.mark.usefixtures("table")
@pytest.mark.parametrize("column", list(COLUMNS))
def test_every_partition_can_use_the_index(database: Database, column: str) -> None:
    result = plan(database.dsn, f"{database.schema}.{TABLE}", column, PARTITIONS)
    for predicate in result.predicates:
        assert "Seq Scan" not in scans(database, column, predicate), predicate


@pytest.mark.parametrize("type_name", list(COLUMNS.values()))
def test_the_text_form_is_what_postgres_prints(database: Database, type_name: str) -> None:
    """Spec section 2's text form is PostgreSQL's, at the edges of its layout.

    Each text PostgreSQL prints must be the codec's text form of that value,
    and the codec's literal must give PostgreSQL the same value back.
    """
    codec = codec_for(type_name, None)
    cast = sql.SQL(type_name)
    query = sql.SQL("SELECT v::{t}::text FROM unnest(%s::text[]) AS v").format(t=cast)
    with psycopg.connect(database.dsn) as conn:
        conn.execute("SELECT pg_catalog.set_config('extra_float_digits', '1', true)")
        values = [*EDGES, *LIMITS[type_name]]
        texts = [row[0] for row in conn.execute(query, (values,))]
        assert len(texts) == len(values)
        for text in texts:
            ordinal = codec.parse(text)
            assert codec.text(ordinal) == text
            literal = sql.SQL(codec.literal(ordinal))
            same = conn.execute(sql.SQL("SELECT {}::text = %s").format(literal), (text,)).fetchone()
            assert same == (True,), (text, codec.literal(ordinal))


def test_hash_predicates_still_split_a_float_column(database: Database, table: str) -> None:
    result = plan(database.dsn, table, "d", 4, method="hash")
    assert [part.kind for part in result.parts[1:]] == ["hash"] * 4
    source: Any = result.source
    assert "auto" not in source
    assert verify(database.dsn, table, "d", result.predicates).ok
