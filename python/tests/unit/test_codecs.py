from __future__ import annotations

import doctest
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from skewsplit.core import codecs
from skewsplit.core.codecs import codec_for
from skewsplit.core.errors import SpecError

# The nearest spec/ above, so a copy of the tests one folder deeper, as make
# mutation runs them, finds it too.
SPEC = next(path for path in Path(__file__).parents if (path / "spec").is_dir()) / "spec"
FIXTURES = SPEC / "fixtures"
# Digits of another script, which a regex using \d would accept.
FULLWIDTH_ONE, FULLWIDTH_TWO = chr(0xFF11), chr(0xFF12)


def parse_error(type_name: str, text: str, scale: int | None = None) -> SpecError:
    with pytest.raises(SpecError) as caught:
        codec_for(type_name, scale).parse(text)
    return caught.value


# Spec section 2: the limits of every type, with their text forms.
@pytest.mark.parametrize(
    ("type_name", "scale", "limits", "texts"),
    [
        ("int2", None, (-32768, 32767), ("-32768", "32767")),
        ("int4", None, (-2147483648, 2147483647), ("-2147483648", "2147483647")),
        ("int8", None, (-(2**63), 2**63 - 1), ("-9223372036854775808", "9223372036854775807")),
        ("numeric", 0, (-(2**63), 2**63 - 1), ("-9223372036854775808", "9223372036854775807")),
        ("numeric", 2, (-(2**63), 2**63 - 1), ("-92233720368547758.08", "92233720368547758.07")),
        ("date", None, (-719162, 2932896), ("0001-01-01", "9999-12-31")),
        (
            "timestamp",
            None,
            (-62135596800000000, 253402300799999999),
            ("0001-01-01 00:00:00", "9999-12-31 23:59:59.999999"),
        ),
        (
            "timestamptz",
            None,
            (-62135596800000000, 253402300799999999),
            ("0001-01-01 00:00:00+00", "9999-12-31 23:59:59.999999+00"),
        ),
        (
            "uuid",
            None,
            (-(2**127), 2**127 - 1),
            ("00000000-0000-0000-0000-000000000000", "ffffffff-ffff-ffff-ffff-ffffffffffff"),
        ),
        ("float4", None, (-2139095039, 2139095039), ("-3.4028235e+38", "3.4028235e+38")),
        (
            "float8",
            None,
            (-9218868437227405311, 9218868437227405311),
            ("-1.7976931348623157e+308", "1.7976931348623157e+308"),
        ),
    ],
)
def test_limits(
    type_name: str, scale: int | None, limits: tuple[int, int], texts: tuple[str, str]
) -> None:
    codec = codec_for(type_name, scale)
    low, high = limits
    assert (codec.min_ordinal, codec.max_ordinal) == limits
    assert (codec.text(low), codec.text(high)) == texts
    assert (codec.parse(texts[0]), codec.parse(texts[1])) == limits
    for outside in (low - 1, high + 1):
        with pytest.raises(SpecError, match="outside") as caught:
            codec.text(outside)
        assert caught.value.code == "value_out_of_range"


# The examples of spec section 2.
@pytest.mark.parametrize(
    ("type_name", "scale", "text", "ordinal", "canonical"),
    [
        ("date", None, "2026-11-18", 20775, "2026-11-18"),
        ("timestamptz", None, "2026-11-18 15:30:00.25+00", 1795015800250000, None),
        (
            "timestamp",
            None,
            "2026-11-18 15:30:00.250000",
            1795015800250000,
            "2026-11-18 15:30:00.25",
        ),
        ("timestamp", None, "1970-01-01 00:00:00.000000", 0, "1970-01-01 00:00:00"),
        ("timestamp", None, "1969-12-31 23:59:59.999999", -1, None),
        ("numeric", 2, "12.5", 1250, "12.50"),
        ("numeric", 2, "-0.07", -7, None),
        ("numeric", 2, "0", 0, "0.00"),
        ("numeric", 0, "-12", -12, None),
        ("numeric", 1000, "0." + "0" * 999 + "1", 1, None),
        ("int4", None, "-5", -5, None),
        ("int2", None, "0", 0, None),
        ("uuid", None, "80000000-0000-0000-0000-000000000000", 0, None),
        ("uuid", None, "7fffffff-ffff-ffff-ffff-ffffffffffff", -1, None),
        ("uuid", None, "80000000-0000-0000-0000-0000000000ff", 255, None),
        # The value's number, 0xa0eebc99..., minus 2^127: the top bit flips.
        (
            "uuid",
            None,
            "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11",
            0x20EEBC999C0B4EF8BB6D6BB9BD380A11,
            None,
        ),
        # A float's ordinal is its magnitude, the bits of its absolute value.
        ("float8", None, "1", 0x3FF0000000000000, None),
        ("float8", None, "-1", -0x3FF0000000000000, None),
        ("float4", None, "0.1", 1036831949, None),
        ("float4", None, "1e-45", 1, None),
        ("float8", None, "5e-324", 1, None),
        ("float8", None, "-5e-324", -1, None),
        # -0 and 0 are equal in PostgreSQL, so both are ordinal 0, written 0.
        ("float8", None, "-0", 0, "0"),
        ("float4", None, "0", 0, None),
        # Ties go to the even last digit: 33539.0625 is 33539.062, not .063.
        ("float4", None, "33539.062", 1191379728, None),
        # The layouts: an exponent below 10^-4 and from 10^6 (float4) or 10^15.
        ("float4", None, "0.0001", 953267991, None),
        ("float4", None, "1e-05", 925353388, None),
        ("float4", None, "100000", 1203982336, None),
        ("float4", None, "1e+06", 1232348160, None),
        ("float4", None, "1.6777218e+07", 1266679809, None),
        ("float8", None, "100000000000000", 4816244402031689728, None),
        ("float8", None, "1e+15", 4831355200913801216, None),
        ("float8", None, "123.456", 4638387860618067575, None),
        ("float8", None, "-0.0012", -4563176846121054817, None),
        ("float8", None, "1.5e-07", 4504762867522569078, None),
        ("float8", None, "2.2250738585072014e-308", 0x0010000000000000, None),
        # Powers of two, whose neighbour below is half as far as the one above:
        # rounding to 16 or 8 digits gives ...044 and ...774, which read back
        # as other floats, so the farther ...045 and ...775 win.
        ("float8", None, "7.120236347223045e-307", 27021597764222976, None),
        ("float4", None, "1.2621775e-29", 260046848, None),
        # A text exactly halfway to a neighbour reads back but never fits:
        # 7.24436e+08, 5.495409e+07, 6.91e+21 and 3.3e+22 are halfway.
        ("float4", None, "7.2443597e+08", 1311553552, None),
        ("float4", None, "-5.4954088e+07", -1280418330, None),
        ("float8", None, "6.910000000000001e+21", 4933527881869689812, None),
        ("float8", None, "3.2999999999999998e+22", 4943813004708415178, None),
    ],
)
def test_parse_and_text(
    type_name: str, scale: int | None, text: str, ordinal: int, canonical: str | None
) -> None:
    codec = codec_for(type_name, scale)
    assert codec.parse(text) == ordinal
    assert codec.text(ordinal) == (text if canonical is None else canonical)


# The rendering rules of spec section 5.
@pytest.mark.parametrize(
    ("type_name", "scale", "text", "literal"),
    [
        ("int4", None, "42", "42"),
        ("int8", None, "-5", "-5"),
        ("numeric", 2, "12.5", "12.50"),
        ("date", None, "2026-11-18", "'2026-11-18'::date"),
        ("timestamp", None, "2026-11-18 15:30:00", "'2026-11-18 15:30:00'::timestamp"),
        ("timestamptz", None, "2026-11-18 15:30:00+00", "'2026-11-18 15:30:00+00'::timestamptz"),
        (
            "uuid",
            None,
            "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11",
            "'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11'::uuid",
        ),
        ("float4", None, "0.1", "'0.1'::float4"),
        ("float8", None, "-1.5e-07", "'-1.5e-07'::float8"),
    ],
)
def test_literal(type_name: str, scale: int | None, text: str, literal: str) -> None:
    codec = codec_for(type_name, scale)
    assert codec.literal(codec.parse(text)) == literal


@pytest.mark.parametrize(
    ("type_name", "scale", "text"),
    [
        *(
            ("int4", None, text)
            for text in (
                "",
                "+1",
                "01",
                "1.0",
                "1e3",
                " 1",
                "1 ",
                "1\n",
                "1_000",
                FULLWIDTH_ONE,
                "--1",
            )
        ),
        *(("numeric", 2, text) for text in ("0.125", ".5", "1.", "+1", "01.5", "1e2", "1,5")),
        ("numeric", 0, "1.0"),
        *(
            ("date", None, text)
            for text in (
                "2026-02-30",
                "2026-13-01",
                "0000-01-01",
                "2026-2-01",
                "20261118",
                "12026-01-01",
                "2026-11-18 00:00:00",
                FULLWIDTH_TWO + "026-11-18",
            )
        ),
        *(
            ("timestamp", None, text)
            for text in (
                "2026-11-18T15:30:00",
                "2026-11-18 15:30",
                "2026-11-18 24:00:00",
                "2026-11-18 15:60:00",
                "2026-11-18 15:30:60",
                "2026-11-18 15:30:00.",
                "2026-11-18 15:30:00.1234567",
                "2026-11-18 15:30:00+00",
                "2026-02-29 00:00:00",
            )
        ),
        *(
            ("timestamptz", None, text)
            for text in (
                "2026-11-18 15:30:00",
                "2026-11-18 15:30:00+01",
                "2026-11-18 15:30:00+00:00",
                "2026-11-18 15:30:00Z",
                "2026-11-18 15:30:00.5 +00",
            )
        ),
        *(
            ("uuid", None, text)
            for text in (
                "",
                "A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11",
                "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380A11",
                "{a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11}",
                "a0eebc999c0b4ef8bb6d6bb9bd380a11",
                "a0eebc99-9c0b4ef8-bb6d-6bb9bd380a11",
                "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a1",
                "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a111",
                "a0eebc99-9c0b-4ef8-bb6d6-bb9bd380a11",
                "a0eebc9-99c0b-4ef8-bb6d-6bb9bd380a11",
                "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a1g",
                "a0eebc99_9c0b_4ef8_bb6d_6bb9bd380a11",
                "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11\n",
                " a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11",
                "a0eebc99-9c0b-4ef8-bb6d-6bb9bd38" + FULLWIDTH_ONE + "a11",
                "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a1/",
                "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a1:",
                "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a1`",
                "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a-1",
                "a0eebc9909c0b-4ef8-bb6d-6bb9bd380a11",
            )
        ),
        *(
            ("float8", None, text)
            for text in (
                "",
                "-1.0",
                "0.10",
                "1.",
                ".5",
                "+1",
                "01",
                "--1",
                "-0.0",
                "1e2",
                "1e+2",
                "1E+20",
                "1e+0020",
                "1e20",
                "1000000000000000",
                "0.00001",
                "1.5e-7",
                " 1",
                "1 ",
                "inf",
                FULLWIDTH_ONE,
                "1" * 40,
                "1e-400",
                "0.30000000000000001",
                "6.91e+21",
                "3.3e+22",
            )
        ),
        *(
            ("float4", None, text)
            for text in (
                "1000000",
                "33539.063",
                "0.1000000015",
                "1.4e-45",
                "16777217.000000001",
                "7.24436e+08",
                "-5.495409e+07",
                # Just below the halfway point to 2^128, so the largest float4
                # (3.4028235e+38) and not infinity; a float8 rounds it up to
                # that point, so it must not be read through one.
                "3.4028235677973366e+38",
            )
        ),
    ],
)
def test_text_outside_the_form_is_invalid_value(
    type_name: str, scale: int | None, text: str
) -> None:
    error = parse_error(type_name, text, scale)
    assert error.code == "invalid_value"
    assert "expected" in error.message


@pytest.mark.parametrize(
    ("type_name", "scale", "text", "reason"),
    [
        ("date", None, "infinity", "special values"),
        ("timestamptz", None, "-infinity", "special values"),
        ("numeric", 2, "NaN", "special values"),
        ("date", None, "0044-03-15 BC", "before year 1"),
        ("timestamp", None, "0001-12-31 23:00:00 BC", "before year 1"),
        ("int4", None, "-0", "without a minus sign"),
        ("numeric", 2, "-0.00", "without a minus sign"),
        ("numeric", 2, "-0", "without a minus sign"),
        ("float8", None, "NaN", "special values"),
        ("float4", None, "-Infinity", "special values"),
        ("float8", None, "-0.0", "shortest digits"),
    ],
)
def test_invalid_values_explain_why(
    type_name: str, scale: int | None, text: str, reason: str
) -> None:
    error = parse_error(type_name, text, scale)
    assert error.code == "invalid_value"
    assert reason in error.message


@pytest.mark.parametrize(
    ("type_name", "scale", "text"),
    [
        ("int2", None, "32768"),
        ("int2", None, "-32769"),
        ("int4", None, "2147483648"),
        ("int8", None, "9223372036854775808"),
        ("int8", None, "-9223372036854775809"),
        ("int8", None, "10000000000000000000"),
        ("int8", None, "1" * 5000),
        ("int2", None, "-" + "9" * 30),
        ("numeric", 2, "92233720368547758.08"),
        ("numeric", 2, "-92233720368547758.09"),
        ("numeric", 0, "9" * 5000),
        ("numeric", 1000, "1"),
        ("float4", None, "1e+39"),
        ("float4", None, "-3.4028236e+38"),
        ("float4", None, "3.4028235677973367e+38"),
        ("float8", None, "1e+309"),
        ("float8", None, "-1.7976931348623159e+308"),
    ],
)
def test_values_beyond_the_type_are_out_of_range(
    type_name: str, scale: int | None, text: str
) -> None:
    assert parse_error(type_name, text, scale).code == "value_out_of_range"


def test_the_uuid_message_names_its_form() -> None:
    assert parse_error("uuid", "x").message == (
        "'x' is not a valid uuid value: expected 32 lowercase hexadecimal digits in groups"
        " of 8, 4, 4, 4 and 12, such as a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"
    )


def test_the_float_message_names_its_form() -> None:
    assert parse_error("float4", "1000000").message == (
        "'1000000' is not a valid float4 value: expected a number with the shortest digits"
        " closer to the value than to any other float, as PostgreSQL prints it, such as 0.1,"
        " -2.5 or 1e+20"
    )


def test_messages_shorten_long_values() -> None:
    message = parse_error("int8", "1" * 5000).message
    assert message.startswith("'" + "1" * 40 + "'... is outside the int8 range")


@pytest.mark.parametrize(
    ("type_name", "scale", "message"),
    [
        ("jsonb", None, "type 'jsonb' is not supported"),
        ("numeric", -1, "outside 0 to 1000"),
        ("numeric", 1001, "outside 0 to 1000"),
        ("int4", 0, "only for numeric"),
        ("date", 2, "only for numeric"),
        ("text", 2, "only for numeric"),
    ],
)
def test_codec_for_rejects_unsupported_types(
    type_name: str, scale: int | None, message: str
) -> None:
    with pytest.raises(SpecError, match=message) as caught:
        codec_for(type_name, scale)
    assert caught.value.code == "unsupported_type"


def test_a_text_ordinal_is_its_position_in_byte_order() -> None:
    # U+FF5A is below U+1F600, though not in UTF-16; "b" is below "bc".
    ordered = ["", "B", "b", "bc", "\u00e9", "\uff5a", "\U0001f600"]
    codec = codec_for("text", None).for_values([*reversed(ordered), "b"])
    assert (codec.min_ordinal, codec.max_ordinal) == (0, 6)
    assert [codec.parse(text) for text in ordered] == list(range(7))
    assert [codec.text(ordinal) for ordinal in range(7)] == ordered
    assert sorted(ordered, key=str.encode) == ordered


def test_a_text_codec_without_values_has_no_ordinals() -> None:
    codec = codec_for("text", None)
    assert (codec.min_ordinal, codec.max_ordinal) == (0, -1)
    assert codec.canonical("a") == "a"


def test_a_codec_of_another_type_does_not_read_the_values() -> None:
    codec = codec_for("int4", None)
    assert codec.for_values(["x"]) is codec


def test_a_text_outside_the_input_is_out_of_range() -> None:
    codec = codec_for("text", None).for_values(["a", "b"])
    for find, what in (
        (lambda: codec.parse("aa"), "'aa'"),
        (lambda: codec.text(2), "ordinal 2"),
        (lambda: codec.text(-1), "ordinal -1"),
    ):
        with pytest.raises(SpecError) as caught:
            find()
        assert caught.value.code == "value_out_of_range"
        assert caught.value.message == f"{what} is not among the 2 distinct texts of the input"


# An unpaired surrogate is no character: the crate refuses such JSON as a whole.
@pytest.mark.parametrize("text", ["\0", "a\0 bc", chr(0xD800), "a" + chr(0xDFFF)])
def test_text_without_a_form_in_utf8_is_invalid(text: str) -> None:
    codec = codec_for("text", None)
    for read in (codec.parse, codec.canonical, lambda text: codec.for_values(["a", text])):
        with pytest.raises(SpecError) as caught:
            read(text)
        assert caught.value.code == "invalid_value"
        assert caught.value.message == (
            f"{text!r} is not a valid text value: expected text without U+0000 or an unpaired"
            " surrogate"
        )


@pytest.mark.parametrize(
    ("text", "literal"),
    [
        ("", "''"),
        ("ORD-000123", "'ORD-000123'"),
        ("it's", "'it''s'"),
        ("a\\b", r"E'a\\b'"),
        ("\\", r"E'\\'"),
        ("\\'; --", r"E'\\''; --'"),
        ("new\nline", "'new\nline'"),
    ],
)
def test_text_literals(text: str, literal: str) -> None:
    assert codec_for("text", None).for_values([text]).literal(0) == literal


def test_messages_quote_and_shorten_a_text() -> None:
    codec = codec_for("text", None).for_values(["a\nb", "x" * 50])
    assert [codec.shown(0), codec.shown(1)] == [r"'a\nb'", "'" + "x" * 40 + "'..."]


def test_a_bpchar_value_is_its_text_without_trailing_spaces() -> None:
    # Spec section 2, the bpchar example: a sorts before a followed by a tab,
    # though as text "a " sorts after it.
    codec = codec_for("bpchar", None).for_values(["b ", "a\t", "a ", "  "])
    assert (codec.type_name, codec.min_ordinal, codec.max_ordinal) == ("bpchar", 0, 3)
    assert [codec.text(ordinal) for ordinal in range(4)] == ["", "a", "a\t", "b"]
    texts = ("", "   ", "a", "a  ", "a\t", "a\t ", "b")
    assert [codec.parse(text) for text in texts] == [0, 0, 1, 1, 2, 2, 3]
    assert codec.literal(1) == "'a'"
    # Only U+0020 counts: a tab or a no-break space at the end stays.
    assert codec.canonical("x \t  ") == "x \t"
    assert codec.canonical("x" + chr(0xA0) + " ") == "x" + chr(0xA0)


def test_a_bpchar_outside_the_input_is_out_of_range() -> None:
    codec = codec_for("bpchar", None).for_values(["a"])
    with pytest.raises(SpecError) as caught:
        codec.parse("b  ")
    assert caught.value.code == "value_out_of_range"
    assert caught.value.message == "'b  ' is not among the 1 distinct texts of the input"


def test_bpchar_with_a_nul_is_invalid() -> None:
    codec = codec_for("bpchar", None)
    for read in (codec.parse, codec.canonical, lambda text: codec.for_values([text])):
        with pytest.raises(SpecError) as caught:
            read("a" + chr(0) + " ")
        assert caught.value.code == "invalid_value"
        assert caught.value.message == (
            "'a\\x00 ' is not a valid bpchar value: expected text without U+0000 or an"
            " unpaired surrogate"
        )


def test_numeric_scale_limits_are_supported() -> None:
    assert codec_for("numeric", 0).text(5) == "5"
    assert codec_for("numeric", 1000).text(-1) == "-0." + "0" * 999 + "1"


INT128_MAX = 2**127 - 1


def unscaled(*texts: str) -> codecs.Codec:
    return codec_for("numeric", None).for_values(texts)


def test_numeric_without_a_scale_uses_the_input_scale() -> None:
    # Spec section 2, the first numeric example without a scale.
    codec = unscaled("12.50", "0.125", "7")
    assert (codec.min_ordinal, codec.max_ordinal) == (-(2**127), INT128_MAX)
    assert [codec.parse(text) for text in ("12.50", "0.125", "7")] == [12500, 125, 7000]
    assert [codec.text(ordinal) for ordinal in (9750, 7000, -5, 0)] == ["9.75", "7", "-0.005", "0"]
    assert codec.literal(12500) == "12.5"
    assert getattr(codec, "scale", None) is None


def test_numeric_without_a_scale_leaves_out_zeros_at_the_end() -> None:
    codec = unscaled("12.50", "7.000", "-0.10")
    assert [codec.parse(text) for text in ("12.50", "12.5", "7", "-0.1")] == [125, 125, 70, -1]
    assert [codec.canonical(text) for text in ("1.500", "7.0", "0.000", "-2")] == [
        "1.5",
        "7",
        "0",
        "-2",
    ]


def test_numeric_without_values_has_input_scale_zero() -> None:
    codec = codec_for("numeric", None)
    assert codec.parse("-42") == -42
    assert codec.text(INT128_MAX) == str(INT128_MAX)


def test_numeric_ordinals_fit_up_to_the_128_bit_limits() -> None:
    low = "-17014118346046923173168730371588410572.8"
    high = "17014118346046923173168730371588410572.7"
    codec = unscaled(low, high, "0")
    assert (codec.parse(low), codec.parse(high)) == (-(2**127), INT128_MAX)
    assert (codec.text(-(2**127)), codec.text(INT128_MAX)) == (low, high)
    # Zero fits however large the input scale is.
    tiny = "0." + "0" * 60 + "1"
    codec = unscaled("0", tiny)
    assert (codec.parse("0"), codec.parse(tiny), codec.text(-1)) == (0, 1, "-" + tiny)


@pytest.mark.parametrize(
    "texts",
    [
        # 2^127, and -2^127 - 1, are one beyond the limits.
        ("0", "170141183460469231731687303715884105728"),
        ("0", "-170141183460469231731687303715884105729"),
        ("0", "17014118346046923173168730371588410572.8"),
        # 40 digits, or 39 above 2^127, with an input scale of 0.
        ("1" + "0" * 39, "0"),
        ("999999999999999999999999999999999999999", "0"),
        # Few digits each, but too many with the input scale of the other value.
        ("1" + "0" * 30, "0." + "0" * 9 + "1"),
    ],
)
def test_numeric_ordinals_that_do_not_fit_are_positions(texts: tuple[str, ...]) -> None:
    codec = unscaled(*texts, texts[0])
    ordered = sorted({codec.canonical(text) for text in texts}, key=Decimal)
    assert (codec.min_ordinal, codec.max_ordinal) == (0, len(ordered) - 1)
    assert [codec.parse(text) for text in ordered] == list(range(len(ordered)))
    assert [codec.text(position) for position in range(len(ordered))] == ordered


def test_numeric_positions_follow_the_numeric_order() -> None:
    # Spec section 2, the second numeric example without a scale.
    big = "1" + "0" * 38
    codec = unscaled(big, "1.0", "0.5", "-3", "-0.25", "1")
    assert [codec.text(position) for position in range(5)] == ["-3", "-0.25", "0.5", "1", big]
    assert codec.parse("1.00") == 3
    assert codec.literal(4) == big
    # A positive value sought past a negative one, and the other way round.
    codec = unscaled(big, "-1", "-2", "-3", "-4", "0.5")
    assert (codec.parse("0.5"), codec.parse("-4")) == (4, 0)


def test_a_numeric_outside_the_input_is_out_of_range() -> None:
    codec = unscaled("1" + "0" * 38, "0.5")
    for find, what in (
        (lambda: codec.parse("0.25"), "'0.25'"),
        (lambda: codec.text(2), "ordinal 2"),
    ):
        with pytest.raises(SpecError) as caught:
            find()
        assert caught.value.code == "value_out_of_range"
        assert caught.value.message == f"{what} is not among the 2 distinct values of the input"
    # With the input scale, a value with more digits after the point has no ordinal.
    with pytest.raises(SpecError) as caught:
        unscaled("0.5").parse("0.25")
    assert caught.value.code == "value_out_of_range"
    assert caught.value.message.startswith("'0.25' is outside the numeric range, -1701411834")


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("-0", "zero is written without a minus sign"),
        ("-0.000", "zero is written without a minus sign"),
        ("1e+05", "expected a number such as 12.5 or -7"),
        ("01.5", "expected a number such as 12.5 or -7"),
        ("1.", "expected a number such as 12.5 or -7"),
        (".5", "expected a number such as 12.5 or -7"),
        ("+1", "expected a number such as 12.5 or -7"),
        (FULLWIDTH_ONE, "expected a number such as 12.5 or -7"),
        ("NaN", "special values such as infinity and NaN have no ordinal"),
    ],
)
def test_numeric_without_a_scale_reads_only_its_form(text: str, reason: str) -> None:
    codec = codec_for("numeric", None)
    for read in (codec.parse, codec.canonical, lambda text: codec.for_values(["1", text])):
        with pytest.raises(SpecError) as caught:
            read(text)
        assert caught.value.code == "invalid_value"
        assert reason in caught.value.message


def test_numeric_without_a_scale_reads_postgresql_limits() -> None:
    longest = "-" + "9" * 131072 + "." + "9" * 16383
    codec = unscaled(longest, "0")
    assert codec.text(0) == longest
    assert codec.canonical("0." + "0" * 16383) == "0"
    # One digit more. Not parameters of the test above: pytest puts those in an
    # environment variable, which Windows limits to 32767 characters.
    for text in ("1" * 131073, "0." + "1" * 16384):
        with pytest.raises(SpecError) as caught:
            codec.parse(text)
        assert caught.value.code == "invalid_value"
        assert "expected a number such as 12.5 or -7" in caught.value.message


def test_module_examples() -> None:
    assert doctest.testmod(codecs).failed == 0


def fixture_files(kind: str) -> list[dict[str, Any]]:
    fixtures = []
    for path in sorted(FIXTURES.glob("*.json")):
        fixture: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        if ("error" in fixture["expected"]) == (kind == "error"):
            fixtures.append(fixture)
    return fixtures


def input_values(inp: dict[str, Any]) -> list[str]:
    histogram = inp["histogram"]
    return [m["value"] for m in inp["mcv"]] + (histogram["bounds"] if histogram else [])


def test_every_plan_fixture_value_round_trips() -> None:
    for fixture in fixture_files("plan"):
        inp, plan = fixture["input"], fixture["expected"]
        codec = codec_for(inp["type"], inp.get("scale")).for_values(input_values(inp))
        for text in input_values(inp):
            ordinal = codec.parse(text)
            assert codec.parse(codec.text(ordinal)) == ordinal
        for predicate in plan["predicates"][1:]:
            ends = [predicate.get("lower"), predicate.get("upper"), predicate]
            for value in (end["value"] for end in ends if end and "value" in end):
                assert codec.text(codec.parse(value)) == value
                assert codec.literal(codec.parse(value)) in predicate["sql"]


@pytest.mark.parametrize("code", ["invalid_value", "value_out_of_range"])
def test_value_error_fixtures_fail_with_their_code(code: str) -> None:
    fixtures = [f for f in fixture_files("error") if f["expected"]["error"]["code"] == code]
    assert fixtures
    for fixture in fixtures:
        inp = fixture["input"]
        codec = codec_for(inp["type"], inp.get("scale"))
        codes = [error_code(codec, text) for text in input_values(inp)]
        assert [c for c in codes if c is not None] == [code], fixture["description"]


def error_code(codec: codecs.Codec, text: str) -> str | None:
    try:
        codec.parse(text)
    except SpecError as error:
        return error.code
    return None
