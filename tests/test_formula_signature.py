"""Formulas that name their inputs: lambda revenue, cost: revenue - cost, the only form; lambda x is refused."""

import itertools
import json
from datetime import date

import pytest

import tracemodel as tm

PAID = lambda amount, coords: sum(v for (d, s), v in amount.items() if s == coords["supplier"])


@pytest.fixture
def payments():
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_dimension("purchase_date", open=True, dtype="date")
    m.add_item("amount", ("purchase_date", "supplier"))
    m.add_item("paid", ("supplier",), formula=PAID)
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    m.set_value("amount", {"purchase_date": "2026-02-10", "supplier": "supplier2"}, 200)
    return m


def test_paid_sums_each_suppliers_lines(payments):
    assert payments.get("paid", supplier="supplier1") == 100
    assert payments.get("paid", supplier="supplier2") == 200


def test_a_new_line_at_a_new_date_reaches_paid(payments):
    payments.get("paid", supplier="supplier1")
    payments.set_value("amount", {"purchase_date": date(2026, 3, 14), "supplier": "supplier1"}, 50)
    assert payments.get("paid", supplier="supplier1") == 150
    assert payments.get("paid", supplier="supplier2") == 200


def test_a_new_line_at_labels_already_known_reaches_paid(payments):
    assert payments.get("paid", supplier="supplier2") == 200
    payments.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier2"}, 5)   # both labels exist
    assert payments.get("paid", supplier="supplier2") == 205
    payments.clear_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier2"})
    assert payments.get("paid", supplier="supplier2") == 200


def test_items_yields_entered_cells_of_an_open_item_with_date_labels(payments):
    payments.add_item("rows", (), formula=lambda amount: len(amount.items()))
    payments.add_item("first", (), dtype="date", formula=lambda amount: min(d for (d, s), v in amount.items()))
    assert payments.get("rows") == 2                                  # entered cells only, not every combination
    assert payments.get("first") == date(2026, 1, 5)                  # labels reach the formula as dates


def test_paid_by_month_buckets_dates_with_replace():
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_dimension("purchase_date", open=True, dtype="date")
    m.add_dimension("month", ["2026-01-01", "2026-02-01", "2026-03-01"], dtype="date")
    m.add_item("amount", ("purchase_date", "supplier"))
    m.add_item("paid_by_month", ("month",), formula=lambda amount, coords: sum(
        v for (d, s), v in amount.items() if d.replace(day=1) == coords["month"]))
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    m.set_value("amount", {"purchase_date": "2026-03-14", "supplier": "supplier1"}, 50)
    m.set_value("amount", {"purchase_date": "2026-03-20", "supplier": "supplier2"}, 25)
    assert m.get("paid_by_month", month="2026-03-01") == 75
    assert m.get("paid_by_month", month="2026-01-01") == 100
    assert m.get("paid_by_month", month=date(2026, 2, 1)) == 0


def test_coords_is_a_read_only_mapping_with_dates():
    m = tm.Model()
    m.add_dimension("month", ["2026-01-01", "2026-02-01"], dtype="date")
    m.add_dimension("region", ["north", "south"])
    m.add_item("days", ("month", "region"), formula=lambda coords: coords["month"].day + len(coords["region"]))
    m.add_item("year", ("month",), formula=lambda coords: coords.get("month").year)
    assert m.get("days", month="2026-02-01", region="north") == 1 + 5
    assert m.get("year", month="2026-01-01") == 2026
    with pytest.raises(tm.DefinitionError, match="can't use .pop"):
        m.add_item("bad", ("month",), formula=lambda coords: coords.pop("month"))


# == names: items, aliases, coords ==========================================

@pytest.fixture
def pnl():
    m = tm.Model()
    m.add_dimension("month", ["2026-01", "2026-02", "2026-03"])
    m.add_item("net_sales", ("month",))
    m.add_item("cost", ("month",))
    for month, sales, cost in (("2026-01", 100, 60), ("2026-02", 120, 70), ("2026-03", 150, 80)):
        m.set_value("net_sales", {"month": month}, sales)
        m.set_value("cost", {"month": month}, cost)
    return m


def test_an_alias_names_an_item_in_the_signature(pnl, tmp_path):
    pnl.add_item("margin", ("month",), formula=lambda sales, cost: sales - cost, aliases={"sales": "net_sales"})
    assert pnl.get("margin", month="2026-02") == 50
    assert pnl.items["margin"].aliases == {"sales": "net_sales"}
    assert [t.name for t in pnl.precedents("margin", month="2026-02")] == ["net_sales", "cost"]  # the item, not the alias
    pnl.save(tmp_path / "m.json")
    pnl.to_jsonl(tmp_path / "v.jsonl")
    again = tm.load(tmp_path / "m.json")
    again.load_jsonl(tmp_path / "v.jsonl")
    assert again.items["margin"].aliases == {"sales": "net_sales"}
    assert again.get("margin", month="2026-02") == 50


def test_aliases_replay_with_the_item():
    m = tm.Model()
    m.add_dimension("month", ["2026-01"])
    m.add_item("net_sales", ("month",))
    with m.recording() as ops:
        m.add_item("double", ("month",), formula=lambda sales: sales * 2, aliases={"sales": "net_sales"})
    other = tm.Model()
    other.add_dimension("month", ["2026-01"])
    other.add_item("net_sales", ("month",))
    tm.ops.replay(other, ops)
    other.set_value("net_sales", {"month": "2026-01"}, 4)
    assert other.items["double"].aliases == {"sales": "net_sales"}
    assert other.get("double", month="2026-01") == 8


@pytest.mark.parametrize("aliases, match", [
    ({"coords": "net_sales"}, "coords"),
    ({"net sales": "net_sales"}, "identifier"),
    (["sales"], "dict"),
])
def test_bad_aliases_are_refused(pnl, aliases, match):
    with pytest.raises(tm.DefinitionError, match=match):
        pnl.add_item("margin", ("month",), formula=lambda net_sales: net_sales, aliases=aliases)


def test_an_unknown_parameter_fails_at_definition_naming_the_items(pnl):
    with pytest.raises(tm.DefinitionError, match="'costs'.*net_sales, cost"):
        pnl.add_item("margin", ("month",), formula=lambda net_sales, costs: net_sales - costs)
    assert "margin" not in pnl.items
    with pytest.raises(tm.DefinitionError, match="'sales'.*net_sales, cost"):
        pnl.add_item("margin", ("month",), formula=lambda sales, cost: sales - cost, aliases={"sales": "revenue"})


def test_a_misspelt_single_input_fails_at_definition_naming_the_items(pnl):
    with pytest.raises(tm.DefinitionError, match="'net_sale' is not an item, an alias or coords; items: net_sales, cost"):
        pnl.add_item("total", (), formula=lambda net_sale: sum(v for _, v in net_sale.items()))


def test_a_store_keeps_aliases(pnl, tmp_path):
    from tracemodel.store import open_store

    pnl.add_item("margin", ("month",), formula=lambda sales, cost: sales - cost, aliases={"sales": "net_sales"})
    pnl.to_jsonl(tmp_path / "v.jsonl")
    rows = [json.loads(line) for line in (tmp_path / "v.jsonl").read_text().splitlines()]
    with open_store(tmp_path / "s.store", write=True) as store:
        store.import_model("pnl", pnl.to_dict(), rows)
        again = store.repo("pnl").model
    assert again.items["margin"].aliases == {"sales": "net_sales"}
    assert again.get("margin", month="2026-03") == 70


def test_a_formula_reads_its_own_item_by_name(pnl):
    pnl.add_item("cumulative", ("month",), formula=lambda cumulative, net_sales: (
        net_sales + cumulative.lag("month") if cumulative.labels("month").index(cumulative.coords["month"]) else net_sales))
    assert pnl.get("cumulative", month="2026-03") == 370


def test_a_signature_formula_that_loops_is_refused(pnl):
    with pytest.raises(tm.DefinitionError, match="circular formula"):
        pnl.add_item("a", ("month",), formula=lambda cost, a: a + cost)


# == point reads ============================================================

def test_point_reads_take_one_label_per_dimension():
    m = tm.Model()
    m.add_dimension("product", ["apple", "pear"])
    m.add_dimension("month", ["2026-01", "2026-02"])
    m.add_item("price", ("product",))
    m.add_item("units", ("product", "month"))
    m.add_item("revenue", ("product", "month"), formula=lambda units, price, coords: units * price[coords["product"]])
    m.add_item("pear_jan", (), formula=lambda units: units["pear", "2026-01"] + units[("pear", "2026-02")])
    m.set_value("price", {"product": "apple"}, 2)
    m.set_value("price", {"product": "pear"}, 3)
    for p in ("apple", "pear"):
        for month in ("2026-01", "2026-02"):
            m.set_value("units", {"product": p, "month": month}, 10)
    assert m.get("revenue", product="pear", month="2026-02") == 30
    assert m.get("pear_jan") == 20
    with pytest.raises(tm.DefinitionError, match="one label per dim"):
        m.add_item("bad", (), formula=lambda units: units["pear"])
    with pytest.raises(tm.UnknownCoord, match="'plum'"):
        m.add_item("worse", (), formula=lambda price: price["plum"])


def test_get_and_missing_cells_of_an_open_item(payments):
    payments.add_item("jan_supplier2", (), formula=lambda amount: amount.get((date(2026, 1, 5), "supplier2"), 0))
    payments.add_item("jan_supplier1", (), formula=lambda amount: amount.get(("2026-01-05", "supplier1"), 0))
    payments.add_item("unseen", (), formula=lambda amount: amount.get(("2027-01-01", "supplier1"), -1))
    payments.add_item("strict", (), formula=lambda amount: amount[date(2026, 1, 5), "supplier2"])
    assert payments.get("jan_supplier2") == 0
    assert payments.get("jan_supplier1") == 100
    assert payments.get("unseen") == -1
    with pytest.raises(KeyError, match=r"amount\[purchase_date=2026-01-05, supplier=supplier2\]"):
        payments.get("strict")
    payments.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier2"}, 7)
    assert payments.get("jan_supplier2") == 7
    assert payments.get("strict") == 7


def test_items_of_a_closed_item_has_every_cell_and_a_missing_one_is_missing():
    m = tm.Model()
    m.add_dimension("region", ["north", "south"])
    m.add_item("sales", ("region",))
    m.add_item("total", (), formula=lambda sales: sum(v for (r,), v in sales.items()))
    m.add_item("count", (), formula=lambda sales: len(sales.items()))
    m.add_item("last", (), dtype=str, formula=lambda sales: max(r for (r,), v in sales.items()))
    m.add_item("north", (), formula=lambda sales: sales["north"] + sales[("north",)])   # one dim: a label or a 1-tuple
    m.set_value("sales", {"region": "north"}, 5)
    assert m.get("count") == 2 and m.get("last") == "south"     # every label, entered or not
    with pytest.raises(tm.MissingValue):
        m.get("total")
    m.set_value("sales", {"region": "south"}, 6)
    assert m.get("total") == 11
    assert m.get("north") == 10


# == checks and per-cell formulas ===========================================

def test_a_check_in_the_signature_form(payments):
    payments.add_check("PAID", lambda paid: all(v >= 0 for _, v in paid.items()))
    assert payments.check().ok
    payments.set_value("amount", {"purchase_date": "2026-04-01", "supplier": "supplier2"}, -500)
    assert not payments.check().ok


def test_a_check_with_get_sees_a_value_entered_later():
    m = tm.Model()
    m.add_dimension("region", ["north", "south"])
    m.add_item("sales", ("region",))
    m.set_value("sales", {"region": "north"}, 5)
    m.add_check("SOUTH", lambda sales: sales.get("south", 0) <= sales["north"])
    assert m.check().ok
    m.set_value("sales", {"region": "south"}, 9)
    assert not m.check().ok


def test_a_check_reads_coords_of_its_run(pnl):
    pnl.add_check("POS", lambda net_sales, cost, coords: net_sales > cost or coords["month"] == "2026-01",
                  coords={"month": tm.ANY})
    assert pnl.check().ok
    pnl.set_value("cost", {"month": "2026-03"}, 900)
    assert [r.at for r in pnl.check().results if not r.passed] == [{"month": "2026-03"}]


def test_a_cell_formula_in_the_signature_form(pnl):
    pnl.add_item("margin", ("month",), formula=lambda net_sales, cost: net_sales - cost)
    pnl.set_value("margin", {"month": "2026-02"}, lambda net_sales: net_sales * 0.5, {"document": "memo"})
    assert pnl.get("margin", month="2026-02") == 60
    assert pnl.get("margin", month="2026-03") == 70


# == the helpers mean what they mean on x ===================================

@pytest.fixture
def sales():
    m = tm.Model()
    m.add_dimension("month", ["2026-01", "2026-02", "2026-03"])
    m.add_dimension("region", tm.Hierarchy(["/EU", "/EU/FR", "/EU/DE", "/US"]))
    m.add_dimension("category", ["food", "tools"])
    m.add_dimension("product", [("bread", None, {"category": "food"}), ("milk", None, {"category": "food"}),
                                ("saw", None, {"category": "tools"})])
    m.add_item("revenue", ("month",))
    m.add_item("cost", ("month",))
    m.add_item("sales", ("region", "month"))
    m.add_item("product_sales", ("product",))
    for i, month in enumerate(("2026-01", "2026-02", "2026-03")):
        m.set_value("revenue", {"month": month}, 100 + i * 10)
        m.set_value("cost", {"month": month}, 40 + i)
        for j, region in enumerate(("/EU", "/EU/FR", "/EU/DE", "/US")):
            m.set_value("sales", {"region": region, "month": month}, i * 10 + j)
    for j, product in enumerate(("bread", "milk", "saw")):
        m.set_value("product_sales", {"product": product}, 5 + j)
    return m


def _values(m, dims, formula):
    """The new item's value per cell (None when missing); the expected values below are what the same formula
    written as a lambda of x gave, before x was removed."""
    m.add_item("new", dims, formula=formula)
    out = {}
    for combo in itertools.product(*(m.dimensions[d].coords for d in dims)):
        try:
            out[combo if len(combo) > 1 else combo[0]] = m.get("new", **dict(zip(dims, combo)))
        except tm.MissingValue:
            out[combo if len(combo) > 1 else combo[0]] = None
    return out


def test_value_arithmetic(sales):
    assert _values(sales, ("month",), lambda revenue, cost: revenue - cost) == {
        "2026-01": 60, "2026-02": 110 - 41, "2026-03": 78}


def test_shift(sales):
    assert _values(sales, ("month",), lambda revenue: revenue.shift(month=-1) - revenue) == {
        "2026-01": 10, "2026-02": 10, "2026-03": None}


def test_sel(sales):
    assert _values(sales, ("month",), lambda sales: sales.sel(region="/EU") * 2) == {
        "2026-01": 0, "2026-02": 20, "2026-03": 40}


def test_children_loop(sales):
    found = _values(sales, ("region", "month"), lambda sales: sum(sales.sel(region=c) for c in sales.children("region")))
    assert found[("/EU", "2026-01")] == 3 and found[("/EU", "2026-02")] == 10 + 1 + 10 + 2
    assert found[("/EU", "2026-03")] == 43
    assert all(v == 0 for (region, _), v in found.items() if region != "/EU")   # a leaf has no children


def test_labels_by_attrs_loop(sales):
    assert _values(sales, ("category",),
                   lambda product_sales, coords: sum(product_sales.sel(product=p)
                                                     for p in product_sales.labels("product", category=coords["category"]))
                   ) == {"food": 11, "tools": 7}


def test_lag_lead_is_nil_and_attrs(sales):
    sales.set_value("cost", {"month": "2026-02"}, tm.NIL)
    assert _values(sales, ("month",), lambda revenue, cost: (revenue.lead("month", 1) if cost.is_nil()
                                                             else revenue.lag("month")) + len(revenue.attrs("month"))
                   ) == {"2026-01": None, "2026-02": 120, "2026-03": 110}


def test_date_labels_go_into_sel():
    m = tm.Model()
    m.add_dimension("day", ["2026-01-01", "2026-01-02"], dtype="date")
    m.add_item("visits", ("day",))
    m.set_value("visits", {"day": "2026-01-02"}, 3)
    m.add_item("second", (), formula=lambda visits: visits.sel(day=date(2026, 1, 2)))
    m.add_item("days", (), formula=lambda visits: len([d for d in visits.labels("day") if d.month == 1]))
    assert m.get("second") == 3
    assert m.get("days") == 2


def test_evaluate_runs_a_signature_formula(pnl):
    assert pnl.evaluate(lambda net_sales, cost: net_sales - cost).rows[0][-1] == 40


# == still restricted =======================================================

@pytest.mark.parametrize("formula, match", [
    (lambda net_sales: net_sales.__class__, "attributes starting with _"),
    (lambda net_sales: net_sales.keys(), "can't use .keys"),
    (lambda net_sales: __import__("os"), "isn't defined|names starting with _"),
    (lambda net_sales: open("/etc/passwd"), "isn't defined|isn't a function a formula may call"),  # noqa: SIM115 - refused, never run
    (lambda net_sales: [v for _, v in net_sales.items()].clear(), "can't use .clear"),
])
def test_restricted_operations_are_refused(pnl, formula, match):
    with pytest.raises(tm.DefinitionError, match=match):
        pnl.add_item("bad", ("month",), formula=formula)
        pnl.get("bad", month="2026-01")


def test_the_step_budget_applies(pnl):
    with pytest.raises(tm.DefinitionError, match="steps"):
        pnl.add_item("busy", ("month",), formula=lambda net_sales: sum(1 for i in range(100_000) for j in range(20)))
        pnl.get("busy", month="2026-01")


def test_a_signature_formula_needs_an_argument():
    with pytest.raises(tm.DefinitionError, match="names the items it reads"):
        tm.Formula.of(lambda: 1)
    with pytest.raises(tm.DefinitionError, match=r"\*args"):
        tm.Formula.of(lambda *items: 1)


# == lambda x is gone =======================================================

@pytest.mark.parametrize("formula, shown", [
    (lambda x: x["a"], "lambda a: a"),
    ("lambda x: x['a'] - x['b']", "lambda a, b: a - b"),
    ("lambda x: x['a'] if x.coords['p'] == 'P1' else 0", "lambda a, coords: a if coords['p'] == 'P1' else 0"),
])
def test_lambda_x_is_refused_at_definition_with_the_signature_form(formula, shown):
    m = tm.Model()
    m.add_dimension("p", ["P1", "P2"])
    m.add_item("a", ("p",))
    m.add_item("b", ("p",))
    with pytest.raises(tm.DefinitionError, match="formulas name their inputs: lambda revenue, cost: revenue - cost") as e:
        m.add_item("c", ("p",), formula=formula)
    assert f"write {shown}" in str(e.value)
    assert "c" not in m.items
    with pytest.raises(tm.DefinitionError, match="formulas name their inputs"):
        m.add_check("POS", coords={"p": tm.ANY}, expect=formula)
    with pytest.raises(tm.DefinitionError, match="formulas name their inputs"):
        m.set_value("a", {"p": "P1"}, formula)


def test_lambda_x_that_does_more_than_name_items_still_shows_the_form():
    with pytest.raises(tm.DefinitionError, match=r"formulas name their inputs: lambda revenue, cost: revenue - cost$"):
        tm.formula.Formula("lambda x: x.lag('p') * 2")


def test_an_item_named_x_is_read_by_name_beside_others_or_through_an_alias():
    m = tm.Model()
    m.add_dimension("p", ["P1"])
    m.add_item("x", ("p",))
    m.add_item("y", ("p",))
    m.add_item("both", ("p",), formula=lambda x, y: x + y)
    m.add_item("double", ("p",), formula=lambda x_value: x_value * 2, aliases={"x_value": "x"})
    m.set_value("x", {"p": "P1"}, 2)
    m.set_value("y", {"p": "P1"}, 3)
    assert (m.get("both", p="P1"), m.get("double", p="P1")) == (5, 4)


def test_a_saved_model_or_log_with_lambda_x_gives_the_same_error(tmp_path):
    m = tm.Model()
    m.add_dimension("p", ["P1"])
    m.add_item("revenue", ("p",))
    m.add_item("cost", ("p",), formula=lambda revenue: revenue * 0.6)
    m.add_check("POS", coords={"p": tm.ANY}, expect=lambda cost: cost >= 0)
    m.add_item("bonus", ("p",))
    data = m.to_dict()
    old_item = json.loads(json.dumps(data).replace("lambda revenue: revenue * 0.6", "lambda x: x['revenue'] * 0.6"))
    with pytest.raises(tm.DefinitionError, match=r"item 'cost': formula .*formulas name their inputs.*"
                                                 r"write lambda revenue: revenue \* 0.6"):
        tm.Model.from_dict(old_item)
    old_check = json.loads(json.dumps(data).replace("lambda cost: cost >= 0", "lambda x: x['cost'] >= 0"))
    with pytest.raises(tm.DefinitionError, match=r"check 'POS'.*formulas name their inputs.*write lambda cost: cost >= 0"):
        tm.Model.from_dict(old_check)
    (tmp_path / "v.jsonl").write_text(json.dumps({"line_item": "bonus", "coords": {"p": "P1"},
                                                  "formula": "lambda x: x['cost'] + 1", "source": {}}) + "\n")
    with pytest.raises(tm.DefinitionError, match="formulas name their inputs.*write lambda cost: cost \\+ 1"):
        m.load_jsonl(tmp_path / "v.jsonl")
    with m.recording() as ops:
        m.set_value("bonus", {"p": "P1"}, lambda cost: cost + 1)
    op = json.loads(json.dumps(ops[0].to_data()).replace("lambda cost: cost + 1", "lambda x: x['cost'] + 1"))
    with pytest.raises(tm.DefinitionError, match="formulas name their inputs"):
        tm.ops.replay(m, [tm.ops.Op.from_data(op)])
