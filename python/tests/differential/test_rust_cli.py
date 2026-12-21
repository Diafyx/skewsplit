"""The Rust command line against the Python core, on random inputs.

Each input goes to the Python core and, as JSON on standard input, to the Rust
binary's ``skewsplit plan``, in every ``--format``, with each of its input
options:

- ``--stats``, the planner input of spec section 1;
- ``--pg-stats``, a ``pg_stats`` row (section 13), which both convert to the
  planner input and then plan;
- ``--sample``, a sample of the column (section 14), the same way;
- ``--hash``, the row counts that hash predicates are planned from (section
  16).

Both must print the same, byte for byte, with the same exit code. Spec section
9 leaves the wording of errors out of the contract, but the crate keeps
Python's.

Most inputs are valid; the rest break one or two rules of their section at
random, so that the errors are compared too. ``make differential`` builds the
binary and passes its path in ``SKEWSPLIT_RUST_BIN``. When the outputs
differ, Hypothesis shrinks the input, and the smallest one is written to
``reports/differential/difference.json`` in the shape of a fixture of the
option's folder.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, NamedTuple

import pytest
from hypothesis import event, given
from hypothesis import strategies as st

from skewsplit.cli import _PLAN_FORMATS, INVALID
from skewsplit.core.codecs import codec_for
from skewsplit.core.errors import SpecError
from skewsplit.core.hashing import hash_plan
from skewsplit.core.pgstats import from_pg_stats
from skewsplit.core.plan import SPEC_VERSION, error_dict
from skewsplit.core.planner import plan
from skewsplit.core.sample import from_sample

if TYPE_CHECKING:
    from collections.abc import Mapping

    from skewsplit.core.codecs import Codec
    from skewsplit.core.plan import Plan

ROOT = Path(__file__).parents[3]
DIFFERENCE = ROOT / "reports" / "differential" / "difference.json"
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
# Names that need quoting, and the first and last character of the ranges
# that Python's repr escapes.
COLUMNS = ("c", "customer_id", 'a"b', "Order Id", "select", "a\\b", "\x7f\x9f", "\u202e")


class Printed(NamedTuple):
    """What a run of the command line printed, and its exit code."""

    code: int
    stdout: str
    stderr: str


def rust_binary() -> str:
    """The Rust binary that ``make differential`` built."""
    binary = os.environ.get("SKEWSPLIT_RUST_BIN")
    if not binary:
        pytest.fail("set SKEWSPLIT_RUST_BIN to the Rust binary, or run make differential")
    return binary


def python_prints(data: object, form: str, planner: Callable[[object], Plan]) -> Printed:
    """What the Rust command line must print for ``data``: the Python core's output."""
    try:
        result = planner(data)
    except SpecError as error:
        return Printed(INVALID, "", f"skewsplit: {error.code}: {error.message}\n")
    try:
        output = _PLAN_FORMATS[form](result)
    except ValueError as error:  # a NaN or an infinity in the source
        return Printed(INVALID, "", f"skewsplit: cannot write the plan as JSON: {error}\n")
    return Printed(0, output + "\n", "")


def rust_prints(stdin: str, form: str, partitions: int | None, option: str) -> Printed:
    """Run ``skewsplit plan <option> -`` with ``stdin`` on standard input."""
    args = [rust_binary(), "plan", option, "-", "--format", form]
    if partitions is not None:
        args += ["--partitions", str(partitions)]
    run = subprocess.run(  # noqa: S603 -- the binary that make differential built
        args, input=stdin.encode(), capture_output=True, check=False, timeout=60
    )
    return Printed(run.returncode, run.stdout.decode(), run.stderr.decode())


def expected(data: object, result: Callable[[object], object]) -> object:
    """The ``expected`` of a fixture: what the Python core gives, or its error."""
    try:
        return result(data)
    except SpecError as error:
        return error_dict(error)
    except Exception:  # noqa: BLE001 -- the difference shows how the core failed
        return None


# Text with no unassigned code point, here and in every value below: Python's
# answer for those depends on its Unicode version, and the crate calls them
# printable, so its messages and snippets would differ by design.
text = st.text(st.characters(exclude_categories=("Cn", "Cs")), max_size=12)
# Values of a text column: many from a few characters, so that they share
# prefixes and hold quotes and backslashes.
text_values = st.text(alphabet="ab'\"\\E\n,{} ", max_size=6) | text.filter(
    lambda value: "\0" not in value
)
# Any JSON value, for the fields that get one at random.
json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | text,
    lambda children: st.lists(children, max_size=3) | st.dictionaries(text, children, max_size=3),
    max_leaves=6,
)
numbers = (
    st.integers(-2, 10**4)
    | st.integers()
    | st.sampled_from([2**63 - 1, 2**63, -(2**63), 10**400])
    | st.floats()
    | st.sampled_from([0.0, -0.0, 0.0005, 0.0015, 2.5])
)


@st.composite
def sources(draw: st.DrawFn) -> object:
    """A source as the adapters write it, with fields that may be odd."""
    source: dict[str, Any] = {}
    if draw(st.booleans()):
        source["auto"] = draw(
            st.fixed_dictionaries({"strategy": text, "message": text}) | json_values
        )
    if draw(st.booleans()):
        source["sample_rows"] = draw(numbers | st.booleans())
        if draw(st.booleans()):
            source["planning_ms"] = draw(numbers | st.booleans() | json_values)
    if draw(st.booleans()):
        warning = st.fixed_dictionaries({"code": text, "message": text}) | json_values
        source["warnings"] = draw(st.lists(warning, max_size=3) | json_values)
    if draw(st.booleans()):
        source.update(draw(st.dictionaries(text, json_values, max_size=2)))
    return draw(st.just(source) | json_values)


columns = st.sampled_from(COLUMNS) | text
partition_counts = st.integers(1, 12) | st.integers(1, 10000)
# Values of a numeric without a declared scale, short and long, so that the
# ordinals of some inputs fit in 128 bits and those of others are positions.
numeric_values = st.builds(
    lambda negative, whole, fraction: (
        ("-" if negative and (whole or fraction.strip("0")) else "")
        + str(whole)
        + (f".{fraction}" if fraction else "")
    ),
    st.booleans(),
    st.integers(0, 1000) | st.integers(0, 10**45),
    st.text("0123456789", max_size=3) | st.text("0123456789", max_size=40),
)


def column_and_type(draw: st.DrawFn) -> tuple[dict[str, Any], Codec]:
    """The column, type and scale of an input of section 1, 13 or 14, and the type's codec."""
    # text weighs three times as much as another type: its values are free-form.
    type_name = draw(st.sampled_from((*TYPES, "text", "text")))
    # None is a numeric without a declared scale.
    scales = st.integers(0, 3) | st.sampled_from([18, 1000]) | st.none()
    scale = draw(scales) if type_name == "numeric" else None
    data: dict[str, Any] = {"column": draw(columns), "type": type_name}
    if scale is not None:
        data["scale"] = scale
    codec = codec_for(type_name, scale)
    if type_name in {"text", "bpchar"}:
        codec = codec.for_values(draw(st.sets(text_values, min_size=12, max_size=40)))
    elif type_name == "numeric" and scale is None:
        codec = codec.for_values(draw(st.sets(numeric_values, min_size=12, max_size=40)))
    return data, codec


def _maybe_collate(draw: st.DrawFn, data: dict[str, Any]) -> None:
    """Let a text or bpchar column compare with COLLATE "C", in half of the inputs."""
    if data["type"] in {"text", "bpchar"} and draw(st.booleans()):
        data["collate"] = "C"


def window(draw: st.DrawFn, codec: Codec, min_size: int = 0, max_size: int = 12) -> list[int]:
    """Distinct ordinals, in order, in a window of the type that may reach its limits."""
    # 2^128 reaches every ordinal of uuid, whose differences need 128 bits.
    width = draw(st.sampled_from([10, 1000, 10**9, 2**70, 2**128]))
    width = min(width, codec.max_ordinal - codec.min_ordinal)
    start = draw(st.integers(codec.min_ordinal, codec.max_ordinal - width))
    if draw(st.booleans()):
        start = draw(st.sampled_from([codec.min_ordinal, codec.max_ordinal - width]))
    ordinals = st.sets(st.integers(start, start + width), min_size=min_size, max_size=max_size)
    return sorted(draw(ordinals))


@st.composite
def valid_inputs(draw: st.DrawFn) -> dict[str, Any]:
    """A valid input, with values in a window of the type that may reach its limits."""
    data, codec = column_and_type(draw)
    _maybe_collate(draw, data)
    pool = window(draw, codec)
    bounds = sorted(draw(st.lists(st.sampled_from(pool), min_size=2, max_size=10))) if pool else []
    if len(bounds) < 2 or draw(st.booleans()):
        bounds = []
    values = [v for v in pool if v not in bounds and draw(st.booleans())]
    rows = st.integers(1, 100) | st.integers(1, 10**12) | st.integers(10**13, 10**15)
    data["partitions"] = draw(partition_counts)
    data["null_rows"] = draw(st.just(0) | st.integers(0, 10**6))
    data["mcv"] = [{"value": codec.text(v), "rows": draw(rows)} for v in values]
    data["histogram"] = (
        {"bounds": [codec.text(b) for b in bounds], "rows": draw(st.integers(0, 10**12))}
        if bounds
        else None
    )
    if draw(st.booleans()):
        data["source"] = draw(sources())
    return data


# A value that a text form or a row count must refuse, or one at its limit.
odd_values = (
    st.sampled_from(
        ["", "-0", "01", "+1", " 1", "1.", ".5", "1e3", "NaN", "2026-02-30", "2026-11-18 24:00:00"]
    )
    # Forms PostgreSQL reads as a uuid but never prints.
    | st.sampled_from(
        [
            "A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11",
            "{a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11}",
            "a0eebc999c0b4ef8bb6d6bb9bd380a11",
        ]
    )
    # Forms PostgreSQL reads as a float but never prints, and texts at the
    # edges of float4: a tie of two shortest texts, and just below and at
    # the halfway point to 2^128.
    | st.sampled_from(
        [
            "1E+20",
            "1e20",
            "-0.0",
            "0.10",
            "Infinity",
            "1000000",
            "33539.063",
            "3.4028235677973366e+38",
            "3.4028235677973367e+38",
        ]
    )
    | text
)


def _beyond_range(draw: st.DrawFn, data: dict[str, Any]) -> None:
    # Only integers and numerics can be out of range: a date outside years 1
    # to 9999 is not in the text form at all.
    if data["type"] not in ("int2", "int4", "int8", "numeric"):
        return
    codec = codec_for(data["type"], data.get("scale"))
    past = draw(st.integers(1, 3) | st.integers(1, 10**30))
    ordinal = codec.max_ordinal + past if draw(st.booleans()) else codec.min_ordinal - past
    scale = data.get("scale") or 0
    whole, fraction = divmod(abs(ordinal), 10**scale)
    value = ("-" if ordinal < 0 else "") + str(whole) + (f".{fraction:0{scale}d}" if scale else "")
    if data["histogram"] and draw(st.booleans()):
        bounds = data["histogram"]["bounds"]
        bounds[draw(st.integers(0, len(bounds) - 1))] = value
    elif data["mcv"]:
        draw(st.sampled_from(data["mcv"]))["value"] = value
    else:
        data["mcv"].append({"value": value, "rows": 1})


def _break_field(draw: st.DrawFn, data: dict[str, Any]) -> None:
    name = draw(st.sampled_from(sorted(data)))
    if draw(st.booleans()):
        del data[name]
    else:
        data[name] = draw(json_values)


def _odd_numbers(*names: str) -> Callable[[st.DrawFn, dict[str, Any]], None]:
    """A break that gives one of the named fields an odd number, or something else."""

    def odd_number(draw: st.DrawFn, data: dict[str, Any]) -> None:
        name = draw(st.sampled_from(names))
        data[name] = draw(numbers | st.sampled_from([0, -1, 10000, 10001, 1001, True, "4"]))

    return odd_number


def _odd_value(draw: st.DrawFn, data: dict[str, Any]) -> None:
    if data["mcv"]:
        draw(st.sampled_from(data["mcv"]))["value"] = draw(odd_values)
    if data["histogram"] and draw(st.booleans()):
        bounds = data["histogram"]["bounds"]
        bounds[draw(st.integers(0, len(bounds) - 1))] = draw(odd_values)


def _odd_rows(draw: st.DrawFn, data: dict[str, Any]) -> None:
    rows = st.sampled_from([0, -1, 2**63 - 1, 2**63]) | numbers
    for entry in data["mcv"]:
        if draw(st.booleans()):
            entry["rows"] = draw(rows)
    if data["histogram"]:
        data["histogram"]["rows"] = draw(rows)


def _odd_histogram(draw: st.DrawFn, data: dict[str, Any]) -> None:
    values = [entry["value"] for entry in data["mcv"]]
    bounds = draw(st.lists(st.sampled_from(values) | odd_values, max_size=4)) if values else []
    data["histogram"] = draw(
        st.just({"bounds": bounds, "rows": 10})
        | st.just({"bounds": list(reversed(bounds)), "rows": 10})
        | json_values
    )


def _duplicate_value(draw: st.DrawFn, data: dict[str, Any]) -> None:
    if data["mcv"]:
        data["mcv"].append(dict(draw(st.sampled_from(data["mcv"]))))


def _odd_type(draw: st.DrawFn, data: dict[str, Any]) -> None:
    data["type"] = draw(st.sampled_from([*TYPES, "varchar", "INT4", "real"]) | text)


def _odd_collate(draw: st.DrawFn, data: dict[str, Any]) -> None:
    data["collate"] = draw(st.sampled_from(["C", "c", "POSIX", "", None, True]) | json_values)


def _unknown_field(draw: st.DrawFn, data: dict[str, Any]) -> None:
    data[draw(text)] = draw(json_values)


# In this order, each break finds the fields that the ones before it left:
# the values first, then the histogram, then any field at all. The first
# needs the type and scale still valid.
BREAKS: tuple[Callable[[st.DrawFn, dict[str, Any]], None], ...] = (
    _beyond_range,
    _odd_numbers("partitions", "null_rows", "scale"),
    _odd_value,
    _odd_rows,
    _duplicate_value,
    _odd_type,
    _odd_collate,
    _odd_histogram,
    _break_field,
    _unknown_field,
)


# The special values of spec sections 13 and 14, which have no ordinal: those
# that sort below every other value, and those that sort above, in order.
SPECIAL_BELOW = {"numeric": ("-Infinity",), "date": ("-infinity",)}
SPECIAL_ABOVE = {"numeric": ("Infinity", "NaN"), "date": ("infinity",)}
SPECIAL_BELOW["timestamp"] = SPECIAL_BELOW["timestamptz"] = SPECIAL_BELOW["date"]
SPECIAL_ABOVE["timestamp"] = SPECIAL_ABOVE["timestamptz"] = SPECIAL_ABOVE["date"]
# Six significant digits, as PostgreSQL prints a real: 0.25, 1e-05 or 1.5e+06.
float4_texts = st.floats(0, 1).map("{:g}".format)
reltuples_texts = (
    st.just("0") | st.integers(1, 10**6).map(str) | st.floats(1, 1e12).map("{:g}".format)
)
# Text that a number, a list of numbers or an array text must refuse.
odd_texts = odd_values | st.text(alphabet='{}",\\ 0123456789.e+-NaInfity', max_size=12)


def array_text(draw: st.DrawFn, items: list[str]) -> str:
    """Write the items as PostgreSQL array text (spec section 12), quoting some of them."""

    def element(item: str) -> str:
        needs_quotes = (
            not item or item.upper() == "NULL" or any(c in item for c in ' ,{}"\\\t\n\r\v\f')
        )
        if needs_quotes or draw(st.booleans()):
            return '"' + item.replace("\\", "\\\\").replace('"', '\\"') + '"'
        return item

    return "{" + ",".join(element(item) for item in items) + "}"


@st.composite
def valid_pg_stats(draw: st.DrawFn) -> dict[str, Any]:
    """A valid pg_stats row of section 13, with special values for the types that have them."""
    data, codec = column_and_type(draw)
    data["partitions"] = draw(partition_counts)
    # Mostly enough values for a histogram besides the common values.
    min_size = draw(st.sampled_from([0, 4, 4, 4]))
    texts = [codec.text(v) for v in window(draw, codec, min_size, max_size=20)]
    below = SPECIAL_BELOW.get(data["type"], ())
    above = SPECIAL_ABOVE.get(data["type"], ())
    # At most half of the values are common ones, so that most rows have a
    # histogram. PostgreSQL lists them by frequency, not by value.
    pick = st.lists(st.sampled_from(texts), unique=True, max_size=len(texts) // 2)
    common = draw(pick) if texts else []
    specials = below + above
    if len(specials) > 0 and draw(st.booleans()):
        common.append(draw(st.sampled_from(specials)))
    common = draw(st.permutations(common))
    bounds = [t for t in texts if t not in common]
    lead = list(below[: draw(st.integers(0, len(below)))])
    trail = list(above[len(above) - draw(st.integers(0, len(above))) :])
    data["reltuples"] = draw(st.lists(reltuples_texts, min_size=1, max_size=3))
    # Mostly a share of NULL rows and common values that leaves rows for the
    # histogram.
    data["null_frac"] = draw(st.floats(0, 0.3).map("{:g}".format) | float4_texts)
    share = st.floats(0, 1 / (2 * len(common) + 2)).map("{:g}".format)
    freqs = [draw(share) for _ in common]
    data["most_common_vals"] = array_text(draw, common) if common else None
    data["most_common_freqs"] = array_text(draw, freqs) if common else None
    with_histogram = len(bounds) >= 2 and draw(st.booleans())
    data["histogram_bounds"] = array_text(draw, lead + bounds + trail) if with_histogram else None
    data["modified_since_analyze"] = draw(st.none() | st.integers(0, 10**9))
    return data


@st.composite
def valid_samples(draw: st.DrawFn) -> dict[str, Any]:
    """A valid sample of section 14, with special values for the types that have them."""
    data, codec = column_and_type(draw)
    _maybe_collate(draw, data)
    data["partitions"] = draw(partition_counts)
    data["rows_estimate"] = draw(st.integers(0, 10**12) | st.sampled_from([0, 2**63 - 1]))
    data["sample_null_rows"] = draw(st.integers(0, 100) | st.integers(0, 10**6))
    values = [codec.text(v) for v in window(draw, codec, max_size=40)]
    specials = SPECIAL_BELOW.get(data["type"], ()) + SPECIAL_ABOVE.get(data["type"], ())
    values += [v for v in specials if draw(st.booleans())]
    rows = st.integers(1, 100) | st.integers(1, 10**6)
    values = draw(st.permutations(values))
    data["sample_values"] = [{"value": v, "rows": draw(rows)} for v in values]
    return data


@st.composite
def valid_counts(draw: st.DrawFn) -> dict[str, Any]:
    """A valid input of section 16: a column of any type, with its row counts."""
    data: dict[str, Any] = {
        "column": draw(columns),
        "type": draw(st.sampled_from(["uuid", "text", "boolean", "character varying(20)"]) | text),
        "partitions": draw(partition_counts),
        "null_rows": draw(st.just(0) | st.integers(0, 10**6) | st.integers(0, 2**63 - 1)),
        "non_null_rows": draw(st.integers(0, 10**12) | st.sampled_from([0, 2**63 - 1])),
    }
    if draw(st.booleans()):
        data["source"] = draw(sources())
    return data


def _odd_texts(*names: str) -> Callable[[st.DrawFn, dict[str, Any]], None]:
    """A break that gives one of the named text fields odd text, or something else."""

    def odd_text(draw: st.DrawFn, data: dict[str, Any]) -> None:
        name = draw(st.sampled_from(names))
        data[name] = draw(odd_texts | json_values)

    return odd_text


def _odd_array_element(draw: st.DrawFn, data: dict[str, Any]) -> None:
    # One more element at the end of an array text: an odd value, a common
    # value with no frequency, or a bound out of order.
    fields = ("most_common_vals", "most_common_freqs", "histogram_bounds")
    arrays = [name for name in fields if isinstance(data.get(name), str) and data[name]]
    if arrays:
        name = draw(st.sampled_from(arrays))
        items = data[name][1:-1]
        data[name] = "{" + items + ("," if items else "") + array_text(draw, [draw(odd_texts)])[1:]


def _odd_reltuples(draw: st.DrawFn, data: dict[str, Any]) -> None:
    # -1 is a relation that was never vacuumed or analyzed. Reading the
    # statistics stops there (spec section 13), so the conversion refuses it.
    odd = odd_texts | st.sampled_from(["-1", "NaN", "1e+400"])
    data["reltuples"] = draw(st.lists(odd | reltuples_texts, max_size=3) | json_values)


def _odd_sample_values(draw: st.DrawFn, data: dict[str, Any]) -> None:
    entries = data["sample_values"]
    if entries and draw(st.booleans()):
        entry = draw(st.sampled_from(entries))
        if draw(st.booleans()):
            entry["value"] = draw(odd_values | json_values)
        else:
            entry["rows"] = draw(numbers | st.sampled_from([0, -1, 2**63, True]))
    elif entries:
        entries.append(dict(draw(st.sampled_from(entries))))
    else:
        data["sample_values"] = draw(json_values)


PG_STATS_BREAKS: tuple[Callable[[st.DrawFn, dict[str, Any]], None], ...] = (
    _odd_numbers("partitions", "modified_since_analyze", "scale"),
    _odd_texts("null_frac", "most_common_vals", "most_common_freqs", "histogram_bounds"),
    _odd_array_element,
    _odd_reltuples,
    _odd_type,
    _odd_collate,
    _break_field,
    _unknown_field,
)
SAMPLE_BREAKS: tuple[Callable[[st.DrawFn, dict[str, Any]], None], ...] = (
    _odd_numbers("partitions", "rows_estimate", "sample_null_rows", "scale"),
    _odd_sample_values,
    _odd_type,
    _odd_collate,
    _break_field,
    _unknown_field,
)
HASH_BREAKS: tuple[Callable[[st.DrawFn, dict[str, Any]], None], ...] = (
    _odd_numbers("partitions", "null_rows", "non_null_rows"),
    _odd_texts("column", "type"),
    _break_field,
    _unknown_field,
)


@st.composite
def inputs(
    draw: st.DrawFn,
    valid: st.SearchStrategy[dict[str, Any]],
    breaks: tuple[Callable[[st.DrawFn, dict[str, Any]], None], ...],
) -> object:
    """A valid input, one with a few rules broken, or a JSON value that is no input."""
    data: Any = draw(valid)
    if draw(st.booleans()):  # half of the inputs keep to the rules
        return data
    for index in sorted(draw(st.sets(st.integers(0, len(breaks) - 1), min_size=1, max_size=2))):
        breaks[index](draw, data)
    if not draw(st.integers(0, 50)):
        data = draw(json_values)
    return data


def _converted(conversion: Callable[[object], object]) -> Callable[[object], object]:
    """The ``expected`` of a fixture of spec section 13 or 14: the converted input."""
    return lambda data: {"spec_version": SPEC_VERSION, "input": conversion(data)}


class Option(NamedTuple):
    """An input option of the Rust command line, and how the Python core reads its input."""

    name: str
    # The folder of spec/fixtures whose fixtures have this option's inputs.
    folder: str
    inputs: st.SearchStrategy[object]
    # What the command line plans, and what a fixture of the folder expects.
    planner: Callable[[object], Plan]
    expected: Callable[[object], object]


OPTIONS = (
    Option("--stats", "", inputs(valid_inputs(), BREAKS), plan, lambda d: plan(d).to_dict()),
    Option(
        "--pg-stats",
        "pg-stats",
        inputs(valid_pg_stats(), PG_STATS_BREAKS),
        lambda d: plan(from_pg_stats(d)),
        _converted(from_pg_stats),
    ),
    Option(
        "--sample",
        "sample",
        inputs(valid_samples(), SAMPLE_BREAKS),
        lambda d: plan(from_sample(d)),
        _converted(from_sample),
    ),
    Option(
        "--hash",
        "hash",
        inputs(valid_counts(), HASH_BREAKS),
        hash_plan,
        lambda d: hash_plan(d).to_dict(),
    ),
)


def write_difference(data: object, outputs: Mapping[str, object], option: Option) -> None:
    """Write the input as a fixture of the option's folder, with what each side printed."""
    DIFFERENCE.parent.mkdir(parents=True, exist_ok=True)
    fixture = {
        "description": (
            f"The Rust command line prints something else than Python with {option.name}: "
            f"an input for spec/fixtures/{option.folder}."
        ),
        "input": data,
        "expected": expected(data, option.expected),
        "outputs": outputs,
    }
    DIFFERENCE.write_text(json.dumps(fixture, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("option", OPTIONS, ids=lambda option: option.name.lstrip("-"))
@given(case=st.data(), ascii_only=st.booleans(), with_partitions=st.booleans())
def test_the_rust_command_line_prints_what_python_prints(
    *, option: Option, case: st.DataObject, ascii_only: bool, with_partitions: bool
) -> None:
    data = case.draw(option.inputs, label="input")
    # --partitions on the command line adds the field. The crate reads it as
    # an i128, which holds every number the planner could take.
    partitions = None
    if with_partitions and isinstance(data, dict):
        number = data.get("partitions")
        if type(number) is int and abs(number) < 2**100:
            partitions = data.pop("partitions")
    stdin = json.dumps(data, ensure_ascii=ascii_only)
    # Python reads the same text as the crate.
    decoded: Any = json.loads(stdin)
    if partitions is not None:
        decoded["partitions"] = partitions
    try:
        python = {form: python_prints(decoded, form, option.planner) for form in _PLAN_FORMATS}
    except Exception as error:
        write_difference(decoded, {"python": f"{type(error).__name__}: {error}"}, option)
        raise
    rust = {form: rust_prints(stdin, form, partitions, option.name) for form in _PLAN_FORMATS}
    event(python["text"].stderr.split(":")[1].strip() if python["text"].code else "plan")
    differ = {
        form: {"python": python[form]._asdict(), "rust": rust[form]._asdict()}
        for form in _PLAN_FORMATS
        if python[form] != rust[form]
    }
    if differ:
        write_difference(decoded, differ, option)
    assert not differ, json.dumps(differ, indent=2)
