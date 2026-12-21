# 10. Range predicates for char(n) columns

- Status: accepted
- Date: 2026-12-21

## Context

The range planner splits `text` and `varchar` columns in byte order, with
each text's position among the input's distinct texts as its ordinal
(ADR 0007). A `char(n)` column, `bpchar` in PostgreSQL's catalog, is the
error `unsupported_type`, unless the plan uses hash predicates (section 16),
and then every partition's query reads the whole table. Fixed-width codes,
such as country, currency and product codes, are often stored as `char(n)`,
and tables moved from other databases keep the type. ADR 0007 left it for a
decision of its own, because it compares differently from `text`.

What PostgreSQL does with `char(n)`:

- It pads each value with spaces to `n` characters when it stores it. A
  column of type `bpchar` without a length keeps values as given.
- It compares two values without the spaces (U+0020 only) at their ends:
  `'ab'` equals `'ab  '`. With the `C` collation, it then compares the bytes,
  and a value that another one starts with comes first. So the order is the
  byte order of the values without their trailing spaces. That is not the
  byte order of the padded values: in `char(2)`, `'a'` is stored as `'a '`,
  and `'a\t'` (a tab, U+0009, below the space) sorts after `'a'` as
  `char(2)`, but before `'a '` as text. A B-tree index on the column uses
  the same comparison.
- Collations work as for `text`: `"c" COLLATE "C" < 'ab'` compares in byte
  order whatever the column's collation, an index serves it only if it has
  that collation, and `pg_stats` gives the histogram in the column's own
  collation.
- `pg_stats` prints each value padded to `n`, so array text from
  `most_common_vals` and `histogram_bounds` has trailing spaces. A cast to
  `text` removes them: `v::text` in a sample's or the exact quantiles'
  query gives `'ab'`.
- A quoted literal without a cast takes the type of the column it is
  compared with, so `"c" < 'ab'` compares as `char(n)`, trailing spaces
  ignored.

So ADR 0007's ordinals carry over once the trailing spaces are gone: sort
the input's distinct values, without their trailing spaces, in byte order,
and give each its position. Two values that differ only in trailing spaces
are one value, as in PostgreSQL.

We compared three options:

**A. A new type in the spec, `bpchar`.** Section 2 adds `bpchar`: a value is
any text, read without the spaces at its end, and ordered and given
ordinals as `text` is. Every value the planner writes has no trailing
spaces. Literals and `collate` work as for `text`.

- Both implementations read `pg_stats` array text as PostgreSQL prints it,
  padded, so the Rust command line plans from a `char(n)` column's
  statistics file as the adapter does.
- The plan names the type the column has, and both implementations check
  the order themselves, as they do for every other type.
- The same amount of work as `text` was: the spec, both cores and the
  fixtures, then the adapter.

**B. The adapter only.** The spec does not change. The adapter removes the
trailing spaces as it reads the values, including those from `pg_stats`,
and plans the column as `text`.

- Less work: one change, to the adapter.
- The plan says `text` for a `char(n)` column.
- A `pg_stats` file from a `char(n)` column, given to the Rust command line
  as it is, holds padded values. Where a value has a character below the
  space before its padding, their byte order is not PostgreSQL's, and
  planning fails with `invalid_histogram`.

**C. No ranges.** These columns keep hash predicates.

- Nothing changes, and the reasons are written down.
- These columns keep reading the whole table once per partition.

We also considered `text` with a flag in the input, such as `"pad": true`,
in place of a new type. It is the same work as A, and a type name says what
the column is.

## Decision

Option A. The range planner splits `char(n)` columns, with the new spec type
`bpchar`, ordered and given ordinals as `text` after the spaces at the end of
each value are removed.

- The spec goes to a new minor version. Section 2 adds `bpchar`: its text
  form is that of `text`, and a value is the text without its trailing
  spaces (U+0020 only). The order, the position ordinals, `MIN` and `MAX`
  are those of `text`, on these values. Two values of an input that are
  equal without their trailing spaces are the error `duplicate_value`, as
  `1.5` and `1.50` are for `numeric`.
- Every value the planner writes, in a predicate, a warning or the result
  of a conversion, has no trailing spaces, so equal values have one form.
- Section 5 writes a `bpchar` literal as a `text` one: quoted, with no cast.
  It takes the column's type, so it compares as `char(n)`.
- `collate` is allowed for `bpchar`, and the rule of ADR 0007 carries over
  unchanged: a column whose collation does not sort by bytes gets predicates
  with `COLLATE "C"`, its statistics are not read, and section 17 chooses a
  sample with the reason `collation_not_bytes`.
- Section 12 reads `bpchar` array elements as it reads `text` ones, and the
  codec then removes the trailing spaces. Sections 13, 14 and 15 read
  `bpchar` values as they read `text` ones.
- The adapter gives `char(n)` and `bpchar` columns of a UTF-8 database the
  type `bpchar`, and reads each column's collation as for `text`.
- Both implementations pass the same new fixtures, byte for byte, as for
  every other type.

## Consequences

- `--strategy auto` chooses ranges for a `char(n)` column, where it chose
  hash predicates before. For a column that does not sort by bytes, ranges
  help only with an index on `("c" COLLATE "C")`, as for `text`, and the
  plan warns when there is none. `--method hash` still plans hash
  predicates; they hash `"c"::text`, which has no trailing spaces, so they
  do not change.
- A `bpchar` value's ordinal depends on the other values of the input, as
  for `text`. The codec is built from each input, and the fixtures show
  values, never their ordinals.
- A value that is only spaces is the empty text, which is the smallest
  value. Inputs with trailing spaces and without them plan the same.
- Split points are values PostgreSQL saw, as for `text`, so a plan from the
  statistics gets at most about as many ranges as there are histogram
  bounds.
- `citext`, `name`, the one-byte `"char"` type and encodings other than
  UTF-8 are not part of this decision.
- The work is one change to the spec, the Python core, the Rust crate and
  the fixtures, and one to the PostgreSQL adapter, with integration tests
  for a `char(n)` column in `C`, one in another collation, and one with
  values that have characters below the space.
