"""numeric columns without a declared scale split into ranges, with every strategy.

The planner finds the scale from the values, or orders the values by
position when they do not fit (spec section 2, ADR 0009).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg import sql

from skewsplit.core.codecs import codec_for
from skewsplit.postgres.catalog import find_column
from skewsplit.postgres.planning import plan
from skewsplit.postgres.verify import verify

if TYPE_CHECKING:
    from integration.conftest import Database
    from skewsplit.postgres.planning import Strategy

TABLE = "numeric_values"
ROWS = 30000
NULL_ROWS = 300
PARTITIONS = 8
# Each column is a plain numeric, filled by its expression of g, 1 to 30000;
# every hundredth row is NULL.
COLUMNS = {
    # Integers: the scale is 0.
    "k": "g",
    # Amounts with 0 to 3 digits after the point, some ending in zeros, as
    # 2.740 does: the scale is 3.
    "a": "round(g * 1.37, g % 4)",
    # Fractions such as 0.125 and integers as large as 3 x 10^44, which times
    # 10^3 do not fit in 128 bits: the ordinals are positions.
    "p": "CASE WHEN g % 2 = 0 THEN g * 1e40 ELSE g / 8.0 END",
    # NaN, Infinity and -Infinity: 300 rows each, with no ordinal.
    "s": (
        "CASE WHEN g % 100 = 1 THEN 'NaN' WHEN g % 100 = 2 THEN 'Infinity'"
        " WHEN g % 100 = 3 THEN '-Infinity' ELSE g / 4.0 END"
    ),
}
SPECIAL_ROWS = {"k": 0, "a": 0, "p": 0, "s": 900}
STRATEGIES: tuple[Strategy, ...] = ("statistics", "sample", "exact", "auto")
# The most rows of any histogram bucket, B of spec section 13, Accuracy, at
# most: the histogram holds fewer than 30000 rows. ANALYZE at statistics
# target 100 keeps 100 buckets; a sample of every row (section 14) keeps
# 1000, and exact quantiles (section 15) keep 10000. auto chooses the fresh
# statistics.
MOST_BUCKET_ROWS: dict[Strategy, int] = {"statistics": 300, "sample": 30, "exact": 3, "auto": 300}
# Texts PostgreSQL prints for a plain numeric: zeros at the end of the digits
# after the point, an exponent it expands, and more digits than 128 bits hold.
EDGES = (
    "1.50",
    "0.000",
    "-0.5",
    "1e-5",
    "-12345678901234567890123456789012345678901234567890",
    "0.00000000000000000000000000000000000000000000000001",
    "170141183460469231731687303715884105727",
    "170141183460469231731687303715884105728",
)


@pytest.fixture(scope="module")
def table(database: Database) -> str:
    """30000 rows of four plain numeric columns, 300 of them NULL in each.

    At statistics target 100, ANALYZE reads every row.
    """
    values = sql.SQL(", ").join(
        sql.SQL("CASE WHEN g % 100 = 0 THEN NULL ELSE ({}) END").format(sql.SQL(expression))
        for expression in COLUMNS.values()
    )
    columns = sql.SQL(", ").join(sql.SQL("{} numeric").format(sql.Identifier(c)) for c in COLUMNS)
    names = {"t": sql.Identifier(database.schema, TABLE), "columns": columns, "values": values}
    with psycopg.connect(database.dsn, autocommit=True) as admin:
        admin.execute("SET default_statistics_target = 100")
        for statement in (
            "CREATE TABLE {t} ({columns}) WITH (autovacuum_enabled = false)",
            "INSERT INTO {t} SELECT {values} FROM generate_series(1, 30000) AS g",
            # The inserts reach the statistics system before ANALYZE, which
            # then counts no change since: auto finds the statistics fresh.
            "SELECT pg_stat_force_next_flush()",
            "ANALYZE {t}",
            "SELECT pg_stat_force_next_flush()",
        ):
            admin.execute(sql.SQL(statement).format(**names))
    return f"{database.schema}.{TABLE}"


def test_the_column_has_no_scale(database: Database, table: str) -> None:
    with psycopg.connect(database.dsn) as conn:
        column = find_column(conn, table, "k")
    assert (column.type_name, column.scale, column.splittable) == ("numeric", None, True)


@pytest.mark.parametrize("column", list(COLUMNS))
@pytest.mark.parametrize("strategy", STRATEGIES)
def test_every_strategy_splits_a_numeric_column_into_ranges(
    database: Database, table: str, column: str, strategy: Strategy
) -> None:
    result = plan(database.dsn, table, column, PARTITIONS, strategy=strategy)
    assert result.scale is None
    source: Any = result.source
    if strategy == "auto":
        chosen = (source["auto"]["strategy"], source["auto"]["reason"])
        assert chosen == ("statistics", "statistics_fresh")
    codes = [warning["code"] for warning in source["warnings"]]
    assert ("special_values_left_out" in codes) == (SPECIAL_ROWS[column] > 0)
    kinds = [part.kind for part in result.parts]
    assert kinds[0] == "null"
    assert set(kinds[1:]) == {"range"}
    assert len(kinds) == PARTITIONS + 1
    found = verify(database.dsn, table, column, result.predicates, counts=True)
    # Every row matches exactly one predicate: NaN and the infinities too.
    assert found.ok, found
    assert found.total_rows == ROWS
    assert found.predicate_rows is not None
    assert found.predicate_rows[0] == result.parts[0].estimated_rows == NULL_ROWS
    if SPECIAL_ROWS[column]:
        # The ranges at the ends read the special values too, so their
        # estimates are not within 2 x B of their rows.
        assert result.total_rows == ROWS - SPECIAL_ROWS[column]
        return
    # Each range reads within 2 x B rows of its estimate (spec section 13, Accuracy).
    bound = 2 * MOST_BUCKET_ROWS[strategy]
    estimates = [part.estimated_rows for part in result.parts]
    for counted, estimated in zip(found.predicate_rows[1:], estimates[1:]):
        assert abs(counted - estimated) <= bound, (counted, estimated)


def test_the_text_form_is_what_postgres_prints(database: Database) -> None:
    """Each text PostgreSQL prints is a value of the codec, and its literal is that value again."""
    query = "SELECT v::numeric::text FROM unnest(%s::text[]) AS v"
    with psycopg.connect(database.dsn) as conn:
        texts = [row[0] for row in conn.execute(query, (list(EDGES),))]
        assert len(texts) == len(EDGES)
        codec = codec_for("numeric", None).for_values(texts)
        for text in texts:
            ordinal = codec.parse(text)
            literal = sql.SQL(codec.literal(ordinal))
            same = conn.execute(sql.SQL("SELECT {} = %s::numeric").format(literal), (text,))
            assert same.fetchone() == (True,), (text, codec.literal(ordinal))


def test_hash_predicates_still_split_a_numeric_column(database: Database, table: str) -> None:
    result = plan(database.dsn, table, "a", 4, method="hash")
    assert [part.kind for part in result.parts[1:]] == ["hash"] * 4
    source: Any = result.source
    assert "auto" not in source
    assert verify(database.dsn, table, "a", result.predicates).ok
