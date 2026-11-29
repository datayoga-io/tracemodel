"""The SQLite store: models kept in a file, written like Excel, read back as repos, with a log that can rebuild the file."""

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date

import pytest

import tracemodel as tm
from tracemodel.errors import DefinitionError
from tracemodel.store import NotCalculated, Store, UnknownModel
from tracemodel.store.persistent import LogProblem, PersistentStore


def build():
    """A small model with a formula and a check, made up for these tests."""
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2", "Q3"])
    m.add_item("sales", ("t",), description="Sales")
    m.add_item("cost", ("t",))
    m.add_item("margin", ("t",), formula=lambda x: x["sales"] - x["cost"])
    m.add_check("margin_positive", lambda x: x["margin"] > 0, coords={"t": "Q1"}, description="margin stays above zero")
    for t, sales, cost in (("Q1", 100, 60), ("Q2", 120, 70), ("Q3", 90, 95)):
        m.set_value("sales", {"t": t}, sales, {"document": "Report", "page": 3})
        m.set_value("cost", {"t": t}, cost, {"document": "Report"})
    return m


def parts(model, tmp_path, name="m"):
    """A model as the two files `tm` writes: its definition, and one row per value."""
    model.to_jsonl(tmp_path / f"{name}.jsonl")
    rows = [json.loads(line) for line in (tmp_path / f"{name}.jsonl").read_text().splitlines()]
    return model.to_dict(), rows


def values_of(model, tmp_path):
    model.to_jsonl(tmp_path / "v.jsonl")
    return {(r["line_item"], r["coords"]["t"]): r["value"] for r in (json.loads(x) for x in (tmp_path / "v.jsonl").read_text().splitlines())}


def sort_rows(rows):
    return sorted(rows, key=lambda r: json.dumps([r["line_item"], r["coords"]]))


@pytest.fixture
def store(tmp_path):
    with PersistentStore(tmp_path / "models.sqlite", write=True) as s:
        yield s


def sql(store, text, *args):
    """A query on the file, from outside the store."""
    con = sqlite3.connect(store.path)
    try:
        return con.execute(text, args).fetchall()
    finally:
        con.close()


def version_of(store, name):
    """The id the layout keys a model's cells by."""
    return sql(store, "SELECT def_version FROM model WHERE name = ?", name)[0][0]


def keys_of(store, name, rows):
    """(item id, coordinate id) rows of the layout's tables as (item, labels), for tests that look at what a write stored."""
    with store._read() as cur:
        d = store._definition(name, cur)
        return store._layout._shape(cur, d.version).keys_of(cur, list(rows), writer=False)


def read_plan(store, *args, **kwargs):
    """The query plans of the statements a `read_cells` runs on the cell tables."""
    seen: list[str] = []
    real = store._read

    @contextmanager
    def spying():
        with real() as cur:
            cur.set_trace_callback(seen.append)
            yield cur

    store._read = spying
    try:
        got = store.read_cells(*args, **kwargs)
    finally:
        store._read = real
    con = sqlite3.connect(store.path)
    try:
        return got, [" ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + x)) for x in seen if "FROM coord_" in x and "cell e" in x]
    finally:
        con.close()


# == a model goes in and comes out as the same model ==
def test_a_model_comes_back_the_same(store, tmp_path):
    original = build()
    definition, rows = parts(original, tmp_path)
    assert store.import_model("built", definition, rows) == len(rows)
    back = store.repo("built").model
    assert back.to_dict() == definition
    back.to_jsonl(tmp_path / "back.jsonl")
    again = [json.loads(line) for line in (tmp_path / "back.jsonl").read_text().splitlines()]
    assert sort_rows(again) == sort_rows(rows)


def test_calculated_cells_follow_through_the_store(store, tmp_path):
    original = build()
    store.import_model("built", *parts(original, tmp_path))
    back = store.repo("built").model
    assert back.get("margin", t="Q2") == original.get("margin", t="Q2") == 50
    assert [f.check.id for f in back.check().failures] == [f.check.id for f in original.check().failures]


def test_nil_missing_and_every_kind_of_value(store, tmp_path):
    m = tm.Model()
    m.add_dimension("t", ["A", "B", "C", "D"])
    for name, dtype in (("n", float), ("count", int), ("s", str), ("d", "date")):
        m.add_item(name, ("t",), dtype=dtype)
    src = {"document": "Doc"}
    m.set_value("n", {"t": "A"}, 1.5, src)
    m.set_value("n", {"t": "B"}, tm.NIL, src)
    m.set_value("count", {"t": "A"}, 4_000_000_000_000, src)
    m.set_value("s", {"t": "A"}, "text", src)
    m.set_value("d", {"t": "A"}, date(2026, 1, 31), src)
    store.import_model("kinds", *parts(m, tmp_path))
    back = store.repo("kinds").model
    got = values_of(back, tmp_path)
    assert got[("n", "A")] == 1.5 and got[("n", "B")] is None and ("n", "C") not in got
    assert back.get("count", t="A") == 4_000_000_000_000 and back.get("s", t="A") == "text"
    assert back.get("d", t="A") == date(2026, 1, 31)


def test_a_missing_cell_is_not_a_nil_cell(store, tmp_path):
    m = tm.Model()
    m.add_dimension("t", ["A", "B"])
    m.add_item("n", ("t",))
    m.set_value("n", {"t": "A"}, tm.NIL, {"document": "Doc"})
    store.import_model("m", *parts(m, tmp_path))
    assert values_of(store.repo("m").model, tmp_path) == {("n", "A"): None}
    assert store.read_cells("m", ["n"]) == [{"item": "n", "coords": {"t": "A"}, "v": None, "nil": True}]


# == the file ==
def test_a_later_commit_wins_and_the_earlier_value_stays(store, tmp_path):
    m = tm.Model()
    m.add_dimension("t", ["A"])
    m.add_item("n", ("t",))
    m.set_value("n", {"t": "A"}, 1, {"document": "Doc"})
    store.import_model("m", *parts(m, tmp_path))
    store.append("m", [{"line_item": "n", "coords": {"t": "A"}, "value": 2, "source": {"document": "Doc"}}])
    assert store.repo("m").model.get("n", t="A") == 2
    assert sql(store, "SELECT count(*) FROM version")[0][0] == 2     # nothing was overwritten
    assert sql(store, "SELECT count(*) FROM cell")[0][0] == 1        # and the current value is one row


def test_models_are_listed_and_reimporting_replaces(store, tmp_path):
    store.import_model("first", *parts(build(), tmp_path, "a"), title="First model")
    small = tm.Model()
    small.add_dimension("t", ["A"])
    small.add_item("n", ("t",))
    small.set_value("n", {"t": "A"}, 1, {"document": "Doc"})
    store.import_model("second", *parts(small, tmp_path, "b"))
    listed = store.models()
    assert [m["name"] for m in listed] == ["first", "second"] and listed[0]["title"] == "First model"
    assert listed[1] == {"name": "second", "title": "second", "dimensions": 1, "items": 1, "checks": 0, "cells": 1}
    store.import_model("first", *parts(small, tmp_path, "c"))
    assert [(m["name"], m["cells"]) for m in store.models()] == [("first", 1), ("second", 1)]
    assert sql(store, "SELECT count(*) FROM dimension WHERE model = 'first'")[0][0] == 1


def test_a_model_that_is_not_there(store):
    with pytest.raises(UnknownModel):
        store.repo("nope")


def test_a_folder_of_a_run_is_imported_under_its_name(store, tmp_path):
    run = tmp_path / "run42"
    run.mkdir()
    definition, rows = parts(build(), tmp_path)
    (run / "model.json").write_text(json.dumps(definition))
    (run / "values.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert store.import_run(run) == "run42"
    assert store.models()[0]["cells"] == len(rows)


def test_a_file_opened_to_read_cannot_be_changed(store, tmp_path):
    path = store.path
    store.import_model("m", *parts(build(), tmp_path))
    store.close()
    reader = PersistentStore(path)
    with pytest.raises(PermissionError):
        reader.append("m", [])
    with pytest.raises(PermissionError):
        reader.import_model("x", build().to_dict(), [])
    with pytest.raises(sqlite3.OperationalError), reader._read() as con:
        con.execute("DELETE FROM cell")
    assert reader.models()[0]["name"] == "m" and reader.keep_log


def test_other_files_are_refused(tmp_path):
    with pytest.raises(FileNotFoundError):
        PersistentStore(tmp_path / "missing.sqlite")
    other = tmp_path / "other.sqlite"
    c = sqlite3.connect(other)
    c.execute("CREATE TABLE x(a INT)")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="not a tracemodel store"):
        PersistentStore(other)
    with pytest.raises(ValueError, match="not a tracemodel store"):
        PersistentStore(other, write=True)
    text = tmp_path / "text.sqlite"
    text.write_text("not a database at all" * 50)
    with pytest.raises(ValueError, match="not a tracemodel store"):
        PersistentStore(text)


def test_a_definition_in_another_format_is_refused(store):
    with pytest.raises(ValueError, match="not a tracemodel definition"):
        store.import_model("m", {"format": "other", "dimensions": [], "items": [], "checks": []}, [])


# == commits ==
def test_each_commit_is_kept_and_a_restated_cell_has_history(store, tmp_path):
    m = tm.Model()
    m.add_dimension("t", ["A", "B"])
    m.add_item("n", ("t",))
    m.set_value("n", {"t": "A"}, 1, {"document": "r1"})
    m.set_value("n", {"t": "B"}, 5, {"document": "r1"})
    definition, rows = parts(m, tmp_path)
    for r in rows:
        r["commit"] = 1
    rows.append({"line_item": "n", "coords": {"t": "A"}, "value": 2, "source": {"document": "r2"}, "commit": 2})
    store.import_model("m", definition, rows, commits=["Report 1", "Report 2"])
    assert store.commits("m") == [(1, "Report 1"), (2, "Report 2")]
    repo = store.repo("m")
    assert [c.message for c in repo.log()] == ["Report 2", "Report 1"]
    assert repo.model.get("n", t="A") == 2 and repo.model.get("n", t="B") == 5
    assert sorted(v.value["value"] for v in repo.history("n", t="A")) == [1, 2]
    assert len(store.cells("m")) == 2 and len(store.cells("m", commit=1)) == 2 and len(store.cells("m", commit=2)) == 1
    assert {c["source"]["document"] for c in store.cells("m")} == {"r1", "r2"}      # the current row carries its latest source


def test_the_persistent_store_is_a_store(store):
    assert isinstance(store, Store)


# == asking without loading the model ==
def small_model():
    """sales and cost by quarter, margin calculated, and a check that margin stays above zero in Q2 (it does not)."""
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("sales", ("t",))
    m.add_item("cost", ("t",))
    m.add_item("margin", ("t",), formula='lambda x: x["sales"] - x["cost"]')
    m.add_check("margin_positive", 'lambda x: x["margin"] > 0', coords={"t": "Q2"})
    for name, (a, x, b, y) in {"sales": ("Q1", 10, "Q2", 3), "cost": ("Q1", 4, "Q2", 9)}.items():
        m.set_value(name, {"t": a}, x, {"document": "Report"})
        m.set_value(name, {"t": b}, y, {"document": "Report"})
    return m


def test_calculated_values_are_kept_and_read_without_the_model(store, tmp_path):
    store.import_model("m", *parts(small_model(), tmp_path))
    got = {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells("m", ["sales", "margin"])}
    assert got == {("sales", "Q1"): 10, ("sales", "Q2"): 3, ("margin", "Q1"): 6, ("margin", "Q2"): -6}
    assert all(c["item"] == "cost" for c in store.read_cells("m", ["cost"]))
    assert store.read_cells("m", []) == []


def test_a_cell_says_what_is_behind_it(store, tmp_path):
    store.import_model("m", *parts(small_model(), tmp_path))
    calc = store.read_cell("m", "margin", {"t": "Q1"})
    assert calc["kind"] == "calc" and calc["v"] == 6 and calc["formula"] == "lambda x: x['sales'] - x['cost']"
    assert sorted((r["item"], r["v"]) for r in calc["reads"]) == [("cost", 4), ("sales", 10)]
    entered = store.read_cell("m", "sales", {"t": "Q2"})
    assert entered["kind"] == "entered" and entered["v"] == 3 and entered["formula"] is None
    assert entered["source"] == {"document": "Report"} and [h["value"] for h in entered["history"]] == [3]
    with pytest.raises(tm.UnknownItem):
        store.read_cell("m", "nope", {})
    with pytest.raises(ValueError, match="takes coords"):
        store.read_cell("m", "sales", {"x": "Q1"})


def test_failing_checks_are_kept(store, tmp_path):
    store.import_model("m", *parts(small_model(), tmp_path))
    (failure,) = store.check_failures("m")
    assert failure["check_id"] == "margin_positive" and failure["at"] == {"t": "Q2"} and failure["why"] == "-6 against 0"


def test_reimporting_replaces_what_was_worked_out(store, tmp_path):
    store.import_model("m", *parts(small_model(), tmp_path))
    fixed = small_model()
    fixed.set_value("sales", {"t": "Q2"}, 30, {"document": "Report"})
    store.import_model("m", *parts(fixed, tmp_path, "again"))
    assert store.check_failures("m") == []
    assert {c["coords"]["t"]: c["v"] for c in store.read_cells("m", ["margin"])} == {"Q1": 6, "Q2": 21}


# == a write works out what it touches, so a read only reads ==
def row(item, t, value):
    return {"line_item": item, "coords": {"t": t}, "value": value, "source": {"document": "Update"}}


def test_a_write_recalculates_what_it_touches_and_a_read_finds_it(store, tmp_path):
    store.import_model("m", *parts(small_model(), tmp_path))
    assert store.append("m", [row("cost", "Q2", 1)], "Q2 cost corrected") == 2
    got = {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells("m", ["margin"])}
    assert got == {("margin", "Q1"): 6, ("margin", "Q2"): 2}
    assert store.check_failures("m") == []
    assert store.commits("m")[-1] == (2, "Q2 cost corrected")


def test_a_write_works_out_only_the_cells_it_touches(store, tmp_path):
    store.import_model("m", *parts(small_model(), tmp_path))
    store.append("m", [row("cost", "Q2", 1)])
    new = sql(store, "SELECT item, coord_id FROM calc WHERE mv = ? AND commit_id = 2", version_of(store, "m"))
    assert [(i, list(k)) for i, k in keys_of(store, "m", new)] == [("margin", ["Q2"])]


def test_a_new_failure_is_kept(store, tmp_path):
    store.import_model("m", *parts(small_model(), tmp_path))
    store.append("m", [row("sales", "Q2", 0)])
    (failure,) = store.check_failures("m")
    assert failure["check_id"] == "margin_positive" and failure["at"] == {"t": "Q2"}


def test_what_a_write_stored_is_what_the_model_works_out(store, tmp_path):
    store.import_model("m", *parts(small_model(), tmp_path))
    store.append("m", [row("sales", "Q1", 50), row("cost", "Q2", 2)])
    model = store.repo("m").model
    got = {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells("m", ["sales", "cost", "margin"])}
    assert got == {(i, t): model.get(i, t=t) for i in ("sales", "cost", "margin") for t in ("Q1", "Q2")}


def test_a_calculated_cell_shows_its_new_inputs(store, tmp_path):
    store.import_model("m", *parts(small_model(), tmp_path))
    store.append("m", [row("cost", "Q1", 1)])
    d = store.read_cell("m", "margin", {"t": "Q1"})
    assert d["v"] == 9 and {(r["item"], r["v"]) for r in d["reads"]} == {("sales", 10), ("cost", 1)}


def test_a_read_of_a_model_not_current_is_refused(store, tmp_path):
    store.import_model("m", *parts(small_model(), tmp_path))
    sql_con = sqlite3.connect(store.path)
    sql_con.execute("UPDATE model SET calc_commit = 0 WHERE name = 'm'")
    sql_con.commit()
    sql_con.close()
    with pytest.raises(NotCalculated):
        store.read_cells("m", ["margin"])


# == the write path ==
def chain_model():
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
    store.import_model("m", chain_model(), [r("a", "Q1", 2), r("a", "Q2", 5)])
    return store


def test_a_cell_that_becomes_missing_leaves_no_stale_value_and_its_dependents_follow(loaded):
    assert got(loaded)[("c", "Q1")] == 6
    loaded.append("m", [r("a", "Q1", 0)])
    now = got(loaded)
    assert ("b", "Q1") not in now and ("c", "Q1") not in now
    assert now[("d", "Q1")] == 0 and now[("b", "Q2")] == 2
    loaded.append("m", [r("a", "Q1", 5)])
    assert got(loaded)[("c", "Q1")] == 3


def test_an_appended_cell_formula_is_calculated_and_its_dependents_follow(loaded):
    loaded.append("m", [{"line_item": "b", "coords": {"t": "Q1"}, "formula": "lambda x: 100", "source": {"d": "w"}}])
    now = got(loaded)
    assert now[("b", "Q1")] == 100 and now[("c", "Q1")] == 101
    loaded.append("m", [r("a", "Q1", 1)])
    assert got(loaded)[("b", "Q1")] == 100


def test_a_cell_formula_replaced_by_a_value_stops_being_calculated(loaded):
    loaded.append("m", [{"line_item": "b", "coords": {"t": "Q1"}, "formula": "lambda x: 100", "source": {}}])
    loaded.append("m", [r("b", "Q1", 7)])
    cells = [c for c in loaded.read_cells("m", ["b"]) if c["coords"] == {"t": "Q1"}]
    assert [c["v"] for c in cells] == [7]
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


def test_a_bad_row_leaves_the_file_and_the_log_as_they_were(loaded):
    before, size = got(loaded), loaded.log_path.stat().st_size
    with pytest.raises(tm.errors.TraceModelError):
        loaded.append("m", [r("a", "Q1", 3), r("a", "Q9", 1)])
    assert got(loaded) == before and loaded.commits("m") == [(1, "")] and loaded.log_path.stat().st_size == size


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
    assert [c["v"] for c in store.read_cells("m", ["n"], where={"a.b": ["it's"]})] == [3]


def test_a_dimension_name_with_a_quote_can_be_asked_about(store):
    """Dimensions are columns of integers, not paths in JSON text, so a name needs no escaping."""
    m = tm.Model()
    m.add_dimension('a"b\\c', ["x", "it's"])
    m.add_item("n", ('a"b\\c',))
    store.import_model("m", m.to_dict(), [{"line_item": "n", "coords": {'a"b\\c': "x"}, "value": 3, "source": {}},
                                          {"line_item": "n", "coords": {'a"b\\c': "it's"}, "value": 4, "source": {}}])
    assert [c["v"] for c in store.read_cells("m", ["n"])] == [3, 4]
    assert [c["v"] for c in store.read_cells("m", ["n"], where={'a"b\\c': ["it's"]})] == [4]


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
    path = tmp_path / "shared.sqlite"
    with PersistentStore(path, write=True) as one:
        one.import_model("m", chain_model(), [r("a", "Q1", 2)])
        two = PersistentStore(path, write=True)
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
        assert len(sql(one, "SELECT 1 FROM commit_info")) == 5   # the import's commit and four writes
    assert PersistentStore.rebuild(path).commits("m")[-1][0] == 5      # and the log replays to the same


def test_a_failed_load_keeps_the_model_it_would_have_replaced(store):
    store.import_model("m", chain_model(), [r("a", "Q1", 2)])
    size = store.log_path.stat().st_size
    with pytest.raises(ValueError):
        store.import_model("m", chain_model(), [{"line_item": "a", "coords": {"nope": "Q1"}, "value": 1, "source": {}}])
    assert got(store)[("a", "Q1")] == 2 and store.log_path.stat().st_size == size


def test_a_write_does_not_load_the_model(loaded, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a write replayed the model")
    monkeypatch.setattr(PersistentStore, "repo", boom)
    monkeypatch.setattr(PersistentStore, "cells", boom)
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
    from tracemodel.store import persistent
    monkeypatch.setattr(persistent, "MAX_CALC_CELLS", 1)
    with pytest.raises(ValueError, match="over the limit"):
        store.import_model("m", chain_model(), [r("a", "Q1", 2), r("a", "Q2", 5)])
    assert store.models() == []


def test_a_write_looks_at_the_same_cells_whatever_the_size_of_the_model(tmp_path, monkeypatch):
    """The cells a one-cell write classifies and the calculated rows it adds do not grow with the model."""
    seen, edge_deletes = [], []
    from tracemodel.store import calc
    from tracemodel.store.layouts.sqlite.layout import _State
    original, apply = calc._classify, _State.apply

    def count(reader, d, keys, kinds):
        seen.append(len(keys))
        return original(reader, d, keys, kinds)

    def watch(self, w):
        if isinstance(w, calc.CellWrites):
            edge_deletes.append(len(w.drop_edges_to))
        return apply(self, w)

    monkeypatch.setattr(calc, "_classify", count)
    monkeypatch.setattr(_State, "apply", watch)
    sizes = {}
    for companies in (4, 40):
        m = tm.Model()
        m.add_dimension("t", ["Q1", "Q2", "Q3"])
        m.add_dimension("s", [f"c{i}" for i in range(companies)])
        m.add_item("a", ("t", "s"))
        m.add_item("b", ("t", "s"), formula='lambda x: x["a"] * 2')
        m.add_item("c", ("t", "s"), formula='lambda x: x["b"].lag("t") + 1')
        rows = [{"line_item": "a", "coords": {"t": t, "s": f"c{i}"}, "value": 1, "source": {}} for t in ("Q1", "Q2", "Q3") for i in range(companies)]
        with PersistentStore(tmp_path / f"{companies}.sqlite", write=True) as s:
            s.import_model("m", m.to_dict(), rows)
            seen.clear()
            edge_deletes.clear()
            s.append("m", [{"line_item": "a", "coords": {"t": "Q1", "s": "c0"}, "value": 5, "source": {}}])
            written = sql(s, "SELECT count(*) FROM calc WHERE mv = ? AND commit_id = 2", version_of(s, "m"))[0][0]
            sizes[companies] = (sum(seen), written)
    assert sizes[4] == sizes[40]
    assert set(edge_deletes) == {0}      # a plain value write never rewrites edges


def test_a_second_connection_that_replaced_the_model_is_seen_by_the_first(tmp_path):
    path = tmp_path / "v.sqlite"
    with PersistentStore(path, write=True) as a:
        a.import_model("m", chain_model(), [r("a", "Q1", 2)])
        a.append("m", [r("a", "Q1", 3)])
        b = PersistentStore(path, write=True)
        redefined = tm.Model()
        redefined.add_dimension("t", ["Q1", "Q2"])
        redefined.add_item("a", ("t",))
        redefined.add_item("d", ("t",), formula='lambda x: x["a"] * 100')
        b.import_model("m", redefined.to_dict(), [r("a", "Q1", 1)])
        a.append("m", [r("a", "Q1", 3)])
        assert [c["v"] for c in a.read_cells("m", ["d"])] == [300]
        b.close()


def test_more_commit_messages_than_commits_with_cells_still_reads(store):
    store.import_model("m", chain_model(), [r("a", "Q1", 2)], commits=["one", "two", "three"])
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
    assert store.repo("m") and store.commits("m") == [(1, ""), (2, "")]


def test_read_cell_of_a_formula_cell_with_no_value_says_calculated(loaded):
    loaded.append("m", [r("a", "Q1", 0)])
    cell = loaded.read_cell("m", "b", {"t": "Q1"})
    assert cell["kind"] == "calc" and cell["v"] is None and cell["reads"][0]["item"] == "a"


def test_any_error_in_a_formula_is_that_cells_error_not_the_writes(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("a", ("t",))
    m.add_item("b", ("t",), formula='lambda x: [1, 2][int(x["a"])]')
    store.import_model("m", m.to_dict(), [r("a", "Q1", 1)])
    store.append("m", [r("a", "Q1", 5)])
    (cell,) = store.read_cells("m", ["b"])
    assert "IndexError" in cell["err"]


def test_a_batch_writes_each_cell_once_even_when_an_input_errors(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("a", ("t",))
    m.add_item("e", ("t",), formula='lambda x: [1][int(x["a"])]')
    m.add_item("z", ("t",), formula='lambda x: x["e"] + 1')
    store.import_model("m", m.to_dict(), [r("a", "Q1", 5), r("a", "Q2", 0)])
    rows = sql(store, "SELECT item, coord_id, state FROM calc WHERE mv = ?", version_of(store, "m"))
    assert len(rows) == len({(i, c) for i, c, _ in rows})                              # one current row for each cell
    named = [(*k, st) for k, (_i, _c, st) in zip(keys_of(store, "m", [(i, c) for i, c, _ in rows]), rows, strict=True)]
    assert {(i, k, st) for i, k, st in named if i == "e"} == {("e", ("Q1",), "error"), ("e", ("Q2",), "value")}


# == reading while writing ==
def test_readers_in_other_threads_always_see_a_whole_commit(loaded, tmp_path):
    """A reader that opens the file itself is never made to wait, and never sees half a write: a is 1 more than d / 2 in no commit."""
    stop, bad, reads = threading.Event(), [], []

    def read():
        reader = PersistentStore(loaded.path)
        while not stop.is_set():
            cells = {(c["item"], c["coords"]["t"]): c["v"] for c in reader.read_cells("m", ["a", "d"])}
            reads.append(1)
            if cells[("d", "Q1")] != cells[("a", "Q1")] * 2:
                bad.append(cells)

    threads = [threading.Thread(target=read) for _ in range(3)]
    [t.start() for t in threads]
    try:
        for v in range(1, 60):
            loaded.append("m", [r("a", "Q1", v)])
    finally:
        stop.set()
        [t.join() for t in threads]
    assert not bad and len(reads) > 3
    assert got(loaded)[("d", "Q1")] == 118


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


# == a page, and a filter ==
def wide_model(companies=6, columns=5):
    m = tm.Model()
    m.add_dimension("company", [f"co{i}" for i in range(companies)])
    m.add_dimension("column", [f"col{i}" for i in range(columns)])
    m.add_item("amount", ("company", "column"))
    m.add_item("double", ("company", "column"), formula='lambda x: x["amount"] * 2')
    m.add_item("other", ("company",))
    rows = [{"line_item": "amount", "coords": {"company": f"co{i}", "column": f"col{j}"}, "value": i * 10 + j, "source": {"p": 1}}
            for i in range(companies) for j in range(columns) if (i + j) % 3]
    rows += [{"line_item": "other", "coords": {"company": f"co{i}"}, "value": i, "source": {}} for i in range(companies)]
    return m.to_dict(), rows


def test_a_filter_keeps_the_cells_with_those_labels_entered_and_calculated(store):
    store.import_model("w", *wide_model())
    every = store.read_cells("w", ["amount", "double"])
    mine = store.read_cells("w", ["amount", "double"], where={"company": ["co1", "co4"], "column": ["col3"]})
    assert mine and {(c["coords"]["company"], c["coords"]["column"]) for c in mine} <= {(a, "col3") for a in ("co1", "co4")}
    assert mine == [c for c in every if c["coords"]["company"] in ("co1", "co4") and c["coords"]["column"] == "col3"]
    assert {c["item"] for c in mine} == {"amount", "double"}
    assert store.read_cells("w", ["other"], where={"column": ["col1"]}) == []      # an item without the dimension does not match


def test_pages_follow_one_another_and_cover_everything_once(store):
    store.import_model("w", *wide_model())
    every = store.read_cells("w", ["amount", "double", "other"])
    assert [c["item"] for c in every] == sorted(c["item"] for c in every)        # item by item
    pages, after = [], None
    while True:
        page = store.read_cells("w", ["amount", "double", "other"], after=after, limit=7)
        if not page:
            break
        assert len(page) <= 7
        pages.append(page)
        after = store.cursor(page[-1])
    assert [c for p in pages for c in p] == every and len(pages) > 2


def test_a_dimension_filter_is_a_seek_not_a_scan(store):
    store.import_model("w", *wide_model())
    got, plans = read_plan(store, "w", ["amount"], where={"company": ["co1"]})
    assert got and plans and all("coord_" in p and "_x" in p and "SCAN" not in p for p in plans), plans
    assert len(sql(store, "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'coord_%_x%'")) == 2   # one for each dimension


def test_which_dimensions_get_an_index_can_be_chosen(tmp_path):
    with PersistentStore(tmp_path / "x.sqlite", write=True, index_dimensions=["company"]) as s:
        s.import_model("w", *wide_model())
        names = {r[0] for r in sql(s, "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'coord_%_x%'")}
        assert len(names) == 1
        assert s.read_cells("w", ["amount"], where={"column": ["col3"]})      # an unindexed dimension is still asked about, by a scan


# == the log ==
def lines(store):
    return [json.loads(x) for x in store.log_path.read_text().splitlines()]


def test_the_log_is_kept_by_default_and_holds_every_write(tmp_path):
    with PersistentStore(tmp_path / "k.sqlite", write=True) as s:
        assert s.keep_log and s.log_path.name == "k.sqlite.log"
        s.import_model("m", chain_model(), [r("a", "Q1", 2), r("a", "Q2", 5)], title="Chain", commits=["load"])
        s.append("m", [r("a", "Q1", 4)], "fix a")
        ls = lines(s)
        assert ls[0] == {"format": "tracemodel-store-log/1"}
        assert [(x["op"], x.get("message") or x.get("title")) for x in ls[1:] if x["op"] in ("import", "append")] == [("import", "Chain"), ("append", "fix a")]
        assert [x["op"] for x in ls[1:]].count("end") == 2
    with PersistentStore(tmp_path / "k.sqlite") as reader:
        assert reader.keep_log


def test_the_file_can_be_dropped_and_rebuilt_from_the_log(tmp_path):
    path = tmp_path / "r.sqlite"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", *parts(small_model(), tmp_path), title="Small")
        s.import_model("w", *wide_model())
        s.append("m", [row("cost", "Q2", 1)], "Q2 cost corrected")
        before = {n: (s.read_cells(n, [i["name"] for i in s.definition(n)["items"]]), s.cells(n), s.commits(n), s.check_failures(n)) for n in ("m", "w")}
        models = s.models()
    path.unlink()
    for suffix in ("-wal", "-shm"):
        (tmp_path / f"r.sqlite{suffix}").unlink(missing_ok=True)
    with PersistentStore.rebuild(path) as s:
        assert s.models() == models
        for n in ("m", "w"):
            assert (s.read_cells(n, [i["name"] for i in s.definition(n)["items"]]), s.cells(n), s.commits(n), s.check_failures(n)) == before[n]
        assert s.append("m", [row("cost", "Q1", 1)]) == 3                      # and it goes on as before


def test_a_rebuild_keeps_the_old_file_beside_it(tmp_path):
    path = tmp_path / "b.sqlite"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", chain_model(), [r("a", "Q1", 2)])
    PersistentStore.rebuild(path).close()
    assert (tmp_path / "b.sqlite.before-rebuild").is_file() and PersistentStore(path).models()[0]["name"] == "m"


def test_a_group_cut_short_is_dropped_and_the_next_write_goes_on_from_the_last_whole_one(tmp_path):
    path = tmp_path / "c.sqlite"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", chain_model(), [r("a", "Q1", 2)])
        good = s.log_path.stat().st_size
        log = s.log_path
    with open(log, "ab") as f:      # a writer that died inside its group
        f.write(json.dumps({"tx": 9, "op": "append", "model": "m", "message": "never", "at": "2026-01-01T00:00:00Z"}).encode() + b"\n")
        f.write(b'{"tx": 9, "op": "rows", "rows": [{"line_it')
    with PersistentStore(path, write=True) as s:
        assert log.stat().st_size == good                       # cut back to the last whole group
        assert s.commits("m") == [(1, "")]
        assert s.append("m", [r("a", "Q1", 3)]) == 2
    with PersistentStore(path) as reader:
        assert [c["v"] for c in reader.read_cells("m", ["a"]) if c["coords"] == {"t": "Q1"}] == [3]


def test_a_write_that_reached_the_log_but_not_the_file_is_applied_when_the_store_opens(tmp_path):
    path = tmp_path / "d.sqlite"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", chain_model(), [r("a", "Q1", 2), r("a", "Q2", 5)])
        d = s._definition("m")
        entered = s._validated(d, [r("a", "Q1", 8)])
        log = s.log_path
    with open(log, "ab") as f:      # a whole group in the log, and the crash before the file took it
        f.write(json.dumps({"tx": 2, "op": "append", "model": "m", "message": "late", "at": "2026-01-01T00:00:00Z"}).encode() + b"\n")
        f.write(json.dumps({"tx": 2, "op": "rows", "rows": list(entered.values())}).encode() + b"\n")
        f.write(json.dumps({"tx": 2, "op": "end", "cells": 1}).encode() + b"\n")
    with PersistentStore(path) as reader:                           # a reader sees the file as it is
        assert reader.commits("m") == [(1, "")]
    with PersistentStore(path, write=True) as s:                    # a writer repairs it first
        assert s.commits("m") == [(1, ""), (2, "late")]
        assert got(s)[("d", "Q1")] == 16 and got(s)[("c", "Q1")] == 10 / 8 + 1
    for _ in range(2):                                               # and what it applied is applied once, however often the store opens
        with PersistentStore(path, write=True) as s:
            assert s.commits("m") == [(1, ""), (2, "late")]
            assert int(s._meta(s.con, "log_offset")) == log.stat().st_size
    with PersistentStore(path, write=True) as s:
        assert s.append("m", [r("a", "Q2", 6)]) == 3
    assert json.loads(log.read_text().splitlines()[-3])["tx"] == 3   # the next group is numbered after the repaired one


def test_a_log_shorter_than_what_the_file_has_applied_is_refused(tmp_path):
    path = tmp_path / "e.sqlite"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", chain_model(), [r("a", "Q1", 2)])
        log = s.log_path
    log.write_bytes(log.read_bytes()[:30])
    with pytest.raises(LogProblem, match="shorter"):
        PersistentStore(path, write=True)


def test_a_store_without_a_log_has_none_and_the_file_is_the_record(tmp_path):
    path = tmp_path / "n.sqlite"
    with PersistentStore(path, write=True, keep_log=False) as s:
        assert not s.keep_log
        s.import_model("m", chain_model(), [r("a", "Q1", 2)])
        s.append("m", [r("a", "Q1", 3)])
        assert not s.log_path.exists() and got(s)[("d", "Q1")] == 6
    with PersistentStore(path, write=True) as s:                    # reopened: it stays without one
        assert not s.keep_log
        s.append("m", [r("a", "Q1", 4)])
    assert not (tmp_path / "n.sqlite.log").exists()
    with pytest.raises(ValueError, match="without a log"):
        PersistentStore(path, write=True, keep_log=True)
    with pytest.raises(LogProblem, match="nothing to rebuild"):
        PersistentStore.rebuild(path)


def test_the_log_can_be_turned_off_later_and_never_back_on(tmp_path):
    path = tmp_path / "t.sqlite"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", chain_model(), [r("a", "Q1", 2)])
    with PersistentStore(path, write=True, keep_log=False) as s:
        s.append("m", [r("a", "Q1", 3)])
    size = (tmp_path / "t.sqlite.log").stat().st_size
    with PersistentStore(path, write=True) as s:
        s.append("m", [r("a", "Q1", 4)])
    assert (tmp_path / "t.sqlite.log").stat().st_size == size            # nothing more was written to it
    with pytest.raises(ValueError, match="without a log"):
        PersistentStore(path, write=True, keep_log=True)


def test_a_store_made_with_a_log_refuses_to_open_without_it(tmp_path):
    path = tmp_path / "m.sqlite"
    PersistentStore(path, write=True).close()
    (tmp_path / "m.sqlite.log").unlink()
    with pytest.raises(LogProblem, match="is missing"):
        PersistentStore(path, write=True)


# == review fixes ==
def test_a_bad_line_in_the_middle_of_the_log_is_damage_not_a_cut_tail(tmp_path):
    path = tmp_path / "d.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", *parts(build(), tmp_path))
        for n in (1, 2):
            s.append("m", [{"line_item": "sales", "coords": {"t": "Q1"}, "value": 100 + n}], f"c{n}")
    log = path.with_name(path.name + ".log")
    lines = log.read_bytes().splitlines(keepends=True)
    i = next(i for i, x in enumerate(lines) if b'"append"' in x)
    lines[i] = b"{not json\n"
    log.write_bytes(b"".join(lines))
    size = log.stat().st_size
    with pytest.raises(LogProblem):
        PersistentStore.rebuild(path)
    with pytest.raises(LogProblem):
        PersistentStore(path, write=True)
    assert log.stat().st_size == size   # nothing was cut


def test_the_store_file_is_private(tmp_path):
    import os
    old = os.umask(0o022)
    try:
        path = tmp_path / "p.store"
        with PersistentStore(path, write=True) as s:
            s.import_model("m", *parts(build(), tmp_path))
            s.append("m", [{"line_item": "sales", "coords": {"t": "Q1"}, "value": 1}])
        for suffix in ("", "-wal", "-shm", ".log"):
            f = path.with_name(path.name + suffix)
            if f.exists():
                assert f.stat().st_mode & 0o077 == 0, suffix
    finally:
        os.umask(old)


@pytest.mark.parametrize("where", [{"c": ["c7", "c9"]}, {"c": ["c7", "c9"], "u": ["u7", "u8", "u9"]}, {"u": ["u5", "u6", "u7", "u8", "u9"], "c": ["c7"]}])
def test_a_filter_and_a_page_use_the_index_not_a_scan(tmp_path, where):
    m = tm.Model()
    m.add_dimension("c", [f"c{i}" for i in range(3000)])
    m.add_dimension("u", [f"u{i}" for i in range(10)])
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("a", ("c", "u", "t"))
    m.add_item("b", ("c", "u", "t"))
    rows = [{"line_item": it, "coords": {"c": f"c{i}", "u": f"u{i % 10}", "t": t}, "value": i} for it in "ab" for i in range(3000) for t in ("Q1", "Q2")]
    path = tmp_path / "q.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", m.to_dict(), rows)
        got, plans = read_plan(s, "m", ["a", "b"], where=where, limit=100)
    assert got and all(c["coords"]["c"] in where.get("c", [c["coords"]["c"]]) for c in got)
    assert plans and all("_x" in p and "SCAN" not in p for p in plans), plans


def test_a_page_across_items_continues_where_it_stopped(store, tmp_path):
    store.import_model("m", *parts(build(), tmp_path))
    seen, after = [], None
    while True:
        page = store.read_cells("m", ["sales", "cost", "margin"], limit=4, after=after)
        if not page:
            break
        seen += [(c["item"], c["coords"]["t"]) for c in page]
        after = store.cursor(page[-1])
    assert [i for i, _ in seen] == sorted(i for i, _ in seen) and len(seen) == 9 and len(set(seen)) == 9


def test_the_cell_count_of_models_follows_writes_without_counting_the_table(store, tmp_path):
    store.import_model("m", *parts(build(), tmp_path))
    assert store.models()[0]["cells"] == 6
    row = lambda t, v: {"line_item": "sales", "coords": {"t": t}, "value": v}
    store.append("m", [row("Q1", 1), row("Q1", 2)])      # an existing cell, twice
    assert store.models()[0]["cells"] == 6
    store.append("m", [{"line_item": "cost", "coords": {"t": "Q1"}, "value": None}])   # nil is a cell too
    assert store.models()[0]["cells"] == 6
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2", "Q3", "Q4"])
    m.add_item("sales", ("t",))
    store.import_model("n", m.to_dict(), [{"line_item": "sales", "coords": {"t": "Q4"}, "value": 1}])
    store.append("n", [{"line_item": "sales", "coords": {"t": "Q4"}, "value": 2}, {"line_item": "sales", "coords": {"t": "Q2"}, "value": 3}])
    assert {x["name"]: x["cells"] for x in store.models()} == {"m": 6, "n": 2}
    assert sql(store, "SELECT count(*) FROM cell WHERE mv = ?", version_of(store, "n")) == [(2,)]


def test_a_commit_that_fails_after_the_log_was_written_leaves_nothing_behind(tmp_path, monkeypatch):
    path = tmp_path / "f.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", *parts(build(), tmp_path))
        log = path.with_name(path.name + ".log")
        size = log.stat().st_size

        class Failing:
            """A connection whose COMMIT fails, as a full disk does."""
            def __init__(self, con):
                self._c = con

            def execute(self, sql, *a):
                if sql == "COMMIT":
                    raise sqlite3.OperationalError("disk I/O error")
                return self._c.execute(sql, *a)

            def __getattr__(self, name):
                return getattr(self._c, name)

        real = s.con
        s.con = Failing(real)
        with pytest.raises(sqlite3.OperationalError):
            s.append("m", [{"line_item": "sales", "coords": {"t": "Q1"}, "value": 5}], "lost")
        s.con = real
        assert log.stat().st_size == size            # the group was cut again, so it cannot come back later
        assert [m for _i, m in s.commits("m")] == [""]
    with PersistentStore(path, write=True) as s:       # opening again applies nothing
        assert [m for _i, m in s.commits("m")] == [""]


def test_many_processes_making_the_same_new_store_at_once_all_open_it(tmp_path):
    import subprocess
    import sys
    code = ("import sys\nfrom tracemodel.store.persistent import PersistentStore\n"
            "with PersistentStore(sys.argv[1], write=True) as s:\n    s.models()\n")
    for n in range(6):
        path = str(tmp_path / f"c{n}.store")
        procs = [subprocess.Popen([sys.executable, "-c", code, path], stderr=subprocess.PIPE, text=True) for _ in range(4)]
        errors = [p.communicate()[1] for p in procs]
        assert [p.returncode for p in procs] == [0] * 4, errors


def test_a_second_rebuild_keeps_the_first_backup_and_the_backup_is_whole(tmp_path):
    path = tmp_path / "r.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", *parts(build(), tmp_path))
        s.append("m", [{"line_item": "sales", "coords": {"t": "Q1"}, "value": 7}], "seven")
    PersistentStore.rebuild(path).close()
    PersistentStore.rebuild(path).close()
    first, second = path.with_name("r.store.before-rebuild"), path.with_name("r.store.before-rebuild.1")
    assert first.is_file() and second.is_file()
    for backup in (first, second):
        con = sqlite3.connect(backup)
        try:
            assert con.execute("SELECT count(*) FROM commit_info").fetchone()[0] >= 2
        finally:
            con.close()
    with PersistentStore(path) as s:
        assert [m for _i, m in s.commits("m")][-1] == "seven"


def test_a_rebuild_that_fails_leaves_the_store_as_it_was(tmp_path, monkeypatch):
    path = tmp_path / "f.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", *parts(build(), tmp_path))
    before = path.read_bytes()
    monkeypatch.setattr(PersistentStore, "_replay", lambda self, a, b: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        PersistentStore.rebuild(path)
    monkeypatch.undo()
    assert path.read_bytes() == before and not list(tmp_path.glob("*.rebuilding*"))
    with PersistentStore(path) as s:
        assert s.models()[0]["name"] == "m"


def test_a_load_larger_than_a_log_chunk_rebuilds_to_the_same_store(tmp_path, monkeypatch):
    from tracemodel.store import persistent
    monkeypatch.setattr(persistent, "LOG_CHUNK", 2)
    path = tmp_path / "c.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", *parts(build(), tmp_path))
        s.append("m", [{"line_item": "sales", "coords": {"t": t}, "value": v} for t, v in (("Q1", 5), ("Q2", 6), ("Q3", 7))], "three")
        want = (sort_rows(s.cells("m")), sorted(map(json.dumps, s.read_cells("m", ["margin"]))))
    with PersistentStore.rebuild(path) as s:
        assert (sort_rows(s.cells("m")), sorted(map(json.dumps, s.read_cells("m", ["margin"])))) == want


def test_an_import_that_reached_the_log_but_not_the_file_is_applied_when_the_store_opens(tmp_path):
    path = tmp_path / "i.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("a", *parts(build(), tmp_path))
    definition, rows = parts(build(), tmp_path, "b")
    log = path.with_name(path.name + ".log")
    group = [{"tx": 99, "op": "import", "model": "b", "title": "b", "definition": definition, "commits": [], "at": "2026-11-29T00:00:00Z"},
             {"tx": 99, "op": "rows", "rows": rows}, {"tx": 99, "op": "end", "cells": len(rows)}]
    with open(log, "ab") as f:
        f.writelines((json.dumps(obj) + "\n").encode() for obj in group)
    with PersistentStore(path, write=True) as s:
        assert [m["name"] for m in s.models()] == ["a", "b"]
        assert len(s.read_cells("b", ["margin"])) == 3


# == the files are private, and a log is not trusted to hold a formula that runs ==
def test_every_file_the_store_makes_is_private_to_its_owner(tmp_path):
    import os
    import stat
    old = os.umask(0o022)
    try:
        path = tmp_path / "p.store"
        with PersistentStore(path, write=True) as s:
            s.import_model("m", *parts(build(), tmp_path))
            s.append("m", [row("sales", "Q1", 5)])
            PersistentStore.rebuild(path).close()
            PersistentStore.rebuild(path).close()
            files = [f for f in tmp_path.iterdir() if f.name.startswith("p.store")]
            assert len(files) >= 4 and {f.name.split("p.store")[1] for f in files} >= {"", ".log", ".before-rebuild"}
            for f in files:
                assert stat.S_IMODE(f.stat().st_mode) == 0o600, (f.name, oct(f.stat().st_mode))
    finally:
        os.umask(old)


def test_a_formula_in_a_log_is_run_only_through_the_guarded_compiler(tmp_path):
    marker = tmp_path / "ran"
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("a", ("t",))
    m.add_item("b", ("t",), formula="lambda x: x['a'] + 1")
    path = tmp_path / "g.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", m.to_dict(), [{"line_item": "a", "coords": {"t": "Q1"}, "value": 1, "source": {}}])
    log = path.with_name(path.name + ".log")
    hostile = f"lambda x: [open({str(marker)!r}, 'w').write('x'), 1][1]"
    lines = log.read_text().splitlines()
    head = json.loads(lines[1])
    head["definition"]["items"][1]["formula"] = hostile
    lines[1] = json.dumps(head)
    log.write_text("\n".join(lines) + "\n")
    with pytest.raises(DefinitionError, match="isn't a function a formula may call"):
        PersistentStore.rebuild(path).close()
    assert not marker.exists()


# == found by the second review ==
def test_an_interrupt_after_the_commit_leaves_the_commit_and_a_store_that_opens(tmp_path, monkeypatch):
    from tracemodel.store.persistent import _Log
    path = tmp_path / "i.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", *parts(build(), tmp_path))
        def interrupted(self):   # after the file's COMMIT, before the log learns of it
            raise KeyboardInterrupt

        with monkeypatch.context() as mp:
            mp.setattr(_Log, "release", interrupted)
            with pytest.raises(KeyboardInterrupt):
                s.append("m", [row("sales", "Q1", 7)], "committed, then interrupted")
        assert s.commits("m")[-1] == (2, "committed, then interrupted")
        s.append("m", [row("sales", "Q2", 8)], "the next one")
    with PersistentStore(path, write=True) as s:   # opens: the log still holds what the file applied
        assert [m for _i, m in s.commits("m")][-2:] == ["committed, then interrupted", "the next one"]
        assert {c["coords"]["t"]: c["v"] for c in s.read_cells("m", ["sales"])} == {"Q1": 7, "Q2": 8, "Q3": 90}
    with PersistentStore.rebuild(path) as s:
        assert [m for _i, m in s.commits("m")][-2:] == ["committed, then interrupted", "the next one"]


def test_an_interrupt_before_the_commit_still_leaves_nothing(tmp_path, monkeypatch):
    from tracemodel.store import calc
    path = tmp_path / "j.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", *parts(build(), tmp_path))
        before = (s.commits("m"), s.read_cells("m", ["sales"]), path.with_name(path.name + ".log").stat().st_size)
        with monkeypatch.context() as mp:
            mp.setattr(calc, "recalculate", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
            with pytest.raises(KeyboardInterrupt):
                s.append("m", [row("sales", "Q1", 7)])
        assert (s.commits("m"), s.read_cells("m", ["sales"]), path.with_name(path.name + ".log").stat().st_size) == before
        s.append("m", [row("sales", "Q1", 9)])
        assert s.commits("m")[-1][0] == 2


def test_reading_one_cell_does_not_wait_for_a_write_in_progress(tmp_path, monkeypatch):
    from tracemodel.store import calc
    with PersistentStore(tmp_path / "w.store", write=True) as s:
        s.import_model("m", *parts(build(), tmp_path))
        started, release, done = threading.Event(), threading.Event(), []
        real = calc.recalculate

        def slow(reader, commit):
            started.set()
            release.wait(10)
            return real(reader, commit)

        monkeypatch.setattr(calc, "recalculate", slow)
        writer = threading.Thread(target=lambda: s.append("m", [row("sales", "Q1", 7)]))
        writer.start()
        try:
            assert started.wait(5)
            reader = threading.Thread(target=lambda: done.append(s.read_cell("m", "margin", {"t": "Q1"})["kind"]))   # a calculated cell needs the model
            reader.start()
            reader.join(3)
            assert done == ["calc"], "read_cell waited for the write"
        finally:
            release.set()
            writer.join(10)


def test_a_rebuild_that_fails_after_the_file_rolled_itself_back_reports_the_real_error_and_cleans_up(tmp_path, monkeypatch):
    path = tmp_path / "r.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", *parts(build(), tmp_path))
    real = PersistentStore._replay

    def failing(self, start, end):
        real(self, start, end)
        self.con.execute("ROLLBACK")   # as SQLite does by itself for some errors
        raise RuntimeError("the real error")

    monkeypatch.setattr(PersistentStore, "_replay", failing)
    with pytest.raises(RuntimeError, match="the real error"):
        PersistentStore.rebuild(path)
    assert not [f.name for f in tmp_path.iterdir() if ".rebuilding" in f.name]
    monkeypatch.undo()
    with PersistentStore(path) as s:
        assert s.commits("m")


@pytest.mark.parametrize("keep_log", [True, False])
def test_recover_runs_on_every_writable_open_and_never_on_a_read(tmp_path, keep_log):
    from tracemodel.store.layouts.sqlite.layout import SqliteLayout

    class Spy(SqliteLayout):
        def __init__(self):
            super().__init__()
            self.calls = []

        def recover(self, tx, committed):
            self.calls.append(("recover", dict(committed)))

        def begin(self):
            self.calls.append(("begin",))
            super().begin()

    path = tmp_path / "s.store"
    first = Spy()
    with PersistentStore(path, write=True, keep_log=keep_log, layout=first) as s:
        s.import_model("m", *parts(build(), tmp_path))
    assert first.calls[0] == ("recover", {})
    second = Spy()
    with PersistentStore(path, write=True, layout=second):
        pass
    assert second.calls[0] == ("recover", {"m": 1})
    third = Spy()
    with PersistentStore(path, layout=third) as s:
        s.read_cells("m", ["sales"])
    assert third.calls == []


def test_a_filter_over_many_small_items_reads_each_in_key_order_and_a_big_item_by_the_index(tmp_path):
    """The filter's index is the way to a big item, and the wrong way to a small one: read by it, every small item would walk everything the
    filter keeps (minutes for 19,000 small items; the same read in key order takes a fraction of a second)."""
    m = tm.Model()
    m.add_dimension("c", [f"c{i}" for i in range(400)])
    m.add_dimension("t", ["Q1", "Q2"])
    for i in range(60):
        m.add_item(f"small{i}", ("c", "t"))
    m.add_item("big", ("c", "t"))
    rows = [{"line_item": f"small{i}", "coords": {"c": f"c{(i * 7 + j) % 400}", "t": "Q1"}, "value": j} for i in range(60) for j in range(3)]
    rows += [{"line_item": "big", "coords": {"c": f"c{j}", "t": t}, "value": j} for j in range(400) for t in ("Q1", "Q2")]
    path = tmp_path / "many.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", m.to_dict(), rows)
        seen: list[str] = []
        real = s._read

        @contextmanager
        def spying():
            with real() as cur:
                cur.set_trace_callback(seen.append)
                yield cur

        s._read = spying
        items = [f"small{i}" for i in range(60)] + ["big"]
        got = s.read_cells("m", items, where={"c": ["c5", "c6"]})
    expected = [(r["line_item"], r["coords"]["c"], r["coords"]["t"]) for r in rows if r["coords"]["c"] in ("c5", "c6")]
    assert sorted((c["item"], c["coords"]["c"], c["coords"]["t"]) for c in got) == sorted(expected)
    entered = [x for x in seen if x.startswith(("SELECT e.coord_id", "SELECT k.coord_id"))]
    hinted = [x for x in entered if "INDEXED BY" in x]
    assert len(hinted) == 2 and all("item = 61" in x for x in hinted)   # the big item (the last of 61), its entered and calculated statements
    assert len(entered) == 2 * 61                                          # and every other item read in key order


def test_an_interrupt_before_the_transaction_has_begun_leaves_the_store_usable(tmp_path, monkeypatch):
    from tracemodel.store.layouts.sqlite.layout import SqliteLayout
    path = tmp_path / "b.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", *parts(build(), tmp_path))
        with monkeypatch.context() as mp:
            mp.setattr(SqliteLayout, "begin", lambda self: (_ for _ in ()).throw(KeyboardInterrupt))
            for write in (lambda: s.append("m", [row("sales", "Q1", 7)]), lambda: s.import_model("n", *parts(build(), tmp_path, "n"))):
                with pytest.raises(KeyboardInterrupt):
                    write()
                assert not s.con.in_transaction
        s.append("m", [row("sales", "Q1", 8)])
        assert s.commits("m")[-1][0] == 2 and "n" not in {x["name"] for x in s.models()}


def test_an_imported_row_that_carries_a_value_and_a_formula_is_stored_as_its_formula(tmp_path):
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("a", ("t",))
    both = {"line_item": "a", "coords": {"t": "Q1"}, "value": 5, "formula": "lambda x: 9", "source": {}}
    with PersistentStore(tmp_path / "f.store", write=True) as s:
        s.import_model("imported", m.to_dict(), [both])
        s.import_model("appended", m.to_dict(), [])
        s.append("appended", [both])
        assert s.cells("imported")[0].get("formula") == s.cells("appended")[0].get("formula") and "value" not in s.cells("imported")[0]
        assert s.read_cells("imported", ["a"]) == s.read_cells("appended", ["a"])


def test_what_a_cell_read_after_a_reimport_comes_from_the_new_definition_in_every_reader(tmp_path):
    def model(reads):
        m = tm.Model()
        m.add_dimension("t", ["Q1"])
        for it in ("a", "c"):
            m.add_item(it, ("t",))
        m.add_item("b", ("t",), formula=f'lambda x: x["{reads}"] + 1')
        return m.to_dict()

    rows = [{"line_item": it, "coords": {"t": "Q1"}, "value": v, "source": {}} for it, v in (("a", 1), ("c", 10))]
    path = tmp_path / "ri.store"
    with PersistentStore(path, write=True) as s, PersistentStore(path) as other:
        s.import_model("m", model("a"), rows)
        for st in (s, other):
            assert [(r["item"], r["v"]) for r in st.read_cell("m", "b", {"t": "Q1"})["reads"]] == [("a", 1)]
        s.import_model("m", model("c"), rows)
        for st in (s, other):   # a reader that cached the old model must not answer from it
            one = st.read_cell("m", "b", {"t": "Q1"})
            assert [(r["item"], r["v"]) for r in one["reads"]] == [("c", 10)] and one["v"] == 11
        assert s._reader_models["m"][1] is not s._definition("m").model   # a model of its own, not the writer's


def test_a_group_is_applied_when_the_file_has_moved_past_where_it_began(tmp_path):
    from tracemodel.store.persistent import _Log
    log = _Log(tmp_path / "unused.log")
    assert log.applied(10) is False                      # no group in progress
    log._start = 10
    assert log.applied(10) is False and log.applied(9) is False and log.applied(11) is True


def test_a_protocol_a_layout_must_fill_in_cannot_be_skipped():
    from tracemodel.store import calc
    for proto in (calc.Dirty, calc.Marks, calc.StateReader):
        class Skips(proto):   # a layout that implements none of it
            pass
        with pytest.raises(TypeError, match="abstract"):
            Skips()


def test_the_memos_are_capped_where_they_are_filled(tmp_path, monkeypatch):
    from tracemodel.store.layouts.sqlite import coords as sqlite_coords
    monkeypatch.setattr(sqlite_coords, "MAX_MEMO", 5)
    m = tm.Model()
    m.add_dimension("t", [f"p{i}" for i in range(40)])
    m.add_item("a", ("t",))
    rows = [{"line_item": "a", "coords": {"t": f"p{i}"}, "value": i, "source": {}} for i in range(40)]
    with PersistentStore(tmp_path / "cap.store", write=True) as s, PersistentStore(tmp_path / "cap.store") as reader:
        s.import_model("m", m.to_dict(), rows)
        sh = reader._layout._shape(sqlite3.connect(tmp_path / "cap.store"), s._definition("m").version)
        reader.read_cells("m", ["a"], where={"t": [f"p{i}" for i in range(20)]})
        assert len(sh.names) == 20
        reader.read_cells("m", ["a"], where={"t": [f"p{i}" for i in range(20, 40)]})
        assert len(sh.names) == 20                               # past the cap, the memo started again: not 40
        shape = sqlite_coords.Shape(1, ["d"], ["i"], {"i": ["d"]}, {"d": 1})
        shape.ids = {(0, str(i)): i for i in range(10)}
        shape.new_ids = {(0, "x"): 99}
        shape.commit()
        assert shape.ids == {(0, "x"): 99}


def test_a_log_line_that_is_not_utf8_in_the_middle_is_damage_not_a_crash(tmp_path):
    path = tmp_path / "u.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", chain_model(), [r("a", "Q1", 2)])
        s.append("m", [r("a", "Q1", 3)])
        s.append("m", [r("a", "Q1", 4)])
    log = path.with_name(path.name + ".log")
    lines = log.read_bytes().splitlines(keepends=True)
    i = next(i for i, x in enumerate(lines) if b'"append"' in x)
    lines[i] = lines[i][:10] + b"\xff\xfe" + lines[i][10:]
    log.write_bytes(b"".join(lines))
    with pytest.raises(LogProblem, match="not JSON"):
        PersistentStore.rebuild(path)


def test_a_stored_formula_with_a_malformed_env_is_that_cells_error_not_a_crash(tmp_path):
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("a", ("t",))
    row = {"line_item": "a", "coords": {"t": "Q1"}, "formula": {"python": "lambda x: 1", "env": "oops"}, "source": {}}
    with PersistentStore(tmp_path / "env.store", write=True) as s:
        s.import_model("m", m.to_dict(), [row])
        (cell,) = s.read_cells("m", ["a"])
        assert cell["v"] is None and cell.get("err")


def _plans(path, items, where, limit=None):
    seen: list[str] = []
    with PersistentStore(path) as s:
        real = s._read

        @contextmanager
        def spying():
            with real() as cur:
                cur.set_trace_callback(seen.append)
                yield cur

        s._read = spying
        got = s.read_cells("m", items, where=where, limit=limit)
    return got, [x for x in seen if x.startswith(("SELECT e.coord_id", "SELECT k.coord_id"))]


def _scale_model(tmp_path):
    m = tm.Model()
    m.add_dimension("c", [f"c{i}" for i in range(1000)])
    m.add_dimension("u", [f"u{i}" for i in range(5)])
    m.add_item("a", ("c", "u"))
    m.add_item("f", ("c", "u"), formula='lambda x: x["a"] + 1')
    m.add_item("only_calc", ("c", "u"), formula="lambda x: 1")
    rows = [{"line_item": "a", "coords": {"c": f"c{i}", "u": f"u{i % 5}"}, "value": i} for i in range(1000)]
    path = tmp_path / "scale.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", m.to_dict(), rows)
    return path


def test_a_page_is_read_in_key_order_when_the_filter_keeps_many_and_by_the_index_when_it_keeps_few(tmp_path):
    path = _scale_model(tmp_path)
    many = {"u": ["u0"], "c": [f"c{i}" for i in range(150)]}        # keeps about a third of a thousand labels: key order finds a page fast
    got, plans = _plans(path, ["a"], many, limit=20)
    assert len(got) == 20 and plans and not any("INDEXED BY" in x for x in plans)
    got, plans = _plans(path, ["a"], many, limit=50)                  # a bigger page: key order would have to look at more rows than the index reads
    assert len(got) == 30 and any("INDEXED BY" in x for x in plans)   # all 30 matches: a page bigger than what there is
    got, plans = _plans(path, ["a"], {"c": ["c7", "c8"]}, limit=20)   # two of a thousand: the index is the way
    assert len(got) == 2 and any("INDEXED BY" in x for x in plans)
    got, plans = _plans(path, ["a"], many)                            # no limit: every match is read, so the index decides on size alone
    assert any("INDEXED BY" in x for x in plans)


def test_an_item_of_calculated_cells_only_is_read_by_the_index_like_any_other_big_one(tmp_path):
    path = _scale_model(tmp_path)
    got, plans = _plans(path, ["only_calc"], {"c": ["c7"]})
    assert len(got) == 5 and any("INDEXED BY" in x and "k.coord_id" in x for x in plans)


def test_a_bad_cursor_limit_or_filter_is_refused_plainly(tmp_path):
    path = _scale_model(tmp_path)
    with PersistentStore(path) as s:
        for bad in ("[" * 100_000, "[[" * 10, '["a"]', "x"):
            with pytest.raises(ValueError, match="not a cursor"):
                s.read_cells("m", ["a"], after=bad)
        for bad in (-1, "3", 2.5, True):
            with pytest.raises(ValueError, match="limit"):
                s.read_cells("m", ["a"], limit=bad)
        assert len(s.read_cells("m", ["a"], limit=10**30)) == 1000       # larger than a database can count: all of them
        with pytest.raises(TypeError, match="list of labels"):
            s.read_cells("m", ["a"], where={"c": "c1"})
        with pytest.raises(TypeError, match="list of item names"):
            s.read_cells("m", "a")
        with pytest.raises(tm.UnknownItem):
            s.read_cells("m", ["a", "nope"])
        assert s.read_cells("m", ["a", "a"], limit=5) == s.read_cells("m", ["a"], limit=5)


def _override_model():
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("a", ("t",))
    m.add_item("b", ("t",), formula='lambda x: x["a"] + 1')
    return m


def test_a_formula_may_read_a_cell_a_value_overrides_whether_or_not_the_process_has_calculated_yet(tmp_path):
    """The loop a model's definition suggests (a reads b, b reads a) is cut where a value overrides b; only the stored state knows."""
    row = lambda it, t, **kw: {"line_item": it, "coords": {"t": t}, "source": {}, **kw}
    path = tmp_path / "ov.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", _override_model().to_dict(), [row("a", "Q1", value=1), row("b", "Q1", value=5), row("a", "Q2", value=2)])
    for _ in range(2):   # a store opened afresh, and again
        with PersistentStore(path, write=True) as s:
            s.append("m", [row("a", "Q1", formula='lambda x: x["b"]')])
            assert {(c["item"], c["coords"]["t"]): c["v"] for c in s.read_cells("m", ["a", "b"])}[("a", "Q1")] == 5


def test_a_loop_a_value_does_not_cut_is_still_refused_and_leaves_nothing(tmp_path):
    from tracemodel.errors import DefinitionError
    row = lambda it, t, **kw: {"line_item": it, "coords": {"t": t}, "source": {}, **kw}
    with PersistentStore(tmp_path / "lp.store", write=True) as s:
        s.import_model("m", _override_model().to_dict(), [row("a", "Q1", value=1), row("a", "Q2", value=2)])
        before = (s.commits("m"), s.read_cells("m", ["a", "b"]))
        with pytest.raises(DefinitionError, match="circular formula"):
            s.append("m", [row("a", "Q1", formula='lambda x: x["b"]')])       # b[Q1] is calculated from a[Q1]: a real loop
        assert (s.commits("m"), s.read_cells("m", ["a", "b"])) == before


def test_a_cell_formula_that_reads_an_item_the_model_does_not_have_is_still_refused_when_appended(tmp_path):
    with PersistentStore(tmp_path / "rd.store", write=True) as s:
        s.import_model("m", _override_model().to_dict(), [{"line_item": "a", "coords": {"t": "Q1"}, "value": 1, "source": {}}])
        with pytest.raises(tm.UnknownItem):
            s.append("m", [{"line_item": "a", "coords": {"t": "Q2"}, "formula": 'lambda x: x["nope"]', "source": {}}])
        assert s.commits("m") == [(1, "")]


def test_the_shared_model_is_clean_after_a_write_validation_refuses(tmp_path):
    from tracemodel.errors import DefinitionError
    row = lambda it, t, **kw: {"line_item": it, "coords": {"t": t}, "source": {}, **kw}
    with PersistentStore(tmp_path / "cl.store", write=True) as s:
        s.import_model("m", _override_model().to_dict(), [row("a", "Q1", value=1)])
        d = s._definition("m")
        for bad in ([row("a", "Q2", formula='lambda x: x["nope"]')], [row("a", "Q9", value=1)], [row("a", "Q2", value="text")],
                    [row("a", "Q1", formula='lambda x: x["b"]')]):
            with pytest.raises((tm.TraceModelError, DefinitionError)):
                s.append("m", bad)
            assert d.model._tx is None and not d.model._entries and not d.model._cache      # no open transaction, nothing left seeded
        s.append("m", [row("a", "Q2", value=5)])
        assert s.commits("m")[-1][0] == 2


def test_import_run_hands_its_rows_on_as_a_stream_not_a_list(tmp_path, monkeypatch):
    folder = tmp_path / "run"
    folder.mkdir()
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("a", ("t",))
    (folder / "model.json").write_text(json.dumps(m.to_dict()))
    (folder / "values.jsonl").write_text(json.dumps({"line_item": "a", "coords": {"t": "Q1"}, "value": 1}) + "\n\n")
    seen = {}
    real = PersistentStore.import_model

    def spy(self, name, definition, values, *a, **k):
        seen["type"] = type(values)
        return real(self, name, definition, values, *a, **k)

    monkeypatch.setattr(PersistentStore, "import_model", spy)
    with PersistentStore(tmp_path / "ir.store", write=True) as s:
        assert s.import_run(folder) == "run"
        assert [c["v"] for c in s.read_cells("run", ["a"])] == [1]
    assert seen["type"] is not list


def test_log_problem_is_exported_from_the_store_package():
    import tracemodel.store as ts
    assert ts.LogProblem is LogProblem and "LogProblem" in ts.__all__


def test_a_formula_that_reads_a_missing_item_is_refused_when_appended_before_anything_is_calculated(tmp_path, monkeypatch):
    from tracemodel.store import calc
    with PersistentStore(tmp_path / "pre.store", write=True) as s:
        s.import_model("m", _override_model().to_dict(), [{"line_item": "a", "coords": {"t": "Q1"}, "value": 1, "source": {}}])
        with monkeypatch.context() as mp:
            mp.setattr(calc, "recalculate", lambda *a, **k: (_ for _ in ()).throw(AssertionError("the write reached the calculation")))
            with pytest.raises(tm.UnknownItem):                       # the validation refuses it first
                s.append("m", [{"line_item": "a", "coords": {"t": "Q2"}, "formula": 'lambda x: x["nope"]', "source": {}}])


@pytest.mark.parametrize("env", ["oops", [1], 5])
def test_a_stored_formula_whose_env_is_not_an_env_is_that_cells_error(tmp_path, env):
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("a", ("t",))
    row = {"line_item": "a", "coords": {"t": "Q1"}, "formula": {"python": "lambda x: 1", "env": env}, "source": {}}
    with PersistentStore(tmp_path / "env.store", write=True) as s:
        s.import_model("m", m.to_dict(), [row])
        (cell,) = s.read_cells("m", ["a"])
        assert cell["v"] is None and cell.get("err")


def test_a_log_line_nested_past_what_json_allows_is_damage(tmp_path):
    path = tmp_path / "deep.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", chain_model(), [r("a", "Q1", 2)])
        s.append("m", [r("a", "Q1", 3)])
        s.append("m", [r("a", "Q1", 4)])
    log = path.with_name(path.name + ".log")
    lines = log.read_bytes().splitlines(keepends=True)
    i = next(i for i, x in enumerate(lines) if b'"append"' in x)
    lines[i] = b"[" * 100_000 + b"\n"
    log.write_bytes(b"".join(lines))
    with pytest.raises(LogProblem, match="not JSON"):
        PersistentStore.rebuild(path)


def test_a_log_beside_a_missing_store_file_says_what_an_interrupted_rebuild_left(tmp_path):
    import os
    path = tmp_path / "gone.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", chain_model(), [r("a", "Q1", 2)])
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(str(path) + suffix):
            os.unlink(str(path) + suffix)
    with pytest.raises(LogProblem) as plain:
        PersistentStore(path, write=True)
    assert "rebuilding" not in str(plain.value)
    path.with_name(path.name + ".rebuilding").write_bytes(b"x")
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(str(path) + suffix):
            os.unlink(str(path) + suffix)
    with pytest.raises(LogProblem, match="rebuilding"):
        PersistentStore(path, write=True)


def test_a_check_the_model_does_not_have_is_a_definition_error_to_read():
    from tracemodel.errors import DefinitionError
    with pytest.raises(DefinitionError, match="no check"):
        build().check_reads("nope", {"t": "Q1"})


# orjson is a dependency, so the suite runs with it; this runs the standard-library path, which a `--no-deps` install uses.
WITHOUT_ORJSON = """
import json, sys
sys.modules["orjson"] = None                  # `import orjson` now fails, as on an install without it
from tracemodel.store import fastjson
from tracemodel.store.persistent import PersistentStore
assert fastjson.orjson is None
path, mode, data = sys.argv[1:4]
if mode == "write":
    definition, rows = json.load(open(data))
    with PersistentStore(path, write=True) as s:
        s.import_model("built", definition, rows)
else:
    with PersistentStore(path) as s:
        out = s.repo("built").model
        out.to_jsonl(data)
"""


def run_without_orjson(*args):
    import subprocess
    import sys
    done = subprocess.run([sys.executable, "-c", WITHOUT_ORJSON, *map(str, args)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


def test_a_store_is_the_same_with_or_without_orjson(tmp_path):
    pytest.importorskip("orjson")
    definition, rows = parts(build(), tmp_path)
    (tmp_path / "in.json").write_text(json.dumps([definition, rows]))
    # written without orjson, read with it
    run_without_orjson(tmp_path / "plain.sqlite", "write", tmp_path / "in.json")
    with PersistentStore(tmp_path / "plain.sqlite") as s:
        s.repo("built").model.to_jsonl(tmp_path / "a.jsonl")
    # written with orjson, read without it
    with PersistentStore(tmp_path / "fast.sqlite", write=True) as s:
        s.import_model("built", definition, rows)
    run_without_orjson(tmp_path / "fast.sqlite", "read", tmp_path / "b.jsonl")
    for name in ("a", "b"):
        got = [json.loads(line) for line in (tmp_path / f"{name}.jsonl").read_text().splitlines()]
        assert sort_rows(got) == sort_rows(rows)
