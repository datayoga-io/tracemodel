"""labels(dim, first, last): the dates of an unbounded dimension, from one to another, so a schedule can be totalled."""
from datetime import date, timedelta

import pytest

import tracemodel as tm

S = {"doc": "test"}


def contract(start="2026-12-01"):
    m = tm.Model()
    m.add_dimension("day", freq="D", unbounded=True)
    for name, dtype in (("start", "date"), ("duration_days", float), ("total", float)):
        m.add_item(name, dims=(), dtype=dtype)
    m.add_item("end", dims=(), dtype="date",
               formula=lambda start, duration_days: start + (duration_days - 1) * timedelta(days=1))
    m.add_item("payment", dims=("day",), dtype=float,
               formula=lambda total, duration_days, start, end, coords:
                   total / duration_days if start <= coords["day"] <= end else 0.0)
    m.add_item("paid", dims=(), dtype=float,
               formula=lambda payment, start, end: sum(payment.sel(day=d) for d in payment.labels("day", start, end)))
    m.set_value("start", {}, start, S)
    m.set_value("duration_days", {}, 92, S)
    m.set_value("total", {}, 9200, S)
    return m


def test_a_schedule_past_the_end_of_any_year_is_totalled():
    m = contract("2026-12-01")                      # runs to 2027-03-02
    assert m.get("paid") == pytest.approx(9200)


def test_changing_a_fact_changes_the_total_already_read():
    m = contract()
    assert m.get("paid") == pytest.approx(9200)
    m.set_value("total", {}, 4600, S)
    assert m.get("paid") == pytest.approx(4600)
    m.set_value("start", {}, "2031-01-15", S)
    assert m.get("paid") == pytest.approx(4600)
    m.set_value("duration_days", {}, 46, S)
    assert m.get("paid") == pytest.approx(4600)


def test_each_contract_is_totalled_over_its_own_dates():
    m = tm.Model()
    m.add_dimension("day", freq="D", unbounded=True)
    m.add_dimension("contract", ["c1", "c2"])
    for name, dtype in (("start", "date"), ("end", "date"), ("total", float)):
        m.add_item(name, dims=("contract",), dtype=dtype)
    m.add_item("days", dims=("contract",), dtype=float, formula=lambda start, end: (end - start).days + 1)
    m.add_item("payment", dims=("contract", "day"), dtype=float,
               formula=lambda total, days, start, end, coords: total / days if start <= coords["day"] <= end else 0.0)
    m.add_item("paid", dims=("contract",), dtype=float,
               formula=lambda payment, start, end: sum(payment.sel(day=d) for d in payment.labels("day", start, end)))
    for c, (a, b, t) in {"c1": ("2026-03-01", "2026-03-10", 1000.0), "c2": ("2030-12-25", "2031-01-05", 600.0)}.items():
        m.set_value("start", {"contract": c}, a, S)
        m.set_value("end", {"contract": c}, b, S)
        m.set_value("total", {"contract": c}, t, S)
    assert m.get("paid", contract="c1") == pytest.approx(1000)
    assert m.get("paid", contract="c2") == pytest.approx(600)


def test_a_window_that_is_too_short_is_caught_by_a_check():
    m = contract()
    m.add_item("window_paid", dims=(), dtype=float,
               formula=lambda payment: sum(payment.sel(day=d) for d in payment.labels("day", "2026-12-01", "2026-12-31")))
    m.add_check("PAID_IN_FULL", lambda window_paid, total: abs(window_paid - total) < 0.01)
    assert m.get("window_paid") == pytest.approx(3100)
    assert not m.check().ok


def test_the_range_is_inclusive_and_gives_dates():
    m = contract()
    m.add_item("n", dims=(), dtype=float, formula=lambda payment, start: len(payment.labels("day", start, start + timedelta(days=2))))
    m.add_item("first", dims=(), dtype="date", formula=lambda payment, start: payment.labels("day", start, start + timedelta(days=2))[0])
    m.add_item("last", dims=(), dtype="date", formula=lambda payment, start: payment.labels("day", start, start + timedelta(days=2))[-1])
    m.add_item("none", dims=(), dtype=float, formula=lambda payment, start: len(payment.labels("day", start + timedelta(days=1), start)))
    assert m.get("n") == 3
    assert (m.get("first"), m.get("last")) == (date(2026, 12, 1), date(2026, 12, 3))
    assert m.get("none") == 0


def test_the_ends_may_be_dates_or_text():
    m = contract()
    m.add_item("a", dims=(), dtype=float, formula=lambda payment: len(payment.labels("day", "2026-02-27", "2026-03-02")))
    m.add_item("b", dims=(), dtype=float, formula=lambda payment: len(payment.labels("day", date(2024, 2, 27), date(2024, 3, 1))))
    assert m.get("a") == 4
    assert m.get("b") == 4                              # 2024 is a leap year


def test_a_calculated_item_over_an_unbounded_dimension_needs_a_range():
    m = contract()
    with pytest.raises(tm.errors.DefinitionError, match=r"'payment'.*unbounded.*labels\('day', start, end\)"):
        m.add_item("bad", dims=(), dtype=float, formula=lambda payment: sum(payment.sel(day=d) for d in payment.labels("day")))


def test_an_entered_item_lists_the_dates_it_was_entered_at():
    m = tm.Model()
    m.add_dimension("day", freq="D", unbounded=True)
    m.add_item("sales", dims=("day",), dtype=float)
    m.add_item("total_sales", dims=(), dtype=float, formula=lambda sales: sum(sales.sel(day=d) for d in sales.labels("day")))
    m.set_value("sales", {"day": "2031-07-09"}, 7.0, S)
    m.set_value("sales", {"day": "2026-03-02"}, 5.0, S)
    assert m.get("total_sales") == 12.0
    m.set_value("sales", {"day": "2040-01-01"}, 1.0, S)
    assert m.get("total_sales") == 13.0                 # a new date reaches a total already read


def test_a_range_is_only_for_an_unbounded_dimension():
    m = tm.Model()
    m.add_dimension("day", ["2026-01-01", "2026-01-02"], dtype="date")
    m.add_item("sales", dims=("day",), dtype=float)
    with pytest.raises(tm.errors.DefinitionError, match=r"range of dates is for an unbounded dimension"):
        m.add_item("t", dims=(), dtype=float, formula=lambda sales: len(sales.labels("day", "2026-01-01", "2026-01-02")))


def test_a_huge_range_stops_with_a_message_not_a_hang():
    m = contract()
    m.add_item("huge", dims=(), dtype=float,
               formula=lambda payment: sum(payment.sel(day=d) for d in payment.labels("day", "1900-01-01", "9999-12-31")))
    with pytest.raises(tm.errors.DefinitionError, match="steps of work"):
        m.get("huge")
