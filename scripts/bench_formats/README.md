# Storage-format benchmark

Compares ways to store a sparse, versioned cell store (cells keyed by item and coordinates) for a scale-to-zero reader:
every measurement is a **fresh process**, with the backend's files evicted from the page cache first.

```
python gen.py DATA --cells 10000000 --commits 50      # master (every version) + snapshot (one row per cell). Made-up data.
python run.py prep DATA                                # pick query targets by size: ~10, ~250, ~7000 cells, and the largest item
./build_each.sh DATA sqlite rocksdb ...                # one process per backend (a failure shows; memory does not pile up)
python run.py bench DATA --reps 5                      # cold reads on the snapshot stores; --hist resolves from the versions
python run.py report DATA
python imports.py                                      # what importing each option's libraries costs a cold start
```

- Two stores per backend: `b_<name>` the snapshot (current state, no `source`), `h_<name>` the history (every version).
  Reads of current state use the snapshot; one cell's history uses the history store. `--hist` runs the item reads against the
  versions too, and every answer must match by digest (the snapshot equals the resolved history).
- Backends (all MIT / Apache-2.0 / public domain): DuckDB over Parquet (VARIANT or JSON coords, several row-group sizes),
  PyArrow over Parquet (JSON coords, or one column per dimension), DataFusion over Parquet, Vortex, SQLite, RocksDB (rocksdict),
  DuckDB's own table file. Not run, for licence/governance: Lance (LanceDB), TileDB, Polars.
- `SQLiteHash` (`sqlite_hash`) stores the coordinates once per distinct set, keyed by a hash. gen.py's data shares coordinates
  less than the real data does: `python remap.py DATA DATA_SHARED --share 8.6` folds them to that ratio first.
- Results and what they mean for the store: [FINDINGS.md](FINDINGS.md).
- Not covered: object storage (everything is local NVMe), writes and compaction of the Parquet options, many concurrent readers.
- The `import` column in a run's output is the same for every backend (backends.py imports them all): use `imports.py`.
