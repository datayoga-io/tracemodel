"""LogStore writes: the oracle (a store log is a Repo's log), definition changes, crashes, repair, compaction, threads."""

import multiprocessing
import os
import shutil
import threading
import time
from collections import deque
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_index import from_the_model, index_values, random_history, recorded, same

import tracemodel as tm
from tracemodel.errors import DefinitionError, UnknownCoord
from tracemodel.lockfile import WriterLock
from tracemodel.log import Commit, LogFile, Ref
from tracemodel.ops import Op
from tracemodel.store import calc, compact
from tracemodel.store import commit as cm
from tracemodel.store import index as ix
from tracemodel.store.calc import ckey
from tracemodel.store.index import Health
from tracemodel.store.log_store import LogStore

NAME = "m"
TS = ["Q1", "Q2", "Q3"]


def define(m: tm.Model) -> None:
    m.add_dimension("t", TS)
    m.add_item("a", ("t",))
    m.add_item("b", ("t",))
    m.add_item("f", ("t",), formula='lambda x: x["a"] + x["b"]')
    m.add_item("g", ("t",), formula='lambda x: x["f"] * 2')
    m.add_item("h", ("t",), formula='lambda x: x["a"] * 10')
    for i, t in enumerate(TS):
        m.set_value("a", {"t": t}, i + 1)
        m.set_value("b", {"t": t}, (i + 1) * 100)


def setv(item: str, t: str, value, **extra) -> Op:
    return Op("value.set", {"item": item, "coords": {"t": t}}, None, {"value": value, "source": None, **extra})


def made(tmp_path: Path, **kw) -> LogStore:
    store = LogStore(tmp_path / "root", **kw)
    store.create(NAME)
    store.commit(NAME, recorded(define), "define", author="t")
    return store


def model_dir(tmp_path: Path) -> Path:
    return tmp_path / "root" / NAME


def vals(store: LogStore, *items: str, **kw) -> dict:
    return {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells(NAME, items or ["a", "b", "f", "g", "h"], **kw)}


def log_bytes(tmp_path: Path) -> bytes:
    return (model_dir(tmp_path) / "log.ndjson").read_bytes()


def all_rows(model_dir: Path) -> list:
    with ix.open_reader(model_dir) as rd:
        return sorted(map(repr, rd.con.execute("SELECT * FROM rows_all").fetchall()))


def fresh_rows(model_dir: Path, scratch: Path) -> list:
    """The rows a build from the same log makes, in a directory of their own."""
    copy = scratch / "fresh"
    shutil.rmtree(copy, ignore_errors=True)
    copy.mkdir()
    shutil.copy(model_dir / "log.ndjson", copy / "log.ndjson")
    ix.build_index(copy)
    return all_rows(copy)


# == the oracle: a log the store wrote is a Repo's log ========================
def mirror(tmp_path: Path, seed: int) -> tuple[LogStore, tm.Repo]:
    """Replay the commits of a random Repo history through the store, one `commit` each, branches made by a Repo."""
    repo = random_history(tmp_path / "oracle", seed)
    records = LogFile(tmp_path / "oracle" / "log.ndjson").read()
    times = deque(r.at for r in records if isinstance(r, Commit))
    store = LogStore(tmp_path / "root", clock=times.popleft)
    store.create(NAME)
    last = None
    for r in records:
        if isinstance(r, Commit):
            last = r
        elif isinstance(r, Ref):
            if r.note == "commit":
                store.commit(NAME, _ops_of(records, last), last.message, author=last.author, branch=r.name, info=last.info)
            else:   # a branch is made by a Repo on the same log: the index is behind until the next write repairs it
                tm.Repo.open(model_dir(tmp_path), author=r.author, clock=lambda at=r.at: at).new_branch(r.name, frm=r.target)
    return store, repo


def _ops_of(records: list, commit: Commit) -> list[Op]:
    ids = [r.id for r in records if hasattr(r, "op")]
    end = ids.index(commit.last) + 1
    by_id = {r.id: r.op for r in records if hasattr(r, "op")}
    return [by_id[i] for i in ids[end - commit.count:end]]


@pytest.mark.parametrize("seed", [0, 1, 2, 3, 4, 5, 6, 7, 11, 22, 25])
def test_the_store_writes_the_log_a_repo_writes_and_the_index_a_build_makes(tmp_path, seed):
    store, repo = mirror(tmp_path, seed)
    d = model_dir(tmp_path)
    assert log_bytes(tmp_path) == (tmp_path / "oracle" / "log.ndjson").read_bytes()   # record for record, id for id
    reopened = tm.Repo.open(d, author="x")   # opens in a Repo, and replays to the same model
    assert reopened.branches() == repo.branches()
    assert store.health(NAME).state is Health.Current
    assert all_rows(d) == fresh_rows(d, tmp_path)   # the index is what a fresh build makes
    with ix.open_reader(d) as rd:
        for commit in {*(c.id for c in repo.log()), *(c.id for c in repo.log("alt"))}:
            assert same(index_values(rd, commit), from_the_model(repo.at(commit))), (seed, commit[:8])
            assert same(index_values(rd, commit), from_the_model(reopened.at(commit)))
    for branch in repo.branches():   # and the reads agree at each head
        want = from_the_model(repo.at(branch))
        got = {(r["item"], ckey(r["coords"].values())): r for r in store.read_cells(
            NAME, list(repo.at(branch).items), as_of=branch)}
        assert {k for k in want if want[k][0] != "error"} <= set(got), (seed, branch)


# == what a commit does ========================================================
def test_a_commit_is_returned_as_a_repo_returns_it_and_moves_the_branch(tmp_path):
    store = made(tmp_path)
    info = store.commit(NAME, [setv("a", "Q1", 7)], "bump a", author="ann")
    assert (info.author, info.message, len(info.ops)) == ("ann", "bump a", 1)
    assert store.commits(NAME)[-1] == (info.id, "bump a")
    assert store.branches(NAME) == {"main": info.id}
    assert vals(store)[("f", "Q1")] == 107 and vals(store)[("g", "Q1")] == 214 and vals(store)[("h", "Q1")] == 70
    assert tm.Repo.open(model_dir(tmp_path), author="x").head == info.id


def test_append_turns_value_rows_into_a_commit(tmp_path):
    store = made(tmp_path)
    n = store.append(NAME, [{"line_item": "a", "coords": {"t": "Q2"}, "value": 50, "source": {"d": "x"}}], "from rows")
    assert n == 2 and vals(store)[("f", "Q2")] == 250
    assert store.commits(NAME)[-1][1] == "from rows"


def test_a_validation_error_in_one_op_writes_nothing(tmp_path):
    store = made(tmp_path)
    before, tail = log_bytes(tmp_path), ix.read_manifest(model_dir(tmp_path)).tails
    for bad in (setv("a", "Q9", 1), setv("nope", "Q1", 1), setv("a", "Q1", "text")):
        with pytest.raises((UnknownCoord, DefinitionError, tm.errors.TraceModelError)):
            store.commit(NAME, [setv("a", "Q1", 99), bad], "half good", author="t")
    with pytest.raises(DefinitionError):
        store.commit(NAME, [{"kind": "value.set"}], "malformed", author="t")
    assert log_bytes(tmp_path) == before and ix.read_manifest(model_dir(tmp_path)).tails == tail
    assert vals(store)[("a", "Q1")] == 1 and store.health(NAME).state is Health.Current


def test_a_circular_cell_formula_is_refused_and_writes_nothing(tmp_path):
    store = made(tmp_path)
    before = log_bytes(tmp_path)
    loop = Op("value.set", {"item": "a", "coords": {"t": "Q1"}}, None,
              {"formula": 'lambda x: x["g"]', "source": None})   # g reads f reads a: a reads g
    with pytest.raises(tm.errors.TraceModelError):
        store.commit(NAME, [loop], "loop", author="t")
    assert log_bytes(tmp_path) == before


def test_a_commit_needs_a_message_an_author_and_ops(tmp_path):
    store = made(tmp_path)
    with pytest.raises(DefinitionError):
        store.commit(NAME, [setv("a", "Q1", 1)], " ", author="t")
    with pytest.raises(DefinitionError):
        store.commit(NAME, [setv("a", "Q1", 1)], "m", author="")
    with pytest.raises(tm.log.LogError, match="nothing to commit"):
        store.commit(NAME, [], "m", author="t")


# == definition changes ========================================================
def calc_items_written_by_the_last_commit(tmp_path: Path) -> set:
    d = model_dir(tmp_path)
    with ix.open_reader(d) as rd:
        last = rd.con.execute('SELECT id FROM "commit" ORDER BY ordinal DESC LIMIT 1').fetchone()[0]
        return {i for (i,) in rd.con.execute("SELECT DISTINCT item FROM calc WHERE \"commit\" = ?", [last]).fetchall()}


def test_a_formula_text_change_recalculates_that_items_cells_and_their_dependents_only(tmp_path):
    store = made(tmp_path)
    old = store.definition(NAME)["items"]
    f = next(i for i in old if i["name"] == "f")
    new = {**f, "formula": ({**f["formula"], "python": 'lambda x: x["a"] + x["b"] + 1'} if isinstance(f["formula"], dict)
                            else 'lambda x: x["a"] + x["b"] + 1')}
    store.commit(NAME, [Op("item.update", "f", f, new)], "f plus one", author="t")
    assert vals(store, "f", "g", "h") == {("f", "Q1"): 102, ("f", "Q2"): 203, ("f", "Q3"): 304,
                                          ("g", "Q1"): 204, ("g", "Q2"): 406, ("g", "Q3"): 608,
                                          ("h", "Q1"): 10, ("h", "Q2"): 20, ("h", "Q3"): 30}
    assert calc_items_written_by_the_last_commit(tmp_path) == {"f", "g"}   # h reads neither: no row
    assert all_rows(model_dir(tmp_path)) == fresh_rows(model_dir(tmp_path), tmp_path)


def test_adding_a_coordinate_adds_the_cells_it_makes_and_removing_it_takes_them_away(tmp_path):
    store = made(tmp_path)
    m = tm.Model()
    tm.ops.replay(m, [op for op in recorded(define)])
    with m.recording() as ops:
        m.add_coords("t", ["Q4"])
        m.set_value("a", {"t": "Q4"}, 4)
    store.commit(NAME, list(ops), "Q4", author="t")
    now = vals(store)
    assert ("f", "Q4") not in now   # b has no Q4 value: f is missing there
    assert now[("a", "Q4")] == 4 and now[("h", "Q4")] == 40
    with m.recording() as ops:
        m.set_value("b", {"t": "Q4"}, 1000)
    store.commit(NAME, list(ops), "b Q4", author="t")
    assert vals(store)[("f", "Q4")] == 1004 and vals(store)[("g", "Q4")] == 2008
    with m.recording() as ops:
        m.remove_coords("t", ["Q4"])
    store.commit(NAME, list(ops), "drop Q4", author="t")
    assert not [k for k in vals(store) if k[1] == "Q4"]
    assert all_rows(model_dir(tmp_path)) == fresh_rows(model_dir(tmp_path), tmp_path)


def test_a_new_item_a_new_check_and_a_removed_item_are_calculated_and_forgotten(tmp_path):
    store = made(tmp_path)
    m = tm.Model()
    tm.ops.replay(m, recorded(define))
    with m.recording() as ops:
        m.add_item("k", ("t",), formula='lambda x: x["a"] - 1')
        m.add_check("a_small", 'lambda x: x["a"] < 2', coords={"t": "Q2"})
    store.commit(NAME, list(ops), "k and a check", author="t")
    assert vals(store, "k") == {("k", "Q1"): 0, ("k", "Q2"): 1, ("k", "Q3"): 2}
    assert [(f["check_id"], f["at"]) for f in store.check_failures(NAME)] == [("a_small", {"t": "Q2"})]
    with m.recording() as ops:
        m.remove_item("k")
        m.remove_check("a_small")
    store.commit(NAME, list(ops), "drop them", author="t")
    assert vals(store, "a") and store.check_failures(NAME) == []
    assert all_rows(model_dir(tmp_path)) == fresh_rows(model_dir(tmp_path), tmp_path)


# == concurrency: no Python lock around the calculation ========================
def test_two_threads_calculate_at_the_same_time_and_the_second_retries_to_a_correct_formula(tmp_path, monkeypatch):
    store = made(tmp_path)
    barrier, seen = threading.Barrier(2, timeout=20), threading.local()
    real = calc.recalculate

    def meeting(*a, **kw):
        if not getattr(seen, "met", False):   # each thread's first calculation waits for the other's
            seen.met = True
            barrier.wait()
        return real(*a, **kw)

    monkeypatch.setattr(calc, "recalculate", meeting)
    errors: list = []

    def write(op):
        try:
            store.commit(NAME, [op], "x", author=threading.current_thread().name)   # no base: the head as read
        except BaseException as e:   # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=write, args=(setv("a", "Q1", 5),), name="one"),
               threading.Thread(target=write, args=(setv("b", "Q1", 7),), name="two")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    monkeypatch.undo()
    assert not errors, errors
    assert vals(store)[("f", "Q1")] == 12 and vals(store)[("g", "Q1")] == 24   # a + b, whichever came second
    assert len(store.commits(NAME)) == 3
    assert all_rows(model_dir(tmp_path)) == fresh_rows(model_dir(tmp_path), tmp_path)


def test_another_branch_commits_between_calculation_and_lock_and_the_ids_are_recomputed(tmp_path):
    store = made(tmp_path)
    tm.Repo.open(model_dir(tmp_path), author="t").new_branch("alt")   # the index is now behind the log
    other = LogStore(tmp_path / "root")
    other.commit(NAME, [setv("a", "Q2", 20)], "alt first", author="o", branch="alt")   # repairs, then writes
    nested = []

    def during(step):
        if step == "calculated" and not nested:
            nested.append(1)
            other.commit(NAME, [setv("b", "Q3", 300), setv("a", "Q1", 11)], "alt second", author="o", branch="alt")

    cm._hook = during
    try:
        info = store.commit(NAME, [setv("a", "Q3", 33)], "main during", author="t")
    finally:
        cm._hook = None
    assert nested and store.health(NAME).state is Health.Current
    repo = tm.Repo.open(model_dir(tmp_path), author="x")   # the chain verifies: Log.add checks every id
    assert repo.head == info.id and repo.head_of("alt") != info.id
    assert vals(store)[("f", "Q3")] == 333 and vals(store, as_of="alt")[("f", "Q3")] == 3 + 300
    assert all_rows(model_dir(tmp_path)) == fresh_rows(model_dir(tmp_path), tmp_path)
    for branch in ("main", "alt"):
        with ix.open_reader(model_dir(tmp_path)) as rd:
            assert same(index_values(rd, repo.head_of(branch)), from_the_model(repo.at(branch)))


def test_threads_reading_while_a_thread_writes_see_only_whole_commits(tmp_path):
    store = made(tmp_path)
    done, torn, errors = threading.Event(), [], []

    def reader():
        try:
            while not done.is_set():
                rows = store.read_cells(NAME, ["a", "b"], where={"t": ["Q1"]})
                v = {r["item"]: r["v"] for r in rows}
                if v["a"] * 100 != v["b"]:
                    torn.append(v)
        except BaseException as e:   # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=reader) for _ in range(3)]
    for t in threads:
        t.start()
    try:
        for k in range(2, 16):   # each commit moves a and b together: a half would show as a*100 != b
            store.commit(NAME, [setv("a", "Q1", k), setv("b", "Q1", k * 100)], f"k{k}", author="w")
    finally:
        done.set()
        for t in threads:
            t.join(30)
    assert not errors and not torn, (errors, torn[:3])
    assert vals(store)[("a", "Q1")] == 15


# == crashes, behind, repair ===================================================
def _die_after_the_log(root, ops):
    cm._hook = lambda step: os._exit(7) if step == "log_appended" else None
    LogStore(root).commit(NAME, ops, "doomed", author="d")


def _die_mid_block(root, ops):
    def hook(step):
        if step == "log_appended":   # half a block, no marker: a crash while writing the tail
            m = ix.read_manifest(Path(root) / NAME)
            with open(ix.index_dir(Path(root) / NAME) / m.tails[-1], "ab") as f:
                f.write(b'{"b":99,"t":"cell","item":"a","key":"[\\"Q1\\"]","value":1,"commit":"x","cleared":false}\n{"b":99,"t":')
            os._exit(7)
    cm._hook = hook
    LogStore(root).commit(NAME, ops, "doomed", author="d")


@pytest.mark.parametrize("dies", [_die_after_the_log, _die_mid_block])
def test_a_crash_after_the_log_append_leaves_readers_the_previous_values_and_the_next_writer_repairs(tmp_path, dies):
    store = made(tmp_path)
    before = vals(store)
    ctx = multiprocessing.get_context("fork")
    p = ctx.Process(target=dies, args=(tmp_path / "root", [setv("a", "Q1", 50)]))
    p.start()
    p.join(60)
    assert p.exitcode == 7
    assert store.health(NAME).state is Health.Behind
    assert vals(store) == before   # the previous commit's values, and no error
    assert store.aggregate(NAME, "a", ["t"])["behind"] is True
    with pytest.raises(ix.IndexBehind):
        store.read_cells(NAME, ["a"], on_behind="raise")
    store.commit(NAME, [setv("b", "Q2", 222)], "next writer", author="t")   # repairs first
    assert store.health(NAME).state is Health.Current
    now = vals(store)
    assert now[("a", "Q1")] == 50 and now[("f", "Q1")] == 150 and now[("f", "Q2")] == 224
    assert store.aggregate(NAME, "a", ["t"])["behind"] is False
    assert [m for _, m in store.commits(NAME)] == ["define", "doomed", "next writer"]
    assert all_rows(model_dir(tmp_path)) == fresh_rows(model_dir(tmp_path), tmp_path)


def test_a_log_cut_short_inside_a_commit_is_recovered_by_the_next_writer(tmp_path):
    store = made(tmp_path)
    log = model_dir(tmp_path) / "log.ndjson"
    size = log.stat().st_size
    from tracemodel.log import _data, _line, make_change  # a writer killed after some changes, before the commit line
    with open(log, "ab") as f:
        f.write(_line(_data(make_change("0" * 32, setv("a", "Q1", 9)))))   # a change of a commit that never was
        f.write(b"0123abcd {\"kind\":\"chan")                                # and a line cut short
    assert vals(store)[("a", "Q1")] == 1   # readers ignore both
    store.commit(NAME, [setv("a", "Q2", 20)], "after the crash", author="t")
    assert log.stat().st_size > size and store.health(NAME).state is Health.Current
    assert tm.Repo.open(model_dir(tmp_path), author="x").head == store.commits(NAME)[-1][0]
    assert vals(store)[("f", "Q2")] == 220


def test_a_foreign_append_leaves_the_index_behind_until_the_next_write(tmp_path):
    store = made(tmp_path)
    repo = tm.Repo.open(model_dir(tmp_path), author="foreign")
    repo.model.set_value("a", {"t": "Q3"}, 30)
    repo.commit("by a repo")
    assert store.health(NAME).state is Health.Behind and vals(store)[("a", "Q3")] == 3
    store.commit(NAME, [setv("b", "Q1", 1)], "by the store", author="t")
    assert vals(store)[("a", "Q3")] == 30 and vals(store)[("f", "Q3")] == 330
    assert all_rows(model_dir(tmp_path)) == fresh_rows(model_dir(tmp_path), tmp_path)


def test_repairing_calculates_outside_the_lock_and_does_not_make_a_second_writer_busy(tmp_path, monkeypatch):
    store = made(tmp_path, timeout=3)
    repo = tm.Repo.open(model_dir(tmp_path), author="foreign")
    repo.model.set_value("a", {"t": "Q3"}, 30)
    repo.commit("by a repo")
    real, first, second = calc.recalculate, [], []

    def watching(*a, **kw):
        if not first:
            first.append(1)
            WriterLock(model_dir(tmp_path) / "lock", timeout=0).acquire().release()   # not held: StoreBusy otherwise

            def other():
                try:
                    LogStore(tmp_path / "root", timeout=3).commit(NAME, [setv("b", "Q1", 2)], "second", author="o")
                except BaseException as e:   # noqa: BLE001
                    second.append(e)

            t = threading.Thread(target=other)
            t.start()
            t.join(30)
        return real(*a, **kw)

    monkeypatch.setattr(calc, "recalculate", watching)
    store.commit(NAME, [setv("a", "Q2", 20)], "first", author="t")
    assert first and not second, second
    assert store.health(NAME).state is Health.Current
    assert [m for _, m in store.commits(NAME)] == ["define", "by a repo", "second", "first"] or \
        [m for _, m in store.commits(NAME)] == ["define", "by a repo", "first", "second"]
    assert all_rows(model_dir(tmp_path)) == fresh_rows(model_dir(tmp_path), tmp_path)


# == readers while a writer holds the lock =====================================
def _hold_at_the_log(root, ready, release):
    def hook(step):
        if step == "log_appended":   # the log has the commit, the tail does not: the window readers must live through
            ready.set()
            release.wait(60)
    cm._hook = hook
    LogStore(root).commit(NAME, [setv("a", "Q1", 77)], "slow", author="w")


def _read_in_a_process(root, out):
    started = time.monotonic()
    store = LogStore(root)
    out.put((vals(store), store.aggregate(NAME, "a", ["t"])["behind"], time.monotonic() - started))


def test_a_reader_in_another_process_while_a_writer_is_appending_gets_the_previous_values_without_delay(tmp_path):
    store = made(tmp_path)
    before = vals(store)
    ctx = multiprocessing.get_context("fork")
    ready, release, out = ctx.Event(), ctx.Event(), ctx.Queue()
    writer = ctx.Process(target=_hold_at_the_log, args=(tmp_path / "root", ready, release))
    writer.start()
    try:
        assert ready.wait(60)
        reader = ctx.Process(target=_read_in_a_process, args=(tmp_path / "root", out))
        reader.start()
        got, behind, took = out.get(timeout=60)
        reader.join(30)
        assert got == before and behind is True and took < 5
    finally:
        release.set()
        writer.join(60)
    assert writer.exitcode == 0
    assert vals(store)[("a", "Q1")] == 77 and store.health(NAME).state is Health.Current


# == compaction ================================================================
def test_the_commit_that_crosses_the_threshold_returns_after_compacting_and_reads_do_not_change(tmp_path):
    store = made(tmp_path)
    compact.set_config(model_dir(tmp_path), compact_after_commits=4)
    repo = tm.Repo.open(tmp_path / "ref", author="r")
    tm.ops.replay(repo.model, recorded(define))
    repo.commit("define")
    for i in range(5):
        op = setv("a", TS[i % 3], 10 + i)
        before = vals(store)
        store.commit(NAME, [op], f"c{i}", author="t")
        tm.ops.apply(repo.model, op)
        repo.commit(f"c{i}")
        m = ix.read_manifest(model_dir(tmp_path))
        if m.segments:
            break
    assert m.segments and len(m.tails) == 1
    assert (ix.index_dir(model_dir(tmp_path)) / m.tails[0]).stat().st_size == 0   # the tail is empty after compacting
    now = vals(store)
    assert now != before and store.health(NAME).state is Health.Current
    want = from_the_model(repo.at(repo.head))
    got = {(r["item"], ckey(r["coords"].values())): r["v"] for r in store.read_cells(NAME, list(repo.at(repo.head).items))}
    assert {k: v for k, (s, v) in want.items() if s == "value"} == {k: v for k, v in got.items() if k in want and want[k][0] == "value"}
    store.commit(NAME, [setv("b", "Q1", 1)], "after compaction", author="t")   # a writer starts a new tail block cleanly
    assert vals(store)[("f", "Q1")] == now[("a", "Q1")] + 1
    assert all_rows(model_dir(tmp_path)) == fresh_rows(model_dir(tmp_path), tmp_path)
