"""Tracemodel models kept in a DuckDB file, with calculated values kept beside the entered ones.

A file holds any number of models. Each is stored as its parts:

    model(name, title, position, calc_commit)    one row per model; `calc_commit` is the commit its calculated
                                                 values and failing checks are current as of
    dimension / item / check_def                 the definition, one row per part (`def` is a VARIANT)
    commit_info(model, commit_id, message)       the commits, oldest first
    cell(model, item, ckey, value, source, commit_id)
                                                 one row per value ever entered, append-only. `ckey` is the cell's
                                                 labels as a JSON list, in the item's dimension order. A missing cell
                                                 has no row; a cell entered as nil has a row whose value is NULL; a
                                                 cell formula is an object ({"formula": ...}). Latest commit wins.
    calc(model, item, ckey, state, value, err, commit_id)
                                                 the calculated value of a formula cell, one row each time it
                                                 changed. `state` is value, nil, error, missing or entered (a
                                                 tombstone: the cell has no calculated value now).
    edge(model, src_*, dst_*)                    which cell or check run reads which cell: the dependency graph
    check_run(model, check_id, run_key, passed, why, cells, commit_id)
                                                 a check run's result, one row each time it changed

Writing works like Excel. A write adds a commit, finds the cells that read the changed ones through `edge`, calculates
only those (from the stored values of what they read, never replaying commits), and stores their new values and the
affected checks under the new commit, all in one transaction that also sets `calc_commit`. Loading a model is the same
write run as a large batch onto an empty model. Reading never calculates: `read_cells`, `read_cell` and
`check_failures` are queries.
"""

from __future__ import annotations

import itertools
import json
import tempfile
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import tracemodel as tm

from .. import dates, errors
from ..values import NIL
from . import NotCalculated, Store, UnknownModel

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS model(name VARCHAR PRIMARY KEY, title VARCHAR, position INT, calc_commit INT, def_version INT)",
    "CREATE TABLE IF NOT EXISTS dimension(model VARCHAR, position INT, name VARCHAR, def VARIANT)",
    "CREATE TABLE IF NOT EXISTS item(model VARCHAR, position INT, name VARCHAR, def VARIANT)",
    "CREATE TABLE IF NOT EXISTS check_def(model VARCHAR, position INT, id VARCHAR, def VARIANT)",
    "CREATE TABLE IF NOT EXISTS commit_info(model VARCHAR, commit_id INT, message VARCHAR, PRIMARY KEY (model, commit_id))",
    "CREATE TABLE IF NOT EXISTS cell(model VARCHAR, item VARCHAR, ckey VARCHAR, value VARIANT, source VARIANT, commit_id INT)",
    "CREATE TABLE IF NOT EXISTS calc(model VARCHAR, item VARCHAR, ckey VARCHAR, state VARCHAR, value VARIANT, err VARCHAR, commit_id INT)",
    "CREATE TABLE IF NOT EXISTS edge(model VARCHAR, src_item VARCHAR, src_key VARCHAR, dst_kind VARCHAR, dst_item VARCHAR, dst_key VARCHAR)",
    "CREATE TABLE IF NOT EXISTS check_run(model VARCHAR, check_id VARCHAR, run_key VARCHAR, passed BOOLEAN, why VARCHAR, cells VARCHAR, commit_id INT)",
)
TABLES = {"model", "dimension", "item", "check_def", "cell", "commit_info", "calc", "edge", "check_run"}
MAX_CALC_CELLS = 5_000_000   # a calculated item over more combinations than this is refused: an untracked cell would leave its readers wrong
CHUNK = 20_000               # cells calculated together: what bounds a batch's memory
FORMAT = "tracemodel/2"

Key = tuple[str, tuple[str, ...]]   # (item, labels in the item's dim order)

_LOCKS: dict[str, threading.RLock] = {}


def _lock_for(path: Path) -> threading.RLock:
    """One lock per file, so two stores on the same file in a process write one at a time."""
    return _LOCKS.setdefault(str(path.resolve()), threading.RLock())


def ckey(labels: Iterable[str]) -> str:
    """A cell's labels as the text stored in `ckey`."""
    return json.dumps([str(x) for x in labels], separators=(",", ":"), ensure_ascii=False)


@dataclass
class _Definition:
    """A model's definition with no values: what calculating a cell needs besides the values it reads."""

    model: tm.Model
    dims: dict[str, list[str]]
    version: int = 0
    formulas: dict[str, Any] = None   # cell formulas parsed once, by their stored text


class DuckStore(Store):
    """A DuckDB file of models. Opened read-only unless `write=True`, which makes the file if it is missing."""

    def __init__(self, path: str | Path, *, write: bool = False):
        import duckdb

        self.path = Path(path)
        if not write and not self.path.is_file():
            raise FileNotFoundError(f"no DuckDB file at {self.path}")
        self.con = duckdb.connect(str(self.path), read_only=not write,
                                  **({} if write else {"config": {"enable_external_access": False}}))
        if write:
            for sql in SCHEMA:
                self.con.execute(sql)
        tables = {r[0] for r in self.con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
        if not TABLES <= tables:
            raise ValueError(f"{self.path.name} is not a tracemodel DuckDB file (missing {', '.join(sorted(TABLES - tables))})")
        self._lock = _lock_for(self.path)
        self._defs: dict[str, _Definition] = {}

    def close(self) -> None:
        self.con.close()

    # == the definition, without values ==
    def _definition(self, name: str) -> _Definition:
        """The model's definition as a `Model` with no values, kept for this connection. Raises `UnknownModel`."""
        row = self.con.execute("SELECT def_version FROM model WHERE name = ?", [name]).fetchone()
        if row is None:
            raise UnknownModel(name)
        got = self._defs.get(name)
        if got is None or got.version != row[0]:   # another connection may have replaced the model since
            data = self._definition_data(self.con, name)   # the writer's own connection: a cursor sees only what is committed
            got = self._defs[name] = _Definition(tm.Model.from_dict(data), {i["name"]: list(i["dims"]) for i in data["items"]}, row[0], {})
        return got

    # == writing ==
    def import_model(self, name: str, definition: dict[str, Any], values: Iterable[dict[str, Any]], title: str | None = None,
                     commits: list[str] | None = None) -> int:
        """Store a model (`Model.to_dict()` data and `to_jsonl` rows) under `name`, replacing one of that name, and
        calculate it. Returns the number of cells.

        This is a large batch write onto an empty model: the cells go in, then every calculated cell and check is
        worked out in chunks, each from the values it reads, so the model is never held whole.

        `commits` are the messages of its commits, oldest first. A value row may say which one it belongs to
        (`"commit": 1` is the first); a cell entered again in a later commit keeps its earlier values as history."""
        if definition.get("format") != FORMAT:
            raise ValueError(f"not a tracemodel definition (format {definition.get('format')!r}, expected {FORMAT!r})")
        with self._lock:
            c = self.con
            c.execute("BEGIN")
            try:
                kept = c.execute("SELECT position, def_version FROM model WHERE name = ?", [name]).fetchall()   # a re-import keeps its place
                for t, col in (("dimension", "model"), ("item", "model"), ("check_def", "model"), ("cell", "model"),
                               ("commit_info", "model"), ("calc", "model"), ("edge", "model"), ("check_run", "model"),
                               ("model", "name")):
                    c.execute(f"DELETE FROM {t} WHERE {col} = ?", [name])
                self._defs.pop(name, None)
                position = kept[0][0] if kept else c.execute("SELECT coalesce(max(position), 0) + 1 FROM model").fetchone()[0]
                c.execute("INSERT INTO model VALUES (?, ?, ?, NULL, ?)", [name, title or name, position, (kept[0][1] or 0) + 1 if kept else 1])
                for table, key, rows in (("dimension", "name", definition["dimensions"]), ("item", "name", definition["items"]),
                                         ("check_def", "id", definition["checks"])):
                    self._bulk(table, name, [{"position": i, "name": r[key], "def": r} for i, r in enumerate(rows)],
                               [("position", "INT"), ("name", "VARCHAR"), ("def", "VARIANT")])
                dims = {i["name"]: list(i["dims"]) for i in definition["items"]}
                n = self._cells(name, dims, values, commit=None)
                latest = c.execute("SELECT coalesce(max(commit_id), 1) FROM cell WHERE model = ?", [name]).fetchone()[0]
                said = list(commits or [])
                latest = max(latest, len(said))
                for i in range(1, latest + 1):
                    c.execute("INSERT INTO commit_info VALUES (?, ?, ?)", [name, i, said[i - 1] if i <= len(said) else ""])
                self._load_calculated(name, latest)
                c.execute("UPDATE model SET calc_commit = ? WHERE name = ?", [latest, name])
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                self._defs.pop(name, None)
                raise
        return n

    def append(self, name: str, values: Iterable[dict[str, Any]], message: str = "") -> int:
        """Add a commit of `values` (`to_jsonl` rows) to a stored model, and return its number.

        The writer finds the cells that read the changed ones, down the chain, through the stored dependency graph,
        calculates only those from the stored values of what they read, and stores the new values and the checks
        they reach under the new commit. Nothing is replayed and the model is not loaded. Two rows for one cell in the
        same write: the last one counts. All or nothing."""
        rows = list(values)
        with self._lock:
            d = self._definition(name)
            entered = self._validated(d, rows)
            c = self.con
            c.execute("BEGIN")
            try:
                commit = c.execute("SELECT coalesce(max(commit_id), 0) + 1 FROM commit_info WHERE model = ?", [name]).fetchone()[0]
                c.execute("INSERT INTO commit_info VALUES (?, ?, ?)", [name, commit, message])   # the key refuses a taken number
                changed = list(entered)
                had_formula = self._formula_cells(name, changed)
                self._cells(name, d.dims, entered.values(), commit=commit)
                self._recalculate(name, d, commit, changed, had_formula | {k for k, row in entered.items() if "formula" in row})
                c.execute("UPDATE model SET calc_commit = ? WHERE name = ?", [commit, name])
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        return commit

    def _validated(self, d: _Definition, rows: list[dict[str, Any]]) -> dict[Key, dict[str, Any]]:
        """The rows checked as `set_value` checks them (labels, types, dates, formulas), in the form that is stored,
        one per cell: the last of several for the same cell."""
        model, out = d.model, {}
        try:
            for r in rows:
                value = r["formula"] if "formula" in r else r["value"]
                if isinstance(value, dict):   # a formula as stored: {"python": ..., "env": ...}
                    value = tm.model._value_from_data({"formula": value})
                model.set_value(r["line_item"], r["coords"], tm.NIL if value is None else value, r.get("source"))
                key, full = model._key(r["line_item"], r["coords"])
                e = model._entries[key]
                data = e.value.to_data() if isinstance(e.value, tm.formula.FormulaBase) else {"value": None if e.value is NIL else dates.to_json(e.value)}
                out[key] = {"line_item": key[0], "coords": full, "source": e.source, **data}
        finally:
            model.seed(replace=True)   # what set_value recorded was only for checking
        return out

    def _cells(self, name: str, dims: dict[str, list[str]], rows: Iterable[dict[str, Any]], commit: int | None) -> int:
        """Insert cell rows; `commit` None takes each row's own (`"commit"`, default 1)."""
        def stream() -> Iterable[dict[str, Any]]:
            for row in rows:
                item = row["line_item"]
                try:
                    labels = [row["coords"][x] for x in dims[item]]
                except KeyError as e:
                    raise ValueError(f"value for {item!r}: coords {row.get('coords')!r} do not match its dims {dims.get(item)}") from e
                data = {k: v for k, v in row.items() if k not in ("line_item", "coords", "source", "overrides_formula", "commit")}
                yield {"item": item, "ckey": ckey(labels), "value": data if "formula" in data else data["value"],
                       "source": row.get("source"), "commit_id": commit if commit is not None else row.get("commit", 1)}
        return self._bulk("cell", name, stream(), [("item", "VARCHAR"), ("ckey", "VARCHAR"), ("value", "NILVARIANT"),
                                                  ("source", "VARIANT"), ("commit_id", "INT")], order="item")

    def _bulk(self, table: str, name: str, rows: Iterable[dict[str, Any]], columns: list[tuple[str, str]], order: str | None = None) -> int:
        """Insert rows (dicts) into `table` after the model name, through a temporary JSON lines file: a row-by-row
        insert converts each value separately and is two orders of magnitude slower. VARIANT columns come from JSON;
        NILVARIANT also turns a JSON null into SQL NULL (a value entered as nil)."""
        n = 0
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            try:
                for r in rows:
                    f.write(json.dumps({k: r[k] for k, _ in columns}) + "\n")
                    n += 1
            except BaseException:
                f.close()
                Path(f.name).unlink(missing_ok=True)
                raise
        try:
            if n:
                select, spec = [], []
                for col, typ in columns:
                    if typ == "VARIANT":
                        select.append(f"t.{col}::VARIANT")
                    elif typ == "NILVARIANT":
                        select.append(f"CASE WHEN json_type(t.{col}) = 'NULL' THEN NULL ELSE t.{col}::VARIANT END")
                    else:
                        select.append(f"t.{col}")
                    spec.append(f"'{col}': '{'JSON' if 'VARIANT' in typ else typ}'")
                self.con.execute(f"INSERT INTO {table} SELECT ?, {', '.join(select)} FROM read_json('{f.name}', "
                                 f"format='newline_delimited', columns={{{', '.join(spec)}}}) t" + (f" ORDER BY t.{order}" if order else ""), [name])
        finally:
            Path(f.name).unlink(missing_ok=True)
        return n

    # == calculating, as a batch and as a change ==
    def _load_calculated(self, name: str, commit: int) -> None:
        """Calculate a model just loaded: every formula cell and every check run, in chunks. Items go in dependency
        order where that is known, but any order is correct: a chunk calculates what it reads and has not been
        calculated yet."""
        d = self._definition(name)
        model = d.model
        done: set[str] = set()
        written: dict[str, set[str]] = {}

        def settled(k: Key) -> bool:
            return k[0] in done or ckey(k[1]) in written.get(k[0], ())

        formula_cells = self.con.execute(
            "SELECT item, ckey FROM cell WHERE model = ? AND json_type(to_json(value)) = 'OBJECT' "
            "QUALIFY row_number() OVER (PARTITION BY item, ckey ORDER BY commit_id DESC) = 1", [name]).fetchall()
        by_item: dict[str, list[str]] = {}
        for item, k in formula_cells:
            by_item.setdefault(item, []).append(k)

        def cells_of(item: str) -> Iterable[Key]:
            it = model.items[item]
            if it.formula is not None:
                labels = [model.dimensions[x].coords for x in it.dims]
                total = 1
                for x in labels:
                    total *= len(x)
                if total > MAX_CALC_CELLS:
                    raise ValueError(f"{name}: {item} has {total:,} cells to calculate, over the limit of {MAX_CALC_CELLS:,} "
                                     "(raise tracemodel.store.duck.MAX_CALC_CELLS): a cell that is not tracked would leave "
                                     "the cells that read it wrong")
                for combo in itertools.product(*labels):
                    yield item, tuple(str(x) for x in combo)
            for k in by_item.get(item, ()):
                yield item, tuple(json.loads(k))

        for item in _item_order(model):
            if item not in by_item and model.items[item].formula is None:
                done.add(item)
                continue
            seen = written.setdefault(item, set())
            todo = iter(cells_of(item))
            while True:
                batch = list(itertools.islice(todo, CHUNK))
                if not batch:
                    break
                chunk = [k for k in batch if ckey(k[1]) not in seen]   # not already calculated as something's input
                if not chunk:
                    continue
                cell_results, _, reads, _ = self._compute(name, d, set(chunk), [], lambda k: not settled(k))
                cell_results = {k: v for k, v in cell_results.items() if not settled(k)}   # an input calculated early is written once
                _refuse_loops(cell_results, {(i, tuple(json.loads(x))) for i, xs in by_item.items() for x in xs})
                for k in cell_results:
                    written.setdefault(k[0], set()).add(ckey(k[1]))
                self._store_cells(name, commit, cell_results, reads, fresh=True, formula_changed=())
            done.add(item)
            written.pop(item, None)

        for check in model.checks.values():
            runs = [(check.id, at) for at in check.runs()]
            for i in range(0, len(runs), CHUNK):
                _, run_results, _, run_reads = self._compute(name, d, set(), runs[i:i + CHUNK], lambda k: False)
                self._store_runs(name, commit, run_results, run_reads, fresh=True)

    def _recalculate(self, name: str, d: _Definition, commit: int, changed: list[Key], own_formula: set[Key]) -> None:
        """Recalculate what a write of the `changed` cells reaches, and the check runs that read any of it.
        `own_formula` are the changed cells that had a formula of their own or have one now: only their edges change."""
        c = self.con
        c.execute("CREATE OR REPLACE TEMP TABLE _changed(item VARCHAR, ckey VARCHAR)")
        c.execute("INSERT INTO _changed SELECT unnest(?::VARCHAR[]), unnest(?::VARCHAR[])",
                  [[k[0] for k in changed], [ckey(k[1]) for k in changed]])
        c.execute("CREATE OR REPLACE TEMP TABLE _dirty AS WITH RECURSIVE d(item, ckey) AS ("
                  "SELECT item, ckey FROM _changed UNION "
                  "SELECT e.dst_item, e.dst_key FROM edge e JOIN d ON e.src_item = d.item AND e.src_key = d.ckey "
                  "WHERE e.model = ? AND e.dst_kind = 'cell') SELECT item, ckey FROM d", [name])
        dirty = {(i, tuple(json.loads(k))) for i, k in c.execute("SELECT item, ckey FROM _dirty").fetchall()}
        runs = [(cid, dict(json.loads(rk))) for cid, rk in c.execute(
            "SELECT DISTINCT e.dst_item, e.dst_key FROM edge e JOIN _dirty d ON e.src_item = d.item AND e.src_key = d.ckey "
            "WHERE e.model = ? AND e.dst_kind = 'check'", [name]).fetchall()]
        remaining = set(dirty)
        todo = sorted(dirty)
        for i in range(0, len(todo), CHUNK):
            chunk = {k for k in todo[i:i + CHUNK] if k in remaining}
            if not chunk:
                continue
            cell_results, _, reads, _ = self._compute(name, d, chunk, [], lambda k: k in remaining)
            remaining.difference_update(cell_results)
            _refuse_loops(cell_results, own_formula)
            # a cell whose own formula was written or replaced gets its edges rewritten; the others keep theirs
            self._store_cells(name, commit, cell_results, reads, fresh=False,
                              formula_changed=own_formula & set(cell_results))
        for i in range(0, len(runs), CHUNK):
            _, run_results, _, run_reads = self._compute(name, d, set(), runs[i:i + CHUNK], lambda k: k in remaining)
            self._store_runs(name, commit, run_results, run_reads, fresh=False)

    def _compute(self, name: str, d: _Definition, cells: set[Key], runs: list[tuple[str, dict[str, str]]],
                 unsettled: Callable[[Key], bool]):
        """Calculate `cells` and the check `runs`, each from the values it reads, loaded from the file.

        What a cell reads comes from its formula's source, so it is known without values. An input is an entered
        value (loaded), or a formula cell: if it is `unsettled` (not yet calculated this write) or errored it is
        calculated too, else its stored value is loaded. Returns (results by cell, results by run, reads by cell,
        reads by run); a cell result is (state, value or message), a run result is None when it passed, else
        (why, cells)."""
        model = d.model
        model.seed(replace=True)
        kinds: dict[Key, tuple] = {}
        targets: set[Key] = set()
        reads: dict[Key, list[Key]] = {}
        seeded_calc: set[Key] = set()
        pending_targets = set(cells)
        run_reads: dict[tuple[str, str], list[Key]] = {}
        pending_inputs: set[Key] = set()
        for cid, at in runs:
            rr = model.check_reads(cid, at)
            run_reads[(cid, json.dumps(list(at.items())))] = rr
            pending_inputs |= set(rr)
        while pending_targets or pending_inputs:
            unknown = (pending_targets | pending_inputs) - kinds.keys()
            self._classify(name, d, unknown, kinds)
            new_targets: set[Key] = set()
            for k in pending_targets:
                if kinds[k][0] in ("formula", "item") and k not in targets:
                    new_targets.add(k)
            need_calc: set[Key] = set()
            for k in pending_inputs:
                if kinds[k][0] in ("formula", "item") and k not in targets and k not in seeded_calc:
                    if unsettled(k):
                        new_targets.add(k)
                    else:
                        need_calc.add(k)
            for k, state, value in self._calc_rows(name, d, need_calc):
                if state == "error":
                    new_targets.add(k)
                else:
                    model.seed(calculated=[(k[0], dict(zip(model.items[k[0]].dims, k[1])), value)])
                    seeded_calc.add(k)
            targets |= new_targets
            pending_targets, pending_inputs = set(), set()
            for k in new_targets:
                r = model.cell_reads(k[0], **dict(zip(model.items[k[0]].dims, k[1])))
                reads[k] = r
                pending_inputs |= {x for x in r if x not in kinds}
        cell_results: dict[Key, tuple[str, Any]] = {}
        for k in cells | targets:
            coords = dict(zip(model.items[k[0]].dims, k[1]))
            if k not in targets:   # a changed cell that is entered: it has no calculated value
                cell_results[k] = ("entered", None)
                continue
            try:
                v = model.get(k[0], **coords)
                cell_results[k] = ("nil", None) if v is tm.NIL else ("value", _plain(v))
            except errors.MissingValue:
                cell_results[k] = ("missing", None)
            except Exception as e:   # noqa: BLE001 - a formula can fail any way Python can; that is the cell's error
                cell_results[k] = ("error", f"{type(e).__name__}: {e}")
        run_results: dict[tuple[str, str], tuple[str, list[dict[str, Any]]] | None] = {}
        for cid, at in runs:
            r = model.run_check(cid, at)
            if r.passed:
                run_results[(cid, json.dumps(list(at.items())))] = None
            else:
                direct = [x for x in r.cells if all(r.at.get(dd) == v for dd, v in x.coords.items())]
                shown = r.missing or direct or r.cells[:1]
                run_results[(cid, json.dumps(list(at.items())))] = (_why(r), [{"item": x.item, "coords": x.coords} for x in shown])
        return cell_results, run_results, reads, run_reads

    def _classify(self, name: str, d: _Definition, keys: set[Key], kinds: dict[Key, tuple]) -> None:
        """What each cell is: ("entered", value), ("formula", the cell's own formula), ("item",) when the item's
        formula calculates it, or ("none",). Entered values and cell formulas are put in the model."""
        model = d.model
        by_item: dict[str, list[Key]] = {}
        for k in keys:
            by_item.setdefault(k[0], []).append(k)
        for item, ks in by_item.items():
            dtype = model.items[item].dtype
            rows = {r[0]: r for r in self.con.execute(
                "SELECT ckey, to_json(value), value IS NULL, coalesce(json_type(to_json(value)) = 'OBJECT', false) FROM cell "
                "WHERE model = ? AND item = ? AND ckey IN (SELECT unnest(?::VARCHAR[])) "
                "QUALIFY row_number() OVER (PARTITION BY ckey ORDER BY commit_id DESC) = 1",
                [name, item, [ckey(k[1]) for k in ks]]).fetchall()}
            dims = model.items[item].dims
            for k in ks:
                row = rows.get(ckey(k[1]))
                coords = dict(zip(dims, k[1]))
                if row is None:
                    kinds[k] = ("item",) if model.items[item].formula is not None else ("none",)
                elif row[3]:
                    text = row[1]
                    f = d.formulas.get(text)
                    if f is None:
                        if len(d.formulas) > 5000:
                            d.formulas.clear()
                        f = d.formulas[text] = tm.model._value_from_data(json.loads(text))
                    kinds[k] = ("formula", f)
                    model.seed(entered=[(item, coords, f)])
                else:
                    v = NIL if row[2] else _decode(dtype, json.loads(row[1]), f"{item}{coords}")
                    kinds[k] = ("entered", v)
                    model.seed(entered=[(item, coords, v)])

    def _calc_rows(self, name: str, d: _Definition, keys: set[Key]) -> list[tuple[Key, str, Any]]:
        """The stored calculated value of each cell: (key, state, value ready to seed). No row is a missing cell."""
        model = d.model
        by_item: dict[str, list[Key]] = {}
        for k in keys:
            by_item.setdefault(k[0], []).append(k)
        out = []
        for item, ks in by_item.items():
            dtype = model.items[item].dtype
            rows = {r[0]: r for r in self.con.execute(
                "SELECT ckey, state, to_json(value), value IS NULL FROM calc WHERE model = ? AND item = ? "
                "AND ckey IN (SELECT unnest(?::VARCHAR[])) "
                "QUALIFY row_number() OVER (PARTITION BY ckey ORDER BY commit_id DESC) = 1",
                [name, item, [ckey(k[1]) for k in ks]]).fetchall()}
            for k in ks:
                row = rows.get(ckey(k[1]))
                if row is None or row[1] in ("missing", "entered"):
                    out.append((k, "missing", None))
                elif row[1] == "error":
                    out.append((k, "error", None))
                elif row[1] == "nil":
                    out.append((k, "nil", NIL))
                else:
                    out.append((k, "value", _decode(dtype, json.loads(row[2]), item)))
        return out

    def _formula_cells(self, name: str, keys: list[Key]) -> set[Key]:
        """Which of these cells hold a formula of their own now (before the write)."""
        by_item: dict[str, list[Key]] = {}
        for k in keys:
            by_item.setdefault(k[0], []).append(k)
        out: set[Key] = set()
        for item, ks in by_item.items():
            for kk, obj in self.con.execute(
                    "SELECT ckey, coalesce(json_type(to_json(value)) = 'OBJECT', false) FROM cell "
                    "WHERE model = ? AND item = ? AND ckey IN (SELECT unnest(?::VARCHAR[])) "
                    "QUALIFY row_number() OVER (PARTITION BY ckey ORDER BY commit_id DESC) = 1", [name, item, [ckey(k[1]) for k in ks]]).fetchall():
                if obj:
                    out.add((item, tuple(json.loads(kk))))
        return out

    def _drop_edges(self, name: str, keys: set[Key]) -> None:
        self.con.execute("CREATE OR REPLACE TEMP TABLE _gone(item VARCHAR, ckey VARCHAR)")
        self.con.execute("INSERT INTO _gone SELECT unnest(?::VARCHAR[]), unnest(?::VARCHAR[])",
                         [[k[0] for k in keys], [ckey(k[1]) for k in keys]])
        self.con.execute("DELETE FROM edge WHERE model = ? AND dst_kind = 'cell' AND (dst_item, dst_key) IN (SELECT item, ckey FROM _gone)", [name])

    def _store_cells(self, name: str, commit: int, results: dict[Key, tuple[str, Any]], reads: dict[Key, list[Key]],
                     fresh: bool, formula_changed: Iterable[Key]) -> None:
        """Write calculated values (only those that changed) and the dependency edges of the cells with a formula of
        their own that changed; a batch writes every edge, a change only those, because the others do not change."""
        prior: dict[Key, tuple[str, Any]] = {}
        if not fresh:
            by_item: dict[str, list[Key]] = {}
            for k in results:
                by_item.setdefault(k[0], []).append(k)
            for item, ks in by_item.items():
                for kk, state, v, err in self.con.execute(
                        "SELECT ckey, state, to_json(value), err FROM calc WHERE model = ? AND item = ? "
                        "AND ckey IN (SELECT unnest(?::VARCHAR[])) "
                        "QUALIFY row_number() OVER (PARTITION BY ckey ORDER BY commit_id DESC) = 1",
                        [name, item, [ckey(k[1]) for k in ks]]).fetchall():
                    prior[(item, tuple(json.loads(kk)))] = (state, err if state == "error" else (json.loads(v) if v else None))
        rows = []
        for k, (state, value) in results.items():
            before = prior.get(k)
            if state in ("missing", "entered"):
                if before is None or before[0] in ("missing", "entered"):
                    continue   # no calculated value, and none was kept
            elif before is not None and before[0] == state and before[1] == value:
                continue
            rows.append({"item": k[0], "ckey": ckey(k[1]), "state": state, "value": value if state == "value" else None,
                         "err": value if state == "error" else None, "commit_id": commit})
        self._bulk("calc", name, rows, [("item", "VARCHAR"), ("ckey", "VARCHAR"), ("state", "VARCHAR"), ("value", "NILVARIANT"),
                                       ("err", "VARCHAR"), ("commit_id", "INT")], order="item")
        formula_changed = set(formula_changed)
        written = [k for k in results if fresh or k in formula_changed]
        if not fresh and formula_changed:
            self._drop_edges(name, formula_changed)
        edges = [{"src_item": s[0], "src_key": ckey(s[1]), "dst_kind": "cell", "dst_item": k[0], "dst_key": ckey(k[1])}
                 for k in written for s in reads.get(k, ())]
        self._bulk("edge", name, edges, [("src_item", "VARCHAR"), ("src_key", "VARCHAR"), ("dst_kind", "VARCHAR"),
                                        ("dst_item", "VARCHAR"), ("dst_key", "VARCHAR")], order="src_item")

    def _store_runs(self, name: str, commit: int, results: dict[tuple[str, str], Any], reads: dict[tuple[str, str], list[Key]],
                    fresh: bool) -> None:
        """Write check results that changed, and (for a batch) the edges from the cells each run reads."""
        prior: dict[tuple[str, str], tuple[bool, str, str]] = {}
        if not fresh:
            by_check: dict[str, list[str]] = {}
            for cid, rk in results:
                by_check.setdefault(cid, []).append(rk)
            for cid, rks in by_check.items():
                for rk, passed, why, cells in self.con.execute(
                        "SELECT run_key, passed, why, cells FROM check_run WHERE model = ? AND check_id = ? "
                        "AND run_key IN (SELECT unnest(?::VARCHAR[])) "
                        "QUALIFY row_number() OVER (PARTITION BY run_key ORDER BY commit_id DESC) = 1", [name, cid, rks]).fetchall():
                    prior[(cid, rk)] = (passed, why, cells)
        rows = []
        for (cid, rk), failure in results.items():
            before = prior.get((cid, rk))
            if failure is None:
                if before is not None and not before[0]:
                    rows.append({"check_id": cid, "run_key": rk, "passed": True, "why": None, "cells": None, "commit_id": commit})
            else:
                why, cells = failure
                text = json.dumps(cells)
                if before is None or before[0] or before[1] != why or before[2] != text:
                    rows.append({"check_id": cid, "run_key": rk, "passed": False, "why": why, "cells": text, "commit_id": commit})
        self._bulk("check_run", name, rows, [("check_id", "VARCHAR"), ("run_key", "VARCHAR"), ("passed", "BOOLEAN"),
                                            ("why", "VARCHAR"), ("cells", "VARCHAR"), ("commit_id", "INT")])
        if fresh:
            edges = [{"src_item": s[0], "src_key": ckey(s[1]), "dst_kind": "check", "dst_item": cid, "dst_key": rk}
                     for (cid, rk), rr in reads.items() for s in rr]
            self._bulk("edge", name, edges, [("src_item", "VARCHAR"), ("src_key", "VARCHAR"), ("dst_kind", "VARCHAR"),
                                            ("dst_item", "VARCHAR"), ("dst_key", "VARCHAR")], order="src_item")

    # == reading ==
    def models(self) -> list[dict[str, Any]]:
        """The models in the file: name, title and how big each is."""
        rows = self.con.cursor().execute(
            "SELECT m.name, m.title, "
            "(SELECT count(*) FROM dimension d WHERE d.model = m.name), (SELECT count(*) FROM item i WHERE i.model = m.name), "
            "(SELECT count(*) FROM check_def c WHERE c.model = m.name), (SELECT count(*) FROM cell c WHERE c.model = m.name) "
            "FROM model m ORDER BY m.position, m.name").fetchall()
        return [{"name": n, "title": t, "dimensions": d, "items": i, "checks": c, "cells": v} for n, t, d, i, c, v in rows]

    def definition(self, name: str) -> dict[str, Any]:
        return self._definition_data(self.con.cursor(), name)

    def _definition_data(self, cur: Any, name: str) -> dict[str, Any]:
        if not cur.execute("SELECT 1 FROM model WHERE name = ?", [name]).fetchall():
            raise UnknownModel(name)

        def parts(table: str) -> list[Any]:
            return [json.loads(r[0]) for r in cur.execute(f"SELECT to_json(def) FROM {table} WHERE model = ? ORDER BY position", [name]).fetchall()]

        return {"format": FORMAT, "dimensions": parts("dimension"), "items": parts("item"), "checks": parts("check_def")}

    def _dims(self, cur: Any, name: str, items: Iterable[str] | None = None) -> dict[str, list[str]]:
        """The dimensions of items (default: all), in order: what turns a stored `ckey` back into coords."""
        if items is None:
            rows = cur.execute("SELECT name, to_json(def) FROM item WHERE model = ?", [name]).fetchall()
        else:
            rows = cur.execute("SELECT name, to_json(def) FROM item WHERE model = ? AND name IN (SELECT unnest(?::VARCHAR[]))",
                               [name, list(items)]).fetchall()
        return {n: list(json.loads(d)["dims"]) for n, d in rows}

    def cells(self, name: str, commit: int | None = None) -> list[dict[str, Any]]:
        """The latest value of each cell, as the rows of a values file; or the cells entered in one commit."""
        cur = self.con.cursor()
        if not cur.execute("SELECT 1 FROM model WHERE name = ?", [name]).fetchall():
            raise UnknownModel(name)
        dims = self._dims(cur, name)
        where, params = ("AND commit_id = ?", [name, commit]) if commit is not None else ("", [name])
        rows = cur.execute(
            f"SELECT item, ckey, to_json(value), to_json(source), value IS NULL FROM cell WHERE model = ? {where} "
            "QUALIFY row_number() OVER (PARTITION BY item, ckey ORDER BY commit_id DESC) = 1", params).fetchall()
        out = []
        for item, k, value, source, nil in rows:
            v = None if nil else json.loads(value)
            row = {"line_item": item, "coords": dict(zip(dims[item], json.loads(k))), "source": json.loads(source) if source else None}
            out.append(row | (v if isinstance(v, dict) else {"value": v}))
        return out

    def commits(self, name: str) -> list[tuple[int, str]]:
        """The model's commits, oldest first, as (id, message)."""
        rows = self.con.cursor().execute("SELECT commit_id, message FROM commit_info WHERE model = ? ORDER BY commit_id", [name]).fetchall()
        return [(i, m or "") for i, m in rows] or [(1, "")]

    # == asking, without loading the model ==
    def _current(self, cur: Any, name: str) -> None:
        """Refuse a model whose calculated values are not current as of its latest commit."""
        row = cur.execute("SELECT calc_commit, (SELECT max(commit_id) FROM commit_info c WHERE c.model = m.name) "
                          "FROM model m WHERE name = ?", [name]).fetchone()
        if row is None:
            raise UnknownModel(name)
        if row[0] is None or (row[1] is not None and row[0] < row[1]):
            raise NotCalculated(f"{name}: calculated values are current as of commit {row[0]}, the latest is {row[1]}")

    def read_cells(self, name: str, items: Iterable[str]) -> list[dict[str, Any]]:
        """The cells of `items`, entered and calculated, each as `{item, coords, v}` (and `nil` for a cell entered or
        calculated as nil, `err` for a formula that could not be worked out). Only those rows are read."""
        wanted = list(items)
        cur = self.con.cursor()
        self._current(cur, name)
        if not wanted:
            return []
        dims = self._dims(cur, name, wanted)
        entered, out = set(), []
        for item, k, value, nil in cur.execute(
                "SELECT item, ckey, to_json(value), value IS NULL FROM cell WHERE model = ? AND item IN (SELECT unnest(?::VARCHAR[])) "
                "QUALIFY row_number() OVER (PARTITION BY item, ckey ORDER BY commit_id DESC) = 1", [name, wanted]).fetchall():
            v = None if nil else json.loads(value)
            if isinstance(v, dict) and "formula" in v:
                continue   # a formula of its own: its value is in `calc`
            entered.add((item, k))
            out.append({"item": item, "coords": dict(zip(dims[item], json.loads(k))), "v": v, **({"nil": True} if nil else {})})
        for item, k, state, value, err in cur.execute(
                "SELECT item, ckey, state, to_json(value), err FROM calc WHERE model = ? AND item IN (SELECT unnest(?::VARCHAR[])) "
                "QUALIFY row_number() OVER (PARTITION BY item, ckey ORDER BY commit_id DESC) = 1", [name, wanted]).fetchall():
            if state in ("missing", "entered") or (item, k) in entered:
                continue
            out.append({"item": item, "coords": dict(zip(dims[item], json.loads(k))), "v": json.loads(value) if value else None,
                        **({"nil": True} if state == "nil" else {}), **({"err": err} if state == "error" else {})})
        return out

    def read_cell(self, name: str, item: str, coords: dict[str, str]) -> dict[str, Any]:
        """One cell with what is behind it: its history (every value entered, oldest first, with its source and commit),
        or, when calculated, its formula and the cells it reads with their current values."""
        cur = self.con.cursor()
        self._current(cur, name)
        row = cur.execute("SELECT to_json(def) FROM item WHERE model = ? AND name = ?", [name, item]).fetchone()
        if row is None:
            raise UnknownModel(f"{name}: no item {item!r}")
        definition = json.loads(row[0])
        if set(coords) != set(definition["dims"]):
            raise ValueError(f"{item} takes coords for ({', '.join(definition['dims'])}), got ({', '.join(coords)})")
        k = ckey(str(coords[x]) for x in definition["dims"])
        messages = dict(self.commits(name))
        history = [{"commit": c, "message": messages.get(c, ""), "value": None if nil else json.loads(v), "nil": bool(nil),
                    "source": json.loads(src) if src else None}
                   for c, v, src, nil in cur.execute(
                       "SELECT commit_id, to_json(value), to_json(source), value IS NULL FROM cell WHERE model = ? AND item = ? AND ckey = ? "
                       "ORDER BY commit_id", [name, item, k]).fetchall()]
        last = history[-1] if history else None
        own = last["value"] if last and isinstance(last["value"], dict) else None
        out: dict[str, Any] = {"item": item, "coords": coords, "history": history,
                               "formula": _formula_text(own["formula"]) if own else _formula_text(definition.get("formula"))}
        if own is not None or (last is None and definition.get("formula") is not None):   # calculated: by its own formula or the item's
            calc = cur.execute("SELECT state, to_json(value), err FROM calc WHERE model = ? AND item = ? AND ckey = ? "
                               "ORDER BY commit_id DESC LIMIT 1", [name, item, k]).fetchall()
            state, value, err = calc[0] if calc else ("missing", None, None)
            out |= {"kind": "calc", "v": json.loads(value) if value else None, "err": err, "reads": [],
                    **({"nil": True} if state == "nil" else {})}
            with self._lock:   # the definition model is shared with the writer
                model = self._definition(name).model
                model.seed(replace=True)
                if own is not None:
                    model.seed(entered=[(item, coords, tm.model._value_from_data({"formula": own["formula"]}))])
                reads = model.cell_reads(item, **{x: str(coords[x]) for x in definition["dims"]})
                model.seed(replace=True)
                sources = [(s_item, dict(zip(model.items[s_item].dims, s_labels)), s_labels) for s_item, s_labels in reads]
            for s_item, s_coords, s_labels in sources:
                out["reads"].append({"item": s_item, "coords": s_coords, **self._latest(cur, name, s_item, ckey(s_labels))})
            return out
        out |= {"kind": "entered", "v": last["value"] if last else None, **({"nil": True} if last and last["nil"] else {}),
                "source": last["source"] if last else None}
        return out

    def _latest(self, cur: Any, name: str, item: str, k: str) -> dict[str, Any]:
        """The current value of one cell, entered or calculated: {"v": ...}."""
        r = cur.execute("SELECT to_json(value), value IS NULL FROM cell WHERE model = ? AND item = ? AND ckey = ? "
                        "ORDER BY commit_id DESC LIMIT 1", [name, item, k]).fetchall()
        if r and not (r[0][0] and r[0][0].startswith("{")):
            return {"v": None if r[0][1] else json.loads(r[0][0]), **({"nil": True} if r[0][1] else {})}
        c = cur.execute("SELECT state, to_json(value), err FROM calc WHERE model = ? AND item = ? AND ckey = ? "
                        "ORDER BY commit_id DESC LIMIT 1", [name, item, k]).fetchall()
        if c and c[0][0] not in ("missing", "entered"):
            return {"v": json.loads(c[0][1]) if c[0][1] else None, **({"err": c[0][2]} if c[0][0] == "error" else {})}
        return {"v": None}

    def check_failures(self, name: str) -> list[dict[str, Any]]:
        """The failing runs of the model's checks as of its latest commit: `{check_id, at, why, cells}`."""
        cur = self.con.cursor()
        self._current(cur, name)
        return [{"check_id": c, "at": dict(json.loads(rk)), "why": why, "cells": json.loads(cells)}
                for c, rk, why, cells in cur.execute(
                    "SELECT check_id, run_key, why, cells FROM ("
                    "SELECT *, row_number() OVER (PARTITION BY check_id, run_key ORDER BY commit_id DESC) AS r FROM check_run WHERE model = ?"
                    ") WHERE r = 1 AND NOT passed", [name]).fetchall()]


def _refuse_loops(results: dict[Key, tuple[str, Any]], formula_cells: set[Key]) -> None:
    """A cell formula that reads itself through other cells is a mistake in what was written: refuse the write, as
    `set_value` refuses it in a model."""
    for k in formula_cells:
        state = results.get(k)
        if state is not None and state[0] == "error" and "circular formula" in str(state[1]):
            raise errors.DefinitionError(str(state[1]).split(": ", 1)[-1])


def _plain(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (date, datetime)) else v


def _decode(dtype: type, v: Any, where: str) -> Any:
    """A stored value as the model holds it: a date or datetime item's text becomes a date again."""
    if v is not None and dtype in dates.TEMPORAL:
        return dates.coerce(dtype, v, where)
    return v


def _formula_text(f: Any) -> str | None:
    if isinstance(f, dict):
        return f.get("python") or f.get("source")
    return f


def _item_order(model: tm.Model) -> list[str]:
    """Items with the ones a formula reads first, as far as the formulas say; any order is correct, this keeps a
    batch from calculating items out of turn."""
    deps: dict[str, set[str]] = {}
    for name, item in model.items.items():
        reads: set[str] = set()
        if item.formula is not None:
            try:
                template = model._template(item.formula, item)
            except errors.TraceModelError:
                template = None
            reads = {c.item.name for c in template.cells} if template is not None else set()
        deps[name] = reads - {name}
    order: list[str] = []
    seen: set[str] = set()
    for root in model.items:
        if root in seen:
            continue
        seen.add(root)
        stack = [(root, iter(sorted(deps[root])))]
        while stack:
            node, it = stack[-1]
            for nxt in it:
                if nxt in deps and nxt not in seen:
                    seen.add(nxt)
                    stack.append((nxt, iter(sorted(deps[nxt]))))
                    break
            else:
                order.append(node)
                stack.pop()
    return order


def _why(r: Any) -> str:
    """Why a failing check run fails, in a sentence."""
    if r.error:
        return r.error
    if r.missing:
        return "; ".join(f"{c.item} {', '.join(f'{d}={v}' for d, v in c.coords.items())} has no value" for c in r.missing)
    if r.lhs is not None and r.rhs is not None:
        return f"{r.lhs:g} against {r.rhs:g}" if isinstance(r.lhs, (int, float)) else f"{r.lhs} against {r.rhs}"
    return "the rule does not hold"
