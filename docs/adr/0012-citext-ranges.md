# 12. Range predicates for citext columns

- Status: accepted
- Date: 2026-12-22

## Context

The range planner splits `text` and `varchar` columns in byte order, with
each text's position among the input's distinct texts as its ordinal
(ADR 0007), and `char(n)` columns the same way once their trailing spaces are
gone (ADR 0010). A `citext` column, the case-insensitive text type of
PostgreSQL's `citext` extension, is the error `unsupported_type`, unless the
plan uses hash predicates (section 16), and then every partition's query
reads the whole table. Email addresses, user names and codes that users type
in any case are often stored as `citext`, usually with a unique index. ADR
0007 and ADR 0010 left it for a decision of its own, because it compares
differently from `text`.

What PostgreSQL does with `citext`:

- It is not a built-in type. `CREATE EXTENSION citext` creates it in one
  schema of each database, with an OID that differs from one database to
  the next. The adapter, which knows the built-in types by their fixed OIDs,
  has to find it by name, through the extension that owns it: `pg_depend`
  links the type to the row of `pg_extension` whose `extname` is `citext`.
- It stores each value as given, and prints it that way: `'Alice'` stays
  `Alice`. `pg_stats` prints values in their stored case too.
- Its comparison operators, and its default B-tree operator class
  `citext_ops`, lower both sides first, with the rules of `lower()` for the
  database's default collation. Not the column's collation, and not the one
  a `COLLATE` clause names: the extension's source does this so that
  equality and hashing do not depend on the collation. Equality then
  compares the lowered bytes. `<` and the other order operators compare the
  lowered texts in the comparison's collation, which a `COLLATE` clause sets.
  So `"c" COLLATE "C" < 'b'` is still case-insensitive: it compares the bytes
  of the lowered texts.
- `'Alice'` and `'alice'` are one value: for `=`, `GROUP BY`, `DISTINCT`, a
  unique index, and `ANALYZE`, whose most common values count every spelling
  of a value together and print one of them. `histogram_bounds` are in the
  order of the lowered texts, in the column's collation.
- The rules of `lower()` depend on the database's default collation. For a
  `C` or `POSIX` character type, and PostgreSQL 17's builtin `C` locale, it
  lowers `A` to `Z` only. For the builtin `C.UTF-8` (`pg_c_utf8`) and
  PostgreSQL 18's `PG_UNICODE_FAST`, it follows Unicode's case mapping in the
  Unicode version of the PostgreSQL release. For any other libc locale,
  `C.UTF-8` from libc included, and for ICU, it follows the rules of the
  library and its version. Most databases have one of the last two kinds.
- The cast from `citext` to `text` is implicit and changes no byte, and the
  one from `text` to `citext` is for assignment only. A quoted literal
  without a cast takes the column's type, so `"c" < 'b'` compares as
  `citext`. `"c"::text < 'b'` compares as `text`: case-sensitively, in the
  collation of the column, or of a `COLLATE` clause after the cast.
- A B-tree index on the column uses `citext_ops`, in the column's collation.
  It serves `citext` comparisons in that collation. Because the cast to
  `text` changes no byte, an index can also use `text_ops` on the column:
  `CREATE INDEX ON t (c COLLATE "C" text_ops)` should serve comparisons of
  `"c"::text COLLATE "C"`, as an index on a `text` column does. The
  integration tests have to confirm it with `EXPLAIN`.
- Hash predicates hash `"c"::text`, the stored text, so they already treat
  `'Alice'` and `'alice'` as two values, and each row's own text decides its
  predicate.

So `citext` cannot be planned as `text`. The planner would order the input's
values by their bytes, and the predicates would compare them without case.
With the split points `'B'` and `'a'` (`B` is below `a` in bytes), the
predicates are `"c" < 'B'`, `"c" >= 'B' AND "c" < 'a'` and `"c" >= 'a'`. As
`citext`, the row `'a'` is below `'B'` and not below `'a'`, so the first and
the last predicate both read it. Section 6 needs the predicates to compare in
the order the planner split in.

There are two orders that would work. One is `citext`'s own: the bytes of the
lowered texts, which the planner can reproduce only where `lower()` changes
`A` to `Z` only. The other is the bytes of the stored texts, which the
predicates get by casting the column to `text`, in any database. Either
way, ADR 0007's position ordinals carry over unchanged.

We compared four options:

**A. A new type in the spec, `citext`, compared without case.** Section 2
adds `citext`: a value is any text, read with `A` to `Z` lowered, and ordered
and given ordinals as `text` is. Predicates compare the column as it is, so
they use `citext`'s operators. The adapter accepts a `citext` column only in
a database whose default collation lowers `A` to `Z` only.

- Plain predicates, which the column's own index serves when its collation
  sorts by bytes. Otherwise `collate` works as for `text`, with an index on
  `("c" COLLATE "C")`.
- `pg_stats` can be read for a column that sorts by bytes: lowered, its
  values are in byte order, and its most common values already count every
  spelling together.
- Most databases lower more than `A` to `Z`, so most `citext` columns stay
  `unsupported_type`. Neither core can reproduce the other rules: the
  Unicode tables differ between PostgreSQL releases and from Python's and
  Rust's, which also map some characters to two, and those of libc and ICU
  change with the library.
- Every comparison lowers both of its texts, which costs more than comparing
  bytes.

**B. A new type in the spec, `citext`, compared as text.** Section 2 adds
`citext`, with the text form, order, ordinals, `MIN` and `MAX` of `text`.
Section 5 writes the column `"c"::text` in every comparison, so the
predicates compare the stored texts case-sensitively, in byte order.
`'Alice'` and `'alice'` are two values, as for hash predicates.

- Every `citext` column of a UTF-8 database can be split. The cores add no
  case rules; they treat the values as `text`.
- `pg_stats` cannot be used: its most common values merge spellings and its
  histogram is in the order of the lowered texts. The adapter reads a
  sample or exact quantiles, which group and sort `"c"::text`.
- Only an index with `text_ops` serves the predicates, such as
  `(c COLLATE "C" text_ops)`. The usual `citext_ops` index, the one behind
  a unique constraint, does not. Without one, each partition reads the
  whole table, as with hash predicates, and the plan warns.
- Comparing bytes is cheaper per row than `citext`'s comparisons.

**C. A and B together.** A where the database's default collation lowers
`A` to `Z` only, B everywhere else.

- The column's own index and its statistics where A works, and every other
  column split as in B.
- Two kinds of plan for one type: the spec, both cores and the fixtures
  carry both, and the adapter chooses by the database's collation, which
  the Rust command line, planning from files, cannot see, so the input has
  to say which.
- About twice the work of B, for the few databases A covers.

**D. No ranges.** These columns keep hash predicates.

- Nothing changes, and the reasons are written down.
- These columns keep reading the whole table once per partition.

We also considered:

- `text` in the adapter only, as ADR 0010's option B did for `char(n)`.
  The predicates would compare as `citext`, so rows can match two
  predicates, as shown above.
- Predicates on `lower("c"::text) COLLATE "C"`, with values that the
  database lowers in the queries of sections 14 and 15. The cores need not
  reproduce `lower()`, since the values come lowered, and spellings of a
  value stay in one partition. But only an index on that expression serves
  it, which tables rarely have, and B's cast reads the same rows with less.
- `text` with a field in the input, such as `"cast": "text"`, in place of a
  new type. It is the same work as B, and a type name says what the column
  is.

## Decision

Option B. The range planner splits `citext` columns with the new
spec type `citext`, whose values are compared as `text`: case-sensitively,
in byte order, on the column cast to `text`.

- The spec goes to a new minor version. Section 2 adds `citext`: its text
  form, its order, its position ordinals, `MIN` and `MAX` are those of
  `text`. `'Alice'` and `'alice'` are two values.
- Section 5 writes the column as `"c"::text` in every comparison, and as
  `"c"::text COLLATE "C"` when the input has `collate`. `c IS NULL` and
  `c IS NOT NULL` stay as they are. A `citext` literal is written as a
  `text` one, quoted, with no cast, so it takes the type `text`.
- `collate` is allowed for `citext`, with ADR 0007's rule on the column's
  own collation: a column that does not sort by bytes gets
  `COLLATE "C"`.
- Section 13 does not apply to `citext`. Section 17 chooses a sample, with
  a reason of its own, and asking for the statistics strategy is an error.
- Sections 14 and 15 group, compare and sort `"c"::text`, followed by
  `COLLATE "C"` when the input has `collate`. The cast is needed even for a
  column that sorts by bytes: grouping the column itself would merge the
  spellings of a value.
- The adapter finds `citext` by the extension that owns the type, not by
  its name alone, and gives a `citext` column of a UTF-8 database the type
  `citext`. It warns when no valid B-tree index with `text_ops` on the
  column, in the collation the predicates compare in, can serve them,
  whatever the column's collation.
- Both implementations pass the same new fixtures, byte for byte, as for
  every other type.

## Consequences

- `--strategy auto` chooses ranges from a sample for a `citext` column,
  where it chose hash predicates before. `--method hash` still plans hash
  predicates, which do not change.
- Rows whose values differ only in case can fall in different partitions.
  Each row is still read exactly once, since each has one stored text.
- Ranges help only with an index with `text_ops` on the column. Most
  `citext` columns have only `citext_ops` indexes, so their plans warn, and
  the README shows the index to create.
- A `citext` value's ordinal depends on the other values of the input, as
  for `text`. The codec is built from each input, and the fixtures show
  values, never their ordinals.
- Option A can come later, in a minor version, for databases whose default
  collation lowers `A` to `Z` only, if a user needs the column's own index
  there.
- A domain over `citext`, arrays of it, and encodings other than UTF-8 are
  not part of this decision.
- The work is one change to the spec, the Python core, the Rust crate and
  the fixtures, and one to the PostgreSQL adapter, with integration tests
  for a `citext` column in `C`, one in another collation, one with values
  that differ only in case, and an `EXPLAIN` check of the `text_ops` index.
