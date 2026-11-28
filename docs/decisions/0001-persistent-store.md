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
- **Coordinates are inline in each cell row, with an index per dimension.** Storing each distinct coordinate set once, keyed
  by a hash, made the file 2.9 times smaller and cell reads 3 to 40 times slower, and size is not the constraint.
- **The current value of a cell is a row of its own, apart from its history,** so a hot read does not resolve versions.
- **The log is optional, and kept by default.** With it the file is derived and can be rebuilt, which is how a new storage
  format is adopted. Without it the file is the record. The choice is made when the store is created, and can only go from
  kept to not kept.

## Consequences

- One machine and a local disk, one writer at a time. A model has one line of commits: no branches or review.
- A different engine (a server database, an object store) can be added later without touching callers, if it fills in the
  same interface and passes the contract tests.
