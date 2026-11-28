"""Remap a dataset's coordinates onto a pool with a chosen sharing ratio, so the same benchmark can be run at the sharing a real
model has (about 8.6 cells per distinct coordinate set in the extracted-reports data this was measured on; gen.py's default is lower).

Coordinate sets are folded together only within the same set of dimension names, so each item keeps its shape. ckey, ord, value and
source are unchanged.

    python remap.py SRC_DIR DST_DIR [--share 8.6]
"""

import shutil
import sys
from pathlib import Path

import duckdb

src, dst = Path(sys.argv[1]), Path(sys.argv[2])
share = float(sys.argv[sys.argv.index("--share") + 1]) if "--share" in sys.argv else 8.6
dst.mkdir(exist_ok=True)
c = duckdb.connect()
c.execute("SET memory_limit='2500MB'")
c.execute("SET threads=4")
c.execute(f"SET temp_directory='{dst}/duck_tmp'")
c.execute(
    "create table D as select coords, array_to_string(list_sort(json_keys(coords)), ',') sig, hash(coords) h from "
    "(select distinct coords from read_parquet(?))",
    [str(src / "snapshot.parquet")],
)
c.execute("create table S as select sig, ceil(count(*)/?)::BIGINT p from D group by sig", [share])
c.execute("create table pool as select D.coords, D.sig, row_number() over (partition by D.sig order by D.h) rn from D")
c.execute("create table T as select D.coords, D.sig, ((D.h % S.p::UBIGINT)::BIGINT + 1) trn from D join S using (sig)")
c.execute(
    "create table m as select T.coords old, pool.coords new from T join pool on pool.sig = T.sig and pool.rn = T.trn"
)
print(c.execute("select count(*), count(distinct new) from m").fetchone(), flush=True)
for name in ("snapshot", "master"):
    c.execute(
        f"COPY (SELECT x.item, m.new AS coords, x.ckey, x.ord, x.value, x.source FROM read_parquet(?) x JOIN m ON m.old = x.coords) "
        f"TO '{dst}/{name}.parquet' (FORMAT parquet, COMPRESSION zstd)",
        [str(src / f"{name}.parquet")],
    )
    print(name, "done", flush=True)
shutil.copy(src / "meta.json", dst / "meta.json")
