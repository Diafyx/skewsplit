//! Read and check the planner input (spec sections 1 and 9), from JSON with
//! [`parse_input`], or in code with [`InputBuilder`].
//!
//! ```
//! use skewsplit::{inputs::parse_input, json};
//!
//! let data = json::parse(
//!     r#"{"column": "id", "type": "int4", "partitions": 2, "null_rows": 0,
//!         "mcv": [{"value": "7", "rows": 40}],
//!         "histogram": {"bounds": ["1", "101"], "rows": 100}}"#,
//! )?;
//! let input = parse_input(&data)?;
//! assert_eq!(input.mcv(), [(7, 40)]);
//! assert_eq!(input.bounds(), [1, 101]);
//! # Ok::<(), Box<dyn std::error::Error>>(())
//! ```

use std::collections::BTreeSet;

use crate::codecs::{Codec, INT64_MAX, codec_for};
use crate::error::{ErrorCode, SpecError};
use crate::json::{Int, Object, Value};

/// The most predicates other than the NULL predicate that a plan may have.
pub const MAX_PARTITIONS: i128 = 10_000;

const REQUIRED: [&str; 6] = [
    "column",
    "type",
    "partitions",
    "null_rows",
    "mcv",
    "histogram",
];
const OPTIONAL: [&str; 3] = ["scale", "collate", "source"];
/// The one collation that predicates can name: the order of a text's bytes.
pub(crate) const BYTE_ORDER: &str = "C";

/// A checked planner input, with values as ordinals. Only [`parse_input`]
/// and [`InputBuilder::build`] make one, so every `PlanInput` has passed the
/// checks of spec section 9.
#[derive(Clone, Debug, PartialEq)]
pub struct PlanInput {
    column: String,
    codec: Codec,
    partitions: i128,
    null_rows: i128,
    mcv: Vec<(i128, i128)>,
    bounds: Vec<i128>,
    histogram_rows: i128,
    source: Value,
    collate: bool,
}

impl PlanInput {
    /// The column name, unquoted.
    #[must_use]
    pub fn column(&self) -> &str {
        &self.column
    }

    /// The codec of the column's type.
    #[must_use]
    pub fn codec(&self) -> &Codec {
        &self.codec
    }

    /// `N`, the most non-NULL predicates the plan may have: 1 to 10000.
    #[must_use]
    pub fn partitions(&self) -> i128 {
        self.partitions
    }

    /// Rows where the column is NULL.
    #[must_use]
    pub fn null_rows(&self) -> i128 {
        self.null_rows
    }

    /// The most common values as `(ordinal, rows)`, sorted by ordinal.
    #[must_use]
    pub fn mcv(&self) -> &[(i128, i128)] {
        &self.mcv
    }

    /// The histogram bounds as ordinals, or none without a histogram.
    #[must_use]
    pub fn bounds(&self) -> &[i128] {
        &self.bounds
    }

    /// The rows the histogram covers, 0 without one.
    #[must_use]
    pub fn histogram_rows(&self) -> i128 {
        self.histogram_rows
    }

    /// The input's `source`, copied to the plan: `null` if it has none.
    #[must_use]
    pub fn source(&self) -> &Value {
        &self.source
    }

    /// Whether the predicates compare the column with `COLLATE "C"`, as a
    /// `text` column whose own collation does not sort by bytes needs.
    #[must_use]
    pub fn collate(&self) -> bool {
        self.collate
    }
}

/// Build a planner input of spec section 1 in code, without writing JSON.
///
/// Values are text in the form of spec section 2, as PostgreSQL prints them,
/// such as `"42"`, `"2026-11-18"` or `"1.50"`. Row counts are unsigned, so a
/// negative count cannot be given. [`build`](Self::build) checks the input
/// as [`parse_input`] checks the same input as JSON, with the same errors.
///
/// ```
/// use skewsplit::{inputs::InputBuilder, planner::plan_input};
///
/// let input = InputBuilder::new("customer_id", "int4", 4)
///     .null_rows(100)
///     .common_value("42", 500)
///     .common_value("7", 60)
///     .histogram(["1", "250", "500", "750", "1000"], 400)
///     .build()?;
/// let plan = plan_input(&input);
/// assert_eq!(plan.total_rows, 1060);
/// // 42 holds more than a partition's share of the rows, so it is on its own.
/// assert!(plan.predicates().contains(&r#""customer_id" = 42"#));
/// # Ok::<(), skewsplit::SpecError>(())
/// ```
#[derive(Clone, Debug, PartialEq)]
#[must_use]
pub struct InputBuilder {
    column: String,
    type_name: String,
    scale: Option<u32>,
    collate: bool,
    partitions: u32,
    null_rows: u64,
    mcv: Vec<(String, u64)>,
    histogram: Option<(Vec<String>, u64)>,
    source: Option<Value>,
}

impl InputBuilder {
    /// An input for `column` of the type `type_name`, such as `int4` or
    /// `numeric`, split into at most `partitions` predicates besides the NULL
    /// predicate. It has no NULL rows, no common values and no histogram
    /// until they are given.
    pub fn new(column: impl Into<String>, type_name: impl Into<String>, partitions: u32) -> Self {
        Self {
            column: column.into(),
            type_name: type_name.into(),
            scale: None,
            collate: false,
            partitions,
            null_rows: 0,
            mcv: Vec::new(),
            histogram: None,
            source: None,
        }
    }

    /// The scale of a `numeric` column: the digits after the point.
    pub fn scale(mut self, scale: u32) -> Self {
        self.scale = Some(scale);
        self
    }

    /// Compare a `text` column with `COLLATE "C"`, for a column whose own
    /// collation does not sort by bytes. The common values and the histogram
    /// must then be in byte order too, so they cannot come from `pg_stats`.
    pub fn collate_c(mut self) -> Self {
        self.collate = true;
        self
    }

    /// Rows where the column is NULL.
    pub fn null_rows(mut self, rows: u64) -> Self {
        self.null_rows = rows;
        self
    }

    /// A common value and its rows. Each call adds one, in any order.
    pub fn common_value(mut self, value: impl Into<String>, rows: u64) -> Self {
        self.mcv.push((value.into(), rows));
        self
    }

    /// An equi-depth histogram: its bounds in order, and the rows of its
    /// buckets, which leave out the common values.
    pub fn histogram<T: Into<String>>(
        mut self,
        bounds: impl IntoIterator<Item = T>,
        rows: u64,
    ) -> Self {
        self.histogram = Some((bounds.into_iter().map(Into::into).collect(), rows));
        self
    }

    /// Where the distribution came from, copied to the plan's `source`. It
    /// is free-form JSON, such as `{"statistics": "pg_stats"}`.
    pub fn source(mut self, source: Value) -> Self {
        self.source = Some(source);
        self
    }

    /// The input as the JSON of spec section 1, in that section's order: what
    /// [`parse_input`] reads, and what the command line reads from a file.
    #[must_use]
    pub fn to_value(&self) -> Value {
        let rows = |rows: u64| Value::from(i128::from(rows));
        let text = |text: &String| Value::from(text.as_str());
        let mut fields = Object::new();
        fields.insert("column", text(&self.column));
        fields.insert("type", text(&self.type_name));
        if let Some(scale) = self.scale {
            fields.insert("scale", Value::from(i128::from(scale)));
        }
        if self.collate {
            fields.insert("collate", Value::from(BYTE_ORDER));
        }
        fields.insert("partitions", Value::from(i128::from(self.partitions)));
        fields.insert("null_rows", rows(self.null_rows));
        let mcv = self.mcv.iter().map(|(value, count)| {
            let mut entry = Object::new();
            entry.insert("value", text(value));
            entry.insert("rows", rows(*count));
            Value::Object(entry)
        });
        fields.insert("mcv", Value::Array(mcv.collect()));
        let histogram = self
            .histogram
            .as_ref()
            .map_or(Value::Null, |(bounds, count)| {
                let mut histogram = Object::new();
                histogram.insert("bounds", Value::Array(bounds.iter().map(text).collect()));
                histogram.insert("rows", rows(*count));
                Value::Object(histogram)
            });
        fields.insert("histogram", histogram);
        if let Some(source) = &self.source {
            fields.insert("source", source.clone());
        }
        Value::Object(fields)
    }

    /// Check the input and convert its values to ordinals.
    ///
    /// # Errors
    ///
    /// As [`parse_input`] for the same input as JSON (spec section 9).
    pub fn build(&self) -> Result<PlanInput, SpecError> {
        parse_input(&self.to_value())
    }
}

/// Check a decoded JSON input and convert its values to ordinals.
///
/// # Errors
///
/// With the code of spec section 9 for the first problem found, in the order
/// the Python core checks them.
pub fn parse_input(data: &Value) -> Result<PlanInput, SpecError> {
    let fields = shape(data)?;
    let text = |key: &str| fields.get(key).and_then(Value::as_str).unwrap_or_default();
    let int = |key: &str| fields.get(key).and_then(Value::as_int);
    let column = text("column");
    if column.is_empty() || column.contains('\0') {
        return Err(fail(
            ErrorCode::InvalidColumn,
            "the column name must not be empty or contain U+0000",
        ));
    }
    let type_name = text("type");
    let codec = codec_for(type_name, scale_of(type_name, int("scale"))?)?;
    let collate = fields.get("collate").and_then(Value::as_str);
    check_collate(type_name, collate)?;
    let partitions = int("partitions").map_or(0, Int::saturating_i128);
    if !(1..=MAX_PARTITIONS).contains(&partitions) {
        return Err(fail(
            ErrorCode::InvalidPartitions,
            format!(
                "partitions is {}; it must be 1 to {MAX_PARTITIONS}",
                int("partitions").map(Int::to_string).unwrap_or_default()
            ),
        ));
    }
    let histogram = fields.get("histogram").and_then(Value::as_object);
    let histogram_rows = histogram.and_then(|h| h.get("rows")).map_or(0, rows_of);
    let mcv = fields
        .get("mcv")
        .and_then(Value::as_array)
        .unwrap_or_default();
    let mcv_rows: Vec<i128> = mcv
        .iter()
        .map(|entry| entry.get("rows").map_or(0, rows_of))
        .collect();
    let null_rows = int("null_rows").map_or(0, Int::saturating_i128);
    if null_rows < 0 || histogram_rows < 0 {
        return Err(fail(
            ErrorCode::InvalidRows,
            "row counts must not be negative",
        ));
    }
    if mcv_rows.iter().any(|&rows| rows < 1) {
        return Err(fail(
            ErrorCode::InvalidRows,
            "every common value needs at least 1 row",
        ));
    }
    // Every count is at least 0 here, so a sum that saturates is too large too.
    let total = mcv_rows
        .iter()
        .fold(null_rows.saturating_add(histogram_rows), |sum, &rows| {
            sum.saturating_add(rows)
        });
    if total > INT64_MAX {
        return Err(fail(
            ErrorCode::InvalidRows,
            format!("the total row count exceeds {INT64_MAX}"),
        ));
    }
    let value_texts: Vec<&str> = mcv
        .iter()
        .filter_map(|entry| entry.get("value").and_then(Value::as_str))
        .collect();
    let bound_texts: Vec<&str> = histogram
        .and_then(|h| h.get("bounds"))
        .and_then(Value::as_array)
        .unwrap_or_default()
        .iter()
        .filter_map(Value::as_str)
        .collect();
    let codec = codec.for_values(value_texts.iter().chain(&bound_texts).copied())?;
    let mut values = Vec::with_capacity(mcv.len());
    for (value, rows) in value_texts.into_iter().zip(mcv_rows) {
        values.push((codec.parse(value)?, rows));
    }
    values.sort_unstable();
    let bounds = bound_texts
        .into_iter()
        .map(|bound| codec.parse(bound))
        .collect::<Result<Vec<_>, _>>()?;
    check_values(&codec, &values, &bounds, histogram.is_some())?;
    Ok(PlanInput {
        column: column.to_owned(),
        codec,
        partitions,
        null_rows,
        mcv: values,
        bounds,
        histogram_rows,
        source: fields.get("source").cloned().unwrap_or(Value::Null),
        collate: collate.is_some(),
    })
}

/// Check the input's `collate`, which only `text` and `bpchar` can have.
fn check_collate(type_name: &str, collate: Option<&str>) -> Result<(), SpecError> {
    let message = match collate {
        Some(_) if !matches!(type_name, "text" | "bpchar") => {
            format!("collate is only for text and bpchar, not {type_name}")
        }
        None | Some(BYTE_ORDER) => return Ok(()),
        Some(_) => format!("collate must be '{BYTE_ORDER}', the order of the bytes"),
    };
    Err(fail(ErrorCode::UnsupportedType, message))
}

/// The scale to give `codec_for`. A scale beyond `i64` is refused here, with
/// the message `codec_for` would give it, since `codec_for` takes an `i64`.
pub(crate) fn scale_of(type_name: &str, scale: Option<&Int>) -> Result<Option<i64>, SpecError> {
    let Some(scale) = scale else {
        return Ok(None);
    };
    match scale.to_i128().and_then(|scale| i64::try_from(scale).ok()) {
        Some(scale) => Ok(Some(scale)),
        None if type_name == "numeric" => Err(fail(
            ErrorCode::UnsupportedType,
            format!("numeric scale {scale} is outside 0 to 1000"),
        )),
        // Any scale gives the same error for another type, which does not name it.
        None => Ok(Some(0)),
    }
}

fn rows_of(value: &Value) -> i128 {
    value.as_int().map_or(0, Int::saturating_i128)
}

fn check_values(
    codec: &Codec,
    mcv: &[(i128, i128)],
    bounds: &[i128],
    has_histogram: bool,
) -> Result<(), SpecError> {
    let text = |ordinal: i128| codec.shown(ordinal);
    if let Some(pair) = mcv.windows(2).find(|pair| pair[0].0 == pair[1].0) {
        return Err(fail(
            ErrorCode::DuplicateValue,
            format!("{} appears more than once in mcv", text(pair[0].0)),
        ));
    }
    if has_histogram && bounds.len() < 2 {
        return Err(fail(
            ErrorCode::InvalidHistogram,
            "a histogram needs at least 2 bounds",
        ));
    }
    if let Some(pair) = bounds.windows(2).find(|pair| pair[0] > pair[1]) {
        return Err(fail(
            ErrorCode::InvalidHistogram,
            format!(
                "bounds {} and {} are out of order",
                text(pair[0]),
                text(pair[1])
            ),
        ));
    }
    let values: BTreeSet<i128> = mcv.iter().map(|&(value, _)| value).collect();
    if let Some(&common) = bounds.iter().filter(|bound| values.contains(bound)).min() {
        return Err(fail(
            ErrorCode::InvalidHistogram,
            format!("the bound {} is also a common value", text(common)),
        ));
    }
    Ok(())
}

/// Check the JSON shape of section 1: the keys, and the JSON type of every
/// value. Return the input's object.
fn shape(data: &Value) -> Result<&Object, SpecError> {
    let Some(fields) = data.as_object() else {
        return Err(invalid_input("the input must be a JSON object"));
    };
    keys(fields, &REQUIRED, &OPTIONAL, "the input")?;
    expect(fields, "column", Kind::String)?;
    expect(fields, "type", Kind::String)?;
    expect(fields, "partitions", Kind::Integer)?;
    expect(fields, "null_rows", Kind::Integer)?;
    if fields.contains_key("scale") {
        expect(fields, "scale", Kind::Integer)?;
    }
    if fields.contains_key("collate") {
        expect(fields, "collate", Kind::String)?;
    }
    let Some(mcv) = fields.get("mcv").and_then(Value::as_array) else {
        return Err(invalid_input("mcv must be a list"));
    };
    for entry in mcv {
        let Some(entry) = entry.as_object() else {
            return Err(invalid_input("each mcv entry must be an object"));
        };
        keys(entry, &["value", "rows"], &[], "an mcv entry")?;
        expect(entry, "value", Kind::String)?;
        expect(entry, "rows", Kind::Integer)?;
    }
    match fields.get("histogram") {
        Some(Value::Object(histogram)) => {
            keys(histogram, &["bounds", "rows"], &[], "the histogram")?;
            let bounds = histogram.get("bounds").and_then(Value::as_array);
            if !bounds.is_some_and(|bounds| bounds.iter().all(|bound| bound.as_str().is_some())) {
                return Err(invalid_input("histogram bounds must be a list of strings"));
            }
            expect(histogram, "rows", Kind::Integer)?;
        }
        Some(Value::Null) => {}
        _ => return Err(invalid_input("histogram must be an object or null")),
    }
    Ok(fields)
}

/// Check that `object` has every required key and no key outside the two
/// lists, naming `what` in the message.
pub(crate) fn keys(
    object: &Object,
    required: &[&str],
    optional: &[&str],
    what: &str,
) -> Result<(), SpecError> {
    let missing = format!("{what} is missing");
    let unknown = format!("{what} has unknown fields");
    keys_with(object, required, optional, [&missing, &unknown])
}

/// [`keys`], with the start of each message given, such as `the statistics
/// are missing` and `the statistics have unknown fields`.
pub(crate) fn keys_with(
    object: &Object,
    required: &[&str],
    optional: &[&str],
    [missing_start, unknown_start]: [&str; 2],
) -> Result<(), SpecError> {
    let missing: Vec<&str> = required
        .iter()
        .copied()
        .filter(|key| !object.contains_key(key))
        .collect();
    if !missing.is_empty() {
        return Err(invalid_input(format!(
            "{missing_start} {}",
            missing.join(", ")
        )));
    }
    let mut unknown: Vec<&str> = object
        .keys()
        .filter(|key| !required.contains(key) && !optional.contains(key))
        .collect();
    // Byte order is code point order for UTF-8, as Python sorts strings.
    unknown.sort_unstable();
    if !unknown.is_empty() {
        return Err(invalid_input(format!(
            "{unknown_start}: {}",
            unknown.join(", ")
        )));
    }
    Ok(())
}

/// The JSON type a field must have.
#[derive(Clone, Copy)]
pub(crate) enum Kind {
    String,
    Integer,
}

/// Check that the field `key` has the JSON type `kind`.
pub(crate) fn expect(object: &Object, key: &str, kind: Kind) -> Result<(), SpecError> {
    let value = object.get(key);
    let (ok, name) = match kind {
        Kind::String => (value.and_then(Value::as_str).is_some(), "string"),
        Kind::Integer => (value.and_then(Value::as_int).is_some(), "integer"),
    };
    if ok {
        Ok(())
    } else {
        Err(invalid_input(format!("{key} must be a JSON {name}")))
    }
}

pub(crate) fn invalid_input(message: impl Into<String>) -> SpecError {
    fail(ErrorCode::InvalidInput, message)
}

fn fail(code: ErrorCode, message: impl Into<String>) -> SpecError {
    SpecError::new(code, message)
}
