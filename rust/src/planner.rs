//! Plan balanced range predicates from a column's distribution (spec
//! sections 3 to 8).
//!
//! ```
//! use skewsplit::{json, planner::plan};
//!
//! let data = json::parse(
//!     r#"{"column": "id", "type": "int4", "partitions": 2, "null_rows": 0,
//!         "mcv": [], "histogram": {"bounds": ["1", "101"], "rows": 100}}"#,
//! )?;
//! let result = plan(&data)?;
//! assert_eq!(result.predicates(), [r#""id" IS NULL"#, r#""id" < 51"#, r#""id" >= 51"#]);
//! # Ok::<(), Box<dyn std::error::Error>>(())
//! ```

use std::cmp::Ordering;
use std::collections::{BTreeSet, BinaryHeap};

use crate::codecs::Codec;
use crate::error::SpecError;
use crate::inputs::{BYTE_ORDER, PlanInput, parse_input};
use crate::json::Value;
use crate::plan::{Bound, Kind, Op, Plan, PlanWarning, Predicate, WarningCode};

/// Check a decoded JSON input and plan it.
///
/// # Errors
///
/// If the input is invalid (spec section 9).
pub fn plan(data: &Value) -> Result<Plan, SpecError> {
    Ok(plan_input(&parse_input(data)?))
}

/// Plan a checked input.
#[must_use]
pub fn plan_input(input: &PlanInput) -> Plan {
    let n = input.partitions();
    let non_null: i128 =
        input.mcv().iter().map(|&(_, rows)| rows).sum::<i128>() + input.histogram_rows();
    let total = input.null_rows() + non_null;
    let codec = input.codec();

    // 4.1: candidates hold at least one partition's share; the largest
    // (N - 1) / 2, smallest ordinal first on equal rows, are isolated.
    let mut candidates: Vec<(i128, i128)> = input
        .mcv()
        .iter()
        .copied()
        .filter(|&(_, rows)| rows * n >= non_null)
        .collect();
    candidates.sort_by_key(|&(value, rows)| (std::cmp::Reverse(rows), value));
    let isolated = usize::try_from((n - 1) / 2)
        .unwrap_or(usize::MAX)
        .min(candidates.len());
    let mut not_isolated = candidates.split_off(isolated);
    let mut dominant = candidates;
    dominant.sort_unstable();
    not_isolated.sort_unstable();
    let g = Estimate::new(input, &dominant);

    // 4.2: segments between the dominant values share the N - D ranges.
    let limits: Vec<Option<i128>> = std::iter::once(None)
        .chain(dominant.iter().map(|&(value, _)| Some(value)))
        .chain(std::iter::once(None))
        .collect();
    let segments: Vec<Segment> = limits
        .windows(2)
        .map(|pair| Segment::new(&g, pair[0], pair[1]))
        .collect();
    let ranges = n - i128::try_from(dominant.len()).unwrap_or(i128::MAX);
    let sizes: Vec<i128> = segments.iter().map(|segment| segment.rows).collect();
    let counts = allocate(&sizes, ranges);

    let quoted = format!("\"{}\"", input.column().replace('"', "\"\""));
    // Each comparison names the collation; IS NULL does not depend on one.
    let compared = if input.collate() {
        format!("{quoted} COLLATE \"{BYTE_ORDER}\"")
    } else {
        quoted.clone()
    };
    // The ordinals are all in range, so their text and literals cannot fail.
    let text = |ordinal: i128| codec.text(ordinal).unwrap_or_default();
    let literal = |ordinal: i128| codec.literal(ordinal).unwrap_or_default();
    let mut predicates = vec![Predicate {
        kind: Kind::Null,
        sql: format!("{quoted} IS NULL"),
        estimated_rows: input.null_rows(),
    }];
    for (j, segment) in segments.iter().enumerate() {
        predicates.extend(ranges_of(
            &g,
            codec,
            [&quoted, &compared],
            segment,
            counts[j],
        ));
        if let Some(&(value, rows)) = dominant.get(j) {
            predicates.push(Predicate {
                kind: Kind::Value(text(value)),
                sql: format!("{compared} = {}", literal(value)),
                estimated_rows: rows,
            });
        }
    }

    let planned = i128::try_from(predicates.len()).unwrap_or(i128::MAX) - 1;
    let warnings = warnings(input, &dominant, &not_isolated, planned, total);
    let largest = predicates
        .iter()
        .map(|predicate| predicate.estimated_rows)
        .max()
        .unwrap_or_default();
    let skew_milli = (total != 0).then(|| (2 * largest * n * 1000 + total) / (2 * total));
    Plan {
        column: input.column().to_owned(),
        type_name: codec.type_name().to_owned(),
        scale: codec.scale(),
        requested_partitions: n,
        null_rows: input.null_rows(),
        total_rows: total,
        parts: predicates,
        skew_milli,
        warnings,
        source: input.source().clone(),
    }
}

/// The range predicates of a segment that has `count` ranges, in value order.
/// The first starts just above the segment's lower limit, and each other at a
/// split point (4.3 and section 5). `quoted` is the column's name, and
/// `compared` the same with the collation of the comparisons, if it has one.
fn ranges_of(
    g: &Estimate,
    codec: &Codec,
    [quoted, compared]: [&str; 2],
    segment: &Segment,
    count: i128,
) -> Vec<Predicate> {
    // The ordinals are all in range, so their text and literals cannot fail.
    let text = |ordinal: i128| codec.text(ordinal).unwrap_or_default();
    let literal = |ordinal: i128| codec.literal(ordinal).unwrap_or_default();
    let mut cuts = vec![segment.lower];
    cuts.extend(split_points(g, codec, segment, count).into_iter().map(Some));
    cuts.push(segment.upper);
    let mut predicates = Vec::with_capacity(cuts.len() - 1);
    for (k, pair) in cuts.windows(2).enumerate() {
        let (start, end) = (pair[0], pair[1]);
        let lower = start.map(|start| Bound {
            op: if k == 0 { Op::Above } else { Op::AtLeast },
            value: text(start),
        });
        let upper = end.map(|end| Bound {
            op: Op::Below,
            value: text(end),
        });
        let parts: Vec<String> = [(&lower, start), (&upper, end)]
            .into_iter()
            .filter_map(|(bound, ordinal)| {
                Some(format!(
                    "{compared} {} {}",
                    bound.as_ref()?.op.as_str(),
                    literal(ordinal?)
                ))
            })
            .collect();
        let sql = if parts.is_empty() {
            format!("{quoted} IS NOT NULL")
        } else {
            parts.join(" AND ")
        };
        let rows = g.at(end, true) - g.at(start, false);
        predicates.push(Predicate {
            kind: Kind::Range { lower, upper },
            sql,
            estimated_rows: rows,
        });
    }
    predicates
}

/// The estimate model `G` of spec section 3, without the dominant values.
///
/// `below(x)` is the number of rows that are not NULL, not a dominant value,
/// and lie below `x`. It takes O(log n) time: prefix sums over the common
/// values and the buckets, and a binary search for `x`.
struct Estimate<'a> {
    values: Vec<i128>,
    value_rows: Vec<i128>,
    bounds: &'a [i128],
    bucket_rows: Vec<i128>,
    top: i128,
}

impl<'a> Estimate<'a> {
    /// The model for an input whose `dominant` values are left out.
    fn new(input: &'a PlanInput, dominant: &[(i128, i128)]) -> Self {
        let dominant: BTreeSet<i128> = dominant.iter().map(|&(value, _)| value).collect();
        let rest = input
            .mcv()
            .iter()
            .filter(|(value, _)| !dominant.contains(value));
        let values: Vec<i128> = rest.clone().map(|&(value, _)| value).collect();
        let value_rows: Vec<i128> = std::iter::once(0)
            .chain(rest.scan(0, |sum, &(_, rows)| {
                *sum += rows;
                Some(*sum)
            }))
            .collect();
        let bounds = input.bounds();
        let buckets = i128::try_from(bounds.len().saturating_sub(1)).unwrap_or(i128::MAX);
        let h = input.histogram_rows();
        // Bucket i (1 to m) holds i*H/m - (i-1)*H/m rows, so the first i hold i*H/m.
        let bucket_rows: Vec<i128> = if buckets == 0 {
            vec![0]
        } else {
            (0..=buckets).map(|i| i * h / buckets).collect()
        };
        let top = value_rows.last().copied().unwrap_or_default()
            + bucket_rows.last().copied().unwrap_or_default();
        Self {
            values,
            value_rows,
            bounds,
            bucket_rows,
            top,
        }
    }

    /// `G(x)`.
    fn below(&self, x: i128) -> i128 {
        let values = self.value_rows[self.values.partition_point(|&value| value < x)];
        values + self.histogram_below(x)
    }

    fn histogram_below(&self, x: i128) -> i128 {
        let (bounds, cumulative) = (self.bounds, &self.bucket_rows);
        // Bounds before index p are below x, so buckets 1 to p - 1 lie wholly
        // below it. Bucket p ends at bounds[p]: whole if that bound is x (as
        // lo < hi = x), otherwise lo < x < hi and the rows below x are
        // interpolated.
        let p = bounds.partition_point(|&bound| bound < x);
        if p == 0 {
            return 0;
        }
        if p == bounds.len() {
            return cumulative[cumulative.len() - 1];
        }
        let rows = cumulative[p] - cumulative[p - 1];
        let (low, high) = (bounds[p - 1], bounds[p]);
        // low < x < high, so both differences are above 0. Each fits in a
        // u128 for any two i128 ordinals.
        let partial = if high == x {
            rows
        } else {
            scaled(rows, x.abs_diff(low), high.abs_diff(low))
        };
        cumulative[p - 1] + partial
    }

    /// `G` at a segment limit, where `None` is -∞ or, if `upper`, +∞.
    fn at(&self, limit: Option<i128>, upper: bool) -> i128 {
        match limit {
            None if upper => self.top,
            None => 0,
            Some(limit) => self.below(limit),
        }
    }
}

/// The ordinals between two neighbouring limits, both excluded (4.2).
///
/// `lower` is a dominant value or `None` for -∞; `upper` a dominant value or
/// `None` for +∞. `base` and `top` are `G` at the two limits.
struct Segment {
    lower: Option<i128>,
    upper: Option<i128>,
    base: i128,
    top: i128,
    rows: i128,
}

impl Segment {
    fn new(g: &Estimate, lower: Option<i128>, upper: Option<i128>) -> Self {
        let base = g.at(lower, false);
        let top = g.at(upper, true);
        Self {
            lower,
            upper,
            base,
            top,
            rows: top - base,
        }
    }
}

/// A segment's share in the allocation of 4.2: its rows per range, compared
/// exactly as a fraction, and on a tie the lowest segment first.
#[derive(PartialEq, Eq)]
struct Share {
    rows: i128,
    ranges: i128,
    segment: usize,
}

impl Ord for Share {
    fn cmp(&self, other: &Self) -> Ordering {
        // a / b against c / d is a * d against c * b; rows are below 2^63 and
        // ranges at most 10000, so the products fit.
        (self.rows * other.ranges)
            .cmp(&(other.rows * self.ranges))
            .then_with(|| other.segment.cmp(&self.segment))
    }
}

impl PartialOrd for Share {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// Give each segment one range, then each extra range to the largest share (4.2).
fn allocate(sizes: &[i128], ranges: i128) -> Vec<i128> {
    let mut counts = vec![1; sizes.len()];
    let mut heap: BinaryHeap<Share> = sizes
        .iter()
        .enumerate()
        .map(|(segment, &rows)| Share {
            rows,
            ranges: 1,
            segment,
        })
        .collect();
    let extra = ranges - i128::try_from(sizes.len()).unwrap_or(i128::MAX);
    for _ in 0..extra {
        let Some(largest) = heap.pop() else { break };
        let j = largest.segment;
        counts[j] += 1;
        heap.push(Share {
            rows: sizes[j],
            ranges: counts[j],
            segment: j,
        });
    }
    counts
}

/// `floor(rows * part / whole)`, for `part < whole` and `rows` below 2^63:
/// the rows of a bucket below a point (spec section 3).
///
/// For the types of spec section 2 other than `uuid`, an ordinal difference is
/// below 2^64, so the product fits in a `u128`. Ordinals across all of `i128`
/// have differences up to 2^128 - 1, and then the product needs up to 191
/// bits, so it is divided in two parts: the high 128 bits, then the low 64
/// bits one at a time, as long division on paper does with digits.
fn scaled(rows: i128, part: u128, whole: u128) -> i128 {
    // Row counts are below 2^63 (spec section 1), so the conversion holds.
    let rows = u64::try_from(rows).unwrap_or_default();
    if let Some(product) = u128::from(rows).checked_mul(part) {
        return i128::try_from(product / whole).unwrap_or_default();
    }
    // rows * part = high * 2^64 + low, with high below 2^127 + 2^63. Only
    // the low 64 bits of `low` are read below.
    let low = u128::from(rows) * (part & u128::from(u64::MAX));
    let high = u128::from(rows) * (part >> 64) + (low >> 64);
    // The quotient is below rows, so below 2^63, and high is below whole:
    // each step's remainder is below whole, and the quotient gains one bit.
    let mut remainder = high;
    let mut quotient: u64 = 0;
    for bit in (0..64).rev() {
        // Shifting left can push the remainder past 2^128; the bit pushed
        // out says so, and then the remainder is above whole.
        // The shifted values end in a 0 bit, so `+` sets it: written as `+`,
        // not `|`, as `|` and `^` would be the same here and no test could
        // tell a mutant apart.
        let carried = remainder >> 127 == 1;
        remainder = (remainder << 1) + ((low >> bit) & 1);
        quotient <<= 1;
        if carried || remainder >= whole {
            remainder = remainder.wrapping_sub(whole);
            quotient += 1;
        }
    }
    i128::from(quotient)
}

/// The smallest `x` from `lo` to `hi` for which `reaches(x)` holds, or
/// `None` if `reaches(hi)` does not. `reaches` never turns false as `x`
/// grows. The midpoint is `lo + (hi - lo) / 2`, rounded down, whose parts
/// never overflow, where `(lo + hi) / 2` would for ordinals near the limits
/// of `i128`.
fn smallest(mut lo: i128, mut hi: i128, reaches: impl Fn(i128) -> bool) -> Option<i128> {
    if !reaches(hi) {
        return None;
    }
    while lo < hi {
        // hi - lo fits in a u128, and the midpoint is at most hi.
        let mid = lo.saturating_add_unsigned(hi.abs_diff(lo) / 2);
        if reaches(mid) {
            hi = mid;
        } else {
            lo = mid + 1;
        }
    }
    Some(lo)
}

/// The split points of a segment that has `count` ranges (4.3).
fn split_points(g: &Estimate, codec: &Codec, segment: &Segment, count: i128) -> Vec<i128> {
    let (lower, base, top) = (segment.lower, segment.base, segment.top);
    let max_ordinal = codec.max_ordinal();
    // Only a segment with rows has targets, and then some ordinal above
    // `lower` holds them, so `lower` is below MAX and `first` at most MAX.
    // Saturating keeps `lower + 1` from overflowing for a segment above a
    // dominant value at the largest i128, which has no targets. G leaves out
    // the dominant value at `lower`, so G(lower) - base is 0, and a search
    // that started at `lower` would find the same x_hi.
    let first = lower.map_or(codec.min_ordinal(), |lower| lower.saturating_add(1));
    let mut points = Vec::new();
    let mut previous = base;
    for q in 1..count {
        let target = q * segment.rows / count;
        if target == 0 {
            continue;
        }
        // x_hi: the smallest ordinal from `first` with G(x) - G(L) >= target.
        // It is at most MAX + 1, as the segment holds more than `target` rows,
        // and `None` stands for MAX + 1, which an i128 cannot hold when MAX
        // is the largest i128. Then x_lo is MAX.
        let x_hi = smallest(first, max_ordinal, |x| g.below(x) - base >= target);
        // x_hi - 1 cannot overflow: x_hi is at least `lower` + 1, or, when
        // `lower` is -inf, above MIN, as G(MIN) is 0 and the target is not.
        let x_lo = x_hi.map_or(max_ordinal, |x_hi| x_hi - 1);
        let mut options = Vec::with_capacity(2);
        if let Some(x_hi) = x_hi {
            options.push((g.below(x_hi) - base - target, x_hi));
        }
        // With `>=`, x_lo could be `lower` when x_hi is `first`. That point
        // adds nothing, as its G is `base`, and a later target, at least half
        // of G(first) - base, picks `first`: the same points (an equivalent
        // mutant, rust/.cargo/mutants.toml).
        if lower.is_none_or(|lower| x_lo > lower) {
            options.push((target - (g.below(x_lo) - base), x_lo));
        }
        // Nearer to the target wins; on a tie, x_hi, which is listed first.
        // There is always an option: without x_hi, x_lo is MAX, which is
        // above `lower`. So the fallback of `map_or` is never used.
        let point = options
            .iter()
            .min_by_key(|&&(distance, _)| distance)
            .map_or(max_ordinal, |&(_, point)| point);
        let rows = g.below(point);
        if previous < rows && rows < top {
            points.push(point);
            previous = rows;
        }
    }
    points
}

/// The warnings of spec section 8, in its order.
fn warnings(
    input: &PlanInput,
    dominant: &[(i128, i128)],
    not_isolated: &[(i128, i128)],
    planned: i128,
    total: i128,
) -> Vec<PlanWarning> {
    let codec = input.codec();
    let text = |ordinal: i128| codec.text(ordinal).unwrap_or_default();
    let n = input.partitions();
    let mut warnings: Vec<PlanWarning> = dominant
        .iter()
        .map(|&(value, rows)| PlanWarning {
            value: Some(text(value)),
            rows: Some(rows),
            ..PlanWarning::new(
                WarningCode::DominantValue,
                format!(
                    "{} holds {rows} rows, at least one partition's share; it cannot be split further on this column",
                    codec.shown(value)
                ),
            )
        })
        .collect();
    warnings.extend(not_isolated.iter().map(|&(value, rows)| PlanWarning {
        value: Some(text(value)),
        rows: Some(rows),
        ..PlanWarning::new(
            WarningCode::DominantValueNotIsolated,
            format!(
                "{} holds {rows} rows, at least one partition's share, but {n} partitions are too few to give it its own predicate",
                codec.shown(value)
            ),
        )
    }));
    if planned < n {
        warnings.push(PlanWarning {
            requested: Some(n),
            planned: Some(planned),
            ..PlanWarning::new(
                WarningCode::FewerPartitions,
                format!(
                    "planned {planned} of the {n} requested partitions: the column has too few distinct values, or too many rows at single values"
                ),
            )
        });
    }
    if input.null_rows() * n > total {
        warnings.push(PlanWarning {
            rows: Some(input.null_rows()),
            ..PlanWarning::new(
                WarningCode::NullsExceedShare,
                format!(
                    "{} NULL rows are more than one partition's share",
                    input.null_rows()
                ),
            )
        });
    }
    if total == 0 {
        warnings.push(PlanWarning::new(
            WarningCode::NoRows,
            "the statistics show no rows; the plan still reads rows added later",
        ));
    }
    warnings
}

#[cfg(test)]
mod tests {
    // The private parts of the planner, with the cases of the Python core's
    // tests of Estimate and _allocate.
    use std::cmp::Ordering;

    use super::{Estimate, Share, allocate, scaled, smallest};
    use crate::decimal::Natural;
    use crate::inputs::parse_input;
    use crate::json;

    fn input(bounds: Option<&str>, rows: i128, mcv: &str) -> crate::inputs::PlanInput {
        let histogram = bounds.map_or("null".to_owned(), |bounds| {
            format!(r#"{{"bounds": {bounds}, "rows": {rows}}}"#)
        });
        let text = format!(
            r#"{{"column": "c", "type": "int4", "partitions": 4, "null_rows": 0, "mcv": {mcv}, "histogram": {histogram}}}"#
        );
        parse_input(&json::parse(&text).unwrap()).unwrap()
    }

    // Section 3: G, the rows below x.
    #[test]
    fn estimate() {
        // The bounds, the histogram rows, the common values, and G at some points.
        type Case<'a> = (Option<&'a str>, i128, &'a str, &'a [(i128, i128)]);
        let cases: [Case; 5] = [
            (
                Some(r#"["1", "10", "20", "1000000"]"#),
                900,
                "[]",
                &[
                    (8, 233),
                    (7, 200),
                    (1, 0),
                    (0, 0),
                    (10, 300),
                    (10_000_000, 900),
                ],
            ),
            (
                Some(r#"["1", "10", "20", "1000000"]"#),
                1000,
                "[]",
                &[(10, 333), (20, 666), (1_000_000, 1000)],
            ),
            (
                Some(r#"["1", "5", "5", "5", "100"]"#),
                400,
                "[]",
                &[(4, 75), (5, 100), (6, 301), (100, 400)],
            ),
            (Some(r#"["5", "5"]"#), 10, "[]", &[(5, 0), (6, 10)]),
            (
                None,
                0,
                r#"[{"value": "3", "rows": 4}, {"value": "9", "rows": 6}]"#,
                &[(3, 0), (4, 4), (9, 4), (10, 10)],
            ),
        ];
        for (bounds, rows, mcv, points) in cases {
            let input = input(bounds, rows, mcv);
            let g = Estimate::new(&input, &[]);
            for &(x, below) in points {
                assert_eq!(g.below(x), below, "G({x})");
            }
            let all: i128 = input.mcv().iter().map(|&(_, rows)| rows).sum::<i128>() + rows;
            assert_eq!((g.at(None, false), g.at(None, true)), (0, all));
        }
    }

    #[test]
    fn estimate_leaves_out_dominant_values() {
        let input = input(
            None,
            0,
            r#"[{"value": "3", "rows": 4}, {"value": "9", "rows": 6}]"#,
        );
        let g = Estimate::new(&input, &[(3, 4)]);
        assert_eq!((g.below(10), g.at(None, true)), (6, 6));
    }

    // Section 4.2: sharing the ranges among segments.
    #[test]
    fn allocate_gives_each_extra_range_to_the_largest_share() {
        let cases: [(&[i128], i128, &[i128]); 6] = [
            (&[0, 88, 212], 4, &[1, 1, 2]),
            (&[0, 0], 3, &[2, 1]),
            (&[100, 60], 4, &[2, 2]),
            (&[100, 60], 5, &[3, 2]),
            (&[7], 1, &[1]),
            // After 100 gets a second range, both shares are 50: the lower segment wins.
            (&[50, 100], 4, &[2, 2]),
        ];
        for (sizes, ranges, counts) in cases {
            assert_eq!(allocate(sizes, ranges), counts, "{sizes:?} {ranges}");
        }
    }

    #[test]
    fn a_share_is_its_rows_per_range_compared_exactly() {
        let share = |rows, ranges, segment| Share {
            rows,
            ranges,
            segment,
        };
        for ((a, b), order) in [
            // 60 / 1 against 100 / 2, both ways.
            ((share(60, 1, 0), share(100, 2, 1)), Ordering::Greater),
            ((share(100, 2, 1), share(60, 1, 0)), Ordering::Less),
            // 1 / 3 is above 333333333 / 1000000000.
            (
                (share(1, 3, 0), share(333_333_333, 1_000_000_000, 1)),
                Ordering::Greater,
            ),
            // On a tie, the lower segment comes first, as the largest.
            ((share(50, 1, 0), share(100, 2, 1)), Ordering::Greater),
            ((share(100, 2, 1), share(50, 1, 0)), Ordering::Less),
        ] {
            assert_eq!(
                a.cmp(&b),
                order,
                "{} / {} against {} / {}",
                a.rows,
                a.ranges,
                b.rows,
                b.ranges
            );
        }
    }

    fn natural(value: u128) -> Natural {
        Natural::from_digits(&value.to_string())
    }

    /// Check that `q` is `floor(rows * part / whole)` with exact arithmetic:
    /// `q * whole <= rows * part < (q + 1) * whole`.
    fn check_scaled(rows: u64, part: u128, whole: u128) {
        let q = scaled(i128::from(rows), part, whole);
        let q = u64::try_from(q).unwrap();
        let product = natural(part).mul_small(rows);
        let below = natural(whole).mul_small(q);
        let above = natural(whole).mul_small(q + 1);
        assert!(
            below <= product,
            "{rows} * {part} / {whole} = {q}: too large"
        );
        assert!(
            product < above,
            "{rows} * {part} / {whole} = {q}: too small"
        );
    }

    /// A pseudo-random sequence (xorshift), so the cases are the same on
    /// every run.
    fn next(state: &mut u128) -> u128 {
        *state ^= *state << 13;
        *state ^= *state >> 7;
        *state ^= *state << 17;
        *state
    }

    #[test]
    fn scaled_is_the_floor_of_the_exact_quotient() {
        let rows = [0, 1, 2, 3, 1000, 1 << 31, (1 << 62) + 1, (1 << 63) - 1];
        let wholes = [
            1,
            2,
            3,
            u128::from(u64::MAX),
            1 << 64,
            (1 << 64) + 1,
            1 << 100,
            (1 << 127) - 1,
            1 << 127,
            u128::MAX - 1,
            u128::MAX,
        ];
        for &whole in &wholes {
            let parts = [
                0,
                1,
                whole / 3,
                whole / 2,
                whole.saturating_sub(2),
                whole - 1,
            ];
            for part in parts.into_iter().filter(|&part| part < whole) {
                for rows in rows {
                    check_scaled(rows, part, whole);
                }
            }
        }
        // Random cases, with numbers of every size: each is shifted right
        // by a random number of bits.
        let mut state = 0x2545_f491_4f6c_dd1d;
        for _ in 0..20_000 {
            let rows = u64::try_from(next(&mut state) >> 65 >> (next(&mut state) % 64)).unwrap();
            let whole = (next(&mut state) >> (next(&mut state) % 128)).max(1);
            let part = next(&mut state) % whole;
            check_scaled(rows, part, whole);
        }
    }

    #[test]
    fn scaled_matches_the_product_that_fits() {
        // Rows of a bucket below a point, as the other types give them:
        // 300 * 7 / 9 = 233, the example of spec section 3.
        assert_eq!(scaled(300, 7, 9), 233);
        // A product above 2^128 takes the long division.
        assert_eq!(scaled(1 << 62, 1 << 100, 1 << 101), 1 << 61);
        assert_eq!(
            scaled((1 << 63) - 1, u128::MAX - 1, u128::MAX),
            (1 << 63) - 2
        );
    }

    #[test]
    fn smallest_finds_the_first_point_that_reaches_across_all_of_i128() {
        let (min, max) = (i128::MIN, i128::MAX);
        for threshold in [min, min + 1, -3, -2, -1, 0, 1, 2, max - 1, max] {
            assert_eq!(smallest(min, max, |x| x >= threshold), Some(threshold));
            assert_eq!(
                smallest(threshold, max, |x| x >= threshold),
                Some(threshold)
            );
            assert_eq!(
                smallest(min, threshold, |x| x >= threshold),
                Some(threshold)
            );
        }
        assert_eq!(smallest(min, max, |_| false), None);
        assert_eq!(smallest(min, max - 1, |x| x == max), None);
        assert_eq!(smallest(min, max, |_| true), Some(min));
        // The midpoint rounds down, also below 0: from -3 to -2 it is -3.
        assert_eq!(smallest(-3, -2, |x| x >= -2), Some(-2));
        assert_eq!(smallest(5, 5, |x| x >= 5), Some(5));
    }
}
