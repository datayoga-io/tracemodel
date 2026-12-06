"""What a formula can read, found from its source, and model.precedents / model.dependents."""

import itertools
import warnings

import pytest

import tracemodel as tm
from tracemodel import lineage
from tracemodel.formula import Formula

SRC = {"document": "Plan", "url": "https://example.com/plan.pdf", "section": "1"}


@pytest.fixture
def m():
    m = tm.Model()
    m.add_dimension("period", tm.period_range("2026-01", periods=3, freq="M"))
    m.add_dimension("region", ["east", "west"])
    m.add_dimension("line", tm.Hierarchy(["/", "/a", "/b", "/b/x"]))
    for name, dims in [("revenue", ("region", "period")), ("flag", ("region", "period")), ("a", ("region", "period")),
                       ("b", ("region", "period")), ("which", ()), ("n", ()), ("fee", ()), ("start", ()),
                       ("end", ()), ("sales", ("line",)), ("on", ("line",))]:
        m.add_item(name, dims, dtype="date" if name in ("start", "end") else float)
    return m


def reads(m, source, item=None, **at):
    """The cells `source` reads for a cell of `item` at `at` (a check run over at's dims without an item), from its
    read patterns, as item[labels] text."""
    f = Formula(source)
    it = m.items[item] if item else None
    return [f"{c.item.name}[{','.join(c.coords[d] for d in c.item.dims)}]" for c in m._precedent_cells(f, it, at)]


AT = {"region": "east", "period": "2026-03"}


@pytest.mark.parametrize("source, expected", [
    ("lambda revenue: revenue * 0.6", ["revenue[east,2026-03]"]),
    ("lambda revenue: revenue.lag('period')", ["revenue[east,2026-02]"]),
    ("lambda a, flag, b: a if flag else b", ["flag[east,2026-03]", "a[east,2026-03]", "b[east,2026-03]"]),
    # read patterns don't evaluate a branch on the cell's labels: both arms count (a superset of the run)
    ("lambda a, b, coords: a if coords['region'] == 'east' else b", ["a[east,2026-03]", "b[east,2026-03]"]),
    ("lambda fee, start, end: fee * fee.period.overlap(start, end)", ["fee[]", "start[]", "end[]"]),
    ("lambda revenue: revenue.sel(region='west') - revenue", ["revenue[west,2026-03]", "revenue[east,2026-03]"]),
    ("lambda a, b, revenue: max(0, a - b) or revenue", ["a[east,2026-03]", "b[east,2026-03]", "revenue[east,2026-03]"]),
])
def test_static_reads(m, source, expected):
    assert reads(m, source, "revenue", **AT) == expected


def test_read_patterns_need_no_labels_until_the_formula_uses_them(m):
    dims = ("region", "period")
    found = lineage.analyse(Formula("lambda revenue: revenue.lag('period')"), m, None, dims)
    assert not found.labels and [type(r).__name__ for r in found.reads] == ["Point"]
    assert lineage.analyse(Formula("lambda a, b, coords: a if coords['region'] == 'east' else b"), m, None, dims).labels


def test_the_dims_a_formula_takes_labels_from_are_recorded(m):
    f = Formula("lambda a, b, coords: a if coords['region'] == 'east' else b")
    assert "region" in lineage.analyse(f, m, m.items["revenue"]).dims
    found = lineage.analyse(Formula("lambda fee: fee.period.days"), m, None, ("period",))
    assert found.labels                                          # .period: the run's own label


def test_first_period_lag_is_out_of_range_not_a_read(m):
    assert reads(m, "lambda revenue: revenue.lag('period')", "revenue", region="east", period="2026-01") == []


def test_rollup_reads_the_label_and_its_children(m):
    source = "lambda sales: abs(sales - sum(sales.sel(line=c) for c in sales.children('line'))) <= 0.5"
    assert reads(m, source, None, line="/") == ["sales[/]", "sales[/a]", "sales[/b]"]
    assert reads(m, source, None, line="/b/x") == ["sales[/b/x]"]


def test_a_filter_on_a_value_counts_as_a_branch(m):
    f = Formula("lambda sales, on: sum(sales.sel(line=c) for c in sales.labels('line') if on.sel(line=c))")
    found = lineage.analyse(f, m, None, ())
    assert found.branched
    cells = m._precedent_cells(f, None, {})
    assert {c.item.name for c in cells} == {"sales", "on"} and len(cells) == 8


@pytest.mark.parametrize("source", [
    "lambda revenue, n: revenue.lag('period', n)",
    "lambda revenue: sum(1 for c in revenue)",
])
def test_reads_that_depend_on_a_value_are_refused(m, source):
    with pytest.raises(tm.DefinitionError, match="depends on a value|can't loop over a cell"):
        m.add_item("t", ("region", "period"), formula=source)


def test_a_label_read_from_a_number_is_refused(m):
    with pytest.raises(tm.DefinitionError, match="'which' is float, not a label"):
        m.add_item("t", ("region", "period"), formula="lambda revenue, which: revenue.sel(region=which)")


def test_every_static_read_is_a_superset_of_the_run(m):
    m.add_item("mixed", ("region", "period"),
               formula=lambda a, flag, b, mixed, coords: a if flag else b + (mixed.lag("period") if coords["period"] != "2026-01" else 0))
    with m.transaction():
        for r, p in itertools.product(m.dimensions["region"].coords, m.dimensions["period"].coords):
            for name, v in [("a", 1), ("b", 2), ("flag", p != "2026-02")]:
                m.set_value(name, {"region": r, "period": p}, float(v), SRC)
    for r, p in itertools.product(m.dimensions["region"].coords, m.dimensions["period"].coords):
        m.get("mixed", region=r, period=p)
        ran = {(c.item.name, tuple(c.resolve(at).values())) for c, at in m._deps[("mixed", (r, p))]}
        static = set(m.cell_reads("mixed", region=r, period=p))
        assert ran <= static


# -- model.precedents and model.dependents ---------------------------------------

@pytest.fixture
def statements():
    m = tm.Model()
    m.add_dimension("period", ["FY2025", "FY2026"])
    for name in ("revenue", "cogs", "opex", "tax_rate", "opening_cash"):
        m.add_item(name, ("period",))
    m.add_item("gross_profit", ("period",), formula=lambda revenue, cogs: revenue - cogs)
    m.add_item("ebit", ("period",), formula=lambda gross_profit, opex: gross_profit - opex)
    m.add_item("net_income", ("period",), formula=lambda ebit, tax_rate: ebit * (1 - tax_rate))
    m.add_item("cash", ("period",), formula=lambda opening_cash, net_income: opening_cash + net_income)
    m.add_check("GP-POS", coords={"period": tm.ANY}, expect=lambda gross_profit: gross_profit >= 0)
    return m


def names(traces):
    return [str(t) for t in traces]


def test_one_level_and_deep_precedents(statements):
    assert names(statements.precedents("net_income", period="FY2025")) == [
        "ebit[period=FY2025]", "tax_rate[period=FY2025]"]
    (ebit, tax) = statements.precedents("net_income", deep=True, period="FY2025")
    assert [t.name for t in ebit.flatten()] == ["gross_profit", "opex", "revenue", "cogs"]
    assert tax.children == []                                    # entered: the trace ends there
    assert str(ebit).splitlines() == [
        "ebit[period=FY2025]", "  gross_profit[period=FY2025]", "    revenue[period=FY2025]",
        "    cogs[period=FY2025]", "  opex[period=FY2025]"]


def test_dependents_include_checks_and_reach_cash(statements):
    found = statements.dependents("revenue", period="FY2025")
    assert names(found) == ["gross_profit[period=FY2025]"]
    deep = statements.dependents("revenue", deep=True, period="FY2025")
    everything = {(t.kind, t.name) for d in deep for t in [d, *d.flatten()]}
    assert {("cell", "cash"), ("check", "GP-POS")} <= everything


def test_entered_and_unread_cells_have_no_trace(statements):
    assert statements.precedents("revenue", period="FY2025") == []
    assert statements.dependents("cash", period="FY2026") == []


def test_an_override_removes_the_formulas_precedents(statements):
    statements.set_value("gross_profit", {"period": "FY2025"}, 10, SRC)
    assert statements.precedents("gross_profit", period="FY2025") == []
    assert statements.dependents("revenue", period="FY2025") == []
    statements.set_value("gross_profit", {"period": "FY2025"}, lambda revenue: revenue * 0.5, SRC)
    assert names(statements.precedents("gross_profit", period="FY2025")) == ["revenue[period=FY2025]"]
    assert names(statements.dependents("revenue", period="FY2025")) == ["gross_profit[period=FY2025]"]


def test_dependents_are_the_reverse_of_precedents(statements):
    cells = [(name, {"period": p}) for name in statements.items for p in ("FY2025", "FY2026")]
    forward = {(n, c["period"], t.name, t.coords["period"]) for n, c in cells for t in statements.precedents(n, **c)}
    backward = {(t.name, t.coords["period"], n, c["period"]) for n, c in cells
                for t in statements.dependents(n, **c) if t.kind == "cell"}
    assert forward == backward and forward


@pytest.mark.parametrize("source", [
    "lambda a, flag, b: (a if flag else b).lag('period')",
    "lambda a: [a][0].lag('period')",
    "lambda a: [a.lag][0]('period')",
])
def test_a_cell_chosen_by_a_value_then_moved_is_followed(m, source):
    """A lambda of x refused these; read patterns follow them (the first as any cell of a and b, with a warning),
    and the suite's subset check holds every run to them."""
    with m.transaction():
        for r, p in itertools.product(m.dimensions["region"].coords, m.dimensions["period"].coords):
            for name, v in [("a", 1), ("b", 2), ("flag", p != "2026-02")]:
                m.set_value(name, {"region": r, "period": p}, float(v), SRC)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", tm.LineageWarning)
        m.add_item("t", ("region", "period"), formula=source)
    assert m.get("t", region="east", period="2026-03") == 1


def test_dependents_follow_new_items_checks_and_labels(statements):
    before = {t.name for t in statements.dependents("net_income", period="FY2025")}
    statements.add_item("payout", ("period",), formula=lambda net_income: net_income * 0.3)
    statements.add_check("NI-POS", coords={"period": tm.ANY}, expect=lambda net_income: net_income > 0)
    after = {t.name for t in statements.dependents("net_income", period="FY2025")}
    assert after - before == {"payout", "NI-POS"}
    statements.add_coords("period", ["FY2027"])
    assert {t.name for t in statements.dependents("revenue", period="FY2027")} == {"gross_profit"}
    assert "GP-POS" in {t.name for t in statements.dependents("gross_profit", period="FY2027")}


SUPERSET_FORMULAS = [
    "lambda a, flag, b: a if flag else b",
    "lambda a, revenue, coords: a + (revenue.lag('period') if coords['period'] != '2026-01' else 0)",
    "lambda a, b: max(a, b) * 2",
    "lambda revenue, flag: sum(revenue.sel(region=r) for r in revenue.labels('region') if flag.sel(region=r))",
    "lambda a, b, coords: a if coords['region'] == 'east' else b.sel(region='east')",
    "lambda a, k=1: a - k",
    "lambda a, b: a or b",
]


@pytest.mark.parametrize("source", SUPERSET_FORMULAS)
def test_static_reads_cover_the_run(m, source):
    with m.transaction():
        for r, p in itertools.product(m.dimensions["region"].coords, m.dimensions["period"].coords):
            for name, v in [("a", 0 if p == "2026-02" else 1), ("b", 2), ("flag", r == "east"), ("revenue", 3)]:
                m.set_value(name, {"region": r, "period": p}, float(v), SRC)
    m.add_item("t", ("region", "period"), formula=source)
    for r, p in itertools.product(m.dimensions["region"].coords, m.dimensions["period"].coords):
        m.get("t", region=r, period=p)
        ran = {(c.item.name, tuple(c.resolve(at).values())) for c, at in m._deps[("t", (r, p))]}
        static = set(m.cell_reads("t", region=r, period=p))
        assert ran <= static, (r, p)


@pytest.mark.parametrize("source, expected", [
    ("lambda a, b: sum(p * q for p, q in zip([a, b], [1, 2]))", ["a[east,2026-03]", "b[east,2026-03]"]),
    ("lambda a, b: sum(i * v for i, v in enumerate([a, b], 1))", ["a[east,2026-03]", "b[east,2026-03]"]),
    ("lambda a, b: list(reversed([a, b]))[0] + 0", ["b[east,2026-03]", "a[east,2026-03]"]),
    ("lambda a, b: sum(v for v, w in [(a, 1), (b, 2)])", ["a[east,2026-03]", "b[east,2026-03]"]),
])
def test_zip_enumerate_and_unpacking_over_cells(m, source, expected):
    assert sorted(reads(m, source, "revenue", **AT)) == sorted(expected)
