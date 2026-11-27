"""Two writers on one log: the writer lock, safe appends, and reading only what was added since."""

import multiprocessing
import subprocess
import sys
import threading
import time

import pytest

import tracemodel as tm
from tracemodel.lockfile import StoreBusy, WriterLock
from tracemodel.log import ROOT, LogError, LogFile, make_change, make_commit, make_ref
from tracemodel.ops import Op

SRC = {"document": "Source doc"}


def first_repo(path):
    repo = tm.Repo.open(path, "oren")
    m = repo.model
    m.add_dimension("term", ["T1", "T2"])
    m.add_item("qty", ("term",), dtype=int)
    m.set_value("qty", {"term": "T1"}, 1, SRC)
    repo.commit("first")


def commit_many(path, author, n, base):
    """Make `n` commits on the repo in `path`, opening it again when another writer got in first."""
    done = 0
    while done < n:
        repo = tm.Repo.open(path, author)
        repo.model.set_value("qty", {"term": "T1"}, base + done, SRC)
        try:
            repo.commit(f"{author} {done}")
        except LogError as e:
            if "written by someone else" not in str(e) and "points at" not in str(e):
                raise
            continue
        done += 1


def change(previous, n):
    return make_change(previous, Op("value.set", {"item": "x", "coords": {"i": f"c{n}"}}, None, {"value": n}))


# == the lock ==
def test_two_processes_each_append_200_commits_and_nothing_interleaves(tmp_path):
    first_repo(tmp_path)
    ctx = multiprocessing.get_context("fork")
    procs = [ctx.Process(target=commit_many, args=(tmp_path, name, 200, base)) for name, base in (("a", 1000), ("b", 5000))]
    for p in procs:
        p.start()
    for p in procs:
        p.join(120)
        assert p.exitcode == 0
    repo = tm.Repo.open(tmp_path, "x")   # every record's chain checks on the way in
    assert len(repo.log()) == 401
    authors = [c.message.split()[0] for c in repo.log() if c.message != "first"]
    assert authors.count("a") == 200 and authors.count("b") == 200


def test_threads_in_one_process_exclude_each_other(tmp_path):
    first_repo(tmp_path)
    errors = []

    def work(name, base):
        try:
            commit_many(tmp_path, name, 25, base)
        except BaseException as e:   # noqa: BLE001  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=work, args=(f"t{i}", 1000 * (i + 1))) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert not errors
    assert len(tm.Repo.open(tmp_path, "x").log()) == 101


def test_a_process_killed_while_holding_the_lock_releases_it(tmp_path):
    lock_path = tmp_path / "lock"
    hold = ("import sys, time; from tracemodel.lockfile import WriterLock; "
            "l = WriterLock(sys.argv[1]).acquire(); print('held', flush=True); time.sleep(60)")
    holder = subprocess.Popen([sys.executable, "-c", hold, str(lock_path)], stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "held"
    with pytest.raises(StoreBusy):
        WriterLock(lock_path, timeout=0.1).acquire()
    holder.kill()
    holder.wait()
    with WriterLock(lock_path, timeout=2) as lock:
        assert lock.held


def test_a_waiter_gives_up_after_the_timeout_and_the_log_is_unchanged(tmp_path):
    first_repo(tmp_path)
    path = tmp_path / "log.ndjson"
    before = path.read_bytes()
    file = LogFile(path, timeout=0.2)
    file.read()
    with file.lock():
        other = LogFile(path, timeout=0.2)
        other.read()
        started = time.monotonic()
        with pytest.raises(StoreBusy) as busy:
            other.append([change(ROOT, 1)])
        assert 0.15 <= busy.value.waited < 2 and time.monotonic() - started < 2
    assert path.read_bytes() == before


def test_an_append_under_the_lock_the_caller_holds_does_not_wait_on_itself(tmp_path):
    first_repo(tmp_path)
    path = tmp_path / "log.ndjson"
    file = LogFile(path, timeout=0.2)
    log = tm.log.Log(file.read())
    record = change(log.last("change"), 1)
    with file.lock() as held:
        with pytest.raises(StoreBusy):
            file.append([record])           # without `held` it would wait on its own caller
        file.append([record], held=held)
    assert path.stat().st_size == file._size


def test_an_append_is_refused_for_a_lock_that_is_not_held(tmp_path):
    first_repo(tmp_path)
    file = LogFile(tmp_path / "log.ndjson")
    file.read()
    idle = file.lock()
    with pytest.raises(LogError, match="isn't held"):
        file.append([], held=idle)
    with pytest.raises(LogError, match="isn't held"):
        file.append([], held=WriterLock(tmp_path / "elsewhere"))


# == reading only what was added ==
def test_read_from_returns_exactly_the_records_added_since(tmp_path):
    first_repo(tmp_path)
    path = tmp_path / "log.ndjson"
    mine = LogFile(path)
    seen = mine.read()
    offset = path.stat().st_size
    repo = tm.Repo.open(tmp_path, "dana")
    repo.model.set_value("qty", {"term": "T2"}, 7, SRC)
    commit = repo.commit("another writer")
    records, end = mine.read_from(offset)
    assert end == path.stat().st_size
    assert [r.kind for r in records] == ["change", "commit", "ref"] and records[1].id == commit.id
    assert len(seen) > 0 and mine.read_from(end) == ([], end)


def test_read_from_leaves_a_half_written_last_line_for_later(tmp_path):
    first_repo(tmp_path)
    path = tmp_path / "log.ndjson"
    file = LogFile(path)
    file.read()
    offset = path.stat().st_size
    repo = tm.Repo.open(tmp_path, "dana")
    repo.model.set_value("qty", {"term": "T2"}, 7, SRC)
    repo.commit("whole")
    whole = path.read_bytes()
    path.write_bytes(whole + b'1234abcd {"kind":"change","id":')   # a writer partway through its next line
    records, end = file.read_from(offset)
    assert [r.kind for r in records] == ["change", "commit", "ref"] and end == len(whole)


def test_read_from_leaves_changes_with_no_commit_yet_for_later(tmp_path):
    first_repo(tmp_path)
    path = tmp_path / "log.ndjson"
    file = LogFile(path)
    log = tm.log.Log(file.read())
    offset = path.stat().st_size
    file.append([change(log.last("change"), 1), change(log.last("change"), 2)])   # a commit's changes, its commit not written yet
    assert file.read_from(offset) == ([], offset)
    assert path.stat().st_size > offset


# == recovery waits for the lock and looks again ==
def test_cutting_a_torn_tail_waits_for_the_lock(tmp_path):
    first_repo(tmp_path)
    path = tmp_path / "log.ndjson"
    writer = LogFile(path)
    log = tm.log.Log(writer.read())
    whole = path.read_bytes()
    writer.append([change(log.last("change"), 1)])           # changes with no commit: a writer partway through, or a crash
    file = LogFile(path, timeout=0.2)
    with LogFile(path).lock():                               # the writer is still working
        with pytest.raises(StoreBusy):
            file.read(strict=False)
        assert path.read_bytes() != whole                    # nothing was cut while it held the lock
    file.read(strict=False)
    assert path.read_bytes() == whole


def test_a_reader_opening_while_a_commit_is_being_written_does_not_cut_it(tmp_path):
    first_repo(tmp_path)
    path = tmp_path / "log.ndjson"
    writer = LogFile(path)
    log = tm.log.Log(writer.read())
    head, previous, changes = log.head("main"), log.last("change"), []
    for i in range(30_000):
        changes.append(change(previous, i))
        previous = changes[-1].id
    commit = make_commit(head, "dana", "2026-11-27T10:00:00+00:00", "big", len(changes), changes[-1].id)
    ref = make_ref(log.last("ref"), "main", head, commit.id, "dana", "2026-11-27T10:00:00+00:00", "commit")
    sizes, errors, done = [], [], threading.Event()

    def reader():
        while not done.is_set():
            try:
                LogFile(path).read(strict=False, truncate=False)
                sizes.append(path.stat().st_size)
            except BaseException as e:   # noqa: BLE001  # pragma: no cover - reported below
                errors.append(e)

    t = threading.Thread(target=reader)
    t.start()
    writer.append([*changes, commit, ref])
    done.set()
    t.join()
    assert not errors and sizes == sorted(sizes)           # the file only ever grew: nothing was cut
    repo = tm.Repo.open(tmp_path, "x")
    assert len(repo.log()) == 2 and repo._log.changes_in(commit.id)[-1].id == changes[-1].id


def test_a_repo_and_a_store_writer_take_the_same_lock(tmp_path):
    """`Repo.open` and the store lock one file in the directory, so a repo writer and a store writer exclude each other."""
    first_repo(tmp_path)
    repo = tm.Repo.open(tmp_path, "dana")
    repo.model.set_value("qty", {"term": "T2"}, 7, SRC)
    finished = threading.Event()

    def write():
        repo.commit("waits for the store's lock")
        finished.set()

    with WriterLock(tmp_path / "lock"):            # what a store writer holds while it appends
        t = threading.Thread(target=write)
        t.start()
        assert not finished.wait(0.3)               # the repo writer is waiting, not interleaving
    t.join(10)
    assert finished.is_set() and len(tm.Repo.open(tmp_path, "x").log()) == 2
