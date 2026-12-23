"""Find the table and column to split, and the facts about the table's statistics.

Every query passes names as parameters: PostgreSQL's own ``to_regclass``
reads the table name, so it follows the rules of SQL and the connection's
``search_path``, and nothing is ever formatted into SQL text.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, NoReturn

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row

if TYPE_CHECKING:
    import datetime as dt

CatalogErrorCode = Literal[
    "table_not_found",
    "not_a_table",
    "column_not_found",
    "unsupported_type",
    "collation_not_bytes",
    "permission_denied",
    "statistics_missing",
]

# The fixed OIDs of the built-in types the planner can split (pg_type.dat).
_TYPES: Final = {
    21: "int2",
    23: "int4",
    20: "int8",
    1700: "numeric",
    1082: "date",
    1114: "timestamp",
    1184: "timestamptz",
    2950: "uuid",
    700: "float4",
    701: "float8",
    25: "text",
    1043: "text",  # varchar, with or without a length
    1042: "bpchar",  # char(n), and bpchar without a length
}
# The spec types whose order depends on the column's collation. Ranges split
# them only in a UTF-8 database: in another encoding, the order of the bytes
# is not that of the code points.
_COLLATABLE: Final = frozenset({"text", "bpchar"})
_SUPPORTED: Final = (
    "smallint, integer, bigint, real, double precision, numeric, date, timestamp,"
    " timestamp with time zone, uuid, and text, character varying and character in a UTF-8"
    " database"
)
# pg_stats has rows for these kinds of relation only.
_TABLE_KINDS: Final = frozenset("rpmf")
_KIND_NAMES: Final = {
    "v": "a view",
    "S": "a sequence",
    "i": "an index",
    "I": "a partitioned index",
    "c": "a composite type",
    "t": "a TOAST table",
}
# A numeric type modifier is ((precision << 16) | (scale & 0x7ff)) + VARHDRSZ,
# with the scale as an 11-bit two's complement number (numeric.c).
_VARHDRSZ: Final = 4
_SCALE_BITS: Final = 0x7FF
_SCALE_SIGN: Final = 0x400
# Errors to_regclass raises for a name it cannot read: invalid name syntax
# (PostgreSQL 15; later versions return NULL), too many dotted names, and a
# reference to another database.
_BAD_NAME: Final = frozenset({"42602", "42601", "0A000"})
_INSUFFICIENT_PRIVILEGE: Final = "42501"

# The type of a column of a domain is its base type, with the domain's type
# modifier, such as numeric(12, 2): the column's own is always -1. A domain can
# be over another domain, so the subquery b follows typbasetype down to a type
# that is not a domain, as PostgreSQL's getBaseTypeAndTypmod does. Only the
# innermost domain can hold a modifier. The column's attcollation already holds
# the domain's collation, unless the column names its own.
#
# The last four columns describe the order of a text column: the database's
# encoding, then the provider, the locale and the name of the column's
# collation. A column in the default collation has the database's provider and
# locale, and no name. PostgreSQL 17 renamed the columns that hold an ICU
# locale, so to_jsonb reads whichever name the server has.
_FIND_COLUMN: Final = """
SELECT c.oid, c.relkind::text, n.nspname, c.relname,
       quote_ident(n.nspname) || '.' || quote_ident(c.relname),
       c.relrowsecurity AND row_security_active(c.oid),
       b.typid, b.typmod, format_type(a.atttypid, a.atttypmod), format_type(b.typid, b.typmod),
       has_column_privilege(c.oid, a.attnum, 'SELECT'),
       pg_catalog.pg_encoding_to_char(d.encoding),
       CASE co.collprovider WHEN 'd' THEN d.datlocprovider ELSE co.collprovider END::text,
       CASE WHEN co.collprovider = 'd' AND d.datlocprovider = 'c' THEN d.datcollate
            WHEN co.collprovider = 'd' THEN
              COALESCE(to_jsonb(d) ->> 'datlocale', to_jsonb(d) ->> 'daticulocale')
            WHEN co.collprovider = 'c' THEN co.collcollate
            ELSE COALESCE(to_jsonb(co) ->> 'colllocale', to_jsonb(co) ->> 'colliculocale') END,
       CASE WHEN co.collprovider <> 'd' THEN co.collname END
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_database d ON d.datname = pg_catalog.current_database()
LEFT JOIN pg_catalog.pg_attribute a
  ON a.attrelid = c.oid AND a.attname = %(column)s AND a.attnum > 0 AND NOT a.attisdropped
LEFT JOIN LATERAL (
  WITH RECURSIVE chain(typid, typmod) AS (
    SELECT a.atttypid, a.atttypmod
    UNION ALL
    SELECT t.typbasetype, t.typtypmod
    FROM chain JOIN pg_catalog.pg_type t ON t.oid = chain.typid
    WHERE t.typtype = 'd'
  )
  SELECT chain.typid, chain.typmod
  FROM chain JOIN pg_catalog.pg_type t ON t.oid = chain.typid
  WHERE t.typtype <> 'd'
) b ON true
LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation
WHERE c.oid = pg_catalog.to_regclass(%(table)s)
"""

_TABLE_FACTS: Final = """
SELECT c.reltuples, GREATEST(s.last_analyze, s.last_autoanalyze), s.n_mod_since_analyze
FROM pg_catalog.pg_class c
LEFT JOIN pg_catalog.pg_stat_all_tables s ON s.relid = c.oid
WHERE c.oid = %(relid)s::oid
"""

# Whether an index can serve comparisons of the column with COLLATE "C": a
# valid B-tree index of the whole table whose first column is this one in
# exactly that collation, with the operator family of the column's type
# (text_ops or bpchar_ops). An index in another collation cannot, even one that
# sorts the same way, and nor can text_pattern_ops, which has other operators.
_BYTE_ORDER_INDEX: Final = """
SELECT EXISTS (
  SELECT FROM pg_catalog.pg_index i
  JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
  JOIN pg_catalog.pg_opclass o ON o.oid = i.indclass[0]
  JOIN pg_catalog.pg_opfamily f ON f.oid = o.opcfamily
  JOIN pg_catalog.pg_am m ON m.oid = f.opfmethod
  WHERE i.indrelid = %(relid)s::oid AND a.attname = %(column)s
    AND i.indisvalid AND i.indpred IS NULL
    AND m.amname = 'btree' AND f.opfname = %(family)s
    AND i.indcollation[0] = 'pg_catalog."C"'::regcollation
)
"""


class CatalogError(Exception):
    """The table or column cannot be split, or its statistics cannot be read.

    Attributes:
        code: What went wrong, for programs.
        message: A description for people.
    """

    def __init__(self, code: CatalogErrorCode, message: str) -> None:
        """Create an error with a code and a message."""
        super().__init__(message)
        self.code: CatalogErrorCode = code
        self.message = message


@dataclass(frozen=True)
class Column:
    """A column the planner can split, as the catalog describes it.

    Attributes:
        schema: The table's schema, as stored in the catalog.
        table: The table's name, as stored in the catalog.
        name: The column's name, as stored in the catalog.
        qualified: The schema-qualified table name, quoted where SQL needs it.
        type_name: The spec type of the column (spec section 2), or for
            ``find_column(..., any_type=True)`` the database's name for another type.
            A column of a domain has the spec type of the domain's base type.
        scale: The declared scale of a ``numeric``, or of a domain over one,
            otherwise ``None``.
        relid: The table's OID.
        splittable: Whether ranges can split the column's type (spec section
            2). Only ``find_column(..., any_type=True)`` finds one that cannot.
        collation: For a ``text`` or ``bpchar`` column that does not sort
            by bytes (spec section 2), the name of its collation, or the
            locale of the database's default; otherwise ``None``. Ranges then
            compare the column with ``COLLATE "C"``.
    """

    schema: str
    table: str
    name: str
    qualified: str
    type_name: str
    scale: int | None
    relid: int
    splittable: bool = True
    collation: str | None = None

    @property
    def expression(self) -> sql.Composable:
        """The column as SQL, in the order the planner splits it."""
        name = sql.Identifier(self.name)
        return name if self.collation is None else sql.SQL('{} COLLATE "C"').format(name)

    def input_fields(self) -> dict[str, object]:
        """Return the fields of spec section 1 that describe the column."""
        fields: dict[str, object] = {"column": self.name, "type": self.type_name}
        if self.scale is not None:
            fields["scale"] = self.scale
        if self.collation is not None:
            fields["collate"] = "C"
        return fields


@dataclass(frozen=True)
class TableFacts:
    """How current the table's statistics are.

    Attributes:
        rows: The estimated row count (``pg_class.reltuples``), or ``None``
            before the first ``VACUUM`` or ``ANALYZE``.
        analyzed_at: The last ``ANALYZE``, by hand or by autovacuum, or ``None``.
        modified_since_analyze: Rows inserted, updated or deleted since then,
            or ``None`` where PostgreSQL keeps no count (foreign tables).
    """

    rows: int | None
    analyzed_at: dt.datetime | None
    modified_since_analyze: int | None


def find_column(
    conn: psycopg.Connection[Any], table: str, column: str, *, any_type: bool = False
) -> Column:
    """Find a column and check that the planner can split it.

    Args:
        conn: An open connection. A transaction in progress is left as it
            was: the lookup runs in a savepoint.
        table: The table as SQL names it, as in Spark's ``dbtable``: unquoted
            names fold to lower case and an unqualified name is looked up in
            the ``search_path``. For example ``sales.orders`` or
            ``"Sales"."Orders"``.
        column: The column's exact name, not quoted, as in Spark's
            ``partitionColumn``.
        any_type: Accept a column of any type, for hash predicates (spec
            section 16). A type the planner cannot split then keeps the
            database's name for it, such as ``boolean`` or the name of a
            domain over it, and no scale.

    Raises:
        CatalogError: If the table or column does not exist, the column's
            type is not supported, or ``pg_stats`` hides the column from the
            current role.
    """
    row = _look_up(conn, table, column)
    relid, kind, schema, relname, qualified, rls_active, type_oid, typmod = row[:8]
    sql_type, base_type, can_read, encoding, provider, locale, collation = row[8:]
    if kind not in _TABLE_KINDS:
        _fail(
            "not_a_table",
            f"{qualified} is {_KIND_NAMES.get(kind, f'of kind {kind!r}')}; skewsplit reads"
            " tables, partitioned tables, materialized views and foreign tables",
        )
    if type_oid is None:
        _fail("column_not_found", f"{qualified} has no column {column!r}")
    spec_type = column_type(type_oid, typmod)
    collatable = spec_type is not None and spec_type[0] in _COLLATABLE
    if collatable and encoding != "UTF8":
        # In another encoding, the order of the bytes is not that of the code points.
        spec_type = None
    splittable = spec_type is not None
    if spec_type is None and any_type:
        spec_type = (sql_type, None)
    if spec_type is None:
        # A domain's name alone does not say what it holds.
        described = sql_type if base_type == sql_type else f"{sql_type}, a domain over {base_type}"
        _fail(
            "unsupported_type",
            f"column {column!r} of {qualified} is {described}; skewsplit splits {_SUPPORTED}",
        )
    if not can_read:
        _fail(
            "permission_denied",
            f"the current role may not read column {column!r} of {qualified},"
            " so pg_stats hides its statistics",
        )
    if rls_active:
        _fail(
            "permission_denied",
            f"row-level security applies to the current role on {qualified},"
            " so pg_stats hides its statistics",
        )
    type_name, scale = spec_type
    by_bytes = not (collatable and splittable) or sorts_by_bytes(provider, locale)
    return Column(
        schema=schema,
        table=relname,
        name=column,
        qualified=qualified,
        type_name=type_name,
        scale=scale,
        relid=relid,
        splittable=splittable,
        collation=None if by_bytes else collation or locale,
    )


def sorts_by_bytes(provider: str, locale: str) -> bool:
    """Whether a collation sorts UTF-8 text by its bytes (spec section 2).

    Args:
        provider: ``pg_collation.collprovider``: ``c`` for libc, ``b`` for
            PostgreSQL's own and ``i`` for ICU, whose locales never do.
        locale: The collation's locale. libc spells the encoding in several
            ways, such as ``C.UTF-8`` and ``C.utf8``.
    """
    if provider not in {"b", "c"}:
        return False
    name, _, encoding = locale.partition(".")
    if not encoding:
        return name in {"C", "POSIX"}
    return name == "C" and encoding.lower().replace("-", "") == "utf8"


def index_warnings(conn: psycopg.Connection[Any], column: Column) -> list[dict[str, object]]:
    """Warn when no index can serve the ranges of a column that does not sort by bytes.

    Its predicates compare in the collation ``C``, so the column's own index
    cannot serve them. Any other column gives no warning and runs no query.
    """
    if column.collation is None:
        return []
    # A char(n) column's B-tree indexes compare with bpchar_ops, a text one's with text_ops.
    params = {"relid": column.relid, "column": column.name, "family": f"{column.type_name}_ops"}
    row = _fetch(conn, _BYTE_ORDER_INDEX, params)
    if row == (True,):
        return []
    indexed = column.expression.as_string(None)
    return [
        {
            "code": "collation_index_missing",
            "message": (
                f"the predicates compare in byte order, and no index of {column.qualified} is"
                " in that order, so each partition reads the whole table; create one with"
                f" CREATE INDEX ON {column.qualified} ({indexed})"
            ),
        }
    ]


def table_facts(conn: psycopg.Connection[Any], column: Column) -> TableFacts:
    """Read how current the statistics of the column's table are.

    Raises:
        CatalogError: ``table_not_found`` if the table was dropped since
            :func:`find_column` found it.
    """
    row = _fetch(conn, _TABLE_FACTS, {"relid": column.relid})
    if row is None:
        _fail("table_not_found", f"{column.qualified} no longer exists")
    reltuples, analyzed_at, modified = row
    # PostgreSQL 14 and later store -1 until the first VACUUM or ANALYZE.
    rows = round(reltuples) if reltuples >= 0 else None
    return TableFacts(rows=rows, analyzed_at=analyzed_at, modified_since_analyze=modified)


def column_type(type_oid: int, typmod: int) -> tuple[str, int | None] | None:
    """Return the spec type and scale for a column type, or ``None`` if unsupported.

    A ``numeric`` without a declared scale has none, and the planner finds
    the scale from the values (spec section 2). A negative scale, allowed
    since PostgreSQL 15, rounds to a power of ten, so the values are integers
    and their scale is 0.
    """
    type_name = _TYPES.get(type_oid)
    if type_name != "numeric":
        return None if type_name is None else (type_name, None)
    # An undeclared precision and scale is typmod -1.
    if typmod < _VARHDRSZ:
        return type_name, None
    bits = (typmod - _VARHDRSZ) & _SCALE_BITS
    scale = (bits ^ _SCALE_SIGN) - _SCALE_SIGN
    return type_name, max(scale, 0)


def _look_up(conn: psycopg.Connection[Any], table: str, column: str) -> tuple[Any, ...]:
    """Run the column query; fail if the table name is invalid or has no table."""
    if "\0" in table:
        _fail("table_not_found", f"no table {table!r}: names cannot contain U+0000")
    if "\0" in column:
        _fail("column_not_found", f"no column {column!r}: names cannot contain U+0000")
    try:
        row = _fetch(conn, _FIND_COLUMN, {"table": table, "column": column})
    except psycopg.Error as error:
        code: CatalogErrorCode
        if error.sqlstate == _INSUFFICIENT_PRIVILEGE:
            code, message = "permission_denied", f"the current role cannot look up {table!r}"
        elif error.sqlstate in _BAD_NAME:
            code, message = "table_not_found", f"{table!r} is not a valid table name"
        else:
            raise
        raise CatalogError(code, f"{message}: {error}") from error
    if row is None:
        _fail("table_not_found", f"no table {table!r} (check the name and the search_path)")
    return row


def _fetch(
    conn: psycopg.Connection[Any], query: str, params: dict[str, object]
) -> tuple[Any, ...] | None:
    # The caller's row factory could return dicts; these queries need tuples.
    # The transaction is a savepoint inside one already in progress, and an
    # error rolls it back, so a failed lookup leaves the caller's transaction
    # usable.
    with conn.transaction(), conn.cursor(row_factory=tuple_row) as cursor:
        return cursor.execute(query, params).fetchone()


def _fail(code: CatalogErrorCode, message: str) -> NoReturn:
    raise CatalogError(code, message)
