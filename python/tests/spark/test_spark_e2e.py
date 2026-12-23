"""Spark reads PostgreSQL with the predicates skewsplit plans, through its snippets."""

from __future__ import annotations

import math
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg import sql

import skewsplit
from skewsplit import postgres

if TYPE_CHECKING:
    from skewsplit.postgres.planning import Strategy
    from spark.conftest import Database

# The time zone of Spark's JVM, and so of its JDBC sessions, as in the spark
# fixture: not UTC, and half an hour off any whole hour.
JVM_OPTIONS = "spark.driver.extraJavaOptions=-Duser.timezone=Asia/Kolkata"

# PySpark is installed for these tests only, so each test imports it: the
# other test runs still collect this module.

# 20000 rows: 1000 NULL, 7 in about a fifth of them, the rest spread out.
# ANALYZE reads every row of a table this small, so spec section 13 bounds
# the estimates.
SKEWED = """
CREATE TABLE {t} (id bigint, v integer) WITH (autovacuum_enabled = false);
INSERT INTO {t}
SELECT g, CASE WHEN g % 20 = 0 THEN NULL WHEN g % 4 = 0 THEN 7 ELSE (g * 7919) % 10007 END
FROM generate_series(1, 20000) AS g;
ANALYZE {t}
"""
ROWS = 20000
PARTITIONS = 8

# 10000 rows with a uuid column, split by hash predicates, 500 of them NULL.
SESSIONS = """
CREATE TABLE {t} (id bigint, session uuid) WITH (autovacuum_enabled = false);
INSERT INTO {t}
SELECT g, CASE WHEN g % 20 = 0 THEN NULL ELSE md5(g::text)::uuid END
FROM generate_series(1, 10000) AS g
"""
SESSION_ROWS = 10000

# A column whose name has a backslash before u0022, which Scala 2.12 would
# read as a quote if the backslash were not escaped, and a non-ASCII letter.
AWKWARD_COLUMN = "v\\u0022 ü"
AWKWARD = """
CREATE TABLE {t} ({c} integer) WITH (autovacuum_enabled = false);
INSERT INTO {t} SELECT CASE WHEN g <= 900 THEN g END FROM generate_series(1, 1000) AS g;
ANALYZE {t}
"""

# A name with every kind of character a string literal can get wrong. Spark
# never reads with it: only its literals are checked.
NASTY_COLUMN = (
    'say "hi", it\'s \\back\\slash\\ \\u0022 \\\\u0022 new\nline \r \t \b \f'
    " \x01 \x7f \x85 \u2028 ü 😀 \U000e0001 $x ${y}"
)


@dataclass(frozen=True)
class Case:
    """A column of the types table, which Spark reads by the column's ranges.

    ``declaration`` is the column's type in CREATE TABLE, ``expression`` its
    value for row ``g``, and ``type_name`` the type skewsplit plans it as,
    with ``strategy``. ``predicate``, when given, is one of the predicates the
    plan must have: that of the column's most common value.
    """

    declaration: str
    expression: str
    type_name: str
    strategy: Strategy = "statistics"
    predicate: str = ""


# The types table has TYPE_ROWS rows, one for each g, with g in the id column
# and, in each other column, the value of its Case for g, or NULL in every
# fiftieth row. ANALYZE reads every row of a table this small. The table is
# small, so that reading it once for each column stays quick.
TYPE_ROWS = 10000
TYPE_PARTITIONS = 8
# The common text: a quote, a backslash, which makes its literal an E''
# literal, a letter outside ASCII, and a question mark, which the JDBC driver
# must not take for a parameter.
COMMON_TEXT = "'it''s \\' || U&'\\00e9' || ' ?'"
COMMON_LITERAL = "E'it''s \\\\" + chr(0xE9) + " ?'"
# 40% of the rows are the common text. The others start with a letter in
# either case, a character outside ASCII, a backslash, a quote, a question
# mark, a JDBC escape, or end a line or a tab, so byte order differs from an
# ICU collation's and the literals need escapes. The braces are doubled for
# psycopg's sql.SQL.
TEXT = (
    "CASE WHEN g % 5 < 2 THEN " + COMMON_TEXT + " ELSE (ARRAY['Order ', 'order ',"
    " U&'\\00e9', U&'\\+01f600', '\\', '\"', '''', '?', '{{fn now()}} ', 'tab' || chr(9),"
    " 'new' || chr(10)])[g % 11 + 1] || md5(g::text) END"
)
# For char(12): the common text, then values two rows each, of which half end
# with a tab, which sorts before the padding.
CHAR = (
    "CASE WHEN g % 5 < 2 THEN " + COMMON_TEXT + " ELSE (ARRAY['a', 'B', '_', U&'\\00e9',"
    " '''', '\\'])[g % 6 + 1] || (g % 3000)::text"
    " || CASE WHEN g % 6000 >= 3000 THEN chr(9) ELSE '' END END"
)
# NaN, Infinity and -Infinity in 3% of the rows, 0 and -0 in about 40%, and
# the rest from 1e-10 to 1e10 in size, with both signs, as in
# tests/integration/test_float.py.
FLOAT = (
    "(CASE WHEN g % 100 = 1 THEN 'NaN' WHEN g % 100 = 2 THEN 'Infinity'"
    " WHEN g % 100 = 3 THEN '-Infinity'"
    " WHEN g % 5 < 2 THEN CASE WHEN g % 2 = 0 THEN '-0' ELSE '0' END"
    " ELSE (CASE WHEN g % 3 = 0 THEN -1 ELSE 1 END"
    " * power(10::float8, (g % 997) / 50.0 - 10))::text END)"
)
NIL = "00000000-0000-0000-0000-000000000000"
TYPES: dict[str, Case] = {
    "i2": Case("smallint", "(g * 7919) % 20011 - 10005", "int2"),
    "i4": Case(
        "integer",
        "CASE WHEN g % 5 < 2 THEN 7 ELSE (g * 7919) % 10007 END",
        "int4",
        predicate='"i4" = 7',
    ),
    "i8": Case("bigint", "(g - 5000)::bigint * 1000000007", "int8"),
    "n2": Case("numeric(12, 2)", "round((g - 5000) * 1.37, 2)", "numeric"),
    # No scale: fractions, and integers too large for the ordinals to be
    # values, so they are positions.
    "nu": Case("numeric", "CASE WHEN g % 2 = 0 THEN g * 1e40 ELSE g / 8.0 END", "numeric"),
    # No scale, with NaN and the infinities, which the ranges at the ends read.
    "ns": Case(
        "numeric",
        "CASE WHEN g % 100 = 1 THEN 'NaN' WHEN g % 100 = 2 THEN 'Infinity'"
        " WHEN g % 100 = 3 THEN '-Infinity' ELSE g / 4.0 END",
        "numeric",
    ),
    "f4": Case("real", FLOAT + "::real", "float4", predicate="\"f4\" = '0'::float4"),
    "f8": Case("double precision", FLOAT + "::float8", "float8", predicate="\"f8\" = '0'::float8"),
    "d": Case("date", "date '2000-01-01' + (g * 37) % 9000", "date"),
    "ts": Case(
        "timestamp",
        "timestamp '2020-01-01' + g * interval '17 minutes 3.123456 seconds'",
        "timestamp",
    ),
    # The JDBC driver sets the session's time zone to the JVM's, which is
    # Asia/Kolkata, so a literal without its offset would read other rows.
    "tz": Case(
        "timestamptz",
        "timestamptz '2020-01-01 00:00:00+00' + (g * 7919) % 10007 * interval '1 hour 0.5 seconds'",
        "timestamptz",
    ),
    "u": Case(
        "uuid",
        f"CASE WHEN g % 5 < 2 THEN '{NIL}'::uuid ELSE md5(g::text)::uuid END",
        "uuid",
        predicate=f"\"u\" = '{NIL}'::uuid",
    ),
    "tc": Case('text COLLATE "C"', TEXT, "text", predicate='"tc" = ' + COMMON_LITERAL),
    # ICU orders text otherwise, so the predicates compare in "C" and the
    # statistics, in the column's collation, cannot be used.
    "ti": Case(
        'text COLLATE "en-x-icu"',
        TEXT,
        "text",
        "sample",
        predicate='"ti" COLLATE "C" = ' + COMMON_LITERAL,
    ),
    "vc": Case('varchar(60) COLLATE "C"', TEXT, "text", predicate='"vc" = ' + COMMON_LITERAL),
    "ch": Case('char(12) COLLATE "C"', CHAR, "bpchar", predicate='"ch" = ' + COMMON_LITERAL),
    "ci": Case(
        'char(12) COLLATE "en-x-icu"',
        CHAR,
        "bpchar",
        "sample",
        predicate='"ci" COLLATE "C" = ' + COMMON_LITERAL,
    ),
    # NULL-heavy: nine rows in ten are NULL, so the NULL partition is the largest.
    "nh": Case("integer", "CASE WHEN g % 10 = 0 THEN g END", "int4"),
}
TYPE_COLUMNS = ", ".join(f"{name} {case.declaration}" for name, case in TYPES.items())
TYPE_VALUES = ", ".join(
    f"CASE WHEN g % 50 = 0 THEN NULL ELSE ({case.expression}) END" for case in TYPES.values()
)
TYPES_TABLE = f"""
CREATE TABLE {{t}} (id bigint, {TYPE_COLUMNS}) WITH (autovacuum_enabled = false);
INSERT INTO {{t}} SELECT g, {TYPE_VALUES} FROM generate_series(1, {TYPE_ROWS}) AS g;
ANALYZE {{t}}
"""  # noqa: S608 -- the test's own constants, with no outside input


@pytest.fixture(scope="module")
def skewed(database: Database) -> str:
    return database.create("skewed", SKEWED)


@pytest.fixture(scope="module")
def sessions(database: Database) -> str:
    return database.create("sessions", SESSIONS)


@pytest.fixture(scope="module")
def awkward(database: Database) -> str:
    return database.create("awkward", AWKWARD, c=AWKWARD_COLUMN)


@pytest.fixture(scope="module")
def types(database: Database) -> str:
    return database.create("types", TYPES_TABLE)


def run_pyspark_snippet(snippet: str, spark: Any, database: Database, table: str) -> Any:  # noqa: ANN401 -- PySpark has no types here
    names: dict[str, Any] = {
        "spark": spark,
        "url": database.url,
        "table": table,
        "properties": database.properties,
    }
    exec(snippet, names)  # noqa: S102 -- the snippet under test, from skewsplit
    return names


def test_the_installed_spark_line() -> None:
    import pyspark  # noqa: PLC0415

    line = os.environ["SKEWSPLIT_SPARK"]
    assert pyspark.__version__.startswith(f"{line}.")


def test_a_read_with_the_predicates_returns_every_row_once(
    spark: Any,  # noqa: ANN401 -- PySpark has no types here
    database: Database,
    skewed: str,
) -> None:
    from pyspark.sql.functions import spark_partition_id  # noqa: PLC0415

    plan = postgres.plan(database.dsn, skewed, "v", PARTITIONS)
    df = run_pyspark_snippet(plan.to_pyspark(), spark, database, skewed)["df"]
    # Spark makes one partition of each predicate, in order. Only count() is
    # used: collect() leaves a socket open in PySpark 3.5 and 4.1.
    assert df.rdd.getNumPartitions() == len(plan.predicates)
    partition = spark_partition_id()
    sizes = [df.where(partition == p).count() for p in range(len(plan.predicates))]
    assert sum(sizes) == df.count() == ROWS
    assert df.select("id").distinct().count() == ROWS
    # Each partition holds exactly its predicate's rows.
    found = postgres.verify(database.dsn, skewed, "v", plan.predicates, counts=True)
    assert found.ok
    assert tuple(sizes) == found.predicate_rows
    # The skew of the partitions is the reported one, within the bound of
    # spec section 13: 2B x N / total + 0.001, with B rows in a bucket.
    histogram: Any = postgres.distribution(database.dsn, skewed, "v")["histogram"]
    bucket = math.ceil(histogram["rows"] / (len(histogram["bounds"]) - 1))
    actual = found.skew_milli(PARTITIONS)
    assert actual is not None
    assert plan.skew_score is not None
    bound = 2 * bucket * PARTITIONS / ROWS + 0.001
    assert abs(actual / 1000 - plan.skew_score) <= bound + 1e-9


def test_a_read_with_hash_predicates_returns_every_row_once(
    spark: Any,  # noqa: ANN401 -- PySpark has no types here
    database: Database,
    sessions: str,
) -> None:
    from pyspark.sql.functions import spark_partition_id  # noqa: PLC0415

    plan = postgres.plan(database.dsn, sessions, "session", PARTITIONS, method="hash")
    assert [part.kind for part in plan.parts[1:]] == ["hash"] * PARTITIONS
    df = run_pyspark_snippet(plan.to_pyspark(), spark, database, sessions)["df"]
    assert df.rdd.getNumPartitions() == len(plan.predicates)
    partition = spark_partition_id()
    sizes = [df.where(partition == p).count() for p in range(len(plan.predicates))]
    assert sum(sizes) == df.count() == SESSION_ROWS
    assert df.select("id").distinct().count() == SESSION_ROWS
    # Each partition holds exactly its predicate's rows, as verify counts them.
    found = postgres.verify(database.dsn, sessions, "session", plan.predicates, counts=True)
    assert found.ok
    assert tuple(sizes) == found.predicate_rows
    assert sizes[0] == 500


def test_the_pyspark_snippet_with_an_awkward_column(
    spark: Any,  # noqa: ANN401 -- PySpark has no types here
    database: Database,
    awkward: str,
) -> None:
    plan = postgres.plan(database.dsn, awkward, AWKWARD_COLUMN, 4)
    names = run_pyspark_snippet(plan.to_pyspark(), spark, database, awkward)
    assert names["predicates"] == plan.predicates
    assert names["df"].count() == 1000


def scala_text(text: str) -> str:
    # Only for the test's own values, which need no escapes.
    assert re.fullmatch(r"[\w.:/=@-]*", text), text
    return f'"{text}"'


def utf8_hex(values: list[str]) -> str:
    return ",".join(value.encode("utf-8").hex() for value in values)


def scala_settings(database: Database, table: str) -> list[str]:
    """Scala that defines what a snippet needs, and hex, which prints texts as UTF-8 in hex."""
    return [
        f"val url = {scala_text(database.url)}",
        f"val table = {scala_text(table)}",
        "val properties = new java.util.Properties()",
        *(
            f"properties.setProperty({scala_text(key)}, {scala_text(value)})"
            for key, value in database.properties.items()
        ),
        "def utf8Hex(value: String): String =",
        '  value.getBytes("UTF-8").map(b => "%02x".format(b & 0xff)).mkString',
        'def hex(values: Array[String]): String = values.map(utf8Hex).mkString(",")',
    ]


def run_spark_shell(lines: list[str], jdbc_jar: str, tmp_path: Path) -> tuple[str, str]:
    """Run the lines as a spark-shell script; return its standard output, then all its output."""
    import pyspark  # noqa: PLC0415

    path = tmp_path / "snippet.scala"
    path.write_text("\n".join([*lines, "sys.exit(0)", ""]), encoding="utf-8")
    home = Path(pyspark.__file__).parent
    shell = [str(home / "bin" / "spark-shell"), "--master", "local[1]", "--jars", jdbc_jar]
    shell += ["--conf", "spark.ui.enabled=false", "--conf", JVM_OPTIONS, "-i", str(path)]
    done = subprocess.run(  # noqa: S603 -- spark-shell from the installed PySpark
        shell,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=600,
        env={**os.environ, "SPARK_HOME": str(home)},
        check=False,
    )
    output = done.stdout + done.stderr
    assert done.returncode == 0, output
    return done.stdout, output


def test_the_scala_snippet_in_spark_shell(
    database: Database, awkward: str, jdbc_jar: str, tmp_path: Path
) -> None:
    plan = postgres.plan(database.dsn, awkward, AWKWARD_COLUMN, 4)
    nasty = skewsplit.plan(
        {
            "column": NASTY_COLUMN,
            "type": "int4",
            "null_rows": 1,
            "mcv": [],
            "histogram": {"bounds": ["1", "10"], "rows": 9},
        },
        2,
    )
    # The shell compiles the whole script as one unit, and both snippets define
    # predicates and df, so each goes in a block of its own. A block needs
    # locally: a bare { on a new line would continue the line before it. The
    # markers are split, so they are not in the source the shell may echo.
    stdout, output = run_spark_shell(
        [
            *scala_settings(database, awkward),
            "locally {",
            plan.to_scala(),
            'println("SKEW" + "SPLIT rows " + df.count() + " " + hex(predicates))',
            "}",
            "locally {",
            nasty.to_scala(),
            'println("SKEW" + "SPLIT literals " + hex(predicates))',
            "}",
        ],
        jdbc_jar,
        tmp_path,
    )
    markers = dict(re.findall(r"^SKEWSPLIT (rows|literals) (.*)$", stdout, re.MULTILINE))
    assert markers.get("rows") == f"1000 {utf8_hex(plan.predicates)}", output
    assert markers.get("literals") == utf8_hex(nasty.predicates), output


def plan_types_column(database: Database, types: str, column: str) -> skewsplit.Plan:
    """Plan a column of the types table into ranges, and check the plan's shape."""
    case = TYPES[column]
    plan = postgres.plan(database.dsn, types, column, TYPE_PARTITIONS, strategy=case.strategy)
    assert plan.type_name == case.type_name
    kinds = [part.kind for part in plan.parts]
    assert kinds[0] == "null"
    assert "range" in kinds
    assert set(kinds) <= {"null", "value", "range"}
    if case.predicate:
        assert case.predicate in plan.predicates, plan.predicates
    return plan


@pytest.mark.parametrize("column", list(TYPES))
def test_a_read_of_each_range_type_returns_every_row_once(
    spark: Any,  # noqa: ANN401 -- PySpark has no types here
    database: Database,
    types: str,
    column: str,
) -> None:
    from pyspark.sql.functions import spark_partition_id  # noqa: PLC0415

    plan = plan_types_column(database, types, column)
    names = run_pyspark_snippet(plan.to_pyspark(), spark, database, types)
    assert names["predicates"] == plan.predicates
    # Only the id column is read: Spark asks PostgreSQL for no other, so no
    # value, such as a numeric NaN, has to fit a Spark type.
    df = names["df"].select("id")
    assert df.rdd.getNumPartitions() == len(plan.predicates)
    partition = spark_partition_id()
    sizes = [df.where(partition == p).count() for p in range(len(plan.predicates))]
    # The ids are distinct in the table, so as many distinct ids as rows is
    # every row once.
    assert sum(sizes) == df.count() == TYPE_ROWS
    assert df.distinct().count() == TYPE_ROWS
    # Each partition holds exactly its predicate's rows, NULL ones included.
    found = postgres.verify(database.dsn, types, column, plan.predicates, counts=True)
    assert found.ok, found
    assert tuple(sizes) == found.predicate_rows
    with psycopg.connect(database.dsn) as conn:
        query = sql.SQL("SELECT count(*) FILTER (WHERE {} IS NULL) FROM {}").format(
            sql.Identifier(column), sql.Identifier(*types.split("."))
        )
        assert conn.execute(query).fetchone() == (sizes[0],)


def test_the_scala_snippet_reads_each_range_type(
    database: Database, types: str, jdbc_jar: str, tmp_path: Path
) -> None:
    plans = {column: plan_types_column(database, types, column) for column in TYPES}
    # One shell reads every column, each in a block of its own, as above.
    lines = scala_settings(database, types)
    for column, plan in plans.items():
        lines += [
            "locally {",
            plan.to_scala(),
            'val ids = df.select("id")',
            (
                f'println("SKEW" + "SPLIT type {column} " + ids.count() + " "'
                ' + ids.distinct().count() + " " + hex(predicates))'
            ),
            "}",
        ]
    stdout, output = run_spark_shell(lines, jdbc_jar, tmp_path)
    markers = dict(re.findall(r"^SKEWSPLIT type (\w+) (.*)$", stdout, re.MULTILINE))
    for column, plan in plans.items():
        expected = f"{TYPE_ROWS} {TYPE_ROWS} {utf8_hex(plan.predicates)}"
        assert markers.get(column) == expected, (column, output)
