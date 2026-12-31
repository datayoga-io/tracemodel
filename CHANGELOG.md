# Changelog

## Unreleased

- **Unbounded 52/53-week years and quarters:** `add_dimension("fy", freq="Y-SEP-SAT-LAST", unbounded=True)` takes every 52/53-week calendar that `tm.period_range` takes, and its quarters (`"Q-SEP-SAT-LAST"`, or `"Q-SEP-SAT-LAST-4"` with the 53rd week in the fourth). A schedule over such fiscal years no longer needs a fixed last period.
- **Breaking: `lag()` and `lead()` on an open dimension now raise.** An open dimension's labels are in the order they were entered, so a lag read the wrong previous label without any error. This also refuses a model whose entry order happened to be right. The error says so and points to naming the label instead, e.g. `item[label]`, or to a dimension with a fixed order.

## 0.7.0 — 2026-12-12

- **Tags: `repo.commit(message, tag="schema/3")`** names a commit. `repo.tags(prefix)` lists a branch's tags, newest first, and a tag name works wherever a commit id does (`at`, `show`, `export`, `new_branch`). Tags live in the log, so a branch made from a tagged commit carries them.
- **`move_value(line_item, coords, to)`** moves an entered value to other coordinates, with its source, and leaves no stale cell behind.

## 0.6.0 — 2026-12-06

- **Breaking: `lambda x` is gone; formulas name their inputs.** A formula, check or cell formula
  lists the items it reads as its parameters, and `coords` for the cell's labels:

  ```python
  # before
  model.add_item("profit", dims=("period",), formula=lambda x: x["revenue"] - x["cost"])
  model.add_check("MIX", coords={"period": tm.ANY}, expect=lambda x: x["revenue"]["/north"] <= x["revenue"]["/"])
  # now
  model.add_item("profit", dims=("period",), formula=lambda revenue, cost: revenue - cost)
  model.add_check("MIX", coords={"period": tm.ANY},
                  expect=lambda revenue: revenue.sel(region="/north") <= revenue.sel(region="/"))
  ```

  The helpers move onto the input (`x["sales"].lag("year")` is `sales.lag("year")`; `x.lag("year")`
  names the item itself, `lambda sales: sales.lag("year")`), `x.coords` is `coords`, and
  `x.labels(...)`, `x.children(...)`, `x.attrs(...)` and `x.period` are on any input. A lambda whose
  one parameter is `x` is refused when it is added, and when a saved model, values file, log or op
  holding one is loaded: `formulas name their inputs: lambda revenue, cost: revenue - cost`,
  followed by `; write lambda revenue, cost: revenue - cost` when the formula only reads items. A
  lone parameter is no longer taken as `x` either: `lambda s: s.lag("year")` is refused because
  `s` is not an item. Old expression text and `{"python": ...}` formulas still convert on load, now
  to the new form, and a label read such as `cost['/a']` becomes `cost.sel(seg='/a')`. Every cell's
  reads now come from read patterns, so recalculation follows the lineage for every formula, and
  `.items()`, refused on `x["item"]`, works on an input. A formula's text is no longer run on sample
  cells, but what no value could make work is still refused when it is added: `.period` on a cell
  with no time dim (`none of this cell's dims ... is a time dimension`) or with two (`use
  revenue.periods['month']`), `.periods[...]` with a dim the cell doesn't have, a name that what it
  is used on doesn't have (`spend.labels("line").sum()`: `a formula can't use .sum on a list`;
  `.period.frobnicate`, `.attrs(...).frobnicate()`, `.dt.frobnicate` on a date item), `%` on a
  period's label, and loops over constants sure to run in full past the step budget
  (`sum(1 for a in range(100_000) for b in range(100_000))`), which a values file holding one
  refuses too. Such a loop in a branch, under `any(...)`, or beside a pass over an input's cells
  (which adds to the budget) still fails when the cell runs, as does `.dt` or `.str` on an item
  of another type, which leaves a missing cell missing. A branch on `coords` is weighed at each
  cell, as the old per-cell run did (see Static lineage), so a line that reads other lines of
  its own item in such a branch is not refused as circular.

- **A new label of an open dimension costs the same however many it has:** `set_value` appends
  it in place instead of building the dimension again, so entering facts one at a time no longer
  slows as labels pile up: 100,000 facts over 10,000 dates and 1,000 suppliers took over three
  minutes, and now take under a second. Its `coords.add` op holds only the labels it appends,
  `{"name": "supplier", "append": ["supplier9"]}` as `new` and `{"name": "supplier"}` as `old`,
  rather than the whole dimension before and after; its inverse, a `coords.remove` with the labels
  in `old`, takes them away. A `coords.add` recorded with the whole dimension, in a log or a list of
  ops written earlier, still applies and undoes.

- **Recalculation follows the lineage:** a new line, a cleared one, or a new label of an open
  dimension no longer forgets every calculated cell. The model finds the cells it reaches from
  their formulas' read patterns: adding `supplier1`'s line dated 2026-03-14 recalculates only
  `paid[supplier1]` (and what reads it), and only `paid_by_month[2026-03-01]` for a
  `d.replace(day=1) == coords["month"]` loop. At commit, a transaction recalculates the cells it
  reached that had been calculated, each once; cells nobody read stay uncalculated until read.
  A loop over `amount.items()`
  goes only through the lines its patterns reach, and a pass over an input's cells no longer
  counts against the million-step budget, so `paid` over a million lines runs, for every supplier
  in one pass over them. `repr(model)` no longer fails on an open dimension with no labels.

- **Static lineage:** a formula that names its inputs is read once, when it is added, into read
  patterns: which items it reads and which of their cells, as a point read (`cost`,
  `revenue.shift(month=1)`, `price[coords["product"]]`) or a slice (a loop over `amount.items()`,
  `sales.children("region")` or `sales.labels("product", category=coords["category"])`, narrowed
  by its `if`). No label or cell is needed, so `paid` over a million entered `amount` lines is added
  without going through them. `model.precedents` shows a slice as one trace of kind `"slice"`
  (`amount[supplier=supplier1, purchase_date: any]`; with `deep=True` its cells), and
  `model.dependents` finds the cells a cell reaches by evaluating the patterns on its labels. A
  read inside a branch on the cell's labels (`a if coords["region"] == "east" else b`, an `and`
  or `or` after such a condition, or a comprehension's `if` on `coords`) carries the condition
  as a guard, and counts only at the cells where it holds: precedents, dependents, the loop
  check and recalculation weigh it at each reader cell, so
  `bs.sel(bs_line="/current/receivables") if coords["bs_line"] == "/current" else ...` is read
  by the `/current` line alone and isn't circular. A guard uses only `coords`, constants,
  comparisons, arithmetic, a date's `.year`, `.month`, `.day` and `.replace(...)`, `in` a
  literal tuple, list or set, `not`, `and` and `or`; a condition that also reads a value counts
  both arms. A formula that uses an item in a way the analysis can't follow warns once with
  `tm.LineageWarning`, naming the item it can't follow; any change to that item then reaches every
  cell of the formula's item.

- **Formulas name their inputs:** a formula lists the items it reads as its parameters,
  `lambda revenue, cost: revenue - cost`. An input is the item at the cell being calculated, with
  helpers (`.shift()`, `.lag()`, `.sel()`, `.labels()`, `.children()`, ...), and reads other cells as a `dict` does: `amount[d, s]`,
  `amount.get((d, s), 0)` and `amount.items()`, which goes through the entered cells of an open
  dimension. The reserved `coords` gives the cell's labels, with a date dimension's as
  `datetime.date`: `lambda amount, coords: sum(v for (d, s), v in amount.items() if s == coords["supplier"])`.
  `add_item(..., aliases={"sales": "net_sales"})` names an item differently in that item's
  formulas, and is saved with it. A name that is not an item, an alias or `coords` is refused when
  the formula is added. Items, checks and cell formulas all take this form.

- **Open and date dimensions:** `add_dimension(name, open=True)` declares a dimension whose labels
  arrive with the data: it may start empty, and `set_value` at a label it doesn't have adds the
  label (recorded as `coords.add`, and not added if the value is refused). `dtype="date"` makes the
  labels dates: a `datetime.date`, a `datetime` (its date) or `"YYYY-MM-DD"` is one label, kept as
  `"YYYY-MM-DD"`, and another form such as `"14/03/2026"` is refused. Both are saved with the model.
  Closed dimensions are unchanged.

## 0.5.0 — 2026-12-02

- **Python 3.14 and 3.15:** `import tracemodel` failed on 3.14 (`module 'ast' has no attribute '_Unparser'`): formulas were written out through a private class of the standard library that 3.14 removed. They now go through the public `ast.unparse`, with the same saved text, and the tests run on 3.12 to 3.15. Nothing in the package may use a private name of `ast` again (a test checks).

- **Installs in Pyodide with no flags:** orjson is not a dependency on Pyodide (`sys_platform != 'emscripten'`), so `await micropip.install("pytracemodel")` works without `deps=False`; the store uses the standard library's `json` there, with the same results. Other platforms are unchanged. Load Pyodide's own orjson with `pyodide.loadPackage("orjson")` for faster loads.

- **Clearer error for totals:** a formula that calls `.sum()`, `.values()`, `.mean()`, `.total()` or `.items()` on a
  cell, or `x.sum(...)`, is now told how to total across a dimension (`sum(x["item"].sel(dim=c) for c in x.labels("dim"))`),
  and the formulas reference has a section on it. Before, the error said only that the formula can't use `.sum`.
  Closes #62.

- **Totals over part of a dimension:** `x.labels(dim, **attrs)` returns the labels whose attrs equal every value given,
  so `sum(x["spend"].sel(line=c) for c in x.labels("line", type="fixed"))` totals the fixed lines without putting the
  type in the label name. An attr that no label of the dimension has is an error that names the attrs in use, so a
  typo cannot quietly total to zero. `x.labels(dim)` is unchanged. Closes #61.

- **Faster hierarchies:** `Hierarchy.children`, `parent` and `description` no longer scan every path of the dimension on each
  call, so a rollup over a large hierarchy (a total of regions of lines) costs the size of its answer. On a stored model
  with 80,000 leaf cells, one value change went from 55 ms to 26 ms and a model's first write in a process from 18 s to
  2.3 s. Results, order and errors are the same. Closes #59.

## 0.4.0 — 2026-11-29

- **A persistent store:** `tracemodel.store.open_store(path, write=True)` keeps named models in one file. A write recalculates only the cells it reaches, so a page of a large model is a seek, and each write is also logged so the file can be rebuilt. The cells sit behind a `Layout` interface that another arrangement can fill in (it uses orjson, now a dependency, for fast loads; `pip install --no-deps pytracemodel restrictedpython` runs without it, with the same results). See the saving guide.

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
