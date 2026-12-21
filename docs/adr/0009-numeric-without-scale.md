# 9. Range predicates for numeric columns without a declared scale

- Status: accepted
- Date: 2026-12-21

## Context

The range planner splits the types of spec section 2. Each value maps to an
integer ordinal, and the planner works on ordinals only. For `numeric` the
ordinal is the value times 10^`scale`, where `scale` is the column's declared
scale: `numeric(12,2)` has scale 2, so `12.5` has ordinal 1250. A column
declared as plain `numeric`, with no precision and no scale, is the error
`unsupported_type`, unless the plan uses hash predicates (section 16), and
then every partition's query reads the whole table. ADR 0006 left these
columns for a decision of their own.

They are common: keys and amounts declared as plain `numeric`, and tables
moved from other databases whose number type maps to it. What PostgreSQL
does with them:

- A value can have up to 131072 digits before the point and up to 16383
  after it.
- Each value keeps its own number of digits after the point, its display
  scale. `1.5` and `1.50` are equal, compare as equal, and print differently.
  The result of a division gets at least 16 significant digits:
  `1::numeric / 3` is `0.33333333333333333333`.
- PostgreSQL prints a `numeric` in plain decimal, never with an exponent,
  so section 2's text form for `numeric` still reads every finite value.
- `NaN`, `Infinity` and `-Infinity` sort as they do for a declared `numeric`,
  and sections 13 to 15 already leave them out of the estimates, as special
  values.

So a column has no single scale, but its input has one: the values the
statistics, the sample or the exact quantiles show. Their **input scale** is
the most digits after the point that any of them needs, leaving out trailing
zeros, so `12.50` needs 1. With it, the ordinal is the value times
10^(input scale), and section 3's arithmetic works as for a declared scale.
Two things limit this:

- **Width.** Ordinals of a declared `numeric` stay within 64 bits, which
  hold any 18 digits. Both implementations already compute
  with signed 128-bit ordinals for `uuid`, which hold any 38 digits, and the
  wider products that section 2's "Why integers" describes for `uuid`.
  Values with more digits than that, or a column where one long fraction,
  such as a division's result, meets large values, do not fit.
- **Values outside the input.** Rows the input never saw can have more digits
  after the point than the input scale. That changes no predicate: section 6
  needs only that the comparison operators order the column, so each row
  still falls between two neighbouring split points.

For an input whose ordinals do not fit, ADR 0007 already has an ordinal that
needs no width: sort the distinct values and give each its position, from 0.
Every split point is then a value of the input.

We compared four options:

**A. The input scale, with positions as a fallback.** When every value of
the input, times 10^(input scale), fits in a signed 128-bit integer, those
are the ordinals. Otherwise each value's ordinal is its position among the
input's distinct values, in numeric order.

- Keys and amounts, the common case, split exactly as a declared `numeric`
  does: a split point can fall anywhere between two values.
- No input is refused for its width.
- Two ways to map values, though the second is the one `text` already uses.

**B. The input scale only.** As A, but an input that does not fit is the
error `value_out_of_range`, and `--method hash` is the way out.

- One way to map values.
- A column with one long fraction among large values cannot be split.

**C. Positions only.** Every input uses positions, as `text` does.

- Never refuses an input, with one mapping.
- Every split point is a value PostgreSQL saw. With the default statistics
  target, `pg_stats` shows about 100 histogram bounds, so a plan from the
  statistics gets at most about 100 ranges, and each split point can be off
  by up to one bucket's rows.

**D. No ranges.** These columns keep hash predicates.

- Nothing changes, and the reasons are written down.
- These columns keep reading the whole table once per partition.

We also considered a scale that the caller gives. A value with more digits
than that scale could then not be read without rounding, and the caller
would have to know the data to choose it.

## Decision

Option A. The range planner splits `numeric` columns without a declared
scale, with the input scale when every ordinal fits in a signed 128-bit
integer, and with positions otherwise.

- The spec goes to a new minor version. In section 1, `scale` becomes
  optional for `numeric`; without it, the column has no declared scale, and
  the input is no longer `unsupported_type`.
- Section 2 defines the input scale, the two kinds of ordinal and the rule
  that chooses between them. An input without values has input scale 0.
- Without a declared scale, `MIN` and `MAX` are the limits of a signed
  128-bit integer, as for `uuid`. A declared `numeric` keeps its 64-bit
  limits: section 4.3 can choose a split point at `MAX`, so widening them
  could change the plan of an input that is valid today, which section 11
  counts as a major change.
- Without a declared scale, a value may have any number of digits after the
  point. Output values are written without trailing zeros after the point,
  and without the point when nothing follows it, with either kind of
  ordinal, so two equal values have one form. (The first version of this
  record wrote values with scaled ordinals with exactly the input scale's
  digits. The spec of #192 chose the shorter form, because then a value's
  text does not depend on the other values: the sample conversion writes
  values from one set of values that the planner then reads as another.)
- Sections 13, 14 and 15 read these values as they read a declared
  `numeric`, with the same special values.
- The adapter accepts `numeric` columns whose type modifier is -1 and gives
  them no `scale`.
- Both implementations pass the same new fixtures, byte for byte, as for
  every other type.

## Consequences

- `--strategy auto` chooses ranges for these columns, where it chose hash
  predicates before. `--method hash` still plans hash predicates.
- The ordinals of an undeclared `numeric` depend on the whole input, as they
  do for `text`: the input scale, and with positions each value's place.
  The codec is built from each input, and the fixtures show values, never
  their ordinals.
- One new value with a long fraction can raise the input scale, or switch a
  column's next plan to positions. Either plan matches every row exactly
  once; with positions, the split points are coarser and the plan can have
  fewer ranges, with the warning `fewer_partitions` when it has fewer than
  requested.
- With positions, a split point is as long as the value it came from, and
  the predicate contains it.
- The Rust crate needs no new dependency. It reads a value into an `i128`
  and detects overflow, which chooses positions, and it orders values for
  positions by comparing their digits as text, so it never needs a number
  wider than 128 bits.
- The spec fixture `error-unsupported-type-missing-scale.json` no longer
  describes an error, and changes with the implementation. A `scale` outside
  0 to 1000, or a `scale` for another type, is still `unsupported_type`.
- `char(n)` has a decision of its own (issue #191).
- The work is one change to the spec, the Python core, the Rust crate and
  the fixtures, and one to the PostgreSQL adapter, with integration tests for
  a plain `numeric` column, one whose values need positions, and one with
  `NaN`.
