# skewsplit behaviour spec

Spec version: **1.6**

This is the contract every skewsplit implementation follows. Given the same
input, every implementation produces the same output, byte for byte in each
value. The golden fixtures in `spec/fixtures/` check this. Why the algorithm
looks the way it does is in
[ADR 0002](../docs/adr/0002-split-algorithm.md).

The planner turns a summary of one column's distribution into SQL predicates,
one per Spark partition, for the `predicates` argument of Spark's JDBC reader.
It never talks to a database. Adapters, such as the PostgreSQL one, build the
input from database statistics.

Contents:

1. [Input](#1-input)
2. [Types and ordinals](#2-types-and-ordinals)
3. [The estimate model](#3-the-estimate-model)
4. [Planning](#4-planning)
5. [Predicates](#5-predicates)
6. [Every row exactly once](#6-every-row-exactly-once)
7. [Skew score](#7-skew-score)
8. [Warnings](#8-warnings)
9. [Errors](#9-errors)
10. [Output](#10-output)
11. [Versioning](#11-versioning)
12. [PostgreSQL array text](#12-postgresql-array-text)
13. [Statistics from PostgreSQL](#13-statistics-from-postgresql)
14. [Distribution from a sample](#14-distribution-from-a-sample)
15. [Exact quantiles](#15-exact-quantiles)
16. [Hash predicates](#16-hash-predicates)
17. [Choosing a strategy](#17-choosing-a-strategy)
18. [Filtered reads](#18-filtered-reads)

In this document, `/` on integers is floor division, and every division is of
a non-negative number by a positive one. No step uses floating point, apart
from one fraction in section 15 that selects a position.

## 1. Input

The input is one JSON object:

```json
{
  "column": "customer_id",
  "type": "int4",
  "partitions": 4,
  "null_rows": 100,
  "mcv": [
    {"value": "7", "rows": 60},
    {"value": "42", "rows": 500}
  ],
  "histogram": {"bounds": ["1", "250", "500", "750", "1000"], "rows": 400}
}
```

| Field | Meaning |
|-------|---------|
| `column` | The column name, unquoted. Not empty, and without the character U+0000 |
| `type` | One of the types in [section 2](#2-types-and-ordinals) |
| `scale` | Optional, for `numeric` only: the column's declared scale, 0 to 1000. Without it, the column has no declared scale ([section 2](#2-types-and-ordinals)) |
| `collate` | Optional, for `text` and `bpchar` only, and then always `"C"`: the predicates compare the column with `COLLATE "C"` ([section 5](#5-predicates)). Needed for a column whose collation does not sort by bytes |
| `partitions` | `N`, the most predicates the plan may have besides the NULL predicate. 1 to 10000 |
| `null_rows` | Rows where the column is NULL. At least 0 |
| `mcv` | The most common values, each with its row count (at least 1). Values are distinct; the order does not matter. May be empty |
| `histogram` | Either `null`, or the bounds of an equi-depth histogram over the rows not in `mcv`, and how many rows it covers (at least 0) |
| `source` | Optional. Any JSON value, copied to the output unchanged. Adapters use it to say where the estimate came from |

Values are strings in the type's text form, never JSON numbers, so that 64-bit
values survive every JSON parser.

The histogram has at least 2 bounds, in non-decreasing order. Equal
neighbouring bounds are allowed. No bound may equal a value in `mcv`; in
PostgreSQL's `pg_stats`, the most common values are left out of the
histogram, so this holds for its statistics.

The total row count is not an input. It is derived:

- `R`, the non-NULL rows, is the sum of the `mcv` rows plus the histogram rows
  (0 without a histogram).
- `total_rows` is `null_rows + R`. It must be at most 2^63 - 1.

**Example.** The input above describes 1060 rows: 100 NULL, 560 in two common
values and 400 spread over the histogram. `R` is 960.

## 2. Types and ordinals

Every supported type maps each value to an integer, its **ordinal**, so that
the order of ordinals is the order of the values. The planner works on
ordinals only. It reads values from their text form and writes them back to
text and to SQL literals.

| Type | Ordinal | Smallest ordinal | Largest ordinal |
|------|---------|------------------|-----------------|
| `int2` | The value | -32768 | 32767 |
| `int4` | The value | -2147483648 | 2147483647 |
| `int8` | The value | -9223372036854775808 | 9223372036854775807 |
| `numeric` | The value times 10^`scale` | -9223372036854775808 | 9223372036854775807 |
| `numeric` without `scale` | The value times 10^`s`, `s` being the input scale; or, when a value does not fit, the value's position among the distinct values of the input, from 0 | -2^127, or 0 for positions | 2^127 - 1, or the number of distinct values minus 1 for positions |
| `date` | Days since 1970-01-01 | -719162 (0001-01-01) | 2932896 (9999-12-31) |
| `timestamp` | Microseconds since 1970-01-01 00:00:00 | -62135596800000000 | 253402300799999999 |
| `timestamptz` | Microseconds since 1970-01-01 00:00:00 UTC | -62135596800000000 | 253402300799999999 |
| `uuid` | The value's 128-bit number minus 2^127 | -170141183460469231731687303715884105728 | 170141183460469231731687303715884105727 |
| `float4` | The finite value's magnitude, with its sign | -2139095039 | 2139095039 |
| `float8` | The finite value's magnitude, with its sign | -9218868437227405311 | 9218868437227405311 |
| `text` | The value's position among the distinct texts of the input, from 0 | 0 | The number of distinct texts minus 1 |
| `bpchar` | As `text`, on the values without their trailing spaces | 0 | The number of distinct values minus 1 |

Call these `MIN` and `MAX` for the input's type. A value whose ordinal falls
outside them is the error `value_out_of_range`.

Dates use the proleptic Gregorian calendar, as PostgreSQL does. The timestamp
limits are 0001-01-01 00:00:00 and 9999-12-31 23:59:59.999999.

PostgreSQL orders `uuid` values by their 16 bytes, which is the order of the
unsigned 128-bit numbers they spell, most significant byte first. Subtracting
2^127 keeps that order and makes the ordinals run from -2^127 to 2^127 - 1.
Every 128-bit number is a `uuid`, so the limits are
`00000000-0000-0000-0000-000000000000` and
`ffffffff-ffff-ffff-ffff-ffffffffffff`, and no `uuid` value is out of range.

A `float4` or `float8` value is an IEEE 754 binary float of 32 or 64 bits.
Its **magnitude** is the bits of its absolute value read as an unsigned
integer, which increases with the absolute value. The ordinal of a finite
value is its magnitude, negated for a negative value, so the order of the
ordinals is the order of the values, and `-0` and `0`, which PostgreSQL
treats as equal, both have ordinal 0. Every integer from `MIN` to `MAX` is
the ordinal of one finite value; `MAX` is the magnitude of the largest,
`3.4028235e+38` for `float4` and `1.7976931348623157e+308` for `float8`.
`NaN`, `Infinity` and `-Infinity` have no ordinal. Interpolation (section 3)
is linear in the ordinals, which for a float is linear in the value only
between two powers of two
([ADR 0006](../docs/adr/0006-float-ranges.md)).

The order of `text` values is the order of their Unicode code points, compared
one by one, where a text that another one starts with comes first. This is the
order of their bytes in UTF-8, and PostgreSQL's order in the `C` collation. A
text has no fixed width, so no number made from the text alone can be its
ordinal. Instead, take the distinct texts of the input, those in `mcv` and in
the histogram's bounds, in order: the **ordinal** of each is its position,
counting from 0. So a text's ordinal depends on the other texts of the input,
unlike for every other type. `MIN` is 0 and `MAX` is the number of distinct
texts minus 1, which is -1 for an input without values. No ordinal lies
between two neighbouring texts, so every split point is a text of the input
([ADR 0007](../docs/adr/0007-text-ranges.md)).

An adapter gives `text` and `varchar` columns of a UTF-8 database the type
`text`. A column *sorts by bytes* when its collation gives the order above:
`C`, `POSIX`, `C.UTF-8`, `pg_c_utf8` or `ucs_basic`. For a column with any
other collation the input has `collate`, so that the predicates compare in
that order whatever the column's collation is.

A `bpchar` input is for a `char(n)` column, or a `bpchar` column without a
length. PostgreSQL pads such values with spaces, and compares them without
the spaces (U+0020) at their ends, so `'ab'` and `'ab  '` are one value. A
`bpchar` value is therefore its text without its trailing spaces, and these
values are ordered and given ordinals as `text` values are. This is not the
order of the padded texts: as `char(2)`, `'a'` is stored as `'a '` and sorts
before `a` followed by a tab (U+0009), which as text sorts before `'a '`.
Everything this spec says about the order of `text`, its collation and
`collate`, its literals, and the strategies for it holds for `bpchar` too.
An adapter gives `char(n)` and `bpchar` columns of a UTF-8 database the type
`bpchar` ([ADR 0010](../docs/adr/0010-char-ranges.md)).

A `numeric` input without `scale` is for a column with no declared scale,
whose values can have any number of digits after the point. Its ordinals
depend on the values of the input, those in `mcv` and in the histogram's
bounds ([ADR 0009](../docs/adr/0009-numeric-without-scale.md)):

- The **input scale** `s` is the most digits after the point that any of
  these values has once the zeros at the end of its digits after the point
  are left out: `12.50` has 1, and `7` and `7.0` have 0. Without values, `s`
  is 0.
- If every value times 10^`s` lies from -2^127 to 2^127 - 1, that is each
  value's ordinal, and `MIN` and `MAX` are those limits. Section 3 then
  interpolates between values as for a declared scale.
- Otherwise the ordinal of each value is its position among the distinct
  values of the input in numeric order, counting from 0, as for `text`.
  `MIN` is 0 and `MAX` is the number of distinct values minus 1, and every
  split point is a value of the input.

Either way the order of the ordinals is the order of the values, and values
with more digits after the point than `s`, which the input does not hold,
still fall between two split points (section 6).

### Text forms

Input values must be in exactly this form, which is how PostgreSQL prints
them with `DateStyle` set to ISO and `TimeZone` set to UTC. Anything else is
the error `invalid_value`. Output values use the same form.

| Type | Form | Examples |
|------|------|----------|
| `int2`, `int4`, `int8` | `-?(0\|[1-9][0-9]*)`; not `-0` | `0`, `-5`, `9223372036854775807` |
| `numeric` | `-?(0\|[1-9][0-9]*)(\.[0-9]+)?` with at most `scale` digits after the point; not a negative zero such as `-0.00`. Output has exactly `scale` digits after the point, and no point when `scale` is 0 | `12.5` reads as `12.50` when `scale` is 2 |
| `numeric` without `scale` | `-?(0\|[1-9][0-9]*)(\.[0-9]+)?` with at most 131072 digits before the point and 16383 after it, as PostgreSQL's `numeric` holds; not a negative zero. Output leaves out the zeros at the end of the digits after the point, and the point when no digit follows it | `12.50` reads as `12.5`, and `7.000` as `7` |
| `date` | `YYYY-MM-DD`, a real calendar date | `2026-11-18` |
| `timestamp` | `YYYY-MM-DD HH:MM:SS`, optionally followed by `.` and 1 to 6 digits. Hours 00 to 23, minutes and seconds 00 to 59. Output leaves out a zero fraction and trailing zeros of the fraction | `2026-11-18 15:30:00.25` |
| `timestamptz` | The `timestamp` form followed by `+00` | `2026-11-18 15:30:00.25+00` |
| `uuid` | `[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}`: 32 lowercase hexadecimal digits in groups of 8, 4, 4, 4 and 12 | `a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11` |
| `float4`, `float8` | The shortest digits closer to the value than to any other float, laid out as below; `-0` reads as 0. Output writes 0 as `0` | `0.1`, `-2.5`, `1e+06` (`float4`), `1000000` (`float8`), `1.5e-07` |
| `text` | Any text, the empty one included, without the character U+0000 and without an unpaired surrogate, which JSON can spell (`"\ud800"`) but which is no character. The value is the text itself | `ORD-000123`, `it's` |
| `bpchar` | The form of `text`. The value is the text without the spaces (U+0020) at its end, and output has none | `"GB   "` reads as `GB`, and `"   "` as the empty text |

An implementation whose strings cannot hold an unpaired surrogate may refuse
the whole input as invalid JSON instead.

PostgreSQL reads a `uuid` in other forms too, such as upper case, in braces or
without hyphens, but prints only this one, so this is the only form the input
may use.

**Floats.** A text *reads back* as a float when the float nearest to the
text's exact decimal value is that float; a text halfway between two floats
reads as the one with an even magnitude. A text at least halfway from `MAX`'s
value to 2^128 (`float4`) or 2^1024 (`float8`) reads as infinity, which has
no ordinal. The text form of a nonzero
float is found in two steps, as PostgreSQL 12 and later print a float with
`extra_float_digits` set to 1 or more:

1. **Digits.** A decimal *fits* the value when it is closer to the value
   than to any other float. A decimal exactly halfway between the value and
   a neighbour does not fit, even when it reads back as the value:
   PostgreSQL never prints one, so that reading it does not depend on the
   reader rounding a tie to even. Take the smallest `n` such that some
   decimal with `n` significant digits fits. Of the decimals with `n`
   significant digits that fit, take the one closest to the value, and of
   two as close, the one whose last digit is even. Write its digits
   `d1 d2 ... dk` without trailing zeros, and let `e` be the exponent of
   `d1`, so that the decimal is `d1.d2...dk × 10^e`.
2. **Layout.** With `P` 6 for `float4` and 15 for `float8`:
   - when `-4 ≤ e < P`, the decimal without an exponent: `0.00d1d2...` when
     `e < 0`, the digits with zeros up to the units when `e ≥ k - 1`, and
     otherwise the digits with a point after `d(e+1)`;
   - otherwise `d1`, then `.` and `d2...dk` if `k > 1`, then `e`, the sign of
     `e` (`+` or `-`) and at least two digits of its absolute value:
     `1e+06`, `1.5e-07`, `5e-324`.

   A negative value has `-` in front.

The input must be exactly this text, or `-0`; anything else is the error
`invalid_value`, apart from a text of the right shape (`-?(0|[1-9][0-9]*)`,
then optionally `.` and digits, then optionally `e`, a sign and 2 or 3
digits, at most 32 characters in all) that reads as infinity, which is
`value_out_of_range`.

Infinite dates and timestamps, and `NaN` or infinite numerics and floats,
cannot appear in the input. Section 6 explains why the predicates still cover such rows.

**Examples.**

- `date` `2026-11-18` has ordinal 20775.
- `timestamptz` `2026-11-18 15:30:00.25+00` has ordinal 1795015800250000.
- `numeric` with `scale` 2: `12.5` has ordinal 1250, and ordinal -7 is written
  `-0.07`.
- `numeric` with `scale` 2: `0.125` is `invalid_value` (three digits after the
  point).
- `numeric` without `scale`, in an input with the values `12.50`, `0.125` and
  `7`: the input scale is 3, `12.50` has ordinal 12500 and `7` has 7000, and
  ordinal 9750 is written `9.75`.
- `numeric` without `scale`, in an input with the values `0.5`, `1` and
  `100000000000000000000000000000000000000` (10^38): the input scale is 1, and
  10^38 times 10 is above 2^127 - 1, so the ordinals are positions: `0.5` has
  0, `1` has 1 and 10^38 has 2.
- `uuid` `80000000-0000-0000-0000-000000000000` has ordinal 0, and
  `7fffffff-ffff-ffff-ffff-ffffffffffff` has ordinal -1.
- `uuid` `A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11` is `invalid_value` (upper case).
- `float8` `1` has ordinal 4607182418800017408, and `-1` has ordinal
  -4607182418800017408. `float4` `0.1` has ordinal 1036831949.
- `float4` 33539.0625 is written `33539.062`: `33539.062` and `33539.063` are
  as close, and 2 is even.
- `float4` 724435968 is written `7.2443597e+08`, not `7.24436e+08`:
  724436000 is exactly halfway to the next `float4`, 724436032, so it does
  not fit, and neither does any other decimal of 6 or 7 digits. `7.24436e+08`
  is `invalid_value`.
- `float4` `1000000` is `invalid_value` (written `1e+06`), and so is `float8`
  `0.10` (written `0.1`). `float4` `1e+39` is `value_out_of_range`.
- In an input with the `text` values `b`, `B`, `bc`, `é` and the empty text,
  the empty text has ordinal 0, `B` 1, `b` 2, `bc` 3 and `é` 4.
- In a `bpchar` input with the values `"b "`, `"a\t"`, `"a "` and `"  "`, the
  values are `b`, `a` followed by a tab, `a`, and the empty text. The empty
  text has ordinal 0, `a` 1, `a` followed by a tab 2, and `b` 3. The values
  `"a"` and `"a "` in one input are one value, so in `mcv` they are
  `duplicate_value`.

### Why integers

With every quantity an integer and every division a floor division, two
implementations cannot differ by rounding. The largest intermediate product in
this spec is a row count (below 2^63) times an ordinal difference, in the
rows of a bucket below a point (section 3). For every type but `uuid` and
`numeric` without `scale`, the difference is below 2^64, so the product fits in
a signed 128-bit integer. For those two, the difference is below 2^128 and the
product below
2^63 × 2^128 = 2^191, so an implementation with integers of a fixed width needs
wider arithmetic for that product. The difference itself fits in an unsigned
128-bit integer, and the ordinals in a signed one.

## 3. The estimate model

The planner estimates, for any ordinal `x`, how many rows lie below it. The
rows come from three places:

- **NULL rows** are never below anything. They have their own predicate.
- **Most common values.** All rows of a value `v` sit exactly at `v`.
- **Histogram rows.** With bounds `b0 ≤ b1 ≤ ... ≤ bm` and `H` rows, bucket `i`
  (1 to `m`) runs from `b(i-1)` to `bi` and holds
  `h_i = i*H/m - (i-1)*H/m` rows. The buckets add up to exactly `H`.

Inside a bucket with `lo < hi`, rows are spread evenly, so the rows of bucket
`i` below `x` are:

| Where `x` is | Rows below `x` |
|--------------|----------------|
| `x ≤ lo` | 0 |
| `lo < x < hi` | `h_i * (x - lo) / (hi - lo)` |
| `x ≥ hi` | `h_i` |

A bucket with `lo = hi` holds all its rows at `lo`: 0 below `x` when `x ≤ lo`,
otherwise `h_i`.

Once the dominant values are chosen ([section 4.1](#41-dominant-values)),
define `G(x)` as the number of rows that are not NULL and not a dominant value,
and that lie below `x`: the rows of every other common value `v` with `v < x`,
plus the rows below `x` of every bucket. `G(-∞)` is 0, and `G(+∞)` is `R` minus
the rows of the dominant values. `G` never decreases as `x` grows.

**Example.** Bounds `1, 10, 20, 1000000` and `H` = 900 give three buckets of
300 rows. `G(8)` = 300 × (8 - 1) / 9 = 233, and `G(7)` = 300 × 6 / 9 = 200.
With `H` = 1000 and three buckets, the buckets hold 333, 333 and 334 rows.

## 4. Planning

### 4.1 Dominant values

A common value is a **candidate** if its rows are at least one partition's
share: `rows × N ≥ R`.

A plan with `D` dominant values needs `D` value predicates and at least `D + 1`
range predicates around them, so at most `(N - 1) / 2` values can be isolated.
Sort the candidates by rows, largest first, and smallest ordinal first for
equal rows. The
first `(N - 1) / 2` become **dominant values**, each with its own predicate and
the warning `dominant_value`. The rest stay in the ranges, each with the
warning `dominant_value_not_isolated`.

**Example.** In the input from section 1 (`N` = 4, `R` = 960), value 42 has
500 × 4 = 2000 ≥ 960 rows and becomes dominant. Value 7 has 60 × 4 = 240 and
does not. At most (4 - 1) / 2 = 1 value could be isolated.

**Example.** With `N` = 2, a value holding 700 of 1000 rows is a candidate,
but (2 - 1) / 2 = 0 values can be isolated, so it gets
`dominant_value_not_isolated` and stays inside a range.

### 4.2 Segments

Sorted by ordinal, the `D` dominant values `v1 < ... < vD` cut the non-NULL
domain into `D + 1` **segments**: below `v1`, between neighbours, and above
`vD`. With no dominant values there is one segment: everything. Segment `j` has
lower limit `L` (`-∞` or a dominant value) and upper limit `U` (a dominant
value or `+∞`), both excluded, and holds `m_j = G(U) - G(L)` estimated rows.

The plan has `N - D` range predicates to share among the segments. Each segment
gets one. The remaining `N - D - (D + 1)` go one at a time to the segment with
the largest `m_j / c_j`, where `c_j` is the number it already has. Compare
`m_a × c_b` with `m_b × c_a` to stay in integers. On a tie, the lowest segment
wins.

**Example.** Dominant values 1 and 44, `N` = 6, and segments holding 0, 88 and
212 rows. Four ranges for three segments leave one extra. 212 / 1 is the
largest share, so the counts are 1, 1 and 2.

### 4.3 Split points

A segment with `c` ranges needs `c - 1` split points. For `q` from 1 to
`c - 1`, the target is `t = q × m / c` rows above the segment's lower limit.
A target of 0 gives no split point.

For each target, find the candidate ordinals:

- `x_hi`, the smallest ordinal with `x_hi > L`, `x_hi ≥ MIN` and
  `G(x_hi) - G(L) ≥ t`. It always exists and is at most `MAX + 1`, because the
  segment holds more than `t` rows and none of them lie above `MAX`.
- `x_lo = x_hi - 1`. Then `G(x_lo) - G(L) < t`.

`x_hi` is a candidate if it is at most `MAX`; `x_lo` if it is above `L`. Of
the candidates, take the one whose `G(x) - G(L)` is closer to `t`; on a tie,
`x_hi`. At least one is a candidate: both fail only when `L = MAX`, and then
the segment holds no rows and has no targets.

Going through the targets in order, keep a split point `s` only if
`G(prev) < G(s) < G(U)`, where `prev` is the last kept split point of the
segment, or `L` at first. So every range inside a segment holds at least one
estimated row, and split points strictly increase.

**Example: nearest candidate.** Buckets of 300 rows over `1, 10, 20, 1000000`,
no common values, `N` = 4. The targets are 225, 450 and 675. For 225, `x_hi`
is 8 (`G` = 233) and `x_lo` is 7 (`G` = 200). 233 is 8 away from 225 and 200
is 25 away, so the split point is 8. The split points are 8, 15 and 250015.

**Example: a split point at the type limit.** An `int2` segment above a
dominant value 0 holds 80 rows: 20 histogram rows over `1, 100`, 30 rows at 50
and 30 rows at 32767. With `c` = 3, the targets are 26 and 53. For 53, `x_hi`
would be 32768, beyond `MAX`, so `x_lo` = 32767 is taken (`G` = 50). The ranges
are `> 0 AND < 51`, `>= 51 AND < 32767` and `>= 32767`.

**Example: a dropped split point.** `int4` bounds `1, 5, 5, 5, 100` with 400
rows give buckets of 100 rows, two of them all at 5. With `N` = 4, the targets
100, 200 and 300 pick 5, 5 and 6. The second 5 does not raise `G`, so it is
dropped. The plan has 3 ranges and the warning `fewer_partitions`.

### 4.4 Fewer partitions

The plan has `D` value predicates plus the range predicates that survive. When
that is less than `N`, the warning `fewer_partitions` says how many were
planned. It happens when the data has too few distinct values or too much of
it sits at single points.

**Example.** The dropped split point in section 4.3 leaves 3 ranges for
`N` = 4, so the plan warns `fewer_partitions` with `requested` 4 and
`planned` 3.

## 5. Predicates

The plan is a list of predicates. The first is always the NULL predicate. The
others follow in order of the values they match.

| Kind | SQL | Matches |
|------|-----|---------|
| `null` | `c IS NULL` | NULL |
| `value` | `c = v` | The dominant value `v` |
| `range` | `c < a` | Below the first boundary |
| `range` | `c >= a AND c < b` | From split point `a` up to `b` |
| `range` | `c > v AND c < b` | Just above dominant value `v`, up to `b` |
| `range` | `c >= a` or `c > v` | The last range |
| `range` | `c IS NOT NULL` | Everything non-NULL, when there is no boundary at all |

Hash plans ([section 16](#16-hash-predicates)) have a fourth kind, `hash`,
instead of `value` and `range`.

A range's lower end is a split point (`>=`), a dominant value (`>`) or open.
Its upper end is a split point or a dominant value (`<`), or open.

### Rendering

- The column is written in double quotes, with every `"` inside doubled:
  `customer_id` becomes `"customer_id"`, and `a"b` becomes `"a""b"`.
- Integers and numerics are written in their text form: `42`, `-5`, `12.50`.
- Dates, timestamps, uuids and floats are quoted, with a cast:
  `'2026-11-18'::date`, `'2026-11-18 15:30:00'::timestamp`,
  `'2026-11-18 15:30:00+00'::timestamptz`,
  `'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11'::uuid`, `'0.1'::float4`,
  `'0.1'::float8`. A float needs the cast: a bare `0.1` is a `numeric`, which
  PostgreSQL compares with a `float4` column as `float8`, and `0.1` as a
  `float4` is not equal to `0.1` as a `float8`, so `c = 0.1` would match no
  row.
- A `text` or `bpchar` value is quoted, with every `'` inside doubled and no cast:
  `'ORD-000123'`, `'it''s'`. If it contains a backslash, the literal also
  starts with `E`, and every backslash is doubled: `a\b` becomes `E'a\\b'`.
  Whether a backslash in a plain literal escapes the next character depends on
  the setting `standard_conforming_strings`; in an `E` literal it always does.
  So no text can end its literal early, whatever the setting. Every other
  character is written as it is. A literal without a cast takes the type of
  the column, so a `bpchar` literal compares as `char(n)`, trailing spaces
  ignored.
- When the input has `collate`, the column in every comparison is followed by
  `COLLATE "C"`: `"c" COLLATE "C" >= 'a' AND "c" COLLATE "C" < 'b'`.
  `c IS NULL` and `c IS NOT NULL` stay as they are.
- Single spaces separate the parts, and `AND` joins two comparisons. There
  are no parentheses. None are needed: no predicate contains `OR`, so a
  predicate can be combined with other conditions using `AND` as it is.

Every predicate compares the column directly, so a B-tree index on the column
can serve each partition's query. With `COLLATE "C"`, the index must have the
same collation: `CREATE INDEX ON t (c COLLATE "C")`.

**Example.** The input from section 1 plans:

| Predicate | Estimated rows |
|-----------|----------------|
| `"customer_id" IS NULL` | 100 |
| `"customer_id" < 42` | 76 |
| `"customer_id" = 42` | 500 |
| `"customer_id" > 42 AND "customer_id" < 520` | 192 |
| `"customer_id" >= 520` | 192 |

The segment below 42 holds value 7 (60 rows) and 16 histogram rows
(100 × 41 / 249). The segment above holds the remaining 384 rows and gets the
extra range, split at 520, where `G` reaches 76 + 192 = 268.

**Example.** With dominant value 0 as the smallest value, the range `< 0` has
0 estimated rows. It stays: a negative value added after the statistics were
taken would fall into it.

## 6. Every row exactly once

Take any row. Its column value is NULL or not.

- **NULL.** `c IS NULL` is true. Every other predicate compares the column
  with `=`, `<`, `>=` or `>`, or is `c IS NOT NULL`, and is not true for NULL,
  so a WHERE clause drops the row. The row is read once.
- **Not NULL.** The non-NULL predicates are built from a strictly increasing
  sequence of boundaries: split points and dominant values, all distinct.
  Split points are inside their segments and increase within a segment
  (section 4.3), and segments are separated by the dominant values in order.
  Write the boundaries `e1 < e2 < ... < ek`. The predicates then match, in
  order: values below `e1`; for each boundary that is a dominant value, the
  value itself; and between neighbouring boundaries, the values from `e(i)`
  (included if `e(i)` is a split point, excluded if it is a dominant value) up
  to `e(i+1)` (excluded); and finally values from `ek` upwards. Any value is
  either equal to some dominant value, and matched by its `=` predicate only,
  or lies in exactly one of these intervals. With no boundaries,
  `c IS NOT NULL` matches every value.

This uses only that the comparison operators order the column type totally,
which holds for every supported type in PostgreSQL, and for `text` and
`bpchar` in the collation that the predicates compare in. It does not depend on the
statistics: values that the statistics never saw (for `text`, every text
between two neighbouring ones of the input), rows added after planning,
and PostgreSQL's special values (`infinity`, `-infinity`, and `NaN` for
`numeric` and the floats, which sorts above every number) all fall into
exactly one predicate. The estimates can be wrong; the coverage cannot.

**Example.** For the plan in section 5, value 41 matches only `< 42`, value 42
only `= 42`, value 43 only `> 42 AND < 520`, value 520 only `>= 520`, and NULL
only `IS NULL`.

Verify mode checks the same property against the real table. It counts all
rows, the rows that match no predicate, and the rows that match more than one;
a predicate that is NULL for a row does not match it, as in a WHERE clause.
The plan is correct when both of the latter counts are 0, and an adapter
reports any other result as a failure.

**Cost.** The check is one full scan of the table that evaluates every
predicate on every row. Counting each predicate's rows, for the actual skew
score, adds one query per predicate, which can use an index on the column;
together they read the table about once more. The predicates run in a
read-only transaction that is rolled back, and a `statement_timeout` can bound
each query.

## 7. Skew score

The skew score compares the largest predicate with an ideal split of all rows
into `N` partitions:

```text
skew score = (largest estimated rows of any predicate, the NULL predicate included) × N / total_rows
```

1.0 means perfectly even. It can be slightly below 1.0, because the NULL
predicate is one more partition than `N`. It is reported with three decimals,
rounded half up in integers:

```text
k = (2 × largest × N × 1000 + total_rows) / (2 × total_rows)
skew score = k / 1000
```

When `total_rows` is 0, the skew score is `null` and the warning `no_rows` is
given.

**Example.** For the plan in section 5: the largest predicate is `= 42` with
500 rows, so k = (2 × 500 × 4 × 1000 + 1060) / 2120 = 1887 and the skew score
is 1.887. The dominant value alone makes one partition almost twice the ideal
size.

## 8. Warnings

Warnings are listed in this order: `dominant_value` and then
`dominant_value_not_isolated`, each by ordinal, then `fewer_partitions`,
`nulls_exceed_share` and `no_rows`. Each warning has a `code`, the fields
below, and a `message` for people. The message wording is not part of the
contract.

| Code | Fields | When |
|------|--------|------|
| `dominant_value` | `value`, `rows` | A value got its own predicate. It holds at least one partition's share and this column cannot split it further |
| `dominant_value_not_isolated` | `value`, `rows` | A value holds at least one partition's share, but `N` is too small to give it its own predicate |
| `fewer_partitions` | `requested`, `planned` | The plan has fewer than `N` non-NULL predicates |
| `nulls_exceed_share` | `rows` | `null_rows × N > total_rows`: the NULL predicate holds more than one partition's share |
| `no_rows` | none | `total_rows` is 0 |

Hash plans have one more warning, `full_scans`, listed first
([section 16](#16-hash-predicates)).

**Example.** A `date` column with 700 NULL rows out of 1000 and `N` = 3 gives
`nulls_exceed_share` with `rows` 700, since 700 × 3 > 1000. Its skew score is
2.1.

**Example.** An `int4` column with 10 NULL rows and nothing else, `N` = 3,
plans `"x" IS NULL` and `"x" IS NOT NULL`, with `fewer_partitions`
(`requested` 3, `planned` 1) and `nulls_exceed_share`.

## 9. Errors

Invalid input gives an error instead of a plan. An error has a `code` and a
`message`; the wording is not part of the contract. When an input has more
than one problem, which error is reported is not specified, so each error
fixture has exactly one.

| Code | When |
|------|------|
| `invalid_input` | The input is not an object of the shape in section 1: a field is missing, has the wrong JSON type, or is not known |
| `invalid_column` | The column name is empty or contains U+0000 |
| `unsupported_type` | The type is not in section 2; `scale` is given for a type other than `numeric`, or is outside 0 to 1000; `collate` is given for a type other than `text` and `bpchar`, or is not `C` |
| `invalid_partitions` | `partitions` is not between 1 and 10000 |
| `invalid_rows` | A row count is negative, an `mcv` row count is 0, or `total_rows` exceeds 2^63 - 1. When converting a sample (section 14), also a sampled count out of its range |
| `invalid_value` | A value is not in the text form of its type |
| `value_out_of_range` | A value's ordinal is outside the type's range |
| `duplicate_value` | Two `mcv` entries have the same value once read, such as `1.5` and `1.50` for `numeric` without `scale`, or `"ab"` and `"ab "` for `bpchar` |
| `invalid_histogram` | Fewer than 2 bounds, bounds out of order, or a bound equal to a value in `mcv` |
| `invalid_array` | Only when reading array text (section 12): the text is not in its format, or has a NULL element |
| `invalid_statistics` | Only when converting statistics (section 13): a number is not in its form, a fraction is above 1, `reltuples` is empty, the common values and their frequencies do not pair up, or a special value is inside the histogram |

**Example.** `"partitions": 0` gives `invalid_partitions`, and the value
`"2026-02-30"` for a `date` column gives `invalid_value`.

## 10. Output

A plan is one JSON object. For the input in section 1:

```json
{
  "spec_version": "1.6",
  "column": "customer_id",
  "type": "int4",
  "requested_partitions": 4,
  "planned_partitions": 4,
  "rows": {"total": 1060, "null": 100, "non_null": 960},
  "predicates": [
    {"kind": "null", "sql": "\"customer_id\" IS NULL", "estimated_rows": 100},
    {"kind": "range", "lower": null, "upper": {"op": "<", "value": "42"},
     "sql": "\"customer_id\" < 42", "estimated_rows": 76},
    {"kind": "value", "value": "42", "sql": "\"customer_id\" = 42", "estimated_rows": 500},
    {"kind": "range", "lower": {"op": ">", "value": "42"}, "upper": {"op": "<", "value": "520"},
     "sql": "\"customer_id\" > 42 AND \"customer_id\" < 520", "estimated_rows": 192},
    {"kind": "range", "lower": {"op": ">=", "value": "520"}, "upper": null,
     "sql": "\"customer_id\" >= 520", "estimated_rows": 192}
  ],
  "skew_score": 1.887,
  "warnings": [
    {"code": "dominant_value", "value": "42", "rows": 500,
     "message": "42 holds 500 rows, more than one partition's share; it cannot be split further on this column"}
  ],
  "source": null
}
```

- `scale` appears after `type` for `numeric` columns with a declared scale
  only.
- `collate` is not repeated: the predicates show it.
- `planned_partitions` counts the predicates other than the NULL predicate.
- `estimated_rows` of a range is `G(upper) - G(lower)`, with `G` taken at the
  boundary values (`-∞` and `+∞` for open ends). A value predicate has the
  value's rows, and the NULL predicate has `null_rows`. The estimates add up
  to `total_rows`.
- `skew_score` is a JSON number equal to `k / 1000`, or `null`.
- `source` is the input's `source`, or `null` when the input has none.
- The order of keys in an object does not matter; the order of arrays does.
- An error is the object `{"spec_version": "1.6", "error": {"code": ..., "message": ...}}`.

## 11. Versioning

The spec version is `MAJOR.MINOR`. Each implementation states the version it
follows, and every plan carries it in `spec_version`.

- **Major**: anything that changes the output for an input that was valid
  before, or makes such an input an error.
- **Minor**: additions that leave every earlier output the same apart from new
  object keys, such as a new optional input field or a new type. Readers must
  ignore keys they do not know.

**Example.** Supporting `uuid` columns was a minor change: 1.1 to 1.2. A
`uuid` input was the error `unsupported_type` before, so no earlier output
changed. Rounding the targets in section 4.3 up instead of down changes
existing plans, so it would be a major change: 1.4 to 2.0.

A reader of version `X.Y` reads every plan of version `X.Z` with `Z ≤ Y`.

| Version | Change |
|---------|--------|
| 1.0 | The first version |
| 1.1 | [Section 14](#14-distribution-from-a-sample): the input from a sample of the column. [Section 15](#15-exact-quantiles): the input from every row. [Section 16](#16-hash-predicates): hash predicates for columns without a usable order. [Section 17](#17-choosing-a-strategy): choosing a strategy. [Section 18](#18-filtered-reads): filtered reads |
| 1.2 | [Section 2](#2-types-and-ordinals): `uuid` columns, split into ranges on their 128-bit value ([ADR 0004](../docs/adr/0004-uuid-ranges.md)) |
| 1.3 | [Section 2](#2-types-and-ordinals): `float4` and `float8` columns, split into ranges on their finite values, with `NaN`, `Infinity` and `-Infinity` as special values ([ADR 0006](../docs/adr/0006-float-ranges.md)) |
| 1.4 | [Section 2](#2-types-and-ordinals): `text` columns, split into ranges in byte order on the texts of the input. [Section 1](#1-input): the optional field `collate`. [Section 17](#17-choosing-a-strategy): the reason `collation_not_bytes` ([ADR 0007](../docs/adr/0007-text-ranges.md)) |
| 1.5 | [Section 2](#2-types-and-ordinals): `numeric` columns without a declared scale, split into ranges with the input scale, or on the positions of the input's values when a value does not fit in 128 bits. [Section 1](#1-input): `scale` is optional for `numeric` ([ADR 0009](../docs/adr/0009-numeric-without-scale.md)) |
| 1.6 | [Section 2](#2-types-and-ordinals): `bpchar` columns (`char(n)`), split into ranges as `text`, on their values without trailing spaces. [Section 1](#1-input): `collate` is allowed for `bpchar` ([ADR 0010](../docs/adr/0010-char-ranges.md)) |

The fixtures in `spec/fixtures/` belong to the version in this file. A change
to the spec changes the fixtures in the same pull request. Once a release
implements a version, that version no longer changes.

## 12. PostgreSQL array text

Adapters read `most_common_vals` and `histogram_bounds` from PostgreSQL's
`pg_stats` as text, in PostgreSQL's output format for arrays. This section
turns such text into the values of section 1, so that every implementation
reads it the same way. The planner itself never sees array text.

Reading takes the text and a type (with `scale` for a `numeric` with a
declared scale). It returns the values in order, each in the output form of
section 2, or an error.

**Format.** The text is exactly the following, with nothing before, between
or after the parts, not even whitespace:

1. Optionally, a prefix `[L:U]=`. `L` and `U` are integers in the form
   `-?(0|[1-9][0-9]*)`, between -2147483648 and 2147483647, with `L <= U`, and
   the array has exactly `U - L + 1` elements. PostgreSQL prints the prefix
   when the lower bound is not 1.
2. `{`, then zero or more elements separated by `,`, then `}`. `{}` is the
   empty array and gives no values.

An element is quoted or unquoted:

- **Quoted**: `"`, any characters, `"`. Inside, a `\` stands for the character
  after it, so `\"` is `"` and `\\` is `\`. Every other character stands for
  itself, and the first `"` not taken by a `\` ends the element.
- **Unquoted**: one or more characters, none of them `{`, `}`, `,`, `"`, `\`,
  space, tab, line feed, carriage return, vertical tab or form feed. An
  unquoted `NULL`, in any mix of ASCII upper and lower case, is a NULL element.

PostgreSQL quotes an element that is empty, equals `NULL` in any case, or
contains one of the characters above. It may quote others, and quoting changes
nothing: `{"7"}` and `{7}` both give `7`.

**Errors.** The error is `invalid_array` when the text is not in this format,
when it has a NULL element (`pg_stats` never stores NULL in these arrays), or
when it is a multidimensional array such as `{{1,2},{3,4}}`. Otherwise each
element must be a value of the type: the error is `invalid_value` or
`value_out_of_range` as in section 2.

**Examples.**

| Text | Type | Result |
|------|------|--------|
| `{1,2,3}` | `int4` | `1`, `2`, `3` |
| `[0:1]={5,7}` | `int4` | `5`, `7` |
| `{"2026-11-18 00:00:00","2026-11-19 12:30:00.50"}` | `timestamp` | `2026-11-18 00:00:00`, `2026-11-19 12:30:00.5` |
| `{1.5,2.25}` | `numeric`, scale 2 | `1.50`, `2.25` |
| `{1.50,2.25,7.0}` | `numeric` without `scale` | `1.5`, `2.25`, `7` |
| `{1,NULL}` | `int4` | `invalid_array` |
| `{"NULL"}` | `int4` | `invalid_value`: a quoted `NULL` is the text `NULL`, not a NULL element |
| `{"NULL","",a,"it's \"b\\c\""}` | `text` | `NULL`, the empty text, `a`, `it's "b\c"` |
| `{"   ","GB ","a b"}` | `bpchar` | the empty text, `GB`, `a b` |
| `{1, 2}` | `int4` | `invalid_array`: PostgreSQL never prints the space |

The cases in `spec/fixtures/pg-array/` check this section.

## 13. Statistics from PostgreSQL

The PostgreSQL adapters build the input of section 1 from `pg_stats`, which
`ANALYZE` keeps, without reading the table. This section fixes that
conversion, so that every implementation builds the same input from the same
statistics.

PostgreSQL sorts `histogram_bounds` in the column's collation. So for `text`
and `bpchar`, this section is only for a column that sorts by bytes
(section 2), and its conversion input has no `collate`. For any other such
column, an adapter uses section 14 or 15.

**Conversion input.** One JSON object:

| Field | Meaning |
|-------|---------|
| `column`, `type`, `scale`, `partitions` | As in section 1. They are copied to the result |
| `reltuples` | A list of at least one `pg_class.reltuples`, as text: the table's own or, for inherited statistics (`pg_stats.inherited` true), those of the table and of every descendant that stores rows |
| `null_frac` | `pg_stats.null_frac` as text |
| `most_common_vals` | `pg_stats.most_common_vals` as array text (section 12), or `null` |
| `most_common_freqs` | `pg_stats.most_common_freqs` as array text, or `null`. It is `null` exactly when `most_common_vals` is, and otherwise has one frequency per value |
| `histogram_bounds` | `pg_stats.histogram_bounds` as array text, or `null` |
| `modified_since_analyze` | Rows inserted, updated or deleted since the statistics were gathered, or `null` when that is not known. At least 0 |

The texts are as PostgreSQL prints them with `DateStyle` set to ISO,
`TimeZone` set to UTC and `extra_float_digits` set to 1 or more (its default).

**Numbers.** `reltuples`, `null_frac` and each frequency is a decimal text of
the form `(0|[1-9][0-9]*)(\.[0-9]+)?(e[+-][0-9]{2,3})?`, which is how PostgreSQL
prints a non-negative `real`: for example `0.25`, `1e-05` or `1.5e+07`. Each
stands for its exact decimal value, so `1.5e+07` is 15000000, and a fraction
(`null_frac` or a frequency) is at most 1. The arithmetic below is exact, on
rational numbers; `round(x)` is `floor(x + 1/2)`.

**Row counts.**

- `T` is the sum of `reltuples`, and `rows_estimate` is `round(T)`.
- `null_rows` is `round(null_frac × T)`.
- A common value with frequency `f` has `max(1, round(f × T))` rows, since
  section 1 needs at least 1.
- With `histogram_bounds`, the histogram holds
  `H = max(0, rows_estimate - null_rows - the rows of all common values)` rows.
  Without it, `H` is 0.

Values are read as in section 12 and written in the output form of section 2.

**Special values.** For `date`, `timestamp` and `timestamptz` these are
`infinity` and `-infinity`; for `numeric`, `float4` and `float8`, `NaN`,
`Infinity` and `-Infinity`. The integer types, `uuid`, `text` and `bpchar` have none: the
text `NaN` is a text like any other. Special values have no ordinal
(section 2), so they are left out of the estimate, although the predicates
still cover their rows (section 6):

- A common value that is special is left out, with its rows.
- In the histogram, special values sort first (`-infinity`) or last, so take
  the `L` special bounds at the start and the `U` special bounds at the end.
  Any other special bound is the error `invalid_statistics`. With `m` buckets
  (the number of bounds minus 1, which must be at least 1), the buckets that
  touch a special bound are left out. The bounds that remain are numbers `L`
  to `m - U`, counting from 0, and they hold the rows of buckets `L + 1` to
  `m - U` as section 3 counts them: `(m - U) × H / m - L × H / m`. If fewer
  than 2 bounds remain, the histogram is `null`.
- `unestimated_rows` is the rows of the special common values plus the
  histogram rows that were left out.

**Result.** The input of section 1, with the fields above, the common values
that are not special in the order of `most_common_vals`, the remaining
histogram, and this `source`:

```json
{
  "statistics": "pg_stats",
  "rows_estimate": 2000,
  "unestimated_rows": 0,
  "modified_since_analyze": 150,
  "warnings": []
}
```

The result must be a valid input of section 1. If it is not, the error is the
one of section 9, for example `invalid_partitions`. Adapters may add fields
to `source`, such as the table's name or when it was analyzed.

`source.warnings` lists these warnings, in this order. Like the warnings of
section 8, each has a `code`, its fields and a `message` whose wording is not
part of the contract.

| Code | Fields | When |
|------|--------|------|
| `stale_statistics` | `modified_rows`, `rows` | `modified_since_analyze × 10 > rows_estimate`: more than a tenth of the rows changed since the statistics were gathered. This is PostgreSQL's default for when autovacuum analyzes a table again (`autovacuum_analyze_scale_factor`). `rows` is `rows_estimate` |
| `special_values_left_out` | `rows` | `unestimated_rows > 0`. `rows` is `unestimated_rows` |

**Errors.** A field that is missing, unknown or of the wrong JSON type gives
`invalid_input`. A number that is not in its form, a fraction above 1, an
empty `reltuples`, common values and frequencies that do not pair up, a
special value inside the histogram, or a negative `modified_since_analyze`
give `invalid_statistics`. Array text gives the errors of section 12.

**Example.** An `int4` column, with `partitions` 4, `reltuples` `["2000"]`,
`null_frac` `0.05`, `most_common_vals` `{42,7}` with frequencies
`{0.25,0.03}`, `histogram_bounds` `{1,250,500,750,1000}` and 150 rows
modified. `T` is 2000, so `null_rows` is 100, 42 has 500 rows and 7 has 60.
The histogram holds 2000 - 100 - 560 = 1340 rows. No warning applies: 150 × 10
is not above 2000. The `source` is the one shown above.

**Example.** A `timestamp` column with `reltuples` `["1.5e+07"]`, `null_frac`
`0`, `most_common_vals` `{infinity}` with frequency `{0.2}`, and the histogram
`{-infinity,"2026-01-01 00:00:00","2026-04-01 00:00:00","2026-07-01 00:00:00","2026-10-01 00:00:00"}`.
`T` is 15000000, so `infinity` has 3000000 rows and is left out, and `H` is
12000000. There are 4 buckets, with `L` 1 and `U` 0. The four dated bounds
remain and hold 4 × 12000000 / 4 - 1 × 12000000 / 4 = 9000000 rows.
`unestimated_rows` is 3000000 + 3000000 = 6000000, which gives the warning
`special_values_left_out` with `rows` 6000000.

The cases in `spec/fixtures/pg-stats/` check this section.

### Reading the statistics

An adapter reads everything in one transaction, with `DateStyle`, `TimeZone`
and `extra_float_digits` set as above for that transaction only, and then
rolls it back, so the caller's settings and transaction are left as they
were. The table's *tree* is the table and, recursively, its partitions and
inheritance children (`pg_inherits`).

- With more than the table in the tree, the `pg_stats` row is the one with
  `inherited` true, which describes the whole tree; otherwise the one with
  `inherited` false.
- `reltuples` lists `pg_class.reltuples` of every relation in the tree except
  partitioned tables. Those store no rows, and since PostgreSQL 14 `ANALYZE`
  gives them the total of their partitions, which would count rows twice.
- `modified_since_analyze` is the table's `n_mod_since_analyze` from
  `pg_stat_all_tables`, or `null` if it has none. For inherited statistics it
  is `null`: PostgreSQL does not count the changes since a tree was analyzed
  as a whole.

It is an error, whose message suggests `ANALYZE`, when:

- a relation in `reltuples` has `-1`, which means it was never vacuumed or
  analyzed; or
- there is no `pg_stats` row and `T` is above 0. Autovacuum never gathers
  inherited statistics: it does not analyze partitioned tables, and changes to
  inheritance children do not make it analyze their parent.

With no `pg_stats` row and `T` of 0, the table was empty when it was last
analyzed, and `ANALYZE` keeps no statistics for an empty table. The conversion
input then has `null_frac` `0` and the three arrays `null`, and `reltuples`
is `["0"]` if no relation in the tree stores rows. The plan has the warning
`no_rows`.

The adapter adds these fields to `source`:

| Field | Meaning |
|-------|---------|
| `table` | The schema-qualified table name, quoted where SQL needs it |
| `inherited` | Whether the statistics describe the whole tree |
| `analyzed_at` | The later of `last_analyze` and `last_autoanalyze` from `pg_stat_all_tables`, in the text form of `timestamptz`, or `null` if PostgreSQL does not know |
| `statistics_age_seconds` | Whole seconds from `analyzed_at` to the start of the reading transaction, by the server's clock, or `null` |
| `n_distinct` | `pg_stats.n_distinct` as a JSON number: a count of distinct values or, when negative, minus their share of the rows (`-1` when every value is distinct). `null` without a `pg_stats` row |
| `planning_ms` | The milliseconds spent finding the column, reading the statistics and planning, with at most 3 decimals |

`planning_ms` and `statistics_age_seconds` differ from run to run, so they are
not part of the contract of section 10 that two implementations give the same
output.

### Accuracy

Section 3 spreads a bucket's rows evenly between its bounds, so the estimate
of the rows below a value can be off by up to one bucket. When `ANALYZE` read
every row, as it does for a table with no more rows and pages than 300 times
the column's statistics target (30000 by default), the table has not changed
since, and no value is special:

- the NULL predicate and every value predicate are exact;
- every range predicate reads within `2 × B` rows of its estimate, where
  `B = ⌈H / m⌉` is the most rows of any bucket;
- so the skew score of the rows the predicates actually read differs from the
  estimated one by at most `2 × B × N / total_rows + 0.001` (each is rounded to
  3 decimals).

This holds because PostgreSQL takes bound `j` of `m` at position
`⌊j × (n - 1) / m⌋` of the `n` sorted values that are not common values (all
`H` of them, when every row was read). So for any value in bucket `i`, both the
estimated and the actual rows below it lie between `(i - 1) × H / m` and
`i × H / m`. When `ANALYZE` reads a sample, the sampling error comes on top.

The PostgreSQL integration tests check these bounds on uniform, dominant-value,
NULL-heavy and gapped columns, on dates and timestamps, and on partitioned and
inheritance trees.

## 14. Distribution from a sample

When a table has no statistics, or they are stale, an adapter can read a
sample of the column instead. This section turns a sample into the input of
section 1, so that every implementation builds the same input from the same
sample. Like section 13, it never reads the table itself.

**Conversion input.** One JSON object:

| Field | Meaning |
|-------|---------|
| `column`, `type`, `scale`, `collate`, `partitions` | As in section 1. They are copied to the result |
| `rows_estimate` | `T`, the estimated rows of the whole table. 0 to 2^63 - 1 |
| `sample_null_rows` | The sampled rows where the column is NULL. At least 0 |
| `sample_values` | Each distinct non-NULL value of the sample, with how many sampled rows have it (`rows`, at least 1). Values are in the text form of section 2, or one of the special values below. They are distinct; the order does not matter |

`n`, the size of the sample, is `sample_null_rows` plus the rows of every
entry of `sample_values`. It must be at most 2^63 - 1.

**Scaling.** Each sampled row stands for `T / n` rows of the table. A count
`c` of sampled rows scales to `scale(c) = (2 × c × T + n) / (2 × n)`, which is
`c × T / n` rounded half up. When `n` is 0, `scale(c)` is 0.

**Special values.** As in section 13, `infinity` and `-infinity` for `date`,
`timestamp` and `timestamptz`, and `NaN`, `Infinity` and `-Infinity` for
`numeric`, `float4` and `float8`, have no ordinal. They are left out of the estimate, and
`unestimated_rows` is `scale` of their sampled rows. The predicates still
cover them (section 6).

**Common values.** Call the other non-NULL values *ordinary*, and let `S` be
their sampled rows. An ordinary value with `c` sampled rows is a common value
when `c ≥ 2` and `c × 1000 ≥ S`, and it has `max(1, scale(c))` rows. So there
are at most 1000 common values.

**Histogram.** Write the ordinary values that are not common in order, each
repeated as often as it was sampled: a list of `h` values. When `h` is 0, the
histogram is `null`. Otherwise it has `m = min(1000, max(1, h - 1))` buckets,
and bound `j`, for `j` from 0 to `m`, is the value at position
`j × (h - 1) / m` of the list, counting from 0. This is where `ANALYZE` puts
its bounds (section 13, Accuracy). The histogram holds
`H = max(0, T - null_rows - the rows of all common values - unestimated_rows)`
rows.

**Result.** The input of section 1, with `null_rows` = `scale(sample_null_rows)`,
the common values in `mcv` in order of ordinal, the histogram above, and this
`source`:

```json
{
  "statistics": "sample",
  "rows_estimate": 1000,
  "sample_rows": 15,
  "unestimated_rows": 0,
  "warnings": []
}
```

`sample_rows` is `n`. `source.warnings` has `special_values_left_out`, with
`rows` equal to `unestimated_rows`, when `unestimated_rows` is above 0, as in
section 13. The result must be a valid input of section 1. If it is not, the
error is the one of section 9. Adapters may add fields to `source`, and
warnings after these.

**Errors.** A field that is missing, unknown or of the wrong JSON type gives
`invalid_input`. A negative `rows_estimate` or `sample_null_rows`, an entry
with fewer than 1 row, or `T` or `n` above 2^63 - 1 gives `invalid_rows`. A
value that is not in its type's text form, and not special, gives
`invalid_value` or `value_out_of_range` as in section 2. The same value twice
gives `duplicate_value`.

**Example.** An `int4` column with `T` = 1000, and a sample of 15 rows: 2
NULL, 6 at `42`, 2 at `12`, and one each at `1`, `3`, `7`, `20` and `30`.
Then `S` = 13, so a value is common with at least 2 sampled rows:
`42` and `12`. `null_rows` is (2 × 2 × 1000 + 15) / 30 = 133, `12` has 133
rows and `42` has (2 × 6 × 1000 + 15) / 30 = 400. The other values make a
list of `h` = 5, so `m` = 4 and the bounds are positions 0 to 4: `1`, `3`,
`7`, `20` and `30`. `H` is 1000 - 133 - 533 = 334.

The cases in `spec/fixtures/sample/` check this section.

### Reading a sample

An adapter reads the sample in one read-only transaction that it rolls back,
with `DateStyle` set to ISO and `TimeZone` set to UTC for that transaction
only, so the caller's settings and transaction are left as they were. A
`statement_timeout` can bound each query. It takes a target sample size `s`
(30000 by default, which is how many rows `ANALYZE` reads at the default
statistics target) and a cap `C` on the rows it reads (10 × `s` by default).

1. `E` is the planner's estimate of the rows of the table, its partitions and
   its inheritance children: the `Plan Rows` of
   `EXPLAIN (FORMAT JSON) SELECT FROM table`, at least 1. PostgreSQL estimates
   it from the table's size when there are no statistics.
2. The sampling method:
   - When `E ≤ s`, every row is read, without `TABLESAMPLE`.
   - Otherwise the percentage is `p = 100 × s / E`. When `p` is 10 or more,
     `TABLESAMPLE BERNOULLI (p)`: each row is picked on its own, but every page
     is read. Below 10, `TABLESAMPLE SYSTEM (p)`: it reads only about `p`% of
     the pages, but takes every row of each page it picks. BERNOULLI is then
     chosen when it reads at most 10 times as many pages as SYSTEM would.
   - With a seed, `REPEATABLE (seed)`: the same seed picks the same sample from
     the same table, as long as its rows stay on the same pages.
3. At most `C` sampled rows are read, and only each distinct value and its
   count reach the client:
   `SELECT v::text, count(*) FROM (SELECT column AS v FROM table TABLESAMPLE ... LIMIT C) AS s GROUP BY v`.
   For a `text` or `bpchar` column that does not sort by bytes, `column COLLATE "C"` takes
   the place of `column`, so that texts which its own collation calls equal
   are counted apart, as the predicates tell them apart.
4. `T` is `n` when every row was read, and `n × 100 / p`, rounded half up,
   when a sample was taken.
   When the sample reaches the cap (`n = C`), it may hold only the rows read
   first, and `T` is the larger of `E` and `n`.

SYSTEM samples whole pages. When a column's values follow the order of the
rows on disk, such as an increasing key or an insert time, each page holds a
narrow range of values, so the sample tells less about the ranges than its
size suggests. A larger `s` helps, and verify mode measures the real skew.

The adapter adds these fields to `source`:

| Field | Meaning |
|-------|---------|
| `table` | The schema-qualified table name, quoted where SQL needs it |
| `method` | `all`, `bernoulli` or `system` |
| `percent` | `p`, or `null` when every row was read |
| `seed` | The seed, or `null` without one or when every row was read |
| `planner_rows` | `E` |
| `sample_limit` | `C` |
| `planning_ms` | As in section 13 |

When the sample reaches the cap, it adds the warning `sample_limit_reached`,
with `rows` equal to `C`, after the warnings above.

The sample is random, so two runs without a seed can give different plans,
and the estimates have a sampling error on top of the error of section 13,
Accuracy. When every row was read and the cap was not reached, `T` is `n`, so
`scale(c)` is `c` and `H` is `h`. If no value is special and the table has
not changed since, the NULL and value predicates are then exact, and every
range predicate reads within `2 × B` rows of its estimate, as in section 13.

## 15. Exact quantiles

When accuracy matters more than planning time, an adapter can read every row
of the table and build the input of section 1 from exact counts. It reads in
one read-only transaction that it rolls back, as in section 14, with
`DateStyle` set to ISO and `TimeZone` set to UTC for that transaction only,
and a `statement_timeout` can bound each query. The table includes its
partitions and inheritance children. The queries scan the whole table three
times and sort the values that are not common once, so on a large table this
takes far longer than sections 13 and 14.

1. **Counts.** One query counts the rows of the table, the rows where the
   column is NULL and the rows at a special value of section 14. The other
   rows are *ordinary*. Let `R` be their number.
2. **Common values.** An ordinary value is a common value when it has at
   least `⌈R / 10000⌉` rows, and at least 1:
   `GROUP BY column HAVING count(*) >= ⌈R / 10000⌉`. There are at most 10000
   of them, and every candidate of section 4.1 is one, because `N` is at most
   10000. `mcv` has their exact rows, in order of ordinal.
3. **Histogram.** The ordinary values that are not common, in order, make a
   list of `h` rows. When `h` is 0, the histogram is `null`. Otherwise it has
   `m = min(10000, max(1, h - 1))` buckets, and bound `j`, for `j` from 0 to
   `m`, is the value at position `j × (h - 1) / m` of the list, counting from
   0, as in sections 13 and 14. One query reads every bound and counts the
   rows the histogram holds, `H`:
   `count(*)` and `percentile_disc(fractions) WITHIN GROUP (ORDER BY column)`.
   `percentile_disc(f)` returns the value at position `⌈f × h⌉ - 1`, so the
   fraction for position `p` is `(p + 0.5) / h`. Its floating-point rounding
   cannot move it to another position while `h` is below 2^51.

For a `text` or `bpchar` column that does not sort by bytes, every query
groups, compares and sorts `column COLLATE "C"`, and the input has `collate`.

**Result.** The input of section 1, with the NULL rows counted in step 1,
`mcv` and the histogram above, and this `source`:

```json
{
  "statistics": "exact",
  "table": "public.orders",
  "rows": 1060,
  "unestimated_rows": 0,
  "warnings": []
}
```

| Field | Meaning |
|-------|---------|
| `table` | The schema-qualified table name, quoted where SQL needs it |
| `rows` | The rows of the table |
| `unestimated_rows` | The rows at a special value |
| `planning_ms` | In a plan only: as in section 13 |

`source.warnings` has `special_values_left_out`, with `rows` equal to
`unestimated_rows`, when `unestimated_rows` is above 0, as in section 13.

**Example.** A table of 25000 ordinary rows. `⌈25000 / 10000⌉` is 3, so a
value is common with at least 3 rows. Say all but four rows have such values,
and the four are `1`, `5`, `5` and `9`. Then `h` is 4. Then `m` is 3, the
positions are 0, 1, 2 and 3, and the bounds are `1`, `5`, `5` and `9`, read
with the fractions 0.125, 0.375, 0.625 and 0.875.

**Accuracy.** When the table does not change during or after planning, the
NULL and value predicates are exact, and every range predicate reads within
`2 × B` rows of its estimate, where `B = ⌈H / m⌉`, by the argument of
section 13, Accuracy. A table with fewer than 10000 ordinary rows has no
histogram, because every value has at least 1 row and is common, so all of
its predicates are exact. A table that changes between the queries can make
`H` differ from `h`, but the input stays valid, because `H` is counted by the
query that reads the bounds, and that query leaves out the common values.

## 16. Hash predicates

A column whose type has no order the planner can use, such as `boolean` or
`jsonb`, can still be split by hashing its values: each predicate takes
one remainder of a hash of the value's text. No index on the column can serve
such a predicate, so every partition's query reads the whole table, and `N`
predicates read it `N` times. Where the type allows them, the ranges of
sections 3 to 5 are the better choice.

**Input.** One JSON object:

| Field | Meaning |
|-------|---------|
| `column` | As in section 1 |
| `type` | The column's type as the database names it, such as `uuid` or `character varying(20)`. Not empty, and without the character U+0000. It is copied to the output and not otherwise read |
| `partitions` | `N`, 1 to 10000 |
| `null_rows` | Rows where the column is NULL. At least 0 |
| `non_null_rows` | `R`, the other rows. At least 0. `total_rows`, `null_rows + R`, must be at most 2^63 - 1 |
| `source` | Optional, as in section 1 |

**Predicates.** The NULL predicate, then one predicate of kind `hash` for each
remainder `i` from 0 to `N - 1`, in order:

```sql
((pg_catalog.hashtextextended("c"::text, 0) % N) + N) % N = i
```

The column is quoted as in section 5, and `N` and `i` are written as
integers. `hashtextextended` returns a `bigint`, and PostgreSQL's `%` keeps
the sign of the dividend, so `h % N` lies between `-N` and `N`, exclusive.
Adding `N` and taking the remainder again gives a number from 0 to `N - 1`.
The plan always has `N` hash predicates, even when `R` is smaller than `N`.
These predicates have parentheses, but no `OR`, so they still combine with
other conditions using `AND` as they are.

**Estimates.** The hash spreads values, not rows. The predicate for remainder
`i` is estimated at `(i + 1) × R / N - i × R / N` rows, as if every value had
the same number of rows; they add up to `R`. All rows of a value have the same
hash, so a value with many rows makes its remainder larger, and no hash plan
can split it. The estimates cannot show this. Verify mode with counts
measures the real sizes.

**Every row exactly once.** For a NULL value, `hashtextextended` returns
NULL, so every hash predicate is NULL and only `c IS NULL` matches. For any
other value, the expression is one number from 0 to `N - 1`, so exactly one
hash predicate matches, as long as the value has the same text in every
partition's query. The text form of some types depends on settings of the
session:

- `TimeZone` for `timestamptz`;
- `DateStyle` and `IntervalStyle` for dates, times and intervals;
- `extra_float_digits` for `real` and `double precision`;
- `lc_monetary` for `money`;
- `bytea_output` for `bytea`.

The queries of one Spark read share a JDBC URL. The PostgreSQL JDBC driver sets
`DateStyle` and `extra_float_digits` for every connection, but it takes
`TimeZone` from each executor's JVM. So for a `timestamptz` column, fix it in
the URL, for example with `options=-c%20TimeZone=UTC`. Verify mode runs every
predicate in one session, so it checks the plan, but not the settings of the
readers.

**Warnings.** In this order:

| Code | Fields | When |
|------|--------|------|
| `full_scans` | none | Always: every hash predicate reads the whole table |
| `nulls_exceed_share` | `rows` | As in section 8 |
| `no_rows` | none | As in section 8 |

**Output.** The object of section 10, with `type` as given, no `scale`, and
`planned_partitions` equal to `N`. The skew score follows section 7. A hash
predicate is
`{"kind": "hash", "remainder": i, "sql": "...", "estimated_rows": ...}`.

**Errors.** A field that is missing, unknown or of the wrong JSON type gives
`invalid_input`. A column name that is empty or contains U+0000 gives
`invalid_column`, and a type that does gives `unsupported_type`. `partitions`
outside 1 to 10000 gives `invalid_partitions`. A negative row count, or a
`total_rows` above 2^63 - 1, gives `invalid_rows`.

**Example.** A `uuid` column `session_id` with 10 NULL rows and 1000 others,
and `N` = 4. The plan is `"session_id" IS NULL` with 10 rows, then four
predicates of 250 rows each, the first of them
`((pg_catalog.hashtextextended("session_id"::text, 0) % 4) + 4) % 4 = 0`.
The skew score is (2 × 250 × 4 × 1000 + 1010) / 2020 / 1000 = 0.990, and the
warning is `full_scans`.

The cases in `spec/fixtures/hash/` check this section.

## 17. Choosing a strategy

An adapter can choose the strategy itself: the cheapest one that gives a plan
to trust. The statistics of section 13 cost a few catalog queries, a sample
(section 14) about as many rows as it reads, and hash predicates
(section 16) one count, with a full scan for every partition of the read.
Exact quantiles (section 15) are never chosen: only the caller knows when
reading every row is worth it.

The first row of this table that applies chooses:

| Reason | When | Strategy |
|--------|------|----------|
| `unsupported_type` | The column's type is not in section 2, and the caller did not ask for ranges | hash predicates |
| `filter_given` | The read is filtered ([section 18](#18-filtered-reads)), and the statistics describe the whole table | sample |
| `collation_not_bytes` | The column is `text` or `bpchar` and does not sort by bytes (section 2), so its statistics are in another order (section 13) | sample |
| `statistics_missing` | Reading the statistics fails with the error that `ANALYZE` must run first (section 13, Reading the statistics) | sample |
| `statistics_stale` | The converted statistics have the warning `stale_statistics`: more than a tenth of the rows changed since `ANALYZE` | sample |
| `statistics_unchecked` | `modified_since_analyze` is `null`, so the changes since `ANALYZE` are not known, as for a table with partitions or inheritance children | sample |
| `statistics_fresh` | Otherwise | statistics |

When the caller asked for ranges, a type not in section 2 is the error
`unsupported_type`, as for the other strategies. The thresholds are those of
section 13, so `auto` reads a sample exactly when the statistics would warn,
or could not tell.

The plan's `source` is the chosen strategy's, with one more field:

```json
"auto": {"strategy": "sample", "reason": "statistics_stale", "message": "..."}
```

`strategy` is `statistics`, `sample` or `hash`, and `reason` is the row of the
table. As elsewhere, the message wording is not part of the contract.
`planning_ms` includes the time spent choosing.

## 18. Filtered reads

A read can take part of a table, such as the last 90 days, with a filter: a
SQL condition that Spark's read adds to every predicate. The predicates are
planned for the rows the filter keeps, and verify mode checks those rows.

The filter is SQL from the caller, and an adapter runs it as it is. Only the
caller can know whether it is safe, so it must come from someone the caller
trusts, never from a user of the caller's program. An adapter keeps two
guarantees all the same:

- Every query that holds the filter, or a predicate, runs as one statement:
  a `;` inside it cannot start another, which could end the read-only
  transaction. PostgreSQL's extended query protocol guarantees this.
- The filter is placed in parentheses, on lines of its own, so a filter
  that uses `OR`, or ends in a `--` comment, keeps its meaning next to the
  rest of the query. These are not a defence: a filter that closes the
  parenthesis itself can still change the query, which is why it must be
  trusted.

Each strategy treats the filter like this:

| Strategy | With a filter |
|----------|---------------|
| Statistics (section 13) | `pg_stats` describes the whole table, so the estimates ignore the filter. The predicates still cover every row it keeps, but each can read more or fewer rows than its estimate. `source.warnings` has `filter_ignored`, with the filter as `where`, after the warnings of section 13 |
| Sample (section 14) | `E` is the planner's estimate of the rows the filter keeps: `EXPLAIN (FORMAT JSON) SELECT FROM table WHERE (filter)`. The sample reads `FROM table TABLESAMPLE ... WHERE (filter)`, so `n` and `T` count the rows the filter keeps |
| Exact quantiles (section 15) | Every query reads `FROM table WHERE (filter)` |
| Hash predicates (section 16) | The count reads `FROM table WHERE (filter)` |
| Choosing a strategy (section 17) | The statistics are never chosen: the row `filter_given` comes after `unsupported_type` and reads a sample |

The plan's `source` has the filter as `where`. Verify mode (section 6) checks
`FROM table WHERE (filter)`: every row the filter keeps matches exactly one
predicate, and each count is of the rows the predicate and the filter both
keep.

To read with the plan, Spark must apply the same filter. Either add it to
each predicate, as `(predicate) AND (filter)`, or read from a subquery that
applies it, such as `(SELECT * FROM table WHERE filter) AS t`.
