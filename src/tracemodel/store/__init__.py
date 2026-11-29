"""Where models are kept between runs, behind one interface.

A `Store` holds any number of named models and gives one back as a `Repo`. Everything above it (the studio, an agent, a
script) asks the store and never sees how the models are kept, so another storage engine is one class that fills in
this interface. `PersistentStore` (one file on disk) is the engine that ships; open it with `tracemodel.store.open_store(path)`.

What an engine provides:

    models()                          which models it holds, and how big each is
    definition(name)                  the model's dimensions, items and checks, as `Model.to_dict()` writes them
    cells(name, commit=None)          the latest value of each cell, as `to_jsonl` rows; or the cells of one commit
    commits(name)                     the model's commits, oldest first, as (id, message)
    import_model(name, ...)           store a model

`Store` builds `repo()` and `import_run()` from those, so an engine does not repeat them. An engine that keeps its
calculated values current as it writes also fills in the query side, so a page of a large model costs the page, not the
model, and a change costs what it reaches:

    append(name, values, message)     add a commit, calculating what it reaches
    read_cells(name, items, where=, after=, limit=)
                                      the cells of some items, entered and calculated, filtered by labels and paged
    cursor(cell)                      the paging token of a cell read, to pass as `after` for the next page
    read_cell(name, item, coords)     one cell with its history, or its formula and what it read
    check_failures(name)              the failing runs of the model's checks

An engine that leaves these out still works: callers fall back to `repo()`, which loads the model.

`capabilities` says which an engine fills in. `tests/test_store_contract.py` is the suite any engine must pass: add it to `ENGINES` there.

Inside `PersistentStore` there is a second seam, `tracemodel.store.layouts.Layout` (each layout is a folder of its own there, with its dependencies
listed in a manifest; see the README beside it): the engine keeps the file, the log, the commits and
the definitions, and a layout keeps the cells (their values, history, calculated values and dependency edges). Cells are kept
in whatever arrangement the layout likes and come back in its own stable order, so a columnar file or a sparse-array engine is
one more `Layout`, not a new engine.

Errors: `UnknownModel` (a name the store does not hold), `NotCalculated` (a read of a model whose calculated values are behind its
latest commit), `LogProblem` (a log and its file that disagree beyond repair), `PermissionError` (a write to a store opened read-only),
`tracemodel.InvalidValue` (a value the store cannot keep, such as a NaN) and `ValueError` (an argument that is not valid: a cursor
that is not this store's, a bad `limit`, a row that does not fit its model).

Security model of `PersistentStore`: it trusts the owner of the file and the processes that run as them; the file and
its log are created 0600. It does not trust formulas read from a store or a load (every formula goes through the guarded
compiler: one it refuses becomes that cell's error), nor names given by callers, and every outside value is a bound
parameter, never part of a query text. It is not encrypted and has no signing; it uses a local disk and one host.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Self

from .. import ops as tm_ops
from ..repo import Repo

__all__ = ["LogProblem", "NotCalculated", "PersistentStore", "Store", "UnknownModel", "open_store"]


class UnknownModel(KeyError):
    """No model of that name in the store."""


class NotCalculated(RuntimeError):
    """The model's calculated values are not current as of its latest commit, so a read would be wrong."""


class Store(ABC):
    """A place that keeps models. Subclasses fill in the reads and the write; the rest is built from them."""

    # A store opened read-only raises `PermissionError` from every method that writes (`import_model`, `append`).

    # == what a backend provides ==
    @abstractmethod
    def models(self) -> list[dict[str, Any]]:
        """The models held, in a stable order: `{name, title, dimensions, items, checks, cells}` for each."""

    @abstractmethod
    def definition(self, name: str) -> dict[str, Any]:
        """The model's definition (`Model.to_dict()` data). Raises `UnknownModel`."""

    @abstractmethod
    def cells(self, name: str, commit: int | None = None) -> list[dict[str, Any]]:
        """The latest value of each cell, as the rows `Model.to_jsonl` writes; or only the cells entered in `commit`."""

    @abstractmethod
    def commits(self, name: str) -> list[tuple[int, str]]:
        """The model's commits, oldest first, as `(id, message)`. A store that kept none has one commit, `(1, "")`."""

    @abstractmethod
    def import_model(self, name: str, definition: dict[str, Any], values: Iterable[dict[str, Any]],
                     title: str | None = None, commits: list[str] | None = None) -> int:
        """Store a model under `name`, replacing one of that name. `values` are `to_jsonl` rows; a row may say which
        commit it belongs to (`"commit": 1` is the first). Returns the number of value rows stored (a cell entered in several
        commits counts for each)."""

    def append(self, name: str, values: Iterable[dict[str, Any]], message: str = "") -> int:
        """Add a commit of `values` to a stored model and return its number. A backend that keeps calculated values
        works out the cells the change touches here, when it is written, so that reading never calculates."""
        raise NotImplementedError(f"{type(self).__name__} cannot add a commit to a stored model")

    # == asking without loading the model (a backend that can, fills these in) ==
    def apply(self, name: str, ops: Iterable[Any], message: str = "", *, keep_passing: bool = False) -> int:
        """Change a stored model with `ops` (`tracemodel.ops.Op` objects or their data: any of the kinds in `ops.KINDS`, in order, each
        seeing the ones before it) as one commit, and return its number. All or nothing; what the library refuses for an in-memory
        model it refuses here. With `keep_passing` a call that makes a check fail that passed before (and still exists) is refused too, as
        a whole. Optional: `capabilities` says whether an engine has it."""
        raise NotImplementedError(f"{type(self).__name__} cannot apply changes: use repo()")

    def read_cells(self, name: str, items: Iterable[str], *, where: Mapping[str, Iterable[str]] | None = None,
                   after: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """The cells of `items`, entered and calculated, as `{item, coords, v}` (plus `nil` or `err` when they apply).
        `where` keeps the cells whose dimension has one of the labels; `after` and `limit` page through them in a stable
        order. `after` is `cursor()` of the last cell of the previous page: an opaque token an engine makes and reads, valid
        while the model is not rewritten (a later write does not invalidate it). Raises `UnknownModel`, `NotCalculated` (the
        model's calculated values are behind its latest commit) and `ValueError` for an `after` that is not a cursor of this store."""
        raise NotImplementedError(f"{type(self).__name__} cannot read cells without loading the model: use repo()")

    @staticmethod
    def cursor(cell: Mapping[str, Any]) -> str:
        """The token that continues a `read_cells` after `cell` (a cell it returned). Opaque to callers."""
        raise NotImplementedError("this store does not page")

    def read_cell(self, name: str, item: str, coords: dict[str, str]) -> dict[str, Any]:
        """One cell with its history, or its formula and the cells it read. Raises `UnknownModel`, `tm.UnknownItem` for an item the
        model does not have, `NotCalculated`, and `ValueError` for coordinates that are not the item's."""
        raise NotImplementedError(f"{type(self).__name__} cannot read a cell without loading the model: use repo()")

    def check_failures(self, name: str) -> list[dict[str, Any]]:
        """The failing runs of the model's checks, as `{check_id, at, why, cells}`. Raises `UnknownModel` and `NotCalculated`."""
        raise NotImplementedError(f"{type(self).__name__} cannot list failures without loading the model: use repo()")

    @property
    def capabilities(self) -> frozenset[str]:
        """What this engine fills in beyond the five it must: any of `append`, `apply`, `read_cells`, `read_cell`,
        `check_failures`. A caller asks this, then falls back to `repo()`."""
        names = {n for n in ("append", "apply", "read_cells", "read_cell", "check_failures") if getattr(type(self), n) is not getattr(Store, n)}
        if type(self).cursor is Store.cursor:   # a read that cannot be continued is not a read of a large model
            names.discard("read_cells")
        return frozenset(names)

    def close(self) -> None:
        """Release what the store holds open. Does nothing unless a backend has something to release."""

    # == built from those ==
    def repo(self, name: str, author: str = "store", message: str | None = None) -> Repo:
        """The model as a repo in memory, with one commit for each commit the store holds."""
        definition = self.definition(name)
        repo = Repo.memory(author)
        steps = [tm_ops.Op("dimension.add", d["name"], None, d) for d in definition["dimensions"]]
        steps += [tm_ops.Op("item.add", i["name"], None, i) for i in definition["items"]]
        steps += [tm_ops.Op("check.set", c["id"], None, c) for c in definition["checks"]]
        for commit, text in self.commits(name):
            rows = self.cells(name, commit)
            if not rows and not steps:
                continue   # a commit that holds no cell has nothing to commit
            steps += [tm_ops.Op("value.set", {"item": r["line_item"], "coords": r["coords"]}, None,
                                {k: v for k, v in r.items() if k not in ("line_item", "coords")})
                      for r in rows]
            tm_ops.replay(repo.model, steps)
            repo.commit(message or text or f"Loaded {name}")
            steps = []
        return repo

    def import_run(self, directory: str | Path, name: str | None = None) -> str:
        """Store the model in a folder holding `model.json` and `values.jsonl`; the name is the folder's."""
        d = Path(directory)
        definition = json.loads((d / "model.json").read_text())
        name = name or d.resolve().name
        with open(d / "values.jsonl") as f:
            self.import_model(name, definition, (json.loads(line) for line in f if line.strip()))   # streamed, not held
        return name

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def open_store(path: str | Path, *, write: bool = False, **options: Any) -> Store:
    """Open the persistent store at `path`. `write=True` to change it (and to create it). `layout="name"` chooses how a new store keeps its
    cells (default "sqlite"); an existing store is opened by the layout that made it."""
    from .persistent import PersistentStore
    return PersistentStore(path, write=write, **options)


def __getattr__(name: str) -> Any:
    if name in ("PersistentStore", "LogProblem"):   # imported when asked for, so this module stays light
        from . import persistent
        return getattr(persistent, name)
    raise AttributeError(name)
