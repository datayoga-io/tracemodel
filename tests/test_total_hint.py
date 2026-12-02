"""A formula that reaches for .sum() on a cell is told how to total across a dimension."""

import re

import pytest

import tracemodel as tm
from tracemodel.errors import DefinitionError

SRC = {"document": "Bank statement", "section": "1"}


@pytest.fixture
def m():
    m = tm.Model()
    m.add_dimension("line", ["rent", "food", "fuel"])
    m.add_dimension("month", ["Jan", "Feb"])
    m.add_item("spend", dims=("line", "month"), dtype=float)
    for month in ("Jan", "Feb"):
        for line, amount in [("rent", 1000), ("food", 400), ("fuel", 150)]:
            m.set_value("spend", {"line": line, "month": month}, amount, SRC)
    return m


def refused(m, source):
    with pytest.raises(DefinitionError) as e:
        m.add_item("total", dims=("month",), dtype=float, formula=source)
    return str(e.value)


@pytest.mark.parametrize("source", [
    "lambda x: x['spend'].sum()",
    "lambda x: sum(x['spend'].values())",
    "lambda x: x['spend'].mean()",
    "lambda x: x['spend'].total()",
    "lambda x: len(x['spend'].items())",
])
def test_a_totalling_attribute_on_a_cell_says_how_to_total_across_a_dimension(m, source):
    message = refused(m, source)
    assert "a formula can't use ." in message
    assert "to total across a dimension, sum over its labels" in message
    assert 'x.labels("dim")' in message


def test_x_sum_gets_the_hint_too(m):
    assert "sum over its labels" in refused(m, "lambda x: x.sum('spend')")


def test_the_hint_is_given_in_a_check_as_well(m):
    with pytest.raises(DefinitionError, match="sum over its labels"):
        m.add_check("TOTAL", coords={"month": tm.ANY}, expect="lambda x: x['spend'].sum() > 0")


def test_an_attribute_that_is_not_a_totalling_one_keeps_the_plain_message(m):
    message = refused(m, "lambda x: x['spend'].frobnicate()")
    assert "a formula can't use .frobnicate" in message
    assert "sum over its labels" not in message


def test_the_hint_does_not_appear_on_other_objects(m):
    # .sum on a list is not a cell: it is refused as before, with no advice about dimensions
    message = refused(m, "lambda x: x.labels('line').sum()")
    assert "a formula can't use .sum" in message
    assert "sum over its labels" not in message


def test_the_example_in_the_hint_runs_and_totals(m):
    message = refused(m, "lambda x: x['spend'].sum()")
    example = re.search(r"sum over its labels: (sum\(.*\))$", message).group(1)
    example = example.replace('x["item"]', 'x["spend"]').replace('sel(dim=c)', 'sel(line=c)').replace('x.labels("dim")', 'x.labels("line")')
    m.add_item("total", dims=("month",), dtype=float, formula=f"lambda x: {example}")
    assert m.get("total", month="Jan") == 1550
