"""Time LogStore reads on a synthetic store: one cell, a page, an item aggregate, and a long ancestry.

Usage: uv run --extra duckdb python scripts/bench_log_store.py [--versions 10000000] [--commits 100000]

The store is a small real model (a log and an index that is current) plus one synthetic Parquet segment that holds
`--versions` versions of the cells of one item, spread over `--commits` commits in one line of history, sorted as a
compaction sorts them. Data is made up: accounts a0000.., periods p000.., values from a formula.
"""

from __future__ import annotations

import argparse
import os
import shutil
import statistics
import tempfile
import time
from pathlib import Path

import duckdb

import tracemodel as tm
from tracemodel.store import index as ix
from tracemodel.store.log_store import LogStore

ACCOUNTS, PERIODS = 1000, 100   # 100,000 cells of the item `amount`


def real_part(model_dir: Path) -> str:
    """A small real model: its log and a current index. Returns the head commit."""
    repo = tm.Repo.open(model_dir, author="bench")
    m = repo.model
    m.add_dimension("acct", [f"a{i:04d}" for i in range(ACCOUNTS)])
    m.add_dimension("period", [f"p{i:03d}" for i in range(PERIODS)])
    m.add_item("amount", ("acct", "period"))
    m.set_value("amount", {"acct": "a0000", "period": "p000"}, 1.0)
    repo.commit("seed")
    ix.build_index(model_dir)
    return repo.head


def synthetic_segment(model_dir: Path, parent: str, versions: int, commits: int) -> None:
    """Add a sorted segment: `commits` commits after `parent`, `versions` cell versions in all, and a ref to the last."""
    per = max(1, versions // commits)
    cells = ACCOUNTS * PERIODS
    con = duckdb.connect()
    con.execute("SET preserve_insertion_order = false")

    def pick(table: str, **exprs: str) -> str:
        cols = ", ".join(f"{exprs.get(c, 'NULL')}::{ix.column_type(c)} AS \"{c}\"" for c in ix.COLUMNS)
        return f"SELECT '{table}' AS t, {cols}"

    cid = "printf('%032x', c)"
    parts = [
        pick("commit", id=cid, ordinal="1000 + c", parent=f"CASE WHEN c = 1 THEN '{parent}' ELSE printf('%032x', c - 1) END",
             depth="1 + c", author="'bench'", at="'2026-01-01T00:00:00+00:00'", message="'commit ' || c",
             count=str(per), last=cid) + f" FROM range(1, {commits + 1}) AS r(c)",
        pick("ref_move", id="'ref-last'", ordinal="1000000000", name="'main'", expected="NULL",
             target=f"printf('%032x', {commits})", author="'bench'", at="'2026-01-01T00:00:00+00:00'"),
        pick("cell", item="'amount'",
             key=f"'[\"a' || printf('%04d', idx // {PERIODS}) || '\",\"p' || printf('%03d', idx % {PERIODS}) || '\"]'",
             value="CAST(((c * 7 + r) % 1000) / 10.0 AS VARCHAR)", commit=cid, cleared="false")
        + f" FROM (SELECT c, r, ((c * {per} + r) * 7919) % {cells} AS idx FROM range(1, {commits + 1}) AS a(c), "
          f"range(0, {per}) AS b(r))",
    ]
    seg = ix.index_dir(model_dir) / ix.SEGMENTS_DIR / "seg-000001.parquet"
    cols = ", ".join(f'"{c}"' for c in ("t", *ix.COLUMNS))
    con.execute(f"COPY (SELECT {cols} FROM ({' UNION ALL '.join(parts)}) ORDER BY t, item, key, \"commit\") "
                f"TO '{seg}' (FORMAT parquet, ROW_GROUP_SIZE 122880)")
    con.close()
    m = ix.read_manifest(model_dir)
    m.segments = [seg.name]
    ix.write_manifest(model_dir, m)


def timed(fn, repeat: int = 7) -> tuple[float, float]:
    """(first call, median of the rest) in milliseconds."""
    times = []
    for _ in range(repeat):
        t0 = time.perf_counter()
        fn()
        times.append((time.perf_counter() - t0) * 1000)
    return times[0], statistics.median(times[1:])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--versions", type=int, default=10_000_000)
    ap.add_argument("--commits", type=int, default=100_000)
    args = ap.parse_args()
    root = Path(tempfile.mkdtemp(prefix="bench-log-store-"))
    try:
        model_dir = root / "m"
        parent = real_part(model_dir)
        t0 = time.perf_counter()
        synthetic_segment(model_dir, parent, args.versions, args.commits)
        made = time.perf_counter() - t0
        size = sum(p.stat().st_size for p in (model_dir / "index").rglob("*") if p.is_file()) / 1e6
        store = LogStore(root)
        rows = []

        # the ancestry of a 100,000-commit history: opening the index, then building the head's table
        q = store._q("m")
        t0 = time.perf_counter()
        q._open()
        t_open = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        head = q._head(None)
        t_anc = (time.perf_counter() - t0) * 1000
        assert head is not None
        rows.append(("open the index (once per change)", t_open, None))
        rows.append((f"build one ancestry ({args.commits:,} commits)", t_anc, None))
        t0 = time.perf_counter()
        q._head(f"{args.commits // 2:032x}")   # a past commit halfway down: another ancestry, parents already known
        rows.append((f"build another ancestry ({args.commits // 2:,} commits)", (time.perf_counter() - t0) * 1000, None))

        coords = {"acct": "a0420", "period": "p042"}
        n = ACCOUNTS * PERIODS
        rows.append(("one cell: read_cell (with its history)", *timed(lambda: store.read_cell("m", "amount", coords))))
        rows.append(("one cell: read_cells with a filter",
                     *timed(lambda: store.read_cells("m", ["amount"], where={"acct": ["a0420"], "period": ["p042"]}))))
        rows.append(("a page of 100 cells (all cells scanned)", *timed(lambda: store.read_cells("m", ["amount"], limit=100, offset=5000))))
        rows.append((f"item aggregate by period ({args.versions:,} versions, {n:,} cells)",
                     *timed(lambda: store.aggregate("m", "amount", ["period"]), 4)))
        rows.append(("item total, no grouping", *timed(lambda: store.aggregate("m", "amount", []), 4)))
        rows.append(("aggregate of one account (filter)", *timed(lambda: store.aggregate("m", "amount", ["period"], where={"acct": ["a0420"]}))))

        print(f"cores={os.cpu_count()}  versions={args.versions:,}  commits={args.commits:,}  index={size:.0f} MB  (segment made in {made:.1f}s)")
        print(f"{'read':<62}{'first ms':>10}{'median ms':>11}")
        for label, first, median in rows:
            print(f"{label:<62}{first:>10.1f}{'' if median is None else f'{median:>11.1f}'}")
        store.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
