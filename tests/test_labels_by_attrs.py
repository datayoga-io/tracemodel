"""item.labels(dim, **attrs): the labels of a dimension whose attrs match, for totals over part of a dimension."""

import pytest

import tracemodel as tm
from tracemodel.errors import DefinitionError

SRC = {"document": "Bank statement", "section": "1"}

LINES = [
    ("rent", None, {"type": "fixed", "tier": "core"}),
    ("insurance", None, {"type": "fixed", "tier": "extra"}),
    ("food", None, {"type": "variable", "tier": "core"}),
    ("fuel", None, {"type": "variable", "tier": "extra"}),
    ("misc", None, {}),  # no attrs at all
]


@pytest.fixture
def m():
    m = tm.Model()
    m.add_dimension("line", LINES)
    m.add_dimension("month", ["Jan", "Feb"])
    m.add_item("spend", dims=("line", "month"), dtype=float)
    for month in ("Jan", "Feb"):
        for line, amount in [("rent", 1000), ("insurance", 100), ("food", 400), ("fuel", 150), ("misc", 5)]:
            m.set_value("spend", {"line": line, "month": month}, amount, SRC)
    return m


def total(m, name, **attrs):
    shown = ", ".join(f"{k}={v!r}" for k, v in attrs.items())
    m.add_item(name, dims=("month",), dtype=float,
               formula=f"lambda spend: sum(spend.sel(line=c) for c in spend.labels('line'{', ' + shown if shown else ''}))")
    return m.get(name, month="Jan")


def test_one_attr_totals_only_the_matching_labels(m):
    assert total(m, "fixed", type="fixed") == 1100
    assert total(m, "variable", type="variable") == 550


def test_several_attrs_must_all_match(m):
    assert total(m, "core_fixed", type="fixed", tier="core") == 1000


def test_no_attrs_gives_every_label_as_before(m):
    assert total(m, "everything") == 1655


def test_the_matches_come_back_in_the_dimensions_order(m):
    m.add_item("first_fixed", dims=("month",), dtype=str, formula="lambda first_fixed: first_fixed.labels('line', type='fixed')[0]")
    m.add_item("last_variable", dims=("month",), dtype=str, formula="lambda last_variable: last_variable.labels('line', type='variable')[-1]")
    assert m.get("first_fixed", month="Jan") == "rent"
    assert m.get("last_variable", month="Jan") == "fuel"


def test_a_label_without_the_attr_is_left_out_not_an_error(m):
    m.add_item("n_core", dims=("month",), dtype=float, formula="lambda n_core: len(n_core.labels('line', tier='core'))")
    assert m.get("n_core", month="Jan") == 2  # misc has no tier


def test_a_value_nobody_has_gives_an_empty_list_and_a_total_of_zero(m):
    assert total(m, "none", type="seasonal") == 0


def test_an_attr_no_label_has_is_refused_and_names_the_attrs_in_use(m):
    with pytest.raises(DefinitionError, match=r"no label of 'line' has the attr 'typ'.*tier.*type"):
        total(m, "typo", typ="fixed")


def test_the_total_follows_a_changed_entry_and_ignores_the_other_labels(m):
    assert total(m, "fixed", type="fixed") == 1100
    m.set_value("spend", {"line": "rent", "month": "Jan"}, 1200, SRC)
    assert m.get("fixed", month="Jan") == 1300
    m.set_value("spend", {"line": "food", "month": "Jan"}, 999, SRC)
    assert m.get("fixed", month="Jan") == 1300


def test_the_cells_a_total_reads_are_only_the_matching_labels(m):
    total(m, "fixed", type="fixed")
    reads = {coords[0] for item, coords in m.cell_reads("fixed", month="Jan") if item == "spend"}
    assert reads == {"rent", "insurance"}


def test_a_check_can_use_the_filter_too(m):
    total(m, "fixed", type="fixed")
    m.add_check("FIXED-UNDER-LIMIT", coords={"month": tm.ANY},
                expect="lambda spend: sum(spend.sel(line=c) for c in spend.labels('line', type='fixed')) <= 1200")
    assert m.check().ok
    m.set_value("spend", {"line": "rent", "month": "Feb"}, 5000, SRC)
    assert not m.check().ok
