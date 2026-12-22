"""text and varchar columns split into ranges, with every strategy (spec section 2, ADR 0007)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from skewsplit.postgres.catalog import CatalogError, find_column, index_warnings, sorts_by_bytes
from skewsplit.postgres.planning import distribution, plan
from skewsplit.postgres.verify import verify

if TYPE_CHECKING:
    from collections.abc import Iterator

    from integration.conftest import Database
    from skewsplit.postgres.planning import Strategy

TABLE = "text_keys"
ROWS = 30000
NULL_ROWS = 300
DOMINANT_ROWS = 11700
PARTITIONS = 8
# The same values in three columns: one that sorts by bytes, and two in an ICU
# collation, of which only the first has an index in byte order.
BY_BYTES, INDEXED, NOT_INDEXED = "c", "o", "n"
COLLATED = {BY_BYTES: '"c"', INDEXED: '"o" COLLATE "C"', NOT_INDEXED: '"n" COLLATE "C"'}
# The most rows of any histogram bucket, as in test_uuid.py.
MOST_BUCKET_ROWS = {"pg_stats": 180, "sample": 18, "exact": 2}
# Characters that the C collation and others sort differently.
PROBE = ["", " ", "B", "Z", "_", "a", "ab", "b", "\u00e9", "\u0416", "\uff61", "\U0001f600"]


@pytest.fixture(scope="module")
def table(database: Database) -> str:
    """30000 rows: 300 NULL, 11700 at ``it's``, and 18000 distinct texts.

    The distinct ones start with a letter in either case, a quote, a
    backslash or a character outside ASCII, so byte order differs from the
    ICU collation's, and the literals need escapes. At statistics target 100,
    ANALYZE reads every row.
    """
    value = (
        "CASE WHEN g % 100 = 0 THEN NULL WHEN g % 5 < 2 THEN 'it''s'"
        " ELSE (ARRAY['Order ', 'order ', U&'\\00e9', U&'\\+01f600', '\\', '\"', ''''])[g % 7 + 1]"
        " || md5(g::text) END"
    )
    with psycopg.connect(database.dsn, autocommit=True) as admin:
        admin.execute("SET default_statistics_target = 100")
        names = {"t": sql.Identifier(database.schema, TABLE), "value": sql.SQL(value)}
        for statement in (
            (
                'CREATE TABLE {t} (c text COLLATE "C", o varchar(60) COLLATE "en-x-icu",'
                ' n text COLLATE "en-x-icu") WITH (autovacuum_enabled = false)'
            ),
            (
                "INSERT INTO {t} SELECT v, v, v"
                " FROM (SELECT {value} AS v FROM generate_series(1, 30000) AS g) AS s"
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


def scans(conn: psycopg.Connection[Any], column: str, predicate: str) -> list[str]:
    """The plan nodes of a partition's query when sequential scans are discouraged."""
    query = sql.SQL("EXPLAIN (FORMAT JSON) SELECT {} FROM {} WHERE {}").format(
        sql.Identifier(column), sql.Identifier(TABLE), sql.SQL(predicate)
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
def test_every_strategy_splits_a_text_column_into_ranges(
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
    assert result.type_name == "text"
    kinds = [part.kind for part in result.parts]
    assert kinds[0] == "null"
    assert kinds.count("value") == 1
    assert kinds.count("range") == PARTITIONS - 1
    value = kinds.index("value")
    assert result.predicates[value] == f"{COLLATED[column]} = 'it''s'"
    assert all(text.startswith(COLLATED[column]) for text in result.predicates[1:])
    found = verify(database.dsn, table, column, result.predicates, counts=True)
    assert found.ok, found
    assert found.total_rows == ROWS
    assert found.predicate_rows is not None
    # Every row was read, so the NULL and value predicates are exact, and each
    # range reads within 2 x B rows of its estimate (spec section 13, Accuracy).
    assert (found.predicate_rows[0], found.predicate_rows[value]) == (NULL_ROWS, DOMINANT_ROWS)
    bound = 2 * MOST_BUCKET_ROWS[source["statistics"]]
    for counted, part in zip(found.predicate_rows, result.parts):
        allowed = bound if part.kind == "range" else 0
        assert abs(counted - part.estimated_rows) <= allowed, (counted, part)


@pytest.mark.usefixtures("table")
@pytest.mark.parametrize("column", [BY_BYTES, INDEXED])
def test_every_partition_can_use_the_index(conn: psycopg.Connection[Any], column: str) -> None:
    result = plan(conn, TABLE, column, PARTITIONS, strategy="auto")
    for predicate in result.predicates:
        assert "Seq Scan" not in scans(conn, column, predicate), predicate


@pytest.mark.usefixtures("table")
def test_the_statistics_of_another_collation_are_an_error(conn: psycopg.Connection[Any]) -> None:
    for call in (
        lambda: plan(conn, TABLE, INDEXED, PARTITIONS),
        lambda: distribution(conn, TABLE, INDEXED, strategy="statistics"),
    ):
        with pytest.raises(CatalogError, match="en-x-icu, does not sort by bytes") as raised:
            call()
        assert raised.value.code == "collation_not_bytes"


@pytest.mark.usefixtures("table")
def test_a_filtered_read_of_a_text_column(conn: psycopg.Connection[Any]) -> None:
    where = "c < 'a'"
    result = plan(conn, TABLE, INDEXED, PARTITIONS, strategy="auto", where=where)
    source: Any = result.source
    assert source["auto"]["reason"] == "filter_given"
    assert verify(conn, TABLE, INDEXED, result.predicates, where=where).ok


@pytest.mark.parametrize("column", [BY_BYTES, INDEXED])
def test_hash_predicates_still_split_a_text_column(
    database: Database, table: str, column: str
) -> None:
    result = plan(database.dsn, table, column, 4, method="hash")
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
            assert "Seq Scan" not in scans(conn, NOT_INDEXED, predicate), predicate


@pytest.mark.parametrize(
    ("index", "serves"),
    [
        ('(v COLLATE "C")', True),
        ('(v COLLATE "C" DESC, w)', True),
        ("(v)", False),
        ('(v COLLATE "POSIX")', False),
        ('(w, v COLLATE "C")', False),
        ('(v COLLATE "C" text_pattern_ops)', False),
        ('(v COLLATE "C") WHERE w > 0', False),
        ('USING hash (v COLLATE "C")', False),
    ],
)
def test_which_indexes_serve_the_predicates(
    conn: psycopg.Connection[Any], index: str, *, serves: bool
) -> None:
    """The catalog query agrees with PostgreSQL's planner about each index."""
    with conn.transaction(force_rollback=True):
        conn.execute('CREATE TABLE text_indexes (v text COLLATE "en-x-icu", w integer)')
        conn.execute("INSERT INTO text_indexes SELECT g, g FROM generate_series(1, 1000) AS g")
        conn.execute(sql.SQL("CREATE INDEX ON text_indexes " + index))
        column = find_column(conn, "text_indexes", "v")
        assert (index_warnings(conn, column) == []) is serves
        conn.execute("SET LOCAL enable_seqscan = off")
        rows = conn.execute(
            "EXPLAIN SELECT v FROM text_indexes WHERE v COLLATE \"C\" < '2'"
        ).fetchall()
        # An index condition on v, rather than a filter on a full scan.
        conditions = [row[0] for row in rows if "Index Cond" in row[0] and "(v" in row[0]]
        # A later column of an index can be a condition too, but every entry is read.
        assert bool(conditions) is (serves or index.startswith("(w"))


@pytest.mark.parametrize("strategy", ["sample", "exact"])
def test_texts_that_the_collation_calls_equal_are_counted_apart(
    conn: psycopg.Connection[Any], strategy: Strategy
) -> None:
    with conn.transaction(force_rollback=True):
        conn.execute(
            "CREATE COLLATION ignore_case"
            " (provider = icu, locale = 'und-u-ks-level2', deterministic = false)"
        )
        conn.execute("CREATE TABLE text_cases (v text COLLATE ignore_case)")
        conn.execute(
            "INSERT INTO text_cases SELECT CASE WHEN g % 4 = 0 THEN 'KEY' ELSE 'key' END"
            " FROM generate_series(1, 1000) AS g"
        )
        data: Any = distribution(conn, "text_cases", "v", strategy=strategy)
        assert data["mcv"] == [{"value": "KEY", "rows": 250}, {"value": "key", "rows": 750}]
        result = plan(conn, "text_cases", "v", 4, strategy=strategy)
        found = verify(conn, "text_cases", "v", result.predicates, counts=True)
        assert found.ok
        assert found.predicate_rows == tuple(part.estimated_rows for part in result.parts)


def test_the_collations_said_to_sort_by_bytes_do(conn: psycopg.Connection[Any]) -> None:
    rows = conn.execute(
        "SELECT c.oid::regcollation::text, c.collname, c.collprovider::text, COALESCE("
        "c.collcollate, to_jsonb(c) ->> 'colllocale', to_jsonb(c) ->> 'colliculocale', '')"
        " FROM pg_collation c JOIN pg_database d ON d.datname = current_database()"
        " WHERE c.collprovider <> 'd' AND c.collencoding IN (-1, d.encoding)"
        " AND c.collnamespace = 'pg_catalog'::regnamespace"
    ).fetchall()
    claimed = {
        name: quoted for quoted, name, provider, loc in rows if sorts_by_bytes(provider, loc)
    }
    expected = {"C", "POSIX", "ucs_basic"}
    if conn.info.server_version >= 170000:
        expected.add("pg_c_utf8")
    assert expected <= set(claimed)
    assert "en-x-icu" not in claimed
    in_order = sorted(PROBE, key=lambda text: text.encode())
    for quoted in claimed.values():
        query = sql.SQL("SELECT v FROM unnest(%s::text[]) AS v ORDER BY v COLLATE {}").format(
            sql.SQL(quoted)
        )
        assert [row[0] for row in conn.execute(query, (PROBE[::-1],))] == in_order, quoted


# Each database's options, and the collation its text column then has: None
# when it sorts by bytes. An ICU database keeps a libc locale too, here C,
# which must not be taken for the order of its text.
DATABASES: dict[str, tuple[str, str | None]] = {
    "bytes": ("ENCODING 'UTF8' LOCALE_PROVIDER libc LOCALE 'C'", None),
    "icu": ("ENCODING 'UTF8' LOCALE_PROVIDER icu ICU_LOCALE 'en' LOCALE 'C'", "en"),
}
# PostgreSQL 17 and later have a provider of their own.
BUILTIN = ("ENCODING 'UTF8' LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8' LOCALE 'C'", None)


@pytest.fixture
def other_databases(database: Database) -> Iterator[dict[str, str]]:
    """Databases with other defaults, each with a text ``v`` and a char(4) ``w`` in ``t``."""
    options = {name: text for name, (text, _) in DATABASES.items()}
    options["latin1"] = "ENCODING 'LATIN1' LOCALE_PROVIDER libc LOCALE 'C'"
    with psycopg.connect(database.dsn, autocommit=True) as admin:
        if admin.info.server_version >= 170000:
            options["builtin"] = BUILTIN[0]
        made: dict[str, str] = {}
        try:
            for name, text in options.items():
                full = f"{database.schema}_{name}"
                admin.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE template0 {}").format(
                        sql.Identifier(full), sql.SQL(text)
                    )
                )
                made[name] = full
                with psycopg.connect(make_conninfo(database.dsn, dbname=full)) as conn:
                    conn.execute("CREATE TABLE t (v text, w char(4))")
                    conn.execute("INSERT INTO t SELECT g, g FROM generate_series(1, 1000) AS g")
            yield {name: make_conninfo(database.dsn, dbname=full) for name, full in made.items()}
        finally:
            for full in made.values():
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(full)))


def test_the_default_collation_is_the_databases(other_databases: dict[str, str]) -> None:
    expected = {**{name: collation for name, (_, collation) in DATABASES.items()}, "builtin": None}
    for name, dsn in other_databases.items():
        if name == "latin1":
            continue
        with psycopg.connect(dsn, autocommit=True) as conn:
            for column in ("v", "w"):
                assert find_column(conn, "t", column).collation == expected[name], name
                result = plan(conn, "t", column, 4, strategy="auto")
                assert all(
                    ('COLLATE "C"' in predicate) is (expected[name] is not None)
                    for predicate in result.predicates[1:]
                )
                assert verify(conn, "t", column, result.predicates).ok


def test_text_in_another_encoding_gets_hash_predicates(other_databases: dict[str, str]) -> None:
    with psycopg.connect(other_databases["latin1"], autocommit=True) as conn:
        for column in ("v", "w"):
            with pytest.raises(CatalogError) as raised:
                plan(conn, "t", column, 4, strategy="sample")
            assert raised.value.code == "unsupported_type"
            result = plan(conn, "t", column, 4, strategy="auto")
            source: Any = result.source
            assert source["auto"]["reason"] == "unsupported_type"
            assert verify(conn, "t", column, result.predicates).ok
