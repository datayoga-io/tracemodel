"""move_value: an entered value goes to other coordinates, and the old cell is not left behind."""

import pytest

import tracemodel as tm

SRC = {"document": "Rate card", "page": 2}


@pytest.fixture
def m():
    m = tm.Model()
    m.add_dimension("region", ["north", "south", "east"])
    m.add_dimension("month", tm.period_range("2026-01", periods=3, freq="M"))
    m.add_item("price", ("region", "month"))
    m.add_item("total", ("region",), formula=lambda price: price.sel(month="2026-01"))
    m.set_value("price", {"region": "north", "month": "2026-01"}, 10.0, SRC)
    m.set_value("price", {"region": "north", "month": "2026-02"}, 20.0)
    return m


def test_moves_the_value_and_its_source(m):
    m.move_value("price", {"region": "north", "month": "2026-01"}, {"region": "south", "month": "2026-01"})
    assert m.get("price", region="south", month="2026-01") == 10.0
    assert m.entry("price", region="south", month="2026-01").source == SRC
    with pytest.raises(tm.MissingValue):
        m.get("price", region="north", month="2026-01")
    assert len(m) == 2  # no stale cell


def test_moves_a_nil(m):
    m.set_value("price", {"region": "east", "month": "2026-03"}, tm.NIL)
    m.move_value("price", {"region": "east", "month": "2026-03"}, {"region": "east", "month": "2026-02"})
    assert m.entry("price", region="east", month="2026-02").value is tm.NIL
    assert len(m) == 3


def test_formulas_that_read_it_follow(m):
    m.move_value("price", {"region": "north", "month": "2026-01"}, {"region": "south", "month": "2026-01"})
    assert m.get("total", region="south") == 10.0
    with pytest.raises(tm.MissingValue):
        m.get("total", region="north")


def test_refuses_an_occupied_target_and_changes_nothing(m):
    before = [(e.item, e.coords, e.value) for e in m]
    with pytest.raises(tm.DefinitionError, match=r"already has a value.*clear_value"):
        m.move_value("price", {"region": "north", "month": "2026-01"}, {"region": "north", "month": "2026-02"})
    assert [(e.item, e.coords, e.value) for e in m] == before


def test_an_empty_source_says_there_is_nothing_to_move(m):
    with pytest.raises(tm.MissingValue, match="no value to move"):
        m.move_value("price", {"region": "east", "month": "2026-01"}, {"region": "south", "month": "2026-01"})


def test_a_calculated_cell_is_not_moved(m):
    with pytest.raises(tm.MissingValue, match=r"no value to move.*set_value"):
        m.move_value("total", {"region": "north"}, {"region": "south"})


def test_the_same_cell_is_refused(m):
    at = {"region": "north", "month": "2026-01"}
    with pytest.raises(tm.DefinitionError, match="same cell"):
        m.move_value("price", at, at)


def test_an_unknown_label_is_refused_and_the_value_stays(m):
    with pytest.raises(tm.UnknownCoord):
        m.move_value("price", {"region": "north", "month": "2026-01"}, {"region": "west", "month": "2026-01"})
    assert m.get("price", region="north", month="2026-01") == 10.0


def test_a_cell_formula_moves(m):
    m.set_value("price", {"region": "east", "month": "2026-01"}, lambda coords: 5.0, SRC)
    m.move_value("price", {"region": "east", "month": "2026-01"}, {"region": "east", "month": "2026-02"})
    assert m.get("price", region="east", month="2026-02") == 5.0


def test_is_recorded_and_replays(m):
    with m.recording() as ops:
        m.move_value("price", {"region": "north", "month": "2026-01"}, {"region": "south", "month": "2026-01"})
    assert [o.kind for o in ops] == ["value.set", "value.clear"]
    other = tm.Model.from_dict(m.to_dict())
    other.set_value("price", {"region": "north", "month": "2026-01"}, 10.0, SRC)
    other.set_value("price", {"region": "north", "month": "2026-02"}, 20.0)
    tm.ops.replay(other, ops)
    assert other.get("price", region="south", month="2026-01") == 10.0
    assert len(other) == len(m)


def test_a_read_only_model_refuses(m):
    m._readonly = "it is the model at commit 1"
    with pytest.raises(tm.DefinitionError, match="read-only"):
        m.move_value("price", {"region": "north", "month": "2026-01"}, {"region": "south", "month": "2026-01"})
