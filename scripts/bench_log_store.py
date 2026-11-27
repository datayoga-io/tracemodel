"""Time LogStore reads on a synthetic store: one cell, a page, an item aggregate, and a long ancestry.

Usage: uv run --extra duckdb python scripts/bench_log_store.py [--versions 10000000] [--commits 100000]

The last table sets the reads against the access pattern they replaced: resolving a cell as of a head by joining the
versioned rows to a table of the head's commit ids (strings) and taking the greatest depth, timed here on the same data.
The reads now ask `ord BETWEEN a AND b` on the integer ordinal every derived row carries (see query.py).

The store is a small real model (a log and an index that is current) plus one synthetic Parquet segment that holds
`--versions` versions of the cells of one item, spread over `--commits` commits in one line of history, sorted as a
compaction sorts them. Data is made up: accounts a0000.., periods p000.., values from a formula.
"""

from __future__ import annotations

import argparse
import os
import shutil
import statistics
import subprocess
import sys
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
        pick("commit", id=cid, ordinal="1 + c", parent=f"CASE WHEN c = 1 THEN '{parent}' ELSE printf('%032x', c - 1) END",
             depth="1 + c", author="'bench'", at="'2026-01-01T00:00:00+00:00'", message="'commit ' || c",
             count=str(per), last=cid) + f" FROM range(1, {commits + 1}) AS r(c)",
        pick("ref_move", id="'ref-last'", ordinal="1000000000", name="'main'", expected="NULL",
             target=f"printf('%032x', {commits})", author="'bench'", at="'2026-01-01T00:00:00+00:00'"),
        pick("cell", item="'amount'",
             key=f"'[\"a' || printf('%04d', idx // {PERIODS}) || '\",\"p' || printf('%03d', idx % {PERIODS}) || '\"]'",
             value="CAST(((c * 7 + r) % 1000) / 10.0 AS VARCHAR)", commit=cid, ord="1 + c", cleared="false")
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


def legacy(q, args, coords_key: str) -> list[tuple[str, float, float]]:
    """The old access pattern on the same index: a table of the head's commit ids, joined on the string id."""
    con = q._reader.con.cursor()
    head = q.resolve(None)
    parents = q._commit_parents()
    chain = []
    while head in parents:
        chain.append(head)
        head = parents[head]
    t0 = time.perf_counter()
    con.execute('CREATE TABLE anc_legacy AS SELECT id, depth FROM "commit" WHERE id IN (SELECT unnest(?::VARCHAR[]))', [chain])
    built = (time.perf_counter() - t0) * 1000
    base = ('SELECT {cols} FROM (SELECT t.key, t.value, row_number() OVER (PARTITION BY t.item, t.key ORDER BY k.depth DESC) AS rn '
            'FROM "cell" t JOIN anc_legacy k ON t."commit" = k.id WHERE t.item = \'amount\'{extra}) WHERE rn = 1')
    page_keys = [f'["a0420","p{i:03d}"]' for i in range(PERIODS)]
    cases = [
        ("one cell", base.format(cols="value", extra=" AND t.key = ?"), [coords_key]),
        ("a page of 100 cells (named)", base.format(cols="key, value", extra=f" AND t.key IN ({', '.join('?' * 100)})"), page_keys),
        ("item total", base.format(cols="sum(try_cast(value AS DOUBLE))", extra=""), []),
    ]
    out = []
    for label, sql, params in cases:
        times = []
        for _ in range(5):
            t0 = time.perf_counter()
            con.execute(sql, params).fetchall()
            times.append((time.perf_counter() - t0) * 1000)
        out.append((label, statistics.median(times[1:]), built))
    con.execute("DROP TABLE anc_legacy")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--versions", type=int, default=10_000_000)
    ap.add_argument("--commits", type=int, default=100_000)
    ap.add_argument("--make-segment", nargs=2, metavar=("MODEL_DIR", "PARENT"), help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.make_segment:   # the child that writes the segment (see below)
        synthetic_segment(Path(args.make_segment[0]), args.make_segment[1], args.versions, args.commits)
        return
    root = Path(tempfile.mkdtemp(prefix="bench-log-store-"))
    try:
        model_dir = root / "m"
        parent = real_part(model_dir)
        t0 = time.perf_counter()
        # in a child process: the 10M-row COPY leaves this process's allocator in a state that slows the reads that follow
        subprocess.run([sys.executable, __file__, "--make-segment", str(model_dir), parent,
                        "--versions", str(args.versions), "--commits", str(args.commits)], check=True)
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

        after = {r[0]: r[2] for r in rows}
        old = legacy(q, args, '["a0420","p042"]')
        new = [("one cell", after["one cell: read_cells with a filter"]),
               ("a page of 100 cells (named)", timed(lambda: store.read_cells(
                   "m", ["amount"], where={"acct": ["a0420"], "period": [f"p{i:03d}" for i in range(PERIODS)]}))[1]),
               ("item total", after["item total, no grouping"])]
        print(f"cores={os.cpu_count()}  versions={args.versions:,}  commits={args.commits:,}  index={size:.0f} MB  (segment made in {made:.1f}s)")
        print(f"{'read':<62}{'first ms':>10}{'median ms':>11}")
        for label, first, median in rows:
            print(f"{label:<62}{first:>10.1f}{'' if median is None else f'{median:>11.1f}'}")
        print()
        print(f"{'read (median ms)':<34}{'before: string join':>22}{'after: ord ranges':>20}")
        for (label, before, _), (_, now) in zip(old, new, strict=True):
            print(f"{label:<34}{before:>22.1f}{now:>20.1f}")
        print(f"(before also built a {args.commits:,}-id ancestry table first: {old[0][2]:.0f} ms, once per head)")
        store.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
