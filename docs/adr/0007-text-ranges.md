# 7. Range predicates for text columns, in byte order

- Status: accepted
- Date: 2026-12-01

## Context

The range planner splits the types of spec section 2. Each value maps to an
integer ordinal, and the planner works on ordinals only. A `text` or
`varchar` column gets hash predicates (section 16), so every partition's
query reads the whole table, although text keys are common: order numbers,
codes, email addresses, names. ADR 0004 left text for a decision of its own,
because it differs from every type the planner splits now in two ways.

**Order.** PostgreSQL compares two texts with the column's collation:

- With the `C` collation, it compares the bytes. In a UTF-8 database that is
  the order of the Unicode code points, which any implementation can
  reproduce: Python's `str` and Rust's `str` compare the same way. The
  libc `C.UTF-8` collation, the builtin `pg_c_utf8` collation of
  PostgreSQL 17 and `ucs_basic` sort the same way.
- Every other collation, such as `en_US.UTF-8` from libc or an ICU locale,
  follows rules from a library and its version that no implementation of the
  spec could reproduce from the values alone. Most databases use one of these
  by default.
- A predicate can choose its order: `"c" COLLATE "C" < 'b'` compares bytes
  whatever the column's collation. A B-tree index serves it only if the
  index has the same collation, so an index on the column in another
  collation does not help, but an index on `("c" COLLATE "C")` does.
- `pg_stats` gives the histogram in the column's collation. For a column in
  another collation it is not in byte order, so section 13 cannot read it.
  A sample (section 14) and exact quantiles (section 15) can sort in byte
  order themselves.

**Width.** Every ordinal so far is a fixed-width number, and section 3
interpolates between ordinals. A text has no fixed width. An ordinal from
its first bytes or characters, read as a number, gives the same ordinal to
every value that shares that prefix: `ORD-000123` and `ORD-000124`, or every
URL that starts with `https://`. Such values would look equal to the planner,
and an MCV list could hold two of them. An ordinal from a point between two
texts can also spell no valid text, such as half a UTF-8 character.

There is another ordinal that needs no width: the texts the planner sees are
all in its input, the MCVs and the histogram bounds. Sort the distinct ones
in byte order and give each its position, from 0. Section 3's arithmetic
then works unchanged on these positions:

- Two neighbouring texts have neighbouring ordinals, so there is no ordinal
  between them, and every split point is a text from the input: a value
  PostgreSQL saw. Interpolation still decides which bound of a bucket a
  split point takes, and a bucket that holds MCVs gets ordinals for them
  between its bounds.
- The predicates compare the column with those texts, so section 6 holds as
  for every type: each row, including texts that are not in the input, falls
  between two neighbouring split points in byte order.
- A split point can be off by at most a bucket's rows. With `pg_stats` at
  the default statistics target, a bucket holds about 1% of the histogram's
  rows; exact quantiles have up to 10000 buckets.
- The ordinals run from 0 to the number of distinct texts less one, far below
  2^63, so section 2's "Why integers" bound holds.

We compared four options for the order. Each uses these position ordinals.

**A. Byte order, for every column.** The spec orders text by bytes.
Columns whose collation sorts by bytes (`C`, `POSIX`, `C.UTF-8`,
`pg_c_utf8`, `ucs_basic`) get plain predicates. Other columns get predicates
with `COLLATE "C"`.

- One order in the spec, which both implementations check themselves, as
  they check the order of every other type.
- Every text column can be split, and each row still matches exactly one
  predicate.
- For a column in another collation, only an index on `("c" COLLATE "C")`
  serves the predicates, and the statistics strategy does not apply: the
  adapter reads a sample or exact quantiles, in byte order.

**B. Byte order, for columns that sort by bytes only.** As A, but a column in
another collation is the error `unsupported_type`, with a message that names
its collation.

- Simplest: no `COLLATE` clause and no rule for the statistics.
- Most columns in a database with a locale collation are refused.

**C. The column's own collation.** The adapter asks PostgreSQL for the order
of the input's texts, and the input carries each text's position.

- Plain predicates and the column's own index, with every strategy, for every
  column.
- Neither implementation can check the order, the input format gains a
  position for each text, and `pg_stats` files for the Rust command line
  must carry the positions, which only a database can compute.

**D. No ranges for text.** Text columns keep hash predicates.

- Nothing changes, and the reasons are written down.
- Text columns keep reading the whole table once per partition.

## Decision

Option A. The range planner splits `text` and `varchar` columns in byte
order, with each text's position among the input's distinct texts as its
ordinal. A column whose collation does not sort by bytes gets predicates
with `COLLATE "C"`.

- The spec goes to a new minor version. Section 2 adds `text`: its order
  (code points, which is UTF-8 byte order), its position ordinals, and its
  text form, any string without NUL. The input is JSON, so a text can hold
  any character, and an unpaired surrogate (`\ud800`) or a NUL is
  `invalid_value`.
- Section 5 writes a text literal quoted, with each `'` doubled. A text with
  a backslash is written as an `E'...'` literal with each backslash doubled,
  so it reads the same whatever `standard_conforming_strings` is. When the
  input says so, the column is written `"c" COLLATE "C"` in each comparison.
- Sections 13, 14 and 15 read text values as they are, from quoted array
  elements (section 12) or from rows. Section 13 applies to a column that
  sorts by bytes only. For any other column, sections 14 and 15 sort and
  group the values with `COLLATE "C"`, and section 17 chooses a sample, with
  a reason of its own.
- The adapter accepts `text` and `varchar` columns in a UTF-8 database and
  reads each column's collation from the catalog.
- Both implementations pass the same new fixtures, byte for byte, as for
  every other type.

## Consequences

- `--strategy auto` chooses ranges for a text column, where it chose hash
  predicates before. For a column that does not sort by bytes, ranges help
  only with an index on `("c" COLLATE "C")`. Without one, each partition
  still reads the whole table, as with hash predicates; the plan warns, and
  the README shows how to create the index. `--method hash` still plans hash
  predicates.
- A text's ordinal depends on the other texts of the same input, so unlike
  every other type it is not a property of the value alone. The codec for
  text is built from each input, and fixtures show texts, never their
  ordinals.
- Split points are texts PostgreSQL saw. Between two neighbouring ones the
  planner cannot split, so a range between two dominant values with no
  histogram bound between them stays one range, and the plan warns
  `fewer_partitions` as for any other type.
- A split point is as long as the text it came from. `ANALYZE` leaves out
  values wider than 1024 bytes, but a sample or exact quantiles can choose a
  long text, and the predicate then contains it.
- `char(n)` (`bpchar`), which ignores trailing spaces when it compares,
  `citext`, `name`, other encodings than UTF-8, and other types without a
  byte order, such as `jsonb` and arrays, are not part of this decision.
- The work is one change to the spec, the Python core, the Rust crate and
  the fixtures, and one to the PostgreSQL adapter, with integration tests for
  a column in `C` and one in another collation.
