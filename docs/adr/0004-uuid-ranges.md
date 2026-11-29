# 4. Range predicates for uuid columns, on the full 128-bit value

- Status: accepted
- Date: 2026-11-29

## Context

The range planner splits the types of spec section 2: the integers,
`numeric` with a scale, `date`, `timestamp` and `timestamptz`. Each value
maps to an integer ordinal, and the planner works on ordinals only. A column
of any other type gets hash predicates (section 16), or the error
`unsupported_type`.

`uuid` primary keys are common. With hash predicates, no index can serve a
partition's query, so a read in 16 partitions scans the whole table 16 times.
Range predicates such as `"id" >= '...'::uuid AND "id" < '...'::uuid` can use
the column's index, as they do for the other types.

A `uuid` fits the planner's model:

- PostgreSQL orders `uuid` values by their 16 bytes, which is the order of the
  unsigned 128-bit numbers they spell, most significant byte first.
- `uuid` has a default B-tree operator class, so `ANALYZE` gathers most common
  values and a histogram for it, and `pg_stats` shows them. A sample (section
  14) and exact quantiles (section 15) work the same way.
- PostgreSQL prints a `uuid` in one form: 32 lowercase hexadecimal digits in
  groups of 8, 4, 4, 4 and 12, such as `0190f3c2-5b7e-7c1a-9e0b-3d2f4a6b8c9d`.
  Every 128-bit number is a valid `uuid`, so a split point is one too.
- Random (version 4) values spread evenly. Time-ordered values, such as
  version 7 from PostgreSQL 18's `uuidv7()`, follow the rate of inserts, which
  is rarely even: that is the skew the histogram measures.

Section 11 names a `uuid` column as its example of a minor change: 1.1 to 1.2.

The difficulty is the size of the numbers. Section 2, "Why integers", relies
on the largest intermediate product being a row count (below 2^63) times an
ordinal difference (below 2^64), which fits in a signed 128-bit integer. The
Rust crate keeps ordinals in `i128` for that reason
(`rust/src/codecs.rs`). A `uuid` difference can be close to 2^128, so the
product can be close to 2^191. Python's integers have no limit, so only the
crate is affected.

We compared three options.

**A. Ranges on the full 128-bit value.** The ordinal of a `uuid` is its
128-bit number minus 2^127, so ordinals run from -2^127 to 2^127 - 1: exactly
the range of `i128`.

- Plans are exact, with the same model as every other type: one ordinal per
  value, and the rows of a common value at its ordinal.
- The crate's public `i128` ordinals, such as `Codec::min_ordinal`, keep their
  type.
- The crate must widen the few calculations that can leave `i128`: the
  difference of two ordinals (below 2^128), the bucket interpolation of section
  3 (a product below 2^191, divided by a difference), the midpoint of the
  split-point search, and `MAX + 1`, which is 2^127 for `uuid`. The standard
  library has no integer wider than 128 bits, and the crate has no
  dependencies, so this is code of our own, as `rust/src/decimal.rs` already is
  for the conversion of `pg_stats`. Property tests must check it against
  Python's integers.

**B. Ranges on a 64-bit prefix.** The ordinal of a `uuid` is its first 8
bytes, so the existing arithmetic holds.

- Different values can share an ordinal, so a common value is no longer one
  point of the estimate (section 3), and two common values can be the error
  `duplicate_value`.
- A dominant value's predicate `col = value` needs the full value, so values
  and ordinals would have to be kept apart through the whole planner.
- It saves the wider arithmetic, but it changes the planner's model for one
  type, in both implementations.

**C. No ranges for `uuid`.** A `uuid` column keeps hash predicates, and the
README suggests splitting on another column when full scans cost too much.

- Nothing changes, and the reasons are written down.
- The common case of a `uuid` key keeps reading the whole table once per
  partition, or needs a second column that the table may not have.

## Decision

Option A. The range planner splits `uuid` columns, with the ordinal the
value's 128-bit number minus 2^127.

- The spec goes to version 1.2. Section 2 adds `uuid`, with its text form,
  its ordinals and a new bound in "Why integers": the largest product is below
  2^63 × 2^128 = 2^191. Section 5 writes its literals as `'...'::uuid`.
- The Python core adds a `uuid` codec. The Python adapter accepts `uuid`
  columns for every strategy.
- The Rust crate adds the same codec and widens the calculations listed under
  option A, with no new dependency.
- Both implementations pass the same new fixtures, byte for byte, as for
  every other type.

## Consequences

- `--strategy auto` (section 17) chooses ranges for a `uuid` column, where it
  chose hash predicates before. Its rule is unchanged: it chooses hash
  predicates for a type that ranges do not split, and `uuid` becomes one they
  split. `--method hash` still plans hash predicates for a `uuid` column.
- The opening of section 16, the README and the docstrings that name `uuid`
  as a type without a usable order change to `text` or `boolean`. The hash
  fixtures keep `uuid` as their type: section 16 copies the type and does not
  read it.
- The new fixtures need the Rust crate to read `uuid`, so the crate's codec
  and arithmetic come first, in a pull request of their own with Rust tests.
  The spec, the fixtures and the Python core follow together, so that both
  implementations pass the fixtures from the start.
- The wider arithmetic in the crate is new code on the planner's main path.
  The property tests compare it with Python's integers, and the nightly
  mutation and differential runs cover it.
- `text` and `varchar` columns are not part of this decision. Their order
  depends on the column's collation, so a range plan for them needs a
  decision of its own.
