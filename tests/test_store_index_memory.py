"""Building an index from a log takes memory bounded by a commit, not by the log (plan R2/R10, KTD5, U4).

Each build runs in a fresh subprocess so its peak RSS is its own. A log of 4N commits must not need much more memory
than one of N, and a build in small blocks (state read back from the index on disk) must write the rows a build in one
block (state in memory) writes.
"""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

import tracemodel as tm
from tracemodel.log import ROOT, LogFile, make_change, make_commit, make_ref
from tracemodel.ops import Op
from tracemodel.store import index as ix
from tracemodel.store.index import Health

N = 2000
CELLS = 40         # cells in the model; each commit enters 20 of them
MB = 1024 * 1024


def define(m: tm.Model) -> None:
    m.add_dimension("t", [f"p{i}" for i in range(CELLS)])
    m.add_item("a", ("t",))
    m.add_item("f", ("t",), formula='lambda x: x["a"] * 2')
    m.add_item("total", (), formula='lambda x: x["f"].sel(t="p0") + x["f"].sel(t="p1")')


def write_commits(model_dir: Path, commits: int) -> None:
    """A log of `commits` commits straight to the file, a few cells each (a formula reads them), a ref move per commit."""
    model_dir.mkdir(parents=True, exist_ok=True)
    m = tm.Model()
    with m.recording() as defined:
        define(m)
    log = LogFile(model_dir / "log.ndjson", model_dir / "lock")
    last_change, parent, last_ref, out = ROOT, ROOT, ROOT, []
    for i in range(commits):
        ops = list(defined) if i == 0 else [
            Op("value.set", {"item": "a", "coords": {"t": f"p{(i * 7 + j) % CELLS}"}}, None, {"value": float(i * 10 + j), "source": None})
            for j in range(20)]
        for op in ops:
            ch = make_change(last_change, op)
            out.append(ch)
            last_change = ch.id
        at = "2026-01-01T00:00:00+00:00"
        c = make_commit(parent, "a", at, f"c{i}", len(ops), last_change)
        r = make_ref(last_ref, "main", parent, c.id, "a", at)
        out += [c, r]
        parent, last_ref = c.id, r.id
        if len(out) > 20_000:
            log.append(out)
            out = []
    log.append(out)


CHILD = textwrap.dedent("""
    import sys
    from tracemodel.store import index as ix
    ix.build_index(sys.argv[1])
    # VmHWM, not ru_maxrss: a child's ru_maxrss starts from its parent's peak at fork
    print(next(l for l in open("/proc/self/status") if l.startswith("VmHWM")).split()[1])
""")


def peak_rss_of_build(model_dir: Path) -> int:
    """Peak resident memory, in bytes, of a fresh process that builds the model's index."""
    out = subprocess.run([sys.executable, "-c", CHILD, str(model_dir)], capture_output=True, text=True, check=True)
    return int(out.stdout.strip().splitlines()[-1]) * 1024   # Linux reports kilobytes


def test_peak_memory_of_a_build_does_not_grow_with_the_log(tmp_path):
    write_commits(tmp_path / "n", N)
    write_commits(tmp_path / "n4", 4 * N)
    small, large = peak_rss_of_build(tmp_path / "n"), peak_rss_of_build(tmp_path / "n4")
    assert ix.check_health(tmp_path / "n4").state is Health.Current
    assert large < 1.5 * small + 15 * MB, f"{N} commits peaked at {small / MB:.0f} MB, {4 * N} at {large / MB:.0f} MB"


def rows(model_dir: Path) -> dict[str, list]:
    with ix.open_reader(model_dir) as rd:
        return {t: sorted(map(repr, rd.con.execute(f'SELECT * FROM "{t}"').fetchall())) for t in ix.TABLES}


def test_a_build_in_small_blocks_writes_the_rows_of_one_in_memory(tmp_path, monkeypatch):
    for name in ("whole", "blocks"):
        write_commits(tmp_path / name, 40)
    ix.build_index(tmp_path / "whole")
    monkeypatch.setattr(ix, "BLOCK_COMMITS", 3)
    monkeypatch.setattr(ix, "BUILD_REBASE_COMMITS", 6)   # state is read back from the index every 6 commits
    monkeypatch.setattr(ix, "BUILD_CHUNK_BYTES", 2000)   # a chunk of a few records: chunks end inside and between commits
    ix.build_index(tmp_path / "blocks", config={"compact_after_commits": 5, "compact_after_bytes": 10**9,
                                                "merge_after_segments": 2})
    assert ix.check_health(tmp_path / "blocks").state is Health.Current
    assert len(ix.read_manifest(tmp_path / "blocks").segments) >= 1   # it was compacted on the way
    assert rows(tmp_path / "blocks") == rows(tmp_path / "whole")
    assert json.dumps(ix.read_manifest(tmp_path / "blocks").branches) == json.dumps(ix.read_manifest(tmp_path / "whole").branches)
