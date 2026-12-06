"""Static lineage: what a formula that names its inputs reads, from its source, before any cell exists."""

import time
import warnings
from datetime import date, timedelta

import pytest

import tracemodel as tm
from tracemodel import lineage
from tracemodel.lineage import (
    ANY,
    IDENTITY,
    Attr,
    Coord,
    EqualsConst,
    EqualsCoord,
    Opaque,
    Parent,
    Point,
    Slice,
    read_patterns,
    readers,
)

PAID = lambda amount, coords: sum(v for (d, s), v in amount.items() if s == coords["supplier"])
BY_MONTH = lambda amount, coords: sum(v for (d, s), v in amount.items() if d.replace(day=1) == coords["month"])


@pytest.fixture
def payments():
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_dimension("purchase_date", open=True, dtype="date")
    m.add_dimension("month", ["2026-01-01", "2026-02-01", "2026-03-01", "2026-04-01"], dtype="date")
    m.add_item("amount", ("purchase_date", "supplier"))
    return m


def patterns(m, name):
    item = m.items[name]
    return read_patterns(item.formula, m, item)


def key(m, name, **coords):
    return m._key(name, coords)[0]


# == patterns, before any cell exists ========================================

def test_paid_reads_a_slice_of_amount_with_no_amount_cell(payments):        # AE2
    payments.add_item("paid", ("supplier",), formula=PAID)
    assert patterns(payments, "paid") == [
        Slice("amount", {"purchase_date": ANY, "supplier": EqualsCoord("supplier", IDENTITY)})]
    payments.add_coords("supplier", ["supplier1"])
    (trace,) = payments.precedents("paid", supplier="supplier1")
    assert (trace.name, trace.kind, trace.coords, trace.where) == (
        "amount", "slice", {"supplier": "supplier1"}, {"purchase_date": "any"})
    assert str(trace) == "amount[supplier=supplier1, purchase_date: any]"


def test_a_slice_lists_the_cells_it_reads_when_deep(payments):
    payments.add_item("paid", ("supplier",), formula=PAID)
    payments.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    payments.set_value("amount", {"purchase_date": "2026-02-10", "supplier": "supplier2"}, 200)
    (trace,) = payments.precedents("paid", deep=True, supplier="supplier1")
    assert [(c.name, c.coords) for c in trace.children] == [
        ("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"})]
    assert payments.cell_reads("paid", supplier="supplier1") == [("amount", ("2026-01-05", "supplier1"))]


def test_readers_of_a_new_line_is_its_suppliers_paid_cell(payments):        # AE1, at the lineage level
    payments.add_item("paid", ("supplier",), formula=PAID)
    payments.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    payments.set_value("amount", {"purchase_date": "2026-02-10", "supplier": "supplier2"}, 200)
    payments.set_value("amount", {"purchase_date": "2026-03-14", "supplier": "supplier1"}, 50)
    (read,) = patterns(payments, "paid")
    new = key(payments, "amount", purchase_date="2026-03-14", supplier="supplier1")
    assert readers(read, payments.items["paid"], new, payments) == [{"supplier": "supplier1"}]
    assert [(t.name, t.coords) for t in payments.dependents("amount", purchase_date="2026-03-14", supplier="supplier1")] \
        == [("paid", {"supplier": "supplier1"})]


def test_readers_of_a_dated_line_is_its_month(payments):                    # AE4
    payments.add_item("paid_by_month", ("month",), formula=BY_MONTH)
    (read,) = patterns(payments, "paid_by_month")
    assert read.constraints["supplier"] is ANY
    assert isinstance(read.constraints["purchase_date"], EqualsCoord)
    assert read.constraints["purchase_date"].reader_dim == "month"
    payments.set_value("amount", {"purchase_date": date(2026, 3, 14), "supplier": "supplier1"}, 50)
    new = key(payments, "amount", purchase_date="2026-03-14", supplier="supplier1")
    assert readers(read, payments.items["paid_by_month"], new, payments) == [{"month": "2026-03-01"}]
    assert payments.get("paid_by_month", month="2026-03-01") == 50


def test_an_opaque_formula_warns_once_naming_both_items_and_reaches_every_cell(payments):   # AE3
    payments.add_coords("supplier", ["supplier1", "supplier2"])
    with pytest.warns(tm.LineageWarning, match=r"item 'paid'.*amount") as found:
        payments.add_item("paid", ("supplier",), formula=lambda amount, coords: sum(
            v for a in [amount] for (d, s), v in a.items() if s == coords["supplier"]))
    assert len(found) == 1
    assert Opaque("amount") in patterns(payments, "paid")
    payments.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    new = key(payments, "amount", purchase_date="2026-01-05", supplier="supplier1")
    assert readers(Opaque("amount"), payments.items["paid"], new, payments) == [
        {"supplier": "supplier1"}, {"supplier": "supplier2"}]
    assert payments.get("paid", supplier="supplier1") == 100


def test_a_readable_formula_doesnt_warn(payments):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        payments.add_item("paid", ("supplier",), formula=PAID)
        payments.add_item("rows", (), formula=lambda amount: len(amount.items()))
        payments.add_check("POSITIVE", lambda paid: all(v >= 0 for _, v in paid.items()))


def test_a_value_condition_keeps_the_label_constraint(payments):
    payments.add_item("big", ("supplier",), formula=lambda amount, coords: sum(
        v for (d, s), v in amount.items() if s == coords["supplier"] and v > 100))
    (read,) = patterns(payments, "big")
    assert read.constraints == {"purchase_date": ANY, "supplier": EqualsCoord("supplier", IDENTITY)}


def test_a_value_read_before_the_label_condition_widens_the_slice(payments):
    payments.add_item("big", ("supplier",), formula=lambda amount, coords: sum(
        v for (d, s), v in amount.items() if v > 100 and s == coords["supplier"]))
    (read,) = patterns(payments, "big")
    assert read.constraints == {"purchase_date": ANY, "supplier": ANY}   # every row's value is read


def test_startswith_leaves_the_dim_any(payments):
    payments.add_item("a_total", (), formula=lambda amount: sum(
        v for (d, s), v in amount.items() if s.startswith("a")))
    (read,) = patterns(payments, "a_total")
    assert read.constraints == {"purchase_date": ANY, "supplier": ANY}


def test_or_drops_the_whole_condition(payments):
    payments.add_item("either", ("supplier",), formula=lambda amount, coords: sum(
        v for (d, s), v in amount.items() if s == coords["supplier"] or d.year == 2026))
    (read,) = patterns(payments, "either")
    assert read.constraints == {"purchase_date": ANY, "supplier": ANY}


def test_a_constant_condition_narrows_to_that_label(payments):
    payments.add_item("first_supplier", (), formula=lambda amount: sum(
        v for (d, s), v in amount.items() if s == "supplier1"))
    (read,) = patterns(payments, "first_supplier")
    assert read.constraints["supplier"] == EqualsConst(IDENTITY, "supplier1")
    payments.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier2"}, 1)
    payments.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 2)
    reader = payments.items["first_supplier"]
    assert readers(read, reader, key(payments, "amount", purchase_date="2026-01-05", supplier="supplier2"), payments) == []
    assert readers(read, reader, key(payments, "amount", purchase_date="2026-01-05", supplier="supplier1"), payments) == [{}]


# == helpers ==================================================================

@pytest.fixture
def sales():
    m = tm.Model()
    m.add_dimension("month", ["2026-01", "2026-02", "2026-03", "2026-04"])
    m.add_dimension("region", tm.Hierarchy(["/EU", "/EU/FR", "/EU/DE", "/US"]))
    m.add_dimension("category", ["food", "tools"])
    m.add_dimension("product", [("bread", None, {"category": "food"}), ("milk", None, {"category": "food"}),
                                ("saw", None, {"category": "tools"})])
    m.add_item("revenue", ("month",))
    m.add_item("sales", ("region", "month"))
    m.add_item("product_sales", ("product",))
    return m


def test_a_value_read_is_a_point_at_the_cells_labels(sales):
    sales.add_item("cost", ("month",))
    sales.add_item("margin", ("month",), formula=lambda revenue, cost: revenue - cost)
    assert patterns(sales, "margin") == [Point("revenue", {"month": Coord("month")}),
                                         Point("cost", {"month": Coord("month")})]


def test_shift_dirties_only_the_next_month(sales):
    sales.add_item("prior", ("month",), formula=lambda revenue: revenue.shift(month=1) * 1.1)
    (read,) = patterns(sales, "prior")
    assert read == Point("revenue", {"month": Coord("month", 1)})
    new = key(sales, "revenue", month="2026-03")
    assert readers(read, sales.items["prior"], new, sales) == [{"month": "2026-04"}]
    sales.add_item("next", ("month",), formula=lambda revenue: revenue.lead("month"))
    assert readers(patterns(sales, "next")[0], sales.items["next"], new, sales) == [{"month": "2026-02"}]


def test_sel_reads_a_fixed_label(sales):
    sales.add_item("eu", ("month",), formula=lambda sales: sales.sel(region="/EU") * 2)
    (read,) = patterns(sales, "eu")
    reader = sales.items["eu"]
    assert readers(read, reader, key(sales, "sales", region="/EU", month="2026-02"), sales) == [{"month": "2026-02"}]
    assert readers(read, reader, key(sales, "sales", region="/US", month="2026-02"), sales) == []


def test_a_loop_over_children_reaches_only_the_parent(sales):
    sales.add_item("region_total", ("region", "month"),
                   formula=lambda sales: sum(sales.sel(region=c) for c in sales.children("region")))
    (read,) = patterns(sales, "region_total")
    assert read == Slice("sales", {"region": EqualsCoord("region", Parent("region")),
                                   "month": EqualsCoord("month", IDENTITY)})
    new = key(sales, "sales", region="/EU/FR", month="2026-02")
    assert readers(read, sales.items["region_total"], new, sales) == [{"region": "/EU", "month": "2026-02"}]


def test_a_loop_over_labels_by_attr_reaches_only_that_category(sales):
    sales.add_item("category_total", ("category",), formula=lambda product_sales, coords: sum(
        product_sales.sel(product=p) for p in product_sales.labels("product", category=coords["category"])))
    (read,) = patterns(sales, "category_total")
    assert read == Slice("product_sales", {"product": EqualsCoord("category", Attr("product", "category"))})
    new = key(sales, "product_sales", product="milk")
    assert readers(read, sales.items["category_total"], new, sales) == [{"category": "food"}]


def test_point_reads_by_coords_and_get(payments):
    payments.add_dimension("product", ["apple", "pear"])
    payments.add_item("price", ("product",))
    payments.add_item("units", ("product",))
    payments.add_item("revenue", ("product",), formula=lambda units, price, coords: units * price[coords["product"]])
    assert patterns(payments, "revenue") == [Point("units", {"product": Coord("product")}),
                                             Point("price", {"product": Coord("product")})]
    payments.add_item("one", (), formula=lambda amount: amount.get((date(2026, 1, 5), "supplier2"), 0))
    (read,) = patterns(payments, "one")
    assert read.item == "amount" and read.positions["purchase_date"].label == "2026-01-05"


def test_a_check_reads_patterns_too(payments):
    payments.add_item("paid", ("supplier",), formula=PAID)
    payments.add_check("POSITIVE", lambda paid: all(v >= 0 for _, v in paid.items()))
    payments.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    assert payments.check().ok
    assert [t.name for t in payments.dependents("paid", supplier="supplier1")] == ["POSITIVE"]


# == definition without going through the rows ===============================

def test_defining_paid_over_300_000_lines_doesnt_go_through_them(payments):
    dates = [(date(2020, 1, 1) + timedelta(days=i)).isoformat() for i in range(3000)]
    suppliers = [f"supplier{i}" for i in range(100)]
    payments.add_coords("purchase_date", dates)
    payments.add_coords("supplier", suppliers)
    payments.seed(entered=[("amount", {"purchase_date": d, "supplier": s}, 1) for d in dates for s in suppliers])
    assert len(payments._entries) == 300_000
    start = time.perf_counter()
    payments.add_item("paid", ("supplier",), formula=PAID)
    payments.add_item("total", (), formula=lambda paid: sum(v for _, v in paid.items()))
    payments.add_check("POSITIVE", lambda paid: all(v >= 0 for _, v in paid.items()))
    assert time.perf_counter() - start < 2
    assert patterns(payments, "paid")[0].constraints["supplier"] == EqualsCoord("supplier", IDENTITY)


# == definition errors are still found at definition ==========================

def test_a_cycle_through_patterns_is_refused(sales):
    sales.add_item("a", ("month",), formula=lambda revenue: revenue * 2)
    with pytest.raises(tm.DefinitionError, match="circular formula"):
        sales.add_item("b", ("month",), formula=lambda a, b: a + b.lead("month") + b)
    sales.add_item("growth", ("month",), formula=lambda growth, revenue: revenue + growth.lag("month")
                   if revenue.labels("month").index(revenue.coords["month"]) else revenue)
    assert "growth" in sales.items


def test_an_unfixed_dim_is_refused_at_definition(sales):
    with pytest.raises(tm.DefinitionError, match="open in region"):
        sales.add_item("bad", ("month",), formula=lambda sales: sales * 2)
    with pytest.raises(tm.DefinitionError, match="leaves region unresolved"):
        sales.add_check("BAD", lambda sales: sales >= 0, coords={"month": tm.ANY})


# == the runtime-subset check (R11b) ==========================================

def test_the_subset_check_is_on_in_the_test_suite():                       # AE5
    assert lineage.CHECK_SUBSET


def test_a_run_that_reads_outside_its_patterns_fails(payments, monkeypatch):
    payments.add_item("paid", ("supplier",), formula=PAID)
    payments.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    payments.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier2"}, 200)
    wrong = lineage.Lineage([Slice("amount", {"purchase_date": ANY, "supplier": EqualsConst(IDENTITY, "nobody")})])
    monkeypatch.setattr(payments, "_lineage", lambda *a, **k: wrong)
    with pytest.raises(lineage.LineageMismatch, match="amount"):
        payments.get("paid", supplier="supplier1")
    lineage.mismatches.clear()
