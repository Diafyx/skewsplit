# 5. Split a dominant value with a second column by a documented recipe

- Status: accepted
- Date: 2026-11-30

## Context

A value that holds at least one partition's share of the rows is a dominant
value (spec section 4.1). It gets one predicate, `col = value`, and the warning
`dominant_value`. No predicate on `col` alone can split it, since all of its
rows have the same value. ADR 0002 left splitting it with a second column "out
of scope for now".

That predicate is often the slowest task of the read. For example, if
`order_status = 'shipped'` holds 60% of the rows of `orders` and the read has
16 partitions, one task reads 60% of the rows and each of the other 15 reads
under 3%: more than twenty times less.
The rows of that value differ on other columns, such as `created_at` or `id`,
so a second column can split them.

The pieces already exist:

- A filtered read (spec section 18) plans the predicates of one column for the
  rows that a condition keeps. With the filter `"order_status" = 'shipped'`, a
  plan on `created_at` splits exactly the rows of the dominant value.
- Its first predicate is the NULL predicate, so the rows where the second
  column is NULL are covered too (section 6).
- No range or value predicate contains `OR`, and a hash predicate's
  parentheses hold no `OR` either (sections 5 and 16). So
  `"order_status" = 'shipped' AND <predicate>` keeps the meaning of each
  predicate.
- `verify` checks any list of SQL conditions against the table, so it checks
  the combined list as well as a plan.

`pg_stats` has no distribution of one column within one value of another, so
only a sample (section 14) or exact quantiles (section 15) can plan the second
column. `--strategy auto` reads a sample for a filtered read (section 17).

We compared three options.

**A. A documented recipe.** The README shows how to plan the second column
with the filter, and how to put the combined predicates in place of the
`col = value` predicate.

- Nothing in the spec, the fixtures, the Python core or the Rust crate
  changes.
- The user runs two plans and joins their predicates by hand: a few lines of
  Python, or a few lines of shell for the command line.
- The plan's estimates and skew score describe the first plan only. `verify`
  with counts measures the real sizes of the combined list.

**B. A built-in option.** A new option, such as
`--split-dominant-by created_at`, plans the second column inside each
dominant value and writes the combined predicates in one plan.

- One command, and the plan's estimates and skew score cover every predicate.
- The spec needs a new section: how the partitions are shared between the
  ranges and the dominant values, the shape of a combined predicate, its
  estimates, the skew score and the warnings. Both implementations need it,
  with new fixtures, and the Rust command line needs a new input.
- The adapter reads a sample or every row of each dominant value: one more
  read per value, which can cost as much as the rest of the planning.
- Planning the second column has its own choices: its type, its strategy, and
  what to do when it has a dominant value too. Each one is an option to
  specify and test.

**C. Not supported.** The warning stays, and the ADR records why.

- Nothing changes.
- Users who need it work it out from section 18, without a tested example.

## Decision

Option A. The README documents the recipe, and an integration test checks
that it covers every row exactly once.

The recipe:

1. Plan the first column as usual. Each predicate of kind `value` is a
   dominant value.
2. For a dominant value `v`, plan the second column with the filter
   `"col" = v`, written as the predicate's `sql`, and with `strategy="sample"`
   or `strategy="exact"`: the statistics describe the whole table and ignore
   the filter. `method="hash"` works for a second column of any type.
3. Replace the predicate `"col" = v` with `"col" = v AND <predicate>`, for
   each predicate of the second plan, the NULL predicate included.
4. Run `verify` with `counts=True` on the combined list.

The second plan's `partitions` decides how many predicates the value gets.
About the value's rows divided by one partition's share of the first plan
keeps the partitions even.

## Consequences

- A follow-up issue adds a README section with the recipe in Python and on
  the command line, and a PostgreSQL integration test. The test plans a table
  with a dominant value, splits that value on a second column with a NULL row
  in it, and checks with `verify` that every row matches exactly one predicate
  of the combined list.
- The spec, the fixtures, the Python core and the Rust crate do not change,
  and neither does the warning `dominant_value`. Its message keeps saying the
  value "cannot be split further on this column", which stays true.
- The combined plan has no estimates of its own. The README says to measure
  it with `verify` and counts.
- Option B stays possible later. Its spec section would build on this recipe,
  and the integration test would check it too.
