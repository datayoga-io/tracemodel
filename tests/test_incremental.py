"""A new value recalculates only the cells its readers' read patterns reach; a transaction recalculates them at commit."""

import os
import time
from collections import Counter
from datetime import date, timedelta

import pytest

import tracemodel as tm
import tracemodel.formula as formula_module
import tracemodel.model as model_module
from tracemodel import cellfn

PAID = lambda amount, coords: sum(v for (d, s), v in amount.items() if s == coords["supplier"])
BY_MONTH = lambda amount, coords: sum(v for (d, s), v in amount.items() if d.replace(day=1) == coords["month"])
TOTAL = lambda paid: sum(v for _, v in paid.items())


@pytest.fixture
def runs(monkeypatch):
    """How many times each formula cell ran: {(item, labels): count}."""
    counted = Counter()
    real = model_module.run

    def counting(formula, model, item, full, reads):
        counted[(item.name, tuple(full.values()))] += 1
        return real(formula, model, item, full, reads)

    monkeypatch.setattr(model_module, "run", counting)
    return counted


@pytest.fixture
def m():
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_dimension("purchase_date", open=True, dtype="date")
    m.add_item("amount", ("purchase_date", "supplier"))
    m.add_item("paid", ("supplier",), formula=PAID)
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    m.set_value("amount", {"purchase_date": "2026-02-10", "supplier": "supplier2"}, 200)
    return m


def line(m, when, supplier, value):
    m.set_value("amount", {"purchase_date": when, "supplier": supplier}, value)


def paid(m, supplier):
    return m.get("paid", supplier=supplier)


# == AE1: a new line reaches its supplier's paid cell, once, at commit ========

def test_a_new_line_recalculates_only_its_suppliers_paid_cell_once_at_commit(m, runs):   # AE1, R14, R15
    assert (paid(m, "supplier1"), paid(m, "supplier2")) == (100, 200)
    runs.clear()
    with m.transaction():
        line(m, "2026-03-14", "supplier1", 50)
        assert not runs                       # nothing runs before commit
    assert runs == {("paid", ("supplier1",)): 1}
    assert (paid(m, "supplier1"), paid(m, "supplier2")) == (150, 200)
    assert runs == {("paid", ("supplier1",)): 1}   # both were ready: reading them ran nothing


def test_a_chain_is_recalculated_once_each_at_commit(m, runs):
    m.add_item("total", (), formula=TOTAL)
    assert m.get("total") == 300
    runs.clear()
    with m.transaction():
        line(m, "2026-03-14", "supplier1", 50)
    assert runs == {("paid", ("supplier1",)): 1, ("total", ()): 1}
    assert m.get("total") == 350
    assert runs == {("paid", ("supplier1",)): 1, ("total", ()): 1}


def test_a_dirty_cell_never_read_stays_lazy(m, runs):
    assert paid(m, "supplier2") == 200       # paid[supplier1] never read
    runs.clear()
    with m.transaction():
        line(m, "2026-03-14", "supplier1", 50)
    assert not runs
    assert paid(m, "supplier1") == 150
    assert runs == {("paid", ("supplier1",)): 1}


def test_outside_a_transaction_the_next_read_recalculates(m, runs):
    paid(m, "supplier1"), paid(m, "supplier2")
    runs.clear()
    line(m, "2026-03-14", "supplier1", 50)
    assert not runs
    assert (paid(m, "supplier1"), paid(m, "supplier2")) == (150, 200)
    assert runs == {("paid", ("supplier1",)): 1}


def test_a_new_supplier_reaches_the_total_through_its_new_paid_cell(m, runs):
    m.add_item("total", (), formula=TOTAL)
    paid(m, "supplier1"), paid(m, "supplier2"), m.get("total")
    runs.clear()
    with m.transaction():
        line(m, "2026-03-14", "supplier3", 25)
    assert runs == {("total", ()): 1, ("paid", ("supplier3",)): 1}
    assert m.get("total") == 325 and paid(m, "supplier3") == 25


def test_a_rolled_back_transaction_recalculates_nothing_and_values_are_as_before(m, runs):
    paid(m, "supplier1"), paid(m, "supplier2")
    runs.clear()
    tx = m.transaction()
    line(m, "2026-03-14", "supplier1", 50)
    tx.rollback()
    assert not runs
    assert (paid(m, "supplier1"), paid(m, "supplier2")) == (100, 200)
    assert m.dimensions["purchase_date"].coords == ("2026-01-05", "2026-02-10")


def test_a_changed_value_keeps_the_recorded_reads_path(m, runs):
    paid(m, "supplier1"), paid(m, "supplier2")
    runs.clear()
    with m.transaction():
        line(m, "2026-01-05", "supplier1", 120)
    assert runs == {("paid", ("supplier1",)): 1}
    assert paid(m, "supplier1") == 120


def test_a_cleared_line_reaches_a_formula_that_counts_lines(m, runs):
    m.add_item("lines", ("supplier",), formula=lambda amount, coords: len(
        [1 for (d, s), _ in amount.items() if s == coords["supplier"]]))
    line(m, "2026-03-14", "supplier1", 50)
    assert (m.get("lines", supplier="supplier1"), m.get("lines", supplier="supplier2")) == (2, 1)
    runs.clear()
    m.clear_value("amount", {"purchase_date": "2026-03-14", "supplier": "supplier1"})
    assert (m.get("lines", supplier="supplier1"), m.get("lines", supplier="supplier2")) == (1, 1)
    assert runs == {("lines", ("supplier1",)): 1}


def test_a_formula_that_lists_an_open_dimensions_labels_sees_a_new_one(m):
    m.add_item("suppliers", (), formula=lambda paid: len(paid.labels("supplier")))
    assert m.get("suppliers") == 2
    line(m, "2026-03-14", "supplier3", 25)
    assert m.get("suppliers") == 3


# == fallbacks ===============================================================

def test_a_reader_of_a_fixed_label_beside_it_leaves_the_other_readers_alone(m, runs):
    """Formerly a lambda of x here forgot everything on a new label; every formula now has read patterns."""
    m.add_item("first", ("supplier",), formula=lambda amount: amount.sel(purchase_date="2026-01-05"))
    assert m.get("first", supplier="supplier1") == 100
    paid(m, "supplier1"), paid(m, "supplier2")
    runs.clear()
    with m.transaction():
        line(m, "2026-03-14", "supplier3", 25)            # a new label: only what reads it is forgotten
    assert not runs
    assert (paid(m, "supplier1"), paid(m, "supplier2"), paid(m, "supplier3")) == (100, 200, 25)
    assert runs[("paid", ("supplier2",))] == 0
    line(m, "2026-01-05", "supplier3", 10)               # labels it has: the reader of that label sees it
    assert m.get("first", supplier="supplier3") == 10
    assert (paid(m, "supplier2"), paid(m, "supplier3")) == (200, 35)


def test_an_opaque_reader_is_recalculated_whole_and_stays_right(m, runs):
    with pytest.warns(tm.LineageWarning):
        m.add_item("paid_too", ("supplier",), formula=lambda amount, coords: sum(
            v for a in [amount] for (d, s), v in a.items() if s == coords["supplier"]))
    assert [m.get("paid_too", supplier=s) for s in ("supplier1", "supplier2")] == [100, 200]
    paid(m, "supplier1"), paid(m, "supplier2")
    runs.clear()
    with m.transaction():
        line(m, "2026-03-14", "supplier1", 50)
    assert runs == {("paid", ("supplier1",)): 1, ("paid_too", ("supplier1",)): 1, ("paid_too", ("supplier2",)): 1}
    assert [m.get("paid_too", supplier=s) for s in ("supplier1", "supplier2")] == [150, 200]


# == AE4: a dated line reaches its month =====================================

def test_a_march_line_recalculates_only_march(runs):                          # AE4
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_dimension("purchase_date", open=True, dtype="date")
    m.add_dimension("month", ["2026-01-01", "2026-02-01", "2026-03-01", "2026-04-01"], dtype="date")
    m.add_item("amount", ("purchase_date", "supplier"))
    m.add_item("paid_by_month", ("month",), formula=BY_MONTH)
    line(m, "2026-01-05", "supplier1", 100)
    line(m, "2026-02-10", "supplier2", 200)
    line(m, "2026-03-02", "supplier2", 30)
    months = ("2026-01-01", "2026-02-01", "2026-03-01", "2026-04-01")
    assert [m.get("paid_by_month", month=mo) for mo in months] == [100, 200, 30, 0]
    runs.clear()
    with m.transaction():
        line(m, date(2026, 3, 14), "supplier1", 50)
    assert runs == {("paid_by_month", ("2026-03-01",)): 1}
    assert [m.get("paid_by_month", month=mo) for mo in months] == [100, 200, 80, 0]


# == checks ==================================================================

def test_a_check_run_that_reads_the_new_line_runs_again_and_the_others_keep_their_result(m):
    m.add_check("CAP", lambda amount, coords: sum(v for (d, s), v in amount.items() if s == coords["supplier"]) <= 250,
                {"supplier": tm.ANY})
    assert m.check().ok
    kept = m.run_check("CAP", {"supplier": "supplier2"})
    line(m, "2026-03-14", "supplier1", 160)
    assert not m.run_check("CAP", {"supplier": "supplier1"}).passed
    assert m.run_check("CAP", {"supplier": "supplier2"}) is kept
    assert not m.check().ok


def test_a_check_over_a_new_label_runs_for_it(m):
    m.add_check("POSITIVE", lambda paid: paid >= 0, {"supplier": tm.ANY})
    assert m.check().ok
    line(m, "2026-03-14", "supplier3", -5)
    assert [r.at for r in m.check().failures] == [{"supplier": "supplier3"}]


# == scale ===================================================================

def test_one_new_fact_among_ten_thousand_recalculates_one_paid_cell(runs):
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_dimension("purchase_date", open=True, dtype="date")
    m.add_item("amount", ("purchase_date", "supplier"))
    m.add_item("paid", ("supplier",), formula=PAID)
    suppliers = [f"supplier{i}" for i in range(100)]
    with m.transaction():
        for day in range(100):
            for s in suppliers:
                line(m, date(2026, 1, 1) + timedelta(days=day), s, 1)
    assert [paid(m, s) for s in suppliers] == [100] * 100
    runs.clear()
    with m.transaction():
        line(m, date(2026, 1, 1) + timedelta(days=200), "supplier7", 5)
    assert runs == {("paid", ("supplier7",)): 1}
    assert paid(m, "supplier7") == 105


MILLION = os.environ.get("TRACEMODEL_MILLION") == "1"   # the full million lines: about 15 s


def big(n: int, suppliers: int = 100) -> tm.Model:
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_dimension("purchase_date", open=True, dtype="date")
    m.add_item("amount", ("purchase_date", "supplier"))
    days = [(date(2020, 1, 1) + timedelta(days=i)).isoformat() for i in range(n // suppliers)]
    names = [f"supplier{i}" for i in range(suppliers)]
    m.add_coords("purchase_date", days)
    m.add_coords("supplier", names)
    m.seed(entered=[("amount", {"purchase_date": d, "supplier": s}, 1) for d in days for s in names])
    m.add_item("paid", ("supplier",), formula=PAID)
    return m


@pytest.mark.parametrize("n", [1_000_000 if MILLION else 100_000])
def test_paid_over_a_million_lines_stays_within_the_budget(n, runs):
    m = big(n)
    started = time.perf_counter()
    assert [paid(m, f"supplier{i}") for i in range(100)] == [n // 100] * 100
    first = time.perf_counter() - started
    runs.clear()
    started = time.perf_counter()
    with m.transaction():
        line(m, "2099-01-01", "supplier3", 1)
    one = time.perf_counter() - started
    assert runs == {("paid", ("supplier3",)): 1}
    assert paid(m, "supplier3") == n // 100 + 1
    print(f"\n{n:,} lines: every paid cell {first:.2f}s; one new line, recalculated at commit {one:.3f}s")


def test_a_pass_over_the_lines_doesnt_spend_the_budget_and_other_work_does(monkeypatch):
    monkeypatch.setattr(formula_module, "MAX_STEPS", 10_000)        # 20,000 lines, twice the budget
    m = big(20_000)
    m.add_item("total", (), formula=lambda amount: sum(v for _, v in amount.items()))
    m.add_item("mean", (), formula=lambda amount: sum(v for _, v in amount.items()) / len(
        [1 for (d, s), _ in amount.items()]))
    m.add_item("busy", (), formula=lambda amount: len(amount.items()) + sum(1 for i in range(20_000) for j in range(10)))
    assert (m.get("total"), m.get("mean")) == (20_000, 1)
    with pytest.raises(tm.DefinitionError, match="steps"):
        m.get("busy")


def test_the_rows_a_formula_goes_through_are_only_those_its_slices_reach(monkeypatch):
    monkeypatch.setattr(cellfn, "CHECKED_ROWS", 0)                 # narrow even a small item
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_dimension("purchase_date", open=True, dtype="date")
    m.add_dimension("region", ["north", "south"])
    m.add_dimension("month", ["2026-01-01", "2026-02-01", "2026-03-01"], dtype="date")
    m.add_item("amount", ("purchase_date", "supplier", "region"))
    facts = [("2026-01-05", "supplier1", "north", 10), ("2026-01-05", "supplier1", "south", 20),
             ("2026-02-10", "supplier2", "north", 40), ("2026-02-10", "supplier2", "south", 80),
             ("2026-03-14", "supplier1", "north", 160), ("2026-03-14", "supplier1", "south", 320)]
    for d, s, r, v in facts:
        m.set_value("amount", {"purchase_date": d, "supplier": s, "region": r}, v)
    m.add_item("paid", ("supplier", "region"), formula=lambda amount, coords: sum(
        v for (d, s, r), v in amount.items() if s == coords["supplier"] and r == coords["region"]))
    m.add_item("by_month", ("month",), formula=lambda amount, coords: sum(
        v for (d, s, r), v in amount.items() if d.replace(day=1) == coords["month"]))
    m.add_item("south", ("supplier",), formula=lambda amount, coords: sum(
        v for (d, s, r), v in amount.items() if s == coords["supplier"]) - sum(
        v for (d, s, r), v in amount.items() if r == "north" and s == coords["supplier"]))
    m.add_item("north", ("supplier",), formula=lambda amount, coords: sum(
        v for (d, s), v in amount.sel(region="north").items() if s == coords["supplier"]))
    m.add_item("lines", ("supplier",), formula=lambda amount, coords: len(
        [d for (d, s, r), _ in amount.items() if s == coords["supplier"]]))
    for s in ("supplier1", "supplier2"):
        mine = [f for f in facts if f[1] == s]
        for r in ("north", "south"):
            assert m.get("paid", supplier=s, region=r) == sum(f[3] for f in mine if f[2] == r)
        assert m.get("south", supplier=s) == sum(f[3] for f in mine if f[2] == "south")
        assert m.get("north", supplier=s) == sum(f[3] for f in mine if f[2] == "north")
        assert m.get("lines", supplier=s) == len(mine)
    assert [m.get("by_month", month=mo) for mo in ("2026-01-01", "2026-02-01", "2026-03-01")] == [30, 120, 480]
    m.set_value("amount", {"purchase_date": "2026-03-20", "supplier": "supplier2", "region": "south"}, 1)
    m.set_value("amount", {"purchase_date": "2026-03-20", "supplier": "supplier2", "region": "north"}, 2)
    assert (m.get("paid", supplier="supplier2", region="south"), m.get("lines", supplier="supplier2")) == (81, 4)
    assert m.get("by_month", month="2026-03-01") == 483


def test_a_formula_that_runs_away_is_still_stopped(m):
    m.add_item("busy", ("supplier",), formula=lambda amount, coords: len(amount.items()) + sum(
        1 for i in range(100_000) for j in range(100_000)))
    with pytest.raises(tm.DefinitionError, match="steps"):
        m.get("busy", supplier="supplier1")


def test_a_loop_over_the_lines_inside_a_loop_over_them_is_stopped(m):
    days = [date(2026, 1, 1) + timedelta(days=day) for day in range(1100)]   # 1,100 x 1,100 steps: over the budget
    m.add_coords("purchase_date", days)
    with m.transaction():
        for day in days:
            line(m, day, "supplier1", 1)
    m.add_item("pairs", ("supplier",), formula=lambda amount, coords: sum(
        1 for _, v in amount.items() for _, w in amount.items()))
    with pytest.raises(tm.DefinitionError, match="steps"):
        m.get("pairs", supplier="supplier1")


# == display =================================================================

def test_repr_shows_an_open_dimension_with_no_labels():
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    assert "supplier" in repr(m)
