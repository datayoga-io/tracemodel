---
title: "feat: Excel-style writes for the DuckDB store"
type: feat
status: active
date: 2026-11-27
origin: none (design discussion and a four-reviewer code review of `feat/store-queries`)
depth: deep
---

# feat: Excel-style writes for the DuckDB store

## Summary

One write path for the DuckDB store: a write starts from the stored latest values (the snapshot), finds the dirty cells through a stored dependency graph, recalculates only those in order, and stores their values and the affected checks under the new commit in one transaction. Loading a model is the same path run as a large batch onto an empty model. Write cost follows the size of the change; nothing loads the whole model and no commit is replayed.

## Problem Frame

`DuckStore.append` loads the whole model through `repo()` (which replays every commit), re-runs every check, and builds tracemodel's full dependents index. On the real 73k-cell model one changed cell costs 6-8 s and 670 MB, and N appends cost O(N^2). `import_model` has a second, separate "materialize" path that also loads everything. The review also found the snapshot can go wrong: a cell that becomes missing keeps a stale value, an appended cell formula is never calculated, ties inside a commit are arbitrary, and a crash between commit and materialize leaves blanks that readers cannot detect.

Excel avoids this by keeping each formula's cached value in the file, keeping a dependency chain, and on an edit marking the dependents dirty and recalculating only them. The commits and per-commit calculated values here are the snapshots; a write never needs to rebuild state from history.

## Requirements

- R1. A write's cost is independent of the model's total cell count and of its commit count; it depends on the changed cells and what they reach.
- R2. A write never loads the whole model or replays commits. Memory is bounded by a budget, not by model size.
- R3. Loading a model is a batch write onto an empty model through the same code. There is no separate full-calculation path.
- R4. After any sequence of writes, the stored calculated values and check failures equal what a from-scratch calculation of the same cells gives.
- R5. A cell that becomes missing, an entered value over a formula, and an appended cell formula are all stored correctly and read back correctly.
- R6. A write is atomic, and the file says which commit its calculated values are current as of; a reader never mistakes unfinished state for a healthy model.
- R7. Rows written in one commit for the same cell have one defined winner; two writers cannot produce the same commit number.
- R8. Reads stay as fast as now (a 40-item page in about 20 ms) and never calculate.

## Scope Boundaries

- Every model starts empty. Files written by earlier versions of the store, and any migration for them, are not handled.
- A change to the model's definition (items, formulas, dimensions) is not an incremental write; it rebuilds through the batch path.
- Not changed: how the studio reads (still `repo()`), the backup command, the structure of the store class beyond what the new path needs.

### Deferred to Follow-Up Work

- Switching the studio to `read_cells` / `read_cell` / `check_failures`.
- Value fidelity for NaN, infinity, integers beyond 64 bits and Decimal. (Dates are in scope, see KTD6.)
- Storing a schema or engine version in the file (DuckDB VARIANT stability).
- Stopping propagation when a recalculated value did not change.
- A CLI wrapper for the convert step; the plan delivers the loading function it would call.
- Per-commit history of failing checks beyond "latest result per run".

## Context and Research

- Seam in the core model: `Model._value` reads an entered value from `_entries`, then a calculated value from `_cache`, and only then calculates, so a model whose `_entries` and `_cache` hold just the inputs of some cells can calculate those cells. Nothing public fills them without the log and validation of `set_value`; `repo()` fills `_entries` by replay (`src/tracemodel/model.py`, `_value`, `_calculate`, `_warm`; `src/tracemodel/ops.py`).
- Reads of a cell are known without values: `Model._cell_reads` and `deps.precedents` walk the formula and return every cell it can read, both arms of a branch included. That is a superset of what any run reads, so a graph built from it only ever over-invalidates, never misses. This removes the "errored or missing cells store no reads" trap from the review: the reads of a cell do not depend on its data.
- `Model.dependents()` builds an index over every cell of every item on first use; this is what ran for minutes on the real model. The stored graph replaces it.
- Item-level dependencies are tiny (items, not cells); a topological order over items gives a safe evaluation order for batches.
- Where the store is: `src/tracemodel/store/__init__.py` (the `Store` ABC, `repo()`), `src/tracemodel/store/duck.py` (`append`, `_materialize`, `read_cells`, `read_cell`), tests in `tests/test_store.py`. The review reports and repro scripts are the starting test corpus (see Sources).
- No `docs/solutions/` exists in this repo, and no external research was needed: the patterns are local plus plain DuckDB SQL (recursive CTE for the dirty closure).

## Key Technical Decisions

- KTD1. A small public hook on `Model`, `seed(entered, calculated)`, fills a model built from the definition alone with exactly the inputs a batch needs, without the log or validation. The alternative, the store reaching into `_entries` and `_cache`, couples the store to private state. Seeded calculated inputs are never recalculated, which is correct because their own inputs are absent.
- KTD2. The dependency graph is a stored table of edges from a read cell to its reader (a cell or a check run), derived from static reads. It is written when a reader is first calculated and replaced when a reader's own formula changes (cell-level formulas). It is current state, not versioned, because static reads do not depend on values. The dirty set is the closure of the changed cells over the edges, computed in SQL with a recursive query, so Python never holds the graph.
- KTD3. Calculated values stay versioned per commit and only changed cells get a row. A cell that stops having a value, or whose entered value now overrides its formula, gets a tombstone row (`state` of `missing` or `entered`) instead of a delete, so calc history stays append-only and readers see "no calculated value". A cell's state is one of `value`, `error`, `missing`, `entered`.
- KTD4. Atomicity and currency: the commit number is allocated inside the transaction, `commit_info` rejects a duplicate number, and the model row carries `calc_commit`, set in the same transaction as the cell and calc rows. Readers compare it with the latest commit and say "not calculated" instead of returning empty lists.
- KTD5. Rows for one cell inside one write are collapsed to the last before insert, so there is no tie to break. (The alternative, a `seq` column, adds a column to the biggest table for a case that is just a caller mistake.)
- KTD6. Stored calculated values are typed by the item's type when read back for seeding. A date item's value is stored as text and must come back as a date, or a formula over dates would silently compute on strings. NaN, infinity and 64-bit-plus integers stay deferred.
- KTD7. Batch mode orders work by item (topological order over items, a lag onto the same item allowed as a self-edge), and inside an item by coordinate order, in chunks sized by a cell budget. Each chunk seeds its inputs from the store (earlier chunks and entered values) and from itself. A whole load is one commit with many internal batches, committed once at the end.
- KTD8. Checks follow the same mechanism: a check run is a reader node in the graph; a write re-runs only runs reached by the dirty set, and stores `{run, passed, why, cells}` with the commit. The latest row per run is the current state.
- KTD9. Lookups of one cell compare the whole coords object with a bound parameter, never a dimension name spliced into a JSON path, and a write checks the coords keys against the item's dims first.

## High-Level Technical Design

The write path, in one transaction:

```mermaid
flowchart TD
    A[rows to write] --> B[collapse duplicates, validate coords against definition]
    B --> C[allocate commit number, insert cell rows]
    C --> D[changed cells + cell-level formula edges updated]
    D --> E[dirty closure over edge table, recursive SQL]
    E --> F[inputs of dirty cells = their edges' sources, minus dirty cells]
    F --> G[load those inputs from cell and calc, typed by item]
    G --> H[seed a definition-only Model]
    H --> I[evaluate dirty cells in item order, chunked by budget]
    I --> J[write calc rows only where value, error or state changed]
    J --> K[re-run reached check runs, write their results]
    K --> L[set calc_commit = commit, COMMIT]
```

Loading a model is this path with the dirty set equal to every formula cell and chunks in item order; step E is skipped because the graph is built as cells are first calculated.

## Implementation Units

### U1. A hook to seed a model with inputs

**Goal:** `Model.seed(...)` loads entered and calculated values into a model without log, validation, or invalidation side effects, so a partial model can calculate a chosen set of cells.

**Requirements:** R2, R4.

**Dependencies:** none.

**Files:** `src/tracemodel/model.py`, `tests/test_model_seed.py`.

**Approach:** Add a public method that fills `_entries` for entered values and `_cache` for calculated values, rejecting nothing it can't know, and documenting that seeded calculated cells are trusted. Keep `_dependents`/run bookkeeping consistent (seeded values should not appear as calculated by the model itself). Reuse `Entry` from `values.py`.

**Patterns to follow:** `ops.replay` for how `repo()` fills values; the existing `_value_changed` invalidation.

**Test scenarios:**
- A model with only a formula's two inputs seeded calculates that formula to the same value as the full model.
- A chain A -> B -> C with B seeded as calculated and A absent gives C correctly; changing B's seeded value (a new seed on a fresh model) changes C.
- A formula that reads an unseeded cell reports a missing value, not a wrong one.
- Seeding does not write to the log and does not raise on a cell that has an item formula but an entered value (entered wins, as in a full model).
- A lag formula (reads the previous period) seeded with the previous period's calculated value gives the same result as a full model.

**Verification:** For a set of small models, seeded evaluation of every formula cell equals the full model's value.

### U2. Schema and integrity

**Goal:** The tables and rules the write path depends on: edge table, calc state with tombstones, `calc_commit` marker, in-transaction commit allocation, collapse of duplicates, typed read-back, bound-parameter coords lookups.

**Requirements:** R5, R6, R7, R8.

**Dependencies:** none (U1 not needed).

**Files:** `src/tracemodel/store/duck.py`, `tests/test_store.py`.

**Approach:** New `edge` table and `state` on `calc`; `calc_commit` on `model`; a key on `commit_info` so a duplicate number fails; one helper that builds a coords predicate with parameters for every lookup (replacing the four copies that splice names into JSON paths); a typed decoder for stored values used by every reader of `calc`. Drop the `_calc` flag, the `has_formulas` heuristic and the `LIKE` formula detection: a formula is recognized by a structural check on the stored value, and `commit` is never stored inside the value.

**Test scenarios:**
- A dimension named with a dot, quote or space round-trips through write and `read_cell`.
- Coords with an extra or unknown key are rejected before any row is written.
- Two stores on one file writing the same model get different commit numbers, or one fails; never two rows for one number.
- A date item's calculated value reads back as a date.
- A formula appended through `append` is recognized as a formula by structure.

**Verification:** The repro scripts for review findings 2, 3, 4 and 8 (adversarial and correctness) now pass.

### U3. Dependency edges from static reads

**Goal:** Derive, for each calculated cell and each check run, the cells it can read, and store the reverse edges.

**Requirements:** R1, R3, R4.

**Dependencies:** U2.

**Files:** `src/tracemodel/store/duck.py`, `src/tracemodel/store/graph.py` (new), `tests/test_store_graph.py`.

**Approach:** Use `Model._cell_reads` and the check-run equivalent on a definition-only model; expand to per-cell edges in bounded batches; write ordered by source item so the dirty lookups prune row groups. An entered cell with a formula of its own gets its edges replaced when it is rewritten. A definition change drops all edges and rebuilds through the batch path.

**Test scenarios:**
- Edges for a lag formula, a hierarchy roll-up (`x.children`), a `.sel`, a pointer-following read, and a cross-item reference match `Model.dependents` on a small model.
- A conditional formula has edges for both arms.
- A formula that errors for lack of input still has its edges.
- Editing a cell-level formula replaces that cell's edges, leaving others.
- A check run has edges to the cells its expression can read.

**Verification:** For several small models the stored graph equals the in-memory `dependents` and `precedents` results.

### U4. The incremental write

**Goal:** `append` implemented per the flow above, with no `repo()` and no full-model state.

**Requirements:** R1, R2, R4, R5, R6, R8.

**Dependencies:** U1, U2, U3.

**Files:** `src/tracemodel/store/duck.py`, `tests/test_store.py`, `tests/test_store_append.py`.

**Approach:** Build one definition-only `Model` per store connection and reuse it; per write compute the dirty set in SQL, load only the inputs of dirty cells, seed, evaluate in item order, and write calc rows only where value, error or state changed (compare with the latest stored row). Cells that go missing or are overridden by an entered value get tombstones. Checks reached by the dirty set are re-run and stored. `calc_commit` is set last, in the same transaction.

**Execution note:** Write the equivalence test (U6) first and run it against each behavior as it lands.

**Patterns to follow:** The existing `append` and `_materialize` structure for transaction handling; DuckDB recursive CTE for the closure.

**Test scenarios:**
- A one-cell change reaches a three-deep chain across two dims and updates exactly the cells in the chain.
- A cell that becomes missing leaves a tombstone, `read_cells` omits it, and its dependents become missing too.
- An entered value over an item-formula cell wins, with no duplicate in `read_cells`.
- An appended cell formula is calculated, and its dependents update.
- A multi-row append with overlapping dependents calculates each affected cell once.
- Two rows for one cell in one write: the last wins and incremental equals a fresh load.
- A failure partway (bad coords on the last row) leaves the file exactly as before.
- A check going pass, fail, pass is reflected after each write.
- The write does not call `repo()` or read `cells()` for the whole model (asserted through a counting wrapper on the connection or a size-scaling test, see U6).

**Verification:** The correctness review's scenarios C, D and E and the testing review's equivalence runs pass.

### U5. Loading is a batch write

**Goal:** `import_model` becomes "create an empty model, then batch-write", so there is one calculation path and no whole-model load.

**Requirements:** R2, R3.

**Dependencies:** U4.

**Files:** `src/tracemodel/store/duck.py`, `src/tracemodel/store/__init__.py`, `tests/test_store.py`, `bench/store_load.py` (new).

**Approach:** Order items topologically (self-edges for lags allowed); per item, chunk its cells in coordinate order within a cell budget; evaluate each chunk from itself plus stored inputs; flush calc, edges and check results per chunk; commit once at the end (or one commit per source commit when the rows carry commit numbers: calculated values for historical commits are written only for the final state, as decided in the scope synthesis). Remove `_materialize` and the old-file branches. `import_run` keeps working through it, and is the entry a convert command would call.

**Test scenarios:**
- Loading a small model gives the same calculated cells and failures as the previous full path (kept as a reference in the test only).
- A model larger than the chunk budget loads in several chunks and gives identical results to one chunk.
- A load that fails in a later chunk leaves no trace of the model (one transaction).
- A lag chain spanning a chunk boundary calculates correctly.
- A model with a calculated item over 5,000,000 combinations loads without materializing all of them in memory (budget respected).
- Re-loading a model replaces it atomically and keeps its position.

**Verification:** Peak memory of loading the 73k-cell real model is below the model's in-memory size and does not grow with a larger synthetic model.

### U6. Equivalence and scaling tests

**Goal:** The tests that make R1 and R4 checkable: incremental equals from-scratch, and cost does not scale with model size.

**Requirements:** R1, R4.

**Dependencies:** none to start; grows as U4 and U5 land.

**Files:** `tests/test_store_equivalence.py`, `bench/store_append.py` (new).

**Approach:** Randomized sequences of appends (values, nil, missing, overrides, cell formulas, duplicates, multi-row) on a model with chained and multi-dim formulas and checks; after each step compare `read_cells` and `check_failures` with a from-scratch load of the same final state through the batch path. A scaling script appends one cell to synthetic models of 600, 18k and 72k cells and reports time and memory.

**Test scenarios:** the randomized equivalence (seeded, many trials) and one deterministic test per finding from the reviews; the scaling script fails if time at 72k exceeds a small multiple of time at 600.

**Verification:** Equivalence holds for all trials; append time is flat across the three sizes.

### U7. Reads follow the new state

**Goal:** `read_cells`, `read_cell` and `check_failures` use tombstones, the marker, and the typed decoder; they select only what they need.

**Requirements:** R5, R6, R8.

**Dependencies:** U2, U4.

**Files:** `src/tracemodel/store/duck.py`, `tests/test_store.py`.

**Approach:** Skip tombstones and the entered-over-formula duplicate; return "not calculated" when `calc_commit` is behind the latest commit; `read_cell` selects one item's definition instead of parsing all items (about 120 ms on the real model) and uses commit info instead of a `DISTINCT` scan; `check_failures` returns the latest failing result per run.

**Test scenarios:**
- `read_cells` after a cell becomes missing omits it.
- A file whose `calc_commit` lags (simulate a crash by raising before the marker) reads as "not calculated" and `check_failures` says so rather than returning `[]`.
- `read_cell` on a calculated cell after several commits shows its history of values.
- Read latency on the real model stays near 20 ms per page and drops for one cell.

**Verification:** Existing read tests pass; the review's repros for stale and duplicated cells now pass.

## Open Questions

### Deferred to Implementation

- Whether the static reads of pointer-following formulas need the pointer's entered value to be seeded when edges are derived; if so, edges for those cells are derived with the pointer cells seeded.
- The exact ordering inside an item for lag chains across chunks (coordinate order versus the item's own dimension order).
- Chunk budget default and how it counts fan-in of wide aggregates.
- How to keep the definition-only `Model` in step when a store connection sees a definition change by another writer (invalidate on a definition version stored with the model).

## Risks and Dependencies

- A write that reaches a wide aggregate (a total over thousands of companies) must load all its inputs; that is inherent, but a chunk budget has to count it or memory is unbounded.
- Static reads over-approximate (pointers, `.sel`, both branches), so some writes recalculate more cells than strictly needed. Correctness is unaffected; the cost is bounded by the over-approximation, to be measured on the real model.
- The seed hook adds public surface to the core `Model`; it must be documented as store plumbing and covered by U1's equivalence tests.
- The unit order assumes the edge table stays small enough to join; edges equal the total reads in the model, which for roll-ups over large dimensions can be large. Measure on the real model before deciding on batching of edge writes.

## Sources and Research

- Review of `feat/store-queries`, correctness, adversarial, performance and testing/maintainability reports: `/tmp/compound-engineering/ce-code-review/20261127-012748-st01/*.json`, repro scripts in the session scratchpad (`rv_corr_*`, `rv_adv_*`, `rv_perf_*`, `rv_test_*`).
- Measurements on the real 72,970-cell model: load 5.4 s, one-cell append 7.7 s, dependents index over 4 minutes, page read 18 ms.
