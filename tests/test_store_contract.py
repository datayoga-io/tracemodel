"""What any storage engine must do. A new engine is added to `ENGINES` and runs the same tests."""

import json
import threading

import pytest
from dict_layout import DictLayout

import tracemodel as tm
from tracemodel.store import UnknownModel, layouts, open_store

# name -> a function that makes a writable store in a folder. One for every layout that is registered (so a layout added under
# `tracemodel/store/layouts/` runs the whole suite as soon as it is registered), and the dictionary layout, a second and very different
# arrangement of the cells kept in the tests: what the engine promises must not depend on how the cells are kept.
ENGINES = {f"persistent over the {name} layout": (lambda tmp, name=name: open_store(tmp / f"{name}.store", write=True, layout=name))
           for name in layouts.names()}
ENGINES["persistent over a dict layout"] = lambda tmp: open_store(tmp / "dict.store", write=True, layout=DictLayout())


def build():
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2", "Q3"])
    m.add_item("sales", ("t",))
    m.add_item("cost", ("t",))
    m.add_item("margin", ("t",), formula=lambda sales, cost: sales - cost)
    for t, sales, cost in (("Q1", 100, 60), ("Q2", 120, 70), ("Q3", 90, 95)):
        m.set_value("sales", {"t": t}, sales)
        m.set_value("cost", {"t": t}, cost)
    return m


def parts(model, tmp_path):
    model.to_jsonl(tmp_path / "v.jsonl")
    return model.to_dict(), [json.loads(x) for x in (tmp_path / "v.jsonl").read_text().splitlines()]


@pytest.fixture(params=sorted(ENGINES))
def store(request, tmp_path):
    with ENGINES[request.param](tmp_path) as s:
        s.import_model("m", *parts(build(), tmp_path))
        yield s


def test_the_model_is_listed_and_comes_back(store):
    assert [m["name"] for m in store.models()] == ["m"] and store.models()[0]["cells"] == 6
    assert store.definition("m") == build().to_dict()
    assert store.repo("m").model.to_dict() == build().to_dict()


def test_a_stored_model_replays_as_a_repo_with_its_values_and_commit_messages(store, tmp_path):
    repo = store.repo("m")
    assert repo.model.get("margin", t="Q1") == 40 and repo.model.get("sales", t="Q2") == 120
    store.import_model("two", *parts(build(), tmp_path), commits=["first", "second"])
    assert [m for _i, m in store.commits("two")][:2] == ["first", "second"]


def test_an_unknown_model_is_unknown_everywhere(store):
    calls = [lambda: store.definition("nope"), lambda: store.cells("nope"), lambda: store.commits("nope"), lambda: store.repo("nope")]
    if "append" in store.capabilities:
        calls.append(lambda: store.append("nope", []))
    if "read_cells" in store.capabilities:
        calls.append(lambda: store.read_cells("nope", ["sales"]))
    if "read_cell" in store.capabilities:
        calls.append(lambda: store.read_cell("nope", "sales", {"t": "Q1"}))
    if "check_failures" in store.capabilities:
        calls.append(lambda: store.check_failures("nope"))
    for call in calls:
        with pytest.raises(UnknownModel):
            call()


def test_importing_a_name_again_replaces_the_model(store, tmp_path):
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("only", ("t",))
    m.set_value("only", {"t": "Q1"}, 7)
    store.import_model("m", *parts(m, tmp_path))
    assert [x["name"] for x in store.models()] == ["m"] and [i["name"] for i in store.definition("m")["items"]] == ["only"]
    assert [r["value"] for r in store.cells("m")] == [7]


def test_the_latest_value_of_each_entered_cell_and_a_commit_selects_its_own(store, tmp_path):
    got = {(r["line_item"], r["coords"]["t"]): r["value"] for r in store.cells("m")}
    assert got[("sales", "Q2")] == 120 and got[("cost", "Q3")] == 95 and len(got) == 6
    definition, rows = parts(build(), tmp_path)
    for r in rows:
        r["commit"] = 2 if (r["line_item"], r["coords"]["t"]) == ("sales", "Q1") else 1
    store.import_model("c", definition, rows, commits=["one", "two"])
    assert [(r["line_item"], r["coords"]["t"]) for r in store.cells("c", 2)] == [("sales", "Q1")]
    assert [c for c, _m in store.commits("c")] == [1, 2]


def test_a_cell_entered_as_nil_is_not_a_missing_cell(store, tmp_path):
    m = build()
    m.set_value("cost", {"t": "Q1"}, tm.NIL)
    store.import_model("n", *parts(m, tmp_path))
    rows = {(r["line_item"], r["coords"]["t"]): r for r in store.cells("n")}
    assert rows[("cost", "Q1")]["value"] is None and ("cost", "Q1") in rows and ("cost", "Q2") in rows


def test_a_commit_of_a_model_without_commits_is_the_first(store):
    assert store.commits("m") == [(1, "")]


def test_capabilities_are_what_the_engine_can_do(store):
    claimed = store.capabilities
    assert claimed <= {"append", "apply", "read_cells", "read_cell", "check_failures"}
    for name in {"append", "apply", "read_cells", "read_cell", "check_failures"} - claimed:
        with pytest.raises(NotImplementedError):
            {"append": lambda: store.append("m", []), "apply": lambda: store.apply("m", []), "read_cells": lambda: store.read_cells("m", ["sales"]),
             "read_cell": lambda: store.read_cell("m", "sales", {"t": "Q1"}), "check_failures": lambda: store.check_failures("m")}[name]()


@pytest.mark.parametrize("engine", sorted(ENGINES))
def test_close_can_be_called_twice(engine, tmp_path):
    s = ENGINES[engine](tmp_path)
    s.close()
    s.close()


def test_reading_cells_by_query_agrees_with_the_model(store):
    if "read_cells" not in store.capabilities:
        pytest.skip("this engine does not answer queries")
    cells = {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells("m", ["margin", "sales"])}
    assert cells[("margin", "Q1")] == 40 and cells[("margin", "Q3")] == -5 and cells[("sales", "Q1")] == 100
    only = store.read_cells("m", ["sales"], where={"t": ["Q2"]})
    assert [c["v"] for c in only] == [120]


def test_paging_covers_every_cell_once(store):
    if "read_cells" not in store.capabilities:
        pytest.skip("this engine does not answer queries")
    seen, after = [], None
    while True:
        page = store.read_cells("m", ["sales"], limit=2, after=after)
        if not page:
            break
        seen += [c["coords"]["t"] for c in page]
        after = store.cursor(page[-1])
    assert seen == ["Q1", "Q2", "Q3"]


def test_one_cell_says_where_it_came_from(store):
    if "read_cell" not in store.capabilities:
        pytest.skip("this engine does not answer queries")
    assert store.read_cell("m", "margin", {"t": "Q1"})["kind"] == "calc"
    assert store.read_cell("m", "sales", {"t": "Q1"})["v"] == 100


def test_a_commit_is_calculated_when_written(store):
    if "append" not in store.capabilities:
        pytest.skip("this engine is not written to after the import")
    n = store.append("m", [{"line_item": "sales", "coords": {"t": "Q3"}, "value": 150}], "raise Q3")
    assert n == store.commits("m")[-1][0]
    got = {c["coords"]["t"]: c["v"] for c in store.read_cells("m", ["margin"])}
    assert got["Q3"] == 55


def test_failing_checks_are_listed_with_why_and_where(store, tmp_path):
    if "check_failures" not in store.capabilities:
        pytest.skip("this engine does not answer queries")
    m = build()
    m.add_check("margin_positive", lambda margin: margin > 0, coords={"t": "Q3"}, description="margin stays above zero")
    store.import_model("chk", *parts(m, tmp_path))
    failing = store.check_failures("chk")
    assert [f["check_id"] for f in failing] == ["margin_positive"] and failing[0]["at"] == {"t": "Q3"} and failing[0]["why"]
    assert store.check_failures("m") == []


def test_one_cell_that_is_not_there_is_the_callers_mistake(store):
    if "read_cell" not in store.capabilities:
        pytest.skip("this engine does not answer queries")
    with pytest.raises(tm.UnknownItem):
        store.read_cell("m", "nothing", {"t": "Q1"})
    with pytest.raises(ValueError, match="takes coords"):
        store.read_cell("m", "sales", {"quarter": "Q1"})


def test_a_cursor_stays_valid_after_a_write(store):
    if "read_cells" not in store.capabilities or "append" not in store.capabilities:
        pytest.skip("this engine does not page or append")
    first = store.read_cells("m", ["sales"], limit=1)
    cursor = store.cursor(first[-1])
    store.append("m", [{"line_item": "cost", "coords": {"t": "Q1"}, "value": 61}], "later")
    rest = store.read_cells("m", ["sales"], after=cursor)
    assert [c["coords"]["t"] for c in rest] == ["Q2", "Q3"]
    with pytest.raises(ValueError, match="cursor"):
        store.read_cells("m", ["sales"], after="not a cursor")


# == found by review: what must hold on every layout ==
def test_an_empty_label_is_a_label(store):
    m = tm.Model()
    m.add_dimension("t", ["", "Q1"])
    m.add_item("a", ("t",))
    row = lambda t, v: {"line_item": "a", "coords": {"t": t}, "value": v, "source": {}}
    store.import_model("e", m.to_dict(), [row("", 1)])
    store.append("e", [row("Q1", 2)])
    assert {c["coords"]["t"]: c["v"] for c in store.read_cells("e", ["a"])} == {"": 1, "Q1": 2}
    assert {r["coords"]["t"]: r["value"] for r in store.cells("e")} == {"": 1, "Q1": 2}
    assert store.read_cell("e", "a", {"t": ""})["v"] == 1


def test_a_write_that_fails_part_way_leaves_nothing_and_the_next_one_works(store, monkeypatch):
    from tracemodel.store import calc

    def look():
        return store.read_cells("m", ["sales", "cost", "margin"]), store.commits("m"), store.models()[0]["cells"]

    before = look()

    def boom(*a, **k):
        raise RuntimeError("stopped after the cells went in")

    with monkeypatch.context() as mp:
        mp.setattr(calc, "recalculate", boom)
        with pytest.raises(RuntimeError, match="stopped"):
            store.append("m", [{"line_item": "sales", "coords": {"t": "Q1"}, "value": 1000}])
    assert look() == before
    store.append("m", [{"line_item": "sales", "coords": {"t": "Q1"}, "value": 500}])
    assert {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells("m", ["sales", "margin"])}[("margin", "Q1")] == 440


def test_an_older_commit_listed_after_a_newer_one_does_not_replace_it(store):
    rows = [{"line_item": "sales", "coords": {"t": "Q1"}, "value": 2, "commit": 2}, {"line_item": "sales", "coords": {"t": "Q1"}, "value": 1, "commit": 1}]
    store.import_model("o", build().to_dict(), rows, commits=["first", "second"])
    assert [r["value"] for r in store.cells("o")] == [2]
    assert [r["value"] for r in store.cells("o", 1)] == [1]
    assert [h["value"] for h in store.read_cell("o", "sales", {"t": "Q1"})["history"]] == [1, 2]


def test_a_cursor_that_names_no_cell_is_refused_even_when_the_filter_keeps_nothing(store):
    bad = json.dumps(["sales", json.dumps(["Q9"])])
    with pytest.raises(ValueError, match="not a cursor"):
        store.read_cells("m", ["sales"], after=bad)
    with pytest.raises(ValueError, match="not a cursor"):
        store.read_cells("m", ["sales"], after=bad, where={"t": ["never used"]})


# == text values, and names that are not friendly ==
def test_text_values_of_every_shape_are_kept_and_never_taken_for_formulas(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2", "Q3", "Q4", "Q5"])
    m.add_item("note", ("t",), dtype=str)
    values = {"Q1": "שורה ראשונה\nשורה שנייה\t" + "x" * 300_000, "Q2": '{"formula": "lambda coords: 1"}', "Q3": "lambda coords: 1", "Q4": "", "Q5": "it's \"quoted\"; DROP TABLE cell; --"}
    store.import_model("n", m.to_dict(), [{"line_item": "note", "coords": {"t": t}, "value": v, "source": {"page": i}} for i, (t, v) in enumerate(values.items())])
    assert {c["coords"]["t"]: c["v"] for c in store.read_cells("n", ["note"])} == values
    assert {r["coords"]["t"]: r["value"] for r in store.cells("n")} == values
    store.append("n", [{"line_item": "note", "coords": {"t": "Q1"}, "value": "short"}], "restated")
    assert store.read_cell("n", "note", {"t": "Q1"})["v"] == "short"
    assert [h["value"] for h in store.read_cell("n", "note", {"t": "Q1"})["history"]] == [values["Q1"], "short"]
    assert store.read_cell("n", "note", {"t": "Q2"})["kind"] == "entered"


HOSTILE = ["it's", 'say "hi"', "a;b", "x -- y", "100%_", "back\\slash", "new\nline", "'); DROP TABLE cell; --", "]", "{\"a\": 1}", "é漢字"]


def test_names_and_labels_with_quotes_and_sql_in_them_are_only_data(store):
    m = tm.Model()
    dim, item = "d'\"; DROP TABLE cell; --", "measure"
    m.add_dimension(dim, HOSTILE)
    m.add_dimension("plain", ["x"])
    m.add_item(item, (dim, "plain"))
    name = "m'\"; DROP TABLE model; --"
    rows = [{"line_item": item, "coords": {dim: lab, "plain": "x"}, "value": i, "source": {}} for i, lab in enumerate(HOSTILE)]
    store.import_model(name, m.to_dict(), rows)
    store.append(name, [{"line_item": item, "coords": {dim: HOSTILE[0], "plain": "x"}, "value": 99}])
    got = {c["coords"][dim]: c["v"] for c in store.read_cells(name, [item])}
    assert got == {lab: (99 if i == 0 else i) for i, lab in enumerate(HOSTILE)}
    for lab in HOSTILE:
        assert [c["coords"][dim] for c in store.read_cells(name, [item], where={dim: [lab]})] == [lab]
        assert store.read_cell(name, item, {dim: lab, "plain": "x"})["v"] == got[lab]
    assert store.read_cells(name, [item], where={dim: ["not a label"]}) == []
    seen, after = [], None
    while page := store.read_cells(name, [item], limit=3, after=after):
        seen += [c["coords"][dim] for c in page]
        after = store.cursor(page[-1])
    assert sorted(seen) == sorted(HOSTILE)
    for forged in ('["a", "b"]', "not json", '[1, 2, 3]', json.dumps([item, "'); DROP TABLE cell; --"]), json.dumps(["x'", json.dumps(["y"])])):
        with pytest.raises(ValueError, match="not a cursor"):
            store.read_cells(name, [item], after=forged)
    assert {x["name"]: x["cells"] for x in store.models()}[name] == len(HOSTILE)


# == found by the second review ==
def test_a_cursor_must_name_a_cell_of_the_model(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2", "Q3"])
    m.add_item("a", ("t",))
    m.add_item("d", ("t",))
    row = lambda it, t: {"line_item": it, "coords": {"t": t}, "value": 1, "source": {}}
    store.import_model("c", m.to_dict(), [row("a", "Q1"), row("a", "Q3"), row("d", "Q2")])
    for bad in (["a", ["Q2"]], ["a", ["Q1", "extra"]], ["a", []], ["d", ["Q1"]], ["nope", ["Q1"]]):   # no cell there, the wrong number of labels, no such item
        with pytest.raises(ValueError, match="not a cursor"):
            store.read_cells("c", ["a", "d"], after=json.dumps([bad[0], json.dumps(bad[1])]))
    good = json.dumps(["a", json.dumps(["Q1"])])
    assert [(c["item"], c["coords"]["t"]) for c in store.read_cells("c", ["a", "d"], after=good)] == [("a", "Q3"), ("d", "Q2")]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_number_a_store_cannot_keep_is_refused_not_turned_into_nil(store, bad):
    from tracemodel.errors import InvalidValue
    with pytest.raises(InvalidValue, match="not a number a store can keep"):
        store.append("m", [{"line_item": "sales", "coords": {"t": "Q1"}, "value": bad}])
    with pytest.raises(InvalidValue):
        store.import_model("again", build().to_dict(), [{"line_item": "sales", "coords": {"t": "Q1"}, "value": bad}])
    assert [c["v"] for c in store.read_cells("m", ["sales"]) if c["coords"]["t"] == "Q1"] == [100]


@pytest.mark.parametrize("extra, why", [({"commit": 10**9}, "commit must be"), ({"commit": 0}, "commit must be"), ({"commit": True}, "commit must be"),
                                         ({"commit": "2"}, "commit must be"), ({"coords": {"t": "Q9"}}, "not a label of t"), ({"value": None, "drop": "value"}, "neither a value nor a formula")])
def test_an_imported_row_that_names_no_commit_or_label_the_model_has_is_refused(store, extra, why):
    row = {"line_item": "sales", "coords": {"t": "Q1"}, "value": 1, "source": {}}
    extra = dict(extra)
    drop = extra.pop("drop", None)
    row |= extra
    if drop:
        del row[drop]
    with pytest.raises(ValueError, match=why):
        store.import_model("bad", build().to_dict(), [row])
    assert "bad" not in {x["name"] for x in store.models()}


def test_rebuilding_from_the_log_keeps_text_hostile_names_and_empty_labels(tmp_path):
    from tracemodel.store.persistent import PersistentStore
    m = tm.Model()
    m.add_dimension("d'\"; --", ["", "it's", "é漢字", "{\"a\": 1}"])
    m.add_item("note", ("d'\"; --",), dtype=str)
    values = {"": "שורה\nשנייה" + "x" * 50_000, "it's": "lambda coords: 1", "é漢字": "", "{\"a\": 1}": '{"formula": 1}'}
    rows = [{"line_item": "note", "coords": {"d'\"; --": k}, "value": v, "source": {"k": k}} for k, v in values.items()]
    path = tmp_path / "rb.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m'\"", m.to_dict(), rows)
        s.append("m'\"", [{"line_item": "note", "coords": {"d'\"; --": "it's"}, "value": "later"}], "later")
        before = (s.cells("m'\""), s.read_cells("m'\"", ["note"]), s.commits("m'\""))
    with PersistentStore.rebuild(path) as s:
        assert (s.cells("m'\""), s.read_cells("m'\"", ["note"]), s.commits("m'\"")) == before


def test_a_result_a_store_cannot_keep_is_that_cells_error_not_a_null(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("a", ("t",))
    m.add_item("big", ("t",), formula='lambda a: a * 1e308 * 10')
    store.import_model("f", m.to_dict(), [{"line_item": "a", "coords": {"t": "Q1"}, "value": 1, "source": {}}, {"line_item": "a", "coords": {"t": "Q2"}, "value": 0, "source": {}}])
    got = {c["coords"]["t"]: c for c in store.read_cells("f", ["big"])}
    assert "not a number a store can keep" in got["Q1"]["err"] and got["Q1"]["v"] is None
    assert got["Q2"]["v"] == 0 and "err" not in got["Q2"]


def test_a_page_of_an_item_that_mixes_entered_and_calculated_cells_is_never_longer_than_its_limit(store):
    m = tm.Model()
    m.add_dimension("t", [f"p{i}" for i in range(12)])
    m.add_item("a", ("t",))
    m.add_item("b", ("t",), formula='lambda a: a + 1')
    rows = [{"line_item": "a", "coords": {"t": f"p{i}"}, "value": i, "source": {}} for i in range(0, 12, 2)]
    rows += [{"line_item": "b", "coords": {"t": f"p{i}"}, "value": 100 + i, "source": {}} for i in range(1, 12, 4)]     # entered cells of b among its calculated ones
    store.import_model("mix", m.to_dict(), rows)
    every = store.read_cells("mix", ["b"])
    assert len(every) > 5
    for limit in (1, 2, 3, 4):
        pages, after = [], None
        while page := store.read_cells("mix", ["b"], limit=limit, after=after):
            assert len(page) <= limit
            pages += page
            after = store.cursor(page[-1])
        assert pages == every


def test_a_reader_sees_a_write_whole_or_not_at_all(store, monkeypatch):
    from tracemodel.store import calc
    started, release = threading.Event(), threading.Event()
    real = calc.recalculate

    def slow(reader, commit):
        started.set()
        release.wait(10)
        return real(reader, commit)

    monkeypatch.setattr(calc, "recalculate", slow)
    before = {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells("m", ["sales", "margin"])}
    writer = threading.Thread(target=lambda: store.append("m", [{"line_item": "sales", "coords": {"t": "Q1"}, "value": 1000}]))
    writer.start()
    try:
        assert started.wait(5)
        during = {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells("m", ["sales", "margin"])}
        assert during == before                                   # the cells are in, the calculation is not: a reader sees neither
    finally:
        release.set()
        writer.join(10)
    after = {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells("m", ["sales", "margin"])}
    assert after[("sales", "Q1")] == 1000 and after[("margin", "Q1")] == 940
