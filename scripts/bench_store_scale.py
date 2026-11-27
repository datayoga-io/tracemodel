"""Time a one-cell write and a page read on a synthetic model of a given size (companies x 12 periods).

Usage: uv run --extra duckdb python scripts/bench_store_scale.py 750   # 750 companies is 18,000 entered cells
"""
import os
import resource
import sys
import tempfile
import time

import tracemodel as tm
from tracemodel.store.duck import DuckStore

M = int(sys.argv[1])
T = [f"P{i:02d}" for i in range(12)]
S = [f"c{i}" for i in range(M)]
m = tm.Model()
m.add_dimension("t", T); m.add_dimension("s", S)
m.add_item("x", ("t", "s")); m.add_item("y", ("t", "s"))
m.add_item("f", ("t", "s"), formula='lambda x: x["x"] + x["y"]')
m.add_item("g", ("t", "s"), formula='lambda x: x["f"] * 2')
m.add_item("p", ("t", "s"), formula='lambda x: x["f"].lag("t") + x["x"]')
m.add_check("g_ok", 'lambda x: x["g"] >= 0', coords={"t": "P03", "s": "c0"})
rows = [{"line_item": it, "coords": {"t": t, "s": s}, "value": i % 7 + 1, "source": {"d": "load"}}
        for it in ("x", "y") for i, (t, s) in enumerate((t, s) for t in T for s in S)]
path = tempfile.mktemp(suffix=".duckdb")
st = DuckStore(path, write=True)
t0 = time.time(); st.import_model("m", m.to_dict(), rows); load = time.time() - t0
rss_load = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
ts = []
for k in range(5):
    t0 = time.time()
    st.append("m", [{"line_item": "x", "coords": {"t": "P03", "s": "c0"}, "value": 100 + k, "source": {}}], "edit")
    ts.append(time.time() - t0)
t0 = time.time(); page = st.read_cells("m", ["f", "g"]); rd = time.time() - t0
print(f"cells={len(rows)} formula_cells={3*12*M} load={load:.1f}s peakRSS={rss_load}MB append(1 cell) first={ts[0]*1000:.0f}ms median={sorted(ts)[2]*1000:.0f}ms read(2 items)={rd*1000:.0f}ms")
st.close(); os.unlink(path)
