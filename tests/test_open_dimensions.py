"""Open dimensions gain labels from set_value; date dimensions hold ISO dates as labels."""

import json
import time
from datetime import date, datetime

import pytest

import tracemodel as tm
from tracemodel import lineage
from tracemodel.formula import Formula
from tracemodel.store import open_store


@pytest.fixture
def m():
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_dimension("purchase_date", open=True, dtype="date")
    m.add_item("amount", ("purchase_date", "supplier"))
    return m


def test_a_new_label_on_an_open_dimension_is_added_and_the_value_reads_back(m):
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    assert m.dimensions["supplier"].coords == ("supplier1",)
    assert m.dimensions["purchase_date"].coords == ("2026-01-05",)
    assert m.get("amount", purchase_date="2026-01-05", supplier="supplier1") == 100


def test_labels_arrive_in_the_order_they_are_entered(m):
    m.set_value("amount", {"purchase_date": "2026-02-10", "supplier": "supplier2"}, 200)
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier2"}, 50)
    assert m.dimensions["supplier"].coords == ("supplier2", "supplier1")
    assert m.dimensions["purchase_date"].coords == ("2026-02-10", "2026-01-05")


def test_an_open_dimension_starts_empty_and_saves_and_loads_open(m, tmp_path):
    assert m.dimensions["supplier"].coords == ()
    assert m.dimensions["supplier"].open
    m.save(tmp_path / "m.json")
    again = tm.load(tmp_path / "m.json")
    assert again.dimensions["supplier"].open and again.dimensions["supplier"].coords == ()
    assert again.dimensions["purchase_date"].dtype == "date"
    again.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    assert again.dimensions["supplier"].coords == ("supplier1",)


def test_a_closed_dimension_still_needs_coords_and_is_not_open():
    m = tm.Model()
    with pytest.raises(tm.DefinitionError, match="has no coords"):
        m.add_dimension("supplier")
    dim = m.add_dimension("region", ["north"])
    assert not dim.open and dim.dtype is None
    assert "open" not in m.to_dict()["dimensions"][0] and "dtype" not in m.to_dict()["dimensions"][0]


def test_a_closed_dimension_rejects_an_unknown_label_as_before():
    m = tm.Model()
    m.add_dimension("supplier", ["supplier1"])
    m.add_item("amount", ("supplier",))
    with pytest.raises(tm.UnknownCoord, match="'supplier2' is not a coord of 'supplier'"):
        m.set_value("amount", {"supplier": "supplier2"}, 100)
    assert m.dimensions["supplier"].coords == ("supplier1",)


def test_a_date_dimension_takes_a_date_a_datetime_and_an_iso_string_as_one_label(m):
    for when, value in (("2026-03-14", 100), (date(2026, 3, 14), 200), (datetime(2026, 3, 14, 9, 30), 300)):
        m.set_value("amount", {"purchase_date": when, "supplier": "supplier1"}, value)
    assert m.dimensions["purchase_date"].coords == ("2026-03-14",)
    assert m.get("amount", purchase_date=date(2026, 3, 14), supplier="supplier1") == 300
    assert m.entry("amount", purchase_date="2026-03-14", supplier="supplier1").coords["purchase_date"] == "2026-03-14"


@pytest.mark.parametrize("bad", ["14/03/2026", "20260314", "2026-02-30", "2026-03-14T09:30", 20260314])
def test_a_date_dimension_rejects_other_formats(m, bad):
    with pytest.raises(tm.InvalidValue, match="YYYY-MM-DD"):
        m.set_value("amount", {"purchase_date": bad, "supplier": "supplier1"}, 100)
    assert m.dimensions["purchase_date"].coords == ()
    assert m.dimensions["supplier"].coords == ()   # nothing was added


def test_a_closed_date_dimension_normalizes_its_coords():
    m = tm.Model()
    dim = m.add_dimension("day", [date(2026, 3, 14), "2026-03-15", datetime(2026, 3, 16)], dtype="date")
    assert dim.coords == ("2026-03-14", "2026-03-15", "2026-03-16")
    m.add_item("amount", ("day",))
    m.set_value("amount", {"day": date(2026, 3, 15)}, 100)
    with pytest.raises(tm.UnknownCoord):
        m.set_value("amount", {"day": "2026-03-17"}, 100)
    with pytest.raises(tm.DefinitionError, match="YYYY-MM-DD"):
        tm.Model().add_dimension("day", ["14/03/2026"], dtype="date")
    m.add_coords("day", [date(2026, 3, 17)])
    assert m.dimensions["day"].coords[-1] == "2026-03-17"


def test_dtype_and_open_are_checked():
    with pytest.raises(tm.DefinitionError, match="dtype"):
        tm.Model().add_dimension("day", ["a"], dtype="number")
    with pytest.raises(tm.DefinitionError, match="open"):
        tm.Model().add_dimension("region", tm.Hierarchy(["/eu"]), open=True)
    with pytest.raises(tm.DefinitionError, match="date"):
        tm.Model().add_dimension("month", tm.period_range("2026-01", periods=2), dtype="date")


def test_re_adding_with_a_different_open_flag_is_refused():
    m = tm.Model()
    m.add_dimension("supplier", ["supplier1"], open=True)
    m.add_dimension("supplier", ["supplier1"], open=True)   # the same: a no-op
    with pytest.raises(tm.DefinitionError, match="different"):
        m.add_dimension("supplier", ["supplier1"])


def test_a_failed_set_value_adds_no_label(m):
    with pytest.raises(tm.InvalidValue):
        m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, "a lot")
    assert m.dimensions["supplier"].coords == () and m.dimensions["purchase_date"].coords == ()


def test_a_total_over_an_open_item_follows_a_new_label():
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_item("paid", ("supplier",))
    m.add_item("total", (), formula=lambda paid: sum(paid.sel(supplier=s) for s in paid.labels("supplier")))
    m.set_value("paid", {"supplier": "supplier1"}, 100)
    m.set_value("paid", {"supplier": "supplier2"}, 200)
    assert m.get("total") == 300
    m.set_value("paid", {"supplier": "supplier3"}, 50)
    assert m.get("total") == 350


def test_a_new_label_is_recorded_and_replays(m):
    with m.recording() as ops:
        m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    assert [op.kind for op in ops] == ["coords.add", "coords.add", "value.set"]
    other = tm.Model.from_dict(json.loads(json.dumps(_empty_definition())))
    tm.ops.replay(other, ops)
    assert other.get("amount", purchase_date="2026-01-05", supplier="supplier1") == 100


def test_a_repo_keeps_open_and_date_dimensions(tmp_path):
    repo = tm.Repo.open(tmp_path, "modeler")
    repo.model.add_dimension("supplier", open=True)
    repo.model.add_dimension("purchase_date", open=True, dtype="date")
    repo.model.add_item("amount", ("purchase_date", "supplier"))
    repo.commit("dimensions")
    repo.model.set_value("amount", {"purchase_date": date(2026, 1, 5), "supplier": "supplier1"}, 100)
    repo.commit("a purchase")
    again = tm.Repo.open(tmp_path, "modeler")
    assert again.model.dimensions["purchase_date"].dtype == "date"
    assert again.model.dimensions["supplier"].open
    assert again.model.get("amount", purchase_date="2026-01-05", supplier="supplier1") == 100
    repo.model.set_value("amount", {"purchase_date": "2026-02-10", "supplier": "supplier2"}, 200)
    repo.discard()
    assert repo.model.dimensions["supplier"].coords == ("supplier1",)


def test_values_save_and_load_with_their_new_labels(m, tmp_path):
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    m.save(tmp_path / "m.json")
    m.to_jsonl(tmp_path / "v.jsonl")
    again = tm.load(tmp_path / "m.json")
    again.load_jsonl(tmp_path / "v.jsonl")
    assert again.get("amount", purchase_date="2026-01-05", supplier="supplier1") == 100


def test_a_store_keeps_open_and_date_dimensions(m, tmp_path):
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    m.to_jsonl(tmp_path / "v.jsonl")
    rows = [json.loads(x) for x in (tmp_path / "v.jsonl").read_text().splitlines()]
    with open_store(tmp_path / "s.store", write=True) as store:
        store.import_model("purchases", m.to_dict(), rows)
        dims = {d["name"]: d for d in store.definition("purchases")["dimensions"]}
        assert dims["supplier"]["open"] is True and dims["purchase_date"]["dtype"] == "date"
        again = store.repo("purchases").model
    assert again.dimensions["purchase_date"].open and again.dimensions["purchase_date"].dtype == "date"
    assert again.get("amount", purchase_date="2026-01-05", supplier="supplier1") == 100


def _empty_definition():
    m = tm.Model()
    m.add_dimension("supplier", open=True)
    m.add_dimension("purchase_date", open=True, dtype="date")
    m.add_item("amount", ("purchase_date", "supplier"))
    return m.to_dict()


def _facts(n, suppliers):
    """n facts, each on a new date, over `suppliers` suppliers."""
    start = date(2000, 1, 1).toordinal()
    return [({"purchase_date": date.fromordinal(start + i), "supplier": f"supplier{i % suppliers}"}, float(i))
            for i in range(n)]


def test_entering_facts_on_new_labels_takes_time_in_proportion_to_them(m):
    facts, chunk = _facts(20_000, 2_000), 2_000
    times = []
    for start in range(0, len(facts), chunk):
        started = time.perf_counter()
        for coords, value in facts[start:start + chunk]:
            m.set_value("amount", coords, value)
        times.append(time.perf_counter() - started)
    assert len(m.dimensions["purchase_date"].coords) == 20_000 and len(m.dimensions["supplier"].coords) == 2_000
    assert times[-1] < 3 * times[0], f"the last {chunk} facts took {times[-1]:.3f}s, the first {times[0]:.3f}s"


def test_a_new_label_is_recorded_as_the_label_appended_not_the_whole_dimension(m):
    for coords, value in _facts(100, 10):
        m.set_value("amount", coords, value)
    with m.recording() as ops:
        m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier99"}, 1)
    assert [op.to_data() for op in ops[:2]] == [
        {"kind": "coords.add", "key": "purchase_date", "old": {"name": "purchase_date"},
         "new": {"name": "purchase_date", "append": ["2026-01-05"]}},
        {"kind": "coords.add", "key": "supplier", "old": {"name": "supplier"},
         "new": {"name": "supplier", "append": ["supplier99"]}},
    ]


def test_new_labels_undo_in_reverse(m):
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    with m.recording() as ops:
        m.set_value("amount", {"purchase_date": "2026-01-06", "supplier": "supplier2"}, 200)
        m.add_coords("supplier", [("supplier3", "Third supplier", {"kind": "new"})])
    for op in reversed(ops):
        tm.ops.apply(m, tm.ops.invert(op))
    assert m.dimensions["supplier"].coords == ("supplier1",)
    assert m.dimensions["purchase_date"].coords == ("2026-01-05",)
    assert "supplier3" not in m.dimensions["supplier"].descriptions
    assert [e.value for e in m] == [100]
    for op in ops:  # and redo
        tm.ops.apply(m, op)
    assert m.dimensions["supplier"].coords == ("supplier1", "supplier2", "supplier3")
    assert m.dimensions["supplier"]["supplier3"].attrs == {"kind": "new"}
    assert m.get("amount", purchase_date="2026-01-06", supplier="supplier2") == 200


def test_a_refused_value_takes_back_only_its_own_new_labels(m):
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    supplier = m.dimensions["supplier"]
    with m.recording() as ops, pytest.raises(tm.InvalidValue):
        m.set_value("amount", {"purchase_date": "2026-01-06", "supplier": "supplier2"}, "a lot")
    assert ops == []
    assert supplier.coords == ("supplier1",) and "supplier2" not in supplier
    assert m.dimensions["purchase_date"].coords == ("2026-01-05",)
    m.set_value("amount", {"purchase_date": "2026-01-07", "supplier": "supplier3"}, 300)
    assert supplier.coords == ("supplier1", "supplier3") and supplier.index["supplier3"] == 1
    assert m.get("amount", purchase_date="2026-01-07", supplier="supplier3") == 300


def test_a_rolled_back_transaction_takes_back_the_labels_it_added(m):
    m.set_value("amount", {"purchase_date": "2026-01-05", "supplier": "supplier1"}, 100)
    with pytest.raises(RuntimeError), m.transaction():
        for coords, value in _facts(50, 5):
            m.set_value("amount", coords, value)
        raise RuntimeError("stop")
    assert m.dimensions["supplier"].coords == ("supplier1",)
    assert m.dimensions["purchase_date"].coords == ("2026-01-05",)
    assert len(list(m)) == 1
    m.set_value("amount", {"purchase_date": "2026-01-06", "supplier": "supplier2"}, 200)
    assert m.dimensions["supplier"].coords == ("supplier1", "supplier2")


def test_appended_labels_replay_into_another_model_and_through_a_repo(m, tmp_path):
    with m.recording() as ops:
        for coords, value in _facts(30, 4):
            m.set_value("amount", coords, value)
    other = tm.Model.from_dict(_empty_definition())
    tm.ops.replay(other, ops)
    assert other.dimensions["supplier"].coords == m.dimensions["supplier"].coords
    assert other.dimensions["purchase_date"].coords == m.dimensions["purchase_date"].coords
    tm.ops.replay(other, ops)  # labels it already has are not added again
    assert other.dimensions["supplier"].coords == m.dimensions["supplier"].coords
    repo = tm.Repo.open(tmp_path, "modeler")
    tm.ops.replay(repo.model, [tm.Op("dimension.add", d["name"], None, d) for d in _empty_definition()["dimensions"]]
                  + [tm.Op("item.add", "amount", None, _empty_definition()["items"][0])])
    repo.commit("dimensions")
    tm.ops.replay(repo.model, ops)
    repo.commit("purchases")
    again = tm.Repo.open(tmp_path, "modeler")
    assert again.model.dimensions["supplier"].coords == m.dimensions["supplier"].coords
    assert again.model.get("amount", purchase_date="2000-01-30", supplier="supplier1") == 29


def test_a_coords_add_recorded_with_the_whole_dimension_still_applies_and_undoes(m):
    op = tm.Op("coords.add", "supplier", {"name": "supplier", "open": True, "coords": []},
               {"name": "supplier", "open": True, "coords": ["supplier1", ["supplier2", "Second supplier"]]})
    tm.ops.apply(m, op)
    assert m.dimensions["supplier"].coords == ("supplier1", "supplier2")
    assert m.dimensions["supplier"]["supplier2"].description == "Second supplier"
    tm.ops.apply(m, tm.ops.invert(op))
    assert m.dimensions["supplier"].coords == ()


def test_a_lag_on_an_open_dimension_is_refused_not_read_in_entry_order():
    # Labels on an open dimension are in entry order, so lag("year") would read 2023 as the year before 2025.
    m = tm.Model()
    m.add_dimension("year", [], open=True)
    m.add_item("sales", ("year",), float)
    m.add_item("growth", ("year",), float, formula="lambda sales: sales / sales.lag('year') - 1")
    m.set_value("sales", {"year": "2024"}, 120.0)
    m.set_value("sales", {"year": "2023"}, 100.0)
    m.set_value("sales", {"year": "2025"}, 150.0)
    with pytest.raises(tm.DefinitionError, match="entry order"):
        m.get("growth", year="2025")


def test_a_lag_on_an_open_dimension_is_refused_by_the_static_lineage_too():
    # The lineage reads a formula from its source before any cell exists: it refuses the same lag, at definition.
    m = tm.Model()
    m.add_dimension("year", [], open=True)
    m.add_item("sales", ("year",), float)
    with pytest.raises(tm.DefinitionError, match="entry order"):
        lineage.analyse(Formula("lambda sales: sales.lag('year')"), m, None, ("year",))
    with pytest.raises(tm.DefinitionError, match="entry order"):
        lineage.analyse(Formula("lambda sales: sales.lead('year')"), m, None, ("year",))
