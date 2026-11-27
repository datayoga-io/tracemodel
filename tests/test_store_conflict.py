"""LogStore commits that meet a branch that moved: conflicts, stale bases, retries, a busy lock. Nothing is written when refused."""

import threading

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_commit import NAME, log_bytes, made, model_dir, setv, vals

import tracemodel as tm
from tracemodel.lockfile import StoreBusy, WriterLock
from tracemodel.log import LogError, StaleRef
from tracemodel.ops import Op
from tracemodel.repo import Conflicted
from tracemodel.store import commit as cm
from tracemodel.store import index as ix
from tracemodel.store.commit import CommitConflicted, CommitRetriesExceeded
from tracemodel.store.log_store import LogStore


def head(store):
    return store.branches(NAME)["main"]


def test_two_writers_change_one_cell_from_the_same_parent_and_the_second_gets_a_conflict(tmp_path):   # AE2
    store = made(tmp_path)
    parent = head(store)
    store.commit(NAME, [setv("a", "Q1", 5)], "first", author="ann", base=parent)
    after_first = log_bytes(tmp_path)
    with pytest.raises(CommitConflicted) as e:
        store.commit(NAME, [setv("a", "Q1", 7)], "second", author="bob", base=parent)
    assert isinstance(e.value, Conflicted) and isinstance(e.value, LogError)
    (conflict,) = e.value.conflicts
    assert conflict.target == "value:a[t=Q1]" and "a[t=Q1]" in str(e.value)
    assert (conflict.base["value"], conflict.ours["value"], conflict.theirs["value"]) == (1, 7, 5)
    assert e.value.base == parent and e.value.head == head(store) and parent[:8] in str(e.value)
    assert log_bytes(tmp_path) == after_first   # the log holds the one change
    assert vals(store)[("a", "Q1")] == 5 and len(store.commits(NAME)) == 2


def test_a_commit_that_changes_every_conflicting_cell_names_all_of_them(tmp_path):
    store = made(tmp_path)
    parent = head(store)
    store.commit(NAME, [setv("a", "Q1", 5), setv("b", "Q2", 6)], "first", author="ann", base=parent)
    with pytest.raises(CommitConflicted) as e:
        store.commit(NAME, [setv("a", "Q1", 7), setv("b", "Q2", 8), setv("a", "Q3", 9)], "second", author="bob", base=parent)
    assert [c.target for c in e.value.conflicts] == ["value:a[t=Q1]", "value:b[t=Q2]"]


def test_a_stale_base_with_no_conflict_is_a_stale_ref_and_writes_nothing(tmp_path):
    store = made(tmp_path)
    parent = head(store)
    store.commit(NAME, [setv("a", "Q1", 5)], "first", author="ann")
    before = log_bytes(tmp_path)
    with pytest.raises(StaleRef) as e:
        store.commit(NAME, [setv("b", "Q1", 7)], "other cell", author="bob", base=parent)
    assert e.value.name == "main" and e.value.expected == parent and e.value.actual == head(store)
    with pytest.raises(StaleRef):   # the same value on both sides is not a conflict, and still not the head
        store.commit(NAME, [setv("a", "Q1", 5)], "same value", author="bob", base=parent[:12])
    assert log_bytes(tmp_path) == before
    store.commit(NAME, [setv("b", "Q1", 7)], "now from the head", author="bob", base=head(store))   # a current base is fine
    assert vals(store)[("b", "Q1")] == 7


def test_two_writers_changing_the_same_definition_conflict_on_it(tmp_path):
    store = made(tmp_path)
    parent = head(store)
    f = next(i for i in store.definition(NAME)["items"] if i["name"] == "f")

    def update(text):
        return Op("item.update", "f", f, {**f, "formula": text if isinstance(f["formula"], str) else {**f["formula"], "python": text}})

    store.commit(NAME, [update('lambda x: x["a"] * 3')], "one", author="ann", base=parent)
    with pytest.raises(CommitConflicted) as e:
        store.commit(NAME, [update('lambda x: x["a"] * 4')], "two", author="bob", base=parent)
    assert [c.target for c in e.value.conflicts] == ["item:f"]
    assert vals(store, "f")[("f", "Q2")] == 6


def test_a_base_that_is_not_a_commit_of_the_branch_is_refused(tmp_path):
    store = made(tmp_path)
    with pytest.raises(LogError, match="no commit matches"):
        store.commit(NAME, [setv("a", "Q1", 5)], "x", author="a", base="deadbeef")
    with pytest.raises(LogError, match="no branch 'nope'"):
        store.commit(NAME, [setv("a", "Q1", 5)], "x", author="a", branch="nope")


# == the head as the call reads it ============================================
def _race(store, ops_by_name, tmp_path):
    """Run commits in threads that all calculate against the same head before any takes the lock."""
    barrier, seen, results = threading.Barrier(len(ops_by_name), timeout=30), threading.local(), {}

    def hook(step):
        if step == "calculated" and not getattr(seen, "met", False):
            seen.met = True
            barrier.wait()

    def write(who, ops):
        try:
            results[who] = store.commit(NAME, ops, who, author=who)
        except BaseException as e:   # noqa: BLE001
            results[who] = e

    cm._hook = hook
    try:
        threads = [threading.Thread(target=write, args=(who, ops)) for who, ops in ops_by_name.items()]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
    finally:
        cm._hook = None
    return results


def test_without_a_base_a_race_on_the_same_cell_is_a_conflict_not_a_retry(tmp_path):
    store = made(tmp_path)
    results = _race(store, {"one": [setv("a", "Q1", 5)], "two": [setv("a", "Q1", 6)]}, tmp_path)
    losers = [r for r in results.values() if isinstance(r, BaseException)]
    assert len(losers) == 1 and isinstance(losers[0], CommitConflicted), results
    assert len(store.commits(NAME)) == 2   # one commit, not two
    assert vals(store)[("a", "Q1")] in (5, 6)


def test_without_a_base_a_race_on_different_cells_retries_to_a_correct_result(tmp_path):
    store = made(tmp_path)
    results = _race(store, {"one": [setv("a", "Q1", 5)], "two": [setv("b", "Q1", 6)], "three": [setv("a", "Q2", 9)]}, tmp_path)
    assert not [r for r in results.values() if isinstance(r, BaseException)], results
    assert vals(store, "f")[("f", "Q1")] == 11 and vals(store, "f")[("f", "Q2")] == 209
    assert len(store.commits(NAME)) == 4


def test_retries_exceeded_is_a_clear_error_and_nothing_of_that_commit_is_written(tmp_path):
    store = made(tmp_path, retries=2)
    other = LogStore(tmp_path / "root")
    moves = []

    def hook(step):
        if step == "calculated" and not getattr(hook, "busy", False):
            hook.busy = True   # the other writer's own calculation does not move the branch again
            other.commit(NAME, [setv("b", "Q3", 1000 + len(moves))], f"move {len(moves)}", author="o")
            moves.append(1)
            hook.busy = False

    cm._hook = hook
    try:
        with pytest.raises(CommitRetriesExceeded, match="moved between this commit's calculation and its lock 3 times"):
            store.commit(NAME, [setv("a", "Q1", 5)], "unlucky", author="t")
    finally:
        cm._hook = None
    assert len(moves) == 3 and [m for _, m in store.commits(NAME)][-1] == "move 2"
    assert vals(store)[("a", "Q1")] == 1   # the unlucky commit wrote nothing
    assert tm.Repo.open(model_dir(tmp_path), author="x").head == head(store)


def test_a_busy_lock_is_store_busy_after_the_wait_and_nothing_is_written(tmp_path):
    store = made(tmp_path, timeout=0.3)
    before, manifest = log_bytes(tmp_path), (model_dir(tmp_path) / "index" / "manifest.json").read_bytes()
    with WriterLock(model_dir(tmp_path) / "lock", timeout=1):
        with pytest.raises(StoreBusy) as e:
            store.commit(NAME, [setv("a", "Q1", 5)], "blocked", author="t")
        assert e.value.waited >= 0.3
        assert vals(store)[("a", "Q1")] == 1   # reads do not wait for the lock
    assert log_bytes(tmp_path) == before
    assert (model_dir(tmp_path) / "index" / "manifest.json").read_bytes() == manifest
    assert store.health(NAME).state is ix.Health.Current
    store.commit(NAME, [setv("a", "Q1", 5)], "free again", author="t")
    assert vals(store)[("a", "Q1")] == 5
