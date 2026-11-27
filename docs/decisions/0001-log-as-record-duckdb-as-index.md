# ADR 0001: The commit log is the record, DuckDB is a rebuildable index

- **Date:** 2026-11-27
- **Status:** Accepted
- **Scope:** `tracemodel.store`, the DuckDB-backed storage for large models
- **Related:** `docs/brainstorms/2026-11-27-duckdb-store-log-index-requirements.md`, `docs/plans/2026-11-27-001-feat-excel-style-writes-plan.md`, `docs/plans/2026-11-27-002-feat-log-backed-store-plan.md`

## Context

The first DuckDB store kept cell values in a DuckDB file with an integer commit number and a message per commit. Reviews of it found three problems:

1. **It lacked the library's history model.** The library's `Repo` has hash-addressed commits with parents, authors and times, branches, rebase and conflicts, review/approve/comment records, definition changes as operations, and a tamper-evident chain. The store had none of these, and re-importing a model deleted its history.
2. **Writes loaded and replayed the whole model.** One changed cell on a 73k-cell model took 6-8 s. The Excel-style writes plan fixed this by recalculating only dirty cells from stored values.
3. **It could not serve readers while a writer worked.** A store used by a studio, an MCP server and batch jobs needs reads that never wait.

The intended workload is a large store where a read touches a few cells or one aggregate, and where memory during reads and writes matters but storage size does not. Models start empty, and legacy data is not a concern beyond a convert command.

## Decision drivers

- Full history, branches and review on large models ("all of the above": propose and approve, parallel editors, audit trail, what-if scenarios).
- Reads never block on a writer.
- No server process to run or monitor, and no heavy new dependency.
- Writes that follow the size of the change.
- Recoverability: an index that is lost must never mean data that is lost.

## Decisions

### D1. The library's commit log is the record

A store-backed model's only record is the library's Repo commit log, in its existing format. DuckDB holds a derived index that can be deleted and rebuilt from the log.

This reversed an earlier decision in the same discussion, that the DuckDB file is the record and JSONL is a backup export. It was reversed because the log already provides the chain, branches, reviews and torn-write recovery, and a copy of it is a complete backup. The earlier choice would have kept the record inside a file that other processes cannot read while a writer holds it (D3).

- **Rejected: the DuckDB file is the record.** It reimplements the log's semantics in SQL and ties readers to the file lock.
- **Rejected: a mix, chosen per model.** Two storage paths to maintain and test.

### D2. The log is the library's Repo log with one revised record; the index and calculated values live in sidecar files

The log keeps its record kinds (change, commit, ref, review), its hash chains and its checksummed lines. One record changes: a commit no longer lists the id of every change it contains. It carries the count and the id of its last change. Changes are written together and hash-chained in order, so the last id commits to every change before it, the commit's hash still covers all of them, and a commit's changes are the `count` changes that end at that id.

The reason is size. A commit line that lists its changes is 3.5 MB at 100,000 changes and about 350 MB at 10M, and the library holds the whole list in memory (`Commit.changes`). With the revision a commit record has constant size, a load of any size is one commit, and a writer streams one line per operation without holding their ids. Only the commit record is affected: it is constructed and read in `log.py` and in one place in `repo.py`, and the studio and the MCP server do not touch it.

The format becomes `tracemodel-log/2`, and logs in the earlier format are not read. There is no migration, because the project is alpha and models start empty.

A log that ends in changes with no commit, which is what a crash in the middle of a large commit leaves, is recovered by dropping them, as a cut-short last line is dropped today.

The index (Parquet segments and a manifest) and the calculated-value tail sit beside the log in separate files and can be removed at any time.

- **Rejected: a new combined log format.** It would force conversion of everything that reads a log and require redefining the chain rules.
- **Rejected: keep the commit record and split large loads into bounded commits.** It needs no format change, but a load then appears in history as many commits and the id list still has to be held for each.

### D3. Writers take turns under a short lock; there is no server

A short lock covers only checking the branch head and appending. Calculation happens outside it. If the head moved, the writer rebases or reports a conflict under the library's existing rules. A writer that cannot get the lock gives up after a bounded time with a "store busy" error.

- **Rejected: several processes writing a DuckDB file.** DuckDB does not allow it (see evidence).
- **Rejected: one process that owns the file and serves others (including the Quack protocol).** It needs a long-running process, and other processes lose direct file access. Quack is new, and its release status differs between sources. It was not installed or tested.
- **Rejected: DuckLake with a shared catalog.** Too heavy for this use.

### D4. Readers never block, and read the index plus the log tail

A reader queries the Parquet segments and the derived tail through in-memory DuckDB, takes no lock, and skips an incomplete final line. It sees every complete commit and no partial one. The log file itself is not queried: each line begins with a checksum that DuckDB cannot parse as JSON, so the writer appends a plain JSONL copy of each commit's rows to the tail under the same lock, right after the log. This avoids both published snapshot copies (which are stale and cost a file copy per publish) and a server.

### D5. Compaction runs inside the commit that crosses a threshold

When a commit finds the uncompacted log over a threshold, that commit compacts it before returning. No background process or scheduler exists. The threshold has a default and is configurable per store. A commit that compacts is slower, and that was accepted.

An explicit compact or rebuild command remains for repair and for the end of a batch load. If nothing ever compacts, the system stays correct and reads slow as the tail grows.

- **Rejected: a background daemon.** Not serverless.
- **Rejected: reader-triggered compaction.** Readers may not have write permission.
- **Not chosen as the main path: explicit-command-only.** It is left as a manual option, because relying on someone to run it fails silently.

### D6. Conflicts are errors, not overwrites

Two writers changing the same cell from the same parent: the second gets a conflict error under the library's rebase rules. Silent last-write-wins is not allowed.

### D7. A formula change recalculates every cell it reaches

Definition changes are commits like any other. A commit that changes a formula on an item with millions of cells recalculates all of them and is a long commit. This was accepted.

### D8. History is kept in full

Memory use when reading and writing matters; storage size does not. No pruning is planned.

### D9. The JSONL export utility is dropped

Because the log is JSONL, copying it is the backup. The separate export utility asked for earlier is unnecessary.

### D10. Writes follow the Excel-style design

A write recalculates only dirty cells, found through a stored dependency graph, from stored values, and stores calculated values with the commit. Nothing replays the history. This was decided in `docs/plans/2026-11-27-001-feat-excel-style-writes-plan.md` and carries over unchanged.

### D11. The index is Parquet files and a plain JSONL tail; there is no DuckDB database file

Compacted segments are Parquet files, the tail is plain JSONL, and DuckDB reads both through in-memory connections. No process ever opens a DuckDB database file, so DuckDB's file lock never applies. Parquet read as fast as a DuckDB table in the measurements below.

### D12. Reads as of a commit or branch filter every version through the head's ancestry

Cell and calculated rows are kept for every version, keyed by commit. A read as of a branch head filters them by that head's ancestry and takes the latest version of each cell. No snapshot is kept per branch. On 9M versions this was as fast as a snapshot, with no snapshot to keep current (see evidence). How the ancestry is represented changed after the first draft: see D17.

### D13. Reads while the index is behind return the previous complete state, flagged, and never raise

A commit appends to the log first and to the index second, so a reader can find the index one commit behind (a commit's last few milliseconds, or a crash between the two). Such a read answers with the last complete block of the index and says so: `health` reports `Behind`, and an aggregate or a cell read carries `behind: True`. The next writer repairs the index. A caller who wants an error passes `on_behind="raise"` and gets `IndexBehind`. An index that is stale or was never built has nothing to answer with, so it raises, with the rebuild command in the message. This was the user's decision.

- **Rejected: raise whenever the index is behind.** A reader would fail during every commit.
- **Rejected: answer from the log tail.** The log is not queryable (D4), and the answer would need calculating.

### D14. The store-backed repo reads through a state-reader protocol

`StoreRepo` answers the `Repo` API from the index. Its data comes through a small read interface, `tracemodel.state`, which both `Model` and the store's read-only view (`StoreRepo.at`) implement. `ops.state` and `diff` take any such reader, so the logic exists once and runs on both. `StoreRepo.model` is a definition-only working model that reads cells from the index when asked (`Model.provider`); an ordinary model is unchanged. This was the user's decision.

- **Rejected: a store-specific copy of diff and the op logic.** Two implementations to keep equal.
- **Rejected: build a full `Model` from the index.** It is what the store exists to avoid.

### D15. Switching the studio and the MCP server, and removing `DuckStore`, are separate follow-up plans

The plan first ended with the studio and the MCP server on the store and the old `DuckStore` removed. They are separate plans now, and `DuckStore` stays until the studio and the MCP server have moved. The log-backed store does not depend on them. This was the user's decision.

### D16. A bulk load is one commit streamed through a staging file

`LogStore.load` writes a model's definition and values into an empty model as one commit, in a way that keeps memory to a chunk:

1. The changes are streamed into a staged log file, chained from the heads seen at the start.
2. The derived rows are written in chunks to an unlisted staged tail: the cells, then each formula item's cells generated from the dimension labels and calculated 20,000 at a time in item order, then the checks. Earlier values are read back from a file-backed DuckDB in the staging directory.
3. Under the writer lock, the loader checks that the log is unchanged (else it stages again), appends the staged file in bounded chunks, and writes the commit row last. It then publishes the small final block and lists the staged tail in one manifest replace.

Readers see nothing of the load until that replace. A crash while staging leaves the log untouched. A crash after the append leaves the index behind (D13), and the next writer repairs it in chunks. A load that finishes compacts the tail it leaves before it returns, so a reader does not hold it whole. Loading into a model that already has a definition is refused.

- **Rejected: split a large load into bounded commits.** Already rejected in D2: it shows in history as many commits.

### D17. Every derived row carries the integer ordinal of its commit

A head's ancestry is stored as runs of consecutive ordinals, and every derived row has the ordinal of its commit (`BIGINT ord`). A read as of a head asks up to 16 runs as `ord BETWEEN` predicates, which prune Parquet row groups and need no join. More runs go through a small integer table. The first draft joined every row to an ancestry table on the string commit id, and that join was about 200 ms of a 340 ms item aggregate at 10M versions over 100,000 commits. Reads are about twice as fast with ordinals (see evidence).

Row shapes change between versions, so the index carries an engine version, and a version bump means every older index is reported stale and rebuilt with `rebuild`. There is no migration, because the project is alpha and the index is derived. The engine version is 3 at the time of writing: ordinals made it 2, and the per-commit log offset that lets `StoreRepo` read a commit's ops made it 3.

### D18. Compaction and merge run in a configured memory budget

A tail is validated line by line and summarised per block. A segment is written from slices of the tail loaded into a spillable DuckDB table under a `memory_limit`, with a temporary directory in the index directory, so a large tail becomes several sorted segments. Merging is size-tiered: at most 8 of the smallest segments at a time, while their rows fit the budget. The budget is `compact_memory_mb` in `StoreConfig` (default 256, at least 64), kept in the manifest.

- **Rejected: sort every segment in one query.** Its memory grew with the segments and the model.

### D19. `verify` compares a fresh build with the stored index as of the heads the fresh build reports

`verify` checks every log record, builds a fresh index of the log in a temporary directory, and compares it with the stored index with set-based DuckDB queries under a memory limit. The heads it compares at come from the fresh build. The manifest's branch heads are only a snapshot from when the manifest was built, and they are empty after a bulk load, so verifying at them would compare nothing and pass.

## Evidence

All measurements: DuckDB 2.0.1, a 12-core Linux machine, simple numeric rows unless stated. Real rows with source data and formula objects are larger, so treat these as lower bounds.

### DuckDB cannot read a file another process writes

A holder process opened a copy of the real model file, a second process tried to open it:

| Holder | Second process, read-only | Second process, read-write |
|---|---|---|
| Writer, idle | Fails ("Conflicting lock") | Fails |
| Writer, mid-transaction | Fails | Fails |
| Reader | Works | Fails |

The lock is on the file, not the transaction. DuckDB's own concurrency page says the same: one process reads and writes, or many read, never both. Within one process, many connections can read while one writes, and the store relies on that.

### Querying JSONL directly through DuckDB

One-cell lookup, then an aggregate over one item, on the same data:

| Cells | JSONL via DuckDB | DuckDB table | Parquet |
|---|---|---|---|
| 73k (5 MB) | 10 / 12 ms | 3 / 2 ms | 2 / 3 ms |
| 1M (71 MB) | 52 / 55 ms | 3.5 / 7 ms | 3 / 6 ms |
| 10M (721 MB) | 282 / 305 ms | 2.4 / 20 ms | 6 / 43 ms |

Scanning the log is linear in its size, and a compacted file stays close to flat. A 10M-cell compacted base opened read-only plus 1,000 uncompacted log lines answered a one-cell lookup in 3 ms.

### Reading while another process appends

This applies to the plain JSONL tail, not to the log, whose checksum-prefixed lines DuckDB cannot read. A reader polled a JSONL file while another process appended continuously. One read in eight hit an incomplete final line and failed with "Malformed JSON". Skipping bad lines, or reading only to the last newline, handles it. No lock was needed. A compacted file replaced by rename stays readable by processes that already have the old one open.

### Compaction cost (10M-cell base)

| Operation | Time |
|---|---|
| 1,000 log lines to a segment | 2 ms |
| 100,000 lines to a segment | 49 ms |
| 1,000,000 lines to a segment | 214 ms |
| Rebuild the whole base from 10M cells + 100k lines | 472 ms |

Reads cost more as segments accumulate: one cell takes 1.6 ms with none, 4.4 ms with 10 and 7 ms with 50.

### Reading as of a branch head (9M cell versions, 3M cells, a branch forked at commit 1000 of 2000)

| Query | Filter by ancestry | Materialized snapshot |
|---|---|---|
| One cell, main | 1.7 ms | 3.6 ms |
| One cell, branch | 1.3 ms | 4.7 ms |
| Sum of one item (150k cells), main | 9.7 ms | 6.7 ms |
| Sum of one item, branch | 8.7 ms | 6.3 ms |

Keeping a 3M-cell snapshot current after a 150-cell commit took about 1 ms, so the snapshot is cheap to update. The cost is a second copy of the data per branch head, and the ancestry filter is not slower for the case that matters. The ancestry table here had about 2,000 commits. Much longer histories are not measured.

### The library's log writes, 100,000 changes

Hashing a change into the chain takes 4.2 µs, encoding its line 3.2 µs, and adding it to the in-memory index 5.1 µs. A 1M-change load costs about 7 s to hash and encode. A change line is 171 bytes. A commit line that lists 100,000 change ids is 3.5 MB.

### Writers taking turns, on the real 73k-cell, 15.5k-item model

Open for writing ~23 ms, first append ~185 ms (the process rebuilds its in-memory definition), later appends 12-25 ms, close ~15 ms. A cold turn costs about 215 ms against about 17 ms warm. A waiting process that polls the lock gets it within one retry interval of release. A crashed holder releases the lock automatically.

### Measured while building the units after the first draft

Same machine unless stated.

| Change | Before | After |
|---|---|---|
| Bulk load, 100,000 cells: time and peak memory (D16) | 17 s, 724 MB | 9 s, about 200 MB |
| Compaction after a 160,000-cell load: peak memory (D18) | 1.3 GB | 229 MB |
| Compaction after a 40,000-cell load: peak memory (D18) | 396 MB | 199 MB |
| Index builder, 20,000 small commits: peak memory | 677 MB | about 197 MB |
| Item total at 10M versions over 100,000 commits (D17) | 285 ms | 131 ms |
| One cell at the same size (D17) | 32 ms | 17 ms |

Peak memory of a load, of compaction and of a build no longer grows with the size of the load or the log, and tests require that. The two read times were measured on 12 cores. They are still above the 9 ms and 1.3 ms the plan measured at 2,000 commits, so a long history still costs reads.

## Consequences

**Good**

- History, branches, review and the chain come from the library, not reimplemented.
- Reads never block, and no server runs.
- Backup is a file copy, and the index is disposable.
- Compaction needs no scheduler.

**Costs and risks**

- **Occasional slow commits.** The commit that compacts waits for it, roughly 0.5 s at 10M cells and growing with the base.
- **The log must be accompanied by calculated values.** The library's log stores operations only. Readers of the uncompacted tail need calculated values, so each commit also writes them to a derived tail, and the log grows. The tail is checkable but not part of the chain.
- **A lost index costs a rebuild** proportional to the model, which is a full batch calculation.
- **Two files per commit are not one atomic write.** A crash between them leaves a commit whose calculated values are behind. Readers detect and report that state (D13), and the next writer repairs it.
- **Cold starts are costly.** Opening a store per write costs about 12× a warm write, so a writer that has a burst of changes should keep the store open.
- **Advisory locks need a local filesystem.**
- **The existing Repo class replays the whole log to open a model.** `StoreRepo` is the path that does not (D14). The studio and MCP server do not use it yet (D15).
- **The library's log append is not safe across processes.** It checks the file size and then appends with no lock between the two. The writer lock in D3 closes that gap.
- **The log format changes** (D2). Older logs are not read.
- **The index engine changes with row shapes** (D17). An index from an older engine is reported stale and rebuilt, so every upgrade that bumps it costs a rebuild per model.
- **A reader behind the log sees the previous state** (D13), flagged but not an error, so a caller that ignores the flag can read a value one commit old.

## Open questions

Resolved during planning and implementation: how a store-backed repo gives callers a working model that fills in cell values on demand (D14), the shape of the calculated-value tail and how `verify` checks it (D19), behavior with a much longer history than 2,000 commits (D17, partly: reads are still slower than at 2,000), how a definition change marks cells dirty, and the lock mechanism across processes.

Not yet measured: the default compaction thresholds in `StoreConfig` (500 commits, 32 MiB of tail, 8 segments, a 256 MiB compaction budget) are initial values and were never tuned against a real formula-heavy model.

Still open:

- **Loading into a non-empty model.** A load goes only into an empty model. There is no bulk update of an existing model.
- **A very large single commit.** Rebuilding an index still holds that commit, with what it reaches, in memory. Chunking is done for loads only.
- **A k-way streaming merge.** Merging is size-tiered and bounded, but it is not a streaming k-way merge.
- **The working model's `check()`.** It runs the checks. It does not use the stored results.
- **The manifest's build-time snapshot fields.** The branch heads in the manifest are a snapshot from when it was built, and they are empty after a bulk load. Nothing should read them as current; `verify` does not (D19).
- **Signing or anchoring the log's head.** The chain hash is unkeyed, and the head is not anchored anywhere else.
- **Windows locking.** The writer lock is `flock`, so the store needs a local POSIX filesystem and one machine.
- **Formats.** Formats may change between versions. An older index is rebuilt and an older log is not read.
- **The studio and the MCP server.** They still use `DuckStore`, and moving them is a separate plan (D15).

## Not decided

- Several writer processes with live reads. Quack is the candidate if that becomes necessary, after it has been tested.
- Pruning history.
