"""The grid over a model kept in a `tracemodel.store.Store`: its definition comes from the store, and every number the page
shows is a query on it.

The model is not loaded: a `Repo` is made from the definition alone (dimensions, items, checks), which is all the grid
needs to draw its tables, and the cells of the items on a page come from `store.read_cells`, one cell's detail from
`store.read_cell`, and the failing checks from `store.check_failures`. A model of thousands of items and many thousands of
cells opens in the time it takes to read its definition, and a page costs the page.

It is read-only: the store keeps one line of commits, so there are no branches and nothing here changes it.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable
from typing import Any

import tracemodel as tm
from tracemodel import ops as tm_ops
from tracemodel.store import Store

from . import query as qry
from . import service
from .service import MAIN, Studio


def definition_repo(definition: dict[str, Any], author: str, name: str) -> tm.Repo:
    """A repo in memory holding only the model's definition, as one commit."""
    repo = tm.Repo.memory(author)
    steps = [tm_ops.Op("dimension.add", d["name"], None, d) for d in definition["dimensions"]]
    steps += [tm_ops.Op("item.add", i["name"], None, i) for i in definition["items"]]
    steps += [tm_ops.Op("check.set", c["id"], None, c) for c in definition["checks"]]
    tm_ops.replay(repo.model, steps)
    repo.commit(f"Loaded {name}")
    return repo


def _plain(c: dict[str, Any]) -> dict[str, Any]:
    """{"v": ...} plus `nil` and `err`, as the grid reads a cell."""
    return {"v": c["v"], **({"nil": True} if c.get("nil") else {}), **({"err": c["err"]} if c.get("err") else {})}


class StoreStudio(Studio):
    """A studio on one model of a store."""

    def __init__(self, store: Store, name: str, author: str = "you", title: str | None = None, settings: qry.Settings | None = None):
        super().__init__(definition_repo(store.definition(name), author, name), title or name, [])
        self.store, self.name = store, name
        if settings is not None:
            self.keep_queries_in(settings)
        self.read_only = True
        self.model_name = name

    # == the numbers ==
    def cells(self, items: Iterable[str] | None = None) -> dict[str, Any]:
        """The cells of `items` (every item when left out): a query for those items only. An item with few combinations of
        labels lists them all, a blank for each one that has no value; a large one lists only the cells that exist."""
        with self.lock:
            m = self.repo.model
            names = [n for n in (m.items if items is None else dict.fromkeys(items)) if n in m.items]
            shape = {n: (m.items[n].dims, [m.dimensions[d].coords for d in m.items[n].dims]) for n in names}
            head = self.repo.head[:8]
        out: dict[str, dict[str, Any]] = {n: {} for n in names}
        for n, (dims, labels) in shape.items():
            size = 1
            for x in labels:
                size *= len(x)
            if size <= service.DENSE_LIMIT:   # read at the call, so a test can change it
                for combo in itertools.product(*labels):
                    out[n]["|".join(map(str, combo))] = {"v": None}
        for c in self.store.read_cells(self.name, names):
            dims = shape[c["item"]][0]
            out[c["item"]]["|".join(str(c["coords"][d]) for d in dims)] = _plain(c)
        return {"cells": out, "pending": [], "changes": 0, "head": head}

    def scan(self, item: str, where: dict[str, list[str]], limit: int) -> Iterable[tuple[dict[str, str], Any]]:
        """Only the cells asked for, from the store: the filters are a seek, and no more than `limit` are read."""
        return qry.cells_of((c["coords"], c["v"]) for c in self.store.read_cells(self.name, [item], where=where, limit=limit))

    def cell(self, item: str, coords: dict[str, str]) -> dict[str, Any]:
        """One cell with what's behind it: its source and history, or its formula and what it read."""
        with self.lock:
            self.repo.model.item(item)   # an unknown item is the model's error
        try:
            r = self.store.read_cell(self.name, item, coords)
        except ValueError as e:   # the coordinates are not the item's: that is no such cell
            raise tm.UnknownCoord(str(e)) from None
        out: dict[str, Any] = {"item": item, "coords": coords, "kind": "calc" if r["kind"] == "calc" else "entered", **_plain(r),
                               "formula": r["formula"], "checks": self._failing_here(self.repo.model, item, coords)}
        if r["kind"] == "calc":
            out["reads"] = [{"item": x["item"], "coords": x["coords"], **_plain(x)} for x in r["reads"]]
            return out
        out["source"] = r.get("source")
        out["history"] = [{"commit": str(h["commit"]), "author": "", "at": "", "message": h["message"], "value": h["value"],
                           "nil": h["nil"], "source": h["source"]} for h in reversed(r["history"])]   # newest first
        out["approved_by"] = None
        return out

    def checks(self) -> list[dict[str, Any]]:
        """Each check with the cells its failing runs read, and why they fail."""
        with self.lock:
            checks = [(c.id, c.description or "") for c in self.repo.model.checks.values()]
        failing: dict[str, list[dict[str, Any]]] = {}
        for f in self.store.check_failures(self.name):
            failing.setdefault(f["check_id"], []).append({"at": f["at"], "why": f["why"], "cells": f["cells"]})
        return [{"id": cid, "description": text, "failing": failing.get(cid, [])} for cid, text in checks]

    # == the commits: one line of them ==
    def log(self, branch: str | None = None) -> list[dict[str, Any]]:
        return [{"id": str(i), "author": "", "at": "", "message": text, "changes": 0} for i, text in reversed(self.store.commits(self.name))]

    def changes(self) -> dict[str, Any]:
        return {"branch": MAIN, "rows": []}

    def commit_detail(self, commit: str) -> dict[str, Any]:
        said = {str(i): text for i, text in self.store.commits(self.name)}
        if commit not in said:
            raise tm.TraceModelError(f"no commit {commit!r}")
        return {"id": commit, "author": "", "at": "", "message": said[commit], "changes": 0, "rows": []}

    def branches(self) -> list[dict[str, Any]]:
        last = self.store.commits(self.name)[-1]
        return [{"name": MAIN, "current": True, "default": True, "ahead": 0, "head": str(last[0]), "author": "", "at": "", "message": last[1]}]
