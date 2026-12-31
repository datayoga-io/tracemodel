# tracemodel

[![PyPI](https://img.shields.io/pypi/v/pytracemodel)](https://pypi.org/project/pytracemodel/)
[![Python](https://img.shields.io/pypi/pyversions/pytracemodel)](https://pypi.org/project/pytracemodel/)
[![License](https://img.shields.io/github/license/datayoga-io/tracemodel)](https://github.com/datayoga-io/tracemodel/blob/main/LICENSE)
[![Docs](https://img.shields.io/badge/docs-datayoga--io.github.io%2Ftracemodel-blue)](https://datayoga-io.github.io/tracemodel/)
[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/datayoga-io/tracemodel/blob/main/apple.ipynb)

tracemodel lets you build a financial model in Python in which every number has a fixed address,
a source you can open, and rules that check it. It also gives AI agents a fixed definition to fill: the agent
writes values, and the model keeps them consistent and checks them.

```bash
pip install pytracemodel     # Python 3.12 or later; add "[excel]" for model.to_excel
```

**In 30 seconds.** You declare the axes of the model (dimensions), what you measure (items), and enter the numbers
(values) with their source. A formula calculates the rest.

```python
import tracemodel as tm

model = tm.Model()
model.add_dimension("period", ["Q1", "Q2"])
model.add_dimension("region", ["north", "south"])

# Items: what we measure, and over which dimensions. profit is calculated, not entered.
model.add_item("revenue", dims=("region", "period"), dtype=float)
model.add_item("cost", dims=("region", "period"), dtype=float)
model.add_item("profit", dims=("region", "period"), dtype=float, formula=lambda revenue, cost: revenue - cost)

# Facts: each number is entered with where it came from.
source = {"document": "Q2 sales report", "page": 4}
facts = {("north", "Q1"): (700, 450), ("north", "Q2"): (760, 480),
         ("south", "Q1"): (500, 320), ("south", "Q2"): (545, 350)}
for (region, period), (revenue, cost) in facts.items():
    model.set_value("revenue", {"region": region, "period": period}, revenue, source)
    model.set_value("cost", {"region": region, "period": period}, cost, source)

# Read it back.
model.get("profit", region="north", period="Q2")             # 280, calculated from revenue and cost
model.entry("revenue", region="north", period="Q2").source   # {'document': 'Q2 sales report', 'page': 4}
model.table("profit")                                        # regions down, periods across:
# profit
# region   Q1   Q2
# north   250  280
# south   180  195
```

You can also declare rules the numbers must obey, such as "the total equals North + South". The model checks them and
shows which numbers broke a rule ([Data quality](https://datayoga-io.github.io/tracemodel/reference/checks/)). A complete model is built step by step in the
[Example](https://datayoga-io.github.io/tracemodel/example/), and Apple's FY2024–FY2025 10-K runs in
[Colab](https://colab.research.google.com/github/datayoga-io/tracemodel/blob/main/apple.ipynb).

**Facts that arrive one at a time.** When you don't know the labels in advance (payments, invoices, readings), declare the
dimension `open=True` and enter each fact with `set_value`: a new label is added as it arrives. Date labels are written as
`"YYYY-MM-DD"`. A formula totals them with `.items()`, which gives each entered fact as its labels (a tuple, in the order of the
item's `dims`) and its value, and a check can run over every label with `tm.ANY`. To total by month, declare the months you want
as date labels (the first of each month) and compare each fact's date with `d.replace(day=1)`; inside a formula a date is a
`datetime.date`, so `.year`, `.month` and `.replace(...)` work:

```python
model = tm.Model()
model.add_dimension("supplier", open=True)
model.add_dimension("paid_on", open=True, dtype="date")
model.add_item("amount", dims=("paid_on", "supplier"))
model.add_item("total_paid", dims=("supplier",),
               formula=lambda amount, coords: sum(v for (date, s), v in amount.items() if s == coords["supplier"]))
model.add_dimension("month", ["2026-01-01", "2026-02-01"], dtype="date")
model.add_item("paid_in_month", dims=("month",),
               formula=lambda amount, coords: sum(v for (date, s), v in amount.items() if date.replace(day=1) == coords["month"]))
model.add_check("NO_NEGATIVE", lambda amount: all(v >= 0 for _, v in amount.items()))     # one run over all payments

model.set_value("amount", {"paid_on": "2026-01-05", "supplier": "Acme"}, 100, {"document": "invoice 17"})
model.set_value("amount", {"paid_on": "2026-02-09", "supplier": "Acme"}, 70, {"document": "invoice 21"})
model.set_value("amount", {"paid_on": "2026-02-11", "supplier": "Bolt"}, 130, {"document": "invoice 22"})
model.get("total_paid", supplier="Acme")      # 170
model.get("paid_in_month", month="2026-02-01")   # 200
model.check()                                 # NO_NEGATIVE passes
```

A payment dated in a month you did not declare is in no month's total, so declare every month you report. To check each label on its own instead, name the dimensions in `coords`: `model.add_check("NO_NEGATIVE", lambda amount: amount >= 0,
coords={"paid_on": tm.ANY, "supplier": tm.ANY})` runs once per date and supplier, and a combination with no entered value is
reported as missing. More in [Formulas](https://datayoga-io.github.io/tracemodel/reference/formulas/).

For months, quarters or years, build the dimension with `tm.period_range("2026-01", "2026-06", freq="M")` rather than a list of dates: a label is then also its period, so a formula can prorate by days without any date arithmetic. `coords["month"].overlap(start, end)` is the share of the month (0 to 1) that falls between two dates, both included, so a monthly fee that starts mid-month is `fee * coords["month"].overlap(start, end)`. To spread a total over the days of the contract instead, use the days inside each month: `total * coords["month"].overlap(start, end) * coords["month"].days / ((end - start).days + 1)`. `.start_time` and `d in coords["month"]` work too. See [Time dimensions](https://datayoga-io.github.io/tracemodel/reference/values/).

For a schedule spread over days or months with no fixed end, declare the dimension `add_dimension("day", freq="D", unbounded=True)` (or `freq="M"`, `"Q"`, `"Y"`, or a 52/53-week `"Y-SEP-SAT-LAST"`): every date or period is a label, so any one can be read (`model.get("payment", day="2031-07-09")`) and there is no list to run off the end of. There is no list of its labels, so a formula goes through a range, `sum(payment.sel(day=d) for d in payment.labels("day", start, end))`, and a table of calculated cells over it refuses (read the ones you want one at a time). With months, `coords["month"].overlap(start, end)` is the share of the month between two dates. Labels are written `"2026-03"` (months), `"2026Q1"` (quarters) and `"2026"` (years); a range includes both ends, and `.sel(month=p)` keeps the cell's other dimensions (a contract, say). Check such a total against the figure it should reach. A date plus days in a formula is `start + (length - 1) * timedelta(days=1)`; a bare number of days is refused.

A value entered at the wrong coordinates is fixed with `model.move_value("amount", {...}, {...})`: it takes the source along and leaves no stale cell.

**Compared with Excel and pandas.**

| | Excel | pandas / xarray | tracemodel |
|---|---|---|---|
| Source on each number | no | no | yes: document, page, any keys |
| Formulas | per cell, can be overwritten with no trace | code, not stored with the data | per item or per cell, saved as text and traced |
| Checks that run on every period | manual | manual | declared once, run per label |
| Trace a number to its inputs | Trace Precedents | no | `precedents()`, `dependents()`, `explain()` |
| Version control and review | no | no | commits, branches, accept or reject per value |
| AI agent writes values | free-form | free-form | validated against a fixed definition |
| Output to Excel | — | yes | yes: `to_excel()` |

**Keeping models.** `tracemodel.store.open_store(path, write=True)` keeps named models in one file. A page of a large model is a
seek, a write recalculates only the cells it reaches, and a log lets you rebuild the file. See
[Saving and loading](https://datayoga-io.github.io/tracemodel/guide/saving/).

## Documentation

**[datayoga-io.github.io/tracemodel](https://datayoga-io.github.io/tracemodel/)**: [Concepts](https://datayoga-io.github.io/tracemodel/concepts/), [Example](https://datayoga-io.github.io/tracemodel/example/),
[Model reference](https://datayoga-io.github.io/tracemodel/reference/model/), [Data quality](https://datayoga-io.github.io/tracemodel/reference/checks/), [Formulas](https://datayoga-io.github.io/tracemodel/reference/formulas/),
[Dates, text and missing values](https://datayoga-io.github.io/tracemodel/reference/values/), [Tracing and errors](https://datayoga-io.github.io/tracemodel/reference/tracing/),
[Saving and loading](https://datayoga-io.github.io/tracemodel/guide/saving/), [Versions, branches and review](https://datayoga-io.github.io/tracemodel/guide/versions/),
[Working with AI agents](https://datayoga-io.github.io/tracemodel/agents/), [Changelog](https://datayoga-io.github.io/tracemodel/changelog/).

Contributing: [CONTRIBUTING.md](https://github.com/datayoga-io/tracemodel/blob/main/CONTRIBUTING.md). Licensed under [Apache 2.0](https://github.com/datayoga-io/tracemodel/blob/main/LICENSE).
