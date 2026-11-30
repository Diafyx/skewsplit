# 6. Range predicates for float columns, on the bits of the value

- Status: accepted
- Date: 2026-11-30

## Context

The range planner splits the types of spec section 2: the integers,
`numeric` with a scale, `date`, `timestamp`, `timestamptz` and `uuid`. Each
value maps to an integer ordinal, and the planner works on ordinals only. A
column of any other type gets hash predicates (section 16), or the error
`unsupported_type`. ADR 0002 lists floating point among the types without an
ordinal mapping, so `real` (`float4`) and `double precision` (`float8`)
columns get hash predicates today, and every partition's query reads the
whole table.

A float column fits the planner's model better than ADR 0002 assumed:

- A finite IEEE 754 value has an integer that sorts like it. Read the bits as
  sign and magnitude: the magnitude bits, as an unsigned integer, increase
  with the absolute value, so the ordinal is the magnitude for a positive
  value and minus the magnitude for a negative one. `-0` and `0` both get 0,
  and PostgreSQL treats them as equal. For `float8` the ordinals run from
  -9218868437227405311 to 9218868437227405311 (the largest finite value), so
  a difference stays below 2^64 and section 2's "Why integers" bound holds
  with no wider arithmetic. For `float4` they run from -2139095039 to
  2139095039.
- PostgreSQL's other float values are `NaN`, `Infinity` and `-Infinity`.
  It sorts `NaN` above every other value and treats all `NaN`s as equal, so
  the three are totally ordered with the finite values. `numeric` has the
  same three, and dates and timestamps have `infinity` and `-infinity`.
  Sections 13 and 14 already call these special values: they have no
  ordinal, they are left out of the estimate with the warning
  `special_values_left_out`, and section 6 shows that their rows still match
  exactly one predicate.
- Floats have a default B-tree operator class, so `ANALYZE` gathers most
  common values and a histogram for them. A sample (section 14) and exact
  quantiles (section 15) work the same way.
- PostgreSQL 12 and later print the shortest text that reads back as exactly
  the same value, when `extra_float_digits` is 1 or more, which section 13
  already requires. Each value has one such text, so the input can require it
  as it requires one form for `uuid`. Section 13 already reads such texts as
  exact decimals, for `reltuples`, `null_frac` and the frequencies, which are
  non-negative `real` values in the same layout: `0.25`, `1e-05`, `1.5e+07`.

Two details decide whether the predicates stay correct:

- **Literals need a cast.** A bare number such as `0.1` is a `numeric`
  constant. PostgreSQL compares a `real` column with it as `double
  precision`, and `0.1` as `real` is not equal to `0.1` as `double
  precision`. So `"x" = 0.1` would match no row of the value `0.1` in a
  `real` column, and a dominant value's rows would fall into no predicate.
  `'0.1'::float4` compares as `real` and matches them.
- **Estimates inside a bucket.** Section 3 interpolates linearly between
  ordinals. With bit ordinals that is linear in the value within a power of
  two and close to logarithmic across powers of two, so a split point inside
  a wide bucket can be placed at a different value than linear interpolation
  of the values would choose. The estimate error stays within the bucket, as
  for every type, and the coverage does not depend on it.

We compared three options.

**A. Ranges on bit ordinals, with special values left out.** Finite values
get the ordinal above. `NaN`, `Infinity` and `-Infinity` are special values,
as for `numeric`.

- One rule for special values across every type that has them.
- No change to the planner or its arithmetic: only a codec per type, and the
  list of special values in sections 13 and 14.
- The rows at special values are not in the estimate, so a column with many
  of them warns, as a `numeric` column does today.

**B. Ranges on bit ordinals, with special values as ordinals.**
`-Infinity` gets the ordinal below the smallest finite value, `Infinity` the
one above the largest, and `NaN` the one above that.

- The rows at special values count in the estimate.
- Two rules for special values: floats would estimate them, while `numeric`,
  dates and timestamps leave them out. A split point could also land on
  `Infinity` or `NaN`, which the text form and the literals would then need
  to handle.

**C. No ranges for floats.** Float columns keep hash predicates.

- Nothing changes, and the reasons are written down.
- Float columns keep reading the whole table once per partition.

## Decision

Option A. The range planner splits `float4` and `float8` columns, with the
finite value's sign and magnitude bits as the ordinal, and `NaN`,
`Infinity` and `-Infinity` as special values.

- The spec goes to version 1.3. Section 2 adds `float4` and `float8`, with
  their ordinals, limits and text form: the shortest digits that read back as
  the same value, laid out as PostgreSQL prints them. `-0` reads as ordinal 0,
  which is written `0`. Section 5 writes their literals quoted, with a cast:
  `'0.1'::float4` and `'0.1'::float8`.
- Sections 13 and 14 add `NaN`, `Infinity` and `-Infinity` as the special
  values of `float4` and `float8`.
- The Python core and the Rust crate add a codec for each type. The Python
  adapter accepts `real` and `double precision` columns for every strategy.
- Both implementations pass the same new fixtures, byte for byte, as for
  every other type.

## Consequences

- `--strategy auto` (section 17) chooses ranges for a float column, where it
  chose hash predicates before. Its rule is unchanged. `--method hash` still
  plans hash predicates for a float column.
- Neither Python's nor Rust's default printing of floats is PostgreSQL's
  layout, so each implementation lays out the shortest digits itself. Both
  must read `float4` text exactly: in Python, reading it as a `float` and then
  rounding to 32 bits rounds twice, which the codec must avoid or prove
  harmless. The spec states the exact layout, an integration test checks it
  against PostgreSQL's output, and the property and differential tests check
  that every value reads back to itself.
- No arithmetic changes, so the spec, the fixtures, both codecs and the
  adapter can change in one pull request, as long as both implementations
  pass the fixtures from the start.
- This decision replaces ADR 0002's view that floating point has no ordinal
  mapping. The README's Limitations and any docstring that names floats as
  hash-only change with the implementation.
- `numeric` without a declared scale is not part of this decision, and
  neither are `text` and `varchar`, whose order depends on the collation and
  which have a decision of their own.
