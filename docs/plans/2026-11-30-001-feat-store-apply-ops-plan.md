---
title: "feat: Store.apply, every kind of change on a stored model; then an MCP server over the store"
type: feat
date: 2026-11-30
---

# feat: Store.apply, every kind of change on a stored model; then an MCP server over the store

## Summary

A stored model can be changed only by `append` (values) or replaced whole (`import_model`). The MCP server edits models with
`Op`s of 12 kinds (`tracemodel.ops.KINDS`: dimension, coords, item, check and value changes). This plan adds
`Store.apply(name, ops, message) -> commit` to the persistent store for all 12 kinds, then (PR 2) an MCP session on a store
(`tracemodel-mcp --store FILE --model NAME`) that reads through `read_cells`/`read_cell` and writes through `apply`.

Two PRs, one feature each: **PR 1** the store (U1-U5), **PR 2** MCP on the store (U6-U8, refined after PR 1 lands).

---

## Problem Frame

- The MCP server serves a repo directory and keeps the whole model in memory; a store file is never opened by it.
- The store keeps a model's definition fixed while its cells exist (layouts key everything by the definition `version`;
  coordinate tables have one column per dimension). So a structural change has no home today.
- A change must be one commit, all-or-nothing, logged (so `rebuild` reproduces it), visible to readers only when committed,
  and must not need the model held whole in memory.

## Requirements

- R1. `apply` accepts every op kind in `ops.KINDS`, in any order in one call, and makes one commit (or none).
- R2. The library's rules are the only rules: what `Model` refuses, `apply` refuses (the same error), with the store unchanged.
- R3. The result equals what the same ops give an in-memory `Model` that held all the values: definition, every entered and
  calculated cell, check failures. Cell history before the call is kept.
- R4. Value ops stay fast (cost of the cells reached, as `append`). Structural ops may cost the size of the model: stated, measured, not hidden.
- R5. The log records an apply as its ops (small), `rebuild` replays it, and a crash at any point leaves committed-or-rolled-back.
- R6. No layout-specific code in the engine; a new layout needs at most one added method (`LayoutState.clear`).
- R7. (PR 2) The MCP tools keep their names and results; the session works on a store with reads by query and writes by `apply`.

## Scope Boundaries

- Not here: an incremental structural change (copy surviving cells, recalculate only the reached ones). Measured first; deferred
  to a follow-up if structural ops on large models prove too slow.
- Not here: typed numeric values, full-text search, studio writes.

### Deferred to Follow-Up Work

- Incremental structural evolve (a `Layout.evolve` hook) if U4's measurement says so.
- Studio edits over `apply`.

---

## Key Technical Decisions

- **Validate on a definition-only `Model`, never on a stored model.** `apply` replays the ops on `Model.from_dict(definition)`
  inside a `Model.transaction()`. The library then raises exactly what it raises for an in-memory model (R2) and yields the new
  definition (`to_dict()`), with no parallel rule set to drift. Value ops run through `set_value` there too (labels, dtype,
  dates, formula text), as `_validated` does for `append`.
- **A structural apply is "import with a new definition".** The new definition and the surviving entered rows (every commit's
  rows, read through `Layout.entries(commit=c)`, commit numbers kept, rows of removed items or labels dropped) go through the
  existing `_do_import` machinery; `calc.load` recalculates; the batch's own value rows enter as the new commit. Correct by
  construction (it is the path every model already takes), layout-neutral, and about 150 lines. Cost is the size of the model (R4).
- **The log holds the ops, not the rows.** An `apply` group is a head with `ops` and `message`; `_replay` runs the same `_do_apply`.
  A structural apply must not write a whole model into the log. Determinism: replay starts from the same state, so the same ops give the same file.
- **A cleared value is "no current value, history kept".** `LayoutState.clear(keys, track)` deletes the current entered row and
  notes the cell as changed; history rows stay. Reading a cleared formula cell returns the formula's value; a cleared plain cell is missing.
- **Ordering inside one call is the library's:** an op sees the effects of the ops before it (add an item, then set its values).
  Final batch rows are the scratch model's surviving entries; clears of stored cells are the `value.clear` keys not entered again.
- **MCP gets a backend seam, not a rewrite.** `Session` talks to a small backend (repo or store). Describe and structure tools read
  a definition-only `Model`; value tools page through `read_cells`; writes call `apply`.

---

## Output Structure

    src/tracemodel/store/__init__.py              Store.apply (default: not supported), capability "apply"
    src/tracemodel/store/persistent.py            apply, _do_apply, replay of an apply group
    src/tracemodel/store/layouts/base.py          LayoutState.clear
    src/tracemodel/store/layouts/sqlite/layout.py _State.clear
    tests/dict_layout.py                          second layout: clear
    tests/test_store_apply.py                     value ops, structural ops, oracle, atomicity, log, rebuild

---

## Implementation Units

### U1. `LayoutState.clear`

**Goal:** a layout can remove cells' current entered values, keeping history, and note them changed for the recalculation.
**Requirements:** R3, R6.
**Dependencies:** none.
**Files:** `src/tracemodel/store/layouts/base.py`, `src/tracemodel/store/layouts/sqlite/layout.py`, `tests/dict_layout.py`, `tests/test_sqlite_layout.py`, `tests/test_layout_differential.py`.
**Approach:** abstract method `clear(keys, track) -> int` (cells that had a current value). SQLite: delete the cell rows by (item id, coord id) from the shape, mark changed as `put(track=True)` does; no coordinate or label is ever created by a clear. DictLayout mirrors it.
**Patterns to follow:** `put` and the dirty marking in `sqlite/layout.py`; `tests/test_layout_differential.py` fuzz.
**Test scenarios:**
- Clear an entered cell: `current` shows missing; `history` still lists its values; `cell_count` drops by one.
- Clear a cell that has no current value: returns 0, nothing marked.
- Clear on a formula item: after `calc.recalculate` the cell holds the formula's value; its readers recalculated.
- Clear then `put` in a later commit: current is the new value, history has all rows.
- Differential: random put/clear/put sequences give equal state in SQLite and Dict layouts.
**Verification:** layout contract and differential suites pass on both layouts.

### U2. `apply` for value ops

**Goal:** `Store.apply(name, ops, message)` for `value.set` and `value.clear`, one commit, recalculating only what is reached.
**Requirements:** R1, R2, R3, R4, R5.
**Dependencies:** U1.
**Files:** `src/tracemodel/store/__init__.py`, `src/tracemodel/store/persistent.py`, `tests/test_store_apply.py`, `tests/test_store_contract.py`.
**Approach:** `Store.apply` default raises the same "not supported" as the other optional methods; `capabilities` learns `apply`. `PersistentStore.apply` parses ops (`Op` or its data), takes the write transaction like `append`, validates on the scratch definition model, writes a log group `{"op": "apply", "ops": [...], "message", "at"}`, then `_do_apply`: new commit number, rows via `state.put(track=True)`, clears via `state.clear(track=True)` (a clear of a cell with no current value is `MissingValue`, as `Model.clear_value`), `calc.recalculate`, set `calc_commit` and `cell_count`. `_replay` runs `_do_apply` for an apply group. A call with no ops is refused.
**Execution note:** write the in-memory oracle test first (same ops on a `Model`, compare), then the implementation.
**Patterns to follow:** `append`/`_do_append`/`_validated` in `persistent.py`.
**Test scenarios:**
- Oracle: set a value, set a formula-overriding value, clear one; store equals `Model` after the same ops (entered, calculated, checks).
- Set then clear the same cell in one call; clear then set; set the same cell twice (last wins).
- Clear a cell with nothing to clear: `MissingValue`, store unchanged, no commit.
- A bad label or dtype in the second op: whole call refused, store and log unchanged.
- Log: file and `rebuild` agree after an apply; reopen sees the commit; commit message and number are right.
- Readers during the write see the old commit; after, the new one (existing reader-snapshot test pattern).
- A kill between log write and COMMIT: reopen replays or drops it (existing crash test pattern).
**Verification:** contract tests for `apply` pass on SQLite and Dict layouts; oracle equal.

### U3. Structural ops: item, check

**Goal:** `item.add/update/remove`, `check.set/remove` (with values in the same call).
**Requirements:** R1, R2, R3, R5.
**Dependencies:** U2.
**Files:** `src/tracemodel/store/persistent.py`, `tests/test_store_apply.py`.
**Approach:** after scratch replay, if the definition changed, `_do_apply` takes the import route: drop the old version, make the new definition (version never reused, position kept), stream surviving rows per old commit through `state.put(track=False)` keeping commit numbers (rows of removed items dropped, rows of items with new formulas kept), keep `commit_info` and add the new commit, enter the batch rows and clears, `calc.load`, `finish_model`, set `calc_commit`/`cell_count`. A definition cache entry for the model is dropped.
**Patterns to follow:** `_do_import`.
**Test scenarios:**
- Add a formula item over existing items: its cells calculated, equal to the oracle.
- Change an item's formula: all its cells and its readers recalculated; entered overrides kept.
- Remove an item nothing reads: its cells, history and edges gone; remove one a formula reads: library error, store unchanged.
- Add, replace, remove a check: failures equal the oracle; an unchanged check keeps its result.
- A formula that creates a cycle, or reads a missing item: refused, store unchanged.
- Add an item and set its values in one call.
- History: values entered before the change are still in `history` after it, with their commits.
**Verification:** oracle equal; cell history preserved; commits listed in order.

### U4. Structural ops: dimension and coords

**Goal:** `dimension.add/update/remove`, `coords.add/remove` (incl. time and hierarchy dimensions).
**Requirements:** R1, R2, R3.
**Dependencies:** U3.
**Files:** `src/tracemodel/store/persistent.py`, `tests/test_store_apply.py`, `docs/decisions/0001-persistent-store.md`.
**Approach:** no new code path beyond U3: the scratch model decides the new definition and its refusals; surviving rows are filtered by whether their labels still exist. Measure a structural apply on the ARX store and the SSB store and record the cost in the ADR (decides whether the deferred incremental evolve is needed).
**Test scenarios:**
- `coords.add` on a time dimension: formula cells for the new periods calculated; aggregates over `tm.ANY` recalculated; checks re-expanded.
- `coords.remove`: values at those labels gone (history kept), readers recalculated; a label a formula names: library error.
- `dimension.add` then an item over it in the same call; `dimension.remove` while an item uses it: refused.
- `dimension.update` attrs that a `filter_by_attrs` formula reads: recalculated.
- Hierarchy: remove a parent with and without its children.
- Randomised oracle: 200 seeded random op sequences on a small model; store == `Model` after each call; any refusal leaves both unchanged.
**Verification:** oracle fuzz passes; measurements recorded.

### U5. Docs and release notes

**Goal:** users and the next layout author know what `apply` does and costs.
**Dependencies:** U4.
**Files:** `docs/guide/saving.md`, `docs/decisions/0001-persistent-store.md`, `CHANGELOG.md`, `src/tracemodel/store/layouts/README.md`.
**Approach:** saving guide: `apply`, ops as data, value vs structural cost; changelog under Unreleased; layouts README: the new `clear` method.
**Test expectation:** none -- documentation; `mkdocs build --strict` passes.

### U6. MCP backend seam (PR 2)

**Goal:** `Session` works through a backend with the calls the tools use; the repo backend keeps every test passing.
**Dependencies:** PR 1 merged.
**Files:** `src/tracemodel/mcp/session.py`, `src/tracemodel/mcp/tools.py`, `src/tracemodel/mcp/describe.py`, `tests/test_mcp_*.py`.
**Approach:** refine after reading the tools' use of `Repo`/`Model` once PR 1 is in; the plan fixes the contract (R7) not the seam's shape.
**Test scenarios:** the 88 existing MCP tests pass unchanged on the repo backend.

### U7. Store backend

**Goal:** `--store FILE --model NAME`: describe from the stored definition, values through `read_cells`/`read_cell`, changes through `apply`, `status` shows the store and head commit; another writer's commit is seen on the next call.
**Dependencies:** U6.
**Files:** `src/tracemodel/mcp/session.py`, `src/tracemodel/mcp/server.py`, `tests/test_mcp_store.py`.
**Test scenarios:** the apply/read/describe test sets run against a store backend and equal the repo backend's results; a large store (ARX) answers a read without loading the model (memory bound asserted by a read count, as the studio tests do); read-only flag denies writes; a second process commits and the session sees it.

### U8. MCP docs

**Goal:** `docs/mcp.md` and README say how to serve a store.
**Test expectation:** none -- documentation.

---

## System-Wide Impact

- **Layout authors:** one new method, `LayoutState.clear`.
- **Readers in other processes:** unchanged; an apply is one write transaction, readers see the old or the new head.
- **Log size:** an apply adds its ops, not rows.
- **Studio:** unaffected (read-only), can adopt `apply` later.

## Risks

- Structural apply cost is the size of the model (full recalculation). Mitigation: measured in U4; deferred `Layout.evolve`.
- Scratch-model validation lacks stored values, so a loop through an entered value is caught when calculating (as for `append`); the store then refuses the write and rolls back.
- Replay determinism of structural applies: covered by the rebuild-equals-file test on the fuzz sequences.
- Memory: surviving rows stream one commit at a time (`entries(commit=c)` returns a list per commit); a single huge commit is held in memory, as `cells()` does today. Noted, not fixed here.

## Deferred to Implementation

- Exact shape of the `Op` parsing for ops that arrive as data vs objects.
- Whether `entries(commit=c)` needs a chunked variant after the ARX measurement.
