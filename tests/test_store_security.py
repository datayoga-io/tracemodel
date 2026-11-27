"""The store logs what it does and handles hostile input safely (plan U11: R21, R22).

Observability: each write, lock wait, compaction, load, repair, rebuild and verify is one record of the logger
`tracemodel.store` with structured `extra` data and never a cell's data. Security: every file and directory the store makes is
owner only, a planted link is not followed, a hostile model name is refused at every entry point, a formula that arrives
through a log, an index row or a load is refused by the guard, and DuckDB reaches nothing but the index files.
"""

import copy
import hashlib
import json
import logging
import multiprocessing
import os
import tempfile
import threading
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_index import recorded, write_log

import tracemodel as tm
from tracemodel.errors import DefinitionError, TraceModelError
from tracemodel.lockfile import StoreBusy, WriterLock, make_live_dir, sweep_dead_dirs
from tracemodel.log import LogError
from tracemodel.ops import Op
from tracemodel.store import UnknownModel, admin
from tracemodel.store import __main__ as cli
from tracemodel.store import commit as cm
from tracemodel.store import compact as cp
from tracemodel.store import index as ix
from tracemodel.store import load as ld
from tracemodel.store.index import Health, IndexBuildError, IndexProblem, ManifestError
from tracemodel.store.log_store import LogStore, ModelNameError

NAME = "m"
SECRET = "SECRET-CELL-DATA-4711"   # never to be found in a record
SRC = {"document": SECRET, "note": SECRET}


def build(m: tm.Model) -> None:
    m.add_dimension("t", ["a", "b"])
    m.add_item("x", ("t",))
    m.add_item("f", ("t",), formula='lambda x: x["x"] * 2')
    m.add_check("c", 'lambda x: x["x"] > 0', coords={"t": "a"})
    m.set_value("x", {"t": "a"}, 1, SRC)
    m.set_value("x", {"t": "b"}, 2, SRC)


def definition_and_rows() -> tuple[dict, list[dict]]:
    m = tm.Model()
    build(m)
    with tempfile.TemporaryDirectory() as d:
        m.to_jsonl(Path(d) / "values.jsonl")
        rows = [json.loads(line) for line in (Path(d) / "values.jsonl").read_text().splitlines() if line.strip()]
    return m.to_dict(), rows


def a_store(tmp_path: Path, name: str = NAME) -> tuple[LogStore, Path]:
    """A store root with one model made by a commit."""
    store = LogStore(tmp_path / "root", timeout=2.0)
    store.create(name)
    ops = recorded(build)
    store.commit(name, ops, "first", author="t")
    return store, tmp_path / "root" / name


def mine(caplog: pytest.LogCaptureFixture, event: str | None = None) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "tracemodel.store" and hasattr(r, "store_event")
            and (event is None or r.store_event == event)]


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG, logger="tracemodel.store")
    return caplog


# == observability =============================================================
def test_the_store_is_a_library_it_adds_no_handler():
    logger = logging.getLogger("tracemodel.store")
    assert logger.handlers == [] and logger.level == logging.NOTSET


def test_a_commit_is_one_record_with_its_duration_and_no_cell_data(tmp_path, logs):
    store, _md = a_store(tmp_path)
    logs.clear()
    store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 5, "source": SRC})],
                 f"change {SECRET}", author="t")
    (rec,) = mine(logs, "commit")
    assert rec.model == NAME and rec.branch == "main" and rec.changes == 1 and rec.retries == 0
    assert len(rec.commit) == 12 and isinstance(rec.seconds, float) and rec.seconds >= 0
    assert all(SECRET not in str(v) for v in vars(rec).values()) and SECRET not in rec.getMessage()


def test_a_ref_move_or_review_is_one_write_record(tmp_path, logs):
    store, _md = a_store(tmp_path)
    repo = store.repo(NAME, "t")
    logs.clear()
    repo.new_branch("side")
    (rec,) = mine(logs, "write")
    assert rec.records >= 1 and rec.retries == 0 and isinstance(rec.seconds, float)


def test_a_lock_wait_that_took_long_is_one_record_and_a_short_one_is_none(tmp_path, logs):
    _store, md = a_store(tmp_path)
    logs.clear()
    with WriterLock(md / "lock"):   # taken at once: no record
        pass
    assert not mine(logs)
    holder = WriterLock(md / "lock").acquire()
    threading.Timer(0.2, holder.release).start()
    with WriterLock(md / "lock", 5.0):
        pass
    (rec,) = mine(logs, "lock_wait")
    assert rec.model == NAME and rec.lock == "lock" and rec.seconds >= 0.1 and rec.levelno == logging.INFO


def test_a_busy_store_is_a_warning(tmp_path, logs):
    _store, md = a_store(tmp_path)
    logs.clear()
    with WriterLock(md / "lock"), pytest.raises(StoreBusy):
        WriterLock(md / "lock", 0.1).acquire()
    (rec,) = mine(logs, "busy")
    assert rec.levelno == logging.WARNING and rec.seconds >= 0.1


def test_a_try_that_never_meant_to_wait_is_not_a_warning(tmp_path, logs):
    _store, md = a_store(tmp_path)
    logs.clear()
    with WriterLock(md / "lock"), pytest.raises(StoreBusy):
        WriterLock(md / "lock", 0).acquire()
    assert not mine(logs)


def test_a_compaction_is_one_record_and_a_merge_is_another(tmp_path, logs):
    store, md = a_store(tmp_path)
    cp.set_config(md, compact_after_commits=1000, merge_after_segments=1)
    for i in range(3):
        store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 10 + i, "source": SRC})],
                     f"c{i}", author="t")
        logs.clear()
        done = cp.compact(md)
        assert done.ran
        (rec,) = mine(logs, "compact")
        assert rec.rows > 0 and rec.segments_after >= 1 and isinstance(rec.seconds, float) and rec.model == NAME
        assert all(SECRET not in str(v) for v in vars(rec).values())
    merges = mine(logs, "merge")
    assert merges and all(m.segments_after < m.segments_before and m.rows > 0 for m in merges)


def test_nothing_to_compact_is_no_record(tmp_path, logs):
    _store, md = a_store(tmp_path)
    cp.compact(md)
    logs.clear()
    cp.maybe_compact(md)
    assert not mine(logs)


def test_a_load_is_one_record_with_its_counts(tmp_path, logs):
    d, rows = definition_and_rows()
    store = LogStore(tmp_path / "root")
    store.load(NAME, d, rows, "load", author="t")
    (rec,) = mine(logs, "load")
    assert rec.cells == 2 and rec.commits == 1 and rec.changes >= 3 and rec.chunks >= 1 and rec.seconds >= 0
    assert all(SECRET not in str(v) for v in vars(rec).values()) and SECRET not in rec.getMessage()


def test_a_compaction_that_fails_after_a_commit_is_a_warning_and_a_record(tmp_path, logs, monkeypatch):
    store, _md = a_store(tmp_path)

    def boom(*a, **k):
        raise OSError(f"disk {SECRET}")
    monkeypatch.setattr(cp, "maybe_compact", boom)
    logs.clear()
    with pytest.warns(RuntimeWarning, match="compaction after a commit failed"):
        store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 7, "source": SRC})], "c", author="t")
    (rec,) = mine(logs, "compact_failed")
    assert rec.levelno == logging.WARNING and rec.error == "OSError" and SECRET not in rec.getMessage()


def test_an_index_that_fell_behind_is_a_health_warning_and_its_repair_a_record(tmp_path, logs, monkeypatch):
    store, _md = a_store(tmp_path)

    def die(step):
        if step == "log_appended":
            raise RuntimeError("crash")
    monkeypatch.setattr(cm, "_hook", die)
    with pytest.raises(RuntimeError):
        store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 8, "source": SRC})], "c", author="t")
    monkeypatch.setattr(cm, "_hook", None)
    logs.clear()
    assert store.health(NAME).state is Health.Behind
    (rec,) = mine(logs, "health")
    assert rec.levelno == logging.WARNING and rec.state == "Behind"
    logs.clear()
    store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "b"}}, None, {"value": 9, "source": SRC})], "c2", author="t")
    (rec,) = mine(logs, "repair")
    assert rec.levelno == logging.WARNING and rec.rebuilt is False
    assert len(mine(logs, "commit")) == 1


def test_a_current_index_says_nothing_about_health(tmp_path, logs):
    store, _md = a_store(tmp_path)
    logs.clear()
    assert store.health(NAME).state is Health.Current
    assert not mine(logs, "health")


def test_rebuild_and_verify_are_records_and_a_problem_is_a_warning(tmp_path, logs):
    _store, md = a_store(tmp_path)
    logs.clear()
    admin.rebuild(tmp_path / "root", NAME)
    (rec,) = mine(logs, "rebuild")
    assert rec.commits == 1 and rec.levelno == logging.INFO and isinstance(rec.seconds, float)
    logs.clear()
    assert admin.verify(tmp_path / "root", NAME).ok
    (rec,) = mine(logs, "verify")
    assert rec.ok is True and rec.problems == 0 and rec.records > 0 and not mine(logs, "verify_problem")
    manifest = ix.index_dir(md) / "manifest.json"
    manifest.unlink()
    logs.clear()
    assert not admin.verify(tmp_path / "root", NAME).ok
    (rec,) = mine(logs, "verify")
    assert rec.ok is False and rec.problems >= 1
    assert mine(logs, "verify_problem")[0].levelno == logging.WARNING


# == files and directories are owner only ======================================
@pytest.fixture
def open_umask():
    old = os.umask(0)
    yield
    os.umask(old)


def not_private(top: Path) -> list[str]:
    """Every file below `top` (and `top`) that is not 0600, every directory that is not 0700. Links are not followed."""
    bad = []
    for path in [top, *top.rglob("*")]:
        st = path.lstat()
        mode = st.st_mode & 0o777
        if path.is_symlink():
            continue
        if path.is_dir() and mode != 0o700:
            bad.append(f"{path.relative_to(top.parent)} dir {mode:o}")
        elif path.is_file() and mode != 0o600:
            bad.append(f"{path.relative_to(top.parent)} file {mode:o}")
    return bad


def test_a_commit_leaves_only_owner_only_files(tmp_path, open_umask):
    _store, md = a_store(tmp_path)
    assert not_private(md) == []
    assert (md / "log.ndjson").stat().st_mode & 0o777 == 0o600 and md.stat().st_mode & 0o777 == 0o700
    for p in ("lock",):
        assert (md / p).exists()


def test_a_load_leaves_and_uses_only_owner_only_files(tmp_path, open_umask, monkeypatch):
    d, rows = definition_and_rows()
    store = LogStore(tmp_path / "root")
    seen: list[str] = []
    real_block = ld._Deriver._block

    def block(self, rows):   # DuckDB's own log file (work.duckdb.wal) is made while the staged rows are calculated
        real_block(self, rows)
        seen.extend(not_private(self.stage.dir))
    monkeypatch.setattr(ld._Deriver, "_block", block)
    monkeypatch.setattr(ld, "_hook", lambda step: seen.extend(not_private(p) for p in (tmp_path / "root" / NAME).glob(".load-*")
                                                              ) if step in ("staged", "log_appended") else None)
    store.load(NAME, d, rows, "load", author="t")
    assert not_private(tmp_path / "root" / NAME) == []
    assert [s for s in seen if s] == [] and seen


def test_a_compaction_and_a_merge_leave_only_owner_only_files(tmp_path, open_umask):
    store, md = a_store(tmp_path)
    cp.set_config(md, compact_after_commits=1000, merge_after_segments=1)
    for i in range(4):
        store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 10 + i, "source": SRC})], f"c{i}", author="t")
        cp.compact(md)
    assert list((md / "index" / "segments").glob("seg-*.parquet"))
    assert not_private(md) == []
    assert (md / "index" / cp.COMPACT_LOCK).stat().st_mode & 0o777 == 0o600


def test_a_rebuild_uses_and_leaves_only_owner_only_files(tmp_path, open_umask, monkeypatch):
    _store, md = a_store(tmp_path)
    seen: list[str] = []
    real = ix._Staging.publish

    def publish(self, idx, old):
        seen.extend(not_private(self.dir))
        return real(self, idx, old)
    monkeypatch.setattr(ix._Staging, "publish", publish)
    admin.rebuild(tmp_path / "root", NAME)
    assert seen == [] and not_private(md) == []


def test_a_verify_uses_and_leaves_only_owner_only_files(tmp_path, open_umask, monkeypatch):
    _store, md = a_store(tmp_path)
    seen: list[str] = []
    real = admin._compare

    def compare(model, fresh, *a, **k):
        seen.extend(not_private(fresh.parent))
        return real(model, fresh, *a, **k)
    monkeypatch.setattr(admin, "_compare", compare)
    assert admin.verify(tmp_path / "root", NAME).ok
    assert seen == [] and not_private(md) == []


def test_a_convert_leaves_only_owner_only_files(tmp_path, open_umask):
    d, rows = definition_and_rows()
    (tmp_path / "def.json").write_text(json.dumps(d))
    (tmp_path / "values.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    admin.convert(tmp_path / "root", NAME, tmp_path / "def.json", tmp_path / "values.jsonl")
    assert not_private(tmp_path / "root" / NAME) == []


# == a planted link is not followed ============================================
def victim(tmp_path: Path) -> Path:
    v = tmp_path / "victim.txt"
    v.write_text("keep me")
    return v


@pytest.mark.parametrize("where", ["lock", "index/compact.lock"])
def test_a_link_planted_at_a_lock_is_refused(tmp_path, where):
    store, md = a_store(tmp_path)
    v = victim(tmp_path)
    (md / where).unlink(missing_ok=True)
    (md / where).symlink_to(v)
    with pytest.raises(OSError):
        if where == "lock":
            store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 3, "source": SRC})], "c", author="t")
        else:
            cp.compact(md)
    assert v.read_text() == "keep me"


def test_a_link_planted_at_the_log_is_refused_everywhere(tmp_path):
    store, md = a_store(tmp_path)
    real = tmp_path / "elsewhere.ndjson"
    (md / "log.ndjson").rename(real)
    (md / "log.ndjson").symlink_to(real)
    before = real.read_bytes()
    root = tmp_path / "root"
    for call in (lambda: LogStore(root).commits(NAME), lambda: store.health(NAME), lambda: admin.verify(root, NAME),
                 lambda: admin.rebuild(root, NAME), lambda: store.create(NAME),
                 lambda: store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 3})], "c", author="t"),
                 lambda: store.load(NAME, *definition_and_rows(), "l", author="t")):
        with pytest.raises((ModelNameError, FileExistsError)):
            call()
    assert real.read_bytes() == before


def test_a_link_planted_as_the_index_directory_is_refused(tmp_path):
    _store, md = a_store(tmp_path)
    other = tmp_path / "elsewhere"
    other.mkdir()
    other.chmod(0o755)
    import shutil
    shutil.rmtree(md / "index")
    (md / "index").symlink_to(other)
    with pytest.raises(IndexProblem, match="symbolic link"):
        ix.build_index(md)
    assert other.stat().st_mode & 0o777 == 0o755 and list(other.iterdir()) == []


def test_a_link_planted_at_a_temporary_name_is_not_written_through(tmp_path, monkeypatch):
    store, md = a_store(tmp_path)
    v = victim(tmp_path)
    monkeypatch.setattr(ix.secrets, "token_hex", lambda n: "fixed")
    (ix.index_dir(md) / "manifest.json.fixed.tmp").symlink_to(v)
    with pytest.raises(OSError):
        ix.write_manifest(md, ix.read_manifest(md))
    assert v.read_text() == "keep me"
    (ix.index_dir(md) / "manifest.json.fixed.tmp").unlink()
    # a compaction's segment file, written by DuckDB, which would write through a link: made new or not at all
    store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 3, "source": SRC})], "c", author="t")
    monkeypatch.setattr(cp.secrets, "token_hex", lambda n: "fixed")
    plant = ix.index_dir(md) / "segments" / "seg-000001.parquet.fixed.tmp"
    plant.symlink_to(v)
    cp.compact(md)   # the start of a compaction removes temporary files, links included, without following them
    assert v.read_text() == "keep me" and not plant.is_symlink()
    store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 4, "source": SRC})], "c", author="t")
    plant = plant.with_name("seg-000002.parquet.fixed.tmp")
    monkeypatch.setattr(cp, "_hook", lambda step: plant.symlink_to(v) if step == "sealed" else None)   # planted after that
    with pytest.raises(IndexProblem, match="exists"):
        cp.compact(md)
    assert v.read_text() == "keep me"


def test_a_link_planted_at_a_staged_file_is_not_followed(tmp_path):
    v = victim(tmp_path)
    plant = tmp_path / "tail.stage"
    plant.symlink_to(v)
    with pytest.raises(OSError):
        ix.TailWriter(plant)
    assert v.read_text() == "keep me"


# == nothing is left behind ====================================================
def leftovers(md: Path) -> list[str]:
    """What is in the model directory beyond the model itself, and in the index directory beyond its files."""
    out = [p.name for p in md.iterdir() if p.name not in ("index", "lock", "log.ndjson")]
    idx = md / "index"
    out += [p.name for p in idx.iterdir() if p.name.startswith(".") or p.name.endswith(".tmp")]
    out += [p.name for p in (idx / "segments").iterdir() if p.name.endswith(".tmp")]
    return out


def test_a_failed_load_leaves_nothing(tmp_path):
    d, rows = definition_and_rows()
    store = LogStore(tmp_path / "root")
    with pytest.raises(DefinitionError):
        store.load(NAME, d, [*rows, rows[0]], "load", author="t")   # a cell given twice
    md = tmp_path / "root" / NAME
    assert leftovers(md) == [] and store.commits(NAME) == []


def test_a_failed_convert_leaves_nothing(tmp_path):
    d, rows = definition_and_rows()
    bad = [{**rows[0], "line_item": "nope"}]
    (tmp_path / "def.json").write_text(json.dumps(d))
    (tmp_path / "values.jsonl").write_text("\n".join(json.dumps(r) for r in bad))
    with pytest.raises(TraceModelError):
        admin.convert(tmp_path / "root", NAME, tmp_path / "def.json", tmp_path / "values.jsonl")
    assert leftovers(tmp_path / "root" / NAME) == []


def test_a_failed_rebuild_leaves_nothing(tmp_path, monkeypatch):
    _store, md = a_store(tmp_path)
    monkeypatch.setattr(ix, "_feed_log", lambda *a, **k: (_ for _ in ()).throw(LogError("damaged")))
    with pytest.raises(LogError):
        admin.rebuild(tmp_path / "root", NAME)
    assert leftovers(md) == []


def test_a_failed_verify_leaves_nothing(tmp_path, monkeypatch):
    _store, md = a_store(tmp_path)
    monkeypatch.setattr(admin, "_compare", lambda *a, **k: (_ for _ in ()).throw(duckdb.IOException("gone")))
    with pytest.raises(duckdb.IOException):
        admin.verify(tmp_path / "root", NAME)
    assert leftovers(md) == []


def killed(target) -> None:
    p = multiprocessing.get_context("fork").Process(target=target)
    p.start()
    p.join(60)
    assert p.exitcode == 9


def die(*a, **k):
    os._exit(9)


@pytest.mark.parametrize("what", ["load", "rebuild", "verify"])
def test_a_killed_run_leaves_nothing_a_later_open_does_not_sweep(tmp_path, what):
    _store, md = a_store(tmp_path, "other")
    d, rows = definition_and_rows()
    root = tmp_path / "root"
    model = "fresh" if what == "load" else "other"

    def child() -> None:
        if what == "load":
            ld._hook = lambda step: die() if step == "staged" else None
            LogStore(root).load(model, d, rows, "l", author="t")
        elif what == "rebuild":
            ix._feed_log = die
            admin.rebuild(root, model)
        else:
            admin._compare = die
            admin.verify(root, model)

    killed(child)
    md = root / model
    assert [p for p in [*md.iterdir(), *(md / "index").iterdir()] if p.name.startswith((".load-", ".verify-", ".build-"))]
    LogStore(root).commits(model)   # opening the model sweeps what a dead run left
    assert leftovers(md) == []


def test_a_live_runs_directory_is_left_alone_and_a_dead_ones_goes(tmp_path):
    path, fd = make_live_dir(".verify-", tmp_path)
    assert sweep_dead_dirs(tmp_path, ".verify-") == []
    assert path.is_dir() and path.stat().st_mode & 0o777 == 0o700 and (path / "alive").stat().st_mode & 0o777 == 0o600
    os.close(fd)
    assert sweep_dead_dirs(tmp_path, ".verify-") == [path.name] and not path.exists()


def test_a_compactions_leftovers_are_swept_by_an_open(tmp_path):
    _store, md = a_store(tmp_path)
    idx = md / "index"
    (idx / ".compact-tmp-1-abc").mkdir()
    (idx / ".compact-tmp-1-abc" / "slice-0.ndjson").write_text("{}")
    (idx / "manifest.json.abc.tmp").write_text("{}")
    (idx / "segments" / "seg-000009.parquet.abc.tmp").write_text("x")
    LogStore(tmp_path / "root").commits(NAME)
    assert leftovers(md) == []
    assert ix.check_health(md).state is Health.Current


def test_a_compactions_leftovers_are_left_while_a_compaction_runs(tmp_path):
    _store, md = a_store(tmp_path)
    (md / "index" / "manifest.json.abc.tmp").write_text("{}")
    with WriterLock(md / "index" / cp.COMPACT_LOCK):
        LogStore(tmp_path / "root").commits(NAME)
        assert (md / "index" / "manifest.json.abc.tmp").exists()
    LogStore(tmp_path / "root").commits(NAME)
    assert not (md / "index" / "manifest.json.abc.tmp").exists()


# == hostile model names =======================================================
HOSTILE = ["..", ".", "../x", "a/b", "/abs", "", "x" * 129, "a\0b", "a\\b", ".hidden", "-x", "a b", " ", "x\n", "é",
           "..\\x", "m/../../x", "CON:"]


def tree(top: Path) -> list[str]:
    return sorted(str(p.relative_to(top)) for p in top.rglob("*"))


def store_calls(store: LogStore, root: Path):
    d, rows = definition_and_rows()
    op = Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 3})
    return {
        "create": lambda n: store.create(n),
        "load": lambda n: store.load(n, d, rows, "l", author="t"),
        "import_model": lambda n: store.import_model(n, d, rows),
        "commit": lambda n: store.commit(n, [op], "c", author="t"),
        "append": lambda n: store.append(n, rows),
        "repo": lambda n: store.repo(n, "t"),
        "definition": lambda n: store.definition(n),
        "cells": lambda n: store.cells(n),
        "commits": lambda n: store.commits(n),
        "branches": lambda n: store.branches(n),
        "read_cells": lambda n: store.read_cells(n, ["x"]),
        "read_cell": lambda n: store.read_cell(n, "x", {"t": "a"}),
        "aggregate": lambda n: store.aggregate(n, "x"),
        "check_failures": lambda n: store.check_failures(n),
        "check_history": lambda n: store.check_history(n, "c"),
        "health": lambda n: store.health(n),
        "verify": lambda n: admin.verify(root, n),
        "rebuild": lambda n: admin.rebuild(root, n),
        "convert": lambda n: admin.convert(root, n, tmp_def, tmp_values),
    }


tmp_def = tmp_values = Path("/nonexistent")   # a hostile name is refused before a file is read


@pytest.mark.parametrize("name", HOSTILE)
def test_every_entry_point_refuses_a_hostile_name_and_touches_nothing(tmp_path, name):
    store, _md = a_store(tmp_path)
    root = tmp_path / "root"
    before = tree(tmp_path)
    for entry, call in store_calls(store, root).items():
        with pytest.raises((ModelNameError, UnknownModel)) as e:
            call(name)
        assert isinstance(e.value, ModelNameError), (entry, name, e.value)
    assert tree(tmp_path) == before


@pytest.mark.parametrize("name", ["..", "../x", "a/b", "/abs", "", "x" * 129, "a\0b", ".hidden"])
@pytest.mark.parametrize("command", ["verify", "rebuild", "compact", "convert", "config", "health"])
def test_the_command_line_refuses_a_hostile_name(tmp_path, capsys, command, name):
    _store, _md = a_store(tmp_path)
    before = tree(tmp_path)
    argv = [command, str(tmp_path / "root"), name]
    if command == "convert":
        argv += [str(tmp_path / "nope.json"), str(tmp_path / "nope.jsonl")]
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert err.startswith("error:") and "Traceback" not in err
    assert tree(tmp_path) == before


def test_a_model_that_is_a_link_is_refused_by_every_entry_point(tmp_path):
    store, _md = a_store(tmp_path, "real")
    root = tmp_path / "root"
    elsewhere = tmp_path / "outside"
    other = LogStore(elsewhere)
    other.create("m")
    other.commit("m", recorded(build), "c", author="t")
    (root / "linked").symlink_to(elsewhere / "m")
    (root / "up").symlink_to(root / "real")   # a link to another model of the store is a link too
    before = tree(tmp_path)
    for name in ("linked", "up"):
        for call in store_calls(store, root).values():
            with pytest.raises(ModelNameError):
                call(name)
        for command in ("verify", "rebuild", "compact", "config", "health"):
            assert cli.main([command, str(root), name]) == 2
    assert tree(tmp_path) == before
    assert [m["name"] for m in store.models()] == ["real"]   # and a listing does not show them


# == a hostile formula =========================================================
HOSTILE_FORMULAS = ["lambda x: __import__('os').getcwd()", "lambda x: open('/etc/passwd').read()", "lambda x: x.__class__",
                    "lambda x: x['x'].__globals__", "lambda x: eval('1')", "lambda x: getattr(x, '_model')"]


def crafted(md: Path, edit) -> None:
    """A log written straight to the file, as a log from elsewhere: no model checks its ops. `edit` changes the op data."""
    ops = []
    for op in recorded(build):
        data = copy.deepcopy(op.to_data())
        edit(data)
        ops.append(Op.from_data(data))
    write_log(md, [ops])


def cell_formula(h: str):
    def edit(d):
        if d["kind"] == "value.set" and d["key"]["coords"]["t"] == "b":
            d["new"] = {"formula": h, "source": SRC}
    return edit


def item_formula(h: str):
    def edit(d):
        if d["kind"] == "item.add" and d["key"] == "f":
            d["new"]["formula"] = h
    return edit


def readable(store: LogStore) -> dict:
    """Every read, and a write after them: a refused formula does not stop the store."""
    out = {"cells": store.read_cells(NAME, ["x", "f"]), "entered": store.cells(NAME), "defn": store.definition(NAME),
           "x_a": store.read_cell(NAME, "x", {"t": "a"}), "f_a": store.read_cell(NAME, "f", {"t": "a"}),
           "x_b": store.read_cell(NAME, "x", {"t": "b"}), "f_b": store.read_cell(NAME, "f", {"t": "b"}),
           "agg": store.aggregate(NAME, "f"), "failures": store.check_failures(NAME), "commits": store.commits(NAME)}
    store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 5, "source": SRC})], "after", author="t")
    out["after"] = store.read_cells(NAME, ["x", "f"])
    return out


def errors_of(cells: list[dict]) -> dict:
    return {(c["item"], c["coords"]["t"]): c["err"] for c in cells if "err" in c}


@pytest.mark.parametrize("h", HOSTILE_FORMULAS)
def test_a_hostile_cell_formula_in_the_log_is_that_cells_error(tmp_path, h):
    md = tmp_path / "root" / NAME
    crafted(md, cell_formula(h))
    ix.build_index(md)
    got = readable(LogStore(tmp_path / "root"))
    errs = errors_of(got["cells"])
    assert "DefinitionError" in errs[("x", "b")] and ("x", "a") not in errs
    assert "DefinitionError" in errs[("f", "b")] and "refused" in errs[("f", "b")]   # what reads it is an error too
    assert next(c for c in got["cells"] if c["item"] == "f" and c["coords"]["t"] == "a")["v"] == 2
    assert got["x_b"]["err"] and got["x_b"]["reads"] == [] and got["f_a"]["v"] == 2
    assert errors_of(got["after"])[("x", "b")]   # still, after a commit on top


@pytest.mark.parametrize("h", HOSTILE_FORMULAS)
def test_a_hostile_item_formula_in_the_log_is_that_items_error(tmp_path, h):
    md = tmp_path / "root" / NAME
    crafted(md, item_formula(h))
    ix.build_index(md)
    got = readable(LogStore(tmp_path / "root"))
    errs = errors_of(got["cells"])
    assert {k for k in errs if k[0] == "f"} == {("f", "a"), ("f", "b")} and all("DefinitionError" in v for v in errs.values())
    assert got["f_a"]["err"] and got["f_a"]["reads"] == [] and got["x_a"]["v"] == 1
    assert len(errors_of(got["after"])) == 2


def edit_tail(md: Path, edit) -> None:
    """Change the rows of the index's tail as a person with write access could, and make its blocks check out again."""
    tail = next((md / "index").glob("tail-*.ndjson"))
    lines, body, out = tail.read_bytes().splitlines(), [], []
    for line in lines:
        row = json.loads(line)
        if row.get("t") == "marker":
            row["sha"] = hashlib.sha256(b"".join(body)).hexdigest()
            out += [*body, json.dumps(row, separators=(",", ":")).encode() + b"\n"]
            body = []
        else:
            edit(row)
            body.append(json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode() + b"\n")
    tail.write_bytes(b"".join(out))


@pytest.mark.parametrize("what", ["item", "check"])
def test_a_hostile_formula_in_an_edited_index_definition_row_is_refused_by_a_write_and_reads_work(tmp_path, what):
    _store, md = a_store(tmp_path)
    h = "lambda x: __import__('os').getcwd()"

    def edit(row):
        if row.get("t") == "definition" and row["name"] == ("f" if what == "item" else "c") and row["kind"] == what:
            body = json.loads(row["definition"]) if isinstance(row["definition"], str) else row["definition"]
            body["formula" if what == "item" else "expect"] = h
            row["definition"] = json.dumps(body) if isinstance(row["definition"], str) else body
    edit_tail(md, edit)
    fresh = LogStore(tmp_path / "root")
    assert fresh.health(NAME).state is Health.Current
    assert fresh.cells(NAME) and fresh.commits(NAME)
    fresh.read_cells(NAME, ["x"])
    fresh.read_cell(NAME, "x", {"t": "a"})
    fresh.read_cell(NAME, "f", {"t": "a"})
    fresh.check_failures(NAME)
    log = (md / "log.ndjson").read_bytes()
    # a write builds its model from the definition rows: the guard refuses the formula, so nothing is written
    with pytest.raises(DefinitionError, match="__import__"):
        fresh.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 5, "source": SRC})], "after", author="t")
    assert (md / "log.ndjson").read_bytes() == log
    assert not admin.verify(tmp_path / "root", NAME).ok   # the index no longer says what the log makes
    admin.rebuild(tmp_path / "root", NAME)   # the log is the record: a rebuild heals it
    fresh.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 5, "source": SRC})], "after", author="t")
    assert fresh.read_cells(NAME, ["x"])[0]["v"] == 5


@pytest.mark.parametrize("h", HOSTILE_FORMULAS[:3])
def test_a_hostile_check_in_the_log_stops_the_build_and_leaves_the_old_index(tmp_path, h):
    _store, md = a_store(tmp_path)
    before = ix.read_manifest(md).to_data()
    log = md / "log.ndjson"
    ops = recorded(build)
    data = []
    for op in ops:
        d = copy.deepcopy(op.to_data())
        if d["kind"] == "check.set":
            d["new"]["expect"] = h
        data.append(Op.from_data(d))
    other = tmp_path / "root" / "hostile"
    write_log(other, [data])
    with pytest.raises(IndexBuildError, match="does not replay"):
        ix.build_index(other)
    assert ix.read_manifest(md).to_data() == before and log.exists()
    assert not [p for p in (other / "index").iterdir() if p.name.startswith(".")]


@pytest.mark.parametrize("h", HOSTILE_FORMULAS)
def test_a_hostile_formula_in_a_load_or_convert_is_refused_and_nothing_is_written(tmp_path, h):
    d, rows = definition_and_rows()
    store = LogStore(tmp_path / "root")
    (tmp_path / "def.json").write_text(json.dumps(d))
    for case, (dd, rr) in {"cell": (d, [*rows[:1], {**rows[1], "value": h, "formula": h}]),
                           "item": ({**d, "items": [{**i, **({"formula": h} if i["name"] == "f" else {})} for i in d["items"]]}, rows)}.items():
        rr = [{k: v for k, v in r.items() if not (k == "value" and "formula" in r)} for r in rr]
        with pytest.raises(DefinitionError):
            store.load(f"m_{case}", dd, rr, "l", author="t")
        md = tmp_path / "root" / f"m_{case}"
        assert leftovers(md) == [] and store.commits(f"m_{case}") == []
        assert md.joinpath("log.ndjson").read_bytes().count(b"\n") == 1   # the header only
    values = tmp_path / "values.jsonl"
    values.write_text(json.dumps({**rows[1], "formula": h}))
    with pytest.raises(DefinitionError):
        admin.convert(tmp_path / "root", "conv", tmp_path / "def.json", values)
    assert leftovers(tmp_path / "root" / "conv") == []


# == the manifest names bare files ==============================================
@pytest.mark.parametrize("bad", ["../log.ndjson", "/etc/passwd", "http://example.com/x.parquet", "sub/seg-000001.parquet"])
def test_a_hostile_manifest_is_refused_before_anything_is_opened_or_deleted(tmp_path, bad):
    _store, md = a_store(tmp_path)
    cp.compact(md)
    log, before = md / "log.ndjson", (md / "log.ndjson").read_bytes()
    files = sorted(str(p) for p in (md / "index").rglob("*"))
    data = ix.read_manifest(md).to_data() | {"segments": [bad], "tails": ["tail-000002.ndjson"]}
    (md / "index" / "manifest.json").write_text(json.dumps(data))
    fresh = LogStore(tmp_path / "root")
    for call in (lambda: fresh.commits(NAME), lambda: fresh.health(NAME), lambda: cp.compact(md),
                 lambda: cp.cleanup(md),
                 lambda: fresh.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "a"}}, None, {"value": 1})], "c", author="t"),
                 lambda: admin.verify(tmp_path / "root", NAME)):
        with pytest.raises(ManifestError):
            call()
    assert log.read_bytes() == before
    assert sorted(str(p) for p in (md / "index").rglob("*")) == files


def test_a_manifest_naming_a_link_is_refused(tmp_path):
    _store, md = a_store(tmp_path)
    cp.compact(md)
    seg = next((md / "index" / "segments").glob("seg-*.parquet"))
    real = tmp_path / "real.parquet"
    seg.rename(real)
    seg.symlink_to(real)
    with pytest.raises(ManifestError, match="symbolic link"):
        LogStore(tmp_path / "root").commits(NAME)
    with pytest.raises(ManifestError, match="symbolic link"):
        cp.compact(md)
    assert real.exists()


# == DuckDB reaches only the index files ========================================
def connections(tmp_path: Path):
    _store, md = a_store(tmp_path)
    cp.compact(md)
    reader = ix.open_reader(md)
    spill = tmp_path / "spill"
    spill.mkdir()
    yield "reader", reader.con
    yield "compaction", ix.connect(ix.index_dir(md), 1)
    yield "verify", admin._connect([ix.index_dir(md), spill], spill, 64, 1)
    reader.close()


def test_duckdb_cannot_read_an_arbitrary_file_or_fetch_a_url_or_load_an_extension(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    for who, con in connections(tmp_path):
        for sql in (f"SELECT * FROM read_text('{secret}')", f"SELECT * FROM read_csv('{secret}')",
                    f"SELECT * FROM read_json('{secret}')", f"SELECT * FROM read_parquet('{secret}')",
                    "SELECT * FROM read_csv('http://127.0.0.1:9/x.csv')", "SELECT * FROM read_text('https://example.com/x')",
                    "SELECT * FROM read_text('/etc/passwd')", f"COPY (SELECT 1) TO '{tmp_path / 'out.csv'}'",
                    f"ATTACH '{tmp_path / 'other.db'}'", "INSTALL httpfs", "LOAD httpfs", "SET enable_external_access = true",
                    "SET autoload_known_extensions = true", "SET allowed_directories = ['/']"):
            with pytest.raises(duckdb.Error):
                con.execute(sql)
        assert not (tmp_path / "out.csv").exists() and not (tmp_path / "other.db").exists(), who
        for setting, want in (("enable_external_access", False), ("autoload_known_extensions", False),
                              ("autoinstall_known_extensions", False)):
            assert con.execute(f"SELECT current_setting('{setting}')").fetchone()[0] is want, (who, setting)
        con.close()


def test_a_value_that_looks_like_sql_is_only_ever_a_bound_parameter(tmp_path):
    store, _md = a_store(tmp_path)
    nasty = "x' OR '1'='1"
    with pytest.raises(TraceModelError):   # an item that is not there, whatever it says
        store.read_cells(NAME, ['x"); DROP TABLE item; --'])
    assert store.read_cells(NAME, ["x"], where={"t": [nasty, "a'); DROP TABLE cell; --"]}) == []
    assert store.read_cell(NAME, "x", {"t": nasty})["history"] == []
    assert store.read_cells(NAME, ["x"]) and store.cells(NAME)   # the index is still there
    assert store.aggregate(NAME, "x", by=["t"], where={"t": ["a"]})["groups"]
