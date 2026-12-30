# Formulas

## Formulas

An item with `formula=` is calculated, not entered. A formula is a lambda that names the items
it reads: each parameter is that item, seen from the cell being calculated. It runs once per cell
with numbers, so any Python expression works: `max`, `min`, `if`/`else`, `math`. Use it for
numbers the source doesn't report, such as ratios, growth or recomputed figures:

```python
model.add_item("avg_revenue_per_store", dims=("period",), attrs=USD_K,
               formula=lambda revenue, stores: revenue.sel(region="/") / stores)

FLOOR = 25_000                                   # minimum cash
model.add_item("cash", dims=("period",), attrs=USD_K)
model.add_item("revolver_draw", dims=("period",), attrs=USD_K,
               formula=lambda cash: max(0, FLOOR - cash))
# cash 40,000 → draw 0;  cash 18,000 → draw 7,000
```

A cell is either **entered** with `set_value` (the last write wins) or **calculated** by its
item's formula. An entered cell overrides the formula for that one cell, with a source, as in
Anaplan; the entry has `overrides_formula=True`.

| In the lambda | Reads |
| --- | --- |
| `cash` | item `cash` at this cell's labels |
| `cash.sel(region="/north")` | `cash` with a label fixed |
| `cash.lag("period")`, `cash.shift(period=-1)` | `cash` one period earlier (name the item itself to read its own earlier cells) |
| `coords` | this cell's labels, e.g. `{"period": "Q2"}` |
| `cash.attrs("period")` | the attrs of this cell's period label, e.g. `{"kind": "forecast"}` |
| `cash.children("region")`, `cash.parent("region")`, `cash.labels("line")` | labels from the dimensions (see Totals across a dimension, and Rollups in [Data quality](checks.md)) |
| `payment.labels("day", start, end)` | the dates from `start` to `end`, both included, of an unbounded dimension (see Open and date dimensions in [Model](model.md)) |
| `cash.labels("line", type="fixed")` | only the labels whose attrs equal every value given, in the dimension's order; an attr no label has is an error |
| `cash.period`, `cash.periods["month"]` | the cell's period, with its dates (see Time dimensions) |
| `cash.is_nil()` | whether the cell read was entered as `tm.NIL` |
| `start.dt.month`, `.dt.to_period("M")` | fields of a date cell (see Dates) |

A formula that reads no item names only `coords`: `lambda coords: 1 if coords["period"] == "Q1" else 0`.

**One formula for many lines.** When an item spans lines that each need their own formula (a
balance sheet over a `bs_line` hierarchy), give the item one lambda that picks by label.
Entered actuals still win; returning `None` leaves a cell missing:

```python
model.add_item("balance_sheet", dims=("bs_line", "period"),
    formula=lambda balance_sheet, sales, dso, cogs, dio, coords:
    None if balance_sheet.attrs("period").get("kind") != "forecast"
    else sales * dso / 365 if coords["bs_line"] == "/current/receivables"
    else cogs * dio / 365 if coords["bs_line"] == "/current/inventory"
    else balance_sheet.sel(bs_line="/current/receivables") + balance_sheet.sel(bs_line="/current/inventory")
    if coords["bs_line"] == "/current"
    else None)
```

Forecast periods added later with `add_coords` are calculated too. The `/current` line reads
two lines of the item itself, and that is not circular: a branch on `coords` is weighed at each
cell, so `/current/receivables` doesn't count as reading itself (see Branches on the cell's
labels in [Tracing](tracing.md)).

- Inputs behave as their values: numbers, or dates for date items. A cell that
  isn't entered makes the whole cell missing; a division by zero too.
- A formula is checked when it is added: an unknown item or label, a dim left open, or a cell
  that would depend on itself raises `DefinitionError`. Both arms of an `if`/`else` on a value
  count, since either may run; a branch on `coords` alone counts only the arm each cell takes.
  So does what no value could make work: `.period` on a cell with no time dim or with two,
  `.periods["quarter"]` on a cell without that time dim, a name that what it is used on doesn't
  have (`.labels("line").sum()`, `.period.frobnicate`, `.attrs("month").frobnicate()`), `%` on a
  period's label, and loops over constants that surely run in full and take more than the step
  budget (`sum(1 for a in range(1_000) for b in range(1_000))`). Inside a transaction these are
  checked at commit, so a formula may read an item added later in it.
- A formula is its source text: the lambda's source is read when it is added, and that text is
  what runs, is shown (`print(model)` shows `max(0, FLOOR - cash)`) and is saved. The
  lambda itself is never called. Pass the text instead when there is no source file to read
  (a lambda typed at a plain `python` prompt): `formula="lambda cash: max(0, 25_000 - cash)"`.
- The names it uses from where it is written (`FLOOR`) are copied as data: numbers, strings,
  lists and dicts of them, and dates. A closure over the model or its cells raises, saying to
  name the item as an input instead. See What a formula may use.

**Totals across a dimension.** A cell has no `.sum()`, `.values()` or `.mean()`. To total across a
dimension, sum over its labels with a comprehension:

```python
model.add_item("total_spend", dims=("month",), dtype=float,
    formula=lambda spend: sum(spend.sel(line=c) for c in spend.labels("line")))
```

For a hierarchy, sum a label's children instead: `sum(spend.sel(line=c) for c in spend.children("line"))`.
To total only some labels, filter them by their attrs: `spend.labels("line", type="fixed")`.
Either reads one cell per label, so a total over a large dimension reads that many cells each time it is calculated.

**Projections: reading the item's own earlier cells.** Pass the formula as a function of the
item's cells. Entered actuals win; the later periods are calculated, each from the one before:

```python
model.add_dimension("year", ["FY2024", "FY2025", "FY2026", "FY2027"])
model.add_item("sales", dims=("year",), attrs=USD_K,
               formula=lambda sales: sales.lag("year") * 1.03)      # 3% growth
model.set_value("sales", coords={"year": "FY2024"}, value=4_800, source=SRC)
model.set_value("sales", coords={"year": "FY2025"}, value=5_100, source=SRC)
model.table("sales")
# year       value
# FY2024     4,800      entered
# FY2025     5,100      entered
# FY2026     5,253      = 5,100 × 1.03
# FY2027  5,410.59      = 5,253 × 1.03
```

**Opening balances.** A balance that rolls forward has one number from outside the model: the
balance before the first period. It's a single value, not a column, so it needs no extra period.
Give the beginning line a formula that reads the previous period's ending, and enter the first
period's beginning; entered cells win over the formula:

```python
model.add_dimension("period", ["FY2024", "FY2025", "FY2026"])
model.add_item("cash_end", dims=("period",), attrs=USD_K,
               formula=lambda cash_begin, cash_flow: cash_begin + cash_flow)
model.add_item("cash_begin", dims=("period",), attrs=USD_K,
               formula=lambda cash_end: cash_end.lag("period"))
model.add_item("cash_flow", dims=("period",), attrs=USD_K)
model.set_value("cash_begin", coords={"period": "FY2024"}, value=29_943, source=SRC)  # the opening balance
# cash_begin  FY2024 29,943 entered;  FY2025, FY2026 = cash_end one period earlier
```

When the source reports every period's beginning balance (a cash flow statement does), they are
inputs: enter each one, with no formula, and check that it ties to the previous ending from the
second period on (`coords={"period": PERIODS[1:]}`). The first period's beginning ties to
nothing in the model; that is expected. When several items read the opening balance, make it
an item with no dims (`dims=()`), entered once.

**A formula for one cell.** `set_value` also takes a lambda, or its text, as the value: that cell is calculated by its own formula, sourced like any value. Use it
when one cell follows different terms, such as a contract with its own escalator:

```python
model.add_dimension("contract", ["C-101", "C-104"])
model.add_item("fee", dims=("contract", "year"), attrs=USD_K,
               formula=lambda fee: fee.lag("year") * 1.02)          # the standard 2% escalator
for c in ["C-101", "C-104"]:
    model.set_value("fee", coords={"contract": c, "year": "FY2024"}, value=100, source=SRC)
MSA = {"document": "MSA C-104", "url": "https://example.com/msa-c104.pdf", "section": "4.2"}
model.set_value("fee", coords={"contract": "C-104", "year": "FY2026"},
                value=lambda fee: fee.lag("year") * 1.10, source=MSA)   # a 10% step-up in FY2026
model.table("fee")
# contract  year       value
# C-101     FY2026    104.04      the item's 2%
# C-104     FY2026     112.2      = 102 × 1.10, this cell's formula
# C-104     FY2027   114.444      = 112.2 × 1.02, back on the item's 2%
# ...
```

When only the terms differ (rate, start year), prefer entering the terms as items of their
own under one item formula; a cell formula is for a cell whose formula really is different.

- A formula may leave open only dims the item has; fix the rest with `.sel()`.
- On an `int` item, a formula's result must be a whole number (float noise such as
  `9.999999999999998` is rounded); otherwise reading the cell raises `DefinitionError`. Round in
  the formula: `formula=lambda buyback, price: round(buyback / price)`.
- A formula that would make a cell depend on itself is rejected when it is added, e.g.
  `lambda sales: sales.lag("year") + sales.lead("year")` (`DefinitionError: circular formula: ...`).
- A cell is missing when any cell its formula reads is missing; the first period of a lag
  has nothing before it, so enter it.
- Checks read calculated cells like any other; `explain()` lists the cells each formula read,
  back to the entered ones.
- `entry()` shows a cell formula as `= fee.lag('year') * 1.1`; the values file saves it as
  `"formula": "lambda fee: fee.lag('year') * 1.1"` instead of `"value"`.

A number the source reports is an input, even when it equals other numbers' arithmetic (a
subtotal, gross margin on the income statement): enter it with its source and add a check
for the arithmetic. A formula on it would hide the reported number.

## Inputs and `coords`

Each parameter of a formula is an item, an alias, or `coords`, and is resolved when the formula
is added: a name that is none of them raises `DefinitionError`, listing the items. Items, checks
and cell formulas all take this form.

```python
model.add_item("margin", dims=("month",), formula=lambda revenue, cost: revenue - cost)
model.add_item("growth", dims=("month",), formula=lambda revenue: revenue - revenue.lag("month"))
```

**An input is the item, seen from the cell being calculated.** Used as a value, `revenue` is the
`revenue` cell at this cell's labels. It has the helpers `.shift(month=-1)`, `.lag(dim, n)`,
`.lead(dim, n)`, `.sel(region="EU")`, `.labels(dim, **attrs)`, `.children(dim)`, `.parent(dim)`,
`.attrs(dim)`, `.period`, `.periods`, `.is_nil()`, `.dt` and `.str`. Labels from `.labels()` on a
date dimension are dates.

**It reads other cells as a `dict` does:**

| In the lambda | Reads |
| --- | --- |
| `amount[d, s]` | the cell at one label per dim, in the item's dim order; a date dimension's label may be a `datetime.date` |
| `price[coords["product"]]` | a one-dim item takes the label alone, or a 1-tuple: `price[(p,)]` |
| `amount.get((d, s), 0)` | the cell's value, or the default when it has none |
| `amount.items()` | `((label, ...), value)` for each cell: every combination of labels along closed dims, and only the entered cells along open ones |

`amount[...]` on a cell of an open item that has not been entered raises `KeyError`, naming the
cell; on a closed item the cell is missing, as when the input is used as a value. A value from `items()` is read only when
the formula uses it, so a row an `if` leaves out on its labels is not read. An item with a
formula of its own goes through every combination, open dims included.

**`coords`** is the labels of the cell being calculated (of the run, in a check), read-only:
`coords["month"]`, `coords.get("region")`. A date dimension's label is a `datetime.date`, so
`.year`, `.month`, `.day` and `.replace(day=1)` work on it. A time dimension's label is text that is also
its period (`coords["month"].days`, `.start_time`, `.overlap(start, end)`, `d in coords["month"]`); other
labels are text.

A total over the entered facts, and one bucketed by month:

```python
model.add_dimension("supplier", open=True)
model.add_dimension("purchase_date", open=True, dtype="date")
model.add_dimension("month", ["2026-01-01", "2026-02-01", "2026-03-01"], dtype="date")
model.add_item("amount", dims=("purchase_date", "supplier"))
model.add_item("paid", dims=("supplier",),
    formula=lambda amount, coords: sum(v for (d, s), v in amount.items() if s == coords["supplier"]))
model.add_item("paid_by_month", dims=("month",),
    formula=lambda amount, coords: sum(v for (d, s), v in amount.items() if d.replace(day=1) == coords["month"]))
model.add_check("PAID", lambda paid: all(v >= 0 for _, v in paid.items()))
```

**Aliases.** `add_item(..., aliases={"sales": "net_sales"})` lets that item's formulas, and its
cell formulas, name `net_sales` as `sales`, as SQL's `AS` does: `lambda sales, cost: sales - cost`.
Aliases are saved with the item; precedents and dependents name the item, not the alias.

- A formula whose one parameter is `x`, reading items as `x["revenue"]` (the form of earlier
  versions), is refused with the form to write: `formulas name their inputs: lambda revenue, cost:
  revenue - cost`. A saved model, values file or log with one gives the same error when loaded; it
  adds the rewritten formula when it can tell (`; write lambda revenue, cost: revenue - cost`).
  An item named `x` is still read by name beside other inputs, or through an alias.

## How a formula finds the cell it reads

A formula never says *which* cell of an input it wants. It names the item, and the model picks the
cell by the **dimensions the two share**: same dimension name, same label. The same rule as a
join on a shared key in SQL, or a spreadsheet formula in row 2 reading the other columns of row 2.

Two contracts, each with a start date and a length in days; the last day is calculated:

```python
from datetime import timedelta

model.add_dimension("contract", ["A", "B"])
model.add_item("start", dims=("contract",), dtype="date")
model.add_item("duration_days", dims=("contract",), dtype=float)
model.add_item("end", dims=("contract",), dtype="date",
               formula=lambda start, duration_days: start + (duration_days - 1) * timedelta(days=1))
# entered: start A 2026-03-01, duration_days A 10;  start B 2026-03-05, duration_days B 5
```

`duration_days` holds one value per contract, like a table with a `contract` column and a value
column. `end` has the same `contract` key. Asking for `end` of contract A:

1. The model knows the cell: `{"contract": "A"}`.
2. For each parameter of the lambda it takes that item's cell at the same label of every shared
   dimension: `start` at `contract=A`, `duration_days` at `contract=A`.
3. It runs the lambda on those plain values: `2026-03-01 + 9 days` = `2026-03-10`.

Contract B runs the same lambda on B's cells and gets `2026-03-09`. The formula holds no contract
name; it means "the `duration_days` that goes with my own contract".

**An input with fewer dimensions than the cell is seen the same from every cell.** Add a daily
dimension and an item over both, and `start`, `duration_days` and `total` (none of which has a
`day`) are read at the cell's contract, and the day is ignored for them:

```python
model.add_dimension("day", days, dtype="date")          # a list of ISO dates
model.add_item("total", dims=("contract",), dtype=float)
model.add_item("payment", dims=("contract", "day"), dtype=float,
               formula=lambda total, duration_days, start, end, coords:
                   total / duration_days if start <= coords["day"] <= end else 0.0)
```

**An input with a dimension the cell lacks is refused when the formula is added.** The model has no
way to choose a label, so you must:

```text
item 'paid': formula: payment is open in day, which the item doesn't have;
add the dim to the item or fix it in the formula, e.g. payment.sel(day=...)
```

Fix it with `.sel(day=...)`, or total across the dimension with
`sum(payment.sel(day=d) for d in payment.labels("day"))`.

Related rules: a parameter that is not an item, alias or `coords` raises at definition and lists
the items (so a typo is caught); an input cell with no value makes the calculated cell raise
`MissingValue` naming it, so a missing `duration_days` is never read as 0.

## What a formula may use

A formula is checked against an allow-list when it is added or loaded, then compiled with
RestrictedPython, which routes every attribute, `[]` and loop through tracemodel's guards:

- **Expressions only**: arithmetic, comparisons, `and`/`or`/`not`, `a if c else b`, calls,
  `[]`, list, dict and set literals and comprehensions. No statements, `def`, nested `lambda`,
  `:=`, f-strings, `*args`/`**kwargs`, `&`/`|`/`~` or `%` formatting of text.
- **Names**: the lambda's parameters, comprehension variables, the values it was written with,
  and `abs`, `all`, `any`, `bool`, `dict`, `enumerate`, `float`, `int`, `len`, `list`, `max`, `min`,
  `range`, `reversed`, `round`, `sorted`, `sum`, `tuple`, `zip`, `date`, `datetime`, `timedelta`
  and `math` (its arithmetic functions and constants).
- **Attributes**: only those listed for each kind of object (inputs, `coords`, periods, dates,
  `.dt`, text, lists and dicts); never a name starting with `_`.
- **Size**: text, lists and `range` up to 100,000 items, whole numbers up to about 3,000 digits,
  a million loop steps per run; `9**9**9` or `[0] * 10**9` raise instead of hanging. A pass over
  an input's cells (`amount.items()`) is as long as the data the model holds, so the first four
  passes over each input in a run don't count against the million: `paid` over a million entered
  lines runs. A loop over the cells inside a loop over them, or other work, still counts. Loops
  over constants that are sure to run in full past the million are refused when the formula is
  added; one in a branch, under `any(...)`, or beside a pass over an input's cells fails when it
  runs.
