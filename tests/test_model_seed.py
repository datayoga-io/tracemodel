"""Model.seed: a model with only the inputs of some cells loaded calculates those cells as the full model does."""

import pytest

import tracemodel as tm
from tracemodel.errors import MissingValue


def definition():
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2", "Q3"])
    m.add_item("sales", ("t",))
    m.add_item("cost", ("t",))
    m.add_item("margin", ("t",), formula=lambda x: x["sales"] - x["cost"])
    m.add_item("double", ("t",), formula=lambda x: x["margin"] * 2)
    m.add_item("total", (), formula=lambda x: sum(x["double"].sel(t=q) for q in ("Q1", "Q2", "Q3")))
    m.add_item("prev_sales", ("t",), formula=lambda x: x["sales"].lag("t"))
    return m


def full():
    m = definition()
    for t, s, c in (("Q1", 10, 4), ("Q2", 20, 5), ("Q3", 30, 6)):
        m.set_value("sales", {"t": t}, s, {"document": "d"})
        m.set_value("cost", {"t": t}, c, {"document": "d"})
    return m


def bare():
    return tm.Model.from_dict(definition().to_dict())


def test_seeded_inputs_calculate_a_formula_as_the_full_model_does():
    m = bare()
    m.seed(entered=[("sales", {"t": "Q2"}, 20), ("cost", {"t": "Q2"}, 5)])
    assert m.get("margin", t="Q2") == full().get("margin", t="Q2") == 15


def test_a_seeded_calculated_input_stands_in_for_its_own_inputs():
    m = bare()
    m.seed(calculated=[("margin", {"t": "Q1"}, 6)])   # sales and cost for Q1 are not loaded
    assert m.get("double", t="Q1") == 12


def test_a_formula_over_an_unloaded_cell_is_missing_not_wrong():
    m = bare()
    m.seed(entered=[("sales", {"t": "Q1"}, 10)])
    with pytest.raises(MissingValue):
        m.get("margin", t="Q1")


def test_a_seeded_missing_calculated_cell_is_missing():
    m = bare()
    m.seed(calculated=[("margin", {"t": "Q1"}, None)])
    with pytest.raises(MissingValue):
        m.get("double", t="Q1")


def test_seeding_records_nothing():
    m = bare()
    with m.recording() as journal:
        m.seed(entered=[("sales", {"t": "Q1"}, 10)])
    assert list(journal) == []


def test_an_entered_value_wins_over_the_items_formula():
    m = bare()
    m.seed(entered=[("margin", {"t": "Q1"}, 99)])
    assert m.get("margin", t="Q1") == 99


def test_a_lag_reads_the_seeded_previous_period():
    m = bare()
    m.seed(entered=[("sales", {"t": "Q1"}, 10)])
    assert m.get("prev_sales", t="Q2") == 10


def test_an_unknown_label_is_refused():
    m = bare()
    with pytest.raises(tm.errors.TraceModelError):
        m.seed(entered=[("sales", {"t": "Q9"}, 1)])


def test_every_formula_cell_of_a_small_model_matches_when_only_its_reads_are_seeded():
    reference = full()
    for item in ("margin", "double", "prev_sales"):
        for t in ("Q1", "Q2", "Q3"):
            m = bare()
            reads = reference.precedents(item, t=t) if reference.items[item].dims else reference.precedents(item)
            entered = []
            for r in reads:
                if reference.items[r.name].formula is None:
                    entered.append((r.name, r.coords, reference.get(r.name, **r.coords)))
            calc = [(r.name, r.coords, reference.get(r.name, **r.coords)) for r in reads if reference.items[r.name].formula is not None]
            m.seed(entered=entered, calculated=calc)
            try:
                expected = reference.get(item, t=t)
            except MissingValue:
                continue
            assert m.get(item, t=t) == expected, (item, t)
