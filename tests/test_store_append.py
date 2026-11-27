"""The write path of the DuckDB store: what a change does to calculated values, and what it must not do."""

import threading
from datetime import date

import pytest

duckdb = pytest.importorskip("duckdb")

import tracemodel as tm
from tracemodel.store import UnknownModel
from tracemodel.store.duck import DuckStore


@pytest.fixture
def store(tmp_path):
    with DuckStore(tmp_path / "w.duckdb", write=True) as s:
        yield s


def model():
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("a", ("t",))
    m.add_item("b", ("t",), formula='lambda x: 10 / x["a"]')   # missing when a is 0
    m.add_item("c", ("t",), formula='lambda x: x["b"] + 1')
    m.add_item("d", ("t",), formula='lambda x: x["a"] * 2')
    return m.to_dict()


def r(item, t, value, **extra):
    return {"line_item": item, "coords": {"t": t}, "value": value, "source": {"d": "w"}, **extra}


def got(store, *items):
    return {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells("m", items or ["a", "b", "c", "d"])}


@pytest.fixture
def loaded(store):
    store.import_model("m", model(), [r("a", "Q1", 2), r("a", "Q2", 5)])
    return store


def test_a_cell_that_becomes_missing_leaves_no_stale_value_and_its_dependents_follow(loaded):
    assert got(loaded)[("c", "Q1")] == 6
    loaded.append("m", [r("a", "Q1", 0)])
    now = got(loaded)
    assert ("b", "Q1") not in now and ("c", "Q1") not in now        # b divides by zero: missing, and so is c
    assert now[("d", "Q1")] == 0 and now[("b", "Q2")] == 2
    loaded.append("m", [r("a", "Q1", 5)])
    assert got(loaded)[("c", "Q1")] == 3                              # and it comes back


def test_an_appended_cell_formula_is_calculated_and_its_dependents_follow(loaded):
    loaded.append("m", [{"line_item": "b", "coords": {"t": "Q1"}, "formula": "lambda x: 100", "source": {"d": "w"}}])
    now = got(loaded)
    assert now[("b", "Q1")] == 100 and now[("c", "Q1")] == 101
    loaded.append("m", [r("a", "Q1", 1)])                              # a later change to a does not touch it
    assert got(loaded)[("b", "Q1")] == 100


def test_a_cell_formula_replaced_by_a_value_stops_being_calculated(loaded):
    loaded.append("m", [{"line_item": "b", "coords": {"t": "Q1"}, "formula": "lambda x: 100", "source": {}}])
    loaded.append("m", [r("b", "Q1", 7)])
    cells = [c for c in loaded.read_cells("m", ["b"]) if c["coords"] == {"t": "Q1"}]
    assert [c["v"] for c in cells] == [7]                             # one row, the entered one
    loaded.append("m", [r("a", "Q1", 1)])
    assert got(loaded)[("b", "Q1")] == 7 and got(loaded)[("c", "Q1")] == 8


def test_an_entered_value_over_a_formula_is_listed_once(loaded):
    loaded.append("m", [r("d", "Q1", 99)])
    assert [c["v"] for c in loaded.read_cells("m", ["d"]) if c["coords"] == {"t": "Q1"}] == [99]
    loaded.append("m", [r("a", "Q1", 4)])
    assert [c["v"] for c in loaded.read_cells("m", ["d"]) if c["coords"] == {"t": "Q1"}] == [99]


def test_two_rows_for_one_cell_in_a_write_take_the_last(loaded):
    loaded.append("m", [r("a", "Q1", 4), r("a", "Q1", 9)])
    assert got(loaded)[("a", "Q1")] == 9 and got(loaded)[("d", "Q1")] == 18


def test_a_bad_row_leaves_the_file_as_it_was(loaded):
    before = got(loaded)
    with pytest.raises(tm.errors.TraceModelError):
        loaded.append("m", [r("a", "Q1", 3), r("a", "Q9", 1)])
    assert got(loaded) == before and loaded.commits("m") == [(1, "")]


def test_a_write_to_an_unknown_model_is_refused(store):
    with pytest.raises(UnknownModel):
        store.append("nope", [r("a", "Q1", 1)])


def test_names_with_dots_and_quotes_are_just_names(store):
    m = tm.Model()
    m.add_dimension("a.b", ["it's", "x y"])
    m.add_item("n", ("a.b",))
    m.add_item("twice", ("a.b",), formula='lambda x: x["n"] * 2')
    store.import_model("m", m.to_dict(), [{"line_item": "n", "coords": {"a.b": "it's"}, "value": 3, "source": {}}])
    store.append("m", [{"line_item": "n", "coords": {"a.b": "x y"}, "value": 4, "source": {}}])
    cell = store.read_cell("m", "twice", {"a.b": "x y"})
    assert cell["v"] == 8 and cell["reads"][0]["v"] == 4
    assert store.read_cell("m", "n", {"a.b": "it's"})["history"][0]["value"] == 3


def test_a_date_item_calculates_from_its_stored_text(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("start", ("t",), dtype=date)
    m.add_item("end", ("t",), dtype=date, formula='lambda x: x["start"] + timedelta(days=30)')
    store.import_model("m", m.to_dict(), [{"line_item": "start", "coords": {"t": "Q1"}, "value": "2026-01-01", "source": {}}])
    assert [c["v"] for c in store.read_cells("m", ["end"])] == ["2026-01-31"]
    store.append("m", [{"line_item": "start", "coords": {"t": "Q1"}, "value": "2026-03-01", "source": {}}])
    assert [c["v"] for c in store.read_cells("m", ["end"])] == ["2026-03-31"]


def test_two_stores_on_one_file_never_share_a_commit_number(tmp_path):
    path = tmp_path / "shared.duckdb"
    with DuckStore(path, write=True) as one:
        one.import_model("m", model(), [r("a", "Q1", 2)])
        two = DuckStore(path, write=True)
        numbers, errors = [], []

        def write(s, v):
            try:
                numbers.append(s.append("m", [r("a", "Q1", v)]))
            except Exception as e:   # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=write, args=(s, v)) for s, v in ((one, 3), (two, 4), (one, 5), (two, 6))]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert not errors and sorted(numbers) == [2, 3, 4, 5]
        two.close()


def test_a_failed_load_keeps_the_model_it_would_have_replaced(store):
    store.import_model("m", model(), [r("a", "Q1", 2)])
    with pytest.raises(ValueError):
        store.import_model("m", model(), [{"line_item": "a", "coords": {"nope": "Q1"}, "value": 1, "source": {}}])
    assert got(store)[("a", "Q1")] == 2


def test_a_write_does_not_load_the_model(loaded, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a write replayed the model")
    monkeypatch.setattr(DuckStore, "repo", boom)
    monkeypatch.setattr(DuckStore, "cells", boom)
    loaded.append("m", [r("a", "Q1", 3)])
    assert got(loaded)[("c", "Q1")] == 10 / 3 + 1


def test_a_check_goes_from_passing_to_failing_and_back(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("a", ("t",))
    m.add_item("b", ("t",), formula='lambda x: x["a"] * 2')
    m.add_check("small", 'lambda x: x["b"] < 10', coords={"t": "Q1"})
    store.import_model("m", m.to_dict(), [r("a", "Q1", 1)])
    assert store.check_failures("m") == []
    store.append("m", [r("a", "Q1", 9)])
    (failure,) = store.check_failures("m")
    assert failure["check_id"] == "small" and failure["at"] == {"t": "Q1"} and "18" in failure["why"]
    store.append("m", [r("a", "Q1", 2)])
    assert store.check_failures("m") == []


def test_an_item_over_the_size_cap_is_refused_rather_than_left_untracked(store, monkeypatch):
    from tracemodel.store import duck
    monkeypatch.setattr(duck, "MAX_CALC_CELLS", 1)
    with pytest.raises(ValueError, match="over the limit"):
        store.import_model("m", model(), [r("a", "Q1", 2), r("a", "Q2", 5)])
    assert store.models() == []                                       # and nothing of it was kept


def test_a_write_looks_at_the_same_cells_whatever_the_size_of_the_model(tmp_path, monkeypatch):
    """The cells a one-cell write classifies and the calculated rows it adds do not grow with the model."""
    seen, edge_deletes = [], []
    from tracemodel.store import calc
    original = calc._classify
    monkeypatch.setattr(DuckStore, "_drop_edges", lambda self, name, keys: edge_deletes.append(len(keys)))

    def count(reader, d, keys, kinds):
        seen.append(len(keys))
        return original(reader, d, keys, kinds)

    monkeypatch.setattr(calc, "_classify", count)
    sizes = {}
    for companies in (4, 40):
        m = tm.Model()
        m.add_dimension("t", ["Q1", "Q2", "Q3"])
        m.add_dimension("s", [f"c{i}" for i in range(companies)])
        m.add_item("a", ("t", "s"))
        m.add_item("b", ("t", "s"), formula='lambda x: x["a"] * 2')
        m.add_item("c", ("t", "s"), formula='lambda x: x["b"].lag("t") + 1')
        rows = [{"line_item": "a", "coords": {"t": t, "s": f"c{i}"}, "value": 1, "source": {}}
                for t in ("Q1", "Q2", "Q3") for i in range(companies)]
        with DuckStore(tmp_path / f"{companies}.duckdb", write=True) as s:
            s.import_model("m", m.to_dict(), rows)
            seen.clear()
            s.append("m", [{"line_item": "a", "coords": {"t": "Q1", "s": "c0"}, "value": 5, "source": {}}])
            written = s.con.execute("SELECT count(*) FROM calc WHERE model = 'm' AND commit_id = 2").fetchone()[0]
            sizes[companies] = (sum(seen), written)
    assert sizes[4] == sizes[40]
    assert edge_deletes == []      # a plain value write never scans the dependency graph to rewrite edges


def test_a_second_connection_that_replaced_the_model_is_seen_by_the_first(tmp_path):
    path = tmp_path / "v.duckdb"
    with DuckStore(path, write=True) as a:
        a.import_model("m", model(), [r("a", "Q1", 2)])
        a.append("m", [r("a", "Q1", 3)])
        b = DuckStore(path, write=True)
        redefined = tm.Model()
        redefined.add_dimension("t", ["Q1", "Q2"])
        redefined.add_item("a", ("t",))
        redefined.add_item("d", ("t",), formula='lambda x: x["a"] * 100')
        b.import_model("m", redefined.to_dict(), [r("a", "Q1", 1)])
        a.append("m", [r("a", "Q1", 3)])
        assert [c["v"] for c in a.read_cells("m", ["d"])] == [300]
        b.close()


def test_more_commit_messages_than_commits_with_cells_still_reads(store):
    store.import_model("m", model(), [r("a", "Q1", 2)], commits=["one", "two", "three"])
    assert got(store, "a") == {("a", "Q1"): 2} and store.commits("m")[-1] == (3, "three")
    store.append("m", [r("a", "Q1", 4)])
    assert got(store, "d")[("d", "Q1")] == 8


def test_a_loop_through_cell_formulas_is_refused(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("p", ("t",))
    m.add_item("q", ("t",))
    store.import_model("m", m.to_dict(), [r("p", "Q1", 1)])
    store.append("m", [{"line_item": "p", "coords": {"t": "Q1"}, "formula": 'lambda x: x["q"]', "source": {}}])
    with pytest.raises(tm.errors.DefinitionError, match="circular"):
        store.append("m", [{"line_item": "q", "coords": {"t": "Q1"}, "formula": 'lambda x: x["p"]', "source": {}}])
    assert store.repo("m") and store.commits("m") == [(1, ""), (2, "")]   # the file is still one the model loads


def test_read_cell_of_a_formula_cell_with_no_value_says_calculated(loaded):
    loaded.append("m", [r("a", "Q1", 0)])                             # b divides by zero: no value
    cell = loaded.read_cell("m", "b", {"t": "Q1"})
    assert cell["kind"] == "calc" and cell["v"] is None and cell["reads"][0]["item"] == "a"


def test_any_error_in_a_formula_is_that_cells_error_not_the_writes(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("a", ("t",))
    m.add_item("b", ("t",), formula='lambda x: [1, 2][int(x["a"])]')
    store.import_model("m", m.to_dict(), [r("a", "Q1", 1)])
    store.append("m", [r("a", "Q1", 5)])
    (cell,) = [c for c in store.read_cells("m", ["b"])]
    assert "IndexError" in cell["err"]


def test_reading_a_cell_while_writing_does_not_disturb_the_write(loaded):
    stop = threading.Event()

    def read():
        while not stop.is_set():
            loaded.read_cell("m", "c", {"t": "Q2"})

    t = threading.Thread(target=read)
    t.start()
    try:
        for v in range(1, 40):
            loaded.append("m", [r("a", "Q1", v)])
    finally:
        stop.set()
        t.join()
    assert [c["v"] for c in loaded.read_cells("m", ["d"]) if c["coords"] == {"t": "Q1"}] == [78]


def test_a_batch_writes_each_cell_once_even_when_an_input_errors(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("a", ("t",))
    m.add_item("e", ("t",), formula='lambda x: [1][int(x["a"])]')     # IndexError for a = 5
    m.add_item("z", ("t",), formula='lambda x: x["e"] + 1')
    store.import_model("m", m.to_dict(), [r("a", "Q1", 5), r("a", "Q2", 0)])
    rows = store.con.execute("SELECT item, ckey, count(*) FROM calc WHERE model = 'm' GROUP BY ALL HAVING count(*) > 1").fetchall()
    assert rows == []
    assert store.con.execute("SELECT count(*) FROM (SELECT dst_item, dst_key, src_item, src_key, count(*) FROM edge WHERE model = 'm' "
                             "GROUP BY ALL HAVING count(*) > 1)").fetchone()[0] == 0
