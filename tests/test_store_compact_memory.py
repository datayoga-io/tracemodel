"""Compaction and merge take memory bounded by a budget, not by the tail, the segments or their number (plan KTD7, U5).

Each measurement runs in a fresh subprocess so its peak (VmHWM, not ru_maxrss, which a child inherits from its parent)
is its own. A compaction of 4N rows must not need much more memory than one of N.
"""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_compact import add_commit, rows_of, start
from test_store_index import random_history
from test_store_load import run_load

from tracemodel.store import compact as cp
from tracemodel.store import index as ix
from tracemodel.store.log_store import model_dir

MB = 1024 * 1024
N = 60_000
BUDGET_MB = 96     # the memory budget of these tests: small, so it binds at N rows already
BLOCK = 20_000

CHILD = textwrap.dedent("""
    import sys
    from tracemodel.store import compact
    r = compact.compact(sys.argv[1])
    # VmHWM, not ru_maxrss: a child's ru_maxrss starts from its parent's peak at fork
    print(next(l for l in open("/proc/self/status") if l.startswith("VmHWM")).split()[1])
""")


def peak_of_compaction(model_dir: Path) -> int:
    out = subprocess.run([sys.executable, "-c", CHILD, str(model_dir)], capture_output=True, text=True, check=True)
    return int(out.stdout.strip().splitlines()[-1]) * 1024


def fill_tail(model_dir: Path, rows: int, first: int = 0, block: int = BLOCK) -> None:
    """Append `rows` cell rows, in blocks, to the current tail (keys spread so the order is not the order of writing)."""
    m = ix.read_manifest(model_dir)
    idx = ix.index_dir(model_dir)
    scan = ix.scan_tails([idx / n for n in m.tails])
    done = 0
    with ix.TailWriter(idx / m.tails[-1], max(scan.valid_seq, m.last_seq)) as w:
        while done < rows:
            n = min(block, rows - done)
            body = [{"t": "cell", "item": f"i{k % 40}", "key": f'["p{(k * 7919) % 1_000_003:07d}"]', "value": k,
                     "source": {"file": f"file-{k % 97}.csv", "row": k}, "commit": "c1", "cleared": False}
                    for k in range(first + done, first + done + n)]
            w.append_block(body, (first + done + n) * 100, "c1", f"r{first + done + n}")
            done += n


def model_with_tail(model_dir: Path, rows: int, **config: int) -> Path:
    start(model_dir, compact_memory_mb=BUDGET_MB, **config)
    fill_tail(model_dir, rows)
    return model_dir


def model_with_segments(model_dir: Path, rows: int, count: int) -> Path:
    """`count` segments of `rows / count` rows each, then a threshold of 2 so the next compaction merges."""
    start(model_dir, compact_memory_mb=BUDGET_MB, merge_after_segments=10**6)
    each = rows // count
    for i in range(count):
        fill_tail(model_dir, each, first=i * each)
        assert cp.compact(model_dir).segment
    assert len(ix.read_manifest(model_dir).segments) == count
    cp.set_config(model_dir, merge_after_segments=2)
    return model_dir


def assert_bounded(small: int, big: int, what: str) -> None:
    print(f"{what}: N {small / MB:.0f} MB, 4N {big / MB:.0f} MB")
    assert big < 1.5 * small + 30 * MB, f"{what}: N peaked at {small / MB:.0f} MB, 4N at {big / MB:.0f} MB"


def test_compacting_a_tail_takes_memory_that_does_not_grow_with_the_tail(tmp_path):
    small = peak_of_compaction(model_with_tail(tmp_path / "n", N))
    big = peak_of_compaction(model_with_tail(tmp_path / "n4", 4 * N))
    assert ix.read_manifest(tmp_path / "n4").segments and not ix.read_manifest(tmp_path / "n4").tails[1:]
    assert_bounded(small, big, "tail")


def test_merging_segments_takes_memory_that_does_not_grow_with_the_segments(tmp_path):
    small = peak_of_compaction(model_with_segments(tmp_path / "n", N, 12))
    big = peak_of_compaction(model_with_segments(tmp_path / "n4", 4 * N, 12))
    assert 1 < len(ix.read_manifest(tmp_path / "n4").segments) < 12   # merged, as far as the budget lets one merge go
    assert_bounded(small, big, "merge")


def test_compacting_right_after_a_bulk_load_takes_memory_that_does_not_grow_with_the_load(tmp_path):
    peaks = []
    for name, (nt, ns) in {"n": (100, 100), "n4": (200, 200)}.items():
        run_load(tmp_path / name, nt, ns)
        path = model_dir(tmp_path / name, "big")
        cp.set_config(path, compact_memory_mb=BUDGET_MB)
        peaks.append(peak_of_compaction(path))
        assert ix.read_manifest(path).segments
    assert_bounded(peaks[0], peaks[1], "after a load")


# == tiers: a bounded group at a time ==========================================
def spy_merges(monkeypatch) -> list[int]:
    """The number of segments each merge reads at once."""
    seen: list[int] = []
    real = cp._from_segments

    def spy(paths):
        seen.append(len(paths))
        return real(paths)

    monkeypatch.setattr(cp, "_from_segments", spy)
    return seen


def test_a_merge_takes_a_bounded_group_and_every_row_survives(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "GRACE", 0.0)
    start(tmp_path, merge_after_segments=10**6)
    for k in range(1, 31):
        add_commit(tmp_path, k)
        cp.compact(tmp_path)
    assert len(ix.read_manifest(tmp_path).segments) == 30
    before = rows_of(tmp_path)
    cp.set_config(tmp_path, merge_after_segments=4)
    seen = spy_merges(monkeypatch)
    assert cp.compact(tmp_path).merged
    assert seen and max(seen) < 30   # never all of them at once
    assert len(ix.read_manifest(tmp_path).segments) <= 4   # repeated merges converge
    assert rows_of(tmp_path) == before


def test_merges_reduce_the_count_over_repeated_compactions(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "GRACE", 0.0)
    monkeypatch.setattr(cp, "MERGE_FANOUT", 3)
    start(tmp_path, merge_after_segments=10**6)
    for k in range(1, 21):
        add_commit(tmp_path, k)
        cp.compact(tmp_path)
    before = rows_of(tmp_path)
    cp.set_config(tmp_path, merge_after_segments=5)
    seen = spy_merges(monkeypatch)
    counts = [20]
    for _ in range(30):
        cp.compact(tmp_path)
        counts.append(len(ix.read_manifest(tmp_path).segments))
        if counts[-1] <= 5:
            break
    assert counts[-1] <= 5 and counts == sorted(counts, reverse=True) and counts[1] < counts[0]
    assert max(seen) <= 3
    assert rows_of(tmp_path) == before


def test_a_build_that_leaves_too_many_segments_converges(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "GRACE", 0.0)
    start(tmp_path, merge_after_segments=10**6)
    for k in range(1, 13):
        add_commit(tmp_path, k)
        cp.compact(tmp_path)
    before = rows_of(tmp_path)
    cp.set_config(tmp_path, merge_after_segments=3)
    for _ in range(10):
        if len(ix.read_manifest(tmp_path).segments) <= 3:
            break
        cp.compact(tmp_path)
    assert len(ix.read_manifest(tmp_path).segments) <= 3
    assert rows_of(tmp_path) == before


def test_a_tail_too_big_for_one_segment_becomes_several_sorted_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "GRACE", 0.0)
    monkeypatch.setattr(cp, "_slice_bytes", lambda config: 5_000)
    start(tmp_path, merge_after_segments=10**6)
    for k in range(1, 41):
        add_commit(tmp_path, k)
    before = rows_of(tmp_path)
    assert cp.compact(tmp_path).ran
    m = ix.read_manifest(tmp_path)
    assert len(m.segments) > 1 and ix.scan_tails([ix.index_dir(tmp_path) / t for t in m.tails]).blocks == 0
    assert rows_of(tmp_path) == before


def test_the_tail_helpers_summarise_blocks_without_holding_rows(tmp_path):
    start(tmp_path)
    for k in range(1, 4):
        add_commit(tmp_path, k)
    path = ix.index_dir(tmp_path) / "tail-000001.ndjson"
    with open(path, "ab") as f:
        f.write(b'{"t":"cell","b":4,"item":"x"')   # a block cut short: no marker, ignored
    scan = ix.scan_tails([path])
    assert scan.blocks == 3 and scan.valid_seq == 3 and [s.seq for s in scan.spans] == [1, 2, 3]
    assert all(s.rows == 7 for s in scan.spans)
    assert scan.spans[1].start == scan.spans[0].end + len(path.read_bytes().splitlines()[7]) + 1


def test_a_build_merges_as_it_goes_and_what_is_left_converges(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "GRACE", 0.0)
    random_history(tmp_path / "plain", 40)
    random_history(tmp_path / "built", 40)
    ix.build_index(tmp_path / "plain")
    ix.build_index(tmp_path / "built", config={"compact_after_commits": 1, "compact_after_bytes": 10**9,
                                               "merge_after_segments": 3})   # no staging override of the threshold
    assert ix.read_manifest(tmp_path / "built").config["merge_after_segments"] == 3
    for _ in range(10):
        if len(ix.read_manifest(tmp_path / "built").segments) <= 3:
            break
        cp.compact(tmp_path / "built")
    assert len(ix.read_manifest(tmp_path / "built").segments) <= 3
    assert rows_of(tmp_path / "built") == rows_of(tmp_path / "plain")
