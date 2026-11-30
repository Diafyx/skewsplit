"""Properties of the value codecs, checked against independent oracles.

The oracles are the standard library's own date arithmetic, ``Decimal``,
``Fraction``, ``float``, ``struct``, ``int`` and ``uuid``. None of them shares
code with the codecs.
"""

from __future__ import annotations

import datetime as dt
import struct
import uuid
from decimal import Decimal
from fractions import Fraction

from hypothesis import given
from hypothesis import strategies as st

from skewsplit.core.codecs import Codec, codec_for
from skewsplit.core.errors import SpecError

# Naive, like the ordinals: timestamptz values are in UTC.
EPOCH = dt.datetime.combine(dt.date(1970, 1, 1), dt.time())
MICROSECOND = dt.timedelta(microseconds=1)
INT64 = (-(2**63), 2**63 - 1)
FIXED_TYPES = (
    "int2",
    "int4",
    "int8",
    "date",
    "timestamp",
    "timestamptz",
    "uuid",
    "float4",
    "float8",
)
FLOAT_FORMATS = {"float4": ">f", "float8": ">d"}
SCALES = st.sampled_from([0, 1, 2, 6, 18, 19, 25, 1000])


@st.composite
def codecs(draw: st.DrawFn) -> Codec:
    type_name = draw(st.sampled_from((*FIXED_TYPES, "numeric")))
    return codec_for(type_name, draw(SCALES) if type_name == "numeric" else None)


@given(st.data())
def test_every_ordinal_round_trips_through_text(data: st.DataObject) -> None:
    codec = data.draw(codecs())
    ordinal = data.draw(st.integers(codec.min_ordinal, codec.max_ordinal))
    text = codec.text(ordinal)
    assert codec.parse(text) == ordinal
    assert codec.literal(ordinal) in {text, f"'{text}'::{codec.type_name}"}


@given(st.data())
def test_order_of_ordinals_is_order_of_values(data: st.DataObject) -> None:
    codec = data.draw(codecs())
    a, b = (data.draw(st.integers(codec.min_ordinal, codec.max_ordinal)) for _ in range(2))
    # Canonical date, timestamp and uuid text sorts like the value; numbers sort as Decimal.
    if codec.type_name in {"date", "timestamp", "timestamptz", "uuid"}:
        assert (a < b) == (codec.text(a) < codec.text(b))
    else:
        assert (a < b) == (Decimal(codec.text(a)) < Decimal(codec.text(b)))


def outcome(codec: Codec, text: str) -> int | str:
    """Return the ordinal of ``text``, or the error code if it does not parse."""
    try:
        return codec.parse(text)
    except SpecError as error:
        return error.code


@given(st.text())
def test_any_text_parses_or_fails_with_a_value_error_code(text: str) -> None:
    for codec in (*(codec_for(t, None) for t in FIXED_TYPES), codec_for("numeric", 2)):
        result = outcome(codec, text)
        if isinstance(result, str):
            assert result in {"invalid_value", "value_out_of_range"}
        else:
            assert codec.min_ordinal <= result <= codec.max_ordinal


@given(st.from_regex(r"-?[0-9]{1,22}", fullmatch=True), st.sampled_from(["int2", "int4", "int8"]))
def test_integers_match_int(text: str, type_name: str) -> None:
    codec = codec_for(type_name, None)
    value = int(text)
    if str(value) != text:  # a leading zero, or -0
        expected: int | str = "invalid_value"
    elif not codec.min_ordinal <= value <= codec.max_ordinal:
        expected = "value_out_of_range"
    else:
        expected = value
    assert outcome(codec, text) == expected


@given(st.from_regex(r"-?(0|[1-9][0-9]{0,22})(\.[0-9]{1,6})?", fullmatch=True), st.integers(0, 4))
def test_numerics_match_decimal(text: str, scale: int) -> None:
    codec = codec_for("numeric", scale)
    value = Decimal(text).scaleb(scale)
    if len(text.partition(".")[2]) > scale or (text.startswith("-") and value == 0):
        expected: int | str = "invalid_value"
    elif not INT64[0] <= value <= INT64[1]:
        expected = "value_out_of_range"
    else:
        expected = int(value)
        assert Decimal(codec.text(expected)) == Decimal(text)
    assert outcome(codec, text) == expected


def timestamp_text(moment: dt.datetime, fraction_digits: int) -> str:
    """Write a datetime in PostgreSQL's ISO form, with a fraction of the given length."""
    text = (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d} "
        f"{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}"
    )
    if fraction_digits:
        text += "." + f"{moment.microsecond:06d}"[:fraction_digits]
    return text


@given(st.datetimes(), st.integers(0, 6), st.sampled_from(["timestamp", "timestamptz"]))
def test_timestamps_match_datetime(moment: dt.datetime, digits: int, type_name: str) -> None:
    # A shorter fraction drops trailing digits, so compare with the truncated value.
    kept = int(f"{moment.microsecond:06d}"[:digits].ljust(6, "0"))
    moment = moment.replace(microsecond=kept)
    suffix = "+00" if type_name == "timestamptz" else ""
    codec = codec_for(type_name, None)
    ordinal = codec.parse(timestamp_text(moment, digits) + suffix)
    assert ordinal == (moment - EPOCH) // MICROSECOND
    canonical = timestamp_text(moment, 6).rstrip("0") if kept else timestamp_text(moment, 0)
    assert codec.text(ordinal) == canonical + suffix


@given(st.uuids(allow_nil=True))
def test_uuids_match_uuid(value: uuid.UUID) -> None:
    codec = codec_for("uuid", None)
    ordinal = codec.parse(str(value))
    assert ordinal == value.int - 2**127
    assert codec.text(ordinal) == str(value)


# Python's UUID reads the forms PostgreSQL reads (upper case, braces, no
# hyphens) and prints the one PostgreSQL prints; only that one is accepted.
@given(st.text(alphabet="0123456789abcdefABCDEF-{}:urn ", max_size=45) | st.uuids().map(str))
def test_uuids_are_read_only_in_the_form_postgres_prints(text: str) -> None:
    try:
        canonical: str | None = str(uuid.UUID(text))
    except ValueError:
        canonical = None
    accepted = outcome(codec_for("uuid", None), text) != "invalid_value"
    assert accepted == (canonical == text)


def float_ordinal(value: float, type_name: str) -> int:
    """The sign and magnitude bits of a float, by struct."""
    magnitude = int.from_bytes(struct.pack(FLOAT_FORMATS[type_name], abs(value)), "big")
    return -magnitude if str(value).startswith("-") else magnitude


def float_value(magnitude: int, type_name: str) -> float:
    """The float of a magnitude, by struct."""
    size = struct.calcsize(FLOAT_FORMATS[type_name])
    return float(struct.unpack(FLOAT_FORMATS[type_name], magnitude.to_bytes(size, "big"))[0])


def reads_back(text: str, magnitude: int, type_name: str) -> bool:
    """Whether the exact value of the text rounds to the float of this magnitude.

    It does when it is nearer to it than to either neighbour, or as near as a
    neighbour and the magnitude is even. The neighbour above the largest
    finite value is the infinity of the format.
    """
    value = abs(Fraction(text))
    here = Fraction(float_value(magnitude, type_name))
    below = Fraction(float_value(magnitude - 1, type_name)) if magnitude else -here
    above_magnitude = magnitude + 1
    if float_value(above_magnitude, type_name) == float("inf"):
        above = here + (here - Fraction(float_value(magnitude - 1, type_name)))
    else:
        above = Fraction(float_value(above_magnitude, type_name))
    low, high = (below + here) / 2, (here + above) / 2
    even = magnitude % 2 == 0
    return (low < value < high) or (even and value in (low, high))


@given(st.floats(allow_nan=False, allow_infinity=False))
def test_float8_matches_float(value: float) -> None:
    codec = codec_for("float8", None)
    ordinal = float_ordinal(value, "float8")
    text = codec.text(ordinal)
    assert float(text) == value
    # repr also writes the shortest digits that read back, the closest of them.
    assert Decimal(text) == Decimal(repr(abs(value) if value == 0 else value))
    assert codec.parse(text) == ordinal


@given(st.floats(width=32, allow_nan=False, allow_infinity=False))
def test_float4_text_is_the_shortest_that_reads_back(value: float) -> None:
    codec = codec_for("float4", None)
    ordinal = float_ordinal(value, "float4")
    magnitude = abs(ordinal)
    text = codec.text(ordinal)
    assert codec.parse(text) == ordinal
    if magnitude == 0:
        assert text == "0"
        return
    assert reads_back(text, magnitude, "float4")
    # No text with one digit fewer reads back: rounding the value to one digit
    # fewer, up or down, gives the only two candidates.
    digits = len(Decimal(text).normalize().as_tuple().digits)
    if digits > 1:
        exact = Decimal(float_value(magnitude, "float4"))
        quantum = Decimal(1).scaleb(exact.adjusted() - digits + 2)
        for rounding in ("ROUND_FLOOR", "ROUND_CEILING"):
            shorter = exact.quantize(quantum, rounding=rounding)
            assert not reads_back(str(shorter), magnitude, "float4"), (text, shorter)


@given(st.dates())
def test_dates_match_date(day: dt.date) -> None:
    codec = codec_for("date", None)
    text = f"{day.year:04d}-{day.month:02d}-{day.day:02d}"
    ordinal = codec.parse(text)
    assert ordinal == (day - EPOCH.date()).days
    assert codec.text(ordinal) == text
