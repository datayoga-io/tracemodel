---
title: "feat: A log-backed store: the commit log is the record, DuckDB is the index"
type: feat
date: 2026-11-27
origin: docs/brainstorms/2026-11-27-duckdb-store-log-index-requirements.md
depth: deep
---

# feat: A log-backed store: the commit log is the record, DuckDB is the index

## Summary

Make the store a real backend for the library's `Repo`. The commit log stays the only record, with one revision: a commit names its changes by count and last id. Beside the log sit Parquet segments and a plain JSONL tail that in-memory DuckDB queries, so readers never block and no DuckDB database file exists. Writers take turns under a short file lock, calculate outside it, and move a branch with a compare-and-swap. The commit that finds enough uncompacted tail compacts it. The plan ships in fifteen separately landable units, ending with the studio and the MCP server on the store and the old integer-commit `DuckStore` removed.

---

## Problem Frame

The store built so far keeps cell values with an integer commit number. It has no hashes, parents, authors, branches or reviews, and re-importing a model deletes its history. Research for this plan found four more things in the code:

- `Repo` rebuilds a model by replaying every change up to a commit (`Repo._build`), and `Repo.open` reads the whole log into memory. Neither suits a large model.
- A commit record lists the id of every change it contains. At 100,000 changes that line is 3.5 MB, and `Commit.changes` is held whole in memory.
- `LogFile.append` checks the file size and then appends with no lock between the two, so two processes can interleave.
- Every log line begins with a CRC32 and a space, so DuckDB cannot read the log as JSON lines.

The studio opens a model through `store.repo()`, which replays everything, and reads `repo.model` 16 times. The MCP server on `feat/mcp-server` uses `repo.model` too.

---

## Requirements

Requirements R1-R23 are the origin's, unchanged (see origin: `docs/brainstorms/2026-11-27-duckdb-store-log-index-requirements.md`). The plan adds two:

- R24. The old integer-commit `DuckStore` is removed once the studio and the MCP server no longer use it.
- R25. A log in an earlier format is refused with a message that names both formats.

| Requirement | Units |
|---|---|
| R1 record is the commit log | U1, U2 |
| R2 full history model on the store | U7, U8, U9 |
| R3 tamper-evident; crash recovery | U1, U2 |
| R4 log is the backup; index rebuildable | U4, U10 |
| R5 reads flat in model size | U5, U6 |
| R6 reads never block or calculate | U4, U6 |
| R7 reads as of any commit or branch | U6, U8 |
| R8 filter, page, aggregate, check history | U6 |
| R9 calculated values with commits; behind or missing index detected | U4, U7 |
| R10 write cost follows the change; streamed commits | U1, U3, U7, U15 |
| R11 writers take turns; short lock | U2, U7 |
| R12 same-cell conflict is an error | U7, U9 |
| R13 compaction inside a threshold-crossing commit, configurable | U5, U7 |
| R14 bounded wait, "store busy" | U2, U7 |
| R15 formula change recalculates what it reaches | U7 |
| R16 format versions | U1, U4, U10 |
| R17 engine version; verify | U10 |
| R18 rebuild from the log | U4, U10 |
| R19 kill-at-any-point safety | U1, U2, U5, U7, U15 |
| R20 convert command | U10, U15 |
| R21 untrusted formulas; private temp files | U11 |
| R22 logging of commits, waits, compactions | U11 |
| R23 studio and MCP on the store | U12, U13 |
| R24 old store removed | U14 |
| R25 older logs refused clearly | U1 |

---

## Scope Boundaries

- Several writer processes at once, through the Quack server protocol or DuckLake, and pruning history, are deferred (origin).
- A JSONL export utility, and reading or migrating older logs and stores, are outside this scope (origin). The log format changes without a migration and every model starts empty.

### Deferred to Follow-Up Work

- Windows file locking. The lock uses POSIX `flock`, and the alpha status allows this.
- A full command-line tool. U10 adds `python -m tracemodel.store` with a few subcommands only.
- Tuning thresholds on a formula-heavy real model. U5 ships measured defaults.
- An ancestry representation other than a join table, unless U6's long-history benchmark shows the join is slow (see Open Questions).

---

## Context & Research

**Code that shapes the design**

- `src/tracemodel/log.py`: four record kinds (`Change`, `Commit`, `Ref`, `Review`), each named by a chain hash. A `Ref` carries `expected` and `target`, and `Repo._append` refuses a stale move (`StaleRef`), so compare-and-swap already exists at the branch level. Lines are `crc32 payload`. `LogFile.read(strict=False)` drops a torn last line.
- `src/tracemodel/repo.py`: `_write` appends `[*changes, commit, *refs]` in one call. `rebase` detects conflicts from op targets, applies the branch's net ops to a model at the head of `onto`, and writes one commit. History is a line of commits, each with one parent.
- `src/tracemodel/store/duck.py`: the calculation core to extract (`_recalculate`, `_compute`, `_classify`, `_calc_rows`, `_store_cells`), `Model.seed`, and the `NotCalculated` convention.
- `src/tracemodel/store/__init__.py`: the `Store` interface the studio uses (`models`, `definition`, `cells`, `commits`, `import_model`, `append`, `read_cells`, `read_cell`, `check_failures`, `repo`).
- Consumers: the studio calls `repo.model` 16 times, `repo.status` 6 and `repo.log` 3 (`studio/src/studio/app.py` in the `feat/studio-duckdb` worktree). The MCP server uses `repo.model`, `repo.commit`, `repo.log`, `repo.history`, `repo.diff` and `repo.show` (`src/tracemodel/mcp/` on `feat/mcp-server`).

**Measurements** (DuckDB 2.0.1, 12 cores, numeric rows; full tables in `docs/decisions/0001-log-as-record-duckdb-as-index.md`)

- Reading as of a branch head by filtering all versions through the ancestry: 1.3-1.7 ms a cell and 9-10 ms an item sum on 9M versions, against 3.6-4.7 ms and 6-7 ms for a snapshot.
- Hashing and encoding a change costs about 7 µs, so a 1M-change commit takes about 7 s.
- Compaction: 2 ms for 1,000 lines, 49 ms for 100,000, 472 ms to rebuild a 10M-cell base.
- A cold writer turn on the 73k-cell model costs about 215 ms, against 17 ms warm.

No `docs/solutions/` exists in the repo, so there are no institutional learnings to carry. No external research ran: the one external option (Quack) was ruled out in the brainstorm.

---

## Key Technical Decisions

- **KTD1. The commit record carries a count and its last change id.** The chain makes the last id commit to every earlier change, so the hash still covers them all, and a commit's changes are the `count` changes ending at that id. The format becomes `tracemodel-log/2`.
- **KTD2. A model is a directory:** the log, an `index/` directory and a `lock` file, with one directory per model under a store root. A lock per model keeps unrelated models from waiting on each other. Model names are validated where the store resolves a model's path (U6): a conservative character set, no separators, `..`, empty or over-long names, and the resolved path must be a direct, non-symlink child of the store root.
- **KTD3. Every derived row carries the commit that wrote it.** Cell, calculated, dependency-edge, definition, check-run and review rows are append-only. A read resolves "the value as of a head" as the latest row, by depth, among commits in that head's ancestry.
- **KTD4. The index is Parquet segments plus a plain JSONL tail, read through in-memory DuckDB.** A tail block ends with a marker line that records the log offset and last commit id it covers and a checksum of the block. A reader ignores a trailing block that lacks a valid marker, treats a block whose checksum fails as absent, and reports `Behind` when the log's size or last record is past the newest valid marker.
- **KTD5. The log is authoritative and the index is derived.** The writer appends to the log first, then the tail. Only the log is synced to disk on each commit, because the tail can always be rebuilt from it. A crash between them leaves the index behind. Readers report it and keep reporting it until the next writer repairs it from the log. Repair is its own step before that writer's own calculation: it calculates the missing derived rows outside the lock, takes the lock only to append the repaired block, and then re-reads the head.
- **KTD6. A commit calculates outside the lock, and one conflict rule covers every path.** Under the lock it checks the log offset and the chain heads (last change, ref and review ids), not only the branch head, because those ids chain across the whole log. If the log moved but the caller's base and everything the write touches are unchanged, the writer recomputes the change, commit and ref ids from the new records under the lock, which is cheap for an ordinary commit, and appends. If the base the caller read is no longer the branch head, that is a `StaleRef` or a conflict, as in `Repo`. Only a race between the caller's last re-read and the lock retries on its own, up to a bound, and only when no cell or definition the write touches changed since that read. A conflict is an op whose target, value or definition, changed on the other side since the base, as `Repo.rebase` decides it.
- **KTD7. Compaction seals the current tail under the lock, then builds the segment without it.** It takes a second, non-blocking compaction lock so only one process compacts. The seal itself replaces the manifest atomically so it lists the sealed tail and the new current tail, and cleanup never deletes a listed file. A crash after the seal leaves a sealed tail that the next compaction finishes. A short second lock acquisition publishes the segment in the manifest and unlists the sealed tail. Compaction never touches the log.
- **KTD8. The manifest is replaced atomically and carries the configuration.** It holds format and engine versions, the log offset the index covers, the segment list, branch heads, the last change, ref and review ids, and the thresholds. Defaults: compact after 500 commits or 32 MiB of tail, merge when more than 8 segments exist. U5 confirms these by measurement. The manifest lists every segment and every tail file, sealed or current. Commits append to the current tail, and readers key their ancestry cache on the manifest and the newest valid tail marker. Manifest entries are bare file names matching `seg-NNNNNN.parquet` or `tail-NNNNNN.ndjson`, joined to the model's `index/` directory. Anything else (separators, absolute paths, URLs) raises a clear error before any file is opened or deleted. The index reader's DuckDB connection is created with external access and extension autoloading off.
- **KTD9. The calculation core is extracted and shared.** It works against a small state-reader interface, so the log-backed store and the old store use one implementation until the old one is removed.
- **KTD10. A store-backed repo returns a working model, not a replayed one.** Its model is built from the definition at the head, with a value-provider hook added to `Model`. Every read of an entered value in `Model` (`set_value`, `clear_value`, `remove_*`, `_entry` and `_value`) goes through one accessor that consults the provider, so the `old` captured in an op is the stored value. The provider supplies a stored calculated value only for a cell whose stored dependency closure does not touch the model's pending journal. Otherwise the model calculates the cell from the provider's inputs. Editing journals ops as today, and a commit sends them through the store's commit path.
- **KTD11. The library `Repo` is the oracle in tests.** Random histories (values, formulas, definition changes, branches, rebases, reviews) are run on `Repo` and on the store, and heads, logs, conflicts and reads must agree.
- **KTD12. The old `DuckStore` stays until its two consumers have moved.** It has never shipped, so removing it is not a break.

---

## High-Level Technical Design

On-disk layout of one model:

```text
<store root>/<model>/
  log.ndjson                  the record: tracemodel-log/2, checksummed lines
  lock                        writer lock (flock), held only to check the head and append
  index/
    manifest.json             replaced atomically: versions, covered offset, segments, heads, config
    segments/seg-000012.parquet
    tail-000013.ndjson        derived rows, in blocks that end with a marker line
    compact.lock              non-blocking: one compactor at a time
```

A commit:

```mermaid
sequenceDiagram
  participant W as Writer
  participant R as Index reader (no lock)
  participant K as Lock
  participant L as Log
  participant T as Tail
  W->>R: read head, definition, stored values
  W->>W: validate ops, find dirty cells, calculate (no lock)
  W->>K: acquire (bounded wait)
  W->>L: read records past the known offset
  alt base moved, or a touched cell or definition changed
    W->>K: release
    W->>W: StaleRef or conflict; only the lock race retries
  else nothing the write touches changed
    W->>L: recompute ids if the log moved; append changes, commit (count, last id), ref (expected, target), fsync
    W->>T: append derived block + end marker (no fsync: derived)
    W->>K: release
    W->>W: tail over threshold: compact (second lock)
  end
```

Index health, as a reader sees it:

```mermaid
stateDiagram-v2
  [*] --> NotIndexed
  NotIndexed --> Current: build from the log
  Current --> Behind: crash between log and tail, or a foreign append
  Behind --> Current: next writer repairs from the log
  Current --> Stale: engine version changed
  Stale --> Current: rebuild with recalculation
```

Read resolution: for a head (a branch or a commit), build its ancestry as commit and depth pairs from the commit table, join the versioned rows on commit, and take the row with the greatest depth for each cell. Entered cells, calculated cells, edges and definitions all resolve the same way.

---

## Output Structure

```text
src/tracemodel/
  lockfile.py       the writer lock (core package; log.py imports it)
src/tracemodel/store/
  __init__.py       Store interface (extended)
  calc.py           calculation core (extracted from duck.py)
  index.py          derived rows, tail blocks, manifest, builder, index health
  compact.py        segments, merge, thresholds
  query.py          reads: as-of, filter, page, aggregate, check history
  commit.py         commit protocol, conflicts, bulk load
  log_store.py      LogStore: the Store over a directory of models
  repo.py           StoreRepo: the Repo API over the store
  admin.py          verify, rebuild, convert
  __main__.py       python -m tracemodel.store
  duck.py           removed in U14
```

---

## Implementation Units

### Phase A: the log

### U1. Log format 2: a commit names its changes by count and last id

**Goal:** A commit record has constant size, a crash mid-commit is recoverable, and older logs are refused clearly.

**Requirements:** R1, R3, R10, R16, R19, R25.

**Dependencies:** none.

**Files:**
- Modify: `src/tracemodel/log.py`, `src/tracemodel/repo.py`, `docs/guide/versions.md`, `CHANGELOG.md`
- Test: `tests/test_log_format.py` (new); existing `tests/test_repo.py`, `tests/test_branches.py` and `tests/test_review.py` must pass

**Approach:**
- `Commit` replaces its change-id tuple with `count` and `last`. `Log` keeps the order of changes so `changes_in(commit)` returns the `count` changes ending at `last`, and `commit_of(change)` still answers.
- `Log.add` checks that `last` exists, that `count` changes end there, and that none belongs to another commit.
- The file header becomes `tracemodel-log/2`, and `LogFile.read` rejects `/1` with a message naming both.
- A trailing run of change records with no commit after it is crash residue when no writer is active. `read(strict=True)` raises `TornLog` for it, and `strict=False` truncates the file back to the last commit, ref or review record. Truncation is the writer's recovery step; once U2 lands it runs only under the writer lock. A read that does not truncate ignores a trailing incomplete group and leaves the file untouched.
- `Repo._write` passes the count and the last id.

**Execution note:** Write the recovery tests first; they define the rule.

**Patterns to follow:** `TornLog` and the truncate path in `LogFile.read`; `chain_id` and `make_commit`.

**Test scenarios:**
- Happy path: a commit of 3 changes round-trips through the file; `changes_in` returns them in order; `commit_of` maps each change to the commit.
- Happy path: a commit of 200,000 changes writes a commit line under 1 KB.
- Integrity: altering the op of a middle change makes `Log.add` raise (the chain no longer matches); altering the commit's `count` makes it raise.
- Error: a commit whose `last` names a change already claimed by another commit is refused.
- Error: opening a `tracemodel-log/1` file raises a `LogError` naming `tracemodel-log/1` and `tracemodel-log/2`.
- Recovery: a log ending in 1,000 change records and no commit raises `TornLog` when strict; with `strict=False` the file is truncated to the previous commit and the next write starts on a clean line.
- Edge: a log whose last line is cut short inside a commit's changes is recovered the same way.
- Edge: a non-truncating read of a log that ends mid-commit ignores the trailing group and leaves the file byte-for-byte unchanged.
- Regression: history, rebase, conflicts and review tests pass unchanged.

**Verification:** the existing repo, branch and review suites pass; a 200,000-change commit has a constant-size commit line; both recovery cases leave a log that opens.

### U2. Cross-process-safe append and incremental reads

**Goal:** Two processes can append to a log without interleaving, and a process can read only what was added since it last looked.

**Requirements:** R1, R3, R11, R14, R19.

**Dependencies:** U1.

**Files:**
- Modify: `src/tracemodel/log.py`, `src/tracemodel/repo.py`
- Create: `src/tracemodel/lockfile.py` (in the core package, because `log.py` imports it)
- Test: `tests/test_log_concurrency.py` (new)

**Approach:**
- A lock file object wraps `fcntl.flock` on the model's `lock` file, with a bounded wait that polls at a short interval and raises `StoreBusy`. Each acquisition opens its own descriptor, so threads in one process exclude each other too.
- `LogFile.append` takes the lock, compares the file size with the offset it last read, and if they differ raises the existing "written by someone else" error with the new records available through `read_from(offset)`. Otherwise it appends and syncs under the lock.
- `read_from(offset)` returns the complete records after an offset and ignores a cut-short last line.
- `append` also accepts a lock the caller already holds, verifies it is held and skips acquiring, so a store commit, a repair and a compaction publish never wait on themselves. Standalone `Repo` callers keep the self-acquiring path.
- Truncating recovery runs only while holding the lock, as the first step of a writer's turn. `read_from` and every reader use the non-truncating read.

**Patterns to follow:** the size check already in `LogFile.append`; `TornLog`.

**Test scenarios:**
- Integration: two OS processes each append 200 commits to one log concurrently; the file has 400 commits, the chains verify, and no append raised.
- Integration: a process killed while holding the lock releases it, and the next process acquires it.
- Error: a waiter gives up after the timeout with `StoreBusy`, and the log is unchanged.
- Edge: `read_from` after another process appended returns exactly the new records; with a half-written last line it returns the complete ones only.
- Edge: a thread and a process contend for the lock; both eventually append.
- Edge: `append` called under a lock the caller holds does not block or raise `StoreBusy`.
- Integration: a reader opens while another process is mid-append of a 100,000-change commit; the commit survives and the reader sees the previous state.
- Regression: a single-process `Repo` behaves as before.

**Verification:** the two-process test is stable over repeated runs; `StoreBusy` carries the wait time.

### Phase B: the calculation core and the index

### U3. Extract the calculation core

**Goal:** The dirty-cell recalculation lives in one backend-neutral module that works over a small state-reader interface.

**Requirements:** R10.

**Dependencies:** none.

**Files:**
- Create: `src/tracemodel/store/calc.py`
- Modify: `src/tracemodel/store/duck.py`
- Test: `tests/test_store_calc.py` (new); existing `tests/test_store*.py` must pass unchanged

**Approach:**
- Move `_recalculate`, `_compute`, `_classify`, `_calc_rows` and `_store_cells` out of `duck.py`. They ask a state reader for the entered values, the calculated values, the dependents and the definition of the cells they touch, and return rows to store.
- `duck.py` supplies a reader over its tables. Behavior does not change.
- Every formula compile or evaluation, whether the text comes from the log, a definition row in the index or a `convert` input, goes through the library's guarded compiler and its step limits. A guard failure is stored as that item's error.

**Execution note:** Characterization-first. The randomized equivalence suite in `tests/test_store_equivalence.py` is the guard.

**Patterns to follow:** the equivalence tests from the Excel-style writes plan.

**Test scenarios:**
- Equivalence: the existing 12 seeds across 6 steps and the tiny-chunk seeds pass unchanged.
- Happy path: with an in-memory fake state reader, a change to one input recalculates exactly its dependents, in order.
- Edge: a cell that becomes missing is tombstoned; a formula that errors stores its error.
- Error: a cycle across cell formulas is refused with `DefinitionError`.

**Verification:** the store suites pass with no edits to their assertions.

### U4. The derived index: rows, tail, manifest, builder

**Goal:** A model's index can be built from its log, written incrementally as a tail, and checked for health.

**Requirements:** R4, R6, R9, R16, R18.

**Dependencies:** U1, U3.

**Files:**
- Create: `src/tracemodel/store/index.py`
- Test: `tests/test_store_index.py` (new)

**Approach:**
- Derived rows: `commit` (id, ordinal, parent, depth, author, time, message, approval info), `ref_move`, `review`, `definition` (kind, name, definition, commit, removed), `cell` (item, key, value, source, commit, cleared), `calc` (item, key, state, value, error, commit), `edge` and `check_run`. The key is the JSON list of labels in the item's dimension order.
- The builder streams the log once, applies every op kind (`dimension.*`, `coords.*`, `item.*`, `check.*`, `value.set`, `value.clear`), and writes tail blocks, calculating through the U3 core.
- The tail writer appends a block and then its marker line, which carries the log offset, the last commit id and a block checksum. The manifest is written to a temporary file and replaced.
- Health: `NotIndexed` (no manifest), `Behind` (the log's size or last record is past the newest valid marker), `Stale` (engine version differs) and `Current`.
- A reader helper opens an in-memory DuckDB connection, with external access and extension autoloading off, over the segments and tails the manifest lists. It validates every manifest entry first (KTD8).

**Patterns to follow:** the stored dependency graph and `NotCalculated` convention in `duck.py`.

**Test scenarios:**
- Oracle: build an index from a log of random values and formulas; every cell's value and calculated value as of the head equals `Repo.at(head)`.
- Happy path: every op kind produces the expected derived rows, including a cleared value and a removed item.
- Edge: a tail block with no marker is ignored; a cut-short last line is ignored.
- Edge: a manifest replaced during a read leaves the reader on the old or the new one, never half.
- Edge: a tail block whose checksum fails, or whose marker survives over missing data after an unsynced power loss, is treated as absent and reported as `Behind`.
- Error: a manifest naming `../log.ndjson`, an absolute path or an `http` URL is refused before any file is opened or deleted.
- Error: a formula that tries to import or open a file, arriving through the log, an index definition row or a convert input, is refused by the guard and stored as that item's error.
- Error: a manifest with an unknown format version raises a clear error.
- Health: no manifest reports `NotIndexed`; a log with a commit past the tail reports `Behind`; a changed engine version reports `Stale`.
- Covers AE4. With the index deleted, opening reports `NotIndexed`, a rebuild restores it, and the values equal a fresh calculation.

**Verification:** a log built through `Repo` and indexed answers every cell identically to the oracle.

### U5. Compaction

**Goal:** The commit that finds enough uncompacted tail turns it into a segment, and segments merge when they pile up.

**Requirements:** R5, R13, R19.

**Dependencies:** U2, U4.

**Files:**
- Create: `src/tracemodel/store/compact.py`
- Modify: `src/tracemodel/store/index.py`
- Test: `tests/test_store_compact.py` (new)

**Approach:**
- `StoreConfig` holds `compact_after_commits`, `compact_after_bytes` and `merge_after_segments`, is persisted in the manifest and read by every process, and has the KTD8 defaults.
- Compaction seals the current tail under the writer lock and starts a new one. The seal replaces the manifest atomically so it lists the sealed tail and the new current tail. It then releases the lock and writes a sorted Parquet segment from the sealed tail. A short second acquisition adds the segment to the manifest and unlists the sealed tail. A separate non-blocking lock lets one process compact at a time, and the others skip.
- A merge rewrites all segments as one when the count passes the threshold. Replaced files are deleted after a grace period, and a reader that finds a file gone re-reads the manifest.
- Compaction leftovers (`*.tmp`, and files the manifest no longer lists) are removed by the next compaction. A file the manifest still lists is never removed.

**Patterns to follow:** the measured costs in the ADR; atomic replace for the manifest.

**Test scenarios:**
- Happy path: below the threshold nothing compacts; crossing it produces one segment and an empty new tail.
- Happy path: compacting a tail directly through the index builder leaves every read returning the same values.
- Integration: a reader polling during a merge never errors and never sees a different value.
- Edge: two processes cross the threshold together; one compacts and the other skips.
- Edge: thresholds set by one process are used by another.
- Crash: a process killed between the seal and the segment write, between the segment write and the manifest publish, and after the publish but before deletion each leave every row readable, and the next compaction completes or cleans up.
- Regression: reads after 50 segments give the same answers as after a merge.

**Verification:** kill tests pass at every injected step; the benchmark in U6 shows reads stay flat after compaction.

### Phase C: reads and writes

### U6. Reads

**Goal:** Reads as of any commit or branch, with filter, page, aggregate and check history, that never block, write or calculate.

**Requirements:** R5, R6, R7, R8.

**Dependencies:** U4, U5.

**Files:**
- Create: `src/tracemodel/store/query.py`, `src/tracemodel/store/log_store.py`, `scripts/bench_log_store.py`
- Modify: `src/tracemodel/store/__init__.py`
- Test: `tests/test_store_query.py`, `tests/test_store_oracle.py` (new)

**Approach:**
- `LogStore` implements the `Store` surface for reads: `models`, `definition`, `cells`, `commits`, `read_cells`, `read_cell`, `check_failures`.
- `read_cells(name, items, where, as_of, limit, offset)` filters by dimension label lists, so the caller never writes SQL.
- `aggregate(name, item, by, where, how, as_of)` supports sum, count, min, max and average. Nil and missing cells are skipped, and the result reports the number of errored cells separately.
- `as_of` takes a branch, a commit id or a unique prefix. The ancestry table is built per head and cached until the manifest changes.
- `scripts/bench_log_store.py` measures one cell, a page and an aggregate over 10M versions, and a 100,000-commit ancestry.
- Every value that comes from a caller, the log or the index (labels, item, dimension and branch names, commit prefixes, `where` filters) reaches DuckDB as a bound parameter, never interpolated into SQL text. Only identifiers fixed in code are interpolated, and a commit-prefix match escapes `LIKE` metacharacters.
- `LogStore` resolves every model path through one validator, per KTD2, which every later unit uses.

**Patterns to follow:** `read_cells` and `read_cell` in `duck.py`; `Repo._commit_of` for resolving a name or prefix.

**Test scenarios:**
- Oracle: after random histories with branches, every cell on every branch head and on past commits equals `Repo.at(...)`.
- Happy path: filter by one dimension label, page with limit and offset, and an aggregate by a dimension each match a plain computation over the oracle.
- Edge: with the writer lock held by a test helper that has appended a partial tail block, a reader in another process returns the previous commit's values without error or delay.
- Edge: a half-written tail line, and an unfinished tail block, are ignored.
- Edge: labels, item names and branch names containing quotes, semicolons and `%` return correct results.
- Error: model names `../x` and `a/b`, an empty name and a symlinked model directory are refused.
- Edge: aggregates skip nil, skip missing, and report errors; an empty filter returns an empty result.
- Error: an unknown item, an unknown branch, and an ambiguous commit prefix each give a clear error.
**Verification:** reads agree with the oracle; the benchmark reports one cell at a few milliseconds and an item aggregate in tens of milliseconds at 10M versions on the development machine, and the long-history run decides whether the ancestry join needs another representation.

### U7. Writes

**Goal:** A commit calculates outside the lock, moves a branch with a compare-and-swap, and handles conflicts, definition changes and repair of an index that is behind.

**Requirements:** R2, R9, R10, R11, R12, R14, R15, R19.

**Dependencies:** U2, U3, U5, U6.

**Files:**
- Create: `src/tracemodel/store/commit.py`
- Modify: `src/tracemodel/store/log_store.py`
- Test: `tests/test_store_commit.py`, `tests/test_store_conflict.py` (new)

**Approach:**
- `LogStore.commit` (also reachable as `append`) follows the sequence in the design: a private definition model per call, validation through its verbs, dirty-cell calculation via U3 against the index at the head, then the lock, the log append (under the caller's held lock, per U2) and the tail block.
- The conflict rule is KTD6's. A stale base raises `StaleRef` or a conflict naming the cells. A race between the final re-read and the lock recomputes ids, or recalculates and retries, up to a bound (default 5).
- Definition-change ops write definition rows and mark what they reach dirty: a changed formula marks the whole item, new or removed coordinates add or tombstone cells.
- Repair of a `Behind` index runs before the writer's own calculation. It calculates the missing rows outside the lock, takes the lock only to append the repaired block, and then re-reads the head.

**Execution note:** Write the conflict and crash tests first.

**Patterns to follow:** `Repo._write` for record order; the `append` flow in `duck.py`; the chunking in `_load_calculated`.

**Test scenarios:**
- Oracle: random sequences of commits (values, formulas, definition changes) leave the index equal to a fresh build from the log.
- Covers AE2. Two writers change one cell from the same parent; the first commits, the second gets a conflict naming the cell and the parent, and the log holds one change.
- Integration: two writers change different cells, one of which feeds a formula the other also feeds; both commit and the formula value is correct after the retry.
- Error: the lock wait exceeds its bound and raises `StoreBusy` with nothing written; retries exceeded raise a clear error.
- Covers AE5. A process killed after the log append and before the tail block leaves readers reporting `Behind` with the commit's inputs visible, and the next writer completes the tail.
- Edge: a formula text change recalculates exactly that item's cells and its dependents; adding a coordinate adds missing cells.
- Edge: a validation error in one op writes nothing.
- Concurrency: two threads calculating overlap in time, which shows no Python lock covers the calculation.
- Concurrency: another branch commits between a writer's calculation and its lock; the writer's ids are recomputed under the lock and the append succeeds.
- Covers AE3. The commit that crosses the compaction threshold returns after compacting, the tail is empty, and every read returns the same values as before.
- Covers AE1. While a writer holds the lock and is appending, a reader in another process returns the previous commit's values without error or delay.
- Integration: threads reading while a thread writes see only whole commits.
- Edge: repairing a `Behind` index calculates outside the lock, so a second writer is not told `StoreBusy` while the repair calculates.

**Verification:** the oracle and conflict tests pass; the crash test passes at each injected step.

### U15. Bulk load

**Goal:** A load of any size is one commit, written as a stream with bounded memory.

**Requirements:** R10, R19, R20.

**Dependencies:** U7.

**Files:**
- Modify: `src/tracemodel/store/commit.py`, `src/tracemodel/store/log_store.py`
- Test: `tests/test_store_load.py` (new)

**Approach:**
- `load` stages the change records in a temporary file in the model's directory, chaining their ids from the chain heads seen at the start. Under the lock it appends the staged file only if the log offset is unchanged, and otherwise restages. Loads run on an empty model, so a restage is rare.
- The calculated rows are produced once, in item order in chunks, and written straight into a segment. A load is one commit, and memory is bounded by the chunk size, not the commit size.
- `import_model` calls `load`.

**Patterns to follow:** `Repo._write` for record order; the chunking in `_load_calculated` in `duck.py`.

**Test scenarios:**
- Happy path: a 1M-cell load is one commit, its commit line is small, and peak memory stays under a bound well below the size of the data (a marked slow test).
- Edge: another process appends between staging and the lock; the load restages and the log holds both commits with valid chains.
- Crash: a process killed while staging leaves the log untouched, and the next open removes the staging file.
- Crash: a process killed mid-append of a huge commit leaves trailing changes with no commit, which U1's recovery drops under the lock.

**Verification:** the load tests pass, and a 1M-cell load completes within the memory bound.

### Phase D: the Repo API

### U8. Store-backed repo, read side

**Goal:** `StoreRepo` answers the read half of the `Repo` API from the store without replaying the log.

**Requirements:** R2, R7.

**Dependencies:** U6.

**Files:**
- Create: `src/tracemodel/store/repo.py`
- Test: `tests/test_store_repo_read.py` (new)

**Approach:**
- First, list the `Model` and `Repo` methods the studio and the MCP server call, and put them in the Open Questions answer for U9.
- Provide `head`, `head_of`, `branch`, `branches`, `log`, `show`, `history`, `branch_point` and `conflicts` from the commit, ref and cell rows, and `diff` from the rows between two commits, returning the library's existing diff objects. `at(commit)` returns a read-only view that answers `get` and the item and dimension lookups from the store.
- `LogStore.repo(name, author)` returns a `StoreRepo`. Opening reads the manifest only; nothing is replayed.

**Patterns to follow:** `Repo.log`, `Repo.show`, `Repo.history`, `Repo.diff`, `diff.py`.

**Test scenarios:**
- Oracle: after random branching histories, `log`, `show`, `history`, `branches`, `branch_point` and `conflicts` equal `Repo`'s.
- Oracle: `diff(a, b)` equals `Repo.diff(a, b)`, with and without `calculated=True`.
- Edge: an empty branch, a dropped branch and a prefix that matches two commits behave as `Repo` does.
- Performance: opening a 1M-cell model and asking for `log` loads nothing proportional to the model.

**Verification:** the differential tests pass.

### U9. Store-backed repo, write side and the working model

**Goal:** Editing, branching, rebasing and reviewing work through `StoreRepo`, with a working model that does not load the whole model.

**Requirements:** R2, R12, R23.

**Dependencies:** U7, U8.

**Files:**
- Modify: `src/tracemodel/store/repo.py`, `src/tracemodel/model.py`
- Test: `tests/test_store_repo_write.py`, `tests/test_model_provider.py` (new)

**Approach:**
- Add a value-provider hook to `Model`. Every read of an entered value goes through one accessor that consults the provider. The provider returns a stored calculated value only for a cell whose stored dependency closure does not touch the pending journal, and the model calculates every other cell from the provider's inputs. Models without a provider behave exactly as today.
- `StoreRepo.model` is the working model: the definition at the head, the provider, and a journal of pending ops. `status`, `discard` and `commit` work as in `Repo`, and `commit` goes through U7.
- `new_branch`, `checkout`, `drop_branch` and `rebase` write refs and commits through the same path. Rebase finds conflicts from op targets and applies the branch's net ops against the head of `onto`. `review`, `accept`, `reject`, `comment`, `approve` and `approved_by` write `Review` records and reuse `review.py`.

**Execution note:** Start with a spike that confirms the provider hook covers every `Model` call on the list from U8, including `set_value`'s previous value, `remove_item`, `remove_coords`, `set_formula` and `ops.state`.

**Patterns to follow:** `Repo.rebase`, `Repo.approve`, `Repo.commit`; `Model.seed`.

**Test scenarios:**
- Oracle: random sequences of edits, branches, rebases and reviews leave `StoreRepo` and `Repo` with the same heads, logs, conflicts and review state.
- Happy path: `model.get` of an untouched cell returns the stored value without loading other cells.
- Happy path: `set_value` then `get` returns the pending value, `discard` returns the stored one, and `commit` makes it the head.
- Happy path: after a pending `set_value`, a dependent cell never calculated in this model reads the recalculated value, not its stored one.
- Happy path: the `old` that `set_value` captures on an untouched cell is the stored value.
- Error: committing from a stale head raises `StaleRef`; a rebase with conflicting ops raises `Conflicted` and writes nothing.
- Edge: a model with no provider is unchanged (the full existing suite passes).

**Verification:** the differential tests pass; the existing model suite passes.

### Phase E: lifecycle and safety

### U10. Verify, rebuild, convert and versions

**Goal:** Commands to check an index against its log, rebuild it, and load existing data, with versions to detect incompatibility.

**Requirements:** R4, R16, R17, R18, R20.

**Dependencies:** U4, U7, U15.

**Files:**
- Create: `src/tracemodel/store/admin.py`, `src/tracemodel/store/__main__.py`
- Modify: `src/tracemodel/store/index.py`
- Test: `tests/test_store_admin.py` (new)

**Approach:**
- `verify` checks the log chain, the index coverage, and recalculates from the log in a fresh batch to compare with the stored calculated values. It reports divergences.
- `rebuild` builds into a temporary directory and swaps it in, so a failure leaves the old index. A `--calc` option recalculates after an engine version change.
- `convert` reads a definition file and a values file (the formats `Model.save` and `to_jsonl` write) or an existing model, and writes one load commit.
- `python -m tracemodel.store` exposes `verify`, `rebuild`, `compact` and `convert`.
- The manifest records the engine version, and a mismatch reports `Stale`.

**Test scenarios:**
- Happy path: `verify` on a healthy store reports nothing.
- Error: a flipped stored calculated value is reported with its cell and both values.
- Happy path: `rebuild` after deleting the index restores identical reads.
- Crash: a process killed during `rebuild` leaves the old index readable.
- Happy path: `convert` of a model and its values reproduces the same cell values and one commit.
- Edge: a changed engine version reports `Stale`, and `rebuild --calc` clears it.
- Error: an unknown index or manifest version gives a clear message.

**Verification:** a store survives verify, rebuild and convert round trips against the oracle.

### U11. Observability and security

**Goal:** The store logs what it does and handles hostile input safely.

**Requirements:** R21, R22.

**Dependencies:** U7.

**Files:**
- Modify: `src/tracemodel/store/commit.py`, `src/tracemodel/store/compact.py`, `src/tracemodel/store/index.py`, `src/tracemodel/store/log_store.py`
- Test: `tests/test_store_security.py` (new)

**Approach:**
- Log through `logging.getLogger("tracemodel.store")`: each commit (duration, rows, retries), each lock wait, each compaction (duration, rows, segments), and each health problem found.
- Formulas read from a log, an index row or a convert input go through the guarded compiler (U3), and a guard failure makes that item an error without stopping the store. This unit adds the hostile-formula tests for `rebuild` and `verify`.
- Staging and temporary files are created inside the model's directory with owner-only permissions and are removed on failure.
- Model-name validation lives in U6. This unit adds the hostile-name tests for the other entry points: `convert`, the studio and the MCP server.

**Patterns to follow:** `tests/test_formula_security.py`.

**Test scenarios:**
- Error: a log carrying a formula that tries to import or open a file is refused by the guard and the store stays readable.
- Error: model names `../x`, `a/b` and an empty name are refused.
- Edge: after a failed load no staging file remains; created files have mode 0600.
- Happy path: a commit, a lock wait and a compaction each emit one log record with a duration.

**Verification:** the hostile-input tests pass and no test leaves temporary files behind.

### Phase F: integration and cleanup

### U12. The studio on the store

**Goal:** The studio opens, reads and edits store-backed models without replaying them.

**Requirements:** R23.

**Dependencies:** U6, U9.

**Files:**
- Modify: `studio/src/studio/app.py`
- Delete: `studio/src/studio/duckstore.py`
- Test: the studio's own tests under `studio/` (extend)

**Approach:**
- Open models through `LogStore`. The grid reads through `read_cells` with filters and paging, the cell detail through `read_cell`, and checks through `check_failures`. Editing goes through `StoreRepo`, and `store.repo()` is no longer used for store-backed models.
- This work happens in the `feat/studio-duckdb` worktree.

**Test scenarios:**
- Integration: opening a large model returns the first page without loading the model.
- Integration: filtering and drilling by dimension return only the matching cells.
- Integration: an edit becomes a commit and shows in the next read.
- Regression: file-based repos created in log format 2 still open as before. Fixtures from the old format are re-created.

**Verification:** the studio runs against a large store, and opening a model is fast and flat in size (checked by running the app).

### U13. The MCP server write path on the store

**Goal:** Agents write through the MCP server into the store with the review rules intact.

**Requirements:** R23.

**Dependencies:** U9.

**Files:**
- Modify: `src/tracemodel/mcp/session.py`, `src/tracemodel/mcp/tools.py`
- Test: `tests/test_mcp_*.py` (extend)

**Approach:**
- A session opens a `StoreRepo` instead of `Repo.open`. Agent authors use `self_approve=False`, and their commits land on branches for a person to review.
- This work is on `feat/mcp-server`, which is unpushed and must be rebased onto the store work.

**Test scenarios:**
- Integration: an agent edit through a tool becomes a commit on its branch and the main branch is unchanged until approved.
- Error: a conflicting edit returns the conflict to the agent.
- Regression: existing MCP tool tests pass.

**Verification:** the MCP tool tests pass against a store.

### U14. Remove the old store; update docs

**Goal:** One store remains, and the docs describe it.

**Requirements:** R24.

**Dependencies:** U12, U13.

**Files:**
- Delete: `src/tracemodel/store/duck.py`, `scripts/bench_store_scale.py`
- Modify: `tests/test_store.py`, `tests/test_store_append.py`, `tests/test_store_equivalence.py` (re-pointed to `LogStore`), `docs/guide/saving.md`, `docs/guide/versions.md`, `CHANGELOG.md`, `pyproject.toml`, `docs/decisions/0001-log-as-record-duckdb-as-index.md`

**Approach:**
- Move the useful assertions from the old store tests onto the new store, then delete the old store and its benchmark.
- Document the layout, the commit protocol, the config thresholds, the commands, and the alpha format note. Update the `duckdb` extra's description.

**Test expectation:** none for the documentation; the deletions are covered by the full suite.

**Verification:** no import of `DuckStore` remains; ruff and the full suite pass.

---

## Phased Delivery

Each unit is one pull request, in dependency order. Phase A (U1, U2) fixes the library's log on its own and is worth shipping first. Phase B (U3-U5) is internal until U6 exposes it. U7 is the first unit that writes a store end to end, and U15 adds the bulk load. U12 and U13 live in the studio and MCP worktrees, and U13's branch needs rebasing onto this work.

---

## System-Wide Impact

- **Log format:** `tracemodel-log/2` stops older logs opening. The README now says storage formats are alpha, and the guide and changelog say so for this change.
- **`Repo` users:** unchanged API; the commit record shape is internal. The studio's and MCP server's file-based repos need re-creation.
- **Memory posture:** the store path never holds a model, a commit's change ids, or a log in memory. The in-memory `Log` remains for file-based repos.
- **Agent parity:** the MCP server and the studio get the same history, review and conflict behavior through `StoreRepo`.

---

## Risks & Dependencies

- **The working model is the largest unknown.** The studio calls `repo.model` 16 times and a missing method would block U12. Mitigation: the U8 inventory and the U9 spike come before any studio work.
- **Large loads hold the lock longer.** A 10M-change load stages its records outside the lock but appends them under it, which takes seconds. Loads run on an empty model, so contention is unlikely; document it.
- **The ancestry join is measured only to about 2,000 commits.** U6's benchmark covers 100,000, and the representation can change to commit ranges without touching callers.
- **Two files per commit are not atomic.** Mitigation: the log is written first, readers report `Behind`, and the next writer repairs. The kill tests prove it.
- **Segment growth.** Reads cost 1.6 ms with no segments and 7 ms with 50. The merge threshold keeps the count low, and a merge costs about 0.5 s at 10M cells.
- **Durability costs one fsync per commit.** The log is synced and the derived tail is not. A crash can lose a tail block, never a commit.
- **POSIX-only locking and local-filesystem assumption.** Documented, deferred.
- **Depends on** DuckDB 2.0.1 or later for reading and writing Parquet, with no extra package. `fcntl` for locking.

---

## Open Questions

### Deferred to Implementation

- The exact shape of derived rows and tail blocks, decided in U4 and verified by the oracle tests.
- How much of `Model` the provider hook must cover, from the U8 inventory.
- Whether the ancestry join needs a commit-range representation, from U6's long-history benchmark.
- Final default thresholds, confirmed in U5 against the real 73k-cell model and a larger synthetic one.
- Whether `conflict` raises the library's `Conflicted` or a new error carrying the cells, decided in U7.

---

## Documentation / Operational Notes

- `docs/guide/saving.md` and `docs/guide/versions.md` describe the layout, commands, thresholds and the format change (U14, with U1 touching versions.md for the log format).
- `CHANGELOG.md` records the format break in U1 and the new store in U14.
- `docs/decisions/0001-log-as-record-duckdb-as-index.md` is the decision record; U14 updates its status and any measured defaults.
- The alpha note in `README.md` is a docs-only change that ships on its own.

---

## Sources & Research

- Origin: `docs/brainstorms/2026-11-27-duckdb-store-log-index-requirements.md`.
- Decision record and measurements: `docs/decisions/0001-log-as-record-duckdb-as-index.md`.
- Write path being reused: `docs/plans/2026-11-27-001-feat-excel-style-writes-plan.md`.
- Code: `src/tracemodel/log.py`, `src/tracemodel/repo.py`, `src/tracemodel/ops.py`, `src/tracemodel/review.py`, `src/tracemodel/store/duck.py`, `src/tracemodel/store/__init__.py`.
- DuckDB concurrency rules: https://duckdb.org/docs/2.0/connect/concurrency.html.

---

## Deferred / Open Questions

### From 2026-11-27 review

- **Read-only at() view cannot serve state(), diff, conflicts, rebase or review** — U8, U9 (P1, feasibility, confidence 75)

  `Repo.conflicts`, `rebase`, `review`, `approve` and `diff` pass `Model` objects to `ops.state` and `diff()`, which read `model.dimensions`, `model.items`, `model.checks` and `model._entries` directly, and `_because` calls `model.precedents(deep=True)`. U8's `at()` view only answers `get` and the item and dimension lookups, so implementers meet an architecture decision the plan has not made: either a state-reader protocol that both `Model` and the store view implement, or store-side equivalents of `state(model, op)` and the calculated diff.

- **Studio and MCP units live on branches this plan does not own** — U12, U13, Phased Delivery (P1, scope-guardian, confidence 75)

  U12 edits `studio/` in the `feat/studio-duckdb` worktree and U13 edits `src/tracemodel/mcp/` on the unpushed `feat/mcp-server`. Neither branch is on main, so these units cannot land as pull requests against this plan's base, and U14's removal of the old store waits on both. Decide whether they stay as units here, gated on those branches, or become separate follow-up plans.

- **AE5 contradicts the single-block tail design** — U7, KTD5 (P2, feasibility, confidence 75)

  The tail holds one derived block per commit, inputs and calculated rows together, and readers ignore a block without its marker. A crash between the log append and the tail leaves neither the inputs nor the calculated values in the index, so readers cannot show the commit's inputs as the AE5 test and the origin require. Either write the input rows as their own block first, or weaken the acceptance example to "the commit is reported as behind".

- **Threat model for the tamper-evident chain** — KTD5, U10 (P2, security-lens, confidence 75)

  The chain hash is unkeyed, so it detects accidental damage and uncoordinated edits but not someone with write access to the directory, and the manifest, segments and tail carry no integrity check beyond U4's block checksums. Decide whether to state that as the threat model, whether to record the head hash and a manifest digest outside the directory or sign them, and whether `verify` runs automatically on open or after a repair.
