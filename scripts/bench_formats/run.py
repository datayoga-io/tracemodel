"""Build the storage options from a generated dataset, run the reads cold, check they agree, and report.

    python run.py prep   DATA                      # pick the query targets (items, cells) from the master file
    python run.py build  DATA [BACKEND ...]        # write each backend's files into DATA/b_<backend>
    python run.py bench  DATA [BACKEND ...] [--reps 5] [--queries q1,q2]
    python run.py report DATA

"Cold" means a fresh Python process per measurement, with the backend's files evicted from the page cache first
(posix_fadvise DONTNEED). Imports, opening the store and the query are timed apart; peak memory is the process's.
Every backend must return the same answer: results are normalised and compared by digest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

COMPANY_DIM, PERIOD_DIM = "company", "period"


def load_meta(data: Path) -> dict:
    return json.loads((data / "meta.json").read_text())


# == the queries =====================================================================
def queries(q: dict) -> dict[str, tuple[str, tuple]]:
    """query id -> (backend method, arguments)."""
    out = {
        "item_small": ("item", (q["small"],)),
        "item_medium": ("item", (q["medium"],)),
        "item_large": ("item", (q["large"],)),
        "item_huge": ("item", (q["huge"],)),
        "where_medium": ("item_where", (q["medium"], COMPANY_DIM, q["medium_company"])),
        "where_large": ("item_where", (q["large"], COMPANY_DIM, q["large_company"])),
        "agg_medium": ("agg", (q["medium"], COMPANY_DIM)),
        "agg_large": ("agg", (q["large"], PERIOD_DIM)),
        "agg_huge": ("agg", (q["huge"], PERIOD_DIM)),
        "where_huge": ("item_where", (q["huge"], COMPANY_DIM, q["huge_company"])),
        "where_col_huge": (
            "item_where",
            (q["huge"], "column", q["huge_column"]),
        ),  # a selective filter: about 1 cell in 3,400
        "cell_medium": ("cell", (q["medium"], q["medium_ckey"])),
        "cell_large": ("cell", (q["large"], q["large_ckey"])),
        "multi20": ("multi", (q["multi"],)),
        # paged reads: the next 100 cells after a cursor (a ckey); only the seek and the page are paid
        "page_first_large": ("page", (q["large"], None, 100)),
        "page_first_huge": ("page", (q["huge"], None, 100)),
        "page_mid_huge": ("page", (q["huge"], q["huge_mid"], 100)),
        "page_end_huge": ("page", (q["huge"], q["huge_end"], 100)),
        "page_where_huge": ("page_where", (q["huge"], COMPANY_DIM, q["huge_company"], None, 100)),
    }
    return out


def cells_of(meta: dict, item: str) -> int:
    return next(i["cells"] for i in meta["items"] if i["name"] == item)


def prep(data: Path) -> None:
    import duckdb

    meta = load_meta(data)
    con = duckdb.connect()
    master = str(data / "master.parquet")
    items = meta["items"]

    def nearest(
        target: int,
    ) -> str:  # the item whose cell count is closest to the target: the same query shape at any scale
        return min(items, key=lambda i: (abs(i["cells"] - target), i["name"]))["name"]

    q = {
        "small": nearest(10),
        "medium": nearest(250),
        "large": nearest(7000),
        "huge": max(items, key=lambda i: i["cells"])["name"],
    }
    for k in ("medium", "large", "huge"):
        coords = con.execute("SELECT coords FROM read_parquet(?) WHERE item = ? LIMIT 1", [master, q[k]]).fetchone()[0]
        q[f"{k}_company"] = json.loads(coords)[COMPANY_DIM]
        ck = con.execute(
            "SELECT ckey, count(*) c FROM read_parquet(?) WHERE item = ? GROUP BY ckey ORDER BY c DESC, ckey LIMIT 1",
            [master, q[k]],
        ).fetchone()[0]
        q[f"{k}_ckey"] = ck
    q["huge_column"] = json.loads(
        con.execute("SELECT coords FROM read_parquet(?) WHERE item = ? LIMIT 1", [master, q["huge"]]).fetchone()[0]
    )["column"]
    for pos, key in (
        (len(meta["items"]) and cells_of(meta, q["huge"]) // 2, "huge_mid"),
        (cells_of(meta, q["huge"]) - 100, "huge_end"),
    ):
        q[key] = con.execute(
            "SELECT ckey FROM read_parquet(?) WHERE item = ? ORDER BY ckey OFFSET ? LIMIT 1",
            [str(data / "snapshot.parquet"), q["huge"], pos],
        ).fetchone()[0]
    names = [i["name"] for i in meta["items"]]
    step = max(1, len(names) // 20)
    q["multi"] = names[::step][:20]
    (data / "queries.json").write_text(json.dumps(q, indent=1))
    print(json.dumps({k: v for k, v in q.items() if k != "multi"}), "+ 20 items for multi20")


# == building ========================================================================
def build(data: Path, names: list[str], stores: str = "b,h") -> None:
    from backends import REGISTRY, dir_size, make

    meta = load_meta(data)
    for name in names or list(REGISTRY):
        for prefix, src in (
            ("b", "snapshot.parquet"),
            ("h", "master.parquet"),
        ):  # the snapshot (a row per cell), the history (every version)
            if prefix not in stores.split(","):
                continue
            out = data / f"{prefix}_{name}"
            if out.exists():
                subprocess.run(["rm", "-rf", str(out)], check=True)
            out.mkdir()
            b = make(name)
            t = time.perf_counter()
            b.build(data / src, out, meta)
            sec = time.perf_counter() - t
            info = {
                "seconds": round(sec, 1),
                "mb": round(dir_size(out) / 1e6, 1),
                "peak_rss_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
            }
            (out / "build.json").write_text(json.dumps(info))
            print(f"built {prefix} {name:24s} {info}", flush=True)


# == one cold measurement ================================================================
def canon(method: str, rows: list) -> list:
    def cj(c: object) -> str:
        return json.dumps(json.loads(c) if isinstance(c, str) else c, sort_keys=True)

    if method in ("item", "item_where", "page", "page_where"):
        return [[cj(c), round(float(v), 2)] for c, v in rows]
    if method == "cell":
        return [[int(o), round(float(v), 2), s] for o, v, s in rows]
    if method == "agg":
        return [[g, round(float(s), 0), int(n)] for g, s, n in rows]
    return [[i, cj(c), round(float(v), 2)] for i, c, v in rows]


def store_for(method: str, hist: bool) -> tuple[str, bool]:
    """(directory prefix, snapshot?) for a read: the history store for one cell's versions, else the snapshot, unless `hist`
    asks for the item reads to be resolved from the versions (the cross-check)."""
    if method == "cell" or hist:
        return "h", False
    return "b", True


def one(data: Path, backend: str, qid: str, hist: bool = False) -> None:
    meta, q = load_meta(data), json.loads((data / "queries.json").read_text())
    method, args = queries(q)[qid]
    t0 = time.perf_counter()
    from backends import make

    b = make(backend)
    prefix, b.snap = store_for(method, hist)
    t1 = time.perf_counter()
    b.open(data / f"{prefix}_{backend}", meta)
    t2 = time.perf_counter()
    rows = getattr(b, method)(*args)
    t3 = time.perf_counter()
    res = canon(method, rows)
    digest = hashlib.sha1(json.dumps(res).encode()).hexdigest()[:12]
    print(
        json.dumps(
            {
                "import_ms": 1000 * (t1 - t0),
                "open_ms": 1000 * (t2 - t1),
                "query_ms": 1000 * (t3 - t2),
                "n": len(res),
                "digest": digest,
                "rss_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
            }
        )
    )


def evict(path: Path) -> None:
    os.sync()
    for f in path.rglob("*"):
        if f.is_file():
            fd = os.open(f, os.O_RDONLY)
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            finally:
                os.close(fd)


def bench(data: Path, names: list[str], reps: int, only: list[str], hist: bool = False) -> None:
    from backends import REGISTRY

    names = names or list(REGISTRY)
    q = json.loads((data / "queries.json").read_text())
    qids = only or list(queries(q))
    results = data / "results.jsonl"
    for name in names:
        for qid in qids:
            runs = []
            method = queries(q)[qid][0]
            prefix, _ = store_for(method, hist)
            for _ in range(reps):
                evict(data / f"{prefix}_{name}")
                p = subprocess.run(
                    [sys.executable, str(HERE / "run.py"), "one", str(data), name, qid, *(["--hist"] if hist else [])],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if p.returncode:
                    print(
                        f"{name} {qid}: FAILED {p.stderr.strip().splitlines()[-1] if p.stderr.strip() else p.returncode}",
                        flush=True,
                    )
                    runs = []
                    break
                runs.append(json.loads(p.stdout.strip().splitlines()[-1]))
            if runs:
                rec = {
                    "backend": name + ("@hist" if hist and prefix == "h" and method != "cell" else ""),
                    "query": qid,
                    "reps": len(runs),
                    "digest": runs[0]["digest"],
                    "n": runs[0]["n"],
                    "digests_agree": len({r["digest"] for r in runs}) == 1,
                    **{
                        k: round(statistics.median(r[k] for r in runs), 1)
                        for k in ("import_ms", "open_ms", "query_ms", "rss_mb")
                    },
                }
                with results.open("a") as f:
                    f.write(json.dumps(rec) + "\n")
                print(
                    f"{name:22s} {qid:13s} open {rec['open_ms']:7.1f}  query {rec['query_ms']:8.1f} ms  n={rec['n']:6d}  rss {rec['rss_mb']} MB  {rec['digest']}",
                    flush=True,
                )


def report(data: Path) -> None:
    rows = [json.loads(line) for line in (data / "results.jsonl").read_text().splitlines()]
    latest: dict = {}
    for r in rows:
        latest[(r["backend"], r["query"])] = r
    backends = sorted({b for b, _ in latest})
    qids = list(queries(json.loads((data / "queries.json").read_text())))
    print(
        "\n(library import cost per backend: python imports.py. The import column of the runs is the same for every backend and is not shown.)"
    )
    print("\nopen + query, ms, cold (median of runs; imports excluded)")
    print(f"{'':22s}" + "".join(f"{q:>13s}" for q in qids))
    for b in backends:
        print(
            f"{b:22s}"
            + "".join(
                f"{(latest[(b, q)]['open_ms'] + latest[(b, q)]['query_ms']):13.1f}"
                if (b, q) in latest
                else f"{'-':>13s}"
                for q in qids
            )
        )
    print("\nanswers: digest per query (every backend must match)")
    for q in qids:
        ds = {latest[(b, q)]["digest"] for b in backends if (b, q) in latest}
        print(
            f"  {q:13s} {'OK' if len(ds) == 1 else 'MISMATCH ' + str({b: latest[(b, q)]['digest'] for b in backends if (b, q) in latest})}"
        )
    print("\nbuild")
    for b in backends:
        for prefix in ("b", "h"):
            p = data / f"{prefix}_{b}" / "build.json"
            if p.exists() and "@" not in b:
                print(f"  {prefix} {b:22s} {json.loads(p.read_text())}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd")
    ap.add_argument("data")
    ap.add_argument("rest", nargs="*")
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--queries", default="")
    ap.add_argument("--stores", default="b,h", help="build: which stores, b (snapshot) and/or h (history)")
    ap.add_argument(
        "--hist", action="store_true", help="resolve the item reads from the versions (a cross-check of the snapshot)"
    )
    a = ap.parse_args()
    data = Path(a.data)
    if a.cmd == "prep":
        prep(data)
    elif a.cmd == "build":
        build(data, a.rest, a.stores)
    elif a.cmd == "bench":
        bench(data, a.rest, a.reps, [x for x in a.queries.split(",") if x], a.hist)
    elif a.cmd == "one":
        one(data, a.rest[0], a.rest[1], a.hist)
    elif a.cmd == "report":
        report(data)


if __name__ == "__main__":
    main()
