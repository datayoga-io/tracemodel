"""Bulk load: a model of any size written as one commit, as a stream, with memory bounded by a chunk (plan U15).

The commit is never held whole. A load into an empty model goes in three steps, and only the last is under the lock.

1. Stage the log (no lock). The rows are checked as `set_value` checks them and become ops, each named after the one
   before it (the chain heads seen at the start), and are written one at a time to a staged file with the commit and
   ref lines after them. The staged file is in a staging directory of the model's own (`.load-XXXX`, owner only)
   whose lock file is held while the load runs, so a later open can tell a dead load's directory from a live one.
2. Stage the derived rows (no lock). The staged log is read back a chunk at a time and becomes the same rows
   `IndexBuilder` derives for the commit: the entered cells in blocks, then every formula cell calculated in chunks
   (`calc.compute`, items in dependency order, each cell lazily from the dimension labels) and every check. What a
   chunk reads, the entered values of the load and the calculated values of earlier chunks, is asked of a DuckDB file
   in the staging directory, not of Python dicts, so memory is a chunk's. The blocks go to a staged tail file that the
   manifest does not list; their markers claim no log coverage (they repeat what the index covered before).
3. Publish (the writer lock, held for the copy and two small writes). Check the log and the index are where staging
   began (else discard and stage again: a load is on an empty model, so a race is rare), append the staged log to
   the log, then write the small final block (the commit, the ref move, the definition rows and the marker that
   covers the log through the commit) and list the tail file in the manifest, in one atomic replace.

A reader sees a commit only through a listed block holding its `commit` row, so it sees nothing of the load until the
manifest is replaced. A crash while staging leaves the log and the index untouched and a staging directory the next open
removes. A crash during the copy leaves changes with no commit, which the next writer drops under the lock. A crash
between the copy and the manifest leaves the log ahead of the index (`Behind`): `repair` derives the commit again from the
log with step 2, bounded the same way, and publishes it.
"""

from __future__ import annotations

import fcntl
import itertools
import json
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import tracemodel as tm

from .. import ops as tm_ops
from ..errors import DefinitionError, TraceModelError
from ..lockfile import WriterLock, sweep_dead_dirs
from ..log import FORMAT as LOG_FORMAT
from ..log import (
    ROOT,
    Commit,
    LogError,
    LogFile,
    Ref,
    _data,
    _line,
    _parse,
    _record,
    chain_id,
    make_change,
    make_commit,
    make_ref,
)
from ..model import FORMAT as MODEL_FORMAT
from ..model import _value_from_data
from ..ops import Op
from ..values import NIL
from . import calc
from . import index as ix
from .commit import Writer
from .events import emit
from .persisted import PersistedState

CHUNK = calc.CHUNK
MAX_ATTEMPTS = 5            # stagings made when the log keeps moving before the lock is taken
WORK_MEMORY = "256MB"       # the limit of the DuckDB file that holds the load's values while it is calculated
WORK_THREADS = 2
STAGE_PREFIX = ".load-"
_hook: Callable[[str], None] | None = None   # tests set this to act at a step: "staged", "locked", "log_appended", "published"


def _step(name: str) -> None:
    if _hook is not None:
        _hook(name)


@dataclass(frozen=True)
class LoadInfo:
    """What a load wrote: its one commit and how many changes and entered cells it holds."""

    commit: str
    author: str
    at: str
    message: str
    changes: int
    cells: int


class _Restage(Exception):
    """The log or the index moved since this staging began: stage again."""


class _NotALoad(Exception):
    """The log's commit is not shaped as a load can derive it: derive it the general way."""


# == the staging directory =====================================================
class _Stage:
    """A staging directory inside the model's: made owner-only, its lock file held while the load runs, removed whole."""

    def __init__(self, model_dir: Path):
        self.dir = Path(tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=model_dir))   # mkdtemp: owner only
        self._fd = os.open(self.dir / "lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        self.tail = self.dir / "tail.stage"

    def log(self, n: int) -> Path:
        return self.dir / f"log.{n % 2}.stage"

    def close(self) -> None:
        os.close(self._fd)
        shutil.rmtree(self.dir, ignore_errors=True)


def sweep(model_dir: str | Path) -> list[str]:
    """Remove what a run that is no longer alive left in the model's directory: the staging directories of loads (their
    lock is free; one whose lock file is not there yet is a load just starting, and is left unless it is old), the
    temporary directories of `verify` and of an index build, and a compaction's leftovers. Returns the names removed."""
    model_dir = Path(model_dir)
    removed = sweep_dead_dirs(model_dir, STAGE_PREFIX, "lock")
    removed += sweep_dead_dirs(model_dir, ".verify-")
    removed += ix.sweep_leftovers(model_dir)
    return removed


# == the rows become ops =======================================================
def _definition_ops(definition: Mapping[str, Any]) -> list[Op]:
    if definition.get("format") != MODEL_FORMAT:
        raise ValueError(f"not a tracemodel definition (format {definition.get('format')!r}, expected {MODEL_FORMAT!r})")
    return ([Op("dimension.add", d["name"], None, d) for d in definition["dimensions"]]
            + [Op("item.add", i["name"], None, i) for i in definition["items"]]
            + [Op("check.set", c["id"], None, c) for c in definition["checks"]])


def _bounded_checks(model: tm.Model) -> tm.Model:
    """Make `model` check a new formula's cells for bad reads and loops a chunk at a time, forgetting what it learned
    between chunks, so adding an item is not a memory cost of its cell count. (The model checks every cell of the item,
    and keeps every cell it found free of loops; the same checks, in pieces.)"""
    original = model._check_cycles_now_or_at_commit

    def chunked(name: str, starts: Any) -> None:
        if model._tx is not None or starts is not None:
            return original(name, starts)
        item = model.items[name]
        combos = itertools.product(*(model.dimensions[d].coords for d in item.dims))
        while batch := list(itertools.islice(combos, CHUNK)):
            model._check_reads(name, batch)
            model._check_cycles(name, batch)
            model._acyclic.clear()

    model._check_cycles_now_or_at_commit = chunked   # type: ignore[method-assign]
    return model


def _apply(model: tm.Model, op: Op) -> None:
    try:
        tm_ops.apply(model, op)
    except TraceModelError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError) as e:
        raise DefinitionError(f"{op!r} is not a change that applies: {type(e).__name__}: {e}") from None


def _checked_ops(definition: Mapping[str, Any], rows: Iterable[Mapping[str, Any]], counts: dict[str, int]) -> Iterator[Op]:
    """The ops of a load, one at a time: the definition's, then one value op per row, each recorded by the model's own
    verb as `Repo` would record it. The model holds no value between rows, so nothing grows with the rows."""
    scratch = _bounded_checks(tm.Model())
    with scratch.recording() as journal:
        with scratch.transaction():   # a formula may read an item added after it
            for op in _definition_ops(definition):
                _apply(scratch, op)
        yield from list(journal)
        journal.clear()
        for n, r in enumerate(rows, 1):
            try:
                value = r["formula"] if "formula" in r else r["value"]
                if isinstance(value, dict):   # a formula as stored: {"python": ..., "env": ...}
                    value = _value_from_data({"formula": value})
                scratch.set_value(r["line_item"], r["coords"], NIL if value is None else value, r.get("source"))
            except KeyError as e:
                raise DefinitionError(f"row {n}: {r!r} lacks {e}") from None
            counts["cells"] += 1
            yield journal.pop()
            scratch.seed(replace=True)   # nothing is kept of the row: the model checks it and forgets it


def _ops_from(path: Path, count: int) -> Iterator[Op]:
    """The first `count` changes of a log file, as ops."""
    with open(path, "rb") as f:
        for _ in range(count):
            data = _parse(next(f))
            yield Op.from_data(data["op"])   # type: ignore[index]


# == what the load starts from =================================================
@dataclass
class _Snap:
    """The index and log as a staging starts from them."""

    start: int                 # the log offset the staged records follow
    covered: int               # the offset the index covers, and what the markers of unfinished blocks repeat
    last_commit: str
    last_id: str
    head: str                  # main
    depth: int
    counts: dict[str, int]
    last: dict[str, str]
    tails: list[str]
    last_seq: int
    valid_seq: int

    @property
    def base(self) -> tuple[int, str, str]:
        return self.covered, self.last_commit, self.last_id


def _header_size() -> int:
    return len(_line({"kind": "header", "format": LOG_FORMAT}))


def _snapshot(model_dir: Path, *, behind_ok: bool = False) -> tuple[_Snap, dict[str, Any]]:
    """Where the index and the log stand, and the definition at main's head. Raises `_Restage` when the index is behind
    (unless `behind_ok`), and the index's own problem when it is stale or not built."""
    reader = ix.open_reader(model_dir)
    try:
        report = reader.report
        if report.state is ix.Health.Behind and not behind_ok:
            raise _Restage("the index is behind the log")
        if report.state is not ix.Health.Behind:
            report.require_current()
        p = PersistedState(reader)
        head = p.heads.get("main", ROOT)
        p.set_lineage(head)
        defn, _ = p.definition()
        _, tails = ix.manifest_paths(model_dir, reader.manifest)
        scan = ix.scan_tails(tails)
        last_id = ix._last_line_id(model_dir / "log.ndjson", report.covered) or ""
        path = model_dir / "log.ndjson"
        start = report.covered or (_header_size() if path.exists() and path.stat().st_size else 0)
        snap = _Snap(start, report.covered, report.last_commit, last_id, head, p.depths.get(head, 0), dict(p.counts),
                     dict(p.last), list(reader.manifest.tails), reader.manifest.last_seq, scan.valid_seq)
        return snap, defn
    finally:
        reader.close()


def _is_empty(defn: Mapping[str, Any]) -> bool:
    return not (defn["dimensions"] or defn["items"] or defn["checks"])


# == the staged log ============================================================
def _write_log(path: Path, ops: Iterator[Op], snap: _Snap, author: str, at: str, message: str) -> tuple[Commit, Ref, int, int]:
    """Write the changes (named after the chain heads in `snap`), then the commit and the ref move, to `path`, one at a
    time. Returns (commit, ref, changes, bytes)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    previous, count, size = snap.last["change"], 0, 0
    with os.fdopen(fd, "wb", buffering=1 << 20) as f:
        for op in ops:
            change = make_change(previous, op)
            line = _line(_data(change))
            previous = change.id
            f.write(line)
            count += 1
            size += len(line)
        if not count:
            raise LogError("nothing to load")
        commit = make_commit(snap.head, author, at, message, count, previous)
        ref = make_ref(snap.last["ref"], "main", snap.head, commit.id, author, at, "commit")
        for r in (commit, ref):
            line = _line(_data(r))
            f.write(line)
            size += len(line)
    return commit, ref, count, size


# == the calculation's view of the load ========================================
def _item_order(model: tm.Model) -> list[str]:
    """Items with the ones a formula reads first, as far as the formulas say; any order is correct, this keeps a
    batch from calculating items out of turn."""
    deps: dict[str, set[str]] = {}
    for name, item in model.items.items():
        reads: set[str] = set()
        if item.formula is not None:
            try:
                template = model._template(item.formula, item)
            except TraceModelError:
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


def _insert(con: Any, table: str, columns: list[list[Any]]) -> None:
    """Add rows (given as columns, bound as lists) to one of the work tables, whose names are fixed in this module."""
    if columns and columns[0]:
        con.execute(f"INSERT INTO {table} SELECT " + ", ".join("unnest(?::VARCHAR[])" for _ in columns), columns)


class _State:
    """`calc.StateReader` over the work database: the entered values of the load and the calculated values written by
    the chunks so far. A load is calculated fresh, so nothing reads dependents, and no check run has a prior result."""

    def __init__(self, con: Any, d: calc.Definition):
        self.con, self.d = con, d
        self.formula_keys: set[calc.Key] = set()   # cells with a formula of their own that were asked for since cleared

    def definition(self) -> calc.Definition:
        return self.d

    def entered(self, keys: Collection[calc.Key]) -> dict[calc.Key, Any]:
        by = {(k[0], calc.ckey(k[1])): k for k in keys}
        out: dict[calc.Key, Any] = {}
        if not by:
            return out
        for item, ck, kind, js in self.con.execute(
                "SELECT e.item, e.ckey, e.kind, e.js FROM entered e JOIN "
                "(SELECT unnest(?::VARCHAR[]) AS item, unnest(?::VARCHAR[]) AS ckey) w ON e.item = w.item AND e.ckey = w.ckey",
                [[i for i, _ in by], [c for _, c in by]]).fetchall():
            k = by[(item, ck)]
            value = json.loads(js)
            if kind == "f":
                self.formula_keys.add(k)
                out[k] = value
            else:
                out[k] = NIL if value is None else value
        return out

    def calculated(self, keys: Collection[calc.Key]) -> dict[calc.Key, tuple[str, Any]]:
        by = {(k[0], calc.ckey(k[1])): k for k in keys}
        out: dict[calc.Key, tuple[str, Any]] = {}
        if not by:
            return out
        for item, ck, state, js, err in self.con.execute(
                "SELECT c.item, c.ckey, c.state, c.js, c.err FROM calced c JOIN "
                "(SELECT unnest(?::VARCHAR[]) AS item, unnest(?::VARCHAR[]) AS ckey) w ON c.item = w.item AND c.ckey = w.ckey",
                [[i for i, _ in by], [c for _, c in by]]).fetchall():
            out[by[(item, ck)]] = (state, err if state == "error" else (json.loads(js) if js is not None else None))
        return out

    def dependents(self, changed: Collection[calc.Key]) -> tuple[set[calc.Key], list[calc.Run]]:
        raise NotImplementedError("a load is calculated whole: it reads no dependents")

    def check_runs(self, keys: Collection[tuple[str, str]]) -> dict[tuple[str, str], tuple[bool, str | None, str | None]]:
        return {}


class _NoPrior:
    """The `reader` that `calc.cell_writes` asks for what was calculated before: nothing was."""

    def calculated(self, keys: Collection[calc.Key]) -> dict[calc.Key, tuple[str, Any]]:
        return {}


class _Written:
    """Which cells of one item were calculated, so far: a byte per cell of an item with a formula (its cells are all
    calculated, and at most `MAX_CALC_CELLS` of them), else the cells that have a formula of their own."""

    def __init__(self, model: tm.Model, item: str, pos: dict[str, dict[str, int]]):
        it = model.items[item]
        self.dims, self.pos, self.sizes = it.dims, pos, [len(model.dimensions[d].coords) for d in it.dims]
        for d in it.dims:
            if d not in pos:
                pos[d] = {label: i for i, label in enumerate(model.dimensions[d].coords)}
        self.bits: bytearray | None = None
        self.seen: set[tuple[str, ...]] = set()
        if it.formula is not None:
            total = 1
            for n in self.sizes:
                total *= n
            self.bits = bytearray(total)

    def _ordinal(self, labels: tuple[str, ...]) -> int | None:
        o = 0
        try:
            for d, n, label in zip(self.dims, self.sizes, labels, strict=True):
                o = o * n + self.pos[d][label]
        except KeyError:
            return None
        return o

    def add(self, labels: tuple[str, ...]) -> None:
        o = self._ordinal(labels) if self.bits is not None else None
        if o is None:
            self.seen.add(labels)
        else:
            self.bits[o] = 1   # type: ignore[index]

    def has(self, labels: tuple[str, ...]) -> bool:
        if self.bits is not None:
            o = self._ordinal(labels)
            if o is not None:
                return bool(self.bits[o])
        return labels in self.seen


# == deriving the load's rows ==================================================
class _Deriver:
    """Turns a load's ops into the rows `IndexBuilder` derives for the commit, in bounded blocks, into the staged tail.
    `strict` (a log from elsewhere, derived again by `repair`) raises `_NotALoad` for anything a load does not make,
    so the general path can say what is wrong with it; a load's own staging raises the error."""

    def __init__(self, stage: _Stage, tail_seq: int, base: tuple[int, str, str], commit: str, ordinal: int, *,
                 strict: bool):
        import duckdb

        self.stage, self.base, self.commit, self.ordinal, self.strict = stage, base, commit, ordinal, strict
        self.writer = ix.TailWriter(stage.tail, tail_seq)
        tmp = stage.dir / "tmp"
        tmp.mkdir(mode=0o700, exist_ok=True)
        self.con = duckdb.connect(str(stage.dir / "work.duckdb"), config={
            "memory_limit": WORK_MEMORY, "threads": WORK_THREADS, "temp_directory": str(tmp),
            "autoinstall_known_extensions": False, "autoload_known_extensions": False})
        self._private()   # the directory is owner only; the files say so too
        self.con.execute("CREATE TABLE entered(item VARCHAR, ckey VARCHAR, kind VARCHAR, js VARCHAR)")
        self.con.execute("CREATE TABLE calced(item VARCHAR, ckey VARCHAR, state VARCHAR, js VARCHAR, err VARCHAR)")
        self.model = _bounded_checks(tm.Model())
        self.d = calc.Definition(self.model, {}, 0, {})
        self.state = _State(self.con, self.d)
        self.def_ops: list[Op] = []
        self.coords: dict[str, set[str]] = {}
        self.pos: dict[str, dict[str, int]] = {}
        self.written: dict[str, _Written] = {}
        self.done: set[str] = set()
        self.formula_items: set[str] = set()   # items that hold a cell with a formula of its own

    def close(self) -> None:
        self.writer.close()
        self._private()
        self.con.close()

    def _private(self) -> None:
        """DuckDB makes its log and spill files with the process's umask: say owner only for what is there now. (The staging
        directory is owner only already, so nothing could be reached through it in the meantime.)"""
        for p in self.stage.dir.rglob("*"):
            if not p.is_symlink():
                try:
                    p.chmod(0o700 if p.is_dir() else 0o600)
                except OSError:
                    pass   # gone since it was listed

    def _bad(self, why: str) -> Exception:
        return _NotALoad(why) if self.strict else DefinitionError(why)

    def _block(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            for row in rows:
                row["ord"] = self.ordinal   # the commit's ordinal, on every derived row
            self.writer.append_block(rows, *self.base)
        self._private()

    # -- the whole derivation ----------------------------------------------------
    def run(self, ops: Iterable[Op]) -> list[dict[str, Any]]:
        """Write the entered cells, the calculated cells and the check runs as blocks of the staged tail. Returns the
        definition rows, which go in the final block."""
        rows: list[dict[str, Any]] = []
        cols: list[list[str]] = [[], [], [], []]
        started = False
        for op in ops:
            if op.kind != "value.set":
                if op.kind.startswith("value.") or started:
                    raise self._bad(f"{op!r} is not part of a load: definition first, then values set")
                self.def_ops.append(op)
                continue
            if not started:
                self._define()
                started = True
            item, key, kind, value = self._cell(op)
            rows.append({"t": "cell", "item": item, "key": key, "value": value, "source": op.new.get("source"),
                         "cleared": False, "commit": self.commit})
            for col, v in zip(cols, (item, key, kind, json.dumps(value)), strict=True):
                col.append(v)
            if len(rows) >= CHUNK:
                self._block(rows)
                _insert(self.con, "entered", cols)
                rows, cols = [], [[], [], [], []]
        if not started:
            self._define()
        self._block(rows)
        _insert(self.con, "entered", cols)
        dup = self.con.execute("SELECT item, ckey FROM entered GROUP BY item, ckey HAVING count(*) > 1 LIMIT 1").fetchone()
        if dup:
            raise self._bad(f"{dup[0]} {json.loads(dup[1])} is given more than once: a load takes each cell once")
        self.formula_items = {r[0] for r in self.con.execute("SELECT DISTINCT item FROM entered WHERE kind = 'f'").fetchall()}
        self._calculate()
        self._checks()
        return [{"t": "definition", "kind": ix._DEFINITION_KIND[op.kind.split(".")[0]], "name": op.key,
                 "definition": op.new if op.new is not None else op.old, "commit": self.commit, "ord": self.ordinal,
                 "removed": op.new is None, "error": None, "n": n} for n, op in enumerate(self.def_ops)]

    def _define(self) -> None:
        try:
            with self.model.transaction():
                for op in self.def_ops:
                    tm_ops.apply(self.model, op)
        except (TraceModelError, KeyError, TypeError, AttributeError, ValueError) as e:
            raise self._bad(f"the definition does not apply: {type(e).__name__}: {e}") from None

    def _cell(self, op: Op) -> tuple[str, str, str, Any]:
        """(item, key, 'v' or 'f', the value as the cell row holds it) of a value op, which must name a cell of the model."""
        try:
            item = self.model.items[op.key["item"]]
            labels = tuple(str(op.key["coords"][d]) for d in item.dims)
        except (KeyError, TypeError):
            raise self._bad(f"{op!r} names a cell the definition does not have") from None
        for d, label in zip(item.dims, labels, strict=True):
            if d not in self.coords:
                self.coords[d] = set(self.model.dimensions[d].coords)
            if label not in self.coords[d]:
                raise self._bad(f"{op!r} names {label!r}, which {d} does not have")
        new = op.new
        if "formula" in new:
            return item.name, calc.ckey(labels), "f", {k: v for k, v in new.items() if k != "source"}
        return item.name, calc.ckey(labels), "v", new["value"]

    # -- the calculated cells ------------------------------------------------------
    def _is_done(self, k: calc.Key) -> bool:
        if k[0] in self.done:
            return True
        w = self.written.get(k[0])
        return w is not None and w.has(k[1])

    def _mark(self, k: calc.Key) -> None:
        w = self.written.get(k[0])
        if w is None:
            w = self.written[k[0]] = _Written(self.model, k[0], self.pos)
        w.add(k[1])

    def _cells_of(self, item: str) -> Iterator[calc.Key]:
        """The cells to calculate in an item, lazily: all of them for an item with a formula, else those with a formula
        of their own."""
        it = self.model.items[item]
        if it.formula is not None:
            labels = [self.model.dimensions[x].coords for x in it.dims]
            total = 1
            for x in labels:
                total *= len(x)
            if total > ix.MAX_CALC_CELLS:
                raise DefinitionError(f"{item} has {total:,} cells to calculate, over the limit of {ix.MAX_CALC_CELLS:,}")
            for combo in itertools.product(*labels):
                yield item, tuple(str(x) for x in combo)
        else:
            cur = self.con.cursor()
            cur.execute("SELECT ckey FROM entered WHERE item = ? AND kind = 'f' ORDER BY ckey", [item])
            while rows := cur.fetchmany(CHUNK):
                for (ck,) in rows:
                    yield item, tuple(json.loads(ck))

    def _calculate(self) -> None:
        for item in _item_order(self.model):
            if self.model.items[item].formula is None and item not in self.formula_items:
                self.done.add(item)
                continue
            cells = self._cells_of(item)
            while batch := list(itertools.islice(cells, CHUNK)):
                chunk = [k for k in batch if not self._is_done(k)]   # not already calculated as something's input
                if chunk:
                    self._chunk(chunk)
            self.done.add(item)
            self.written.pop(item, None)

    def _chunk(self, chunk: list[calc.Key]) -> None:
        """Calculate a chunk of cells (and whatever they read that is not calculated yet), as `calc.recalculate` does for a
        commit: the same rows, written to the tail, and the calculated values kept in the work database for the next chunk."""
        self.state.formula_keys.clear()
        self.model._acyclic.clear()   # the model's memory of the cells it has checked for loops would grow with the load
        results, _, reads, _ = calc.compute(self.state, self.d, set(chunk), [], lambda k: not self._is_done(k))
        results = {k: v for k, v in results.items() if not self._is_done(k)}   # an input calculated early is written once
        own = {k for k in results if self.model.items[k[0]].formula is not None or k in self.state.formula_keys}
        calc.refuse_loops(results, own)
        for k in results:
            self._mark(k)
        w = calc.cell_writes(_NoPrior(), self.commit, results, reads, fresh=False, formula_changed=own)  # type: ignore[arg-type]
        rows: list[dict[str, Any]] = []
        cols: list[list[Any]] = [[], [], [], [], []]
        for r in w.rows:
            state, value, err = r["state"], r["value"], r["err"]
            if state == "value" and not ix._finite(value):
                state, value, err = "error", None, f"non-finite number {value}"
            rows.append({"t": "calc", "item": r["item"], "key": r["ckey"], "state": state, "value": value, "error": err,
                         "commit": self.commit})
            for col, v in zip(cols, (r["item"], r["ckey"], state, None if state != "value" else json.dumps(value), err),
                              strict=True):
                col.append(v)
        fed = set()
        for e in w.edges:
            rows.append({"t": "edge", **e, "commit": self.commit})
            fed.add((e["dst_item"], e["dst_key"]))
        rows.extend(ix.IndexBuilder._edge_none("cell", i, ck, self.commit)
                    for i, ck in sorted({(k[0], calc.ckey(k[1])) for k in w.drop_edges_to} - fed))
        self._block(rows)
        _insert(self.con, "calced", cols)

    def _checks(self) -> None:
        """Run every check, a chunk of runs at a time, as the builder's check pass does after a definition change."""
        for check in self.model.checks.values():
            dims = list(check.coords)
            runs = itertools.product(*check.coords.values())
            while batch := list(itertools.islice(runs, CHUNK)):
                chunk = [(check.id, dict(zip(dims, combo, strict=True))) for combo in batch]
                _, results, _, reads = calc.compute(self.state, self.d, set(), chunk, lambda k: False)
                w = calc.run_writes(self.state, self.commit, results, reads, fresh=True)
                rows: list[dict[str, Any]] = []
                for r in w.rows:
                    rows.append({"t": "check_run", "check_id": r["check_id"], "run_key": r["run_key"], "passed": r["passed"],
                                 "why": r["why"], "cells": json.loads(r["cells"]) if r["cells"] else None, "commit": self.commit})
                fed = set()
                for e in w.edges:
                    rows.append({"t": "edge", **e, "commit": self.commit})
                    fed.add((e["dst_item"], e["dst_key"]))
                rows.extend(ix.IndexBuilder._edge_none("check", cid, rk, self.commit) for cid, rk in sorted(set(results) - fed))
                self._block(rows)


# == publishing ================================================================
def _final_rows(commit: Commit, ref: Ref, snap: _Snap, definition_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The small last block: the commit, the ref move and the definition rows. Written last, so that a reader sees none
    of the load before it."""
    return [{"t": "commit", "id": commit.id, "ordinal": snap.counts["commit"] + 1, "parent": commit.parent,
             "depth": snap.depth + 1, "author": commit.author, "at": commit.at, "message": commit.message,
             "count": commit.count, "last": commit.last, "info": commit.info or None, "log_off": snap.start},
            {"t": "ref_move", "id": ref.id, "ordinal": snap.counts["ref"] + 1, "name": ref.name, "expected": ref.expected,
             "target": ref.target, "author": ref.author, "at": ref.at, "note": ref.note},
            *definition_rows]


def _list_tail(model_dir: Path, stage: _Stage, m: ix.Manifest, snap: _Snap, commit: Commit, ref: Ref, end: int,
               definition_rows: list[dict[str, Any]], seq: int) -> None:
    """Append the final block to the staged tail, move the tail into the index directory and list it in the manifest in
    one atomic replace. Call it with the writer lock held."""
    with ix.TailWriter(stage.tail, seq) as w:
        w.append_block(_final_rows(commit, ref, snap, definition_rows), end, commit.id, ref.id)
    idx = ix.index_dir(model_dir)
    name = f"tail-{ix._next_tail(idx, m.tails):06d}.ndjson"
    os.replace(stage.tail, idx / name)
    ix.write_manifest(model_dir, replace(m, tails=[*m.tails, name]))


def _same_place(model_dir: Path, snap: _Snap, end: int) -> ix.Manifest:
    """Under the lock: the manifest, when the log, the manifest and the tails are where the staging began; else `_Restage`."""
    m = ix.read_manifest(model_dir)
    _, tails = ix.manifest_paths(model_dir, m)
    scan = ix.scan_tails(tails)
    report = ix._health(model_dir, m, scan)
    if report.state is ix.Health.Behind:
        raise _Restage("the index is behind the log")
    report.require_current()
    if end != snap.start or m.tails != snap.tails or m.last_seq != snap.last_seq or scan.valid_seq != snap.valid_seq:
        raise _Restage("the index moved")
    return m


# == the load ==================================================================
def load(model_dir: str | Path, name: str, definition: Mapping[str, Any], rows: Iterable[Mapping[str, Any]], message: str, *,
         author: str, writer: Writer) -> LoadInfo:
    """Load `definition` and `rows` into the model in `model_dir` (a model whose main has no definition yet) as one commit.

    The definition's ops come first, then one value op per row. Memory is a chunk's, however many rows there are. Nothing
    is written to the log until the commit is complete. Raises `DefinitionError` for a row or definition that does not
    apply, `LogError` for a model that is not empty, `StoreBusy` when the lock is not free in the writer's timeout."""
    model_dir = Path(model_dir)
    if not isinstance(author, str) or not author.strip():
        raise DefinitionError("a load needs an author: who makes it, e.g. author='oren'")
    sweep(model_dir)
    at = writer.clock()
    started = time.monotonic()
    counts = {"cells": 0}
    stage = _Stage(model_dir)
    try:
        ops: Iterator[Op] | None = _checked_ops(definition, rows, counts)
        previous: tuple[Path, int] | None = None   # the staged log of the last staging, to name again after a race
        for attempt in range(MAX_ATTEMPTS):
            writer._repair_if_behind()
            try:
                snap, defn = _snapshot(model_dir)
            except _Restage:
                continue
            if not _is_empty(defn):
                raise LogError(f"{name} already has a definition ({len(defn['dimensions'])} dimensions, {len(defn['items'])} "
                               f"items, {len(defn['checks'])} checks): a load goes into an empty model; a bulk update of an "
                               "existing model is not supported yet, commit its changes instead")
            log = stage.log(0 if previous is None or previous[0] == stage.log(1) else 1)
            source = ops if previous is None else _ops_from(*previous)
            commit, ref, changes, size = _write_log(log, source, snap, author, at, message)
            ops = None
            if previous is not None:
                previous[0].unlink(missing_ok=True)
            previous = (log, changes)
            stage.tail.unlink(missing_ok=True)
            deriver = _Deriver(stage, max(snap.valid_seq, snap.last_seq), snap.base, commit.id, snap.counts["commit"] + 1,
                              strict=False)
            try:
                definition_rows = deriver.run(_ops_from(log, changes))
                seq = deriver.writer.seq
            finally:
                deriver.close()
            _step("staged")
            try:
                _publish(model_dir, writer, snap, stage, log, commit, ref, size, definition_rows, seq)
            except _Restage:
                shutil.rmtree(stage.dir / "tmp", ignore_errors=True)
                (stage.dir / "work.duckdb").unlink(missing_ok=True)
                continue
            seconds = time.monotonic() - started
            chunks = seq - max(snap.valid_seq, snap.last_seq)   # the blocks staged for it
            emit(logging.INFO, "load", model_dir.name, f"{model_dir.name}: loaded {counts['cells']} cells in 1 commit "
                 f"({changes} changes, {chunks} chunks), {seconds:.3f}s", cells=counts["cells"], changes=changes, commits=1,
                 chunks=chunks, seconds=round(seconds, 4))
            return LoadInfo(commit.id, commit.author, commit.at, commit.message, changes, counts["cells"])
        raise LogError(f"{name} kept changing under the load ({MAX_ATTEMPTS} attempts): try again")
    finally:
        stage.close()


def _publish(model_dir: Path, writer: Writer, snap: _Snap, stage: _Stage, log_stage: Path, commit: Commit, ref: Ref,
             size: int, definition_rows: list[dict[str, Any]], seq: int) -> None:
    log_path, lock_path = model_dir / "log.ndjson", model_dir / "lock"
    with WriterLock(lock_path, writer.timeout) as lock:
        _step("locked")
        log = LogFile(log_path, lock_path, writer.timeout)
        more, end = log.read_from(snap.start)
        if more:
            raise _Restage("the log moved")
        m = _same_place(model_dir, snap, end)
        if (log_path.stat().st_size if log_path.exists() else 0) != end:   # a crash left a cut-short line or changes with no
            with open(log_path, "r+b") as f:                                # commit: no writer is mid-write, drop them
                f.truncate(end)
        log._size = end
        log.append_file(log_stage, held=lock)
        _step("log_appended")
        _list_tail(model_dir, stage, m, snap, commit, ref, end + size, definition_rows, seq)
        _step("published")


# == repair of a load that was copied to the log and not published =============
@dataclass
class _Shape:
    commit: Commit
    ref: Ref
    changes: int
    end: int


def _scan_load(path: Path, start: int, snap: _Snap) -> _Shape | None:
    """If the log from `start` to its end is exactly one commit of `changes` on main's head and its ref move, each named
    as the chains say, what it is; else None. Reads a line at a time."""
    previous, ref_prev = snap.last["change"], snap.last["ref"]
    count, offset = 0, start
    commit = ref = None
    try:
        with open(path, "rb") as f:
            f.seek(start)
            for line in f:
                data = _parse(line)
                if data is None or ref is not None:
                    return None
                offset += len(line)
                rec = _record(data)
                if commit is None and rec.kind == "change":
                    if rec.id != chain_id(previous, rec.payload()):
                        return None
                    previous, count = rec.id, count + 1
                elif commit is None and isinstance(rec, Commit):
                    if (rec.id != chain_id(rec.parent, rec.payload()) or rec.parent != snap.head or not count
                            or rec.count != count or rec.last != previous):
                        return None
                    commit = rec
                elif commit is not None and isinstance(rec, Ref):
                    if (rec.id != chain_id(ref_prev, rec.payload()) or rec.name != "main" or rec.expected != snap.head
                            or rec.target != commit.id):
                        return None
                    ref = rec
                else:
                    return None
    except (LogError, KeyError, ValueError, TypeError):
        return None
    return None if commit is None or ref is None else _Shape(commit, ref, count, offset)


def repair(writer: Writer) -> bool:
    """Complete the index of a model whose log holds a load that was never published: derive its rows from the log, a
    chunk at a time, and list them. Returns True when it did; False when the log past the index is not one such commit
    (the caller then derives it the general way, `commit._derive`, which holds the commit in memory)."""
    model_dir = writer.dir
    log_path = model_dir / "log.ndjson"
    try:
        snap, defn = _snapshot(model_dir, behind_ok=True)
    except (ix.IndexProblem, OSError):
        return False
    if not _is_empty(defn) or not log_path.exists():
        return False
    shape = _scan_load(log_path, snap.start, snap)
    if shape is None:
        return False
    stage = _Stage(model_dir)
    try:
        deriver = _Deriver(stage, max(snap.valid_seq, snap.last_seq), snap.base, shape.commit.id, snap.counts["commit"] + 1,
                              strict=True)
        try:
            with open(log_path, "rb") as f:
                f.seek(snap.start)
                lines = (_parse(next(f)) for _ in range(shape.changes))
                definition_rows = deriver.run(Op.from_data(d["op"]) for d in lines)   # type: ignore[index]
            seq = deriver.writer.seq
        except (_NotALoad, TraceModelError):
            return False
        finally:
            deriver.close()
        with WriterLock(model_dir / "lock", writer.timeout):
            m = ix.read_manifest(model_dir)
            _, tails = ix.manifest_paths(model_dir, m)
            scan = ix.scan_tails(tails)
            if (log_path.stat().st_size != shape.end or m.tails != snap.tails or m.last_seq != snap.last_seq
                    or scan.valid_seq != snap.valid_seq):
                return False   # something moved: the caller looks again
            _list_tail(model_dir, stage, m, snap, shape.commit, shape.ref, shape.end, definition_rows, seq)
        return True
    finally:
        stage.close()


__all__ = ["LoadInfo", "load", "repair", "sweep"]
