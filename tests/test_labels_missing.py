"""Indexing labels() on a dimension with no labels yet leaves the cell missing, not an IndexError."""

import pytest

import tracemodel as tm

SRC = {"document": "Plan"}


def test_latest_period_formula_before_any_period_is_entered():
    m = tm.Model()
    m.add_dimension("account", open=True)
    m.add_dimension("year", open=True)
    m.add_item("balance", ("account", "year"))
    m.add_item("cash", ("account",))
    m.add_item("latest", ("account",),
               formula="lambda balance: balance.sel(year=balance.labels('year')[-1])")
    m.add_item("total", (),
               formula="lambda latest, cash: sum(latest.get(a, 0) + cash.get(a, 0) for a in cash.labels('account'))")

    m.set_value("cash", {"account": "Savings"}, 50, SRC)
    assert m.get("total") == 50
    with pytest.raises(tm.MissingValue):
        m.get("latest", account="Savings")

    m.set_value("balance", {"account": "Brokerage", "year": "2025"}, 100, SRC)
    assert m.get("total") == 150
    assert m.get("latest", account="Brokerage") == 100
    with pytest.raises(tm.MissingValue):
        m.get("latest", account="Savings")


def test_first_label_of_empty_labels_is_missing_and_works_once_a_label_exists():
    m = tm.Model()
    m.add_dimension("account", open=True)
    m.add_item("cash", ("account",))
    m.add_item("pick", (), formula="lambda cash: 1 if cash.labels('account')[0] else 0")
    with pytest.raises(tm.MissingValue):
        m.get("pick")
    m.set_value("cash", {"account": "Savings"}, 10, SRC)
    assert m.get("pick") == 1
