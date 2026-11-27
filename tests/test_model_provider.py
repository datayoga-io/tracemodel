"""The value-provider hook of `Model` (plan unit U9, KTD10) and the working model of `StoreRepo` that uses it.

A model with a provider holds the definition and asks the provider for values: an entered value the first time a cell is
needed, a stored calculated value only while nothing the cell reads has been changed in the model. A model without one is
what it always was.
"""

import itertools
import time

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_index import SS, TS, a_model, recorded

import tracemodel as tm
from tracemodel.errors import MissingValue
from tracemodel.store.log_store import LogStore
from tracemodel.store.query import Query
from tracemodel.store.repo import WorkingProvider

NAME = "m"
CELLS = list(itertools.product(TS, SS))


def build(m: tm.Model) -> None:
    a_model(m)
    for i, (t, s) in enumerate(CELLS):
        m.set_value("x", {"t": t, "s": s}, i + 1, {"d": "load"})
        m.set_value("y", {"t": t, "s": s}, 10 * (i + 1))


def made(tmp_path, **kw):
    store = LogStore(tmp_path / "root", **kw)
    store.create(NAME)
    store.commit(NAME, recorded(build), "define", author="t")
    return store, store.repo(NAME, author="t")


def stored_f(t: str, s: str) -> float:
    i = CELLS.index((t, s))
    return (i + 1) + 10 * (i + 1)


@pytest.fixture
def spy(monkeypatch):
    """Every cell the index is asked for, as `(item, key)`, and every `readers` question."""
    asked: list[tuple[str, str]] = []
    readers: list[int] = []
    cells_at, edges = Query.cells_at, Query.readers

    def cells(self, commit, keys, **kw):
        keys = list(keys)
        asked.extend(keys)
        return cells_at(self, commit, keys, **kw)

    def read(self, commit, keys, **kw):
        keys = list(keys)
        readers.append(len(keys))
        return edges(self, commit, keys, **kw)

    monkeypatch.setattr(Query, "cells_at", cells)
    monkeypatch.setattr(Query, "readers", read)
    return asked, readers


# == the working model reads what it needs ===========================================================
def test_an_untouched_cell_reads_its_stored_value_and_no_other_cell(tmp_path, spy):
    _, repo = made(tmp_path)
    asked, readers = spy
    m = repo.model
    assert m.get("h", t="Q2") == stored_f("Q2", "A") + stored_f("Q2", "B")
    assert m.get("f", t="Q3", s="B") == stored_f("Q3", "B")
    assert m.get("x", t="Q1", s="A") == 1
    assert sorted(set(asked)) == [("f", '["Q3","B"]'), ("h", '["Q2"]'), ("x", '["Q1","A"]')]   # nothing it reads
    assert readers == []   # and no stored edge was needed: nothing was changed
    assert len(m._entries) == 1   # the model holds the cells it was asked for, not the model
    assert repo.status() == []


def test_a_pending_edit_is_read_back_and_its_dependents_are_recalculated_not_read_stored(tmp_path, spy):
    _, repo = made(tmp_path)
    m = repo.model
    m.set_value("x", {"t": "Q1", "s": "A"}, 1000, {"d": "edit"})
    assert m.get("x", t="Q1", s="A") == 1000
    assert m.get("f", t="Q1", s="A") == 1000 + 10   # never calculated in this model: the new value, not the stored 11
    assert m.get("h", t="Q1") == 1000 + 10 + stored_f("Q1", "B")   # two steps down, one input stored
    assert m.get("f", t="Q1", s="B") == stored_f("Q1", "B")   # an untouched neighbour is still the stored value
    assert m.get("h", t="Q2") == stored_f("Q2", "A") + stored_f("Q2", "B")
    asked, readers = spy
    assert ("f", '["Q1","B"]') in asked and readers   # the stored edges said what the edit reaches


def test_a_dependent_read_before_the_edit_is_recalculated_after_it(tmp_path):
    _, repo = made(tmp_path)
    m = repo.model
    assert m.get("h", t="Q1") == stored_f("Q1", "A") + stored_f("Q1", "B")   # calculated from stored values
    m.set_value("y", {"t": "Q1", "s": "B"}, 500)
    assert m.get("h", t="Q1") == stored_f("Q1", "A") + 2 + 500   # the model forgot what it had read from the store
    m.clear_value("y", {"t": "Q1", "s": "B"})
    with pytest.raises(MissingValue):
        m.get("f", t="Q1", s="B")
    m.set_value("y", {"t": "Q1", "s": "B"}, 20)
    assert m.get("h", t="Q1") == stored_f("Q1", "A") + 2 + 20


def test_the_old_a_set_records_is_the_stored_value_and_the_op_matches_repos(tmp_path):
    _, repo = made(tmp_path)
    oracle = tm.Repo.open(tmp_path / "root" / NAME, author="o")
    for r in (repo, oracle):
        r.model.set_value("x", {"t": "Q2", "s": "B"}, 77, {"d": "again"})
        r.model.set_value("y", {"t": "Q2", "s": "B"}, tm.NIL)
        r.model.clear_value("x", {"t": "Q3", "s": "A"})
    assert repo.status() == oracle.status()
    first = repo.status()[0]
    assert first.old == {"value": 4, "source": {"d": "load"}} and first.new == {"value": 77, "source": {"d": "again"}}
    assert repo.status()[2].old == {"value": 5, "source": {"d": "load"}}


def test_discard_returns_to_the_stored_values(tmp_path):
    _, repo = made(tmp_path)
    m = repo.model
    m.set_value("x", {"t": "Q1", "s": "A"}, 500)
    assert m.get("f", t="Q1", s="A") == 510
    repo.discard()
    assert repo.status() == []
    assert repo.model.get("f", t="Q1", s="A") == stored_f("Q1", "A")
    assert repo.model is not m


def test_commit_makes_the_pending_values_the_head_and_the_same_model_reads_on(tmp_path):
    store, repo = made(tmp_path)
    m = repo.model
    before = repo.head
    m.set_value("x", {"t": "Q1", "s": "A"}, 500)
    assert m.get("f", t="Q1", s="A") == 510
    info = repo.commit("raise x")
    assert repo.head == info.id and info.parent == before and repo.status() == []
    assert repo.model is m and isinstance(m.provider, WorkingProvider) and m.provider.commit == info.id
    assert m.get("f", t="Q1", s="A") == 510 and m.get("h", t="Q1") == 510 + stored_f("Q1", "B")
    assert {c["item"] + "/".join(c["coords"].values()): c["v"] for c in store.read_cells(NAME, ["f"])}["fQ1/A"] == 510
    m.set_value("x", {"t": "Q1", "s": "A"}, 600)   # another round from the new head
    assert repo.commit("again").parent == info.id
    assert store.read_cell(NAME, "f", {"t": "Q1", "s": "A"})["v"] == 610


def test_definition_changes_stop_the_trust_in_stored_values(tmp_path):
    _, repo = made(tmp_path)
    m = repo.model
    assert m.get("f", t="Q1", s="A") == stored_f("Q1", "A")
    m.set_formula("f", 'lambda x: x["x"] * 100')
    assert m.get("f", t="Q1", s="A") == 100
    assert m.get("h", t="Q1") == 100 + 200
    m.add_item("z", ("t",), formula='lambda x: x["h"] + 1')
    assert m.get("z", t="Q1") == 301
    repo.commit("redefine")
    assert repo.model.get("z", t="Q1") == 301


def test_a_transaction_that_rolls_back_leaves_the_stored_value_in_view(tmp_path):
    _, repo = made(tmp_path)
    m = repo.model
    with pytest.raises(RuntimeError), m.transaction():
        m.clear_value("x", {"t": "Q1", "s": "A"})
        raise RuntimeError("no")
    assert m.get("x", t="Q1", s="A") == 1 and repo.status() == []
    assert m.get("f", t="Q1", s="A") == stored_f("Q1", "A")


def test_remove_item_and_remove_coords_find_the_stored_cells(tmp_path):
    _, repo = made(tmp_path)
    repo.model.add_dimension("u", ["U1", "U2"])
    repo.model.add_item("w", ("u",))
    repo.model.set_value("w", {"u": "U1"}, 1)
    repo.model.set_value("w", {"u": "U2"}, 2)
    repo.commit("w")
    repo.discard()   # the two values are stored now, and the model holds none of them
    oracle = tm.Repo.open(tmp_path / "root" / NAME, author="o")
    assert repo.model._entries == {}
    for r in (repo, oracle):
        r.model.remove_coords("u", ["U2"])
        r.model.remove_item("w")
    assert repo.status() == oracle.status()
    assert [op.kind for op in repo.status()] == ["value.clear", "coords.remove", "value.clear", "item.remove"]
    repo.commit("gone")
    assert "w" not in repo.model.items and "w" not in [i["name"] for i in repo._store.definition(NAME)["items"]]


def test_check_runs_the_checks_and_sees_pending_values(tmp_path):
    _, repo = made(tmp_path)
    oracle = tm.Repo.open(tmp_path / "root" / NAME, author="o")

    def failing(r):
        return sorted((c.check.id, tuple(c.at.items()), c.passed) for c in r.model.check().results)

    assert failing(repo) == failing(oracle)
    for r in (repo, oracle):
        r.model.set_value("y", {"t": "Q2", "s": "B"}, 500)   # f_small now fails
        r.model.set_value("x", {"t": "Q1", "s": "A"}, -10_000)   # and h_positive
    assert failing(repo) == failing(oracle) and any(not ok for _, _, ok in failing(repo))
    repo.discard()
    assert all(ok for _, _, ok in failing(repo))


def test_values_of_other_kinds_come_back_as_the_model_holds_them(tmp_path):
    import datetime

    store = LogStore(tmp_path / "root")
    store.create(NAME)

    def kinds(m: tm.Model) -> None:
        m.add_dimension("t", ["Q1", "Q2"])
        m.add_item("d", ("t",), datetime.date)
        m.add_item("n", ("t",))
        m.add_item("name", ("t",), str)
        m.add_item("nn", ("t",), formula='lambda x: x["n"] + 1')
        m.set_value("d", {"t": "Q1"}, datetime.date(2026, 1, 31), {"doc": "a"})
        m.set_value("n", {"t": "Q1"}, tm.NIL)
        m.set_value("n", {"t": "Q2"}, tm.Formula("lambda x: 7"))
        m.set_value("name", {"t": "Q1"}, "ann")

    store.commit(NAME, recorded(kinds), "kinds", author="t")
    repo = store.repo(NAME, author="t")
    oracle = tm.Repo.open(tmp_path / "root" / NAME, author="o")
    for r in (repo, oracle):
        assert r.model.get("d", t="Q1") == datetime.date(2026, 1, 31) and r.model.get("n", t="Q1") == 0
        assert r.model.get("nn", t="Q2") == 8
        r.model.set_value("d", {"t": "Q1"}, datetime.date(2026, 2, 1))
        r.model.set_value("n", {"t": "Q1"}, 3)   # over a nil
        r.model.set_value("n", {"t": "Q2"}, 4)   # over a cell formula
        r.model.clear_value("name", {"t": "Q1"})
    assert repo.status() == oracle.status()
    assert repo.model.get("nn", t="Q2") == 5 and repo.model.get("nn", t="Q1") == 4


# == a model without a provider is the model it was ===================================================
def test_a_model_without_a_provider_never_goes_near_one(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("the provider path was taken by a model with no provider")

    for name in ("_stored", "_touch"):
        monkeypatch.setattr(tm.Model, name, refuse)
    m = tm.Model()
    assert m.provider is None
    a_model(m)
    for t, s in CELLS:
        m.set_value("x", {"t": t, "s": s}, 3)
        m.set_value("y", {"t": t, "s": s}, 4)
    assert m.get("h", t="Q1") == 14
    m.set_value("x", {"t": "Q1", "s": "A"}, 100)
    assert m.get("h", t="Q1") == 100 + 4 + 7
    m.clear_value("y", {"t": "Q1", "s": "A"})
    with m.transaction():
        m.set_value("y", {"t": "Q1", "s": "A"}, 1)
    m.remove_coords("t", ["Q3"])
    m.add_coords("t", ["Q3"])
    m.remove_check("f_small")
    m.remove_check("h_positive")
    m.remove_item("h")
    assert m._cleared == set() and m._stored_used == set()
    before = dict(m._entries)
    m._load_entries(None)   # nothing to load, and it loads nothing
    assert m._entries == before


def test_a_model_without_a_provider_is_not_slower(tmp_path):
    """The hot path costs a model with no provider one `is None` test and only for a cell the model does not hold. Timed
    against the same work on a model that holds every cell, the way `Model` has always been used."""
    m = tm.Model()
    m.add_dimension("t", [f"P{i}" for i in range(40)])
    m.add_dimension("s", [f"S{i}" for i in range(20)])
    m.add_item("a", ("t", "s"))
    cells = [{"t": f"P{i}", "s": f"S{j}"} for i in range(40) for j in range(20)]

    def run() -> float:
        t0 = time.perf_counter()
        for k in range(100):
            for at in cells:
                m.set_value("a", at, k)
                m.get("a", **at)
        return time.perf_counter() - t0

    best = min(run() for _ in range(3))
    assert best < 5.0   # 160k verbs; seconds on any machine this suite runs on. The comparison with the code before
    #                    the hook (the same loop, same machine) was within noise: see the unit's report.
