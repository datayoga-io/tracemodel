"""The worked example in docs/reference/formulas.md ("How a formula finds the cell it reads")."""

from datetime import date, timedelta

import pytest

import tracemodel as tm


def build():
    days = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(200)]
    m = tm.Model()
    m.add_dimension("contract", ["A", "B"])
    m.add_dimension("day", days, dtype="date")
    m.add_item("start", dims=("contract",), dtype="date")
    m.add_item("duration_days", dims=("contract",), dtype=float)
    m.add_item("total", dims=("contract",), dtype=float)
    m.add_item("end", dims=("contract",), dtype="date",
               formula=lambda start, duration_days: start + (duration_days - 1) * timedelta(days=1))
    m.add_item("payment", dims=("contract", "day"), dtype=float,
               formula=lambda total, duration_days, start, end, coords:
                   total / duration_days if start <= coords["day"] <= end else 0.0)
    src = {"doc": "t"}
    for c, st, n, t in [("A", "2026-03-01", 10, 1000), ("B", "2026-03-05", 5, 500)]:
        m.set_value("start", {"contract": c}, st, src)
        m.set_value("duration_days", {"contract": c}, n, src)
        m.set_value("total", {"contract": c}, t, src)
    return m


def test_each_contract_reads_its_own_cells():
    m = build()
    assert m.get("end", contract="A") == date(2026, 3, 10)
    assert m.get("end", contract="B") == date(2026, 3, 9)


def test_inputs_without_the_day_dimension_are_read_at_the_cells_contract():
    m = build()
    assert [m.get("payment", contract="A", day=d) for d in ("2026-03-03", "2026-03-10", "2026-03-11")] == [100, 100, 0]
    assert m.get("payment", contract="B", day="2026-03-03") == 0
    assert m.get("payment", contract="B", day="2026-03-09") == 100


def test_an_input_with_a_dimension_the_cell_lacks_is_refused():
    m = build()
    with pytest.raises(tm.DefinitionError, match=r"open in day.*\.sel\(day="):
        m.add_item("bad", dims=("contract",), dtype=float, formula=lambda payment: payment)


def test_total_across_a_dimension_and_missing_fact():
    m = build()
    m.add_item("paid", dims=("contract",), dtype=float,
               formula=lambda payment: sum(payment.sel(day=d) for d in payment.labels("day")))
    assert (m.get("paid", contract="A"), m.get("paid", contract="B")) == (1000, 500)
    m2 = tm.Model()
    m2.add_dimension("contract", ["A"])
    m2.add_item("start", dims=("contract",), dtype="date")
    m2.add_item("duration_days", dims=("contract",), dtype=float)
    m2.add_item("end", dims=("contract",), dtype="date",
                formula=lambda start, duration_days: start + (duration_days - 1) * timedelta(days=1))
    m2.set_value("start", {"contract": "A"}, "2026-03-01", {"doc": "t"})
    with pytest.raises(tm.MissingValue):
        m2.get("end", contract="A")
