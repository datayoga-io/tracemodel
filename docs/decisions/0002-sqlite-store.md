# ADR 0002: A SQLite store, with the log optional

- **Date:** 2026-11-28
- **Status:** Accepted
- **Scope:** `tracemodel.store.sqlite`, a single-file store
- **Related:** `scripts/bench_formats/FINDINGS.md`, ADR 0001

## Context

The store's readers start cold for every request, so the time to the first page of cells decides how it feels, and its
writes must append while readers read, with no buffer file standing beside the data. `scripts/bench_formats` built the
same made-up data (10M cells) into SQLite, RocksDB, DuckDB over Parquet, DataFusion, PyArrow and Vortex and ran the same
reads cold. Only SQLite in WAL mode met all of it: a page in 4 ms (DuckDB over Parquet 50 to 70, RocksDB 16 to 23), a
selective filter in 9 ms with an index, and a writer that never blocks readers (863k reads during writes, worst 0.5 ms).

## Decisions

- **The store is `DuckStore`'s model on SQLite.** A write adds a commit and recalculates only the cells it reaches, from a
  stored dependency graph; reads never calculate. It is a new class, not a change to `DuckStore`, which stays until the
  MCP server has moved. The studio has: it reads its models from this store (`tracemodel-studio --sqlite`), through
  `read_cells`, `read_cell` and `check_failures`, without loading a model.
- **Coordinates are inline JSONB in the cell row, with an index per dimension.** Storing each distinct coordinate set once,
  keyed by a hash, made the file 2.9 times smaller and the reads that return cells 3 to 40 times slower (a random page read
  for each cell's coordinates), and size is not the constraint. It is rejected.
- **The current value of a cell is a row of its own, apart from its history.** A hot read does not resolve versions.
- **The log is optional, and kept by default.** With it the SQLite file is derived and can be rebuilt, which is how a new
  schema or storage format is adopted. Without it the file is the record. This reverses ADR 0001's rejection of "a mix,
  chosen per model", on purpose: the choice is per store, made when it is created, and can only go from kept to not kept.
- **The log is the store's own JSONL, not the library's hash-chained commit log.** This store has no branches or review, so it
  has nothing for a chain to protect; `LogStore` remains the store for those.

## Consequences

- One machine and a local disk (WAL needs shared memory), one writer at a time, and a file several times Parquet's size.
- A model's calculated values and history are in the file, so a backup is the file with its `-wal`, or the log.
- Object storage (Litestream-style replication, a read-only VFS) is not part of this decision and was not measured.
