//! The value codecs (spec section 2), with the same cases as the Python
//! package's `python/tests/unit/test_codecs.py`.

use skewsplit::codecs::{Codec, INT64_MAX, INT64_MIN, TYPE_NAMES, codec_for};
use skewsplit::{ErrorCode, SpecError};

// Digits of another script, which a check for "numeric" characters would accept.
const FULLWIDTH_ONE: &str = "\u{ff11}";
const FULLWIDTH_TWO: &str = "\u{ff12}";

// A type and its scale, two ordinals or values, and so on, as in the Python cases.
type Limits = (
    &'static str,
    Option<i64>,
    (i128, i128),
    (&'static str, &'static str),
);
type Example<'a> = (&'a str, Option<i64>, &'a str, i128, Option<&'a str>);

fn codec(type_name: &str, scale: Option<i64>) -> Codec {
    codec_for(type_name, scale).expect("a supported type")
}

fn parse_error(type_name: &str, scale: Option<i64>, text: &str) -> SpecError {
    codec(type_name, scale)
        .parse(text)
        .expect_err("the text is refused")
}

// Spec section 2: the limits of every type, with their text forms.
#[test]
fn limits() {
    let cases: [Limits; 8] = [
        ("int2", None, (-32768, 32767), ("-32768", "32767")),
        (
            "int4",
            None,
            (-2_147_483_648, 2_147_483_647),
            ("-2147483648", "2147483647"),
        ),
        (
            "int8",
            None,
            (INT64_MIN, INT64_MAX),
            ("-9223372036854775808", "9223372036854775807"),
        ),
        (
            "numeric",
            Some(0),
            (INT64_MIN, INT64_MAX),
            ("-9223372036854775808", "9223372036854775807"),
        ),
        (
            "numeric",
            Some(2),
            (INT64_MIN, INT64_MAX),
            ("-92233720368547758.08", "92233720368547758.07"),
        ),
        (
            "date",
            None,
            (-719_162, 2_932_896),
            ("0001-01-01", "9999-12-31"),
        ),
        (
            "timestamp",
            None,
            (-62_135_596_800_000_000, 253_402_300_799_999_999),
            ("0001-01-01 00:00:00", "9999-12-31 23:59:59.999999"),
        ),
        (
            "timestamptz",
            None,
            (-62_135_596_800_000_000, 253_402_300_799_999_999),
            ("0001-01-01 00:00:00+00", "9999-12-31 23:59:59.999999+00"),
        ),
    ];
    for (type_name, scale, (low, high), (low_text, high_text)) in cases {
        let codec = codec(type_name, scale);
        assert_eq!((codec.min_ordinal(), codec.max_ordinal()), (low, high));
        assert_eq!(codec.text(low).unwrap(), low_text);
        assert_eq!(codec.text(high).unwrap(), high_text);
        assert_eq!(codec.parse(low_text).unwrap(), low);
        assert_eq!(codec.parse(high_text).unwrap(), high);
        for outside in [low - 1, high + 1] {
            let error = codec.text(outside).unwrap_err();
            assert_eq!(error.code(), ErrorCode::ValueOutOfRange);
            assert!(error.message().contains("outside"), "{error}");
            assert!(codec.literal(outside).is_err());
        }
    }
}

// Every 128-bit number is a uuid, so the limits are those of `i128` and no
// ordinal is outside them.
#[test]
fn uuid_limits_are_those_of_i128() {
    let codec = codec("uuid", None);
    assert_eq!(
        (codec.min_ordinal(), codec.max_ordinal()),
        (i128::MIN, i128::MAX)
    );
    let low = "00000000-0000-0000-0000-000000000000";
    let high = "ffffffff-ffff-ffff-ffff-ffffffffffff";
    assert_eq!(codec.text(i128::MIN).unwrap(), low);
    assert_eq!(codec.text(i128::MAX).unwrap(), high);
    assert_eq!(codec.parse(low).unwrap(), i128::MIN);
    assert_eq!(codec.parse(high).unwrap(), i128::MAX);
    assert_eq!(codec.special_values(), &[] as &[&str]);
}

// The examples of spec section 2.
#[test]
fn parse_and_text() {
    let ones = format!("0.{}1", "0".repeat(999));
    let cases: [Example; 16] = [
        ("date", None, "2026-11-18", 20775, None),
        (
            "timestamptz",
            None,
            "2026-11-18 15:30:00.25+00",
            1_795_015_800_250_000,
            None,
        ),
        (
            "timestamp",
            None,
            "2026-11-18 15:30:00.250000",
            1_795_015_800_250_000,
            Some("2026-11-18 15:30:00.25"),
        ),
        (
            "timestamp",
            None,
            "1970-01-01 00:00:00.000000",
            0,
            Some("1970-01-01 00:00:00"),
        ),
        ("timestamp", None, "1969-12-31 23:59:59.999999", -1, None),
        ("numeric", Some(2), "12.5", 1250, Some("12.50")),
        ("numeric", Some(2), "-0.07", -7, None),
        ("numeric", Some(2), "0", 0, Some("0.00")),
        ("numeric", Some(0), "-12", -12, None),
        ("numeric", Some(1000), &ones, 1, None),
        ("int4", None, "-5", -5, None),
        ("int2", None, "0", 0, None),
        (
            "uuid",
            None,
            "80000000-0000-0000-0000-000000000000",
            0,
            None,
        ),
        (
            "uuid",
            None,
            "7fffffff-ffff-ffff-ffff-ffffffffffff",
            -1,
            None,
        ),
        (
            "uuid",
            None,
            "80000000-0000-0000-0000-0000000000ff",
            255,
            None,
        ),
        (
            "uuid",
            None,
            "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11",
            0x20ee_bc99_9c0b_4ef8_bb6d_6bb9_bd38_0a11,
            None,
        ),
    ];
    for (type_name, scale, text, ordinal, canonical) in cases {
        let codec = codec(type_name, scale);
        assert_eq!(codec.parse(text).unwrap(), ordinal, "{text}");
        assert_eq!(codec.text(ordinal).unwrap(), canonical.unwrap_or(text));
    }
}

// The rendering rules of spec section 5.
#[test]
fn literal() {
    let cases: [(&str, Option<i64>, &str, &str); 7] = [
        ("int4", None, "42", "42"),
        ("int8", None, "-5", "-5"),
        ("numeric", Some(2), "12.5", "12.50"),
        ("date", None, "2026-11-18", "'2026-11-18'::date"),
        (
            "timestamp",
            None,
            "2026-11-18 15:30:00",
            "'2026-11-18 15:30:00'::timestamp",
        ),
        (
            "timestamptz",
            None,
            "2026-11-18 15:30:00+00",
            "'2026-11-18 15:30:00+00'::timestamptz",
        ),
        (
            "uuid",
            None,
            "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11",
            "'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11'::uuid",
        ),
    ];
    for (type_name, scale, text, literal) in cases {
        let codec = codec(type_name, scale);
        assert_eq!(codec.literal(codec.parse(text).unwrap()).unwrap(), literal);
    }
}

#[test]
fn text_outside_the_form_is_invalid_value() {
    let fullwidth_one = FULLWIDTH_ONE.to_owned();
    let fullwidth_date = format!("{FULLWIDTH_TWO}026-11-18");
    let mut cases: Vec<(&str, Option<i64>, &str)> = Vec::new();
    for text in [
        "",
        "+1",
        "01",
        "1.0",
        "1e3",
        " 1",
        "1 ",
        "1\n",
        "1_000",
        &fullwidth_one,
        "--1",
    ] {
        cases.push(("int4", None, text));
    }
    for text in ["0.125", ".5", "1.", "+1", "01.5", "1e2", "1,5"] {
        cases.push(("numeric", Some(2), text));
    }
    cases.push(("numeric", Some(0), "1.0"));
    for text in [
        "2026-02-30",
        "2026-13-01",
        "0000-01-01",
        "2026-2-01",
        "20261118",
        "12026-01-01",
        "2026-11-18 00:00:00",
        &fullwidth_date,
        // ':' is the byte after '9', so without the digit check it would
        // count as 10 and make these real dates.
        "2026-0:-18",
        "202:-11-18",
        "2026-11-1:",
    ] {
        cases.push(("date", None, text));
    }
    for text in [
        "2026-11-18T15:30:00",
        "2026-11-18 15:30",
        "2026-11-18 24:00:00",
        "2026-11-18 15:60:00",
        "2026-11-18 15:30:60",
        "2026-11-18 15:30:00.",
        "2026-11-18 15:30:00.1234567",
        "2026-11-18 15:30:00+00",
        "2026-02-29 00:00:00",
        "2026-11-18 1::30:00",
        "2026-11-18 15:3::00",
        "2026-11-18 15:30:3:",
    ] {
        cases.push(("timestamp", None, text));
    }
    for text in [
        "2026-11-18 15:30:00",
        "2026-11-18 15:30:00+01",
        "2026-11-18 15:30:00+00:00",
        "2026-11-18 15:30:00Z",
        "2026-11-18 15:30:00.5 +00",
    ] {
        cases.push(("timestamptz", None, text));
    }
    let fullwidth_uuid = format!("a0eebc99-9c0b-4ef8-bb6d-6bb9bd38{FULLWIDTH_ONE}a11");
    for text in [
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
        &fullwidth_uuid,
        // '/' and ':' are the bytes around the digits, '`' and 'g' those
        // around a to f: a range check that is off by one accepts them.
        "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a1/",
        "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a1:",
        "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a1`",
        // A hyphen where a digit belongs, and a digit where a hyphen does,
        // with the length right.
        "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a-1",
        "a0eebc9909c0b-4ef8-bb6d-6bb9bd380a11",
    ] {
        cases.push(("uuid", None, text));
    }
    for (type_name, scale, text) in cases {
        let error = parse_error(type_name, scale, text);
        assert_eq!(error.code(), ErrorCode::InvalidValue, "{text:?}");
        assert!(error.message().contains("expected"), "{error}");
    }
}

#[test]
fn invalid_values_explain_why() {
    let cases: [(&str, Option<i64>, &str, &str); 8] = [
        ("date", None, "infinity", "special values"),
        ("timestamptz", None, "-infinity", "special values"),
        ("numeric", Some(2), "NaN", "special values"),
        ("date", None, "0044-03-15 BC", "before year 1"),
        ("timestamp", None, "0001-12-31 23:00:00 BC", "before year 1"),
        ("int4", None, "-0", "without a minus sign"),
        ("numeric", Some(2), "-0.00", "without a minus sign"),
        ("numeric", Some(2), "-0", "without a minus sign"),
    ];
    for (type_name, scale, text, reason) in cases {
        let error = parse_error(type_name, scale, text);
        assert_eq!(error.code(), ErrorCode::InvalidValue);
        assert!(error.message().contains(reason), "{error}");
    }
}

#[test]
fn values_beyond_the_type_are_out_of_range() {
    let ones = "1".repeat(5000);
    let nines = format!("-{}", "9".repeat(30));
    let long_nines = "9".repeat(5000);
    let cases: [(&str, Option<i64>, &str); 12] = [
        ("int2", None, "32768"),
        ("int2", None, "-32769"),
        ("int4", None, "2147483648"),
        ("int8", None, "9223372036854775808"),
        ("int8", None, "-9223372036854775809"),
        ("int8", None, "10000000000000000000"),
        ("int8", None, &ones),
        ("int2", None, &nines),
        ("numeric", Some(2), "92233720368547758.08"),
        ("numeric", Some(2), "-92233720368547758.09"),
        ("numeric", Some(0), &long_nines),
        ("numeric", Some(1000), "1"),
    ];
    for (type_name, scale, text) in cases {
        let error = parse_error(type_name, scale, text);
        assert_eq!(
            error.code(),
            ErrorCode::ValueOutOfRange,
            "{type_name} {text}"
        );
    }
}

#[test]
fn messages_shorten_long_values() {
    let error = parse_error("int8", None, &"1".repeat(5000));
    let start = format!("'{}'... is outside the int8 range", "1".repeat(40));
    assert!(error.message().starts_with(&start), "{error}");
}

#[test]
fn codec_for_rejects_unsupported_types() {
    let cases: [(&str, Option<i64>, &str); 5] = [
        ("jsonb", None, "type 'jsonb' is not supported"),
        ("numeric", Some(-1), "outside 0 to 1000"),
        ("numeric", Some(1001), "outside 0 to 1000"),
        ("int4", Some(0), "only for numeric"),
        ("date", Some(2), "only for numeric"),
    ];
    for (type_name, scale, message) in cases {
        let error = codec_for(type_name, scale).expect_err("the type is refused");
        assert_eq!(error.code(), ErrorCode::UnsupportedType);
        assert!(error.message().contains(message), "{error}");
    }
}

// The cases of the Python tests of the text codec.
#[test]
fn a_text_ordinal_is_its_position_in_byte_order() {
    // U+FF5A is below U+1F600, though not in UTF-16; "b" is below "bc".
    let ordered = ["", "B", "b", "bc", "\u{e9}", "\u{ff5a}", "\u{1f600}"];
    let values = ordered.iter().rev().copied().chain(["b"]);
    let codec = codec("text", None).for_values(values).unwrap();
    assert_eq!((codec.min_ordinal(), codec.max_ordinal()), (0, 6));
    for (ordinal, text) in (0..).zip(ordered) {
        assert_eq!(codec.parse(text).unwrap(), ordinal);
        assert_eq!(codec.text(ordinal).unwrap(), text);
    }
}

#[test]
fn a_text_codec_without_values_has_no_ordinals() {
    let codec = codec("text", None);
    assert_eq!((codec.min_ordinal(), codec.max_ordinal()), (0, -1));
    assert_eq!(codec.canonical("a").unwrap(), "a");
    assert_eq!(codec.special_values(), [""; 0]);
}

#[test]
fn a_codec_of_another_type_does_not_read_the_values() {
    let codec = codec("int4", None);
    assert_eq!(codec.for_values(["x"]).unwrap(), codec);
    assert_eq!(codec.canonical("-5").unwrap(), "-5");
}

#[test]
fn a_text_outside_the_input_is_out_of_range() {
    let codec = codec("text", None).for_values(["a", "b"]).unwrap();
    for (error, what) in [
        (codec.parse("aa").unwrap_err(), "'aa'"),
        (codec.text(2).unwrap_err(), "ordinal 2"),
        (codec.text(-1).unwrap_err(), "ordinal -1"),
    ] {
        assert_eq!(error.code(), ErrorCode::ValueOutOfRange);
        assert_eq!(
            error.message(),
            format!("{what} is not among the 2 distinct texts of the input")
        );
    }
}

#[test]
fn text_with_a_nul_is_invalid() {
    let codec = codec("text", None);
    for error in [
        codec.parse("a\0 bc").unwrap_err(),
        codec.canonical("a\0 bc").unwrap_err(),
        codec.for_values(["a", "a\0 bc"]).unwrap_err(),
    ] {
        assert_eq!(error.code(), ErrorCode::InvalidValue);
        assert_eq!(
            error.message(),
            r"'a\x00 bc' is not a valid text value: expected text without U+0000 or an unpaired surrogate"
        );
    }
}

#[test]
fn text_literals_double_quotes_and_backslashes() {
    for (text, literal) in [
        ("", "''"),
        ("ORD-000123", "'ORD-000123'"),
        ("it's", "'it''s'"),
        (r"a\b", r"E'a\\b'"),
        (r"\", r"E'\\'"),
        (r"\'; --", r"E'\\''; --'"),
        ("new\nline", "'new\nline'"),
    ] {
        let codec = codec("text", None).for_values([text]).unwrap();
        assert_eq!(codec.literal(0).unwrap(), literal);
    }
}

#[test]
fn a_bpchar_value_is_its_text_without_trailing_spaces() {
    // Spec section 2, the bpchar example: a sorts before a followed by a tab,
    // though as text "a " sorts after it.
    let codec = codec("bpchar", None)
        .for_values(["b ", "a\t", "a ", "  "])
        .unwrap();
    assert_eq!(codec.type_name(), "bpchar");
    assert_eq!((codec.min_ordinal(), codec.max_ordinal()), (0, 3));
    for (ordinal, text) in (0..).zip(["", "a", "a\t", "b"]) {
        assert_eq!(codec.text(ordinal).unwrap(), text);
    }
    for (text, ordinal) in [
        ("", 0),
        ("   ", 0),
        ("a", 1),
        ("a  ", 1),
        ("a\t", 2),
        ("a\t ", 2),
        ("b", 3),
    ] {
        assert_eq!(codec.parse(text).unwrap(), ordinal, "{text:?}");
    }
    assert_eq!(codec.literal(1).unwrap(), "'a'");
    // Only U+0020 counts: a tab or a no-break space at the end stays.
    assert_eq!(codec.canonical("x \t  ").unwrap(), "x \t");
    assert_eq!(codec.canonical("x\u{a0} ").unwrap(), "x\u{a0}");
    assert_eq!(codec.special_values(), [""; 0]);
}

#[test]
fn a_bpchar_outside_the_input_is_out_of_range() {
    let codec = codec("bpchar", None).for_values(["a"]).unwrap();
    let error = codec.parse("b  ").unwrap_err();
    assert_eq!(error.code(), ErrorCode::ValueOutOfRange);
    assert_eq!(
        error.message(),
        "'b  ' is not among the 1 distinct texts of the input"
    );
}

#[test]
fn bpchar_with_a_nul_is_invalid() {
    let codec = codec("bpchar", None);
    for error in [
        codec.parse("a\0 ").unwrap_err(),
        codec.canonical("a\0 ").unwrap_err(),
        codec.for_values(["a\0 "]).unwrap_err(),
    ] {
        assert_eq!(error.code(), ErrorCode::InvalidValue);
        assert_eq!(
            error.message(),
            r"'a\x00 ' is not a valid bpchar value: expected text without U+0000 or an unpaired surrogate"
        );
    }
}

#[test]
fn numeric_scale_limits_are_supported() {
    assert_eq!(codec("numeric", Some(0)).text(5).unwrap(), "5");
    let smallest = format!("-0.{}1", "0".repeat(999));
    assert_eq!(codec("numeric", Some(1000)).text(-1).unwrap(), smallest);
}

fn unscaled<'a>(values: impl IntoIterator<Item = &'a str>) -> Codec {
    codec("numeric", None).for_values(values).unwrap()
}

#[test]
fn numeric_without_a_scale_uses_the_input_scale() {
    // Spec section 2, the first numeric example without a scale.
    let codec = unscaled(["12.50", "0.125", "7"]);
    assert_eq!(
        (codec.min_ordinal(), codec.max_ordinal()),
        (i128::MIN, i128::MAX)
    );
    let ordinals = ["12.50", "0.125", "7"].map(|text| codec.parse(text).unwrap());
    assert_eq!(ordinals, [12500, 125, 7000]);
    let texts = [9750, 7000, -5, 0].map(|ordinal| codec.text(ordinal).unwrap());
    assert_eq!(texts, ["9.75", "7", "-0.005", "0"]);
    assert_eq!(codec.literal(12500).unwrap(), "12.5");
    assert_eq!(codec.scale(), None);
    assert_eq!(codec.special_values(), ["NaN", "Infinity", "-Infinity"]);
}

#[test]
fn numeric_without_a_scale_leaves_out_zeros_at_the_end() {
    let codec = unscaled(["12.50", "7.000", "-0.10"]);
    let ordinals = ["12.50", "12.5", "7", "-0.1"].map(|text| codec.parse(text).unwrap());
    assert_eq!(ordinals, [125, 125, 70, -1]);
    let texts = ["1.500", "7.0", "0.000", "-2"].map(|text| codec.canonical(text).unwrap());
    assert_eq!(texts, ["1.5", "7", "0", "-2"]);
}

#[test]
fn numeric_without_values_has_input_scale_zero() {
    let codec = codec("numeric", None);
    assert_eq!(codec.parse("-42").unwrap(), -42);
    assert_eq!(codec.text(i128::MAX).unwrap(), i128::MAX.to_string());
}

#[test]
fn numeric_ordinals_fit_up_to_the_128_bit_limits() {
    let low = "-17014118346046923173168730371588410572.8";
    let high = "17014118346046923173168730371588410572.7";
    let codec = unscaled([low, high, "0"]);
    assert_eq!(codec.parse(low).unwrap(), i128::MIN);
    assert_eq!(codec.parse(high).unwrap(), i128::MAX);
    assert_eq!(codec.text(i128::MIN).unwrap(), low);
    assert_eq!(codec.text(i128::MAX).unwrap(), high);
    // Zero fits however large the input scale is.
    let tiny = format!("0.{}1", "0".repeat(60));
    let codec = unscaled(["0", tiny.as_str()]);
    assert_eq!(codec.parse("0").unwrap(), 0);
    assert_eq!(codec.parse(&tiny).unwrap(), 1);
    assert_eq!(codec.text(-1).unwrap(), format!("-{tiny}"));
}

#[test]
fn numeric_ordinals_that_do_not_fit_are_positions() {
    let forty = format!("1{}", "0".repeat(39));
    let thirty_one = format!("1{}", "0".repeat(30));
    let small = format!("0.{}1", "0".repeat(9));
    let cases: [[&str; 2]; 6] = [
        // 2^127, and -2^127 - 1, are one beyond the limits.
        ["0", "170141183460469231731687303715884105728"],
        ["-170141183460469231731687303715884105729", "0"],
        ["0", "17014118346046923173168730371588410572.8"],
        // 40 digits, or 39 above 2^127, with an input scale of 0.
        ["0", forty.as_str()],
        ["0", "999999999999999999999999999999999999999"],
        // Few digits each, but too many with the input scale of the other value.
        [small.as_str(), thirty_one.as_str()],
    ];
    for [low, high] in cases {
        let codec = unscaled([high, low, high]);
        assert_eq!((codec.min_ordinal(), codec.max_ordinal()), (0, 1), "{low}");
        assert_eq!(
            (codec.parse(low).unwrap(), codec.parse(high).unwrap()),
            (0, 1)
        );
        assert_eq!(codec.text(0).unwrap(), low);
        assert_eq!(codec.text(1).unwrap(), high);
    }
}

#[test]
fn numeric_positions_follow_the_numeric_order() {
    // Spec section 2, the second numeric example without a scale.
    let big = format!("1{}", "0".repeat(38));
    let codec = unscaled([
        big.as_str(),
        "1.0",
        "0.5",
        "-3",
        "-0.25",
        "1",
        "-10",
        "10.5",
    ]);
    assert_eq!(codec.max_ordinal(), 6);
    let texts: Vec<String> = (0..7)
        .map(|position| codec.text(position).unwrap())
        .collect();
    assert_eq!(
        texts,
        ["-10", "-3", "-0.25", "0.5", "1", "10.5", big.as_str()]
    );
    assert_eq!(codec.parse("1.00").unwrap(), 4);
    assert_eq!(codec.literal(6).unwrap(), big);
    // A positive value sought past a negative one, and the other way round.
    let codec = unscaled([big.as_str(), "-1", "-2", "-3", "-4", "0.5"]);
    assert_eq!(
        (codec.parse("0.5").unwrap(), codec.parse("-4").unwrap()),
        (4, 0)
    );
}

#[test]
fn a_numeric_outside_the_input_is_out_of_range() {
    let big = format!("1{}", "0".repeat(38));
    let codec = unscaled([big.as_str(), "0.5"]);
    for (error, what) in [
        (codec.parse("0.25").unwrap_err(), "'0.25'"),
        (codec.text(2).unwrap_err(), "ordinal 2"),
    ] {
        assert_eq!(error.code(), ErrorCode::ValueOutOfRange);
        assert_eq!(
            error.message(),
            format!("{what} is not among the 2 distinct values of the input")
        );
    }
    // With the input scale, a value with more digits after the point has no ordinal.
    let error = unscaled(["0.5"]).parse("0.25").unwrap_err();
    assert_eq!(error.code(), ErrorCode::ValueOutOfRange);
    assert!(
        error
            .message()
            .starts_with("'0.25' is outside the numeric range, -1701411834")
    );
}

#[test]
fn numeric_without_a_scale_reads_only_its_form() {
    let long_whole = "1".repeat(131_073);
    let long_fraction = format!("0.{}", "1".repeat(16_384));
    let form = "expected a number such as 12.5 or -7";
    let cases = [
        ("-0", "zero is written without a minus sign"),
        ("-0.000", "zero is written without a minus sign"),
        ("1e+05", form),
        ("01.5", form),
        ("1.", form),
        (".5", form),
        ("+1", form),
        ("1.5.5", form),
        (FULLWIDTH_ONE, form),
        (
            "NaN",
            "special values such as infinity and NaN have no ordinal",
        ),
        (long_whole.as_str(), form),
        (long_fraction.as_str(), form),
    ];
    let codec = codec("numeric", None);
    for (text, reason) in cases {
        for error in [
            codec.parse(text).unwrap_err(),
            codec.canonical(text).unwrap_err(),
            codec.for_values(["1", text]).unwrap_err(),
            unscaled([format!("1{}", "0".repeat(40)).as_str(), "1"])
                .parse(text)
                .unwrap_err(),
        ] {
            assert_eq!(error.code(), ErrorCode::InvalidValue, "{text}");
            assert!(error.message().contains(reason), "{text}");
        }
    }
}

#[test]
fn numeric_without_a_scale_reads_postgresql_limits() {
    let longest = format!("-{}.{}", "9".repeat(131_072), "9".repeat(16_383));
    let codec = unscaled([longest.as_str(), "0"]);
    assert_eq!(codec.text(0).unwrap(), longest);
    let zeros = format!("0.{}", "0".repeat(16_383));
    assert_eq!(codec.canonical(&zeros).unwrap(), "0");
}

// What the Python tests get from the codec's attributes.
#[test]
fn each_codec_names_its_type_and_scale() {
    for type_name in TYPE_NAMES {
        let scale = (type_name == "numeric").then_some(3);
        let codec = codec(type_name, scale);
        assert_eq!(codec.type_name(), type_name);
        assert_eq!(
            codec.scale(),
            scale.map(|scale| u32::try_from(scale).unwrap())
        );
    }
}

// Messages quote values as Python's repr does for ordinary text.
#[test]
fn messages_quote_values_like_python() {
    let cases = [
        (
            "12x",
            "'12x' is not a valid int4 value: expected an integer such as 42 or -5",
        ),
        ("it's", r#""it's" is not a valid int4 value"#),
        (r#"it's "x""#, r#"'it\'s "x"' is not a valid int4 value"#),
        (r#"say "x""#, r#"'say "x"' is not a valid int4 value"#),
        ("a\\b", r"'a\\b' is not a valid int4 value"),
        ("1\n\r\t", r"'1\n\r\t' is not a valid int4 value"),
        ("\u{1b}", r"'\x1b' is not a valid int4 value"),
        ("é", "'é' is not a valid int4 value"),
    ];
    for (text, start) in cases {
        let error = parse_error("int4", None, text);
        assert!(error.message().starts_with(start), "{error}");
    }
    let error = codec_for("jsonb", None).unwrap_err();
    assert_eq!(
        error.to_string(),
        "type 'jsonb' is not supported; expected one of int2, int4, int8, date, timestamp, timestamptz, uuid, float4, float8, text, bpchar, numeric"
    );
    let error = codec("uuid", None).parse("x").unwrap_err();
    assert_eq!(
        error.to_string(),
        "'x' is not a valid uuid value: expected 32 lowercase hexadecimal digits in groups of 8, 4, 4, 4 and 12, such as a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"
    );
    let error = codec("int2", None).parse("40000").unwrap_err();
    assert_eq!(
        error.to_string(),
        "'40000' is outside the int2 range, -32768 to 32767"
    );
    let error = codec("int2", None).text(40000).unwrap_err();
    assert_eq!(
        error.to_string(),
        "ordinal 40000 is outside the int2 range, -32768 to 32767"
    );
}

// Each part of each text form: what one wrong character does.
#[test]
fn every_part_of_the_forms_is_checked() {
    let cases: [(&str, Option<i64>, &str); 14] = [
        ("numeric", Some(2), "1.2.3"),
        ("numeric", Some(2), "-"),
        ("numeric", Some(2), "-.5"),
        ("date", None, "2026/11/18"),
        ("date", None, "2026-1a-18"),
        ("date", None, "2026-00-18"),
        ("date", None, "2026-11-00"),
        ("date", None, "2026-11-31"),
        ("timestamp", None, "2026-11-18 15:30:00.12a"),
        ("timestamp", None, "2026-11-18 1a:30:00"),
        ("timestamp", None, "2026-11-18 15-30-00"),
        ("timestamp", None, "2026-11-31 15:30:00"),
        ("timestamp", None, "2026-11-18 15:30:00 "),
        ("timestamptz", None, "+00"),
    ];
    for (type_name, scale, text) in cases {
        let error = parse_error(type_name, scale, text);
        assert_eq!(error.code(), ErrorCode::InvalidValue, "{text:?}");
    }
}

// The leap years of the proleptic Gregorian calendar, which a calendar date
// must respect.
#[test]
fn leap_days() {
    let date = codec("date", None);
    for year in ["2024", "2000", "1600", "0004"] {
        assert!(date.parse(&format!("{year}-02-29")).is_ok(), "{year}");
    }
    for year in ["2026", "1900", "2100", "0001"] {
        assert!(date.parse(&format!("{year}-02-29")).is_err(), "{year}");
    }
    // February 29 of a year divisible by 400 is the last day of a 400-year
    // era of days_from_civil, where civil_from_days needs every term.
    let timestamp = codec("timestamp", None);
    for year in ["2000", "1600", "0400"] {
        let day = format!("{year}-02-29");
        assert_eq!(date.text(date.parse(&day).unwrap()).unwrap(), day);
        let time = format!("{day} 23:59:59");
        assert_eq!(
            timestamp.text(timestamp.parse(&time).unwrap()).unwrap(),
            time
        );
    }
    // Every day of a leap year round-trips, and the days are consecutive.
    let first = date.parse("2024-01-01").unwrap();
    let last = date.parse("2024-12-31").unwrap();
    assert_eq!(last - first, 365);
    for ordinal in first..=last {
        assert_eq!(date.parse(&date.text(ordinal).unwrap()).unwrap(), ordinal);
    }
}

// The float limits: the largest finite value's magnitude, with either sign.
#[test]
fn float_limits() {
    let cases = [
        (
            "float4",
            2_139_095_039,
            "3.4028235e+38",
            ["1e+39", "-3.4028236e+38", "3.4028235677973367e+38"],
        ),
        (
            "float8",
            9_218_868_437_227_405_311,
            "1.7976931348623157e+308",
            ["1e+309", "-1.7976931348623159e+308", "1e+999"],
        ),
    ];
    for (type_name, high, high_text, beyond) in cases {
        let codec = codec(type_name, None);
        assert_eq!((codec.min_ordinal(), codec.max_ordinal()), (-high, high));
        assert_eq!(codec.text(high).unwrap(), high_text);
        assert_eq!(codec.text(-high).unwrap(), format!("-{high_text}"));
        assert_eq!(codec.parse(high_text).unwrap(), high);
        for outside in [-high - 1, high + 1] {
            let error = codec.text(outside).unwrap_err();
            assert_eq!(error.code(), ErrorCode::ValueOutOfRange);
        }
        for text in beyond {
            let error = parse_error(type_name, None, text);
            assert_eq!(error.code(), ErrorCode::ValueOutOfRange, "{text}");
        }
        assert_eq!(codec.special_values(), &["NaN", "Infinity", "-Infinity"]);
    }
}

// A float's ordinal is its magnitude, the bits of its absolute value, with
// the value's sign; the text is the shortest that reads back, laid out as
// PostgreSQL prints it.
#[test]
fn float_parse_and_text() {
    let cases: [(&str, &str, i128, Option<&str>); 28] = [
        ("float8", "1", 0x3ff0_0000_0000_0000, None),
        ("float8", "-1", -0x3ff0_0000_0000_0000, None),
        ("float4", "0.1", 1_036_831_949, None),
        ("float4", "1e-45", 1, None),
        ("float8", "5e-324", 1, None),
        ("float8", "-5e-324", -1, None),
        // -0 and 0 are equal in PostgreSQL, so both are ordinal 0, written 0.
        ("float8", "-0", 0, Some("0")),
        ("float4", "-0", 0, Some("0")),
        ("float4", "0", 0, None),
        // Ties go to the even last digit: 33539.0625 is 33539.062, not .063.
        ("float4", "33539.062", 1_191_379_728, None),
        ("float4", "2.0971522e+06", 1_241_513_985, None),
        // The layouts: an exponent below 10^-4 and from 10^6 (float4) or 10^15.
        ("float4", "0.0001", 953_267_991, None),
        ("float4", "1e-05", 925_353_388, None),
        ("float4", "100000", 1_203_982_336, None),
        ("float4", "1e+06", 1_232_348_160, None),
        ("float4", "1.6777218e+07", 1_266_679_809, None),
        ("float8", "100000000000000", 4_816_244_402_031_689_728, None),
        ("float8", "1e+15", 4_831_355_200_913_801_216, None),
        ("float8", "123.456", 4_638_387_860_618_067_575, None),
        ("float8", "-0.0012", -4_563_176_846_121_054_817, None),
        ("float8", "1.5e-07", 4_504_762_867_522_569_078, None),
        (
            "float8",
            "2.2250738585072014e-308",
            0x0010_0000_0000_0000,
            None,
        ),
        // Powers of two, whose neighbour below is half as far as the one
        // above: rounding to 16 or 8 digits gives ...044 and ...774, which
        // read back as other floats, so the farther ...045 and ...775 win.
        (
            "float8",
            "7.120236347223045e-307",
            27_021_597_764_222_976,
            None,
        ),
        ("float4", "1.2621775e-29", 260_046_848, None),
        // A text exactly halfway to a neighbour reads back but never fits:
        // 7.24436e+08, 5.495409e+07, 6.91e+21 and 3.3e+22 are halfway.
        ("float4", "7.2443597e+08", 1_311_553_552, None),
        ("float4", "-5.4954088e+07", -1_280_418_330, None),
        (
            "float8",
            "6.910000000000001e+21",
            4_933_527_881_869_689_812,
            None,
        ),
        (
            "float8",
            "3.2999999999999998e+22",
            4_943_813_004_708_415_178,
            None,
        ),
    ];
    for (type_name, text, ordinal, canonical) in cases {
        let codec = codec(type_name, None);
        assert_eq!(codec.parse(text).unwrap(), ordinal, "{text}");
        assert_eq!(codec.text(ordinal).unwrap(), canonical.unwrap_or(text));
    }
    assert_eq!(
        codec("float4", None).literal(1_036_831_949).unwrap(),
        "'0.1'::float4"
    );
    assert_eq!(
        codec("float8", None)
            .literal(-4_504_762_867_522_569_078)
            .unwrap(),
        "'-1.5e-07'::float8"
    );
}

#[test]
fn float_text_outside_the_form_is_invalid_value() {
    let fullwidth_one = FULLWIDTH_ONE.to_owned();
    let ones = "1".repeat(40);
    let mut cases: Vec<(&str, &str)> = Vec::new();
    for text in [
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
        "1e+",
        "1e+2a",
        "1.e+20",
        "1000000000000000",
        "0.00001",
        "1.5e-7",
        " 1",
        "1 ",
        "inf",
        &fullwidth_one,
        &ones,
        "1e-400",
        "0.30000000000000001",
        "6.91e+21",
        "3.3e+22",
    ] {
        cases.push(("float8", text));
    }
    for text in [
        "1000000",
        "33539.063",
        "0.1000000015",
        "1.4e-45",
        "16777217.000000001",
        "7.24436e+08",
        "-5.495409e+07",
        // Just below the halfway point to 2^128: the largest float4, not
        // infinity, but not its shortest text.
        "3.4028235677973366e+38",
    ] {
        cases.push(("float4", text));
    }
    for (type_name, text) in cases {
        let error = parse_error(type_name, None, text);
        assert_eq!(
            error.code(),
            ErrorCode::InvalidValue,
            "{type_name} {text:?}"
        );
        assert!(error.message().contains("expected"), "{error}");
    }
    let error = parse_error("float8", None, "NaN");
    assert!(error.message().contains("special values"), "{error}");
    assert_eq!(
        parse_error("float4", None, "1000000").to_string(),
        "'1000000' is not a valid float4 value: expected a number with the shortest digits \
         closer to the value than to any other float, as PostgreSQL prints it, such as 0.1, \
         -2.5 or 1e+20"
    );
}
