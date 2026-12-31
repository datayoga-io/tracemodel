"""Unbounded months, quarters and years: any period is a label, named by its freq, as days are."""
from datetime import date

import pytest

import tracemodel as tm

S = {"doc": "test"}


def spread(freq="M", start="2026-02-10", end="2027-04-20", total=9000.0):
    m = tm.Model()
    m.add_dimension("period", freq=freq, unbounded=True)
    m.add_item("start", dims=(), dtype="date")
    m.add_item("end", dims=(), dtype="date")
    m.add_item("total", dims=(), dtype=float)
    m.add_item("payment", dims=("period",), dtype=float,
               formula=lambda total, start, end, coords:
                   total * coords["period"].overlap(start, end) * coords["period"].days / ((end - start).days + 1))
    m.add_item("paid", dims=(), dtype=float,
               formula=lambda payment, start, end: sum(payment.sel(period=p) for p in payment.labels("period", start, end)))
    m.set_value("start", {}, start, S)
    m.set_value("end", {}, end, S)
    m.set_value("total", {}, total, S)
    return m


def test_a_schedule_over_months_totals_with_no_list_of_months():
    m = spread("M")                                  # 15 months, Feb 2026 to Apr 2027
    assert m.get("paid") == pytest.approx(9000)
    days = (date(2027, 4, 20) - date(2026, 2, 10)).days + 1
    assert m.get("payment", period="2026-02") == pytest.approx(9000 * 19 / days)
    assert m.get("payment", period="2031-07") == 0   # any month reads


def test_quarters_and_years():
    assert spread("Q").get("paid") == pytest.approx(9000)
    assert spread("Y").get("paid") == pytest.approx(9000)
    q = spread("Q")
    assert q.get("payment", period="2026Q2") > 0 and q.get("payment", period="2026Q1") > 0
    assert q.get("payment", period="2029Q4") == 0


def test_a_fiscal_year_is_named_by_its_freq():
    m = spread("Q-SEP", start="2026-01-15", end="2026-06-30")       # Jan to Mar is FY2026 Q2, Apr to Jun is Q3
    assert m.get("payment", period="2026Q2") > 0 and m.get("payment", period="2026Q3") > 0
    assert m.get("payment", period="2026Q1") == 0
    assert m.get("paid") == pytest.approx(9000)


def test_a_bad_label_is_refused_with_an_example():
    m = spread("M")
    for bad in ("2026-7", "March", "2026-03-14", "2026Q1"):
        with pytest.raises(tm.errors.UnknownCoord, match=r"not a month of 'period'.*e\.g\. '2026-03'"):
            m.get("payment", period=bad)
    with pytest.raises(tm.errors.UnknownCoord, match=r"e\.g\. '2026Q1'"):
        spread("Q").get("payment", period="2026-03")


def test_a_changed_fact_reaches_the_total():
    m = spread("M")
    assert m.get("paid") == pytest.approx(9000)
    m.set_value("end", {}, "2031-01-31", S)
    assert m.get("paid") == pytest.approx(9000)
    m.set_value("total", {}, 100.0, S)
    assert m.get("paid") == pytest.approx(100)


def test_the_ends_may_be_dates_labels_or_periods():
    m = spread("M")
    m.add_item("a", dims=(), dtype=float, formula=lambda payment: len(payment.labels("period", "2026-11", "2027-02")))
    m.add_item("b", dims=(), dtype=float, formula=lambda payment: len(payment.labels("period", date(2026, 11, 30), date(2027, 2, 1))))
    m.add_item("c", dims=(), dtype=float, formula=lambda payment: len(payment.labels("period", "2026-11-30", "2027-02-01")))
    m.add_item("none", dims=(), dtype=float, formula=lambda payment: len(payment.labels("period", "2027-02", "2026-11")))
    assert (m.get("a"), m.get("b"), m.get("c"), m.get("none")) == (4, 4, 4, 0)


def test_the_range_gives_labels_that_are_also_periods():
    m = spread("M")
    m.add_item("first_days", dims=(), dtype=float, formula=lambda payment: payment.labels("period", "2026-02", "2026-04")[1].days)
    assert m.get("first_days") == 31                     # March
    m.add_item("first", dims=(), dtype=str, formula=lambda payment: payment.labels("period", "2026-12", "2027-01")[1])
    assert m.get("first") == "2027-01"                   # across a year end


def test_a_period_of_another_freq_is_refused():
    m = spread("M")
    m.add_item("odd", dims=(), dtype=float, formula=lambda payment: len(payment.labels("period", "2026Q1", "2026Q2")))
    with pytest.raises(tm.errors.TraceModelError, match=r"month"):
        m.get("odd")


def test_lag_is_the_previous_period():
    m = tm.Model()
    m.add_dimension("month", freq="M", unbounded=True)
    m.add_item("sales", dims=("month",), dtype=float)
    m.add_item("before", dims=("month",), dtype=float, formula=lambda sales: sales.lag("month"))
    m.add_item("year_ago", dims=("month",), dtype=float, formula=lambda sales: sales.lag("month", 12))
    m.set_value("sales", {"month": "2025-12"}, 5.0, S)
    m.set_value("sales", {"month": "2026-01"}, 8.0, S)
    assert m.get("before", month="2026-01") == 5.0       # across a year end
    assert m.get("before", month="2026-02") == 8.0
    m.set_value("sales", {"month": "2027-01"}, 1.0, S)
    assert m.get("year_ago", month="2027-01") == 8.0


def test_an_entered_item_lists_its_periods_in_order():
    m = tm.Model()
    m.add_dimension("month", freq="M", unbounded=True)
    m.add_item("sales", dims=("month",), dtype=float)
    m.add_item("count", dims=(), dtype=float, formula=lambda sales: len(sales.labels("month")))
    m.add_item("first", dims=(), dtype=str, formula=lambda sales: sales.labels("month")[0])
    m.set_value("sales", {"month": "2031-07"}, 7.0, S)
    m.set_value("sales", {"month": "2026-03"}, 5.0, S)
    assert m.get("count") == 2 and m.get("first") == "2026-03"
    assert m.dimensions["month"].coords == ("2031-07", "2026-03")      # as entered, as an open dimension keeps them


def test_period_reads_through_an_input_on_an_unbounded_dimension():
    m = tm.Model()
    m.add_dimension("month", freq="M", unbounded=True)
    m.add_item("start", dims=(), dtype="date")
    m.add_item("fee", dims=("month",), dtype=float)
    m.add_item("billed", dims=("month",), dtype=float, formula=lambda fee, start: fee * fee.period.overlap(start, None))
    m.set_value("start", {}, "2026-03-16", S)
    m.set_value("fee", {"month": "2026-03"}, 31.0, S)
    assert m.get("billed", month="2026-03") == pytest.approx(16)


def test_a_calculated_item_over_it_needs_a_range():
    m = spread("M")
    with pytest.raises(tm.errors.DefinitionError, match=r"periods.*get\('payment', period='2026-03'\)"):
        m.table("payment")
    with pytest.raises(tm.errors.DefinitionError, match=r"'payment'.*unbounded.*labels\('period', start, end\)"):
        m.add_item("bad", dims=(), dtype=float, formula=lambda payment: sum(payment.sel(period=p) for p in payment.labels("period")))


def test_it_says_which_freqs_it_takes():
    m = tm.Model()
    for freq in ("W", "H", "Y-SEP-SAT", "Y-SEP-SAT-LAST-4", "Q-SEP-SAT-LAST-5", "nonsense"):
        with pytest.raises(tm.errors.DefinitionError, match=r"freq.*\"D\".*\"M\".*\"Q\".*\"Y\""):
            m.add_dimension("p", freq=freq, unbounded=True)
    assert m.add_dimension("a", freq="m", unbounded=True).freq == "M"
    assert m.add_dimension("b", freq="A", unbounded=True).freq == "Y"
    assert m.add_dimension("c", freq="Q-SEP", unbounded=True).freq == "Q-SEP"
    assert m.add_dimension("d", freq="y-jan-sat-nearest", unbounded=True).freq == "Y-JAN-SAT-NEAREST"
    assert m.add_dimension("e", freq="Q-SEP-SAT-LAST-1", unbounded=True).freq == "Q-SEP-SAT-LAST"


@pytest.mark.parametrize("freq, longer, last_day, days, following, first_day, days_after", [
    ("Y-SEP-SAT-LAST", "2023", date(2023, 9, 30), 371, "2024", date(2023, 10, 1), 364),
    ("Q-SEP-SAT-LAST", "2023Q1", date(2022, 12, 31), 98, "2023Q2", date(2023, 1, 1), 91),
    ("Q-SEP-SAT-LAST-4", "2023Q4", date(2023, 9, 30), 98, "2024Q1", date(2023, 10, 1), 91),
])
def test_a_53rd_week_ends_on_its_day(freq, longer, last_day, days, following, first_day, days_after):
    m = tm.Model()
    m.add_dimension("period", freq=freq, unbounded=True)
    m.add_item("on", dims=(), dtype="date")
    m.add_item("days", dims=("period",), dtype=float, formula=lambda coords: coords["period"].days)
    m.add_item("days_before", dims=("period",), dtype=float, formula=lambda days: days.lag("period"))
    m.add_item("days_after", dims=("period",), dtype=float, formula=lambda days: days.lead("period"))
    m.add_item("held_by", dims=(), dtype=str, formula=lambda days, on: days.labels("period", on, on)[0])
    assert (m.get("days", period=longer), m.get("days", period=following)) == (days, days_after)
    assert m.get("days_before", period=following) == days and m.get("days_after", period=longer) == days_after
    m.set_value("on", {}, last_day, S)
    assert m.get("held_by") == longer
    m.set_value("on", {}, first_day, S)
    assert m.get("held_by") == following


def test_the_extra_week_is_in_the_quarter_the_freq_names(tmp_path):
    """FY2023 has 53 weeks. With "-4" its fourth quarter has 14 of them, and its first has 13."""
    m = tm.Model()
    m.add_dimension("first", freq="Q-SEP-SAT-LAST", unbounded=True)
    m.add_dimension("fourth", freq="Q-SEP-SAT-LAST-4", unbounded=True)
    m.save(tmp_path / "m.json")
    for model in (m, tm.load(tmp_path / "m.json")):      # the quarter is saved with the freq
        first, fourth = model.dimensions["first"], model.dimensions["fourth"]
        assert [first.period(f"2023Q{q}").days for q in (1, 2, 3, 4)] == [98, 91, 91, 91]
        assert [fourth.period(f"2023Q{q}").days for q in (1, 2, 3, 4)] == [91, 91, 91, 98]
        assert date(2022, 12, 31) in first.period("2023Q1") and date(2022, 12, 31) in fourth.period("2023Q2")


@pytest.mark.parametrize("freq", ["Y-SEP-SAT-LAST", "Q-SEP-SAT-LAST", "Q-SEP-SAT-LAST-4", "Q-JAN-SAT-NEAREST-4"])
def test_a_schedule_over_52_53_week_periods_totals(freq):
    m = spread(freq, start="2022-10-10", end="2024-02-20")          # through the 53-week FY2023
    assert m.get("paid") == pytest.approx(9000)


def test_it_survives_saving_and_loading(tmp_path):
    m = spread("Q-SEP")
    m.save(tmp_path / "m.json")
    m.to_jsonl(tmp_path / "m.jsonl")
    again = tm.load(tmp_path / "m.json")
    assert again.dimensions["period"].freq == "Q-SEP" and again.dimensions["period"].unbounded
    again.load_jsonl(tmp_path / "m.jsonl")
    assert again.get("paid") == pytest.approx(9000)


def test_a_definition_file_from_before_52_53_week_freqs_loads_unchanged(tmp_path):
    before = """{
  "format": "tracemodel/2",
  "dimensions": [
    {"name": "day", "unbounded": true, "freq": "D", "dtype": "date", "coords": []},
    {"name": "month", "unbounded": true, "freq": "M", "coords": []},
    {"name": "quarter", "unbounded": true, "freq": "Q-SEP", "coords": []},
    {"name": "year", "unbounded": true, "freq": "Y", "coords": []},
    {
      "name": "fy",
      "time": {"freq": "Y-SEP-SAT-LAST", "first": "2023", "label": "FY{year}"},
      "coords": ["FY2023", "FY2024"]
    },
    {
      "name": "fq",
      "time": {"freq": "Q-SEP-SAT-LAST-4", "first": "2023Q4"},
      "coords": ["2023Q4", "2024Q1"]
    }
  ],
  "items": [{"name": "sales", "dims": ["quarter"], "dtype": "float"}],
  "checks": []
}
"""
    (tmp_path / "before.json").write_text(before, encoding="utf-8")
    m = tm.load(tmp_path / "before.json")
    assert [m.dimensions[d].freq for d in ("day", "month", "quarter", "year")] == ["D", "M", "Q-SEP", "Y"]
    assert m.dimensions["fy"].period("FY2023").days == 371 and m.dimensions["fq"].period("2023Q4").days == 98
    m.save(tmp_path / "after.json")
    assert (tmp_path / "after.json").read_text(encoding="utf-8") == before
