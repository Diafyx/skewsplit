"""Columns of a domain split into ranges as their base type, with every strategy.

A domain is a type with a name and, optionally, a CHECK constraint, a
collation and a type modifier, over a base type, which can be another domain.
PostgreSQL compares a domain's values with its base type's operators, so the
predicates of the base type read a column of the domain.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg import sql

from skewsplit.postgres.catalog import CatalogError, find_column
from skewsplit.postgres.planning import plan
from skewsplit.postgres.verify import verify

if TYPE_CHECKING:
    from collections.abc import Iterator

    from integration.conftest import Database
    from skewsplit.postgres.planning import Strategy

TABLE = "domain_keys"
ROWS = 20000
NULL_ROWS = 200
PARTITIONS = 8
# The domains of the columns below. net_cost and title are domains over
# domains: net_cost has the modifier of cost, title the collation of label.
DOMAINS = (
    ("order_id", "bigint CHECK (VALUE > 0)"),
    ("cost", "numeric(12, 2)"),
    ("net_cost", "{cost} CHECK (VALUE >= 0)"),
    ("code", 'char(10) COLLATE "C"'),
    ("label", 'varchar(60) COLLATE "en-x-icu"'),
    ("title", "{label}"),
    ("yes_no", "boolean"),
)
# Each column: its domain, the value it holds for row g, 1 to 20000, unless
# g is a multiple of 100, its spec type and scale, and its collation when that
# does not sort by bytes.
COLUMNS: dict[str, tuple[str, str, str, int | None, str | None]] = {
    "k": ("order_id", "g::bigint * 1000003", "int8", None, None),
    "a": ("cost", "round(g * 1.37, 2)", "numeric", 2, None),
    "p": ("net_cost", "round(g / 3.0, 2)", "numeric", 2, None),
    "c": ("code", "(ARRAY['a', 'B', '_'])[g % 3 + 1] || (g % 5000)::text", "bpchar", None, None),
    "t": ("label", "{text}", "text", None, "en-x-icu"),
    "u": ("title", "{text}", "text", None, "en-x-icu"),
    "v": ("label", "{text}", "text", None, None),
}
# v names its own collation, which takes the place of its domain's.
OWN_COLLATION = {"v": ' COLLATE "C"'}
# Texts that start with a letter in either case, a character outside ASCII or
# an underscore, so byte order differs from the ICU collation's.
TEXT = "(ARRAY['Order ', 'order ', U&'\\00e9', '_'])[g % 4 + 1] || md5(g::text)"
# t has an index in byte order; u has one in its own collation only.
INDEXES = ("k", "a", "c", 't COLLATE "C"', "u", "v")
BY_BYTES = ("k", "a", "p", "c", "v")
STRATEGIES: tuple[Strategy, ...] = ("statistics", "sample", "exact", "auto")


@pytest.fixture(scope="module")
def table(database: Database) -> str:
    """20000 rows of a column of each domain, 200 of them NULL in each.

    At statistics target 100, ANALYZE reads every row.
    """
    schema = database.schema
    names = {name: sql.Identifier(schema, name) for name, _ in DOMAINS}
    columns = sql.SQL(", ").join(
        sql.SQL("{} {}{}").format(
            sql.Identifier(column), names[spec[0]], sql.SQL(OWN_COLLATION.get(column, ""))
        )
        for column, spec in COLUMNS.items()
    )
    values = sql.SQL(", ").join(
        sql.SQL("CASE WHEN g % 100 = 0 THEN NULL ELSE {} END").format(
            sql.SQL(spec[1].format(text=TEXT))
        )
        for spec in COLUMNS.values()
    )
    t = sql.Identifier(schema, TABLE)
    with psycopg.connect(database.dsn, autocommit=True) as admin:
        admin.execute("SET default_statistics_target = 100")
        for name, definition in DOMAINS:
            base = sql.SQL(definition).format(**names)
            admin.execute(sql.SQL("CREATE DOMAIN {} AS {}").format(names[name], base))
        create = "CREATE TABLE {t} ({columns}, b {flag}) WITH (autovacuum_enabled = false)"
        admin.execute(sql.SQL(create).format(t=t, columns=columns, flag=names["yes_no"]))
        insert = "INSERT INTO {t} SELECT {values}, g % 3 = 0 FROM generate_series(1, 20000) AS g"
        admin.execute(sql.SQL(insert).format(t=t, values=values))
        # The inserts reach the statistics system before ANALYZE, which then
        # counts no change since: auto finds the statistics fresh.
        admin.execute("SELECT pg_stat_force_next_flush()")
        for index in INDEXES:
            admin.execute(sql.SQL("CREATE INDEX ON {} ({})").format(t, sql.SQL(index)))
        admin.execute(sql.SQL("ANALYZE {}").format(t))
        admin.execute("SELECT pg_stat_force_next_flush()")
    return f"{schema}.{TABLE}"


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


@pytest.mark.parametrize("column", list(COLUMNS))
def test_a_domain_is_found_as_its_base_type(
    conn: psycopg.Connection[Any], table: str, column: str
) -> None:
    _, _, type_name, scale, collation = COLUMNS[column]
    found = find_column(conn, table, column)
    assert (found.type_name, found.scale, found.splittable) == (type_name, scale, True)
    # The column's collation is the domain's, unless the column names its own.
    assert found.collation == collation


@pytest.mark.parametrize(
    ("column", "strategy"),
    [(column, strategy) for column in BY_BYTES for strategy in STRATEGIES]
    + [("t", "sample"), ("t", "exact"), ("t", "auto"), ("u", "auto")],
)
def test_every_strategy_splits_a_domain_column_into_ranges(
    database: Database, table: str, column: str, strategy: Strategy
) -> None:
    _, _, type_name, scale, collation = COLUMNS[column]
    result = plan(database.dsn, table, column, PARTITIONS, strategy=strategy)
    assert (result.type_name, result.scale) == (type_name, scale)
    source: Any = result.source
    if strategy == "auto":
        assert (source["auto"]["strategy"], source["auto"]["reason"]) == (
            ("statistics", "statistics_fresh")
            if collation is None
            else ("sample", "collation_not_bytes")
        )
    warned = [warning["code"] for warning in source["warnings"]]
    assert warned == (["collation_index_missing"] if column == "u" else [])
    kinds = [part.kind for part in result.parts]
    assert kinds[0] == "null"
    assert set(kinds[1:]) == {"range"}
    assert len(kinds) == PARTITIONS + 1
    expression = f'"{column}"' if collation is None else f'"{column}" COLLATE "C"'
    assert result.predicates[0] == f'"{column}" IS NULL'
    assert all(text.startswith(expression) for text in result.predicates[1:])
    found = verify(database.dsn, table, column, result.predicates, counts=True)
    # Every row matches exactly one predicate.
    assert found.ok, found
    assert found.total_rows == ROWS
    assert found.predicate_rows is not None
    assert found.predicate_rows[0] == result.parts[0].estimated_rows == NULL_ROWS


@pytest.mark.usefixtures("table")
def test_the_statistics_of_another_collation_are_an_error(conn: psycopg.Connection[Any]) -> None:
    with pytest.raises(CatalogError, match="en-x-icu, does not sort by bytes") as raised:
        plan(conn, TABLE, "t", PARTITIONS)
    assert raised.value.code == "collation_not_bytes"


@pytest.mark.usefixtures("table")
@pytest.mark.parametrize("column", ["k", "a", "c", "t", "v"])
def test_every_partition_can_use_the_index(conn: psycopg.Connection[Any], column: str) -> None:
    """The index of a domain column serves the predicates of its base type."""
    result = plan(conn, TABLE, column, PARTITIONS, strategy="auto")
    for predicate in result.predicates:
        assert "Seq Scan" not in scans(conn, column, predicate), predicate


@pytest.mark.parametrize(("column", "type_name"), [("k", "int8"), ("t", "text"), ("b", None)])
def test_hash_predicates_split_a_domain_column(
    database: Database, table: str, column: str, type_name: str | None
) -> None:
    result = plan(database.dsn, table, column, 4, method="hash")
    # A domain over a type ranges cannot split keeps the domain's name.
    assert result.type_name == (type_name or f"{database.schema}.yes_no")
    assert [part.kind for part in result.parts[1:]] == ["hash"] * 4
    found = verify(database.dsn, table, column, result.predicates, counts=True)
    assert found.ok, found
    assert found.total_rows == ROWS


def test_auto_plans_hash_predicates_for_a_domain_ranges_cannot_split(
    database: Database, table: str
) -> None:
    with pytest.raises(CatalogError) as raised:
        plan(database.dsn, table, "b", PARTITIONS)
    assert raised.value.code == "unsupported_type"
    assert f"is {database.schema}.yes_no, a domain over boolean;" in raised.value.message
    result = plan(database.dsn, table, "b", 4, strategy="auto")
    source: Any = result.source
    assert (source["auto"]["strategy"], source["auto"]["reason"]) == ("hash", "unsupported_type")
    assert verify(database.dsn, table, "b", result.predicates).ok
