"""`LogStore`: the store over a directory of models, each kept as a commit log with a derived index (see the plan).

    <root>/<model>/log.ndjson      the record
    <root>/<model>/index/          the derived index, read here through in-memory DuckDB

The reads: `models`, `definition`, `cells`, `commits`, `read_cells`, `aggregate`, `read_cell`, `check_failures` and
`check_history`. They take no lock, write nothing and calculate nothing. An index with nothing to read raises its problem
(`IndexNotBuilt`, `IndexStale`). One that is behind the log (a commit's few milliseconds, or a crash between its log
record and its index block) answers with the last complete block, and `health(name)` says it is `Behind`; an aggregate
or a cell read also carries `behind`. Pass `on_behind="raise"` to be told instead (`IndexBehind`).

The writes: `repo(...)` writes as `Repo` does (see `StoreRepo`); `commit` (and `append`, which turns value rows into ops) calculates outside the lock, appends under it, and
repairs an index that fell behind first (see `commit.py`); `create` makes an empty model. `import_model` is bulk load.

`as_of` on a read is a branch name, a commit id or a unique prefix of one; the default is the head of main.
"""

from __future__ import annotations

import logging
import re
import threading
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..errors import TraceModelError
from ..lockfile import DEFAULT_TIMEOUT
from ..ops import Op
from ..repo import CommitInfo
from . import Store, UnknownModel, commit, compact, load
from .events import emit
from .index import Health, HealthReport, IndexProblem, check_health
from .query import Query
from .repo import StoreRepo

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


def log_path(path: Path) -> Path:
    """The log of the model in directory `path`; a symbolic link in its place is refused (KTD2: what the store opens is
    the model's own file, never one somewhere else). Raises ModelNameError."""
    log = path / "log.ndjson"
    if log.is_symlink():
        raise ModelNameError(f"model {path.name!r}: its log is a symbolic link; the log must be a plain file of the model")
    return log


class LogStore(Store):
    """The reads of a store root, one model per directory. Safe to share between threads; each model's reads take turns."""

    def __init__(self, root: str | Path, *, timeout: float = DEFAULT_TIMEOUT, retries: int = commit.DEFAULT_RETRIES,
                 clock: Callable[[], str] | None = None):
        """`timeout` is how long a write waits for the model's writer lock (`StoreBusy`), `retries` how often a commit
        goes again when its branch moved but nothing it touches changed, `clock` gives a commit's time."""
        self.root, self.timeout, self.retries = Path(root), timeout, retries
        self._clock = clock or commit._now
        self._queries: dict[str, Query] = {}
        self._lock = threading.Lock()

    def _q(self, name: str) -> Query:
        """The reads of model `name`. Raises ModelNameError, or UnknownModel when there is no such model."""
        path = model_dir(self.root, name)
        if not log_path(path).is_file():
            raise UnknownModel(name)
        with self._lock:
            q = self._queries.get(name)
            if q is None:
                load.sweep(path)   # a load that died leaves its staging directory
                q = self._queries[name] = Query(path, name)
            return q

    def _dir(self, name: str) -> Path:
        path = model_dir(self.root, name)
        if not log_path(path).is_file():
            raise UnknownModel(name)
        load.sweep(path)
        return path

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
                report = check_health(self.root / p.name)
                health = "Current" if report.state is Health.Current else f"{report.state.value}: {report.reason}"
            except IndexProblem as e:
                defn, cells, health = None, 0, f"{type(e).__name__}: {e}"
            out.append({"name": p.name, "title": p.name, "dimensions": len(defn.dimensions) if defn else 0,
                        "items": len(defn.items) if defn else 0, "checks": len(defn.checks) if defn else 0,
                        "cells": cells, "health": health})
        return out

    def health(self, name: str) -> HealthReport:
        """Where the model's index stands against its log now: NotIndexed, Behind (reads answer with the last complete
        block until the next writer repairs it), Stale or Current. Reads the manifest, the tail and the end of the log."""
        report = check_health(self._dir(name))
        if report.state is not Health.Current:
            emit(logging.WARNING, "health", name, f"{name}: the index is {report.state.value}",
                 state=report.state.value, reason=report.reason)
        return report

    def definition(self, name: str, as_of: str | None = None, *, on_behind: str = "read") -> dict[str, Any]:
        """The model's definition as `Model.to_dict()` writes it, as of a head."""
        return self._q(name).definition(as_of, on_behind=on_behind).to_dict()

    def cells(self, name: str, commit: str | None = None, *, on_behind: str = "read") -> list[dict[str, Any]]:  # type: ignore[override]
        """The entered values as `to_jsonl` rows: the latest of each cell as of main, or those written by one commit."""
        return self._q(name).cells(commit, on_behind=on_behind)

    def commits(self, name: str, as_of: str | None = None, *, on_behind: str = "read") -> list[tuple[str, str]]:  # type: ignore[override]
        """The commits behind a head (default main), oldest first, as `(id, message)`."""
        return self._q(name).commits(as_of, on_behind=on_behind)

    def branches(self, name: str, *, on_behind: str = "read") -> dict[str, str]:
        """Each branch that points at a commit, and its head."""
        return self._q(name).branches(on_behind=on_behind)

    def import_model(self, name: str, definition: dict[str, Any], values: Iterable[dict[str, Any]],
                     title: str | None = None, commits: list[str] | None = None) -> int:
        """Load a model (`Model.to_dict()` data and `to_jsonl` rows) as one commit; see `load`. `title` is not kept (a model's
        name is its title). Returns the number of cells. `commits` gives the commit's message (its last): a load is one commit."""
        said = list(commits or [])
        done = self.load(name, definition, values, said[-1] if said else None, author="store")
        return done.cells

    def repo(self, name: str, author: str = "store", message: str | None = None, *, branch: str = "main",
             self_approve: bool = True) -> StoreRepo:  # type: ignore[override]
        """The model as a `StoreRepo`, the API of `Repo` answered from the index and written through the commit protocol:
        reads, `model` (a working model that does not load the model: see `StoreRepo`), `commit`, branches, `rebase`,
        review and `approve`. Opening reads nothing; no model or log is loaded. `message` is for `Store.repo` and unused.
        `self_approve=False` for an author whose changes someone else must accept (an agent). Raises `UnknownModel`."""
        return StoreRepo(self, name, author, branch, self_approve)

    # == writing ==
    def create(self, name: str) -> None:
        """A new, empty model. Raises ModelNameError, or FileExistsError when there is one."""
        commit.create(model_dir(self.root, name), self.timeout)

    def load(self, name: str, definition: dict[str, Any], rows: Iterable[Mapping[str, Any]], message: str | None = None, *,
             author: str) -> load.LoadInfo:
        """Load a model into an empty one (made if there is none of that name) as ONE commit, written as a stream.

        `definition` is `Model.to_dict()` data and `rows` are `to_jsonl` rows (`line_item`, `coords`, `value` or `formula`,
        `source`; a row's `commit` number is ignored). The definition goes first in the commit, then the values. The rows
        are checked as `set_value` checks them, the commit is staged in files beside the model and then appended under the
        writer lock, and every formula cell and check is calculated in chunks, so memory is a chunk's however many rows
        there are. Refused, with nothing written, for a model that already has a definition (a bulk update of an existing
        model is not supported yet), a cell given twice, or a row or definition that does not apply. The message is
        `message`, else "Load <name>". The tail a load leaves is compacted into segments before this returns, so a reader
        never holds it whole."""
        path = model_dir(self.root, name)
        if not log_path(path).is_file():
            commit.create(path, self.timeout)
        writer = commit.Writer(path, self.timeout, self.retries, self._clock)
        info = load.load(path, name, definition, rows, (message or "").strip() or f"Load {name}", author=author, writer=writer)
        try:   # the load is published; compaction is housekeeping
            compact.maybe_compact(path, timeout=self.timeout)
        except Exception as e:   # noqa: BLE001
            warnings.warn(f"compaction after a load failed: {type(e).__name__}: {e}", RuntimeWarning, stacklevel=2)
            emit(logging.WARNING, "compact_failed", name, f"{name}: compaction after a load failed: {type(e).__name__}",
                 error=type(e).__name__)
        return info

    def commit(self, name: str, ops: Iterable[Op | Mapping[str, Any]], message: str, *, author: str, branch: str = "main",
               base: str | None = None, info: dict[str, Any] | None = None) -> CommitInfo:
        """Write `ops` (value and definition changes, as the model's verbs record them) as one commit on `branch`.

        They are validated through the model's verbs, the cells they reach are calculated, and the commit is appended to
        the log, all or nothing. `base` is the commit the caller last read the branch at: if the branch has moved, the
        write is refused as `StaleRef`, or as `CommitConflicted` (a `Conflicted`) naming the cells both sides changed
        differently. Without a base the commit is made on the head as the call reads it, and a branch that moves before
        the lock is taken is retried (`retries` times, then `CommitRetriesExceeded`) while nothing the commit touches has
        changed. `StoreBusy` when the writer lock is not free within `timeout`. Returns the commit as `Repo.commit` does."""
        return commit.Writer(self._dir(name), self.timeout, self.retries, self._clock).commit(
            commit.as_ops(ops), message, author=author, branch=branch, base=base, info=info)

    def append(self, name: str, values: Iterable[dict[str, Any]], message: str = "") -> int:
        """Add a commit of `values` (`to_jsonl` rows) to a stored model on main, and return its number there."""
        ops = [Op("value.set", {"item": r["line_item"], "coords": dict(r["coords"])}, None,
                  {k: v for k, v in r.items() if k not in ("line_item", "coords")}) for r in values]
        done = self.commit(name, ops, message or "append", author="store")
        return len(self.commits(name, done.id))

    # == asking ==
    def read_cells(self, name: str, items: Iterable[str], where: Mapping[str, Iterable[str]] | None = None,  # type: ignore[override]
                   as_of: str | None = None, limit: int | None = None, offset: int | None = None,
                   on_behind: str = "read") -> list[dict[str, Any]]:
        """The cells of `items` as of a head, entered and calculated, as `{item, coords, v}` (plus `nil: True` for a nil
        cell, `err` for a formula that failed). `where` maps a dimension to the labels to keep. Ordered by item (as
        listed) and labels, so `limit` and `offset` page it."""
        return self._q(name).read_cells(items, where, as_of, limit, offset, on_behind=on_behind)

    def aggregate(self, name: str, item: str, by: Sequence[str] = (), where: Mapping[str, Iterable[str]] | None = None,
                  how: str = "sum", as_of: str | None = None, on_behind: str = "read") -> dict[str, Any]:
        """One item grouped by dimensions: `{item, how, by, groups: [{by, v, n, errors}], errors}`. `how` is sum, count,
        min, max or avg. Nil and missing cells are skipped; failed cells are counted in `errors`, not in `v`. `behind` says
        the index was behind the log, so these are the last complete commit's values."""
        return self._q(name).aggregate(item, by, where, how, as_of, on_behind=on_behind)

    def read_cell(self, name: str, item: str, coords: Mapping[str, str], as_of: str | None = None,
                  on_behind: str = "read") -> dict[str, Any]:  # type: ignore[override]
        """One cell with its history along the head's ancestry, its formula and, if calculated, the cells it reads."""
        return self._q(name).read_cell(item, coords, as_of, on_behind=on_behind)

    def check_failures(self, name: str, as_of: str | None = None, *, on_behind: str = "read") -> list[dict[str, Any]]:  # type: ignore[override]
        """The failing runs of the checks as of a head: `{check_id, at, why, cells}`."""
        return self._q(name).check_failures(as_of, on_behind=on_behind)

    def check_history(self, name: str, check_id: str, as_of: str | None = None, *,
                      on_behind: str = "read") -> list[dict[str, Any]]:
        """Every recorded result of one check along a head's ancestry, oldest first."""
        return self._q(name).check_history(check_id, as_of, on_behind=on_behind)

    def close(self) -> None:
        with self._lock:
            for q in self._queries.values():
                q.close()
            self._queries.clear()
