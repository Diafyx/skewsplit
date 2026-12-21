//! Invariants of every plan (spec sections 4 to 8) on random valid inputs, as
//! `python/tests/property/test_planner_invariants.py` checks them with
//! Hypothesis, of reading array text (spec section 12), as
//! `python/tests/property/test_pgarray_properties.py` does, and of hash
//! predicates (section 16), as `python/tests/property/test_hash_properties.py`
//! does, of converting a sample (section 14), as
//! `python/tests/property/test_sample_properties.py` does, and of converting
//! `pg_stats` (section 13), as `python/tests/property/test_pgstats_properties.py`
//! does.
//!
//! `PROPTEST_PROFILE` sets the number of cases of each test, as
//! `HYPOTHESIS_PROFILE` sets the examples for Python: `dev` (the default) 100,
//! `ci` 1000, `nightly` 20000 and `fuzz` 100000. A failing case is shrunk and
//! printed, and proptest saves its seed in `tests/properties.proptest-regressions`.
//! Commit that file: proptest replays the seeds in it first, on every run.
//!
//! The Python test that runs the predicates' SQL in `SQLite` has no
//! counterpart here, since the standard library has no SQL engine. The SQL
//! text is the same in both implementations, as the golden fixtures check.

use std::collections::{BTreeMap, BTreeSet};

use proptest::collection::vec;
use proptest::prelude::*;
use proptest::sample::{Index, select};
use proptest::test_runner::FileFailurePersistence;
use skewsplit::codecs::{Codec, codec_for};
use skewsplit::error::ErrorCode;
use skewsplit::hashing::hash_plan;
use skewsplit::json::{Object, Value};
use skewsplit::pgarray::{parse_array, parse_values};
use skewsplit::pgstats::from_pg_stats;
use skewsplit::plan::{Kind, Op, Plan, Predicate, WarningCode};
use skewsplit::planner::plan;
use skewsplit::sample::from_sample;

const TYPES: [&str; 12] = [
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
];
/// The text values of the inputs, and the texts between them that an input
/// may leave out: the empty text, shared prefixes, quotes, backslashes, and
/// characters of one to four UTF-8 bytes.
const TEXTS: [&str; 20] = [
    "",
    " ",
    "'",
    "''",
    "A",
    "B",
    "E'",
    "\\",
    "\\'",
    "a",
    "a'",
    "a\\",
    "aa",
    "b",
    "ORD-000123",
    "ORD-000124",
    "\u{e9}",
    "\u{20ac}",
    "\u{ff5a}",
    "\u{1f600}",
];
/// Names that need quoting, including a double quote and an SQL keyword.
const COLUMNS: [&str; 5] = ["c", "customer_id", "a\"b", "Order Id", "select"];
/// The widths of the window of the type that the values are drawn from. The
/// last reaches every ordinal of `uuid`, whose differences need 128 bits.
const WIDTHS: [u128; 5] = [10, 1000, 1_000_000_000, 1 << 70, u128::MAX];
/// The most values an input has: 12 drawn, and the two limits of the type.
const POOL: usize = 14;

fn config() -> ProptestConfig {
    let profile = std::env::var("PROPTEST_PROFILE").unwrap_or_default();
    let cases = match profile.as_str() {
        "" | "dev" => 100,
        "ci" => 1000,
        "nightly" => 20_000,
        "fuzz" => 100_000,
        other => panic!("PROPTEST_PROFILE is dev, ci, nightly or fuzz, not {other:?}"),
    };
    ProptestConfig {
        cases,
        // tests/properties.proptest-regressions, next to this file.
        failure_persistence: Some(Box::new(FileFailurePersistence::WithSource(
            "proptest-regressions",
        ))),
        ..ProptestConfig::default()
    }
}

/// The random choices an input is built from. The values are drawn as offsets
/// and indexes, so that they fit whatever type is drawn.
#[derive(Clone, Debug)]
struct Draw {
    type_name: &'static str,
    scale: i64,
    width: u128,
    start: u128,
    /// Start at the lowest (`false`) or the highest (`true`) window of the type.
    edge: Option<bool>,
    offsets: Vec<u128>,
    /// Add the type's limits, where `x_hi` can be MAX + 1.
    limits: bool,
    bounds: Vec<Index>,
    no_histogram: bool,
    /// For each value in the pool that is not a bound, its rows if it is a
    /// common value.
    mcv: Vec<Option<i128>>,
    column: &'static str,
    partitions: i128,
    null_rows: i128,
    histogram_rows: i128,
}

fn draws() -> impl Strategy<Value = Draw> {
    // Some values far heavier than the rest, so that many become dominant, and
    // a few row counts so small that dominant values often tie.
    let rows = prop_oneof![
        1..=3_i128,
        1..=100_i128,
        1..=1_000_000_000_000_i128,
        10_000_000_000_000..=1_000_000_000_000_000_i128,
    ];
    (
        (
            select(TYPES.to_vec()),
            0..=3_i64,
            select(WIDTHS.to_vec()),
            any::<u128>(),
            proptest::option::of(any::<bool>()),
        ),
        (
            vec(any::<u128>(), 0..=12),
            any::<bool>(),
            vec(any::<Index>(), 2..=10),
            any::<bool>(),
            vec(proptest::option::of(rows), POOL),
        ),
        (
            select(COLUMNS.to_vec()),
            prop_oneof![1..=12_i128, 1..=200_i128],
            prop_oneof![Just(0_i128), 0..=1_000_000_i128],
            prop_oneof![0..=100_i128, 0..=1_000_000_000_000_i128],
        ),
    )
        .prop_map(
            |(
                (type_name, scale, width, start, edge),
                (offsets, limits, bounds, no_histogram, mcv),
                (column, partitions, null_rows, histogram_rows),
            )| Draw {
                type_name,
                scale,
                width,
                start,
                edge,
                offsets,
                limits,
                bounds,
                no_histogram,
                mcv,
                column,
                partitions,
                null_rows,
                histogram_rows,
            },
        )
}

/// A valid input, built from a draw: values in a window of the type, which
/// may reach its limits.
struct Case {
    codec: Codec,
    /// The ordinals of the input's common values and histogram bounds.
    ordinals: Vec<i128>,
    mcv: Vec<Value>,
    input: Value,
}

fn object<const N: usize>(entries: [(&str, Value); N]) -> Value {
    let mut object = Object::new();
    for (key, value) in entries {
        object.insert(key, value);
    }
    Value::Object(object)
}

impl Case {
    fn new(draw: &Draw) -> Self {
        let scale = (draw.type_name == "numeric").then_some(draw.scale);
        // For text and bpchar, a codec that knows every text of TEXTS, not
        // only the input's.
        let codec = codec_for(draw.type_name, scale)
            .and_then(|codec| codec.for_values(TEXTS))
            .unwrap();
        let (min, max) = (codec.min_ordinal(), codec.max_ordinal());
        // Spans of ordinals are u128: for uuid they reach 2^128 - 1, which
        // no i128 holds. The window is at least 10 wide, so `starts` fits.
        let width = draw.width.min(max.abs_diff(min));
        let starts = max.abs_diff(min) - width + 1;
        let start = match draw.edge {
            Some(false) => min,
            Some(true) => max.checked_sub_unsigned(width).unwrap(),
            None => min.checked_add_unsigned(draw.start % starts).unwrap(),
        };
        // A window of every uuid has 2^128 offsets, one more than a u128 holds.
        let offset = |offset: u128| width.checked_add(1).map_or(offset, |count| offset % count);
        let mut pool: BTreeSet<i128> = draw
            .offsets
            .iter()
            .map(|&drawn| start.checked_add_unsigned(offset(drawn)).unwrap())
            .collect();
        if draw.limits {
            pool.extend([min, max]);
        }
        let pool: Vec<i128> = pool.into_iter().collect();
        let mut bounds: Vec<i128> = if pool.is_empty() {
            Vec::new()
        } else {
            draw.bounds
                .iter()
                .map(|index| pool[index.index(pool.len())])
                .collect()
        };
        bounds.sort_unstable();
        if bounds.len() < 2 || draw.no_histogram {
            bounds.clear();
        }
        let text = |ordinal: i128| Value::from(codec.text(ordinal).unwrap());
        let values: Vec<(i128, i128)> = pool
            .iter()
            .zip(&draw.mcv)
            .filter(|(value, _)| !bounds.contains(value))
            .filter_map(|(&value, rows)| rows.map(|rows| (value, rows)))
            .collect();
        let mcv: Vec<Value> = values
            .iter()
            .map(|&(value, rows)| object([("value", text(value)), ("rows", Value::from(rows))]))
            .collect();
        let histogram = if bounds.is_empty() {
            Value::Null
        } else {
            object([
                (
                    "bounds",
                    Value::Array(bounds.iter().map(|&bound| text(bound)).collect()),
                ),
                ("rows", Value::from(draw.histogram_rows)),
            ])
        };
        let Value::Object(mut input) = object([
            ("column", Value::from(draw.column)),
            ("type", Value::from(draw.type_name)),
        ]) else {
            unreachable!("object makes an object");
        };
        if let Some(scale) = scale {
            input.insert("scale", Value::from(i128::from(scale)));
        }
        input.insert("partitions", Value::from(draw.partitions));
        input.insert("null_rows", Value::from(draw.null_rows));
        input.insert("mcv", Value::Array(mcv.clone()));
        input.insert("histogram", histogram);
        let ordinals = values
            .iter()
            .map(|&(value, _)| value)
            .chain(bounds)
            .collect();
        Case {
            codec,
            ordinals,
            mcv,
            input: Value::Object(input),
        }
    }

    /// The input with its common values in another order.
    fn with_mcv(&self, mcv: Vec<Value>) -> Value {
        let mut input = self.input.clone();
        let Value::Object(object) = &mut input else {
            unreachable!("an input is an object");
        };
        object.insert("mcv", Value::Array(mcv));
        input
    }

    fn plan(&self) -> Plan {
        plan(&self.input).unwrap()
    }
}

/// Whether a non-NULL value matches a predicate, read from its structure.
fn matches(codec: &Codec, predicate: &Predicate, ordinal: i128) -> bool {
    let parse = |text: &str| codec.parse(text).unwrap();
    match &predicate.kind {
        Kind::Null => false,
        Kind::Value(value) => ordinal == parse(value),
        Kind::Range { lower, upper } => {
            let above_lower = lower.as_ref().is_none_or(|bound| match bound.op {
                Op::AtLeast => ordinal >= parse(&bound.value),
                Op::Above => ordinal > parse(&bound.value),
                Op::Below => panic!("a lower bound is >= or >: {}", predicate.sql),
            });
            let below_upper = upper.as_ref().is_none_or(|bound| {
                assert_eq!(
                    bound.op,
                    Op::Below,
                    "an upper bound is <: {}",
                    predicate.sql
                );
                ordinal < parse(&bound.value)
            });
            above_lower && below_upper
        }
        Kind::Hash(_) => panic!("the range planner makes no hash predicates"),
    }
}

/// The type limits, every input value and boundary with its neighbours, and
/// more.
fn probes(case: &Case, result: &Plan, extra: &[i64]) -> Vec<i128> {
    let codec = &case.codec;
    let (min, max) = (codec.min_ordinal(), codec.max_ordinal());
    let mut ordinals = case.ordinals.clone();
    for predicate in &result.parts {
        if let Kind::Range { lower, upper } = &predicate.kind {
            for bound in [lower, upper].into_iter().flatten() {
                ordinals.push(codec.parse(&bound.value).unwrap());
            }
        }
    }
    let mut points: BTreeSet<i128> = [min, max]
        .into_iter()
        .chain(extra.iter().map(|&x| i128::from(x)))
        .collect();
    for ordinal in ordinals {
        // A uuid ordinal can be at a limit of i128, with no neighbour beyond.
        let neighbours = [
            ordinal.checked_sub(1),
            Some(ordinal),
            ordinal.checked_add(1),
        ];
        points.extend(neighbours.into_iter().flatten());
    }
    points
        .into_iter()
        .filter(|point| (min..=max).contains(point))
        .collect()
}

proptest! {
    #![proptest_config(config())]

    #[test]
    fn every_value_matches_exactly_one_predicate(draw in draws(), extra in vec(any::<i64>(), 0..=5)) {
        let case = Case::new(&draw);
        let result = case.plan();
        let nulls = result.parts.iter().filter(|part| part.kind == Kind::Null).count();
        prop_assert_eq!(nulls, 1);
        prop_assert_eq!(&result.parts[0].kind, &Kind::Null);
        for ordinal in probes(&case, &result, &extra) {
            let hits: Vec<&str> = result
                .parts
                .iter()
                .filter(|part| matches(&case.codec, part, ordinal))
                .map(|part| part.sql.as_str())
                .collect();
            prop_assert_eq!(hits.len(), 1, "{} matches {:?}", case.codec.text(ordinal).unwrap(), hits);
        }
    }

    #[test]
    fn the_plan_is_consistent(draw in draws()) {
        let result = Case::new(&draw).plan();
        let n = draw.partitions;
        let total = result.total_rows;
        let codes: Vec<WarningCode> = result.warnings.iter().map(|warning| warning.code).collect();
        let estimates: Vec<i128> = result.parts.iter().map(|part| part.estimated_rows).collect();
        // Partitions: never more than N, and fewer only with a warning that says so.
        let planned = result.planned_partitions();
        prop_assert!((1..=n).contains(&planned), "{} of {} partitions", planned, n);
        prop_assert_eq!(codes.contains(&WarningCode::FewerPartitions), planned < n);
        // Rows: the estimates add up, and every dominant value has its own predicate.
        prop_assert!(estimates.iter().all(|&rows| rows >= 0), "{:?}", estimates);
        prop_assert_eq!(estimates.iter().sum::<i128>(), total);
        let values: Vec<&str> = result
            .parts
            .iter()
            .filter_map(|part| match &part.kind {
                Kind::Value(value) => Some(value.as_str()),
                _ => None,
            })
            .collect();
        let dominant: Vec<&str> = result
            .warnings
            .iter()
            .filter(|warning| warning.code == WarningCode::DominantValue)
            .filter_map(|warning| warning.value.as_deref())
            .collect();
        prop_assert_eq!(&values, &dominant);
        prop_assert!(i128::try_from(values.len()).unwrap() <= (n - 1) / 2);
        // 4.3: in a segment with more than one range, every range holds a row.
        let mut segments: Vec<Vec<i128>> = vec![Vec::new()];
        for part in &result.parts[1..] {
            if matches!(part.kind, Kind::Value(_)) {
                segments.push(Vec::new());
            } else {
                segments.last_mut().unwrap().push(part.estimated_rows);
            }
        }
        prop_assert!(
            segments.iter().filter(|rows| rows.len() > 1).all(|rows| rows.iter().all(|&r| r >= 1)),
            "{:?}",
            segments
        );
        // The skew score follows from the largest predicate.
        if total > 0 {
            let largest = estimates.iter().max().unwrap();
            prop_assert_eq!(result.skew_milli, Some((2 * largest * n * 1000 + total) / (2 * total)));
        } else {
            prop_assert_eq!(result.skew_milli, None);
            prop_assert_eq!(codes.last(), Some(&WarningCode::NoRows));
        }
    }

    #[test]
    fn the_order_of_common_values_does_not_matter(draw in draws(), swaps in vec(any::<Index>(), POOL)) {
        let case = Case::new(&draw);
        let mut mcv = case.mcv.clone();
        // A Fisher-Yates shuffle.
        for i in (1..mcv.len()).rev() {
            mcv.swap(i, swaps[i].index(i + 1));
        }
        let shuffled = plan(&case.with_mcv(mcv)).unwrap();
        prop_assert_eq!(shuffled.to_value(), case.plan().to_value());
    }
}

/// A text that PostgreSQL can hold, often from a few characters, so that texts
/// share prefixes and hold quotes and backslashes.
fn pg_texts() -> impl Strategy<Value = String> {
    prop_oneof![
        vec(select(vec!['a', 'b', '\'', '\\', 'E']), 0..=5).prop_map(String::from_iter),
        any::<String>().prop_map(|text| text.replace('\0', "")),
    ]
}

/// Whether a text matches a predicate, comparing the bytes.
fn text_matches(predicate: &Predicate, text: &str) -> bool {
    let text = text.as_bytes();
    match &predicate.kind {
        Kind::Null | Kind::Hash(_) => false,
        Kind::Value(value) => text == value.as_bytes(),
        Kind::Range { lower, upper } => {
            lower.as_ref().is_none_or(|bound| match bound.op {
                Op::AtLeast => text >= bound.value.as_bytes(),
                _ => text > bound.value.as_bytes(),
            }) && upper
                .as_ref()
                .is_none_or(|bound| text < bound.value.as_bytes())
        }
    }
}

proptest! {
    #![proptest_config(config())]

    // Also the texts that the sample does not have (spec section 6).
    #[test]
    fn every_text_matches_exactly_one_predicate(
        counts in proptest::collection::btree_map(pg_texts(), 1..=1000_i128, 0..=12),
        others in vec(pg_texts(), 0..=8),
        partitions in 1..=12_i128,
    ) {
        let entries = counts.iter().map(|(value, rows)| sample_entry(value, *rows)).collect();
        let total = counts.values().sum();
        let result = plan(&from_sample(&sample_input("text", partitions, total, 0, entries)).unwrap()).unwrap();
        for part in &result.parts {
            if let Kind::Range { lower, upper } = &part.kind {
                for bound in [lower, upper].into_iter().flatten() {
                    prop_assert!(counts.contains_key(&bound.value), "{}", part.sql);
                }
            }
        }
        for text in counts.keys().chain(&others) {
            let hits = result.parts.iter().filter(|part| text_matches(part, text)).count();
            prop_assert_eq!(hits, 1, "{:?}", text);
        }
    }
}

/// `char(n)` texts with spaces, tabs (below the space), quotes and
/// backslashes, inside and at the end, so that padding meets the characters
/// below the space.
fn bpchar_texts() -> impl Strategy<Value = String> {
    vec(select(vec!['a', 'b', ' ', '\t', '\'', '\\']), 0..=5).prop_map(String::from_iter)
}

proptest! {
    #![proptest_config(config())]

    // As PostgreSQL compares char(n): without trailing spaces. Also the
    // values that the sample does not have (spec section 6).
    #[test]
    fn every_bpchar_matches_exactly_one_predicate(
        drawn in proptest::collection::btree_map(bpchar_texts(), 1..=1000_i128, 0..=12),
        others in vec(bpchar_texts(), 0..=8),
        partitions in 1..=12_i128,
    ) {
        // One padded text for each value: a sample holds each value once.
        let counts: BTreeMap<&str, (&str, i128)> = drawn
            .iter()
            .map(|(text, rows)| (text.trim_end_matches(' '), (text.as_str(), *rows)))
            .collect();
        let entries = counts.values().map(|(text, rows)| sample_entry(text, *rows)).collect();
        let total = counts.values().map(|(_, rows)| rows).sum();
        let result = plan(&from_sample(&sample_input("bpchar", partitions, total, 0, entries)).unwrap()).unwrap();
        for part in &result.parts {
            let values = match &part.kind {
                Kind::Range { lower, upper } => [lower, upper].into_iter().flatten().map(|b| b.value.as_str()).collect(),
                Kind::Value(value) => vec![value.as_str()],
                _ => Vec::new(),
            };
            for value in values {
                // Every boundary is a value of the input, without trailing spaces.
                prop_assert!(counts.contains_key(value), "{}", part.sql);
            }
        }
        for text in drawn.keys().chain(&others) {
            let value = text.trim_end_matches(' ');
            let hits = result.parts.iter().filter(|part| text_matches(part, value)).count();
            prop_assert_eq!(hits, 1, "{:?}", text);
        }
    }
}

/// A `numeric` text, maybe with zeros at the end of its fraction, never a
/// negative zero; short and long, so that some inputs fit in 128-bit ordinals
/// and some need positions.
fn numerals() -> impl Strategy<Value = String> {
    let wholes = prop_oneof![
        (0..=1000_u32).prop_map(|n| n.to_string()),
        "[1-9][0-9]{0,45}"
    ];
    let fractions = prop_oneof!["[0-9]{0,3}", "[0-9]{0,40}"];
    (any::<bool>(), wholes, fractions).prop_map(|(negative, whole, fraction)| {
        let text = if fraction.is_empty() {
            whole
        } else {
            format!("{whole}.{fraction}")
        };
        let zero = text.bytes().all(|byte| matches!(byte, b'0' | b'.'));
        if negative && !zero {
            format!("-{text}")
        } else {
            text
        }
    })
}

/// The order of two numeric texts, from their digits padded to the same
/// widths, so it shares no code with the crate's order.
fn decimal_order(a: &str, b: &str) -> std::cmp::Ordering {
    let split = |text: &str| {
        let (negative, unsigned) = text
            .strip_prefix('-')
            .map_or((false, text), |rest| (true, rest));
        let (whole, fraction) = unsigned.split_once('.').unwrap_or((unsigned, ""));
        (negative, whole.to_owned(), fraction.to_owned())
    };
    let ((a_negative, a_whole, a_fraction), (b_negative, b_whole, b_fraction)) =
        (split(a), split(b));
    let (whole, fraction) = (
        a_whole.len().max(b_whole.len()),
        a_fraction.len().max(b_fraction.len()),
    );
    let digits = |w: &str, f: &str| format!("{w:0>whole$}{f:0<fraction$}");
    let (a_digits, b_digits) = (digits(&a_whole, &a_fraction), digits(&b_whole, &b_fraction));
    let a_zero = a_digits.bytes().all(|byte| byte == b'0');
    let b_zero = b_digits.bytes().all(|byte| byte == b'0');
    let a_sign = if a_zero {
        0
    } else if a_negative {
        -1
    } else {
        1
    };
    let b_sign = if b_zero {
        0
    } else if b_negative {
        -1
    } else {
        1
    };
    a_sign.cmp(&b_sign).then_with(|| {
        let order = a_digits.cmp(&b_digits);
        if a_sign < 0 { order.reverse() } else { order }
    })
}

/// Whether a numeric text matches a predicate, comparing exact values.
fn numeric_matches(predicate: &Predicate, value: &str) -> bool {
    use std::cmp::Ordering::{Greater, Less};
    match &predicate.kind {
        Kind::Null | Kind::Hash(_) => false,
        Kind::Value(known) => decimal_order(value, known).is_eq(),
        Kind::Range { lower, upper } => {
            lower.as_ref().is_none_or(|bound| match bound.op {
                Op::AtLeast => decimal_order(value, &bound.value) != Less,
                _ => decimal_order(value, &bound.value) == Greater,
            }) && upper
                .as_ref()
                .is_none_or(|bound| decimal_order(value, &bound.value) == Less)
        }
    }
}

proptest! {
    #![proptest_config(config())]

    // Also the values the input does not have, or has fewer digits for (spec
    // sections 2 and 6).
    #[test]
    fn every_numeric_without_a_scale_matches_exactly_one_predicate(
        texts in vec(numerals(), 0..=12),
        others in vec(numerals(), 0..=6),
        partitions in 1..=12_i128,
    ) {
        let mut distinct: Vec<&String> = Vec::new();
        for text in &texts {
            if !distinct.iter().any(|known| decimal_order(known, text).is_eq()) {
                distinct.push(text);
            }
        }
        distinct.sort_by(|a, b| decimal_order(a, b));
        let bounds: Vec<&String> = if distinct.len() > 2 { distinct.iter().copied().step_by(2).collect() } else { Vec::new() };
        let mcv = distinct
            .iter()
            .filter(|value| !bounds.contains(value))
            .map(|value| sample_entry(value, 7))
            .collect();
        let histogram = if bounds.is_empty() {
            Value::Null
        } else {
            object([
                ("bounds", Value::Array(bounds.iter().map(|bound| Value::from(bound.as_str())).collect())),
                ("rows", Value::from(100)),
            ])
        };
        let input = object([
            ("column", Value::from("c")),
            ("type", Value::from("numeric")),
            ("partitions", Value::from(partitions)),
            ("null_rows", Value::from(0)),
            ("mcv", Value::Array(mcv)),
            ("histogram", histogram),
        ]);
        let result = plan(&input).unwrap();
        let scale = texts
            .iter()
            .map(|text| text.split_once('.').map_or(0, |(_, fraction)| fraction.trim_end_matches('0').len()))
            .max()
            .unwrap_or(0);
        for part in &result.parts {
            if let Kind::Range { lower, upper } = &part.kind {
                for bound in [lower, upper].into_iter().flatten() {
                    // The shortest form, with no more digits after the point than the input scale.
                    let fraction = bound.value.split_once('.').map_or("", |(_, fraction)| fraction);
                    prop_assert!(!fraction.ends_with('0') && fraction.len() <= scale, "{}", part.sql);
                }
            }
        }
        for value in texts.iter().chain(&others) {
            let hits = result.parts.iter().filter(|part| numeric_matches(part, value)).count();
            prop_assert_eq!(hits, 1, "{:?}", value);
        }
    }
}

// Array text (spec section 12).

/// The characters PostgreSQL quotes an element for.
const SPECIAL: [char; 11] = [
    '{', '}', ',', '"', '\\', ' ', '\t', '\n', '\r', '\x0b', '\x0c',
];
const ARRAY_TYPES: [(&str, Option<i64>); 14] = [
    ("int2", None),
    ("int4", None),
    ("int8", None),
    ("numeric", Some(2)),
    ("numeric", Some(0)),
    ("numeric", None),
    ("date", None),
    ("timestamp", None),
    ("timestamptz", None),
    ("uuid", None),
    ("float4", None),
    ("float8", None),
    ("text", None),
    ("bpchar", None),
];
const MAX_ITEMS: usize = 20;
/// The characters that matter, so that random text often gets past the first
/// check.
const NEAR_ARRAYS: [char; 21] = [
    '{', '}', '[', ']', ':', '=', ',', '"', '\\', ' ', '-', '0', '1', 'N', 'U', 'L', 'n', 'u', 'l',
    '\t', 'x',
];

/// How PostgreSQL prints an element (`array_out` in
/// `src/backend/utils/adt/arrayfuncs.c`): quoted if it is empty, is NULL in
/// any ASCII case, or holds a special character, with `"` and `\` escaped.
fn quote(item: Option<&str>) -> String {
    let Some(item) = item else {
        return "NULL".to_owned();
    };
    if item.is_empty() || item.eq_ignore_ascii_case("NULL") || item.contains(SPECIAL) {
        format!("\"{}\"", item.replace('\\', "\\\\").replace('"', "\\\""))
    } else {
        item.to_owned()
    }
}

/// How PostgreSQL prints an array, with the `[L:U]=` prefix when the lower
/// bound is not 1.
fn array_out(items: &[Option<String>], lower: i64) -> String {
    let prefix = if lower != 1 && !items.is_empty() {
        let count = i64::try_from(items.len()).unwrap();
        format!("[{lower}:{}]=", lower + count - 1)
    } else {
        String::new()
    };
    let items: Vec<String> = items.iter().map(|item| quote(item.as_deref())).collect();
    format!("{prefix}{{{}}}", items.join(","))
}

fn texts() -> impl Strategy<Value = String> {
    prop_oneof![
        any::<String>(),
        vec(select(NEAR_ARRAYS.to_vec()), 0..=30).prop_map(String::from_iter),
    ]
}

/// Lower bounds that leave room for `MAX_ITEMS` elements below the int4
/// maximum.
fn lowers() -> impl Strategy<Value = i64> {
    i64::from(i32::MIN)..=i64::from(i32::MAX) - 20
}

fn array_codec(index: Index) -> Codec {
    let (type_name, scale) = ARRAY_TYPES[index.index(ARRAY_TYPES.len())];
    codec_for(type_name, scale).unwrap()
}

proptest! {
    #![proptest_config(config())]

    #[test]
    fn printed_arrays_read_back(
        items in vec(proptest::option::of(any::<String>()), 0..=MAX_ITEMS),
        lower in lowers(),
    ) {
        prop_assert_eq!(parse_array(&array_out(&items, lower)).unwrap(), items);
    }

    #[test]
    fn any_text_reads_or_is_invalid_array(text in texts()) {
        if let Err(error) = parse_array(&text) {
            prop_assert_eq!(error.code(), ErrorCode::InvalidArray);
        }
    }

    #[test]
    fn printed_values_read_back_in_output_form(
        index in any::<Index>(),
        fractions in vec(any::<u128>(), 0..=MAX_ITEMS),
        lower in lowers(),
    ) {
        let codec = array_codec(index);
        // For text and bpchar, a codec that knows every text of TEXTS.
        let is_text = matches!(codec.type_name(), "text" | "bpchar");
        let codec = if is_text { codec.for_values(TEXTS).unwrap() } else { codec };
        // char(n) pads its values, and bpchar reads them without the padding.
        let padding = if codec.type_name() == "bpchar" { "  " } else { "" };
        let (min, max) = (codec.min_ordinal(), codec.max_ordinal());
        // uuid has 2^128 ordinals, one more than a u128 holds: then every
        // drawn number is an offset.
        let span = max.abs_diff(min).checked_add(1);
        let texts: Vec<String> = fractions
            .iter()
            .map(|&fraction| {
                let offset = span.map_or(fraction, |span| fraction % span);
                codec.text(min.checked_add_unsigned(offset).unwrap()).unwrap()
            })
            .collect();
        let items: Vec<Option<String>> = texts.iter().map(|text| Some(format!("{text}{padding}"))).collect();
        prop_assert_eq!(parse_values(&array_out(&items, lower), &codec).unwrap(), texts);
    }

    #[test]
    fn any_text_gives_values_or_a_spec_error(index in any::<Index>(), text in texts()) {
        let codec = array_codec(index);
        match parse_values(&text, &codec) {
            Ok(values) => {
                for value in values {
                    let again = codec.canonical(&value).unwrap();
                    prop_assert_eq!(again, value);
                }
            }
            Err(error) => prop_assert!(
                matches!(
                    error.code(),
                    ErrorCode::InvalidArray | ErrorCode::InvalidValue | ErrorCode::ValueOutOfRange
                ),
                "{:?}",
                error
            ),
        }
    }
}

/// A total of rows up to 2^63 - 1, and the NULL rows among them: the second
/// range depends on the first draw, which `prop_flat_map` allows.
fn hash_rows() -> impl Strategy<Value = (i128, i128)> {
    (0..=i128::from(i64::MAX)).prop_flat_map(|rows| (Just(rows), 0..=rows))
}

/// A hash plan of `rows` rows, `null_rows` of them NULL, in `n` partitions.
fn hash_input(n: i128, null_rows: i128, rows: i128) -> Plan {
    hash_plan(&object([
        ("column", Value::from("c")),
        ("type", Value::from("uuid")),
        ("partitions", Value::from(n)),
        ("null_rows", Value::from(null_rows)),
        ("non_null_rows", Value::from(rows - null_rows)),
    ]))
    .unwrap()
}

proptest! {
    #![proptest_config(config())]

    // PostgreSQL's `%` truncates toward zero, as Rust's does on integers, so
    // the remainder of a negative hash is negative. The predicates' expression
    // `((h % N) + N) % N` must still give every hash exactly one remainder.
    #[test]
    fn every_hash_has_exactly_one_remainder(h in any::<i64>(), n in 1..=10_000_i64) {
        let inner = h % n;
        prop_assert!(-n < inner && inner < n);
        // No step leaves bigint, so the expression never overflows.
        let remainder = inner.checked_add(n).unwrap() % n;
        prop_assert!((0..n).contains(&remainder));
        prop_assert_eq!(remainder, h.rem_euclid(n));
        let result = hash_input(i128::from(n), 0, 1);
        let suffix = format!(" = {remainder}");
        let matching: Vec<&Kind> = result.parts[1..]
            .iter()
            .filter(|part| part.sql.ends_with(&suffix))
            .map(|part| &part.kind)
            .collect();
        prop_assert_eq!(matching, [&Kind::Hash(i128::from(remainder))]);
    }

    #[test]
    fn the_estimates_add_up_and_differ_by_at_most_one(
        n in 1..=10_000_i128,
        (rows, null_rows) in hash_rows(),
    ) {
        let result = hash_input(n, null_rows, rows);
        let estimates: Vec<i128> = result.parts[1..].iter().map(|part| part.estimated_rows).collect();
        prop_assert_eq!(i128::try_from(estimates.len()).unwrap(), n);
        prop_assert_eq!(result.planned_partitions(), n);
        prop_assert_eq!(estimates.iter().sum::<i128>(), rows - null_rows);
        let (low, high) = (estimates.iter().min().unwrap(), estimates.iter().max().unwrap());
        prop_assert!(high - low <= 1, "{} and {}", low, high);
        let remainders: Vec<&Kind> = result.parts[1..].iter().map(|part| &part.kind).collect();
        let expected: Vec<Kind> = (0..n).map(Kind::Hash).collect();
        prop_assert_eq!(remainders, expected.iter().collect::<Vec<_>>());
        prop_assert_eq!(result.warnings[0].code, WarningCode::FullScans);
    }
}

/// The special values of `numeric`.
const NUMERIC_SPECIAL: [&str; 3] = ["NaN", "Infinity", "-Infinity"];

/// A sample as the Python test draws it: the ordinary values' counts, the
/// sampled NULL rows, the special values' counts, `T` (`None` for the sample
/// size), and the entries in a random order.
#[derive(Clone, Debug)]
struct Sampled {
    counts: BTreeMap<i128, i128>,
    nulls: i128,
    specials: BTreeMap<&'static str, i128>,
    total: Option<i128>,
    entries: Vec<(String, i128)>,
}

fn samples() -> impl Strategy<Value = Sampled> {
    // A few heavy values among many light ones, so every rule of section 14 is reached.
    let light = proptest::collection::btree_map(-1_000_000..=1_000_000_i128, 1..=3_i128, 0..=1500);
    let heavy = proptest::collection::btree_map(-50..=50_i128, 1..=5000_i128, 0..=6);
    let specials =
        proptest::collection::btree_map(select(&NUMERIC_SPECIAL[..]), 1..=100_i128, 0..=3);
    let total = prop_oneof![Just(None), (0..=1_000_000_000_000_i128).prop_map(Some)];
    (light, heavy, specials, 0..=5000_i128, total).prop_flat_map(
        |(light, heavy, specials, nulls, total)| {
            let mut counts = light;
            counts.extend(heavy);
            let mut pairs: Vec<(String, i128)> = counts
                .iter()
                .map(|(value, rows)| (value.to_string(), *rows))
                .collect();
            pairs.extend(
                specials
                    .iter()
                    .map(|(value, rows)| ((*value).to_owned(), *rows)),
            );
            let fixed = (counts, nulls, specials, total);
            (Just(fixed), Just(pairs).prop_shuffle()).prop_map(
                |((counts, nulls, specials, total), entries)| Sampled {
                    counts,
                    nulls,
                    specials,
                    total,
                    entries,
                },
            )
        },
    )
}

fn sample_entry(value: &str, rows: i128) -> Value {
    object([("value", Value::from(value)), ("rows", Value::from(rows))])
}

/// `count × total / size` rounded half up, from the quotient and the
/// remainder, so it shares no code with the conversion's formula.
fn scaled(count: i128, total: i128, size: i128) -> i128 {
    if size == 0 {
        return 0;
    }
    let (quotient, remainder) = (count * total / size, count * total % size);
    quotient + i128::from(2 * remainder >= size)
}

/// Section 14 step by step, writing out the list of values one by one: the
/// NULL rows, `mcv`, the histogram and the unestimated rows.
fn sample_reference(drawn: &Sampled, total: i128) -> (i128, Value, Value, i128) {
    let ordinary: i128 = drawn.counts.values().sum();
    let size = drawn.nulls + ordinary + drawn.specials.values().sum::<i128>();
    let is_common = |rows: i128| rows >= 2 && rows * 1000 >= ordinary;
    let listed: Vec<i128> = drawn
        .counts
        .iter()
        .filter(|&(_, &rows)| !is_common(rows))
        .flat_map(|(&value, &rows)| std::iter::repeat_n(value, usize::try_from(rows).unwrap()))
        .collect();
    let null_rows = scaled(drawn.nulls, total, size);
    let unestimated = scaled(drawn.specials.values().sum(), total, size);
    let mcv: Vec<(i128, i128)> = drawn
        .counts
        .iter()
        .filter(|&(_, &rows)| is_common(rows))
        .map(|(&value, &rows)| (value, scaled(rows, total, size).max(1)))
        .collect();
    let histogram = if listed.is_empty() {
        Value::Null
    } else {
        let h = i128::try_from(listed.len()).unwrap();
        let m = (h - 1).clamp(1, 1000);
        let rows =
            (total - null_rows - mcv.iter().map(|&(_, rows)| rows).sum::<i128>() - unestimated)
                .max(0);
        let bounds = (0..=m)
            .map(|j| Value::from(listed[usize::try_from(j * (h - 1) / m).unwrap()].to_string()))
            .collect();
        object([
            ("bounds", Value::Array(bounds)),
            ("rows", Value::from(rows)),
        ])
    };
    let mcv = mcv
        .into_iter()
        .map(|(value, rows)| sample_entry(&value.to_string(), rows))
        .collect();
    (null_rows, Value::Array(mcv), histogram, unestimated)
}

fn sample_input(
    type_name: &str,
    partitions: i128,
    total: i128,
    nulls: i128,
    entries: Vec<Value>,
) -> Value {
    let mut input = Object::new();
    input.insert("column", Value::from("c"));
    input.insert("type", Value::from(type_name));
    if type_name == "numeric" {
        input.insert("scale", Value::from(0));
    }
    input.insert("partitions", Value::from(partitions));
    input.insert("rows_estimate", Value::from(total));
    input.insert("sample_null_rows", Value::from(nulls));
    input.insert("sample_values", Value::Array(entries));
    Value::Object(input)
}

/// Rows of a column, each NULL or an int8 value from a narrow or a wide
/// range, with lengths spread evenly on a log scale up to 4000, so most lists
/// are short and every case stays fast.
fn column_rows() -> impl Strategy<Value = Vec<Option<i128>>> {
    let row = prop_oneof![
        Just(None),
        (-30..=30_i128).prop_map(Some),
        (-10_000..=10_000_i128).prop_map(Some),
    ];
    (0..=12_u32).prop_flat_map(move |bits| vec(row.clone(), 0..=(1_usize << bits).min(4000)))
}

proptest! {
    #![proptest_config(config())]

    #[test]
    fn the_conversion_follows_section_14_step_by_step(drawn in samples()) {
        let size = drawn.nulls + drawn.entries.iter().map(|(_, rows)| rows).sum::<i128>();
        let total = drawn.total.unwrap_or(size);
        let entries = drawn.entries.iter().map(|(value, rows)| sample_entry(value, *rows)).collect();
        let result = from_sample(&sample_input("numeric", 4, total, drawn.nulls, entries)).unwrap();
        let (null_rows, mcv, histogram, unestimated) = sample_reference(&drawn, total);
        prop_assert_eq!(result.get("null_rows"), Some(&Value::from(null_rows)));
        prop_assert_eq!(result.get("mcv"), Some(&mcv));
        prop_assert_eq!(result.get("histogram"), Some(&histogram));
        let source = result.get("source").unwrap();
        prop_assert_eq!(source.get("unestimated_rows"), Some(&Value::from(unestimated)));
        prop_assert_eq!(source.get("sample_rows"), Some(&Value::from(size)));
        prop_assert!(mcv.as_array().unwrap().len() <= 1000);
        if let Some(bounds) = histogram.get("bounds").and_then(Value::as_array) {
            prop_assert!(bounds.len() <= 1001);
        }
    }

    // Spec section 14: when every row was read, the NULL and value predicates
    // are exact and each range reads within 2 x B rows of its estimate.
    #[test]
    fn a_plan_from_every_row_is_within_two_buckets_of_the_rows(
        rows in column_rows(),
        partitions in 1..=64_i128,
    ) {
        let mut counts: BTreeMap<i128, i128> = BTreeMap::new();
        for value in rows.iter().flatten() {
            *counts.entry(*value).or_default() += 1;
        }
        let nulls = i128::try_from(rows.iter().filter(|row| row.is_none()).count()).unwrap();
        let total = i128::try_from(rows.len()).unwrap();
        let entries = counts.iter().map(|(value, rows)| sample_entry(&value.to_string(), *rows)).collect();
        let converted = from_sample(&sample_input("int8", partitions, total, nulls, entries)).unwrap();
        let bucket = match converted.get("histogram").and_then(Value::as_object) {
            Some(histogram) => {
                let rows = histogram.get("rows").and_then(Value::as_i128).unwrap();
                let buckets = i128::try_from(histogram.get("bounds").and_then(Value::as_array).unwrap().len()).unwrap() - 1;
                (rows + buckets - 1) / buckets
            }
            None => 0,
        };
        let result = plan(&converted).unwrap();
        prop_assert_eq!(result.total_rows, total);
        let codec = codec_for("int8", None).unwrap();
        // Each distinct value matches exactly one predicate, which the range
        // planner's own properties check, so its rows go to the first that matches.
        let mut actual = vec![0; result.parts.len()];
        actual[0] = nulls;
        for (&value, &rows) in &counts {
            let at = result.parts.iter().position(|part| matches(&codec, part, value)).unwrap();
            actual[at] += rows;
        }
        for (part, actual) in result.parts.iter().zip(actual) {
            if matches!(part.kind, Kind::Range { .. }) {
                prop_assert!((actual - part.estimated_rows).abs() <= 2 * bucket, "{}", part.sql);
            } else {
                prop_assert_eq!(actual, part.estimated_rows, "{}", part.sql);
            }
        }
    }
}

// Converting pg_stats (spec section 13). The reference computations hold
// each number as a whole number of units of 10^-18, which every drawn text
// is, and share no code with the conversion.

/// 10^18: one in units of 10^-18.
const ONE: u128 = 1_000_000_000_000_000_000;

/// A number text of section 13 and its value in units of 10^-18, drawn as
/// Python's `decimal_text` draws them, such as 12.5, 3e-05 or 1.25e+07. A
/// value above `max` is made smaller with the exponent -12, or without its
/// exponent, so no draw is rejected.
fn decimal_text(max: u128) -> impl Strategy<Value = (String, u128)> {
    (
        prop_oneof![Just(0_u128), Just(1), 0..=1_000_000_u128],
        proptest::option::of(vec(0..10_u8, 1..=6)),
        proptest::option::of(-12..=12_i32),
    )
        .prop_map(move |(whole, fraction, exponent)| {
            let value = |exponent: Option<i32>| number_text(whole, fraction.as_deref(), exponent);
            let (text, units) = value(exponent);
            if units <= max {
                (text, units)
            } else if max <= ONE {
                value(Some(-12))
            } else {
                value(None)
            }
        })
}

fn number_text(whole: u128, fraction: Option<&[u8]>, exponent: Option<i32>) -> (String, u128) {
    let digits: String = fraction
        .unwrap_or_default()
        .iter()
        .map(|digit| char::from(b'0' + digit))
        .collect();
    let mut text = whole.to_string();
    if fraction.is_some() {
        text = format!("{text}.{digits}");
    }
    if let Some(exponent) = exponent {
        let sign = if exponent < 0 { '-' } else { '+' };
        text = format!("{text}e{sign}{:02}", exponent.abs());
    }
    // At most 6 places and an exponent of at least -12, so the shift is not negative.
    let places = i32::try_from(digits.len()).unwrap();
    let shift = u32::try_from(18 - places + exponent.unwrap_or_default()).unwrap();
    let mantissa: u128 = format!("{whole}{digits}").parse().unwrap();
    (text, mantissa * 10_u128.pow(shift))
}

/// `round(f × t)` for f at most 1 and t at most 3 × 10^12, in units of
/// 10^-18. Their product in units of 10^-36 can pass 2^128, so with t = t1
/// whole units and t0 below 10^18, f × t is f × t1 / 10^18 + f × t0 / 10^36.
fn round_product(f: u128, t: u128) -> i128 {
    let (t1, t0) = (t / ONE, t % ONE);
    let (x1, x0) = (f * t1 / ONE, f * t1 % ONE);
    let rest = (x0 * ONE + f * t0 + ONE * ONE / 2) / (ONE * ONE);
    i128::try_from(x1 + rest).unwrap()
}

/// Add up the rows of buckets lead + 1 to m - trail, one by one (section 3).
fn kept_rows(rows: i128, buckets: i128, lead: i128, trail: i128) -> i128 {
    (lead + 1..=buckets - trail)
        .map(|i| i * rows / buckets - (i - 1) * rows / buckets)
        .sum()
}

fn array_text(items: &[String]) -> String {
    format!("{{{}}}", items.join(","))
}

fn pg_stats_input(entries: Vec<(&str, Value)>) -> Value {
    let mut data = Object::new();
    for (key, value) in entries {
        data.insert(key, value);
    }
    Value::Object(data)
}

fn texts_of(drawn: &[(String, u128)]) -> Value {
    Value::Array(
        drawn
            .iter()
            .map(|(text, _)| Value::from(text.as_str()))
            .collect(),
    )
}

fn text_or_null(text: Option<String>) -> Value {
    text.map_or(Value::Null, Value::from)
}

fn int_field(value: &Value, key: &str) -> i128 {
    value.get(key).and_then(Value::as_i128).unwrap()
}

fn warning_codes(source: &Value) -> Vec<String> {
    source
        .get("warnings")
        .and_then(Value::as_array)
        .unwrap()
        .iter()
        .map(|warning| {
            warning
                .get("code")
                .and_then(Value::as_str)
                .unwrap()
                .to_owned()
        })
        .collect()
}

#[derive(Debug)]
struct Int4Statistics {
    values: Vec<i128>,
    freqs: Vec<(String, u128)>,
    bounds: Option<Vec<i128>>,
    partitions: i128,
    reltuples: Vec<(String, u128)>,
    null_frac: (String, u128),
    modified: Option<i128>,
}

fn int4_statistics() -> impl Strategy<Value = Int4Statistics> {
    proptest::collection::btree_set(-1000..=1000_i128, 0..=8)
        .prop_flat_map(|values| {
            let values: Vec<i128> = values.into_iter().collect();
            let common = values.clone();
            let others =
                (-1000..=1000_i128).prop_filter("not a common value", move |v| !common.contains(v));
            (
                Just(values.clone()),
                vec(decimal_text(ONE), values.len()),
                proptest::option::of(vec(others, 2..=12)),
                1..=50_i128,
                vec(decimal_text(ONE * 1_000_000_000_000), 1..=3),
                decimal_text(ONE),
                proptest::option::of(0..=10_000_000_000_000_i128),
            )
        })
        .prop_map(
            |(values, freqs, bounds, partitions, reltuples, null_frac, modified)| Int4Statistics {
                values,
                freqs,
                bounds: bounds.map(|mut bounds| {
                    bounds.sort_unstable();
                    bounds
                }),
                partitions,
                reltuples,
                null_frac,
                modified,
            },
        )
}

impl Int4Statistics {
    fn input(&self) -> Value {
        let numbers =
            |items: &[i128]| array_text(&items.iter().map(ToString::to_string).collect::<Vec<_>>());
        let has_values = !self.values.is_empty();
        let freqs: Vec<String> = self.freqs.iter().map(|(text, _)| text.clone()).collect();
        pg_stats_input(vec![
            ("column", Value::from("c")),
            ("type", Value::from("int4")),
            ("partitions", Value::from(self.partitions)),
            ("reltuples", texts_of(&self.reltuples)),
            ("null_frac", Value::from(self.null_frac.0.as_str())),
            (
                "most_common_vals",
                text_or_null(has_values.then(|| numbers(&self.values))),
            ),
            (
                "most_common_freqs",
                text_or_null(has_values.then(|| array_text(&freqs))),
            ),
            (
                "histogram_bounds",
                text_or_null(self.bounds.as_deref().map(numbers)),
            ),
            (
                "modified_since_analyze",
                self.modified.map_or(Value::Null, Value::from),
            ),
        ])
    }
}

#[derive(Debug)]
struct DateStatistics {
    bounds: Vec<String>,
    lead: i128,
    trail: i128,
    special: Vec<&'static str>,
    freqs: Vec<(String, u128)>,
    reltuples: (String, u128),
    null_frac: (String, u128),
}

/// Date statistics whose histogram starts with `lead` -infinity and ends
/// with `trail` infinity, and whose common values are special.
fn date_statistics() -> impl Strategy<Value = DateStatistics> {
    let codec = codec_for("date", None).unwrap();
    let (first, last) = (
        codec.parse("0001-01-01").unwrap(),
        codec.parse("9999-12-31").unwrap(),
    );
    let orders: [&[&'static str]; 5] = [
        &[],
        &["infinity"],
        &["-infinity"],
        &["infinity", "-infinity"],
        &["-infinity", "infinity"],
    ];
    (
        0..=3_usize,
        0..=3_usize,
        vec(first..=last, 0..=8),
        select(orders.to_vec()),
    )
        .prop_flat_map(move |(lead, trail, mut dates, special)| {
            dates.sort_unstable();
            let mut bounds = vec!["-infinity".to_owned(); lead];
            bounds.extend(dates.iter().map(|&date| codec.text(date).unwrap()));
            bounds.extend(vec!["infinity".to_owned(); trail]);
            let (bounds, lead, trail) = if bounds.len() < 2 {
                (vec!["-infinity".to_owned(), "infinity".to_owned()], 2, 0)
            } else {
                (bounds, lead, trail)
            };
            (
                Just(bounds),
                Just(i128::try_from(lead).unwrap()),
                Just(i128::try_from(trail).unwrap()),
                Just(special.to_vec()),
                vec(decimal_text(ONE), special.len()),
                decimal_text(ONE * 1_000_000_000_000),
                decimal_text(ONE),
            )
        })
        .prop_map(
            |(bounds, lead, trail, special, freqs, reltuples, null_frac)| DateStatistics {
                bounds,
                lead,
                trail,
                special,
                freqs,
                reltuples,
                null_frac,
            },
        )
}

/// Text from the characters of number, array and special value texts.
fn near_statistics() -> impl Strategy<Value = String> {
    let chars: Vec<char> = "{}0123456789.e+-,\"NaInfity ".chars().collect();
    vec(select(chars), 0..=12).prop_map(|chars| chars.into_iter().collect())
}

fn any_field() -> impl Strategy<Value = Value> {
    prop_oneof![
        Just(Value::Null),
        near_statistics().prop_map(Value::from),
        (-5..=5_i128).prop_map(Value::from),
        vec(near_statistics().prop_map(Value::from), 0..=2).prop_map(Value::Array),
    ]
}

proptest! {
    #![proptest_config(config())]

    #[test]
    fn the_row_counts_are_exact(stats in int4_statistics()) {
        let result = from_pg_stats(&stats.input()).unwrap();
        let total: u128 = stats.reltuples.iter().map(|(_, units)| units).sum();
        let rows_estimate = round_product(ONE, total);
        let null_rows = round_product(stats.null_frac.1, total);
        let common: Vec<i128> = stats.freqs.iter().map(|&(_, f)| round_product(f, total).max(1)).collect();
        prop_assert_eq!(int_field(&result, "null_rows"), null_rows);
        let mcv = result.get("mcv").and_then(Value::as_array).unwrap();
        prop_assert_eq!(mcv.iter().map(|entry| int_field(entry, "rows")).collect::<Vec<_>>(), common.clone());
        let histogram = result.get("histogram").unwrap();
        if stats.bounds.is_none() {
            prop_assert!(histogram.is_null());
        } else {
            let rows = (rows_estimate - null_rows - common.iter().sum::<i128>()).max(0);
            prop_assert_eq!(int_field(histogram, "rows"), rows);
        }
        let source = result.get("source").unwrap();
        prop_assert_eq!(int_field(source, "rows_estimate"), rows_estimate);
        prop_assert_eq!(int_field(source, "unestimated_rows"), 0);
        let stale = stats.modified.is_some_and(|modified| modified * 10 > rows_estimate);
        prop_assert_eq!(warning_codes(source), if stale { vec!["stale_statistics".to_owned()] } else { vec![] });
    }

    #[test]
    fn special_values_are_left_out_with_their_rows(stats in date_statistics()) {
        let freqs: Vec<String> = stats.freqs.iter().map(|(text, _)| text.clone()).collect();
        let special: Vec<String> = stats.special.iter().map(|&value| value.to_owned()).collect();
        let input = pg_stats_input(vec![
            ("column", Value::from("d")),
            ("type", Value::from("date")),
            ("partitions", Value::from(4)),
            ("reltuples", texts_of(std::slice::from_ref(&stats.reltuples))),
            ("null_frac", Value::from(stats.null_frac.0.as_str())),
            ("most_common_vals", Value::from(array_text(&special))),
            ("most_common_freqs", Value::from(array_text(&freqs))),
            ("histogram_bounds", Value::from(array_text(&stats.bounds))),
            ("modified_since_analyze", Value::Null),
        ]);
        let result = from_pg_stats(&input).unwrap();
        let total = stats.reltuples.1;
        let rows_estimate = round_product(ONE, total);
        let null_rows = round_product(stats.null_frac.1, total);
        let common: i128 = stats.freqs.iter().map(|&(_, f)| round_product(f, total).max(1)).sum();
        let rows = (rows_estimate - null_rows - common).max(0);
        let buckets = i128::try_from(stats.bounds.len()).unwrap() - 1;
        let remaining = buckets + 1 - stats.lead - stats.trail;
        let kept = if remaining >= 2 { kept_rows(rows, buckets, stats.lead, stats.trail) } else { 0 };
        prop_assert_eq!(result.get("mcv"), Some(&Value::Array(vec![])));
        let histogram = result.get("histogram").unwrap();
        if remaining >= 2 {
            prop_assert_eq!(int_field(histogram, "rows"), kept);
            let bounds = histogram.get("bounds").and_then(Value::as_array).unwrap();
            prop_assert_eq!(i128::try_from(bounds.len()).unwrap(), remaining);
        } else {
            prop_assert!(histogram.is_null());
        }
        let source = result.get("source").unwrap();
        let unestimated = common + rows - kept;
        prop_assert_eq!(int_field(source, "unestimated_rows"), unestimated);
        let expected = if unestimated > 0 { vec!["special_values_left_out".to_owned()] } else { vec![] };
        prop_assert_eq!(warning_codes(source), expected);
    }

    #[test]
    fn any_statistics_give_an_input_or_a_spec_error(
        column in select(vec!["c", ""]),
        type_name in select(vec!["int4", "date", "numeric", "text", "jsonb"]),
        partitions in 0..=3_i128,
        reltuples in prop_oneof![vec(near_statistics().prop_map(Value::from), 0..=2).prop_map(Value::Array), any_field()],
        null_frac in prop_oneof![near_statistics().prop_map(Value::from), any_field()],
        arrays in vec(any_field(), 3),
        modified in any_field(),
        scale in proptest::option::of(prop_oneof![(-1..=3_i128).prop_map(Value::from), near_statistics().prop_map(Value::from)]),
        extra in any::<bool>(),
    ) {
        let mut entries = vec![
            ("column", Value::from(column)),
            ("type", Value::from(type_name)),
            ("partitions", Value::from(partitions)),
            ("reltuples", reltuples),
            ("null_frac", null_frac),
            ("most_common_vals", arrays[0].clone()),
            ("most_common_freqs", arrays[1].clone()),
            ("histogram_bounds", arrays[2].clone()),
            ("modified_since_analyze", modified),
        ];
        entries.extend(scale.map(|scale| ("scale", scale)));
        if extra {
            entries.push(("extra", Value::from(1)));
        }
        match from_pg_stats(&pg_stats_input(entries)) {
            Ok(result) => {
                for key in ["column", "type", "partitions", "null_rows", "mcv", "histogram"] {
                    prop_assert!(result.get(key).is_some(), "{}", key);
                }
            }
            Err(error) => prop_assert!(!error.message().is_empty()),
        }
    }
}
