---
date: 2026-12-05
topic: formula-language-and-static-lineage
---

# Formula language and static lineage

## Summary

A new formula language where a formula declares its inputs in its signature (items by name, plus `coords` for its own position) and reads other items only through point reads or slices. Because every read is one of those two, static analysis can say which calculated cells a new cell affects, even before any cell of the read item exists. The engine (pattern-based invalidation, sparse open dimensions, recalculation at commit) is built to fit this language.

---

## Problem Frame

A fact list of about a million payment lines, `amount[purchase_date, supplier]`, feeds a rollup `paid[supplier]`. Adding one fact must recompute only the `paid` cell it reaches, not every `paid` cell. Today the engine records reads per cell as formulas run. That is exact for cells that exist, but it cannot say what a not-yet-existing cell will affect, and adding a label clears every calculation.

The current formula form hides its reads inside an overloaded `x`, which is both the model and the current cell. Reading a formula to find its dependencies means reading its source, and loops over labels make those dependencies depend on data. Old models are not a constraint: this is a redesign from scratch.

---

## Key Decisions

- **The signature is the dependency list.** Items arrive by parameter name, plus a reserved `coords` for the formula's own position. A reader, an agent, or the analysis sees the inputs without running anything.
- **Every read is a point read or a slice.** There is no label loop for reading cells. Lineage is exact by construction for these reads.
- **Formulas are plain Python, row by row.** A slice is a Python loop or comprehension over an item's entered rows, with an `if` as its condition. A modeler can inspect, step through, and print each row. There is no vectorized expression layer, which would limit what a formula can say.
- **The analysis reads the Python itself.** It reads the formula's source and extracts the conditions in the loop. Only an equality between a pure function of a row's label and a `coords` entry narrows which cells are affected. Any other condition on labels leaves that dimension unrestricted, and a condition on values is ignored. Both give a safe superset of cells to recompute.
- **Names come from known tools.** Rows come from `items()` as in a Python `dict`, aggregation uses the built-ins (`sum`, `min`, `max`, `len`), and dates use the standard library `datetime.date` (`.year`, `.month`, `.replace(day=1)`). Aliases follow SQL `AS`. Anything without a precedent is flagged in the doc, not invented.
- **Inverse by evaluation.** For a new cell, the analysis evaluates the pure label function in the formula's slice and compares it with the `coords` entry. Only an equality between a pure label function and a `coords` entry is inverted.
- **Unreadable formulas fall back safely.** A formula the analysis cannot read invalidates its whole item, which is slower but correct. Both arms of a value-dependent branch count as read.
- **Open dimensions are sparse.** A slice over an open dimension yields only entered cells. Closed dimensions stay strict. Labels of an open dimension arrive through `set_value`.
- **Language before engine.** The language fixes what the engine's patterns must express, so it is designed first.
- **Greenfield.** No compatibility with existing models or the `x` form.

---

## Requirements

**Formula signature**

- R1. A formula declares its inputs as parameters. A parameter is either an item name, an alias bound to an item, or the reserved `coords`.
- R2. An alias binds a signature name to an item whose name is not a valid identifier, declared where the item is added as a mapping of signature name to item name, such as `aliases={"net_sales": "net sales"}`. The name follows SQL `AS`. The lineage reports the item, not the alias.
- R2a. `coords` is the only reserved signature name.
- R3. A formula reads its own item, or an item of the same dimensions, by name through the same mechanism as any other input.

**Reads**

- R4. A point read takes one coordinate per dimension of the item read.
- R5. A slice is a loop or comprehension over `item.items()`, which yields `((label, ...), value)` pairs as a `dict` does, with an `if` condition and a built-in aggregation, for example `sum(v for (d, s), v in amount.items() if s == coords["supplier"])`.
- R6. A condition may use pure functions of a row's label, including `datetime.date` fields and `replace`, for example `d.replace(day=1) == coords["month"]` or `d.year == coords["year"]`.
- R7. A slice over an open dimension returns only cells that have been entered. A closed dimension rejects a label that is not in it.

**Static lineage**

- R8. Defining a formula records which items it reads and the shape of each read (point or slice, with its predicates) before any cell of the read item exists.
- R9. Given a new cell of a read item, the analysis returns the coordinates of the calculated cells that read it, by evaluating, on the new cell, the label functions in the formula's conditions. It does not scan existing cells of the calculated item.
- R10. A formula the analysis cannot read invalidates the whole calculated item for any change to a read item.
- R11. The lineage is exposed to users, for any calculated cell or item: what it reads, and what reads it.
- R11a. When the analysis cannot read a formula, defining it gives a warning naming the formula and the item it reads opaquely, so a modeler or agent can restructure it.
- R11b. The cells a calculation reads when it runs are always a subset of the cells the static analysis predicts for it. A test checks this on every calculation in the test suite.

**Dimensions**

- R12. Dimensions can be typed as date. A date label is a `datetime.date` and supports the operations in R6. The time spine's month labels are dates (month starts).
- R13. `add_dimension` declares a dimension open or closed. Open dimensions gain labels from `set_value`.

**Recalculation**

- R14. Setting a value marks the calculated cells it reaches as dirty. Dirty cells that had been calculated are recalculated at transaction commit.
- R15. Adding a fact for an existing `supplier` at a new date label recalculates only that supplier's `paid` cell, once.

---

## Acceptance Examples

- AE1. **Covers R8, R9, R15.** Given `amount` with two lines (`supplier1`/`date1`, `supplier2`/`date2`) and `paid[supplier]` calculated for both, when a line `supplier1`/`date3` is set, then only `paid[supplier1]` is dirty and is recalculated once at commit, and `paid[supplier2]` is untouched.
- AE2. **Covers R8.** Given `paid` is defined and no `amount` cell exists, when its lineage is requested, then it reports that `paid[supplier]` reads `amount` sliced on `supplier`.
- AE3. **Covers R10, R11a.** Given a formula the analysis cannot read, when it is defined, then a warning names it, and when any `amount` cell changes, then every cell of that item is dirty.
- AE4. **Covers R6, R9.** Given `paid_by_month[month]` reads `amount` where `d.replace(day=1) == coords["month"]` for `d` the purchase date, when a line dated 2026-03-14 is set, then only the cell for 2026-03-01 is dirty.
- AE5. **Covers R11b.** Given any calculation in the test suite, when it runs, then every cell it reads is among the cells the static analysis predicted for it.

---

## Scope Boundaries

- Compatibility with existing models, formulas, and the `x` form.
- The persistent store and its apply path.
- Real Polars expressions as a second, optional front end that accelerates large rollups and feeds the same lineage. It comes after a spike on Pyodide support and on reading expressions through `Expr.meta`.
- Hierarchy rollups and aggregating facts before they are loaded.
- Writing the implementation plan. The unexecuted plan for the `x` form (`docs/superpowers/plans/2026-12-05-incremental-lineage-open-dimensions.md`) is superseded and rewritten after this doc.

---

## Outstanding Questions

### Resolve Before Planning

None.

### Deferred to Planning

- How the analysis reads a formula's source when it is a lambda versus a named function.
- Whether a second reserved name such as `dims` is needed.
- How date labels are stored and compared, since label values become `datetime.date`.

---

## Sources

- `src/tracemodel/deps.py`, `src/tracemodel/cellfn.py`, `src/tracemodel/model.py`: current dependency tracking, the `x` form, and `add_coords` clearing all calculations.
- `docs/superpowers/plans/2026-12-05-incremental-lineage-open-dimensions.md`: prior plan for the `x` form.
