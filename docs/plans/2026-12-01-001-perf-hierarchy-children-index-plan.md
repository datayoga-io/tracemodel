---
title: Constant-time lookups on a Hierarchy
type: perf
date: 2026-12-01
origin: https://github.com/datayoga-io/tracemodel/issues/59
---

# Constant-time lookups on a Hierarchy

## Problem

`Hierarchy.children(path)` filters every declared path, and `Hierarchy.parent(path)` and `_require` test
`path in self.paths`, a linear search of a tuple. A rollup formula calls `children` once per parent cell it
calculates, so each call costs the size of the whole dimension, not the size of its answer. On a stored model
with a total, 100 regions and 20,000 leaves, about half of a one-cell update is spent in `children`.

## Decision

- Build two lookups once, when the `Hierarchy` is made: the set of declared paths, and a dict from each path
  to its children in declaration order (the implicit root `/` included, declared or not).
- `children`, `parent` and `_require` read them. Same results, same order, same errors as now.
- `paths` stays the public ordered tuple. A `Hierarchy` is not changed after it is made, so the lookups can't go stale.
- `children` returns a new list each call, as it does today, so a caller that edits it cannot change the index.

## Not in this change

- The cost of the model's cycle check when a stored model is first written to (its own issue).
- Incremental (delta) rollups, so that an update does not re-read every child of a total.

## Tests (written first, watched to fail)

1. The speed claim, as a count and not a clock: building a hierarchy of N paths and calling `children` on every
   parent does work proportional to N, not N squared. Counted by wrapping `parent_path`, which the current
   `children` calls once per path per call.
2. Behaviour kept: `children` of a leaf, of an inner path, of the root with and without `/` declared, in
   declaration order; `parent` of a top-level path (the root, declared or not); `UnknownCoord` for an
   undeclared path from `children`, `parent` and `description`.
3. The list `children` returns can be changed by the caller without changing the next call's answer.

## Done when

The new tests fail before the change and pass after, the whole suite passes, and the benchmark model's
`Hierarchy.children` no longer shows in a profile of a one-cell update.
