# 11. Range predicates for enum columns, in the type's order

- Status: accepted
- Date: 2026-12-22

## Context

The range planner splits the types of spec section 2. Each value maps to an
integer ordinal, and the planner works on ordinals only. A column of an enum
type, made with `CREATE TYPE ... AS ENUM`, is the error `unsupported_type`,
unless the plan uses hash predicates (section 16), and then every
partition's query reads the whole table. The adapter knows a type by its OID,
and the built-in types have fixed OIDs; an enum type gets a new OID in each
database, so no fixed list can hold it. Enum columns are common: order,
payment and job states, kinds and levels. They have few distinct values, and
one of them often holds most of the rows. Spark's own `partitionColumn` needs
a number, a date or a timestamp, so it cannot split them either.

What PostgreSQL does with an enum:

- `pg_enum` holds one row per value: its label and its `enumsortorder`, a
  `float4`. The values sort by `enumsortorder`, which is the order of the
  `CREATE TYPE` list, not the order of the labels as text: in
  `('pending', 'paid', 'shipped')`, `paid` sorts after `pending`. The
  comparison operators and a B-tree index on the column use this order. An
  enum has no collation.
- `ALTER TYPE ... ADD VALUE` adds a value at the end, or with `BEFORE` or
  `AFTER` between two others, with an `enumsortorder` between theirs. When
  no `float4` lies between them, PostgreSQL renumbers the type's values,
  keeping their order. A value added in a transaction that has not committed
  cannot be used, so no row holds it until then.
- `ALTER TYPE ... RENAME VALUE` changes a label and keeps its place. No
  command removes a value or changes the order of existing values, short of
  dropping the type and making it again.
- A label is case sensitive, its spaces count, and it holds at most
  `NAMEDATALEN - 1` bytes, 63 in a standard build, in the database's
  encoding. `enum_range(NULL::t)` returns every value of type `t`, in order.
- A quoted literal without a cast takes the type of the column it is
  compared with, so `"status" < 'shipped'` compares in the enum's order.
  The literal must be a label of the type when the query runs: a label that
  no longer exists, after a rename, is the error
  `invalid input value for enum`, and the query fails.
- `pg_stats` prints `most_common_vals` and `histogram_bounds` as labels, and
  `ANALYZE` sorts the histogram in the enum's order, which is the order the
  predicates compare in. `v::text` in a sample's or the exact quantiles'
  query gives the label.
- The PostgreSQL JDBC driver reports an enum column as `VARCHAR`, so Spark
  reads it as a string. Spark puts each predicate into the text of its query,
  so a label in a predicate is a literal of the SQL, never a bound parameter.
  The driver's `stringtype=unspecified`, which a write to an enum column
  needs, does not matter to the read.

So the order the planner needs is in the catalog, not in the values: no
implementation can tell from `paid` and `shipped` alone which comes first.
The input has to carry it. Once it does, every value of the type has a fixed
place, and its position in the type's list can be its ordinal, as a text's
position among the input's texts is (ADR 0007).

Few distinct values also shape the plan. A value with at least one
partition's share of the rows becomes a dominant value with its own `=`
predicate (section 4.1), so with 16 partitions a column of 5 states usually
gets one predicate for each state that matters and empty ranges between
them, and the warning `fewer_partitions`. A state with more than one
partition's share cannot be split on this column; ADR 0005's recipe, whose
example is an `order_status` column, splits it on a second one. When one
predicate selects a large share of the table, PostgreSQL can choose a
sequential scan over the index, and that partition then reads the whole
table as a hash predicate does.

We compared four options:

**A. A new type in the spec, `enum`, with the type's labels in the input.**
Section 1 adds a field `labels`: every label of the type, in its order, as
`enum_range` or `pg_enum` gives them. A value's ordinal is its position in
that list, from 0.

- Every value of the type has an ordinal, also one the statistics never saw,
  so a split point can be any label, as it can be any integer for `int4`.
  Ordinals do not depend on the other values of the input.
- Both implementations check the input themselves: every value is a label of
  the list, and the histogram is in its order.
- The Rust command line plans from a `pg_stats` file and the labels, which
  one query gives (`SELECT enum_range(NULL::t)`).
- Range predicates name labels, which a B-tree index on the column serves,
  without a cast or a `COLLATE` clause.
- A new input field, for one type, in the spec and both cores.

**B. Positions among the input's labels, in an order the input gives.** As
A, but the list holds only the labels that the statistics, the sample or the
exact quantiles show.

- The input is shorter for a type with many labels.
- The adapter still reads `pg_enum` for the order, and a user of the Rust
  command line still needs it, so nothing is saved in either place.
- Split points are only labels the input holds, as for `text`, and a
  value's ordinal depends on the rest of the input.

**C. Value predicates.** Since the values are few, each partition gets a
list of labels, `"status" IN ('paid', 'shipped')`, packed by their rows so
the partitions are about even. The order is not needed.

- Packing labels in any order can balance a little better than cutting
  them in their order. The difference is at most about one label's rows, and
  a label with a partition's share is a dominant value either way.
- A label the plan does not name matches no predicate: one added after
  planning, or one too rare for `pg_stats` or the sample to show. Its rows
  would not be read, which section 6 forbids. Every plan therefore needs one
  more predicate, `"status" NOT IN (...)` with every label it names, which no
  index can serve, so each read scans the whole table once more for rows
  that are usually not there.
- A new predicate kind, a packing algorithm both implementations must
  follow exactly, and changes to sections 5 to 7.

**D. No ranges.** These columns keep hash predicates.

- Nothing changes, and the reasons are written down.
- Every partition keeps reading the whole table. All rows of a label land
  in one remainder, so with 5 labels at most 5 of the predicates hold rows,
  and the estimates, which spread rows evenly over the remainders, cannot
  show it.
- A hash predicate hashes the label, `"status"::text`. A label renamed while
  a read runs moves its rows to another remainder, so partitions that run
  before and after the rename can read them twice or not at all.

We also considered the `enumsortorder` numbers as the ordinals, which would
make the column a `float4` to the planner. They are a detail of the catalog,
and PostgreSQL renumbers them, so a plan's numbers could not be checked
against a later `pg_enum`, and the predicates need labels in any case. And
we considered planning the column as `text`, with `"status"::text` in every
predicate: the order would be the labels' bytes, so `pg_stats` could not be
read, and only an index on that expression would serve the predicates.

## Decision

Option A. The range planner splits enum columns with the new spec
type `enum`, whose input carries every label of the type in its order, and
whose ordinal is a label's position in that list.

- The spec goes to a new minor version. Section 1 adds `labels`,
  required for `enum` and not allowed for any other type: a list of distinct
  texts in the type's order. Each has the text form of `text`. The list may
  be empty, as a type without values can be.
- Section 2 adds `enum`: a value is one of `labels`, exactly, and its
  ordinal is its position, from 0. `MIN` is 0 and `MAX` is the number of
  labels minus 1. A value that is not a label is `invalid_value`. `collate`
  is not allowed for `enum`.
- Section 5 writes an `enum` literal as a `text` one: quoted, with no cast,
  and as an `E'...'` literal when it has a backslash. It takes the column's
  type, so it compares in the enum's order.
- Sections 12 to 15 read `enum` values as they read `text` ones, and their
  conversion inputs carry `labels`. The statistics are in the enum's order,
  so section 13 applies to every enum column, and section 17 needs no new
  reason.
- The adapter gives a column whose type has `pg_type.typtype = 'e'` the type
  `enum`, and reads the labels from `pg_enum`, in order of `enumsortorder`,
  in the same transaction as the statistics or the sample. The order comes
  from the catalog, not from bytes, so the database's encoding does not
  matter, unlike for `text`.
- Both implementations pass the same new fixtures, byte for byte, as for
  every other type.

## Consequences

- `--strategy auto` chooses ranges for an enum column, where it chose hash
  predicates before, and reads its statistics as for an integer column.
  `--method hash` still plans hash predicates.
- Every predicate compares the column with labels, so section 6 holds as for
  every type: a value added after planning, at the end or between two
  others, sorts between two neighbouring split points and is read exactly
  once, though the estimates miss its rows.
- A label renamed after planning makes every query that names it fail, so
  the read stops with an error instead of missing rows, and planning again
  fixes it. Renaming a label the plan does not name changes nothing.
- An enum value's ordinal depends on the type's list, not on the other
  values of the input, so fixtures can show it. A value added with `BEFORE`
  shifts the ordinals of the labels after it, which changes no predicate.
- Plans of enum columns often have dominant values, empty ranges between
  them, each costing one index probe, and `fewer_partitions`. A predicate
  that selects a large share of the table may still be read with a
  sequential scan, so ranges help most when a few states hold the rows and
  the rest are rare, or when the table is partitioned or clustered on the
  column. They never read more than hash predicates do.
- Arrays of enums, and labels compared across two enum types, are not part
  of this decision. Columns of a domain over an enum follow the decision on
  domains (#206).
- The work is one change to the spec, the Python core, the Rust crate and
  the fixtures, and one to the PostgreSQL adapter, with integration tests for
  an enum with a value added with `BEFORE`, so that its order is neither the
  order of creation nor that of the labels; one with labels that need
  quoting, such as a quote, a backslash or a comma; and one that adds a value
  after planning and checks with `verify` that every row is still read
  exactly once.
