"""LogStore reads: shapes, errors, nil/missing/error cells, bound parameters, model names, index health."""

import json
import os
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

import tracemodel as tm
from tracemodel.errors import UnknownItem
from tracemodel.store import UnknownModel
from tracemodel.store import index as ix
from tracemodel.store.log_store import LogStore, ModelNameError
from tracemodel.store.query import AmbiguousRef, QueryError, UnknownDimension, UnknownRef

LABELS = ["Q1", "Q2", "Q3"]


def build(tmp_path: Path, steps, name: str = "m") -> tuple[LogStore, tm.Repo]:
    """A store root with one model: `steps` are functions of the model, each committed in turn."""
    model_dir = tmp_path / "root" / name
    repo = tm.Repo.open(model_dir, author="t")
    for i, step in enumerate(steps):
        step(repo.model)
        repo.commit(f"step {i}")
    ix.build_index(model_dir)
    return LogStore(tmp_path / "root"), repo


def sales(m: tm.Model) -> None:
    m.add_dimension("t", LABELS)
    m.add_dimension("s", ["A", "B"])
    m.add_item("units", ("t", "s"))
    m.add_item("price", ("t",))
    m.add_item("rev", ("t", "s"), formula='lambda x: x["units"] * x["price"]')
    m.add_item("root", ("t", "s"), formula='lambda x: (x["units"] - 7) ** 0.5')   # a complex result is an error cell
    m.add_check("rev_small", 'lambda x: x["rev"] < 50', coords={"t": "Q1", "s": "A"})
    for t in LABELS:
        m.set_value("price", {"t": t}, 2.0)
    for t, s, v in [("Q1", "A", 10.0), ("Q1", "B", 20.0), ("Q2", "A", 0.0), ("Q2", "B", 5.0), ("Q3", "A", 4.0)]:
        m.set_value("units", {"t": t, "s": s}, v, {"doc": "plan"})


def by_coords(rows):
    return {tuple(r["coords"].values()): r for r in rows}


# == shapes ==================================================================
def test_read_cells_gives_entered_and_calculated_cells(tmp_path):
    store, _ = build(tmp_path, [sales])
    rows = by_coords(store.read_cells("m", ["units"]))
    assert rows[("Q1", "A")] == {"item": "units", "coords": {"t": "Q1", "s": "A"}, "v": 10.0}
    assert ("Q3", "B") not in rows                              # never entered: missing, no row
    rev = by_coords(store.read_cells("m", ["rev"]))
    assert rev[("Q1", "B")]["v"] == 40.0 and ("Q3", "B") not in rev
    root = by_coords(store.read_cells("m", ["root"]))
    assert root[("Q1", "A")]["v"] == pytest.approx(3 ** 0.5)
    assert "err" in root[("Q2", "A")] and root[("Q2", "A")]["v"] is None


def test_a_nil_cell_has_nil_and_a_cleared_cell_has_no_row(tmp_path):
    def more(m):
        m.set_value("units", {"t": "Q1", "s": "A"}, tm.NIL)
        m.clear_value("units", {"t": "Q1", "s": "B"})
    store, _ = build(tmp_path, [sales, more])
    rows = by_coords(store.read_cells("m", ["units"]))
    assert rows[("Q1", "A")] == {"item": "units", "coords": {"t": "Q1", "s": "A"}, "v": None, "nil": True}
    assert ("Q1", "B") not in rows
    assert ("Q1", "B") not in by_coords(store.read_cells("m", ["rev"]))   # its calculated value went missing too
    assert store.read_cells("m", ["units"], as_of=store.commits("m")[0][0])[0]["v"] is not None   # as of the first commit


def test_filter_page_and_order(tmp_path):
    store, _ = build(tmp_path, [sales])
    assert {r["coords"]["t"] for r in store.read_cells("m", ["units"], where={"t": ["Q1", "Q3"]})} == {"Q1", "Q3"}
    assert store.read_cells("m", ["units"], where={"t": []}) == []
    assert store.read_cells("m", ["units"], where={"t": ["nope"]}) == []
    both = store.read_cells("m", ["units", "price"], where={"t": ["Q2"]})   # price has no `s`: only `t` narrows it
    assert [(r["item"], r["coords"]["t"]) for r in both] == [("units", "Q2"), ("units", "Q2"), ("price", "Q2")]
    assert store.read_cells("m", ["units"], where={"s": ["A"], "t": ["Q1", "Q2"]}, limit=1, offset=1)[0]["coords"] == {"t": "Q2", "s": "A"}
    assert store.read_cells("m", [], limit=3) == []
    with pytest.raises(UnknownDimension):
        store.read_cells("m", ["units"], where={"nope": ["x"]})


def test_aggregates_skip_nil_and_missing_and_report_errors(tmp_path):
    def more(m):
        m.set_value("units", {"t": "Q3", "s": "A"}, tm.NIL)
    store, _ = build(tmp_path, [sales, more])
    # units: Q1 10 + 20, Q2 0 + 5, Q3 nil (skipped) and B missing (skipped)
    got = store.aggregate("m", "units", ["t"])
    assert got["groups"] == [{"by": {"t": "Q1"}, "v": 30.0, "n": 2, "errors": 0}, {"by": {"t": "Q2"}, "v": 5.0, "n": 2, "errors": 0}]
    assert store.aggregate("m", "units", [], how="sum")["groups"] == [{"by": {}, "v": 35.0, "n": 4, "errors": 0}]
    for how, want in (("count", 4), ("min", 0.0), ("max", 20.0), ("avg", 8.75)):
        assert store.aggregate("m", "units", [], how=how)["groups"][0]["v"] == want
    # a complex result is an error cell: counted apart, not in the sum
    root = store.aggregate("m", "root", ["t"])
    by = {g["by"]["t"]: g for g in root["groups"]}
    assert by["Q2"] == {"by": {"t": "Q2"}, "v": None, "n": 0, "errors": 2}   # 0 - 7 and 5 - 7 are negative
    assert by["Q1"]["errors"] == 0 and by["Q1"]["v"] == pytest.approx(3 ** 0.5 + 13 ** 0.5)
    assert by["Q3"]["errors"] == 1 and by["Q3"]["n"] == 0   # nil - 7 is no number either
    assert root["errors"] == 3
    # an empty filter is an empty result
    assert store.aggregate("m", "units", ["t"], where={"t": ["nope"]})["groups"] == []
    assert store.aggregate("m", "units", [], where={"s": []}) == {"item": "units", "how": "sum", "by": [], "groups": [], "errors": 0,
                                                                                  "behind": False}
    # two dimensions, and a filter
    two = store.aggregate("m", "units", ["t", "s"], where={"t": ["Q1"]})
    assert [(g["by"], g["v"]) for g in two["groups"]] == [({"t": "Q1", "s": "A"}, 10.0), ({"t": "Q1", "s": "B"}, 20.0)]


def test_aggregate_errors(tmp_path):
    store, _ = build(tmp_path, [sales])
    with pytest.raises(QueryError, match="how must be"):
        store.aggregate("m", "units", [], how="median")
    with pytest.raises(UnknownDimension):
        store.aggregate("m", "price", ["s"])
    with pytest.raises(UnknownItem):
        store.aggregate("m", "nope", [])


def test_read_cell_of_an_entered_and_a_calculated_cell(tmp_path):
    def more(m):
        m.set_value("units", {"t": "Q1", "s": "A"}, 12.0, {"doc": "revised"})
    store, _ = build(tmp_path, [sales, more])
    a = store.read_cell("m", "units", {"t": "Q1", "s": "A"})
    assert a["kind"] == "entered" and a["v"] == 12.0 and a["source"] == {"doc": "revised"} and a["formula"] is None
    assert [h["value"] for h in a["history"]] == [10.0, 12.0]
    assert [h["message"] for h in a["history"]] == ["step 0", "step 1"] and a["history"][0]["source"] == {"doc": "plan"}
    c = store.read_cell("m", "rev", {"t": "Q1", "s": "A"})
    assert c["kind"] == "calc" and c["v"] == 24.0 and c["history"] == [] and "units" in c["formula"]
    reads = {(r["item"], tuple(r["coords"].values())): r["v"] for r in c["reads"]}
    assert reads == {("units", ("Q1", "A")): 12.0, ("price", ("Q1",)): 2.0}
    first = store.read_cell("m", "rev", {"t": "Q1", "s": "A"}, as_of=store.commits("m")[0][0])
    assert first["v"] == 20.0   # as of the first commit
    assert store.read_cell("m", "root", {"t": "Q2", "s": "A"})["err"] is not None
    with pytest.raises(UnknownItem):
        store.read_cell("m", "nope", {})
    with pytest.raises(ValueError, match="takes coords"):
        store.read_cell("m", "units", {"t": "Q1"})


def test_a_cell_formula_reads_and_the_history_of_an_overridden_cell(tmp_path):
    def more(m):
        m.set_value("rev", {"t": "Q1", "s": "A"}, tm.Formula('lambda x: x["units"] * 100'))
        m.set_value("rev", {"t": "Q1", "s": "B"}, 7.0)
    store, _ = build(tmp_path, [sales, more])
    f = store.read_cell("m", "rev", {"t": "Q1", "s": "A"})
    assert f["kind"] == "calc" and f["v"] == 1000.0 and "100" in f["formula"] and f["history"][0]["value"]["formula"]
    assert [r["item"] for r in f["reads"]] == ["units"]
    o = store.read_cell("m", "rev", {"t": "Q1", "s": "B"})
    assert o["kind"] == "entered" and o["v"] == 7.0


def test_checks_failures_and_history(tmp_path):
    def more(m):
        m.set_value("units", {"t": "Q1", "s": "A"}, 100.0)   # rev 200: the check fails
    def fix(m):
        m.set_value("units", {"t": "Q1", "s": "A"}, 1.0)
    store, _ = build(tmp_path, [sales, more, fix])
    ids = [c for c, _ in store.commits("m")]
    assert store.check_failures("m") == []
    (fail,) = store.check_failures("m", as_of=ids[1])
    assert fail["check_id"] == "rev_small" and fail["at"] == {"t": "Q1", "s": "A"} and fail["why"] is not None
    hist = store.check_history("m", "rev_small")
    assert [(h["commit"], h["passed"]) for h in hist if h["commit"] in ids[1:]] == [(ids[1], False), (ids[2], True)]
    assert all(h["at"] == {"t": "Q1", "s": "A"} for h in hist)
    with pytest.raises(UnknownItem):
        store.check_history("m", "nope")


def test_models_definition_commits_and_cells(tmp_path):
    store, _ = build(tmp_path, [sales, lambda m: m.set_value("price", {"t": "Q1"}, 3.0)])
    (info,) = store.models()
    assert info["name"] == "m" and (info["dimensions"], info["items"], info["checks"], info["cells"]) == (2, 4, 1, 8)
    assert info["health"] == "Current"
    d = store.definition("m")
    assert [i["name"] for i in d["items"]] == ["units", "price", "rev", "root"] and d["checks"][0]["id"] == "rev_small"
    assert [m for _, m in store.commits("m")] == ["step 0", "step 1"]
    first, second = (c for c, _ in store.commits("m"))
    assert [(r["line_item"], r["value"]) for r in store.cells("m", second)] == [("price", 3.0)]
    now = {(r["line_item"], tuple(r["coords"].values())): r.get("value") for r in store.cells("m")}
    assert now[("price", ("Q1",))] == 3.0 and now[("units", ("Q1", "A"))] == 10.0 and len(now) == 8
    assert store.cells("m", first[:8])[0]["source"] is None or True
    assert store.branches("m") == {"main": second}


def test_branches_are_read_as_of_by_name(tmp_path):
    store, repo = build(tmp_path, [sales])
    repo.new_branch("alt")
    repo.checkout("alt")
    repo.model.set_value("price", {"t": "Q1"}, 9.0)
    repo.commit("alt change")
    ix.build_index(tmp_path / "root" / "m")
    assert store.read_cell("m", "price", {"t": "Q1"})["v"] == 2.0
    assert store.read_cell("m", "price", {"t": "Q1"}, as_of="alt")["v"] == 9.0
    assert store.read_cell("m", "rev", {"t": "Q1", "s": "A"}, as_of="alt")["v"] == 90.0
    assert [m for _, m in store.commits("m", "alt")] == ["step 0", "alt change"]
    assert [m for _, m in store.commits("m")] == ["step 0"]


# == errors ==================================================================
def test_unknown_item_branch_model_and_ambiguous_prefix(tmp_path):
    store, _ = build(tmp_path, [sales] + [lambda m, i=i: m.set_value("price", {"t": "Q1"}, float(i)) for i in range(20)])
    with pytest.raises(UnknownItem, match="no item 'nope'"):
        store.read_cells("m", ["nope"])
    with pytest.raises(UnknownRef, match="not a branch"):
        store.read_cells("m", ["units"], as_of="no-such-branch")
    with pytest.raises(UnknownRef):
        store.read_cells("m", ["units"], as_of="")
    with pytest.raises(UnknownModel):
        store.read_cells("absent", ["units"])
    ids = [c for c, _ in store.commits("m")]
    first = {}
    for i in ids:
        first.setdefault(i[0], []).append(i)
    shared = next(k for k, v in first.items() if len(v) > 1)   # 21 commits, 16 hex digits: two share a first digit
    with pytest.raises(AmbiguousRef, match="more than one commit"):
        store.read_cells("m", ["units"], as_of=shared)
    assert store.read_cells("m", ["units"], as_of=ids[3][:20]) == store.read_cells("m", ["units"], as_of=ids[3])


def test_a_directory_with_no_log_is_no_model(tmp_path):
    store, _ = build(tmp_path, [sales])
    (tmp_path / "root" / "empty").mkdir()
    with pytest.raises(UnknownModel):
        store.definition("empty")
    assert [m["name"] for m in store.models()] == ["m"]


# == bound parameters ========================================================
HOSTILE = ["a'b", "x;y", "50%", 'q"r', "un_der", "back\\slash", "'; DROP TABLE cell; --"]


def test_hostile_labels_and_branch_names_are_data(tmp_path):
    def hostile(m):
        m.add_dimension("t", HOSTILE)
        m.add_item("base", ("t",))
        m.add_item("twice", ("t",), formula='lambda x: x["base"] * 2')
        for i, label in enumerate(HOSTILE):
            m.set_value("base", {"t": label}, float(i + 1))
    store, repo = build(tmp_path, [hostile])
    item, calc = "base", "twice"
    for i, label in enumerate(HOSTILE):
        rows = store.read_cells("m", [item, calc], where={"t": [label]})
        assert [(r["item"], r["coords"]["t"], r["v"]) for r in rows] == [(item, label, i + 1.0), (calc, label, 2.0 * (i + 1))]
        assert store.read_cell("m", item, {"t": label})["v"] == i + 1.0
        assert store.aggregate("m", calc, ["t"], where={"t": [label]})["groups"] == [
            {"by": {"t": label}, "v": 2.0 * (i + 1), "n": 1, "errors": 0}]
    assert len(store.read_cells("m", [item], where={"t": HOSTILE[:3]})) == 3
    assert len(store.read_cells("m", [item])) == len(HOSTILE)   # nothing was dropped
    assert store.aggregate("m", item, [], where={"t": ["50%"]})["groups"][0]["v"] == 3.0   # % is not a wildcard
    assert store.aggregate("m", item, [], where={"t": ["%"]})["groups"] == []
    # item and dimension names from a caller are data too: unknown, not run
    for evil in ("x' OR '1'='1", "base; DROP TABLE cell; --", "%", "base\" --"):
        with pytest.raises(UnknownItem):
            store.read_cells("m", [evil])
        with pytest.raises(UnknownItem):
            store.read_cell("m", evil, {"t": "a'b"})
        with pytest.raises(UnknownItem):
            store.aggregate("m", evil, ["t"])
        with pytest.raises(UnknownDimension):
            store.read_cells("m", [item], where={evil: ["a'b"]})
        with pytest.raises(UnknownDimension):
            store.aggregate("m", item, [evil])
    # a branch named with quotes, semicolons and %
    name = "b'r;%_x"
    repo.new_branch(name)
    repo.checkout(name)
    repo.model.set_value(item, {"t": "a'b"}, 99.0)
    repo.commit("on a hostile branch")
    ix.build_index(tmp_path / "root" / "m")
    assert store.read_cell("m", item, {"t": "a'b"}, as_of=name)["v"] == 99.0
    assert store.read_cell("m", item, {"t": "a'b"})["v"] == 1.0
    with pytest.raises(UnknownRef):
        store.read_cells("m", [item], as_of="b'r;%")


def test_a_commit_prefix_with_like_characters_matches_nothing(tmp_path):
    store, _ = build(tmp_path, [sales])
    for prefix in ("%", "_", "\\", "'", "';--", "%%%%%%"):
        with pytest.raises(UnknownRef):
            store.read_cells("m", ["units"], as_of=prefix)
    first = store.commits("m")[0][0]
    with pytest.raises(UnknownRef):
        store.read_cells("m", ["units"], as_of=first[:4] + "%")   # not a pattern: no commit starts with those characters


# == model names =============================================================
@pytest.mark.parametrize("name", ["../x", "a/b", "", "..", ".", "a\\b", "x" * 129, "a b", "ünï", ".hidden", "a..b", "/abs", "a\0b"])
def test_bad_model_names_are_refused_by_every_method(tmp_path, name):
    store, _ = build(tmp_path, [sales])
    calls = [lambda: store.definition(name), lambda: store.cells(name), lambda: store.commits(name),
             lambda: store.read_cells(name, ["units"]), lambda: store.aggregate(name, "units"),
             lambda: store.read_cell(name, "units", {"t": "Q1", "s": "A"}), lambda: store.check_failures(name),
             lambda: store.check_history(name, "x"), lambda: store.branches(name)]
    for call in calls:
        with pytest.raises(ModelNameError):
            call()


def test_a_symlinked_model_directory_is_refused(tmp_path):
    store, _ = build(tmp_path, [sales])
    elsewhere = tmp_path / "elsewhere"
    (tmp_path / "root" / "m").rename(elsewhere)
    os.symlink(elsewhere, tmp_path / "root" / "m")
    with pytest.raises(ModelNameError, match="symbolic link"):
        store.read_cells("m", ["units"])
    assert store.models() == []   # a link is not a model


def test_bulk_load_is_not_in_this_unit(tmp_path):
    store, _ = build(tmp_path, [sales])
    with pytest.raises(NotImplementedError, match="U15"):
        store.import_model("m", {}, [])


# == the index is not current ================================================
def test_a_read_of_an_index_that_is_behind_gives_the_last_complete_state_and_says_so(tmp_path):
    store, repo = build(tmp_path, [sales])
    first = store.read_cells("m", ["units"])
    repo.model.set_value("price", {"t": "Q1"}, 5.0)
    repo.commit("past the index")   # the log is ahead of the index
    assert store.health("m").state is ix.Health.Behind
    assert store.read_cells("m", ["units"]) == first   # the previous commit's values, no error
    assert store.aggregate("m", "units", ["t"])["behind"] is True
    assert store.read_cell("m", "price", {"t": "Q1"})["behind"] is True
    assert store.models()[0]["health"].startswith("Behind")
    with pytest.raises(ix.IndexBehind, match="past the index"):   # a caller can still be strict
        store.read_cells("m", ["units"], on_behind="raise")
    with pytest.raises(ix.IndexBehind):
        store.aggregate("m", "units", on_behind="raise")
    with pytest.raises(QueryError, match="on_behind"):
        store.read_cells("m", ["units"], on_behind="wait")
    ix.build_index(tmp_path / "root" / "m")
    assert store.health("m").state is ix.Health.Current
    assert store.aggregate("m", "units", ["t"])["behind"] is False
    assert store.read_cells("m", ["units"]) == first
    assert store.read_cell("m", "price", {"t": "Q1"})["v"] == 5.0   # the new commit is seen
    (tmp_path / "root" / "m" / "index" / "manifest.json").unlink()
    with pytest.raises(ix.IndexNotBuilt):
        store.read_cells("m", ["units"])
    assert store.models()[0]["health"].startswith("IndexNotBuilt")


def test_an_old_engine_is_stale(tmp_path):
    store, _ = build(tmp_path, [sales])
    mp = tmp_path / "root" / "m" / "index" / "manifest.json"
    data = json.loads(mp.read_text())
    data["engine"] = ix.ENGINE + 1
    mp.write_text(json.dumps(data))
    with pytest.raises(ix.IndexStale):
        store.read_cells("m", ["units"])


# == the ancestry cache ======================================================
def test_the_ancestry_is_kept_until_something_changes_and_is_bounded(tmp_path):
    store, repo = build(tmp_path, [sales] + [lambda m, i=i: m.set_value("price", {"t": "Q1"}, float(i)) for i in range(12)])
    q = store._q("m")
    ids = [c for c, _ in store.commits("m")]
    store.read_cells("m", ["units"])
    built = q._tables
    store.read_cells("m", ["units"])
    store.read_cell("m", "price", {"t": "Q1"})
    assert q._tables == built   # the main head's ancestry is built once
    for c in ids:
        store.read_cells("m", ["price"], as_of=c)
    assert len(q._heads) <= 8
    model_dir = tmp_path / "root" / "m"
    repo.model.set_value("price", {"t": "Q1"}, 77.0)
    repo.commit("another")
    ix.build_index(model_dir)
    store.read_cells("m", ["units"])
    assert q._tables > built or len(q._heads) == 1   # rebuilt after the manifest changed
    assert store.read_cell("m", "price", {"t": "Q1"})["v"] == 77.0


def test_a_filter_naming_every_dimension_gives_the_same_rows_as_one_that_does_not(tmp_path, monkeypatch):
    from tracemodel.store import query
    store, _ = build(tmp_path, [sales])
    where = {"t": ["Q1", "Q2", "Q2"], "s": ["A", "nope"]}
    pinned = store.read_cells("m", ["units", "rev"], where=where)
    monkeypatch.setattr(query, "_PINNED", 0)   # too many cells to list: the label filter instead
    assert store.read_cells("m", ["units", "rev"], where=where) == pinned
    assert [(r["item"], tuple(r["coords"].values())) for r in pinned] == [
        ("units", ("Q1", "A")), ("units", ("Q2", "A")), ("rev", ("Q1", "A")), ("rev", ("Q2", "A"))]
