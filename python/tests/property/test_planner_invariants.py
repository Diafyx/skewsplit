"""Invariants of every plan (spec sections 4 to 8), on random valid inputs."""

from __future__ import annotations

import operator
import sqlite3
from contextlib import closing
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from skewsplit.core.codecs import Codec, codec_for
from skewsplit.core.planner import plan

if TYPE_CHECKING:
    import random

    from skewsplit.core.plan import Plan, Predicate

pytestmark = pytest.mark.conformance

TYPES = (
    "int2",
    "int4",
    "int8",
    "numeric",
    "date",
    "timestamp",
    "timestamptz",
    "uuid",
    "float4",
    "float8",
    "text",
    "bpchar",
)
# The text values of the inputs, and the texts between them that an input may
# leave out: the empty text, shared prefixes, quotes, backslashes, and
# characters of one to four UTF-8 bytes.
TEXTS = (
    *("", " ", "'", "''", "A", "B", "E'", "\\", "\\'", "a", "a'", "a\\", "aa", "ab", "b", "b\n"),
    *("ORD-000123", "ORD-000124", "ORD-000125", "\u00e9", "\u20ac", "\uff5a", "\U0001f600"),
)
INTEGER_TYPES = ("int2", "int4", "int8")
OPERATORS = {"=": operator.eq, "<": operator.lt, ">": operator.gt, ">=": operator.ge}
# Names that need quoting, including a double quote and an SQL keyword.
COLUMNS = ("c", "customer_id", 'a"b', "Order Id", "select")


def codec_of(type_name: str, scale: int | None) -> Codec:
    """The type's codec; for text and bpchar, one that knows every text of TEXTS."""
    return codec_for(type_name, scale).for_values(TEXTS)


@st.composite
def inputs(draw: st.DrawFn, types: tuple[str, ...] = TYPES) -> dict[str, Any]:
    """A valid input: values in a window of the type, which may reach its limits."""
    type_name = draw(st.sampled_from(types))
    scale = draw(st.integers(0, 3)) if type_name == "numeric" else None
    codec = codec_of(type_name, scale)
    width = min(
        draw(st.sampled_from([10, 1000, 10**9, 2**70, 2**128])),
        codec.max_ordinal - codec.min_ordinal,
    )
    start = draw(st.integers(codec.min_ordinal, codec.max_ordinal - width))
    if draw(st.booleans()):
        start = draw(st.sampled_from([codec.min_ordinal, codec.max_ordinal - width]))
    chosen = draw(st.sets(st.integers(start, start + width), max_size=12))
    if draw(st.booleans()):  # values at the type's limits, where x_hi can be MAX + 1
        chosen |= {codec.min_ordinal, codec.max_ordinal}
    pool = sorted(chosen)
    bounds = sorted(draw(st.lists(st.sampled_from(pool), min_size=2, max_size=10))) if pool else []
    if len(bounds) < 2 or draw(st.booleans()):
        bounds = []
    values = [v for v in pool if v not in bounds and draw(st.booleans())]
    # Some values far heavier than the rest, so that many become dominant.
    rows = st.one_of(st.integers(1, 100), st.integers(1, 10**12), st.integers(10**13, 10**15))
    data: dict[str, Any] = {"column": draw(st.sampled_from(COLUMNS)), "type": type_name}
    if scale is not None:
        data["scale"] = scale
    if type_name in {"text", "bpchar"} and draw(st.booleans()):
        data["collate"] = "C"

    def written(ordinal: int) -> str:
        """The value's text, with spaces after a bpchar value, as char(n) pads it."""
        padding = draw(st.sampled_from(["", " ", "   "])) if type_name == "bpchar" else ""
        return codec.text(ordinal) + padding

    data.update(
        {
            "partitions": draw(st.one_of(st.integers(1, 12), st.integers(1, 200))),
            "null_rows": draw(st.one_of(st.just(0), st.integers(0, 10**6))),
            "mcv": [{"value": written(v), "rows": draw(rows)} for v in values],
            "histogram": {
                "bounds": [written(b) for b in bounds],
                "rows": draw(st.one_of(st.integers(0, 100), st.integers(0, 10**12))),
            }
            if bounds
            else None,
        }
    )
    return data


def matches(codec: Codec, predicate: Predicate, ordinal: int) -> bool:
    """Whether a non-NULL value matches a predicate, read from its structure."""
    if predicate.kind == "null":
        return False
    if predicate.kind == "value":
        assert predicate.value is not None
        return ordinal == codec.parse(predicate.value)
    low, high = predicate.lower, predicate.upper
    if low is not None:
        bound = codec.parse(low.value)
        if not (ordinal >= bound if low.op == ">=" else ordinal > bound):
            return False
    return high is None or ordinal < codec.parse(high.value)


def probes(codec: Codec, result: Plan, data: dict[str, Any], extra: list[int]) -> list[int]:
    """The type limits, every input value and boundary with its neighbours, and more."""
    points = {codec.min_ordinal, codec.max_ordinal, *extra}
    texts = [m["value"] for m in data["mcv"]] + (data["histogram"] or {"bounds": []})["bounds"]
    for predicate in result.parts:
        texts += [b.value for b in (predicate.lower, predicate.upper) if b is not None]
    for ordinal in map(codec.parse, texts):
        points.update({ordinal - 1, ordinal, ordinal + 1})
    return sorted(p for p in points if codec.min_ordinal <= p <= codec.max_ordinal)


@given(inputs(), st.lists(st.integers(-(2**63), 2**63 - 1), max_size=5))
def test_every_value_matches_exactly_one_predicate(data: dict[str, Any], extra: list[int]) -> None:
    result = plan(data)
    codec = codec_of(data["type"], data.get("scale"))
    assert [p.kind for p in result.parts].count("null") == 1
    assert result.parts[0].kind == "null"
    for ordinal in probes(codec, result, data, extra):
        hits = [p.sql for p in result.parts if matches(codec, p, ordinal)]
        assert len(hits) == 1, (codec.text(ordinal), hits)


@given(inputs(INTEGER_TYPES), st.lists(st.integers(-(2**63), 2**63 - 1), max_size=5))
def test_the_sql_reads_every_row_exactly_once(data: dict[str, Any], extra: list[int]) -> None:
    """Run the predicates' SQL text in SQLite, NULL rows included."""
    result = plan(data)
    codec = codec_for(data["type"], None)
    column = '"' + data["column"].replace('"', '""') + '"'
    rows = [*probes(codec, result, data, extra), None, None]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(f"CREATE TABLE t ({column} INTEGER)")
        db.executemany("INSERT INTO t VALUES (?)", [(row,) for row in rows])
        hits: list[int] = []
        for predicate in result.parts:
            query = f"SELECT rowid FROM t WHERE {predicate.sql}"  # noqa: S608 -- the plan's own SQL
            hits += [rowid for (rowid,) in db.execute(query)]
    assert sorted(hits) == list(range(1, len(rows) + 1))


# Any text that PostgreSQL can hold, many of them from a few characters, so that
# texts share prefixes and hold quotes and backslashes.
PG_TEXTS = st.text(alphabet="ab'\\E", max_size=5) | st.text(
    st.characters(exclude_categories=["Cs"], exclude_characters="\0"), max_size=8
)


def read_literal(sql: str, *, conforming: bool) -> tuple[str, str]:
    """Read the string literal that ``sql`` starts with: its text, and the SQL after it.

    The rules are those of PostgreSQL's lexer, with ``standard_conforming_strings``
    on or off. A backslash may only escape a backslash here.
    """
    escapes = sql.startswith("E") or not conforming
    sql = sql.removeprefix("E")
    assert sql.startswith("'")
    out, at = "", 1
    while True:
        if sql[at] == "'" and sql[at : at + 2] != "''":
            return out, sql[at + 1 :]
        if sql[at] == "'" or (escapes and sql[at] == "\\"):
            assert sql[at + 1] == sql[at]
            at += 1
        out += sql[at]
        at += 1


@given(
    st.dictionaries(PG_TEXTS, st.integers(1, 1000), max_size=12),
    st.lists(PG_TEXTS, max_size=8),
    st.integers(1, 12),
    st.sampled_from([{}, {"collate": "C"}]),
)
def test_every_text_matches_one_predicate_whatever_the_settings(
    counts: dict[str, int], others: list[str], partitions: int, collate: dict[str, str]
) -> None:
    """Read the SQL as PostgreSQL does and compare UTF-8 bytes, also for texts the input lacks."""
    texts = sorted(counts, key=str.encode)
    bounds = texts[::2] if len(texts) > 2 else []
    data: dict[str, Any] = {"column": "c", "type": "text", "partitions": partitions, **collate}
    data["null_rows"] = 0
    data["mcv"] = [{"value": t, "rows": counts[t]} for t in texts if t not in bounds]
    data["histogram"] = {"bounds": bounds, "rows": 100} if bounds else None
    compared = '"c" COLLATE "C" ' if collate else '"c" '
    for conforming in (True, False):
        hits = dict.fromkeys([*texts, *others], 0)
        for sql in plan(data).predicates[1:]:
            tests: list[tuple[str, str]] = []
            rest = "" if sql == '"c" IS NOT NULL' else sql
            while rest:
                assert rest.startswith(compared)
                op, _, rest = rest[len(compared) :].partition(" ")
                literal, rest = read_literal(rest, conforming=conforming)
                assert literal in counts  # every boundary is a text of the input
                tests.append((op, literal))
                assert not rest or rest.startswith(" AND ")
                rest = rest[len(" AND ") :]
            for text in hits:
                hits[text] += all(OPERATORS[op](text.encode(), v.encode()) for op, v in tests)
        assert set(hits.values()) <= {1}, hits


# char(n) values with spaces, tabs (below the space), quotes and backslashes,
# inside and at the end, so that padding meets the characters below the space.
BPCHAR_TEXTS = st.text(alphabet="ab \t'\\", max_size=5)


def bpchar_value(text: str) -> bytes:
    """A char(n) value as PostgreSQL compares it in the C collation: without trailing spaces."""
    return text.rstrip(" ").encode()


def matches_bytes(predicate: Predicate, value: bytes) -> bool:
    """Whether a value matches a predicate, read from its structure, comparing bytes."""
    if predicate.kind == "value":
        assert predicate.value is not None
        return value == predicate.value.encode()
    tests = [(b.op, b.value) for b in (predicate.lower, predicate.upper) if b is not None]
    return all(OPERATORS[op](value, bound.encode()) for op, bound in tests)


@given(
    st.dictionaries(BPCHAR_TEXTS, st.integers(1, 1000), max_size=12),
    st.lists(BPCHAR_TEXTS, max_size=8),
    st.integers(1, 12),
)
def test_every_bpchar_matches_one_predicate_as_postgresql_compares(
    counts: dict[str, int], others: list[str], partitions: int
) -> None:
    """Compare as char(n) does, without trailing spaces, also for values the input lacks."""
    # One padded text for each value: the input holds each value once.
    texts = sorted({bpchar_value(t): t for t in counts}.values(), key=bpchar_value)
    bounds = texts[::2] if len(texts) > 2 else []
    data: dict[str, Any] = {"column": "c", "type": "bpchar", "partitions": partitions}
    data["null_rows"] = 0
    data["mcv"] = [{"value": t, "rows": counts[t]} for t in texts if t not in bounds]
    data["histogram"] = {"bounds": bounds, "rows": 100} if bounds else None
    result = plan(data)
    values = {bpchar_value(t) for t in texts}
    for predicate in result.parts[1:]:
        boundaries = [b.value for b in (predicate.lower, predicate.upper) if b is not None]
        for boundary in boundaries + ([predicate.value] if predicate.value is not None else []):
            # Every boundary is a value of the input, written without trailing spaces.
            assert boundary.encode() in values
            assert not boundary.endswith(" ")
    for text in [*texts, *others]:
        hits = [p.sql for p in result.parts[1:] if matches_bytes(p, bpchar_value(text))]
        assert len(hits) == 1, (text, hits)


def numeral(negative: bool, whole: int, fraction: str) -> str:  # noqa: FBT001 -- a strategy's tuple
    """A numeric text, maybe with zeros at the end of its fraction, never a negative zero."""
    text = str(whole) + (f".{fraction}" if fraction else "")
    return "-" + text if negative and Decimal(text) else text


# Short and long values, so that some inputs fit in 128-bit ordinals and some
# need positions.
NUMERALS = st.builds(
    numeral,
    st.booleans(),
    st.one_of(st.integers(0, 1000), st.integers(0, 10**45)),
    st.one_of(st.text("0123456789", max_size=3), st.text("0123456789", max_size=40)),
)


@given(
    st.lists(NUMERALS, max_size=12),
    st.lists(NUMERALS, max_size=6),
    st.integers(1, 12),
)
def test_every_numeric_without_a_scale_matches_one_predicate(
    texts: list[str], others: list[str], partitions: int
) -> None:
    """Read the SQL's numbers exactly, also for values the input lacks or has fewer digits for."""
    distinct = {Decimal(text): text for text in texts}
    ordered = [distinct[value] for value in sorted(distinct)]
    bounds = ordered[::2] if len(ordered) > 2 else []
    data: dict[str, Any] = {"column": "c", "type": "numeric", "partitions": partitions}
    data["null_rows"] = 0
    data["mcv"] = [{"value": t, "rows": 7} for t in ordered if t not in bounds]
    data["histogram"] = {"bounds": bounds, "rows": 100} if bounds else None
    scale = max((len(text.partition(".")[2].rstrip("0")) for text in texts), default=0)
    hits = dict.fromkeys(map(Decimal, [*texts, *others]), 0)
    for sql in plan(data).predicates[1:]:
        tests: list[tuple[str, Decimal]] = []
        for part in [] if sql == '"c" IS NOT NULL' else sql.split(" AND "):
            column, op, literal = part.split(" ")
            assert column == '"c"'
            # The shortest form, with no more digits after the point than the input scale.
            assert not literal.endswith("0") or "." not in literal
            assert len(literal.partition(".")[2]) <= scale
            tests.append((op, Decimal(literal)))
        for value in hits:
            hits[value] += all(OPERATORS[op](value, bound) for op, bound in tests)
    assert set(hits.values()) <= {1}, hits


@given(inputs())
def test_the_plan_is_consistent(data: dict[str, Any]) -> None:
    result = plan(data)
    n = data["partitions"]
    codes = [w.code for w in result.warnings]
    estimates = [p.estimated_rows for p in result.parts]
    # Partitions: never more than N, and fewer only with a warning that says so.
    assert 1 <= result.planned_partitions <= n
    assert ("fewer_partitions" in codes) == (result.planned_partitions < n)
    # Rows: the estimates add up, and every dominant value has its own predicate.
    assert min(estimates) >= 0
    assert sum(estimates) == result.total_rows
    values = [p.value for p in result.parts if p.kind == "value"]
    assert values == [w.value for w in result.warnings if w.code == "dominant_value"]
    assert len(values) <= (n - 1) // 2
    # 4.3: in a segment with more than one range, every range holds a row.
    segments: list[list[int]] = [[]]
    for predicate in result.parts[1:]:
        if predicate.kind == "value":
            segments.append([])
        else:
            segments[-1].append(predicate.estimated_rows)
    assert all(min(rows) >= 1 for rows in segments if len(rows) > 1)
    # The skew score follows from the largest predicate.
    if result.total_rows:
        assert result.skew_milli == (
            (2 * max(estimates) * n * 1000 + result.total_rows) // (2 * result.total_rows)
        )
    else:
        assert (result.skew_milli, codes[-1]) == (None, "no_rows")


@given(inputs(), st.randoms(use_true_random=False))
def test_the_order_of_common_values_does_not_matter(
    data: dict[str, Any], rng: random.Random
) -> None:
    shuffled = {**data, "mcv": rng.sample(data["mcv"], len(data["mcv"]))}
    assert plan(shuffled).to_dict() == plan(data).to_dict()
