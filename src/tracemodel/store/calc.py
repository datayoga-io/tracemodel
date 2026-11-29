"""Recalculating the cells a change reaches, for any backend that can answer a few questions about its state.

A backend gives a `StateReader`: the entered values, the calculated values, the dirty set (the cells a write reaches, and the
check runs that read them), the check results, the cells that hold a formula of their own, and the definition of the cells being
worked on. `recalculate` (a change) and `load` (a model just loaded) ask it, calculate with a `Model`, and return the rows to
store (`CellWrites`, `RunWrites`); they run no SQL and write nothing themselves.

Every formula, whether its text comes from a log, a definition row or a convert input, is parsed and run by `Model`
through the guarded compiler in `tracemodel.formula`, with its step limits. This module has no other way to run one: a
formula the guard refuses, or that fails when run, is that cell's error.
"""

from __future__ import annotations

import itertools
import json
import math
from abc import abstractmethod
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Protocol

import tracemodel as tm

from .. import dates, errors
from ..values import NIL
from . import fastjson

Key = tuple[str, tuple[str, ...]]   # (item, labels in the item's dim order)
Run = tuple[str, dict[str, str]]    # (check id, the run's coordinates)

CHUNK = 20_000   # cells calculated together: what bounds a batch's memory
_FORMULAS = 5000   # parsed cell formulas kept per definition


@dataclass
class Definition:
    """A model's definition with no values: what calculating a cell needs besides the values it reads."""

    model: tm.Model
    dims: dict[str, list[str]]
    version: int = 0
    formulas: dict[str, Any] = field(default_factory=dict)   # cell formulas parsed once, by their stored text


class Dirty(Protocol):
    """The cells a write reaches, and which of them have been calculated yet. Asked in chunks: nothing here is the whole set."""

    @abstractmethod
    def next(self, n: int) -> set[Key]:
        """Up to `n` cells not yet settled. The backend picks them in its own stable order, so chunks are the same every time (what
        comes back is a set: its order means nothing). A cell comes back until it is settled."""

    @abstractmethod
    def unsettled(self, key: Key) -> bool:
        """Is this cell reached by the write and not yet calculated?"""

    @abstractmethod
    def settle(self, keys: Iterable[Key]) -> None:
        """These cells have been calculated."""

    @abstractmethod
    def own(self, keys: Collection[Key]) -> set[Key]:
        """Of these cells, those that had a formula of their own or have one now (only their edges change)."""

    @abstractmethod
    def runs(self, n: int) -> Iterator[list[Run]]:
        """The check runs that read a reached cell, `n` at a time."""


class Marks(Protocol):
    """The cells a batch calculation has worked out early, as something's input, so that it does not work them out again."""

    @abstractmethod
    def has(self, key: Key) -> bool:
        """Was this cell calculated early?"""

    @abstractmethod
    def among(self, keys: Collection[Key]) -> set[Key]:
        """Of these cells (of one item), those calculated early."""

    @abstractmethod
    def add(self, keys: Iterable[Key]) -> None:
        """These cells were calculated (early, as an input, or in their turn)."""

    @abstractmethod
    def clear(self, item: str) -> None:
        """This item is done: its marks are no longer needed."""


class StateReader(Protocol):
    """What the calculation asks of a backend. Every method answers only for the keys it is given."""

    @abstractmethod
    def definition(self) -> Definition:
        """The model's definition (the `Model` is seeded and reset by the calculation)."""

    @abstractmethod
    def entered(self, keys: Collection[Key]) -> dict[Key, Any]:
        """The latest entered value of each key that has one: `tm.NIL` for nil, a dict for a cell formula
        (`{"formula": ...}`), else the stored value as JSON gives it. A missing cell is absent."""

    @abstractmethod
    def calculated(self, keys: Collection[Key]) -> dict[Key, tuple[str, Any]]:
        """The latest calculated state of each key that has one: (state, value), where `state` is value, nil, error,
        missing or entered, and `value` is the error text for an error, else the stored value as JSON gives it."""

    @abstractmethod
    def dirty(self) -> Dirty:
        """What a write reaches, kept by the backend (not in memory): the cells it changed (which the backend noted as the rows
        came in) and every cell that reads one of them, directly or down the chain, and the check runs that read any of those."""

    @abstractmethod
    def check_runs(self, keys: Collection[tuple[str, str]]) -> dict[tuple[str, str], tuple[bool, str | None, str | None]]:
        """The latest result of each check run, by (check id, run key): (passed, why, cells as JSON text)."""

    # -- what `load` asks, to calculate a model just loaded --
    @abstractmethod
    def begin_load(self) -> Marks:
        """A batch calculation starts: a fresh set of marks, kept by the backend (not in memory)."""

    @abstractmethod
    def formula_cells(self, item: str) -> Iterator[Key]:
        """The cells of this item that hold a formula of their own, a chunk at a time."""


@dataclass
class CellWrites:
    """Calculated-value rows to add and the dependency edges to change, for a set of cells."""

    rows: list[dict[str, Any]]    # key, state, value, err, commit_id
    edges: list[tuple[Key, Key]]  # (a cell that is read, the cell that reads it)
    drop_edges_to: set[Key]       # cells whose stored edges are replaced by `edges`


@dataclass
class RunWrites:
    """Check-result rows to add, and the edges from the cells each run reads (for a batch)."""

    rows: list[dict[str, Any]]    # check_id, run_key, passed, why, cells, commit_id
    edges: list[tuple[Key, str, str]]   # (a cell that is read, the check id, the run's key)


def recalculate(reader: StateReader, commit: int) -> Iterator[CellWrites | RunWrites]:
    """Recalculate what a write reaches, and the check runs that read any of it, in chunks of `CHUNK` cells.

    The reader knows which cells the write changed and reaches (`reader.dirty()`), and keeps them itself, so memory is a chunk, not
    the write. Yields what to store for each chunk. The caller stores it before asking for the next, because the next chunk reads
    the calculated values this one produced."""
    d = reader.definition()
    dirty = reader.dirty()
    while True:
        chunk = dirty.next(CHUNK)
        if not chunk:
            break
        cell_results, _, reads, _ = compute(reader, d, chunk, [], dirty.unsettled)
        dirty.settle(cell_results)
        own = dirty.own(set(cell_results))
        refuse_loops(cell_results, own)
        # a cell whose own formula was written or replaced gets its edges rewritten; the others keep theirs
        yield cell_writes(reader, commit, cell_results, reads, fresh=False, formula_changed=own)
    for runs in dirty.runs(CHUNK):
        _, run_results, _, run_reads = compute(reader, d, set(), runs, dirty.unsettled)
        yield run_writes(reader, commit, run_results, run_reads, fresh=False)


def load(reader: StateReader, apply: Callable[[CellWrites | RunWrites], None], commit: int, name: str, max_cells: int) -> None:
    """Calculate a model just loaded: every formula cell and every check run, in chunks. Items go in dependency order where that is
    known, but any order is correct: a chunk calculates what it reads and has not been calculated yet. `apply` stores what a chunk
    returns, before the next one is asked for."""
    d = reader.definition()
    model = d.model
    done: set[str] = set()
    marks = reader.begin_load()

    def settled(k: Key) -> bool:
        return k[0] in done or marks.has(k)

    def cells_of(item: str) -> Iterator[Key]:
        it = model.items[item]
        if it.formula is not None:
            labels = [model.dimensions[x].coords for x in it.dims]
            total = 1
            for x in labels:
                total *= len(x)
            if total > max_cells:
                raise ValueError(f"{name}: {item} has {total:,} cells to calculate, over the limit of {max_cells:,} "
                                 "(raise tracemodel.store.persistent.MAX_CALC_CELLS): a cell that is not tracked would leave "
                                 "the cells that read it wrong")
            for combo in itertools.product(*labels):
                yield item, tuple(str(x) for x in combo)
        yield from reader.formula_cells(item)

    for item in item_order(model):
        if model.items[item].formula is None and next(reader.formula_cells(item), None) is None:
            done.add(item)
            continue
        todo = iter(cells_of(item))
        while True:
            batch = list(itertools.islice(todo, CHUNK))
            if not batch:
                break
            early = marks.among(batch)
            chunk = [k for k in batch if k not in early]   # not already calculated as something's input
            if not chunk:
                continue
            cell_results, _, reads, _ = compute(reader, d, set(chunk), [], lambda k: not settled(k))
            cell_results = {k: v for k, v in cell_results.items() if not settled(k)}   # an input calculated early is written once
            refuse_loops(cell_results, lambda k: isinstance(reader.entered([k]).get(k), dict))
            marks.add(cell_results)
            apply(cell_writes(reader, commit, cell_results, reads, fresh=True, formula_changed=()))
        done.add(item)
        marks.clear(item)

    for check in model.checks.values():
        runs = [(check.id, at) for at in check.runs()]
        for i in range(0, len(runs), CHUNK):
            _, run_results, _, run_reads = compute(reader, d, set(), runs[i:i + CHUNK], lambda k: False)
            apply(run_writes(reader, commit, run_results, run_reads, fresh=True))


def compute(reader: StateReader, d: Definition, cells: set[Key], runs: list[Run], unsettled: Callable[[Key], bool]):
    """Calculate `cells` and the check `runs`, each from the values it reads, asked of the reader.

    What a cell reads comes from its formula's source, so it is known without values. An input is an entered
    value (asked for), or a formula cell: if it is `unsettled` (not yet calculated this write) or errored it is
    calculated too, else its stored value is asked for. Returns (results by cell, results by run, reads by cell,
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
        run_reads[(cid, fastjson.dumps(list(at.items())))] = rr
        pending_inputs |= set(rr)
    while pending_targets or pending_inputs:
        unknown = (pending_targets | pending_inputs) - kinds.keys()
        _classify(reader, d, unknown, kinds)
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
        for k, state, value in _calc_rows(reader, d, need_calc):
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
        if kinds[k][0] == "refused":   # the guard refused the cell's formula: that is the cell's error
            cell_results[k] = ("error", kinds[k][1])
            continue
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
    _carry_refusals(kinds, reads, cell_results)
    run_results: dict[tuple[str, str], tuple[str, list[dict[str, Any]]] | None] = {}
    for cid, at in runs:
        r = model.run_check(cid, at)
        if r.passed:
            run_results[(cid, fastjson.dumps(list(at.items())))] = None
        else:
            direct = [x for x in r.cells if all(r.at.get(dd) == v for dd, v in x.coords.items())]
            shown = r.missing or direct or r.cells[:1]
            run_results[(cid, fastjson.dumps(list(at.items())))] = (_why(r), [{"item": x.item, "coords": x.coords} for x in shown])
    return cell_results, run_results, reads, run_reads


def _carry_refusals(kinds: dict[Key, tuple], reads: dict[Key, list[Key]], results: dict[Key, tuple[str, Any]]) -> None:
    """A cell that reads a cell whose formula was refused cannot be calculated: it is an error too, never a
    missing value."""
    refused = {k: kinds[k][1] for k in kinds if kinds[k][0] == "refused"}
    changed = bool(refused)
    while changed:
        changed = False
        for k, rs in reads.items():
            if results.get(k, ("",))[0] == "error" or k not in results:
                continue
            for r in rs:
                if r in refused:
                    msg = f"DefinitionError: reads {r[0]} {list(r[1])}, whose formula was refused: {refused[r]}"
                    results[k] = ("error", msg)
                    refused[k] = msg
                    changed = True
                    break


def _classify(reader: StateReader, d: Definition, keys: set[Key], kinds: dict[Key, tuple]) -> None:
    """What each cell is: ("entered", value), ("formula", the cell's own formula), ("item",) when the item's
    formula calculates it, ("refused", why) when its own formula is one the guard refuses, or ("none",). Entered
    values and cell formulas are put in the model."""
    model = d.model
    stored = reader.entered(keys)
    for k in keys:
        item = k[0]
        dtype = model.items[item].dtype
        coords = dict(zip(model.items[item].dims, k[1]))
        if k not in stored:
            kinds[k] = ("item",) if model.items[item].formula is not None else ("none",)
            continue
        raw = stored[k]
        if isinstance(raw, dict):
            text = json.dumps(raw, sort_keys=True)
            f = d.formulas.get(text)
            if f is None:
                try:
                    f = tm.model._value_from_data(raw)   # parsed and compiled by the guarded compiler
                except (errors.TraceModelError, AttributeError, TypeError, ValueError, KeyError) as e:   # a malformed stored formula is that cell's error
                    kinds[k] = ("refused", f"{type(e).__name__}: {e}")
                    continue
                if len(d.formulas) > _FORMULAS:
                    d.formulas.clear()
                d.formulas[text] = f
            kinds[k] = ("formula", f)
            model.seed(entered=[(item, coords, f)])
        else:
            v = NIL if raw is NIL else _decode(dtype, raw, f"{item}{coords}")
            kinds[k] = ("entered", v)
            model.seed(entered=[(item, coords, v)])


def _calc_rows(reader: StateReader, d: Definition, keys: set[Key]) -> list[tuple[Key, str, Any]]:
    """The stored calculated value of each cell: (key, state, value ready to seed). No row is a missing cell."""
    model = d.model
    stored = reader.calculated(keys)
    out = []
    for k in keys:
        row = stored.get(k)
        if row is None or row[0] in ("missing", "entered"):
            out.append((k, "missing", None))
        elif row[0] == "error":
            out.append((k, "error", None))
        elif row[0] == "nil":
            out.append((k, "nil", NIL))
        else:
            out.append((k, "value", _decode(model.items[k[0]].dtype, row[1], k[0])))
    return out


def cell_writes(reader: StateReader, commit: int, results: dict[Key, tuple[str, Any]], reads: dict[Key, list[Key]],
                fresh: bool, formula_changed: Iterable[Key]) -> CellWrites:
    """The calculated values that changed, and the dependency edges of the cells with a formula of their own that
    changed; a batch writes every edge, a change only those, because the others do not change."""
    prior = {} if fresh else reader.calculated(list(results))
    rows = []
    for k, (state, value) in results.items():
        before = prior.get(k)
        if state in ("missing", "entered"):
            if before is None or before[0] in ("missing", "entered"):
                continue   # no calculated value, and none was kept
        elif before is not None and before[0] == state and before[1] == value:
            continue
        if state == "value" and isinstance(value, float) and not math.isfinite(value):
            state, value = "error", f"the result is {value!r}, which is not a number a store can keep"
        rows.append({"key": k, "state": state, "value": value if state == "value" else None,
                     "err": value if state == "error" else None, "commit_id": commit})
    formula_changed = set(formula_changed)
    written = [k for k in results if fresh or k in formula_changed]
    edges = [(s, k) for k in written for s in reads.get(k, ())]
    return CellWrites(rows, edges, set() if fresh else formula_changed)


def run_writes(reader: StateReader, commit: int, results: dict[tuple[str, str], Any], reads: dict[tuple[str, str], list[Key]],
               fresh: bool) -> RunWrites:
    """The check results that changed, and (for a batch) the edges from the cells each run reads."""
    prior = {} if fresh else reader.check_runs(list(results))
    rows = []
    for (cid, rk), failure in results.items():
        before = prior.get((cid, rk))
        if failure is None:
            if before is not None and not before[0]:
                rows.append({"check_id": cid, "run_key": rk, "passed": True, "why": None, "cells": None, "commit_id": commit})
        else:
            why, cells = failure
            text = fastjson.dumps(cells)
            if before is None or before[0] or before[1] != why or before[2] != text:
                rows.append({"check_id": cid, "run_key": rk, "passed": False, "why": why, "cells": text, "commit_id": commit})
    edges = []
    if fresh:
        edges = [(s, cid, rk) for (cid, rk), rr in reads.items() for s in rr]
    return RunWrites(rows, edges)


def refuse_loops(results: dict[Key, tuple[str, Any]], formula_cells: Collection[Key] | Callable[[Key], bool]) -> None:
    """A cell formula that reads itself through other cells is a mistake in what was written: refuse the write, as
    `set_value` refuses it in a model. `formula_cells` are the cells with a formula of their own, as a collection or a test."""
    is_own = formula_cells if callable(formula_cells) else formula_cells.__contains__
    for k, state in results.items():
        if state[0] == "error" and "circular formula" in str(state[1]) and is_own(k):
            raise errors.DefinitionError(str(state[1]).split(": ", 1)[-1])


def _plain(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (date, datetime)) else v


def _decode(dtype: type, v: Any, where: str) -> Any:
    """A stored value as the model holds it: a date or datetime item's text becomes a date again."""
    if v is not None and dtype in dates.TEMPORAL:
        return dates.coerce(dtype, v, where)
    return v


def _why(r: Any) -> str:
    """Why a failing check run fails, in a sentence."""
    if r.error:
        return r.error
    if r.missing:
        return "; ".join(f"{c.item} {', '.join(f'{d}={v}' for d, v in c.coords.items())} has no value" for c in r.missing)
    if r.lhs is not None and r.rhs is not None:
        return f"{r.lhs:g} against {r.rhs:g}" if isinstance(r.lhs, (int, float)) else f"{r.lhs} against {r.rhs}"
    return "the rule does not hold"


def formula_text(f: Any) -> str | None:
    if isinstance(f, dict):
        return f.get("python") or f.get("source")
    return f


def item_order(model: tm.Model) -> list[str]:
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

