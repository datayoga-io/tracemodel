---
title: Say how to total across a dimension
type: docs
date: 2026-12-02
origin: https://github.com/datayoga-io/tracemodel/issues/62
---

# Say how to total across a dimension

## Problem

A formula cannot call `.sum()` or `.values()` on a cell. The supported way, a comprehension over `x.labels(dim)`,
works, but nothing points to it: the error says only that the formula can't use `.sum`, and the formulas
reference mentions `x.labels` in a table, with "(see Rollups)" pointing at a section about hierarchies in another
page. An AI agent writing formulas through a tool tried `.sum()`, `.values()` and a `type(...)` probe, then gave up on the
total.

## Decision

- The error for `.sum`, `.values`, `.mean`, `.total` and `.items` on a cell, and for `x.sum`, adds one sentence:
  `to total across a dimension, sum over its labels: sum(x["item"].sel(dim=c) for c in x.labels("dim"))`.
  Any other unsupported attribute keeps the plain message, and so does `.sum` on a list or other non-cell value.
- `formulas.md` gets a short section, "Totals across a dimension", with the example, the hierarchy variant and the cost
  (one read per label), and its table row names it.
- The message is raised where formulas are checked when added (`deps.py`), which is where the error is seen.

## Not in this change

- A new aggregate in the formula language, or filtering labels by their attrs (its own issue and PR).
- The wording of MCP tool descriptions: the MCP server is not on `main` yet.

## Tests (written first, watched to fail)

1. Each named attribute on a cell gives the hint, `x.sum` too, and a check's `expect` too.
2. An attribute outside the list, and `.sum` on a list, keep the plain message.
3. The example in the hint, with the item and dimension names filled in, runs and totals correctly.

## Done when

The new tests fail before the change (8 of 10; the two for unchanged messages pass) and all pass after, the whole
suite passes (the one `test_sqlite_layout` failure that also fails on `main` aside), and ruff is clean.
