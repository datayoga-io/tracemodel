# Transactions and recording

## Transactions

Filling in a model takes many calls, and some states in between aren't valid yet: a cell
formula can read a cell that, for now, reads it back. Group the calls in a transaction:

```python
with model.transaction():
    for year in ["FY2026", "FY2027"]:
        model.set_value("fee", coords={"contract": "C-101", "year": year},
                        value=lambda fee: fee.lag("year") * 1.05, source=MSA)
# committed here
```

- Checks that need the whole picture (circular formulas) run once, at commit.
- If the commit fails, or an exception leaves the block, every change made inside it is undone:
  values, items, labels and checks.
- Reads inside the transaction (`get`, `table`, `check`) see the changes so far; reading a cell
  that loops for now raises `DefinitionError`.
- Without `with`: `tx = model.transaction()`, then `tx.commit()` or `tx.rollback()`. One
  transaction at a time.

## Recalculation

Calculated cells are cached, so a long chain of formulas (years of monthly periods, each
reading the one before) is calculated once per cell. As a spreadsheet does, the model records
which cells each formula read; a new value for a cell recalculates only the cells that read it,
directly or through other formulas, and `check()` re-runs only the runs that read those.

A new cell has no readers yet: a loop over `amount.items()` goes only through the lines entered.
For formulas that name their inputs, the model finds the cells a new line reaches from their
read patterns (see [Lineage](tracing.md#lineage-of-formulas-that-name-their-inputs)), without
going through any cells:

```python
model.add_item("paid", ("supplier",), formula=lambda amount, coords: sum(
    v for (d, s), v in amount.items() if s == coords["supplier"]))
model.get("paid", supplier="supplier1"), model.get("paid", supplier="supplier2")
with model.transaction():
    model.set_value("amount", {"purchase_date": "2026-03-14", "supplier": "supplier1"}, 50)
# paid[supplier1] is recalculated here, once; paid[supplier2] is not
```

- A new line, a cleared one, or a new label of an open dimension reaches only the cells whose
  read patterns can read it, and what reads those. A new supplier reaches `total =
  sum(v for _, v in paid.items())` through `paid`'s new cell; a formula that goes through a
  dimension's labels (`len(paid.labels("supplier"))`) is reached by any new label of it.
- At commit, a transaction recalculates the cells its changes reached that had been calculated,
  each once, what they read first. A cell nobody has read stays uncalculated until it is read.
  Outside a transaction a change only forgets; the next read recalculates. Check runs are
  forgotten the same way and re-run by the next `check()`.
- A formula of `x`, whose reads aren't known from patterns, is recalculated whole when a line
  is entered or cleared, and a new label of an open dimension recalculates everything while the
  model has one. So is an opaque read (see `tm.LineageWarning`): every cell of its item.
- A loop over `amount.items()` goes only through the lines its patterns can reach (the supplier's
  lines, for `paid`), so `paid` for every supplier takes one pass over the lines, not one per
  supplier.

Changing a definition (an item, a check, a closed dimension's labels) recalculates everything.
The values a formula uses from where it was written are copied when it is added, so changing
them later doesn't change the formula.

## Recording changes

Every verb that changes a model records one `tm.Op` while the model is recording: what changed
(`kind`, e.g. `"value.set"` or `"item.remove"`), the object (`key`), and the object before and
after (`old`, `new`) as plain data. A verb made of others records theirs first: `remove_item`
records a `value.clear` per value, then `item.remove`. A refused verb, or a transaction that
rolls back, records nothing.

```python
with model.recording() as ops:
    model.set_value("price", {"term": "T1"}, 10, SRC)
tm.ops.replay(other, ops)                       # the same changes, checked by the same verbs
for op in reversed(ops):
    tm.ops.apply(model, tm.ops.invert(op))      # undone
json.dumps([op.to_data() for op in ops])        # ops are plain data; tm.Op.from_data reads one back
```

Versioning stores these ops in its log.
