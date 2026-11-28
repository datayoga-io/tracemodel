"""What the grid asks of a model, as plain data: definitions, cells, a cell's detail, edits and commits.

Everything here goes through tracemodel's public API (a `Repo`, its `Model`, `check()`), except
one read of a calculated cell's exact reads, noted where it is made.
"""

from __future__ import annotations

import itertools
import re
import threading
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

import tracemodel as tm

from . import query as qry

MAIN = "main"
DENSE_LIMIT = 1_000   # an item with more combinations of labels than this sends only the cells that exist
BRANCH_NAME = re.compile(r"\S+")   # any text without whitespace, so feat/x and v2.1 work
EDIT_SOURCE = {"document": "Studio edit", "section": "Grid", "url": "studio://grid"}


class Studio:
    """A repo opened by one author, and the views on it that the grid needs."""

    def __init__(self, repo: tm.Repo, title: str, views: list[dict[str, Any]]):
        self.repo, self.title, self.views = repo, title, views
        self.read_only = False   # True for a model opened from a store: the grid shows it and changes nothing
        self.lock = threading.RLock()
        self.settings: qry.Settings | None = None   # where the saved queries are kept; none: they last until the studio stops
        self.queries: list[dict[str, Any]] = []

    # == what the model is ==
    def definition(self) -> dict[str, Any]:
        with self.lock:
            m = self.repo.model
            return {
                "title": self.title,
                "readOnly": self.read_only,
                "branch": self.repo.branch,
                "head": self.repo.head[:8],
                "dimensions": {name: {"title": d.description or "", "attrs": dict(d.attrs), "labels": [{"code": l, "description": l.description if l.description != str(l) else None, "attrs": dict(l.attrs)}
                                                 for l in d.labels]} for name, d in m.dimensions.items()},
                "items": {name: _item(i) for name, i in m.items.items()},
                "checks": [{"id": c.id, "description": c.description or ""} for c in m.checks.values()],
                "tables": tables_of(m),
                "views": self.views,
                "queries": self.queries,
            }

    # == the Query tab: ask for any measures over any dimensions, and keep the ones worth keeping ==
    def keep_queries_in(self, settings: qry.Settings) -> None:
        """Load the saved queries from `settings`, and keep every change there."""
        self.settings = settings
        self.queries = settings.load()

    def scan(self, item: str, where: dict[str, list[str]], limit: int) -> Iterable[tuple[dict[str, str], Any]]:
        """The cells of `item` that have a value, as (coords, value), those whose dimensions have one of the labels in `where`. A model
        in memory is read a table at a time; a store overrides this to ask for only these cells, at most `limit`."""
        with self.lock:
            dims = list(self.repo.model.items[item].dims)
        got = self.cells([item])["cells"].get(item, {})
        for key, c in got.items():
            if c.get("v") is None:
                continue
            coords = dict(zip(dims, key.split("|"), strict=False))
            if all(coords.get(d) in labels for d, labels in where.items()):
                yield coords, c["v"]

    def run_query(self, data: Any) -> dict[str, Any]:
        return qry.run(self, data)

    def save_query(self, title: Any, data: Any, id: str | None = None) -> dict[str, Any]:
        """Keep a query under a name (a new one, or the one `id` names), and say what was kept."""
        with self.lock:
            model = self.repo.model
            spec = qry.Spec(data, model.items, model.dimensions)
            kept = {"id": id or qry.new_id(), "title": qry.clean_title(title), "query": spec.to_data()}
            rest = [x for x in self.queries if x["id"] != kept["id"]]
            if id and len(rest) == len(self.queries):
                raise tm.TraceModelError(f"no saved view {id!r}")
            queries = [kept if x["id"] == kept["id"] else x for x in self.queries] if id else [*rest, kept]
            if self.settings is not None:
                self.settings.save(queries)
            self.queries = queries
            return kept

    def delete_query(self, id: str) -> None:
        with self.lock:
            queries = [x for x in self.queries if x["id"] != id]
            if len(queries) == len(self.queries):
                raise tm.TraceModelError(f"no saved view {id!r}")
            if self.settings is not None:
                self.settings.save(queries)
            self.queries = queries

    # == the numbers ==
    def cells(self, items: Iterable[str] | None = None) -> dict[str, Any]:
        """The cells of `items` (every item when left out): the value (None when missing), whether it was entered as
        nil, and the keys with changes not yet committed. A page asks for the items of the table it shows, so a model
        of thousands of items costs what the table on screen costs; an unknown name is skipped."""
        wanted = None if items is None else set(items)
        with self.lock:
            m = self.repo.model
            out: dict[str, dict[str, Any]] = {}
            entered: dict[str, list[dict[str, str]]] = {}
            for (item_name, _), e in m._entries.items():   # the entered cells by item (a private read, like Model._deps below)
                if wanted is None or item_name in wanted:
                    entered.setdefault(item_name, []).append(e.coords)
            for name, item in m.items.items():
                if wanted is not None and name not in wanted:
                    continue
                cells = {}
                size = 1
                for d in item.dims:
                    size *= len(m.dimensions[d].coords)
                if size <= DENSE_LIMIT:   # a blank for every combination: the grid draws them as empty
                    for labels in itertools.product(*(m.dimensions[d].coords for d in item.dims)):
                        cells["|".join(labels)] = _cell(m, item, dict(zip(item.dims, labels)))
                else:                     # too many combinations to list: only the cells that exist, the rest are blank to the page
                    for coords in entered.get(name, ()):
                        cells["|".join(coords[d] for d in item.dims)] = _cell(m, item, coords)
                out[name] = cells
            return {"cells": out, "pending": sorted(self._pending(m)), "changes": len(_rows(self.repo.status())) or len(self.repo.status()),
                    "head": self.repo.head[:8]}

    def _pending(self, m: tm.Model) -> set[str]:
        keys = set()
        for op in self.repo.status():
            if op.kind in ("value.set", "value.clear"):
                item = op.key["item"]
                if item not in m.items:  # its item was removed after the value was entered
                    continue
                keys.add(item + "|" + "|".join(op.key["coords"][d] for d in m.items[item].dims))
        return keys

    def cell(self, item: str, coords: dict[str, str]) -> dict[str, Any]:
        """One cell with what's behind it: its source and history, or its formula and what it read."""
        with self.lock:
            m = self.repo.model
            it = m.item(item)
            out: dict[str, Any] = {"item": item, "coords": coords, "kind": "calc" if it.formula else "entered",
                                   **_cell(m, it, coords), "formula": it.formula.source if it.formula else None,
                                   "checks": self._failing_here(m, item, coords)}
            if it.formula is not None:
                out["reads"] = _reads(m, it, coords)
                return out
            try:
                entry = m.entry(item, **coords)
                out["source"] = dict(entry.source)
            except tm.MissingValue:
                out["source"] = None
            versions = self.repo.history(item, **coords)
            out["history"] = [_version(v) for v in reversed(versions)]  # newest first
            out["approved_by"] = self.repo.approved_by(item, **coords) if versions else None
            return out

    def checks(self) -> list[dict[str, Any]]:
        """Each check with the cells its failing runs read, and why they fail."""
        with self.lock:
            m = self.repo.model
            report = m.check()
            out = []
            for check in m.checks.values():
                failing = []
                for r in report.results:
                    if r.check.id != check.id or r.passed:
                        continue
                    # A missing cell is the failure. Otherwise the cells the rule reads at the run's own coordinates;
                    # `cells` also holds everything those were calculated from, which would mark the whole model.
                    direct = [c for c in r.cells if all(r.at.get(d) == v for d, v in c.coords.items())]
                    shown = r.missing or direct or r.cells[:1]
                    failing.append({"at": r.at, "why": _why(r),
                                    "cells": [{"item": c.item, "coords": c.coords} for c in shown]})
                out.append({"id": check.id, "description": check.description or "", "failing": failing})
            return out

    def _failing_here(self, m: tm.Model, item: str, coords: dict[str, str]) -> list[dict[str, Any]]:
        here = []
        for c in self.checks():
            for run in c["failing"]:
                if any(x["item"] == item and x["coords"] == coords for x in run["cells"]):
                    here.append({"id": c["id"], "why": run["why"]})
        return here

    # == changing it ==
    def set_value(self, item: str, coords: dict[str, str], value: Any, nil: bool = False) -> None:
        with self.lock:
            m = self.repo.model
            if nil:
                m.set_value(item, coords, tm.NIL, EDIT_SOURCE)
            elif value is None:
                m.clear_value(item, coords)
            else:
                m.set_value(item, coords, value, EDIT_SOURCE)

    # == its shape: members of a dimension (rows) and items (columns) ==
    def add_member(self, dim: str, code: str, description: str, values: dict[str, Any]) -> None:
        """Add a label to a dimension, with the values to give it (a pointer to its parent, say), or nothing at all."""
        with self.lock:
            m = self.repo.model
            code = (code or "").strip()
            if dim not in m.dimensions:
                raise tm.UnknownCoord(f"no dimension {dim!r}")
            if not code:
                raise tm.DefinitionError("a new row needs a code")
            if code in m.dimensions[dim].coords:
                raise tm.DefinitionError(f"{dim} {code} already exists")
            with m.transaction():  # all of it, or none
                m.add_coords(dim, [(code, description.strip()) if description.strip() else code])
                for item, value in values.items():
                    if m.item(item).dims != (dim,):
                        raise tm.DefinitionError(f"{item} is not an item of {dim} alone")
                    m.set_value(item, {dim: code}, value, EDIT_SOURCE)

    def remove_member(self, dim: str, code: str) -> None:
        with self.lock:
            self.repo.model.remove_coords(dim, [code])

    def member_impact(self, dim: str, code: str) -> dict[str, Any]:
        """What removing a label would take with it, and what stops it."""
        with self.lock:
            m = self.repo.model
            if dim not in m.dimensions or code not in m.dimensions[dim].coords:
                raise tm.UnknownCoord(f"no {dim} {code!r}")
            values = 0
            for item in m.items.values():
                if dim in item.dims and item.formula is None:
                    try:
                        values += len(m.entry(item.name, **{dim: code}).rows) if len(item.dims) > 1 else 1
                    except tm.TraceModelError:
                        pass
            pointed = []
            for item in m.items.values():
                if item.ref == dim:
                    for labels in itertools.product(*(m.dimensions[d].coords for d in item.dims)):
                        coords = dict(zip(item.dims, labels))
                        if _cell(m, item, coords).get("v") == code:
                            pointed.append({"item": item.name, "coords": coords})
            return {"values": values, "pointed_by": pointed}

    def add_item(self, spec: dict[str, Any]) -> None:
        with self.lock:
            m = self.repo.model
            kind = spec.get("dtype", "float")
            dtype: Any = tm.Ref(spec["ref"]) if kind == "ref" else kind
            unit = (spec.get("unit") or "").strip()
            m.add_item(spec["name"].strip(), spec["dims"], dtype, {"unit": unit} if unit else None,
                       formula=(spec.get("formula") or "").strip() or None,
                       description=(spec.get("description") or "").strip() or None)

    def update_item(self, name: str, description: str | None, unit: str | None, formula: str | None, set_formula: bool) -> None:
        with self.lock:
            m = self.repo.model
            item = m.item(name)
            with m.transaction():
                if description is not None or unit is not None:
                    attrs = dict(item.attrs)
                    if unit is not None:
                        attrs.pop("unit", None)
                        if unit.strip():
                            attrs["unit"] = unit.strip()
                    m.update_item(name, attrs=attrs, description=(description if description is not None else item.description) or None)
                if set_formula:
                    m.set_formula(name, (formula or "").strip() or None)

    def remove_item(self, name: str) -> None:
        with self.lock:
            self.repo.model.remove_item(name)

    def item_impact(self, name: str) -> dict[str, Any]:
        """The values an item holds, and the formulas and checks that read it (which would refuse its removal)."""
        with self.lock:
            m = self.repo.model
            item = m.item(name)
            values = 0
            if item.formula is None:
                values = sum(1 for labels in itertools.product(*(m.dimensions[d].coords for d in item.dims))
                             if _cell(m, item, dict(zip(item.dims, labels))).get("v") is not None
                             or _cell(m, item, dict(zip(item.dims, labels))).get("nil"))
            needles = (f'["{name}"]', f"['{name}']")
            readers = [i.name for i in m.items.values() if i.name != name and i.formula is not None
                       and any(n in i.formula.source for n in needles)]
            readers += [c.id for c in m.checks.values() if any(n in c.expect.source for n in needles)]
            return {"values": values, "read_by": readers}

    def discard(self) -> None:
        with self.lock:
            self.repo.discard()

    def commit(self, message: str) -> dict[str, Any]:
        with self.lock:
            self.repo.model  # noqa: B018 - make sure the model is built before committing
            info = self.repo.commit(message)
            return _commit(info)

    def log(self, branch: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            return [_commit(c) for c in self.repo.log(branch)]

    # == what changed ==
    def changes(self) -> dict[str, Any]:
        """The changes not yet committed, one row per object (an object edited twice is one change)."""
        with self.lock:
            self.repo.model  # noqa: B018 - make sure the model is built before reading its journal
            return {"branch": self.repo.branch, "rows": _rows(self.repo.status())}

    def commit_detail(self, commit: str) -> dict[str, Any]:
        with self.lock:
            info = self.repo.show(commit)
            return {**_commit(info), "rows": _rows(info.ops)}

    # == proposals: what a branch changes against main, who decided what, and landing it ==
    def compare(self, branch: str, onto: str = MAIN) -> dict[str, Any]:
        with self.lock:
            self._known(branch, onto)
            report = self.repo.review(branch, onto)
            conflicts = self.repo.conflicts(branch, onto)
            differs = {c.target for c in self.repo.diff(onto, branch)}   # what main doesn't have yet: a merged change drops out
            report.items = [i for i in report.items if i.target in differs]
            accepted = {i.target for i in report.accepted()}
            clash = [c for c in conflicts if c.target in accepted]
            if not report.items:
                reason = f"{branch} changes nothing against {onto}."
            elif self.repo.status():
                reason = "Commit or discard the pending changes first."
            elif clash:
                reason = f"{len(clash)} accepted change{'s' if len(clash) != 1 else ''} conflict with {onto}."
            elif not accepted:
                reason = "Nothing is accepted yet."
            else:
                reason = ""
            return {
                "branch": branch, "onto": onto, "ahead": self._ahead(branch, self.repo.log(branch)),
                "items": [{"target": i.target, "kind": i.kind, "change": i.change, "title": _title(i.target),
                           "before": _show(i.before, i.kind), "after": _show(i.after, i.kind), "author": i.author,
                           "commit": i.commit[:8], "decision": i.decision, "by": i.by, "note": i.note,
                           "comments": list(i.comments), "own": i.author == self.repo.author} for i in report.items],
                "calculated": [{"target": c.target, "title": _title(c.target), "change": c.change, "before": _json(c.before), "after": _json(c.after),
                                "waiting": list(c.because)} for c in report.calculated],
                "conflicts": [{"target": c.target, "title": _title(c.target), "base": _show(c.base, c.target),
                               "ours": _show(c.ours, c.target), "theirs": _show(c.theirs, c.target)} for c in conflicts],
                "mergeable": not reason, "reason": reason,
            }

    def rule(self, branch: str, action: str, scopes: list[str], note: str = "") -> None:
        with self.lock:
            self._known(branch)
            if action == "comment":
                if len(scopes) != 1:
                    raise tm.DefinitionError("a comment is on one change")
                self.repo.comment(branch, scopes[0], note)
            elif action in ("accept", "reject"):
                (self.repo.accept if action == "accept" else self.repo.reject)(branch, *scopes, note=note)
            else:
                raise tm.DefinitionError(f"a ruling is accept, reject or comment, not {action!r}")

    def merge(self, branch: str, message: str = "") -> dict[str, Any]:
        """Land what was accepted on `branch` onto main as one commit."""
        with self.lock:
            self._known(branch)
            done = self.repo.approve(branch, MAIN, message=message.strip() or None)
            if done.commit is None:
                raise tm.LogError(f"everything accepted on {branch!r} is already on {MAIN!r}")
            return {"commit": _commit(done.commit) if done.commit else None, "landed": list(done.landed),
                    "left": list(done.left)}

    def _known(self, *names: str) -> None:
        for n in names:
            if n not in self.repo.branches():
                raise tm.LogError(f"no branch {n!r}")

    # == branches ==
    def _ahead(self, name: str, commits: list[tm.CommitInfo]) -> int:
        """How many of a branch's commits (newest first) `main` lacks."""
        if name == MAIN:
            return 0
        point = self.repo.branch_point(name, MAIN)
        return next((i for i, c in enumerate(commits) if c.id == point), len(commits))

    def branches(self) -> list[dict[str, Any]]:
        """Every branch, the checked-out one marked, with how many commits it has that `main` lacks."""
        with self.lock:
            out = []
            for name in sorted(self.repo.branches(), key=lambda n: (n != MAIN, n)):
                commits = self.repo.log(name)
                ahead = self._ahead(name, commits)
                last = commits[0] if commits else None
                out.append({"name": name, "current": name == self.repo.branch, "default": name == MAIN, "ahead": ahead,
                            "head": last.short if last else "", "author": last.author if last else "",
                            "at": last.at if last else "", "message": last.message if last else ""})
            return out

    def create_branch(self, name: str) -> None:
        """Make a branch from the checked-out one and check it out; refused while changes are pending."""
        with self.lock:
            if not isinstance(name, str) or not BRANCH_NAME.fullmatch(name):
                raise tm.DefinitionError(f"a branch name has no spaces and isn't empty, got {name!r}")
            self.repo.model  # noqa: B018 - build it, so the branch point exists
            pending = self.repo.status()
            if pending:
                raise tm.LogError("commit or discard the pending changes before making a branch")
            self.repo.new_branch(name)
            self.repo.checkout(name)

    def checkout(self, name: str) -> None:
        with self.lock:
            self.repo.checkout(name)

    def delete_branch(self, name: str) -> None:
        with self.lock:
            if name == MAIN:
                raise tm.LogError(f"{MAIN!r} is the default branch and can't be deleted")
            self.repo.drop_branch(name)


def tables_of(m: tm.Model) -> list[dict[str, Any]]:
    """The model's tables, found from its items: the items that share their dimensions make a table.

    An item over fewer dimensions than a table's rows (a project's name, a rate for the whole model)
    shows with the first table whose rows include all of them, as the model, project or unit-type
    level of that table; a table with such levels has `levels` set. Dimensions no table includes
    make a table of their own.
    """
    shapes: list[tuple[str, ...]] = []
    for i in m.items.values():  # the same dimensions in another order are the same shape
        if not any(set(i.dims) == set(s) for s in shapes):
            shapes.append(i.dims)
    wide = [d for d in shapes if len(d) > 1]
    homes: dict[tuple[str, ...], tuple[str, ...]] = {}
    for d in shapes:
        home = d if d in wide else next((w for w in wide if all(x in w for x in d)), d)
        if not home:  # items over no dimension: with the first table there is, whatever its width
            home = next((s for s in shapes if s), d)
        homes[d] = home
    tables: list[dict[str, Any]] = []
    for d in shapes:
        rows = homes[d]
        if not rows:
            continue  # items over no dimension, and no table to join: nothing to show them in
        if any(t["rows"] == list(rows) for t in tables):
            continue
        tables.append({"id": "-".join(rows), "title": " × ".join(m.dimensions[x].description or x for x in rows), "rows": list(rows),
                       "levels": any(homes[x] == rows and x != rows for x in shapes)})
    return tables


def _item(i: tm.Item) -> dict[str, Any]:
    dtype = "ref" if i.ref else {int: "int", float: "float", str: "str", date: "date", datetime: "datetime"}[i.dtype]
    return {"name": i.name, "dims": list(i.dims), "kind": "calc" if i.formula is not None else "entered",
            "dtype": dtype, "ref": i.ref, "unit": i.attrs.get("unit", ""), "description": i.description or "", "note": i.attrs.get("note", ""),
            "formula": i.formula.source if i.formula is not None else None}


def _json(v: Any) -> Any:
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


def _cell(m: tm.Model, item: tm.Item, coords: dict[str, str]) -> dict[str, Any]:
    """{"v": value or None} plus "nil" for a cell entered as nil, and "err" when a formula can't be calculated."""
    try:
        if item.formula is None:
            e = m.entry(item.name, **coords)
            if e.value is tm.NIL:
                return {"v": None, "nil": True}
            if not hasattr(e.value, "source"):  # not a formula for this one cell
                return {"v": _json(e.value)}
        return {"v": _json(m.get(item.name, **coords))}
    except tm.MissingValue:
        return {"v": None}
    except tm.TraceModelError as e:
        return {"v": None, "err": f"{type(e).__name__}: {e}"}


def _reads(m: tm.Model, item: tm.Item, coords: dict[str, str]) -> list[dict[str, Any]]:
    """The cells a calculated cell read when it was last worked out.

    The model keeps these as `_deps`; there is no public call for them yet (precedents() gives
    every cell a formula could read, which is more than it did when it follows a pointer).
    """
    try:
        m.get(item.name, **coords)
    except tm.TraceModelError:
        pass
    out, seen = [], set()
    for cell, at in m._deps.get((item.name, tuple(coords[d] for d in item.dims)), []):
        try:
            full = cell.resolve(at)
        except tm.TraceModelError:
            continue
        key = (cell.item.name, tuple(full.items()))
        if key in seen:
            continue
        seen.add(key)
        out.append({"item": cell.item.name, "coords": full, **_cell(m, cell.item, full)})
    return out


def _why(r: Any) -> str:
    if r.error:
        return r.error
    if r.missing:
        return "; ".join(f"{c.item} {', '.join(f'{d}={v}' for d, v in c.coords.items())} has no value" for c in r.missing)
    if r.lhs is not None and r.rhs is not None:
        return f"{r.lhs:g} against {r.rhs:g}" if isinstance(r.lhs, (int, float)) else f"{r.lhs} against {r.rhs}"
    return "the rule does not hold"


def _version(v: tm.Version) -> dict[str, Any]:
    """One change to a value, with its commit: `nil` when it was entered as nil, `removed` when cleared."""
    data = v.op.new
    base = {"commit": v.commit.short, "author": v.commit.author, "at": v.commit.at, "message": v.commit.message}
    if data is None:
        return {**base, "value": None, "removed": True, "source": None}
    if "formula" in data:
        return {**base, "value": data["formula"], "source": data.get("source")}
    return {**base, "value": data.get("value"), "nil": data.get("value") is None, "source": data.get("source")}


def _rows(ops: Any) -> list[dict[str, Any]]:
    """Ops as rows a person reads: one per object, from how it was before the first op to after the last."""
    first: dict[str, Any] = {}
    last: dict[str, Any] = {}
    for op in ops:
        first.setdefault(op.target, op)
        last[op.target] = op
    rows = []
    for target, a in first.items():
        b = last[target]
        before, after = _show(a.old, a.kind), _show(b.new, b.kind)
        change = "added" if a.old is None else "removed" if b.new is None else "changed"
        if a.old == b.new:
            continue
        kind = target.split(":", 1)[0]
        rows.append({"target": target, "kind": kind, "change": change, "title": _title(target), "before": before, "after": after,
                     "note": _note(kind, change, a, b, before, after)})
    return rows


def _title(target: str) -> str:
    """A change's target as people read it: "price_rate · L05" for a value or calculated cell, "Column price_rate" for an item."""
    kind, _, rest = target.partition(":")
    if kind in ("value", "calc") and "[" in rest:
        item, _, coords = rest.partition("[")
        return item + " · " + " · ".join(c.partition("=")[2] for c in coords.rstrip("]").split(", "))
    return {"item": "Column ", "dimension": "Dimension ", "check": "Check "}.get(kind, f"{kind} ") + rest if rest else target


def _note(kind: str, change: str, first: Any, last: Any, before: Any, after: Any) -> str:
    """What to say when a changed object looks the same before and after: a value's source changed; for a
    definition, which of its parts did."""
    if change != "changed" or before != after:
        return ""
    if kind == "value":
        return "source changed"
    a, b = first.old or {}, last.new or {}
    parts = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k)) if isinstance(a, dict) and isinstance(b, dict) else []
    return "changed: " + ", ".join(parts) if parts else ""


def _show(data: Any, kind: str) -> Any:
    """An object's state as one thing to print: a value or `= formula`, else a short line about the definition."""
    if data is None:
        return None
    if kind.startswith("value"):
        if "formula" in data:
            return "= " + data["formula"]
        return data["value"] if data.get("value") is not None else "—"
    if kind.startswith("item"):
        attrs = data.get("attrs") or {}
        return " · ".join(x for x in (data.get("description"), data.get("dtype"), "→ " + data["ref"] if data.get("ref") else "",
                                      attrs.get("unit", ""), "= " + data["formula"] if data.get("formula") else "") if x)
    if kind.startswith(("dimension", "coords")):
        n = len(data.get("coords", []))
        return " · ".join(x for x in (data.get("description"), f"{n} labels" if n else "") if x) or "a dimension"
    return "a definition"


def _commit(c: tm.CommitInfo) -> dict[str, Any]:
    return {"id": c.short, "author": c.author, "at": c.at, "message": c.message, "changes": len(c.ops)}
