"""Reads resolve a cell as of a head on the integer `ord` every derived row carries, not by joining commit ids."""

import pytest

duckdb = pytest.importorskip("duckdb")

import tracemodel as tm
from tracemodel.store import index as ix
from tracemodel.store import query as qm
from tracemodel.store.log_store import LogStore

DERIVED = ("definition", "cell", "calc", "edge", "check_run")


def model(tmp_path):
    model_dir = tmp_path / "root" / "m"
    repo = tm.Repo.open(model_dir, author="t")
    m = repo.model
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("units", ("t",))
    m.add_item("dbl", ("t",), formula='lambda x: x["units"] * 2')
    m.add_check("small", 'lambda x: x["dbl"] < 3', coords={"t": "Q1"})
    m.set_value("units", {"t": "Q1"}, 1.0)
    repo.commit("first")
    return model_dir, repo


def test_every_derived_row_carries_its_commits_ordinal(tmp_path):
    model_dir, repo = model(tmp_path)
    repo.model.set_value("units", {"t": "Q1"}, 2.0)
    repo.commit("second")
    ix.build_index(model_dir)
    with ix.open_reader(model_dir) as r:
        ordinal = dict(r.con.execute('SELECT id, ordinal FROM "commit"').fetchall())
        for table in DERIVED:
            rows = r.con.execute(f'SELECT "commit", ord FROM "{table}"').fetchall()
            assert rows, table
            assert all(o == ordinal[c] for c, o in rows), table


def test_a_read_as_of_main_is_one_range_and_builds_no_ancestry_table(tmp_path):
    model_dir, repo = model(tmp_path)
    for i in range(5):
        repo.model.set_value("units", {"t": "Q1"}, float(10 + i))
        repo.commit(f"step {i}")
    ix.build_index(model_dir)
    store = LogStore(tmp_path / "root")
    assert store.read_cell("m", "dbl", {"t": "Q1"})["v"] == 28.0
    q = store._q("m")
    head = q._head(None)
    assert head.table is None and head.runs == [(1, 6)]
    assert head.within("t.ord") == "(t.ord BETWEEN 1 AND 6)"
    tables = {n for (n,) in q._reader.con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    assert not any(n.startswith("anc") for n in tables)
    store.close()


def test_a_lineage_of_many_runs_falls_back_to_a_table_of_ordinals(tmp_path, monkeypatch):
    model_dir, repo = model(tmp_path)
    repo.new_branch("alt")
    for i in range(4):   # main and alt take turns, so main's ancestry is several runs of ordinals
        repo.checkout("alt")
        repo.model.set_value("units", {"t": "Q2"}, float(100 + i))
        repo.commit(f"alt {i}")
        repo.checkout("main")
        repo.model.set_value("units", {"t": "Q1"}, float(10 + i))
        repo.commit(f"main {i}")
    ix.build_index(model_dir)
    asked = [("units", {"t": "Q1"}), ("dbl", {"t": "Q1"}), ("units", {"t": "Q2"})]

    def answers(store, as_of):
        return ([store.read_cell("m", i, c, as_of=as_of)["v"] for i, c in asked], store.read_cells("m", ["units", "dbl"], as_of=as_of),
                store.aggregate("m", "units", [], as_of=as_of), store.commits("m", as_of), store.cells("m"))

    wide = LogStore(tmp_path / "root")
    narrow = LogStore(tmp_path / "root")
    heads = [None, "alt"]
    expect = {h: answers(wide, h) for h in heads}
    assert wide._q("m")._head(None).table is None and len(wide._q("m")._head(None).runs) > 2
    monkeypatch.setattr(qm, "_RUNS", 2)
    got = {h: answers(narrow, h) for h in heads}
    main = narrow._q("m")._head(None)
    assert main.table is not None and len(main.runs) > 2            # more runs than allowed: a table of integers
    assert "BETWEEN" not in main.within("t.ord") and main.table in main.within("t.ord")
    assert got == expect
    assert expect[None][0] == [13.0, 26.0, None] and expect["alt"][0][2] == 103.0
    assert [m for _, m in expect[None][3]] == ["first", "main 0", "main 1", "main 2", "main 3"]
    wide.close()
    narrow.close()
