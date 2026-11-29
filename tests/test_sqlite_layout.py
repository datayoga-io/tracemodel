"""The SQLite layout: cells as small integers. What it stores, and what the engine may rely on."""

import sqlite3

import pytest
from dict_layout import DictLayout

import tracemodel as tm
from tracemodel.store import calc
from tracemodel.store.persistent import PersistentStore


def sql(store, text, *args):
    con = sqlite3.connect(store.path)
    try:
        return con.execute(text, args).fetchall()
    finally:
        con.close()


def version_of(store, name):
    return sql(store, "SELECT def_version FROM model WHERE name = ?", name)[0][0]


@pytest.fixture
def store(tmp_path):
    with PersistentStore(tmp_path / "l.store", write=True) as s:
        yield s


def facts_model():
    """Three measures that share their coordinates, a scalar, and an item that has only one of the dimensions."""
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2", "Q3", "Q4"])
    m.add_dimension("co", ["acme", "bolt"])
    for it in ("qty", "price", "cost"):
        m.add_item(it, ("t", "co"))
    m.add_item("rate", ("t",))
    m.add_item("fee", ())
    return m


def fact(item, t=None, co=None, value=1):
    coords = {k: v for k, v in (("t", t), ("co", co)) if v is not None}
    return {"line_item": item, "coords": coords, "value": value, "source": {}}


def test_items_that_share_a_coordinate_set_share_one_row_of_it(store):
    rows = [fact(it, t, co) for it in ("qty", "price", "cost") for t in ("Q1", "Q2", "Q3") for co in ("acme", "bolt")]
    store.import_model("m", facts_model().to_dict(), rows)
    v = version_of(store, "m")
    assert sql(store, "SELECT count(*) FROM cell WHERE mv = ?", v) == [(18,)]
    assert sql(store, f"SELECT count(*) FROM coord_{v}") == [(6,)]                       # six combinations, however many measures


def test_a_label_id_is_given_when_it_is_first_used_and_the_rank_keeps_the_dimensions_own_order(store):
    store.import_model("m", facts_model().to_dict(), [fact("qty", "Q3", "acme"), fact("qty", "Q1", "acme"), fact("qty", "Q4", "bolt")])
    v = version_of(store, "m")
    got = {lab: (i, rank) for lab, i, rank in sql(store, "SELECT label, id, rank FROM label WHERE mv = ? AND dim = 0", v)}
    assert got == {"Q3": (1, 3), "Q1": (2, 1), "Q4": (3, 4)}      # ids in the order seen, ranks in the dimension's order
    # so a range is a join on rank, not a property of the ids
    in_range = sql(store, f"SELECT l.label FROM label l JOIN coord_{v} c ON c.d0 = l.id WHERE l.mv = ? AND l.dim = 0 AND l.rank BETWEEN 1 AND 3 ORDER BY l.rank", v)
    assert in_range == [("Q1",), ("Q3",)]


def test_an_item_with_no_dimensions_and_one_with_some_are_kept_and_filtered(store):
    store.import_model("m", facts_model().to_dict(), [fact("fee", value=9), fact("rate", "Q2", value=3), fact("qty", "Q2", "acme", 5)])
    assert [c["v"] for c in store.read_cells("m", ["fee"])] == [9]
    assert store.read_cells("m", ["rate"], where={"t": ["Q2"]})[0]["coords"] == {"t": "Q2"}
    assert store.read_cells("m", ["rate"], where={"co": ["acme"]}) == []            # it has no such dimension
    assert store.read_cell("m", "fee", {})["v"] == 9
    store.append("m", [fact("fee", value=10), fact("rate", "Q3", value=4)])
    assert sorted(c["v"] for c in store.read_cells("m", ["fee", "rate"])) == [3, 4, 10]


def test_a_filter_on_a_label_nobody_used_or_a_dimension_the_model_lacks_keeps_nothing(store):
    store.import_model("m", facts_model().to_dict(), [fact("qty", "Q1", "acme")])
    assert store.read_cells("m", ["qty"], where={"t": ["Q4"]}) == []
    assert store.read_cells("m", ["qty"], where={"nope": ["x"]}) == []
    assert store.read_cells("m", ["qty"], where={"t": ["Q1", "Q4"]})[0]["coords"] == {"t": "Q1", "co": "acme"}


def test_reading_never_builds_the_model(tmp_path, monkeypatch):
    path = tmp_path / "r.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", facts_model().to_dict(), [fact("qty", "Q1", "acme"), fact("fee", value=2)])
    monkeypatch.setattr(PersistentStore, "_make_definition", staticmethod(lambda *a: pytest.fail("the model was built for a read")))
    with PersistentStore(path) as s:
        assert [c["v"] for c in s.read_cells("m", ["qty"], where={"t": ["Q1"]})] == [1]
        assert s.read_cell("m", "qty", {"t": "Q1", "co": "acme"})["history"][0]["value"] == 1
        assert len(s.cells("m")) == 2 and s.check_failures("m") == []


def test_a_write_that_fails_after_it_gave_out_label_ids_leaves_none_behind(store, monkeypatch):
    store.import_model("m", facts_model().to_dict(), [fact("qty", "Q1", "acme")])

    def boom(*a, **k):
        raise RuntimeError("stopped after the cells went in")

    with monkeypatch.context() as mp:
        mp.setattr(calc, "recalculate", boom)
        with pytest.raises(RuntimeError, match="stopped"):
            store.append("m", [fact("qty", "Q3", "bolt")])
    assert [c["coords"]["t"] for c in store.read_cells("m", ["qty"])] == ["Q1"]
    store.append("m", [fact("qty", "Q4", "bolt", 7)])                                # the ids the failed write took are free again
    store.append("m", [fact("qty", "Q3", "bolt", 9)])                                # and the label it tried to add is a new one now
    got = {(c["coords"]["t"], c["coords"]["co"]): c["v"] for c in store.read_cells("m", ["qty"])}
    assert got == {("Q1", "acme"): 1, ("Q4", "bolt"): 7, ("Q3", "bolt"): 9}


def test_two_stores_on_one_file_give_out_label_ids_without_clashing(tmp_path):
    path = tmp_path / "two.store"
    with PersistentStore(path, write=True) as a:
        a.import_model("m", facts_model().to_dict(), [fact("qty", "Q1", "acme")])
        with PersistentStore(path, write=True) as b:
            a.append("m", [fact("qty", "Q2", "acme", 2)])
            b.append("m", [fact("qty", "Q3", "acme", 3)])
            a.append("m", [fact("qty", "Q4", "bolt", 4)])
            got = {c["coords"]["t"]: c["v"] for c in b.read_cells("m", ["qty"])}
    assert got == {"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4}
    v = version_of(a, "m")
    ids = [i for (i,) in sql(a, "SELECT id FROM label WHERE mv = ? AND dim = 0", v)]
    assert len(ids) == len(set(ids)) == 4


def test_a_file_is_opened_by_the_layout_that_made_it(tmp_path):
    path = tmp_path / "x.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", facts_model().to_dict(), [fact("fee", value=1)])
    assert sql(s, "SELECT value FROM meta WHERE key = 'layout'") == [("sqlite",)]
    with pytest.raises(ValueError, match="'sqlite' layout"):
        PersistentStore(path, layout=DictLayout())
    with pytest.raises(ValueError, match="'sqlite' layout"):
        PersistentStore(path, write=True, layout=DictLayout())


def test_a_model_imported_again_drops_the_cells_of_the_old_one(store):
    store.import_model("m", facts_model().to_dict(), [fact("qty", "Q1", "acme")])
    old = version_of(store, "m")
    store.import_model("m", facts_model().to_dict(), [fact("qty", "Q2", "bolt", 5)])
    assert version_of(store, "m") != old
    assert sql(store, "SELECT count(*) FROM cell WHERE mv = ?", old) == [(0,)] and sql(store, "SELECT count(*) FROM label WHERE mv = ?", old) == [(0,)]
    assert not sql(store, "SELECT name FROM sqlite_master WHERE name = ?", f"coord_{old}")
    assert [(c["coords"]["t"], c["v"]) for c in store.read_cells("m", ["qty"])] == [("Q2", 5)]


def test_a_rebuilt_file_reads_the_same(tmp_path):
    path = tmp_path / "rb.store"
    with PersistentStore(path, write=True) as s:
        s.import_model("m", facts_model().to_dict(), [fact("qty", "Q3", "acme", 3), fact("qty", "Q1", "bolt", 1), fact("fee", value=2)], commits=["load"])
        s.append("m", [fact("qty", "Q3", "acme", 30), fact("rate", "Q2", value=8)], "restate")
        before = (s.read_cells("m", ["qty", "rate", "fee"]), s.cells("m"), s.commits("m"))
    with PersistentStore.rebuild(path) as s:
        assert (s.read_cells("m", ["qty", "rate", "fee"]), s.cells("m"), s.commits("m")) == before


# == found by review ==
def test_a_rolled_back_import_leaves_no_shape_for_the_version_another_store_then_uses(tmp_path, monkeypatch):
    def one(dims):
        m = tm.Model()
        for d, labels in dims.items():
            m.add_dimension(d, labels)
        m.add_item("a", tuple(dims))
        return m.to_dict()

    row = lambda coords, v: {"line_item": "a", "coords": coords, "value": v, "source": {}}
    path = tmp_path / "rb.store"
    with PersistentStore(path, write=True) as first, PersistentStore(path, write=True) as second:
        with monkeypatch.context() as mp:
            mp.setattr(calc, "load", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stopped after create_model")))
            with pytest.raises(RuntimeError, match="stopped"):
                first.import_model("m", one({"t": ["Q1", "Q2"]}), [row({"t": "Q1"}, 1)])
        second.import_model("m", one({"u": ["x", "y", "z"], "t": ["Q1"]}), [row({"u": "y", "t": "Q1"}, 5)])   # the version the first took
        first.append("m", [row({"u": "z", "t": "Q1"}, 6)])
        assert sorted(c["v"] for c in first.read_cells("m", ["a"])) == [5, 6]


def test_a_model_imported_again_leaves_nothing_of_the_old_one_in_any_table(store):
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("a", ("t",))
    m.add_item("b", ("t",), formula='lambda x: x["a"] * 2')
    m.add_check("b_small", lambda x: x["b"] < 10, coords={"t": "Q1"}, description="small")
    rows = [fact("a", "Q1", value=3) | {"coords": {"t": "Q1"}}, {"line_item": "a", "coords": {"t": "Q1"}, "value": 9, "commit": 2, "source": {}}]
    store.import_model("m", m.to_dict(), rows, commits=["one", "two"])
    old = version_of(store, "m")
    from tracemodel.store.layouts.sqlite.schema import TABLES
    assert all(sql(store, f"SELECT count(*) FROM {t} WHERE mv = ?", old)[0][0] for t in ("cell", "version", "calc", "edge", "check_edge", "check_run", "label", "lmodel"))
    store.import_model("m", m.to_dict(), [])
    assert [sql(store, f"SELECT count(*) FROM {t} WHERE mv = ?", old)[0][0] for t in sorted(TABLES)] == [0] * len(TABLES)


def test_a_store_in_a_folder_with_url_characters_in_its_name_reads(tmp_path):
    folder = tmp_path / "a#b?c%d e"
    folder.mkdir()
    with PersistentStore(folder / "s.store", write=True) as s:
        s.import_model("m", facts_model().to_dict(), [fact("fee", value=3)])
    with PersistentStore(folder / "s.store") as s:
        assert [c["v"] for c in s.read_cells("m", ["fee"])] == [3]


def test_the_order_cells_come_back_in_does_not_depend_on_python_hash_order(tmp_path):
    """A write works out the cells it reaches in chunks held as sets, so the ids it gives the new ones must not follow hash order."""
    import subprocess
    import sys
    code = (
        "import sys, json, tracemodel as tm\n"
        "from tracemodel.store.persistent import PersistentStore\n"
        "m = tm.Model(); m.add_dimension('t', [f'p{i}' for i in range(12)]); m.add_dimension('s', ['x', 'y', 'z', 'w'])\n"
        "m.add_item('a', ('t', 's')); m.add_item('b', ('t', 's'), formula='lambda x: x[\"a\"] + 1')\n"
        "rows = [{'line_item': 'a', 'coords': {'t': f'p{i}', 's': s}, 'value': i, 'source': {}} for i in (3, 1, 2, 7, 5) for s in ('z', 'x', 'w')]\n"
        "with PersistentStore(sys.argv[1], write=True) as st:\n"
        "    st.import_model('m', m.to_dict(), [])\n"
        "    st.append('m', rows)\n"
        "    print(json.dumps([list(c['coords'].values()) for c in st.read_cells('m', ['b'])]))\n"
    )
    outs = []
    for seed in ("1", "2", "3"):
        r = subprocess.run([sys.executable, "-c", code, str(tmp_path / f"h{seed}.store")], capture_output=True, text=True,
                           env={"PYTHONHASHSEED": seed, "PATH": ""}, check=True)
        outs.append(r.stdout)
    assert outs[0] == outs[1] == outs[2] and outs[0].strip()


# == found by the second review ==
from tracemodel.store.calc import CellWrites
from tracemodel.store.layouts.sqlite.layout import SqliteLayout


@pytest.mark.parametrize("make", [SqliteLayout, DictLayout])
def test_a_calculated_nil_reads_as_nil_through_the_layout(tmp_path, make):
    with PersistentStore(tmp_path / "n.store", write=True, layout=make()) as s:
        s.import_model("m", facts_model().to_dict(), [fact("rate", "Q1", value=1)])
        d = s._definition("m")
        key = ("rate", ("Q2",))
        s.con.execute("BEGIN IMMEDIATE")
        s._layout.begin()
        s._layout.state(s.con, d).apply(CellWrites([{"key": key, "state": "nil", "value": None, "err": None, "commit_id": 1}], [], set()))
        s.con.execute("COMMIT")
        s._layout.release()
        with s._read() as cur:
            assert s._layout.current(cur, d.version, key) == {"v": None, "nil": True}
            assert s._layout.calc_state(cur, d.version, key)[0] == "nil"


@pytest.mark.parametrize("make", [SqliteLayout, DictLayout])
def test_marks_remember_what_was_worked_out_early_one_item_at_a_time(tmp_path, make):
    with PersistentStore(tmp_path / "k.store", write=True, layout=make()) as s:
        s.import_model("m", facts_model().to_dict(), [fact("qty", t, "acme") for t in ("Q1", "Q2")])
        d = s._definition("m")
        s.con.execute("BEGIN IMMEDIATE")
        s._layout.begin()
        marks = s._layout.state(s.con, d).begin_load()
        q1, q2, p1 = ("qty", ("Q1", "acme")), ("qty", ("Q2", "acme")), ("price", ("Q1", "acme"))
        assert not marks.has(q1) and marks.among([q1, q2]) == set()
        marks.add([q1, p1])
        assert marks.has(q1) and not marks.has(q2) and marks.has(p1)
        assert marks.among([q1, q2]) == {q1}
        marks.clear("qty")
        assert not marks.has(q1) and marks.has(p1)
        s.con.execute("ROLLBACK")
        s._layout.abort()


def test_label_ids_and_names_stay_right_when_the_memos_are_tiny(tmp_path, monkeypatch):
    from tracemodel.store.layouts.sqlite import coords as sqlite_coords
    monkeypatch.setattr(sqlite_coords, "MAX_MEMO", 2)
    m = tm.Model()
    m.add_dimension("t", [f"p{i}" for i in range(40)])
    m.add_dimension("s", ["x", "y", "z"])
    m.add_item("a", ("t", "s"))
    m.add_item("b", ("t", "s"), formula='lambda x: x["a"] * 2')
    rows = [{"line_item": "a", "coords": {"t": f"p{i}", "s": "xyz"[i % 3]}, "value": i, "source": {}} for i in range(40)]
    with PersistentStore(tmp_path / "t.store", write=True) as s:
        s.import_model("m", m.to_dict(), rows[:20])
        s.append("m", rows[20:])
        got = {(c["item"], c["coords"]["t"], c["coords"]["s"]): c["v"] for c in s.read_cells("m", ["a", "b"])}
    assert got == {**{("a", f"p{i}", "xyz"[i % 3]): i for i in range(40)}, **{("b", f"p{i}", "xyz"[i % 3]): i * 2 for i in range(40)}}


def test_a_cell_formula_that_reads_a_missing_cell_creates_its_coordinates_in_the_same_order_in_every_process(tmp_path):
    """The edges of a formula name cells that have no value yet, at coordinates nothing else has made; those must not follow hash order."""
    import subprocess
    import sys
    code = (
        "import sys, json, tracemodel as tm\n"
        "from tracemodel.store.persistent import PersistentStore\n"
        "m = tm.Model(); m.add_dimension('t', [f'p{i}' for i in range(10)]); m.add_dimension('s', ['x', 'y', 'z'])\n"
        "m.add_item('a', ('t', 's')); m.add_item('c', ('t', 's'))\n"
        "m.add_item('b', ('t', 's'), formula='lambda x: x[\"a\"] + x[\"c\"].lag(\"t\")')\n"
        "row = lambda it, i, s: {'line_item': it, 'coords': {'t': f'p{i}', 's': s}, 'value': i, 'source': {}}\n"
        "with PersistentStore(sys.argv[1], write=True) as st:\n"
        "    st.import_model('m', m.to_dict(), [])\n"
        "    st.append('m', [row('a', i, s) for i in (6, 5, 7) for s in ('z', 'x', 'y')])\n"
        "    st.append('m', [row('c', i, s) for i in (4, 5, 6) for s in ('x', 'y', 'z')])\n"
        "    print(json.dumps([list(c['coords'].values()) for c in st.read_cells('m', ['c'])]))\n"
    )
    outs = set()
    for seed in ("1", "2", "3", "4", "5"):
        r = subprocess.run([sys.executable, "-c", code, str(tmp_path / f"e{seed}.store")], capture_output=True, text=True,
                           env={"PYTHONHASHSEED": seed, "PATH": ""}, check=True)
        outs.add(r.stdout)
    assert len(outs) == 1 and next(iter(outs)).strip()


def test_a_memo_that_is_only_a_cache_starts_again_past_its_cap(monkeypatch):
    from tracemodel.store.layouts.sqlite import coords as sqlite_coords
    monkeypatch.setattr(sqlite_coords, "MAX_MEMO", 5)
    memo = {i: i for i in range(5)}
    sqlite_coords._remember(memo, {"a": 1})
    assert len(memo) == 6                                   # not past the cap yet: it grows
    sqlite_coords._remember(memo, {"b": 2})
    assert memo == {"b": 2}                                 # past it: it starts again


def test_a_filter_of_thousands_of_labels_gives_the_same_cells_as_the_labels_one_by_one(tmp_path):
    """Past a couple of thousand labels the filter travels as a JSON list instead of literals in the statement."""
    m = tm.Model()
    m.add_dimension("c", [f"c{i}" for i in range(3000)])
    m.add_dimension("u", ["x", "y"])
    m.add_item("a", ("c", "u"))
    rows = [{"line_item": "a", "coords": {"c": f"c{i}", "u": "xy"[i % 2]}, "value": i, "source": {}} for i in range(3000)]
    with PersistentStore(tmp_path / "big.store", write=True) as s:
        s.import_model("m", m.to_dict(), rows)
        wanted = [f"c{i}" for i in range(0, 3000, 1) if i % 6 != 5]                      # 2,500 labels
        got = s.read_cells("m", ["a"], where={"c": wanted, "u": ["x"]})
        assert sorted(c["v"] for c in got) == sorted(i for i in range(3000) if i % 6 != 5 and i % 2 == 0)
        assert len(s.read_cells("m", ["a"], where={"c": wanted, "u": ["x"]}, limit=7)) == 7


def test_the_order_cells_come_back_in_does_not_depend_on_python_hash_order_in_the_dictionary_layout_either(tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    code = (
        "import sys, json, tracemodel as tm\n"
        "sys.path.insert(0, sys.argv[2])\n"
        "from dict_layout import DictLayout\n"
        "from tracemodel.store.persistent import PersistentStore\n"
        "m = tm.Model(); m.add_dimension('t', [f'p{i}' for i in range(12)]); m.add_dimension('s', ['x', 'y', 'z', 'w'])\n"
        "m.add_item('a', ('t', 's')); m.add_item('b', ('t', 's'), formula='lambda x: x[\"a\"] + 1')\n"
        "rows = [{'line_item': 'a', 'coords': {'t': f'p{i}', 's': s}, 'value': i, 'source': {}} for i in (3, 1, 2, 7, 5) for s in ('z', 'x', 'w')]\n"
        "with PersistentStore(sys.argv[1], write=True, layout=DictLayout()) as st:\n"
        "    st.import_model('m', m.to_dict(), [])\n"
        "    st.append('m', rows)\n"
        "    print(json.dumps([list(c['coords'].values()) for c in st.read_cells('m', ['b'])]))\n"
    )
    outs = set()
    for seed in ("1", "2", "3", "4"):
        r = subprocess.run([sys.executable, "-c", code, str(tmp_path / f"dd{seed}.store"), str(Path(__file__).parent)], capture_output=True, text=True,
                           env={"PYTHONHASHSEED": seed, "PATH": ""}, check=True)
        outs.add(r.stdout)
    assert len(outs) == 1 and next(iter(outs)).strip()
