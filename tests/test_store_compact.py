"""Compaction: a tail becomes a sorted segment, segments merge, readers never notice, a crash loses nothing."""

import multiprocessing
import os
import threading
import time
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_index import from_the_model, index_values, random_history, same

from tracemodel.lockfile import WriterLock
from tracemodel.store import compact as cp
from tracemodel.store import index as ix
from tracemodel.store.index import Health, Manifest

TS = ["Q1", "Q2", "Q3"]


# == a synthetic index: commits appended to the tail by hand ===================
def start(model_dir: Path, **config: int) -> Path:
    """An index with one empty tail and the given thresholds (no log: these tests are about files, not health)."""
    idx = ix.prepare(model_dir)
    ix.TailWriter(idx / "tail-000001.ndjson").close()
    ix.write_manifest(model_dir, Manifest(tails=["tail-000001.ndjson"], config={**ix.DEFAULT_CONFIG, **config}))
    return model_dir


def add_commit(model_dir: Path, k: int) -> None:
    """Append commit number `k` (from 1) as one block: its row and a cell row per quarter."""
    m = ix.read_manifest(model_dir)
    idx = ix.index_dir(model_dir)
    scan = ix.scan_tails([idx / n for n in m.tails])
    rows = [{"t": "commit", "id": f"c{k}", "ordinal": k, "parent": f"c{k - 1}" if k > 1 else "", "depth": k,
             "author": "a", "message": f"commit {k}", "count": 3}]
    rows += [{"t": "cell", "item": "x", "key": f'["{q}"]', "value": k * 10 + i, "commit": f"c{k}", "cleared": False}
             for i, q in enumerate(TS)]
    rows += [{"t": "calc", "item": "y", "key": f'["{q}"]', "state": "value", "value": k, "commit": f"c{k}"} for q in TS]
    with ix.TailWriter(idx / m.tails[-1], max(scan.valid_seq, m.last_seq)) as w:
        w.append_block(rows, k * 100, f"c{k}", f"r{k}")


def rows_of(model_dir: Path) -> list[tuple]:
    """Every row of every table, in a fixed order."""
    with ix.open_reader(model_dir) as rd:
        got = rd.con.execute("SELECT * FROM rows_all").fetchall()
    return sorted(got, key=repr)


def cell_values(model_dir: Path) -> dict:
    with ix.open_reader(model_dir) as rd:
        return {(i, k, c): v for i, k, c, v in
                rd.con.execute('SELECT item, key, "commit", value FROM "cell"').fetchall()}


def segments(model_dir: Path) -> list[str]:
    return ix.read_manifest(model_dir).segments


def files(model_dir: Path) -> set[str]:
    idx = ix.index_dir(model_dir)
    return {p.name for p in idx.iterdir() if p.is_file()} | {p.name for p in (idx / "segments").iterdir()}


@pytest.fixture(autouse=True)
def no_grace(monkeypatch):
    monkeypatch.setattr(cp, "GRACE", 0.0)
    monkeypatch.setattr(cp, "_hook", None)


# == the thresholds ==========================================================
def test_below_the_threshold_nothing_compacts(tmp_path):
    start(tmp_path, compact_after_commits=5)
    for k in range(1, 5):
        add_commit(tmp_path, k)
    before = rows_of(tmp_path)
    assert not cp.maybe_compact(tmp_path).ran
    assert segments(tmp_path) == [] and ix.read_manifest(tmp_path).tails == ["tail-000001.ndjson"]
    assert rows_of(tmp_path) == before


def test_crossing_the_threshold_makes_one_segment_and_a_fresh_tail(tmp_path):
    start(tmp_path, compact_after_commits=5)
    for k in range(1, 6):
        add_commit(tmp_path, k)
    before = rows_of(tmp_path)
    result = cp.maybe_compact(tmp_path)
    m = ix.read_manifest(tmp_path)
    assert result.ran and result.segment == "seg-000001.parquet" and not result.merged
    assert m.segments == ["seg-000001.parquet"] and m.tails == ["tail-000002.ndjson"]
    assert (ix.index_dir(tmp_path) / "tail-000002.ndjson").stat().st_size == 0
    assert not (ix.index_dir(tmp_path) / "tail-000001.ndjson").exists()
    assert (m.last_seq, m.offset, m.last_commit, m.last_id) == (5, 500, "c5", "r5")
    assert rows_of(tmp_path) == before
    add_commit(tmp_path, 6)   # appends carry on in the new tail, numbered after the sealed blocks
    assert len(rows_of(tmp_path)) == len(before) + 7
    assert not cp.maybe_compact(tmp_path).ran


def test_the_byte_threshold_compacts_too(tmp_path):
    start(tmp_path, compact_after_bytes=1500)
    add_commit(tmp_path, 1)
    assert not cp.maybe_compact(tmp_path).ran
    add_commit(tmp_path, 2)
    assert cp.maybe_compact(tmp_path).ran


def test_segments_are_sorted_by_table_then_item_and_key(tmp_path):
    start(tmp_path)
    for k in (1, 2, 3):
        add_commit(tmp_path, k)
    cp.compact(tmp_path)
    seg = ix.index_dir(tmp_path) / "segments" / segments(tmp_path)[0]
    con = duckdb.connect()
    got = con.execute("SELECT t, item, key FROM read_parquet(?)", [str(seg)]).fetchall()
    con.close()
    assert got == sorted(got, key=lambda r: tuple("" if v is None else v for v in r))
    assert [r[0] for r in got] == sorted(r[0] for r in got)


def test_files_are_owner_only_and_no_database_file_is_made(tmp_path):
    start(tmp_path)
    for k in (1, 2):
        add_commit(tmp_path, k)
    cp.compact(tmp_path)
    idx = ix.index_dir(tmp_path)
    for p in (*idx.iterdir(), *(idx / "segments").iterdir()):
        if p.is_file():
            assert p.stat().st_mode & 0o777 == 0o600, p
    assert not list(tmp_path.rglob("*.duckdb")) and not list(tmp_path.rglob("*.db"))


# == a real index ============================================================
def test_compacting_a_built_index_leaves_every_read_unchanged_and_the_index_current(tmp_path):
    repo = random_history(tmp_path, 3)
    ix.build_index(tmp_path, config={"compact_after_commits": 3})
    with ix.open_reader(tmp_path) as rd:
        before = index_values(rd, repo.head)
    rows = rows_of(tmp_path)
    assert cp.maybe_compact(tmp_path).ran
    assert segments(tmp_path) and ix.check_health(tmp_path).state is Health.Current
    with ix.open_reader(tmp_path) as rd:
        assert rd.report.state is Health.Current
        assert index_values(rd, repo.head) == before
        assert same(index_values(rd, repo.head), from_the_model(repo.at(repo.head)))
    assert rows_of(tmp_path) == rows


def test_compacting_a_tail_directly_leaves_reads_unchanged(tmp_path):
    repo = random_history(tmp_path, 5)
    ix.build_index(tmp_path)   # default thresholds: not over
    rows = rows_of(tmp_path)
    assert not cp.maybe_compact(tmp_path).ran
    assert cp.compact(tmp_path).ran
    assert rows_of(tmp_path) == rows
    with ix.open_reader(tmp_path) as rd:
        assert same(index_values(rd, repo.head), from_the_model(repo.at(repo.head)))
    assert ix.check_health(tmp_path).state is Health.Current


def test_compacting_an_empty_tail_makes_no_segment(tmp_path):
    start(tmp_path)
    assert cp.compact(tmp_path).segment == ""
    assert segments(tmp_path) == []


# == thresholds are shared ===================================================
def test_config_defaults_and_validation(tmp_path):
    start(tmp_path)
    assert cp.read_config(tmp_path) == cp.StoreConfig() == cp.StoreConfig(500, 32 * 1024 * 1024, 8)
    for bad in (0, -1, True, 2.5):
        with pytest.raises(ValueError):
            cp.StoreConfig(compact_after_commits=bad)
    with pytest.raises(ValueError):
        cp.set_config(tmp_path, merge_after_segments=0)


def _read_config_in_child(model_dir, out):
    out.put(cp.read_config(model_dir).to_data())


def test_thresholds_set_by_one_process_are_used_by_another(tmp_path):
    start(tmp_path)
    ctx = multiprocessing.get_context("fork")
    out = ctx.Queue()

    def setter():
        cp.set_config(tmp_path, compact_after_commits=2, merge_after_segments=3)
    p = ctx.Process(target=setter)
    p.start()
    p.join(30)
    assert p.exitcode == 0
    assert cp.read_config(tmp_path) == cp.StoreConfig(2, 32 * 1024 * 1024, 3, 256)
    q = ctx.Process(target=_read_config_in_child, args=(tmp_path, out))
    q.start()
    got = out.get(timeout=30)
    q.join(30)
    assert got == {"compact_after_commits": 2, "compact_after_bytes": 32 * 1024 * 1024, "merge_after_segments": 3, "compact_memory_mb": 256}
    add_commit(tmp_path, 1)
    add_commit(tmp_path, 2)
    assert cp.maybe_compact(tmp_path).ran   # this process follows the other's threshold


def test_a_rebuild_keeps_the_thresholds(tmp_path):
    random_history(tmp_path, 2)
    ix.build_index(tmp_path)
    cp.set_config(tmp_path, compact_after_commits=7)
    ix.build_index(tmp_path)
    assert cp.read_config(tmp_path).compact_after_commits == 7


# == one compactor at a time =================================================
def test_a_held_compaction_lock_makes_others_skip(tmp_path):
    start(tmp_path, compact_after_commits=1)
    add_commit(tmp_path, 1)
    with WriterLock(ix.index_dir(tmp_path) / cp.COMPACT_LOCK, timeout=0):
        started = time.monotonic()
        assert not cp.maybe_compact(tmp_path).ran and not cp.compact(tmp_path).ran
        assert time.monotonic() - started < 1
    assert segments(tmp_path) == []
    assert cp.maybe_compact(tmp_path).ran


def _cross(model_dir, barrier, out):
    barrier.wait(30)
    out.put(cp.maybe_compact(model_dir).ran)


def test_two_processes_cross_the_threshold_together_and_one_compacts(tmp_path):
    start(tmp_path, compact_after_commits=4)
    for k in range(1, 5):
        add_commit(tmp_path, k)
    before = rows_of(tmp_path)
    ctx = multiprocessing.get_context("fork")
    barrier, out = ctx.Barrier(2), ctx.Queue()
    procs = [ctx.Process(target=_cross, args=(tmp_path, barrier, out)) for _ in range(2)]
    for p in procs:
        p.start()
    ran = sorted(out.get(timeout=60) for _ in procs)
    for p in procs:
        p.join(30)
        assert p.exitcode == 0
    assert ran == [False, True]
    assert len(segments(tmp_path)) == 1 and len(ix.read_manifest(tmp_path).tails) == 1
    assert rows_of(tmp_path) == before


def test_a_caller_holding_the_writer_lock_does_not_deadlock(tmp_path):
    start(tmp_path, compact_after_commits=2)
    add_commit(tmp_path, 1)
    add_commit(tmp_path, 2)
    before = rows_of(tmp_path)
    with WriterLock(tmp_path / "lock", timeout=0.5) as lock:
        assert cp.maybe_compact(tmp_path, lock).ran
        assert lock.held
    assert len(segments(tmp_path)) == 1 and rows_of(tmp_path) == before
    with pytest.raises(ix.IndexProblem):
        cp.compact(tmp_path, held=WriterLock(tmp_path / "lock"))   # not held: refused, not taken


def test_compaction_waits_only_briefly_on_the_writer_lock(tmp_path):
    """The segment is written without the writer lock: a writer can append meanwhile."""
    start(tmp_path, compact_after_commits=2)
    add_commit(tmp_path, 1)
    add_commit(tmp_path, 2)
    seen = []

    def hook(step):
        if step == "sealed":
            with WriterLock(tmp_path / "lock", timeout=0):   # would raise StoreBusy if compaction still held it
                add_commit(tmp_path, 3)
                seen.append(step)
    cp._hook = hook
    assert cp.maybe_compact(tmp_path).ran
    assert seen == ["sealed"]
    assert {c for _, _, c in cell_values(tmp_path)} == {"c1", "c2", "c3"}   # the commit made mid-compaction is kept


# == merging =================================================================
def segment_per_commit(model_dir: Path, n: int, first: int = 1) -> None:
    for k in range(first, first + n):
        add_commit(model_dir, k)
        cp.compact(model_dir)


def test_more_segments_than_allowed_merge_into_one(tmp_path):
    start(tmp_path, merge_after_segments=3)
    segment_per_commit(tmp_path, 3)
    assert len(segments(tmp_path)) == 3
    before = rows_of(tmp_path)
    add_commit(tmp_path, 4)
    result = cp.compact(tmp_path)
    assert result.merged and len(segments(tmp_path)) == 1
    assert len(rows_of(tmp_path)) == len(before) + 7
    assert files(tmp_path) == {"manifest.json", "compact.lock", ix.read_manifest(tmp_path).tails[0], segments(tmp_path)[0]}


def test_files_a_merge_replaced_stay_for_the_grace_period_then_go(tmp_path, monkeypatch):
    start(tmp_path, merge_after_segments=2)
    monkeypatch.setattr(cp, "GRACE", 60.0)
    segment_per_commit(tmp_path, 3)   # the merge happens at the third
    m = ix.read_manifest(tmp_path)
    assert len(m.segments) == 1
    on_disk = {p.name for p in (ix.index_dir(tmp_path) / "segments").iterdir()}
    assert len(on_disk) == 4 and set(m.segments) < on_disk   # the three it replaced are still there
    assert cp.cleanup(tmp_path) == []   # the grace has not passed
    monkeypatch.setattr(cp, "GRACE", 0.0)
    assert len(cp.cleanup(tmp_path)) == 3
    assert {p.name for p in (ix.index_dir(tmp_path) / "segments").iterdir()} == set(m.segments)


def test_cleanup_never_removes_a_listed_file_and_does_remove_leftovers(tmp_path):
    start(tmp_path, merge_after_segments=100)
    segment_per_commit(tmp_path, 3)
    idx = ix.index_dir(tmp_path)
    leftovers = [idx / "manifest.json.123.tmp", idx / "segments" / "seg-000009.parquet.7.tmp",
                 idx / "segments" / "seg-000009.parquet", idx / "tail-000000.ndjson"]
    for p in leftovers:
        p.write_text("junk")
    (idx / "notes.txt").write_text("not ours")
    listed = ix.read_manifest(tmp_path)
    cp.compact(tmp_path)
    assert not any(p.exists() for p in leftovers)
    assert (idx / "notes.txt").exists()
    after = ix.read_manifest(tmp_path)
    assert all((idx / "segments" / s).exists() for s in after.segments) and set(listed.segments) <= set(after.segments)
    assert all((idx / t).exists() for t in after.tails)


def test_a_tail_being_built_is_not_taken_for_a_leftover(tmp_path):
    start(tmp_path)
    building = ix.index_dir(tmp_path) / "tail-000002.ndjson"   # a rebuild's tail: newer than every listed one
    building.write_text("rows")
    cp.compact(tmp_path)
    assert building.exists()


def test_a_manifest_naming_something_else_is_refused_by_compaction(tmp_path):
    start(tmp_path)
    bad = ix.index_dir(tmp_path) / "manifest.json"
    bad.write_text(bad.read_text().replace("tail-000001.ndjson", "../log.ndjson"))
    with pytest.raises(ix.ManifestError):
        cp.compact(tmp_path)


def test_the_log_is_never_touched(tmp_path):
    random_history(tmp_path, 6)
    ix.build_index(tmp_path)
    log = tmp_path / "log.ndjson"
    before = (log.read_bytes(), log.stat().st_mtime_ns)
    cp.compact(tmp_path)
    assert (log.read_bytes(), log.stat().st_mtime_ns) == before


# == readers during compaction ===============================================
def test_a_reader_polling_during_merges_never_errors_and_never_sees_a_half_state(tmp_path, monkeypatch):
    start(tmp_path, merge_after_segments=2)
    monkeypatch.setattr(cp, "GRACE", 0.3)
    stop, errors, polls = threading.Event(), [], [0]

    def poll():
        while not stop.is_set():
            try:
                with ix.open_reader(tmp_path) as rd:
                    rows = rd.con.execute("SELECT * FROM rows_all").fetchall()
                    ids = {r[0] for r in rd.con.execute('SELECT id FROM "commit"').fetchall()}
                n = len(rows) // 7   # seven rows a commit: its own, three cells and three calculated values
                if len(rows) % 7 or ids != {f"c{i}" for i in range(1, n + 1)}:
                    errors.append(f"{len(rows)} rows, commits {sorted(ids)}")
                polls[0] += 1
            except Exception as e:  # noqa: BLE001 - any error is the failure
                errors.append(repr(e))
    t = threading.Thread(target=poll)
    t.start()
    try:
        for k in range(1, 13):   # a commit, then a compaction that merges at every third segment
            add_commit(tmp_path, k)
            cp.compact(tmp_path)
            time.sleep(0.02)
    finally:
        stop.set()
        t.join(30)
    assert polls[0] > 5 and errors == []
    assert len(segments(tmp_path)) <= 2


def test_a_reader_that_finds_a_file_gone_reads_the_manifest_again(tmp_path, monkeypatch):
    start(tmp_path, merge_after_segments=2)
    segment_per_commit(tmp_path, 2)
    stale = ix.read_manifest(tmp_path)
    add_commit(tmp_path, 3)
    expected = rows_of(tmp_path)
    cp.compact(tmp_path)   # merges (3 segments) and, with no grace, removes the files the stale manifest lists
    assert not (ix.index_dir(tmp_path) / "segments" / stale.segments[0]).exists()
    real, calls = ix.read_manifest, []

    def first_stale(model_dir):
        calls.append(1)
        return stale if len(calls) == 1 else real(model_dir)
    monkeypatch.setattr(ix, "read_manifest", first_stale)
    assert rows_of(tmp_path) == expected
    assert len(calls) == 2   # read once, found files gone, read again


def test_a_listed_file_that_stays_missing_is_an_error_not_a_loop(tmp_path):
    start(tmp_path)
    add_commit(tmp_path, 1)
    cp.compact(tmp_path)
    (ix.index_dir(tmp_path) / "segments" / segments(tmp_path)[0]).unlink()
    with pytest.raises(duckdb.IOException):
        ix.open_reader(tmp_path)


# == crashes =================================================================
class Boom(Exception):
    pass


def crash_at(step: str):
    def hook(name):
        if name == step:
            raise Boom(name)
    return hook


@pytest.mark.parametrize("step", ["sealed", "segment_written", "published"])
def test_a_crash_at_each_step_of_a_compaction_loses_no_row_and_the_next_compaction_finishes(tmp_path, step):
    start(tmp_path, compact_after_commits=3)
    for k in range(1, 4):
        add_commit(tmp_path, k)
    before = rows_of(tmp_path)
    cp._hook = crash_at(step)
    with pytest.raises(Boom):
        cp.maybe_compact(tmp_path)
    cp._hook = None
    assert rows_of(tmp_path) == before   # every row is readable wherever it stopped
    assert not WriterLock(tmp_path / "lock", timeout=0).acquire().release()   # no lock is left held
    add_commit(tmp_path, 4)   # a writer carries on in the current tail
    after = rows_of(tmp_path)
    assert len(after) == len(before) + 7
    cp.maybe_compact(tmp_path)   # a sealed tail left behind is finished; if nothing is left, this does nothing
    cp.compact(tmp_path)
    m = ix.read_manifest(tmp_path)
    assert rows_of(tmp_path) == after
    assert len(m.tails) == 1 and len(m.segments) >= 1
    assert files(tmp_path) <= {"manifest.json", "compact.lock", m.tails[0], *m.segments}
    assert (ix.index_dir(tmp_path) / m.tails[0]).stat().st_size == 0


@pytest.mark.parametrize("step", ["merge_written", "merge_published"])
def test_a_crash_during_a_merge_loses_no_row_and_the_next_compaction_cleans_up(tmp_path, step):
    start(tmp_path, merge_after_segments=2)
    segment_per_commit(tmp_path, 2)
    add_commit(tmp_path, 3)
    before = rows_of(tmp_path)
    cp._hook = crash_at(step)
    with pytest.raises(Boom):
        cp.compact(tmp_path)   # seals and publishes the third segment, then dies in the merge
    cp._hook = None
    assert rows_of(tmp_path) == before
    cp.compact(tmp_path)
    m = ix.read_manifest(tmp_path)
    assert rows_of(tmp_path) == before
    assert len(m.segments) == 1
    assert files(tmp_path) <= {"manifest.json", "compact.lock", m.tails[0], *m.segments}


def test_a_compaction_killed_between_the_seal_and_the_segment_is_finished_by_another_process(tmp_path):
    start(tmp_path, compact_after_commits=3)
    for k in range(1, 4):
        add_commit(tmp_path, k)
    before = rows_of(tmp_path)

    def die():
        cp._hook = lambda step: os._exit(7) if step == "sealed" else None
        cp.maybe_compact(tmp_path)
    ctx = multiprocessing.get_context("fork")
    p = ctx.Process(target=die)
    p.start()
    p.join(30)
    assert p.exitcode == 7
    m = ix.read_manifest(tmp_path)
    assert len(m.tails) == 2 and not m.segments   # the sealed tail is listed with the new one
    assert rows_of(tmp_path) == before
    assert cp.maybe_compact(tmp_path).ran   # a stale compact.lock does not matter: the OS dropped it with the process
    assert len(segments(tmp_path)) == 1 and rows_of(tmp_path) == before


# == many segments ===========================================================
def test_reads_after_fifty_segments_equal_reads_after_a_merge(tmp_path):
    start(tmp_path, merge_after_segments=1000)
    segment_per_commit(tmp_path, 50)
    assert len(segments(tmp_path)) == 50
    many = rows_of(tmp_path)
    with ix.open_reader(tmp_path) as rd:
        latest_many = rd.con.execute(
            'SELECT x.key, x.value FROM "cell" x JOIN "commit" k ON x.commit = k.id '
            "WHERE k.depth = (SELECT max(depth) FROM \"commit\") ORDER BY x.key").fetchall()
    cp.set_config(tmp_path, merge_after_segments=1)
    assert cp.compact(tmp_path).merged
    assert len(segments(tmp_path)) == 1
    assert rows_of(tmp_path) == many
    with ix.open_reader(tmp_path) as rd:
        latest_one = rd.con.execute(
            'SELECT x.key, x.value FROM "cell" x JOIN "commit" k ON x.commit = k.id '
            "WHERE k.depth = (SELECT max(depth) FROM \"commit\") ORDER BY x.key").fetchall()
    assert latest_many == latest_one and len(latest_one) == 3
