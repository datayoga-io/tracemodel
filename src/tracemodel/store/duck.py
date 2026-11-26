"""Models kept in a DuckDB file: the first `Store` backend.

A file holds any number of models. Each is stored as its parts, in the shapes the definition and values files use:

    model(name, title, position)                 one row per model
    dimension(model, position, name, def)        one row per dimension; `def` is a VARIANT (labels, hierarchy, attrs)
    item(model, position, name, def)             one row per item (dimensions, type, pointer target, formula text, attrs)
    check_def(model, position, id, def)          one row per check
    commit_info(model, commit_id, message)       the commits, oldest first; a file without them is one commit
    cell(model, item, coords, value, source, commit_id)
                                                 one row per value ever entered, append-only. `coords` and `source` are
                                                 VARIANTs, so a model change adds rows and never changes a table.
                                                 A missing cell has no row; a cell entered as nil has a row whose value
                                                 is SQL NULL; a cell formula is a VARIANT object ({"formula": ...}).

A cell's value is its row with the highest commit_id, so an update is an insert and nothing is overwritten. Nothing here
knows what a model is about. `repo(name)` comes from `Store`, so the grid, the cell detail and the checks work on it
like on any other repo.

Needs DuckDB 2.0 or later (the VARIANT type): `pip install pytracemodel[duckdb]`.
"""

from __future__ import annotations

import itertools
import json
import math
import tempfile
import threading
import warnings
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .. import errors
from .. import ops as tm_ops
from . import Store, UnknownModel

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS model(name VARCHAR PRIMARY KEY, title VARCHAR, position INT)",
    "CREATE TABLE IF NOT EXISTS dimension(model VARCHAR, position INT, name VARCHAR, def VARIANT)",
    "CREATE TABLE IF NOT EXISTS item(model VARCHAR, position INT, name VARCHAR, def VARIANT)",
    "CREATE TABLE IF NOT EXISTS check_def(model VARCHAR, position INT, id VARCHAR, def VARIANT)",
    "CREATE TABLE IF NOT EXISTS cell(model VARCHAR, item VARCHAR, coords VARIANT, value VARIANT, source VARIANT, commit_id INT)",
    "CREATE TABLE IF NOT EXISTS commit_info(model VARCHAR, commit_id INT, message VARCHAR)",
    "CREATE TABLE IF NOT EXISTS calc(model VARCHAR, item VARCHAR, coords VARIANT, value VARIANT, err VARCHAR, reads VARIANT, commit_id INT)",
    "CREATE TABLE IF NOT EXISTS check_failure(model VARCHAR, check_id VARCHAR, run_at VARIANT, why VARCHAR, cells VARIANT)",
)
MAX_CALC_CELLS = 5_000_000   # a calculated item over more combinations than this is not worked out
FORMAT = "tracemodel/2"


class DuckStore(Store):
    """A DuckDB file of models. Opened read-only unless `write=True`, which makes the file if it is missing."""

    def __init__(self, path: str | Path, *, write: bool = False):
        import duckdb

        self.path = Path(path)
        if not write and not self.path.is_file():
            raise FileNotFoundError(f"no DuckDB file at {self.path}")
        self._duckdb = duckdb
        self.con = duckdb.connect(str(self.path), read_only=not write,
                                  **({} if write else {"config": {"enable_external_access": False}}))
        if write:
            for sql in SCHEMA:
                self.con.execute(sql)
        tables = {r[0] for r in self.con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
        if not {"model", "dimension", "item", "check_def", "cell"} <= tables:
            raise ValueError(f"{self.path.name} is not a tracemodel DuckDB file (no model tables)")
        self._lock = threading.RLock()
        self._commits = "commit_info" in tables   # files made before commits were kept have no such table
        self._calc = {"calc", "check_failure"} <= tables   # files made before calculated values were kept have neither

    def close(self) -> None:
        self.con.close()

    # == writing ==
    def import_model(self, name: str, definition: dict[str, Any], values: Iterable[dict[str, Any]], title: str | None = None,
                     commits: list[str] | None = None) -> int:
        """Store a model (`Model.to_dict()` data and `to_jsonl` rows) under `name`, replacing one of that name.
        Returns the number of cells.

        `commits` are the messages of its commits, oldest first. A value row may say which one it belongs to
        (`"commit": 1` is the first); a cell entered again in a later commit keeps its earlier values as history."""
        if definition.get("format") != FORMAT:
            raise ValueError(f"not a tracemodel definition (format {definition.get('format')!r}, expected {FORMAT!r})")
        with self._lock:
            c = self.con
            c.execute("BEGIN")
            try:
                kept = c.execute("SELECT position FROM model WHERE name = ?", [name]).fetchall()   # a re-import keeps its place
                for t, col in (("dimension", "model"), ("item", "model"), ("check_def", "model"), ("cell", "model"),
                               ("commit_info", "model"), ("calc", "model"), ("check_failure", "model"),
                               ("model", "name")):
                    c.execute(f"DELETE FROM {t} WHERE {col} = ?", [name])
                position = kept[0][0] if kept else c.execute("SELECT coalesce(max(position), 0) + 1 FROM model").fetchone()[0]
                c.execute("INSERT INTO model VALUES (?, ?, ?)", [name, title or name, position])
                for table, key, rows in (("dimension", "name", definition["dimensions"]), ("item", "name", definition["items"]),
                                         ("check_def", "id", definition["checks"])):
                    self._bulk(table, [(name, i, r[key], json.dumps(r)) for i, r in enumerate(rows)])
                n = self._cells(name, values)
                for i, message in enumerate(commits or [], 1):
                    c.execute("INSERT INTO commit_info VALUES (?, ?, ?)", [name, i, message])
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
            self._materialize(name)
        return n

    def append(self, name: str, values: Iterable[dict[str, Any]], message: str = "") -> int:
        """Add a commit of `values` (`to_jsonl` rows) to a stored model; returns its number.

        The writer works out what the change touches: the cells that read the changed ones, down the chain, and the
        checks. Their new values are stored with the commit, so a reader finds them already worked out. A cell's
        calculated values keep their history the way entered ones do."""
        rows = list(values)
        with self._lock:
            model = self.repo(name).model   # raises UnknownModel; the writer holds the model, readers never do
            commit = max(c for c, _ in self.commits(name)) + 1
            tm_ops.replay(model, [tm_ops.Op("value.set", {"item": r["line_item"], "coords": r["coords"]}, None,
                                            {k: v for k, v in r.items() if k not in ("line_item", "coords", "commit")}) for r in rows])
            affected: set[tuple[str, tuple]] = set()
            has_formulas = bool(model.checks) or any(i.formula is not None for i in model.items.values()) \
                or any("formula" in r for r in rows) or self.con.execute(
                    "SELECT 1 FROM cell WHERE model = ? AND to_json(value) LIKE '{\"formula\"%' LIMIT 1", [name]).fetchone()
            for r in rows:
                affected.add((r["line_item"], tuple(sorted(r["coords"].items()))))
                for t in (model.dependents(r["line_item"], deep=True, **r["coords"]) if has_formulas else ()):   # no formula, nothing reads it
                    affected.update((x.name, tuple(sorted(x.coords.items()))) for x in [t, *t.flatten()] if x.kind == "cell")
            c = self.con
            c.execute("BEGIN")
            try:
                self._cells(name, [r | {"commit": commit} for r in rows])
                c.execute("INSERT INTO commit_info VALUES (?, ?, ?)", [name, commit, message])
                for r in rows:   # an entered value replaces a formula the cell had: its old calculated value no longer stands
                    if "formula" not in r:
                        where = " AND ".join(f"json_extract_string(to_json(coords), '$.{d}') = ?" for d in r["coords"]) or "true"
                        c.execute(f"DELETE FROM calc WHERE model = ? AND item = ? AND {where}",
                                  [name, r["line_item"], *map(str, r["coords"].values())])
                self._materialize(name, model, commit, affected)
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        return commit

    def _cell_formula(self, name: str, item: str, coords: dict[str, str], commit: int) -> bool:
        """Does this cell hold a formula of its own, as of `commit`?"""
        where = " AND ".join(f"json_extract_string(to_json(coords), '$.{d}') = ?" for d in coords) or "true"
        r = self.con.execute(f"SELECT to_json(value) FROM cell WHERE model = ? AND item = ? AND commit_id <= ? AND {where} "
                             "ORDER BY commit_id DESC LIMIT 1", [name, item, commit, *map(str, coords.values())]).fetchall()
        return bool(r and r[0][0] and r[0][0].startswith('{"formula"'))

    def _materialize(self, name: str, model: Any = None, commit: int | None = None,
                     affected: set[tuple[str, tuple]] | None = None) -> None:
        """Work out calculated cells and failing checks when a model is written, and keep them, so that a reader asks for
        a value and gets it: nothing is calculated when a page is read and no model is loaded to answer.

        With `affected` (the cells a write changed and everything that reads them) only those are worked out and added
        under `commit`; without it, every calculated cell is."""
        if model is None:
            model = self.repo(name).model   # the writer holds the whole model; readers never do
        if commit is None:
            commit = max(c for c, _ in self.commits(name))
        calc: list[dict[str, Any]] = []

        def work_out(item: Any, coords: dict[str, str]) -> None:
            try:
                value, err = _plain(model.get(item.name, **coords)), None
            except errors.MissingValue:
                return
            except errors.TraceModelError as e:
                value, err = None, f"{type(e).__name__}: {e}"
            reads = [{"item": t.name, "coords": t.coords} for t in model.precedents(item.name, **coords)] if err is None else []
            calc.append({"item": item.name, "coords": coords, "value": value, "err": err, "reads": reads, "commit_id": commit})

        for item_name, key in sorted(affected or ()):
            item = model.items[item_name]
            if item.formula is not None or self._cell_formula(name, item_name, dict(key), commit):
                work_out(item, dict(key))
        for item in model.items.values() if affected is None else ():
            if item.formula is None:
                continue
            labels = [model.dimensions[d].coords for d in item.dims]
            if math.prod(len(x) for x in labels) > MAX_CALC_CELLS:
                warnings.warn(f"{name}: {item.name} has more than {MAX_CALC_CELLS:,} cells to calculate; none are kept", stacklevel=3)
                continue
            for combo in itertools.product(*labels):
                work_out(item, dict(zip(item.dims, combo)))
        for row in self.cells(name) if affected is None else ():   # a cell of an entered item can hold a formula of its own
            if "formula" in row and row["line_item"] in model.items:
                work_out(model.items[row["line_item"]], row["coords"])
        failures = []
        for r in model.check().results:
            if r.passed:
                continue
            direct = [c for c in r.cells if all(r.at.get(d) == v for d, v in c.coords.items())]
            shown = r.missing or direct or r.cells[:1]
            failures.append({"check_id": r.check.id, "run_at": r.at, "why": _why(r),
                             "cells": [{"item": c.item, "coords": c.coords} for c in shown]})
        with self._lock:
            self._write_json("calc", name, calc, ("item", "coords", "value", "err", "reads", "commit_id"),
                             {"item": "VARCHAR", "coords": "JSON", "value": "JSON", "err": "VARCHAR", "reads": "JSON", "commit_id": "INT"})
            self.con.execute("DELETE FROM check_failure WHERE model = ?", [name])   # the checks are as of now
            self._write_json("check_failure", name, failures, ("check_id", "run_at", "why", "cells"),
                             {"check_id": "VARCHAR", "run_at": "JSON", "why": "VARCHAR", "cells": "JSON"})

    def _write_json(self, table: str, name: str, rows: list[dict[str, Any]], fields: tuple[str, ...], types: dict[str, str]) -> None:
        if not rows:
            return
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            for r in rows:
                f.write(json.dumps({k: r[k] for k in fields}) + "\n")
        cols = ", ".join(f"t.{k}::VARIANT" if types[k] == "JSON" else f"t.{k}" for k in fields)
        spec = ", ".join(f"'{k}': '{types[k]}'" for k in fields)
        try:
            self.con.execute(f"INSERT INTO {table} SELECT ?, {cols} FROM read_json('{f.name}', format='newline_delimited', "
                             f"columns={{{spec}}}) t", [name])
        finally:
            Path(f.name).unlink(missing_ok=True)

    def _bulk(self, table: str, rows: list[tuple]) -> None:
        """Rows with a VARIANT in the last column, through a temporary JSON lines file: a row-by-row insert converts
        each value separately and is two orders of magnitude slower."""
        if not rows:
            return
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            for r in rows:
                f.write(json.dumps({"a": r[0], "b": r[1], "c": r[2], "d": json.loads(r[3])}) + "\n")
        try:
            self.con.execute(f"INSERT INTO {table} SELECT t.a, t.b, t.c, t.d::VARIANT FROM read_json('{f.name}', "
                             "format='newline_delimited', columns={'a': 'VARCHAR', 'b': 'INT', 'c': 'VARCHAR', 'd': 'JSON'}) t")
        finally:
            Path(f.name).unlink(missing_ok=True)

    def _cells(self, name: str, values: Iterable[dict[str, Any]]) -> int:
        n = 0
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            for row in values:
                data = {k: v for k, v in row.items() if k not in ("line_item", "coords", "source", "overrides_formula")}
                stored = data if "formula" in data else data["value"]   # a number, text, nil (None) or, for a formula, its data
                f.write(json.dumps({"item": row["line_item"], "coords": row["coords"], "value": stored, "source": row.get("source"),
                                    "commit": row.get("commit", 1)}) + "\n")
                n += 1
        try:
            if n:
                self.con.execute(
                    "INSERT INTO cell SELECT ?, t.item, t.coords::VARIANT, CASE WHEN json_type(t.value) = 'NULL' THEN NULL ELSE t.value::VARIANT END, "
                    f"t.source::VARIANT, t.commit FROM read_json('{f.name}', format='newline_delimited', "
                    "columns={'item': 'VARCHAR', 'coords': 'JSON', 'value': 'JSON', 'source': 'JSON', 'commit': 'INT'}) t "
                    "ORDER BY t.item", [name])   # kept by item, so a read of some items skips the rest
        finally:
            Path(f.name).unlink(missing_ok=True)
        return n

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
        cur = self.con.cursor()
        if not cur.execute("SELECT 1 FROM model WHERE name = ?", [name]).fetchall():
            raise UnknownModel(name)

        def parts(table: str) -> list[Any]:
            return [json.loads(r[0]) for r in cur.execute(f"SELECT to_json(def) FROM {table} WHERE model = ? ORDER BY position", [name]).fetchall()]

        return {"format": FORMAT, "dimensions": parts("dimension"), "items": parts("item"), "checks": parts("check_def")}

    def cells(self, name: str, commit: int | None = None) -> list[dict[str, Any]]:
        """The latest value of each cell, as the rows of a values file; or the cells entered in one commit."""
        where, params = ("AND commit_id = ?", [name, commit]) if commit is not None else ("", [name])
        rows = self.con.cursor().execute(
            f"SELECT item, to_json(coords), to_json(value), to_json(source), value IS NULL FROM cell WHERE model = ? {where} "
            "QUALIFY row_number() OVER (PARTITION BY item, CAST(coords AS VARCHAR) ORDER BY commit_id DESC) = 1", params).fetchall()
        out = []
        for item, coords, value, source, nil in rows:
            v = None if nil else json.loads(value)
            row = {"line_item": item, "coords": json.loads(coords), "source": json.loads(source) if source else None}
            out.append(row | (v if isinstance(v, dict) else {"value": v}))
        return out

    def commits(self, name: str) -> list[tuple[int, str]]:
        """The model's commits, oldest first, as (id, message). A commit that only cells mention has no message; a file
        that kept none is one commit."""
        cur = self.con.cursor()
        said = dict(cur.execute("SELECT commit_id, message FROM commit_info WHERE model = ?", [name]).fetchall()) if self._commits else {}
        for (i,) in cur.execute("SELECT DISTINCT commit_id FROM cell WHERE model = ?", [name]).fetchall():
            said.setdefault(i, "")
        return sorted(said.items()) or [(1, "")]

    # == asking, without loading the model ==
    def read_cells(self, name: str, items: Iterable[str]) -> list[dict[str, Any]]:
        """The cells of `items`, entered and calculated, each as `{item, coords, v}` (and `nil` for a cell entered as nil,
        `err` for a formula that could not be worked out). Only those rows are read."""
        wanted = list(items)
        if not wanted:
            return []
        marks = ", ".join("?" for _ in wanted)
        cur = self.con.cursor()
        out = []
        for item, coords, value, nil in cur.execute(
                f"SELECT item, to_json(coords), to_json(value), value IS NULL FROM cell WHERE model = ? AND item IN ({marks}) "
                "QUALIFY row_number() OVER (PARTITION BY item, CAST(coords AS VARCHAR) ORDER BY commit_id DESC) = 1",
                [name, *wanted]).fetchall():
            v = None if nil else json.loads(value)
            if isinstance(v, dict) and "formula" in v:
                continue   # a formula of its own: its value is in `calc`
            out.append({"item": item, "coords": json.loads(coords), "v": v, **({"nil": True} if nil else {})})
        if self._calc:
            for item, coords, value, err in cur.execute(
                    f"SELECT item, to_json(coords), to_json(value), err FROM calc WHERE model = ? AND item IN ({marks}) "
                    "QUALIFY row_number() OVER (PARTITION BY item, CAST(coords AS VARCHAR) ORDER BY commit_id DESC) = 1",
                    [name, *wanted]).fetchall():
                out.append({"item": item, "coords": json.loads(coords), "v": json.loads(value) if value else None,
                            **({"err": err} if err else {})})
        return out

    def read_cell(self, name: str, item: str, coords: dict[str, str]) -> dict[str, Any]:
        """One cell with what is behind it: its history (every value entered, oldest first, with its source and commit),
        or, when calculated, its formula and the cells it read with their values."""
        definition = next((i for i in self.definition(name)["items"] if i["name"] == item), None)
        if definition is None:
            raise UnknownModel(f"{name}: no item {item!r}")
        cur = self.con.cursor()
        where = " AND ".join(f"json_extract_string(to_json({{col}}), '$.{d}') = ?" for d in coords) or "true"
        args = [str(v) for v in coords.values()]
        messages = dict(self.commits(name))
        history = [{"commit": c, "message": messages.get(c, ""), "value": None if nil else json.loads(v),
                    "nil": bool(nil), "source": json.loads(src) if src else None}
                   for c, v, src, nil in cur.execute(
                       "SELECT commit_id, to_json(value), to_json(source), value IS NULL FROM cell WHERE model = ? AND item = ? AND "
                       + where.format(col="coords") + " ORDER BY commit_id", [name, item, *args]).fetchall()]
        out: dict[str, Any] = {"item": item, "coords": coords, "formula": _formula_text(definition), "history": history}
        calc = cur.execute("SELECT to_json(value), err, to_json(reads) FROM calc WHERE model = ? AND item = ? AND "
                           + where.format(col="coords")
                           + " ORDER BY commit_id DESC LIMIT 1", [name, item, *args]).fetchall() if self._calc else []
        if calc:
            value, err, reads = calc[0]
            out |= {"kind": "calc", "v": json.loads(value) if value else None, "err": err, "reads": []}
            for r in json.loads(reads) if reads else []:
                out["reads"].append({**r, **self._latest(cur, name, r["item"], r["coords"])})
            return out
        last = history[-1] if history else None
        out |= {"kind": "entered", "v": last["value"] if last else None, **({"nil": True} if last and last["nil"] else {}),
                "source": last["source"] if last else None}
        return out

    def _latest(self, cur: Any, name: str, item: str, coords: dict[str, str]) -> dict[str, Any]:
        """The current value of one cell, entered or calculated: {"v": ...}."""
        where = " AND ".join(f"json_extract_string(to_json({{col}}), '$.{d}') = ?" for d in coords) or "true"
        args = [str(v) for v in coords.values()]
        if self._calc:
            r = cur.execute("SELECT to_json(value), err FROM calc WHERE model = ? AND item = ? AND " + where.format(col="coords")
                            + " ORDER BY commit_id DESC LIMIT 1", [name, item, *args]).fetchall()
            if r:
                return {"v": json.loads(r[0][0]) if r[0][0] else None, **({"err": r[0][1]} if r[0][1] else {})}
        r = cur.execute("SELECT to_json(value), value IS NULL FROM cell WHERE model = ? AND item = ? AND " + where.format(col="coords")
                        + " ORDER BY commit_id DESC LIMIT 1", [name, item, *args]).fetchall()
        return {"v": None if not r or r[0][1] else json.loads(r[0][0]), **({"nil": True} if r and r[0][1] else {})}

    def check_failures(self, name: str) -> list[dict[str, Any]]:
        """The failing runs of the model's checks, worked out when it was stored: `{check_id, at, why, cells}`."""
        if not self._calc:
            return []
        return [{"check_id": c, "at": json.loads(at), "why": why, "cells": json.loads(cells)}
                for c, at, why, cells in self.con.cursor().execute(
                    "SELECT check_id, to_json(run_at), why, to_json(cells) FROM check_failure WHERE model = ?", [name]).fetchall()]


def _plain(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (date, datetime)) else v


def _formula_text(item: dict[str, Any]) -> str | None:
    f = item.get("formula")
    return f.get("source") if isinstance(f, dict) else f


def _why(r: Any) -> str:
    """Why a failing check run fails, in a sentence."""
    if r.error:
        return r.error
    if r.missing:
        return "; ".join(f"{c.item} {', '.join(f'{d}={v}' for d, v in c.coords.items())} has no value" for c in r.missing)
    if r.lhs is not None and r.rhs is not None:
        return f"{r.lhs:g} against {r.rhs:g}" if isinstance(r.lhs, (int, float)) else f"{r.lhs} against {r.rhs}"
    return "the rule does not hold"
