---
title: "feat: Formula language with signature inputs and static lineage"
type: feat
date: 2026-12-05
origin: docs/brainstorms/2026-12-05-formula-language-and-static-lineage-requirements.md
---

# feat: Formula language with signature inputs and static lineage

## Summary

Replace the overloaded `x` formula with lambdas that name their inputs in the signature (items, aliases, `coords`) and read other items only as point reads or as plain-Python loops over `item.items()`. A static analysis reads those lambdas into read patterns that work before any cell exists. On top of the patterns, the in-memory model invalidates only the cells a new value reaches and recalculates them at commit. Open and date dimensions give facts their labels. The work lands as five PRs, one feature each, and `x` is removed in the last.

---

## Problem Frame

See origin. In short: adding one fact to `amount[purchase_date, supplier]` must recompute only the `paid[supplier]` cell it reaches. Today a new label clears every calculation (`Model._changed` from `add_coords`), and the `x` form hides reads behind one object, which makes formula-level lineage depend on reading `x["..."]` patterns out of source.

---

## Requirements

Carried from origin (see origin: docs/brainstorms/2026-12-05-formula-language-and-static-lineage-requirements.md):

- Formula signature: R1, R2, R2a, R3
- Reads: R4, R5, R6, R7
- Static lineage: R8, R9, R10, R11, R11a, R11b
- Dimensions: R12, R13
- Recalculation: R14, R15
- Acceptance examples: AE1 to AE5

---

## Key Technical Decisions

- **`x` stays until U5.** `lambda x` appears about 500 times across 27 test files, docs, README, the notebook and examples. U1 to U4 add the new form beside it, and U5 migrates everything and deletes `x`. A formula is in the new form when its parameters are not exactly `(x)`.
- **One language for items, checks and per-cell formulas.** All three go through `Formula` and `cellfn.run`/`run_check` today, so all three take the new form.
- **The item parameter is the item, seen from the reader's cell.** Used as a value (`revenue - cost`), it is the item's cell at the reader's position, the way `x["revenue"]` is today. The helpers that hang on `x` today move onto it, with the same meaning: `revenue.shift(month=-1)`, `.lag(dim, n)`, `.lead(dim, n)`, `.sel(dim=label)`, `.labels(dim, **attrs)`, `.children(dim)`, `.parent(dim)`, `.attrs(dim)`, `.is_nil()`. Reading an item whose dimensions the reader's position doesn't fix, as a value, is the same error `x` gives today.
- **Point reads follow `dict`.** `amount[d, s]` takes one label per dimension in the item's dimension order, the same tuple `items()` yields. `amount.get((d, s), default)` reads a cell that may not be entered. Own-position reads use `coords`: `cost[coords["month"]]`.
- **`coords` is a read-only mapping of dimension to label.** For a date dimension the value is a `datetime.date`. For other dimensions it is the label string.
- **Date labels stay ISO strings in storage.** A date dimension validates and normalizes labels to `YYYY-MM-DD`. Formulas see `datetime.date`, both in `coords` and in the label tuples from `items()`. Stored data, `_key`, and the persistent store's integer-coded coordinates do not change.
- **Lineage is a new module that replaces `deps.py`'s walker for the new form.** `deps._Walk` evaluates `x` reads by expanding labels per cell. The new analysis works on the lambda's AST once per formula and produces patterns, without labels. `Model.precedents` and `Model.dependents` answer from patterns for new-form formulas and from the old walker for `x` until U5.
- **The pattern vocabulary is closed.** A read is a point read or a slice of one item. For each dimension of the read item a slice holds one of: `Any`, `EqualsCoord(dim, fn)` (a pure function of the row label equals `coords[dim]`), `EqualsConst(fn, value)`, or the same for a point read's position. Anything else is `Opaque(item)`. "Pure" is a whitelist: comparisons, arithmetic, and the `datetime.date` attributes `year`, `month`, `day` and the method `replace`.
- **The inverse evaluates, it does not solve.** For a new cell of the read item, evaluate each `fn` on the new cell's label and look up the reader cell where `coords[dim]` equals the result. `Any` dimensions of the reader, which are reader dimensions not constrained by the slice, expand to all reader labels.
- **Value conditions are ignored.** `if v > 100` does not narrow which cells are dirty. Lineage stays a superset.
- **The runtime-subset check is a test-only switch.** A module-level flag in the lineage module, set by an autouse fixture in `tests/conftest.py`, makes `Model._calculate` assert that each recorded read matches a pattern of the formula. It is off in normal use, so there is no cost.
- **Opaque formulas warn once, at definition.** The warning names the formula's item and the item it reads opaquely. It uses the package's existing warning class if there is one, else a new `LineageWarning(UserWarning)`.
- **Recalculation at commit covers only previously calculated cells.** A dirty cell nobody has read stays lazy. Outside a transaction, `set_value` marks cells dirty and the next read recalculates, as today.

---

## High-Level Technical Design

How a new fact reaches `paid`:

```mermaid
flowchart TB
  A["paid defined: lambda amount, coords: sum(v for (d, s), v in amount.items() if s == coords['supplier'])"] --> B["lineage reads the AST once"]
  B --> C["pattern: paid reads amount, slice: supplier EqualsCoord(supplier, s), purchase_date Any"]
  C --> D["reverse index: amount -> [(paid, pattern)]"]
  E["set_value amount = 50 at 2026-03-14, supplier1"] --> F["open dims append labels; no global clear"]
  F --> G["inverse: s = supplier1 -> paid[supplier1]"]
  D --> G
  G --> H["mark paid[supplier1] dirty"]
  H --> I["commit: recalculate dirty cells that were calculated before"]
```

Directional shape of the read-pattern types, as guidance for U3:

```text
Read      = Point(item, positions) | Slice(item, constraints) | Opaque(item)
position  = Coord(dim) | Const(value) | Fn(fn, of=Coord|Const)
constraint per read-item dim = Any | EqualsCoord(reader_dim, fn) | EqualsConst(fn, value)
helpers map onto the same vocabulary:
  revenue (as a value)          -> Point, every dim Coord
  revenue.shift(month=-1)       -> Point, month Fn(shift -1) of Coord; inverse shifts +1
  revenue.sel(region="EU")      -> Point, region Const("EU")
  for c in sales.children("region"): sales.sel(region=c)
                                -> Slice, region EqualsCoord(region, parent)
  for p in sales.labels("product", category=coords["category"]): ...
                                -> Slice, product EqualsCoord(category, attrs["category"])
```

---

## Implementation Units

### U1. Open and date dimensions

**Goal:** Dimensions can be declared open (labels arrive from `set_value`) and date-typed (ISO labels, `datetime.date` in formulas).

**Requirements:** R7, R12, R13

**Dependencies:** none

**Files:**
- Modify: `src/tracemodel/dimensions.py`, `src/tracemodel/model.py` (`add_dimension`, `set_value`, `_key`), `src/tracemodel/repo.py` and `src/tracemodel/values.py` where a dimension is saved and loaded
- Modify: `docs/guide/` page on dimensions, `CHANGELOG.md`
- Test: `tests/test_open_dimensions.py`

**Approach:**
- `add_dimension(name, coords=(), open=False, dtype=None)`. An open dimension may start empty. `Dimension` today refuses empty coords, so the check applies only to closed ones.
- `set_value` on an open dimension appends an unknown label. In U1 this still calls `Model._changed()`, which keeps today's correctness. U4 replaces it.
- A date dimension normalizes `date`, `datetime` and ISO strings to `YYYY-MM-DD` and rejects anything else.
- Open and dtype round-trip through save and load.
- Closed dimensions behave exactly as today.

**Test scenarios:**
- `set_value` on an open dimension with a new label adds it, and the value reads back.
- An open dimension starts empty, and the model saves and loads it with the flag kept.
- A closed dimension rejects an unknown label with today's error.
- A date dimension accepts `"2026-03-14"`, `date(2026, 3, 14)` and `datetime(2026, 3, 14)` as the same label, and rejects `"14/03/2026"`.
- After a new label arrives, a formula that sums the open item gives the new total. This is the U1 safety net before U4.

**Verification:** The existing suite passes unchanged. The new tests pass.

---

### U2. Signature formulas run

**Goal:** Lambdas that name items, aliases and `coords` run for items, checks and per-cell formulas, beside the `x` form.

**Requirements:** R1, R2, R2a, R3, R4, R5, R6

**Dependencies:** U1

**Files:**
- Modify: `src/tracemodel/formula.py` (parameter parsing, the RestrictedPython policy whitelist), `src/tracemodel/cellfn.py` (`run`, `run_check`, new item and coords proxies), `src/tracemodel/model.py` (`add_item(aliases=...)`, `set_formula`, `add_check`)
- Modify: `docs/guide/` formulas page, `CHANGELOG.md`
- Test: `tests/test_formula_signature.py`

**Approach:**
- At definition, resolve each parameter: `coords`, an alias from `add_item(aliases={"net_sales": "net sales"})`, or an item name. Anything else is a `DefinitionError` listing the item names.
- The item proxy is the item at the reader's cell. It supports arithmetic and comparison as `Bound` does, plus the helpers `shift`, `lag`, `lead`, `sel`, `labels`, `children`, `parent`, `attrs`, `is_nil` with today's meaning, plus `__getitem__` with a label tuple, `get(key, default)` and `items()`. `items()` yields `((label, ...), value)`: entered cells for open dimensions, all coordinates for closed ones. Every cell read is recorded in `reads`, as `Bound` does today.
- Date labels reach the formula as `datetime.date`, both in `coords` and in tuples from `items()`. Allow `year`, `month`, `day` and `replace` on dates in the policy.
- `x` keeps its path, selected by the parameter list.

**Patterns to follow:** `cellfn.Bound` for recording reads, `Formula.from_function` and `_closure_values` for source and closures, `formula._Policy` for the whitelist.

**Test scenarios:**
- Covers AE1 (values only). With two lines (`supplier1`/`2026-01-05` = 100, `supplier2`/`2026-02-10` = 200), `paid` gives 100 and 200. After adding `supplier1`/`2026-03-14` = 50, `paid[supplier1]` is 150.
- `paid_by_month` with `d.replace(day=1) == coords["month"]` sums March facts into `2026-03-01`.
- An alias `net_sales` for item "net sales" reads it. An unknown parameter name fails at definition with a message naming the available items.
- A point read `price[coords["product"]]` and `amount.get((d, s), 0)` on a missing cell both work. `amount[...]` on a missing cell of an open item raises a `KeyError` that names the cell.
- A check written as `lambda paid: all(v >= 0 for _, v in paid.items())` passes and fails as expected.
- A per-cell formula in the new form overrides one cell.
- `lambda revenue, cost: revenue - cost` gives the same values as the `x` form. `revenue.shift(month=-1)`, `.sel(region="EU")`, a loop over `sales.children("region")` and over `sales.labels("product", category=coords["category"])` each give the same values as their `x` equivalents.
- Restricted operations are still refused in the new form, for example attribute access outside the whitelist and imports.

**Verification:** New tests pass. The `x`-form suite is unchanged and green.

---

### U3. Static lineage from formulas

**Goal:** Every new-form formula has read patterns at definition, an inverse from a new cell to reader cells, an opaque warning, and the test-time subset check.

**Requirements:** R8, R9, R10, R11, R11a, R11b

**Dependencies:** U2

**Files:**
- Create: `src/tracemodel/lineage.py`
- Modify: `src/tracemodel/model.py` (store patterns on `set_formula`, answer `precedents`/`dependents` from them, the hook in `_calculate`), `tests/conftest.py` (autouse fixture enabling the subset check)
- Modify: `docs/guide/` lineage page, `CHANGELOG.md`
- Test: `tests/test_lineage.py`

**Approach:**
- `lineage.read_patterns(formula, model) -> list[Read]` walks the lambda AST. Comprehensions over `P.items()` with a tuple target bind label variables per dimension and a value variable. Each `if` in the comprehension is split on `and`. A conjunct of the form `fn(label_var) == coords[...]`, or the mirror image, or `== constant`, becomes a constraint. Other conjuncts are dropped, which widens the slice. `P[...]` and `P.get(...)` become point reads.
- The helpers map to patterns as in the High-Level Technical Design: own-position value, `shift`/`lag`/`lead` (an invertible step), `sel` (a constant or a `coords` entry), and loops over `children` or `labels(**attrs)` (a hierarchy parent or a label attribute equal to the reader's coordinate).
- Any use of an item parameter outside these shapes makes that item `Opaque`: passed to a function, stored in a name, iterated in another way.
- `lineage.readers(pattern, reader_item, new_key, model) -> Iterable[coords]` is the inverse described in Key Technical Decisions.
- Precedents and dependents for a cell: precedents come from the patterns evaluated at the cell, dependents from the inverse.

**Test scenarios:**
- Covers AE2. `paid` is defined with no `amount` cell. Its patterns say it reads `amount`, with supplier `EqualsCoord` and purchase_date `Any`, and `model.precedents("paid", supplier="supplier1")` names that slice.
- Covers AE4. `readers` for a new `amount` cell dated 2026-03-14 returns only the month `2026-03-01`.
- `readers` for `paid` and a new `supplier1` cell returns only `paid[supplier1]`. Covers AE1 at the lineage level.
- Covers AE3. `lambda amount, coords: helper(amount)` is `Opaque`, defining it warns once with both item names, and `readers` returns every `paid` cell.
- `if s == coords["supplier"] and v > 100` keeps the supplier constraint and ignores the value condition.
- `if s.startswith("a")` leaves supplier `Any`.
- `if s == coords["supplier"] or d.year == 2026` is dropped as a whole, leaving both dimensions `Any`.
- `revenue.shift(month=-1)` in `growth[month]`: a new `revenue` cell for 2026-03 dirties only `growth[2026-04]`.
- A loop over `sales.children("region")`: a new `sales[EU/FR]` cell dirties only `region_total[EU]`.
- A loop over `sales.labels("product", category=coords["category"])`: a new cell for a product in category `food` dirties only the `food` cell.
- Covers AE5. With the conftest fixture on, the whole suite runs, and a test that deliberately mismatches patterns and reads makes `_calculate` fail.

**Verification:** New tests pass, and the full suite passes with the subset check on.

---

### U4. Incremental invalidation and recalculation at commit

**Goal:** A new value marks only the cells its readers' patterns reach as dirty. Commit recalculates the dirty cells that had been calculated.

**Requirements:** R14, R15

**Dependencies:** U1, U3

**Files:**
- Modify: `src/tracemodel/model.py` (reverse index from item to patterns, `set_value` new-cell path, `_value_changed`, `Transaction.commit`, removal of the U1 `_changed()` call for open-dimension appends)
- Modify: `docs/guide/` recalculation page, `CHANGELOG.md`
- Test: `tests/test_incremental.py`

**Approach:**
- Keep the exact recorded-reads path for a value change on an existing cell.
- For a new cell, consult the reverse index and mark `readers(...)` dirty, transitively through calculated readers of those cells, the same way `_value_changed` walks dependents.
- An `x`-form or opaque reader dirties its whole item.
- `Transaction.commit` recalculates dirty cells that hold a cached value, each once. Commit order follows dependencies, using the existing calculation order.
- Appending an open-dimension label no longer clears all calculations when every reader of the dimension's items is a new-form formula with patterns. Otherwise the model keeps the U1 behavior.

**Test scenarios:**
- Covers AE1. With two lines and both `paid` cells calculated, adding `supplier1`/`2026-03-14` in a transaction marks only `paid[supplier1]` dirty. Commit runs its formula exactly once, and `paid[supplier2]` is not recalculated. Count runs with a formula that increments a closure counter, or through the existing calculation counters if they exist.
- A chain: `total = lambda paid: sum(v for _, v in paid.items())` is dirty after the same fact and is recalculated once at commit.
- A dirty cell never read before commit is not calculated at commit, and it is calculated on first read.
- A model with one `x`-form reader of `amount` falls back to today's clear, and values stay correct.
- Covers AE4 end to end. A March fact recalculates only `paid_by_month[2026-03-01]`.
- At scale, a test with 10,000 facts and 100 suppliers shows that adding one fact recalculates one `paid` cell. Mark it slow if the suite has such a marker.

**Verification:** New tests pass and the suite is green with the subset check on.

---

### U5. Remove `x`

**Goal:** The new form is the only formula form.

**Requirements:** Key Decision "Greenfield" (see origin)

**Dependencies:** U4

**Files:**
- Modify: every test using `lambda x` (27 files under `tests/`), `README.md`, `docs/` (guide, reference), `apple.ipynb`, `examples/`, `scripts/`, `src/tracemodel/` docstrings and messages, `CHANGELOG.md`
- Delete: the `x` path in `src/tracemodel/cellfn.py` (`Bound` and its helpers as far as unused) and `deps._Walk`, if `lineage` covers `precedents`/`dependents`
- Test: the migrated suite, plus `tests/test_formula_signature.py` asserting that `lambda x: ...` is refused with a message showing the new form

**Approach:**
- Migrate mechanically, file by file: `x["revenue"].shift(month=-1)` becomes `revenue.shift(month=-1)` with `revenue` in the signature. A dimension helper called on `x` itself (`x.children("region")`) moves to the item it serves in that formula. If a formula uses a helper only on `x` and reads no item, stop and bring it back as an open question. Do not invent an API.

**Test scenarios:**
- `lambda x: x["a"]` fails at definition with a message that shows the signature form.
- The migrated suite passes with the subset check on.

**Verification:** No `lambda x` remains in the repo outside `CHANGELOG.md` history entries.

---

## Scope Boundaries

- The persistent store's incremental edges (`src/tracemodel/store/calc.py`). It runs formulas through the same compiler and picks up the new form, but it keeps its own invalidation.
- Real Polars expressions as a second front end (see origin).
- Hierarchy rollups and pre-aggregated facts (see origin).
- Compatibility with saved models that use `x` (see origin).

### Deferred to Follow-Up Work

- A second reserved name such as `dims` (see origin, deferred).
- Constraint forms beyond equality, such as ranges on dates (`d >= coords["start"]`), which would narrow invalidation for running totals.

---

## Risks & Dependencies

- **A helper used on `x` with no item read.** For example, a formula that returns `x.parent("region")` as a text value. The helpers live on item parameters, so this case has no home. Expect it to be rare. U5 stops and asks if it appears.
- **Lambda source availability.** The new form depends on `inspect`-based source, as `x` does. Lambdas typed at a plain prompt or built with `exec` already fail with a clear message, and that stays.
- **Superset failures in U3 are real findings.** If the subset check fails on an existing test, treat it as a lineage bug, not a flaky test.

---

## Sources & Research

- `src/tracemodel/cellfn.py`: `Bound`, `run`, `run_check`, `_function_source`
- `src/tracemodel/formula.py`: `Formula.of`, `from_function`, `_Policy`, `_closure_values`
- `src/tracemodel/deps.py`: the `_Walk` evaluator for `x` reads
- `src/tracemodel/model.py`: `add_dimension`, `add_coords` (calls `_changed`), `set_value`, `_value_changed`, `_calculate`, `Transaction.commit`
- `src/tracemodel/dates.py`: today's pandas-style `.dt` accessor for date values, which formulas in the new form replace with `datetime.date`
- Spike: read patterns extracted from the `paid` formula identify `paid[supplier1]` for a new `amount[date3, supplier1]` cell.
