"""Where models are kept between runs, behind one small interface.

Security model (of `LogStore`, the log-backed store):

* Trusted: the owner of the store's directories, and the processes that run as them. Whoever can write to a model's
  directory can write to its log; the store makes every directory it creates 0700 and every file 0600, opens locks and
  temporary files without following links and with names no one can know beforehand, and refuses a link where it expects
  a plain file or directory (the log, the index directory, an index file).
* Not trusted: formulas read from a log, an index row or a load, and names given by callers. Every formula goes through
  the guarded compiler (`formula.py`): one it refuses becomes that cell's or item's error, with the guard's message, and
  the store stays readable; a write built on a definition row the guard refuses is refused and nothing is written (rebuild
  the index from the log). A model name must be letters, digits, `.`, `_` and `-` (no separators or `..`, at most 128
  long) and name a real directory directly under the root, never a link. Index file names in the manifest must be bare
  `seg-NNNNNN.parquet` or `tail-NNNNNN.ndjson` names. DuckDB runs in memory with external access and extension loading
  off and its configuration locked, and every outside value is a bound parameter, never part of an SQL text.
* Not provided: the chain hash in the log is unkeyed. It detects accidental damage and uncoordinated edits; it does not
  stop someone with write access, who can edit a record and compute the ids that follow. There is no signing and no
  anchoring of the log's head anywhere else. Writers exclude each other with `flock` on a local POSIX filesystem; a
  network filesystem that does not honour it gives no exclusion. Nothing is encrypted, and what the store logs
  (`tracemodel.store`, see `events.py`) holds counts, ids and durations, never cell data.

A `Store` holds any number of named models and gives one back as a `Repo`. Everything above it (the studio, an agent,
a script) asks for `store.repo(name)` and never sees how the models are kept, so a new backend is one class.

A backend says how its models are kept. It does four reads and one write:

    models()                       which models it holds, and how big each is
    definition(name)               the model's dimensions, items and checks, as `Model.to_dict()` writes them
    cells(name, commit=None)       the latest value of each cell, as `to_jsonl` rows; or the cells of one commit
    commits(name)                  the model's commits, oldest first, as (id, message)
    import_model(name, ...)        store a model

`Store` builds `repo()` and `import_run()` from those, so a backend does not repeat them.

`repo()` loads the whole model into memory. A backend that can answer without that also fills in `append`,
`read_cells`, `read_cell` and `check_failures`: it calculates when a model is written, so a page of a large model
costs the page, not the model, and a change costs what it reaches, not the model.

The DuckDB backend is `tracemodel.store.duck.DuckStore` (install with `pytracemodel[duckdb]`). It is not imported
here, so this module needs no extra package. The SQLite backend is `tracemodel.store.sqlite.SqliteStore`: it needs no
package beyond the standard library, serves readers while it writes, and keeps a log it can be rebuilt from.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Self

from .. import ops as tm_ops
from ..repo import Repo

__all__ = ["NotCalculated", "Store", "UnknownModel"]


class UnknownModel(KeyError):
    """No model of that name in the store."""


class NotCalculated(RuntimeError):
    """The model's calculated values are not current as of its latest commit, so a read would be wrong."""


class Store(ABC):
    """A place that keeps models. Subclasses fill in the reads and the write; the rest is built from them."""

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
        commit it belongs to (`"commit": 1` is the first). Returns the number of cells."""

    def append(self, name: str, values: Iterable[dict[str, Any]], message: str = "") -> int:
        """Add a commit of `values` to a stored model and return its number. A backend that keeps calculated values
        works out the cells the change touches here, when it is written, so that reading never calculates."""
        raise NotImplementedError(f"{type(self).__name__} cannot add a commit to a stored model")

    # == asking without loading the model (a backend that can, fills these in) ==
    def read_cells(self, name: str, items: Iterable[str]) -> list[dict[str, Any]]:
        """The cells of `items`, entered and calculated, as `{item, coords, v}` (plus `nil` or `err` when they apply)."""
        raise NotImplementedError(f"{type(self).__name__} cannot read cells without loading the model: use repo()")

    def read_cell(self, name: str, item: str, coords: dict[str, str]) -> dict[str, Any]:
        """One cell with its history, or its formula and the cells it read."""
        raise NotImplementedError(f"{type(self).__name__} cannot read a cell without loading the model: use repo()")

    def check_failures(self, name: str) -> list[dict[str, Any]]:
        """The failing runs of the model's checks, as `{check_id, at, why, cells}`."""
        raise NotImplementedError(f"{type(self).__name__} cannot list failures without loading the model: use repo()")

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
        with open(d / "values.jsonl") as f:
            rows = [json.loads(line) for line in f if line.strip()]
        name = name or d.resolve().name
        self.import_model(name, definition, rows)
        return name

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
