//! Convert column values between text, integer ordinals and SQL literals.
//!
//! Every type the planner can split maps each value to an integer, its
//! ordinal, so that the order of ordinals is the order of the values (spec
//! section 2). The planner works on ordinals only; a codec reads values from
//! PostgreSQL's text form and writes them back to text and to SQL literals.
//! Ordinals are `i128`. A `uuid` ordinal is its 128-bit number minus 2^127,
//! so `uuid` ordinals fill the whole range of `i128`. A `float4` or `float8`
//! ordinal is the finite value's sign and magnitude bits. A `text` ordinal is
//! the text's position among the texts of the input, as is a `bpchar` one,
//! without the spaces at the end of the value, and a `numeric` without a
//! declared scale has ordinals from the input's values too, so their codecs
//! are built from those values, with [`Codec::for_values`].
//!
//! ```
//! use skewsplit::codecs::codec_for;
//!
//! let codec = codec_for("date", None)?;
//! assert_eq!(codec.parse("2026-11-18")?, 20775);
//! assert_eq!(codec.literal(20775)?, "'2026-11-18'::date");
//! # Ok::<(), skewsplit::SpecError>(())
//! ```

use std::cmp::Ordering;
use std::collections::BTreeSet;
use std::fmt::Write;
use std::iter::repeat_n;

use crate::error::{ErrorCode, SpecError};

/// The smallest ordinal of `int8` and `numeric`.
pub const INT64_MIN: i128 = i64::MIN as i128;
/// The largest ordinal of `int8` and `numeric`.
pub const INT64_MAX: i128 = i64::MAX as i128;
/// The largest `numeric` scale.
pub const MAX_SCALE: u32 = 1000;
/// The supported types, in the order error messages list them.
pub const TYPE_NAMES: [&str; 12] = [
    "int2",
    "int4",
    "int8",
    "date",
    "timestamp",
    "timestamptz",
    "uuid",
    "float4",
    "float8",
    "text",
    "bpchar",
    "numeric",
];

// The largest int64 has 19 digits, so a value with more is out of range.
const MAX_DIGITS: usize = 19;
// The largest i128 has 39 digits.
const I128_DIGITS: usize = 39;
// The most digits PostgreSQL's numeric holds before and after the point.
const NUMERIC_WHOLE_DIGITS: usize = 131_072;
const NUMERIC_FRACTION_DIGITS: usize = 16_383;
// How much of a value an error message quotes, in characters.
const SHOWN_CHARS: usize = 40;
const US_PER_SECOND: i128 = 1_000_000;
const US_PER_DAY: i128 = 86_400 * US_PER_SECOND;
// 0001-01-01 and 9999-12-31, in days since 1970-01-01.
const DATE_MIN: i128 = -719_162;
const DATE_MAX: i128 = 2_932_896;
// What PostgreSQL prints for infinite dates and timestamps and for NaN and
// infinite numerics. None of them has an ordinal.
const SPECIAL_VALUES: [&str; 4] = ["infinity", "+infinity", "-infinity", "nan"];
// The bit that the ordinal of a `uuid` flips: subtracting 2^127 from a
// 128-bit number and flipping its highest bit give the same bits.
const UUID_OFFSET: u128 = 1 << 127;
// The positions of the hyphens in a `uuid`'s 36 characters.
const UUID_HYPHENS: [usize; 4] = [8, 13, 18, 23];
// PostgreSQL's longest float text has 24 characters, such as
// -2.2250738585072014e-308; anything much longer is not in the form.
const FLOAT_CHARS: usize = 32;
// PostgreSQL writes a float with an exponent when its first digit is below
// 10^-4, or at 10^6 (`float4`) or 10^15 (`float8`) and above.
const FLOAT_LOWEST_FIXED: i32 = -4;
const FLOAT4_FIXED: i32 = 6;
const FLOAT8_FIXED: i32 = 15;
// The magnitudes of infinity: all exponent bits set. The largest finite
// value's magnitude is one less.
const FLOAT4_INFINITY: i128 = 0xff << 23;
const FLOAT8_INFINITY: i128 = 0x7ff << 52;

/// How a type maps values to ordinals.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Kind {
    /// `int2`, `int4` and `int8`: the ordinal is the value.
    Integer,
    /// `numeric` with this scale: the ordinal is the value times 10^scale.
    Numeric(u32),
    /// `numeric` without a declared scale.
    Unscaled(Unscaled),
    /// `date`: days since 1970-01-01.
    Date,
    /// `timestamp` and `timestamptz`: microseconds since 1970-01-01 (UTC),
    /// with this suffix after every value (`+00` for `timestamptz`).
    Timestamp(&'static str),
    /// `uuid`: the value's 128-bit number minus 2^127.
    Uuid,
    /// `float4` (`false`) and `float8` (`true`): the magnitude of a finite
    /// value, the bits of its absolute value, with the value's sign.
    Float(bool),
    /// `text` and `bpchar`: the position among the input's distinct texts,
    /// which are here in the order of their bytes. A `bpchar` text has no
    /// spaces at its end.
    Text(Vec<String>),
}

/// The ordinals of a `numeric` without a declared scale (spec section 2,
/// ADR 0009).
#[derive(Clone, Debug, PartialEq, Eq)]
enum Unscaled {
    /// The value times 10^(input scale): the most digits after the point
    /// among the input's values, without the zeros at the end of those
    /// digits.
    Scaled(u32),
    /// The position among the input's distinct values, which are here in
    /// numeric order and in their output form, because a value times
    /// 10^(input scale) does not fit in an `i128`.
    Positions(Vec<String>),
}

/// The conversions for one column type.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Codec {
    type_name: &'static str,
    kind: Kind,
    min_ordinal: i128,
    max_ordinal: i128,
}

/// Return the codec for a column type and, for `numeric` only, its scale.
///
/// The codecs of `text`, `bpchar` and `numeric` without a scale know no
/// values yet: [`Codec::for_values`] gives the one for an input.
///
/// # Errors
///
/// `unsupported_type` if the type is not supported, `scale` is given for a
/// type other than `numeric`, or `scale` is outside 0 to 1000.
pub fn codec_for(type_name: &str, scale: Option<i64>) -> Result<Codec, SpecError> {
    if type_name == "numeric" {
        let Some(scale) = scale else {
            return Ok(Codec::unscaled(Unscaled::Scaled(0), i128::MIN, i128::MAX));
        };
        return match u32::try_from(scale) {
            Ok(scale) if scale <= MAX_SCALE => Ok(Codec::new(
                "numeric",
                Kind::Numeric(scale),
                INT64_MIN,
                INT64_MAX,
            )),
            _ => Err(unsupported_type(format!(
                "numeric scale {scale} is outside 0 to {MAX_SCALE}"
            ))),
        };
    }
    let codec = match type_name {
        "int2" => Codec::integer("int2", 16),
        "int4" => Codec::integer("int4", 32),
        "int8" => Codec::integer("int8", 64),
        "date" => Codec::new("date", Kind::Date, DATE_MIN, DATE_MAX),
        "timestamp" => Codec::timestamp("timestamp", ""),
        "timestamptz" => Codec::timestamp("timestamptz", "+00"),
        "uuid" => Codec::new("uuid", Kind::Uuid, i128::MIN, i128::MAX),
        "float4" => Codec::new(
            "float4",
            Kind::Float(false),
            1 - FLOAT4_INFINITY,
            FLOAT4_INFINITY - 1,
        ),
        "float8" => Codec::new(
            "float8",
            Kind::Float(true),
            1 - FLOAT8_INFINITY,
            FLOAT8_INFINITY - 1,
        ),
        "text" => Codec::texts("text", Vec::new()),
        "bpchar" => Codec::texts("bpchar", Vec::new()),
        _ => {
            return Err(unsupported_type(format!(
                "type {} is not supported; expected one of {}",
                quoted(type_name),
                TYPE_NAMES.join(", ")
            )));
        }
    };
    if scale.is_some() {
        return Err(unsupported_type(format!(
            "scale is only for numeric, not {type_name}"
        )));
    }
    Ok(codec)
}

impl Codec {
    const fn new(
        type_name: &'static str,
        kind: Kind,
        min_ordinal: i128,
        max_ordinal: i128,
    ) -> Self {
        Self {
            type_name,
            kind,
            min_ordinal,
            max_ordinal,
        }
    }

    /// A signed integer of `bits` bits.
    const fn integer(type_name: &'static str, bits: u32) -> Self {
        let half = 1_i128 << (bits - 1);
        Self::new(type_name, Kind::Integer, -half, half - 1)
    }

    /// The timestamps from 0001-01-01 00:00:00 to 9999-12-31 23:59:59.999999.
    const fn timestamp(type_name: &'static str, suffix: &'static str) -> Self {
        let low = DATE_MIN * US_PER_DAY;
        let high = (DATE_MAX + 1) * US_PER_DAY - 1;
        Self::new(type_name, Kind::Timestamp(suffix), low, high)
    }

    /// `text` or `bpchar`, for an input with these texts: sorted, and each
    /// only once.
    fn texts(type_name: &'static str, texts: Vec<String>) -> Self {
        // A Vec never has more elements than an i128 can count.
        let count = i128::try_from(texts.len()).unwrap_or(i128::MAX);
        Self::new(type_name, Kind::Text(texts), 0, count - 1)
    }

    /// A text as the codec orders it: a `bpchar` value without the spaces
    /// (U+0020) at its end, which PostgreSQL ignores when it compares, and
    /// any other text as it is.
    fn text_value<'t>(&self, text: &'t str) -> &'t str {
        if self.type_name == "bpchar" {
            text.trim_end_matches(' ')
        } else {
            text
        }
    }

    /// `numeric` without a declared scale, with these ordinals and limits.
    fn unscaled(unscaled: Unscaled, min_ordinal: i128, max_ordinal: i128) -> Self {
        Self::new(
            "numeric",
            Kind::Unscaled(unscaled),
            min_ordinal,
            max_ordinal,
        )
    }

    /// The codec for an input that holds these values.
    ///
    /// Only `text`, `bpchar` and `numeric` without a scale have ordinals that
    /// depend on the input. A text's ordinal is its position among the
    /// distinct texts, in the order of their bytes, without the spaces at the
    /// end of a `bpchar` value. A `numeric`'s is the value times
    /// 10^(input scale), or its position among the distinct values when a
    /// value does not fit in an `i128` that way. The codec of any other type
    /// is returned as it is, and does not read the values.
    ///
    /// ```
    /// use skewsplit::codecs::codec_for;
    ///
    /// let codec = codec_for("text", None)?.for_values(["b", "a", "it's", "b"])?;
    /// assert_eq!((codec.parse("a")?, codec.parse("b")?), (0, 1));
    /// assert_eq!(codec.literal(2)?, "'it''s'");
    /// # Ok::<(), skewsplit::SpecError>(())
    /// ```
    ///
    /// # Errors
    ///
    /// `invalid_value` for the first value that is not in the type's form.
    pub fn for_values<'a>(
        &self,
        values: impl IntoIterator<Item = &'a str>,
    ) -> Result<Self, SpecError> {
        if matches!(self.kind, Kind::Unscaled(_)) {
            return self.for_numeric_values(values);
        }
        if !matches!(self.kind, Kind::Text(_)) {
            return Ok(self.clone());
        }
        // A BTreeSet keeps its values sorted and distinct.
        let texts = values
            .into_iter()
            .map(|text| self.canonical(text))
            .collect::<Result<BTreeSet<String>, SpecError>>()?;
        Ok(Self::texts(self.type_name, texts.into_iter().collect()))
    }

    /// The codec of a `numeric` without a scale, for an input with these values.
    fn for_numeric_values<'a>(
        &self,
        values: impl IntoIterator<Item = &'a str>,
    ) -> Result<Self, SpecError> {
        // Equal values have equal output forms, so a set holds each value once.
        let values = values
            .into_iter()
            .map(|text| self.canonical(text))
            .collect::<Result<BTreeSet<String>, SpecError>>()?;
        let scale = values
            .iter()
            .map(|value| {
                value
                    .split_once('.')
                    .map_or(0, |(_, fraction)| fraction.len())
            })
            .max()
            .unwrap_or(0);
        // At most NUMERIC_FRACTION_DIGITS, so it fits.
        let scale = u32::try_from(scale).unwrap_or(u32::MAX);
        if values
            .iter()
            .all(|value| scaled_ordinal(value, scale).is_some())
        {
            return Ok(Self::unscaled(
                Unscaled::Scaled(scale),
                i128::MIN,
                i128::MAX,
            ));
        }
        let mut values: Vec<String> = values.into_iter().collect();
        values.sort_by(|a, b| numeric_order(a, b));
        // A Vec never has more elements than an i128 can count.
        let count = i128::try_from(values.len()).unwrap_or(i128::MAX);
        Ok(Self::unscaled(Unscaled::Positions(values), 0, count - 1))
    }

    /// The PostgreSQL type name used in the input and in casts.
    #[must_use]
    pub fn type_name(&self) -> &'static str {
        self.type_name
    }

    /// The smallest ordinal of the type (spec section 2).
    #[must_use]
    pub fn min_ordinal(&self) -> i128 {
        self.min_ordinal
    }

    /// The largest ordinal of the type.
    #[must_use]
    pub fn max_ordinal(&self) -> i128 {
        self.max_ordinal
    }

    /// The type's special values, which have no ordinal (spec sections 13
    /// and 14): `infinity` and `-infinity` for dates and timestamps, and
    /// `NaN`, `Infinity` and `-Infinity` for `numeric`, `float4` and
    /// `float8`. The integer types, `uuid` and `text` have none. A conversion
    /// leaves them out of the estimate, although the predicates still cover
    /// their rows.
    #[must_use]
    pub fn special_values(&self) -> &'static [&'static str] {
        match self.type_name {
            "numeric" | "float4" | "float8" => &["NaN", "Infinity", "-Infinity"],
            "date" | "timestamp" | "timestamptz" => &["infinity", "-infinity"],
            _ => &[],
        }
    }

    /// The scale of a `numeric` codec, or `None` for every other type.
    #[must_use]
    pub fn scale(&self) -> Option<u32> {
        match self.kind {
            Kind::Numeric(scale) => Some(scale),
            _ => None,
        }
    }

    /// Return the ordinal of a value in the type's text form.
    ///
    /// # Errors
    ///
    /// `invalid_value` if the text is not in the form, or
    /// `value_out_of_range` if its ordinal is outside the type's range.
    pub fn parse(&self, text: &str) -> Result<i128, SpecError> {
        let Some(ordinal) = self.ordinal_of(text) else {
            // The ordinals of a numeric with the input scale fill the whole
            // i128, so a value in the form that has none is beyond them.
            if matches!(self.kind, Kind::Unscaled(_)) && unscaled_canonical(text).is_some() {
                return Err(self.out_of_range(&shown(text)));
            }
            return Err(self.invalid(text));
        };
        if !self.contains(ordinal) {
            return Err(self.out_of_range(&shown(text)));
        }
        Ok(ordinal)
    }

    /// Return a value in its output form, as [`text`](Self::text) writes it.
    /// A `text` value is its own output form, and a `bpchar` value is its text
    /// without the spaces at its end; neither need be one of the codec's
    /// texts. A `numeric` without a scale leaves out the zeros at the
    /// end of its digits after the point, and need not be one of the codec's
    /// values either.
    ///
    /// # Errors
    ///
    /// As [`parse`](Self::parse) if the value is not in the type's text form
    /// or range.
    pub fn canonical(&self, text: &str) -> Result<String, SpecError> {
        if matches!(self.kind, Kind::Unscaled(_)) {
            return unscaled_canonical(text).ok_or_else(|| self.invalid(text));
        }
        if !matches!(self.kind, Kind::Text(_)) {
            return self.text(self.parse(text)?);
        }
        // A Rust string never holds an unpaired surrogate.
        if text.contains('\0') {
            return Err(self.invalid(text));
        }
        Ok(self.text_value(text).to_owned())
    }

    /// The value of an ordinal as a message for people names it: a `text`
    /// value quoted and shortened, as it can hold any character.
    pub(crate) fn shown(&self, ordinal: i128) -> String {
        let text = self.text(ordinal).unwrap_or_default();
        match self.kind {
            Kind::Text(_) => shown(&text),
            _ => text,
        }
    }

    /// Return the canonical text form of an ordinal.
    ///
    /// # Errors
    ///
    /// `value_out_of_range` if the ordinal is outside the type's range.
    pub fn text(&self, ordinal: i128) -> Result<String, SpecError> {
        if !self.contains(ordinal) {
            return Err(self.out_of_range(&format!("ordinal {ordinal}")));
        }
        Ok(self.format(ordinal))
    }

    /// Return the SQL literal of an ordinal, as written in a predicate:
    /// numbers bare, `text` quoted, the other types quoted with a cast (spec
    /// section 5).
    ///
    /// # Errors
    ///
    /// `value_out_of_range` if the ordinal is outside the type's range.
    pub fn literal(&self, ordinal: i128) -> Result<String, SpecError> {
        let text = self.text(ordinal)?;
        Ok(match self.kind {
            Kind::Integer | Kind::Numeric(_) | Kind::Unscaled(_) => text,
            // A bare `0.1` is a `numeric`, which PostgreSQL compares with a
            // `float4` column as `float8`, where 0.1 is a different value.
            Kind::Date | Kind::Timestamp(_) | Kind::Uuid | Kind::Float(_) => {
                format!("'{text}'::{}", self.type_name)
            }
            Kind::Text(_) => text_literal(&text),
        })
    }

    fn contains(&self, ordinal: i128) -> bool {
        (self.min_ordinal..=self.max_ordinal).contains(&ordinal)
    }

    /// The ordinal, which may be out of range, or `None` if the form is wrong.
    fn ordinal_of(&self, text: &str) -> Option<i128> {
        match self.kind {
            Kind::Integer => integer_ordinal(text),
            Kind::Numeric(scale) => numeric_ordinal(text, scale),
            // None also for a value with more digits after the point than
            // the input scale, or beyond the i128.
            Kind::Unscaled(Unscaled::Scaled(scale)) => {
                scaled_ordinal(&unscaled_canonical(text)?, scale)
            }
            // A value that is not in the input is out of range.
            Kind::Unscaled(Unscaled::Positions(ref values)) => {
                let value = unscaled_canonical(text)?;
                Some(
                    values
                        .binary_search_by(|known| numeric_order(known, &value))
                        .map_or(self.max_ordinal + 1, |position| {
                            i128::try_from(position).unwrap_or(i128::MAX)
                        }),
                )
            }
            Kind::Date => date_ordinal(text.as_bytes()),
            Kind::Timestamp(suffix) => timestamp_ordinal(text.strip_suffix(suffix)?.as_bytes()),
            Kind::Uuid => uuid_ordinal(text.as_bytes()),
            Kind::Float(double) => float_ordinal(text, double, self.max_ordinal),
            // A text that is not in the input is out of range.
            Kind::Text(ref texts) => (!text.contains('\0')).then(|| {
                let value = self.text_value(text);
                texts
                    .binary_search_by(|known| known.as_str().cmp(value))
                    .map_or(self.max_ordinal + 1, |position| {
                        i128::try_from(position).unwrap_or(i128::MAX)
                    })
            }),
        }
    }

    /// The text form of an ordinal within the range.
    fn format(&self, ordinal: i128) -> String {
        match self.kind {
            Kind::Integer => ordinal.to_string(),
            Kind::Numeric(scale) => numeric_text(ordinal, scale),
            Kind::Unscaled(Unscaled::Scaled(scale)) => unscaled_text(ordinal, scale),
            Kind::Unscaled(Unscaled::Positions(ref values)) => usize::try_from(ordinal)
                .ok()
                .and_then(|position| values.get(position))
                .cloned()
                .unwrap_or_default(),
            Kind::Date => date_text(ordinal),
            Kind::Timestamp(suffix) => timestamp_text(ordinal) + suffix,
            Kind::Uuid => uuid_text(ordinal),
            Kind::Float(double) => float_text(ordinal, double),
            Kind::Text(ref texts) => usize::try_from(ordinal)
                .ok()
                .and_then(|position| texts.get(position))
                .cloned()
                .unwrap_or_default(),
        }
    }

    /// The text form in words, for error messages.
    fn form(&self) -> String {
        match self.kind {
            Kind::Integer => "an integer such as 42 or -5".to_owned(),
            Kind::Numeric(scale) => {
                format!("a number with at most {scale} digits after the point, such as 12.5")
            }
            Kind::Unscaled(_) => format!(
                "a number such as 12.5 or -7, with at most {NUMERIC_WHOLE_DIGITS} digits \
                 before the point and {NUMERIC_FRACTION_DIGITS} after it"
            ),
            Kind::Date => "a calendar date such as 2026-11-18".to_owned(),
            Kind::Timestamp(suffix) => {
                format!("a timestamp such as 2026-11-18 15:30:00.25{suffix}")
            }
            Kind::Uuid => "32 lowercase hexadecimal digits in groups of 8, 4, 4, 4 and 12, \
                 such as a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"
                .to_owned(),
            Kind::Float(_) => "a number with the shortest digits closer to the value than to \
                 any other float, as PostgreSQL prints it, such as 0.1, -2.5 or 1e+20"
                .to_owned(),
            Kind::Text(_) => "text without U+0000 or an unpaired surrogate".to_owned(),
        }
    }

    fn invalid(&self, text: &str) -> SpecError {
        let lowered = text.trim().to_lowercase();
        let reason = if matches!(self.kind, Kind::Text(_)) {
            format!("expected {}", self.form())
        } else if SPECIAL_VALUES.contains(&lowered.as_str()) {
            "special values such as infinity and NaN have no ordinal and cannot be planned"
                .to_owned()
        } else if lowered.ends_with(" bc") {
            "values before year 1 (BC) are not supported".to_owned()
        } else if is_negative_zero(text) && !matches!(self.kind, Kind::Float(_)) {
            "zero is written without a minus sign".to_owned()
        } else {
            format!("expected {}", self.form())
        };
        let message = format!(
            "{} is not a valid {} value: {reason}",
            shown(text),
            self.type_name
        );
        SpecError::new(ErrorCode::InvalidValue, message)
    }

    fn out_of_range(&self, what: &str) -> SpecError {
        if let Kind::Text(texts) = &self.kind {
            let count = texts.len();
            let message = format!("{what} is not among the {count} distinct texts of the input");
            return SpecError::new(ErrorCode::ValueOutOfRange, message);
        }
        if let Kind::Unscaled(Unscaled::Positions(values)) = &self.kind {
            let count = values.len();
            let message = format!("{what} is not among the {count} distinct values of the input");
            return SpecError::new(ErrorCode::ValueOutOfRange, message);
        }
        let low = self.format(self.min_ordinal);
        let high = self.format(self.max_ordinal);
        let message = format!(
            "{what} is outside the {} range, {low} to {high}",
            self.type_name
        );
        SpecError::new(ErrorCode::ValueOutOfRange, message)
    }
}

fn unsupported_type(message: impl Into<String>) -> SpecError {
    SpecError::new(ErrorCode::UnsupportedType, message)
}

/// Whether the text is one or more ASCII digits. `char::is_numeric` would
/// also accept the digits of other scripts.
fn is_digits(bytes: &[u8]) -> bool {
    !bytes.is_empty() && bytes.iter().all(u8::is_ascii_digit)
}

/// The value of a run of ASCII digits short enough to fit.
fn number(digits: &[u8]) -> i128 {
    digits
        .iter()
        .fold(0, |value, digit| value * 10 + i128::from(digit - b'0'))
}

/// Split off an optional minus sign: `(negative, the rest)`.
fn sign(text: &str) -> (bool, &str) {
    match text.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, text),
    }
}

/// Whether the digits are `0` or start with a digit other than `0`.
fn is_whole(digits: &str) -> bool {
    is_digits(digits.as_bytes()) && (digits == "0" || !digits.starts_with('0'))
}

/// `-?(0|[1-9][0-9]*)`, but not `-0`.
fn integer_ordinal(text: &str) -> Option<i128> {
    let (negative, digits) = sign(text);
    if !is_whole(digits) || (negative && digits == "0") {
        return None;
    }
    if digits.len() > MAX_DIGITS {
        return Some(INT64_MAX + 1);
    }
    let value = number(digits.as_bytes());
    Some(if negative { -value } else { value })
}

/// `-?(0|[1-9][0-9]*)(\.[0-9]+)?` with at most `scale` digits after the
/// point, and not a negative zero.
fn numeric_ordinal(text: &str, scale: u32) -> Option<i128> {
    let (negative, unsigned) = sign(text);
    let (whole, fraction) = match unsigned.split_once('.') {
        Some((whole, fraction)) if is_digits(fraction.as_bytes()) => (whole, fraction),
        Some(_) => return None,
        None => (unsigned, ""),
    };
    let scale = scale as usize;
    if !is_whole(whole) || fraction.len() > scale {
        return None;
    }
    let scaled = format!("{whole}{fraction:0<scale$}");
    let digits = scaled.trim_start_matches('0');
    if negative && digits.is_empty() {
        return None;
    }
    if digits.len() > MAX_DIGITS {
        return Some(INT64_MAX + 1);
    }
    let value = number(digits.as_bytes());
    Some(if negative { -value } else { value })
}

/// A `numeric` without a scale in its output form, without the zeros at the
/// end of its digits after the point, or `None` if the text is not in the
/// form: `-?(0|[1-9][0-9]*)(\.[0-9]+)?` with at most PostgreSQL's digits, and
/// not a negative zero.
fn unscaled_canonical(text: &str) -> Option<String> {
    let (negative, unsigned) = sign(text);
    let (whole, fraction) = match unsigned.split_once('.') {
        Some((whole, fraction)) if is_digits(fraction.as_bytes()) => (whole, fraction),
        Some(_) => return None,
        None => (unsigned, ""),
    };
    if !is_whole(whole)
        || whole.len() > NUMERIC_WHOLE_DIGITS
        || fraction.len() > NUMERIC_FRACTION_DIGITS
    {
        return None;
    }
    let fraction = fraction.trim_end_matches('0');
    if negative && whole == "0" && fraction.is_empty() {
        return None;
    }
    let sign = if negative { "-" } else { "" };
    Some(if fraction.is_empty() {
        format!("{sign}{whole}")
    } else {
        format!("{sign}{whole}.{fraction}")
    })
}

/// A value in output form times 10^scale, or `None` if it has more digits
/// after the point than `scale` or the result does not fit in an `i128`.
fn scaled_ordinal(value: &str, scale: u32) -> Option<i128> {
    let (negative, unsigned) = sign(value);
    let (whole, fraction) = unsigned.split_once('.').unwrap_or((unsigned, ""));
    let zeros = (scale as usize).checked_sub(fraction.len())?;
    let digits = format!("{whole}{fraction}");
    let digits = digits.trim_start_matches('0');
    if digits.is_empty() {
        return Some(0);
    }
    if digits.len() + zeros > I128_DIGITS {
        return None;
    }
    // Count down from 0, so that -2^127, which has no positive in an i128,
    // fits too.
    let mut ordinal: i128 = 0;
    for digit in digits.bytes().chain(repeat_n(b'0', zeros)) {
        ordinal = ordinal
            .checked_mul(10)?
            .checked_sub(i128::from(digit - b'0'))?;
    }
    if negative {
        Some(ordinal)
    } else {
        ordinal.checked_neg()
    }
}

/// The text of an ordinal of a `numeric` with this input scale, without the
/// zeros at the end of its digits after the point.
fn unscaled_text(ordinal: i128, scale: u32) -> String {
    let sign = if ordinal < 0 { "-" } else { "" };
    let digits = ordinal.unsigned_abs().to_string();
    let scale = scale as usize;
    if scale == 0 {
        return format!("{sign}{digits}");
    }
    let digits = format!("{digits:0>width$}", width = scale + 1);
    let (whole, fraction) = digits.split_at(digits.len() - scale);
    let fraction = fraction.trim_end_matches('0');
    if fraction.is_empty() {
        format!("{sign}{whole}")
    } else {
        format!("{sign}{whole}.{fraction}")
    }
}

/// The order of two `numeric` values in output form. Their digits before the
/// point have no leading zeros, and those after it no zeros at the end, so
/// more digits before the point is larger, and otherwise the digits compare
/// as text.
fn numeric_order(a: &str, b: &str) -> Ordering {
    let magnitude = |a: &str, b: &str| {
        let (a_whole, a_fraction) = a.split_once('.').unwrap_or((a, ""));
        let (b_whole, b_fraction) = b.split_once('.').unwrap_or((b, ""));
        a_whole
            .len()
            .cmp(&b_whole.len())
            .then_with(|| a_whole.cmp(b_whole))
            .then_with(|| a_fraction.cmp(b_fraction))
    };
    match (sign(a), sign(b)) {
        ((false, a), (false, b)) => magnitude(a, b),
        ((true, a), (true, b)) => magnitude(b, a),
        ((negative, _), _) => {
            if negative {
                Ordering::Less
            } else {
                Ordering::Greater
            }
        }
    }
}

/// `YYYY-MM-DD`, a real date in the proleptic Gregorian calendar.
fn date_ordinal(bytes: &[u8]) -> Option<i128> {
    let [y1, y2, y3, y4, b'-', m1, m2, b'-', d1, d2] = *bytes else {
        return None;
    };
    let (year, month, day) = ([y1, y2, y3, y4], [m1, m2], [d1, d2]);
    if !(is_digits(&year) && is_digits(&month) && is_digits(&day)) {
        return None;
    }
    days_of(number(&year), number(&month), number(&day))
}

/// `YYYY-MM-DD HH:MM:SS`, optionally with `.` and 1 to 6 digits, with the
/// suffix already removed.
fn timestamp_ordinal(bytes: &[u8]) -> Option<i128> {
    if bytes.len() < 19 {
        return None;
    }
    let (date, rest) = bytes.split_at(10);
    let days = date_ordinal(date)?;
    let [b' ', h1, h2, b':', n1, n2, b':', s1, s2] = rest[..9] else {
        return None;
    };
    let (hour, minute, second) = ([h1, h2], [n1, n2], [s1, s2]);
    if !(is_digits(&hour) && is_digits(&minute) && is_digits(&second)) {
        return None;
    }
    let (hour, minute, second) = (number(&hour), number(&minute), number(&second));
    if hour > 23 || minute > 59 || second > 59 {
        return None;
    }
    let micros = match &rest[9..] {
        [] => 0,
        [b'.', fraction @ ..] if is_digits(fraction) && fraction.len() <= 6 => {
            // `.25` is 250000 microseconds: pad the digits to six.
            let padded: Vec<u8> = fraction.iter().copied().chain([b'0'; 6]).take(6).collect();
            number(&padded)
        }
        _ => return None,
    };
    let seconds = days * 86_400 + hour * 3_600 + minute * 60 + second;
    Some(seconds * US_PER_SECOND + micros)
}

/// Days since 1970-01-01, or `None` if the date is not in the calendar.
fn days_of(year: i128, month: i128, day: i128) -> Option<i128> {
    let length = match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if is_leap(year) => 29,
        2 => 28,
        _ => return None,
    };
    if year < 1 || !(1..=length).contains(&day) {
        return None;
    }
    Some(days_from_civil(year, month, day))
}

fn is_leap(year: i128) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}

/// Days since 1970-01-01 of a date in the proleptic Gregorian calendar, by
/// Howard Hinnant's `days_from_civil`. Its years start in March, so that the
/// leap day is the last day of a year.
fn days_from_civil(year: i128, month: i128, day: i128) -> i128 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let year_of_era = year - era * 400;
    let day_of_year = (153 * ((month + 9) % 12) + 2) / 5 + day - 1;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

/// The date of a day since 1970-01-01: the inverse of `days_from_civil`.
fn civil_from_days(days: i128) -> (i128, i128, i128) {
    let days = days + 719_468;
    let era = days.div_euclid(146_097);
    let day_of_era = days - era * 146_097;
    let year_of_era =
        (day_of_era - day_of_era / 1_460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let month_from_march = (5 * day_of_year + 2) / 153;
    let day = day_of_year - (153 * month_from_march + 2) / 5 + 1;
    let month = if month_from_march < 10 {
        month_from_march + 3
    } else {
        month_from_march - 9
    };
    let year = year_of_era + era * 400 + i128::from(month <= 2);
    (year, month, day)
}

fn date_text(days: i128) -> String {
    let (year, month, day) = civil_from_days(days);
    format!("{year:04}-{month:02}-{day:02}")
}

fn timestamp_text(ordinal: i128) -> String {
    let (days, micros) = (
        ordinal.div_euclid(US_PER_DAY),
        ordinal.rem_euclid(US_PER_DAY),
    );
    let (seconds, fraction) = (micros / US_PER_SECOND, micros % US_PER_SECOND);
    let (hour, minute, second) = (seconds / 3_600, seconds / 60 % 60, seconds % 60);
    let mut text = format!("{} {hour:02}:{minute:02}:{second:02}", date_text(days));
    if fraction != 0 {
        text.push('.');
        text.push_str(format!("{fraction:06}").trim_end_matches('0'));
    }
    text
}

/// `xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`, with lowercase hexadecimal digits.
fn uuid_ordinal(bytes: &[u8]) -> Option<i128> {
    if bytes.len() != 36 {
        return None;
    }
    let mut value: u128 = 0;
    for (position, &byte) in bytes.iter().enumerate() {
        let digit = match byte {
            b'-' if UUID_HYPHENS.contains(&position) => continue,
            _ if UUID_HYPHENS.contains(&position) => return None,
            b'0'..=b'9' => byte - b'0',
            b'a'..=b'f' => byte - b'a' + 10,
            _ => return None,
        };
        // The shift leaves the lowest 4 bits 0, so `+` sets them. It is `+`,
        // not `|`: `|` and `^` would give the same result here, so a mutant
        // that swaps them would survive every test.
        value = (value << 4) + u128::from(digit);
    }
    // `cast_signed` keeps the bits: a number from 2^127 up reads as negative.
    Some((value ^ UUID_OFFSET).cast_signed())
}

/// The text form of a `uuid` ordinal: 32 hexadecimal digits, with hyphens.
fn uuid_text(ordinal: i128) -> String {
    let digits = format!("{:032x}", ordinal.cast_unsigned() ^ UUID_OFFSET);
    format!(
        "{}-{}-{}-{}-{}",
        &digits[..8],
        &digits[8..12],
        &digits[12..16],
        &digits[16..20],
        &digits[20..]
    )
}

/// A float as PostgreSQL prints it, read as the nearest float. The text must
/// be the value's text form, which printing the value again checks. A value
/// too large for the type gives an ordinal just outside the range.
fn float_ordinal(text: &str, double: bool, largest: i128) -> Option<i128> {
    if text == "-0" {
        return Some(0);
    }
    if text.len() > FLOAT_CHARS || !is_float_text(text) {
        return None;
    }
    let (negative, unsigned) = sign(text);
    // `parse` reads a decimal as the nearest float, a value halfway between
    // two as the one with an even magnitude, and one too large as infinity,
    // whose magnitude is `largest + 1`.
    let magnitude = if double {
        i128::from(unsigned.parse::<f64>().ok()?.to_bits())
    } else {
        i128::from(unsigned.parse::<f32>().ok()?.to_bits())
    };
    let ordinal = if negative { -magnitude } else { magnitude };
    (magnitude > largest || float_text(ordinal, double) == text).then_some(ordinal)
}

/// `-?(0|[1-9][0-9]*)(\.[0-9]+)?(e[+-][0-9]{2,3})?`.
fn is_float_text(text: &str) -> bool {
    let (_, unsigned) = sign(text);
    let (number, exponent) = match unsigned.split_once('e') {
        Some((number, exponent)) => (number, Some(exponent)),
        None => (unsigned, None),
    };
    let (whole, fraction) = match number.split_once('.') {
        Some((whole, fraction)) => (whole, Some(fraction)),
        None => (number, None),
    };
    is_whole(whole)
        && fraction.is_none_or(|fraction| is_digits(fraction.as_bytes()))
        && exponent.is_none_or(|exponent| {
            exponent.strip_prefix(['+', '-']).is_some_and(|digits| {
                (2..=3).contains(&digits.len()) && is_digits(digits.as_bytes())
            })
        })
}

/// The text form of a float ordinal: the shortest digits closer to the value
/// than to any other float, laid out as PostgreSQL prints a float.
fn float_text(ordinal: i128, double: bool) -> String {
    if ordinal == 0 {
        return "0".to_owned();
    }
    // The ordinal is in the range, so the magnitude fits in the float's bits.
    let magnitude = u64::try_from(ordinal.unsigned_abs()).unwrap_or(u64::MAX);
    let (digits, exponent) = shortest_digits(magnitude, double);
    let fixed = if double { FLOAT8_FIXED } else { FLOAT4_FIXED };
    let text = float_layout(&digits, exponent, fixed);
    if ordinal < 0 {
        format!("-{text}")
    } else {
        text
    }
}

/// The shortest digits closer to a positive magnitude's value than to either
/// neighbouring float, with no zero at either end, and the exponent of the
/// first digit.
///
/// Of two candidates of that length, the closer one wins, and of two as
/// close, the one whose last digit is even: 33539.0625 is 33539.062. A text
/// exactly halfway between two floats reads back as the one with an even
/// magnitude, but PostgreSQL never prints one, so the float4 724435968 is
/// 7.2443597e+08, not 7.24436e+08.
///
/// For each length, `{:.*e}` rounds the value to that many digits, a tie to
/// even. If that text is not inside the value's interval, the only other
/// candidate of that length is the one on the other side of the value.
fn shortest_digits(magnitude: u64, double: bool) -> (String, i32) {
    let (fraction_bits, most_digits) = if double { (52, 17) } else { (23, 9) };
    // An `f32` converts to an `f64` exactly, and rounding prints the same.
    let value = if double {
        f64::from_bits(magnitude)
    } else {
        f64::from(f32::from_bits(u32::try_from(magnitude).unwrap_or(u32::MAX)))
    };
    let (low, high) = halfway_points(magnitude, fraction_bits);
    (0..most_digits)
        .find_map(|precision: i32| {
            let rounded = format!("{value:.*e}", precision.unsigned_abs() as usize);
            let (mantissa, exponent) = rounded.split_once('e')?;
            let count: u64 = mantissa.replace('.', "").parse().ok()?;
            // The candidate is `count` * 10^`power`.
            let power = exponent.parse::<i32>().ok()? - precision;
            [count, count - 1, count + 1].into_iter().find_map(|count| {
                let back = format!("{count}e{power}");
                let reads_back = if double {
                    back.parse::<f64>()
                        .is_ok_and(|back| back.to_bits() == magnitude)
                } else {
                    back.parse::<f32>()
                        .is_ok_and(|back| u64::from(back.to_bits()) == magnitude)
                };
                // Only a candidate that reads back, never 0, can be halfway.
                let fits = reads_back
                    && ![low, high]
                        .iter()
                        .any(|&(odd, two)| equals_binary(count, power, odd, two));
                fits.then(|| {
                    let digits = count.to_string();
                    let length = i32::try_from(digits.len()).unwrap_or(i32::MAX);
                    (digits.trim_end_matches('0').to_owned(), power + length - 1)
                })
            })
        })
        .unwrap_or_default()
}

/// The points halfway from a positive magnitude's value to the float below
/// and the float above, each as an odd number and a power of two:
/// `odd` * 2^`two`.
fn halfway_points(magnitude: u64, fraction_bits: u32) -> ((u64, i32), (u64, i32)) {
    let bias = if fraction_bits == 52 { 1023 } else { 127 };
    let biased = i32::try_from(magnitude >> fraction_bits).unwrap_or(i32::MAX);
    let fraction = magnitude & ((1 << fraction_bits) - 1);
    // The value is `significand` * 2^`two`; a subnormal has exponent field 0
    // and no leading 1, with the same power as exponent field 1.
    let (significand, two) = if biased == 0 {
        (fraction, 1 - bias - fraction_bits.cast_signed())
    } else {
        (
            fraction | 1 << fraction_bits,
            biased - bias - fraction_bits.cast_signed(),
        )
    };
    let high = (2 * significand + 1, two - 1);
    // The first value of a binade is half as far from the float below.
    let low = if fraction == 0 && biased > 1 {
        (4 * significand - 1, two - 2)
    } else {
        (2 * significand - 1, two - 1)
    };
    (low, high)
}

/// Whether `count` * 10^`ten` is exactly `odd` * 2^`two`, for a positive
/// `count` and an odd `odd`.
///
/// `count` * 10^`ten` is `rest` * 5^`ten` * 2^(`ten` + `twos`), where `rest`
/// is `count` without its factors of two. The powers of two must match, and
/// the odd parts too. Neither odd part fits in 64 bits for a large `ten`,
/// so a product that overflows 128 bits cannot be equal.
fn equals_binary(count: u64, ten: i32, odd: u64, two: i32) -> bool {
    let twos = count.trailing_zeros();
    let rest = u128::from(count >> twos);
    let fives = 5_u128.checked_pow(ten.unsigned_abs());
    let (left, right) = if ten >= 0 {
        (
            fives.and_then(|fives| rest.checked_mul(fives)),
            Some(u128::from(odd)),
        )
    } else {
        (
            Some(rest),
            fives.and_then(|fives| u128::from(odd).checked_mul(fives)),
        )
    };
    ten + twos.cast_signed() == two && left.is_some() && left == right
}

/// Lay out digits, the first at 10^`exponent`, as PostgreSQL prints a float:
/// `0.001`, `1500`, `2.5` or `1.5e+20`.
fn float_layout(digits: &str, exponent: i32, fixed: i32) -> String {
    let length = i32::try_from(digits.len()).unwrap_or(i32::MAX);
    if (FLOAT_LOWEST_FIXED..fixed).contains(&exponent) {
        if exponent < 0 {
            let zeros = "0".repeat(exponent.unsigned_abs() as usize - 1);
            return format!("0.{zeros}{digits}");
        }
        if exponent + 1 >= length {
            let zeros = "0".repeat((exponent + 1 - length).unsigned_abs() as usize);
            return format!("{digits}{zeros}");
        }
        let (whole, fraction) = digits.split_at(exponent.unsigned_abs() as usize + 1);
        return format!("{whole}.{fraction}");
    }
    let (first, rest) = digits.split_at(1);
    let point = if rest.is_empty() { "" } else { "." };
    let sign = if exponent < 0 { '-' } else { '+' };
    format!("{first}{point}{rest}e{sign}{:02}", exponent.unsigned_abs())
}

/// The ordinal with exactly `scale` digits after the point, built from its
/// digits: 10^scale does not fit in an `i128` for scales above 38.
fn numeric_text(ordinal: i128, scale: u32) -> String {
    if scale == 0 {
        return ordinal.to_string();
    }
    let scale = scale as usize;
    let digits = format!("{:0>width$}", ordinal.unsigned_abs(), width = scale + 1);
    let (whole, fraction) = digits.split_at(digits.len() - scale);
    let sign = if ordinal < 0 { "-" } else { "" };
    format!("{sign}{whole}.{fraction}")
}

/// A text as an SQL literal, with each quote doubled. Whether a backslash
/// escapes the next character of a plain literal depends on PostgreSQL's
/// `standard_conforming_strings`. In an `E` literal it always does, so a text
/// with a backslash is one, with each backslash doubled.
fn text_literal(text: &str) -> String {
    let quoted = text.replace('\'', "''");
    if quoted.contains('\\') {
        format!("E'{}'", quoted.replace('\\', "\\\\"))
    } else {
        format!("'{quoted}'")
    }
}

/// `-0+(\.0+)?`: a zero with a minus sign.
fn is_negative_zero(text: &str) -> bool {
    let Some(rest) = text.strip_prefix('-') else {
        return false;
    };
    let (whole, fraction) = rest.split_once('.').unwrap_or((rest, "0"));
    [whole, fraction]
        .iter()
        .all(|part| !part.is_empty() && part.bytes().all(|byte| byte == b'0'))
}

/// Quote a value for a message, shortened if it is long.
fn shown(text: &str) -> String {
    if text.chars().count() <= SHOWN_CHARS {
        quoted(text)
    } else {
        let start: String = text.chars().take(SHOWN_CHARS).collect();
        format!("{}...", quoted(&start))
    }
}

/// The characters that Python's `str.isprintable` calls not printable, as of
/// Unicode 17.0, apart from the unassigned ones: the control (Cc) and format
/// (Cf) characters, the separators (Zs, Zl, Zp) other than the space, and the
/// private-use characters (Co). Sorted, as ranges that include both ends.
const NOT_PRINTABLE: [(u32, u32); 29] = [
    (0x0000, 0x001f),
    (0x007f, 0x009f),
    (0x00a0, 0x00a0),
    (0x00ad, 0x00ad),
    (0x0600, 0x0605),
    (0x061c, 0x061c),
    (0x06dd, 0x06dd),
    (0x070f, 0x070f),
    (0x0890, 0x0891),
    (0x08e2, 0x08e2),
    (0x1680, 0x1680),
    (0x180e, 0x180e),
    (0x2000, 0x200f),
    (0x2028, 0x202f),
    (0x205f, 0x2064),
    (0x2066, 0x206f),
    (0x3000, 0x3000),
    (0xe000, 0xf8ff),
    (0xfeff, 0xfeff),
    (0xfff9, 0xfffb),
    (0x110bd, 0x110bd),
    (0x110cd, 0x110cd),
    (0x13430, 0x1343f),
    (0x1bca0, 0x1bca3),
    (0x1d173, 0x1d17a),
    (0xe0001, 0xe0001),
    (0xe0020, 0xe007f),
    (0xf0000, 0xffffd),
    (0x10_0000, 0x10_fffd),
];

/// Whether Python's `str.isprintable` calls a character printable. A
/// character that is not assigned yet counts as printable here, though
/// Python says it is not: which characters are assigned depends on the
/// Unicode version of each Python release.
pub(crate) fn printable(char: char) -> bool {
    let code = u32::from(char);
    NOT_PRINTABLE
        .binary_search_by(|&(low, high)| {
            if high < code {
                std::cmp::Ordering::Less
            } else if low > code {
                std::cmp::Ordering::Greater
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_err()
}

/// Quote text as Python's `repr` does: in single quotes, or in double quotes
/// if it has a single quote and no double one, with backslashes and that
/// quote escaped, and each character that is not [`printable`] as `\t`,
/// `\n`, `\r`, `\xhh`, `\uhhhh` or `\Uhhhhhhhh`.
pub(crate) fn quoted(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(text.len() + 2);
    out.push(quote);
    for char in text.chars() {
        if char == '\\' || char == quote {
            out.push('\\');
            out.push(char);
        } else {
            push_printable(&mut out, char);
        }
    }
    out.push(quote);
    out
}

/// Text on one line, for the report: each character that is not
/// [`printable`], such as a line break or a terminal code, as [`quoted`]
/// escapes it.
pub(crate) fn one_line(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for char in text.chars() {
        push_printable(&mut out, char);
    }
    out
}

/// Add a character to `out`, escaped if it is not [`printable`].
fn push_printable(out: &mut String, char: char) {
    // Writing to a String cannot fail, so the Result is always Ok.
    let _ = match char {
        '\n' => out.write_str("\\n"),
        '\r' => out.write_str("\\r"),
        '\t' => out.write_str("\\t"),
        char if printable(char) => out.write_char(char),
        char => match u32::from(char) {
            code @ ..0x100 => write!(out, "\\x{code:02x}"),
            code @ ..0x1_0000 => write!(out, "\\u{code:04x}"),
            code => write!(out, "\\U{code:08x}"),
        },
    };
}
