# Findings: storing a sparse, versioned cell store for a scale-to-zero reader

What was measured, on made-up data shaped like a real extracted-reports model, and what it means for the store.
Reproduce with the steps in [README.md](README.md).

## The question

A cell is an item at coordinates (a few labelled dimensions such as company, period, column). The store is read by a process
that starts cold for every request (scale to zero), appended to while it is read, and never queried through SQL by users. What
file format and engine give the fastest first page of cells, keep appending without freezing readers, and need no extra
buffer file?

What counts, and what does not:

- **Cold, always.** Every measurement is a fresh process with the files evicted from the page cache: import, open and query.
  A warm in-process number misleads.
- **Size by cells, not versions.** Reads serve a snapshot (one row per cell, the current value). Versions are only for one
  cell's history and as-of reads.
- **Paged reads.** A reader asks for the next 100 cells after a cursor. The cost that matters is the seek to a page and a
  small fetch, not reading 100,000 cells.
- **True open source only** (MIT, Apache or public domain, no commercial entity behind it). Lance, TileDB and Polars were left
  out for that reason.

## Results (10M cells, cold, open + first query, ms)

| Query                              | SQLite (JSONB coords) | RocksDB | DataFusion | DuckDB over Parquet (JSON) | DuckDB over Parquet (VARIANT, 122k row groups) |
| ---------------------------------- | --------------------: | ------: | ---------: | -------------------------: | ---------------------------------------------: |
| Item of 66 to 7,000 cells          |                  4–11 |    11–23 |      37–46 |                      50–65 |                                           63–80 |
| A page of 100 (any position)       |                 3.5–4 |    16–23 |      37–46 |                      50–65 |                                           63–80 |
| Selective filter (42 of 132,740)   |        9 (with index) |      271 |         64 |                         64 |                                             136 |

Notes (the ranges span the queries in the row; the per-query numbers are in the run's `report`):

- SQLite's wins come from what it does not do: it opens in about 1 ms, parses nothing in Python and seeks into a B-tree.
  Library import costs over an empty Python are SQLite 1 ms, RocksDB 3, DuckDB 60, PyArrow 140, Vortex 165 (`imports.py`).
- DuckDB with VARIANT shreds each dimension into its own typed column, which compresses best (smallest file) but makes the
  Parquet footer large when row groups are small (8k rows: 4 MB footer, 187 to 349 ms). It needs row groups of 122k rows.
- RocksDB has no secondary index, so a filter is a scan of the item's keys.
- A selective filter on SQLite needs an expression index on the JSON path
  (`json_extract(coords, '$.<dim>')`, written as a literal path) and an `ANALYZE`; without statistics the planner range-scans
  the primary key. With the index the filter went from 14.6 ms to 0.03 ms.
- Decoding coordinates in Python costs about 0.4 µs per row (msgpack), 0.6 (BSON), 1.4 (`json.loads`), against 0.05 for a
  text search. BSON is not a speed fix; not decoding in Python at all is.

## Size on disk, 10M cells (MB)

| Store                                   | Snapshot | History (every version) |
| --------------------------------------- | -------: | ----------------------: |
| Parquet, VARIANT coords                 |      165 |                     499 |
| Parquet, JSON coords                    |      205 |                     540 |
| Vortex                                  |      256 |                     824 |
| DuckDB native file                      |      274 |                   1,089 |
| RocksDB (zstd)                          |      349 |                   1,109 |
| SQLite, JSONB coords                    |    1,125 |                   4,990 |
| SQLite, JSONB coords, two indexes       |   ~1,830 |                   4,990 |

SQLite does not compress, so it is 6 to 10 times Parquet. History is dominated by `source` (about 300 bytes a version).

## Writes while reading (SQLite, WAL, 10M cells, JSONB, two indexes)

- 1 changed cell about 0 to 2 ms (3.3 ms with `synchronous=FULL`); 1,000 changes 11 ms; 100,000 changes about 800 ms.
- A reader in another process during writes: 863k reads, worst 0.5 ms. Reading the item being rewritten: 20,712 reads, worst
  1.7 ms, 21 distinct states and all of them whole commits, none torn.
- Appends need no buffer file: the WAL is the buffer.

## Storing the coordinates once per distinct set, keyed by a hash

Many cells share the same coordinates, so a `coords` table keyed by a 64-bit content hash (BLAKE2b of the canonical JSON), with
cells pointing at it, saves space. `SQLiteHash` in `backends.py` does it, with a `coords_dim(dim, label, h)` table so a filter
is one fixed statement with bound parameters for any dimension: `h IN (SELECT h FROM coords_dim WHERE dim = ? AND label = ?)`.
A second hash detects a collision at build time.

Sharing was measured on the real data (about 8.6 cells per distinct coordinate set). The generated data shares less (about 2.5),
so `remap.py` folds it to the same ratio. Result at 10M cells with that sharing:

| Cold, ms                         | Flat JSONB, 2 indexes | Hash + side table |
| -------------------------------- | --------------------: | ----------------: |
| Page of 100                      |             4.3 - 4.6 |           15 - 16 |
| Item of 250 cells                |                     5 |                31 |
| Item of ~7,000 cells             |                    11 |               428 |
| Filter, selective                |                    12 |                31 |
| One cell's versions              |                   3.5 |               3.8 |
| Snapshot size (MB)               |                 1,829 |               634 |
| History size (MB)                |                 4,990 |             4,307 |

It is 2.9 times smaller (snapshot) and about 3 to 40 times slower on the reads that return cells. A page touches up to 100 random pages of the coordinates
table instead of a few adjacent ones, and cold each is a disk read (a repeat in one process fell from 419 ms to 22 and then
10). On the filter itself, `IN` over an index (1.5 to 3.6 ms when selective, 6 to 111 when not) beat joining every cell to its
coordinates and filtering the JSONB per row (13 to 157 selective, 14 to 167 not), at 1M cells. The side table matched an
expression index on the coordinates within a few milliseconds and needs no per-dimension index or literal path (it cost 15 MB
on a 70 MB file). But the dedup itself costs more in latency than it saves, and size is not the constraint.

## What it means

SQLite in WAL mode, with the coordinates stored inline as JSONB, is the only tested option that meets all of: a cold first page
in a few milliseconds, appends while readers read, and no extra buffer. Expression indexes on the dimensions that are filtered
on, and `ANALYZE` after a rebuild, make filters a seek.

Limits to accept:

- **One machine, local disk.** WAL needs shared memory, so no network file systems. One writer at a time (readers never block).
- **Size.** 6 to 10 times Parquet. It matters for restoring a database from object storage on a cold start (not measured).
- **Indexes cost space** (about 28% each) and an expression index needs a literal JSON path, so a statement is per dimension.
- **SQLite 3.45 or newer** for JSONB. JSONB is SQLite-specific; other tools read the coordinates through an export.
- Backups must include the `-wal` file.

## Not measured

Object storage (everything here is local NVMe); the Litestream VFS or any S3 file mount; many concurrent readers; compaction
of the Parquet options; RocksDB with a reader and a writer in separate processes.
