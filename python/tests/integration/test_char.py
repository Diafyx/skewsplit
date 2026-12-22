"""char(n) columns split into ranges, with every strategy (spec section 2, ADR 0010).

PostgreSQL pads a char(n) value with spaces and compares it without them, so
its order is the byte order of the values without their trailing spaces. A
character below the space, such as a tab, before the padding is where that
order and the byte order of the padded values differ.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg import sql

from skewsplit.postgres.catalog import CatalogError, find_column, index_warnings
from skewsplit.postgres.planning import distribution, plan
from skewsplit.postgres.verify import verify

if TYPE_CHECKING:
    from collections.abc import Iterator

    from integration.conftest import Database
    from skewsplit.postgres.planning import Strategy

TABLE = "char_keys"
ROWS = 20000
NULL_ROWS = 200
DOMINANT_ROWS = 7800
PARTITIONS = 8
# The same values in three columns: one that sorts by bytes, and two in an ICU
# collation, of which only the first has an index in byte order.
BY_BYTES, INDEXED, NOT_INDEXED = "c", "o", "n"
COLLATED = {BY_BYTES: '"c"', INDEXED: '"o" COLLATE "C"', NOT_INDEXED: '"n" COLLATE "C"'}
TAB = chr(9)
# The text inside each quoted literal of a predicate.
LITERAL = re.compile(r"'((?:[^']|'')*)'")


@pytest.fixture(scope="module")
def table(database: Database) -> str:
    """20000 rows: 200 NULL, 7800 at ``it's``, and the rest two to each value.

    Each other value is a letter, a quote, a backslash or a character outside
    ASCII, then a number, and for half of the numbers also a tab: so both
    ``a17`` and ``a17`` followed by a tab are values, and as char(10) the
    first sorts before the second, though its padding sorts after the tab. At
    statistics target 100, ANALYZE reads every row.
    """
    value = (
        "CASE WHEN g % 100 = 0 THEN NULL WHEN g % 5 < 2 THEN 'it''s'"
        " ELSE (ARRAY['a', 'B', '_', U&'\\00e9', '''', '\\'])[g % 6 + 1] || (g % 6000)::text"
        " || CASE WHEN g % 12000 >= 6000 THEN chr(9) ELSE '' END END"
    )
    with psycopg.connect(database.dsn, autocommit=True) as admin:
        admin.execute("SET default_statistics_target = 100")
        names = {"t": sql.Identifier(database.schema, TABLE), "value": sql.SQL(value)}
        for statement in (
            (
                'CREATE TABLE {t} (c char(10) COLLATE "C", o char(10) COLLATE "en-x-icu",'
                ' n character(10) COLLATE "en-x-icu") WITH (autovacuum_enabled = false)'
            ),
            (
                "INSERT INTO {t} SELECT v, v, v"
                " FROM (SELECT {value} AS v FROM generate_series(1, 20000) AS g) AS s"
            ),
            # The inserts reach the statistics system before ANALYZE, which
            # then counts no change since: auto finds the statistics fresh.
            "SELECT pg_stat_force_next_flush()",
            "CREATE INDEX ON {t} (c)",
            'CREATE INDEX ON {t} (o COLLATE "C")',
            "CREATE INDEX ON {t} (n)",
            "ANALYZE {t}",
            "SELECT pg_stat_force_next_flush()",
        ):
            admin.execute(sql.SQL(statement).format(**names))
    return f"{database.schema}.{TABLE}"


@pytest.fixture
def conn(database: Database) -> Iterator[psycopg.Connection[Any]]:
    """A superuser connection whose search_path is the test schema."""
    with psycopg.connect(database.dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("SET search_path = {}").format(sql.Identifier(database.schema)))
        yield connection


def scans(conn: psycopg.Connection[Any], table: str, column: str, predicate: str) -> list[str]:
    """The plan nodes of a partition's query when sequential scans are discouraged."""
    query = sql.SQL("EXPLAIN (FORMAT JSON) SELECT {} FROM {} WHERE {}").format(
        sql.Identifier(column), sql.Identifier(table), sql.SQL(predicate)
    )
    with conn.transaction(force_rollback=True):
        conn.execute("SET LOCAL enable_seqscan = off")
        row = conn.execute(query).fetchone()
    assert row is not None
    found, nodes = [], [row[0][0]["Plan"]]
    while nodes:
        node = nodes.pop()
        found.append(node["Node Type"])
        nodes += node.get("Plans", [])
    return found


@pytest.mark.parametrize(
    ("column", "strategy"),
    [
        (BY_BYTES, "statistics"),
        (BY_BYTES, "sample"),
        (BY_BYTES, "exact"),
        (BY_BYTES, "auto"),
        (INDEXED, "sample"),
        (INDEXED, "exact"),
        (INDEXED, "auto"),
        (NOT_INDEXED, "auto"),
    ],
)
def test_every_strategy_splits_a_char_column_into_ranges(
    database: Database, table: str, column: str, strategy: Strategy
) -> None:
    result = plan(database.dsn, table, column, PARTITIONS, strategy=strategy)
    source: Any = result.source
    if strategy == "auto":
        assert (source["auto"]["strategy"], source["auto"]["reason"]) == (
            ("statistics", "statistics_fresh")
            if column == BY_BYTES
            else ("sample", "collation_not_bytes")
        )
    warned = [warning["code"] for warning in source["warnings"]]
    assert warned == (["collation_index_missing"] if column == NOT_INDEXED else [])
    assert result.type_name == "bpchar"
    kinds = [part.kind for part in result.parts]
    assert kinds[0] == "null"
    assert kinds.count("value") == 1
    assert kinds.count("range") == PARTITIONS - 1
    value = kinds.index("value")
    assert result.predicates[value] == f"{COLLATED[column]} = 'it''s'"
    assert all(text.startswith(COLLATED[column]) for text in result.predicates[1:])
    # No value the planner writes has the padding.
    literals = [found for text in result.predicates for found in LITERAL.findall(text)]
    assert literals
    assert not any(literal.endswith(" ") for literal in literals), literals
    found = verify(database.dsn, table, column, result.predicates, counts=True)
    assert found.ok, found
    assert found.total_rows == ROWS
    assert found.predicate_rows is not None
    assert (found.predicate_rows[0], found.predicate_rows[value]) == (NULL_ROWS, DOMINANT_ROWS)


@pytest.mark.usefixtures("table")
@pytest.mark.parametrize("column", [BY_BYTES, INDEXED])
def test_every_partition_can_use_the_index(conn: psycopg.Connection[Any], column: str) -> None:
    result = plan(conn, TABLE, column, PARTITIONS, strategy="auto")
    for predicate in result.predicates:
        assert "Seq Scan" not in scans(conn, TABLE, column, predicate), predicate


@pytest.mark.usefixtures("table")
def test_the_statistics_of_another_collation_are_an_error(conn: psycopg.Connection[Any]) -> None:
    with pytest.raises(CatalogError, match="en-x-icu, does not sort by bytes") as raised:
        plan(conn, TABLE, INDEXED, PARTITIONS)
    assert raised.value.code == "collation_not_bytes"


@pytest.mark.parametrize("column", [BY_BYTES, INDEXED])
def test_hash_predicates_still_split_a_char_column(
    database: Database, table: str, column: str
) -> None:
    result = plan(database.dsn, table, column, 4, method="hash")
    assert result.type_name == "bpchar"
    assert [part.kind for part in result.parts[1:]] == ["hash"] * 4
    assert verify(database.dsn, table, column, result.predicates).ok


def test_the_index_the_warning_asks_for_serves_the_predicates(
    conn: psycopg.Connection[Any], table: str
) -> None:
    column = find_column(conn, table, NOT_INDEXED)
    [warning] = index_warnings(conn, column)
    _, _, statement = str(warning["message"]).partition("create one with ")
    result = plan(conn, table, NOT_INDEXED, PARTITIONS, strategy="auto")
    with conn.transaction(force_rollback=True):
        # The statement is the plan's own advice, so it must run as it is.
        conn.execute(sql.SQL(statement))
        assert index_warnings(conn, column) == []
        for predicate in result.predicates[1:]:
            assert "Seq Scan" not in scans(conn, TABLE, NOT_INDEXED, predicate), predicate


@pytest.mark.parametrize(
    ("index", "serves"),
    [
        ('(v COLLATE "C")', True),
        ('(v COLLATE "C" DESC, w)', True),
        ("(v)", False),
        ('(v COLLATE "POSIX")', False),
        ('(v COLLATE "C" bpchar_pattern_ops)', False),
        ('((v::text) COLLATE "C")', False),
    ],
)
def test_which_indexes_serve_the_predicates(
    conn: psycopg.Connection[Any], index: str, *, serves: bool
) -> None:
    """The catalog query agrees with PostgreSQL's planner about each index of a char(n)."""
    with conn.transaction(force_rollback=True):
        conn.execute('CREATE TABLE char_indexes (v char(8) COLLATE "en-x-icu", w integer)')
        conn.execute("INSERT INTO char_indexes SELECT g, g FROM generate_series(1, 1000) AS g")
        conn.execute(sql.SQL("CREATE INDEX ON char_indexes " + index))
        column = find_column(conn, "char_indexes", "v")
        assert (index_warnings(conn, column) == []) is serves
        conn.execute("SET LOCAL enable_seqscan = off")
        rows = conn.execute(
            "EXPLAIN SELECT v FROM char_indexes WHERE v COLLATE \"C\" < '2'"
        ).fetchall()
        # An index condition on v, rather than a filter on a full scan.
        conditions = [row[0] for row in rows if "Index Cond" in row[0] and "(v" in row[0]]
        assert bool(conditions) is serves


@pytest.fixture
def tabs(conn: psycopg.Connection[Any]) -> Iterator[str]:
    """1200 rows of a char(3) in C: 100 NULL, and four values, one of them all spaces.

    ``a`` is stored as ``a`` and two spaces, given with or without them, and
    ``a`` followed by a tab as ``a``, a tab and a space. As char(3), ``a`` is
    the smaller; as text, its padding makes it the larger.
    """
    conn.execute('CREATE TABLE char_tabs (v char(3) COLLATE "C") WITH (autovacuum_enabled = false)')
    conn.execute(
        "INSERT INTO char_tabs SELECT CASE WHEN g <= 200 THEN 'a' WHEN g <= 400 THEN 'a  '"
        " WHEN g <= 700 THEN 'a' || chr(9) WHEN g <= 1000 THEN 'b' WHEN g <= 1100 THEN ''"
        " END FROM generate_series(1, 1200) AS g"
    )
    conn.execute("ANALYZE char_tabs")
    try:
        yield "char_tabs"
    finally:
        conn.execute("DROP TABLE char_tabs")


@pytest.mark.parametrize("strategy", ["sample", "exact"])
def test_a_tab_before_the_padding_sorts_after_the_value_without_it(
    conn: psycopg.Connection[Any], tabs: str, strategy: Strategy
) -> None:
    data: Any = distribution(conn, tabs, "v", strategy=strategy)
    assert data["type"] == "bpchar"
    assert "collate" not in data
    assert data["null_rows"] == 100
    # The values without their padding, in the order of char(3) in C.
    assert data["mcv"] == [
        {"value": "", "rows": 100},
        {"value": "a", "rows": 400},
        {"value": "a" + TAB, "rows": 300},
        {"value": "b", "rows": 300},
    ]
    assert data["histogram"] is None
    result = plan(conn, tabs, "v", 4, strategy=strategy)
    found = verify(conn, tabs, "v", result.predicates, counts=True)
    assert found.ok, found
    # Every row was read and every value is common, so the estimates are exact.
    assert found.predicate_rows == tuple(part.estimated_rows for part in result.parts)


@pytest.mark.parametrize("partitions", [2, 3, 4, 8])
def test_the_statistics_of_padded_values_plan_ranges(
    conn: psycopg.Connection[Any], tabs: str, partitions: int
) -> None:
    """pg_stats prints the padded values, which sort otherwise as text: a tab before a space."""
    result = plan(conn, tabs, "v", partitions, strategy="statistics")
    assert result.type_name == "bpchar"
    found = verify(conn, tabs, "v", result.predicates, counts=True)
    assert found.ok, found
    assert found.total_rows == 1200
