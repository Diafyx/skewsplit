"""uuid columns split into ranges, with every strategy (spec section 2, ADR 0004)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg import sql

from skewsplit.postgres.planning import plan
from skewsplit.postgres.verify import verify

if TYPE_CHECKING:
    from integration.conftest import Database
    from skewsplit.postgres.planning import Strategy

TABLE = "uuid_keys"
NIL = "00000000-0000-0000-0000-000000000000"
ROWS = 30000
PARTITIONS = 8
# The most rows of any histogram bucket, B of spec section 13, Accuracy, for
# the 18000 rows outside the common value. ANALYZE at statistics target 100
# keeps 100 buckets; a sample of every row (section 14) keeps 1000, and exact
# quantiles (section 15) keep 10000. auto chooses the fresh statistics.
MOST_BUCKET_ROWS: dict[Strategy, int] = {"statistics": 180, "sample": 18, "exact": 2, "auto": 180}


@pytest.fixture(scope="module")
def table(database: Database) -> str:
    """30000 rows: 300 NULL, 11700 at the nil uuid, and 18000 distinct uuids from md5.

    The nil uuid, the smallest of all, is a dominant value. At statistics
    target 100, ANALYZE reads every row, so the statistics are exact.
    """
    with psycopg.connect(database.dsn, autocommit=True) as admin:
        admin.execute("SET default_statistics_target = 100")
        names = {"t": sql.Identifier(database.schema, TABLE), "nil": sql.Literal(NIL)}
        for statement in (
            "CREATE TABLE {t} (v uuid) WITH (autovacuum_enabled = false)",
            (
                "INSERT INTO {t} SELECT CASE WHEN g % 100 = 0 THEN NULL"
                " WHEN g % 5 < 2 THEN {nil}::uuid ELSE md5(g::text)::uuid END"
                " FROM generate_series(1, 30000) AS g"
            ),
            # The inserts reach the statistics system before ANALYZE, which
            # then counts no change since: auto finds the statistics fresh.
            "SELECT pg_stat_force_next_flush()",
            "CREATE INDEX ON {t} (v)",
            "ANALYZE {t}",
            "SELECT pg_stat_force_next_flush()",
        ):
            admin.execute(sql.SQL(statement).format(**names))
    return f"{database.schema}.{TABLE}"


def scans(database: Database, predicate: str) -> list[str]:
    """The plan nodes of a partition's query when sequential scans are discouraged."""
    query = sql.SQL("EXPLAIN (FORMAT JSON) SELECT v FROM {} WHERE {}").format(
        sql.Identifier(database.schema, TABLE), sql.SQL(predicate)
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


@pytest.mark.parametrize("strategy", list(MOST_BUCKET_ROWS))
def test_every_strategy_splits_a_uuid_column_into_ranges(
    database: Database, table: str, strategy: Strategy
) -> None:
    result = plan(database.dsn, table, "v", PARTITIONS, strategy=strategy)
    source: Any = result.source
    if strategy == "auto":
        chosen = (source["auto"]["strategy"], source["auto"]["reason"])
        assert chosen == ("statistics", "statistics_fresh")
    kinds = [part.kind for part in result.parts]
    assert kinds[:3] == ["null", "range", "value"]
    assert set(kinds[3:]) == {"range"}
    assert len(kinds) == PARTITIONS + 1
    assert result.predicates[1:3] == [f"\"v\" < '{NIL}'::uuid", f"\"v\" = '{NIL}'::uuid"]
    found = verify(database.dsn, table, "v", result.predicates, counts=True)
    assert found.ok
    assert found.total_rows == ROWS
    assert found.predicate_rows is not None
    # Every row was read, so the NULL and value predicates are exact, and each
    # range reads within 2 x B rows of its estimate (spec section 13, Accuracy).
    assert found.predicate_rows[:3] == (300, 0, 11700)
    estimates = [part.estimated_rows for part in result.parts]
    assert estimates[:3] == [300, 0, 11700]
    bound = 2 * MOST_BUCKET_ROWS[strategy]
    for counted, estimated in zip(found.predicate_rows[3:], estimates[3:]):
        assert abs(counted - estimated) <= bound, (counted, estimated)


@pytest.mark.usefixtures("table")
def test_every_partition_can_use_the_index(database: Database) -> None:
    result = plan(database.dsn, f"{database.schema}.{TABLE}", "v", PARTITIONS)
    for predicate in result.predicates:
        assert "Seq Scan" not in scans(database, predicate), predicate


def test_hash_predicates_still_split_a_uuid_column(database: Database, table: str) -> None:
    result = plan(database.dsn, table, "v", 4, method="hash")
    assert [part.kind for part in result.parts[1:]] == ["hash"] * 4
    source: Any = result.source
    assert "auto" not in source
    assert verify(database.dsn, table, "v", result.predicates).ok
