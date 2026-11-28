"""The storage options under test. Each one is built from the master file and answers the same five reads, through its
own API (no SQL is exposed to users; where an engine takes SQL, that is its internal API here).

A backend has a `name`, a `build(master, out, meta)` that writes its files into `out`, an `open(out, meta)` and the
reads. A cell is `(item, ckey)`; its versions are rows with an ordinal `ord`; the value of a cell is its highest `ord`.

  item(item)                      -> [(coords, value)], the latest of each cell, ordered by ckey
  item_where(item, dim, label)    -> the same, only the cells whose `dim` is `label`
  cell(item, ckey)                -> [(ord, value, source)], every version, oldest first
  agg(item, dim)                  -> [(label, sum of values, cells)], latest of each cell, by label of `dim`
  multi(items)                    -> [(item, coords, value)], the latest cells of every item in `items`, by (item, ckey)

`coords` comes back as a JSON object text or a dict; the runner normalises it. Licences are in each class's `licence`.
"""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

BATCH = 200_000


def sorted_batches(master: Path, extra: str = "") -> Any:
    """The master's rows sorted by (item, ckey, ord), as Arrow record batches of BATCH rows. DuckDB sorts once into a Parquet
    file beside the master (it spills to disk, so memory stays bounded) and the rows are streamed from that file."""
    done = master.parent / f"{master.stem}.sorted.parquet"
    if not done.exists():
        con = duckdb.connect()
        con.execute("SET memory_limit = '2GB'")
        con.execute("SET threads = 4")
        con.execute("SET temp_directory = ?", [str(master.parent / "duck_tmp")])
        tmp = done.with_suffix(".tmp")
        con.execute(
            f"COPY (SELECT item, coords, ckey, ord, value, source FROM read_parquet(?) ORDER BY item, ckey, ord) TO '{tmp}' "
            "(FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 122880)",
            [str(master)],
        )
        con.close()
        tmp.rename(done)
    yield from pq.ParquetFile(done).iter_batches(batch_size=BATCH)


def label_of(coords: str, dim: str) -> str | None:
    """The label of `dim` in a coords JSON text, by a text search (labels never contain a quote)."""
    key = f'"{dim}":"'
    i = coords.find(key)
    if i < 0:
        return None
    i += len(key)
    return coords[i : coords.index('"', i)]


def dims_of(meta: dict) -> dict[str, list[str]]:
    return {i["name"]: i["dims"] for i in meta["items"]}


class Backend:
    snap = False  # True: the store holds one row per cell (a snapshot), so a read does not resolve versions
    name = ""
    licence = ""
    summary = ""

    def __init__(self, **kw: Any):
        self.kw = kw

    def build(self, master: Path, out: Path, meta: dict) -> None:
        raise NotImplementedError

    def open(self, out: Path, meta: dict) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


# == Parquet through DuckDB ======================================================
class DuckParquet(Backend):
    """One Parquet file sorted by (item, ckey, ord), read through DuckDB. coords is VARIANT or JSON text."""

    licence = "DuckDB MIT (DuckDB Foundation, DuckDB Labs); Parquet format Apache-2.0"

    def build(self, master: Path, out: Path, meta: dict) -> None:
        coords = {"variant": "coords::JSON::VARIANT", "json": "coords"}[self.kw["coords"]]
        rg = self.kw.get("rg", 8192)
        con = duckdb.connect()
        con.execute("SET memory_limit = '2GB'")
        con.execute("SET temp_directory = ?", [str(out / "tmp")])
        con.execute(
            f"COPY (SELECT item, {coords} AS coords, ckey, ord, value, source FROM read_parquet(?) ORDER BY item, ckey, ord) "
            f"TO '{out / 'cells.parquet'}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE {rg})",
            [str(master)],
        )

    def open(self, out: Path, meta: dict) -> None:
        self.src = f"read_parquet('{out / 'cells.parquet'}')"
        self.con = duckdb.connect()
        self.variant = self.kw["coords"] == "variant"

    def _dim(self, dim: str) -> str:
        return f"coords.{dim}::VARCHAR" if self.variant else f"json_extract_string(coords, '$.{dim}')"

    def _latest(self, where: str, params: list, cols: str | None = None) -> str:
        if self.snap:
            return f"SELECT ckey, {'to_json(coords)' if self.variant else 'coords'}, value FROM {self.src} WHERE {where} ORDER BY ckey"
        cols = cols or ("to_json(any_value(coords))" if self.variant else "any_value(coords)")
        return f"SELECT ckey, {cols}, arg_max(value, ord) FROM {self.src} WHERE {where} GROUP BY ckey ORDER BY ckey"

    def item(self, item: str) -> list:
        return [(c, v) for _, c, v in self.con.execute(self._latest("item = ?", []), [item]).fetchall()]

    def item_where(self, item: str, dim: str, label: str) -> list:
        return [
            (c, v)
            for _, c, v in self.con.execute(
                self._latest(f"item = ? AND {self._dim(dim)} = ?", []), [item, label]
            ).fetchall()
        ]

    def cell(self, item: str, ckey: int) -> list:
        return self.con.execute(
            f"SELECT ord, value, source FROM {self.src} WHERE item = ? AND ckey = ? ORDER BY ord", [item, ckey]
        ).fetchall()

    def page(self, item: str, after: int | None, limit: int) -> list:
        """The next `limit` cells of the snapshot after key `after` (None: from the start), ordered by ckey."""
        lo = -(1 << 63) if after is None else after
        return [
            (c, v)
            for c, v in self.con.execute(
                f"SELECT {'to_json(coords)' if self.variant else 'coords'}, value FROM {self.src} WHERE item = ? AND ckey > ? "
                "ORDER BY ckey LIMIT ?",
                [item, lo, limit],
            ).fetchall()
        ]

    def page_where(self, item: str, dim: str, label: str, after: int | None, limit: int) -> list:
        lo = -(1 << 63) if after is None else after
        return [
            (c, v)
            for c, v in self.con.execute(
                f"SELECT {'to_json(coords)' if self.variant else 'coords'}, value FROM {self.src} WHERE item = ? AND ckey > ? "
                f"AND {self._dim(dim)} = ? ORDER BY ckey LIMIT ?",
                [item, lo, label, limit],
            ).fetchall()
        ]

    def agg(self, item: str, dim: str) -> list:
        if self.snap:
            return self.con.execute(
                f"SELECT {self._dim(dim)} AS g, sum(value), count(*) FROM {self.src} WHERE item = ? GROUP BY g ORDER BY g",
                [item],
            ).fetchall()
        return self.con.execute(
            f"SELECT g, sum(v), count(*) FROM (SELECT {self._dim(dim)} AS g, arg_max(value, ord) AS v FROM {self.src} "
            f"WHERE item = ? GROUP BY ckey, g) GROUP BY g ORDER BY g",
            [item],
        ).fetchall()

    def multi(self, items: list[str]) -> list:
        if self.snap:
            return [
                (i, c, v)
                for i, _, c, v in self.con.execute(
                    f"SELECT item, ckey, {'to_json(coords)' if self.variant else 'coords'}, value FROM {self.src} "
                    "WHERE item IN (SELECT unnest(?::VARCHAR[])) ORDER BY item, ckey",
                    [items],
                ).fetchall()
            ]
        return [
            (i, c, v)
            for i, _, c, v in self.con.execute(
                f"SELECT item, ckey, {'to_json(any_value(coords))' if self.variant else 'any_value(coords)'}, arg_max(value, ord) FROM {self.src} "
                "WHERE item IN (SELECT unnest(?::VARCHAR[])) GROUP BY item, ckey ORDER BY item, ckey",
                [items],
            ).fetchall()
        ]


# == Parquet through PyArrow ======================================================
class ArrowParquet(Backend):
    """The same layout read through PyArrow's dataset API (row-group pruning by statistics), no SQL. coords is a JSON text
    column ("json"), or one nullable string column per dimension ("wide")."""

    licence = "Apache Arrow (Apache-2.0, Apache Software Foundation)"

    def build(self, master: Path, out: Path, meta: dict) -> None:
        wide = self.kw["coords"] == "wide"
        rg = self.kw.get("rg", 8192)
        names = [d for d in dict.fromkeys(d for i in meta["items"] for d in i["dims"])]
        schema_cols = [
            ("item", pa.string()),
            ("ckey", pa.int64()),
            ("ord", pa.int64()),
            ("value", pa.float64()),
            ("source", pa.string()),
        ]
        schema = pa.schema(
            schema_cols + ([(f"d_{d}", pa.string()) for d in names] if wide else [("coords", pa.string())])
        )
        w = pq.ParquetWriter(
            out / "cells.parquet",
            schema,
            compression="zstd",
            use_dictionary=self.kw.get("dictionary", True),
            data_page_size=self.kw.get("page", 1024 * 1024),
            write_page_index=True,
        )
        for b in sorted_batches(master):
            t = pa.Table.from_batches([b])
            if wide:
                cols = {n: t[n] for n in ("item", "ckey", "ord", "value", "source")}
                parsed = [json.loads(s) for s in t["coords"].to_pylist()]
                for d in names:
                    cols[f"d_{d}"] = pa.array([p.get(d) for p in parsed], pa.string())
                t = pa.table(cols, schema=schema)
            else:
                t = pa.Table.from_arrays(
                    [t[c] for c in schema.names], schema=schema
                )  # same columns, nullable as the writer's schema
            w.write_table(t, row_group_size=rg)
        w.close()

    def open(self, out: Path, meta: dict) -> None:
        import pyarrow.dataset as ds

        self.ds = ds.dataset(str(out / "cells.parquet"), format="parquet")
        self.wide = self.kw["coords"] == "wide"
        self.dims = dims_of(meta)

    def _coords(self, t: pa.Table, item: str, idx: Any) -> list[str]:
        if not self.wide:
            return t["coords"].take(idx).to_pylist()
        ds_ = self.dims[item]
        cols = [t[f"d_{d}"].take(idx).to_pylist() for d in ds_]
        return [json.dumps(dict(zip(ds_, row, strict=True)), separators=(",", ":")) for row in zip(*cols, strict=True)]

    def _latest(
        self, item: str, extra_filter: Any = None, cols: tuple = ("ckey", "ord", "value")
    ) -> tuple[pa.Table, Any]:
        import numpy as np
        import pyarrow.dataset as ds

        f = ds.field("item") == item
        if extra_filter is not None:
            f = f & extra_filter
        t = self.ds.to_table(columns=list(cols), filter=f)
        if self.snap:
            return t, np.arange(t.num_rows)
        ck = t["ckey"].to_numpy()
        last = (
            np.r_[ck[1:] != ck[:-1], True] if len(ck) else np.array([], dtype=bool)
        )  # sorted by ckey, ord: the last of a run
        return t, np.nonzero(last)[0]

    def item(self, item: str) -> list:
        cols = ("ckey", "ord", "value") + (tuple(f"d_{d}" for d in self.dims[item]) if self.wide else ("coords",))
        t, idx = self._latest(item, None, cols)
        return list(zip(self._coords(t, item, idx), t["value"].take(idx).to_pylist(), strict=True))

    def item_where(self, item: str, dim: str, label: str) -> list:
        import pyarrow.dataset as ds

        if self.wide:
            cols = ("ckey", "ord", "value") + tuple(f"d_{d}" for d in self.dims[item])
            t, idx = self._latest(item, ds.field(f"d_{dim}") == label, cols)
        else:  # coords is JSON text: match the pair as text
            cols = ("ckey", "ord", "value", "coords")
            t, idx = self._latest(item, None, cols)
            keep = pc.match_substring(t["coords"].take(idx), f'"{dim}":"{label}"')
            idx = idx[keep.to_numpy(zero_copy_only=False)]
        return list(zip(self._coords(t, item, idx), t["value"].take(idx).to_pylist(), strict=True))

    def _page(self, item: str, after: int | None, limit: int, extra: Any = None) -> list:
        import pyarrow.dataset as ds

        f = ds.field("item") == item
        if after is not None:
            f = f & (ds.field("ckey") > after)
        if extra is not None:
            f = f & extra
        cols = ["value"] + ([f"d_{d}" for d in self.dims[item]] if self.wide else ["coords"])
        t = self.ds.scanner(columns=cols, filter=f).head(limit)
        idx = list(range(t.num_rows))
        return list(zip(self._coords(t, item, idx), t["value"].to_pylist(), strict=True))

    def page(self, item: str, after: int | None, limit: int) -> list:
        return self._page(item, after, limit)

    def page_where(self, item: str, dim: str, label: str, after: int | None, limit: int) -> list:
        import pyarrow.dataset as ds

        extra = (
            (ds.field(f"d_{dim}") == label)
            if self.wide
            else pc.match_substring(ds.field("coords"), f'"{dim}":"{label}"')
        )
        return self._page(item, after, limit, extra)

    def cell(self, item: str, ckey: int) -> list:
        import pyarrow.dataset as ds

        t = self.ds.to_table(
            columns=["ord", "value", "source"], filter=(ds.field("item") == item) & (ds.field("ckey") == ckey)
        )
        return sorted(zip(t["ord"].to_pylist(), t["value"].to_pylist(), t["source"].to_pylist(), strict=True))

    def agg(self, item: str, dim: str) -> list:
        import collections

        if self.wide:
            cols = ("ckey", "ord", "value", f"d_{dim}")
            t, idx = self._latest(item, None, cols)
            labels = t[f"d_{dim}"].take(idx).to_pylist()
        else:
            cols = ("ckey", "ord", "value", "coords")
            t, idx = self._latest(item, None, cols)
            labels = [label_of(c, dim) for c in t["coords"].take(idx).to_pylist()]
        acc: dict = collections.defaultdict(lambda: [0.0, 0])
        for lab, v in zip(labels, t["value"].take(idx).to_pylist(), strict=True):
            acc[lab][0] += v
            acc[lab][1] += 1
        return sorted((k, s, n) for k, (s, n) in acc.items())

    def multi(self, items: list[str]) -> list:
        import numpy as np
        import pyarrow.dataset as ds

        wide_cols = sorted({f"d_{d}" for it in items for d in self.dims[it]}) if self.wide else ["coords"]
        t = self.ds.to_table(columns=["item", "ckey", "ord", "value", *wide_cols], filter=ds.field("item").isin(items))
        ck, it_ = t["ckey"].to_numpy(), t["item"].to_numpy(zero_copy_only=False)
        last = np.r_[(ck[1:] != ck[:-1]) | (it_[1:] != it_[:-1]), True] if len(ck) else np.array([], dtype=bool)
        idx = np.arange(t.num_rows) if self.snap else np.nonzero(last)[0]
        names = t["item"].take(idx).to_pylist()
        vals = t["value"].take(idx).to_pylist()
        if not self.wide:
            return list(zip(names, t["coords"].take(idx).to_pylist(), vals, strict=True))
        out = []
        cols = {c: t[c].take(idx).to_pylist() for c in wide_cols}
        for n, (r, v) in enumerate(zip(names, vals, strict=True)):
            out.append((r, json.dumps({d: cols[f"d_{d}"][n] for d in self.dims[r]}, separators=(",", ":")), v))
        return out


# == SQLite ========================================================================
class SQLite(Backend):
    """A WITHOUT ROWID table keyed (item, ckey, ord): a B-tree, so a cell or an item is a key range. Python stdlib.
    kw: jsonb=True stores coords as SQLite's binary JSON (3.45+); index=True adds an expression index on the company field,
    (item, json_extract(coords, '$.<dim>'), ckey) for company and column, which a filter on those dimensions seeks into."""

    licence = "SQLite public domain; Python stdlib"
    INDEXED = ("company", "column")  # the dimensions with an expression index

    def build(self, master: Path, out: Path, meta: dict) -> None:
        import sqlite3

        con = sqlite3.connect(out / "cells.sqlite")
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        con.execute(
            f"CREATE TABLE cell(item TEXT, ckey INTEGER, ord INTEGER, coords {'BLOB' if self.kw.get('jsonb') else 'TEXT'}, "
            "value REAL, source TEXT, PRIMARY KEY (item, ckey, ord)) WITHOUT ROWID"
        )
        ins = (
            "INSERT INTO cell VALUES (?,?,?,jsonb(?),?,?)"
            if self.kw.get("jsonb")
            else "INSERT INTO cell VALUES (?,?,?,?,?,?)"
        )
        for b in sorted_batches(master):
            t = b.to_pydict()
            con.executemany(ins, zip(t["item"], t["ckey"], t["ord"], t["coords"], t["value"], t["source"], strict=True))
        con.commit()
        if self.kw.get("index") and master.name == "snapshot.parquet":
            for d in self.INDEXED:
                con.execute(f"CREATE INDEX cell_{d} ON cell(item, json_extract(coords, '$.{d}'), ckey)")
            con.commit()
        if master.name == "snapshot.parquet":
            con.execute(
                "ANALYZE"
            )  # without statistics the planner ignores an expression index and range-scans the primary key
            con.commit()
        con.execute("PRAGMA journal_mode = WAL")
        con.close()

    def open(self, out: Path, meta: dict) -> None:
        import sqlite3

        self.con = sqlite3.connect(f"file:{out / 'cells.sqlite'}?mode=ro", uri=True)
        self.out = (
            "json(coords)" if self.kw.get("jsonb") else "coords"
        )  # coords as JSON text, as the other backends return it

    @staticmethod
    def ex(dim: str) -> str:
        """The expression for a dimension's label. The path is a literal: an expression index cannot match a bound parameter."""
        if not dim.replace("_", "").isalnum():
            raise ValueError(f"not a dimension name: {dim!r}")
        return f"json_extract(coords, '$.{dim}')"

    def item(self, item: str) -> list:
        if self.snap:
            return self.con.execute(
                f"SELECT {self.out}, value FROM cell WHERE item = ? ORDER BY ckey", [item]
            ).fetchall()
        return self.con.execute(
            f"SELECT {self.out}, value FROM (SELECT ckey, coords, value, max(ord) FROM cell WHERE item = ? GROUP BY ckey) ORDER BY ckey",
            [item],
        ).fetchall()

    def item_where(self, item: str, dim: str, label: str) -> list:
        if self.snap:
            return self.con.execute(
                f"SELECT {self.out}, value FROM cell WHERE item = ? AND {self.ex(dim)} = ? ORDER BY ckey", [item, label]
            ).fetchall()
        return self.con.execute(
            f"SELECT {self.out}, value FROM (SELECT ckey, coords, value, max(ord) FROM cell WHERE item = ? AND {self.ex(dim)} = ? GROUP BY ckey) "
            "ORDER BY ckey",
            [item, label],
        ).fetchall()

    def cell(self, item: str, ckey: int) -> list:
        return self.con.execute(
            "SELECT ord, value, source FROM cell WHERE item = ? AND ckey = ? ORDER BY ord", [item, ckey]
        ).fetchall()

    def page(self, item: str, after: int | None, limit: int) -> list:
        lo = -(1 << 63) if after is None else after
        return self.con.execute(
            f"SELECT {self.out}, value FROM cell WHERE item = ? AND ckey > ? ORDER BY ckey LIMIT ?", [item, lo, limit]
        ).fetchall()

    def page_where(self, item: str, dim: str, label: str, after: int | None, limit: int) -> list:
        lo = -(1 << 63) if after is None else after
        return self.con.execute(
            f"SELECT {self.out}, value FROM cell WHERE item = ? AND {self.ex(dim)} = ? AND ckey > ? ORDER BY ckey LIMIT ?",
            [item, label, lo, limit],
        ).fetchall()

    def agg(self, item: str, dim: str) -> list:
        if self.snap:
            return self.con.execute(
                f"SELECT {self.ex(dim)} AS g, sum(value), count(*) FROM cell WHERE item = ? GROUP BY g ORDER BY g",
                [item],
            ).fetchall()
        return self.con.execute(
            f"SELECT g, sum(v), count(*) FROM (SELECT {self.ex(dim)} AS g, value AS v, max(ord) FROM cell WHERE item = ? "
            "GROUP BY ckey) GROUP BY g ORDER BY g",
            [item],
        ).fetchall()

    def multi(self, items: list[str]) -> list:
        out = []
        for it in sorted(items):
            out += [(it, c, v) for c, v in self.item(it)]
        return out


def coords_hash(coords_text: str) -> tuple[int, str, dict]:
    """(64-bit content hash, canonical text, the coordinates) of a coordinates JSON text: keys sorted, no spaces, BLAKE2b truncated to
    8 bytes as a signed integer. The same coordinates give the same key whatever the key order, insertion order, process or machine."""
    d = json.loads(coords_text)
    canon = json.dumps(d, sort_keys=True, separators=(",", ":"))
    return int.from_bytes(hashlib.blake2b(canon.encode(), digest_size=8).digest(), "big", signed=True), canon, d


class SQLiteHash(SQLite):
    """SQLite with the coordinates stored once per distinct coordinate set, keyed by a content hash.
      coords(h INTEGER PRIMARY KEY, coords JSONB)     one row per distinct coordinates
      coords_dim(dim, label, h)                       WITHOUT ROWID, key (dim, label, h): which coordinate sets have `dim` = `label`
      cell(item, ckey, ord, h, value, source)         WITHOUT ROWID, keyed (item, ckey, ord); h points at coords
    A filter is `h IN (SELECT h FROM coords_dim WHERE dim = ? AND label = ?)`: one statement text for every dimension, all bound.
    A collision (two different coordinate sets, one hash) is detected at build time by a second, independent hash and fails the build."""

    licence = "SQLite public domain; Python stdlib"

    def build(self, master: Path, out: Path, meta: dict) -> None:
        import sqlite3

        con = sqlite3.connect(out / "cells.sqlite")
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        con.execute("CREATE TABLE coords(h INTEGER PRIMARY KEY, coords BLOB NOT NULL)")
        con.execute(
            "CREATE TABLE coords_dim(dim TEXT, label TEXT, h INTEGER, PRIMARY KEY (dim, label, h)) WITHOUT ROWID"
        )
        con.execute(
            "CREATE TABLE cell(item TEXT, ckey INTEGER, ord INTEGER, h INTEGER, value REAL, source TEXT, "
            "PRIMARY KEY (item, ckey, ord)) WITHOUT ROWID"
        )
        seen: dict[int, int] = {}  # h -> a second hash of the canonical text, to detect a collision
        last_raw, last_h = None, 0
        for b in sorted_batches(master):
            t = b.to_pydict()
            new_coords, new_dim, cells = [], [], []
            for item, ck, o, raw, v, s in zip(
                t["item"], t["ckey"], t["ord"], t["coords"], t["value"], t["source"], strict=True
            ):
                if raw != last_raw:
                    h, canon, d = coords_hash(raw)
                    chk = int.from_bytes(
                        hashlib.blake2b(canon.encode(), digest_size=8, salt=b"check").digest(), "big", signed=True
                    )
                    prev = seen.get(h)
                    if prev is None:
                        seen[h] = chk
                        new_coords.append((h, canon))
                        new_dim += [(k, x if isinstance(x, str) else json.dumps(x), h) for k, x in d.items()]
                    elif prev != chk:
                        raise RuntimeError(f"hash collision on {h}")
                    last_raw, last_h = raw, h
                cells.append((item, ck, o, last_h, v, s))
            con.executemany("INSERT INTO coords VALUES (?, jsonb(?))", new_coords)
            con.executemany("INSERT INTO coords_dim VALUES (?,?,?)", new_dim)
            con.executemany("INSERT INTO cell VALUES (?,?,?,?,?,?)", cells)
        con.commit()
        con.execute("ANALYZE")
        con.commit()
        con.execute("PRAGMA journal_mode = WAL")
        con.close()

    def open(self, out: Path, meta: dict) -> None:
        import sqlite3

        self.con = sqlite3.connect(f"file:{out / 'cells.sqlite'}?mode=ro", uri=True)

    IN = "h IN (SELECT h FROM coords_dim WHERE dim = ? AND label = ?)"

    def _latest(self, where: str = "") -> str:
        """SQL for (ckey, h, value) of the latest version of each cell of ? (the item); snapshot stores hold just that."""
        return (
            f"SELECT ckey, h, value FROM cell WHERE item = ? {where}"
            if self.snap
            else f"SELECT ckey, h, value, max(ord) FROM cell WHERE item = ? {where} GROUP BY ckey"
        )

    def item(self, item: str) -> list:
        return self.con.execute(
            f"SELECT json(k.coords), c.value FROM ({self._latest()}) c JOIN coords k ON k.h = c.h ORDER BY c.ckey",
            [item],
        ).fetchall()

    def item_where(self, item: str, dim: str, label: str) -> list:
        return self.con.execute(
            f"SELECT json(k.coords), c.value FROM ({self._latest('AND ' + self.IN)}) c JOIN coords k ON k.h = c.h ORDER BY c.ckey",
            [item, dim, label],
        ).fetchall()

    def page(self, item: str, after: int | None, limit: int) -> list:
        lo = -(1 << 63) if after is None else after
        return self.con.execute(
            "SELECT json(k.coords), c.value FROM (SELECT ckey, h, value FROM cell WHERE item = ? AND ckey > ? ORDER BY ckey LIMIT ?) c "
            "JOIN coords k ON k.h = c.h ORDER BY c.ckey",
            [item, lo, limit],
        ).fetchall()

    def page_where(self, item: str, dim: str, label: str, after: int | None, limit: int) -> list:
        lo = -(1 << 63) if after is None else after
        return self.con.execute(
            f"SELECT json(k.coords), c.value FROM (SELECT ckey, h, value FROM cell WHERE item = ? AND ckey > ? AND {self.IN} ORDER BY ckey LIMIT ?) c "
            "JOIN coords k ON k.h = c.h ORDER BY c.ckey",
            [item, lo, dim, label, limit],
        ).fetchall()

    def agg(self, item: str, dim: str) -> list:
        if not dim.replace("_", "").isalnum():
            raise ValueError(f"not a dimension name: {dim!r}")
        return self.con.execute(
            f"SELECT json_extract(k.coords, '$.{dim}') AS g, sum(c.value), count(*) FROM ({self._latest()}) c "
            "JOIN coords k ON k.h = c.h GROUP BY g ORDER BY g",
            [item],
        ).fetchall()


# == RocksDB (LSM key-value) ========================================================
class Rocks(Backend):
    """An LSM key-value store: key = item, 0x00, ckey (order-preserving 8 bytes), ord (4 bytes); value = packed row.
    Apache-2.0 library (RocksDB, Meta) through the rocksdict binding (MIT)."""

    licence = "RocksDB Apache-2.0/GPLv2 (Meta); rocksdict MIT"

    @staticmethod
    def key(item: str, ckey: int, ord_: int | None = None) -> bytes:
        k = item.encode() + b"\x00" + struct.pack(">Q", ckey + (1 << 63))
        return k if ord_ is None else k + struct.pack(">I", ord_)

    @staticmethod
    def pack(coords: str, value: float, source: str) -> bytes:
        c, s = coords.encode(), source.encode()
        return struct.pack(">dHI", value, len(c), len(s)) + c + s

    @staticmethod
    def unpack(b: bytes) -> tuple[str, float, str]:
        value, lc, ls = struct.unpack_from(">dHI", b)
        return b[14 : 14 + lc].decode(), value, b[14 + lc : 14 + lc + ls].decode()

    def _opts(self) -> Any:
        from rocksdict import DBCompressionType, Options

        o = Options(raw_mode=True)
        o.create_if_missing(True)
        o.set_compression_type(DBCompressionType.zstd())
        return o

    def build(self, master: Path, out: Path, meta: dict) -> None:
        from rocksdict import Rdict, WriteBatch

        db = Rdict(str(out / "db"), self._opts())
        for b in sorted_batches(master):
            t = b.to_pydict()
            wb = WriteBatch(raw_mode=True)
            for item, ck, o, co, v, so in zip(
                t["item"], t["ckey"], t["ord"], t["coords"], t["value"], t["source"], strict=True
            ):
                wb.put(self.key(item, ck, o), self.pack(co, v, so))
            db.write(wb)
        db.flush()
        db.compact_range(None, None)
        db.close()

    def open(self, out: Path, meta: dict) -> None:
        from rocksdict import AccessType, Rdict

        self.db = Rdict(str(out / "db"), self._opts(), access_type=AccessType.read_only())

    def _scan(self, prefix: bytes) -> Any:
        it = self.db.iter()
        it.seek(prefix)
        n = len(prefix)
        while it.valid():
            k = it.key()
            if k[:n] != prefix:
                return
            yield k, it.value()
            it.next()

    def _latest_rows(self, item: str) -> Any:
        """(ckey bytes, coords, value) of the last version of each cell, in key order."""
        pre = item.encode() + b"\x00"
        n = len(pre)
        prev_k, prev_v = None, None
        for k, v in self._scan(pre):
            ck = k[n : n + 8]
            if prev_k is not None and ck != prev_k:
                yield prev_k, prev_v
            prev_k, prev_v = ck, v
        if prev_k is not None:
            yield prev_k, prev_v

    def item(self, item: str) -> list:
        return [(c, v) for c, v, _ in (self.unpack(b) for _, b in self._latest_rows(item))]

    def item_where(self, item: str, dim: str, label: str) -> list:
        out = []
        for _, b in self._latest_rows(item):
            c, v, _ = self.unpack(b)
            if label_of(c, dim) == label:
                out.append((c, v))
        return out

    def _from(self, item: str, after: int | None) -> Any:
        """Rows of the item after key `after`, in key order: a seek, then a walk."""
        pre = item.encode() + b"\x00"
        it = self.db.iter()
        it.seek(pre if after is None else self.key(item, after, 0xFFFFFFFF))
        n = len(pre)
        while it.valid():
            k = it.key()
            if k[:n] != pre:
                return
            yield it.value()
            it.next()

    def page(self, item: str, after: int | None, limit: int) -> list:
        out = []
        for b in self._from(item, after):
            c, v, _ = self.unpack(b)
            out.append((c, v))
            if len(out) == limit:
                break
        return out

    def page_where(self, item: str, dim: str, label: str, after: int | None, limit: int) -> list:
        out = []
        for b in self._from(item, after):
            c, v, _ = self.unpack(b)
            if label_of(c, dim) == label:
                out.append((c, v))
                if len(out) == limit:
                    break
        return out

    def cell(self, item: str, ckey: int) -> list:
        out = []
        for k, v in self._scan(self.key(item, ckey)):
            u = self.unpack(v)
            out.append((struct.unpack(">I", k[-4:])[0], u[1], u[2]))
        return out

    def agg(self, item: str, dim: str) -> list:
        import collections

        acc: dict = collections.defaultdict(lambda: [0.0, 0])
        for _, b in self._latest_rows(item):
            c, v, _ = self.unpack(b)
            a = acc[label_of(c, dim)]
            a[0] += v
            a[1] += 1
        return sorted((k, s, n) for k, (s, n) in acc.items())

    def multi(self, items: list[str]) -> list:
        out = []
        for it in sorted(items):
            out += [(it, c, v) for c, v in self.item(it)]
        return out


# == DuckDB native table (the original design) ========================================
class DuckNative(DuckParquet):
    """A persistent DuckDB file: the original store's model, `cell(item, coords VARIANT, ckey, ord, value, source)`."""

    licence = "DuckDB MIT"

    def build(self, master: Path, out: Path, meta: dict) -> None:
        con = duckdb.connect(str(out / "cells.duckdb"))
        con.execute("SET memory_limit = '2GB'")
        con.execute(
            "CREATE TABLE cell(item VARCHAR, coords VARIANT, ckey BIGINT, ord BIGINT, value DOUBLE, source VARCHAR)"
        )
        con.execute(
            "INSERT INTO cell SELECT item, coords::JSON::VARIANT, ckey, ord, value, source FROM read_parquet(?) ORDER BY item, ckey, ord",
            [str(master)],
        )
        con.execute("CHECKPOINT")
        con.close()

    def open(self, out: Path, meta: dict) -> None:
        self.con = duckdb.connect(str(out / "cells.duckdb"), read_only=True)
        self.src = "cell"
        self.variant = True


# == Parquet through DataFusion ======================================================
class DataFusion(Backend):
    """The same Parquet (JSON text coords) read through DataFusion's Python API. Apache Arrow DataFusion (Apache-2.0, ASF)."""

    licence = "Apache DataFusion Apache-2.0 (Apache Software Foundation)"

    def build(self, master: Path, out: Path, meta: dict) -> None:
        DuckParquet(coords="json", rg=self.kw.get("rg", 8192)).build(master, out, meta)

    def open(self, out: Path, meta: dict) -> None:
        from datafusion import SessionContext

        self.ctx = SessionContext()
        self.ctx.register_parquet("p", str(out / "cells.parquet"))

    @staticmethod
    def q(x: str) -> str:
        return "'" + x.replace("'", "''") + "'"

    def _rows(self, sql: str) -> list:
        return self.ctx.sql(sql).to_arrow_table().to_pylist()

    def _cv(self) -> tuple[str, str, str]:
        """(coords expr, value expr, group-by clause): a snapshot row is the cell; versions are resolved by `ord`."""
        if self.snap:
            return "coords", "value", ""
        return "first_value(coords ORDER BY ord DESC)", "first_value(value ORDER BY ord DESC)", "GROUP BY ckey"

    def item(self, item: str) -> list:
        c, v, g = self._cv()
        r = self._rows(f"SELECT {c} c, {v} v FROM p WHERE item = {self.q(item)} {g} ORDER BY ckey")
        return [(x["c"], x["v"]) for x in r]

    def item_where(self, item: str, dim: str, label: str) -> list:
        c, v, g = self._cv()
        pat = self.q('%"' + dim + '":"' + label + '"%')
        r = self._rows(
            f"SELECT {c} c, {v} v FROM p WHERE item = {self.q(item)} AND coords LIKE {pat} {g} ORDER BY ckey"
        )
        return [(x["c"], x["v"]) for x in r]

    def page(self, item: str, after: int | None, limit: int) -> list:
        lo = -(1 << 63) if after is None else int(after)
        r = self._rows(
            f"SELECT coords c, value v FROM p WHERE item = {self.q(item)} AND ckey > {lo} ORDER BY ckey LIMIT {int(limit)}"
        )
        return [(x["c"], x["v"]) for x in r]

    def page_where(self, item: str, dim: str, label: str, after: int | None, limit: int) -> list:
        lo = -(1 << 63) if after is None else int(after)
        pat = self.q('%\\"' + dim + '\\":\\"' + label + '\\"%')
        r = self._rows(
            f"SELECT coords c, value v FROM p WHERE item = {self.q(item)} AND ckey > {lo} AND coords LIKE {pat} "
            f"ORDER BY ckey LIMIT {int(limit)}"
        )
        return [(x["c"], x["v"]) for x in r]

    def cell(self, item: str, ckey: int) -> list:
        r = self._rows(
            f"SELECT ord, value, source FROM p WHERE item = {self.q(item)} AND ckey = {int(ckey)} ORDER BY ord"
        )
        return [(x["ord"], x["value"], x["source"]) for x in r]

    def agg(self, item: str, dim: str) -> list:
        mark = '"' + dim + '":"'
        c, v, g = self._cv()
        r = self._rows(
            f"SELECT g, sum(v) s, count(*) n FROM (SELECT split_part(split_part({c}, {self.q(mark)}, 2), '\"', 1) g, "
            f"{v} v FROM p WHERE item = {self.q(item)} {g}) GROUP BY g ORDER BY g"
        )
        return [(x["g"], x["s"], x["n"]) for x in r]

    def multi(self, items: list[str]) -> list:
        lst = ", ".join(self.q(i) for i in items)
        c, v, g = self._cv()
        grp = "GROUP BY item, ckey" if g else ""
        r = self._rows(f"SELECT item, {c} c, {v} v FROM p WHERE item IN ({lst}) {grp} ORDER BY item, ckey")
        return [(x["item"], x["c"], x["v"]) for x in r]


# == Vortex ===========================================================================
class Vortex(Backend):
    """One Vortex file, same columns, read through vortex-data's scan API with filter pushdown. Apache-2.0; developed by
    SpiralDB, now under the Linux Foundation (check the governance rule before adopting)."""

    licence = "Vortex Apache-2.0 (SpiralDB; Linux Foundation project)"

    def build(self, master: Path, out: Path, meta: dict) -> None:
        import vortex as vx

        first = None
        batches = sorted_batches(master)
        first = next(batches)
        reader = pa.RecordBatchReader.from_batches(first.schema, _chain(first, batches))
        vx.io.write(reader, str(out / "cells.vortex"))

    def open(self, out: Path, meta: dict) -> None:
        import vortex as vx

        self.vx = vx
        self.f = vx.open(str(out / "cells.vortex"))
        self.ex = __import__("vortex.expr", fromlist=["expr"])

    def _eq_item(self, item: str) -> Any:
        return self.ex.eq(self.ex.column("item"), self.ex.literal(self.vx.utf8(), item))

    def _read(self, cols: list[str], expr: Any) -> pa.Table:
        t = self.f.scan(cols, expr=expr).read_all().to_arrow_table()
        # Vortex returns Utf8View strings, which PyArrow cannot `take` from: make them plain strings
        return t.cast(
            pa.schema([(f.name, pa.string() if pa.types.is_string_view(f.type) else f.type) for f in t.schema])
        )

    def _latest(self, item: str, cols: list[str]) -> tuple[pa.Table, Any]:
        import numpy as np

        t = self._read(cols, self._eq_item(item))
        if self.snap:
            return t, np.arange(t.num_rows)
        ck = t["ckey"].to_numpy()
        return t, np.nonzero(np.r_[ck[1:] != ck[:-1], True] if len(ck) else np.array([], dtype=bool))[0]

    def item(self, item: str) -> list:
        t, idx = self._latest(item, ["ckey", "ord", "value", "coords"])
        return list(zip(t["coords"].take(idx).to_pylist(), t["value"].take(idx).to_pylist(), strict=True))

    def item_where(self, item: str, dim: str, label: str) -> list:
        t, idx = self._latest(item, ["ckey", "ord", "value", "coords"])
        keep = pc.match_substring(t["coords"].take(idx), f'"{dim}":"{label}"').to_numpy(zero_copy_only=False)
        idx = idx[keep]
        return list(zip(t["coords"].take(idx).to_pylist(), t["value"].take(idx).to_pylist(), strict=True))

    def _after(self, item: str, after: int | None) -> Any:
        e = self._eq_item(item)
        if after is not None:
            e = self.ex.and_(e, self.ex.gt(self.ex.column("ckey"), self.ex.literal(self.vx.int_(64), int(after))))
        return e

    def page(self, item: str, after: int | None, limit: int) -> list:
        t = self.f.scan(["coords", "value"], expr=self._after(item, after), limit=limit).read_all().to_arrow_table()
        return list(zip(t["coords"].to_pylist(), t["value"].to_pylist(), strict=True))

    def page_where(self, item: str, dim: str, label: str, after: int | None, limit: int) -> list:
        like = self.ex.like(self.ex.column("coords"), self.ex.literal(self.vx.utf8(), f'%"{dim}":"{label}"%'))
        t = (
            self.f.scan(["coords", "value"], expr=self.ex.and_(self._after(item, after), like), limit=limit)
            .read_all()
            .to_arrow_table()
        )
        return list(zip(t["coords"].to_pylist(), t["value"].to_pylist(), strict=True))

    def cell(self, item: str, ckey: int) -> list:
        e = self.ex.and_(
            self._eq_item(item), self.ex.eq(self.ex.column("ckey"), self.ex.literal(self.vx.int_(64), int(ckey)))
        )
        t = self._read(["ord", "value", "source"], e)
        return sorted(zip(t["ord"].to_pylist(), t["value"].to_pylist(), t["source"].to_pylist(), strict=True))

    def agg(self, item: str, dim: str) -> list:
        import collections

        t, idx = self._latest(item, ["ckey", "ord", "value", "coords"])
        acc: dict = collections.defaultdict(lambda: [0.0, 0])
        for c, v in zip(t["coords"].take(idx).to_pylist(), t["value"].take(idx).to_pylist(), strict=True):
            a = acc[label_of(c, dim)]
            a[0] += v
            a[1] += 1
        return sorted((k, s, n) for k, (s, n) in acc.items())

    def multi(self, items: list[str]) -> list:
        out = []
        for it in sorted(items):
            t, idx = self._latest(it, ["ckey", "ord", "value", "coords"])
            out += [
                (it, c, v)
                for c, v in zip(t["coords"].take(idx).to_pylist(), t["value"].take(idx).to_pylist(), strict=True)
            ]
        return out


def _chain(first: Any, rest: Any) -> Any:
    yield first
    yield from rest


# the registry: name -> (class, kwargs)
REGISTRY: dict[str, tuple[type[Backend], dict]] = {
    "duck_pq_variant_8k": (DuckParquet, {"coords": "variant", "rg": 8192}),
    "duck_pq_variant_32k": (DuckParquet, {"coords": "variant", "rg": 32768}),
    "duck_pq_variant_122k": (DuckParquet, {"coords": "variant", "rg": 122880}),
    "duck_pq_json_8k": (DuckParquet, {"coords": "json", "rg": 8192}),
    "arrow_pq_json_8k": (ArrowParquet, {"coords": "json", "rg": 8192}),
    "arrow_pq_wide_8k": (ArrowParquet, {"coords": "wide", "rg": 8192}),
    "sqlite": (SQLite, {}),
    "sqlite_idx": (SQLite, {"index": True}),
    "sqlite_jsonb": (SQLite, {"jsonb": True}),
    "sqlite_jsonb_idx": (SQLite, {"jsonb": True, "index": True}),
    "sqlite_hash": (SQLiteHash, {}),
    "rocksdb": (Rocks, {}),
    "duck_native": (DuckNative, {"coords": "variant"}),
    "datafusion_pq_json_8k": (DataFusion, {"rg": 8192}),
    "vortex": (Vortex, {}),
}


def make(name: str) -> Backend:
    cls, kw = REGISTRY[name]
    b = cls(**kw)
    b.name = name
    return b


def dir_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
