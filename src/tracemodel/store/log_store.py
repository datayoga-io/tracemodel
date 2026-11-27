"""`LogStore`: the store over a directory of models, each kept as a commit log with a derived index (see the plan).

    <root>/<model>/log.ndjson      the record
    <root>/<model>/index/          the derived index, read here through in-memory DuckDB

This unit gives the reads: `models`, `definition`, `cells`, `commits`, `read_cells`, `aggregate`, `read_cell`,
`check_failures` and `check_history`. They take no lock, write nothing and calculate nothing. Writing (`import_model`,
`append`) comes with the commit protocol. A read of an index that is not current raises the health problem
(`IndexNotBuilt`, `IndexBehind`, `IndexStale`) instead of answering.

`as_of` on a read is a branch name, a commit id or a unique prefix of one; the default is the head of main.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..errors import TraceModelError
from . import Store, UnknownModel
from .index import IndexProblem
from .query import Query

__all__ = ["LogStore", "ModelNameError", "model_dir"]

MAX_NAME = 128
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


class ModelNameError(TraceModelError, ValueError):
    """A model name the store will not turn into a path."""


def model_dir(root: str | Path, name: str) -> Path:
    """The directory of model `name` under the store `root`. The one place a model name becomes a path (KTD2): the name
    must be letters, digits, `.`, `_` and `-`, start with a letter or digit, hold no `..` and be at most 128 long, and
    the path must be a direct child of the root that is not a symbolic link. Raises ModelNameError otherwise."""
    if not isinstance(name, str) or not name:
        raise ModelNameError(f"a model name is a non-empty string, not {name!r}")
    if len(name) > MAX_NAME:
        raise ModelNameError(f"model name is {len(name)} characters, the limit is {MAX_NAME}")
    if not _NAME.match(name) or ".." in name:
        raise ModelNameError(f"model name {name!r}: use letters, digits, '.', '_' and '-' (no separators or '..'), "
                             "starting with a letter or digit")
    base = Path(root)
    path = base / name
    if path.is_symlink():
        raise ModelNameError(f"model {name!r} is a symbolic link: a model must be a directory of the store")
    if path.exists() and path.resolve().parent != base.resolve():
        raise ModelNameError(f"model {name!r} is not a direct child of the store root")
    return path


class LogStore(Store):
    """The reads of a store root, one model per directory. Safe to share between threads; each model's reads take turns."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._queries: dict[str, Query] = {}
        self._lock = threading.Lock()

    def _q(self, name: str) -> Query:
        """The reads of model `name`. Raises ModelNameError, or UnknownModel when there is no such model."""
        path = model_dir(self.root, name)
        if not (path / "log.ndjson").is_file():
            raise UnknownModel(name)
        with self._lock:
            q = self._queries.get(name)
            if q is None:
                q = self._queries[name] = Query(path, name)
            return q

    # == the Store surface ==
    def models(self) -> list[dict[str, Any]]:
        """The models held, by name: `{name, title, dimensions, items, checks, cells, health}`. A model whose index is
        not current has zeros for its counts and says why in `health`."""
        out = []
        for p in sorted(self.root.iterdir()) if self.root.is_dir() else []:
            try:
                q = self._q(p.name)
            except (ModelNameError, UnknownModel):
                continue
            try:
                defn, cells = q.counts()
                health = "Current"
            except IndexProblem as e:
                defn, cells, health = None, 0, f"{type(e).__name__}: {e}"
            out.append({"name": p.name, "title": p.name, "dimensions": len(defn.dimensions) if defn else 0,
                        "items": len(defn.items) if defn else 0, "checks": len(defn.checks) if defn else 0,
                        "cells": cells, "health": health})
        return out

    def definition(self, name: str, as_of: str | None = None) -> dict[str, Any]:
        """The model's definition as `Model.to_dict()` writes it, as of a head."""
        return self._q(name).definition(as_of).to_dict()

    def cells(self, name: str, commit: str | None = None) -> list[dict[str, Any]]:  # type: ignore[override]
        """The entered values as `to_jsonl` rows: the latest of each cell as of main, or those written by one commit."""
        return self._q(name).cells(commit)

    def commits(self, name: str, as_of: str | None = None) -> list[tuple[str, str]]:  # type: ignore[override]
        """The commits behind a head (default main), oldest first, as `(id, message)`."""
        return self._q(name).commits(as_of)

    def branches(self, name: str) -> dict[str, str]:
        """Each branch that points at a commit, and its head."""
        return self._q(name).branches()

    def import_model(self, name: str, definition: dict[str, Any], values: Iterable[dict[str, Any]],
                     title: str | None = None, commits: list[str] | None = None) -> int:
        raise NotImplementedError("LogStore has the reads only: writing a model arrives with the commit protocol "
                                  "(plan unit U7, bulk load U9)")

    def append(self, name: str, values: Iterable[dict[str, Any]], message: str = "") -> int:
        raise NotImplementedError("LogStore has the reads only: adding a commit arrives with the commit protocol (plan unit U7)")

    def repo(self, name: str, author: str = "store", message: str | None = None) -> Any:
        raise NotImplementedError("LogStore has no repo() yet: a repo over the store arrives with plan unit U8")

    # == asking ==
    def read_cells(self, name: str, items: Iterable[str], where: Mapping[str, Iterable[str]] | None = None,  # type: ignore[override]
                   as_of: str | None = None, limit: int | None = None, offset: int | None = None) -> list[dict[str, Any]]:
        """The cells of `items` as of a head, entered and calculated, as `{item, coords, v}` (plus `nil: True` for a nil
        cell, `err` for a formula that failed). `where` maps a dimension to the labels to keep. Ordered by item (as
        listed) and labels, so `limit` and `offset` page it."""
        return self._q(name).read_cells(items, where, as_of, limit, offset)

    def aggregate(self, name: str, item: str, by: Sequence[str] = (), where: Mapping[str, Iterable[str]] | None = None,
                  how: str = "sum", as_of: str | None = None) -> dict[str, Any]:
        """One item grouped by dimensions: `{item, how, by, groups: [{by, v, n, errors}], errors}`. `how` is sum, count,
        min, max or avg. Nil and missing cells are skipped; failed cells are counted in `errors`, not in `v`."""
        return self._q(name).aggregate(item, by, where, how, as_of)

    def read_cell(self, name: str, item: str, coords: Mapping[str, str], as_of: str | None = None) -> dict[str, Any]:  # type: ignore[override]
        """One cell with its history along the head's ancestry, its formula and, if calculated, the cells it reads."""
        return self._q(name).read_cell(item, coords, as_of)

    def check_failures(self, name: str, as_of: str | None = None) -> list[dict[str, Any]]:  # type: ignore[override]
        """The failing runs of the checks as of a head: `{check_id, at, why, cells}`."""
        return self._q(name).check_failures(as_of)

    def check_history(self, name: str, check_id: str, as_of: str | None = None) -> list[dict[str, Any]]:
        """Every recorded result of one check along a head's ancestry, oldest first."""
        return self._q(name).check_history(check_id, as_of)

    def close(self) -> None:
        with self._lock:
            for q in self._queries.values():
                q.close()
            self._queries.clear()
