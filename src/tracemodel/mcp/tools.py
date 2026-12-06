"""The tools. Each is a plain function over the session's repo; `Session.register` wraps it."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from .. import ops as tm_ops
from ..errors import DefinitionError, MissingValue, TraceModelError
from ..ops import Op
from ..values import Trace
from . import describe as describing
from .describe import CAP

if TYPE_CHECKING:
    from .session import Session




CHARS = 4000  # a result is cut at this many characters, for a wide table on few lines


def _cut(text: str, hint: str, limit: int = CAP * 3) -> str:
    lines = text.splitlines()
    if len(lines) > limit:
        text = "\n".join([*lines[:limit], f"... {len(lines) - limit} more lines; {hint}"])
    if len(text) > CHARS:
        text = text[:CHARS] + f"\n... cut at {CHARS} characters; {hint}"
    return text


def _where(coords: dict[str, str]) -> str:
    return f"[{', '.join(f'{d}={v}' for d, v in coords.items())}]" if coords else ""


def _require(**given: Any) -> None:
    missing = [k for k, v in given.items() if v is None]
    if missing:
        raise DefinitionError(f"this needs {', '.join(missing)}")


def _line(model: Any, item: str, coords: dict[str, str], found: Any, sources: bool = True) -> str:
    """One cell as a line: its value, and for an entered cell its source (a calculated one says so)."""
    line = f"{item}{_where(coords)} = {model.get(item, **coords)}"
    if found is None:
        return line + "  (calculated)"
    if sources and found.source:
        line += f"  source {found.source}"
    return line + ("  (entered over its formula)" if found.overrides_formula else "")


def _slice(model: Any, items: list[str] | None, coords: dict[str, str], sources: bool) -> str:
    """Every cell of some items at some labels (model.cells), one line each."""
    if not items and not coords:
        raise DefinitionError("slice needs items, coords, or both, e.g. coords={'use': 'offices'}")
    rows = model.cells(items or None, **coords).to_records()
    if not rows:
        return f"no item has those dims: {', '.join(coords)}"
    lines = []
    for r in rows[:CAP * 3]:
        value = "missing" if r["kind"] == "missing" else r["value"]
        line = f"{r['item']}{r['coords']} = {value}" + ("  (calculated)" if r["kind"] == "calculated" else "")
        lines.append(line + (f"  source {r['source']}" if sources and r["source"] else ""))
    if len(rows) > CAP * 3:
        lines.append(f"... {len(rows) - CAP * 3} more cells; name fewer items or narrow coords")
    return _cut("\n".join(lines), "name fewer items or narrow coords")


def _trace(traces: list[Trace], depth: int = 0) -> list[str]:
    out = []
    for t in traces:
        out.append("  " * depth + f"{'check ' if t.kind == 'check' else ''}{t.name}{_where(t.coords)}"
                   + (" (shown above)" if t.repeated else ""))
        out += _trace(t.children, depth + 1)
    return out


def read_tools(session: Session) -> list[Callable[..., Any]]:
    # each tool reads session.repo when it runs: the session may have opened the repo again

    def describe(scope: str | None = None, depth: int = 1, offset: int = 0) -> str:
        """Describe the model compactly. No scope: an outline (depth 0 names only, 1 one line each, 2 more detail).
        scope: dimensions, items or checks (the full list; offset pages it); dimension:NAME, item:NAME, check:ID or
        value:ITEM[dim=label,...] (one object as the op that makes it, to copy and edit); ops (the shape of every
        op `apply` takes)."""
        return describing.describe(session.repo.model, scope, depth, offset)

    def query(what: Literal["cell", "slice", "table", "precedents", "dependents", "evaluate"], item: str | None = None,
              coords: dict[str, str] | None = None, formula: str | None = None, deep: bool = False,
              items: list[str] | None = None, sources: bool = False) -> str:
        """Read values. what=slice: many cells in one call, one line each: items (a list; scalars too) and/or coords
        (every item that has those dims, e.g. {"use": "offices"}); sources=True adds each entered cell's source.
        what=cell: item and every dim in coords, give the value and its source; with some dims, the
        matching entries. table: item, as a grid. precedents or dependents: item and coords (deep=True follows them all
        the way). evaluate: formula, a lambda naming the items it reads, such as 'lambda revenue, cost: revenue - cost'."""
        model = session.repo.model
        coords = coords or {}
        if what == "cell":
            _require(item=item)
            try:
                found = model.entry(item, **coords)
            except MissingValue:  # a calculated cell has no entry of its own
                return f"{item}{_where(coords)} = {model.get(item, **coords)}  (calculated)"
            if not hasattr(found, "source"):
                return _cut(str(found), "name more dims in coords to narrow it")
            return _line(model, item, coords, found)
        if what == "slice":
            return _slice(model, items, coords, sources)
        if what == "table":
            _require(item=item)
            return _cut(str(model.table(item)), "ask for one cell, or a narrower item")
        if what in ("precedents", "dependents"):
            _require(item=item)
            traces = getattr(model, what)(item, deep, **coords)
            return _cut("\n".join(_trace(traces)) or f"{item}{_where(coords)} has no {what}", "use deep=False")
        if what == "evaluate":
            _require(formula=formula)
            return _cut(str(model.evaluate(formula)), "ask for less")

    def check(scope: str | None = None) -> str:
        """Run the checks. scope is one check id, or none for all. Failures come first, then the count that passed."""
        model = session.repo.model
        report = model.check()
        if scope is not None:
            describing.need(model.checks, scope, "check")
            report = report.filter(check=scope)
        failures = report.failures
        passed = len(report.results) - len(failures)
        summary = (f"{passed}/{len(report.results)} check runs passed, {len(report.errors)} errors, "
                   f"{len(report.warnings)} warnings")
        lines = [summary]
        for r in failures[:CAP]:
            kind = "ERROR" if r.error else ("FAIL" if r.check.severity == "error" else "WARN")
            detail = r.error or f"left {r.lhs} {getattr(r.expect, 'rule', '')} right {r.rhs} (diff {r.diff})"
            lines.append(f"{kind} {r.check.id}{_where(r.at)}: {detail}")
        if len(failures) > CAP:
            lines.append(f"... {len(failures) - CAP} more failures; check(scope=<id>) narrows it")
        return "\n".join(lines)

    def log(what: Literal["log", "show", "diff", "history"] = "log", ref: str | None = None, other: str | None = None, item: str | None = None,
            coords: dict[str, str] | None = None) -> str:
        """The repo's history. what=log: the commits, newest first. show: one commit (ref) and its changes.
        diff: what differs from commit or branch ref to other (default: now). history: every change to item at
        coords (or to the item's definition when coords is empty)."""
        repo = session.repo
        if what == "log":
            commits = repo.log()
            lines = [str(c) for c in commits[:CAP]] or ["(no commits)"]
            return "\n".join(lines + ([f"... {len(commits) - CAP} older commits"] if len(commits) > CAP else []))
        if what == "show":
            _require(ref=ref)
            commit = repo.show(ref)
            return _cut("\n".join([str(commit)] + [f"  {op.kind} {op.target}" for op in commit.ops]), "use diff")
        if what == "diff":
            _require(ref=ref)
            return _cut(str(repo.diff(ref, other)), "diff two nearer commits")
        if what == "history":
            _require(item=item)
            versions = repo.history(item, **(coords or {}))
            return _cut("\n".join(str(v) for v in versions) or "(no changes)", "give coords")

    return [describe, query, check, log]


def _check_key(i: int, op: Op) -> None:
    """A value op names a cell as {item, coords}; every other op names its object by one string."""
    if op.kind.startswith("value."):
        ok = isinstance(op.key, dict) and isinstance(op.key.get("item"), str) and isinstance(op.key.get("coords"), dict)
    else:
        ok = isinstance(op.key, str)
    if not ok:
        shape = '{"item": ..., "coords": {...}}' if op.kind.startswith("value.") else "a name"
        raise DefinitionError(f"op {i} ({op.kind}): its key is {shape}; describe(scope='ops') shows an example")


def _failing(report: Any) -> set[tuple[str, tuple[tuple[str, str], ...]]]:
    return {(r.check.id, tuple(r.at.items())) for r in report.errors}


def write_tools(session: Session) -> list[Callable[..., Any]]:
    def apply(ops: list[dict[str, Any]], message: str) -> str:
        """Change the model: apply a batch of operations and commit them as one commit, all of them or none. Each op is
        {kind, key, new}; describe(scope='ops') shows the shape of every kind, and describe(scope='item:NAME') (or
        dimension:, check:, value:) gives an existing object as the op that makes it, to copy and edit. Refused as a
        whole when an op is invalid, the policy denies one, or the batch makes a check fail that passed before.
        message says what changed and why."""
        repo = session.repo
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
            session.authorize(repo.author, op)
        if repo.status():
            repo.discard()
        model = repo.model
        before = _failing(model.check())
        existing = set(model.checks)  # a check added by this batch had no earlier pass to break
        try:
            with model.transaction():
                for i, op in enumerate(parsed, 1):
                    try:
                        current = tm_ops.state(model, op)
                        if op.old is not None and not tm_ops.same(op.old, current):
                            raise DefinitionError(f"{op.target} is not as the op says it was; read it again")
                        tm_ops.apply(model, Op(op.kind, op.key, current, op.new))
                    except (TraceModelError, KeyError, TypeError) as e:
                        raise DefinitionError(f"op {i} of {len(parsed)} ({op.kind} {op.target}): {e}") from e
            after = _failing(model.check())
            broken = sorted(run for run in after - before if run[0] in existing)
            if broken:
                runs = "; ".join(f"{c}{_where(dict(at))}" for c, at in broken[:CAP])
                raise DefinitionError(f"this batch makes checks fail that passed before: {runs}")
            commit = repo.commit(message)
        except DefinitionError as e:
            repo.discard()
            raise DefinitionError(f"{e}; nothing was committed") from e
        except BaseException:
            repo.discard()
            raise
        session.synced()
        lines = [f"committed {commit.short}: {len(commit.ops)} changes"]
        lines += [f"  {op.kind} {op.target}" for op in commit.ops[:CAP]]
        if len(commit.ops) > CAP:
            lines.append(f"  ... {len(commit.ops) - CAP} more")
        if after:
            lines.append(f"checks still failing: {len(after)} (check() lists them)")
        return "\n".join(lines)

    return [apply]
