"""The SQLite layout: a model's cells as small integers, in the store's own file.

A cell's labels are stored once. Each dimension has a dictionary of its labels (`label`: an id, the label, and its `rank`, its
position in the dimension's own order), each distinct set of labels is one row of the model's coordinate table, and a cell is
just a number beside a reference to it:

    lmodel(mv, dims, items, item_dims, sizes)   the shape of each model (its dimensions, items and label counts), so a read never
                                          builds the Model
    label(mv, dim, id, label, rank)       the labels of each dimension. An id is given when a label is first used and never reused,
                                          so ids say nothing about order: a range over an ordered dimension is a join on `rank`.
    coord_<mv>(id, d0, d1, ...)           one row per distinct coordinate set of a model: the label id for each dimension of the
                                          model (0 where an item has no such dimension). A row is made when a set is first used, so
                                          the cells of one fact sit together. One index per filtered dimension.
    cell(mv, item, coord_id, value, commit_id)       the current entered value of each cell
    version(mv, item, coord_id, commit_id, value, source)   every value ever entered, append-only
    calc(mv, item, coord_id, state, value, err, commit_id)  the current calculated value of each formula cell
    edge(mv, src_item, src_coord, dst_item, dst_coord)      which cell reads which
    check_edge(mv, src_item, src_coord, check_id, run_key)  which check run reads which cell
    check_run(mv, check_id, run_key, passed, why, cells, commit_id)

`mv` is the model's definition version, which is unique and never reused, and an item is its position in the definition. The
coordinate tables hold a measure's cells once per set however many items share it: seven measures of one fact are seven small rows
and one coordinate row. Cells are read in the order their coordinates were first stored (a page of an item is a key range of
the cell table), and a filter on a dimension is a seek on that dimension's index of the coordinate table.

Values are JSON text; a value that is a JSON object is a cell formula.
"""

from __future__ import annotations

import threading
from collections.abc import Collection, Iterable, Iterator, Mapping
from typing import Any

from ..values import NIL
from . import calc, fastjson
from .calc import CellWrites, Definition, Key, RunWrites
from .layout import Entry, Layout, LayoutState

BATCH = 5000                 # rows to an insert
HINT_SHARE = 0.2             # a filter that keeps at most this share of a dimension's labels is read through that dimension's index
MAX_MEMO = 1_000_000         # label ids kept in memory per model
IN_LITERALS = 2000           # a filter with more labels than this is passed as a JSON list

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS lmodel(mv INTEGER PRIMARY KEY, dims TEXT, items TEXT, item_dims TEXT, sizes TEXT)",
    "CREATE TABLE IF NOT EXISTS label(mv INT, dim INT, id INT, label TEXT, rank INT, PRIMARY KEY (mv, dim, id)) WITHOUT ROWID",
    "CREATE UNIQUE INDEX IF NOT EXISTS label_by_name ON label(mv, dim, label)",
    "CREATE INDEX IF NOT EXISTS label_by_rank ON label(mv, dim, rank)",
    "CREATE TABLE IF NOT EXISTS cell(mv INT, item INT, coord_id INT, value TEXT, commit_id INT, PRIMARY KEY (mv, item, coord_id)) WITHOUT ROWID",
    ("CREATE TABLE IF NOT EXISTS version(mv INT, item INT, coord_id INT, commit_id INT, value TEXT, source TEXT, "
     "PRIMARY KEY (mv, item, coord_id, commit_id)) WITHOUT ROWID"),
    ("CREATE TABLE IF NOT EXISTS calc(mv INT, item INT, coord_id INT, state TEXT, value TEXT, err TEXT, commit_id INT, "
     "PRIMARY KEY (mv, item, coord_id)) WITHOUT ROWID"),
    ("CREATE TABLE IF NOT EXISTS edge(mv INT, src_item INT, src_coord INT, dst_item INT, dst_coord INT, "
     "PRIMARY KEY (mv, src_item, src_coord, dst_item, dst_coord)) WITHOUT ROWID"),
    "CREATE INDEX IF NOT EXISTS edge_dst ON edge(mv, dst_item, dst_coord)",
    ("CREATE TABLE IF NOT EXISTS check_edge(mv INT, src_item INT, src_coord INT, check_id TEXT, run_key TEXT, "
     "PRIMARY KEY (mv, src_item, src_coord, check_id, run_key)) WITHOUT ROWID"),
    ("CREATE TABLE IF NOT EXISTS check_run(mv INT, check_id TEXT, run_key TEXT, passed INT, why TEXT, cells TEXT, commit_id INT, "
     "PRIMARY KEY (mv, check_id, run_key)) WITHOUT ROWID"),
)
TABLES = frozenset({"lmodel", "label", "cell", "version", "calc", "edge", "check_edge", "check_run"})


def _formula(alias: str = "") -> str:
    return f"coalesce(json_type({alias}value), '') = 'object'"


_batches = fastjson.batches
_json = fastjson.dumps_or_none


class _Shape:
    """What a layout knows of one model (one definition version): the order of its dimensions and items, and the labels it has seen."""

    def __init__(self, version: int, dims: list[str], items: list[str], item_dims: dict[str, list[str]], sizes: dict[str, int]):
        self.version = version
        self.model: Any = None          # the `Model`, known to a writer (it ranks the labels it gives ids to), never to a read
        self.dims, self.items, self.sizes = dims, items, sizes
        self.dim_pos = {n: i for i, n in enumerate(dims)}
        self.item_id = {n: i + 1 for i, n in enumerate(items)}
        self.item_name = {i: n for n, i in self.item_id.items()}
        self.cols = {it: [self.dim_pos[x] for x in item_dims[it]] for it in items}
        self.ncols = max(len(dims), 1)
        self.table = f"coord_{version}"
        self.select = f"SELECT id FROM {self.table} WHERE " + " AND ".join(f"d{i} = ?" for i in range(self.ncols))
        self.insert = f"INSERT INTO {self.table}(" + ", ".join(f"d{i}" for i in range(self.ncols)) + ") VALUES (" + ", ".join("?" * self.ncols) + ")"
        self.ids: dict[tuple[int, str], int] = {}          # (dimension, label) -> id, as committed
        self.names: dict[tuple[int, int], str] = {}        # (dimension, id) -> label, as committed
        self.new_ids: dict[tuple[int, str], int] = {}      # the same, made by the write in progress (until it commits)
        self.new_names: dict[tuple[int, int], str] = {}
        self.next_id: dict[int, int] = {}
        self.ranks: dict[int, dict[str, int]] = {}
        self.indexed: set[int] | None = None

    def rank(self, pos: int, label: str) -> int:
        r = self.ranks.get(pos)
        if r is None:
            r = self.ranks[pos] = {str(x): i + 1 for i, x in enumerate(self.model.dimensions[self.dims[pos]].coords)}
        return r.get(label, len(r) + 1)


class SqliteLayout(Layout):
    """Cells as integers in the store's SQLite file. See the module's text."""

    name = "sqlite"
    tables = TABLES

    def __init__(self) -> None:
        self._shapes: dict[int, _Shape] = {}
        self._made: list[int] = []   # the versions `create_model` registered in the transaction in progress
        self._lock = threading.RLock()

    # == lifecycle ==
    def create(self, tx: Any) -> None:
        for sql in SCHEMA:
            tx.execute(sql)

    def begin(self) -> None:
        for sh in list(self._shapes.values()):
            sh.next_id.clear()   # another process may have given out ids since: read the next from the file

    def release(self) -> None:
        self._made.clear()
        for sh in list(self._shapes.values()):
            if sh.new_ids or sh.new_names:
                if len(sh.ids) > MAX_MEMO:
                    sh.ids.clear()
                if len(sh.names) > MAX_MEMO:
                    sh.names.clear()
                sh.ids.update(sh.new_ids)
                sh.names.update(sh.new_names)
                sh.new_ids.clear()
                sh.new_names.clear()

    def abort(self) -> None:
        with self._lock:
            for v in self._made:   # the model was never committed, and its version can be given out again
                self._shapes.pop(v, None)
            self._made.clear()
        for sh in list(self._shapes.values()):
            sh.new_ids.clear()
            sh.new_names.clear()
            sh.next_id.clear()

    # == a model's life ==
    def create_model(self, tx: Any, d: Definition) -> None:
        dims, items = list(d.model.dimensions), list(d.dims)
        sizes = {x: len(d.model.dimensions[x].coords) for x in dims}
        sh = _Shape(d.version, dims, items, d.dims, sizes)
        sh.model = d.model
        tx.execute("INSERT OR REPLACE INTO lmodel VALUES (?, ?, ?, ?, ?)",
                   [d.version, fastjson.dumps(dims), fastjson.dumps(items), fastjson.dumps(d.dims), fastjson.dumps(sizes)])
        tx.execute(f"DROP TABLE IF EXISTS {sh.table}")
        tx.execute(f"CREATE TABLE {sh.table}(id INTEGER PRIMARY KEY, " + ", ".join(f"d{i} INT NOT NULL" for i in range(sh.ncols)) + ")")
        tx.execute(f"CREATE UNIQUE INDEX {sh.table}_u ON {sh.table}(" + ", ".join(f"d{i}" for i in range(sh.ncols)) + ")")
        with self._lock:
            self._shapes[d.version] = sh
            self._made.append(d.version)

    def finish_model(self, tx: Any, d: Definition, index_dimensions: Collection[str] | None) -> None:
        """An index on each dimension's label ids, made once per dimension; then statistics, which the planner needs to use them."""
        sh = self._shape(tx, d.version)
        want = set(sh.dims) if index_dimensions is None else set(sh.dims) & set(index_dimensions)
        for pos in sorted(sh.dim_pos[x] for x in want):
            tx.execute(f"CREATE INDEX IF NOT EXISTS {sh.table}_x{pos} ON {sh.table}(d{pos})")
        sh.indexed = None
        tx.execute("PRAGMA analysis_limit = 2000")
        tx.execute("ANALYZE")

    def drop_model(self, tx: Any, version: int) -> None:
        for t in sorted(TABLES):   # every table of the layout has an `mv` column
            tx.execute(f"DELETE FROM {t} WHERE mv = ?", [version])
        tx.execute(f"DROP TABLE IF EXISTS coord_{int(version)}")
        with self._lock:
            self._shapes.pop(version, None)

    def state(self, tx: Any, d: Definition) -> LayoutState:
        sh = self._shape(tx, d.version)
        sh.model = d.model
        return _State(self, tx, d, sh)

    def cell_count(self, tx: Any, version: int) -> int:
        return tx.execute("SELECT count(*) FROM cell WHERE mv = ?", [version]).fetchone()[0]

    def _shape(self, tx: Any, version: int) -> _Shape:
        sh = self._shapes.get(version)
        if sh is None:
            row = tx.execute("SELECT dims, items, item_dims, sizes FROM lmodel WHERE mv = ?", [version]).fetchone()
            if row is None:
                raise ValueError(f"the store holds no cells for a model of definition version {version}")
            with self._lock:
                sh = self._shapes.setdefault(version, _Shape(version, *map(fastjson.loads, row)))
        return sh

    # == labels and coordinates ==
    def _label_id(self, tx: Any, sh: _Shape, pos: int, label: str, create: bool, writer: bool = True) -> int | None:
        k = (pos, label)
        v = sh.ids.get(k) or sh.new_ids.get(k)
        if v is not None:
            return v
        row = tx.execute("SELECT id FROM label WHERE mv = ? AND dim = ? AND label = ?", [sh.version, pos, label]).fetchone()
        if row is not None:
            if writer:
                sh.new_ids[k] = row[0]   # as seen by a write: not known to be committed
            else:
                if len(sh.ids) > MAX_MEMO:
                    sh.ids.clear()
                sh.ids[k] = row[0]
            return row[0]
        if not create:
            return None
        nxt = sh.next_id.get(pos)
        if nxt is None:
            nxt = tx.execute("SELECT coalesce(max(id), 0) + 1 FROM label WHERE mv = ? AND dim = ?", [sh.version, pos]).fetchone()[0]
        sh.next_id[pos] = nxt + 1
        tx.execute("INSERT INTO label VALUES (?, ?, ?, ?, ?)", [sh.version, pos, nxt, label, sh.rank(pos, label)])
        sh.new_ids[k] = nxt
        sh.new_names[(pos, nxt)] = label
        return nxt

    def _tuple(self, tx: Any, sh: _Shape, key: Key, create: bool, writer: bool = True) -> tuple[int, ...] | None:
        item, labels = key
        cols = sh.cols.get(item)
        if cols is None:
            raise ValueError(f"no item {item!r}")
        t = [0] * sh.ncols
        for pos, label in zip(cols, labels, strict=True):
            i = self._label_id(tx, sh, pos, label, create, writer)
            if i is None:
                return None
            t[pos] = i
        return tuple(t)

    @staticmethod
    def _coord(tx: Any, sh: _Shape, t: tuple[int, ...], create: bool, local: dict[tuple[int, ...], int]) -> int | None:
        v = local.get(t)
        if v is not None:
            return v
        row = tx.execute(sh.select, t).fetchone()
        if row is not None:
            v = row[0]
        elif create:
            v = tx.execute(sh.insert, t).lastrowid
        else:
            return None
        local[t] = v
        return v

    def _resolve(self, tx: Any, sh: _Shape, keys: Iterable[Key], create: bool) -> list[tuple[Key, int, int]]:
        """(key, item id, coordinate id) for each key that has a coordinate row (every one, with `create`)."""
        local: dict[tuple[int, ...], int] = {}
        out = []
        for k in keys:
            t = self._tuple(tx, sh, k, create)
            if t is None:
                continue
            c = self._coord(tx, sh, t, create, local)
            if c is not None:
                out.append((k, sh.item_id[k[0]], c))
        return out

    def _names(self, tx: Any, sh: _Shape, need: dict[int, set[int]], writer: bool) -> dict[tuple[int, int], str]:
        """The labels of these (dimension, id) pairs, from the memo or the file. The memo is a cache, so the answer is returned, never
        read back from it."""
        out: dict[tuple[int, int], str] = {}
        for pos, ids in need.items():
            miss = []
            for i in ids:
                v = sh.names.get((pos, i))
                if v is None:
                    v = sh.new_names.get((pos, i))
                if v is None:
                    miss.append(i)
                else:
                    out[(pos, i)] = v
            for i in range(0, len(miss), BATCH):
                part = miss[i:i + BATCH]
                got = tx.execute("SELECT id, label FROM label WHERE mv = ? AND dim = ? AND id IN (SELECT value FROM json_each(?))",
                                 [sh.version, pos, fastjson.dumps(part)]).fetchall()
                found = {(pos, j): lab for j, lab in got}
                out.update(found)
                if writer:
                    sh.new_names.update(found)
                else:
                    if len(sh.names) > MAX_MEMO:
                        sh.names.clear()
                    sh.names.update(found)
        return out

    def _keys(self, tx: Any, sh: _Shape, pairs: list[tuple[int, int]], writer: bool) -> list[Key]:
        """The keys of (item id, coordinate id) pairs, in the same order."""
        rows: dict[int, tuple[int, ...]] = {}
        ids = sorted({c for _, c in pairs})
        cols = ", ".join(f"d{i}" for i in range(sh.ncols))
        for i in range(0, len(ids), BATCH):
            for r in tx.execute(f"SELECT id, {cols} FROM {sh.table} WHERE id IN (SELECT value FROM json_each(?))", [fastjson.dumps(ids[i:i + BATCH])]):
                rows[r[0]] = r[1:]
        need: dict[int, set[int]] = {}
        for item_id, c in pairs:
            row = rows[c]
            for pos in sh.cols[sh.item_name[item_id]]:
                need.setdefault(pos, set()).add(row[pos])
        names = self._names(tx, sh, need, writer)
        out = []
        for item_id, c in pairs:
            item = sh.item_name[item_id]
            row = rows[c]
            out.append((item, tuple(names[(pos, row[pos])] for pos in sh.cols[item])))
        return out

    def _label_ids(self, tx: Any, sh: _Shape, pos: int, labels: Iterable[str]) -> list[int]:
        """The ids of the labels of a dimension that have been used (an unused label has no cells)."""
        labs = sorted(set(labels))
        found: list[int] = []
        for i in range(0, len(labs), BATCH):
            found += [r[0] for r in tx.execute("SELECT id FROM label WHERE mv = ? AND dim = ? AND label IN (SELECT value FROM json_each(?))",
                                               [sh.version, pos, fastjson.dumps(labs[i:i + BATCH])])]
        return found

    def _indexed(self, tx: Any, sh: _Shape) -> set[int]:
        if sh.indexed is None:
            names = {r[0] for r in tx.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE ?", [f"{sh.table}_x%"])}
            sh.indexed = {int(n.rsplit("_x", 1)[1]) for n in names}
        return sh.indexed

    # == reading ==
    def read_cells(self, tx: Any, version: int, items: Collection[str], where: Mapping[str, list[str]], after: Key | None,
                   limit: int | None) -> list[dict[str, Any]]:
        sh = self._shape(tx, version)
        wanted = sorted(set(items))
        # the dimensions to filter on, as ids; a dimension the model does not have, or a label never used, keeps nothing
        filters: dict[int, list[int]] = {}
        empty = False
        for dim, labels in where.items():
            pos = sh.dim_pos.get(dim)
            if pos is None:
                empty = True
                continue
            ids = self._label_ids(tx, sh, pos, labels)
            if not ids:
                empty = True
            filters[pos] = ids
        start_item, start_coord = None, 0
        if after is not None:
            t = self._tuple(tx, sh, after, create=False, writer=False) if after[0] in sh.cols else None
            c = None if t is None else self._coord(tx, sh, t, False, {})
            if c is None:
                raise ValueError(f"{after!r} is not a cursor from this store")
            start_item, start_coord = after[0], c
        if empty:
            return []
        indexed = self._indexed(tx, sh)
        hint = None
        if filters:
            best = None
            for pos, ids in filters.items():
                n = sh.sizes[sh.dims[pos]]
                share = len(ids) / n if n else 1.0
                if pos in indexed and share <= HINT_SHARE and (best is None or share < best[0]):
                    best = (share, pos)
            hint = None if best is None else best[1]
        rows: list[tuple[str, tuple[Any, ...]]] = []
        for item in wanted:
            iid = sh.item_id.get(item)
            if iid is None or (start_item is not None and item < start_item):
                continue
            left = None if limit is None else limit - len(rows)
            if left is not None and left <= 0:
                break
            cols = sh.cols[item]
            if any(pos not in cols for pos in filters):   # a cell with no such dimension is left out
                continue
            args: dict[str, Any] = {"v": sh.version, "i": iid, "limit": left}
            conds = []
            for n, (pos, ids) in enumerate(filters.items()):
                if len(ids) <= IN_LITERALS:
                    conds.append(f"c.d{pos} IN ({','.join(map(str, ids))})")
                else:
                    conds.append(f"c.d{pos} IN (SELECT value FROM json_each(:f{n}))")
                    args[f"f{n}"] = fastjson.dumps(ids)
            page = ""
            if start_item == item:
                page, args["a"] = " AND {k}.coord_id > :a", start_coord
            order = " ORDER BY {k}.coord_id LIMIT :limit" if left is not None else ""
            sel = "".join(f", c.d{pos}" for pos in cols)
            cond = "".join(" AND " + x for x in conds)

            def frm(table: str, k: str) -> str:
                if hint is not None:
                    return f"{sh.table} c INDEXED BY {sh.table}_x{hint} CROSS JOIN {table} {k} ON {k}.mv = :v AND {k}.item = :i AND {k}.coord_id = c.id"
                return f"{table} {k} CROSS JOIN {sh.table} c ON c.id = {k}.coord_id"   # no hint: read the item in key order and test the filters

            entered = tx.execute(
                f"SELECT e.coord_id, e.value, e.value IS NULL, NULL{sel} FROM {frm('cell', 'e')} "
                f"WHERE e.mv = :v AND e.item = :i AND NOT {_formula('e.')}{cond}{page.format(k='e')}{order.format(k='e')}", args).fetchall()
            calculated = tx.execute(
                f"SELECT k.coord_id, k.value, k.state = 'nil', CASE WHEN k.state = 'error' THEN k.err END{sel} FROM {frm('calc', 'k')} "
                "WHERE k.mv = :v AND k.item = :i AND k.state NOT IN ('missing', 'entered')"
                " AND NOT EXISTS (SELECT 1 FROM cell e WHERE e.mv = k.mv AND e.item = k.item AND e.coord_id = k.coord_id "
                f"AND NOT {_formula('e.')}){cond}{page.format(k='k')}{order.format(k='k')}", args).fetchall()
            merged = sorted(entered + calculated, key=lambda r: r[0])   # one statement over both would read the item in order instead of seeking
            rows += [(item, r) for r in (merged if left is None else merged[:left])]
        need: dict[int, set[int]] = {}
        for item, r in rows:
            for pos, label_id in zip(sh.cols[item], r[4:], strict=True):
                need.setdefault(pos, set()).add(label_id)
        names = self._names(tx, sh, need, writer=False)
        out = []
        for item, r in rows:
            coords = {sh.dims[pos]: names[(pos, label_id)] for pos, label_id in zip(sh.cols[item], r[4:], strict=True)}
            out.append({"item": item, "coords": coords, "v": fastjson.loads(r[1]) if r[1] is not None else None,
                        **({"nil": True} if r[2] else {}), **({"err": r[3]} if r[3] is not None else {})})
        return out

    def _find(self, tx: Any, version: int, key: Key) -> tuple[_Shape, int, int] | None:
        sh = self._shape(tx, version)
        t = self._tuple(tx, sh, key, create=False, writer=False)
        c = None if t is None else self._coord(tx, sh, t, False, {})
        return None if c is None else (sh, sh.item_id[key[0]], c)

    def history(self, tx: Any, version: int, key: Key) -> list[tuple[int, str | None, str | None]]:
        found = self._find(tx, version, key)
        if found is None:
            return []
        sh, iid, c = found
        return tx.execute("SELECT commit_id, value, source FROM version WHERE mv = ? AND item = ? AND coord_id = ? ORDER BY commit_id",
                          [sh.version, iid, c]).fetchall()

    def current(self, tx: Any, version: int, key: Key) -> dict[str, Any]:
        found = self._find(tx, version, key)
        if found is None:
            return {"v": None}
        sh, iid, c = found
        r = tx.execute(f"SELECT value, {_formula()} FROM cell WHERE mv = ? AND item = ? AND coord_id = ?", [sh.version, iid, c]).fetchone()
        if r and not r[1]:
            return {"v": None if r[0] is None else fastjson.loads(r[0]), **({"nil": True} if r[0] is None else {})}
        got = tx.execute("SELECT state, value, err FROM calc WHERE mv = ? AND item = ? AND coord_id = ?", [sh.version, iid, c]).fetchone()
        if got and got[0] not in ("missing", "entered"):
            return {"v": fastjson.loads(got[1]) if got[1] else None, **({"err": got[2]} if got[0] == "error" else {})}
        return {"v": None}

    def calc_state(self, tx: Any, version: int, key: Key) -> tuple[str, str | None, str | None] | None:
        found = self._find(tx, version, key)
        if found is None:
            return None
        sh, iid, c = found
        return tx.execute("SELECT state, value, err FROM calc WHERE mv = ? AND item = ? AND coord_id = ?", [sh.version, iid, c]).fetchone()

    def entries(self, tx: Any, version: int, commit: int | None) -> list[tuple[Key, str | None, str | None]]:
        sh = self._shape(tx, version)
        if commit is not None:
            rows = tx.execute("SELECT item, coord_id, value, source FROM version WHERE mv = ? AND commit_id = ? ORDER BY item, coord_id",
                              [sh.version, commit]).fetchall()
        else:
            rows = tx.execute("SELECT c.item, c.coord_id, c.value, v.source FROM cell c JOIN version v ON v.mv = c.mv AND v.item = c.item "
                              "AND v.coord_id = c.coord_id AND v.commit_id = c.commit_id WHERE c.mv = ? ORDER BY c.item, c.coord_id", [sh.version]).fetchall()
        out: list[tuple[Key, str | None, str | None]] = []
        for part in _batches(rows, BATCH):
            keys = self._keys(tx, sh, [(i, c) for i, c, _v, _s in part], writer=False)
            out += [(k, v, s) for k, (_i, _c, v, s) in zip(keys, part, strict=True)]
        return out

    def check_failures(self, tx: Any, version: int) -> list[tuple[str, str, str | None, str | None]]:
        return tx.execute("SELECT check_id, run_key, why, cells FROM check_run WHERE mv = ? AND NOT passed", [version]).fetchall()


class _State(LayoutState):
    """The calculation's view of a model, and the writer's: queries over the tables of the engine's write transaction."""

    def __init__(self, layout: SqliteLayout, tx: Any, d: Definition, sh: _Shape):
        self.L, self.tx, self.d, self.sh = layout, tx, d, sh

    def definition(self) -> Definition:
        return self.d

    # -- the pieces --
    def _res(self, keys: Iterable[Key], create: bool = False) -> list[tuple[Key, int, int]]:
        return self.L._resolve(self.tx, self.sh, keys, create)

    def _by_item(self, keys: Iterable[Key]) -> dict[int, dict[int, Key]]:
        """{item id: {coordinate id: key}} of the keys that have a coordinate row."""
        out: dict[int, dict[int, Key]] = {}
        for k, iid, c in self._res(keys):
            out.setdefault(iid, {})[c] = k
        return out

    # -- writing --
    def begin_write(self) -> None:
        c = self.tx
        for t in ("_changed", "_own", "_dirty", "_runs"):
            c.execute(f"DROP TABLE IF EXISTS temp.{t}")
        c.execute("CREATE TEMP TABLE _changed(item INT, coord INT, PRIMARY KEY (item, coord)) WITHOUT ROWID")
        c.execute("CREATE TEMP TABLE _own(item INT, coord INT, PRIMARY KEY (item, coord)) WITHOUT ROWID")

    def put(self, entries: Iterable[Entry], track: bool) -> int:
        tx, sh, v = self.tx, self.sh, self.sh.version
        new = 0
        for batch in _batches(entries, BATCH):
            local: dict[tuple[int, ...], int] = {}
            rows: list[tuple[int, int, Entry]] = []
            for e in batch:
                c = self.L._coord(tx, sh, self.L._tuple(tx, sh, e.key, True), True, local)
                rows.append((sh.item_id[e.key[0]], c, e))
            if track:
                known, formulas = self._prior(rows)
                new += len({(i, c) for i, c, _e in rows}) - known
                own = formulas | {(i, c) for i, c, e in rows if e.value is not None and e.value[:1] == "{"}
                tx.executemany("INSERT OR IGNORE INTO _changed VALUES (?, ?)", [(i, c) for i, c, _e in rows])
                tx.executemany("INSERT OR IGNORE INTO _own VALUES (?, ?)", sorted(own))
            tx.executemany("INSERT OR REPLACE INTO version VALUES (?, ?, ?, ?, ?, ?)", [(v, i, c, e.commit, e.value, e.source) for i, c, e in rows])
            tx.executemany("INSERT INTO cell VALUES (?, ?, ?, ?, ?) ON CONFLICT(mv, item, coord_id) DO UPDATE SET value = excluded.value, "
                           "commit_id = excluded.commit_id WHERE excluded.commit_id >= cell.commit_id", [(v, i, c, e.value, e.commit) for i, c, e in rows])
        return new

    def _prior(self, rows: list[tuple[int, int, Entry]]) -> tuple[int, set[tuple[int, int]]]:
        """Of these cells: how many have a value now, and which of those hold a formula of their own."""
        known, formulas = 0, set()
        by_item: dict[int, list[int]] = {}
        for i, c, _e in rows:
            by_item.setdefault(i, []).append(c)
        for i, cs in by_item.items():
            for c, own in self.tx.execute(f"SELECT coord_id, {_formula()} FROM cell WHERE mv = ? AND item = ? AND coord_id IN (SELECT value FROM json_each(?))",
                                          [self.sh.version, i, fastjson.dumps(cs)]).fetchall():
                known += 1
                if own:
                    formulas.add((i, c))
        return known, formulas

    def apply(self, w: CellWrites | RunWrites) -> None:
        tx, v = self.tx, self.sh.version
        if isinstance(w, CellWrites):
            ids = {k: (i, c) for k, i, c in self._res(sorted({r["key"] for r in w.rows}), create=True)}   # sorted: ids do not depend on hash order
            tx.executemany("INSERT INTO calc VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(mv, item, coord_id) DO UPDATE SET state = excluded.state, "
                           "value = excluded.value, err = excluded.err, commit_id = excluded.commit_id",
                           [(v, *ids[r["key"]], r["state"], _json(r["value"]), r["err"], r["commit_id"]) for r in w.rows])
            if w.drop_edges_to:
                tx.executemany("DELETE FROM edge WHERE mv = ? AND dst_item = ? AND dst_coord = ?", [(v, i, c) for _k, i, c in self._res(w.drop_edges_to)])
            pairs = {k: (i, c) for k, i, c in self._res(sorted({k for e in w.edges for k in e}), create=True)}
            tx.executemany("INSERT OR IGNORE INTO edge VALUES (?, ?, ?, ?, ?)", [(v, *pairs[s], *pairs[k]) for s, k in w.edges])
        else:
            tx.executemany("INSERT OR REPLACE INTO check_run VALUES (?, ?, ?, ?, ?, ?, ?)",
                           [(v, r["check_id"], r["run_key"], int(r["passed"]), r["why"], r["cells"], r["commit_id"]) for r in w.rows])
            pairs = {k: (i, c) for k, i, c in self._res(sorted({e[0] for e in w.edges}), create=True)}
            tx.executemany("INSERT OR IGNORE INTO check_edge VALUES (?, ?, ?, ?, ?)", [(v, *pairs[s], cid, rk) for s, cid, rk in w.edges])

    # -- what calc asks --
    def entered(self, keys: Collection[Key]) -> dict[Key, Any]:
        out: dict[Key, Any] = {}
        for iid, by_coord in self._by_item(keys).items():
            for c, text, obj in self.tx.execute(
                    f"SELECT coord_id, value, {_formula()} FROM cell WHERE mv = ? AND item = ? AND coord_id IN (SELECT value FROM json_each(?))",
                    [self.sh.version, iid, fastjson.dumps(list(by_coord))]).fetchall():
                out[by_coord[c]] = NIL if text is None and not obj else fastjson.loads(text)
        return out

    def calculated(self, keys: Collection[Key]) -> dict[Key, tuple[str, Any]]:
        out: dict[Key, tuple[str, Any]] = {}
        for iid, by_coord in self._by_item(keys).items():
            for c, state, val, err in self.tx.execute(
                    "SELECT coord_id, state, value, err FROM calc WHERE mv = ? AND item = ? AND coord_id IN (SELECT value FROM json_each(?))",
                    [self.sh.version, iid, fastjson.dumps(list(by_coord))]).fetchall():
                out[by_coord[c]] = (state, err if state == "error" else (fastjson.loads(val) if val else None))
        return out

    def dirty(self) -> calc.Dirty:
        tx, v = self.tx, self.sh.version
        for t in ("_dirty", "_runs"):
            tx.execute(f"DROP TABLE IF EXISTS temp.{t}")
        tx.execute("CREATE TEMP TABLE _dirty(item INT, coord INT, done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (item, coord)) WITHOUT ROWID")
        tx.execute("INSERT INTO _dirty(item, coord) WITH RECURSIVE d(item, coord) AS ("
                   "SELECT item, coord FROM _changed UNION "
                   "SELECT e.dst_item, e.dst_coord FROM edge e JOIN d ON e.src_item = d.item AND e.src_coord = d.coord WHERE e.mv = ?) "
                   "SELECT item, coord FROM d", [v])
        tx.execute("CREATE TEMP TABLE _runs(id INTEGER PRIMARY KEY, check_id TEXT, run_key TEXT)")
        tx.execute("INSERT INTO _runs(check_id, run_key) SELECT DISTINCT e.check_id, e.run_key FROM check_edge e JOIN _dirty d "
                   "ON e.src_item = d.item AND e.src_coord = d.coord WHERE e.mv = ?", [v])
        return _Dirty(self)

    def check_runs(self, keys: Collection[tuple[str, str]]) -> dict[tuple[str, str], tuple[bool, str | None, str | None]]:
        by_check: dict[str, list[str]] = {}
        for cid, rk in keys:
            by_check.setdefault(cid, []).append(rk)
        out = {}
        for cid, rks in by_check.items():
            for rk, passed, why, cells in self.tx.execute(
                    "SELECT run_key, passed, why, cells FROM check_run WHERE mv = ? AND check_id = ? AND run_key IN (SELECT value FROM json_each(?))",
                    [self.sh.version, cid, fastjson.dumps(rks)]).fetchall():
                out[(cid, rk)] = (bool(passed), why, cells)
        return out

    # -- what calc.load asks --
    def begin_load(self) -> None:
        self.tx.execute("DROP TABLE IF EXISTS temp._written")   # cells calculated early as something's input, of the item being worked on
        self.tx.execute("CREATE TEMP TABLE _written(item INT, coord INT, PRIMARY KEY (item, coord)) WITHOUT ROWID")

    def has_formulas(self, item: str) -> bool:
        iid = self.sh.item_id[item]
        return self.tx.execute(f"SELECT 1 FROM cell WHERE mv = ? AND item = ? AND {_formula()} LIMIT 1", [self.sh.version, iid]).fetchone() is not None

    def is_formula(self, key: Key) -> bool:
        got = self._res([key])
        return bool(got) and self.tx.execute(f"SELECT 1 FROM cell WHERE mv = ? AND item = ? AND coord_id = ? AND {_formula()}",
                                             [self.sh.version, got[0][1], got[0][2]]).fetchone() is not None

    def formula_cells(self, item: str) -> Iterator[Key]:
        iid = self.sh.item_id[item]
        cur = self.tx.execute(f"SELECT coord_id FROM cell WHERE mv = ? AND item = ? AND {_formula()} ORDER BY coord_id", [self.sh.version, iid])
        while rows := cur.fetchmany(BATCH):
            yield from self.L._keys(self.tx, self.sh, [(iid, c) for (c,) in rows], writer=True)

    def early(self, keys: Collection[Key]) -> set[Key]:
        out: set[Key] = set()
        for iid, by_coord in self._by_item(keys).items():
            for (c,) in self.tx.execute("SELECT coord FROM _written WHERE item = ? AND coord IN (SELECT value FROM json_each(?))",
                                        [iid, fastjson.dumps(list(by_coord))]).fetchall():
                out.add(by_coord[c])
        return out

    def is_early(self, key: Key) -> bool:
        got = self._res([key])
        return bool(got) and self.tx.execute("SELECT 1 FROM _written WHERE item = ? AND coord = ?", [got[0][1], got[0][2]]).fetchone() is not None

    def mark_early(self, keys: Iterable[Key]) -> None:
        self.tx.executemany("INSERT OR IGNORE INTO _written VALUES (?, ?)", [(i, c) for _k, i, c in self._res(sorted(set(keys)), create=True)])

    def clear_early(self, item: str) -> None:
        self.tx.execute("DELETE FROM _written WHERE item = ?", [self.sh.item_id[item]])


class _Dirty(calc.Dirty):
    """The cells a write reaches, kept in a temporary table and handed out a chunk at a time."""

    def __init__(self, st: _State):
        self.st = st
        self._after = (0, 0)

    def next(self, n: int) -> set[Key]:
        rows = self.st.tx.execute("SELECT item, coord FROM _dirty WHERE done = 0 AND (item, coord) > (?, ?) ORDER BY item, coord LIMIT ?",
                                  [*self._after, n]).fetchall()
        if rows:
            self._after = rows[-1]
        return set(self.st.L._keys(self.st.tx, self.st.sh, rows, writer=True))

    def unsettled(self, key: Key) -> bool:
        got = self.st._res([key])
        return bool(got) and self.st.tx.execute("SELECT 1 FROM _dirty WHERE item = ? AND coord = ? AND done = 0", [got[0][1], got[0][2]]).fetchone() is not None

    def settle(self, keys: Iterable[Key]) -> None:
        self.st.tx.executemany("UPDATE _dirty SET done = 1 WHERE item = ? AND coord = ?", [(i, c) for _k, i, c in self.st._res(keys)])

    def own(self, keys: Collection[Key]) -> set[Key]:
        out: set[Key] = set()
        for iid, by_coord in self.st._by_item(keys).items():
            for (c,) in self.st.tx.execute("SELECT coord FROM _own WHERE item = ? AND coord IN (SELECT value FROM json_each(?))",
                                           [iid, fastjson.dumps(list(by_coord))]).fetchall():
                out.add(by_coord[c])
        return out

    def runs(self, n: int) -> Iterator[list[calc.Run]]:
        last = 0
        while rows := self.st.tx.execute("SELECT id, check_id, run_key FROM _runs WHERE id > ? ORDER BY id LIMIT ?", [last, n]).fetchall():
            last = rows[-1][0]
            yield [(cid, dict(fastjson.loads(rk))) for _i, cid, rk in rows]


__all__ = ["SqliteLayout"]
