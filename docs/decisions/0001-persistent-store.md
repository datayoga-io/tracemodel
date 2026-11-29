# ADR 0001: A persistent store behind one interface

- **Date:** 2026-11-29
- **Status:** Accepted
- **Scope:** `tracemodel.store`, `tracemodel.store.persistent`

## Context

Models need to be kept between runs, opened cold for every request, and read a page at a time, while a writer appends. The
store's readers start from nothing, so the time to the first page decides how it feels, and a write must not block them.

## Decisions

- **One interface, `Store`, and engines behind it.** Callers (the studio, agents, scripts) use `Store` and its
  `capabilities`, never an engine. A new engine is one class, and `tests/test_store_contract.py` is the suite it must pass.
- **The engine that ships is `PersistentStore`: one file on disk.** It is built on SQLite in WAL mode, which is an
  implementation detail: users open it with `tracemodel.store.open_store(path)` and need nothing installed. SQLite was chosen
  by measuring ten million made-up cells cold against RocksDB, DuckDB over Parquet, DataFusion, PyArrow and Vortex: a page in
  4 ms, a selective filter in 9 ms with an index, and a writer that never blocks readers.
- **A write calculates what it reaches.** It adds a commit and recalculates only the cells that read the changed ones, from a
  stored dependency graph; reading never calculates.
- **Inside the engine, how the cells are kept is a second seam: `Layout`.** The engine owns the file, the log, the commits,
  the definitions and the transactions; a layout owns the cells, their history, the calculated values, the dependency edges
  and the check results, and answers in terms of the model's own names (a cell is `(item, labels)`). A columnar file, Parquet
  segments or a sparse-array engine is one more `Layout`, not a rewrite. The contract suite runs on the SQLite layout and on a
  second, deliberately different one (`tests/dict_layout.py`, plain dictionaries), so the seam is tested, not just described.
- **Each layout is a folder, with its dependencies named.** `tracemodel/store/layouts/` holds the interface (`base.py`), the registry
  (`registry.py`) and one folder per layout (`sqlite/` ships). A folder's `__init__.py` is its manifest (a name, a summary, the pip
  requirements and the modules it imports beyond the standard library), and its heavy imports are made only when it is used, so
  listing layouts needs none of them. A layout may import the interface, `calc`, `fastjson`, `values`, its own files and what its
  manifest declares, and nothing else, and the engine imports no layout directly; `tests/test_layouts.py` checks both for every folder,
  so the boundaries of ten layouts stay where they are drawn. An installed package adds a layout with an entry point in the group
  `tracemodel.layouts`; a store file records the layout's name and is opened by that layout. The engine's own catalog and log stay in
  SQLite (it is the dependency-free core), so what is pluggable is where the cells live, not the catalog.
- **The layout that ships keeps cells as small integers.** Each dimension has a dictionary of its labels, each distinct set of
  labels is one row of a per-model coordinate table (the cells of one fact share it), and a cell is a number beside a
  reference to that row, with an index per filtered dimension on the coordinate table. A first version that spelled the
  coordinates out in every row was 4.5 GB for 4.2 million cells; an earlier try at storing them once, keyed by a hash, was
  slower to read because its rows sat in random order. Rows are numbered in the order they are first stored and cells are
  read in that order, so a fact's cells sit together; that order is also what paging follows.
- **A label's id says nothing about order.** Ids are given when a label is first used and never reused; its `rank` (its
  position in the dimension's own order) is stored beside it, so a range over an ordered dimension is a join on `rank`, not an
  assumption about ids. Appending a label never renumbers anything.
- **The current value of a cell is a row of its own, apart from its history,** so a hot read does not resolve versions.
- **A read names a model by its definition version and builds nothing.** Opening a store and reading a first page needs no
  model, so the cost of the first page does not grow with the number of labels.
- **A stored model is changed by `Store.apply(name, ops)`, with the library's own rules.** The ops are replayed on a `Model` that holds
  the definition and no values, so the library decides what is allowed and what the new definition is, and the store repeats none of
  its rules. A change of values is written like `append`. A change of the definition makes a new version of the model: the entered
  values of every commit that still have a cell are carried over (a removed item's or label's are not), this call's values are
  entered as its commit, and everything is calculated as in an import; the log holds the ops, not the rows. Measured on the annual
  reports store (137,616 cells, 19,314 items): a value change takes milliseconds, a definition change 5.3 s and 360 MB at peak.
  Carrying over only the cells a change reaches (a `Layout` hook) is not built: it is a follow-up if that cost matters.
- **The log is optional, and kept by default.** With it the file is derived and can be rebuilt, which is how a new storage
  format is adopted. Without it the file is the record. The choice is made when the store is created, and can only go from
  kept to not kept.

## Consequences

- One machine and a local disk, one writer at a time. A model has one line of commits: no branches or review.
- A different engine (a server database, an object store) can be added later without touching callers, if it fills in the
  same interface and passes the contract tests; a different arrangement of the cells needs only a `Layout`.
- Cells come back in the layout's own stable order (for SQLite: the order their coordinates were first stored), not sorted by
  label. Callers that need an order sort what they got, or ask for a range of an ordered dimension.
- A model's first write in a process builds its definition (once per process), which is what a large dimension costs.
