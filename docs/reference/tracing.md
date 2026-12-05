# Tracing and errors

## Tracing: precedents and dependents

As Excel's Trace Precedents and Trace Dependents do, a model answers what a cell reads and what
reads it, from the formulas' source, before anything is calculated:

```python
model.precedents("net_income", period="FY2025")             # [ebit[period=FY2025], tax_rate[period=FY2025]]
model.dependents("revenue", period="FY2025")                # formula cells and check runs that read it
model.precedents("net_income", deep=True, period="FY2025")  # each with its own, down to the entered cells
```

- Each is a list of `tm.Trace`: `name` (the item, or the check id), `coords`, `kind` (`"cell"`,
  `"check"` or `"slice"`), `where` (a slice's other dims), `children` (with `deep=True`),
  `flatten()`; `print()` shows the tree indented.
- Both arms of an `if`/`else` on a value count, so precedents can list a cell a run doesn't read;
  `report.explain()` lists the cells each run did read. A branch on the cell's own labels
  (`a if coords["region"] == "east" else b`) is weighed at the cell: only the arm it takes
  counts (see Branches on the cell's labels below).
- An entered cell has no precedents, even when its item has a formula.

## Lineage of formulas that name their inputs

A formula that names its inputs (`lambda amount, coords: ...`, see [Formulas](formulas.md)) is read
once, when it is added, into read patterns: for each item it reads, which cells. Nothing is
calculated and no cell needs to exist, so a formula over a million entered lines is added at once.

```python
model.add_dimension("supplier", open=True)
model.add_dimension("purchase_date", open=True, dtype="date")
model.add_item("amount", ("purchase_date", "supplier"))
model.add_item("paid", ("supplier",), formula=lambda amount, coords: sum(
    v for (d, s), v in amount.items() if s == coords["supplier"]))
model.add_coords("supplier", ["supplier1"])
model.precedents("paid", supplier="supplier1")   # [amount[supplier=supplier1, purchase_date: any]]
```

A read is one of:

| Read | Written as | Reads |
| --- | --- | --- |
| point | `cost`, `revenue.shift(month=1)`, `price[coords["product"]]`, `sales.sel(region="/EU")`, `amount.get((d, s), 0)` | one cell per reader cell |
| slice | a loop over `amount.items()`, `sales.children("region")` or `sales.labels("product", category=coords["category"])` | the cells whose labels meet the loop's `if`, per dimension |
| opaque | any other use of an input, e.g. putting it in a list and looping over that | any cell of the item |

- A loop's `if` narrows a dimension when it is `f(label) == coords["dim"]` (either way round) or
  `f(label) == constant`, where `f` is the label itself, arithmetic on it, or a date's `.year`,
  `.month`, `.day` and `.replace(...)`: `if d.replace(day=1) == coords["month"]` reads only that
  month's lines. The `if` is split on `and`; any other part (`s.startswith("a")`, a condition on
  the value such as `v > 100`) leaves its dimension wider, and an `or` drops the whole condition.
  A value read before a label condition (`if v > 100 and s == ...`) reads every row's value, so
  the dimension stays wide.
- The patterns are a superset of what a run reads: a run never reads a cell its patterns leave
  out. The test suite checks this on every calculation.
- `model.precedents` lists a point read as a cell and a slice as one trace of kind `"slice"`: its
  `coords` the dims pinned to one label, its `where` the others (`"any"`, or the condition at this
  cell). With `deep=True` its children are the slice's cells that exist. `model.cell_reads` lists
  the cells.
- `model.dependents` goes the other way: it evaluates each pattern's functions on the cell's
  labels to find the reader cells, without going through the reader's cells. A new line for
  `supplier1` dated 2026-03-14 reaches `paid[supplier1]`, and `paid_by_month[2026-03-01]` for the
  `d.replace(day=1)` loop above.
- **Branches on the cell's labels.** A read inside `a if cond else b`, after `cond and ...` or
  `cond or ...`, or past a comprehension's `if cond`, carries `cond` as a guard when `cond` uses
  only `coords`, constants and the pure functions above: comparisons, arithmetic, a date's
  `.year`, `.month`, `.day` and `.replace(...)`, `in` a literal tuple, list or set, `not`, `and`
  and `or`. A read in the true arm happens where `cond` holds, one in the false arm where it
  doesn't, and nested branches combine. Precedents, dependents, the loop check, recalculation
  and the test suite's subset check weigh the guard at each reader cell, so
  `bs.sel(bs_line="/current/receivables") if coords["bs_line"] == "/current" else ...` is read
  by the `/current` line only, and isn't circular. A condition that also reads a value
  (`coords["region"] == "east" and revenue > 0`) or uses anything else (`coords["region"].startswith("e")`,
  an input's `.attrs(...)`) is not a guard: both arms count.
- An opaque read warns once, when the formula is added, with `tm.LineageWarning` naming the
  formula's item and the item it can't follow. Every cell of the formula's item counts as reading
  every cell of that item.

## Errors

All derive from `tm.TraceModelError`.

| Error | Raised when |
| --- | --- |
| `DefinitionError` | A dimension, item or check is invalid or conflicts with an existing one. |
| `UnknownItem` | The item name is not declared. |
| `UnknownCoord` | A label or dimension name is not declared. |
| `DimMismatch` | Coords miss one of the item's dims or add one it doesn't have. |
| `MissingValue` | No value at these coords. |
| `InvalidValue` | Wrong type for the item's `dtype`, or a bad `source`. |
