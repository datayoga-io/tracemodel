"""The tools over one model of a persistent store: the same names and results as the repo's (`tools.py`), read through the store's
queries and written through `Store.apply`. Nothing is loaded whole except for the few reads that need every value (`WHOLE_LIMIT`)."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from .. import ops as tm_ops
from ..errors import DefinitionError, MissingValue, TraceModelError
from ..model import _source_text
from ..ops import Op
from . import describe as describing
from .describe import CAP
from .tools import _cut, _require, _trace, _where

if TYPE_CHECKING:
    from .session import StoreSession

WHOLE_LIMIT = 200_000     # the most cells a store may hold for a tool to load its model whole
_VALUE = re.compile(r"^value:([^\[\]]+)\[(.*)\]$")


def _show(v: Any) -> str:
    return "nil" if v is None else str(v)


def _cell_line(item: str, coords: dict[str, str], c: dict[str, Any], source: Any = None) -> str:
    """One cell as a line, as the repo's tools give it."""
    value = f"error: {c['err']}" if c.get("err") else ("missing" if c.get("v") is None and not c.get("nil") else _show(c.get("v")))
    line = f"{item}{_where(coords)} = {value}"
    return line + (f"  source {source}" if source else "")


def read_tools(session: StoreSession) -> list[Callable[..., Any]]:
    store, name = session.store, session.name

    def describe(scope: str | None = None, depth: int = 1, offset: int = 0) -> str:
        """Describe the model compactly. No scope: an outline (depth 0 names only, 1 one line each, 2 more detail).
        scope: dimensions, items or checks (the full list; offset pages it); dimension:NAME, item:NAME, check:ID or
        value:ITEM[dim=label,...] (one object as the op that makes it, to copy and edit); ops (the shape of every
        op `apply` takes)."""
        model = session.model()
        if scope is not None and (match := _VALUE.match(scope)):
            item, coords = match[1], dict(p.strip().partition("=")[::2] for p in match[2].split(",") if p.strip())
            if item not in model.items:
                describing.need(model.items, item, "item")
            if set(coords) != set(model.items[item].dims):
                raise DefinitionError(f"{scope!r} names more than one cell; name every dimension of {item!r}: {', '.join(model.items[item].dims)}")
            got = store.read_cell(name, item, coords)
            history = got["history"]
            if got["kind"] != "entered" or not history or got.get("v") is None and not got.get("nil") and not history[-1]["value"]:
                raise MissingValue(f"{item}{_where(coords)} has no entered value")
            last = history[-1]
            data = {"formula": last["value"]["formula"]} if isinstance(last["value"], dict) else {"value": last["value"]}
            return describing._op("value.set", {"item": item, "coords": coords}, data | {"source": last["source"]})
        cells = next(m["cells"] for m in store.models() if m["name"] == name)
        return describing.describe(model, scope, depth, offset, cells)

    def query(what: Literal["cell", "slice", "table", "precedents", "dependents", "evaluate"], item: str | None = None,
              coords: dict[str, str] | None = None, formula: str | None = None, deep: bool = False,
              items: list[str] | None = None, sources: bool = False) -> str:
        """Read values. what=slice: many cells in one call, one line each: items (a list; scalars too) and/or coords
        (every item that has those dims, e.g. {"use": "offices"}); sources=True adds each entered cell's source.
        what=cell: item and every dim in coords, give the value and its source; with some dims, the
        matching entries. table: item, as a grid. precedents or dependents: item and coords (deep=True follows them all
        the way). evaluate: formula, a lambda naming the items it reads, such as 'lambda revenue, cost: revenue - cost'."""
        model = session.model()
        coords = coords or {}
        if what == "cell":
            _require(item=item)
            describing.need(model.items, item, "item")
            dims = model.items[item].dims
            if set(coords) == set(dims):
                got = store.read_cell(name, item, coords)
                src = got["history"][-1]["source"] if got["kind"] == "entered" and got["history"] else None
                return _cell_line(item, coords, got, src) + ("  (calculated)" if got["kind"] == "calc" else "")
            unknown = set(coords) - set(dims)
            if unknown:
                raise DefinitionError(f"{item} has no dimension {', '.join(sorted(unknown))}; its dimensions are {', '.join(dims)}")
            return _slice(session, [item], coords, False)
        if what == "slice":
            return _slice(session, items, coords, sources)
        if what == "table":
            _require(item=item)
            return _cut(str(session.whole(WHOLE_LIMIT).table(item)), "ask for one cell, or a narrower item")
        if what in ("precedents", "dependents"):
            _require(item=item)
            traces = getattr(model, what)(item, deep, **coords)
            return _cut("\n".join(_trace(traces)) or f"{item}{_where(coords)} has no {what}", "use deep=False")
        if what == "evaluate":
            _require(formula=formula)
            return _cut(str(session.whole(WHOLE_LIMIT).evaluate(formula)), "ask for less")

    def check(scope: str | None = None) -> str:
        """Run the checks. scope is one check id, or none for all. Failures come first, then the count that passed."""
        model = session.model()
        if scope is not None:
            describing.need(model.checks, scope, "check")
        ids = [scope] if scope is not None else list(model.checks)
        total = sum(sum(1 for _ in model.checks[i].runs()) for i in ids)
        failures = [f for f in store.check_failures(name) if f["check_id"] in ids]
        lines = [f"{total - len(failures)}/{total} check runs passed, {len(failures)} failing"]
        for f in failures[:CAP]:
            kind = "FAIL" if model.checks[f["check_id"]].severity == "error" else "WARN"
            lines.append(f"{kind} {f['check_id']}{_where(f['at'])}: {f['why']}")
        if len(failures) > CAP:
            lines.append(f"... {len(failures) - CAP} more failures; check(scope=<id>) narrows it")
        return "\n".join(lines)

    def log(what: Literal["log", "show", "diff", "history"] = "log", ref: str | None = None, other: str | None = None, item: str | None = None,
            coords: dict[str, str] | None = None) -> str:
        """The model's history. what=log: the commits, newest first. show: one commit (ref: its number) and the values it entered.
        history: every value entered for item at coords. (A store keeps no branches, and no diff of definitions: diff is not available.)"""
        if what == "log":
            commits = store.commits(name)
            lines = [f"{i}  {message}" for i, message in reversed(commits[-CAP:])] or ["(no commits)"]
            return "\n".join(lines + ([f"... {len(commits) - CAP} older commits"] if len(commits) > CAP else []))
        if what == "show":
            _require(ref=ref)
            try:
                number = int(ref)
            except (TypeError, ValueError):
                raise DefinitionError(f"a commit of a store is its number, e.g. ref='3'; got {ref!r}") from None
            known = dict(store.commits(name))
            if number not in known:
                raise DefinitionError(f"no commit {number}; the commits are 1 to {max(known, default=0)}")
            rows = store.cells(name, number)
            lines = [f"{number}  {known[number]}  ({len(rows)} values entered)"]
            lines += [f"  value:{r['line_item']}{_where(r['coords'])} = {_show(r.get('value', r.get('formula')))}" for r in rows[:CAP]]
            if len(rows) > CAP:
                lines.append(f"  ... {len(rows) - CAP} more")
            return _cut("\n".join(lines), "use history for one cell")
        if what == "diff":
            raise DefinitionError("diff is not available on a store: it keeps no branches; show lists the values a commit entered")
        if what == "history":
            _require(item=item)
            if not coords:
                raise DefinitionError("history of a store is per cell: give coords (a definition's history is not kept)")
            got = store.read_cell(name, item, coords)
            rows = [f"{h['commit']}  {h['message']}  = {_show(h['value'])}" + (f"  source {h['source']}" if h["source"] else "") for h in got["history"]]
            return _cut("\n".join(rows) or "(no changes)", "give coords")

    return [describe, query, check, log]


def _slice(session: StoreSession, items: list[str] | None, coords: dict[str, str], sources: bool) -> str:
    """Every cell of some items at some labels, one line each: a query on the store, a page of it."""
    model = session.model()
    if not items and not coords:
        raise DefinitionError("slice needs items, coords, or both, e.g. coords={'use': 'offices'}")
    unknown = [d for d in coords if d not in model.dimensions]
    if unknown:
        raise DefinitionError(f"no dimension {', '.join(unknown)}; the dimensions are {', '.join(list(model.dimensions)[:CAP])}")
    names = list(items) if items else [i for i, it in model.items.items() if set(coords) <= set(it.dims)]
    for i in names:
        describing.need(model.items, i, "item")
    if not names:
        return f"no item has those dims: {', '.join(coords)}"
    where = {d: [label] for d, label in coords.items()}
    rows = session.store.read_cells(session.name, names, where=where, limit=CAP * 3 + 1)
    if not rows:
        return f"no cells at those coords: {', '.join(f'{d}={v}' for d, v in coords.items())}" if coords else "no cells"
    lines = []
    for r in rows[:CAP * 3]:
        calculated, src = False, None
        if model.items[r["item"]].formula is not None or sources:   # only a cell's own record says whether it is calculated, and its source
            got = session.store.read_cell(session.name, r["item"], r["coords"])
            calculated = got["kind"] == "calc"
            if sources and not calculated and got["history"] and got["history"][-1]["source"]:
                src = _source_text(got["history"][-1]["source"])
        lines.append(_cell_line(r["item"], r["coords"], r, src) + ("  (calculated)" if calculated else ""))
    if len(rows) > CAP * 3:
        lines.append("... more cells; name fewer items or narrow coords")
    return _cut("\n".join(lines), "name fewer items or narrow coords")


def write_tools(session: StoreSession) -> list[Callable[..., Any]]:
    store, name = session.store, session.name

    def apply(ops: list[dict[str, Any]], message: str) -> str:
        """Change the model: apply a batch of operations and commit them as one commit, all of them or none. Each op is
        {kind, key, new}; describe(scope='ops') shows the shape of every kind, and describe(scope='item:NAME') (or
        dimension:, check:, value:) gives an existing object as the op that makes it, to copy and edit. Refused as a
        whole when an op is invalid, the policy denies one, or the batch makes a check fail that passed before.
        message says what changed and why. (On a store a change of dimensions, items, formulas or checks calculates the
        whole model again, which takes longer than a change of values.)"""
        from .tools import _check_key
        if not isinstance(ops, list) or not ops:
            raise DefinitionError("apply needs a list of ops; describe(scope='ops') shows their shapes")
        if not isinstance(message, str) or not message.strip():
            raise DefinitionError("apply needs a message: what changed and why")
        parsed: list[Op] = []
        for i, data in enumerate(ops, 1):
            try:
                parsed.append(Op.from_data(data))
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                raise DefinitionError(f"op {i} is not an op ({e}); describe(scope='ops') shows their shapes") from None
        for i, op in enumerate(parsed, 1):
            _check_key(i, op)
        for op in parsed:  # the policy sees every op before any is applied
            session.authorize(session.author, op)
        model = session.model()
        for i, op in enumerate(parsed, 1):   # an op that says what it replaces must still find it so
            if op.old is not None and not op.kind.startswith("value."):
                try:
                    current = tm_ops.state(model, op)
                except (TraceModelError, KeyError, TypeError) as e:
                    raise DefinitionError(f"op {i} of {len(parsed)} ({op.kind} {op.target}): {e}") from e
                if not tm_ops.same(op.old, current):
                    raise DefinitionError(f"op {i} of {len(parsed)} ({op.kind} {op.target}): {op.target} is not as the op says it was; read it again; nothing was committed")
        try:
            commit = store.apply(name, parsed, message, keep_passing=True)
        except (TraceModelError, KeyError, TypeError) as e:
            raise DefinitionError(f"{e}; nothing was committed") from e
        if all(op.kind.startswith("value.") for op in parsed):
            session.values_changed(commit)
        else:
            session.invalidate()
        failing = len(store.check_failures(name))
        lines = [f"committed {commit}: {len(parsed)} changes"]
        lines += [f"  {op.kind} {op.target}" for op in parsed[:CAP]]
        if len(parsed) > CAP:
            lines.append(f"  ... {len(parsed) - CAP} more")
        if failing:
            lines.append(f"checks still failing: {failing} (check() lists them)")
        return "\n".join(lines)

    return [apply]
