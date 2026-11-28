"""Cost of importing each option's libraries in a fresh process, which a scale-to-zero start pays every time.
Measured as whole-process wall time (median of 7) over an empty interpreter. `run.py`'s per-run import column is NOT this:
`backends.py` imports every library, so it is the same for all backends.

    python imports.py
"""

import statistics
import subprocess
import sys
import time

LIBS = {
    "sqlite3 (stdlib)": "import sqlite3",
    "rocksdict": "import rocksdict",
    "duckdb": "import duckdb",
    "pyarrow": "import pyarrow, pyarrow.parquet, pyarrow.dataset, pyarrow.compute",
    "datafusion": "import datafusion",
    "vortex-data": "import vortex, vortex.expr",
    "numpy": "import numpy",
}


def wall(stmt: str) -> float:
    ts = []
    for _ in range(7):
        a = time.perf_counter()
        subprocess.run([sys.executable, "-c", stmt], check=True)
        ts.append((time.perf_counter() - a) * 1000)
    return statistics.median(ts)


if __name__ == "__main__":
    base = wall("pass")
    print(f"{'(empty python)':20s} {base:6.0f} ms")
    for name, stmt in LIBS.items():
        w = wall(stmt)
        print(f"{name:20s} {w:6.0f} ms   +{w - base:4.0f} over empty")
