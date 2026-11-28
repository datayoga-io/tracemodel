# Saving and loading

## Saving a model

The code that builds a model runs once. Save the definition, and from then on load it:

```python
model.save("retail.model.json")          # dimensions, items, formulas, checks
model.to_jsonl("retail.values.jsonl")    # values, kept apart

model = tm.load("retail.model.json")
model.load_jsonl("retail.values.jsonl")
```

- The definition and the values are separate files, as in XBRL (taxonomy vs instance): one
  agent defines the model, another enters values against it.
- A formula or check is saved as its lambda's source, with the values it uses beside it:
  `"formula": "lambda x: max(0, FLOOR - x['cash'])", "env": {"FLOOR": 25000}`. Loading checks it
  against the formula allow-list and compiles it with RestrictedPython, as `add_item` does;
  nothing else in the file runs, and `allow_code` isn't needed (it is accepted and ignored, with
  a `DeprecationWarning`).
- Files saved by earlier versions load: expression text (`"cost * 0.6"`), checks saved per
  label (`expect_by_label`) and `{"python": ...}` formulas are converted to lambdas, and saving
  again writes the lambdas. A saved formula that used the model itself (`{"$model": true}`)
  raises: rewrite it to read cells through `x`.
- `tm.load(path, formulas="off")` loads the dimensions, items, checks and values but keeps
  formulas as text: nothing is compiled or run, formula cells have no value and checks don't
  run. Use it to read a file you don't trust; to calculate one, also run tracemodel in a sandbox
  such as [gVisor](https://gvisor.dev) (issue #7). RestrictedPython is one barrier, not a sandbox.
- `tm.ANY` is saved as `"ANY"`. Item names must be Python identifiers (`add_item` checks), and
  attrs must hold JSON values.
- Loading validates everything, as building the model in code does.

## Values file format

`to_jsonl` writes one object per value:

```json
{"line_item": "revenue", "coords": {"region": "/north", "period": "Q1"}, "value": 700, "source": {"document": "Q2 sales report", "url": "https://example.com/q2.pdf", "section": "Table 1"}}
```

A date is written as an ISO string (`"value": "2026-03-31"`). A nil cell is written with `"value": null`; a cell formula with `"formula": "lambda x: ..."` (and `"env"` when it uses values) instead of `"value"`. A value that overrides a formula adds `"overrides_formula": true`.

## Excel export

`model.to_excel(path)` writes the model for people who read models in Excel (needs
`pip install "pytracemodel[excel]"`):

```python
model.to_excel("apple.xlsx", title="Apple FY2024-FY2025 (Form 10-K)", sections={
    "Income statement": ["net_sales", "cost_of_sales", "gross_margin", "operating_expenses", "net_income"],
    "Balance sheet": ["balance_sheet"],
    "Cash flow": ["cash_flow"],
})
```

- **Grids.** Items are blocks one under the other, sharing the columns: `columns`, else
  `period`, else each item's last dim that isn't a hierarchy. A block's title is the item's
  `description` (else its name in words); its rows are its other dims, in the first column,
  hierarchies indented and grouped so they collapse. With more than one dim down, they nest
  there as a pivot table's compact form: each label of the other dims is a group row, with the
  hierarchy's tree beneath it (`version / contract`: Plan, then the contracts, then Actual, ...);
  a group with no values is left out. Items with only hierarchy dims go across instead, one
  column each.
- **Sections** group items, e.g. a statement each; items in no section group by their dims.
  With `layout="sheet"` the sections that share the columns go on one sheet, one after the
  other, each under a banner and, with `page_breaks`, on its own printed page; with
  `layout="sheets"` each section has its own sheet.
- **Cells** follow the modelling convention: blue is entered, black is calculated; a yellow
  fill is a value entered over a formula, a red fill a cell a failing check reads or found
  missing. Nil shows as `—`; a cell with no value is blank. Each cell's note gives its source,
  or its formula. `split_after=("month", "2026-03")` draws a line after a column, e.g.
  between actuals and forecast.
- **Tables** follow the grids: Dimensions, Items, Checks, Check results, and Values, every
  entered value with its source and a link to it. A Summary sheet comes first, with the check
  status, a legend and links.

The workbook is a report: it holds values, not Excel formulas, and isn't read back.

## Keeping many models in a store

A `Store` keeps any number of named models and gives one back as a `Repo`. The DuckDB backend keeps them in one file:

```python
from tracemodel.store.duck import DuckStore      # pip install "pytracemodel[duckdb]"

with DuckStore("models.duckdb", write=True) as store:
    store.import_model("retail", model.to_dict(), rows)   # rows: the lines of model.to_jsonl
    store.import_run("runs/2026-q3")                      # a folder with model.json and values.jsonl

with DuckStore("models.duckdb") as store:                 # read-only unless write=True
    store.models()                                        # name, title and size of each
    repo = store.repo("retail")                           # a Repo, with one commit for each commit stored
```

- **An update is an insert.** A cell's value is its row in the latest commit, so nothing is overwritten and a restated
  cell keeps its earlier values (`repo.history`).
- **A write recalculates only what it reaches.** `store.append("retail", rows, "Q2 corrected")` adds a commit. Like a
  spreadsheet edit, it finds the cells that read the changed ones (through a dependency graph kept in the file),
  calculates only those from the stored values of what they read, and stores the new values and the affected checks
  with the commit, all in one transaction. It does not replay commits or load the model, so its cost follows the size
  of the change. Loading a model (`import_model`) is the same write run as a large batch onto an empty model, in
  chunks.
- **Reading never calculates.** `store.repo(name)` replays the whole model into memory. To read a page of a large
  model, ask the store: `store.read_cells("retail", ["sales", "margin"])` returns those items' cells, `store.read_cell`
  one cell with its source and history (or its formula and the cells it reads), and `store.check_failures` the checks
  that fail. These are queries over what the writes stored; a calculated cell keeps its value for each commit it
  changed in. If a model's calculated values are not current as of its latest commit, they raise `NotCalculated`
  instead of returning an empty page.
- **One writer at a time**, and any number of readers. To back up, copy the file when no writer is open.
- **Another backend** is one class: subclass `tracemodel.store.Store`, fill in `models`, `definition`, `cells`,
  `commits` and `import_model`, and you get `repo` and `import_run` for free. Code that takes a `Store` does not
  change.

## The SQLite store

`SqliteStore` is the same idea as `DuckStore`, a file of named models that a write updates like a spreadsheet, on SQLite in
WAL mode, so readers in any process never wait for the writer and a write appends while they read. It needs no package
beyond Python (SQLite 3.45 or newer).

```python
from tracemodel.store.sqlite import SqliteStore

with SqliteStore("models.sqlite", write=True) as store:          # keep_log=True by default
    store.import_model("retail", model.to_dict(), rows)
    store.append("retail", [{"line_item": "sales", "coords": {"t": "Q2"}, "value": 120, "source": {}}], "Q2 corrected")

with SqliteStore("models.sqlite") as store:                      # read-only unless write=True
    store.read_cells("retail", ["sales"], where={"company": ["acme"]}, limit=100)   # a page: a seek and 100 rows
    store.read_cells("retail", ["sales"], after=store.cursor(last_cell), limit=100)  # the next page
```

- **The coordinates of a cell are kept as a JSON object** (JSONB), and each dimension is indexed, so `where` (the cells
  whose dimension has one of some labels) and a page of an item are seeks, not scans. The current value of each cell is
  one row; every value ever entered stays in a separate history table, so a restated cell keeps its earlier values.
- **The log.** With `keep_log` (on by default) every write is appended first to `<file>.log`, a JSONL record of what was
  written. The SQLite file is then derived: `SqliteStore.rebuild("models.sqlite")` makes it again from the log, which is how
  a new schema or storage format is adopted, and a write that reached the log but not the file (a crash between the two) is
  applied when the store is next opened for writing. Without the log (`keep_log=False`) the file is the only record. The
  setting is made when the store is created; it can be turned off later, not back on.
- **Limits.** One machine and a local disk (WAL needs shared memory), one writer at a time, and a file several times the size
  of the same data in Parquet. Back up the file together with its `-wal`, or copy the log.
- It has no branches, hashes or review: a model has one line of commits. Use the log-backed store for those.

## The log-backed store

Which store to use:

- **`DuckStore`** (above) is the earlier single-file store. It has no hashes, branches or review, and it will be replaced.
- **`SqliteStore`** (above) is the single-file store to start with: the same model of commits, on SQLite, with paging and
  filters, and a log it can be rebuilt from.
- **`LogStore`** is the store for large models, and for history, branches and review. It is the one to start new work on.

The log-backed store is alpha: its formats may change between versions (see the note at the top of the README).

### What it is

A store is a directory, and each model is a directory under it:

```text
store/
  retail/
    log.ndjson     the record: every commit, hash-chained, in the library's log format
    index/         derived: Parquet segments, a plain tail of recent rows, a manifest
    lock           the writer lock
```

The log is the only record. The `index/` directory is derived from it, so it can be deleted and rebuilt, and losing it loses no data. To back up a model, copy `log.ndjson`. Readers query the index through an in-memory DuckDB, so no process ever opens a DuckDB database file, and a reader never waits for a writer.

Open a store by its root. A model name is letters, digits, `.`, `_` and `-`:

```python
from tracemodel.store.log_store import LogStore     # pip install "pytracemodel[duckdb]"

store = LogStore("models/")
store.models()         # name, counts and health of each model
```

### Loading a model

`load` (and `import_model`, the `Store` name for it) writes a model's definition and values as one commit. It takes a definition (what `Model.save` writes) and the rows of `to_jsonl`, which can be a generator, so a large values file is read as a stream:

```python
import json

definition = json.load(open("retail.model.json"))
rows = (json.loads(line) for line in open("retail.values.jsonl"))
info = store.load("retail", definition, rows, "First load", author="oren")
info.cells                                           # 8
```

- A load goes into an empty model. A model that has a definition refuses it with a `LogError`; commit its changes instead.
- The rows are staged in files beside the model, and the commit is appended to the log under the writer lock. Formulas and checks are calculated in chunks, so memory follows the size of a chunk, not of the load.
- Readers see nothing of a load until it is published. A crash while staging leaves the log as it was.

### Committing changes

`commit` writes a list of ops as one commit. The cells they reach are calculated first, and the commit is appended to the log, all or nothing:

```python
from tracemodel import Op

head = store.commits("retail")[-1][0]       # the commit this change is made on
store.commit("retail",
             [Op("value.set", {"item": "sales", "coords": {"region": "north", "period": "Q1"}}, None, {"value": 750})],
             "Restate north Q1", author="oren", base=head)
```

`append(name, rows, message)` does the same for `to_jsonl` rows on main.

Pass `base`, the commit you last read the branch at, and a commit made after the branch moved is refused: `StaleRef` when the branch moved, `CommitConflicted` when the changes since then touch a cell this commit also changes, with the cells named. Without a `base`, the commit goes on the head as the call finds it, and a branch that moves before the lock is taken is retried while nothing the commit touches has changed.

### Reading

Reads take no lock, write nothing and calculate nothing. They answer from the index:

```python
store.read_cells("retail", ["margin"], where={"region": ["north"]}, limit=10)
# [{'item': 'margin', 'coords': {'region': 'north', 'period': 'Q1'}, 'v': 300}, ...]
store.aggregate("retail", "sales", by=["region"], how="sum")
# {'item': 'sales', 'how': 'sum', 'by': ['region'], 'groups': [{'by': {'region': 'north'}, 'v': 1400.0, 'n': 2, 'errors': 0}, ...], 'errors': 0, 'behind': False}
store.read_cell("retail", "margin", {"region": "north", "period": "Q1"})   # value, formula, the cells it reads, history
store.check_failures("retail")              # the failing check runs
store.commits("retail")                     # (id, message), oldest first
store.health("retail")                      # Current, Behind, Stale or NotIndexed
```

- `read_cells` takes `where` (a dimension and the labels to keep), `limit` and `offset`. It is ordered by item (as listed) and labels, so it pages.
- `aggregate` groups one item by dimensions. `how` is `sum`, `count`, `min`, `max` or `avg`. Nil and missing cells are skipped, and failed cells are counted in `errors`.
- `as_of` on a read is a branch name, a commit id or a unique prefix of one. The default is the head of main:

  ```python
  store.read_cells("retail", ["margin"], where={"region": ["north"], "period": ["Q1"]}, as_of=head)
  ```

- **When the index is behind the log** (a commit's last few milliseconds, or a crash between the log record and the index), reads answer with the last complete commit's values. `aggregate` and `read_cell` say so with `behind: True`, and `health` returns `Behind`. The next writer repairs it. Pass `on_behind="raise"` to get `IndexBehind` instead.
- **When the index is stale or was never built** (it was made by another version of the engine, or deleted), reads raise `IndexStale` or `IndexNotBuilt`, and the message names the rebuild command:

  ```text
  IndexNotBuilt retail has no index: build it from the log with `python -m tracemodel.store rebuild models retail`
  ```

### Branches and review: the Repo API on a store

`store.repo(name, author)` returns a `StoreRepo`, which has the API of `Repo` (see [Versions, branches and review](versions.md)): reads come from the index, and writes go through the same commit protocol as `commit`. Opening one reads nothing and loads no model.

```python
import tracemodel as tm

repo = store.repo("retail", author="oren")
repo.new_branch("what-if")
repo.checkout("what-if")
repo.model.set_value("sales", {"region": "south", "period": "Q2"}, 900)
repo.commit("South Q2 up")

repo.at("main").get("margin", region="south", period="Q2")       # 200
repo.at("what-if").get("margin", region="south", period="Q2")    # 600
repo.diff("main", "what-if")

reviewer = repo.as_author("ana")                                 # someone else reviews
reviewer.accept("what-if", tm.review.ALL, note="checked against the Q2 report")
reviewer.approve("what-if", message="Land what-if")
```

It supports `model`, `status`, `discard`, `commit`, `new_branch`, `checkout`, `drop_branch`, `branches`, `rebase`, `conflicts`, `review`, `accept`, `reject`, `comment`, `approve`, `log`, `show`, `history`, `diff` and `at`. A commit on a branch that moved raises `StaleRef`, as in `Repo`.

One thing differs. `repo.model` is a working model that holds the definition and the cells it has been asked for. It reads any other cell from the index when you ask for it, and a change recalculates the cells it reaches. So `model.table`, `model.cells` and `model.to_jsonl` list only the cells the model has been asked for. To read all of a head, use `repo.at(commit)`, `store.cells` or `store.read_cells`.

### Writers and readers

- Writers of one model take turns on its `lock` file. A writer calculates outside the lock and holds it only to check the branch head and append.
- A writer that cannot get the lock within `timeout` (default 10 seconds, `LogStore(root, timeout=...)`) raises `StoreBusy`.
- Readers never take the lock and never wait.
- All processes must be on one machine, on a local POSIX filesystem. The lock is `flock`, and a network filesystem that does not honour it gives no exclusion.

### Compaction

New rows go to a plain tail. A tail is compacted into a Parquet segment, and segments are merged, by the commit that finds a limit reached, before it returns. No background process runs. A commit that compacts is slower than the others, and nothing is wrong if it never happens: reads just slow down as the tail grows. The limits are kept in the model's manifest, so every process uses the same ones:

| Setting | Default | Meaning |
| --- | --- | --- |
| `compact_after_commits` | 500 | Compact when the tail holds this many commits |
| `compact_after_bytes` | 33,554,432 | ...or this many bytes |
| `merge_after_segments` | 8 | Merge the smallest segments when there are more than this |
| `compact_memory_mb` | 256 | Memory a compaction or merge may use, in MiB (at least 64); more spills to disk |

A load compacts the tail it leaves before it returns.

### The command line

```text
python -m tracemodel.store health <root> <name>      where the index stands against the log
python -m tracemodel.store verify <root> <name>      check the log, the index and the stored calculated values
python -m tracemodel.store rebuild <root> <name>     build the index again from the log and swap it in
python -m tracemodel.store compact <root> <name>     seal the tail into a segment and merge segments now
python -m tracemodel.store convert <root> <name> <definition.json> <values.jsonl> [-m MESSAGE] [-a AUTHOR]
python -m tracemodel.store config <root> <name> [--compact-after-commits N] [--compact-after-bytes N]
                                                [--merge-after-segments N] [--compact-memory-mb N]
```

```console
$ python -m tracemodel.store convert models retail retail.model.json retail.values.jsonl -m "First load" -a oren
loaded 8 cells into retail as one commit
$ python -m tracemodel.store verify models retail
ok: 15 log records, 1 commits, index Current, 1 branch heads compared, 0.1s
$ python -m tracemodel.store config models retail --compact-after-commits 200
{
 "compact_after_commits": 200,
 "compact_after_bytes": 33554432,
 "merge_after_segments": 8,
 "compact_memory_mb": 256
}
```

- `verify` checks every log record (chain id and structure) and reports the first damaged one with its byte offset. It then builds a fresh index of the log in a temporary directory and compares it with the stored one, as of every branch head, with the comparison's memory limited.
- `rebuild` builds the index in a staging directory and swaps it in, so the old index stays readable until then and after a failure. It is the cure for a stale or missing index.
- `convert` is `load` from files. The model is made if it does not exist, and must be empty otherwise.
- `config` with no options shows the settings.

Exit status: `0` is ok. `1` is a problem found: `verify` found one, the index is not current (`health`), the log or index is damaged or of another version, or `convert` met a model that is not empty. `2` is a usage error or anything else that stopped the command, such as an unknown model, a bad name, a busy store or a file that cannot be read. Expected errors print one line to stderr, never a traceback.

### Logging

The store reports what it does on the logger `tracemodel.store`: commits, loads, lock waits and busy timeouts, compactions and merges, repairs, rebuilds and verifies. It adds no handler. Each record has `record.store_event` and `record.model`, and carries counts, short commit ids and durations, never a cell value, source or formula:

```python
import logging

logging.basicConfig(format="%(name)s %(message)s")
logging.getLogger("tracemodel.store").setLevel(logging.INFO)
# tracemodel.store retail: commit b0d637453068 on main, 1 changes, 0 retries, 0.103s
```

### Security model

A formula read from a log, an index row or a load is untrusted code. It goes through the same guarded compiler as `add_item` (the formula allow-list and RestrictedPython), and a formula the guard refuses becomes that cell's error. The chain hash in the log is unkeyed: it detects accidental damage and uncoordinated edits, and it does not stop someone who can write to the log. There is no signing, and the head of the log is not anchored anywhere else. The store makes its directories 0700 and its files 0600, and refuses a symbolic link where it expects a plain file or directory. DuckDB runs in memory with external access off. The full statement is in the docstring of `tracemodel.store`.

### Limits

- A load goes only into an empty model. There is no bulk update of an existing model: commit the changes.
- A single very large commit is still held in memory when the index is rebuilt from the log. Many small commits are not.
- The working model's `check()` runs the checks. It does not use the stored results.
- One machine only, and a local POSIX filesystem only. There is no Windows locking.
- Formats may change between versions. An index built by an older engine is reported stale and rebuilt, never migrated. A log in an older format is not read.
- The studio reads models from a `SqliteStore` (`tracemodel-studio --sqlite FILE`); the MCP server still uses `DuckStore`.

The reasons for the design are in `docs/decisions/0001-log-as-record-duckdb-as-index.md` in the repository.
