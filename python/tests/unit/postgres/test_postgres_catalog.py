"""The catalog lookups against a fake connection.

The queries themselves run against every supported PostgreSQL version in
tests/integration; these tests cover how their results are read.
"""

from __future__ import annotations

import datetime as dt
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import psycopg
import pytest
from psycopg import errors
from psycopg.rows import tuple_row

from skewsplit.postgres.catalog import (
    CatalogError,
    Column,
    TableFacts,
    column_type,
    find_column,
    index_warnings,
    sorts_by_bytes,
    table_facts,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from typing_extensions import Self


class FakeCursor:
    def __init__(self, conn: FakeConnection) -> None:
        self.conn = conn
        self.row: object = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.conn.closed_cursors += 1

    def execute(self, query: str, params: dict[str, object]) -> FakeCursor:
        self.conn.queries.append((query, params))
        result = self.conn.results.pop(0)
        if isinstance(result, Exception):
            raise result
        self.row = result
        return self

    def fetchone(self) -> object:
        return self.row


class FakeConnection:
    """Answers each query with the next result: a row, None or an error to raise."""

    def __init__(self, *results: object) -> None:
        self.results = list(results)
        self.queries: list[tuple[str, dict[str, object]]] = []
        self.transactions = 0
        self.closed_cursors = 0

    def cursor(self, *, row_factory: object) -> FakeCursor:
        assert row_factory is tuple_row
        return FakeCursor(self)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.transactions += 1
        yield


def connect(*results: object) -> tuple[FakeConnection, psycopg.Connection[Any]]:
    fake = FakeConnection(*results)
    return fake, cast("psycopg.Connection[Any]", fake)


def numeric_typmod(precision: int, scale: int) -> int:
    return ((precision << 16) | (scale & 0x7FF)) + 4


def catalog_row(  # noqa: PLR0913 -- one keyword per column of the query
    *,
    kind: str = "r",
    type_oid: int | None = 23,
    typmod: int = -1,
    sql_type: str = "integer",
    base_type: str | None = None,
    can_read: bool | None = True,
    rls_active: bool = False,
    encoding: str = "UTF8",
    collation: tuple[str | None, str | None, str | None] = (None, None, None),
) -> tuple[object, ...]:
    return (
        16384,
        kind,
        "sales",
        "Orders",
        'sales."Orders"',
        rls_active,
        type_oid,
        typmod,
        sql_type,
        # A column of a domain has the domain's name, then its base type's.
        sql_type if base_type is None else base_type,
        can_read,
        encoding,
        *collation,
    )


def error_of(*results: object, table: str = 'sales."Orders"', column: str = "id") -> CatalogError:
    _, conn = connect(*results)
    with pytest.raises(CatalogError) as caught:
        find_column(conn, table, column)
    return caught.value


@pytest.mark.parametrize(
    ("type_oid", "typmod", "expected"),
    [
        (21, -1, ("int2", None)),
        (23, -1, ("int4", None)),
        (20, -1, ("int8", None)),
        (1082, -1, ("date", None)),
        (1114, -1, ("timestamp", None)),
        (1114, 3, ("timestamp", None)),
        (1184, 6, ("timestamptz", None)),
        (2950, -1, ("uuid", None)),
        (700, -1, ("float4", None)),
        (701, -1, ("float8", None)),
        (1700, numeric_typmod(12, 2), ("numeric", 2)),
        (1700, numeric_typmod(1000, 1000), ("numeric", 1000)),
        (1700, numeric_typmod(1, 0), ("numeric", 0)),
        # A negative scale rounds to tens, hundreds and so on: the values are integers.
        (1700, numeric_typmod(5, -2), ("numeric", 0)),
        (1700, numeric_typmod(1000, -1000), ("numeric", 0)),
        # No declared precision and scale: the planner finds the scale from the values.
        (1700, -1, ("numeric", None)),
        (25, -1, ("text", None)),
        (1043, -1, ("text", None)),
        (1043, 24, ("text", None)),
        # char(n), and bpchar without a length: text without its trailing spaces.
        (1042, 7, ("bpchar", None)),
        (1042, -1, ("bpchar", None)),
        # name has its own comparison.
        (19, -1, None),
        (16, -1, None),
        (1007, -1, None),
    ],
)
def test_column_type(type_oid: int, typmod: int, expected: tuple[str, int | None] | None) -> None:
    assert column_type(type_oid, typmod) == expected


def test_numeric_typmod_matches_postgres() -> None:
    # SELECT atttypmod for numeric(12, 2) and numeric(5, -2) in PostgreSQL.
    assert numeric_typmod(12, 2) == 786438
    assert numeric_typmod(5, -2) == 329730


def test_find_column() -> None:
    fake, conn = connect(catalog_row())
    assert find_column(conn, 'sales."Orders"', "id") == Column(
        schema="sales",
        table="Orders",
        name="id",
        qualified='sales."Orders"',
        type_name="int4",
        scale=None,
        relid=16384,
    )
    [(query, params)] = fake.queries
    assert "to_regclass(%(table)s)" in query
    assert "a.attname = %(column)s" in query
    assert "WITH RECURSIVE" in query
    assert "typbasetype" in query
    assert params == {"table": 'sales."Orders"', "column": "id"}
    assert (fake.transactions, fake.closed_cursors) == (1, 1)


@pytest.mark.parametrize("kind", ["r", "p", "m", "f"])
def test_find_column_reads_every_kind_with_statistics(kind: str) -> None:
    row = catalog_row(kind=kind, type_oid=1700, typmod=numeric_typmod(10, 3))
    column = find_column(connect(row)[1], "t", "id")
    assert (column.type_name, column.scale) == ("numeric", 3)


@pytest.mark.parametrize(
    ("kind", "what"),
    [
        ("v", "a view"),
        ("S", "a sequence"),
        ("i", "an index"),
        ("I", "a partitioned index"),
        ("c", "a composite type"),
        ("t", "a TOAST table"),
        ("x", "of kind 'x'"),
    ],
)
def test_other_kinds_are_not_tables(kind: str, what: str) -> None:
    error = error_of(catalog_row(kind=kind))
    assert error.code == "not_a_table"
    assert error.message.startswith(f'sales."Orders" is {what}; skewsplit reads tables,')


def test_a_missing_table() -> None:
    error = error_of(None, table="nope")
    assert error.code == "table_not_found"
    assert error.message == "no table 'nope' (check the name and the search_path)"


@pytest.mark.parametrize(
    "error_class", [errors.InvalidName, errors.SyntaxError, errors.FeatureNotSupported]
)
def test_a_name_postgres_cannot_read(error_class: type[psycopg.Error]) -> None:
    error = error_of(error_class("bad name"), table="a.b.c.d")
    assert error.code == "table_not_found"
    assert error.message == "'a.b.c.d' is not a valid table name: bad name"
    assert isinstance(error.__cause__, error_class)


def test_a_schema_the_role_cannot_use() -> None:
    denied = errors.InsufficientPrivilege("permission denied for schema hidden")
    error = error_of(denied, table="hidden.t")
    assert error.code == "permission_denied"
    assert error.message == (
        "the current role cannot look up 'hidden.t': permission denied for schema hidden"
    )


def test_other_database_errors_pass_through() -> None:
    lost = psycopg.OperationalError("the connection is lost")
    _, conn = connect(lost)
    with pytest.raises(psycopg.OperationalError, match="the connection is lost"):
        find_column(conn, "t", "id")


@pytest.mark.parametrize(
    ("table", "column", "code"),
    [("t\0", "id", "table_not_found"), ("t", "i\0d", "column_not_found")],
)
def test_names_with_nul_are_never_sent(table: str, column: str, code: str) -> None:
    fake, conn = connect()
    with pytest.raises(CatalogError, match="names cannot contain U\\+0000") as caught:
        find_column(conn, table, column)
    assert caught.value.code == code
    assert fake.queries == []


def test_a_missing_column() -> None:
    error = error_of(catalog_row(type_oid=None, can_read=None), column="Nope")
    assert error.code == "column_not_found"
    assert error.message == "sales.\"Orders\" has no column 'Nope'"


@pytest.mark.parametrize(
    ("type_oid", "typmod", "sql_type"),
    [(16, -1, "boolean"), (19, -1, "name"), (1083, -1, "time without time zone")],
)
def test_an_unsupported_type(type_oid: int, typmod: int, sql_type: str) -> None:
    error = error_of(catalog_row(type_oid=type_oid, typmod=typmod, sql_type=sql_type))
    assert error.code == "unsupported_type"
    assert error.message == (
        f"column 'id' of sales.\"Orders\" is {sql_type}; skewsplit splits smallint, integer,"
        " bigint, real, double precision, numeric, date, timestamp, timestamp with time zone,"
        " uuid, and text, character varying and character in a UTF-8 database"
    )


# Domains: the query gives the base type and its modifier, and the domain's name.


@pytest.mark.parametrize(
    ("type_oid", "typmod", "base_type", "expected"),
    [
        (20, -1, "bigint", ("int8", None)),
        (1700, numeric_typmod(12, 2), "numeric(12,2)", ("numeric", 2)),
        (1700, -1, "numeric", ("numeric", None)),
        (1043, 64, "character varying(60)", ("text", None)),
        (1042, 7, "character(3)", ("bpchar", None)),
    ],
)
def test_a_domain_is_split_as_its_base_type(
    type_oid: int, typmod: int, base_type: str, expected: tuple[str, int | None]
) -> None:
    row = catalog_row(type_oid=type_oid, typmod=typmod, sql_type="sales.code", base_type=base_type)
    found = find_column(connect(row)[1], 'sales."Orders"', "id")
    assert (found.type_name, found.scale, found.splittable) == (*expected, True)
    # The spec input names the base type, never the domain.
    assert found.input_fields()["type"] == expected[0]
    hashed = find_column(connect(row)[1], 'sales."Orders"', "id", any_type=True)
    assert (hashed.type_name, hashed.scale) == expected


def test_a_domain_over_text_keeps_its_collation() -> None:
    row = catalog_row(
        type_oid=25,
        sql_type="sales.label",
        base_type="text",
        collation=("i", "en", "en-x-icu"),
    )
    found = find_column(connect(row)[1], 'sales."Orders"', "id")
    assert (found.type_name, found.collation) == ("text", "en-x-icu")
    assert found.expression.as_string(None) == '"id" COLLATE "C"'


def test_a_domain_over_an_unsupported_type_names_both() -> None:
    row = catalog_row(type_oid=16, sql_type="sales.flag", base_type="boolean")
    error = error_of(row)
    assert error.code == "unsupported_type"
    assert error.message.startswith(
        "column 'id' of sales.\"Orders\" is sales.flag, a domain over boolean; skewsplit splits"
    )
    # Hash predicates keep the name the column was declared with.
    found = find_column(connect(row)[1], 'sales."Orders"', "id", any_type=True)
    assert (found.type_name, found.scale, found.splittable) == ("sales.flag", None, False)


def test_a_domain_over_text_in_another_encoding_names_both() -> None:
    row = catalog_row(
        type_oid=25,
        sql_type="sales.label",
        base_type="text",
        encoding="LATIN1",
        collation=("c", "en_US", None),
    )
    error = error_of(row)
    assert error.code == "unsupported_type"
    assert "is sales.label, a domain over text; skewsplit splits" in error.message


def test_a_numeric_without_a_declared_scale_is_split_without_one() -> None:
    row = catalog_row(type_oid=1700, typmod=-1, sql_type="numeric")
    column = find_column(connect(row)[1], 'sales."Orders"', "id")
    assert (column.type_name, column.scale, column.splittable) == ("numeric", None, True)
    assert column.input_fields() == {"column": "id", "type": "numeric"}


@pytest.mark.parametrize(
    ("type_oid", "typmod", "sql_type", "expected"),
    [
        (16, -1, "boolean", ("boolean", None)),
        (2950, -1, "uuid", ("uuid", None)),
        (1083, -1, "time without time zone", ("time without time zone", None)),
        # A type the planner can split keeps its spec name and scale.
        (1042, 24, "character(20)", ("bpchar", None)),
        (1700, -1, "numeric", ("numeric", None)),
        (1700, numeric_typmod(10, 2), "numeric(10,2)", ("numeric", 2)),
        (23, -1, "integer", ("int4", None)),
    ],
)
def test_any_type_is_found_for_hash_predicates(
    type_oid: int, typmod: int, sql_type: str, expected: tuple[str, int | None]
) -> None:
    _, conn = connect(catalog_row(type_oid=type_oid, typmod=typmod, sql_type=sql_type))
    found = find_column(conn, 'sales."Orders"', "id", any_type=True)
    assert (found.type_name, found.scale) == expected


def test_any_type_still_checks_the_role() -> None:
    _, conn = connect(catalog_row(type_oid=16, sql_type="boolean", can_read=False))
    with pytest.raises(CatalogError) as raised:
        find_column(conn, 'sales."Orders"', "id", any_type=True)
    assert raised.value.code == "permission_denied"


def test_a_column_the_role_may_not_read() -> None:
    error = error_of(catalog_row(can_read=False))
    assert error.code == "permission_denied"
    assert error.message == (
        "the current role may not read column 'id' of sales.\"Orders\","
        " so pg_stats hides its statistics"
    )


def test_row_level_security_hides_the_statistics() -> None:
    error = error_of(catalog_row(rls_active=True))
    assert error.code == "permission_denied"
    assert error.message == (
        'row-level security applies to the current role on sales."Orders",'
        " so pg_stats hides its statistics"
    )


# Text columns and their order


@pytest.mark.parametrize(
    ("provider", "locale", "expected"),
    [
        ("c", "C", True),
        ("c", "POSIX", True),
        ("c", "C.UTF-8", True),
        ("c", "C.utf8", True),
        ("c", "C.UTF8", True),
        ("b", "C", True),
        ("b", "C.UTF-8", True),
        ("c", "en_US.utf8", False),
        ("c", "en_US", False),
        ("c", "C.ISO-8859-1", False),
        ("c", "POSIX.UTF-8", False),
        ("c", "", False),
        ("b", "PG_UNICODE_FAST", False),
        # No ICU locale sorts by bytes, whatever its name.
        ("i", "C", False),
        ("i", "en-US", False),
    ],
)
def test_which_collations_sort_by_bytes(provider: str, locale: str, *, expected: bool) -> None:
    assert sorts_by_bytes(provider, locale) is expected


@pytest.mark.parametrize(
    ("order", "collation"),
    [
        (("c", "C", "C"), None),
        (("b", "C.UTF-8", "pg_c_utf8"), None),
        (("i", "en", "en-x-icu"), "en-x-icu"),
        # The database's default collation has no name of its own: its locale names it.
        (("c", "C.UTF-8", None), None),
        (("c", "en_US.utf8", None), "en_US.utf8"),
    ],
)
@pytest.mark.parametrize(
    ("type_oid", "type_name"), [(25, "text"), (1043, "text"), (1042, "bpchar")]
)
def test_a_text_column_keeps_a_collation_that_does_not_sort_by_bytes(
    type_oid: int, type_name: str, order: tuple[str, str, str | None], collation: str | None
) -> None:
    _, conn = connect(catalog_row(type_oid=type_oid, sql_type="text", collation=order))
    found = find_column(conn, 'sales."Orders"', "id")
    assert (found.type_name, found.splittable, found.collation) == (type_name, True, collation)


@pytest.mark.parametrize(
    ("type_oid", "sql_type"), [(1043, "character varying(20)"), (1042, "character(3)")]
)
def test_text_in_another_encoding_is_for_hash_predicates_only(type_oid: int, sql_type: str) -> None:
    row = catalog_row(
        type_oid=type_oid,
        sql_type=sql_type,
        encoding="LATIN1",
        collation=("c", "en_US", None),
    )
    error = error_of(row)
    assert error.code == "unsupported_type"
    assert f"is {sql_type}; skewsplit splits" in error.message
    found = find_column(connect(row)[1], "t", "id", any_type=True)
    assert (found.type_name, found.splittable, found.collation) == (sql_type, False, None)


def test_a_number_can_be_split_in_any_encoding() -> None:
    found = find_column(connect(catalog_row(encoding="LATIN1"))[1], "t", "id")
    assert (found.type_name, found.splittable) == ("int4", True)


COLUMN = Column(
    schema="sales",
    table="Orders",
    name="id",
    qualified='sales."Orders"',
    type_name="int4",
    scale=None,
    relid=16384,
)
ANALYZED = dt.datetime(2026, 11, 19, 8, 30, tzinfo=dt.timezone.utc)


@pytest.mark.parametrize(
    ("row", "facts"),
    [
        ((1234.6, ANALYZED, 17), TableFacts(1235, ANALYZED, 17)),
        ((0.0, ANALYZED, 0), TableFacts(0, ANALYZED, 0)),
        ((-1.0, None, 5), TableFacts(None, None, 5)),
        ((12.0, None, None), TableFacts(12, None, None)),
    ],
)
def test_table_facts(row: tuple[object, ...], facts: TableFacts) -> None:
    fake, conn = connect(row)
    assert table_facts(conn, COLUMN) == facts
    [(query, params)] = fake.queries
    assert "pg_stat_all_tables" in query
    assert params == {"relid": 16384}
    assert fake.transactions == 1


def test_table_facts_of_a_dropped_table() -> None:
    _, conn = connect(None)
    with pytest.raises(CatalogError, match=r'^sales\."Orders" no longer exists$') as caught:
        table_facts(conn, COLUMN)
    assert caught.value.code == "table_not_found"


COLLATED = replace(COLUMN, name='a "b"', type_name="text", collation="en_US.utf8")


def test_the_column_as_sql_and_as_input() -> None:
    assert COLUMN.expression.as_string(None) == '"id"'
    assert COLUMN.input_fields() == {"column": "id", "type": "int4"}
    assert COLLATED.expression.as_string(None) == '"a ""b""" COLLATE "C"'
    assert COLLATED.input_fields() == {"column": 'a "b"', "type": "text", "collate": "C"}
    scaled = replace(COLUMN, type_name="numeric", scale=0)
    assert scaled.input_fields() == {"column": "id", "type": "numeric", "scale": 0}


def test_a_column_without_an_index_in_byte_order_warns() -> None:
    fake, conn = connect((False,))
    assert index_warnings(conn, COLLATED) == [
        {
            "code": "collation_index_missing",
            "message": (
                'the predicates compare in byte order, and no index of sales."Orders" is in'
                " that order, so each partition reads the whole table; create one with"
                ' CREATE INDEX ON sales."Orders" ("a ""b""" COLLATE "C")'
            ),
        }
    ]
    [(query, params)] = fake.queries
    assert "pg_index" in query
    assert params == {"relid": 16384, "column": 'a "b"', "family": "text_ops"}


def test_a_char_column_looks_for_an_index_of_its_own_operator_family() -> None:
    fake, conn = connect((True,))
    assert index_warnings(conn, replace(COLLATED, type_name="bpchar")) == []
    [(_, params)] = fake.queries
    assert params == {"relid": 16384, "column": 'a "b"', "family": "bpchar_ops"}


def test_an_index_in_byte_order_does_not_warn() -> None:
    _, conn = connect((True,))
    assert index_warnings(conn, COLLATED) == []


def test_a_column_that_sorts_by_bytes_needs_no_other_index() -> None:
    fake, conn = connect()
    assert index_warnings(conn, replace(COLLATED, collation=None)) == []
    assert fake.queries == []
