"""An unbounded date dimension: any date is a label, so a schedule never falls off the end of a list."""
from datetime import date, timedelta

import pytest

import tracemodel as tm

S = {"doc": "test"}


def schedule():
    m = tm.Model()
    m.add_dimension("day", freq="D", unbounded=True)
    m.add_item("start", dims=(), dtype="date")
    m.add_item("duration_days", dims=(), dtype=float)
    m.add_item("total", dims=(), dtype=float)
    m.add_item("end", dims=(), dtype="date",
               formula=lambda start, duration_days: start + (duration_days - 1) * timedelta(days=1))
    m.add_item("payment", dims=("day",), dtype=float,
               formula=lambda total, duration_days, start, end, coords:
                   total / duration_days if start <= coords["day"] <= end else 0.0)
    m.set_value("start", {}, "2026-12-01", S)
    m.set_value("duration_days", {}, 92, S)
    m.set_value("total", {}, 9200, S)
    return m


def test_any_date_reads_without_a_declared_list():
    m = schedule()
    assert m.get("end") == date(2027, 3, 2)
    assert m.get("payment", day="2026-12-01") == pytest.approx(100)
    assert m.get("payment", day="2027-03-02") == pytest.approx(100)     # past the end of any one year
    assert m.get("payment", day="2027-03-03") == 0
    assert m.get("payment", day=date(2030, 1, 1)) == 0                  # a date works as well as text


def test_a_changed_fact_recalculates_cells_already_read():
    m = schedule()
    assert m.get("payment", day="2027-02-01") == pytest.approx(100)
    m.set_value("start", {}, "2027-03-01", S)
    assert m.get("payment", day="2027-02-01") == 0
    assert m.get("payment", day="2027-03-01") == pytest.approx(100)


def test_a_bad_label_is_refused_with_an_example():
    m = schedule()
    with pytest.raises(tm.errors.TraceModelError, match=r"2026-13-45.*e\.g\. '\d{4}-\d{2}-\d{2}'"):
        m.get("payment", day="2026-13-45")
    with pytest.raises(tm.errors.TraceModelError, match="not a date"):
        m.get("payment", day="March")


def test_a_list_of_calculated_cells_is_refused_and_says_how_to_read():
    m = schedule()
    with pytest.raises(tm.errors.DefinitionError, match=r"'day' is unbounded.*one at a time.*get\('payment', day="):
        m.table("payment")
    with pytest.raises(tm.errors.DefinitionError, match="unbounded"):
        m.cells(["payment"])


def test_entered_cells_take_their_dates_like_an_open_dimension():
    m = tm.Model()
    m.add_dimension("day", freq="D", unbounded=True)
    m.add_item("sales", dims=("day",), dtype=float)
    m.set_value("sales", {"day": "2026-03-02"}, 5.0, S)
    m.set_value("sales", {"day": "2031-07-09"}, 7.0, S)
    assert m.dimensions["day"].coords == ("2026-03-02", "2031-07-09")
    assert len(m.table("sales").rows) == 2                                # lists what was entered


def test_it_says_its_resolution():
    m = tm.Model()
    with pytest.raises(tm.errors.DefinitionError, match=r"needs its resolution.*freq=\"D\", unbounded=True"):
        m.add_dimension("day", unbounded=True)
    with pytest.raises(tm.errors.DefinitionError, match=r"takes \"D\".*\"M\".*\"Q\".*\"Y\""):
        m.add_dimension("week", freq="W", unbounded=True)
    with pytest.raises(tm.errors.DefinitionError, match=r"freq names the resolution of an unbounded dimension"):
        m.add_dimension("day", freq="D")
    with pytest.raises(tm.errors.DefinitionError, match="no list of labels"):
        m.add_dimension("day", ["2026-01-01"], freq="D", unbounded=True)
    day = m.add_dimension("day", freq="d", unbounded=True)          # any case, and dtype="date" is implied
    assert (day.freq, day.dtype, day.unbounded) == ("D", "date", True)


def test_lag_is_the_previous_day():
    m = tm.Model()
    m.add_dimension("day", freq="D", unbounded=True)
    m.add_item("sales", dims=("day",), dtype=float)
    m.add_item("yesterday", dims=("day",), dtype=float, formula=lambda sales: sales.lag("day"))
    m.set_value("sales", {"day": "2026-03-01"}, 5.0, S)
    m.set_value("sales", {"day": "2026-03-02"}, 8.0, S)
    assert m.get("yesterday", day="2026-03-02") == 5.0
    assert m.get("yesterday", day="2026-03-03") == 8.0      # the day before, entered or not in a list
    m.add_item("last_year", dims=("day",), dtype=float, formula=lambda sales: sales.lag("day", 366))
    m.set_value("sales", {"day": "2027-03-02"}, 1.0, S)
    assert m.get("last_year", day="2027-03-02") == 5.0       # 2026-03-01 is 366 days before 2027-03-02


def test_it_survives_saving_and_loading(tmp_path):
    m = schedule()
    m.save(tmp_path / "m.json")
    m.to_jsonl(tmp_path / "m.jsonl")
    again = tm.load(tmp_path / "m.json")
    assert again.dimensions["day"].unbounded and again.dimensions["day"].freq == "D"
    again.load_jsonl(tmp_path / "m.jsonl")
    assert again.get("payment", day="2027-03-02") == pytest.approx(100)


def test_closed_and_open_dimensions_are_unchanged():
    m = tm.Model()
    m.add_dimension("day", ["2026-01-01", "2026-01-02"], dtype="date")
    m.add_dimension("unit", open=True)
    assert not m.dimensions["day"].unbounded and not m.dimensions["unit"].unbounded
    m.add_item("x", dims=("day",), dtype=float)
    with pytest.raises(tm.errors.UnknownCoord):
        m.set_value("x", {"day": "2026-02-01"}, 1.0, S)
