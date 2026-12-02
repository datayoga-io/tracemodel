---
title: Select labels by their attrs in a formula
type: feat
date: 2026-12-02
origin: https://github.com/datayoga-io/tracemodel/issues/61
---

# Select labels by their attrs in a formula

## Problem

A label can carry attrs, and `x.attrs(dim)` reads them, but only for the cell's own label. A formula that totals
across a dimension cannot choose the labels by their attrs, so "the sum of the fixed lines" cannot be written. A
user puts the attribute in the label name and parses it back, and the type stops being data.

## Decision

- `x.labels(dim, **attrs)` returns the labels whose attrs equal every value given, in the dimension's order.
  Several attrs are an AND. With no attrs it is what it is today.
- A label that lacks an attr does not match. An attr name that no label of the dimension has raises
  `DefinitionError`, naming the attrs in use, so a misspelt name cannot select nothing and total to 0.
- The matching is the one `tm.filter_by_attrs` already uses for check coords (equality), so one idea has one meaning.
- The dependency walk (`deps.py`) passes the same attrs to `labels`. Without that, it would find every label's cell as a
  precedent and over-report what a total reads.

## Not in this change

- Operators other than equality.
- A totalling helper that skips the comprehension (`x.sum(...)`).
- Reading another label's attrs inside a comprehension (`x.attrs("line")[c]`).

## Tests (written first, watched to fail)

1. One attr, several attrs, and no attrs (unchanged) select the right labels and total correctly.
2. Order follows the dimension.
3. A label without the attr is left out; an unknown attr is refused and names the attrs in use.
4. The cells a total reads (`model.cell_reads`) are only the matching labels (this fails if `deps.py` is not changed).
5. The total follows a changed entry and ignores a non-matching label.
6. The filter works in a check.

## Done when

The new tests fail before the change and pass after, the whole suite passes (the one `test_sqlite_layout` failure
that also fails on `main` aside), and ruff is clean.
