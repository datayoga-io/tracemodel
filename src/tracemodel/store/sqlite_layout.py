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
from .sqlite_coords import ID_BATCH, Shape

HINT_SHARE = 0.2             # a filter that keeps at most this share of a dimension's labels is read through that dimension's index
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




class SqliteLayout(Layout):
    """Cells as integers in the store's SQLite file. See the module's text."""

    name = "sqlite"
    tables = TABLES

    def __init__(self) -> None:
        self._shapes: dict[int, Shape] = {}
        self._made: list[int] = []   # the versions `create_model` registered in the transaction in progress
        self._lock = threading.RLock()

    # == lifecycle ==
    def create(self, tx: Any) -> None:
        for sql in SCHEMA:
            tx.execute(sql)

    def begin(self) -> None:
        for sh in list(self._shapes.values()):
            sh.begin()

    def release(self) -> None:
        self._made.clear()
        for sh in list(self._shapes.values()):
            sh.commit()

    def abort(self) -> None:
        with self._lock:
            for v in self._made:   # the model was never committed, and its version can be given out again
                self._shapes.pop(v, None)
            self._made.clear()
        for sh in list(self._shapes.values()):
            sh.discard()

    # == a model's life ==
    def create_model(self, tx: Any, d: Definition) -> None:
        dims, items = list(d.model.dimensions), list(d.dims)
        sizes = {x: len(d.model.dimensions[x].coords) for x in dims}
        sh = Shape(d.version, dims, items, d.dims, sizes)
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
        sh.indexes_changed()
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
        return _State(tx, d, sh)

    def cell_count(self, tx: Any, version: int) -> int:
        return tx.execute("SELECT count(*) FROM cell WHERE mv = ?", [version]).fetchone()[0]

    def _shape(self, tx: Any, version: int) -> Shape:
        sh = self._shapes.get(version)
        if sh is None:
            row = tx.execute("SELECT dims, items, item_dims, sizes FROM lmodel WHERE mv = ?", [version]).fetchone()
            if row is None:
                raise ValueError(f"the store holds no cells for a model of definition version {version}")
            with self._lock:
                sh = self._shapes.setdefault(version, Shape(version, *map(fastjson.loads, row)))
        return sh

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
            ids = sh.label_ids(tx, pos, labels)
            if not ids:
                empty = True
            filters[pos] = ids
        start_item, start_coord = None, 0
        if after is not None:
            c = sh.find(tx, after)
            if c is None or tx.execute("SELECT 1 FROM cell WHERE mv = ? AND item = ? AND coord_id = ? UNION ALL SELECT 1 FROM calc WHERE mv = ? AND item = ? AND coord_id = ?",
                                       [sh.version, sh.item_id[after[0]], c] * 2).fetchone() is None:   # a cursor names a cell of the model
                raise ValueError(f"{after!r} is not a cursor from this store")
            start_item, start_coord = after[0], c
        if empty:
            return []
        indexed = sh.indexed_dims(tx)
        hint = None
        if filters:
            best = None
            for pos, ids in filters.items():
                n = sh.sizes[sh.dims[pos]]
                share = len(ids) / n if n else 1.0
                if pos in indexed and share <= HINT_SHARE and (best is None or share < best[0]):
                    best = (share, pos)
            hint = None if best is None else best[1]
            keep = 1.0   # the share of an item's cells the filters together keep (taking them as independent)
            for pos, ids in filters.items():
                keep *= max(len(ids) / max(sh.sizes[sh.dims[pos]], 1), 1e-9)
            if best is not None:   # what reading by that filter would cost: the coordinate rows it keeps
                hint_cost = max(1, int(best[0] * tx.execute(f"SELECT coalesce(max(id), 0) FROM {sh.table}").fetchone()[0]))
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
            # Read by the filter's index only when the item is bigger than the filter's rows: an item smaller than that is cheaper to
            # read in key order, testing the filters as it goes (a model of 19,000 small items would otherwise cost every one of them
            # a walk of everything the filter keeps).
            use_hint = False
            if hint is not None:
                size = tx.execute("SELECT max((SELECT count(*) FROM (SELECT 1 FROM cell WHERE mv = ? AND item = ? LIMIT ?)), "
                                  "(SELECT count(*) FROM (SELECT 1 FROM calc WHERE mv = ? AND item = ? LIMIT ?)))",
                                  [sh.version, iid, hint_cost + 1] * 2).fetchone()[0]
                # the index pays when the item is bigger than what the filter keeps and, for a page, when key order would have to look
                # at more rows than that to find `left` matches (it finds one in every `1 / (the filters' combined share)`)
                use_hint = size > hint_cost and (left is None or hint_cost < left / keep)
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

            def frm(table: str, k: str, use_hint: bool = use_hint) -> str:
                if use_hint:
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
        names = sh.names_of(tx, need, writer=False)
        out = []
        for item, r in rows:
            coords = {sh.dims[pos]: names[(pos, label_id)] for pos, label_id in zip(sh.cols[item], r[4:], strict=True)}
            out.append({"item": item, "coords": coords, "v": fastjson.loads(r[1]) if r[1] is not None else None,
                        **({"nil": True} if r[2] else {}), **({"err": r[3]} if r[3] is not None else {})})
        return out

    def _find(self, tx: Any, version: int, key: Key) -> tuple[Shape, int, int] | None:
        sh = self._shape(tx, version)
        c = sh.find(tx, key)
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
            return {"v": fastjson.loads(got[1]) if got[1] else None, **({"err": got[2]} if got[0] == "error" else {}), **({"nil": True} if got[0] == "nil" else {})}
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
        for part in fastjson.batches(rows, ID_BATCH):
            keys = sh.keys_of(tx, [(i, c) for i, c, _v, _s in part], writer=False)
            out += [(k, v, s) for k, (_i, _c, v, s) in zip(keys, part, strict=True)]
        return out

    def check_failures(self, tx: Any, version: int) -> list[tuple[str, str, str | None, str | None]]:
        return tx.execute("SELECT check_id, run_key, why, cells FROM check_run WHERE mv = ? AND NOT passed", [version]).fetchall()


class _State(LayoutState):
    """The calculation's view of a model, and the writer's: queries over the tables of the engine's write transaction."""

    def __init__(self, tx: Any, d: Definition, sh: Shape):
        self.tx, self.d, self.sh = tx, d, sh

    def definition(self) -> Definition:
        return self.d

    # -- the pieces --
    def _res(self, keys: Iterable[Key], create: bool = False) -> list[tuple[Key, int, int]]:
        return self.sh.resolve(self.tx, keys, create)

    def _by_item(self, keys: Iterable[Key]) -> dict[int, dict[int, Key]]:
        """{item id: {coordinate id: key}} of the keys that have a coordinate row."""
        out: dict[int, dict[int, Key]] = {}
        for k, iid, c in self._res(keys):
            out.setdefault(iid, {})[c] = k
        return out

    # -- writing --
    def begin_write(self) -> None:
        c = self.tx
        for t in ("_changed", "_own"):
            c.execute(f"DROP TABLE IF EXISTS temp.{t}")
        c.execute("CREATE TEMP TABLE _changed(item INT, coord INT, PRIMARY KEY (item, coord)) WITHOUT ROWID")
        c.execute("CREATE TEMP TABLE _own(item INT, coord INT, PRIMARY KEY (item, coord)) WITHOUT ROWID")

    def put(self, entries: Iterable[Entry], track: bool) -> int:
        tx, sh, v = self.tx, self.sh, self.sh.version
        new = 0
        for batch in fastjson.batches(entries, ID_BATCH):
            local: dict[tuple[int, ...], int] = {}
            rows: list[tuple[int, int, Entry]] = []
            for e in batch:
                c = sh.coord_id(tx, sh.tuple_of(tx, e.key, True), True, local)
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
                           [(v, *ids[r["key"]], r["state"], fastjson.dumps_or_none(r["value"]), r["err"], r["commit_id"]) for r in w.rows])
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
    def begin_load(self) -> calc.Marks:
        self.tx.execute("DROP TABLE IF EXISTS temp._written")   # cells calculated early as something's input, of the item being worked on
        self.tx.execute("CREATE TEMP TABLE _written(item INT, coord INT, PRIMARY KEY (item, coord)) WITHOUT ROWID")
        return _Marks(self)

    def formula_cells(self, item: str) -> Iterator[Key]:
        iid = self.sh.item_id[item]
        cur = self.tx.execute(f"SELECT coord_id FROM cell WHERE mv = ? AND item = ? AND {_formula()} ORDER BY coord_id", [self.sh.version, iid])
        while rows := cur.fetchmany(ID_BATCH):
            yield from self.sh.keys_of(self.tx, [(iid, c) for (c,) in rows], writer=True)


class _Marks(calc.Marks):
    """The cells worked out early in a batch calculation: a temporary table, so the set is not held in memory."""

    def __init__(self, st: _State):
        self.st = st

    def has(self, key: Key) -> bool:
        got = self.st._res([key])
        return bool(got) and self.st.tx.execute("SELECT 1 FROM _written WHERE item = ? AND coord = ?", [got[0][1], got[0][2]]).fetchone() is not None

    def among(self, keys: Collection[Key]) -> set[Key]:
        out: set[Key] = set()
        for iid, by_coord in self.st._by_item(keys).items():
            for (c,) in self.st.tx.execute("SELECT coord FROM _written WHERE item = ? AND coord IN (SELECT value FROM json_each(?))",
                                           [iid, fastjson.dumps(list(by_coord))]).fetchall():
                out.add(by_coord[c])
        return out

    def add(self, keys: Iterable[Key]) -> None:
        self.st.tx.executemany("INSERT OR IGNORE INTO _written VALUES (?, ?)", [(i, c) for _k, i, c in self.st._res(sorted(set(keys)), create=True)])

    def clear(self, item: str) -> None:
        self.st.tx.execute("DELETE FROM _written WHERE item = ?", [self.st.sh.item_id[item]])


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
        return set(self.st.sh.keys_of(self.st.tx, rows, writer=True))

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
