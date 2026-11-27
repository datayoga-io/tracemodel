"""Bulk load: a load of any size is one commit, written as a stream, with memory bounded by a chunk (plan U15).

Each memory measurement runs in a fresh subprocess so its peak (VmHWM) is its own.
"""

import json
import random
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_index import from_the_model, index_values, same

import tracemodel as tm
from tracemodel.errors import DefinitionError
from tracemodel.log import Commit, LogError, LogFile, Ref, TornLog, _data, _line
from tracemodel.ops import Op
from tracemodel.store import commit as cm
from tracemodel.store import index as ix
from tracemodel.store import load as ld
from tracemodel.store.index import Health
from tracemodel.store.log_store import LogStore

MB = 1024 * 1024
NAME = "m"

# The memory children build the definition by hand: a `Model` of the full size would check every formula cell itself and
# its memory would be the caller's, not the load's.
CHILD = textwrap.dedent("""
    import json, sys, time
    import tracemodel as tm
    from tracemodel.store.log_store import LogStore

    root, nt, ns, second = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4] == "g"
    m = tm.Model()
    m.add_dimension("t", ["p0", "p1"])
    m.add_dimension("s", ["s0", "s1"])
    m.add_item("a", ("t", "s"))
    m.add_item("f", ("t", "s"), formula='lambda x: x["a"] * 2')
    if second:
        m.add_item("g", ("t", "s"), formula='lambda x: x["f"] + x["a"]')
    m.add_check("f_positive", 'lambda x: x["f"] > 0', coords={"t": "p0", "s": "s0"})
    definition = m.to_dict()
    definition["dimensions"][0]["coords"] = [f"p{i}" for i in range(nt)]
    definition["dimensions"][1]["coords"] = [f"s{i}" for i in range(ns)]

    def rows():
        for i in range(nt):
            for j in range(ns):
                yield {"line_item": "a", "coords": {"t": f"p{i}", "s": f"s{j}"}, "value": float(i + j + 1), "source": {"d": "load"}}

    store = LogStore(root)
    started = time.time()
    n = store.import_model("big", definition, rows())
    took = time.time() - started
    peak = int(next(l for l in open("/proc/self/status") if l.startswith("VmHWM")).split()[1]) * 1024
    print(json.dumps({"cells": n, "peak": peak, "seconds": took}))
""")


def run_load(root: Path, nt: int, ns: int, second: bool = True) -> dict:
    """Load nt x ns cells in a fresh process; its peak resident memory in bytes (VmHWM: ru_maxrss would carry the parent's)."""
    out = subprocess.run([sys.executable, "-c", CHILD, str(root), str(nt), str(ns), "g" if second else "-"],
                         capture_output=True, text=True, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_peak_memory_of_a_load_does_not_grow_with_its_size(tmp_path):
    small = run_load(tmp_path / "n", 200, 200)     # N = 40,000 cells entered and 80,000 calculated: chunks are full
    big = run_load(tmp_path / "n4", 400, 400)      # 4N
    assert small["cells"] == 40_000 and big["cells"] == 160_000
    print(f"peak: N {small['peak'] / MB:.0f} MB in {small['seconds']:.1f}s, 4N {big['peak'] / MB:.0f} MB in {big['seconds']:.1f}s")
    assert big["peak"] < 1.5 * small["peak"] + 30 * MB


def test_a_hundred_thousand_cells_load_in_bounded_memory(tmp_path):
    got = run_load(tmp_path / "x", 250, 400, second=False)   # 100,000 entered, 100,000 calculated (it was 17 s and 724 MB)
    print(f"100,000 cells: {got['seconds']:.1f}s, peak {got['peak'] / MB:.0f} MB")
    assert got["cells"] == 100_000
    assert got["peak"] < 450 * MB


# == a small model to load =====================================================
TS, SS = ["Q1", "Q2", "Q3", "Q4"], ["A", "B", "C"]


def a_model(rng: random.Random) -> tm.Model:
    m = tm.Model()
    m.add_dimension("t", TS, "periods", {"kind": "quarter"})
    m.add_dimension("s", SS)
    m.add_item("x", ("t", "s"))
    m.add_item("y", ("t", "s"))
    with m.transaction():   # g reads f, which is added after it: the load calculates f first
        m.add_item("g", ("t", "s"), formula='lambda x: x["f"] * 2')
        m.add_item("f", ("t", "s"), formula='lambda x: x["x"] + x["y"]')
    m.add_item("inv", ("t", "s"), formula='lambda x: 1 / x["x"]')
    m.add_item("h", ("t",), formula='lambda x: x["f"].sel(s="A") + x["f"].sel(s="B")')
    m.add_item("p", ("t", "s"), formula='lambda x: x["x"].lag("t")')
    m.add_item("five", (), formula="lambda x: 5")
    m.add_item("tot", (), formula='lambda x: x["h"].sel(t="Q1") + x["h"].sel(t="Q2") + x["five"]')
    m.add_check("f_small", 'lambda x: x["f"] < 30', coords={"t": "Q2", "s": "B"})
    m.add_check("h_positive", 'lambda x: x["h"] > 0', coords={"t": "Q1"})
    m.add_check("inv_ok", 'lambda x: x["inv"] < 0.9', coords={"t": "Q1", "s": "A"})
    for t in TS:
        for s in SS:
            for item in ("x", "y"):
                roll = rng.random()
                if roll < 0.75:
                    m.set_value(item, {"t": t, "s": s}, rng.choice([0, 1, 2, 5, 9, 20]), {"doc": "load", "n": rng.randint(1, 9)})
                elif roll < 0.82:
                    m.set_value(item, {"t": t, "s": s}, tm.NIL, {"doc": "nil"})
    m.set_value("f", {"t": "Q1", "s": "A"}, 100, {"doc": "override"})
    m.set_value("y", {"t": "Q2", "s": "B"}, tm.Formula('lambda x: x["x"] * 3'), {"doc": "cell formula"})
    return m


def jsonl(m: tm.Model, path: Path) -> list[dict]:
    m.to_jsonl(path)
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def sample(tmp_path: Path, seed: int = 0) -> tuple[tm.Model, dict, list[dict]]:
    m = a_model(random.Random(seed))
    return m, m.to_dict(), jsonl(m, tmp_path / "values.jsonl")


def model_dir(tmp_path: Path) -> Path:
    return tmp_path / "root" / NAME


def rows_of(md: Path) -> set[str]:
    """Every derived row of the index, as comparable text (what the readers see, whatever the block structure)."""
    json_columns = {c for c, t in ix.COLUMN_TYPES.items() if t == "JSON"}
    with ix.open_reader(md) as rd:
        cur = rd.con.execute("SELECT * FROM rows_all")
        names = [d[0] for d in cur.description]
        out = set()
        for r in cur.fetchall():
            row = {k: (json.loads(v) if k in json_columns and isinstance(v, str) else v)
                   for k, v in zip(names, r, strict=True) if v is not None}
            out.add(json.dumps(row, sort_keys=True))
        return out


def rebuilt(md: Path, tmp_path: Path) -> Path:
    """A copy of the model with its index built again from its log."""
    copy = tmp_path / "copy"
    shutil.copytree(md, copy, ignore=shutil.ignore_patterns(".load-*"))
    ix.build_index(copy)
    return copy


def records(md: Path):
    return LogFile(md / "log.ndjson", md / "lock").read()


# == one commit ================================================================
def test_a_load_is_one_commit_whose_commit_line_is_small(tmp_path):
    _, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    info = store.load(NAME, d, rows, "Load the sample", author="t")
    recs = records(model_dir(tmp_path))
    commits = [r for r in recs if isinstance(r, Commit)]
    refs = [r for r in recs if isinstance(r, Ref)]
    defined = len(d["dimensions"]) + len(d["items"]) + len(d["checks"])
    assert len(commits) == 1 and len(refs) == 1
    assert commits[0].count == defined + len(rows) == info.changes and info.cells == len(rows)
    assert commits[0].message == "Load the sample" and commits[0].author == "t"
    assert len(_line(_data(commits[0]))) < 400
    ops = [r.op for r in recs if r.kind == "change"]
    assert [o.kind.split(".")[0] for o in ops[:defined]] == ["dimension"] * len(d["dimensions"]) + ["item"] * len(d["items"]) + ["check"] * len(d["checks"])
    assert all(o.kind == "value.set" for o in ops[defined:])   # the definition first, then the values


def test_the_commit_message_is_the_message_else_the_last_of_commits_else_load_name(tmp_path):
    _, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    store.import_model("a", d, rows)
    store.import_model("b", d, rows, title="B", commits=["first", "second"])
    store.load("c", d, rows, "said", author="t")
    assert [m for _, m in store.commits("a")] == ["Load a"]
    assert [m for _, m in store.commits("b")] == ["second"]
    assert [m for _, m in store.commits("c")] == ["said"]


def test_the_tail_a_load_leaves_is_compacted_before_it_returns(tmp_path):
    """A reader holds a tail in memory, so a load turns its tail into segments, whatever its size."""
    _, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    store.load(NAME, d, rows, "Load", author="t")
    manifest = ix.read_manifest(model_dir(tmp_path))
    assert manifest.segments and len(manifest.tails) == 1       # the load's tail became segments; an empty tail is left
    assert ix.check_health(model_dir(tmp_path)).state is Health.Current
    assert len(store.read_cells(NAME, [i["name"] for i in d["items"]])) >= len(rows)


def test_import_model_returns_the_number_of_cells(tmp_path):
    _, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    assert store.import_model(NAME, d, iter(rows)) == len(rows)   # rows may be any iterable
    assert isinstance(store, tm.store.Store)


# == equivalence with Repo and with build_index ================================
@pytest.mark.parametrize("seed", range(5))
def test_the_log_replays_in_a_repo_and_the_index_equals_a_build(tmp_path, seed):
    m, d, rows = sample(tmp_path, seed)
    store = LogStore(tmp_path / "root")
    store.load(NAME, d, rows, "load", author="t")
    md = model_dir(tmp_path)
    repo = tm.Repo.open(md, author="x")   # the chain verifies: every id is what its contents make
    assert repo.model.to_dict() == m.to_dict()
    assert ix.check_health(md).state is Health.Current
    with ix.open_reader(md) as rd:
        assert same(index_values(rd, repo.head), from_the_model(repo.model)), seed
        assert same(index_values(rd, repo.head), from_the_model(m)), seed
    assert rows_of(md) == rows_of(rebuilt(md, tmp_path)), seed
    # and the reads agree with the model itself
    got = {(c["item"], tuple(sorted(c["coords"].items()))): c.get("v") for c in store.read_cells(NAME, list(m.items))}
    for (item, key), (state, value) in from_the_model(m).items():
        coords = tuple(sorted(zip(m.items[item].dims, json.loads(key), strict=True)))
        if state == "value":
            assert abs(got[(item, coords)] - value) < 1e-9, (seed, item, coords)


def test_a_load_with_a_circular_formula_or_a_duplicate_cell_or_a_bad_row_writes_nothing(tmp_path):
    _, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    store.create(NAME)
    before = (model_dir(tmp_path) / "log.ndjson").read_bytes()
    bad = [
        (d, [*rows, rows[0]], "more than once"),
        (d, [*rows, {"line_item": "nope", "coords": {}, "value": 1}], "nope"),
        (d, [*rows, {"line_item": "x", "coords": {"t": "Q1", "s": "Z"}, "value": 1}], "Z"),
        (d, [*rows, {"line_item": "x", "coords": {"t": "Q1", "s": "A"}}], "row"),
        (d, [{"line_item": "x", "coords": {"t": "Q1", "s": "A"}, "value": "text"}], "x"),
        ({**d, "format": "other"}, rows, "format"),
    ]
    for definition, rs, why in bad:
        with pytest.raises((DefinitionError, ValueError, tm.errors.TraceModelError), match=why):
            store.load(NAME, definition, rs, "load", author="t")
    cyc = tm.Model()
    cyc.add_dimension("t", ["a", "b"])
    cyc.add_item("u", ("t",))
    cyc.add_item("v", ("t",))
    with pytest.raises(DefinitionError, match="circular"):
        store.load(NAME, cyc.to_dict(), [{"line_item": "u", "coords": {"t": "a"}, "formula": {"python": 'lambda x: x["u"].sel(t="b")'}},
                                         {"line_item": "u", "coords": {"t": "b"}, "formula": {"python": 'lambda x: x["u"].sel(t="a")'}}],
                         "load", author="t")
    assert (model_dir(tmp_path) / "log.ndjson").read_bytes() == before
    assert not list(model_dir(tmp_path).glob(".load-*"))
    store.load(NAME, d, rows, "load", author="t")   # and the model is as good as new


def test_a_load_into_a_model_that_has_a_definition_is_refused_and_says_so(tmp_path):
    _, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    store.load(NAME, d, rows, "load", author="t")
    before = (model_dir(tmp_path) / "log.ndjson").read_bytes()
    with pytest.raises(LogError, match="empty model"):
        store.load(NAME, d, rows, "again", author="t")
    with pytest.raises(LogError, match="not supported yet"):
        store.import_model(NAME, d, rows)
    assert (model_dir(tmp_path) / "log.ndjson").read_bytes() == before
    assert len(store.commits(NAME)) == 1


def test_a_model_made_by_commits_is_not_empty_for_a_load(tmp_path):
    _, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    store.create(NAME)
    store.commit(NAME, [Op("dimension.add", "z", None, {"name": "z", "coords": ["a"]})], "define", author="t")
    with pytest.raises(LogError, match="1 dimensions"):
        store.load(NAME, d, rows, "load", author="t")


# == readers and the lock ======================================================
def test_a_reader_sees_nothing_of_a_load_until_it_is_published_and_the_lock_is_held_briefly(tmp_path, monkeypatch):
    _, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    store.create(NAME)
    md = model_dir(tmp_path)
    seen: dict[str, object] = {}

    def look(step: str) -> None:
        if step == "staged":   # everything is derived and staged; the log and the index are untouched
            seen["staged"] = (store.health(NAME).state, store.commits(NAME), store.definition(NAME)["items"],
                              sorted(p.name for p in (md / "index").iterdir() if p.name.startswith("tail")))
            seen["sweep"] = ld.sweep(md)   # a live load's directory is left alone
            seen["dirs"] = [p.name for p in md.glob(".load-*")]
            seen["mode"] = (md / seen["dirs"][0]).stat().st_mode & 0o777   # type: ignore[index]
            seen["files"] = {p.name: p.stat().st_mode & 0o777 for p in (md / seen["dirs"][0]).iterdir() if p.is_file()}
        elif step == "log_appended":   # the log has the commit and the index does not: behind, and the old state reads
            seen["appended"] = (store.health(NAME).state, store.commits(NAME), store.definition(NAME)["items"])

    monkeypatch.setattr(ld, "_hook", look)
    store.load(NAME, d, rows, "load", author="t")
    state, commits, items, tails = seen["staged"]   # type: ignore[misc]
    assert state is Health.Current and commits == [] and items == [] and tails == ["tail-000001.ndjson"]
    assert seen["sweep"] == [] and len(seen["dirs"]) == 1   # type: ignore[arg-type]
    staged_files = seen["files"]   # type: ignore[assignment]
    assert seen["mode"] == 0o700 and staged_files["log.0.stage"] == staged_files["tail.stage"] == 0o600
    state, commits, items = seen["appended"]   # type: ignore[misc]
    assert state is Health.Behind and commits == [] and items == []
    assert ix.check_health(md).state is Health.Current
    assert len(store.commits(NAME)) == 1 and not list(md.glob(".load-*"))


# == another process appends between staging and the lock =======================
APPENDER = textwrap.dedent("""
    import sys
    from tracemodel.ops import Op
    from tracemodel.store.log_store import LogStore

    store = LogStore(sys.argv[1])   # a commit that adds a dimension and removes it again: the model is empty after it
    store.commit("m", [Op("dimension.add", "z", None, {"name": "z", "coords": ["a"]}),
                       Op("dimension.remove", "z", {"name": "z", "coords": ["a"]}, None)], "touch", author="other")
""")


def test_another_process_appending_between_staging_and_the_lock_makes_the_load_stage_again(tmp_path, monkeypatch):
    m, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    store.create(NAME)
    steps: list[str] = []

    def hook(step: str) -> None:
        steps.append(step)
        if step == "staged" and steps.count("staged") == 1:
            subprocess.run([sys.executable, "-c", APPENDER, str(tmp_path / "root")], check=True)

    monkeypatch.setattr(ld, "_hook", hook)
    store.load(NAME, d, rows, "load", author="t")
    assert steps.count("staged") == 2   # the first staging was discarded
    md = model_dir(tmp_path)
    recs = records(md)
    commits = [r for r in recs if isinstance(r, Commit)]
    assert [c.message for c in commits] == ["touch", "load"] and commits[1].parent == commits[0].id
    repo = tm.Repo.open(md, author="x")   # both chains are valid
    assert repo.model.to_dict() == m.to_dict()
    assert ix.check_health(md).state is Health.Current
    with ix.open_reader(md) as rd:
        assert same(index_values(rd, repo.head), from_the_model(m))
    assert rows_of(md) == rows_of(rebuilt(md, tmp_path))


# == crashes ===================================================================
CRASH = textwrap.dedent("""
    import json, os, signal, sys
    from tracemodel.log import LogFile
    from tracemodel.store import load as ld
    from tracemodel.store.log_store import LogStore

    root, where, data = sys.argv[1], sys.argv[2], json.load(open(sys.argv[3]))

    def die(*_):
        os.kill(os.getpid(), signal.SIGKILL)

    if where == "mid_append":   # the first half of the staged log is copied, and then the process dies
        def append_file(self, source, *, held, chunk=1 << 20):
            staged = open(source, "rb").read()
            with open(self.path, "ab") as out:
                out.write(staged[: len(staged) // 2])
            die()
        LogFile.append_file = append_file
    else:
        ld._hook = lambda step: die() if step == where else None
    LogStore(root).load("m", data["definition"], data["rows"], "load", author="t")
""")


def crash(tmp_path: Path, where: str, d: dict, rows: list[dict]) -> None:
    (tmp_path / "data.json").write_text(json.dumps({"definition": d, "rows": rows}))
    done = subprocess.run([sys.executable, "-c", CRASH, str(tmp_path / "root"), where, str(tmp_path / "data.json")], check=False)
    assert done.returncode == -9   # killed


def test_a_process_killed_while_staging_leaves_the_log_alone_and_the_next_open_removes_its_files(tmp_path):
    _, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    store.create(NAME)
    md = model_dir(tmp_path)
    log_before = (md / "log.ndjson").read_bytes()
    manifest_before = (md / "index" / "manifest.json").read_bytes()
    crash(tmp_path, "staged", d, rows)
    assert (md / "log.ndjson").read_bytes() == log_before and (md / "index" / "manifest.json").read_bytes() == manifest_before
    left = list(md.glob(".load-*"))
    assert len(left) == 1 and (left[0] / "log.0.stage").stat().st_size > 0   # the dead load's staged files
    assert LogStore(tmp_path / "root").commits(NAME) == []   # the next open
    assert not list(md.glob(".load-*"))
    LogStore(tmp_path / "root").load(NAME, d, rows, "load", author="t")   # and a load goes through
    assert len(store.commits(NAME)) == 1


def test_a_process_killed_mid_append_leaves_changes_with_no_commit_that_recovery_drops(tmp_path):
    m, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    store.create(NAME)
    md = model_dir(tmp_path)
    log_before = (md / "log.ndjson").read_bytes()
    crash(tmp_path, "mid_append", d, rows)
    log = (md / "log.ndjson").read_bytes()
    assert log.startswith(log_before) and len(log) > len(log_before)   # trailing changes, and no commit
    with pytest.raises(TornLog):
        LogFile(md / "log.ndjson", md / "lock").read()
    assert LogStore(tmp_path / "root").commits(NAME) == [] and ix.check_health(md).state is Health.Current
    LogStore(tmp_path / "root").load(NAME, d, rows, "load", author="t")   # the writer drops them under the lock
    recs = records(md)
    assert sum(isinstance(r, Commit) for r in recs) == 1
    assert sum(r.kind == "change" for r in recs) == len(d["dimensions"]) + len(d["items"]) + len(d["checks"]) + len(rows)
    assert tm.Repo.open(md, author="x").model.to_dict() == m.to_dict()


@pytest.mark.parametrize("how", ["repair", "next writer"])
def test_a_process_killed_after_the_log_append_leaves_the_index_behind_until_repaired(tmp_path, monkeypatch, how):
    m, d, rows = sample(tmp_path)
    store = LogStore(tmp_path / "root")
    store.create(NAME)
    md = model_dir(tmp_path)
    crash(tmp_path, "log_appended", d, rows)
    assert sum(isinstance(r, Commit) for r in records(md)) == 1   # the commit is in the log
    report = store.health(NAME)
    assert report.state is Health.Behind
    assert store.commits(NAME) == [] and store.definition(NAME)["items"] == [] and store.cells(NAME) == []   # the previous state
    with pytest.raises(ix.IndexBehind):
        store.definition(NAME, on_behind="raise")

    derive = cm._derive

    def general(*a, **k):
        if k.get("one_block"):   # a commit's own rows, which the next writer makes
            return derive(*a, **k)
        raise AssertionError("the load's commit is derived a chunk at a time, not by `_derive`, which holds it whole")

    monkeypatch.setattr(cm, "_derive", general)
    if how == "repair":
        assert cm.Writer(md).repair() is True
    else:
        store.commit(NAME, [Op("value.set", {"item": "x", "coords": {"t": "Q1", "s": "A"}}, None, {"value": 7, "source": None})],
                     "after", author="t")
    assert ix.check_health(md).state is Health.Current
    commits = store.commits(NAME)
    assert len(commits) == (1 if how == "repair" else 2)
    repo = tm.Repo.open(md, author="x")
    with ix.open_reader(md) as rd:
        assert same(index_values(rd, repo.head), from_the_model(repo.model))
    if how == "repair":
        assert same_rows(md, tmp_path)
        assert repo.model.to_dict() == m.to_dict()


def same_rows(md: Path, tmp_path: Path) -> bool:
    return rows_of(md) == rows_of(rebuilt(md, tmp_path))
