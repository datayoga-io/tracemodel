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
    "lambda spend: spend.sum()",
    "lambda spend: sum(spend.values())",
    "lambda spend: spend.mean()",
    "lambda spend: spend.total()",
])
def test_a_totalling_attribute_on_a_cell_says_how_to_total_across_a_dimension(m, source):
    message = refused(m, source)
    assert "a formula can't use ." in message
    assert "to total across a dimension, sum over its labels" in message
    assert 'sum(spend.sel(line=c) for c in spend.labels("line"))' in message


def test_the_hint_is_given_in_a_check_as_well(m):
    with pytest.raises(DefinitionError, match="sum over its labels"):
        m.add_check("TOTAL", coords={"month": tm.ANY}, expect="lambda spend: spend.sum() > 0")


def test_an_attribute_that_is_not_a_totalling_one_keeps_the_plain_message(m):
    message = refused(m, "lambda spend: spend.frobnicate()")
    assert "a formula can't use .frobnicate" in message
    assert "sum over its labels" not in message


def test_the_hint_does_not_appear_on_other_objects(m):
    # .sum on a list is not a cell: it is refused when the cell runs, with no advice about dimensions
    m.add_item("total", dims=("month",), dtype=float, formula="lambda spend: spend.labels('line').sum()")
    with pytest.raises(DefinitionError) as e:
        m.get("total", month="Jan")
    message = str(e.value)
    assert "a formula can't use .sum" in message
    assert "sum over its labels" not in message


def test_the_example_in_the_hint_runs_and_totals(m):
    message = refused(m, "lambda spend: spend.sum()")
    example = re.search(r"sum over its labels: (sum\(.*\))$", message).group(1)
    m.add_item("total", dims=("month",), dtype=float, formula=f"lambda spend: {example}")
    assert m.get("total", month="Jan") == 1550
