"""Generate the benchmark's master data: a sparse, versioned cell store shaped like a real extracted-reports model.

Every backend is built from the one master Parquet file this writes, so they all hold the same cells.

    python gen.py OUTDIR --cells 1000000 [--items 15000] [--commits 25] [--seed 1]

The model: items (a measure each) over a pool of 20 dimensions. Every item has `company` and `period`; larger items add
`column` (3,422 labels) and others until the item's coordinate space is a few times its cell count. Item sizes follow a
heavy-tailed rule (a few items hold most cells, most items hold a handful), as in the real data. A cell has about 1.13
versions; a version carries a commit ordinal `ord`, a float `value` and a ~300 byte JSON `source`.
All data is made up.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

# dimension pool: (name, number of labels)
POOL = [
    ("company", 9),
    ("period", 7),
    ("column", 3422),
    ("aging_bucket", 8),
    ("asset_class", 55),
    ("asset_location", 5),
    ("basis", 4),
    ("ccy", 7),
    ("currency", 11),
    ("currency_basis", 8),
    ("equity_component", 49),
    ("intangible_class", 8),
    ("land_location", 5),
    ("liability_type", 4),
    ("meaning", 13),
    ("party", 2),
    ("plan_component", 4),
    ("restatement_column", 4),
    ("segment", 14),
    ("total", 2),
]
CARD = dict(POOL)
LABELS = {d: [f"{d[:3]}{i:04d}" if d != "company" else f"{510400000 + i * 7919}" for i in range(n)] for d, n in POOL}
MULT = np.uint64(0x9E3779B97F4A7C15)
MULT2 = np.uint64(0xBF58476D1CE4E5B9)
TEXTS = [
    f"Statement line {i}: amounts in thousands, as reported, note {i % 37}, see page {i % 211} " * 2
    for i in range(2000)
]

SCHEMA = pa.schema(
    [
        ("item", pa.string()),
        ("coords", pa.string()),
        ("ckey", pa.int64()),
        ("ord", pa.int64()),
        ("value", pa.float64()),
        ("source", pa.string()),
    ]
)


def item_sizes(items: int, cells: int, rng: np.random.Generator) -> np.ndarray:
    """Cells per item: heavy tailed, at least 1, summing to about `cells`."""
    w = 1.0 / (np.arange(items) + 15.0) ** 1.1
    rng.shuffle(w)
    n = np.maximum(1, np.round(w / w.sum() * cells).astype(np.int64))
    return n


def pick_dims(cells: int, rng: np.random.Generator) -> list[str]:
    dims = ["company", "period"]
    if cells > 40 or rng.random() < 0.35:
        dims.append("column")
    others = [d for d, _ in POOL if d not in dims]
    rng.shuffle(others)
    space = int(np.prod([CARD[d] for d in dims]))
    while space < cells * 3 and others:
        d = others.pop()
        dims.append(d)
        space *= CARD[d]
    while len(dims) < 6 and others and rng.random() < 0.35:
        dims.append(others.pop())
    return dims


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--cells", type=int, default=1_000_000)
    ap.add_argument("--items", type=int, default=15_000)
    ap.add_argument("--commits", type=int, default=25)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(a.seed)
    sizes = item_sizes(a.items, a.cells, rng)
    names = [f"item_{i:05d}" for i in range(a.items)]
    meta_items = []
    writer = pq.ParquetWriter(out / "master.parquet", SCHEMA, compression="zstd")
    total = 0
    pending: list[pa.Table] = []
    pending_rows = 0
    for k, (name, want) in enumerate(zip(names, sizes, strict=True)):
        dims = pick_dims(int(want), rng)
        cards = [CARD[d] for d in dims]
        space = int(np.prod(cards, dtype=object))
        n = int(min(want, space))
        if space <= 5_000_000:
            idx = rng.choice(space, size=n, replace=False)
        else:  # a huge space: draw and de-duplicate
            idx = np.unique(rng.integers(0, space, size=int(n * 1.05) + 8))[:n]
            n = len(idx)
        idx = idx.astype(np.int64)
        labels = []
        rest = idx.copy()
        for d, c in zip(dims, cards, strict=True):
            labels.append(np.array(LABELS[d], dtype=object)[rest % c])
            rest //= c
        coords = [
            json.dumps(dict(zip(dims, row, strict=True)), separators=(",", ":"))
            for row in zip(*(x.tolist() for x in labels))
        ]
        with np.errstate(
            over="ignore"
        ):  # wraparound is the point: a pseudo-random bijection of the cell index within an item
            ckey = (idx.astype(np.uint64) * MULT + np.uint64(k + 1) * MULT2).view(np.int64)
        # versions: 1 + geometric extra, at increasing commits
        extra = np.minimum(rng.geometric(0.88, size=n) - 1, a.commits - 1)
        rows_coords, rows_ckey, rows_ord = [], [], []
        for j in range(n):
            v = 1 + int(extra[j])
            ords = np.sort(rng.choice(a.commits, size=v, replace=False)) + 1
            for o in ords.tolist():
                rows_ord.append(o)
                rows_coords.append(coords[j])
                rows_ckey.append(ckey[j])
        m = len(rows_ord)
        values = np.round(rng.normal(0, 1e6, size=m), 2)
        facts = rng.integers(0, 10**9, size=m)
        pages = rng.integers(1, 400, size=m)
        txt = rng.integers(0, len(TEXTS), size=m)
        source = [
            f'{{"document":"D{f % 26:02d}","fact":"f{f}","origin":"pdf_table","method":"cell","page":{p},'
            f'"certainty":"verified","row_label":"{TEXTS[t][:40]}","raw":"{TEXTS[t][:120]}"}}'
            for f, p, t in zip(facts.tolist(), pages.tolist(), txt.tolist(), strict=True)
        ]
        pending.append(
            pa.table(
                {
                    "item": pa.array([name] * m),
                    "coords": pa.array(rows_coords),
                    "ckey": pa.array(np.array(rows_ckey, dtype=np.int64)),
                    "ord": pa.array(rows_ord, pa.int64()),
                    "value": pa.array(values),
                    "source": pa.array(source),
                },
                schema=SCHEMA,
            )
        )
        pending_rows += m
        total += m
        meta_items.append({"name": name, "dims": dims, "cells": n, "versions": m, "space": space})
        if pending_rows >= 200_000:
            writer.write_table(pa.concat_tables(pending))
            pending, pending_rows = [], 0
            print(f"\r{k + 1}/{a.items} items, {total:,} versions", end="", file=sys.stderr)
    if pending:
        writer.write_table(pa.concat_tables(pending))
    writer.close()
    cells = sum(i["cells"] for i in meta_items)
    # query targets: items by size class, deterministic
    by_size = sorted(range(len(meta_items)), key=lambda i: meta_items[i]["cells"])

    def pick(lo: int, hi: int, count: int) -> list[str]:
        ok = [i for i in by_size if lo <= meta_items[i]["cells"] <= hi]
        if not ok:
            return []
        step = max(1, len(ok) // count)
        return [meta_items[i]["name"] for i in ok[::step][:count]]

    big = meta_items[by_size[-1]]["cells"]
    meta = {
        "versions": total,
        "cells": cells,
        "items": meta_items,
        "commits": a.commits,
        "classes": {"small": pick(5, 20, 3), "medium": pick(150, 400, 3), "large": pick(max(2000, big // 3), big, 3)},
    }
    (out / "meta.json").write_text(json.dumps(meta))
    # the snapshot: the latest version of each cell, one row per cell, with no source (the history keeps it)
    import duckdb

    con = duckdb.connect()
    con.execute("SET temp_directory = ?", [str(out / "duck_tmp")])
    con.execute(
        "COPY (SELECT item, any_value(coords) AS coords, ckey, max(ord) AS ord, arg_max(value, ord) AS value, '' AS source "
        "FROM read_parquet(?) GROUP BY item, ckey) TO ? (FORMAT parquet, COMPRESSION zstd)",
        [str(out / "master.parquet"), str(out / "snapshot.parquet")],
    )
    print(
        f"\n{total:,} versions, {cells:,} cells, {len(meta_items):,} items; largest item {big:,} cells; "
        f"master {(out / 'master.parquet').stat().st_size / 1e6:.1f} MB; classes { {k: len(v) for k, v in meta['classes'].items()} }",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
