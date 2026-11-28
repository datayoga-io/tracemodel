# Changelog

## Unreleased

- **A SQLite store:** `tracemodel.store.sqlite.SqliteStore` keeps named models in one SQLite file in WAL mode: readers in
  any process never wait for the writer, and a write appends while they read, with no buffer file. It is `DuckStore`'s
  model (a write recalculates only the cells it reaches, from a stored dependency graph) with each cell's coordinates kept
  as JSONB, every dimension indexed, and the current value of each cell apart from its history, so `read_cells` takes
  `where`, `after` and `limit` and a page of an item is a seek. `keep_log` (on by default) appends every write to a JSONL
  log beside the file first: the file can be dropped and made again from it (`SqliteStore.rebuild`) and a crash between the
  two is repaired when the store opens; without it the file is the record. No package beyond Python is needed (SQLite 3.45
  for JSONB). `scripts/bench_formats` is the benchmark that chose it (`FINDINGS.md`).

- **The store logs what it does, and its files are private:** commits, ref and review writes, writer-lock waits
  (and `StoreBusy`), compactions and merges, bulk loads, repairs of a lagging index, health problems, rebuilds and
  verifies are reported on the logger `tracemodel.store` with structured `extra` data (`store_event`, `model`, counts
  and durations; see `tracemodel/store/events.py`). A cell value, source or formula is never logged. The model
  directory is created `0700` and every file the store makes `0600`; lock, temp, staging and index paths that are
  symbolic links are refused instead of followed; a killed build, verify or compaction leaves nothing that the next
  open does not sweep; DuckDB's configuration is locked after it is set up. The package docstring says what the store
  trusts and what it does not provide (the log's chain hash is unkeyed, so it detects accidental damage, not an
  attacker who can write the directory).

- **Check, rebuild and load a store from the command line:** `python -m tracemodel.store` has `health`, `verify`,
  `rebuild`, `compact`, `convert` and `config`. `verify` checks the log's chain record by record, then builds a fresh
  index of the same log and compares it with the stored one as of every branch head, reporting each cell that differs
  with both values and an exit code of 1 (it uses DuckDB with a memory limit, so its memory does not grow with the
  model). `rebuild` makes the index again from the log and swaps it in, so a failure leaves the old one; it is the cure
  for an index made by an older engine, which reads and commits refuse with the exact command to run. `convert` loads
  `Model.save` and `to_jsonl` files as one commit, streaming the values. The log is the record, so copying it is the
  backup.

- **A store-backed repo reads history without replaying it:** `LogStore.repo(name, author)` returns a `StoreRepo` that
  answers `log`, `show`, `history`, `branches`, `branch_point`, `conflicts`, `diff` and `at` from the index, equal to
  what `Repo` gives, and opens by reading only the manifest. `ops.state` and `diff` now read their models through
  `tracemodel.state.StateReader`, a small read interface that `Model` and the store's view both implement, so there is
  one implementation of the logic. `Model` gains `entered_data`, `entered_keys`, `calculated_labels`,
  `calculated_value` and `changed_cells` for it; `calculated_value` and `changed_cells` for it; nothing about how a model behaves changes.

  A store-backed repo can also be written through: `StoreRepo.model` is a working model that reads the cells it is
  asked for from the store (through a new `Model.provider` hook, which is `None` and changes nothing for an ordinary
  model), and `commit`, `new_branch`, `checkout`, `drop_branch`, `rebase`, `review`, `accept`, `reject`, `comment`
  and `approve` write the same records `Repo` writes: on random sequences of edits, branches, rebases and reviews the
  log is byte-identical to a `Repo`'s. `check()` on the working model runs the checks instead of using their stored
  results.

- **The store's recalculation moved to its own module:** the dirty-cell calculation that `DuckStore.append` and
  `import_model` use now lives in `tracemodel.store.calc`, over a small state-reader interface, so another storage
  backend can share it. One behavior changed: a cell formula that the guarded compiler refuses is stored as that
  cell's error, and the cells that read it as errors, instead of aborting the whole write.

- **Two processes can write one log:** appending to a repo's log now takes a lock, a file named `lock` in the repo's
  directory, so writers in different processes (or threads) no longer interleave their records. Before, the size
  check and the append were two steps with nothing between them. A writer that cannot get the lock within ten
  seconds raises `tm.StoreBusy`; a lock held by a process that dies is released by the system. `LogFile.read_from(offset)`
  returns only the records added after a byte offset, leaving a half-written last line, or changes whose commit is
  not written yet, for the next call. Cutting a crashed commit off the end of the log (`Repo.open(..., strict=False)`)
  now happens only while holding the lock, after looking again, so a reader can never cut a commit that is still being
  written. Locking uses `flock`, so it is POSIX-only for now.

- **Log format 2: a commit is one small record.** A commit no longer lists the id of every change it holds. It
  records how many it holds and the id of the last one. Changes are written together and each is named after the one
  before, so the last id still covers all of them and tampering with any change is still caught. A commit of 200,000
  changes is a record under 1 KB (it was about 7 MB) and is no longer held whole in memory. The header is now
  `tracemodel-log/2`, and a log written by an earlier version is refused with a message naming both formats; there is
  no migration, because storage formats are still changing (see the note in the README). Changes with no commit after
  them, which is what a crash in the middle of a commit leaves, are now reported by `TornLog` and dropped by
  `Repo.open(..., strict=False)`, as a cut-short last line already was. `LogFile.read(truncate=False)` reads without
  cutting the file, for a reader that does not hold the writer's lock.

- **Writes recalculate only what they reach; reads never calculate:** `DuckStore.append(name, rows, message)` adds a
  commit the way a spreadsheet edit works. It finds the cells that read the changed ones through a stored dependency
  graph, calculates only those from the stored values of what they read, and stores the new values and the affected
  checks under the new commit, in one transaction. Nothing is replayed and the model is not loaded, so a one-cell
  change on a 73,000-cell model takes about 15 ms (it took 7.7 s). `import_model` is the same write run as a batch:
  it calculates in chunks and holds a bounded number of cells. `DuckStore.read_cells(name, items)`,
  `read_cell(name, item, coords)` and `check_failures(name)` are queries over what was stored (a page of 40 items in
  about 15 ms); a calculated cell keeps its values per commit, and a model whose calculated values are not current
  raises `NotCalculated` rather than reading as empty. `Model.seed`, `cell_reads`, `check_reads` and `run_check` are
  the small public hooks this uses. `store.repo(name)` still loads the whole model.

- **Keep models in a store:** `tracemodel.store.Store` is the interface for where models are kept between runs: a
  backend lists its models and reads and writes their definition, cells and commits, and `store.repo(name)` gives the
  model back as a `Repo` (one commit per commit it holds). The first backend is `tracemodel.store.duck.DuckStore`, a
  DuckDB file that holds any number of models; a change is an insert, so nothing is overwritten and a restated cell
  keeps its earlier values. Install it with `pip install "pytracemodel[duckdb]"` (DuckDB 2.0 or later).

## 0.3.0 — 2026-11-23

- **Yes/no items:** `add_item(..., dtype=bool)` (or `"bool"`) holds `True` or `False`. `set_value` rejects anything
  else, so a flag can no longer be `2`; a formula or check uses it as a plain `bool` (`if x["firm"]`,
  `expect=lambda x: x["firm"]`); tables show `yes` and `no`; it is saved as `true` and `false`. When the source does
  not say, enter `tm.NIL`, which is not `False`. Before, a flag had to be an `int` item of `0` and `1`. Closes #43.

- **`model.cells()` reads many cells at once:** `model.cells(use="offices")` returns a `Table` with one row per cell
  (`item`, `coords`, `value`, `kind`, `source`) for every item that has that dim; `model.cells(["fee", "rate"])` reads
  named items in full, scalars included. A cell with no value is `missing` and does not raise, so one gap no longer
  stops a read of the rest. Before, reading across items took one `get` or `entry` per item.

- **A source is free plain data, and optional:** `set_value(..., source=None)` takes a dict with any keys
  (`page`, `bbox`, `sha256`, ...) whose values are text, numbers, true/false, none, lists and dicts of those, so
  structured facts no longer need packing into `section` as text. It is copied, saved and reloaded as it was. The
  Excel Values sheet gets a column per extra key. **Breaking:** `document`, `url` and `section` are no longer
  required and unknown keys are no longer rejected; a source that isn't plain data (a date object, say) raises
  `InvalidValue`. A schema for sources and a policy on them are on the backlog.

- **Labels are objects:** `dim["PA"]` returns a `tm.Label`, a `str` that also knows its `.description`, its read-only
  `.attrs` and its `.dimension`; `dim.labels` lists them. It compares, hashes and prints as its code, so it goes wherever a
  label string does, and `dim.coords` stays plain text.
- **Dimension description and attrs:** a dimension has its own `description` (what people call it, "Unit type"; the name
  stays what formulas use) and `attrs` (free-form facts about it), like an item and a label:
  `add_dimension(name, coords, description=..., attrs=...)` and `update_dimension(name, description=..., attrs=...)`.
  Saved with the model and versioned (`dimension.update`). **Breaking:** `dim.description(label)` and `dim.attrs(label)`
  are gone; use `dim[label].description` and `dim[label].attrs`.
- **Review:** an agent drafts on a branch (a repo opened with `self_approve=False`); a person
  reads it with `repo.review(branch)` (each change with its author, and the
  calculated cells it moves), changes it on the branch, rules with `repo.accept` / `reject` /
  `comment` on a cell, a slice, an item, a commit or all of it, and lands what was accepted with
  `repo.approve(branch)`, which re-runs the checks. Nobody approves their own changes;
  `repo.approved_by(...)` says who let a value in.
- **Diff:** `repo.diff(a, b, calculated=True)` and `tm.diff(model_a, model_b)` list the
  definitions and entered values that differ, and the calculated cells that moved, each naming
  the differing inputs and formulas it rests on.
- **Branches:** `repo.new_branch`, `checkout`, `branches`, `drop_branch`, and
  `repo.rebase(branch, onto)`, which lands a branch's changes on another as one commit, checked
  by the model's verbs, or refuses naming every object both sides changed differently
  (`repo.conflicts`). History stays a line. `repo.at` takes a branch name.
- **Versions:** `tm.Repo.open(path, author)` keeps a model under version control in an
  append-only log. `repo.model` is the branch's model; `repo.commit(message)` writes its pending
  changes as one commit, `repo.discard()` drops them. `repo.log()`, `repo.at(commit)` (the model
  at a commit, read-only), `repo.history(item, **coords)` and `repo.export(...)` read it back.
  The log's records are checksummed and hash-chained; a torn last line and a second writer are
  caught.
- **Recording changes:** `with model.recording() as ops:` records every change as a `tm.Op`
  of plain data, which `tm.ops.replay` applies to another model through the same verbs and
  `tm.ops.invert` undoes.
- **Verbs that undo:** `remove_item`, `set_formula`, `update_item`, `remove_check`,
  `clear_value` and `remove_coords`. Each refuses, with nothing changed, while a formula or a
  check still reads what it would remove; in a transaction that is checked at commit.
- **Text items:** `add_item(..., dtype=str)` (or `"str"` / `"string"`) holds sourced text, such
  as a contract's status or vendor. Text compares and joins in formulas and checks, `.str` gives
  pandas-named methods (`contains`, `lower`, `len`, ...), empty text is rejected in favour of
  `tm.NIL`, and Excel writes it as text. Comparing text with a number now raises
  `DefinitionError` instead of being `False` or a `TypeError`.
- `to_excel` nests every dim down in the first column, as a pivot table's compact form.
- **52/53-week fiscal years:** `tm.period_range(..., freq="Y-SEP-SAT-LAST")` (Apple's, ending on
  the last Saturday of September) or `"Y-JAN-SAT-NEAREST"` (retail), as pandas' `FY5253`, and
  13-week quarters, `"Q-SEP-SAT-LAST"`, with the 53rd week in the first quarter or the one named
  (`"Q-JAN-SAT-NEAREST-4"`). `start_time`, `end_time`, `days`, `in` and `overlap` use the weeks.

## 0.2.0 — 2026-10-15

One kind of formula. Every formula and check is a lambda of `x`, checked against an allow-list
and compiled with [RestrictedPython](https://github.com/zopefoundation/RestrictedPython), the new
and only dependency.

**Breaking**

- Arithmetic and comparisons on `model["item"]` raise `DefinitionError`, showing the lambda to
  write: `formula=model["revenue"] * 0.6` becomes `formula=lambda x: x["revenue"] * 0.6`, and
  `expect=model["a"] >= 0` becomes `expect=lambda x: x["a"] >= 0`. `model["item"]` still selects
  cells and shows them as a table.
- Checks are lambdas of the run, `x`. A function whose parameters are dims (`lambda region: ...`)
  is refused; a rollup reads `x.children(dim)`.
- `and`, `or`, `not` and chained comparisons replace `&`, `|` and `~`.
- A `def` formula is refused: a formula is one lambda.
- `tracemodel.text`, `Condition` and the expression classes are removed, with `Check.params` and
  `Check.conditions`.
- Closure values must be data (numbers, strings, lists and dicts of them, dates); a closure over
  the model or a cell is refused when the formula is added. They are copied then, so changing
  them later doesn't change the formula.
- A formula may use only the allow-listed Python (see "What a formula may use" in the README).
  A 0.1 `{"python": ...}` formula outside it, or one that used the model, an expression or a
  module other than `math`, must be rewritten as a lambda of `x`.
- A lambda's source is read when it is added; one with no source file (typed at a plain
  `python` prompt, built with `exec`) raises: pass its text instead.
- `Check.condition()` is removed. A check over a dict of lambdas (`LINES[x.coords[...]](x)`)
  becomes one `if`/`else` lambda.
- Definition files are `"format": "tracemodel/2"`, with formulas saved as lambdas; 0.2 reads
  `tracemodel/1` files too, and 0.1 refuses `tracemodel/2`.

**New**

- `model.precedents(item, deep=False, **coords)` and `model.dependents(...)`, as Excel's Trace
  Precedents and Trace Dependents, found from the formulas' source.
- Every formula is checked when added: unknown items and labels, open dims and circular
  formulas, with both arms of a branch counted. Inside a transaction, at commit, so a formula may
  read an item added later.
- `x.children(dim)`, `x.parent(dim)` and `x.labels(dim)`; `int(x["n"])`.
- `tm.load(path, formulas="off")` loads a file without compiling or running its formulas.
- `tm.Formula` and `tm.Trace`.

**Files**

- Formulas and checks are saved as their lambda's source, `"formula": "lambda x: ..."`, with
  `"env"` for the values they use. Loading needs no `allow_code`; the argument is ignored with a
  `DeprecationWarning`.
- Files from 0.1 load: expression text (with `date('...')` constants), `expect_by_label` checks
  and `{"python": ...}` entries that keep to the allow-list are converted to lambdas.
