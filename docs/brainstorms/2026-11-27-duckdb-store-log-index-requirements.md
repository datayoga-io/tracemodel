---
date: 2026-11-27
topic: duckdb-store-log-index
---

# A store-backed model: the commit log is the record, DuckDB is its index

## Summary

A store-backed model keeps the library's own commit log as its only record, with the full history model: branches, review and approve, rebase, definition changes and a tamper-evident chain. A rebuildable DuckDB index beside the log keeps reads of a few cells or an aggregate fast on large models. Writers take turns under a short lock, readers never block, and the commit that finds enough uncompacted log does the compaction itself.

---

## Problem Frame

The DuckDB store built so far keeps cell values with an integer commit number and a message. It has no commit hashes, parents, authors, branches, reviews or definition history, so it cannot hold what the library's `Repo` holds. Re-importing a model deletes its history. The studio still rebuilds a whole in-memory repo to open a model, so none of the fast reads reach it.

The store is meant for large models where a read touches a few cells or one aggregate. DuckDB allows one process to write a file, or many to read it, never both. A design that keeps the record inside the DuckDB file therefore forces readers to wait for writers, or forces a server process in front of the file.

Writes also have to follow the size of the change and not the size of the model. The earlier plan for Excel-style writes covers that part; this brief covers where history lives and how readers and writers share it.

---

## Key Decisions

- **The log is the record; DuckDB is a derived index.** This replaces the earlier direction that the DuckDB file is the record. The log already has hash chaining, branches, reviews and torn-write recovery, and a copy of it is a complete backup. Losing the index costs a rebuild, never data.
- **The record is the library's commit log, with one revision.** A commit names its changes by count and last change id instead of listing every id, so a commit of any size is one small record and a load is one commit. The index, the compacted segments and the calculated-value tail live in separate files beside it and can be deleted and rebuilt. Older logs are not read: the project is alpha and every model starts empty.
- **Writers take turns; there is no server.** One short lock covers checking the head and appending. DuckDB cannot read a file another process is writing (tested on 2.0.1 and documented), so the store never opens a DuckDB database file.
- **The index is Parquet files plus a plain JSONL tail, read through in-memory DuckDB.** Log lines start with a checksum that DuckDB cannot parse, so the writer appends a derived plain copy of each commit's rows to the tail under the same lock.
- **Reads as of a commit or branch filter every version through the ancestry of the head asked for.** No snapshot is kept per branch. Measured on 9M versions it is as fast as a snapshot (1.3-1.7 ms a cell, about 9 ms an item sum).
- **Compaction happens inside the commit that crosses a threshold.** No background process runs. That commit is slower. The threshold has a default and is configurable per store.
- **Several writer processes, Quack and DuckLake are out.** DuckLake is too heavy, and Quack is untested and needs a server process.
- **History is kept in full.** Memory when reading and writing matters; storage size does not.

```mermaid
flowchart TB
  W[Writers, one at a time] -->|short lock: check head, append| L[(Commit log: the record)]
  W -->|same lock: derived rows and calculated values| T[Derived tail]
  T -->|threshold crossed in a commit| C[Compaction inside that commit]
  C --> S[Parquet segments + manifest]
  R[Readers, any number] -->|never block| S
  R --> T
```

---

## Requirements

**The record and its history**

- R1. A store-backed model's only record is the library's commit log, in which a commit names its changes by count and last change id.
- R2. The store supports everything the library's history supports: hash-addressed commits with parent, author and time; branches; rebase and conflicts; review, approve and comment records; and definition changes as commits.
- R3. The log is tamper-evident, and a crash mid-commit is recovered: a cut-short last line and changes left without their commit are dropped, and no complete commit is lost.
- R4. A copy of the log alone is a complete backup, and the index can be deleted and rebuilt from it.

**Reads**

- R5. A read of a few cells, an aggregate, or a page of an item takes time close to flat in the model's size once compacted, plus the cost of the uncompacted tail.
- R6. Reads never block on a writer, never calculate, and see every complete commit and no partial one.
- R7. Reads work as of any commit or branch head, not only the latest.
- R8. Callers filter, page and aggregate cells without writing SQL, and can read check history.
- R9. Calculated values are stored with the commit that produced them, and an index that is missing or behind the log is detected and reported, never read as healthy.

**Writes and compaction**

- R10. A write's cost follows the changed cells and what they reach, as in the Excel-style writes plan, and a commit of any size is streamed and never held whole in memory.
- R11. Writers take turns. The lock covers only the head check and the append, and calculation runs outside it.
- R12. When two writers change the same cell from the same parent, the second gets a conflict error under the library's rules and nothing is overwritten.
- R13. The commit that finds the uncompacted log over a threshold compacts it; the threshold has a default and is configurable per store.
- R14. A writer that waits for the lock gives up after a bounded time with a clear "store busy" error.
- R15. A commit that changes a formula recalculates every affected cell, however many that is.

**Lifecycle and safety**

- R16. The log and the index carry format versions, and a version the code does not know is reported clearly.
- R17. Calculated values carry the engine version that produced them, and a verify command checks the index against a fresh calculation from the log.
- R18. A rebuild command recreates the index from the log alone.
- R19. A process killed at any point in a commit or a compaction leaves the model readable and the index repairable, proven by tests that kill the process mid-write.
- R20. A convert command loads existing data as one large batch commit onto an empty model.
- R21. Formulas read from a log are treated as untrusted code, and temporary files that hold model data are private and removed.
- R22. Commits, lock waits and compactions are logged with their durations.

**Integration**

- R23. The studio and the MCP server read and write through the store, and the studio no longer replays the whole log to open a model.

---

## Key Flows

- F1. A commit
  - **Trigger:** A writer commits changes to a branch.
  - **Steps:** The writer reads the branch head and the stored values it needs, calculates the dirty cells, takes the lock, checks the head is unchanged, appends the commit and the calculated values, and releases the lock. If the head moved, it rebases or reports a conflict. If the uncompacted tail is over the threshold, it compacts before returning.
  - **Covered by:** R10, R11, R12, R13

- F2. A read
  - **Trigger:** A reader asks for cells, an aggregate or a page.
  - **Steps:** The reader opens the Parquet segments and the derived tail without taking any lock, skips an incomplete final line, and answers from the union.
  - **Covered by:** R5, R6, R7, R8

---

## Acceptance Examples

- AE1. **Covers R6, R11.** While a writer is appending a commit, a reader in another process returns the previous commit's values. It does not fail, wait, or see half the commit.
- AE2. **Covers R12.** Two writers on the same branch change one cell from the same parent. The first commits; the second gets a conflict that names the cell and the parent, and the log holds only the first change.
- AE3. **Covers R13.** The uncompacted tail crosses the threshold during a commit. That commit takes longer, afterwards the tail is empty, and every read returns the same values as before.
- AE4. **Covers R4, R9, R18.** The index files are deleted. Opening the model reports that it is not indexed, a rebuild restores it, and the values equal a fresh calculation from the log.
- AE5. **Covers R9, R19.** A process is killed after appending a commit but before its calculated values. A reader sees the commit's inputs and is told its calculated values are not current, and the next writer completes them.

---

## Scope Boundaries

### Deferred for later

- Several writer processes at once, through the Quack server protocol or DuckLake.
- Pruning or compacting away history.

### Outside this scope

- A JSONL export utility. The log is already JSONL, so copying it is the backup.
- Reading or migrating logs and store files from earlier versions. The log format changes without a migration, and every model starts empty.

---

## Dependencies / Assumptions

- Advisory file locks need a local filesystem. DuckDB's documentation warns against locked files on network storage, and the same caution applies here.
- The read-time measurements come from a 12-core machine with simple numeric rows. Real rows with source data and formula objects are larger and slower, and are not measured.
- The library's log append is not safe for several processes today. It checks the file size and then appends, with no lock between the two, so planning adds the lock.
- Quack is new and its release status varies between sources. It has not been installed or tested here.

---

## Outstanding Questions

### Deferred to Planning

- How a store-backed repo gives the studio and the MCP server a working model that fills in cell values from the store on demand. The studio reads `repo.model` 16 times.
- The shape and location of the calculated-value tail, and how it stays checkable against the chain.
- Default compaction thresholds, from a measurement against a real model.
- How a definition change marks the cells it affects as dirty.
- The lock mechanism across processes, and what readers do at a torn final line of the tail.
- The bound on rebuild time for a very large model.

---

## Sources / Research

- `src/tracemodel/repo.py`, `src/tracemodel/log.py` and `src/tracemodel/ops.py`: the history model the store has to match.
- `src/tracemodel/store/duck.py`: the integer-commit store this replaces for history.
- `docs/plans/2026-11-27-001-feat-excel-style-writes-plan.md`: the write path this builds on.
- `docs/decisions/0001-log-as-record-duckdb-as-index.md`: the decision record with the measurements behind these choices.
- `docs/plans/2026-11-27-002-feat-log-backed-store-plan.md`: the implementation plan for this brief.
