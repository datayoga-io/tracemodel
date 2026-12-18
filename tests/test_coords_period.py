"""coords["month"] on a time dimension is the cell's label, and also its period: no anchor item needed."""
from datetime import date

import pytest

import tracemodel as tm

S = {"doc": "test"}


def contract():
    m = tm.Model()
    m.add_dimension("month", tm.period_range("2026-01", periods=3, freq="M"))
    m.add_item("start", dims=(), dtype="date")
    m.add_item("end", dims=(), dtype="date")
    m.set_value("start", {}, "2026-01-15", S)
    m.set_value("end", {}, "2026-02-10", S)
    return m


def test_share_without_an_anchor_item():
    m = contract()
    m.add_item("share", dims=("month",), dtype=float,
               formula=lambda start, end, coords: coords["month"].overlap(start, end))
    assert m.get("share", month="2026-01") == pytest.approx(17 / 31)
    assert m.get("share", month="2026-02") == pytest.approx(10 / 28)
    assert m.get("share", month="2026-03") == 0


def test_the_period_dates_and_days():
    m = contract()
    m.add_item("days", dims=("month",), dtype=float, formula=lambda coords: coords["month"].days)
    m.add_item("first", dims=("month",), dtype="date", formula=lambda coords: coords["month"].start_time)
    m.add_item("last", dims=("month",), dtype="date", formula=lambda coords: coords["month"].end_time)
    assert [m.get("days", month=x) for x in ("2026-01", "2026-02")] == [31, 28]
    assert m.get("first", month="2026-02") == date(2026, 2, 1)
    assert m.get("last", month="2026-02") == date(2026, 2, 28)


def test_it_still_reads_as_its_label():
    m = contract()
    m.add_item("is_feb", dims=("month",), dtype=float, formula=lambda coords: 1.0 if coords["month"] == "2026-02" else 0.0)
    m.add_item("known", dims=("month",), dtype=str, formula=lambda coords: {"2026-02": "forecast"}.get(coords["month"], "actual"))
    m.add_item("year", dims=("month",), dtype=str, formula=lambda coords: coords["month"].startswith("2026"))
    assert [m.get("is_feb", month=x) for x in ("2026-01", "2026-02")] == [0.0, 1.0]
    assert [m.get("known", month=x) for x in ("2026-01", "2026-02")] == ["actual", "forecast"]


def test_a_date_can_be_compared_with_it():
    m = contract()
    m.add_item("started", dims=("month",), dtype=float,
               formula=lambda start, coords: 1.0 if coords["month"].start_time >= start else 0.0)
    m.add_item("holds", dims=("month",), dtype=float,
               formula=lambda start, coords: 1.0 if start in coords["month"] else 0.0)
    assert [m.get("started", month=x) for x in ("2026-01", "2026-02")] == [0.0, 1.0]
    assert [m.get("holds", month=x) for x in ("2026-01", "2026-02")] == [1.0, 0.0]


def test_changing_a_date_changes_the_share():
    m = contract()
    m.add_item("share", dims=("month",), dtype=float,
               formula=lambda start, end, coords: coords["month"].overlap(start, end))
    before = m.get("share", month="2026-01")
    m.set_value("start", {}, "2026-01-01", S)
    assert before != m.get("share", month="2026-01") == 1.0


def test_each_time_dimension_gives_its_own_period():
    m = contract()
    m.add_dimension("quarter", tm.period_range("2026Q1", periods=2, freq="Q"))
    m.add_item("both", dims=("month", "quarter"), dtype=float,
               formula=lambda coords: coords["month"].days + coords["quarter"].days)
    assert m.get("both", month="2026-02", quarter="2026Q1") == 28 + 90


def test_other_dimensions_are_unchanged():
    m = tm.Model()
    m.add_dimension("unit", ["a", "b"])
    m.add_dimension("day", ["2026-01-01"], dtype="date")
    m.add_item("what", dims=("unit", "day"), dtype=float,
               formula=lambda coords: 1.0 if coords["unit"] == "a" and coords["day"] == date(2026, 1, 1) else 0.0)
    assert m.get("what", unit="a", day="2026-01-01") == 1.0
    assert m.get("what", unit="b", day="2026-01-01") == 0.0
    m.add_item("bad", dims=("unit",), dtype=float, formula=lambda coords: coords["unit"].days)
    with pytest.raises(tm.errors.TraceModelError):
        m.get("bad", unit="a")


def test_the_anchor_way_still_works():
    m = contract()
    m.add_item("tick", dims=("month",), dtype=float)
    m.add_item("share", dims=("month",), dtype=float, formula=lambda tick, start, end: tick.period.overlap(start, end))
    for x in ("2026-01", "2026-02", "2026-03"):
        m.set_value("tick", {"month": x}, 0.0, S)
    assert m.get("share", month="2026-01") == pytest.approx(17 / 31)


def test_it_selects_a_cell_like_its_label():
    m = contract()
    m.add_item("fee", dims=("month",), dtype=float)
    for x, v in (("2026-01", 10.0), ("2026-02", 20.0), ("2026-03", 30.0)):
        m.set_value("fee", {"month": x}, v, S)
    m.add_item("same", dims=("month",), dtype=float, formula=lambda fee, coords: fee.sel(month=coords["month"]))
    assert [m.get("same", month=x) for x in ("2026-01", "2026-03")] == [10.0, 30.0]


def test_a_total_spread_over_the_days_of_the_contract():
    m = tm.Model()
    m.add_dimension("month", tm.period_range("2026-01", "2026-06", freq="M"))
    for name, dtype in (("start", "date"), ("end", "date"), ("total", float)):
        m.add_item(name, dims=(), dtype=dtype)
    m.set_value("start", {}, "2026-02-10", S)
    m.set_value("end", {}, "2026-04-20", S)
    m.set_value("total", {}, 9000, S)
    m.add_item("fee", dims=("month",), dtype=float,
               formula=lambda total, start, end, coords:
                   total * coords["month"].overlap(start, end) * coords["month"].days / ((end - start).days + 1))
    got = {x: m.get("fee", month=x) for x in ("2026-01", "2026-02", "2026-03", "2026-04", "2026-05")}
    assert got["2026-02"] == pytest.approx(9000 * 19 / 70)
    assert got["2026-03"] == pytest.approx(9000 * 31 / 70)
    assert got["2026-04"] == pytest.approx(9000 * 20 / 70)
    assert got["2026-01"] == got["2026-05"] == 0
    assert sum(got.values()) == pytest.approx(9000)


def test_a_text_item_can_hold_the_label_it_was_given():
    m = contract()
    m.add_item("name", dims=("month",), dtype=str, formula=lambda coords: coords["month"])
    got = m.get("name", month="2026-02")
    assert got == "2026-02" and type(got) is str
